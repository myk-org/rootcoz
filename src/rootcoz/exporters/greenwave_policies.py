"""Read-only Greenwave policy and gating-decision auto-discovery.

Queries Greenwave's public ``/api/v1.0/policies`` and ``/api/v1.0/decision``
endpoints to help admins discover deployment gating defaults and to suggest
matching gating ``testcase`` names for a job's Greenwave push dialog.

All policy logic is deployment-generic: nothing is hardcoded to any specific
product, team, or testcase naming scheme.
"""

from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import time
from collections import Counter, OrderedDict
from collections.abc import Sequence
from typing import Any, TypedDict
from urllib.parse import urlsplit, urlunsplit

import httpx

from rootcoz import get_child_logger
from rootcoz.config import (
    Settings,
    normalize_greenwave_subject_type,
    validate_greenwave_url,
)
from rootcoz.exporters.base import ExporterPrerequisiteError
from rootcoz.exporters.greenwave_auth import _scrub_exception_detail, _ssl_kwargs
from rootcoz.exporters.greenwave_exporter import normalize_waiverdb_api_base
from rootcoz.utils import (
    sanitize_gating_identifier,
    strip_gating_text,
)

logger = get_child_logger(__name__)

#: Cache TTL (seconds) for read-only ``GET /policies`` responses.
_POLICY_CACHE_TTL_SECONDS = 600.0

#: Bounded maximum number of distinct policy URLs retained in memory.
_POLICY_CACHE_MAX_ENTRIES = 8

#: HTTP timeout (seconds) for ``GET /policies``.
_POLICIES_TIMEOUT = 10.0

#: Tight HTTP timeout (seconds) for parallel ``POST /decision`` probes.
_DECISION_TIMEOUT = 5.0

#: Cap on parallel ``POST /decision`` requests per suggestion call.
_MAX_DECISION_CONTEXTS = 10

#: Status priority for candidate deduplication and ranking.
_STATUS_RANK: dict[str, int] = {"failed": 2, "missing": 1, "policy": 0}


class _GreenwaveCandidate(TypedDict):
    testcase: str
    status: str
    score: int
    decision_context: str
    policy_id: str


#: Generic filler words ignored during testcase token-overlap scoring.
_FILLER_TOKENS: frozenset[str] = frozenset(
    {
        "test",
        "tests",
        "pytest",
        "product",
        "build",
        "qe",
        "ci",
        "job",
        "run",
        "e2e",
        "gate",
        "gating",
        "tier",
    }
)

_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_GLOB_SPLIT_RE = re.compile(r"[*?\[]")
_TRAILING_VERSION_TOKEN_RE = re.compile(r"[-_]v?\d[^-_]*$")

_PolicyCacheKey = tuple[str, bool, str]

#: LRU-bounded TTL cache mapping (api_base, verify_ssl, ca_bundle) -> (expiry, policies).
_policy_cache: OrderedDict[_PolicyCacheKey, tuple[float, list[dict[str, Any]]]] = (
    OrderedDict()
)


class GreenwavePolicyFetchError(RuntimeError):
    """Raised when Greenwave's read-only policy endpoint cannot be queried."""


def clear_policy_cache() -> None:
    """Clear the in-memory Greenwave policy cache."""
    _policy_cache.clear()


def normalize_greenwave_policy_api_base(url: str) -> str:
    """Normalize a Greenwave base URL to ``<base>/api/v1.0`` without doubling."""
    parsed = urlsplit(url.strip())
    path = parsed.path.rstrip("/")
    for suffix in ("/policies", "/decision"):
        if path.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    cleaned = urlunsplit(
        (parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment)
    )
    return normalize_waiverdb_api_base(cleaned)


def _policy_client_kwargs(settings: Settings, *, timeout: float) -> dict[str, Any]:
    """Build ``httpx.AsyncClient`` kwargs reusing the shared Greenwave TLS helper."""
    base_kwargs, ssl_builder = _ssl_kwargs(settings)
    kwargs: dict[str, Any] = {
        **base_kwargs,
        "timeout": timeout,
        "follow_redirects": False,
    }
    if ssl_builder is not None:
        kwargs["verify"] = ssl_builder()
    return kwargs


