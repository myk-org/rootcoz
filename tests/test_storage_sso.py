"""Tests for the SSO storage layer (identities, device codes, provenance).

Stage 2 of issue #197: the schema an SSO login needs. Nothing here decides
whether an account may act — approval lives in ``rootcoz.auth.approval`` — so
these tests pin storage behaviour only.
"""

import asyncio
import contextlib
import inspect
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from rootcoz import sso_store, storage
from rootcoz.auth import approval as auth_approval
from rootcoz.auth.approval import (
    default_eligibility_check as _default_eligibility_check,
)
from rootcoz.auth.sso.base import OAuthTokenBundle, encrypt_oauth_tokens
from rootcoz.config import Settings


@pytest.fixture
async def setup_test_db(temp_db_path: Path):
    """Set up a test database with the path patched."""
    with patch.object(storage, "DB_PATH", temp_db_path):
        await storage.init_db()
        yield temp_db_path


def _eligibility_for(*, require_approval: bool):
    """Build an ``auth.approval`` eligibility predicate for storage writes."""
    settings = Settings(require_approval=require_approval)

    def _check(user: dict[str, object], is_admin: bool) -> str:
        return auth_approval.account_eligibility_refusal(
            user, is_admin=is_admin, settings=settings
        )

    return _check


async def _expire_device_code(device_code: str) -> None:
    """Move a device code into the past without waiting for its TTL."""
    past = (datetime.now(UTC) - timedelta(minutes=1)).strftime(
        storage.SQL_TIMESTAMP_FORMAT
    )
    async with storage._connect_db() as db:
        await db.execute(
            "UPDATE sso_device_codes SET expires_at = ? WHERE device_code_hash = ?",
            (past, storage._hash_session_token(device_code)),
        )
        await db.commit()


async def _raw_identity_rows() -> list[dict]:
    """Read ``user_identities`` directly, bypassing the users join."""
    async with storage._connect_db() as db:
        cursor = await db.execute("SELECT * FROM user_identities")
        return [dict(row) for row in await cursor.fetchall()]


async def _approve_and_claim(username: str) -> dict:
    """Take a device code all the way to a claimed, unspent exchange."""
    code = await storage.create_device_code(ttl_seconds=600, interval_seconds=5)
    await storage.authorize_device_code(code["user_code"], username=username)
    assert await storage.redeem_device_code(code["device_code"]) is not None
    return code


async def test_user_provenance_recorded_once_and_validated(
    setup_test_db: Path,
) -> None:
    """Provenance defaults to internal/admin, rejects unknown values, and never rewrites."""
    await storage.create_user("alice")
    await storage.create_user("bob", created_via="github")
    await storage.create_admin_user("boss", created_via="admin")
    await storage.create_admin_user("boss2")

    with pytest.raises(ValueError, match="already exists"):
        await storage.create_user("bob", created_via="google")
    with pytest.raises(ValueError, match="Invalid created_via"):
        await storage.create_user("carol", created_via="ldap")

    # Linking an identity does not change provenance.
    await storage.add_user_identity(
        "bob", "google", "sub-42", eligibility_check=_default_eligibility_check
    )

    async with storage._connect_db() as db:
        cursor = await db.execute(
            "SELECT username, created_via FROM users ORDER BY username"
        )
        rows = {row["username"]: row["created_via"] for row in await cursor.fetchall()}

    assert rows == {
        "alice": "internal",
        "bob": "github",
        "boss": "admin",
        "boss2": "admin",
    }


async def test_the_approver_column_migration_backfills_existing_codes(
    setup_test_db: Path,
) -> None:
    """A code approved before ``approved_username`` existed stays redeemable."""
    await storage.create_user("alice")
    code = await storage.create_device_code(ttl_seconds=600, interval_seconds=5)
    async with storage._connect_db() as db:
        await db.execute("ALTER TABLE sso_device_codes DROP COLUMN approved_username")
        await db.execute(
            "UPDATE sso_device_codes SET user_id ="
            " (SELECT id FROM users WHERE username = 'alice')"
            " WHERE user_code = ?",
            (code["user_code"],),
        )
        await db.commit()

    await storage.init_db()

    approved = await storage.get_device_code_by_user_code(code["user_code"])
    assert approved is not None and approved["authorized"] is True
    async with storage._connect_db() as db:
        cursor = await db.execute(
            "SELECT approved_username FROM sso_device_codes WHERE user_code = ?",
            (code["user_code"],),
        )
        assert (await cursor.fetchone())["approved_username"] == "alice"
    assert await storage.redeem_device_code(code["device_code"]) == {
        "username": "alice",
        "approved_provider": None,
    }


async def test_schema_migration_is_idempotent_and_sessions_record_provider(
    setup_test_db: Path,
) -> None:
    """Re-opening a DB preserves rows, and sessions record only SSO providers."""
    await storage.create_user("alice", created_via="github")
    await storage.add_user_identity(
        "alice", "google", "sub-1", eligibility_check=_default_eligibility_check
    )
    key_session = await storage.create_session("alice")
    sso_session = await storage.create_session("alice", auth_provider="google")

    await storage.init_db()

    assert (await storage.get_user_identity("google", "sub-1")) is not None
    key_row = await storage.get_session(key_session)
    sso_row = await storage.get_session(sso_session)
    assert key_row is not None and key_row["auth_provider"] is None
    assert sso_row is not None and sso_row["auth_provider"] == "google"


