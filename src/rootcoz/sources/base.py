"""Abstract base class for CI source plugins.

Every CI source (Jenkins, Prow, file/JUnit XML, raw input) implements `CISource`
to fetch build data and return a normalized `CISourceResult`.  The core analysis
engine works exclusively with these abstractions, keeping CI-specific details
out of the pipeline logic.
"""

from __future__ import annotations

import hashlib
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rootcoz import get_child_logger
from rootcoz.config import MAX_SAFE_BUILD_NUMBER
from rootcoz.engine.core import get_failure_signature, get_legacy_signature
from rootcoz.models import (
    AdditionalRepo,
    AiConfigEntry,
    AnalysisDetail,
    BaseTestEntry,
    ChildJobAnalysis,
    FailedTest,
    FailureAnalysis,
)
from rootcoz.temp_paths import cleanup_off_loop, delete_tree
from rootcoz.url_utils import (
    MAX_BUILD_URL_LENGTH,
    sanitize_http_href,
    strip_url_credentials,
)

INGEST_COMPLETE_SUMMARY = (
    "CI results have been collected and stored. AI analysis has not run. "
    "Select Analyze to investigate the recorded failures."
)

# Synthetic source placeholders that receive a short job_id suffix at enqueue
# time when no caller-supplied name or CI/XML-derived identity is available.
GENERIC_FALLBACK_DISPLAY_NAMES: frozenset[str] = frozenset(
    {
        "file-analysis",
        "raw-analysis",
        "prow-analysis",
        "jenkins-analysis",
        "prow-re-analysis",
        "file-re-analysis",
        "raw-re-analysis",
        "jenkins-re-analysis",
    }
)

if TYPE_CHECKING:
    from rootcoz.repository import RepositoryManager

logger = get_child_logger(__name__)


def cleanup_extract_dir(
    extract_path: Path | None, label: str = "extracted artifacts"
) -> None:
    """Remove a temporary artifact extraction directory.

    Logs the cleanup operation. Errors during removal are logged as warnings
    and swallowed so that cleanup failures never crash the pipeline.

    Args:
        extract_path: Path to the extracted directory to remove, or ``None``.
        label: Human-readable label for log messages.
    """
    if extract_path is None or not extract_path.exists():
        return
    logger.info("Cleaning up %s: %s", label, extract_path)
    nbytes, entries, failed = delete_tree(extract_path)
    # Formatted inline because the values belong in the line; ``delete_tree``
    # gives the same reason for its summary.
    logger.log(
        logging.WARNING if failed else logging.INFO,
        f"Cleanup {'incomplete' if failed else 'complete'}: {extract_path} "
        f"reclaimed={nbytes} ({nbytes / 1048576:.1f} MiB) entries={entries}"
        + (f" survived={failed} (left for a later reclaim)" if failed else ""),
    )


@dataclass
class WorkspaceFile:
    """A file to write to the AI workspace for analysis context.

    Attributes:
        filename: Name of the file (e.g. ``prow-context.txt``).
        content: Text content to write.
        instruction: Instruction appended to the AI prompt explaining
            what the file contains and why the AI must read it.
    """

    filename: str
    content: str
    instruction: str


