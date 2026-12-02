"""GitHub Issues integration for duplicate detection during analysis.

Two questions, two destinations:

- **code fix** — searches the tests repository for issues describing the
  test-side change (``CodeFix.tests_repo_matches``);
- **duplicate** — searches the run's own repositories for an already-filed
  issue matching a ``PRODUCT BUG`` (``ProductBugReport.github_matches``).

Both use the same transport (:func:`search_github_issues`), the same shared
AI relevance filter (``issue_matching.filter_issue_matches_with_ai``) and the
same search loop (``issue_matching.run_tracker_search``).

Mirrors the Jira integration pattern in ``jira.py``.
"""

import asyncio
import contextvars
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from rootcoz import get_child_logger
from rootcoz.bug_creation import parse_github_repo_url
from rootcoz.config import Settings, parse_repo_ref
from rootcoz.feedback import scrub_sensitive_data
from rootcoz.issue_matching import (
    TrackerSearch,
    TrackerSearchSpec,
    collect_product_bug_reports,
    filter_issue_matches_with_ai,
    group_targets_by_keywords,
    run_tracker_search,
    tracker_search,
)
from rootcoz.models import (
    AnalysisDetail,
    CodeFix,
    FailureAnalysis,
    ProductBugReport,
    SimilarIssue,
)
from rootcoz.url_utils import (
    has_whitespace_or_control,
    mask_stored_url,
    redact_urls_in_text,
    strip_url_credentials,
)
from rootcoz.utils import single_line_diagnostic

logger = get_child_logger(__name__)

# Classifications considered "code issues" for tests repo search
_CODE_ISSUE_CLASSIFICATIONS = frozenset({"CODE ISSUE"})

# Known GitHub Issues/PRs search qualifiers (case-insensitive).
# Benign error tokens such as ``status:500`` or ``error:timeout`` are kept and
# wrapped in double quotes so GitHub searches them literally rather than as
# search qualifiers.
_GITHUB_SEARCH_QUALIFIERS = frozenset(
    {
        "archived",
        "assignee",
        "author",
        "base",
        "category",
        "closed",
        "commenter",
        "comments",
        "created",
        "draft",
        "head",
        "in",
        "interactions",
        "involves",
        "is",
        "label",
        "language",
        "linked",
        "locked",
        "mentions",
        "merged",
        "milestone",
        "no",
        "org",
        "owner",
        "project",
        "reactions",
        "reason",
        "repo",
        "review",
        "review-requested",
        "reviewed-by",
        "sha",
        "sort",
        "state",
        "team",
        "team-review-requested",
        "type",
        "updated",
        "user",
        "user-review-requested",
    }
)

_GITHUB_BOOLEAN_OPERATORS = frozenset({"AND", "OR", "NOT"})

_QUOTED_QUALIFIER_RE = re.compile(
    r'(?:^|(?<=[\s(]))[+-]?([A-Za-z][A-Za-z0-9_-]*):"[^"]*"'
)
_QUALIFIER_TOKEN_RE = re.compile(r"^[+-]?([A-Za-z][A-Za-z0-9_-]*):")


def _sanitize_github_search_keyword(keyword: str) -> str:
    """Sanitize a keyword for GitHub Issues search.

    Redacts embedded URL credentials, drops GitHub Search qualifiers and
    standalone boolean operators (``AND``, ``OR``, ``NOT``), and quotes
    surviving tokens carrying syntax-significant characters (such as ``:`` in
    ``status:500`` or ``error:timeout``) so untrusted AI keywords cannot widen
    the search beyond the configured repository.
    """
    cleaned = redact_urls_in_text(keyword)
    cleaned = "".join(
        " " if ch.isspace() else ch
        for ch in cleaned
        if ch.isspace() or ch.isprintable()
    )

    def _drop_known_quoted_qualifier(match: re.Match[str]) -> str:
        if match.group(1).lower() in _GITHUB_SEARCH_QUALIFIERS:
            return " "
        return match.group(0)

    cleaned = _QUOTED_QUALIFIER_RE.sub(_drop_known_quoted_qualifier, cleaned)
    # Break out embedded quotes/backslashes so no token can escape quoting.
    cleaned = cleaned.replace('"', " ").replace("\\", " ")

    safe_tokens: list[str] = []
    for raw_token in cleaned.split():
        core = raw_token.strip("()")
        if not core or core in _GITHUB_BOOLEAN_OPERATORS:
            continue
        qualifier_match = _QUALIFIER_TOKEN_RE.match(core)
        if (
            qualifier_match
            and qualifier_match.group(1).lower() in _GITHUB_SEARCH_QUALIFIERS
        ):
            continue

        if (
            ":" in raw_token
            or "(" in raw_token
            or ")" in raw_token
            or raw_token[0] in ("-", "+")
        ):
            safe_tokens.append(f'"{raw_token}"')
        else:
            safe_tokens.append(raw_token)

    return " ".join(safe_tokens)


