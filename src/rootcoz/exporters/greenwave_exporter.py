"""Greenwave WaiverDB exporter plugin.

Submits a single human-reviewed waiver to `WaiverDB`_ (API v1.0) to lift an
existing failed gating testcase for a build/artifact.

Push flow:

1. Resolve omitted (``None``) per-push fields from configured
   ``GREENWAVE_DEFAULT_*`` templates (failing closed when a configured
   template has an unresolved placeholder) or, when unset, generic job
   fallbacks: ``subject_identifier`` falls back to a matched
   ``GREENWAVE_TAG_PATTERN`` tag, then ``<job_name>-<build_number>`` (or
   ``<job_name>``); ``testcase`` falls back to ``<job_name>``;
   ``product_version`` falls back to ``job_metadata.version`` (no fabricated
   fallback); and optional ``waiver_comment`` resolves only from
   ``GREENWAVE_DEFAULT_WAIVER_COMMENT``.
   Validate the 3 required gating-identity fields before any HTTP call.
2. Verify the scope has failures and that reviewer data is available.
3. Verify whole-push eligibility across every failure in scope: zero malformed
   entries and every failure reviewed by a human (never
   ``storage.AI_SYSTEM_USERNAME``).
4. Submit one ``POST <waiver_api_base>/waivers/`` request with the RootCoz
   attribution comment (and optional extra ``waiver_comment`` appended).

.. _WaiverDB: https://waiverdb.fedoraproject.org/
"""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
from pydantic import ValidationError

from rootcoz import get_child_logger
from rootcoz.config import (
    DEFAULT_GREENWAVE_TAG_PATTERN,
    GREENWAVE_RESERVED_TAG_GROUPS,
    GREENWAVE_TAG_PATTERN_MAX_LENGTH,
    GREENWAVE_TEMPLATE_VARS,  # noqa: F401
    Settings,
    normalize_greenwave_subject_type,
    validate_greenwave_tag_pattern,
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
from rootcoz.models import FailureAnalysis
from rootcoz.storage import AI_SYSTEM_USERNAME, effective_override
from rootcoz.url_utils import sanitize_http_href, strip_url_userinfo_in_text
from rootcoz.utils import (
    sanitize_gating_free_text,
    sanitize_gating_identifier,
    strip_control_chars,
    strip_gating_text,
)

logger = get_child_logger(__name__)

#: HTTP timeout for WaiverDB calls, mirroring the Report Portal exporter.
_DEFAULT_TIMEOUT = 30.0

#: WaiverDB REST API version suffix.
_WAIVERDB_API_SUFFIX = "/api/v1.0"

#: Maximum number of testcase entries allowed in a single Greenwave push.
_MAX_GREENWAVE_TESTCASES = 50

_GREENWAVE_TEMPLATE_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")
_LITERAL_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z][A-Za-z0-9_]*)\}")


def find_literal_placeholders(value: str) -> list[str]:
    """Return deduplicated literal ``{name}`` placeholders in appearance order."""
    return list(
        dict.fromkeys(
            match.group(0) for match in _LITERAL_PLACEHOLDER_RE.finditer(value)
        )
    )


def blank_if_placeholders(value: str) -> str:
    """Return '' when ``value`` still contains literal ``{placeholder}`` tokens."""
    return "" if value and find_literal_placeholders(value) else value


@functools.lru_cache(maxsize=32)
def _compile_greenwave_tag_pattern(pattern: str) -> re.Pattern[str] | None:
    """Validate and compile ``GREENWAVE_TAG_PATTERN`` once per distinct pattern."""
    try:
        cleaned = validate_greenwave_tag_pattern(pattern)
        if not cleaned:
            return None
        return re.compile(cleaned)
    except (ValueError, re.error) as exc:
        logger.warning("Ignoring invalid GREENWAVE_TAG_PATTERN: %s", exc)
        return None


