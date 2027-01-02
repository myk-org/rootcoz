"""Shared GitLab helpers: token probe, repo URL parsing, and issue operations."""

from __future__ import annotations

import re
import ssl
from typing import Any
from urllib.parse import SplitResult, quote, urlsplit

import httpx

from rootcoz import get_child_logger
from rootcoz.attribution import AiProvenance, apply_ai_attribution
from rootcoz.config import (
    get_settings,
    invalid_token_result,
    is_sendable_bearer_value,
    matches_deployment_secret,
    normalize_gitlab_url,
)
from rootcoz.error_messages import deployment_credential_message
from rootcoz.url_utils import (
    canonicalize_hostname,
    has_whitespace_or_control,
    mask_stored_url,
    normalize_default_port,
    strip_trailing_dot_git,
    strip_url_credentials,
)

logger = get_child_logger(__name__)

# Not in url_utils.DEFAULT_SCHEME_PORTS, which stays HTTP(S)-only for origin_of/bug_creation.
_GIT_DEFAULT_PORT = 9418
_PERCENT_HEX_RE = re.compile(r"%([0-9A-Fa-f]{2})")
_RFC3986_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~-"
)
_LEADING_TAG_PREFIX_RE = re.compile(r"^(?:\s*\[[^\]]+\]\s*)+")
_KEYWORD_SPLIT_RE = re.compile(r"(?:\s+|::)+")
_KEYWORD_STRIP_CHARS = ":;,()[]{}'\"`"
_GITLAB_SEARCH_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "when",
        "while",
        "into",
        "after",
        "before",
        "during",
        "over",
        "under",
        "above",
        "below",
        "fails",
        "failed",
        "failing",
        "failure",
        "bug",
        "product",
        "automation",
        "infrastructure",
        "test",
        "tests",
        "issue",
        "error",
        "waiting",
        "about",
        "cannot",
        "could",
        "should",
        "would",
    }
)
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_LEADING_SLASH_LINE_RE = re.compile(r"^([ \t]*)/")
_INDENTED_CODE_LINE_RE = re.compile(r"^(?:[ ]{4}|[ ]{0,3}\t)")
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
_HTML_COMMENT_OPEN_RE = re.compile(r"^[ ]{0,3}<!--")
_HTML_COMMENT_END_RE = re.compile(r"-->")
_HTML_RAW_BLOCK_OPEN_RE = re.compile(
    r"^[ ]{0,3}<(pre|script|style|textarea)(?:[\s>]|$)",
    re.IGNORECASE,
)
_HTML_RAW_BLOCK_END_RES: dict[str, re.Pattern[str]] = {
    tag: re.compile(rf"</{tag}[ \t]*>", re.IGNORECASE)
    for tag in ("pre", "script", "style", "textarea")
}


def _decode_unreserved_percent(segment: str) -> str:
    """Decode only percent-encoded RFC 3986 unreserved characters in *segment*."""

    def _replace(match: re.Match[str]) -> str:
        ch = chr(int(match.group(1), 16))
        return ch if ch in _RFC3986_UNRESERVED else match.group(0)

    return _PERCENT_HEX_RE.sub(_replace, segment)


class GitLabDeploymentCredentialRefused(ValueError):
    """A GitLab WRITE presented the deployment's own ``GITLAB_TOKEN``.

    Subclasses ``ValueError`` so refusal mapping answers 400 with ``str(exc)``
    and ``_create_may_have_filed`` classifies it as provably not filed, while
    allowing audit handlers to record ``outcome="denied"``.
    """


class GitLabUnreadableResponseError(RuntimeError):
    """GitLab returned an unreadable 2xx response after accepting a create request."""