async def test_identity_links_lookup_list_and_unlink(setup_test_db: Path) -> None:
    """The stable key is (provider, subject); a keyed user can unlink its sole identity."""
    await storage.create_user("alice")
    created = await storage.add_user_identity(
        "alice",
        "google",
        "sub-1",
        email="alice@example.com",
        eligibility_check=_default_eligibility_check,
    )

    assert created["username"] == "alice"
    assert created["provider"] == "google"
    assert created["subject"] == "sub-1"
    assert created["email"] == "alice@example.com"
    assert created["raw_claims_json"] is None
    assert await storage.get_user_identity("google", "sub-1") == created
    assert await storage.get_user_identity("google", "other") is None
    assert await storage.list_user_identities("alice") == [created]

    # A keyed user can unlink its sole identity: local login remains.
    assert await storage.user_has_api_key("alice") is True
    assert await storage.unlink_user_identity("alice", "google") == "deleted"
    assert await storage.list_user_identities("alice") == []

    # Re-link two providers, then unlink one at a time.
    await storage.add_user_identity(
        "alice", "google", "sub-2", eligibility_check=_default_eligibility_check
    )
    await storage.add_user_identity(
        "alice", "github", "gh-1", eligibility_check=_default_eligibility_check
    )
    assert await storage.unlink_user_identity("alice", "google") == "deleted"
    assert [i["provider"] for i in await storage.list_user_identities("alice")] == [
        "github"
    ]
    assert await storage.unlink_user_identity("alice", "google") == "not_found"


async def test_keyless_user_cannot_unlink_last_identity(setup_test_db: Path) -> None:
    """A keyless account's sole SSO identity is its only sign-in method."""
    await storage.create_keyless_user("keyless-alice", created_via="proxy")
    await storage.add_user_identity(
        "keyless-alice",
        "google",
        "sub-k1",
        eligibility_check=_default_eligibility_check,
    )

    assert await storage.user_has_api_key("keyless-alice") is False
    assert await storage.unlink_user_identity("keyless-alice", "google") == "last"
    assert len(await storage.list_user_identities("keyless-alice")) == 1

    # With two identities, unlinking one is allowed even without a key.
    await storage.add_user_identity(
        "keyless-alice",
        "github",
        "gh-k1",
        eligibility_check=_default_eligibility_check,
    )
    assert await storage.unlink_user_identity("keyless-alice", "google") == "deleted"
    assert [
        i["provider"] for i in await storage.list_user_identities("keyless-alice")
    ] == ["github"]
    assert await storage.unlink_user_identity("keyless-alice", "github") == "last"


async def test_concurrent_unlinks_cannot_leave_an_account_without_a_method(
    setup_test_db: Path,
) -> None:
    """The last-method guard is part of the write, not a check before it."""
    await storage.create_keyless_user("alice", created_via="proxy")
    await storage.add_user_identity(
        "alice", "google", "sub-1", eligibility_check=_default_eligibility_check
    )
    await storage.add_user_identity(
        "alice", "github", "gh-1", eligibility_check=_default_eligibility_check
    )

    results = await asyncio.gather(
        storage.unlink_user_identity("alice", "google"),
        storage.unlink_user_identity("alice", "github"),
    )

    assert sorted(results) == ["deleted", "last"]
    assert len(await storage.list_user_identities("alice")) == 1


async def test_a_link_reads_its_row_inside_the_link_transaction(
    setup_test_db: Path,
) -> None:
    """A concurrent unlink must not turn the return into an IndexError."""
    real_select = sso_store._select_identities

    async def _vanishes_outside_a_transaction(db, where, params, *, order=""):
        if not db.in_transaction:
            return []
        return await real_select(db, where, params, order=order)

    with patch.object(sso_store, "_select_identities", _vanishes_outside_a_transaction):
        await storage.create_user("alice")
        created = await storage.add_user_identity(
            "alice",
            "google",
            "sub-1",
            email="alice@example.com",
            eligibility_check=_default_eligibility_check,
        )
        again = await storage.add_user_identity(
            "alice", "google", "sub-1", eligibility_check=_default_eligibility_check
        )

    assert created["subject"] == "sub-1"
    assert created["email"] == "alice@example.com"
    assert again == created


@pytest.mark.parametrize("block", ["pending", "disabled"])
async def test_a_blocked_account_cannot_be_handed_a_link(
    setup_test_db: Path, block: str
) -> None:
    """A block committed after the route's check still refuses the link write."""
    check = _eligibility_for(require_approval=True)
    await storage.create_user("alice")
    if block == "disabled":
        assert await storage.set_user_disabled("alice", True) is not None
    else:
        async with storage._connect_db() as db:
            await db.execute(
                "UPDATE users SET status = ? WHERE username = 'alice'", (block,)
            )
            await db.commit()

    with pytest.raises(
        storage.AccountIneligibleError, match=f"^account_{block}$"
    ) as exc_info:
        await storage.add_user_identity(
            "alice", "google", "sub-1", eligibility_check=check
        )
    assert exc_info.value.reason == f"account_{block}"
    assert await _raw_identity_rows() == []


async def test_an_admin_is_not_held_by_its_own_approval_status_when_linking(
    setup_test_db: Path,
) -> None:
    """An administrator is exempt by role, not by status, in the link write too."""
    check = _eligibility_for(require_approval=True)
    await storage.create_admin_user("boss")
    async with storage._connect_db() as db:
        await db.execute(
            "UPDATE users SET status = 'pending' WHERE username = ?", ("boss",)
        )
        await db.commit()

    created = await storage.add_user_identity(
        "boss", "google", "sub-1", eligibility_check=check
    )
    assert created["username"] == "boss"
    assert created["subject"] == "sub-1"


