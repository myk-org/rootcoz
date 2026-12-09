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
import json
import os
import re
import time
from collections import Counter, OrderedDict
from collections.abc import Sequence
from typing import Any, TypedDict
from urllib.parse import unquote, urlparse, urlsplit, urlunsplit

import httpx

from rootcoz import get_child_logger
from rootcoz.config import (
    Settings,
    normalize_greenwave_subject_type,
    validate_greenwave_product,
    validate_greenwave_url,
)
from rootcoz.exporters.base import ExporterPrerequisiteError
from rootcoz.exporters.greenwave_auth import _scrub_exception_detail, _ssl_kwargs
from rootcoz.exporters.greenwave_exporter import (
    blank_if_placeholders,
    normalize_waiverdb_api_base,
)
from rootcoz.url_utils import has_whitespace_or_control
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

#: Maximum response body size (bytes) accepted from ``GET /policies``.
_MAX_POLICY_RESPONSE_BYTES = 5 * 1024 * 1024

#: Maximum response body size (bytes) accepted from ``POST /decision``.
_MAX_DECISION_RESPONSE_BYTES = 5 * 1024 * 1024

#: Status priority for candidate deduplication and ranking.
_STATUS_RANK: dict[str, int] = {
    "failed": 5,
    "missing": 4,
    "waived": 3,
    "passed": 2,
    "policy": 1,
}


class _GreenwaveCandidate(TypedDict):
    testcase: str
    status: str
    score: int
    decision_context: str
    policy_id: str
    in_policy: bool
    matched_job: bool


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
_V_VERSION_SUFFIX_RE = re.compile(r"^v(?:\d|\*)")
_MINOR_VERSION_END_RE = re.compile(r"(?:^|[-_vV])\d+\.\d+$")

_PolicyCacheKey = tuple[str, bool, str]

#: LRU-bounded TTL cache mapping (api_base, verify_ssl, ca_bundle) -> (expiry, policies).
_policy_cache: OrderedDict[_PolicyCacheKey, tuple[float, list[dict[str, Any]]]] = (
    OrderedDict()
)


class GreenwavePolicyFetchError(RuntimeError):
    """Raised when Greenwave's read-only policy endpoint cannot be queried."""


class _ResponseTooLargeError(RuntimeError):
    """Raised when a streamed Greenwave HTTP response exceeds its byte cap."""


async def _stream_json(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_bytes: int,
    **kwargs: Any,
) -> tuple[int, Any]:
    """Stream an HTTP response with a hard byte cap and decode JSON on HTTP 200."""
    async with client.stream(method, url, **kwargs) as response:
        status_code = response.status_code
        if status_code != 200:
            return status_code, None
        raw_cl = response.headers.get("content-length")
        if raw_cl is not None:
            try:
                content_length = int(raw_cl.strip())
            except ValueError:
                content_length = None
            if content_length is not None and content_length > max_bytes:
                raise _ResponseTooLargeError(
                    f"Response Content-Length {content_length} exceeds {max_bytes} bytes"
                )
        buf = bytearray()
        async for chunk in response.aiter_bytes():
            if len(buf) + len(chunk) > max_bytes:
                raise _ResponseTooLargeError(
                    f"Response body exceeded {max_bytes} bytes"
                )
            buf.extend(chunk)
    return status_code, json.loads(buf)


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


def _normalize_product_filter(raw: str | None) -> str:
    """Validate a Greenwave product filter or raise a prerequisite error."""
    try:
        return validate_greenwave_product(raw)
    except ValueError as exc:
        raise ExporterPrerequisiteError(str(exc)) from exc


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
            status_code, payload = await _stream_json(
                client, "GET", url, max_bytes=_MAX_POLICY_RESPONSE_BYTES
            )
    except _ResponseTooLargeError as exc:
        raise GreenwavePolicyFetchError(
            f"Greenwave policies response exceeded {_MAX_POLICY_RESPONSE_BYTES} bytes"
        ) from exc
    except (httpx.HTTPError, OSError) as exc:
        raise GreenwavePolicyFetchError(
            f"Failed to fetch Greenwave policies: {_scrub_exception_detail(exc, settings)}"
        ) from exc
    except ValueError as exc:
        raise GreenwavePolicyFetchError(
            "Greenwave policies endpoint returned invalid JSON"
        ) from exc

    logger.debug(
        "Fetched Greenwave policies from %s (HTTP %d)",
        url,
        status_code,
    )

    if status_code != 200:
        raise GreenwavePolicyFetchError(
            f"Greenwave policies endpoint returned HTTP {status_code}"
        )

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


