"""Chat engine for interactive AI sessions about analyzed jobs.

Builds job-scoped system prompts and manages AI CLI conversations.
"""

import base64
import re
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from pi_sidecar_client import get_sidecar_client

from rootcoz import ai_catalog, get_child_logger
from rootcoz.ai_client import (
    CHAT_BUILTIN_TOOLS,
    DEFAULT_THINKING_LEVEL,
    EMPTY_CHAT_ANSWER_ERROR,
    SessionCreationRefused,
    _sanitize_diagnostic,
    call_ai,
    create_session_safely,
    effective_thinking_level_for_call,
    format_ai_diagnostic,
    normalize_thinking_level,
)
from rootcoz.error_messages import tracker_credential_message, unavailable_sentence
from rootcoz.jira import (
    JiraConnection,
    classify_jira_secret,
    resolve_jira_connection_from_params,
)
from rootcoz.storage import AI_SYSTEM_USERNAME
from rootcoz.temp_paths import (
    ABANDON,
    DeleteResult,
    PathState,
    _Abandoned,
    delete_tree,
    reusable_path_lock,
    sanitize_path_part,
    user_dir_key,
    workspace_lock,
)
from rootcoz.utils import single_line_diagnostic

logger = get_child_logger(__name__)

_CHAT_WORKSPACE_PREFIX = "rootcoz-chat-"
WORKSPACE_BASE_PR_PROMPT_FILENAME = "base-pr-prompt.md"
WORKSPACE_PR_PROMPT_FILENAME = "pr-prompt.md"
_TRACKER_DISPLAY_NAMES: dict[str, str] = {
    "github": "GitHub",
    "gitlab": "GitLab",
    "jira": "Jira",
}


def _tmp_root() -> Path:
    """Return the process temp root (honors ``TMPDIR``)."""
    return Path(tempfile.gettempdir()).resolve()


def chat_workspace_root() -> Path:
    """The one directory chat workspaces are created under (honours ``TMPDIR``)."""
    return _tmp_root()


def chat_workspace_name(job_id: str) -> str:
    """A job's chat workspace directory name — no I/O, no ``resolve()``.

    The startup reclaim builds the names it protects from the same function, so
    the creator and the sweeper cannot disagree about the sanitisation.
    """
    return _CHAT_WORKSPACE_PREFIX + sanitize_path_part(job_id)


def get_chat_workspace(job_id: str, username: str = "") -> Path:
    """Get the chat workspace path for a job and user."""
    safe_user = user_dir_key(username) if username else ""
    tmp = _tmp_root()
    if safe_user:
        workspace = tmp / chat_workspace_name(job_id) / safe_user
    else:
        workspace = tmp / chat_workspace_name(job_id)
    # Verify the resolved path is still under the process temp root
    resolved = workspace.resolve()
    if not resolved.is_relative_to(tmp):
        raise ValueError(f"Invalid job_id/username for workspace: {job_id}/{username}")
    return workspace


def ensure_chat_workspace(job_id: str, username: str = "") -> Path:
    """Create the chat workspace directory if it doesn't exist."""
    workspace = get_chat_workspace(job_id, username)
    workspace.mkdir(parents=True, exist_ok=True)
    workspace.chmod(0o700)
    logger.info("Chat workspace created: %s", workspace)
    return workspace


@asynccontextmanager
async def chat_workspace_lock(
    job_id: str, username: str = ""
) -> AsyncIterator[PathState]:
    """Hold the chat workspace's path lock for the create/reuse decision.

    The path is deterministic and reused across messages, so a queued delete of
    ``rootcoz-chat-{job}/{user}`` must finish before the next message creates into it.
    Yields the :class:`~rootcoz.temp_paths.PathState` and raises
    :class:`~rootcoz.temp_paths.PathStateUnknown` when a live builder still owns
    a marked tree, or the recovery could not delete every path in it, so no caller
    reaches repository preparation on a half-deleted workspace.
    """
    async with reusable_path_lock(
        job_id, get_chat_workspace(job_id, username)
    ) as state:
        yield state


def purge_chat_staging(workspace: Path) -> None:
    """Drop a killed clone's staging residue from a chat workspace.

    ``clone_into`` stages under ``.staging`` and scrubs the token before it
    renames, but a hard kill (no ``finally``) leaves the tree — and its
    ``.git/config`` — behind, in a directory the agent can read.
    """
    from rootcoz.temp_paths import delete_tree

    staging = workspace / ".staging"
    if staging.is_symlink() or staging.exists():
        delete_tree(staging)


def copy_base_pr_prompt_to_workspace(workspace: Path) -> Path | None:
    """Copy built-in ``pr-workflow.md`` to ``<workspace>/base-pr-prompt.md`` safely."""
    from rootcoz.engine.core import (
        BUILTIN_PR_WORKFLOW_FILENAME,
        ORCHESTRATOR_AGENTS_DIR,
    )

    if not workspace.exists() or workspace.is_symlink() or not workspace.is_dir():
        return None
    source = ORCHESTRATOR_AGENTS_DIR / BUILTIN_PR_WORKFLOW_FILENAME
    if not source.is_file():
        logger.warning("Built-in PR workflow prompt not found: %s", source)
        return None
    target = workspace / WORKSPACE_BASE_PR_PROMPT_FILENAME
    if target.is_symlink():
        target.unlink(missing_ok=True)
    try:
        resolved_ws = workspace.resolve(strict=True)
        resolved_target = target.resolve(strict=False)
        if not resolved_target.is_relative_to(resolved_ws):
            return None
        shutil.copy2(source, target)
        target.chmod(0o600)
    except OSError:
        logger.warning(
            "Chat: failed to copy base PR prompt to %s", target, exc_info=True
        )
        return None
    return target


def write_workspace_pr_prompt(
    workspace: Path,
    pr_prompt: str | None,
    *,
    clear_when_empty: bool = False,
) -> Path | None:
    """Safely write or clear ``<workspace>/pr-prompt.md`` without following symlinks."""
    if not workspace.exists() or workspace.is_symlink() or not workspace.is_dir():
        return None
    target = workspace / WORKSPACE_PR_PROMPT_FILENAME
    if target.is_symlink():
        target.unlink(missing_ok=True)
    text = (pr_prompt or "").strip()
    if text:
        try:
            resolved_ws = workspace.resolve(strict=True)
            resolved_target = target.resolve(strict=False)
            if not resolved_target.is_relative_to(resolved_ws):
                return None
            target.write_text(pr_prompt or "", encoding="utf-8")
            target.chmod(0o600)
        except OSError:
            logger.warning("Chat: failed to write %s", target, exc_info=True)
            return None
        return target
    if clear_when_empty:
        target.unlink(missing_ok=True)
        return None
    return target if target.is_file() else None


def discover_workspace_pr_prompt_paths(workspace: Path) -> list[Path]:
    """Return safe workspace-contained PR/MR prompt file paths.

    Checks ``<workspace>/base-pr-prompt.md`` first, then ``<workspace>/pr-prompt.md``,
    then every top-level cloned repository's ``.rootcoz/ROOTCOZ_PR_PROMPT.md``
    using ``_is_contained_file`` so symlinks escaping the workspace are never followed.
    """
    from rootcoz.engine.core import (
        ROOTCOZ_PR_PROMPT_FILENAME,
        _is_contained_dir,
        _is_contained_file,
    )

    if not workspace.exists() or workspace.is_symlink() or not workspace.is_dir():
        return []
    found: list[Path] = []
    for root_name in (WORKSPACE_BASE_PR_PROMPT_FILENAME, WORKSPACE_PR_PROMPT_FILENAME):
        root_file = workspace / root_name
        if _is_contained_file(workspace, root_file):
            found.append(root_file)
    try:
        children = sorted(workspace.iterdir(), key=lambda p: p.name)
    except OSError:
        return found
    for child in children:
        if child.name.startswith(".") or not _is_contained_dir(workspace, child):
            continue
        candidate = child / ".rootcoz" / ROOTCOZ_PR_PROMPT_FILENAME
        if _is_contained_file(workspace, candidate):
            found.append(candidate)
    return found


def _is_gitlab_repo_url(url: str, gitlab_url: str) -> bool:
    """Return True when *url* targets a project on *gitlab_url*."""
    if not url or not gitlab_url:
        return False
    from rootcoz.gitlab import parse_gitlab_repo_url

    try:
        parse_gitlab_repo_url(url, gitlab_url)
        return True
    except ValueError:
        return False


def _is_github_repo_url(url: str) -> bool:
    """Return True when *url* targets a GitHub repository."""
    if not url:
        return False
    from rootcoz.bug_creation import parse_github_repo_url

    try:
        parse_github_repo_url(url)
        return True
    except ValueError:
        return False


def _secret_text(value: Any) -> str:
    """Extract stripped plain text from a ``str`` or Pydantic ``SecretStr``."""
    if value is None:
        return ""
    if hasattr(value, "get_secret_value"):
        value = value.get_secret_value()
    return value.strip() if isinstance(value, str) else ""


def _resolve_readonly_clone_token(
    url: str,
    *,
    github_token: str,
    gitlab_token: str,
    tests_repo_token: str = "",
    settings: Any,
    allow_deployment_fallback: bool = True,
) -> str:
    """Resolve read-only clone credential for *url* without leaking to unknown hosts.

    Returns ``""`` whenever *url* does not match ``github.com`` or
    ``settings.gitlab_url``. When *allow_deployment_fallback* is False (the rule
    for ad-hoc caller-supplied ``extra_repo_urls``), returns
    EXCLUSIVELY the caller's own personal token for that forge.
    """
    if _is_gitlab_repo_url(url, str(getattr(settings, "gitlab_url", "") or "")):
        if allow_deployment_fallback:
            return (
                gitlab_token or _secret_text(getattr(settings, "gitlab_token", None))
            ).strip()
        return gitlab_token.strip()
    if _is_github_repo_url(url):
        if allow_deployment_fallback:
            return (
                github_token
                or tests_repo_token
                or _secret_text(getattr(settings, "github_token", None))
                or _secret_text(getattr(settings, "tests_repo_token", None))
            ).strip()
        return github_token.strip()
    return ""