# GitHub REST Search API hard limit on the ``q`` query string length.
GITHUB_SEARCH_MAX_QUERY_LENGTH = 256

# Cap on upstream error text copied into one WARNING line (shared with main.py).
UPSTREAM_ERROR_MESSAGE_LIMIT = 300

# Pre-regex bound on untrusted upstream error text and list length so large
# payloads cannot spend excessive CPU before truncation.
_GITHUB_PRE_SCRUB_LIMIT = 4096
_GITHUB_ERROR_ITEMS_LIMIT = 10
_GITHUB_RATE_LIMIT_HEADER_VALUE_LIMIT = 64
_GITHUB_RATE_LIMIT_HEADERS = (
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "x-ratelimit-resource",
    "retry-after",
)

# Per-run pacing and retry bounds for GitHub ``/search/issues`` (30 req/min
# primary limit; GitHub advises serial requests to avoid secondary bursts).
_GITHUB_SEARCH_MAX_CONCURRENCY = 1
_GITHUB_SEARCH_MIN_INTERVAL_SECONDS = 0.25
_GITHUB_SEARCH_MAX_RETRY_AFTER_SECONDS = 5.0
_GITHUB_SEARCH_MAX_RUN_RATE_LIMIT_WAIT_SECONDS = 15.0


def _format_safe_repo_for_log(owner: str, repo: str) -> str:
    """Format an ``owner/repo`` pair safely for logs, masking any ``@token`` suffix."""
    masked = mask_stored_url(f"{owner}/{repo}")
    return _sanitize_github_diagnostic_text(masked, limit=160) or "<invalid>"


def build_github_search_query(keywords: Sequence[str], owner: str, repo: str) -> str:
    """Build a scoped, sanitized, length-bounded GitHub Issues search ``q``.

    Enforces GitHub's 256-character ``q`` limit at whole-token boundaries
    without splitting tokens, unbalancing quotes, or mangling the trailing
    ``repo:<owner>/<repo> is:issue`` qualifiers. Returns an empty string when
    ``owner``/``repo`` are invalid or no searchable token fits.
    """
    if (
        not owner
        or not repo
        or has_whitespace_or_control(owner)
        or has_whitespace_or_control(repo)
        or "@" in owner
        or "@" in repo
    ):
        logger.warning(
            "GitHub search skipped: invalid owner/repo %s",
            _format_safe_repo_for_log(str(owner), str(repo)),
        )
        return ""

    safe_repo = _format_safe_repo_for_log(owner, repo)
    suffix = f" repo:{owner}/{repo} is:issue"
    budget = GITHUB_SEARCH_MAX_QUERY_LENGTH - len(suffix)
    if budget <= 0:
        logger.warning(
            "GitHub search for %s skipped: repo qualifier leaves no budget "
            "within GitHub's %d-char query limit",
            safe_repo,
            GITHUB_SEARCH_MAX_QUERY_LENGTH,
        )
        return ""

    deduped_tokens: list[str] = []
    seen_lower: set[str] = set()
    for kw in keywords:
        sanitized = _sanitize_github_search_keyword(kw)
        if not sanitized:
            continue
        for token in sanitized.split():
            lowered = token.lower()
            if lowered in seen_lower:
                continue
            seen_lower.add(lowered)
            deduped_tokens.append(token)

    if not deduped_tokens:
        non_empty_count = sum(1 for kw in keywords if kw and kw.strip())
        if non_empty_count:
            logger.warning(
                "GitHub search for %s skipped: all %d keyword(s) were "
                "removed by search-query sanitization",
                safe_repo,
                non_empty_count,
            )
        return ""

    selected: list[str] = []
    used = 0
    for token in deduped_tokens:
        if len(token) > budget:
            # A single token longer than the whole budget cannot fit without
            # mid-token slicing; skip it so shorter tokens can still be used.
            continue
        needed = len(token) if not selected else len(token) + 1
        if used + needed > budget:
            break
        selected.append(token)
        used += needed

    if not selected:
        logger.warning(
            "GitHub search for %s skipped: no sanitized keyword token fits "
            "within GitHub's %d-char query limit",
            safe_repo,
            GITHUB_SEARCH_MAX_QUERY_LENGTH,
        )
        return ""

    query = f"{' '.join(selected)}{suffix}"
    if len(selected) < len(deduped_tokens):
        logger.debug(
            "Trimmed GitHub search query for %s to %d chars (%d of %d unique token(s) kept)",
            safe_repo,
            len(query),
            len(selected),
            len(deduped_tokens),
        )
    return query


# AI token-tracking label for each question, kept distinct so spend per
# question stays readable in the usage report.
_CODE_FIX_CALL_TYPE = "tests_repo_filter"
_DUPLICATE_CALL_TYPE = "github_duplicate_filter"


