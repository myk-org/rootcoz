"""Base classes for the exporter plugin architecture.

Exporters push rootcoz analysis results to external systems
(e.g. Report Portal).  Each exporter implements the :class:`Exporter` ABC.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Self

from rootcoz.url_utils import sanitize_http_href

#: The declared job-metadata dimensions exporters may tag with — the bounded,
#: indexed ``job_metadata`` columns, never a free-form value. One list, so the
#: Datadog series, the event tags and the push pipeline's fallback agree.
JOB_METADATA_DIMENSIONS: tuple[str, ...] = ("team", "tier", "version")


def _sanitize_tracked_in_links(
    links_by_test: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    """Strip embedded URL credentials from every tracked-in link dict."""
    sanitized: dict[str, list[dict[str, Any]]] = {}
    for test_name, links in links_by_test.items():
        clean_links: list[dict[str, Any]] = []
        for link in links:
            if not isinstance(link, dict):
                continue
            entry = dict(link)
            for key in ("tracked_in_url", "url"):
                if key in entry:
                    entry[key] = sanitize_http_href(str(entry.get(key) or ""))
            clean_links.append(entry)
        sanitized[test_name] = clean_links
    return sanitized


class ReviewersUnavailable(RuntimeError):
    """The reviewer table could not be read, so a gating write cannot be judged.

    Distinct from :class:`ExporterPrerequisiteError` on purpose: the request
    and the configuration are fine, the SERVER could not read what it needs.
    Callers map this to HTTP 503 (retryable), never 422 (client's fault) —
    the same split :class:`rootcoz.main.EffectiveClassificationsUnavailable`
    makes for the classification-override table.
    """


@dataclass
class ExportContext:
    """Shared metadata that any exporter needs to push results.

    Populated by the push endpoint from the stored analysis result and
    application settings.

    Attributes:
        job_id: The rootcoz analysis job identifier.
        job_name: CI job name (e.g. Jenkins job name).
        build_number: Display build number / build ID.
        jenkins_url: Full Jenkins build URL (used as launch identifier).
        failures: List of failure dicts from the stored result.
        report_url: Public URL to the rootcoz report page.
        child_job_name: Optional child job name for scoped push.
        child_build_number: Optional child build number.
        pushed_by: Username of the user who triggered the push.
        history_classifications: Mapping of test name to history classification.
        tracked_in_links: Mapping of test name to tracked-in link dicts.
        reviewed_by: Mapping of test name to reviewer username.
        analysis_timestamp: Unix timestamp of the analysis (when known;
            ``None`` lets exporters fall back to push time).
        job_metadata: Declared ``team``/``tier``/``version`` (plus labels) of
            the pushed job; empty when the job has no metadata row. Exporters
            never touch storage, so this is resolved by the push pipeline.
        tags: Job-level tags from the root analysis result (preserved for child
            pushes) used by exporters such as Greenwave for tag-regex
            extraction.
        subject_identifier: Artifact identifier (e.g. build NVR) for gating
            waivers. ``None`` resolves from ``GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER``
            when configured (failing closed with HTTP 422 on unresolved
            placeholders), and only when that template is unset falls back to a
            matched ``GREENWAVE_TAG_PATTERN`` tag, ``<job_name>-<build_number>``,
            or ``<job_name>`` (HTTP 422 if empty); explicit ``""`` fails
            validation (HTTP 422).
        waiver_comment: Optional extra human note appended on a new line below
            the 3-line base RootCoz WaiverDB comment (preserves intentional
            ``\\n`` line breaks). ``None`` resolves from
            ``GREENWAVE_DEFAULT_WAIVER_COMMENT`` if configured and resolved
            (otherwise omitted); explicit ``""`` suppresses the template and
            sends only the base comment (never raises HTTP 422).
        product_version: Product version (e.g. ``product-1.0``) for WaiverDB
            waivers. ``None`` resolves from ``GREENWAVE_DEFAULT_PRODUCT_VERSION``
            when configured (failing closed with HTTP 422 on unresolved
            placeholders), and only when that template is unset falls back to
            ``job_metadata.version`` (HTTP 422 if unavailable); explicit ``""``
            fails validation (HTTP 422).
        testcase: Existing failed gating testcase name to waive in WaiverDB.
            ``None`` resolves from ``GREENWAVE_DEFAULT_TESTCASE`` when
            configured (failing closed with HTTP 422 on unresolved
            placeholders), and only when that template is unset falls back to
            the scoped ``job_name`` (HTTP 422 if empty); explicit ``""`` fails
            validation (HTTP 422).
        testcases: Optional ordered list of gating testcase names to waive in
            WaiverDB (multi-select). When provided, takes precedence over
            ``testcase``; empty lists or blank entries fail validation
            (HTTP 422).
        effective_classifications: Human classification overrides keyed by
            ``(test_name, child_job_name, child_build_number)`` — the scope
            keys ``storage.get_all_effective_classifications`` returns
            (root scope uses ``("", 0)``).  Human overrides win over the
            stored analysis; exporters that write gating records MUST
            prefer these.
    """

    job_id: str
    job_name: str
    build_number: str
    jenkins_url: str
    failures: list[dict[str, Any]]
    report_url: str
    child_job_name: str | None = None
    child_build_number: int | None = None
    pushed_by: str = ""
    history_classifications: dict[str, str] = field(default_factory=dict)
    tracked_in_links: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    reviewed_by: dict[str, str] = field(default_factory=dict)
    analysis_timestamp: int | None = None
    job_metadata: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    subject_identifier: str | None = None
    waiver_comment: str | None = None
    product_version: str | None = None
    testcase: str | None = None
    testcases: list[str] | None = None
    effective_classifications: dict[tuple[str, str, int], str] = field(
        default_factory=dict
    )
    #: True when the reviewer lookup FAILED (as opposed to finding nothing).
    #: A reader that needs reviewer identity to decide a gating write must
    #: refuse rather than read "unknown" as "no human review": the two are
    #: indistinguishable in ``reviewed_by`` and only one is safe to act on.
    reviews_unavailable: bool = False

    def __post_init__(self) -> None:
        """Strip embedded URL credentials from every exported URL field."""
        self.jenkins_url = sanitize_http_href(self.jenkins_url)
        self.report_url = sanitize_http_href(self.report_url)
        if self.tracked_in_links:
            self.tracked_in_links = _sanitize_tracked_in_links(self.tracked_in_links)


@dataclass
class ExporterResult:
    """Generic result from an exporter push operation.

    Attributes:
        success: Whether the push completed without errors.
        message: Human-readable summary of the push result.
        details: Exporter-specific result data (e.g. pushed count, errors).
    """

    success: bool
    message: str
    details: dict[str, Any] = field(default_factory=dict)


class ExporterPrerequisiteError(ValueError):
    """A prerequisite for a gating write is missing.

    Raised by exporters before performing writes to external gating
    systems (e.g. Greenwave waivers) when a required identifier was not
    supplied.  The push endpoint maps this to HTTP 422 so callers can
    distinguish "missing input" from "bad input" (400).
    """


class Exporter(ABC):
    """Abstract base class for exporter plugins.

    Subclasses must implement all abstract properties and the :meth:`push`
    method.  The ``push`` method receives an :class:`ExportContext` with all
    the metadata needed to push results to the external system.
    """

    #: Whether this exporter consumes per-test history classifications.
    #: When ``False`` (the default), the push pipeline skips the per-test,
    #: DB-backed history classification lookups when building the
    #: :class:`ExportContext`.  Subclasses that read
    #: :attr:`ExportContext.history_classifications` must set this to ``True``.
    needs_history_classifications: bool = False

    #: Whether this exporter consumes tracked-in links from storage.
    #: When ``False`` (the default), the push pipeline skips
    #: ``storage.get_tracked_in_for_scope`` when building the
    #: :class:`ExportContext`.  Subclasses that read
    #: :attr:`ExportContext.tracked_in_links` must set this to ``True``.
    needs_tracked_in_links: bool = False

    #: Whether this exporter consumes human classification overrides
    #: (``storage.get_all_effective_classifications``) when building the
    #: :class:`ExportContext`.  Exporters that write gating records (e.g.
    #: Greenwave) must set this to ``True`` so the overrides are fetched.
    needs_effective_classifications: bool = False

    #: Whether this exporter writes gating-relevant records whose subject
    #: must identify a build/artifact (e.g. WaiverDB waivers under
    #: ``subject_type=product-build``).  When ``True``, the exporter must not
    #: be pushed from a context lacking an explicit
    #: :attr:`ExportContext.subject_identifier`: the automatic push path
    #: supplies none, and letting the exporter fall back to the CI
    #: ``job_name`` would write a job name as the gating subject.
    requires_subject_identifier: bool = False

    @property
    @abstractmethod
    def name(self) -> str:
        """Machine-readable exporter identifier (e.g. ``'reportportal'``)."""

    @property
    @abstractmethod
    def display_name(self) -> str:
        """Human-readable exporter name (e.g. ``'Report Portal'``)."""

    @property
    @abstractmethod
    def is_enabled(self) -> bool:
        """Whether this exporter is configured and ready to use."""

    @abstractmethod
    async def push(self, context: ExportContext) -> ExporterResult:
        """Push analysis results to the external system.

        Args:
            context: Export context with job metadata and failures.

        Returns:
            Result of the push operation.
        """

    def __enter__(self) -> Self:
        """Enter the context manager."""
        return self

    def __exit__(self, *args: object) -> None:
        """Exit the context manager — delegates to :meth:`close`."""
        self.close()

    def close(self) -> None:
        """Release resources.  Override in subclasses that hold connections."""