def _derive_product_version_prefixes(patterns: Sequence[str]) -> tuple[str, str]:
    """Derive ``(subject_prefix, pv_prefix)`` from policy ``product_versions`` globs.

    ``subject_prefix`` ends in ``-`` or ``_`` before ``v?\\d+`` so
    ``{subject_prefix}{tag}`` avoids doubling a leading ``v`` already present
    on build tags. When every non-wildcard pattern places ``v`` immediately
    after that separator before digits (or ``*``), ``pv_prefix`` preserves that
    ``v`` so ``{pv_prefix}{ver}`` pairs cleanly with bare numeric ``{ver}``.
    """
    candidates = [p for p in patterns if p and p != "*" and not p.startswith("*")]
    if not candidates:
        return "", ""
    raw_prefix = os.path.commonprefix(candidates)
    raw_prefix = _GLOB_SPLIT_RE.split(raw_prefix, maxsplit=1)[0]
    if not raw_prefix:
        return "", ""
    if len(raw_prefix) >= 2 and raw_prefix[-1] == "v" and raw_prefix[-2] in ("-", "_"):
        base_prefix = raw_prefix[:-1]
    elif match := _TRAILING_VERSION_TOKEN_RE.search(raw_prefix):
        base_prefix = raw_prefix[: match.start() + 1]
    elif not raw_prefix.endswith(("-", "_")):
        sep_idx = max(raw_prefix.rfind("-"), raw_prefix.rfind("_"))
        base_prefix = raw_prefix[: sep_idx + 1] if sep_idx >= 0 else ""
    else:
        base_prefix = raw_prefix
    if not base_prefix:
        return "", ""
    subject_prefix = sanitize_gating_identifier(base_prefix) or ""
    if not subject_prefix:
        return "", ""
    uses_v_prefix = all(
        _V_VERSION_SUFFIX_RE.match(candidate[len(base_prefix) :]) is not None
        for candidate in candidates
    )
    pv_prefix = (
        sanitize_gating_identifier(f"{base_prefix}v") or ""
        if uses_v_prefix
        else subject_prefix
    )
    return subject_prefix, pv_prefix