class GitHubSearchError(RuntimeError):
    """A GitHub issue lookup could not be completed (transport or non-200).

    An empty result and a failed lookup must stay distinguishable: ``[]``
    means "searched, found nothing", this exception means "could not ask".
    """


class GitHubRateLimitError(GitHubSearchError):
    """GitHub Search API primary or secondary rate limit reached."""


def _sanitize_github_diagnostic_text(text: str, *, limit: int) -> str:
    """Normalize remote text before scrubbing secrets and capping length.

    ``single_line_diagnostic`` runs first so control-byte-interleaved tokens
    (such as ``ghp_\\x00...`` or ``Bearer\\x00 ...``) cannot bypass secret
    scrubbing and reassemble verbatim afterwards.
    """
    if not text:
        return ""
    normalized = single_line_diagnostic(text[:_GITHUB_PRE_SCRUB_LIMIT])
    if not normalized:
        return ""
    return scrub_sensitive_data(redact_urls_in_text(normalized))[:limit]


def _extract_github_error_message(response: httpx.Response) -> str:
    """Extract sanitized scalar error details from a GitHub JSON response.

    Never reads raw ``response.text`` for logging so non-JSON outage pages or
    echoed request data cannot leak into logs.
    """
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""

    parts: list[str] = []
    for key in ("message", "documentation_url"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())

    errors = payload.get("errors")
    if isinstance(errors, list):
        for item in errors[:_GITHUB_ERROR_ITEMS_LIMIT]:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                item_parts = [
                    val.strip()
                    for field in ("resource", "field", "code", "message")
                    if isinstance((val := item.get(field)), str) and val.strip()
                ]
                if item_parts:
                    parts.append(" ".join(item_parts))

    if not parts:
        return ""
    return _sanitize_github_diagnostic_text(
        " ".join(parts), limit=UPSTREAM_ERROR_MESSAGE_LIMIT
    )


def _extract_rate_limit_headers(response: httpx.Response) -> dict[str, str]:
    """Extract sanitized values for allowlisted GitHub rate-limit headers only."""
    headers: dict[str, str] = {}
    for key in _GITHUB_RATE_LIMIT_HEADERS:
        raw = response.headers.get(key)
        if raw is None:
            continue
        clean = _sanitize_github_diagnostic_text(
            raw, limit=_GITHUB_RATE_LIMIT_HEADER_VALUE_LIMIT
        )
        if clean:
            headers[key] = clean
    return headers


def format_github_response_diagnostic(response: httpx.Response) -> str:
    """Format status, sanitized error message, and rate-limit headers for logs."""
    message = _extract_github_error_message(response) or "<none>"
    rl_headers = _extract_rate_limit_headers(response)
    headers_text = (
        ", ".join(f"{k}={v}" for k, v in rl_headers.items()) if rl_headers else "none"
    )
    return f"status={response.status_code} message={message} headers={headers_text}"


def is_github_rate_limited(response: httpx.Response) -> bool:
    """Return True if *response* indicates a GitHub primary or secondary rate limit."""
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    if (response.headers.get("retry-after") or "").strip():
        return True
    if (response.headers.get("x-ratelimit-remaining") or "").strip() == "0":
        return True
    lowered = response.text.lower()
    return "rate limit" in lowered or "abuse detection" in lowered


def _parse_retry_after_seconds(value: str | None, *, now: float) -> float | None:
    """Parse a ``Retry-After`` header (seconds or HTTP-date) fail-closed."""
    if value is None:
        return None
    raw = value.strip()
    if not raw or len(raw) > _GITHUB_RATE_LIMIT_HEADER_VALUE_LIMIT:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        pass
    else:
        if not math.isfinite(seconds) or seconds < 0.0:
            return None
        return seconds

    try:
        dt = parsedate_to_datetime(raw)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        ts = dt.timestamp()
    except TypeError, ValueError, OverflowError, IndexError, OSError:
        return None
    if not math.isfinite(ts):
        return None
    return max(0.0, ts - now)


def _parse_ratelimit_reset_seconds(value: str | None, *, now: float) -> float | None:
    """Parse an ``X-RateLimit-Reset`` Unix epoch header into wait seconds."""
    if value is None:
        return None
    raw = value.strip()
    if not raw or len(raw) > _GITHUB_RATE_LIMIT_HEADER_VALUE_LIMIT:
        return None
    try:
        reset_epoch = float(raw)
    except TypeError, ValueError, OverflowError:
        return None
    if not math.isfinite(reset_epoch) or reset_epoch <= 0.0:
        return None
    return max(0.0, reset_epoch - now)


