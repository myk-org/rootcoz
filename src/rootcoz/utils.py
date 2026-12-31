"""Shared utilities for rootcoz."""

from __future__ import annotations

import base64
import json
import re
import unicodedata
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import jenkins
import requests.exceptions

from rootcoz.encryption import SENSITIVE_KEYS
from rootcoz.url_utils import (
    mask_url_value,
    strip_nonprintable,
    strip_url_userinfo_in_text,
)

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


#: ASCII control characters — stripped from identifiers and free-text
#: fields built from CI input (job names, test names, error messages).
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


#: Character-set selection across the sanitizers (so a caller picks the right
#: one instead of stacking them blindly):
#: * :func:`strip_control_chars` — ASCII ``Cc``/DEL only. Cheap, and enough for
#:   a field that reaches a log line or an ASCII-only identifier guard.
#: * :func:`strip_invisible_chars` — every Unicode ``Cc``/``Cf``/``Cs``/``Co``/
#:   ``Cn`` code point, i.e. ASCII control PLUS zero-width, soft hyphen, bidi
#:   overrides and other invisible characters; ordinary ASCII spaces are
#:   preserved, while tabs, newlines, and other ``Cc`` characters are removed.
#:   It is a strict superset of :func:`strip_control_chars`, so the two are
#:   never stacked.
#: * :func:`strip_gating_text` — strips ANSI CSI/OSC sequences then
#:   :func:`strip_invisible_chars`, for single-token or actor strings that
#:   reach a gating system (e.g. actor usernames, job/scope names).
#: * :func:`sanitize_gating_identifier` — normalizes an optional gating
#:   identifier and strips embedded URL userinfo, returning ``None`` when blank.
#: * :func:`sanitize_gating_free_text` — preserves intentional ``\n`` line
#:   breaks (normalizing ``\r\n``/``\r``, collapsing horizontal whitespace per
#:   line, and capping blank runs at one paragraph break), strips ANSI plus
#:   invisible/bidi chars, and strips embedded URL userinfo for free-text
#:   gating fields (WaiverDB comments), returning ``None`` when blank.
#: * ``rootcoz.url_utils.strip_nonprintable`` — keeps only printable code
#:   points (ordinary spaces are printable and kept; tabs, newlines and other
#:   non-printables are dropped): a one-line display value, not free text.
def strip_control_chars(value: str) -> str:
    """Return *value* with ASCII control characters removed.

    Empty input is returned unchanged. This is the ASCII-only half of the
    sanitizer set — see the selection rule above for when to use
    :func:`strip_invisible_chars` / :func:`strip_gating_text` instead.
    """
    if not value:
        return value
    return _CONTROL_CHAR_RE.sub("", value)


#: Unicode general categories of invisible characters — control (Cc),
#: format (Cf: zero-width space, soft hyphen, bidi overrides), surrogate
#: (Cs), private-use (Co), and unassigned (Cn) code points.  Stripping
#: these closes the gap left by the ASCII-only ``_CONTROL_CHAR_RE``.
_INVISIBLE_CHAR_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})


def strip_invisible_chars(value: str) -> str:
    """Return *value* with Unicode invisible characters removed.

    Extends :func:`strip_control_chars` beyond ASCII C0/DEL to Unicode
    invisible code points (e.g. ``U+200B`` ZERO WIDTH SPACE, ``U+00AD``
    SOFT HYPHEN, bidi overrides), so identifier guards cannot be bypassed
    with invisible-only input.  Ordinary ASCII spaces are preserved (tabs,
    newlines, and other ``Cc`` characters are removed); callers apply
    ``.strip()`` as needed.  See the selection rule on
    :func:`strip_control_chars` for the full sanitizer set.
    """
    if not value:
        return value
    return "".join(
        ch for ch in value if unicodedata.category(ch) not in _INVISIBLE_CHAR_CATEGORIES
    )


def strip_gating_text(value: str) -> str:
    """Sanitize single-token or actor strings reaching a gating system.

    Intended for single-token identifiers and actor names (e.g. a
    proxy-supplied ``X-Forwarded-User`` username) carried into gating writes:
    ANSI CSI/OSC escape sequences are removed first (so bare ``ESC`` removal
    cannot leave printable residue like ``[31m`` or ``]0;title``), followed by
    ASCII control characters and Unicode invisible/bidi characters so forged
    log lines and reordered text cannot enter a gating record.
    Ordinary ASCII spaces are preserved; tabs, newlines and other ``Cc``
    characters are removed.

    For free-text gating fields (WaiverDB comments), use
    :func:`sanitize_gating_free_text` instead so intentional ``\\n`` line
    breaks are preserved while horizontal whitespace, excess blank lines,
    ANSI sequences, invisible/bidi characters, and URL userinfo are cleaned.

    ``strip_invisible_chars`` already covers ASCII ``Cc``/DEL (every ASCII
    control char categorises as ``Cc``) plus ``Cf``/``Cs``/``Co``/``Cn``, so it
    is a strict superset of ``strip_control_chars`` — no second pass needed.
    """
    if not value:
        return value
    return strip_invisible_chars(_ANSI_SEQUENCE_RE.sub("", value))