@dataclass
class CISourceResult:
    """Normalized result returned by every CI source plugin.

    Attributes:
        failures: Extracted test failures — the main payload for analysis.
        passed_tests: Extracted passed test entries.
        skipped_tests: Extracted skipped test entries.
        console_context: Relevant console output provided as AI context.
        artifacts_context: Artifact content provided as AI context.
        build_url: URL to the CI build (e.g. Jenkins build URL).
        skip_analysis: When True, skip AI analysis (e.g. SUCCESS builds with no failures).
        extract_path: Temporary directory holding fetched artifacts;
            passed to ``cleanup`` for removal.
        child_job_infos: Metadata about failed child jobs as
            ``(job_name, build_number)`` tuples for recursive analysis.
        source_metadata: Optional metadata from the CI source plugin
            (e.g. Prow job type, PR number, repo info from prowjob.json).
        identity: Override fields for the result dict (e.g. job_name, build_number for Prow).
    """

    failures: list[FailedTest]
    passed_tests: list[BaseTestEntry] = field(default_factory=list)
    skipped_tests: list[BaseTestEntry] = field(default_factory=list)
    console_context: str = ""
    artifacts_context: str = ""
    build_url: str = ""
    skip_analysis: bool = False
    extract_path: Path | None = None
    child_job_infos: list[tuple[str, int]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    source_metadata: dict[str, Any] = field(default_factory=dict)
    identity: dict[str, Any] = field(default_factory=dict)

    def test_entry_dicts(self) -> list[dict[str, Any]]:
        """Build normalized test_entries dicts (passed/skipped/failed).

        Status values are always canonical: ``passed``, ``skipped``, ``failed``.
        Used by ``main.py`` before ``storage.save_test_entries``.
        """
        entries: list[dict[str, Any]] = []
        for te in self.passed_tests:
            entries.append(
                {
                    "test_name": te.test_name,
                    "duration": te.duration,
                    "status": "passed",
                }
            )
        for te in self.skipped_tests:
            entries.append(
                {
                    "test_name": te.test_name,
                    "duration": te.duration,
                    "status": "skipped",
                }
            )
        for te in self.failures:
            entries.append(
                {
                    "test_name": te.test_name,
                    "duration": te.duration,
                    "status": "failed",
                }
            )
        return entries

    def test_counts(self) -> tuple[int, int, int]:
        """Return ``(passed_count, skipped_count, failed_count)``."""
        return (
            len(self.passed_tests),
            len(self.skipped_tests),
            len(self.failures),
        )

    def unanalyzed_failure_analyses(self) -> list[FailureAnalysis]:
        """Build FailureAnalysis rows from fetch data with empty AI fields.

        ``error`` holds the source's message verbatim because it, together with
        the trace, is what the signature hashes. A trace-only failure therefore
        stores an empty message; :attr:`FailureAnalysis.display_error` is what
        shows the trace instead.
        """
        return [
            FailureAnalysis(
                test_name=failure.test_name,
                error=failure.error_message,
                stack_trace=failure.stack_trace,
                analysis=AnalysisDetail(),
                error_signature=get_legacy_signature(failure),
                error_signature_v2=get_failure_signature(failure),
            )
            for failure in self.failures
        ]


class CISource(ABC):
    """Abstract base class that every CI source plugin must implement.

    Subclasses override ``fetch`` to pull data from a specific CI system and
    return a ``CISourceResult``.  Optional hooks (``create_child_source``,
    ``cleanup``) have sensible defaults so simple sources only need ``fetch``.
    """

    #: Label passed to ``cleanup_extract_dir`` when removing ``_extract_path``.
    _extract_label: str = "extracted artifacts"
    #: Temporary artifact directory set by plugins that download archives.
    _extract_path: Path | None = None

    @abstractmethod
    async def fetch(self) -> CISourceResult:
        """Fetch build data from the CI source.

        Returns:
            A ``CISourceResult`` containing failures, context strings,
            and optional child-job metadata.
        """

    async def prepare_workspace(
        self,
        repo_path: Path | None = None,
        github_token: str = "",
    ) -> list[WorkspaceFile]:
        """Prepare workspace context files for AI analysis.

        Called after ``fetch`` with the cloned repository path. Plugins
        override this to produce files the AI should read before analysing
        failures (e.g. CI job context, PR diffs).

        Args:
            repo_path: Path to the cloned test repository workspace.
            github_token: Optional GitHub token for API calls (PR diffs).

        Returns:
            List of ``WorkspaceFile`` entries to write to the workspace.
        """
        return []

    def create_child_source(
        self, _job_name: str, _build_number: int
    ) -> CISource | None:
        """Create a child source for a downstream job.

        Jenkins overrides this to spawn ``JenkinsSource`` instances for
        pipeline child jobs.  Sources without child-job semantics (e.g. raw
        input) return ``None``.

        Returns:
            A new ``CISource`` for the child job, or ``None`` if the source
            does not support child jobs.
        """
        return None

    async def refetch_context(self) -> CISourceResult:
        """Re-download console output and artifacts for reanalysis.

        Called by per-failure reanalysis to provide the same evidence
        the original analysis had.  Returns a ``CISourceResult`` with
        at least ``console_context`` and ``artifacts_context`` populated;
        other fields (``failures``, ``child_job_infos``) may be empty.

        The caller is responsible for calling ``cleanup()`` when done.

        The default implementation returns an empty result — suitable
        for sources without remote console/artifact data (e.g. file, raw).
        Subclasses that fetch from a CI system should override this.
        """
        return CISourceResult(failures=[])

    async def populate_chat_workspace(
        self,
        workspace: Path,
        *,
        github_token: str = "",
    ) -> bool:
        """Write CI build context files into a chat workspace.

        Called when a user opens chat for an analyzed job so the AI can
        read console output, artifacts, and source-specific context files.
        Sources without remote data return ``False``.

        Args:
            workspace: Per-user chat workspace directory.
            github_token: Optional GitHub token for PR diffs and repo access.

        Returns:
            True if any files were written to the workspace.
        """
        return False

    @classmethod
    def validate_request(cls, body: Any, merged: Any) -> None:
        """Validate source-specific request fields before enqueue.

        Raise ``ValueError`` (or ``HTTPException``) when required config
        is missing. Default is a no-op.
        """
        return

    @classmethod
    def build_request_params(
        cls, body: Any, merged: Any, base_params: dict[str, Any]
    ) -> dict[str, Any]:
        """Extend ``base_params`` with source-specific persisted fields.

        Mutates and returns ``base_params``. Default leaves params unchanged.
        """
        return base_params

    @staticmethod
    def _normalize_job_name(value: Any) -> str | None:
        """Return a stripped non-empty job name string, or ``None``."""
        return value.strip() if isinstance(value, str) and value.strip() else None

    @staticmethod
    def _normalize_build_number(value: Any) -> int | None:
        """Return a positive JS/SQLite-safe integer build number, or ``None``."""
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, int):
            return value if 0 < value <= MAX_SAFE_BUILD_NUMBER else None
        if isinstance(value, str):
            stripped = value.strip()
            # MAX_SAFE_BUILD_NUMBER is 16 digits (2**53 - 1); ASCII check rejects
            # Unicode digits that pass str.isdigit() but fail int(), and length
            # cap avoids Python's int-conversion DoS limit on malformed strings.
            if stripped.isascii() and stripped.isdigit() and len(stripped) <= 16:
                try:
                    parsed = int(stripped)
                except ValueError:
                    return None
                return parsed if 0 < parsed <= MAX_SAFE_BUILD_NUMBER else None
        return None

    @staticmethod
    def _normalize_build_url(value: Any) -> str:
        """Return a sanitized, credential-free http(s) build URL, or ``""``."""
        if not isinstance(value, str):
            return ""
        cleaned = sanitize_http_href(strip_url_credentials(value))
        return cleaned if cleaned and len(cleaned) <= MAX_BUILD_URL_LENGTH else ""

    @staticmethod
    def _extract_job_name(body: Any) -> str | None:
        """Return a stripped explicit ``job_name`` from ``body``, or ``None``."""
        return CISource._normalize_job_name(getattr(body, "job_name", None))

    @staticmethod
    def _extract_build_number(body: Any) -> int | None:
        """Return a positive ``build_number`` from ``body``, or ``None``."""
        return CISource._normalize_build_number(getattr(body, "build_number", None))

    @staticmethod
    def _extract_build_url(body: Any) -> str:
        """Return a sanitized ``build_url`` from ``body``, or ``""``."""
        return CISource._normalize_build_url(getattr(body, "build_url", None))

    @staticmethod
    def _build_optional_identity(
        job_name: str | None, build_number: int | None
    ) -> dict[str, Any]:
        """Build an identity dict carrying optional ``job_name`` and ``build_number``."""
        identity: dict[str, Any] = {}
        if job_name:
            identity["job_name"] = job_name
        if build_number is not None:
            identity["build_number"] = build_number
        return identity

    @staticmethod
    def _persist_optional_build_identity(
        body: Any, base_params: dict[str, Any]
    ) -> dict[str, Any]:
        """Persist optional ``job_name``, ``build_number``, and ``build_url``."""
        job_name = CISource._extract_job_name(body)
        if job_name:
            base_params["job_name"] = job_name
        build_number = CISource._extract_build_number(body)
        if build_number is not None:
            base_params["build_number"] = build_number
        build_url = CISource._extract_build_url(body)
        if build_url:
            base_params["build_url"] = build_url
        return base_params

    @staticmethod
    def _restore_optional_build_identity(
        decrypted_params: dict[str, Any], fields: dict[str, Any]
    ) -> dict[str, Any]:
        """Restore optional ``job_name``, ``build_number``, and ``build_url``."""
        job_name = CISource._normalize_job_name(decrypted_params.get("job_name"))
        if job_name:
            fields["job_name"] = job_name
        build_number = CISource._normalize_build_number(
            decrypted_params.get("build_number")
        )
        if build_number is not None:
            fields["build_number"] = build_number
        build_url = CISource._normalize_build_url(decrypted_params.get("build_url"))
        if build_url:
            fields["build_url"] = build_url
        return fields

    @classmethod
    def pre_persist_identity_from_request(cls, body: Any) -> dict[str, Any]:
        """Identity fields to stamp on the initial result before ``fetch``.

        Stamps an explicit ``job_name`` and positive ``build_number`` when
        present on the request; otherwise returns an empty dict (display name
        only until fetch).
        """
        return cls._build_optional_identity(
            cls._extract_job_name(body), cls._extract_build_number(body)
        )

    @classmethod
    def from_analyze_request(cls, body: Any, merged: Any) -> CISource:
        """Construct a source plugin from an analyze/re-analyze request.

        Subclasses used by the shared CI-source analysis path must override.
        """
        raise NotImplementedError(
            f"{cls.__name__} does not support from_analyze_request"
        )

    @classmethod
    def default_display_name(cls, body: Any) -> str:
        """Default job display name when the request has no explicit ``name``.

        Subclasses override to derive a name from source-specific fields.
        """
        return getattr(body, "job_name", None) or f"{cls.__name__}-analysis"

    @classmethod
    def resolve_display_name(cls, body: Any) -> tuple[str, bool]:
        """Return ``(display_name, is_generic_fallback)`` for a request.

        ``is_generic_fallback`` is ``True`` only when the resolved name is a
        synthetic placeholder that should receive a short ``job_id`` suffix at
        enqueue time, never when the name came from caller input or CI/XML
        metadata.
        """
        name = cls.default_display_name(body)
        return name, (
            name in GENERIC_FALLBACK_DISPLAY_NAMES
            and cls._extract_job_name(body) is None
        )

    @classmethod
    def restore_reanalyze_fields(
        cls, decrypted_params: dict[str, Any]
    ) -> dict[str, Any]:
        """Restore source-specific fields for re-analysis from stored params.

        Returns a dict of fields to merge into a ``UnifiedAnalyzeRequest``.
        Raises ``ValueError`` when required stored fields are missing.
        """
        raise NotImplementedError(
            f"{cls.__name__} does not support restore_reanalyze_fields"
        )

    @classmethod
    def initial_status(cls, body: Any, merged: Any) -> str:
        """Initial job status when enqueueing. Default ``pending``."""
        _ = body, merged
        return "pending"

    def requires_pre_fetch(self) -> bool:
        """Whether ``pre_fetch`` should run before ``fetch`` (e.g. wait)."""
        return False

    async def pre_fetch(self, job_id: str) -> str | None:
        """Optional pre-fetch hook (e.g. wait for CI build to finish).

        Returns ``None`` on success, or an error message string on failure.
        Called by ``_process_ci_source_analysis`` before ``source.fetch()``
        when ``requires_pre_fetch()`` is True. Status updates are handled
        by the caller — this method only performs the wait/poll work.
        """
        _ = job_id
        return None

    def pre_fetch_phase(self) -> str:
        """Progress phase name for the pre-fetch wait step."""
        return "waiting_for_build"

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
        peer_ai_configs: list[AiConfigEntry] | None = None,
        cloned_repos: dict[str, Any] | None = None,
        auth_header: str = "",
        ingest_only: bool = False,
    ) -> tuple[list[ChildJobAnalysis], list[tuple[str, int, list[dict[str, Any]]]]]:
        """Analyze failed child jobs (e.g. Jenkins pipeline sub-jobs).

        Returns:
            ``(analyses, test_entry_scopes)`` where each scope is
            ``(child_job_name, child_build_number, entry_dicts)``.
            Default is empty analyses and no scopes. Jenkins overrides.
            When ``ingest_only`` is True, fetch child tests without AI.
        """
        _ = (
            source_result,
            settings,
            repo_path,
            ai_provider,
            ai_model,
            custom_prompt,
            server_url,
            job_id,
            peer_ai_configs,
            cloned_repos,
            auth_header,
            ingest_only,
        )
        return [], []

    @classmethod
    def pre_enqueue_build_url(cls, body: Any, merged: Any) -> str:
        """Compute a build URL to persist at enqueue time (before fetch).

        Default returns empty string. Jenkins overrides to build the URL
        from jenkins_url + job_name + build_number.
        """
        _ = body, merged
        return ""

    async def persist_fetch_metadata(
        self, job_id: str, source_result: CISourceResult
    ) -> None:
        """Persist source-specific metadata after ``fetch`` (optional).

        Default is a no-op. Prow overrides to store the resolved GCS prefix.
        """
        return

    @classmethod
    def from_stored_params(
        cls,
        params: dict[str, Any],
        settings: Any = None,
        *,
        child_job_name: str = "",
        child_build_number: int = 0,
    ) -> CISource | None:
        """Reconstruct a source plugin from stored request params.

        Used by per-failure reanalysis to recreate the source that
        produced the original analysis, so it can refetch context.

        Args:
            params: Decrypted ``request_params`` from the stored result.
            settings: Server ``Settings`` object (needed for Jenkins
                connection info, artifact config, etc.).
            child_job_name: For Jenkins child job failures — overrides
                the job name from params.
            child_build_number: For Jenkins child job failures — overrides
                the build number from params.

        Returns:
            A ``CISource`` instance, or ``None`` if the source type
            cannot be reconstructed (e.g. file/raw — no remote data).
        """
        return None

    def cleanup(self) -> None:
        """Remove temporary artifact extraction directory when present.

        Called by the core engine after analysis completes. Sources that
        download artifacts set ``_extract_path`` and may override
        ``_extract_label`` for log wording. Sources without an extract
        directory are a no-op.

        Sync on purpose: it is a reaper step, not something a coroutine calls
        directly (see ``cleanup_async``).
        """
        if self._extract_path:
            cleanup_extract_dir(self._extract_path, label=self._extract_label)
            self._extract_path = None

    async def cleanup_async(self) -> None:
        """``cleanup`` off the event loop — extract trees are not small."""
        what = self._extract_path.name if self._extract_path else type(self).__name__
        await cleanup_off_loop(what, self.cleanup)


