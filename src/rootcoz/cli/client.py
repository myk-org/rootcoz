"""HTTP client for the rootcoz REST API."""

import base64
import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import sys
import tempfile
from collections.abc import Sequence
from typing import Any, NoReturn
from urllib.parse import quote

import httpx

from rootcoz.temp_paths import (
    DIR_OPEN_FLAGS,
    is_private_owned_dir,
    is_rename_safe_parent,
)

logger = logging.getLogger(__name__)

# Approximate response body preview length for error messages (log readability, not data truncation)
_ERROR_BODY_PREVIEW_LEN = 500

# Client-side preflight hints matching server limits in rootcoz.issue_attachments;
# the server remains authoritative for validation and enforcement.
_MAX_ATTACHMENT_FILES = 3
_MAX_ATTACHMENT_FILE_BYTES = 5 * 1024 * 1024
_MAX_ATTACHMENT_TOTAL_BYTES = 10 * 1024 * 1024
# Outlives server issue creation plus the 65s native attachment upload deadline.
_ISSUE_ATTACHMENT_REQUEST_TIMEOUT = 150.0
# Large online SQLite backups can take several minutes to stage and stream.
_DB_BACKUP_READ_TIMEOUT = 600.0
_DB_BACKUP_IO_TIMEOUT = 30.0

_TERMINAL_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SYMLINK_ERRNOS = frozenset(
    code
    for code in (
        errno.ELOOP,
        getattr(errno, "EMLINK", -1),
        getattr(errno, "EFTYPE", -1),
    )
    if code >= 0
)
_UNSUPPORTED_DIR_FSYNC_ERRNOS = frozenset(
    code
    for code in (
        errno.EINVAL,
        getattr(errno, "ENOTSUP", -1),
        getattr(errno, "EOPNOTSUPP", -1),
    )
    if code >= 0
)


def sanitize_terminal_text(value: object) -> str:
    """Escape C0/DEL/C1 control characters so untrusted text cannot inject terminal sequences."""
    return _TERMINAL_CONTROL_RE.sub(
        lambda match: f"\\x{ord(match.group(0)):02x}", str(value)
    )


class RootCozError(Exception):
    """Error from the rootcoz API or connection failure."""

    def __init__(self, status_code: int = 0, detail: str = ""):
        self.status_code = status_code
        self.detail = detail
        msg = f"HTTP {status_code}" if status_code else "Connection error"
        if detail:
            msg += f": {detail}"
        super().__init__(msg)


def _attachment_os_error_reason(exc: OSError) -> str:
    """Map an OSError while opening/reading a local attachment to a safe reason."""
    if exc.errno in _SYMLINK_ERRNOS:
        return "symlinks are not allowed"
    if isinstance(exc, FileNotFoundError) or exc.errno == errno.ENOENT:
        return "file does not exist"
    if isinstance(exc, IsADirectoryError) or exc.errno in {
        errno.EISDIR,
        errno.ENOTDIR,
    }:
        return "path is a directory, expected a regular file"
    if isinstance(exc, PermissionError) or exc.errno in {errno.EACCES, errno.EPERM}:
        return "file is not readable (permission denied)"
    return "cannot read regular non-symlink file"


def _read_attachment_file(path: str) -> tuple[str, bytes]:
    """Atomically open and read one bounded regular non-symlink file."""
    if not path:
        raise ValueError("path must not be empty")
    filename = os.path.basename(path)
    if filename in {"", ".", ".."}:
        raise ValueError("path is a directory, expected a regular file")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow and stat.S_ISLNK(os.lstat(path).st_mode):
        raise OSError(errno.ELOOP, "Symlinks are not allowed", path)
    flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            raise IsADirectoryError(errno.EISDIR, "Is a directory", path)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular file")
        if info.st_size <= 0:
            raise ValueError("file is empty")
        if info.st_size > _MAX_ATTACHMENT_FILE_BYTES:
            raise ValueError("exceeds 5 MiB per-file limit")
        if hasattr(os, "set_blocking"):
            os.set_blocking(fd, True)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(_MAX_ATTACHMENT_FILE_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if not data:
        raise ValueError("file is empty")
    if len(data) > _MAX_ATTACHMENT_FILE_BYTES:
        raise ValueError("exceeds 5 MiB per-file limit")
    return filename, data


def _encode_attachments(paths: list[str] | None) -> list[dict[str, str]]:
    """Read and base64-encode bounded regular non-symlink files before HTTP."""
    if not paths:
        return []
    if len(paths) > _MAX_ATTACHMENT_FILES:
        offending = sanitize_terminal_text(paths[_MAX_ATTACHMENT_FILES])
        raise RootCozError(
            detail=(
                f"Attachment '{offending}': maximum {_MAX_ATTACHMENT_FILES} "
                f"attachments allowed (got {len(paths)})"
            )
        )
    result: list[dict[str, str]] = []
    total = 0
    for path in paths:
        safe_path = sanitize_terminal_text(path)
        try:
            filename, data = _read_attachment_file(path)
        except OSError as exc:
            reason = _attachment_os_error_reason(exc)
            raise RootCozError(detail=f"Attachment '{safe_path}': {reason}") from exc
        except ValueError as exc:
            raise RootCozError(detail=f"Attachment '{safe_path}': {exc}") from exc
        total += len(data)
        if total > _MAX_ATTACHMENT_TOTAL_BYTES:
            raise RootCozError(
                detail=f"Attachment '{safe_path}': attachments exceed 10 MiB total limit"
            )
        result.append(
            {
                "filename": filename,
                "data_b64": base64.b64encode(data).decode("ascii"),
            }
        )
    logger.info("Encoded %d issue attachment(s) (%d bytes total)", len(result), total)
    return result


# CPython registers os.rename (not os.replace) in os.supports_dir_fd even though both wrap renameat(2).
_DIR_FD_STAGE_OPS = (os.mkdir, os.rename, os.open, os.lstat, os.unlink, os.rmdir)


def _supports_dir_fd_staging() -> bool:
    """Return True when the platform supports dir_fd-anchored atomic staging."""
    return (
        hasattr(os, "fchmod")
        and hasattr(os, "geteuid")
        and all(op in os.supports_dir_fd for op in _DIR_FD_STAGE_OPS)
    )


def _copy_stream(
    response: httpx.Response, sink: Any, *, hasher: Any | None = None
) -> int:
    """Write a streamed response body to *sink*; return bytes written."""
    written = 0
    for chunk in response.iter_bytes():
        sink.write(chunk)
        if hasher is not None:
            hasher.update(chunk)
        written += len(chunk)
    sink.flush()
    return written


def _copy_stream_to_fd(
    response: httpx.Response,
    fd: int,
    *,
    hasher: Any | None = None,
    expected_sha256: str = "",
) -> int:
    """Take ownership of *fd*, stream *response*, verify checksum, fsync, and close."""
    try:
        handle = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        written = _copy_stream(response, handle, hasher=hasher)
        _verify_stream_sha256(hasher, expected_sha256)
        os.fsync(handle.fileno())
        return written


def _open_parent_dir_fd(parent_dir: str) -> int:
    """Open *parent_dir* with minimal directory-pinning flags."""
    # Use O_PATH (Linux) / O_SEARCH (when available) so search-only drop-off
    # directories work without read permission, while omitting O_NOFOLLOW so
    # symlinked parent dirs (e.g. /tmp -> /private/tmp) work.
    return os.open(
        parent_dir,
        getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0),
    )


class _ParentDirSyncError(OSError):
    pass


def _raise_parent_dir_sync_error(exc: OSError) -> NoReturn:
    raise (
        _ParentDirSyncError(exc.errno, exc.strerror, exc.filename)
        if exc.errno is not None or exc.strerror is not None
        else _ParentDirSyncError(*exc.args)
    ) from exc


def _fsync_parent_dir(parent_dir: str, *, dir_fd: int | None = None) -> None:
    """Flush *parent_dir* metadata so a preceding rename is durable across crashes.

    When *dir_fd* is provided, reopen '.' relative to that pinned fd instead of
    re-resolving *parent_dir* by path so a swapped destination cannot be synced
    instead.
    """
    if os.name == "nt" or not hasattr(os, "O_DIRECTORY"):
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
    try:
        sync_fd = (
            os.open(".", flags, dir_fd=dir_fd)
            if dir_fd is not None
            else os.open(parent_dir, flags)
        )
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            logger.warning(
                "Skipped fsync on unreadable destination directory %s (%s); "
                "rename may not be crash-durable",
                sanitize_terminal_text(parent_dir),
                sanitize_terminal_text(exc.strerror or str(exc.errno)),
            )
            return
        _raise_parent_dir_sync_error(exc)
    try:
        os.fsync(sync_fd)
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED_DIR_FSYNC_ERRNOS:
            _raise_parent_dir_sync_error(exc)
    finally:
        os.close(sync_fd)


def _validate_dest_in_parent(parent_fd: int, dest_name: str, path: str) -> None:
    """Reject symlinks and directories at *dest_name* relative to *parent_fd*."""
    try:
        st = os.lstat(dest_name, dir_fd=parent_fd)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, "destination is a symlink", path)
    if stat.S_ISDIR(st.st_mode):
        raise IsADirectoryError(errno.EISDIR, "Destination path is a directory", path)


def _verify_stream_sha256(hasher: Any | None, expected_hex: str) -> None:
    """Raise RootCozError if *hasher* digest does not match *expected_hex*."""
    if hasher is None or not expected_hex:
        return
    actual_hex = hasher.hexdigest().lower()
    if actual_hex != expected_hex:
        raise RootCozError(
            status_code=0,
            detail=(
                f"Backup checksum mismatch: expected {expected_hex}, got {actual_hex}"
            ),
        )


def _write_stream_atomic_dir_fd(
    response: httpx.Response,
    path: str,
    *,
    hasher: Any,
    expected_sha256: str,
) -> int:
    """Stream *response* into a dir_fd-pinned staging dir and atomically publish to *path*."""
    parent_dir = os.path.dirname(path) or "."
    dest_name = os.path.basename(path)
    if not dest_name or dest_name in (".", ".."):
        raise IsADirectoryError(errno.EISDIR, "Destination path is a directory", path)
    parent_fd: int | None = None
    container_fd: int | None = None
    staging_parent_fd: int | None = None
    stage_fd: int | None = None
    stage_name: str | None = None
    stage_id: tuple[int, int] | None = None
    euid: int | None = None
    payload_created = False
    published = False
    try:
        parent_fd = _open_parent_dir_fd(parent_dir)
        _validate_dest_in_parent(parent_fd, dest_name, path)
        euid = os.geteuid()
        parent_st = os.fstat(parent_fd)
        if is_rename_safe_parent(parent_st, euid):
            staging_parent_fd = parent_fd
        else:
            # Non-rename-safe parents let peers rename top-level dirs; stage in a
            # private per-UID container kept across concurrent downloads.
            container_name = f".rootcoz-dl-staging-{euid}"
            with contextlib.suppress(FileExistsError):
                os.mkdir(container_name, 0o700, dir_fd=parent_fd)
            container_fd = os.open(container_name, DIR_OPEN_FLAGS, dir_fd=parent_fd)
            container_st = os.fstat(container_fd)
            if not is_private_owned_dir(container_st, euid):
                raise PermissionError(
                    errno.EACCES,
                    "Staging container owner or permissions mismatch",
                    container_name,
                )
            staging_parent_fd = container_fd
        for _ in range(32):
            candidate = f".rootcoz-dl-{secrets.token_hex(8)}"
            try:
                os.mkdir(candidate, 0o700, dir_fd=staging_parent_fd)
            except FileExistsError:
                continue
            stage_name = candidate
            break
        else:
            raise FileExistsError(
                errno.EEXIST,
                "No usable temporary staging directory name found",
                parent_dir,
            )
        stage_fd = os.open(stage_name, DIR_OPEN_FLAGS, dir_fd=staging_parent_fd)
        stage_st = os.fstat(stage_fd)
        if not is_private_owned_dir(stage_st, euid):
            raise PermissionError(
                errno.EACCES,
                "Staging directory owner or permissions mismatch",
                stage_name,
            )
        stage_id = (stage_st.st_dev, stage_st.st_ino)
        if (stage_st.st_mode & 0o700) != 0o700:
            os.fchmod(stage_fd, 0o700)
        fd = os.open(
            "payload.part",
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=stage_fd,
        )
        payload_created = True
        written = _copy_stream_to_fd(
            response,
            fd,
            hasher=hasher,
            expected_sha256=expected_sha256,
        )
        _validate_dest_in_parent(parent_fd, dest_name, path)
        verify_fd = _open_parent_dir_fd(parent_dir)
        try:
            verify_st = os.fstat(verify_fd)
        finally:
            os.close(verify_fd)
        if (verify_st.st_dev, verify_st.st_ino) != (
            parent_st.st_dev,
            parent_st.st_ino,
        ):
            raise OSError(
                getattr(errno, "ESTALE", errno.ENOENT),
                "Destination parent directory changed during download",
                parent_dir,
            )
        os.replace(
            "payload.part",
            dest_name,
            src_dir_fd=stage_fd,
            dst_dir_fd=parent_fd,
        )
        published = True
        _fsync_parent_dir(parent_dir, dir_fd=parent_fd)
        return written
    finally:
        if stage_fd is not None and payload_created and not published:
            with contextlib.suppress(OSError):
                os.unlink("payload.part", dir_fd=stage_fd)
        # Keep stage_fd open during lstat+rmdir so the staged inode cannot be recycled.
        if (
            staging_parent_fd is not None
            and stage_name is not None
            and euid is not None
        ):
            with contextlib.suppress(OSError):
                if is_rename_safe_parent(os.fstat(staging_parent_fd), euid):
                    cur_st = os.lstat(stage_name, dir_fd=staging_parent_fd)
                    if stage_id is not None:
                        if (
                            stat.S_ISDIR(cur_st.st_mode)
                            and (cur_st.st_dev, cur_st.st_ino) == stage_id
                        ):
                            os.rmdir(stage_name, dir_fd=staging_parent_fd)
                    elif is_private_owned_dir(cur_st, euid):
                        os.rmdir(stage_name, dir_fd=staging_parent_fd)
        if stage_fd is not None:
            with contextlib.suppress(OSError):
                os.close(stage_fd)
        if container_fd is not None:
            with contextlib.suppress(OSError):
                os.close(container_fd)
        if parent_fd is not None:
            with contextlib.suppress(OSError):
                os.close(parent_fd)