class _GitHubSearchLimiter:
    """Per-run concurrency, pacing, retry-wait budget, and short-circuit coordinator."""

    def __init__(
        self,
        *,
        max_concurrency: int | None = None,
        min_interval: float | None = None,
        max_retry_after: float | None = None,
        max_run_rate_limit_wait: float | None = None,
    ) -> None:
        self._semaphore = asyncio.Semaphore(
            _GITHUB_SEARCH_MAX_CONCURRENCY
            if max_concurrency is None
            else max_concurrency
        )
        self._pace_lock = asyncio.Lock()
        self._min_interval = (
            _GITHUB_SEARCH_MIN_INTERVAL_SECONDS
            if min_interval is None
            else min_interval
        )
        self._max_retry_after = (
            _GITHUB_SEARCH_MAX_RETRY_AFTER_SECONDS
            if max_retry_after is None
            else max_retry_after
        )
        self._max_run_rate_limit_wait = (
            _GITHUB_SEARCH_MAX_RUN_RATE_LIMIT_WAIT_SECONDS
            if max_run_rate_limit_wait is None
            else max_run_rate_limit_wait
        )
        self._next_allowed_at: float | None = None
        self._rate_limit_wait_used: float = 0.0
        self._short_circuit_reason: str = ""

    @property
    def is_short_circuited(self) -> bool:
        return bool(self._short_circuit_reason)

    @property
    def short_circuit_reason(self) -> str:
        return self._short_circuit_reason

    def trip(self, reason: str) -> bool:
        """Mark the run short-circuited; returns True on the first transition only."""
        if self._short_circuit_reason:
            return False
        self._short_circuit_reason = reason
        return True

    def reserve_rate_limit_wait(self, wait_seconds: float) -> bool:
        """Reserve *wait_seconds* from both single-wait and per-run budgets."""
        if not math.isfinite(wait_seconds) or wait_seconds < 0.0:
            return False
        if wait_seconds > self._max_retry_after:
            return False
        if self._rate_limit_wait_used + wait_seconds > self._max_run_rate_limit_wait:
            return False
        self._rate_limit_wait_used += wait_seconds
        return True

    def defer_until(self, wait_seconds: float) -> None:
        """Push the next allowed dispatch time out by *wait_seconds*."""
        target = time.monotonic() + max(0.0, wait_seconds)
        if self._next_allowed_at is None or target > self._next_allowed_at:
            self._next_allowed_at = target

    def observe_success(self, response: httpx.Response) -> None:
        """React proactively when HTTP 200 reports ``X-RateLimit-Remaining: 0``."""
        if (response.headers.get("x-ratelimit-remaining") or "").strip() != "0":
            return
        wait = _parse_ratelimit_reset_seconds(
            response.headers.get("x-ratelimit-reset"), now=time.time()
        )
        if wait is not None and self.reserve_rate_limit_wait(wait):
            self.defer_until(wait)
            return
        reason = "GitHub search primary rate limit exhausted (X-RateLimit-Remaining: 0)"
        if self.trip(reason):
            logger.warning(
                "GitHub search primary quota exhausted (%s); short-circuiting "
                "remaining searches in this run",
                format_github_response_diagnostic(response),
            )

    async def wait_turn(self) -> None:
        """Pace consecutive HTTP requests within the run."""
        async with self._pace_lock:
            now = time.monotonic()
            if self._next_allowed_at is not None and self._next_allowed_at > now:
                delay = self._next_allowed_at - now
                self._next_allowed_at = self._next_allowed_at + self._min_interval
            else:
                delay = 0.0
                self._next_allowed_at = now + self._min_interval
        if delay > 0.0:
            await asyncio.sleep(delay)

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        async with self._semaphore:
            yield

    @contextmanager
    def activate(self) -> Iterator[None]:
        token = _ACTIVE_GITHUB_SEARCH_LIMITER.set(self)
        try:
            yield
        finally:
            _ACTIVE_GITHUB_SEARCH_LIMITER.reset(token)


_ACTIVE_GITHUB_SEARCH_LIMITER: contextvars.ContextVar[_GitHubSearchLimiter | None] = (
    contextvars.ContextVar("_ACTIVE_GITHUB_SEARCH_LIMITER", default=None)
)


@contextmanager
def github_search_run_scope() -> Iterator[None]:
    """Share one GitHub search limiter across all enrichment steps in a run.

    Wrapping both ``enrich_with_tests_repo_matches`` and
    ``enrich_with_github_duplicate_matches`` in this scope preserves serial
    pacing, the cumulative 15-second rate-limit wait budget, and any tripped
    short-circuit across the entire analysis run instead of resetting them
    between phases.
    """
    if _ACTIVE_GITHUB_SEARCH_LIMITER.get() is not None:
        yield
        return
    limiter = _GitHubSearchLimiter()
    with limiter.activate():
        yield