def _validate_policy_url(raw_url: str | None) -> str:
    """Validate and normalize a Greenwave policy URL or raise prerequisite error."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise ExporterPrerequisiteError(
            "Greenwave policy URL (GREENWAVE_POLICY_URL) is not configured"
        )
    try:
        validate_greenwave_url(cleaned, "GREENWAVE_POLICY_URL", allow_http=True)
    except ValueError as exc:
        raise ExporterPrerequisiteError(str(exc)) from exc
    return normalize_greenwave_policy_api_base(cleaned)


async def _fetch_policies(settings: Settings, api_base: str) -> list[dict[str, Any]]:
    """Fetch ``GET <api_base>/policies`` with bounded 10-minute in-memory TTL cache."""
    cache_key: _PolicyCacheKey = (
        api_base,
        bool(settings.greenwave_verify_ssl),
        settings.greenwave_ca_bundle or "",
    )
    now = time.monotonic()
    cached = _policy_cache.get(cache_key)
    if cached is not None:
        expires_at, policies = cached
        if now < expires_at:
            _policy_cache.move_to_end(cache_key)
            return policies
        del _policy_cache[cache_key]

    try:
        client_kwargs = _policy_client_kwargs(settings, timeout=_POLICIES_TIMEOUT)
    except OSError as exc:
        raise GreenwavePolicyFetchError(
            "Failed to configure TLS for Greenwave policy request: "
            f"{_scrub_exception_detail(exc, settings)}"
        ) from exc

    url = f"{api_base}/policies"
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            response = await client.get(url)
    except (httpx.HTTPError, OSError) as exc:
        raise GreenwavePolicyFetchError(
            f"Failed to fetch Greenwave policies: {_scrub_exception_detail(exc, settings)}"
        ) from exc

    logger.debug(
        "Fetched Greenwave policies from %s (HTTP %d)",
        url,
        response.status_code,
    )

    if response.status_code != 200:
        raise GreenwavePolicyFetchError(
            f"Greenwave policies endpoint returned HTTP {response.status_code}"
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise GreenwavePolicyFetchError(
            "Greenwave policies endpoint returned invalid JSON"
        ) from exc

    if isinstance(payload, dict) and isinstance(payload.get("policies"), list):
        raw_policies = payload["policies"]
    elif isinstance(payload, list):
        raw_policies = payload
    else:
        raise GreenwavePolicyFetchError(
            "Greenwave policies response did not contain a 'policies' list"
        )

    policies = [entry for entry in raw_policies if isinstance(entry, dict)]

    _policy_cache[cache_key] = (now + _POLICY_CACHE_TTL_SECONDS, policies)
    _policy_cache.move_to_end(cache_key)
    while len(_policy_cache) > _POLICY_CACHE_MAX_ENTRIES:
        _policy_cache.popitem(last=False)
    return policies


def _policy_matches_query(policy: dict[str, Any], query_lower: str) -> bool:
    """Return True when *query_lower* matches any key policy field."""
    raw_id = policy.get("id")
    if isinstance(raw_id, str) and query_lower in raw_id.lower():
        return True
    raw_ctx = policy.get("decision_context")
    if isinstance(raw_ctx, str) and query_lower in raw_ctx.lower():
        return True
    raw_pvs = policy.get("product_versions")
    if isinstance(raw_pvs, list):
        for pv in raw_pvs:
            if isinstance(pv, str) and query_lower in pv.lower():
                return True
    raw_rules = policy.get("rules")
    if isinstance(raw_rules, list):
        for rule in raw_rules:
            if isinstance(rule, dict):
                tc = rule.get("test_case_name")
                if isinstance(tc, str) and query_lower in tc.lower():
                    return True
    return False


def _derive_product_version_prefix(patterns: Sequence[str]) -> str:
    """Derive a common prefix ending in ``-`` or ``_`` before ``v?\\d+``."""
    candidates = [p for p in patterns if p and p != "*" and not p.startswith("*")]
    if not candidates:
        return ""
    prefix = os.path.commonprefix(candidates)
    prefix = _GLOB_SPLIT_RE.split(prefix, maxsplit=1)[0]
    if not prefix:
        return ""
    if len(prefix) >= 2 and prefix[-1] == "v" and prefix[-2] in ("-", "_"):
        prefix = prefix[:-1]
    elif match := _TRAILING_VERSION_TOKEN_RE.search(prefix):
        prefix = prefix[: match.start() + 1]
    elif not prefix.endswith(("-", "_")):
        sep_idx = max(prefix.rfind("-"), prefix.rfind("_"))
        prefix = prefix[: sep_idx + 1] if sep_idx >= 0 else ""
    return sanitize_gating_identifier(prefix) or ""


async def inspect_greenwave_policies(
    settings: Settings,
    *,
    query: str = "",
    policy_url: str | None = None,
) -> dict[str, Any]:
    """Inspect Greenwave policies and synthesize suggested default templates.

    Raises:
        ExporterPrerequisiteError: When *policy_url* (or
            ``settings.greenwave_policy_url``) is missing or fails validation.
        GreenwavePolicyFetchError: When fetching ``GET /policies`` fails.
    """
    raw_url = policy_url if policy_url is not None else settings.greenwave_policy_url
    api_base = _validate_policy_url(raw_url)
    policies = await _fetch_policies(settings, api_base)

    cleaned_query = strip_gating_text(query or "").strip()
    if cleaned_query:
        q_lower = cleaned_query.lower()
        matched = [p for p in policies if _policy_matches_query(p, q_lower)]
    else:
        matched = list(policies)

    subject_type_counts: Counter[str] = Counter()
    pv_set: set[str] = set()
    testcase_set: set[str] = set()

    for policy in matched:
        raw_st = policy.get("subject_type")
        if isinstance(raw_st, str):
            st = sanitize_gating_identifier(raw_st)
            if st:
                subject_type_counts[st] += 1
        raw_pvs = policy.get("product_versions")
        if isinstance(raw_pvs, list):
            for pv in raw_pvs:
                if isinstance(pv, str):
                    cleaned_pv = sanitize_gating_identifier(pv)
                    if cleaned_pv:
                        pv_set.add(cleaned_pv)
        raw_rules = policy.get("rules")
        if isinstance(raw_rules, list):
            for rule in raw_rules:
                if not isinstance(rule, dict):
                    continue
                raw_tc = rule.get("test_case_name")
                if isinstance(raw_tc, str):
                    cleaned_tc = sanitize_gating_identifier(raw_tc)
                    if cleaned_tc:
                        testcase_set.add(cleaned_tc)

    sorted_subject_types = sorted(subject_type_counts)
    dominant_subject_type = (
        min(subject_type_counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
        if subject_type_counts
        else ""
    )

    if len(pv_set) > 1 and "*" in pv_set:
        pv_set.discard("*")
    product_version_patterns = sorted(pv_set)
    testcases = sorted(testcase_set)

    prefix = _derive_product_version_prefix(product_version_patterns)
    suggested_defaults = {
        "greenwave_subject_type": dominant_subject_type,
        "greenwave_default_subject_identifier": f"{prefix}{{tag}}" if prefix else "",
        "greenwave_default_product_version": f"{prefix}{{ver}}" if prefix else "",
        "greenwave_default_testcase": "",
    }

    return {
        "policy_url": api_base,
        "query": cleaned_query,
        "matched_policies": len(matched),
        "total_policies": len(policies),
        "subject_types": sorted_subject_types,
        "product_version_patterns": product_version_patterns,
        "testcases": testcases,
        "suggested_defaults": suggested_defaults,
    }


def _tokenize(text: str) -> set[str]:
    """Split *text* on non-alphanumeric runs and drop filler / 1-char tokens."""
    return {
        tok
        for tok in _TOKEN_SPLIT_RE.split(text.lower())
        if len(tok) > 1 and tok not in _FILLER_TOKENS
    }


def _normalize_tier_value(tier: str) -> str:
    """Strip an optional leading ``tier-``/``tier_``/``tier`` prefix."""
    cleaned = strip_gating_text(tier or "").strip().lower()
    if not cleaned:
        return ""
    return re.sub(r"^tier[-_]?", "", cleaned).strip()


def _score_testcase(
    testcase: str,
    *,
    context_tokens: set[str],
    tier_re: re.Pattern[str] | None,
) -> int:
    """Score a candidate testcase via generic token overlap plus optional tier bonus."""
    tc_tokens = _tokenize(testcase)
    score = len(context_tokens & tc_tokens)
    if tier_re is not None and tier_re.search(testcase.lower()):
        score += 2
    return score


async def _query_decision_contexts(
    settings: Settings,
    *,
    api_base: str,
    decision_contexts: Sequence[str],
    subject_type: str,
    product_version: str,
    subject_identifier: str,
) -> tuple[bool, dict[str, tuple[str, str]]]:
    """Probe ``POST <api_base>/decision`` in parallel, failing soft on errors.

    Returns ``(decision_checked, {testcase: (status, decision_context)})``.
    """
    if not decision_contexts:
        return False, {}

    try:
        client_kwargs = _policy_client_kwargs(settings, timeout=_DECISION_TIMEOUT)
    except OSError as exc:
        logger.debug(
            "Skipping Greenwave /decision probe due to TLS setup error: %s",
            _scrub_exception_detail(exc, settings),
        )
        return False, {}

    url = f"{api_base}/decision"

    async def _probe_one(
        client: httpx.AsyncClient, ctx: str
    ) -> tuple[str, dict[str, Any] | None]:
        payload = {
            "decision_context": ctx,
            "product_version": product_version,
            "subject_type": subject_type,
            "subject_identifier": subject_identifier,
        }
        response = await client.post(url, json=payload)
        if response.status_code != 200:
            logger.debug(
                "Greenwave /decision probe for context '%s' returned HTTP %d",
                ctx,
                response.status_code,
            )
            return ctx, None
        body = response.json()
        return ctx, body if isinstance(body, dict) else None

    decision_checked = False
    statuses: dict[str, tuple[str, str]] = {}

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            results = await asyncio.gather(
                *(_probe_one(client, ctx) for ctx in decision_contexts),
                return_exceptions=True,
            )
    except (httpx.HTTPError, OSError) as exc:
        logger.debug(
            "Greenwave /decision probe client failed: %s",
            _scrub_exception_detail(exc, settings),
        )
        return False, {}

    for item in results:
        if isinstance(item, BaseException):
            if not isinstance(item, Exception):
                raise item
            logger.debug(
                "Greenwave /decision probe error: %s",
                _scrub_exception_detail(item, settings),
            )
            continue
        ctx, body = item
        if body is None:
            continue
        decision_checked = True
        raw_reqs = body.get("unsatisfied_requirements")
        if not isinstance(raw_reqs, list):
            continue
        for req in raw_reqs:
            if not isinstance(req, dict):
                continue
            req_type = req.get("type")
            if not isinstance(req_type, str):
                continue
            if req_type == "test-result-failed":
                new_status = "failed"
            elif req_type == "test-result-missing":
                new_status = "missing"
            else:
                continue
            raw_tc = req.get("testcase")
            if not isinstance(raw_tc, str):
                continue
            tc = sanitize_gating_identifier(raw_tc)
            if not tc:
                continue
            prev = statuses.get(tc)
            if prev is None or _STATUS_RANK[new_status] > _STATUS_RANK[prev[0]]:
                statuses[tc] = (new_status, ctx)

    return decision_checked, statuses


async def suggest_greenwave_testcases(
    settings: Settings,
    *,
    job_name: str = "",
    tier: str = "",
    team: str = "",
    subject_type: str | None = None,
    product_version: str = "",
    subject_identifier: str = "",
) -> dict[str, Any]:
    """Suggest ranked Greenwave ``testcase`` candidates for a job push.

    Returns ``{"configured": False, ...}`` immediately when
    ``settings.greenwave_policy_url`` is unset.
    """
    if not settings.greenwave_policy_url:
        return {
            "configured": False,
            "recommended_testcase": "",
            "candidates": [],
            "decision_checked": False,
        }

    api_base = _validate_policy_url(settings.greenwave_policy_url)
    clean_subject_type = normalize_greenwave_subject_type(
        subject_type if subject_type is not None else settings.greenwave_subject_type
    )
    clean_product_version = sanitize_gating_identifier(product_version) or ""
    clean_subject_identifier = sanitize_gating_identifier(subject_identifier) or ""
    clean_job_name = strip_gating_text(job_name or "").strip()
    clean_team = strip_gating_text(team or "").strip()
    normalized_tier = _normalize_tier_value(tier)

    policies = await _fetch_policies(settings, api_base)
    subject_policies = [
        p
        for p in policies
        if isinstance(raw_st := p.get("subject_type"), str)
        and sanitize_gating_identifier(raw_st) == clean_subject_type
    ]

    if clean_product_version:
        specific_matches: list[dict[str, Any]] = []
        wildcard_matches: list[dict[str, Any]] = []
        for policy in subject_policies:
            raw_pv_field = policy.get("product_versions")
            clean_pvs = (
                [
                    clean_pv
                    for pv in raw_pv_field
                    if isinstance(pv, str)
                    and (clean_pv := sanitize_gating_identifier(pv))
                ]
                if isinstance(raw_pv_field, list)
                else []
            )
            if any(
                clean_pv != "*" and fnmatch.fnmatchcase(clean_product_version, clean_pv)
                for clean_pv in clean_pvs
            ):
                specific_matches.append(policy)
            elif "*" in clean_pvs:
                wildcard_matches.append(policy)
        matched_policies = specific_matches or wildcard_matches
    else:
        matched_policies = subject_policies

    candidate_map: dict[str, tuple[str, str, str]] = {}
    policy_id_by_tc_ctx: dict[tuple[str, str], str] = {}
    decision_contexts_set: set[str] = set()

    for policy in matched_policies:
        raw_ctx = policy.get("decision_context")
        ctx = (
            sanitize_gating_identifier(raw_ctx) or ""
            if isinstance(raw_ctx, str)
            else ""
        )
        raw_policy_id = policy.get("id")
        policy_id = (
            sanitize_gating_identifier(raw_policy_id) or ""
            if isinstance(raw_policy_id, str)
            else ""
        )
        if ctx:
            decision_contexts_set.add(ctx)
        raw_rules = policy.get("rules")
        if not isinstance(raw_rules, list):
            continue
        for rule in raw_rules:
            if not isinstance(rule, dict):
                continue
            raw_tc = rule.get("test_case_name")
            if isinstance(raw_tc, str):
                tc = sanitize_gating_identifier(raw_tc)
                if tc:
                    policy_id_by_tc_ctx.setdefault((tc, ctx), policy_id)
                    if tc not in candidate_map:
                        candidate_map[tc] = ("policy", ctx, policy_id)

    decision_checked = False
    if clean_subject_identifier and clean_product_version and decision_contexts_set:
        ordered_contexts = sorted(decision_contexts_set)[:_MAX_DECISION_CONTEXTS]
        decision_checked, decision_statuses = await _query_decision_contexts(
            settings,
            api_base=api_base,
            decision_contexts=ordered_contexts,
            subject_type=clean_subject_type,
            product_version=clean_product_version,
            subject_identifier=clean_subject_identifier,
        )
        for tc, (status, ctx) in decision_statuses.items():
            prev = candidate_map.get(tc)
            if prev is None or _STATUS_RANK[status] > _STATUS_RANK[prev[0]]:
                entry_policy_id = policy_id_by_tc_ctx.get(
                    (tc, ctx), prev[2] if prev is not None else ""
                )
                candidate_map[tc] = (status, ctx, entry_policy_id)

    tier_text = f"tier-{normalized_tier}" if normalized_tier else ""
    context_tokens = _tokenize(f"{clean_job_name} {tier_text} {clean_team}")
    tier_re = (
        re.compile(rf"(?<![a-z0-9])tier[-_]?{re.escape(normalized_tier)}(?![a-z0-9])")
        if normalized_tier
        else None
    )

    candidates: list[_GreenwaveCandidate] = [
        {
            "testcase": tc,
            "status": status,
            "score": _score_testcase(
                tc, context_tokens=context_tokens, tier_re=tier_re
            ),
            "decision_context": ctx,
            "policy_id": entry_policy_id,
        }
        for tc, (status, ctx, entry_policy_id) in candidate_map.items()
    ]
    candidates.sort(
        key=lambda item: (
            -_STATUS_RANK[item["status"]],
            -item["score"],
            len(item["testcase"]),
            item["testcase"],
        )
    )

    recommended_testcase = ""
    if candidates and (
        candidates[0]["status"] in ("failed", "missing") or candidates[0]["score"] > 0
    ):
        recommended_testcase = candidates[0]["testcase"]

    return {
        "configured": True,
        "subject_type": clean_subject_type,
        "product_version": clean_product_version,
        "subject_identifier": clean_subject_identifier,
        "recommended_testcase": recommended_testcase,
        "decision_checked": decision_checked,
        "candidates": candidates,
    }