#: Non-CR/LF ``Cc`` whitespace characters (HT, VT, FF, NEL) that
#: :func:`strip_invisible_chars` would otherwise drop instead of collapsing to spaces.
_GATING_CC_WHITESPACE_RE = re.compile(r"[\t\x0b\x0c\x85]+")


def normalize_gating_free_text(value: str | None) -> str | None:
    """Normalize optional multi-line free-form gating text, or ``None`` when blank.

    Preserves intentional ``\\n`` line breaks (WaiverDB supports multi-line
    comments): strips ANSI CSI/OSC sequences once on the full input, normalizes
    ``\\r\\n`` and ``\\r`` to ``\\n``, strips ASCII/Unicode invisible/bidi
    characters (``Cc``/``Cf``/``Cs``/``Co``/``Cn``) per line via
    :func:`strip_invisible_chars`, collapses horizontal whitespace runs to a
    single ASCII space and trims each line, drops leading/trailing empty lines,
    collapses 2+ consecutive empty lines to at most one blank paragraph break
    (``\\n\\n``), and rejoins with ``"\\n"``.
    """
    if not value:
        return None
    # Strip ANSI CSI/OSC sequences before splitting so an OSC sequence spanning
    # a newline cannot leave printable residue on either line.
    cleaned_text = _ANSI_SEQUENCE_RE.sub("", value)
    normalized_lines: list[str] = []
    for raw_line in cleaned_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        # Replace non-CR/LF Cc whitespace (HT, VT, FF, NEL) before
        # strip_invisible_chars so they collapse to spaces instead of gluing
        # words (ANSI sequences were already stripped once above).
        cleaned_line = " ".join(
            strip_invisible_chars(_GATING_CC_WHITESPACE_RE.sub(" ", raw_line)).split()
        )
        if cleaned_line:
            normalized_lines.append(cleaned_line)
        elif normalized_lines and normalized_lines[-1] != "":
            normalized_lines.append("")
    if normalized_lines and normalized_lines[-1] == "":
        normalized_lines.pop()
    return "\n".join(normalized_lines) or None


def normalize_identifier(value: str | None) -> str | None:
    """Normalize an optional identifier: strip ANSI/invisible chars + whitespace.

    Returns ``None`` for empty, whitespace-only, or invisible-only input so
    downstream guards treat it as absent.
    """
    if not value:
        return None
    normalized = strip_gating_text(value).strip()
    return normalized or None


def sanitize_gating_identifier(value: str | None) -> str | None:
    """Normalize a gating identifier, then strip any embedded URL userinfo."""
    normalized = normalize_identifier(value)
    return strip_url_userinfo_in_text(normalized) if normalized else None


def sanitize_gating_free_text(value: str | None) -> str | None:
    """Normalize multi-line gating free text and strip embedded URL userinfo.

    Preserves intentional ``\\n`` line breaks via
    :func:`normalize_gating_free_text`, strips userinfo from embedded
    ``http(s)://`` and ``git://`` URLs, and re-normalizes so any whitespace
    or blank-line artifacts are cleaned before reaching WaiverDB.
    """
    normalized = normalize_gating_free_text(value)
    if not normalized:
        return None
    return normalize_gating_free_text(strip_url_userinfo_in_text(normalized))


#: Shorter keys are not safe to replace inside ordinary text.
MIN_SAFE_REDACT_KEY = 8


def redact_key_echo(text: str | None, key: str | None) -> str | None:
    """Remove predictable renderings of a key from text a remote service returned."""
    if text is None or not key:
        return text
    # Legacy short keys are not safe for global replacement; never expose their output.
    if len(key) < MIN_SAFE_REDACT_KEY:
        return "[REDACTED]"
    encoded = key.encode()
    variants = {
        key,
        quote(key, safe=""),
        quote(key, safe="").lower(),
        json.dumps(key, ensure_ascii=True)[1:-1],
        base64.b64encode(encoded).decode(),
        base64.urlsafe_b64encode(encoded).decode(),
    }
    variants |= {v.rstrip("=") for v in variants if v.endswith("=")}
    variants |= {v.replace("/", "\\/") for v in variants if "/" in v}
    for value in sorted(variants, key=len, reverse=True):
        text = text.replace(value, "[REDACTED]")
    return text
