"""Datadog event exporter: one v2 event per failed test.

Emits one Datadog event per failed test (1:N, ADR 0003) to the v2 event
intake ``POST https://event-management-intake.{site}/api/v2/events``.
Intake requires **both** Datadog keys — ``DD-API-KEY`` (32 hex characters)
and ``DD-APPLICATION-KEY`` (``ddapp_…`` or 40 hex characters) — so the
constructor fails fast when either is missing. Service Access Tokens
(``ddsat_…``) cannot post events at all, and an application key in the API
key slot is reported as misplaced rather than as a rejected key.

Events carry the rootcoz classification (when the ``dd_push_classifications``
toggle is on) as a tag, title prefix, and message line. The exporter never
sets an alert type: classification (root cause) and severity are unrelated
axes. The v2 schema's ``category`` is a required enum of ``change`` |
``alert`` — there is no generic "event" category, and a failed test is an
alert. The ``alert`` branch also requires ``status`` (enum ``warn`` |
``error`` | ``ok``), which is always ``error`` here for the same reason: no
classification→severity mapping.

Alongside the events, every push sends a metrics scoreboard to
``POST https://api.{site}/api/v2/series`` — a different host from the event
intake. Two gauges, ``rootcoz.failures.classification`` and
``rootcoz.failures.pattern``, carry the current number of this build's failed
tests in each category, zeros included: Datadog keeps the last value of a
series it no longer receives, so a skipped category would leave the previous
build's count in place and the dashboard would add both up. Their tag values
are lowercase and identical to the event tags. A child-scoped push is its own
series identity (parent job/build, the child scope, and a full-SHA-256
``rootcoz.scope_id`` hash of the pair — the readable ``child_job_name`` tag is
lossy, so ``linux/py311`` and ``linux_py311`` would otherwise share one
series), so it never overwrites the parent build's scoreboard. The per-push
ids stay on the events only — a tag that changes on every push double-counts
the previous push *and* bills as a new custom metric.

The same request carries one point of ``rootcoz.jobs.by_metadata`` — value
``1``, tagged with the job's declared ``team``/``tier``/``version`` and
**nothing else**: no job/build identity, because a series keyed on the job is
one series per job again and the point of the metric is aggregating per team
in Datadog. A dimension with no value is omitted rather than emitted empty
(``team:`` would mint a junk series nobody can delete), and a job with no
metadata row at all still gets its point, untagged, so the total stays
complete.

Events carry a stable ``aggregation_key`` per analysis/test pair, a tag
taxonomy (``service``, ``env``, ``tfa.stage``, ``tfa.classification``,
job/build identity, and the push attribution) and free-form custom
attributes under ``attributes.custom``: ``test.name`` (the verbatim pytest
node id) for real tests, plus ``rootcoz.scope`` (``test``, or ``console``
for console-only analyses that have no test). Datadog documents
``attributes.custom`` as a free-form JSON object of up to 100 properties and
10 nesting levels; it does **not** document that nested keys become
``@``-searchable facets, so do not rely on ``@test.name``.
Parity with Report Portal: events also carry per-test history classifications
and reviewer attribution from the shared ``ExportContext``.

Failures never raise: per-event and per-push metrics HTTP/network errors are
collected into the exporter result so a Datadog outage can never break the
analysis pipeline.
Two abort modes stop a doomed run early: an auth rejection (HTTP 401/403)
aborts immediately — retrying with the same keys cannot help — and a circuit
breaker stops the push after 5 consecutive failed events, recording the
remaining events as skipped.
"""

from __future__ import annotations

import hashlib
import re
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from rootcoz import get_child_logger
from rootcoz.exporters.base import (
    JOB_METADATA_DIMENSIONS,
    ExportContext,
    Exporter,
    ExporterResult,
)
from rootcoz.storage import (
    AI_SYSTEM_USERNAME,
    HISTORY_CLASSIFICATIONS,
    PATTERN_CLASSIFICATIONS,
    PRIMARY_CLASSIFICATIONS,
)
from rootcoz.url_utils import (
    MAX_BUILD_URL_LENGTH,
    sanitize_http_href,
    strip_url_credentials_in_text,
    strip_url_userinfo_in_text,
)

logger = get_child_logger(__name__)

#: The v2 event intake lives on its own host, not on ``api.{site}``.
_EVENT_INTAKE_HOST = "event-management-intake.{site}"

#: Datadog v2 event intake path.
_EVENTS_PATH = "/api/v2/events"

#: The series (metrics) intake lives on ``api.{site}`` — not the event host.
_SERIES_HOST = "api.{site}"

#: Datadog v2 series intake path.
_SERIES_PATH = "/api/v2/series"

#: Series type ``3`` is a gauge: the current value, not samples since the
#: previous push.
_SERIES_GAUGE = 3

#: Series type ``1`` is a count: Datadog sums the points over the interval
#: (``.as_count()``), which is what "jobs pushed this hour, per team" needs. A
#: gauge would default to an average and report ``1`` instead of the count.
_SERIES_COUNT = 1

#: Interval in seconds of a count point. Datadog requires it for count series,
#: and a rejected entry fails the whole request — including the gauges.
_METADATA_INTERVAL = 1

#: The category metric names. Three metric names in total (see
#: ``_METADATA_METRIC``), and no per-push tag, keep the tag-combination count
#: (Datadog's billing unit) bounded.
_CLASSIFICATION_METRIC = "rootcoz.failures.classification"
_PATTERN_METRIC = "rootcoz.failures.pattern"

#: One point per push (value ``1``), tagged with the declared job metadata
#: only — never the job/build identity, so Datadog aggregates it per team
#: instead of per job.
_METADATA_METRIC = "rootcoz.jobs.by_metadata"


#: Per-request timeout (seconds) for event submission.
_REQUEST_TIMEOUT = 30.0

#: Datadog's published sites (#379 "known values are picked, never typed"):
#: Server Settings offers these as a picker, and the server canonicalises any
#: saved value to the bare hostname this list is written in. ``allow_custom``
#: stays on so a newly published region works before the list is updated.
DATADOG_SITES: tuple[str, ...] = (
    "datadoghq.com",
    "us3.datadoghq.com",
    "us5.datadoghq.com",
    "datadoghq.eu",
    "ap1.datadoghq.com",
    "ap2.datadoghq.com",
    "ddog-gov.com",
    "us3.ddog-gov.com",
)

#: Valid Datadog site hostname: lowercase alphanumerics, hyphens, and dots,
#: with at least one dot (``datadoghq.eu``, ``ddog.us``, ``us3.datadoghq.com``).
_SITE_HOSTNAME_RE = re.compile(
    r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$"
)

#: ISO 8601 rendering the v2 intake expects (UTC, second precision).
_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: Datadog caps ``aggregation_key`` at 100 characters.
_AGGREGATION_KEY_MAX = 100

#: Datadog caps ``title`` at 500 characters.
_TITLE_MAX = 500

#: Datadog caps ``message`` at 4000 characters.
_MESSAGE_MAX = 4000

#: Marker appended when a field must be capped at a Datadog limit, so a
#: truncated title or message is never silent.
_TRUNCATION_MARKER = "… [truncated]"