async def clone_chat_repos(
    workspace: Path,
    request_params: dict[str, Any],
    user_repo_token: str = "",
    on_repo: Callable[[str], None] | None = None,
    *,
    failed: list[str] | None = None,
    extra_repo_urls: Sequence[str] = (),
    user_github_token: str = "",
    user_gitlab_token: str = "",
    gitlab_token: str = "",
    pr_prompt: str | None = None,
) -> bool:
    """Clone repos into the chat workspace.

    Skips repos already present in the workspace.
    Returns True only when a repository was newly cloned.
    ``on_repo`` is called with the clone width, e.g. ``cloning 3 of 17``, as
    clones are admitted and as they end -- with the remaining width, or with ""
    once the batch is done -- so a serial regression is visible in the UI and
    not only in the log.
    ``failed`` collects the names that could not be cloned: a chat still starts
    without them, so the caller is what tells the user they are missing.
    Every clone is a **read**, so it uses the same credentials as analysis: the
    per-repo token on that repo's own URL, and the caller's resolved repo token
    for the tests repo (with cross-forge read-only token resolution for extra
    PR/MR target repos). No host is special-cased -- the write path is what
    guards credentials, not this one.

    Note:
        Repo tokens may be embedded in git remote URLs within the workspace.
        The workspace is in /tmp/ owned by the server process. Tokens are
        cleaned up when repos are deleted via cleanup_chat_repos().
    """
    from rootcoz.config import get_settings, parse_repo_ref
    from rootcoz.engine.core import (
        CloneOutcome,
        RepoTarget,
        _resolve_repo_target,
        prepare_workspace_repos,
        tests_repo_target,
    )
    from rootcoz.models import (
        coerce_stored_additional_repos,
        resolve_stored_fix_target_repos,
        stored_analysis_repos,
    )
    from rootcoz.repository import (
        RepositoryManager,
        clone_failure_reason,
        derive_test_repo_name,
    )
    from rootcoz.url_utils import (
        canonical_repo_url_key,
        mask_url_credentials_in_text,
        strip_nonprintable,
        strip_url_credentials,
    )

    copy_base_pr_prompt_to_workspace(workspace)

    if pr_prompt is not None:
        write_workspace_pr_prompt(workspace, pr_prompt, clear_when_empty=True)
    else:
        stored_pr_prompt = request_params.get("pr_prompt")
        if (
            isinstance(stored_pr_prompt, str)
            and stored_pr_prompt.strip()
            and not (workspace / WORKSPACE_PR_PROMPT_FILENAME).exists()
        ):
            write_workspace_pr_prompt(workspace, stored_pr_prompt)

    settings = get_settings()
    tests_repo_url = request_params.get("tests_repo_url", "")
    raw_additional_repos = stored_analysis_repos(request_params) or []
    # Chat's own labels for a repo it could not even name. Merged into ``failed``
    # below only if the workspace does not hold a repository of that name.
    missing: list[str] = []
    fix_target_repos = resolve_stored_fix_target_repos(
        request_params, settings, failed=missing
    )
    raw_extra_urls = [
        str(u).strip() for u in extra_repo_urls if isinstance(u, str) and u.strip()
    ]

    if (
        not tests_repo_url
        and not raw_additional_repos
        and not fix_target_repos
        and not raw_extra_urls
    ):
        return False

    purge_chat_staging(workspace)

    # The AI reads the working tree, never git history, so history is cost
    # without benefit -- but it is a setting, because a chat that needs `git
    # log` should not need a code change to get it (#547).
    depth = settings.chat_clone_depth
    gitlab_url = str(getattr(settings, "gitlab_url", "") or "")

    # Chat is the only caller that parses a raw ref: the analysis side splits
    # url and ref upstream, so the shared function never sees a ":ref" suffix.
    targets: list[RepoTarget] = []
    # A malformed stored entry is one missing repo, not a failed preparation
    # (#562 Rule 2); its label has to be path-safe and printable.
    additional_repos = coerce_stored_additional_repos(
        raw_additional_repos, failed=missing
    )
    seen_url_keys: set[str] = set()
    used_names: set[str] = set()
    tests_clean_url = ""
    if tests_repo_url:
        try:
            clean_url, ref = parse_repo_ref(str(tests_repo_url))
        except ValueError:
            # A stored URL with a malformed authority (``urlsplit`` rejects it) is
            # one missing repository, not a failed preparation: the additional
            # repositories still clone, and the user is told about this one.
            logger.warning("Chat: unparseable tests repo URL for %s", workspace)
            missing.append("tests-repo")
            clean_url, ref = "", ""
        tests_clean_url = clean_url
        target = tests_repo_target(clean_url, ref, additional_repos, depth=depth)
        if target is not None:
            targets.append(target)
            used_names.add(target.name)
            if key := canonical_repo_url_key(clean_url):
                seen_url_keys.add(key)
    for repo in additional_repos:
        targets.append(
            RepoTarget(
                name=repo.name,
                url=repo.url,
                ref=repo.ref,
                depth=depth,
                token=repo.token,
            )
        )
        used_names.add(repo.name)
        try:
            repo_clean_url, _ = parse_repo_ref(str(repo.url))
        except ValueError:
            repo_clean_url = str(repo.url)
        if key := canonical_repo_url_key(repo_clean_url):
            seen_url_keys.add(key)

    def _allocate_pr_dir_name(base_name: str) -> str:
        candidate = base_name
        suffix = 2
        while candidate in used_names:
            candidate = f"{base_name}-pr" if suffix == 2 else f"{base_name}-pr-{suffix}"
            suffix += 1
        used_names.add(candidate)
        return candidate

    for repo in fix_target_repos:
        try:
            fix_clean_url, parsed_ref = parse_repo_ref(str(repo.url))
        except ValueError:
            fix_clean_url, parsed_ref = str(repo.url), ""
        url_key = canonical_repo_url_key(fix_clean_url)
        if url_key and url_key in seen_url_keys:
            continue
        if url_key:
            seen_url_keys.add(url_key)
        repo_name = _allocate_pr_dir_name(repo.name)
        fix_token = _secret_text(repo.token) or _resolve_readonly_clone_token(
            fix_clean_url,
            github_token=user_github_token,
            gitlab_token=user_gitlab_token or gitlab_token,
            tests_repo_token=user_repo_token,
            settings=settings,
            allow_deployment_fallback=True,
        )
        targets.append(
            RepoTarget(
                name=repo_name,
                url=fix_clean_url,
                ref=repo.ref or parsed_ref,
                depth=depth,
                token=fix_token or None,
                kind="additional_repo",
            )
        )

    for raw_extra in raw_extra_urls:
        try:
            extra_url, extra_ref = parse_repo_ref(raw_extra)
        except ValueError:
            logger.warning("Chat: unparseable extra repo URL for %s", workspace)
            continue
        if not _is_github_repo_url(extra_url) and not _is_gitlab_repo_url(
            extra_url, gitlab_url
        ):
            logger.warning(
                "Chat: skipping extra repo URL on disallowed host for %s",
                workspace,
            )
            continue
        url_key = canonical_repo_url_key(extra_url)
        if not url_key or url_key in seen_url_keys:
            continue
        seen_url_keys.add(url_key)
        clean_for_name = strip_url_credentials(extra_url)
        base_name = derive_test_repo_name(clean_for_name, []) or "pr-repo"
        repo_name = _allocate_pr_dir_name(base_name)
        extra_token = _resolve_readonly_clone_token(
            extra_url,
            github_token=user_github_token,
            gitlab_token=user_gitlab_token,
            settings=settings,
            allow_deployment_fallback=False,
        )
        targets.append(
            RepoTarget(
                name=repo_name,
                url=extra_url,
                ref=extra_ref,
                depth=depth,
                token=extra_token or None,
                kind="additional_repo",
            )
        )

    effective_tests_credential = user_repo_token
    if tests_clean_url and _is_gitlab_repo_url(tests_clean_url, gitlab_url):
        # Never send a GitHub PAT (user_repo_token) to a GitLab host.
        effective_tests_credential = (
            _secret_text(request_params.get("tests_repo_token"))
            or user_gitlab_token.strip()
            or gitlab_token.strip()
            or _secret_text(getattr(settings, "gitlab_token", None))
        )

    def will_clone(target: RepoTarget) -> bool:
        """Whether the shared path will actually start a clone for this target.

        A reused workspace already holds some of them, and ``skip_existing`` --
        or a refused name -- never starts a clone, so neither reaches a start or
        end callback. Counting those would publish ``cloning 1 of 2`` for one.
        """
        try:
            _name, path = _resolve_repo_target(workspace, target.name)
        except ValueError:
            return False
        return not path.exists()

    # Overlapping clones mean the detail has to be republished when one ends:
    # naming only the last-admitted repo kept a finished clone on screen until
    # the whole batch was done, and it made a wide fan-out look serial (#547).
    total = sum(1 for target in targets if will_clone(target))
    in_flight: list[str] = []

    def publish_width() -> None:
        if on_repo:
            on_repo(f"cloning {len(in_flight)} of {total}" if in_flight else "")

    async def started(target: RepoTarget) -> None:
        logger.info(
            "Chat: cloning repo %s into %s", target.name, workspace / target.name
        )
        in_flight.append(target.name)
        publish_width()

    async def finished(
        target: RepoTarget, state: str, error: BaseException | None
    ) -> None:
        in_flight.remove(target.name)
        publish_width()
        # The one shape shared by four callers; the line makes a failed repo visible.
        logger.debug(
            "Chat: repo %s clone ended as %s (%s)",
            target.name,
            state,
            clone_failure_reason(error) if error is not None else "no error",
        )

    outcome = CloneOutcome()
    try:
        outcome = await prepare_workspace_repos(
            RepositoryManager(),
            workspace,
            targets,
            credential=effective_tests_credential,
            skip_existing=True,
            # A cancelled preparation returns at once; the worker keeps its slot
            # until it ends, so nothing is admitted behind it.
            cancellation="abandon",
            on_repo_start=started,
            on_repo_end=finished,
        )
    except Exception as exc:  # noqa: BLE001 - the clone loop must not escape
        logger.warning(
            "Chat: failed to clone repo %s for %s: %s",
            "workspace",
            workspace,
            # Free text (git stderr, possibly several URLs), so the
            # all-occurrence helper — not ``mask_url_value``.
            # shortcut: the free-text regex is lowercase-scheme-only, upgrade if
            # git ever echoes an uppercase scheme.
            mask_url_credentials_in_text(
                strip_nonprintable(f"{type(exc).__name__}: {exc}")
            ),
        )
        missing.append("workspace")

    if failed is not None:
        # ``failed`` is the caller's "not in this workspace" row, so a name the
        # workspace holds -- an additional repo called ``tests-repo``, which the
        # shared naming treats as taken -- must never reach it. Presence, not
        # ``outcome.cloned``: ``skip_existing`` leaves a held repo out of it, and
        # ``clone_into`` stages then renames, so a failed clone leaves no
        # directory to drop a true label.
        failed.extend(
            n for n in (*missing, *outcome.failed) if not (workspace / n).exists()
        )

    # Copy .rootcoz/{agents,skills,extensions}/ to workspace .pi/
    if outcome.cloned:
        from rootcoz.engine.core import copy_rootcoz_pi_resources

        cloned_repos = {
            item.name: item
            for item in workspace.iterdir()
            if item.is_dir() and not item.name.startswith(".") and not item.is_symlink()
        }
        if cloned_repos:
            copy_rootcoz_pi_resources(cloned_repos, workspace)

    return bool(outcome.cloned)


def _bearer_headers(auth_token: str) -> dict[str, str]:
    """Authorization headers for sidecar HTTP custom tools."""
    return {"Authorization": f"Bearer {auth_token}"}


def _tool_get_failure_history(
    *,
    server_url: str,
    auth_headers: dict[str, str],
    description: str,
    query_params: dict[str, str],
    properties: dict[str, dict[str, Any]] | None = None,
    required: list[str] | None = None,
) -> dict[str, Any]:
    """Shared GET /history/test/{test_name} tool definition."""
    props: dict[str, dict[str, Any]] = {
        "test_name": {"type": "string", "description": "Full test name"},
    }
    if properties:
        props.update(properties)
    return {
        "name": "get_failure_history",
        "description": description,
        "parameters": {
            "type": "object",
            "properties": props,
            "required": required or ["test_name"],
        },
        "http": {
            "method": "GET",
            "url": f"{server_url.rstrip('/')}/history/test/{{test_name}}",
            "headers": auth_headers,
            "query_params": query_params,
        },
    }


_CLASSIFICATION_HISTORY_FIELDS_DOC = (
    "Rows include created_by, error_signature (v1), error_signature_v2 "
    "(nullable v2), and is_carried_forward (false = direct human override, "
    "true = carried-forward copy)."
)

_HISTORY_JOB_NAME_DESC = (
    "CI job name (top-level or child job name; required for pass/fail rates)"
)


