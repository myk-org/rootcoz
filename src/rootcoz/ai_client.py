"""AI client adapter — rootcoz-specific AI setup."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import (
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import AsyncExitStack, suppress
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from string import Template
from typing import Any, Literal, cast
from urllib.parse import quote

import httpx
from pi_sidecar_client import (
    _STREAM_TERMINAL_EVENTS,
    MAX_ERROR_DETAIL_LENGTH,
    THINKING_LEVELS,
    AIResult,
    AITokenUsage,
    SidecarClient,
    _iter_sse_events,
    _map_provider_model,
    _redact_api_key,
    _validate_api_key,
    get_sidecar_client,
    set_usage_recorder,
)
from pi_sidecar_client import list_models as _list_models_raw

from rootcoz import ai_catalog, get_child_logger
from rootcoz.url_utils import redact_urls_in_text
from rootcoz.utils import _ANSI_SEQUENCE_RE, single_line_diagnostic

logger = get_child_logger(__name__)

# Stop reasons that mean the model finished its turn normally: an explicit
# abnormal stop is always rejected; a normal stop (or omitted stop reason) also
# requires `accept_turn(text)` to pass whenever the caller supplied one.
_NORMAL_STOP_REASONS = frozenset({"stop", "end_turn"})

# The sidecar reports line separators as data; collapse them before a diagnostic
# is scrubbed or logged so one remote-controlled string cannot forge log lines.
_LINE_BREAK_RE = re.compile(r"\r\n|[\r\x85\u2028\u2029]")

# Below this length a key cannot be safely replaced inside model output, so a
# fragment could leak it: such a turn never streams (see `_redact_key_echo`).
_MIN_SAFE_REDACT_KEY = 8
# Marks "the caller did not supply a generation" in `create_session_safely`,
# where a real `None` (no stored key) must never trigger a re-read.
_GENERATION_UNREAD: Any = object()
# How long to keep reading the events feed after the prompt answered. The feed's
# keepalives reset httpx's per-read timeout, so without this bound a lost
# `turn_end` frame would park the turn — and the per-user chat lock — forever.
_STREAM_TERMINAL_GRACE_SECONDS = 5.0
# Bound on the cold-cache catalog discovery a settings load awaits. The sidecar
# client's own timeout is minutes, so an unresponsive sidecar would hold every
# admin settings page; a healthy one lists in well under this.
_COLD_CATALOG_TIMEOUT_SECONDS = 2.0
# How long a timed-out cold-cache discovery suppresses the next attempt. Without
# it every settings load while the sidecar hangs pays the same bound again. The
# catalog cache stays cold (never a stale snapshot) and the window is short: the
# first load after it retries, so a recovered sidecar comes back on its own.
_COLD_CATALOG_RETRY_SECONDS = 30.0
# ``monotonic()`` deadline of that window; 0.0 = no timed-out attempt recorded.
_cold_catalog_retry_at = 0.0
# The one in-flight cold-cache discovery every concurrent waiter shares, holding
# the catalog it fetched; ``None`` = no attempt running.
_cold_catalog_attempt: asyncio.Task[list[dict[str, Any]] | None] | None = None

# Only explicitly initiated AI tasks set this; unrelated request tasks never inherit credentials.
ai_username: ContextVar[str] = ContextVar("ai_username", default="")
# Immutable users.id bound alongside ai_username so a late-finishing background
# AI task can never attribute usage to a new account that later reuses the same
# username after deletion. None for bootstrap admin or unattributed calls.
ai_user_id: ContextVar[int | None] = ContextVar("ai_user_id", default=None)
_selected_key_generation: ContextVar[tuple[str, str, str, int] | None] = ContextVar(
    "selected_key_generation", default=None
)


DEFAULT_THINKING_LEVEL: str = "off"
_MAX_SESSION_THINKING_ENTRIES = 1024
_session_thinking_levels: OrderedDict[str, str] = OrderedDict()
_session_backup_locked: OrderedDict[str, bool] = OrderedDict()
_session_thinking_lock = threading.Lock()


def _remember_session_thinking_level(
    session_id: str, level: str, *, backup_locked: bool = False
) -> None:
    """Record the effective thinking level (and backup-lock flag) for *session_id*."""
    if not session_id:
        return
    with _session_thinking_lock:
        _session_thinking_levels[session_id] = level
        _session_thinking_levels.move_to_end(session_id)
        _session_backup_locked[session_id] = backup_locked
        _session_backup_locked.move_to_end(session_id)
        while len(_session_thinking_levels) > _MAX_SESSION_THINKING_ENTRIES:
            _session_thinking_levels.popitem(last=False)
        while len(_session_backup_locked) > _MAX_SESSION_THINKING_ENTRIES:
            _session_backup_locked.popitem(last=False)


def get_session_thinking_level(session_id: str | None) -> str | None:
    """Return the effective thinking level reported by pi-sidecar for *session_id*."""
    if not session_id:
        return None
    with _session_thinking_lock:
        return _session_thinking_levels.get(session_id)


def _is_session_backup_locked(session_id: str | None) -> bool:
    """Return True only when *session_id* was created with backup_models disabled."""
    if not session_id:
        return False
    with _session_thinking_lock:
        return bool(_session_backup_locked.get(session_id, False))


def _catalog_model_reasoning(provider: str, model: str) -> bool | None:
    """Return the cached sidecar catalog's ``reasoning`` flag for *(provider, model)*."""
    if not _model_catalog_cache or not provider or not model:
        return None
    norm_provider = normalize_provider(provider)
    for entry in _model_catalog_cache:
        entry_provider = entry.get("provider")
        if (
            isinstance(entry_provider, str)
            and normalize_provider(entry_provider) == norm_provider
            and entry.get("id") == model
            and isinstance(entry.get("reasoning"), bool)
        ):
            return entry["reasoning"]
    return None


def validate_optional_thinking_level(value: object) -> str | None:
    """Validate an optional thinking level (None/blank -> None, invalid -> ValueError)."""
    if value is None:
        return None
    if not isinstance(value, str):
        # Pydantic v2 only turns ValueError (never TypeError) in BeforeValidator
        # into ValidationError / HTTP 422.
        raise ValueError(  # noqa: TRY004
            f"Invalid thinking_level: must be one of {', '.join(THINKING_LEVELS)}"
        )
    cleaned = value.strip().lower()
    if not cleaned:
        return None
    if cleaned not in THINKING_LEVELS:
        raise ValueError(
            f"Invalid thinking_level {value!r}: must be one of {', '.join(THINKING_LEVELS)}"
        )
    return cleaned


def normalize_thinking_level(value: object) -> str:
    """Validate and normalize a thinking level; empty/None defaults to ``"off"``."""
    return validate_optional_thinking_level(value) or DEFAULT_THINKING_LEVEL


def clamp_thinking_level(requested: str, ceiling: str) -> str:
    """Clamp *requested* so it never exceeds *ceiling* in ``THINKING_LEVELS`` order."""
    req = normalize_thinking_level(requested)
    cap = normalize_thinking_level(ceiling)
    if THINKING_LEVELS.index(req) > THINKING_LEVELS.index(cap):
        return cap
    return req


async def free_model_thinking_ceiling(
    username: str,
    credential_source: str,
    *,
    raise_on_error: bool = False,
) -> str | None:
    """Return ``free_models_max_thinking_level`` when the caller lacks a full server grant.

    Returns ``None`` for user-keyed calls and for callers holding full
    ``can_use_server_providers`` (including bootstrap/role admins). Fails closed
    when *username* is empty or the grant lookup fails so server-key calls can
    never silently bypass the free-model ceiling. Pass ``raise_on_error=True``
    when the caller must not mistake a transient DB glitch for an ineligible
    session (e.g. ``available_chat_session`` before revoking a live session).
    """
    if credential_source != "server":
        return None
    from rootcoz.config import get_settings
    from rootcoz.storage import can_user_use_server_providers

    has_full_server_grant = False
    if username:
        try:
            has_full_server_grant = await can_user_use_server_providers(username)
        except sqlite3.Error, OSError, RuntimeError, ValueError, KeyError, TypeError:
            if raise_on_error:
                raise
            has_full_server_grant = False
    if has_full_server_grant:
        return None
    return normalize_thinking_level(
        getattr(
            get_settings(),
            "free_models_max_thinking_level",
            DEFAULT_THINKING_LEVEL,
        )
    )


async def effective_thinking_level_for_call(
    username: str,
    provider: str,
    model: str,
    credential_source: str,
    requested_level: str | None,
) -> str:
    """Resolve effective thinking level and enforce the free-models cap.

    Users relying on the ``free_ai_models`` grant (server credentials without
    full ``can_use_server_providers`` access) are capped by the admin-configured
    ``free_models_max_thinking_level`` setting (default ``"off"``) so free pairs
    cannot burn unbounded server reasoning tokens.
    """
    requested = normalize_thinking_level(requested_level)
    if requested == DEFAULT_THINKING_LEVEL:
        return requested
    ceiling = await free_model_thinking_ceiling(username, credential_source)
    if ceiling is None:
        return requested
    clamped = clamp_thinking_level(requested, ceiling)
    if clamped != requested:
        logger.info(
            "Clamping thinking_level %s -> %s for free-model access on %s/%s",
            requested,
            clamped,
            provider,
            model,
        )
    return clamped


def _provider_registry_entries(payload: object) -> list[Mapping[str, Any]] | None:
    """Sidecar ``/providers`` entries that carry a usable provider ID, or ``None``.

    Fails closed: a payload that is not a list, or a list holding *any*
    malformed entry (non-mapping, or a missing/empty/non-string ``provider``),
    returns None — registration is unknown, never a filtered subset of the
    valid entries. A subset would make an omitted provider look unregistered,
    and credential rotation would then delete a case-variant provider's stored
    key and drop its sessions. Only a fully valid list returns its entries.

    The warning names no entry contents: malformed entries are counted, and
    only valid provider IDs are listed.
    """
    if not isinstance(payload, list):
        logger.warning("Sidecar provider registry payload is not a list")
        return None
    entries = [
        entry
        for entry in payload
        if isinstance(entry, Mapping)
        and isinstance(entry.get("provider"), str)
        and entry["provider"]
    ]
    if len(entries) != len(payload):
        logger.warning(
            "Sidecar provider registry has %d malformed entries; usable providers=%s",
            len(payload) - len(entries),
            sorted({entry["provider"] for entry in entries}),
        )
        return None
    return entries


def parse_ambient_auth_provider_ids(value: str) -> list[str]:
    """Parse an AMBIENT_AUTH_PROVIDERS CSV the way its consumers read it.

    Split on comma, strip, drop empties, de-duplicate case-insensitively; the
    first occurrence's spelling wins so a stored value round-trips. Shared by
    the settings write paths (which canonicalise and store the result) and the
    exclusion set below.
    """
    seen: set[str] = set()
    ids: list[str] = []
    for part in value.split(","):
        provider = part.strip()
        if provider and provider.lower() not in seen:
            seen.add(provider.lower())
            ids.append(provider)
    return ids


def ambient_auth_provider_exclusions() -> set[str]:
    """Normalized provider IDs excluded from the per-user key flow.

    ``AMBIENT_AUTH_PROVIDERS`` is admin/env-typed, so its spelling is not
    guaranteed to match the sidecar's registry: compare through
    :func:`normalize_provider` on both sides, or an ID saved as
    ``Google-Vertex-Claude`` would never exclude ``google-vertex-claude`` and
    the provider would keep offering keys that do nothing.
    """
    from rootcoz.config import get_settings

    return {
        normalize_provider(provider)
        for provider in parse_ambient_auth_provider_ids(
            get_settings().ambient_auth_providers or ""
        )
    }


async def _discover_session_key_providers() -> list[str] | None:
    """Sidecar key-capable providers minus the ambient set; ``None`` on failure.

    Shared by the fail-closed :func:`supported_key_providers` gate and the
    fail-open :func:`provider_accepts_user_keys` availability probe, which
    must distinguish "confirmed unsupported" from "could not discover".
    """
    try:
        providers = await get_sidecar_client().get_providers()
    except httpx.HTTPError, ValueError, KeyError, TypeError, RuntimeError:
        logger.warning("Unable to discover session-key providers")
        return None
    entries = _provider_registry_entries(providers)
    if entries is None:
        return None
    ambient = ambient_auth_provider_exclusions()
    return sorted(
        {
            entry["provider"]
            for entry in entries
            if entry.get("supportsSessionApiKey") is True
            and normalize_provider(entry["provider"]) not in ambient
        }
    )


async def supported_key_providers() -> list[str]:
    """List registered providers with affirmative session-key capability.

    Providers in the ``AMBIENT_AUTH_PROVIDERS`` setting are excluded even
    when the sidecar reports them as key-capable: they authenticate via
    ambient credentials (ADC, OAuth, CLI login) and never consume a
    per-session user API key, so offering them in the credential flow only
    lets users store keys that do nothing. Fails closed: an unreachable
    sidecar yields no providers.
    """
    discovered = await _discover_session_key_providers()
    return discovered if discovered is not None else []


# Bounded cache for the availability probe: (ambient setting, fetch time,
# supported set). Chat-history reads recheck eligibility per request, so the
# raw discovery is cached briefly instead of hitting the sidecar every poll.
_provider_eligibility_cache: tuple[str, float, frozenset[str]] | None = None
_PROVIDER_ELIGIBILITY_TTL_SEC = 30.0


async def provider_accepts_user_keys(provider: str) -> bool | None:
    """Whether a provider currently accepts user API keys, for availability.

    Returns ``None`` when discovery failed — chat-session availability then
    preserves the session instead of retiring it on a transient sidecar
    outage. The result is cached for a short window (invalidated immediately
    when ``AMBIENT_AUTH_PROVIDERS`` changes) so repeated chat-history reads
    do not each perform a sidecar round-trip. The credential save gate uses
    the uncached :func:`supported_key_providers` directly.
    """
    global _provider_eligibility_cache
    from rootcoz.config import get_settings

    ambient_setting = get_settings().ambient_auth_providers
    now = time.monotonic()
    cached = _provider_eligibility_cache
    if (
        cached is not None
        and cached[0] == ambient_setting
        and now - cached[1] < _PROVIDER_ELIGIBILITY_TTL_SEC
    ):
        return provider in cached[2]
    discovered = await _discover_session_key_providers()
    if discovered is None:
        # Do not cache failures: a recovered sidecar is seen on the next read.
        return None
    _provider_eligibility_cache = (
        ambient_setting,
        now,
        frozenset(discovered),
    )
    return provider in _provider_eligibility_cache[2]


def clear_provider_eligibility_cache() -> None:
    """Reset the availability-probe cache (tests, forced re-discovery)."""
    global _provider_eligibility_cache
    _provider_eligibility_cache = None


class InactiveServerProviderError(ValueError):
    """Server credentials for this provider are deactivated (ACTIVE_SERVER_PROVIDERS)."""


def _active_server_provider_entries() -> frozenset[str] | None:
    """Admin-selected active server providers (public-normalized); None = all.

    Each saved entry is normalized through :func:`public_provider_name`, so a
    public picker name (``claude``) and a catalog ID (``google-vertex-claude``)
    saved by an earlier admin both resolve to the same canonical form that
    catalog-provider comparisons use.  Case is preserved here; resolving it
    against the catalog is :func:`is_server_provider_active`'s job.
    """
    from rootcoz.config import get_settings

    raw = get_settings().active_server_providers
    entries = frozenset(
        public_provider_name(part.strip()) for part in raw.split(",") if part.strip()
    )
    return entries or None


def _catalog_public_provider_names() -> frozenset[str] | None:
    """Public provider names in the last-known catalog snapshot, or None.

    Membership checks run synchronously (grant guards call them directly),
    so they cannot await the live catalog; they resolve against
    ``_model_catalog_cache``, which the async catalog paths keep current.
    ``None`` means no catalog is known yet and resolution falls back to
    plain case-insensitive matching.
    """
    cache = _model_catalog_cache
    if cache is None:
        return None
    return frozenset(
        public_provider_name(provider)
        for entry in cache
        if isinstance(provider := entry.get("provider"), str) and provider
    )


def is_server_provider_active(provider: str) -> bool:
    """Whether server credentials may serve this provider (empty setting = all).

    Both sides of the comparison go through :func:`public_provider_name`:
    admins save public picker names (``claude``) while catalog and grant paths
    hold raw provider IDs (``google-vertex-claude``) — one canonical form
    matches both.
    Saved entries are resolved against the current catalog before matching:
    an exact match wins, a unique case-insensitive match resolves to that
    catalog provider, and an ambiguous match (two catalog providers differing
    only in case, e.g. ``Foo`` and ``foo`` registered as distinct providers)
    stays unresolved so selecting one never activates the other.  Only when
    the queried provider's case-insensitive match is unambiguous does the
    saved spelling's case stop mattering (``mygateway`` vs ``MyGateway``);
    display spelling is never affected.
    """
    entries = _active_server_provider_entries()
    if entries is None:
        return True
    query = public_provider_name(provider)
    catalog = _catalog_public_provider_names()
    resolved: set[str] = set()
    by_fold: dict[str, set[str]] = {}
    if catalog is not None:
        for name in catalog:
            by_fold.setdefault(name.lower(), set()).add(name)
        for entry in entries:
            if entry in catalog:
                resolved.add(entry)
            elif len(matches := by_fold.get(entry.lower(), ())) == 1:
                resolved.add(next(iter(matches)))
    if query in resolved:
        return True
    # Two or more catalog providers differing only in case are distinct
    # providers: a case-insensitive match cannot tell them apart, so only
    # the exact (resolved) match above may activate the queried one.
    if len(by_fold.get(query.lower(), ())) > 1:
        logger.debug(
            "active_server_providers: case-ambiguous provider=%s requires exact match",
            provider,
        )
        return False
    return query.lower() in {entry.lower() for entry in entries}