async def inspect_greenwave_policies(
    settings: Settings,
    *,
    query: str | None = None,
    policy_url: str | None = None,
) -> dict[str, Any]:
    """Inspect Greenwave policies and synthesize suggested default templates.

    When *query* is ``None``, defaults to ``settings.greenwave_product``.
    An explicit string (including ``""``) overrides the configured product filter.

    Raises:
        ExporterPrerequisiteError: When *policy_url* (or
            ``settings.greenwave_policy_url``) is missing or fails validation,
            or when *query* (or ``settings.greenwave_product``) fails validation.
        GreenwavePolicyFetchError: When fetching ``GET /policies`` fails.
    """
    raw_url = policy_url if policy_url is not None else settings.greenwave_policy_url
    api_base = _validate_policy_url(raw_url)
    raw_query = query if query is not None else settings.greenwave_product
    effective_query = _normalize_product_filter(raw_query)

    policies = await _fetch_policies(settings, api_base)

    if effective_query:
        q_lower = effective_query.lower()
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

    subject_prefix, pv_prefix = _derive_product_version_prefixes(
        product_version_patterns
    )
    suggested_defaults = {
        "greenwave_subject_type": dominant_subject_type,
        "greenwave_default_subject_identifier": (
            f"{subject_prefix}{{tag}}" if subject_prefix else ""
        ),
        "greenwave_default_product_version": (
            f"{pv_prefix}{{ver}}" if pv_prefix else ""
        ),
        "greenwave_default_testcase": "",
    }

    return {
        "policy_url": api_base,
        "query": effective_query,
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


def _ref_url_matches_job(
    ref_url: str, job_name: str, build_number: int | None
) -> tuple[bool, bool]:
    """Match a ResultsDB ``ref_url`` path segment against *job_name* and optional *build_number*."""
    clean_job = job_name.strip()
    cleaned_url = ref_url.strip()
    if not clean_job or not cleaned_url or has_whitespace_or_control(cleaned_url):
        return False, False
    job_parts = [p.lower() for p in clean_job.split("/") if p]
    if not job_parts:
        return False, False
    try:
        parsed = urlparse(cleaned_url)
        _ = parsed.port
    except ValueError:
        return False, False
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return False, False
    segments_lower = [
        seg.lower() for part in parsed.path.split("/") if (seg := unquote(part))
    ]
    build_str = str(build_number) if build_number is not None else None
    interleaved: list[str] | None = None
    if len(job_parts) > 1:
        interleaved = []
        for idx_part, part in enumerate(job_parts):
            if idx_part > 0:
                interleaved.append("job")
            interleaved.append(part)
    matched = False
    for idx in range(len(segments_lower)):
        for pattern in (job_parts, interleaved):
            if pattern is None:
                continue
            next_idx = idx + len(pattern)
            if segments_lower[idx:next_idx] != pattern:
                continue
            matched = True
            if (
                build_str is not None
                and next_idx < len(segments_lower)
                and segments_lower[next_idx] == build_str
            ):
                return True, True
    return matched, False


def _record_decision_requirements(
    statuses: dict[str, tuple[str, str]],
    raw_reqs: Any,
    *,
    ctx: str,
    satisfied: bool,
) -> None:
    """Record unsatisfied or satisfied Greenwave requirement statuses into *statuses*."""
    if not isinstance(raw_reqs, list):
        return
    for req in raw_reqs:
        if not isinstance(req, dict):
            continue
        req_type = req.get("type")
        if not isinstance(req_type, str) or not req_type:
            continue
        if satisfied:
            if req_type == "waived" or req_type.endswith("-waived"):
                new_status = "waived"
            elif req_type == "test-result-passed":
                new_status = "passed"
            else:
                continue
        else:
            if req_type in ("test-result-failed", "test-result-errored"):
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


def _record_verbose_results(
    job_result_entries: dict[str, tuple[str, bool]],
    raw_results: Any,
    *,
    job_name: str,
    build_number: int | None,
) -> None:
    """Match verbose Greenwave ``results[]`` entries against *job_name* and *build_number*."""
    if not job_name or not isinstance(raw_results, list):
        return
    for res in raw_results:
        if not isinstance(res, dict):
            continue
        raw_ref_url = res.get("ref_url")
        if not isinstance(raw_ref_url, str):
            continue
        matched, exact_build = _ref_url_matches_job(raw_ref_url, job_name, build_number)
        if not matched:
            continue
        raw_tc_obj = res.get("testcase")
        raw_tc_name = raw_tc_obj.get("name") if isinstance(raw_tc_obj, dict) else None
        if not isinstance(raw_tc_name, str):
            continue
        tc = sanitize_gating_identifier(raw_tc_name)
        if not tc:
            continue
        raw_outcome = res.get("outcome")
        if not isinstance(raw_outcome, str):
            continue
        outcome = raw_outcome.strip().upper()
        if outcome in ("FAILED", "ERROR", "NEEDS_INSPECTION"):
            mapped_status = "failed"
        elif outcome in ("PASSED", "INFO"):
            mapped_status = "passed"
        else:
            continue
        prev = job_result_entries.get(tc)
        if prev is None or (exact_build, _STATUS_RANK[mapped_status]) > (
            prev[1],
            _STATUS_RANK[prev[0]],
        ):
            job_result_entries[tc] = (mapped_status, exact_build)


def _candidate_sort_bucket(item: _GreenwaveCandidate) -> int:
    """Rank candidates by gating priority: matched job + blocking policy first."""
    matched_job = item["matched_job"]
    in_policy = item["in_policy"]
    status = item["status"]
    if matched_job and in_policy:
        if status == "failed":
            return 6
        if status == "missing":
            return 5
        if status in ("waived", "passed", "policy"):
            return 1
    if matched_job and not in_policy:
        return 4 if status == "failed" else -2
    if in_policy:
        if status == "failed":
            return 3
        if status == "missing":
            return 2
        if status == "policy":
            return 0
        if status in ("waived", "passed"):
            return -1
    return -2


async def _query_decision_contexts(
    settings: Settings,
    *,
    api_base: str,
    decision_contexts: Sequence[str],
    subject_type: str,
    product_version: str,
    subject_identifier: str,
    job_name: str = "",
    build_number: int | None = None,
) -> tuple[bool, dict[str, tuple[str, str]], dict[str, str]]:
    """Probe ``POST <api_base>/decision`` in parallel, failing soft on errors.

    Returns ``(decision_checked, {testcase: (status, decision_context)}, {testcase: outcome_status})``.
    """
    if not decision_contexts:
        return False, {}, {}

    try:
        client_kwargs = _policy_client_kwargs(settings, timeout=_DECISION_TIMEOUT)
    except OSError as exc:
        logger.debug(
            "Skipping Greenwave /decision probe due to TLS setup error: %s",
            _scrub_exception_detail(exc, settings),
        )
        return False, {}, {}

    url = f"{api_base}/decision"
    clean_job_name = strip_gating_text(job_name or "").strip()

    async def _probe_one(
        client: httpx.AsyncClient, ctx: str, *, verbose: bool
    ) -> tuple[str, dict[str, Any] | None, str]:
        payload: dict[str, Any] = {
            "decision_context": ctx,
            "product_version": product_version,
            "subject_type": subject_type,
            "subject_identifier": subject_identifier,
        }
        if verbose:
            payload["verbose"] = True
        try:
            status_code, body = await _stream_json(
                client,
                "POST",
                url,
                max_bytes=_MAX_DECISION_RESPONSE_BYTES,
                json=payload,
            )
        except _ResponseTooLargeError as exc:
            logger.debug(
                "Greenwave /decision probe for context '%s' exceeded size cap: %s",
                ctx,
                _scrub_exception_detail(exc, settings),
            )
            return ctx, None, "too_large"
        except httpx.TimeoutException as exc:
            logger.debug(
                "Greenwave /decision probe for context '%s' timed out: %s",
                ctx,
                _scrub_exception_detail(exc, settings),
            )
            return ctx, None, "timeout"
        except (httpx.HTTPError, OSError, ValueError) as exc:
            logger.debug(
                "Greenwave /decision probe for context '%s' failed: %s",
                ctx,
                _scrub_exception_detail(exc, settings),
            )
            return ctx, None, "error"
        if status_code != 200:
            logger.debug(
                "Greenwave /decision probe for context '%s' returned HTTP %d",
                ctx,
                status_code,
            )
            return ctx, None, "error"
        if not isinstance(body, dict):
            return ctx, None, "error"
        return ctx, body, ""

    decision_checked = False
    statuses: dict[str, tuple[str, str]] = {}
    job_result_entries: dict[str, tuple[str, bool]] = {}

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            results = await asyncio.gather(
                *(
                    _probe_one(client, ctx, verbose=bool(clean_job_name and idx == 0))
                    for idx, ctx in enumerate(decision_contexts)
                ),
                return_exceptions=True,
            )

            has_verbose_results = False
            skip_verbose_fallback = False
            fallback_ctx_with_reqs: str | None = None
            fallback_ctx_any: str | None = None

            for idx, item in enumerate(results):
                if isinstance(item, BaseException):
                    if not isinstance(item, Exception):
                        raise item
                    logger.debug(
                        "Greenwave /decision probe error: %s",
                        _scrub_exception_detail(item, settings),
                    )
                    continue
                ctx, body, failure_reason = item
                if body is None:
                    if (
                        clean_job_name
                        and idx == 0
                        and failure_reason in ("too_large", "timeout")
                    ):
                        skip_verbose_fallback = True
                        retry_ctx, retry_body, _ = await _probe_one(
                            client, ctx, verbose=False
                        )
                        if retry_body is not None:
                            decision_checked = True
                            _record_decision_requirements(
                                statuses,
                                retry_body.get("unsatisfied_requirements"),
                                ctx=retry_ctx,
                                satisfied=False,
                            )
                            _record_decision_requirements(
                                statuses,
                                retry_body.get("satisfied_requirements"),
                                ctx=retry_ctx,
                                satisfied=True,
                            )
                    continue
                decision_checked = True
                unsat = body.get("unsatisfied_requirements")
                sat = body.get("satisfied_requirements")
                _record_decision_requirements(statuses, unsat, ctx=ctx, satisfied=False)
                _record_decision_requirements(statuses, sat, ctx=ctx, satisfied=True)
                raw_results = body.get("results")
                _record_verbose_results(
                    job_result_entries,
                    raw_results,
                    job_name=clean_job_name,
                    build_number=build_number,
                )
                if (
                    clean_job_name
                    and idx == 0
                    and isinstance(raw_results, list)
                    and len(raw_results) > 0
                ):
                    has_verbose_results = True
                if idx > 0:
                    if fallback_ctx_any is None:
                        fallback_ctx_any = ctx
                    has_reqs = (isinstance(unsat, list) and bool(unsat)) or (
                        isinstance(sat, list) and bool(sat)
                    )
                    if has_reqs and fallback_ctx_with_reqs is None:
                        fallback_ctx_with_reqs = ctx

            fallback_ctx = fallback_ctx_with_reqs or fallback_ctx_any
            if (
                clean_job_name
                and not has_verbose_results
                and not skip_verbose_fallback
                and fallback_ctx is not None
            ):
                _, fb_body, _ = await _probe_one(client, fallback_ctx, verbose=True)
                if fb_body is not None:
                    _record_verbose_results(
                        job_result_entries,
                        fb_body.get("results"),
                        job_name=clean_job_name,
                        build_number=build_number,
                    )
    except (httpx.HTTPError, OSError) as exc:
        logger.debug(
            "Greenwave /decision probe client failed: %s",
            _scrub_exception_detail(exc, settings),
        )
        return False, {}, {}

    if any(exact for _, exact in job_result_entries.values()):
        job_result_matches = {
            tc: status for tc, (status, exact) in job_result_entries.items() if exact
        }
    else:
        job_result_matches = {
            tc: status for tc, (status, _) in job_result_entries.items()
        }
    return decision_checked, statuses, job_result_matches


def _product_version_matches_pattern(pv: str, pattern: str) -> bool:
    """Return True when *pv* matches a Greenwave ``product_versions`` glob.

    Checks exact ``fnmatchcase`` first, then allows a ``major.minor`` *pv*
    (e.g. ``foo-v4.19`` or ``foo-4.19``) to match a patch-wildcard pattern
    (e.g. ``foo-v4.19.*``) via ``f"{pv}.0"``.
    """
    if not pv or not pattern:
        return False
    if fnmatch.fnmatchcase(pv, pattern):
        return True
    if pattern.endswith(".*") and _MINOR_VERSION_END_RE.search(pv):
        return fnmatch.fnmatchcase(f"{pv}.0", pattern)
    return False


async def suggest_greenwave_testcases(
    settings: Settings,
    *,
    job_name: str = "",
    build_number: int | None = None,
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
            "recommendation_reason": "",
            "candidates": [],
            "decision_checked": False,
        }

    api_base = _validate_policy_url(settings.greenwave_policy_url)
    product_filter = _normalize_product_filter(settings.greenwave_product).lower()
    clean_subject_type = normalize_greenwave_subject_type(
        subject_type if subject_type is not None else settings.greenwave_subject_type
    )
    clean_product_version = blank_if_placeholders(
        sanitize_gating_identifier(product_version) or ""
    )
    clean_subject_identifier = blank_if_placeholders(
        sanitize_gating_identifier(subject_identifier) or ""
    )
    clean_job_name = strip_gating_text(job_name or "").strip()
    clean_team = strip_gating_text(team or "").strip()
    normalized_tier = _normalize_tier_value(tier)

    policies = await _fetch_policies(settings, api_base)
    if clean_subject_type:
        subject_policies = [
            p
            for p in policies
            if isinstance(raw_st := p.get("subject_type"), str)
            and sanitize_gating_identifier(raw_st) == clean_subject_type
        ]
    else:
        subject_policies = list(policies)
    if product_filter:
        before_count = len(subject_policies)
        subject_policies = [
            p for p in subject_policies if _policy_matches_query(p, product_filter)
        ]
        if before_count and not subject_policies:
            logger.warning(
                "Greenwave product filter %r matched 0 of %d %r policies",
                product_filter,
                before_count,
                clean_subject_type or "all",
            )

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
                clean_pv != "*"
                and _product_version_matches_pattern(clean_product_version, clean_pv)
                for clean_pv in clean_pvs
            ):
                specific_matches.append(policy)
            elif "*" in clean_pvs:
                wildcard_matches.append(policy)
        matched_policies = specific_matches or wildcard_matches
    else:
        matched_policies = subject_policies

    candidate_map: dict[str, tuple[str, str, str, bool]] = {}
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
                        candidate_map[tc] = ("policy", ctx, policy_id, True)

    decision_subject_type = clean_subject_type
    if not decision_subject_type and matched_policies:
        matched_subject_types = [
            sanitize_gating_identifier(raw_st) or ""
            if isinstance(raw_st := policy.get("subject_type"), str)
            else ""
            for policy in matched_policies
        ]
        if all(matched_subject_types) and len(set(matched_subject_types)) == 1:
            decision_subject_type = matched_subject_types[0]

    decision_checked = False
    job_result_matches: dict[str, str] = {}
    if (
        decision_subject_type
        and clean_subject_identifier
        and clean_product_version
        and decision_contexts_set
    ):
        ordered_contexts = sorted(decision_contexts_set)[:_MAX_DECISION_CONTEXTS]
        (
            decision_checked,
            decision_statuses,
            job_result_matches,
        ) = await _query_decision_contexts(
            settings,
            api_base=api_base,
            decision_contexts=ordered_contexts,
            subject_type=decision_subject_type,
            product_version=clean_product_version,
            subject_identifier=clean_subject_identifier,
            job_name=clean_job_name,
            build_number=build_number,
        )
        for tc, (status, ctx) in decision_statuses.items():
            prev = candidate_map.get(tc)
            if prev is None or _STATUS_RANK[status] > _STATUS_RANK[prev[0]]:
                entry_policy_id = policy_id_by_tc_ctx.get(
                    (tc, ctx), prev[2] if prev is not None else ""
                )
                candidate_map[tc] = (status, ctx, entry_policy_id, True)
        for tc, job_outcome_status in job_result_matches.items():
            if tc not in candidate_map:
                candidate_map[tc] = (job_outcome_status, "", "", False)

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
            "in_policy": in_policy,
            "matched_job": tc in job_result_matches,
        }
        for tc, (status, ctx, entry_policy_id, in_policy) in candidate_map.items()
    ]
    candidates.sort(
        key=lambda item: (
            -_candidate_sort_bucket(item),
            -item["score"],
            len(item["testcase"]),
            item["testcase"],
        )
    )

    recommended_testcase = ""
    recommendation_reason = ""
    blocking_matched = [
        c
        for c in candidates
        if c["matched_job"] and c["in_policy"] and c["status"] in ("failed", "missing")
    ]
    if blocking_matched:
        if len(blocking_matched) == 1 or (
            _candidate_sort_bucket(blocking_matched[0]),
            blocking_matched[0]["score"],
        ) > (
            _candidate_sort_bucket(blocking_matched[1]),
            blocking_matched[1]["score"],
        ):
            recommended_testcase = blocking_matched[0]["testcase"]
            recommendation_reason = "matched_job_blocking"
        else:
            recommendation_reason = "ambiguous"
    elif any(
        c["matched_job"] and c["in_policy"] and c["status"] in ("passed", "waived")
        for c in candidates
    ):
        recommendation_reason = "matched_job_passed"
    elif any(c["matched_job"] and not c["in_policy"] for c in candidates):
        recommendation_reason = "matched_job_non_policy"
    elif not any(c["matched_job"] for c in candidates) and (
        failed_scored := [
            c
            for c in candidates
            if c["in_policy"] and c["status"] == "failed" and c["score"] > 0
        ]
    ):
        if (
            len(failed_scored) == 1
            or failed_scored[0]["score"] > failed_scored[1]["score"]
        ):
            recommended_testcase = failed_scored[0]["testcase"]
            recommendation_reason = "failed_gate_match"
        else:
            recommendation_reason = "ambiguous"
    elif candidates:
        recommendation_reason = "ambiguous"

    return {
        "configured": True,
        "subject_type": decision_subject_type,
        "product_version": clean_product_version,
        "subject_identifier": clean_subject_identifier,
        "recommended_testcase": recommended_testcase,
        "recommendation_reason": recommendation_reason,
        "decision_checked": decision_checked,
        "candidates": candidates,
    }