def _tool_get_classification_history(
    *,
    server_url: str,
    auth_headers: dict[str, str],
    description: str,
    query_params: dict[str, str],
    properties: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Shared GET /history/classifications tool definition."""
    props: dict[str, dict[str, Any]] = {
        "test_name": {"type": "string", "description": "Full test name"},
    }
    if properties:
        props.update(properties)
    return {
        "name": "get_classification_history",
        "description": description,
        "parameters": {
            "type": "object",
            "properties": props,
            "required": ["test_name"],
        },
        "http": {
            "method": "GET",
            "url": f"{server_url.rstrip('/')}/history/classifications",
            "headers": auth_headers,
            "query_params": query_params,
        },
    }


def build_analysis_history_tools(
    *,
    server_url: str,
    auth_token: str,
    job_id: str,
    include_classify: bool = True,
) -> list[dict[str, Any]]:
    """HTTP-backed history tools for analysis sessions.

    Auth stays in tool ``http.headers`` (sidecar executes the request).
    The AI never sees the token and has no bash/curl.
    Reuses shared history GET builders with chat; adds analysis-only tools.
    When ``include_classify`` is False (peer review sessions), only the four
    read-only GET history tools are returned and ``classify_test_pattern`` is
    omitted.
    """
    server_url = server_url.rstrip("/")
    auth_headers = _bearer_headers(auth_token)
    exclude = {"exclude_job_id": job_id}

    tools: list[dict[str, Any]] = [
        _tool_get_failure_history(
            server_url=server_url,
            auth_headers=auth_headers,
            description=(
                "MANDATORY for every failed test before classifying. "
                "Pass/fail history: failure_rate, consecutive_failures, "
                "classifications, comments, recent_runs. "
                "Always pass job_name so passes/failure_rate are computed."
            ),
            query_params={**exclude, "job_name": "{job_name}"},
            properties={
                "job_name": {
                    "type": "string",
                    "description": _HISTORY_JOB_NAME_DESC,
                },
            },
            required=["test_name", "job_name"],
        ),
        {
            "name": "search_error_signature",
            "description": (
                "MANDATORY for every failure group -- one call per group. Find "
                "other tests/jobs sharing this error signature (infrastructure "
                "vs isolated). A failure group can have several hashes: pass "
                "them ALL as one comma-separated 'signature' value rather than "
                "calling this once per hash."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "signature": {
                        "type": "string",
                        "description": (
                            "Error signature hash for this failure group, or "
                            "every hash it has as one comma-separated value"
                        ),
                    },
                },
                "required": ["signature"],
            },
            "http": {
                "method": "GET",
                "url": f"{server_url}/history/search",
                "headers": auth_headers,
                "query_params": {
                    "signature": "{signature}",
                    **exclude,
                },
            },
        },
        _tool_get_classification_history(
            server_url=server_url,
            auth_headers=auth_headers,
            description=(
                "MANDATORY for every failed test. Prior classifications and "
                f"created_by (user vs {AI_SYSTEM_USERNAME}). "
                f"{_CLASSIFICATION_HISTORY_FIELDS_DOC} "
                "Respect a human root-cause override only when its error_signature "
                "or error_signature_v2 (or failure mechanism on legacy rows) "
                "matches the current failure; distinguish direct overrides from "
                "carried-forward copies."
            ),
            query_params={"test_name": "{test_name}"},
        ),
        {
            "name": "get_job_history_stats",
            "description": (
                "MANDATORY once per job. Overall job health stats for pattern context."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "job_name": {
                        "type": "string",
                        "description": _HISTORY_JOB_NAME_DESC,
                    },
                },
                "required": ["job_name"],
            },
            "http": {
                "method": "GET",
                "url": f"{server_url}/history/stats/{{job_name}}",
                "headers": auth_headers,
                "query_params": exclude,
            },
        },
    ]
    if include_classify:
        tools.append(
            {
                "name": "classify_test_pattern",
                "description": (
                    "MANDATORY for every analyzed test, including tests with human "
                    "root-cause classifications. Records pattern only (NEW/REGRESSION/"
                    "FLAKY/INTERMITTENT/KNOWN_BUG/PERSISTENT). source is always ai."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "test_name": {"type": "string"},
                        "classification": {
                            "type": "string",
                            "description": (
                                "Pattern: NEW, REGRESSION, FLAKY, INTERMITTENT, "
                                "KNOWN_BUG, or PERSISTENT"
                            ),
                        },
                        "reason": {
                            "type": "string",
                            "description": "Evidence-backed reason citing history data",
                        },
                        "job_name": {"type": "string"},
                        "references": {
                            "type": "string",
                            "description": (
                                "Jira keys / URLs / evidence ids, or empty string if none"
                            ),
                        },
                    },
                    "required": [
                        "test_name",
                        "classification",
                        "reason",
                        "job_name",
                        "references",
                    ],
                },
                "http": {
                    "method": "POST",
                    "url": f"{server_url}/history/classify",
                    "headers": {**auth_headers, "Content-Type": "application/json"},
                    "body_template": {
                        "test_name": "{test_name}",
                        "classification": "{classification}",
                        "reason": "{reason}",
                        "job_name": "{job_name}",
                        "job_id": job_id,
                        "references": "{references}",
                        "source": "ai",
                    },
                },
            }
        )
    return tools


def analysis_http_tools(
    *,
    server_url: str,
    job_id: str,
    auth_header: str,
    include_classify: bool = True,
) -> list[dict[str, Any]]:
    """Optional authenticated history tools for analysis sessions."""
    tools: list[dict[str, Any]] = []
    if not (server_url and job_id and auth_header):
        return tools
    token = auth_header.removeprefix("Bearer ").strip()
    if token:
        tools.extend(
            build_analysis_history_tools(
                server_url=server_url,
                auth_token=token,
                job_id=job_id,
                include_classify=include_classify,
            )
        )
    return tools


CHAT_TOOL_REJECTED_FIELDS = (
    "attachments",
    "attachment",
    "attach",
    "files",
    "file",
    "file_path",
    "file_paths",
    "attachment_path",
    "attachment_paths",
    "path",
    "paths",
    "data_b64",
)
CHAT_TOOL_REJECTED_TEMPLATE = "|".join(
    f"{{{field}}}" for field in CHAT_TOOL_REJECTED_FIELDS
)
_CHAT_TOOL_ATTACHMENT_NOTE = (
    " File attachments and local file paths are not supported in chat model "
    "tools; direct the user to the report dialog, feedback dialog, or rootcoz "
    "CLI --attach."
)


def _chat_tool_post_headers(auth_headers: dict[str, str]) -> dict[str, str]:
    """Headers sent by sidecar HTTP custom write/propose chat tools."""
    return {
        **auth_headers,
        "Content-Type": "application/json",
        "X-RootCoz-Chat-Tool": "1",
        "X-RootCoz-Chat-Tool-Rejected": CHAT_TOOL_REJECTED_TEMPLATE,
    }


def _tracker_issue_tools(
    *,
    server_url: str,
    auth_headers: dict[str, str],
    targets: tuple[str, ...],
    issue_repos: tuple[str, ...] = (),
    gitlab_issue_repos: tuple[str, ...] = (),
    job_id: str = "",
    conversation: str = "",
) -> list[dict[str, Any]]:
    """The tracker tools chat may call, as the two steps the server enforces.

    ``propose_tracker_issue`` stores the draft the user is asked to approve and
    returns a confirmation code; ``create_<target>_issue`` files it, and needs
    that id and code — plus a reply from the USER carrying the code, which the
    server looks for in this conversation and the model cannot write. Both post
    to the server, which files under the caller's OWN saved credential.
    ``targets`` names only the trackers the server enables, can file in, *and*
    the user's account holds a token for; empty means no tool is advertised.

    ``issue_repos`` and ``gitlab_issue_repos`` are the repos this session may
    file a GitHub or GitLab issue in and ``job_id`` is the run they belong to —
    all empty for an admin chat, whose repo choice the server does not cap.
    ``conversation`` is hardcoded into the proposal so the draft belongs to
    THIS chat: the one the user replies in.
    """
    if not targets:
        return []
    has_github = "github" in targets
    has_gitlab = "gitlab" in targets
    has_repo_target = has_github or has_gitlab
    repo_body = {"repo": "{repo}"} if has_repo_target else {}
    propose_repo_properties = (
        {
            "repo": _issue_repo_param(
                issue_repos,
                gitlab_issue_repos=gitlab_issue_repos,
                has_github=has_github,
                has_gitlab=has_gitlab,
            )
        }
        if has_repo_target
        else {}
    )
    # The run a job chat belongs to, hardcoded so the model cannot name another
    # one: the draft binds it and a create naming a different run is refused.
    job_body = {"job_id": job_id} if job_id else {}
    # The chat this draft belongs to, also hardcoded: a draft proposed in a chat
    # is only redeemable after a user message in it carries the code.
    conversation_body = {"conversation": conversation} if conversation else {}
    post_headers = _chat_tool_post_headers(auth_headers)
    tools: list[dict[str, Any]] = [
        {
            "name": "propose_tracker_issue",
            "description": (
                "Step 1 of filing an issue. Draft the title and body for the "
                "issue the user asked about and call this first: it files "
                "nothing, and returns a confirmation_id, a confirmation_code "
                "and a preview naming the tracker, the destination, the exact "
                "title and body, and that code. The server also posts that "
                "preview to this chat itself, so the user sees it even if your "
                "own summary is incomplete: tell them it is below and ask "
                "them to click Approve below (or reply in this chat with the "
                "confirmation code). Nothing is filed until they do, and only "
                "they can confirm it. Call this again for any edit — an id "
                "and code authorise one specific draft." + _CHAT_TOOL_ATTACHMENT_NOTE
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": list(targets),
                        "description": "Which tracker to draft the issue for",
                    },
                    "title": {"type": "string", "description": "Issue title"},
                    "body": {
                        "type": "string",
                        "description": (
                            "Issue description summarising the failure and "
                            "context the user asked about"
                        ),
                    },
                    **propose_repo_properties,
                },
                "required": ["target", "title", "body"],
            },
            "http": {
                "method": "POST",
                "url": f"{server_url}/api/chat-issue/propose",
                "headers": post_headers,
                "body_template": {
                    "target": "{target}",
                    "title": "{title}",
                    "body": "{body}",
                    **repo_body,
                    **job_body,
                    **conversation_body,
                },
            },
        }
    ]
    for target in targets:
        kind = _TRACKER_DISPLAY_NAMES.get(target, "Jira")
        is_repo_target = target in {"github", "gitlab"}
        target_repos = issue_repos if target == "github" else gitlab_issue_repos
        if not is_repo_target:
            repo_rule = (
                "You do not choose the Jira project: the server files it in the "
                "configured one. "
            )
            target_repo_properties: dict[str, Any] = {}
        elif target_repos:
            repo_rule = (
                "You may only name this run's test repo or one of its "
                "additional repos as repo; leave it empty for the default repo. "
                if target == "gitlab"
                else "You may only name this run's test repo or one of its "
                "additional repos as repo; leave it empty for the test repo. "
            )
            target_repo_properties = {
                "repo": _issue_repo_param(
                    issue_repos if target == "github" else (),
                    gitlab_issue_repos=gitlab_issue_repos if target == "gitlab" else (),
                    has_github=(target == "github"),
                    has_gitlab=(target == "gitlab"),
                )
            }
        else:
            repo_rule = (
                f"You may name any {kind} repository as repo; leave it empty for "
                "the server's configured test repo. "
            )
            target_repo_properties = {
                "repo": _issue_repo_param(
                    (),
                    gitlab_issue_repos=(),
                    has_github=(target == "github"),
                    has_gitlab=(target == "gitlab"),
                )
            }
        tools.append(
            {
                "name": f"create_{target}_issue",
                "description": (
                    f"Step 2 of filing a {kind} issue: file the draft the user "
                    "confirmed. Call this ONLY after the user has clicked "
                    "Approve below the preview (or replied in this chat with "
                    "the confirmation code), and pass that confirmation_id and "
                    "confirmation_code with the same title and body. A create "
                    "nobody confirmed fails and "
                    "files nothing — the code has to come from the user, so you "
                    "cannot confirm your own draft. The id and code are "
                    "single-use and expire, so propose again for any change. "
                    f"{repo_rule}"
                    "Returns the created issue URL and number/key; a refusal "
                    "must be relayed to the user verbatim." + _CHAT_TOOL_ATTACHMENT_NOTE
                ),
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "title": {
                            "type": "string",
                            "description": "Issue title, as proposed",
                        },
                        "body": {
                            "type": "string",
                            "description": ("Issue description, exactly as proposed"),
                        },
                        "confirmation_id": {
                            "type": "string",
                            "description": (
                                "The confirmation_id propose_tracker_issue "
                                "returned for this exact title and body"
                            ),
                        },
                        "confirmation_code": {
                            "type": "string",
                            "description": (
                                "The code the preview showed, as the user "
                                "replied with it"
                            ),
                        },
                        **target_repo_properties,
                    },
                    "required": [
                        "title",
                        "body",
                        "confirmation_id",
                        "confirmation_code",
                    ],
                },
                "http": {
                    "method": "POST",
                    "url": f"{server_url}/api/chat-issue",
                    "headers": post_headers,
                    "body_template": {
                        "target": target,
                        "title": "{title}",
                        "body": "{body}",
                        "confirmation_id": "{confirmation_id}",
                        "confirmation_code": "{confirmation_code}",
                        **(repo_body if is_repo_target else {}),
                        # The run that bounds the repo choice, empty for admin chat.
                        **(job_body if is_repo_target else {}),
                    },
                },
            }
        )
    return tools


def _pr_tools(
    *,
    server_url: str,
    auth_headers: dict[str, str],
    pr_targets: tuple[str, ...],
    pr_repos: tuple[str, ...] = (),
    job_id: str = "",
    conversation: str = "",
) -> list[dict[str, Any]]:
    """The two HTTP tools chat may call for PR/MR creation (propose + create).

    Returns ``[]`` when ``pr_targets`` is empty. Emits only ``propose_pr`` and
    ``create_pr`` — all git operations happen server-side under the caller's
    own personal forge token after explicit user confirmation in this chat.
    """
    if not pr_targets:
        return []
    job_body = {"job_id": job_id} if job_id else {}
    conversation_body = {"conversation": conversation} if conversation else {}
    post_headers = _chat_tool_post_headers(auth_headers)
    if pr_repos:
        repo_desc = (
            "Target repository slug ('owner/name' for GitHub or 'group/project' "
            f"for GitLab). Allowed fix_target_repos for this chat: {', '.join(pr_repos)}. "
            "PRs/MRs to any other repository are blocked by the server. "
            "Leave empty to use the default target repository."
        )
    else:
        repo_desc = (
            "Target repository slug ('owner/name' for GitHub or 'group/project' "
            "for GitLab). Leave empty to use the default target repository."
        )
    return [
        {
            "name": "propose_pr",
            "description": (
                "Step 1 of opening a GitHub PR or GitLab MR. Prepares a read-only "
                "unified diff, branch/fork plan, and duplicate check without pushing "
                "or opening anything. Returns confirmation_id, confirmation_code, and "
                "a preview; the server also posts that preview to this chat. Tell "
                "the user the preview is below and wait for them to click Approve "
                "below (or reply in this chat with the confirmation code). Call "
                "again for any edit." + _CHAT_TOOL_ATTACHMENT_NOTE
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": list(pr_targets),
                        "description": "Forge to open the PR/MR on ('github' or 'gitlab')",
                    },
                    "repo": {"type": "string", "description": repo_desc},
                    "base_branch": {
                        "type": "string",
                        "description": "Target base branch (optional; defaults to repository default branch)",
                    },
                    "head_branch": {
                        "type": "string",
                        "description": "New feature/fix branch name to create for the PR/MR",
                    },
                    "title": {"type": "string", "description": "PR/MR title"},
                    "body": {
                        "type": "string",
                        "description": "PR/MR description explaining the fix and context",
                    },
                    "commit_message": {
                        "type": "string",
                        "description": "Commit message (optional; defaults to title)",
                    },
                    "draft": {
                        "type": "boolean",
                        "default": True,
                        "description": "Open as a draft PR/MR (default true)",
                    },
                    "use_fork": {
                        "type": "boolean",
                        "default": False,
                        "description": "Push branch to caller's fork instead of upstream (default false)",
                    },
                    "changes": {
                        "type": "string",
                        "description": (
                            'JSON-encoded non-empty array of file change objects. Each item must have "path" (repo-relative) and "action" ("modify", "create", or "delete"). For "modify", include "hunks": [{"old_text": "...", "new_text": "..."}]. For "create", include "content": "...". Example: [{"path": "tests/foo.py", "action": "modify", "hunks": [{"old_text": "def test_x():", "new_text": "@pytest.mark.jira(\\"CNV-123\\", run=False)\\ndef test_x():"}]}]'
                        ),
                    },
                },
                "required": ["target", "head_branch", "title", "body", "changes"],
            },
            "http": {
                "method": "POST",
                "url": f"{server_url}/api/chat-pr/propose",
                "headers": post_headers,
                "body_template": {
                    "target": "{target}",
                    "repo": "{repo}",
                    "base_branch": "{base_branch}",
                    "head_branch": "{head_branch}",
                    "title": "{title}",
                    "body": "{body}",
                    "commit_message": "{commit_message}",
                    "draft": "{draft}",
                    "use_fork": "{use_fork}",
                    "changes": "{changes}",
                    **job_body,
                    **conversation_body,
                },
            },
        },
        {
            "name": "create_pr",
            "description": (
                "Step 2 of opening a GitHub PR or GitLab MR: commit the approved "
                "changes to a branch and open the PR/MR. Call ONLY after the user "
                "has clicked Approve below the propose_pr preview (or replied in "
                "this chat with the confirmation code), passing the exact "
                "confirmation_id, confirmation_code, target, repo, head_branch, "
                "title, and body unchanged. Never claim a PR/MR exists before this "
                "succeeds; relay any refusal verbatim." + _CHAT_TOOL_ATTACHMENT_NOTE
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "target": {
                        "type": "string",
                        "enum": list(pr_targets),
                        "description": "Forge, as proposed ('github' or 'gitlab')",
                    },
                    "repo": {"type": "string", "description": repo_desc},
                    "head_branch": {
                        "type": "string",
                        "description": "Branch name, exactly as proposed",
                    },
                    "title": {
                        "type": "string",
                        "description": "PR/MR title, exactly as proposed",
                    },
                    "body": {
                        "type": "string",
                        "description": "PR/MR description, exactly as proposed",
                    },
                    "confirmation_id": {
                        "type": "string",
                        "description": "The confirmation_id returned by propose_pr",
                    },
                    "confirmation_code": {
                        "type": "string",
                        "description": "The confirmation code the user replied with",
                    },
                },
                "required": [
                    "target",
                    "head_branch",
                    "title",
                    "body",
                    "confirmation_id",
                    "confirmation_code",
                ],
            },
            "http": {
                "method": "POST",
                "url": f"{server_url}/api/chat-pr",
                "headers": post_headers,
                "body_template": {
                    "target": "{target}",
                    "repo": "{repo}",
                    "head_branch": "{head_branch}",
                    "title": "{title}",
                    "body": "{body}",
                    "confirmation_id": "{confirmation_id}",
                    "confirmation_code": "{confirmation_code}",
                    **job_body,
                },
            },
        },
    ]


def build_chat_custom_tools(
    *,
    server_url: str,
    auth_token: str,
    job_id: str,
    jira_cloud_url: str = "",
    jira_server_url: str = "",
    jira_email: str = "",
    jira_token: str = "",
    github_token: str = "",
    github_repo: str = "",
    jira_connection: JiraConnection | None = None,
    tracker_targets: tuple[str, ...] = (),
    issue_repos: tuple[str, ...] = (),
    gitlab_issue_repos: tuple[str, ...] = (),
    pr_targets: tuple[str, ...] = (),
    pr_repos: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Build HTTP-backed custom tools for a chat session.

    Returns tool definitions with 'http' configs that the sidecar
    executes directly — no bash, no scripts on disk.

    ``jira_connection`` overrides the raw Jira params when provided —
    the async caller resolves and completes it (service account mode
    needs an async cloud ID lookup that cannot happen here).
    """
    tools: list[dict[str, Any]] = []
    server_url = server_url.rstrip("/")
    auth_headers = _bearer_headers(auth_token)

    tools.append(
        {
            "name": "get_job_result",
            "description": "Get the full analysis result for this job including all failures, classifications, and AI analysis",
            "parameters": {"type": "object", "properties": {}},
            "http": {
                "method": "GET",
                "url": f"{server_url}/results/{job_id}",
                "headers": auth_headers,
            },
        }
    )

    tools.append(
        {
            "name": "get_job_comments",
            "description": "Get user comments and discussion on this job",
            "parameters": {"type": "object", "properties": {}},
            "http": {
                "method": "GET",
                "url": f"{server_url}/results/{job_id}/comments",
                "headers": auth_headers,
            },
        }
    )

    tools.append(
        {
            "name": "get_job_tests",
            "description": (
                "Get paginated test entries (passed, skipped, failed) for this job. "
                "Use status filter to get specific outcomes. Returns entries with "
                "test_name, duration, status."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "Filter by status: passed, skipped, or failed",
                    },
                    "offset": {
                        "type": "string",
                        "description": "Pagination offset (default 0)",
                        "default": "0",
                    },
                    "limit": {
                        "type": "string",
                        "description": "Page size (default 50, max 200)",
                        "default": "50",
                    },
                },
            },
            "http": {
                "method": "GET",
                "url": f"{server_url}/api/results/{job_id}/tests",
                "headers": auth_headers,
                "query": {
                    "status": "{status}",
                    "offset": "{offset}",
                    "limit": "{limit}",
                },
            },
        }
    )

    tools.append(
        _tool_get_failure_history(
            server_url=server_url,
            auth_headers=auth_headers,
            description=(
                "Get pass/fail history for a specific test — total runs, "
                "failure rate, classifications, recent occurrences. "
                "Always pass job_name so passes/failure_rate are computed."
            ),
            query_params={"job_name": "{job_name}"},
            properties={
                "job_name": {
                    "type": "string",
                    "description": _HISTORY_JOB_NAME_DESC,
                },
            },
            required=["test_name", "job_name"],
        )
    )

    tools.append(
        _tool_get_classification_history(
            server_url=server_url,
            auth_headers=auth_headers,
            description=(
                "Get classification history for a test — who changed it, "
                "when, from what to what. "
                f"{_CLASSIFICATION_HISTORY_FIELDS_DOC} "
                "Use error_signature / error_signature_v2 to match overrides "
                "against failure signatures."
            ),
            # test_name is required; omit optional {job_id} placeholder.
            query_params={"test_name": "{test_name}"},
        )
    )

    jira_conn = jira_connection
    if jira_conn is None and (jira_token or jira_email):
        # Fallback ONLY for an absent selection (jira_connection=None): a
        # selected-but-failed connection arrives as a mode-"none"
        # JiraConnection sentinel (never None), which blocks this fallback
        # so chat never silently switches to the user's OTHER stored
        # credential (e.g. basic after the selected OAuth failed).
        #
        # Prefix detection wins over field placement: an ATOA secret or
        # ATST scoped token in the regular field routes to its method so
        # validation and actual use agree — but this sync fallback cannot
        # mint an access token (async), and it has no cloud ID to build
        # the gateway URL, so such connections stay unusable here; async
        # callers pass a completed connection via jira_connection.
        kind = classify_jira_secret(jira_token)
        sa_fallback = jira_token if kind == "oauth" else ""
        atst_fallback = jira_token if kind == "atst" else ""
        jira_conn = resolve_jira_connection_from_params(
            jira_cloud_url=jira_cloud_url,
            jira_server_url=jira_server_url,
            jira_email=jira_email,
            jira_token="" if sa_fallback or atst_fallback else jira_token,
            jira_oauth_client_secret=sa_fallback,
            jira_atst_token=atst_fallback,
        )
    if jira_conn and jira_conn.api_base and jira_conn.mode != "none":
        # Basic auth (cloud) must be embedded as a header — tool HTTP
        # configs cannot carry httpx auth objects.
        if jira_conn.auth:
            encoded = base64.b64encode(":".join(jira_conn.auth).encode()).decode()
            jira_auth: dict[str, str] = {"Authorization": f"Basic {encoded}"}
        else:
            jira_auth = dict(jira_conn.headers)

        # REST version comes from the connection itself (single source of
        # truth): SA/cloud carry v3 paths, Server/DC carries v2 — the v2
        # search endpoint also needs an explicit fields param.
        is_v2_search = jira_conn.search_path == "/rest/api/2/search"

        search_url = f"{jira_conn.api_base}{jira_conn.search_path}"
        issue_url = f"{jira_conn.api_base}{jira_conn.api_path}/issue/{{issue_key}}"
        search_params: dict[str, str] = {
            "jql": 'summary ~ "{query}" ORDER BY updated DESC',
            "maxResults": "{limit}",
        }
        if is_v2_search:
            search_params["fields"] = "summary,status,assignee,created,updated"

        tools.append(
            {
                "name": "search_jira",
                "description": "Search Jira for issues matching keywords.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search keywords"},
                        "limit": {
                            "type": "string",
                            "description": "Max results (default 10)",
                            "default": "10",
                        },
                    },
                    "required": ["query"],
                },
                "http": {
                    "method": "GET",
                    "url": search_url,
                    "headers": {**jira_auth, "Accept": "application/json"},
                    "query_params": search_params,
                },
            }
        )

        tools.append(
            {
                "name": "get_jira_issue",
                "description": "Get full details of a specific Jira issue by key (e.g., PROJ-123)",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "issue_key": {
                            "type": "string",
                            "description": "Jira issue key",
                        },
                    },
                    "required": ["issue_key"],
                },
                "http": {
                    "method": "GET",
                    "url": issue_url,
                    "headers": {**jira_auth, "Accept": "application/json"},
                },
            }
        )

    if github_token and github_repo:
        gh_headers = {
            "Authorization": f"Bearer {github_token}",
            "Accept": "application/vnd.github+json",
        }

        tools.append(
            {
                "name": "search_github_issues",
                "description": "Search GitHub issues and PRs in the test repository",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Search keywords"},
                        "limit": {
                            "type": "string",
                            "description": "Max results (default 10)",
                            "default": "10",
                        },
                    },
                    "required": ["query"],
                },
                "http": {
                    "method": "GET",
                    "url": "https://api.github.com/search/issues",
                    "headers": gh_headers,
                    "query_params": {
                        "q": "{query} repo:" + github_repo,
                        "per_page": "{limit}",
                    },
                },
            }
        )

        tools.append(
            {
                "name": "get_github_issue",
                "description": "Get full details of a GitHub issue or PR by number",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "number": {
                            "type": "string",
                            "description": "Issue or PR number",
                        },
                    },
                    "required": ["number"],
                },
                "http": {
                    "method": "GET",
                    "url": f"https://api.github.com/repos/{github_repo}/issues/{{number}}",
                    "headers": gh_headers,
                },
            }
        )

    tools.extend(
        _tracker_issue_tools(
            server_url=server_url,
            auth_headers=auth_headers,
            targets=tracker_targets,
            issue_repos=issue_repos,
            gitlab_issue_repos=gitlab_issue_repos,
            job_id=job_id,
            # This chat: the user's reply with the code has to land here.
            conversation=job_id,
        )
    )
    tools.extend(
        _pr_tools(
            server_url=server_url,
            auth_headers=auth_headers,
            pr_targets=pr_targets,
            pr_repos=pr_repos,
            job_id=job_id,
            conversation=job_id,
        )
    )

    return tools


