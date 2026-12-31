"""Greenwave WaiverDB exporter plugin.

Submits reviewed waivers (human-reviewed or auto-reviewed) to `WaiverDB`_
(API v1.0) using the waiver metadata attached to the analysis job at submission
time.

Push flow:

1. Validate ``context.waiver`` (``subject_type``, ``subject_identifier``,
   ``product_version``, ``testcases``) and any per-push ``testcases`` subset
   selection before any HTTP call.
2. Verify the scope has failures and that reviewer data is available.
3. Verify whole-push eligibility across every failure in scope: zero malformed
   entries and every failure reviewed (by a human or auto-reviewed via
   ``storage.AI_SYSTEM_USERNAME``).
4. Render the waiver comment (admin-configured template, with any optional
   user comment appended on a new line).
5. Submit one ``POST <waiver_api_base>/waivers/`` request per selected testcase
   sequentially over a single ``httpx.AsyncClient``.

.. _WaiverDB: https://waiverdb.fedoraproject.org/
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from rootcoz import get_child_logger
from rootcoz.config import (
    DEFAULT_GREENWAVE_WAIVER_COMMENT,
    MAX_GREENWAVE_TESTCASES,
    Settings,
)
from rootcoz.exporters.base import (
    ExportContext,
    Exporter,
    ExporterPrerequisiteError,
    ExporterResult,
    ReviewersUnavailable,
)
from rootcoz.exporters.greenwave_auth import (
    GreenwaveAuth,
    UserSSOGreenwaveTokens,
    _greenwave_file_path_placeholders,
    build_greenwave_auth,
    scrub_greenwave_paths,
)
from rootcoz.models import FailureAnalysis, WaiverConfig
from rootcoz.storage import AI_SYSTEM_USERNAME, effective_override
from rootcoz.url_utils import (
    has_whitespace_or_control,
    redact_urls_in_text,
    sanitize_http_href,
    strip_url_userinfo_in_text,
)
from rootcoz.utils import (
    redact_key_echo,
    sanitize_gating_free_text,
    sanitize_gating_identifier,
    single_line_diagnostic,
    strip_control_chars,
    strip_gating_text,
)

logger = get_child_logger(__name__)

#: HTTP timeout for WaiverDB calls, mirroring the Report Portal exporter.
_DEFAULT_TIMEOUT = 30.0

#: WaiverDB REST API version suffix.
_WAIVERDB_API_SUFFIX = "/api/v1.0"

#: Maximum WaiverDB pagination pages followed when reading waiver status.
_MAX_WAIVER_STATUS_PAGES = 5

#: Maximum response body size (bytes) accepted per WaiverDB status page.
_MAX_WAIVER_STATUS_PAGE_BYTES = 5 * 1024 * 1024

#: Maximum response body size (bytes) read from a refused WaiverDB request. A
#: larger body is not a reason meant for a person, so only the status is shown.
_MAX_WAIVER_ERROR_BYTES = 64 * 1024

#: Clear prerequisite error when a job lacks waiver metadata.
_MISSING_WAIVER_METADATA_ERROR = "This job has no waiver metadata. Send a waiver object when submitting the analysis."

#: Clear prerequisite error when a job's waiver metadata fails validation.
_INVALID_WAIVER_METADATA_ERROR = "This job's waiver metadata is invalid."

#: Label rendered in ``{reviewed_by}`` when any waived failure was auto-reviewed.
AUTO_REVIEWED_BY_LABEL = "Auto-reviewed by RootCoz"

_WAIVER_COMMENT_VAR_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")


def _format_waiver_reviewers(reviewers: Sequence[str]) -> str:
    """Format sanitized reviewers for ``{reviewed_by}`` in waiver comments."""
    human_reviewers: list[str] = []
    seen: set[str] = set()
    has_auto_reviewed = False
    for item in reviewers:
        cleaned = strip_gating_text(item).strip()
        if not cleaned:
            continue
        if cleaned in (AI_SYSTEM_USERNAME, AUTO_REVIEWED_BY_LABEL):
            has_auto_reviewed = True
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            human_reviewers.append(cleaned)
    return ", ".join(
        [*human_reviewers, *([AUTO_REVIEWED_BY_LABEL] if has_auto_reviewed else [])]
    )


def _resolve_scope_identity(context: ExportContext) -> tuple[str, str]:
    """Return sanitized ``(job_name, build_number)`` for the pushed scope."""
    scoped_child_job = strip_gating_text(context.child_job_name or "").strip()
    job_name = scoped_child_job or strip_gating_text(context.job_name or "").strip()
    if scoped_child_job:
        build_number = (
            str(context.child_build_number)
            if (
                context.child_build_number is not None
                and context.child_build_number > 0
            )
            else ""
        )
    else:
        raw_build = strip_gating_text(context.build_number or "").strip()
        build_number = "" if raw_build == "0" else raw_build
    return job_name, build_number


def render_waiver_comment(
    context: ExportContext,
    *,
    reviewers: Sequence[str],
    classifications: Sequence[str],
    explicit_comment: str = "",
    template: str | None = None,
) -> str:
    """Render the WaiverDB comment for a push.

    Always renders the admin-configured *template* (falling back to
    :data:`DEFAULT_GREENWAVE_WAIVER_COMMENT` when unset/blank) via single-pass
    regex substitution for ``{reviewed_by}``, ``{waived_by}``,
    ``{report_url}``, ``{classification}``, ``{job_name}``, and
    ``{build_number}`` — never ``str.format()``.

    If *explicit_comment* is non-empty after sanitization, it is appended on a
    new line (``\\n``) at the end of the admin-generated comment; it never
    replaces or suppresses the admin-generated comment.
    """
    actor = strip_gating_text(context.pushed_by or "").strip() or "rootcoz"
    reviewers_str = _format_waiver_reviewers(reviewers)
    classifications_str = (
        ", ".join(
            dict.fromkeys(
                c
                for c in (strip_gating_text(cls).strip() for cls in classifications)
                if c
            )
        )
        or "UNCLASSIFIED"
    )
    job_name, build_number = _resolve_scope_identity(context)
    report_url = sanitize_http_href(context.report_url or "").strip()
    variables = {
        "reviewed_by": reviewers_str,
        "waived_by": actor,
        "report_url": report_url,
        "classification": classifications_str,
        "job_name": job_name,
        "build_number": build_number,
    }

    def _substitute(tpl: str) -> str:
        return _WAIVER_COMMENT_VAR_RE.sub(
            lambda m: variables[m.group(1)] if m.group(1) in variables else m.group(0),
            tpl,
        )

    effective_template = (
        sanitize_gating_free_text(template) or DEFAULT_GREENWAVE_WAIVER_COMMENT
    )
    rendered = sanitize_gating_free_text(_substitute(effective_template))
    base_comment = (
        rendered
        or sanitize_gating_free_text(_substitute(DEFAULT_GREENWAVE_WAIVER_COMMENT))
        or ""
    )
    cleaned_explicit = sanitize_gating_free_text(explicit_comment)
    if cleaned_explicit:
        return (
            f"{base_comment}\n{cleaned_explicit}" if base_comment else cleaned_explicit
        )
    return base_comment


def normalize_waiverdb_api_base(url: str) -> str:
    """Normalize a WaiverDB base URL to ``<base>/api/v1.0`` without doubling."""
    base = url.rstrip("/")
    if base.endswith(_WAIVERDB_API_SUFFIX):
        return base
    return f"{base}{_WAIVERDB_API_SUFFIX}"


def _positive_integer_response_id(resp: httpx.Response) -> int | None:
    """Extract a positive integer top-level ``id`` field from a JSON response."""
    try:
        body = resp.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    identifier = body.get("id")
    if (
        isinstance(identifier, int)
        and not isinstance(identifier, bool)
        and identifier > 0
    ):
        return identifier
    return None


def _build_result_details(
    *,
    pushed: int = 0,
    skipped: int = 0,
    waived: int = 0,
    errors: Sequence[str] = (),
    waiver_ids: Sequence[int] = (),
    subject_type: str | None = None,
    subject_identifier: str | None = None,
    product_version: str | None = None,
    testcase: str | None = None,
    testcases: Sequence[str] | None = None,
    waived_testcases: Sequence[str] | None = None,
    failed_testcases: Sequence[str] | None = None,
    waiver_attempted: bool | None = None,
    auto_reviewed_failures: int | None = None,
) -> dict[str, Any]:
    """Build the ``ExporterResult.details`` payload shared by every return."""
    inner: dict[str, Any] = {"waiver_ids": list(waiver_ids)}
    if subject_type is not None:
        inner["subject_type"] = subject_type
    if subject_identifier is not None:
        inner["subject_identifier"] = subject_identifier
    if product_version is not None:
        inner["product_version"] = product_version
    effective_testcase = (
        testcase
        if testcase is not None
        else (testcases[0] if testcases is not None and len(testcases) == 1 else None)
    )
    if effective_testcase is not None:
        inner["testcase"] = effective_testcase
    if testcases is not None:
        inner["testcases"] = list(testcases)
    if waived_testcases is not None:
        inner["waived_testcases"] = list(waived_testcases)
    if failed_testcases is not None:
        inner["failed_testcases"] = list(failed_testcases)
    if waiver_attempted is not None:
        inner["waiver_attempted"] = waiver_attempted
    if auto_reviewed_failures is not None and auto_reviewed_failures > 0:
        inner["auto_reviewed_failures"] = auto_reviewed_failures
    return {
        "pushed": pushed,
        "skipped": skipped,
        "waived": waived,
        "errors": list(errors),
        "details": inner,
    }


def _validation_error_summary(exc: ValidationError) -> str:
    """Human-readable, input-free summary of a pydantic ``ValidationError``."""
    return _validation_entries_summary(exc.errors()) or "schema validation failed"


def _validation_entries_summary(entries: Iterable[Mapping[str, Any]]) -> str:
    """Join pydantic error entries as ``"<loc>: <msg>"``, never their input."""
    parts: list[str] = []
    for err in entries:
        loc = err.get("loc", ())
        if isinstance(loc, (list, tuple)):
            loc = ".".join(str(part) for part in loc)
        parts.append(f"{loc or '<root>'}: {err.get('msg', 'invalid value')}")
    return "; ".join(parts)


def _coerce_failure(raw: Any) -> tuple[FailureAnalysis | None, str]:
    """Parse one stored failure entry without echoing rejected input."""
    if not isinstance(raw, dict):
        return None, "entry is not an object"
    try:
        return FailureAnalysis(**raw), ""
    except ValidationError as exc:
        return None, _validation_error_summary(exc)


def _effective_classification(failure: FailureAnalysis, context: ExportContext) -> str:
    """Resolve a failure's authoritative classification for gating writes.

    Human overrides in ``context.effective_classifications`` win over the
    stored analysis JSON.
    """
    override = effective_override(
        context.effective_classifications,
        failure.test_name,
        context.child_job_name or "",
        context.child_build_number or 0,
    )
    return (
        strip_gating_text(override or failure.analysis.classification).strip().upper()
    )


def _sanitize_error(exc: Exception) -> str:
    """Reduce an exception to a safe message with control chars/userinfo stripped."""
    message = str(exc) or exc.__class__.__name__
    return strip_url_userinfo_in_text(strip_control_chars(message))


def _effective_port(scheme: str, port: int | None) -> int | None:
    if port is not None:
        return port
    if scheme == "http":
        return 80
    if scheme == "https":
        return 443
    return None


def _is_allowed_waiver_page_url(waivers_url: str, candidate_url: str) -> bool:
    """Return True iff *candidate_url* matches *waivers_url*'s origin and path."""
    if (
        not isinstance(candidate_url, str)
        or not candidate_url
        or has_whitespace_or_control(candidate_url)
    ):
        return False
    try:
        base = urlsplit(waivers_url)
        cand = urlsplit(candidate_url)
    except ValueError:
        return False
    base_scheme = base.scheme.lower()
    cand_scheme = cand.scheme.lower()
    if cand_scheme not in ("http", "https") or cand_scheme != base_scheme:
        return False
    if cand.username is not None or cand.password is not None:
        return False
    base_host = (base.hostname or "").lower()
    cand_host = (cand.hostname or "").lower()
    if not base_host or cand_host != base_host:
        return False
    try:
        base_port = _effective_port(base_scheme, base.port)
        cand_port = _effective_port(cand_scheme, cand.port)
    except ValueError:
        return False
    if cand_port != base_port:
        return False
    if ".." in cand.path.split("/"):
        return False
    base_waivers_path = base.path.rstrip("/")
    cand_path = cand.path.rstrip("/")
    return cand_path == base_waivers_path


