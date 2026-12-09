"""Jenkins CI source plugin.

Implements the ``CISource`` interface to fetch build data from Jenkins.
Also houses Jenkins-specific helper functions (``handle_jenkins_exception``,
``extract_failed_child_jobs``, etc.) and the ``analyze_child_job``
orchestration function.
"""

from __future__ import annotations

import asyncio
import re
import time as _time
from collections import defaultdict
from collections.abc import Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import quote as _urlquote

import jenkins
from pi_sidecar_client import run_parallel_with_limit

from rootcoz import get_child_logger
from rootcoz.config import JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX, Settings
from rootcoz.engine.core import (
    AnalysisIncompleteError,
    _failed_group_analyses,
    analyze_failure_group,
    derive_error_details,
    extract_relevant_console_lines,
    get_failure_signature,
    incomplete_reason,
    resolve_agent_prompt,
)
from rootcoz.error_messages import make_user_friendly_error
from rootcoz.jenkins import JenkinsClient
from rootcoz.jenkins_artifacts import process_build_artifacts
from rootcoz.models import (
    BaseTestEntry,
    ChildJobAnalysis,
    FailedTest,
    FailureAnalysis,
    is_failed_analysis,
)
from rootcoz.sources.base import (
    INGEST_COMPLETE_SUMMARY,
    CISource,
    CISourceResult,
    link_artifacts_to_workspace,
    run_console_only_analysis,
    write_console_output_file,
)
from rootcoz.token_tracking import child_usage_scope
from rootcoz.url_utils import redact_urls_in_text, strip_url_userinfo
from rootcoz.utils import (
    JENKINS_CONNECTIVITY_EXCEPTIONS,
    is_jenkins_connectivity_error,
)

logger = get_child_logger(__name__)


# ---------------------------------------------------------------------------
# Jenkins-specific helper functions
# ---------------------------------------------------------------------------

_SENSITIVE_PARAM_PATTERNS = frozenset(
    {"password", "token", "secret", "key", "credential", "auth"}
)


def build_jenkins_url(base_url: str, job_name: str, build_number: int) -> str:
    """Construct full Jenkins build URL from job name and build number.

    Args:
        base_url: Base Jenkins URL from settings.
        job_name: Job name (can include folders like "folder/job-name").
        build_number: Build number.

    Returns:
        Full Jenkins build URL.
    """
    segments = job_name.split("/")
    encoded_segments = [_urlquote(segment, safe="") for segment in segments]
    job_path = "/job/".join(encoded_segments)
    clean_base = strip_url_userinfo(base_url).rstrip("/")
    return f"{clean_base}/job/{job_path}/{build_number}/"