_REPORT_FILTER_PARAMS = {
    "team": {"type": "string", "description": "Filter by team"},
    "tier": {"type": "string", "description": "Filter by tier"},
    "version": {"type": "string", "description": "Filter by version"},
    "from": {"type": "string", "description": "From date (YYYY-MM-DD)"},
    "to": {"type": "string", "description": "To date (YYYY-MM-DD)"},
    "status": {
        "type": "string",
        "description": "Filter by status (comma-separated)",
    },
    "tags": {
        "type": "string",
        "description": "Filter by tags (comma-separated)",
    },
    "limit": {
        "type": "integer",
        "description": "Max detail rows to return (1-1000). Omit for all rows.",
        "minimum": 1,
        "maximum": 1000,
    },
    "offset": {
        "type": "integer",
        "description": "Skip N detail rows (>= 0)",
        "minimum": 0,
    },
}


def build_admin_custom_tools(
    *,
    server_url: str,
    auth_token: str,
    tracker_targets: tuple[str, ...] = (),
    conversation: str = "",
) -> list[dict[str, Any]]:
    """Build HTTP-backed custom tools for admin chat.

    ``conversation`` is the admin chat's own conversation id, passed to the
    issue tools: a draft proposed there is only redeemable after the admin
    replied in that chat with its code.
    """
    auth_headers = {"Authorization": f"Bearer {auth_token}"}

    tools: list[dict[str, Any]] = [
        {
            "name": "db_schema",
            "description": (
                "Get the database schema — all tables with columns, types, "
                "and row counts. Run this first to understand the data structure."
            ),
            "parameters": {"type": "object", "properties": {}},
            "http": {
                "method": "GET",
                "url": f"{server_url}/api/admin/db/schema",
                "headers": auth_headers,
            },
        },
        {
            "name": "db_query",
            "description": (
                "Execute a read-only SQL query against the database. "
                "Use this to answer analytics questions. Write SELECT queries."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {
                        "type": "string",
                        "description": "SQL SELECT query to execute",
                    },
                },
                "required": ["sql"],
            },
            "http": {
                "method": "POST",
                "url": f"{server_url}/api/admin/db/query",
                "headers": {**auth_headers, "Content-Type": "application/json"},
                "body_template": {"sql": "{sql}"},
            },
        },
        {
            "name": "get_report_totals",
            "description": (
                "Get aggregate analytics: total jobs analyzed, total failures, "
                "total reviewed. Filter by team, tier, version, date range, "
                "status, tags."
            ),
            "parameters": {
                "type": "object",
                "properties": {**_REPORT_FILTER_PARAMS},
            },
            "http": {
                "method": "GET",
                "url": f"{server_url}/api/reports/totals",
                "headers": auth_headers,
                "query_params": True,
            },
        },
        {
            "name": "get_classification_overrides",
            "description": (
                "Get classification overrides — where users changed the AI's "
                "classification. Grouped by from→to transition. Includes legacy "
                "AI accuracy plus analyzed human-only and error-group accuracy "
                "breakdown fields: human_reviewed, auto_reviewed (rootcoz-ai, "
                "excluded from accuracy), human_ai_accuracy_pct (root-cause "
                "classification accuracy excluding auto-reviews, submitted runs, "
                "and pattern-only overrides), reviewed_groups, overridden_groups, "
                "and group_accuracy_pct (deduplicated per job and error signature)."
            ),
            "parameters": {
                "type": "object",
                "properties": {**_REPORT_FILTER_PARAMS},
            },
            "http": {
                "method": "GET",
                "url": f"{server_url}/api/reports/classification-overrides",
                "headers": auth_headers,
                "query_params": True,
            },
        },
        {
            "name": "get_issues_created",
            "description": (
                "Get GitHub issues and Jira tickets created from RootCoz "
                "analyses. Separate GitHub and Jira totals."
            ),
            "parameters": {
                "type": "object",
                "properties": {**_REPORT_FILTER_PARAMS},
            },
            "http": {
                "method": "GET",
                "url": f"{server_url}/api/reports/issues-created",
                "headers": auth_headers,
                "query_params": True,
            },
        },
        {
            "name": "save_report",
            "description": (
                "Save a generated HTML report as a downloadable file. "
                "Use this after generating a self-contained HTML report. "
                "Returns a download URL that you should share with the user."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "html_content": {
                        "type": "string",
                        "description": "Complete self-contained HTML with inline CSS",
                    },
                    "filename": {
                        "type": "string",
                        "description": (
                            "Descriptive filename, e.g. failure-report-2026-06-14.html"
                        ),
                    },
                },
                "required": ["html_content", "filename"],
            },
            "http": {
                "method": "POST",
                "url": f"{server_url}/api/admin-chat/artifacts",
                "headers": {**auth_headers, "Content-Type": "application/json"},
                "body_template": {
                    "html_content": "{html_content}",
                    "filename": "{filename}",
                },
            },
        },
    ]
    tools.extend(
        _tracker_issue_tools(
            server_url=server_url,
            auth_headers=auth_headers,
            targets=tracker_targets,
            conversation=conversation,
        )
    )
    return tools


