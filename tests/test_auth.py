"""Tests for admin authentication, RBAC, proxy headers, tokens, sessions, and AI scoping."""

import asyncio
import concurrent.futures
import json
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import aiosqlite
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from rootcoz import storage
from rootcoz.config import clear_settings_cache
from tests.conftest import build_test_env, make_app_client

_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret
_ANALYZE_BODY = {
    "type": "file",
    "raw_xml": (
        "<testsuites><testsuite><testcase name='t1'>"
        "<failure>err</failure></testcase></testsuite></testsuites>"
    ),
    "ai_provider": "gemini",
    "ai_model": "test-model",
}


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


def _admin_login(client, username="admin", api_key=_ADMIN_KEY):
    resp = client.post(
        "/api/auth/login", json={"username": username, "api_key": api_key}
    )
    assert resp.status_code == 200
    return resp.cookies


def _register_user(client, username):
    """Register a user and return session cookies."""
    resp = client.post("/api/auth/register", json={"username": username})
    assert resp.status_code == 200
    session = resp.cookies.get("rootcoz_session", "")
    assert session, "Registration should set rootcoz_session cookie"
    return {"rootcoz_session": session}


def _create_user_with_role(client, username, role, admin_cookies=None):
    """Create a user with a specific role and return (api_key, cookies)."""
    if admin_cookies is None:
        admin_cookies = _admin_login(client)
    resp = client.post(
        "/api/admin/users/create",
        json={"username": username, "role": role, "can_use_server_providers": True},
        cookies=admin_cookies,
    )
    assert resp.status_code == 200
    api_key = resp.json()["api_key"]
    login_resp = client.post(
        "/api/auth/login", json={"username": username, "api_key": api_key}
    )
    assert login_resp.status_code == 200
    return api_key, dict(login_resp.cookies)


def _wait_for_user_tracked(client, username, timeout=2.0):
    cookies = _admin_login(client)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get("/api/admin/users", cookies=cookies)
        if any(u["username"] == username for u in resp.json().get("users", [])):
            client.cookies.clear()
            return
        time.sleep(0.05)
    raise TimeoutError(f"User '{username}' not tracked within {timeout}s")


def _wait_for_analysis(client, job_id, cookies, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/results/{job_id}", cookies=cookies)
        if resp.status_code == 200 and resp.json().get("status") in (
            "completed",
            "failed",
        ):
            return
        time.sleep(0.2)
    raise TimeoutError(f"Analysis {job_id} did not complete within {timeout}s")


def _assert_spa_page(response):
    """A SPA route answers with the shell, or says the shell was never built."""
    if response.status_code == 404:
        assert response.json()["detail"] == "Frontend not built", response.text
        return
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/html")


def _get_cookie_samesite(response, cookie_name):
    for header_value in response.headers.get_list("set-cookie"):
        if header_value.startswith(f"{cookie_name}="):
            for part in header_value.split(";"):
                part = part.strip()
                if part.lower().startswith("samesite="):
                    return part.split("=", 1)[1].strip().lower()
    return None


def _audit_rows(action: str) -> list[dict]:
    async def fetch():
        async with storage._connect_db() as db:
            cursor = await db.execute(
                "SELECT actor, actor_role, target_id, outcome, details"
                " FROM audit_events WHERE action = ? ORDER BY id",
                (action,),
            )
            return [
                {
                    "actor": r["actor"],
                    "actor_role": r["actor_role"],
                    "target_id": r["target_id"],
                    "outcome": r["outcome"],
                    "details": json.loads(r["details"]) if r["details"] else {},
                }
                for r in await cursor.fetchall()
            ]

    return asyncio.run(fetch())


class TestOptionsPreflightBypassesAuth:
    """OPTIONS preflight requests must pass through without authentication."""

    @pytest.mark.parametrize(
        ("path", "req_method"),
        [
            ("/api/results", "GET"),
            ("/api/admin/users", "POST"),
        ],
    )
    def test_options_preflight_returns_ok(self, client, path, req_method):
        resp = client.options(
            path,
            headers={
                "Origin": "https://example.com",
                "Access-Control-Request-Method": req_method,
            },
        )
        assert resp.status_code in (200, 204)
        assert "access-control-allow-origin" in resp.headers


class TestAuthLogin:
    def test_admin_login_success(self, client):
        resp = client.post(
            "/api/auth/login",
            json={"username": "admin", "api_key": _ADMIN_KEY},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["username"] == "admin"
        assert data["is_admin"] is True
        assert data["role"] == "admin"
        assert "rootcoz_session" in resp.cookies

    @pytest.mark.parametrize(
        ("kwargs", "expected_status"),
        [
            (
                {
                    "json": {
                        "username": "admin",
                        "api_key": "wrong-key",  # pragma: allowlist secret
                    }
                },
                401,
            ),
            ({"json": {"username": "admin"}}, 400),
            (
                {
                    "content": "not json",
                    "headers": {"content-type": "application/json"},
                },
                400,
            ),
        ],
    )
    def test_admin_login_errors(self, client, kwargs, expected_status):
        resp = client.post("/api/auth/login", **kwargs)
        assert resp.status_code == expected_status


class TestAuthMe:
    def test_me_authenticated_admin_and_regular_user(self, client):
        admin_cookies = _admin_login(client)
        admin_me = client.get("/api/auth/me", cookies=admin_cookies)
        assert admin_me.status_code == 200
        assert admin_me.json()["is_admin"] is True
        assert admin_me.json()["role"] == "admin"

        user_cookies = _register_user(client, "testuser")
        user_me = client.get("/api/auth/me", cookies=user_cookies)
        assert user_me.status_code == 200
        assert user_me.json()["username"] == "testuser"
        assert user_me.json()["is_admin"] is False
        assert user_me.json()["role"] == "reviewer"

    @pytest.mark.parametrize("cookies", [{}, {"rootcoz_username": "testuser"}])
    def test_me_unauthenticated_returns_401(self, client, cookies):
        assert client.get("/api/auth/me", cookies=cookies).status_code == 401


class TestAuthLogout:
    def test_logout(self, client):
        cookies = _admin_login(client)
        assert client.post("/api/auth/logout", cookies=cookies).status_code == 200
        assert client.get("/api/auth/me", cookies=cookies).status_code == 401


class TestAdminUsers:
    def test_admin_user_crud_and_rotate(self, client):
        cookies = _admin_login(client)
        created = client.post(
            "/api/admin/users/create",
            json={"username": "newadmin", "role": "admin"},
            cookies=cookies,
        )
        assert created.status_code == 200
        data = created.json()
        assert data["username"] == "newadmin"
        assert data["role"] == "admin"
        assert "api_key" in data

        listed = client.get("/api/admin/users", cookies=cookies)
        assert listed.status_code == 200
        assert any(u["username"] == "newadmin" for u in listed.json()["users"])

        rotated = client.post("/api/admin/users/newadmin/rotate-key", cookies=cookies)
        assert rotated.status_code == 200
        assert rotated.json()["username"] == "newadmin"
        assert "new_api_key" in rotated.json()

        deleted = client.delete("/api/admin/users/newadmin", cookies=cookies)
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] == "newadmin"

    @pytest.mark.parametrize(
        ("method", "path", "body", "cookies", "expected"),
        [
            (
                "POST",
                "/api/admin/users/create",
                {"username": "newadmin", "role": "admin"},
                {},
                (403,),
            ),
            (
                "POST",
                "/api/admin/users/create",
                {"username": "newadmin", "role": "admin"},
                {"rootcoz_username": "regular"},
                (401, 403),
            ),
            (
                "GET",
                "/api/admin/users",
                None,
                {"rootcoz_username": "regular"},
                (401, 403),
            ),
        ],
    )
    def test_admin_endpoints_require_admin(
        self, client, method, path, body, cookies, expected
    ):
        resp = client.request(method, path, json=body, cookies=cookies)
        assert resp.status_code in expected

    @pytest.mark.parametrize(
        ("target", "expected"), [("admin", 400), ("nonexistent", 404)]
    )
    def test_delete_user_errors(self, client, target, expected):
        cookies = _admin_login(client)
        assert (
            client.delete(f"/api/admin/users/{target}", cookies=cookies).status_code
            == expected
        )


class TestJobDeleteAdminOnly:
    def test_delete_job_admin_only(self, client):
        assert client.delete("/results/fake-job-id").status_code in (401, 403)
        assert client.delete(
            "/results/fake-job-id", cookies={"rootcoz_username": "regular"}
        ).status_code in (401, 403)
        cookies = _admin_login(client)
        # Job does not exist -> 404, not 403.
        assert client.delete("/results/fake-job-id", cookies=cookies).status_code == 404

    def test_bulk_delete_admin_only(self, client):
        payload = {"job_ids": ["a", "b"]}
        assert client.request(
            "DELETE", "/api/results/bulk", json=payload
        ).status_code in (
            401,
            403,
        )
        assert client.request(
            "DELETE",
            "/api/results/bulk",
            json=payload,
            cookies={"rootcoz_username": "regular"},
        ).status_code in (401, 403)

        cookies = _admin_login(client)
        resp = client.request(
            "DELETE",
            "/api/results/bulk",
            json={"job_ids": ["nonexistent-1", "nonexistent-2"]},
            cookies=cookies,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["deleted"] == []
        assert len(data["failed"]) == 2
        assert data["total"] == 2

        empty = client.request(
            "DELETE", "/api/results/bulk", json={"job_ids": []}, cookies=cookies
        )
        assert empty.status_code == 422


class TestBearerTokenAuth:
    def test_bearer_admin_keys(self, client):
        """Bootstrap ADMIN_KEY and DB admin API key both grant admin access."""
        boot = client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {_ADMIN_KEY}"}
        )
        assert boot.status_code == 200
        assert boot.json()["is_admin"] is True

        created = client.post(
            "/api/admin/users/create",
            json={"username": "admin-key-user", "role": "admin"},
            headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
        )
        assert created.status_code == 200
        api_key = created.json()["api_key"]
        db_admin = client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {api_key}"}
        )
        assert db_admin.status_code == 200
        assert db_admin.json()["username"] == "admin-key-user"
        assert db_admin.json()["is_admin"] is True
        assert db_admin.json()["role"] == "admin"

    def test_bearer_nonadmin_api_key_sets_username(self, client, temp_db_path):
        raw_key = storage.generate_api_key()
        key_hash = storage.hash_api_key(raw_key)

        async def _insert():
            async with aiosqlite.connect(temp_db_path) as db:
                await db.execute(
                    "INSERT INTO users (username, api_key_hash, role) VALUES (?, ?, 'reviewer')",
                    ("nonadmin-key-user", key_hash),
                )
                await db.commit()

        asyncio.run(_insert())
        resp = client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {raw_key}"}
        )
        assert resp.status_code == 200
        assert resp.json()["username"] == "nonadmin-key-user"
        assert resp.json()["is_admin"] is False
        assert resp.json()["role"] == "reviewer"

    def test_bearer_invalid_key(self, client):
        resp = client.get(
            "/api/auth/me", headers={"Authorization": "Bearer invalid-key"}
        )
        assert resp.status_code == 401