async def test_create_with_identity_returns_key_and_refuses_reserved_names(
    setup_test_db: Path,
) -> None:
    """Account creation returns a working API key and refuses reserved names."""
    raw_key = await storage.create_user_with_identity(
        "ssokey",
        provider="google",
        subject="sub-key",
        email="k@example.com",
        status="active",
        role="reviewer",
        created_via="google",
    )
    assert raw_key.startswith("rootcoz_")
    user = await storage.get_user_by_key(raw_key)
    assert user is not None and user["username"] == "ssokey"

    for name in ("rootcoz-ai", "admin"):
        with pytest.raises(ValueError):
            await storage.create_user_with_identity(
                name,
                provider="google",
                subject="sub-reserved",
                email=None,
                status="active",
                role="reviewer",
                created_via="google",
            )


async def test_identity_claims_are_scrubbed_and_readable(
    setup_test_db: Path,
) -> None:
    """Claims are audit data — readable, and never a place for a credential."""
    await storage.create_user("alice")
    claims = (
        '{"login": "alice", "access_token": "secret-1", "code": "oauth-code",'
        ' "nested": {"id_token": "secret-2", "email_verified": true}}'
    )
    created = await storage.add_user_identity(
        "alice",
        "github",
        "42",
        raw_claims_json=claims,
        eligibility_check=_default_eligibility_check,
    )

    stored = created["raw_claims_json"]
    assert stored is not None
    assert "secret-1" not in stored
    assert "secret-2" not in stored
    assert "oauth-code" not in stored
    assert '"login": "alice"' in stored
    assert '"email_verified": true' in stored
    assert (await storage.get_user_identity("github", "42"))[
        "raw_claims_json"
    ] == stored


async def test_identity_validation_rejects_bad_inputs(setup_test_db: Path) -> None:
    """Empty subjects, unknown providers, and missing accounts are all refused."""
    await storage.create_user("alice")

    with pytest.raises(ValueError, match="non-empty subject"):
        await storage.add_user_identity(
            "alice", "google", "   ", eligibility_check=_default_eligibility_check
        )
    with pytest.raises(ValueError, match="Invalid SSO provider"):
        await storage.get_user_identity("ldap", "sub-1")
    with pytest.raises(ValueError, match="Invalid SSO provider"):
        await storage.add_user_identity(
            "alice", "ldap", "sub-1", eligibility_check=_default_eligibility_check
        )
    with pytest.raises(ValueError, match="not found"):
        await storage.add_user_identity(
            "nobody", "google", "sub-1", eligibility_check=_default_eligibility_check
        )


async def test_identity_uniqueness_constraints_app_and_db(
    setup_test_db: Path,
) -> None:
    """Both (provider, subject) and (user_id, provider) are enforced in app and DB."""
    await storage.create_user("alice")
    await storage.create_user("bob")
    await storage.add_user_identity(
        "alice", "google", "sub-1", eligibility_check=_default_eligibility_check
    )

    # Cross-account subject conflict refuses without leaking holder's username.
    with pytest.raises(ValueError, match=r"already linked$") as excinfo:
        await storage.add_user_identity(
            "bob", "google", "sub-1", eligibility_check=_default_eligibility_check
        )
    assert "alice" not in str(excinfo.value)
    assert await storage.list_user_identities("bob") == []

    # Second identity for same provider on same account is refused.
    with pytest.raises(ValueError, match="already has a google identity"):
        await storage.add_user_identity(
            "alice", "google", "sub-2", eligibility_check=_default_eligibility_check
        )

    # Database constraints enforce both rules directly against races.
    alice = await storage.get_user_by_username("alice")
    assert alice is not None
    for duplicate_subject in ("sub-1", "sub-2"):
        async with storage._connect_db() as db:
            with pytest.raises(sqlite3.IntegrityError):
                await db.execute(
                    "INSERT INTO user_identities"
                    " (user_id, provider, subject, created_at)"
                    " VALUES (?, 'google', ?, 'now')",
                    (alice["id"], duplicate_subject),
                )
            await db.rollback()


async def test_deleting_an_account_removes_its_identities(
    setup_test_db: Path,
) -> None:
    """Deleting a user frees its external subject and leaves no orphan rows."""
    await storage.create_user("alice")
    await storage.add_user_identity(
        "alice", "google", "sub-1", eligibility_check=_default_eligibility_check
    )

    await storage.delete_user("alice")

    assert await storage.get_user_identity("google", "sub-1") is None
    assert await _raw_identity_rows() == []

    await storage.create_user("bob")
    assert (
        await storage.add_user_identity(
            "bob", "google", "sub-1", eligibility_check=_default_eligibility_check
        )
    )["username"] == "bob"


async def test_an_orphan_identity_can_be_healed(setup_test_db: Path) -> None:
    """An orphaned identity row can be deleted without touching live identities."""
    await storage.create_user("alice")
    await storage.add_user_identity(
        "alice", "google", "sub-1", eligibility_check=_default_eligibility_check
    )
    async with storage._connect_db() as db:
        await db.execute("DELETE FROM users WHERE username = 'alice'")
        await db.commit()

    assert await storage.delete_orphan_identity("google", "sub-1") is True

    await storage.create_user("bob")
    await storage.add_user_identity(
        "bob", "google", "sub-2", eligibility_check=_default_eligibility_check
    )
    assert await storage.delete_orphan_identity("google", "sub-2") is False
    assert await storage.get_user_identity("google", "sub-2") is not None