async def _read_bounded_json(response: httpx.Response, max_bytes: int) -> Any:
    """Read a JSON response body up to *max_bytes*, failing closed if exceeded."""
    raw_content_length = response.headers.get("content-length")
    if raw_content_length is not None:
        try:
            content_length = int(raw_content_length.strip())
        except ValueError:
            content_length = -1
        if content_length > max_bytes:
            raise RuntimeError(
                f"WaiverDB response exceeded maximum allowed size ({max_bytes} bytes)"
            )
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise RuntimeError(
                f"WaiverDB response exceeded maximum allowed size ({max_bytes} bytes)"
            )
        chunks.append(chunk)
    try:
        return json.loads(b"".join(chunks))
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError("WaiverDB returned invalid JSON") from exc


def _refusal_reason(payload: Any) -> str:
    """Return the reason in a WaiverDB error body, or ``""`` when it has none.

    WaiverDB answers ``{"message": "<text>"}``, or ``{"validation_error":
    [{"loc": [...], "msg": "<text>"}, ...]}`` for an invalid request. Any other
    body comes from something else, such as a proxy, and is never echoed.
    """
    if not isinstance(payload, dict):
        return ""
    message = payload.get("message")
    if isinstance(message, str):
        return message
    entries = payload.get("validation_error")
    if isinstance(entries, list):
        return _validation_entries_summary(e for e in entries if isinstance(e, dict))
    return ""