# The two variable sentences rootcoz raises for a deactivated provider and a
# deselected model, as templates: the chat mapper matches them whole (see
# ``_is_rootcoz_actionable_error``), so the wording has exactly one source.
_INACTIVE_PROVIDER_TEMPLATE = Template(
    "Server credentials for provider '$provider' are deactivated "
    "by the administrator (active_server_providers)"
)
_EXCLUDED_MODEL_TEMPLATE = Template(
    "Model '$model' is excluded from server credentials for "
    "provider '$provider' by the administrator's model selection"
)


# Sentences rootcoz built in this process, oldest first. A sidecar body can copy
# our wording but cannot have been built here, so registration — not shape — is
# what makes a sentence ours: any catalog id keeps its guidance, and three rounds
# of narrowing the shape matcher cannot be forged. Shape matching survives only
# as the fallback for a sentence reconstructed from a stored report in another
# process (or after eviction here). Entries are one short sentence each, so the
# count bound bounds the memory; the lock covers the eviction, which is the only
# non-atomic step, while membership reads stay lock-free.
_OWN_SENTENCE_REGISTRY_MAX = 256
_own_sentences: OrderedDict[str, None] = OrderedDict()
_own_sentences_lock = threading.Lock()


def _register_own_sentence(sentence: str) -> str:
    """Remember ``sentence`` as rootcoz-authored and return it."""
    with _own_sentences_lock:
        _own_sentences[sentence] = None
        _own_sentences.move_to_end(sentence)
        while len(_own_sentences) > _OWN_SENTENCE_REGISTRY_MAX:
            _own_sentences.popitem(last=False)
    return sentence


def _raise_inactive_server_provider(provider: str) -> None:
    raise InactiveServerProviderError(
        _register_own_sentence(
            _INACTIVE_PROVIDER_TEMPLATE.substitute(provider=provider)
        )
    )


class ExcludedServerModelError(ValueError):
    """Model deselected from server credentials (admin model selection)."""


class RejectedUserKeyError(ValueError):
    """The caller's own stored key for this provider was rejected (#592)."""


# Managed providers (lowercase) and their selected (provider, model) pairs.
_ServerPoolSelection = tuple[set[str], set[tuple[str, str]]]


async def _load_server_pool_selection() -> _ServerPoolSelection | None:
    """Managed server providers and their selected pairs; ``None`` on failure.

    A provider is *managed* when it has a stored model selection or a stored
    server key (#347): even with an empty selection (every model deselected)
    the server pool stays scoped — "no rows" must mean "nothing exposed",
    not "never scoped", or deselecting every model would re-expose the whole
    catalog. Shared by :func:`scoped_models` discovery filtering and the
    :func:`require_selected_server_pair` authorization check so both always
    agree on what the server pool exposes.
    """
    selected_pairs: set[tuple[str, str]] = set()
    selected_providers: set[str] = set()
    try:
        from rootcoz.storage import (
            list_server_ai_providers,
            list_server_provider_models,
        )

        for row in await list_server_provider_models():
            selected_providers.add(row["provider"].lower())
            selected_pairs.add((row["provider"].lower(), row["model"]))
        for row in await list_server_ai_providers():
            selected_providers.add(row["provider"].lower())
    except sqlite3.Error, OSError:
        logger.warning("Unable to load server provider model selection")
        return None
    return selected_providers, selected_pairs


async def require_selected_server_pair(provider: str, model: str) -> None:
    """Reject server-credential use of an admin-deselected model (#347).

    :func:`scoped_models` already hides deselected pairs from discovery,
    but a client sending the raw catalog pair must be re-checked here so
    every server-source call and chat session creation refuses it. The
    restriction scopes the server credential pool only — user-key calls
    never pass through here and stay allowed.
    """
    selection = await _load_server_pool_selection()
    if selection is None:
        # Storage unavailable: discovery and the grant checks degrade the
        # same way rather than failing every AI call.
        return
    selected_providers, selected_pairs = selection
    if (
        provider.lower() in selected_providers
        and (provider.lower(), model) not in selected_pairs
    ):
        raise ExcludedServerModelError(
            _register_own_sentence(
                _EXCLUDED_MODEL_TEMPLATE.substitute(model=model, provider=provider)
            )
        )


def server_credential_providers(
    stored: Iterable[str] = (),
    deployment: Mapping[str, Any] | None = None,
    sidecar_declared: Iterable[str] = (),
) -> dict[str, str]:
    """Folded provider id to public name, one entry per server-credential holder.

    The one membership rule (#586). A provider holds a server credential when
    it has

    * a stored server key row — verified or not, a key being repaired is still
      configured and must stay restrictable,
    * an entry in :func:`deployment_provider_credentials`, or
    * an ``apiKey`` of its own in the sidecar's ``models.json``
      (:func:`sidecar_declared_provider_ids`) — the sidecar resolves that key,
      so the deployment map deliberately omits it and nothing is stored here.

    A provider that merely appears in the sidecar catalog does not: it cannot
    serve on a server credential, so a checkbox for it would mean nothing.

    Keys carry both spellings so each caller can match its own form — the
    public name (the admin picker, ``claude``) and the normalized raw id (the
    Server providers card, ``google-vertex-claude``). Values are public names, so
    ``sorted(set(values))`` is the picker's option list: one entry per provider
    even when a stored row and a credential disagree on casing (the card folds
    providers the same way), and the manifest's declared spelling wins — it is
    the exact ID the runtime resolves (#586) — then the deployment's.

    Names only, never key material. ``deployment=None`` — an unreadable
    manifest or a cold catalog — contributes no names rather than clearing the
    other sources.
    """
    providers: dict[str, str] = {}
    for provider in (*sidecar_declared, *(deployment or {}), *stored):
        public = public_provider_name(provider)
        providers.setdefault(public.lower(), public)
        providers.setdefault(normalize_provider(provider), public)
    return providers


def server_credential_sources() -> tuple[dict[str, str] | None, set[str]]:
    """``(deployment credentials, sidecar-declared ids)`` from one manifest read.

    Both answers come from the same ``models.json``, so a page load asking for
    both must not read — and report — the file twice (#586). The first value is
    :func:`deployment_provider_credentials`' (``None`` = unknown), the second
    :func:`sidecar_declared_provider_ids`'.
    """
    manifest = _agent_manifest()
    return (
        deployment_provider_credentials(manifest),
        sidecar_declared_provider_ids(manifest),
    )


async def server_provider_options() -> list[str]:
    """Public names of the providers that hold a server credential, sorted.

    The values the admin picker may offer for ``active_server_providers``
    (#586), built by :func:`server_credential_providers` — the one membership
    rule ``list_server_providers_endpoint`` reports as ``holds_credential``,
    so the picker and the Server providers card cannot disagree.

    Only names are returned, never key material. An empty list means no
    provider is known to hold a credential right now (nothing stored, nothing
    resolved from the deployment, nothing declared in the sidecar's own
    config); a stored restriction — the setting's own value — stays in effect
    regardless, which is how the UI reads an empty list.
    """
    from rootcoz.storage import list_server_ai_providers

    # The ambient half of the resolve reads the catalog snapshot, so a cold
    # cache would silently drop ambient providers from the picker (#586): one
    # bounded discovery, shared with every concurrent load and every other
    # catalog surface, keeps them in without making each load wait for the
    # sidecar client's own timeout. Everything resolvable without the catalog
    # still answers while it stays cold.
    await bounded_model_catalog()
    stored = await list_server_ai_providers()
    deployment, sidecar_declared = server_credential_sources()
    providers = server_credential_providers(
        stored=(row["provider"] for row in stored),
        deployment=deployment,
        sidecar_declared=sidecar_declared,
    )
    return sorted(set(providers.values()))


async def require_server_provider_grant(provider: str = "", model: str = "") -> None:
    """Recheck the initiator on every server AI operation, including resumed turns.

    A user without the full server grant may still run one admin-declared
    free provider+model pair when they hold the free-providers grant.
    """
    await ai_catalog.check_server_provider_grant(ai_username.get(), provider, model)


async def is_free_ai_pair(provider: str, model: str) -> bool:
    """True when the admin declared this exact provider+model pair free.

    Provider matching is case-insensitive (stored spelling may differ in
    case from the catalog); the model id is exact.
    """
    from rootcoz.storage import list_free_ai_models

    try:
        rows = await list_free_ai_models()
    except sqlite3.Error, OSError:
        return False
    wanted = (provider or "").lower()
    return any(
        (row["provider"] or "").lower() == wanted and row["model"] == model
        for row in rows
    )


async def session_key(provider: str) -> str | None:
    """Resolve the current initiator's exact provider key; missing means server auth."""
    username = ai_username.get()
    if not username:
        return None
    from rootcoz.storage import get_user_ai_credential_with_generation

    _selected_key_generation.set(None)
    key, generation = await get_user_ai_credential_with_generation(username, provider)
    if key is not None:
        if provider not in await supported_key_providers():
            raise ValueError("Provider session API-key capability unavailable")
        if generation is None:
            raise ValueError("AI credential generation unavailable")
        _selected_key_generation.set((username, provider, key, generation))
        logger.info("Using user AI credential for provider=%s", provider)
    return key


def _deployment_provider_key(provider: str) -> str | None:
    """Deployment-env/ambient key of a provider with no stored credential."""
    credentials = deployment_provider_credentials()
    if credentials is None:
        # Manifest unreadable or catalog still cold: unknown, so leave the
        # session on the sidecar's own env bootstrap.
        return None
    wanted = provider.lower()
    return next(
        (key for name, key in credentials.items() if name.lower() == wanted), None
    )


async def server_provider_key(provider: str) -> str | None:
    """Server-side provider key for a session (#347, #376), or None.

    A stored key wins over the deployment's env/ambient credentials and is
    passed as a per-session apiKey exactly like a user key. With no stored key
    the provider's deployment credential is resolved instead (#376): a model
    captured from an ambient ``<PROVIDER>_API_KEY`` exists only for that key,
    so the session must authenticate with it — otherwise the sidecar cannot
    construct an id the static catalog lacks and rejects the session.
    Unreadable or unreachable storage falls back to the env bootstrap with a
    warning — the deployment credentials still authenticate the call.

    The returned key is in-memory only: never logged, persisted, or returned
    by an API.
    """
    key, _generation = await server_provider_key_with_generation(provider)
    return key


async def _server_credential_generation(provider: str) -> int | None:
    """The row's generation without decrypting its key; None when unreadable.

    A key that cannot be decrypted must still keep the generation the turn is
    compared against, or the post-turn check would read a read failure as a
    rotation (#569).
    """
    from rootcoz.storage import get_server_credential_generation

    try:
        return await get_server_credential_generation(provider)
    except sqlite3.Error, OSError, RuntimeError:
        logger.warning(
            "Unable to read server AI credential generation for provider=%s", provider
        )
        return None


async def server_provider_key_with_generation(
    provider: str,
) -> tuple[str | None, int | None]:
    """The server key and the ``server_ai_providers`` generation it was read with.

    One read, so a session's key and the generation it is bound to can never
    come from two different credential states.
    """
    from rootcoz.storage import (
        UnreadableAiCredentialsError,
        get_server_ai_credential_with_generation,
    )

    try:
        key, generation = await get_server_ai_credential_with_generation(provider)
    except UnreadableAiCredentialsError:
        logger.warning(
            "Server AI credential store unreadable for provider=%s; "
            "using deployment credentials",
            provider,
        )
        return (
            _deployment_provider_key(provider),
            await _server_credential_generation(provider),
        )
    except sqlite3.Error, OSError, RuntimeError:
        logger.warning("Unable to read server AI credential for provider=%s", provider)
        return (
            _deployment_provider_key(provider),
            await _server_credential_generation(provider),
        )
    return (key if key is not None else _deployment_provider_key(provider)), generation


async def _collect_server_redact_keys(
    provider: str, primary_key: str | None = None
) -> tuple[str, ...]:
    """Every key a server turn's answer or diagnostic could echo, for redaction.

    Output redaction only — it never grants authentication or listing eligibility
    (``deployment_provider_credentials`` / ``server_provider_key`` do that). It is
    deliberately *independent of* the model catalog cache and of the
    ``trustKeyScopedListing`` flag, so a cold catalog or an unflagged manifest
    entry can neither hide a secret from redaction nor leak one into it.
    """
    from rootcoz.storage import (
        UnreadableAiCredentialsError,
        get_server_ai_credential,
    )

    keys: list[str] = [primary_key or ""]
    try:
        stored = await get_server_ai_credential(provider)
    except UnreadableAiCredentialsError, sqlite3.Error, OSError, RuntimeError:
        stored = None
    keys.append(stored or "")
    for name in {
        *_ambient_api_key_vars(provider),
        *_ambient_api_key_vars(public_provider_name(provider)),
    }:
        keys.append(os.environ.get(name, "").strip())
    providers = _agent_manifest()
    if providers:
        wanted = {
            normalize_provider(provider),
            normalize_provider(public_provider_name(provider)),
        }
        provider_vars = {
            *_ambient_api_key_vars(provider),
            *_ambient_api_key_vars(public_provider_name(provider)),
        }
        for name, config in providers.items():
            if not isinstance(name, str) or not isinstance(config, dict):
                continue
            if (
                normalize_provider(name) not in wanted
                and ambient_api_key_var(name) not in provider_vars
            ):
                continue
            api_key = config.get("apiKey")
            if not isinstance(api_key, str) or not api_key:
                continue
            var = _env_reference_var(api_key)
            keys.append(os.environ.get(var, "").strip() if var else api_key.strip())
    return tuple(dict.fromkeys(key for key in keys if key))


# Friendly provider names and the exact catalog providers each may resolve to.
# One table serves route validation (:func:`resolve_catalog_pair`) and the
# reverse mapping a public surface needs: friendly aliases map to native API
# catalog IDs.
_LEGACY_PROVIDER_TARGETS: dict[str, tuple[str, ...]] = {
    "gemini": ("google",),
    "claude": ("google-vertex-claude",),
}
_PUBLIC_PROVIDER_NAMES: dict[str, str] = {
    provider_id: name
    for name, provider_ids in _LEGACY_PROVIDER_TARGETS.items()
    for provider_id in provider_ids
}


def public_provider_name(provider: str) -> str:
    """Return the public name of a catalog provider ID (identity if unknown).

    ``google-vertex-claude`` -> ``claude``; ``google`` -> ``gemini``.  Anything
    the table does not know is already public and passes through unchanged.
    """
    return _PUBLIC_PROVIDER_NAMES.get(normalize_provider(provider), provider)


# Last successful sidecar catalog.  AI calls share this with the catalog API so
# a transient refresh failure never rejects a pair already known to be valid.
_model_catalog_cache: list[dict[str, Any]] | None = None
_model_catalog_generation = 0
_model_catalog_lock = asyncio.Lock()

# Every refusal sentence starts with this marker: it is the one non-retryable
# signal (engine/core.py), the prefix the send-time mapper recognises and the
# string a log grep finds.
SESSION_REFUSAL_MARKER = "AI session refused"
# The sidecar's own limits refusal, byte for byte (sessions.js:1764-1766), the
# third whitelisted literal — forwarded verbatim because it names the fix.
_SIDECAR_LIMITS_REFUSAL = (
    "Model metadata missing reliable input/output token limits for unknown model. "
    "Declare the model in the agent-dir models.json with contextWindow and maxTokens "
    "to use it with a session API key."
)
# Static, key-free sidecar refusal literals; matched by exact string (a
# whitelist) and forwarded verbatim. Anything else stays in the server log.
_SIDECAR_REFUSAL_LITERALS = (
    "Invalid model for session API key: [REDACTED]",
    "Selected provider does not support session API key authentication",
    _SIDECAR_LIMITS_REFUSAL,
)
# Picker reason only — the 422 forwards the sidecar's literal instead.
SESSION_UNSUPPORTED_REASON = (
    "AI session refused: this model is listed by the provider but is not declared in that"
    " provider's models[] and the listing reports no token limits. Declare it in the"
    " agent-dir models.json models[] — limits are optional there, pi's defaults apply —"
    " or pick a model that is declared or lists both limits."
)

# The two variable sentences ``_session_refusal`` builds, as templates. They are
# the only source of the wording: the validator below turns each into a pattern,
# so a sidecar body that merely starts with the marker can never pass as ours.
_REFUSAL_TEMPLATES = (
    Template(
        f"{SESSION_REFUSAL_MARKER}: the provider rejected the AI credential for"
        " $pair. Check that the credential is valid for that provider, or ask an"
        " administrator to verify the provider key on the server."
    ),
    Template(
        f"{SESSION_REFUSAL_MARKER}: the session could not be created for $pair"
        " (sidecar HTTP $status). Ask an administrator to check the server log for"
        " the sidecar's reason."
    ),
)
# Fixed sentences rootcoz builds whole: the whitelisted sidecar literals and
# the picker reason.
_OWN_REFUSAL_SENTENCES = (
    *(f"{SESSION_REFUSAL_MARKER}: {literal}" for literal in _SIDECAR_REFUSAL_LITERALS),
    SESSION_UNSUPPORTED_REASON,
)
# Each variable bounded to the shape ``_session_refusal`` can put there, so a
# body cannot park free text in a variable slot and pass as our sentence.
# ``$status`` renders ``None`` when the body carried no status.
# shortcut: ``$pair`` is bounded to no-whitespace, upgrade only if a catalog
# provider or model id ever contains a space.
_REFUSAL_VARIABLES: dict[str, str] = {
    "pair": r"\S+/\S*",
    "status": r"(?:None|\d{3})",
    # A provider or model id: no whitespace, no quote — the delimiters the
    # templates wrap them in. Free text cannot fit the slot.
    "provider": r"[^'\s]+",
    "model": r"[^'\s]+",
}