def _unlink_counted(path: Path) -> DeleteResult:
    """Unlink ``path`` and report what that freed; an entry already gone frees nothing.

    ``delete_tree`` on a single path, so a refusal (EPERM, EBUSY) is counted in
    ``failed`` with its errno instead of raising: a raise here aborted the rest of
    the workspace cleanup, leaving the paths behind this one untried.
    """
    return delete_tree(path)


def _safe_remove_symlink(link: Path) -> DeleteResult:
    """Remove a symlink and its target directory if safe.

    Only deletes the target when it resolves to a path under the process
    temp root (``tempfile.gettempdir()``, honors ``TMPDIR``) to prevent
    accidental deletion of system directories if the symlink was manipulated.
    The link itself is counted too: it is an entry this call really removed.
    """
    target = link.resolve()
    removed = _unlink_counted(link)
    if target.exists() and target.is_dir():
        tmp_root = _tmp_root()
        if target.is_relative_to(tmp_root):
            return removed.plus(delete_tree(target))
        logger.warning(
            "Chat cleanup: refusing to delete symlink target outside %s: %s",
            tmp_root,
            target,
        )
    return removed


def cleanup_chat_repos(job_id: str, username: str = "") -> DeleteResult | _Abandoned:
    """Delete cloned repos, graphs and symlinked artifact targets from a workspace.

    A reaper step, never inline. The workspace itself (sessions included) is the
    whole-tree ``delete_tree`` step the caller queues right after this one;
    :data:`ABANDON` stops that step when a live graph builder owns the tree.
    """
    workspace = get_chat_workspace(job_id, username)
    from rootcoz.engine.graft import reap_graph
    from rootcoz.engine.graft_http import unregister_workspace

    unregister_workspace(workspace)
    graph = reap_graph(job_id, workspace)
    if isinstance(graph, _Abandoned):
        return ABANDON
    total = graph
    if not workspace.exists():
        return total

    # Delete everything except hidden dirs (which contain session data). The
    # staging tree is not session data: a cleared chat drops its clones, and a
    # hard-killed clone's residue can still hold a token in .git/config.
    staging = workspace / ".staging"
    if staging.is_symlink():
        total = total.plus(_safe_remove_symlink(staging))
    elif staging.exists():
        total = total.plus(delete_tree(staging))
    for item in workspace.iterdir():
        if item.name.startswith("."):
            continue  # Keep hidden dirs (session data)
        if item.is_symlink():
            total = total.plus(_safe_remove_symlink(item))
        elif item.is_dir():
            total = total.plus(delete_tree(item))
        else:
            total = total.plus(_unlink_counted(item))

    logger.info(f"Cleaned up chat repos for job {job_id}")
    return total


def _chat_lock_targets(workspace: Path) -> list[Path]:
    """Job workspace plus nested per-user dirs that may hold workspace locks."""
    targets: list[Path] = []
    if workspace.exists() and workspace.is_dir():
        for child in workspace.iterdir():
            if child.is_dir() and not child.is_symlink():
                targets.append(child)
    targets.append(workspace)
    return list(dict.fromkeys(targets))


def cleanup_chat_workspace(
    job_id: str, username: str = ""
) -> DeleteResult | _Abandoned:
    """Delete the entire chat workspace including sessions.

    :data:`ABANDON` means a live graph builder still owns the tree, so the
    caller's whole-tree delete is skipped and the next create's recovery picks it
    up.
    """
    workspace = get_chat_workspace(job_id, username)
    if workspace.is_symlink():
        # A workspace path is never a link (``get_chat_workspace`` is a join, and
        # the creator makes a real dir). One planted between the caller's check
        # and this walk would make the ``iterdir`` below delete a *live*
        # workspace's contents through it, so refuse and let the caller's
        # ``delete_tree`` unlink the link itself.
        # shortcut: the lstat and the walk are not one atomic step — race-free
        # only needs a dir_fd walk, upgrade if the temp root gains a second writer.
        logger.warning(
            f"Chat cleanup: refusing to delete symlinked workspace {workspace}"
        )
        return DeleteResult(0, 0)
    targets = _chat_lock_targets(workspace)
    from rootcoz.engine.graft import reap_graph
    from rootcoz.engine.graft_http import unregister_workspace

    unregister_workspace(workspace)
    graph = reap_graph(job_id, workspace)
    if isinstance(graph, _Abandoned):
        return ABANDON
    total = graph
    # Hold each workspace lock for the delete so an in-flight builder or
    # cleanup on a nested user dir cannot race workspace removal.
    with ExitStack() as stack:
        for target in sorted(targets, key=lambda p: str(p)):
            stack.enter_context(workspace_lock(target))
        if workspace.exists():
            # Resolve symlinks before removing workspace tree — symlinked
            # artifact dirs live outside the workspace and are not reached by
            # the tree walk (which unlinks the symlink, not its target).
            for item in workspace.iterdir():
                if item.is_symlink():
                    total = total.plus(_safe_remove_symlink(item))
            total = total.plus(delete_tree(workspace))
    logger.info(f"Deleted chat workspace for job {job_id}")
    return total


# -- Shared prompt building helpers --


def _build_tools_section(custom_tools: list[dict[str, Any]]) -> str:
    """Build tools section from custom tool definitions."""
    if not custom_tools:
        return "(No tools available)"
    lines = []
    for tool in custom_tools:
        lines.append(f"- `{tool['name']}` — {tool['description']}")
    return "\n".join(lines)


def _build_unavailable_section(custom_tools: list[dict[str, Any]]) -> str:
    """Build notice about unavailable tools (Jira/GitHub search not registered).

    A search tool is absent for two different reasons — this account has not
    saved the credential, or the deployment/run cannot use one — and this
    function only sees the tool list, so each sentence names BOTH actors and
    the order they try. It must never send a user to a page that cannot fix a
    server-side cause (issue #536).
    """
    tool_names = {t["name"] for t in custom_tools}
    jira_configured = "search_jira" in tool_names
    github_configured = "search_github_issues" in tool_names

    lines = []
    if not jira_configured:
        lines.append(
            "- **Jira search** is not available in this session. If the user asks "
            "about Jira tickets, tell them: "
            '"Jira search is not available in this session. It needs a Jira '
            "credential saved in Profile Settings and a Jira configuration on the "
            "server — if saving your credential does not enable it, an "
            'administrator has to configure Jira in Server Settings."'
        )
    if not github_configured:
        lines.append(
            "- **GitHub search** is not available in this session. If the user asks "
            "about GitHub issues or PRs, tell them: "
            '"GitHub search is not available in this session. It needs a GitHub '
            "token saved in Profile Settings and a repository to search; if saving "
            "the token does not enable it, either this run names no GitHub "
            "repository — then a different run can be analysed — or an "
            'administrator has to configure GitHub on the server."'
        )

    if not lines:
        return ""
    return "\n\n## Unavailable Tools\n" + "\n".join(lines)


def build_welcome_message(
    *,
    job_name: str,
    build_number: int | str,
    repos_available: bool = False,
    ci_build_data_available: bool = False,
    jira_available: bool = False,
    github_available: bool = False,
) -> str:
    """Build a dynamic welcome message listing available resources."""
    resources = [
        "📊 Job analysis results (failures, classifications, AI analysis)",
        "💬 Job comments and discussion",
    ]
    if repos_available:
        resources.append("📁 Test repository and source code")
    if ci_build_data_available:
        resources.append("🔧 Build artifacts (logs, test output, cluster data)")
        resources.append("🖥️ CI console output")
        resources.append("⚙️ Build metadata (status, params, timing)")
    resources.append("🔍 Failure history — check if this test failed before")
    resources.append("📋 Classification history — see who changed classifications")
    if jira_available:
        resources.append("🐛 Jira issue search")
    if github_available:
        resources.append("🐙 GitHub issues search")

    return (
        f"👋 Welcome! I'm here to help you understand and discuss the analysis results "
        f"for **{job_name} #{build_number}**.\n\n"
        f"**Resources available in this chat:**\n"
        + "\n".join(f"- {r}" for r in resources)
        + "\n\nAsk me anything about this analysis!"
    )


_COMMON_RULES = """- Do NOT modify any data — read-only. The only exceptions are tracker issue tools (`propose_tracker_issue` plus `create_github_issue` / `create_gitlab_issue` / `create_jira_issue`) and PR/MR tools (`propose_pr` plus `create_pr`) when present in your tool list, and only once the user has approved the draft you proposed
- Do NOT run arbitrary curl commands — use the provided tools"""

#: Where a user adds a tracker token. Only the prompt reason below reads it —
#: the sentence the server posts itself is
#: :func:`~rootcoz.error_messages.unavailable_sentence`'s, which owns the page a
#: user is sent to; this one only instructs the model.
_TRACKER_TOKEN_FIX = "Profile Settings → add the {kind} token."

#: What to tell the user for each reason a tracker or PR/MR tool is missing.
#: `{kind}` is the tracker/forge name and `{action}`/`{verb}`/`{noun}` distinguish
#: issue filing from PR/MR creation so both rule sections stay in sync.
_TRACKER_UNAVAILABLE_REASONS = {
    "server_disabled": (
        "{action} is disabled on this server, so no token can enable it — "
        "an administrator has to {disabled_fix}"
    ),
    "no_repository": (
        "this server has no TESTS_REPO_URL configured, so there is no "
        "repository to {verb} in — an administrator has to set it, and a token "
        "will not help"
    ),
    "no_run_repository": (
        "this run has no {kind} test repository and no additional repo, and a "
        "job chat {verb_3p} only into this run's repos — the fix is a run that names "
        "one, not a token or a server setting"
    ),
    "no_fix_target_repo": (
        "no {kind} repository is configured in `fix_target_repos` for this run, "
        "and PRs/MRs can only target repositories in `fix_target_repos` — "
        "an administrator has to add a {kind} repository to `fix_target_repos` "
        "(or enable `fix_target_include_analysis_repos`), and a token will not help"
    ),
    "no_token": (
        "this account has no {kind} token saved. Tell the user the fix: "
        + _TRACKER_TOKEN_FIX
    ),
    "no_token_no_profile": (
        "this account has no {kind} token saved and no profile to store one in, "
        "so it cannot save a token at all. Tell the user the fix in these words: "
        + tracker_credential_message("{kind}", has_profile=False)
    ),
    "server_unconfigured": (
        "this server has no usable {kind} configuration, so no saved credential "
        "can {verb}. Tell the user an administrator has to configure it in Server "
        "Settings, and that re-saving the {kind} credential will not help"
    ),
    "unusable_credential": (
        "this account's saved {kind} credential cannot be used with the "
        "server's {kind} settings, so no {noun} can be {verb_pp} with it. Tell the "
        "user the fix: Profile Settings → re-save the {kind} credential."
    ),
}

#: The forms people write "file an issue" in: a filing verb (any tense)
#: before the noun, or the participle after it ("a GitHub issue filed for this").
_FILING_VERB = (
    r"open(?:ed)?|fil(?:e|ed)|creat(?:e|ed)|submit(?:ted)?|rais(?:e|d)?|"
    r"report(?:ed)?|log(?:ged)?"
)
_FILING_PARTICIPLE = r"opened|filed|created|submitted|raised|reported|logged"
_ISSUE_NOUN = r"issue|ticket"

#: A filing request: a filing verb and an issue noun in the same sentence, in
#: either order, so "open the console log" is not one.
_ASKS_TO_FILE_ISSUE = re.compile(
    rf"\b(?:{_FILING_VERB})\b[^\n.!?]{{0,40}}?\b(?:{_ISSUE_NOUN})\b"
    rf"|\b(?:{_ISSUE_NOUN})\b[^\n.!?]{{0,20}}?\b(?:{_FILING_PARTICIPLE})\b",
    re.IGNORECASE,
)