async def test_approval_records_the_approver_not_the_requested_provider(
    setup_test_db: Path,
) -> None:
    """Open flows learn provider at approval; fixed flows refuse conflicting providers."""
    await storage.create_user("alice")
    open_code = await storage.create_device_code(ttl_seconds=600, interval_seconds=5)
    assert (
        await storage.authorize_device_code(
            open_code["user_code"], username="alice", provider="google"
        )
        == "approved"
    )
    assert await storage.redeem_device_code(open_code["device_code"]) == {
        "username": "alice",
        "approved_provider": "google",
    }

    fixed = await storage.create_device_code(
        ttl_seconds=600, interval_seconds=5, provider="github"
    )
    assert (
        await storage.authorize_device_code(
            fixed["user_code"], username="alice", provider="google"
        )
        == "provider_mismatch"
    )
    assert (
        await storage.authorize_device_code(fixed["user_code"], username="alice")
        == "approved"
    )
    requested = await storage.get_device_code_by_user_code(fixed["user_code"])
    assert requested is not None and requested["provider"] == "github"
    assert await storage.redeem_device_code(fixed["device_code"]) == {
        "username": "alice",
        "approved_provider": None,
    }


async def test_first_login_ticket_is_hashed_and_single_use(
    setup_test_db: Path,
) -> None:
    """Tickets are stored hashed only; peeking preserves them and consume is single-use."""
    ticket = await storage.create_sso_ticket(
        provider="google",
        subject="sub-1",
        email="alice@example.com",
        suggested_username="alice",
        binding="browser-1",
    )

    async with storage._connect_db() as db:
        cursor = await db.execute("SELECT * FROM sso_link_tickets")
        row = dict(await cursor.fetchone())
    assert ticket not in " ".join(str(value) for value in row.values())
    assert row["ticket_hash"] == storage._hash_session_token(ticket)

    peeked = await storage.peek_sso_ticket(ticket)
    assert peeked is not None and peeked["suggested_username"] == "alice"
    assert await storage.peek_sso_ticket(ticket) is not None

    consumed = await storage.consume_sso_ticket(ticket)
    assert consumed is not None and consumed["subject"] == "sub-1"
    assert await storage.consume_sso_ticket(ticket) is None
    assert await storage.peek_sso_ticket(ticket) is None


async def test_concurrent_ticket_consumption_has_exactly_one_winner(
    setup_test_db: Path,
) -> None:
    """Eight concurrent consumers on one ticket produce exactly one winner."""
    ticket = await storage.create_sso_ticket(
        provider="google",
        subject="s",
        email=None,
        suggested_username="alice",
        binding="browser-1",
    )
    results = await asyncio.gather(
        *(storage.consume_sso_ticket(ticket) for _ in range(8))
    )
    assert len([r for r in results if r is not None]) == 1


async def test_expired_ticket_cannot_be_used_or_bound(setup_test_db: Path) -> None:
    """Expired tickets fail peek, consume, and binding lookup, and purge cleanly."""
    ticket = await storage.create_sso_ticket(
        provider="google",
        subject="s",
        email=None,
        suggested_username="alice",
        binding="browser-secret",
    )
    past = (datetime.now(UTC) - timedelta(minutes=1)).strftime(
        storage.SQL_TIMESTAMP_FORMAT
    )
    async with storage._connect_db() as db:
        await db.execute("UPDATE sso_link_tickets SET expires_at = ?", (past,))
        await db.commit()

    assert await storage.peek_sso_ticket(ticket) is None
    assert await storage.consume_sso_ticket(ticket) is None
    assert await storage.sso_ticket_binding_hash(ticket) is None
    assert await storage.purge_expired_sso_tickets() == 1


async def test_ticket_binding_is_non_derivable_and_required(
    setup_test_db: Path,
) -> None:
    """Ticket binding digest is distinct from ticket hash and required on live rows."""
    ticket = await storage.create_sso_ticket(
        provider="google",
        subject="s",
        email=None,
        suggested_username="alice",
        binding="browser-secret",
    )
    stored = await storage.sso_ticket_binding_hash(ticket)
    assert stored == storage._hash_session_token("browser-secret")
    assert stored != storage._hash_session_token(ticket)
    assert stored != storage._hash_session_token("another-browser")
    assert await storage.sso_ticket_binding_hash("not-a-ticket") is None

    # A legacy row with NULL binding_hash yields None even while still live.
    async with storage._connect_db() as db:
        await db.execute("UPDATE sso_link_tickets SET binding_hash = NULL")
        await db.commit()
    assert await storage.peek_sso_ticket(ticket) is not None
    assert await storage.sso_ticket_binding_hash(ticket) is None


