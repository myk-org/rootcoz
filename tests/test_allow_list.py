"""Tests for the ALLOWED_USERS allow list feature (#117)."""

import asyncio
import os
from unittest.mock import patch

import aiosqlite
import pytest
from fastapi.testclient import TestClient

from rootcoz import storage
from rootcoz.config import Settings, clear_settings_cache
from rootcoz.storage import generate_api_key, hash_api_key
from tests.conftest import host_env

_ALLOW_LIST_ADMIN_KEY = "test-admin-key-16chars"  # pragma: allowlist secret


def _create_user_sync(temp_db_path, username: str, role: str = "operator") -> dict:
    """Create a user with an API key and return Bearer auth headers."""
    raw_key = generate_api_key()
    key_hash = hash_api_key(raw_key)

    async def _insert():
        async with aiosqlite.connect(temp_db_path) as db:
            await db.execute(
                "UPDATE users SET api_key_hash = ?, role = ? WHERE username = ?",
                (key_hash, role, username),
            )
            rows = (await (await db.execute("SELECT changes()")).fetchone())[0]
            if rows == 0:
                await db.execute(
                    "INSERT INTO users (username, api_key_hash, role) VALUES (?, ?, ?)",
                    (username, key_hash, role),
                )
            await db.commit()

    asyncio.run(_insert())
    return {"Authorization": f"Bearer {raw_key}"}


@pytest.fixture
def _init_db(temp_db_path):
    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(storage.init_db())
        yield


@pytest.fixture
def _seed_result(_init_db, temp_db_path):
    result_data = {
        "status": "completed",
        "summary": "1 failure",
        "failures": [
            {
                "test_name": "test_foo",
                "error": "AssertionError",
                "analysis": {"classification": "CODE ISSUE", "details": "test"},
            }
        ],
    }
    with patch.object(storage, "DB_PATH", temp_db_path):
        asyncio.run(
            storage.save_result("job-1", "http://jenkins/1", "completed", result_data)
        )


def _make_client(temp_db_path, allowed_users: str = ""):
    env = host_env(
        SECURE_COOKIES="false",
        DB_PATH=str(temp_db_path),
        ADMIN_KEY=_ALLOW_LIST_ADMIN_KEY,
        ROOTCOZ_ENCRYPTION_KEY="test-key-for-hmac",  # pragma: allowlist secret
        REQUIRE_APPROVAL="false",
        **({"ALLOWED_USERS": allowed_users} if allowed_users else {}),
    )
    with patch.dict(os.environ, env, clear=True):
        clear_settings_cache()
        with patch.object(storage, "DB_PATH", temp_db_path):
            from rootcoz.main import app

            with TestClient(app) as c:
                yield c
        clear_settings_cache()


@pytest.fixture
def client_open(_init_db, temp_db_path):
    yield from _make_client(temp_db_path)


@pytest.fixture
def client_restricted(_seed_result, temp_db_path):
    yield from _make_client(temp_db_path, allowed_users="alice,bob")


class TestAllowListConfig:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", frozenset()),
            ("alice", frozenset({"alice"})),
            ("alice, Bob, Charlie", frozenset({"alice", "bob", "charlie"})),
            ("  ,  , ", frozenset()),
        ],
    )
    def test_allowed_users_parsing(self, raw, expected):
        with patch.dict(os.environ, {"ALLOWED_USERS": raw}, clear=False):
            clear_settings_cache()
            assert Settings().allowed_users_set == expected
        clear_settings_cache()


class TestOpenAccess:
    def test_comment_allowed_without_allow_list(self, client_open, temp_db_path):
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
            storage.save_result("job-open", "http://j/1", "completed", result_data)
        )
        auth = _create_user_sync(temp_db_path, "anyone")
        resp = client_open.post(
            "/results/job-open/comments",
            json={"test_name": "test_foo", "comment": "looks good"},
            headers=auth,
        )
        assert resp.status_code == 201