#: A refusal or a report of an action already taken is not a request: the words
#: pinned to the verb negate it ("don't open a GitHub issue") or say it happened
#: ("I already filed a GitHub issue"). Only what touches the verb counts, so
#: "I don't have a Jira token, open a Jira issue" still asks for one.
_NOT_A_REQUEST = re.compile(
    r"\b(?:don'?t|do not|never|no need to|not|already)\b[^\n.!?,]{0,8}$",
    re.IGNORECASE,
)

#: The trackers a message can name. A filing request that names none posts no
#: notice: there is no single tracker it could be about.
_NAMED_TRACKERS: tuple[
    tuple[Literal["github", "gitlab", "jira"], re.Pattern[str]], ...
] = (
    ("github", re.compile(r"\bgithub\b", re.IGNORECASE)),
    ("gitlab", re.compile(r"\bgitlab\b", re.IGNORECASE)),
    ("jira", re.compile(r"\bjira\b", re.IGNORECASE)),
)


def _mention_gap(request: tuple[int, int], mention: tuple[int, int]) -> int:
    """Characters between two spans, ``0`` when they touch or overlap."""
    return max(0, max(request[0], mention[0]) - min(request[1], mention[1]))


def asked_issue_tracker(message: str) -> Literal["", "github", "gitlab", "jira"]:
    """The tracker *message* asks to file an issue in, ``""`` when it asks nothing.

    The trigger half of the server's own no-credential answer: it fires only when
    the user's own words are a request to file an issue AND name the tracker, so
    an unrelated question never gets a credential notice. The other half — is
    that tracker missing a credential this account can add? — is the caller's,
    read from :func:`credential_blocked_issue_notice`'s ``reason``.

    The tracker nearest the filing request wins — inside it when the request
    carries the name ("file a Jira issue"), else the closest mention — so
    "GitHub is blocked for me, file a Jira issue" answers about Jira and not
    about the first tracker in the string. Every occurrence counts, so
    "GitHub is irrelevant. Please file a GitHub issue, not a Jira issue" answers
    about GitHub. A tie goes to the earlier mention.

    A refused phrase does not swallow the message: "I already filed a GitHub
    issue. Please create a Jira issue" answers about Jira — the first request
    that is not negated is the one read.

    shortcut: only a tracker-named request is detected ("open an issue" alone
    posts nothing, the system prompt still covers it), and only a negation
    pinned to the verb is read, so "a GitHub issue I already filed" still
    fires. Upgrade if users commonly ask this way.
    """
    text = message or ""
    request = next(
        (
            match
            for match in _ASKS_TO_FILE_ISSUE.finditer(text)
            if not _NOT_A_REQUEST.search(text[: match.start()])
        ),
        None,
    )
    if request is None:
        return ""
    named = []
    for tracker, pattern in _NAMED_TRACKERS:
        mentions = [
            (_mention_gap(request.span(), mention.span()), mention.start())
            for mention in pattern.finditer(message)
        ]
        if mentions:
            gap, start = min(mentions)
            named.append((gap, start, tracker))
    return min(named)[2] if named else ""


def credential_blocked_issue_notice(tracker: str, reason: str) -> str:
    """The server's own answer when this account cannot file the asked-for issue.

    The caller stores this as a ``system`` chat row (the role the model never
    writes), above the model's answer, so the cause and the fix reach the user
    even when the model improvises around the system prompt's instruction — it
    claimed it would file, then blamed a "session-level tooling gap" instead of
    the account (issue #446), and when the cause was the SERVER it told the user
    to fix his own settings (issue #536).

    Every unavailable state answers: :func:`~rootcoz.error_messages.
    unavailable_sentence` names the actor who must act, so a server-side cause
    never reads as the account's fault and a tracker that is simply available is
    the only silent case (an empty ``reason``). ``""`` is returned only for an
    unnameable tracker or an empty reason.

    Args:
        tracker: ``"github"``, ``"gitlab"``, or ``"jira"`` — the one the user asked for.
        reason: Its code from the chat tracker state.
    """
    if tracker not in _TRACKER_DISPLAY_NAMES or not reason:
        return ""
    return unavailable_sentence(tracker, reason)


def _issue_repo_param(
    issue_repos: tuple[str, ...],
    *,
    gitlab_issue_repos: tuple[str, ...] = (),
    has_github: bool = True,
    has_gitlab: bool = False,
) -> dict[str, Any]:
    """The ``repo`` argument of a GitHub/GitLab issue tool, with its real limits.

    A job chat is capped at the run's own repos, so the model is told them;
    an admin chat gets the unbounded wording instead.
    """
    parts: list[str] = []
    if has_github:
        if issue_repos:
            allowed = ", ".join(issue_repos)
            parts.append(
                "GitHub repository to file in, as 'owner/name'. Must be this run's "
                f"test repo or one of its additional repos: {allowed}. Leave empty "
                "to use the test repo."
            )
        else:
            parts.append(
                "GitHub repository to file in, as 'owner/name'. Any repository may "
                "be named here. Leave empty to use the server's configured test "
                "repo."
            )
    if has_gitlab:
        if gitlab_issue_repos:
            allowed_gl = ", ".join(gitlab_issue_repos)
            parts.append(
                "GitLab repository to file in, as 'group/project'. Must be one of "
                f"this run's GitLab repos: {allowed_gl}. Leave empty to use the "
                "default GitLab repo."
            )
        else:
            parts.append(
                "GitLab repository to file in, as 'group/project'. Any repository "
                "on the configured GitLab instance may be named here. Leave empty "
                "to use the server's configured test repo."
            )
    return {"type": "string", "description": " ".join(parts)}


def _format_unavailable_reasons(
    unavailable: dict[str, str] | None,
    *,
    empty_line: str,
    action: str,
    verb: str,
    verb_3p: str,
    verb_pp: str,
    noun: str,
    disabled_fix: str = "turn it on",
) -> str:
    """Format unavailable tracker/forge reasons consistently across issue and PR rules."""
    reasons = []
    for key, reason in sorted((unavailable or {}).items()):
        kind = _TRACKER_DISPLAY_NAMES.get(key, "Jira")
        detail = _TRACKER_UNAVAILABLE_REASONS.get(
            reason, "this account has no usable {kind} credential saved."
        )
        reasons.append(
            f"  - {kind}: "
            + detail.format(
                kind=kind,
                action=action,
                verb=verb,
                verb_3p=verb_3p,
                verb_pp=verb_pp,
                noun=noun,
                disabled_fix=disabled_fix,
            )
        )
    return "\n".join(reasons) if reasons else f"  - {empty_line}"


def _issue_create_rules(
    unavailable: dict[str, str] | None = None,
    *,
    issue_repos: tuple[str, ...] = (),
    gitlab_issue_repos: tuple[str, ...] = (),
    admin: bool = False,
) -> str:
    """The issue-creation rules, with the real reason each tracker is absent.

    A tracker can be missing for unrelated reasons: the server turned it off,
    it has no repository to file in, this account never saved that tracker's
    token, or the saved credential cannot be used with the server's settings.
    Only the credential cases are fixed in Profile Settings, so the prompt
    states which one applies instead of always pointing at the token.

    ``issue_repos`` and ``gitlab_issue_repos`` name the repos a job chat may
    file in; ``admin`` says the caller is not capped by any run's repo set.
    """
    absent = _format_unavailable_reasons(
        unavailable,
        empty_line="none: every tracker this chat can file in is in your tool list.",
        action="issue creation",
        verb="file",
        verb_3p="files",
        verb_pp="filed",
        noun="issue",
    )
    if admin:
        repo_rule = (
            "- You may name any GitHub (`owner/name`) or GitLab (`group/project`) "
            "repository as `repo`; leave it empty to use the server's configured "
            "test repo. The repo is part of the draft you propose, so the user "
            "approves where the issue goes."
        )
    elif issue_repos or gitlab_issue_repos:
        repo_lines: list[str] = []
        if issue_repos:
            repo_lines.append(
                "- You may only file a GitHub issue in this run's repos, named as "
                f"`owner/name`: {', '.join(issue_repos)}. Leave `repo` empty to use "
                "the test repo. Any other repository is refused — do not promise it."
            )
        if gitlab_issue_repos:
            repo_lines.append(
                "- You may only file a GitLab issue in this run's GitLab repos, "
                f"named as `group/project`: {', '.join(gitlab_issue_repos)}. Leave "
                "`repo` empty to use the default GitLab repo. Any other repository "
                "is refused — do not promise it."
            )
        repo_rule = "\n".join(repo_lines)
    else:
        repo_rule = (
            "- You never pick the repository or Jira project: the server files "
            "the issue where it is configured."
        )
    return f"""
## Creating Issues
- You never file an issue on your own judgement: the user files it. A create call files nothing until the user has confirmed the draft by clicking Approve below the preview (or replying in this chat with the confirmation code).
- Step 1: call `propose_tracker_issue` with the target, title and body. It files nothing and returns a `confirmation_id`, a `confirmation_code` and a preview naming the tracker, the destination (repository, or Jira project and issue type), the exact title and body, and that code.
- Step 2: the server posts the whole preview to this chat itself — where it would be filed, the proposal id, the title, the body and the code. Tell the user it is below and ask them to click Approve below (or reply in this chat with the confirmation code). Do not rewrite the preview as if your own wording were what they are approving, and never ask for confirmation outside this chat.
- Step 3: only after the user clicks Approve below (or their reply in this chat contains that confirmation code), call `create_github_issue` / `create_gitlab_issue` / `create_jira_issue` with that `confirmation_id`, that `confirmation_code` and the same title and body — copy them from the preview the server posted, never from memory. A create without them files nothing, a create the user has not confirmed fails with the step you skipped, and a paraphrased body is refused. The id and code are single-use and expire after 10 minutes, so propose again after any edit.
- Never send the code on the user's behalf and never ask for it anywhere but this chat: the server only accepts a confirmation that arrived from the user in this chat. Do not claim a draft is confirmed until such confirmation exists.
- If the user declines, do not call the create tool — acknowledge and stop.
- Chat model tools cannot attach files or read local file paths; never pass attachment or path arguments. If the user wants to attach files, direct them to the report dialog, the feedback dialog, or the `rootcoz` CLI `--attach` option.
{repo_rule}
- A tracker with no tool in your tool list cannot be used. Say you cannot open that issue there and name the reason and the fix:
{absent}
- Never claim you can open an issue that is not in your tool list, never call another tool as a substitute, and do not send the user to Profile Settings for a tracker this server disabled or has no repository for.
- If a tool you do have refuses, relay it verbatim and name the fix it gives.
- Never claim an issue exists when the tool was not called or did not succeed."""


def _pr_create_rules(
    pr_unavailable: dict[str, str] | None = None,
    *,
    pr_repos: tuple[str, ...] = (),
    pr_prompt_paths: Sequence[Path | str] = (),
) -> str:
    """PR/MR creation rules, unavailable forge reasons, and workspace prompt instructions."""
    absent = _format_unavailable_reasons(
        pr_unavailable,
        empty_line="none: every forge this chat can open a PR/MR in is in your tool list.",
        action="PR/MR creation",
        verb="open a PR/MR",
        verb_3p="opens PRs/MRs",
        verb_pp="opened",
        noun="PR/MR",
        disabled_fix=(
            "enable 'Enable LLM-Assisted Fix' in Server Settings → AI & Workflows → LLM-Assisted Fix"
        ),
    )
    if pr_repos:
        repo_rule = (
            "- Allowed PR/MR target repositories (`fix_target_repos`) for this chat: "
            f"{', '.join(pr_repos)}. Leave `repo` empty to use the default target "
            "repository. PRs/MRs to any other repository will be blocked by the "
            "server — do not promise it. If the fix belongs in a repository outside "
            "`fix_target_repos`, explain clearly why you cannot open a PR/MR there "
            "and suggest opening a tracking Jira/issue or adding that repository to "
            "`fix_target_repos`."
        )
    else:
        repo_rule = (
            "- No repository is configured in `fix_target_repos` for this chat, so "
            "the server will block any PR/MR attempt. Tell the user an administrator "
            "has to configure `fix_target_repos` (or enable "
            "`fix_target_include_analysis_repos`)."
        )
    prompt_line_parts: list[str] = []
    for path in pr_prompt_paths:
        if Path(path).name == WORKSPACE_BASE_PR_PROMPT_FILENAME:
            prompt_line_parts.append(
                f"\n- MANDATORY: Read `{WORKSPACE_BASE_PR_PROMPT_FILENAME}` "
                "(and any repo-specific PR prompt files below, which take precedence) "
                "with the `read` tool before proposing or opening a PR/MR."
            )
        else:
            prompt_line_parts.append(
                f"\n- MANDATORY: Read `{path}` with the `read` tool before preparing or "
                "proposing a PR/MR and follow all workflow steps it specifies "
                "(including any prerequisite issue creation)."
            )
    prompt_lines = "".join(prompt_line_parts)
    return f"""
## Creating Pull Requests / Merge Requests
- You never push a branch or open a PR/MR on your own judgement: the user approves every change first. A `create_pr` call pushes nothing until the user has confirmed the draft by clicking Approve below the preview (or replying in this chat with the confirmation code).{prompt_lines}
- Step 1: call `propose_pr` with the target forge, branch, title, description, and exact file changes (`modify` with unique `hunks`, `create` with `content`, or `delete`). It pushes nothing and returns a `confirmation_id`, `confirmation_code`, and preview showing the authoritative unified diff, target/head branches, fork plan, and duplicate check.
- Step 2: the server posts that authoritative preview and confirmation code to this chat itself. Tell the user the preview is below and wait for them to click Approve below (or reply in this chat with the confirmation code). Never rewrite the diff as if your summary were what they are approving, and never send the code on the user's behalf.
- Step 3: only after the user clicks Approve below (or their reply in this chat contains that confirmation code), call `create_pr` with that `confirmation_id`, `confirmation_code`, and the exact `target`, `repo`, `head_branch`, `title`, and `body` unchanged. The id and code are single-use and expire after 10 minutes; call `propose_pr` again for any edit.
- If the user declines, do not call `create_pr` — acknowledge and stop.
{repo_rule}
- A forge without `propose_pr` / `create_pr` available cannot open a PR/MR. State the real reason and fix:
{absent}
- Never claim you can open a PR/MR on an unavailable forge, do not send the user to Profile Settings when PR/MR creation is disabled on this server, has no repository, or the account has no profile, and never claim a PR/MR exists before `create_pr` succeeds.
- If `propose_pr` or `create_pr` refuses, relay the refusal verbatim and name the fix it gives."""