class TestChangeUserRole:
    def test_promote_and_demote_preserve_existing_key(self, client):
        """Promote user->admin, demote admin->operator, and demote last DB admin->reviewer."""
        cookies = _admin_login(client)
        reg = client.post("/api/auth/register", json={"username": "promoteuser"})
        assert reg.status_code == 200
        old_key = reg.json()["api_key"]

        # Promote to admin — existing key preserved, no new key returned.
        prom = client.put(
            "/api/admin/users/promoteuser/role",
            json={"role": "admin"},
            cookies=cookies,
        )
        assert prom.status_code == 200
        assert prom.json()["role"] == "admin"
        assert "api_key" not in prom.json()
        login_admin = client.post(
            "/api/auth/login", json={"username": "promoteuser", "api_key": old_key}
        )
        assert login_admin.status_code == 200
        assert login_admin.json()["is_admin"] is True

        # Demote to operator — key still works with updated role.
        dem_op = client.put(
            "/api/admin/users/promoteuser/role",
            json={"role": "operator"},
            cookies=cookies,
        )
        assert dem_op.status_code == 200
        assert dem_op.json()["role"] == "operator"
        login_op = client.post(
            "/api/auth/login", json={"username": "promoteuser", "api_key": old_key}
        )
        assert login_op.status_code == 200
        assert login_op.json()["is_admin"] is False
        assert login_op.json()["role"] == "operator"

        # Demoting the last DB admin is allowed because bootstrap ADMIN_KEY remains.
        client.post(
            "/api/admin/users/create",
            json={"username": "onlyadmin", "role": "admin"},
            cookies=cookies,
        )
        dem_last = client.put(
            "/api/admin/users/onlyadmin/role",
            json={"role": "reviewer"},
            cookies=cookies,
        )
        assert dem_last.status_code == 200
        assert dem_last.json()["role"] == "reviewer"

    @pytest.mark.parametrize(
        ("as_admin", "target", "body", "expected"),
        [
            (False, "someone", {"role": "admin"}, (401, 403)),
            (True, "admin", {"role": "reviewer"}, (400,)),
            (True, "alreadyadmin", {"role": "admin"}, (400,)),
            (True, "someone", {}, (400,)),
            (True, "nonexistent", {"role": "admin"}, (404,)),
        ],
    )
    def test_change_role_errors(self, client, as_admin, target, body, expected):
        if as_admin:
            cookies = _admin_login(client)
            if target == "alreadyadmin":
                client.post(
                    "/api/admin/users/create",
                    json={"username": "alreadyadmin", "role": "admin"},
                    cookies=cookies,
                )
        else:
            cookies = {"rootcoz_username": "regular"}

        resp = client.put(f"/api/admin/users/{target}/role", json=body, cookies=cookies)
        assert resp.status_code in expected


