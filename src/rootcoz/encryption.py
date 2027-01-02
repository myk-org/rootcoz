"""Symmetric encryption for sensitive fields stored in the database.

Uses Fernet (AES-128-CBC + HMAC-SHA256) from the ``cryptography`` package.
The encryption key is derived from the ``ROOTCOZ_ENCRYPTION_KEY`` environment
variable.  When the variable is unset, a random key is auto-generated on
first use and persisted to ``~/.local/share/rootcoz/.encryption_key`` (or
``$XDG_DATA_HOME/rootcoz/.encryption_key``).  The key file is created with
mode 0600 so that only the owning user can read it.

Sensitive fields (passwords, tokens, emails) are encrypted before being
written to ``request_params`` in the database and decrypted when the params
are read back during job resumption.
"""

import base64
import hashlib
import os
import re
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from rootcoz import get_child_logger
from rootcoz.url_utils import mask_stored_url

logger = get_child_logger(__name__)

# Fields in ``request_params`` that contain secrets and must be encrypted.
SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "jenkins_password",
        "jenkins_user",
        "jira_api_token",
        "jira_pat",
        "jira_email",
        "jira_token",
        "jira_sa_token",
        "jira_oauth_client_secret",
        "jira_atst_token",
        # Pre-rename key: request_params stored before the
        # jira_oauth_access_token → jira_oauth_client_secret rename still
        # carry secrets under the old name and must stay encrypted/stripped.
        "jira_oauth_access_token",
        "github_token",
        "gitlab_token",
        "tests_repo_token",
        "reportportal_api_token",
        "datadog_api_key",
        "datadog_app_key",
        "greenwave_api_token",
        "greenwave_oidc_client_secret",
        "greenwave_basic_password",
    }
)

# Prefix prepended to every ciphertext so that ``decrypt_sensitive_fields``
# can distinguish already-encrypted values from legacy plaintext values.
_ENCRYPTED_PREFIX = "enc:"

# Length of the key produced by ``secrets.token_urlsafe(32)``.
_KEY_BYTES = 32
_FILE_KEY_LENGTH = len(secrets.token_urlsafe(_KEY_BYTES))
_FILE_KEY_RE = re.compile(rf"^[A-Za-z0-9_-]{{{_FILE_KEY_LENGTH}}}$")


def _derive_fernet_key(secret: str) -> bytes:
    """Derive a URL-safe 32-byte key suitable for Fernet from *secret*."""
    return base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())


def _read_key_file(key_file: Path) -> str:
    """Read and validate an encryption key from *key_file*.

    Raises:
        RuntimeError: If the file is empty, malformed, or has unexpected length.
    """
    key = key_file.read_text(encoding="utf-8").strip()
    if not _FILE_KEY_RE.fullmatch(key):
        raise RuntimeError(f"Encryption key file {key_file} is empty or corrupt")
    return key


def _read_key_file_when_ready(
    key_file: Path, retries: int = 20, delay_seconds: float = 0.05
) -> str:
    """Read an encryption key, retrying briefly for a racing writer to finish.

    Another process may have created the file but not yet written the key.
    We retry with short sleeps before treating the file as corrupt.
    """
    for attempt in range(retries):
        try:
            return _read_key_file(key_file)
        except RuntimeError:
            if attempt == retries - 1:
                raise
            time.sleep(delay_seconds)
    # Unreachable, but satisfies type checkers.
    raise RuntimeError(
        f"Encryption key file {key_file} is empty or corrupt"
    )  # pragma: no cover


def _ensure_private_key_file(key_file: Path) -> None:
    """Tighten permissions to 0600 if the file is group/world-readable."""
    if key_file.stat().st_mode & 0o077:
        key_file.chmod(0o600)