@dataclass
class WorkspaceSetupResult:
    """Result of setting up an analysis workspace."""

    repo_path: Path
    cloned_repos: dict[str, Path] = field(default_factory=dict)
    repo_context: str = ""
    #: Where the tests repo actually landed, when it landed at all. The caller
    #: must use this rather than re-deriving the name: a resolver-rewritten name
    #: would otherwise leave ``.rootcoz/settings.json`` unread for a repository
    #: that *was* cloned.
    tests_repo_path: Path | None = None


async def setup_analysis_workspace(
    repo_manager: RepositoryManager,
    *,
    tests_repo_url: str = "",
    tests_repo_ref: str = "",
    tests_repo_token: str = "",
    additional_repos: list[AdditionalRepo] | None = None,
    extract_path: Path | None = None,
    artifacts_context: str = "",
    job_id: str = "",
) -> tuple[WorkspaceSetupResult, str]:
    """Create workspace, clone repos, copy resources, link artifacts.

    Shared helper that eliminates workspace-setup duplication across
    ``_process_ci_source_analysis``, ``_reanalyze_failure_background``,
    and Jenkins child-job orchestration.

    Args:
        repo_manager: Pre-created ``RepositoryManager`` (caller owns lifecycle).
        tests_repo_url: URL of the test repository to clone.
        tests_repo_ref: Git ref (branch/tag/SHA) to check out.
        tests_repo_token: Token for authenticating to the test repo.
        additional_repos: List of additional repo dicts to clone.
        extract_path: Path to downloaded build artifacts to symlink.
        artifacts_context: Text context describing artifacts; cleared
            if artifact linking fails.
        job_id: Job identifier for log messages.

    Returns:
        Tuple of ``(WorkspaceSetupResult, effective_artifacts_context)``.
        ``artifacts_context`` may be cleared if artifact linking fails.
    """
    from rootcoz.config import get_settings
    from rootcoz.engine.core import (
        CLONE_FAILURES,
        RepoTarget,
        copy_rootcoz_pi_resources,
        prepare_workspace_repos,
        raise_first_unexpected,
        safe_update_clone_progress,
        tests_repo_target,
    )
    from rootcoz.repository import clone_failure_reason
    from rootcoz.url_utils import sanitize_clone_url

    repo_path = repo_manager.create_workspace()
    cloned_repos: dict[str, Path] = {}
    repo_context = ""
    tests_repo_path: Path | None = None
    failure_label = "Clone worker failed"

    logger.debug("Workspace created at %s", repo_path)

    target = (
        tests_repo_target(
            tests_repo_url,
            tests_repo_ref,
            additional_repos or [],
            depth=get_settings().analysis_clone_depth,
        )
        if tests_repo_url
        else None
    )
    if target is not None:

        async def _started(repo: RepoTarget) -> None:
            logger.debug(
                "Cloning test repo: %s (ref=%s)",
                sanitize_clone_url(str(repo.url)),
                repo.ref,
            )
            await safe_update_clone_progress(
                job_id, repo.name, True, url=str(repo.url), ref=repo.ref
            )

        async def _finished(
            repo: RepoTarget, state: str, error: BaseException | None
        ) -> None:
            nonlocal failure_label
            if error is not None:
                failure_label = clone_failure_reason(error)
            await safe_update_clone_progress(
                job_id,
                repo.name,
                False,
                state=state,
                # A cancelled clone has no failure to name.
                reason=failure_label if state == "failed" else "",
            )

        outcome = await prepare_workspace_repos(
            repo_manager,
            repo_path,
            [target],
            # The tests-repo token may be the deployment's own setting: it rides
            # to whatever host the tests repo names, deliberately.
            credential=tests_repo_token,
            # A cancelled await cannot stop a worker already inside ``git
            # clone``; joining it is what keeps cleanup from racing the clone.
            cancellation="propagate",
            # One repository, and this path never took a clone slot.
            admit=False,
            on_repo_start=_started,
            on_repo_end=_finished,
        )
        cloned_repos.update(outcome.cloned)
        tests_repo_path = next(iter(outcome.cloned.values()), None)
        if tests_repo_path is not None:
            repo_context = (
                f"\nTest repository cloned from: "
                f"{sanitize_clone_url(str(target.url))} "
                f"(at {tests_repo_path.name}/)"
            )
        elif outcome.failed:
            repo_context = f"\nFailed to clone repository ({failure_label})"
        raise_first_unexpected(outcome.errors, (*CLONE_FAILURES, TypeError))

    # Additional repositories are resolved after reading the test repo's settings.
    if cloned_repos:
        copy_rootcoz_pi_resources(cloned_repos, repo_path)

    if extract_path and not link_artifacts_to_workspace(
        repo_path, extract_path, job_id
    ):
        artifacts_context = ""

    result = WorkspaceSetupResult(
        repo_path=repo_path,
        cloned_repos=cloned_repos,
        repo_context=repo_context,
        tests_repo_path=tests_repo_path,
    )
    return result, artifacts_context