def extract_greenwave_tag_vars(
    tags: Sequence[str] | None,
    pattern: str | None = None,
) -> dict[str, str]:
    """Extract ``tag`` and named capture groups from the first matching job tag.

    When *pattern* is unset or blank, falls back to the built-in
    :data:`DEFAULT_GREENWAVE_TAG_PATTERN`. When an explicit *pattern* is
    configured, only that pattern is used (no fallback on mismatch/invalid).
    Returns ``{}`` when *tags* is empty or no tag matches. Uses ``re.search``
    so anchored ``^...$`` patterns match whole tags while unanchored patterns
    match substrings. Reserved built-in names are skipped.
    """
    if not tags:
        return {}
    cleaned_pattern = (pattern or "").strip() or DEFAULT_GREENWAVE_TAG_PATTERN
    compiled = _compile_greenwave_tag_pattern(cleaned_pattern)
    if compiled is None:
        return {}

    for raw_tag in tags:
        if not isinstance(raw_tag, str):
            continue
        sanitized_tag = sanitize_gating_identifier(raw_tag)
        if not sanitized_tag or len(sanitized_tag) > GREENWAVE_TAG_PATTERN_MAX_LENGTH:
            continue
        match = compiled.search(sanitized_tag)
        if match is None:
            continue
        extracted: dict[str, str] = {"tag": sanitized_tag}
        for group_name, group_val in match.groupdict().items():
            if group_name in GREENWAVE_RESERVED_TAG_GROUPS or not group_val:
                continue
            sanitized_val = sanitize_gating_identifier(group_val)
            if sanitized_val:
                extracted[group_name] = sanitized_val
        return extracted
    return {}


def render_greenwave_template(
    template: str | None,
    variables: Mapping[str, str],
) -> str | None:
    """Render a Greenwave default template using safe regex substitution.

    Never uses ``str.format()``. Non-identifier syntax such as ``{0}``,
    ``{foo.bar}``, or ``{__class__}`` is left literal and harmless.
    Returns ``None`` if *template* is empty/whitespace or if ANY ``{name}``
    placeholder is missing or resolves to an empty string so half-rendered
    identifiers are never emitted.
    """
    if not template or not template.strip():
        return None
    missing = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal missing
        name = match.group(1)
        value = variables.get(name, "").strip()
        if not value:
            missing = True
            return ""
        return value

    rendered = _GREENWAVE_TEMPLATE_RE.sub(_replace, template)
    if missing or not rendered.strip():
        return None
    return rendered.strip()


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


def _resolve_template_or_fallback(
    template: str | None,
    variables: Mapping[str, str],
    fallback: str | None,
) -> str | None:
    """Resolve a configured template (fail-closed) or fall back when unset."""
    cleaned_template = sanitize_gating_identifier(template)
    if cleaned_template:
        return sanitize_gating_identifier(
            render_greenwave_template(cleaned_template, variables)
        )
    return sanitize_gating_identifier(fallback)


def resolve_greenwave_defaults(
    context: ExportContext,
    settings: Settings | None = None,
) -> dict[str, str | None]:
    """Resolve default WaiverDB fields from server templates and job context."""
    job_name, build_number = _resolve_scope_identity(context)
    metadata = context.job_metadata or {}
    team = strip_gating_text(str(metadata.get("team") or "")).strip()
    tier = strip_gating_text(str(metadata.get("tier") or "")).strip()
    version = strip_gating_text(str(metadata.get("version") or "")).strip()
    tag_vars = extract_greenwave_tag_vars(
        context.tags,
        settings.greenwave_tag_pattern if settings is not None else None,
    )
    # Built-ins always take precedence over tag-extracted variables.
    variables: dict[str, str] = {
        **tag_vars,
        "job_name": job_name,
        "build_number": build_number,
        "team": team,
        "tier": tier,
        "version": version,
    }
    if not (variables.get("ver") or "").strip() and version:
        fallback_ver = version.lstrip("vV").strip()
        if fallback_ver:
            variables["ver"] = fallback_ver

    subject_template = (
        settings.greenwave_default_subject_identifier if settings is not None else None
    )
    testcase_template = (
        settings.greenwave_default_testcase if settings is not None else None
    )
    product_version_template = (
        settings.greenwave_default_product_version if settings is not None else None
    )
    comment_template = (
        settings.greenwave_default_waiver_comment if settings is not None else None
    )

    subject_fallback = (
        tag_vars.get("tag")
        or (f"{job_name}-{build_number}" if job_name and build_number else job_name)
        or None
    )
    subject_identifier = _resolve_template_or_fallback(
        subject_template, variables, subject_fallback
    )
    testcase = _resolve_template_or_fallback(
        testcase_template, variables, job_name or None
    )
    product_version = _resolve_template_or_fallback(
        product_version_template, variables, version or None
    )

    # Extra waiver_comment comes only from GREENWAVE_DEFAULT_WAIVER_COMMENT;
    # the base WaiverDB comment always carries the RootCoz review reference.
    cleaned_comment_template = sanitize_gating_free_text(comment_template)
    waiver_comment = (
        sanitize_gating_free_text(
            render_greenwave_template(cleaned_comment_template, variables)
        )
        if cleaned_comment_template
        else None
    )

    return {
        "subject_identifier": subject_identifier,
        "testcase": testcase,
        "product_version": product_version,
        "waiver_comment": waiver_comment,
    }