class TestUserTokens:
    def test_save_get_and_encrypt_at_rest(self, client, temp_db_path):
        """Tokens (including ATOA/ATST SA tokens) round-trip and are encrypted in SQLite."""
        cookies = _register_user(client, "tokenuser")
        resp = client.put(
            "/api/user/tokens",
            json={
                "github_token": "ghp_secret_value",
                "jira_email": "a@b.com",
                "jira_token": "jira_tok",
                "jira_sa_token": "ATOA-user-secret",
            },
            cookies=cookies,
        )
        assert resp.status_code == 200
        assert client.get("/api/user/tokens", cookies=cookies).json() == {
            "github_token": "ghp_secret_value",
            "jira_email": "a@b.com",
            "jira_token": "jira_tok",
            "jira_sa_token": "ATOA-user-secret",
            "gitlab_token_set": False,
        }

        # ATST-prefixed scoped SA token is also accepted.
        assert (
            client.put(
                "/api/user/tokens",
                json={"jira_sa_token": "ATST-user-token"},
                cookies=cookies,
            ).status_code
            == 200
        )
        assert (
            client.get("/api/user/tokens", cookies=cookies).json()["jira_sa_token"]
            == "ATST-user-token"
        )

        # Raw DB column must be encrypted, never plaintext.
        async def raw_github_token():
            async with aiosqlite.connect(temp_db_path) as db:
                cursor = await db.execute(
                    "SELECT github_token_enc FROM users WHERE username = 'tokenuser'"
                )
                row = await cursor.fetchone()
                return row[0] if row else None

        raw = asyncio.run(raw_github_token())
        assert raw is not None and raw != "ghp_secret_value" and raw.startswith("enc:")

    def test_partial_save_clear_null_and_omitted_body(self, client):
        """Partial updates keep sibling fields; empty/null clears without storing 'None' (#294)."""
        cookies = _register_user(client, "partialuser")
        initial = {
            "github_token": "ghp_orig",
            "jira_email": "orig@test.com",
            "jira_token": "jira_orig",
            "jira_sa_token": "ATOA-orig",
        }
        assert (
            client.put("/api/user/tokens", json=initial, cookies=cookies).status_code
            == 200
        )

        # Omitted body saves nothing and leaves all fields untouched.
        empty = client.put("/api/user/tokens", json={}, cookies=cookies)
        assert empty.status_code == 200
        assert empty.json() == {"ok": True, "saved": False}
        assert client.get("/api/user/tokens", cookies=cookies).json() == {
            **initial,
            "gitlab_token_set": False,
        }

        # Partial update & single-field empty-string clear leave siblings intact.
        assert (
            client.put(
                "/api/user/tokens",
                json={"github_token": "ghp_updated", "jira_sa_token": ""},
                cookies=cookies,
            ).json()["saved"]
            is True
        )
        assert client.get("/api/user/tokens", cookies=cookies).json() == {
            "github_token": "ghp_updated",
            "jira_email": "orig@test.com",
            "jira_token": "jira_orig",
            "jira_sa_token": "",
            "gitlab_token_set": False,
        }

        # Null clears without storing literal "None", and stays cleared on next partial save.
        assert (
            client.put(
                "/api/user/tokens",
                json={"jira_token": None, "jira_email": None},
                cookies=cookies,
            ).status_code
            == 200
        )
        client.put("/api/user/tokens", json={"github_token": "ghp_v2"}, cookies=cookies)
        after_null = client.get("/api/user/tokens", cookies=cookies).json()
        assert after_null == {
            "github_token": "ghp_v2",
            "jira_email": "",
            "jira_token": "",
            "jira_sa_token": "",
            "gitlab_token_set": False,
        }
        assert "None" not in json.dumps(after_null)

        # Clearing all fields with empty strings succeeds.
        cleared = client.put(
            "/api/user/tokens",
            json={
                "github_token": "",
                "jira_email": "",
                "jira_token": "",
                "jira_sa_token": "",
            },
            cookies=cookies,
        )
        assert cleared.status_code == 200 and cleared.json()["saved"] is True
        assert client.get("/api/user/tokens", cookies=cookies).json() == {
            "github_token": "",
            "jira_email": "",
            "jira_token": "",
            "jira_sa_token": "",
            "gitlab_token_set": False,
        }

    @pytest.mark.parametrize("clear_value", ["", None], ids=["empty-str", "null"])
    def test_gitlab_token_encrypted_write_only_preserved_cleared_and_audited(
        self, client, temp_db_path, clear_value
    ):
        """gitlab_token is encrypted at rest, write-only on GET, preserved on partial PUT, clearable, and safely audited."""
        secret = "glpat-super-secret-value"  # pragma: allowlist secret
        cookies = _register_user(client, "gitlabuser")

        save_resp = client.put(
            "/api/user/tokens", json={"gitlab_token": secret}, cookies=cookies
        )
        assert save_resp.status_code == 200 and save_resp.json()["saved"] is True

        # Stored encrypted in SQLite, never plaintext.
        async def raw_gitlab_enc() -> str | None:
            async with aiosqlite.connect(temp_db_path) as db:
                cursor = await db.execute(
                    "SELECT gitlab_token_enc FROM users WHERE username = 'gitlabuser'"
                )
                row = await cursor.fetchone()
                return row[0] if row else None

        enc = asyncio.run(raw_gitlab_enc())
        assert enc is not None and enc != secret and enc.startswith("enc:")

        # GET returns boolean indicator only — never the raw gitlab_token key or value.
        get_resp = client.get("/api/user/tokens", cookies=cookies)
        assert get_resp.status_code == 200
        body = get_resp.json()
        assert body["gitlab_token_set"] is True
        assert "gitlab_token" not in body
        assert secret not in get_resp.text

        # Partial update omitting gitlab_token preserves it.
        assert (
            client.put(
                "/api/user/tokens",
                json={"github_token": "ghp_sibling"},
                cookies=cookies,
            ).status_code
            == 200
        )
        after_partial = client.get("/api/user/tokens", cookies=cookies).json()
        assert after_partial["gitlab_token_set"] is True
        assert (
            asyncio.run(storage.get_user_tokens("gitlabuser"))["gitlab_token"] == secret
        )

        # Clearing with "" or None removes gitlab_token.
        assert (
            client.put(
                "/api/user/tokens",
                json={"gitlab_token": clear_value},
                cookies=cookies,
            ).status_code
            == 200
        )
        after_clear = client.get("/api/user/tokens", cookies=cookies).json()
        assert after_clear["gitlab_token_set"] is False
        assert "gitlab_token" not in after_clear
        assert asyncio.run(storage.get_user_tokens("gitlabuser"))["gitlab_token"] == ""

        # Audit trail records set & delete with field="gitlab_token" and NEVER the secret.
        set_events = [
            e
            for e in _audit_rows("user.tracker_token_set")
            if e["details"].get("field") == "gitlab_token"
        ]
        del_events = [
            e
            for e in _audit_rows("user.tracker_token_delete")
            if e["details"].get("field") == "gitlab_token"
        ]
        assert len(set_events) == 1 and set_events[0]["actor"] == "gitlabuser"
        assert len(del_events) == 1 and del_events[0]["actor"] == "gitlabuser"

        async def all_audit_text() -> str:
            async with aiosqlite.connect(temp_db_path) as db:
                cursor = await db.execute(
                    "SELECT action, actor, target_id, outcome, details FROM audit_events"
                )
                return json.dumps(await cursor.fetchall())

        assert secret not in asyncio.run(all_audit_text())

    @pytest.mark.parametrize(
        ("method", "body", "cookies"),
        [
            ("GET", None, {}),
            ("PUT", {"github_token": "x"}, {}),
            ("GET", None, {"rootcoz_username": "ghost"}),
            ("PUT", {"github_token": "x"}, {"rootcoz_username": "ghost"}),
        ],
    )
    def test_tokens_require_session(self, client, method, body, cookies):
        resp = client.request(method, "/api/user/tokens", json=body, cookies=cookies)
        assert resp.status_code == 401

    def test_non_string_field_rejected(self, client):
        cookies = _register_user(client, "badtype")
        resp = client.put(
            "/api/user/tokens", json={"github_token": 12345}, cookies=cookies
        )
        assert resp.status_code == 400
        assert "github_token" in resp.json()["detail"]


