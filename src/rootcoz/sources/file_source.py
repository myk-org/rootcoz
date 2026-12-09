"""CI source plugin for JUnit XML file input."""

from __future__ import annotations

from typing import Any

from rootcoz import get_child_logger
from rootcoz.sources.base import CISource, CISourceResult
from rootcoz.xml_enrichment import (
    extract_all_tests_from_xml,
    extract_suite_name_from_xml,
)

logger = get_child_logger(__name__)


class FileSource(CISource):
    """CI source plugin for JUnit XML file input.

    Parses raw JUnit XML content and extracts test failures.
    No child-job, artifact, or console-context semantics.
    """

    def __init__(
        self,
        *,
        raw_xml: str,
        job_name: str | None = None,
        build_number: int | None = None,
        build_url: str | None = None,
    ) -> None:
        """Initialize with raw JUnit XML content.

        Args:
            raw_xml: Raw JUnit XML to extract failures from.
            job_name: Optional explicit job name for this file analysis.
            build_number: Optional positive CI build number.
            build_url: Optional CI build URL (http/https).
        """
        self._raw_xml = raw_xml
        self._job_name = self._normalize_job_name(job_name)
        self._build_number = self._normalize_build_number(build_number)
        self._build_url = self._normalize_build_url(build_url)

    async def fetch(self) -> CISourceResult:
        """Parse XML and extract all test outcomes.

        Returns:
            CISourceResult with extracted failures, passed, and skipped tests.
            Sets skip_analysis=True when no failures are found.

        Raises:
            xml.etree.ElementTree.ParseError: If the XML is malformed.
        """
        extraction = extract_all_tests_from_xml(self._raw_xml)
        identity = self._build_optional_identity(self._job_name, self._build_number)
        return CISourceResult(
            failures=extraction.failures,
            passed_tests=extraction.passed,
            skipped_tests=extraction.skipped,
            build_url=self._build_url,
            skip_analysis=not extraction.failures,
            identity=identity,
        )

    @property
    def raw_xml(self) -> str:
        """Access the raw XML for enrichment after analysis."""
        return self._raw_xml

    @classmethod
    def build_request_params(
        cls, body: Any, merged: Any, base_params: dict[str, Any]
    ) -> dict[str, Any]:
        """Persist raw XML and optional build identity on the job request params."""
        _ = merged
        base_params["raw_xml"] = body.raw_xml
        return cls._persist_optional_build_identity(body, base_params)

    @classmethod
    def from_analyze_request(cls, body: Any, merged: Any) -> FileSource:
        """Construct from an analyze request."""
        _ = merged
        assert body.raw_xml is not None
        return cls(
            raw_xml=body.raw_xml,
            job_name=getattr(body, "job_name", None),
            build_number=getattr(body, "build_number", None),
            build_url=getattr(body, "build_url", None),
        )

    @classmethod
    def pre_enqueue_build_url(cls, body: Any, merged: Any) -> str:
        """Return optional sanitized CI build URL provided on the request."""
        _ = merged
        return cls._extract_build_url(body)

    @classmethod
    def resolve_display_name(cls, body: Any) -> tuple[str, bool]:
        """Resolve ``(display_name, is_generic_fallback)`` for file analyses."""
        explicit = getattr(body, "job_name", None)
        if explicit:
            return explicit, False
        raw_xml = getattr(body, "raw_xml", None)
        if isinstance(raw_xml, str) and raw_xml:
            suite_name = extract_suite_name_from_xml(raw_xml)
            if suite_name:
                logger.info(
                    "Derived file-analysis job name %r from JUnit XML suite",
                    suite_name,
                )
                return suite_name, False
        return "file-analysis", True

    @classmethod
    def default_display_name(cls, body: Any) -> str:
        """Resolve display name from explicit job_name, XML suite name, or fallback."""
        name, _ = cls.resolve_display_name(body)
        return name

    @classmethod
    def restore_reanalyze_fields(
        cls, decrypted_params: dict[str, Any]
    ) -> dict[str, Any]:
        """Restore raw XML and optional build identity for file re-analysis."""
        stored_xml = decrypted_params.get("raw_xml")
        if not stored_xml:
            raise ValueError(
                "Original file analysis has no stored raw_xml; cannot re-analyze"
            )
        fields: dict[str, Any] = {"raw_xml": stored_xml}
        return cls._restore_optional_build_identity(decrypted_params, fields)