def _get_or_create_key_file() -> str:
    """Return a persistent random key from a local file, creating it on first use.

    The key file is stored at ``$XDG_DATA_HOME/rootcoz/.encryption_key``
    (defaults to ``~/.local/share/rootcoz/.encryption_key``) and is only
    readable by the owning user (mode 0600).
    """
    key_dir = (
        Path(os.environ.get("XDG_DATA_HOME", ""))
        if os.environ.get("XDG_DATA_HOME")
        else Path.home() / ".local" / "share"
    ) / "rootcoz"
    key_file = key_dir / ".encryption_key"
    if key_file.exists():
        _ensure_private_key_file(key_file)
        return _read_key_file_when_ready(key_file)
    key_dir.mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(_KEY_BYTES)
    # Use O_CREAT|O_EXCL for atomic exclusive creation to avoid TOCTOU races.
    # If another worker wins the race, os.open raises FileExistsError and we
    # fall back to reading the file they created.
    try:
        fd = os.open(str(key_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(key)
    except FileExistsError:
        _ensure_private_key_file(key_file)
        # Another worker created the file first — use their key.
        return _read_key_file_when_ready(key_file)
    return key


def _resolve_encryption_secret() -> str:
    """Return the raw encryption secret (env var or file-based fallback)."""
    return os.environ.get("ROOTCOZ_ENCRYPTION_KEY", "") or _get_or_create_key_file()


def get_hmac_secret() -> str:
    """Return the HMAC secret for API key hashing.

    Uses the same secret as Fernet at-rest encryption
    (``ROOTCOZ_ENCRYPTION_KEY`` or auto-generated file key).
    Rotating this secret invalidates all stored API key hashes.
    """
    return _resolve_encryption_secret()


def _get_fernet() -> Fernet:
    """Return a Fernet instance using the configured encryption key."""
    return Fernet(_derive_fernet_key(_resolve_encryption_secret()))


def _map_additional_repo_entries(
    repos: list[Any], transform: Callable[[dict[str, Any]], dict[str, Any]]
) -> list[Any]:
    """Apply *transform* to dict additional_repos entries, preserving non-dict items."""
    return [transform(entry) if isinstance(entry, dict) else entry for entry in repos]


def _encrypt_additional_repos_tokens(
    repos: list[Any], fernet: Fernet | None
) -> tuple[list[Any], Fernet | None]:
    """Encrypt token fields inside additional_repos entries."""

    def _encrypt_entry(entry: dict[str, Any]) -> dict[str, Any]:
        nonlocal fernet
        token_val = entry.get("token")
        if (
            isinstance(token_val, str)
            and token_val
            and not token_val.startswith(_ENCRYPTED_PREFIX)
        ):
            if fernet is None:
                fernet = _get_fernet()
            enc = fernet.encrypt(token_val.encode()).decode()
            return {**entry, "token": f"{_ENCRYPTED_PREFIX}{enc}"}
        return entry

    return _map_additional_repo_entries(repos, _encrypt_entry), fernet


def _decrypt_additional_repos_tokens(
    repos: list[Any], fernet: Fernet | None
) -> tuple[list[Any], Fernet | None]:
    """Decrypt token fields inside additional_repos entries."""

    def _decrypt_entry(entry: dict[str, Any]) -> dict[str, Any]:
        nonlocal fernet
        token_val = entry.get("token")
        if (
            isinstance(token_val, str)
            and token_val
            and token_val.startswith(_ENCRYPTED_PREFIX)
        ):
            if fernet is None:
                fernet = _get_fernet()
            ciphertext = token_val[len(_ENCRYPTED_PREFIX) :]
            try:
                decrypted = fernet.decrypt(ciphertext.encode()).decode()
                return {**entry, "token": decrypted}
            except InvalidToken:
                logger.warning(
                    "Failed to decrypt additional_repos token: encryption key may have changed."
                )
        return entry

    return _map_additional_repo_entries(repos, _decrypt_entry), fernet


def _response_repo_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """One ``additional_repos`` entry as an API reader may see it.

    The ``token`` field is dropped and the URL's credentials are masked: an
    ``@<token>`` can sit in the *path* (``repo@ghp_…``), where no userinfo
    stripper reaches it.
    """
    entry = {k: v for k, v in entry.items() if k != "token"}
    if isinstance(url := entry.get("url"), str):
        entry["url"] = mask_stored_url(url)
    return entry


def _strip_additional_repos_tokens(repos: list[Any]) -> list[Any]:
    """Remove token fields from additional_repos entries for API responses."""
    return _map_additional_repo_entries(repos, _response_repo_entry)


def encrypt_sensitive_fields(params: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of *params* with sensitive values encrypted.

    Only non-empty string values listed in :data:`SENSITIVE_KEYS` are
    encrypted.  Values are prefixed with ``enc:`` so that
    :func:`decrypt_sensitive_fields` can distinguish them from legacy
    plaintext values.

    Also encrypts ``token`` fields nested inside ``additional_repos`` entries.

    The Fernet instance is lazily initialised: when no sensitive field
    carries a non-empty string value, the key file is never touched.
    """
    result = dict(params)
    fernet: Fernet | None = None
    for key in SENSITIVE_KEYS:
        value = result.get(key)
        if isinstance(value, str) and value and not value.startswith(_ENCRYPTED_PREFIX):
            if fernet is None:
                fernet = _get_fernet()
            token = fernet.encrypt(value.encode()).decode()
            result[key] = f"{_ENCRYPTED_PREFIX}{token}"
    # Handle nested tokens in additional_repos
    additional_repos = result.get("additional_repos")
    if isinstance(additional_repos, list):
        result["additional_repos"], fernet = _encrypt_additional_repos_tokens(
            additional_repos, fernet
        )
    return result


# Fields stripped from ``request_params`` before returning data to API consumers.
# Derived from :data:`SENSITIVE_KEYS` to avoid duplicating the allowlist.
# Extend this set (via ``|``) if additional non-encrypted but private fields
# need to be redacted without triggering encryption overhead.
RESPONSE_REDACTED_KEYS: frozenset[str] = frozenset(SENSITIVE_KEYS)


def _mask_url_valued_params(params: dict[str, Any]) -> None:
    """Mask credentials inside every URL-valued ``request_params`` field.

    A stored URL can carry a credential in its authority (``user:pw@host``),
    its query (``?token=…``) or its *path* (``repo@ghp_…``) — the last one is
    what a stored ``tests_repo_url`` leak looked like (#581 A03). Masking
    happens on the echo only: what is stored, replayed and cloned is unchanged.
    ``mask_stored_url`` is the log maskers' helper for exactly this shape, so
    the response and the log can never disagree about what a token looks like.
    """
    for key, value in params.items():
        if key.endswith("_url") and isinstance(value, str):
            params[key] = mask_stored_url(value)


def _mask_progress_log(entries: Any) -> Any:
    """Mask the clone URL of each progress entry — it rides in the same payload.

    The stored URL keeps the token (a re-run may need it); only the echo is
    masked. Entries are copied, never mutated: the caller's parsed result is
    not ours to rewrite.
    """
    if not isinstance(entries, list):
        return entries
    return [
        {**entry, "url": mask_stored_url(entry["url"])}
        if isinstance(entry, dict) and isinstance(entry.get("url"), str)
        else entry
        for entry in entries
    ]


def strip_sensitive_from_response(result_data: dict[str, Any]) -> dict[str, Any]:
    """Remove sensitive fields from ``request_params`` before returning to API consumers.

    The encrypted values remain in the database for job resumption but are
    never exposed in HTTP responses. URL-valued fields keep their shape with
    the credentials masked, since the token can live in the path.

    Args:
        result_data: Parsed result dictionary (may contain ``request_params``).

    Returns:
        A shallow copy with redacted ``request_params``, or the original dict
        unchanged when ``request_params`` is absent.
    """
    if not result_data:
        return result_data
    has_params = "request_params" in result_data
    params_value = result_data.get("request_params")
    has_progress = "progress_log" in result_data
    # Nothing to mask: return the caller's dict itself, which callers rely on.
    if not has_progress and (not has_params or params_value is None):
        return result_data
    if not has_params and result_data.get("progress_log") is None:
        return result_data
    result = dict(result_data)
    # ``progress_log`` is an independent carrier: a caller can hand us a payload
    # that has it and no ``request_params`` (the two are written together by the
    # enqueue path, but that is an assumption, not a guarantee -- a partial or
    # legacy payload kept the token). Mask it before any early return.
    if "progress_log" in result:
        result["progress_log"] = _mask_progress_log(result["progress_log"])
    if "request_params" not in result:
        return result
    request_params = result.get("request_params")
    if request_params is None:
        return result
    if not isinstance(request_params, dict):
        result.pop("request_params", None)
        return result
    params = dict(request_params)
    for key in RESPONSE_REDACTED_KEYS:
        params.pop(key, None)
    _mask_url_valued_params(params)
    # Strip tokens from additional_repos entries
    additional_repos = params.get("additional_repos")
    if isinstance(additional_repos, list):
        params["additional_repos"] = _strip_additional_repos_tokens(additional_repos)
    result["request_params"] = params
    return result


def encrypt_value(value: str) -> str:
    """Encrypt a single string value. Returns prefixed ciphertext."""
    if not value:
        return ""
    fernet = _get_fernet()
    token = fernet.encrypt(value.encode()).decode()
    return f"{_ENCRYPTED_PREFIX}{token}"


def decrypt_value_or_none(value: str) -> str | None:
    """Decrypt a single value; ``None`` when the ciphertext is unreadable.

    Unlike :func:`decrypt_value` — which returns the original ciphertext on
    failure so callers can detect that a value was present — this never
    hands undecrypted bytes back: callers that must not pass a ciphertext
    downstream get an unambiguous ``None`` instead. Values without the
    encrypted prefix are legacy plaintext and pass through unchanged.
    """
    if not value or not value.startswith(_ENCRYPTED_PREFIX):
        return value or None
    try:
        return _get_fernet().decrypt(value[len(_ENCRYPTED_PREFIX) :].encode()).decode()
    except InvalidToken:
        logger.warning("Failed to decrypt value: encryption key may have changed.")
        return None


def decrypt_value_with_status(value: str) -> tuple[str, bool]:
    """Decrypt *value*, returning ``(plaintext, is_unreadable)``.

    Empty strings return ``("", False)``. Non-empty values that fail decryption
    return ``("", True)`` instead of exposing raw ciphertext.
    """
    if not value:
        return "", False
    try:
        decrypted = decrypt_value_or_none(value)
    except (RuntimeError, OSError, TypeError, UnicodeError, ValueError) as exc:
        logger.warning("Failed to decrypt value (%s)", type(exc).__name__)
        return "", True
    if decrypted is None:
        return "", True
    return decrypted, False


def decrypt_sealed_or_none(value: str) -> str | None:
    """Decrypt a value that MUST have been encrypted by rootcoz.

    :func:`decrypt_value_or_none` passes unprefixed values through as legacy
    plaintext, which is right for settings that predate encryption and wrong for
    anything using decryption as proof of authenticity — a sealed cookie, for
    example, where an attacker could otherwise hand back their own plaintext and
    have it accepted.

    Args:
        value: The stored value.

    Returns:
        The plaintext, or ``None`` when the value was not encrypted by us (or
        cannot be decrypted).
    """
    if not value or not value.startswith(_ENCRYPTED_PREFIX):
        return None
    return decrypt_value_or_none(value)


def decrypt_value(value: str) -> str:
    """Decrypt a single string value. Returns plaintext, or original value on failure."""
    decrypted = decrypt_value_or_none(value)
    return value if decrypted is None else decrypted


def decrypt_sensitive_fields(params: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of *params* with sensitive values decrypted.

    Values that do not carry the ``enc:`` prefix are assumed to be legacy
    plaintext and are returned as-is.  Decryption failures (e.g. key change)
    are logged and the raw ciphertext is preserved so the caller can still
    detect that a value was present.

    The Fernet instance is lazily initialised: when no encrypted value is
    present, the key file is never touched.
    """
    result = dict(params)
    fernet: Fernet | None = None
    for key in SENSITIVE_KEYS:
        value = result.get(key)
        if value and isinstance(value, str) and value.startswith(_ENCRYPTED_PREFIX):
            if fernet is None:
                fernet = _get_fernet()
            ciphertext = value[len(_ENCRYPTED_PREFIX) :]
            try:
                result[key] = fernet.decrypt(ciphertext.encode()).decode()
            except InvalidToken:
                logger.warning(
                    f"Failed to decrypt field '{key}': encryption key may have changed. "
                    "The encrypted value will be kept as-is."
                )
    # Handle nested tokens in additional_repos
    additional_repos = result.get("additional_repos")
    if isinstance(additional_repos, list):
        result["additional_repos"], fernet = _decrypt_additional_repos_tokens(
            additional_repos, fernet
        )
    return result