class TestAdminDeleteComment:
    def test_comment_deletion_ownership_and_admin_override(self, client):
        result_data = {
            "status": "completed",
            "summary": "",
            "failures": [
                {
                    "test_name": "test_foo",
                    "error": "err",
                    "analysis": {"classification": "CODE ISSUE"},
                }
            ],
        }
        asyncio.run(
            storage.save_result(
                "test-job-1", "http://jenkins/1", "completed", result_data
            )
        )
        comment_id = asyncio.run(
            storage.add_comment(
                job_id="test-job-1",
                test_name="test_foo",
                comment="alice's comment",
                username="alice",
            )
        )

        # Another regular user cannot delete alice's comment.
        bob_cookies = _register_user(client, "bob")
        assert (
            client.delete(
                f"/results/test-job-1/comments/{comment_id}", cookies=bob_cookies
            ).status_code
            == 404
        )

        # Admin can delete another user's comment.
        admin_cookies = _admin_login(client)
        assert (
            client.delete(
                f"/results/test-job-1/comments/{comment_id}", cookies=admin_cookies
            ).status_code
            == 200
        )


class TestUserTracking:
    def test_regular_user_tracked(self, client):
        cookies = _register_user(client, "trackeduser")
        client.get("/api/auth/me", cookies=cookies)
        _wait_for_user_tracked(client, "trackeduser")


