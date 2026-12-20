"""SQLite storage for analysis results."""

import asyncio
import copy
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import uuid
import weakref
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Mapping,
    Sequence,
)
from compression import zstd
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager,
    contextmanager,
    nullcontext,
    suppress,
)
from contextvars import ContextVar
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NoReturn, get_args
from urllib.parse import quote

import aiosqlite

from rootcoz import get_child_logger
from rootcoz.comment_enrichment import detect_mentions
from rootcoz.config import SQLITE_INT_MAX, get_settings
from rootcoz.encryption import (
    decrypt_value,
    decrypt_value_or_none,
    encrypt_value,
    get_hmac_secret,
    strip_sensitive_from_response,
)
from rootcoz.job_filters import (
    ANALYSIS_STATE_ANALYZED,
    ANALYSIS_STATE_SUBMITTED,
    FILTER_PRESET_PAGES,  # noqa: F401
    MAX_SUBMITTED_BY_LENGTH,
    MAX_TEST_NAME_LENGTH,  # noqa: F401
    TEST_COUNTS_DENORM_VERSION,
    TEST_NAME_MODES,  # noqa: F401
    VALID_ANALYSIS_STATES,
    JobFilters,
    build_labels_filter,
    compile_job_filter_sql,
    effective_failure_count_sql,
    failure_history_mismatch_sql,
    reviewed_failure_count_sql,
)
from rootcoz.job_filters import (
    build_analysis_state_predicate as _analysis_state_filter_sql,
)
from rootcoz.job_filters import (
    build_date_filter as _build_date_filter,
)
from rootcoz.job_filters import (
    build_failed_test_name_predicate as _failed_test_name_predicate,  # noqa: F401
)
from rootcoz.job_filters import (
    build_metadata_join as _build_metadata_join,  # noqa: F401
)
from rootcoz.job_filters import (
    build_submitted_by_predicate as _submitted_by_predicate,  # noqa: F401
)
from rootcoz.job_filters import (
    build_test_name_pattern as _test_name_pattern,
)
from rootcoz.job_filters import (
    like_escape as _like_escape,
)
from rootcoz.job_filters import (
    normalize_filter_datetime as _normalize_report_datetime,  # noqa: F401
)
from rootcoz.metadata_rules import match_job_metadata, merge_labels
from rootcoz.models import (
    _SYSTEM_TAGS,
    HistoryClassificationLiteral,
    OverrideClassificationLiteral,
    PatternLiteral,
)
from rootcoz.sso_providers import SSO_PROVIDERS as SSO_PROVIDER_NAMES
from rootcoz.tag_facets import TagFacet
from rootcoz.url_utils import sanitize_http_href

if TYPE_CHECKING:
    from rootcoz.issue_attachments import ValidatedAttachment

logger = get_child_logger(__name__)


DB_PATH = Path(os.getenv("DB_PATH", "/data/results.db"))

# A task that outlives whatever spawned it must keep writing the database it was
# started against. DB_PATH is a module global, so a rebind mid-flight -- a test's
# monkeypatch, a reload -- would otherwise move every later connection of a
# running backfill to another file, and the shutdown drain would wait on a write
# into a database nobody asked about (#409).
_PINNED_DB_PATH: ContextVar[Path | None] = ContextVar("rootcoz_db_path", default=None)


def pin_db_path(path: Path | None = None) -> None:
    """Freeze this context (and everything it spawns) on *path*.

    With no *path* the pin this context inherited is kept -- the live ``DB_PATH``
    only when it is not pinned yet. Call it where a background task is created:
    the task carries the path it starts on, and a task spawned from inside it
    keeps that path instead of following the global into another file.
    """
    _PINNED_DB_PATH.set(Path(path) if path is not None else current_db_path())


def current_db_path() -> Path:
    """The database this context writes to: the pinned path, else ``DB_PATH``."""
    return _PINNED_DB_PATH.get() or DB_PATH


_NO_CREATE_DB: ContextVar[bool] = ContextVar("_NO_CREATE_DB", default=False)


@contextmanager
def disallow_db_creation() -> Iterator[None]:
    """Prevent ``_connect_db`` in this context from creating a missing SQLite file."""
    token = _NO_CREATE_DB.set(True)
    try:
        yield
    finally:
        _NO_CREATE_DB.reset(token)


# --- Failure signatures: anchor + v2 ----------------------------------------
#
# Every table that carries ``error_signature`` carries ``error_signature_v2``
# next to it, and these four functions are the ONLY place either column is
# interpreted. Adding the v2 rules changed the hash a new analysis produces,
# so the two columns answer different questions:
#
#   error_signature      anchor. SHA-256 under the frozen pre-v2 rules. Written
#                        once, never rewritten. Every row ever stored carries
#                        it, which is why a failure analysed today still matches
#                        its own history from last month.
#   error_signature_v2   current rules. NULL on rows stored before the rules
#                        changed; grouping identity for new analyses.
#
# Nothing is ever re-signed, so there is no deploy boundary where old and new
# stop matching.


def _signature_field(row: Any, name: str) -> str:
    """Read a signature column from a dict, a sqlite3/aiosqlite Row or a model.

    Deliberately not ``row.get(...)`` with a getattr fallback: a ``Row`` is not
    a dict, and silently returning "" for it would make a resolve look like a
    row with no signature at all.
    """
    if isinstance(row, dict):
        value = row.get(name, "")
    elif hasattr(row, "keys"):  # sqlite3.Row and aiosqlite.Row
        try:
            value = row[name]
        except IndexError, KeyError:
            value = ""
    else:
        value = getattr(row, name, "")
    return value if isinstance(value, str) else ""


def resolve_signature(row: Any) -> str:
    """Return the signature identifying *row*: v2 when present, else the anchor.

    The single resolution rule. Use this -- never an ad-hoc
    ``row["error_signature_v2"] or row["error_signature"]`` -- wherever a row
    needs one canonical signature (grouping key, dedup key, label, filename).
    """
    return _signature_field(row, "error_signature_v2") or _signature_field(
        row, "error_signature"
    )


def signature_hashes(row: Any) -> list[str]:
    """Return every hash *row* is filed under, anchor first, empties dropped."""
    return list(
        dict.fromkeys(
            h
            for h in (
                _signature_field(row, "error_signature"),
                _signature_field(row, "error_signature_v2"),
            )
            if h
        )
    )


def signatures_match(left: Any, right: Any) -> bool:
    """Return whether two rows describe the same failure across rule versions.

    A row written before the v2 rules exists carries only its anchor; a row
    written after carries both. Comparing the resolved value alone would make a
    new row stop matching its own history, so the comparison is over the union
    of both rows' hashes -- a legacy row and a new row for the SAME failure
    match on the anchor they share.

    Hashes only, and that is the whole rule. This is the universal comparison:
    grouping, dedup, override and peer search all route through it, and a
    message is not an identity. Two distinct failures that happen to print the
    same line must never be merged by it. The one wider rule -- the same
    normalized message as a last resort -- lives with the history lookup in
    :func:`previous_analysis_matches`.
    """
    return bool(set(signature_hashes(left)) & set(signature_hashes(right)))


def signature_match(hashes: Any, alias: str = "") -> tuple[str, list[str]]:
    """Return a WHERE fragment and its params matching any of *hashes*.

    The SQL twin of :func:`signatures_match`. Both columns are tested because
    SQLite uses one index per OR branch -- hence the partial index on
    ``error_signature_v2``. Returns an empty fragment for an empty *hashes*,
    so a caller can append it unconditionally.
    """
    values = [h for h in dict.fromkeys(h for h in hashes if h)]
    if not values:
        return "", []
    placeholders = ",".join("?" for _ in values)
    prefix = f"{alias}." if alias else ""
    fragment = (
        f"({prefix}error_signature IN ({placeholders})"
        f" OR {prefix}error_signature_v2 IN ({placeholders}))"
    )
    return fragment, values + values


async def _configure_connection(db: aiosqlite.Connection) -> None:
    """Set the busy_timeout, WAL mode and row factory a rootcoz connection needs."""
    # busy_timeout first: the WAL switch needs exclusive access, and without
    # it set the switch uses sqlite's default timeout and fails on a lock.
    await db.execute("PRAGMA busy_timeout=5000")
    # Fetch the row: an unread journal_mode cursor keeps a schema read lock,
    # so DDL on this connection then fails with "database table is locked".
    cursor = await db.execute("PRAGMA journal_mode=WAL")
    await cursor.fetchone()
    db.row_factory = aiosqlite.Row


@asynccontextmanager
async def _connect_db(
    db_path: Path | None = None,
    *,
    create: bool = True,
) -> AsyncIterator[aiosqlite.Connection]:
    """Open a database connection with WAL mode and busy_timeout.

    Args:
        db_path: File to open; this context's pinned path (else ``DB_PATH``) by
            default. A caller opening several connections resolves
            ``current_db_path()`` once and passes it, so one pass cannot be
            split across two files.
        create: When ``True`` (default) and not inside
            :func:`disallow_db_creation`, SQLite creates a missing database
            file. When ``False``, connects with SQLite ``?mode=rw`` URI mode
            so a missing file raises ``sqlite3.OperationalError`` instead of
            creating an empty database.
    """
    path = Path(db_path) if db_path is not None else current_db_path()
    effective_create = create and not _NO_CREATE_DB.get()
    if effective_create:
        conn_cm = aiosqlite.connect(path)
    else:
        conn_cm = aiosqlite.connect(_db_uri(path), uri=True)
    async with conn_cm as db:
        await _configure_connection(db)
        yield db


#: Attempts (and backoff base) for one write a momentary lock must not lose.
_LOCK_RETRY_ATTEMPTS = 4
_LOCK_RETRY_BACKOFF_SECONDS = 0.05


async def _retry_contended[T](operation: Callable[[], Awaitable[T]]) -> T:
    """Run *operation* again when the lock, not the write, was the failure.

    ``busy_timeout`` covers a writer that is mid-commit; it does not cover a lock
    handed around under contention (a login writing ``users.last_seen`` next to a
    background chat preparation), where every attempt can time out in turn. Only
    a lock is retried, and only for the rows whose loss the user would see: an
    audit event, a chat session.
    """
    for attempt in range(_LOCK_RETRY_ATTEMPTS):
        try:
            return await operation()
        except sqlite3.OperationalError as exc:
            if not is_lock_failure(exc) or attempt == _LOCK_RETRY_ATTEMPTS - 1:
                raise
            await asyncio.sleep(_LOCK_RETRY_BACKOFF_SECONDS * (2**attempt))
    raise AssertionError("unreachable: the retry loop returns or raises")


def is_lock_failure(exc: BaseException) -> bool:
    """Whether a failure is the lock, not the write.

    A lock is transient and worth retrying or degrading for; anything else is a
    real storage fault and the caller decides what it means. The type gate is
    part of the predicate: ``OSError(errno.EBUSY)`` says "resource busy" too and
    is not a SQLite lock.
    """
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    message = str(exc).lower()
    return "locked" in message or "busy" in message


def _db_uri(path: Path) -> str:
    """A ``file:`` URI that fails instead of creating *path*.

    ``mode=rw`` is the only mode this codebase opens a sweep database with, and
    the reason the helper exists: ``aiosqlite.connect`` creates a missing file, so
    a sweep that opened its database by path would mine -- and thereby re-create --
    a database that was deleted under it. ``mode=ro`` was measured to buy nothing
    here and cannot create a file either, so it is not carried as a parameter with
    one possible value.
    """
    return f"file:{quote(path.as_posix())}?mode=rw"


async def _has_results_table(db: aiosqlite.Connection) -> bool:
    """Whether this connection carries our ``results`` table, not a namesake.

    A foreign database can define its own ``results``; the columns this sweep
    reads and writes are what make the file a rootcoz database. ``table_info``
    on a missing table returns no rows, so this also answers "is ``results``".
    """
    cursor = await db.execute("PRAGMA table_info(results)")
    required = {"job_id", "result_json", "denorm_version", *_DENORM_COLUMNS}
    return required <= {row[1] for row in await cursor.fetchall()}


def _sweep_stopped(name: str, path: Path) -> None:
    """Announce, once, that a pass was handed a file it cannot sweep."""
    logger.info("%s stopped: %s is no longer the database it started on", name, path)


@dataclass(slots=True)
class _SweepDb:
    """The file a sweep pass pinned, and whether it is still reachable by path."""

    path: Path
    db: aiosqlite.Connection
    pinned: tuple[int, int]
    # Set by a pass that stopped at a path which no longer names ``pinned``.
    moved: bool = False


def _sweep_path_still_pinned(sweep: _SweepDb) -> bool:
    """Whether *sweep*'s path still names the file its connection holds.

    A ``stat`` and never a reconnect: resolving the connection again would hand
    the pass whatever file the path names now, which is the bug #473 removed.

    SQLite names a connection's ``-wal``/``-shm`` after its *path*, while the
    connection itself is pinned to an inode, so a commit after a swap addresses
    this pass's journal frames to the replacement -- and the next process to open
    that file replays them into it. Called before every batch commit, so a moved
    path is a stop before anything is addressed to it.

    A path that is *gone* counts as pinned: `_open_sweep_db` refuses to re-create
    or re-open it, so the pass keeps writing to the file it holds and reports the
    loss when it finishes. Only a file sitting at the path can be handed frames.
    """
    try:
        st = sweep.path.stat()
    except OSError:  # absent or unreadable: no other file to address frames to
        return True
    return (st.st_dev, st.st_ino) == sweep.pinned


@asynccontextmanager
async def _open_sweep_db(db_path: Path, name: str) -> AsyncIterator[_SweepDb | None]:
    """The one connection a sweep pass runs every batch on.

    A pass that reconnected per batch resolved its database from the *path* each
    time, so a file swapped in between two connections was the file the next
    batch read and wrote. This descriptor is opened once and held for the whole
    pass: no later batch asks for a file, so no later batch can be handed
    another one -- a swap after the open is invisible to the descriptor instead
    of merely detected at the next connection.

    Only the open itself has a window, and it is checked on both sides of it
    against the path stat taken just before, so a swap landing inside the await
    is a stop rather than the file this connection is assumed to hold.

    Yields that connection with the ``(st_dev, st_ino)`` it was opened for: the
    batches run on the connection, but the *journal* is still named after the
    path, so a pass that keeps committing across a swap hands its frames to the
    replacement. The pin is what lets a batch tell the two apart.

    Yields ``None`` after the one-shot stop log when the file is not the
    database the pass was given: missing (``mode=rw`` cannot create it),
    replaced across the open, corrupt, or a foreign namesake.
    """
    try:
        before = db_path.stat()
    except FileNotFoundError:
        _sweep_stopped(name, db_path)
        yield None
        return
    try:
        db = await aiosqlite.connect(_db_uri(db_path), uri=True)
    except sqlite3.OperationalError:  # gone: rw refuses to create the file again
        _sweep_stopped(name, db_path)
        yield None
        return
    try:
        after = db_path.stat()
        if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            # Another database at our path: sweeping it would count its bytes as
            # the ones this pass started with, and write rows this pass never read.
            await db.close()
            _sweep_stopped(name, db_path)
            yield None
            return
        has_results = await _has_results_table(db)
    except FileNotFoundError:  # deleted while it was being opened
        await db.close()
        _sweep_stopped(name, db_path)
        yield None
        return
    except sqlite3.OperationalError:
        # A lock or an I/O fault, not a dead database: the caller logs it as the
        # failure it is instead of this pass calling itself stopped.
        await db.close()
        raise
    except sqlite3.DatabaseError:  # corrupt: the connect is lazy, this read raises
        await db.close()
        _sweep_stopped(name, db_path)
        yield None
        return
    except BaseException:  # any other failure still closes before it propagates
        await db.close()
        raise
    if not has_results:  # a foreign sqlite database: leave it as it is
        await db.close()
        yield None
        return
    sweep = _SweepDb(path=db_path, db=db, pinned=(before.st_dev, before.st_ino))
    try:
        await _configure_connection(db)
    except BaseException:
        # Loud: past this point the file is ours, so a failure is a real fault
        # (a lock, a broken volume), not "the database went away".
        await db.close()
        raise
    try:
        yield sweep
    finally:
        # Fold this pass's frames back into the file the descriptor holds before
        # releasing it -- always, moved or not. Measured on a swap: skipping the
        # checkpoint leaves a ``-wal`` named after the path holding 4152 B of
        # replayable frames that the replacement's next opener folds into itself;
        # truncating it folds those frames into the *descriptor's* inode instead
        # and leaves 0 B beside the path. So the truncation is what makes a swap
        # safe, and skipping it is the hazard.
        try:
            with suppress(sqlite3.Error):
                rows = await (
                    await db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                ).fetchall()
                # (busy, frames in the journal, frames folded back). A checkpoint
                # another connection holds busy leaves frames beside the path --
                # the very journal the replacement replays -- so a pass that could
                # not truncate must not read as a clean one.
                if rows and (rows[0][0] or rows[0][1] != rows[0][2]):
                    logger.warning(
                        "%s: %s kept %s of %s journal frame(s) (checkpoint busy=%s);"
                        " the next opener of that path may replay them",
                        name,
                        db_path,
                        rows[0][1] - max(rows[0][2], 0),
                        rows[0][1],
                        rows[0][0],
                    )
        finally:
            # Shutdown cancels the background sweep, so a cancel can land in the
            # checkpoint above: a close it skipped would strand the connection's
            # worker thread for the life of the process.
            await db.close()


# Primary (override) classifications — derived from the OverrideClassificationLiteral
# type so the SQL filter stays in sync with the model definition.
PRIMARY_CLASSIFICATIONS: tuple[str, ...] = get_args(OverrideClassificationLiteral)

# Pattern classifications — the "how it manifests" axis (two-axis system).
PATTERN_CLASSIFICATIONS: tuple[str, ...] = get_args(PatternLiteral)

# Legacy history classifications — kept for backward compatibility with existing
# data and the HistoryClassificationLiteral type.  New code should use
# PATTERN_CLASSIFICATIONS.
HISTORY_CLASSIFICATIONS: tuple[str, ...] = get_args(HistoryClassificationLiteral)
_PRIMARY_CLASSIFICATIONS_SQL = (
    "(" + ", ".join(f"'{c}'" for c in PRIMARY_CLASSIFICATIONS) + ")"
)
_HISTORY_CLASSIFICATIONS_SQL = (
    "(" + ", ".join(f"'{c}'" for c in HISTORY_CLASSIFICATIONS) + ")"
)
_PATTERN_CLASSIFICATIONS_SQL = (
    "(" + ", ".join(f"'{c}'" for c in PATTERN_CLASSIFICATIONS) + ")"
)


# --- Auth constants and helpers ---
def _parse_session_ttl() -> int:
    """Parse SESSION_TTL_HOURS from env, defaulting to 30 days."""
    raw = os.environ.get("SESSION_TTL_HOURS", "")
    if not raw:
        return 24 * 30
    try:
        value = int(raw)
        return max(1, value)
    except ValueError as e:
        logger.warning("Invalid SESSION_TTL_HOURS value, using default 720h: %s", e)
        return 24 * 30


SESSION_TTL_HOURS = _parse_session_ttl()
SESSION_TTL_SECONDS = SESSION_TTL_HOURS * 3600

# Upper bound (hours) used by the one-time is_tool_session migration to identify
# pre-upgrade AI/chat tool sessions (minted with _AI_SESSION_TTL_HOURS = 8h and
# without SSO metadata) while preserving long-lived human sessions (default 720h).
_LEGACY_AI_TOOL_SESSION_MAX_TTL_HOURS = 8.5

#: The timestamp shape SQLite's ``CURRENT_TIMESTAMP``/``datetime('now')`` produce,
#: used for every TEXT column compared against them: session expiry (parsed by
#: :mod:`rootcoz.auth.session` to decide on a sliding-window renewal) and the SSO
#: identity/device-code timestamps. One definition so writer and readers cannot
#: drift apart.
SQL_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"


def current_session_ttl_hours() -> int:
    """Effective session TTL (#347): Settings (DB override) over the env boot default."""
    from rootcoz.config import get_settings

    return get_settings().session_ttl_hours


def current_session_ttl_seconds() -> int:
    """Cookie max-age companion of :func:`current_session_ttl_hours`."""
    return current_session_ttl_hours() * 3600


MIN_KEY_LENGTH = 16
VALID_USER_STATUSES = ("active", "pending", "rejected")

#: SSO providers that can own a ``user_identities`` row. The single list —
#: ``rootcoz.auth.registry`` re-exports it rather than declaring its own.
# The names live in a leaf module both storage and auth.sso can import.
# Re-exported so existing callers keep working.
SSO_PROVIDERS = SSO_PROVIDER_NAMES

#: Provenance recorded when the caller names none.
DEFAULT_CREATED_VIA = "internal"

#: How a users row came to exist. Reference data only — no authentication path
#: reads it, and it is written once at creation (a later link never changes it).
VALID_CREATED_VIA = ("internal", "admin", "proxy", *SSO_PROVIDERS)
#: Prefix reserved for system identities (``rootcoz-ai`` and friends). Enforced
#: by :func:`_validate_username`, the one check every creation path passes.
RESERVED_USERNAME_PREFIX = "rootcoz"

AI_SYSTEM_USERNAME = "rootcoz-ai"
SUPPORT_CHAT_JOB_ID = "__support__"


def validate_api_key(key: str) -> None:
    """Validate API key meets minimum requirements."""
    if len(key) < MIN_KEY_LENGTH:
        msg = f"API key must be at least {MIN_KEY_LENGTH} characters long"
        raise ValueError(msg)


def hash_api_key(key: str) -> str:
    """Hash an API key with HMAC-SHA256 for storage.

    Uses the encryption key (ROOTCOZ_ENCRYPTION_KEY) as the HMAC secret,
    which is stable across ADMIN_KEY rotations.

    Args:
        key: The raw API key to hash.

    Returns:
        Hex-encoded HMAC-SHA256 digest.
    """
    secret = get_hmac_secret()
    return hmac.new(secret.encode(), key.encode(), hashlib.sha256).hexdigest()


def generate_api_key() -> str:
    """Generate a random API key."""
    return f"rootcoz_{secrets.token_urlsafe(32)}"


# Valid roles for the three-tier RBAC system
VALID_ROLES: frozenset[str] = frozenset({"viewer", "reviewer", "operator", "admin"})


#: The shape a username may have. One definition: the register path validates
#: with it, and an SSO username hint is filtered by it before an account exists.
USERNAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{1,49}$")

#: Names reserved for system identities (``re-analyze`` and friends). A provider
#: hint that matches one is refused, never silently reassigned.
RESERVED_USERNAMES = frozenset(_SYSTEM_TAGS)


def _normalize_username(username: str) -> str:
    """Normalize a username to lowercase for case-insensitive uniqueness.

    All entry points (registration, tracking, admin creation) must call this
    before storing or looking up usernames.
    """
    return username.strip().lower()


def _validate_username(username: str) -> None:
    """Validate username format and reserved names.

    Normalizes to lowercase before checking, so callers that forget to
    call ``_normalize_username`` are still safe.
    """
    username = _normalize_username(username)
    if username == "admin":
        msg = "Username 'admin' is reserved"
        raise ValueError(msg)
    if username.startswith(RESERVED_USERNAME_PREFIX):
        # One choke point: registration, SSO account creation and proxy
        # provisioning all land here, so a reserved system identity cannot be
        # created by whichever path forgets the check.
        msg = f"Username '{username}' is reserved for system identities"
        raise ValueError(msg)
    if username in _SYSTEM_TAGS:
        msg = f"Username '{username}' conflicts with a reserved system tag"
        raise ValueError(msg)
    if ".." in username:
        msg = (
            f"Invalid username: '{username}'. Consecutive dots ('..') are not allowed."
        )
        raise ValueError(msg)
    if not USERNAME_PATTERN.match(username):
        msg = f"Invalid username: '{username}'. Must be 2-50 alphanumeric characters, dots, hyphens, underscores."
        raise ValueError(msg)


def is_creatable_username(username: str) -> bool:
    """Whether this name may be used for a new account.

    The single answer to "would ``create_user`` accept it", so a caller holding
    a provider-supplied name can refuse cleanly instead of catching the
    ``ValueError`` that ``create_user`` would raise.

    Args:
        username: Candidate name (normalisation is the caller's job).

    Returns:
        True when the name is well-formed and not reserved.
    """
    try:
        _validate_username(username)
    except ValueError:
        return False
    return True


def _hash_session_token(token: str) -> str:
    """Hash a session token for storage."""
    return hashlib.sha256(token.encode()).hexdigest()


# --- result_json storage format ---------------------------------------------
#
# The payload is the whole column's size (its bulk is the per-child analysis
# text), and it is always read back whole, so it is stored compressed:
#
#   TEXT   inline JSON — every row written before compression, and any payload
#          the codec cannot shrink
#   BLOB   zstd frame — every new row >= 1 KB that shrinks
#
# There is no marker column and no header byte: SQLite hands back ``str`` or
# ``bytes`` and ``typeof(result_json)`` says which in SQL. Every reader goes
# through :func:`parse_result_json`, so nothing else understands the two shapes.
# ``compression.zstd`` is stdlib from Python 3.14 on (PEP 784) — no dependency.
# The payload stays inline, with the per-group text repeated in every failure:
# normalising it into ``failure_groups`` measured ~0.1 % on top of zstd and was
# rejected on #409, not overlooked.
_RESULT_ZSTD_MIN_BYTES = 1024  # below this a frame is never smaller
_RESULT_ZSTD_LEVEL = 3  # 9.1x at 0.21 ms/row; level 9 buys 8% for 3x the CPU

# ``enriched_xml`` is a whole enriched JUnit document, and the row is read back
# whole, so a full-size one makes the row full-size. A report-sized document stays
# inline; this is 13.9x the largest one a real deployment stores (75,388 chars
# over 233 rows) and the guard below is the single point every write passes.
# Counted in ``len(str)`` characters, which is 1 MiB of ASCII XML.
_ENRICHED_XML_INLINE_MAX_CHARS = 1024 * 1024

# Every ``result_json`` write for a job holds that job's lock from the read to the
# commit, so no write of this process can move the row between the two. The lock is
# per job: a slow encode delays only that job's writers, and the SQLite write lock is
# still taken after the encode.
#
# The lock is process-local, so it orders this process's writers and nobody else's:
# two uvicorn workers writing the same job do not see each other's lock, and their
# read/merge/encode happens before SQLite's write lock. That is why every write also
# proves inside its transaction that the row still is the one it encoded -- see
# :func:`_write_result` and :func:`_begin_guarded_write`. This is not the
# compare-on-every-read design: the lock keeps this process's ordering, the guard
# covers the other process.
_job_write_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def _job_write_lock(job_id: str) -> asyncio.Lock:
    """Return the lock that serialises every ``result_json`` write for *job_id*.

    Weakly held, so a finished job's lock is collected as soon as no task holds or
    waits for it: the registry cannot grow with the number of jobs.
    """
    lock = _job_write_locks.get(job_id)
    if lock is None:
        lock = asyncio.Lock()
        _job_write_locks[job_id] = lock
    return lock


#: What a write's read and encode were based on: ``(result_json, status)``.
_WriteState = tuple[bytes | str | None, str | None]

#: What one write attempt did. ``"stale"`` means the row moved under the encode, so
#: the attempt is redone on a fresh read instead of landing.
_WriteOutcome = Literal["landed", "stale", "refused"]

#: Attempts per write before a rival's write stands. Bounded on purpose: a row that
#: another process keeps moving is left to that process -- a lost race, not a loop.
_RESULT_WRITE_ATTEMPTS = 3


async def _read_write_state(db: aiosqlite.Connection, job_id: str) -> _WriteState:
    """Return the ``(result_json, status)`` a write on *job_id* is based on."""
    row = await (
        await db.execute(
            "SELECT result_json, status FROM results WHERE job_id = ?", (job_id,)
        )
    ).fetchone()
    return (None, None) if row is None else (row[0], row[1])


async def _begin_guarded_write(
    db: aiosqlite.Connection, job_id: str, expect: _WriteState
) -> bool:
    """Open the write transaction, refusing it when the row moved since *expect*.

    ``BEGIN IMMEDIATE`` holds SQLite's write lock, so this compare and the write
    that follows are one step for every other process as well: a payload encoded
    from *expect* can never land on a row another process already changed. Compare
    the payload and the status, because a decision encoded from either (a
    ``skip_terminal`` check, a merged status) is void once either moved.
    """
    await db.execute("BEGIN IMMEDIATE")
    if await _read_write_state(db, job_id) == expect:
        return True
    await db.execute("ROLLBACK")
    return False


async def _write_result(
    job_id: str,
    writer: str,
    attempt: Callable[[], Awaitable[_WriteOutcome]],
) -> bool:
    """Run *attempt* under the job's write lock until it lands on the row it read.

    A ``"stale"`` attempt re-reads, re-merges and re-encodes inside the same lock,
    so the retry is decided from the row the other process left behind rather than
    from the read that no longer applies.

    Returns:
        True when the write landed, False when it was refused or the race was lost
        (bounded retries, then the rival's write stands -- stated outcome).
    """
    async with _job_write_lock(job_id):
        tries_left = _RESULT_WRITE_ATTEMPTS
        while True:
            outcome = await attempt()
            if outcome == "landed":
                return True
            tries_left -= 1
            if outcome == "refused" or tries_left <= 0:
                if outcome == "stale":
                    logger.warning(
                        f"job_id={job_id}: {writer} lost the write race after "
                        f"{_RESULT_WRITE_ATTEMPTS} attempts -- another process wrote "
                        "the row every time, so its payload is kept and this write "
                        "was dropped"
                    )
                return False
            logger.warning(
                f"job_id={job_id}: {writer} found the row changed by another process "
                "since it read it (payload or status), re-reading and retrying"
            )


def _encode_result_text(raw: str) -> bytes | str:
    """Return *raw* as a zstd frame when that is smaller, else *raw* unchanged."""
    data = raw.encode()
    if len(data) < _RESULT_ZSTD_MIN_BYTES:
        return raw
    frame = zstd.compress(data, _RESULT_ZSTD_LEVEL)
    # min(frame, raw): a row can never grow. The size gate is only a CPU shortcut.
    return frame if len(frame) < len(data) else raw


def _drop_oversized_enriched_xml(
    payload: dict[str, Any], job_id: str
) -> dict[str, Any] | None:
    """Keep a full-size enriched JUnit document out of ``result_json``.

    Mutates *payload*: the field becomes ``None`` and ``enriched_xml_omitted``
    records what was dropped and against which limit, so a reader can tell "too
    large to store" from "no enriched document was produced". Never raises --
    refusing the field must not lose the analysis the same write carries.

    Returns the omission this call made, or ``None`` when it made none. The caller
    reports that value (see :func:`_audit_enriched_xml_omission`): the record says
    *this encode dropped a document*, which the stored marker cannot, because a row
    can be written twice with two same-sized documents and the marker would look
    unchanged.

    A stored document and an omission notice cannot both be true, so a payload that
    carries a document that fits loses the marker a previous write left behind. A
    payload with no document at all is left as it is: a patch that round-trips the
    stored payload must keep the notice that belongs to the row.
    """
    xml = payload.get("enriched_xml")
    if not isinstance(xml, str):
        return None
    if len(xml) <= _ENRICHED_XML_INLINE_MAX_CHARS:
        payload.pop("enriched_xml_omitted", None)
        return None
    logger.warning(
        f"job_id={job_id}: enriched_xml is {len(xml)} chars, above the "
        f"{_ENRICHED_XML_INLINE_MAX_CHARS}-char inline limit, so it is left out of "
        "result_json; the payload being committed records enriched_xml_omitted "
        "instead"
    )
    payload["enriched_xml"] = None
    payload["enriched_xml_omitted"] = {
        "characters": len(xml),
        "limit": _ENRICHED_XML_INLINE_MAX_CHARS,
    }
    return payload["enriched_xml_omitted"]


def _dump_result_json(
    result: dict[str, Any] | None, *, job_id: str
) -> tuple[bytes | str | None, dict[str, Any] | None]:
    """Serialise *result* and report the ``enriched_xml`` it had to drop.

    The one place every payload write is encoded, so it is also the one place a
    full-size ``enriched_xml`` is kept out of the row: see
    :func:`_drop_oversized_enriched_xml`. The second element is that guard's
    verdict -- ``None`` unless this encode dropped a document -- and it exists so
    the writer can audit a drop it actually made instead of guessing one from the
    payload afterwards.
    """
    if result is None:
        return None, None
    omitted = _drop_oversized_enriched_xml(result, job_id)
    return _encode_result_text(json.dumps(result)), omitted


#: The app's audit sink for a document this encoder refused to store (#456).
_enriched_xml_omission_sink: Callable[[str, dict[str, Any]], Awaitable[None]] | None = (
    None
)


def set_enriched_xml_omission_sink(
    sink: Callable[[str, dict[str, Any]], Awaitable[None]] | None,
) -> None:
    """Register the sink an omitted ``enriched_xml`` document is reported to."""
    global _enriched_xml_omission_sink
    _enriched_xml_omission_sink = sink


async def _audit_enriched_xml_omission(
    job_id: str, omitted: dict[str, Any] | None
) -> None:
    """Report the document this write dropped to the app's audit sink."""
    if not omitted:
        return
    sink = _enriched_xml_omission_sink
    if sink is None:
        logger.warning(
            f"job_id={job_id}: no enriched_xml omission audit sink is registered, so "
            "the dropped document was not audited (the row still records the omission)"
        )
        return
    await sink(job_id, omitted)


_ZSTD_FRAME_MAGIC = b"\x28\xb5\x2f\xfd"

# What an operator can actually do about a row this build has no codec for.
_RESULT_ENCODING_REMEDY = (
    "Run a rootcoz build that has the result_json codec to read it, "
    "or restore a pre-compression copy of the database."
)

# A frame this build's codec refuses cannot be decoded by upgrading: the bytes
# are damaged, so only a good copy (or a later write) brings the row back.
_DAMAGED_RESULT_REMEDY = (
    "Nothing in this build can repair it: restore a pre-compression copy of the "
    "database, or let the job's next write replace the unreadable payload."
)


class UnreadableResultJson(Exception):
    """Stored ``result_json`` content this build cannot decode.

    Never fatal on a read path: readers use ``parse_result_json_lenient`` or
    catch this and report the row. Two causes, kept apart because the operator
    action differs: :class:`UnsupportedResultEncoding` (no codec here) and
    :class:`DamagedResultEncoding` (our codec refused the bytes).
    """


class UnsupportedResultEncoding(UnreadableResultJson):
    """Stored ``result_json`` uses an encoding this build has no codec for.

    Not corruption: the payload is intact, a newer build (another result_json
    codec) wrote it and this build simply predates that codec. Upgrading fixes
    it, which is why it is not :class:`DamagedResultEncoding`.
    """


class DamagedResultEncoding(UnreadableResultJson):
    """Stored ``result_json`` is a frame this build's codec will not inflate.

    The bytes carry this build's zstd frame magic, so the codec is present and
    a valid frame would decompress: refusing them means the stored bytes are
    truncated or corrupt. Damage, not a missing encoding.
    """


# Rows a startup scan had to skip because this build cannot decode them.
# Read by the /api/health ``result_json`` entry so an operator sees the
# degraded-data count without grepping the startup log.
_undecodable_result_ids: set[str] = set()


def undecodable_result_count() -> int:
    """Count of stored results this process could not decode at startup."""
    return len(_undecodable_result_ids)


def _note_unreadable_result(job_id: str, exc: UnreadableResultJson) -> bool:
    """Warn once for a skipped row, naming it, and count it for health.

    The one place that tells the two causes apart: a frame this build's own codec
    refused (truncated or corrupt) is not a payload that is still intact.

    Returns:
        ``True`` when *exc* is damage, so a scan reporting the causes apart does
        not repeat the classification its callers must otherwise duplicate.
    """
    _undecodable_result_ids.add(job_id)
    if isinstance(exc, DamagedResultEncoding):
        logger.warning(
            f"Startup skipped job_id={job_id}: result_json is a damaged "
            "(truncated or corrupt) compressed frame, which this build cannot "
            "inflate. The stored payload was not modified."
        )
        return True
    logger.warning(
        f"Startup skipped job_id={job_id}: result_json uses an encoding this "
        "build cannot decode (a compressed frame or a newer encoding). The row "
        "is intact and was not modified."
    )
    return False


def _unsupported_result_encoding(raw: str | bytes) -> str | None:
    """Describe why *raw* needs a codec this build lacks, or None if it does not.

    A ``result_json`` comes back as bytes holding a zstd frame when the row was
    written by a build with result_json compression. Without this check non-frame
    bytes reach ``json.loads``, which raises a bare ``UnicodeDecodeError`` that
    says nothing about the cause. Single source of that message.

    Only ever asked after ``zstd.decompress`` refused *raw* and *raw* is not a
    frame of ours: our own magic that will not inflate is damage, which
    :func:`parse_result_json` reports as ``DamagedResultEncoding`` instead.
    """
    if not isinstance(raw, bytes):
        return None
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return (
            "result_json is not UTF-8 text: the row was written by a build with a "
            "newer result_json encoding, which this build cannot decode. "
            f"{_RESULT_ENCODING_REMEDY}"
        )
    return None


def parse_result_json(
    raw: bytes | bytearray | str | None, *, job_id: str = ""
) -> dict[str, Any] | None:
    """Decode and validate a ``result_json`` blob.

    Args:
        raw: The raw column value — JSON text, or a zstd frame written by
            :func:`_encode_result_text` — or None.
        job_id: Optional job_id for log messages.

    Returns:
        Parsed dict when valid, None when *raw* is empty/malformed.

    Raises:
        DamagedResultEncoding: *raw* is a zstd frame this build's codec refuses
            (truncated or corrupt).
        UnsupportedResultEncoding: *raw* is encoded with something this build
            has no codec for. Callers that must not die on either (startup
            scans) use ``parse_result_json_lenient``, or catch
            ``UnreadableResultJson``.
    """
    if not raw:
        return None
    stored = raw
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = zstd.decompress(raw)
        except zstd.ZstdError as exc:
            blob = bytes(raw)
            if blob.startswith(_ZSTD_FRAME_MAGIC):
                # Our magic, our codec: a valid zstd frame always decompresses,
                # so a refusal is damage -- not an encoding to go and install.
                raise DamagedResultEncoding(
                    f"job_id={job_id or '?'}: result_json is a zstd frame "
                    f"({_ZSTD_FRAME_MAGIC.hex(' ')}): the row was written by a "
                    "build with result_json compression, but the frame is "
                    f"truncated or corrupt ({exc}). {_DAMAGED_RESULT_REMEDY}"
                ) from None
            # Not a frame of ours: bytes from a codec this build lacks, or plain
            # JSON text stored as bytes.
            unsupported = _unsupported_result_encoding(blob)
            if unsupported is not None:
                raise UnsupportedResultEncoding(
                    f"job_id={job_id or '?'}: {unsupported}"
                ) from None
            raw = blob.decode("utf-8")  # plain JSON bytes, no frame
    try:
        data = json.loads(raw)
    except UnicodeDecodeError, json.JSONDecodeError, TypeError:
        # Malformed JSON degrades: every read path sees None instead of an
        # exception, and no writer overwrites the row.
        logger.error(
            f"parse_result_json: unreadable result_json for job_id={job_id} "
            f"(stored {type(stored).__name__}, {len(stored)} chars/bytes), skipping"
        )
        return None
    if not isinstance(data, dict):
        logger.warning(
            f"parse_result_json: result_json is not a dict for job_id={job_id}, skipping"
        )
        return None
    return data


def parse_result_json_lenient(
    raw: bytes | bytearray | str | None, *, job_id: str = ""
) -> dict[str, Any] | None:
    """``parse_result_json`` for scans where one row must not abort startup.

    Only an undecodable *payload* degrades to None. Programming errors inside
    parsing still raise. Callers that must know a row was skipped (the
    failure-history backfill, the waiting-job rollback, the migrations) call
    ``parse_result_json`` and handle ``UnreadableResultJson`` themselves.
    """
    try:
        return parse_result_json(raw, job_id=job_id)
    except UnreadableResultJson as exc:
        logger.debug(f"Startup scan skipped a stored result: {exc}")
        return None


async def _migrate_add_column(
    db: aiosqlite.Connection,
    table: str,
    column: str,
    column_def: str,
) -> bool:
    """Add a column if absent; return whether this connection added it.

    Args:
        db: Active database connection.
        table: Table name.
        column: Column name to check/add.
        column_def: Full column definition (e.g. "TEXT NOT NULL DEFAULT ''").
    """
    cursor = await db.execute(f"PRAGMA table_info({table})")
    columns = {row[1] for row in await cursor.fetchall()}
    if column not in columns:
        try:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_def}")
            logger.info(f"Migration: added {column} column to {table}")
            return True
        except sqlite3.OperationalError as exc:
            # Handle race: concurrent init_db may have added the column already
            logger.debug(
                f"Migration: ALTER TABLE {table} ADD COLUMN {column} failed: {exc}"
            )
            cursor = await db.execute(f"PRAGMA table_info({table})")
            columns = {row[1] for row in await cursor.fetchall()}
            if column not in columns:
                raise
            logger.debug(f"Migration: {table}.{column} added by concurrent process")
    else:
        logger.debug(f"Migration: {table} already has {column} column")
    return False


async def _add_signature_v2_column(
    db: aiosqlite.Connection, table: str, index: str
) -> None:
    """Give *table* its ``error_signature_v2`` column and index, idempotently.

    The column is nullable on purpose: a NULL is exactly what a row written
    before the v2 rules carries, and the resolution helpers read that as "fall
    back to the anchor".

    The partial index is needed because ``signature_match()`` tests both columns
    with an OR and SQLite uses one index per branch -- without it the v2 side of
    every signature lookup is a table scan. It stays small because it indexes
    nothing but the rows that have a v2 hash.

    Args:
        db: Active database connection.
        table: Table that carries ``error_signature``.
        index: Name for the new index on ``error_signature_v2``.
    """
    await _migrate_add_column(db, table, "error_signature_v2", "TEXT")
    await db.execute(
        f"CREATE INDEX IF NOT EXISTS {index} ON {table} (error_signature_v2)"
        " WHERE error_signature_v2 IS NOT NULL"
    )


async def _ensure_migrations_table(db: aiosqlite.Connection) -> None:
    """Create the ``_migrations_applied`` tracking table if it does not exist.

    Also handles legacy DBs that created the table without ``applied_at``
    by adding the column when missing.
    """
    await db.execute(
        "CREATE TABLE IF NOT EXISTS _migrations_applied "
        "(key TEXT PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    # Legacy DBs may have the table without the applied_at column.
    # Use a plain DEFAULT (no CURRENT_TIMESTAMP) for ALTER TABLE compatibility.
    cursor = await db.execute("PRAGMA table_info(_migrations_applied)")
    columns = {row[1] for row in await cursor.fetchall()}
    if "applied_at" not in columns:
        await db.execute(
            "ALTER TABLE _migrations_applied ADD COLUMN applied_at TIMESTAMP"
        )


async def _migration_applied(db: aiosqlite.Connection, key: str) -> bool:
    """Return True if the migration *key* has already been applied."""
    await _ensure_migrations_table(db)
    cursor = await db.execute("SELECT 1 FROM _migrations_applied WHERE key = ?", (key,))
    return await cursor.fetchone() is not None


async def _mark_migration_applied(db: aiosqlite.Connection, key: str) -> None:
    """Record that migration *key* has been applied."""
    await db.execute(
        "INSERT OR IGNORE INTO _migrations_applied (key) VALUES (?)", (key,)
    )


async def _claim_migration(db: aiosqlite.Connection, key: str) -> bool:
    """Atomically claim a migration key so only one process runs the backfill.

    Uses INSERT OR IGNORE + changes() to serialize concurrent init_db() calls.
    Returns True if this caller won the claim (should run the backfill),
    False if another process already claimed/applied it.
    """
    await _ensure_migrations_table(db)
    await db.execute(
        "INSERT OR IGNORE INTO _migrations_applied (key) VALUES (?)", (key,)
    )
    cursor = await db.execute("SELECT changes()")
    row = await cursor.fetchone()
    return row is not None and row[0] == 1


# One UPDATE per derived row, shared by the background sweep, keyed by name so
# the statement can also compare: a row whose columns already match its payload
# is left alone, so the rows a frame cannot shrink cost no write per boot.
#
# The payload is the compare-and-swap key, not the rowid: the columns were
# derived from the text this sweep read, across an ``asyncio.to_thread`` window.
# A concurrent ``patch_result_json`` rewrites the payload *and* its columns in
# one transaction, so it must win here — a rowid-only update would replace its
# ``failure_ids`` with the stale list and stamp it current, and no later pass
# would find the new failure by identifier again. Losing the CAS leaves the row
# below the swept version, so the next pass derives it from the newer payload.
# The ``typeof`` guard keeps that from applying to a row a concurrent
# compression pass just turned into a frame.
#
# A column is only written when the payload speaks about it, and `key presence`
# is that test — the same one the writer uses. A partial ``update_status``
# payload omits keys by design (it keeps ``build_id``, ``summary`` and
# ``failure_ids`` in the columns while its payload has none), so an absent key
# means "this payload does not know" and overwriting would strip the identity the
# writer deliberately preserved and make those failures unfindable by identifier.
# An empty value under a *present* key is the opposite: a clear, which the writer
# applied and which the sweep must apply too — keeping it ("``:v <> ''``") would
# leave a cleared submitter in the picker forever once the row is compressed and
# no version-gated pass can revisit it. ``failure_ids`` is only a superset
# prefilter (``find_failure_by_uuid`` still verifies against the payload), so a
# stale entry costs a re-read, never a wrong answer. An omitted key still leaves
# "columns disagree with the payload", so each pass re-writes such a row once with
# the same values: one no-op UPDATE per boot, never a lost or a stuck column.
_RESULTS_DENORM_UPDATE_SQL = (
    "UPDATE results SET"
    " result_json = COALESCE(:frame, result_json),"
    " job_name = CASE WHEN :job_name_present"
    " THEN :job_name ELSE job_name END,"
    " build_number = CASE WHEN :build_number_present"
    " THEN :build_number ELSE build_number END,"
    " build_id = CASE WHEN :build_id_present"
    " THEN :build_id ELSE build_id END,"
    " submitted_by = CASE WHEN :submitted_by_present"
    " THEN :submitted_by ELSE submitted_by END,"
    " summary = CASE WHEN :summary_present"
    " THEN :summary ELSE summary END,"
    " display_name = CASE WHEN :display_name_present"
    " THEN :display_name ELSE display_name END,"
    " failure_ids = CASE WHEN :failure_ids_present"
    " THEN :failure_ids ELSE failure_ids END,"
    " failure_count = CASE WHEN :failure_count_present"
    " THEN :failure_count ELSE failure_count END,"
    " passed_count = CASE WHEN :passed_count_present"
    " THEN :passed_count ELSE passed_count END,"
    " denorm_version = :denorm_version"
    " WHERE rowid = :rid AND (:frame IS NULL OR typeof(result_json) = 'text')"
    " AND result_json = :payload"
    " AND (:frame IS NOT NULL"
    " OR denorm_version IS NOT :denorm_version"
    " OR (job_name, build_number, build_id, submitted_by, summary, display_name,"
    " failure_ids, failure_count, passed_count) IS NOT (:job_name, :build_number,"
    " :build_id, :submitted_by, :summary, :display_name, :failure_ids,"
    " :failure_count, :passed_count))"
)

# The sweep's two pending sets. The unproven set runs first, so a row it
# re-derives is not picked up again by the version-gated set in the same pass.
#
# ``_DENORM_PENDING_BELOW`` is the ordinary work: a row an older build inserted
# (inline TEXT or an already-compressed BLOB at an older denorm_version), derived
# for the first time at the current version. It is resumable by rowid, so the
# expensive first pass over a legacy database keeps its progress across a restart.
#
# ``_DENORM_PENDING_UNPROVEN`` is the mixed-version window. A pre-compression
# build updating a row leaves ``denorm_version`` at its current value and only
# refreshes the identity columns it knows, so that row can sit at the current
# version while its newer payload disagrees with ``submitted_by``, ``summary``,
# ``display_name`` and ``failure_ids`` — and a version-only gate would never
# revisit it, leaving the stale columns (and unfindable failures) behind
# forever. Such a build cannot touch a compressed row: its ``parse_result_json``
# cannot decode a frame. So the row the sweep can still doubt is exactly the
# TEXT one, and the version integer alone cannot be trusted for it. That is the
# invariant this sweep and the writers agree on:
#
#   BLOB at the current version => the columns were derived from that payload
#   (only this build writes a frame, and it frames a payload it just derived).
#   TEXT => unproven, derive again before anything compresses it.
#
# Cost: everything that is still TEXT after a pass — payloads below the 1 KB
# compression gate, and payloads a frame would not shrink — is parsed once per
# boot, and only rows whose columns disagree with that payload are written. That
# is the residue the compression sweep already re-reads on every boot, and it is
# the cheapest check that catches a payload rewritten behind the version's back
# without a full column-vs-payload compare in SQL (impossible: ``json_extract``
# cannot read a frame).
_DENORM_PENDING_BELOW = "result_json IS NOT NULL AND COALESCE(denorm_version, 0) < ?"
_DENORM_PENDING_UNPROVEN = (
    "typeof(result_json) = 'text' AND COALESCE(denorm_version, 0) >= ?"
)

# Bumped whenever the denormalized columns change shape: a row written by a
# build that does not know a column keeps its default, and backfill_results_denorm
# re-derives every row still below this version. That makes the backfill
# idempotent and re-runnable instead of a one-shot claim, so a mixed-version
# window (an old build inserting rows after the sweep) converges on the next boot.
_RESULTS_DENORM_VERSION = TEST_COUNTS_DENORM_VERSION

# Claim key for "this build knows the denormalized columns". Marked in init_db,
# which stays schema-only: the columns themselves are derived by
# backfill_results_denorm in the background, after /health can answer.
_RESULTS_DENORM_KEY = "backfill_results_denorm_v3"

_TEST_COUNTS_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_results_test_counts"
    " ON results (failure_count, passed_count, created_at DESC)"
)
_PENDING_TEST_COUNTS_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_results_denorm_pending_v3"
    f" ON results (denorm_version) WHERE denorm_version < {_RESULTS_DENORM_VERSION}"
)
_TEXT_PAYLOAD_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_results_text_payload"
    " ON results (denorm_version) WHERE typeof(result_json) = 'text'"
)
_TEST_COUNT_INDEXES: tuple[tuple[str, str], ...] = (
    ("idx_results_test_counts", _TEST_COUNTS_INDEX_SQL),
    ("idx_results_denorm_pending_v3", _PENDING_TEST_COUNTS_INDEX_SQL),
    ("idx_results_text_payload", _TEXT_PAYLOAD_INDEX_SQL),
)
_FH_CHILD_JOB_INDEX: tuple[str, str] = (
    "idx_fh_child_job_name",
    (
        "CREATE INDEX IF NOT EXISTS idx_fh_child_job_name"
        " ON failure_history (child_job_name) WHERE child_job_name != ''"
    ),
)
_TEST_ENTRIES_CHILD_JOB_INDEX: tuple[str, str] = (
    "idx_test_entries_child_job",
    (
        "CREATE INDEX IF NOT EXISTS idx_test_entries_child_job"
        " ON test_entries (child_job_name, job_id) WHERE child_job_name != ''"
    ),
)
_TEST_ENTRIES_NAME_JOB_STATUS_INDEX: tuple[str, str] = (
    "idx_test_entries_name_job_status",
    (
        "CREATE INDEX IF NOT EXISTS idx_test_entries_name_job_status"
        " ON test_entries (test_name, job_id, status, child_job_name)"
    ),
)
_RESULTS_CHILD_JOBS_PENDING_INDEX: tuple[str, str] = (
    "idx_results_child_jobs_pending",
    (
        "CREATE INDEX IF NOT EXISTS idx_results_child_jobs_pending"
        " ON results (child_jobs_synced)"
        " WHERE status = 'completed' AND result_json IS NOT NULL"
        " AND child_jobs_synced = 0"
    ),
)
_CHILD_JOB_INDEXES: tuple[tuple[str, str], ...] = (
    _FH_CHILD_JOB_INDEX,
    _TEST_ENTRIES_CHILD_JOB_INDEX,
    _TEST_ENTRIES_NAME_JOB_STATUS_INDEX,
    _RESULTS_CHILD_JOBS_PENDING_INDEX,
)


async def _ensure_deferred_indexes(
    db: aiosqlite.Connection,
    indexes: Sequence[tuple[str, str]],
    *,
    sweep: _SweepDb | None = None,
) -> None:
    """Create deferred indexes if any are missing.

    Checks ``sqlite_master`` with a read-only query first so steady-state boots
    take zero write locks and issue zero DDL. Each missing index builds in its
    own autocommit DDL statement rather than holding one write transaction
    across multiple index builds.
    """
    names = [name for name, _ in indexes]
    placeholders = ", ".join("?" * len(names))
    existing = {
        row[0]
        for row in await (
            await db.execute(
                "SELECT name FROM sqlite_master"
                f" WHERE type='index' AND name IN ({placeholders})",
                names,
            )
        ).fetchall()
    }
    if len(existing) == len(indexes):
        return
    for index_name, create_sql in indexes:
        if index_name in existing:
            continue
        if sweep is not None and not _sweep_path_still_pinned(sweep):
            sweep.moved = True
            break
        await db.execute(create_sql)


async def _ensure_test_count_indexes(
    db: aiosqlite.Connection, *, sweep: _SweepDb | None = None
) -> None:
    """Create the ``test_result`` filter indexes if any are missing."""
    await _ensure_deferred_indexes(db, _TEST_COUNT_INDEXES, sweep=sweep)


async def _ensure_child_job_indexes(
    db: aiosqlite.Connection, *, sweep: _SweepDb | None = None
) -> None:
    """Create the child-job history partial indexes if any are missing."""
    await _ensure_deferred_indexes(db, _CHILD_JOB_INDEXES, sweep=sweep)


def _extract_child_job_rows(
    rows: Sequence[aiosqlite.Row],
) -> list[tuple[int, str, Any, list[str]]]:
    """Parse stored payloads off the event loop for ``result_child_jobs`` sync."""
    parsed: list[tuple[int, str, Any, list[str]]] = []
    for row in rows:
        job_id = row["job_id"]
        raw_payload = row["result_json"]
        try:
            payload = parse_result_json(raw_payload, job_id=job_id)
        except UnreadableResultJson as exc:
            # Leave only this row pending (child_jobs_synced = 0) so other
            # readable rows converge and are never rescanned.
            _note_unreadable_result(job_id, exc)
            continue
        if payload is None:
            # Malformed or non-dict JSON must stay pending so a later repair
            # (even by an older writer) is still synced and existing mappings
            # are not cleared.
            continue
        parsed.append(
            (row["rid"], job_id, raw_payload, _extract_child_job_names(payload))
        )
    return parsed


async def _backfill_result_child_jobs(
    sweep: _SweepDb,
    batch_size: int = 200,
) -> int:
    """Background per-row backfill of ``result_child_jobs`` from completed results.

    Gated per row via ``results.child_jobs_synced = 0`` (indexed by
    ``idx_results_child_jobs_pending``) with a ``result_json`` compare-and-swap:
    - Readable rows are marked ``child_jobs_synced = 1`` per page, so one
      unreadable payload never forces repeat scans of readable rows.
    - Concurrent live writes that replace ``result_json`` win the CAS, so
      backfill never inserts stale child names over newer edits.
    - No global completion marker is set, so rows written by older
      mixed-version writers (default ``child_jobs_synced = 0``) are picked up
      on subsequent sweeps.
    """
    db = sweep.db
    rowid = 0
    synced = 0
    while True:
        cursor = await db.execute(
            "SELECT rowid AS rid, job_id, result_json FROM results"
            " WHERE rowid > ? AND status = 'completed'"
            " AND result_json IS NOT NULL AND child_jobs_synced = 0"
            " ORDER BY rowid LIMIT ?",
            (rowid, batch_size),
        )
        rows = await cursor.fetchall()
        if not rows:
            break
        rowid = rows[-1]["rid"]
        parsed = await asyncio.to_thread(_extract_child_job_rows, rows)
        page_synced = 0
        for rid, job_id, raw_payload, child_names in parsed:
            cas = await db.execute(
                "UPDATE results SET child_jobs_synced = 1"
                " WHERE rowid = ? AND status = 'completed'"
                " AND child_jobs_synced = 0 AND result_json = ?",
                (rid, raw_payload),
            )
            if cas.rowcount != 1:
                continue
            await _replace_result_child_jobs(db, job_id, child_names)
            page_synced += 1
        if not _sweep_path_still_pinned(sweep):
            await db.rollback()
            sweep.moved = True
            return synced
        await db.commit()
        synced += page_synced
    if synced:
        logger.info(
            "Migration: synced result_child_jobs for %d completed result(s)",
            synced,
        )
    return synced


# One-shot: the plain-column index replaced an expression index of the same
# name, and CREATE INDEX IF NOT EXISTS would keep the old one silently. Dropped
# once, not every boot — a rebuild reads every row's payload.
_SUBMITTED_BY_INDEX_KEY = "results_submitted_by_index_plain_v1"


def _denorm_row_params(
    rows: Sequence[aiosqlite.Row], *, compress: bool = False
) -> list[dict[str, Any]]:
    """``UPDATE`` parameters for one page, parsed off the event loop.

    Keyed by name: the UPDATE reuses each derived value to tell whether the row
    already matches its payload.

    *compress* also frames the payload in the same parameters, so the frame and
    the columns derived from that exact payload are written by one statement. That
    is what lets a compressed row at the current version mean "these columns came
    from this payload": a pre-compression build can still rewrite a TEXT row after
    the sweep passed it, and framing that text without re-deriving would leave its
    filters stale in a row no later sweep visits.
    """
    params: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = parse_result_json(row["result_json"], job_id=row["job_id"])
        except UnreadableResultJson as exc:
            # A payload this build cannot decode must not abort the pass, and its
            # columns must not be derived from it: the row stays pending.
            _note_unreadable_result(row["job_id"], exc)
            continue
        values = dict(zip(_DENORM_COLUMNS, _extract_denormalized_fields(payload)))
        present = _denorm_presence(payload)
        frame = (
            _encode_result_text(row["result_json"])
            if compress and isinstance(row["result_json"], str)
            else None
        )
        params.append(
            {
                **values,
                **{f"{column}_present": present[column] for column in values},
                # A payload that would not shrink stays TEXT: ``None`` keeps it.
                "frame": frame if isinstance(frame, bytes) else None,
                "denorm_version": _RESULTS_DENORM_VERSION,
                "rid": row["rid"],
                "payload": row["result_json"],
            }
        )
    return params


async def _derive_denorm_pages(
    sweep: _SweepDb,
    where: str,
    where_params: Sequence[Any],
    batch_size: int,
) -> int:
    """Derive one pending set, keyset-paged, one transaction per page.

    Every page runs on the pass's own connection, so a page can never be
    resolved to a file the pass did not open. The file is re-stated before each
    page commits, and a page whose path moved is rolled back rather than counted.

    Returns:
        Rows whose columns this pass actually rewrote.
    """
    rowid = 0
    done = 0
    while True:
        cursor = await sweep.db.execute(
            "SELECT rowid AS rid, job_id, result_json FROM results"
            f" WHERE rowid > ? AND {where} ORDER BY rowid LIMIT ?",
            (rowid, *where_params, batch_size),
        )
        rows = await cursor.fetchall()
        if not rows:
            return done
        rowid = rows[-1]["rid"]
        # Parsing a multi-MB payload must not stall /health (#402).
        derived = 0
        for params in await asyncio.to_thread(_denorm_row_params, rows):
            cursor = await sweep.db.execute(_RESULTS_DENORM_UPDATE_SQL, params)
            derived += cursor.rowcount
        if not _sweep_path_still_pinned(sweep):
            await sweep.db.rollback()
            sweep.moved = True
            return done
        await sweep.db.commit()
        done += derived
        logger.debug(
            "Migration: %d result(s) derived so far, cursor rowid=%d",
            done,
            rowid,
        )


async def backfill_results_denorm(batch_size: int = 200) -> int:
    """Derive every denormalized ``results`` column from the stored payload.

    Gated per row, not claimed once: a build that does not know a column keeps
    writing rows without it during a mixed-version window, and only a re-runnable
    sweep makes that converge. Two sets are pending — a row below the current
    version, and a row still holding inline TEXT at the current version, which is
    the only shape an older build can still rewrite behind the version's back (see
    ``_DENORM_PENDING_BELOW``/``_DENORM_PENDING_UNPROVEN``). A compressed row at
    the current version is final: it was derived from that exact payload, and an
    older build cannot decode a frame to disagree with it.

    Runs in the background, never inside ``init_db``: it parses every legacy
    payload, which on a large database outlives the startup probe and would
    crash-loop the pod with the transaction rolled back on every boot. One page
    per transaction, so an interrupted pass keeps the progress of the version-
    gated set and resumes where it stopped.

    Args:
        batch_size: Rows per keyset page, and per transaction.

    Returns:
        Rows whose columns this pass rewrote.
    """
    if batch_size <= 0:
        raise ValueError("batch_size must be > 0")
    # One path and one connection for the whole pass: a DB_PATH rebind or a file
    # swapped in mid-sweep must not send the next page to another database.
    db_path = current_db_path()
    async with _open_sweep_db(db_path, "denorm backfill") as sweep:
        if sweep is None:
            return 0
        db = sweep.db
        cursor = await db.execute(
            "SELECT COUNT(*) FROM results WHERE"
            f" ({_DENORM_PENDING_BELOW}) OR ({_DENORM_PENDING_UNPROVEN})",
            (_RESULTS_DENORM_VERSION, _RESULTS_DENORM_VERSION),
        )
        pending = (await cursor.fetchone())[0]
        done = 0
        sweep_failed = False
        try:
            if pending:
                logger.info(
                    "Migration: deriving denormalized columns for %d results row(s)",
                    pending,
                )
                done = await _derive_denorm_pages(
                    sweep,
                    _DENORM_PENDING_UNPROVEN,
                    (_RESULTS_DENORM_VERSION,),
                    batch_size,
                )
                # Second: rows an older build inserted and never derived at all.
                if not sweep.moved:
                    done += await _derive_denorm_pages(
                        sweep,
                        _DENORM_PENDING_BELOW,
                        (_RESULTS_DENORM_VERSION,),
                        batch_size,
                    )
            if not sweep.moved:
                await _backfill_result_child_jobs(sweep, batch_size)
        except BaseException:
            sweep_failed = True
            raise
        finally:
            # Ensure deferred large-table indexes in the background (including
            # when pending == 0 or a derivation page raised a transient error)
            # so upgraded non-empty DBs never stall init_db() / /health.
            if not sweep.moved:
                if sweep_failed:
                    for ensure_fn, label in (
                        (_ensure_test_count_indexes, "test_result"),
                        (_ensure_child_job_indexes, "child_job"),
                    ):
                        try:
                            if db.in_transaction:
                                await db.rollback()
                            await ensure_fn(db, sweep=sweep)
                        except Exception:
                            logger.warning(
                                "Migration: failed to ensure %s indexes"
                                " after denorm backfill error",
                                label,
                                exc_info=True,
                            )
                        if sweep.moved:
                            break
                else:
                    await _ensure_test_count_indexes(db, sweep=sweep)
                    if not sweep.moved:
                        await _ensure_child_job_indexes(db, sweep=sweep)
    if sweep.moved:
        _sweep_stopped("denorm backfill", db_path)
        logger.info(
            "Migration: stopped after deriving %d results row(s); the last page was"
            " rolled back, not committed",
            done,
        )
        return done
    if pending:
        logger.info(
            "Migration: derived denormalized columns for %d results row(s)", done
        )
    return done


# The rows the writer would have compressed: still inline JSON, denormalized
# columns already derived, big enough for a frame to win. Also the size scope
# of the before/after report, so the sweep never reads the whole column twice.
_RESULT_JSON_COMPRESSION_WHERE = (
    "typeof(result_json) = 'text'"
    " AND COALESCE(denorm_version, 0) >= ?"
    " AND length(CAST(result_json AS BLOB)) >= ?"
)
_RESULT_JSON_COMPRESSION_SELECT = (
    "SELECT rowid AS rid, job_id, result_json FROM results"
    f" WHERE rowid > ? AND {_RESULT_JSON_COMPRESSION_WHERE}"
    " ORDER BY rowid LIMIT ?"
)


async def _eligible_result_bytes(db: aiosqlite.Connection) -> int:
    """Stored size of the rows this sweep would compress."""
    cursor = await db.execute(
        "SELECT COALESCE(SUM(length(CAST(result_json AS BLOB))), 0) FROM results"
        f" WHERE {_RESULT_JSON_COMPRESSION_WHERE}",
        (_RESULTS_DENORM_VERSION, _RESULT_ZSTD_MIN_BYTES),
    )
    return (await cursor.fetchone())[0]


async def _db_storage_report(db: aiosqlite.Connection) -> str:
    """Database size plus free pages — the space a VACUUM could return.

    Both figures come from this connection, never from a ``stat`` of the path: a
    file that took the pass's path mid-pass must not lend its own size to a report
    about the database this pass read and wrote.
    """
    cursor = await db.execute("PRAGMA freelist_count")
    free_pages = (await cursor.fetchone())[0]
    cursor = await db.execute("PRAGMA page_count")
    pages = (await cursor.fetchone())[0]
    cursor = await db.execute("PRAGMA page_size")
    page_size = (await cursor.fetchone())[0]
    return f"{pages * page_size} bytes in {pages} pages, {free_pages * page_size} bytes free"


def _compress_result_rows(
    rows: Sequence[aiosqlite.Row],
) -> list[dict[str, Any]]:
    """Derive one batch's columns and frame the payload they were derived from.

    Returns the ``_RESULTS_DENORM_UPDATE_SQL`` parameters for the batch: ``frame``
    is ``None`` for a row a frame would grow, so that row stays TEXT and is retried
    on the next boot while its columns are still derived.
    """
    return _denorm_row_params(rows, compress=True)


async def backfill_result_json_compression(batch_size: int = 100) -> dict[str, int]:
    """Compress legacy TEXT ``result_json`` rows in resumable batches.

    Keyset pagination, so it always terminates and a killed run resumes where it
    stopped. It stores the frame of the bytes already in the row (no re-dump), so
    decoding returns the payload byte for byte, and it derives the denormalized
    columns from that same payload in the same statement -- a row an older build
    rewrote after the denorm sweep passed it is repaired here instead of being
    framed with stale columns in a row no later sweep would visit. A row a frame
    would grow stays TEXT and is retried on the next boot; a row whose denormalized
    columns are not derived yet is skipped until they are.

    Args:
        batch_size: Rows per batch.

    Returns:
        ``rows`` compressed and the migrated rows' ``bytes_before``/``bytes_after``.
    """
    if batch_size <= 0:
        raise ValueError("batch_size must be > 0")
    stats = {"rows": 0, "bytes_before": 0, "bytes_after": 0}
    # One connection for the whole pass: the sweep outlives whatever changed
    # DB_PATH, and a batch must read, write and report on the file this pass
    # opened rather than on whatever sits at the path when the batch runs.
    db_path = current_db_path()
    async with _open_sweep_db(db_path, "result_json compression") as sweep:
        if sweep is None:
            return stats
        db = sweep.db
        if not await _migration_applied(db, _RESULTS_DENORM_KEY):
            logger.warning(
                "result_json compression skipped: denormalized columns not derived"
            )
            return stats
        stats["bytes_before"] = await _eligible_result_bytes(db)
        on_disk_before = await _db_storage_report(db)
        stats["bytes_after"] = stats["bytes_before"]
        logger.info(
            "result_json compression: starting (%d bytes of legacy results, database %s)",
            stats["bytes_before"],
            on_disk_before,
        )
        rowid = 0
        while True:
            cursor = await db.execute(
                _RESULT_JSON_COMPRESSION_SELECT,
                (rowid, _RESULTS_DENORM_VERSION, _RESULT_ZSTD_MIN_BYTES, batch_size),
            )
            rows = await cursor.fetchall()
            if not rows:
                break
            rowid = rows[-1]["rid"]
            # Derive and encode off the event loop (#402): /health must answer
            # between batches.
            params_page = await asyncio.to_thread(_compress_result_rows, rows)
            if not params_page:
                continue
            await db.execute("BEGIN IMMEDIATE")
            page_rows = 0
            page_bytes = 0
            for params in params_page:
                # Compare-and-swap on the payload, not just on its type: a
                # concurrent patch -- or a write from a pre-compression replica --
                # must win over a frame built from the older text, and the columns
                # this statement writes are the ones derived from that text.
                cursor = await db.execute(_RESULTS_DENORM_UPDATE_SQL, params)
                if cursor.rowcount and params["frame"] is not None:
                    page_rows += 1
                    page_bytes += len(params["frame"]) - len(params["payload"].encode())
            # A stat, not a reconnect (#473): this connection's ``-wal`` is named
            # after the path, so a COMMIT after a swap would address this batch's
            # frames to the replacement, where the next opener replays them into
            # it. Residual window, documented and not closed: the path can still
            # move between this stat and the COMMIT below, so the guarantee is
            # "the pass stops at the first batch whose path moved", never "a swap
            # cannot land inside a batch".
            if not _sweep_path_still_pinned(sweep):
                await db.rollback()  # its rows were addressed to another file
                sweep.moved = True
                break
            await db.commit()
            stats["rows"] += page_rows
            stats["bytes_after"] += page_bytes
            logger.debug(
                "result_json compression: %d row(s) so far, cursor rowid=%d",
                stats["rows"],
                rowid,
            )
        if sweep.moved:
            # Not "done": the batch that saw the swap was rolled back and the path
            # names another database, so there is no file of ours to report.
            _sweep_stopped("result_json compression", db_path)
            logger.info(
                "result_json compression: stopped after %d row(s) compressed,"
                " %d -> %d bytes (the batch that found the path moved was rolled"
                " back, no file report: %s names another database)",
                stats["rows"],
                stats["bytes_before"],
                stats["bytes_after"],
                db_path,
            )
        elif db_path.exists():
            on_disk_after = await _db_storage_report(db)
            logger.info(
                "result_json compression: done, %d row(s) compressed, %d -> %d bytes,"
                " database %s -> %s",
                stats["rows"],
                stats["bytes_before"],
                stats["bytes_after"],
                on_disk_before,
                on_disk_after,
            )
        else:
            # The pass holds its descriptor, so it finished the batches it had --
            # but the file it committed them to is no longer at the path, so there
            # is no file size to report and this is not a completed sweep.
            logger.info(
                "result_json compression: stopped after %d row(s) compressed,"
                " %d -> %d bytes (no file report: %s is gone)",
                stats["rows"],
                stats["bytes_before"],
                stats["bytes_after"],
                db_path,
            )
    return stats


_ROLE_PRIORITY = {"viewer": 0, "reviewer": 1, "operator": 2, "admin": 3}

# Tables that store a ``username`` column which must be lowercased during
# the case-insensitive migration.  ``test_classifications`` uses
# ``created_by`` instead.
#
# Anything that rewrites a username must also rewrite ``sessions.username``:
# sessions are keyed by name, so a rename that skipped this table would strand
# live sessions on a username nobody owns any more. The SSO tables are immune —
# ``user_identities`` and ``sso_device_codes`` key on ``users.id``.
_USERNAME_TABLES = (
    "comments",
    "failure_reviews",
    "sessions",
    "push_subscriptions",
    "mention_reads",
    "chat_messages",
    "support_chat_proposals",
)

# Tables that use a differently-named column for the username.
_USERNAME_COLUMN_OVERRIDES = {
    "test_classifications": "created_by",
    "server_settings": "updated_by",
    "server_settings_history": "changed_by",
}


async def _migrate_lowercase_usernames(db: aiosqlite.Connection) -> None:
    """Lowercase all usernames and merge case-variant duplicates.

    Idempotent — the unique index ``idx_users_username_lower`` acts as the
    migration guard.  If it already exists, this function is a no-op.

    Merge strategy for duplicate case-variants:
    * Keep the row with the earliest ``created_at``.
    * Upgrade the surviving row's role to the highest privilege among
      the duplicates (admin > operator > reviewer > viewer).
    * Re-point all related rows in other tables to the surviving username.
    """
    # Guard: skip if the unique index already exists.
    cursor = await db.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type='index' AND name='idx_users_username_lower'"
    )
    if await cursor.fetchone():
        logger.debug("Migration: idx_users_username_lower already exists, skipping")
        return

    logger.info("Migration: lowercasing usernames and merging case-variant duplicates")

    # 1. Find case-variant duplicate groups.
    cursor = await db.execute(
        "SELECT lower(username) AS lname, COUNT(*) AS cnt "
        "FROM users GROUP BY lower(username) HAVING cnt > 1"
    )
    duplicate_groups = await cursor.fetchall()

    for group in duplicate_groups:
        lname = group["lname"]
        cursor = await db.execute(
            "SELECT id, username, role, api_key_hash, created_at FROM users "
            "WHERE lower(username) = ? ORDER BY created_at ASC",
            (lname,),
        )
        variants = [dict(row) for row in await cursor.fetchall()]
        # Survivor = earliest created_at (first in ORDER BY).
        survivor = variants[0]
        # Highest-privilege role across all variants.
        best_role = max(
            (v["role"] for v in variants),
            key=lambda r: _ROLE_PRIORITY.get(r, 0),
        )
        updates: list[str] = []
        params: list[Any] = []
        if best_role != survivor["role"]:
            updates.append("role = ?")
            params.append(best_role)
        # Preserve API key: if survivor has no key, adopt the first
        # available key from any duplicate so no one is locked out.
        # Clear the donor's hash first to avoid UNIQUE constraint violation.
        if not survivor["api_key_hash"]:
            for v in variants[1:]:
                if v["api_key_hash"]:
                    updates.append("api_key_hash = ?")
                    params.append(v["api_key_hash"])
                    await db.execute(
                        "UPDATE users SET api_key_hash = NULL WHERE id = ?",
                        (v["id"],),
                    )
                    break
        if updates:
            params.append(survivor["id"])
            await db.execute(
                f"UPDATE users SET {', '.join(updates)} WHERE id = ?",
                params,
            )
        # Re-point related tables from each duplicate to the survivor.
        for dup in variants[1:]:
            old_name = dup["username"]
            # mention_reads has UNIQUE(username, comment_id) — delete
            # rows that would collide with the survivor before re-pointing.
            # Skip when old_name == lname: the subquery would match the
            # survivor's own rows and wipe them out.
            if old_name != lname:
                await db.execute(
                    "DELETE FROM mention_reads WHERE username = ? "
                    "AND comment_id IN ("
                    "  SELECT comment_id FROM mention_reads WHERE username = ?"
                    ")",
                    (old_name, lname),
                )
            for table in _USERNAME_TABLES:
                await db.execute(
                    f"UPDATE {table} SET username = ? WHERE username = ?",
                    (lname, old_name),
                )
            for table, col in _USERNAME_COLUMN_OVERRIDES.items():
                await db.execute(
                    f"UPDATE {table} SET {col} = ? WHERE {col} = ?",
                    (lname, old_name),
                )
            # Delete the duplicate user row, and the rows keyed by its id: an
            # identity would otherwise keep its (provider, subject) slot forever.
            await _delete_user_dependants(db, dup["id"])
            await db.execute("DELETE FROM users WHERE id = ?", (dup["id"],))
        # Rename the survivor to lowercase.
        if survivor["username"] != lname:
            await db.execute(
                "UPDATE users SET username = ? WHERE id = ?",
                (lname, survivor["id"]),
            )

    # 2. Lowercase all remaining (non-duplicate) usernames.
    await db.execute("UPDATE users SET username = lower(username)")

    # 3. Lowercase username columns in related tables.
    for table in _USERNAME_TABLES:
        await db.execute(f"UPDATE {table} SET username = lower(username)")
    for table, col in _USERNAME_COLUMN_OVERRIDES.items():
        await db.execute(f"UPDATE {table} SET {col} = lower({col})")

    # 4. Create the case-insensitive unique index.
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_lower "
        "ON users(lower(username))"
    )
    logger.info("Migration: case-insensitive username migration complete")


# CTE: digit-only text build_id candidates for empty failure_history rows.
# Computed once per row (json_valid + extract), then reused by COUNT/UPDATE.
_FH_BUILD_ID_CANDIDATES_CTE = """
candidates AS (
    SELECT
        fh.rowid AS fh_rowid,
        CASE
            WHEN json_type(j.safe_rj, '$.build_id') = 'text'
                 AND json_extract(j.safe_rj, '$.build_id') != ''
                 AND json_extract(j.safe_rj, '$.build_id')
                     NOT GLOB '*[^0-9]*'
            THEN json_extract(j.safe_rj, '$.build_id')
            WHEN json_type(j.safe_rj, '$.request_params.build_id') = 'text'
                 AND json_extract(j.safe_rj, '$.request_params.build_id') != ''
                 AND json_extract(j.safe_rj, '$.request_params.build_id')
                     NOT GLOB '*[^0-9]*'
            THEN json_extract(j.safe_rj, '$.request_params.build_id')
            ELSE NULL
        END AS candidate
    FROM failure_history AS fh
    JOIN (
        SELECT
            job_id,
            CASE
                -- typeof guard: a compressed frame is not JSON, and this runs
                -- before the background compression on every boot.
                WHEN json_valid(result_json) AND typeof(result_json) = 'text'
                THEN result_json
                ELSE NULL
            END AS safe_rj
        FROM results
    ) AS j ON j.job_id = fh.job_id
    WHERE fh.build_id = '' OR fh.build_id IS NULL
)
"""


async def _migrate_failure_history_build_id(db: aiosqlite.Connection) -> None:
    """Backfill failure_history.build_id from stored result JSON.

    Only rows that can actually receive a digit-only text build_id from valid
    ``results.result_json`` are updated. Empty build_ids that will never be
    filled (Jenkins / missing / malformed JSON) are ignored so the migration
    becomes a no-op after eligible rows are backfilled.
    """
    cursor = await db.execute("PRAGMA table_info(failure_history)")
    columns = {row[1] for row in await cursor.fetchall()}
    if "build_id" not in columns:
        return

    cursor = await db.execute(
        f"""
        WITH {_FH_BUILD_ID_CANDIDATES_CTE}
        SELECT COUNT(*) FROM candidates WHERE candidate IS NOT NULL
        """
    )
    missing = (await cursor.fetchone())[0]
    if not missing:
        return

    logger.info(
        "Migration: backfilling failure_history.build_id for %d row(s)", missing
    )
    await db.execute(
        f"""
        WITH {_FH_BUILD_ID_CANDIDATES_CTE}
        UPDATE failure_history AS fh
        SET build_id = (
            SELECT c.candidate
            FROM candidates AS c
            WHERE c.fh_rowid = fh.rowid
        )
        WHERE EXISTS (
            SELECT 1
            FROM candidates AS c
            WHERE c.fh_rowid = fh.rowid
              AND c.candidate IS NOT NULL
        )
        """
    )


# Audit rows written before #379 used CURRENT_TIMESTAMP: UTC, but as a naive
# "YYYY-MM-DD HH:MM:SS" string. Reinterpreting them as UTC (which is what
# CURRENT_TIMESTAMP is) and rewriting them once keeps them comparable with the
# Z-suffixed values new rows carry.
_AUDIT_UTC_REWRITE_KEY = "audit_created_at_utc_v1"


async def _migrate_audit_integrity(db: aiosqlite.Connection) -> None:
    """Give ``audit_events`` its chain columns and one canonical UTC timestamp.

    Columns are added idempotently. ``throttle_rescue`` marks the rows the
    login volume guard rescued past a spent budget; it is hashed from
    ``hash_version`` 2 on, so v1 rows (which never covered it) keep verifying
    against the original field list. Existing rows therefore become version 1
    through the column default. The value rewrite runs once per database
    (claimed via ``_migrations_applied``) and only for rows still in the naive
    form; a row already ending with ``Z`` is left alone, so the statement is
    safe to repeat even without the claim.
    """
    await _migrate_add_column(db, "audit_events", "prev_hash", "TEXT")
    await _migrate_add_column(db, "audit_events", "entry_hash", "TEXT")
    await _migrate_add_column(
        db, "audit_events", "throttle_rescue", "INTEGER NOT NULL DEFAULT 0"
    )
    await _migrate_add_column(
        db, "audit_events", "hash_version", "INTEGER NOT NULL DEFAULT 1"
    )
    if not await _claim_migration(db, _AUDIT_UTC_REWRITE_KEY):
        return
    cursor = await db.execute(
        "UPDATE audit_events"
        " SET created_at = strftime('%Y-%m-%dT%H:%M:%f000Z', created_at)"
        " WHERE created_at IS NOT NULL AND created_at NOT LIKE '%Z'"
        " AND datetime(created_at) IS NOT NULL"
    )
    if cursor.rowcount:
        logger.info(
            "Migration: rewrote %d audit_events.created_at value(s) as UTC ISO-8601",
            cursor.rowcount,
        )


async def _migrate_jenkins_url_to_build_url(db: aiosqlite.Connection) -> None:
    """Rename results.jenkins_url column to build_url (CI-agnostic naming)."""
    cursor = await db.execute("PRAGMA table_info(results)")
    columns = {row[1] for row in await cursor.fetchall()}
    if "jenkins_url" in columns and "build_url" not in columns:
        await db.execute("ALTER TABLE results RENAME COLUMN jenkins_url TO build_url")
        logger.info("Migration: renamed results.jenkins_url to build_url")


def _row_build_url(row: aiosqlite.Row) -> str:
    """Read the build URL from a results table row."""
    keys = row.keys()
    if "build_url" in keys and row["build_url"]:
        return row["build_url"]
    # Backward compat: pre-migration rows may still use the old column name.
    # Safe to remove after all databases have run _migrate_jenkins_url_to_build_url
    # (i.e. after one full release cycle following the rename).
    if "jenkins_url" in keys and row["jenkins_url"]:
        return row["jenkins_url"]
    return ""


def stamp_build_url(result: dict[str, Any], build_url: str) -> None:
    """Set canonical and legacy build URL fields on a result dict."""
    from rootcoz.url_utils import sanitize_http_href

    safe_url = sanitize_http_href(build_url)
    if safe_url:
        result["build_url"] = safe_url
        result["jenkins_url"] = safe_url


def with_build_url_aliases(record: dict[str, Any]) -> dict[str, Any]:
    """Ensure API records expose both build_url and jenkins_url.

    Always overwrites both fields with a sanitized http(s) URL, or clears
    them to ``""`` when no safe candidate exists — never leaves a rejected
    URL in place.
    """
    from rootcoz.url_utils import sanitize_http_href

    url = sanitize_http_href(
        str(record.get("build_url") or record.get("jenkins_url") or "")
    )
    record["build_url"] = url
    record["jenkins_url"] = url
    return record


async def init_db() -> None:
    """Initialize the database schema.

    Creates the results table if it does not exist.
    """
    logger.info(f"Initializing database at {DB_PATH}")
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with _connect_db() as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS results (
                job_id TEXT PRIMARY KEY,
                build_url TEXT,
                status TEXT,
                result_json TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                analysis_started_at TIMESTAMP,
                job_name TEXT NOT NULL DEFAULT '',
                build_number INTEGER NOT NULL DEFAULT 0,
                build_id TEXT NOT NULL DEFAULT '',
                analysis_state TEXT NOT NULL DEFAULT 'analyzed',
                graft_estimated_tokens_saved INTEGER NOT NULL DEFAULT 0,
                failure_count INTEGER NOT NULL DEFAULT 0,
                passed_count INTEGER NOT NULL DEFAULT 0,
                denorm_version INTEGER NOT NULL DEFAULT 0,
                child_jobs_synced INTEGER NOT NULL DEFAULT 0,
                waiver_json TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                test_name TEXT NOT NULL,
                child_job_name TEXT NOT NULL DEFAULT '',
                child_build_number INTEGER NOT NULL DEFAULT 0,
                comment TEXT NOT NULL,
                error_signature TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_comments_job_id ON comments (job_id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_comments_test_name ON comments (test_name)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_comments_error_signature ON comments (error_signature)"
        )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS failure_reviews (
                job_id TEXT NOT NULL,
                test_name TEXT NOT NULL,
                child_job_name TEXT NOT NULL DEFAULT '',
                child_build_number INTEGER NOT NULL DEFAULT 0,
                reviewed BOOLEAN DEFAULT 0,
                username TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                first_reviewed_at TEXT,
                first_reviewed_unknown INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (job_id, test_name, child_job_name, child_build_number)
            )
        """)

        # Migration: the immutable first-review anchor (#566). NULL on every
        # row written before it — the moment is never invented.
        await _migrate_add_column(db, "failure_reviews", "first_reviewed_at", "TEXT")

        # Migration: add child_build_number to existing tables
        # (needed when upgrading from versions without this column)
        logger.info("Running database migrations...")
        for table in ("comments", "failure_reviews"):
            await _migrate_add_column(
                db, table, "child_build_number", "INTEGER NOT NULL DEFAULT 0"
            )

        # Migration: add username to comments and failure_reviews
        for table in ("comments", "failure_reviews"):
            await _migrate_add_column(db, table, "username", "TEXT NOT NULL DEFAULT ''")

        # Migration: add error_signature to comments table
        await _migrate_add_column(
            db, "comments", "error_signature", "TEXT NOT NULL DEFAULT ''"
        )

        # Migration: error_signature_v2 on comments (additive; see the module's
        # signature notes). NULL on every row written before the v2 rules, so no
        # stored hash is rewritten.
        await _add_signature_v2_column(
            db, "comments", "idx_comments_error_signature_v2"
        )

        # Migration: rebuild failure_reviews with correct 4-column PRIMARY KEY
        # ALTER TABLE cannot change PKs in SQLite, so we need a full rebuild
        cursor = await db.execute("PRAGMA table_info(failure_reviews)")
        columns = {row[1] for row in await cursor.fetchall()}
        if "child_build_number" in columns:
            # Check if PK includes child_build_number by inspecting table SQL
            cursor = await db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='failure_reviews'"
            )
            create_sql = (await cursor.fetchone())[0]
            if (
                "child_build_number" not in create_sql.split("PRIMARY KEY")[1]
                if "PRIMARY KEY" in create_sql
                else ""
            ):
                logger.info(
                    "Migration: rebuilding failure_reviews table with 4-column PRIMARY KEY"
                )
                await db.execute(
                    "ALTER TABLE failure_reviews RENAME TO failure_reviews_old"
                )
                await db.execute("""
                    CREATE TABLE failure_reviews (
                        job_id TEXT NOT NULL,
                        test_name TEXT NOT NULL,
                        child_job_name TEXT NOT NULL DEFAULT '',
                        child_build_number INTEGER NOT NULL DEFAULT 0,
                        reviewed BOOLEAN DEFAULT 0,
                        username TEXT NOT NULL DEFAULT '',
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        first_reviewed_at TEXT,
                        PRIMARY KEY (job_id, test_name, child_job_name, child_build_number)
                    )
                """)
                await db.execute("""
                    INSERT INTO failure_reviews (
                        job_id, test_name, child_job_name,
                        child_build_number, reviewed, username,
                        updated_at, first_reviewed_at
                    )
                    SELECT job_id, test_name, child_job_name,
                        child_build_number, reviewed,
                        COALESCE(username, ''), updated_at, first_reviewed_at
                    FROM failure_reviews_old
                """)
                await db.execute("DROP TABLE failure_reviews_old")
                logger.info("Migration: failure_reviews table rebuilt successfully")

        # Migration: a review recorded before the anchor existed whose moment is
        # unknowable. The flag keeps that NULL honest across an unmark/re-mark
        # (#566); a row born unreviewed stays 0 and stamps on its first mark.
        await _migrate_add_column(
            db,
            "failure_reviews",
            "first_reviewed_unknown",
            "INTEGER NOT NULL DEFAULT 0",
        )

        # Ensure test_classifications table exists before running migrations.
        # On a fresh DB the table may not exist yet, so CREATE TABLE must come
        # before any ALTER TABLE migrations.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS test_classifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                test_name TEXT NOT NULL,
                job_name TEXT NOT NULL DEFAULT '',
                parent_job_name TEXT NOT NULL DEFAULT '',
                classification TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                references_info TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL DEFAULT '',
                job_id TEXT NOT NULL DEFAULT '',
                child_build_number INTEGER NOT NULL DEFAULT 0,
                visible INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Migrations: add columns to test_classifications table
        await _migrate_add_column(
            db, "test_classifications", "parent_job_name", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "test_classifications", "references_info", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "test_classifications", "job_id", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "test_classifications", "visible", "INTEGER NOT NULL DEFAULT 1"
        )
        await _migrate_add_column(
            db,
            "test_classifications",
            "child_build_number",
            "INTEGER NOT NULL DEFAULT 0",
        )

        # Migrations: add columns to results table
        await _migrate_add_column(db, "results", "completed_at", "TIMESTAMP")
        await _migrate_add_column(
            db, "results", "graft_estimated_tokens_saved", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(db, "results", "analysis_started_at", "TIMESTAMP")
        await _migrate_add_column(db, "results", "error", "TEXT NOT NULL DEFAULT ''")
        await _migrate_add_column(
            db, "results", "failure_reason", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(db, "results", "job_name", "TEXT NOT NULL DEFAULT ''")
        await _migrate_add_column(
            db, "results", "build_number", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(db, "results", "build_id", "TEXT NOT NULL DEFAULT ''")
        await _migrate_add_column(
            db,
            "results",
            "analysis_state",
            "TEXT NOT NULL DEFAULT 'analyzed'",
        )
        # Columns the SQL filters read now that result_json may be a zstd frame:
        # a compressed payload cannot be json_extract'ed (#409).
        await _migrate_add_column(
            db, "results", "submitted_by", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(db, "results", "summary", "TEXT NOT NULL DEFAULT ''")
        await _migrate_add_column(
            db, "results", "display_name", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "results", "failure_ids", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "results", "failure_count", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(
            db, "results", "passed_count", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(
            db, "results", "denorm_version", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(
            db, "results", "child_jobs_synced", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(db, "results", "waiver_json", "TEXT")

        # Schema only, never a row rewrite: init_db must stay fast enough for the
        # startup probe. The columns are derived by backfill_results_denorm in the
        # background (it also covers a row an old build writes during a
        # mixed-version window). This key only tells the compression sweep that
        # this build knows them.
        await _ensure_migrations_table(db)
        await _mark_migration_applied(db, _RESULTS_DENORM_KEY)

        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_results_status_created "
            "ON results (status, created_at DESC)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_results_job_name ON results (job_name)"
        )
        # Serves the dashboard's bare ORDER BY created_at DESC. Without it the
        # planner sorts every row (materialising result_json) before LIMIT.
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_results_created_at "
            "ON results (created_at DESC)"
        )
        # Defer full-table index creation on non-empty upgraded DBs to
        # backfill_results_denorm() so init_db() never stalls /health.
        if (
            await (await db.execute("SELECT 1 FROM results LIMIT 1")).fetchone()
        ) is None:
            await _ensure_test_count_indexes(db)
            await _ensure_deferred_indexes(db, (_RESULTS_CHILD_JOBS_PENDING_INDEX,))

        # Denormalized mapping from parent job_id -> nested child job names so
        # completed child analyses with zero test_entries and zero failures are
        # still counted in history/stats without scanning result_json blobs.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS result_child_jobs (
                job_id TEXT NOT NULL,
                child_job_name TEXT NOT NULL,
                PRIMARY KEY (job_id, child_job_name)
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_result_child_jobs_name "
            "ON result_child_jobs (child_job_name, job_id)"
        )
        # Submitter enumeration goes through the plain-column index, never per-row JSON.
        # The plain column replaced an expression index of the same name, and
        # CREATE INDEX IF NOT EXISTS would keep the old one silently: drop it once,
        # not every boot, which would rebuild the index (and read every row) forever.
        if await _claim_migration(db, _SUBMITTED_BY_INDEX_KEY):
            await db.execute("DROP INDEX IF EXISTS idx_results_submitted_by")
        await db.execute(_SUBMITTED_BY_INDEX_SQL)

        # failure_history: denormalized table for fast history queries
        await db.execute("""
            CREATE TABLE IF NOT EXISTS failure_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                job_name TEXT NOT NULL,
                build_number INTEGER NOT NULL,
                test_name TEXT NOT NULL,
                error_message TEXT NOT NULL DEFAULT '',
                error_signature TEXT NOT NULL DEFAULT '',
                classification TEXT NOT NULL DEFAULT '',
                pattern TEXT NOT NULL DEFAULT '',
                child_job_name TEXT NOT NULL DEFAULT '',
                child_build_number INTEGER NOT NULL DEFAULT 0,
                analyzed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_fh_test_name ON failure_history (test_name)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_fh_error_signature ON failure_history (error_signature)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_fh_job_name ON failure_history (job_name)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_fh_analyzed_at ON failure_history (analyzed_at)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_fh_job_test ON failure_history (job_name, test_name)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_fh_job_context"
            " ON failure_history"
            " (job_id, test_name, child_job_name, child_build_number)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_fh_classification ON failure_history (classification)"
        )
        # Defer child-job partial index creation on non-empty upgraded DBs to
        # backfill_results_denorm() so init_db() never stalls /health.
        if (
            await (await db.execute("SELECT 1 FROM failure_history LIMIT 1")).fetchone()
        ) is None:
            await _ensure_deferred_indexes(db, (_FH_CHILD_JOB_INDEX,))

        # Migration: error_signature_v2 on failure_history (see comments above).
        await _add_signature_v2_column(
            db, "failure_history", "idx_fh_error_signature_v2"
        )

        # Migration: add pattern column to failure_history (two-axis classification)
        await _migrate_add_column(
            db, "failure_history", "pattern", "TEXT NOT NULL DEFAULT ''"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_fh_pattern ON failure_history (pattern)"
        )

        # Migration: add tracked_in columns to failure_history
        await _migrate_add_column(
            db, "failure_history", "tracked_in_url", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "failure_history", "tracked_in_type", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "failure_history", "tracked_in_by", "TEXT NOT NULL DEFAULT ''"
        )

        # Migration: add build_id for Prow snowflake IDs (build_number is INTEGER)
        await _migrate_add_column(
            db, "failure_history", "build_id", "TEXT NOT NULL DEFAULT ''"
        )

        # tracked_in_links: supports multiple tracked links per failure
        await db.execute("""
            CREATE TABLE IF NOT EXISTS tracked_in_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                test_name TEXT NOT NULL,
                child_job_name TEXT NOT NULL DEFAULT '',
                child_build_number INTEGER NOT NULL DEFAULT 0,
                url TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_til_job ON tracked_in_links (job_id, test_name)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_til_unique "
            "ON tracked_in_links (job_id, test_name, child_job_name, child_build_number, url)"
        )

        # Migration: copy existing tracked_in data from failure_history (runs once)
        cursor = await db.execute("SELECT COUNT(*) FROM tracked_in_links")
        til_count = (await cursor.fetchone())[0]
        if til_count == 0:
            cursor = await db.execute(
                "SELECT job_id, test_name, child_job_name, child_build_number, "
                "tracked_in_url, tracked_in_type, tracked_in_by "
                "FROM failure_history WHERE tracked_in_url != ''"
            )
            migrate_rows = await cursor.fetchall()
            for row in migrate_rows:
                await db.execute(
                    "INSERT OR IGNORE INTO tracked_in_links "
                    "(job_id, test_name, child_job_name, child_build_number, url, type, created_by) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        row["job_id"],
                        row["test_name"],
                        row["child_job_name"],
                        row["child_build_number"],
                        row["tracked_in_url"],
                        row["tracked_in_type"],
                        row["tracked_in_by"],
                    ),
                )

        # Migration: add pattern column to test_classifications (two-axis classification)
        await _migrate_add_column(
            db, "test_classifications", "pattern", "TEXT NOT NULL DEFAULT ''"
        )

        # Migration: add original_classification and original_pattern columns
        # These store the pre-override values so reports can show from→to correctly.
        await _migrate_add_column(
            db,
            "test_classifications",
            "original_classification",
            "TEXT NOT NULL DEFAULT ''",
        )
        await _migrate_add_column(
            db,
            "test_classifications",
            "original_pattern",
            "TEXT NOT NULL DEFAULT ''",
        )
        await _migrate_add_column(
            db, "test_classifications", "error_signature", "TEXT NOT NULL DEFAULT ''"
        )
        await _add_signature_v2_column(
            db, "test_classifications", "idx_tc_error_signature_v2"
        )
        await _migrate_add_column(
            db,
            "test_classifications",
            "is_carried_forward",
            "INTEGER NOT NULL DEFAULT 0",
        )

        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_tc_test_name ON test_classifications (test_name)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_tc_job_id_visible ON test_classifications (job_id, visible)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_tc_classification ON test_classifications (classification)"
        )

        # Users table — tracks all users (regular and admin)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                api_key_hash TEXT UNIQUE,
                role TEXT NOT NULL DEFAULT 'reviewer',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        await db.executescript("""
            CREATE TABLE IF NOT EXISTS issue_attachments (
                id TEXT PRIMARY KEY, submission_id TEXT NOT NULL,
                job_id TEXT NOT NULL DEFAULT '', owner_id INTEGER NOT NULL CHECK(owner_id > 0),
                media_type TEXT NOT NULL, display_name TEXT NOT NULL,
                size_bytes INTEGER NOT NULL CHECK(size_bytes > 0), tracker TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                state TEXT NOT NULL CHECK(state IN ('reserved','stored','cleanup_pending'))
            );
            CREATE INDEX IF NOT EXISTS issue_attachments_job ON issue_attachments(job_id);
            CREATE INDEX IF NOT EXISTS issue_attachments_owner ON issue_attachments(owner_id);
            CREATE INDEX IF NOT EXISTS issue_attachments_submission ON issue_attachments(submission_id);
        """)

        # Migration: add encrypted token columns to users table
        for col in (
            "github_token_enc",
            "gitlab_token_enc",
            "jira_email_enc",
            "jira_token_enc",
            "jira_sa_token_enc",
        ):
            await _migrate_add_column(db, "users", col, "TEXT NOT NULL DEFAULT ''")

        await _migrate_add_column(
            db, "users", "ai_credentials_enc", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "users", "ai_credential_generation", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(
            db, "users", "ai_credential_generations", "TEXT NOT NULL DEFAULT '{}'"
        )

        # Migration: add status column to users table (for admin approval flow)
        await _migrate_add_column(
            db, "users", "status", "TEXT NOT NULL DEFAULT 'active'"
        )

        if await _migrate_add_column(
            db, "users", "can_use_server_providers", "INTEGER NOT NULL DEFAULT 0"
        ):
            # Backfill only when introducing the column; later revocations survive init_db.
            await db.execute("UPDATE users SET can_use_server_providers = 1")

        # Migration: can_view_reports flag (orthogonal to role; admins always have access)
        await _migrate_add_column(
            db, "users", "can_view_reports", "INTEGER NOT NULL DEFAULT 0"
        )

        # Migration: how the account was created. Reference data only (admin chat,
        # reports, SQL filters) — set once at creation and never read by any
        # authentication decision.
        await _migrate_add_column(
            db, "users", "created_via", f"TEXT NOT NULL DEFAULT '{DEFAULT_CREATED_VIA}'"
        )

        # Migration: account lockout and disable state (#379 §I). ``status``
        # keeps its approval meaning; these three are separate security state.
        await _migrate_add_column(
            db, "users", "failed_login_count", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(db, "users", "locked_at", "TEXT")
        await _migrate_add_column(db, "users", "disabled", "INTEGER NOT NULL DEFAULT 0")

        # Migration: role='user' → role='operator' (RBAC three-role migration)
        cursor = await db.execute(
            "UPDATE users SET role = 'operator' WHERE role = 'user'"
        )
        if cursor.rowcount > 0:
            logger.info(
                "[migration] Migrated %d user(s) from role='user' to role='operator'",
                cursor.rowcount,
            )

        # Sessions table — admin session tokens
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                is_ai_session INTEGER NOT NULL DEFAULT 0,
                is_tool_session INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL
            )
        """)

        # Migration: add role column to sessions table
        await _migrate_add_column(
            db, "sessions", "role", "TEXT NOT NULL DEFAULT 'reviewer'"
        )

        # Migration: add is_ai_session column to sessions table
        await _migrate_add_column(
            db, "sessions", "is_ai_session", "INTEGER NOT NULL DEFAULT 0"
        )

        # Migration: add is_tool_session column to sessions table
        migrated_is_tool_session = await _migrate_add_column(
            db, "sessions", "is_tool_session", "INTEGER NOT NULL DEFAULT 0"
        )

        # Migration: backfill session roles from users table so existing
        # operator/admin sessions are not downgraded to reviewer.
        await db.execute("""
            UPDATE sessions SET role = (
                SELECT u.role FROM users u WHERE u.username = sessions.username
            ) WHERE EXISTS (
                SELECT 1 FROM users u WHERE u.username = sessions.username
            )
        """)

        # Migration: which authentication provider issued the session, so logout
        # knows which IdP to end (NULL = username/API-key login).
        await _migrate_add_column(db, "sessions", "auth_provider", "TEXT")

        # Browser-session OIDC tokens for delegated calls (Red Hat SSO). Encrypted
        # at rest and attached to the session row, so deleting the row (logout,
        # revocation, expiry) wipes them with it.
        await _migrate_add_column(db, "sessions", "sso_tokens_enc", "TEXT")

        if migrated_is_tool_session:
            # Pre-upgrade AI/chat tool sessions were minted with _AI_SESSION_TTL_HOURS
            # (8h) and never carried SSO provider/token fields; revoke legacy AI,
            # short-lived non-SSO tool, expired, and malformed sessions once on upgrade
            # while preserving human SSO and long-lived browser/CLI sessions (human
            # non-SSO sessions on deployments with SESSION_TTL_HOURS <= 8 are
            # conservatively revoked too, since they share the 8h TTL window).
            cursor = await db.execute(
                """
                DELETE FROM sessions
                WHERE is_ai_session = 1
                   OR (
                       auth_provider IS NULL
                       AND sso_tokens_enc IS NULL
                       AND (
                           created_at IS NULL
                           OR julianday(created_at) IS NULL
                           OR julianday(expires_at) IS NULL
                           OR expires_at <= datetime('now')
                           OR (julianday(expires_at) - julianday(created_at)) * 24.0 <= ?
                       )
                   )
                """,
                (_LEGACY_AI_TOOL_SESSION_MAX_TTL_HOURS,),
            )
            if cursor.rowcount > 0:
                logger.info(
                    "[migration] Revoked %d legacy AI/tool session(s) on "
                    "is_tool_session upgrade (preserving human SSO and "
                    "long-lived sessions)",
                    cursor.rowcount,
                )

        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_username ON sessions (username)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON sessions (expires_at)"
        )

        # Linked external identities (SSO). One row per (provider, subject):
        # `subject` is the IdP's stable id, so a rename at the IdP keeps the link.
        # The REFERENCES clause below documents intent only — SQLite runs with
        # foreign_keys off, so rows are deleted explicitly by
        # `_delete_user_dependants`.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS user_identities (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                provider TEXT NOT NULL,
                subject TEXT NOT NULL,
                email TEXT,
                raw_claims_json TEXT,
                created_at TEXT NOT NULL,
                UNIQUE(provider, subject),
                UNIQUE(user_id, provider)
            )
        """)
        # Device codes for CLI SSO. Only the device code is stored (hashed): it
        # is the bearer credential the CLI polls with. Approval records *which
        # account* was approved, never a session token — redemption mints a fresh
        # session, so no usable credential sits in this table.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sso_device_codes (
                device_code_hash TEXT PRIMARY KEY,
                user_code TEXT UNIQUE NOT NULL,
                provider TEXT,
                approved_provider TEXT,
                user_id INTEGER,
                client_name TEXT,
                expires_at TEXT NOT NULL,
                interval_seconds INTEGER NOT NULL,
                last_polled_at TEXT,
                client_ip TEXT,
                redeemed_at TEXT,
                created_at TEXT NOT NULL
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_sso_device_codes_expires_at"
            " ON sso_device_codes (expires_at)"
        )
        # Databases created before the poll throttle existed have no
        # last_polled_at; without it the server cannot tell an honest poll from
        # a flood, so the interval would be advisory only.
        await _migrate_add_column(db, "sso_device_codes", "last_polled_at", "TEXT")
        # The start route is anonymous, so the ceiling is per caller as well as
        # global — otherwise one client can reserve every slot.
        await _migrate_add_column(db, "sso_device_codes", "client_ip", "TEXT")
        # Claim-before-handover: redemption marks the row so exactly one poller
        # wins, while the row survives until the session has been minted.
        await _migrate_add_column(db, "sso_device_codes", "redeemed_at", "TEXT")
        # Two meanings, two columns: ``provider`` is what the flow was opened for
        # (the compatibility check at approval), ``approved_provider`` is who
        # actually approved it — NULL for a key session. Stamping the second onto
        # the first made a key approval claim an IdP it never used.
        await _migrate_add_column(db, "sso_device_codes", "approved_provider", "TEXT")
        # Approval records which *account* approved, and the bootstrap admin is a
        # legitimate approver with no users row (``auth.base`` reserves the name),
        # so the id cannot be the only record. The backfill keeps codes approved
        # before this column existed redeemable.
        await _migrate_add_column(db, "sso_device_codes", "approved_username", "TEXT")
        await db.execute(
            "UPDATE sso_device_codes SET approved_username = ("
            " SELECT u.username FROM users u WHERE u.id = sso_device_codes.user_id"
            ") WHERE user_id IS NOT NULL AND approved_username IS NULL"
        )

        # One-time tickets for the first-login choice screen: after the IdP has
        # authenticated someone with no link, the browser holds this instead of a
        # session. It carries the verified identity (provider/subject/email) and a
        # suggested name, so the person can either claim an existing account with
        # their own credential or create one. Stored hashed; consumed once,
        # immediately before the account is created or linked (validation runs
        # first, so a typo does not cost the ticket). A failure *after* that point
        # does not restore it — the person starts a new login.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sso_link_tickets (
                ticket_hash TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                subject TEXT NOT NULL,
                email TEXT,
                suggested_username TEXT NOT NULL,
                next_path TEXT NOT NULL DEFAULT '/',
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                binding_hash TEXT
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_sso_link_tickets_expires_at"
            " ON sso_link_tickets (expires_at)"
        )
        # A ticket alone must not be redeemable: whoever sees the fragment would
        # be the person it was minted for. The binding is minted separately in
        # the browser that started the login, so the two halves only work
        # together. Rows from before this column keep NULL and are refused.
        await _migrate_add_column(db, "sso_link_tickets", "binding_hash", "TEXT")
        # Opaque encrypted browser-session tokens carried across the first-login
        # choice screen; ``claims_json`` stays token-free.
        await _migrate_add_column(db, "sso_link_tickets", "sso_tokens_enc", "TEXT")

        # Job metadata table for filtering and organization
        await db.execute("""
            CREATE TABLE IF NOT EXISTS job_metadata (
                job_name TEXT PRIMARY KEY,
                team TEXT,
                tier TEXT,
                version TEXT,
                labels TEXT NOT NULL DEFAULT '[]'
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_jm_team ON job_metadata (team)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_jm_tier ON job_metadata (tier)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_jm_version ON job_metadata (version)"
        )

        await db.execute("""
            CREATE TABLE IF NOT EXISTS job_metadata_labels (
                job_name TEXT NOT NULL,
                label TEXT NOT NULL,
                PRIMARY KEY (job_name, label)
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_jml_label ON job_metadata_labels (label)"
        )

        # Per-analysis metadata table (#801): stores team/tier/version/labels
        # per job_id so runs sharing a stable job_name never overwrite or
        # accumulate metadata across releases. NULL columns fall back to
        # job_metadata / job_metadata_labels; non-NULL values (including
        # labels='[]') take precedence over fallback.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS result_metadata (
                job_id TEXT PRIMARY KEY,
                team TEXT,
                tier TEXT,
                version TEXT,
                labels TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_rm_team ON result_metadata (team)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_rm_tier ON result_metadata (tier)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_rm_version ON result_metadata (version)"
        )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS result_metadata_labels (
                job_id TEXT NOT NULL,
                label TEXT NOT NULL,
                PRIMARY KEY (job_id, label)
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_rml_label ON result_metadata_labels (label)"
        )

        # Backfill job_metadata_labels from existing job_metadata.labels JSON.
        # Uses atomic claim so only one concurrent init_db() runs the scan.
        _jml_key = "backfill_job_metadata_labels_v1"
        if await _claim_migration(db, _jml_key):
            await db.execute("""
                INSERT OR IGNORE INTO job_metadata_labels (job_name, label)
                SELECT jm.job_name, jt.value
                FROM job_metadata jm,
                     json_each(
                         CASE WHEN json_valid(jm.labels) THEN jm.labels ELSE '[]' END
                     ) jt
                WHERE jm.labels != '[]'
            """)
            logger.info(
                "Migration: backfilled job_metadata_labels from job_metadata.labels"
            )

        # AI token usage tracking table
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ai_token_usage (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                ai_provider TEXT NOT NULL DEFAULT '',
                ai_model TEXT NOT NULL DEFAULT '',
                call_type TEXT NOT NULL DEFAULT '',
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL,
                duration_ms INTEGER,
                prompt_chars INTEGER NOT NULL DEFAULT 0,
                response_chars INTEGER NOT NULL DEFAULT 0,
                credential_source TEXT NOT NULL DEFAULT 'unknown',
                username TEXT NOT NULL DEFAULT '',
                user_id INTEGER,
                error_signature TEXT NOT NULL DEFAULT '',
                child_job_name TEXT NOT NULL DEFAULT '',
                child_build_number INTEGER NOT NULL DEFAULT 0,
                session_id TEXT NOT NULL DEFAULT ''
            )
        """)
        await _migrate_add_column(
            db, "ai_token_usage", "credential_source", "TEXT NOT NULL DEFAULT 'unknown'"
        )
        await _migrate_add_column(
            db, "ai_token_usage", "username", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(db, "ai_token_usage", "user_id", "INTEGER")
        # Same anchor/v2 pair as the tables that drive matching; analytics-only
        # here, but the resolution helper must work on every signature column.
        await _migrate_add_column(db, "ai_token_usage", "error_signature_v2", "TEXT")
        await _migrate_add_column(
            db, "ai_token_usage", "error_signature", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "ai_token_usage", "child_job_name", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "ai_token_usage", "child_build_number", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(
            db, "ai_token_usage", "failure_id", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "ai_token_usage", "usage_attempt", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db, "ai_token_usage", "session_id", "TEXT NOT NULL DEFAULT ''"
        )
        # Transcript context lookups (#328/#329) filter and order by session_id
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_token_usage_session "
            "ON ai_token_usage (session_id, created_at)"
        )
        # NULL (not 0/1) so legacy rows stay "outcome unknown" instead of failed
        await _migrate_add_column(db, "ai_token_usage", "success", "INTEGER")
        # pi-sidecar sets cost_partial when a multi-turn prompt reported a real
        # cost for one turn and nothing for another (turn on a model with no
        # catalog price). The stored sum is then a lower bound, not the spend.
        await _migrate_add_column(
            db, "ai_token_usage", "cost_partial", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(
            db, "ai_token_usage", "thinking_level", "TEXT NOT NULL DEFAULT ''"
        )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ai_session_sources (
                session_id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                provider TEXT NOT NULL,
                credential_source TEXT NOT NULL,
                credential_generation INTEGER
            )
        """)
        await _migrate_add_column(
            db, "ai_session_sources", "credential_generation", "INTEGER"
        )
        # The server-key generation a server session was created under (#569).
        # NULL = untracked (every pre-change row and every ambient session), so
        # no backfill exists and a legacy row resumes exactly as before.
        await _migrate_add_column(
            db, "ai_session_sources", "server_credential_generation", "INTEGER"
        )
        await _migrate_add_column(
            db, "ai_session_sources", "thinking_level", "TEXT NOT NULL DEFAULT ''"
        )
        await _migrate_add_column(
            db,
            "ai_session_sources",
            "backup_models_locked",
            "INTEGER NOT NULL DEFAULT 0",
        )
        await _migrate_add_column(db, "ai_session_sources", "claim_token", "TEXT")
        await _migrate_add_column(
            db, "ai_session_sources", "claim_expires_at", "INTEGER"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_token_usage_job_id ON ai_token_usage (job_id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_token_usage_created_at ON ai_token_usage (created_at)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_token_usage_provider ON ai_token_usage (ai_provider)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_token_usage_model ON ai_token_usage (ai_model)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_token_usage_call_type ON ai_token_usage (call_type)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_token_usage_user_source "
            "ON ai_token_usage (username, credential_source, created_at) "
            "WHERE username != ''"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_token_usage_user_id_source "
            "ON ai_token_usage (user_id, credential_source, created_at) "
            "WHERE user_id IS NOT NULL"
        )

        # Push notification subscriptions
        await db.execute("""
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                endpoint TEXT NOT NULL UNIQUE,
                p256dh_key TEXT NOT NULL,
                auth_key TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_push_subscriptions_username ON push_subscriptions (username)"
        )

        # Mention read tracking
        await db.execute("""
            CREATE TABLE IF NOT EXISTS mention_reads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                comment_id INTEGER NOT NULL,
                read_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(username, comment_id)
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_mention_reads_username ON mention_reads (username)"
        )

        await db.execute("""
            CREATE TABLE IF NOT EXISTS server_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_by TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS server_settings_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                previous_value TEXT,
                action TEXT NOT NULL,
                changed_by TEXT NOT NULL,
                changed_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # Admin-declared free provider+model pairs. "Free" is an admin
        # decision (never the catalog's cost fields); a pair is always
        # provider+model — a provider alone is never free.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS free_ai_models (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                created_by TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(provider, model)
            )
        """)

        # Admin-managed server provider credentials (#347): one encrypted
        # API key per exact Pi provider ID (same at-rest pattern as the user
        # AI credential map). verified_at records the last successful
        # verification (add or rotate) — a stored key is always a tested key.
        # generation (#350) is the credential version: every add/rotate
        # assigns the next value from server_ai_credential_seq, and a
        # key-scoped capture's row writes are bound to the generation its
        # discovery ran against. key_capture_status records the last capture
        # outcome for the admin listing.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS server_ai_providers (
                provider TEXT PRIMARY KEY,
                api_key_enc TEXT NOT NULL,
                verified_at TEXT NOT NULL DEFAULT (datetime('now')),
                created_by TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_by TEXT,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                generation INTEGER NOT NULL DEFAULT 0,
                key_capture_status TEXT
            )
        """)

        # Durable monotonic credential-version sequence (#350 r3): a global
        # counter, so a re-added provider never receives a generation a
        # removed credential (and its in-flight capture) once held. Seeded
        # from the table max on first use inside the credential write.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS server_ai_credential_seq (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                value INTEGER NOT NULL
            )
        """)

        # Admin-selected models exposed on server credentials per provider
        # (#347). A row means "included"; free flags live in free_ai_models
        # (same pairs the standalone free-models management uses). A provider
        # with no rows exposes its full catalog (legacy behavior).
        await db.execute("""
            CREATE TABLE IF NOT EXISTS server_provider_models (
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                PRIMARY KEY (provider, model)
            )
        """)

        # Key-scoped model listing captured at add/rotate time (#350): the
        # models the stored key can actually access, per the sidecar's
        # key-scoped discovery. A row set exists only when the last
        # add/rotate produced a supported listing; absence means the
        # provider falls back to the static catalog + admin selection.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS server_provider_key_models (
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                name TEXT,
                capabilities TEXT,
                reasoning INTEGER,
                PRIMARY KEY (provider, model)
            )
        """)
        await _migrate_add_column(
            db, "server_provider_key_models", "reasoning", "INTEGER"
        )
        # Credential versioning and capture status (#350 r2) for pre-existing
        # installs — fresh databases get both columns in CREATE TABLE above.
        await _migrate_add_column(
            db, "server_ai_providers", "generation", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(
            db, "server_ai_providers", "key_capture_status", "TEXT"
        )

        await db.execute("""
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                ai_provider TEXT NOT NULL DEFAULT '',
                ai_model TEXT NOT NULL DEFAULT '',
                session_id TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_messages_job_id ON chat_messages (job_id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_messages_job_user "
            "ON chat_messages (job_id, username)"
        )

        # Migration: add session_id to chat_messages
        await _migrate_add_column(
            db, "chat_messages", "session_id", "TEXT NOT NULL DEFAULT ''"
        )
        # Transcript context lookups (#328/#329) group by session_id
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_messages_session "
            "ON chat_messages (session_id, created_at)"
        )

        # Migration: add status to chat_messages (pending/completed/failed)
        await _migrate_add_column(
            db, "chat_messages", "status", "TEXT NOT NULL DEFAULT 'completed'"
        )
        await _migrate_add_column(
            db, "chat_messages", "session_revoked", "INTEGER NOT NULL DEFAULT 0"
        )
        await _migrate_add_column(
            db, "chat_messages", "thinking_level", "TEXT NOT NULL DEFAULT 'off'"
        )
        await _migrate_add_column(
            db,
            "chat_messages",
            "requested_thinking_level",
            "TEXT NOT NULL DEFAULT ''",
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_messages_job_user_status "
            "ON chat_messages (job_id, username, status)"
        )
        # Covers credential-rotation revocation discovery: the provider-spelling
        # scan and the per-provider session fetch run inside a write
        # transaction, so they must not read unrelated history from the table.
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_messages_user_provider_session "
            "ON chat_messages (username, ai_provider, session_id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_session_sources_user "
            "ON ai_session_sources (username, credential_source, provider, session_id)"
        )
        if migrated_is_tool_session:
            # Pre-upgrade pi-sidecar sessions cache a Bearer tool header minted before
            # is_tool_session existed. Tombstone every tracked/untracked session and
            # mark chat_messages.session_revoked = 1 (job, admin, and support chat) to
            # prevent resuming the old sidecar session and drive sidecar cleanup, while
            # preserving session_id so admin transcript attribution
            # (get_chat_context_for_sessions) continues working.
            await db.execute(
                "INSERT OR IGNORE INTO ai_session_sources "
                "(session_id, username, provider, credential_source) "
                "SELECT DISTINCT session_id, username, ai_provider, 'revoked' "
                "FROM chat_messages WHERE session_id != ''"
            )
            await db.execute(
                "UPDATE ai_session_sources SET credential_source = 'revoked' "
                "WHERE credential_source NOT IN ('revoked', 'deleting', 'deleted')"
            )
            await db.execute(
                "UPDATE chat_messages SET session_revoked = 1 WHERE session_id != ''"
            )

        # Admin-only Support Chat setting-change proposals (#752)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS support_chat_proposals (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                session_version TEXT NOT NULL,
                assistant_message_id INTEGER,
                setting_key TEXT NOT NULL,
                action TEXT NOT NULL,
                current_value TEXT,
                current_value_hash TEXT NOT NULL DEFAULT '',
                current_source TEXT NOT NULL,
                proposed_value TEXT,
                restart_required INTEGER NOT NULL DEFAULT 0,
                value_trap TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL,
                applying_at TIMESTAMP,
                resolved_at TIMESTAMP
            )
        """)
        existing_proposal_cols = {
            row[1]
            for row in await (
                await db.execute("PRAGMA table_info(support_chat_proposals)")
            ).fetchall()
        }
        if "current_value_hash" not in existing_proposal_cols:
            await db.execute(
                "ALTER TABLE support_chat_proposals "
                "ADD COLUMN current_value_hash TEXT NOT NULL DEFAULT ''"
            )
        if "applying_at" not in existing_proposal_cols:
            await db.execute(
                "ALTER TABLE support_chat_proposals ADD COLUMN applying_at TIMESTAMP"
            )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_support_chat_proposals_user_msg_created "
            "ON support_chat_proposals (username, assistant_message_id, created_at)"
        )
        # Startup crash recovery: no in-process Apply can survive a restart,
        # so any orphaned 'applying' row from a prior process is reverted here.
        await db.execute(
            "UPDATE support_chat_proposals "
            "SET status = 'pending', applying_at = NULL, resolved_at = NULL "
            "WHERE status = 'applying'"
        )

        await db.execute("""
            CREATE TABLE IF NOT EXISTS test_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                child_job_name TEXT NOT NULL DEFAULT '',
                child_build_number INTEGER NOT NULL DEFAULT 0,
                test_name TEXT NOT NULL,
                duration REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                FOREIGN KEY (job_id) REFERENCES results (job_id)
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_test_entries_job_status "
            "ON test_entries (job_id, child_job_name, child_build_number, status)"
        )
        # The test-name typeahead (#546) scans only failing entries: the partial
        # index keeps the write cost off the 1.3M passed/skipped rows and takes
        # the query from ~194 ms to ~5.9 ms on the measured dataset.
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_test_entries_failed_name "
            "ON test_entries (test_name) WHERE status = 'failed'"
        )
        # Defer large-table test_entries history index creation on non-empty
        # upgraded DBs to backfill_results_denorm() so init_db() never stalls
        # /health. Keeps idx_test_entries_failed_name intact for #546.
        if (
            await (await db.execute("SELECT 1 FROM test_entries LIMIT 1")).fetchone()
        ) is None:
            await _ensure_deferred_indexes(
                db,
                (_TEST_ENTRIES_CHILD_JOB_INDEX, _TEST_ENTRIES_NAME_JOB_STATUS_INDEX),
            )

        # Named filter presets (#179): saved filter combinations per page.
        # scope='user' rows are personal (unique per username+page+name);
        # scope='server' rows are shared (unique per page+name, creator kept
        # in username for audit). Partial unique indexes express both rules.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS filter_presets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                scope TEXT NOT NULL DEFAULT 'user' CHECK(scope IN ('user', 'server')),
                page TEXT NOT NULL CHECK(page IN ('dashboard', 'reports')),
                name TEXT NOT NULL CHECK(length(name) <= 100),
                filters TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_filter_presets_user_unique "
            "ON filter_presets (username, page, name) WHERE scope = 'user'"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_filter_presets_server_unique "
            "ON filter_presets (page, name) WHERE scope = 'server'"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_filter_presets_scope_page "
            "ON filter_presets (scope, page)"
        )

        # Audit trail (#379): one row per audited action, written by
        # main.record_audit. ``details`` is a JSON object that never carries
        # a secret (redacted before the write), so the table is safe to browse.
        # ``created_at`` is UTC ISO-8601 with a trailing ``Z`` (see
        # ``audit_timestamp``) so string comparison filters stay chronological.
        # ``prev_hash``/``entry_hash`` chain the rows for tamper evidence and
        # stay NULL on rows written before the chain existed.
        # ``throttle_rescue`` flags a row the login volume guard rescued past a
        # spent budget; it is hashed under ``hash_version`` 2 (see
        # ``_AUDIT_HASH_FIELDS_V2``). ``hash_version`` says which field list
        # covers a row, so a v1 row keeps verifying as written.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS audit_events (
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
                request_ip TEXT,
                throttle_rescue INTEGER NOT NULL DEFAULT 0,
                prev_hash TEXT,
                entry_hash TEXT,
                hash_version INTEGER NOT NULL DEFAULT 1
            )
        """)
        await _migrate_audit_integrity(db)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_events_created_at "
            "ON audit_events (created_at DESC)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_events_action "
            "ON audit_events (action)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_events_actor ON audit_events (actor)"
        )
        # Retention checkpoint: names how far the chain was legitimately cut,
        # so a prefix deleted by hand cannot pass verify as mere truncation.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS audit_chain_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                pruned_through_id INTEGER NOT NULL,
                pruned_last_hash TEXT NOT NULL
            )
        """)

        # Scheduled DB backup persistent state & bounded recent run history (#817).
        await db.execute("""
            CREATE TABLE IF NOT EXISTS db_backup_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                installation_id TEXT,
                next_run_at TEXT,
                schedule_signature TEXT,
                last_run_at TEXT,
                last_scheduled_run_at TEXT,
                last_success_at TEXT,
                last_status TEXT,
                last_trigger TEXT,
                last_destination TEXT,
                last_filename TEXT,
                last_size_bytes INTEGER,
                last_sha256 TEXT,
                last_duration_seconds REAL,
                last_error TEXT,
                last_error_reason TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                total_failures INTEGER NOT NULL DEFAULT 0,
                stored_count INTEGER,
                stored_bytes INTEGER,
                alert_firing INTEGER NOT NULL DEFAULT 0
            )
        """)
        existing_backup_cols = {
            row[1]
            for row in await (
                await db.execute("PRAGMA table_info(db_backup_state)")
            ).fetchall()
        }
        for col_name, col_type in (
            ("installation_id", "TEXT"),
            ("next_run_at", "TEXT"),
            ("schedule_signature", "TEXT"),
        ):
            if col_name not in existing_backup_cols:
                await db.execute(
                    f"ALTER TABLE db_backup_state ADD COLUMN {col_name} {col_type}"
                )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS db_backup_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger TEXT NOT NULL,
                destination TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                duration_seconds REAL NOT NULL,
                filename TEXT,
                size_bytes INTEGER,
                pruned_count INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                error_reason TEXT
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_db_backup_runs_started_at "
            "ON db_backup_runs (started_at DESC, id DESC)"
        )

        # Admin-configured custom HTTP actions (#821)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS custom_actions (
                id TEXT PRIMARY KEY,
                config_json TEXT NOT NULL,
                secret_enc TEXT NOT NULL DEFAULT '',
                created_by TEXT NOT NULL DEFAULT '',
                updated_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)

        # Attached links returned by custom HTTP action executions (#821)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS custom_action_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                action_id TEXT NOT NULL,
                action_label TEXT NOT NULL DEFAULT '',
                scope TEXT NOT NULL,
                test_name TEXT NOT NULL DEFAULT '',
                child_job_name TEXT NOT NULL DEFAULT '',
                child_build_number INTEGER NOT NULL DEFAULT 0,
                label TEXT NOT NULL,
                url TEXT NOT NULL,
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_cal_job ON custom_action_links (job_id)"
        )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_cal_unique "
            "ON custom_action_links "
            "(job_id, scope, test_name, child_job_name, child_build_number, action_id, url)"
        )

        # Migration: case-insensitive username uniqueness.
        # Lowercase all existing usernames, merge case-variant duplicates
        # (keep earliest created_at, upgrade to highest-privilege role),
        # and add a unique index on lower(username).
        await _migrate_lowercase_usernames(db)

        await _migrate_jenkins_url_to_build_url(db)
        await _migrate_failure_history_build_id(db)

        await db.commit()

    await _migrate_jira_oauth_secret_rename()
    await _migrate_jira_url_per_method_split()
    await _migrate_remove_legacy_agent_settings()

    # Run signature recomputation migration BEFORE backfill so that:
    # 1. Migration deletes old rows with pre-normalization signatures.
    # 2. Backfill repopulates with new normalized signatures.
    await _migrate_recompute_normalized_signatures()

    # Backfill failure_history from existing results (runs once when table is empty).
    # This runs synchronously in the lifespan hook, which means the server does not
    # accept requests until it finishes.  This is acceptable because:
    #  1. The backfill only runs once — when failure_history is empty but results exist.
    #  2. Subsequent startups skip it instantly (the table is no longer empty).
    #  3. The expected data volume (hundreds to low-thousands of results) completes
    #     in under a second on typical hardware.
    await backfill_failure_history()
    await _migrate_restore_ai_classifications()
    await _migrate_backfill_pattern_axis()
    await _migrate_backfill_tc_signatures_and_provenance()


async def _migrate_jira_oauth_secret_rename() -> None:
    """One-time migration: copy the old Jira oauth setting to its new name.

    The ``oauth`` Jira method was reworked to the Atlassian "OAuth 2.0
    credential for service accounts" client-credentials flow, renaming
    ``jira_oauth_access_token`` to ``jira_oauth_client_secret``. When the
    new key has no ``server_settings`` row but the old one does, the
    stored value (still encrypted — the ciphertext is copied verbatim) is
    copied to the new key. The old row is deliberately kept: the new key
    wins once set, and deleting the old row would lose the value if the
    new row were ever reset. Tracked via ``_migrations_applied`` so it
    runs exactly once.
    """
    migration_key = "jira_oauth_client_secret_rename_v1"
    async with _connect_db() as db:
        if await _migration_applied(db, migration_key):
            return
        cursor = await db.execute(
            "SELECT 1 FROM server_settings WHERE key = 'jira_oauth_client_secret'"
        )
        if await cursor.fetchone() is None:
            cursor = await db.execute(
                "SELECT value, updated_by FROM server_settings "
                "WHERE key = 'jira_oauth_access_token'"
            )
            row = await cursor.fetchone()
            if row is not None:
                await db.execute(
                    "INSERT OR IGNORE INTO server_settings "
                    "(key, value, updated_by, updated_at) "
                    "VALUES ('jira_oauth_client_secret', ?, ?, datetime('now'))",
                    (row["value"], row["updated_by"]),
                )
                logger.info(
                    "Migration: copied jira_oauth_access_token server setting "
                    "to jira_oauth_client_secret"
                )
        await _mark_migration_applied(db, migration_key)
        await db.commit()


async def _migrate_jira_url_per_method_split() -> None:
    """One-time migration: split the shared Jira URL/SSL settings per method.

    ``jira_url`` and ``jira_ssl_verify`` were shared across all Jira auth
    methods; each method is now self-contained — basic reads
    ``jira_cloud_url``/``jira_cloud_ssl_verify``, pat reads
    ``jira_server_url``/``jira_server_ssl_verify``, oauth reads
    ``jira_oauth_ssl_verify`` (its API locator is the cloud ID, not a URL).
    When a new key has no ``server_settings`` row but the old one does, the
    stored value is copied to the new key (INSERT OR IGNORE — a new key
    always wins once set). Old rows are deliberately kept. Tracked via
    ``_migrations_applied`` so it runs exactly once.
    """
    migration_key = "jira_url_per_method_split_v1"

    async def _copy(
        db: aiosqlite.Connection, old_key: str, new_keys: tuple[str, ...]
    ) -> None:
        cursor = await db.execute(
            "SELECT value, updated_by FROM server_settings WHERE key = ?",
            (old_key,),
        )
        row = await cursor.fetchone()
        if row is None:
            return
        for new_key in new_keys:
            await db.execute(
                "INSERT OR IGNORE INTO server_settings "
                "(key, value, updated_by, updated_at) "
                "VALUES (?, ?, ?, datetime('now'))",
                (new_key, row["value"], row["updated_by"]),
            )
        logger.info(
            "Migration: copied %s server setting to %s",
            old_key,
            ", ".join(new_keys),
        )

    async with _connect_db() as db:
        if await _migration_applied(db, migration_key):
            return
        await _copy(db, "jira_url", ("jira_cloud_url", "jira_server_url"))
        await _copy(
            db,
            "jira_ssl_verify",
            (
                "jira_oauth_ssl_verify",
                "jira_cloud_ssl_verify",
                "jira_server_ssl_verify",
            ),
        )
        await _mark_migration_applied(db, migration_key)
        await db.commit()


_LEGACY_REMOVED_SERVER_SETTINGS: tuple[str, ...] = (
    "acpx_agents",
    "cli_agents",
    "cursor_api_key",
)


async def _migrate_remove_legacy_agent_settings() -> None:
    """One-time migration: drop obsolete acpx/cli/cursor server_settings rows (#622).

    Tracked via ``_migrations_applied`` so upgraded databases remove orphan rows
    that are no longer recognized by ``Settings`` or editable via the settings API.
    """
    migration_key = "remove_legacy_agent_settings_v1"
    placeholders = ", ".join("?" for _ in _LEGACY_REMOVED_SERVER_SETTINGS)
    async with _connect_db() as db:
        if await _migration_applied(db, migration_key):
            return
        cursor = await db.execute(
            f"DELETE FROM server_settings WHERE key IN ({placeholders})",
            _LEGACY_REMOVED_SERVER_SETTINGS,
        )
        deleted = cursor.rowcount
        if deleted > 0:
            logger.info(
                "Migration: removed %d obsolete server_settings row(s) (%s)",
                deleted,
                ", ".join(_LEGACY_REMOVED_SERVER_SETTINGS),
            )
        await _mark_migration_applied(db, migration_key)
        await db.commit()


# Candidate history rows the restore-AI migration has to check: rows whose
# classification mirrors a user override.  The predicate over-matches by design
# -- a job whose stored AI value legitimately equals its override still matches
# after it was restored -- so the migration confirms with
# _history_disagrees_with_payload before it rewrites anything.
_NEEDS_AI_RESTORE_SQL = (
    "FROM failure_history fh "
    "JOIN test_classifications tc "
    "  ON tc.job_id = fh.job_id AND tc.test_name = fh.test_name "
    "  AND (tc.child_build_number = 0 OR fh.child_build_number = tc.child_build_number) "
    "WHERE fh.classification = tc.classification AND tc.created_by != ''"
)


async def _migrate_restore_ai_classifications() -> None:
    """One-time migration: restore original AI classifications in failure_history.

    Historical mirroring code overwrote failure_history.classification with
    user overrides.  This migration detects affected rows (where
    fh.classification matches a user override in test_classifications but
    differs from the original AI value in result_json) and re-populates
    from result_json to restore the original AI values.

    That predicate only narrows the candidates: it compares a history row with
    the *override*, so a job whose stored AI value equals the override keeps
    matching after it was restored.  The rewrite is therefore conditional on
    the stored rows actually differing from the rows the payload produces
    (:func:`_history_disagrees_with_payload`), compared over every column
    ``populate_failure_history`` sets except ``job_id`` (the filter) and
    ``analyzed_at`` (a format-ambiguous timestamp whose realignment belongs to a
    versioned backfill of its own).  A job whose rows already match is skipped
    with no write, so an unfinished repair converges instead of rewriting
    finished work on every boot.  The residual is the deferred job itself: a
    result_json this build cannot decode keeps the migration unapplied on
    purpose, so a build with the codec finishes it, and each boot costs that job
    one read and no write.

    The compare and the rewrite use separate connections deliberately: this runs
    from ``init_db`` inside the lifespan hook, which does not accept requests
    until it returns, so nothing can write those rows in between.  Tracked via
    ``_migrations_applied``.
    """
    migration_key = "restore_ai_classifications_v1"
    async with _connect_db() as db:
        if await _migration_applied(db, migration_key):
            return  # Already applied

        cursor = await db.execute(f"SELECT DISTINCT fh.job_id {_NEEDS_AI_RESTORE_SQL}")
        pending_job_ids = [row[0] for row in await cursor.fetchall()]

        if not pending_job_ids:
            await _mark_migration_applied(db, migration_key)
            await db.commit()
            return

    logger.info(
        "Migration: restoring original AI classifications in failure_history "
        "for %d job(s)...",
        len(pending_job_ids),
    )

    restored = 0
    deferred: list[str] = []
    for job_id in pending_job_ids:
        async with _connect_db() as db:
            cursor = await db.execute(
                "SELECT result_json, created_at FROM results "
                "WHERE job_id = ? AND status = 'completed' "
                "AND result_json IS NOT NULL",
                (job_id,),
            )
            row = await cursor.fetchone()
        if row is None:
            # No completed result left to restore from -- nothing to retry.
            continue
        try:
            result_data = parse_result_json(row["result_json"], job_id=job_id)
        except UnreadableResultJson as exc:
            # This job's classifications stay wrong. Count it for health and
            # leave the migration unapplied so a build that can read it retries
            # (a damaged row never becomes readable and keeps it deferred).
            _note_unreadable_result(job_id, exc)
            deferred.append(job_id)
            continue
        if not result_data:
            continue

        if not await _history_disagrees_with_payload(job_id, result_data):
            logger.debug(
                f"Migration: job_id={job_id} already carries the payload's "
                "failure_history rows; not rewritten"
            )
            continue

        await populate_failure_history(
            job_id, result_data, analyzed_at=row["created_at"]
        )
        restored += 1

    if deferred:
        logger.warning(
            f"Migration: {len(deferred)} job(s) skipped ({', '.join(deferred)}) -- "
            "result_json uses an encoding this build cannot decode. Migration "
            "left unapplied so it retries on a build with the codec. Restored "
            f"{restored} readable job(s); their history is not rewritten again."
        )
        return

    async with _connect_db() as db:
        await _mark_migration_applied(db, migration_key)
        await db.commit()
    logger.info("Migration: restored AI classifications for %d jobs", restored)


# Set of classification values that are actually pattern labels.
# Used by the migration to move them from `classification` to `pattern`.
_PATTERN_AS_CLASSIFICATION: frozenset[str] = frozenset(
    {
        "REGRESSION",
        "FLAKY",
        "KNOWN_BUG",
        "INTERMITTENT",
    }
)


async def _migrate_backfill_pattern_axis() -> None:
    """One-time migration: backfill the ``pattern`` column.

    Existing data falls into two categories:

    1. **failure_history** rows where ``classification`` is actually a pattern
       label (REGRESSION, FLAKY, KNOWN_BUG, INTERMITTENT) — these were written
       by the old history-analysis system.  Move the value to ``pattern`` and
       restore ``classification`` from ``result_json``.

    2. **failure_history** rows where ``classification`` is a root cause label
       (CODE ISSUE, PRODUCT BUG, INFRASTRUCTURE) — set ``pattern`` to ``NEW``.

    3. **test_classifications** rows with pattern-like values — copy to
       ``pattern`` column.

    Tracked via ``_migrations_applied`` to ensure it runs only once.
    """
    migration_key = "backfill_pattern_axis_v1"
    async with _connect_db() as db:
        if await _migration_applied(db, migration_key):
            return  # Already applied

    logger.info("Migration: backfilling pattern axis in failure_history...")

    # Step 1: Move pattern-like classifications to the pattern column.
    # Then restore the original root cause from result_json.
    pattern_placeholders = ", ".join(f"'{p}'" for p in _PATTERN_AS_CLASSIFICATION)

    async with _connect_db() as db:
        await db.execute(
            f"UPDATE failure_history SET pattern = classification "
            f"WHERE classification IN ({pattern_placeholders}) AND pattern = ''"
        )
        await db.commit()

    # Step 2: Restore original root cause classification from result_json
    # for rows where classification was a pattern label.
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT DISTINCT fh.job_id FROM failure_history fh "
            f"WHERE fh.classification IN ({pattern_placeholders})"
        )
        affected_job_ids = [row[0] for row in await cursor.fetchall()]

    deferred: list[str] = []
    for job_id in affected_job_ids:
        async with _connect_db() as db:
            cursor = await db.execute(
                "SELECT result_json FROM results WHERE job_id = ?", (job_id,)
            )
            row = await cursor.fetchone()
        if not row or not row[0]:
            continue
        try:
            result_data = parse_result_json(row[0], job_id=job_id)
        except UnreadableResultJson as exc:
            # Cannot restore this row's root cause here, so its classification
            # keeps a pattern label. Do not record the migration as done --
            # every step below is idempotent and only touches affected jobs, so
            # a build that can read it re-runs it and finishes the job.
            _note_unreadable_result(job_id, exc)
            deferred.append(job_id)
            continue
        if not result_data:
            continue

        # Build a lookup: test_name -> original AI classification
        cls_map: dict[str, str] = {}
        for f in result_data.get("failures", []):
            analysis = f.get("analysis", {})
            if isinstance(analysis, dict):
                cls_map[f.get("test_name", "")] = analysis.get("classification", "")
        for child in result_data.get("child_job_analyses", []):
            for f in child.get("failures", []):
                analysis = f.get("analysis", {})
                if isinstance(analysis, dict):
                    cls_map[f.get("test_name", "")] = analysis.get("classification", "")

        async with _connect_db() as db:
            for test_name, orig_cls in cls_map.items():
                if orig_cls:
                    await db.execute(
                        f"UPDATE failure_history SET classification = ? "
                        f"WHERE job_id = ? AND test_name = ? "
                        f"AND classification IN ({pattern_placeholders})",
                        (orig_cls, job_id, test_name),
                    )
            await db.commit()

    async with _connect_db() as db:
        # Step 3: Set pattern = _PATTERN_UNSET_MARKER for root-cause
        # classifications that don't have a pattern yet
        await db.execute(
            "UPDATE failure_history SET pattern = ? "
            "WHERE pattern = '' AND classification != ''",
            (_PATTERN_UNSET_MARKER,),
        )

        # Step 4: Copy pattern-like values in test_classifications to pattern column
        await db.execute(
            f"UPDATE test_classifications SET pattern = classification "
            f"WHERE classification IN ({pattern_placeholders}) AND pattern = ''"
        )

        if deferred:
            logger.warning(
                f"Migration: pattern axis backfill skipped {len(deferred)} job(s) "
                f"({', '.join(deferred)}) whose result_json uses an encoding this "
                "build cannot decode. Migration left unapplied so it retries on a "
                "build with the codec."
            )
        else:
            await _mark_migration_applied(db, migration_key)
        await db.commit()
    if not deferred:
        logger.info("Migration: pattern axis backfill complete")


_TC_SIG_PROVENANCE_BACKFILL_KEY = "backfill_tc_signatures_and_provenance_v1"


async def _migrate_backfill_tc_signatures_and_provenance() -> None:
    """One-time migration: backfill provenance and signatures on ``test_classifications``.

    1. Mark legacy carried-forward rows with ``is_carried_forward = 1`` using the
       exact reason prefix ``carry_forward_user_overrides()`` always wrote.
    2. Backfill ``error_signature`` and ``error_signature_v2`` from the latest
       matching ``failure_history`` row where both columns are empty.

    Runs atomically inside a single transaction under ``_claim_migration`` so a
    partial failure rolls back the claim and retries on the next startup.
    """
    fh_match = """
        fh.job_id = test_classifications.job_id
        AND fh.test_name = test_classifications.test_name
        AND fh.child_job_name = test_classifications.job_name
        AND (
            (test_classifications.job_name != '' AND test_classifications.child_build_number = 0)
            OR fh.child_build_number = test_classifications.child_build_number
        )
        AND (fh.error_signature != '' OR fh.error_signature_v2 IS NOT NULL)
    """
    async with _connect_db() as db:
        if not await _claim_migration(db, _TC_SIG_PROVENANCE_BACKFILL_KEY):
            return

        prov_cursor = await db.execute(
            """
            UPDATE test_classifications
            SET is_carried_forward = 1
            WHERE is_carried_forward = 0
              AND classification != ''
              AND (
                  reason = 'Carried forward from user override'
                  OR reason LIKE 'Carried forward from user override by %'
              )
            """
        )

        sig_cursor = await db.execute(
            f"""
            UPDATE test_classifications
            SET (error_signature, error_signature_v2) = (
                SELECT COALESCE(fh.error_signature, ''), fh.error_signature_v2
                FROM failure_history fh
                WHERE {fh_match}
                ORDER BY fh.analyzed_at DESC, fh.id DESC
                LIMIT 1
            )
            WHERE error_signature = ''
              AND error_signature_v2 IS NULL
              AND EXISTS (
                  SELECT 1 FROM failure_history fh WHERE {fh_match}
              )
            """
        )

        await db.commit()
        if prov_cursor.rowcount or sig_cursor.rowcount:
            logger.info(
                "Migration: backfilled test_classifications provenance (%d rows) "
                "and signatures (%d rows)",
                prov_cursor.rowcount,
                sig_cursor.rowcount,
            )


async def _migrate_recompute_normalized_signatures() -> None:
    """One-time migration: clear failure_history so backfill recomputes signatures.

    The get_failure_signature() function now normalizes text (strips
    timestamps, UUIDs, pod names, build numbers) before hashing.
    Old failure_history rows have pre-normalization signatures that
    won't match new ones, breaking auto-review matching.

    This migration deletes all existing failure_history rows. The
    backfill_failure_history() function (called after migrations)
    re-populates them from stored result JSON, which triggers
    get_failure_signature() with the new normalization logic.
    """
    migration_key = "recompute_normalized_signatures_v1"
    async with _connect_db() as db:
        if await _migration_applied(db, migration_key):
            return

        logger.info(
            "Migration: clearing failure_history for signature recomputation. "
            "Rows will be repopulated by backfill with normalized signatures."
        )

        await db.execute("DELETE FROM failure_history")
        await _mark_migration_applied(db, migration_key)
        await db.commit()


def _validate_child_identifier_pairing(
    child_job_name: str, child_build_number: int
) -> None:
    """Validate child_job_name / child_build_number pairing.

    This validator only rejects *structurally invalid* combinations.
    Callers are responsible for giving semantic meaning to the valid ones.

    Valid combinations (structural):
    - Both empty  (``""``, ``0``) -- top-level (no child context).
    - Name set, build ``0``       -- accepted; callers decide the semantics
      (e.g. ``add_comment`` and ``set_reviewed`` store it literally).
    - Both set    (name, N>0)     -- specific child build.

    Invalid:
    - Name empty, build > 0       -- a build number without a job name is meaningless.
    - Any negative build number.
    """
    if child_build_number < 0:
        raise ValueError("child_build_number must not be negative")
    if not child_job_name and child_build_number > 0:
        raise ValueError("child_job_name is required when child_build_number is set")


def _child_scope_sql(
    child_job_name: str,
    child_build_number: int,
    name_column: str = "child_job_name",
    build_column: str = "child_build_number",
) -> tuple[str, list[Any]]:
    """Return a SQL WHERE-clause suffix and params for child-job scoping.

    Three modes:
    - ``child_job_name`` + ``child_build_number > 0`` → specific child build.
    - ``child_job_name`` + ``child_build_number == 0`` → wildcard (name only).
    - No ``child_job_name`` → top-level rows (empty name, build 0).

    Use *name_column* / *build_column* to target different tables
    (e.g. ``job_name`` in ``test_classifications`` vs
    ``child_job_name`` in ``failure_history``).
    """
    if child_job_name and child_build_number > 0:
        return f" AND {name_column} = ? AND {build_column} = ?", [
            child_job_name,
            child_build_number,
        ]
    if child_job_name:
        # Wildcard: match by name only, any build number
        return f" AND {name_column} = ?", [child_job_name]
    return f" AND {name_column} = '' AND {build_column} = 0", []


async def add_comment(
    job_id: str,
    test_name: str,
    comment: str,
    child_job_name: str = "",
    child_build_number: int = 0,
    error_signature: str = "",
    username: str = "",
    error_signature_v2: str = "",
) -> int:
    """Add a comment to a test failure.

    Dual-writes the signature pair: the anchor in ``error_signature`` and the
    current-rules hash in ``error_signature_v2`` (see the module's signature
    notes). Callers that only have the anchor leave the v2 column NULL, which
    is also what every pre-existing row looks like.
    """
    logger.debug(
        f"add_comment: job_id={job_id}, test_name={test_name}, comment_len={len(comment)}"
    )
    _validate_child_identifier_pairing(child_job_name, child_build_number)
    async with _connect_db() as db:
        cursor = await db.execute(
            "INSERT INTO comments"
            " (job_id, test_name, child_job_name, child_build_number,"
            " comment, error_signature, error_signature_v2, username)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job_id,
                test_name,
                child_job_name,
                child_build_number,
                comment,
                error_signature,
                error_signature_v2 or None,
                username,
            ),
        )
        await db.commit()
        return cursor.lastrowid


async def delete_comment(comment_id: int, username: str, job_id: str = "") -> bool:
    """Delete a comment by ID, optionally scoped to username and job_id.

    When username is empty, the delete is not scoped by owner — the caller
    is responsible for ensuring this is only used for admin-authorized requests.
    When username is non-empty, only comments matching that username are deleted.

    Returns True if deleted, False if not found.
    """
    logger.debug(f"delete_comment: comment_id={comment_id}, job_id={job_id}")
    async with _connect_db() as db:
        # Build query with optional scoping filters
        query = "DELETE FROM comments WHERE id = ?"
        params: list[Any] = [comment_id]
        if username:
            query += " AND username = ?"
            params.append(username)
        if job_id:
            query += " AND job_id = ?"
            params.append(job_id)
        cursor = await db.execute(query, params)
        if cursor.rowcount > 0:
            await db.execute(
                "DELETE FROM mention_reads WHERE comment_id = ?", (comment_id,)
            )
        await db.commit()
        deleted = cursor.rowcount > 0
        logger.debug(f"delete_comment: comment_id={comment_id}, deleted={deleted}")
        return deleted


async def get_comments_for_job(job_id: str) -> list[dict[str, Any]]:
    """Get all comments for a specific job."""
    logger.debug(f"get_comments_for_job: job_id={job_id}")
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT id, job_id, test_name, child_job_name,"
            " child_build_number, comment, error_signature, error_signature_v2,"
            " username, created_at"
            " FROM comments WHERE job_id = ? ORDER BY created_at ASC",
            (job_id,),
        )
        rows = await cursor.fetchall()
        result = [dict(row) for row in rows]
        logger.debug(f"get_comments_for_job: job_id={job_id}, count={len(result)}")
        return result


def review_key(
    test_name: str, child_job_name: str = "", child_build_number: int = 0
) -> str:
    """Build the review-map key for a failure's scope.

    Top-level failures key by bare test name; child-scoped failures key by
    ``child_job_name#child_build_number::test_name``. Shared by
    :func:`get_reviews_for_job` (writer) and ``resolve_failure_review`` in
    ``main`` (reader) so both sides always agree on the format.
    """
    if child_job_name:
        return f"{child_job_name}#{child_build_number}::{test_name}"
    return test_name


async def set_reviewed(
    job_id: str,
    test_name: str,
    reviewed: bool,
    child_job_name: str = "",
    child_build_number: int = 0,
    username: str = "",
) -> str | None:
    """Set or update the reviewed state for a test failure.

    Returns the row's ``first_reviewed_at``: the immutable moment the failure
    was first marked reviewed (#566). ``NULL`` only for a row written before
    that column existed, so a re-mark never fabricates a moment.
    """
    logger.debug(
        f"set_reviewed: job_id={job_id}, test_name={test_name}, reviewed={reviewed}"
    )
    _validate_child_identifier_pairing(child_job_name, child_build_number)
    mark_ts = audit_timestamp() if reviewed else None
    async with _connect_db() as db:
        cursor = await db.execute(
            "INSERT INTO failure_reviews"
            " (job_id, test_name, child_job_name,"
            " child_build_number, reviewed, username, updated_at, first_reviewed_at)"
            " VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?)"
            " ON CONFLICT(job_id, test_name, child_job_name, child_build_number)"
            " DO UPDATE SET"
            " reviewed = excluded.reviewed,"
            " username = excluded.username,"
            " updated_at = CURRENT_TIMESTAMP,"
            # Kept once set; a pre-existing row whose moment is unknowable (a
            # legacy review, flagged when it was unmarked) stays NULL instead of
            # being stamped now. Only a row never marked before stamps.
            " first_reviewed_at = CASE"
            " WHEN failure_reviews.first_reviewed_at IS NOT NULL"
            " THEN failure_reviews.first_reviewed_at"
            " WHEN failure_reviews.reviewed OR failure_reviews.first_reviewed_unknown"
            " THEN NULL"
            " ELSE excluded.first_reviewed_at END,"
            " first_reviewed_unknown = CASE"
            " WHEN failure_reviews.first_reviewed_at IS NULL"
            " AND failure_reviews.reviewed"
            " THEN 1 ELSE failure_reviews.first_reviewed_unknown END"
            " RETURNING first_reviewed_at",
            (
                job_id,
                test_name,
                child_job_name,
                child_build_number,
                reviewed,
                username,
                mark_ts,
            ),
        )
        row = await cursor.fetchone()
        await db.commit()
    return row["first_reviewed_at"] if row else None


async def get_reviews_for_job(job_id: str) -> dict[str, dict[str, Any]]:
    """Get all review states for a specific job."""
    logger.debug(f"get_reviews_for_job: job_id={job_id}")
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT test_name, child_job_name, child_build_number, reviewed, username,"
            " updated_at, first_reviewed_at"
            " FROM failure_reviews WHERE job_id = ?",
            (job_id,),
        )
        rows = await cursor.fetchall()
        result = {}
        for row in rows:
            key = review_key(
                row["test_name"], row["child_job_name"], row["child_build_number"]
            )
            result[key] = {
                "reviewed": bool(row["reviewed"]),
                "username": row["username"],
                "updated_at": row["updated_at"],
                "reviewed_at": row["first_reviewed_at"],
            }
        logger.debug(f"get_reviews_for_job: job_id={job_id}, count={len(result)}")
        return result


async def get_review_status(job_id: str) -> dict[str, Any]:
    """Get review summary for a job (used by dashboard)."""
    logger.debug(f"get_review_status: job_id={job_id}")
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT result_json FROM results WHERE job_id = ?", (job_id,)
        )
        row = await cursor.fetchone()
        total_failures = 0
        if row and row[0]:
            result_data = parse_result_json_lenient(row[0], job_id=job_id)
            if result_data is not None:
                total_failures = count_all_failures(result_data)

        cursor = await db.execute(
            "SELECT COUNT(*) FROM failure_reviews WHERE job_id = ? AND reviewed = 1",
            (job_id,),
        )
        reviewed_count = (await cursor.fetchone())[0]

        cursor = await db.execute(
            "SELECT COUNT(*) FROM comments WHERE job_id = ?", (job_id,)
        )
        comment_count = (await cursor.fetchone())[0]

        logger.debug(
            f"get_review_status: job_id={job_id}, "
            f"total_failures={total_failures}, "
            f"reviewed_count={reviewed_count}, "
            f"comment_count={comment_count}"
        )
        return {
            "total_failures": total_failures,
            "reviewed_count": reviewed_count,
            "comment_count": comment_count,
        }


async def get_historical_comments(
    test_names: list[str] | None = None,
    error_signatures: list[str] | None = None,
    exclude_job_id: str | None = None,
) -> list[dict[str, Any]]:
    """Get historical comments for similar failures across jobs.

    Matches by test name OR by any of the signature hashes (both columns, see
    :func:`signatures_match`), so a comment written before the v2 rules existed
    is still found by a failure analysed today.
    No arbitrary limit -- returns all matching comments.
    """
    logger.debug(
        f"get_historical_comments: "
        f"test_names_count={len(test_names) if test_names else 0}, "
        f"signatures_count="
        f"{len(error_signatures) if error_signatures else 0}, "
        f"exclude_job_id={exclude_job_id}"
    )
    conditions: list[str] = []
    params: list[str] = []

    if test_names:
        placeholders = ",".join("?" for _ in test_names)
        conditions.append(f"test_name IN ({placeholders})")
        params.extend(test_names)

    if error_signatures:
        fragment, match_params = signature_match(error_signatures)
        if fragment:
            conditions.append(fragment)
            params.extend(match_params)

    if not conditions:
        return []

    where = " OR ".join(conditions)
    if exclude_job_id:
        where = f"({where}) AND job_id != ?"
        params.append(exclude_job_id)

    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT id, job_id, test_name, child_job_name,"
            " child_build_number, comment, error_signature, error_signature_v2,"
            " username, created_at "
            f"FROM comments WHERE {where} ORDER BY created_at DESC",
            params,
        )
        rows = await cursor.fetchall()
        result = [dict(row) for row in rows]
        logger.debug(f"get_historical_comments: count={len(result)}")
        return result


def _collect_failure_ids(result: dict[str, Any]) -> list[str]:
    """Every failure and child-analysis UUID in a result, in payload order."""
    ids: list[str] = []

    def walk_failures(failures: Any) -> None:
        for failure in failures if isinstance(failures, list) else []:
            if not isinstance(failure, dict):
                continue
            failure_id = failure.get("id")
            if isinstance(failure_id, str) and failure_id:
                ids.append(failure_id)

    def walk_children(children: Any) -> None:
        for child in children if isinstance(children, list) else []:
            if not isinstance(child, dict):
                continue
            child_id = child.get("id")
            if isinstance(child_id, str) and child_id:
                ids.append(child_id)
            walk_failures(child.get("failures"))
            walk_children(child.get("failed_children"))

    walk_failures(result.get("failures"))
    walk_children(result.get("child_job_analyses"))
    return ids


# One entry per value ``_extract_denormalized_fields`` returns, same order.
_DENORM_COLUMNS = (
    "job_name",
    "build_number",
    "build_id",
    "submitted_by",
    "summary",
    "display_name",
    "failure_ids",
    "failure_count",
    "passed_count",
)


def _denorm_presence(result: dict[str, Any] | None) -> dict[str, bool]:
    """Whether the payload speaks about each denormalized column.

    Key presence, not the value: an empty value under a present key is a clear
    the writer applied, a missing key is "this payload does not know". Both the
    writer and the sweep decide on this one answer.
    """
    payload = result or {}
    request_params = payload.get("request_params")
    return {
        "job_name": "job_name" in payload,
        "build_number": "build_number" in payload,
        "build_id": "build_id" in payload,
        "submitted_by": isinstance(request_params, dict)
        and "submitted_by" in request_params,
        "summary": "summary" in payload,
        "display_name": "display_name" in payload,
        "failure_ids": "failures" in payload or "child_job_analyses" in payload,
        # Exact SQL filter predicates with no Python post-filter: every dict
        # payload defines the job's current counts (partial error dicts drop
        # the Dashboard Test Results column to 0), while result=None keeps them.
        "failure_count": result is not None,
        "passed_count": result is not None,
    }


def _extract_denormalized_fields(
    result: dict[str, Any] | None,
) -> tuple[str, int, str, str, str, str, str, int, int]:
    """Extract the denormalized columns from a result dict.

    ``submitted_by`` is the one ``request_params`` scalar lifted out: the
    dashboard picker and filter cannot read a compressed payload in SQL.

    Returns:
        Tuple of (job_name, build_number, build_id, submitted_by, summary,
        display_name, failure_ids, failure_count, passed_count).
    """
    if result is None:
        return ("", 0, "", "", "", "", "", 0, 0)
    job_name = str(result.get("job_name") or "")
    build_number = _coerce_sqlite_nonneg_int(result.get("build_number"))
    build_id = str(result.get("build_id") or "")
    request_params = result.get("request_params")
    submitted_by = ""
    if isinstance(request_params, dict):
        submitted_by = str(request_params.get("submitted_by") or "").strip()
    return (
        job_name,
        build_number,
        build_id,
        submitted_by,
        str(result.get("summary") or ""),
        str(result.get("display_name") or ""),
        " ".join(dict.fromkeys(_collect_failure_ids(result))),
        count_all_failures(result),
        _coerce_sqlite_nonneg_int(result.get("passed_count")),
    )


def _coerce_analysis_state(value: Any) -> str:
    """Return a valid analysis_state, defaulting unknown/empty to analyzed."""
    state = str(value or ANALYSIS_STATE_ANALYZED)
    return state if state in VALID_ANALYSIS_STATES else ANALYSIS_STATE_ANALYZED


def _append_denormalized_set_parts(
    result: dict[str, Any],
    set_parts: list[str],
    params: list[Any],
) -> None:
    """Append denormalized column SET fragments for keys present in *result*.

    Only includes a denormalized column when *result* carries what it is
    derived from — partial payloads must not clobber existing column values.
    """
    present = _denorm_presence(result)
    for column, value in zip(_DENORM_COLUMNS, _extract_denormalized_fields(result)):
        if present[column]:
            set_parts.append(f"{column} = ?")
            params.append(value)
    if "analysis_state" in result:
        set_parts.append("analysis_state = ?")
        params.append(_coerce_analysis_state(result.get("analysis_state")))


def _build_status_update_clause(status: str) -> tuple[list[str], list[Any]]:
    """Build the SET clause parts and params for the status half of a write.

    Returns the set-clause fragments and the corresponding parameter list.
    The caller must append the trailing ``job_id`` parameter, and may guard the
    statement with the status its transition was decided from -- see
    :func:`_write_status`.

    Args:
        status: New status value.

    Returns:
        Tuple of (set_parts, params).
    """
    set_parts = ["status = ?"]
    params: list[Any] = [status]

    if status == "running":
        set_parts.append(
            "analysis_started_at = COALESCE(analysis_started_at, CURRENT_TIMESTAMP)"
        )
    if status in ENDED_STATUSES:
        # Every ended status carries an end time. A failed or aborted attempt on an
        # ingest-then-analyze job ended too: the claim cleared ``completed_at``, so
        # without this stamp the row has no end time at all and its report falls
        # back to the creation time (#464).
        set_parts.append("completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP)")

    return set_parts, params


def _build_payload_update_clause(
    result_json: bytes | str | None,
    result: dict[str, Any] | None,
) -> tuple[list[str], list[Any]]:
    """Build the SET clause parts and params for the payload half of a write.

    Args:
        result_json: Serialized result JSON. When not None, ``result_json``
            is included in the update.
        result: Optional result dict used to denormalize the derived columns.
            When provided, denormalized columns are updated only for keys
            present in *result* — omitted identity keys leave existing column
            values unchanged (key-presence semantics).

    Returns:
        Tuple of (set_parts, params), empty when there is no payload to write.
    """
    set_parts: list[str] = []
    params: list[Any] = []

    if result_json is not None:
        set_parts.append("result_json = ?")
        params.append(result_json)

    if result is not None:
        _append_denormalized_set_parts(result, set_parts, params)
        # This payload IS the stored one, so every column is now derived from it.
        set_parts.append("denorm_version = ?")
        params.append(_RESULTS_DENORM_VERSION)

    return set_parts, params


async def _token_usage_snapshot(
    db: aiosqlite.Connection, job_id: str
) -> dict[str, Any] | None:
    """Build one source-aware summary from per-call rows in this transaction."""
    from rootcoz.token_tracking import summarize_token_usage

    rows = await (
        await db.execute(
            "SELECT * FROM ai_token_usage WHERE job_id = ? ORDER BY created_at, rowid",
            (job_id,),
        )
    ).fetchall()
    return (
        summarize_token_usage([dict(row) for row in rows]).model_dump(mode="json")
        if rows
        else None
    )


async def _sync_result_token_usage(
    db: aiosqlite.Connection, job_id: str, result: dict[str, Any]
) -> None:
    """Keep analysis writes from replacing newer per-call usage."""
    if summary := await _token_usage_snapshot(db, job_id):
        result["token_usage"] = summary
    await _attach_failure_usage(db, job_id, result)


async def _attach_failure_usage(
    db: aiosqlite.Connection, job_id: str, result: dict[str, Any]
) -> None:
    from rootcoz.token_tracking import attach_failure_usage

    rows = await (
        await db.execute(
            "SELECT * FROM ai_token_usage WHERE job_id = ? "
            "AND ((call_type = 'primary' AND error_signature != '') "
            "OR (call_type = 'reanalysis' AND usage_attempt != '')) "
            "ORDER BY created_at, rowid",
            (job_id,),
        )
    ).fetchall()
    attach_failure_usage(result, [dict(row) for row in rows])


async def _row_exists(db: aiosqlite.Connection, job_id: str) -> bool:
    """Return whether a ``results`` row exists for *job_id*."""
    cursor = await db.execute("SELECT 1 FROM results WHERE job_id = ?", (job_id,))
    return await cursor.fetchone() is not None


def _parse_stored_result(job_id: str, expect: _WriteState) -> dict[str, Any] | None:
    """Return the payload *expect* reports, or None when the row holds none.

    Read while holding the job's write lock, so it is the payload the write lands
    on; the state is what :func:`_begin_guarded_write` proves again inside the
    transaction for the other processes (see :func:`_write_result`).

    A damaged frame reads as "no previous payload", so a damaged row can never
    block its own job's updates: the write that follows repairs it. The one
    warning names the job, so the damage is still reportable after the payload is
    gone.

    Raises:
        UnsupportedResultEncoding: the row holds an intact payload written by a
            build with a result_json codec this one lacks. That is not damage to
            repair but data to leave alone -- see :func:`_refuse_write`.
    """
    raw = expect[0]
    if not raw:
        return None
    try:
        return parse_result_json(raw, job_id=job_id)
    except DamagedResultEncoding as exc:
        logger.warning(
            f"job_id={job_id}: previous result_json is damaged "
            f"({type(exc).__name__}) and is replaced by this write"
        )
        return None


def _refuse_write(
    job_id: str,
    exc: UnsupportedResultEncoding,
    *,
    log_level: int = logging.ERROR,
) -> NoReturn:
    """Report a write whose stored payload this build cannot decode, and refuse it.

    An ``UnsupportedResultEncoding`` row is an intact report from a build with a
    newer result_json codec: writing over it would destroy data that build can
    still recover, so the writer leaves the row exactly as it found it. The
    refusal is raised rather than returned, because a caller that returned
    normally would report a status or result it never persisted.

    *log_level* defaults to ERROR: a refused write failed the operation that
    asked for it. A caller whose operation still succeeds without the payload
    (an abort: the status transition is the whole action) passes WARNING, so the
    log line matches the outcome instead of contradicting it.

    Raises:
        UnsupportedResultEncoding: always -- the write did not happen.
    """
    logger.log(
        log_level,
        f"job_id={job_id}: stored result_json uses an encoding this build cannot "
        f"decode ({type(exc).__name__}), so the write was refused and nothing was "
        "written over it -- a build with the result_json codec still has the "
        "payload.",
    )
    raise exc


def _payload_for_attempt(
    result: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """A private copy of the caller's payload for one write attempt.

    An attempt merges stored fields into the dict it encodes, and
    :func:`_write_result` re-runs it after a ``"stale"`` outcome: without a copy,
    a key merged on one attempt would survive into the next even when the newer
    stored payload no longer has it. The caller's dict is only ever refreshed from
    a payload that landed (see :func:`_adopt_written_payload`).
    """
    return None if result is None else copy.deepcopy(result)


def _adopt_written_payload(
    result: dict[str, Any] | None, written: dict[str, Any] | None
) -> None:
    """Leave the caller holding what the landed write stored.

    The attempts work on copies (see :func:`_payload_for_attempt`), so the caller's
    dict is refreshed from the payload that landed -- it still carries the merged
    progress fields and the token usage the write attached to it, as it did when
    the attempt encoded the caller's dict in place.
    """
    if result is not None and written is not None:
        result.clear()
        result.update(written)


_UNSET: Any = object()


async def save_result(
    job_id: str,
    build_url: str = "",
    status: str = "",
    result: dict[str, Any] | None = None,
    *,
    jenkins_url: str | None = None,
    waiver: Any = _UNSET,
) -> None:
    """Save or update an analysis result.

    Args:
        job_id: Unique identifier for the analysis job.
        build_url: URL of the analyzed CI build.
        status: Current status of the analysis.
        result: Optional result data to store.
        jenkins_url: Deprecated alias for ``build_url``.
        waiver: Optional WaiverDB gating metadata dict. When omitted
            (``_UNSET``), preserves any existing ``waiver_json`` on update;
            when explicitly ``None``, clears ``waiver_json`` to ``NULL``;
            when a dict, stores JSON.

    The read, the merge, the encode and the write all hold the job's write lock
    (see :func:`_job_write_lock`), and the write only lands on the row it was
    encoded from (see :func:`_write_result`), so neither a patch here nor a write
    from another process can be replaced by a payload encoded from an older one.
    Nothing is written when the row already holds a payload this build cannot
    decode (a rollback): see :func:`_refuse_write`.

    Raises:
        UnsupportedResultEncoding: the save was refused for that reason, so
            nothing was written and the caller must not treat it as saved.
    """
    if jenkins_url is not None:
        build_url = jenkins_url
    logger.debug(f"Saving result for job_id: {job_id} (status: {status})")

    written: dict[str, Any] | None = None

    async def attempt() -> _WriteOutcome:
        nonlocal written
        result_json: bytes | str | None = None
        omitted: dict[str, Any] | None = None
        payload = _payload_for_attempt(result)
        async with _connect_db() as db:
            expect = await _read_write_state(db, job_id)
            if payload is not None:
                try:
                    previous = _parse_stored_result(job_id, expect)
                    if previous:
                        _preserve_reanalysis_forward_links(previous, payload)
                    await _sync_result_token_usage(db, job_id, payload)
                except UnsupportedResultEncoding as exc:
                    # No transaction is open, so nothing to roll back.
                    _refuse_write(job_id, exc)
                result_json, omitted = await asyncio.to_thread(
                    _dump_result_json, payload, job_id=job_id
                )
        async with _connect_db() as db:
            if not await _begin_guarded_write(db, job_id, expect):
                return "stale"
            await _write_saved_result(
                db, job_id, build_url, status, payload, result_json, waiver=waiver
            )
            await db.commit()
        await _audit_enriched_xml_omission(job_id, omitted)
        written = payload
        return "landed"

    await _write_result(job_id, "save_result", attempt)
    _adopt_written_payload(result, written)


async def _write_saved_result(
    db: aiosqlite.Connection,
    job_id: str,
    build_url: str,
    status: str,
    result: dict[str, Any] | None,
    result_json: bytes | str | None,
    *,
    waiver: Any = _UNSET,
) -> None:
    """Insert and update the row for :func:`save_result` inside its transaction."""
    # Insert the row if it doesn't exist yet (preserves created_at / analysis_started_at).
    (
        job_name,
        build_number,
        build_id_val,
        submitted_by,
        summary,
        display_name,
        failure_ids,
        failure_count,
        passed_count,
    ) = _extract_denormalized_fields(result)
    insert_state = _coerce_analysis_state((result or {}).get("analysis_state"))
    waiver_json = (
        json.dumps(waiver) if waiver is not _UNSET and waiver is not None else None
    )
    await db.execute(
        """
        INSERT OR IGNORE INTO results (job_id, build_url, status, result_json,
                                       job_name, build_number, build_id,
                                       analysis_state, submitted_by, summary,
                                       display_name, failure_ids, failure_count,
                                       passed_count, denorm_version, waiver_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            build_url,
            status,
            result_json,
            job_name,
            build_number,
            build_id_val,
            insert_state,
            submitted_by,
            summary,
            display_name,
            failure_ids,
            failure_count,
            passed_count,
            _RESULTS_DENORM_VERSION,
            waiver_json,
        ),
    )
    # The transition first, so the payload never lands without the status it
    # describes; both statements are in this transaction either way.
    await _write_status(db, job_id, status, writer="save_result")
    payload_parts, payload_params = _build_payload_update_clause(result_json, result)
    payload_parts.insert(0, "build_url = COALESCE(NULLIF(?, ''), build_url)")
    payload_params.insert(0, build_url)
    if waiver is not _UNSET:
        payload_parts.append("waiver_json = ?")
        payload_params.append(waiver_json)
    payload_params.append(job_id)
    sql = f"UPDATE results SET {', '.join(payload_parts)} WHERE job_id = ?"
    await db.execute(sql, payload_params)
    await _sync_result_child_jobs(
        db, job_id, result, mark_synced=(status == "completed")
    )


async def _write_status(
    db: aiosqlite.Connection,
    job_id: str,
    status: str,
    *,
    writer: str,
    expect_status: str | Sequence[str] | None = None,
) -> bool:
    """Write the status half of a result write inside its transaction.

    *expect_status* is the status -- or the set of statuses -- the caller's
    decision was made from, passed by a transition that only makes sense against
    exactly that state: an abort must not end a job that completed while the abort
    was being decided. The caller passes what it read itself -- re-reading the
    status here and guarding against that read would guard against the state the
    write replaces instead of the state the decision needed, which is how a
    retried write once turned a completed job ``aborted``. An abort names
    ``ACTIVE_STATUSES``: any of them is a job it may legitimately end, so a job
    that merely started (``waiting`` -> ``running``) does not void the abort.

    A missed expectation is never retried: the value to write was decided from a
    state that is gone, so writing it anyway would revert a newer one.

    Returns:
        Whether the transition landed.
    """
    set_parts, params = _build_status_update_clause(status)
    params.append(job_id)
    sql = f"UPDATE results SET {', '.join(set_parts)} WHERE job_id = ?"
    expected: tuple[str, ...] = ()
    if expect_status is not None:
        expected = (
            (expect_status,) if isinstance(expect_status, str) else tuple(expect_status)
        )
        sql += f" AND status IN ({', '.join('?' * len(expected))})"
        params.extend(expected)
    cursor = await db.execute(sql, params)
    if cursor.rowcount == 1:
        return True
    if expect_status is None:
        logger.warning(f"{writer}: no row found for job_id={job_id}")
        return False
    row = await (
        await db.execute("SELECT status FROM results WHERE job_id = ?", (job_id,))
    ).fetchone()
    wanted = "/".join(expected)
    logger.warning(
        f"job_id={job_id}: {writer} to '{status}' was decided from status "
        f"'{wanted}' but the row is now '{row[0] if row else '?'}', so "
        "the newer status is kept and this write was refused rather than reverting it"
    )
    return False


def _preserve_reanalysis_forward_links(
    previous: dict[str, Any], result: dict[str, Any]
) -> None:
    """Keep the stored ``reanalyzed_to_job_ids`` when writing an analysis result.

    Forward links are appended (and removed on delete) with
    ``patch_result_json`` while the origin job runs, so the ``request_params``
    copy a finishing job read earlier must not replace the newer stored list —
    that would resurrect a deleted link or drop a re-analysis enqueued
    mid-flight.  The stored list is always the newer one, and both
    ``save_result`` and ``update_status`` merge it while holding the job's write
    lock, so nothing can append to it in between.
    """
    stored_params = previous.get("request_params")
    params = result.get("request_params")
    if not isinstance(stored_params, dict) or not isinstance(params, dict):
        return
    links = stored_params.get("reanalyzed_to_job_ids")
    if isinstance(links, list):
        params["reanalyzed_to_job_ids"] = list(links)


async def update_status(
    job_id: str,
    status: str,
    result: dict[str, Any] | None = None,
    *,
    refusal_log_level: int = logging.ERROR,
    expect_status: str | Sequence[str] | None = None,
    sync_failure_history: bool = False,
) -> bool:
    """Update the status of an existing analysis result.

    Unlike save_result, this uses UPDATE to preserve the original created_at timestamp.
    Only updates result_json when result is explicitly provided.

    When *result* is provided, denormalized identity columns (``job_name``,
    ``build_number``, ``build_id``) are synced using key-presence semantics:
    only keys present in *result* update their columns — omitted keys leave
    existing values unchanged.

    Args:
        job_id: Unique identifier for the analysis job.
        status: New status for the analysis.
        result: Optional result data to store. When None, result_json is not modified.
        refusal_log_level: Log level for a refused payload write; ERROR unless the
            caller's operation survives the refusal (see :func:`_refuse_write`).
        expect_status: The status, or set of statuses, the caller's decision was
            made from, for a transition that only makes sense against that state
            (see :func:`_write_status`). It is refused rather than reverted over a
            newer one, and never re-read here.
        sync_failure_history: When True and *result* is provided, replace
            ``failure_history`` rows for *job_id* atomically in the same write
            transaction as ``results``.

    As in :func:`save_result`, the read, the merge, the encode and the write all
    hold the job's write lock, the write only lands on the row it was encoded from,
    and a stored payload a newer build can decode but this one cannot is left
    untouched instead of being replaced.

    Returns:
        True when the row was written, False when *expect_status* no longer held
        (see :func:`_write_status`).

    Raises:
        UnsupportedResultEncoding: the update was refused for that reason, so
            nothing was written -- not the status either.
    """
    logger.debug(f"Updating status for job_id: {job_id} (status: {status})")

    written: dict[str, Any] | None = None

    async def attempt() -> _WriteOutcome:
        nonlocal written
        result_json: bytes | str | None = None
        omitted: dict[str, Any] | None = None
        payload = _payload_for_attempt(result)
        async with _connect_db() as db:
            expect = await _read_write_state(db, job_id)
            if payload is not None:
                try:
                    previous = _parse_stored_result(job_id, expect)
                    if previous:
                        for key in ("progress_phase", "progress_log", "cloning_repos"):
                            if key in previous:
                                payload[key] = previous[key]
                        _preserve_reanalysis_forward_links(previous, payload)
                    _end_active_clone_operations(job_id, status, payload)
                    await _sync_result_token_usage(db, job_id, payload)
                except UnsupportedResultEncoding as exc:
                    # No transaction is open, so nothing to roll back.
                    _refuse_write(job_id, exc, log_level=refusal_log_level)
                result_json, omitted = await asyncio.to_thread(
                    _dump_result_json, payload, job_id=job_id
                )
        fh_rows: list[tuple[Any, ...]] | None = (
            _history_rows_for_result(job_id, payload)
            if sync_failure_history and payload is not None
            else None
        )
        async with _connect_db() as db:
            if not await _begin_guarded_write(db, job_id, expect):
                return "stale"
            if not await _write_status(
                db,
                job_id,
                status,
                writer="update_status",
                expect_status=expect_status,
            ):
                await db.execute("ROLLBACK")
                return "refused"
            payload_parts, payload_params = _build_payload_update_clause(
                result_json, payload
            )
            if payload_parts:
                payload_params.append(job_id)
                await db.execute(
                    f"UPDATE results SET {', '.join(payload_parts)} WHERE job_id = ?",
                    payload_params,
                )
            await _sync_result_child_jobs(
                db, job_id, payload, mark_synced=(status == "completed")
            )
            if fh_rows is not None:
                inserted = await _replace_failure_history_rows(db, job_id, fh_rows)
                logger.info(
                    "Synced failure_history (%d rows) atomically during update_status for job_id=%s",
                    inserted,
                    job_id,
                )
            await db.commit()
        await _audit_enriched_xml_omission(job_id, omitted)
        written = payload
        return "landed"

    landed = await _write_result(job_id, "update_status", attempt)
    _adopt_written_payload(result, written)
    return landed


def _end_active_clone_operations(
    job_id: str, status: str, result: dict[str, Any]
) -> None:
    """End the clone operations a terminal *status* leaves behind in *result*.

    A job that finishes mid-clone would otherwise keep showing repos as cloning,
    so each started operation gets the transition that ends it and
    ``cloning_repos`` is cleared.
    """
    if status not in ("failed", "aborted", "completed"):
        return
    active_repos = result.get("cloning_repos") or []
    if active_repos:
        log = result.setdefault("progress_log", [])
        state = "failed" if status == "failed" else "cancelled"
        active_operations: dict[str, dict[str, Any]] = {}
        legacy_starts: dict[str, dict[str, Any]] = {}
        for entry in log:
            repo = entry.get("repo")
            if repo not in active_repos:
                continue
            identity = entry.get("operation_id")
            active = active_operations if identity else legacy_starts
            key = identity or repo
            if entry.get("state") == "cloning":
                active[key] = entry
            else:
                active.pop(key, None)
        starts = list(active_operations.values()) + list(legacy_starts.values())
        starts.extend(
            {"repo": repo}
            for repo in active_repos
            if repo not in legacy_starts
            and not any(entry["repo"] == repo for entry in active_operations.values())
        )
        for started in starts:
            transition: dict[str, Any] = {
                "phase": "cloning",
                "repo": started["repo"],
                "state": state,
                "repos": [],
                "timestamp": time.time(),
            }
            transition.update(
                (key, started[key])
                for key in ("operation_id", "url", "ref")
                if key in started
            )
            log.append(transition)
        logger.info(
            "Ended %d active clone operations for job_id=%s status=%s",
            len(starts),
            job_id,
            status,
        )
    result["cloning_repos"] = []
    if status != "completed":
        result["progress_phase"] = status


async def fail_job_without_result_write(
    job_id: str,
    reason: str,
    *,
    failure_reason: str = "",
    only_statuses: Sequence[str] | None = None,
) -> bool:
    """Mark *job_id* failed when a write to its ``result_json`` was refused.

    Only the status columns are written: the stored payload belongs to a build
    this one cannot decode, so it is left exactly as found. Exists so a refused
    write ends the job with the reason visible instead of leaving it in the
    status it was refused from.

    A job that already reached a terminal status keeps it: this fallback is a
    consequence of a refused write, not a decision about the job, so it must not
    end one an abort or a completion already ended (see :func:`_write_status`).

    *failure_reason* is the machine-readable companion to *reason* (see
    :data:`SERVER_RESTART_FAILURE_REASON`), and *only_statuses* narrows the
    statuses this failure may end -- the shutdown mark passes
    :data:`ORPHAN_STATUSES`, because a ``waiting`` job is resumed, not failed.

    Returns:
        Whether the failure landed on the row.
    """

    async def attempt() -> _WriteOutcome:
        async with _connect_db() as db:
            expect = await _read_write_state(db, job_id)
        if expect[1] is None:
            logger.warning(
                f"job_id={job_id}: no row to mark failed without writing result_json"
            )
            return "refused"
        if expect[1] in ENDED_STATUSES:
            logger.warning(
                f"job_id={job_id}: the job already ended as '{expect[1]}', so the "
                "refused result_json write did not mark it failed -- the newer "
                "status and its error are kept"
            )
            return "refused"
        # Last, because it is the narrowest condition: a vanished row must report
        # its own cause, not a status message on top of it.
        if only_statuses is not None and expect[1] not in only_statuses:
            logger.info(
                f"job_id={job_id}: status '{expect[1]}' is not one this failure "
                "may end, so the row was left alone"
            )
            return "refused"
        async with _connect_db() as db:
            if not await _begin_guarded_write(db, job_id, expect):
                return "stale"
            landed = await _write_status(
                db,
                job_id,
                "failed",
                writer="fail_job_without_result_write",
                expect_status=expect[1],
            )
            if not landed:
                await db.execute("ROLLBACK")
                return "refused"
            await db.execute(
                "UPDATE results SET error = ?, completed_at = ?, failure_reason = ? "
                "WHERE job_id = ?",
                (reason, datetime.now(UTC).isoformat(), failure_reason, job_id),
            )
            await db.commit()
        return "landed"

    landed = await _write_result(job_id, "fail_job_without_result_write", attempt)
    if landed:
        logger.info(
            f"job_id={job_id}: marked failed without writing result_json (only the "
            "status columns changed)"
        )
    return landed


async def mark_jobs_failed_for_restart(job_ids: Sequence[str]) -> list[str]:
    """Fail the jobs that were in flight when the process took SIGTERM (#458).

    Runs from the lifespan shutdown, so it must never raise: one row per guarded
    write, one bad row must not stop the rest. A ``waiting`` or ``pending`` job
    is skipped on purpose -- both are resumed by the next boot (see
    ORPHAN_STATUSES).

    Returns:
        The job ids the mark landed on.
    """
    marked: list[str] = []
    for job_id in job_ids:
        try:
            if await fail_job_without_result_write(
                job_id,
                RESTART_ERROR_MSG,
                failure_reason=SERVER_RESTART_FAILURE_REASON,
                only_statuses=ORPHAN_STATUSES,
            ):
                marked.append(job_id)
        except asyncio.CancelledError:
            # The shutdown budget expired mid-mark. ``asyncio.timeout`` cancels
            # this await, and CancelledError is a BaseException, so the handler
            # below cannot see it: without this line an operator has no record of
            # why only some in-flight jobs carry the restart marker (#458).
            logger.warning(
                "Shutdown budget expired mid-mark: %d of %d in-flight job(s) were "
                "recorded as a server restart before the deadline%s; the rest stay "
                "for next-boot orphan recovery",
                len(marked),
                len(job_ids),
                f" ({', '.join(marked)})" if marked else "",
            )
            raise
        except Exception:
            logger.exception(
                f"job_id={job_id}: could not record it as a server-restart failure"
            )
    if marked:
        logger.warning(
            "Marked %d in-flight job(s) failed for a server restart: %s",
            len(marked),
            ", ".join(marked),
        )
    return marked


async def claim_submitted_job_for_analyze(
    job_id: str,
) -> tuple[str, str, str | None, str | None] | None:
    """Atomically claim a completed submitted job for in-place analyze.

    Returns ``(previous_status, previous_failure_reason, previous_analysis_started_at,
    previous_completed_at)`` only for the caller that flipped ``status`` to
    ``pending``, and ``None`` for everyone else. The snapshot travels with the claim
    so :func:`release_submitted_job_analyze_claim` can put the row back exactly.

    The claim also clears ``failure_reason``: this row is about to be analyzed
    again, and a restart marker left on it (#458) would still be reported beside
    the *new* run's status -- a completed job carrying ``server_restart``.

    The analysis window moves with the claim: ``analysis_started_at`` becomes now
    and ``completed_at`` is cleared. ``update_status`` writes both with
    ``COALESCE``, so leaving the ingest run's stamps in place would make an
    ingest-then-analyze job carry a 24 h "running" age -- and a ``completed_at``
    *before* its new start, which the report header renders as its invalid-date
    fallback (#464). Moving the start, rather than only clearing it, is also what
    keeps results retention off this row (#455): a submitted job can sit
    unanalysed for weeks, and a run that ends before ever reaching ``running``
    would otherwise leave retention ageing the analysis that was just paid for by
    its submit day -- the claim time stands in as the start, and ``running``
    keeps it.
    """
    placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
    async with _connect_db() as db:
        # One write transaction, so the snapshot is the row this claim takes: read
        # outside it and a rival write between the two statements would be
        # restored as if it never happened.
        await db.execute("BEGIN IMMEDIATE")
        row = await (
            await db.execute(
                "SELECT status, failure_reason, analysis_started_at, completed_at "
                "FROM results WHERE job_id = ?",
                (job_id,),
            )
        ).fetchone()
        cursor = await db.execute(
            f"""
            UPDATE results
            SET status = 'pending', failure_reason = '',
                analysis_started_at = CURRENT_TIMESTAMP, completed_at = NULL
            WHERE job_id = ?
              AND COALESCE(analysis_state, 'analyzed') = ?
              AND status NOT IN ({placeholders})
            """,
            (job_id, ANALYSIS_STATE_SUBMITTED, *ACTIVE_STATUSES),
        )
        await db.commit()
        if cursor.rowcount != 1 or row is None:
            return None
        return (
            str(row["status"] or "completed"),
            str(row["failure_reason"] or ""),
            row["analysis_started_at"],
            row["completed_at"],
        )


async def release_submitted_job_analyze_claim(
    job_id: str,
    previous_status: str,
    previous_failure_reason: str,
    previous_analysis_started_at: str | None,
    previous_completed_at: str | None,
) -> None:
    """Restore a submitted job if analyze enqueue failed after claiming.

    Restores the status, the reason and the analysis window (both timestamps) the
    claim cleared, in one statement: a row put back to ``failed`` with an empty
    reason no longer says why it failed, which the docs read as a crash (#458),
    and a row that kept the *cleared* window would report the interrupted ingest
    run as having no duration. Uses the status from before the claim so a failed
    ingest stays ``failed``.
    """
    restore_status = previous_status
    if not restore_status or restore_status in ACTIVE_STATUSES:
        restore_status = "completed"
    async with _connect_db() as db:
        await db.execute(
            """
            UPDATE results
            SET status = ?, failure_reason = ?, analysis_started_at = ?,
                completed_at = ?
            WHERE job_id = ?
              AND status = 'pending'
              AND COALESCE(analysis_state, 'analyzed') = ?
            """,
            (
                restore_status,
                previous_failure_reason,
                previous_analysis_started_at,
                previous_completed_at,
                job_id,
                ANALYSIS_STATE_SUBMITTED,
            ),
        )
        await db.commit()


async def update_build_url(job_id: str, build_url: str) -> None:
    """Update the build_url DB column for an existing result."""
    from rootcoz.url_utils import sanitize_http_href

    safe_url = sanitize_http_href(build_url)
    if not safe_url:
        return
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE results SET build_url = ? WHERE job_id = ?",
            (safe_url, job_id),
        )
        await db.commit()
        if cursor.rowcount == 0:
            logger.warning("update_build_url: no row found for job_id=%s", job_id)


def _make_progress_phase_patcher(phase: str) -> Callable[[dict[str, Any]], None]:
    """Create a patch function that sets ``progress_phase`` and appends to ``progress_log``.

    This is a convenience wrapper for :func:`patch_result_json` so callers
    can update the progress phase without writing a lambda each time.

    Each call appends a ``{"phase": ..., "timestamp": ...}`` entry to the
    ``progress_log`` list so the full phase history is persisted server-side
    and survives page refreshes.

    Args:
        phase: The progress phase string to set.

    Returns:
        A callable that mutates a dict in place, suitable for ``patch_result_json``.
    """

    def _patcher(d: dict[str, Any]) -> None:
        d["progress_phase"] = phase
        progress_log = d.get("progress_log")
        if not isinstance(progress_log, list):
            progress_log = []
            d["progress_log"] = progress_log
        progress_log.append(
            {
                "phase": phase,
                "timestamp": time.time(),
            }
        )

    return _patcher


async def update_clone_progress(
    job_id: str,
    repo_name: str,
    started: bool,
    *,
    state: str = "cloned",
    reanalysis: bool = False,
    url: str = "",
    ref: str = "",
    operation_id: str = "",
    reason: str = "",
) -> None:
    """Persist one named clone transition and the active repository list.

    ``reason`` is a label from ``repository.clone_failure_reason`` -- never git's
    stderr, never a URL -- and it is written only on the failed transition.
    """
    from rootcoz.url_utils import sanitize_clone_url

    safe_url = sanitize_clone_url(url)

    def patch(data: dict[str, Any]) -> None:
        names = set(data.get("cloning_repos") or [])
        log = data.setdefault("progress_log", [])
        # Re-analysis operations have their own persisted identity; the UI still
        # receives one active name and one Cloning stage per repository.
        # ponytail: scan the log on each transition; persist a separate active
        # index if clone logs grow large enough to affect progress writes.
        active_operations: dict[str, str] = {}
        if operation_id:
            for entry in log:
                identity = entry.get("operation_id")
                if identity:
                    if entry.get("state") == "cloning":
                        active_operations[identity] = entry["repo"]
                    else:
                        active_operations.pop(identity, None)
        if started:
            if operation_id and operation_id in active_operations:
                return
            if not operation_id and repo_name in names:
                return
            names.add(repo_name)
            transition = "cloning"
            if data.get("progress_phase") not in ("failed", "aborted", "completed"):
                data["progress_phase"] = "cloning"
        else:
            if operation_id:
                if active_operations.get(operation_id) != repo_name:
                    return
                active_operations.pop(operation_id)
                if repo_name not in active_operations.values():
                    names.discard(repo_name)
            else:
                if repo_name not in names:
                    return
                names.remove(repo_name)
            transition = state
        data["cloning_repos"] = sorted(names)
        metadata = (
            {"url": safe_url, "ref": ref}
            if started
            else next(
                (
                    entry
                    for entry in reversed(log)
                    if entry.get("repo") == repo_name
                    and entry.get("state") == "cloning"
                    and (not operation_id or entry.get("operation_id") == operation_id)
                ),
                {},
            )
        )
        log.append(
            {
                "phase": "cloning",
                "repo": repo_name,
                "state": transition,
                **({"operation_id": operation_id} if operation_id else {}),
                "repos": sorted(names),
                "timestamp": time.time(),
                **{key: metadata[key] for key in ("url", "ref") if metadata.get(key)},
                **({"reason": reason} if (reason and not started) else {}),
            }
        )
        if (
            not started
            and not names
            and reanalysis
            and data.get("progress_phase") == "cloning"
        ):
            data["progress_phase"] = "completed"

    await patch_result_json(
        job_id,
        patch,
        skip_terminal=True,
        allow_completed=reanalysis,
        active_reanalysis_failure_id=operation_id.partition(":")[0]
        if reanalysis
        else "",
    )


async def update_progress_phase(job_id: str, phase: str) -> None:
    """Update the ``progress_phase`` field in the stored result JSON.

    Convenience wrapper around :func:`patch_result_json` for the common
    pattern of setting a single progress phase string.

    Args:
        job_id: The analysis job identifier.
        phase: The progress phase string to set (e.g. ``"analyzing"``).
    """
    await patch_result_json(job_id, _make_progress_phase_patcher(phase))


def failure_error_text(failure: dict[str, Any]) -> str:
    """Return the text to denormalize into ``failure_history.error_message``.

    ``error`` is a signature input and is persisted verbatim (see
    :meth:`rootcoz.models.FailureAnalysis.display_error`), so a trace-only
    failure stores an empty message. The history copy exists to be read and
    searched, so it takes the trace standing in for the missing message --
    otherwise those failures have nothing to show and cannot be found by
    :func:`get_all_failures`.

    Reading is :func:`_row_message`'s single rule: same precedence, so a row
    written here compares equal to the failure it came from.
    """
    return _row_message(failure)


async def patch_result_json(
    job_id: str,
    patch_fn: Callable[[dict[str, Any]], None],
    *,
    skip_terminal: bool = False,
    allow_completed: bool = False,
    active_reanalysis_failure_id: str = "",
    require_job_id: str = "",
) -> None:
    """Atomically read-modify-write the ``result_json`` blob for *job_id*.

    The *patch_fn* is called with the parsed ``result`` dict and is expected to
    mutate it in place. The read, the patch and the encode hold the job's write
    lock (see :func:`_job_write_lock`), so a patch always lands on the payload it
    was applied to: nothing else in this process can write that row in between, and
    another process's write is caught by the guard the write lands under (see
    :func:`_write_result`) -- the patch is then redone on the payload it finds.

    After *patch_fn* returns, denormalized identity columns (``job_name``,
    ``build_number``, ``build_id``) are synced from the patched dict using
    key-presence semantics: only keys present in the result update their columns
    — missing keys leave existing column values unchanged.

    If the row does not exist or ``result_json`` is empty, this is a no-op.
    ``skip_terminal`` prevents patches to terminal jobs; ``allow_completed``
    permits completed jobs when a reanalysis updates clone progress. Identified
    re-analysis updates require a running failure regardless of parent status.
    ``require_job_id`` makes the patch conditional: when set and that job row no
    longer exists, the patch is skipped, so a link can never be created for an
    already-deleted result.

    A damaged frame is replaced by the patched result; a payload a newer build can
    decode but this one cannot is left untouched and the patch is refused.

    Raises:
        UnsupportedResultEncoding: the patch was refused for that reason, so the
            stored payload is unchanged.
    """

    async def attempt() -> _WriteOutcome:
        async with _connect_db() as db:
            cursor = await db.execute(
                "SELECT result_json, status FROM results WHERE job_id = ?", (job_id,)
            )
            row = await cursor.fetchone()
        if (
            not row
            or not row[0]
            or (
                skip_terminal
                and (
                    (
                        row[1] in ("failed", "aborted")
                        and not active_reanalysis_failure_id
                    )
                    or (row[1] == "completed" and not allow_completed)
                )
            )
        ):
            return "refused"
        try:
            result_data = parse_result_json(row[0], job_id=job_id)
        except DamagedResultEncoding as exc:
            # A patch is applied to the stored payload; with a damaged frame
            # there is none readable, so the patch starts from an empty
            # result instead of failing. Warned once, naming the job.
            logger.warning(
                f"job_id={job_id}: previous result_json is damaged "
                f"({type(exc).__name__}) and is replaced by this patch"
            )
            result_data = {}
        except UnsupportedResultEncoding as exc:
            # No transaction is open: the refusal is the whole outcome.
            _refuse_write(job_id, exc)
        if result_data is None:
            return "refused"
        if active_reanalysis_failure_id:
            failure = _find_failure_by_uuid_in_failures(
                result_data.get("failures", []), active_reanalysis_failure_id
            )
            if failure is None:
                failure, _, _ = _find_failure_by_uuid_in_children(
                    result_data.get("child_job_analyses", []),
                    active_reanalysis_failure_id,
                )
            if not failure or failure.get("reanalysis_status") != "running":
                return "refused"
        patch_fn(result_data)
        set_parts = ["result_json = ?"]
        # Encoded before the transaction, so the SQLite write lock never spans it.
        # Unlike save_result/update_status this encode stays on the loop: a patch
        # runs from request handlers that already hold the payload, and a thread
        # hop here would appear in every caller that stubs ``asyncio.to_thread``.
        result_json, omitted = _dump_result_json(result_data, job_id=job_id)
        params: list[Any] = [result_json]
        _append_denormalized_set_parts(result_data, set_parts, params)
        params.append(job_id)
        async with _connect_db() as db:
            if not await _begin_guarded_write(db, job_id, (row[0], row[1])):
                return "stale"
            if require_job_id and not await _row_exists(db, require_job_id):
                await db.execute("ROLLBACK")
                return "refused"
            await db.execute(
                f"UPDATE results SET {', '.join(set_parts)} WHERE job_id = ?",
                params,
            )
            await _sync_result_child_jobs(db, job_id, result_data)
            await db.commit()
        await _audit_enriched_xml_omission(job_id, omitted)
        return "landed"

    await _write_result(job_id, "patch_result_json", attempt)


def _backfill_child_uuids(child: dict[str, Any]) -> bool:
    """Recursively assign UUIDs to a child job analysis and its failures.

    Walks ``failures`` and ``failed_children`` (nested children).

    Returns:
        ``True`` if any UUIDs were added.
    """
    changed = False
    if "id" not in child:
        child["id"] = str(uuid.uuid4())
        changed = True
    for f in child.get("failures", []):
        if not isinstance(f, dict):
            continue
        if "id" not in f:
            f["id"] = str(uuid.uuid4())
            changed = True
    for nested in child.get("failed_children", []):
        if not isinstance(nested, dict):
            continue
        if _backfill_child_uuids(nested):
            changed = True
    return changed


def _assign_missing_uuids(result_data: dict[str, Any]) -> bool:
    """Assign a UUID to every failure and child analysis that lacks one.

    Legacy ``result_json`` rows pre-date the ``id`` field on
    :class:`~rootcoz.models.FailureAnalysis` and
    :class:`~rootcoz.models.ChildJobAnalysis`.  When such data is loaded,
    Pydantic's ``default_factory`` generates a *transient* UUID that is never
    persisted — so the ID changes on every read.

    Args:
        result_data: Parsed result dict (mutated in place).

    Returns:
        ``True`` if any UUIDs were added.
    """
    changed = False
    for f in result_data.get("failures", []):
        if not isinstance(f, dict):
            continue
        if "id" not in f:
            f["id"] = str(uuid.uuid4())
            changed = True
    for child in result_data.get("child_job_analyses", []):
        if not isinstance(child, dict):
            continue
        if _backfill_child_uuids(child):
            changed = True
    return changed


async def _backfill_failure_uuids(
    job_id: str, result_data: dict[str, Any]
) -> dict[str, Any]:
    """Persist stable UUIDs for a legacy payload and return the payload now stored.

    A read is what notices the missing ids, but it must not write back the payload
    it read: a writer may have patched the row since, and committing the older
    payload would erase that patch. So the fix is a write of its own -- it holds
    the job's write lock, adds the ids to the payload the row holds *now* (see
    :func:`_write_result`), and the read returns what that write stored, so the
    ids it reports are the persisted ones.

    A stored payload this build cannot decode is left alone: the read path never
    replaces a payload, it only hands out stable ids.

    Args:
        job_id: The analysis job identifier.
        result_data: The parsed payload this read is about to return (mutated in
            place; only returned when the row holds no readable payload).

    Returns:
        The payload as stored after the backfill, or -- when the write did not land
        -- the payload the row holds, so the ids reported are always the stored
        ones. *result_data* is returned only when the row holds no readable payload.
    """
    if not _assign_missing_uuids(result_data):
        return result_data
    stored: dict[str, Any] = {}

    async def attempt() -> _WriteOutcome:
        nonlocal stored
        async with _connect_db() as db:
            expect = await _read_write_state(db, job_id)
        payload = _parse_stored_result(job_id, expect)
        if not payload or not _assign_missing_uuids(payload):
            return "refused"
        set_parts = ["result_json = ?"]
        result_json, omitted = await asyncio.to_thread(
            _dump_result_json, payload, job_id=job_id
        )
        params: list[Any] = [result_json]
        # The payload itself changed, so its derived columns move with it.
        _append_denormalized_set_parts(payload, set_parts, params)
        params.append(job_id)
        async with _connect_db() as db:
            if not await _begin_guarded_write(db, job_id, expect):
                return "stale"
            await db.execute(
                f"UPDATE results SET {', '.join(set_parts)} WHERE job_id = ?",
                params,
            )
            await db.commit()
        await _audit_enriched_xml_omission(job_id, omitted)
        stored = payload
        return "landed"

    if not await _write_result(job_id, "failure id backfill", attempt):
        # Another writer got the ids in first, so the row holds its payload, not
        # this read's: report the stored ids, or the read hands out ids nothing
        # contains and the failure lookup cannot find them.
        async with _connect_db() as db:
            expect = await _read_write_state(db, job_id)
        return parse_result_json_lenient(expect[0], job_id=job_id) or result_data
    logger.info(f"Backfilled missing failure UUIDs for job_id={job_id}")
    return stored


def _analysis_identity_key(item: dict[str, Any], *fields: str) -> tuple[Any, ...]:
    return tuple(item.get(field) for field in fields)


def _copy_failure_ids(prior: list[Any], current: list[Any]) -> None:
    """Carry failure UUIDs over to the failure they still describe.

    Identity is the test name plus a signature match (see
    :func:`signatures_match`), not a single hash: the prior result may have
    been stored before the v2 rules existed and carry only its anchor, and a
    resolved-value comparison would drop the id and churn the report.
    """
    unused = [p for p in prior if isinstance(p, dict)]
    for new in current:
        if not isinstance(new, dict):
            continue
        for index, old in enumerate(unused):
            if old.get("test_name") != new.get("test_name"):
                continue
            if not signatures_match(old, new):
                continue
            if old.get("id"):
                new["id"] = old["id"]
            unused.pop(index)
            break


def _copy_child_analysis_ids(prior: list[Any], current: list[Any]) -> None:
    unused = [p for p in prior if isinstance(p, dict)]
    for new in current:
        if not isinstance(new, dict):
            continue
        key = _analysis_identity_key(new, "job_name", "build_number")
        for index, old in enumerate(unused):
            if _analysis_identity_key(old, "job_name", "build_number") != key:
                continue
            if old.get("id"):
                new["id"] = old["id"]
            _copy_failure_ids(old.get("failures") or [], new.get("failures") or [])
            _copy_child_analysis_ids(
                old.get("failed_children") or [],
                new.get("failed_children") or [],
            )
            unused.pop(index)
            break


def copy_stable_analysis_ids(
    prior: dict[str, Any], result_data: dict[str, Any]
) -> None:
    """Reuse submitted failure/child UUIDs when identity still matches."""
    _copy_failure_ids(prior.get("failures") or [], result_data.get("failures") or [])
    _copy_child_analysis_ids(
        prior.get("child_job_analyses") or [],
        result_data.get("child_job_analyses") or [],
    )


async def get_result(
    job_id: str, *, strip_sensitive: bool = True
) -> dict[str, Any] | None:
    """Retrieve an analysis result by job ID.

    Args:
        job_id: Unique identifier for the analysis job.
        strip_sensitive: When ``True`` (the default), credential fields
            inside ``request_params`` are removed so they never reach API
            consumers.  Pass ``False`` only when the caller needs to
            read-modify-write the full ``result_json`` back to the database.

    Returns:
        Result dictionary if found, None otherwise.
    """
    logger.debug(f"get_result: job_id={job_id}")
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT * FROM results WHERE job_id = ?",
            (job_id,),
        )
        row = await cursor.fetchone()
        if row:
            logger.debug(
                f"get_result: job_id={job_id}, found=True, status={row['status']}"
            )
            # Lenient: a row this build cannot decode degrades to an empty
            # result instead of failing the whole read.
            parsed = parse_result_json_lenient(row["result_json"], job_id=job_id)
            if parsed:
                parsed = await _backfill_failure_uuids(job_id, parsed)
                if summary := await _token_usage_snapshot(db, job_id):
                    parsed["token_usage"] = summary
                await _attach_failure_usage(db, job_id, parsed)
            if parsed and strip_sensitive:
                parsed = strip_sensitive_from_response(parsed)
            row_data = dict(row)
            waiver_parsed: dict[str, Any] | None = None
            raw_waiver = row_data.get("waiver_json")
            if raw_waiver:
                try:
                    loaded_waiver = json.loads(raw_waiver)
                    if isinstance(loaded_waiver, dict):
                        waiver_parsed = loaded_waiver
                except ValueError, TypeError:
                    logger.warning("Ignoring corrupt waiver_json for job_id=%s", job_id)
            return with_build_url_aliases(
                {
                    "job_id": row_data["job_id"],
                    "build_url": _row_build_url(row),
                    "status": row_data["status"],
                    "error": row_data.get("error", ""),
                    "failure_reason": row_data.get("failure_reason", ""),
                    "result": parsed,
                    "waiver": waiver_parsed,
                    "created_at": row_data["created_at"],
                    "completed_at": row_data.get("completed_at"),
                    "analysis_started_at": row_data.get("analysis_started_at"),
                    "graft_estimated_tokens_saved": row_data[
                        "graft_estimated_tokens_saved"
                    ],
                }
            )
        logger.debug(f"get_result: job_id={job_id}, found=False")
        return None


async def get_job_created_at(job_id: str) -> str | None:
    """The job's own created_at, as stored — the analysis queue's ordering key.

    ``results.created_at`` is second-resolution, so callers keep their own
    arrival tie-breaker; this only answers what the row says.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT created_at FROM results WHERE job_id = ?",
            (job_id,),
        )
        row = await cursor.fetchone()
    if row is None or row["created_at"] is None:
        return None
    return str(row["created_at"])


async def add_graft_estimated_tokens_saved(job_id: str, tokens: int) -> None:
    """Add one successful graph query invocation estimate to its existing job."""
    if tokens <= 0:
        return
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE results SET graft_estimated_tokens_saved = "
            "graft_estimated_tokens_saved + ? WHERE job_id = ?",
            (tokens, job_id),
        )
        if cursor.rowcount != 1:
            raise LookupError("Graft estimate job no longer exists")
        await db.commit()


# Single source of submitted_by. It is a denormalized column, because a compressed
# result_json cannot be json_extract'ed in SQL (#409) — every use (filter,
# enumeration, ownership lookup) reads it, and it stays table-alias free so the
# enumeration matches the index below. Empty reads as NULL, never as a name.
_SUBMITTED_BY_RAW_SQL = "NULLIF(submitted_by, '')"
# The picker lists every stored name, and this index lets it do so without touching
# result_json per row: DISTINCT reads the index alone. Only the enumeration uses it —
# a LIKE '%name%' filter cannot (no index can narrow an unanchored substring match).
_SUBMITTED_BY_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_results_submitted_by ON results (submitted_by)"
)
_SUBMITTER_LIST_SQL = (
    "SELECT DISTINCT submitted_by AS name FROM results WHERE submitted_by != ''"
)


def _ascii_fold(value: str) -> str:
    """Fold a name the way SQLite ``lower()`` does: ASCII only.

    Python's ``str.lower()`` lowers non-ASCII too, which would merge ``Änne``
    and ``änne`` — two names the SQL fold keeps apart — and hide one of them.
    """
    return "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in value)


async def get_job_submitters(job_ids: list[str]) -> dict[str, str]:
    """Return {job_id: submitted_by} for multiple jobs in one query.

    A row whose column is still empty because ``backfill_results_denorm`` has not
    reached it yet (a row a pre-compression build inserted) is read from its
    payload instead: ownership checks run against these ids, so an operator would
    otherwise be refused the delete of their own legacy job for as long as the
    background sweep takes. Bounded by *job_ids*, so this never parses more rows
    than the caller named.
    """
    if not job_ids:
        return {}
    placeholders = ", ".join("?" for _ in job_ids)
    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT job_id, {_SUBMITTED_BY_RAW_SQL} as submitter "
            f"FROM results r WHERE r.job_id IN ({placeholders})",
            job_ids,
        )
        rows = await cursor.fetchall()
        submitters = {row["job_id"]: row["submitter"] or "" for row in rows}
        pending = [job_id for job_id, name in submitters.items() if not name]
        if not pending:
            return submitters
        placeholders = ", ".join("?" for _ in pending)
        cursor = await db.execute(
            "SELECT job_id, result_json FROM results"
            f" WHERE job_id IN ({placeholders}) AND COALESCE(denorm_version, 0) < ?",
            (*pending, _RESULTS_DENORM_VERSION),
        )
        for row in await cursor.fetchall():
            submitters[row["job_id"]] = _derived_columns(row)["submitted_by"]
    return submitters


def _derived_columns(row: aiosqlite.Row) -> dict[str, Any]:
    """Derive the denormalized columns from a row's own inline payload.

    The upgrade window's reader: a row an older build wrote (or rewrote) still has
    ``''`` in those columns until ``backfill_results_denorm`` reaches it, so the
    payload is the only truthful answer. Lenient, so a damaged payload reads as
    empty columns instead of failing the caller.
    """
    payload = parse_result_json_lenient(row["result_json"], job_id=row["job_id"])
    return dict(
        zip(_DENORM_COLUMNS, _extract_denormalized_fields(payload), strict=True)
    )


def _find_failure_by_uuid_in_failures(
    failures: list[dict[str, Any]], failure_uuid: str
) -> dict[str, Any] | None:
    """Search a flat list of failure dicts for a matching UUID."""
    for f in failures:
        if not isinstance(f, dict):
            continue
        if f.get("id") == failure_uuid:
            return f
    return None


def _find_failure_by_uuid_in_children(
    children: list[dict[str, Any]], failure_uuid: str
) -> tuple[dict[str, Any] | None, str, int]:
    """Recursively search child job analyses for a failure with matching UUID.

    Returns:
        (failure_dict, child_job_name, child_build_number) or (None, "", 0).
    """
    for child in children:
        if not isinstance(child, dict):
            continue
        # Check direct failures of this child
        found = _find_failure_by_uuid_in_failures(
            child.get("failures", []), failure_uuid
        )
        if found is not None:
            return found, child.get("job_name", ""), child.get("build_number", 0)
        # Recurse into nested children
        found, cjn, cbn = _find_failure_by_uuid_in_children(
            child.get("failed_children", []), failure_uuid
        )
        if found is not None:
            return found, cjn, cbn
    return None, "", 0


# Failure-UUID prefilter. ``failure_ids`` is the derived column, and the second
# branch is the upgrade window: a row the background denorm sweep has not reached
# still holds its payload inline with ``''`` in that column, so the UUID is looked
# for in that text instead. Only TEXT is searched there -- a frame is never read by
# SQL, the same rule as ``_FH_BUILD_ID_CANDIDATES_CTE``.
_FIND_FAILURE_BY_UUID_SQL = "SELECT job_id, result_json FROM results WHERE INSTR(failure_ids, :uuid) > 0 OR (COALESCE(denorm_version, 0) < :denorm_version AND typeof(result_json) = 'text' AND INSTR(result_json, :uuid) > 0)"


async def find_failure_by_uuid(
    failure_uuid: str,
) -> dict[str, Any] | None:
    """Search all stored results for a failure with the given UUID.

    Uses SQLite ``INSTR`` on the derived ``failure_ids`` column -- and, for a row
    the denorm sweep has not reached yet, on its inline payload text -- to
    pre-filter rows that *might* contain the UUID (a compressed payload cannot be
    scanned), then verifies in Python.

    Returns:
        Dict with ``job_id``, ``failure``, ``child_job_name``,
        ``child_build_number``, or ``None`` if not found.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            _FIND_FAILURE_BY_UUID_SQL,
            {"uuid": failure_uuid, "denorm_version": _RESULTS_DENORM_VERSION},
        )
        async for row in cursor:
            result_data = parse_result_json_lenient(
                row["result_json"], job_id=row["job_id"]
            )
            if not result_data:
                continue
            # Search top-level failures
            found = _find_failure_by_uuid_in_failures(
                result_data.get("failures", []), failure_uuid
            )
            if found is not None:
                return {
                    "job_id": row["job_id"],
                    "failure": found,
                    "child_job_name": "",
                    "child_build_number": 0,
                }
            # Search child job analyses
            found, cjn, cbn = _find_failure_by_uuid_in_children(
                result_data.get("child_job_analyses", []), failure_uuid
            )
            if found is not None:
                return {
                    "job_id": row["job_id"],
                    "failure": found,
                    "child_job_name": cjn,
                    "child_build_number": cbn,
                }
    return None


async def list_results(
    limit: int = 50, *, analysis_state: str = ""
) -> list[dict[str, Any]]:
    """List recent analysis results.

    Args:
        limit: Maximum number of results to return.
        analysis_state: Optional ``submitted`` / ``analyzed`` filter.

    Returns:
        List of result summary dictionaries.
    """
    conditions: list[str] = []
    params: list[Any] = []
    clause, extra = _analysis_state_filter_sql(analysis_state, column="analysis_state")
    if clause:
        conditions.append(clause)
        params.extend(extra)
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    params.append(limit)
    async with _connect_db() as db:
        cursor = await db.execute(
            f"""
            SELECT job_id, build_url, status, created_at,
                   COALESCE(analysis_state, 'analyzed') AS analysis_state
            FROM results
            {where}
            ORDER BY created_at DESC
            LIMIT ?
            """,
            params,
        )
        rows = await cursor.fetchall()
        return [with_build_url_aliases(dict(row)) for row in rows]


def _iter_child_analyses(
    result_data: dict[str, Any] | None,
) -> Iterator[dict[str, Any]]:
    """Yield every nested child analysis dict depth-first (``child_job_analyses`` -> ``failed_children``)."""
    if not isinstance(result_data, dict):
        return

    def _walk(children: Any) -> Iterator[dict[str, Any]]:
        for child in children if isinstance(children, list) else []:
            if not isinstance(child, dict):
                continue
            yield child
            yield from _walk(child.get("failed_children"))

    yield from _walk(result_data.get("child_job_analyses"))


def _extract_child_job_names(result_data: dict[str, Any] | None) -> list[str]:
    """Return sorted unique non-empty child job names from *result_data*."""
    return sorted(
        {
            name
            for child in _iter_child_analyses(result_data)
            if (name := str(child.get("job_name") or "").strip())
        }
    )


async def _replace_result_child_jobs(
    db: aiosqlite.Connection,
    job_id: str,
    child_names: Sequence[str],
) -> None:
    """Replace the ``result_child_jobs`` mapping rows for *job_id*."""
    await db.execute("DELETE FROM result_child_jobs WHERE job_id = ?", (job_id,))
    if child_names:
        await db.executemany(
            "INSERT OR IGNORE INTO result_child_jobs (job_id, child_job_name)"
            " VALUES (?, ?)",
            [(job_id, name) for name in child_names],
        )


async def _sync_result_child_jobs(
    db: aiosqlite.Connection,
    job_id: str,
    result: dict[str, Any] | None,
    *,
    mark_synced: bool | None = None,
) -> None:
    """Keep ``result_child_jobs`` in sync with *result*'s ``child_job_analyses``.

    When *result* is provided, replaces ``result_child_jobs`` for *job_id* and
    updates ``results.child_jobs_synced`` (``1`` when *mark_synced* is ``True``,
    ``0`` when ``False``, or derived from ``status = 'completed'`` when
    ``None``). When *result* is ``None`` and *mark_synced* is ``False``
    (transitioning out of ``completed`` without a payload), resets
    ``child_jobs_synced = 0`` so an older mixed-version writer that later
    completes the row will still be picked up by the background sweep.
    """
    if result is None:
        if mark_synced is False:
            await db.execute(
                "UPDATE results SET child_jobs_synced = 0 WHERE job_id = ?",
                (job_id,),
            )
        return
    await _replace_result_child_jobs(db, job_id, _extract_child_job_names(result))
    if mark_synced is None:
        await db.execute(
            "UPDATE results"
            " SET child_jobs_synced = CASE WHEN status = 'completed' THEN 1 ELSE 0 END"
            " WHERE job_id = ?",
            (job_id,),
        )
    else:
        await db.execute(
            "UPDATE results SET child_jobs_synced = ? WHERE job_id = ?",
            (1 if mark_synced else 0, job_id),
        )


def _iter_all_failures(
    result_data: dict[str, Any],
) -> Iterator[tuple[Any, str, int]]:
    """Yield every failure with the child scope it is stored under.

    Top-level failures first (scope ``""``/``0``), then ``child_job_analyses``
    depth-first through ``failed_children``. Items are yielded as stored —
    callers type-check. The scope is what a review override resolves against.
    """
    if not isinstance(result_data, dict):
        return

    top_failures = result_data.get("failures")
    if isinstance(top_failures, list):
        for failure in top_failures:
            yield failure, "", 0

    for child in _iter_child_analyses(result_data):
        child_job = str(child.get("job_name") or "")
        child_build = child.get("build_number") or 0
        child_failures = child.get("failures")
        if isinstance(child_failures, list):
            for failure in child_failures:
                yield failure, child_job, child_build


def count_all_failures(result_data: dict[str, Any]) -> int:
    """Count all failures including those in nested child job analyses.

    Walks the top-level ``failures`` list, then recursively counts failures in
    ``child_job_analyses`` (top-level key) and ``failed_children`` (nested key
    inside each child).

    Args:
        result_data: Parsed result dictionary from result_json.

    Returns:
        Total number of failures across all levels.
    """
    return sum(1 for _ in _iter_all_failures(result_data))


def effective_override(
    overrides: Mapping[tuple[str, str, int], str] | None,
    test_name: str,
    child_job_name: str,
    child_build_number: int,
) -> str:
    """Return the reviewer override that applies to a failure, or ``""``.

    The exact ``(test, child, build)`` key wins. A build-0 key means "any
    build" of that child, the way the SQL scoping reads it
    (``child_build_number = 0 OR child_build_number = <build>``), so it also
    clears a failure stored under a concrete build when no row was fanned out
    to it. Both the listing count and the report resolve overrides through
    here, so the two answers cannot disagree.
    """
    if not overrides:
        return ""
    override = overrides.get((test_name, child_job_name, child_build_number))
    if not override and child_build_number:
        override = overrides.get((test_name, child_job_name, 0))
    return str(override).strip() if override else ""


def _effective_classification(
    failure: dict[str, Any],
    child_job_name: str,
    child_build_number: int,
    overrides: Mapping[tuple[str, str, int], str] | None,
) -> str:
    """Return the classification a reviewer sees: the override wins over stored.

    Legacy results stored the analysis as plain text, which carries no
    classification at all.
    """
    override = effective_override(
        overrides,
        str(failure.get("test_name") or ""),
        child_job_name,
        child_build_number,
    )
    if override:
        return override
    analysis = failure.get("analysis")
    stored = analysis.get("classification") if isinstance(analysis, dict) else ""
    return str(stored or "").strip()


def incomplete_failures(
    result_data: dict[str, Any],
    overrides: Mapping[tuple[str, str, int], str] | None = None,
    *,
    analysis_state: str | None = None,
) -> list[str]:
    """Return test names of failures whose effective classification is empty.

    Incompleteness is defined on the *effective* classification, so a reviewer
    override that classifies a failure clears it. ``analysis_error`` is only
    the explanatory text for why there is no analysis — never the trigger.
    The count is ``len()`` of this list — callers must not re-implement the
    predicate.

    A job whose analysis never ran (``analysis_state == 'submitted'``) is never
    incomplete: its failures carry empty classifications because the model was
    not asked yet, not because it returned nothing. Only a ran analysis can be
    incomplete.

    Args:
        result_data: Parsed result dictionary from result_json.
        overrides: Map of ``(test_name, child_job_name, child_build_number)`` to
            the reviewer's classification, as stored by
            :func:`get_all_effective_classifications`. Omit when the caller
            already applied them to ``result_data``.
        analysis_state: Analysis state to gate on. Defaults to the state stored
            in ``result_data``; pass the ``results.analysis_state`` column when
            the caller has it, so the count can never disagree with the row.

    Returns:
        Test names across ``failures``, ``child_job_analyses`` and nested
        ``failed_children``.
    """
    if analysis_state is None:
        analysis_state = result_data.get("analysis_state")
    if _coerce_analysis_state(analysis_state) != ANALYSIS_STATE_ANALYZED:
        return []
    names: list[str] = []
    for failure, child_job, child_build in _iter_all_failures(result_data):
        if not isinstance(failure, dict):
            continue
        if _effective_classification(failure, child_job, child_build, overrides):
            continue
        names.append(str(failure.get("test_name", "")))
    return names


def _resolve_history_build_fields(result_data: dict[str, Any]) -> tuple[str, int]:
    """Extract build_id and build_number for failure_history rows."""
    build_id = str(result_data.get("build_id") or "")
    request_params = result_data.get("request_params") or {}
    if not build_id and isinstance(request_params, dict):
        build_id = str(request_params.get("build_id") or "")

    raw_bn = result_data.get("build_number", 0)
    if isinstance(raw_bn, str):
        if not build_id and raw_bn.isdigit():
            build_id = raw_bn
        build_number = _coerce_sqlite_build_number(raw_bn)
    else:
        build_number = _coerce_sqlite_build_number(raw_bn)
        if not build_id and build_number > 0:
            build_id = str(build_number)

    return build_id, build_number


def _coerce_sqlite_nonneg_int(value: object) -> int:
    """Coerce a non-negative integer to SQLite INTEGER range, else return 0."""
    if isinstance(value, str):
        if not value.isdigit():
            return 0
        try:
            number = int(value)
        except ValueError:
            return 0
    elif type(value) is int:
        number = value
    elif value is None:
        return 0
    else:
        return 0

    if number < 0 or number > SQLITE_INT_MAX:
        return 0
    return number


_coerce_sqlite_build_number = _coerce_sqlite_nonneg_int


def _failure_to_history_row(
    failure: dict[str, Any],
    job_id: str,
    job_name: str,
    build_number: int,
    build_id: str = "",
    child_job_name: str = "",
    child_build_number: int = 0,
    analyzed_at: str = "",
) -> tuple[Any, ...]:
    """Convert a single failure dict to a failure_history row tuple.

    Args:
        analyzed_at: Timestamp for when the job was originally analyzed.
            If empty, the DB column default (CURRENT_TIMESTAMP) is used.
    """
    analysis = failure.get("analysis", {})
    classification = (
        "" if isinstance(analysis, str) else analysis.get("classification", "")
    )
    pattern = "" if isinstance(analysis, str) else analysis.get("pattern", "")
    return (
        job_id,
        job_name,
        build_number,
        build_id,
        failure.get("test_name", ""),
        failure_error_text(failure),
        failure.get("error_signature", ""),
        failure.get("error_signature_v2") or None,
        classification,
        pattern,
        child_job_name,
        child_build_number,
        analyzed_at,
    )


def _extract_failures_for_history(
    result_data: dict[str, Any],
    job_id: str,
    job_name: str,
    build_number: int,
    build_id: str = "",
    analyzed_at: str = "",
) -> list[tuple[Any, ...]]:
    """Extract all failures from result_data into flat tuples for insertion.

    Walks top-level failures and recursively walks child_job_analyses
    and nested failed_children, using the same traversal as
    count_all_failures().

    Args:
        result_data: Parsed result dictionary from result_json.
        job_id: The job identifier.
        job_name: Top-level job name.
        build_number: Top-level build number.
        analyzed_at: Original analysis timestamp from results.created_at.
            Used during backfill to preserve historical chronology.

    Returns:
        One tuple per failure, in ``_FAILURE_HISTORY_COLUMNS`` order -- that
        constant is the single source of the column names and their order, so
        this docstring does not restate them a third time.
    """
    rows: list[tuple[Any, ...]] = []

    # Top-level failures (no child context)
    for f in result_data.get("failures", []):
        rows.append(
            _failure_to_history_row(
                f, job_id, job_name, build_number, build_id, analyzed_at=analyzed_at
            )
        )

    # Child job analyses (recursive)
    for child in result_data.get("child_job_analyses", []):
        _extract_child_failures_for_history(
            child,
            job_id,
            job_name,
            build_number,
            rows,
            build_id,
            analyzed_at=analyzed_at,
        )

    return rows


def _extract_child_failures_for_history(
    child: dict[str, Any],
    job_id: str,
    job_name: str,
    build_number: int,
    rows: list[tuple[Any, ...]],
    build_id: str = "",
    analyzed_at: str = "",
) -> None:
    """Recursively extract failures from a child job analysis dict.

    Args:
        child: A single child job analysis dictionary.
        job_id: The top-level job identifier.
        job_name: Top-level job name.
        build_number: Top-level build number.
        rows: Accumulator list for insertion tuples.
        analyzed_at: Original analysis timestamp for historical chronology.
    """
    child_job = child.get("job_name", "")
    child_build = child.get("build_number", 0)

    for f in child.get("failures", []):
        rows.append(
            _failure_to_history_row(
                f,
                job_id,
                job_name,
                build_number,
                build_id,
                child_job,
                child_build,
                analyzed_at=analyzed_at,
            )
        )

    for nested in child.get("failed_children", []):
        _extract_child_failures_for_history(
            nested,
            job_id,
            job_name,
            build_number,
            rows,
            build_id,
            analyzed_at=analyzed_at,
        )


def _row_message(row: Any) -> str:
    """Return the error text a row stores, whichever column it keeps it in.

    ``failure_history`` calls it ``error_message``; a FailureAnalysis dict calls
    it ``error``. A trace-only failure has neither worth comparing -- its
    message is empty and the trace carries everything -- and the history copy
    stores that trace *as* ``error_message`` (see :func:`failure_error_text`).
    Falling through to ``stack_trace`` is what lets the two sides hash the same
    text instead of one hashing a message the other never had.
    """
    return (
        _signature_field(row, "error_message")
        or _signature_field(row, "error")
        or _signature_field(row, "stack_trace")
    )


def _message_signature(row: Any) -> str:
    """Hash *row*'s error message alone under the current (v2) rules.

    For :func:`previous_analysis_matches` only -- it is the whole point of that
    function and of nothing else. The message is normalized under the SAME
    rules the run's own grouping already accepts as identity, never the raw
    text. The stack trace is not stored on history rows, so both sides are
    hashed with an empty one: the comparison is message against message, never
    message against hash, and it cannot tell two traces apart.
    """
    message = _row_message(row)
    if not message:
        return ""
    # Imported here: engine.core imports storage at module level.
    from rootcoz.engine.core import compute_signature

    return compute_signature(message, "")


def previous_analysis_matches(previous: Any, failure: Any) -> bool:
    """Whether a :func:`find_matching_previous_analysis` row is *failure* again.

    :func:`signatures_match` first -- the universal rule, and the one that
    settles it whenever it can. Only then does the wider rule run, and only for
    a history row written before the v2 rules: that row has no v2 hash to meet a
    later run on, so when its only difference is header/pointer noise the frozen
    anchor moved and the message is the comparison left. That covers the one
    case the union cannot.

    A row that *does* carry a v2 hash was already compared under the current
    rules one line above and disagreed, so it never reaches the fallback. That
    guard is load-bearing, not defensive: without it the message-only hash --
    which cannot tell two stack traces apart, because history rows store none --
    would report a real mismatch as a match, and the auto-review caller in
    ``main.py`` would mark a new failure reviewed against a different defect.

    ponytail: the fallback ignores the stack trace (history rows do not store
    one), so on message alone 80 distinct legacy signatures collapse to 69
    (1.16x), worst case 4 into 1. Drop it if a column ever makes the stack
    comparable again.
    """
    if signatures_match(previous, failure):
        return True
    if _signature_field(previous, "error_signature_v2"):
        return False
    left_message = _message_signature(previous)
    return bool(left_message) and left_message == _message_signature(failure)


def _record_bucket_entry[K](
    mapping: dict[K, tuple[set[str], bool]],
    key: K,
    eff_v2: str,
    changed: bool,
) -> None:
    existing = mapping.get(key)
    if existing is None:
        mapping[key] = ({eff_v2}, changed)
    else:
        existing[0].add(eff_v2)
        if changed and not existing[1]:
            mapping[key] = (existing[0], True)


@dataclass(slots=True)
class _HistoricalBucket:
    """Pre-indexed effective v2 hashes for one ``(test_name, child_job_name)`` bucket."""

    by_build_v2_anchor: dict[tuple[int, str, str], tuple[set[str], bool]] = (
        dataclass_field(default_factory=dict)
    )
    by_build_v2: dict[tuple[int, str], tuple[set[str], bool]] = dataclass_field(
        default_factory=dict
    )
    by_v2_anchor: dict[tuple[str, str], tuple[set[str], bool]] = dataclass_field(
        default_factory=dict
    )
    by_v2: dict[str, tuple[set[str], bool]] = dataclass_field(default_factory=dict)
    by_build_all: dict[int, tuple[set[str], bool]] = dataclass_field(
        default_factory=dict
    )
    all_effective: set[str] = dataclass_field(default_factory=set)
    any_changed: bool = False

    def add(
        self, build: int, stored_v2: str, anchor: str, eff_v2: str, changed: bool
    ) -> None:
        self.all_effective.add(eff_v2)
        if changed:
            self.any_changed = True
        _record_bucket_entry(
            self.by_build_v2_anchor, (build, stored_v2, anchor), eff_v2, changed
        )
        _record_bucket_entry(self.by_build_v2, (build, stored_v2), eff_v2, changed)
        _record_bucket_entry(self.by_v2_anchor, (stored_v2, anchor), eff_v2, changed)
        _record_bucket_entry(self.by_v2, stored_v2, eff_v2, changed)
        _record_bucket_entry(self.by_build_all, build, eff_v2, changed)


HistoricalFailureIndex = dict[tuple[str, str], _HistoricalBucket]
# Cap per-pass historical index caches (auto-review and carry-forward) so a
# wide rerun mismatching many distinct prior builds keeps O(1) memory even
# under max_concurrent_analyses while still reusing hot shared pipeline jobs.
_HISTORICAL_CACHE_MAX_JOBS = 16


def _row_child_build_number(row: Any) -> int:
    """Read ``child_build_number`` from a dict, sqlite3/aiosqlite Row, or model."""
    if isinstance(row, dict):
        value = row.get("child_build_number", 0)
    elif hasattr(row, "keys"):
        try:
            value = row["child_build_number"]
        except IndexError, KeyError:
            value = 0
    else:
        value = getattr(row, "child_build_number", 0)
    return _coerce_sqlite_build_number(value)


def _decode_and_index_historical_failures(
    raw_result_json: bytes | bytearray | str | None,
    job_id: str,
) -> HistoricalFailureIndex | None:
    """Decode *raw_result_json*, compute each entry's effective v2 hash once, and index by scope.

    Runs off the event loop via ``asyncio.to_thread`` so decoding, regex
    normalization, and SHA-256 hashing happen at most once per stored payload
    entry and never block concurrent requests.
    """
    result_data = parse_result_json_lenient(raw_result_json, job_id=job_id)
    if not result_data:
        return None

    from rootcoz.engine.core import compute_pre_slash_signature, compute_signature

    indexed: HistoricalFailureIndex = {}
    for failure, f_child_job, f_child_build in _iter_all_failures(result_data):
        if not isinstance(failure, dict):
            continue
        tname = failure.get("test_name")
        if not isinstance(tname, str) or not tname:
            continue
        f_v2 = _signature_field(failure, "error_signature_v2")
        if not f_v2:
            continue
        f_anchor = _signature_field(failure, "error_signature")
        f_build = _coerce_sqlite_build_number(f_child_build)

        err = failure.get("error")
        trace = failure.get("stack_trace")
        err_str = err if isinstance(err, str) else ""
        trace_str = trace if isinstance(trace, str) else ""
        eff_v2 = f_v2
        changed = False
        # No rule before _SLASH_TIMESTAMP_PATTERN introduces '/', so skipping
        # slash-free inputs is sound even across rule interactions.
        if "/" in err_str or "/" in trace_str:
            new_v2 = compute_signature(err_str, trace_str)
            if new_v2 != f_v2 and f_v2 == compute_pre_slash_signature(
                err_str, trace_str
            ):
                eff_v2 = new_v2
                changed = True

        bucket = indexed.get((tname, f_child_job))
        if bucket is None:
            bucket = _HistoricalBucket()
            indexed[(tname, f_child_job)] = bucket
        bucket.add(f_build, f_v2, f_anchor, eff_v2, changed)
    return indexed


async def resolve_historical_v2_signatures(
    job_id: str,
    test_name: str,
    *,
    child_job_name: str = "",
    child_build_number: int = 0,
    stored_sigs: Sequence[Any] = (),
    db: aiosqlite.Connection | None = None,
    result_cache: dict[str, HistoricalFailureIndex | None] | None = None,
) -> list[str]:
    """Recompute the current-rules v2 hash on demand for a pre-#799 v2 candidate.

    Reads, hashes, and indexes the candidate job's stored ``results.result_json``
    once off the event loop (cached per ``job_id`` for O(1) lookups) without
    rewriting any stored rows.

    Returns ``[new_v2]`` only when:
    - Every supplied candidate signature source resolves to the same single
      effective current v2 hash for its exact build and anchor (missing builds,
      anchorless entries when an anchor is expected, or unchanged siblings veto
      partial wildcard matches so ambiguous overrides fail closed), and
    - At least one matched entry genuinely changed from its pre-#799 v2 hash
      under the slash-timestamp rule.
    """
    if not job_id or not test_name:
        return []
    sigs = list(stored_sigs)
    if sigs and not all(_signature_field(s, "error_signature_v2") for s in sigs):
        return []

    if result_cache is not None and job_id in result_cache:
        indexed = result_cache.pop(job_id)
        result_cache[job_id] = indexed
    else:
        if db is not None:
            cursor = await db.execute(
                "SELECT result_json FROM results WHERE job_id = ?", (job_id,)
            )
            row = await cursor.fetchone()
        else:
            async with _connect_db() as conn:
                cursor = await conn.execute(
                    "SELECT result_json FROM results WHERE job_id = ?", (job_id,)
                )
                row = await cursor.fetchone()
        raw_json = row["result_json"] if row else None
        indexed = (
            await asyncio.to_thread(
                _decode_and_index_historical_failures, raw_json, job_id
            )
            if raw_json is not None
            else None
        )
        if result_cache is not None:
            while len(result_cache) >= _HISTORICAL_CACHE_MAX_JOBS:
                result_cache.pop(next(iter(result_cache)))
            result_cache[job_id] = indexed

    if not indexed:
        return []

    bucket = indexed.get((test_name, child_job_name))
    if bucket is None:
        return []

    effective_v2s: set[str] = set()
    any_changed = False

    if sigs:
        seen_sources: set[tuple[int, str, str]] = set()
        for src in sigs:
            src_v2 = _signature_field(src, "error_signature_v2")
            src_anchor = _signature_field(src, "error_signature")
            if not child_job_name:
                req_build = 0
                exact_build = True
            else:
                src_build = _row_child_build_number(src)
                req_build = src_build if src_build > 0 else child_build_number
                exact_build = req_build > 0
            source_key = (req_build if exact_build else -1, src_v2, src_anchor)
            if source_key in seen_sources:
                continue
            seen_sources.add(source_key)

            if exact_build and src_anchor:
                hit = bucket.by_build_v2_anchor.get((req_build, src_v2, src_anchor))
            elif exact_build:
                hit = bucket.by_build_v2.get((req_build, src_v2))
            elif src_anchor:
                hit = bucket.by_v2_anchor.get((src_v2, src_anchor))
            else:
                hit = bucket.by_v2.get(src_v2)

            if hit is None:
                # Preserve the stored v2 so a missing build or anchor mismatch
                # vetoes a partial wildcard match instead of being ignored.
                effective_v2s.add(src_v2)
            else:
                effective_v2s.update(hit[0])
                any_changed = any_changed or hit[1]
    elif not child_job_name:
        hit = bucket.by_build_all.get(0)
        if hit is not None:
            effective_v2s.update(hit[0])
            any_changed = hit[1]
    elif child_build_number > 0:
        hit = bucket.by_build_all.get(child_build_number)
        if hit is not None:
            effective_v2s.update(hit[0])
            any_changed = hit[1]
    else:
        effective_v2s.update(bucket.all_effective)
        any_changed = bucket.any_changed

    if len(effective_v2s) != 1 or not any_changed:
        return []
    return [next(iter(effective_v2s))]


async def previous_analysis_matches_async(
    previous: Any,
    failure: Any,
    *,
    test_name: str,
    child_job_name: str = "",
    result_cache: dict[str, HistoricalFailureIndex | None] | None = None,
) -> bool:
    """Async counterpart to :func:`previous_analysis_matches` with on-demand v2 refresh.

    Fast-paths through :func:`previous_analysis_matches` (zero extra DB reads
    whenever stored hashes match or a pre-v2 row matches via message fallback).
    Only when *previous* carries a v2 hash that disagreed with *failure* does it
    check *previous*'s own stored payload for a pre-#799 slash-timestamp hash.
    """
    if previous_analysis_matches(previous, failure):
        return True
    if not _signature_field(previous, "error_signature_v2"):
        return False
    if not _signature_field(failure, "error_signature_v2"):
        return False
    prev_job_id = _signature_field(previous, "job_id")
    prev_child_job = _signature_field(previous, "child_job_name") or child_job_name
    raw_build = (
        previous.get("child_build_number", 0)
        if isinstance(previous, dict)
        else getattr(previous, "child_build_number", 0)
    )
    recomputed = await resolve_historical_v2_signatures(
        prev_job_id,
        test_name,
        child_job_name=prev_child_job,
        child_build_number=_coerce_sqlite_build_number(raw_build),
        stored_sigs=(previous,),
        result_cache=result_cache,
    )
    return any(
        signatures_match({"error_signature_v2": sig}, failure) for sig in recomputed
    )


async def find_matching_previous_analysis(
    job_name: str,
    test_name: str,
    current_job_id: str,
    child_job_name: str = "",
) -> dict[str, Any] | None:
    """Find the most recent human-reviewed previous analysis of the same test.

    Searches failure_history for a row with the same job_name and test_name
    from a different (previous) job_id that has been reviewed by a human
    (not auto-reviewed by rootcoz-ai). When child_job_name is provided,
    results are scoped to the same child job context to avoid cross-child
    matches for tests with the same name.

    Only failures with a corresponding human review in failure_reviews
    (reviewed=1, username != rootcoz-ai and not empty) are considered,
    ensuring auto-review chains don't propagate without human validation.
    Legacy review rows migrated with username='' are also excluded.

    Returns the most recent match ordered by analyzed_at descending,
    with id as tiebreaker for deterministic results.

    Args:
        job_name: Jenkins job name to match.
        test_name: Fully qualified test name to match.
        current_job_id: Current job ID to exclude from results.
        child_job_name: Child job name to scope the search (empty for
            top-level failures).

    Returns:
        Dict with previous failure_history row data if found, None otherwise.
        Includes keys: job_id, build_number, build_id, error_signature,
        error_signature_v2, error_message, classification, pattern, analyzed_at.
        Compare the pair with :func:`previous_analysis_matches`, never field by
        field -- error_message is read so that comparison can normalize the
        message of a row stored before the v2 rules.
    """
    async with _connect_db() as db:
        # Find the most recent failure_history row for the same job+test
        # (excluding the current job) that a HUMAN has reviewed.
        # The EXISTS subquery ensures auto-review only chains from
        # human-validated reviews — not from other auto-reviews
        # (username = AI_SYSTEM_USERNAME) or legacy rows with blank
        # usernames (migrated before the username column existed).
        # child_build_number matching: fr.child_build_number=0 acts as a
        # wildcard (matches any fh.child_build_number), consistent with
        # the API model where child_build_number=0 means "not specified".
        cursor = await db.execute(
            "SELECT fh.job_id, fh.build_number, fh.build_id, fh.error_signature, "
            "fh.error_signature_v2, fh.error_message, "
            "fh.classification, fh.pattern, fh.analyzed_at, "
            "fh.child_job_name, fh.child_build_number "
            "FROM failure_history fh "
            "WHERE fh.job_name = ? AND fh.test_name = ? AND fh.job_id != ? "
            "AND fh.child_job_name = ? "
            "AND EXISTS ("
            "  SELECT 1 FROM failure_reviews fr "
            "  WHERE fr.job_id = fh.job_id "
            "  AND fr.test_name = fh.test_name "
            "  AND fr.child_job_name = fh.child_job_name "
            "  AND (fr.child_build_number = fh.child_build_number "
            "       OR fr.child_build_number = 0) "
            "  AND fr.reviewed = 1 "
            "  AND fr.username != ? AND fr.username != ''"
            ") "
            "ORDER BY fh.analyzed_at DESC, fh.id DESC LIMIT 1",
            (job_name, test_name, current_job_id, child_job_name, AI_SYSTEM_USERNAME),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return dict(row)


# failure_history columns in the order populate_failure_history inserts them:
# the single source behind both INSERTs, the guard's SELECT and its projection
# of the payload's rows.
_FAILURE_HISTORY_COLUMNS = (
    "job_id",
    "job_name",
    "build_number",
    "build_id",
    "test_name",
    "error_message",
    "error_signature",
    "error_signature_v2",
    "classification",
    "pattern",
    "child_job_name",
    "child_build_number",
    "analyzed_at",
)
# Compared columns: every column the writer sets, minus job_id (the WHERE filter)
# and analyzed_at (a format-ambiguous timestamp -- see the restore-AI migration).
_HISTORY_COMPARED_COLUMNS = tuple(
    column
    for column in _FAILURE_HISTORY_COLUMNS
    if column not in ("job_id", "analyzed_at")
)
# The pattern-axis backfill's "no pattern yet" default: one *named member* of
# PatternLiteral (its derived tuple is PATTERN_CLASSIFICATIONS), not a new
# vocabulary.  The pattern-axis step 3 binds this, and the guard normalises it,
# so the value the axis writes and the value the guard treats as empty cannot
# drift apart.  The assertion keeps it a member of the model's literal.
_PATTERN_UNSET_MARKER = "NEW"
assert _PATTERN_UNSET_MARKER in PATTERN_CLASSIFICATIONS


def _history_rows_for_result(
    job_id: str, result_data: dict[str, Any], analyzed_at: str = ""
) -> list[tuple[Any, ...]]:
    """The failure_history rows a payload produces (single source: writer + guard)."""
    job_name = result_data.get("job_name", "")
    build_id, build_number = _resolve_history_build_fields(result_data)
    return _extract_failures_for_history(
        result_data, job_id, job_name, build_number, build_id, analyzed_at=analyzed_at
    )


def _history_row_values(row: dict[str, Any]) -> tuple[str, ...]:
    """One row as comparable text, in ``_HISTORY_COMPARED_COLUMNS`` order.

    Text only, with **no** numeric coercion: the writer stores the payload's own
    values and SQLite hands a TEXT value back unchanged even from an INTEGER
    column, so a stored ``'n/a'`` already equals a payload ``'n/a'``.  Not
    coercing keeps the comparison honest: a payload ``0`` against a legacy stored
    ``'n/a'`` reports a difference and the repair rewrites the row -- the safe
    direction, and the same write the unconditional pass performed.

    ``pattern`` is normalised on both sides for the two shapes the pattern axis
    writes while its own gate is unapplied, and only for those:

    * ``''`` and ``NEW`` mean "nothing assigned yet" **while the row carries a
      classification** -- ``NEW`` is the engine's default for a fresh analysis
      and what step 3 of the pattern-axis backfill writes.  For an unclassified
      row ``NEW`` is *not* a synonym for "unset", so ``''`` against ``NEW``
      stays a difference and the repair keeps correcting it.
    * a ``pattern`` equal to the row's own classification when that
      classification is one of ``_PATTERN_AS_CLASSIFICATION`` -- the *same* set
      step 1 of that migration copies into ``pattern`` on every boot while its
      gate is unapplied, so without this rule exactly those rows would be
      rewritten on every boot.
    """
    classification = str(row["classification"] or "")
    classified = classification != ""
    pattern_label = classification in _PATTERN_AS_CLASSIFICATION
    values: list[str] = []
    for column in _HISTORY_COMPARED_COLUMNS:
        value = row[column]
        if column == "pattern":
            pattern = str(value or "")
            # Two shapes the pattern axis writes while its own gate is
            # unapplied; each still reports a difference in its other direction.
            unset = classified and pattern in ("", _PATTERN_UNSET_MARKER)
            own_label = pattern_label and pattern == classification
            values.append("" if unset or own_label else pattern)
        else:
            values.append(str(value or ""))
    return tuple(values)


async def _history_disagrees_with_payload(
    job_id: str, result_data: dict[str, Any]
) -> bool:
    """True when a restore would write any compared column differently.

    Compared as multisets of whole rows, not paired by test name: the table has
    no unique index on (job_id, test_name, child scope) and the writer inserts
    every payload entry verbatim, so pairing by identity would compare a row
    against the wrong counterpart on a duplicate and report a difference on
    every boot.
    """
    expected = sorted(
        _history_row_values(dict(zip(_FAILURE_HISTORY_COLUMNS, row, strict=True)))
        for row in _history_rows_for_result(job_id, result_data)
    )
    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT {', '.join(_HISTORY_COMPARED_COLUMNS)} "
            "FROM failure_history WHERE job_id = ?",
            (job_id,),
        )
        stored = sorted(
            _history_row_values(dict(row)) for row in await cursor.fetchall()
        )
    return stored != expected


async def _replace_failure_history_rows(
    db: aiosqlite.Connection,
    job_id: str,
    rows: list[tuple[Any, ...]],
    *,
    analyzed_at: str = "",
) -> int:
    """Replace ``failure_history`` rows for *job_id* inside an active transaction."""
    await db.execute(
        "DELETE FROM failure_history WHERE job_id = ?",
        (job_id,),
    )
    if not rows:
        return 0
    # Use analyzed_at when provided (backfill), otherwise let the DB default
    # apply. analyzed_at is last in the column list, so the sliced columns
    # pair with row[:-1] below.
    columns = _FAILURE_HISTORY_COLUMNS if analyzed_at else _FAILURE_HISTORY_COLUMNS[:-1]
    await db.executemany(
        f"INSERT INTO failure_history ({', '.join(columns)}) "
        f"VALUES ({', '.join(['?'] * len(columns))})",
        rows if analyzed_at else [row[:-1] for row in rows],
    )
    return len(rows)


async def populate_failure_history(
    job_id: str, result_data: dict[str, Any], analyzed_at: str = ""
) -> None:
    """Populate failure_history from a completed analysis result.

    Extracts all failures (top-level and nested children) and inserts them
    into the failure_history table, replacing any rows this job already has
    (a re-analysis is meant to rewrite every row).  It does not skip existing
    rows; the startup restore is what decides whether a rewrite is needed.

    Args:
        job_id: Unique identifier for the analysis job.
        result_data: Parsed result dictionary from result_json.
        analyzed_at: Original analysis timestamp (results.created_at).
            Used during backfill to preserve historical chronology.
            If empty, the DB default (CURRENT_TIMESTAMP) is used.
    """
    logger.debug(f"populate_failure_history: job_id={job_id}")
    rows = _history_rows_for_result(job_id, result_data, analyzed_at=analyzed_at)
    async with _connect_db() as db:
        inserted = await _replace_failure_history_rows(
            db, job_id, rows, analyzed_at=analyzed_at
        )
        await db.commit()
    if not inserted:
        logger.debug(
            f"populate_failure_history: job_id={job_id}, no failures to insert"
        )
    else:
        logger.info(
            f"Populated failure_history with {inserted} rows for job_id={job_id}"
        )


async def add_tracked_in_link(
    job_id: str,
    test_name: str,
    url: str,
    tracked_type: str,
    *,
    child_job_name: str = "",
    child_build_number: int = 0,
    tracked_by: str = "",
) -> int:
    """Add a tracked-in link for a failure.

    Args:
        job_id: Analysis job ID.
        test_name: Full test name.
        url: Tracking issue URL.
        tracked_type: Tracker type ('jira', 'github', or '').
        child_job_name: Child job name (empty for top-level failures).
        child_build_number: Child build number (0 for top-level/wildcard).
        tracked_by: Username who added the link.

    Returns:
        ID of the inserted row, or 0 if URL is empty.
    """
    url = sanitize_http_href(url)
    if not url:
        return 0
    async with _connect_db() as db:
        # Match any pre-hardening rows in the same scope whose sanitized URL
        # equals `url`, so re-adding an old credential-bearing link updates it
        # in place instead of creating a duplicate alongside the legacy row.
        existing_cursor = await db.execute(
            "SELECT id, url FROM tracked_in_links "
            "WHERE job_id = ? AND test_name = ? "
            "AND child_job_name = ? AND child_build_number = ? "
            "ORDER BY id",
            (job_id, test_name, child_job_name, child_build_number),
        )
        matching_rows = [
            row
            for row in await existing_cursor.fetchall()
            if sanitize_http_href(row["url"]) == url
        ]
        if matching_rows:
            keeper = next(
                (row for row in matching_rows if row["url"] == url),
                matching_rows[0],
            )
            extra_ids = [
                row["id"] for row in matching_rows if row["id"] != keeper["id"]
            ]
            if extra_ids:
                placeholders = ",".join("?" for _ in extra_ids)
                await db.execute(
                    f"DELETE FROM tracked_in_links WHERE id IN ({placeholders})",
                    extra_ids,
                )
            await db.execute(
                "UPDATE tracked_in_links SET url = ?, "
                "type = CASE WHEN ? != '' THEN ? ELSE type END, "
                "created_by = CASE WHEN created_by = '' THEN ? ELSE created_by END "
                "WHERE id = ?",
                (url, tracked_type, tracked_type, tracked_by, keeper["id"]),
            )
            await db.commit()
            return int(keeper["id"])

        cursor = await db.execute(
            "INSERT INTO tracked_in_links "
            "(job_id, test_name, child_job_name, child_build_number, url, type, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (job_id, test_name, child_job_name, child_build_number, url) "
            "DO UPDATE SET type = CASE WHEN excluded.type != '' THEN excluded.type ELSE tracked_in_links.type END, "
            "created_by = CASE WHEN tracked_in_links.created_by = '' THEN excluded.created_by ELSE tracked_in_links.created_by END",
            (
                job_id,
                test_name,
                child_job_name,
                child_build_number,
                url,
                tracked_type,
                tracked_by,
            ),
        )
        await db.commit()
        return cursor.lastrowid or 0


async def get_tracked_in_link(link_id: int) -> dict[str, Any] | None:
    """Fetch a single tracked-in link by ID.

    Returns:
        Link dict or None if not found.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT id, job_id, test_name, type, created_by"
            " FROM tracked_in_links WHERE id = ?",
            (link_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def delete_tracked_in_link(link_id: int) -> int:
    """Delete a tracked-in link by ID.

    Returns:
        Number of rows deleted (0 or 1).
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "DELETE FROM tracked_in_links WHERE id = ?", (link_id,)
        )
        await db.commit()
        return cursor.rowcount


def _tracked_in_key(
    test_name: str, child_job_name: str, child_build_number: int
) -> str:
    """Build a lookup key for tracked-in data matching the frontend reviewKey format."""
    if child_job_name:
        return f"{child_job_name}#{child_build_number}::{test_name}"
    return test_name


async def get_tracked_in_for_job(job_id: str) -> dict[str, list[dict[str, Any]]]:
    """Return tracked-in links grouped by composite key.

    Returns:
        Dict keyed by composite key (matching reviewKey format) to
        list of ``{tracked_in_url, tracked_in_type, tracked_in_by}`` dicts.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT id, test_name, child_job_name, child_build_number, "
            "url, type, created_by "
            "FROM tracked_in_links "
            "WHERE job_id = ? ORDER BY created_at",
            (job_id,),
        )
        rows = await cursor.fetchall()
        result: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            key = _tracked_in_key(
                row["test_name"],
                row["child_job_name"],
                row["child_build_number"],
            )
            result.setdefault(key, []).append(
                {
                    "id": row["id"],
                    "tracked_in_url": sanitize_http_href(row["url"]),
                    "tracked_in_type": row["type"],
                    "tracked_in_by": row["created_by"],
                }
            )
        return result


async def get_tracked_in_for_scope(
    job_id: str,
    child_job_name: str = "",
    child_build_number: int = 0,
) -> dict[str, list[dict[str, Any]]]:
    """Return tracked-in links filtered to a specific push scope.

    Unlike :func:`get_tracked_in_for_job` which returns all links grouped
    by composite key, this function filters at the SQL level and keys
    the result by bare ``test_name``.

    Args:
        job_id: Analysis job ID.
        child_job_name: If set, return only links for this child job.
            If empty, return only top-level (non-child) links.
        child_build_number: Required when ``child_job_name`` is set.

    Returns:
        Dict keyed by test name to list of link dicts.
    """
    async with _connect_db() as db:
        if child_job_name:
            cursor = await db.execute(
                "SELECT test_name, url, type, created_by "
                "FROM tracked_in_links "
                "WHERE job_id = ? AND child_job_name = ? "
                "AND (child_build_number = ? OR child_build_number = 0) "
                "ORDER BY created_at",
                (job_id, child_job_name, child_build_number),
            )
        else:
            cursor = await db.execute(
                "SELECT test_name, url, type, created_by "
                "FROM tracked_in_links "
                "WHERE job_id = ? AND child_job_name = '' "
                "ORDER BY created_at",
                (job_id,),
            )
        rows = await cursor.fetchall()
        result: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            result.setdefault(row["test_name"], []).append(
                {
                    "tracked_in_url": sanitize_http_href(row["url"]),
                    "tracked_in_type": row["type"],
                    "tracked_in_by": row["created_by"],
                }
            )
        return result


async def backfill_failure_history() -> None:
    """Backfill failure_history from existing completed results.

    Runs once at startup when the failure_history table is empty but
    the results table has completed rows. Uses the same extraction
    logic as populate_failure_history().
    """
    async with _connect_db() as db:
        # Find completed results that are NOT yet in failure_history.
        # This makes the backfill resumable: if it crashes mid-way,
        # remaining jobs are picked up on next startup.
        cursor = await db.execute(
            "SELECT r.job_id, r.result_json, r.created_at FROM results r "
            "LEFT JOIN failure_history fh ON r.job_id = fh.job_id "
            "WHERE r.status = 'completed' AND r.result_json IS NOT NULL AND fh.job_id IS NULL"
        )
        rows = await cursor.fetchall()

    if not rows:
        logger.info(
            "All completed results already in failure_history, nothing to backfill"
        )
        return

    logger.info(f"Backfilling failure_history from {len(rows)} missing results")
    backfilled = 0
    damaged: list[str] = []
    undecodable: list[str] = []
    malformed: list[str] = []
    for job_id, result_json_str, created_at in rows:
        try:
            result_data = parse_result_json(result_json_str, job_id=job_id)
        except UnreadableResultJson as exc:
            # Not a reason to have no service: one row is unreadable here, the
            # row itself is left untouched.
            if _note_unreadable_result(job_id, exc):
                damaged.append(job_id)
            else:
                undecodable.append(job_id)
            continue
        if result_data is None:
            malformed.append(job_id)
            continue
        # Skip completed results with zero failures — they have nothing to
        # insert into failure_history, so without this guard the LEFT JOIN
        # would find them "missing" on every startup and reprocess them.
        if count_all_failures(result_data) == 0:
            continue
        # Use the original created_at timestamp to preserve historical chronology
        await populate_failure_history(
            job_id, result_data, analyzed_at=created_at or ""
        )
        backfilled += 1

    _warn_unreadable_results(damaged, undecodable, malformed)
    logger.info(f"Backfill complete: processed {backfilled}/{len(rows)} results")


def _sample_job_ids(job_ids: list[str], limit: int = 5) -> str:
    """Format the first *limit* job ids, noting how many were dropped."""
    shown = ", ".join(job_ids[:limit])
    hidden = len(job_ids) - limit
    return f"{shown} (+{hidden} more)" if hidden > 0 else shown


def _warn_unreadable_results(
    damaged: list[str], undecodable: list[str], malformed: list[str]
) -> None:
    """One aggregated warning per reason for rows the backfill had to skip.

    *damaged* holds rows stored as a zstd frame this build's own codec refused:
    the diagnosis is certain there (truncated or corrupt). *undecodable* holds
    the rest, where the only fact known is that this build has no codec for the
    bytes.
    """
    if damaged:
        logger.warning(
            f"Backfill skipped {len(damaged)} result(s) whose result_json was "
            "written by a build with result_json compression, but is truncated or "
            "corrupt, so this build cannot inflate its frame. Those rows were "
            f"left untouched. {_DAMAGED_RESULT_REMEDY} "
            f"Job ids: {_sample_job_ids(damaged)}"
        )
    if undecodable:
        logger.warning(
            f"Backfill skipped {len(undecodable)} result(s) whose result_json "
            "uses an encoding this build cannot decode -- a newer codec than this "
            f"build has. Those rows are intact and untouched. "
            f"{_RESULT_ENCODING_REMEDY} Job ids: {_sample_job_ids(undecodable)}"
        )
    if malformed:
        logger.warning(
            f"Backfill skipped {len(malformed)} result(s) whose result_json decoded "
            "but is not a JSON object (corrupt or truncated row -- not an encoding "
            f"problem). Job ids: {_sample_job_ids(malformed)}"
        )


async def carry_forward_user_overrides(job_id: str, result_data: dict[str, Any]) -> int:
    """Carry forward matching direct user classification overrides from previous jobs.

    Only direct human overrides (``is_carried_forward = 0``, ``created_by !=
    AI_SYSTEM_USERNAME``) whose failure error signature matches the new failure
    under :func:`signatures_match` are carried forward. Failures without any
    signature hash fail closed. Carried-forward rows are persisted with
    ``is_carried_forward = 1`` so they never chain across subsequent runs.
    Failures that already have a visible primary classification on *job_id* are
    skipped so repeated passes (e.g. ``POST /submit`` followed by
    ``POST /results/{job_id}/analyze``) stay idempotent and preserve manual
    overrides.

    Args:
        job_id: The new analysis job ID.
        result_data: Parsed result dictionary from result_json.

    Returns:
        Number of overrides carried forward.
    """
    job_name = result_data.get("job_name", "")
    carried = 0
    skipped_existing = 0

    grouped_failures: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    for failure, child_job_name, raw_child_build in _iter_all_failures(result_data):
        if not isinstance(failure, dict):
            continue
        tn = failure.get("test_name", "")
        if not isinstance(tn, str) or not tn:
            continue
        key = (tn, child_job_name, _coerce_sqlite_build_number(raw_child_build))
        grouped_failures.setdefault(key, []).append(failure)

    # Effective classifications are scoped by (job_id, test_name, child_job_name,
    # child_build_number). Group identical/v2-matching entries together so every
    # member's legacy anchor remains eligible for matching, and fail closed when
    # one context carries conflicting or missing signatures so one failure never
    # inherits another failure's cause.
    failures_to_check: list[tuple[list[dict[str, Any]], str, str, int]] = []
    skipped_ambiguous = 0
    for (tn, child_job_name, child_build_number), group in grouped_failures.items():
        if any(not signature_hashes(f) for f in group):
            continue
        if len(group) > 1 and any(
            not signatures_match(a, b)
            for idx, a in enumerate(group)
            for b in group[idx + 1 :]
        ):
            skipped_ambiguous += 1
            continue
        failures_to_check.append((group, tn, child_job_name, child_build_number))

    if skipped_ambiguous:
        logger.debug(
            "Skipped %d ambiguous multi-signature failure key(s) during carry-forward for job_id=%s",
            skipped_ambiguous,
            job_id,
        )

    if not failures_to_check:
        return 0

    async with _connect_db() as db:
        existing_cursor = await db.execute(
            "SELECT test_name, job_name, child_build_number "
            "FROM test_classifications "
            f"WHERE job_id = ? AND visible = 1 AND classification IN {_PRIMARY_CLASSIFICATIONS_SQL}",
            (job_id,),
        )
        existing_keys: set[tuple[str, str, int]] = {
            (r["test_name"], r["job_name"] or "", r["child_build_number"] or 0)
            for r in await existing_cursor.fetchall()
        }

        pending_inserts: list[
            tuple[str, str, str, str, str, str, str, int, str, str | None]
        ] = []
        result_cache: dict[str, HistoricalFailureIndex | None] = {}

        for (
            failure_group,
            test_name,
            child_job_name,
            child_build_number,
        ) in failures_to_check:
            key = (test_name, child_job_name, child_build_number)
            if key in existing_keys:
                skipped_existing += 1
                continue

            # Find candidate direct human overrides for this test, parent job,
            # and child job scope (newest first; never select carried-forward rows).
            cursor = await db.execute(
                "SELECT job_id, job_name, child_build_number, classification, "
                "reason, references_info, created_by, parent_job_name, "
                "error_signature, error_signature_v2 "
                "FROM test_classifications "
                "WHERE test_name = ? AND job_id != ? AND visible = 1 "
                "AND is_carried_forward = 0 "
                "AND created_by != ? "
                "AND classification != '' "
                "AND parent_job_name = ? "
                "AND COALESCE(job_name, '') = ? "
                "ORDER BY created_at DESC, id DESC",
                (test_name, job_id, AI_SYSTEM_USERNAME, job_name, child_job_name),
            )
            matched_row = None
            matched_failure: dict[str, Any] | None = None
            for candidate in await cursor.fetchall():
                if signature_hashes(candidate):
                    candidate_sig_sources: list[Any] = [candidate]
                else:
                    # Legacy unbackfilled row: read-only lookup in failure_history.
                    # Fetch all rows in the candidate's scope and fail closed if
                    # multiple conflicting or mixed signed/unsigned signatures exist
                    # (e.g. an ambiguous submitted override later analyzed in place).
                    cand_child_sql, cand_child_params = _child_scope_sql(
                        candidate["job_name"] or "",
                        candidate["child_build_number"] or 0,
                    )
                    fh_cursor = await db.execute(
                        "SELECT error_signature, error_signature_v2, child_build_number "
                        "FROM failure_history "
                        f"WHERE job_id = ? AND test_name = ?{cand_child_sql} "
                        "ORDER BY analyzed_at DESC, id DESC",
                        (candidate["job_id"], test_name, *cand_child_params),
                    )
                    fh_rows = await fh_cursor.fetchall()
                    if not fh_rows:
                        continue
                    fh_resolved = {resolve_signature(r) for r in fh_rows}
                    if len(fh_resolved) != 1 or "" in fh_resolved:
                        continue
                    candidate_sig_sources = list(fh_rows)
                matched_failure = next(
                    (
                        f
                        for f in failure_group
                        if any(
                            signatures_match(src, f) for src in candidate_sig_sources
                        )
                    ),
                    None,
                )
                if matched_failure is None and any(
                    _signature_field(f, "error_signature_v2") for f in failure_group
                ):
                    recomputed_v2s = await resolve_historical_v2_signatures(
                        candidate["job_id"],
                        test_name,
                        child_job_name=candidate["job_name"] or "",
                        child_build_number=candidate["child_build_number"] or 0,
                        stored_sigs=candidate_sig_sources,
                        db=db,
                        result_cache=result_cache,
                    )
                    if len(recomputed_v2s) == 1:
                        refreshed = {"error_signature_v2": recomputed_v2s[0]}
                        matched_failure = next(
                            (
                                f
                                for f in failure_group
                                if signatures_match(refreshed, f)
                            ),
                            None,
                        )
                if matched_failure is not None:
                    matched_row = candidate
                    break

            if matched_row is None or matched_failure is None:
                continue

            sig_v1 = _signature_field(matched_failure, "error_signature")
            sig_v2 = _signature_field(matched_failure, "error_signature_v2") or None
            created_by = matched_row["created_by"] or ""
            pending_inserts.append(
                (
                    test_name,
                    child_job_name,
                    matched_row["parent_job_name"] or job_name,
                    matched_row["classification"],
                    f"Carried forward from user override{' by ' + created_by if created_by else ''}",
                    matched_row["references_info"] or "",
                    created_by,
                    child_build_number,
                    sig_v1,
                    sig_v2,
                )
            )

        if pending_inserts:
            await db.execute("BEGIN IMMEDIATE")
            try:
                for (
                    test_name,
                    child_job_name,
                    parent_job_name,
                    classification,
                    reason,
                    references_info,
                    created_by,
                    child_build_number,
                    sig_v1,
                    sig_v2,
                ) in pending_inserts:
                    # Re-check atomically under SQLite's write lock so a manual
                    # override committed after the initial snapshot is never
                    # shadowed by a carried-forward row.
                    insert_cursor = await db.execute(
                        "INSERT INTO test_classifications "
                        "(test_name, job_name, parent_job_name, job_id, classification, "
                        "reason, references_info, created_by, visible, child_build_number, "
                        "error_signature, error_signature_v2, is_carried_forward) "
                        "SELECT ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 1 "
                        "WHERE NOT EXISTS ("
                        "SELECT 1 FROM test_classifications "
                        "WHERE job_id = ? AND test_name = ? AND job_name = ? "
                        "AND child_build_number = ? AND visible = 1 "
                        f"AND classification IN {_PRIMARY_CLASSIFICATIONS_SQL}"
                        ")",
                        (
                            test_name,
                            child_job_name,
                            parent_job_name,
                            job_id,
                            classification,
                            reason,
                            references_info,
                            created_by,
                            child_build_number,
                            sig_v1,
                            sig_v2,
                            job_id,
                            test_name,
                            child_job_name,
                            child_build_number,
                        ),
                    )
                    if insert_cursor.rowcount == 0:
                        skipped_existing += 1
                        continue
                    carried += 1
                    logger.info(
                        "Carried forward user override for %s: %s (by %s) to job %s",
                        test_name,
                        classification,
                        created_by or "<unattributed>",
                        job_id,
                    )
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

    if skipped_existing:
        logger.debug(
            "Skipped %d already-classified failure(s) during carry-forward for job_id=%s",
            skipped_existing,
            job_id,
        )

    return carried


# SQL subquery for resolving effective classification.
# LEFT JOINs with the latest visible test_classification override per
# (job_id, test_name, child_build_number). Use COALESCE(tc_latest.classification,
# fh.classification) to get the effective classification.
_TC_LATEST_JOIN = """
    LEFT JOIN (
        SELECT job_id, test_name, job_name, child_build_number, classification,
               ROW_NUMBER() OVER (
                   PARTITION BY job_id, test_name, job_name, child_build_number
                   ORDER BY created_at DESC, id DESC
               ) AS rn
        FROM test_classifications
        WHERE visible = 1
    ) tc_latest ON tc_latest.job_id = fh.job_id
        AND tc_latest.test_name = fh.test_name
        AND tc_latest.job_name = fh.child_job_name
        AND tc_latest.child_build_number = fh.child_build_number
        AND tc_latest.rn = 1
"""


_FH_COMPLETED_JOIN = "LEFT JOIN results r ON r.job_id = fh.job_id"
_FH_COMPLETED_PRED = "(r.job_id IS NULL OR r.status = 'completed')"
# Exclude stale failure_history rows for a build where test_entries already
# holds a non-failing outcome for the exact same
# (test_name, job_id, child_job_name, child_build_number) and no failing entry
# (e.g. failure_history repopulation failed after a re-analysis where the test
# now passes/skips).
_FH_NOT_SUPERSEDED_BY_TE_PRED = (
    "NOT EXISTS ("
    " SELECT 1 FROM test_entries te_cur"
    " WHERE te_cur.test_name = fh.test_name"
    " AND te_cur.job_id = fh.job_id"
    " AND te_cur.child_job_name = fh.child_job_name"
    " AND te_cur.child_build_number = fh.child_build_number"
    " AND te_cur.status != 'failed'"
    " AND NOT EXISTS ("
    "  SELECT 1 FROM test_entries te_fail"
    "  WHERE te_fail.test_name = fh.test_name"
    "  AND te_fail.job_id = fh.job_id"
    "  AND te_fail.child_job_name = fh.child_job_name"
    "  AND te_fail.child_build_number = fh.child_build_number"
    "  AND te_fail.status = 'failed'"
    " )"
    ")"
)


async def _get_last_classification(
    db: aiosqlite.Connection,
    job_filter: str,
    params: list[Any],
) -> str:
    """Return the latest effective classification for a test's completed failures."""
    cursor = await db.execute(
        f"SELECT COALESCE(tc_latest.classification, fh.classification)"
        f" FROM failure_history fh"
        f" {_FH_COMPLETED_JOIN}"
        f" {_TC_LATEST_JOIN}"
        f" WHERE fh.test_name = ? AND {_FH_COMPLETED_PRED}"
        f" AND {_FH_NOT_SUPERSEDED_BY_TE_PRED}{job_filter}"
        f" ORDER BY COALESCE(r.created_at, fh.analyzed_at) DESC, fh.id DESC LIMIT 1",
        params,
    )
    row = await cursor.fetchone()
    return (row[0] or "") if row else ""


async def _get_classification_breakdown(
    db: aiosqlite.Connection,
    job_filter: str,
    params: list[Any],
) -> dict[str, int]:
    """Return a dict mapping effective classification labels to their counts.

    Uses the latest user override from test_classifications if available,
    otherwise falls back to the AI classification in failure_history.

    Args:
        db: Open aiosqlite connection with row_factory set.
        job_filter: SQL fragment for optional job_name/exclude_job_id filtering.
        params: Bind parameters matching the job_filter placeholders
                (first element is always test_name).
    """
    cursor = await db.execute(
        f"SELECT COALESCE(tc_latest.classification, fh.classification) AS eff_class, COUNT(*)"
        f" FROM failure_history fh"
        f" {_FH_COMPLETED_JOIN}"
        f" {_TC_LATEST_JOIN}"
        f" WHERE fh.test_name = ? AND {_FH_COMPLETED_PRED}"
        f" AND {_FH_NOT_SUPERSEDED_BY_TE_PRED}{job_filter}"
        f" GROUP BY eff_class",
        params,
    )
    classifications: dict[str, int] = {}
    for row in await cursor.fetchall():
        if row[0]:
            classifications[row[0]] = row[1]
    return classifications


async def _get_related_comments(
    db: aiosqlite.Connection,
    test_name: str,
    signatures: set[str],
    exclude_job_id: str,
) -> list[dict[str, Any]]:
    """Return comments related to a test by name or error signature.

    Args:
        db: Open aiosqlite connection with row_factory set.
        test_name: Full test name to look up.
        signatures: Every signature hash from recent runs (both columns, see
            :func:`signature_hashes`).
        exclude_job_id: Exclude comments from this job ID.
    """
    comment_conditions = ["test_name = ?"]
    comment_params: list[Any] = [test_name]
    fragment, match_params = signature_match(signatures)
    if fragment:
        comment_conditions.append(fragment)
        comment_params.extend(match_params)

    comment_where = " OR ".join(comment_conditions)
    if exclude_job_id:
        comment_where = f"({comment_where}) AND job_id != ?"
        comment_params.append(exclude_job_id)
    cursor = await db.execute(
        f"SELECT comment, username, created_at FROM comments WHERE {comment_where} ORDER BY created_at DESC",
        comment_params,
    )
    return [dict(row) for row in await cursor.fetchall()]


def _job_name_scope_filter(
    job_name: str,
    *,
    job_col: str = "fh.job_name",
    child_col: str = "fh.child_job_name",
) -> tuple[str, list[str]]:
    """Build a SQL predicate matching top-level or child job name.

    Includes an explicit ``child_col != ''`` predicate so SQLite's query
    planner can prove partial-index eligibility for bound parameters and an
    empty string never matches standalone rows.
    """
    return (
        f"({job_col} = ? OR ({child_col} != '' AND {child_col} = ?))",
        [job_name, job_name],
    )


def _no_test_entries_predicate(job_id_col: str) -> str:
    """SQL predicate matching legacy builds recorded without ``test_entries``."""
    return f"NOT EXISTS (SELECT 1 FROM test_entries te_chk WHERE te_chk.job_id = {job_id_col})"


def _completed_builds_for_job_sql(
    job_name: str,
    exclude_job_id: str = "",
    *,
    legacy_only: bool = False,
    legacy_before: str | None = None,
    include_created_at: bool = False,
) -> tuple[str, list[Any]]:
    """Build UNION SQL yielding completed ``job_id``s (and optional ``created_at``) for *job_name*.

    When *legacy_only* is ``True``, restricts to builds lacking ``test_entries``.
    When *legacy_before* is also provided (earliest completed build timestamp
    with ``test_entries`` for *job_name*), limits legacy builds strictly to
    ``r.created_at < legacy_before`` so modern empty-report / console-only
    failure builds are never miscounted as inferred legacy passes.
    """
    exclude_r = " AND r.job_id != ?" if exclude_job_id else ""
    branch_params: list[Any] = [job_name]
    if exclude_job_id:
        branch_params.append(exclude_job_id)
    legacy_r = f" AND {_no_test_entries_predicate('r.job_id')}" if legacy_only else ""
    if legacy_only and legacy_before:
        legacy_r += " AND r.created_at < ?"
        branch_params.append(legacy_before)
    cols = "r.job_id, r.created_at" if include_created_at else "r.job_id"
    branches = [
        (
            f"SELECT {cols} FROM results r"
            f" WHERE r.status = 'completed' AND r.job_name = ?{exclude_r}{legacy_r}"
        ),
        (
            f"SELECT {cols} FROM result_child_jobs rcj"
            " JOIN results r ON r.job_id = rcj.job_id"
            f" WHERE r.status = 'completed' AND rcj.child_job_name = ?{exclude_r}{legacy_r}"
        ),
    ]
    if not legacy_only:
        branches.append(
            f"SELECT {cols} FROM test_entries te"
            " JOIN results r ON r.job_id = te.job_id"
            f" WHERE r.status = 'completed' AND te.child_job_name != '' AND te.child_job_name = ?{exclude_r}"
        )
    branches.append(
        f"SELECT {cols} FROM failure_history fh"
        " JOIN results r ON r.job_id = fh.job_id"
        f" WHERE r.status = 'completed' AND fh.child_job_name != '' AND fh.child_job_name = ?{exclude_r}{legacy_r}"
    )
    return " UNION ".join(branches), branch_params * len(branches)


async def _get_earliest_test_entries_ts(
    db: aiosqlite.Connection,
    job_name: str,
) -> str | None:
    """Return earliest completed ``results.created_at`` with ``test_entries`` for *job_name*."""
    cursor = await db.execute(
        "SELECT MIN(created_at) FROM ("
        " SELECT r.created_at FROM results r"
        " WHERE r.status = 'completed' AND r.job_name = ?"
        " AND EXISTS (SELECT 1 FROM test_entries te WHERE te.job_id = r.job_id)"
        " UNION ALL"
        " SELECT r.created_at FROM test_entries te"
        " JOIN results r ON r.job_id = te.job_id"
        " WHERE r.status = 'completed'"
        " AND te.child_job_name != '' AND te.child_job_name = ?"
        ")",
        (job_name, job_name),
    )
    row = await cursor.fetchone()
    return row[0] if row else None


async def _count_completed_builds_for_job(
    db: aiosqlite.Connection,
    job_name: str,
    exclude_job_id: str = "",
    *,
    legacy_only: bool = False,
) -> int:
    """Count distinct completed builds where *job_name* ran as top-level or child.

    When *legacy_only* is ``True``, restricts the count to legacy builds that
    have no ``test_entries`` rows so modern builds counted from ``test_entries``
    are never double-counted.
    """
    if not job_name:
        return 0
    union_sql, params = _completed_builds_for_job_sql(
        job_name, exclude_job_id, legacy_only=legacy_only
    )
    cursor = await db.execute(f"SELECT COUNT(*) FROM ({union_sql})", params)
    return (await cursor.fetchone())[0]


def _test_history_cte(
    test_name: str,
    job_name: str,
    exclude_job_id: str,
    fh_job_filter: str,
    fh_params: list[Any],
) -> tuple[str, list[Any]]:
    """Build shared CTE combining completed ``test_entries`` and ``failure_history`` builds.

    All builds with a ``results`` row share a single clock (``r.created_at``),
    falling back to ``fh.analyzed_at`` only when no ``results.created_at`` exists.
    """
    te_where = ["te.test_name = ?", "r.status = 'completed'"]
    te_params: list[Any] = [test_name]
    if job_name:
        job_pred, job_params = _job_name_scope_filter(
            job_name, job_col="r.job_name", child_col="te.child_job_name"
        )
        te_where.append(job_pred)
        te_params.extend(job_params)
    if exclude_job_id:
        te_where.append("te.job_id != ?")
        te_params.append(exclude_job_id)
    te_where_sql = " AND ".join(te_where)

    cte_sql = f"""
        te_builds AS (
            SELECT
                te.job_id,
                r.created_at AS build_ts,
                MAX(CASE WHEN te.status = 'failed' THEN 1 ELSE 0 END) AS has_failed,
                MAX(CASE WHEN te.status = 'passed' THEN 1 ELSE 0 END) AS has_passed,
                MAX(CASE WHEN te.status = 'skipped' THEN 1 ELSE 0 END) AS has_skipped
            FROM test_entries te
            CROSS JOIN results r ON r.job_id = te.job_id
            WHERE {te_where_sql}
            GROUP BY te.job_id
        ),
        fh_builds AS (
            SELECT
                fh.job_id,
                COALESCE(r.created_at, MAX(fh.analyzed_at)) AS build_ts
            FROM failure_history fh
            {_FH_COMPLETED_JOIN}
            WHERE fh.test_name = ? AND {_FH_COMPLETED_PRED}
              AND {_FH_NOT_SUPERSEDED_BY_TE_PRED}{fh_job_filter}
            GROUP BY fh.job_id
        ),
        combined AS (
            SELECT
                job_id,
                MAX(build_ts) AS build_ts,
                MAX(is_failed) AS is_failed,
                MAX(is_passed) AS is_passed,
                MAX(is_skipped) AS is_skipped,
                MAX(from_te) AS from_te,
                MAX(from_fh) AS from_fh
            FROM (
                SELECT
                    job_id,
                    build_ts,
                    has_failed AS is_failed,
                    CASE WHEN has_failed = 0 AND has_passed = 1 THEN 1 ELSE 0 END AS is_passed,
                    CASE WHEN has_failed = 0 AND has_passed = 0 AND has_skipped = 1 THEN 1 ELSE 0 END AS is_skipped,
                    1 AS from_te,
                    0 AS from_fh
                FROM te_builds
                UNION ALL
                SELECT
                    job_id,
                    build_ts,
                    1 AS is_failed,
                    0 AS is_passed,
                    0 AS is_skipped,
                    0 AS from_te,
                    1 AS from_fh
                FROM fh_builds
            )
            GROUP BY job_id
        )
    """
    return cte_sql, [*te_params, *fh_params]


async def _get_test_history_summary(
    db: aiosqlite.Connection,
    test_name: str,
    job_name: str,
    exclude_job_id: str,
    fh_job_filter: str,
    fh_params: list[Any],
) -> dict[str, Any]:
    """Compute per-test run counts, timestamps, legacy passes, and streak in SQL (O(1) memory)."""
    cte_sql, cte_params = _test_history_cte(
        test_name, job_name, exclude_job_id, fh_job_filter, fh_params
    )
    cursor = await db.execute(
        f"""WITH {cte_sql}
            SELECT
                COUNT(CASE WHEN is_failed = 1 THEN 1 END) AS failures,
                COUNT(CASE WHEN is_failed = 0 AND is_passed = 1 THEN 1 END) AS te_passes,
                COUNT(CASE WHEN is_failed = 0 AND is_passed = 0 AND is_skipped = 1 THEN 1 END) AS skipped,
                COUNT(CASE WHEN from_te = 1 THEN 1 END) AS te_build_count,
                COUNT(CASE WHEN is_failed = 1 AND from_fh = 1 THEN 1 END) AS fh_failures,
                COUNT(CASE WHEN is_failed = 1 AND from_te = 0 THEN 1 END) AS fh_only_failures,
                MIN(NULLIF(build_ts, '')) AS first_seen,
                MAX(NULLIF(build_ts, '')) AS last_seen
            FROM combined""",
        cte_params,
    )
    summary_row = await cursor.fetchone()
    failures = summary_row["failures"]
    te_passes = summary_row["te_passes"]
    skipped = summary_row["skipped"]
    te_build_count = summary_row["te_build_count"]
    fh_failures = summary_row["fh_failures"]
    fh_only_failures = summary_row["fh_only_failures"]
    first_seen = summary_row["first_seen"]
    last_seen = summary_row["last_seen"]

    legacy_passes = 0
    earliest_te_ts: str | None = None
    if job_name and (failures > 0 or te_passes > 0):
        earliest_te_ts = await _get_earliest_test_entries_ts(db, job_name)
        legacy_sql, legacy_params = _completed_builds_for_job_sql(
            job_name,
            exclude_job_id,
            legacy_only=True,
            legacy_before=earliest_te_ts,
        )
        cursor = await db.execute(
            f"WITH fh_builds AS ("
            f" SELECT fh.job_id FROM failure_history fh"
            f" {_FH_COMPLETED_JOIN}"
            f" WHERE fh.test_name = ? AND {_FH_COMPLETED_PRED}"
            f" AND {_FH_NOT_SUPERSEDED_BY_TE_PRED}{fh_job_filter}"
            f" GROUP BY fh.job_id"
            f")"
            f" SELECT COUNT(*) FROM ({legacy_sql}) lb"
            f" WHERE lb.job_id NOT IN (SELECT job_id FROM fh_builds)",
            [*fh_params, *legacy_params],
        )
        legacy_passes = (await cursor.fetchone())[0]

    consecutive_failures = 0
    if failures > 0:
        if job_name and legacy_passes > 0:
            legacy_ts_sql, legacy_ts_params = _completed_builds_for_job_sql(
                job_name,
                exclude_job_id,
                legacy_only=True,
                legacy_before=earliest_te_ts,
                include_created_at=True,
            )
            timeline_extra = f"""
                UNION ALL
                SELECT lb.job_id, lb.created_at AS build_ts, 'passed' AS outcome
                FROM ({legacy_ts_sql}) lb
                WHERE lb.job_id NOT IN (SELECT job_id FROM combined)
            """
            streak_params = [*cte_params, *legacy_ts_params]
        else:
            timeline_extra = ""
            streak_params = list(cte_params)

        cursor = await db.execute(
            f"""WITH {cte_sql},
                timeline AS (
                    SELECT
                        job_id,
                        build_ts,
                        CASE
                            WHEN is_failed = 1 THEN 'failed'
                            WHEN is_passed = 1 THEN 'passed'
                            ELSE 'skipped'
                        END AS outcome
                    FROM combined
                    {timeline_extra}
                ),
                latest_pass AS (
                    SELECT COALESCE(build_ts, '') AS ts, job_id
                    FROM timeline
                    WHERE outcome = 'passed'
                    ORDER BY COALESCE(build_ts, '') DESC, job_id DESC
                    LIMIT 1
                )
                SELECT COUNT(*)
                FROM timeline t
                WHERE t.outcome = 'failed'
                  AND NOT EXISTS (
                      SELECT 1 FROM latest_pass lp
                      WHERE (COALESCE(t.build_ts, ''), t.job_id) < (lp.ts, lp.job_id)
                  )""",
            streak_params,
        )
        consecutive_failures = (await cursor.fetchone())[0]

    return {
        "failures": failures,
        "te_passes": te_passes,
        "skipped": skipped,
        "te_build_count": te_build_count,
        "fh_failures": fh_failures,
        "fh_only_failures": fh_only_failures,
        "legacy_passes": legacy_passes,
        "consecutive_failures": consecutive_failures,
        "first_seen": first_seen,
        "last_seen": last_seen,
    }


def _with_skipped_note(base_note: str, skipped: int) -> str:
    """Append consistent skipped-run suffix when skipped runs were excluded."""
    if skipped > 0:
        return f"{base_note} ({skipped} skipped run(s) excluded from failure_rate.)"
    return base_note


async def get_test_history(
    test_name: str,
    limit: int = 20,
    job_name: str = "",
    exclude_job_id: str = "",
) -> dict[str, Any]:
    """Get pass/fail history for a specific test.

    Args:
        test_name: Full test name to look up.
        limit: Maximum number of recent runs to return.
        job_name: Optional filter by top-level or child job name.
        exclude_job_id: Exclude results from this job ID.

    Returns:
        Dict with test_name, total_runs, failures, passes, skipped,
        failure_rate, first_seen, last_seen, last_classification,
        classifications, recent_runs, comments, consecutive_failures, note.
    """
    logger.debug(
        f"get_test_history: test_name={test_name}, limit={limit}, job_name={job_name}"
    )
    async with _connect_db() as db:
        # Build optional job_name filter (fh-prefixed for JOINed queries)
        job_filter = ""
        params: list[Any] = [test_name]
        if job_name:
            job_pred, job_params = _job_name_scope_filter(job_name)
            job_filter = f" AND {job_pred}"
            params.extend(job_params)
        if exclude_job_id:
            job_filter += " AND fh.job_id != ?"
            params.append(exclude_job_id)

        summary = await _get_test_history_summary(
            db, test_name, job_name, exclude_job_id, job_filter, params
        )
        failures = summary["failures"]
        te_passes = summary["te_passes"]
        skipped = summary["skipped"]
        te_build_count = summary["te_build_count"]
        fh_failures = summary["fh_failures"]
        fh_only_failures = summary["fh_only_failures"]
        legacy_passes = summary["legacy_passes"]
        consecutive_failures = summary["consecutive_failures"]
        first_seen = summary["first_seen"]
        last_seen = summary["last_seen"]

        if failures == 0 and te_passes == 0 and skipped == 0:
            return {
                "test_name": test_name,
                "total_runs": 0,
                "failures": 0,
                "passes": 0,
                "skipped": 0,
                "failure_rate": 0.0,
                "first_seen": None,
                "last_seen": None,
                "last_classification": "",
                "classifications": {},
                "recent_runs": [],
                "comments": [],
                "consecutive_failures": 0,
                "note": "No failure or pass records found for this test.",
            }

        if failures == 0:
            comments = await _get_related_comments(db, test_name, set(), exclude_job_id)
            if te_passes > 0:
                passes_total = te_passes + legacy_passes
                base_note = (
                    "No failures recorded; pass history combines recorded test runs"
                    " with estimated passes from legacy builds without test entries."
                    if legacy_passes > 0
                    else "No failures recorded; pass history from recorded test runs."
                )
                note = _with_skipped_note(base_note, skipped)
            else:
                passes_total = 0
                note = (
                    f"No pass or fail records found for this test"
                    f" ({skipped} skipped run(s) recorded)."
                )
            return {
                "test_name": test_name,
                "total_runs": passes_total,
                "failures": 0,
                "passes": passes_total,
                "skipped": skipped,
                "failure_rate": 0.0,
                "first_seen": first_seen,
                "last_seen": last_seen,
                "last_classification": "",
                "classifications": {},
                "recent_runs": [],
                "comments": comments,
                "consecutive_failures": 0,
                "note": note,
            }

        last_classification = (
            await _get_last_classification(db, job_filter, params)
            if fh_failures > 0
            else ""
        )
        classifications = (
            await _get_classification_breakdown(db, job_filter, params)
            if fh_failures > 0
            else {}
        )

        # Recent runs (failures only, preserving ClassificationBadge shape)
        recent_runs: list[dict[str, Any]] = []
        if fh_failures > 0:
            cursor = await db.execute(
                f"""SELECT fh.job_id, fh.job_name, fh.build_number, fh.build_id, fh.error_message,
                           fh.error_signature, fh.error_signature_v2,
                           COALESCE(tc_latest.classification, fh.classification) AS classification,
                           fh.child_job_name, fh.child_build_number, fh.analyzed_at,
                           (SELECT GROUP_CONCAT(til.url, ', ') FROM tracked_in_links til
                            WHERE til.job_id = fh.job_id AND til.test_name = fh.test_name
                            AND til.child_job_name = fh.child_job_name
                            AND til.child_build_number = fh.child_build_number) AS tracked_urls
                    FROM failure_history fh
                    {_FH_COMPLETED_JOIN}
                    {_TC_LATEST_JOIN}
                    WHERE fh.test_name = ? AND {_FH_COMPLETED_PRED}
                    AND {_FH_NOT_SUPERSEDED_BY_TE_PRED}{job_filter}
                    ORDER BY COALESCE(r.created_at, fh.analyzed_at) DESC, fh.id DESC LIMIT ?""",
                [*params, limit],
            )
            recent_runs = [dict(row) for row in await cursor.fetchall()]
            for run in recent_runs:
                raw_urls = run.get("tracked_urls")
                if raw_urls:
                    clean_urls = list(
                        dict.fromkeys(
                            u
                            for part in raw_urls.split(", ")
                            if (u := sanitize_http_href(part))
                        )
                    )
                    run["tracked_urls"] = ", ".join(clean_urls) or None

        passes: int | None
        failure_rate: float | None
        if not job_name and fh_only_failures > 0:
            # Legacy failure-only builds have unknown pass counts without
            # job_name; avoid computing a mismatched rate that combines legacy
            # failures with modern test_entries passes only.
            total_runs = failures
            passes = None
            failure_rate = None
        else:
            passes = te_passes + legacy_passes
            total_runs = failures + passes
            failure_rate = round(failures / total_runs, 4) if total_runs > 0 else 0.0

        # Collect every signature hash for comment lookup -- both columns, so a
        # comment filed under the anchor of a pre-v2 run is still found by a
        # recent run that only carries the v2 hash.
        signatures = {h for row in recent_runs for h in signature_hashes(row)}

        comments = await _get_related_comments(
            db, test_name, signatures, exclude_job_id
        )

    logger.debug(
        f"get_test_history: test_name={test_name}, failures={failures}, passes={passes}, skipped={skipped}, recent_runs={len(recent_runs)}"
    )
    if passes is None:
        base_note = (
            "Pass/fail stats unavailable without job_name — history includes"
            " legacy failure records without test_entries; pass job_name to"
            " include legacy build estimates."
            if te_build_count > 0
            else "Pass/fail stats unavailable without job_name —"
            " failure_history only records failures."
        )
    elif te_build_count > 0 and legacy_passes == 0:
        base_note = "Pass/fail stats from recorded test runs."
    elif te_build_count > 0 and legacy_passes > 0:
        base_note = (
            "Pass/fail stats combine recorded test runs with estimated passes"
            " from legacy builds without test entries."
        )
    else:
        base_note = "Pass count is estimated from total analyzed builds minus recorded failures."
    note = _with_skipped_note(base_note, skipped)
    return {
        "test_name": test_name,
        "total_runs": total_runs,
        "failures": failures,
        "passes": passes,
        "skipped": skipped,
        "failure_rate": failure_rate,
        "first_seen": first_seen,
        "last_seen": last_seen,
        "last_classification": last_classification,
        "classifications": classifications,
        "recent_runs": recent_runs,
        "comments": comments,
        "consecutive_failures": consecutive_failures,
        "note": note,
    }


def _signature_list(signature: str) -> list[str]:
    """Split a caller-supplied hash argument into individual hashes.

    The analysis prompt hands the AI a whole failure group's hash set in one
    value, so ``/history/search`` accepts comma-separated hashes rather than
    forcing a tool call per member.
    """
    return [part for part in (s.strip() for s in signature.split(",")) if part]


async def search_by_signature(
    signature: str, exclude_job_id: str = ""
) -> dict[str, Any]:
    """Find all tests that failed with the same error signature.

    The hash is matched against both signature columns (see
    :func:`signature_match`), so an anchor hash reaches every row and a v2 hash
    reaches every row written under the current rules. Searching by the anchor
    -- the value the report and the AI prompt show -- is the only query that
    spans the whole history, because pre-v2 rows carry no other hash.

    *signature* takes one hash or a comma-separated set. A v2 failure group's
    members each carry a different frozen anchor, so its prompt names all of
    them; one call with the whole set answers the same question as one call per
    hash, without the AI having to make a tool call per group member.

    Args:
        signature: One error signature hash, or several separated by commas.
        exclude_job_id: Exclude results from this job ID.

    Returns:
        Dict with signature, total_occurrences, unique_tests, tests list,
        last_classification, and comments.
    """
    logger.debug(
        f"search_by_signature: signature={signature}, exclude_job_id={exclude_job_id}"
    )
    empty: dict[str, Any] = {
        "signature": signature,
        "total_occurrences": 0,
        "unique_tests": 0,
        "tests": [],
        "last_classification": "",
        "comments": [],
    }
    signatures = _signature_list(signature)
    sig_where, sig_params = signature_match(signatures)
    if not sig_where:
        # No signature, no fragment -- by contract. Interpolating it anyway
        # would leave "WHERE" with nothing and match every row.
        logger.warning("search_by_signature called with an empty signature")
        return empty
    async with _connect_db() as db:
        # Build optional exclude filter
        exclude_filter = ""
        base_params: list[Any] = list(sig_params)
        if exclude_job_id:
            exclude_filter = " AND job_id != ?"
            base_params.append(exclude_job_id)

        # Total occurrences
        cursor = await db.execute(
            f"SELECT COUNT(*) FROM failure_history WHERE {sig_where}{exclude_filter}",
            base_params,
        )
        total_occurrences = (await cursor.fetchone())[0]

        if total_occurrences == 0:
            return empty

        # Tests with this signature and their occurrence counts
        cursor = await db.execute(
            f"SELECT test_name, COUNT(*) as occurrences FROM failure_history "
            f"WHERE {sig_where}{exclude_filter} GROUP BY test_name ORDER BY occurrences DESC",
            base_params,
        )
        tests = [dict(row) for row in await cursor.fetchall()]
        unique_tests = len(tests)

        # Last classification
        cursor = await db.execute(
            f"SELECT classification FROM failure_history "
            f"WHERE {sig_where}{exclude_filter} ORDER BY analyzed_at DESC, id DESC LIMIT 1",
            base_params,
        )
        last_classification = (await cursor.fetchone())[0] or ""

        # Comments related to this signature
        comments_where, comments_sig_params = signature_match(signatures)
        comments_params: list[str] = list(comments_sig_params)
        comments_query = (
            f"SELECT comment, username, created_at FROM comments WHERE {comments_where}"
        )
        if exclude_job_id:
            comments_query += " AND job_id != ?"
            comments_params.append(exclude_job_id)
        comments_query += " ORDER BY created_at DESC"
        cursor = await db.execute(comments_query, comments_params)
        comments = [dict(row) for row in await cursor.fetchall()]

    logger.debug(
        f"search_by_signature: signature={signature}, "
        f"total_occurrences={total_occurrences}, "
        f"unique_tests={unique_tests}"
    )
    return {
        "signature": signature,
        "total_occurrences": total_occurrences,
        "unique_tests": unique_tests,
        "tests": tests,
        "last_classification": last_classification,
        "comments": comments,
    }


async def get_job_stats(job_name: str, exclude_job_id: str = "") -> dict[str, Any]:
    """Get aggregate statistics for a specific top-level or child job name.

    Args:
        job_name: The top-level or child job name to get statistics for.
        exclude_job_id: Exclude results from this job ID.

    Returns:
        Dict with job_name, total_builds_analyzed, builds_with_failures,
        overall_failure_rate, most_common_failures, and recent_trend.
    """
    logger.debug(f"get_job_stats: job_name={job_name}, exclude_job_id={exclude_job_id}")
    empty_stats: dict[str, Any] = {
        "job_name": job_name,
        "total_builds_analyzed": 0,
        "builds_with_failures": 0,
        "overall_failure_rate": 0.0,
        "most_common_failures": [],
        "recent_trend": "stable",
    }
    if not job_name:
        return empty_stats

    async with _connect_db() as db:
        total_builds = await _count_completed_builds_for_job(
            db, job_name, exclude_job_id
        )
        if total_builds == 0:
            return empty_stats

        job_pred, job_params = _job_name_scope_filter(job_name)
        exclude_filter = " AND fh.job_id != ?" if exclude_job_id else ""
        exclude_params: list[Any] = [exclude_job_id] if exclude_job_id else []
        fh_from_where = (
            "FROM failure_history fh "
            "JOIN results r ON r.job_id = fh.job_id "
            f"WHERE r.status = 'completed' AND {job_pred}{exclude_filter}"
        )
        base_fh_params = [*job_params, *exclude_params]

        # Builds with failures (distinct completed job_ids in failure_history)
        cursor = await db.execute(
            f"SELECT COUNT(DISTINCT fh.job_id) {fh_from_where}",
            base_fh_params,
        )
        builds_with_failures = (await cursor.fetchone())[0]

        overall_failure_rate = (
            builds_with_failures / total_builds if total_builds > 0 else 0.0
        )

        # Most common failures
        # GROUP BY test_name, classification to avoid non-deterministic
        # classification values when a test has been reclassified over time.
        cursor = await db.execute(
            f"SELECT fh.test_name, COUNT(*) as count, fh.classification "
            f"{fh_from_where} "
            f"GROUP BY fh.test_name, fh.classification ORDER BY count DESC LIMIT 10",
            base_fh_params,
        )
        most_common = [dict(row) for row in await cursor.fetchall()]

        # Recent trend: compare last 7 days vs previous 7 days
        now = datetime.now(tz=UTC)
        seven_days_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        fourteen_days_ago = (now - timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")

        cursor = await db.execute(
            f"SELECT COUNT(DISTINCT fh.job_id) {fh_from_where} AND fh.analyzed_at >= ?",
            [*base_fh_params, seven_days_ago],
        )
        recent_failures = (await cursor.fetchone())[0]

        cursor = await db.execute(
            f"SELECT COUNT(DISTINCT fh.job_id) {fh_from_where} "
            f"AND fh.analyzed_at >= ? AND fh.analyzed_at < ?",
            [*base_fh_params, fourteen_days_ago, seven_days_ago],
        )
        previous_failures = (await cursor.fetchone())[0]

        if recent_failures < previous_failures:
            recent_trend = "improving"
        elif recent_failures > previous_failures:
            recent_trend = "worsening"
        else:
            recent_trend = "stable"

    return {
        "job_name": job_name,
        "total_builds_analyzed": total_builds,
        "builds_with_failures": builds_with_failures,
        "overall_failure_rate": round(overall_failure_rate, 4),
        "most_common_failures": most_common,
        "recent_trend": recent_trend,
    }


ACTIVE_STATUSES = ("running", "pending", "waiting")
ENDED_STATUSES = ("completed", "failed", "aborted")

# Statuses whose background task is irrecoverably lost after a restart.
# These are a subset of ACTIVE_STATUSES — "waiting" and "pending" are excluded
# because both can be safely resumed by the next boot.
ORPHAN_STATUSES = ("running",)
#: Statuses the next boot re-creates a background task for. ``pending`` is here
#: because it is how a job waits for a free analysis slot (#544): failing it on a
#: restart would silently lose accepted work.
RESUMABLE_STATUSES = ("pending", "waiting")
RESTART_ERROR_MSG = "Analysis interrupted by server restart. Please re-submit."
#: Machine-readable companion to RESTART_ERROR_MSG, in results.failure_reason:
#: a restart and a crash read the same sentence, and only the process that took
#: the signal can tell them apart (issue #458).
SERVER_RESTART_FAILURE_REASON = "server_restart"

DEFAULT_DASHBOARD_LIMIT = 500


async def count_active_analyses() -> int:
    """Return the number of analyses with an active status.

    Active statuses are: running, pending, waiting.
    Uses a lightweight COUNT query — no result_json is fetched.
    """
    placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT COUNT(*) FROM results WHERE status IN ({placeholders})",
            ACTIVE_STATUSES,
        )
        row = await cursor.fetchone()
        return row[0] if row else 0


def elapsed_seconds_since(since: str | None) -> int | None:
    """Seconds since an SQLite ``CURRENT_TIMESTAMP`` value; None when unusable.

    A stored timestamp is naive UTC; ``current_timestamp`` writes the same shape.
    A future value clamps to 0 and an unparsable one is ``None`` — the one place
    that conversion exists, shared by the admin status list, the health monitor
    and the ``rootcoz_oldest_analysis_age_seconds`` gauge.
    """
    if not since:
        return None
    try:
        started = datetime.fromisoformat(since)
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return max(0, round((datetime.now(UTC) - started).total_seconds()))


async def list_active_analyses(limit: int = 20) -> list[dict[str, Any]]:
    """Active analyses with their start times, so elapsed time can be shown.

    Lightweight like ``count_active_analyses``: no ``result_json`` is fetched.
    """
    placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT job_id, job_name, build_number, status, created_at, "
            f"analysis_started_at FROM results "
            f"WHERE status IN ({placeholders}) ORDER BY created_at LIMIT ?",
            (*ACTIVE_STATUSES, limit),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def oldest_running_analysis_started_at() -> str | None:
    """The analysis-start stamp of the longest-running analysis, or ``None``.

    ``running`` only: ``analysis_started_at`` is stamped on that transition alone,
    and ``waiting`` covers the whole Jenkins build wait — a job queueing for hours
    is not a stuck analysis.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT MIN(analysis_started_at) FROM results "
            "WHERE status = 'running' AND analysis_started_at IS NOT NULL"
        )
        row = await cursor.fetchone()
    if not row or row[0] is None:
        return None
    return str(row[0])


async def restamp_analysis_started_at(job_id: str) -> None:
    """Start the analysis window now, on admission to a slot.

    A job queued for a free analysis slot (#544) leaves ``running`` for ``pending``
    and comes back, and ``analysis_started_at`` is only stamped into a NULL — so
    without this the queue wait would count as analysis time and inflate the run
    length on the report.

    The stamp is *moved*, not cleared while waiting: a submitted job claimed for
    in-place analysis is recognisable to the restart resume only by a non-NULL
    stamp (:func:`claim_submitted_job_for_analyze`), so clearing it while queued
    would resume that user's analysis as the ingest-only run it was claimed from,
    silently dropping the AI run. The stuck-analysis alert needs nothing here: it
    reads ``running`` rows only (:func:`oldest_running_analysis_started_at`).
    """
    async with _connect_db() as db:
        await db.execute(
            "UPDATE results SET analysis_started_at = CURRENT_TIMESTAMP "
            "WHERE job_id = ?",
            (job_id,),
        )
        await db.commit()


async def list_distinct_job_names() -> set[str]:
    """Return distinct non-empty job names from results. Lightweight query for backfill."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT DISTINCT job_name FROM results WHERE job_name != ''"
        )
        rows = await cursor.fetchall()
        return {row[0] for row in rows if row[0]}


async def list_job_ids() -> set[str]:
    """Return every job id in ``results``.

    The startup reclaim's reachability set: a chat workspace whose ``job_id`` is
    absent from it cannot be opened by any request. Internal only — one statement,
    one column, no ``result_json``.
    """
    async with _connect_db() as db:
        # Streamed, not ``fetchall()``: the startup snapshot runs before uvicorn
        # serves, so a second copy of every id is startup latency and memory for
        # nothing.
        cursor = await db.execute("SELECT job_id FROM results")
        return {row[0] async for row in cursor}


def _parse_dashboard_row(
    row: aiosqlite.Row,
    overrides: Mapping[tuple[str, str, int], str] | None = None,
    result_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse a single dashboard result row into a dict with summary data.

    ``overrides`` is the row's job overrides, fetched for the whole page in one
    query by the listing (see :func:`get_effective_classifications_bulk`) so a
    page of unclassified jobs does not add a query per job. ``result_data`` lets
    the listing hand over the payload it already parsed to pick those jobs.
    """
    row_data = dict(row)
    entry: dict[str, Any] = {
        "job_id": row_data["job_id"],
        "build_url": _row_build_url(row),
        "status": row_data["status"],
        "created_at": row_data["created_at"],
        "completed_at": row_data.get("completed_at"),
        "analysis_started_at": row_data.get("analysis_started_at"),
        "error": row_data.get("error", ""),
        "reviewed_count": row_data["reviewed_count"],
        "comment_count": row_data["comment_count"],
        "analysis_state": row_data.get("analysis_state") or ANALYSIS_STATE_ANALYZED,
    }
    if result_data is None:
        result_data = parse_result_json_lenient(
            row["result_json"], job_id=row["job_id"]
        )
    if result_data:
        entry["job_name"] = result_data.get("job_name", "")
        display_name = result_data.get("display_name") or ""
        if display_name:
            entry["display_name"] = display_name
        if "build_number" in result_data:
            entry["build_number"] = result_data["build_number"]
        if result_data.get("build_id"):
            entry["build_id"] = result_data["build_id"]
        entry["failure_count"] = count_all_failures(result_data)
        incomplete_count = len(
            incomplete_failures(
                result_data, overrides, analysis_state=entry["analysis_state"]
            )
        )
        if incomplete_count:
            entry["incomplete_count"] = incomplete_count
        child_jobs = result_data.get("child_job_analyses", [])
        if child_jobs:
            entry["child_job_count"] = len(child_jobs)
        if result_data.get("summary"):
            entry["summary"] = result_data["summary"]
        if result_data.get("error"):
            entry["error"] = result_data["error"]
        raw_tags = result_data.get("tags")
        if isinstance(raw_tags, list):
            entry["tags"] = [str(t) for t in raw_tags if isinstance(t, str) and t]
        # Expose submitted_by for ownership checks (delete permissions)
        request_params = result_data.get("request_params") or {}
        submitted_by = request_params.get("submitted_by", "")
        if submitted_by:
            entry["submitted_by"] = submitted_by
        analyzed_by = result_data.get("analyzed_by", "")
        if analyzed_by:
            entry["analyzed_by"] = analyzed_by
        # Test counts (zero for old jobs missing these keys)
        for count_key in ("passed_count", "skipped_count", "failed_count"):
            val = result_data.get(count_key, 0)
            if val:
                entry[count_key] = val
    return with_build_url_aliases(entry)


_DASHBOARD_BASE_SQL = """
    SELECT r.job_id, r.build_url, r.status, r.result_json,
        r.created_at, r.completed_at, r.analysis_started_at, r.error,
        COALESCE(r.analysis_state, 'analyzed') AS analysis_state,
        (SELECT COUNT(*) FROM failure_reviews fr
         WHERE fr.job_id = r.job_id AND fr.reviewed = 1) AS reviewed_count,
        (SELECT COUNT(*) FROM comments c
         WHERE c.job_id = r.job_id) AS comment_count
    FROM results r
"""


async def _parse_dashboard_rows(
    rows: Sequence[aiosqlite.Row],
) -> list[dict[str, Any]]:
    """Parse a dashboard page, reading overrides only where they can matter.

    An override can only *clear* an unclassified failure, never create one, so a
    job whose stored result has none has nothing for its override rows to
    change — and ``limit=0`` returns every job. The payload is parsed once here
    and handed to :func:`_parse_dashboard_row`.
    """
    parsed = [
        (row, parse_result_json_lenient(row["result_json"], job_id=row["job_id"]))
        for row in rows
    ]
    unclassified = [
        row["job_id"]
        for row, result_data in parsed
        if result_data
        and incomplete_failures(result_data, analysis_state=row["analysis_state"])
    ]
    overrides = await get_effective_classifications_bulk(unclassified)
    return [
        _parse_dashboard_row(row, overrides.get(row["job_id"]), result_data)
        for row, result_data in parsed
    ]


async def list_results_for_dashboard(
    limit: int = DEFAULT_DASHBOARD_LIMIT,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List analysis results with summary data for dashboard display.

    Unlike list_results, this function also extracts key fields from result_json
    for any row that has a stored result (job_name, build_number, failure_count).

    Args:
        limit: Maximum number of results to return.  ``0`` means no limit —
            all rows are returned.  Defaults to :data:`DEFAULT_DASHBOARD_LIMIT`.
        offset: Number of rows to skip (for pagination).

    Returns:
        List of result dictionaries enriched with summary data from result_json.
    """
    if limit < 0:
        raise ValueError("limit must be >= 0")

    async with _connect_db() as db:
        sql = _DASHBOARD_BASE_SQL + " ORDER BY r.created_at DESC"
        params: list[Any] = []
        if limit > 0:
            sql += " LIMIT ?"
            params.append(limit)
        elif offset > 0:
            # SQLite requires LIMIT before OFFSET; use -1 for unlimited
            sql += " LIMIT -1"
        if offset > 0:
            sql += " OFFSET ?"
            params.append(offset)
        cursor = await db.execute(sql, params)
        rows = await cursor.fetchall()
    return await _parse_dashboard_rows(rows)


#: Rows fetched per round-trip while scanning for incomplete analyses. The
#: scan stops as soon as ``limit`` matches are collected, so this only bounds
#: how much work one fetched batch can do.
_INCOMPLETE_SCAN_BATCH = 100

#: The API never asks for more matching jobs than this. The predicate reads
#: ``result_json``, so an unbounded request is an unbounded scan (#392).
MAX_INCOMPLETE_LIST_LIMIT = 500

#: Hard ceiling on rows one listing request may examine. ``limit`` bounds the
#: response, not the work: without this, a viewer could force a JSON parse of
#: the whole ``results`` table on every call (#392 denormalises the count so it
#: becomes an indexed query instead).
_INCOMPLETE_SCAN_MAX_ROWS = 5000


async def list_incomplete_analyses(limit: int = 100) -> dict[str, Any]:
    """List jobs holding failures with no usable classification.

    Newest first, review overrides applied — the same effective-classification
    predicate as the result payload and the dashboard. Only rows whose stored
    result actually contains such a failure are returned, so ``limit`` counts
    matching jobs rather than scanned rows.

    Cost is proportional to the rows visited, not to ``limit``: the predicate
    is derived from ``result_json`` (an unindexed JSON column) with overrides in
    another table, so there is no index to seek on. Rows are streamed in
    batches of :data:`_INCOMPLETE_SCAN_BATCH`; overrides for the candidates in
    a batch are fetched with one chunked lookup, never one query per job. The
    scan stops as soon as ``limit`` matches are collected or
    :data:`_INCOMPLETE_SCAN_MAX_ROWS` rows have been examined, whichever comes
    first. Denormalising the count onto ``results`` is what would turn this
    into one indexed query (issue #392).

    Args:
        limit: Maximum number of matching jobs to return.  ``0`` means no
            limit, i.e. scan every row up to the scan ceiling.

    Returns:
        Dict with ``jobs`` (the matching rows), ``truncated`` (``True`` when a
        next row actually exists beyond what was returned, so more matching
        jobs may exist; a listing that ends exactly at ``limit`` or at the scan
        ceiling is complete, not truncated), ``truncated_by``
        (``"limit"`` or ``"scan_ceiling"``, the cause of ``truncated``; ``None``
        when not truncated) and ``scanned`` (rows examined). There is
        deliberately no total: counting every match would require the
        full-table scan this bound exists to prevent.
    """
    if limit < 0:
        raise ValueError("limit must be >= 0")

    jobs: list[dict[str, Any]] = []
    visited = 0
    truncated_by: str | None = None
    # Candidates left unexamined in the batch where ``limit`` was reached: they
    # are possible next rows, so the lookahead below must not deny them.
    pending_candidates = 0
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT job_id, result_json, COALESCE(analysis_state, 'analyzed') "
            "AS analysis_state FROM results "
            "WHERE result_json IS NOT NULL ORDER BY created_at DESC"
        )
        while visited < _INCOMPLETE_SCAN_MAX_ROWS:
            rows = await cursor.fetchmany(_INCOMPLETE_SCAN_BATCH)
            if not rows:
                break
            candidates: list[tuple[Any, dict[str, Any], list[str]]] = []
            for row in rows:
                visited += 1
                # Lenient: one result written by a newer build must not abort
                # the whole listing.
                result_data = parse_result_json_lenient(
                    row["result_json"], job_id=row["job_id"]
                )
                if not result_data:
                    continue
                test_names = incomplete_failures(
                    result_data, analysis_state=row["analysis_state"]
                )
                if test_names:
                    candidates.append((row, result_data, test_names))

            # One chunked lookup for the whole batch instead of one per job.
            overrides_by_job = await get_effective_classifications_bulk(
                [row["job_id"] for row, _result_data, _names in candidates]
            )
            for position, (row, result_data, test_names) in enumerate(candidates):
                overrides = overrides_by_job.get(row["job_id"])
                if overrides:
                    test_names = incomplete_failures(
                        result_data,
                        overrides,
                        analysis_state=row["analysis_state"],
                    )
                if not test_names:
                    continue
                jobs.append(
                    {
                        "job_id": row["job_id"],
                        "job_name": result_data.get("job_name", ""),
                        "build_number": result_data.get("build_number", 0),
                        "build_id": result_data.get("build_id", ""),
                        "incomplete_count": len(test_names),
                        "test_names": test_names,
                    }
                )
                if limit and len(jobs) >= limit:
                    truncated_by = "limit"
                    pending_candidates = len(candidates) - position - 1
                    break
            if truncated_by:
                break
        else:
            # Stopped at the scan ceiling with rows still unexamined.
            truncated_by = "scan_ceiling"
        if (
            truncated_by
            and not pending_candidates
            # One-row lookahead: reaching ``limit`` (or the ceiling) does not
            # prove a leftover row -- the listing may end exactly there. Only a
            # row still in the stream does, and it is never parsed (#399).
            and await cursor.fetchone() is None
        ):
            truncated_by = None
    return {
        "jobs": jobs,
        "truncated": truncated_by is not None,
        "truncated_by": truncated_by,
        "scanned": visited,
    }


async def list_results_for_dashboard_filtered(
    *,
    filters: JobFilters | None = None,
    job_names: set[str] | None = None,
    exclude_job_names: set[str] | None = None,
    search: str = "",
    status: list[str] | None = None,
    date_from: str = "",
    date_to: str = "",
    review_status: str = "all",
    analysis_state: str = "",
    test_result: str = "",
    submitters: set[str] | None = None,
    test_name: str = "",
    test_name_mode: str = "contains",
    limit: int = DEFAULT_DASHBOARD_LIMIT,
    offset: int = 0,
    tag_facets: Sequence[TagFacet] | None = None,
) -> dict[str, Any]:
    """List dashboard results with filters applied in SQL before LIMIT.

    Filters are pushed into the SQL query via :func:`compile_job_filter_sql`
    so the LIMIT applies to the **filtered** set, not before filtering.
    Callers should prefer passing a canonical :class:`JobFilters` instance via
    *filters*; the legacy keyword arguments remain supported for direct
    storage callers.
    """
    if limit < 0:
        raise ValueError("limit must be >= 0")

    effective = filters or JobFilters.from_values(
        search=search,
        status=status,
        date_from=date_from,
        date_to=date_to,
        review_status=review_status,
        analysis_state=analysis_state,
        test_result=test_result,
        submitters=submitters,
        test_name=test_name,
        test_name_mode=test_name_mode,
        split_csv=False,
    )
    active_facets = (
        tag_facets if tag_facets is not None else get_settings().parsed_tag_facets
    )
    compiled = compile_job_filter_sql(
        effective,
        job_name_col="r.job_name",
        job_id_col="r.job_id",
        date_col="r.created_at",
        results_alias="r",
        results_join_mode="none",
        ungrouped_label_mode="and",
        tag_facets=active_facets,
    )
    conditions = list(compiled.conditions)
    params = list(compiled.params)

    if job_names is not None:
        if not job_names:
            # No matching job names from caller-provided include set — return empty
            return {"jobs": [], "total": 0}
        names_list = sorted(job_names)
        placeholders = ", ".join("?" for _ in names_list)
        conditions.append(f"r.job_name IN ({placeholders})")
        params.extend(names_list)

    if exclude_job_names:
        exclude_list = sorted(exclude_job_names)
        placeholders = ", ".join("?" for _ in exclude_list)
        conditions.append(f"(r.job_name IS NULL OR r.job_name NOT IN ({placeholders}))")
        params.extend(exclude_list)

    where = " WHERE " + " AND ".join(conditions) if conditions else ""

    async with _connect_db() as db:
        # Count total matching rows
        count_sql = f"SELECT COUNT(*) FROM results r{compiled.meta_join}{where}"
        cursor = await db.execute(count_sql, params)
        total = (await cursor.fetchone())[0]

        # Fetch paginated results
        sql = (
            _DASHBOARD_BASE_SQL
            + compiled.meta_join
            + where
            + " ORDER BY r.created_at DESC"
        )
        fetch_params = list(params)
        if limit > 0:
            sql += " LIMIT ?"
            fetch_params.append(limit)
        elif offset > 0:
            # SQLite requires LIMIT before OFFSET; use -1 for unlimited
            sql += " LIMIT -1"
        if offset > 0:
            sql += " OFFSET ?"
            fetch_params.append(offset)

        cursor = await db.execute(sql, fetch_params)
        rows = await cursor.fetchall()

    return {"jobs": await _parse_dashboard_rows(rows), "total": total}


async def list_failed_test_names(
    search: str = "", limit: int = 20
) -> list[dict[str, Any]]:
    """Top failing test names matching *search*, most frequent first.

    This is the typeahead's query: an aggregate over ``test_entries``, not the
    job filter (which joins jobs to their failing entries). The ``failure_count``
    alias is set here so no handler renames it. Empty *search* returns the top
    names overall; a call never returns more than *limit* rows.
    """
    if limit < 1:
        raise ValueError("limit must be >= 1")
    pattern = _test_name_pattern("contains", search)
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT test_name, COUNT(*) AS failure_count FROM test_entries"
            " WHERE status = 'failed' AND lower(test_name) LIKE lower(?) ESCAPE '\\'"
            " GROUP BY test_name"
            " ORDER BY failure_count DESC, test_name ASC LIMIT ?",
            (pattern, limit),
        )
        rows = await cursor.fetchall()
    return [
        {"test_name": row["test_name"], "failure_count": row["failure_count"]}
        for row in rows
    ]


async def list_dashboard_submitters() -> list[str]:
    """Return the distinct submitted_by names shown on the dashboard.

    Every stored name is listed — no row window, so an old name is never dropped
    from the picker. Names are deduped on the same ASCII fold the filter uses (so
    ``Yuli``/``yuli`` collapse to one option), blank and over-long values are
    dropped, and the result is sorted case-insensitively. DISTINCT is answered by
    ``idx_results_submitted_by``, so no result JSON is decoded per row.
    """
    async with _connect_db() as db:
        cursor = await db.execute(_SUBMITTER_LIST_SQL)
        rows = await cursor.fetchall()
    picked: dict[str, str] = {}
    dropped = 0
    for row in rows:
        name = row["name"]
        if not name:
            continue
        if len(name) > MAX_SUBMITTED_BY_LENGTH:
            dropped += 1
            continue
        # First spelling in BINARY order wins, the same choice MIN() made.
        picked.setdefault(_ascii_fold(name), name)
    if dropped:
        logger.debug(
            "Skipped %d stored submitted_by value(s) longer than %d characters",
            dropped,
            MAX_SUBMITTED_BY_LENGTH,
        )
    return sorted(picked.values(), key=_ascii_fold)


async def _load_result_row_in_db(
    db: aiosqlite.Connection,
    job_id: str,
    *,
    skip_json_if_job_name: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    """Load denormalized ``job_name`` and leniently parsed ``result_json`` for *job_id*.

    When *skip_json_if_job_name* is True and the denormalized ``job_name`` column
    is already non-empty, returns ``(job_name, None)`` without decompressing
    ``result_json``.
    """
    cursor = await db.execute(
        "SELECT job_name, result_json FROM results WHERE job_id = ? LIMIT 1",
        (job_id,),
    )
    row = await cursor.fetchone()
    if not row:
        return "", None
    stored_job_name = row["job_name"] if isinstance(row["job_name"], str) else ""
    if skip_json_if_job_name and stored_job_name:
        return stored_job_name, None
    return stored_job_name, parse_result_json_lenient(row["result_json"], job_id=job_id)


def _scoped_result_failures(
    result_data: dict[str, Any],
    child_job_name: str,
    child_build_number: int,
) -> list[tuple[dict[str, Any], str, int]]:
    """Return ``(failure, child_job_name, child_build_number)`` entries matching a scope.

    Mirrors :func:`_child_scope_sql` across its three modes:
    - ``child_job_name`` + ``child_build_number > 0`` -> specific child build.
    - ``child_job_name`` + ``child_build_number == 0`` -> wildcard (name only, any build).
    - No ``child_job_name`` -> top-level failures (empty name, build 0).
    """
    scoped: list[tuple[dict[str, Any], str, int]] = []
    for failure, c_job, raw_c_build in _iter_all_failures(result_data):
        if not isinstance(failure, dict):
            continue
        tn = failure.get("test_name")
        if not isinstance(tn, str) or not tn:
            continue
        c_build = _coerce_sqlite_build_number(raw_c_build)
        if child_job_name and child_build_number > 0:
            if c_job != child_job_name or c_build != child_build_number:
                continue
        elif child_job_name:
            if c_job != child_job_name:
                continue
        else:
            if c_job != "" or c_build != 0:
                continue
        scoped.append((failure, c_job, c_build))
    return scoped


async def get_parent_job_name_for_test(test_name: str, job_id: str = "") -> str:
    """Look up the parent pipeline job name for a test from failure_history or results.

    Checks ``failure_history`` first and falls back to ``results`` (preferring the
    denormalized ``results.job_name`` column before decoding ``result_json``) when
    no non-empty ``job_name`` exists in ``failure_history`` (e.g. ingest-only
    ``POST /submit`` jobs or in-progress analyses).

    Args:
        test_name: The test name to look up.
        job_id: When provided, scopes the lookup to a specific analysis job
                to avoid cross-job leakage.
    """
    async with _connect_db() as db:
        if job_id:
            query = (
                "SELECT job_name FROM failure_history "
                "WHERE test_name = ? AND job_id = ? "
                "ORDER BY analyzed_at DESC, id DESC LIMIT 1"
            )
            params: tuple[Any, ...] = (test_name, job_id)
        else:
            query = (
                "SELECT job_name FROM failure_history "
                "WHERE test_name = ? "
                "ORDER BY analyzed_at DESC, id DESC LIMIT 1"
            )
            params = (test_name,)
        cursor = await db.execute(query, params)
        row = await cursor.fetchone()
        if row and row[0]:
            return row[0]
        if job_id:
            stored_job_name, parsed = await _load_result_row_in_db(
                db, job_id, skip_json_if_job_name=True
            )
            if stored_job_name:
                return stored_job_name
            if isinstance(parsed, dict) and isinstance(parsed.get("job_name"), str):
                return parsed["job_name"]
        return ""


async def set_test_classification(
    test_name: str,
    classification: str,
    *,
    job_id: str,
    reason: str = "",
    job_name: str = "",
    parent_job_name: str = "",
    created_by: str = "",
    references: str = "",
    child_build_number: int = 0,
    visible: int = 1,
) -> int:
    """Set a pattern classification for a test (e.g., FLAKY, REGRESSION).

    Despite the parameter name ``classification``, the value is actually
    stored in the ``pattern`` column (two-axis system).  The parameter
    name is kept for backward compatibility with the API contract.

    Can be set by the AI during analysis or by humans.

    Args:
        classification: Pattern label (NEW, REGRESSION, FLAKY, etc.).
        job_id: Required — scopes the classification to a specific analysis job.
        visible: Whether the classification is immediately visible.
            Set to 0 during AI analysis; revealed after analysis completes.
    """
    if classification not in PATTERN_CLASSIFICATIONS:
        raise ValueError(
            f"Invalid pattern classification: {classification}. "
            f"Valid: {', '.join(sorted(PATTERN_CLASSIFICATIONS))}"
        )
    if visible not in (0, 1):
        raise ValueError(f"visible must be 0 or 1, got {visible}")
    if not job_id or not job_id.strip():
        raise ValueError("job_id is required for test classification")
    _validate_child_identifier_pairing(job_name, child_build_number)
    logger.debug(
        f"set_test_classification: test_name={test_name}, classification={classification}, "
        f"parent_job_name={parent_job_name}, job_id={job_id}, visible={visible}"
    )
    async with _connect_db() as db:
        cursor = await db.execute(
            "INSERT INTO test_classifications"
            " (test_name, job_name, parent_job_name, classification,"
            " pattern, reason, references_info, created_by, job_id,"
            " child_build_number, visible) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                test_name,
                job_name,
                parent_job_name,
                "",  # classification column empty — history analysis only sets pattern
                classification,  # pattern column gets the pattern label
                reason,
                references,
                created_by,
                job_id,
                child_build_number,
                visible,
            ),
        )

        await db.commit()
        return cursor.lastrowid


async def get_test_classifications(
    test_name: str = "",
    classification: str = "",
    job_name: str = "",
    parent_job_name: str = "",
    job_id: str = "",
) -> list[dict[str, Any]]:
    """Get visible test classifications in the primary (override) domain.

    Only returns classifications with visible=1 **and** a primary
    classification (CODE ISSUE / PRODUCT BUG).  History-system labels
    (FLAKY, REGRESSION, etc.) written by ``set_test_classification()``
    are intentionally excluded because they belong to the history
    domain and are consumed via ``failure_history`` queries (e.g.
    ``get_all_failures()``, ``get_test_history()``), not here.

    The ``_PRIMARY_CLASSIFICATIONS_SQL`` filter is intentional: the
    ``POST /history/classify`` endpoint writes history labels that are
    never meant to appear in this reader.  History labels are consumed
    via ``GET /history/failures`` instead.

    During AI analysis, classifications are created with visible=0 and
    revealed after analysis completes via make_classifications_visible().
    """
    logger.debug(
        f"get_test_classifications: test_name={test_name!r}, classification={classification!r}, "
        f"job_name={job_name!r}, parent_job_name={parent_job_name!r}, job_id={job_id!r}"
    )
    conditions = [
        "tc.visible = 1",
        f"tc.classification IN {_PRIMARY_CLASSIFICATIONS_SQL}",
    ]
    params: list[str] = []

    if test_name:
        conditions.append("tc.test_name = ?")
        params.append(test_name)
    if classification:
        conditions.append("tc.classification = ?")
        params.append(classification)
    if job_name:
        conditions.append("tc.job_name = ?")
        params.append(job_name)
    if parent_job_name:
        conditions.append("tc.parent_job_name = ?")
        params.append(parent_job_name)
    if job_id:
        conditions.append("tc.job_id = ?")
        params.append(job_id)

    where = " AND ".join(conditions)

    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT tc.id, tc.test_name, tc.job_name, tc.parent_job_name, tc.classification, "
            f"tc.reason, tc.references_info, tc.created_by, tc.job_id, tc.child_build_number, "
            f"tc.created_at, tc.error_signature, tc.error_signature_v2, tc.is_carried_forward "
            f"FROM test_classifications tc "
            f"WHERE {where} "
            f"ORDER BY tc.created_at DESC, tc.id DESC",
            params,
        )
        rows = await cursor.fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["is_carried_forward"] = bool(item["is_carried_forward"])
            result.append(item)
        logger.debug(f"get_test_classifications: count={len(result)}")
        return result


async def make_classifications_visible(job_id: str) -> None:
    """Make all classifications for a job visible after analysis completes.

    failure_history.classification is NOT updated — it always retains the
    original AI classification.  The effective classification is resolved
    at query time via test_classifications.
    """
    async with _connect_db() as db:
        result = await db.execute(
            "UPDATE test_classifications SET visible = 1 WHERE job_id = ? AND visible = 0",
            (job_id,),
        )
        await db.commit()
    logger.debug(
        f"make_classifications_visible: job_id={job_id}, revealed={result.rowcount} classifications"
    )


async def get_all_failures(
    search: str = "",
    job_name: str = "",
    classification: str = "",
    limit: int = 50,
    offset: int = 0,
    date_from: str = "",
    date_to: str = "",
) -> dict[str, Any]:
    """Get paginated failure history with optional filters.

    Returns dict with 'failures' list and 'total' count.

    Args:
        search: Free-text search across test_name, error_message, job_name, and child_job_name.
        job_name: Exact match filter on top-level job_name or child_job_name.
        classification: Exact match filter on classification column.
        limit: Maximum number of rows to return.
        offset: Number of rows to skip for pagination.
        date_from: Filter failures on or after this date (YYYY-MM-DD).
        date_to: Filter failures on or before this date (YYYY-MM-DD).

    Returns:
        Dict with ``failures`` (list of row dicts) and ``total`` (int).
    """
    logger.debug(
        f"get_all_failures: search={search!r}, "
        f"job_name={job_name!r}, "
        f"classification={classification!r}, "
        f"limit={limit}, offset={offset}, "
        f"date_from={date_from!r}, date_to={date_to!r}"
    )
    conditions: list[str] = []
    params: list[str | int] = []

    if search:
        pattern = f"%{_like_escape(search)}%"
        conditions.append(
            "(fh.test_name LIKE ? ESCAPE '\\' OR fh.error_message LIKE ? ESCAPE '\\' "
            "OR fh.job_name LIKE ? ESCAPE '\\' OR fh.child_job_name LIKE ? ESCAPE '\\')"
        )
        params.extend([pattern, pattern, pattern, pattern])
    if job_name:
        job_pred, job_params = _job_name_scope_filter(job_name)
        conditions.append(job_pred)
        params.extend(job_params)
    if classification:
        conditions.append("COALESCE(tc_latest.classification, fh.classification) = ?")
        params.append(classification)

    _build_date_filter("fh.analyzed_at", date_from, date_to, conditions, params)

    where = " AND ".join(conditions) if conditions else "1=1"

    async with _connect_db() as db:
        # Get total count
        cursor = await db.execute(
            f"SELECT COUNT(*) FROM failure_history fh {_TC_LATEST_JOIN} WHERE {where}",
            params,
        )
        total = (await cursor.fetchone())[0]

        # Get paginated results
        cursor = await db.execute(
            f"SELECT fh.id, fh.job_id, fh.job_name, fh.build_number, fh.build_id, fh.test_name, "
            f"fh.error_message, fh.error_signature, fh.error_signature_v2, "
            f"COALESCE(tc_latest.classification, fh.classification) AS classification, "
            f"fh.child_job_name, fh.child_build_number, fh.analyzed_at "
            f"FROM failure_history fh"
            f" {_TC_LATEST_JOIN}"
            f" WHERE {where} ORDER BY fh.analyzed_at DESC, fh.id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        rows = await cursor.fetchall()
        logger.debug(f"get_all_failures: total={total}, returned={len(rows)}")
        return {
            "failures": [dict(row) for row in rows],
            "total": total,
        }


# Each entry is a job-SET predicate: ``{jobs}`` is replaced by a placeholder list,
# so the same spec serves one job (delete) and a filtered id list (preview). The
# fragment is a module constant with exactly one ``{jobs}`` slot — never user text.
# Order matters: children before ``test_entries``, and ``results`` last (its
# ``rowcount`` is the caller's "did this job exist"). FKs are not enabled, so this
# order is the only guard.
_JOB_SCOPED_DELETES: tuple[tuple[str, str], ...] = (
    (
        "mention_reads",
        "comment_id IN (SELECT id FROM comments WHERE job_id IN ({jobs}))",
    ),
    ("comments", "job_id IN ({jobs})"),
    ("failure_reviews", "job_id IN ({jobs})"),
    ("failure_history", "job_id IN ({jobs})"),
    ("test_classifications", "job_id IN ({jobs})"),
    ("ai_token_usage", "job_id IN ({jobs})"),
    ("chat_messages", "job_id IN ({jobs})"),
    ("test_entries", "job_id IN ({jobs})"),
    ("result_child_jobs", "job_id IN ({jobs})"),
    ("result_metadata_labels", "job_id IN ({jobs})"),
    ("result_metadata", "job_id IN ({jobs})"),
    ("tracked_in_links", "job_id IN ({jobs})"),
    ("custom_action_links", "job_id IN ({jobs})"),
    ("issue_attachments", "job_id != '' AND job_id IN ({jobs})"),
)
# ``results`` is deleted last, separately: its rowcount is the caller's "did this
# job exist" answer.


def _jobs_placeholder(count: int) -> str:
    """``?,?,?`` for *count* bound ids — never interpolated text."""
    return ",".join("?" * count)


async def _delete_job_rows(db: aiosqlite.Connection, job_id: str) -> bool:
    """Delete all rows for a job across related tables. Returns True if the job existed."""
    for table, predicate in _JOB_SCOPED_DELETES:
        if table == "chat_messages":
            # Revoke (never delete) the job->sidecar-session links first: the
            # tombstone is what makes the session cleanup drop them.
            await _revoke_chat_session_sources(db, "job_id = ?", (job_id,))
        await db.execute(
            f"DELETE FROM {table} WHERE {predicate.format(jobs='?')}", (job_id,)
        )
    cursor = await db.execute("DELETE FROM results WHERE job_id = ?", (job_id,))
    return cursor.rowcount > 0


async def save_test_entries(
    job_id: str,
    entries: list[dict[str, Any]],
    child_job_name: str = "",
    child_build_number: int = 0,
) -> None:
    """Save test entries (passed/skipped/failed) for a job.

    Uses idempotent delete-then-insert pattern (same as populate_failure_history).

    Args:
        job_id: The analysis job ID.
        entries: List of dicts with keys: test_name, duration, status.
        child_job_name: Child job name (empty for top-level).
        child_build_number: Child build number (0 for top-level).
    """
    async with _connect_db() as db:
        # Delete existing entries for this scope (idempotent upsert).
        # Empty *entries* still deletes so a later empty refetch cannot leave
        # stale rows that disagree with cached counts.
        await db.execute(
            "DELETE FROM test_entries WHERE job_id = ? AND child_job_name = ? AND child_build_number = ?",
            (job_id, child_job_name, child_build_number),
        )
        if not entries:
            await db.commit()
            return
        # Batch insert
        await db.executemany(
            "INSERT INTO test_entries (job_id, child_job_name, child_build_number, test_name, duration, status) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                _test_entry_row(job_id, child_job_name, child_build_number, e)
                for e in entries
            ],
        )
        await db.commit()


def _test_entry_row(
    job_id: str,
    child_job_name: str,
    child_build_number: int,
    entry: dict[str, Any],
) -> tuple[Any, ...]:
    return (
        job_id,
        child_job_name,
        child_build_number,
        entry.get("test_name", ""),
        entry.get("duration", 0.0),
        entry.get("status", ""),
    )


async def replace_job_test_entries(
    job_id: str,
    top_entries: list[dict[str, Any]],
    child_scopes: list[tuple[str, int, list[dict[str, Any]]]] | None = None,
) -> None:
    """Replace every stored test-entry row for a job with the latest snapshot."""
    rows: list[tuple[Any, ...]] = [
        _test_entry_row(job_id, "", 0, entry) for entry in top_entries
    ]
    for child_job_name, child_build_number, entries in child_scopes or []:
        rows.extend(
            _test_entry_row(job_id, child_job_name, child_build_number, entry)
            for entry in entries
        )
    async with _connect_db() as db:
        await db.execute("DELETE FROM test_entries WHERE job_id = ?", (job_id,))
        if rows:
            await db.executemany(
                "INSERT INTO test_entries "
                "(job_id, child_job_name, child_build_number, test_name, duration, status) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
        await db.commit()


async def get_test_entries(
    job_id: str,
    *,
    status: list[str] | None = None,
    child_job_name: str | None = None,
    child_build_number: int | None = None,
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """Get paginated test entries for a job.

    Args:
        job_id: The analysis job ID.
        status: Filter by status values (passed, skipped, failed). None = all.
        child_job_name: Filter by child job name. None = all children.
        child_build_number: Filter by child build number. None = all.
        offset: Pagination offset.
        limit: Page size (max 200).

    Returns:
        Dict with entries, total, offset, limit, has_more.
    """
    limit = min(limit, 200)
    conditions = ["job_id = ?"]
    params: list[Any] = [job_id]

    if status:
        placeholders = ", ".join("?" for _ in status)
        conditions.append(f"status IN ({placeholders})")
        params.extend(status)

    if child_job_name is not None:
        conditions.append("child_job_name = ?")
        params.append(child_job_name)
        if child_build_number is not None:
            conditions.append("child_build_number = ?")
            params.append(child_build_number)

    where = " AND ".join(conditions)

    async with _connect_db() as db:
        # Get total count
        cursor = await db.execute(
            f"SELECT COUNT(*) FROM test_entries WHERE {where}", params
        )
        row = await cursor.fetchone()
        total = row[0] if row else 0

        # Get page
        cursor = await db.execute(
            f"SELECT test_name, duration, status FROM test_entries WHERE {where} "
            f"ORDER BY id LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        rows = await cursor.fetchall()

    entries = [{"test_name": r[0], "duration": r[1], "status": r[2]} for r in rows]
    return {
        "entries": entries,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + limit < total,
    }


async def delete_job(job_id: str) -> bool:
    """Delete an analyzed job and all its related data."""
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        job_existed = await _delete_job_rows(db, job_id)
        await db.commit()
        return job_existed


async def _delete_skip_reason(
    db: aiosqlite.Connection,
    job_id: str,
    *,
    require_ended: bool,
    is_protected: Callable[[str], bool] | None,
) -> str:
    """Why *job_id* must not be deleted now, or ``""`` when it may be."""
    if is_protected is not None and is_protected(job_id):
        return "busy"  # a live analysis, chat turn or per-failure re-analysis
    if not require_ended:
        # The shipped endpoints delete exactly what they named (a running job
        # included), so only the protection check above applies.
        return ""
    row = await (
        await db.execute("SELECT status FROM results WHERE job_id = ?", (job_id,))
    ).fetchone()
    if row is None:
        return "not found"
    return "" if row["status"] in ENDED_STATUSES else "not ended"


async def delete_jobs_bulk(
    job_ids: list[str],
    *,
    require_ended: bool = False,
    is_protected: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Delete multiple jobs and all their related data in a single transaction.

    Returns dict with 'deleted' (list of successfully deleted job_ids) and
    'failed' (list of dicts with 'job_id' and 'reason' for failures).

    ``require_ended`` re-checks the status inside the deleting transaction, so a
    job re-analysed between selection and deletion is skipped (``not ended``)
    instead of pulled from under a live analysis. ``is_protected`` is the same
    guard for work no status shows. Both default off, which is what the shipped
    delete endpoints do: they delete exactly what they named.
    """
    deleted = []
    failed = []
    # Preserve order while dropping duplicates
    unique_ids = list(dict.fromkeys(job_ids))
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            for idx, job_id in enumerate(unique_ids):
                savepoint = f"delete_job_{idx}"
                await db.execute(f"SAVEPOINT {savepoint}")
                try:
                    skip_reason = await _delete_skip_reason(
                        db,
                        job_id,
                        require_ended=require_ended,
                        is_protected=is_protected,
                    )
                    if skip_reason:
                        failed.append({"job_id": job_id, "reason": skip_reason})
                    elif await _delete_job_rows(db, job_id):
                        deleted.append(job_id)
                    else:
                        failed.append({"job_id": job_id, "reason": "not found"})
                    await db.execute(f"RELEASE SAVEPOINT {savepoint}")
                except Exception:
                    logger.exception("delete_jobs_bulk: failed to delete %s", job_id)
                    await db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    await db.execute(f"RELEASE SAVEPOINT {savepoint}")
                    failed.append({"job_id": job_id, "reason": "deletion failed"})
            await db.commit()
        except Exception:
            await db.execute("ROLLBACK")
            raise
    return {"deleted": deleted, "failed": failed, "total": len(unique_ids)}


# --- Results retention (#455) ---

# One job is ~10 indexed DELETEs, so 50 jobs is ~500 statements — a hold well
# inside the 5 s ``busy_timeout`` that keeps a live analysis from seeing
# ``database is locked``.
_RESULTS_RETENTION_BATCH_SIZE = 50
# Bounds one run's memory and wall time. Above the known prod scale, so a first
# run finishes in one pass; a larger backlog drains over the next hourly wakes.
_RESULTS_RETENTION_MAX_PER_RUN = 20000
# delete_jobs_bulk reasons that mean "correctly left alone", not "failed".
_DELETE_SKIPPED_REASONS = frozenset({"not found", "not ended", "busy"})
# When the job last did any work. Unqualified on purpose: it is interpolated into
# statements that select ``FROM results`` with no alias.
_RESULTS_ACTIVITY_TS = "COALESCE(analysis_started_at, created_at)"
# A live analysis and an ingest-only job are never candidates. Built FROM
# ENDED_STATUSES so growing that tuple cannot silently break these statements.
_RETAINABLE_WHERE = (
    "status IN (" + ", ".join("?" * len(ENDED_STATUSES)) + ")"
    " AND COALESCE(analysis_state, 'analyzed') = 'analyzed'"
)


def _results_retention_candidates_sql(
    retention_days: int, max_rows: int
) -> tuple[str, list[Any]]:
    """``SELECT job_id`` over the jobs retention may delete — one column.

    Two rules, unioned; each is emitted ONLY when its own limit is > 0, because a
    disabled limit must contribute nothing rather than an empty keep-set. Both
    restrict to :data:`_RETAINABLE_WHERE` and require a non-NULL ``created_at``, so
    an in-progress, submitted or undatable row is never a candidate.

    One column, because both callers use it as ``WHERE job_id IN (<this>)``.
    """
    rules: list[str] = []
    params: list[Any] = []
    if retention_days > 0:
        cutoff = (datetime.now(UTC) - timedelta(days=retention_days)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        rules.append(
            "SELECT job_id FROM results WHERE created_at IS NOT NULL"
            f" AND created_at < ? AND {_RESULTS_ACTIVITY_TS} < ? AND {_RETAINABLE_WHERE}"
        )
        params.extend([cutoff, cutoff, *ENDED_STATUSES])
    if max_rows > 0:
        # The keep-set repeats ``_RETAINABLE_WHERE`` on purpose: counting
        # submitted and in-progress rows would let them occupy every keep slot.
        # The ``created_at IS NOT NULL`` is repeated for the same reason: an
        # undated job is never a candidate, so holding a slot for it would delete
        # a dated job the cap was meant to keep.
        rules.append(
            "SELECT job_id FROM results WHERE created_at IS NOT NULL"
            f" AND {_RETAINABLE_WHERE} AND job_id NOT IN ("
            f"SELECT job_id FROM results WHERE created_at IS NOT NULL"
            f" AND {_RETAINABLE_WHERE}"
            f" ORDER BY {_RESULTS_ACTIVITY_TS} DESC, job_id DESC LIMIT ?)"
        )
        params.extend([*ENDED_STATUSES, *ENDED_STATUSES, max_rows])
    return " UNION ".join(rules), params


async def _retention_candidate_rows(
    retention_days: int,
    max_rows: int,
    exclude: Collection[str],
    max_per_run: int,
) -> list[tuple[str, str]]:
    """``(job_id, created_at)`` for candidates, oldest activity first.

    One extra row is fetched and dropped by the caller, which is what makes the
    candidate count and ``truncated`` computable without a second query.
    """
    candidate_sql, params = _results_retention_candidates_sql(retention_days, max_rows)
    query = f"SELECT job_id, created_at FROM results WHERE job_id IN ({candidate_sql})"
    bound = list(params)
    if exclude:
        # An empty exclude emits no clause at all: ``NOT IN ()`` is a SQLite
        # syntax error and the empty set is the normal case.
        query += f" AND job_id NOT IN ({_jobs_placeholder(len(exclude))})"
        bound.extend(exclude)
    query += f" ORDER BY {_RESULTS_ACTIVITY_TS} ASC, job_id ASC LIMIT ?"
    bound.append(max_per_run + 1)
    async with _connect_db() as db:
        rows = await (await db.execute(query, bound)).fetchall()
    return [(str(row[0]), str(row[1] or "")) for row in rows]


async def _count_job_scoped_rows(
    db: aiosqlite.Connection, job_ids: list[str]
) -> dict[str, int]:
    """Rows the deletion spec would remove for *job_ids*, table by table.

    Counted in chunks: SQLite refuses more than 32 766 bound variables, and a dry
    run over a larger database must answer with a number, not fail on exactly the
    population retention exists for.
    """
    counts = {table: 0 for table, _ in _JOB_SCOPED_DELETES}
    counts["results"] = 0
    spec = [*_JOB_SCOPED_DELETES, ("results", "job_id IN ({jobs})")]
    for start in range(0, len(job_ids), _RESULTS_RETENTION_BATCH_SIZE):
        chunk = job_ids[start : start + _RESULTS_RETENTION_BATCH_SIZE]
        jobs = _jobs_placeholder(len(chunk))
        for table, predicate in spec:
            count = await (
                await db.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {predicate.format(jobs=jobs)}",
                    chunk,
                )
            ).fetchone()
            counts[table] += int(count[0]) if count else 0
    return counts


async def preview_results_retention(
    retention_days: int = 0,
    max_rows: int = 0,
    exclude: Collection[str] = (),
    is_protected: Callable[[str], bool] | None = None,
    max_per_run: int = _RESULTS_RETENTION_MAX_PER_RUN,
) -> dict[str, Any]:
    """Read-only: what retention would delete right now, table by table.

    Takes the same three bounds the pass takes — ``exclude``, ``is_protected``
    and ``max_per_run`` — so the dry run is a promise the prune can keep. No
    writes, no audit row.
    """
    preview: dict[str, Any] = {
        "enabled": retention_days > 0 or max_rows > 0,
        "retention_days": retention_days,
        "max_rows": max_rows,
        "jobs": 0,
        "truncated": False,
        "oldest_created_at": "",
        "newest_created_at": "",
        "rows": {},
    }
    if not preview["enabled"]:
        return preview
    rows = await _retention_candidate_rows(
        retention_days, max_rows, exclude, max_per_run
    )
    preview["truncated"] = len(rows) > max_per_run
    rows = rows[:max_per_run]
    selected = [
        (job_id, created_at)
        for job_id, created_at in rows
        if not (is_protected is not None and is_protected(job_id))
    ]
    preview["jobs"] = len(selected)
    stamps = sorted(created_at for _, created_at in selected if created_at)
    if stamps:
        preview["oldest_created_at"] = stamps[0]
        preview["newest_created_at"] = stamps[-1]
    async with _connect_db() as db:
        preview["rows"] = await _count_job_scoped_rows(
            db, [job_id for job_id, _ in selected]
        )
    return preview


async def prune_results(
    retention_days: int = 0,
    max_rows: int = 0,
    batch_size: int = _RESULTS_RETENTION_BATCH_SIZE,
    max_per_run: int = _RESULTS_RETENTION_MAX_PER_RUN,
    exclude: Collection[str] = (),
    is_protected: Callable[[str], bool] | None = None,
    prepare: Callable[[list[str]], Awaitable[Mapping[str, str]]] | None = None,
    finish: (
        Callable[[list[str], list[str], Mapping[str, str]], Awaitable[list[str]]] | None
    ) = None,
    around_chunk: (
        Callable[[list[str]], AbstractAsyncContextManager[Any]] | None
    ) = None,
    stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Delete the jobs retention names, oldest first, in bounded batches.

    Returns ``{"deleted": int, "deleted_ids": list[str], "skipped": int,
    "failed": [{"job_id", "reason"}], "cleanup_failed": list[str],
    "candidates": int, "batches": int, "truncated": bool, "error": str,
    "oldest_deleted_at": str, "newest_deleted_at": str}``.

    ``prepare``/``finish`` are the caller's post-delete hooks: the first reads
    what is needed before the rows go (a failure aborts the chunk, nothing
    deleted), the second runs after the commit (a failure is a *cleanup* failure:
    those jobs are deleted and must not be reported as undeleted). ``stats`` is a
    caller-supplied accumulator, so the quantities already committed stay
    readable however the pass ends.

    Never raises for database trouble: a chunk's failure is recorded in
    ``stats["error"]`` and returned with the counts already committed — a
    partially destructive run must report what it destroyed.
    """
    result: dict[str, Any] = stats if stats is not None else {}
    result.update(
        deleted=0,
        deleted_ids=[],
        skipped=0,
        failed=[],
        cleanup_failed=[],
        candidates=0,
        batches=0,
        truncated=False,
        error="",
        oldest_deleted_at="",
        newest_deleted_at="",
    )
    if retention_days <= 0 and max_rows <= 0:
        return result
    try:
        rows = await _retention_candidate_rows(
            retention_days, max_rows, exclude, max_per_run
        )
    except sqlite3.Error, OSError:
        logger.warning("Results retention: candidate selection failed", exc_info=True)
        result["error"] = "select_failed"
        return result
    result["truncated"] = len(rows) > max_per_run
    rows = rows[:max_per_run]
    result["candidates"] = len(rows)
    # A frozen list, iterated with a ``for``: delete_jobs_bulk swallowing per-job
    # exceptions can never spin the loop, and a job that fails is not retried in
    # this run.
    for start in range(0, len(rows), batch_size):
        chunk = rows[start : start + batch_size]
        chunk_ids = [job_id for job_id, _ in chunk]
        created_at = dict(chunk)
        origins: Mapping[str, str] = {}
        async with (
            around_chunk(chunk_ids) if around_chunk is not None else nullcontext()
        ):
            if prepare is not None:
                try:
                    origins = await prepare(chunk_ids)
                except Exception:
                    logger.warning(
                        "Results retention: pre-delete hook failed for %d job(s)",
                        len(chunk_ids),
                        exc_info=True,
                    )
                    result["failed"].extend(
                        {"job_id": job_id, "reason": "hook_failed"}
                        for job_id in chunk_ids
                    )
                    continue
            try:
                outcome = await delete_jobs_bulk(
                    chunk_ids, require_ended=True, is_protected=is_protected
                )
            except sqlite3.Error, OSError:
                logger.warning("Results retention: chunk delete failed", exc_info=True)
                result["error"] = "commit_failed"
                break
            result["batches"] += 1
            for item in outcome["failed"]:
                reason = str(item.get("reason") or "")
                if reason in _DELETE_SKIPPED_REASONS:
                    result["skipped"] += 1
                else:
                    result["failed"].append(
                        {"job_id": item["job_id"], "reason": reason}
                    )
            deleted = outcome["deleted"]
            result["deleted_ids"].extend(deleted)
            result["deleted"] += len(deleted)
            stamps = sorted(
                created_at[job_id] for job_id in deleted if created_at.get(job_id)
            )
            if stamps:
                oldest = result["oldest_deleted_at"]
                newest = result["newest_deleted_at"]
                result["oldest_deleted_at"] = (
                    min(oldest, stamps[0]) if oldest else stamps[0]
                )
                result["newest_deleted_at"] = (
                    max(newest, stamps[-1]) if newest else stamps[-1]
                )
            if finish is not None and deleted:
                # After the commit: these jobs are gone, so a hook failure is a
                # cleanup failure, never an undeleted job.
                try:
                    result["cleanup_failed"].extend(
                        await finish(chunk_ids, deleted, origins)
                    )
                except Exception:
                    logger.warning(
                        "Results retention: post-delete hook failed for %d job(s)",
                        len(deleted),
                        exc_info=True,
                    )
                    result["cleanup_failed"].extend(deleted)
    return result


async def _override_failure_field(
    job_id: str,
    test_name: str,
    field: str,
    value: str,
    child_job_name: str,
    child_build_number: int,
    username: str,
    parent_job_name: str,
    affected_targets: set[tuple[str, int]] | None = None,
) -> list[str]:
    """Shared logic for overriding classification or pattern in failure_history.

    1. Look up the resolved signature for the test (scoped by child context).
    2. Read the current value of *field* before mutating (for original_* tracking).
    3. UPDATE all failure_history rows sharing the same signature.
    4. INSERT a test_classifications row for every test in the group.

    The group is keyed by the resolved signature (:func:`resolve_signature`),
    so failures the v2 rules merged into one group are overridden together even
    when their frozen anchors differ.

    Args:
        job_id: The analysis job ID.
        test_name: Fully qualified test name (representative test from the group).
        field: Column to override — ``"classification"`` or ``"pattern"``.
        value: New value to set.
        child_job_name: Child job name (for pipeline analyses).
        child_build_number: Child build number (0 = wildcard by name).
        username: User who made the override.
        parent_job_name: Parent pipeline job name.

    Returns:
        List of all test names in the affected signature group.
    """
    _validate_child_identifier_pairing(child_job_name, child_build_number)
    child_sql, child_params = _child_scope_sql(child_job_name, child_build_number)
    is_wildcard = bool(child_job_name and child_build_number == 0)
    async with _connect_db() as db:
        # Look up the signature so we can update all grouped failures.
        sig_query = (
            "SELECT error_signature, error_signature_v2 FROM failure_history "
            "WHERE job_id = ? AND test_name = ?"
        )
        sig_params: list[Any] = [job_id, test_name, *child_params]
        sig_query += child_sql + " ORDER BY analyzed_at DESC LIMIT 1"

        cursor = await db.execute(sig_query, sig_params)
        row = await cursor.fetchone()
        if row is not None:
            error_signature = resolve_signature(row)

            # Collect all test_names in the signature group BEFORE
            # the UPDATE so we can read per-test original values.
            group_where, group_sig_params = signature_match([error_signature])
            if error_signature and group_where:
                group_cursor = await db.execute(
                    "SELECT DISTINCT test_name FROM failure_history "
                    f"WHERE job_id = ? AND {group_where}{child_sql}",
                    (job_id, *group_sig_params, *child_params),
                )
                group_tests = [r[0] for r in await group_cursor.fetchall()]
            else:
                group_tests = [test_name]

            # Read original values per-test BEFORE the UPDATE mutates them.
            orig_values: dict[str, str] = {}
            for t in group_tests:
                orig_cursor = await db.execute(
                    f"SELECT {field} FROM failure_history "
                    f"WHERE job_id = ? AND test_name = ?{child_sql}"
                    " ORDER BY analyzed_at DESC LIMIT 1",
                    [job_id, t, *child_params],
                )
                orig_row = await orig_cursor.fetchone()
                orig_values[t] = orig_row[0] if orig_row and orig_row[0] else ""

            # UPDATE failure_history rows.
            if group_where:
                await db.execute(
                    f"""UPDATE failure_history
                       SET {field} = ?
                       WHERE job_id = ? AND {group_where}{child_sql}""",
                    (value, job_id, *group_sig_params, *child_params),
                )
            else:
                await db.execute(
                    f"""UPDATE failure_history
                       SET {field} = ?
                       WHERE job_id = ? AND test_name = ?{child_sql}""",
                    (value, job_id, test_name, *child_params),
                )

            # Resolve build numbers for test_classifications INSERT.
            # Wildcard overrides must fan out to each actual build number
            # so reports JOINs on exact child_build_number still match.
            if is_wildcard and group_where:
                builds_cursor = await db.execute(
                    "SELECT DISTINCT child_build_number FROM failure_history "
                    f"WHERE job_id = ? AND {group_where} AND child_job_name = ?",
                    (job_id, *group_sig_params, child_job_name),
                )
                build_numbers = [r[0] for r in await builds_cursor.fetchall()]
            elif is_wildcard:
                builds_cursor = await db.execute(
                    "SELECT DISTINCT child_build_number FROM failure_history "
                    "WHERE job_id = ? AND test_name = ? AND child_job_name = ?",
                    (job_id, test_name, child_job_name),
                )
                build_numbers = [r[0] for r in await builds_cursor.fetchall()]
            else:
                build_numbers = [child_build_number]

            # Resolve per-(test_name, child_build_number) signatures once so every
            # sibling in a v2-merged group records its own (v1, v2) signature pair.
            if group_where:
                sig_map_cursor = await db.execute(
                    "SELECT test_name, child_build_number, error_signature, error_signature_v2 "
                    "FROM failure_history "
                    f"WHERE job_id = ? AND {group_where}{child_sql} "
                    "ORDER BY analyzed_at DESC, id DESC",
                    (job_id, *group_sig_params, *child_params),
                )
            else:
                sig_map_cursor = await db.execute(
                    "SELECT test_name, child_build_number, error_signature, error_signature_v2 "
                    "FROM failure_history "
                    f"WHERE job_id = ? AND test_name = ?{child_sql} "
                    "ORDER BY analyzed_at DESC, id DESC",
                    (job_id, test_name, *child_params),
                )
            sig_map: dict[tuple[str, int], tuple[str, str | None]] = {}
            for sig_row in await sig_map_cursor.fetchall():
                sig_map.setdefault(
                    (sig_row["test_name"], sig_row["child_build_number"]),
                    (
                        _signature_field(sig_row, "error_signature"),
                        _signature_field(sig_row, "error_signature_v2") or None,
                    ),
                )
            fallback_sig: tuple[str, str | None] = (
                _signature_field(row, "error_signature"),
                _signature_field(row, "error_signature_v2") or None,
            )
        else:
            stored_job_name, result_data = await _load_result_row_in_db(db, job_id)
            if not parent_job_name:
                parent_job_name = stored_job_name or (
                    result_data["job_name"]
                    if isinstance(result_data, dict)
                    and isinstance(result_data.get("job_name"), str)
                    else ""
                )
            group_tests = [test_name]
            build_numbers = [] if is_wildcard else [child_build_number]
            sig_map = {}
            fallback_sig = ("", None)

            if result_data is not None:
                scoped_failures = _scoped_result_failures(
                    result_data, child_job_name, child_build_number
                )
                target_entries = [
                    (f, c_build)
                    for f, _c_job, c_build in scoped_failures
                    if f["test_name"] == test_name
                ]
                target_resolved_sigs = {
                    resolve_signature(f) for f, _c_build in target_entries
                }
                # Fail closed on ambiguous duplicate test names with conflicting
                # or mixed signed/unsigned signatures within the requested scope.
                target_sig = (
                    next(iter(target_resolved_sigs))
                    if len(target_resolved_sigs) == 1 and "" not in target_resolved_sigs
                    else ""
                )
                if target_sig:
                    target_sig_entry = target_entries[0][0]
                    seen_tests: dict[str, None] = {}
                    seen_builds: dict[int, None] = {}
                    for f, _c_job, c_build in scoped_failures:
                        if resolve_signature(f) != target_sig:
                            continue
                        t_name = f["test_name"]
                        seen_tests[t_name] = None
                        seen_builds[c_build] = None
                        sig_map.setdefault(
                            (t_name, c_build),
                            (
                                _signature_field(f, "error_signature"),
                                _signature_field(f, "error_signature_v2") or None,
                            ),
                        )
                    group_tests = (
                        list(seen_tests)
                        if test_name in seen_tests
                        else [test_name, *seen_tests]
                    )
                    if is_wildcard:
                        build_numbers = list(seen_builds)
                    fallback_sig = (
                        _signature_field(target_sig_entry, "error_signature"),
                        _signature_field(target_sig_entry, "error_signature_v2")
                        or None,
                    )
                else:
                    seen_builds = {}
                    for _f, c_build in target_entries:
                        seen_builds[c_build] = None
                        sig_map.setdefault((test_name, c_build), ("", None))
                    if is_wildcard:
                        build_numbers = list(seen_builds)

            # Keep original_* empty unconditionally in the results fallback:
            # no failure_history row exists, so no AI verdict existed to override.
            orig_values = {t: "" for t in group_tests}

        # Build classification-specific or pattern-specific INSERT columns.
        if field == "classification":
            extra_cols = "classification, original_classification"
            extra_vals = "?, ?"
            reason = "User override"
        else:
            extra_cols = "classification, pattern, original_pattern"
            extra_vals = "?, ?, ?"
            reason = "User pattern override"

        for t in group_tests:
            original = orig_values[t]
            if field == "classification":
                extra_params: tuple[Any, ...] = (value, original)
            else:
                extra_params = ("", value, original)

            for build_num in build_numbers:
                if is_wildcard and (t, build_num) not in sig_map:
                    continue
                sig_v1, sig_v2 = sig_map.get((t, build_num), fallback_sig)
                await db.execute(
                    f"INSERT INTO test_classifications "
                    f"(test_name, job_name, parent_job_name, job_id, {extra_cols}, "
                    f"reason, created_by, visible, child_build_number, "
                    f"error_signature, error_signature_v2, is_carried_forward) "
                    f"VALUES (?, ?, ?, ?, {extra_vals}, ?, ?, 1, ?, ?, ?, 0)",
                    (
                        t,
                        child_job_name,
                        parent_job_name,
                        job_id,
                        *extra_params,
                        reason,
                        username,
                        build_num,
                        sig_v1,
                        sig_v2,
                    ),
                )
                if affected_targets is not None:
                    affected_targets.add((t, build_num))

        await db.commit()
    return group_tests


async def override_classification(
    job_id: str,
    test_name: str,
    classification: str,
    child_job_name: str = "",
    child_build_number: int = 0,
    username: str = "",
    parent_job_name: str = "",
    affected_targets: set[tuple[str, int]] | None = None,
) -> list[str]:
    """Override the classification of a failure in failure_history.

    Updates ALL failure_history rows sharing the same error_signature
    (within the same job) so that grouped failures stay in sync.
    Also inserts a test_classifications entry so the AI can learn from
    human overrides.

    Returns:
        List of all test names in the affected signature group.
    """
    logger.debug(
        f"override_classification: job_id={job_id}, test_name={test_name}, "
        f"classification={classification}, username={username}"
    )
    group_tests = await _override_failure_field(
        job_id=job_id,
        test_name=test_name,
        field="classification",
        value=classification,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
        username=username,
        parent_job_name=parent_job_name,
        affected_targets=affected_targets,
    )
    logger.info(
        f"Classification overridden: job_id={job_id}, test_name={test_name}, "
        f"classification={classification}, by={username or 'unknown'}"
    )
    return group_tests


async def override_pattern(
    job_id: str,
    test_name: str,
    pattern: str,
    child_job_name: str = "",
    child_build_number: int = 0,
    username: str = "",
    parent_job_name: str = "",
    affected_targets: set[tuple[str, int]] | None = None,
) -> list[str]:
    """Override the pattern axis of a failure in failure_history.

    Updates ALL failure_history rows sharing the same error_signature
    (within the same job) so that grouped failures stay in sync.
    Also inserts a test_classifications entry for tracking.

    Returns:
        List of all test names in the affected signature group.
    """
    logger.debug(
        f"override_pattern: job_id={job_id}, test_name={test_name}, "
        f"pattern={pattern}, username={username}"
    )
    group_tests = await _override_failure_field(
        job_id=job_id,
        test_name=test_name,
        field="pattern",
        value=pattern,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
        username=username,
        parent_job_name=parent_job_name,
        affected_targets=affected_targets,
    )
    logger.info(
        f"Pattern overridden: job_id={job_id}, test_name={test_name}, "
        f"pattern={pattern}, by={username or 'unknown'}"
    )
    return group_tests


async def get_history_classification(
    job_id: str,
    test_name: str,
    child_job_name: str = "",
    child_build_number: int = 0,
) -> str:
    """Return the pattern classification for a test.

    Pattern values: ``NEW``, ``REGRESSION``, ``FLAKY``,
    ``INTERMITTENT``, ``KNOWN_BUG``, ``PERSISTENT``.
    Primary classifications (``CODE ISSUE`` / ``PRODUCT BUG``) are
    intentionally excluded — use :func:`get_effective_classification`
    for those.

    Checks ``test_classifications.pattern`` first (visible entries),
    then falls back to ``failure_history.pattern``.

    Args:
        job_id: Analysis job identifier.
        test_name: Fully qualified test name.
        child_job_name: Optional child job name for scoping.
        child_build_number: Optional child build number for scoping.

    Returns:
        The pattern string (e.g. ``"REGRESSION"``),
        or ``""`` if no pattern classification exists.
    """
    child_sql, child_params = _child_scope_sql(child_job_name, child_build_number)
    tc_sql, tc_params = _child_scope_sql(
        child_job_name, child_build_number, name_column="job_name"
    )

    async with _connect_db() as db:
        # 1. Prefer visible entry from test_classifications (pattern column).
        override_row = await (
            await db.execute(
                "SELECT pattern FROM test_classifications"
                " WHERE test_name = ? AND job_id = ?"
                f"{tc_sql}"
                " AND visible = 1"
                f" AND pattern IN {_PATTERN_CLASSIFICATIONS_SQL}"
                " ORDER BY id DESC LIMIT 1",
                [test_name, job_id, *tc_params],
            )
        ).fetchone()
        if override_row and override_row[0]:
            return override_row[0]

        # 2. Fall back to failure_history.pattern
        fh_query = (
            "SELECT pattern FROM failure_history"
            " WHERE job_id = ? AND test_name = ?"
            f" AND pattern IN {_PATTERN_CLASSIFICATIONS_SQL}"
        )
        fh_params: list[Any] = [job_id, test_name, *child_params]
        fh_query += child_sql + " ORDER BY analyzed_at DESC, id DESC LIMIT 1"

        fh_row = await (await db.execute(fh_query, fh_params)).fetchone()
        return fh_row[0] if fh_row and fh_row[0] else ""


async def get_effective_classification(
    job_id: str,
    test_name: str,
    child_job_name: str = "",
    child_build_number: int = 0,
) -> str:
    """Return the primary classification override for a failure.

    Only considers the primary override domain: ``CODE ISSUE`` and
    ``PRODUCT BUG``.  History-system classifications (``FLAKY``,
    ``REGRESSION``, ``KNOWN_BUG``, etc.) stored in
    ``test_classifications`` are intentionally ignored.

    Checks ``test_classifications`` first for a visible user override
    (latest by ``id``, limited to ``CODE ISSUE`` / ``PRODUCT BUG``).
    If no matching override exists, falls back to the
    ``failure_history`` row.  This two-step lookup ensures overrides
    survive even when ``failure_history`` rows are missing or rebuilt
    from ``result_json``.

    Returns:
        The classification string (``"CODE ISSUE"`` or
        ``"PRODUCT BUG"``), or ``""`` if no row exists in either table.
    """
    child_sql, child_params = _child_scope_sql(child_job_name, child_build_number)
    tc_sql, tc_params = _child_scope_sql(
        child_job_name, child_build_number, name_column="job_name"
    )

    async with _connect_db() as db:
        # 1. Prefer visible override from test_classifications
        override_row = await (
            await db.execute(
                "SELECT classification FROM test_classifications"
                " WHERE test_name = ? AND job_id = ?"
                f"{tc_sql}"
                " AND visible = 1"
                f" AND classification IN {_PRIMARY_CLASSIFICATIONS_SQL}"
                " ORDER BY id DESC LIMIT 1",
                [test_name, job_id, *tc_params],
            )
        ).fetchone()
        if override_row and override_row[0]:
            return override_row[0]

        # 2. Fall back to failure_history (same domain filter so that
        #    mirrored history-system labels like FLAKY don't leak through)
        fh_query = (
            "SELECT classification FROM failure_history"
            " WHERE job_id = ? AND test_name = ?"
            f" AND classification IN {_PRIMARY_CLASSIFICATIONS_SQL}"
        )
        fh_params: list[Any] = [job_id, test_name, *child_params]
        fh_query += child_sql + " ORDER BY analyzed_at DESC, id DESC LIMIT 1"

        fh_row = await (await db.execute(fh_query, fh_params)).fetchone()
        return fh_row[0] if fh_row and fh_row[0] else ""


#: Job ids per ``IN`` query. SQLite's default bound-variable limit is 999, so
#: the set is chunked well below it — a dashboard request with ``limit=0``
#: sends every job id at once.
_JOB_ID_QUERY_CHUNK = 400


async def get_all_effective_classifications(
    job_id: str,
) -> dict[tuple[str, str, int], str]:
    """Return all effective classification overrides for a job.

    Queries test_classifications once for all overrides in the given job,
    avoiding N+1 queries when applying overrides to many failures.

    Returns:
        Dict mapping (test_name, child_job_name, child_build_number) to
        the effective classification string.
    """
    return (await get_effective_classifications_bulk([job_id])).get(job_id, {})


async def get_effective_classifications_bulk(
    job_ids: Sequence[str],
) -> dict[str, dict[tuple[str, str, int], str]]:
    """Return effective classification overrides for many jobs, chunked.

    The dashboard reads ``incomplete_count`` for every row it returns, so the
    overrides are fetched for the whole page in one lookup instead of per job.

    Args:
        job_ids: Job identifiers to fetch overrides for.

    Returns:
        Map of job id to its (test_name, child_job_name, child_build_number)
        to effective classification mapping. Jobs without overrides are absent.
    """
    ids = list(dict.fromkeys(job_ids))
    result: dict[str, dict[tuple[str, str, int], str]] = {}
    if not ids:
        return result
    async with _connect_db() as db:
        # A dashboard page may carry every job (``limit=0``), so the ids are
        # chunked: one placeholder per job id would exceed SQLite's
        # bound-variable limit (999 on a default build) and fail the request.
        for start in range(0, len(ids), _JOB_ID_QUERY_CHUNK):
            chunk = ids[start : start + _JOB_ID_QUERY_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            cursor = await db.execute(
                "SELECT job_id, test_name, job_name, child_build_number, "
                "classification FROM test_classifications "
                f"WHERE job_id IN ({placeholders}) AND visible = 1 "
                f"AND classification IN {_PRIMARY_CLASSIFICATIONS_SQL} "
                "ORDER BY created_at DESC, id DESC",
                chunk,
            )
            # Keep only the latest override per
            # (job, test_name, child_job_name, build).
            for row in await cursor.fetchall():
                per_job = result.setdefault(row["job_id"], {})
                key = (row["test_name"], row["job_name"], row["child_build_number"])
                per_job.setdefault(key, row["classification"])
    return result


async def mark_stale_results_failed() -> tuple[
    list[dict[str, Any]], list[dict[str, Any]]
]:
    """Mark orphaned running jobs as failed. Return resumable jobs for resumption.

    A running job has lost its background task and cannot recover, so it is marked
    as failed with an error message and completion timestamp.

    ``pending`` and ``waiting`` jobs can be safely resumed by re-creating their
    background task: ``waiting`` was polling Jenkins, ``pending`` was accepted and
    is either waiting for a free analysis slot (#544) or an ingest that never
    started. A damaged payload is the exception -- no build can inflate it, so
    those are failed with the damage as their error.

    Returns:
        Tuple of (resumable_jobs, recovered_jobs).
        - resumable_jobs: list of dicts with ``job_id``, ``result_data``, ``status``,
          ``analysis_state`` and ``analysis_started_at`` for each job to resume,
          oldest first.
        - recovered_jobs: list of dicts with ``job_id`` and ``previous_status``
          for each job that was marked failed.
    """
    resumable_jobs: list[dict[str, Any]] = []
    recovered_jobs: list[dict[str, Any]] = []
    async with _connect_db() as db:
        # Collect orphaned job details before updating
        placeholders = ", ".join("?" for _ in ORPHAN_STATUSES)
        cursor = await db.execute(
            f"SELECT job_id, status FROM results WHERE status IN ({placeholders}) AND completed_at IS NULL",
            ORPHAN_STATUSES,
        )
        orphaned_rows = await cursor.fetchall()
        for row in orphaned_rows:
            recovered_jobs.append(
                {"job_id": row["job_id"], "previous_status": row["status"]}
            )

        # Mark orphaned jobs as failed with error message and completion timestamp
        now = datetime.now(UTC).isoformat()
        cursor = await db.execute(
            f"UPDATE results SET status = 'failed', "
            f"error = ?, completed_at = ? "
            f"WHERE status IN ({placeholders}) AND completed_at IS NULL",
            (RESTART_ERROR_MSG, now, *ORPHAN_STATUSES),
        )
        if cursor.rowcount > 0:
            logger.warning(
                f"Marked {cursor.rowcount} stale job(s) as failed on startup"
            )

        # Collect resumable jobs instead of failing them. Ordered oldest first: the
        # spawn order is deterministic, and each row's created_at then orders the
        # analysis queue exactly as it would have before the restart.
        resumable_placeholders = ", ".join("?" for _ in RESUMABLE_STATUSES)
        cursor = await db.execute(
            "SELECT job_id, status, result_json, analysis_state, "
            "analysis_started_at FROM results "
            f"WHERE status IN ({resumable_placeholders}) ORDER BY created_at",
            RESUMABLE_STATUSES,
        )
        rows = await cursor.fetchall()
        for row in rows:
            if row["result_json"]:
                try:
                    result_data = parse_result_json(
                        row["result_json"], job_id=row["job_id"]
                    )
                except DamagedResultEncoding as exc:
                    # Damage is terminal: no build's codec will inflate these
                    # bytes, so this job can never be resumed. Fail it with the
                    # damage as its error instead of leaving it resumable.
                    _note_unreadable_result(row["job_id"], exc)
                    logger.warning(
                        f"Marking {row['status']} job {row['job_id']} as failed: "
                        "its result_json is damaged, so no build can resume it"
                    )
                    await db.execute(
                        "UPDATE results SET status = 'failed', "
                        "error = ?, completed_at = ? WHERE job_id = ?",
                        (str(exc), now, row["job_id"]),
                    )
                    continue
                except UnsupportedResultEncoding as exc:
                    # Nothing proves this job is unrecoverable: leave the row
                    # alone (status and payload intact) so a build that can read
                    # it resumes it after rolling forward.
                    _note_unreadable_result(row["job_id"], exc)
                    continue
                stored_params = (
                    result_data.get("request_params") if result_data else None
                )
                # A waiting job polls Jenkins with this identity, so it needs the
                # build number; a pending file/raw job carries none.
                needs_build_number = row["status"] == "waiting"
                is_resumable = (
                    result_data is not None
                    and isinstance(stored_params, dict)
                    and bool(stored_params)
                    and "job_name" in result_data
                    and (not needs_build_number or "build_number" in result_data)
                )
                if is_resumable:
                    resumable_jobs.append(
                        {
                            "job_id": row["job_id"],
                            "result_data": result_data,
                            "status": row["status"],
                            "analysis_state": row["analysis_state"],
                            "analysis_started_at": row["analysis_started_at"],
                        }
                    )
                else:
                    logger.warning(
                        f"Marking unrecoverable {row['status']} job "
                        f"{row['job_id']} as failed"
                    )
                    await db.execute(
                        "UPDATE results SET status = 'failed', "
                        "error = ?, completed_at = ? WHERE job_id = ?",
                        (RESTART_ERROR_MSG, now, row["job_id"]),
                    )

        # Mark resumable jobs without result_json as failed (unrecoverable)
        cursor = await db.execute(
            "UPDATE results SET status = 'failed', "
            "error = ?, completed_at = ? "
            f"WHERE status IN ({resumable_placeholders}) "
            "AND (result_json IS NULL OR result_json = '')",
            (RESTART_ERROR_MSG, now, *RESUMABLE_STATUSES),
        )
        if cursor.rowcount > 0:
            logger.warning(
                f"Marked {cursor.rowcount} unrecoverable job(s) as failed (missing result data)"
            )

        await db.commit()

    if resumable_jobs:
        logger.info(f"Found {len(resumable_jobs)} job(s) to resume")

    return resumable_jobs, recovered_jobs


# --- Auth storage functions ---


def _user_row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    """Convert a users table row to a response dict, normalizing can_view_reports."""
    data = dict(row)
    if "can_view_reports" in data:
        data["can_view_reports"] = bool(data["can_view_reports"])
    else:
        data["can_view_reports"] = False
    data["can_use_server_providers"] = data.get("role") == "admin" or bool(
        data.get("can_use_server_providers", 0)
    )
    if "failed_login_count" in data:
        data["failed_login_count"] = int(data["failed_login_count"] or 0)
    if "locked_at" in data:
        # Derived, never stored: the timestamp is the state, ``locked`` is how
        # every caller and the Users page asks the question.
        data["locked"] = data["locked_at"] is not None
    if "disabled" in data:
        data["disabled"] = bool(data["disabled"])
    if "has_api_key" in data:
        data["has_api_key"] = bool(data["has_api_key"])
    return data


async def create_admin_user(
    username: str,
    *,
    can_view_reports: bool = False,
    can_use_server_providers: bool = False,
    created_via: str = "admin",
) -> tuple[str, str]:
    """Create an admin user and return (username, raw_api_key).

    The stored server-provider grant defaults to false: the admin role grants
    effective access, but only an explicit grant survives a later demotion.
    Raises ValueError if username is invalid or taken.

    Args:
        username: The username to create.
        can_view_reports: Stored DB flag for /api/reports/* access. Orthogonal
            to role — admins always have effective access regardless of this
            value; keeping it false avoids an accidental grant on demotion.
        can_use_server_providers: Explicit stored grant; false by default even
            though admins have effective access through their role.
        created_via: Provenance. Defaults to ``admin`` — this function only ever
            creates accounts on an administrator's behalf.
    """
    username = _normalize_username(username)
    _validate_username(username)
    _validate_created_via(created_via)
    raw_key = generate_api_key()
    key_hash = hash_api_key(raw_key)
    async with _connect_db() as db:
        try:
            await db.execute(
                "INSERT INTO users (username, api_key_hash, role, can_view_reports,"
                " can_use_server_providers, created_via)"
                " VALUES (?, ?, 'admin', ?, ?, ?)",
                (
                    username,
                    key_hash,
                    1 if can_view_reports else 0,
                    int(can_use_server_providers),
                    created_via,
                ),
            )
            await db.commit()
        except Exception as exc:
            if "UNIQUE constraint" in str(exc):
                msg = f"User '{username}' already exists"
                raise ValueError(msg) from exc
            raise
    return username, raw_key


#: The columns every identity lookup returns, one list so an auth check can
#: never read a row that is missing the account state it must honour (#379).
_USER_LOOKUP_COLUMNS = (
    "id, username, role, can_view_reports, can_use_server_providers,"
    " disabled, locked_at, created_at, last_seen"
)


async def get_user_by_key(api_key: str) -> dict[str, Any] | None:
    """Look up a user by their raw API key.

    Selects ``disabled`` and ``locked_at`` so every caller that authenticates
    with the key can refuse the account without a second query (#379).
    """
    key_hash = hash_api_key(api_key)
    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT {_USER_LOOKUP_COLUMNS} FROM users WHERE api_key_hash = ?",
            (key_hash,),
        )
        row = await cursor.fetchone()
        return _user_row_to_dict(row) if row else None


async def get_user_by_username(username: str) -> dict[str, Any] | None:
    """Look up a user by username, with the account state authentication needs."""
    username = _normalize_username(username)
    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT {_USER_LOOKUP_COLUMNS} FROM users WHERE username = ?",
            (username,),
        )
        row = await cursor.fetchone()
        return _user_row_to_dict(row) if row else None


async def user_has_api_key(username: str) -> bool:
    """Return True when the account has a stored API-key hash.

    The hash itself is never exposed; this is a boolean predicate for the
    unlink guard and the identities payload.
    """
    username = _normalize_username(username)
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT 1 FROM users WHERE username = ? AND api_key_hash IS NOT NULL",
            (username,),
        )
        return await cursor.fetchone() is not None


async def get_user_audit_snapshot(username: str) -> dict[str, Any] | None:
    """The account state an audit row must keep before the account changes.

    One read gives a deleting or rejecting admin everything the trail has to
    say afterwards: the role, both stored grants (normalized like the admin
    API reports them) and the status. Returns ``None`` when the username does
    not exist, so the caller can answer 404 from the same query.
    """
    username = _normalize_username(username)
    async with _connect_db() as db:
        row = await (
            await db.execute(
                "SELECT role, status, can_view_reports, can_use_server_providers"
                " FROM users WHERE username = ?",
                (username,),
            )
        ).fetchone()
    if row is None:
        return None
    data = _user_row_to_dict(row)
    data["status"] = data.get("status") or "active"
    return data


_auth_revocation_version: int = 0


def get_auth_revocation_version() -> int:
    """Return a monotonic counter bumped on every auth/user-lifecycle revocation."""
    return _auth_revocation_version


def _bump_auth_revocation_version() -> None:
    """Signal live SSE streams to re-check credentials against SQLite immediately."""
    global _auth_revocation_version
    _auth_revocation_version += 1


async def _delete_user_dependants(db: aiosqlite.Connection, user_id: int) -> None:
    """Delete the rows keyed by ``users.id`` for an account that is going away.

    SQLite runs with ``PRAGMA foreign_keys`` off (``_configure_connection`` never
    sets it), so the declared ``ON DELETE CASCADE`` never fires. Left behind, an
    identity holds its ``(provider, subject)`` unique slot forever and blocks that
    person from ever linking again, and a device code keeps an approval that can
    never be redeemed.

    Args:
        db: Open connection taking part in the deleting transaction.
        user_id: ``users.id`` of the account being removed.

    Requires the SSO tables to exist, which ``init_db`` guarantees before the
    username merge that calls this: the merge runs after the table creation, so
    a database upgrading from before SSO has them by then.
    """
    await db.execute("DELETE FROM user_identities WHERE user_id = ?", (user_id,))
    await db.execute("DELETE FROM sso_device_codes WHERE user_id = ?", (user_id,))


async def delete_user(username: str) -> bool:
    """Delete a user and their sessions. Returns True if deleted."""
    username = _normalize_username(username)
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        if not (
            await (
                await db.execute("SELECT 1 FROM users WHERE username = ?", (username,))
            ).fetchone()
        ):
            return False
        # Include legacy chat sessions without provenance so they cannot resume
        # after this username is assigned to a different account.
        await db.execute(
            "INSERT OR IGNORE INTO ai_session_sources "
            "(session_id, username, provider, credential_source) "
            "SELECT session_id, username, ai_provider, 'deleting' FROM chat_messages "
            "WHERE username = ? AND session_id != ''",
            (username,),
        )
        await db.execute(
            "UPDATE ai_session_sources SET credential_source = 'deleting' "
            "WHERE username = ? AND credential_source NOT IN ('deleting', 'deleted')",
            (username,),
        )
        await db.execute(
            "UPDATE chat_messages SET session_id = '' WHERE username = ? AND session_id != ''",
            (username,),
        )
        cursor = await db.execute(
            "SELECT id FROM users WHERE username = ?", (username,)
        )
        row = await cursor.fetchone()
        deleted_user_id = int(row["id"]) if row is not None else None
        if row is not None:
            await _delete_user_dependants(db, row["id"])
        cursor = await db.execute("DELETE FROM users WHERE username = ?", (username,))
        if cursor.rowcount > 0:
            await db.execute("DELETE FROM sessions WHERE username = ?", (username,))
            await db.execute(
                "DELETE FROM chat_messages WHERE username = ?", (username,)
            )
            await db.execute(
                "DELETE FROM support_chat_proposals WHERE username = ?", (username,)
            )
            await db.execute(
                "DELETE FROM filter_presets WHERE username = ? AND scope = 'user'",
                (username,),
            )
            await db.execute(
                "DELETE FROM push_subscriptions WHERE username = ?", (username,)
            )
            await db.execute(
                "DELETE FROM mention_reads WHERE username = ?", (username,)
            )
            await db.execute(
                "UPDATE ai_token_usage SET username = '', user_id = NULL "
                "WHERE (username != '' AND username = ?) "
                "OR (user_id IS NOT NULL AND user_id = ?)",
                (username, deleted_user_id),
            )
        await db.commit()
        if cursor.rowcount > 0:
            _bump_auth_revocation_version()
            logger.info("Deleted user '%s' and purged username-scoped state", username)
        return cursor.rowcount > 0


async def change_user_role(username: str, new_role: str) -> tuple[str, str]:
    """Change a user's role. Returns (username, raw_api_key).

    When promoting to admin, generates a new API key only if the user
    doesn't already have one.
    For other role changes, the existing API key is preserved.
    The stored server-provider grant is unchanged: an implicit admin grant
    ends on demotion, while an explicit grant (including migrated users) survives.

    Args:
        username: The user to change.
        new_role: The new role ('reviewer', 'operator', or 'admin').

    Returns:
        Tuple of (username, raw_api_key). raw_api_key is empty when
        not promoting to admin or when the user already has a key.

    Raises:
        ValueError: If username not found, role is invalid, or already has the role.
    """
    username = _normalize_username(username)
    if new_role not in VALID_ROLES:
        msg = f"Invalid role: '{new_role}'. Must be one of: {', '.join(sorted(VALID_ROLES))}."
        raise ValueError(msg)
    if username == "admin":
        msg = "Cannot change role of reserved 'admin' user"
        raise ValueError(msg)
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT username, role, api_key_hash FROM users WHERE username = ?",
            (username,),
        )
        user = await cursor.fetchone()
        if not user:
            msg = f"User '{username}' not found"
            raise ValueError(msg)
        if user["role"] == new_role:
            msg = f"User '{username}' already has role '{new_role}'"
            raise ValueError(msg)

        raw_key = ""
        if new_role == "admin":
            # Promoting to admin — only generate a key if user doesn't have one
            if not user["api_key_hash"]:
                raw_key = generate_api_key()
                key_hash = hash_api_key(raw_key)
            await db.execute("BEGIN IMMEDIATE")
            try:
                if raw_key:
                    cursor = await db.execute(
                        "UPDATE users SET role = 'admin', api_key_hash = ? WHERE username = ?",
                        (key_hash, username),
                    )
                else:
                    cursor = await db.execute(
                        "UPDATE users SET role = 'admin' WHERE username = ?",
                        (username,),
                    )
                if cursor.rowcount == 0:
                    await db.execute("ROLLBACK")
                    raise ValueError(f"User '{username}' not found")
                # Invalidate all sessions so user must re-login with new role
                await db.execute("DELETE FROM sessions WHERE username = ?", (username,))
                await db.commit()
                _bump_auth_revocation_version()
            except ValueError:
                raise
            except Exception:
                await db.execute("ROLLBACK")
                raise
        else:
            # Changing to reviewer or operator — preserve existing API key
            # so the user can keep logging in.
            await db.execute(
                "UPDATE users SET role = ? WHERE username = ?",
                (new_role, username),
            )
            # Invalidate all sessions so user must re-login with new role
            await db.execute("DELETE FROM sessions WHERE username = ?", (username,))
            await db.commit()
            _bump_auth_revocation_version()

            return username, raw_key

    return username, raw_key


async def list_users_page(
    *,
    limit: int | None = None,
    offset: int = 0,
    q: str = "",
) -> tuple[list[dict[str, Any]], int]:
    """List users (without key hashes), optionally paged and filtered.

    Excludes the reserved 'admin' username (bootstrap superuser
    authenticated via ADMIN_KEY, not a real managed user). ``q`` narrows the
    list to usernames containing it, case-insensitively.

    ``created_at`` has only second resolution, so ``id`` breaks ties — without
    a total order two pages could repeat or skip a row. ``id ASC`` is the order
    SQLite already produced for same-second rows, so nothing moves.

    Returns ``(users, total)``; ``total`` ignores ``limit``/``offset``.
    """
    where = "username != 'admin'"
    params: list[Any] = []
    if q:
        # instr() is a literal substring match — no LIKE wildcards to escape.
        where += " AND instr(lower(username), lower(?)) > 0"
        params.append(q)
    columns = (
        "id, username, role, status, can_view_reports, can_use_server_providers,"
        " failed_login_count, locked_at, disabled, created_at, last_seen,"
        " (api_key_hash IS NOT NULL) AS has_api_key"
    )
    async with _connect_db() as db:
        cursor = await db.execute(f"SELECT COUNT(*) FROM users WHERE {where}", params)
        row = await cursor.fetchone()
        total = row[0] if row else 0
        sql = (
            f"SELECT {columns} FROM users WHERE {where}"
            " ORDER BY created_at DESC, id ASC"
        )
        page_params = list(params)
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            page_params += [limit, offset]
        cursor = await db.execute(sql, page_params)
        users = [_user_row_to_dict(row) for row in await cursor.fetchall()]
    return users, total


async def list_users() -> list[dict[str, Any]]:
    """List all users (without key hashes)."""
    users, _ = await list_users_page()
    return users


async def set_user_can_view_reports(username: str, value: bool) -> bool:
    """Set can_view_reports for a user. Returns True if the user was updated.

    Reads of this flag happen from the users table on each authenticated
    request (see AuthMiddleware), so sessions do not need invalidation —
    the next request picks up the new value immediately.
    """
    username = _normalize_username(username)
    if username == "admin":
        msg = "Cannot change can_view_reports for reserved 'admin' user"
        raise ValueError(msg)
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE users SET can_view_reports = ? WHERE username = ?",
            (1 if value else 0, username),
        )
        await db.commit()
        return cursor.rowcount > 0


async def set_user_can_use_server_providers(username: str, value: bool) -> bool:
    """Grant or revoke server AI access for a non-admin user."""
    username = _normalize_username(username)
    if username == "admin":
        raise ValueError("Cannot change server provider access for bootstrap admin")
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        if not value:
            row = await (
                await db.execute(
                    "SELECT role FROM users WHERE username = ?", (username,)
                )
            ).fetchone()
            if row and row["role"] == "admin":
                raise ValueError("Cannot revoke server provider access for admins")
        cursor = await db.execute(
            "UPDATE users SET can_use_server_providers = ? WHERE username = ?",
            (int(value), username),
        )
        await db.commit()
        return cursor.rowcount > 0


async def can_user_use_server_providers(username: str) -> bool:
    """Read the current grant; unknown or disabled identities are denied."""
    if username == "admin":
        return True
    user = await get_user_by_username(username)
    return bool(user and not user.get("disabled") and user["can_use_server_providers"])


async def can_user_use_free_providers(username: str) -> bool:
    """Effective free-pair access.

    The gate is the server-level ``ENABLE_FREE_MODELS`` toggle: when on,
    every active non-disabled user may run admin-declared free provider+model
    pairs on server credentials. Bootstrap admins, role admins, and users
    holding the full server grant already have the superset. A deleted or
    disabled account gets nothing, even if a background worker still carries
    its username.
    """
    if username == "admin":
        return True
    user = await get_user_by_username(username)
    if not user or user.get("disabled"):
        return False
    if user["role"] == "admin" or user["can_use_server_providers"]:
        return True
    from rootcoz.config import get_settings

    return get_settings().enable_free_models


class FreeModelsConflict(ValueError):
    """The free-pair list changed between the caller's read and write."""


def free_models_version(rows: list[dict[str, Any]]) -> str:
    """Fingerprint the free-pair list for optimistic concurrency checks.

    Case-insensitive on the provider (matching the pair identity rules) so
    a cosmetic respelling does not spuriously fail another admin's save.
    """
    digest = hashlib.sha256()
    for row in sorted(rows, key=lambda item: (item["provider"].lower(), item["model"])):
        # JSON framing: naive "provider|model" concatenation lets distinct
        # lists collide ((a, bc)+(d, e) vs (a, b)+(cd, e) hash the same
        # bytes); quoted, escaped records cannot bleed into each other.
        digest.update(json.dumps([row["provider"].lower(), row["model"]]).encode())
    return digest.hexdigest()


async def list_free_ai_models() -> list[dict[str, Any]]:
    """List admin-declared free provider+model pairs (exact stored spelling)."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT provider, model, created_by, created_at FROM free_ai_models"
            " ORDER BY provider, model"
        )
        return [dict(row) for row in await cursor.fetchall()]


async def set_free_ai_models(
    pairs: list[tuple[str, str]],
    updated_by: str,
    expected_version: str | None = None,
) -> list[dict[str, Any]]:
    """Replace the full free-pair list in one transaction.

    ``pairs`` holds exact ``(provider, model)`` spelling; duplicates that
    differ only in provider case are collapsed to the first spelling.
    Pairs that already exist keep their original ``created_by`` and
    ``created_at`` so an add/remove does not rewrite history for the
    survivors. Returns the stored list.

    ``expected_version`` is the list fingerprint the caller read; when it
    no longer matches, another admin won the race and the write is
    rejected with :class:`FreeModelsConflict` instead of silently
    erasing their change. ``None`` keeps last-write-wins for callers
    that did not read first.
    """
    deduped: dict[tuple[str, str], tuple[str, str]] = {}
    for provider, model in pairs:
        if not provider or not model:
            raise ValueError("Free model entries require both provider and model")
        deduped.setdefault((provider.lower(), model), (provider, model))
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT provider, model, created_by, created_at FROM free_ai_models"
        )
        rows = await cursor.fetchall()
        if expected_version is not None and expected_version != free_models_version(
            [dict(row) for row in rows]
        ):
            raise FreeModelsConflict(
                "Free model list changed concurrently; reload and retry"
            )
        previous = {
            (row["provider"].lower(), row["model"]): (
                row["created_by"],
                row["created_at"],
            )
            for row in rows
        }
        await db.execute("DELETE FROM free_ai_models")
        # Survivors keep their original creator/timestamp; new pairs take
        # the current editor and the column default (so a NULL never
        # overrides DEFAULT CURRENT_TIMESTAMP).
        survivors = [
            (p, m, *previous[(p.lower(), m)])
            for _, (p, m) in deduped.items()
            if (p.lower(), m) in previous
        ]
        additions = [
            (p, m, updated_by)
            for _, (p, m) in deduped.items()
            if (p.lower(), m) not in previous
        ]
        if survivors:
            await db.executemany(
                "INSERT INTO free_ai_models (provider, model, created_by, created_at)"
                " VALUES (?, ?, ?, ?)",
                survivors,
            )
        if additions:
            await db.executemany(
                "INSERT INTO free_ai_models (provider, model, created_by)"
                " VALUES (?, ?, ?)",
                additions,
            )
        await db.commit()
    return await list_free_ai_models()


# --- Admin-managed server provider credentials (#347) ---


async def get_server_ai_credential(provider: str) -> str | None:
    """Read one admin-stored server provider key (decrypted), or None.

    Provider identity is case-insensitive (#347): the admin endpoints match
    catalog providers that way, so a key stored as ``Google`` must serve a
    ``google`` request too.

    Raises :class:`UnreadableAiCredentialsError` when the stored value
    cannot be decrypted — a corrupt store must never silently fall back to
    a stale key.
    """
    key, _generation = await get_server_ai_credential_with_generation(provider)
    return key


async def get_server_ai_credential_with_generation(
    provider: str,
    *,
    exact_case: bool = False,
) -> tuple[str | None, int | None]:
    """Read one server provider key and its generation from the same row.

    One read, so a session's key and the generation it is bound to can never come
    from two different credential states (mirrors
    :func:`get_user_ai_credential_with_generation`). Pass ``exact_case=True``
    when the caller already holds an exact stored provider spelling and must
    never match a differently cased sibling row.
    """
    where_clause = "provider = ?" if exact_case else "lower(provider) = lower(?)"
    async with _connect_db() as db:
        row = await (
            await db.execute(
                f"SELECT api_key_enc, generation FROM server_ai_providers WHERE {where_clause}",
                (provider,),
            )
        ).fetchone()
    if row is None:
        return None, None
    try:
        key = decrypt_value_or_none(row[0])
    except (RuntimeError, OSError, UnicodeDecodeError, ValueError) as exc:
        logger.warning(
            "Unreadable server AI credential for provider=%s; refusing access", provider
        )
        raise UnreadableAiCredentialsError(
            "Stored server AI credentials are unreadable"
        ) from exc
    if key is None:
        # decrypt_value preserves ciphertext on failure; a corrupt store
        # must surface as unreadable, never leak the ciphertext as a key.
        logger.warning(
            "Undecryptable server AI credential for provider=%s; refusing access",
            provider,
        )
        raise UnreadableAiCredentialsError(
            "Stored server AI credentials are unreadable"
        )
    return (key or None), row[1]


async def list_server_ai_providers() -> list[dict[str, Any]]:
    """List stored server provider credentials without exposing keys.

    Each row also carries ``generation`` (the credential version, #350 r2)
    and ``key_capture_status`` (the last key-scoped capture outcome).
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT provider, verified_at, created_by, updated_by, updated_at,"
            " generation, key_capture_status"
            " FROM server_ai_providers ORDER BY provider"
        )
        return [dict(row) for row in await cursor.fetchall()]


async def get_server_credential_generation(provider: str) -> int | None:
    """Read the credential generation for a provider, or None when unset.

    The generation is the credential version (#350 r2): every add/rotate
    bumps it, so a capture can bind its writes to the generation its
    discovery ran against and discard them when the credential moved on.
    """
    async with _connect_db() as db:
        row = await (
            await db.execute(
                "SELECT generation FROM server_ai_providers"
                " WHERE lower(provider) = lower(?)",
                (provider,),
            )
        ).fetchone()
    return None if row is None else row[0]


class ServerCredentialConflictError(RuntimeError):
    """A credential write lost a race: the stored row is not the one read.

    Raised by :func:`set_server_ai_credential` when its compare-and-swap
    expectation no longer holds — another add/rotate/remove landed between
    the caller's read and this write — so the caller can answer a retryable
    conflict instead of silently overwriting the newer credential.
    """

    def __init__(self, provider: str) -> None:
        super().__init__(
            f"Server provider credential for '{provider}' changed concurrently"
        )
        self.provider = provider


async def set_server_ai_credential(
    provider: str,
    key: str,
    updated_by: str,
    *,
    expected_generation: int | None = None,
    expect_absent: bool = False,
) -> int:
    """Upsert one admin-stored server provider key (encrypted at rest).

    Provider identity is case-insensitive: a rotate hitting an existing row
    whose spelling differs only in case replaces it (keeping the stored
    spelling) instead of duplicating the provider. Every write assigns the
    next value from the durable global sequence (#350 r3) so in-flight
    key-scoped captures can detect that the credential moved on — including
    a rotation to the same key value, and a removal followed by a re-add.

    The write is a compare-and-swap when the caller names its expectation:
    ``expected_generation`` is the generation it read (a rotate), and
    ``expect_absent`` is "no row yet" (a fresh add) — both tested inside this
    transaction, so a concurrent add/rotate landing after the caller's own
    read is refused with :class:`ServerCredentialConflictError` instead of
    settling on whichever write lands last. Omitted, the write is
    unconditional (seeding a credential no admin raced for).

    Returns the generation this write assigned, from inside the same
    transaction — the only value a capture may bind to. A separate later
    read could observe a concurrent rotation's generation instead (#350
    r3), which would hand the older capture the newer credential's guard.
    """
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await (
            await db.execute(
                "SELECT provider, generation FROM server_ai_providers"
                " WHERE lower(provider) = lower(?)",
                (provider,),
            )
        ).fetchone()
        stored_generation = None if row is None else row[1]
        if expect_absent and row is not None:
            await db.rollback()
            raise ServerCredentialConflictError(provider)
        if expected_generation is not None and stored_generation != expected_generation:
            await db.rollback()
            raise ServerCredentialConflictError(provider)
        canonical = row[0] if row is not None else provider
        # Seed once from the table max (pre-sequence rows), then advance —
        # all inside this transaction, so concurrent upserts serialize on
        # BEGIN IMMEDIATE and never share a generation.
        await db.execute(
            "INSERT INTO server_ai_credential_seq (id, value)"
            " SELECT 1, COALESCE((SELECT max(generation) FROM server_ai_providers), 0)"
            " WHERE NOT EXISTS (SELECT 1 FROM server_ai_credential_seq)"
        )
        await db.execute(
            "UPDATE server_ai_credential_seq SET value = value + 1 WHERE id = 1"
        )
        generation = (
            await (
                await db.execute("SELECT value FROM server_ai_credential_seq")
            ).fetchone()
        )[0]
        await db.execute(
            "INSERT INTO server_ai_providers"
            " (provider, api_key_enc, created_by, updated_by, generation)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(provider) DO UPDATE SET"
            " api_key_enc = excluded.api_key_enc, verified_at = datetime('now'),"
            " updated_by = excluded.updated_by, updated_at = datetime('now'),"
            " generation = excluded.generation",
            (canonical, encrypt_value(key), updated_by, updated_by, generation),
        )
        await db.commit()
        return generation


async def list_server_provider_models() -> list[dict[str, Any]]:
    """List admin-selected (included) server provider model pairs."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT provider, model FROM server_provider_models ORDER BY provider, model"
        )
        return [dict(row) for row in await cursor.fetchall()]


async def list_configured_server_providers() -> set[str]:
    """Lower-cased ids of every provider the server has configured at all.

    A provider is configured when the server holds a key for it, has an
    included model, or has declared a free pair: the three ways a provider
    becomes usable (#347 r4), so a free-pairs-only provider counts even though
    it has no stored key.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT lower(provider) FROM server_ai_providers"
            " UNION SELECT lower(provider) FROM server_provider_models"
            " UNION SELECT lower(provider) FROM free_ai_models"
        )
        return {row[0] for row in await cursor.fetchall()}


async def list_server_provider_key_models() -> list[dict[str, Any]]:
    """List key-scoped model rows captured at add/rotate (#350).

    ``capabilities`` is parsed from its stored JSON so consumers get a
    dict (or ``None``) without each re-implementing the parse. Absence of
    rows for a provider means "no supported listing at last add/rotate"
    — the server pool then falls back to the static catalog.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT provider, model, name, capabilities, reasoning"
            " FROM server_provider_key_models ORDER BY provider, model"
        )
        rows = []
        for row in await cursor.fetchall():
            entry = dict(row)
            try:
                entry["capabilities"] = (
                    json.loads(entry["capabilities"])
                    if entry.get("capabilities")
                    else None
                )
            except ValueError, TypeError:
                entry["capabilities"] = None
            raw_reasoning = entry.get("reasoning")
            entry["reasoning"] = (
                bool(raw_reasoning) if raw_reasoning is not None else None
            )
            rows.append(entry)
        return rows


async def _credential_generation_is(
    db: aiosqlite.Connection, provider: str, expected: int | None
) -> bool:
    """Whether the stored credential's generation still equals ``expected``.

    ``None`` means "no binding" (unconditional). A missing provider row
    never matches: a capture whose credential was removed mid-discovery is
    as superseded as one whose key was rotated (#350 r2).
    """
    if expected is None:
        return True
    row = await (
        await db.execute(
            "SELECT generation FROM server_ai_providers"
            " WHERE lower(provider) = lower(?)",
            (provider,),
        )
    ).fetchone()
    return row is not None and row[0] == expected


async def _provider_has_stored_credential(
    db: aiosqlite.Connection, provider: str
) -> bool:
    """Whether ``provider`` has a stored server key, inside a caller's txn.

    A ``server_ai_providers`` row only ever exists for a stored credential
    (selections live elsewhere), so its presence is the ownership answer.
    """
    row = await (
        await db.execute(
            "SELECT 1 FROM server_ai_providers WHERE lower(provider) = lower(?)",
            (provider,),
        )
    ).fetchone()
    return row is not None


async def set_server_provider_key_models(
    provider: str,
    models: list[dict[str, Any]],
    *,
    expected_generation: int | None = None,
    status: str | None = None,
    only_without_stored_credential: bool = False,
) -> bool:
    """Replace one provider's key-scoped model rows atomically (#350).

    ``models`` holds ``{"id", "name", "capabilities"}`` entries from the
    sidecar's key-scoped discovery. An entry with ``"sentinel": True`` (and
    an empty id) marks "listing supported, zero accessible models" so a
    verified-empty listing stays distinct from "no listing" — the pool
    exposes nothing instead of falling back to the catalog. Any other empty
    id is dropped. Repeated ids are deduplicated (the table keys on
    provider+model and a discovery response repeating an id must not fail
    the write). An empty list clears the rows — the documented fallback to
    the static catalog. Provider identity is case-insensitive: every stored
    spelling of this provider is replaced. Only this provider's rows are
    touched.

    The replacement is generation-bound (#350 r2): when ``expected_generation``
    is given and the stored credential's generation has moved on (a
    concurrent add/rotate/remove — even to the same key value), nothing is
    written and the call returns ``False``, so one key never wears another
    key's listing. ``only_without_stored_credential`` is the deployment-env
    opt-in (#376): "this provider has no stored key" is tested inside the same
    transaction as the row replacement, so a key stored between the caller's
    own check and this write still returns ``False`` with nothing written —
    a check-then-write in the caller cannot close that window. ``status``
    records the capture outcome on the credential row
    (``supported``/``unsupported``/``unavailable``) for the admin listing.
    """
    deduped: dict[str, dict[str, Any]] = {}
    for entry in models:
        if not isinstance(entry.get("id"), str):
            continue
        model = entry["id"]
        if not model.strip() and not entry.get("sentinel"):
            continue
        deduped[model] = entry
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        if not await _credential_generation_is(db, provider, expected_generation):
            await db.commit()
            return False
        if only_without_stored_credential and await _provider_has_stored_credential(
            db, provider
        ):
            await db.commit()
            return False
        await db.execute(
            "DELETE FROM server_provider_key_models WHERE lower(provider) = lower(?)",
            (provider,),
        )
        if deduped:
            await db.executemany(
                "INSERT INTO server_provider_key_models"
                " (provider, model, name, capabilities, reasoning) VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        provider,
                        model,
                        entry.get("name") or model,
                        json.dumps(entry["capabilities"])
                        if isinstance(entry.get("capabilities"), dict)
                        else None,
                        int(entry["reasoning"])
                        if isinstance(entry.get("reasoning"), bool)
                        else None,
                    )
                    for model, entry in sorted(deduped.items())
                ],
            )
        if status is not None:
            await db.execute(
                "UPDATE server_ai_providers SET key_capture_status = ?"
                " WHERE lower(provider) = lower(?)",
                (status, provider),
            )
        await db.commit()
        return True


async def set_server_provider_key_capture_status(
    provider: str, status: str, *, expected_generation: int | None = None
) -> bool:
    """Record a capture outcome without touching the stored model rows.

    Used when discovery failed but the previous listing is kept (refresh,
    #350 r2): the admin listing still reports why the models on screen are
    stale. Generation-bound like the row replacement — returns ``False``
    when the credential moved on.
    """
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        if not await _credential_generation_is(db, provider, expected_generation):
            await db.commit()
            return False
        await db.execute(
            "UPDATE server_ai_providers SET key_capture_status = ?"
            " WHERE lower(provider) = lower(?)",
            (status, provider),
        )
        await db.commit()
        return True


async def set_server_provider_models(
    provider: str, models: list[dict[str, Any]], updated_by: str
) -> None:
    """Replace one provider's selected models and free pairs atomically.

    ``models`` holds ``{"id", "included", "free"}`` entries — only entries
    that are included (or free; ``free ⊆ included`` after caller
    normalization) become selection rows, so a submitted ``included:``
    ``false`` entry deselects instead of persisting. Included models become
    rows in ``server_provider_models``; free flags are written to the same
    ``free_ai_models`` table the standalone free-models management uses.
    Provider identity is case-insensitive: every stored spelling of this
    provider is replaced, so a drifted case never leaves rows behind.
    Only this provider's pairs are touched; other providers' free pairs and
    their creator/timestamp history survive untouched.
    """
    included = sorted(
        {
            entry["id"]
            for entry in models
            if entry.get("id") and (entry.get("included", True) or entry.get("free"))
        }
    )
    free = sorted({entry["id"] for entry in models if entry.get("free")})
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "DELETE FROM server_provider_models WHERE lower(provider) = lower(?)",
            (provider,),
        )
        if included:
            await db.executemany(
                "INSERT INTO server_provider_models (provider, model) VALUES (?, ?)",
                [(provider, model) for model in included],
            )
        # Free-pair identity is case-insensitive on the provider (the same
        # rule set_free_ai_models applies), so a drifted spelling of this
        # provider is synced, never duplicated.
        rows = await (
            await db.execute(
                "SELECT model FROM free_ai_models WHERE lower(provider) = lower(?)",
                (provider,),
            )
        ).fetchall()
        existing = {row[0] for row in rows}
        dropped = existing - set(free)
        if dropped:
            await db.executemany(
                "DELETE FROM free_ai_models WHERE lower(provider) = lower(?) AND model = ?",
                [(provider, model) for model in dropped],
            )
        additions = [model for model in free if model not in existing]
        if additions:
            await db.executemany(
                "INSERT INTO free_ai_models (provider, model, created_by) VALUES (?, ?, ?)",
                [(provider, model, updated_by) for model in additions],
            )
        await db.commit()


async def delete_server_ai_provider(provider: str) -> dict[str, list[str]]:
    """Remove a server provider's key, selected models, and free pairs.

    Returns the affected model ids for the deletion warning payload —
    the frontend renders the confirm from them. Selections and free pairs
    go away with the provider: a removed provider falls back to the full
    catalog (env/ambient credentials), never a stale restricted set.
    """
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        selected = [
            row[0]
            for row in await (
                await db.execute(
                    "SELECT model FROM server_provider_models"
                    " WHERE lower(provider) = lower(?)",
                    (provider,),
                )
            ).fetchall()
        ]
        free = [
            row[0]
            for row in await (
                await db.execute(
                    "SELECT model FROM free_ai_models WHERE lower(provider) = lower(?)",
                    (provider,),
                )
            ).fetchall()
        ]
        await db.execute(
            "DELETE FROM server_ai_providers WHERE lower(provider) = lower(?)",
            (provider,),
        )
        await db.execute(
            "DELETE FROM server_provider_models WHERE lower(provider) = lower(?)",
            (provider,),
        )
        await db.execute(
            "DELETE FROM server_provider_key_models WHERE lower(provider) = lower(?)",
            (provider,),
        )
        await db.execute(
            "DELETE FROM free_ai_models WHERE lower(provider) = lower(?)", (provider,)
        )
        await db.commit()
    return {"selected_models": selected, "free_models": free}


async def auto_include_free_pairs(
    pairs: list[tuple[str, str]], updated_by: str
) -> list[tuple[str, str]]:
    """Normalize ``free ⊆ included`` for managed providers (#347).

    The standalone free-models save declares pairs free without touching
    the per-provider selection, but :func:`scoped_models` restricts a
    managed provider (stored server key or existing selection) to its
    selection — a free pair outside it would vanish from the restricted
    catalog. This adds the missing ``server_provider_models`` rows so the
    free pair is also included, mirroring the normalization the
    server-providers PUT applies. Never-managed providers keep their full
    catalog and need no row. Returns the (provider, model) pairs added.
    """
    added: list[tuple[str, str]] = []
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        managed = {
            row[0].lower()
            for row in await (
                await db.execute("SELECT provider FROM server_ai_providers")
            ).fetchall()
        } | {
            row[0].lower()
            for row in await (
                await db.execute("SELECT DISTINCT provider FROM server_provider_models")
            ).fetchall()
        }
        existing = {
            (row[0].lower(), row[1])
            for row in await (
                await db.execute("SELECT provider, model FROM server_provider_models")
            ).fetchall()
        }
        for provider, model in pairs:
            if not provider or not model:
                continue
            pair = (provider.lower(), model)
            if provider.lower() not in managed or pair in existing:
                continue
            added.append((provider, model))
            existing.add(pair)
        if added:
            await db.executemany(
                "INSERT INTO server_provider_models (provider, model) VALUES (?, ?)",
                added,
            )
            await db.commit()
    if added:
        logger.info(
            "Auto-included %d free pair(s) into managed provider selections",
            len(added),
        )
    return added


async def track_user(username: str) -> None:
    """Track user activity — insert if new, update last_seen if existing.

    Skips reserved or invalid usernames (e.g. ``admin``, ``rootcoz-ai``,
    system tags, malformed values). Pre-existing legacy accounts with the
    reserved ``rootcoz`` prefix still get ``last_seen`` updated in place
    without ever inserting a new row. New users are assigned the
    DEFAULT_USER_ROLE from settings.
    """
    username = _normalize_username(username)
    # Skip reserved or invalid usernames (e.g. 'admin', system tags, malformed cookies),
    # except updating last_seen on pre-existing legacy 'rootcoz*' accounts.
    try:
        _validate_username(username)
    except ValueError:
        if (
            username.startswith(RESERVED_USERNAME_PREFIX)
            and username != AI_SYSTEM_USERNAME
            and username not in _SYSTEM_TAGS
            and ".." not in username
            and USERNAME_PATTERN.match(username)
        ):
            async with _connect_db() as db:
                await db.execute(
                    "UPDATE users SET last_seen = CURRENT_TIMESTAMP WHERE username = ?",
                    (username,),
                )
                await db.commit()
        return

    from rootcoz.config import get_settings

    default_role = get_settings().default_user_role
    async with _connect_db() as db:
        await db.execute(
            "INSERT INTO users (username, role) VALUES (?, ?) "
            "ON CONFLICT(username) DO UPDATE SET last_seen = CURRENT_TIMESTAMP",
            (username, default_role),
        )
        await db.commit()


async def _insert_session_in_tx(
    db: Any,
    *,
    username: str,
    is_admin: bool,
    role: str,
    auth_provider: str | None,
    ttl_hours: int,
    is_ai_session: bool = False,
    is_tool_session: bool = False,
    sso_tokens_enc: str | None = None,
) -> str:
    """Write one sessions row inside the caller's transaction.

    Extracted so a caller that must land a second write with the session (the
    CLI device flow) shares the one insert instead of restating its columns.

    Args:
        db: Open connection with an active transaction.
        username: Owner of the session.
        is_admin: Whether the session carries administrator rights.
        role: Role recorded on the session.
        auth_provider: Authentication provider that issued the session.
        ttl_hours: Lifetime in hours.
        is_ai_session: Whether the session is minted for server-initiated AI
            work, which is what lets a caller claim ``source='ai'`` (#618).
        is_tool_session: Whether the session is minted for an internal AI or
            chat tool call (blocked from database export, user/SSO/identity,
            credential, server-settings, free-model, support-chat, and
            server-provider management endpoints).
        sso_tokens_enc: Encrypted browser-session OIDC tokens, when the login
            carried any. Never set by the CLI device flow.

    Returns:
        The raw session token; only its hash is stored.
    """
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(UTC) + timedelta(hours=ttl_hours)
    await db.execute(
        "INSERT INTO sessions"
        " (token, username, is_admin, expires_at, role, is_ai_session,"
        " is_tool_session, auth_provider, sso_tokens_enc)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            _hash_session_token(token),
            username,
            1 if is_admin else 0,
            expires_at.strftime(SQL_TIMESTAMP_FORMAT),
            role,
            1 if is_ai_session else 0,
            1 if is_tool_session else 0,
            auth_provider,
            sso_tokens_enc,
        ),
    )
    return token


async def create_session(
    username: str,
    is_admin: bool = False,
    ttl_hours: int | None = None,
    role: str = "reviewer",
    is_ai_session: bool = False,
    auth_provider: str | None = None,
    is_tool_session: bool = False,
    sso_tokens_enc: str | None = None,
) -> str:
    """Create an opaque session token. Returns raw token.

    Args:
        username: Owner of the session.
        is_admin: Whether the session carries administrator rights.
        ttl_hours: Lifetime; ``None`` uses the configured session TTL.
        role: Role recorded on the session.
        is_ai_session: Whether the session is minted for server-initiated AI
            work, which is what lets a caller claim ``source='ai'`` (#618).
        auth_provider: Authentication provider that issued the session
            (``google`` / ``github`` / ...). ``None`` means a username and API
            key login; a provider name lets logout end the IdP session too.
        is_tool_session: Whether the session is minted for an internal AI or
            chat tool call (blocked from database export, user/SSO/identity,
            credential, server-settings, free-model, support-chat, and
            server-provider management endpoints).
        sso_tokens_enc: Encrypted browser-session OIDC tokens, when the login
            carried any. Kept off ``get_session`` so auth checks never read it.
    """
    if ttl_hours is None:
        ttl_hours = current_session_ttl_hours()

    async def _insert() -> str:
        async with _connect_db() as db:
            token = await _insert_session_in_tx(
                db,
                username=username,
                is_admin=is_admin,
                role=role,
                auth_provider=auth_provider,
                ttl_hours=ttl_hours,
                is_ai_session=is_ai_session,
                is_tool_session=is_tool_session,
                sso_tokens_enc=sso_tokens_enc,
            )
            await db.commit()
            return token

    # The retry exists so a transient lock never reaches chat preparation's
    # refusal: what a refused Start reports is a storage fault the server could
    # not retry past.
    return await _retry_contended(_insert)


async def get_session(token: str) -> dict[str, Any] | None:
    """Look up a session. Returns None if expired or not found."""
    token_hash = _hash_session_token(token)
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT username, is_admin, role, is_ai_session, is_tool_session,"
            " created_at, expires_at, auth_provider"
            " FROM sessions"
            " WHERE token = ? AND expires_at > datetime('now')",
            (token_hash,),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        session = dict(row)
        session["is_ai_session"] = bool(row["is_ai_session"])
        session["is_tool_session"] = bool(row["is_tool_session"])
        return session


async def renew_session(token: str) -> bool:
    """Extend a session's expiry by SESSION_TTL_HOURS (sliding window).

    Called on each authenticated request to keep active sessions alive.

    Returns True if the session was found and renewed, False otherwise.
    """
    token_hash = _hash_session_token(token)
    new_expires = datetime.now(UTC) + timedelta(hours=current_session_ttl_hours())
    expires_str = new_expires.strftime(SQL_TIMESTAMP_FORMAT)
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE sessions SET expires_at = ? "
            "WHERE token = ? AND expires_at > datetime('now')",
            (expires_str, token_hash),
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_session_sso_tokens(token: str) -> str | None:
    """Return a live session's encrypted token blob, or ``None``.

    Deliberately separate from :func:`get_session`: normal auth checks must never
    carry the token blob, and only the delegated-call path needs it.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT sso_tokens_enc FROM sessions"
            " WHERE token = ? AND expires_at > datetime('now')",
            (_hash_session_token(token),),
        )
        row = await cursor.fetchone()
    return row["sso_tokens_enc"] if row else None


async def update_session_sso_tokens(
    token: str,
    sso_tokens_enc: str | None,
    *,
    expected_sso_tokens_enc: str | None = None,
) -> bool:
    """Replace a live session's encrypted token blob. Returns whether it landed.

    ``expected_sso_tokens_enc`` makes the write compare-and-swap: it lands only
    while the stored blob is still that ciphertext, so a rotation computed from
    a bundle the session has since lost (logout, revocation) is never written
    back over the cleared value.
    """
    token_hash = _hash_session_token(token)
    if expected_sso_tokens_enc is not None:
        sql = (
            "UPDATE sessions SET sso_tokens_enc = ?"
            " WHERE token = ? AND expires_at > datetime('now')"
            " AND sso_tokens_enc = ?"
        )
        params: tuple[str | None, ...] = (
            sso_tokens_enc,
            token_hash,
            expected_sso_tokens_enc,
        )
    else:
        sql = (
            "UPDATE sessions SET sso_tokens_enc = ?"
            " WHERE token = ? AND expires_at > datetime('now')"
        )
        params = (sso_tokens_enc, token_hash)

    async def _update() -> bool:
        async with _connect_db() as db:
            cursor = await db.execute(sql, params)
            await db.commit()
            return cursor.rowcount > 0

    # Retried like ``create_session``: a rotated refresh token lost to a
    # momentary lock would leave the browser session holding a token the IdP
    # has already invalidated.
    return await _retry_contended(_update)


#: The columns a logout needs: who the session belongs to, and which provider
#: issued it. One list so the two readers cannot drift.
_SESSION_IDENTITY_COLUMNS = "username, auth_provider, is_admin, role"


async def get_session_identity(token: str) -> dict[str, Any] | None:
    """Who a session belongs to and which provider issued it, expiry ignored.

    Logout needs both: a browser can hold a cookie past its TTL, and the row it
    names still says which account (for the audit trail) and which IdP session
    (for the end-session call) the cookie stands for. ``get_session`` filters
    expired rows, which is right for authentication and wrong here.

    Args:
        token: Raw session token from the cookie.

    Returns:
        ``{"username": ..., "auth_provider": ..., "is_admin": ..., "role": ...}``,
        or ``None`` when the token names no session at all. The role and admin
        bit exist for the audit row: logout is a public path, so the middleware
        never populates them.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT {_SESSION_IDENTITY_COLUMNS} FROM sessions WHERE token = ?",
            (_hash_session_token(token),),
        )
        row = await cursor.fetchone()
    if row is None:
        return None
    return {
        "username": str(row["username"]),
        "auth_provider": row["auth_provider"] or None,
        "is_admin": bool(row["is_admin"]),
        "role": str(row["role"] or "reviewer"),
    }


async def delete_session(token: str) -> None:
    """Delete a session (logout)."""
    token_hash = _hash_session_token(token)
    async with _connect_db() as db:
        await db.execute("DELETE FROM sessions WHERE token = ?", (token_hash,))
        await db.commit()
    _bump_auth_revocation_version()


# --- SSO identities and CLI device codes -----------------------------------
#
# An identity is the link between a local account and an external subject:
# ``(provider, subject)`` is the stable key, and one user may hold at most one
# identity per provider. Nothing here decides whether the account may act —
# approval lives in rootcoz.auth.approval — and nothing here reads
# ``users.created_via``.


def _now_str() -> str:
    """UTC timestamp for the TEXT ``created_at`` columns of the SSO tables."""
    return datetime.now(UTC).strftime(SQL_TIMESTAMP_FORMAT)


# SSO identity, device-code, and link-ticket persistence lives in
# ``rootcoz.sso_store`` and is re-exported at the bottom of this module.


def _validate_user_status(status: str) -> None:
    """Validate that status is one of the allowed user statuses."""
    if status not in VALID_USER_STATUSES:
        msg = f"Invalid status: '{status}'. Must be one of {VALID_USER_STATUSES}."
        raise ValueError(msg)


def _validate_created_via(created_via: str) -> None:
    """Validate that ``created_via`` is a known provenance value."""
    if created_via not in VALID_CREATED_VIA:
        msg = (
            f"Invalid created_via: '{created_via}'. Must be one of {VALID_CREATED_VIA}."
        )
        raise ValueError(msg)


def _role_for_new_user(role: str) -> str:
    """The role a new row gets: the caller's, or the deployment default.

    One reader for the empty-means-default rule, so every creation path records
    a role decided the same way instead of each restating the fallback.

    Args:
        role: The role the caller asked for, or ``""`` for the default.

    Returns:
        The role to store.
    """
    if role:
        return role
    from rootcoz.config import get_settings

    return get_settings().default_user_role


async def create_keyless_user(
    username: str,
    *,
    status: str = "active",
    role: str = "",
    created_via: str = DEFAULT_CREATED_VIA,
) -> None:
    """Create a user row that holds no API key, and never will unless rotated.

    For a path where something other than a key is the credential (the trusted
    reverse proxy's header). ``create_user`` mints a key and returns it, so a
    caller with nobody to show it to would leave a phantom hash behind: the row
    would look key-bearing while its owner never held the secret. Here the
    column stays NULL, which is the truth.

    Args:
        username: The username to create.
        status: Initial user status ('active', 'pending', 'rejected').
        role: Role to assign. Empty string uses DEFAULT_USER_ROLE from settings.
        created_via: How the account came to exist (a provider name). Recorded
            once at creation, never updated, and never read by an
            authentication decision.

    Raises:
        ValueError: When the name is malformed or reserved, when ``status`` or
            ``created_via`` is not a known value, or when the name already has
            a row.
    """
    username = _normalize_username(username)
    _validate_username(username)
    _validate_user_status(status)
    _validate_created_via(created_via)
    new_role = _role_for_new_user(role)

    # Insert-only, so the unique index is the whole concurrency guard and no
    # read-then-write transaction is needed: the loser of a race sees its
    # ValueError and re-reads the row the winner just wrote.
    #
    # Keyless on purpose — the header is this account's credential, so there is
    # no secret to show and none to leak. That is not the same as "nobody has
    # claimed this name": ``create_user`` refuses every existing row, because a
    # name-based claim would let anyone who knows a provisioned username take
    # the account over, and this project never finds or claims an account by
    # name or email. The recovery path for a person whose proxy went away is an
    # administrator rotating their key (``admin users rotate-key``), which is
    # audited.
    async with _connect_db() as db:
        try:
            await db.execute(
                "INSERT INTO users"
                " (username, api_key_hash, role, status, created_via)"
                " VALUES (?, NULL, ?, ?, ?)",
                (username, new_role, status, created_via),
            )
            await db.commit()
        except Exception as exc:
            if "UNIQUE constraint" in str(exc):
                msg = f"User '{username}' already exists"
                raise ValueError(msg) from exc
            raise


# Registration's only refusal for an existing name. One message whatever the
# row's shape: saying "has a key" or "has none" would tell a stranger which
# names are worth probing. Both remedies are named because the caller cannot
# tell which one applies to them.
_REGISTRATION_NAME_TAKEN = (
    "User '{username}' already exists. Sign in with your API key, or ask an"
    " administrator to issue one (admin users rotate-key)."
)


async def create_user(
    username: str,
    *,
    status: str = "active",
    role: str = "",
    can_view_reports: bool = False,
    can_use_server_providers: bool | None = None,
    created_via: str = DEFAULT_CREATED_VIA,
) -> tuple[str, str]:
    """Create a new user and return its first API key.

    Insert-only: an existing name is always refused, whatever shape its row has.
    A name is not a credential, so registering one must never mint a key for an
    account somebody else already holds — and because the refusal is about
    existence alone, no credential decision on this path reads ``created_via``.

    Args:
        username: The username to create.
        status: Initial user status ('active', 'pending', 'rejected').
        role: Role to assign. Empty string uses DEFAULT_USER_ROLE from settings.
        can_view_reports: Whether the user may access /api/reports/* (admins
            always can, regardless of this flag).
        can_use_server_providers: Initial server-provider grant, or None to keep
            the column default.
        created_via: How the account came to exist (``internal`` / ``admin`` /
            a provider name). Recorded once at creation, never updated, and
            never read by an authentication decision.

    Returns:
        ``(username, raw_api_key)`` — the key is shown once and stored hashed.

    Raises:
        ValueError: When the name is malformed or reserved, when ``status`` or
            ``created_via`` is not a known value, or when the name already has
            an account.

    Uses BEGIN IMMEDIATE to prevent TOCTOU races between the
    existence check and the INSERT.
    """
    username = _normalize_username(username)
    _validate_username(username)
    _validate_user_status(status)
    _validate_created_via(created_via)
    role = _role_for_new_user(role)
    raw_key = generate_api_key()
    key_hash = hash_api_key(raw_key)
    reports_flag = 1 if can_view_reports else 0

    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            # Existence only: reading the row's key or provenance here would
            # make a credential decision depend on how the account was made.
            cursor = await db.execute(
                "SELECT 1 FROM users WHERE username = ?", (username,)
            )
            if await cursor.fetchone():
                # Same message for every existing row, on purpose: telling a
                # keyless row apart from a key-bearing one would show a stranger
                # which names are worth probing.
                msg = _REGISTRATION_NAME_TAKEN.format(username=username)
                raise ValueError(msg)
            await db.execute(
                "INSERT INTO users"
                " (username, api_key_hash, role, status, can_view_reports,"
                " created_via, can_use_server_providers)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    username,
                    key_hash,
                    role,
                    status,
                    reports_flag,
                    created_via,
                    int(bool(can_use_server_providers)),
                ),
            )
            await db.commit()
        except ValueError:
            await db.execute("ROLLBACK")
            raise
        except Exception as exc:
            await db.execute("ROLLBACK")
            if "UNIQUE constraint" in str(exc):
                # The loser of the race answers exactly like the check above.
                msg = _REGISTRATION_NAME_TAKEN.format(username=username)
                raise ValueError(msg) from exc
            raise
    return username, raw_key


async def register_user_with_status(
    username: str, api_key_hash: str, status: str = "active"
) -> int:
    """Register a user with a specific status.

    Creates a new user row with the given API key hash and status.
    Returns the user's row ID.

    Raises ValueError if username is invalid, status is invalid, or already exists.
    """
    username = _normalize_username(username)
    _validate_username(username)
    _validate_user_status(status)
    from rootcoz.config import get_settings

    default_role = get_settings().default_user_role
    async with _connect_db() as db:
        try:
            cursor = await db.execute(
                "INSERT INTO users (username, api_key_hash, role, status) VALUES (?, ?, ?, ?)",
                (username, api_key_hash, default_role, status),
            )
            await db.commit()
            return cursor.lastrowid
        except Exception as exc:
            if "UNIQUE constraint" in str(exc):
                msg = f"User '{username}' already exists"
                raise ValueError(msg) from exc
            raise


async def set_user_status(username: str, status: str) -> bool:
    """Set user status (active/pending/rejected).

    Returns True if the user was found and updated, False otherwise.
    """
    username = _normalize_username(username)
    _validate_user_status(status)
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE users SET status = ? WHERE username = ? AND role != 'admin'",
            (status, username),
        )
        await db.commit()
        if cursor.rowcount > 0:
            _bump_auth_revocation_version()
        return cursor.rowcount > 0


async def approve_pending_user(
    username: str, can_use_server_providers: bool | None = None
) -> bool:
    """Atomically activate a pending non-admin user, optionally setting its grant.

    Return False without changing the grant if the user is no longer pending.
    """
    username = _normalize_username(username)
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE users SET status = 'active', can_use_server_providers = "
            "COALESCE(?, can_use_server_providers) "
            "WHERE username = ? AND status = 'pending' AND role != 'admin'",
            (
                int(can_use_server_providers)
                if can_use_server_providers is not None
                else None,
                username,
            ),
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_user_status(username: str) -> str | None:
    """Get user status. Returns None if user not found."""
    username = _normalize_username(username)
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT status FROM users WHERE username = ?",
            (username,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return dict(row).get("status", "active")


async def record_failed_login(
    username: str, *, threshold: int
) -> dict[str, Any] | None:
    """Count one failed login against the account it names (#379 §I.1).

    Returns ``None`` when the username names no account: an unknown name never
    creates or changes lockout state, so probing invented names cannot make the
    table grow. Otherwise returns ``{"failed_attempts", "locked_at",
    "newly_locked"}``, where ``newly_locked`` is true on exactly the attempt
    that crossed the threshold — the caller writes ``auth.account_locked`` once.

    ``threshold <= 0`` disables lockout entirely and counts nothing, so a later
    threshold change cannot instantly lock accounts on failures that happened
    while lockout was off. An already-locked account keeps its state and its
    counter instead of climbing past the threshold.
    """
    username = _normalize_username(username)
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await (
            await db.execute(
                "SELECT failed_login_count, locked_at FROM users WHERE username = ?",
                (username,),
            )
        ).fetchone()
        if row is None:
            await db.rollback()
            return None
        attempts = int(row["failed_login_count"] or 0)
        locked_at = row["locked_at"]
        if threshold <= 0 or locked_at:
            await db.rollback()
            return {
                "failed_attempts": attempts,
                "locked_at": locked_at,
                "newly_locked": False,
            }
        attempts += 1
        newly_locked = attempts >= threshold
        new_locked_at = audit_timestamp() if newly_locked else None
        await db.execute(
            "UPDATE users SET failed_login_count = ?,"
            " locked_at = COALESCE(?, locked_at) WHERE username = ?",
            (attempts, new_locked_at, username),
        )
        await db.commit()
        return {
            "failed_attempts": attempts,
            "locked_at": new_locked_at or locked_at,
            "newly_locked": newly_locked,
        }


async def settle_login_attempt(username: str) -> str | None:
    """Settle an attempt that authenticated: ``"disabled"``, ``"locked"`` or None.

    A disabled or locked account is refused here, before a session exists, and
    never has its counter reset — the two fields cannot disagree about whether
    the account is usable. An ordinary login resets ``failed_login_count`` to 0
    and leaves ``locked_at`` alone. Returns ``None`` for an identity with no
    ``users`` row (the bootstrap ``admin``), which is not lockable.
    """
    username = _normalize_username(username)
    async with _connect_db() as db:
        row = await (
            await db.execute(
                "SELECT failed_login_count, locked_at, disabled"
                " FROM users WHERE username = ?",
                (username,),
            )
        ).fetchone()
        if row is None:
            return None
        if row["disabled"]:
            return "disabled"
        if row["locked_at"]:
            return "locked"
        if int(row["failed_login_count"] or 0):
            await db.execute(
                "UPDATE users SET failed_login_count = 0"
                " WHERE username = ? AND failed_login_count != 0",
                (username,),
            )
            await db.commit()
        return None


async def unlock_user(username: str) -> dict[str, Any] | None:
    """Clear an account's lock and its failure counter (#379 §I.3).

    Returns ``{"locked_at", "failed_login_count"}`` as they were, so the audit
    row can say what was cleared, or ``None`` when the username names no account.
    """
    username = _normalize_username(username)
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await (
            await db.execute(
                "SELECT locked_at, failed_login_count FROM users WHERE username = ?",
                (username,),
            )
        ).fetchone()
        if row is None:
            await db.rollback()
            return None
        await db.execute(
            "UPDATE users SET locked_at = NULL, failed_login_count = 0"
            " WHERE username = ?",
            (username,),
        )
        await db.commit()
        return {
            "locked_at": row["locked_at"],
            "failed_login_count": int(row["failed_login_count"] or 0),
        }


async def set_user_disabled(
    username: str, disabled: bool, *, requester: str = ""
) -> dict[str, Any] | None:
    """Disable or re-enable an account without deleting it (#379 §I.2).

    Returns the state before the change — ``{"role", "disabled",
    "sessions_invalidated", "refused"}`` — or ``None`` when the username names
    no account. Disabling drops every session of the account, so the disable
    takes effect immediately instead of at the next login; history, comments,
    jobs and audit rows are untouched.

    Two disables are refused, inside this transaction so two admins cannot
    refuse each other's guard (#379): the caller's own account (``"self"``) and
    the last enabled admin (``"last_admin"``, counted excluding the target).
    A refusal writes nothing, leaves ``disabled`` at its prior value and reports
    the reason in ``refused``, for the endpoint to answer 400 and audit. Both
    checks are about the whole admin surface staying reachable, so re-enabling
    is always allowed — it can only widen access.
    """
    username = _normalize_username(username)
    requester = _normalize_username(requester) if requester else ""
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await (
            await db.execute(
                "SELECT role, disabled FROM users WHERE username = ?", (username,)
            )
        ).fetchone()
        if row is None:
            await db.rollback()
            return None
        already_disabled = bool(row["disabled"])
        refused: str | None = None
        if disabled and not already_disabled:
            if requester and username == requester:
                refused = "self"
            elif row["role"] == "admin":
                others = await (
                    await db.execute(
                        "SELECT COUNT(*) FROM users"
                        " WHERE role = 'admin' AND disabled = 0 AND username != ?",
                        (username,),
                    )
                ).fetchone()
                if not others[0]:
                    refused = "last_admin"
        if refused is not None:
            await db.rollback()
            return {
                "role": row["role"],
                "disabled": already_disabled,
                "sessions_invalidated": False,
                "refused": refused,
            }
        cursor = await db.execute(
            "UPDATE users SET disabled = ? WHERE username = ?",
            (1 if disabled else 0, username),
        )
        invalidated = False
        if disabled and cursor.rowcount > 0:
            sessions = await db.execute(
                "DELETE FROM sessions WHERE username = ?", (username,)
            )
            invalidated = sessions.rowcount > 0
        await db.commit()
        _bump_auth_revocation_version()
        return {
            "role": row["role"],
            "disabled": already_disabled,
            "sessions_invalidated": invalidated,
            "refused": None,
        }


async def list_pending_users() -> list[dict[str, Any]]:
    """List users with pending status."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT id, username, role, status, can_view_reports, can_use_server_providers, created_at, last_seen "
            "FROM users WHERE status = 'pending' AND role != 'admin' ORDER BY created_at DESC"
        )
        return [_user_row_to_dict(row) for row in await cursor.fetchall()]


async def rotate_user_key(username: str) -> str:
    """Generate a new API key for a non-admin user. Returns the raw key.

    Raises ValueError if user not found or is an admin user.
    """
    username = _normalize_username(username)
    raw_key = generate_api_key()
    key_hash = hash_api_key(raw_key)
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE users SET api_key_hash = ? WHERE username = ? AND role != 'admin'",
            (key_hash, username),
        )
        if cursor.rowcount == 0:
            msg = f"User '{username}' not found or is an admin user"
            raise ValueError(msg)
        # Invalidate all existing sessions for this user
        await db.execute("DELETE FROM sessions WHERE username = ?", (username,))
        await db.commit()
    _bump_auth_revocation_version()
    return raw_key


async def rotate_own_key(username: str) -> str:
    """Rotate the API key for any user (self-service). Returns the raw key.

    Works for both regular users and admin users.
    Raises ValueError if user not found.
    """
    username = _normalize_username(username)
    raw_key = generate_api_key()
    key_hash = hash_api_key(raw_key)
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE users SET api_key_hash = ? WHERE username = ?",
            (key_hash, username),
        )
        if cursor.rowcount == 0:
            msg = f"User '{username}' not found"
            raise ValueError(msg)
        # Invalidate all existing sessions for this user
        await db.execute("DELETE FROM sessions WHERE username = ?", (username,))
        await db.commit()
    _bump_auth_revocation_version()
    return raw_key


async def user_has_key(username: str) -> bool:
    """Check if a user has an API key set."""
    username = _normalize_username(username)
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT api_key_hash FROM users WHERE username = ?",
            (username,),
        )
        row = await cursor.fetchone()
        return bool(row and row["api_key_hash"])


async def rotate_admin_key(username: str, custom_key: str | None = None) -> str:
    """Generate or set a new API key for an admin user. Returns the raw new key."""
    username = _normalize_username(username)
    if custom_key:
        validate_api_key(custom_key)
        raw_key = custom_key
    else:
        raw_key = generate_api_key()
    key_hash = hash_api_key(raw_key)
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE users SET api_key_hash = ? WHERE username = ? AND role = 'admin'",
            (key_hash, username),
        )
        if cursor.rowcount == 0:
            msg = f"Admin user '{username}' not found"
            raise ValueError(msg)
        # Invalidate all existing sessions for this user
        await db.execute("DELETE FROM sessions WHERE username = ?", (username,))
        await db.commit()
    _bump_auth_revocation_version()
    return raw_key


async def cleanup_expired_sessions() -> int:
    """Remove expired sessions. Returns count deleted."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "DELETE FROM sessions WHERE expires_at <= datetime('now')"
        )
        await db.commit()
        if cursor.rowcount > 0:
            _bump_auth_revocation_version()
        return cursor.rowcount


async def save_user_tokens(
    username: str,
    *,
    github_token: str | None = None,
    gitlab_token: str | None = None,
    jira_email: str | None = None,
    jira_token: str | None = None,
    jira_sa_token: str | None = None,
) -> None:
    """Save encrypted user tokens. Only updates fields that are explicitly provided (not None).

    Pass empty string to clear a field. Omit (None) to leave unchanged.
    """
    updates = []
    params: list[str] = []
    if github_token is not None:
        updates.append("github_token_enc = ?")
        params.append(encrypt_value(github_token))
    if gitlab_token is not None:
        updates.append("gitlab_token_enc = ?")
        params.append(encrypt_value(gitlab_token))
    if jira_email is not None:
        updates.append("jira_email_enc = ?")
        params.append(encrypt_value(jira_email))
    if jira_token is not None:
        updates.append("jira_token_enc = ?")
        params.append(encrypt_value(jira_token))
    if jira_sa_token is not None:
        updates.append("jira_sa_token_enc = ?")
        params.append(encrypt_value(jira_sa_token))

    if not updates:
        return

    params.append(username)
    async with _connect_db() as db:
        await db.execute(
            f"UPDATE users SET {', '.join(updates)} WHERE username = ?",  # columns are hardcoded literals
            params,
        )
        await db.commit()


async def get_user_tokens(username: str) -> dict[str, str]:
    """Get decrypted user tokens.

    Returns dict with github_token, gitlab_token, jira_email, jira_token, jira_sa_token.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT github_token_enc, jira_email_enc, jira_token_enc, "
            "jira_sa_token_enc, gitlab_token_enc FROM users WHERE username = ?",
            (username,),
        )
        row = await cursor.fetchone()
        if not row:
            return {
                "github_token": "",
                "gitlab_token": "",
                "jira_email": "",
                "jira_token": "",
                "jira_sa_token": "",
            }
        return {
            "github_token": decrypt_value(row[0] or ""),
            "jira_email": decrypt_value(row[1] or ""),
            "jira_token": decrypt_value(row[2] or ""),
            "jira_sa_token": decrypt_value(row[3] or ""),
            "gitlab_token": decrypt_value(row[4] or ""),
        }


class UnreadableAiCredentialsError(ValueError):
    """Stored user AI credentials cannot be read safely."""


def _decode_ai_credentials(value: str | None) -> dict[str, str]:
    """Decode credentials or refuse access without exposing stored secrets."""
    if not value:
        return {}
    try:
        data = json.loads(decrypt_value(value))
        if isinstance(data, dict) and all(
            isinstance(k, str) and isinstance(v, str) for k, v in data.items()
        ):
            return data
    except ValueError, TypeError:
        pass
    logger.warning("Unreadable user AI credentials; refusing access")
    raise UnreadableAiCredentialsError("Stored AI credentials are unreadable")


async def get_user_ai_credential_with_generation(
    username: str, provider: str
) -> tuple[str | None, int | None]:
    """Read one provider key and its generation from the same user row."""
    async with _connect_db() as db:
        row = await (
            await db.execute(
                "SELECT ai_credentials_enc, ai_credential_generations FROM users WHERE username = ?",
                (username,),
            )
        ).fetchone()
    if row is None:
        return None, None
    return _decode_ai_credentials(row[0]).get(provider), json.loads(row[1]).get(
        provider, 0
    )


async def get_user_ai_credentials(username: str) -> dict[str, str]:
    """Read the encrypted, provider-ID-keyed credential map for a DB user."""
    async with _connect_db() as db:
        row = await (
            await db.execute(
                "SELECT ai_credentials_enc FROM users WHERE username = ?", (username,)
            )
        ).fetchone()
    return _decode_ai_credentials(row[0]) if row else {}


async def get_user_ai_credential_generation(username: str, provider: str) -> int | None:
    """Read the selected provider's credential generation before a chat AI call."""
    async with _connect_db() as db:
        row = await (
            await db.execute(
                "SELECT ai_credential_generations FROM users WHERE username = ?",
                (username,),
            )
        ).fetchone()
    return json.loads(row[0]).get(provider, 0) if row else None


async def update_user_ai_credential(
    username: str,
    provider: str,
    key: str | None,
    registered_providers: set[str] | None = None,
) -> list[str]:
    """Save a credential and invalidate its chat sessions; refuse unreadable maps.

    ``registered_providers`` is the set of exact provider IDs the sidecar
    currently registers, when known. A lone case-variant credential is
    consolidated as a drifted spelling only when a fresh registration result
    proves that variant is no longer registered — if both spellings are
    registered as distinct providers, or registration could not be confirmed
    (``None``), the credentials are kept separate and rotation touches only
    the exact spelling."""
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await (
            await db.execute(
                "SELECT ai_credentials_enc, ai_credential_generations FROM users WHERE username = ?",
                (username,),
            )
        ).fetchone()
        if row is None:
            raise LookupError("User has no credential store")
        credentials = _decode_ai_credentials(row[0])
        generations = json.loads(row[1])
        # Case-variant spellings of this provider already in the credential
        # map. A lone variant is the same provider under a drifted (re-
        # capitalized) spelling and is consolidated into the requested one;
        # multiple variants mean case-distinct providers coexist as separate
        # credentials, and drift matching must not conflate them.
        variants = [
            k
            for k in credentials
            if isinstance(k, str) and k.lower() == provider.lower()
        ]
        # A lone case-variant consolidates as a drifted spelling only with a
        # successful, fresh registration result proving the old spelling is no
        # longer registered. Unknown registration (None) is never treated as
        # evidence that a spelling is unregistered — the credentials stay
        # separate and rotation touches only the exact spelling.
        unambiguous = len(variants) <= 1 and (
            not variants
            or variants[0] == provider
            or (
                registered_providers is not None
                and variants[0] not in registered_providers
            )
        )
        affected = {*variants, provider} if unambiguous else {provider}
        if key is None:
            unchanged = all(k not in credentials for k in affected)
        else:
            unchanged = bool(affected) and all(
                credentials.get(k) == key for k in affected
            )
        if unchanged:
            await db.commit()
            return []
        # Consolidate a lone old spelling into the requested one so an
        # obsolete case-variant generation can never invalidate fresh
        # sessions: the merged counter carries the variant's history forward.
        if unambiguous:
            for variant in variants:
                if variant != provider:
                    credentials.pop(variant, None)
                    generations[provider] = max(
                        generations.get(provider, 0), generations.pop(variant, 0)
                    )
        if key is None:
            credentials.pop(provider, None)
        else:
            credentials[provider] = key
        generations[provider] = generations.get(provider, 0) + 1
        await db.execute(
            "UPDATE users SET ai_credentials_enc = ?, ai_credential_generations = ?, "
            "ai_credential_generation = ai_credential_generation + 1 WHERE username = ?",
            (encrypt_value(json.dumps(credentials)), json.dumps(generations), username),
        )
        # A session retains its creation-time key in the sidecar. Drop references
        # atomically with the credential so later turns start fresh. Provider
        # matching happens in Python with Unicode lowercasing — SQLite
        # COLLATE NOCASE folds ASCII only, while the ownership check
        # lowercases in Python, so both sides must agree for non-ASCII provider
        # IDs. Drift matching extends only to the unambiguous spellings
        # computed above, never across case-distinct credentials.
        wanted_lower = {a.lower() for a in affected}

        def _spell_match(spelling: Any) -> bool:
            # Unambiguous drift matches case-insensitively; when case-distinct
            # credentials coexist, only the exact spelling is this provider.
            if not isinstance(spelling, str):
                return False
            if unambiguous:
                return spelling.lower() in wanted_lower
            return spelling in affected

        # Revocation discovery stays narrow while the write transaction is
        # held: an index-only DISTINCT scan lists the user's provider
        # spellings, and only spellings that can belong to this provider are
        # fetched back with their session IDs.
        distinct_rows = await (
            await db.execute(
                "SELECT DISTINCT ai_provider FROM chat_messages "
                "WHERE username = ? AND session_id != ''",
                (username,),
            )
        ).fetchall()
        msg_spellings = sorted({r[0] for r in distinct_rows if _spell_match(r[0])})
        msg_rows: list[Any] = []
        for start in range(0, len(msg_spellings), 500):
            spelling_chunk = msg_spellings[start : start + 500]
            msg_rows.extend(
                await (
                    await db.execute(
                        "SELECT DISTINCT session_id, ai_provider FROM chat_messages "
                        "WHERE username = ? AND session_id != '' "
                        f"AND ai_provider IN ({','.join('?' * len(spelling_chunk))})",
                        [username, *spelling_chunk],
                    )
                ).fetchall()
            )
        # Source rows for the candidate session IDs regardless of owner: the
        # join must see other users' rows so a foreign session record is never
        # mistaken for an untracked one.
        src_by_sid: dict[str, Any] = {}
        sids = sorted({sid for sid, _ in msg_rows})
        for start in range(0, len(sids), 500):
            chunk = sids[start : start + 500]
            rows = await (
                await db.execute(
                    "SELECT session_id, username, provider, credential_source "
                    f"FROM ai_session_sources WHERE session_id IN ({','.join('?' * len(chunk))})",
                    chunk,
                )
            ).fetchall()
            src_by_sid.update({r[0]: r for r in rows})
        own_distinct = await (
            await db.execute(
                "SELECT DISTINCT provider FROM ai_session_sources "
                "WHERE username = ? AND credential_source = 'user'",
                (username,),
            )
        ).fetchall()
        own_spellings = sorted({r[0] for r in own_distinct if _spell_match(r[0])})
        own_rows: list[Any] = []
        for start in range(0, len(own_spellings), 500):
            spelling_chunk = own_spellings[start : start + 500]
            own_rows.extend(
                await (
                    await db.execute(
                        "SELECT session_id, provider FROM ai_session_sources "
                        "WHERE username = ? AND credential_source = 'user' "
                        f"AND provider IN ({','.join('?' * len(spelling_chunk))})",
                        [username, *spelling_chunk],
                    )
                ).fetchall()
            )

        sessions = {
            sid
            for sid, msg_provider in msg_rows
            if _spell_match(msg_provider)
            and (
                sid not in src_by_sid
                or (
                    src_by_sid[sid][1] == username
                    and src_by_sid[sid][3] == "user"
                    and _spell_match(src_by_sid[sid][2])
                )
            )
        }
        keyed = [r[0] for r in own_rows if _spell_match(r[1])]
        revoked_ids = sorted(sessions | set(keyed))
        await db.executemany(
            "INSERT OR IGNORE INTO ai_session_sources "
            "(session_id, username, provider, credential_source) VALUES (?, ?, ?, 'revoked')",
            [(sid, username, provider) for sid in sessions],
        )
        await db.executemany(
            "UPDATE chat_messages SET session_id = '', session_revoked = 1 "
            "WHERE username = ? AND session_id = ?",
            [(username, sid) for sid in sessions],
        )
        # Keep tombstones if sidecar deletion fails: an old keyed session must
        # never become an unowned (legacy) session that can be resumed.
        await db.executemany(
            "UPDATE ai_session_sources SET credential_source = 'revoked' "
            "WHERE username = ? AND session_id = ? AND credential_source = 'user'",
            [(username, sid) for sid in revoked_ids],
        )
        await db.commit()
    logger.info(
        "Updated AI credential configuration for user=%s provider=%s",
        username,
        provider,
    )
    return revoked_ids


async def create_ai_session_with_source(
    create: Callable[[], Awaitable[str]],
    username: str,
    provider: str,
    source: str,
    delete: Callable[[str], Awaitable[None]] | None = None,
    expected_generation: int | None = None,
    *,
    get_thinking_meta: Callable[[str], tuple[str, bool]] | None = None,
) -> str:
    """Create outside the write lock, then persist only the selected key's generation."""
    if source == "user" and expected_generation is None:
        expected_generation = await get_user_ai_credential_generation(
            username, provider
        )
        if expected_generation is None:
            raise ValueError("AI credential generation unavailable")
    async with _connect_db() as db:
        identity = await (
            await db.execute("SELECT id FROM users WHERE username = ?", (username,))
        ).fetchone()
    session_id = await create()
    thinking_level, backup_models_locked = (
        get_thinking_meta(session_id) if get_thinking_meta is not None else ("", False)
    )
    active_collision = False

    async def _insert() -> None:
        nonlocal active_collision
        async with _connect_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            if await (
                await db.execute(
                    "SELECT 1 FROM ai_session_sources WHERE session_id = ?",
                    (session_id,),
                )
            ).fetchone():
                # Never delete a returned ID that may belong to another session.
                active_collision = True
                raise ValueError("AI session ID already active")
            if source == "user" or identity:
                current = await (
                    await db.execute(
                        "SELECT id, ai_credential_generations FROM users WHERE username = ?",
                        (username,),
                    )
                ).fetchone()
                if (
                    not current
                    or (identity and current[0] != identity[0])
                    or (
                        source == "user"
                        and json.loads(current[1]).get(provider, 0)
                        != expected_generation
                    )
                ):
                    raise ValueError("AI credential changed during session creation")
            if source == "server":
                server_row = await (
                    await db.execute(
                        "SELECT generation FROM server_ai_providers"
                        " WHERE lower(provider) = lower(?)",
                        (provider,),
                    )
                ).fetchone()
                current_server_generation = (
                    None if server_row is None else server_row[0]
                )
                # NULL-safe: None == None means "no admin-stored key at creation
                # time", which is a valid untracked server session. A rotation
                # during creation is a mismatch and deletes the session below.
                if current_server_generation != expected_generation:
                    raise ValueError("AI credential changed during session creation")
            cursor = await db.execute(
                "INSERT INTO ai_session_sources "
                "(session_id, username, provider, credential_source, credential_generation, "
                "server_credential_generation, thinking_level, backup_models_locked) "
                "VALUES (?, ?, ?, ?, (SELECT COALESCE(json_extract(ai_credential_generations, '$.' || json_quote(?)), 0) "
                "FROM users WHERE username = ?), ?, ?, ?) "
                "ON CONFLICT(session_id) DO NOTHING",
                (
                    session_id,
                    username,
                    provider,
                    source,
                    provider,
                    username,
                    expected_generation if source == "server" else None,
                    thinking_level or "",
                    1 if backup_models_locked else 0,
                ),
            )
            if not cursor.rowcount:
                # An active session already owns this ID; deleting it could kill that session.
                active_collision = True
                raise ValueError("AI session ID already active")
            await db.commit()

    try:
        # The first write a chat Start performs. A contended lock here used to
        # take the whole preparation down — and with it the sidecar session just
        # created — so the lock is retried instead of the session reported lost.
        await _retry_contended(_insert)
    except Exception:
        if not active_collision:
            from pi_sidecar_client import get_sidecar_client

            try:
                await (delete or get_sidecar_client().delete_session)(session_id)
            except OSError, RuntimeError, ValueError:
                logger.warning("Unable to clean up untracked AI session")
        raise
    return session_id


class AiSessionCollisionError(ValueError):
    """A sidecar session ID already belongs to an existing provenance record."""


async def save_ai_session_source(
    session_id: str,
    username: str,
    provider: str,
    source: str,
    expected_account_id: int | None = None,
    *,
    bootstrap_admin: bool = False,
    expected_generation: int | None = None,
    thinking_level: str = "",
    backup_models_locked: bool = False,
) -> None:
    """Remember the source of a sidecar session, never its key.

    For ``source == "server"``, ``expected_generation`` is the
    ``server_ai_providers.generation`` the caller snapshotted before creating the
    session. ``None`` means "no admin-stored key at creation time" and is stored
    as ``NULL`` (untracked, never enforced). A caller that forgets the snapshot
    fails loudly: a provider with a stored key never matches ``None``.
    """
    if bootstrap_admin and (username != "admin" or expected_account_id is not None):
        raise ValueError("Invalid bootstrap admin session owner")

    async def _insert() -> None:
        async with _connect_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            if expected_account_id is not None or bootstrap_admin:
                collision = await (
                    await db.execute(
                        "SELECT 1 FROM ai_session_sources WHERE session_id = ?",
                        (session_id,),
                    )
                ).fetchone()
                if collision:
                    raise AiSessionCollisionError("AI session ID already active")
            if bootstrap_admin:
                account = await (
                    await db.execute("SELECT 1 FROM users WHERE username = 'admin'")
                ).fetchone()
                if account:
                    raise LookupError("Bootstrap admin account unexpectedly exists")
            if expected_account_id is not None:
                account = await (
                    await db.execute(
                        "SELECT 1 FROM users WHERE username = ? AND id = ? "
                        "AND COALESCE(disabled, 0) = 0",
                        (username, expected_account_id),
                    )
                ).fetchone()
                if not account:
                    raise LookupError(
                        "AI session owner account changed during session creation"
                    )
            if source == "server":
                server_row = await (
                    await db.execute(
                        "SELECT generation FROM server_ai_providers"
                        " WHERE lower(provider) = lower(?)",
                        (provider,),
                    )
                ).fetchone()
                current_server_generation = (
                    None if server_row is None else server_row[0]
                )
                if current_server_generation != expected_generation:
                    raise ValueError("AI credential changed during session creation")
            cursor = await db.execute(
                "INSERT INTO ai_session_sources "
                "(session_id, username, provider, credential_source, credential_generation, "
                "server_credential_generation, thinking_level, backup_models_locked) "
                "VALUES (?, ?, ?, ?, (SELECT COALESCE(json_extract(ai_credential_generations, '$.' || json_quote(?)), 0) "
                "FROM users WHERE username = ?), ?, ?, ?) "
                "ON CONFLICT(session_id) DO NOTHING",
                (
                    session_id,
                    username,
                    provider,
                    source,
                    provider,
                    username,
                    expected_generation if source == "server" else None,
                    thinking_level or "",
                    1 if backup_models_locked else 0,
                ),
            )
            if not cursor.rowcount:
                raise AiSessionCollisionError("AI session ID already active")
            await db.commit()

    # A session whose source row is lost to a lock is unusable to every later
    # turn, so a contended ``BEGIN IMMEDIATE`` is retried, not reported.
    await _retry_contended(_insert)


async def get_ai_session_thinking_meta(
    session_id: str,
) -> tuple[str | None, bool]:
    """Return persisted ``(thinking_level, backup_models_locked)`` for *session_id*."""
    if not session_id:
        return None, False
    async with _connect_db() as db:
        row = await (
            await db.execute(
                "SELECT thinking_level, backup_models_locked "
                "FROM ai_session_sources WHERE session_id = ?",
                (session_id,),
            )
        ).fetchone()
        if not row:
            return None, False
        level = str(row["thinking_level"]) if row["thinking_level"] else None
        return level, bool(row["backup_models_locked"])


async def delete_revoked_ai_session(
    session_id: str, delete: Callable[[str], Awaitable[None]]
) -> bool:
    """Claim a revoked session before sidecar I/O, without blocking writers."""
    return await _delete_revoked_ai_session_claimed(session_id, delete)


async def _renew_ai_session_claim(session_id: str, token: str) -> None:
    """Keep a live sidecar deletion from being mistaken for a crashed worker."""
    while True:
        await asyncio.sleep(10)
        async with _connect_db() as db:
            await db.execute(
                "UPDATE ai_session_sources SET claim_expires_at = unixepoch() + 60 "
                "WHERE session_id = ? AND claim_token = ?",
                (session_id, token),
            )
            await db.commit()


_CLAIMABLE_REVOKED_AI_SESSION_SQL = (
    "(claim_token IS NULL OR claim_expires_at < unixepoch())"
)


async def _delete_revoked_ai_session_claimed(
    session_id: str, delete: Callable[[str], Awaitable[None]]
) -> bool:
    token = uuid.uuid4().hex
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE ai_session_sources SET credential_source = 'deleting', "
            "claim_token = ?, claim_expires_at = unixepoch() + 60 "
            "WHERE session_id = ? AND credential_source IN ('revoked', 'deleting') "
            f"AND {_CLAIMABLE_REVOKED_AI_SESSION_SQL}",
            (token, session_id),
        )
        await db.commit()
        if not cursor.rowcount:
            return False
    renewal = asyncio.create_task(_renew_ai_session_claim(session_id, token))
    try:
        await delete(session_id)
        async with _connect_db() as db:
            await db.execute(
                "UPDATE ai_session_sources SET credential_source = 'deleted', "
                "username = '', provider = '', credential_generation = NULL, "
                "claim_token = NULL, claim_expires_at = NULL "
                "WHERE session_id = ? AND credential_source = 'deleting' AND claim_token = ?",
                (session_id, token),
            )
            await db.commit()
    except BaseException:
        # Cancellation/failure is retryable now; a hard crash is retryable at expiry.
        async with _connect_db() as db:
            await db.execute(
                "UPDATE ai_session_sources SET claim_token = NULL, claim_expires_at = NULL "
                "WHERE session_id = ? AND claim_token = ?",
                (session_id, token),
            )
            await db.commit()
        raise
    finally:
        renewal.cancel()
        try:
            await renewal
        except asyncio.CancelledError:
            pass
    return True


async def revoke_ai_session_source(
    session_id: str,
    *,
    only_if_unowned: bool = False,
    username: str | None = None,
    provider: str | None = None,
) -> bool:
    """Tombstone a session, optionally only when owned by the given user/provider."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE ai_session_sources SET credential_source = 'revoked' "
            "WHERE session_id = ? "
            + (
                "AND credential_source = 'revoked'"
                if only_if_unowned
                else "AND credential_source != 'deleted' AND claim_token IS NULL"
            )
            + (
                " AND username = ? AND provider = ?"
                if username is not None and provider is not None
                else ""
            ),
            (session_id, username, provider)
            if username is not None and provider is not None
            else (session_id,),
        )
        await db.commit()
        return bool(cursor.rowcount)


def _generation_rotated(
    generations: dict[str, int], stored_provider: str, recorded: int
) -> bool:
    """Whether a user-credential session's generation no longer matches.

    The generations map is keyed by exact provider spelling. When it contains
    the session's stored spelling, compare against that entry alone — a fresh
    session created under the current spelling must not be invalidated by an
    obsolete counter left under a former spelling. Only when the exact key is
    absent (the spelling was consolidated away or the credential removed) do
    case-variant keys provide the fallback, failing closed when any differs.
    No variant key means generation 0, matching the previous ``json_extract``
    COALESCE default.
    """
    if stored_provider in generations:
        return generations[stored_provider] != recorded
    variants = [
        value
        for key, value in generations.items()
        if isinstance(key, str) and key.lower() == stored_provider.lower()
    ]
    current = variants or [0]
    return any(value != recorded for value in current)


async def get_ai_session_source(session_id: str, username: str, provider: str) -> str:
    """The session's credential source; see :func:`..._with_generation`."""
    source, _generation = await get_ai_session_source_with_generation(
        session_id, username, provider
    )
    return source


async def get_ai_session_source_with_generation(
    session_id: str, username: str, provider: str
) -> tuple[str, int | None]:
    """Reject a known session owned by another user or provider.

    Provider IDs are compared case-insensitively: a custom agent-dir provider
    may change capitalization between catalog refreshes, and a session stored
    under the old spelling must stay usable with the catalog's current exact
    spelling. The credential-generation lookup uses the stored spelling — the
    JSON key the generation was recorded under at session creation.

    A server session bound to an admin-stored key carries the
    ``server_ai_providers.generation`` it was created under and is rejected once
    that generation moves (rotation or deletion). A ``NULL`` generation is an
    untracked session — every pre-change row and every ambient session — and is
    never rejected by generation, so an upgrade cannot kill a live session.

    The returned generation is the one THIS check validated, so a caller never
    has to re-read it: a rotation between the two reads would hand the turn a
    baseline the session was never checked against (#569).
    """
    async with _connect_db() as db:
        row = await (
            await db.execute(
                "SELECT username, provider, credential_source, credential_generation, "
                "server_credential_generation "
                "FROM ai_session_sources WHERE session_id = ?",
                (session_id,),
            )
        ).fetchone()
        generations: dict[str, int] = {}
        if row and row[0] == username:
            gen_row = await (
                await db.execute(
                    "SELECT ai_credential_generations FROM users WHERE username = ?",
                    (username,),
                )
            ).fetchone()
            if gen_row:
                parsed = json.loads(gen_row[0])
                if isinstance(parsed, dict):
                    generations = parsed
    if row and (
        row[0] != username
        or row[1].lower() != provider.lower()
        or row[2] in ("revoked", "deleting", "deleted")
        or (
            row[2] == "user"
            and row[3] is not None
            and _generation_rotated(generations, row[1], row[3])
        )
    ):
        raise ValueError(
            "AI session belongs to another user or provider, or was revoked"
        )
    if not row:
        return "unknown", None
    if row[2] == "server":
        if row[4] is None:
            # Untracked by design: no backfill exists, so this stays the case for
            # the row's whole life and the session resumes as it did before #569.
            logger.debug(
                "untracked server session (legacy or ambient): session_id=%s provider=%s",
                session_id,
                row[1],
            )
        elif row[4] != await get_server_credential_generation(row[1]):
            logger.info(
                "Server AI credential rotated since session creation: session_id=%s"
                " provider=%s",
                session_id,
                row[1],
            )
            raise ValueError("AI session unavailable")
    return row[2], row[4]


# --- Job Metadata ---


async def get_job_metadata(job_name: str) -> dict[str, Any] | None:
    """Get metadata for a specific job.

    Args:
        job_name: The Jenkins job name.

    Returns:
        Metadata dict if found, None otherwise.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT job_name, team, tier, version, labels FROM job_metadata WHERE job_name = ?",
            (job_name,),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return _job_metadata_row_to_dict(row)


def _job_metadata_row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    """Convert a job_metadata row to a dict, parsing the labels JSON."""
    d = dict(row)
    labels_raw = d.get("labels", "[]")
    try:
        parsed = json.loads(labels_raw) if labels_raw else []
        d["labels"] = parsed if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError) as e:
        logger.debug("Failed to parse labels JSON, defaulting to empty: %s", e)
        d["labels"] = []
    return d


async def _upsert_job_metadata_row(
    db: aiosqlite.Connection, item: dict[str, Any]
) -> None:
    """Upsert a single job metadata row."""
    labels_json = json.dumps(item.get("labels") or [])
    await db.execute(
        "INSERT OR REPLACE INTO job_metadata (job_name, team, tier, version, labels) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            item["job_name"],
            item.get("team"),
            item.get("tier"),
            item.get("version"),
            labels_json,
        ),
    )
    # Sync labels to job_metadata_labels table
    labels = item.get("labels") or []
    job_name = item["job_name"]
    await db.execute("DELETE FROM job_metadata_labels WHERE job_name = ?", (job_name,))
    if labels:
        await db.executemany(
            "INSERT OR IGNORE INTO job_metadata_labels (job_name, label) VALUES (?, ?)",
            [(job_name, label) for label in labels],
        )


async def set_job_metadata(
    job_name: str,
    *,
    team: str | None = None,
    tier: str | None = None,
    version: str | None = None,
    labels: list[str] | None = None,
) -> dict[str, Any]:
    """Set or update metadata for a job.

    Uses INSERT OR REPLACE to upsert.

    Args:
        job_name: The Jenkins job name.
        team: Team owning this job.
        tier: Service tier.
        version: Version or release label.
        labels: Arbitrary labels.

    Returns:
        The stored metadata dict.
    """
    async with _connect_db() as db:
        await _upsert_job_metadata_row(
            db,
            {
                "job_name": job_name,
                "team": team,
                "tier": tier,
                "version": version,
                "labels": labels or [],
            },
        )
        await db.commit()
    return {
        "job_name": job_name,
        "team": team,
        "tier": tier,
        "version": version,
        "labels": labels or [],
    }


async def delete_job_metadata(job_name: str) -> bool:
    """Delete metadata for a job.

    Returns:
        True if deleted, False if not found.
    """
    async with _connect_db() as db:
        await db.execute(
            "DELETE FROM job_metadata_labels WHERE job_name = ?",
            (job_name,),
        )
        cursor = await db.execute(
            "DELETE FROM job_metadata WHERE job_name = ?",
            (job_name,),
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_job_metadata_bulk(
    job_names: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Fetch metadata dicts for *job_names* in chunked SQL queries."""
    unique = sorted({name for name in job_names if name})
    if not unique:
        return {}
    result: dict[str, dict[str, Any]] = {}
    chunk_size = 500
    async with _connect_db() as db:
        for start in range(0, len(unique), chunk_size):
            chunk = unique[start : start + chunk_size]
            placeholders = ", ".join("?" for _ in chunk)
            cursor = await db.execute(
                "SELECT job_name, team, tier, version, labels "
                f"FROM job_metadata WHERE job_name IN ({placeholders})",
                chunk,
            )
            for row in await cursor.fetchall():
                result[row["job_name"]] = _job_metadata_row_to_dict(row)
    return result


async def list_jobs_with_metadata(
    *,
    team: str | list[str] = "",
    tier: str | list[str] = "",
    version: str | list[str] = "",
    labels: list[str] | None = None,
    tag_facets: Sequence[TagFacet] | None = None,
) -> list[dict[str, Any]]:
    """List all job metadata entries, optionally filtered in SQL.

    Filters combine with AND logic. Labels belonging to the same configured
    tag facet combine with OR; distinct facets and non-facet labels combine
    with AND via the shared :func:`build_labels_filter` SQL compiler.
    """
    conditions: list[str] = []
    params: list[Any] = []

    for col, val in (("team", team), ("tier", tier), ("version", version)):
        if not val:
            continue
        if isinstance(val, list):
            placeholders = ", ".join("?" for _ in val)
            conditions.append(f"{col} IN ({placeholders})")
            params.extend(val)
        else:
            conditions.append(f"{col} = ?")
            params.append(val)

    if labels:
        active_facets = (
            tag_facets if tag_facets is not None else get_settings().parsed_tag_facets
        )
        build_labels_filter(
            labels,
            "job_name",
            conditions,
            params,
            tag_facets=active_facets,
            ungrouped_mode="and",
        )

    where = " AND ".join(conditions) if conditions else "1=1"

    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT job_name, team, tier, version, labels FROM job_metadata WHERE {where} ORDER BY job_name",
            params,
        )
        rows = await cursor.fetchall()

    return [_job_metadata_row_to_dict(row) for row in rows]


async def get_live_job_labels() -> set[str]:
    """Return every distinct label across live per-analysis and job-level metadata."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT DISTINCT label FROM ("
            "  SELECT label FROM job_metadata_labels "
            "  UNION "
            "  SELECT rml.label FROM result_metadata_labels rml "
            "  JOIN results r ON r.job_id = rml.job_id"
            ")"
        )
        rows = await cursor.fetchall()
    return {row[0] for row in rows if row[0]}


async def get_filter_metadata_options() -> dict[str, list[str]]:
    """Return distinct non-empty filter options across live analyses and job metadata.

    Combines ``result_metadata`` / ``result_metadata_labels`` (restricted to
    existing ``results`` rows so deleted runs never linger in pickers) with
    ``job_metadata`` / ``job_metadata_labels`` via indexed UNION queries.
    """
    async with _connect_db() as db:
        out: dict[str, list[str]] = {}
        for key, col in (("teams", "team"), ("tiers", "tier"), ("versions", "version")):
            cursor = await db.execute(
                f"SELECT DISTINCT {col} FROM ("
                f"  SELECT rm.{col} FROM result_metadata rm "
                f"  JOIN results r ON r.job_id = rm.job_id "
                f"  WHERE rm.{col} IS NOT NULL AND rm.{col} != '' "
                f"  UNION "
                f"  SELECT {col} FROM job_metadata WHERE {col} IS NOT NULL AND {col} != ''"
                f") ORDER BY {col}"
            )
            out[key] = [str(row[0]) for row in await cursor.fetchall() if row[0]]
        cursor = await db.execute(
            "SELECT DISTINCT label FROM ("
            "  SELECT rml.label FROM result_metadata_labels rml "
            "  JOIN results r ON r.job_id = rml.job_id "
            "  WHERE rml.label IS NOT NULL AND rml.label != '' "
            "  UNION "
            "  SELECT label FROM job_metadata_labels WHERE label IS NOT NULL AND label != ''"
            ") ORDER BY label"
        )
        out["labels"] = [str(row[0]) for row in await cursor.fetchall() if row[0]]
    return out


async def get_filter_facets_with_counts(
    facets: Sequence[TagFacet] | None = None,
) -> list[dict[str, Any]]:
    """Return configured tag facets enriched with per-option match counts and missing tags.

    Counts distinct analysis runs (``results.job_id``) whose effective labels
    (per-analysis ``result_metadata_labels`` first, falling back to
    ``job_metadata_labels`` only when ``result_metadata.labels IS NULL``)
    carry at least one of the option's tags (OR semantics). Also flags tags
    absent from both label tables without mutating the configuration.
    """
    active_facets = (
        list(facets) if facets is not None else get_settings().parsed_tag_facets
    )
    if not active_facets:
        return []

    # Deduplicate distinct tag sets across all options and aggregate every
    # option's COUNT(DISTINCT r.job_id) in SQL using a VALUES CTE (chunked
    # well below SQLite's parameter limit) — constant queries, zero N+1.
    unique_tag_sets = sorted(
        {
            tuple(sorted(opt.tags))
            for facet in active_facets
            for opt in facet.options
            if opt.tags
        }
    )
    tag_set_counts: dict[tuple[str, ...], int] = {}

    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT DISTINCT label FROM ("
            "  SELECT label FROM job_metadata_labels "
            "  UNION "
            "  SELECT rml.label FROM result_metadata_labels rml "
            "  JOIN results r ON r.job_id = rml.job_id"
            ")"
        )
        live_labels = {row[0] for row in await cursor.fetchall() if row[0]}

        # Batch tag sets so each query stays under 400 (opt_idx, label) pairs
        # while keeping every option's tags intact within a single batch.
        batch: list[tuple[int, str]] = []
        batch_limit = 400

        async def _flush_batch() -> None:
            if not batch:
                return
            values_sql = ", ".join("(?, ?)" for _ in batch)
            flat_params: list[Any] = []
            for opt_idx, label in batch:
                flat_params.append(opt_idx)
                flat_params.append(label)
            cur = await db.execute(
                f"WITH opt_tags(opt_idx, label) AS (VALUES {values_sql}) "
                "SELECT opt_idx, COUNT(DISTINCT job_id) FROM ("
                "  SELECT ot.opt_idx, rml.job_id "
                "  FROM opt_tags ot "
                "  JOIN result_metadata_labels rml ON rml.label = ot.label "
                "  JOIN results r ON r.job_id = rml.job_id "
                "  UNION "
                "  SELECT ot.opt_idx, r.job_id "
                "  FROM opt_tags ot "
                "  JOIN job_metadata_labels jml ON jml.label = ot.label "
                "  JOIN results r ON r.job_name = jml.job_name "
                "  LEFT JOIN result_metadata rm ON rm.job_id = r.job_id "
                "  WHERE rm.labels IS NULL"
                ") "
                "GROUP BY opt_idx",
                flat_params,
            )
            for opt_idx, count in await cur.fetchall():
                tag_set_counts[unique_tag_sets[int(opt_idx)]] = int(count)
            batch.clear()

        for idx, tag_tuple in enumerate(unique_tag_sets):
            if batch and len(batch) + len(tag_tuple) > batch_limit:
                await _flush_batch()
            for label in tag_tuple:
                batch.append((idx, label))
        await _flush_batch()

    enriched: list[dict[str, Any]] = []
    for facet in active_facets:
        options_out: list[dict[str, Any]] = []
        for opt in facet.options:
            count = tag_set_counts.get(tuple(sorted(opt.tags)), 0)
            missing = [tag for tag in opt.tags if tag not in live_labels]
            options_out.append(
                {
                    "label": opt.label,
                    "tags": list(opt.tags),
                    "count": count,
                    "missing_tags": missing,
                }
            )
        enriched.append(
            {
                "id": facet.id,
                "name": facet.name,
                "options": options_out,
            }
        )
    return enriched


async def bulk_set_metadata(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Bulk upsert job metadata.

    Args:
        items: List of dicts with job_name, team, tier, version, labels.

    Returns:
        Dict with 'updated' count.
    """
    for idx, item in enumerate(items):
        if not item.get("job_name"):
            raise ValueError(
                f"bulk_set_metadata: item at index {idx} is missing 'job_name'"
            )
    async with _connect_db() as db:
        for item in items:
            await _upsert_job_metadata_row(db, item)
        await db.commit()
    return {"updated": len(items)}


_METADATA_SCALAR_FIELDS: tuple[str, ...] = ("team", "tier", "version")


def _clean_explicit_metadata(
    explicit: Mapping[str, str | None] | None,
) -> dict[str, str]:
    """Return trimmed, non-empty explicit scalar metadata fields."""
    if not explicit:
        return {}
    cleaned: dict[str, str] = {}
    for field in _METADATA_SCALAR_FIELDS:
        raw = explicit.get(field)
        if isinstance(raw, str):
            val = raw.strip()
            if val:
                cleaned[field] = val
    return cleaned


async def auto_assign_job_metadata(
    job_name: str,
    rules: list[dict[str, Any]],
    extra_labels: list[str] | None = None,
    explicit: Mapping[str, str | None] | None = None,
) -> dict[str, Any] | None:
    """Auto-assign metadata from explicit request fields, rules, and/or labels.

    Called when a new analysis result is stored.

    Per-field scalar precedence (``team``, ``tier``, ``version``):
    stored non-NULL value → ``explicit`` (request) → ``rules`` → NULL.
    Existing non-NULL columns are never overwritten so manual ``PUT …/metadata``
    corrections stay sticky.

    Labels are merged from existing + rule labels + ``extra_labels``.

    All write paths use ``BEGIN IMMEDIATE`` so concurrent analyses of the
    same job cannot overwrite each other's metadata or labels.

    Args:
        job_name: The CI job name.
        rules: Ordered list of metadata rule dicts.
        extra_labels: Optional caller-supplied labels to merge into
            ``job_metadata.labels`` (case preserved).
        explicit: Optional caller-supplied scalar metadata dict
            (``team``, ``tier``, ``version``). Empty/None values are ignored.

    Returns:
        The assigned/updated metadata dict (including ``sources`` mapping each
        written field to ``"request"``, ``"rules"``, or ``"request+rules"``),
        or None when nothing changed.
    """
    if not job_name:
        return None

    extras = merge_labels(extra_labels)
    rules = rules or []
    explicit_clean = _clean_explicit_metadata(explicit)

    # Nothing to do — no explicit fields, no extras, and no rules to apply.
    if not extras and not rules and not explicit_clean:
        return None

    # Resolve rule match outside the transaction (pure, no DB).
    matched = match_job_metadata(job_name, rules) if rules else None

    # Early exit: nothing to write.
    if not extras and not explicit_clean and matched is None:
        logger.debug(f"auto_assign_job_metadata: no rule matched job '{job_name}'")
        return None

    # All writes go through BEGIN IMMEDIATE to prevent concurrent analyses
    # from overwriting each other's metadata or labels.
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT job_name, team, tier, version, labels "
                "FROM job_metadata WHERE job_name = ?",
                (job_name,),
            )
            row = await cursor.fetchone()
            existing = _job_metadata_row_to_dict(row) if row is not None else {}
            existing_labels = list(existing.get("labels") or [])
            rule_labels = list(matched.get("labels", [])) if matched is not None else []

            scalars: dict[str, str | None] = {}
            sources: dict[str, str] = {}
            for field in _METADATA_SCALAR_FIELDS:
                existing_val = existing.get(field)
                if existing_val is not None:
                    scalars[field] = existing_val
                elif field in explicit_clean:
                    scalars[field] = explicit_clean[field]
                    sources[field] = "request"
                elif matched is not None and matched.get(field):
                    scalars[field] = matched[field]
                    sources[field] = "rules"
                else:
                    scalars[field] = None

            merged_labels = merge_labels(existing_labels, rule_labels, extras)
            if merged_labels != existing_labels:
                existing_set = set(existing_labels)
                extras_set = set(extras)
                from_request = any(lbl not in existing_set for lbl in extras)
                from_rules = any(
                    lbl not in existing_set and lbl not in extras_set
                    for lbl in rule_labels
                )
                if from_request and from_rules:
                    sources["labels"] = "request+rules"
                elif from_request:
                    sources["labels"] = "request"
                elif from_rules:
                    sources["labels"] = "rules"

            if not sources:
                await db.rollback()
                return None

            team = scalars["team"]
            tier = scalars["tier"]
            version = scalars["version"]

            await _upsert_job_metadata_row(
                db,
                {
                    "job_name": job_name,
                    "team": team,
                    "tier": tier,
                    "version": version,
                    "labels": merged_labels,
                },
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    result = {
        "job_name": job_name,
        "team": team,
        "tier": tier,
        "version": version,
        "labels": merged_labels,
        "sources": sources,
    }
    action = "Updated metadata for" if row is not None else "Auto-assigned metadata to"
    logger.info(
        f"{action} job '{job_name}': team={team}, tier={tier}, version={version}, "
        f"labels={merged_labels}, sources={sources}"
    )
    return result


# --- Per-Analysis Result Metadata (#801) ---


def _result_metadata_row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    """Convert a ``result_metadata`` row to a dict, preserving ``labels=None``."""
    d = dict(row)
    labels_raw = d.get("labels")
    if labels_raw is None:
        d["labels"] = None
    else:
        try:
            parsed = json.loads(labels_raw)
            d["labels"] = parsed if isinstance(parsed, list) else []
        except (json.JSONDecodeError, TypeError) as e:
            logger.debug(
                "Failed to parse result_metadata labels JSON, defaulting to empty: %s",
                e,
            )
            d["labels"] = []
    return d


async def _upsert_result_metadata_row(
    db: aiosqlite.Connection,
    job_id: str,
    *,
    team: str | None = None,
    tier: str | None = None,
    version: str | None = None,
    labels: list[str] | None = None,
) -> None:
    """Upsert one ``result_metadata`` row and sync ``result_metadata_labels``.

    ``labels=None`` stores SQL ``NULL`` (leaving ``job_metadata_labels`` fallback
    active); ``labels=[]`` stores ``'[]'`` (explicitly empty, suppressing
    fallback); non-empty ``labels`` stores the JSON list and syncs rows in
    ``result_metadata_labels``.
    """
    normalized_labels = merge_labels(labels) if labels is not None else None
    labels_json = (
        json.dumps(normalized_labels) if normalized_labels is not None else None
    )
    await db.execute(
        "INSERT OR REPLACE INTO result_metadata "
        "(job_id, team, tier, version, labels, updated_at) "
        "VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
        (job_id, team, tier, version, labels_json),
    )
    await db.execute("DELETE FROM result_metadata_labels WHERE job_id = ?", (job_id,))
    if normalized_labels:
        await db.executemany(
            "INSERT OR IGNORE INTO result_metadata_labels (job_id, label) VALUES (?, ?)",
            [(job_id, label) for label in normalized_labels],
        )


async def get_result_metadata(job_id: str) -> dict[str, Any] | None:
    """Return raw per-analysis metadata for *job_id*, or ``None`` if absent."""
    if not job_id:
        return None
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT job_id, team, tier, version, labels "
            "FROM result_metadata WHERE job_id = ?",
            (job_id,),
        )
        row = await cursor.fetchone()
    return _result_metadata_row_to_dict(row) if row is not None else None


async def get_result_metadata_bulk(
    job_ids: Sequence[str],
) -> dict[str, dict[str, Any]]:
    """Fetch raw per-analysis metadata dicts for *job_ids* in chunked queries."""
    unique = sorted({jid for jid in job_ids if jid})
    if not unique:
        return {}
    result: dict[str, dict[str, Any]] = {}
    chunk_size = 500
    async with _connect_db() as db:
        for start in range(0, len(unique), chunk_size):
            chunk = unique[start : start + chunk_size]
            placeholders = ", ".join("?" for _ in chunk)
            cursor = await db.execute(
                "SELECT job_id, team, tier, version, labels "
                f"FROM result_metadata WHERE job_id IN ({placeholders})",
                chunk,
            )
            for row in await cursor.fetchall():
                result[row["job_id"]] = _result_metadata_row_to_dict(row)
    return result


async def set_result_metadata(
    job_id: str,
    *,
    team: str | None = None,
    tier: str | None = None,
    version: str | None = None,
    labels: list[str] | None = None,
) -> dict[str, Any]:
    """Directly upsert per-analysis metadata for *job_id*."""
    normalized_labels = merge_labels(labels) if labels is not None else None
    async with _connect_db() as db:
        await _upsert_result_metadata_row(
            db,
            job_id,
            team=team,
            tier=tier,
            version=version,
            labels=normalized_labels,
        )
        await db.commit()
    return {
        "job_id": job_id,
        "team": team,
        "tier": tier,
        "version": version,
        "labels": normalized_labels,
    }


def _merge_result_and_job_metadata(
    job_name: str,
    rm: dict[str, Any] | None,
    jm: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Merge per-analysis ``result_metadata`` over fallback ``job_metadata``.

    Mirrors the SQL filtering contract 1:1:
    - Each scalar (``team``, ``tier``, ``version``) takes ``rm.<field>`` when
      not ``None``, else falls back to ``jm.<field>``.
    - ``labels`` takes ``rm["labels"]`` when not ``None`` (so explicit ``[]``
      suppresses ``jm["labels"]``), else falls back to ``jm["labels"]``.
    - Returns ``None`` when neither row exists.
    """
    rm_has_value = rm is not None and (
        any(rm.get(f) is not None for f in _METADATA_SCALAR_FIELDS)
        or rm.get("labels") is not None
    )
    if not rm_has_value and jm is None:
        return None
    resolved_job_name = job_name or (jm.get("job_name", "") if jm is not None else "")
    scalars: dict[str, str | None] = {}
    for field in _METADATA_SCALAR_FIELDS:
        rm_val = rm.get(field) if rm is not None else None
        if rm_val is not None:
            scalars[field] = rm_val
        elif jm is not None:
            scalars[field] = jm.get(field)
        else:
            scalars[field] = None
    if rm is not None and rm.get("labels") is not None:
        labels = list(rm["labels"])
    elif jm is not None:
        labels = list(jm.get("labels") or [])
    else:
        labels = []
    return {
        "job_name": resolved_job_name,
        "team": scalars["team"],
        "tier": scalars["tier"],
        "version": scalars["version"],
        "labels": labels,
    }


async def get_effective_result_metadata(
    job_id: str, job_name: str | None = None
) -> dict[str, Any] | None:
    """Return effective metadata for one analysis: ``result_metadata`` first, ``job_metadata`` fallback."""
    if not job_id and not job_name:
        return None
    rm: dict[str, Any] | None = None
    jm: dict[str, Any] | None = None
    async with _connect_db() as db:
        if job_id:
            cursor = await db.execute(
                "SELECT job_id, team, tier, version, labels "
                "FROM result_metadata WHERE job_id = ?",
                (job_id,),
            )
            row = await cursor.fetchone()
            if row is not None:
                rm = _result_metadata_row_to_dict(row)
        if job_name:
            cursor = await db.execute(
                "SELECT job_name, team, tier, version, labels "
                "FROM job_metadata WHERE job_name = ?",
                (job_name,),
            )
            row = await cursor.fetchone()
            if row is not None:
                jm = _job_metadata_row_to_dict(row)
    return _merge_result_and_job_metadata(job_name or "", rm, jm)


async def get_effective_result_metadata_bulk(
    items: Sequence[tuple[str, str]],
) -> dict[str, dict[str, Any]]:
    """Return effective metadata keyed by ``job_id`` for ``(job_id, job_name)`` pairs."""
    if not items:
        return {}
    job_ids = [jid for jid, _ in items if jid]
    job_names = [jname for _, jname in items if jname]
    rm_by_id = await get_result_metadata_bulk(job_ids)
    jm_by_name = await get_job_metadata_bulk(job_names)
    resolved: dict[str, dict[str, Any]] = {}
    for jid, jname in items:
        if not jid:
            continue
        merged = _merge_result_and_job_metadata(
            jname, rm_by_id.get(jid), jm_by_name.get(jname) if jname else None
        )
        if merged is not None:
            resolved[jid] = merged
    return resolved


async def _write_result_metadata_if_live(
    job_id: str,
    job_name: str,
    scalars: dict[str, str | None],
    resolved_labels: list[str] | None,
    candidate_sources: dict[str, str],
    *,
    delete_when_empty: bool = True,
) -> dict[str, Any] | None:
    """Atomically upsert or delete ``result_metadata`` when ``results[job_id]`` exists.

    Refuses to write when ``results[job_id]`` was already deleted (preventing
    stale filter options from outliving deleted runs). When *delete_when_empty*
    is True (ingest), deletes any existing ``result_metadata`` row when all four
    fields resolve to ``None``; when False (replay snapshot), persists an
    all-NULL snapshot row so subsequent reruns remember the deliberate clear
    instead of re-applying ``metadata-rules.yaml``.
    """
    has_any_value = (
        any(scalars[f] is not None for f in _METADATA_SCALAR_FIELDS)
        or resolved_labels is not None
    )
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            exists_cur = await db.execute(
                "SELECT 1 FROM results WHERE job_id = ?", (job_id,)
            )
            if await exists_cur.fetchone() is None:
                await db.rollback()
                return None

            cur_rm = await db.execute(
                "SELECT job_id, team, tier, version, labels "
                "FROM result_metadata WHERE job_id = ?",
                (job_id,),
            )
            rm_row = await cur_rm.fetchone()
            existing_rm = (
                _result_metadata_row_to_dict(rm_row) if rm_row is not None else None
            )

            if delete_when_empty and not has_any_value:
                if existing_rm is None:
                    await db.rollback()
                    return None
                sources: dict[str, str] = {}
                for field in _METADATA_SCALAR_FIELDS:
                    if (
                        existing_rm.get(field) is not None
                        and field in candidate_sources
                    ):
                        sources[field] = candidate_sources[field]
                if (
                    existing_rm.get("labels") is not None
                    and "labels" in candidate_sources
                ):
                    sources["labels"] = candidate_sources["labels"]
                await db.execute(
                    "DELETE FROM result_metadata_labels WHERE job_id = ?", (job_id,)
                )
                await db.execute(
                    "DELETE FROM result_metadata WHERE job_id = ?", (job_id,)
                )
                await db.commit()
                return {
                    "job_id": job_id,
                    "job_name": job_name,
                    "team": None,
                    "tier": None,
                    "version": None,
                    "labels": None,
                    "sources": sources,
                }

            unchanged = (
                existing_rm is not None
                and scalars["team"] == existing_rm.get("team")
                and scalars["tier"] == existing_rm.get("tier")
                and scalars["version"] == existing_rm.get("version")
                and resolved_labels == existing_rm.get("labels")
            )
            if unchanged:
                await db.rollback()
                return None

            sources = {}
            for field in _METADATA_SCALAR_FIELDS:
                prev_val = existing_rm.get(field) if existing_rm is not None else None
                if scalars[field] != prev_val and field in candidate_sources:
                    sources[field] = candidate_sources[field]
            prev_labels = existing_rm.get("labels") if existing_rm is not None else None
            if resolved_labels != prev_labels and "labels" in candidate_sources:
                sources["labels"] = candidate_sources["labels"]

            await _upsert_result_metadata_row(
                db,
                job_id,
                team=scalars["team"],
                tier=scalars["tier"],
                version=scalars["version"],
                labels=resolved_labels,
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    result = {
        "job_id": job_id,
        "job_name": job_name,
        "team": scalars["team"],
        "tier": scalars["tier"],
        "version": scalars["version"],
        "labels": resolved_labels,
        "sources": sources,
    }
    logger.info(
        "Assigned per-analysis metadata for job_id='%s' (job='%s'): "
        "team=%s, tier=%s, version=%s, labels=%s, sources=%s",
        job_id,
        job_name,
        scalars["team"],
        scalars["tier"],
        scalars["version"],
        resolved_labels,
        sources,
    )
    return result


async def assign_result_metadata(
    job_id: str,
    job_name: str,
    rules: list[dict[str, Any]],
    extra_labels: list[str] | None = None,
    explicit: Mapping[str, str | None] | None = None,
    *,
    labels_explicit: bool = False,
) -> dict[str, Any] | None:
    """Assign per-analysis metadata to ``result_metadata`` without mutating ``job_metadata``.

    Per-field scalar precedence (``team``, ``tier``, ``version``):
    1. Explicit non-empty request value (``"request"``) — stored on this analysis.
    2. Current ``metadata-rules.yaml`` match (``"rules"``) — snapshotted on this
       analysis so stale startup-backfilled ``job_metadata`` never hides current rules.
    3. ``NULL`` — falls back to ``job_metadata`` at read/filter/export time.

    Labels semantics:
    - Explicit non-empty request labels: ``merge_labels(rule_labels, extras)``
      stored on this analysis only (never accumulated into ``job_metadata``).
    - Explicit empty ``labels=[]`` (``labels_explicit=True`` and empty): stored
      as ``'[]'`` on this analysis, suppressing both rule labels and
      ``job_metadata_labels`` fallback.
    - Omitted labels (``labels_explicit=False`` and empty): if rules match
      labels, snapshotted on this analysis; else ``NULL`` (falls back to
      ``job_metadata_labels``).

    Deletes any stale provisional ``result_metadata`` row if all fields resolve
    to ``None``, skips writes when ``results[job_id]`` has been deleted, and
    returns ``None`` when nothing changed (idempotent across enqueue/completion).
    """
    if not job_id:
        return None

    extras = merge_labels(extra_labels)
    rules = rules or []
    explicit_clean = _clean_explicit_metadata(explicit)
    matched = match_job_metadata(job_name, rules) if (job_name and rules) else None
    rule_labels = list(matched.get("labels", [])) if matched is not None else []

    scalars: dict[str, str | None] = {}
    candidate_sources: dict[str, str] = {}
    for field in _METADATA_SCALAR_FIELDS:
        if field in explicit_clean:
            scalars[field] = explicit_clean[field]
            candidate_sources[field] = "request"
        elif matched is not None and matched.get(field):
            scalars[field] = matched[field]
            candidate_sources[field] = "rules"
        else:
            scalars[field] = None

    resolved_labels: list[str] | None
    if labels_explicit and not extras:
        resolved_labels = []
        candidate_sources["labels"] = "request"
    elif extras:
        resolved_labels = merge_labels(rule_labels, extras)
        extras_set = set(extras)
        from_rules = any(lbl not in extras_set for lbl in rule_labels)
        candidate_sources["labels"] = "request+rules" if from_rules else "request"
    elif rule_labels:
        resolved_labels = rule_labels
        candidate_sources["labels"] = "rules"
    else:
        resolved_labels = None

    return await _write_result_metadata_if_live(
        job_id, job_name, scalars, resolved_labels, candidate_sources
    )


async def apply_result_metadata_snapshot(
    job_id: str,
    job_name: str,
    snapshot: Mapping[str, Any],
    *,
    overridden_keys: Collection[str] = (),
) -> dict[str, Any] | None:
    """Persist a preserved replay snapshot onto *job_id*, auditing only *overridden_keys*.

    Used by in-place analyze, re-analyze, and waiting-job resume so previously
    snapshotted rule metadata is preserved verbatim without re-evaluating
    changed rules or mis-attributing rule fields as request input.
    """
    if not job_id:
        return None
    scalars: dict[str, str | None] = {
        field: (
            val.strip() or None if isinstance(val := snapshot.get(field), str) else None
        )
        for field in _METADATA_SCALAR_FIELDS
    }
    raw_labels = snapshot.get("labels")
    resolved_labels = merge_labels(raw_labels) if raw_labels is not None else None
    candidate_sources = {
        key: "request"
        for key in overridden_keys
        if key in (*_METADATA_SCALAR_FIELDS, "labels")
    }
    return await _write_result_metadata_if_live(
        job_id,
        job_name,
        scalars,
        resolved_labels,
        candidate_sources,
        delete_when_empty=False,
    )


VALID_CREDENTIAL_SOURCES: frozenset[str] = frozenset({"server", "user", "unknown"})


async def record_token_usage(
    job_id: str,
    ai_provider: str,
    ai_model: str,
    call_type: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    cost_usd: float | None = None,
    duration_ms: int | None = None,
    prompt_chars: int = 0,
    response_chars: int = 0,
    credential_source: str = "unknown",
    error_signature: str = "",
    child_job_name: str = "",
    child_build_number: int = 0,
    failure_id: str = "",
    usage_attempt: str = "",
    success: bool | None = None,
    error_signature_v2: str = "",
    cost_partial: bool = False,
    session_id: str = "",
    username: str = "",
    user_id: int | None = None,
    thinking_level: str = "",
) -> str:
    """Record a single AI call's token usage. Returns the record ID.

    ``error_signature`` stays the frozen anchor for legacy attribution;
    ``error_signature_v2`` carries the group's current-rules hash so every
    member of a v2 group resolves to the same usage row (see
    ``storage.resolve_signature``). ``session_id`` is the pi-sidecar session
    that served the call — the join key for recorded transcripts (#328):
    the transcript filename is ``{session_id}.jsonl``.
    """
    record_id = str(uuid.uuid4())
    total_tokens = input_tokens + output_tokens
    normalized_username = _normalize_username(username) if username else ""
    async with _connect_db() as db:
        stored_username = normalized_username
        stored_user_id: int | None = user_id
        if stored_user_id is not None:
            user_cur = await db.execute(
                "SELECT username FROM users WHERE id = ?", (stored_user_id,)
            )
            matched_row = await user_cur.fetchone()
            if matched_row is None or (
                stored_username and matched_row["username"] != stored_username
            ):
                # The initiating account was deleted while this AI call was in
                # flight (or username/user_id disagree): keep aggregate spend
                # history, drop user attribution so no other account can claim it.
                stored_username = ""
                stored_user_id = None
        elif stored_username:
            user_cur = await db.execute(
                "SELECT id FROM users WHERE username = ?", (stored_username,)
            )
            user_row = await user_cur.fetchone()
            if user_row is not None:
                stored_user_id = int(user_row["id"])

        await db.execute(
            "INSERT INTO ai_token_usage "
            "(id, job_id, ai_provider, ai_model, call_type, input_tokens, output_tokens, "
            "cache_read_tokens, cache_write_tokens, total_tokens, cost_usd, duration_ms, "
            "prompt_chars, response_chars, credential_source, username, user_id, "
            "error_signature, child_job_name, child_build_number, failure_id, "
            "usage_attempt, success, error_signature_v2, cost_partial, session_id, thinking_level) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record_id,
                job_id,
                ai_provider,
                ai_model,
                call_type,
                input_tokens,
                output_tokens,
                cache_read_tokens,
                cache_write_tokens,
                total_tokens,
                cost_usd,
                duration_ms,
                prompt_chars,
                response_chars,
                credential_source,
                stored_username,
                stored_user_id,
                error_signature if call_type in ("primary", "reanalysis") else "",
                child_job_name if call_type in ("primary", "reanalysis") else "",
                child_build_number if call_type in ("primary", "reanalysis") else 0,
                failure_id if call_type == "reanalysis" else "",
                usage_attempt if call_type == "reanalysis" else "",
                None if success is None else int(success),
                error_signature_v2 if call_type in ("primary", "reanalysis") else None,
                int(bool(cost_partial)),
                session_id,
                thinking_level,
            ),
        )
        await db.commit()
    return record_id


def _build_token_usage_where(
    *,
    job_id: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    ai_provider: str | None = None,
    ai_model: str | None = None,
    call_type: str | None = None,
    credential_source: str | None = None,
    username: str | None = None,
    user_id: int | None = None,
    search: str | None = None,
) -> tuple[str, list[Any], bool]:
    """Build shared WHERE clause, bound params, and results-join flag for ai_token_usage u."""
    conditions: list[str] = []
    params: list[Any] = []

    if job_id is not None:
        conditions.append("u.job_id = ?")
        params.append(job_id)
    if start_date:
        conditions.append("u.created_at >= ?")
        params.append(start_date)
    if end_date:
        # Normalize date-only to end of day so records from that day are included
        if len(end_date) == 10:  # YYYY-MM-DD
            end_date = f"{end_date} 23:59:59"
        conditions.append("u.created_at <= ?")
        params.append(end_date)
    if ai_provider:
        conditions.append("u.ai_provider = ?")
        params.append(ai_provider)
    if ai_model:
        conditions.append("u.ai_model = ?")
        params.append(ai_model)
    if call_type:
        conditions.append("u.call_type = ?")
        params.append(call_type)
    if credential_source is not None:
        conditions.append("u.credential_source = ?")
        params.append(credential_source)
    if user_id is not None:
        conditions.append("u.user_id IS NOT NULL AND u.user_id = ?")
        params.append(user_id)
    if username is not None:
        conditions.append("u.username != '' AND u.username = ?")
        params.append(_normalize_username(username))

    search_stripped = search.strip() if search else ""
    if search_stripped:
        pattern = f"%{_like_escape(search_stripped)}%"
        conditions.append(
            "(lower(u.ai_provider) LIKE lower(?) ESCAPE '\\' "
            "OR lower(u.ai_model) LIKE lower(?) ESCAPE '\\' "
            "OR lower(u.job_id) LIKE lower(?) ESCAPE '\\' "
            "OR lower(COALESCE(r.job_name, '')) LIKE lower(?) ESCAPE '\\')"
        )
        params.extend([pattern, pattern, pattern, pattern])

    where_clause = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    return where_clause, params, bool(search_stripped)


async def get_token_usage_for_job(
    job_id: str,
    *,
    username: str | None = None,
    user_id: int | None = None,
    credential_source: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    search: str | None = None,
) -> list[dict[str, Any]]:
    """Get token usage records for a specific job, optionally scoped and filtered."""
    where_clause, params, needs_join = _build_token_usage_where(
        job_id=job_id,
        start_date=start_date,
        end_date=end_date,
        credential_source=credential_source,
        username=username,
        user_id=user_id,
        search=search,
    )
    join_clause = " LEFT JOIN results r ON r.job_id = u.job_id" if needs_join else ""
    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT u.* FROM ai_token_usage u{join_clause}{where_clause} "
            "ORDER BY u.created_at ASC",
            params,
        )
        return [dict(row) for row in await cursor.fetchall()]


# SQLite's default bound-variable limit is 999; chunk session-id IN lists
# well below it so transcript listings never hit "too many SQL variables".
_SESSION_QUERY_CHUNK = 400


async def get_usage_context_for_sessions(
    session_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Latest usage row per session id — business context for transcripts.

    Join contract (#328/#329): a transcript file is named ``{session_id}.jsonl``;
    this maps each id to its most recent ``ai_token_usage`` row (job_id,
    call_type, provider, model) so the transcript list can show what the
    session was for. Chat sessions additionally carry ``chat_messages`` rows.

    The latest row is read SQL-side per session with a deterministic
    rowid tie-break (SQLite's created_at has one-second resolution, so ties
    are real); ids are chunked under SQLite's bound-variable limit.
    """
    context: dict[str, dict[str, Any]] = {}
    async with _connect_db() as db:
        for start in range(0, len(session_ids), _SESSION_QUERY_CHUNK):
            chunk = session_ids[start : start + _SESSION_QUERY_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            cursor = await db.execute(
                "SELECT * FROM ai_token_usage u WHERE u.rowid IN ("
                "SELECT rowid FROM ai_token_usage u2 WHERE u2.session_id = u.session_id "
                "ORDER BY u2.created_at DESC, u2.rowid DESC LIMIT 1) "
                f"AND u.session_id IN ({placeholders})",
                tuple(chunk),
            )
            for row in await cursor.fetchall():
                record = dict(row)
                if record.get("session_id"):
                    context[record["session_id"]] = record
    return context


async def get_chat_context_for_sessions(
    session_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Latest chat message context per session id (chat sessions only).

    The latest message is read SQL-side per session with a deterministic
    rowid tie-break — a bare-column GROUP BY would return username/job_id
    from an arbitrary row among same-second messages.
    """
    context: dict[str, dict[str, Any]] = {}
    if not session_ids:
        return context
    async with _connect_db() as db:
        for start in range(0, len(session_ids), _SESSION_QUERY_CHUNK):
            chunk = session_ids[start : start + _SESSION_QUERY_CHUNK]
            placeholders = ",".join("?" for _ in chunk)
            cursor = await db.execute(
                "SELECT job_id, session_id, username, created_at AS last_activity "
                "FROM chat_messages c WHERE c.rowid IN ("
                "SELECT rowid FROM chat_messages c2 WHERE c2.session_id = c.session_id "
                "ORDER BY c2.created_at DESC, c2.rowid DESC LIMIT 1) "
                f"AND c.session_id IN ({placeholders})",
                tuple(chunk),
            )
            for row in await cursor.fetchall():
                record = dict(row)
                if record.get("session_id"):
                    context[record["session_id"]] = record
    return context


# --- Cost aggregation contract -----------------------------------------
#
# A cost total is ALWAYS a number. An unknown-price row records NULL in
# `cost_usd`, and excluding it from the sum would render a real, known spend as
# "Unavailable" — strictly less useful than the floor we can actually compute,
# and wrong whenever the period also contains priced calls. So every cost
# aggregate sums the priced rows and treats NULL as zero.
#
# What keeps that honest is `cost_partial`: the total is a floor, not a sum,
# whenever any contributing row was excluded. That covers both reasons a row
# can understate its cost — pi-sidecar flagging a prompt that covered only some
# turns, and a row whose price is unknown outright. Callers pair the total with
# priced_calls / total_calls so a floor is never presented as complete spend.
#
# Note the floor is exact, not an estimate: NULL means "no price recorded",
# never "we guessed". A genuinely free model reports cost_usd = 0 and therefore
# counts as priced, so a period of only free calls is a complete $0.00 total
# rather than a floor. That distinction depends on pi-sidecar telling the two
# apart by provenance rather than by value (see pi-config#890 / PR #891 and its
# CONSUMER-GUIDE): only a fabricated placeholder price becomes NULL.
#
# Token columns are NOT NULL, so their COALESCE stays correct on its own.
#
# No rows at all is a genuine zero — nothing was spent, nothing unknown.
#
# This follows the guide's recipe for SQLite: SUM the cost, carry partialness in
# its own expression, and label any total that includes unknown spend as
# incomplete. SUM(COALESCE(cost_usd, 0)) equals a plain SUM(cost_usd) and adds
# the empty-set guard, which would otherwise be NULL rather than 0.
def _total_cost_sql(prefix: str = "") -> str:
    return f"CASE WHEN COUNT(*) = 0 THEN 0 ELSE SUM(COALESCE({prefix}cost_usd, 0)) END"


def _partial_cost_sql(prefix: str = "") -> str:
    return (
        f"CASE WHEN MAX(COALESCE({prefix}cost_partial, 0)) = 1 "
        f"OR COUNT({prefix}cost_usd) < COUNT(*) THEN 1 ELSE 0 END"
    )


_TOTAL_COST_SQL = _total_cost_sql()
# A total is a lower bound when a row was flagged partial OR when at least one
# row had no recorded price and was therefore counted as zero. The second clause
# is the aggregate's own responsibility: a row with no price may predate
# cost_partial, and MAX() over the stored flag alone would miss it.
_PARTIAL_COST_SQL = _partial_cost_sql()


def _compute_cache_hit_pct(input_tokens: int, cache_read_tokens: int) -> float:
    """Compute cache hit percentage as cache_read / (input + cache_read) * 100."""
    read = cache_read_tokens or 0
    denom = (input_tokens or 0) + read
    return round((read / denom) * 100.0, 1) if denom > 0 else 0.0


def _attach_share_pct(
    rows: list[dict[str, Any]], *, total_cost_usd: float | None, total_tokens: int
) -> None:
    """Attach share_pct to each breakdown row (cost-based, or 4-component token fallback)."""
    for row in rows:
        if total_cost_usd is not None and total_cost_usd > 0:
            row["share_pct"] = round(
                ((row.get("cost_usd") or 0.0) / total_cost_usd) * 100.0, 1
            )
        elif total_tokens > 0:
            row_tokens = (
                (row.get("input_tokens") or 0)
                + (row.get("output_tokens") or 0)
                + (row.get("cache_read_tokens") or 0)
                + (row.get("cache_write_tokens") or 0)
            )
            row["share_pct"] = round((row_tokens / total_tokens) * 100.0, 1)
        else:
            row["share_pct"] = 0.0


async def _get_job_token_usage_totals(
    db: aiosqlite.Connection, job_id: str
) -> dict[str, Any] | None:
    """Run the shared per-job aggregate on an open connection."""
    cursor = await db.execute(
        "SELECT COUNT(*) AS total_calls, "
        "SUM(input_tokens) AS total_input_tokens, "
        "SUM(output_tokens) AS total_output_tokens, "
        "SUM(cache_read_tokens) AS total_cache_read_tokens, "
        "SUM(cache_write_tokens) AS total_cache_write_tokens, "
        "SUM(total_tokens) AS total_tokens, "
        f"{_TOTAL_COST_SQL} AS total_cost_usd, "
        "COUNT(cost_usd) AS priced_calls, "
        f"{_PARTIAL_COST_SQL} AS cost_partial, "
        "COALESCE(SUM(duration_ms), 0) AS total_duration_ms, "
        "CASE WHEN SUM(credential_source = 'user') > 0 "
        "AND SUM(credential_source = 'server') > 0 THEN 'mixed' "
        "WHEN SUM(credential_source = 'user') = COUNT(*) THEN 'user' "
        "WHEN SUM(credential_source = 'server') = COUNT(*) THEN 'server' "
        "ELSE 'unknown' END AS credential_source "
        "FROM ai_token_usage WHERE job_id = ?",
        (job_id,),
    )
    totals = dict(await cursor.fetchone())
    return totals if totals["total_calls"] else None


async def get_job_token_usage_totals(job_id: str) -> dict[str, Any] | None:
    """Aggregate one job's usage without loading individual calls."""
    async with _connect_db() as db:
        return await _get_job_token_usage_totals(db, job_id)


async def get_job_token_usage_details(
    job_id: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Return totals and calls from a single SQLite read snapshot."""
    async with _connect_db() as db:
        await db.execute("BEGIN")
        try:
            totals = await _get_job_token_usage_totals(db, job_id)
            if not totals:
                return None, []
            cursor = await db.execute(
                "SELECT * FROM ai_token_usage WHERE job_id = ? ORDER BY created_at ASC",
                (job_id,),
            )
            return totals, [dict(row) for row in await cursor.fetchall()]
        finally:
            await db.rollback()


async def get_token_usage_summary(
    start_date: str | None = None,
    end_date: str | None = None,
    ai_provider: str | None = None,
    ai_model: str | None = None,
    call_type: str | None = None,
    group_by: str | None = None,
    credential_source: str | None = None,
    username: str | None = None,
    user_id: int | None = None,
    search: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Get aggregated token usage with optional filters and grouping.

    group_by can be: provider, model, call_type, credential_source, user, day, week, month, job
    """
    where_clause, params, search_active = _build_token_usage_where(
        start_date=start_date,
        end_date=end_date,
        ai_provider=ai_provider,
        ai_model=ai_model,
        call_type=call_type,
        credential_source=credential_source,
        username=username,
        user_id=user_id,
        search=search,
    )
    totals_join = " LEFT JOIN results r ON r.job_id = u.job_id" if search_active else ""
    breakdown_join = (
        " LEFT JOIN results r ON r.job_id = u.job_id"
        if (search_active or group_by == "job")
        else ""
    )
    u_total_cost = _total_cost_sql("u.")
    u_partial_cost = _partial_cost_sql("u.")

    async with _connect_db() as db:
        # Totals
        totals_query = (
            "SELECT "
            "COALESCE(SUM(u.input_tokens), 0) as total_input_tokens, "
            "COALESCE(SUM(u.output_tokens), 0) as total_output_tokens, "
            "COALESCE(SUM(u.cache_read_tokens), 0) as total_cache_read_tokens, "
            "COALESCE(SUM(u.cache_write_tokens), 0) as total_cache_write_tokens, "
            f"{u_total_cost} as total_cost_usd, "
            "COUNT(u.cost_usd) as priced_calls, "
            "COUNT(*) as total_calls, "
            f"{u_partial_cost} as cost_partial, "
            "COALESCE(SUM(u.duration_ms), 0) as total_duration_ms "
            f"FROM ai_token_usage u{totals_join}{where_clause}"
        )
        cursor = await db.execute(totals_query, params)
        totals = dict(await cursor.fetchone())
        totals["total_cache_hit_pct"] = _compute_cache_hit_pct(
            totals["total_input_tokens"], totals["total_cache_read_tokens"]
        )

        # Breakdown by group
        breakdown: list[dict[str, Any]] = []
        if group_by:
            group_column = {
                "provider": "u.ai_provider",
                "model": "u.ai_provider || ' / ' || u.ai_model",
                "call_type": "u.call_type",
                "credential_source": "u.credential_source",
                "user": "CASE WHEN u.username != '' THEN u.username ELSE '(unattributed)' END",
                "day": "date(u.created_at)",
                "week": "strftime('%Y-W%W', u.created_at)",
                "month": "strftime('%Y-%m', u.created_at)",
                "job": "u.job_id",
            }.get(group_by)

            if group_column:
                job_meta_select = (
                    ", COALESCE(MAX(r.job_name), '') as job_name, "
                    "COALESCE(MAX(r.build_number), 0) as build_number, "
                    "COALESCE(MAX(r.build_id), '') as build_id"
                    if group_by == "job"
                    else ""
                )
                breakdown_params = list(params)
                limit_clause = ""
                if limit is not None:
                    limit_clause = " LIMIT ?"
                    breakdown_params.append(limit)
                breakdown_query = (
                    f"SELECT {group_column} as group_key, "
                    "COALESCE(SUM(u.input_tokens), 0) as input_tokens, "
                    "COALESCE(SUM(u.output_tokens), 0) as output_tokens, "
                    "COALESCE(SUM(u.cache_read_tokens), 0) as cache_read_tokens, "
                    "COALESCE(SUM(u.cache_write_tokens), 0) as cache_write_tokens, "
                    f"{u_total_cost} as cost_usd, "
                    "COUNT(u.cost_usd) as priced_calls, "
                    "COUNT(*) as call_count, "
                    f"{u_partial_cost} as cost_partial, "
                    "CASE WHEN COUNT(u.duration_ms) > 0"
                    " THEN COALESCE(SUM(u.duration_ms), 0)"
                    " / COUNT(u.duration_ms)"
                    " ELSE 0 END as avg_duration_ms"
                    f"{job_meta_select} "
                    f"FROM ai_token_usage u{breakdown_join}{where_clause} "
                    f"GROUP BY {group_column} "
                    # Groups with recorded spend rank by spend (even if partially priced
                    # so high-spend jobs stay in Top N); completely unpriced groups sort last.
                    "ORDER BY (COUNT(u.cost_usd) = 0) ASC, "
                    "COALESCE(SUM(u.cost_usd), 0) DESC, COUNT(*) DESC"
                    f"{limit_clause}"
                )
                cursor = await db.execute(breakdown_query, breakdown_params)
                breakdown = [dict(row) for row in await cursor.fetchall()]
                for row in breakdown:
                    row["cache_hit_pct"] = _compute_cache_hit_pct(
                        row["input_tokens"], row["cache_read_tokens"]
                    )
                full_total_tokens = (
                    (totals["total_input_tokens"] or 0)
                    + (totals["total_output_tokens"] or 0)
                    + (totals["total_cache_read_tokens"] or 0)
                    + (totals["total_cache_write_tokens"] or 0)
                )
                _attach_share_pct(
                    breakdown,
                    total_cost_usd=totals["total_cost_usd"],
                    total_tokens=full_total_tokens,
                )

        return {
            **totals,
            "breakdown": breakdown,
        }


async def get_token_usage_dashboard_summary(
    credential_source: str | None = None,
) -> dict[str, Any]:
    """Get high-level summary for dashboard cards.

    Period keys use rolling windows:
    - ``today``: records created today (date match)
    - ``this_week``: last 7 rolling days (not calendar week)
    - ``this_month``: last 30 rolling days (not calendar month)
    """
    source_clause = (
        " AND u.credential_source = ?" if credential_source is not None else ""
    )
    source_params: tuple[Any, ...] = (
        (credential_source,) if credential_source is not None else ()
    )
    u_total_cost = _total_cost_sql("u.")
    u_partial_cost = _partial_cost_sql("u.")

    async with _connect_db() as db:
        periods = {
            "today": "date(u.created_at) = date('now')",
            "this_week": "u.created_at >= datetime('now', '-7 days')",
            "this_month": "u.created_at >= datetime('now', '-30 days')",
        }

        result: dict[str, Any] = {}
        for period_name, condition in periods.items():
            cursor = await db.execute(
                f"SELECT COUNT(*) as calls, "
                f"COALESCE(SUM(u.total_tokens), 0) as tokens, "
                f"COALESCE(SUM(u.input_tokens), 0) as input_tokens, "
                f"COALESCE(SUM(u.output_tokens), 0) as output_tokens, "
                f"COALESCE(SUM(u.cache_read_tokens), 0) as cache_read_tokens, "
                f"COALESCE(SUM(u.cache_write_tokens), 0) as cache_write_tokens, "
                f"{u_total_cost} as cost_usd, "
                f"COUNT(u.cost_usd) as priced_calls, "
                f"{u_partial_cost} as cost_partial "
                f"FROM ai_token_usage u WHERE {condition}{source_clause}",
                source_params,
            )
            period_row = dict(await cursor.fetchone())
            period_row["cache_hit_pct"] = _compute_cache_hit_pct(
                period_row["input_tokens"], period_row["cache_read_tokens"]
            )
            result[period_name] = period_row

        # Top models by cost
        cursor = await db.execute(
            "SELECT u.ai_provider || ' / ' || u.ai_model as model, COUNT(*) as calls, "
            "COUNT(u.cost_usd) as priced_calls, "
            f"{u_total_cost} as cost_usd, "
            f"{u_partial_cost} as cost_partial "
            "FROM ai_token_usage u "
            f"WHERE u.created_at >= datetime('now', '-30 days'){source_clause} "
            "GROUP BY u.ai_provider, u.ai_model "
            "ORDER BY (COUNT(u.cost_usd) = 0) ASC, "
            "COALESCE(SUM(u.cost_usd), 0) DESC, COUNT(*) DESC LIMIT 5",
            source_params,
        )
        result["top_models"] = [dict(row) for row in await cursor.fetchall()]

        # Top jobs by cost (30-day window, consistent cache_hit_pct & share_pct)
        cursor = await db.execute(
            "SELECT u.job_id, "
            "COALESCE(MAX(r.job_name), '') as job_name, "
            "COALESCE(MAX(r.build_number), 0) as build_number, "
            "COALESCE(MAX(r.build_id), '') as build_id, "
            "COALESCE(SUM(u.input_tokens), 0) as input_tokens, "
            "COALESCE(SUM(u.output_tokens), 0) as output_tokens, "
            "COALESCE(SUM(u.cache_read_tokens), 0) as cache_read_tokens, "
            "COALESCE(SUM(u.cache_write_tokens), 0) as cache_write_tokens, "
            "COUNT(*) as calls, "
            "COUNT(u.cost_usd) as priced_calls, "
            f"{u_total_cost} as cost_usd, "
            f"{u_partial_cost} as cost_partial "
            "FROM ai_token_usage u "
            "LEFT JOIN results r ON r.job_id = u.job_id "
            f"WHERE u.created_at >= datetime('now', '-30 days'){source_clause} "
            "GROUP BY u.job_id "
            "ORDER BY (COUNT(u.cost_usd) = 0) ASC, "
            "COALESCE(SUM(u.cost_usd), 0) DESC, COUNT(*) DESC LIMIT 5",
            source_params,
        )
        top_jobs = [dict(row) for row in await cursor.fetchall()]
        for row in top_jobs:
            row["cache_hit_pct"] = _compute_cache_hit_pct(
                row["input_tokens"], row["cache_read_tokens"]
            )
        month_row = result["this_month"]
        month_total_tokens = (
            (month_row["input_tokens"] or 0)
            + (month_row["output_tokens"] or 0)
            + (month_row["cache_read_tokens"] or 0)
            + (month_row["cache_write_tokens"] or 0)
        )
        _attach_share_pct(
            top_jobs,
            total_cost_usd=month_row["cost_usd"],
            total_tokens=month_total_tokens,
        )
        result["top_jobs"] = top_jobs

        return result


# --- Push Subscriptions ---

MAX_PUSH_SUBSCRIPTIONS_PER_USER = 10


async def save_push_subscription(
    username: str, endpoint: str, p256dh_key: str, auth_key: str
) -> None:
    """Save or update a push subscription for a user.

    Upserts by endpoint — a user can have multiple subscriptions (multiple browsers/devices).
    """
    logger.debug(f"save_push_subscription: username={username}")
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        try:
            await db.execute(
                "INSERT INTO push_subscriptions (username, endpoint, p256dh_key, auth_key) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(endpoint) DO UPDATE SET "
                "username = excluded.username, "
                "p256dh_key = excluded.p256dh_key, "
                "auth_key = excluded.auth_key, "
                "created_at = CURRENT_TIMESTAMP",
                (username, endpoint, p256dh_key, auth_key),
            )
            # Enforce per-user subscription limit: delete oldest beyond the cap
            await db.execute(
                "DELETE FROM push_subscriptions WHERE username = ? AND id NOT IN "
                "(SELECT id FROM push_subscriptions WHERE username = ? ORDER BY created_at DESC, id DESC LIMIT ?)",
                (username, username, MAX_PUSH_SUBSCRIPTIONS_PER_USER),
            )
            await db.commit()
        except Exception:
            await db.execute("ROLLBACK")
            raise


async def delete_push_subscription(endpoint: str, username: str) -> bool:
    """Remove a push subscription by endpoint, scoped to the owning user.

    Returns True if deleted, False if not found or not owned by username.
    """
    logger.debug(f"delete_push_subscription: username={username}")
    async with _connect_db() as db:
        cursor = await db.execute(
            "DELETE FROM push_subscriptions WHERE endpoint = ? AND username = ?",
            (endpoint, username),
        )
        await db.commit()
        deleted = cursor.rowcount > 0
        logger.debug(f"delete_push_subscription: deleted={deleted}")
        return deleted


async def get_push_subscriptions_for_users(
    usernames: list[str],
) -> list[dict[str, Any]]:
    """Get all push subscriptions for a list of usernames.

    Returns list of dicts with: username, endpoint, p256dh_key, auth_key.
    """
    if not usernames:
        return []
    logger.debug(f"get_push_subscriptions_for_users: usernames_count={len(usernames)}")
    async with _connect_db() as db:
        placeholders = ",".join("?" for _ in usernames)
        cursor = await db.execute(
            f"SELECT ps.username, ps.endpoint, ps.p256dh_key, ps.auth_key "
            f"FROM push_subscriptions ps "
            f"LEFT JOIN users u ON u.username = ps.username "
            f"WHERE ps.username IN ({placeholders}) "
            f"AND (ps.username = 'admin' OR ("
            f"u.username IS NOT NULL "
            f"AND COALESCE(u.disabled, 0) = 0 "
            f"AND COALESCE(NULLIF(u.status, ''), 'active') = 'active'))",
            usernames,
        )
        rows = await cursor.fetchall()
        result = [dict(row) for row in rows]
        logger.debug(f"get_push_subscriptions_for_users: count={len(result)}")
        return result


async def delete_stale_push_subscriptions(endpoints: list[str]) -> None:
    """Remove expired/invalid push subscriptions by endpoint."""
    if not endpoints:
        return
    logger.debug(f"delete_stale_push_subscriptions: endpoints_count={len(endpoints)}")
    async with _connect_db() as db:
        placeholders = ",".join("?" for _ in endpoints)
        await db.execute(
            f"DELETE FROM push_subscriptions WHERE endpoint IN ({placeholders})",
            endpoints,
        )
        await db.commit()


async def _fetch_mention_candidates(
    username: str,
    unread_only: bool = False,
) -> list[dict[str, Any]]:
    """Fetch and filter mention candidates for a user.

    Uses SQL LIKE for initial candidate filtering, then refines
    with Python-side regex (detect_mentions) to enforce word-boundary
    semantics. SQLite lacks native regex/word-boundary support.

    Performance note: LIKE '%@user%' is a full table scan (leading wildcard
    precludes index use). For current scale (hundreds to low-thousands of
    comments) this is acceptable. If the comments table grows significantly,
    consider: (1) caching unread counts with TTL invalidated on add_comment,
    (2) pushing LIMIT into SQL for paginated queries, or (3) a denormalized
    mentions table populated on comment creation.
    """
    like_pattern = f"%@{username}%"

    base_where = "c.comment LIKE ?"
    base_params: list[Any] = [like_pattern]

    if unread_only:
        base_where += " AND mr.id IS NULL"

    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT c.id, c.job_id, c.test_name, c.child_job_name, "
            f"c.child_build_number, c.comment, c.username, c.created_at, "
            f"CASE WHEN mr.id IS NOT NULL THEN 1 ELSE 0 END AS is_read "
            f"FROM comments c "
            f"LEFT JOIN mention_reads mr ON mr.comment_id = c.id AND mr.username = ? "
            f"WHERE {base_where} "
            f"ORDER BY c.created_at DESC",
            [username, *base_params],
        )
        rows = await cursor.fetchall()

    # Python-side word-boundary filtering using detect_mentions.
    # SQL LIKE '%@user%' over-matches (e.g. '@username_extra'), so we
    # verify each candidate with regex-based detect_mentions().
    filtered: list[dict[str, Any]] = []
    for row in rows:
        mentioned_users = detect_mentions(row["comment"])
        if username in mentioned_users:
            filtered.append(
                {
                    "id": row["id"],
                    "job_id": row["job_id"],
                    "test_name": row["test_name"],
                    "child_job_name": row["child_job_name"],
                    "child_build_number": row["child_build_number"],
                    "comment": row["comment"],
                    "username": row["username"],
                    "created_at": row["created_at"],
                    "is_read": bool(row["is_read"]),
                }
            )

    return filtered


async def get_mentions_for_user(
    username: str,
    offset: int = 0,
    limit: int = 50,
    unread_only: bool = False,
) -> dict[str, Any]:
    """Get comments that mention @username.

    Returns dict with 'mentions' list, 'total' count, and 'unread_count'.
    When unread_only=True, 'total' reflects the count of unread mentions only
    (matching the filtered result set). 'unread_count' always reflects the
    global unread count for the user (regardless of unread_only filter).

    Each mention includes: id, job_id, test_name, child_job_name,
    child_build_number, comment, username (author), created_at, is_read.
    """
    logger.debug(
        f"get_mentions_for_user: username={username}, offset={offset}, limit={limit}, unread_only={unread_only}"
    )
    filtered = await _fetch_mention_candidates(username, unread_only=unread_only)

    total = len(filtered)
    unread_count = sum(1 for m in filtered if not m["is_read"])
    mentions = filtered[offset : offset + limit]
    logger.debug(
        f"get_mentions_for_user: username={username}, total={total}, returned={len(mentions)}"
    )
    return {"mentions": mentions, "total": total, "unread_count": unread_count}


async def mark_mentions_read(username: str, comment_ids: list[int]) -> None:
    """Mark specific mentions as read for a user."""
    # Note: comment_ids are not validated against actual mentions for this user.
    # Junk rows may accumulate but are harmless — _fetch_mention_candidates
    # re-checks detect_mentions, so non-mentioned comments never surface.
    if not comment_ids:
        return
    logger.debug(
        f"mark_mentions_read: username={username}, comment_ids_count={len(comment_ids)}"
    )
    async with _connect_db() as db:
        await db.executemany(
            "INSERT OR IGNORE INTO mention_reads (username, comment_id) VALUES (?, ?)",
            [(username, cid) for cid in comment_ids],
        )
        await db.commit()


async def get_unread_mention_count(username: str) -> int:
    """Get count of unread mentions for a user."""
    logger.debug(f"get_unread_mention_count: username={username}")
    candidates = await _fetch_mention_candidates(username, unread_only=True)
    count = len(candidates)
    logger.debug(f"get_unread_mention_count: username={username}, count={count}")
    return count


async def mark_all_mentions_read(username: str) -> int:
    """Mark all unread mentions as read for a user. Returns count marked."""
    # Note: small race window between fetch and insert (separate connections).
    # New mentions arriving between steps won't be marked, but the next poll
    # or mark-all call will catch them. This is standard "mark all as of now" semantics.
    logger.debug(f"mark_all_mentions_read: username={username}")
    candidates = await _fetch_mention_candidates(username, unread_only=True)
    if not candidates:
        return 0

    comment_ids = [c["id"] for c in candidates]
    async with _connect_db() as db:
        await db.executemany(
            "INSERT OR IGNORE INTO mention_reads (username, comment_id) VALUES (?, ?)",
            [(username, cid) for cid in comment_ids],
        )
        await db.commit()

    logger.info(
        f"mark_all_mentions_read: username={username}, marked={len(comment_ids)}"
    )
    return len(comment_ids)


async def get_server_settings() -> dict[str, dict[str, Any]]:
    """Get all server setting overrides from DB.

    Returns dict of {key: {"value": str, "updated_by": str, "updated_at": str}}.
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT key, value, updated_by, updated_at FROM server_settings"
        )
        rows = await cursor.fetchall()
        return {
            row["key"]: {
                "value": row["value"],
                "updated_by": row["updated_by"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        }


async def get_server_setting(key: str) -> dict[str, Any] | None:
    """Get a single server setting override. Returns None if not set."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT key, value, updated_by, updated_at FROM server_settings WHERE key = ?",
            (key,),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return {
            "value": row["value"],
            "updated_by": row["updated_by"],
            "updated_at": row["updated_at"],
        }


async def set_server_settings_batch(
    settings: dict[str, str], updated_by: str = ""
) -> None:
    """Set multiple server setting overrides atomically. Records history.

    All rows and their history entries commit in a single transaction — a
    mid-batch failure leaves nothing applied, so the settings import is
    all-or-nothing at the storage layer.
    """
    if not settings:
        return
    async with _connect_db() as db:
        for key, value in settings.items():
            # Read previous value for history
            cursor = await db.execute(
                "SELECT value FROM server_settings WHERE key = ?", (key,)
            )
            row = await cursor.fetchone()
            previous_value = row["value"] if row else None

            await db.execute(
                """INSERT INTO server_settings (key, value, updated_by, updated_at)
                   VALUES (?, ?, ?, datetime('now'))
                   ON CONFLICT(key) DO UPDATE SET
                     value = excluded.value,
                     updated_by = excluded.updated_by,
                     updated_at = excluded.updated_at""",
                (key, value, updated_by),
            )
            # Record in history
            await db.execute(
                """INSERT INTO server_settings_history (key, value, previous_value, action, changed_by)
                   VALUES (?, ?, ?, 'set', ?)""",
                (key, value, previous_value, updated_by),
            )
        await db.commit()
    logger.info("Server settings updated: keys=%s, by=%s", sorted(settings), updated_by)


async def set_server_setting(key: str, value: str, updated_by: str = "") -> None:
    """Set a server setting override (upsert). Records history."""
    await set_server_settings_batch({key: value}, updated_by)


async def delete_server_settings_batch(
    keys: Sequence[str], deleted_by: str = ""
) -> list[str]:
    """Delete one or more server setting overrides atomically and record history.

    Returns the keys that actually existed and were deleted, in input order.
    """
    unique_keys = list(dict.fromkeys(keys))
    if not unique_keys:
        return []
    placeholders = ",".join("?" for _ in unique_keys)
    async with _connect_db() as db:
        cursor = await db.execute(
            f"SELECT key, value FROM server_settings WHERE key IN ({placeholders})",
            tuple(unique_keys),
        )
        existing = {row["key"]: row["value"] for row in await cursor.fetchall()}
        deleted_keys = [k for k in unique_keys if k in existing]
        if not deleted_keys:
            return []
        for k in deleted_keys:
            await db.execute(
                """INSERT INTO server_settings_history (key, value, previous_value, action, changed_by)
                   VALUES (?, '', ?, 'reset', ?)""",
                (k, existing[k], deleted_by),
            )
        del_placeholders = ",".join("?" for _ in deleted_keys)
        await db.execute(
            f"DELETE FROM server_settings WHERE key IN ({del_placeholders})",
            tuple(deleted_keys),
        )
        await db.commit()
    logger.info("Server setting reset: keys=%s, by=%s", deleted_keys, deleted_by)
    return deleted_keys


async def delete_server_setting(key: str, deleted_by: str = "") -> bool:
    """Delete a server setting override (reset to env/default). Records history."""
    return bool(await delete_server_settings_batch([key], deleted_by=deleted_by))


async def delete_server_settings(keys: Collection[str]) -> list[str]:
    """Delete overrides for *keys*; return the keys actually removed.

    Bulk, history-free variant of :func:`delete_server_setting` for keys that
    are no longer settable at all (server-only / env-owned): one statement, no
    history rows, idempotent on a clean DB.
    """
    if not keys:
        return []
    placeholders = ",".join("?" for _ in keys)
    async with _connect_db() as db:
        cursor = await db.execute(
            f"DELETE FROM server_settings WHERE key IN ({placeholders}) RETURNING key",
            tuple(keys),
        )
        removed = [row["key"] for row in await cursor.fetchall()]
        await db.commit()
    if removed:
        logger.info("Server settings purged (server-only keys): %s", sorted(removed))
    return removed


async def get_server_settings_history(
    key: str | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    """Get server settings change history, optionally filtered by key."""
    async with _connect_db() as db:
        if key:
            cursor = await db.execute(
                """SELECT id, key, value, previous_value, action, changed_by, changed_at
                   FROM server_settings_history
                   WHERE key = ?
                   ORDER BY id DESC LIMIT ?""",
                (key, limit),
            )
        else:
            cursor = await db.execute(
                """SELECT id, key, value, previous_value, action, changed_by, changed_at
                   FROM server_settings_history
                   ORDER BY id DESC LIMIT ?""",
                (limit,),
            )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def add_chat_message(
    job_id: str,
    role: str,
    content: str,
    username: str = "",
    ai_provider: str = "",
    ai_model: str = "",
    session_id: str = "",
    status: str = "completed",
    credential_generation: int | None = None,
    thinking_level: str = "off",
    requested_thinking_level: str = "",
) -> int:
    """Add a chat message and return its id, or zero if credentials rotated."""

    async def _insert() -> int:
        async with _connect_db() as db:
            cursor = await db.execute(
                "INSERT INTO chat_messages (job_id, role, content, username, ai_provider, ai_model, session_id, status, thinking_level, requested_thinking_level) "
                "SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ? WHERE ? IS NULL OR EXISTS "
                "(SELECT 1 FROM users WHERE username = ? "
                "AND COALESCE(json_extract(ai_credential_generations, '$.' || json_quote(?)), 0) = ?)",
                (
                    job_id,
                    role,
                    content,
                    username,
                    ai_provider,
                    ai_model,
                    session_id,
                    status,
                    thinking_level or "off",
                    requested_thinking_level or "",
                    credential_generation,
                    username,
                    ai_provider,
                    credential_generation,
                ),
            )
            await db.commit()
            return (cursor.lastrowid or 0) if cursor.rowcount else 0

    # This row is the session marker a Start is judged by: a locked write must
    # not drop the session the preparation has just created.
    return await _retry_contended(_insert)


async def add_chat_message_pair(
    job_id: str,
    user_content: str,
    username: str = "",
    ai_provider: str = "",
    ai_model: str = "",
    notice: str = "",
) -> tuple[int, int]:
    """Insert user message + assistant placeholder atomically.

    ``notice`` is a server-authored ``system`` row written between them, so a
    cause the server states about this very request renders under the request
    and above the answer it corrects.

    Returns (user_msg_id, assistant_msg_id).
    """
    async with _connect_db() as db:
        cursor = await db.execute(
            "INSERT INTO chat_messages (job_id, role, content, username, ai_provider, ai_model, session_id, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, "user", user_content, username, "", "", "", "completed"),
        )
        user_msg_id = cursor.lastrowid or 0
        if notice:
            await db.execute(
                "INSERT INTO chat_messages (job_id, role, content, username, ai_provider, ai_model, session_id, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, "system", notice, username, "", "", "", "completed"),
            )
        cursor = await db.execute(
            "INSERT INTO chat_messages (job_id, role, content, username, ai_provider, ai_model, session_id, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, "assistant", "", username, ai_provider, ai_model, "", "pending"),
        )
        assistant_msg_id = cursor.lastrowid or 0
        await db.commit()
        return user_msg_id, assistant_msg_id


_CHAT_MESSAGE_COLUMNS = (
    "id, job_id, role, content, username, ai_provider, ai_model, "
    "CASE WHEN session_revoked = 1 THEN '' ELSE session_id END AS session_id, "
    "status, created_at"
)


async def _chat_messages_on(
    db: aiosqlite.Connection,
    job_id: str,
    limit: int | None,
    offset: int,
    username: str,
) -> list[dict[str, Any]]:
    """Chat messages for a job on an open connection, ordered by id ASC."""
    limit_clause = "LIMIT ? OFFSET ?" if limit is not None else ""
    params: tuple[Any, ...]
    if username:
        base = (
            f"SELECT {_CHAT_MESSAGE_COLUMNS} "
            f"FROM chat_messages WHERE job_id = ? AND username = ? ORDER BY id ASC {limit_clause}"
        )
        params = (
            (job_id, username, limit, offset)
            if limit is not None
            else (job_id, username)
        )
    else:
        base = (
            f"SELECT {_CHAT_MESSAGE_COLUMNS} "
            f"FROM chat_messages WHERE job_id = ? ORDER BY id ASC {limit_clause}"
        )
        params = (job_id, limit, offset) if limit is not None else (job_id,)
    rows = await (await db.execute(base, params)).fetchall()
    return [dict(row) for row in rows]


async def get_chat_messages(
    job_id: str, limit: int | None = 200, offset: int = 0, username: str = ""
) -> list[dict[str, Any]]:
    """Get chat messages for a job, ordered by id ASC.

    Args:
        limit: Max messages to return. None = no limit.
    """
    async with _connect_db() as db:
        return await _chat_messages_on(db, job_id, limit, offset, username)


async def get_chat_message_max_id(job_id: str, username: str = "") -> int:
    """The id of the newest stored message in a chat, 0 when it has none.

    One indexed aggregate: callers that need a watermark get it without
    loading the transcript.
    """
    where, params = (
        ("job_id = ? AND username = ?", (job_id, username))
        if username
        else ("job_id = ?", (job_id,))
    )
    async with _connect_db() as db:
        row = await (
            await db.execute(f"SELECT MAX(id) FROM chat_messages WHERE {where}", params)
        ).fetchone()
    return (row[0] or 0) if row else 0


async def get_chat_user_messages_since(
    job_id: str, *, after_id: int, limit: int, username: str
) -> list[dict[str, Any]]:
    """This user's newest *limit* user-role messages newer than *after_id*.

    Newest first, so a caller looking for one reply reads at most *limit* rows
    however long the conversation is. ``username`` is required: an empty one
    would be every user's messages, which is never a consent check.
    """
    async with _connect_db() as db:
        rows = await (
            await db.execute(
                "SELECT id, job_id, role, content, username, created_at "
                "FROM chat_messages WHERE job_id = ? AND username = ? "
                "AND role = 'user' AND id > ? ORDER BY id DESC LIMIT ?",
                (job_id, username, after_id, limit),
            )
        ).fetchall()
    return [dict(row) for row in rows]


async def _latest_chat_session_on(
    db: aiosqlite.Connection, job_id: str, username: str
) -> dict[str, Any] | None:
    """Latest Start row on an open connection, or None when none is usable."""
    row = await (
        await db.execute(
            "SELECT m.ai_provider, m.ai_model, m.session_id, m.thinking_level, "
            "CASE WHEN m.requested_thinking_level != '' THEN m.requested_thinking_level "
            "ELSE COALESCE("
            "(SELECT r.requested_thinking_level FROM chat_messages r "
            "WHERE r.session_id = m.session_id "
            "AND r.requested_thinking_level != '' "
            "ORDER BY r.id DESC LIMIT 1), ''"
            ") END AS requested_thinking_level, "
            "m.session_revoked "
            "FROM chat_messages m "
            "WHERE m.job_id = ? AND m.username = ? AND m.role = 'assistant' "
            "AND (m.session_id != '' OR m.session_revoked = 1) "
            "ORDER BY m.id DESC LIMIT 1",
            (job_id, username),
        )
    ).fetchone()
    if not row or not row["session_id"] or row["session_revoked"]:
        return None
    return {
        "ai_provider": row["ai_provider"],
        "ai_model": row["ai_model"],
        "session_id": row["session_id"],
        "thinking_level": row["thinking_level"],
        "requested_thinking_level": row["requested_thinking_level"],
    }


async def _count_chat_messages_on(
    db: aiosqlite.Connection, job_id: str, username: str
) -> int:
    """Total chat message count on an open connection."""
    if username:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM chat_messages WHERE job_id = ? AND username = ?",
            (job_id, username),
        )
    else:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM chat_messages WHERE job_id = ?",
            (job_id,),
        )
    row = await cursor.fetchone()
    return row[0] if row else 0


async def get_chat_history_snapshot(
    job_id: str, limit: int | None = 200, offset: int = 0, username: str = ""
) -> tuple[list[dict[str, Any]], int, dict[str, Any] | None]:
    """Read messages, total, and the latest session from one snapshot.

    History reads skip the per-user chat lock while a workspace is being
    prepared, so every field must come from the same read transaction —
    otherwise a concurrent Start can land between two queries and produce
    messages and session metadata describing different states.
    """
    async with _connect_db() as db:
        # Deferred transaction: SQLite pins one WAL snapshot at the first read
        # and holds it until commit, so concurrent writes cannot split the read.
        await db.execute("BEGIN")
        messages = await _chat_messages_on(db, job_id, limit, offset, username)
        total = await _count_chat_messages_on(db, job_id, username)
        session = await _latest_chat_session_on(db, job_id, username)
        await db.commit()
        return messages, total, session


async def get_latest_chat_session(job_id: str, username: str) -> dict[str, Any] | None:
    """Return the latest Start, or None when its credential was revoked."""
    async with _connect_db() as db:
        return await _latest_chat_session_on(db, job_id, username)


async def get_chat_session_thinking_level(session_id: str) -> str | None:
    """Return the persisted thinking_level for a chat session_id, if known."""
    if not session_id:
        return None
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT thinking_level FROM chat_messages "
            "WHERE session_id = ? AND thinking_level != '' "
            "ORDER BY id DESC LIMIT 1",
            (session_id,),
        )
        row = await cursor.fetchone()
        return str(row["thinking_level"]) if row and row["thinking_level"] else None


async def count_chat_messages(job_id: str, username: str = "") -> int:
    """Count total chat messages for a job."""
    async with _connect_db() as db:
        return await _count_chat_messages_on(db, job_id, username)


async def delete_chat_message_by_id(msg_id: int) -> None:
    """Delete a single chat message by its id."""
    async with _connect_db() as db:
        await db.execute("DELETE FROM chat_messages WHERE id = ?", (msg_id,))
        await db.commit()


async def _revoke_chat_session_sources(
    db: aiosqlite.Connection, where: str, params: tuple[str, ...]
) -> None:
    """Tombstone only sessions still owned by the deleted chat messages."""
    await db.execute(
        "UPDATE ai_session_sources SET credential_source = 'revoked' "
        "WHERE credential_source NOT IN ('revoked', 'deleted') AND claim_token IS NULL AND EXISTS ("
        "SELECT 1 FROM chat_messages WHERE session_id = ai_session_sources.session_id "
        "AND username = ai_session_sources.username "
        "AND ai_provider = ai_session_sources.provider "
        f"AND {where})",
        params,
    )


async def list_revoked_ai_sessions(
    *,
    limit: int | None = None,
    after_session_id: str | None = None,
    claimable_only: bool = False,
) -> list[str]:
    """Find tombstones awaiting sidecar deletion, including earlier failed attempts."""
    sql = (
        "SELECT session_id FROM ai_session_sources "
        "WHERE credential_source IN ('revoked', 'deleting')"
    )
    params: list[int | str] = []
    if claimable_only:
        sql += f" AND {_CLAIMABLE_REVOKED_AI_SESSION_SQL}"
    if after_session_id is not None:
        sql += " AND session_id > ?"
        params.append(after_session_id)
    sql += " ORDER BY session_id ASC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    async with _connect_db() as db:
        rows = await (await db.execute(sql, tuple(params))).fetchall()
    return [row[0] for row in rows]


async def delete_chat_messages(job_id: str, username: str = "") -> int:
    """Delete all chat messages for a job (optionally scoped to a user). Returns count deleted."""
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        if username:
            await _revoke_chat_session_sources(
                db, "job_id = ? AND chat_messages.username = ?", (job_id, username)
            )
            cursor = await db.execute(
                "DELETE FROM chat_messages WHERE job_id = ? AND username = ?",
                (job_id, username),
            )
        else:
            await _revoke_chat_session_sources(db, "job_id = ?", (job_id,))
            cursor = await db.execute(
                "DELETE FROM chat_messages WHERE job_id = ?",
                (job_id,),
            )
        await db.commit()
        return cursor.rowcount


_STALE_APPLYING_SECONDS = 60
_ACTIVE_APPLYING_PROPOSALS: set[str] = set()


def mark_proposal_apply_active(proposal_id: str) -> None:
    """Record *proposal_id* as actively applying in this process."""
    _ACTIVE_APPLYING_PROPOSALS.add(proposal_id)


def unmark_proposal_apply_active(proposal_id: str) -> None:
    """Clear the active in-process apply marker for *proposal_id*."""
    _ACTIVE_APPLYING_PROPOSALS.discard(proposal_id)


def _support_proposal_row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
    """Convert a ``support_chat_proposals`` row to a JSON-ready dict."""
    data = dict(row)
    data["restart_required"] = bool(data.get("restart_required", 0))
    return data


async def _reconcile_support_proposals_in_tx(
    db: aiosqlite.Connection,
    norm_user: str,
    proposal_id: str | None = None,
) -> None:
    """Recover crashed ``applying`` rows past lease timeout and expire stale pending rows.

    Proposals currently registered in :data:`_ACTIVE_APPLYING_PROPOSALS` are
    still executing in this process and are never treated as crashed/abandoned.
    """
    stale_cutoff = (
        datetime.now(UTC) - timedelta(seconds=_STALE_APPLYING_SECONDS)
    ).strftime("%Y-%m-%d %H:%M:%S")
    where = "username = ?"
    params: list[Any] = [norm_user]
    if proposal_id is not None:
        where = "id = ? AND username = ?"
        params = [proposal_id, norm_user]

    active_ids = sorted(_ACTIVE_APPLYING_PROPOSALS)
    active_clause = ""
    stale_params: list[Any] = [*params, stale_cutoff]
    if active_ids:
        placeholders = ", ".join("?" for _ in active_ids)
        active_clause = f" AND id NOT IN ({placeholders})"
        stale_params.extend(active_ids)

    # Recover orphaned 'applying' rows left behind by a mid-apply process crash.
    await db.execute(
        f"UPDATE support_chat_proposals "
        f"SET status = 'pending', applying_at = NULL, resolved_at = NULL "
        f"WHERE {where} AND status = 'applying' "
        f"AND (applying_at IS NULL OR applying_at <= ?){active_clause}",
        stale_params,
    )
    await db.execute(
        f"UPDATE support_chat_proposals "
        f"SET status = 'expired', applying_at = NULL, resolved_at = CURRENT_TIMESTAMP "
        f"WHERE {where} AND status = 'pending' "
        f"AND expires_at <= CURRENT_TIMESTAMP",
        params,
    )


async def create_support_chat_proposal(
    *,
    username: str,
    session_version: str,
    assistant_message_id: int | None,
    setting_key: str,
    action: str,
    current_value: str | None,
    current_source: str,
    current_value_hash: str = "",
    proposed_value: str | None = None,
    restart_required: bool = False,
    value_trap: str = "",
    reason: str = "",
    ttl_seconds: int = 900,
    proposal_id: str | None = None,
) -> dict[str, Any]:
    """Persist a pending Support Chat setting proposal for an admin user (default 15m TTL)."""
    norm_user = _normalize_username(username)
    pid = proposal_id or str(uuid.uuid4())
    expires_at = (datetime.now(UTC) + timedelta(seconds=ttl_seconds)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    async with _connect_db() as db:
        await db.execute(
            """
            INSERT INTO support_chat_proposals (
                id, username, session_version, assistant_message_id,
                setting_key, action, current_value, current_value_hash,
                current_source, proposed_value, restart_required, value_trap,
                reason, status, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                pid,
                norm_user,
                session_version,
                assistant_message_id,
                setting_key,
                action,
                current_value,
                current_value_hash,
                current_source,
                proposed_value,
                1 if restart_required else 0,
                value_trap,
                reason,
                expires_at,
            ),
        )
        await db.commit()
        cursor = await db.execute(
            "SELECT * FROM support_chat_proposals WHERE id = ? AND username = ?",
            (pid, norm_user),
        )
        row = await cursor.fetchone()
    assert row is not None
    logger.info(
        "Support chat: created proposal id=%s user=%s key=%s action=%s",
        pid,
        norm_user,
        setting_key,
        action,
    )
    return _support_proposal_row_to_dict(row)


async def get_support_chat_proposal(
    proposal_id: str, username: str
) -> dict[str, Any] | None:
    """Fetch one Support Chat proposal owned by *username*, reconciling crash/TTL state."""
    norm_user = _normalize_username(username)
    async with _connect_db() as db:
        await _reconcile_support_proposals_in_tx(db, norm_user, proposal_id)
        await db.commit()
        cursor = await db.execute(
            "SELECT * FROM support_chat_proposals WHERE id = ? AND username = ?",
            (proposal_id, norm_user),
        )
        row = await cursor.fetchone()
    return _support_proposal_row_to_dict(row) if row is not None else None


async def list_support_chat_proposals(
    username: str, session_version: str | None = None
) -> list[dict[str, Any]]:
    """List Support Chat proposals for *username*, reconciling crash/TTL state."""
    norm_user = _normalize_username(username)
    async with _connect_db() as db:
        await _reconcile_support_proposals_in_tx(db, norm_user)
        await db.commit()
        if session_version is not None:
            cursor = await db.execute(
                "SELECT * FROM support_chat_proposals "
                "WHERE username = ? AND session_version = ? "
                "ORDER BY created_at ASC, id ASC",
                (norm_user, session_version),
            )
        else:
            cursor = await db.execute(
                "SELECT * FROM support_chat_proposals "
                "WHERE username = ? ORDER BY created_at ASC, id ASC",
                (norm_user,),
            )
        rows = await cursor.fetchall()
    return [_support_proposal_row_to_dict(r) for r in rows]


async def claim_support_chat_proposal_for_apply(
    proposal_id: str, username: str
) -> dict[str, Any] | None:
    """Atomically claim a pending, unexpired proposal for apply ('pending' -> 'applying')."""
    norm_user = _normalize_username(username)
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        await _reconcile_support_proposals_in_tx(db, norm_user, proposal_id)
        cursor = await db.execute(
            "UPDATE support_chat_proposals "
            "SET status = 'applying', applying_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND username = ? AND status = 'pending' "
            "AND expires_at > CURRENT_TIMESTAMP",
            (proposal_id, norm_user),
        )
        if cursor.rowcount != 1:
            await db.commit()
            return None
        row = await (
            await db.execute(
                "SELECT * FROM support_chat_proposals WHERE id = ? AND username = ?",
                (proposal_id, norm_user),
            )
        ).fetchone()
        await db.commit()
    return _support_proposal_row_to_dict(row) if row is not None else None


async def finalize_support_chat_proposal(
    proposal_id: str, username: str, status: str
) -> bool:
    """Finalize a claimed Support Chat proposal (or revert to 'pending').

    Always requires ``status = 'applying'`` so a delayed finalization can never
    overwrite a proposal that was already cancelled or resolved.
    """
    norm_user = _normalize_username(username)
    async with _connect_db() as db:
        if status == "pending":
            cursor = await db.execute(
                "UPDATE support_chat_proposals "
                "SET status = 'pending', applying_at = NULL, resolved_at = NULL "
                "WHERE id = ? AND username = ? AND status = 'applying'",
                (proposal_id, norm_user),
            )
        else:
            cursor = await db.execute(
                "UPDATE support_chat_proposals "
                "SET status = ?, applying_at = NULL, resolved_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND username = ? AND status = 'applying'",
                (status, proposal_id, norm_user),
            )
        await db.commit()
        return cursor.rowcount == 1


async def cancel_support_chat_proposal(
    proposal_id: str, username: str
) -> dict[str, Any] | None:
    """Atomically cancel a pending Support Chat proposal owned by *username*."""
    norm_user = _normalize_username(username)
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        await _reconcile_support_proposals_in_tx(db, norm_user, proposal_id)
        cursor = await db.execute(
            "UPDATE support_chat_proposals "
            "SET status = 'cancelled', applying_at = NULL, resolved_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND username = ? AND status = 'pending'",
            (proposal_id, norm_user),
        )
        if cursor.rowcount != 1:
            await db.commit()
            return None
        row = await (
            await db.execute(
                "SELECT * FROM support_chat_proposals WHERE id = ? AND username = ?",
                (proposal_id, norm_user),
            )
        ).fetchone()
        await db.commit()
    return _support_proposal_row_to_dict(row) if row is not None else None


async def update_support_chat_proposal_session_version(
    username: str, assistant_message_id: int, session_version: str
) -> int:
    """Re-bind proposals created during *assistant_message_id* to *session_version*."""
    norm_user = _normalize_username(username)
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE support_chat_proposals SET session_version = ? "
            "WHERE username = ? AND assistant_message_id = ? AND status = 'pending'",
            (session_version, norm_user, assistant_message_id),
        )
        await db.commit()
        return cursor.rowcount


async def delete_support_chat_proposals_for_user(username: str) -> int:
    """Delete all Support Chat proposals belonging to *username*."""
    norm_user = _normalize_username(username)
    async with _connect_db() as db:
        cursor = await db.execute(
            "DELETE FROM support_chat_proposals WHERE username = ?",
            (norm_user,),
        )
        await db.commit()
        return cursor.rowcount


async def delete_chat_welcome_messages(job_id: str, username: str) -> int:
    """Delete a user's stored chat welcomes for a job. Returns count deleted.

    A welcome is per-session chrome, not conversation: init writes it as an
    assistant row with no AI fields, because no AI call produced it. Whenever a
    session dies (credential revoked, grant withdrawn, key rotated) the next
    Start writes a fresh welcome, and the dead session's copy would otherwise
    sit in history forever. Only rows that no AI call ever filled are touched.
    """

    async def _delete() -> int:
        async with _connect_db() as db:
            cursor = await db.execute(
                "DELETE FROM chat_messages WHERE job_id = ? AND username = ? "
                "AND role = 'assistant' AND COALESCE(ai_provider, '') = ''",
                (job_id, username),
            )
            await db.commit()
            return cursor.rowcount

    # A prune that loses the lock takes the whole preparation down with it (the
    # caller only deletes the stale welcome before writing a fresh one), so this
    # write is retried like the welcome row that replaces it.
    return await _retry_contended(_delete)


async def get_pending_chat_messages(
    job_id: str, username: str = ""
) -> list[dict[str, Any]]:
    """Get pending (queued) chat messages for a job."""
    async with _connect_db() as db:
        if username:
            cursor = await db.execute(
                f"SELECT {_CHAT_MESSAGE_COLUMNS} "
                "FROM chat_messages WHERE job_id = ? AND username = ? AND status = 'pending' ORDER BY id ASC",
                (job_id, username),
            )
        else:
            cursor = await db.execute(
                f"SELECT {_CHAT_MESSAGE_COLUMNS} "
                "FROM chat_messages WHERE job_id = ? AND status = 'pending' ORDER BY id ASC",
                (job_id,),
            )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def get_chat_message_status(msg_id: int) -> str | None:
    """Get the status of a chat message by ID. Returns None if not found."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT status FROM chat_messages WHERE id = ?",
            (msg_id,),
        )
        row = await cursor.fetchone()
        return row["status"] if row else None


async def update_chat_message_status(msg_id: int, status: str) -> None:
    """Update the status of a chat message."""
    async with _connect_db() as db:
        await db.execute(
            "UPDATE chat_messages SET status = ? WHERE id = ?",
            (status, msg_id),
        )
        await db.commit()


async def update_chat_message_content(msg_id: int, content: str) -> None:
    """Update the content of a chat message."""
    async with _connect_db() as db:
        await db.execute(
            "UPDATE chat_messages SET content = ? WHERE id = ?",
            (content, msg_id),
        )
        await db.commit()


async def update_chat_message_ai_fields(
    msg_id: int,
    *,
    ai_provider: str = "",
    ai_model: str = "",
    session_id: str = "",
    credential_generation: int | None = None,
) -> bool:
    """Persist a session only if the user's credentials have not changed."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE chat_messages SET ai_provider = ?, ai_model = ?, session_id = ? "
            "WHERE id = ? AND ("
            "(? IS NULL AND NOT EXISTS (SELECT 1 FROM users WHERE username = chat_messages.username)) "
            "OR EXISTS (SELECT 1 FROM users WHERE username = chat_messages.username "
            "AND COALESCE(json_extract(ai_credential_generations, '$.' || json_quote(?)), 0) = ?))",
            (
                ai_provider,
                ai_model,
                session_id,
                msg_id,
                credential_generation,
                ai_provider,
                credential_generation,
            ),
        )
        await db.commit()
        if not cursor.rowcount:
            logger.info(
                "Chat session discarded after credential change for message %d", msg_id
            )
        return bool(cursor.rowcount)


async def fail_pending_chat_message(msg_id: int, content: str) -> bool:
    """Atomically fail a pending reply without replacing an existing failure."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE chat_messages SET content = ?, status = 'failed' "
            "WHERE id = ? AND status = 'pending'",
            (content, msg_id),
        )
        await db.commit()
        logger.info(
            "Pending chat message %d failed: updated=%s", msg_id, bool(cursor.rowcount)
        )
        return bool(cursor.rowcount)


async def complete_chat_message_if_generation(
    msg_id: int,
    *,
    content: str,
    ai_provider: str,
    ai_model: str,
    session_id: str,
    credential_generation: int | None,
    server_source: bool = False,
    thinking_level: str | None = None,
) -> bool:
    """Complete a pending reply only while its credentials, grant and admin role are current."""
    from rootcoz.config import get_settings

    free_models = get_settings().enable_free_models
    # The free-pair half of require_server_provider_grant (#582): a pair retired,
    # or the ENABLE_FREE_MODELS gate turned off, mid-call must not publish the
    # answer it authorized a moment ago.
    async with _connect_db() as db:
        cursor = await db.execute(
            "UPDATE chat_messages SET content = ?, status = 'completed', "
            "ai_provider = ?, ai_model = ?, session_id = ?, "
            "thinking_level = COALESCE(?, thinking_level) "
            "WHERE id = ? AND status = 'pending' "
            "AND NOT EXISTS (SELECT 1 FROM users "
            "WHERE username = chat_messages.username "
            "AND COALESCE(disabled, 0) != 0) "
            "AND (? = 1 OR ? IS NULL OR EXISTS (SELECT 1 FROM users "
            "WHERE username = chat_messages.username AND COALESCE(disabled, 0) = 0 "
            "AND COALESCE(json_extract(ai_credential_generations, '$.' || json_quote(?)), 0) = ?)) "
            "AND (? = 0 OR chat_messages.username = 'admin' OR EXISTS "
            "(SELECT 1 FROM users WHERE username = chat_messages.username "
            "AND COALESCE(disabled, 0) = 0 "
            "AND (role = 'admin' OR can_use_server_providers = 1)) OR "
            "(? = 1 AND EXISTS (SELECT 1 FROM users "
            "WHERE username = chat_messages.username AND COALESCE(disabled, 0) = 0) "
            "AND EXISTS (SELECT 1 FROM free_ai_models "
            "WHERE lower(provider) = lower(?) AND model = ?))) "
            "AND (chat_messages.job_id != '__admin_chat__' "
            "OR chat_messages.username = 'admin' OR EXISTS "
            "(SELECT 1 FROM users WHERE username = chat_messages.username "
            "AND COALESCE(disabled, 0) = 0 AND role = 'admin'))",
            (
                content,
                ai_provider,
                ai_model,
                session_id,
                thinking_level,
                msg_id,
                int(server_source),
                credential_generation,
                ai_provider,
                credential_generation,
                int(server_source),
                int(free_models),
                ai_provider,
                ai_model,
            ),
        )
        await db.commit()
        if not cursor.rowcount:
            logger.info(
                "Chat completion skipped for message %d (stale or missing)", msg_id
            )
        return bool(cursor.rowcount)


# ─── Reports queries ────────────────────────────────────────────────────────


# Regex for detecting GitHub Issue / Jira Bug links in comments.
_ISSUE_LINK_PATTERN = re.compile(
    r"(GitHub Issue|Jira Bug)(?:\s*\[[^\]]*\])?:\s*\[([^\]]+)\]\(([^)]+)\)"
)


def _resolve_report_filters(
    filters: JobFilters | None,
    *,
    team: str | list[str] | None = None,
    tier: str | list[str] | None = None,
    version: str | list[str] | None = None,
    date_from: str = "",
    date_to: str = "",
    status: str | list[str] | None = None,
    tags: str | list[str] | None = None,
    exclude_tags: str | list[str] | None = None,
    review_status: str = "",
    submitters: set[str] | frozenset[str] | None = None,
    analysis_state: str = "",
    test_result: str = "",
    test_name: str = "",
    test_name_mode: str = "contains",
    search: str = "",
) -> JobFilters:
    """Return *filters* directly or build a canonical ``JobFilters`` from kwargs."""
    if filters is not None:
        return filters
    return JobFilters.from_values(
        team=team,
        tier=tier,
        version=version,
        labels=tags,
        exclude_labels=exclude_tags,
        search=search,
        status=status,
        date_from=date_from,
        date_to=date_to,
        review_status=review_status,
        analysis_state=analysis_state,
        test_result=test_result,
        submitters=submitters,
        test_name=test_name,
        test_name_mode=test_name_mode,
        split_csv=False,
    )


def _extract_positive_count(data: Mapping[str, Any], key: str) -> int:
    """Extract a positive integer count from a parsed result dict, matching SQL semantics."""
    val = data.get(key)
    if isinstance(val, int) and not isinstance(val, bool):
        return max(0, val)
    if isinstance(val, str):
        stripped = val.strip()
        if (
            stripped
            and len(stripped) <= 18
            and stripped.isascii()
            and stripped.isdigit()
        ):
            try:
                parsed = int(stripped)
            except ValueError:
                return 0
            return max(0, parsed)
    return 0


def _parse_report_page_counts(
    payloads_by_id: Mapping[str, Any],
    rj_types_by_id: Mapping[str, str],
) -> dict[str, tuple[int | None, int | None]]:
    """Decompress and extract (passed_count, skipped_count) off the event loop.

    Returns ``(parsed_passed, parsed_skipped)`` per ``job_id``:
    - ``parsed_passed`` is an int for valid inline-TEXT dicts, else ``None``.
    - ``parsed_skipped`` is an int when explicitly resolved (including ``0`` for
      corrupt payloads or explicit ``"skipped_count": 0``), or ``None`` only for
      valid BLOB dicts that omit ``"skipped_count"`` (allowing ``test_entries``
      fallback).
    """
    result: dict[str, tuple[int | None, int | None]] = {}
    for job_id, raw_payload in payloads_by_id.items():
        rj_type = rj_types_by_id.get(job_id, "")
        parsed = parse_result_json_lenient(raw_payload, job_id=job_id)
        if parsed is None:
            result[job_id] = (None, 0)
            continue
        if rj_type == "text":
            result[job_id] = (
                _extract_positive_count(parsed, "passed_count"),
                _extract_positive_count(parsed, "skipped_count"),
            )
            continue
        if "skipped_count" in parsed and parsed["skipped_count"] is not None:
            result[job_id] = (None, _extract_positive_count(parsed, "skipped_count"))
        else:
            result[job_id] = (None, None)
    return result


async def get_report_totals(
    *,
    filters: JobFilters | None = None,
    team: str | list[str] | None = None,
    tier: str | list[str] | None = None,
    version: str | list[str] | None = None,
    date_from: str = "",
    date_to: str = "",
    status: str | list[str] | None = None,
    tags: str | list[str] | None = None,
    exclude_tags: str | list[str] | None = None,
    review_status: str = "",
    submitters: set[str] | None = None,
    analysis_state: str = "",
    test_result: str = "",
    test_name: str = "",
    test_name_mode: str = "contains",
    search: str = "",
    limit: int = 0,
    offset: int = 0,
) -> dict[str, Any]:
    """Aggregate totals for the reports page.

    Returns total jobs, total failures, total reviewed,
    plus a paginated per-job detail list.
    """
    effective = _resolve_report_filters(
        filters,
        team=team,
        tier=tier,
        version=version,
        date_from=date_from,
        date_to=date_to,
        status=status,
        tags=tags,
        exclude_tags=exclude_tags,
        review_status=review_status,
        submitters=submitters,
        analysis_state=analysis_state,
        test_result=test_result,
        test_name=test_name,
        test_name_mode=test_name_mode,
        search=search,
    )
    compiled = compile_job_filter_sql(
        effective,
        job_name_col="r.job_name",
        job_id_col="r.job_id",
        date_col="r.created_at",
        results_alias="r",
        results_join_mode="none",
        default_statuses=("completed",),
        ungrouped_label_mode="or",
        tag_facets=get_settings().parsed_tag_facets,
    )
    where = " WHERE " + " AND ".join(compiled.conditions) if compiled.conditions else ""
    failure_count_expr = effective_failure_count_sql("r", include_test_entries=False)
    reviewed_count_expr = reviewed_failure_count_sql(
        "r.job_id", "r", include_test_entries=False
    )

    async with _connect_db() as db:
        sql = f"""
            SELECT
                r.job_id,
                r.job_name,
                r.build_number,
                r.build_id,
                r.created_at,
                r.denorm_version,
                r.passed_count,
                typeof(r.result_json) AS result_json_type,
                {failure_count_expr} AS failure_count,
                {reviewed_count_expr} AS reviewed_count,
                (CASE
                    WHEN typeof(r.result_json) = 'blob'
                     AND NOT (
                         r.denorm_version >= {TEST_COUNTS_DENORM_VERSION}
                         AND r.failure_count = 0
                     )
                     AND EXISTS (
                         SELECT 1 FROM failure_reviews fr_te
                         WHERE fr_te.job_id = r.job_id
                           AND fr_te.reviewed = 1
                           AND fr_te.username != ''
                     )
                    THEN 1 ELSE 0 END) AS needs_te_rev_check
            FROM results r
            {compiled.meta_join}
            {where}
            ORDER BY r.created_at DESC, r.job_id DESC
        """

        await db.execute("BEGIN DEFERRED")
        try:
            cursor = await db.execute(sql, compiled.params)
            rows = list(await cursor.fetchall())

            total_jobs = len(rows)
            total_failures = sum(int(row["failure_count"] or 0) for row in rows)
            total_reviewed = sum(int(row["reviewed_count"] or 0) for row in rows)

            # Slice the page before querying test_entries or reading result_json
            page_rows = rows[offset : offset + limit] if limit > 0 else rows

            # Batched covering-index query over test_entries for BLOB rows on the page
            blob_ids: list[str] = []
            pending_passed_ids: set[str] = set()
            pending_failed_ids: set[str] = set()
            for row in page_rows:
                if row["result_json_type"] == "blob":
                    job_id = row["job_id"]
                    blob_ids.append(job_id)
                    if (row["denorm_version"] or 0) < TEST_COUNTS_DENORM_VERSION:
                        if not (row["passed_count"] or 0):
                            pending_passed_ids.add(job_id)
                        if not (row["failure_count"] or 0):
                            pending_failed_ids.add(job_id)

            te_counts: dict[tuple[str, str], int] = {}
            if blob_ids:
                statuses_needed = ["skipped"]
                if pending_passed_ids:
                    statuses_needed.append("passed")
                if pending_failed_ids:
                    statuses_needed.append("failed")
                status_filter = (
                    "status = 'skipped'"
                    if len(statuses_needed) == 1
                    else "status IN ("
                    + ", ".join(f"'{s}'" for s in statuses_needed)
                    + ")"
                )
                for start in range(0, len(blob_ids), _JOB_ID_QUERY_CHUNK):
                    chunk = blob_ids[start : start + _JOB_ID_QUERY_CHUNK]
                    placeholders = ",".join("?" for _ in chunk)
                    te_cursor = await db.execute(
                        f"SELECT job_id, status, COUNT(*) AS cnt FROM test_entries"
                        f" WHERE job_id IN ({placeholders})"
                        f" AND {status_filter}"
                        f" GROUP BY job_id, status",
                        chunk,
                    )
                    for te_row in await te_cursor.fetchall():
                        te_counts[(te_row["job_id"], te_row["status"])] = int(
                            te_row["cnt"]
                        )

            # Reconcile pending legacy BLOB failure counts on the page
            failure_by_id: dict[str, int] = {}
            for row in page_rows:
                job_id = row["job_id"]
                fc = int(row["failure_count"] or 0)
                if job_id in pending_failed_ids:
                    te_failed = te_counts.get((job_id, "failed"), 0)
                    if te_failed > 0:
                        total_failures += te_failed - fc
                        fc = te_failed
                failure_by_id[job_id] = fc

            # Also reconcile off-page pending legacy BLOBs (denorm_version < 3 with
            # failure_count == 0) so total_failures is 100% page-independent across
            # all filters, including unfiltered and reviewed requests.
            if limit > 0:
                page_id_set = {row["job_id"] for row in page_rows}
                offpage_pending_fail_ids = [
                    row["job_id"]
                    for row in rows
                    if row["job_id"] not in page_id_set
                    and row["result_json_type"] == "blob"
                    and (row["denorm_version"] or 0) < TEST_COUNTS_DENORM_VERSION
                    and not (row["failure_count"] or 0)
                ]
                for start in range(
                    0, len(offpage_pending_fail_ids), _JOB_ID_QUERY_CHUNK
                ):
                    chunk = offpage_pending_fail_ids[
                        start : start + _JOB_ID_QUERY_CHUNK
                    ]
                    placeholders = ",".join("?" for _ in chunk)
                    of_cursor = await db.execute(
                        f"SELECT job_id, COUNT(*) AS cnt FROM test_entries"
                        f" WHERE job_id IN ({placeholders}) AND status = 'failed'"
                        f" GROUP BY job_id",
                        chunk,
                    )
                    for of_row in await of_cursor.fetchall():
                        total_failures += int(of_row["cnt"])

            # Reconcile reviewed_count against failed test_entries for BLOB rows
            # with valid reviews (covers submitted runs without failure_history
            # and guards against stale failure_history after failed rewrites).
            reviewed_by_id: dict[str, int] = {
                row["job_id"]: int(row["reviewed_count"] or 0) for row in page_rows
            }
            te_rev_check_rows = [row for row in rows if row["needs_te_rev_check"]]
            if te_rev_check_rows:
                te_rev_ids = [row["job_id"] for row in te_rev_check_rows]
                # Step 1: check failure_history consistency via PK lookup on
                # results so healthy pipelines never scan intermediate
                # test_entries or probe failure_reviews unnecessarily.
                fh_mismatch_sql = failure_history_mismatch_sql("sub.job_id", "sub")
                fh_status_by_id: dict[str, tuple[int, int]] = {}
                for start in range(0, len(te_rev_ids), _JOB_ID_QUERY_CHUNK):
                    chunk = te_rev_ids[start : start + _JOB_ID_QUERY_CHUNK]
                    placeholders = ",".join("?" for _ in chunk)
                    fh_cursor = await db.execute(
                        f"SELECT sub.job_id,"
                        f" sub.fh_cnt,"
                        f" (CASE WHEN sub.fh_cnt > 0"
                        f"   AND (sub.denorm_version < {TEST_COUNTS_DENORM_VERSION}"
                        f"        OR sub.fh_cnt = sub.failure_count)"
                        f"   THEN {fh_mismatch_sql} ELSE 0 END) AS fh_mismatch"
                        f" FROM ("
                        f"   SELECT r.job_id, r.denorm_version, r.failure_count,"
                        f"     r.child_jobs_synced,"
                        f"     (SELECT COUNT(*) FROM failure_history fh"
                        f"      WHERE fh.job_id = r.job_id) AS fh_cnt"
                        f"   FROM results r"
                        f"   WHERE r.job_id IN ({placeholders})"
                        f" ) sub",
                        chunk,
                    )
                    for fh_row in await fh_cursor.fetchall():
                        fh_status_by_id[fh_row["job_id"]] = (
                            int(fh_row["fh_cnt"] or 0),
                            int(fh_row["fh_mismatch"] or 0),
                        )

                stale_te_rows = []
                for row in te_rev_check_rows:
                    job_id = row["job_id"]
                    fh_cnt, fh_mismatch = fh_status_by_id.get(job_id, (0, 0))
                    is_v3 = (row["denorm_version"] or 0) >= TEST_COUNTS_DENORM_VERSION
                    row_fc = int(row["failure_count"] or 0)
                    fh_consistent = (
                        fh_cnt > 0
                        and (not is_v3 or fh_cnt == row_fc)
                        and not fh_mismatch
                    )
                    if not fh_consistent:
                        stale_te_rows.append(row)

                # Step 2: compute reviewed_count from failed test_entries only
                # for jobs whose failure_history is missing or stale.
                if stale_te_rows:
                    stale_ids = [row["job_id"] for row in stale_te_rows]
                    te_rev_by_id: dict[str, int] = {}
                    for start in range(0, len(stale_ids), _JOB_ID_QUERY_CHUNK):
                        chunk = stale_ids[start : start + _JOB_ID_QUERY_CHUNK]
                        placeholders = ",".join("?" for _ in chunk)
                        tr_cursor = await db.execute(
                            f"SELECT te.job_id,"
                            f" SUM(CASE WHEN EXISTS ("
                            f"   SELECT 1 FROM failure_reviews fr"
                            f"   WHERE fr.job_id = te.job_id"
                            f"     AND fr.test_name = te.test_name"
                            f"     AND fr.child_job_name = te.child_job_name"
                            f"     AND fr.child_build_number IN (te.child_build_number, 0)"
                            f"     AND fr.reviewed = 1"
                            f"     AND fr.username != ''"
                            f" ) THEN 1 ELSE 0 END) AS rev_cnt"
                            f" FROM test_entries te"
                            f" WHERE te.job_id IN ({placeholders}) AND te.status = 'failed'"
                            f" GROUP BY te.job_id",
                            chunk,
                        )
                        for tr_row in await tr_cursor.fetchall():
                            te_rev_by_id[tr_row["job_id"]] = int(tr_row["rev_cnt"] or 0)

                    for row in stale_te_rows:
                        job_id = row["job_id"]
                        new_rev = te_rev_by_id.get(job_id)
                        if new_rev is None:
                            continue
                        old_rev = int(row["reviewed_count"] or 0)
                        total_reviewed += new_rev - old_rev
                        if job_id in reviewed_by_id:
                            reviewed_by_id[job_id] = new_rev

            # Determine the minimal set of page rows needing result_json fetched
            passed_by_id: dict[str, int] = {}
            payload_job_ids: list[str] = []
            rj_types_by_id: dict[str, str] = {}
            for row in page_rows:
                job_id = row["job_id"]
                rj_type = row["result_json_type"]
                col_passed = int(row["passed_count"] or 0)
                if rj_type == "text":
                    passed_by_id[job_id] = col_passed
                    payload_job_ids.append(job_id)
                    rj_types_by_id[job_id] = rj_type
                elif rj_type == "blob":
                    resolved_passed = (
                        te_counts.get((job_id, "passed"), 0)
                        if job_id in pending_passed_ids
                        else col_passed
                    )
                    passed_by_id[job_id] = resolved_passed
                    if (job_id, "skipped") in te_counts or (
                        failure_by_id[job_id] == 0 and resolved_passed == 0
                    ):
                        payload_job_ids.append(job_id)
                        rj_types_by_id[job_id] = rj_type
                else:
                    passed_by_id[job_id] = col_passed

            # Fetch result_json only for the minimal payload_job_ids inside the same snapshot
            payloads_by_id: dict[str, Any] = {}
            for start in range(0, len(payload_job_ids), _JOB_ID_QUERY_CHUNK):
                chunk = payload_job_ids[start : start + _JOB_ID_QUERY_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                p_cursor = await db.execute(
                    f"SELECT job_id, result_json FROM results WHERE job_id IN ({placeholders})",
                    chunk,
                )
                for p_row in await p_cursor.fetchall():
                    payloads_by_id[p_row["job_id"]] = p_row["result_json"]
        finally:
            if db.in_transaction:
                await db.rollback()

    parsed_counts = (
        await asyncio.to_thread(
            _parse_report_page_counts, payloads_by_id, rj_types_by_id
        )
        if payloads_by_id
        else {}
    )

    skipped_by_id: dict[str, int] = {}
    for row in page_rows:
        job_id = row["job_id"]
        rj_type = row["result_json_type"]
        if job_id in parsed_counts:
            parsed_passed, parsed_skipped = parsed_counts[job_id]
            if parsed_passed is not None:
                passed_by_id[job_id] = parsed_passed
            if parsed_skipped is not None:
                skipped_by_id[job_id] = parsed_skipped
            elif rj_type == "blob":
                skipped_by_id[job_id] = te_counts.get((job_id, "skipped"), 0)
            else:
                skipped_by_id[job_id] = 0
        else:
            skipped_by_id[job_id] = 0

    paginated = [
        {
            "job_id": row["job_id"],
            "job_name": row["job_name"] or row["job_id"],
            "build_number": row["build_number"],
            "build_id": row["build_id"] or "",
            "failure_count": failure_by_id[row["job_id"]],
            "passed_count": passed_by_id[row["job_id"]],
            "skipped_count": skipped_by_id[row["job_id"]],
            "reviewed_count": reviewed_by_id[row["job_id"]],
            "created_at": row["created_at"],
        }
        for row in page_rows
    ]

    logger.debug(
        f"get_report_totals: total_jobs={total_jobs} page={len(page_rows)} "
        f"blob_te_checks={len(blob_ids)} payloads={len(payload_job_ids)}"
    )

    return {
        "total_jobs": total_jobs,
        "total_failures": total_failures,
        "total_reviewed": total_reviewed,
        "total_details": total_jobs,
        "jobs": paginated,
    }


async def _count_reviewed_tests(
    db: aiosqlite.Connection,
    *,
    filters: JobFilters,
) -> int:
    """Count reviewed tests with the given canonical filters.

    Groups ``failure_reviews`` by ``job_id`` first so job-level predicates
    (including ``review_status`` progress subqueries) are evaluated once per
    distinct job rather than once per individual review row.
    """
    date_conditions: list[str] = []
    date_params: list[Any] = []
    _build_date_filter(
        "fr.updated_at",
        filters.date_from,
        filters.date_to,
        date_conditions,
        date_params,
    )
    date_where = (" AND " + " AND ".join(date_conditions)) if date_conditions else ""

    job_filters = replace(filters, date_from="", date_to="")
    compiled = compile_job_filter_sql(
        job_filters,
        job_name_col="r_res.job_name",
        job_id_col="per_job.job_id",
        date_col="r_res.created_at",
        results_alias="r_res",
        results_join_col="per_job.job_id",
        results_join_mode="optional_inner",
        ungrouped_label_mode="or",
        tag_facets=get_settings().parsed_tag_facets,
        include_test_name=False,
    )
    job_where = (
        (" WHERE " + " AND ".join(compiled.conditions)) if compiled.conditions else ""
    )
    cursor = await db.execute(
        f"""
        SELECT COALESCE(SUM(per_job.cnt), 0) AS cnt
        FROM (
            SELECT fr.job_id, COUNT(*) AS cnt
            FROM failure_reviews fr
            WHERE fr.reviewed = 1{date_where}
            GROUP BY fr.job_id
        ) per_job
        {compiled.results_join}
        {compiled.meta_join}
        {job_where}
        """,
        [*date_params, *compiled.params],
    )
    return (await cursor.fetchone())["cnt"]


_REPORT_BREAKDOWN_JOB_BATCH_SIZE = 500


async def _accumulate_breakdown_batch(
    db: aiosqlite.Connection,
    batch_job_ids: list[str],
    batch_human_rows: list[tuple[str, str, str, int]],
) -> tuple[int, int, int]:
    """Compute ``(human_overridden, reviewed_groups, overridden_groups)`` for one batch.

    Every review key and error-group key is scoped by ``job_id``, so disjoint
    ``job_id`` batches produce disjoint key spaces whose counts sum exactly
    while keeping peak memory bounded to a single batch.
    """
    placeholders = ",".join("?" for _ in batch_job_ids)

    # Stream all distinct error-group keys per exact (job, test, child, build)
    # and wildcard (job, test, child). Unsigned failures carry their own
    # failure_history child_build_number so wildcard build-0 reviews keep
    # distinct unsigned child builds as separate groups instead of collapsing
    # them onto the review's build number.
    groups_exact: dict[tuple[str, str, str, int], set[tuple[Any, ...]]] = {}
    groups_wildcard: dict[tuple[str, str, str], set[tuple[Any, ...]]] = {}
    sig_hash_to_groups: dict[tuple[str, str], set[tuple[Any, ...]]] = {}
    fh_cursor = await db.execute(
        f"""
        SELECT
            job_id,
            test_name,
            child_job_name,
            child_build_number,
            error_signature,
            error_signature_v2
        FROM failure_history
        WHERE job_id IN ({placeholders})
        """,
        batch_job_ids,
    )
    try:
        async for fh_row in fh_cursor:
            sig = resolve_signature(fh_row)
            fh_job_id = fh_row["job_id"]
            fh_test_name = fh_row["test_name"]
            fh_child_job = fh_row["child_job_name"]
            fh_child_build = fh_row["child_build_number"]
            if sig:
                fh_gk: tuple[Any, ...] = ("sig", fh_job_id, sig)
                for h in signature_hashes(fh_row):
                    sig_hash_to_groups.setdefault((fh_job_id, h), set()).add(fh_gk)
            else:
                fh_gk = (
                    "test",
                    fh_job_id,
                    fh_child_job,
                    fh_child_build,
                    fh_test_name,
                )
            exact_k = (
                fh_job_id,
                fh_test_name,
                fh_child_job,
                fh_child_build,
            )
            wild_k = (
                fh_job_id,
                fh_test_name,
                fh_child_job,
            )
            groups_exact.setdefault(exact_k, set()).add(fh_gk)
            groups_wildcard.setdefault(wild_k, set()).add(fh_gk)
    finally:
        await fh_cursor.close()

    human_groups_by_key: dict[tuple[str, str, str, int], set[tuple[Any, ...]]] = {}
    batch_reviewed_groups: set[tuple[Any, ...]] = set()
    for hr_key in batch_human_rows:
        job_id, test_name, child_job_name, child_build_number = hr_key
        if (
            child_build_number == 0
            and (job_id, test_name, child_job_name) in groups_wildcard
        ):
            group_keys: set[tuple[Any, ...]] = set(
                groups_wildcard[(job_id, test_name, child_job_name)]
            )
        elif hr_key in groups_exact:
            group_keys = set(groups_exact[hr_key])
        else:
            group_keys = {
                ("test", job_id, child_job_name, child_build_number, test_name)
            }
        human_groups_by_key[hr_key] = group_keys
        batch_reviewed_groups.update(group_keys)

    # Stream classification history chronologically (including rows where
    # original_classification == classification) so a revert back to the
    # initial AI classification restores accuracy instead of remaining an AI miss.
    override_history: dict[
        tuple[tuple[str, str, str, int], tuple[Any, ...]], list[str]
    ] = {}
    tc_cursor = await db.execute(
        f"""
        SELECT
            id,
            job_id,
            test_name,
            job_name,
            child_build_number,
            classification,
            original_classification,
            error_signature,
            error_signature_v2
        FROM test_classifications
        WHERE job_id IN ({placeholders})
          AND visible = 1
          AND is_carried_forward = 0
          AND created_by != ''
          AND created_by != ?
          AND classification != ''
          AND original_classification != ''
        ORDER BY created_at ASC, id ASC
        """,
        [*batch_job_ids, AI_SYSTEM_USERNAME],
    )
    try:
        async for tc_row in tc_cursor:
            job_id = tc_row["job_id"]
            exact_key = (
                job_id,
                tc_row["test_name"],
                tc_row["job_name"],
                tc_row["child_build_number"],
            )
            matched_hr_key: tuple[str, str, str, int] | None = None
            if exact_key in human_groups_by_key:
                matched_hr_key = exact_key
            elif tc_row["child_build_number"] != 0:
                wildcard_key = (
                    job_id,
                    tc_row["test_name"],
                    tc_row["job_name"],
                    0,
                )
                if wildcard_key in human_groups_by_key:
                    matched_hr_key = wildcard_key

            if matched_hr_key is None:
                continue

            hr_groups = human_groups_by_key[matched_hr_key]
            tc_hashes = signature_hashes(tc_row)
            if tc_hashes:
                matched_groups = {
                    gk
                    for h in tc_hashes
                    for gk in sig_hash_to_groups.get((job_id, h), ())
                    if gk in hr_groups
                }
                if matched_groups:
                    target_groups: tuple[tuple[Any, ...], ...] = tuple(
                        sorted(matched_groups)
                    )
                elif any(gk[0] == "sig" for gk in hr_groups):
                    # Reviewed failure has distinct signature(s); do not attribute
                    # an override for one signature to a different signature.
                    continue
                else:
                    target_groups = tuple(sorted(hr_groups))
            else:
                tc_fallback_gk: tuple[Any, ...] = (
                    "test",
                    job_id,
                    tc_row["job_name"],
                    tc_row["child_build_number"],
                    tc_row["test_name"],
                )
                if tc_fallback_gk in hr_groups:
                    target_groups = (tc_fallback_gk,)
                else:
                    target_groups = tuple(sorted(hr_groups))

            orig_cls = tc_row["original_classification"]
            new_cls = tc_row["classification"]
            for gk in target_groups:
                hist_key = (matched_hr_key, gk)
                entry = override_history.get(hist_key)
                if entry is None:
                    override_history[hist_key] = [orig_cls, new_cls]
                else:
                    entry[1] = new_cls
    finally:
        await tc_cursor.close()

    batch_human_overridden: set[tuple[str, str, str, int]] = set()
    batch_overridden_groups: set[tuple[Any, ...]] = set()
    for (matched_hr_key, gk), (first_orig, latest_cls) in override_history.items():
        if latest_cls != first_orig:
            batch_human_overridden.add(matched_hr_key)
            batch_overridden_groups.add(gk)

    return (
        len(batch_human_overridden),
        len(batch_reviewed_groups),
        len(batch_overridden_groups),
    )


async def _get_analyzed_reviewed_breakdown(
    db: aiosqlite.Connection,
    *,
    filters: JobFilters,
) -> dict[str, Any]:
    """Compute human-vs-auto review and error-group classification accuracy.

    Scoping rules:
    - Only analyzed runs (``COALESCE(r_res.analysis_state, 'analyzed') = 'analyzed'``)
      participate; unanalyzed ``submitted`` ingests never inflate AI accuracy.
    - System auto-reviews (``username == AI_SYSTEM_USERNAME``) are counted
      separately in ``auto_reviewed`` and excluded from human/group accuracy.
    - Error groups deduplicate human-reviewed failures by
      ``(job_id, resolve_signature(fh_row))`` with a per-failure fallback when
      a failure has no error signature.
    - Classification overrides are streamed chronologically from
      ``test_classifications`` per bounded ``job_id`` batch (excluding
      pattern-only overrides, carried-forward rows, and system users), so
      reverted overrides restore accuracy and peak memory stays bounded.
    """
    date_conditions: list[str] = []
    date_params: list[Any] = []
    _build_date_filter(
        "fr.updated_at",
        filters.date_from,
        filters.date_to,
        date_conditions,
        date_params,
    )
    date_where = (" AND " + " AND ".join(date_conditions)) if date_conditions else ""

    job_filters = replace(filters, date_from="", date_to="")
    compiled = compile_job_filter_sql(
        job_filters,
        job_name_col="r_res.job_name",
        job_id_col="per_job.job_id",
        date_col="r_res.created_at",
        results_alias="r_res",
        results_join_col="per_job.job_id",
        results_join_mode="inner",
        ungrouped_label_mode="or",
        tag_facets=get_settings().parsed_tag_facets,
        include_test_name=True,
    )
    extra_where = (
        (" AND " + " AND ".join(compiled.conditions)) if compiled.conditions else ""
    )
    counts_cursor = await db.execute(
        f"""
        SELECT
            COALESCE(SUM(per_job.auto_reviewed), 0) AS auto_reviewed,
            COALESCE(SUM(per_job.human_reviewed), 0) AS human_reviewed
        FROM (
            SELECT
                fr.job_id,
                SUM(CASE WHEN fr.username = ? THEN 1 ELSE 0 END) AS auto_reviewed,
                SUM(CASE WHEN fr.username != ? THEN 1 ELSE 0 END) AS human_reviewed
            FROM failure_reviews fr
            WHERE fr.reviewed = 1{date_where}
            GROUP BY fr.job_id
        ) per_job
        {compiled.results_join}
        {compiled.meta_join}
        WHERE COALESCE(r_res.analysis_state, 'analyzed') = ?{extra_where}
        """,
        [
            AI_SYSTEM_USERNAME,
            AI_SYSTEM_USERNAME,
            *date_params,
            ANALYSIS_STATE_ANALYZED,
            *compiled.params,
        ],
    )
    try:
        counts_row = await counts_cursor.fetchone()
    finally:
        await counts_cursor.close()

    auto_reviewed = int(counts_row["auto_reviewed"]) if counts_row else 0
    human_reviewed = int(counts_row["human_reviewed"]) if counts_row else 0
    if human_reviewed == 0:
        logger.debug(
            "Analyzed reviewed breakdown: human=0 auto=%d (skipping batch queries)",
            auto_reviewed,
        )
        return {
            "human_reviewed": 0,
            "auto_reviewed": auto_reviewed,
            "human_ai_accuracy_pct": 0,
            "reviewed_groups": 0,
            "overridden_groups": 0,
            "group_accuracy_pct": 0,
        }

    batch_size = max(1, _REPORT_BREAKDOWN_JOB_BATCH_SIZE)
    human_overridden_total = 0
    reviewed_groups = 0
    overridden_groups = 0

    batch_job_ids: list[str] = []
    batch_job_set: set[str] = set()
    batch_human_rows: list[tuple[str, str, str, int]] = []

    human_cursor = await db.execute(
        f"""
        WITH per_job AS MATERIALIZED (
            SELECT fr.job_id
            FROM failure_reviews fr
            WHERE fr.reviewed = 1
              AND fr.username != ?{date_where}
            GROUP BY fr.job_id
        ),
        matching_jobs AS MATERIALIZED (
            SELECT per_job.job_id
            FROM per_job
            {compiled.results_join}
            {compiled.meta_join}
            WHERE COALESCE(r_res.analysis_state, 'analyzed') = ?{extra_where}
        )
        SELECT
            fr.job_id,
            fr.test_name,
            fr.child_job_name,
            fr.child_build_number
        FROM matching_jobs mj
        JOIN failure_reviews fr ON fr.job_id = mj.job_id
        WHERE fr.reviewed = 1
          AND fr.username != ?{date_where}
        ORDER BY fr.job_id
        """,
        [
            AI_SYSTEM_USERNAME,
            *date_params,
            ANALYSIS_STATE_ANALYZED,
            *compiled.params,
            AI_SYSTEM_USERNAME,
            *date_params,
        ],
    )
    try:
        while True:
            chunk = await human_cursor.fetchmany(batch_size)
            if not chunk:
                break
            for row in chunk:
                job_id = row["job_id"]
                if job_id not in batch_job_set:
                    if len(batch_job_ids) >= batch_size:
                        (
                            b_over,
                            b_rev_grp,
                            b_over_grp,
                        ) = await _accumulate_breakdown_batch(
                            db, batch_job_ids, batch_human_rows
                        )
                        human_overridden_total += b_over
                        reviewed_groups += b_rev_grp
                        overridden_groups += b_over_grp
                        batch_job_ids = []
                        batch_job_set = set()
                        batch_human_rows = []
                    batch_job_ids.append(job_id)
                    batch_job_set.add(job_id)
                batch_human_rows.append(
                    (
                        job_id,
                        row["test_name"],
                        row["child_job_name"],
                        row["child_build_number"],
                    )
                )
    finally:
        await human_cursor.close()

    if batch_job_ids:
        b_over, b_rev_grp, b_over_grp = await _accumulate_breakdown_batch(
            db, batch_job_ids, batch_human_rows
        )
        human_overridden_total += b_over
        reviewed_groups += b_rev_grp
        overridden_groups += b_over_grp

    human_correct = max(human_reviewed - human_overridden_total, 0)
    human_ai_accuracy_pct = (
        round((human_correct / human_reviewed) * 100, 1) if human_reviewed > 0 else 0
    )
    group_correct = max(reviewed_groups - overridden_groups, 0)
    group_accuracy_pct = (
        round((group_correct / reviewed_groups) * 100, 1) if reviewed_groups > 0 else 0
    )

    logger.debug(
        "Analyzed reviewed breakdown: human=%d auto=%d human_acc=%.1f%% "
        "groups=%d overridden_groups=%d group_acc=%.1f%%",
        human_reviewed,
        auto_reviewed,
        human_ai_accuracy_pct,
        reviewed_groups,
        overridden_groups,
        group_accuracy_pct,
    )

    return {
        "human_reviewed": human_reviewed,
        "auto_reviewed": auto_reviewed,
        "human_ai_accuracy_pct": human_ai_accuracy_pct,
        "reviewed_groups": reviewed_groups,
        "overridden_groups": overridden_groups,
        "group_accuracy_pct": group_accuracy_pct,
    }


async def get_report_classification_overrides(
    *,
    filters: JobFilters | None = None,
    team: str | list[str] | None = None,
    tier: str | list[str] | None = None,
    version: str | list[str] | None = None,
    date_from: str = "",
    date_to: str = "",
    status: str | list[str] | None = None,
    tags: str | list[str] | None = None,
    exclude_tags: str | list[str] | None = None,
    review_status: str = "",
    submitters: set[str] | None = None,
    analysis_state: str = "",
    test_result: str = "",
    test_name: str = "",
    test_name_mode: str = "contains",
    search: str = "",
    limit: int = 0,
    offset: int = 0,
) -> dict[str, Any]:
    """Count of user classification overrides grouped by from->to.

    Only includes overrides where created_by is non-empty (user-initiated)
    and the test also appears in failure_reviews (reviewed = 1).
    """
    effective = _resolve_report_filters(
        filters,
        team=team,
        tier=tier,
        version=version,
        date_from=date_from,
        date_to=date_to,
        status=status,
        tags=tags,
        exclude_tags=exclude_tags,
        review_status=review_status,
        submitters=submitters,
        analysis_state=analysis_state,
        test_result=test_result,
        test_name=test_name,
        test_name_mode=test_name_mode,
        search=search,
    )
    compiled = compile_job_filter_sql(
        effective,
        job_name_col="tc.job_name",
        fallback_job_name_col="r_filter.job_name",
        job_id_col="tc.job_id",
        date_col="tc.created_at",
        results_alias="r_filter",
        results_join_col="tc.job_id",
        results_join_mode="optional_inner",
        ungrouped_label_mode="or",
        tag_facets=get_settings().parsed_tag_facets,
    )
    conditions = ["tc.created_by != ''", *compiled.conditions]
    where = " AND ".join(conditions)

    async with _connect_db() as db:
        # Classification-axis overrides: original_classification stored at
        # override time differs from the user's chosen classification.
        cls_sql = f"""
            SELECT
                tc.id,
                tc.test_name,
                tc.job_name,
                tc.job_id,
                tc.child_build_number,
                tc.classification,
                tc.pattern AS tc_pattern,
                tc.created_by,
                tc.created_at,
                tc.original_classification,
                tc.original_pattern,
                fh.build_number,
                fh.build_id,
                'classification' AS override_axis
            FROM test_classifications tc
            {compiled.results_join}
            {compiled.meta_join}
            JOIN failure_history fh
                ON fh.job_id = tc.job_id
                AND fh.test_name = tc.test_name
                AND fh.child_job_name = tc.job_name
                AND fh.child_build_number = tc.child_build_number
            WHERE {where}
              AND tc.visible = 1
              AND tc.classification != ''
              AND tc.original_classification != ''
              AND tc.original_classification != tc.classification
              AND EXISTS (
                  SELECT 1 FROM failure_reviews fr
                  WHERE fr.job_id = tc.job_id AND fr.test_name = tc.test_name
                    AND fr.reviewed = 1
              )
            ORDER BY tc.created_at DESC
        """
        cursor = await db.execute(cls_sql, compiled.params)
        cls_rows = await cursor.fetchall()

        # Pattern-axis overrides: original_pattern stored at override time
        # differs from the user's chosen pattern.
        pat_sql = f"""
            SELECT
                tc.id,
                tc.test_name,
                tc.job_name,
                tc.job_id,
                tc.child_build_number,
                tc.classification,
                tc.pattern AS tc_pattern,
                tc.created_by,
                tc.created_at,
                tc.original_classification,
                tc.original_pattern,
                fh.build_number,
                fh.build_id,
                'pattern' AS override_axis
            FROM test_classifications tc
            {compiled.results_join}
            {compiled.meta_join}
            JOIN failure_history fh
                ON fh.job_id = tc.job_id
                AND fh.test_name = tc.test_name
                AND fh.child_job_name = tc.job_name
                AND fh.child_build_number = tc.child_build_number
            WHERE {where}
              AND tc.visible = 1
              AND tc.pattern != ''
              AND tc.original_pattern != ''
              AND tc.original_pattern != tc.pattern
              AND EXISTS (
                  SELECT 1 FROM failure_reviews fr
                  WHERE fr.job_id = tc.job_id AND fr.test_name = tc.test_name
                    AND fr.reviewed = 1
              )
            ORDER BY tc.created_at DESC
        """
        cursor = await db.execute(pat_sql, compiled.params)
        pat_rows = await cursor.fetchall()

        all_rows = list(cls_rows) + list(pat_rows)

        # Keep only the latest override per (job_id, test_name, axis)
        seen_keys: set[tuple[str, str, str]] = set()
        latest_rows = []
        for row in all_rows:
            dedup_key = (row["job_id"], row["test_name"], row["override_axis"])
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                latest_rows.append(row)
        rows = latest_rows

        # Count total reviewed tests (same filters minus override-specific ones)
        total_reviewed = await _count_reviewed_tests(db, filters=effective)
        breakdown = await _get_analyzed_reviewed_breakdown(db, filters=effective)

    # Group by from->to
    groups: dict[str, dict[str, Any]] = {}
    details: list[dict[str, Any]] = []
    for row in rows:
        axis = row["override_axis"]
        if axis == "pattern":
            orig = row["original_pattern"] or "UNKNOWN"
            override = row["tc_pattern"]
        else:
            orig = row["original_classification"] or "UNKNOWN"
            override = row["classification"]
        key = f"{orig} → {override}"
        if key not in groups:
            groups[key] = {"from": orig, "to": override, "count": 0}
        groups[key]["count"] += 1
        details.append(
            {
                "test_name": row["test_name"],
                "job_name": row["job_name"],
                "job_id": row["job_id"],
                "build_number": row["build_number"],
                "build_id": row["build_id"] or "",
                "from_classification": orig,
                "to_classification": override,
                "override_axis": axis,
                "overridden_by": row["created_by"],
                "overridden_at": row["created_at"],
            }
        )

    # Apply pagination to the detail list (groups/total are always full)
    paginated = details[offset : offset + limit] if limit > 0 else details

    unique_overridden = len({(d["job_id"], d["test_name"]) for d in details})
    ai_correct = max(total_reviewed - unique_overridden, 0)
    ai_accuracy_pct = (
        round((ai_correct / total_reviewed) * 100, 1) if total_reviewed > 0 else 0
    )

    return {
        "total": len(details),
        "total_reviewed": total_reviewed,
        "ai_correct": ai_correct,
        "ai_accuracy_pct": ai_accuracy_pct,
        "human_reviewed": breakdown["human_reviewed"],
        "auto_reviewed": breakdown["auto_reviewed"],
        "human_ai_accuracy_pct": breakdown["human_ai_accuracy_pct"],
        "reviewed_groups": breakdown["reviewed_groups"],
        "overridden_groups": breakdown["overridden_groups"],
        "group_accuracy_pct": breakdown["group_accuracy_pct"],
        "groups": list(groups.values()),
        "details": paginated,
    }


async def get_report_issues_created(
    *,
    filters: JobFilters | None = None,
    team: str | list[str] | None = None,
    tier: str | list[str] | None = None,
    version: str | list[str] | None = None,
    date_from: str = "",
    date_to: str = "",
    status: str | list[str] | None = None,
    tags: str | list[str] | None = None,
    exclude_tags: str | list[str] | None = None,
    review_status: str = "",
    submitters: set[str] | None = None,
    analysis_state: str = "",
    test_result: str = "",
    test_name: str = "",
    test_name_mode: str = "contains",
    search: str = "",
    limit: int = 0,
    offset: int = 0,
) -> dict[str, Any]:
    """Find GitHub/Jira issues created from comments.

    Matches comments containing 'GitHub Issue' or 'Jira Bug' patterns
    and parses the markdown link for URL and title.
    Only http/https URLs are included (prevents javascript: XSS).
    Returns separate github_total and jira_total counts.
    """
    effective = _resolve_report_filters(
        filters,
        team=team,
        tier=tier,
        version=version,
        date_from=date_from,
        date_to=date_to,
        status=status,
        tags=tags,
        exclude_tags=exclude_tags,
        review_status=review_status,
        submitters=submitters,
        analysis_state=analysis_state,
        test_result=test_result,
        test_name=test_name,
        test_name_mode=test_name_mode,
        search=search,
    )
    compiled = compile_job_filter_sql(
        effective,
        job_name_col="r.job_name",
        job_id_col="c.job_id",
        date_col="c.created_at",
        results_alias="r",
        results_join_col="c.job_id",
        results_join_mode="left_or_inner",
        ungrouped_label_mode="or",
        tag_facets=get_settings().parsed_tag_facets,
    )
    conditions = [
        "(c.comment LIKE '%GitHub Issue%' OR c.comment LIKE '%Jira Bug%')",
        *compiled.conditions,
    ]
    where = " AND ".join(conditions)

    async with _connect_db() as db:
        sql = f"""
            SELECT c.id, c.job_id, c.test_name, c.comment,
                   c.username, c.created_at,
                   r.job_name, r.build_number, r.build_id
            FROM comments c
            {compiled.results_join}
            {compiled.meta_join}
            WHERE {where}
            ORDER BY c.created_at DESC
        """
        cursor = await db.execute(sql, compiled.params)
        rows = await cursor.fetchall()

    issues: list[dict[str, Any]] = []
    github_total = 0
    jira_total = 0
    for row in rows:
        match = _ISSUE_LINK_PATTERN.search(row["comment"])
        if not match:
            continue
        issue_type = match.group(1)
        title = match.group(2)
        url = match.group(3)
        # Only allow safe URL schemes — prevents javascript: XSS
        if not url.startswith(("http://", "https://")):
            continue
        if issue_type == "GitHub Issue":
            github_total += 1
        else:
            jira_total += 1
        issues.append(
            {
                "issue_type": issue_type,
                "title": title,
                "url": url,
                "test_name": row["test_name"],
                "job_name": row["job_name"] or row["job_id"],
                "job_id": row["job_id"],
                "build_number": row["build_number"],
                "build_id": row["build_id"] or "",
                "created_by": row["username"],
                "created_at": row["created_at"],
            }
        )

    # Apply pagination to the issues list (totals are always full)
    paginated = issues[offset : offset + limit] if limit > 0 else issues

    return {
        "total": len(issues),
        "github_total": github_total,
        "jira_total": jira_total,
        "issues": paginated,
    }


# ─── Filter presets (#179) ──────────────────────────────────────────

# Hardcoded per the issue spec — deliberately NOT a server setting.
MAX_FILTER_PRESETS = 20


class FilterPresetNotFound(KeyError):
    """Preset does not exist or is not manageable by the caller."""


class FilterPresetNameConflict(ValueError):
    """A preset with the same name already exists in the same scope+page."""


class FilterPresetLimitExceeded(ValueError):
    """The per-scope, per-page preset count limit was reached."""


def _filter_preset_row(row: Any) -> dict[str, Any]:
    """Shape a filter_presets row for API responses (filters parsed)."""
    return {
        "id": row["id"],
        "name": row["name"],
        "page": row["page"],
        "scope": row["scope"],
        "filters": json.loads(row["filters"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


async def _fetch_filter_preset(db: aiosqlite.Connection, preset_id: int) -> Any:
    cursor = await db.execute(
        "SELECT id, username, scope, page, name, filters, created_at, updated_at"
        " FROM filter_presets WHERE id = ?",
        (preset_id,),
    )
    return await cursor.fetchone()


async def _fetch_manageable_filter_preset(
    db: aiosqlite.Connection, preset_id: int, username: str
) -> Any:
    """Fetch a preset the user may manage: their own personal or any server
    preset (role enforcement for server presets lives in the API layer).
    Ownership is part of the retrieval query, so another user's personal
    preset is indistinguishable from a missing one."""
    cursor = await db.execute(
        "SELECT id, username, scope, page, name, filters, created_at, updated_at"
        " FROM filter_presets WHERE id = ? AND (scope = 'server' OR username = ?)",
        (preset_id, username),
    )
    return await cursor.fetchone()


async def _filter_preset_name_taken(
    db: aiosqlite.Connection,
    *,
    page: str,
    scope: str,
    username: str,
    name: str,
    exclude_id: int | None = None,
) -> bool:
    """Check name uniqueness within one scope+page (personal: one user)."""
    if scope == "server":
        query = (
            "SELECT 1 FROM filter_presets"
            " WHERE page = ? AND scope = 'server' AND name = ?"
        )
        params: list[Any] = [page, name]
    else:
        query = (
            "SELECT 1 FROM filter_presets"
            " WHERE page = ? AND scope = 'user' AND username = ? AND name = ?"
        )
        params = [page, username, name]
    if exclude_id is not None:
        query += " AND id != ?"
        params.append(exclude_id)
    cursor = await db.execute(query, params)
    return await cursor.fetchone() is not None


async def list_filter_presets(username: str, page: str) -> list[dict[str, Any]]:
    """Personal presets of the user plus all server presets for a page."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT id, username, scope, page, name, filters, created_at, updated_at"
            " FROM filter_presets"
            " WHERE page = ? AND (scope = 'server' OR (scope = 'user' AND username = ?))"
            " ORDER BY created_at DESC, id DESC",
            (page, username),
        )
        rows = await cursor.fetchall()
    return [_filter_preset_row(row) for row in rows]


async def create_filter_preset(
    username: str, page: str, scope: str, name: str, filters: dict[str, Any]
) -> dict[str, Any]:
    """Insert a preset; the caller enforces the operator+ gate for server scope."""
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        if scope == "server":
            count_query = "SELECT COUNT(*) FROM filter_presets WHERE page = ? AND scope = 'server'"
            count_params: list[Any] = [page]
        else:
            count_query = (
                "SELECT COUNT(*) FROM filter_presets"
                " WHERE page = ? AND scope = 'user' AND username = ?"
            )
            count_params = [page, username]
        cursor = await db.execute(count_query, count_params)
        (count,) = await cursor.fetchone()
        if count >= MAX_FILTER_PRESETS:
            raise FilterPresetLimitExceeded(
                f"Maximum {MAX_FILTER_PRESETS} presets per page"
            )
        if await _filter_preset_name_taken(
            db, page=page, scope=scope, username=username, name=name
        ):
            raise FilterPresetNameConflict("Preset name already exists for this page")
        cursor = await db.execute(
            "INSERT INTO filter_presets (username, scope, page, name, filters)"
            " VALUES (?, ?, ?, ?, ?)",
            (username, scope, page, name, json.dumps(filters)),
        )
        preset_id = cursor.lastrowid
        await db.commit()
        row = await _fetch_filter_preset(db, preset_id)
    return _filter_preset_row(row)


async def get_manageable_filter_preset(
    preset_id: int, username: str
) -> dict[str, Any] | None:
    """Fetch one preset the user may manage (own personal or any server
    preset) for role gating. Ownership is enforced in the retrieval query."""
    async with _connect_db() as db:
        row = await _fetch_manageable_filter_preset(db, preset_id, username)
    return _filter_preset_row(row) if row else None


async def update_filter_preset(
    preset_id: int,
    username: str,
    name: str | None = None,
    filters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Update name/filters of a preset the user may manage.

    Manageable = the user's own personal preset or any server preset
    (role enforcement for server presets lives in the API layer). The
    scope/owner guard is in the UPDATE WHERE clause, never a bare
    fetch-then-check.
    """
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        # Recon read for the uniqueness check; ownership is part of the
        # retrieval query, and the UPDATE WHERE re-asserts it.
        row = await _fetch_manageable_filter_preset(db, preset_id, username)
        if row is None:
            raise FilterPresetNotFound("Preset not found")
        if (
            name is not None
            and name != row["name"]
            and await _filter_preset_name_taken(
                db,
                page=row["page"],
                scope=row["scope"],
                username=row["username"],
                name=name,
                exclude_id=preset_id,
            )
        ):
            raise FilterPresetNameConflict("Preset name already exists for this page")
        sets: list[str] = []
        params: list[Any] = []
        if name is not None:
            sets.append("name = ?")
            params.append(name)
        if filters is not None:
            sets.append("filters = ?")
            params.append(json.dumps(filters))
        sets.append("updated_at = datetime('now')")
        params.extend([preset_id, username])
        cursor = await db.execute(
            "UPDATE filter_presets SET "
            + ", ".join(sets)
            + " WHERE id = ? AND (scope = 'server' OR username = ?)",
            params,
        )
        if cursor.rowcount == 0:
            raise FilterPresetNotFound("Preset not found")
        await db.commit()
        row = await _fetch_filter_preset(db, preset_id)
    return _filter_preset_row(row)


async def delete_filter_preset(preset_id: int, username: str) -> None:
    """Delete a preset the user may manage (own personal or server)."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "DELETE FROM filter_presets"
            " WHERE id = ? AND (scope = 'server' OR username = ?)",
            (preset_id, username),
        )
        if cursor.rowcount == 0:
            raise FilterPresetNotFound("Preset not found")
        await db.commit()


# --- Audit trail (#379) ------------------------------------------------
#
# One row per audited action. The write path is ``main.record_audit``: it
# redacts ``details`` before it gets here, so a stored row can name a setting
# or a provider but never carry its value.


def _decode_audit_details(raw: Any) -> dict[str, Any]:
    """Decode an ``audit_events.details`` blob, tolerating malformed JSON."""
    if not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError, TypeError:
        logger.warning("audit_events.details is not valid JSON; treating as empty")
        return {}
    return decoded if isinstance(decoded, dict) else {}


def audit_timestamp(moment: datetime | None = None) -> str:
    """The one ``created_at`` format: UTC ISO-8601, microseconds, trailing ``Z``.

    Fixed width on purpose — ``created_at`` is filtered with string comparison,
    so every stored value must sort chronologically. Naive input is read as UTC
    (see ``_migrate_audit_integrity`` for the pre-#379 rows).
    """
    moment = moment or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return (
        moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


# Tamper evidence: every chained row carries the previous row's ``entry_hash``,
# so editing or deleting one row invalidates every row after it. The first
# chained row links to this all-zero hash; rows written before the chain existed
# keep NULL hashes and are reported as ``legacy`` instead of faked into it.
_AUDIT_GENESIS_HASH = "0" * 64

# The row fields covered by ``entry_hash`` — everything but the hash columns
# themselves. ``details`` is hashed as the stored text, not as a re-serialized
# object, so verification checks the bytes the database actually holds.
#
# v1 = the original field list. v2 adds ``throttle_rescue``, appended last so
# the v2 payload is the v1 payload plus one trailing key and no existing key
# ever moves; the fields are also emitted with ``sort_keys``, so the canonical
# bytes stay stable whatever the tuple order.
_AUDIT_HASH_FIELDS = (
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
_AUDIT_HASH_FIELDS_V2 = (*_AUDIT_HASH_FIELDS, "throttle_rescue")

# The version new rows are written with.
_AUDIT_HASH_VERSION = 2

# One column list for every reader (insert/list/verify/export) so they agree.
# ``throttle_rescue`` is read here because a v2 hash covers it.
_AUDIT_COLUMNS = (
    "id, created_at, actor, actor_role, is_admin, action, target_type,"
    " target_id, outcome, details, request_ip, throttle_rescue, prev_hash,"
    " entry_hash, hash_version"
)


def _audit_hash_fields(row: dict[str, Any]) -> tuple[str, ...]:
    """The field list this row's ``entry_hash`` was computed over.

    Selected by ``hash_version``: 2 covers ``throttle_rescue``, anything else
    — including a missing or NULL key in an exported/legacy dict — is v1.
    """
    return (
        _AUDIT_HASH_FIELDS_V2
        if row.get("hash_version") == _AUDIT_HASH_VERSION
        else _AUDIT_HASH_FIELDS
    )


def _audit_hash_payload(row: dict[str, Any]) -> str:
    """The canonical JSON text ``entry_hash`` covers, from the stored row.

    Verifying is then plain ``sha256(hash_payload + prev_hash)`` on the stored
    bytes: no field re-mapping and no type coercion. An export that re-rendered
    the values would break it — ``is_admin`` is stored ``1``/``0`` and rendered
    ``true``/``false`` — so the payload travels with the row instead. The field
    list follows the row's ``hash_version`` (v1 = the original list; v2 adds
    ``throttle_rescue``), so old and new rows each reproduce their own hash.
    """
    return json.dumps(
        {name: row[name] for name in _audit_hash_fields(row)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _audit_entry_hash(row: dict[str, Any], prev_hash: str) -> str:
    """``sha256(hash_payload + prev_hash)`` for one audit row."""
    return hashlib.sha256((_audit_hash_payload(row) + prev_hash).encode()).hexdigest()


def _audit_details_json(details: dict[str, Any] | None) -> str:
    """Serialize ``details`` the one canonical way: compact, non-ASCII as typed.

    Compact separators make the stored text byte-identical to the browser's
    ``JSON.stringify`` of the same object, so the admin page can filter live
    events with the query the list endpoint runs here. ``default=str`` keeps an
    unexpected type from failing the audited action.
    """
    return json.dumps(
        details or {}, default=str, ensure_ascii=False, separators=(",", ":")
    )


def _audit_event_row(row: aiosqlite.Row) -> dict[str, Any]:
    """Decode one ``audit_events`` row for API/CLI consumers."""
    event = dict(row)
    event["is_admin"] = bool(event.get("is_admin"))
    event["details"] = _decode_audit_details(event.get("details"))
    return event


def _audit_target_job_ref(event: dict[str, Any]) -> str | None:
    """The job reference an event carries, if any: a job id or a job name.

    ``job`` targets hold whatever the writer had at hand: the job id
    (``job.delete``) or the job name (``job.metadata_set``/``_delete``, whose
    route is name-keyed). ``comment`` targets name the job the comment belongs
    to in ``details.job_id``, so the list can render "comment on <label>".
    Every other target type has no job — the client has the ids.
    """
    if event.get("target_type") == "job":
        return event.get("target_id") or None
    if event.get("target_type") == "comment":
        job_id = (event.get("details") or {}).get("job_id")
        return str(job_id) if job_id else None
    return None


async def reserve_issue_attachments(
    attachments: list[ValidatedAttachment],
    *,
    owner_id: int,
    job_id: str,
    tracker: str,
) -> list[dict[str, Any]]:
    """Reserve all bytes atomically, including reserved and pending cleanup rows."""
    if not attachments:
        return []
    if (
        type(owner_id) is not int
        or owner_id <= 0
        or (job_id and (not _is_job_uuid(job_id) or str(uuid.UUID(job_id)) != job_id))
    ):
        raise ValueError("Attachments require an active account and valid run")
    if tracker not in {"github", "jira"}:
        raise ValueError("Invalid attachment tracker")
    submission_id = str(uuid.uuid4())
    rows: list[dict[str, Any]] = [
        {
            "id": str(uuid.uuid4()),
            "submission_id": submission_id,
            "job_id": job_id,
            "owner_id": owner_id,
            "media_type": a.media_type,
            "display_name": a.display_name,
            "size_bytes": len(a.data),
            "tracker": tracker,
            "state": "reserved",
        }
        for a in attachments
    ]
    size = sum(len(a.data) for a in attachments)
    async with _connect_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT id FROM users WHERE id=? AND status='active' AND disabled=0",
            (owner_id,),
        )
        if not await cursor.fetchone():
            raise ValueError("Attachments require an active account")
        if job_id:
            cursor = await db.execute(
                "SELECT job_id FROM results WHERE job_id=?", (job_id,)
            )
            if not await cursor.fetchone():
                raise ValueError("Attachment run no longer exists")
        for column, value, ceiling, label in (
            ("owner_id", owner_id, 500 * 1024 * 1024, "owner"),
            ("job_id", job_id, 200 * 1024 * 1024, "run"),
        ):
            if column == "job_id" and not job_id:
                continue
            cursor = await db.execute(
                f"SELECT COALESCE(SUM(size_bytes),0) FROM issue_attachments WHERE {column}=?",
                (value,),
            )
            used = (await cursor.fetchone())[0]
            if used + size > ceiling:
                raise ValueError(
                    f"Attachment {label} ceiling {ceiling // 1048576} MiB exceeded; "
                    "delete old attachments with 'rootcoz delete-attachment <id>' "
                    "(DELETE /api/issue-attachments/<id>) or delete the run first"
                )
        await db.executemany(
            "INSERT INTO issue_attachments (id,submission_id,job_id,owner_id,media_type,display_name,size_bytes,tracker,state) VALUES (:id,:submission_id,:job_id,:owner_id,:media_type,:display_name,:size_bytes,:tracker,:state)",
            rows,
        )
        await db.commit()
    logger.info("Attachment reservation created: count=%d", len(rows))
    return rows


async def get_issue_attachment(attachment_id: str) -> dict[str, Any] | None:
    """Return metadata only; callers must authorize before opening bytes."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT * FROM issue_attachments WHERE id=?", (attachment_id,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def mark_issue_attachments_stored(
    ids: list[str], *, cleanup_pending: bool = False
) -> None:
    """Persist stored or retryable cleanup state for exact ids."""
    async with _connect_db() as db:
        await db.executemany(
            "UPDATE issue_attachments SET state=? WHERE id=?",
            [
                ("cleanup_pending" if cleanup_pending else "stored", ident)
                for ident in ids
            ],
        )
        await db.commit()


async def delete_issue_attachment_rows(ids: list[str]) -> None:
    """Remove exact rows only after their blobs have been removed."""
    async with _connect_db() as db:
        await db.executemany(
            "DELETE FROM issue_attachments WHERE id=?", [(ident,) for ident in ids]
        )
        await db.commit()


async def delete_issue_attachment_rows_for_user(owner_id: int) -> None:
    """Remove run-less metadata only; run evidence survives account deletion."""
    async with _connect_db() as db:
        await db.execute(
            "DELETE FROM issue_attachments WHERE owner_id=? AND job_id=''", (owner_id,)
        )
        await db.commit()


async def delete_issue_attachment_rows_for_job(job_id: str) -> None:
    """Remove run-scoped attachment metadata for a deleted job."""
    if not job_id:
        return
    async with _connect_db() as db:
        await db.execute(
            "DELETE FROM issue_attachments WHERE job_id != '' AND job_id = ?",
            (job_id,),
        )
        await db.commit()


async def list_pending_issue_attachment_rows() -> list[dict[str, Any]]:
    """Return interrupted reserved or cleanup_pending attachment rows."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT * FROM issue_attachments WHERE state IN ('reserved', 'cleanup_pending') ORDER BY created_at, id"
        )
        return [dict(row) for row in await cursor.fetchall()]


async def user_id_exists(user_id: int) -> bool:
    """Return True if *user_id* still exists in ``users``."""
    async with _connect_db() as db:
        cursor = await db.execute("SELECT 1 FROM users WHERE id = ?", (user_id,))
        return (await cursor.fetchone()) is not None


async def is_active_user_id(user_id: int) -> bool:
    """Return True if *user_id* is an active, non-disabled ``users`` row."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT 1 FROM users WHERE id = ? AND status = 'active' AND disabled = 0",
            (user_id,),
        )
        return (await cursor.fetchone()) is not None


async def list_user_ids() -> set[int]:
    """Snapshot all immutable ``users.id`` values currently in the database."""
    async with _connect_db() as db:
        cursor = await db.execute("SELECT id FROM users")
        return {int(row[0]) for row in await cursor.fetchall()}


def _is_job_uuid(ref: str) -> bool:
    """Is this reference a job id (``main.py`` mints a uuid4) or a job name?"""
    try:
        uuid.UUID(ref)
    except ValueError:
        return False
    return True


# The audit list's upgrade-window fallback: an underived legacy row holds ``''``
# in ``display_name``/``job_name``, so a reference to its name has to be searched
# in the payload text. TEXT only -- a frame is never read by SQL, the same rule as
# ``_FIND_FAILURE_BY_UUID_SQL``.
_AUDIT_LEGACY_NAME_MATCH_SQL = "INSTR(result_json, ?) > 0"


async def _audit_target_jobs(
    db: aiosqlite.Connection, refs: Sequence[str]
) -> dict[str, tuple[str, str | None]]:
    """Resolve one page's job references to ``(job_id, label)`` in one query.

    A reference is a job id or any of the job's names, so the query matches all
    of them and the result is keyed by every shape: either resolves without a
    second round trip. The label prefers ``display_name`` — the name a human
    reads — then ``job_name``. The newest row wins when a job name was analyzed
    more than once.

    Reads at list time, never stored, and read from the denormalized columns so
    a compressed payload is never decoded for it. A legacy row whose columns are
    still empty (a row a pre-compression build inserted or rewrote before the
    sweep reached it) is read from its inline payload instead — the same
    upgrade-window fallback ``_FIND_FAILURE_BY_UUID_SQL`` and
    :func:`get_job_submitters` use. ``origin_job_name`` is not a name form here:
    it is computed per response (``main._attach_origin_job_info``) and never
    stored, so matching it could only ever match nothing.
    """
    if not refs:
        return {}
    marks = ", ".join("?" * len(refs))
    # Every name is optional and none is unique, so the label is the first one
    # that is set while the match is any of them.
    names = ("display_name", "job_name")
    name_expr = {name: f"NULLIF({name}, '')" for name in names}
    label_expr = "COALESCE(" + ", ".join(name_expr[name] for name in names) + ")"
    # The upgrade window: a legacy row holds ``''`` in both columns until the
    # denorm sweep reaches it, so a reference to its name has to match the payload
    # text. Bound that to the rows the sweep has not derived yet and to inline TEXT
    # -- a frame is never read by SQL, the same rule as the failure-UUID prefilter
    # -- and fetch the payload only for those, never for a compressed row.
    pending = (
        f"COALESCE(denorm_version, 0) < {_RESULTS_DENORM_VERSION}"
        " AND typeof(result_json) = 'text'"
    )
    cursor = await db.execute(
        f"SELECT job_id, {label_expr} AS label,"
        f" {', '.join(name_expr[name] + ' AS ' + name for name in names)},"
        f" CASE WHEN {pending} THEN result_json END AS result_json"
        " FROM results"
        f" WHERE (job_id IN ({marks})"
        f" OR {' OR '.join(name_expr[name] + f' IN ({marks})' for name in names)}"
        f" OR ({pending}"
        f" AND ({' OR '.join(_AUDIT_LEGACY_NAME_MATCH_SQL for _ in refs)})))"
        " ORDER BY created_at, rowid",
        [*refs] * (len(names) + 2),
    )
    rows = await cursor.fetchall()
    resolved: dict[str, tuple[str, str | None]] = {}
    labelled: list[tuple[str, str | None, list[str]]] = []
    for row in rows:  # oldest first, so the newest row's label wins
        row_names = [row[name] for name in names]
        if row["result_json"]:
            # An underived row's names are only in its payload: its columns are
            # still empty, so they cannot be matched or shown from the row alone.
            derived = _derived_columns(row)
            row_names = [
                have or derived[name]
                for have, name in zip(row_names, names, strict=True)
            ]
        label = next((name for name in row_names if name), None)
        labelled.append((row["job_id"], label, row_names))
    # Name keys first, so an id that is also some row's name stays the id.
    for job_id, label, row_names in labelled:
        for name in row_names:
            if name:
                resolved[str(name)] = (job_id, label)
    resolved.update({job_id: (job_id, label) for job_id, label, _ in labelled})
    return resolved


def _audit_resolved_target(
    event: dict[str, Any], resolved: dict[str, tuple[str, str | None]]
) -> tuple[str | None, str | None]:
    """``(target_job_id, target_label)`` for one event, read at list time only.

    An unresolved uuid is still the job's id (the job may come back) while an
    unresolved name is still the label a human reads — only the link is
    missing. Every other target type gets neither.
    """
    ref = _audit_target_job_ref(event)
    if not ref:
        return None, None
    job_id, label = resolved.get(ref, (None, None))
    if _is_job_uuid(ref):
        return ref, label
    return job_id, label or ref


#: Target families and the audit actions that record their removal. A family
#: is the target type, except ``provider``, which splits in two: the server's
#: provider (``provider.remove``) and one user's own credential for it
#: (``user.ai_credential_delete`` — the only row that can explain that target).
#: ``transcript`` is absent on purpose: transcripts are pruned by the sidecar's
#: retention, so it has no rootcoz removal to point at. Types nothing removes
#: (``failure``, ``feedback``, ``audit``, ``database``, ``logs``, ``metadata``,
#: ``settings``) are absent for that same reason.
_AUDIT_REMOVAL_ACTIONS: dict[str, tuple[str, ...]] = {
    # ``storage.results_retention`` is the removal a pruned job's surviving
    # ``analysis.submit`` / ``comment.add`` / ``tracked_in.*`` rows point at.
    "job": ("user.job_delete", "admin.job_delete", "storage.results_retention"),
    "user": ("admin.user_delete",),
    "provider": ("provider.remove",),
    "provider_credential": ("user.ai_credential_delete",),
    "setting": ("settings.reset",),
    # A deleted comment's own row is both the evidence and the removal, so its
    # history never links to a ``#comment-<id>`` that no longer exists.
    "comment": ("comment.delete",),
}

#: ``action → family``, so a fetched row lands in the same bucket the page's
#: references use.
_AUDIT_REMOVAL_FAMILY: dict[str, str] = {
    action: family
    for family, actions in _AUDIT_REMOVAL_ACTIONS.items()
    for action in actions
}

#: Actions whose ``provider`` target is one user's own key, not the server's.
_AUDIT_USER_CREDENTIAL_ACTIONS = (
    "user.ai_credential_set",
    "user.ai_credential_delete",
)


def _audit_deletion_key(event: dict[str, Any]) -> tuple[str, str, str] | None:
    """``(family, actor, subject)`` a target's removal is matched on, or ``None``.

    ``actor`` is the lower-cased user whose own credential the target is, and
    empty for a target that belongs to the server. ``subject`` is lower-cased
    for a username and a provider id — identity strings — and literal for a
    setting key and a job reference, which are matched exactly.

    ``None`` for a target type nothing in rootcoz removes, so those events stay
    all-``null`` instead of borrowing another row's deletion.
    """
    target_type = str(event.get("target_type") or "")
    subject = str(event.get("target_id") or "")
    if not subject:
        return None
    if target_type == "job":
        return "job", "", subject
    if target_type == "comment":
        # The comment id is matched literally and the job it belonged to is
        # carried in the actor slot, so one job's comments never explain
        # another's. No recorded job means no presence to check at all.
        job_id = str((event.get("details") or {}).get("job_id") or "")
        return ("comment", job_id, subject) if job_id else None
    if target_type == "user":
        return "user", "", subject.lower()
    if target_type == "provider":
        if event.get("action") in _AUDIT_USER_CREDENTIAL_ACTIONS:
            actor = str(event.get("actor") or "").lower()
            return "provider_credential", actor, subject.lower()
        return "provider", "", subject.lower()
    if target_type == "setting":
        return "setting", "", subject
    return None


async def _audit_present_targets(
    db: aiosqlite.Connection,
    keys: Collection[tuple[str, str, str]],
    resolved: dict[str, tuple[str, str | None]],
) -> set[tuple[str, str, str]]:
    """Which of this page's targets still exist, keyed like their removal.

    One query per target family for the whole page — never one per event — and
    every answer is read here instead of stored: a username that comes back, a
    provider re-added, a setting override re-saved or a user's key put back
    leaves its events unfilled again.

    A job is present when ``results`` still resolves its reference, a comment
    when ``comments`` still holds that id for its job, a user when ``users``
    holds the name, a server provider when any of its key, selection or free
    pair is configured, a per-user credential when that user's stored key map
    still names the provider, and a setting when ``server_settings`` holds an
    override for the key.
    """
    present = {key for key in keys if key[0] == "job" and key[2] in resolved}
    users = {key[2] for key in keys if key[0] == "user"}
    providers = {key[2] for key in keys if key[0] == "provider"}
    settings = {key[2] for key in keys if key[0] == "setting"}
    credentials = {(key[1], key[2]) for key in keys if key[0] == "provider_credential"}
    comments = {(key[1], key[2]) for key in keys if key[0] == "comment"}
    if comments:
        job_ids = sorted({job_id for job_id, _ in comments})
        marks = ", ".join("?" * len(job_ids))
        cursor = await db.execute(
            f"SELECT id, job_id FROM comments WHERE job_id IN ({marks})", job_ids
        )
        present |= {
            ("comment", str(row["job_id"]), str(row["id"]))
            for row in await cursor.fetchall()
        }
    if users:
        marks = ", ".join("?" * len(users))
        cursor = await db.execute(
            f"SELECT lower(username) FROM users WHERE lower(username) IN ({marks})",
            list(users),
        )
        present |= {("user", "", row[0]) for row in await cursor.fetchall()}
    if providers:
        configured = await list_configured_server_providers()
        present |= {("provider", "", name) for name in providers & configured}
    if settings:
        marks = ", ".join("?" * len(settings))
        cursor = await db.execute(
            f"SELECT key FROM server_settings WHERE key IN ({marks})",
            list(settings),
        )
        present |= {("setting", "", row[0]) for row in await cursor.fetchall()}
    if credentials:
        names = sorted({actor for actor, _ in credentials})
        marks = ", ".join("?" * len(names))
        cursor = await db.execute(
            "SELECT username, ai_credentials_enc FROM users"
            f" WHERE lower(username) IN ({marks})",
            names,
        )
        held: dict[str, set[str]] = {}
        for row in await cursor.fetchall():
            name = str(row["username"]).lower()
            try:
                held[name] = {
                    provider.lower() for provider in _decode_ai_credentials(row[1])
                }
            except UnreadableAiCredentialsError:
                # An unreadable key map cannot prove a key is gone, so it
                # answers "still there" rather than claiming a removal.
                held[name] = {pair[1] for pair in credentials if pair[0] == name}
        present |= {
            ("provider_credential", actor, provider)
            for actor, provider in credentials
            if provider in held.get(actor, set())
        }
    return present


async def _audit_target_deletions(
    db: aiosqlite.Connection, keys: Collection[tuple[str, str, str]]
) -> dict[tuple[str, str, str], tuple[str, str, int]]:
    """Resolve this page's removed targets to their newest delete event.

    One query for the whole page and every target family. A job reference is
    matched as ``target_id`` or as a member of a bulk delete's
    ``details.job_ids`` list, a username and a provider id case-insensitively,
    a setting key exactly. A per-user credential only matches a row naming the
    same actor: one user's key never explains another's.

    The value is ``(actor, created_at, id)`` of the newest matching row. A
    target with no such row is simply absent, so the caller reports ``None``:
    it may have been removed before the trail existed — the list admits that
    instead of inventing a deletion.

    Read at list time and never stored: none of these values is a column and
    none enters ``entry_hash``.
    """
    if not keys:
        return {}
    actions = sorted(
        {action for family, _, _ in keys for action in _AUDIT_REMOVAL_ACTIONS[family]}
    )
    job_refs = sorted({subject for family, _, subject in keys if family == "job"})
    exact = sorted(
        {
            subject
            for family, _, subject in keys
            if family in ("job", "setting", "comment")
        }
    )
    folded = sorted(
        {
            subject
            for family, _, subject in keys
            if family in ("user", "provider", "provider_credential")
        }
    )
    conditions: list[str] = []
    params: list[Any] = [*actions]
    if exact:
        conditions.append(f"target_id IN ({', '.join('?' * len(exact))})")
        params.extend(exact)
    if folded:
        conditions.append(f"lower(target_id) IN ({', '.join('?' * len(folded))})")
        params.extend(folded)
    if job_refs:
        # A bulk delete names its jobs in ``details``, not in ``target_id``.
        conditions.append(
            "(json_valid(details) AND EXISTS ("
            " SELECT 1 FROM json_each(audit_events.details, '$.job_ids')"
            f" WHERE json_each.value IN ({', '.join('?' * len(job_refs))})))"
        )
        params.extend(job_refs)
    cursor = await db.execute(
        "SELECT id, actor, action, created_at, target_id, details FROM audit_events"
        f" WHERE action IN ({', '.join('?' * len(actions))})"
        f" AND ({' OR '.join(conditions)})"
        " ORDER BY id DESC",
        params,
    )
    wanted: dict[str, set[tuple[str, str, str]]] = {}
    for key in keys:
        wanted.setdefault(key[0], set()).add(key)
    deletions: dict[tuple[str, str, str], tuple[str, str, int]] = {}
    for row in await cursor.fetchall():
        family = _AUDIT_REMOVAL_FAMILY[row["action"]]
        details = _decode_audit_details(row["details"])
        target = str(row["target_id"] or "")
        actor = str(row["actor"] or "").lower()
        if family == "job":
            named = {target, *(details.get("job_ids") or [])}
            matches = [key for key in wanted.get("job", ()) if key[2] in named]
        elif family == "comment":
            # A comment id is literal; the job in ``details`` keeps two jobs'
            # same-numbered targets apart if ids ever restart.
            job_id = str(details.get("job_id") or "")
            matches = [
                key
                for key in wanted.get("comment", ())
                if key[2] == target and (not key[1] or key[1] == job_id)
            ]
        else:
            # A setting key is a literal; a username and a provider id are
            # identity strings the page already folded to lower case.
            subject = target if family == "setting" else target.lower()
            matches = [
                key
                for key in wanted.get(family, ())
                if key[2] == subject and (not key[1] or key[1] == actor)
            ]
        # Newest first, so ``setdefault`` keeps the newest row per target.
        for key in matches:
            deletions.setdefault(key, (row["actor"], row["created_at"], row["id"]))
    return deletions


def _audit_resolved_deletion(
    event: dict[str, Any],
    present: set[tuple[str, str, str]],
    deletions: dict[tuple[str, str, str], tuple[str, str, int]],
) -> tuple[str | None, str | None, int | None]:
    """``(target_deleted_by, target_deleted_at, target_delete_event_id)``.

    Only a target that no longer exists is cross-referenced: one that is still
    there was not removed, so it needs no evidence either way. A removed target
    with no audited removal keeps all three ``None``. A deletion's own target
    cross-references itself — it is the evidence, so that is the honest answer.
    """
    key = _audit_deletion_key(event)
    if key is None or key in present:
        return None, None, None
    return deletions.get(key, (None, None, None))


def _audit_export_event_row(row: aiosqlite.Row) -> dict[str, Any]:
    """Decoded row plus the exact bytes ``entry_hash`` covers.

    ``hash_payload`` is the canonical JSON text the hash was computed over and
    ``details_raw`` the stored ``details`` text inside it. Both come from the
    stored row, never from the decoded event: re-rendering a value (``is_admin``
    as ``true`` instead of ``1``) would make an exported row unverifiable.

    A row with no ``entry_hash`` (written before the chain existed) gets no
    ``hash_payload`` at all: consumers identify a verifiable row by the payload's
    presence, so shipping one there would invite a hash check that cannot pass.
    """
    raw = dict(row)
    event = _audit_event_row(row)
    event["details_raw"] = raw["details"]
    if raw["entry_hash"] is not None:
        event["hash_payload"] = _audit_hash_payload(raw)
    return event


# Server-wide login-failure budget as a multiple of the per-username one: big
# enough that a junk-username flood only rarely spends it, small enough to
# still bound a distributed flood.
AUDIT_GLOBAL_THROTTLE_MULTIPLIER = 10
# Mirrors auth/base.py:RESERVED_ADMIN_USERNAME without importing auth/ from storage.
_BOOTSTRAP_ADMIN_USERNAME = "admin"


@dataclass(frozen=True, slots=True)
class AuditThrottle:
    """Per-minute row budget checked in the same transaction as the insert.

    ``limit`` applies per username N, ``limit * AUDIT_GLOBAL_THROTTLE_MULTIPLIER``
    server-wide, and at most ``limit`` rescued rows per window for attempts
    against existing accounts: cycling usernames cannot give an attacker a
    fresh budget per name, and no flood can erase the evidence for a real
    account — while the total stays provably bounded at ``limit * 11`` rows per
    window however many accounts exist. When ``outcome`` is set, only rows with
    that outcome count toward the budget and rescue checks; when ``reasons`` is
    set, only rows whose ``details.reason`` is in that tuple count.
    """

    limit: int
    actions: tuple[str, ...]
    since: str
    outcome: str | None = None
    reasons: tuple[str, ...] | None = None


async def _audit_throttle_decision(
    db: aiosqlite.Connection, actor: str, throttle: AuditThrottle
) -> str:
    """``"store"``, ``"rescue"`` or ``"drop"`` for this row.

    Spent budgets drop the row, except for the rescue: per username N, N×10
    server-wide, plus at most N rescued rows per window for attempts against
    existing accounts. The window total is therefore never more than N×11 rows.
    The rescue also only fires when the account has no row yet in the window,
    so one account can take at most one of the N rescued rows. Every count runs
    in the caller's ``BEGIN IMMEDIATE`` transaction, so racers cannot overspend.
    """
    action_filter = f"action IN ({', '.join('?' * len(throttle.actions))})"
    count_sql = (
        f"SELECT COUNT(*) FROM audit_events WHERE created_at >= ? AND {action_filter}"
    )
    base_params: tuple[Any, ...] = (throttle.since, *throttle.actions)
    if throttle.outcome is not None:
        count_sql += " AND outcome = ?"
        base_params = (*base_params, throttle.outcome)
    if throttle.reasons:
        count_sql += (
            " AND json_extract(details, '$.reason') IN "
            f"({', '.join('?' * len(throttle.reasons))})"
        )
        base_params = (*base_params, *throttle.reasons)
    for actor_filter, scope, budget in (
        (" AND actor = ?", (actor,), throttle.limit),
        ("", (), throttle.limit * AUDIT_GLOBAL_THROTTLE_MULTIPLIER),
    ):
        cursor = await db.execute(count_sql + actor_filter, (*base_params, *scope))
        if (await cursor.fetchone())[0] >= budget:
            break
    else:
        return "store"
    username = _normalize_username(actor)
    if username != _BOOTSTRAP_ADMIN_USERNAME:
        cursor = await db.execute(
            "SELECT 1 FROM users WHERE lower(username) = ?", (username,)
        )
        if await cursor.fetchone() is None:
            return "drop"
    cursor = await db.execute(
        count_sql + " AND lower(actor) = ?",
        (*base_params, username),
    )
    if (await cursor.fetchone())[0] > 0:
        return "drop"
    cursor = await db.execute(
        count_sql + " AND throttle_rescue = 1",
        base_params,
    )
    return "rescue" if (await cursor.fetchone())[0] < throttle.limit else "drop"


async def insert_audit_event(
    *,
    action: str,
    actor: str,
    actor_role: str | None = None,
    is_admin: bool = False,
    target_type: str | None = None,
    target_id: str | None = None,
    outcome: str = "success",
    details: dict[str, Any] | None = None,
    request_ip: str | None = None,
    throttle: AuditThrottle | None = None,
    create_db: bool = True,
) -> dict[str, Any] | None:
    """Insert one audit event and return the stored row.

    ``details`` must already be redacted by the caller — this layer stores
    what it is given. The row is written with the chain hashes in one
    ``BEGIN IMMEDIATE`` transaction, which serializes the tail read against
    concurrent inserts: two writers can never link to the same predecessor.
    ``created_at`` is set here (not by a column default) so it is always the
    canonical UTC form the hash covers. The row is written as
    ``hash_version`` 2, so ``throttle_rescue`` is part of its hash. The returned
    row is what the DB holds, so callers can broadcast it.

    With ``throttle``, the budget check runs inside that same transaction and
    the insert is skipped (``None`` returned) once it is exhausted: parallel
    writers can no longer all read a stale count and then all insert. The one
    exception is the rescue for an existing account with no row yet in the
    window, capped at ``limit`` rescued rows per window server-wide (see
    :func:`_audit_throttle_decision`); rescued rows carry
    ``throttle_rescue = 1``.

    When ``create_db`` is ``False``, the connection opens in SQLite ``mode=rw``
    so a missing database file raises ``sqlite3.OperationalError`` instead of
    creating an empty database.
    """
    actor_value = actor or "anonymous"

    async def _attempt() -> dict[str, Any] | None:
        async with _connect_db(create=create_db) as db:
            # Take the write lock before reading the tail: two concurrent inserts
            # can then never link to the same predecessor.
            await db.execute("BEGIN IMMEDIATE")
            rescue = 0
            if throttle is not None:
                decision = await _audit_throttle_decision(db, actor_value, throttle)
                if decision == "drop":
                    # Nothing written: closing the connection rolls the empty
                    # transaction back and releases the write lock.
                    return None
                rescue = int(decision == "rescue")
            cursor = await db.execute(
                "SELECT entry_hash FROM audit_events"
                " WHERE entry_hash IS NOT NULL ORDER BY id DESC LIMIT 1"
            )
            tail = await cursor.fetchone()
            prev_hash = tail[0] if tail else _AUDIT_GENESIS_HASH
            cursor = await db.execute(
                "INSERT INTO audit_events (created_at, actor, actor_role, is_admin,"
                " action, target_type, target_id, outcome, details, request_ip,"
                " throttle_rescue, prev_hash, hash_version)"
                f" VALUES ({', '.join('?' * 13)}) RETURNING {_AUDIT_COLUMNS}",
                (
                    audit_timestamp(),
                    actor_value,
                    actor_role,
                    int(bool(is_admin)),
                    action,
                    target_type,
                    target_id,
                    outcome,
                    _audit_details_json(details),
                    request_ip,
                    rescue,
                    prev_hash,
                    _AUDIT_HASH_VERSION,
                ),
            )
            row = await cursor.fetchone()
            assert row is not None  # INSERT ... RETURNING always yields the row
            stored = dict(row)
            entry_hash = _audit_entry_hash(stored, prev_hash)
            await db.execute(
                "UPDATE audit_events SET entry_hash = ? WHERE id = ?",
                (entry_hash, stored["id"]),
            )
            await db.commit()
        stored["entry_hash"] = entry_hash
        return _audit_event_row(stored)

    # ``BEGIN IMMEDIATE`` contends under a burst of concurrent logins and a
    # busy_timeout alone can still time out: retry the lock instead of losing
    # the row (a dropped audit row is a compliance hole, not a lost log line).
    # The retry wraps this one function, so a forwarding layer can never drop an
    # argument.
    return await _retry_contended(_attempt)


def _audit_like_patterns(q: str) -> list[str]:
    """LIKE patterns covering every serialization an ``details`` row may use.

    Rows written before details became compact kept ``json.dumps`` defaults:
    spaced separators (``{"key": "value"}``) and ``\\uXXXX``-escaped
    non-ASCII. Each query is therefore searched in all four historical forms
    so old events stay reachable; the spaced/escaped variants exist only for
    those pre-compact rows.
    """
    # ``":"``/``","`` of a JSON fragment are the only separators the spacing
    # change touched, so re-spacing the query rebuilds the old row text.
    spaced = q.replace('","', '", "').replace('":"', '": "')
    variants = (q, spaced, json.dumps(q)[1:-1], json.dumps(spaced)[1:-1])
    return list(dict.fromkeys(f"%{_like_escape(variant)}%" for variant in variants))


_AUDIT_Q_COLUMNS: tuple[str, ...] = ("actor", "target_id", "action")


def _audit_filter_sql(
    *,
    actor: str | None = None,
    action: str | Sequence[str] | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    outcome: str | None = None,
    q: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    event_id: int | None = None,
) -> tuple[str, list[Any]]:
    """``(WHERE clause, params)`` for the audit list/export filters.

    Shared by :func:`list_audit_events` and :func:`iter_audit_events` so the
    list and the export can never drift apart. ``event_id`` narrows the result
    to one row (the list endpoint's ``id`` filter); its absence matches all.
    """
    conditions: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("id", event_id),
        ("target_type", target_type),
        ("target_id", target_id),
        ("outcome", outcome),
    ):
        if value is not None:
            conditions.append(f"{column} = ?")
            params.append(value)
    if actor:
        conditions.append("LOWER(actor) = LOWER(?)")
        params.append(actor)
    actions = [action] if isinstance(action, str) else list(action or [])
    if actions:
        conditions.append(f"action IN ({', '.join('?' * len(actions))})")
        params.extend(actions)
    if q:
        # Escape LIKE metacharacters — a literal "%" must not act as a wildcard.
        # ``details`` is searched in every serialization an old row may use; the
        # identity columns exactly as typed. Widened per #379: searching a
        # username, a job name or an action id must find the rows that show it.
        patterns = _audit_like_patterns(q)
        clauses = [
            f"{column} LIKE ? ESCAPE '\\'"
            for column in (*_AUDIT_Q_COLUMNS, "details")
            for _ in patterns
        ]
        conditions.append(f"({' OR '.join(clauses)})")
        params.extend(patterns * (len(_AUDIT_Q_COLUMNS) + 1))
    if date_from:
        conditions.append("created_at >= ?")
        params.append(date_from)
    if date_to:
        conditions.append("created_at <= ?")
        params.append(date_to)
    where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    return where, params


async def list_audit_events(
    *,
    actor: str | None = None,
    action: str | Sequence[str] | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    outcome: str | None = None,
    q: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    event_id: int | None = None,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """List audit events newest-first, with the total number of matches.

    Filters are pushed into SQL so ``offset``/``limit`` page over the
    filtered set. ``actor`` matches case-insensitively, ``action`` accepts one
    id or a list of ids, ``q`` is a substring search over ``actor``,
    ``target_id``, ``action`` and ``details``, and ``event_id`` selects exactly
    one event (no match is an empty list, never an error).

    Each event carries ``target_gone``: ``true`` when its target no longer
    exists, ``false`` when it does, and ``null`` for a target type that has no
    presence to check (transcript, logs, metadata, …).

    Each event carries ``target_job_id`` (the uuid of the job it refers to) and
    ``target_label`` (that job's user-facing name), both resolved here in one
    query for the page and never stored. A target that no longer exists
    additionally carries ``target_deleted_by``, ``target_deleted_at`` and
    ``target_delete_event_id`` — the newest audit row that recorded its removal,
    or all three ``None`` when the trail cannot say. Target types nothing in
    rootcoz removes (``transcript``, ``failure``, …) always get the three
    ``None``.
    Returns ``{"events": [...], "total": <int>}``.
    """
    where, params = _audit_filter_sql(
        actor=actor,
        action=action,
        target_type=target_type,
        target_id=target_id,
        outcome=outcome,
        q=q,
        date_from=date_from,
        date_to=date_to,
        event_id=event_id,
    )

    async with _connect_db() as db:
        cursor = await db.execute(f"SELECT COUNT(*) FROM audit_events{where}", params)
        total = (await cursor.fetchone())[0]
        cursor = await db.execute(
            f"SELECT {_AUDIT_COLUMNS}"
            f" FROM audit_events{where} ORDER BY created_at DESC, id DESC"
            " LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        rows = await cursor.fetchall()
        events = [_audit_event_row(row) for row in rows]
        refs = list(
            dict.fromkeys(
                ref for event in events if (ref := _audit_target_job_ref(event))
            )
        )
        resolved = await _audit_target_jobs(db, refs)
        keys = {
            key for event in events if (key := _audit_deletion_key(event)) is not None
        }
        present = await _audit_present_targets(db, keys, resolved)
        # Only a target that is gone needs its removal looked up.
        deletions = await _audit_target_deletions(
            db, [key for key in keys if key not in present]
        )
    for event in events:
        event["target_job_id"], event["target_label"] = _audit_resolved_target(
            event, resolved
        )
        (
            event["target_deleted_by"],
            event["target_deleted_at"],
            event["target_delete_event_id"],
        ) = _audit_resolved_deletion(event, present, deletions)
        key = _audit_deletion_key(event)
        event["target_gone"] = None if key is None else key not in present
    return {"events": events, "total": total}


async def iter_audit_events(
    *, batch_size: int = 500, **filters: Any
) -> AsyncIterator[list[dict[str, Any]]]:
    """Yield audit events in ascending id order, ``batch_size`` at a time.

    A full export must not be capped by the list endpoint's page size, so this
    walks every match in bounded memory. Keyset paging by id (not OFFSET)
    gives every row exactly one slot whatever else is written meanwhile: rows
    inserted during the walk get ids above the cursor, so they can never shift
    an already yielded row into a later batch and duplicate it.
    """
    where, params = _audit_filter_sql(**filters)
    last_id = 0
    while True:
        async with _connect_db() as db:
            cursor = await db.execute(
                f"SELECT {_AUDIT_COLUMNS} FROM audit_events"
                f"{where}{' AND' if where else ' WHERE'} id > ?"
                " ORDER BY id ASC LIMIT ?",
                [*params, last_id, batch_size],
            )
            rows = await cursor.fetchall()
        if not rows:
            return
        yield [_audit_export_event_row(row) for row in rows]
        if len(rows) < batch_size:
            return
        last_id = rows[-1]["id"]


async def verify_audit_chain(limit: int | None = None) -> dict[str, Any]:
    """Recompute the audit hash chain, newest ``limit`` events when given.

    Returns ``{checked, legacy, ok, first_broken_id, truncated,
    truncated_before_id}``: ``checked`` is how many chained rows were verified,
    ``legacy`` how many pre-chain rows (NULL hashes) were skipped — they are
    reported, never faked into the chain — and ``first_broken_id`` the oldest
    row whose stored ``prev_hash`` or ``entry_hash`` does not match the
    recomputation (``None`` when intact).

    ``truncated`` is not a break: retention pruning deletes the oldest rows, so
    the oldest surviving row links to a predecessor that no longer exists. That
    boundary is reported with ``truncated_before_id`` (the first surviving row)
    only when ``audit_chain_state`` records that exact cut (same id range, same
    hash); a prefix deleted any other way fails the trail at the oldest
    surviving row, and a mismatch inside the window always fails.

    A NULL ``entry_hash`` is legacy only *before* the first chained row: a row
    whose hash was cleared after the chain started is a break, not a jump back
    to the pre-chain era — otherwise clearing the newest row's hash would hide
    a tampered payload from this check.

    Each row is recomputed with its own ``hash_version`` (v1 = the original
    field list; v2 adds ``throttle_rescue``), so a trail written across the
    version bump verifies cleanly and a v1 row's hash is never rewritten.
    """
    sql = f"SELECT {_AUDIT_COLUMNS} FROM audit_events ORDER BY id DESC"
    params: tuple[Any, ...] = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (limit,)
    async with _connect_db() as db:
        cursor = await db.execute(sql, params)
        rows = [dict(row) for row in await cursor.fetchall()][::-1]
        prev_hash = _AUDIT_GENESIS_HASH
        truncated = False
        truncated_before_id: int | None = None
        # The legacy/chained boundary: everything above the oldest chained row
        # must carry a verifiable hash.
        cursor = await db.execute(
            "SELECT MIN(id) FROM audit_events WHERE entry_hash IS NOT NULL"
        )
        first_chained = await cursor.fetchone()
        first_chained_id = first_chained[0] if first_chained else None
        if rows:
            # The walk's first row links to a row before it: seed the walk with
            # that row's hash instead of calling a bounded view broken.
            cursor = await db.execute(
                "SELECT entry_hash FROM audit_events"
                " WHERE id < ? AND entry_hash IS NOT NULL ORDER BY id DESC LIMIT 1",
                (rows[0]["id"],),
            )
            seed = await cursor.fetchone()
            if seed:
                prev_hash = seed[0]
            elif rows[0]["prev_hash"] not in (None, _AUDIT_GENESIS_HASH):
                # Its predecessor is gone. Only the retention checkpoint makes
                # that legitimate: it names the last row pruned and its hash.
                # Anything else means the prefix was deleted outside the
                # retention job — leave the walk unseeded so the boundary is
                # reported as broken at the oldest surviving row.
                cursor = await db.execute(
                    "SELECT pruned_through_id, pruned_last_hash"
                    " FROM audit_chain_state WHERE id = 1"
                )
                checkpoint = await cursor.fetchone()
                if (
                    checkpoint
                    and checkpoint[0] < rows[0]["id"]
                    and checkpoint[1] == rows[0]["prev_hash"]
                ):
                    truncated = True
                    truncated_before_id = rows[0]["id"]
                    prev_hash = rows[0]["prev_hash"]

    checked = legacy = 0
    first_broken_id: int | None = None
    for row in rows:
        if row["entry_hash"] is None:
            if first_chained_id is not None and row["id"] > first_chained_id:
                # A cleared hash inside the chained era hides its payload.
                if first_broken_id is None:
                    first_broken_id = row["id"]
            else:
                legacy += 1
            continue
        if (
            row["prev_hash"] != prev_hash
            or row["entry_hash"] != _audit_entry_hash(row, prev_hash)
        ) and first_broken_id is None:
            first_broken_id = row["id"]
        prev_hash = row["entry_hash"]
        checked += 1
    return {
        "checked": checked,
        "legacy": legacy,
        "ok": first_broken_id is None,
        "first_broken_id": first_broken_id,
        "truncated": truncated,
        "truncated_before_id": truncated_before_id,
    }


async def distinct_audit_actions() -> list[dict[str, Any]]:
    """Every action id recorded so far with its event count and last timestamp."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT action, COUNT(*) AS count, MAX(created_at) AS last_seen"
            " FROM audit_events GROUP BY action ORDER BY action"
        )
        return [dict(row) for row in await cursor.fetchall()]


async def _prune_audit_rows(
    db: aiosqlite.Connection, where: str, params: tuple[Any, ...]
) -> int:
    """Delete the matching rows and advance the retention checkpoint.

    The checkpoint records the highest deleted id and its ``entry_hash``, i.e.
    exactly the link the oldest survivor still points to. It only moves
    forward, so a later prune of an older window cannot rewind it.
    """
    cursor = await db.execute(
        "SELECT id, entry_hash FROM audit_events"
        f" WHERE {where} ORDER BY id DESC LIMIT 1",
        params,
    )
    last = await cursor.fetchone()
    cursor = await db.execute(f"DELETE FROM audit_events WHERE {where}", params)
    deleted = int(cursor.rowcount or 0)
    if last is not None and last[1] is not None:
        await db.execute(
            "INSERT INTO audit_chain_state (id, pruned_through_id, pruned_last_hash)"
            " VALUES (1, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET"
            " pruned_through_id = excluded.pruned_through_id,"
            " pruned_last_hash = excluded.pruned_last_hash"
            " WHERE excluded.pruned_through_id > audit_chain_state.pruned_through_id",
            (last[0], last[1]),
        )
    await db.commit()
    return deleted


async def prune_audit_events(cutoff: str) -> int:
    """Delete audit events created before *cutoff*; return how many were deleted."""
    async with _connect_db() as db:
        return await _prune_audit_rows(db, "created_at < ?", (cutoff,))


async def enforce_audit_row_cap(max_rows: int) -> int:
    """Delete the oldest audit events beyond *max_rows*; return how many.

    The newest ``max_rows`` events are always kept, so the trail never loses
    its most recent evidence to the size ceiling. ``0`` disables the cap.
    """
    if max_rows <= 0:
        return 0
    async with _connect_db() as db:
        return await _prune_audit_rows(
            db,
            "id NOT IN ("
            " SELECT id FROM audit_events ORDER BY created_at DESC, id DESC LIMIT ?)",
            (max_rows,),
        )


_DB_BACKUP_HISTORY_MAX_ROWS = 50


def _empty_db_backup_state() -> dict[str, Any]:
    return {
        "installation_id": None,
        "next_run_at": None,
        "schedule_signature": None,
        "last_run_at": None,
        "last_scheduled_run_at": None,
        "last_success_at": None,
        "last_status": None,
        "last_trigger": None,
        "last_destination": None,
        "last_filename": None,
        "last_size_bytes": None,
        "last_sha256": None,
        "last_duration_seconds": None,
        "last_error": None,
        "last_error_reason": None,
        "consecutive_failures": 0,
        "total_failures": 0,
        "stored_count": None,
        "stored_bytes": None,
        "alert_firing": False,
    }


async def ensure_db_backup_installation_id() -> str:
    """Return this database's persistent backup installation ID, creating it once."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT installation_id FROM db_backup_state WHERE id = 1"
        )
        row = await cursor.fetchone()
        if row is not None and row[0]:
            return str(row[0])
        new_id = str(uuid.uuid4())
        await db.execute(
            """
            INSERT INTO db_backup_state (id, installation_id)
            VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET
                installation_id = COALESCE(db_backup_state.installation_id, excluded.installation_id)
            """,
            (new_id,),
        )
        await db.commit()
        cursor = await db.execute(
            "SELECT installation_id FROM db_backup_state WHERE id = 1"
        )
        final_row = await cursor.fetchone()
        return str(final_row[0]) if final_row and final_row[0] else new_id


async def set_db_backup_next_run(
    *, next_run_at: str | None, schedule_signature: str | None
) -> None:
    """Persist the armed next scheduled backup timestamp and schedule signature."""
    async with _connect_db() as db:
        await db.execute(
            """
            INSERT INTO db_backup_state (id, next_run_at, schedule_signature)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                next_run_at = excluded.next_run_at,
                schedule_signature = excluded.schedule_signature
            """,
            (next_run_at, schedule_signature),
        )
        await db.commit()


async def get_db_backup_state() -> dict[str, Any]:
    """Return the persisted singleton scheduled DB backup state row."""
    async with _connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT installation_id, next_run_at, schedule_signature,
                   last_run_at, last_scheduled_run_at, last_success_at,
                   last_status, last_trigger, last_destination,
                   last_filename, last_size_bytes, last_sha256,
                   last_duration_seconds, last_error, last_error_reason,
                   consecutive_failures, total_failures,
                   stored_count, stored_bytes, alert_firing
            FROM db_backup_state
            WHERE id = 1
            """
        )
        row = await cursor.fetchone()
    if row is None:
        return _empty_db_backup_state()
    data = dict(row)
    data["alert_firing"] = bool(data.get("alert_firing"))
    return data


async def record_db_backup_run(
    *,
    trigger: str,
    destination: str,
    status: str,
    started_at: str,
    finished_at: str,
    duration_seconds: float,
    filename: str | None = None,
    size_bytes: int | None = None,
    sha256: str | None = None,
    pruned_count: int = 0,
    error: str | None = None,
    error_reason: str | None = None,
    stored_count: int | None = None,
    stored_bytes: int | None = None,
    alert_firing: bool | None = None,
    next_run_at: str | None = None,
    schedule_signature: str | None = None,
) -> dict[str, Any]:
    """Persist one backup run and atomically update the singleton backup state."""
    async with _connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM db_backup_state WHERE id = 1")
        existing_row = await cursor.fetchone()
        prev = (
            dict(existing_row) if existing_row is not None else _empty_db_backup_state()
        )

        is_success = status == "success"
        last_scheduled_run_at = (
            finished_at if trigger == "scheduled" else prev.get("last_scheduled_run_at")
        )
        last_success_at = finished_at if is_success else prev.get("last_success_at")
        last_filename = filename if is_success else prev.get("last_filename")
        last_size_bytes = size_bytes if is_success else prev.get("last_size_bytes")
        last_sha256 = sha256 if is_success else prev.get("last_sha256")
        last_error = None if is_success else error
        last_error_reason = None if is_success else error_reason
        consecutive_failures = (
            0 if is_success else int(prev.get("consecutive_failures") or 0) + 1
        )
        total_failures = int(prev.get("total_failures") or 0) + (0 if is_success else 1)
        next_stored_count = (
            stored_count if stored_count is not None else prev.get("stored_count")
        )
        next_stored_bytes = (
            stored_bytes if stored_bytes is not None else prev.get("stored_bytes")
        )
        next_alert_firing = (
            int(bool(alert_firing))
            if alert_firing is not None
            else int(bool(prev.get("alert_firing")))
        )
        persisted_next_run = (
            next_run_at if schedule_signature is not None else prev.get("next_run_at")
        )
        persisted_sig = (
            schedule_signature
            if schedule_signature is not None
            else prev.get("schedule_signature")
        )

        await db.execute(
            """
            INSERT INTO db_backup_state (
                id, next_run_at, schedule_signature,
                last_run_at, last_scheduled_run_at, last_success_at,
                last_status, last_trigger, last_destination,
                last_filename, last_size_bytes, last_sha256,
                last_duration_seconds, last_error, last_error_reason,
                consecutive_failures, total_failures,
                stored_count, stored_bytes, alert_firing
            ) VALUES (
                1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT(id) DO UPDATE SET
                next_run_at = excluded.next_run_at,
                schedule_signature = excluded.schedule_signature,
                last_run_at = excluded.last_run_at,
                last_scheduled_run_at = excluded.last_scheduled_run_at,
                last_success_at = excluded.last_success_at,
                last_status = excluded.last_status,
                last_trigger = excluded.last_trigger,
                last_destination = excluded.last_destination,
                last_filename = excluded.last_filename,
                last_size_bytes = excluded.last_size_bytes,
                last_sha256 = excluded.last_sha256,
                last_duration_seconds = excluded.last_duration_seconds,
                last_error = excluded.last_error,
                last_error_reason = excluded.last_error_reason,
                consecutive_failures = excluded.consecutive_failures,
                total_failures = excluded.total_failures,
                stored_count = excluded.stored_count,
                stored_bytes = excluded.stored_bytes,
                alert_firing = excluded.alert_firing
            """,
            (
                persisted_next_run,
                persisted_sig,
                finished_at,
                last_scheduled_run_at,
                last_success_at,
                status,
                trigger,
                destination,
                last_filename,
                last_size_bytes,
                last_sha256,
                round(float(duration_seconds), 3),
                last_error,
                last_error_reason,
                consecutive_failures,
                total_failures,
                next_stored_count,
                next_stored_bytes,
                next_alert_firing,
            ),
        )
        await db.execute(
            """
            INSERT INTO db_backup_runs (
                trigger, destination, status, started_at, finished_at,
                duration_seconds, filename, size_bytes, pruned_count,
                error, error_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trigger,
                destination,
                status,
                started_at,
                finished_at,
                round(float(duration_seconds), 3),
                filename,
                size_bytes,
                int(pruned_count),
                error,
                error_reason,
            ),
        )
        await db.execute(
            """
            DELETE FROM db_backup_runs
            WHERE id NOT IN (
                SELECT id FROM db_backup_runs
                ORDER BY started_at DESC, id DESC
                LIMIT ?
            )
            """,
            (_DB_BACKUP_HISTORY_MAX_ROWS,),
        )
        await db.commit()
    return await get_db_backup_state()


async def update_db_backup_storage_stats(
    *, stored_count: int, stored_bytes: int
) -> None:
    """Update cached stored backup count and byte total in ``db_backup_state``."""
    async with _connect_db() as db:
        await db.execute(
            """
            INSERT INTO db_backup_state (id, stored_count, stored_bytes)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                stored_count = excluded.stored_count,
                stored_bytes = excluded.stored_bytes
            """,
            (int(stored_count), int(stored_bytes)),
        )
        await db.commit()


async def list_db_backup_runs(limit: int = 20) -> list[dict[str, Any]]:
    """Return recent scheduled and manual backup runs newest-first."""
    bounded = max(1, min(int(limit), _DB_BACKUP_HISTORY_MAX_ROWS))
    async with _connect_db() as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT id, trigger, destination, status, started_at, finished_at,
                   duration_seconds, filename, size_bytes, pruned_count,
                   error, error_reason
            FROM db_backup_runs
            ORDER BY started_at DESC, id DESC
            LIMIT ?
            """,
            (bounded,),
        )
        rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def list_admin_usernames() -> list[str]:
    """Return active admin usernames (plus bootstrap 'admin') for admin notifications."""
    async with _connect_db() as db:
        cursor = await db.execute(
            """
            SELECT username FROM users
            WHERE role = 'admin' AND status = 'active' AND disabled_at IS NULL
            ORDER BY username ASC
            """
        )
        rows = await cursor.fetchall()
    usernames = [row[0] for row in rows if row and row[0]]
    if "admin" not in usernames:
        usernames.append("admin")
    return usernames


def _row_to_db_custom_action(row: aiosqlite.Row) -> dict[str, Any]:
    """Decode one ``custom_actions`` row into a dict with decrypted secret."""
    secret_enc = row["secret_enc"] or ""
    secret = decrypt_value(secret_enc)
    config = json.loads(row["config_json"])
    return {
        "id": row["id"],
        "config": config if isinstance(config, dict) else {},
        "secret": secret,
        "has_secret": bool(secret_enc),
        "created_by": row["created_by"],
        "updated_by": row["updated_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


async def list_db_custom_actions() -> list[dict[str, Any]]:
    """Return all admin DB-backed custom HTTP actions ordered by creation time."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT id, config_json, secret_enc, created_by, updated_by, "
            "created_at, updated_at FROM custom_actions "
            "ORDER BY created_at ASC, id ASC"
        )
        rows = await cursor.fetchall()
    return [_row_to_db_custom_action(row) for row in rows]


async def get_db_custom_action(action_id: str) -> dict[str, Any] | None:
    """Return one admin DB-backed custom HTTP action by ID, or None if missing."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT id, config_json, secret_enc, created_by, updated_by, "
            "created_at, updated_at FROM custom_actions WHERE id = ?",
            (action_id,),
        )
        row = await cursor.fetchone()
    return _row_to_db_custom_action(row) if row is not None else None


async def upsert_db_custom_action(
    action_id: str,
    config: dict[str, Any],
    *,
    secret: str | None = None,
    actor: str = "",
) -> dict[str, Any]:
    """Create or update an admin DB-backed custom HTTP action.

    When *secret* is ``None``, any existing encrypted secret is preserved.
    Passing ``""`` clears the stored secret.
    """
    config_json = json.dumps(config)
    async with _connect_db() as db:
        if secret is None:
            cursor = await db.execute(
                """
                INSERT INTO custom_actions (id, config_json, secret_enc, created_by, updated_by)
                VALUES (?, ?, '', ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    config_json = excluded.config_json,
                    updated_by = excluded.updated_by,
                    updated_at = datetime('now')
                RETURNING id, config_json, secret_enc, created_by, updated_by, created_at, updated_at
                """,
                (action_id, config_json, actor, actor),
            )
        else:
            secret_enc = encrypt_value(secret) if secret else ""
            cursor = await db.execute(
                """
                INSERT INTO custom_actions (id, config_json, secret_enc, created_by, updated_by)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    config_json = excluded.config_json,
                    secret_enc = excluded.secret_enc,
                    updated_by = excluded.updated_by,
                    updated_at = datetime('now')
                RETURNING id, config_json, secret_enc, created_by, updated_by, created_at, updated_at
                """,
                (action_id, config_json, secret_enc, actor, actor),
            )
        row = await cursor.fetchone()
        await db.commit()
    assert row is not None  # INSERT ... RETURNING always yields the row
    return _row_to_db_custom_action(row)


async def delete_db_custom_action(action_id: str) -> bool:
    """Delete an admin DB-backed custom HTTP action. Returns True if deleted."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "DELETE FROM custom_actions WHERE id = ?",
            (action_id,),
        )
        await db.commit()
        return cursor.rowcount > 0


def _row_to_custom_action_link(row: aiosqlite.Row, safe_url: str) -> dict[str, Any]:
    """Build the public link dict for a ``custom_action_links`` row."""
    return {
        "id": row["id"],
        "action_id": row["action_id"],
        "action_label": row["action_label"],
        "label": row["label"],
        "url": safe_url,
        "created_by": row["created_by"],
        "created_at": row["created_at"],
    }


async def add_custom_action_links(
    job_id: str,
    *,
    action_id: str,
    action_label: str,
    scope: str,
    links: list[dict[str, str]],
    created_by: str,
    test_name: str = "",
    child_job_name: str = "",
    child_build_number: int = 0,
) -> list[dict[str, Any]]:
    """Insert or update attached custom action links for a job or failure."""
    prepared: list[tuple[str, str]] = []
    for item in links:
        safe_url = sanitize_http_href(str(item.get("url") or ""))
        if not safe_url:
            continue
        label = str(item.get("label") or "").strip() or action_label or safe_url
        prepared.append((label, safe_url))
    if not prepared:
        return []

    saved_by_id: dict[int, dict[str, Any]] = {}
    async with _connect_db() as db:
        for label, safe_url in prepared:
            cursor = await db.execute(
                """
                INSERT INTO custom_action_links (
                    job_id, action_id, action_label, scope,
                    test_name, child_job_name, child_build_number,
                    label, url, created_by
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id, scope, test_name, child_job_name, child_build_number, action_id, url)
                DO UPDATE SET
                    label = excluded.label,
                    action_label = excluded.action_label,
                    created_by = excluded.created_by,
                    created_at = datetime('now')
                RETURNING id, action_id, action_label, label, url, created_by, created_at
                """,
                (
                    job_id,
                    action_id,
                    action_label,
                    scope,
                    test_name,
                    child_job_name,
                    child_build_number,
                    label,
                    safe_url,
                    created_by,
                ),
            )
            row = await cursor.fetchone()
            if row is not None:
                saved_by_id[int(row["id"])] = _row_to_custom_action_link(row, safe_url)
        await db.commit()
    return list(saved_by_id.values())


async def get_custom_action_links_for_job(job_id: str) -> dict[str, Any]:
    """Return attached custom action links for *job_id*, split into job and failures."""
    async with _connect_db() as db:
        cursor = await db.execute(
            "SELECT id, action_id, action_label, scope, test_name, "
            "child_job_name, child_build_number, label, url, created_by, created_at "
            "FROM custom_action_links WHERE job_id = ? "
            "ORDER BY created_at ASC, id ASC",
            (job_id,),
        )
        rows = await cursor.fetchall()

    job_links: list[dict[str, Any]] = []
    failure_links: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        safe_url = sanitize_http_href(row["url"])
        if not safe_url:
            continue
        link = _row_to_custom_action_link(row, safe_url)
        if row["scope"] == "job":
            job_links.append(link)
        else:
            key = _tracked_in_key(
                row["test_name"],
                row["child_job_name"],
                row["child_build_number"],
            )
            failure_links.setdefault(key, []).append(link)
    return {"job": job_links, "failures": failure_links}


# Re-export SSO persistence boundary from ``rootcoz.sso_store`` after this
# module has defined all DB helpers (avoids partial-import cycles).
from rootcoz.sso_store import (  # noqa: F401
    _LIVE_ROW,
    SSO_TICKET_TTL_SECONDS,
    AccountIneligibleError,
    AccountNotFoundError,
    BootstrapAdminLinkError,
    DeviceCodeCapacityError,
    DeviceCodeExchangeResult,
    EligibilityCheck,
    IdentityConflictError,
    IdentityStorageError,
    TicketExpiredError,
    UsernameTakenError,
    _normalize_user_code,
    _scrub_claims,
    _validate_identity_subject,
    _validate_sso_provider,
    add_user_identity,
    authorize_device_code,
    consume_sso_ticket,
    count_live_device_codes,
    create_device_code,
    create_sso_ticket,
    create_user_with_identity,
    delete_orphan_identity,
    exchange_device_code_for_session,
    get_device_code,
    get_device_code_by_user_code,
    get_user_identity,
    list_identities_for_users,
    list_user_identities,
    peek_sso_ticket,
    purge_expired_device_codes,
    purge_expired_sso_tickets,
    record_device_code_poll,
    redeem_device_code,
    release_device_code,
    sso_ticket_binding_hash,
    unlink_user_identity,
)