def append_repo_context(custom_prompt: str, repo_context: str) -> str:
    """Append clone-status context to a custom prompt when present."""
    if not repo_context:
        return custom_prompt
    if custom_prompt:
        return f"{custom_prompt}{repo_context}"
    return repo_context.lstrip("\n")


def write_workspace_file_list(
    workspace: Path,
    files: list[WorkspaceFile],
    *,
    skip_existing: bool = False,
    log_prefix: str = "",
) -> bool:
    """Write workspace context files; return True if any file was written."""
    wrote_any = False
    for workspace_file in files:
        target = workspace / workspace_file.filename
        if skip_existing and target.exists():
            continue
        try:
            target.write_text(workspace_file.content)
            logger.info("%sWrote %s", log_prefix, target.name)
            wrote_any = True
        except OSError:
            logger.warning("Failed to write %s", target.name, exc_info=True)
    return wrote_any


_NO_CONSOLE_OUTPUT = "No console output available for this build."


def write_console_output_file(
    workspace: Path,
    raw_output: str | None,
    *,
    log_prefix: str = "Chat: ",
) -> bool:
    """Write ``console-output.txt`` for chat workspace population.

    Empty/falsy ``raw_output`` uses a shared fallback message. Returns
    ``True`` when the file was written successfully.

    Always writes UTF-8 with ``errors="replace"`` so remote build logs with
    unpaired surrogates or other awkward characters cannot abort chat
    workspace population via ``UnicodeEncodeError``.
    """
    console_file = workspace / "console-output.txt"
    content = raw_output if raw_output else _NO_CONSOLE_OUTPUT
    try:
        console_file.write_text(content, encoding="utf-8", errors="replace")
        logger.info("%swrote console-output.txt (%d chars)", log_prefix, len(content))
        return True
    except OSError, UnicodeError:
        logger.warning(
            "%sfailed to write console-output.txt", log_prefix, exc_info=True
        )
        return False