@contextmanager
def _active_or_new_github_search_limiter() -> Iterator[_GitHubSearchLimiter]:
    """Reuse an outer run's active limiter if present, else scope a fresh one."""
    existing = _ACTIVE_GITHUB_SEARCH_LIMITER.get()
    if existing is not None:
        yield existing
        return
    limiter = _GitHubSearchLimiter()
    with limiter.activate():
        yield limiter


async def search_github_issues(
    keywords: list[str],
    repo_url: str,
    github_token: str = "",
    max_results: int = 10,
    *,
    timeout: float = 15.0,
    sort: str | None = "updated",
    order: str | None = "desc",
) -> list[dict[str, Any]]:
    """Search GitHub Issues API for issues matching the given keywords.

    Args:
        keywords: Search terms to look for.
        repo_url: GitHub repository URL (e.g. https://github.com/owner/repo).
        github_token: Optional GitHub token for authenticated requests.
        max_results: Maximum number of results to return.
        timeout: HTTP timeout in seconds.
        sort: Optional GitHub search ``sort`` parameter (omit when ``None``).
        order: Optional GitHub search ``order`` parameter (omit when ``None``).

    Returns:
        List of candidate dicts with key, title, description, status, url.
        Empty list when there is nothing to search (no keywords, unparseable
        repository URL, or no searchable token fits within 256 chars).

    Raises:
        GitHubRateLimitError: On an unrecovered 403/429 rate limit.
        GitHubSearchError: On a transport error or other non-200 response.
    """
    if not keywords:
        return []

    try:
        owner, repo = parse_github_repo_url(repo_url)
    except ValueError:
        logger.warning(
            "Could not parse GitHub repo URL for issue search: %s",
            mask_stored_url(str(repo_url).strip()),
        )
        return []

    search_query = build_github_search_query(keywords, owner, repo)
    if not search_query:
        return []

    safe_repo = _format_safe_repo_for_log(owner, repo)
    headers: dict[str, str] = {"Accept": "application/vnd.github.v3+json"}
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    params: dict[str, Any] = {
        "q": search_query,
        "per_page": max_results,
    }
    if sort:
        params["sort"] = sort
    if order:
        params["order"] = order

    limiter = _ACTIVE_GITHUB_SEARCH_LIMITER.get()

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt in (0, 1):
                if limiter is not None:
                    if limiter.is_short_circuited:
                        raise GitHubRateLimitError(limiter.short_circuit_reason)
                    await limiter.wait_turn()
                    if limiter.is_short_circuited:
                        raise GitHubRateLimitError(limiter.short_circuit_reason)

                resp = await client.get(
                    "https://api.github.com/search/issues",
                    params=params,
                    headers=headers,
                )
                if resp.status_code == 200:
                    if limiter is not None:
                        limiter.observe_success(resp)
                    data = resp.json()
                    candidates: list[dict[str, Any]] = []
                    for item in data.get("items", []):
                        candidates.append(
                            {
                                "key": str(item["number"]),
                                "title": item.get("title", ""),
                                "summary": item.get("title", ""),
                                "description": item.get("body", "") or "",
                                "status": item.get("state", ""),
                                "url": item.get("html_url", ""),
                                "number": item["number"],
                            }
                        )
                    return candidates

                diagnostic = format_github_response_diagnostic(resp)
                if is_github_rate_limited(resp):
                    now = time.time()
                    wait = _parse_retry_after_seconds(
                        resp.headers.get("retry-after"), now=now
                    )
                    if (
                        wait is None
                        and (resp.headers.get("x-ratelimit-remaining") or "").strip()
                        == "0"
                    ):
                        wait = _parse_ratelimit_reset_seconds(
                            resp.headers.get("x-ratelimit-reset"), now=now
                        )
                    can_retry = (
                        attempt == 0
                        and wait is not None
                        and (
                            limiter.reserve_rate_limit_wait(wait)
                            if limiter is not None
                            else wait <= _GITHUB_SEARCH_MAX_RETRY_AFTER_SECONDS
                        )
                    )
                    if can_retry and wait is not None:
                        logger.warning(
                            "GitHub Issues search rate-limited for %s (%s); "
                            "retrying once after %.2fs",
                            safe_repo,
                            diagnostic,
                            wait,
                        )
                        await asyncio.sleep(wait)
                        continue

                    logger.warning(
                        "GitHub Issues search rate-limited for %s (%s)",
                        safe_repo,
                        diagnostic,
                    )
                    raise GitHubRateLimitError(
                        f"GitHub Issues search returned status {resp.status_code} "
                        "(rate limited)"
                    )

                logger.warning(
                    "GitHub Issues search failed for %s (%s)",
                    safe_repo,
                    diagnostic,
                )
                raise GitHubSearchError(
                    f"GitHub Issues search returned status {resp.status_code}"
                )
    except GitHubSearchError:
        raise
    except Exception as exc:
        raise GitHubSearchError("GitHub Issues search failed") from exc

    # Unreachable: the 2-iteration loop either returns or raises.
    raise GitHubSearchError("GitHub Issues search exhausted retries")