def _refusal_pattern(template: Template) -> re.Pattern[str]:
    """Compile a refusal template, bounding every variable to its real shape."""
    parts = re.split(r"\$(\w+)", template.template)
    pattern = "".join(
        _REFUSAL_VARIABLES[part] if index % 2 else re.escape(part)
        for index, part in enumerate(parts)
    )
    return re.compile(f"^{pattern}$")


_OWN_REFUSAL_PATTERNS = tuple(_refusal_pattern(t) for t in _REFUSAL_TEMPLATES)


def _is_own_refusal_sentence(text: str) -> bool:
    """Whether ``text`` is a sentence rootcoz built, not a raw sidecar body.

    The prefix alone is not evidence: a non-200 body lands in ``AIResult.text``
    verbatim, so a body beginning with the marker must not be forwarded to a
    user or skip keyed redaction. Matching the whole sentence is what makes it
    ours.
    """
    sentence = (text or "").strip()
    return (
        sentence in _OWN_REFUSAL_SENTENCES
        or sentence in _own_sentences
        or any(pattern.match(sentence) for pattern in _OWN_REFUSAL_PATTERNS)
    )


# Builtin tools for AI sessions — no bash access (MANDATORY per project rules)
# Separate constants to allow independent evolution: analysis may gain tools
# (e.g. write) that chat should never have.
# Prompts must not claim shell/git — derive browse hint from filesystem tools.
_FS_BROWSE_TOOLS: tuple[str, ...] = ("read", "ls", "find", "grep")
CHAT_BUILTIN_TOOLS: tuple[str, ...] = (*_FS_BROWSE_TOOLS, "subagent")
ANALYSIS_BUILTIN_TOOLS: tuple[str, ...] = _FS_BROWSE_TOOLS
# Prompt wording for cloned repos — must match tool policy (no shell/git).
RESOURCE_REPO_BROWSE_HINT = (
    f"browse with {', '.join(_FS_BROWSE_TOOLS[:-1])}, and {_FS_BROWSE_TOOLS[-1]} only "
    "(no shell or bash execution)"
)


def normalize_provider(provider: str) -> str:
    """Normalize provider name (lowercase + strip)."""
    return (provider or "").lower().strip()


def _catalog_provider_spelling(provider_ids: Any, provider: str) -> str:
    """Adopt the catalog's exact spelling for a provider ID, case-insensitively.

    ``normalize_provider()`` lowercases built-in names, but a custom agent-dir
    provider may be registered with mixed case (e.g. ``MyGateway``). Matching
    case-insensitively and returning the catalog's spelling keeps sessions
    working with the exact ID the sidecar registered while built-in
    normalization stays intact. The comparison normalizes both sides: the input
    may already carry a spelling adopted from a cached catalog, and the
    refreshed catalog may spell the same provider differently. Zero or
    ambiguous matches (two providers differing only in case) fall through
    unchanged and fail the exact pair check downstream.
    """
    wanted = provider.lower()
    matches = {
        p for p in provider_ids if isinstance(p, str) and p and p.lower() == wanted
    }
    return next(iter(matches)) if len(matches) == 1 else provider


# Marks model IDs taken from the bundled snapshot rather than a live listing.
_SNAPSHOT_SOURCE = "snapshot"