async def test_a_device_code_is_hashed_approved_and_redeemed_once(
    setup_test_db: Path,
) -> None:
    """Device codes are stored hashed, match loosely by user_code, and exchange once."""
    await storage.create_user("alice")
    code = await storage.create_device_code(
        ttl_seconds=600, interval_seconds=5, client_name="rootcoz-cli on cnv-host"
    )

    pending = await storage.get_device_code(code["device_code"])
    assert pending is not None
    assert pending["authorized"] is False
    assert pending["user_code"] == code["user_code"]

    # User code matches regardless of case, hyphen, or whitespace.
    stored = code["user_code"]
    compact = stored.replace("-", "")
    for typed in (stored, stored.lower(), compact, compact.lower(), f" {compact} "):
        found = await storage.get_device_code_by_user_code(typed)
        assert found is not None and found["user_code"] == stored

    assert await storage.authorize_device_code(stored, username="alice") == "approved"
    approval_view = await storage.get_device_code_by_user_code(f"  {stored.lower()} ")
    assert approval_view is not None
    assert approval_view["authorized"] is True
    assert approval_view["client_name"] == "rootcoz-cli on cnv-host"

    # Only the hashed device code is stored in SQLite; never raw code or session hash.
    async with storage._connect_db() as db:
        cursor = await db.execute("SELECT * FROM sso_device_codes")
        row = dict(await cursor.fetchone())
    assert code["device_code"] not in " ".join(str(v) for v in row.values())
    assert row["device_code_hash"] == storage._hash_session_token(code["device_code"])
    assert "session_token_hash" not in row

    assert await storage.redeem_device_code(code["device_code"]) == {
        "username": "alice",
        "approved_provider": None,
    }
    assert await storage.redeem_device_code(code["device_code"]) is None
    assert await storage.get_device_code(code["device_code"]) is not None

    assert await storage.release_device_code(code["device_code"]) is True
    assert await storage.redeem_device_code(code["device_code"]) == {
        "username": "alice",
        "approved_provider": None,
    }

    minted = await storage.exchange_device_code_for_session(
        code["device_code"],
        username="alice",
        eligibility_check=_default_eligibility_check,
    )
    assert minted is not None and minted.ok
    assert minted.role == "reviewer" and minted.is_admin is False
    assert (await storage.get_session(minted.token))["username"] == "alice"
    assert await storage.get_device_code(code["device_code"]) is None
    assert await storage.get_device_code_by_user_code(stored) is None
    assert (
        await storage.exchange_device_code_for_session(
            code["device_code"],
            username="alice",
            eligibility_check=_default_eligibility_check,
        )
        is None
    )


async def test_device_code_cannot_be_reassigned_or_exchanged_for_another_account(
    setup_test_db: Path,
) -> None:
    """Once approved for alice, neither approval nor exchange can switch to bob."""
    await storage.create_user("alice")
    await storage.create_user("bob")
    code = await storage.create_device_code(ttl_seconds=600, interval_seconds=5)

    assert (
        await storage.authorize_device_code(code["user_code"], username="alice")
        == "approved"
    )
    assert (
        await storage.authorize_device_code(code["user_code"], username="bob")
        == "already_approved"
    )
    assert await storage.redeem_device_code(code["device_code"]) == {
        "username": "alice",
        "approved_provider": None,
    }
    assert (
        await storage.exchange_device_code_for_session(
            code["device_code"],
            username="bob",
            eligibility_check=_default_eligibility_check,
        )
        is None
    )
    assert (
        await storage.exchange_device_code_for_session(
            code["device_code"],
            username="alice",
            eligibility_check=_default_eligibility_check,
        )
        is not None
    )


async def test_expired_device_codes_refused_and_purged_selectively(
    setup_test_db: Path,
) -> None:
    """Expired codes fail lookup/approval/redemption and purge leaves live codes intact."""
    await storage.create_user("alice")
    live = await storage.create_device_code(ttl_seconds=600, interval_seconds=5)
    stale = await storage.create_device_code(ttl_seconds=600, interval_seconds=5)
    await _expire_device_code(stale["device_code"])

    assert await storage.get_device_code(stale["device_code"]) is None
    assert await storage.get_device_code_by_user_code(stale["user_code"]) is None
    assert (
        await storage.authorize_device_code(stale["user_code"], username="alice")
        == "expired"
    )
    assert await storage.redeem_device_code(stale["device_code"]) is None

    assert await storage.purge_expired_device_codes() == 1
    assert await storage.get_device_code(live["device_code"]) is not None
    assert await storage.get_device_code(stale["device_code"]) is None


async def test_concurrent_redemption_has_exactly_one_winner(
    setup_test_db: Path,
) -> None:
    """Eight concurrent pollers on one code produce exactly one winner."""
    await storage.create_user("alice")
    code = await storage.create_device_code(ttl_seconds=600, interval_seconds=5)
    await storage.authorize_device_code(code["user_code"], username="alice")

    results = await asyncio.gather(
        *(storage.redeem_device_code(code["device_code"]) for _ in range(8))
    )
    assert [r for r in results if r is not None] == [
        {"username": "alice", "approved_provider": None}
    ]


async def test_a_failed_session_write_spends_nothing(setup_test_db: Path) -> None:
    """Session insert and device-code spend are atomic: failure leaves code retryable."""
    await storage.create_user("alice")
    code = await _approve_and_claim("alice")

    with (
        patch.object(
            storage, "_insert_session_in_tx", side_effect=RuntimeError("storage")
        ),
        pytest.raises(RuntimeError),
    ):
        await storage.exchange_device_code_for_session(
            code["device_code"],
            username="alice",
            eligibility_check=_default_eligibility_check,
        )

    assert await storage.get_device_code(code["device_code"]) is not None
    async with storage._connect_db() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM sessions WHERE username = 'alice'"
        )
        assert (await cursor.fetchone())["n"] == 0

    minted = await storage.exchange_device_code_for_session(
        code["device_code"],
        username="alice",
        eligibility_check=_default_eligibility_check,
    )
    assert minted is not None
    assert await storage.get_device_code(code["device_code"]) is None