def run_repo_urls(
    tests_repo_url: str, additional_repos: Sequence[Any]
) -> tuple[list[str], int]:
    """GitHub repository URLs the duplicate search may search.

    The run's own repositories: the effective ``TESTS_REPO_URL`` plus every
    ``additional_repos`` entry, filtered to GitHub and deduplicated.

    Credentials are stripped *before* parsing: a clone URL may carry userinfo
    (a ``user:secret`` pair before the host), which the GitHub URL pattern
    rejects — stripping first keeps the repository searchable with the
    deployment credential and leaves nothing secret in the recorded scope.

    Returns:
        The searchable URLs and the number of configured entries that were not
        GitHub-searchable, so the record can name that instead of pretending
        nothing was configured.
    """
    raw_urls: list[str] = [tests_repo_url] if tests_repo_url else []
    for repo in additional_repos or ():
        url = repo.get("url") if isinstance(repo, dict) else getattr(repo, "url", "")
        raw_urls.append(str(url or ""))

    urls: list[str] = []
    skipped = 0
    for raw in raw_urls:
        try:
            without_ref, _ = parse_repo_ref(str(raw).strip())
            clean = strip_url_credentials(without_ref)
            owner, repo_name = parse_github_repo_url(clean)
        except ValueError:
            # A stored URL ``urlsplit`` rejects is one skipped repo, not a failed
            # duplicate search (#562 Rule 2). Masked: it may carry a credential.
            # A stored value can be schemeless, so mask the query regardless of
            # scheme: it may carry a token.
            logger.debug(
                "Not a GitHub repository, skipping duplicate search: %s",
                mask_stored_url(str(raw).strip()),
            )
            skipped += 1
            continue
        canonical = f"https://github.com/{owner}/{repo_name}"
        if canonical not in urls:
            urls.append(canonical)
    return urls, skipped


def duplicate_search_blocker(
    deployment: Settings,
    github_token: str,
    repo_urls: Sequence[str],
    skipped_repos: int = 0,
) -> str:
    """Why the GitHub duplicate search cannot run; ``""`` when it can.

    Read-only: the gate is ``enable_github_issues is not False`` (an explicit
    false disables it, the ``feedback_enabled`` precedent), a deployment token
    and at least one repository — never the issue-creation preconditions of
    ``Settings.github_issues_enabled``.
    """
    if deployment.enable_github_issues is False:
        return (
            "GitHub duplicate search is disabled on this deployment "
            "(ENABLE_GITHUB_ISSUES is false)"
        )
    if not github_token:
        return (
            "GitHub duplicate search cannot run: GITHUB_TOKEN is not "
            "configured on this deployment"
        )
    if not repo_urls:
        if skipped_repos:
            return (
                "GitHub duplicate search cannot run: "
                f"{skipped_repos} configured repository/repositories "
                "is/are not GitHub URLs"
            )
        return (
            "GitHub duplicate search cannot run: no repository is in scope "
            "(configure TESTS_REPO_URL or additional_repos)"
        )
    return ""


def _to_similar_issues(candidates: Sequence[dict[str, Any]]) -> list[SimilarIssue]:
    """Convert candidates to SimilarIssue objects, deduplicated by url."""
    seen: set[str] = set()
    matches: list[SimilarIssue] = []
    for candidate in candidates:
        url = candidate.get("url", "")
        if url in seen:
            continue
        seen.add(url)
        matches.append(
            SimilarIssue(
                number=candidate.get("number"),
                title=candidate.get("title", ""),
                url=url,
                status=candidate.get("status", ""),
            )
        )
    return matches


def _evaluations_to_similar_issues(
    evaluations: Sequence[dict[str, Any]], candidates: Sequence[dict[str, Any]]
) -> list[SimilarIssue]:
    """Keep the relevant candidates, in the AI's order, deduplicated by url."""
    candidate_by_key = {c["key"]: c for c in candidates}
    return _to_similar_issues(
        [
            candidate_by_key[ev["key"]]
            for ev in evaluations
            if ev["key"] in candidate_by_key
        ]
    )


def _namespace_candidates(
    candidates: Sequence[dict[str, Any]], repo_url: str
) -> list[dict[str, Any]]:
    """Give each candidate a repository-unique ``key``.

    The shared AI filter uses ``key`` as the sole candidate identity, but
    GitHub issue numbers are per repository — ``repo-a#42`` and ``repo-b#42``
    would collide in one filter call. Returns copies; the key is internal and
    never reaches ``SimilarIssue``.
    """
    try:
        owner, repo = parse_github_repo_url(repo_url)
    except ValueError:
        return list(candidates)
    return [
        {
            **candidate,
            "key": f"{owner}/{repo}#{candidate.get('number', candidate['key'])}",
        }
        for candidate in candidates
    ]