class RootCozClient:
    """Synchronous client for the rootcoz REST API.

    All methods return parsed JSON dicts. Raises RootCozError on HTTP
    errors or connection failures.

    Args:
        server_url: Base URL of the rootcoz server (required).
        timeout: Request timeout in seconds.
        username: Username sent as a cookie for authenticated actions.
        verify_ssl: Whether to verify SSL certificates (default True).
    """

    def __init__(
        self,
        server_url: str,
        timeout: float = 30.0,
        username: str = "",
        verify_ssl: bool = True,
        api_key: str = "",
    ):
        self.server_url = server_url.rstrip("/")
        self.timeout = timeout
        cookies = {}
        if username:
            cookies["rootcoz_username"] = username
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx.Client(
            base_url=self.server_url,
            timeout=timeout,
            cookies=cookies,
            headers=headers,
            verify=verify_ssl,
        )

    def _attachment_request_timeout(
        self, attachments: list[str] | None
    ) -> float | None:
        if not attachments:
            return None
        effective = max(self.timeout, _ISSUE_ATTACHMENT_REQUEST_TIMEOUT)
        if effective > self.timeout:
            logger.debug(
                "Using %.1fs timeout for issue request with %d attachment(s)",
                effective,
                len(attachments),
            )
        return effective

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        accept_statuses: tuple[int, ...] = (200,),
        timeout: float | None = None,
        may_have_filed_issue: bool = False,
        preserve_empty_params: bool = False,
    ) -> Any:
        """Send an HTTP request and return parsed JSON.

        Args:
            method: HTTP method (GET, POST, DELETE, PUT).
            path: URL path (e.g. "/health").
            params: Query parameters.
            json: JSON body for POST/PUT.
            headers: Extra request headers.
            accept_statuses: HTTP status codes treated as success.
            timeout: Optional per-request timeout override in seconds.
            may_have_filed_issue: Append duplicate-filing warning when request times out.
            preserve_empty_params: Keep explicit empty-string query values so
                endpoints that distinguish omitted from blank (e.g. Greenwave
                push overrides) receive ``""`` instead of ``None``.

        Returns:
            Parsed JSON response.

        Raises:
            RootCozError: On HTTP errors or connection failures.
        """
        # Strip None values from params (and empty strings unless preserved)
        if params:
            params = {
                k: v
                for k, v in params.items()
                if v is not None and (preserve_empty_params or v != "")
            }

        try:
            response = self._client.request(
                method,
                path,
                params=params,
                json=json,
                headers=headers,
                timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout,
            )
        except httpx.TimeoutException as exc:
            detail = f"Request timed out: {exc}"
            if may_have_filed_issue:
                logger.warning(
                    "Issue creation request timed out (%s %s); issue may already have been filed",
                    method,
                    path,
                )
                detail += (
                    " — the issue may already have been filed; check the tracker "
                    "before retrying to avoid creating a duplicate."
                )
            raise RootCozError(
                status_code=0,
                detail=detail,
            ) from exc
        except httpx.RequestError as exc:
            raise RootCozError(
                status_code=0,
                detail=f"Cannot connect to {self.server_url}: {exc}",
            ) from exc

        if response.status_code not in accept_statuses:
            detail = ""
            try:
                body = response.json()
                detail = body.get("detail", str(body))
            except ValueError, KeyError:
                detail = response.text
            raise RootCozError(
                status_code=response.status_code,
                detail=detail,
            )

        if response.status_code == 204:
            # 204 No Content has no body by definition — nothing to parse.
            return None

        try:
            return response.json()
        except ValueError:
            body = response.text or "(empty)"
            clean_body = re.sub(r"[\x00-\x1f\x7f]|\x1b\[[0-9;]*[a-zA-Z]", "", body)
            body_preview = clean_body[:_ERROR_BODY_PREVIEW_LEN]
            if len(clean_body) > _ERROR_BODY_PREVIEW_LEN:
                body_preview += f"... ({len(clean_body)} chars total)"
            raise RootCozError(
                status_code=response.status_code,
                detail=f"Server returned non-JSON response (status {response.status_code}): {body_preview}",
            )

    # -- Auth -----------------------------------------------------------------

    def register(self, username: str) -> dict[str, Any]:
        """Register a new user and get an API key. POST /api/auth/register"""
        return self._request(
            "POST",
            "/api/auth/register",
            json={"username": username},
        )

    def login(self, username: str, api_key: str) -> dict[str, Any]:
        """Login with username and API key. POST /api/auth/login"""
        return self._request(
            "POST",
            "/api/auth/login",
            json={"username": username, "api_key": api_key},
        )

    def rotate_key(self) -> dict[str, Any]:
        """Rotate the current user's API key. POST /api/auth/rotate-key"""
        return self._request("POST", "/api/auth/rotate-key")

    def logout(self) -> dict[str, Any]:
        """Logout (clear session). POST /api/auth/logout"""
        return self._request("POST", "/api/auth/logout")

    def auth_me(self) -> dict[str, Any]:
        """Get current user info including can_view_reports. GET /api/auth/me"""
        return self._request("GET", "/api/auth/me")

    def user_identities(self) -> dict[str, Any]:
        """List the SSO identities linked to your account. GET /api/user/identities"""
        return self._request("GET", "/api/user/identities")

    def delete_user_identity(self, provider: str) -> dict[str, Any]:
        """Unlink one provider from your account. DELETE /api/user/identities/{provider}"""
        return self._request(
            "DELETE", f"/api/user/identities/{quote(provider, safe='')}"
        )

    def admin_user_identities(self, username: str) -> dict[str, Any]:
        """List any account's linked identities. GET /api/admin/users/{username}/identities"""
        return self._request(
            "GET", f"/api/admin/users/{quote(username, safe='')}/identities"
        )

    def admin_delete_user_identity(
        self, username: str, provider: str
    ) -> dict[str, Any]:
        """Unlink a provider from any account. DELETE /api/admin/users/{username}/identities/{provider}"""
        return self._request(
            "DELETE",
            f"/api/admin/users/{quote(username, safe='')}/identities/{quote(provider, safe='')}",
        )

    def sso_providers(self) -> dict[str, Any]:
        """List the SSO providers this deployment has configured.

        GET /api/auth/sso/providers
        """
        return self._request("GET", "/api/auth/sso/providers")

    def sso_device_start(
        self, provider: str = "", client_name: str = ""
    ) -> dict[str, Any]:
        """Open a CLI device-authorization flow. POST /api/auth/sso/device/start"""
        body: dict[str, Any] = {}
        if provider:
            body["provider"] = provider
        if client_name:
            body["client_name"] = client_name
        return self._request("POST", "/api/auth/sso/device/start", json=body)

    def sso_device_poll(self, device_code: str) -> dict[str, Any]:
        """Poll a device code. POST /api/auth/sso/device/poll

        A body rather than a query string: a live credential in a URL lands in
        the server's access log once per poll.
        """
        return self._request(
            "POST", "/api/auth/sso/device/poll", json={"device_code": device_code}
        )

    def sso_device_approve_info(self, user_code: str) -> dict[str, Any]:
        """Describe a pending device code. POST /api/auth/sso/device/approve/lookup

        A body rather than a query string: a user code ties a terminal to the
        account that approves it, so it must not land in an access log.
        """
        return self._request(
            "POST", "/api/auth/sso/device/approve/lookup", json={"user_code": user_code}
        )

    def sso_device_approve(self, user_code: str) -> dict[str, Any]:
        """Approve a device code for the current user. POST /api/auth/sso/device/approve"""
        return self._request(
            "POST", "/api/auth/sso/device/approve", json={"user_code": user_code}
        )

    def list_ai_credentials(self) -> dict[str, Any]:
        """List configured AI credential providers without exposing keys."""
        return self._request("GET", "/api/user/ai-credentials")

    def set_ai_credential(
        self, provider: str, api_key: str, model: str
    ) -> dict[str, Any]:
        """Verify and save an AI provider key for the current user."""
        return self._request(
            "PUT",
            f"/api/user/ai-credentials/{quote(provider, safe='')}",
            json={"api_key": api_key, "model": model},
        )

    def delete_ai_credential(self, provider: str) -> dict[str, Any]:
        """Remove an AI provider key for the current user."""
        return self._request(
            "DELETE", f"/api/user/ai-credentials/{quote(provider, safe='')}"
        )

    # -- Admin ----------------------------------------------------------------

    def admin_list_users(
        self,
        *,
        limit: int | None = None,
        offset: int | None = None,
        q: str = "",
    ) -> dict[str, Any]:
        """List users, optionally paged (limit/offset) and searched (q).

        GET /api/admin/users. Empty arguments are dropped, so an unpaged call
        still asks for every user.
        """
        return self._request(
            "GET",
            "/api/admin/users",
            params={"limit": limit, "offset": offset, "q": q},
        )

    def admin_create_user(
        self,
        username: str,
        role: str,
        *,
        can_view_reports: bool = False,
        can_use_server_providers: bool = False,
    ) -> dict[str, Any]:
        """Create a user with the specified role and optional can_view_reports.

        POST /api/admin/users/create. Response can_view_reports is effective
        (True for admins); the stored flag follows the request value.
        """
        return self._request(
            "POST",
            "/api/admin/users/create",
            json={
                "username": username,
                "role": role,
                "can_view_reports": can_view_reports,
                "can_use_server_providers": can_use_server_providers,
            },
        )

    def admin_set_can_view_reports(
        self, username: str, can_view_reports: bool
    ) -> dict[str, Any]:
        """Set can_view_reports for a user. PUT /api/admin/users/{username}/can-view-reports"""
        return self._request(
            "PUT",
            f"/api/admin/users/{username}/can-view-reports",
            json={"can_view_reports": can_view_reports},
        )

    def admin_set_can_use_server_providers(
        self, username: str, value: bool
    ) -> dict[str, Any]:
        """Update a managed user's server AI grant."""
        return self._request(
            "PUT",
            f"/api/admin/users/{username}/can-use-server-providers",
            json={"can_use_server_providers": value},
        )

    def admin_list_free_models(self) -> dict[str, Any]:
        """List admin-declared free provider+model pairs."""
        return self._request("GET", "/api/admin/free-models")

    def admin_list_server_providers(self) -> dict[str, Any]:
        """List server provider key state and per-model selection."""
        return self._request("GET", "/api/admin/server-providers")

    def admin_add_server_provider(
        self, provider: str, api_key: str, verification_model: str
    ) -> dict[str, Any]:
        """Add a server provider key (verified before storing)."""
        return self._request(
            "POST",
            "/api/admin/server-providers",
            json={
                "provider": provider,
                "api_key": api_key,
                "verification_model": verification_model,
            },
        )

    def admin_store_deployment_server_provider_key(
        self, provider: str, verification_model: str
    ) -> dict[str, Any]:
        """Store the provider's deployment credential as a server key (#378).

        No key in the body: the server promotes the credential it already
        resolves for the provider (manifest env reference or ambient
        ``<PROVIDER_ID>_API_KEY``).
        """
        return self._request(
            "POST",
            f"/api/admin/server-providers/{quote(provider, safe='')}"
            "/store-deployment-key",
            json={"verification_model": verification_model},
        )

    def admin_rotate_server_provider_key(
        self, provider: str, api_key: str, verification_model: str
    ) -> dict[str, Any]:
        """Replace a server provider key (re-verified before storing)."""
        return self._request(
            "POST",
            f"/api/admin/server-providers/{quote(provider, safe='')}/rotate-key",
            json={
                "provider": provider,
                "api_key": api_key,
                "verification_model": verification_model,
            },
        )

    def admin_refresh_server_provider_models(self, provider: str) -> dict[str, Any]:
        """Re-run key-scoped model discovery with the stored key."""
        return self._request(
            "POST",
            f"/api/admin/server-providers/{quote(provider, safe='')}/refresh-models",
        )

    def admin_set_server_provider_models(
        self, provider: str, models: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Replace one provider's selected models ({id, included, free} entries)."""
        return self._request(
            "PUT",
            f"/api/admin/server-providers/{quote(provider, safe='')}/models",
            json={"models": models},
        )

    def admin_delete_server_provider(self, provider: str) -> dict[str, Any]:
        """Remove a server provider's key, selection, and free pairs."""
        return self._request(
            "DELETE", f"/api/admin/server-providers/{quote(provider, safe='')}"
        )

    def admin_set_free_models(
        self,
        models: list[dict[str, str]],
        expected_version: str | None = None,
    ) -> dict[str, Any]:
        """Replace the free provider+model pair list.

        ``expected_version`` is the fingerprint from the caller's list
        read; a mismatch rejects the write (409) instead of silently
        erasing a concurrent admin's change.
        """
        body: dict[str, Any] = {"models": models}
        if expected_version is not None:
            body["expected_version"] = expected_version
        return self._request("PUT", "/api/admin/free-models", json=body)

    def admin_delete_user(self, username: str) -> dict[str, Any]:
        """Delete an admin user. DELETE /api/admin/users/{username}"""
        return self._request("DELETE", f"/api/admin/users/{username}")

    def admin_rotate_key(self, username: str) -> dict[str, Any]:
        """Rotate an admin user's API key. POST /api/admin/users/{username}/rotate-key"""
        return self._request("POST", f"/api/admin/users/{username}/rotate-key")

    def admin_unlock_user(self, username: str) -> dict[str, Any]:
        """Clear an account lock and its failure counter.

        POST /api/admin/users/{username}/unlock
        """
        return self._request("POST", f"/api/admin/users/{username}/unlock")

    def admin_set_user_disabled(self, username: str, disabled: bool) -> dict[str, Any]:
        """Disable or re-enable an account. PUT /api/admin/users/{username}/disabled"""
        return self._request(
            "PUT", f"/api/admin/users/{username}/disabled", json={"disabled": disabled}
        )

    def admin_change_role(self, username: str, role: str) -> dict[str, Any]:
        """Change a user's role. PUT /api/admin/users/{username}/role"""
        return self._request(
            "PUT",
            f"/api/admin/users/{username}/role",
            json={"role": role},
        )

    def admin_list_audit(
        self,
        *,
        actor: str = "",
        action: list[str] | None = None,
        target_type: str = "",
        target_id: str = "",
        outcome: str = "",
        q: str = "",
        since: str = "",
        until: str = "",
        event_id: int | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> dict[str, Any]:
        """List recorded audit events newest-first. GET /api/admin/audit

        ``action`` accepts several ids; each is sent as a repeated query
        parameter. Empty filters are dropped by ``_request``; ``event_id`` is
        sent as ``id`` and narrows the answer to that one event.
        """
        return self._request(
            "GET",
            "/api/admin/audit",
            params={
                **self._audit_filters(
                    actor=actor,
                    action=action,
                    target_type=target_type,
                    target_id=target_id,
                    outcome=outcome,
                    q=q,
                    since=since,
                    until=until,
                ),
                "id": event_id,
                "limit": limit,
                "offset": offset,
            },
        )

    @staticmethod
    def _audit_filters(
        *,
        actor: str,
        action: list[str] | None,
        target_type: str,
        target_id: str,
        outcome: str,
        q: str,
        since: str,
        until: str,
    ) -> dict[str, Any]:
        """The list and export endpoints take the same filters — send them alike."""
        return {
            "actor": actor,
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "outcome": outcome,
            "q": q,
            "since": since,
            "until": until,
        }

    def admin_export_audit(
        self,
        *,
        fmt: str = "json",
        output: str = "-",
        actor: str = "",
        action: list[str] | None = None,
        target_type: str = "",
        target_id: str = "",
        outcome: str = "",
        q: str = "",
        since: str = "",
        until: str = "",
    ) -> int:
        """Export the matching audit events to *output* (``-`` = stdout).

        GET /api/admin/audit/export — streams the full matched set, so no page
        limit caps the export. This is how evidence is retained before
        retention or the row cap deletes it. Returns bytes written.
        """
        return self._stream_to_file(
            "/api/admin/audit/export",
            output,
            params={
                "format": fmt,
                **self._audit_filters(
                    actor=actor,
                    action=action,
                    target_type=target_type,
                    target_id=target_id,
                    outcome=outcome,
                    q=q,
                    since=since,
                    until=until,
                ),
            },
        )

    def admin_verify_audit(self, limit: int | None = None) -> dict[str, Any]:
        """Recompute the audit hash chain. GET /api/admin/audit/verify

        Returns ``{checked, legacy, ok, first_broken_id, truncated,
        truncated_before_id}``; ``limit`` verifies only the newest N chained
        events.
        """
        return self._request("GET", "/api/admin/audit/verify", params={"limit": limit})

    def admin_audit_actions(self) -> dict[str, Any]:
        """Distinct recorded actions with counts and labels. GET /api/admin/audit/actions"""
        return self._request("GET", "/api/admin/audit/actions")

    def admin_list_transcripts(self, job_id: str = "") -> dict[str, Any]:
        """List session transcripts with business context.

        GET /api/admin/transcripts (optional ?job_id= filter). Admin only.
        """
        params = {"job_id": job_id} if job_id else None
        return self._request("GET", "/api/admin/transcripts", params=params)

    def admin_download_transcript(self, session_id: str) -> str:
        """Download one session transcript JSONL. Admin only.

        GET /api/admin/transcripts/{session_id} — returns the raw JSONL
        content; the caller decides where it lands.
        """
        try:
            response = self._client.get(
                f"/api/admin/transcripts/{quote(session_id, safe='')}"
            )
        except httpx.TimeoutException as exc:
            raise RootCozError(
                status_code=0, detail=f"Request timed out: {exc}"
            ) from exc
        except httpx.RequestError as exc:
            raise RootCozError(
                status_code=0, detail=f"Cannot connect to {self.server_url}: {exc}"
            ) from exc
        if response.status_code != 200:
            detail = ""
            try:
                detail = response.json().get("detail", str(response.json()))
            except ValueError, KeyError:
                detail = response.text
            raise RootCozError(status_code=response.status_code, detail=detail)
        return response.text

    def admin_download_transcript_to_file(self, session_id: str, path: str) -> int:
        """Stream one transcript JSONL to a file. Admin only."""
        return self._stream_to_file(
            f"/api/admin/transcripts/{quote(session_id, safe='')}", path
        )

    def admin_download_db_backup(self, path: str) -> int:
        """Stream a verified, gzip-compressed SQLite backup to *path* (``-`` = stdout). Admin only."""
        io_timeout = max(self.timeout, _DB_BACKUP_IO_TIMEOUT)
        backup_timeout = httpx.Timeout(
            connect=io_timeout,
            read=max(self.timeout, _DB_BACKUP_READ_TIMEOUT),
            write=io_timeout,
            pool=io_timeout,
        )
        return self._stream_to_file(
            "/api/admin/db-backup",
            path,
            verify_sha256_header="X-Backup-SHA256",
            timeout=backup_timeout,
        )

    def admin_list_db_backup_destinations(self) -> list[dict[str, Any]]:
        """List registered DB backup destination plugins and readiness. Admin only."""
        return self._request("GET", "/api/admin/db-backup/destinations")

    def admin_get_db_backup_status(self) -> dict[str, Any]:
        """Get scheduled DB backup status, next run preview, and recent runs. Admin only."""
        return self._request("GET", "/api/admin/db-backup/status")

    def admin_test_db_backup_destination(
        self,
        *,
        destination: str | None = None,
        db_backup_dir: str | None = None,
    ) -> dict[str, Any]:
        """Probe a DB backup destination for reachability and writability. Admin only."""
        body: dict[str, Any] = {}
        if destination is not None:
            body["destination"] = destination
        if db_backup_dir is not None:
            body["db_backup_dir"] = db_backup_dir
        return self._request(
            "POST",
            "/api/admin/db-backup/test-destination",
            json=body if body else None,
        )

    def admin_run_db_backup(self) -> dict[str, Any]:
        """Trigger an immediate DB backup to the active destination plugin. Admin only."""
        return self._request(
            "POST",
            "/api/admin/db-backup/run",
            timeout=max(self.timeout, _DB_BACKUP_READ_TIMEOUT),
        )

    def admin_list_stored_db_backups(self) -> dict[str, Any]:
        """List verified DB backup archives stored at the active destination. Admin only."""
        return self._request("GET", "/api/admin/db-backup/files")

    def admin_download_stored_db_backup(self, filename: str, path: str) -> int:
        """Download a stored DB backup archive to *path* (``-`` = stdout). Admin only."""
        io_timeout = max(self.timeout, _DB_BACKUP_IO_TIMEOUT)
        backup_timeout = httpx.Timeout(
            connect=io_timeout,
            read=max(self.timeout, _DB_BACKUP_READ_TIMEOUT),
            write=io_timeout,
            pool=io_timeout,
        )
        return self._stream_to_file(
            f"/api/admin/db-backup/files/{quote(filename, safe='')}",
            path,
            timeout=backup_timeout,
        )

    def admin_delete_stored_db_backup(self, filename: str) -> dict[str, Any]:
        """Delete a stored DB backup archive from the active destination. Admin only."""
        return self._request(
            "DELETE",
            f"/api/admin/db-backup/files/{quote(filename, safe='')}",
        )

    def _stream_to_file(
        self,
        url: str,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        verify_sha256_header: str | None = None,
        timeout: float | httpx.Timeout | None = None,
    ) -> int:
        """Stream one GET response to *path* (``-`` = stdout); bytes written.

        Consumes the server's streamed chunks instead of buffering the whole
        download in memory. A file target is written to a unique staging file
        alongside *path* and only renamed into place once the stream completed
        (and verified, when *verify_sha256_header* is provided), so an
        interrupted or corrupted transfer never leaves a partial file at *path*.
        """

        def _validate_dest_path() -> None:
            if os.path.islink(path):
                raise OSError(errno.ELOOP, "destination is a symlink", path)
            if os.path.isdir(path):
                raise IsADirectoryError(
                    errno.EISDIR, "Destination path is a directory", path
                )

        if path != "-":
            try:
                _validate_dest_path()
            except OSError as exc:
                raise RootCozError(
                    status_code=0,
                    detail=f"Cannot write {sanitize_terminal_text(path)}: {exc}",
                ) from exc
        if params:
            params = {k: v for k, v in params.items() if v is not None and v != ""}
        stream_kwargs: dict[str, Any] = {"params": params}
        if timeout is not None:
            stream_kwargs["timeout"] = timeout
        try:
            with self._client.stream("GET", url, **stream_kwargs) as response:
                if response.status_code != 200:
                    response.read()
                    detail = ""
                    try:
                        detail = response.json().get("detail", str(response.json()))
                    except ValueError, KeyError:
                        detail = response.text
                    raise RootCozError(status_code=response.status_code, detail=detail)
                expected_sha256 = ""
                if verify_sha256_header is not None:
                    expected_sha256 = (
                        response.headers.get(verify_sha256_header, "").strip().lower()
                    )
                    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
                        raise RootCozError(
                            status_code=0,
                            detail=f"Missing or invalid {verify_sha256_header} header",
                        )
                hasher = hashlib.sha256() if expected_sha256 else None
                written = 0
                if path == "-":
                    try:
                        written = _copy_stream(
                            response, sys.stdout.buffer, hasher=hasher
                        )
                    except OSError as exc:
                        raise RootCozError(
                            status_code=0, detail=f"Cannot write {path}: {exc}"
                        ) from exc
                    _verify_stream_sha256(hasher, expected_sha256)
                else:
                    try:
                        if _supports_dir_fd_staging():
                            written = _write_stream_atomic_dir_fd(
                                response,
                                path,
                                hasher=hasher,
                                expected_sha256=expected_sha256,
                            )
                        else:
                            partial: str | None = None
                            try:
                                _validate_dest_path()
                                parent_dir = os.path.dirname(path) or "."
                                fd, partial = tempfile.mkstemp(
                                    prefix=".rootcoz-dl-",
                                    suffix=".part",
                                    dir=parent_dir,
                                )
                                written = _copy_stream_to_fd(
                                    response,
                                    fd,
                                    hasher=hasher,
                                    expected_sha256=expected_sha256,
                                )
                                _validate_dest_path()
                                os.replace(partial, path)
                                partial = None
                                _fsync_parent_dir(parent_dir)
                            finally:
                                if partial is not None:
                                    with contextlib.suppress(OSError):
                                        os.unlink(partial)
                    except _ParentDirSyncError as exc:
                        raise RootCozError(
                            status_code=0,
                            detail=(
                                f"Replaced {sanitize_terminal_text(path)}, but parent directory sync "
                                f"failed and crash durability could not be confirmed: {exc}"
                            ),
                        ) from exc
                    except OSError as exc:
                        raise RootCozError(
                            status_code=0,
                            detail=f"Cannot write {sanitize_terminal_text(path)}: {exc}",
                        ) from exc
            return written
        except httpx.TimeoutException as exc:
            raise RootCozError(
                status_code=0, detail=f"Request timed out: {exc}"
            ) from exc
        except httpx.RequestError as exc:
            raise RootCozError(
                status_code=0, detail=f"Cannot connect to {self.server_url}: {exc}"
            ) from exc

    def admin_list_settings(self, reveal: bool = False) -> list[dict[str, Any]]:
        """List all server settings. GET /api/admin/settings"""
        params = {}
        if reveal:
            params["reveal_key"] = "__all__"
        return self._request(
            "GET", "/api/admin/settings", params=params if params else None
        )

    def admin_results_retention_preview(
        self, retention_days: int | None = None, max_rows: int | None = None
    ) -> dict[str, Any]:
        """Dry run: what results retention would delete right now.

        GET /api/admin/results-retention — an omitted bound falls back to the
        stored setting, so only the given params are sent.
        """
        params: dict[str, Any] = {}
        if retention_days is not None:
            params["retention_days"] = retention_days
        if max_rows is not None:
            params["max_rows"] = max_rows
        return self._request(
            "GET", "/api/admin/results-retention", params=params or None
        )

    def admin_set_setting(self, key: str, value: str) -> dict[str, Any]:
        """Set a server setting. PUT /api/admin/settings"""
        return self._request(
            "PUT", "/api/admin/settings", json={"settings": {key: value}}
        )

    def admin_reset_setting(self, key: str) -> dict[str, Any]:
        """Reset a server setting to env/default. DELETE /api/admin/settings/{key}"""
        return self._request("DELETE", f"/api/admin/settings/{key}")

    def admin_persist_setting(self, key: str) -> dict[str, Any]:
        """Persist an env-sourced setting's value to DB. POST /api/admin/settings/{key}/persist"""
        return self._request("POST", f"/api/admin/settings/{key}/persist")

    def admin_settings_history(
        self, key: str = "", limit: int = 100
    ) -> list[dict[str, Any]]:
        """Get server settings change history."""
        params: dict[str, Any] = {"limit": limit}
        if key:
            params["key"] = key
        return self._request("GET", "/api/admin/settings/history", params=params)

    def admin_export_settings(self, include_sensitive: bool = False) -> dict[str, Any]:
        """Export DB-stored server settings. GET /api/admin/settings/export"""
        params = {"include_sensitive": "true"} if include_sensitive else None
        return self._request("GET", "/api/admin/settings/export", params=params)

    def admin_import_settings(
        self, document: dict[str, Any], dry_run: bool = False
    ) -> dict[str, Any]:
        """Import a settings export document. POST /api/admin/settings/import"""
        if not isinstance(document, dict):
            # Mirrors the server's document-validation 422 — a non-object
            # document would otherwise crash the mapping expansion below.
            raise RootCozError(
                status_code=422, detail="import document must be a JSON object"
            )
        return self._request(
            "POST",
            "/api/admin/settings/import",
            json={**document, "dry_run": dry_run},
        )

    def test_integration(self, integration: str) -> dict[str, Any]:
        """Test an integration connection (jenkins, jira, github, gitlab,
        reportportal, datadog, greenwave, prow).

        POST /api/admin/settings/test/{integration}
        """
        return self._request("POST", f"/api/admin/settings/test/{integration}")

    def approve_user(
        self, username: str, can_use_server_providers: bool | None = None
    ) -> dict[str, Any]:
        """Approve a pending user. Omitted grant preserves the existing flag."""
        return self._request(
            "POST",
            f"/api/admin/users/{username}/approve",
            json=(
                {"can_use_server_providers": can_use_server_providers}
                if can_use_server_providers is not None
                else None
            ),
        )

    def reject_user(self, username: str) -> dict[str, Any]:
        """Reject a pending user. POST /api/admin/users/{username}/reject"""
        return self._request("POST", f"/api/admin/users/{username}/reject")

    def list_pending_users(self) -> dict[str, Any]:
        """List users awaiting approval. GET /api/admin/users/pending"""
        return self._request("GET", "/api/admin/users/pending")

    def admin_component_versions(self) -> dict[str, Any]:
        """Get installed AI-sidecar component versions.
        GET /api/admin/component-versions
        """
        return self._request("GET", "/api/admin/component-versions")

    def server_status(self) -> dict[str, Any]:
        """Get live server status: disk, CPU, memory, DB, sidecar.
        GET /api/admin/server-status
        """
        return self._request("GET", "/api/admin/server-status")

    # -- Health ---------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        """Check server health. GET /api/health

        Falls back to GET /health if /api/health returns 404.
        Accepts both 200 (healthy/degraded) and 503 (unhealthy).
        """
        try:
            return self._request("GET", "/api/health", accept_statuses=(200, 503))
        except RootCozError as exc:
            if exc.status_code == 404:
                return self._request("GET", "/health")
            raise

    def version(self) -> dict[str, Any]:
        """Get server version. GET /api/version"""
        return self._request("GET", "/api/version")

    # -- Results --------------------------------------------------------------

    def list_results(
        self, limit: int = 50, *, analysis_state: str = ""
    ) -> list[dict[str, Any]]:
        """List recent analyzed jobs. GET /results?limit="""
        params: dict[str, Any] = {"limit": limit}
        if analysis_state:
            params["analysis_state"] = analysis_state
        return self._request("GET", "/results", params=params)

    def dashboard(self, limit: int = 500) -> list[dict[str, Any]]:
        """List analysis jobs with dashboard metadata. GET /api/dashboard"""
        params: dict[str, Any] = {}
        if limit != 500:
            params["limit"] = limit
        return self._request("GET", "/api/dashboard", params=params or None)

    def dashboard_filtered(
        self,
        *,
        team: str = "",
        tier: str = "",
        version: str = "",
        labels: list[str] | None = None,
        exclude_labels: list[str] | None = None,
        search: str = "",
        status: list[str] | None = None,
        date_from: str = "",
        date_to: str = "",
        review_status: str = "all",
        analysis_state: str = "",
        test_result: str = "all",
        submitted_by: list[str] | None = None,
        test_name: str = "",
        test_name_mode: str = "contains",
        limit: int = 500,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List dashboard jobs filtered by metadata. GET /api/dashboard/filtered"""
        params: dict[str, Any] = {
            "team": team,
            "tier": tier,
            "version": version,
        }
        if labels:
            params["label"] = labels
        if exclude_labels:
            params["exclude_label"] = exclude_labels
        if search:
            params["search"] = search
        if status:
            params["status"] = status
        if date_from:
            params["date_from"] = date_from
        if date_to:
            params["date_to"] = date_to
        if review_status != "all":
            params["review_status"] = review_status
        if analysis_state:
            params["analysis_state"] = analysis_state
        if test_result and test_result != "all":
            params["test_result"] = test_result
        if submitted_by:
            params["submitted_by"] = submitted_by
        if test_name:
            params["test_name"] = test_name
            if test_name_mode != "contains":
                params["test_name_mode"] = test_name_mode
        if limit != 500:
            params["limit"] = limit
        if offset:
            params["offset"] = offset
        return self._request("GET", "/api/dashboard/filtered", params=params)

    def dashboard_submitters(self) -> list[str]:
        """List submitted_by names shown on the dashboard.

        GET /api/dashboard/submitters
        """
        data = self._request("GET", "/api/dashboard/submitters")
        return data.get("submitters", []) if isinstance(data, dict) else []

    def failed_test_names(self, q: str = "", limit: int = 20) -> list[dict[str, Any]]:
        """Top failing test names matching q, with counts.

        GET /api/dashboard/test-names
        """
        params: dict[str, Any] = {"limit": limit}
        if q:
            params["q"] = q
        data = self._request("GET", "/api/dashboard/test-names", params=params)
        return data.get("test_names", []) if isinstance(data, dict) else []

    def get_active_count(self) -> dict[str, Any]:
        """Get count of currently active analyses. GET /api/dashboard/active-count"""
        return self._request("GET", "/api/dashboard/active-count")

    def get_result(self, job_id: str, *, fields: str | None = None) -> dict[str, Any]:
        """Get a stored result by job_id. GET /results/{job_id}

        Optional ``fields`` is a comma-separated allowlist of paths for a
        sparse response (full values, never truncated). Discover paths with
        ``list_result_fields()`` / GET /api/results/fields.

        202 is success here: the server answers 202 with a body while the
        analysis is in progress (queued or running).
        """
        params: dict[str, Any] | None = None
        if fields:
            params = {"fields": fields}
        return self._request(
            "GET", f"/results/{job_id}", params=params, accept_statuses=(200, 202)
        )

    def list_result_fields(self) -> dict[str, Any]:
        """List allowlisted sparse field paths. GET /api/results/fields"""
        return self._request("GET", "/api/results/fields")

    def list_incomplete_analyses(
        self, limit: int = 100
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """List jobs with failures that have no usable classification.

        GET /api/results/incomplete. Current servers return ``{"jobs": [...],
        "truncated": bool, "truncated_by": str | None, "scanned": int}``;
        older servers return a bare list.
        """
        params: dict[str, Any] | None = None
        if limit != 100:
            params = {"limit": limit}
        return self._request("GET", "/api/results/incomplete", params=params)

    def set_tracked_in(
        self,
        job_id: str,
        test_name: str,
        url: str,
        tracked_type: str = "",
        *,
        child_job_name: str = "",
        child_build_number: int = 0,
    ) -> dict[str, Any]:
        """Set tracked-in URL for a failure. PUT /results/{job_id}/tracked-in"""
        body: dict[str, Any] = {
            "test_name": test_name,
            "url": url,
            "type": tracked_type,
        }
        if child_job_name:
            body["child_job_name"] = child_job_name
            if child_build_number:
                body["child_build_number"] = child_build_number
        return self._request(
            "PUT",
            f"/results/{job_id}/tracked-in",
            json=body,
        )

    def get_tracked_in(self, job_id: str) -> dict[str, Any]:
        """Get tracked-in data for a job. GET /results/{job_id}/tracked-in"""
        return self._request("GET", f"/results/{job_id}/tracked-in")

    def delete_tracked_in(self, job_id: str, link_id: int) -> dict[str, Any]:
        """Delete a tracked-in link. DELETE /results/{job_id}/tracked-in/{link_id}"""
        return self._request("DELETE", f"/results/{job_id}/tracked-in/{link_id}")

    def delete_job(self, job_id: str) -> dict[str, Any]:
        """Delete a job and all related data. DELETE /results/{job_id}"""
        return self._request("DELETE", f"/results/{job_id}")

    def abort_job(self, job_id: str) -> dict[str, Any]:
        """Abort a running or waiting analysis. POST /results/{job_id}/abort"""
        return self._request("POST", f"/results/{job_id}/abort")

    def delete_jobs_bulk(self, job_ids: list[str]) -> dict[str, Any]:
        """Delete multiple jobs. DELETE /api/results/bulk"""
        return self._request("DELETE", "/api/results/bulk", json={"job_ids": job_ids})

    # -- Analysis -------------------------------------------------------------

    @staticmethod
    def _apply_optional_analysis_fields(
        body: dict[str, Any],
        *,
        name: str = "",
        tags: list[str] | None = None,
        labels: list[str] | None = None,
        team: str = "",
        tier: str = "",
        version: str = "",
        waiver: dict[str, Any] | None = None,
        build_url: str = "",
        issue_prompt: str = "",
        pr_prompt: str = "",
        issue_repo_url: str = "",
        analysis_repos: list[dict[str, Any]] | None = None,
        additional_repos: list[dict[str, Any]] | None = None,
        fix_target_repos: list[dict[str, Any]] | None = None,
        fix_target_include_analysis_repos: bool | None = None,
    ) -> None:
        """Attach optional display/metadata/build/prompt fields to an analyze/submit payload."""
        if name:
            body["name"] = name
        if tags:
            body["tags"] = tags
        if labels is not None:
            body["labels"] = labels
        if team:
            body["team"] = team
        if tier:
            body["tier"] = tier
        if version:
            body["version"] = version
        if waiver is not None:
            body["waiver"] = waiver
        if build_url:
            body["build_url"] = build_url
        if issue_prompt:
            body["issue_prompt"] = issue_prompt
        if pr_prompt:
            body["pr_prompt"] = pr_prompt
        if issue_repo_url:
            body["issue_repo_url"] = issue_repo_url
        effective_analysis_repos = (
            analysis_repos if analysis_repos is not None else additional_repos
        )
        if effective_analysis_repos is not None:
            body["analysis_repos"] = effective_analysis_repos
        if fix_target_repos is not None:
            body["fix_target_repos"] = fix_target_repos
        if fix_target_include_analysis_repos is not None:
            body["fix_target_include_analysis_repos"] = (
                fix_target_include_analysis_repos
            )

    @staticmethod
    def _validate_positive_build_number(
        build_number: int | None, *, required_for: str = ""
    ) -> int | None:
        """Validate a positive JS/SQLite-safe build number."""
        from rootcoz.config import MAX_SAFE_BUILD_NUMBER

        if build_number is None:
            if required_for:
                raise ValueError(f"build_number must be positive for {required_for}")
            return None
        if isinstance(build_number, bool) or build_number <= 0:
            suffix = f" for {required_for}" if required_for else ""
            raise ValueError(f"build_number must be positive{suffix}")
        if build_number > MAX_SAFE_BUILD_NUMBER:
            raise ValueError(f"build_number must be at most {MAX_SAFE_BUILD_NUMBER}")
        return build_number

    def analyze(
        self,
        job_name: str | None = None,
        build_number: int | None = None,
        *,
        name: str = "",
        tags: list[str] | None = None,
        labels: list[str] | None = None,
        team: str = "",
        tier: str = "",
        version: str = "",
        waiver: dict[str, Any] | None = None,
        build_url: str = "",
        issue_prompt: str = "",
        pr_prompt: str = "",
        issue_repo_url: str = "",
        analysis_repos: list[dict[str, Any]] | None = None,
        additional_repos: list[dict[str, Any]] | None = None,
        fix_target_repos: list[dict[str, Any]] | None = None,
        fix_target_include_analysis_repos: bool | None = None,
        endpoint: str = "/analyze",
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Submit an analysis job. POST /analyze

        For Jenkins: ``analyze("job-name", 123)``
        For Prow: ``analyze(type="prow", prow_job_name="...", build_id="...")``

        Args:
            job_name: Jenkins job name (required when type=jenkins) or optional
                explicit job name (when type=raw).
            build_number: Jenkins build number (required when type=jenkins) or
                optional positive build number (when type=raw).
            name: Display name for this analysis on the dashboard.
            tags: Optional list of tags for categorization.
            labels: Optional job-side labels to merge into
                ``job_metadata.labels``.
            team: Optional owning team for ``job_metadata.team``.
            tier: Optional service tier for ``job_metadata.tier``.
            version: Optional version label for ``job_metadata.version``.
            waiver: Optional WaiverDB gating metadata dict
                (``subject_type``, ``subject_identifier``, ``product_version``,
                ``testcases``).
            build_url: Optional CI build URL (for type=raw).
            issue_prompt: Optional custom issue creation prompt override.
            pr_prompt: Optional custom PR/MR creation prompt override.
            issue_repo_url: Optional cross-forge target repo URL for issue creation.
            analysis_repos: Optional analysis context repositories.
            additional_repos: Deprecated alias for ``analysis_repos``.
            fix_target_repos: Optional target repositories for chat PR/MR creation.
            fix_target_include_analysis_repos: Optional override to also allow
                ``analysis_repos`` as PR/MR fix targets (``tests_repo_url`` is
                always allowed).
            endpoint: Path to POST (``/analyze`` or ``/submit``).
            **kwargs: Additional fields (type, prow_job_name, build_id, etc.).

        Returns:
            Queued status with job_id for polling.
        """
        body: dict[str, Any] = {**kwargs}
        body.setdefault("type", "jenkins")
        if body["type"] == "jenkins":
            if not job_name:
                raise ValueError("job_name is required for Jenkins analysis")
            body["build_number"] = self._validate_positive_build_number(
                build_number, required_for="Jenkins analysis"
            )
        elif body["type"] == "raw" and build_number is not None:
            body["build_number"] = self._validate_positive_build_number(build_number)
        if job_name is not None and body["type"] in ("jenkins", "raw"):
            body["job_name"] = job_name
        self._apply_optional_analysis_fields(
            body,
            name=name,
            tags=tags,
            labels=labels,
            team=team,
            tier=tier,
            version=version,
            waiver=waiver,
            build_url=build_url,
            issue_prompt=issue_prompt,
            pr_prompt=pr_prompt,
            issue_repo_url=issue_repo_url,
            analysis_repos=analysis_repos,
            additional_repos=additional_repos,
            fix_target_repos=fix_target_repos,
            fix_target_include_analysis_repos=fix_target_include_analysis_repos,
        )
        return self._request(
            "POST",
            endpoint,
            json=body,
            accept_statuses=(202,),
        )

    def submit(
        self,
        job_name: str | None = None,
        build_number: int | None = None,
        *,
        name: str = "",
        tags: list[str] | None = None,
        labels: list[str] | None = None,
        team: str = "",
        tier: str = "",
        version: str = "",
        waiver: dict[str, Any] | None = None,
        build_url: str = "",
        issue_prompt: str = "",
        pr_prompt: str = "",
        issue_repo_url: str = "",
        analysis_repos: list[dict[str, Any]] | None = None,
        additional_repos: list[dict[str, Any]] | None = None,
        fix_target_repos: list[dict[str, Any]] | None = None,
        fix_target_include_analysis_repos: bool | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Queue CI ingest without AI. POST /submit"""
        return self.analyze(
            job_name,
            build_number,
            name=name,
            tags=tags,
            labels=labels,
            team=team,
            tier=tier,
            version=version,
            waiver=waiver,
            build_url=build_url,
            issue_prompt=issue_prompt,
            pr_prompt=pr_prompt,
            issue_repo_url=issue_repo_url,
            analysis_repos=analysis_repos,
            additional_repos=additional_repos,
            fix_target_repos=fix_target_repos,
            fix_target_include_analysis_repos=fix_target_include_analysis_repos,
            endpoint="/submit",
            **kwargs,
        )

    def analyze_file(
        self,
        raw_xml: str,
        *,
        name: str = "",
        job_name: str = "",
        build_number: int | None = None,
        build_url: str = "",
        tags: list[str] | None = None,
        labels: list[str] | None = None,
        team: str = "",
        tier: str = "",
        version: str = "",
        waiver: dict[str, Any] | None = None,
        issue_prompt: str = "",
        pr_prompt: str = "",
        issue_repo_url: str = "",
        analysis_repos: list[dict[str, Any]] | None = None,
        additional_repos: list[dict[str, Any]] | None = None,
        fix_target_repos: list[dict[str, Any]] | None = None,
        fix_target_include_analysis_repos: bool | None = None,
        endpoint: str = "/analyze",
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Submit JUnit XML for analysis. POST /analyze with type=file

        Args:
            raw_xml: JUnit XML content as a string.
            name: Display name for this analysis on the dashboard.
            job_name: Optional explicit job name (overrides JUnit ``<testsuite name>``).
            build_number: Optional positive CI build number.
            build_url: Optional CI build URL (http/https).
            tags: Optional list of tags for categorization.
            labels: Optional job-side labels to merge into
                ``job_metadata.labels``.
            team: Optional owning team for ``job_metadata.team``.
            tier: Optional service tier for ``job_metadata.tier``.
            version: Optional version label for ``job_metadata.version``.
            waiver: Optional WaiverDB gating metadata dict
                (``subject_type``, ``subject_identifier``, ``product_version``,
                ``testcases``).
            issue_prompt: Optional custom issue creation prompt override.
            pr_prompt: Optional custom PR/MR creation prompt override.
            issue_repo_url: Optional cross-forge target repo URL for issue creation.
            analysis_repos: Optional analysis context repositories.
            additional_repos: Deprecated alias for ``analysis_repos``.
            fix_target_repos: Optional target repositories for chat PR/MR creation.
            fix_target_include_analysis_repos: Optional override to also allow
                ``analysis_repos`` as PR/MR fix targets (``tests_repo_url`` is
                always allowed).
            endpoint: Path to POST (``/analyze`` or ``/submit``).
            **kwargs: Additional fields for the UnifiedAnalyzeRequest body.

        Returns:
            Queued status with job_id for polling.
        """
        body: dict[str, Any] = {**kwargs}
        body["type"] = "file"
        body["raw_xml"] = raw_xml
        if job_name:
            body["job_name"] = job_name
        if build_number is not None:
            body["build_number"] = self._validate_positive_build_number(build_number)
        self._apply_optional_analysis_fields(
            body,
            name=name,
            tags=tags,
            labels=labels,
            team=team,
            tier=tier,
            version=version,
            waiver=waiver,
            build_url=build_url,
            issue_prompt=issue_prompt,
            pr_prompt=pr_prompt,
            issue_repo_url=issue_repo_url,
            analysis_repos=analysis_repos,
            additional_repos=additional_repos,
            fix_target_repos=fix_target_repos,
            fix_target_include_analysis_repos=fix_target_include_analysis_repos,
        )
        return self._request(
            "POST",
            endpoint,
            json=body,
            accept_statuses=(202,),
        )

    def submit_file(
        self,
        raw_xml: str,
        *,
        name: str = "",
        job_name: str = "",
        build_number: int | None = None,
        build_url: str = "",
        tags: list[str] | None = None,
        labels: list[str] | None = None,
        team: str = "",
        tier: str = "",
        version: str = "",
        waiver: dict[str, Any] | None = None,
        issue_prompt: str = "",
        pr_prompt: str = "",
        issue_repo_url: str = "",
        analysis_repos: list[dict[str, Any]] | None = None,
        additional_repos: list[dict[str, Any]] | None = None,
        fix_target_repos: list[dict[str, Any]] | None = None,
        fix_target_include_analysis_repos: bool | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Queue JUnit XML ingest without AI. POST /submit with type=file"""
        return self.analyze_file(
            raw_xml,
            name=name,
            job_name=job_name,
            build_number=build_number,
            build_url=build_url,
            tags=tags,
            labels=labels,
            team=team,
            tier=tier,
            version=version,
            waiver=waiver,
            issue_prompt=issue_prompt,
            pr_prompt=pr_prompt,
            issue_repo_url=issue_repo_url,
            analysis_repos=analysis_repos,
            additional_repos=additional_repos,
            fix_target_repos=fix_target_repos,
            fix_target_include_analysis_repos=fix_target_include_analysis_repos,
            endpoint="/submit",
            **kwargs,
        )

    def re_analyze(self, job_id: str) -> dict[str, Any]:
        """Re-analyze a previously analyzed job with the same settings. POST /re-analyze/{job_id}

        Args:
            job_id: Job ID of the original analysis to re-run.

        Returns:
            Queued status with new job_id for polling.
        """
        return self._request(
            "POST",
            f"/re-analyze/{job_id}",
            json={},
            accept_statuses=(202,),
        )

    def analyze_submitted(self, job_id: str) -> dict[str, Any]:
        """Run AI on a submitted job in place. POST /results/{job_id}/analyze"""
        return self._request(
            "POST",
            f"/results/{job_id}/analyze",
            json={},
            accept_statuses=(202,),
        )

    # -- History --------------------------------------------------------------

    def get_test_history(
        self,
        test_name: str,
        limit: int = 20,
        job_name: str = "",
        exclude_job_id: str = "",
    ) -> dict[str, Any]:
        """Get pass/fail history for a test. GET /history/test/{test_name}"""
        return self._request(
            "GET",
            f"/history/test/{test_name}",
            params={
                "limit": limit,
                "job_name": job_name,
                "exclude_job_id": exclude_job_id,
            },
        )

    def search_by_signature(
        self,
        signature: str,
        exclude_job_id: str = "",
    ) -> dict[str, Any]:
        """Find tests by error signature. GET /history/search?signature="""
        return self._request(
            "GET",
            "/history/search",
            params={"signature": signature, "exclude_job_id": exclude_job_id},
        )

    def get_job_stats(
        self,
        job_name: str,
        exclude_job_id: str = "",
    ) -> dict[str, Any]:
        """Get job-level statistics. GET /history/stats/{job_name}"""
        return self._request(
            "GET",
            f"/history/stats/{job_name}",
            params={"exclude_job_id": exclude_job_id},
        )

    def get_all_failures(
        self,
        search: str = "",
        job_name: str = "",
        classification: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Get paginated failure history. GET /history/failures"""
        return self._request(
            "GET",
            "/history/failures",
            params={
                "search": search,
                "job_name": job_name,
                "classification": classification,
                "limit": limit,
                "offset": offset,
            },
        )

    # -- Classifications ------------------------------------------------------

    def classify_test(
        self,
        test_name: str,
        classification: str,
        job_id: str,
        reason: str = "",
        job_name: str = "",
        references: str = "",
        child_build_number: int = 0,
    ) -> dict[str, Any]:
        """Classify a test. POST /history/classify"""
        body = {
            "test_name": test_name,
            "classification": classification,
            "job_id": job_id,
            "reason": reason,
            "job_name": job_name,
            "references": references,
            "child_build_number": child_build_number,
        }
        return self._request(
            "POST", "/history/classify", json=body, accept_statuses=(201,)
        )

    def get_classifications(
        self,
        test_name: str = "",
        classification: str = "",
        job_name: str = "",
        parent_job_name: str = "",
        job_id: str = "",
    ) -> dict[str, Any]:
        """Get test classifications. GET /history/classifications"""
        return self._request(
            "GET",
            "/history/classifications",
            params={
                "test_name": test_name,
                "classification": classification,
                "job_name": job_name,
                "parent_job_name": parent_job_name,
                "job_id": job_id,
            },
        )

    # -- Comments -------------------------------------------------------------

    def get_comments(self, job_id: str) -> dict[str, Any]:
        """Get comments and reviews for a job. GET /results/{job_id}/comments"""
        return self._request("GET", f"/results/{job_id}/comments")

    def add_comment(
        self,
        job_id: str,
        test_name: str,
        comment: str,
        child_job_name: str = "",
        child_build_number: int = 0,
    ) -> dict[str, Any]:
        """Add a comment to a test failure. POST /results/{job_id}/comments"""
        body: dict[str, Any] = {
            "test_name": test_name,
            "comment": comment,
        }
        body = self._with_child_scope(body, child_job_name, child_build_number)
        return self._request(
            "POST",
            f"/results/{job_id}/comments",
            json=body,
            accept_statuses=(201,),
        )

    def delete_comment(self, job_id: str, comment_id: int) -> dict[str, Any]:
        """Delete a comment. DELETE /results/{job_id}/comments/{comment_id}"""
        return self._request("DELETE", f"/results/{job_id}/comments/{comment_id}")

    def get_test_entries(
        self,
        job_id: str,
        *,
        status: list[str] | None = None,
        child_job_name: str | None = None,
        child_build_number: int | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Get paginated test entries. GET /api/results/{job_id}/tests"""
        params: dict[str, Any] = {"offset": str(offset), "limit": str(limit)}
        if status:
            params["status"] = status
        if child_job_name is not None:
            params["child_job_name"] = child_job_name
        if child_build_number is not None:
            params["child_build_number"] = str(child_build_number)
        return self._request("GET", f"/api/results/{job_id}/tests", params=params)

    def get_greenwave_status(self, job_id: str) -> dict[str, Any]:
        """Get WaiverDB waiver status for a job's configured testcases.

        GET /api/results/{job_id}/greenwave-status
        """
        encoded_job_id = quote(job_id, safe="")
        return self._request(
            "GET",
            f"/api/results/{encoded_job_id}/greenwave-status",
        )

    def get_full_result(
        self,
        job_id: str,
        *,
        status: list[str] | None = None,
        child_job_name: str | None = None,
        child_build_number: int | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Get complete job data in one response.

        GET /api/results/{job_id}/full — job metadata, counts, failures
        (with review state joined), summary, paginated tests, comments,
        and tracked-in links.
        """
        params: dict[str, Any] = {"offset": str(offset), "limit": str(limit)}
        if status:
            params["status"] = status
        if child_job_name is not None:
            params["child_job_name"] = child_job_name
        if child_build_number is not None:
            params["child_build_number"] = str(child_build_number)
        # 202 = job still running (payload carries the sections that exist)
        return self._request(
            "GET",
            f"/api/results/{job_id}/full",
            params=params,
            accept_statuses=(200, 202),
        )

    def get_full_results(self, job_ids: list[str]) -> dict[str, Any]:
        """Get the /full summary for several jobs in one call.

        GET /api/results/full — the envelope is ``{jobs, missing, forbidden}``;
        each item is the single-job ``/full`` payload minus ``tests``. Unknown
        ids are reported in ``missing`` (still 200), never as an error. Ids go
        on the wire as repeated ``job_ids`` parameters, never comma-joined.
        """
        return self._request("GET", "/api/results/full", params={"job_ids": job_ids})

    # -- Review ---------------------------------------------------------------

    def get_review_status(self, job_id: str) -> dict[str, Any]:
        """Get review summary for a job. GET /results/{job_id}/review-status"""
        return self._request("GET", f"/results/{job_id}/review-status")

    def set_reviewed(
        self,
        job_id: str,
        test_name: str,
        reviewed: bool,
        child_job_name: str = "",
        child_build_number: int = 0,
    ) -> dict[str, Any]:
        """Toggle the reviewed state for a test failure. PUT /results/{job_id}/reviewed"""
        body: dict[str, Any] = {"test_name": test_name, "reviewed": reviewed}
        body = self._with_child_scope(body, child_job_name, child_build_number)
        return self._request("PUT", f"/results/{job_id}/reviewed", json=body)

    def enrich_comments(self, job_id: str) -> dict[str, Any]:
        """Refresh PR/ticket statuses from GitHub and Jira; a result may be served from the
        server's 60 s per-job cache. GET /results/{job_id}/enrich-comments"""
        return self._request("GET", f"/results/{job_id}/enrich-comments")

    # -- Bug Creation ---------------------------------------------------------

    @staticmethod
    def _with_child_scope(
        payload: dict[str, Any], child_job_name: str = "", child_build_number: int = 0
    ) -> dict[str, Any]:
        """Add child_job_name/child_build_number to *payload* when set."""
        if child_job_name:
            payload["child_job_name"] = child_job_name
            payload["child_build_number"] = child_build_number
        return payload

    def _build_tracker_body(
        self,
        test_name: str,
        child_job_name: str = "",
        child_build_number: int = 0,
        *,
        include_links: bool = False,
        ai_provider: str = "",
        ai_model: str = "",
        title: str = "",
        body_text: str = "",
        github_repo_url: str = "",
        gitlab_repo_url: str = "",
        jira_project_key: str = "",
        jira_security_level: str = "",
        include_github: bool = True,
        include_gitlab: bool = True,
        include_jira: bool = True,
        issue_prompt: str = "",
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Build the common payload for tracker preview/create endpoints.

        Choices only: the tracker credential is the account token saved in
        Profile Settings, which the server reads itself.
        """
        payload: dict[str, Any] = {"test_name": test_name}
        if title:
            payload["title"] = title
        if body_text:
            payload["body"] = body_text
        if include_links:
            payload["include_links"] = include_links
        if ai_provider:
            payload["ai_provider"] = ai_provider
        if ai_model:
            payload["ai_model"] = ai_model
        if issue_prompt:
            payload["issue_prompt"] = issue_prompt
        if include_github and github_repo_url:
            payload["github_repo_url"] = github_repo_url
        if include_gitlab and gitlab_repo_url:
            payload["gitlab_repo_url"] = gitlab_repo_url
        if include_jira and jira_project_key:
            payload["jira_project_key"] = jira_project_key
        if include_jira and jira_security_level:
            payload["jira_security_level"] = jira_security_level
        if attachments:
            payload["attachments"] = _encode_attachments(attachments)
        return self._with_child_scope(payload, child_job_name, child_build_number)

    def get_issue_prompt(self, job_id: str) -> dict[str, Any]:
        """Get issue prompt from test repo. GET /results/{job_id}/issue-prompt"""
        return self._request("GET", f"/results/{job_id}/issue-prompt")

    def get_pr_prompt(self, job_id: str) -> dict[str, Any]:
        """Get PR/MR creation prompt for a job. GET /results/{job_id}/pr-prompt"""
        return self._request("GET", f"/results/{job_id}/pr-prompt")

    def preview_github_issue(
        self,
        job_id: str,
        test_name: str,
        child_job_name: str = "",
        child_build_number: int = 0,
        include_links: bool = False,
        ai_provider: str = "",
        ai_model: str = "",
        github_repo_url: str = "",
        issue_prompt: str = "",
    ) -> dict[str, Any]:
        """Preview a GitHub issue. POST /results/{job_id}/preview-github-issue"""
        body = self._build_tracker_body(
            test_name,
            child_job_name,
            child_build_number,
            include_links=include_links,
            ai_provider=ai_provider,
            ai_model=ai_model,
            github_repo_url=github_repo_url,
            include_gitlab=False,
            include_jira=False,
            issue_prompt=issue_prompt,
        )
        return self._request(
            "POST", f"/results/{job_id}/preview-github-issue", json=body
        )

    def preview_gitlab_issue(
        self,
        job_id: str,
        test_name: str,
        *,
        child_job_name: str = "",
        child_build_number: int = 0,
        include_links: bool = False,
        ai_provider: str = "",
        ai_model: str = "",
        gitlab_repo_url: str = "",
        issue_prompt: str = "",
    ) -> dict[str, Any]:
        """Preview a GitLab issue. POST /results/{job_id}/preview-gitlab-issue"""
        body = self._build_tracker_body(
            test_name,
            child_job_name,
            child_build_number,
            include_links=include_links,
            ai_provider=ai_provider,
            ai_model=ai_model,
            gitlab_repo_url=gitlab_repo_url,
            include_github=False,
            include_jira=False,
            issue_prompt=issue_prompt,
        )
        return self._request(
            "POST", f"/results/{job_id}/preview-gitlab-issue", json=body
        )

    def preview_jira_bug(
        self,
        job_id: str,
        test_name: str,
        child_job_name: str = "",
        child_build_number: int = 0,
        include_links: bool = False,
        ai_provider: str = "",
        ai_model: str = "",
        jira_project_key: str = "",
        jira_security_level: str = "",
        issue_prompt: str = "",
    ) -> dict[str, Any]:
        """Preview a Jira bug. POST /results/{job_id}/preview-jira-bug"""
        body = self._build_tracker_body(
            test_name,
            child_job_name,
            child_build_number,
            include_links=include_links,
            ai_provider=ai_provider,
            ai_model=ai_model,
            jira_project_key=jira_project_key,
            jira_security_level=jira_security_level,
            include_github=False,
            include_gitlab=False,
            issue_prompt=issue_prompt,
        )
        return self._request("POST", f"/results/{job_id}/preview-jira-bug", json=body)

    def create_github_issue(
        self,
        job_id: str,
        test_name: str,
        title: str,
        body: str,
        child_job_name: str = "",
        child_build_number: int = 0,
        github_repo_url: str = "",
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a GitHub issue. POST /results/{job_id}/create-github-issue"""
        payload = self._build_tracker_body(
            test_name,
            child_job_name,
            child_build_number,
            title=title,
            body_text=body,
            github_repo_url=github_repo_url,
            include_gitlab=False,
            include_jira=False,
            attachments=attachments,
        )
        return self._request(
            "POST",
            f"/results/{job_id}/create-github-issue",
            json=payload,
            accept_statuses=(201,),
            timeout=self._attachment_request_timeout(attachments),
            may_have_filed_issue=bool(attachments),
        )

    def create_gitlab_issue(
        self,
        job_id: str,
        test_name: str,
        title: str,
        body: str,
        *,
        child_job_name: str = "",
        child_build_number: int = 0,
        gitlab_repo_url: str = "",
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a GitLab issue. POST /results/{job_id}/create-gitlab-issue"""
        payload = self._build_tracker_body(
            test_name,
            child_job_name,
            child_build_number,
            title=title,
            body_text=body,
            gitlab_repo_url=gitlab_repo_url,
            include_github=False,
            include_jira=False,
            attachments=attachments,
        )
        return self._request(
            "POST",
            f"/results/{job_id}/create-gitlab-issue",
            json=payload,
            accept_statuses=(201,),
            timeout=self._attachment_request_timeout(attachments),
            may_have_filed_issue=bool(attachments),
        )

    def create_jira_bug(
        self,
        job_id: str,
        test_name: str,
        title: str,
        body: str,
        child_job_name: str = "",
        child_build_number: int = 0,
        jira_project_key: str = "",
        jira_security_level: str = "",
        jira_issue_type: str = "Bug",
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a Jira bug. POST /results/{job_id}/create-jira-bug"""
        payload = self._build_tracker_body(
            test_name,
            child_job_name,
            child_build_number,
            title=title,
            body_text=body,
            jira_project_key=jira_project_key,
            jira_security_level=jira_security_level,
            include_github=False,
            include_gitlab=False,
            attachments=attachments,
        )
        if jira_issue_type and jira_issue_type != "Bug":
            payload["jira_issue_type"] = jira_issue_type
        return self._request(
            "POST",
            f"/results/{job_id}/create-jira-bug",
            json=payload,
            accept_statuses=(201,),
            timeout=self._attachment_request_timeout(attachments),
            may_have_filed_issue=bool(attachments),
        )

    @staticmethod
    def _build_chat_issue_body(
        target: str,
        title: str,
        body: str,
        *,
        repo: str = "",
        job_id: str = "",
        jira_project_key: str = "",
        jira_security_level: str = "",
        jira_issue_type: str = "Bug",
        confirmation_id: str = "",
        confirmation_code: str = "",
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Build the request body shared by direct chat-issue propose and create."""
        payload: dict[str, Any] = {"target": target, "title": title, "body": body}
        if confirmation_id or confirmation_code:
            payload["confirmation_id"] = confirmation_id
            payload["confirmation_code"] = confirmation_code
        if repo:
            payload["repo"] = repo
        if job_id:
            payload["job_id"] = job_id
        if jira_project_key:
            payload["jira_project_key"] = jira_project_key
        if jira_security_level:
            payload["jira_security_level"] = jira_security_level
        if jira_issue_type and jira_issue_type != "Bug":
            payload["jira_issue_type"] = jira_issue_type
        if attachments:
            payload["attachments"] = _encode_attachments(attachments)
        return payload

    def propose_chat_issue(
        self,
        target: str,
        title: str,
        body: str,
        repo: str = "",
        job_id: str = "",
        jira_project_key: str = "",
        jira_security_level: str = "",
        jira_issue_type: str = "Bug",
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Draft an issue (github, gitlab, or jira) from chat text. POST /api/chat-issue/propose

        Files nothing: the reply carries the ``confirmation_id`` and
        ``confirmation_code`` that ``create_chat_issue`` needs, plus the exact
        title and body it would file. Drafts are single-use and expire, so
        propose again after any edit.

        The destination (``repo``, ``job_id``, the Jira overrides) and any
        ordered attachment manifest are bound into the draft, so
        ``create_chat_issue`` must be given the identical arguments and files.
        """
        payload = self._build_chat_issue_body(
            target,
            title,
            body,
            repo=repo,
            job_id=job_id,
            jira_project_key=jira_project_key,
            jira_security_level=jira_security_level,
            jira_issue_type=jira_issue_type,
            attachments=attachments,
        )
        return self._request(
            "POST",
            "/api/chat-issue/propose",
            json=payload,
            accept_statuses=(201,),
            timeout=self._attachment_request_timeout(attachments),
        )

    def create_chat_issue(
        self,
        target: str,
        title: str,
        body: str,
        confirmation_id: str,
        confirmation_code: str,
        repo: str = "",
        job_id: str = "",
        jira_project_key: str = "",
        jira_security_level: str = "",
        jira_issue_type: str = "Bug",
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create an issue (github, gitlab, or jira) from chat text. POST /api/chat-issue

        No token parameter on purpose: the server files the issue with the
        credentials saved in the caller's account, and a deployment token is
        never a fallback. ``confirmation_id`` and ``confirmation_code`` must
        come from ``propose_chat_issue`` for the same title, body, destination
        and unchanged attachment bytes — a code the user did not read in the
        preview files nothing.
        """
        payload = self._build_chat_issue_body(
            target,
            title,
            body,
            repo=repo,
            job_id=job_id,
            jira_project_key=jira_project_key,
            jira_security_level=jira_security_level,
            jira_issue_type=jira_issue_type,
            confirmation_id=confirmation_id,
            confirmation_code=confirmation_code,
            attachments=attachments,
        )
        return self._request(
            "POST",
            "/api/chat-issue",
            json=payload,
            accept_statuses=(201,),
            timeout=self._attachment_request_timeout(attachments),
            may_have_filed_issue=bool(attachments),
        )

    @staticmethod
    def _build_chat_pr_body(
        *,
        target: str,
        head_branch: str,
        title: str,
        body: str,
        repo: str = "",
        base_branch: str = "",
        commit_message: str = "",
        draft: bool | None = None,
        use_fork: bool | None = None,
        fork_repo: str = "",
        job_id: str = "",
        changes: list[dict[str, Any]] | None = None,
        confirmation_id: str = "",
        confirmation_code: str = "",
    ) -> dict[str, Any]:
        """Build the request body shared by chat-pr propose and create."""
        payload: dict[str, Any] = {
            "target": target,
            "head_branch": head_branch,
            "title": title,
            "body": body,
        }
        if changes is not None:
            payload["changes"] = changes
        if confirmation_id or confirmation_code:
            payload["confirmation_id"] = confirmation_id
            payload["confirmation_code"] = confirmation_code
        if repo:
            payload["repo"] = repo
        if base_branch:
            payload["base_branch"] = base_branch
        if commit_message:
            payload["commit_message"] = commit_message
        if draft is not None:
            payload["draft"] = draft
        if use_fork is not None:
            payload["use_fork"] = use_fork
        if fork_repo:
            payload["fork_repo_url"] = fork_repo
        if job_id:
            payload["job_id"] = job_id
        return payload

    def propose_chat_pr(
        self,
        *,
        target: str,
        head_branch: str,
        title: str,
        body: str,
        changes: list[dict[str, Any]],
        repo: str = "",
        base_branch: str = "",
        commit_message: str = "",
        draft: bool = True,
        use_fork: bool = False,
        fork_repo: str = "",
        job_id: str = "",
    ) -> dict[str, Any]:
        """Draft a GitHub PR or GitLab MR diff preview. POST /api/chat-pr/propose"""
        payload = self._build_chat_pr_body(
            target=target,
            head_branch=head_branch,
            title=title,
            body=body,
            changes=changes,
            repo=repo,
            base_branch=base_branch,
            commit_message=commit_message,
            draft=draft,
            use_fork=use_fork,
            fork_repo=fork_repo,
            job_id=job_id,
        )
        return self._request(
            "POST",
            "/api/chat-pr/propose",
            json=payload,
            accept_statuses=(201,),
        )

    def get_chat_pr_draft(self, confirmation_id: str) -> dict[str, Any]:
        """Fetch an owned PR/MR draft preview. GET /api/chat-pr/drafts/{confirmation_id}"""
        return self._request(
            "GET",
            f"/api/chat-pr/drafts/{quote(confirmation_id, safe='')}",
        )

    def create_chat_pr(
        self,
        *,
        target: str,
        head_branch: str,
        title: str,
        body: str,
        confirmation_id: str,
        confirmation_code: str,
        repo: str = "",
        base_branch: str = "",
        commit_message: str = "",
        draft: bool | None = None,
        use_fork: bool | None = None,
        fork_repo: str = "",
        job_id: str = "",
    ) -> dict[str, Any]:
        """Create a confirmed GitHub PR or GitLab MR. POST /api/chat-pr"""
        payload = self._build_chat_pr_body(
            target=target,
            head_branch=head_branch,
            title=title,
            body=body,
            confirmation_id=confirmation_id,
            confirmation_code=confirmation_code,
            repo=repo,
            base_branch=base_branch,
            commit_message=commit_message,
            draft=draft,
            use_fork=use_fork,
            fork_repo=fork_repo,
            job_id=job_id,
        )
        return self._request(
            "POST",
            "/api/chat-pr",
            json=payload,
            accept_statuses=(201,),
        )

    def feedback_create(
        self,
        title: str,
        body: str,
        labels: list[str] | None = None,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a feedback GitHub issue. POST /api/feedback/create

        Direct text carries no preview token, so the server attributes it with
        ``ai_used=False``; an unmodified preview body retains its signed
        provenance comment. Uses the caller's saved GitHub credential.
        """
        payload: dict[str, Any] = {
            "title": title,
            "body": body,
            "labels": list(labels) if labels else [],
        }
        if attachments:
            payload["attachments"] = _encode_attachments(attachments)
        return self._request(
            "POST",
            "/api/feedback/create",
            json=payload,
            accept_statuses=(201,),
            timeout=self._attachment_request_timeout(attachments),
            may_have_filed_issue=bool(attachments),
        )

    def download_issue_attachment(self, attachment_id: str, output: str) -> int:
        """Stream an authorised attachment atomically to *output*, or ``-`` for binary stdout."""
        stripped_id = attachment_id.strip()
        if not stripped_id:
            raise RootCozError(detail="Attachment ID must not be empty")
        written = self._stream_to_file(
            f"/api/issue-attachments/{quote(stripped_id, safe='')}", output
        )
        logger.debug(
            "Downloaded issue attachment %s (%d bytes)",
            sanitize_terminal_text(stripped_id),
            written,
        )
        return written

    def delete_issue_attachment(self, attachment_id: str) -> dict[str, Any]:
        """Delete an issue attachment (uploader or admin) to free quota. DELETE /api/issue-attachments/{id}"""
        stripped_id = attachment_id.strip()
        if not stripped_id:
            raise RootCozError(detail="Attachment ID must not be empty")
        return self._request(
            "DELETE", f"/api/issue-attachments/{quote(stripped_id, safe='')}"
        )

    # -- User Tokens ----------------------------------------------------------

    def get_user_tokens(self) -> dict[str, Any]:
        """Get saved user tokens. GET /api/user/tokens"""
        return self._request("GET", "/api/user/tokens")

    def save_user_tokens(
        self,
        github_token: str = "",
        jira_email: str = "",
        jira_token: str = "",
        jira_sa_token: str | None = None,
        gitlab_token: str | None = None,
    ) -> dict[str, Any]:
        """Save user tokens. PUT /api/user/tokens

        ``jira_sa_token`` and ``gitlab_token`` use ``None`` as the omission
        sentinel so callers can explicitly clear the stored token with an
        empty string — the API preserves omitted fields and clears empty ones.
        """
        body: dict[str, Any] = {}
        if github_token:
            body["github_token"] = github_token
        if jira_email:
            body["jira_email"] = jira_email
        if jira_token:
            body["jira_token"] = jira_token
        if jira_sa_token is not None:
            body["jira_sa_token"] = jira_sa_token
        if gitlab_token is not None:
            body["gitlab_token"] = gitlab_token
        return self._request("PUT", "/api/user/tokens", json=body)

    def test_user_token(self, integration: str) -> dict[str, Any]:
        """Test a token saved in your account (github, gitlab, jira).

        POST /api/user/tokens/test/{integration} — always HTTP 200 with
        ``{ok, message, details?}``; it tests the SAVED credential only.
        """
        return self._request("POST", f"/api/user/tokens/test/{integration}")

    # -- Token Validation -----------------------------------------------------

    def validate_token(
        self,
        token_type: str,
        token: str,
        email: str = "",
    ) -> dict[str, Any]:
        """Validate a GitHub, GitLab, or Jira token. POST /api/validate-token"""
        body: dict[str, Any] = {"token_type": token_type, "token": token}
        if email:
            body["email"] = email
        return self._request("POST", "/api/validate-token", json=body)

    # -- Report Portal --------------------------------------------------------

    def push_reportportal(
        self,
        job_id: str,
        *,
        child_job_name: str | None = None,
        child_build_number: int | None = None,
    ) -> dict[str, Any]:
        """Push classifications to Report Portal. POST /results/{job_id}/push-reportportal"""
        params: dict[str, str | int] = {}
        if child_job_name is not None:
            params["child_job_name"] = child_job_name
        if child_build_number is not None:
            params["child_build_number"] = child_build_number
        return self._request(
            "POST",
            f"/results/{job_id}/push-reportportal",
            params=params,
            preserve_empty_params=True,
        )

    def push_to_exporter(
        self,
        job_id: str,
        plugin_name: str,
        *,
        child_job_name: str | None = None,
        child_build_number: int | None = None,
        waiver_comment: str | None = None,
        testcase: str | Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Push results to an exporter plugin. POST /results/{job_id}/push/{plugin_name}

        Args:
            job_id: The rootcoz analysis job ID.
            plugin_name: Exporter plugin name (e.g. 'reportportal', 'greenwave').
            child_job_name: Optional child job name for scoped push.
            child_build_number: Optional child build number for scoped push.
            waiver_comment: Optional additional WaiverDB comment. When
                non-empty, appended on a new line after the admin-generated
                waiver comment rendered from ``GREENWAVE_DEFAULT_WAIVER_COMMENT``;
                when omitted (``None``) or blank (``""``), sends only the
                admin-generated waiver comment.
            testcase: Optional subset of gating testcase name(s) from the job's
                waiver metadata to waive in WaiverDB (repeatable). Omit to waive
                all testcases configured on the job.
        """
        params: dict[str, str | int | list[str]] = {}
        if child_job_name is not None:
            params["child_job_name"] = child_job_name
        if child_build_number is not None:
            params["child_build_number"] = child_build_number
        if waiver_comment is not None:
            params["waiver_comment"] = waiver_comment.strip()
        if testcase is not None:
            if isinstance(testcase, str):
                params["testcase"] = testcase.strip()
            else:
                stripped = [tc.strip() for tc in testcase]
                params["testcase"] = stripped if stripped else ""
        return self._request(
            "POST",
            f"/results/{job_id}/push/{plugin_name}",
            params=params,
            preserve_empty_params=True,
        )

    def list_exporters(self) -> list[dict[str, Any]]:
        """List available exporter plugins. GET /api/exporters"""
        return self._request("GET", "/api/exporters")

    # -- Capabilities ---------------------------------------------------------

    def capabilities(self) -> dict[str, Any]:
        """Get server-level automation capabilities (GitHub issues, Jira bugs). GET /api/capabilities"""
        return self._request("GET", "/api/capabilities")

    # -- Releases ---------------------------------------------------------------

    def get_latest_release(self) -> dict[str, Any]:
        """Latest GitHub release with server version context. GET /api/releases/latest"""
        return self._request("GET", "/api/releases/latest")

    # -- Jira Projects --------------------------------------------------------

    def jira_projects(
        self,
        query: str = "",
    ) -> list[dict[str, Any]]:
        """List Jira projects. POST /api/jira-projects"""
        body: dict[str, Any] = {}
        if query:
            body["query"] = query
        return self._request("POST", "/api/jira-projects", json=body)

    def jira_security_levels(
        self,
        project_key: str,
    ) -> list[dict[str, Any]]:
        """List security levels for a Jira project. POST /api/jira-security-levels"""
        body: dict[str, Any] = {"project_key": project_key}
        return self._request("POST", "/api/jira-security-levels", json=body)

    # -- Token Usage ----------------------------------------------------------

    @staticmethod
    def _build_token_usage_params(
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        ai_provider: str | None = None,
        ai_model: str | None = None,
        call_type: str | None = None,
        group_by: str | None = None,
        credential_source: str | None = None,
        username: str | None = None,
        search: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if start_date:
            params["start_date"] = start_date
        if end_date:
            params["end_date"] = end_date
        if ai_provider:
            params["ai_provider"] = ai_provider
        if ai_model:
            params["ai_model"] = ai_model
        if call_type:
            params["call_type"] = call_type
        if group_by:
            params["group_by"] = group_by
        if credential_source:
            params["credential_source"] = credential_source
        if username:
            params["username"] = username
        if search:
            params["search"] = search
        if limit is not None:
            params["limit"] = limit
        return params

    def get_token_usage(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        ai_provider: str | None = None,
        ai_model: str | None = None,
        call_type: str | None = None,
        group_by: str | None = None,
        credential_source: str | None = None,
        username: str | None = None,
        search: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Get aggregated token usage with filters. GET /api/admin/token-usage"""
        params = self._build_token_usage_params(
            start_date=start_date,
            end_date=end_date,
            ai_provider=ai_provider,
            ai_model=ai_model,
            call_type=call_type,
            group_by=group_by,
            credential_source=credential_source,
            username=username,
            search=search,
            limit=limit,
        )
        return self._request("GET", "/api/admin/token-usage", params=params)

    def get_token_usage_summary(
        self, credential_source: str | None = None
    ) -> dict[str, Any]:
        """Get token usage dashboard summary. GET /api/admin/token-usage/summary"""
        params = {"credential_source": credential_source} if credential_source else None
        return self._request("GET", "/api/admin/token-usage/summary", params=params)

    def get_token_usage_for_job(
        self,
        job_id: str,
        credential_source: str | None = None,
        username: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        """Get token usage for a specific job. GET /api/admin/token-usage/{job_id}"""
        params = self._build_token_usage_params(
            start_date=start_date,
            end_date=end_date,
            credential_source=credential_source,
            username=username,
            search=search,
        )
        return self._request(
            "GET", f"/api/admin/token-usage/{job_id}", params=params or None
        )

    def get_user_token_usage(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        ai_provider: str | None = None,
        ai_model: str | None = None,
        call_type: str | None = None,
        search: str | None = None,
        group_by: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Get caller's own non-server token usage. GET /api/user/token-usage"""
        params = self._build_token_usage_params(
            start_date=start_date,
            end_date=end_date,
            ai_provider=ai_provider,
            ai_model=ai_model,
            call_type=call_type,
            search=search,
            group_by=group_by,
            limit=limit,
        )
        return self._request("GET", "/api/user/token-usage", params=params)

    def get_user_token_usage_for_job(
        self,
        job_id: str,
        start_date: str | None = None,
        end_date: str | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        """Get caller's own non-server token usage for a job. GET /api/user/token-usage/{job_id}"""
        params = self._build_token_usage_params(
            start_date=start_date,
            end_date=end_date,
            search=search,
        )
        return self._request(
            "GET", f"/api/user/token-usage/{job_id}", params=params or None
        )

    # -- Users ----------------------------------------------------------------

    def get_mentionable_users(self) -> dict[str, Any]:
        """Get list of mentionable usernames. GET /api/users/mentionable"""
        return self._request("GET", "/api/users/mentionable")

    def get_mentions(
        self, limit: int = 50, offset: int = 0, unread_only: bool = False
    ) -> dict[str, Any]:
        """Get comments that mention the current user. GET /api/users/mentions"""
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if unread_only:
            params["unread_only"] = "true"
        return self._request("GET", "/api/users/mentions", params=params)

    def mark_mentions_read(self, comment_ids: list[int]) -> dict[str, Any]:
        """Mark specific mentions as read. POST /api/users/mentions/read"""
        return self._request(
            "POST", "/api/users/mentions/read", json={"comment_ids": comment_ids}
        )

    def mark_all_mentions_read(self) -> dict[str, Any]:
        """Mark all mentions as read. POST /api/users/mentions/read-all"""
        return self._request("POST", "/api/users/mentions/read-all")

    # -- AI Models ------------------------------------------------------------

    def list_ai_models(self, provider: str = "") -> dict[str, Any]:
        """List available AI models. GET /api/ai-models"""
        params: dict[str, Any] = {}
        if provider:
            params["provider"] = provider
        return self._request("GET", "/api/ai-models", params=params)

    def refresh_ai_models(self) -> dict[str, Any]:
        """Refresh AI models from sidecar. POST /api/admin/ai-models/refresh"""
        return self._request("POST", "/api/admin/ai-models/refresh")

    def get_default_server_settings(self) -> dict[str, Any]:
        """Get non-sensitive server settings. GET /api/default-server-settings"""
        return self._request("GET", "/api/default-server-settings")

    # -- Filter facets ---------------------------------------------------------

    def get_filter_facets(self) -> dict[str, Any]:
        """Get admin-defined tag facets with per-option counts. GET /api/filters/facets"""
        return self._request("GET", "/api/filters/facets")

    def admin_set_tag_facets(self, facets: list[dict[str, Any]]) -> dict[str, Any]:
        """Set admin-defined tag facets. PUT /api/admin/settings (tag_facets)"""
        return self.admin_set_setting(
            "tag_facets", json.dumps(facets, separators=(",", ":"))
        )

    def admin_reset_tag_facets(self) -> dict[str, Any]:
        """Reset tag_facets DB override to env/default. DELETE /api/admin/settings/tag_facets"""
        return self.admin_reset_setting("tag_facets")

    # -- Filter presets --------------------------------------------------------

    def list_filter_presets(self, page: str) -> list[dict[str, Any]]:
        """List personal + server filter presets for a page.

        GET /api/user/filter-presets?page={page}
        """
        return self._request("GET", "/api/user/filter-presets", params={"page": page})

    def create_filter_preset(
        self,
        name: str,
        page: str,
        filters: dict[str, Any],
        scope: str = "user",
    ) -> dict[str, Any]:
        """Save a filter combination as a named preset.

        POST /api/user/filter-presets (scope="server" requires operator+)
        """
        return self._request(
            "POST",
            "/api/user/filter-presets",
            json={"name": name, "page": page, "scope": scope, "filters": filters},
            accept_statuses=(200, 201),
        )

    def update_filter_preset(
        self,
        preset_id: int,
        name: str | None = None,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Rename and/or replace the filters of a preset.

        PUT /api/user/filter-presets/{preset_id}
        """
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if filters is not None:
            body["filters"] = filters
        return self._request("PUT", f"/api/user/filter-presets/{preset_id}", json=body)

    def delete_filter_preset(self, preset_id: int) -> Any:
        """Delete a filter preset (own personal or server).

        DELETE /api/user/filter-presets/{preset_id}
        """
        return self._request(
            "DELETE",
            f"/api/user/filter-presets/{preset_id}",
            accept_statuses=(200, 204),
        )

    # -- Classification Override ----------------------------------------------

    def override_classification(
        self,
        job_id: str,
        test_name: str,
        classification: str,
        child_job_name: str = "",
        child_build_number: int = 0,
    ) -> dict[str, Any]:
        """Override classification. PUT /results/{job_id}/override-classification"""
        payload = self._with_child_scope(
            {"test_name": test_name, "classification": classification},
            child_job_name,
            child_build_number,
        )
        return self._request(
            "PUT", f"/results/{job_id}/override-classification", json=payload
        )

    def override_pattern(
        self,
        job_id: str,
        test_name: str,
        pattern: str,
        child_job_name: str = "",
        child_build_number: int = 0,
    ) -> dict[str, Any]:
        """Override pattern. PUT /results/{job_id}/override-pattern"""
        payload = self._with_child_scope(
            {"test_name": test_name, "pattern": pattern},
            child_job_name,
            child_build_number,
        )
        return self._request("PUT", f"/results/{job_id}/override-pattern", json=payload)

    # -- Job Metadata ---------------------------------------------------------

    def list_jobs_metadata(
        self,
        team: str = "",
        tier: str = "",
        version: str = "",
        labels: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List job metadata with optional filters. GET /api/jobs/metadata"""
        params: dict[str, Any] = {
            "team": team,
            "tier": tier,
            "version": version,
        }
        if labels:
            params["label"] = labels
        return self._request("GET", "/api/jobs/metadata", params=params)

    def get_job_metadata(self, job_name: str) -> dict[str, Any]:
        """Get metadata for a job. GET /api/jobs/{job_name}/metadata"""
        return self._request("GET", f"/api/jobs/{job_name}/metadata")

    def set_job_metadata(
        self,
        job_name: str,
        *,
        team: str = "",
        tier: str = "",
        version: str = "",
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        """Set metadata for a job. PUT /api/jobs/{job_name}/metadata"""
        body: dict[str, Any] = {}
        if team:
            body["team"] = team
        if tier:
            body["tier"] = tier
        if version:
            body["version"] = version
        if labels is not None:
            body["labels"] = labels
        return self._request("PUT", f"/api/jobs/{job_name}/metadata", json=body)

    def delete_job_metadata(self, job_name: str) -> dict[str, Any]:
        """Delete metadata for a job. DELETE /api/jobs/{job_name}/metadata"""
        return self._request("DELETE", f"/api/jobs/{job_name}/metadata")

    def bulk_set_metadata(self, items: list[dict[str, Any]]) -> dict[str, Any]:
        """Bulk import job metadata. PUT /api/jobs/metadata/bulk"""
        return self._request("PUT", "/api/jobs/metadata/bulk", json={"items": items})

    def list_metadata_rules(self) -> dict[str, Any]:
        """List configured metadata rules. GET /api/jobs/metadata/rules"""
        return self._request("GET", "/api/jobs/metadata/rules")

    def preview_metadata_rules(self, job_name: str) -> dict[str, Any]:
        """Preview metadata rule match for a job name. POST /api/jobs/metadata/rules/preview"""
        return self._request(
            "POST", "/api/jobs/metadata/rules/preview", json={"job_name": job_name}
        )

    def get_filter_metadata_options(self) -> dict[str, list[str]]:
        """List distinct filter metadata options across analyses and jobs. GET /api/filters/metadata-options"""
        return self._request("GET", "/api/filters/metadata-options")

    # -- Failures ------------------------------------------------------------

    def get_failure(self, failure_uuid: str) -> dict[str, Any]:
        """Look up a failure by UUID. GET /api/failures/{failure_uuid}"""
        return self._request("GET", f"/api/failures/{failure_uuid}")

    def re_analyze_failure(self, failure_uuid: str) -> dict[str, Any]:
        """Re-analyze a single failure by UUID. POST /api/failures/{failure_uuid}/re-analyze"""
        return self._request(
            "POST",
            f"/api/failures/{failure_uuid}/re-analyze",
            json={},
            accept_statuses=(202,),
        )

    # -- Comment Intent -------------------------------------------------------

    def analyze_comment_intent(
        self,
        comment: str,
        *,
        job_id: str = "",
        ai_provider: str = "",
        ai_model: str = "",
    ) -> dict[str, Any]:
        """Analyze whether a comment suggests a failure is reviewed. POST /api/analyze-comment-intent"""
        payload: dict[str, Any] = {"comment": comment}
        if job_id:
            payload["job_id"] = job_id
        if ai_provider:
            payload["ai_provider"] = ai_provider
        if ai_model:
            payload["ai_model"] = ai_model
        return self._request("POST", "/api/analyze-comment-intent", json=payload)

    # -- Chat -----------------------------------------------------------------

    def init_chat(
        self,
        job_id: str,
        ai_provider: str,
        ai_model: str,
        *,
        thinking_level: str = "",
    ) -> dict[str, Any]:
        """Start preparing a chat; the response is a 202 until the session exists."""
        body: dict[str, Any] = {"ai_provider": ai_provider, "ai_model": ai_model}
        if thinking_level:
            body["thinking_level"] = thinking_level
        return self._request(
            "POST",
            f"/api/chat/{job_id}/init",
            json=body,
            accept_statuses=(202,),
        )

    def get_chat_history(
        self, job_id: str, limit: int = 200, offset: int = 0
    ) -> dict[str, Any]:
        """Get chat history for a job. GET /api/chat/{job_id}"""
        params: dict[str, Any] = {"limit": limit}
        if offset:
            params["offset"] = offset
        return self._request("GET", f"/api/chat/{job_id}", params=params)

    def send_chat_message(
        self,
        job_id: str,
        message: str,
        ai_provider: str = "",
        ai_model: str = "",
        thinking_level: str = "",
    ) -> dict[str, Any]:
        """Send a chat message and queue AI processing. POST /api/chat/{job_id}"""
        body: dict[str, Any] = {"message": message}
        if ai_provider:
            body["ai_provider"] = ai_provider
        if ai_model:
            body["ai_model"] = ai_model
        if thinking_level:
            body["thinking_level"] = thinking_level
        return self._request(
            "POST", f"/api/chat/{job_id}", json=body, accept_statuses=(202,)
        )

    def clear_chat(self, job_id: str) -> dict[str, Any]:
        """Conditionally clear the session observed by GET history."""
        version = self.get_chat_history(job_id)["active_session_version"]
        return self._request(
            "DELETE", f"/api/chat/{job_id}", headers={"If-Match": version}
        )

    def abort_chat(self, job_id: str) -> dict[str, Any]:
        """Abort the currently processing chat message. POST /api/chat/{job_id}/abort"""
        return self._request("POST", f"/api/chat/{job_id}/abort")

    def close_chat(self, job_id: str) -> dict[str, Any]:
        """Signal that the user left the chat page. POST /api/chat/{job_id}/close"""
        return self._request("POST", f"/api/chat/{job_id}/close")

    # -- Admin Chat --------------------------------------------------------

    def init_admin_chat(
        self,
        ai_provider: str,
        ai_model: str,
        *,
        thinking_level: str = "",
    ) -> dict[str, Any]:
        """Start admin chat with an explicit provider/model."""
        body: dict[str, Any] = {"ai_provider": ai_provider, "ai_model": ai_model}
        if thinking_level:
            body["thinking_level"] = thinking_level
        return self._request(
            "POST",
            "/api/admin/chat/init",
            json=body,
        )

    def get_admin_chat_history(
        self, limit: int = 200, offset: int = 0
    ) -> dict[str, Any]:
        """Get admin chat history. GET /api/admin/chat"""
        params: dict[str, Any] = {"limit": limit}
        if offset:
            params["offset"] = offset
        return self._request("GET", "/api/admin/chat", params=params)

    def send_admin_chat_message(
        self,
        message: str,
        ai_provider: str = "",
        ai_model: str = "",
        thinking_level: str = "",
    ) -> dict[str, Any]:
        """Send admin chat message. POST /api/admin/chat"""
        body: dict[str, Any] = {"message": message}
        if ai_provider:
            body["ai_provider"] = ai_provider
        if ai_model:
            body["ai_model"] = ai_model
        if thinking_level:
            body["thinking_level"] = thinking_level
        return self._request(
            "POST", "/api/admin/chat", json=body, accept_statuses=(202,)
        )

    def clear_admin_chat(self) -> dict[str, Any]:
        """Conditionally clear the admin session observed by GET history."""
        version = self.get_admin_chat_history()["active_session_version"]
        return self._request("DELETE", "/api/admin/chat", headers={"If-Match": version})

    def abort_admin_chat(self) -> dict[str, Any]:
        """Abort admin chat. POST /api/admin/chat/abort"""
        return self._request("POST", "/api/admin/chat/abort")

    def close_admin_chat(self) -> dict[str, Any]:
        """Signal user left admin chat page. POST /api/admin/chat/close"""
        return self._request("POST", "/api/admin/chat/close")

    def save_admin_chat_artifact(
        self, html_content: str, filename: str
    ) -> dict[str, Any]:
        """Save an HTML report artifact. POST /api/admin-chat/artifacts"""
        return self._request(
            "POST",
            "/api/admin-chat/artifacts",
            json={"html_content": html_content, "filename": filename},
        )

    def download_admin_chat_artifact(self, artifact_id: str) -> bytes:
        """Download an admin chat artifact. GET /api/admin-chat/artifacts/{id}

        Returns the raw HTML content as bytes.
        """
        path = f"/api/admin-chat/artifacts/{artifact_id}"
        try:
            response = self._client.request("GET", path)
        except httpx.TimeoutException as exc:
            raise RootCozError(
                status_code=0, detail=f"Request timed out: {exc}"
            ) from exc
        except httpx.RequestError as exc:
            raise RootCozError(
                status_code=0,
                detail=f"Cannot connect to {self.server_url}: {exc}",
            ) from exc

        if response.status_code != 200:
            detail = ""
            try:
                body = response.json()
                detail = body.get("detail", str(body))
            except ValueError, KeyError:
                detail = response.text
            raise RootCozError(status_code=response.status_code, detail=detail)
        return response.content

    # -- Admin Support Chat (#752) ----------------------------------------

    def get_support_chat_config(self) -> dict[str, Any]:
        """Get Support Chat configuration. GET /api/admin/support-chat/config"""
        return self._request("GET", "/api/admin/support-chat/config")

    def init_support_chat(self) -> dict[str, Any]:
        """Initialize Support Chat session. POST /api/admin/support-chat/init"""
        return self._request("POST", "/api/admin/support-chat/init")

    def get_support_chat_history(
        self, limit: int = 200, offset: int = 0
    ) -> dict[str, Any]:
        """Get Support Chat history and proposals. GET /api/admin/support-chat"""
        params: dict[str, Any] = {"limit": limit}
        if offset:
            params["offset"] = offset
        return self._request("GET", "/api/admin/support-chat", params=params)

    def send_support_chat_message(self, message: str) -> dict[str, Any]:
        """Queue a Support Chat message. POST /api/admin/support-chat"""
        return self._request(
            "POST",
            "/api/admin/support-chat",
            json={"message": message},
            accept_statuses=(202,),
        )

    def abort_support_chat(self) -> dict[str, Any]:
        """Abort the active Support Chat turn. POST /api/admin/support-chat/abort"""
        return self._request("POST", "/api/admin/support-chat/abort")

    def clear_support_chat(self) -> dict[str, Any]:
        """Conditionally clear Support Chat history and proposals."""
        version = self.get_support_chat_history()["active_session_version"]
        return self._request(
            "DELETE",
            "/api/admin/support-chat",
            headers={"If-Match": version},
        )

    def list_support_chat_proposals(self, session_version: str = "") -> dict[str, Any]:
        """List Support Chat proposals. GET /api/admin/support-chat/proposals"""
        params: dict[str, Any] = {}
        if session_version:
            params["session_version"] = session_version
        return self._request(
            "GET",
            "/api/admin/support-chat/proposals",
            params=params or None,
        )

    def apply_support_chat_proposal(self, proposal_id: str) -> dict[str, Any]:
        """Apply a pending Support Chat proposal. POST /api/admin/support-chat/proposals/{id}/apply"""
        return self._request(
            "POST",
            f"/api/admin/support-chat/proposals/{proposal_id}/apply",
        )

    def cancel_support_chat_proposal(self, proposal_id: str) -> dict[str, Any]:
        """Cancel a pending Support Chat proposal. POST /api/admin/support-chat/proposals/{id}/cancel"""
        return self._request(
            "POST",
            f"/api/admin/support-chat/proposals/{proposal_id}/cancel",
        )

    # -- Reports ----------------------------------------------------------

    def _build_report_params(
        self,
        team: str = "",
        tier: str = "",
        version: str = "",
        date_from: str = "",
        date_to: str = "",
        status: str = "",
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        review_status: str = "",
        submitted_by: list[str] | None = None,
        analysis_state: str = "",
        test_result: str = "",
        test_name: str = "",
        test_name_mode: str = "contains",
        limit: int = 0,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Build shared query params for reports endpoints (canonical dates)."""
        params: dict[str, Any] = {}
        if team:
            params["team"] = team
        if tier:
            params["tier"] = tier
        if version:
            params["version"] = version
        if date_from:
            params["date_from"] = date_from
        if date_to:
            params["date_to"] = date_to
        if submitted_by:
            params["submitted_by"] = submitted_by
        if analysis_state:
            params["analysis_state"] = analysis_state
        if test_result and test_result != "all":
            params["test_result"] = test_result
        if status:
            params["status"] = status
        if tags:
            params["tags"] = ",".join(tags)
        if exclude_tags:
            params["exclude_tags"] = ",".join(exclude_tags)
        if review_status:
            params["review_status"] = review_status
        if test_name:
            params["test_name"] = test_name
            if test_name_mode and test_name_mode != "contains":
                params["test_name_mode"] = test_name_mode
        if limit > 0:
            params["limit"] = limit
        if offset > 0:
            params["offset"] = offset
        return params

    def report_totals(
        self,
        team: str = "",
        tier: str = "",
        version: str = "",
        date_from: str = "",
        date_to: str = "",
        status: str = "",
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        review_status: str = "",
        submitted_by: list[str] | None = None,
        analysis_state: str = "",
        test_result: str = "",
        test_name: str = "",
        test_name_mode: str = "contains",
        limit: int = 0,
        offset: int = 0,
    ) -> dict[str, Any]:
        """GET /api/reports/totals"""
        params = self._build_report_params(
            team=team,
            tier=tier,
            version=version,
            date_from=date_from,
            date_to=date_to,
            status=status,
            tags=tags,
            exclude_tags=exclude_tags,
            review_status=review_status,
            submitted_by=submitted_by,
            analysis_state=analysis_state,
            test_result=test_result,
            test_name=test_name,
            test_name_mode=test_name_mode,
            limit=limit,
            offset=offset,
        )
        return self._request("GET", "/api/reports/totals", params=params)

    def report_classification_overrides(
        self,
        team: str = "",
        tier: str = "",
        version: str = "",
        date_from: str = "",
        date_to: str = "",
        status: str = "",
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        review_status: str = "",
        submitted_by: list[str] | None = None,
        analysis_state: str = "",
        test_result: str = "",
        test_name: str = "",
        test_name_mode: str = "contains",
        limit: int = 0,
        offset: int = 0,
    ) -> dict[str, Any]:
        """GET /api/reports/classification-overrides"""
        params = self._build_report_params(
            team=team,
            tier=tier,
            version=version,
            date_from=date_from,
            date_to=date_to,
            status=status,
            tags=tags,
            exclude_tags=exclude_tags,
            review_status=review_status,
            submitted_by=submitted_by,
            analysis_state=analysis_state,
            test_result=test_result,
            test_name=test_name,
            test_name_mode=test_name_mode,
            limit=limit,
            offset=offset,
        )
        return self._request(
            "GET", "/api/reports/classification-overrides", params=params
        )

    def report_issues_created(
        self,
        team: str = "",
        tier: str = "",
        version: str = "",
        date_from: str = "",
        date_to: str = "",
        status: str = "",
        tags: list[str] | None = None,
        exclude_tags: list[str] | None = None,
        review_status: str = "",
        submitted_by: list[str] | None = None,
        analysis_state: str = "",
        test_result: str = "",
        test_name: str = "",
        test_name_mode: str = "contains",
        limit: int = 0,
        offset: int = 0,
    ) -> dict[str, Any]:
        """GET /api/reports/issues-created"""
        params = self._build_report_params(
            team=team,
            tier=tier,
            version=version,
            date_from=date_from,
            date_to=date_to,
            status=status,
            tags=tags,
            exclude_tags=exclude_tags,
            review_status=review_status,
            submitted_by=submitted_by,
            analysis_state=analysis_state,
            test_result=test_result,
            test_name=test_name,
            test_name_mode=test_name_mode,
            limit=limit,
            offset=offset,
        )
        return self._request("GET", "/api/reports/issues-created", params=params)