def _compose_waiver_comment(
    context: ExportContext,
    *,
    reviewers: Sequence[str],
    classifications: Sequence[str],
    extra_comment: str = "",
) -> str:
    """Compose the 3-line WaiverDB comment with optional multi-line note below."""
    actor = strip_gating_text(context.pushed_by or "").strip() or "rootcoz"
    reviewers_str = ", ".join(
        dict.fromkeys(
            r for r in (strip_gating_text(item).strip() for item in reviewers) if r
        )
    )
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
    if report_url:
        source_ref = f"Reviewed in RootCoz: {report_url}"
    elif job_name:
        source_ref = (
            f"Reviewed in RootCoz ({job_name} #{build_number})"
            if build_number
            else f"Reviewed in RootCoz ({job_name})"
        )
    else:
        source_ref = "Reviewed in RootCoz"
    base_comment = (
        f"Pushed by: {actor}. Reviewed by: {reviewers_str}.\n"
        f"{source_ref}.\n"
        f"Classification: {classifications_str}."
    )
    cleaned_extra = sanitize_gating_free_text(extra_comment) or ""
    raw_comment = f"{base_comment}\n{cleaned_extra}" if cleaned_extra else base_comment
    return sanitize_gating_free_text(raw_comment) or base_comment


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
    subject_identifier: str | None = None,
    product_version: str | None = None,
    testcase: str | None = None,
    testcases: Sequence[str] | None = None,
    waived_testcases: Sequence[str] | None = None,
    failed_testcases: Sequence[str] | None = None,
    waiver_attempted: bool | None = None,
) -> dict[str, Any]:
    """Build the ``ExporterResult.details`` payload shared by every return."""
    inner: dict[str, Any] = {"waiver_ids": list(waiver_ids)}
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
    return {
        "pushed": pushed,
        "skipped": skipped,
        "waived": waived,
        "errors": list(errors),
        "details": inner,
    }


def _validation_error_summary(exc: ValidationError) -> str:
    """Human-readable, input-free summary of a pydantic ``ValidationError``."""
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ()))
        parts.append(f"{loc or '<root>'}: {err.get('msg', 'invalid value')}")
    return "; ".join(parts) or "schema validation failed"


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