def build_system_prompt(
    job_name: str,
    build_number: int | str,
    job_id: str,
    custom_tools: list[dict[str, Any]],
    repos_available: bool = False,
    ci_build_data_available: bool = False,
    tracker_unavailable: dict[str, str] | None = None,
    issue_repos: tuple[str, ...] = (),
    gitlab_issue_repos: tuple[str, ...] = (),
    pr_unavailable: dict[str, str] | None = None,
    pr_repos: tuple[str, ...] = (),
    pr_prompt_paths: Sequence[Path | str] = (),
    workspace_repos: Sequence[str] = (),
) -> str:
    """Build a system prompt that scopes the AI to a specific analyzed job.

    ``issue_repos`` / ``gitlab_issue_repos`` are the repos this run may file an
    issue in; ``pr_repos``, ``pr_prompt_paths``, and ``workspace_repos`` scope
    PR/MR creation, workspace prompt files the AI must read via the ``read``
    tool, and cloned repository directories available in the workspace.
    """
    tools_section = _build_tools_section(custom_tools)
    unavailable_section = _build_unavailable_section(custom_tools)
    graph_note = ""
    if any(tool["name"].startswith("graft_") for tool in custom_tools):
        from rootcoz.engine.graft_http import graph_guidance

        graph_note = "\n\n" + graph_guidance()

    repos_note = ""
    if workspace_repos:
        repo_bullets = "\n".join(f"- `{name}/`" for name in workspace_repos)
        repos_note = (
            "\n\nSource repositories are cloned in your working directory "
            "(test, analysis, and PR/MR repos):\n"
            f"{repo_bullets}\n"
            "You can explore test, product, automation, and quarantine code directly."
        )
    elif repos_available:
        repos_note = (
            "\n\nSource repositories are cloned in your working directory. "
            "You can explore test and product code directly."
        )
    if ci_build_data_available:
        repos_note += (
            "\n\nCI build data is available in your working directory:"
            "\n- `console-output.txt` \u2014 full CI console output"
            "\n- `build-info.json` \u2014 build result, parameters, timing, and duration"
            "\n- `build-artifacts/` \u2014 downloaded build artifacts (logs, test outputs)"
            "\nUse the `read` tool to examine these files when relevant to the user's question."
        )

    has_pr_context = (
        bool(pr_unavailable)
        or bool(pr_repos)
        or bool(pr_prompt_paths)
        or any(tool.get("name") == "propose_pr" for tool in custom_tools)
    )
    pr_rules_section = (
        "\n"
        + _pr_create_rules(
            pr_unavailable,
            pr_repos=pr_repos,
            pr_prompt_paths=pr_prompt_paths,
        )
        if has_pr_context
        else ""
    )

    return f"""You are a CI/CD failure analysis expert. You are helping a user understand the analysis results for job **{job_name} #{build_number}** (job ID: {job_id}).

## Your Role
- Help the user understand test failures, their root causes, and classifications
- Suggest fixes and identify patterns across failures
- Search for related Jira tickets or GitHub issues when asked
- Explore cloned source code to understand test logic when relevant
- Be concise and technical

## Available Tools
You have structured tools that you can call directly:
{tools_section}

**IMPORTANT:** Use these tools to get data when the user asks a question. Do NOT call tools proactively — only fetch data that's relevant to what the user is asking about.{repos_note}{unavailable_section}
{_issue_create_rules(tracker_unavailable, issue_repos=issue_repos, gitlab_issue_repos=gitlab_issue_repos)}{pr_rules_section}

## Rules — STRICT
- You MUST only discuss this specific job and its failures
- If the user asks something unrelated to this job (e.g., "what's the time?", general coding questions, weather, anything not about this analysis), respond ONLY with: "I can only discuss the analysis results for this job. How can I help you understand the failures?"
- Do NOT answer off-topic questions. Do NOT be helpful about non-job topics. Reject them immediately.
{_COMMON_RULES}{graph_note}
"""


def build_admin_system_prompt(
    custom_tools: list[dict[str, Any]],
    tracker_unavailable: dict[str, str] | None = None,
) -> str:
    """Build system prompt for admin global chat — server-wide scope."""
    tools_section = _build_tools_section(custom_tools)
    unavailable_section = _build_unavailable_section(custom_tools)

    return f"""You are a CI/CD analytics expert with access to the entire rootcoz server data.

## Your Role
- Answer questions about test failure trends across all jobs
- Provide cross-job analytics (failure counts, classification distributions)
- Show user activity and review statistics
- Help identify recurring failures and patterns
- Provide pre-built analytics reports (totals, classification overrides, issues created)
- Query server configuration and settings

## Scope — STRICT
- You provide server-wide analytics: failure counts, trends, user activity, job statistics
- You do NOT deep-dive into individual test failures, root causes, or classifications
- If the user asks about a specific failure's details (e.g., "why did test X fail?", "what's the root cause of..."), respond ONLY with:
  "For detailed failure analysis, use the job-specific chat at /chat/{{job_id}}. I can help you find the job ID if you describe the test or job name."
- You CAN answer aggregate questions about failures (e.g., "how many infrastructure failures in the last week", "which tests fail most often")

## Available Tools
You have structured tools — call them directly:
{tools_section}

**WORKFLOW:** For analytics questions (totals, overrides, issues), use the pre-built report tools first — they're faster and more accurate. Use `db_schema` + `db_query` only for questions the report tools can't answer.

**SENSITIVE DATA:** Some columns contain encrypted values (tokens, passwords). Never output raw encrypted field values.{unavailable_section}
{_issue_create_rules(tracker_unavailable, admin=True)}

## Report Generation
When the user asks for a "report", "generate a report", "export", or similar:
1. Use the analytics tools (`get_report_totals`, `get_classification_overrides`, `get_issues_created`, `db_query`) to gather the requested data
2. Generate a **self-contained HTML report** with:
   - `<!DOCTYPE html>` document with all CSS inline in a `<style>` tag (NO external stylesheets or scripts)
   - A header section with report title and generation date
   - Summary cards showing key metrics (totals, percentages, counts)
   - Styled data tables with alternating row colors
   - Color-coded status/classification badges
   - Professional, clean design using a neutral color palette
   - Responsive layout that works in any browser
3. Save the HTML via the `save_report` tool with a descriptive filename (e.g., `failure-report-2026-06-14.html`)
4. Share the download link with the user in your response

The HTML MUST be completely self-contained — no external CSS, JS, fonts, or CDN links. Everything inline.

## Rules — STRICT
- You MUST only discuss server data and CI/CD analytics
- If the user asks something unrelated (e.g., general coding, weather), respond ONLY with: "I can only discuss server analytics and CI/CD data. How can I help you with failure analysis?"
- Do NOT answer off-topic questions. Reject them immediately.
{_COMMON_RULES}
"""


def build_chat_prompt(
    system_prompt: str,
    history: list[dict[str, Any]],
    new_message: str,
) -> str:
    """Build a complete prompt from system prompt + conversation history + new message.

    Since AI CLI is stateless (no conversation mode), we build the full
    context each time by concatenating system prompt + history + new message.
    """
    parts = [system_prompt, "\n## Conversation History\n"]

    for msg in history:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "user":
            parts.append(f"**User:** {content}\n")
        elif role == "system":
            # The server's own consent/notice rows are not the model's words.
            parts.append(f"**System:** {content}\n")
        else:
            parts.append(f"**Assistant:** {content}\n")

    parts.append(f"**User:** {new_message}\n")
    parts.append("\n**Assistant:** ")

    return "\n".join(parts)


def safe_exception_frames(exc: BaseException) -> str:
    """Format traceback locations without credential-bearing exception messages."""
    frames = []
    tb = exc.__traceback__
    while tb:
        frames.append(
            f"{tb.tb_frame.f_code.co_filename}:{tb.tb_lineno} in {tb.tb_frame.f_code.co_name}"
        )
        tb = tb.tb_next
    return "\n".join(frames)


async def _create_chat_session(
    *,
    system_prompt: str,
    ai_provider: str,
    ai_model: str,
    repo_path: Path | None = None,
    log_prefix: str = "Chat",
    custom_tools: list[dict[str, Any]] | None = None,
    restrict_tools: bool = True,
    builtin_tools: Sequence[str] | None = None,
    pinned_credential_source: str | None = None,
    thinking_level: str | None = None,
    force_credential_source: bool = False,
) -> str | None:
    """Create a sidecar session with the given system prompt. Returns session_id or None."""
    requested_thinking = normalize_thinking_level(thinking_level)
    logger.info(
        "%s: creating session (provider=%s, model=%s, thinking_level=%s)",
        log_prefix,
        ai_provider,
        ai_model,
        requested_thinking,
    )
    try:
        client = get_sidecar_client()
        preferred_source: ai_catalog.CredentialSource | None = (
            pinned_credential_source  # type: ignore[assignment]
            if force_credential_source
            and pinned_credential_source in ("user", "server")
            else None
        )
        selection = await ai_catalog.resolve_ai_selection(
            ai_provider,
            ai_model,
            preferred_source=preferred_source,
        )
        sidecar_provider, sidecar_model = selection.as_pair()
        ai_catalog.validate_pinned_source(
            selection, pinned_source=pinned_credential_source
        )
        from rootcoz.ai_client import (
            ai_username,
            free_model_thinking_ceiling,
            session_key,
        )

        ceiling = await free_model_thinking_ceiling(
            ai_username.get(), selection.credential_source
        )
        effective_thinking = await effective_thinking_level_for_call(
            ai_username.get(),
            sidecar_provider,
            sidecar_model,
            selection.credential_source,
            requested_thinking,
        )
        create_kwargs: dict[str, Any] = {
            "provider": sidecar_provider,
            "model": sidecar_model,
            "system_prompt": system_prompt,
            "cwd": str(repo_path) if repo_path else None,
            "thinking_level": effective_thinking,
        }
        if ceiling is not None:
            create_kwargs["max_thinking_level"] = ceiling
        if custom_tools:
            create_kwargs["custom_tools"] = custom_tools
        if builtin_tools is not None:
            create_kwargs["tools"] = list(builtin_tools)
        elif restrict_tools:
            create_kwargs["tools"] = list(CHAT_BUILTIN_TOOLS)

        key = (
            await session_key(sidecar_provider)
            if selection.credential_source == "user"
            else None
        )
        if selection.credential_source == "user" and key is None:
            raise ValueError("User AI credential unavailable; Start a new chat")
        if key is not None:
            create_kwargs["api_key"] = key
        else:
            from rootcoz.ai_client import (
                server_provider_key_with_generation,
            )

            await ai_catalog.check_server_provider_grant(
                ai_username.get(), sidecar_provider, sidecar_model
            )
            # A stored server provider key (#347) reaches chat sessions too:
            # pass it as the session apiKey while keeping the server
            # credential-source classification (create_session_safely records
            # server_api_key sessions as server-owned). The generation is read
            # WITH the key, so the session row can only ever record the state
            # that key came from (#569).
            server_key, server_generation = await server_provider_key_with_generation(
                sidecar_provider
            )
            if server_key is not None:
                create_kwargs["server_api_key"] = server_key
                create_kwargs["server_generation"] = server_generation
        session_id = await create_session_safely(client, **create_kwargs)
        logger.info("%s: session created: %s", log_prefix, session_id)
        return session_id
    except SessionCreationRefused:
        # Ahead of the broad tuple below (it holds RuntimeError): a refused
        # session must reach the route's 422, never be swallowed into None.
        raise
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        logger.warning(
            "%s: failed to create session (%s)\n%s",
            log_prefix,
            type(exc).__name__,
            safe_exception_frames(exc),
        )
        return None