def write_workspace_context_file(
    filepath: Path,
    content: str,
    instruction: str,
    custom_prompt: str,
    job_id: str,
) -> str:
    """Write a context file to the AI workspace and prepend a MANDATORY instruction.

    Returns the updated ``custom_prompt``, or the original on write failure.
    """
    try:
        filepath.write_text(content)
        full_instruction = (
            f"\n\nMANDATORY: Read {filepath} before analyzing. {instruction}"
        )
        return (
            full_instruction + "\n" + custom_prompt
            if custom_prompt
            else full_instruction
        )
    except OSError:
        logger.warning(
            "Failed to write %s for job %s",
            filepath.name,
            job_id,
            exc_info=True,
        )
        return custom_prompt


async def apply_source_workspace_files(
    source: CISource,
    repo_path: Path,
    custom_prompt: str,
    job_id: str,
    *,
    github_token: str = "",
) -> str:
    """Write plugin workspace files and update the analysis prompt."""
    workspace_files = await source.prepare_workspace(
        repo_path=repo_path, github_token=github_token
    )
    updated_prompt = custom_prompt
    for workspace_file in workspace_files:
        updated_prompt = write_workspace_context_file(
            filepath=repo_path / workspace_file.filename,
            content=workspace_file.content,
            instruction=workspace_file.instruction,
            custom_prompt=updated_prompt,
            job_id=job_id,
        )
    return updated_prompt


