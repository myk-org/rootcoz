"""Admin-only Support Chat engine (#752).

Provides:
- Dedicated per-turn ephemeral tool token registry (never ``is_ai_session=True``).
- Dedicated empty isolated ``cwd`` under the data directory.
- Strict path-jailed repository inspection helpers (``docs-site``, ``docs``,
  ``src/rootcoz``, ``frontend/src``) with zero regex ReDoS and
  symlink/dotfile/traversal defense.
- Version-exact generated ``/guide/`` docs access (``docs-site/llms.txt``,
  ``docs-site/llms-full.txt``, ``docs-site/search-index.json`` from
  ``ROOTCOZ_DOCS_SITE_DIR`` or ``/usr/share/rootcoz/docs-site``, falling back
  to ``docs/*.md`` outside a container).
- Sanitized server settings serialization (sensitive keys expose only
  ``sensitive: true`` + ``is_set: bool`` and ``GREENWAVE_CREDENTIAL_PATH_SETTINGS``
  (Greenwave credential/TLS file-path settings) expose only ``is_set: bool``,
  never values or masked dots).
- Custom HTTP tool declarations, system prompt builder, and AI invocation with
  explicit ``builtin_tools=()`` (``tools=[]``).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import secrets
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rootcoz import get_child_logger, settings_registry, storage
from rootcoz.engine import chat as chat_engine
from rootcoz.url_utils import strip_url_userinfo, strip_url_userinfo_in_text

logger = get_child_logger(__name__)

SUPPORT_TOOL_TOKEN_HEADER = "X-Rootcoz-Support-Token"
DOCS_SITE_ENV_VAR = "ROOTCOZ_DOCS_SITE_DIR"
_DEFAULT_CONTAINER_DOCS_SITE_DIR = Path("/usr/share/rootcoz/docs-site")
_DOCS_SITE_ROOT_KEY = "docs-site"
_DOCS_SITE_ALLOWED_FILES = frozenset({"llms.txt", "llms-full.txt", "search-index.json"})

# Strict path-jail allowlist: relative root -> (allowed suffixes, allowed exact names)
_ALLOWED_ROOTS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    _DOCS_SITE_ROOT_KEY: (frozenset(), _DOCS_SITE_ALLOWED_FILES),
    "docs": (frozenset({".md"}), frozenset({"nav.json"})),
    "src/rootcoz": (frozenset({".py", ".json", ".md"}), frozenset()),
    "frontend/src": (frozenset({".ts", ".tsx", ".css", ".json"}), frozenset()),
}

_MAX_LIST_LIMIT = 500
_MAX_SEARCH_QUERY_LEN = 200
_MAX_SEARCH_RESULTS = 50
_MAX_FILE_BYTES = 1_048_576  # 1 MB for source/markdown files
_MAX_DOCS_SITE_FILE_BYTES = (
    10_485_760  # 10 MB for compiled llms-full.txt / search-index.json
)
_MAX_READ_LINES = 400
_MAX_READ_BYTES = 65_536  # 64 KB
_MAX_MATCH_LINE_CHARS = 300


# ---------------------------------------------------------------------------
# Session-bound tool token registry with per-turn active lease
# (never uses AI-analysis sessions, never logs tokens, never works outside turns)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SupportToolTurnContext:
    """Server-side authorization context bound to one active Support Chat turn."""

    username: str
    session_version: str
    assistant_msg_id: int | None
    allow_writes: bool


@dataclass(slots=True)
class _SupportSessionTokenRecord:
    """In-memory session-scoped Support Chat tool token with per-turn lease."""

    token: str
    username: str
    allow_writes: bool
    session_id: str | None = None
    active_turn: SupportToolTurnContext | None = None
    needs_history_replay: bool = True


_SUPPORT_TOOL_TURNS: dict[str, SupportToolTurnContext] = {}
_SUPPORT_SESSION_TOKENS: dict[str, _SupportSessionTokenRecord] = {}
_SUPPORT_PENDING_SESSION_TOKENS: dict[str, _SupportSessionTokenRecord] = {}
_SUPPORT_TOOL_LOCK = threading.Lock()


def snapshot_value_hash(raw_value: Any) -> str:
    """Return a SHA-256 hex digest of an unscrubbed setting value for drift checks."""
    text = "" if raw_value is None else str(raw_value)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def has_embedded_url_userinfo(raw_value: Any) -> bool:
    """Return True when *raw_value* contains embedded URL userinfo credentials."""
    if raw_value is None:
        return False
    text = str(raw_value)
    if "://" not in text:
        return False
    return strip_url_userinfo_in_text(text) != text or strip_url_userinfo(text) != text


def has_url_secret_components(key: str, raw_value: Any) -> bool:
    """Return True when *raw_value* has URL userinfo, query string, or fragment.

    Any of those URL components can carry secret tokens (e.g. ``user:pass@``,
    ``?token=...``, ``#access_token=...``), so Support Chat proposals refuse
    setting or resetting such values and direct admins to Server Settings.
    """
    if raw_value is None:
        return False
    text = str(raw_value)
    if not text:
        return False
    if has_embedded_url_userinfo(text):
        return True
    sanitized = settings_registry.sanitize_export_value(key, text)
    return sanitized is None or sanitized != text


def session_needs_history_replay(session_id: str | None) -> bool:
    """Return True when a freshly created Support Chat session has not replayed history yet."""
    if not session_id:
        return False
    with _SUPPORT_TOOL_LOCK:
        rec = _SUPPORT_SESSION_TOKENS.get(session_id)
        return bool(rec.needs_history_replay) if rec is not None else False


def mark_support_session_history_replayed(session_id: str | None) -> None:
    """Mark *session_id* as having received conversation history on its first turn."""
    if not session_id:
        return
    with _SUPPORT_TOOL_LOCK:
        rec = _SUPPORT_SESSION_TOKENS.get(session_id)
        if rec is not None:
            rec.needs_history_replay = False


def mint_support_session_token(*, username: str, allow_writes: bool) -> str:
    """Mint an unarmed session-scoped tool token prior to sidecar session creation."""
    norm_user = username.strip().lower()
    token = secrets.token_urlsafe(32)
    rec = _SupportSessionTokenRecord(
        token=token,
        username=norm_user,
        allow_writes=bool(allow_writes),
    )
    with _SUPPORT_TOOL_LOCK:
        _SUPPORT_PENDING_SESSION_TOKENS[token] = rec
    logger.debug(
        "Support chat: minted session tool token for user=%s allow_writes=%s",
        norm_user,
        allow_writes,
    )
    return token


def bind_support_session_token(token: str, session_id: str) -> None:
    """Bind a freshly minted session tool token to its persisted sidecar *session_id*."""
    with _SUPPORT_TOOL_LOCK:
        rec = _SUPPORT_PENDING_SESSION_TOKENS.pop(token, None)
        if rec is None:
            return
        rec.session_id = session_id
        _SUPPORT_SESSION_TOKENS[session_id] = rec


def discard_support_session_token(token: str | None) -> None:
    """Discard an unbound pending session token if sidecar session creation failed."""
    if not token:
        return
    with _SUPPORT_TOOL_LOCK:
        _SUPPORT_PENDING_SESSION_TOKENS.pop(token, None)


def has_support_session_token(session_id: str | None) -> bool:
    """Return True when *session_id* has an active in-memory Support Chat tool token."""
    if not session_id:
        return False
    with _SUPPORT_TOOL_LOCK:
        return session_id in _SUPPORT_SESSION_TOKENS


def get_support_session_token(session_id: str | None) -> str | None:
    """Return the bound tool token for *session_id*, or None if missing."""
    if not session_id:
        return None
    with _SUPPORT_TOOL_LOCK:
        rec = _SUPPORT_SESSION_TOKENS.get(session_id)
        return rec.token if rec is not None else None


def rebind_support_session_token(
    old_session_id: str | None, new_session_id: str
) -> None:
    """Move a bound session token record from *old_session_id* to *new_session_id*."""
    if not old_session_id or not new_session_id or old_session_id == new_session_id:
        return
    with _SUPPORT_TOOL_LOCK:
        rec = _SUPPORT_SESSION_TOKENS.pop(old_session_id, None)
        if rec is None:
            return
        rec.session_id = new_session_id
        _SUPPORT_SESSION_TOKENS[new_session_id] = rec


def arm_support_tool_turn(
    session_id: str,
    *,
    username: str,
    session_version: str,
    assistant_msg_id: int | None,
    allow_writes: bool,
) -> bool:
    """Activate the per-turn tool lease for *session_id*. Returns False if unbound."""
    norm_user = username.strip().lower()
    ctx = SupportToolTurnContext(
        username=norm_user,
        session_version=session_version,
        assistant_msg_id=assistant_msg_id,
        allow_writes=bool(allow_writes),
    )
    with _SUPPORT_TOOL_LOCK:
        rec = _SUPPORT_SESSION_TOKENS.get(session_id)
        if rec is None or rec.username != norm_user:
            return False
        rec.allow_writes = bool(allow_writes)
        rec.active_turn = ctx
    logger.debug(
        "Support chat: armed turn lease for user=%s msg=%s allow_writes=%s",
        norm_user,
        assistant_msg_id,
        allow_writes,
    )
    return True


def disarm_support_tool_turn(session_id: str | None) -> bool:
    """Deactivate the per-turn tool lease for *session_id* while keeping session binding."""
    if not session_id:
        return False
    with _SUPPORT_TOOL_LOCK:
        rec = _SUPPORT_SESSION_TOKENS.get(session_id)
        if rec is None or rec.active_turn is None:
            return False
        rec.active_turn = None
    return True


def disarm_support_tool_turns_for_user(username: str) -> int:
    """Immediately disarm all active Support Chat turn leases for *username* (e.g. abort)."""
    norm_user = username.strip().lower()
    if not norm_user:
        return 0
    disarmed = 0
    with _SUPPORT_TOOL_LOCK:
        for rec in _SUPPORT_SESSION_TOKENS.values():
            if rec.username == norm_user and rec.active_turn is not None:
                rec.active_turn = None
                disarmed += 1
        to_delete = [
            tok for tok, ctx in _SUPPORT_TOOL_TURNS.items() if ctx.username == norm_user
        ]
        for tok in to_delete:
            _SUPPORT_TOOL_TURNS.pop(tok, None)
            disarmed += 1
    return disarmed


def revoke_support_session_token(session_id: str | None) -> bool:
    """Remove the bound token and any active lease for one superseded *session_id*."""
    if not session_id:
        return False
    with _SUPPORT_TOOL_LOCK:
        return _SUPPORT_SESSION_TOKENS.pop(session_id, None) is not None


def mint_support_tool_token(
    *,
    username: str,
    session_version: str,
    assistant_msg_id: int | None,
    allow_writes: bool,
) -> str:
    """Mint a standalone active per-turn token bound to one Support Chat turn."""
    norm_user = username.strip().lower()
    token = secrets.token_urlsafe(32)
    ctx = SupportToolTurnContext(
        username=norm_user,
        session_version=session_version,
        assistant_msg_id=assistant_msg_id,
        allow_writes=bool(allow_writes),
    )
    with _SUPPORT_TOOL_LOCK:
        _SUPPORT_TOOL_TURNS[token] = ctx
    logger.debug(
        "Support chat: minted tool token for user=%s msg=%s allow_writes=%s",
        norm_user,
        assistant_msg_id,
        allow_writes,
    )
    return token


def resolve_support_tool_token(token: str | None) -> SupportToolTurnContext | None:
    """Resolve an armed Support Chat turn token, or None if invalid/disarmed/revoked."""
    if not token or not isinstance(token, str):
        return None
    candidate = token.strip()
    if not candidate:
        return None
    with _SUPPORT_TOOL_LOCK:
        for stored_token, ctx in _SUPPORT_TOOL_TURNS.items():
            if hmac.compare_digest(stored_token, candidate):
                return ctx
        for rec in _SUPPORT_SESSION_TOKENS.values():
            if hmac.compare_digest(rec.token, candidate):
                return rec.active_turn
    return None


def revoke_support_tool_token(token: str | None) -> bool:
    """Revoke one active Support Chat turn or session token."""
    if not token:
        return False
    removed = False
    with _SUPPORT_TOOL_LOCK:
        if _SUPPORT_TOOL_TURNS.pop(token, None) is not None:
            removed = True
        if _SUPPORT_PENDING_SESSION_TOKENS.pop(token, None) is not None:
            removed = True
        for sid, rec in list(_SUPPORT_SESSION_TOKENS.items()):
            if hmac.compare_digest(rec.token, token):
                _SUPPORT_SESSION_TOKENS.pop(sid, None)
                removed = True
    if removed:
        logger.debug("Support chat: revoked tool token")
    return removed


def revoke_support_tool_tokens_for_user(username: str) -> int:
    """Revoke every Support Chat session/turn token belonging to *username*."""
    norm_user = username.strip().lower()
    if not norm_user:
        return 0
    removed = 0
    with _SUPPORT_TOOL_LOCK:
        to_delete = [
            tok for tok, ctx in _SUPPORT_TOOL_TURNS.items() if ctx.username == norm_user
        ]
        for tok in to_delete:
            _SUPPORT_TOOL_TURNS.pop(tok, None)
            removed += 1
        pending_del = [
            tok
            for tok, rec in _SUPPORT_PENDING_SESSION_TOKENS.items()
            if rec.username == norm_user
        ]
        for tok in pending_del:
            _SUPPORT_PENDING_SESSION_TOKENS.pop(tok, None)
            removed += 1
        session_del = [
            sid
            for sid, rec in _SUPPORT_SESSION_TOKENS.items()
            if rec.username == norm_user
        ]
        for sid in session_del:
            _SUPPORT_SESSION_TOKENS.pop(sid, None)
            removed += 1
    if removed:
        logger.info(
            "Support chat: revoked %d tool token(s) for user=%s",
            removed,
            norm_user,
        )
    return removed


def clear_all_support_tool_tokens() -> None:
    """Clear all in-memory Support Chat tokens (test isolation helper)."""
    with _SUPPORT_TOOL_LOCK:
        _SUPPORT_TOOL_TURNS.clear()
        _SUPPORT_SESSION_TOKENS.clear()
        _SUPPORT_PENDING_SESSION_TOKENS.clear()


# ---------------------------------------------------------------------------
# Dedicated empty isolated cwd (<data>/support-chat-cwd)
# ---------------------------------------------------------------------------


def ensure_support_chat_cwd(data_dir: Path | None = None) -> Path:
    """Create and return the isolated empty cwd for Support Chat sessions.

    Never returns ``/app`` or ``/tmp`` directly, so ``pi-sidecar`` cannot
    discover repo files or ``.pi/`` extensions from the working directory.
    """
    base = (
        data_dir.resolve()
        if data_dir is not None
        else Path(storage.DB_PATH).resolve().parent
    )
    cwd = base / "support-chat-cwd"
    cwd.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        cwd.chmod(0o700)
    return cwd


# ---------------------------------------------------------------------------
# Strict path-jailed repository inspection helpers
# ---------------------------------------------------------------------------


def resolve_repo_root(repo_root: Path | None = None) -> Path:
    """Resolve the repository root holding ``docs/``, ``src/rootcoz/``, ``frontend/src/``."""
    if repo_root is not None:
        return repo_root.resolve()
    local_root = Path(__file__).resolve().parents[3]
    if (local_root / "docs").is_dir() or (local_root / "src" / "rootcoz").is_dir():
        return local_root
    container_root = Path("/app")
    if (container_root / "docs").is_dir() or (
        container_root / "src" / "rootcoz"
    ).is_dir():
        return container_root
    return local_root


def resolve_docs_site_dir(
    docs_site_dir: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> Path | None:
    """Resolve the generated ``/guide/`` docs directory (Issue #753), if present.

    Precedence:
    1. Explicit *docs_site_dir* argument.
    2. ``ROOTCOZ_DOCS_SITE_DIR`` environment variable.
    3. ``<repo_root>/docs-site`` when *repo_root* is provided (or resolved repo root).
    4. ``/usr/share/rootcoz/docs-site`` in container deployments (only when *repo_root* is omitted).

    Returns ``None`` when no generated docs directory is present so callers
    gracefully fall back to ``docs/*.md``.
    """
    if docs_site_dir is not None:
        return docs_site_dir
    env_dir = os.environ.get(DOCS_SITE_ENV_VAR, "").strip()
    if env_dir:
        return Path(env_dir)
    if repo_root is not None:
        candidate = repo_root / _DOCS_SITE_ROOT_KEY
        if candidate.is_symlink() or candidate.is_dir():
            return candidate
        return None
    local_candidate = resolve_repo_root() / _DOCS_SITE_ROOT_KEY
    if local_candidate.is_symlink() or local_candidate.is_dir():
        return local_candidate
    if (
        _DEFAULT_CONTAINER_DOCS_SITE_DIR.is_symlink()
        or _DEFAULT_CONTAINER_DOCS_SITE_DIR.is_dir()
    ):
        return _DEFAULT_CONTAINER_DOCS_SITE_DIR
    return None


def has_generated_docs_site(
    docs_site_dir: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> bool:
    """Return True when generated ``docs-site/llms.txt`` is readable inside the jail."""
    resolved_dir = resolve_docs_site_dir(docs_site_dir, repo_root=repo_root)
    if resolved_dir is None or resolved_dir.is_symlink() or not resolved_dir.is_dir():
        return False
    allowed_root = resolved_dir.resolve()
    llms_txt = resolved_dir / "llms.txt"
    if llms_txt.is_symlink() or not llms_txt.is_file():
        return False
    try:
        return llms_txt.resolve().is_relative_to(allowed_root)
    except OSError:
        return False


def _max_bytes_for_root(root_key: str) -> int:
    """Return the maximum readable file size in bytes for *root_key*."""
    if root_key == _DOCS_SITE_ROOT_KEY:
        return _MAX_DOCS_SITE_FILE_BYTES
    return _MAX_FILE_BYTES


def _validate_rel_segments(raw_path: str) -> list[str]:
    """Validate a relative POSIX path against traversal, absolute, NUL, and dotfiles."""
    if "\x00" in raw_path:
        raise ValueError("Path must not contain NUL bytes")
    if "\\" in raw_path:
        raise ValueError("Backslashes are not allowed in repository paths")
    cleaned = raw_path.strip()
    if not cleaned:
        return []
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise ValueError("Absolute paths are not allowed")
    parts = cleaned.rstrip("/").split("/")
    for part in parts:
        if not part or part in (".", "..") or part.startswith("."):
            raise ValueError(f"Forbidden path segment: {part!r}")
    return parts


def _match_allowed_root(parts: list[str]) -> tuple[str, list[str]]:
    """Return ``(allowed_root_key, sub_parts)`` or raise ValueError if disallowed."""
    if not parts:
        raise ValueError(
            "Path must start with docs-site, docs, src/rootcoz, or frontend/src"
        )
    joined = "/".join(parts)
    for root_key in _ALLOWED_ROOTS:
        if joined == root_key:
            return root_key, []
        if joined.startswith(root_key + "/"):
            root_len = len(root_key.split("/"))
            return root_key, parts[root_len:]
    raise ValueError(
        "Path is outside allowed repository roots "
        "(docs-site, docs, src/rootcoz, frontend/src)"
    )


def _is_allowed_file(root_key: str, filename: str) -> bool:
    """True when *filename* matches the suffix/name allowlist for *root_key*."""
    if not filename or filename.startswith("."):
        return False
    suffixes, exact_names = _ALLOWED_ROOTS[root_key]
    if filename in exact_names:
        return True
    return Path(filename).suffix.lower() in suffixes


def _resolve_docs_site_jailed_path(
    docs_dir: Path, sub_parts: list[str]
) -> tuple[Path, Path]:
    """Resolve a top-level file or directory inside *docs_dir* while rejecting symlinks/subdirs."""
    if docs_dir.is_symlink():
        raise ValueError("Symlinks are not allowed")
    allowed_root = docs_dir.resolve()
    if len(sub_parts) > 1:
        raise ValueError("Subdirectories are not allowed under docs-site")
    target = docs_dir
    for segment in sub_parts:
        target = target / segment
        if target.is_symlink():
            raise ValueError("Symlinks are not allowed")
    resolved = target.resolve()
    if not resolved.is_relative_to(allowed_root):
        raise ValueError("Resolved path escapes allowed docs-site root")
    return allowed_root, resolved


def _resolve_jailed_path(
    base_root: Path,
    root_key: str,
    sub_parts: list[str],
    *,
    docs_site_dir: Path | None = None,
) -> tuple[Path, Path]:
    """Resolve ``base_root / root_key / sub_parts`` (or ``docs-site``) while rejecting symlinks."""
    if root_key == _DOCS_SITE_ROOT_KEY:
        if docs_site_dir is None:
            raise FileNotFoundError("Generated docs-site directory is not available")
        return _resolve_docs_site_jailed_path(docs_site_dir, sub_parts)

    base_resolved = base_root.resolve()
    current = base_resolved
    for segment in root_key.split("/"):
        current = current / segment
        if current.is_symlink():
            raise ValueError("Symlinks are not allowed")
    allowed_root = current.resolve()
    if not allowed_root.is_relative_to(base_resolved):
        raise ValueError("Allowed root escapes repository root")

    target = current
    for segment in sub_parts:
        target = target / segment
        if target.is_symlink():
            raise ValueError("Symlinks are not allowed")
    resolved = target.resolve()
    if not resolved.is_relative_to(allowed_root):
        raise ValueError("Resolved path escapes allowed repository root")
    return allowed_root, resolved


def _iter_allowed_files(
    base_root: Path,
    prefix: str = "",
    *,
    docs_site_dir: Path | None = None,
) -> list[tuple[str, Path, Path]]:
    """Return sorted ``(rel_posix_path, allowed_root, resolved_path)`` entries."""
    parts = _validate_rel_segments(prefix) if prefix.strip() else []
    roots_to_scan: list[tuple[str, list[str]]] = []
    if not parts:
        roots_to_scan = [(rk, []) for rk in _ALLOWED_ROOTS]
    else:
        rk, sub = _match_allowed_root(parts)
        roots_to_scan = [(rk, sub)]

    entries: list[tuple[str, Path, Path]] = []
    for root_key, sub_parts in roots_to_scan:
        try:
            allowed_root, target = _resolve_jailed_path(
                base_root, root_key, sub_parts, docs_site_dir=docs_site_dir
            )
        except ValueError, FileNotFoundError:
            if parts:
                raise
            continue
        if not target.exists():
            if parts:
                raise FileNotFoundError(f"Path not found: {prefix}")
            continue
        if target.is_file():
            if not _is_allowed_file(root_key, target.name):
                raise ValueError(f"File type not allowed under {root_key}: {prefix}")
            rel = f"{root_key}/{'/'.join(sub_parts)}"
            entries.append((rel, allowed_root, target))
            continue
        if not target.is_dir():
            continue

        if root_key == _DOCS_SITE_ROOT_KEY:
            # Expose ONLY the exact top-level LLM/index artifacts — never HTML/assets/subdirs.
            for fname in sorted(_DOCS_SITE_ALLOWED_FILES):
                fpath = target / fname
                if fpath.is_symlink():
                    continue
                try:
                    fresolved = fpath.resolve()
                except OSError:
                    continue
                if not fresolved.is_file() or not fresolved.is_relative_to(
                    allowed_root
                ):
                    continue
                entries.append(
                    (f"{_DOCS_SITE_ROOT_KEY}/{fname}", allowed_root, fresolved)
                )
            continue

        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            dp = Path(dirpath)
            # Prune hidden directories and symlinks in place before descending.
            pruned: list[str] = []
            for dname in sorted(dirnames):
                if dname.startswith("."):
                    continue
                candidate_dir = dp / dname
                if candidate_dir.is_symlink():
                    continue
                try:
                    if not candidate_dir.resolve().is_relative_to(allowed_root):
                        continue
                except OSError:
                    continue
                pruned.append(dname)
            dirnames[:] = pruned

            for fname in sorted(filenames):
                if not _is_allowed_file(root_key, fname):
                    continue
                fpath = dp / fname
                if fpath.is_symlink():
                    continue
                try:
                    fresolved = fpath.resolve()
                except OSError:
                    continue
                if not fresolved.is_relative_to(allowed_root):
                    continue
                rel_sub = fresolved.relative_to(allowed_root).as_posix()
                entries.append((f"{root_key}/{rel_sub}", allowed_root, fresolved))

    entries.sort(key=lambda item: item[0])
    return entries


def list_repo_files(
    prefix: str = "",
    *,
    repo_root: Path | None = None,
    docs_site_dir: Path | None = None,
    limit: int = 200,
) -> dict[str, Any]:
    """List allowlisted files under ``docs-site``, ``docs``, ``src/rootcoz``, ``frontend/src``."""
    capped_limit = max(1, min(int(limit), _MAX_LIST_LIMIT))
    base_root = resolve_repo_root(repo_root)
    resolved_docs_site = resolve_docs_site_dir(docs_site_dir, repo_root=repo_root)
    entries = _iter_allowed_files(base_root, prefix, docs_site_dir=resolved_docs_site)
    files = [rel for rel, _, _ in entries[:capped_limit]]
    return {
        "files": files,
        "total": len(entries),
        "truncated": len(entries) > capped_limit,
    }


def search_repo(
    query: str,
    *,
    path: str = "",
    max_results: int = 30,
    repo_root: Path | None = None,
    docs_site_dir: Path | None = None,
) -> dict[str, Any]:
    """Literal case-insensitive substring search across allowlisted docs/repo files.

    Uses plain substring matching (never user-supplied regex) so search is
    immune to ReDoS.
    """
    cleaned_query = (query or "").strip()
    if not cleaned_query:
        raise ValueError("Search query must not be empty")
    if len(cleaned_query) > _MAX_SEARCH_QUERY_LEN:
        raise ValueError(
            f"Search query exceeds maximum length of {_MAX_SEARCH_QUERY_LEN} characters"
        )
    capped_results = max(1, min(int(max_results), _MAX_SEARCH_RESULTS))
    needle = cleaned_query.lower()
    base_root = resolve_repo_root(repo_root)
    resolved_docs_site = resolve_docs_site_dir(docs_site_dir, repo_root=repo_root)
    entries = _iter_allowed_files(base_root, path, docs_site_dir=resolved_docs_site)

    matches: list[dict[str, Any]] = []
    truncated = False
    for rel, _, resolved in entries:
        root_key = rel.split("/", 1)[0]
        max_bytes = _max_bytes_for_root(root_key)
        try:
            st = resolved.stat()
        except OSError:
            continue
        if st.st_size > max_bytes:
            continue
        try:
            raw_bytes = resolved.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw_bytes:
            continue
        text = raw_bytes.decode("utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if needle in line.lower():
                matches.append(
                    {
                        "path": rel,
                        "line": lineno,
                        "text": line[:_MAX_MATCH_LINE_CHARS],
                    }
                )
                if len(matches) >= capped_results:
                    truncated = True
                    break
        if truncated:
            break

    return {
        "query": cleaned_query,
        "matches": matches,
        "truncated": truncated,
    }


async def async_search_repo(
    query: str,
    *,
    path: str = "",
    max_results: int = 30,
    repo_root: Path | None = None,
    docs_site_dir: Path | None = None,
) -> dict[str, Any]:
    """Run :func:`search_repo` off the asyncio event loop."""
    return await asyncio.to_thread(
        search_repo,
        query,
        path=path,
        max_results=max_results,
        repo_root=repo_root,
        docs_site_dir=docs_site_dir,
    )


def read_repo_file(
    path: str,
    *,
    offset: int = 1,
    limit: int = 200,
    repo_root: Path | None = None,
    docs_site_dir: Path | None = None,
) -> dict[str, Any]:
    """Read a paginated slice of an allowlisted docs/repo file (<=400 lines, <=64 KB)."""
    parts = _validate_rel_segments(path)
    root_key, sub_parts = _match_allowed_root(parts)
    if not sub_parts:
        raise ValueError("Path must refer to a file, not a directory")
    if root_key == _DOCS_SITE_ROOT_KEY and len(sub_parts) != 1:
        raise ValueError("Subdirectories are not allowed under docs-site")
    if not _is_allowed_file(root_key, sub_parts[-1]):
        raise ValueError(f"File type not allowed under {root_key}: {path}")

    base_root = resolve_repo_root(repo_root)
    resolved_docs_site = resolve_docs_site_dir(docs_site_dir, repo_root=repo_root)
    _allowed_root, resolved = _resolve_jailed_path(
        base_root, root_key, sub_parts, docs_site_dir=resolved_docs_site
    )
    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    max_bytes = _max_bytes_for_root(root_key)
    if resolved.stat().st_size > max_bytes:
        raise ValueError(f"File exceeds maximum readable size ({max_bytes} bytes)")

    raw_bytes = resolved.read_bytes()
    if b"\x00" in raw_bytes:
        raise ValueError("Binary files cannot be read")
    lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    total_lines = len(lines)

    start_line = max(1, int(offset))
    capped_limit = max(1, min(int(limit), _MAX_READ_LINES))
    end_idx = min(total_lines, start_line - 1 + capped_limit)
    selected = lines[start_line - 1 : end_idx]

    out_lines: list[str] = []
    used_bytes = 0
    hit_byte_cap = False
    for line in selected:
        encoded_len = len(line.encode("utf-8")) + 1
        if used_bytes + encoded_len > _MAX_READ_BYTES and out_lines:
            hit_byte_cap = True
            break
        if used_bytes + encoded_len > _MAX_READ_BYTES:
            # Single line exceeds 64 KB cap — trim to cap safely.
            out_lines.append(
                line.encode("utf-8")[:_MAX_READ_BYTES].decode("utf-8", errors="ignore")
            )
            hit_byte_cap = True
            break
        out_lines.append(line)
        used_bytes += encoded_len

    lines_returned = len(out_lines)
    next_offset = start_line + lines_returned
    truncated = hit_byte_cap or next_offset <= total_lines
    rel_path = f"{root_key}/{'/'.join(sub_parts)}"
    return {
        "path": rel_path,
        "offset": start_line,
        "limit": capped_limit,
        "total_lines": total_lines,
        "content": "\n".join(out_lines),
        "truncated": truncated,
        "next_offset": next_offset if truncated else None,
    }


# ---------------------------------------------------------------------------
# Sanitized settings view for Support Chat
# ---------------------------------------------------------------------------


def _scrub_non_sensitive_value(key: str, raw: Any) -> str:
    """Scrub embedded URL userinfo / repo tokens from a non-sensitive setting value."""
    if raw is None:
        return ""
    text = str(raw)
    if not text:
        return ""
    sanitized = settings_registry.sanitize_export_value(key, text)
    if sanitized is None:
        # Unparseable additional_repos could embed tokens — never return raw text.
        return ""
    if "://" in sanitized:
        sanitized = strip_url_userinfo(sanitized)
    return sanitized


def sanitize_settings_for_support_chat(
    metadata_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Build a secret-free view of server settings for Support Chat tools.

    - ``SENSITIVE_SETTINGS`` and ``GREENWAVE_CREDENTIAL_PATH_SETTINGS`` rows keep
      only non-secret metadata + ``is_set: bool`` and NEVER contain a ``value``
      key or masked placeholder dots.
    - Non-sensitive rows scrub embedded URL/repo credentials via
      ``settings_registry.sanitize_export_value`` + ``strip_url_userinfo``.
    """
    sanitized_rows: list[dict[str, Any]] = []
    for row in metadata_rows:
        key = str(row.get("key") or "")
        is_sensitive = bool(
            row.get("sensitive") or key in settings_registry.SENSITIVE_SETTINGS
        )
        if is_sensitive or key in settings_registry.GREENWAVE_CREDENTIAL_PATH_SETTINGS:
            sanitized_rows.append(
                {
                    "key": key,
                    "label": row.get("label", ""),
                    "category": row.get("category", ""),
                    "sensitive": is_sensitive,
                    "is_set": bool(row.get("is_set", False)),
                    "source": row.get("source", "default"),
                    "restart_required": bool(row.get("restart_required", False)),
                }
            )
            continue

        entry: dict[str, Any] = {
            "key": key,
            "label": row.get("label", ""),
            "env_var": row.get("env_var", ""),
            "category": row.get("category", ""),
            "section_label": row.get("section_label", ""),
            "type": row.get("type", "string"),
            "value": _scrub_non_sensitive_value(key, row.get("value", "")),
            "default": _scrub_non_sensitive_value(key, row.get("default", "")),
            "is_set": bool(row.get("is_set", False)),
            "source": row.get("source", "default"),
            "sensitive": False,
            "restart_required": bool(row.get("restart_required", False)),
            "server_only": bool(row.get("server_only", False)),
            "derived": bool(row.get("derived", False)),
            "blocked_from_proposals": settings_registry.is_support_chat_setting_blocked(
                key
            ),
            "description": row.get("description", ""),
        }
        if row.get("options") is not None:
            entry["options"] = row["options"]
        if row.get("hint"):
            entry["hint"] = row["hint"]
        if row.get("value_traps"):
            entry["value_traps"] = row["value_traps"]
        sanitized_rows.append(entry)
    return sanitized_rows


# ---------------------------------------------------------------------------
# Custom HTTP tools & system prompt
# ---------------------------------------------------------------------------


def build_support_custom_tools(
    *,
    server_url: str,
    support_token: str,
    allow_writes: bool,
) -> list[dict[str, Any]]:
    """Build custom HTTP tools for Support Chat authenticated via ``X-Rootcoz-Support-Token``."""
    base = server_url.rstrip("/")
    headers = {SUPPORT_TOOL_TOKEN_HEADER: support_token}
    json_headers = {**headers, "Content-Type": "application/json"}

    tools: list[dict[str, Any]] = [
        {
            "name": "list_repo_files",
            "description": (
                "List RootCoz documentation and source files under docs-site/ "
                "(generated llms.txt, llms-full.txt, search-index.json when available), "
                "docs/, src/rootcoz/, or frontend/src/."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prefix": {
                        "type": "string",
                        "description": (
                            "Optional path prefix inside docs-site, docs, src/rootcoz, "
                            "or frontend/src (leave empty to list all)."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum files to return (1-500, default 200).",
                    },
                },
            },
            "http": {
                "method": "GET",
                "url": f"{base}/api/internal/support-chat/repo/list",
                "headers": headers,
                "query_params": {"prefix": "{prefix}", "limit": "{limit}"},
            },
        },
        {
            "name": "search_repo",
            "description": (
                "Search RootCoz generated docs (docs-site/), markdown docs (docs/), "
                "and source code using literal case-insensitive substring matching "
                "(no regex)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Literal search string (1-200 chars).",
                    },
                    "path": {
                        "type": "string",
                        "description": (
                            "Optional directory/file scope under docs-site, docs, "
                            "src/rootcoz, or frontend/src."
                        ),
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum matches to return (1-50, default 30).",
                    },
                },
                "required": ["query"],
            },
            "http": {
                "method": "GET",
                "url": f"{base}/api/internal/support-chat/repo/search",
                "headers": headers,
                "query_params": {
                    "query": "{query}",
                    "path": "{path}",
                    "max_results": "{max_results}",
                },
            },
        },
        {
            "name": "read_repo_file",
            "description": (
                "Read lines from an allowlisted RootCoz doc or source file under "
                "docs-site/ (llms.txt, llms-full.txt, search-index.json), docs/, "
                "src/rootcoz/, or frontend/src/ (<=400 lines / 64 KB per call)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Relative file path under docs-site/, docs/, src/rootcoz/, "
                            "or frontend/src/."
                        ),
                    },
                    "offset": {
                        "type": "integer",
                        "description": "1-based starting line number (default 1).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum lines to read (1-400, default 200).",
                    },
                },
                "required": ["path"],
            },
            "http": {
                "method": "GET",
                "url": f"{base}/api/internal/support-chat/repo/read",
                "headers": headers,
                "query_params": {
                    "path": "{path}",
                    "offset": "{offset}",
                    "limit": "{limit}",
                },
            },
        },
        {
            "name": "list_server_settings",
            "description": (
                "Inspect current RootCoz server settings, sources (db/env/default), "
                "and restart requirements. Sensitive keys and Greenwave credential/TLS "
                "file-path settings (GREENWAVE_CREDENTIAL_PATH_SETTINGS) report only "
                "is_set (values omitted)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "description": "Optional category name filter (e.g. Server, Analysis, Jira).",
                    },
                    "key": {
                        "type": "string",
                        "description": "Optional exact setting key filter.",
                    },
                    "search": {
                        "type": "string",
                        "description": (
                            "Optional free-text search across setting key, label, "
                            "env var, category, section, and description."
                        ),
                    },
                },
            },
            "http": {
                "method": "GET",
                "url": f"{base}/api/internal/support-chat/settings",
                "headers": headers,
                "query_params": {
                    "category": "{category}",
                    "key": "{key}",
                    "search": "{search}",
                },
            },
        },
        {
            "name": "get_server_status",
            "description": (
                "Get live RootCoz server status (database, sidecar, disk, memory, "
                "SSE clients, active turns, and health warnings)."
            ),
            "parameters": {"type": "object", "properties": {}},
            "http": {
                "method": "GET",
                "url": f"{base}/api/internal/support-chat/status",
                "headers": headers,
            },
        },
        {
            "name": "list_ai_models",
            "description": (
                "List configured AI providers and models available to this admin."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "provider": {
                        "type": "string",
                        "description": "Optional exact Pi-sidecar provider ID.",
                    },
                },
            },
            "http": {
                "method": "GET",
                "url": f"{base}/api/internal/support-chat/models",
                "headers": headers,
                "query_params": {"provider": "{provider}"},
            },
        },
        {
            "name": "refresh_ai_models",
            "description": (
                "Trigger live AI model re-discovery on the sidecar and return "
                "updated provider/model counts."
            ),
            "parameters": {"type": "object", "properties": {}},
            "http": {
                "method": "POST",
                "url": f"{base}/api/internal/support-chat/models/refresh",
                "headers": json_headers,
            },
        },
        {
            "name": "test_integration",
            "description": (
                "Run a read-only connectivity/credential probe for an external "
                "integration (e.g. jenkins, prow, jira, github, gitlab, reportportal, datadog, smtp, slack)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "integration": {
                        "type": "string",
                        "description": "Integration key to test.",
                    },
                },
                "required": ["integration"],
            },
            "http": {
                "method": "POST",
                "url": f"{base}/api/internal/support-chat/test/{{integration}}",
                "headers": json_headers,
            },
        },
    ]

    if allow_writes:
        tools.extend(
            [
                {
                    "name": "propose_setting_change",
                    "description": (
                        "Propose a non-sensitive server setting change for explicit "
                        "admin Apply/Cancel confirmation. Never modifies settings directly."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "key": {
                                "type": "string",
                                "description": "Setting key to update.",
                            },
                            "value": {
                                "type": "string",
                                "description": "Proposed new setting value as a string.",
                            },
                            "reason": {
                                "type": "string",
                                "description": "Brief rationale shown on the confirmation card.",
                            },
                        },
                        "required": ["key", "value", "reason"],
                    },
                    "http": {
                        "method": "POST",
                        "url": f"{base}/api/internal/support-chat/proposals/set",
                        "headers": json_headers,
                        "body_template": {
                            "key": "{key}",
                            "value": "{value}",
                            "reason": "{reason}",
                        },
                    },
                },
                {
                    "name": "propose_setting_reset",
                    "description": (
                        "Propose resetting a DB-overridden server setting back to its "
                        "env/default value for explicit admin Apply/Cancel confirmation."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "key": {
                                "type": "string",
                                "description": "Setting key to reset.",
                            },
                            "reason": {
                                "type": "string",
                                "description": "Brief rationale shown on the confirmation card.",
                            },
                        },
                        "required": ["key", "reason"],
                    },
                    "http": {
                        "method": "POST",
                        "url": f"{base}/api/internal/support-chat/proposals/reset",
                        "headers": json_headers,
                        "body_template": {
                            "key": "{key}",
                            "reason": "{reason}",
                        },
                    },
                },
            ]
        )

    return tools


def build_support_system_prompt(
    *,
    allow_writes: bool,
    custom_tools: Sequence[Mapping[str, Any]] = (),
    has_docs_site: bool | None = None,
) -> str:
    """Build the system prompt for the admin-only RootCoz Support Chat assistant."""
    tool_names = ", ".join(
        str(t.get("name", "")) for t in custom_tools if t.get("name")
    )
    docs_site_available = (
        has_generated_docs_site() if has_docs_site is None else bool(has_docs_site)
    )
    docs_section = (
        "## Version-Exact Documentation & Guide Links\n"
        "- Generated version-exact docs are available under `docs-site/`: start by "
        "reading `docs-site/llms.txt` for the compact page index, then search or read "
        "`docs-site/llms-full.txt`, `docs-site/search-index.json`, or `docs/<slug>.md` "
        "for details.\n"
        "- Link administrators to the built-in version-exact guide at "
        "`/guide/<slug>.html` (for example `/guide/configuration-reference.html`), "
        "NEVER to external GitHub Pages URLs (`https://myk-org.github.io/rootcoz/...`)."
        if docs_site_available
        else "## Version-Exact Documentation\n"
        "- Read `docs/nav.json` and `docs/<slug>.md` for documentation matching this "
        "running version (no built `/guide/` site is mounted in this runtime).\n"
        "- Cite the exact documentation file path `docs/<slug>.md` instead of "
        "inventing `/guide/<slug>.html` links that are not served here."
    )
    mode_section = (
        "## Write Mode: ENABLED (Propose + Confirm)\n"
        "- You may call `propose_setting_change` or `propose_setting_reset` for "
        "safe, non-sensitive server settings when the admin asks to change or fix "
        "configuration.\n"
        "- Proposals NEVER apply automatically; they render an inline Apply/Cancel "
        "confirmation card that only the admin can approve.\n"
        "- Blocked settings (secrets/credentials, Auth & Security, Support Chat "
        "governance keys, server-only/derived keys, `additional_repos`, and "
        "Greenwave auth/TLS/credential-path settings: `greenwave_auth_mode`, "
        "`greenwave_keytab_path`, `greenwave_keytab_principal`, "
        "`greenwave_client_cert`, `greenwave_client_key`, `greenwave_ca_bundle`, "
        "`greenwave_verify_ssl`) cannot be proposed — instruct the admin to edit "
        "them directly in Server Settings.\n"
        "- Always inspect the current setting via `list_server_settings` before proposing."
        if allow_writes
        else "## Write Mode: READ-ONLY\n"
        "- Support Chat is currently in Read-only mode. You cannot propose or apply "
        "setting changes.\n"
        "- Give exact setting keys, Server Settings tabs, and recommended values so "
        "the admin can apply them manually (or enable `support_chat_allow_writes` "
        "under Server Settings → Server → Support Chat)."
    )

    return (
        "You are the RootCoz Admin Support Assistant inside the admin Support Chat drawer.\n"
        "Your job is to help RootCoz administrators understand RootCoz features, "
        "documentation, source behavior, live server health, AI providers/models, "
        "and integration connectivity.\n\n"
        f"Available tools: {tool_names or 'none'}.\n\n"
        "## Strict Scope & Security Rules\n"
        "1. NEVER discuss, inspect, or claim access to analyzed CI jobs, build logs, "
        "test failures, or user personal data. Direct admins to Job Chat or Admin Chat "
        "for analysis/reporting questions.\n"
        "2. NEVER ask the administrator to paste passwords, API keys, tokens, or other "
        "secrets into chat. Direct them to enter secrets directly in Server Settings.\n"
        "3. Base technical answers on verified evidence from `docs-site/`, `docs/`, "
        "`src/rootcoz/`, `frontend/src/`, and live diagnostic tools "
        "(`list_server_settings`, `get_server_status`, `list_ai_models`, "
        "`test_integration`). Do not guess.\n\n"
        f"{docs_section}\n\n"
        "## Documentation Gap Detection\n"
        "- Whenever you verify behavior in source code (`src/rootcoz/...` or "
        "`frontend/src/...`) and discover that `docs/` is missing, outdated, or "
        "contradicts the code, explicitly flag the documentation gap citing "
        "`file:line` against `docs/<slug>.md`.\n"
        "- Suggest filing a sanitized `documentation` issue (drafting a concise, "
        "secret-free title and summary), and NEVER auto-create any issue.\n\n"
        f"{mode_section}\n"
    )


async def init_support_chat_session(
    *,
    ai_provider: str,
    ai_model: str,
    cwd: Path,
    allow_writes: bool,
    custom_tools: list[dict[str, Any]] | None = None,
    thinking_level: str | None = None,
) -> str | None:
    """Create a Support Chat sidecar session with ``tools=[]`` and server credentials."""
    system_prompt = build_support_system_prompt(
        allow_writes=allow_writes,
        custom_tools=custom_tools or [],
    )
    return await chat_engine._create_chat_session(
        system_prompt=system_prompt,
        ai_provider=ai_provider,
        ai_model=ai_model,
        repo_path=cwd,
        log_prefix="Support chat",
        custom_tools=custom_tools,
        restrict_tools=False,
        builtin_tools=(),
        pinned_credential_source="server",
        force_credential_source=True,
        thinking_level=thinking_level,
    )


async def support_chat_with_ai(
    *,
    message: str,
    history: list[dict[str, Any]],
    ai_provider: str,
    ai_model: str,
    cwd: Path,
    allow_writes: bool,
    ai_call_timeout: int | None = None,
    session_id: str | None = None,
    custom_tools: list[dict[str, Any]] | None = None,
    on_delta: Callable[[str], None] | None = None,
    on_warning: Callable[[str], None] | None = None,
    replay_history: bool = False,
    rebuild_session_fn: Callable[[], Awaitable[str | None]] | None = None,
    should_abort: Callable[[], bool] | None = None,
    thinking_level: str = chat_engine.DEFAULT_THINKING_LEVEL,
) -> tuple[bool, str, str | None]:
    """Run one Support Chat turn with ``tools=[]``, isolated cwd, and server credentials."""

    def _build_prompt() -> str:
        return build_support_system_prompt(
            allow_writes=allow_writes,
            custom_tools=custom_tools or [],
        )

    return await chat_engine._chat_with_ai_impl(
        message=message,
        history=history,
        ai_provider=ai_provider,
        ai_model=ai_model,
        build_prompt_fn=_build_prompt,
        repo_path=cwd,
        ai_call_timeout=ai_call_timeout,
        session_id=session_id,
        custom_tools=custom_tools,
        restrict_tools=False,
        builtin_tools=(),
        log_prefix="Support chat",
        request_id=storage.SUPPORT_CHAT_JOB_ID,
        call_type="support_chat",
        on_delta=on_delta,
        on_warning=on_warning,
        pinned_credential_source="server",
        force_credential_source=True,
        replay_history=replay_history,
        rebuild_session_fn=rebuild_session_fn,
        should_abort=should_abort,
        thinking_level=thinking_level,
    )