def build_friendly_catalog(
    all_models: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Group the sidecar catalog by its exact provider identifiers."""
    result: dict[str, list[dict[str, Any]]] = {}
    for entry in all_models:
        provider, model = entry.get("provider"), entry.get("id")
        if not isinstance(provider, str) or not isinstance(model, str) or not model:
            continue
        item: dict[str, Any] = {
            "id": model,
            "name": entry.get("name") or model,
            "provider": provider,
            "source": "api",
        }
        if isinstance(entry.get("reasoning"), bool):
            item["reasoning"] = entry["reasoning"]
        result.setdefault(provider, []).append(item)
    return result


async def _cold_catalog_discovery() -> list[dict[str, Any]] | None:
    """One bounded cold-cache discovery, shared by every concurrent waiter.

    A cold cache normally means the background preload has not finished, but a
    hung sidecar never fills it. Only a timeout arms the cooldown: an error the
    sidecar answers with costs no wait, so it needs no suppression. The cache is
    left cold on both, so a recovered sidecar comes back on its own, and the
    discovery's own result is what the waiters get — not a re-read of the cache.
    """
    global _cold_catalog_retry_at
    try:
        return await asyncio.wait_for(
            _get_model_catalog(), _COLD_CATALOG_TIMEOUT_SECONDS
        )
    except TimeoutError:
        _cold_catalog_retry_at = time.monotonic() + _COLD_CATALOG_RETRY_SECONDS
        logger.warning(
            "Sidecar model catalog did not answer within %.1fs; answering without"
            " it and not retrying for %.0fs",
            _COLD_CATALOG_TIMEOUT_SECONDS,
            _COLD_CATALOG_RETRY_SECONDS,
        )
    except httpx.HTTPError, OSError, RuntimeError, ValueError, KeyError, TypeError:
        logger.warning("Unable to load the sidecar model catalog")
    return None


async def bounded_model_catalog() -> list[dict[str, Any]] | None:
    """The sidecar model catalog, waiting at most one bounded cold discovery.

    The one accessor for every surface that needs the catalog (the admin
    settings load, the provider card, the pair validators), so a hung sidecar
    cannot stall any of them on the sidecar client's own minutes-long timeout.

    A warm cache answers through the normal lookup, which returns it without
    awaiting anything. A cold one is discovered once: concurrent callers await
    the same in-flight attempt, so the second load inside a discovery pays only
    the remainder of that attempt, never a second bound. A follower awaits that
    shared result instead of taking the bounded answer: a shorter wait would
    serve it a different provider set than the load running beside it, and the
    remainder it waits for is bounded by the same 2s the first waiter pays.

    ``None`` = no answer: the attempt timed out (which also arms the cooldown)
    or one timed out moments ago. The caller decides whether that means "render
    without the catalog" or "refuse"; the cache is never filled with a
    placeholder.
    """
    global _cold_catalog_attempt
    if _model_catalog_cache is not None:
        # Kept as a call, not the cache read: an overridden catalog still wins.
        # Warm, this returns the cache without awaiting anything, so the bound
        # only ever applies to a cold cache. A future writer that invalidates
        # the cache between that check and this call re-enters the client's
        # unbounded lookup — structural only if the bound moved into the
        # client, which is why it is not attempted here (#586 r7).
        return await _get_model_catalog()
    running_loop = asyncio.get_running_loop()
    if _cold_catalog_attempt is not None and (
        _cold_catalog_attempt.done()
        # A task from another loop would never run here: drop it, retry below.
        or _cold_catalog_attempt.get_loop() is not running_loop
    ):
        _cold_catalog_attempt = None
    if _cold_catalog_attempt is None and time.monotonic() >= _cold_catalog_retry_at:
        _cold_catalog_attempt = asyncio.create_task(_cold_catalog_discovery())
    attempt = _cold_catalog_attempt
    if attempt is None:
        return None
    # Shielded: one request's cancellation must not cancel the attempt every
    # other waiter shares.
    return await asyncio.shield(attempt)


async def _get_model_catalog(*, refresh: bool = False) -> list[dict[str, Any]]:
    """Return the shared successful sidecar catalog, refreshing only when asked."""
    global _model_catalog_cache
    if _model_catalog_cache is not None and not refresh:
        return _model_catalog_cache
    async with _model_catalog_lock:
        if _model_catalog_cache is not None and not refresh:
            return _model_catalog_cache
        generation = _model_catalog_generation
        catalog = await _list_models_raw("")
        if generation != _model_catalog_generation:
            return _model_catalog_cache if _model_catalog_cache is not None else catalog
        _model_catalog_cache = catalog
        logger.debug("Loaded Pi-sidecar model catalog: %d models", len(catalog))
        return catalog


def update_model_catalog(models: list[dict[str, Any]] | None = None) -> None:
    """Replace or clear the successful catalog after model discovery refresh."""
    global _model_catalog_cache, _model_catalog_generation
    _model_catalog_generation += 1
    _model_catalog_cache = models


async def registered_provider_ids() -> set[str] | None:
    """Exact provider IDs the sidecar currently registers, or None if unavailable.

    Uses the sidecar's provider registry (``GET /providers``), not the model
    catalog: a registered provider with no current models is still registered,
    and treating it as unregistered would wrongly consolidate a case-distinct
    credential. Credential rotation uses this to decide whether a case-variant
    spelling is a registered, distinct provider (keep the credentials separate)
    or a drifted spelling of the same one (consolidate). Fails closed: a failed
    lookup, or a registry payload with any malformed entry, returns None —
    registration is unknown, never a confirmed partial set. The caller must
    treat unknown registration as "keep separate", never as evidence that a
    spelling is unregistered.
    """
    try:
        providers = await get_sidecar_client().get_providers()
    except httpx.HTTPError, OSError, RuntimeError, ValueError, KeyError, TypeError:
        logger.warning("Unable to list registered providers for credential update")
        return None
    entries = _provider_registry_entries(providers)
    if entries is None:
        logger.warning("Unable to list registered providers: unusable payload")
        return None
    return {entry["provider"] for entry in entries}


async def list_models(provider: str = "") -> list[dict[str, Any]]:
    """List sidecar catalog models, optionally for an exact provider ID."""
    catalog = await _get_model_catalog()
    provider = normalize_provider(provider)
    return [
        entry for entry in catalog if not provider or entry.get("provider") == provider
    ]


# Fallback model IDs, used only when the sidecar cannot list a provider for a
# user's own key (pi-sidecar#892: a multi-API builtin like OpenRouter is refused
# outright). This is a frozen copy of the pi-ai generated catalog at pi-ai 0.84.4
# — it is NOT refreshed at runtime, so it can lag real models badly. A
# model added upstream after that version is simply absent, which reads as "this
# model does not exist" even though typing it by hand works. Entries derived from
# it are therefore tagged `snapshot` so the UI can say so, and never presented as
# a verified or current listing. Refresh the file and this comment together.
_PI_MODEL_SUGGESTIONS: dict[str, list[str]] = json.loads(
    Path(__file__).with_name("pi_model_suggestions.json").read_text()
)


# Unambiguous auth phrases only. A bare word like "rejected" also occurs in
# unrelated failures ("model rejected by provider"), and blaming the key for
# those sends the admin after the wrong cause.
_AUTH_FAILURE_MARKERS: dict[str, int] = {
    "unauthorized": 401,
    "forbidden": 403,
    "invalid api key": 401,
    "api key is invalid": 401,
    "incorrect api key": 401,
    "authentication failed": 401,
}

# The sidecar client flattens an HTTP status into the message text, so only the
# explicit ``(HTTP 401)``/``(HTTP 403)`` suffix is evidence — never a bare digit.
_AUTH_STATUS_SUFFIX = re.compile(r"\(http\s+(401|403)\)")


def auth_failure_status(exc: BaseException | None) -> int | None:
    """HTTP status when ``exc`` says the credential was rejected, else ``None``.

    Distinguishes a bad key from every other failure: a model-discovery error
    for an unrelated reason (unusable model, provider outage) must not be
    reported as a credential rejection. Structured evidence only — an
    ``httpx.HTTPStatusError`` still in the chain, the sidecar's explicit
    ``(HTTP 401)``/``(HTTP 403)`` suffix (``Sidecar API key model discovery
    failed (HTTP 401)``, raised ``from None``), or an unambiguous auth phrase.
    """
    seen: set[int] = set()
    error = exc
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (
            401,
            403,
        ):
            return error.response.status_code
        text = str(error).lower()
        if status := _AUTH_STATUS_SUFFIX.search(text):
            return int(status.group(1))
        for marker, status_code in _AUTH_FAILURE_MARKERS.items():
            if marker in text:
                return status_code
        error = error.__cause__ or error.__context__
    return None


async def verify_ai_key(provider: str, model: str, key: str) -> str:
    """Probe a submitted key with a real sidecar turn, without storing it."""
    client = get_sidecar_client()
    session_id = None
    outcome = "inconclusive"

    def auth_error(response: httpx.Response) -> bool:
        if response.status_code == 401:
            return True
        try:
            payload = response.json()
            error = (
                str(payload.get("error", "")).lower()
                if isinstance(payload, dict)
                else ""
            )
        except ValueError:
            return False
        return any(marker in error for marker in ("invalid_api_key", "invalid api key"))

    try:
        response = await client._client.post(
            "/sessions",
            json={
                "provider": provider,
                "model": model,
                "api_key": key,
                "system_prompt": "Reply briefly.",
                "cwd": tempfile.gettempdir(),
                "tools": [],
                "thinking_level": DEFAULT_THINKING_LEVEL,
            },
            timeout=30,
        )
        if auth_error(response):
            outcome = "rejected"
        elif response.status_code in (200, 201):
            session_id = response.json()["session_id"]
            result = await client._client.post(
                f"/sessions/{quote(session_id, safe='')}/prompt",
                json={"message": "Say OK."},
                timeout=30,
            )
            if auth_error(result):
                outcome = "rejected"
            elif result.status_code == 200:
                data = result.json()
                if (
                    not data.get("error")
                    and isinstance(data.get("text"), str)
                    and data["text"].strip()
                ):
                    outcome = "accepted"
    except (
        httpx.HTTPError,
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
    ) as _exc:
        pass  # Transport and malformed responses cannot prove a key is bad.
    finally:
        if session_id:
            try:
                await client.delete_session(session_id)
            except (httpx.HTTPError, OSError, RuntimeError, ValueError) as _exc:
                logger.warning("Unable to clean up credential verification session")
        logger.info(
            "AI credential verification: provider=%s outcome=%s", provider, outcome
        )
    return outcome


async def models_for_api_key(provider: str, api_key: str) -> dict[str, Any]:
    """Ask Pi for key-scoped models and listing capability; never retain the key."""
    response = await get_sidecar_client().get_models_for_api_key(provider, api_key)
    if (
        not isinstance(response, dict)
        or type(response.get("modelListingSupported")) is not bool
        or not isinstance(response.get("models"), list)
    ):
        raise ValueError("Invalid key-scoped model discovery response")
    models = response["models"]
    if any(
        not isinstance(m, dict)
        or m.get("provider") != provider
        or not isinstance(m.get("id"), str)
        or not m["id"].strip()
        for m in models
    ):
        raise ValueError("Invalid key-scoped model discovery response")
    if not response["modelListingSupported"] and models:
        raise ValueError("Invalid key-scoped model discovery response")
    return {
        "modelListingSupported": response["modelListingSupported"],
        "models": [
            {
                "id": m["id"],
                "name": m.get("name") or m["id"],
                "provider": provider,
                # "listing" models come from the key's live listing;
                # "manifest" models only exist in the provider manifest
                # and are NOT key-verified (#350 r1: manifest-only models
                # must not enter the server pool as verified).
                "source": m.get("source") or "listing",
                # Keep only the metadata the sidecar uses to construct unknown models.
                "capabilities": {
                    field: m.get("capabilities", {}).get(field)
                    for field in ("inputTokenLimit", "outputTokenLimit")
                    if isinstance(m.get("capabilities"), dict)
                },
                **(
                    {"reasoning": m["reasoning"]}
                    if isinstance(m.get("reasoning"), bool)
                    else {}
                ),
            }
            for m in models
        ],
    }


def _sidecar_agent_dir() -> Path | None:
    """Sidecar agent dir from ``PI_SIDECAR_AGENT_DIR``; ``None`` when unset.

    The sidecar resolves the same variable at start (unset: its own ephemeral
    scratch dir, which registers no custom providers), so an unset variable
    means there is no manifest to read. Rootcoz runs in the sidecar's
    container, so the deployment env that exported a referenced API key is in
    ``os.environ`` too.
    """
    path = os.environ.get("PI_SIDECAR_AGENT_DIR", "").strip()
    return Path(path) if path else None


def _env_reference_var(reference: object) -> str | None:
    """Variable name of a models.json apiKey reference (``$VAR``/``${VAR}``)."""
    if not isinstance(reference, str):
        return None
    name = reference.strip()
    if name.startswith("${") and name.endswith("}"):
        name = name[2:-1]
    elif name.startswith("$"):
        name = name[1:]
    else:
        return None
    return name if name.isidentifier() else None


# Providers whose ambient API key variable breaks the ``<ID>_API_KEY``
# convention. Each entry is tried in order, before the convention-derived name.
# shortcut: only the google/gemini aliases are mapped — upstream also accepts
# HF_TOKEN, AI_GATEWAY_API_KEY, CLOUDFLARE_API_KEY, ...; add an entry here when
# one of those providers needs ambient resolution.
_AMBIENT_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
}


def ambient_api_key_var(provider: str) -> str:
    """Environment variable holding a provider's ambient API key.

    The convention is ``<PROVIDER_ID>_API_KEY`` with every non-alphanumeric
    character folded to ``_``: ``openai`` -> ``OPENAI_API_KEY``,
    ``my-gateway`` -> ``MY_GATEWAY_API_KEY``. Providers whose key variable
    breaks the convention are handled by :data:`_AMBIENT_KEY_ALIASES`.
    """
    name = re.sub(r"[^A-Za-z0-9]+", "_", provider).strip("_").upper()
    return f"{name}_API_KEY"


def _ambient_api_key_vars(provider: str) -> tuple[str, ...]:
    """Candidate variables for a provider, aliases first, convention last."""
    aliases = _AMBIENT_KEY_ALIASES.get(normalize_provider(provider), ())
    return tuple(dict.fromkeys((*aliases, ambient_api_key_var(provider))))


def _cached_catalog_provider_ids() -> list[str]:
    """Provider IDs in the last-known sidecar catalog, sorted (empty if none).

    Ambient credential resolution is synchronous (grant guards and page loads
    call it directly), so it resolves against ``_model_catalog_cache``, which
    the async catalog paths keep current — the same snapshot
    :func:`_catalog_public_provider_names` uses.
    """
    return sorted(
        {
            provider
            for entry in _model_catalog_cache or ()
            if isinstance(provider := entry.get("provider"), str) and provider
        }
    )


def resolve_cached_provider_spelling(provider: str) -> str:
    """Return the cached catalog's canonical spelling for *provider*, if unambiguous.

    Reads only the in-memory ``_model_catalog_cache`` snapshot and never triggers
    network discovery. Falls back to the stripped input when the cache is cold
    or has zero/ambiguous case-insensitive matches.
    """
    cleaned = (provider or "").strip()
    if not cleaned:
        return ""
    return _catalog_provider_spelling(_cached_catalog_provider_ids(), cleaned)


# Pi's own models.json tolerance, mirrored: one optional leading UTF-8 BOM,
# ``//`` line comments and trailing commas are accepted. String literals are
# left untouched, so a ``"https://host"`` value survives. Block comments are
# not pi syntax, so a manifest holding one is malformed for pi and for us.
_JSON_STRING_OR_LINE_COMMENT = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*')
_JSON_STRING_OR_TRAILING_COMMA = re.compile(r'"(?:\\.|[^"\\])*"|,(\s*[}\]])')


def _strip_manifest_comments(text: str) -> str:
    """Drop ``//`` comments and trailing commas, string literals untouched.

    The exact preparation pi applies before ``JSON.parse`` (#586), so a
    manifest pi loads parses here too — otherwise a provider the sidecar does
    authenticate is missing from the admin picker.
    """
    text = _JSON_STRING_OR_LINE_COMMENT.sub(
        lambda match: match.group(0) if match.group(0).startswith('"') else "",
        text,
    )
    return _JSON_STRING_OR_TRAILING_COMMA.sub(
        lambda match: match.group(1) if match.group(1) is not None else match.group(0),
        text,
    )


def _agent_manifest() -> dict[str, Any] | None:
    """The agent-dir ``models.json`` ``providers`` mapping, or ``None``.

    One read and one failure behaviour for every consumer: a configured agent
    dir whose manifest is missing, unreadable or unparseable is *unknown*
    (``None``), never "nothing declared". An unset ``PI_SIDECAR_AGENT_DIR``
    answers ``{}`` — there is no manifest, so nothing is declared and the
    ambient environment still supplies what it can.

    The text is prepared the way pi prepares it — a leading BOM is dropped and
    ``//`` comments and trailing commas are stripped (:func:
    `_strip_manifest_comments`) — so a manifest the sidecar loads is read here
    too, not misjudged as unparseable (#586).
    """
    agent_dir = _sidecar_agent_dir()
    if agent_dir is None:
        return {}
    try:
        content = (agent_dir / "models.json").read_text()
        prepared = _strip_manifest_comments(content.removeprefix("\ufeff"))
        if prepared != content:
            logger.debug(
                "Sidecar manifest carried a BOM, comments or trailing commas;"
                " stripped before parsing"
            )
        manifest = json.loads(prepared)
    except (OSError, ValueError) as exc:
        logger.warning(
            "Deployment provider manifest unreadable (%s); keeping captured"
            " key-scoped listings",
            exc,
            exc_info=True,
        )
        return None
    providers = manifest.get("providers") if isinstance(manifest, dict) else None
    if not isinstance(providers, dict):
        return {}
    # pi validates the whole file against ModelsConfigSchema (``apiKey`` is an
    # optional *string*) and falls back to an EMPTY provider map, so one
    # non-string ``apiKey`` drops every provider — for us too (#586).
    if any(
        isinstance(config, dict)
        and "apiKey" in config
        and not isinstance(config["apiKey"], str)
        for config in providers.values()
    ):
        logger.warning(
            "Deployment provider manifest declares a non-string apiKey;"
            " pi rejects the file, so no provider is declared"
        )
        return {}
    return providers


def _manifest_declared_provider_ids(providers: Mapping[str, Any]) -> set[str]:
    """Lowercase IDs of the manifest entries that carry an ``apiKey``.

    A literal key and a ``$VAR`` reference both mean the sidecar holds that
    provider's credential, so :func:`deployment_provider_credentials` leaves it
    out of its own map: that credential is not Rootcoz's to resolve or report.
    A key-less entry (``modelOverrides`` only) declares no key — it changes
    model metadata and nothing else (#389).
    """
    return {
        provider.lower()
        for provider, config in providers.items()
        if isinstance(provider, str)
        and isinstance(config, dict)
        and config.get("apiKey")
    }


def _is_key_scoped_provider(config: object) -> bool:
    """The one ``trustKeyScopedListing`` read."""
    return isinstance(config, dict) and config.get("trustKeyScopedListing") is True


def _manifest_api_key_resolves(api_key: object) -> bool:
    """Whether an entry's ``apiKey`` authenticates anything right now.

    A literal key does. A ``$VAR``/``${VAR}`` reference does only when the
    variable is set to a nonempty value — unset, the sidecar cannot
    authenticate the provider, and :func:`deployment_provider_credentials`
    skips the same entry for the same reason (#586).
    """
    if not isinstance(api_key, str) or not api_key:
        return False
    var = _env_reference_var(api_key)
    return var is None or bool(os.environ.get(var, "").strip())


def _manifest_credential_provider_ids(providers: Mapping[str, Any]) -> set[str]:
    """Declared IDs of the manifest entries that hold an available key.

    :func:`_manifest_declared_provider_ids` narrowed to a key that can
    authenticate now (:func:`_manifest_api_key_resolves`): this is the
    membership the admin picker and the Server providers card report, so an
    unresolvable ``$VAR`` gets no checkbox that a save would then enforce.

    Each ID keeps the manifest's own casing: the runtime resolves a provider by
    its exact ID, so a declared ``MyProvider`` must not be shown as
    ``myprovider`` (#586). Every comparison still lowercases both sides.
    """
    return {
        provider
        for provider, config in providers.items()
        if isinstance(provider, str)
        and isinstance(config, dict)
        and _manifest_api_key_resolves(config.get("apiKey"))
    }


# Sentinel for "the caller supplied no models.json manifest".
_UNREAD_MANIFEST: Any = object()


def sidecar_declared_provider_ids(manifest: Any = _UNREAD_MANIFEST) -> set[str]:
    """IDs of the providers the sidecar's own config authenticates, as declared.

    A ``models.json`` entry carrying an ``apiKey`` — a literal key, or a
    ``$VAR`` reference whose variable is set — is the key the sidecar serves
    with, so such a provider does hold a server credential even though nothing
    is stored and :func:`deployment_provider_credentials` reports no map entry
    for it (that map is only what Rootcoz resolves itself). The admin picker
    must offer it (#586), or saving any restriction silently blocks it. An
    unset reference is not a credential the sidecar can use, so it is not
    offered.

    ``manifest`` is the already-read ``providers`` mapping when the caller read
    it (:func:`server_credential_sources`), so a page load reads the file once.
    The IDs keep the manifest's casing; every caller matches case-insensitively.

    Names only, never key material. An unset agent dir declares nothing; an
    unreadable one is already reported by :func:`_agent_manifest`, and the
    stored and deployment sources still answer.
    """
    providers = _agent_manifest() if manifest is _UNREAD_MANIFEST else manifest
    return _manifest_credential_provider_ids(providers or {})


def _manifest_session_models() -> dict[str, set[str]]:
    """Declared model ids per flagged provider: ``{lowercase provider: {ids}}``.

    Membership-only input: the value is the set of ids, so no manifest entry
    (its ``apiKey``, ``baseUrl`` or limits) ever leaves this function, and
    nothing here is logged. A flagged provider declaring no ``models[]``
    contributes no map at all — with no declared id there is nothing to
    discriminate, and one flag is never a blanket block.
    """
    declared: dict[str, set[str]] = {}
    for provider, config in (_agent_manifest() or {}).items():
        if not isinstance(provider, str) or not _is_key_scoped_provider(config):
            continue
        models = config.get("models")
        ids = {
            entry["id"]
            for entry in (models if isinstance(models, list) else ())
            if isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and entry["id"]
        }
        if ids:
            declared[provider.lower()] = ids
    return declared


def _entry_limits(entry: Mapping[str, Any]) -> tuple[int, int] | None:
    """The entry's captured ``(input, output)`` token limits, when both are usable.

    ``None`` for absent, partial, non-integer or out-of-range limits. The one
    limits predicate: the pool filter and the picker mark share it and differ
    only in how they treat *absence*.
    """
    capabilities = entry.get("capabilities")
    if not isinstance(capabilities, Mapping):
        return None
    limits = (capabilities.get("inputTokenLimit"), capabilities.get("outputTokenLimit"))
    if any(type(value) is not int or not 0 < value <= 2**53 - 1 for value in limits):
        return None
    return cast(tuple[int, int], limits)


def _mark_session_support(
    provider: str,
    entry: dict[str, Any],
    declared: Mapping[str, set[str]],
    *,
    mark_on: dict[str, Any] | None = None,
) -> None:
    """Mark one key-scoped listing entry session-capable, or say why not.

    The sidecar's own two clauses: the id is declared in the provider's
    manifest ``models[]`` (it is then on the runtime and resolves before the
    limits check), or the captured row carries both limits. A provider with no
    declared ids and an unflagged provider are left exactly as they are.

    ``mark_on`` writes the mark on another row: a user's discovery entry holds
    the ``capabilities``, the merged pair row is what the API answers with.
    """
    allowed = declared.get(provider.lower())
    if allowed is None:
        return
    target = entry if mark_on is None else mark_on
    if entry.get("id") in allowed or _entry_limits(entry) is not None:
        target["session_supported"] = True
        # A re-mark replaces the verdict, reason included.
        target.pop("session_unsupported_reason", None)
    else:
        target["session_supported"] = False
        target["session_unsupported_reason"] = SESSION_UNSUPPORTED_REASON


def deployment_provider_credentials(
    manifest: Any = _UNREAD_MANIFEST,
) -> dict[str, str] | None:
    """Deployment-env keys of the providers the server can list models with.

    Two sources, both of which leave the provider with no stored server key,
    so the add/rotate capture (#350) never runs for it — its live key-scoped
    listing has to be captured with the env-resolved key instead (#372):

    1. A custom provider whose ``models.json`` ``apiKey`` is an environment
       reference (``"$VAR"`` / ``"${VAR}"``), flagged
       ``trustKeyScopedListing``. Only flagged providers count: the flag is
       what makes the listing trustworthy for a custom host, and the sidecar
       honors it solely from the admin-controlled manifest.
    2. A sidecar-registered provider (the last-known catalog) authenticated
       from the ambient environment: the variable named by
       :func:`ambient_api_key_var` — ``openai`` with ``OPENAI_API_KEY`` set.
       A provider whose manifest entry carries an ``apiKey`` (literal or
       reference) is skipped here: that is the key the sidecar uses. Merely
       *mentioning* a provider is not declaring its key — an entry holding
       only ``modelOverrides`` (or any other key-less content) changes model
       metadata, it does not authenticate anything, so pi's own environment
       resolution still applies (#389).

    Unset/empty variables and literal keys are skipped. Key material is never
    logged — provider names only, at DEBUG so a page-load read does not log
    the same names on every request.

    ``None`` means "unknown": the raw answer a caller must not act on. It is
    returned when a configured agent dir did not yield a readable manifest
    right now — the file is missing (atomic replace, mount blip), unreadable,
    or unparseable — and also while the catalog is cold (``None``), since
    ambient eligibility is then unknown rather than empty: startup, a refresh
    in flight, or a failed ``list_models()`` must never look like "no provider
    is eligible" (#376). Unknown is never "nothing is eligible": a caller must
    keep whatever it captured before, so ambient resolution is skipped too
    rather than reporting an empty-capture pass. An empty dict is a
    successful read of a warm catalog that resolved no credential.

    ``manifest`` is the already-read ``providers`` mapping when the caller read
    it (:func:`server_credential_sources`), so one page load reads the file
    once; omitted, this function reads it itself.
    """
    if _model_catalog_cache is None:
        # Only a warm catalog may produce an ambient-derived map (#376): an
        # unwarmed one cannot answer the ambient half of this resolve.
        logger.debug(
            "Sidecar model catalog not loaded yet; deployment credentials unknown"
        )
        return None
    resolved: dict[str, str] = {}
    providers = _agent_manifest() if manifest is _UNREAD_MANIFEST else manifest
    if providers is None:
        # A configured agent dir without a readable manifest is unknown,
        # not "no eligible providers" (#376): the caller would sweep every
        # captured deployment listing away over a transient blip.
        return None
    # Only an entry that supplies a key owns it; a key-less entry
    # (``modelOverrides`` only) leaves the key to the ambient env.
    declared = _manifest_declared_provider_ids(providers)
    for provider, config in providers.items():
        if not isinstance(provider, str) or not isinstance(config, dict):
            continue
        if not _is_key_scoped_provider(config):
            continue
        var = _env_reference_var(config.get("apiKey"))
        key = os.environ.get(var, "").strip() if var else ""
        if not key:
            logger.debug(
                "Deployment credential unavailable for provider=%s (%s unset)",
                provider,
                var or "no env reference",
            )
            continue
        resolved[provider] = key
    ambient: list[str] = []
    for provider in _cached_catalog_provider_ids():
        if provider.lower() in declared:
            continue
        for var in _ambient_api_key_vars(provider):
            key = os.environ.get(var, "").strip()
            if key:
                resolved[provider] = key
                ambient.append(provider)
                break
    if ambient:
        logger.debug(
            "Ambient deployment credentials resolved for providers: %s", sorted(ambient)
        )
    logger.debug("Deployment credentials resolved for providers: %s", sorted(resolved))
    return resolved


def _listing_entry_usable(entry: dict[str, Any]) -> bool:
    """A discovered entry is usable unless it declares broken capability limits.

    pi-sidecar reports no capabilities for key-scoped discovery, so absence
    must stay usable. A limit that is declared but partial, non-integer, or
    beyond the safe range breaks token math and must not reach the pool.
    """
    limits = entry.get("capabilities")
    limits = limits if isinstance(limits, Mapping) else {}
    declared = [limits.get(field) for field in ("inputTokenLimit", "outputTokenLimit")]
    if all(value is None for value in declared):
        return True
    # Any declared limit must be a complete, valid pair — the same bounds
    # _entry_limits applies (absence is the only thing they disagree on).
    return _entry_limits(entry) is not None


async def scoped_models() -> dict[str, list[dict[str, Any]]]:
    """Return models usable by the active user or server, with source per pair."""
    return (await ai_catalog.load_scoped_catalog(ai_username.get())).providers


async def resolve_catalog_pair(provider: str, model: str) -> tuple[str, str]:
    """Validate an exact pair, retaining only unambiguous legacy routes."""
    return (await ai_catalog.resolve_ai_selection(provider, model)).as_pair()


class SessionCreationRefused(RuntimeError):
    """A sidecar 4xx refusal at session creation, carrying its mapped sentence."""


def _is_sessions_creation_failure(text: str) -> bool:
    """Match httpx's keyless ``Client error '4xx …' for url '…/sessions'`` text.

    The URL is matched inside the message — ``str(httpx.HTTPStatusError)`` is two
    lines — and ``[^']*`` cannot cross the closing quote, so a 4xx on
    ``/sessions/<id>/prompt`` is never a creation failure.
    """
    return "client error '4" in text.casefold() and bool(
        re.search(r"for url '[^']*/sessions'", text)
    )


def _is_rate_limited(text: str) -> bool:
    """Whether a failure is a 429, the one transient status a refusal never is.

    Rate limiting resolves itself, so it must keep the retry classifier
    retrying (``engine.core._NON_RETRYABLE_AI_ERRORS``): it is never admitted as
    a refusal, whatever shape it arrives in.
    """
    return bool(re.search(r"(?:Client error '|HTTP )429\b", text))


def _is_refusal_text(text: str) -> bool:
    """The one admission predicate: the three shapes a refusal can take.

    The marker (our own sentence), the library's **whole** creation prefix
    (never the bare ``(HTTP 4`` form, which health, model-discovery and prompt
    bodies carry too), or the keyless httpx shape. Shared by the analysis
    matcher and the chat-send mapper so the two cannot classify differently.
    A 429 is excluded: a transient limit is not a refusal.
    """
    text = text or ""
    if _is_rate_limited(text):
        return False
    return (
        text.lstrip().startswith(SESSION_REFUSAL_MARKER)
        or "Sidecar session creation failed (HTTP 4" in text
        or _is_sessions_creation_failure(text)
    )


def _sidecar_failure_parts(
    *, status: int | None = None, text: str = ""
) -> tuple[int | None, str]:
    """Split a sidecar failure into ``(status, detail)``.

    ``detail`` is internal-only: every caller compares it against
    ``_SIDECAR_REFUSAL_LITERALS`` and then drops it — the raw-text fallback can
    hold a whole response body, so it is never logged, stored or returned.
    """
    text = (text or "").strip()
    if status is None:
        found = re.search(r"Client error '(\d{3})", text) or re.search(
            r"HTTP (\d{3})\)", text
        )
        status = int(found.group(1)) if found else None
    try:
        parsed = json.loads(text)
    except ValueError, TypeError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
        return status, parsed["error"]
    detail = text.removeprefix(f"Sidecar session creation failed (HTTP {status}): ")
    # A sentence rootcoz already built is re-derived from its own cause text, so
    # mapping one twice stays byte-identical instead of double-prefixing it.
    return status, detail.removeprefix(f"{SESSION_REFUSAL_MARKER}: ")


# Creation statuses that are transient: a retry may succeed, so they never
# become a refusal sentence (which the engine treats as non-retryable). Request
# timeout (408), too early (425) and rate limit (429) are the only three 4xx a
# retry can fix; every other 4xx is the sidecar refusing the call as sent, so
# mapping it to a refusal—and stopping there—is right.
_TRANSIENT_SESSION_STATUSES = frozenset({408, 425, 429})


def _session_refusal(status: int | None, body: str, provider: str, model: str) -> str:
    """Build the refusal sentence for a cause; the body itself is never echoed.

    One sentence, one audience: nothing here depends on whose credential failed,
    because a job's stored error is read by viewers who are not the caller.
    """
    if body in _SIDECAR_REFUSAL_LITERALS:
        sentence = f"{SESSION_REFUSAL_MARKER}: {body}"
    elif status in (401, 403):
        sentence = _REFUSAL_TEMPLATES[0].substitute(pair=f"{provider}/{model}")
    else:
        sentence = _REFUSAL_TEMPLATES[1].substitute(
            pair=f"{provider}/{model}", status=status
        )
    # Registered at the one place a refusal sentence is built, so the matcher can
    # trust this process's own wording instead of a shape a body could copy.
    return _register_own_sentence(sentence)


def _session_refusal_for(
    exc: httpx.HTTPStatusError, provider: str, model: str
) -> SessionCreationRefused | None:
    """Map a sidecar 4xx at session creation; ``None`` for any other status.

    A 408, 425 or 429 is excluded: a timeout or a rate limit resolves itself, so
    the call is left retryable instead of one becoming a permanent refusal.
    """
    status = exc.response.status_code
    if not 400 <= status < 500 or status in _TRANSIENT_SESSION_STATUSES:
        return None
    derived, detail = _sidecar_failure_parts(status=status, text=exc.response.text)
    return SessionCreationRefused(_session_refusal(derived, detail, provider, model))


async def _create_with_refusal_mapping(
    create: Callable[[], Awaitable[str]], provider: str, model: str
) -> str:
    """Create a session, mapping a sidecar 4xx to a user-actionable refusal."""
    try:
        return await create()
    except httpx.HTTPStatusError as exc:
        refusal = _session_refusal_for(exc, provider, model)
        if refusal is None:
            raise
    # Built inside the except, raised outside it: __context__ would keep the body.
    raise refusal


_CHAT_THINKING_CAP_EXCEEDED_ERROR = (
    "Chat session thinking level exceeds current limit; Start a new chat"
)

# Status-free failures rootcoz writes itself. Each sentence *is* the recovery
# step, so the chat mapper forwards it verbatim; anything else without a status
# is a provider/library text and is replaced instead of echoed.
_ROOTCOZ_ACTIONABLE_ERRORS = (
    "AI session unavailable",
    "Chat credential unavailable; Start a new chat",
    _CHAT_THINKING_CAP_EXCEEDED_ERROR,
    "Server provider access requires an administrator grant",
)
# The two variable sentences, matched whole with every slot bounded: a sidecar
# body that merely *starts* like one of them is not ours, so it is replaced
# instead of being forwarded to a chat user.
_ROOTCOZ_ACTIONABLE_PATTERNS = (
    _refusal_pattern(_INACTIVE_PROVIDER_TEMPLATE),
    _refusal_pattern(_EXCLUDED_MODEL_TEMPLATE),
)


def _is_rootcoz_actionable_error(text: str) -> bool:
    """Whether a status-free failure is one of rootcoz's own recovery messages.

    Only a whole sentence counts, and a sentence this process built is admitted
    by the registry — a body can copy the wording but was never built here, so
    an identifier that outgrows a bounded slot still keeps its guidance, and a
    copied body still matches nothing. The bounded-slot patterns remain for a
    sentence reconstructed from a stored report (another process, or evicted).
    """
    return (
        text in _ROOTCOZ_ACTIONABLE_ERRORS
        or text in _own_sentences
        or any(pattern.match(text) for pattern in _ROOTCOZ_ACTIONABLE_PATTERNS)
    )


_PROVIDER_AUTH_ERROR_MARKERS: tuple[str, ...] = (
    "authentication required",
    "not authenticated",
    "not logged in",
    "invalid api key",
    "invalid_api_key",
    "incorrect api key",
    "api key rejected",
    "api key not valid",
    "api key was reported as leaked",
    "api key has expired",
    "api key expired",
    "api key revoked",
    "api key disabled",
    "api key is disabled",
    "invalid subscription key",
    "invalid x-api-key",
    "api_key_invalid",
    "authentication_error",
)
# Explicit HTTP 401 status shapes only — avoids matching incidental numbers like
# context-overflow token counts ("Requested 401.", "401 tokens"), latencies
# ("401 ms"), URL path segments ("/sessions/401/prompt"), or IDs ("req-401"),
# while accepting structured JSON fields like {"statusCode":401} and {"code":"401"}.
_HTTP_401_RE = re.compile(
    r"(?:"
    r"^(?:(?:[a-z]+\s+)?error\s*:\s*)?401(?=$|[\s:,{(])(?!\s*(?:ms|s|sec|seconds?|tokens?|bytes?|chars?|lines?|items?)\b)"
    r"|(?:http(?:/\d(?:\.\d)?)?\s+|[\"']?(?:status(?:[\s_]?code)?|error[\s_]?code|code)[\"']?\s*[:=]\s*[\"']?|(?:status(?:[\s_]?code)?|error[\s_]?code)\s+|client error\s+')401(?:\b|[\"'])"
    r"|\b401\s+(?:unauthorized|authentication|invalid|incorrect|forbidden|access denied)\b"
    r")"
)
_UNAUTHORIZED_ERROR_RE = re.compile(
    r"(?:"
    r"^(?:(?:[a-z]+\s+)?error\s*:\s*)?unauthorized(?=$|[\s:.,!])"
    r"|(?:401|http|status|code|error)[\"':=\s]+unauthorized\b"
    r"|\bunauthorized\s+(?:access|request|client|key|token|credentials?)\b"
    r")"
)


def _is_provider_auth_clause(clause: str) -> bool:
    """Evaluate a single diagnostic clause for provider auth failure."""
    cleaned = clause.strip()
    if not cleaned:
        return False
    return (
        any(marker in cleaned for marker in _PROVIDER_AUTH_ERROR_MARKERS)
        or bool(_HTTP_401_RE.search(cleaned))
        or bool(_UNAUTHORIZED_ERROR_RE.search(cleaned))
    )


def _is_provider_auth_error(lower_detail: str) -> bool:
    """Match upstream provider 401 / invalid API key authentication failures."""
    return any(
        _is_provider_auth_clause(clause) for clause in re.split(r"[;\n]+", lower_detail)
    )


def format_chat_ai_user_error(
    response_text: str,
    *,
    is_admin: bool = False,
    ai_provider: str = "",
    ai_model: str = "",
    credential_source: str | None = None,
) -> str:
    """Map raw sidecar/AI errors to user-friendly chat messages.

    Avoid matching the URL path ``/sessions`` as a lost chat session.

    A session refusal is delegated to :func:`_session_refusal`, so the
    start-time ``422`` and this send-time message carry byte-identical
    sentences. Output is always a sentence rootcoz constructs: the text this
    was handed selects a cause and is then dropped, never echoed.
    """
    text = (response_text or "").strip()
    if not text:
        return "AI call failed. Please try again."
    # Our own sentence is final and outranks every marker check below:
    # re-deriving its cause would lose the status a 401 sentence no longer
    # carries.
    if _is_own_refusal_sentence(text):
        return text
    lower = text.lower()

    # True lost-session cases from sidecar ("Session <id> not found"), not URL paths
    if _is_lost_session_error(lower):
        return "AI session expired. Please try sending your message again."

    # A creation refusal: the admitted text selects a cause and is dropped, and
    # the admission is the one predicate, so a mid-chat prompt 4xx, a health or
    # a discovery 4xx is not dressed up as "the session could not be created".
    status, detail = _sidecar_failure_parts(text=text)
    if detail in _SIDECAR_REFUSAL_LITERALS or _is_refusal_text(text):
        return _session_refusal(status, detail, ai_provider, ai_model)
    # A status-free failure rootcoz wrote itself carries the fix — start a new
    # chat, ask for a grant — so it must not be replaced by "please try again".
    if _is_rootcoz_actionable_error(text):
        return text

    if _is_provider_auth_error(lower):
        label = resolve_cached_provider_spelling(ai_provider) or "AI"
        if credential_source == "user":
            return (
                f"{label} authentication failed. Check your API key in "
                "Profile Settings."
            )
        if not is_admin:
            return f"{label} authentication failed. Contact an administrator."
        return (
            f"{label} authentication failed. Check provider credentials in "
            "Server Settings → AI & Workflows → Server providers."
        )
    return "AI call failed. Please try again."


def _collapse_failed_turn_signal(result: AIResult) -> AIResult:
    """Collapse a failed turn to fixed retry/auth signals without echoing raw text."""
    # Prefer the explicit diagnostic error when supplied: partial assistant text
    # emitted before a transient failure can quote example errors (such as
    # `{"statusCode":401}`) that are not the failure cause.
    diagnostic = (result.error or "").strip() or (result.text or "").strip()
    lower = diagnostic.lower()
    text = (
        "session not found"
        if _is_lost_session_error(lower)
        else "authentication required"
        if _is_provider_auth_error(lower)
        else "AI call failed"
    )
    return replace_ai_result(result, text=text, error=text if result.error else None)


def _is_lost_session_error(lower_detail: str) -> bool:
    """Match sidecar lost-session errors ("Session <id> not found"), not URL paths."""
    return "session not found" in lower_detail or (
        "not found" in lower_detail
        and "session" in lower_detail
        and "/sessions" not in lower_detail
    )


def _redact_key_echo(text: str | None, key: str | None) -> str | None:
    """Remove predictable renderings of a key from successful AI output."""
    if text is None or not key:
        return text
    # Legacy short keys are not safe for global replacement; never expose their output.
    if len(key) < _MIN_SAFE_REDACT_KEY:
        return "[REDACTED]"
    encoded = key.encode()
    variants = {
        key,
        quote(key, safe=""),
        quote(key, safe="").lower(),
        json.dumps(key, ensure_ascii=True)[1:-1],
        base64.b64encode(encoded).decode(),
        base64.urlsafe_b64encode(encoded).decode(),
    }
    variants |= {v.rstrip("=") for v in variants if v.endswith("=")}
    variants |= {v.replace("/", "\\/") for v in variants if "/" in v}
    for value in sorted(variants, key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    return text


def _redact_key_echoes(text: str | None, keys: Sequence[str]) -> str | None:
    """Apply :func:`_redact_key_echo` for every candidate key."""
    for key in keys:
        text = _redact_key_echo(text, key)
    return text


def _redact_pipeline(text: str, redact_keys: Sequence[str]) -> str:
    """The one ordered redaction sequence behind every printable AI diagnostic.

    ``_scrub_answer`` (a stored answer, never cut, line breaks kept) and
    ``_sanitize_diagnostic`` (an error or warning, bounded to
    ``MAX_ERROR_DETAIL_LENGTH`` and flattened to one line) differ only in what
    they do around this — never in the sequence itself.
    """
    text = _ANSI_SEQUENCE_RE.sub(" ", text)
    text = _LINE_BREAK_RE.sub("\n", text)
    # A separator stays a separator: a whitespace-ish character that is not
    # printable (tab, vertical tab, NBSP, \x1c…) becomes one space, so a tabbed
    # log excerpt never reads as one glued word. ``\n`` and printable text —
    # indentation included — are kept as written, and a non-printable that is not
    # whitespace (a zero-width mark) is still dropped, not turned into a space.
    kept: list[str] = []
    for char in text:
        if char == "\n" or char.isprintable():
            kept.append(char)
        elif char.isspace() and (not kept or kept[-1] != " "):
            kept.append(" ")
    text = "".join(kept)
    for key in redact_keys:
        text = _redact_api_key(text, key)
    text = _redact_key_echoes(text, redact_keys) or ""
    text = redact_urls_in_text(text)
    # Function-local on purpose: `rootcoz.feedback` imports `rootcoz.config`, which
    # imports `normalize_provider` from THIS module at module scope (and feedback
    # itself imports ai_client), so a module-scope import here is a cycle. This
    # edge is the only ai_client -> feedback import, and it stays lazy.
    from rootcoz.feedback import scrub_sensitive_data

    return scrub_sensitive_data(text)


def _scrub_answer(text: str | None) -> str:
    """Redact a stored answer and keep it whole — a cut answer hides the failure.

    The answer keeps its own line breaks (the report renders ``details`` with
    ``whitespace-pre-wrap``) and is never sliced and never replaced by
    ``"[error detail omitted]"``, so a long narrated peer answer survives intact.
    ``_redact_pipeline`` drops ANSI sequences and non-printables (a separator
    becomes a space); nothing is cut here.
    """
    return _redact_pipeline(text or "", ())


def _sanitize_diagnostic(
    text: str | None, redact_keys: Sequence[str] = ()
) -> str | None:
    """Bound, redact and flatten an ``error``/``warning`` detail; never an answer.

    The bound is applied *before* scrubbing: with keys in hand an over-long
    detail is replaced whole (it may hold a key suffix no redaction can see),
    without keys it is cut to ``MAX_ERROR_DETAIL_LENGTH``.
    """
    if text is None:
        return None
    if len(text) > MAX_ERROR_DETAIL_LENGTH:
        if redact_keys:
            return "[error detail omitted]"
        text = text[:MAX_ERROR_DETAIL_LENGTH]
    return single_line_diagnostic(_redact_pipeline(text, redact_keys))


# The three non-dataclass attributes every ``AIResult`` copy must carry over.
_AI_RESULT_DYNAMIC_ATTRIBUTES = (
    "transcript_session_id",
    "credential_source",
    "stop_reason",
    "thinking_level",
    "_created_thinking_level",
    "_created_backup_locked",
)


def replace_ai_result(result: AIResult, **changes: Any) -> AIResult:
    """Copy an ``AIResult`` keeping the dynamic attributes dataclasses drop."""
    updated = replace(result, **changes)
    for attribute in _AI_RESULT_DYNAMIC_ATTRIBUTES:
        value = getattr(result, attribute, None)
        if value is not None:
            setattr(updated, attribute, value)
    return updated


def format_ai_diagnostic(result: AIResult) -> str:
    """One credential-free, bounded, printable line describing a failed turn."""
    detail = (
        _sanitize_diagnostic((result.error or result.text or "").strip(), ())
        or "AI call failed"
    )
    if (
        result.status_code not in (None, 200)
        and not _is_own_refusal_sentence(detail)
        and str(result.status_code) not in detail
    ):
        detail = f"HTTP {result.status_code}: {detail}"
    return detail


async def _call_with_safe_error(
    sidecar_call: Any,
    *args: Any,
    redact_key: str | None = None,
    redact_keys: Sequence[str] = (),
    credential_source: Literal["user", "server"] | None = None,
    **kwargs: Any,
) -> AIResult:
    """Keep sidecar credential-bearing errors out of caller logs and tracebacks.

    Four outcomes, one per credential source (see the outcome x source matrix):
    a user-keyed failure keeps the fixed retry/auth signal, a server failure keeps
    its sanitized cause, and a completed turn keeps its whole answer either way.
    """
    effective_source: Literal["user", "server"] = (
        credential_source
        if credential_source is not None
        else "user"
        if redact_key is not None
        else "server"
    )
    all_keys = tuple(
        dict.fromkeys(
            key
            for key in ((redact_key,) if effective_source == "user" else redact_keys)
            if key
        )
    )
    try:
        result = await sidecar_call(*args, **kwargs)
        # Already our sentence (a refusal raised inside the call): re-deriving its
        # cause here would drop the status a 401 sentence no longer carries and
        # answer "sidecar HTTP None".
        if not result.success and _is_own_refusal_sentence(result.text or ""):
            return result
        # A session refusal keeps its sentence: checked before the source
        # branches, which would otherwise leave the library's text or blank it.
        if not result.success and _is_refusal_text(
            f"{result.text or ''} {result.error or ''}"
        ):
            status, detail = _sidecar_failure_parts(text=result.text or "")
            sentence = _session_refusal(
                status,
                detail,
                str(kwargs.get("ai_provider") or ""),
                str(kwargs.get("ai_model") or ""),
            )
            return replace_ai_result(result, text=sentence, error=sentence)
        # A caller that declares neither a source nor a key has no redaction
        # context to apply (direct/legacy callers): leave its wording untouched.
        if credential_source is None and redact_key is None and not redact_keys:
            return result
        if result.success:
            if effective_source == "user":
                # Never echo an untrusted user-key provider error body.
                text = _redact_key_echo(result.text, redact_key)
                error = (
                    "Transient AI provider error during completed turn"
                    if result.error
                    else None
                )
            else:
                # A server answer is kept whole; only the diagnostic is bounded.
                text = _redact_key_echoes(result.text, all_keys)
                error = (
                    _sanitize_diagnostic(result.error, all_keys)
                    if result.error
                    else None
                )
            if text == result.text and error == result.error:
                return result
            return replace_ai_result(result, text=text, error=error)
        if effective_source == "user":
            if redact_key is None:
                return result
            # Encoded keys (URL, JSON, base64) and rotated keys cannot be safely
            # removed by literal replacement. Keep only fixed retry/auth signals.
            return _collapse_failed_turn_signal(result)
        # Server: keep the cause, bounded, redacted and printable.
        text = _sanitize_diagnostic(result.text, all_keys) or "AI call failed"
        error = _sanitize_diagnostic(result.error, all_keys) if result.error else None
        if text == result.text and error == result.error:
            return result
        return replace_ai_result(result, text=text, error=error)
    except Exception as exc:
        if credential_source is None and redact_key is None:
            raise
        if effective_source == "user" and redact_key is None:
            raise
        # Raise outside the except block; __context__ would retain the raw error.
        safe_type = (
            type(exc)
            if type(exc) in (ValueError, RuntimeError, OSError, TimeoutError, TypeError)
            else RuntimeError
        )
        # Server: keep the (bounded, redacted, printable) cause even when no key
        # is known — sanitizing needs no key, and withholding it only hides why
        # the call failed (#569).
        safe_detail = (
            _sanitize_diagnostic(str(exc), all_keys)
            if effective_source == "server"
            else None
        )
        safe_text = f"{type(exc).__name__}: sidecar call failed"
        if safe_detail:
            safe_text = f"{type(exc).__name__}: {safe_detail}"
    raise safe_type(safe_text)


async def _create_sidecar_session_raw(
    client: SidecarClient,
    *,
    provider: str,
    model: str,
    system_prompt: str,
    cwd: str | None = None,
    api_key: str | None = None,
    agent_dir: Any = None,
    custom_tools: Any = None,
    tools: Any = None,
    extra_allowed_dirs: Sequence[Path] | None = None,
    thinking_level: str | None = None,
    max_thinking_level: str | None = None,
    disable_backup_models: bool = False,
) -> str:
    """Create one sidecar session; a keyed one never goes through the library.

    ``pi_sidecar_client.SidecarClient.create_session`` logs raw (and base64-keyed)
    error bodies on an HTTP failure, so every keyed session — user or server —
    POSTs ``/sessions`` itself and maps refusals in ``_create_with_refusal_mapping``.
    Real ``SidecarClient`` instances also POST ``/sessions`` directly for unkeyed
    sessions so the sidecar's effective clamped ``thinking_level`` is captured
    and checked against ``max_thinking_level`` (preventing always-on reasoning
    models from exceeding ``free_models_max_thinking_level``).
    """
    from rootcoz.engine.workspace_guard import (
        install_workspace_path_guard,
        needs_workspace_path_guard,
    )

    if needs_workspace_path_guard(tools):
        if not cwd:
            raise ValueError(
                "Dedicated workspace cwd is required when filesystem or subagent tools are enabled"
            )
        install_workspace_path_guard(
            Path(cwd), extra_allowed_dirs=extra_allowed_dirs or ()
        )
    effective_thinking_level = normalize_thinking_level(thinking_level)
    backup_locked = bool(
        disable_backup_models or max_thinking_level is not None or api_key is None
    )
    session_body: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "system_prompt": system_prompt,
        "cwd": cwd or tempfile.gettempdir(),
        "thinking_level": effective_thinking_level,
    }
    if disable_backup_models or max_thinking_level is not None:
        # Disable sidecar backup-model failover on server/free-capped sessions so
        # a failed primary turn cannot switch to an unchecked backup model whose
        # minimum thinking level exceeds free_models_max_thinking_level.
        session_body["backup_models"] = []
    for field, value in (
        ("agent_dir", agent_dir),
        ("custom_tools", custom_tools),
        ("tools", tools),
    ):
        if value is not None:
            session_body[field] = value

    async def _finalize_created(sid: str, reported_level: object) -> str:
        if isinstance(reported_level, str) and reported_level in THINKING_LEVELS:
            applied = reported_level
        elif _catalog_model_reasoning(provider, model) is False:
            applied = DEFAULT_THINKING_LEVEL
        else:
            applied = effective_thinking_level
        if max_thinking_level is not None:
            cap = normalize_thinking_level(max_thinking_level)
            if THINKING_LEVELS.index(applied) > THINKING_LEVELS.index(cap):
                try:
                    await delete_ai_session(client, sid)
                except httpx.HTTPError, OSError, RuntimeError, ValueError:
                    logger.warning("Unable to clean up over-cap AI session %s", sid)
                raise SessionCreationRefused(
                    f"{SESSION_REFUSAL_MARKER} model {provider}/{model} requires "
                    f"minimum thinking_level '{applied}', which exceeds "
                    f"free_models_max_thinking_level '{cap}'"
                )
        _remember_session_thinking_level(sid, applied, backup_locked=backup_locked)
        return sid

    if api_key is None:
        if type(client) is SidecarClient:
            sidecar_provider, sidecar_model = _map_provider_model(provider, model, None)
            http_body = {
                **session_body,
                "provider": sidecar_provider,
                "model": sidecar_model,
            }
            reported_unkeyed: list[object] = []

            async def create_unkeyed() -> str:
                response = await client._client.post("/sessions", json=http_body)
                response.raise_for_status()
                payload = response.json()
                reported_unkeyed.append(payload.get("thinking_level"))
                return str(payload["session_id"])

            sid = await _create_with_refusal_mapping(create_unkeyed, provider, model)
            return await _finalize_created(
                sid, reported_unkeyed[0] if reported_unkeyed else None
            )
        sid = await _create_with_refusal_mapping(
            lambda: client.create_session(**session_body), provider, model
        )
        return await _finalize_created(sid, None)
    if error := _validate_api_key(api_key):
        raise ValueError(error)
    session_body["api_key"] = api_key
    reported_keyed: list[object] = []

    async def create() -> str:
        response = await client._client.post("/sessions", json=session_body)
        response.raise_for_status()
        payload = response.json()
        reported_keyed.append(payload.get("thinking_level"))
        return str(payload["session_id"])

    sid = await _create_with_refusal_mapping(create, provider, model)
    return await _finalize_created(sid, reported_keyed[0] if reported_keyed else None)


async def create_session_safely(client: SidecarClient, **kwargs: Any) -> str:
    """Create keyed sessions without upstream logging untrusted HTTP errors.

    ``api_key`` selects the user-credential path (source ``user``);
    ``server_api_key`` passes an admin-stored server provider key (#347)
    while keeping the session classified as server-owned — the chat flow
    uses it so stored provider keys reach chat sessions exactly like they
    reach one-shot AI calls. ``server_generation`` is the generation of THAT
    key, read with it in one go: re-reading here would let a rotation land
    between the key's read and this write, tagging the session with a
    generation its key never had (#569).
    """
    server_key = kwargs.pop("server_api_key", None)
    server_generation = kwargs.pop("server_generation", _GENERATION_UNREAD)
    key = kwargs.get("api_key")
    if server_key is not None and key is not None:
        raise ValueError("Session cannot carry both user and server API keys")
    create_kwargs: dict[str, Any] = {
        "provider": kwargs["provider"],
        "model": kwargs["model"],
        "system_prompt": kwargs["system_prompt"],
        "cwd": kwargs.get("cwd"),
        "agent_dir": kwargs.get("agent_dir"),
        "custom_tools": kwargs.get("custom_tools"),
        "tools": kwargs.get("tools"),
        "extra_allowed_dirs": kwargs.get("extra_allowed_dirs"),
        "thinking_level": normalize_thinking_level(kwargs.get("thinking_level")),
        "max_thinking_level": kwargs.get("max_thinking_level"),
    }
    from rootcoz.storage import (
        create_ai_session_with_source,
        get_server_credential_generation,
    )

    def _session_meta(sid: str) -> tuple[str, bool]:
        return (
            get_session_thinking_level(sid) or "",
            _is_session_backup_locked(sid),
        )

    if server_key is not None:
        # Snapshot the generation BEFORE the sidecar creates the session: a
        # rotation during creation must not leave a row bound to the new key.
        # The caller that read the key supplies it; the fallback read is for a
        # caller that has no key of its own in hand.
        if server_generation is _GENERATION_UNREAD:
            server_generation = await get_server_credential_generation(
                create_kwargs["provider"]
            )
        return await create_ai_session_with_source(
            lambda: _create_sidecar_session_raw(
                client,
                api_key=server_key,
                disable_backup_models=True,
                **create_kwargs,
            ),
            ai_username.get(),
            create_kwargs["provider"],
            "server",
            client.delete_session,
            server_generation,
            get_thinking_meta=_session_meta,
        )
    if key is None:
        server_generation = await get_server_credential_generation(
            create_kwargs["provider"]
        )
        return await create_ai_session_with_source(
            lambda: _create_sidecar_session_raw(
                client, disable_backup_models=True, **create_kwargs
            ),
            ai_username.get(),
            create_kwargs["provider"],
            "server",
            client.delete_session,
            server_generation,
            get_thinking_meta=_session_meta,
        )
    if error := _validate_api_key(key):
        raise ValueError(error)
    # Keyed sessions use the exact registered provider, never a friendly alias
    # that could route the credential to a different endpoint.
    provider = create_kwargs["provider"]
    from rootcoz.storage import get_user_ai_credential_with_generation

    username = ai_username.get()
    selected = _selected_key_generation.get()
    if selected is not None and selected[:3] == (username, provider, key):
        generation = selected[3]
    else:
        current_key, current_generation = await get_user_ai_credential_with_generation(
            username, provider
        )
        if current_key != key or current_generation is None:
            raise ValueError("AI credential changed during session creation")
        generation = current_generation

    return await create_ai_session_with_source(
        lambda: _create_sidecar_session_raw(client, api_key=key, **create_kwargs),
        username,
        provider,
        "user",
        client.delete_session,
        generation,
        get_thinking_meta=_session_meta,
    )


async def _remember_session_source(
    session_id: str,
    provider: str,
    account_id: int | None,
    expected_generation: int | None = None,
    *,
    thinking_level: str | None = None,
    backup_models_locked: bool | None = None,
) -> None:
    """Persist server ownership or discard a session with no valid owner."""
    from rootcoz.storage import AiSessionCollisionError, save_ai_session_source

    persisted_thinking = (
        thinking_level
        if thinking_level is not None
        else (get_session_thinking_level(session_id) or "")
    )
    persisted_locked = (
        backup_models_locked
        if backup_models_locked is not None
        else _is_session_backup_locked(session_id)
    )
    try:
        await save_ai_session_source(
            session_id,
            ai_username.get(),
            provider,
            "server",
            account_id,
            bootstrap_admin=account_id is None,
            expected_generation=expected_generation,
            thinking_level=persisted_thinking,
            backup_models_locked=persisted_locked,
        )
    except AiSessionCollisionError:
        # The sidecar returned an ID already owned by another session.
        raise
    except Exception:
        try:
            await get_sidecar_client().delete_session(session_id)
        except OSError, RuntimeError, ValueError, httpx.HTTPError:
            logger.warning("Unable to clean up untracked AI session")
        raise


async def delete_ai_session(client: SidecarClient, session_id: str) -> None:
    """Delete a sidecar session and invalidate its local ownership record."""
    await client.delete_session(session_id)
    from rootcoz.storage import revoke_ai_session_source

    try:
        await revoke_ai_session_source(session_id)
    except sqlite3.Error, OSError, RuntimeError:
        logger.warning("Unable to revoke AI session mapping")


async def _prompt_safely(
    client: SidecarClient,
    session_id: str,
    message: str,
    timeout: float | None,
    on_delta: Callable[[str], None] | None = None,
    redact_key: str | None = None,
    accept_turn: Callable[[str], bool] | None = None,
    should_abort: Callable[[], bool] | None = None,
) -> AIResult:
    """Mirror the sidecar prompt result without logging untrusted response fields.

    The single prompt entry point: with ``on_delta`` it streams the turn through
    ``_stream_prompt_safely`` (which falls back here for the blocking prompt), without
    it the call is exactly today's POST.

    ``accept_turn`` is the ONE turn-usability owner: an HTTP 200 that also records an
    error is usable only when the answer is non-empty, ``stop_reason`` is not
    abnormal (normal or omitted), and whenever ``accept_turn`` is provided it returns
    ``True`` (when ``accept_turn`` is omitted, an explicit normal ``stop_reason`` is
    required). A lost-session error is never usable: its text is a fragment from
    before the session vanished, and the caller rebuilds instead. Everything
    downstream — session cleanup, source persistence, usage — therefore sees a
    single verdict.
    """
    if on_delta is not None:
        return await _stream_prompt_safely(
            client,
            session_id,
            message,
            timeout,
            on_delta,
            redact_key,
            accept_turn,
            should_abort=should_abort,
        )
    if should_abort is not None and should_abort():
        return AIResult(
            success=False, text="Aborted by user.", error="Aborted by user."
        )
    response = await client._client.post(
        f"/sessions/{session_id}/prompt",
        json={"message": message},
        timeout=timeout or client._client.timeout,
    )
    status_code = response.status_code
    if response.status_code != 200:
        try:
            payload = response.json()
            error = (
                payload.get("error", response.text)
                if isinstance(payload, dict)
                else response.text
            )
        except ValueError:
            error = response.text or f"HTTP {response.status_code}"
        return AIResult(success=False, text=error, error=error, status_code=status_code)
    data = response.json()
    usage_data = data.get("usage", {})
    turn_provider = data.get("provider")
    turn_model = data.get("model")
    usage = AITokenUsage(
        input_tokens=usage_data.get("input_tokens", 0),
        output_tokens=usage_data.get("output_tokens", 0),
        cache_read_tokens=usage_data.get("cache_read_tokens", 0),
        cache_write_tokens=usage_data.get("cache_write_tokens", 0),
        cost_usd=usage_data.get("cost_usd"),
        # pi-sidecar marks a numeric cost that covers only some turns; dropping the
        # flag here would store a lower bound as a complete cost.
        cost_partial=bool(usage_data.get("cost_partial", False)),
        duration_ms=usage_data.get("duration_ms"),
        provider=str(turn_provider or usage_data.get("provider") or ""),
        model=str(turn_model or usage_data.get("model") or ""),
    )
    raw_text = data.get("text")
    text = raw_text if isinstance(raw_text, str) else ""
    raw_error = data.get("error")
    error = str(raw_error) if raw_error else None
    raw_stop_reason = data.get("stop_reason")
    stop_reason = (
        raw_stop_reason
        if isinstance(raw_stop_reason, str) and raw_stop_reason
        else None
    )
    if error is None:
        result = AIResult(success=True, text=text, usage=usage, status_code=status_code)
    elif not _is_lost_session_error(error.lower()) and _turn_usable(
        text, stop_reason, accept_turn
    ):
        # A completed answer survives the mid-turn error; the error is kept as the
        # (sanitized) turn warning the caller reports. A lost session never gets
        # here: its text is a fragment from before the session vanished.
        result = AIResult(
            success=True,
            text=text,
            usage=usage,
            error=error,
            status_code=status_code,
        )
    else:
        result = AIResult(
            success=False,
            text=error,
            usage=usage,
            error=error,
            status_code=status_code,
        )
    if stop_reason is not None:
        result.stop_reason = stop_reason
    raw_turn_thinking = data.get("thinking_level")
    if isinstance(raw_turn_thinking, str) and raw_turn_thinking in THINKING_LEVELS:
        result.thinking_level = raw_turn_thinking
    return result


def _turn_usable(
    text: str,
    stop_reason: str | None,
    accept_turn: Callable[[str], bool] | None,
) -> bool:
    """Whether an error-bearing turn still produced a usable answer.

    Empty text and explicit abnormal stop reasons are always rejected. When
    ``accept_turn`` is provided it must always return ``True``, even if
    ``stop_reason`` is normal; without ``accept_turn``, an explicit normal
    ``stop_reason`` is required. A validator that raises fails closed.
    """
    if not text.strip():
        return False
    if stop_reason is not None and stop_reason not in _NORMAL_STOP_REASONS:
        return False
    if accept_turn is not None:
        try:
            return accept_turn(text) is True
        except Exception:  # noqa: BLE001 - a validator's bug must fail the turn closed
            logger.warning("AI turn validator raised; treating the turn as unusable")
            return False
    return stop_reason is not None


async def _stream_prompt_safely(
    client: SidecarClient,
    session_id: str,
    message: str,
    timeout: float | None,
    on_delta: Callable[[str], None],
    redact_key: str | None,
    accept_turn: Callable[[str], bool] | None = None,
    should_abort: Callable[[], bool] | None = None,
) -> AIResult:
    """Answer one turn, forwarding `text_delta` frames to ``on_delta``.

    The prompt result is authoritative: usage, `status_code` and the redacted text
    come from it, and only ``turn_end.text`` overrides the text. A feed that is
    refused, breaks or ends early therefore costs fragments, never the answer.

    Frames are correlated by `turnId`: turns on one session are serialized by the
    caller's chat lock, but the *previous* turn's terminal can still be on the wire
    when this turn opens the feed, so an earlier frame is dropped.
    """
    if redact_key and len(redact_key) < _MIN_SAFE_REDACT_KEY:
        # Every fragment would be "[REDACTED]": do not stream this turn at all.
        return await _prompt_safely(
            client,
            session_id,
            message,
            timeout,
            accept_turn=accept_turn,
            should_abort=should_abort,
        )
    if should_abort is not None and should_abort():
        return AIResult(
            success=False, text="Aborted by user.", error="Aborted by user."
        )
    async with AsyncExitStack() as stack:
        try:
            response = await stack.enter_async_context(
                client._client.stream(
                    "GET",
                    f"/sessions/{session_id}/events",
                    timeout=timeout or client._client.timeout,
                )
            )
            response.raise_for_status()
        except (httpx.HTTPError, httpx.StreamError, OSError) as exc:
            # Milestone, and the fixed phrase E9 greps: type only — never the URL,
            # a session body or a credential.
            logger.info(
                "Chat: sidecar events feed refused (%s), answering without fragments",
                type(exc).__name__,
            )
            return await _prompt_safely(
                client,
                session_id,
                message,
                timeout,
                accept_turn=accept_turn,
                should_abort=should_abort,
            )
        if should_abort is not None and should_abort():
            return AIResult(
                success=False, text="Aborted by user.", error="Aborted by user."
            )
        prompt_task = asyncio.ensure_future(
            _prompt_safely(
                client,
                session_id,
                message,
                timeout,
                accept_turn=accept_turn,
                should_abort=should_abort,
            )
        )
        frames = _iter_sse_events(response).__aiter__()
        # ONE frame future in flight; it is replaced only after its frame is consumed.
        next_frame = asyncio.ensure_future(anext(frames))
        loop = asyncio.get_running_loop()
        terminal: dict[str, Any] | None = None
        deadline: float | None = None
        turn_id: Any = None
        result: AIResult | None = None
        try:  # one owner for the prompt task, from here to the end
            while True:
                # A finished prompt leaves the wait set, or the loop would spin.
                waiters = (
                    {next_frame} if prompt_task.done() else {next_frame, prompt_task}
                )
                wait_timeout = (
                    None if deadline is None else max(0.0, deadline - loop.time())
                )
                done, _ = await asyncio.wait(
                    waiters, timeout=wait_timeout, return_when=asyncio.FIRST_COMPLETED
                )
                if prompt_task in done:
                    if prompt_task.cancelled() or prompt_task.exception() is not None:
                        raise prompt_task.exception() or asyncio.CancelledError()
                    verdict = prompt_task.result()
                    if verdict.status_code not in (None, 200):
                        # No turn of ours started: it emits no frame, so waiting on the
                        # feed would only burn keepalives.
                        next_frame.cancel()
                        break
                    # The answer is in hand; read only briefly for the terminal frame,
                    # which is what tells an aborted turn from a finished one.
                    deadline = deadline or loop.time() + _STREAM_TERMINAL_GRACE_SECONDS
                if not done or (deadline is not None and loop.time() >= deadline):
                    break  # grace spent: the prompt result is the reply
                if next_frame not in done:
                    continue  # prompt answered first: wait for the frame
                try:
                    frame = next_frame.result()
                except StopAsyncIteration:
                    break  # feed ended: the prompt result is the reply
                except httpx.HTTPError, httpx.StreamError, OSError:
                    break  # feed broke: the prompt result is the reply
                next_frame = asyncio.ensure_future(anext(frames))
                event_type = frame.get("type")
                if event_type == "turn_start":
                    turn_id = frame.get("turnId")  # latch: this turn, not a stale one
                    continue
                if frame.get("turnId") != turn_id:
                    continue  # a previous turn's frame
                if event_type == "text_delta":
                    on_delta(_redact_key_echo(frame.get("delta"), redact_key) or "")
                elif event_type in _STREAM_TERMINAL_EVENTS:
                    if not prompt_task.done():
                        # Pre-verdict terminal: hold it for our prompt and drop it when
                        # our prompt never ran — then it belongs to another turn.
                        await asyncio.wait({prompt_task})
                        if (
                            prompt_task.cancelled()
                            or prompt_task.exception() is not None
                        ):
                            raise prompt_task.exception() or asyncio.CancelledError()
                        if prompt_task.result().status_code not in (None, 200):
                            break
                    terminal = frame
                    break
            # Normal exits only: a prompt that already answered is never cancelled here
            # (`turn_end` is written before the prompt answers), so its usage survives.
            result = await prompt_task
        except BaseException:
            # Every other exit — a raising prompt, our own cancellation (job deletion,
            # shutdown), an unexpected error — leaves without an AIResult while the
            # sidecar's turn is still in flight. Stop it: no billing without a usage
            # row, no "session is busy" on the next message.
            if not prompt_task.done():
                prompt_task.cancel()
            await asyncio.gather(prompt_task, return_exceptions=True)
            logger.info(
                "Chat: aborted the sidecar turn after stream teardown, session=%s",
                session_id,
            )
            with suppress(Exception):
                await client.abort(session_id)
            raise
        finally:
            if not next_frame.done():
                next_frame.cancel()
                await asyncio.gather(next_frame, return_exceptions=True)
    if terminal is None:
        return result
    if terminal.get("type") == "error":
        detail = str(terminal.get("message") or "AI call failed")
        if result.success and result.error:
            # The prompt verdict already accepted this error-bearing turn (a
            # completed answer the sidecar also flagged): the frame is a
            # diagnostic, and dropping the answer here would undo that verdict
            # (#569).
            return result
        return AIResult(
            success=False,
            text=detail,
            usage=result.usage,
            error=detail,
            status_code=result.status_code,
        )
    if terminal.get("aborted"):
        return AIResult(
            success=False,
            text="Aborted by user.",
            usage=result.usage,
            error="Aborted by user.",
            status_code=result.status_code,
        )
    result.text = str(terminal.get("text") or result.text)
    return result


_PENDING_CANCELLED_CLEANUPS: set[asyncio.Task[None]] = set()


async def _abort_and_delete_cancelled_session(
    client: SidecarClient, session_id: str
) -> None:
    """Best-effort abort then delete a sidecar session after cancellation."""
    try:
        await client.abort(session_id)
    except Exception:  # noqa: BLE001 - best-effort abort before delete
        logger.debug(
            "Unable to abort cancelled AI session %s before delete",
            session_id,
        )
    try:
        await delete_ai_session(client, session_id)
    except Exception:  # noqa: BLE001 - best-effort cleanup on cancel
        logger.warning("Unable to clean up cancelled AI session")


def _track_cleanup_task(task: asyncio.Task[None]) -> asyncio.Task[None]:
    """Track a background cleanup task until it finishes."""
    _PENDING_CANCELLED_CLEANUPS.add(task)
    task.add_done_callback(_PENDING_CANCELLED_CLEANUPS.discard)
    return task


async def _delete_session_or_reap(client: SidecarClient, session_id: str) -> None:
    """Delete *session_id*, handing off to a tracked background reaper if cancelled."""
    delete_task = asyncio.create_task(delete_ai_session(client, session_id))
    try:
        await asyncio.shield(delete_task)
    except asyncio.CancelledError:

        async def _reap_delete() -> None:
            try:
                await delete_task
            except asyncio.CancelledError:
                delete_task.cancel()
                raise
            except Exception:
                logger.warning("Unable to clean up AI session", exc_info=True)

        _track_cleanup_task(asyncio.create_task(_reap_delete()))
        raise


def _schedule_cancelled_create_cleanup(
    client: SidecarClient, create_task: asyncio.Task[str]
) -> None:
    """Reap a session whose ``POST /sessions`` was still in flight on cancel
    without blocking the cancelling caller (e.g. job deletion holding locks)."""

    async def _reap() -> None:
        try:
            sid = await create_task
        except asyncio.CancelledError:
            create_task.cancel()
            raise
        except Exception:
            logger.debug(
                "In-flight AI session creation failed during cancellation",
                exc_info=True,
            )
            return
        if sid:
            await _abort_and_delete_cancelled_session(client, sid)

    _track_cleanup_task(asyncio.create_task(_reap()))


async def _await_shielded[T](task: asyncio.Task[T]) -> T:
    """Await *task* to completion even if the current task receives repeated cancellations."""
    while not task.done():
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    return task.result()


async def _run_session_prompt(
    prompt: str,
    *,
    ai_provider: str,
    ai_model: str,
    create: Callable[[SidecarClient], Coroutine[Any, Any, str]],
    session_id: str | None = None,
    once: bool = False,
    on_delta: Callable[[str], None] | None = None,
    stream_redact_key: str | None = None,
    accept_turn: Callable[[str], bool] | None = None,
    ai_call_timeout: float | None = None,
    should_abort: Callable[[], bool] | None = None,
) -> AIResult:
    """One prompt turn on a session, created here when the caller has none.

    Both credential sources share this body, so the correlation ids, the
    one-shot/lost-session cleanup and the failure contract can never drift
    between a user-keyed and a server-keyed turn.
    """
    client = get_sidecar_client()
    created = False
    try:
        if should_abort is not None and should_abort():
            return AIResult(
                success=False, text="Aborted by user.", error="Aborted by user."
            )
        if not session_id:
            create_task = asyncio.create_task(create(client))
            try:
                session_id = await asyncio.shield(create_task)
                created = True
            except asyncio.CancelledError:
                _schedule_cancelled_create_cleanup(client, create_task)
                raise
        if not session_id:
            raise ValueError("Missing AI session ID")
        if should_abort is not None and should_abort():
            if created:
                try:
                    await delete_ai_session(client, session_id)
                except httpx.HTTPError, OSError, RuntimeError, ValueError:
                    logger.warning("Unable to clean up aborted AI session")
            return AIResult(
                success=False, text="Aborted by user.", error="Aborted by user."
            )
        result = await _prompt_safely(
            client,
            session_id,
            prompt,
            ai_call_timeout * 60.0 if ai_call_timeout else None,
            on_delta=on_delta,
            redact_key=stream_redact_key,
            accept_turn=accept_turn,
            should_abort=should_abort,
        )
        result.session_id = session_id
        # Correlation handle for recorded transcripts (#328): the JSONL
        # file is keyed by this id and survives session deletion.
        result.transcript_session_id = session_id
    except asyncio.CancelledError:
        if created and session_id:
            cleanup_task = asyncio.create_task(
                _abort_and_delete_cancelled_session(client, session_id)
            )
            await _await_shielded(cleanup_task)
        raise
    except (
        httpx.HTTPError,
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        # Stash before cleanup clears it: a created-then-deleted session may
        # still have a transcript (header + partial turn) worth correlating.
        failed_session_id = session_id
        if created and session_id:
            try:
                await delete_ai_session(client, session_id)
                session_id = None
            except httpx.HTTPError, OSError, RuntimeError, ValueError:
                logger.warning("Unable to clean up failed AI session")
        # The outer wrapper replaces all failure details for keyed sessions.
        failed = AIResult(
            success=False, text=str(exc), error=str(exc), session_id=session_id
        )
        # The transcript correlation id survives the failure: the JSONL file
        # is keyed by it and recording is independent of call success.
        if failed_session_id:
            failed.transcript_session_id = failed_session_id
        return failed
    if once or (created and not result.success):
        # An unusable turn on a session we just created leaves nothing to resume,
        # so it is always cleaned up — before the source row would be written.
        try:
            await _delete_session_or_reap(client, session_id)
            result.session_id = None
        except httpx.HTTPError, OSError, RuntimeError, ValueError:
            logger.warning("Unable to clean up AI session")
    return result


async def _call_user_session(
    prompt: str,
    *,
    ai_provider: str,
    ai_model: str,
    api_key: str | None = None,
    session_id: str | None = None,
    once: bool = False,
    on_delta: Callable[[str], None] | None = None,
    stream_redact_key: str | None = None,
    accept_turn: Callable[[str], bool] | None = None,
    should_abort: Callable[[], bool] | None = None,
    **kwargs: Any,
) -> AIResult:
    """Avoid the sidecar convenience wrapper, which logs raw resumed-session errors.

    Also owns the delta seam: ``on_delta``/``stream_redact_key`` go to the one prompt
    path, and every exit below keeps the correlation ids and the failure contract the
    non-streaming call already had.
    """

    async def create(client: SidecarClient) -> str:
        return await create_session_safely(
            client,
            provider=ai_provider,
            model=ai_model,
            system_prompt=kwargs.get("system_prompt") or "You are a helpful assistant.",
            cwd=kwargs.get("cwd"),
            agent_dir=kwargs.get("agent_dir"),
            custom_tools=kwargs.get("custom_tools"),
            tools=kwargs.get("tools"),
            extra_allowed_dirs=kwargs.get("extra_allowed_dirs"),
            api_key=api_key,
            thinking_level=normalize_thinking_level(kwargs.get("thinking_level")),
            max_thinking_level=kwargs.get("max_thinking_level"),
        )

    return await _run_session_prompt(
        prompt,
        ai_provider=ai_provider,
        ai_model=ai_model,
        create=create,
        session_id=session_id,
        once=once,
        on_delta=on_delta,
        stream_redact_key=stream_redact_key,
        accept_turn=accept_turn,
        ai_call_timeout=kwargs.get("ai_call_timeout"),
        should_abort=should_abort,
    )


async def _call_ai(
    prompt: str,
    *,
    ai_provider: str = "",
    ai_model: str = "",
    accept_turn: Callable[[str], bool] | None = None,
    should_abort: Callable[[], bool] | None = None,
    **kwargs: Any,
) -> AIResult:
    """Server-credential turn: the same prompt path, never the library wrapper.

    ``pi_sidecar_client.call_ai`` overwrites a >2048-char completed answer with
    ``"[error detail omitted]"`` and logs raw resumed-session exceptions, so the
    server path runs rootcoz's own create + prompt body instead. ``ai_session_sources``
    persistence stays with ``call_ai``'s ``_remember_session_source``.
    """
    once = bool(kwargs.pop("once", False))
    created_meta: list[tuple[str, bool]] = []

    async def create(client: SidecarClient) -> str:
        sid = await _create_sidecar_session_raw(
            client,
            provider=ai_provider,
            model=ai_model,
            system_prompt=kwargs.get("system_prompt") or "You are a helpful assistant.",
            cwd=kwargs.get("cwd"),
            api_key=kwargs.get("api_key"),
            agent_dir=kwargs.get("agent_dir"),
            custom_tools=kwargs.get("custom_tools"),
            tools=kwargs.get("tools"),
            extra_allowed_dirs=kwargs.get("extra_allowed_dirs"),
            thinking_level=normalize_thinking_level(kwargs.get("thinking_level")),
            max_thinking_level=kwargs.get("max_thinking_level"),
            disable_backup_models=True,
        )
        # Snapshot creation-time cap metadata immediately before the prompt runs
        # so cache eviction during a slow prompt cannot drop backup-lock proof.
        created_meta.append(
            (
                get_session_thinking_level(sid)
                or normalize_thinking_level(kwargs.get("thinking_level")),
                True,
            )
        )
        return sid

    result = await _run_session_prompt(
        prompt,
        ai_provider=ai_provider,
        ai_model=ai_model,
        create=create,
        session_id=kwargs.get("session_id"),
        once=once,
        on_delta=kwargs.get("on_delta"),
        stream_redact_key=kwargs.get("stream_redact_key"),
        accept_turn=accept_turn,
        ai_call_timeout=kwargs.get("ai_call_timeout"),
        should_abort=should_abort,
    )
    if created_meta:
        result._created_thinking_level, result._created_backup_locked = created_meta[-1]
    return result


async def _fail_closed_on_rotation(
    result: AIResult,
    client: SidecarClient,
) -> AIResult:
    """A server key rotated mid-turn: keep the answer, drop the cause and session.

    The sidecar answered with the *old* key, so nothing about this turn may
    survive: a completed turn keeps only its answer (its error becomes the fixed
    transient phrase), a failed turn collapses to the same fixed signals a user
    failure keeps, and the session is deleted so the rotated key cannot be
    reused on the next turn.
    """
    if result.success:
        collapsed = replace_ai_result(
            result,
            error="Transient AI provider error during completed turn"
            if result.error
            else None,
        )
    else:
        collapsed = _collapse_failed_turn_signal(result)
    session_id = getattr(result, "session_id", None)
    if session_id:
        try:
            await delete_ai_session(client, session_id)
        except httpx.HTTPError, OSError, RuntimeError, ValueError:
            logger.warning("Unable to clean up AI session after credential rotation")
        collapsed.session_id = None
    logger.warning("Server AI credential rotated mid-turn; failing closed")
    return collapsed


async def _resolve_session_cap_meta(
    session_id: str | None,
    *,
    raise_on_error: bool = False,
) -> tuple[str | None, bool]:
    """Resolve ``(thinking_level, backup_models_locked)`` from memory or DB.

    Persisting both flags on ``ai_session_sources`` lets within-cap free chats
    and peer sessions keep working across cache evictions and restarts while
    still failing closed on pre-upgrade or unknown sessions.
    """
    if not session_id:
        return None, False
    with _session_thinking_lock:
        if session_id in _session_thinking_levels:
            return (
                _session_thinking_levels[session_id],
                bool(_session_backup_locked.get(session_id, False)),
            )
    db_level: str | None = None
    db_locked = False
    try:
        from rootcoz.storage import (
            get_ai_session_thinking_meta,
            get_chat_session_thinking_level,
        )

        db_level, db_locked = await get_ai_session_thinking_meta(session_id)
        if not db_level:
            db_level = await get_chat_session_thinking_level(session_id)
    except Exception:
        if raise_on_error:
            raise
        logger.debug(
            "Unable to read persisted thinking metadata for session %s",
            session_id,
            exc_info=True,
        )
        return None, False
    if db_level and db_level in THINKING_LEVELS:
        _remember_session_thinking_level(session_id, db_level, backup_locked=db_locked)
        return db_level, db_locked
    return None, db_locked


async def is_session_allowed_under_free_cap(
    session_id: str | None,
    ceiling: str,
    *,
    raise_on_error: bool = False,
) -> bool:
    """Single source of truth for whether *session_id* may resume under *ceiling*.

    Shared by ``call_ai`` and ``ChatRuntime.available_chat_session`` so Start
    and Send never disagree on legacy, over-cap, or backup-unlocked sessions.
    """
    active_session_thinking, backup_locked = await _resolve_session_cap_meta(
        session_id, raise_on_error=raise_on_error
    )
    if active_session_thinking is None or not backup_locked:
        return False
    cap = normalize_thinking_level(ceiling)
    return THINKING_LEVELS.index(active_session_thinking) <= THINKING_LEVELS.index(cap)


async def _resolve_persisted_session_thinking(session_id: str | None) -> str | None:
    """Resolve a session's applied thinking level from memory or DB."""
    level, _ = await _resolve_session_cap_meta(session_id)
    return level


async def _resolve_result_thinking_level(
    result: AIResult,
    *,
    provider: str,
    model: str,
    fallback_thinking: str,
    session_id: str | None = None,
) -> str:
    """Derive the effective thinking_level to attach to an AIResult.

    Shared by ``call_ai`` and ``call_ai_once`` so backup failover, resumed
    sessions (even after restart), and non-reasoning models stay consistent.
    """
    turn_thinking = getattr(result, "thinking_level", None)
    if isinstance(turn_thinking, str) and turn_thinking in THINKING_LEVELS:
        return turn_thinking

    usage = getattr(result, "usage", None)
    usage_provider = getattr(usage, "provider", "") if usage is not None else ""
    usage_model = getattr(usage, "model", "") if usage is not None else ""
    switched_backup = bool(
        usage_provider
        and usage_model
        and (
            normalize_provider(usage_provider) != normalize_provider(provider)
            or usage_model != model
        )
    )
    if switched_backup:
        if _catalog_model_reasoning(usage_provider, usage_model) is False:
            return DEFAULT_THINKING_LEVEL
        # A reasoning-capable backup ran without reporting its per-turn effort:
        # leave unknown ("") rather than misattributing the primary's cached level.
        return ""

    applied_sid = (
        getattr(result, "transcript_session_id", None)
        or getattr(result, "session_id", None)
        or session_id
    )
    reported = await _resolve_persisted_session_thinking(applied_sid)
    if reported is not None:
        return reported
    if _catalog_model_reasoning(provider, model) is False:
        return DEFAULT_THINKING_LEVEL
    return fallback_thinking


async def call_ai(
    *args: Any,
    ai_provider: str = "",
    ai_model: str = "",
    pinned_credential_source: str | None = None,
    thinking_level: str | None = None,
    force_credential_source: bool = False,
    **kwargs: Any,
) -> AIResult:
    """Call Pi-sidecar with a validated, unchanged catalog pair."""
    on_delta: Callable[[str], None] | None = kwargs.pop("on_delta", None)
    accept_turn: Callable[[str], bool] | None = kwargs.pop("accept_turn", None)
    requested_thinking = normalize_thinking_level(thinking_level)
    should_abort: Callable[[], bool] | None = kwargs.pop("should_abort", None)
    preferred_source: ai_catalog.CredentialSource | None = (
        pinned_credential_source  # type: ignore[assignment]
        if force_credential_source and pinned_credential_source in ("user", "server")
        else None
    )
    selection = await ai_catalog.resolve_ai_selection(
        ai_provider,
        ai_model,
        preferred_source=preferred_source,
    )
    provider, model = selection.as_pair()
    # user key drives the credential source; a server key (#347) only
    # replaces the deployment's env/ambient credentials inside the session.
    user_key = None
    server_key = None
    # The generation the turn's key was read under, snapshotted with the key so a
    # rotation during this turn is detectable (see `_fail_closed_on_rotation`).
    pre_server_gen: int | None = None
    if not kwargs.get("session_id"):
        if selection.credential_source != "server":
            user_key = await session_key(provider)
        if user_key is None:
            server_key, pre_server_gen = await server_provider_key_with_generation(
                provider
            )
        if (key := user_key or server_key) is not None:
            kwargs["api_key"] = key
    else:
        kwargs.pop("api_key", None)
    username = ai_username.get()
    sidecar_call = _call_user_session if user_key is not None else _call_ai
    session_id = kwargs.get("session_id")
    if session_id:
        from rootcoz.storage import (
            get_ai_session_source,
            get_ai_session_source_with_generation,
        )

        try:
            source, pre_server_gen = await get_ai_session_source_with_generation(
                session_id, username, provider
            )
        except ValueError:
            return AIResult(
                success=False,
                text="AI session unavailable",
                error="AI session unavailable",
            )
        except sqlite3.Error, OSError, RuntimeError, KeyError, TypeError:
            logger.warning("Unable to verify AI session ownership")
            return AIResult(
                success=False,
                text="AI session unavailable",
                error="AI session unavailable",
            )
        if source == "unknown" or (
            pinned_credential_source and source != pinned_credential_source
        ):
            return AIResult(
                success=False,
                text="AI session unavailable",
                error="AI session unavailable",
            )
    else:
        source = "user" if user_key is not None else "server"
        if pinned_credential_source and source != pinned_credential_source:
            logger.info("Chat AI call rejected: selected credential source unavailable")
            return AIResult(
                success=False,
                text="Chat credential unavailable; Start a new chat",
                error="Chat credential unavailable; Start a new chat",
            )
    if source == "server":
        await ai_catalog.check_server_provider_grant(username, provider, model)
    if not session_id and source == "server":
        from rootcoz.storage import get_user_by_username

        account = await get_user_by_username(username) if username else None
        if (account is None or account.get("disabled")) and username != "admin":
            raise LookupError(
                "AI session owner account changed during session creation"
            )
        account_id = account["id"] if account else None
    key = user_key if user_key is not None else server_key
    if session_id and source == "user":
        # Only the current owner's provider key can redact a keyed session.
        key = await session_key(provider)
        if key is None:
            return AIResult(
                success=False,
                text="AI session unavailable",
                error="AI session unavailable",
            )
        try:
            await get_ai_session_source(session_id, username, provider)
        except ValueError:
            return AIResult(
                success=False,
                text="AI session unavailable",
                error="AI session unavailable",
            )
        sidecar_call = _call_user_session
    if session_id and source == "server" and server_key is None:
        # A resumed server session keeps its creation-time key in the
        # sidecar; fetch the stored one so error redaction can strip it. Its
        # baseline generation is the one the session check above validated —
        # never a later read, which a rotation could have moved on (#569).
        server_key, _ = await server_provider_key_with_generation(provider)
        if key is None:
            key = server_key
    # Computed once, here, where the credential is final: the same values feed the
    # fragment seam and the finished text, so a fragment can never be redacted
    # with a different key than the reply. A server turn redacts against every
    # key the deployment could have echoed, not only the one this call used.
    redact_key: str | None = None
    server_redact_keys: tuple[str, ...] = ()
    if source == "user":
        redact_key = key
    else:
        server_redact_keys = await _collect_server_redact_keys(provider, server_key)
    if session_id and on_delta is not None:
        # One prompt path for a resumed turn, whatever the credential source:
        # `_call_user_session` additionally owns the delta seam. Never resets
        # `sidecar_call` for a turn without `on_delta` — a resumed user session must
        # not fall back to the library wrapper `_call_user_session` exists to avoid.
        sidecar_call = _call_user_session
        kwargs["on_delta"] = on_delta
        kwargs["stream_redact_key"] = redact_key if source == "user" else server_key
    if accept_turn is not None:
        kwargs["accept_turn"] = accept_turn
    if should_abort is not None:
        if should_abort():
            return AIResult(
                success=False, text="Aborted by user.", error="Aborted by user."
            )
        kwargs["should_abort"] = should_abort
    ceiling = await free_model_thinking_ceiling(username, source)
    if (
        session_id
        and ceiling is not None
        and not await is_session_allowed_under_free_cap(session_id, ceiling)
    ):
        logger.info(
            "AI session refused under free cap=%s: session=%s",
            ceiling,
            session_id,
        )
        return AIResult(
            success=False,
            text=_CHAT_THINKING_CAP_EXCEEDED_ERROR,
            error=_CHAT_THINKING_CAP_EXCEEDED_ERROR,
        )
    effective_thinking = await effective_thinking_level_for_call(
        username, provider, model, source, requested_thinking
    )
    if not session_id:
        kwargs["thinking_level"] = effective_thinking
        if ceiling is not None:
            kwargs["max_thinking_level"] = ceiling
    result = await _call_with_safe_error(
        sidecar_call,
        *args,
        redact_key=redact_key,
        redact_keys=server_redact_keys,
        credential_source=cast("Literal['user', 'server']", source),
        ai_provider=provider,
        ai_model=model,
        **kwargs,
    )
    if source == "server" and pre_server_gen is not None:
        # None means this turn's key was not a stored credential (no row, or an
        # unreadable store): there is no stored generation it could have rotated
        # away from, so a read failure is never read as a rotation (#569).
        from rootcoz.storage import get_server_credential_generation

        if await get_server_credential_generation(provider) != pre_server_gen:
            return await _fail_closed_on_rotation(result, get_sidecar_client())
    if session_id and source == "user" and result.success:
        try:
            await get_ai_session_source(session_id, username, provider)
        except ValueError:
            return AIResult(
                success=False,
                text="AI session unavailable",
                error="AI session unavailable",
            )
    if source == "server" and result.success and pinned_credential_source:
        try:
            await ai_catalog.check_server_provider_grant(username, provider, model)
        except InactiveServerProviderError as exc:
            logger.info("Chat AI reply discarded: provider deactivated mid-chat")
            return AIResult(success=False, text=str(exc), error=str(exc))
        except ExcludedServerModelError as exc:
            logger.info("Chat AI reply discarded: model deselected mid-chat")
            return AIResult(success=False, text=str(exc), error=str(exc))
        except ValueError:
            logger.info("Chat AI reply discarded after server grant changed")
            return AIResult(
                success=False,
                text="Server provider access requires an administrator grant",
                error="Server provider access requires an administrator grant",
            )
    result.credential_source = source
    result.thinking_level = await _resolve_result_thinking_level(
        result,
        provider=provider,
        model=model,
        fallback_thinking=requested_thinking if session_id else effective_thinking,
        session_id=session_id,
    )
    if not session_id and result.session_id and user_key is None:
        created_level = getattr(result, "_created_thinking_level", None)
        created_locked = getattr(result, "_created_backup_locked", None)
        await _remember_session_source(
            result.session_id,
            provider,
            account_id,
            pre_server_gen,
            thinking_level=created_level,
            backup_models_locked=created_locked,
        )
    return result


def make_once_usage_recorder(
    *,
    job_id: str,
    call_type: str,
    prompt_chars: int,
    ai_provider: str,
    ai_model: str,
) -> Callable[[AIResult], Awaitable[None]]:
    """Return an idempotent single-shot usage recorder for ``call_ai_once``."""
    recorded = False

    async def _record(ai_result: AIResult) -> None:
        nonlocal recorded
        if recorded or not job_id:
            return
        recorded = True
        await ai_result.record_usage(
            request_id=job_id,
            call_type=call_type,
            prompt_chars=prompt_chars,
            ai_provider=ai_provider,
            ai_model=ai_model,
        )

    return _record


async def call_ai_once(
    *args: Any,
    ai_provider: str = "",
    ai_model: str = "",
    thinking_level: str | None = None,
    record_usage: Callable[[AIResult], Awaitable[None]] | None = None,
    **kwargs: Any,
) -> AIResult:
    """Call Pi-sidecar once with a validated, unchanged catalog pair."""
    accept_turn: Callable[[str], bool] | None = kwargs.pop("accept_turn", None)
    requested_thinking = normalize_thinking_level(thinking_level)
    selection = await ai_catalog.resolve_ai_selection(ai_provider, ai_model)
    provider, model = selection.as_pair()
    user_key = None
    pre_server_gen: int | None = None
    if selection.credential_source != "server":
        user_key = await session_key(provider)
    server_key = None
    if user_key is None:
        server_key, pre_server_gen = await server_provider_key_with_generation(provider)
    key = user_key if user_key is not None else server_key
    redact_key: str | None = None
    server_redact_keys: tuple[str, ...] = ()
    if user_key is not None:
        redact_key = key
        kwargs["api_key"] = key
        sidecar_call = _call_user_session
    else:
        server_redact_keys = await _collect_server_redact_keys(provider, server_key)
        if server_key is not None:
            kwargs["api_key"] = server_key
        await ai_catalog.check_server_provider_grant(ai_username.get(), provider, model)
        # The library's call_ai_once wipes result.session_id before usage
        # recording sees it; use the multi-turn call and clean up here so
        # the session id survives for transcript correlation (#328).
        sidecar_call = _call_ai
    if accept_turn is not None:
        kwargs["accept_turn"] = accept_turn
    source_label: Literal["user", "server"] = (
        "user" if user_key is not None else "server"
    )
    ceiling = await free_model_thinking_ceiling(ai_username.get(), source_label)
    effective_thinking = await effective_thinking_level_for_call(
        ai_username.get(), provider, model, source_label, requested_thinking
    )
    kwargs["thinking_level"] = effective_thinking
    if ceiling is not None:
        kwargs["max_thinking_level"] = ceiling
    result = await _call_with_safe_error(
        sidecar_call,
        *args,
        redact_key=redact_key,
        redact_keys=server_redact_keys,
        credential_source=source_label,
        ai_provider=provider,
        ai_model=model,
        **kwargs,
    )
    result.credential_source = source_label
    usage_recorded = False
    usage_task: asyncio.Task[None] | None = None

    async def _record_usage_once() -> None:
        nonlocal usage_recorded
        if usage_recorded or record_usage is None:
            return
        usage_recorded = True
        if getattr(result, "thinking_level", None) is None:
            result.thinking_level = effective_thinking
        try:
            await record_usage(result)
        except Exception:
            logger.debug("Failed to record AI usage for one-shot call", exc_info=True)

    try:
        if result.session_id:
            sid = result.session_id
            if not getattr(result, "transcript_session_id", None):
                result.transcript_session_id = sid
            try:
                await _delete_session_or_reap(get_sidecar_client(), sid)
                result.session_id = None
            except asyncio.CancelledError:
                result.session_id = None
                raise
            except httpx.HTTPError, OSError, RuntimeError, ValueError:
                logger.warning("Unable to clean up one-shot AI session")
        if user_key is None and pre_server_gen is not None:
            # Same rule as `call_ai`: an untracked baseline cannot rotate (#569).
            from rootcoz.storage import get_server_credential_generation

            if await get_server_credential_generation(provider) != pre_server_gen:
                usage_recorded = True
                return await _fail_closed_on_rotation(result, get_sidecar_client())
        result.thinking_level = await _resolve_result_thinking_level(
            result,
            provider=provider,
            model=model,
            fallback_thinking=effective_thinking,
        )
        if record_usage is not None:
            usage_task = asyncio.create_task(_record_usage_once())
            await asyncio.shield(usage_task)
    except asyncio.CancelledError:
        if usage_task is not None:
            if not usage_task.done():
                _track_cleanup_task(usage_task)
        elif record_usage is not None and not usage_recorded:
            _track_cleanup_task(asyncio.create_task(_record_usage_once()))
        raise
    return result


def _setup_usage_recorder() -> None:
    """Register rootcoz's token tracking as the usage recorder.

    Must be called once at startup (main.py app lifespan).
    The callback maps pi-sidecar's request_id to rootcoz's job_id.
    """

    async def _rootcoz_recorder(
        *,
        request_id: str,
        result: AIResult,
        call_type: str,
        prompt_chars: int = 0,
        ai_provider: str = "",
        ai_model: str = "",
    ) -> None:
        # Late import so test mocks on rootcoz.token_tracking.record_ai_usage
        # are picked up at call time, not registration time.
        from rootcoz.token_tracking import record_ai_usage

        await record_ai_usage(
            job_id=request_id,  # rootcoz uses job_id
            result=result,
            call_type=call_type,
            prompt_chars=prompt_chars,
            ai_provider=ai_provider,
            ai_model=ai_model,
        )

    set_usage_recorder(_rootcoz_recorder)


__all__ = [
    "ANALYSIS_BUILTIN_TOOLS",
    "CHAT_BUILTIN_TOOLS",
    "DEFAULT_THINKING_LEVEL",
    "THINKING_LEVELS",
    "AIResult",
    "_setup_usage_recorder",
    "ambient_api_key_var",
    "call_ai",
    "call_ai_once",
    "clamp_thinking_level",
    "effective_thinking_level_for_call",
    "format_chat_ai_user_error",
    "free_model_thinking_ceiling",
    "get_session_thinking_level",
    "list_models",
    "normalize_provider",
    "normalize_thinking_level",
    "public_provider_name",
    "resolve_cached_provider_spelling",
    "resolve_catalog_pair",
    "validate_optional_thinking_level",
]