def link_refetched_artifacts(
    repo_path: Path,
    extract_path: Path | None,
    artifacts_context: str,
    job_id: str,
) -> str:
    """Link refetched artifacts into the workspace, clearing context on failure."""
    if not extract_path:
        return artifacts_context
    if link_artifacts_to_workspace(repo_path, extract_path, job_id):
        return artifacts_context
    return ""


async def run_console_only_analysis(
    *,
    test_name: str,
    console_context: str,
    artifacts_context: str,
    repo_path: Path | None,
    ai_provider: str,
    ai_model: str,
    ai_call_timeout: int | None,
    custom_prompt: str,
    server_url: str,
    job_id: str,
    additional_repos: dict[str, Path] | None,
    auth_header: str,
    call_type: str = "console",
    peer_ai_configs: list[AiConfigEntry] | None = None,
    peer_analysis_max_rounds: int = 3,
    max_concurrent_ai_calls: int = 3,
    system_prompt: str | None = None,
    ai_thinking_level: str = "off",
) -> tuple[bool, list[FailureAnalysis], str]:
    """Run console-only AI analysis when no structured test failures exist."""
    from rootcoz.engine.core import (
        AnalysisIncompleteError,
        _failed_group_analyses,
        analyze_failure_group,
        get_failure_signature,
        normalize_pre_slash_for_signature,
    )
    from rootcoz.models import FailedTest

    synthetic_failure = FailedTest(
        test_name=test_name,
        error_message=(
            "Console-only analysis — read the mandatory console-output section "
            "in the analysis prompt before analyzing."
        ),
        stack_trace=f"console_sha256:{hashlib.sha256(normalize_pre_slash_for_signature(console_context).encode()).hexdigest()}",
    )

    try:
        results = await analyze_failure_group(
            failures=[synthetic_failure],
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
            group_label=call_type,
            additional_repos=additional_repos,
            max_concurrent_ai_calls=max_concurrent_ai_calls,
            auth_header=auth_header,
            system_prompt=system_prompt,
            ai_thinking_level=ai_thinking_level,
        )
        return True, results, ""
    except AnalysisIncompleteError as exc:
        # The model answered but never classified the failure: a re-analysis can
        # fix that, new credentials cannot. Keep the reason on the placeholder
        # row so the report says why instead of blaming the credentials.
        logger.error(
            "Console-only analysis incomplete for job=%s: %s (text_length=%d)",
            job_id,
            exc,
            len(exc.raw_text),
        )
        return (
            False,
            _failed_group_analyses(
                get_failure_signature(synthetic_failure),
                [synthetic_failure],
                analysis_error=str(exc),
            ),
            str(exc),
        )
    except (RuntimeError, ValueError, OSError, TypeError) as exc:
        from rootcoz.engine.chat import safe_exception_frames

        logger.error(
            "Console-only analysis failed: %s\n%s",
            type(exc).__name__,
            safe_exception_frames(exc),
        )
        # A refusal names its cause and its fix; the child note stores it as-is.
        from rootcoz.ai_client import SESSION_REFUSAL_MARKER

        error_text = str(exc).strip()
        refusal = error_text.startswith(SESSION_REFUSAL_MARKER)
        return (
            False,
            _failed_group_analyses(
                get_failure_signature(synthetic_failure),
                [synthetic_failure],
                error_text=error_text,
            ),
            error_text
            if refusal
            else "AI analysis failed. Check provider credentials and try again.",
        )