class TestRestrictedAccess:
    @pytest.mark.parametrize(
        ("method", "path", "payload", "allowed_user", "expected_ok"),
        [
            (
                "POST",
                "/results/job-1/comments",
                {"test_name": "test_foo", "comment": "fix coming"},
                "alice",
                201,
            ),
            (
                "PUT",
                "/results/job-1/reviewed",
                {"test_name": "test_foo", "reviewed": True},
                "bob",
                200,
            ),
            (
                "PUT",
                "/results/job-1/override-classification",
                {"test_name": "test_foo", "classification": "PRODUCT BUG"},
                "alice",
                200,
            ),
            (
                "POST",
                "/history/classify",
                {"test_name": "test_foo", "classification": "FLAKY", "job_id": "job-1"},
                "bob",
                201,
            ),
            (
                "PUT",
                "/api/user/tokens",
                {"jira_api_token": "cfg-tok", "github_token": "ghp_tok"},
                "alice",
                200,
            ),
        ],
    )
    def test_write_endpoints_enforce_allow_list(
        self,
        client_restricted,
        temp_db_path,
        method,
        path,
        payload,
        allowed_user,
        expected_ok,
    ):
        allowed_auth = _create_user_sync(temp_db_path, allowed_user)
        ok = client_restricted.request(method, path, json=payload, headers=allowed_auth)
        assert ok.status_code == expected_ok

        blocked_auth = _create_user_sync(temp_db_path, "charlie")
        denied = client_restricted.request(
            method, path, json=payload, headers=blocked_auth
        )
        assert denied.status_code == 403
        assert "allow list" in denied.json()["detail"].lower()

    def test_set_ai_credential_blocked_for_unlisted_user(
        self, client_restricted, temp_db_path
    ):
        """PUT /api/user/ai-credentials/{provider} must honour the allow list (#299)."""
        auth = _create_user_sync(temp_db_path, "charlie")
        resp = client_restricted.put(
            "/api/user/ai-credentials/anthropic",
            json={
                "api_key": "sk-ant-leaked",  # pragma: allowlist secret
                "model": "claude-sonnet-4-5",
            },
            headers=auth,
        )
        assert resp.status_code == 403
        assert "allow list" in resp.json()["detail"].lower()

    def test_case_insensitive_admin_bypass_and_unauthenticated(
        self, client_restricted, temp_db_path
    ):
        payload = {"test_name": "test_foo", "comment": "check"}
        # Case-insensitive allow list match
        alice_upper = _create_user_sync(temp_db_path, "Alice")
        assert (
            client_restricted.post(
                "/results/job-1/comments", json=payload, headers=alice_upper
            ).status_code
            == 201
        )
        # Admin always bypasses allow list
        assert (
            client_restricted.post(
                "/results/job-1/comments",
                json=payload,
                headers={"Authorization": f"Bearer {_ALLOW_LIST_ADMIN_KEY}"},
            ).status_code
            == 201
        )
        # Unauthenticated gets 401
        assert (
            client_restricted.post("/results/job-1/comments", json=payload).status_code
            == 401
        )

    def test_read_endpoints_not_affected(self, client_restricted, temp_db_path):
        auth = _create_user_sync(temp_db_path, "charlie")
        assert (
            client_restricted.get(
                "/results/job-1", headers={**auth, "Accept": "application/json"}
            ).status_code
            == 200
        )
        assert (
            client_restricted.get("/results/job-1/comments", headers=auth).status_code
            == 200
        )

    @pytest.mark.parametrize(
        ("username", "role", "expected_status"),
        [
            (
                "charlie",
                "operator",
                200,
            ),  # self-service revocation allowed even if un-listed (#304)
            ("dave", "viewer", 403),  # viewers cannot revoke
        ],
    )
    def test_delete_ai_credential_self_service_revocation(
        self, client_restricted, temp_db_path, username, role, expected_status
    ):
        auth = _create_user_sync(temp_db_path, username, role=role)
        resp = client_restricted.delete(
            "/api/user/ai-credentials/anthropic", headers=auth
        )
        assert resp.status_code == expected_status