#: Datadog renders Markdown in a v2 ``message`` only inside these markers, with
#: the newlines exactly as written (datadogpy#614) — v2 did **not** drop the v1
#: requirement. Without them the body shows literal ``**bold**`` and literal
#: ``[label](url)`` text instead of a link.
_MARKDOWN_OPEN = "%%%\n"
_MARKDOWN_CLOSE = "\n%%%"

#: v2 ``category`` is a required enum of ``change`` | ``alert``.  There is no
#: generic "event" category, and a failed test is an alert.
_EVENT_CATEGORY = "alert"

#: The ``alert`` branch's ``status`` is a required enum of
#: ``warn`` | ``error`` | ``ok``.  Every event we emit reports a failing test,
#: so it is always ``error``; classification is deliberately not mapped to
#: severity (the same reason the exporter sets no alert type).
_ALERT_STATUS_ERROR = "error"

#: HTTP statuses meaning the API key was rejected: retrying cannot help.
_AUTH_FAILURE_STATUSES = frozenset({401, 403})

#: Consecutive failed events (any error) before the push circuit-breaks.
_CIRCUIT_BREAKER_THRESHOLD = 5

#: Fallback classification label when a stored failure carries none.
_UNKNOWN_CLASSIFICATION = "UNKNOWN"

#: Prefix of the synthetic failure message set by
#: ``CISource.run_console_only_analysis`` for console-only analyses.
_CONSOLE_ONLY_ERROR_PREFIX = "Console-only analysis"

#: ``rootcoz.scope`` attribute values (``@rootcoz.scope:test|console``).
_SCOPE_TEST = "test"
_SCOPE_CONSOLE = "console"

# Datadog tags allow alphanumerics, underscores, colons, periods, and
# minus. Every other character (spaces, most punctuation) is replaced
# with an underscore.
_TAG_INVALID_CHARS = re.compile(r"[^A-Za-z0-9_.:-]")

#: Datadog caps individual tags at 200 characters.
_TAG_MAX_LENGTH = 200

#: Datadog v2 Events API enforces at most 100 tags per event.
_MAX_EVENT_TAGS = 100

#: Tag key characters (no colons inside the key itself).
_TAG_KEY_INVALID_CHARS = re.compile(r"[^a-z0-9_.-]")

#: Matches an HTTP(S) or Git scheme anywhere in a user tag.
_TAG_URL_SCHEME_RE = re.compile(r"(?:https?|git)://", re.IGNORECASE)

#: Structured tag keys owned by RootCoz; user ``--tag`` entries must not
#: spoof or shadow them.
_RESERVED_USER_TAG_KEYS: frozenset[str] = frozenset(
    {
        "service",
        "env",
        "job_name",
        "build_number",
        "child_job_name",
        "child_build_number",
        "pushed_by",
        "reviewed_by",
        *JOB_METADATA_DIMENSIONS,
    }
)
_RESERVED_USER_TAG_PREFIXES: tuple[str, ...] = ("tfa.", "rootcoz.")

# Markdown control syntax that can inject links, autolinks, code spans, or
# bypass escaping in Datadog ``%%%`` Markdown event blocks.
_MD_ESCAPE_RE = re.compile(r"([\\\[\]()<>`])")
_MD_BLOCK_DELIM_RE = re.compile(r"%{3,}")


def _md_link_url(url: str) -> str:
    """Sanitize an http(s) URL and percent-encode Markdown link delimiters."""
    safe = sanitize_http_href(url)
    if not safe:
        return ""
    encoded = (
        safe.replace("(", "%28")
        .replace(")", "%29")
        .replace("[", "%5B")
        .replace("]", "%5D")
        .replace("<", "%3C")
        .replace(">", "%3E")
    )
    return _MD_BLOCK_DELIM_RE.sub(lambda m: "%25" * len(m.group(0)), encoded)