def resolve_display_build_id(result_data: dict[str, Any]) -> str | int:
    """Resolve the best display identifier for a build.

    Returns build_id (string) when build_number is missing/zero,
    otherwise build_number (int).
    """
    build_number = result_data.get("build_number")
    if build_number:
        return build_number
    build_id = result_data.get("build_id", "")
    return build_id if build_id else 0


def _artifacts_symlink_is_valid(link: Path, extract_path: Path) -> bool:
    """Return True when *link* is a symlink that resolves to *extract_path*."""
    if not link.is_symlink():
        return False
    try:
        return link.resolve() == extract_path.resolve() and extract_path.exists()
    except OSError:
        return False


def _remove_artifacts_symlink(link: Path, job_id: str, *, required: bool) -> bool:
    """Best-effort removal of a ``build-artifacts`` symlink.

    Args:
        link: Path to the symlink.
        job_id: Job id for log context.
        required: When True, failure to remove is fatal (return False).
            When False, removal is best-effort (always return True).

    Returns:
        ``False`` only when *required* and removal fails; otherwise ``True``.
    """
    if not link.is_symlink():
        return True
    try:
        link.unlink()
        logger.info("Removed artifacts symlink at %s (job %s)", link, job_id)
        return True
    except OSError:
        logger.warning(
            "Could not remove artifacts symlink for job %s",
            job_id,
            exc_info=True,
        )
        return not required