def _github_filter(
    call_type: str,
    ai_provider: str,
    ai_model: str,
    ai_call_timeout: int | None,
    job_id: str,
) -> Callable[[str, str, list[dict[str, Any]]], Awaitable[list[SimilarIssue] | None]]:
    """The relevance filter for one GitHub question, ready for the shared loop.

    Closes over the per-call AI facts (provider, model, timeout, ``job_id``
    and the question's ``call_type``) so the adapters pass one value. The
    conversion to ``SimilarIssue`` is inside the closure, so a malformed AI
    key costs its keyword set instead of abandoning the record.
    """

    async def _filter(
        bug_title: str, bug_description: str, candidates: list[dict[str, Any]]
    ) -> list[SimilarIssue] | None:
        evaluations = await filter_issue_matches_with_ai(
            bug_title=bug_title,
            bug_description=bug_description,
            candidates=candidates,
            ai_provider=ai_provider,
            ai_model=ai_model,
            ai_call_timeout=ai_call_timeout,
            job_id=job_id,
            call_type=call_type,
        )
        if evaluations is None:
            return None
        return _evaluations_to_similar_issues(evaluations, candidates)

    return _filter


def _collect_code_fix_reports(
    failures: Sequence[FailureAnalysis],
) -> list[tuple[FailureAnalysis, CodeFix]]:
    """Collect all failures with CodeFix instances that have search keywords.

    Args:
        failures: List of failure analyses to scan.

    Returns:
        List of (failure, code_fix) tuples for code issue failures.
    """
    results: list[tuple[FailureAnalysis, CodeFix]] = []
    for failure in failures:
        detail: AnalysisDetail = failure.analysis
        if (
            isinstance(detail.code_fix, CodeFix)
            and detail.classification.upper() in _CODE_ISSUE_CLASSIFICATIONS
        ):
            results.append((failure, detail.code_fix))
    return results


def _code_fix_bug_context(pair: tuple[FailureAnalysis, CodeFix]) -> tuple[str, str]:
    """AI context for the code-fix question: the proposed change and the test."""
    failure, code_fix = pair
    return (
        f"{code_fix.file}: {code_fix.change}",
        (
            f"Test: {failure.test_name}\n"
            f"Error: {failure.display_error}\n"
            f"Analysis: {failure.analysis.details}"
        ),
    )


def _make_paced_github_search(
    github_token: str,
    limiter: _GitHubSearchLimiter,
) -> Callable[[tuple[str, ...], str], Awaitable[list[dict[str, Any]] | None]]:
    """Build the paced, short-circuiting ``search_one`` callback for a run."""

    async def _search_one(
        keywords: tuple[str, ...], target: str
    ) -> list[dict[str, Any]] | None:
        async with limiter.slot():
            if limiter.is_short_circuited:
                logger.debug(
                    "Skipping GitHub search for %s: %s",
                    mask_stored_url(target),
                    limiter.short_circuit_reason,
                )
                return None
            try:
                return await search_github_issues(list(keywords), target, github_token)
            except GitHubRateLimitError as exc:
                if limiter.trip(str(exc)):
                    logger.warning(
                        "GitHub search rate limit hit; short-circuiting "
                        "remaining searches in this run (%s)",
                        exc,
                    )
                return None

    return _search_one


