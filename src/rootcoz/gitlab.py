"""Shared GitLab helpers: token probe, repo URL parsing, and issue operations."""

from __future__ import annotations

import ssl
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from rootcoz import get_child_logger
from rootcoz.attribution import AiProvenance, apply_ai_attribution
from rootcoz.config import (
    invalid_token_result,
    is_sendable_bearer_value,
    normalize_gitlab_url,
    require_caller_forge_token,
)
from rootcoz.url_utils import (
    has_whitespace_or_control,
    mask_stored_url,
    normalize_default_port,
    strip_url_credentials,
)

logger = get_child_logger(__name__)


class GitLabDeploymentCredentialRefused(ValueError):
    """A GitLab WRITE presented the deployment's own ``GITLAB_TOKEN``.

    Subclasses ``ValueError`` so refusal mapping answers 400 with ``str(exc)``
    and ``_create_may_have_filed`` classifies it as provably not filed, while
    allowing audit handlers to record ``outcome="denied"``.
    """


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


def require_caller_gitlab_token(gitlab_token: str, *, resource: str = "issue") -> None:
    """Refuse a GitLab write whose token equals the deployment's own GitLab token.

    Resolves :func:`rootcoz.config.get_settings` inside the guard so callers
    cannot weaken the check by passing a stripped ``Settings`` object. Never
    echoes the token value.

    Raises:
        GitLabDeploymentCredentialRefused: When *gitlab_token* matches the
            configured deployment token.
    """
    require_caller_forge_token(
        gitlab_token,
        settings_attr="gitlab_token",
        forge_label="GitLab",
        resource_noun=resource,
        exc_cls=GitLabDeploymentCredentialRefused,
        guidance="Configure your personal GitLab token in Profile Settings.",
    )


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
        base_port = normalize_default_port(base_parsed.scheme.lower(), base_parsed.port)
        repo_scheme = repo_parsed.scheme.lower()
        repo_port = normalize_default_port(repo_scheme, repo_parsed.port)
    except ValueError as exc:
        raise ValueError(f"Cannot parse GitLab repo URL: {masked}") from exc

    if (
        repo_scheme not in ("https", "http", "git")
        or not repo_parsed.hostname
        or not base_parsed.hostname
        or repo_parsed.username is not None
        or repo_parsed.password is not None
        or "@" in repo_parsed.netloc
        or repo_parsed.hostname.lower() != base_parsed.hostname.lower()
        or repo_port != base_port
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

    rel_path = rel_path[1:].rstrip("/")
    if rel_path.lower().endswith(".git"):
        rel_path = rel_path[:-4]

    segments = rel_path.split("/")
    if len(segments) < 2:
        raise ValueError(f"Cannot parse GitLab repo URL: {masked}")

    for seg in segments:
        if (
            not seg
            or seg in (".", "..")
            or ".." in seg
            or "@" in seg
            or has_whitespace_or_control(seg)
        ):
            raise ValueError(f"Cannot parse GitLab repo URL: {masked}")

    return base_url, "/".join(segments)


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

    url = f"{base_url}/api/v4/projects/{quote(project_path, safe='')}/issues"
    try:
        async with httpx.AsyncClient(
            verify=verify_ssl,
            timeout=timeout,
            follow_redirects=False,
        ) as client:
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
        if not isinstance(item, dict):
            continue
        results.append(
            {
                "number": item.get("iid", 0),
                "title": item.get("title", ""),
                "url": item.get("web_url", ""),
                "status": item.get("state", ""),
            }
        )
    return results


async def fetch_gitlab_raw_file(
    repo_url: str,
    file_path: str,
    gitlab_url: str,
    gitlab_token: str = "",
    *,
    ref: str = "",
    verify_ssl: bool = True,
    timeout: float = 10.0,
) -> str | None:
    """Fetch a raw file from a GitLab project via the Repository Files API.

    Returns the file text on HTTP 200, or ``None`` on 404 or any error.
    Never logs or echoes tokens.
    """
    clean_path = (file_path or "").strip().lstrip("/")
    if not clean_path:
        return None

    try:
        base_url, project_path = parse_gitlab_repo_url(repo_url, gitlab_url)
    except ValueError:
        logger.debug("GitLab raw file fetch skipped: invalid repository or GitLab URL")
        return None

    clean_token = (gitlab_token or "").strip()
    headers: dict[str, str] = {}
    if clean_token:
        if not is_sendable_bearer_value(clean_token):
            logger.debug("GitLab raw file fetch skipped: invalid token format")
            return None
        headers["PRIVATE-TOKEN"] = clean_token

    url = (
        f"{base_url}/api/v4/projects/{quote(project_path, safe='')}"
        f"/repository/files/{quote(clean_path, safe='')}/raw"
    )
    clean_ref = (ref or "").strip()
    params: dict[str, str] | None = {"ref": clean_ref} if clean_ref else None

    try:
        async with httpx.AsyncClient(
            verify=verify_ssl,
            timeout=timeout,
            follow_redirects=False,
        ) as client:
            resp = await client.get(url, params=params, headers=headers)
    except httpx.TimeoutException:
        logger.warning(
            "Timeout fetching %s from GitLab project %s", clean_path, project_path
        )
        return None
    except Exception as exc:  # noqa: BLE001 - best-effort prompt/file read
        logger.warning(
            "Failed to fetch %s from GitLab project %s: %s",
            clean_path,
            project_path,
            type(exc).__name__,
        )
        return None

    if resp.status_code == 200:
        return resp.text
    if resp.status_code == 404:
        logger.debug("No file %s in GitLab project %s", clean_path, project_path)
        return None
    logger.warning(
        "Failed to fetch %s from GitLab project %s: HTTP %d",
        clean_path,
        project_path,
        resp.status_code,
    )
    return None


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
    require_caller_gitlab_token(clean_token)
    if not is_sendable_bearer_value(clean_token):
        raise ValueError("Invalid GitLab token format")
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

    url = f"{base_url}/api/v4/projects/{quote(project_path, safe='')}/issues"
    logger.debug("Creating GitLab issue in project %s", project_path)
    try:
        async with httpx.AsyncClient(
            verify=verify_ssl,
            timeout=15,
            follow_redirects=False,
        ) as client:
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
    data = resp.json()
    logger.info(
        "Created GitLab issue #%s in project %s",
        data["iid"],
        project_path,
    )
    return {
        "url": data["web_url"],
        "number": data["iid"],
        "title": data["title"],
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
        async with httpx.AsyncClient(
            verify=verify_ssl,
            timeout=timeout,
            follow_redirects=False,
        ) as client:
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