class GreenwaveExporter(Exporter):
    """Exporter submitting human-reviewed waivers to WaiverDB.

    Args:
        settings: Application settings. Construction validates ``GREENWAVE_URL``
            and the selected ``greenwave_auth_mode`` fields, raising
            :class:`ExporterPrerequisiteError` (HTTP 422) when incomplete.
        user_sso_tokens: The calling user's browser Red Hat SSO token for
            ``sso`` mode; every other mode ignores it.
    """

    NAME = "greenwave"
    DISPLAY_NAME = "Greenwave"

    #: Waivers require explicit human review/confirmation, so auto-push skips
    #: this exporter.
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
        self._subject_type = normalize_greenwave_subject_type(
            settings.greenwave_subject_type
        )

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
        return kwargs

    def _safe_error(self, exc: Exception) -> str:
        """Sanitize an exception message and scrub configured Greenwave paths."""
        return scrub_greenwave_paths(_sanitize_error(exc), self._path_placeholders)

    # -- Push ------------------------------------------------------------------

    @staticmethod
    def require_subject_type(subject_type: str | None) -> str:
        """Return a normalized non-empty ``subject_type`` or raise HTTP 422."""
        normalized = normalize_greenwave_subject_type(subject_type)
        if not normalized:
            raise ExporterPrerequisiteError(
                "Greenwave subject_type is not configured. Set "
                "GREENWAVE_SUBJECT_TYPE in Server Settings (or use Import "
                "defaults from Greenwave)."
            )
        return normalized

    @classmethod
    def validate_push_fields(
        cls,
        context: ExportContext,
        settings: Settings | None = None,
    ) -> tuple[str, list[str], str, str]:
        """Validate and resolve per-push WaiverDB fields.

        When *settings* is provided, also validates that
        ``settings.greenwave_subject_type`` is configured via
        :meth:`require_subject_type` so callers fail fast (HTTP 422) before
        exchanging SSO tokens or constructing the exporter.

        Omitted (``None``) fields resolve via :func:`resolve_greenwave_defaults`.
        Explicitly supplied gating-identity fields (``subject_identifier``,
        ``testcase`` / ``testcases``, ``product_version``) are normalized
        directly without falling back, so an explicit blank/invisible value,
        empty list, excess testcase count, or a literal unresolved
        ``{placeholder}`` token raises :class:`ExporterPrerequisiteError`
        (HTTP 422).

        ``waiver_comment`` is optional: omitted resolves from
        ``GREENWAVE_DEFAULT_WAIVER_COMMENT`` (or ``""``); an explicit blank or
        whitespace value normalizes to ``""`` and never raises HTTP 422.
        """
        if settings is not None:
            cls.require_subject_type(settings.greenwave_subject_type)
        needs_defaults = (
            context.subject_identifier is None
            or (context.testcases is None and context.testcase is None)
            or context.product_version is None
            or context.waiver_comment is None
        )
        defaults = (
            resolve_greenwave_defaults(context, settings=settings)
            if needs_defaults
            else {}
        )
        subject_identifier = (
            defaults.get("subject_identifier")
            if context.subject_identifier is None
            else sanitize_gating_identifier(context.subject_identifier)
        )
        product_version = (
            defaults.get("product_version")
            if context.product_version is None
            else sanitize_gating_identifier(context.product_version)
        )
        waiver_comment = (
            (defaults.get("waiver_comment") or "")
            if context.waiver_comment is None
            else (sanitize_gating_free_text(context.waiver_comment) or "")
        )

        # Resolve testcases: explicit context.testcases > context.testcase > defaults.
        raw_testcases: list[str] = []
        blank_entry_in_multi = False
        if context.testcases is not None:
            if len(context.testcases) > _MAX_GREENWAVE_TESTCASES:
                raise ExporterPrerequisiteError(
                    f"Greenwave waiver supports at most {_MAX_GREENWAVE_TESTCASES} "
                    f"testcases per push (got {len(context.testcases)})"
                )
            for entry in context.testcases:
                cleaned = (
                    sanitize_gating_identifier(entry)
                    if isinstance(entry, str)
                    else None
                )
                if not cleaned:
                    if len(context.testcases) > 1:
                        blank_entry_in_multi = True
                    else:
                        raw_testcases = []
                    break
                raw_testcases.append(cleaned)
        elif context.testcase is not None:
            cleaned_tc = sanitize_gating_identifier(context.testcase)
            if cleaned_tc:
                raw_testcases.append(cleaned_tc)
        else:
            default_tc = defaults.get("testcase")
            if default_tc:
                raw_testcases.append(default_tc)

        if blank_entry_in_multi:
            raise ExporterPrerequisiteError(
                "Greenwave waiver requires non-empty testcase values"
            )

        testcases = list(dict.fromkeys(raw_testcases))

        missing: list[str] = []
        if not subject_identifier:
            missing.append("subject_identifier")
        if not testcases:
            missing.append("testcase")
        if not product_version:
            missing.append("product_version")
        if missing:
            raise ExporterPrerequisiteError(
                f"Greenwave waiver requires {', '.join(missing)}"
            )
        assert subject_identifier is not None and product_version is not None
        for field_name, value in (
            ("subject_identifier", subject_identifier),
            *(("testcase", tc) for tc in testcases),
            ("product_version", product_version),
        ):
            placeholders = find_literal_placeholders(value)
            if placeholders:
                if len(placeholders) == 1:
                    raise ExporterPrerequisiteError(
                        f"Greenwave {field_name} contains unresolved placeholder "
                        f"{placeholders[0]}. Replace it with the actual value before pushing."
                    )
                raise ExporterPrerequisiteError(
                    f"Greenwave {field_name} contains unresolved placeholders "
                    f"{', '.join(placeholders)}. Replace them with the actual values before pushing."
                )
        return subject_identifier, testcases, product_version, waiver_comment

    async def push(self, context: ExportContext) -> ExporterResult:
        """Validate scope eligibility and submit one WaiverDB waiver per testcase."""
        subject_type = self.require_subject_type(self._subject_type)

        # 1. Validate required gating-identity fields and resolve optional
        # waiver_comment before any HTTP call.
        (
            subject_identifier,
            testcases,
            product_version,
            comment,
        ) = self.validate_push_fields(context, settings=self._settings)

        # 2. Scope must contain at least one failure to waive.
        if not context.failures:
            return ExporterResult(
                success=False,
                message="No failures to waive",
                details=_build_result_details(
                    errors=["No failures in this scope to waive."],
                    subject_identifier=subject_identifier,
                    product_version=product_version,
                    testcases=testcases,
                ),
            )

        # 3. Refuse when reviewer lookup failed — cannot verify human reviews.
        if context.reviews_unavailable:
            raise ReviewersUnavailable(
                "Greenwave refused the push: reviewer lookup failed, so "
                "human-reviewed failures cannot be identified. No waiver was "
                "submitted; retry once the review data is readable."
            )

        # 4. Validate whole-push eligibility across ALL failures in scope.
        malformed_count = 0
        unreviewed_count = 0
        ai_reviewed_count = 0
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
                ai_reviewed_count += 1
            else:
                reviewers.append(reviewer)

        block_reasons: list[str] = []
        if malformed_count:
            block_reasons.append(f"{malformed_count} malformed/uncoercible failure(s)")
        if unreviewed_count:
            block_reasons.append(f"{unreviewed_count} unreviewed failure(s)")
        if ai_reviewed_count:
            block_reasons.append(
                f"{ai_reviewed_count} {AI_SYSTEM_USERNAME}-reviewed failure(s)"
            )

        if block_reasons:
            return ExporterResult(
                success=False,
                message="Greenwave waiver blocked",
                details=_build_result_details(
                    skipped=len(context.failures),
                    errors=block_reasons,
                    subject_identifier=subject_identifier,
                    product_version=product_version,
                    testcases=testcases,
                ),
            )

        # 5. Compose the WaiverDB comment with RootCoz attribution.
        waiver_comment = _compose_waiver_comment(
            context,
            reviewers=reviewers,
            classifications=classifications,
            extra_comment=comment,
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
                    subject_identifier=subject_identifier,
                    product_version=product_version,
                    testcases=testcases,
                    waived_testcases=[],
                    failed_testcases=testcases,
                    waiver_attempted=True,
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
                        raw_response = await active_client.post(
                            waiver_url,
                            json=waiver_payload,
                            auth=auth,
                        )
                        logger.debug(
                            "Greenwave waiver %s: POST %s -> HTTP %s",
                            tc,
                            waiver_url,
                            raw_response.status_code,
                        )
                        if raw_response.status_code not in (200, 201):
                            raw_response.raise_for_status()
                            raise ValueError(
                                f"WaiverDB returned unexpected HTTP {raw_response.status_code}"
                            )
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
                    subject_identifier=subject_identifier,
                    product_version=product_version,
                    testcases=testcases,
                    waived_testcases=waived_testcases,
                    failed_testcases=failed_testcases,
                    waiver_attempted=True,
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
                    subject_identifier=subject_identifier,
                    product_version=product_version,
                    testcases=testcases,
                    waived_testcases=waived_testcases,
                    failed_testcases=failed_testcases,
                    waiver_attempted=True,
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
                subject_identifier=subject_identifier,
                product_version=product_version,
                testcases=testcases,
                waived_testcases=waived_testcases,
                failed_testcases=failed_testcases,
                waiver_attempted=True,
            ),
        )