@pytest.mark.parametrize(
    ("start_admin", "new_role", "expected_is_admin"),
    [
        (True, "reviewer", False),
        (False, "admin", True),
    ],
    ids=["demotion-wins", "promotion-wins"],
)
async def test_exchange_reads_live_role_at_mint_time(
    setup_test_db: Path,
    start_admin: bool,
    new_role: str,
    expected_is_admin: bool,
) -> None:
    """Exchange always mints using the live DB role (and never takes role params)."""
    params = inspect.signature(storage.exchange_device_code_for_session).parameters
    assert "role" not in params and "is_admin" not in params

    if start_admin:
        await storage.create_admin_user("alice")
    else:
        await storage.create_user("alice")
    code = await _approve_and_claim("alice")
    await storage.change_user_role("alice", new_role)

    minted = await storage.exchange_device_code_for_session(
        code["device_code"],
        username="alice",
        eligibility_check=_default_eligibility_check,
    )
    assert minted is not None
    assert minted.role == new_role
    assert minted.is_admin is expected_is_admin
    session = await storage.get_session(minted.token)
    assert session is not None
    assert session["role"] == new_role
    assert bool(session["is_admin"]) is expected_is_admin


async def test_rowless_exchange_allows_only_bootstrap_admin(
    setup_test_db: Path,
) -> None:
    """Bootstrap admin mints without a users row; a deleted user gets no session."""
    admin_code = await _approve_and_claim("admin")
    minted = await storage.exchange_device_code_for_session(
        admin_code["device_code"],
        username="admin",
        eligibility_check=_default_eligibility_check,
    )
    assert minted is not None and minted.role == "admin" and minted.is_admin is True

    await storage.create_user("alice")
    alice_code = await _approve_and_claim("alice")
    await storage.delete_user("alice")
    assert (
        await storage.exchange_device_code_for_session(
            alice_code["device_code"],
            username="alice",
            eligibility_check=_default_eligibility_check,
        )
        is None
    )


@pytest.mark.parametrize("block", ["disabled", "locked", "pending", "rejected"])
async def test_a_block_committed_while_the_code_waited_refuses_the_mint(
    setup_test_db: Path, block: str
) -> None:
    """A block committed after approval refuses exchange inside the transaction."""
    check = _eligibility_for(require_approval=True)
    await storage.create_user("alice")
    code = await _approve_and_claim("alice")

    if block == "disabled":
        assert await storage.set_user_disabled("alice", True) is not None
    else:
        column = "locked_at" if block == "locked" else "status"
        value = storage._now_str() if block == "locked" else block
        async with storage._connect_db() as db:
            await db.execute(
                f"UPDATE users SET {column} = ? WHERE username = 'alice'",
                (value,),
            )
            await db.commit()

    refused = await storage.exchange_device_code_for_session(
        code["device_code"], username="alice", eligibility_check=check
    )
    assert refused == storage.DeviceCodeExchangeResult(refused=f"account_{block}")
    assert not refused.ok

    async with storage._connect_db() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM sessions WHERE username = 'alice'"
        )
        assert (await cursor.fetchone())["n"] == 0
    assert await storage.get_device_code(code["device_code"]) is not None
    again = await storage.exchange_device_code_for_session(
        code["device_code"], username="alice", eligibility_check=check
    )
    assert again is not None and not again.ok


async def test_below_require_approval_a_pending_row_still_mints(
    setup_test_db: Path,
) -> None:
    """With approval off, a pending row mints normally."""
    check = _eligibility_for(require_approval=False)
    await storage.create_user("alice", status="pending")
    code = await _approve_and_claim("alice")

    minted = await storage.exchange_device_code_for_session(
        code["device_code"], username="alice", eligibility_check=check
    )
    assert minted is not None and minted.ok and minted.role == "reviewer"
    assert (await storage.get_session(minted.token))["username"] == "alice"


class _MovableClock:
    """Stand in for ``storage.datetime`` so poll timing is deterministic."""

    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self, _tz: object | None = None) -> datetime:
        return self.current

    strptime = staticmethod(datetime.strptime)


async def test_a_contended_poll_stamps_the_moment_it_decides(
    setup_test_db: Path,
) -> None:
    """A lock wait before acquiring the write lock must not buy a free poll interval."""
    interval = 5
    code = await storage.create_device_code(ttl_seconds=600, interval_seconds=interval)
    clock = _MovableClock(datetime.now(UTC))
    real_connect_db = storage._connect_db
    waiting = True

    @contextlib.asynccontextmanager
    async def contended_connect_db(  # type: ignore[no-untyped-def]
        db_path: Path | None = None,
    ):
        nonlocal waiting
        async with real_connect_db(db_path) as db:
            if waiting:
                waiting = False
                clock.current += timedelta(seconds=interval + 5)
            yield db

    with (
        patch.object(storage, "datetime", clock),
        patch.object(storage, "_connect_db", contended_connect_db),
    ):
        assert await storage.record_device_code_poll(code["device_code"]) is True

        async with real_connect_db() as db:
            cursor = await db.execute(
                "SELECT last_polled_at FROM sso_device_codes"
                " WHERE device_code_hash = ?",
                (storage._hash_session_token(code["device_code"]),),
            )
            stamped = (await cursor.fetchone())["last_polled_at"]
        assert stamped == clock.current.strftime(storage.SQL_TIMESTAMP_FORMAT)
        assert await storage.record_device_code_poll(code["device_code"]) is False