def is_ssl_error(exc: BaseException) -> bool:
    """Return True if *exc* or any chained cause/context is an ``ssl.SSLError``."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, ssl.SSLError):
            return True
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return False


def require_caller_gitlab_token(gitlab_token: str, *, warn: bool = True) -> None:
    """Refuse a GitLab write whose token equals the deployment's own GitLab token.

    Resolves :func:`rootcoz.config.get_settings` inside the guard so callers
    cannot weaken the check by passing a stripped ``Settings`` object. Never
    echoes the token value.

    Args:
        gitlab_token: Caller-supplied GitLab token.
        warn: Emit a warning log when refused. Pass ``False`` from read-only
            gating paths (such as chat tool listing) to avoid noisy logs.

    Raises:
        GitLabDeploymentCredentialRefused: When *gitlab_token* matches the
            configured deployment token.
    """
    if matches_deployment_secret(gitlab_token, get_settings().gitlab_token):
        if warn:
            logger.warning(
                "Refusing to create a GitLab issue with the deployment's own GitLab token"
            )
        raise GitLabDeploymentCredentialRefused(deployment_credential_message("GitLab"))


def _same_gitlab_origin(
    parsed_base: SplitResult,
    parsed_url: SplitResult,
) -> bool:
    """Return True when *parsed_url* targets the same GitLab origin as *parsed_base*."""
    base_scheme = parsed_base.scheme.lower()
    url_scheme = parsed_url.scheme.lower()
    if base_scheme not in ("http", "https"):
        return False
    if url_scheme not in (base_scheme, "git"):
        return False
    if (
        not parsed_base.hostname
        or not parsed_url.hostname
        or parsed_base.netloc.endswith(":")
        or parsed_url.netloc.endswith(":")
    ):
        return False
    base_host = canonicalize_hostname(parsed_base.hostname)
    url_host = canonicalize_hostname(parsed_url.hostname)
    if base_host is None or url_host is None or url_host != base_host:
        return False
    try:
        base_port = normalize_default_port(base_scheme, parsed_base.port)
        url_port = (
            (None if parsed_url.port in (None, _GIT_DEFAULT_PORT) else parsed_url.port)
            if url_scheme == "git"
            else normalize_default_port(url_scheme, parsed_url.port)
        )
    except ValueError:
        return False
    return url_port == base_port


def parse_gitlab_repo_url(repo_url: str, gitlab_url: str) -> tuple[str, str]:
    """Validate *repo_url* against *gitlab_url* and return ``(base_url, project_path)``.

    Supports ``https://``, ``http://``, and ``git://`` schemes. Embedded
    credentials, query strings, and fragments are stripped before matching.
    Host is matched case-insensitively (with IDNA canonicalization) and port
    must match *gitlab_url* (with default ``http``/``https``/``git`` ports
    normalized). Any base subpath prefix on
    *gitlab_url* must match at a path-segment boundary. Supports nested GitLab
    groups (``group/subgroup/project``), strips ``.git`` and trailing ``/``,
    and requires at least two non-empty safe segments.

    Raises:
        ValueError: When *gitlab_url* is missing/invalid or *repo_url* does not
            identify a valid project on that GitLab instance. Raw credentials
            are never echoed.
    """
    base_url = normalize_gitlab_url(gitlab_url)
    if not base_url:
        raise ValueError("GitLab URL is not configured")

    raw = str(repo_url).strip()
    masked = mask_stored_url(raw)
    if not raw or has_whitespace_or_control(raw):
        raise ValueError(f"Cannot parse GitLab repo URL: {masked}")

    cleaned = strip_url_credentials(raw)
    if not cleaned or has_whitespace_or_control(cleaned):
        raise ValueError(f"Cannot parse GitLab repo URL: {masked}")

    try:
        base_parsed = urlsplit(base_url)
        repo_parsed = urlsplit(cleaned)
    except ValueError as exc:
        raise ValueError(f"Cannot parse GitLab repo URL: {masked}") from exc

    if (
        not _same_gitlab_origin(base_parsed, repo_parsed)
        or repo_parsed.username is not None
        or repo_parsed.password is not None
        or "@" in repo_parsed.netloc
    ):
        raise ValueError(f"Cannot parse GitLab repo URL: {masked}")

    base_path = base_parsed.path.rstrip("/")
    repo_path = repo_parsed.path
    if base_path:
        if not repo_path.startswith(f"{base_path}/"):
            raise ValueError(f"Cannot parse GitLab repo URL: {masked}")
        rel_path = repo_path[len(base_path) :]
    else:
        rel_path = repo_path

    if not rel_path.startswith("/"):
        raise ValueError(f"Cannot parse GitLab repo URL: {masked}")

    raw_segments = rel_path[1:].rstrip("/").split("/")
    if len(raw_segments) < 2:
        raise ValueError(f"Cannot parse GitLab repo URL: {masked}")

    normalized_segments: list[str] = []
    for raw_seg in raw_segments:
        seg = _decode_unreserved_percent(raw_seg)
        if (
            not seg
            or seg in (".", "..")
            or ".." in seg
            or "%" in seg
            or "/" in seg
            or "\\" in seg
            or "@" in seg
            or has_whitespace_or_control(seg)
        ):
            raise ValueError(f"Cannot parse GitLab repo URL: {masked}")
        normalized_segments.append(seg)

    last_seg = strip_trailing_dot_git(normalized_segments[-1])
    if not last_seg or last_seg == "." or ".." in last_seg:
        raise ValueError(f"Cannot parse GitLab repo URL: {masked}")
    normalized_segments[-1] = last_seg

    return base_url, "/".join(normalized_segments)


def _gitlab_project_issues_url(base_url: str, project_path: str) -> str:
    """Return the GitLab REST v4 issues endpoint URL for *project_path*."""
    return f"{base_url}/api/v4/projects/{quote(project_path, safe='')}/issues"


def _gitlab_http_client(*, verify: bool, timeout: float) -> httpx.AsyncClient:
    """Return an ``httpx.AsyncClient`` for GitLab API requests without redirects."""
    return httpx.AsyncClient(
        timeout=timeout,
        verify=verify,
        follow_redirects=False,
    )


def _parse_gitlab_issue_fields(
    item: Any, *, base_url: str, project_path: str
) -> tuple[str, int, str]:
    """Validate and extract ``(canonical_url, iid, title)`` from a GitLab issue JSON object."""
    if not isinstance(item, dict):
        raise TypeError("Expected JSON object in GitLab issue response")
    issue_number = item["iid"]
    if (
        not isinstance(issue_number, int)
        or isinstance(issue_number, bool)
        or issue_number <= 0
    ):
        raise TypeError("Expected positive integer iid in GitLab issue response")
    issue_title = item["title"]
    if not isinstance(issue_title, str):
        raise TypeError("Expected string title in GitLab issue response")

    issue_kind = "issues"
    raw_web_url = item.get("web_url")
    if isinstance(raw_web_url, str):
        try:
            raw_path = urlsplit(raw_web_url).path.rstrip("/")
        except ValueError:
            raw_path = ""
        if raw_path.endswith(f"/-/work_items/{issue_number}"):
            issue_kind = "work_items"

    canonical_url = f"{base_url}/{project_path}/-/{issue_kind}/{issue_number}"
    return canonical_url, issue_number, issue_title


def _gitlab_keyword_tier(token: str) -> int:
    """Classify a search keyword by distinctiveness (0 = highest, 2 = lowest)."""
    if "_" in token or "." in token:
        return 0
    has_internal_upper = any(ch.islower() for ch in token) and any(
        ch.isupper() for ch in token[1:]
    )
    has_mixed_alnum = any(ch.isdigit() for ch in token) and any(
        ch.isalpha() for ch in token
    )
    if has_internal_upper or has_mixed_alnum:
        return 1
    return 2


def _extract_gitlab_search_keywords(title: str) -> list[str]:
    """Extract deduplicated, distinctiveness-ordered keywords from an issue title."""
    stripped = _LEADING_TAG_PREFIX_RE.sub("", title or "").strip()
    if not stripped:
        return []

    seen: set[str] = set()
    tiers: tuple[list[str], list[str], list[str]] = ([], [], [])
    for raw_token in _KEYWORD_SPLIT_RE.split(stripped):
        token = raw_token.strip(_KEYWORD_STRIP_CHARS)
        lower = token.lower()
        if len(token) < 3 or lower in _GITLAB_SEARCH_STOPWORDS or lower in seen:
            continue
        seen.add(lower)
        tiers[_gitlab_keyword_tier(token)].append(token)
    return [*tiers[0], *tiers[1], *tiers[2]]


def _rank_gitlab_duplicate_candidates(
    candidates: list[dict[str, Any]],
    keywords: list[str],
    clean_title: str,
) -> list[dict[str, Any]]:
    """Rank duplicate candidates by keyword overlap, exact match, and open state."""
    tier_weights = (40, 25, 10)
    weighted_keywords = [
        (kw.lower(), tier_weights[_gitlab_keyword_tier(kw)]) for kw in keywords
    ]
    clean_title_lower = clean_title.strip().lower()

    def _score(candidate: dict[str, Any]) -> int:
        cand_title = str(candidate.get("title", ""))
        cand_lower = cand_title.lower()
        score = sum(weight for kw, weight in weighted_keywords if kw in cand_lower)
        if clean_title_lower and cand_title.strip().lower() == clean_title_lower:
            score += 100
        if candidate.get("status") == "opened":
            score += 1
        return score

    return sorted(candidates, key=lambda item: -_score(item))[:5]


def _escape_leading_slash(line: str) -> str:
    """Escape a leading ``/`` after optional spaces/tabs so GitLab ignores quick actions."""
    return _LEADING_SLASH_LINE_RE.sub(r"\1\\/", line)


def _closing_fence_info(line: str) -> tuple[str, int] | None:
    """Return ``(fence_char, length)`` if *line* is a CommonMark §4.5 closing fence."""
    indent = 0
    while indent < 3 and indent < len(line) and line[indent] == " ":
        indent += 1
    rest = line[indent:]
    if not rest or rest[0] not in ("`", "~"):
        return None
    fence_char = rest[0]
    count = 0
    while count < len(rest) and rest[count] == fence_char:
        count += 1
    if count >= 3 and rest[count:].strip(" \t") == "":
        return fence_char, count
    return None


def escape_gitlab_quick_actions(body: str) -> str:
    """Escape GitLab quick-action lines (``^/``) outside fenced/indented code blocks."""
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    fence_buf: list[str] = []
    html_end_re: re.Pattern[str] | None = None
    prev_line_is_paragraph = False

    for line in normalized.split("\n"):
        if fence_char:
            fence_buf.append(line)
            closed = _closing_fence_info(line)
            if (
                closed is not None
                and closed[0] == fence_char
                and closed[1] >= fence_len
            ):
                out.extend(fence_buf)
                fence_buf.clear()
                fence_char = ""
                fence_len = 0
            continue

        if html_end_re is not None:
            out.append(_escape_leading_slash(line))
            if html_end_re.search(line):
                html_end_re = None
            continue

        fence_match = _FENCE_OPEN_RE.match(line)
        if fence_match:
            marker, info_str = fence_match.group(1), fence_match.group(2)
            # CommonMark §4.5: backtick fence info strings cannot contain backticks.
            if marker[0] == "~" or "`" not in info_str:
                fence_char = marker[0]
                fence_len = len(marker)
                fence_buf = [line]
                prev_line_is_paragraph = False
                continue

        if _HTML_COMMENT_OPEN_RE.match(line):
            prev_line_is_paragraph = False
            out.append(_escape_leading_slash(line))
            if not _HTML_COMMENT_END_RE.search(line):
                html_end_re = _HTML_COMMENT_END_RE
            continue

        raw_match = _HTML_RAW_BLOCK_OPEN_RE.match(line)
        if raw_match:
            prev_line_is_paragraph = False
            out.append(_escape_leading_slash(line))
            end_re = _HTML_RAW_BLOCK_END_RES[raw_match.group(1).lower()]
            if not end_re.search(line):
                html_end_re = end_re
            continue

        if line.strip(" \t") == "":
            out.append(line)
            prev_line_is_paragraph = False
            continue

        if _INDENTED_CODE_LINE_RE.match(line):
            if prev_line_is_paragraph:
                # CommonMark §4.4: an indented code block cannot interrupt a paragraph.
                out.append(_escape_leading_slash(line))
            else:
                out.append(line)
            continue

        out.append(_escape_leading_slash(line))
        prev_line_is_paragraph = not bool(_ATX_HEADING_RE.match(line))

    if fence_buf:
        # Fail closed on unclosed fences.
        out.extend(_escape_leading_slash(buf_line) for buf_line in fence_buf)

    return "\n".join(out)


async def _fetch_gitlab_issue_search(
    client: httpx.AsyncClient,
    url: str,
    query: str,
    headers: dict[str, str],
    *,
    base_url: str,
    project_path: str,
) -> list[dict[str, Any]] | None:
    """Run one best-effort GitLab title search query; return ``None`` on error."""
    try:
        resp = await client.get(
            url,
            params={"search": query, "in": "title", "per_page": 20},
            headers=headers,
        )
    except Exception as exc:  # noqa: BLE001 - best-effort duplicate lookup
        logger.debug(
            "GitLab duplicate search failed for %s: %s",
            project_path,
            type(exc).__name__,
        )
        return None

    if resp.status_code != 200:
        logger.debug(
            "GitLab duplicate search returned HTTP %d for %s",
            resp.status_code,
            project_path,
        )
        return None

    try:
        data = resp.json()
    except ValueError as exc:
        logger.debug(
            "GitLab duplicate search returned invalid JSON for %s: %s",
            project_path,
            type(exc).__name__,
        )
        return None

    if not isinstance(data, list):
        return None

    results: list[dict[str, Any]] = []
    for item in data:
        try:
            validated_url, iid, item_title = _parse_gitlab_issue_fields(
                item, base_url=base_url, project_path=project_path
            )
        except (ValueError, KeyError, TypeError) as exc:
            logger.debug(
                "Skipping malformed GitLab duplicate issue entry for %s: %s",
                project_path,
                exc,
            )
            continue
        raw_state = item.get("state")
        results.append(
            {
                "number": iid,
                "title": item_title,
                "url": validated_url,
                "status": raw_state if isinstance(raw_state, str) else "",
            }
        )
    return results


async def search_gitlab_duplicates(
    title: str,
    repo_url: str,
    gitlab_url: str,
    gitlab_token: str = "",
    *,
    verify_ssl: bool = True,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """Search a GitLab project for similar issues by title keywords (best-effort).

    Swallows all errors and returns ``[]``; never logs or echoes tokens.
    """
    clean_title = (title or "").strip()
    if not clean_title:
        return []

    try:
        base_url, project_path = parse_gitlab_repo_url(repo_url, gitlab_url)
    except ValueError:
        logger.debug(
            "GitLab duplicate search skipped: invalid repository or GitLab URL"
        )
        return []

    clean_token = (gitlab_token or "").strip()
    headers: dict[str, str] = {}
    if clean_token:
        if not is_sendable_bearer_value(clean_token):
            logger.debug("GitLab duplicate search skipped: invalid token format")
            return []
        headers["PRIVATE-TOKEN"] = clean_token

    keywords = _extract_gitlab_search_keywords(clean_title)
    primary_query = " ".join(keywords[:2]) if keywords else clean_title
    url = _gitlab_project_issues_url(base_url, project_path)

    async with _gitlab_http_client(verify=verify_ssl, timeout=timeout) as client:
        primary_results = await _fetch_gitlab_issue_search(
            client,
            url,
            primary_query,
            headers,
            base_url=base_url,
            project_path=project_path,
        )
        if primary_results is None:
            return []

        merged_by_number: dict[int, dict[str, Any]] = {
            item["number"]: item for item in primary_results
        }
        if len(keywords) >= 2 and len(merged_by_number) < 5:
            fallback_results = await _fetch_gitlab_issue_search(
                client,
                url,
                keywords[0],
                headers,
                base_url=base_url,
                project_path=project_path,
            )
            if fallback_results:
                for item in fallback_results:
                    merged_by_number.setdefault(item["number"], item)

    return _rank_gitlab_duplicate_candidates(
        list(merged_by_number.values()), keywords, clean_title
    )


def prepare_gitlab_issue_target(
    repo_url: str, gitlab_url: str, gitlab_token: str
) -> tuple[str, str, str]:
    """Validate caller token and target repo, returning ``(base_url, project_path, clean_token)``.

    Raises:
        GitLabDeploymentCredentialRefused: When *gitlab_token* matches the
            deployment's own ``GITLAB_TOKEN``.
        ValueError: Invalid token format, GitLab URL, or repository URL.
    """
    clean_token = (gitlab_token or "").strip()
    if not is_sendable_bearer_value(clean_token):
        raise ValueError("Invalid GitLab token format")
    require_caller_gitlab_token(clean_token)
    base_url, project_path = parse_gitlab_repo_url(repo_url, gitlab_url)
    return base_url, project_path, clean_token


async def create_gitlab_issue(
    title: str,
    body: str,
    repo_url: str,
    gitlab_url: str,
    gitlab_token: str,
    labels: list[str] | None = None,
    *,
    verify_ssl: bool = True,
    attribution: AiProvenance | None = None,
) -> dict[str, Any]:
    """Create a GitLab issue via the REST v4 API using the caller's token.

    Takes no ``Settings`` parameter so it cannot read a deployment credential —
    the same structural rule as :func:`rootcoz.bug_creation.create_github_issue`.

    Returns:
        Dict with ``url``, ``number``, and ``title`` keys.

    Raises:
        GitLabDeploymentCredentialRefused: When *gitlab_token* matches the
            deployment's own ``GITLAB_TOKEN``.
        ValueError: Invalid token format, GitLab URL, or repository URL.
        httpx.HTTPStatusError: Redirect (3xx) or non-2xx GitLab API response.
    """
    base_url, project_path, clean_token = prepare_gitlab_issue_target(
        repo_url, gitlab_url, gitlab_token
    )
    safe_body = escape_gitlab_quick_actions(body)
    attributed_body = apply_ai_attribution(
        safe_body, attribution or AiProvenance(ai_used=False)
    )

    payload: dict[str, Any] = {"title": title, "description": attributed_body}
    if labels:
        payload["labels"] = ",".join(labels)

    url = _gitlab_project_issues_url(base_url, project_path)
    logger.debug("Creating GitLab issue in project %s", project_path)
    try:
        async with _gitlab_http_client(verify=verify_ssl, timeout=15) as client:
            resp = await client.post(
                url,
                json=payload,
                headers={"PRIVATE-TOKEN": clean_token},
            )
    except httpx.InvalidURL as exc:
        logger.warning(
            "GitLab issue creation failed for %s: %s",
            project_path,
            type(exc).__name__,
        )
        raise ValueError("GitLab URL is invalid") from None

    if 300 <= resp.status_code < 400:
        logger.warning(
            "GitLab issue creation received unexpected redirect for %s (HTTP %d)",
            project_path,
            resp.status_code,
        )
        raise httpx.HTTPStatusError(
            f"GitLab API returned unexpected redirect (HTTP {resp.status_code})",
            request=resp.request,
            response=resp,
        )
    resp.raise_for_status()
    try:
        validated_url, issue_number, issue_title = _parse_gitlab_issue_fields(
            resp.json(), base_url=base_url, project_path=project_path
        )
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning(
            "GitLab returned an unreadable response after accepting issue in %s: %s",
            project_path,
            type(exc).__name__,
        )
        raise GitLabUnreadableResponseError(
            "GitLab returned an unreadable response after accepting the issue."
        ) from exc
    logger.info(
        "Created GitLab issue #%s in project %s",
        issue_number,
        project_path,
    )
    return {
        "url": validated_url,
        "number": issue_number,
        "title": issue_title,
    }


async def probe_gitlab_token(
    gitlab_url: str,
    token: str,
    *,
    verify_ssl: bool = True,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Validate a GitLab personal access token via ``GET <gitlab_url>/api/v4/user``.

    Never follows redirects (which could leak ``PRIVATE-TOKEN`` or land on an
    HTML login page) and never logs or echoes the token value.

    Args:
        gitlab_url: Configured GitLab instance base URL.
        token: GitLab personal access token to test.
        verify_ssl: Whether to verify TLS certificates.
        timeout: Request timeout in seconds.

    Returns:
        Dict with ``valid`` (bool), ``username`` (str), and ``message`` (str).
    """
    try:
        base_url = normalize_gitlab_url(gitlab_url)
    except ValueError:
        logger.debug("GitLab token probe failed: invalid configured URL")
        return invalid_token_result("GitLab URL is invalid")
    if not base_url:
        logger.debug("GitLab token probe skipped: GitLab URL is not configured")
        return invalid_token_result("GitLab URL is not configured")

    clean_token = (token or "").strip()
    if not clean_token:
        logger.debug(
            "GitLab token probe skipped for %s: token not configured", base_url
        )
        return invalid_token_result("GitLab token is not configured")
    if not is_sendable_bearer_value(clean_token):
        logger.debug(
            "GitLab token probe rejected for %s: invalid token format", base_url
        )
        return invalid_token_result("Invalid GitLab token format")

    url = f"{base_url}/api/v4/user"
    try:
        async with _gitlab_http_client(verify=verify_ssl, timeout=timeout) as client:
            resp = await client.get(
                url,
                headers={"PRIVATE-TOKEN": clean_token},
            )
    except httpx.InvalidURL as exc:
        logger.warning(
            "GitLab token probe failed for %s: %s", base_url, type(exc).__name__
        )
        return invalid_token_result("GitLab URL is invalid")
    except httpx.TimeoutException as exc:
        logger.warning(
            "GitLab token probe timed out for %s: %s", base_url, type(exc).__name__
        )
        return invalid_token_result("GitLab API request timed out")
    except httpx.RequestError as exc:
        if is_ssl_error(exc):
            logger.warning(
                "GitLab token probe SSL verification failed for %s: %s",
                base_url,
                type(exc).__name__,
            )
            return invalid_token_result(
                "GitLab SSL certificate verification failed — check GitLab SSL verify setting"
            )
        logger.warning(
            "GitLab token probe request failed for %s: %s",
            base_url,
            type(exc).__name__,
        )
        return invalid_token_result("Could not reach GitLab API")

    if 300 <= resp.status_code < 400:
        logger.warning(
            "GitLab token probe received unexpected redirect from %s (HTTP %d)",
            base_url,
            resp.status_code,
        )
        return invalid_token_result(
            f"GitLab API returned unexpected redirect (HTTP {resp.status_code}) — check GitLab URL"
        )
    if resp.status_code in (401, 403):
        logger.debug(
            "GitLab token probe rejected by %s (HTTP %d)",
            base_url,
            resp.status_code,
        )
        return invalid_token_result(f"Invalid token (HTTP {resp.status_code})")
    if resp.status_code != 200:
        logger.warning(
            "GitLab token probe failed for %s (HTTP %d)",
            base_url,
            resp.status_code,
        )
        return invalid_token_result(f"GitLab API returned HTTP {resp.status_code}")

    try:
        data = resp.json()
    except ValueError as exc:
        logger.warning(
            "GitLab token probe received non-JSON response from %s (HTTP %d, %s)",
            base_url,
            resp.status_code,
            type(exc).__name__,
        )
        return invalid_token_result("GitLab API returned an unexpected response")
    if not isinstance(data, dict):
        logger.warning(
            "GitLab token probe received non-object JSON from %s (HTTP %d)",
            base_url,
            resp.status_code,
        )
        return invalid_token_result("GitLab API returned an unexpected response")

    raw_username = data.get("username")
    username = raw_username.strip() if isinstance(raw_username, str) else ""
    if not username:
        logger.warning(
            "GitLab token probe response missing username from %s (HTTP %d)",
            base_url,
            resp.status_code,
        )
        return invalid_token_result("GitLab API returned an unexpected response")

    return {
        "valid": True,
        "username": username,
        "message": f"Authenticated as {username}",
    }
