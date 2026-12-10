"""Shared utilities for rootcoz."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import jenkins
import requests.exceptions

from rootcoz.encryption import SENSITIVE_KEYS
from rootcoz.url_utils import mask_url_value, strip_nonprintable

#: Combined tuple of exception types that indicate a transient Jenkins
#: connectivity problem (network outage, DNS failure, timeout, etc.).
#: Used by the pre-flight check and analysis logic in
#: *sources/jenkins_source.py*.
#:
#: Note: ``jenkins.JenkinsException`` is intentionally excluded — it is
#: the base class for many non-transient errors (auth failures, 5xx,
#: malformed responses).  Only ``jenkins.TimeoutException`` (a subclass)
#: represents a true connectivity/timeout problem.
JENKINS_CONNECTIVITY_EXCEPTIONS: tuple[type[Exception], ...] = (
    OSError,
    TimeoutError,
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    jenkins.TimeoutException,
)


def is_jenkins_connectivity_error(exc: Exception) -> bool:
    """Return ``True`` if *exc* looks like a transient Jenkins connectivity error."""
    return isinstance(exc, JENKINS_CONNECTIVITY_EXCEPTIONS)


# Pattern for detecting field names that likely contain secrets,
# regardless of whether they appear in SENSITIVE_KEYS.
_GENERIC_SENSITIVE_RE = re.compile(r"(password|token|secret|key)", re.IGNORECASE)

# A terminal escape sequence: CSI (``ESC [ ... final``) and OSC
# (``ESC ] ... BEL|ST``). One definition, so every printable diagnostic in
# rootcoz drops exactly the same sequences.
_ANSI_SEQUENCE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))"
)


def single_line_diagnostic(text: str) -> str:
    """One printable line of remote-controlled text, for a log or a terminal.

    Strips ANSI CSI/OSC sequences, drops non-printable characters, and collapses
    every run of whitespace (including ``\\r\\n``, ``\\x85``, ``\\u2028`` and
    ``\\u2029``) into one space.
    """
    printable = "".join(
        ch
        for ch in _ANSI_SEQUENCE_RE.sub(" ", text)
        if ch.isprintable() or ch.isspace()
    )
    return " ".join(printable.split())


_MASK = "***"


def mask_sensitive_fields(data: Any, *, sanitize_text: bool = True) -> Any:
    """Return a deep copy of *data* with sensitive field values masked.

    Handles nested dicts and lists.  A field is considered sensitive when
    its key appears in :data:`~rootcoz.encryption.SENSITIVE_KEYS`
    or when the key contains ``password``, ``token``, ``secret``, or ``key``
    (case-insensitive).

    Non-dict/list values are returned unchanged, except that a string is
    stripped of non-printable characters and has the credentials of a
    URL-shaped value masked (#562).

    ``sanitize_text=False`` masks sensitive *keys* only and leaves every
    string value exactly as it is: a database row is data, and masking belongs
    to URL-valued fields, not to arbitrary cell text (#581 Qodo r3).
    """
    if isinstance(data, dict):
        masked: dict[str, Any] = {}
        for k, v in data.items():
            if isinstance(k, str) and is_sensitive_key(k) and v:
                masked[k] = _MASK
            else:
                masked[k] = mask_sensitive_fields(v, sanitize_text=sanitize_text)
        return masked
    if isinstance(data, list):
        return [
            mask_sensitive_fields(item, sanitize_text=sanitize_text) for item in data
        ]
    if isinstance(data, str) and sanitize_text:
        # Unconditional: ``mask_url_value`` leaves non-URL text alone, so a
        # scheme-less control-bearing value would otherwise reach a 422 body.
        return strip_nonprintable(mask_url_value(data))
    return data


def is_sensitive_key(key: str) -> bool:
    """Return True if *key* names a sensitive field."""
    return key in SENSITIVE_KEYS or bool(_GENERIC_SENSITIVE_RE.search(key))


def default_backup_filename(now: datetime | None = None) -> str:
    """Build the canonical UTC timestamped gzip archive filename."""
    ts = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"rootcoz-results-{ts}.db.gz"