def link_artifacts_to_workspace(
    repo_path: Path, extract_path: Path, job_id: str
) -> bool:
    """Symlink downloaded artifacts into the AI workspace.

    Creates a ``build-artifacts`` symlink inside *repo_path* pointing to
    *extract_path* so the AI can explore artifacts via a stable relative path.

    If ``build-artifacts`` already exists as a symlink to *extract_path*
    (common on reanalysis / chat reuse), treat that as success so callers do
    not clear ``artifacts_context``. Broken or wrong-target symlinks are
    repaired (or removed if *extract_path* is missing). A pre-existing
    non-symlink path is treated as failure.

    Returns:
        ``True`` if the link was created or already points at *extract_path*,
        ``False`` on failure.
    """
    link = repo_path / "build-artifacts"
    if _artifacts_symlink_is_valid(link, extract_path):
        logger.info(
            "Artifacts symlink already valid at %s (job %s)",
            link,
            job_id,
        )
        return True
    if link.is_symlink():
        # Broken or wrong-target symlink — remove before recreate (or fail).
        if not _remove_artifacts_symlink(link, job_id, required=True):
            return False
    elif link.exists():
        # File or directory occupying the reserved name — do not claim success.
        logger.warning(
            "build-artifacts exists but is not a symlink to fetched artifacts "
            "at %s (job %s) — clearing artifacts context",
            link,
            job_id,
        )
        return False
    if not extract_path.exists():
        logger.warning(
            "Artifacts extract path missing at %s (job %s) — clearing artifacts context",
            extract_path,
            job_id,
        )
        return False
    try:
        link.symlink_to(extract_path)
    except FileExistsError:
        # Race: created between the existence check and symlink_to.
        if _artifacts_symlink_is_valid(link, extract_path):
            logger.info(
                "Artifacts symlink already valid at %s (job %s)",
                link,
                job_id,
            )
            return True
        logger.warning(
            "build-artifacts path conflict at %s (job %s) — clearing artifacts context",
            link,
            job_id,
        )
        _remove_artifacts_symlink(link, job_id, required=False)
        return False
    except OSError:
        logger.warning(
            "Could not link artifacts into workspace for job %s",
            job_id,
            exc_info=True,
        )
        return False
    if not _artifacts_symlink_is_valid(link, extract_path):
        logger.warning(
            "Artifacts symlink invalid after create at %s (job %s) — "
            "clearing artifacts context",
            link,
            job_id,
        )
        _remove_artifacts_symlink(link, job_id, required=False)
        return False
    logger.info("Linked artifacts into workspace: %s (job %s)", link, job_id)
    return True
