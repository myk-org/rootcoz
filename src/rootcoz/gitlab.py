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
from rootcoz.url_utils import (
    has_whitespace_or_control,
    mask_stored_url,
    normalize_default_port,
    strip_trailing_dot_git,
    strip_url_credentials,
    validate_http_url,
)

logger = get_child_logger(__name__)

_PERCENT_HEX_RE = re.compile(r"%([0-9A-Fa-f]{2})")
_RFC3986_UNRESERVED = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~-"
)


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


def require_caller_gitlab_token(gitlab_token: str) -> None:
    """Refuse a GitLab write whose token equals the deployment's own GitLab token.

    Resolves :func:`rootcoz.config.get_settings` inside the guard so callers
    cannot weaken the check by passing a stripped ``Settings`` object. Never
    echoes the token value.

    Raises:
        GitLabDeploymentCredentialRefused: When *gitlab_token* matches the
            configured deployment token.
    """
    if matches_deployment_secret(gitlab_token, get_settings().gitlab_token):
        logger.warning(
            "Refusing to create a GitLab issue with the deployment's own GitLab token"
        )
        raise GitLabDeploymentCredentialRefused(
            "Refusing to create a GitLab issue with the deployment's own GitLab token. "
            "Configure your personal GitLab token in Profile Settings."
        )


def _same_gitlab_origin(
    parsed_base: SplitResult,
    parsed_url: SplitResult,
    *,
    allow_git_scheme: bool = False,
) -> bool:
    """Return True when *parsed_url* targets the same GitLab origin as *parsed_base*."""
    base_scheme = parsed_base.scheme.lower()
    url_scheme = parsed_url.scheme.lower()
    if base_scheme not in ("http", "https"):
        return False
    allowed_schemes = (base_scheme, "git") if allow_git_scheme else (base_scheme,)
    if url_scheme not in allowed_schemes:
        return False
    if (
        not parsed_base.hostname
        or not parsed_url.hostname
        or parsed_base.netloc.endswith(":")
        or parsed_url.netloc.endswith(":")
        or parsed_url.hostname.lower() != parsed_base.hostname.lower()
    ):
        return False
    try:
        base_port = normalize_default_port(base_scheme, parsed_base.port)
        url_port = (
            parsed_url.port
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
    Host is matched case-insensitively and port must match *gitlab_url* (with
    default ``http``/``https`` ports normalized). Any base subpath prefix on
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
        not _same_gitlab_origin(base_parsed, repo_parsed, allow_git_scheme=True)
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
    """Validate and extract ``(web_url, iid, title)`` from a GitLab issue JSON object."""
    if not isinstance(item, dict):
        raise TypeError("Expected JSON object in GitLab issue response")
    issue_url = item["web_url"]
    if not isinstance(issue_url, str):
        raise TypeError("Expected string web_url in GitLab issue response")
    validated_url = validate_http_url(issue_url, field_name="GitLab issue web_url")
    if not validated_url:
        raise ValueError("Empty GitLab issue web_url")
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

    parsed_base = urlsplit(base_url)
    parsed_url = urlsplit(validated_url)
    if (
        not _same_gitlab_origin(parsed_base, parsed_url)
        or parsed_url.query
        or parsed_url.fragment
        or parsed_url.username is not None
        or parsed_url.password is not None
        or "@" in parsed_url.netloc
    ):
        raise ValueError(
            "GitLab issue web_url does not match configured GitLab instance"
        )

    base_path = parsed_base.path.rstrip("/")
    expected_prefix = f"{base_path}/{project_path}"
    actual_path = parsed_url.path.rstrip("/")
    matched_suffix = next(
        (
            suffix
            for suffix in (
                f"/-/issues/{issue_number}",
                f"/-/work_items/{issue_number}",
            )
            if actual_path.endswith(suffix)
        ),
        None,
    )
    if (
        matched_suffix is None
        or actual_path[: -len(matched_suffix)].lower() != expected_prefix.lower()
    ):
        raise ValueError("GitLab issue web_url does not match expected project or iid")

    return validated_url, issue_number, issue_title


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

    url = _gitlab_project_issues_url(base_url, project_path)
    try:
        async with _gitlab_http_client(verify=verify_ssl, timeout=timeout) as client:
            resp = await client.get(
                url,
                params={"search": clean_title, "per_page": 5},
                headers=headers,
            )
    except Exception as exc:  # noqa: BLE001 - best-effort duplicate lookup
        logger.debug(
            "GitLab duplicate search failed for %s: %s",
            project_path,
            type(exc).__name__,
        )
        return []

    if resp.status_code != 200:
        logger.debug(
            "GitLab duplicate search returned HTTP %d for %s",
            resp.status_code,
            project_path,
        )
        return []

    try:
        data = resp.json()
    except ValueError as exc:
        logger.debug(
            "GitLab duplicate search returned invalid JSON for %s: %s",
            project_path,
            type(exc).__name__,
        )
        return []

    if not isinstance(data, list):
        return []

    results: list[dict[str, Any]] = []
    for item in data[:5]:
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
    attributed_body = apply_ai_attribution(
        body, attribution or AiProvenance(ai_used=False)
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