async def enrich_with_tests_repo_matches(
    failures: Sequence[FailureAnalysis],
    settings: Settings,
    ai_provider: str = "",
    ai_model: str = "",
    job_id: str = "",
) -> None:
    """Search GitHub Issues for matching issues and attach results in-place.

    Collects CODE ISSUE failures with tests_repo_search_keywords,
    deduplicates by keyword set, and runs the shared search loop
    (:func:`~rootcoz.issue_matching.run_tracker_search`), which attaches
    results to each ``CodeFix.tests_repo_matches``.

    This function never raises — all errors are logged and swallowed
    so the analysis pipeline is never interrupted.

    Args:
        failures: Failure analyses to enrich (modified in-place).
        settings: Application settings with tests repo configuration.
        ai_provider: AI provider for relevance filtering.
        ai_model: AI model for relevance filtering.
        job_id: Job identifier for token usage tracking.
    """
    tests_repo_url = settings.tests_repo_url
    if not tests_repo_url:
        return

    github_token = (
        settings.github_token.get_secret_value() if settings.github_token else ""
    )

    code_fix_pairs = _collect_code_fix_reports(failures)
    if not code_fix_pairs:
        return

    keyword_to_pairs = group_targets_by_keywords(
        code_fix_pairs, lambda pair: pair[1].tests_repo_search_keywords
    )

    if not keyword_to_pairs:
        logger.debug(
            "No CODE ISSUE failures with tests_repo_search_keywords, "
            "skipping GitHub Issues lookup"
        )
        return

    logger.info(
        "Searching GitHub Issues for %d unique keyword set(s) across %d CODE ISSUE failure(s)",
        len(keyword_to_pairs),
        len(code_fix_pairs),
    )

    def _attach(
        pair: tuple[FailureAnalysis, CodeFix], matches: list[SimilarIssue]
    ) -> None:
        pair[1].tests_repo_matches = matches

    repo_url = strip_url_credentials(str(tests_repo_url))
    filter_matches = (
        _github_filter(
            _CODE_FIX_CALL_TYPE,
            ai_provider,
            ai_model,
            settings.ai_call_timeout,
            job_id,
        )
        if ai_provider and ai_model
        else None
    )

    try:
        # This search answers the code-fix question, so its record is not one
        # of the two the caller stamps on the result.
        with _active_or_new_github_search_limiter() as limiter:
            spec = TrackerSearchSpec(
                label="GitHub tests-repo search",
                search_label="GitHub issue search(es)",
                filter_label="GitHub relevance filter",
                scope=[repo_url],
                search_targets=(repo_url,),
                search_one=_make_paced_github_search(github_token, limiter),
                namespace=_namespace_candidates,
                bug_context=_code_fix_bug_context,
                filter_matches=filter_matches,
                all_matches=_to_similar_issues,
                attach=_attach,
            )
            await run_tracker_search(keyword_to_pairs, spec, job_id=job_id)
    except Exception:
        logger.exception("GitHub Issues enrichment failed unexpectedly")


async def enrich_with_github_duplicate_matches(
    failures: Sequence[FailureAnalysis],
    settings: Settings,
    github_token: str,
    ai_provider: str = "",
    ai_model: str = "",
    job_id: str = "",
    repo_urls: Sequence[str] = (),
) -> TrackerSearch:
    """Search the run's repositories for an already-filed copy of each bug.

    Collects ``PRODUCT BUG`` failures carrying ``jira_search_keywords`` (the
    same population and the same tracker-neutral terms the Jira search uses),
    searches every repository in ``repo_urls`` with per-run pacing and
    rate-limit short-circuiting, filters with the shared AI relevance step, and
    attaches the survivors to ``ProductBugReport.github_matches``.

    Never raises: a broken tracker is recorded in the returned
    :class:`~rootcoz.issue_matching.TrackerSearch`, never propagated.

    Args:
        failures: Failure analyses to enrich (modified in-place).
        settings: Settings the AI call is configured from.
        github_token: The *deployment* token — read by the caller from
            ``config.get_settings()``, never from the request.
        ai_provider: AI provider for relevance filtering.
        ai_model: AI model for relevance filtering.
        job_id: Job identifier for token usage tracking.
        repo_urls: GitHub repository URLs in scope.
    """
    scope = [strip_url_credentials(url) for url in repo_urls]
    blocker = duplicate_search_blocker(settings, github_token, scope)
    if blocker:
        logger.info("GitHub duplicate search not run for job=%s: %s", job_id, blocker)
        return tracker_search(reason=blocker, scope=scope)

    keyword_to_reports = group_targets_by_keywords(
        collect_product_bug_reports(failures),
        lambda report: report.jira_search_keywords,
    )

    if not keyword_to_reports:
        reason = "no PRODUCT BUG failure carried search keywords"
        logger.info("GitHub duplicate search not run for job=%s: %s", job_id, reason)
        return tracker_search(reason=reason, scope=scope)

    logger.info(
        "Searching GitHub for %d unique keyword set(s) across %d repository(ies) "
        "for job=%s",
        len(keyword_to_reports),
        len(scope),
        job_id,
    )

    def _attach(report: ProductBugReport, matches: list[SimilarIssue]) -> None:
        report.github_matches = matches

    filter_matches = (
        _github_filter(
            _DUPLICATE_CALL_TYPE,
            ai_provider,
            ai_model,
            settings.ai_call_timeout,
            job_id,
        )
        if ai_provider and ai_model
        else None
    )

    try:
        with _active_or_new_github_search_limiter() as limiter:
            spec = TrackerSearchSpec(
                label="GitHub duplicate search",
                search_label="GitHub issue search(es)",
                filter_label="GitHub relevance filter",
                scope=scope,
                search_targets=scope,
                search_one=_make_paced_github_search(github_token, limiter),
                namespace=_namespace_candidates,
                bug_context=lambda report: (report.title, report.description),
                filter_matches=filter_matches,
                all_matches=_to_similar_issues,
                attach=_attach,
            )
            return await run_tracker_search(keyword_to_reports, spec, job_id=job_id)
    except Exception:
        logger.exception("GitHub duplicate enrichment failed unexpectedly")
        return tracker_search(
            reason="GitHub duplicate search failed unexpectedly", scope=scope
        )