async def test_a_keyless_row_is_created_without_a_key(setup_test_db: Path) -> None:
    """Provisioning records the account with NULL api_key_hash and refuses duplicates."""
    await storage.create_keyless_user(
        "sso-provisioned", status="pending", created_via="proxy"
    )
    async with storage._connect_db() as db:
        cursor = await db.execute(
            "SELECT api_key_hash, role, status, created_via, can_view_reports"
            " FROM users WHERE username = 'sso-provisioned'"
        )
        row = dict(await cursor.fetchone())

    assert row == {
        "api_key_hash": None,
        "role": "reviewer",
        "status": "pending",
        "created_via": "proxy",
        "can_view_reports": 0,
    }
    assert await storage.user_has_key("sso-provisioned") is False

    with pytest.raises(ValueError, match="already exists"):
        await storage.create_keyless_user("sso-provisioned", created_via="proxy")


async def test_list_identities_for_users(setup_test_db: Path) -> None:
    """Batched lookup short-circuits on empty input and returns provider-ordered groups."""
    assert await storage.list_identities_for_users([]) == {}

    await storage.create_user("alice")
    await storage.create_user("bob")
    await storage.create_user("carol")
    await storage.add_user_identity(
        "alice",
        "google",
        "g-alice",
        email="alice@g.com",
        eligibility_check=_default_eligibility_check,
    )
    await storage.add_user_identity(
        "alice",
        "github",
        "gh-alice",
        email="alice@gh.com",
        eligibility_check=_default_eligibility_check,
    )
    await storage.add_user_identity(
        "carol",
        "google",
        "g-carol",
        email="carol@g.com",
        eligibility_check=_default_eligibility_check,
    )

    result = await storage.list_identities_for_users(["alice", "bob", "carol"])
    assert "bob" not in result
    assert [i["provider"] for i in result["alice"]] == ["github", "google"]
    assert result["alice"][0]["email"] == "alice@gh.com"
    assert result["alice"][1]["email"] == "alice@g.com"
    assert len(result["carol"]) == 1 and result["carol"][0]["provider"] == "google"


@pytest.mark.parametrize("username", ["admin", "Admin", " admin "])
async def test_add_user_identity_refuses_reserved_admin_even_with_legacy_row(
    setup_test_db: Path, username: str
) -> None:
    """Defense-in-depth: ``admin`` can never receive an SSO identity row."""
    async with storage._connect_db() as db:
        await db.execute(
            "INSERT INTO users (username, api_key_hash, role)"
            " VALUES ('admin', NULL, 'operator')"
        )
        await db.commit()

    with pytest.raises(ValueError, match="reserved 'admin'"):
        await storage.add_user_identity(
            username,
            "google",
            "sub-admin",
            email="admin@example.com",
            eligibility_check=_default_eligibility_check,
        )
    assert await _raw_identity_rows() == []


async def test_track_user_reserved_name_rules(setup_test_db: Path) -> None:
    """Legacy rootcoz* rows update last_seen; missing rootcoz* and system names do not."""
    old_ts = "2020-01-01 00:00:00"
    async with storage._connect_db() as db:
        await db.execute(
            "INSERT INTO users (username, api_key_hash, role, last_seen)"
            " VALUES ('rootcoz-legacy', NULL, 'reviewer', ?)",
            (old_ts,),
        )
        await db.commit()

    await storage.track_user("rootcoz-legacy")
    legacy = await storage.get_user_by_username("rootcoz-legacy")
    assert legacy is not None and legacy["last_seen"] != old_ts

    await storage.track_user("rootcoz-nonexistent")
    assert await storage.get_user_by_username("rootcoz-nonexistent") is None

    for reserved in ("rootcoz-ai", "admin"):
        await storage.track_user(reserved)
        assert await storage.get_user_by_username(reserved) is None
        async with storage._connect_db() as db:
            await db.execute(
                "INSERT INTO users (username, api_key_hash, role, last_seen)"
                " VALUES (?, NULL, 'operator', ?)",
                (reserved, old_ts),
            )
            await db.commit()
        await storage.track_user(reserved)
        row = await storage.get_user_by_username(reserved)
        assert row is not None and row["last_seen"] == old_ts


# ---------------------------------------------------------------------------
# Browser-session OIDC tokens (the Greenwave `sso` mode's credential)
# ---------------------------------------------------------------------------


def _sso_tokens_blob() -> str:
    """An encrypted Red Hat SSO browser-session bundle."""
    return encrypt_oauth_tokens(
        OAuthTokenBundle(
            access_token="session-access-token",
            refresh_token="session-refresh-token",
            provider="redhat",
        )
    )


async def test_a_session_keeps_its_token_blob_off_the_auth_read(
    setup_test_db: Path,
) -> None:
    """Auth checks never read the blob; only the delegated-call path asks for it."""
    blob = _sso_tokens_blob()
    with patch.object(storage, "DB_PATH", setup_test_db):
        token = await storage.create_session(
            "alice", auth_provider="redhat", sso_tokens_enc=blob
        )
        session = await storage.get_session(token)
        stored = await storage.get_session_sso_tokens(token)

    assert session is not None
    assert "sso_tokens_enc" not in session
    assert stored == blob
    # The credential is encrypted at rest, never the raw token.
    assert "session-access-token" not in blob
    assert "session-refresh-token" not in blob