def _extract_build_params(build_info: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract build parameters from Jenkins build info, filtering sensitive values."""
    params: list[dict[str, Any]] = []
    for action in build_info.get("actions", []):
        if action and action.get("_class", "").endswith("ParametersAction"):
            for param in action.get("parameters", []):
                name = param.get("name", "")
                if any(p in name.lower() for p in _SENSITIVE_PARAM_PATTERNS):
                    continue
                params.append({"name": name, "value": param.get("value", "")})
    return params


@dataclass(slots=True)
class ChildJobResult:
    """Child analysis plus scoped test entries for ``main.py`` persistence.

    ``test_entry_scopes`` is ``(child_job_name, child_build_number, entries)``.
    Sources never import storage — callers persist these scopes.
    """

    analysis: ChildJobAnalysis
    test_entry_scopes: list[tuple[str, int, list[dict[str, Any]]]] = field(
        default_factory=list
    )


def _normalize_child_results(
    failed_children: list[tuple[str, int]],
    child_results: list[Any],
) -> list[ChildJobResult]:
    """Convert parallel child-analysis results into ChildJobResult objects.

    Exceptions become failed stub analyses with a safe ``note``.
    """
    bundles: list[ChildJobResult] = []
    for i, result in enumerate(child_results):
        if isinstance(result, Exception):
            child_name, child_num = failed_children[i]
            logger.error(
                "Child job %s #%d analysis failed (%s)",
                child_name,
                child_num,
                type(result).__name__,
            )
            # A session refusal is the child's whole story: keep its sentence
            # rather than "check server logs".
            from rootcoz.ai_client import SESSION_REFUSAL_MARKER

            child_error = str(result).lstrip()
            bundles.append(
                ChildJobResult(
                    analysis=ChildJobAnalysis(
                        job_name=child_name,
                        build_number=child_num,
                        jenkins_url="",
                        note=(
                            str(result)
                            if isinstance(result, AnalysisIncompleteError)
                            or child_error.startswith(SESSION_REFUSAL_MARKER)
                            else "Child analysis failed; check server logs for details"
                        ),
                        all_groups_failed=True,
                    )
                )
            )
        else:
            bundles.append(result)
    return bundles


def _child_counts_kwargs(source_result: CISourceResult) -> tuple[int, int, int]:
    """Return (passed_count, skipped_count, failed_count) from CISourceResult."""
    return source_result.test_counts()


def _own_test_scope(
    job_name: str, build_number: int, source_result: CISourceResult
) -> list[tuple[str, int, list[dict[str, Any]]]]:
    """Build a single-scope list for this child's own test entries (if any)."""
    entries = source_result.test_entry_dicts()
    if not entries:
        return []
    return [(job_name, build_number, entries)]


class JenkinsError(Exception):
    """Domain exception for Jenkins interaction failures."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


# Jenkins API / network errors that handle_jenkins_exception understands.
_JENKINS_FETCH_EXCEPTIONS: tuple[type[Exception], ...] = (
    jenkins.JenkinsException,
    JenkinsError,
    *JENKINS_CONNECTIVITY_EXCEPTIONS,
)
# Same set plus OSError for artifact I/O paths (except cannot unpack inline).
_JENKINS_FETCH_WITH_OS: tuple[type[Exception], ...] = (
    *_JENKINS_FETCH_EXCEPTIONS,
    OSError,
)


def handle_jenkins_exception(
    e: Exception, job_name: str, build_number: int
) -> NoReturn:
    """Convert Jenkins exceptions to appropriate JenkinsErrors.

    Args:
        e: The exception raised by the Jenkins client.
        job_name: Name of the Jenkins job being accessed.
        build_number: Build number being accessed.

    Raises:
        JenkinsError: With appropriate status code and detail message.
    """
    if isinstance(e, jenkins.NotFoundException):
        raise JenkinsError(
            f"Job '{job_name}' build #{build_number} not found in Jenkins",
            status_code=404,
        )

    if isinstance(e, jenkins.JenkinsException):
        error_msg = str(e).lower()
        if (
            "does not exist" in error_msg
            or "not found" in error_msg
            or "404" in error_msg
        ):
            raise JenkinsError(
                f"Job '{job_name}' build #{build_number} not found in Jenkins",
                status_code=404,
            )
        elif "unauthorized" in error_msg or "401" in error_msg:
            raise JenkinsError(
                "Jenkins authentication failed. Check JENKINS_USER and JENKINS_PASSWORD.",
                status_code=502,
            )
        elif "forbidden" in error_msg or "403" in error_msg:
            raise JenkinsError(
                f"Access denied to job '{job_name}'. Check Jenkins permissions.",
                status_code=502,
            )
        else:
            raise JenkinsError(
                f"Jenkins error: {redact_urls_in_text(str(e))}",
                status_code=502,
            )

    if is_jenkins_connectivity_error(e):
        logger.error(
            "Jenkins unreachable for %s #%s: %s",
            job_name,
            build_number,
            redact_urls_in_text(str(e)),
        )
        raise JenkinsError(
            "Jenkins is unreachable or timed out. Check server connectivity.",
            status_code=504,
        )

    # For any other exception type
    raise JenkinsError(
        f"Failed to connect to Jenkins: {redact_urls_in_text(str(e))}",
        status_code=502,
    )


def extract_failed_child_jobs(build_info: dict[str, Any]) -> list[tuple[str, int]]:
    """Extract failed child job names and build numbers from pipeline build info.

    Looks for failed jobs in subBuilds (Pipeline plugin) and triggeredBuilds
    (older Jenkins plugins).

    Args:
        build_info: Jenkins build information dictionary.

    Returns:
        List of (job_name, build_number) tuples for failed child jobs.
    """
    failed_jobs: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    # Check for subBuilds in pipeline (Blue Ocean / Pipeline plugin)
    sub_builds = build_info.get("subBuilds", [])
    for sub in sub_builds:
        if sub is None:
            continue
        if sub.get("result") in ("FAILURE", "UNSTABLE"):
            job_name = sub.get("jobName", "")
            build_num = sub.get("buildNumber", 0)
            if job_name and build_num and (job_name, build_num) not in seen:
                failed_jobs.append((job_name, build_num))
                seen.add((job_name, build_num))

    # Also check actions for triggered builds (older Jenkins plugins)
    for action in build_info.get("actions", []):
        if action is None:
            continue
        action_class = action.get("_class", "")
        triggered_builds = action.get("triggeredBuilds") or []

        # Check for BuildAction or similar action types
        if triggered_builds or "BuildAction" in action_class:
            for triggered in triggered_builds:
                if triggered is None:
                    continue
                if triggered.get("result") in ("FAILURE", "UNSTABLE"):
                    # Try to get job name from different possible fields
                    job_name = triggered.get("jobName", "")
                    if not job_name:
                        # Try to parse from URL if available
                        url = triggered.get("url", "")
                        if url:
                            try:
                                job_name, _ = JenkinsClient.parse_jenkins_url(url)
                            except ValueError:
                                logger.warning(
                                    "Skipping child job with unparseable build number: %s",
                                    url,
                                )
                                continue
                    build_num = triggered.get("number", triggered.get("buildNumber", 0))
                    if job_name and build_num and (job_name, build_num) not in seen:
                        failed_jobs.append((job_name, build_num))
                        seen.add((job_name, build_num))

    return failed_jobs


def extract_failed_child_jobs_from_console(
    console_output: str,
) -> list[tuple[str, int]]:
    """Extract failed child jobs from console output using regex.

    Looks for patterns like:
    - Build folder » job-name #123 completed: FAILURE
    - Build job-name #123 completed: FAILURE

    Args:
        console_output: The Jenkins console output text.

    Returns:
        List of (job_name, build_number) tuples for failed child jobs.
    """
    failed_jobs: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    # Pattern: Build [job path] #[number] completed: FAILURE/UNSTABLE
    pattern = r"Build\s+(.+?)\s+#(\d+)\s+completed:\s*(FAILURE|UNSTABLE)"
    matches = re.findall(pattern, console_output)

    for match in matches:
        job_path = match[0].strip()
        build_num = int(match[1])
        # Convert "folder » job" to "folder/job" format for Jenkins API
        # Example: "mtv-base » mtv-deploy-dynamic" -> "mtv-base/mtv-deploy-dynamic"
        # The URL construction will handle adding /job/ segments for display
        job_name = job_path.replace(" » ", "/")
        if (job_name, build_num) not in seen:
            failed_jobs.append((job_name, build_num))
            seen.add((job_name, build_num))

    return failed_jobs


@dataclass
class TestReportExtraction:
    """All test outcomes extracted from a Jenkins test report."""

    failures: list[FailedTest] = field(default_factory=list)
    passed: list[BaseTestEntry] = field(default_factory=list)
    skipped: list[BaseTestEntry] = field(default_factory=list)


def extract_failures_from_test_report(
    test_report: dict[str, Any],
) -> TestReportExtraction:
    """Extract all test cases from Jenkins test report.

    Parses the structured test report from Jenkins /testReport/api/json endpoint
    and categorizes all tests into passed, skipped, and failed.

    Args:
        test_report: Jenkins test report dictionary from the API.

    Returns:
        TestReportExtraction with categorized test entries.
    """
    result = TestReportExtraction()

    # Handle both top-level suites and nested childReports structure
    suites = test_report.get("suites", [])

    # Some Jenkins configurations use childReports instead of suites at top level
    child_reports = test_report.get("childReports", [])
    for child_report in child_reports:
        child_result = child_report.get("result", {})
        suites.extend(child_result.get("suites", []))

    for suite in suites:
        for case in suite.get("cases", []):
            status = case.get("status", "")
            class_name = case.get("className", "")
            test_name = case.get("name", "")
            full_name = f"{class_name}.{test_name}" if class_name else test_name

            if not full_name:
                continue

            duration = case.get("duration", 0.0) or 0.0

            if status in ("FAILED", "REGRESSION"):
                error_details = derive_error_details(
                    case.get("errorDetails", "") or "",
                    case.get("errorStackTrace", "") or "",
                )
                stack_trace = case.get("errorStackTrace", "") or ""

                result.failures.append(
                    FailedTest(
                        test_name=full_name,
                        error_message=error_details,
                        stack_trace=stack_trace,
                        duration=duration,
                        status=status,
                    )
                )
            elif status == "SKIPPED":
                result.skipped.append(
                    BaseTestEntry(
                        test_name=full_name,
                        duration=duration,
                        status="skipped",
                    )
                )
            else:
                # PASSED, FIXED, or any other status
                result.passed.append(
                    BaseTestEntry(
                        test_name=full_name,
                        duration=duration,
                        status="passed",
                    )
                )

    return result


# ---------------------------------------------------------------------------
# JenkinsSource CI source plugin
# ---------------------------------------------------------------------------


class JenkinsSource(CISource):
    """CI source plugin for Jenkins.

    Connects to a Jenkins instance, fetches build information, console output,
    artifacts, and test reports, then returns a normalized ``CISourceResult``
    for the core analysis engine.
    """

    _extract_label = "Jenkins artifacts"

    def __init__(
        self,
        job_name: str,
        build_number: int,
        settings: Settings,
    ) -> None:
        """Store config needed to fetch from Jenkins.

        Args:
            job_name: Full Jenkins job name (may include folder separators).
            build_number: Build number to analyze.
            settings: Application settings containing Jenkins connection info.
        """
        self.job_name = job_name
        self.build_number = build_number
        self.settings = settings
        self._extract_path: Path | None = None
        self._client: JenkinsClient | None = None

    @property
    def client(self) -> JenkinsClient:
        """Lazy-create JenkinsClient."""
        if self._client is None:
            self._client = JenkinsClient(
                url=self.settings.jenkins_url,
                username=self.settings.jenkins_user,
                password=self.settings.jenkins_password,
                ssl_verify=self.settings.jenkins_ssl_verify,
                timeout=self.settings.jenkins_timeout,
            )
        return self._client

    @property
    def build_url(self) -> str:
        """Construct the Jenkins build URL."""
        job_path = "/job/".join(self.job_name.split("/"))
        clean_base = strip_url_userinfo(self.settings.jenkins_url).rstrip("/")
        return f"{clean_base}/job/{job_path}/{self.build_number}/"

    async def fetch(self) -> CISourceResult:
        """Fetch build data from Jenkins and return normalized result.

        Steps:
          1. Get build_info.
          2. Download artifacts (if ``get_job_artifacts`` is enabled).
          3. Get console output.
          4. Extract failed child jobs (from build_info, fallback to console
             parsing).
          5. Get test report and extract failures.
          6. Extract relevant console lines for context.
          7. Build and return ``CISourceResult``.
        """
        # ------------------------------------------------------------------
        # 1. Get build info
        # ------------------------------------------------------------------
        build_info: dict[str, Any] = {}
        try:
            build_info = await asyncio.to_thread(
                self.client.get_build_info_safe, self.job_name, self.build_number
            )
        except _JENKINS_FETCH_EXCEPTIONS as e:
            handle_jenkins_exception(e, self.job_name, self.build_number)

        build_result = build_info.get("result")

        # ------------------------------------------------------------------
        # 2. Download build artifacts for context
        # ------------------------------------------------------------------
        artifacts_context = ""
        if self.settings.get_job_artifacts:
            artifacts = build_info.get("artifacts", [])
            build_url_from_info = build_info.get("url", "").rstrip("/")
            if artifacts and build_url_from_info:
                try:
                    artifacts_context, extract_path = await asyncio.to_thread(
                        process_build_artifacts,
                        self.client.session,
                        build_url_from_info,
                        artifacts,
                        self.settings.jenkins_artifacts_max_size_mb,
                    )
                    self._extract_path = extract_path
                except OSError as exc:
                    logger.warning(f"Failed to process artifacts: {exc}")

        # ------------------------------------------------------------------
        # 3. Fetch console output
        # ------------------------------------------------------------------
        console_output: str = ""
        try:
            console_output = await asyncio.to_thread(
                self.client.get_build_console, self.job_name, self.build_number
            )
        except _JENKINS_FETCH_EXCEPTIONS as e:
            handle_jenkins_exception(e, self.job_name, self.build_number)

        # ------------------------------------------------------------------
        # 4. Extract failed child jobs from build info / console
        # ------------------------------------------------------------------
        failed_child_jobs = extract_failed_child_jobs(build_info)

        # Fallback to console parsing if none found from build_info
        if not failed_child_jobs:
            failed_child_jobs = extract_failed_child_jobs_from_console(console_output)

        logger.debug(f"Extracted {len(failed_child_jobs)} failed child jobs")

        # ------------------------------------------------------------------
        # 5. Get test report and extract failures
        # ------------------------------------------------------------------
        test_report = None
        try:
            test_report = await asyncio.to_thread(
                self.client.get_test_report, self.job_name, self.build_number
            )
        except jenkins.NotFoundException:
            logger.info(
                "No test report for %s #%s; falling back to console-only analysis",
                self.job_name,
                self.build_number,
            )
        except _JENKINS_FETCH_EXCEPTIONS as exc:
            handle_jenkins_exception(exc, self.job_name, self.build_number)
        extraction = (
            extract_failures_from_test_report(test_report)
            if test_report
            else TestReportExtraction()
        )
        test_failures = extraction.failures
        logger.info(
            "Found %d failures, %d passed, %d skipped to analyze",
            len(test_failures),
            len(extraction.passed),
            len(extraction.skipped),
        )

        # ------------------------------------------------------------------
        # 6. Extract relevant console lines for context
        # ------------------------------------------------------------------
        console_context = extract_relevant_console_lines(console_output)

        # ------------------------------------------------------------------
        # 7. Build and return CISourceResult
        # ------------------------------------------------------------------
        return CISourceResult(
            failures=test_failures,
            passed_tests=extraction.passed,
            skipped_tests=extraction.skipped,
            console_context=console_context,
            artifacts_context=artifacts_context,
            build_url=self.build_url,
            extract_path=self._extract_path,
            child_job_infos=failed_child_jobs,
            skip_analysis=build_result == "SUCCESS" and not test_failures,
            identity={
                "job_name": self.job_name,
                "build_number": self.build_number,
            },
        )

    def create_child_source(self, job_name: str, build_number: int) -> JenkinsSource:
        """Create a child JenkinsSource for pipeline child job analysis."""
        return JenkinsSource(
            job_name=job_name,
            build_number=build_number,
            settings=self.settings,
        )

    async def analyze_children(
        self,
        source_result: CISourceResult,
        *,
        settings: Any = None,
        repo_path: Path | None = None,
        ai_provider: str = "",
        ai_model: str = "",
        custom_prompt: str = "",
        server_url: str = "",
        job_id: str = "",
        peer_ai_configs: list[Any] | None = None,
        cloned_repos: dict[str, Any] | None = None,
        auth_header: str = "",
        ingest_only: bool = False,
    ) -> tuple[list[ChildJobAnalysis], list[tuple[str, int, list[dict[str, Any]]]]]:
        """Analyze failed Jenkins child jobs in parallel.

        Returns:
            ``(analyses, test_entry_scopes)`` for persistence in ``main.py``.
        """
        if not source_result.child_job_infos:
            return [], []
        effective_settings = settings or self.settings
        child_tasks = [
            analyze_child_job(
                job_name=child_name,
                build_number=child_num,
                settings=effective_settings,
                depth=0,
                max_depth=3,
                repo_path=repo_path,
                ai_provider=ai_provider,
                ai_model=ai_model,
                ai_call_timeout=effective_settings.ai_call_timeout,
                custom_prompt=custom_prompt,
                server_url=server_url,
                job_id=job_id,
                peer_ai_configs=peer_ai_configs,
                peer_analysis_max_rounds=effective_settings.peer_analysis_max_rounds,
                additional_repos=cloned_repos or None,
                max_concurrent_ai_calls=effective_settings.max_concurrent_ai_calls,
                auth_header=auth_header,
                ingest_only=ingest_only,
            )
            for child_name, child_num in source_result.child_job_infos
        ]
        child_results = await run_parallel_with_limit(
            child_tasks, max_concurrency=effective_settings.max_concurrent_ai_calls
        )
        bundles = _normalize_child_results(source_result.child_job_infos, child_results)
        analyses = [b.analysis for b in bundles]
        scopes: list[tuple[str, int, list[dict[str, Any]]]] = []
        for bundle in bundles:
            scopes.extend(bundle.test_entry_scopes)
        return analyses, scopes

    async def refetch_context(self) -> CISourceResult:
        """Re-download console output and artifacts from Jenkins.

        Fetches only the console output and build artifacts — skips
        test report parsing and child job extraction since they are
        not needed for per-failure reanalysis context.
        """
        console_context = ""
        artifacts_context = ""
        warnings: list[str] = []

        # 1. Fetch console output
        try:
            console_output = await asyncio.to_thread(
                self.client.get_build_console, self.job_name, self.build_number
            )
            if console_output:
                console_context = extract_relevant_console_lines(console_output)
                logger.info(
                    "Refetched Jenkins console (%d chars, %d relevant)",
                    len(console_output),
                    len(console_context),
                )
        except _JENKINS_FETCH_EXCEPTIONS as exc:
            warnings.append(f"Failed to refetch Jenkins console: {exc}")
            logger.warning("Failed to refetch Jenkins console: %s", exc)

        # 2. Download artifacts
        if self.settings.get_job_artifacts:
            try:
                build_info = await asyncio.to_thread(
                    self.client.get_build_info_safe,
                    self.job_name,
                    self.build_number,
                )
                artifacts = build_info.get("artifacts", [])
                build_url = build_info.get("url", "").rstrip("/")
                if artifacts and build_url:
                    artifacts_context, extract_path = await asyncio.to_thread(
                        process_build_artifacts,
                        self.client.session,
                        build_url,
                        artifacts,
                        self.settings.jenkins_artifacts_max_size_mb,
                    )
                    if extract_path:
                        self._extract_path = extract_path
                        logger.info("Refetched Jenkins artifacts to %s", extract_path)
            except _JENKINS_FETCH_WITH_OS as exc:
                warnings.append(f"Failed to refetch Jenkins artifacts: {exc}")
                logger.warning("Failed to refetch Jenkins artifacts: %s", exc)

        return CISourceResult(
            failures=[],
            console_context=console_context,
            artifacts_context=artifacts_context,
            build_url=self.build_url,
            extract_path=self._extract_path,
            warnings=warnings,
        )

    @classmethod
    def from_stored_params(
        cls,
        params: dict[str, Any],
        settings: Any = None,
        *,
        child_job_name: str = "",
        child_build_number: int = 0,
    ) -> JenkinsSource | None:
        """Reconstruct a JenkinsSource from stored request params."""
        # For child job failures, use child job coordinates
        job_name = child_job_name or params.get("job_name", "")
        raw_build_number = (
            child_build_number if child_build_number else params.get("build_number", 0)
        )

        if not job_name or not raw_build_number:
            logger.warning(
                "Cannot reconstruct JenkinsSource: missing job_name/build_number"
            )
            return None

        # Reject bool (True→1) and non-numeric strings that would raise or mis-coerce.
        if isinstance(raw_build_number, bool):
            logger.warning(
                "Cannot reconstruct JenkinsSource: invalid build_number type %r",
                type(raw_build_number).__name__,
            )
            return None
        if isinstance(raw_build_number, str):
            if not raw_build_number.isdigit():
                logger.warning(
                    "Cannot reconstruct JenkinsSource: non-numeric build_number %r",
                    raw_build_number,
                )
                return None
            build_number = int(raw_build_number)
        elif isinstance(raw_build_number, int):
            build_number = raw_build_number
        else:
            try:
                build_number = int(raw_build_number)
            except TypeError, ValueError:
                logger.warning(
                    "Cannot reconstruct JenkinsSource: invalid build_number %r",
                    raw_build_number,
                )
                return None

        if build_number <= 0:
            logger.warning(
                "Cannot reconstruct JenkinsSource: non-positive build_number %r",
                build_number,
            )
            return None

        param_overrides: dict[str, Any] = {}
        for key in (
            "jenkins_url",
            "jenkins_user",
            "jenkins_password",
            "jenkins_ssl_verify",
            "jenkins_timeout",
            "jenkins_artifacts_max_size_mb",
            "get_job_artifacts",
        ):
            if key in params and params[key] not in (None, ""):
                param_overrides[key] = params[key]

        if settings is not None and settings.jenkins_url:
            base = settings
        elif param_overrides.get("jenkins_url"):
            # Chat / reanalysis: credentials may exist only on the stored job.
            base = settings if settings is not None else Settings()
        else:
            logger.warning(
                "Cannot reconstruct JenkinsSource: no settings or jenkins_url"
            )
            return None

        if "jenkins_artifacts_max_size_mb" in param_overrides:
            raw_size = param_overrides["jenkins_artifacts_max_size_mb"]
            if isinstance(raw_size, bool):
                parsed_size: int | None = None
            else:
                try:
                    parsed_size = int(raw_size)
                except TypeError, ValueError:
                    parsed_size = None
            if parsed_size is None or parsed_size <= 0:
                param_overrides.pop("jenkins_artifacts_max_size_mb", None)
            else:
                param_overrides["jenkins_artifacts_max_size_mb"] = min(
                    parsed_size,
                    base.jenkins_artifacts_max_size_mb,
                    JENKINS_ARTIFACTS_MAX_SIZE_MB_MAX,
                )

        effective_settings = (
            base.model_copy(update=param_overrides) if param_overrides else base
        )

        return cls(
            job_name=job_name,
            build_number=build_number,
            settings=effective_settings,
        )

    async def populate_chat_workspace(
        self,
        workspace: Path,
        *,
        github_token: str = "",
    ) -> bool:
        """Populate the chat workspace with Jenkins build context.

        Writes console-output.txt, build-info.json, and optionally links
        build-artifacts/. Each resource is fetched independently.
        """
        _ = github_token  # unused — Jenkins chat does not fetch GitHub diffs
        wrote_any = False
        console_file = workspace / "console-output.txt"
        build_info_file = workspace / "build-info.json"
        need_console = not console_file.exists()
        need_build_info = not build_info_file.exists()

        console_output: str | None = None
        build_info: dict[str, Any] = {}
        if need_console or need_build_info:
            tasks: list[Any] = []
            if need_console:
                tasks.append(
                    asyncio.to_thread(
                        self.client.get_build_console,
                        self.job_name,
                        self.build_number,
                    )
                )
            if need_build_info:
                tasks.append(
                    asyncio.to_thread(
                        self.client.get_build_info_safe,
                        self.job_name,
                        self.build_number,
                    )
                )
            results = await asyncio.gather(*tasks, return_exceptions=True)

            idx = 0
            if need_console:
                r = results[idx]
                if isinstance(r, BaseException):
                    logger.warning(
                        "Chat: failed to fetch console output: %s", r, exc_info=r
                    )
                else:
                    console_output = r
                idx += 1
            if need_build_info:
                r = results[idx]
                if isinstance(r, BaseException):
                    logger.warning(
                        "Chat: failed to fetch build info: %s", r, exc_info=r
                    )
                else:
                    build_info = r

        if console_output is not None and write_console_output_file(
            workspace, console_output
        ):
            wrote_any = True

        if build_info and need_build_info:
            try:
                import json as _json

                build_params = _extract_build_params(build_info)
                info_data = {
                    "job_name": self.job_name,
                    "build_number": self.build_number,
                    "result": build_info.get("result"),
                    "building": build_info.get("building", False),
                    "duration_ms": build_info.get("duration", 0),
                    "estimated_duration_ms": build_info.get("estimatedDuration", 0),
                    "timestamp": build_info.get("timestamp", 0),
                    "url": build_info.get("url", ""),
                    "display_name": build_info.get("displayName", ""),
                    "description": build_info.get("description", ""),
                    "parameters": build_params,
                }
                build_info_file.write_text(_json.dumps(info_data, indent=2))
                logger.info("Chat: wrote build-info.json")
                wrote_any = True
            except OSError:
                logger.warning("Chat: failed to write build-info.json", exc_info=True)

        artifacts_link = workspace / "build-artifacts"
        if not artifacts_link.exists() and self.settings.get_job_artifacts:
            if not build_info:
                try:
                    build_info = await asyncio.to_thread(
                        self.client.get_build_info_safe,
                        self.job_name,
                        self.build_number,
                    )
                except _JENKINS_FETCH_EXCEPTIONS:
                    logger.warning(
                        "Chat: failed to fetch build info for artifacts",
                        exc_info=True,
                    )

            artifact_list = build_info.get("artifacts", []) if build_info else []
            build_url_from_info = (build_info or {}).get("url", "").rstrip("/")
            if artifact_list and build_url_from_info:
                max_size_mb = self.settings.jenkins_artifacts_max_size_mb
                try:
                    _, artifacts_dir = await asyncio.to_thread(
                        process_build_artifacts,
                        self.client.session,
                        build_url_from_info,
                        artifact_list,
                        max_size_mb,
                    )
                    if artifacts_dir:
                        self._extract_path = artifacts_dir
                        if link_artifacts_to_workspace(
                            workspace, artifacts_dir, "chat"
                        ):
                            # Ownership transferred to workspace symlink —
                            # cleaned later by cleanup_chat_workspace.
                            self._extract_path = None
                            logger.info(
                                "Chat: artifacts downloaded and linked in %s",
                                workspace,
                            )
                            wrote_any = True
                except _JENKINS_FETCH_WITH_OS:
                    logger.warning("Chat: failed to download artifacts", exc_info=True)
                    await self.cleanup_async()

        return wrote_any

    @classmethod
    def default_display_name(cls, body: Any) -> str:
        """Default display name for Jenkins analyses."""
        return getattr(body, "job_name", None) or "jenkins-analysis"

    @classmethod
    def validate_request(cls, body: Any, merged: Any) -> None:
        """Require Jenkins credentials before enqueue."""
        _ = body
        if not merged.jenkins_url:
            raise ValueError(
                "jenkins_url is required — set JENKINS_URL env var or pass in request"
            )

    @classmethod
    def build_request_params(
        cls, body: Any, merged: Any, base_params: dict[str, Any]
    ) -> dict[str, Any]:
        """Stamp Jenkins-specific fields onto persisted params."""
        base_params["job_name"] = body.job_name
        base_params["build_number"] = body.build_number
        base_params["jenkins_url"] = merged.jenkins_url or ""
        base_params["jenkins_user"] = merged.jenkins_user or ""
        base_params["jenkins_password"] = merged.jenkins_password or ""
        base_params["jenkins_ssl_verify"] = merged.jenkins_ssl_verify
        base_params["jenkins_timeout"] = merged.jenkins_timeout
        base_params["jenkins_artifacts_max_size_mb"] = (
            merged.jenkins_artifacts_max_size_mb
        )
        base_params["get_job_artifacts"] = merged.get_job_artifacts
        base_params["wait_for_completion"] = merged.wait_for_completion
        base_params["poll_interval_minutes"] = merged.poll_interval_minutes
        base_params["max_wait_minutes"] = merged.max_wait_minutes
        if merged.wait_for_completion:
            base_params["wait_started_at"] = _time.time()
        base_params["name"] = getattr(body, "name", None) or ""
        return base_params

    @classmethod
    def pre_persist_identity_from_request(cls, body: Any) -> dict[str, Any]:
        """Stamp job_name and build_number on initial result."""
        result: dict[str, Any] = {}
        if getattr(body, "job_name", None):
            result["job_name"] = body.job_name
        if getattr(body, "build_number", None):
            result["build_number"] = body.build_number
        return result

    @classmethod
    def from_analyze_request(cls, body: Any, merged: Any) -> JenkinsSource:
        """Construct JenkinsSource from an analyze/re-analyze request."""
        assert body.job_name is not None
        assert body.build_number is not None
        return cls(
            job_name=body.job_name,
            build_number=body.build_number,
            settings=merged,
        )

    @classmethod
    def restore_reanalyze_fields(
        cls, decrypted_params: dict[str, Any]
    ) -> dict[str, Any]:
        """Restore Jenkins fields for re-analysis from stored params."""
        fields: dict[str, Any] = {}
        job_name = decrypted_params.get("job_name", "")
        build_number = decrypted_params.get("build_number", 0)
        if not job_name or not build_number:
            raise ValueError(
                "Cannot re-analyze: this job has no stored Jenkins job name and "
                "build number (missing Jenkins data). Submit the job again from "
                "Jenkins to analyze it."
            )
        fields["job_name"] = job_name
        fields["build_number"] = build_number
        for key in (
            "jenkins_url",
            "jenkins_user",
            "jenkins_password",
            "jenkins_ssl_verify",
            "jenkins_timeout",
            "jenkins_artifacts_max_size_mb",
            "wait_for_completion",
            "poll_interval_minutes",
            "max_wait_minutes",
            "get_job_artifacts",
        ):
            if key in decrypted_params:
                fields[key] = decrypted_params[key]
        return fields

    @classmethod
    def initial_status(cls, body: Any, merged: Any) -> str:
        """Use waiting when wait-for-completion is enabled."""
        _ = body
        if merged.wait_for_completion and merged.jenkins_url:
            return "waiting"
        return "pending"

    @classmethod
    def pre_enqueue_build_url(cls, body: Any, merged: Any) -> str:
        """Compute Jenkins build URL before fetch."""
        if (
            merged.jenkins_url
            and getattr(body, "job_name", "")
            and getattr(body, "build_number", 0)
        ):
            return build_jenkins_url(
                merged.jenkins_url, body.job_name, body.build_number
            )
        return ""

    def requires_pre_fetch(self) -> bool:
        """Wait for Jenkins build completion when configured."""
        return bool(self.settings.wait_for_completion and self.settings.jenkins_url)

    def pre_fetch_phase(self) -> str:
        return "waiting_for_jenkins"

    async def pre_fetch(self, job_id: str) -> str | None:
        """Wait for Jenkins build completion if configured."""
        _ = job_id
        if not self.requires_pre_fetch():
            return None
        logger.info(
            "Waiting for Jenkins build %s #%s...",
            self.job_name,
            self.build_number,
        )
        completed, wait_error = await wait_for_jenkins_completion(
            jenkins_url=self.settings.jenkins_url,
            job_name=self.job_name,
            build_number=self.build_number,
            jenkins_user=self.settings.jenkins_user,
            jenkins_password=self.settings.jenkins_password,
            jenkins_ssl_verify=self.settings.jenkins_ssl_verify,
            poll_interval_minutes=self.settings.poll_interval_minutes,
            max_wait_minutes=self.settings.max_wait_minutes,
            jenkins_timeout=self.settings.jenkins_timeout,
        )
        if not completed:
            return wait_error
        return None

    async def persist_fetch_metadata(
        self, job_id: str, source_result: CISourceResult
    ) -> None:
        """Store build_url in request_params for re-analyze/chat."""
        build_url = source_result.build_url or self.build_url
        if not build_url:
            return

        from rootcoz.encryption import (
            decrypt_sensitive_fields,
            encrypt_sensitive_fields,
        )
        from rootcoz.storage import patch_result_json

        def _patch(data: dict[str, Any]) -> None:
            params = data.get("request_params")
            if not isinstance(params, dict):
                return
            decrypted = decrypt_sensitive_fields(dict(params))
            if decrypted.get("build_url") == build_url:
                return
            decrypted["build_url"] = build_url
            data["request_params"] = encrypt_sensitive_fields(decrypted)

        await patch_result_json(job_id, _patch)


# ---------------------------------------------------------------------------
# Top-level Jenkins analysis orchestration
# ---------------------------------------------------------------------------


async def analyze_child_job(
    job_name: str,
    build_number: int,
    settings: Settings,
    depth: int = 0,
    max_depth: int = 3,
    repo_path: Path | None = None,
    ai_provider: str = "",
    ai_model: str = "",
    ai_call_timeout: int | None = None,
    custom_prompt: str = "",
    server_url: str = "",
    job_id: str = "",
    peer_ai_configs: list[Any] | None = None,
    peer_analysis_max_rounds: int = 3,
    additional_repos: dict[str, Path] | None = None,
    max_concurrent_ai_calls: int = 3,
    auth_header: str = "",
    ingest_only: bool = False,
    system_prompt: str | None = None,
) -> ChildJobResult:
    """Analyze a single child job, recursively analyzing its failed children.

    Each child job gets its own AI call to manage context size.
    When ``ingest_only`` is True, fetch tests and nested children without AI.

    Args:
        job_name: Name of the Jenkins job to analyze.
        build_number: Build number to analyze.
        settings: Application settings containing Jenkins connection info.
        depth: Current recursion depth (0 = direct child of main job).
        max_depth: Maximum recursion depth to prevent infinite loops.
        repo_path: Path to cloned test repository for source code lookup.
        ai_provider: AI provider to use.
        ai_model: AI model to use.
        ai_call_timeout: Timeout in minutes (overrides AI_CALL_TIMEOUT env var).
        custom_prompt: Additional instructions from request payload (raw_prompt).
        server_url: Base URL of this server for AI history API access.
        job_id: Current job ID to exclude from history queries.
        peer_ai_configs: Peer AI configurations for multi-AI consensus analysis.
        peer_analysis_max_rounds: Maximum debate rounds for peer analysis (default: 3).
        additional_repos: Extra cloned repositories for AI context.
        max_concurrent_ai_calls: Maximum concurrent AI calls (default: 3).

    Returns:
        ChildJobResult with analysis plus scoped test entry dicts for persistence.
    """
    # Use JenkinsSource to fetch build data
    source = JenkinsSource(
        job_name=job_name,
        build_number=build_number,
        settings=settings,
    )
    jenkins_url = source.build_url

    if depth >= max_depth:
        return ChildJobResult(
            analysis=ChildJobAnalysis(
                job_name=job_name,
                build_number=build_number,
                jenkins_url=jenkins_url,
                note="Max depth reached - analysis stopped to prevent infinite recursion",
            )
        )

    # Fetch build data via JenkinsSource
    try:
        source_result = await source.fetch()
    except JenkinsError as e:
        logger.error(
            "Child job %s #%d build info fetch failed: %s", job_name, build_number, e
        )
        await source.cleanup_async()
        return ChildJobResult(
            analysis=ChildJobAnalysis(
                job_name=job_name,
                build_number=build_number,
                jenkins_url=jenkins_url,
                note=make_user_friendly_error(e),
            )
        )

    # Resolve system_prompt from the trusted parent workspace BEFORE
    # substituting source_result.extract_path (untrusted build artifacts)
    # so artifacts cannot inject .pi/agents/test-analyzer.md.
    effective_system_prompt = (
        resolve_agent_prompt(repo_path) if system_prompt is None else system_prompt
    )

    try:
        return await _analyze_child_job_inner(
            source=source,
            source_result=source_result,
            job_name=job_name,
            build_number=build_number,
            jenkins_url=jenkins_url,
            settings=settings,
            depth=depth,
            max_depth=max_depth,
            repo_path=source_result.extract_path or repo_path,
            ai_provider=ai_provider,
            ai_model=ai_model,
            ai_call_timeout=ai_call_timeout,
            custom_prompt=custom_prompt,
            server_url=server_url,
            job_id=job_id,
            peer_ai_configs=peer_ai_configs,
            peer_analysis_max_rounds=peer_analysis_max_rounds,
            additional_repos=additional_repos,
            max_concurrent_ai_calls=max_concurrent_ai_calls,
            auth_header=auth_header,
            ingest_only=ingest_only,
            system_prompt=effective_system_prompt,
        )
    finally:
        await source.cleanup_async()


async def _analyze_grouped_failures(
    test_failures: list[FailedTest],
    *,
    console_context: str,
    repo_path: Path | None,
    artifacts_context: str,
    group_label_prefix: str = "",
    additional_repos: dict[str, Path] | None = None,
    ai_provider: str = "",
    ai_model: str = "",
    ai_call_timeout: int | None = None,
    custom_prompt: str = "",
    server_url: str = "",
    job_id: str = "",
    peer_ai_configs: list[Any] | None = None,
    peer_analysis_max_rounds: int = 3,
    max_concurrent_ai_calls: int = 3,
    auth_header: str = "",
    system_prompt: str | None = None,
    ai_thinking_level: str = "off",
) -> tuple[list[FailureAnalysis], int, int]:
    """Group failures by signature, fan out analyze_failure_group, flatten + map exceptions.

    Returns:
        A tuple of (failures, unique_errors_count, failed_groups_count).
    """
    failure_groups: dict[str, list[FailedTest]] = defaultdict(list)
    for tf in test_failures:
        sig = get_failure_signature(tf)
        failure_groups[sig].append(tf)

    unique_errors = len(failure_groups)
    logger.info(
        f"Grouped {len(test_failures)} failures into {unique_errors} unique error types"
    )

    # Build tasks for each unique failure group
    total_groups = len(failure_groups)
    tasks: list[Coroutine[Any, Any, Any]] = []
    for group_idx, (_sig, group) in enumerate(failure_groups.items(), 1):
        if group_label_prefix:
            group_label = (
                f"{group_label_prefix}:{group_idx}/{total_groups}"
                if total_groups > 1
                else ""
            )
        else:
            group_label = f"{group_idx}/{total_groups}" if total_groups > 1 else ""
        tasks.append(
            analyze_failure_group(
                failures=group,
                console_context=console_context,
                repo_path=repo_path,
                ai_provider=ai_provider,
                ai_model=ai_model,
                ai_call_timeout=ai_call_timeout,
                custom_prompt=custom_prompt,
                artifacts_context=artifacts_context,
                server_url=server_url,
                job_id=job_id,
                peer_ai_configs=peer_ai_configs,
                peer_analysis_max_rounds=peer_analysis_max_rounds,
                group_label=group_label,
                additional_repos=additional_repos,
                max_concurrent_ai_calls=max_concurrent_ai_calls,
                auth_header=auth_header,
                all_groups=failure_groups,
                system_prompt=system_prompt,
                ai_thinking_level=ai_thinking_level,
            )
        )
    group_results = await run_parallel_with_limit(
        tasks, max_concurrency=max_concurrent_ai_calls
    )

    # Flatten results and handle exceptions
    failures: list[FailureAnalysis] = []
    failed_groups = 0
    group_list = list(failure_groups.values())
    group_sigs = list(failure_groups)
    for i, result in enumerate(group_results):
        if isinstance(result, Exception):
            from rootcoz.engine.chat import safe_exception_frames

            failed_groups += 1
            logger.error(
                "Child failure group %d raised %s\n%s",
                i + 1,
                type(result).__name__,
                safe_exception_frames(result),
            )
            # One placeholder builder for every path: a refusal keeps its
            # sentence instead of "check server logs".
            failures.extend(
                _failed_group_analyses(
                    group_sigs[i],
                    group_list[i],
                    analysis_error=incomplete_reason(result),
                    error_text=str(result),
                )
            )
        else:
            failures.extend(result)

    return failures, unique_errors, failed_groups


async def _ingest_child_job_inner(
    *,
    source_result: CISourceResult,
    job_name: str,
    build_number: int,
    jenkins_url: str,
    settings: Settings,
    depth: int,
    max_depth: int,
    passed_count: int,
    skipped_count: int,
    failed_count: int,
    own_scopes: list[tuple[str, int, list[dict[str, Any]]]],
    max_concurrent_ai_calls: int,
) -> ChildJobResult:
    """Fetch nested children and persist tests without clone or AI."""
    failed_children = source_result.child_job_infos
    if failed_children:
        child_tasks: list[Coroutine[Any, Any, Any]] = [
            analyze_child_job(
                child_name,
                child_num,
                settings,
                depth + 1,
                max_depth,
                ingest_only=True,
                max_concurrent_ai_calls=max_concurrent_ai_calls,
            )
            for child_name, child_num in failed_children
        ]
        child_results = await run_parallel_with_limit(
            child_tasks, max_concurrency=max_concurrent_ai_calls
        )
        child_bundles = _normalize_child_results(failed_children, child_results)
        child_analyses = [b.analysis for b in child_bundles]
        scopes = list(own_scopes)
        for bundle in child_bundles:
            scopes.extend(bundle.test_entry_scopes)
        total_failures = sum(len(child.failures) for child in child_analyses)
        summary = (
            f"Pipeline ingest: {len(child_analyses)} child job(s) collected. "
            f"{INGEST_COMPLETE_SUMMARY}"
        )
        if total_failures > 0:
            summary += f" Total: {total_failures} failure(s) stored."
        return ChildJobResult(
            analysis=ChildJobAnalysis(
                job_name=job_name,
                build_number=build_number,
                jenkins_url=jenkins_url,
                summary=summary,
                failures=[],
                failed_children=child_analyses,
                passed_count=passed_count,
                skipped_count=skipped_count,
                failed_count=failed_count,
            ),
            test_entry_scopes=scopes,
        )

    return ChildJobResult(
        analysis=ChildJobAnalysis(
            job_name=job_name,
            build_number=build_number,
            jenkins_url=jenkins_url,
            summary=INGEST_COMPLETE_SUMMARY,
            failures=source_result.unanalyzed_failure_analyses(),
            passed_count=passed_count,
            skipped_count=skipped_count,
            failed_count=failed_count,
        ),
        test_entry_scopes=own_scopes,
    )


def child_has_successful_analysis(child: ChildJobAnalysis) -> bool:
    """Whether a child tree contains at least one successful AI analysis.

    A row without a usable classification is not an analysis: placeholders and
    unclassified answers still appear in ``failures`` (so the tests stay
    visible), so counting them as success let a parent report work the AI never
    did.
    """
    if child.all_groups_failed or child.note:
        return False
    return any(not is_failed_analysis(failure) for failure in child.failures) or any(
        child_has_successful_analysis(nested) for nested in child.failed_children
    )


async def _analyze_child_job_inner(
    *,
    source: JenkinsSource,
    source_result: CISourceResult,
    job_name: str,
    build_number: int,
    jenkins_url: str,
    settings: Settings,
    depth: int,
    max_depth: int,
    repo_path: Path | None,
    ai_provider: str,
    ai_model: str,
    ai_call_timeout: int | None,
    custom_prompt: str,
    server_url: str,
    job_id: str,
    peer_ai_configs: list[Any] | None,
    peer_analysis_max_rounds: int,
    additional_repos: dict[str, Path] | None,
    max_concurrent_ai_calls: int,
    auth_header: str,
    ingest_only: bool,
    system_prompt: str | None = None,
) -> ChildJobResult:
    """Inner logic for analyze_child_job, separated to allow cleanup after completion."""
    child_artifacts_context = source_result.artifacts_context
    failed_children = source_result.child_job_infos
    _passed_count, _skipped_count, _failed_count = _child_counts_kwargs(source_result)
    own_scopes = _own_test_scope(job_name, build_number, source_result)

    if ingest_only:
        return await _ingest_child_job_inner(
            source_result=source_result,
            job_name=job_name,
            build_number=build_number,
            jenkins_url=jenkins_url,
            settings=settings,
            depth=depth,
            max_depth=max_depth,
            passed_count=_passed_count,
            skipped_count=_skipped_count,
            failed_count=_failed_count,
            own_scopes=own_scopes,
            max_concurrent_ai_calls=max_concurrent_ai_calls,
        )

    if failed_children:
        # Recursively analyze failed children IN PARALLEL with bounded concurrency
        child_tasks: list[Coroutine[Any, Any, Any]] = [
            analyze_child_job(
                child_name,
                child_num,
                settings,
                depth + 1,
                max_depth,
                repo_path,
                ai_provider,
                ai_model,
                ai_call_timeout,
                custom_prompt,
                server_url=server_url,
                job_id=job_id,
                peer_ai_configs=peer_ai_configs,
                peer_analysis_max_rounds=peer_analysis_max_rounds,
                additional_repos=additional_repos,
                max_concurrent_ai_calls=max_concurrent_ai_calls,
                auth_header=auth_header,
                system_prompt=system_prompt,
            )
            for child_name, child_num in failed_children
        ]
        child_results = await run_parallel_with_limit(
            child_tasks, max_concurrency=max_concurrent_ai_calls
        )

        # Handle exceptions in results
        child_bundles = _normalize_child_results(failed_children, child_results)
        child_analyses = [b.analysis for b in child_bundles]
        scopes = list(own_scopes)
        for bundle in child_bundles:
            scopes.extend(bundle.test_entry_scopes)

        # This job failed because children failed - skip Claude CLI analysis
        # Count failures from child analyses
        total_failures = sum(len(child.failures) for child in child_analyses)
        summary = f"Pipeline failed due to {len(child_analyses)} child job(s)."
        if total_failures > 0:
            summary += f" Total: {total_failures} failure(s) analyzed. See child analyses below."

        return ChildJobResult(
            analysis=ChildJobAnalysis(
                job_name=job_name,
                build_number=build_number,
                jenkins_url=jenkins_url,
                summary=summary,
                failures=[],  # Pipeline has no direct failures
                failed_children=child_analyses,
                passed_count=_passed_count,
                skipped_count=_skipped_count,
                failed_count=_failed_count,
            ),
            test_entry_scopes=scopes,
        )

    # No failed children - this is a leaf failure, analyze it directly
    test_failures = source_result.failures
    console_context = source_result.console_context

    # If we have test failures, group by signature and analyze unique groups
    if test_failures:
        with child_usage_scope(job_name, build_number):
            failures, unique_errors, failed_groups = await _analyze_grouped_failures(
                test_failures,
                console_context=console_context,
                repo_path=repo_path,
                artifacts_context=child_artifacts_context,
                group_label_prefix=job_name,
                additional_repos=additional_repos,
                ai_provider=ai_provider,
                ai_model=ai_model,
                ai_call_timeout=ai_call_timeout,
                custom_prompt=custom_prompt,
                server_url=server_url,
                job_id=job_id,
                peer_ai_configs=peer_ai_configs,
                peer_analysis_max_rounds=peer_analysis_max_rounds,
                max_concurrent_ai_calls=max_concurrent_ai_calls,
                auth_header=auth_header,
                system_prompt=system_prompt,
                ai_thinking_level=settings.ai_thinking_level,
            )

        # Propagate all-failed-groups note
        if unique_errors > 0 and failed_groups == unique_errors:
            logger.warning(
                "All %d analysis groups failed for child %s #%d",
                unique_errors,
                job_name,
                build_number,
            )
            return ChildJobResult(
                analysis=ChildJobAnalysis(
                    job_name=job_name,
                    build_number=build_number,
                    jenkins_url=jenkins_url,
                    note=f"All {unique_errors} analysis group(s) failed",
                    all_groups_failed=True,
                    failures=failures,
                    passed_count=_passed_count,
                    skipped_count=_skipped_count,
                    failed_count=_failed_count,
                ),
                test_entry_scopes=own_scopes,
            )

        # Generate summary from parallel results
        total_failures = len(failures)

        # Include deduplication info in summary if applicable
        if unique_errors < total_failures:
            summary = (
                f"{total_failures} failure(s) analyzed "
                f"({unique_errors} unique error type(s))"
            )
        else:
            summary = f"{total_failures} failure(s) analyzed"

        return ChildJobResult(
            analysis=ChildJobAnalysis(
                job_name=job_name,
                build_number=build_number,
                jenkins_url=jenkins_url,
                summary=summary,
                failures=failures,
                passed_count=_passed_count,
                skipped_count=_skipped_count,
                failed_count=_failed_count,
            ),
            test_entry_scopes=own_scopes,
        )

    # No structured test failures - fall back to single AI analysis of console output
    with child_usage_scope(job_name, build_number):
        success, failures, _error_text = await run_console_only_analysis(
            test_name=f"{job_name}#{build_number}",
            console_context=console_context,
            artifacts_context=child_artifacts_context,
            repo_path=repo_path,
            ai_provider=ai_provider,
            ai_model=ai_model,
            ai_call_timeout=ai_call_timeout,
            custom_prompt=custom_prompt,
            server_url=server_url,
            job_id=job_id,
            additional_repos=additional_repos,
            auth_header=auth_header,
            call_type="child_console",
            peer_ai_configs=peer_ai_configs,
            peer_analysis_max_rounds=peer_analysis_max_rounds,
            max_concurrent_ai_calls=max_concurrent_ai_calls,
            system_prompt=system_prompt,
            ai_thinking_level=settings.ai_thinking_level,
        )

    if not success:
        logger.error(
            "Console-only analysis failed for %s #%d: %s",
            job_name,
            build_number,
            _error_text,
        )
        return ChildJobResult(
            analysis=ChildJobAnalysis(
                job_name=job_name,
                build_number=build_number,
                jenkins_url=jenkins_url,
                # Placeholder rows (narration-only answer) carry their reason;
                # on a provider failure the list is empty and the note stands.
                failures=failures,
                note=_error_text
                or "Child console analysis failed; check server logs for details",
                all_groups_failed=True,
                passed_count=_passed_count,
                skipped_count=_skipped_count,
                failed_count=_failed_count,
            ),
            test_entry_scopes=own_scopes,
        )

    return ChildJobResult(
        analysis=ChildJobAnalysis(
            job_name=job_name,
            build_number=build_number,
            jenkins_url=jenkins_url,
            summary="Analysis complete",
            failures=failures,
            passed_count=_passed_count,
            skipped_count=_skipped_count,
            failed_count=_failed_count,
        ),
        test_entry_scopes=own_scopes,
    )


async def wait_for_jenkins_completion(
    jenkins_url: str,
    job_name: str,
    build_number: int,
    jenkins_user: str,
    jenkins_password: str,
    jenkins_ssl_verify: bool,
    poll_interval_minutes: int,
    max_wait_minutes: int,
    jenkins_timeout: int = 30,
    max_consecutive_failures: int = 5,
) -> tuple[bool, str]:
    """Poll Jenkins until the build finishes.

    Args:
        jenkins_url: Jenkins server base URL.
        job_name: Name of the Jenkins job.
        build_number: Build number to monitor.
        jenkins_user: Jenkins username for authentication.
        jenkins_password: Jenkins password or API token.
        jenkins_ssl_verify: Whether to verify SSL certificates.
        poll_interval_minutes: Minutes between polls.
        max_wait_minutes: Maximum minutes to wait before timing out.
            0 means no limit (poll forever until job finishes).
        jenkins_timeout: Jenkins API request timeout in seconds.
        max_consecutive_failures: Number of consecutive transient errors
            allowed before giving up. Defaults to 5.

    Returns:
        A tuple of (success, error_message). success is True if the build
        completed, False otherwise. error_message is empty on success.
    """
    client = JenkinsClient(
        url=jenkins_url,
        username=jenkins_user,
        password=jenkins_password,
        ssl_verify=jenkins_ssl_verify,
        timeout=jenkins_timeout,
    )

    unreachable_error = (
        "Cannot reach Jenkins; please verify the Jenkins URL, credentials, "
        "and network connectivity"
    )

    try:
        await asyncio.to_thread(client.get_whoami)
    except _JENKINS_FETCH_EXCEPTIONS as e:
        if is_jenkins_connectivity_error(e):
            # No traceback on either branch: python-jenkins renders its
            # tokenized constructor URL into the exception text.
            logger.error("Cannot reach Jenkins at %s", redact_urls_in_text(jenkins_url))
            return False, (
                "Jenkins connectivity error: unable to reach Jenkins; "
                "please verify the Jenkins URL and network connectivity"
            )
        else:
            logger.error(
                "Jenkins preflight failed at %s (%s)",
                redact_urls_in_text(jenkins_url),
                type(e).__name__,
            )
            err_str = str(e).lower()
            if isinstance(e, jenkins.JenkinsException) and any(
                m in err_str for m in ("unauthorized", "401", "forbidden", "403")
            ):
                return False, (
                    "Jenkins authentication/permission error: please verify "
                    "your credentials and access permissions"
                )
            return False, f"Jenkins preflight failed ({type(e).__name__}): {e}"

    if max_wait_minutes > 0:
        deadline: float | None = _time.monotonic() + max_wait_minutes * 60
    else:
        deadline = None  # No limit

    consecutive_failures = 0

    while True:
        try:
            build_info = await asyncio.to_thread(
                client.get_build_info_safe, job_name, build_number
            )

            if not build_info or "building" not in build_info:
                consecutive_failures += 1
                logger.warning(
                    "Empty/incomplete build_info for %s #%s (%d/%d)",
                    job_name,
                    build_number,
                    consecutive_failures,
                    max_consecutive_failures,
                )
                if consecutive_failures >= max_consecutive_failures:
                    return False, unreachable_error
            elif not build_info["building"]:
                logger.info(
                    f"Jenkins job {job_name} #{build_number} completed "
                    f"with result: {build_info.get('result')}"
                )
                return True, ""
            else:
                consecutive_failures = 0
                logger.info(f"Jenkins job {job_name} #{build_number} still running")

        except jenkins.NotFoundException:
            logger.error(
                f"Jenkins job {job_name} #{build_number} not found (404). "
                "Stopping poll."
            )
            return False, f"Jenkins job {job_name} #{build_number} not found (404)"

        except _JENKINS_FETCH_EXCEPTIONS as e:
            if not is_jenkins_connectivity_error(e):
                # A traceback would print the exception text, and python-jenkins
                # renders the tokenized constructor URL into it.
                logger.error(
                    "Non-transient error checking Jenkins status: %s",
                    type(e).__name__,
                )
                return False, "Jenkins poll failed; check server logs for details"
            consecutive_failures += 1
            logger.warning(
                "Transient error checking Jenkins status (%d/%d): %s",
                consecutive_failures,
                max_consecutive_failures,
                redact_urls_in_text(str(e)),
            )
            if consecutive_failures >= max_consecutive_failures:
                logger.error(
                    "Cannot reach Jenkins at %s after %d consecutive failures",
                    redact_urls_in_text(jenkins_url),
                    consecutive_failures,
                )
                return False, unreachable_error

        if deadline is not None:
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll_interval_minutes * 60, remaining))
        else:
            await asyncio.sleep(poll_interval_minutes * 60)

    error_msg = (
        f"Timed out waiting for Jenkins job {job_name} #{build_number} "
        f"after {max_wait_minutes} minutes"
    )
    logger.warning(error_msg)
    return False, error_msg