def _sent_credentials(request: httpx.Request) -> list[str]:
    """Return the secret parts of the request's ``Authorization`` header."""
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    value = value.strip()
    if not value:
        return []
    if scheme.lower() != "basic":
        return [value]
    try:
        password = base64.b64decode(value).decode().partition(":")[2]
    except binascii.Error, UnicodeDecodeError:
        return [value]
    return [value, password]


def _record_sort_key(record: dict[str, Any]) -> tuple[str, int]:
    """Chronological tie-breaker ``(timestamp, id)`` for WaiverDB records."""
    raw_ts = record.get("timestamp")
    ts = str(raw_ts) if raw_ts is not None else ""
    raw_id = record.get("id")
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        rec_id = raw_id
    elif isinstance(raw_id, str):
        try:
            rec_id = int(raw_id)
        except ValueError:
            rec_id = 0
    else:
        rec_id = 0
    return (ts, rec_id)


class GreenwaveExporter(Exporter):
    """Exporter submitting reviewed waivers (human or auto-reviewed) to WaiverDB.

    Args:
        settings: Application settings. Construction validates ``GREENWAVE_URL``
            and the selected ``greenwave_auth_mode`` fields, raising
            :class:`ExporterPrerequisiteError` (HTTP 422) when incomplete.
        user_sso_tokens: The calling user's browser Red Hat SSO token for
            ``sso`` mode; every other mode ignores it.
    """

    NAME = "greenwave"
    DISPLAY_NAME = "Greenwave"

    #: Waivers require per-job waiver/subject metadata; auto-push is opt-in and
    #: runs only when valid waiver metadata and a non-``sso`` auth mode are
    #: configured.
    requires_subject_identifier = True

    #: Reads ``ExportContext.effective_classifications`` — human overrides are
    #: authoritative for gating writes.
    needs_effective_classifications = True

    def __init__(
        self,
        settings: Settings,
        *,
        user_sso_tokens: UserSSOGreenwaveTokens | None = None,
    ) -> None:
        if not settings.greenwave_url:
            raise ExporterPrerequisiteError(
                "Greenwave requires GREENWAVE_URL (WaiverDB API URL) to be configured"
            )
        self._settings = settings
        self._auth: GreenwaveAuth = build_greenwave_auth(
            settings, user_sso_tokens=user_sso_tokens
        )
        self._path_placeholders = _greenwave_file_path_placeholders(settings)
        self._waiver_api_base = normalize_waiverdb_api_base(settings.greenwave_url)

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
        """Always ``True`` once constructed (enablement is gated before init)."""
        return True

    # -- Internals -------------------------------------------------------------

    def _client_kwargs(self) -> dict[str, Any]:
        """Shared ``httpx.AsyncClient`` constructor arguments."""
        kwargs = self._auth.client_kwargs()
        kwargs["timeout"] = _DEFAULT_TIMEOUT
        kwargs["follow_redirects"] = False
        return kwargs

    def _safe_error(self, exc: Exception) -> str:
        """Sanitize an exception message and scrub configured Greenwave paths."""
        return scrub_greenwave_paths(_sanitize_error(exc), self._path_placeholders)

    async def _refusal(self, response: httpx.Response) -> str:
        """Describe a refused request: the HTTP status and WaiverDB's own reason.

        The reason is remote text, so everything that could be a secret is
        removed before it reaches a log or a caller.
        """
        message = f"WaiverDB returned HTTP {response.status_code}"
        try:
            payload = await _read_bounded_json(response, _MAX_WAIVER_ERROR_BYTES)
        except RuntimeError, httpx.HTTPError:
            return message
        reason = single_line_diagnostic(_refusal_reason(payload))
        if not reason:
            return message
        for secret in _sent_credentials(response.request):
            reason = redact_key_echo(reason, secret) or ""
        reason = scrub_greenwave_paths(
            redact_urls_in_text(reason), self._path_placeholders
        )
        return f"{message}: {reason}"

    # -- Validation & Status ---------------------------------------------------

    @classmethod
    def validate_waiver_metadata(
        cls,
        waiver: Any,
    ) -> tuple[str, str, str, list[str]]:
        """Validate a job's stored waiver dict via :class:`WaiverConfig`.

        Returns:
            ``(subject_type, subject_identifier, product_version, testcases)``.

        Raises:
            ExporterPrerequisiteError: When waiver metadata is absent or
                invalid.
        """
        if not isinstance(waiver, dict) or not waiver:
            raise ExporterPrerequisiteError(_MISSING_WAIVER_METADATA_ERROR)
        try:
            config = WaiverConfig.model_validate(waiver)
        except ValidationError:
            raise ExporterPrerequisiteError(_INVALID_WAIVER_METADATA_ERROR) from None
        return (
            config.subject_type,
            config.subject_identifier,
            config.product_version,
            list(config.testcases),
        )

    async def fetch_waiver_status(
        self,
        waiver: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Query WaiverDB for the latest waiver status of each testcase.

        Queries ``GET <waiver_api_base>/waivers/`` with ``subject_type``,
        ``subject_identifier``, ``product_version``, and ``limit=100``,
        following same-origin, same-path ``next`` pagination links up to
        :data:`_MAX_WAIVER_STATUS_PAGES` pages.

        Raises:
            ExporterPrerequisiteError: When *waiver* is missing or invalid.
            RuntimeError: When WaiverDB returns an HTTP error, invalid or
                oversized payload, or transport/auth failure (always sanitized
                — no secrets or configured file paths).
        """
        subject_type, subject_identifier, product_version, testcases = (
            self.validate_waiver_metadata(waiver)
        )
        waiver_url = f"{self._waiver_api_base}/waivers/"
        auth = (
            self._auth.auth if self._auth.auth is not None else httpx.USE_CLIENT_DEFAULT
        )
        query_params: dict[str, Any] = {
            "subject_type": subject_type,
            "subject_identifier": subject_identifier,
            "product_version": product_version,
            "limit": 100,
        }

        records: list[dict[str, Any]] = []
        seen_next_urls: set[str] = set()
        next_url: str | None = None

        try:
            async with httpx.AsyncClient(**self._client_kwargs()) as active_client:
                for page in range(_MAX_WAIVER_STATUS_PAGES):
                    if page == 0:
                        stream_ctx = active_client.stream(
                            "GET",
                            waiver_url,
                            params=query_params,
                            auth=auth,
                        )
                    else:
                        assert next_url is not None
                        stream_ctx = active_client.stream(
                            "GET",
                            next_url,
                            auth=auth,
                        )
                    async with stream_ctx as raw_response:
                        if raw_response.status_code != 200:
                            raise RuntimeError(await self._refusal(raw_response))
                        payload = await _read_bounded_json(
                            raw_response, _MAX_WAIVER_STATUS_PAGE_BYTES
                        )
                    if not isinstance(payload, dict):
                        raise TypeError(
                            "WaiverDB returned an unexpected non-object response"
                        )
                    page_data = payload.get("data", [])
                    if not isinstance(page_data, list):
                        raise TypeError(
                            "WaiverDB returned an unexpected 'data' payload"
                        )
                    records.extend(item for item in page_data if isinstance(item, dict))

                    raw_next = payload.get("next")
                    if not raw_next:
                        break
                    if not isinstance(raw_next, str) or not _is_allowed_waiver_page_url(
                        waiver_url, raw_next
                    ):
                        logger.warning(
                            "Ignoring WaiverDB pagination 'next' URL with disallowed origin or path"
                        )
                        break
                    if raw_next in seen_next_urls:
                        break
                    seen_next_urls.add(raw_next)
                    next_url = raw_next
        except ExporterPrerequisiteError, RuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Failed to query WaiverDB: {self._safe_error(exc)}"
            ) from None

        statuses: list[dict[str, Any]] = []
        for tc in testcases:
            matching = [
                rec
                for rec in records
                if rec.get("testcase") == tc
                and rec.get("subject_identifier") == subject_identifier
                and (
                    rec.get("subject_type") is None
                    or rec.get("subject_type") == subject_type
                )
                and (
                    rec.get("product_version") is None
                    or rec.get("product_version") == product_version
                )
            ]
            latest = max(matching, key=_record_sort_key) if matching else None
            if latest is not None and latest.get("waived") is True:
                raw_id = latest.get("id")
                waiver_id = (
                    raw_id
                    if isinstance(raw_id, int)
                    and not isinstance(raw_id, bool)
                    and raw_id > 0
                    else None
                )
                raw_username = latest.get("username")
                username = (
                    strip_gating_text(raw_username).strip() or None
                    if isinstance(raw_username, str)
                    else None
                )
                raw_timestamp = latest.get("timestamp")
                timestamp = (
                    strip_gating_text(raw_timestamp).strip() or None
                    if isinstance(raw_timestamp, str)
                    else None
                )
                raw_comment = latest.get("comment")
                comment = (
                    sanitize_gating_free_text(raw_comment)
                    if isinstance(raw_comment, str)
                    else None
                )
                statuses.append(
                    {
                        "testcase": tc,
                        "waived": True,
                        "waiver_id": waiver_id,
                        "username": username,
                        "timestamp": timestamp,
                        "comment": comment,
                    }
                )
            else:
                statuses.append(
                    {
                        "testcase": tc,
                        "waived": False,
                        "waiver_id": None,
                        "username": None,
                        "timestamp": None,
                        "comment": None,
                    }
                )
        return statuses

    # -- Push ------------------------------------------------------------------

    @classmethod
    def validate_push_fields(
        cls,
        context: ExportContext,
        settings: Settings | None = None,
    ) -> tuple[str, str, list[str], str, str]:
        """Validate ``context.waiver`` and per-push testcase/comment inputs.

        Returns:
            ``(subject_type, subject_identifier, selected_testcases,
            product_version, explicit_waiver_comment)``.

        Raises:
            ExporterPrerequisiteError: When the job lacks complete waiver
                metadata, or when push-time ``testcases`` exceeds
                :data:`MAX_GREENWAVE_TESTCASES`, is empty, contains blank
                entries, or requests a testcase not present in
                ``context.waiver["testcases"]``.
        """
        _ = settings  # Kept for signature compatibility with callers.
        subject_type, subject_identifier, product_version, allowed_testcases = (
            cls.validate_waiver_metadata(context.waiver)
        )

        # Resolve selected testcases: explicit context.testcases > context.testcase > all allowed.
        selected_testcases: list[str]
        if context.testcases is not None:
            if len(context.testcases) > MAX_GREENWAVE_TESTCASES:
                raise ExporterPrerequisiteError(
                    f"Greenwave waiver supports at most {MAX_GREENWAVE_TESTCASES} "
                    f"testcases per push (got {len(context.testcases)})"
                )
            if not context.testcases:
                raise ExporterPrerequisiteError(
                    "Greenwave waiver requires at least one testcase"
                )
            raw_selected: list[str] = []
            for entry in context.testcases:
                cleaned = (
                    sanitize_gating_identifier(entry)
                    if isinstance(entry, str)
                    else None
                )
                if not cleaned:
                    raise ExporterPrerequisiteError(
                        "Greenwave waiver requires non-empty testcase values"
                    )
                raw_selected.append(cleaned)
            selected_testcases = list(dict.fromkeys(raw_selected))
        elif context.testcase is not None:
            cleaned_tc = sanitize_gating_identifier(context.testcase)
            if not cleaned_tc:
                raise ExporterPrerequisiteError(
                    "Greenwave waiver requires non-empty testcase values"
                )
            selected_testcases = [cleaned_tc]
        else:
            selected_testcases = list(allowed_testcases)

        allowed_set = set(allowed_testcases)
        unknown = [tc for tc in selected_testcases if tc not in allowed_set]
        if unknown:
            raise ExporterPrerequisiteError(
                f"Unknown testcase(s) not in this job's waiver metadata: "
                f"{', '.join(unknown)}"
            )

        explicit_waiver_comment = (
            sanitize_gating_free_text(context.waiver_comment) or ""
        )
        return (
            subject_type,
            subject_identifier,
            selected_testcases,
            product_version,
            explicit_waiver_comment,
        )

    async def push(self, context: ExportContext) -> ExporterResult:
        """Validate scope eligibility and submit one WaiverDB waiver per testcase."""
        # 1. Validate waiver metadata & per-push testcase/comment inputs.
        (
            subject_type,
            subject_identifier,
            testcases,
            product_version,
            explicit_comment,
        ) = self.validate_push_fields(context, settings=self._settings)

        # 2. Scope must contain at least one failure to waive.
        if not context.failures:
            return ExporterResult(
                success=False,
                message="No failures to waive",
                details=_build_result_details(
                    errors=["No failures in this scope to waive."],
                    subject_type=subject_type,
                    subject_identifier=subject_identifier,
                    product_version=product_version,
                    testcases=testcases,
                ),
            )

        # 3. Refuse when reviewer lookup failed — cannot verify reviewed failures.
        if context.reviews_unavailable:
            raise ReviewersUnavailable(
                "Greenwave refused the push: reviewer lookup failed, so "
                "reviewed failures cannot be verified. No waiver was "
                "submitted; retry once the review data is readable."
            )

        # 4. Validate whole-push eligibility across ALL failures in scope.
        malformed_count = 0
        unreviewed_count = 0
        auto_reviewed_count = 0
        classifications: list[str] = []
        reviewers: list[str] = []

        for index, raw_failure in enumerate(context.failures):
            failure, reason = _coerce_failure(raw_failure)
            if failure is None:
                malformed_count += 1
                logger.warning(
                    "Greenwave push: failure[%d] for job_id=%s is not usable: %s",
                    index,
                    context.job_id,
                    reason,
                )
                continue

            classification = _effective_classification(failure, context)
            classifications.append(classification)

            reviewer = strip_gating_text(
                context.reviewed_by.get(failure.test_name, "")
            ).strip()
            if not reviewer:
                unreviewed_count += 1
            elif reviewer == AI_SYSTEM_USERNAME:
                auto_reviewed_count += 1
                reviewers.append(AI_SYSTEM_USERNAME)
            else:
                reviewers.append(reviewer)

        block_reasons: list[str] = []
        if malformed_count:
            block_reasons.append(f"{malformed_count} malformed/uncoercible failure(s)")
        if unreviewed_count:
            block_reasons.append(f"{unreviewed_count} unreviewed failure(s)")

        if block_reasons:
            return ExporterResult(
                success=False,
                message="Greenwave waiver blocked",
                details=_build_result_details(
                    skipped=len(context.failures),
                    errors=block_reasons,
                    subject_type=subject_type,
                    subject_identifier=subject_identifier,
                    product_version=product_version,
                    testcases=testcases,
                ),
            )

        # 5. Render the WaiverDB comment (admin template + optional appended user comment).
        waiver_comment = render_waiver_comment(
            context,
            reviewers=reviewers,
            classifications=classifications,
            explicit_comment=explicit_comment,
            template=self._settings.greenwave_default_waiver_comment,
        )

        # 6. Submit one POST <waiver_api_base>/waivers/ request per testcase
        # sequentially over a single HTTP client.
        waiver_url = f"{self._waiver_api_base}/waivers/"
        multi = len(testcases) > 1
        auth = (
            self._auth.auth if self._auth.auth is not None else httpx.USE_CLIENT_DEFAULT
        )

        def _all_failed(error: str) -> ExporterResult:
            return ExporterResult(
                success=False,
                message=(
                    "Failed to submit waivers to Greenwave"
                    if multi
                    else "Failed to submit waiver to Greenwave"
                ),
                details=_build_result_details(
                    errors=[error],
                    subject_type=subject_type,
                    subject_identifier=subject_identifier,
                    product_version=product_version,
                    testcases=testcases,
                    waived_testcases=[],
                    failed_testcases=testcases,
                    waiver_attempted=True,
                    auto_reviewed_failures=auto_reviewed_count or None,
                ),
            )

        try:
            client = httpx.AsyncClient(**self._client_kwargs())
        except Exception as exc:  # noqa: BLE001
            safe_error = self._safe_error(exc)
            logger.warning(
                "Greenwave HTTP client setup failed for job_id=%r: %s",
                context.job_id,
                safe_error,
            )
            return _all_failed(safe_error)

        # Track __aenter__ completion and loop completion separately so partial
        # __aenter__ errors/cancellations still clean up `client` and scrub
        # paths, while __aexit__ teardown errors after the POST loop are logged
        # with scrubbed paths without masking recorded waiver outcomes.
        waived_testcases: list[str] = []
        failed_testcases: list[str] = []
        waiver_ids: list[int] = []
        errors: list[str] = []
        entered = False
        loop_completed = False
        try:
            async with client as active_client:
                entered = True
                for tc in testcases:
                    waiver_payload: dict[str, Any] = {
                        "subject_type": subject_type,
                        "subject_identifier": subject_identifier,
                        "testcase": tc,
                        "waived": True,
                        "product_version": product_version,
                        "comment": waiver_comment,
                    }
                    try:
                        async with active_client.stream(
                            "POST",
                            waiver_url,
                            json=waiver_payload,
                            auth=auth,
                        ) as raw_response:
                            logger.debug(
                                "Greenwave waiver %s: POST %s -> HTTP %s",
                                tc,
                                waiver_url,
                                raw_response.status_code,
                            )
                            if raw_response.status_code not in (200, 201):
                                raise RuntimeError(await self._refusal(raw_response))
                            await raw_response.aread()
                        waiver_id = _positive_integer_response_id(raw_response)
                        if waiver_id is None:
                            raise ValueError(
                                f"WaiverDB returned HTTP {raw_response.status_code} "
                                "without a usable waiver 'id'"
                            )
                        waived_testcases.append(tc)
                        waiver_ids.append(waiver_id)
                    except Exception as exc:  # noqa: BLE001
                        safe_error = self._safe_error(exc)
                        logger.warning(
                            "WaiverDB waiver submission failed for job_id=%s testcase=%s: %s",
                            context.job_id,
                            tc,
                            safe_error,
                        )
                        failed_testcases.append(tc)
                        errors.append(f"{tc}: {safe_error}" if multi else safe_error)
                loop_completed = True
        except BaseException as exc:
            if not entered:
                try:
                    await client.aclose()
                except Exception as close_exc:  # noqa: BLE001
                    logger.warning(
                        "Greenwave HTTP client teardown failed for job_id=%s testcases=%s: %s",
                        context.job_id,
                        testcases,
                        self._safe_error(close_exc),
                    )
                if isinstance(exc, Exception):
                    safe_error = self._safe_error(exc)
                    logger.warning(
                        "Greenwave HTTP client setup failed for job_id=%r: %s",
                        context.job_id,
                        safe_error,
                    )
                    return _all_failed(safe_error)
                raise
            if isinstance(exc, Exception):
                logger.warning(
                    "Greenwave HTTP client teardown failed for job_id=%s testcases=%s: %s",
                    context.job_id,
                    testcases,
                    self._safe_error(exc),
                )
                if not loop_completed:
                    raise
            else:
                raise

        # 7. Return structured result covering full, partial, or zero waivers.
        waived_count = len(waived_testcases)
        if not failed_testcases:
            message = (
                "Submitted waiver to Greenwave"
                if waived_count == 1
                else f"Submitted {waived_count} waivers to Greenwave"
            )
            return ExporterResult(
                success=True,
                message=message,
                details=_build_result_details(
                    pushed=waived_count,
                    waived=waived_count,
                    waiver_ids=waiver_ids,
                    subject_type=subject_type,
                    subject_identifier=subject_identifier,
                    product_version=product_version,
                    testcases=testcases,
                    waived_testcases=waived_testcases,
                    failed_testcases=failed_testcases,
                    waiver_attempted=True,
                    auto_reviewed_failures=auto_reviewed_count or None,
                ),
            )
        if waived_testcases:
            return ExporterResult(
                success=False,
                message=f"Submitted {waived_count} of {len(testcases)} waivers to Greenwave",
                details=_build_result_details(
                    pushed=waived_count,
                    waived=waived_count,
                    errors=errors,
                    waiver_ids=waiver_ids,
                    subject_type=subject_type,
                    subject_identifier=subject_identifier,
                    product_version=product_version,
                    testcases=testcases,
                    waived_testcases=waived_testcases,
                    failed_testcases=failed_testcases,
                    waiver_attempted=True,
                    auto_reviewed_failures=auto_reviewed_count or None,
                ),
            )
        return ExporterResult(
            success=False,
            message=(
                "Failed to submit waivers to Greenwave"
                if multi
                else "Failed to submit waiver to Greenwave"
            ),
            details=_build_result_details(
                errors=errors,
                subject_type=subject_type,
                subject_identifier=subject_identifier,
                product_version=product_version,
                testcases=testcases,
                waived_testcases=waived_testcases,
                failed_testcases=failed_testcases,
                waiver_attempted=True,
                auto_reviewed_failures=auto_reviewed_count or None,
            ),
        )