async def test_updating_the_token_blob_replaces_it(setup_test_db: Path) -> None:
    """A refresh rotates the bundle; the session keeps one current blob."""
    old = _sso_tokens_blob()
    new = encrypt_oauth_tokens(
        OAuthTokenBundle(access_token="rotated-access", provider="redhat")
    )
    with patch.object(storage, "DB_PATH", setup_test_db):
        token = await storage.create_session(
            "alice", auth_provider="redhat", sso_tokens_enc=old
        )
        assert await storage.update_session_sso_tokens(token, new) is True
        assert await storage.get_session_sso_tokens(token) == new

        assert await storage.update_session_sso_tokens(token, None) is True
        assert await storage.get_session_sso_tokens(token) is None


async def test_a_token_blob_write_that_raced_an_unlink_is_refused(
    setup_test_db: Path,
) -> None:
    """A refresh holding a stale blob must not resurrect revoked tokens.

    The compare-and-set is what makes the read-check-refresh-write safe against
    an unlink landing while the IdP call is in flight: the write only applies
    to the ciphertext the refresher read, so the revoked (NULL) column stays
    empty instead of being overwritten with the rotated bundle.
    """
    old = _sso_tokens_blob()
    rotated = encrypt_oauth_tokens(
        OAuthTokenBundle(access_token="rotated-access", provider="redhat")
    )
    with patch.object(storage, "DB_PATH", setup_test_db):
        await storage.create_user("alice")
        await storage.add_user_identity(
            "alice",
            "redhat",
            "rh-sub-1",
            eligibility_check=_default_eligibility_check,
        )
        token = await storage.create_session(
            "alice", auth_provider="redhat", sso_tokens_enc=old
        )

        # Matching ciphertext: the refresh lands as usual.
        assert (
            await storage.update_session_sso_tokens(
                token, rotated, expected_sso_tokens_enc=old
            )
            is True
        )
        assert await storage.get_session_sso_tokens(token) == rotated

        # Unlinking revokes the blob; the write read BEFORE it must lose.
        assert await storage.unlink_user_identity("alice", "redhat") == "deleted"
        assert await storage.get_session_sso_tokens(token) is None
        assert (
            await storage.update_session_sso_tokens(
                token, old, expected_sso_tokens_enc=rotated
            )
            is False
        )
        assert await storage.get_session_sso_tokens(token) is None


async def test_deleting_a_session_wipes_its_token_blob(setup_test_db: Path) -> None:
    """Logout must not leave a usable IdP token behind."""
    with patch.object(storage, "DB_PATH", setup_test_db):
        token = await storage.create_session(
            "alice", auth_provider="redhat", sso_tokens_enc=_sso_tokens_blob()
        )
        await storage.delete_session(token)
        assert await storage.get_session(token) is None
        assert await storage.get_session_sso_tokens(token) is None


async def test_unlinking_a_provider_wipes_its_sessions_token_blob(
    setup_test_db: Path,
) -> None:
    """Unlinking Red Hat SSO revokes its delegated tokens but keeps the login.

    The session row survives — a keyed user still signs in with the API key —
    while the IdP tokens the unlinked identity supplied are gone.
    """
    with patch.object(storage, "DB_PATH", setup_test_db):
        await storage.create_user("alice")
        await storage.add_user_identity(
            "alice",
            "redhat",
            "rh-sub-1",
            eligibility_check=_default_eligibility_check,
        )
        token = await storage.create_session(
            "alice", auth_provider="redhat", sso_tokens_enc=_sso_tokens_blob()
        )

        assert await storage.unlink_user_identity("alice", "redhat") == "deleted"
        assert await storage.get_session_sso_tokens(token) is None
        assert await storage.get_session(token) is not None


async def test_invalidating_every_session_for_a_user_wipes_their_blobs(
    setup_test_db: Path,
) -> None:
    """A key rotation drops every session row, so no blob survives it."""
    with patch.object(storage, "DB_PATH", setup_test_db):
        await storage.create_user("alice", role="reviewer")
        token = await storage.create_session(
            "alice", auth_provider="redhat", sso_tokens_enc=_sso_tokens_blob()
        )
        await storage.rotate_user_key("alice")
        assert await storage.get_session_sso_tokens(token) is None


async def test_a_cli_device_flow_session_carries_no_token_blob(
    setup_test_db: Path,
) -> None:
    """The CLI never performed an OIDC browser login, so there is no blob.

    This is what makes a device-flow session useless to the Greenwave ``sso``
    mode (and why the resolver answers 401 instead of a fallback credential).
    """
    with patch.object(storage, "DB_PATH", setup_test_db):
        await storage.create_user("alice")
        code = await storage.create_device_code(ttl_seconds=600, interval_seconds=5)
        assert (
            await storage.authorize_device_code(
                code["user_code"], username="alice", provider="redhat"
            )
            == "approved"
        )
        assert await storage.redeem_device_code(code["device_code"]) is not None
        minted = await storage.exchange_device_code_for_session(
            code["device_code"],
            username="alice",
            eligibility_check=_default_eligibility_check,
            approved_provider="redhat",
        )
        assert minted is not None and minted.ok
        assert await storage.get_session_sso_tokens(minted.token) is None