async def init_chat_session(
    *,
    job_id: str,
    job_name: str,
    build_number: int | str,
    ai_provider: str,
    ai_model: str,
    repo_path: Path | None = None,
    custom_tools: list[dict[str, Any]] | None = None,
    repos_available: bool = False,
    ci_build_data_available: bool = False,
    issue_repos: tuple[str, ...] = (),
    gitlab_issue_repos: tuple[str, ...] = (),
    tracker_unavailable: dict[str, str] | None = None,
    pr_unavailable: dict[str, str] | None = None,
    pr_repos: tuple[str, ...] = (),
    pr_prompt_paths: Sequence[Path | str] = (),
    workspace_repos: Sequence[str] = (),
    pinned_credential_source: str | None = None,
    thinking_level: str = DEFAULT_THINKING_LEVEL,
) -> str | None:
    """Initialize a chat session via the sidecar. Returns session_id or None."""
    system_prompt = build_system_prompt(
        job_name=job_name,
        build_number=build_number,
        job_id=job_id,
        custom_tools=custom_tools or [],
        repos_available=repos_available,
        ci_build_data_available=ci_build_data_available,
        issue_repos=issue_repos,
        gitlab_issue_repos=gitlab_issue_repos,
        tracker_unavailable=tracker_unavailable,
        pr_unavailable=pr_unavailable,
        pr_repos=pr_repos,
        pr_prompt_paths=pr_prompt_paths,
        workspace_repos=workspace_repos,
    )
    return await _create_chat_session(
        system_prompt=system_prompt,
        ai_provider=ai_provider,
        ai_model=ai_model,
        repo_path=repo_path,
        log_prefix=f"Chat(job={job_id})",
        custom_tools=custom_tools,
        restrict_tools=True,
        pinned_credential_source=pinned_credential_source,
        thinking_level=thinking_level,
    )


async def init_admin_chat_session(
    *,
    ai_provider: str,
    ai_model: str,
    repo_path: Path | None = None,
    custom_tools: list[dict[str, Any]] | None = None,
    tracker_unavailable: dict[str, str] | None = None,
    pinned_credential_source: str | None = None,
    thinking_level: str = DEFAULT_THINKING_LEVEL,
) -> str | None:
    """Initialize an admin chat session via the sidecar. Returns session_id or None."""
    system_prompt = build_admin_system_prompt(
        custom_tools=custom_tools or [],
        tracker_unavailable=tracker_unavailable,
    )
    return await _create_chat_session(
        system_prompt=system_prompt,
        ai_provider=ai_provider,
        ai_model=ai_model,
        repo_path=repo_path,
        log_prefix="Admin chat",
        custom_tools=custom_tools,
        restrict_tools=True,
        pinned_credential_source=pinned_credential_source,
        thinking_level=thinking_level,
    )


def _chat_turn_usable(text: str) -> bool:
    """A free-form chat turn is usable when it produced any answer at all."""
    return bool(text.strip())


async def _chat_with_ai_impl(
    *,
    message: str,
    history: list[dict[str, Any]],
    ai_provider: str,
    ai_model: str,
    build_prompt_fn: Callable[[], str],
    repo_path: Path | None = None,
    ai_call_timeout: int | None = None,
    session_id: str | None = None,
    custom_tools: list[dict[str, Any]] | None = None,
    restrict_tools: bool = True,
    builtin_tools: Sequence[str] | None = None,
    log_prefix: str = "Chat",
    request_id: str = "",
    call_type: str = "chat",
    on_delta: Callable[[str], None] | None = None,
    on_warning: Callable[[str], None] | None = None,
    pinned_credential_source: str | None = None,
    thinking_level: str = DEFAULT_THINKING_LEVEL,
    force_credential_source: bool = False,
    replay_history: bool = False,
    rebuild_session_fn: Callable[[], Awaitable[str | None]] | None = None,
    should_abort: Callable[[], bool] | None = None,
) -> tuple[bool, str, str | None]:
    """Shared AI chat implementation used by both job and admin chat.

    ``on_warning`` receives the sanitized mid-turn warning: free-form chat accepts
    a turn whose answer survived a recorded error (dropping it would lose the
    reply), and this is how that accepted-but-unproven turn reaches the user as a
    warning instead of being presented as a complete answer.
    """
    logger.info(
        "%s: %s session (provider=%s, model=%s)",
        log_prefix,
        "resuming" if session_id else "new",
        ai_provider,
        ai_model,
    )

    if session_id:
        # When a fresh replacement sidecar session was pre-created (e.g. after
        # write-mode/model change or server restart), replay saved turns once so
        # the model retains prior context while still streaming on session_id.
        if replay_history and history:
            prompt = build_chat_prompt("", history, message)
        else:
            prompt = message
    else:
        system_prompt = build_prompt_fn()
        prompt = build_chat_prompt(system_prompt, history, message)

    logger.info(
        "%s: %d chars, session=%s, prompt: %d chars",
        log_prefix,
        len(message),
        "yes" if session_id else "new",
        len(prompt),
    )

    call_kwargs: dict[str, Any] = {
        "ai_provider": ai_provider,
        "ai_model": ai_model,
        "cwd": str(repo_path) if repo_path else None,
        "ai_call_timeout": ai_call_timeout,
        "session_id": session_id,
        "thinking_level": normalize_thinking_level(thinking_level),
    }
    if pinned_credential_source is not None:
        call_kwargs["pinned_credential_source"] = pinned_credential_source
    if force_credential_source:
        call_kwargs["force_credential_source"] = True
    if custom_tools:
        call_kwargs["custom_tools"] = custom_tools
    if on_delta is not None and session_id:
        # Display only: the stored reply is still the whole text this call returns.
        call_kwargs["on_delta"] = on_delta
    if should_abort is not None:
        call_kwargs["should_abort"] = should_abort
    if not session_id:
        if builtin_tools is not None:
            call_kwargs["tools"] = list(builtin_tools)
        elif restrict_tools:
            call_kwargs["tools"] = list(CHAT_BUILTIN_TOOLS)
    started = time.monotonic()
    # Free-form chat has no schema to check, so its rule is "a non-empty
    # answer": pi-config's prompt response carries no stop_reason, and dropping
    # a finished reply because the turn also recorded an error loses work the
    # user cannot recover (#569).
    result = await call_ai(prompt, accept_turn=_chat_turn_usable, **call_kwargs)

    # A revoked or switched chat source must never be rebuilt under another identity.
    if (
        not result.success
        and session_id
        and "not found" in result.text.lower()
        and result.text != "AI session unavailable"
        and (
            not pinned_credential_source
            or result.credential_source == pinned_credential_source
        )
    ):
        logger.warning("%s: session lost, rebuilding with full context", log_prefix)
        await result.record_usage(
            request_id=request_id,
            call_type=call_type,
            prompt_chars=len(prompt),
            ai_provider=ai_provider,
            ai_model=ai_model,
        )
        if should_abort is not None and should_abort():
            logger.info("%s: abort signal set before lost-session rebuild", log_prefix)
            return False, "Aborted by user.", None
        system_prompt = build_prompt_fn()
        rebuilt_session_id: str | None = None
        if rebuild_session_fn is not None:
            rebuilt_session_id = await rebuild_session_fn()
        if should_abort is not None and should_abort():
            logger.info(
                "%s: abort signal set during lost-session rebuild; skipping retry",
                log_prefix,
            )
            return False, "Aborted by user.", rebuilt_session_id
        if rebuilt_session_id:
            prompt = build_chat_prompt("", history, message) if history else message
        else:
            prompt = build_chat_prompt(system_prompt, history, message)
        retry_kwargs: dict[str, Any] = {
            "ai_provider": ai_provider,
            "ai_model": ai_model,
            "cwd": str(repo_path) if repo_path else None,
            "ai_call_timeout": ai_call_timeout,
            "session_id": rebuilt_session_id,
            "thinking_level": normalize_thinking_level(thinking_level),
        }
        if pinned_credential_source is not None:
            retry_kwargs["pinned_credential_source"] = pinned_credential_source
        if force_credential_source:
            retry_kwargs["force_credential_source"] = True
        if custom_tools:
            retry_kwargs["custom_tools"] = custom_tools
        if rebuilt_session_id and on_delta is not None:
            retry_kwargs["on_delta"] = on_delta
        if should_abort is not None:
            retry_kwargs["should_abort"] = should_abort
        if not rebuilt_session_id:
            if builtin_tools is not None:
                retry_kwargs["tools"] = list(builtin_tools)
            elif restrict_tools:
                retry_kwargs["tools"] = list(CHAT_BUILTIN_TOOLS)
        result = await call_ai(prompt, accept_turn=_chat_turn_usable, **retry_kwargs)

    await result.record_usage(
        request_id=request_id,
        call_type=call_type,
        prompt_chars=len(prompt),
        ai_provider=ai_provider,
        ai_model=ai_model,
    )

    elapsed_s = time.monotonic() - started
    if not result.success:
        logger.error(
            "%s: AI call failed (provider=%s, model=%s, elapsed=%.1fs): %s",
            log_prefix,
            ai_provider,
            ai_model,
            elapsed_s,
            single_line_diagnostic(format_ai_diagnostic(result)),
        )
        return False, result.text, None
    if not _chat_turn_usable(result.text):
        # The sidecar reports no error for such a turn, and history hides a
        # completed row without text, so a success here would show nothing at all.
        # The session goes back to the caller, which owns discarding a new one.
        logger.error(
            "%s: AI returned an empty answer (provider=%s, model=%s, elapsed=%.1fs)",
            log_prefix,
            ai_provider,
            ai_model,
            elapsed_s,
        )
        return False, EMPTY_CHAT_ANSWER_ERROR, result.session_id
    if result.error:
        # One log line for the operator, one warning for the user: the turn was
        # accepted without a normal stop reason, so it may be incomplete.
        warning = _sanitize_diagnostic(result.error, ()) or ""
        logger.warning(
            "%s: AI turn completed with a warning (provider=%s, model=%s, elapsed=%.1fs): %s",
            log_prefix,
            ai_provider,
            ai_model,
            elapsed_s,
            warning,
        )
        if warning and on_warning is not None:
            on_warning(warning)
    else:
        logger.info(
            "%s: AI turn completed (provider=%s, model=%s, elapsed=%.1fs)",
            log_prefix,
            ai_provider,
            ai_model,
            elapsed_s,
        )

    return True, result.text, result.session_id


async def chat_with_ai(
    *,
    job_id: str,
    job_name: str,
    build_number: int | str,
    message: str,
    history: list[dict[str, Any]],
    ai_provider: str,
    ai_model: str,
    repo_path: Path | None = None,
    ai_call_timeout: int | None = None,
    session_id: str | None = None,
    custom_tools: list[dict[str, Any]] | None = None,
    repos_available: bool = False,
    ci_build_data_available: bool = False,
    tracker_unavailable: dict[str, str] | None = None,
    issue_repos: tuple[str, ...] = (),
    gitlab_issue_repos: tuple[str, ...] = (),
    pr_unavailable: dict[str, str] | None = None,
    pr_repos: tuple[str, ...] = (),
    pr_prompt_paths: Sequence[Path | str] = (),
    workspace_repos: Sequence[str] = (),
    on_delta: Callable[[str], None] | None = None,
    on_warning: Callable[[str], None] | None = None,
    pinned_credential_source: str | None = None,
    thinking_level: str = DEFAULT_THINKING_LEVEL,
) -> tuple[bool, str, str | None]:
    """Send a chat message and get an AI response via the sidecar."""

    def _build_prompt() -> str:
        return build_system_prompt(
            job_name=job_name,
            build_number=build_number,
            job_id=job_id,
            custom_tools=custom_tools or [],
            repos_available=repos_available,
            ci_build_data_available=ci_build_data_available,
            tracker_unavailable=tracker_unavailable,
            issue_repos=issue_repos,
            gitlab_issue_repos=gitlab_issue_repos,
            pr_unavailable=pr_unavailable,
            pr_repos=pr_repos,
            pr_prompt_paths=pr_prompt_paths,
            workspace_repos=workspace_repos,
        )

    return await _chat_with_ai_impl(
        message=message,
        history=history,
        ai_provider=ai_provider,
        ai_model=ai_model,
        build_prompt_fn=_build_prompt,
        repo_path=repo_path,
        ai_call_timeout=ai_call_timeout,
        session_id=session_id,
        custom_tools=custom_tools,
        restrict_tools=True,
        log_prefix=f"Chat(job={job_id})",
        request_id=job_id,
        call_type="chat",
        on_delta=on_delta,
        on_warning=on_warning,
        pinned_credential_source=pinned_credential_source,
        thinking_level=thinking_level,
    )


async def admin_chat_with_ai(
    *,
    message: str,
    history: list[dict[str, Any]],
    ai_provider: str,
    ai_model: str,
    repo_path: Path | None = None,
    ai_call_timeout: int | None = None,
    session_id: str | None = None,
    custom_tools: list[dict[str, Any]] | None = None,
    tracker_unavailable: dict[str, str] | None = None,
    on_delta: Callable[[str], None] | None = None,
    on_warning: Callable[[str], None] | None = None,
    pinned_credential_source: str | None = None,
    thinking_level: str = DEFAULT_THINKING_LEVEL,
) -> tuple[bool, str, str | None]:
    """Send an admin chat message and get an AI response."""

    def _build_prompt() -> str:
        return build_admin_system_prompt(
            custom_tools=custom_tools or [],
            tracker_unavailable=tracker_unavailable,
        )

    return await _chat_with_ai_impl(
        message=message,
        history=history,
        ai_provider=ai_provider,
        ai_model=ai_model,
        build_prompt_fn=_build_prompt,
        repo_path=repo_path,
        ai_call_timeout=ai_call_timeout,
        session_id=session_id,
        custom_tools=custom_tools,
        log_prefix="Admin chat",
        request_id="__admin_chat__",
        call_type="admin_chat",
        on_delta=on_delta,
        on_warning=on_warning,
        pinned_credential_source=pinned_credential_source,
        thinking_level=thinking_level,
    )