def _escape_md_text(text: str) -> str:
    """Escape Markdown link/code/autolink syntax and Datadog ``%%%`` delimiters."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    escaped = _MD_ESCAPE_RE.sub(r"\\\1", normalized)
    return _MD_BLOCK_DELIM_RE.sub(lambda m: r"\%" * len(m.group(0)), escaped)


def _escape_md_inline(text: str) -> str:
    """Escape inline Markdown text and collapse line breaks to spaces."""
    return re.sub(r"[\r\n]+", " ", _escape_md_text(text))


#: Datadog API keys: exactly 32 hex characters.
_API_KEY_RE = re.compile(r"^[0-9a-fA-F]{32}$")

#: Datadog application keys (legacy format): exactly 40 hex characters.
_APPLICATION_KEY_RE = re.compile(r"^[0-9a-fA-F]{40}$")

#: Credential kind labels returned by :func:`classify_datadog_credential`.
_CREDENTIAL_API_KEY = "api_key"  # pragma: allowlist secret
_CREDENTIAL_SERVICE_TOKEN = "service_token"
_CREDENTIAL_APPLICATION_KEY = "application_key"

#: Fail-fast message for an application key in the API key slot: it belongs
#: in the application key slot, not here. Shared by the exporter
#: constructor and the connection-test integration.
APPLICATION_KEY_ERROR = (
    "Datadog application keys cannot post events — that looks like an"
    " application key, put it in the application key setting (DATADOG_APP_KEY);"
    " DATADOG_API_KEY must be an API key (32 hex characters)"
)

#: Fail-fast message for an API key in the application key slot.
API_KEY_IN_APP_SLOT_ERROR = (
    "Datadog application key looks like an API key (32 hex characters) — put it"
    " in the API key setting (DATADOG_API_KEY); DATADOG_APP_KEY must be an"
    " application key (ddapp_… or 40 hex characters)"
)

#: Fail-fast message for a Service Access Token in the application key slot.
APP_KEY_SERVICE_TOKEN_ERROR = (
    "Datadog service access tokens cannot post events and are not application"
    " keys — set DATADOG_APP_KEY to an application key (ddapp_… or 40 hex"
    " characters)"
)

#: Fail-fast message for Service Access Tokens: they have no
#: ``events_write`` scope, so Datadog rejects them (HTTP 403) on every
#: event endpoint — event submission is data intake, authenticated
#: exclusively with API keys. Shared by the exporter constructor and
#: the connection-test integration.
SERVICE_ACCESS_TOKEN_ERROR = (
    "Datadog service access tokens cannot post events — use an API key "
    "(32 hex characters)"
)


def classify_datadog_credential(credential: str) -> str:
    """Classify a Datadog credential by its shape.

    Whitespace is stripped before classifying. Unrecognized values fall
    back to API-key auth — the pre-existing behavior — so only the shapes
    Datadog documents are special-cased.

    Args:
        credential: Raw credential value.

    Returns:
        ``"api_key"`` (32 hex chars or any unrecognized value),
        ``"service_token"`` (``ddsat_…`` Service Access Token — cannot
        post events), or ``"application_key"`` (``ddapp_…`` prefix or
        exactly 40 hex chars — belongs in the application key slot).
    """
    value = (credential or "").strip()
    if value.startswith("ddsat_"):
        return _CREDENTIAL_SERVICE_TOKEN
    if value.startswith("ddapp_") or _APPLICATION_KEY_RE.fullmatch(value):
        return _CREDENTIAL_APPLICATION_KEY
    return _CREDENTIAL_API_KEY


def _auth_headers(api_key: str, app_key: str) -> dict[str, str]:
    """Build the headers for Datadog API calls.

    The v2 event intake authenticates with both keys at once: the API key
    (``DD-API-KEY``) and the application key (``DD-APPLICATION-KEY``).
    Whitespace is stripped from both. Shared by the event POST and the
    connection-test integration so both authenticate identically.

    Args:
        api_key: Datadog API key (32 hex characters).
        app_key: Datadog application key (``ddapp_…`` or 40 hex characters).

    Returns:
        Header dict for ``httpx`` requests.
    """
    return {
        "DD-API-KEY": (api_key or "").strip(),
        "DD-APPLICATION-KEY": (app_key or "").strip(),
        "Accept": "application/json",
    }


def validate_datadog_credentials(
    *, api_key: str, app_key: str, site: str | None
) -> str:
    """Validate the Datadog credential trio and normalize the site.

    Shared by :class:`DatadogExporter` and the Server Settings connection
    test, so configuration and the test button fail fast with the same
    messages instead of one reporting a shape the other accepts.

    Args:
        api_key: Value of the API key setting (``DD-API-KEY``).
        app_key: Value of the application key setting (``DD-APPLICATION-KEY``).
        site: Raw configured site value.

    Returns:
        Bare site hostname (e.g. ``datadoghq.eu``).

    Raises:
        ValueError: A missing or wrong-shaped piece, with a distinct message
            naming the setting to fix.
    """
    api = (api_key or "").strip()
    app = (app_key or "").strip()
    if not api:
        raise ValueError("datadog_api_key is required")
    api_kind = classify_datadog_credential(api)
    if api_kind == _CREDENTIAL_APPLICATION_KEY:
        raise ValueError(APPLICATION_KEY_ERROR)
    if api_kind == _CREDENTIAL_SERVICE_TOKEN:
        raise ValueError(SERVICE_ACCESS_TOKEN_ERROR)
    if not app:
        raise ValueError(
            "datadog_app_key is required — the v2 event intake authenticates with"
            " both an API key and an application key"
        )
    if classify_datadog_credential(app) == _CREDENTIAL_SERVICE_TOKEN:
        raise ValueError(APP_KEY_SERVICE_TOKEN_ERROR)
    if _API_KEY_RE.fullmatch(app):
        raise ValueError(API_KEY_IN_APP_SLOT_ERROR)
    site_host = normalize_datadog_site(site)
    if not site_host:
        raise ValueError(
            f"Invalid Datadog site {site!r} — set DATADOG_SITE to a Datadog "
            "hostname (e.g. datadoghq.eu)"
        )
    return site_host


def normalize_datadog_site(site: str | None) -> str:
    """Normalize a configured Datadog site value to a bare hostname.

    Accepts full URLs (``https://datadoghq.eu``), values with an ``api.``
    prefix, and trailing slashes. Returns an empty string when the value
    is empty or does not normalize to a valid hostname — the caller
    decides how to surface that (no silent fallback site: falling back
    would send the ``DD-API-KEY`` header to a site the operator never
    chose).

    Args:
        site: Raw configured site value.

    Returns:
        Bare lowercase hostname (e.g. ``datadoghq.eu``), or ``""`` when
        empty/invalid.
    """
    raw = (site or "").strip()
    if not raw:
        return ""
    candidate = raw.rstrip("/")
    if "://" in candidate:
        candidate = urlparse(candidate).hostname or ""
    elif "/" in candidate:
        candidate = urlparse(f"https://{candidate}").hostname or ""
    candidate = candidate.lower()
    candidate = candidate.removeprefix("api.")
    if not _SITE_HOSTNAME_RE.fullmatch(candidate):
        logger.warning(
            "Invalid Datadog site %r — no events can be emitted until it is fixed", raw
        )
        return ""
    return candidate


def _aggregation_key(job_id: str, test_name: str) -> str:
    """Build the aggregation key for one analysis/test pair.

    Datadog caps ``aggregation_key`` at 100 characters, which long pytest
    node IDs overflow. Keys that would exceed the cap keep the
    ``rootcoz-{job_id}`` prefix, truncate the test name to fit, and append
    the first 8 hex characters of the SHA-256 of the full test name so
    distinct long names never collide and the key is guaranteed ≤100.

    Args:
        job_id: Analysis job identifier.
        test_name: Failed test name.

    Returns:
        Aggregation key of at most :data:`_AGGREGATION_KEY_MAX` characters.
    """
    key = f"rootcoz-{job_id}-{test_name}"
    if len(key) <= _AGGREGATION_KEY_MAX:
        return key
    prefix = f"rootcoz-{job_id}-"
    digest = hashlib.sha256(test_name.encode("utf-8")).hexdigest()[:8]
    room = _AGGREGATION_KEY_MAX - len(prefix) - len(digest) - 1
    return f"{prefix}{test_name[: max(room, 0)]}-{digest}"


def _truncate(value: str, limit: int) -> str:
    """Cap a v2 text field at Datadog's documented maximum length.

    The cut is always visible — the marker makes the truncation explicit
    rather than silently dropping the tail of a title or message.

    Args:
        value: Assembled title or message.
        limit: Datadog's documented maximum length for the field.

    Returns:
        ``value`` unchanged when it fits, otherwise a marked truncation of
        exactly ``limit`` characters.
    """
    if len(value) <= limit:
        return value
    return value[: limit - len(_TRUNCATION_MARKER)] + _TRUNCATION_MARKER


def _is_console_only_failure(failure: dict[str, Any]) -> bool:
    """Whether a stored failure is a console-level synthetic one.

    Detection relies solely on the synthetic failure message that
    ``CISource.run_console_only_analysis`` writes: ``FailureAnalysis.error``
    stores the source message verbatim, so the marker also recognizes
    results stored before this check existed.

    Name-based heuristics (the synthesized placeholder name equal to
    ``job_name`` or ``f"{job_name}#{build_number}"``) were removed: a real
    structured test may legitimately share the job's name, and matching it
    would strip its ``test`` attribute and title.

    Args:
        failure: Stored failure dict.

    Returns:
        ``True`` when the failure is a console-level synthetic one.
    """
    error = str(failure.get("error") or failure.get("error_message") or "")
    return error.startswith(_CONSOLE_ONLY_ERROR_PREFIX)


def _circuit_breaker_message(skipped: int) -> str:
    """Result message for a circuit-broken push."""
    return (
        f"Datadog push aborted after {_CIRCUIT_BREAKER_THRESHOLD} consecutive "
        f"failed events; {skipped} event(s) skipped"
    )


def _response_error_detail(response: Any) -> str:
    """Extract Datadog's own error text from a failed response body.

    The v2 intake answers a rejected event with
    ``{"errors": [{"detail": ..., "source": {"pointer": ...}}]}``, where the
    pointer is a JSON pointer to the offending value (e.g.
    ``/data/attributes/attributes/status``). That detail is the only way to
    tell a schema mistake from anything else, so it is surfaced verbatim.

    Args:
        response: ``httpx`` response of a non-2xx call.

    Returns:
        ``"<detail> at <pointer>"`` (or whichever of the two is present), or
        ``""`` when the body is not JSON or carries no usable error entry.
    """
    try:
        payload = response.json()
    except ValueError:  # empty or non-JSON body
        return ""
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if not isinstance(errors, list) or not errors:
        return ""
    first = errors[0] if isinstance(errors[0], dict) else {}
    detail = str(first.get("detail") or first.get("title") or "").strip()
    source = first.get("source")
    pointer = ""
    if isinstance(source, dict):
        pointer = str(source.get("pointer") or "").strip()
    if detail and pointer:
        return f"{detail} at {pointer}"
    return detail or pointer


def _http_error_detail(exc: httpx.HTTPError) -> tuple[int | None, str]:
    """Describe a failed event POST as ``(status_code, detail)``.

    One call feeds both the per-event error string and the log line, so the
    two can never disagree.

    Args:
        exc: The raised ``httpx`` error.

    Returns:
        ``(status, "HTTP <status>: <Datadog error text>")``, falling back to
        ``(status, "HTTP <status>")`` when the body has no usable text, and
        ``(None, "")`` for a network error with no response.
    """
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if not status:
        return None, ""
    detail = _response_error_detail(response)
    return status, f"HTTP {status}: {detail}" if detail else f"HTTP {status}"


def sanitize_tag_value(value: str) -> str:
    """Sanitize a value for use inside a Datadog tag.

    Datadog tags cannot contain spaces or most punctuation. Disallowed
    characters are replaced with underscores (``PRODUCT BUG`` →
    ``PRODUCT_BUG``). An empty result collapses to ``unknown`` so the tag
    is never dropped for a missing value.

    Args:
        value: Raw value (classification, job name, test name, ...).

    Returns:
        Tag-safe value.
    """
    sanitized = _TAG_INVALID_CHARS.sub("_", value or "").strip("_")
    return sanitized or "unknown"


def _starts_with_ascii_letter(value: str) -> bool:
    """Return True when *value* begins with a lowercase ASCII letter."""
    return bool(value) and "a" <= value[0] <= "z"


def _is_reserved_user_tag(name: str) -> bool:
    """Return True when *name* collides with RootCoz's structured tag taxonomy."""
    return name in _RESERVED_USER_TAG_KEYS or name.startswith(
        _RESERVED_USER_TAG_PREFIXES
    )


def _strip_tag_url_credentials(text: str) -> str:
    """Strip credentials from any URL in a user tag, even across spaces or quotes.

    ``strip_url_credentials_in_text`` stops at whitespace and quotes, which
    would leave trailing query tokens or spaced userinfo intact in a pasted URL.
    Here we first run that pass, then fail closed on any remaining scheme by
    dropping everything from the first ``?`` or ``#`` onward and stripping any
    ``userinfo@`` prefix inside the authority regardless of spaces/quotes.
    """
    cleaned = strip_url_credentials_in_text(text)
    match = _TAG_URL_SCHEME_RE.search(cleaned)
    if not match:
        return cleaned
    prefix = cleaned[: match.end()]
    rest = cleaned[match.end() :]
    for sep in ("?", "#"):
        idx = rest.find(sep)
        if idx != -1:
            rest = rest[:idx]
    slash_idx = rest.find("/")
    if slash_idx == -1:
        authority, path = rest, ""
    else:
        authority, path = rest[:slash_idx], rest[slash_idx:]
    if "@" in authority:
        authority = authority.rsplit("@", 1)[-1]
    return prefix + authority + path


def sanitize_user_tag(raw: str) -> str | None:
    """Sanitize a user-provided job tag for Datadog events.

    Accepts ``key=value``, ``key:value``, or bare ``tag`` strings:
    - Strips embedded URL credentials (userinfo, query, fragment) first,
      including across whitespace or quotes in pasted URLs.
    - Converts ``key=value`` (the common ``--tag KEY=VALUE`` form) to
      Datadog's ``key:value`` facet syntax.
    - Lowercases and replaces disallowed characters with underscores.
    - Ensures tags start with an ASCII letter, never end with a colon,
      and never exceed 200 characters.
    - Drops keys or bare tags that collide with RootCoz's structured taxonomy
      (``job_name``, ``build_number``, ``team``/``tier``/``version``,
      ``service``, ``env``, ``pushed_by``, ``reviewed_by``, ``tfa.*``,
      ``rootcoz.*``).
    - Returns ``None`` when the input cannot form a valid Datadog tag.
    """
    if not isinstance(raw, str):
        return None
    cleaned = _strip_tag_url_credentials(raw).strip()
    if not cleaned:
        return None

    eq_idx = cleaned.find("=")
    colon_idx = cleaned.find(":")
    if eq_idx != -1 and (colon_idx == -1 or eq_idx < colon_idx):
        raw_key, raw_val = cleaned[:eq_idx], cleaned[eq_idx + 1 :]
        has_pair = True
    elif colon_idx != -1:
        raw_key, raw_val = cleaned[:colon_idx], cleaned[colon_idx + 1 :]
        has_pair = True
    else:
        raw_key, raw_val = cleaned, ""
        has_pair = False

    if has_pair:
        key = _TAG_KEY_INVALID_CHARS.sub("_", raw_key.lower()).strip("_")
        if not key or _is_reserved_user_tag(key):
            return None
        if not _starts_with_ascii_letter(key):
            key = f"t_{key}"
        val = _TAG_INVALID_CHARS.sub("_", raw_val.lower()).strip("_").rstrip(":")
        if not val:
            return None
        if len(key) >= _TAG_MAX_LENGTH - 1:
            return None
        tag = f"{key}:{val}"[:_TAG_MAX_LENGTH].rstrip(":_")
        if ":" not in tag or not tag.split(":", 1)[1]:
            return None
        return tag

    bare = _TAG_KEY_INVALID_CHARS.sub("_", raw_key.lower()).strip("_")
    if not bare or _is_reserved_user_tag(bare):
        return None
    if not _starts_with_ascii_letter(bare):
        bare = f"tag:{bare}"
    bare = bare[:_TAG_MAX_LENGTH].rstrip(":_")
    if ":" in bare and not bare.split(":", 1)[1]:
        return None
    return bare or None


def _tag_label(value: str) -> str:
    """Render a classification value as a Datadog tag value.

    Lowercased with spaces and hyphens folded to underscores, so ``PRODUCT
    BUG``, ``product bug`` and ``product-bug`` are one facet value. Events and
    metrics both use this helper, so the same classification is literally the
    same string on both and one dashboard filter matches either.

    Args:
        value: Raw classification or failure pattern.

    Returns:
        Tag-safe lowercase value (``unknown`` when empty).
    """
    return sanitize_tag_value(value).lower().replace("-", "_")


def _metric_label(value: str, vocabulary: tuple[str, ...]) -> str:
    """Fold a value outside the metric vocabulary into ``unknown``.

    The metric vocabulary must stay enumerable: a raw value that is not in it
    would open a series of its own, never reached by a zero-fill and billed as
    a new tag combination every time the value changes. Events still carry the
    raw value — only the metric series are bounded.

    Args:
        value: Raw classification or failure pattern.
        vocabulary: The metric labels that may appear as a series tag value.

    Returns:
        The tag label of *value*, or ``unknown`` when it is not in the
        vocabulary.
    """
    label = _tag_label(value)
    return label if label in vocabulary else _tag_label(_UNKNOWN_CLASSIFICATION)


def _metadata_tags(job_metadata: dict[str, Any]) -> list[str]:
    """The declared ``team``/``tier``/``version`` tags of a job.

    The one place the metadata tags are rendered, so the ``rootcoz.jobs.
    by_metadata`` series and the event tags carry literally the same strings.
    A dimension with no value is **omitted**, never emitted empty: ``team:``
    or ``team:None`` mints a junk series users cannot delete. A job without
    any declared metadata therefore yields no tags at all — callers still
    emit their point/tag list rather than skipping it.

    Args:
        job_metadata: Declared metadata dict (``team``, ``tier``, ``version``).

    Returns:
        Tag list, in :data:`JOB_METADATA_DIMENSIONS` order; possibly empty.
    """
    tags: list[str] = []
    for dimension in JOB_METADATA_DIMENSIONS:
        value = str(job_metadata.get(dimension) or "").strip()
        if value:
            tags.append(f"{dimension}:{sanitize_tag_value(value)}")
    return tags


def _identity_tags(context: ExportContext) -> list[str]:
    """The job/build identity tags shared by the events and the metrics.

    A child-scoped push keeps the parent ``job_name``/``build_number`` and
    adds the pushed scope on top, so the scope is part of the series identity:
    a child push writes its own scoreboard series instead of overwriting the
    parent build's, and two different children never mix their counts.

    The readable ``child_job_name`` tag is lossy by construction — Datadog's
    tag charset has no escape character, so ``linux/py311`` and
    ``linux_py311`` both sanitize to ``linux_py311``. A gauge is keyed on its
    tags, so those two children would share one series even though the server
    resolves them as separate scopes. The pair therefore gets a hashed
    identity of its own (``rootcoz.scope_id``), stable across pushes of the
    same scope and collision-free across scopes; the readable tags stay for
    filtering. The hash is the full (64 hex chars) SHA-256 digest of the pair
    — Datadog accepts far longer tag values, and shortening an identity whose
    only purpose is uniqueness would just reintroduce the collision.
    """
    tags = [
        f"job_name:{sanitize_tag_value(context.job_name)}",
        f"build_number:{sanitize_tag_value(context.build_number)}",
    ]
    if context.child_job_name:
        tags.append(f"child_job_name:{sanitize_tag_value(context.child_job_name)}")
        child_build_number = int(context.child_build_number or 0)
        tags.append(f"child_build_number:{child_build_number}")
        scope = f"{context.child_job_name}\x00{child_build_number}"
        digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()
        tags.append(f"rootcoz.scope_id:{digest}")
    return tags


def _failure_analysis(failure: dict[str, Any]) -> dict[str, Any]:
    """The analysis dict of a stored failure, tolerating both stored shapes.

    Legacy stored failures carry the diagnosis as a plain string (mirrors
    ``FailedTest._coerce_legacy_analysis`` in models.py).
    """
    analysis_value = failure.get("analysis")
    if isinstance(analysis_value, str):
        return {"details": analysis_value}
    if isinstance(analysis_value, dict):
        return analysis_value
    return {}


def _metadata_series(context: ExportContext, timestamp: int) -> dict[str, Any]:
    """The per-push job-count point: value ``1``, metadata tags only.

    Deliberately carries **no** job/build identity. A series is keyed on its
    tags, so adding the identity back would give one series per job — the
    very cardinality this metric exists to avoid. The aggregation (per team,
    per tier, per version) happens in the Datadog query instead, which is why
    the type is a count: Datadog sums counts over the interval, so summing by
    ``team`` reports the number of pushes rather than a gauge of ``1``.

    This series is append-only history: a changed ``team``/``tier``/
    ``version`` must produce a new point on its own series, never a rewrite of
    an already-emitted one. So never ``update_tags`` it and never re-send an
    old point with the new tags — that is exactly why the shape is a plain
    count stamped at push time.

    Args:
        context: Export context carrying ``job_metadata``.
        timestamp: Push time, shared with the rest of the series of this push.

    Returns:
        One count series entry (``tags`` empty when nothing is declared).
    """
    return {
        "metric": _METADATA_METRIC,
        "type": _SERIES_COUNT,
        "interval": _METADATA_INTERVAL,
        "points": [{"timestamp": timestamp, "value": 1.0}],
        "tags": _metadata_tags(context.job_metadata),
    }


def _series_entry(
    *, metric: str, context: ExportContext, timestamp: int, value: int, tag: str
) -> dict[str, Any]:
    """One gauge series: the job/build (and push scope) identity plus one tag.

    The identity includes ``rootcoz.scope_id`` for a child-scoped push, so two
    children whose names sanitize to the same tag value still get their own
    series.
    """
    return {
        "metric": metric,
        "type": _SERIES_GAUGE,
        "points": [{"timestamp": timestamp, "value": float(value)}],
        "tags": [*_identity_tags(context), tag],
    }


class DatadogExporter(Exporter):
    """Exporter that pushes one Datadog event per failed test, plus metrics.

    Every push also sends one gauge series per failure category (zeros
    included) to the v2 series API, so the dashboard scoreboard has a current
    value for every category instead of a stale last one. A child-scoped push
    tags its series with the child scope (plus a full-SHA-256
    ``rootcoz.scope_id`` hash, so two children whose names sanitize to the same
    tag value never share a series), so it writes its own series rather than
    overwriting the parent build's.

    Args:
        api_key: Datadog API key (32 hex chars, ``DD-API-KEY`` header).
        app_key: Datadog application key (``ddapp_…`` or 40 hex chars,
            ``DD-APPLICATION-KEY`` header) — the v2 intake requires it
            alongside the API key.
        site: Datadog site, e.g. ``datadoghq.eu`` (default).
        service: Value of the ``service:`` tag.
        env: Value of the ``env:`` tag.
        push_classifications: Include the classification (tag, title prefix,
            and message line) in the event.
        push_rootcoz_url: Include the RootCoz report link in the event message.
        push_tracker_links: Include tracked-in Jira/GitHub/GitLab issue links in
            the event message.

    Raises:
        ValueError: A missing API key or application key, an application key
            in the API key slot, a Service Access Token (cannot post events),
            or an invalid site.
    """

    NAME = "datadog"
    DISPLAY_NAME = "Datadog"

    #: Consumes tracked-in links from ``ExportContext.tracked_in_links``.
    needs_tracked_in_links = True

    #: Consumes per-test history classifications from
    #: ``ExportContext.history_classifications`` (same as Report Portal).
    needs_history_classifications = True

    def __init__(
        self,
        *,
        api_key: str,
        app_key: str,
        site: str,
        service: str | None = None,
        env: str | None = None,
        push_classifications: bool = True,
        push_rootcoz_url: bool = True,
        push_tracker_links: bool = True,
    ) -> None:
        self._site = validate_datadog_credentials(
            api_key=api_key, app_key=app_key, site=site
        )
        self._api_key = (api_key or "").strip()
        self._app_key = (app_key or "").strip()
        self._service = service
        self._env = env
        self._push_classifications = push_classifications
        self._push_rootcoz_url = push_rootcoz_url
        self._push_tracker_links = push_tracker_links

    # -- Exporter ABC ---------------------------------------------------------

    @property
    def name(self) -> str:
        """Machine-readable exporter identifier."""
        return self.NAME

    @property
    def display_name(self) -> str:
        """Human-readable exporter name."""
        return self.DISPLAY_NAME

    @property
    def is_enabled(self) -> bool:
        """Whether this client instance is ready to use.

        Always ``True`` for an instantiated client — construction requires
        both keys and a site.  Enablement gating (``ENABLE_DATADOG`` +
        credential presence) is handled by ``_create_exporter()`` via
        ``Settings.datadog_enabled``.
        """
        return True

    @property
    def _events_url(self) -> str:
        return f"https://{_EVENT_INTAKE_HOST.format(site=self._site)}{_EVENTS_PATH}"

    @property
    def _series_url(self) -> str:
        return f"https://{_SERIES_HOST.format(site=self._site)}{_SERIES_PATH}"

    def _build_tags(
        self,
        context: ExportContext,
        test_name: str,
        classification: str | None,
        *,
        failure_id: str = "",
        push_id: str = "",
        analysis_timestamp: int | None = None,
    ) -> list[str]:
        """Build the tag list for one event.

        Tag order is stable so tests and consumers can rely on it.
        ``classification`` is ``None`` when the ``dd_push_classifications``
        toggle is off — the ``tfa.classification`` tag is then omitted.
        ``tfa.classification`` and ``tfa.failure_pattern`` are rendered by
        :func:`_tag_label` (lowercase, spaces and hyphens folded to
        underscores), so they are literally the same strings the
        ``rootcoz.failures.*`` metric tags carry.
        The test name is deliberately not a tag: a tag cannot hold brackets
        or spaces, so a sanitized value could never match the verbatim
        ``test.name`` custom attribute.
        ``test_name`` is still the key for the per-test lookups below. The
        failure-pattern tag uses it to read the same
        ``history_classifications`` entry the message body prints.

        ``failure_id`` is the stored failure's own id, so it repeats on every
        re-push of the same analysis and a dashboard can count unique failures.
        ``push_id`` is unique per push run, so repeated events can be filtered
        to one push. ``analysis_timestamp`` keeps the analysis time searchable
        now that the event's own timestamp is the push time.
        """
        tags: list[str] = []
        if self._service:
            tags.append(f"service:{sanitize_tag_value(self._service)}")
        if self._env:
            tags.append(f"env:{sanitize_tag_value(self._env)}")
        tags += [
            "tfa.stage:automated",
            *_identity_tags(context),
            *_metadata_tags(context.job_metadata),
            f"rootcoz.analysis_id:{sanitize_tag_value(context.job_id)}",
        ]
        if failure_id:
            tags.append(f"rootcoz.failure_id:{sanitize_tag_value(failure_id)}")
        if push_id:
            tags.append(f"rootcoz.push_id:{sanitize_tag_value(push_id)}")
        if analysis_timestamp:
            tags.append(f"rootcoz.analysis_timestamp:{int(analysis_timestamp)}")
        if classification:
            tags.append(f"tfa.classification:{_tag_label(classification)}")
        # The previous classification for this test is what the message calls
        # the failure pattern (NEW, FLAKY, INTERMITTENT, ...). Exposed as a
        # tag so it is filterable in Datadog: the message line alone cannot be
        # searched. Both classification tags are lowercase and hyphen-folded
        # through ``_tag_label``, so they are literally the same strings as
        # the ``rootcoz.failures.*`` metric tags.
        pattern = context.history_classifications.get(test_name, "")
        if pattern:
            tags.append(f"tfa.failure_pattern:{_tag_label(pattern)}")
        tags.append(
            f"pushed_by:{sanitize_tag_value(context.pushed_by or AI_SYSTEM_USERNAME)}"
        )
        reviewer = context.reviewed_by.get(test_name, "")
        if reviewer:
            tags.append(f"reviewed_by:{sanitize_tag_value(reviewer)}")
        if context.tags:
            seen = {t.lower() for t in tags}
            dropped_for_limit = 0
            for raw_tag in context.tags:
                dd_tag = sanitize_user_tag(raw_tag)
                if dd_tag and dd_tag not in seen:
                    if len(tags) >= _MAX_EVENT_TAGS:
                        dropped_for_limit += 1
                        continue
                    seen.add(dd_tag)
                    tags.append(dd_tag)
            if dropped_for_limit:
                logger.warning(
                    "Datadog event for job=%s capped user tags at %d total tags "
                    "(%d extra tag(s) omitted)",
                    context.job_id,
                    _MAX_EVENT_TAGS,
                    dropped_for_limit,
                )
        return tags

    def _build_event(
        self,
        context: ExportContext,
        failure: dict[str, Any],
        *,
        push_id: str = "",
        timestamp: int | None = None,
    ) -> dict[str, Any]:
        """Build the Datadog event payload for one failed test.

        Args:
            context: Export context with job metadata.
            failure: Stored failure dict (``test_name`` + ``analysis``).
            push_id: Identifier of this push run, shared by every event it
                emits so a re-push can be told apart from the original.
            timestamp: Push time shared with the metrics of the same push;
                ``None`` stamps the current time for a standalone build.

        Returns:
            Datadog v2 event intake payload.
        """
        test_name = str(failure.get("test_name", "") or "")
        analysis = _failure_analysis(failure)
        raw_classification = str(analysis.get("classification", "") or "").strip()
        if self._push_classifications:
            classification = raw_classification or _UNKNOWN_CLASSIFICATION
        else:
            # Toggle off: no classification anywhere in the event — no
            # tag, no title prefix, no message line.
            classification = ""
        details = str(analysis.get("details", "") or "").strip()

        console_only = _is_console_only_failure(failure)
        if console_only:
            # No test to name: the stored test_name is the placeholder the
            # console-only call sites synthesize, so never show it as a test.
            subject = "build failure"
            heading = "### Build failure"
        else:
            subject = test_name
            heading = f"### {_escape_md_inline(test_name)}"
        build = f"Build #{context.build_number}"
        if classification:
            title = f"[{classification}] {subject} ({build})"
        else:
            title = f"{subject} ({build})"

        lines = [
            heading,
            "",
        ]
        if classification:
            lines.append(f"- **Classification:** {_escape_md_inline(classification)}")
        history_classification = context.history_classifications.get(test_name, "")
        if history_classification:
            # Parity with Report Portal: the previous classification for
            # this test name, when history has one. Not toggle-gated.
            lines.append(
                f"- **Failure pattern:** {_escape_md_inline(history_classification)}"
            )
        safe_build_number = _escape_md_inline(context.build_number)
        lines.append(
            f"- **Job:** {_escape_md_inline(context.job_name)} (#{safe_build_number})"
        )
        if self._push_rootcoz_url and context.report_url:
            safe_report_url = _md_link_url(context.report_url)
            if safe_report_url:
                lines.append(
                    f"- **RootCoz report:** [analysis {_escape_md_inline(context.job_id)}]({safe_report_url})"
                )
        if context.build_url:
            safe_build_url = _md_link_url(context.build_url)
            if safe_build_url and len(safe_build_url) <= MAX_BUILD_URL_LENGTH:
                link_label = (
                    f"build #{safe_build_number}"
                    if safe_build_number and safe_build_number != "0"
                    else "CI build"
                )
                lines.append(f"- **CI build:** [{link_label}]({safe_build_url})")
        if self._push_tracker_links:
            seen_urls: set[str] = set()
            for link in context.tracked_in_links.get(test_name, []):
                safe_url = _md_link_url(str(link.get("tracked_in_url", "") or ""))
                if not safe_url or safe_url in seen_urls:
                    continue
                seen_urls.add(safe_url)
                label = {
                    "jira": "Jira",
                    "github": "GitHub",
                    "gitlab": "GitLab",
                }.get(str(link.get("tracked_in_type", "") or ""), "issue")
                lines.append(
                    f"- **Tracked in:** [{_escape_md_inline(label)}]({safe_url})"
                )
        reviewer = context.reviewed_by.get(test_name, "")
        if reviewer:
            # Parity with Report Portal: reviewer attribution, when the
            # test was human-reviewed. Not toggle-gated.
            lines.append(f"- **Reviewed by:** {_escape_md_inline(reviewer)}")
        if details:
            safe_details = _escape_md_text(strip_url_userinfo_in_text(details))
            lines += ["", "**AI diagnosis:**", "", safe_details]
        message = "\n".join(lines)
        # Wrap, then cap the body: truncating the wrapped string could cut the
        # closing marker and turn the whole event back into plain text.
        body_limit = _MESSAGE_MAX - len(_MARKDOWN_OPEN) - len(_MARKDOWN_CLOSE)
        message = f"{_MARKDOWN_OPEN}{_truncate(message, body_limit)}{_MARKDOWN_CLOSE}"

        # The event carries the push time, not the analysis time: Datadog cannot
        # update or delete an event, so a re-push creates a second event, and an
        # analysis-time timestamp puts it outside the recent-events window where
        # the reviewer looks for it. The analysis time still travels as a tag so
        # the original analysis stays identifiable.
        if timestamp is None:
            timestamp = int(time.time())

        # Free-form custom attributes. ``rootcoz.scope`` is always present;
        # ``test.name`` only for a real test, so a console-only analysis never
        # names the job as a test. The full pytest node id travels verbatim
        # (brackets, colons and parametrize ids intact — a tag cannot hold
        # them).
        custom: dict[str, Any] = {
            "rootcoz": {"scope": _SCOPE_CONSOLE if console_only else _SCOPE_TEST}
        }
        failure_id = str(failure.get("id", "") or "")
        if failure_id:
            # Stable across re-pushes of the same analysis: the dashboard can
            # count unique failures and ignore the duplicates a re-push makes.
            custom["rootcoz"]["failure_id"] = failure_id
        if push_id:
            custom["rootcoz"]["push_id"] = push_id
        if not console_only:
            custom["test"] = {"name": test_name}

        return {
            "data": {
                "type": "event",
                "attributes": {
                    "title": _truncate(title, _TITLE_MAX),
                    "message": message,
                    "category": _EVENT_CATEGORY,
                    "timestamp": datetime.fromtimestamp(timestamp, UTC).strftime(
                        _TIMESTAMP_FORMAT
                    ),
                    "aggregation_key": _aggregation_key(context.job_id, test_name),
                    "tags": self._build_tags(
                        context,
                        test_name,
                        classification or None,
                        failure_id=failure_id,
                        push_id=push_id,
                        analysis_timestamp=context.analysis_timestamp,
                    ),
                    "attributes": {
                        "status": _ALERT_STATUS_ERROR,
                        "custom": custom,
                    },
                },
            }
        }

    def _build_series(
        self, context: ExportContext, timestamp: int
    ) -> list[dict[str, Any]]:
        """Build every gauge series for one push, zeros included.

        A category with no failures must still be reported: Datadog keeps the
        last value of a series it stops receiving, so a skipped series would
        leave the previous build's count in place and the dashboard would
        count it twice. The classification series are therefore always sent,
        all zeros when the ``dd_push_classifications`` toggle is off — a gauge
        is only overwritten by a new point, omitting it keeps the old number.

        Both vocabularies are the stored ones (plus ``unknown``), never a
        hard-coded list. The metric vocabulary must stay enumerable, or a
        zero-fill can never reset the value: a stored classification or
        pattern outside it is counted in ``unknown`` instead of opening a
        series of its own, which would never be zero-filled again and would
        bill as a new tag combination on every distinct value. The events keep
        carrying the raw lowercase value in their tag — only the metric series
        are bounded.

        The metric tags are the job/build identity (plus the child scope and
        its full-SHA-256 ``rootcoz.scope_id`` hash when the push is scoped, so
        a child never overwrites the parent build's series and two children
        with identically sanitized names never share one) plus the one category
        tag — never the per-push ids, which would double-count and bill as a
        new custom metric on every push.

        One ``rootcoz.jobs.by_metadata`` point rides along in the same payload:
        value ``1``, tagged with the declared job metadata only (no identity),
        so the job count per team stays aggregatable. It is emitted on every
        push — including a child-scoped one and a run with no failures — so the
        total is never short a job; the flip side is that it counts pushes, so
        a re-push adds a point (same as a re-push already duplicating events).

        Args:
            context: Export context; ``failures`` is already scope-resolved.
            timestamp: Push time, shared with the events of the same push.

        Returns:
            Series entries: one gauge per classification (always, all zeros
            when the ``dd_push_classifications`` toggle is off), one gauge per
            failure pattern, and the single job-metadata count point.
        """
        classification_vocabulary = tuple(
            _tag_label(classification)
            for classification in (*PRIMARY_CLASSIFICATIONS, _UNKNOWN_CLASSIFICATION)
        )
        pattern_vocabulary = tuple(
            _tag_label(pattern)
            for pattern in (
                *PATTERN_CLASSIFICATIONS,
                *HISTORY_CLASSIFICATIONS,
                _UNKNOWN_CLASSIFICATION,
            )
        )
        classification_counts: Counter[str] = Counter(
            dict.fromkeys(classification_vocabulary, 0)
        )
        pattern_counts: Counter[str] = Counter(dict.fromkeys(pattern_vocabulary, 0))
        for failure in context.failures:
            if not isinstance(failure, dict):
                continue
            if self._push_classifications:
                raw_classification = str(
                    _failure_analysis(failure).get("classification", "") or ""
                ).strip()
                # The metric vocabulary must stay enumerable, or a zero-fill
                # can never reset the value.
                label = _metric_label(raw_classification, classification_vocabulary)
                classification_counts[label] += 1
            test_name = str(failure.get("test_name", "") or "")
            pattern = context.history_classifications.get(test_name, "")
            if pattern:
                pattern_counts[_metric_label(pattern, pattern_vocabulary)] += 1

        series: list[dict[str, Any]] = [
            _series_entry(
                metric=_CLASSIFICATION_METRIC,
                context=context,
                timestamp=timestamp,
                value=count,
                tag=f"tfa.classification:{label}",
            )
            for label, count in classification_counts.items()
        ]
        series += [
            _series_entry(
                metric=_PATTERN_METRIC,
                context=context,
                timestamp=timestamp,
                value=count,
                tag=f"tfa.failure_pattern:{label}",
            )
            for label, count in pattern_counts.items()
        ]
        # Once per push, in the same request: one payload, not a second call.
        series.append(_metadata_series(context, timestamp))
        return series

    async def _post_series(
        self,
        client: httpx.AsyncClient,
        context: ExportContext,
        timestamp: int,
        headers: dict[str, str],
    ) -> tuple[int, str | None]:
        """POST the whole scoreboard in one request; never raises.

        Args:
            client: Open HTTP client of the push.
            context: Export context; ``failures`` is already scope-resolved.
            timestamp: Push time, shared with the events of the same push.
            headers: Auth headers of the push.

        Returns:
            ``(series emitted, error detail or None)`` — the count is ``0``
            when the request failed.
        """
        series = self._build_series(context, timestamp)
        try:
            response = await client.post(
                self._series_url, json={"series": series}, headers=headers
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            _status, detail = _http_error_detail(exc)
            logger.error(
                "Datadog metric push failed for job=%s: %s",
                context.job_id,
                detail or exc,
            )
            return 0, f"Failed to push {len(series)} Datadog metric series" + (
                f" ({detail})" if detail else ""
            )
        logger.debug(
            "Datadog accepted %d metric series for job=%s",
            len(series),
            context.job_id,
        )
        return len(series), None

    async def push(self, context: ExportContext) -> ExporterResult:
        """Push one Datadog event per failed test, then the metrics scoreboard.

        Iterates failures, emits 1:N events, and collects per-event
        results. HTTP/network errors never raise — they are recorded as
        per-event errors in the result details. Two abort modes stop a
        doomed run early: an auth rejection (HTTP 401/403) aborts the
        whole push immediately, and after
        :data:`_CIRCUIT_BREAKER_THRESHOLD` consecutive failed events the
        remaining events are skipped and counted in the result details.

        One metrics request then carries every category series for this
        push, plus the single ``rootcoz.jobs.by_metadata`` point. It is
        skipped when the run aborted on rejected credentials
        (the same keys would fail again), and a metrics failure is recorded
        in the result details without rolling back the events already sent.
        A run with no failures still sends that one zero-filled request: the
        previous push's gauges are only reset by new points, never by silence.
        """
        failures = context.failures
        if not failures:
            headers = _auth_headers(self._api_key, self._app_key)
            logger.debug(
                "Datadog push: no failures for job=%s — resetting the metric"
                " scoreboard to zero",
                context.job_id,
            )
            async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
                reset_count, reset_error = await self._post_series(
                    client, context, int(time.time()), headers
                )
            return ExporterResult(
                success=False,
                message="No failures to push to Datadog.",
                details={
                    "pushed": 0,
                    "total": 0,
                    "errors": [],
                    "skipped": 0,
                    "series": reset_count,
                    "series_error": reset_error,
                },
            )

        pushed = 0
        skipped = 0
        series_emitted = 0
        series_error: str | None = None
        errors: list[str] = []
        consecutive_failures = 0
        auth_rejected = False
        abort_message: str | None = None
        headers = _auth_headers(self._api_key, self._app_key)
        # One id for this run: Datadog events are immutable, so a re-push can
        # only be told apart from the original by a per-run identifier.
        push_id = str(uuid.uuid4())
        # One timestamp for the whole push, so the metric points and the events
        # line up on the dashboard instead of straddling a second boundary.
        timestamp = int(time.time())
        logger.info(
            "Datadog push %s: emitting up to %d event(s) for job=%s to site=%s",
            push_id,
            len(failures),
            context.job_id,
            self._site,
        )
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT) as client:
            for index, failure in enumerate(failures):
                if not isinstance(failure, dict):
                    errors.append("Skipped non-dict failure entry")
                    consecutive_failures += 1
                    if consecutive_failures >= _CIRCUIT_BREAKER_THRESHOLD:
                        skipped = len(failures) - index - 1
                        abort_message = _circuit_breaker_message(skipped)
                        break
                    continue
                test_name = failure.get("test_name", "") or "(unnamed test)"
                event = self._build_event(
                    context, failure, push_id=push_id, timestamp=timestamp
                )
                try:
                    response = await client.post(
                        self._events_url, json=event, headers=headers
                    )
                    response.raise_for_status()
                    pushed += 1
                    consecutive_failures = 0
                    logger.debug(
                        "Datadog event accepted for test='%s', job=%s",
                        test_name,
                        context.job_id,
                    )
                except httpx.HTTPError as exc:
                    status, detail = _http_error_detail(exc)
                    msg = f"Failed to emit Datadog event for '{test_name}'" + (
                        f" ({detail})" if detail else ""
                    )
                    errors.append(msg)
                    logger.error(
                        "Datadog push failed for test='%s', job=%s: %s",
                        test_name,
                        context.job_id,
                        detail or exc,
                    )
                    if status in _AUTH_FAILURE_STATUSES:
                        # The key is bad — every remaining request would
                        # fail identically, so abort the whole push now.
                        auth_rejected = True
                        skipped = len(failures) - index - 1
                        abort_message = (
                            f"Datadog rejected the credentials (HTTP {status}) — "
                            f"push aborted, {skipped} event(s) skipped"
                        )
                        logger.error(
                            "Datadog push aborted: credentials rejected (HTTP %s),"
                            " job=%s",
                            status,
                            context.job_id,
                        )
                        break
                    consecutive_failures += 1
                    if consecutive_failures >= _CIRCUIT_BREAKER_THRESHOLD:
                        # Outage: stop burning a 30s timeout per event.
                        skipped = len(failures) - index - 1
                        abort_message = _circuit_breaker_message(skipped)
                        logger.warning(
                            "Datadog push circuit-breaker tripped after %d "
                            "consecutive failures, job=%s, skipped=%d",
                            _CIRCUIT_BREAKER_THRESHOLD,
                            context.job_id,
                            skipped,
                        )
                        break

            # The scoreboard is one request for the whole push. Skipped only
            # when the credentials were rejected — the same keys would fail
            # again — and never allowed to undo the events already sent.
            if not auth_rejected:
                series_emitted, series_error = await self._post_series(
                    client, context, timestamp, headers
                )

        success = pushed > 0 and not errors and not series_error
        if abort_message:
            message = abort_message
        elif errors:
            message = errors[0]
        elif series_error:
            message = series_error
        elif success:
            message = f"Pushed {pushed} Datadog event(s)"
        else:
            message = "Push completed with no events"

        return ExporterResult(
            success=success,
            message=message,
            details={
                "pushed": pushed,
                "total": len(failures),
                "errors": errors,
                "skipped": skipped,
                "series": series_emitted,
                "series_error": series_error,
            },
        )
