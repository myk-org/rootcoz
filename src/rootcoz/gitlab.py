"""Shared GitLab token probe helper."""

from __future__ import annotations

import ssl
from typing import Any

import httpx

from rootcoz import get_child_logger
from rootcoz.config import is_sendable_bearer_value, normalize_gitlab_url

logger = get_child_logger(__name__)


def _invalid(message: str) -> dict[str, Any]:
    return {"valid": False, "username": "", "message": message}


def _is_ssl_error(exc: BaseException) -> bool:
    """Return True if *exc* or any chained cause/context is an ``ssl.SSLError``."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, ssl.SSLError):
            return True
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return False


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
        return _invalid("GitLab URL is invalid")
    if not base_url:
        logger.debug("GitLab token probe skipped: GitLab URL is not configured")
        return _invalid("GitLab URL is not configured")

    clean_token = (token or "").strip()
    if not clean_token:
        logger.debug(
            "GitLab token probe skipped for %s: token not configured", base_url
        )
        return _invalid("GitLab token is not configured")
    if not is_sendable_bearer_value(clean_token):
        logger.debug(
            "GitLab token probe rejected for %s: invalid token format", base_url
        )
        return _invalid("Invalid GitLab token format")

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
        return _invalid("GitLab URL is invalid")
    except httpx.TimeoutException as exc:
        logger.warning(
            "GitLab token probe timed out for %s: %s", base_url, type(exc).__name__
        )
        return _invalid("GitLab API request timed out")
    except httpx.RequestError as exc:
        if _is_ssl_error(exc):
            logger.warning(
                "GitLab token probe SSL verification failed for %s: %s",
                base_url,
                type(exc).__name__,
            )
            return _invalid(
                "GitLab SSL certificate verification failed — check GitLab SSL verify setting"
            )
        logger.warning(
            "GitLab token probe request failed for %s: %s",
            base_url,
            type(exc).__name__,
        )
        return _invalid("Could not reach GitLab API")

    if 300 <= resp.status_code < 400:
        logger.warning(
            "GitLab token probe received unexpected redirect from %s (HTTP %d)",
            base_url,
            resp.status_code,
        )
        return _invalid(
            f"GitLab API returned unexpected redirect (HTTP {resp.status_code}) — check GitLab URL"
        )
    if resp.status_code in (401, 403):
        logger.debug(
            "GitLab token probe rejected by %s (HTTP %d)",
            base_url,
            resp.status_code,
        )
        return _invalid(f"Invalid token (HTTP {resp.status_code})")
    if resp.status_code != 200:
        logger.warning(
            "GitLab token probe failed for %s (HTTP %d)",
            base_url,
            resp.status_code,
        )
        return _invalid(f"GitLab API returned HTTP {resp.status_code}")

    try:
        data = resp.json()
    except ValueError as exc:
        logger.warning(
            "GitLab token probe received non-JSON response from %s (HTTP %d, %s)",
            base_url,
            resp.status_code,
            type(exc).__name__,
        )
        return _invalid("GitLab API returned an unexpected response")
    if not isinstance(data, dict):
        logger.warning(
            "GitLab token probe received non-object JSON from %s (HTTP %d)",
            base_url,
            resp.status_code,
        )
        return _invalid("GitLab API returned an unexpected response")

    raw_username = data.get("username")
    username = raw_username.strip() if isinstance(raw_username, str) else ""
    if not username:
        logger.warning(
            "GitLab token probe response missing username from %s (HTTP %d)",
            base_url,
            resp.status_code,
        )
        return _invalid("GitLab API returned an unexpected response")

    return {
        "valid": True,
        "username": username,
        "message": f"Authenticated as {username}",
    }