class TestSessionRenewal:
    """Storage and middleware sliding-window session renewal tests."""

    @staticmethod
    def _set_expiry(db_path, token: str, expires_at: str) -> None:
        token_hash = storage._hash_session_token(token)

        async def update():
            async with aiosqlite.connect(db_path) as db:
                await db.execute(
                    "UPDATE sessions SET expires_at = ? WHERE token = ?",
                    (expires_at, token_hash),
                )
                await db.commit()

        asyncio.run(update())

    @staticmethod
    def _get_expiry(db_path, token: str) -> str | None:
        token_hash = storage._hash_session_token(token)

        async def fetch():
            async with aiosqlite.connect(db_path) as db:
                cursor = await db.execute(
                    "SELECT expires_at FROM sessions WHERE token = ?",
                    (token_hash,),
                )
                row = await cursor.fetchone()
                return row[0] if row else None

        return asyncio.run(fetch())

    def test_renew_session_storage(self, _init_db, temp_db_path):
        async def run():
            assert await storage.renew_session("nonexistent-token-abc123") is False

            token = await storage.create_session("admin", is_admin=True, ttl_hours=1)
            token_hash = storage._hash_session_token(token)
            async with aiosqlite.connect(temp_db_path) as db:
                orig = (
                    await (
                        await db.execute(
                            "SELECT expires_at FROM sessions WHERE token = ?",
                            (token_hash,),
                        )
                    ).fetchone()
                )[0]

            assert await storage.renew_session(token) is True
            session = await storage.get_session(token)
            assert (
                session is not None
                and session["username"] == "admin"
                and session["is_admin"]
            )

            async with aiosqlite.connect(temp_db_path) as db:
                renewed = (
                    await (
                        await db.execute(
                            "SELECT expires_at FROM sessions WHERE token = ?",
                            (token_hash,),
                        )
                    ).fetchone()
                )[0]
            assert renewed > orig

        with patch.object(storage, "DB_PATH", temp_db_path):
            asyncio.run(run())

    def test_middleware_sliding_window_renewal(self, client, temp_db_path):
        """Skips renewal when >50% TTL remains; renews cookie + DB when <50% remains."""
        session_cookie = _admin_login(client).get("rootcoz_session")
        assert session_cookie

        # > 50% TTL remaining (fresh 8h session) -> skipped (no Set-Cookie).
        fresh_resp = client.get(
            "/api/auth/me", cookies={"rootcoz_session": session_cookie}
        )
        assert fresh_resp.status_code == 200
        assert fresh_resp.cookies.get("rootcoz_session") is None

        # < 50% TTL remaining (1h left) -> renews cookie (same token) and DB expires_at.
        shortened = (datetime.now(UTC) + timedelta(hours=1)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self._set_expiry(temp_db_path, session_cookie, shortened)

        renewed_resp = client.get(
            "/api/auth/me", cookies={"rootcoz_session": session_cookie}
        )
        assert renewed_resp.status_code == 200
        assert renewed_resp.cookies.get("rootcoz_session") == session_cookie
        assert self._get_expiry(temp_db_path, session_cookie) > shortened

    def test_expired_session_rejected_and_not_renewed(self, client, temp_db_path):
        session_cookie = _admin_login(client).get("rootcoz_session")
        assert session_cookie
        self._set_expiry(temp_db_path, session_cookie, "2000-01-01 00:00:00")

        resp = client.get("/api/auth/me", cookies={"rootcoz_session": session_cookie})
        assert resp.status_code == 401
        assert "rootcoz_session" not in resp.cookies
        assert self._get_expiry(temp_db_path, session_cookie) == "2000-01-01 00:00:00"


class TestProxyHeaders:
    """Tests for X-Forwarded-User handling via TRUST_PROXY_HEADERS."""

    @staticmethod
    def _user_row(username: str) -> dict | None:
        async def fetch():
            async with storage._connect_db() as db:
                cursor = await db.execute(
                    "SELECT api_key_hash, status, role, created_via"
                    " FROM users WHERE username = ?",
                    (username,),
                )
                row = await cursor.fetchone()
                return dict(row) if row else None

        return asyncio.run(fetch())

    def test_first_proxy_request_provisions_keyless_account_and_audits(
        self, temp_db_path
    ):
        """First proxy request sets cookie, provisions keyless DB row, audits role, and serves API."""
        for c in make_app_client(temp_db_path, {"TRUST_PROXY_HEADERS": "true"}):
            headers = {"X-Forwarded-User": "sso-newcomer"}
            me = c.get("/api/auth/me", headers=headers)
            assert me.status_code == 200
            assert me.json()["username"] == "sso-newcomer"
            assert me.json()["is_admin"] is False
            assert me.json()["role"] == "reviewer"
            assert me.cookies.get("rootcoz_username") == "sso-newcomer"
            assert c.get("/api/dashboard", headers=headers).status_code == 200

            assert self._user_row("sso-newcomer") == {
                "api_key_hash": None,
                "status": "active",
                "role": "reviewer",
                "created_via": "proxy",
            }
            events = _audit_rows("auth.proxy_provisioned")
            assert len(events) == 1
            assert events[0]["actor"] == "sso-newcomer"
            assert events[0]["actor_role"] == "reviewer"
            assert events[0]["details"] == {
                "status": "active",
                "created_via": "proxy",
                "role": "reviewer",
            }

            # /api/auth/needs-key echoes the lower-cased proxy username.
            needs = c.get(
                "/api/auth/needs-key", headers={"X-Forwarded-User": "SomeUser"}
            )
            assert needs.status_code == 200
            assert needs.json() == {"needs_key": False, "username": "someuser"}

    def test_proxy_disabled_cookie_only_and_empty_header(self, client, temp_db_path):
        """Disabled setting, cookie-only, and blank proxy headers all return 401."""
        assert (
            client.get(
                "/api/auth/me", headers={"X-Forwarded-User": "sso-user"}
            ).status_code
            == 401
        )
        for c in make_app_client(temp_db_path, {"TRUST_PROXY_HEADERS": "true"}):
            assert (
                c.get(
                    "/api/auth/me", cookies={"rootcoz_username": "cookie-user"}
                ).status_code
                == 401
            )
            assert (
                c.get("/api/auth/me", headers={"X-Forwarded-User": "  "}).status_code
                == 401
            )

    def test_existing_account_keeps_role_provenance_and_legacy_rootcoz_prefix(
        self, temp_db_path
    ):
        """Existing DB rows keep role/provenance; pre-existing rootcoz-* rows still authenticate."""
        for c in make_app_client(temp_db_path, {"TRUST_PROXY_HEADERS": "true"}):
            c.post(
                "/api/admin/users/create",
                json={"username": "sso-operator", "role": "operator"},
                headers={"Authorization": f"Bearer {_ADMIN_KEY}"},
            )
            resp = c.get("/api/auth/me", headers={"X-Forwarded-User": "sso-operator"})
            assert resp.status_code == 200
            assert resp.json()["role"] == "operator"
            assert self._user_row("sso-operator")["created_via"] == "admin"

            # Pre-existing legacy rootcoz-legacy row authenticates via proxy.
            with sqlite3.connect(storage.DB_PATH) as conn:
                conn.execute(
                    "INSERT INTO users (username, role, status, created_via)"
                    " VALUES ('rootcoz-legacy', 'reviewer', 'active', 'admin')"
                )
            legacy = c.get(
                "/api/auth/me", headers={"X-Forwarded-User": "rootcoz-legacy"}
            )
            assert legacy.status_code == 200
            assert legacy.json()["username"] == "rootcoz-legacy"

    def test_parallel_first_requests_all_authenticate(self, temp_db_path):
        """Concurrent first proxy requests all return 200 and insert exactly 1 row."""
        for c in make_app_client(temp_db_path, {"TRUST_PROXY_HEADERS": "true"}):

            def call(_: int, client=c) -> int:
                return client.get(
                    "/api/auth/me", headers={"X-Forwarded-User": "race-user"}
                ).status_code

            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                assert list(pool.map(call, range(4))) == [200, 200, 200, 200]

            async def count():
                async with storage._connect_db() as db:
                    cursor = await db.execute(
                        "SELECT COUNT(*) AS n FROM users WHERE username = 'race-user'"
                    )
                    return (await cursor.fetchone())["n"]

            assert asyncio.run(count()) == 1

    @pytest.mark.parametrize(
        ("username", "extra_env", "expected_reason"),
        [
            ("admin", {}, None),
            ("rootcoz-ai", {}, None),
            ("rootcoz-new", {}, "unusable_name"),
            ("x", {"REQUIRE_APPROVAL": "true"}, "unusable_name"),
            ("mallory", {"ALLOWED_USERS": "alice"}, "not_allowed"),
        ],
    )
    def test_refused_proxy_names_never_provision(
        self, temp_db_path, username, extra_env, expected_reason
    ):
        """Reserved, brand-new rootcoz-*, malformed, and off-list names return 401 with no row."""
        env = {"TRUST_PROXY_HEADERS": "true", **extra_env}
        for c in make_app_client(temp_db_path, env):
            assert (
                c.get(
                    "/api/auth/me", headers={"X-Forwarded-User": username}
                ).status_code
                == 401
            )
            assert self._user_row(username) is None
            if expected_reason:
                refusals = _audit_rows("auth.proxy_provision_refused")
                assert refusals and refusals[0]["actor"] == username
                assert refusals[0]["outcome"] == "denied"
                assert refusals[0]["details"]["reason"] == expected_reason

    def test_refused_proxy_audit_is_throttled(self, temp_db_path):
        """Repeated off-list refusals stay 401/no-cookie while capping audit rows per minute."""
        env = {
            "TRUST_PROXY_HEADERS": "true",
            "ALLOWED_USERS": "alice",
            "AUDIT_AUTH_FAILURE_MAX_PER_MINUTE": "1",
        }
        for c in make_app_client(temp_db_path, env):
            for _ in range(4):
                assert (
                    c.get(
                        "/api/auth/me", headers={"X-Forwarded-User": "mallory"}
                    ).status_code
                    == 401
                )
            login = c.get(
                "/login",
                headers={"X-Forwarded-User": "mallory", "Accept": "text/html"},
                follow_redirects=False,
            )
            _assert_spa_page(login)
            assert login.cookies.get("rootcoz_username") is None
            assert login.cookies.get("rootcoz_session") is None
            assert len(_audit_rows("auth.proxy_provision_refused")) == 1
            assert self._user_row("mallory") is None

    @pytest.mark.parametrize(
        ("require_approval", "expected_status", "expected_location"),
        [
            ("true", "pending", "/pending"),
            ("false", "active", "/"),
        ],
    )
    def test_proxy_login_provisions_and_redirects_by_approval(
        self, temp_db_path, require_approval, expected_status, expected_location
    ):
        """GET /login provisions pending or active account, redirects, and audits; admin/no-header stay put."""
        env = {"TRUST_PROXY_HEADERS": "true", "REQUIRE_APPROVAL": require_approval}
        for c in make_app_client(temp_db_path, env):
            # No header -> stays on SPA shell.
            _assert_spa_page(c.get("/login", follow_redirects=False))
            # Reserved admin variants never redirect or set cookie.
            for variant in ("admin", "Admin", "ADMIN"):
                r = c.get(
                    "/login",
                    headers={"X-Forwarded-User": variant},
                    follow_redirects=False,
                )
                assert r.status_code != 303
                assert r.cookies.get("rootcoz_username") is None

            headers = {"accept": "text/html", "X-Forwarded-User": "newcomer"}
            resp = c.get("/login", headers=headers, follow_redirects=False)
            assert resp.status_code == 303
            assert resp.headers["location"] == expected_location
            if expected_status == "active":
                assert resp.cookies.get("rootcoz_username") == "newcomer"
            else:
                landed = c.get(
                    expected_location, headers=headers, follow_redirects=False
                )
                _assert_spa_page(landed)
                assert "awaiting admin approval" not in landed.text
                # Direct API call for a new proxy user under approval returns 403.
                assert (
                    c.get(
                        "/api/auth/me", headers={"X-Forwarded-User": "sso-pending-api"}
                    ).status_code
                    == 403
                )
                assert self._user_row("sso-pending-api")["status"] == "pending"

            row = self._user_row("newcomer")
            assert row is not None and row["status"] == expected_status
            provisioned = [
                e
                for e in _audit_rows("auth.proxy_provisioned")
                if e["target_id"] == "newcomer"
            ]
            assert len(provisioned) == 1
            assert provisioned[0]["details"]["status"] == expected_status

    def test_login_redirect_shares_eligibility_and_account_status_rules(
        self, temp_db_path
    ):
        """/login and provisioning refuse the same names; existing status governs redirects."""
        env = build_test_env(
            DB_PATH=str(temp_db_path),
            SECURE_COOKIES="false",
            TRUST_PROXY_HEADERS="true",
            ALLOWED_USERS="sso-listed,alice@example.com",
        )
        refused = {"sso-offlist": "not_allowed", "alice@example.com": "unusable_name"}
        for c in make_app_client(temp_db_path, env):
            listed = {"X-Forwarded-User": "sso-listed"}
            ok = c.get("/login", headers=listed, follow_redirects=False)
            assert (ok.status_code, ok.headers["location"]) == (303, "/")
            assert c.get("/api/auth/me", headers=listed).status_code == 200

            for name in refused:
                html = {"accept": "text/html", "X-Forwarded-User": name}
                bounce = c.get("/", headers=html, follow_redirects=False)
                assert (bounce.status_code, bounce.headers["location"]) == (
                    303,
                    "/login",
                )
                stayed = c.get("/login", headers=html, follow_redirects=False)
                assert stayed.status_code != 303
                assert stayed.cookies.get("rootcoz_username") is None
                assert (
                    c.get(
                        "/api/auth/me", headers={"X-Forwarded-User": name}
                    ).status_code
                    == 401
                )

            assert {
                (e["actor"], e["details"]["reason"])
                for e in _audit_rows("auth.proxy_provision_refused")
            } == set(refused.items())

        # Under REQUIRE_APPROVAL=true, existing active redirects to / and rejected stays put.
        for c in make_app_client(
            temp_db_path, {"TRUST_PROXY_HEADERS": "true", "REQUIRE_APPROVAL": "true"}
        ):
            asyncio.run(storage.create_user("sso-approved", status="active"))
            asyncio.run(storage.create_user("sso-refused", status="rejected"))
            active = c.get(
                "/login",
                headers={"X-Forwarded-User": "sso-approved"},
                follow_redirects=False,
            )
            assert (active.status_code, active.headers["location"]) == (303, "/")
            rejected = c.get(
                "/login",
                headers={"X-Forwarded-User": "sso-refused"},
                follow_redirects=False,
            )
            assert rejected.status_code != 303

    @pytest.mark.parametrize("case", ["active", "stranger", "pending", "disabled"])
    def test_existing_account_outside_allow_list_on_login(self, temp_db_path, case):
        """ALLOWED_USERS bounds creation; existing rows outside it follow their own status."""
        env = {
            "TRUST_PROXY_HEADERS": "true",
            "ALLOWED_USERS": "allowed-only",
            "REQUIRE_APPROVAL": "true" if case == "pending" else "false",
        }
        for c in make_app_client(temp_db_path, env):
            if case == "active":
                asyncio.run(storage.create_user("reader", status="active"))
                headers = {"X-Forwarded-User": "reader"}
                login = c.get("/login", headers=headers, follow_redirects=False)
                assert (login.status_code, login.headers["location"]) == (303, "/")
                assert c.get("/api/auth/me", headers=headers).status_code == 200
                assert _audit_rows("auth.proxy_provision_refused") == []
            elif case == "stranger":
                resp = c.get(
                    "/login",
                    headers={"X-Forwarded-User": "stranger"},
                    follow_redirects=False,
                )
                _assert_spa_page(resp)
                assert self._user_row("stranger") is None
                refusals = _audit_rows("auth.proxy_provision_refused")
                assert len(refusals) == 1
                assert refusals[0]["details"]["reason"] == "not_allowed"
            elif case == "pending":
                asyncio.run(storage.create_user("reader", status="pending"))
                login = c.get(
                    "/login",
                    headers={"X-Forwarded-User": "reader"},
                    follow_redirects=False,
                )
                assert (login.status_code, login.headers["location"]) == (
                    303,
                    "/pending",
                )
            else:
                asyncio.run(storage.create_user("reader", status="active"))
                with sqlite3.connect(storage.DB_PATH) as conn:
                    conn.execute(
                        "UPDATE users SET disabled = 1 WHERE username = 'reader'"
                    )
                headers = {"X-Forwarded-User": "reader"}
                _assert_spa_page(
                    c.get("/login", headers=headers, follow_redirects=False)
                )
                assert c.get("/api/auth/me", headers=headers).status_code == 401

    def test_session_takes_precedence_over_proxy_header(self, temp_db_path):
        """Existing session overrides X-Forwarded-User on both /api/auth/me and /login."""
        for c in make_app_client(temp_db_path, {"TRUST_PROXY_HEADERS": "true"}):
            cookies = _admin_login(c)
            me = c.get(
                "/api/auth/me",
                headers={"X-Forwarded-User": "sso-user"},
                cookies=cookies,
            )
            assert me.status_code == 200
            assert me.json()["username"] == "admin" and me.json()["is_admin"] is True

            login = c.get(
                "/login",
                headers={"X-Forwarded-User": "header_user"},
                cookies=cookies,
                follow_redirects=False,
            )
            assert login.status_code != 303
            assert login.cookies.get("rootcoz_username") != "header_user"


# -- RBAC Four-Role Tests ----------------------------------------------------

_RBAC_PERMISSION_CASES = [
    # Viewer allowed read-only endpoints
    ("viewer", "GET", "/api/dashboard", None, 200, None),
    # Viewer denied on reviewer-guarded routes (#289)
    (
        "viewer",
        "POST",
        "/results/job-v/preview-github-issue",
        {"test_name": "t1"},
        403,
        "reviewer",
    ),
    (
        "viewer",
        "POST",
        "/results/job-v/preview-jira-bug",
        {"test_name": "t1"},
        403,
        "reviewer",
    ),
    (
        "viewer",
        "POST",
        "/results/job-v/create-github-issue",
        {"test_name": "t1", "title": "t", "body": "b"},
        403,
        "reviewer",
    ),
    (
        "viewer",
        "POST",
        "/results/job-v/create-jira-bug",
        {"test_name": "t1", "title": "t", "body": "b"},
        403,
        "reviewer",
    ),
    (
        "viewer",
        "PUT",
        "/results/job-v/reviewed",
        {"test_name": "t1", "reviewed": True},
        403,
        "reviewer",
    ),
    ("viewer", "PUT", "/results/job-v/tags", {"tags": ["smoke"]}, 403, "reviewer"),
    (
        "viewer",
        "PUT",
        "/api/user/tokens",
        {"github_token": "ghp_test"},
        403,
        "reviewer",
    ),
    # Viewer denied on chat, analyze, re-analyze, delete, admin SSE
    (
        "viewer",
        "POST",
        "/api/chat/fake-job-id/init",
        {"ai_provider": "claude", "ai_model": "sonnet-4"},
        403,
        None,
    ),
    (
        "viewer",
        "POST",
        "/analyze",
        {"type": "file", "raw_xml": "<testsuites/>"},
        403,
        None,
    ),
    ("viewer", "POST", "/re-analyze/fake-job-id", {"type": "file"}, 403, None),
    ("viewer", "DELETE", "/results/fake-id", None, 403, None),
    ("viewer", "GET", "/api/admin/token-usage/stream", None, 403, None),
    # Reviewer denied on operator/admin routes
    (
        "reviewer",
        "POST",
        "/analyze",
        {"type": "file", "raw_xml": "<testsuites/>"},
        403,
        "operator",
    ),
    ("reviewer", "POST", "/re-analyze/fake-job-id", {"type": "file"}, 403, "operator"),
    ("reviewer", "DELETE", "/results/fake-id", None, 403, None),
    ("reviewer", "GET", "/api/admin/token-usage/stream", None, 403, None),
    # Operator allowed to submit analyses
    ("operator", "POST", "/analyze", _ANALYZE_BODY, 202, None),
]


class TestRBACRoles:
    """Tests for the four-role (viewer/reviewer/operator/admin) RBAC system."""

    @pytest.mark.parametrize(
        ("role", "expected_status"),
        [
            ("viewer", 200),
            ("reviewer", 200),
            ("operator", 200),
            ("superuser", 400),
            ("user", 400),  # Legacy 'user' role rejected
        ],
    )
    def test_admin_create_user_roles(self, client, role, expected_status):
        cookies = _admin_login(client)
        resp = client.post(
            "/api/admin/users/create",
            json={"username": f"u_{role}", "role": role},
            cookies=cookies,
        )
        assert resp.status_code == expected_status
        if expected_status == 200:
            assert resp.json()["role"] == role

    def test_login_and_registration_roles(self, client):
        """Every role is reflected in /api/auth/me; self-registration defaults to reviewer."""
        admin_cookies = _admin_login(client)
        for role in ("viewer", "reviewer", "operator", "admin"):
            _, cookies = _create_user_with_role(
                client, f"role_{role}", role, admin_cookies
            )
            me = client.get("/api/auth/me", cookies=cookies)
            assert me.status_code == 200
            assert me.json()["role"] == role

        reg = client.post("/api/auth/register", json={"username": "newdefault"})
        assert reg.status_code == 200
        assert reg.json()["role"] == "reviewer"

    @pytest.mark.parametrize(
        ("role", "method", "path", "body", "expected_status", "detail_substr"),
        _RBAC_PERMISSION_CASES,
    )
    def test_rbac_permission_matrix(
        self, client, role, method, path, body, expected_status, detail_substr
    ):
        _, cookies = _create_user_with_role(client, f"mat_{role}", role)
        resp = client.request(method, path, json=body, cookies=cookies)
        assert resp.status_code == expected_status
        if detail_substr:
            assert detail_substr in resp.json()["detail"].lower()

    def test_viewer_can_enrich_comments(self, client):
        """enrich-comments is read-only, so viewers keep live badge enrichment (#289)."""
        _, viewer_cookies = _create_user_with_role(client, "viewer_enrich", "viewer")
        resp = client.get("/results/job-v/enrich-comments", cookies=viewer_cookies)
        assert resp.status_code == 200
        assert resp.json() == {"enrichments": {}, "failed": False}

    def test_operator_job_ownership_reanalyze_and_viewer_comment_denial(self, client):
        """Operator can delete own job and re-analyze another's, cannot delete another's; viewer cannot comment."""
        admin_cookies = _admin_login(client)
        _, op1_cookies = _create_user_with_role(
            client, "op_owner", "operator", admin_cookies
        )
        _, op2_cookies = _create_user_with_role(
            client, "op_other", "operator", admin_cookies
        )
        _, viewer_cookies = _create_user_with_role(
            client, "viewer_no", "viewer", admin_cookies
        )

        submit = client.post("/analyze", json=_ANALYZE_BODY, cookies=op1_cookies)
        assert submit.status_code == 202
        job_id = submit.json()["job_id"]
        _wait_for_analysis(client, job_id, op1_cookies)

        # Viewer cannot comment on the job.
        assert (
            client.post(
                f"/results/{job_id}/comments",
                json={"test_name": "t1", "comment": "hello"},
                cookies=viewer_cookies,
            ).status_code
            == 403
        )
        # Another operator cannot delete op1's job, but CAN re-analyze it.
        assert (
            client.delete(f"/results/{job_id}", cookies=op2_cookies).status_code == 403
        )
        reanalyze = client.post(f"/re-analyze/{job_id}", json={}, cookies=op2_cookies)
        assert reanalyze.status_code == 202 and "job_id" in reanalyze.json()

        # Owner operator can delete own job.
        assert (
            client.delete(f"/results/{job_id}", cookies=op1_cookies).status_code == 200
        )

    def test_role_change_invalidates_sessions(self, client):
        """Changing a user's role invalidates all their existing sessions."""
        admin_cookies = _admin_login(client)
        _, op_cookies = _create_user_with_role(
            client, "session_inv", "operator", admin_cookies
        )
        assert (
            client.get("/api/auth/me", cookies=op_cookies).json()["role"] == "operator"
        )

        client.put(
            "/api/admin/users/session_inv/role",
            json={"role": "reviewer"},
            cookies=admin_cookies,
        )
        assert client.get("/api/auth/me", cookies=op_cookies).status_code == 401


class TestCookieSameSite:
    """Verify all session cookies use SameSite=Lax (not Strict)."""

    @pytest.mark.parametrize("flow", ["login", "register", "rotate_key"])
    def test_auth_cookies_use_samesite_lax(self, client, flow):
        if flow == "login":
            resp = client.post(
                "/api/auth/login", json={"username": "admin", "api_key": _ADMIN_KEY}
            )
            assert resp.status_code == 200
            assert _get_cookie_samesite(resp, "rootcoz_username") == "lax"
        elif flow == "register":
            resp = client.post("/api/auth/register", json={"username": "samesite_user"})
            assert resp.status_code == 200
            assert _get_cookie_samesite(resp, "rootcoz_username") == "lax"
        else:
            reg = client.post(
                "/api/auth/register", json={"username": "rotate_samesite"}
            )
            assert reg.status_code == 200
            resp = client.post(
                "/api/auth/rotate-key",
                cookies={"rootcoz_session": reg.cookies.get("rootcoz_session")},
            )
            assert resp.status_code == 200
        assert _get_cookie_samesite(resp, "rootcoz_session") == "lax"


class TestAiSessionScoping:
    """Regression tests for server-verified AI session scoping (#618)."""

    @pytest.mark.asyncio
    async def test_session_storage_persists_is_ai_session_flag(self, temp_db_path):
        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()

            regular_token = await storage.create_session("alice")
            ai_token = await storage.create_session("alice", is_ai_session=True)

            regular_session = await storage.get_session(regular_token)
            ai_session = await storage.get_session(ai_token)

            assert regular_session is not None
            assert regular_session["is_ai_session"] is False
            assert ai_session is not None
            assert ai_session["is_ai_session"] is True

    @pytest.mark.asyncio
    async def test_init_db_migrates_legacy_sessions_table_idempotently(
        self, temp_db_path
    ):
        with patch.object(storage, "DB_PATH", temp_db_path):
            async with aiosqlite.connect(temp_db_path) as db:
                await db.execute(
                    """
                    CREATE TABLE sessions (
                        token TEXT PRIMARY KEY,
                        username TEXT NOT NULL,
                        is_admin INTEGER NOT NULL DEFAULT 0,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        expires_at TIMESTAMP NOT NULL
                    )
                    """
                )
                legacy_hash = storage._hash_session_token("legacy-token-value")
                await db.execute(
                    "INSERT INTO sessions (token, username, is_admin, expires_at)"
                    " VALUES (?, ?, ?, datetime('now', '+1 hour'))",
                    (legacy_hash, "legacy_user", 0),
                )
                await db.commit()

            # First init_db() adds is_ai_session/is_tool_session and revokes legacy
            # AI/tool sessions (<=8.5h TTL without SSO); subsequent runs must stay
            # idempotent for post-migration sessions.
            await storage.init_db()
            assert await storage.get_session("legacy-token-value") is None

            post_token = await storage.create_session(
                "legacy_user", is_admin=False, role="reviewer"
            )
            await storage.init_db()

            session = await storage.get_session(post_token)
            assert session is not None
            assert session["username"] == "legacy_user"
            assert session["is_ai_session"] is False
            assert session["is_tool_session"] is False

    @pytest.mark.asyncio
    async def test_create_ai_auth_header_only_marks_ai_session_when_requested(
        self, temp_db_path
    ):
        from rootcoz import main

        with patch.object(storage, "DB_PATH", temp_db_path):
            await storage.init_db()
            await storage.create_admin_user("alice")

            chat_header = await main._create_ai_auth_header("alice")
            admin_chat_header = await main._create_ai_auth_header(
                "alice", is_admin=True
            )
            analysis_header = await main._create_ai_auth_header(
                "alice", is_ai_session=True
            )

            chat_session = await storage.get_session(
                chat_header.removeprefix("Bearer ").strip()
            )
            admin_chat_session = await storage.get_session(
                admin_chat_header.removeprefix("Bearer ").strip()
            )
            analysis_session = await storage.get_session(
                analysis_header.removeprefix("Bearer ").strip()
            )

            assert chat_session is not None and chat_session["is_ai_session"] is False
            assert (
                admin_chat_session is not None
                and admin_chat_session["is_ai_session"] is False
            )
            assert (
                analysis_session is not None
                and analysis_session["is_ai_session"] is True
            )

    def test_auth_middleware_sets_is_ai_session_only_for_ai_sessions(self, client):
        """AuthMiddleware exposes is_ai_session=True only on AI-scoped sessions."""
        from rootcoz.auth import principal as auth_principal
        from rootcoz.main import AuthMiddleware

        probe_app = FastAPI()
        probe_app.add_middleware(AuthMiddleware)

        @probe_app.get("/_probe_ai_session")
        async def _probe(request: Request):
            principal = auth_principal.get_principal(request)
            return {
                "username": principal.username,
                "is_ai_session": principal.is_ai_session,
            }

        api_key, user_cookies = _create_user_with_role(client, "alice", "reviewer")
        ai_token = asyncio.run(storage.create_session("alice", is_ai_session=True))
        chat_token = asyncio.run(storage.create_session("alice", is_ai_session=False))

        cases = [
            ({"headers": {"Authorization": f"Bearer {_ADMIN_KEY}"}}, "admin", False),
            ({"headers": {"Authorization": f"Bearer {api_key}"}}, "alice", False),
            ({"cookies": user_cookies}, "alice", False),
            ({"headers": {"Authorization": f"Bearer {chat_token}"}}, "alice", False),
            ({"headers": {"X-Forwarded-User": "sso-user"}}, "sso-user", False),
            ({"headers": {"Authorization": f"Bearer {ai_token}"}}, "alice", True),
            (
                {
                    "cookies": {"rootcoz_session": ai_token},
                    "headers": {"Authorization": f"Bearer {_ADMIN_KEY}"},
                },
                "admin",
                False,
            ),
            (
                {
                    "cookies": {"rootcoz_session": ai_token},
                    "headers": {"Authorization": f"Bearer {api_key}"},
                },
                "alice",
                False,
            ),
        ]

        with (
            patch.dict(os.environ, {"TRUST_PROXY_HEADERS": "true"}),
            TestClient(probe_app) as probe,
        ):
            clear_settings_cache()
            try:
                for req_kwargs, expected_user, expected_ai in cases:
                    resp = probe.get("/_probe_ai_session", **req_kwargs)
                    assert resp.status_code == 200
                    assert resp.json() == {
                        "username": expected_user,
                        "is_ai_session": expected_ai,
                    }
            finally:
                clear_settings_cache()
