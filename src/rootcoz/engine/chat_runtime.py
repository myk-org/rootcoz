"""Unified chat runtime: session lifecycle, locks, barriers, aborts, streaming, and turn execution.

This module owns all chat orchestration for both per-job chat and admin chat,
parameterized by two mode adapters (``JobChatAdapter`` and ``AdminChatAdapter``)
and an injectable ``ChatRuntimeHost`` port.

Dependency invariant (``dev-docs/architecture.md``): this module lives under ``engine/`` and
MUST NEVER import ``rootcoz.sources``, ``rootcoz.exporters``, or ``rootcoz.main``.
CI workspace population and HTTP/SSE framing are injected from the host layer.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import re
import threading
import time as _time
from abc import ABC, abstractmethod
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Sequence,
)
from collections.abc import (
    Set as AbstractSet,
)
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from functools import partial
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import BackgroundTasks, HTTPException

from rootcoz import ai_catalog, ai_client, get_child_logger, storage
from rootcoz.ai_client import (
    CHAT_BUILTIN_TOOLS,
    SessionCreationRefused,
    format_chat_ai_user_error,
    normalize_provider,
)
from rootcoz.config import Settings, get_settings
from rootcoz.encryption import decrypt_sensitive_fields, get_hmac_secret
from rootcoz.engine import chat as chat_engine
from rootcoz.engine import graft_http, session_tools, support_chat
from rootcoz.jira import (
    JiraConnection,
    JiraOAuthMintError,
    classify_jira_secret,
    complete_jira_connection,
    resolve_jira_connection_from_params,
)
from rootcoz.models import ChatInitRequest, ChatMessageRequest
from rootcoz.temp_paths import (
    CleanupOutcome,
    PathStateUnknown,
    cleanup_path_off_loop,
)
from rootcoz.url_utils import mask_url_credentials_in_text, strip_nonprintable

logger = get_child_logger(__name__)

ADMIN_CHAT_JOB_ID = "__admin_chat__"
SUPPORT_CHAT_JOB_ID = storage.SUPPORT_CHAT_JOB_ID
CHAT_INDEX_DEADLINE_SECONDS = 180
_REVOKED_SESSION_DELETE_TIMEOUT_SECONDS = 10.0
_REVOKED_SESSION_CLEANUP_BATCH_SIZE = 50
_REVOKED_SESSION_CLEANUP_MAX_SECONDS = 60.0
# Per-sweep [deadline, stopped_early, last_processed] shared with revoke_ai_sessions
# without changing the host/monkeypatch revoke_ai_sessions(sessions) signature.
_REVOKED_CLEANUP_STATE: ContextVar[list[Any] | None] = ContextVar(
    "_REVOKED_CLEANUP_STATE", default=None
)

# Payload-carrying SSE broadcast queue cap (shared with log/audit streams).
_SSE_QUEUE_MAXSIZE = 1000

# Sentinel for "caller did not supply the latest-session row".
_UNSET_SESSION: Any = object()

#: The fingerprint entry a session carries when it was created with the code
#: graph. Chat indexes after the first turn, so a session started before the
#: graph existed can never see it — this is what makes it stale and lets the
#: next turn start one that can.
_GRAPH_TOOL_FINGERPRINT = "code-graph"

# Sentinel for "the user SELECTED a Jira credential but it is unusable"
# (mode "none" connection). Distinct from None (= no selection at all):
# build_chat_custom_tools treats None as permission to resolve the user's
# other stored credentials — a failed selected connection must not fall
# through to that fallback.
_JIRA_CHAT_SELECTION_FAILED = JiraConnection(
    mode="none",
    api_base="",
    browse_base="",
    site_url="",
    auth=None,
)

_TRANSIENT_CHAT_START_DETAIL = "The AI service is rate limited or timed out. Try again."
_CHAT_PAIR_CONFLICT_DETAIL = (
    "Clear chat and Start a new session to change model or credentials"
)
_CHAT_PREP_FAILED_DETAIL = "The chat workspace could not be prepared. Start it again."
_CHAT_PREP_CANCELLED_DETAIL = (
    "Chat preparation was interrupted before it started. Try again."
)
_CHAT_PREPARING_DETAIL = "Chat is being prepared ({phase}). Wait for it to be ready."


class _PayloadSubscription:
    """One subscriber's queue plus how many payloads it had to drop.

    ``dropped`` is only touched on the subscriber's own loop, so it needs no
    lock; the reader drains it with :meth:`take_dropped` once it catches up.
    """

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=_SSE_QUEUE_MAXSIZE)
        self.dropped = 0

    def take_dropped(self) -> int:
        """Return the drops since the last call and reset the counter."""
        dropped, self.dropped = self.dropped, 0
        return dropped


class _PayloadBroadcast:
    """One payload broadcast channel: the SSE subscribers of a single stream."""

    def __init__(self) -> None:
        self._listeners: set[tuple[asyncio.AbstractEventLoop, _PayloadSubscription]] = (
            set()
        )
        self._lock = threading.Lock()

    @property
    def has_listeners(self) -> bool:
        """Cheap check so a hot producer skips work when nobody is listening."""
        return bool(self._listeners)

    @property
    def listener_count(self) -> int:
        """Number of live subscribers (server status reports this)."""
        with self._lock:
            return len(self._listeners)

    def publish(self, payload: Any) -> None:
        """Push one payload to every subscriber (thread-safe)."""
        with self._lock:
            if not self._listeners:
                return
            listeners = list(self._listeners)

        def _enqueue(subscription: _PayloadSubscription) -> None:
            try:
                subscription.queue.put_nowait(payload)
            except asyncio.QueueFull:
                # Counted, not silently forgotten: the reader reports the gap
                # as its own event so a slow admin sees the stream is missing
                # payloads instead of trusting a gapped feed.
                subscription.dropped += 1

        for loop, subscription in listeners:
            try:
                loop.call_soon_threadsafe(_enqueue, subscription)
            except RuntimeError:
                logger.debug("SSE payload dropped: subscriber loop is closed")

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[_PayloadSubscription]:
        """Register the calling connection for this channel's payloads."""
        subscription = _PayloadSubscription()
        listener = (asyncio.get_running_loop(), subscription)
        with self._lock:
            self._listeners.add(listener)
        try:
            yield subscription
        finally:
            with self._lock:
                self._listeners.discard(listener)


@dataclass
class ChatInitHandshake:
    """What a Start request waits on: the slow phase, or the end of the task."""

    settled: asyncio.Event = dataclass_field(default_factory=asyncio.Event)
    error: BaseException | None = None
    #: The preflight finished and the slow work began — the one state in which
    #: the route answers ``202``. Without it, "settled without a signal" and
    #: "signalled and finished" would be the same observation.
    started: bool = False


@dataclass
class ChatPreparation:
    """One live preparation per job+user, as the refusals and dedupe see it."""

    pair: tuple[str, str]
    task: asyncio.Task[Any]
    thinking_level: str = ai_client.DEFAULT_THINKING_LEVEL


@dataclass
class PreparedTurn:
    """Mode-specific turn inputs prepared under the setup barrier."""

    custom_tools: list[dict[str, Any]]
    tool_fingerprint: tuple[str, ...]
    tracker_unavailable: dict[str, str]
    ai_call_timeout: int | None
    extra: dict[str, Any] = dataclass_field(default_factory=dict)
    refusal_message: str | None = None
    override_session_id: str | None = None


@asynccontextmanager
async def _noop_async_cm() -> AsyncIterator[None]:
    """Async no-op context manager for adapters without a job barrier or task tracker."""
    yield


def render_chat_frame(frame: Any) -> str | None:
    """One connection carries both frames: a change notice, or a fragment."""
    if isinstance(frame, dict) and frame.get("type") == "refresh":
        return "event: chat-changed\ndata: refresh\n\n"
    return f"event: chat-delta\ndata: {json.dumps(frame)}\n\n"


def redacted_error(exc: BaseException) -> str:
    """Class, errno and a credential-free message — never a raw traceback."""
    errno_value = getattr(exc, "errno", None)
    suffix = f" (errno {errno_value})" if errno_value else ""
    # Free text with possibly several URLs, so the all-occurrence helper (not
    # ``mask_url_value``), pre-stripped like every other masked site.
    # shortcut: the free-text regex is lowercase-scheme-only, upgrade if git or
    # httpx ever echo an uppercase scheme.
    return (
        f"{type(exc).__name__}{suffix}: "
        f"{mask_url_credentials_in_text(strip_nonprintable(str(exc)))}"
    )


def chat_start_sidecar_error(exc: httpx.HTTPStatusError) -> HTTPException:
    """Shape a transient session-creation failure for both chat-start routes.

    A 408/425/429 never becomes a refusal sentence, because that marker is the
    non-retryable signal the analysis engine stops on. Chat start has no retry
    loop of its own, so it is the caller that has to name one: the user is told
    to try again instead of receiving a 500. Any other status is a real error
    and keeps the path it had before.
    """
    from rootcoz.ai_client import _TRANSIENT_SESSION_STATUSES

    if exc.response.status_code not in _TRANSIENT_SESSION_STATUSES:
        raise exc
    logger.warning(
        "Chat start: sidecar answered a transient status %s",
        exc.response.status_code,
    )
    return HTTPException(status_code=503, detail=_TRANSIENT_CHAT_START_DETAIL)


def resolve_chat_ai_config(
    *,
    override_provider: str | None,
    override_model: str | None,
    settings_provider: str,
    settings_model: str,
    result_data: dict[str, Any] | None = None,
    request_params: dict[str, Any] | None = None,
    is_admin: bool = False,
) -> tuple[str, str]:
    """Resolve provider/model for job and admin chat background processors.

    Prefer an explicit override pair; otherwise fall back to result /
    request_params / settings. Raises RuntimeError on partial override or
    missing final config. Missing-config errors are role-aware.
    """
    if override_provider and override_model:
        return override_provider, override_model
    if override_provider or override_model:
        raise RuntimeError(
            "Both AI provider and model are required. Select both before sending."
        )
    result = result_data or {}
    params = request_params or {}
    provider = (
        result.get("ai_provider", "")
        or params.get("ai_provider", "")
        or settings_provider
    )
    model = result.get("ai_model", "") or params.get("ai_model", "") or settings_model
    if not provider or not model:
        if is_admin:
            raise RuntimeError(
                "No AI provider/model configured. Select provider and model "
                "in chat, or set defaults in Server Settings → AI."
            )
        raise RuntimeError(
            "No AI provider/model configured. Select provider and model "
            "in chat, or contact a server administrator to configure AI settings."
        )
    return provider, model


async def _default_setup_ci_workspace(
    workspace: Path,
    params: dict[str, Any],
    *,
    github_token: str = "",
    settings: Settings | None = None,
) -> bool:
    return False


async def _default_create_ai_auth_header(
    username: str,
    *,
    is_admin: bool = False,
    refuse_storage_fault: bool = False,
) -> str:
    return ""


async def _default_cleanup_ai_session(auth_header: str) -> None:
    return None


async def _default_ai_admin_role_current(username: str) -> bool:
    return True


async def _default_account_has_profile(username: str) -> bool:
    return True


def _default_chat_tracker_state(
    settings: Settings,
    user_tokens: dict[str, str],
    *,
    github_repo_available: bool,
    gitlab_repo_available: bool | None = None,
    has_profile: bool = True,
    job_chat: bool = False,
) -> tuple[tuple[str, ...], dict[str, str]]:
    return (), {}


def _default_chat_pr_state(
    settings: Settings,
    user_tokens: dict[str, str],
    *,
    github_repo_available: bool,
    gitlab_repo_available: bool = False,
    has_profile: bool = True,
    job_chat: bool = False,
) -> tuple[tuple[str, ...], dict[str, str]]:
    return (), {}


def _default_settings_github_repo_available(settings: Settings) -> bool:
    return False


def _default_job_issue_repo_slugs(
    params: dict[str, Any],
) -> tuple[str, set[str]]:
    return "", set()


def _default_job_gitlab_repo_slugs(
    params: dict[str, Any],
    gitlab_url: str,
    **_kwargs: Any,
) -> tuple[str, set[str]]:
    return "", set()


def _default_job_pr_repo_slugs(
    params: dict[str, Any] | None,
    settings: Settings,
    target: Literal["github", "gitlab"],
) -> tuple[str, ...]:
    return ()


async def _default_issue_blocked_notice(
    *,
    message: str,
    username: str,
    settings: Settings,
    github_repo_available: bool,
    gitlab_repo_available: bool | None = None,
    job_chat: bool = False,
) -> str:
    return ""


async def _default_post_server_notice(
    *, conversation: str, username: str, content: str
) -> int:
    return await storage.add_chat_message(
        conversation, role="system", content=content, username=username
    )


async def _default_validate_catalog_selection(
    provider: str, model: str, *, username: str | None = None
) -> ai_catalog.ResolvedAiSelection:
    try:
        return await ai_catalog.resolve_ai_selection(provider, model, username=username)
    except ai_client.InactiveServerProviderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _default_resolve_admin_artifacts_owner_id(
    username: str,
) -> tuple[bool, int | None]:
    return True, None


async def _default_cleanup_admin_artifacts(username: str, owner_id: int | None) -> None:
    return None


def _default_resolve_display_build_id(result_data: dict[str, Any]) -> str:
    return str(result_data.get("build_number") or result_data.get("build_id") or "")


@dataclass
class ChatRuntimeHost:
    """Host capabilities injected into ``ChatRuntime``.

    Keeps ``engine/chat_runtime.py`` independent of ``main.py``, ``sources/``,
    and ``exporters/`` while allowing production wiring and tests to supply or
    intercept host dependencies cleanly.
    """

    get_settings: Callable[[], Settings] = get_settings
    get_result: Callable[..., Awaitable[dict[str, Any] | None]] = storage.get_result
    resolve_display_build_id: Callable[[dict[str, Any]], str | int] = (
        _default_resolve_display_build_id
    )
    setup_ci_workspace: Callable[..., Awaitable[bool]] = _default_setup_ci_workspace
    create_ai_auth_header: Callable[..., Awaitable[str]] = (
        _default_create_ai_auth_header
    )
    cleanup_ai_session: Callable[[str], Awaitable[None]] = _default_cleanup_ai_session
    ai_admin_role_current: Callable[[str], Awaitable[bool]] = (
        _default_ai_admin_role_current
    )
    account_has_profile: Callable[[str], Awaitable[bool]] = _default_account_has_profile
    build_internal_server_url: Callable[[], str] = lambda: "http://127.0.0.1:8000"
    chat_tracker_state: Callable[..., tuple[tuple[str, ...], dict[str, str]]] = (
        _default_chat_tracker_state
    )
    chat_pr_state: Callable[..., tuple[tuple[str, ...], dict[str, str]]] = (
        _default_chat_pr_state
    )
    settings_github_repo_available: Callable[[Settings], bool] = (
        _default_settings_github_repo_available
    )
    job_issue_repo_slugs: Callable[[dict[str, Any]], tuple[Any, AbstractSet[str]]] = (
        _default_job_issue_repo_slugs
    )
    job_gitlab_repo_slugs: Callable[..., tuple[Any, AbstractSet[str]]] = (
        _default_job_gitlab_repo_slugs
    )
    job_pr_repo_slugs: Callable[..., tuple[str, ...]] = _default_job_pr_repo_slugs
    issue_blocked_notice: Callable[..., Awaitable[str]] = _default_issue_blocked_notice
    post_server_notice: Callable[..., Awaitable[int]] = _default_post_server_notice
    validate_catalog_selection: Callable[
        ..., Awaitable[ai_catalog.ResolvedAiSelection]
    ] = _default_validate_catalog_selection
    spawn_background: Callable[[Coroutine[Any, Any, Any]], asyncio.Task[Any]] = (
        asyncio.create_task
    )
    resolve_admin_artifacts_owner_id: Callable[
        [str], Awaitable[tuple[bool, int | None]]
    ] = _default_resolve_admin_artifacts_owner_id
    cleanup_admin_artifacts: Callable[[str, int | None], Awaitable[Any]] = (
        _default_cleanup_admin_artifacts
    )
    cleanup_path_off_loop: Callable[..., Awaitable[CleanupOutcome]] = (
        cleanup_path_off_loop
    )

    # Optional dynamic dispatch hooks so callers/tests that monkeypatch top-level
    # helpers in main.py still intercept internal runtime calls cleanly.
    on_notify_chat_changed: Callable[..., None] | None = None
    on_set_chat_prep_phase: Callable[..., None] | None = None
    on_schedule_chat_index: Callable[..., None] | None = None
    on_validate_chat_selection: (
        Callable[..., Awaitable[ai_catalog.ResolvedAiSelection]] | None
    ) = None
    on_normalize_and_validate_ai_params: (
        Callable[..., Awaitable[ai_catalog.ResolvedAiSelection | None]] | None
    ) = None
    on_resolve_chat_credentials: (
        Callable[..., Awaitable[tuple[str, str, JiraConnection | None, str, str]]]
        | None
    ) = None
    on_enter_chat_workspace: Callable[..., Awaitable[Path | None]] | None = None
    on_current_chat_choice: (
        Callable[[str, str], Awaitable[tuple[dict[str, Any], str]]] | None
    ) = None
    on_check_chat_session_choice: Callable[..., Awaitable[tuple[str, str]]] | None = (
        None
    )
    on_discard_unsaved_ai_session: Callable[..., Awaitable[None]] | None = None
    on_revoke_ai_sessions: Callable[[list[str]], Awaitable[None]] | None = None


class ChatModeAdapter(ABC):
    """Mode-specific workspace, tools, access checks, and AI invocation."""

    conversation_id: str
    log_label: str
    is_admin_mode: bool
    cleanup_workspace_on_clear: bool = True
    uses_chat_workspace: bool = True

    def isolated_workspace_path(self) -> Path:
        raise NotImplementedError

    def track_turn(self, runtime: ChatRuntime) -> AbstractAsyncContextManager[None]:
        return _noop_async_cm()

    def setup_barrier(self, runtime: ChatRuntime) -> AbstractAsyncContextManager[None]:
        return _noop_async_cm()

    def check_deleted_message(self, runtime: ChatRuntime) -> str | None:
        return None

    def before_enqueue(self, runtime: ChatRuntime, username: str) -> None:
        return None

    async def before_clear(self, runtime: ChatRuntime, username: str) -> Any:
        return None

    async def on_clear_locked(self, runtime: ChatRuntime, username: str) -> None:
        return None

    async def after_clear(
        self, runtime: ChatRuntime, username: str, pre_clear_state: Any
    ) -> None:
        return None

    @abstractmethod
    async def issue_blocked_notice(
        self, runtime: ChatRuntime, *, message: str, username: str
    ) -> str: ...

    async def load_turn_context(self, runtime: ChatRuntime) -> dict[str, Any]:
        return {}

    @abstractmethod
    async def prepare_turn(
        self,
        runtime: ChatRuntime,
        *,
        workspace: Path,
        username: str,
        context: dict[str, Any],
        assistant_msg_id: int | None = None,
        session_version: str = "",
        session_id: str | None = None,
    ) -> PreparedTurn: ...

    async def after_session_persisted(
        self,
        runtime: ChatRuntime,
        *,
        username: str,
        assistant_msg_id: int,
        previous_session_id: str | None,
        new_session_id: str | None,
    ) -> None:
        return None

    @abstractmethod
    async def call_ai(
        self,
        prepared: PreparedTurn,
        *,
        message: str,
        history: list[dict[str, Any]],
        ai_provider: str,
        ai_model: str,
        workspace: Path,
        session_id: str | None,
        pinned_credential_source: str,
        on_delta: Callable[[str], None],
        on_warning: Callable[[str], None],
        thinking_level: str = ai_client.DEFAULT_THINKING_LEVEL,
    ) -> tuple[bool, str, str | None]: ...

    async def verify_post_ai_access(
        self, runtime: ChatRuntime, username: str
    ) -> str | None:
        return None

    def after_turn_completed(self, runtime: ChatRuntime, workspace: Path) -> None:
        return None

    def cleanup_after_turn(self, runtime: ChatRuntime) -> None:
        return None


class JobChatAdapter(ChatModeAdapter):
    """Mode adapter for per-job failure analysis chat."""

    log_label = "Chat"
    is_admin_mode = False

    def __init__(
        self, job_id: str, *, stored_result: dict[str, Any] | None = None
    ) -> None:
        self.conversation_id = job_id
        self._stored_result = stored_result

    def track_turn(self, runtime: ChatRuntime) -> AbstractAsyncContextManager[None]:
        return runtime.track_chat_job_task(self.conversation_id)

    def setup_barrier(self, runtime: ChatRuntime) -> AbstractAsyncContextManager[None]:
        return runtime.get_chat_job_barrier(self.conversation_id)

    def check_deleted_message(self, runtime: ChatRuntime) -> str | None:
        if self.conversation_id in runtime.chat_jobs_deleting:
            return "Job was deleted."
        return None

    def before_enqueue(self, runtime: ChatRuntime, username: str) -> None:
        runtime.refuse_while_preparing(self.conversation_id, username)

    async def before_clear(self, runtime: ChatRuntime, username: str) -> Any:
        runtime.refuse_while_preparing(self.conversation_id, username)
        return None

    async def issue_blocked_notice(
        self, runtime: ChatRuntime, *, message: str, username: str
    ) -> str:
        request_params = ((self._stored_result or {}).get("result") or {}).get(
            "request_params", {}
        )
        settings = runtime.host.get_settings()
        return await runtime.host.issue_blocked_notice(
            message=message,
            username=username,
            settings=settings,
            # This run's own repos are a destination too, exactly as the
            # background task reads them for the tool list.
            github_repo_available=bool(
                runtime.host.job_issue_repo_slugs(request_params)[1]
            ),
            gitlab_repo_available=bool(
                runtime.host.job_gitlab_repo_slugs(request_params, settings.gitlab_url)[
                    1
                ]
            ),
            job_chat=True,
        )

    async def load_turn_context(self, runtime: ChatRuntime) -> dict[str, Any]:
        stored = await runtime.host.get_result(
            self.conversation_id, strip_sensitive=False
        )
        if not stored or not stored.get("result"):
            raise RuntimeError(
                f"Job {self.conversation_id} not found during chat processing"
            )
        return {"result_data": stored["result"]}

    async def prepare_turn(
        self,
        runtime: ChatRuntime,
        *,
        workspace: Path,
        username: str,
        context: dict[str, Any],
        assistant_msg_id: int | None = None,
        session_version: str = "",
        session_id: str | None = None,
    ) -> PreparedTurn:
        result_data = context["result_data"]
        params = result_data.get("request_params", {})

        decrypted_params: dict[str, Any] = {}
        try:
            decrypted_params = decrypt_sensitive_fields(dict(params))
        except Exception:
            logger.warning(
                "Failed to decrypt request_params for chat context",
                exc_info=True,
            )

        (
            jira_email,
            jira_token,
            jira_connection,
            github_token,
            github_repo,
        ) = await runtime._call_resolve_chat_credentials(decrypted_params, username)

        settings = runtime.host.get_settings()
        user_tokens = await storage.get_user_tokens(username)
        repos_available = await runtime._clone_job_chat_repos(
            workspace=workspace,
            job_id=self.conversation_id,
            username=username,
            decrypted_params=decrypted_params,
            github_token=github_token,
            user_tokens=user_tokens,
            settings=settings,
        )

        # Populate workspace with CI build data via injected source adapter
        ci_build_data_available = await runtime.host.setup_ci_workspace(
            workspace,
            runtime.build_ci_workspace_params(decrypted_params, result_data),
            github_token=github_token,
            settings=settings,
        )

        tooling = await runtime._prepare_job_chat_tooling(
            job_id=self.conversation_id,
            username=username,
            workspace=workspace,
            decrypted_params=decrypted_params,
            settings=settings,
            user_tokens=user_tokens,
            jira_email=jira_email,
            jira_token=jira_token,
            jira_connection=jira_connection,
            github_token=github_token,
            github_repo=github_repo,
        )
        return PreparedTurn(
            custom_tools=tooling["custom_tools"],
            tool_fingerprint=tooling["tool_fingerprint"],
            tracker_unavailable=tooling["tracker_unavailable"],
            ai_call_timeout=settings.ai_call_timeout,
            extra={
                "job_name": result_data.get("job_name", "unknown"),
                "build_number": runtime.host.resolve_display_build_id(result_data),
                "repos_available": repos_available,
                "ci_build_data_available": ci_build_data_available,
                "issue_repos": tooling["issue_repos"],
                "gitlab_issue_repos": tooling["gitlab_issue_repos"],
                "pr_unavailable": tooling["pr_unavailable"],
                "pr_repos": tooling["pr_repos"],
                "pr_prompt_paths": tooling["pr_prompt_paths"],
                "workspace_repos": tooling["workspace_repos"],
            },
        )

    async def call_ai(
        self,
        prepared: PreparedTurn,
        *,
        message: str,
        history: list[dict[str, Any]],
        ai_provider: str,
        ai_model: str,
        workspace: Path,
        session_id: str | None,
        pinned_credential_source: str,
        on_delta: Callable[[str], None],
        on_warning: Callable[[str], None],
        thinking_level: str = ai_client.DEFAULT_THINKING_LEVEL,
    ) -> tuple[bool, str, str | None]:
        return await chat_engine.chat_with_ai(
            job_id=self.conversation_id,
            job_name=prepared.extra["job_name"],
            build_number=prepared.extra["build_number"],
            message=message,
            history=history,
            ai_provider=ai_provider,
            ai_model=ai_model,
            repo_path=workspace,
            ai_call_timeout=prepared.ai_call_timeout,
            session_id=session_id,
            custom_tools=prepared.custom_tools,
            repos_available=prepared.extra["repos_available"],
            ci_build_data_available=prepared.extra["ci_build_data_available"],
            tracker_unavailable=prepared.tracker_unavailable,
            issue_repos=prepared.extra["issue_repos"],
            gitlab_issue_repos=prepared.extra.get("gitlab_issue_repos", ()),
            pr_unavailable=prepared.extra.get("pr_unavailable"),
            pr_repos=prepared.extra.get("pr_repos", ()),
            pr_prompt_paths=prepared.extra.get("pr_prompt_paths", ()),
            workspace_repos=prepared.extra.get("workspace_repos", ()),
            # Display only: the stored reply is still the whole text.
            on_delta=on_delta,
            on_warning=on_warning,
            pinned_credential_source=pinned_credential_source,
            thinking_level=thinking_level,
        )

    def after_turn_completed(self, runtime: ChatRuntime, workspace: Path) -> None:
        # The answer is stored and pushed; the graph is built from here on, off
        # the turn. Nothing the user waits for queues behind it, and the next
        # turn finds the tools. Scheduled unconditionally: the build itself is
        # what knows whether this workspace has anything to index.
        runtime._call_schedule_chat_index(
            workspace,
            job_id=self.conversation_id,
            deadline=_time.monotonic() + CHAT_INDEX_DEADLINE_SECONDS,
        )

    def cleanup_after_turn(self, runtime: ChatRuntime) -> None:
        runtime.discard_idle_chat_job_barrier(self.conversation_id)


class AdminChatAdapter(ChatModeAdapter):
    """Mode adapter for admin database/analytics chat."""

    conversation_id = ADMIN_CHAT_JOB_ID
    log_label = "Admin chat"
    is_admin_mode = True

    async def before_clear(self, runtime: ChatRuntime, username: str) -> int | None:
        _ok, owner_id = await runtime.host.resolve_admin_artifacts_owner_id(username)
        return owner_id

    async def after_clear(
        self, runtime: ChatRuntime, username: str, pre_clear_state: Any
    ) -> None:
        await runtime.host.cleanup_admin_artifacts(username, pre_clear_state)

    async def issue_blocked_notice(
        self, runtime: ChatRuntime, *, message: str, username: str
    ) -> str:
        settings = runtime.host.get_settings()
        return await runtime.host.issue_blocked_notice(
            message=message,
            username=username,
            settings=settings,
            github_repo_available=runtime.host.settings_github_repo_available(settings),
        )

    async def prepare_turn(
        self,
        runtime: ChatRuntime,
        *,
        workspace: Path,
        username: str,
        context: dict[str, Any],
        assistant_msg_id: int | None = None,
        session_version: str = "",
        session_id: str | None = None,
    ) -> PreparedTurn:
        settings = runtime.host.get_settings()
        server_url = runtime.host.build_internal_server_url()
        auth_header = await runtime.host.create_ai_auth_header(username, is_admin=True)
        if not await runtime.host.ai_admin_role_current(username):
            await runtime.host.cleanup_ai_session(auth_header)
            logger.info(
                "Admin chat: access revoked before AI call for user %s", username
            )
            return PreparedTurn(
                custom_tools=[],
                tool_fingerprint=(),
                tracker_unavailable={},
                ai_call_timeout=settings.ai_call_timeout,
                refusal_message="Admin access required",
            )

        tracker_targets, tracker_unavailable = runtime.host.chat_tracker_state(
            settings,
            await storage.get_user_tokens(username),
            github_repo_available=runtime.host.settings_github_repo_available(settings),
            has_profile=await runtime.host.account_has_profile(username),
        )
        custom_tools = chat_engine.build_admin_custom_tools(
            server_url=server_url,
            auth_token=auth_header.removeprefix("Bearer ").strip()
            if auth_header
            else "",
            tracker_targets=tracker_targets,
            conversation=ADMIN_CHAT_JOB_ID,
        )
        return PreparedTurn(
            custom_tools=custom_tools,
            tool_fingerprint=tracker_targets,
            tracker_unavailable=tracker_unavailable,
            ai_call_timeout=settings.ai_call_timeout,
        )

    async def call_ai(
        self,
        prepared: PreparedTurn,
        *,
        message: str,
        history: list[dict[str, Any]],
        ai_provider: str,
        ai_model: str,
        workspace: Path,
        session_id: str | None,
        pinned_credential_source: str,
        on_delta: Callable[[str], None],
        on_warning: Callable[[str], None],
        thinking_level: str = ai_client.DEFAULT_THINKING_LEVEL,
    ) -> tuple[bool, str, str | None]:
        return await chat_engine.admin_chat_with_ai(
            message=message,
            history=history,
            ai_provider=ai_provider,
            ai_model=ai_model,
            repo_path=workspace,
            ai_call_timeout=prepared.ai_call_timeout,
            session_id=session_id,
            custom_tools=prepared.custom_tools,
            tracker_unavailable=prepared.tracker_unavailable,
            on_delta=on_delta,
            on_warning=on_warning,
            pinned_credential_source=pinned_credential_source,
            thinking_level=thinking_level,
        )

    async def verify_post_ai_access(
        self, runtime: ChatRuntime, username: str
    ) -> str | None:
        if not await runtime.host.ai_admin_role_current(username):
            logger.info(
                "Admin chat: access revoked during AI call for user %s", username
            )
            return "Admin access required"
        return None


def _support_chat_fingerprint(
    allow_writes: bool, thinking_level: str
) -> tuple[str, ...]:
    """Canonical session-reuse fingerprint for Support Chat."""
    normalized = ai_client.normalize_thinking_level(thinking_level)
    return ("support_chat", f"writes:{int(allow_writes)}", f"thinking:{normalized}")


def _thinking_level_from_fingerprint(
    fingerprint: tuple[str, ...], fallback: str
) -> str:
    """Extract the thinking level encoded in a Support Chat fingerprint."""
    for item in fingerprint:
        if item.startswith("thinking:"):
            return ai_client.normalize_thinking_level(item.removeprefix("thinking:"))
    return ai_client.normalize_thinking_level(fallback)


class SupportChatAdapter(ChatModeAdapter):
    """Mode adapter for admin-only Support Chat (#752)."""

    conversation_id = SUPPORT_CHAT_JOB_ID
    log_label = "Support chat"
    is_admin_mode = True
    cleanup_workspace_on_clear = False
    uses_chat_workspace = False

    def __init__(self) -> None:
        self._active_session_id: str | None = None

    def isolated_workspace_path(self) -> Path:
        return support_chat.ensure_support_chat_cwd()

    async def on_clear_locked(self, runtime: ChatRuntime, username: str) -> None:
        # Revoke tokens and delete proposals INSIDE the chat lock BEFORE
        # notify_chat_changed fires so no other tab sees empty history + stale cards.
        support_chat.revoke_support_tool_tokens_for_user(username)
        await storage.delete_support_chat_proposals_for_user(username)

    async def issue_blocked_notice(
        self, runtime: ChatRuntime, *, message: str, username: str
    ) -> str:
        return ""

    async def prepare_turn(
        self,
        runtime: ChatRuntime,
        *,
        workspace: Path,
        username: str,
        context: dict[str, Any],
        assistant_msg_id: int | None = None,
        session_version: str = "",
        session_id: str | None = None,
    ) -> PreparedTurn:
        settings = runtime.host.get_settings()
        if not settings.enable_support_chat:
            return PreparedTurn(
                custom_tools=[],
                tool_fingerprint=(),
                tracker_unavailable={},
                ai_call_timeout=settings.ai_call_timeout,
                refusal_message="Support Chat is disabled in Server Settings.",
            )
        if not await runtime.host.ai_admin_role_current(username):
            logger.info(
                "Support chat: access revoked before AI call for user %s", username
            )
            return PreparedTurn(
                custom_tools=[],
                tool_fingerprint=(),
                tracker_unavailable={},
                ai_call_timeout=settings.ai_call_timeout,
                refusal_message="Admin access required",
            )

        allow_writes = bool(settings.support_chat_allow_writes)
        support_thinking = ai_client.normalize_thinking_level(
            settings.support_chat_thinking_level
        )
        desired_fp = _support_chat_fingerprint(allow_writes, support_thinking)

        active_sid = session_id
        known_fp = (
            runtime.chat_session_tracker_targets.get(active_sid) if active_sid else None
        )
        # Never resume a session whose in-memory token was evicted/restarted or
        # whose write-mode / thinking-level fingerprint no longer matches — rebuild
        # BEFORE call_ai so streaming, abort targeting, and session_version stay exact.
        needs_fresh = (
            not active_sid
            or known_fp != desired_fp
            or not support_chat.has_support_session_token(active_sid)
        )
        override_sid: str | None = None
        if needs_fresh:
            try:
                selection, allow_writes = await runtime._resolve_support_chat_selection(
                    username
                )
                support_thinking = ai_client.normalize_thinking_level(
                    runtime.host.get_settings().support_chat_thinking_level
                )
                desired_fp = _support_chat_fingerprint(allow_writes, support_thinking)
                active_sid = await runtime._create_and_persist_support_session(
                    username,
                    selection,
                    allow_writes,
                    thinking_level=support_thinking,
                    previous_session_id=session_id,
                )
            except HTTPException as exc:
                return PreparedTurn(
                    custom_tools=[],
                    tool_fingerprint=(),
                    tracker_unavailable={},
                    ai_call_timeout=settings.ai_call_timeout,
                    refusal_message=str(exc.detail),
                )
            override_sid = active_sid

        if not active_sid:
            return PreparedTurn(
                custom_tools=[],
                tool_fingerprint=(),
                tracker_unavailable={},
                ai_call_timeout=settings.ai_call_timeout,
                refusal_message="Support Chat session unavailable. Please try again.",
            )

        bound_token = support_chat.get_support_session_token(active_sid)
        if not bound_token:
            return PreparedTurn(
                custom_tools=[],
                tool_fingerprint=(),
                tracker_unavailable={},
                ai_call_timeout=settings.ai_call_timeout,
                refusal_message="Support Chat tool token unavailable. Please try again.",
            )

        active_version = runtime.chat_session_version(
            SUPPORT_CHAT_JOB_ID, username, active_sid
        )
        support_chat.arm_support_tool_turn(
            active_sid,
            username=username,
            session_version=active_version,
            assistant_msg_id=assistant_msg_id,
            allow_writes=allow_writes,
        )
        replay_history = support_chat.session_needs_history_replay(active_sid)
        self._active_session_id = active_sid
        custom_tools = support_chat.build_support_custom_tools(
            server_url=runtime.host.build_internal_server_url(),
            support_token=bound_token,
            allow_writes=allow_writes,
        )
        return PreparedTurn(
            custom_tools=custom_tools,
            tool_fingerprint=desired_fp,
            tracker_unavailable={},
            ai_call_timeout=settings.ai_call_timeout,
            extra={
                "allow_writes": allow_writes,
                "replay_history": replay_history,
                "runtime": runtime,
                "username": username,
                "assistant_msg_id": assistant_msg_id,
            },
            override_session_id=override_sid,
        )

    async def after_session_persisted(
        self,
        runtime: ChatRuntime,
        *,
        username: str,
        assistant_msg_id: int,
        previous_session_id: str | None,
        new_session_id: str | None,
    ) -> None:
        if new_session_id:
            support_chat.mark_support_session_history_replayed(new_session_id)
        # If the sidecar rebuilt a lost session mid-turn, move the session token
        # binding, revoke the superseded session, and re-bind pending proposals.
        if (
            new_session_id
            and previous_session_id
            and new_session_id != previous_session_id
        ):
            support_chat.rebind_support_session_token(
                previous_session_id, new_session_id
            )
            self._active_session_id = new_session_id
            await runtime._revoke_superseded_support_session(previous_session_id)
            new_version = runtime.chat_session_version(
                SUPPORT_CHAT_JOB_ID, username, new_session_id
            )
            await storage.update_support_chat_proposal_session_version(
                username, assistant_msg_id, new_version
            )

    async def call_ai(
        self,
        prepared: PreparedTurn,
        *,
        message: str,
        history: list[dict[str, Any]],
        ai_provider: str,
        ai_model: str,
        workspace: Path,
        session_id: str | None,
        pinned_credential_source: str,
        on_delta: Callable[[str], None],
        on_warning: Callable[[str], None],
        thinking_level: str = ai_client.DEFAULT_THINKING_LEVEL,
    ) -> tuple[bool, str, str | None]:
        allow_writes = bool(prepared.extra.get("allow_writes", False))
        replay_history = bool(prepared.extra.get("replay_history", False))
        runtime: ChatRuntime | None = prepared.extra.get("runtime")
        username = str(prepared.extra.get("username") or "")
        assistant_msg_id: int | None = prepared.extra.get("assistant_msg_id")

        lock_key = f"{SUPPORT_CHAT_JOB_ID}:{username}"

        def _is_aborted() -> bool:
            return (
                runtime is not None
                and bool(username)
                and runtime.get_chat_abort_signal(lock_key).is_set()
            )

        effective_thinking = _thinking_level_from_fingerprint(
            prepared.tool_fingerprint, thinking_level
        )

        async def _rebuild_lost_session() -> str | None:
            if _is_aborted():
                return None
            rebuilt = await support_chat.init_support_chat_session(
                ai_provider=ai_provider,
                ai_model=ai_model,
                cwd=workspace,
                allow_writes=allow_writes,
                custom_tools=prepared.custom_tools,
                thinking_level=effective_thinking,
            )
            if not rebuilt:
                return None
            if _is_aborted():
                if runtime is not None and username:
                    await runtime._call_discard_unsaved_ai_session(
                        rebuilt, username, ai_provider
                    )
                return None
            if session_id:
                support_chat.rebind_support_session_token(session_id, rebuilt)
            self._active_session_id = rebuilt
            if runtime is not None and username:
                runtime.remember_chat_session_tools(rebuilt, prepared.tool_fingerprint)
                runtime.active_turn_session_ids[lock_key] = rebuilt
                new_version = runtime.chat_session_version(
                    SUPPORT_CHAT_JOB_ID, username, rebuilt
                )
                support_chat.arm_support_tool_turn(
                    rebuilt,
                    username=username,
                    session_version=new_version,
                    assistant_msg_id=assistant_msg_id,
                    allow_writes=allow_writes,
                )
            return rebuilt

        return await support_chat.support_chat_with_ai(
            message=message,
            history=history,
            ai_provider=ai_provider,
            ai_model=ai_model,
            cwd=workspace,
            allow_writes=allow_writes,
            ai_call_timeout=prepared.ai_call_timeout,
            session_id=session_id,
            custom_tools=prepared.custom_tools,
            on_delta=on_delta,
            on_warning=on_warning,
            replay_history=replay_history,
            rebuild_session_fn=_rebuild_lost_session,
            should_abort=_is_aborted,
            thinking_level=effective_thinking,
        )

    async def verify_post_ai_access(
        self, runtime: ChatRuntime, username: str
    ) -> str | None:
        if not await runtime.host.ai_admin_role_current(username):
            logger.info(
                "Support chat: access revoked during AI call for user %s", username
            )
            return "Admin access required"
        if not runtime.host.get_settings().enable_support_chat:
            logger.info("Support chat: disabled during AI call for user %s", username)
            return "Support Chat is disabled in Server Settings."
        return None

    def cleanup_after_turn(self, runtime: ChatRuntime) -> None:
        if self._active_session_id is not None:
            support_chat.disarm_support_tool_turn(self._active_session_id)
            self._active_session_id = None


class ChatRuntime:
    """Single deep runtime owning all chat concurrency, lifecycle, streaming, and turns."""

    def __init__(self, host: ChatRuntimeHost | None = None) -> None:
        self.host: ChatRuntimeHost = host or ChatRuntimeHost()

        # Per-job chat change notifications
        self.chat_listeners: dict[str, set[asyncio.Event]] = {}
        # One channel per authenticated (job_id, username) — never per job:
        # model output must not be shared between users.
        self.chat_deltas: dict[str, _PayloadBroadcast] = {}
        # Running turn buffer: (assistant_msg_id, accumulated_text) per channel.
        self.chat_partials: dict[str, tuple[int, str]] = {}
        # Workspace-preparation phase per job+user.
        self.chat_prep_phases: dict[str, dict[str, Any]] = {}
        # Live preparations keyed `<job_id>:<username>`.
        self.chat_prep_tasks: dict[str, ChatPreparation] = {}
        # Per-user chat serialization locks & refcounts.
        self.chat_locks: dict[str, asyncio.Lock] = {}
        self.chat_lock_refs: dict[str, int] = {}
        # Active in-flight sidecar session_id per `<job_id>:<username>` so
        # Stop/abort targets live rebuilt sessions before DB persistence finishes.
        self.active_turn_session_ids: dict[str, str] = {}
        # Per-job lifecycle barrier & deletion coordination.
        self.chat_job_barriers: dict[str, asyncio.Lock] = {}
        self.chat_jobs_deleting: set[str] = set()
        self.chat_job_tasks: dict[str, set[asyncio.Task[Any]]] = {}
        # Per-job:user abort signals.
        self.chat_abort_signals: dict[str, asyncio.Event] = {}
        # Tracker/tool fingerprint a chat session was created with, keyed by session_id.
        self.chat_session_tracker_targets: dict[str, tuple[str, ...]] = {}
        # Tracks (job_id, username) pairs whose workspace pr-prompt.md was explicitly cleared on init.
        self.chat_cleared_pr_prompts: set[tuple[str, str]] = set()
        # Forward cursor for revoked-session cleanup sweeps capped by _REVOKED_SESSION_CLEANUP_MAX_SECONDS.
        self._revoked_cleanup_cursor: str | None = None

    _MAX_CLEARED_PR_PROMPTS = 1024

    def set_chat_pr_prompt_cleared(
        self, job_id: str, username: str, cleared: bool
    ) -> None:
        """Record whether the user explicitly cleared ``pr_prompt`` on chat init."""
        key = (job_id, username)
        if cleared:
            if (
                key not in self.chat_cleared_pr_prompts
                and len(self.chat_cleared_pr_prompts) >= self._MAX_CLEARED_PR_PROMPTS
            ):
                self.chat_cleared_pr_prompts.clear()
            self.chat_cleared_pr_prompts.add(key)
        else:
            self.chat_cleared_pr_prompts.discard(key)

    # -- Dynamic dispatch helpers (for host / monkeypatch compatibility) --

    def _call_notify_chat_changed(self, job_id: str, username: str = "") -> None:
        if self.host.on_notify_chat_changed is not None:
            self.host.on_notify_chat_changed(job_id, username=username)
        else:
            self.notify_chat_changed(job_id, username=username)

    def _call_set_chat_prep_phase(
        self, job_id: str, username: str, phase: str, detail: str = ""
    ) -> None:
        if self.host.on_set_chat_prep_phase is not None:
            self.host.on_set_chat_prep_phase(job_id, username, phase, detail)
        else:
            self.set_chat_prep_phase(job_id, username, phase, detail)

    def _call_schedule_chat_index(
        self,
        workspace: Path,
        repos: dict[str, Path] | None = None,
        job_id: str = "",
        deadline: float | None = None,
    ) -> None:
        if self.host.on_schedule_chat_index is not None:
            self.host.on_schedule_chat_index(
                workspace, repos=repos, job_id=job_id, deadline=deadline
            )
        else:
            self.schedule_chat_index(
                workspace, repos=repos, job_id=job_id, deadline=deadline
            )

    async def _call_validate_chat_selection(
        self, body: ChatInitRequest, username: str
    ) -> ai_catalog.ResolvedAiSelection:
        if self.host.on_validate_chat_selection is not None:
            return await self.host.on_validate_chat_selection(body, username)
        return await self.validate_chat_selection(body, username)

    async def _call_normalize_and_validate_ai_params(
        self,
        ai_provider: str | None,
        ai_model: str | None,
        *,
        username: str,
    ) -> ai_catalog.ResolvedAiSelection | None:
        if self.host.on_normalize_and_validate_ai_params is not None:
            return await self.host.on_normalize_and_validate_ai_params(
                ai_provider, ai_model, username=username
            )
        return await self.normalize_and_validate_ai_params(
            ai_provider, ai_model, username=username
        )

    async def _call_resolve_chat_credentials(
        self, decrypted_params: dict[str, Any], username: str
    ) -> tuple[str, str, JiraConnection | None, str, str]:
        if self.host.on_resolve_chat_credentials is not None:
            return await self.host.on_resolve_chat_credentials(
                decrypted_params, username
            )
        return await self.resolve_chat_credentials(decrypted_params, username)

    async def _call_enter_chat_workspace(
        self, job_id: str, username: str, what: str
    ) -> Path | None:
        if self.host.on_enter_chat_workspace is not None:
            return await self.host.on_enter_chat_workspace(job_id, username, what)
        return await self.enter_chat_workspace(job_id, username, what)

    async def _call_current_chat_choice(
        self, job_id: str, username: str
    ) -> tuple[dict[str, Any], str]:
        if self.host.on_current_chat_choice is not None:
            return await self.host.on_current_chat_choice(job_id, username)
        return await self.current_chat_choice(job_id, username)

    async def _call_check_chat_session_choice(
        self,
        job_id: str,
        username: str,
        provider: str,
        model: str,
        source: str | None,
        *,
        allow_empty: bool = False,
    ) -> tuple[str, str]:
        if self.host.on_check_chat_session_choice is not None:
            return await self.host.on_check_chat_session_choice(
                job_id,
                username,
                provider,
                model,
                source,
                allow_empty=allow_empty,
            )
        return await self.check_chat_session_choice(
            job_id,
            username,
            provider,
            model,
            source,
            allow_empty=allow_empty,
        )

    async def _call_discard_unsaved_ai_session(
        self, session_id: str, username: str, provider: str
    ) -> None:
        # A rebuilt support session carries the tool token; no-op for other chats.
        support_chat.revoke_support_session_token(session_id)
        if self.host.on_discard_unsaved_ai_session is not None:
            await self.host.on_discard_unsaved_ai_session(
                session_id, username, provider
            )
        else:
            await self.discard_unsaved_ai_session(session_id, username, provider)

    async def _call_revoke_ai_sessions(self, sessions: list[str]) -> None:
        if self.host.on_revoke_ai_sessions is not None:
            await self.host.on_revoke_ai_sessions(sessions)
        else:
            await self.revoke_ai_sessions(sessions)

    # -- Channel, delta streaming, and status metrics --

    def chat_turns_in_flight(self) -> int:
        """Chat init/message tasks running right now (one per turn)."""
        return sum(len(tasks) for tasks in self.chat_job_tasks.values())

    def chat_delta_listener_count(self) -> int:
        """Total active SSE subscribers across all chat delta channels."""
        return sum(channel.listener_count for channel in self.chat_deltas.values())

    @staticmethod
    def chat_channel_key(job_id: str, username: str) -> str:
        """The one key both chat channels use: listeners (notifications) and fragments.

        This is the *SSE channel* key only. The per-user work serialization sites
        (``hold_chat_lock``, ``chat_prep_phases``, ``get_chat_abort_signal``,
        ``cleanup_chat_state``) are a different namespace and keep their
        unconditional ``f"{job_id}:{username}"``.
        """
        return f"{job_id}:{username}" if username else job_id

    def notify_chat_changed(self, job_id: str, username: str = "") -> None:
        """Signal SSE listeners for a specific job+user that chat messages changed."""
        key = self.chat_channel_key(job_id, username)
        for event in self.chat_listeners.get(key, set()).copy():
            event.set()
        # The dedicated chat streams carry the same notice on their payload
        # channel, so a tab that lost a fragment burst still learns the reply
        # is stored.
        self.publish_chat_delta(key, {"type": "refresh"})

    def chat_delta_channel(self, job_id: str, username: str) -> _PayloadBroadcast:
        """The fragment channel for one authenticated user's turn."""
        return self.chat_deltas.setdefault(
            self.chat_channel_key(job_id, username), _PayloadBroadcast()
        )

    def publish_chat_delta(self, key: str, frame: dict[str, Any]) -> None:
        """Push one chat frame to that channel's streams; no channel means no delivery.

        The running turn's text is kept whether or not a stream is attached, so
        a tab that lost its connection mid-turn is caught up when it comes back.
        """
        message_id = frame.get("id")
        if isinstance(message_id, int) and isinstance(frame.get("delta"), str):
            held_id, held = self.chat_partials.get(key, (message_id, ""))
            self.chat_partials[key] = (
                message_id,
                held + frame["delta"] if held_id == message_id else frame["delta"],
            )
        else:
            self.chat_partials.pop(key, None)  # a change notice: the turn is over
        channel = self.chat_deltas.get(key)
        if channel is not None:
            channel.publish(frame)

    def chat_delta_publisher(
        self, job_id: str, username: str, message_id: int
    ) -> Callable[[str], None]:
        """The ``on_delta`` callable for one turn: fragments tagged with their row id."""
        key = self.chat_channel_key(job_id, username)
        # Claim the channel before the first fragment, so a browser stream that
        # subscribes after the turn started still has something to catch up
        # from, and drop the previous turn's text: this turn's buffer starts empty.
        self.chat_delta_channel(job_id, username)
        self.chat_partials.pop(key, None)
        return lambda delta: self.publish_chat_delta(
            key, {"id": message_id, "delta": delta}
        )

    @asynccontextmanager
    async def subscribe_chat_stream(
        self, job_id: str, username: str
    ) -> AsyncIterator[_PayloadSubscription]:
        """Claim, subscribe, replay any in-flight partial snapshot, and release."""
        key = self.chat_channel_key(job_id, username)
        # First statement, and no ``await`` between the claim and the subscribe:
        # ``chat_delta_channel`` is sync and ``subscribe()``'s ``__aenter__``
        # runs to its yield without awaiting, so no sibling stream's ``finally``
        # can observe this channel as listener-less and evict it in between.
        channel = self.chat_delta_channel(job_id, username)
        try:
            async with channel.subscribe() as subscription:
                held = self.chat_partials.get(key)
                if held and held[1]:
                    # One frame, not the deltas: a reconnect must not double the text.
                    subscription.queue.put_nowait({"id": held[0], "snapshot": held[1]})
                yield subscription
        finally:
            # Drop the channel only when the last subscriber has gone, and
            # nothing awaits in between. The partial text stays so a reconnect
            # mid-turn catches up instead of losing fragments published while
            # nobody was listening.
            if not channel.has_listeners and self.chat_deltas.get(key) is channel:
                self.chat_deltas.pop(key, None)

    # -- Locks, barriers, tasks, and abort signals --

    def get_chat_lock(self, key: str) -> asyncio.Lock:
        """Get or create a per-user chat processing lock."""
        if key not in self.chat_locks:
            self.chat_locks[key] = asyncio.Lock()
            self.chat_lock_refs[key] = 0
        return self.chat_locks[key]

    @asynccontextmanager
    async def hold_chat_lock(self, key: str) -> AsyncIterator[asyncio.Lock]:
        """Acquire the per-user chat lock without dropping waiters from the registry.

        Callers increment the refcount before ``acquire``, so a later
        ``get_chat_lock`` cannot replace the lock object while another task is
        queued on it.
        """
        lock = self.get_chat_lock(key)
        self.chat_lock_refs[key] = self.chat_lock_refs.get(key, 0) + 1
        try:
            async with lock:
                yield lock
        finally:
            refs = self.chat_lock_refs.get(key, 1) - 1
            if refs > 0:
                self.chat_lock_refs[key] = refs
            else:
                self.chat_lock_refs.pop(key, None)
                stored = self.chat_locks.get(key)
                if stored is lock and not lock.locked():
                    self.chat_locks.pop(key, None)

    def get_chat_job_barrier(self, job_id: str) -> asyncio.Lock:
        """Lock that serializes chat init/messages against job deletion."""
        if job_id not in self.chat_job_barriers:
            self.chat_job_barriers[job_id] = asyncio.Lock()
        return self.chat_job_barriers[job_id]

    def discard_idle_chat_job_barrier(self, job_id: str) -> None:
        """Drop unused per-job barriers so the registry cannot grow forever."""
        lock = self.chat_job_barriers.get(job_id)
        if lock is not None and not lock.locked():
            self.chat_job_barriers.pop(job_id, None)

    def raise_if_chat_job_deleted(self, job_id: str) -> None:
        if job_id in self.chat_jobs_deleting:
            raise HTTPException(status_code=404, detail="Job not found")

    @asynccontextmanager
    async def track_chat_job_task(self, job_id: str) -> AsyncIterator[None]:
        """Register the current task so job deletion can cancel in-flight chat work."""
        task = asyncio.current_task()
        if task is None:
            yield
            return
        self.chat_job_tasks.setdefault(job_id, set()).add(task)
        try:
            yield
        finally:
            remaining = self.chat_job_tasks.get(job_id)
            if remaining is not None:
                remaining.discard(task)
                if not remaining:
                    self.chat_job_tasks.pop(job_id, None)

    async def cancel_tracked_chat_job_tasks(self, job_id: str) -> None:
        """Cancel in-flight chat init/message tasks so deletion is not blocked."""
        current = asyncio.current_task()
        tasks = [
            task
            for task in tuple(self.chat_job_tasks.get(job_id, ()))
            if task is not current and not task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def get_chat_abort_signal(self, key: str) -> asyncio.Event:
        """Get or create an abort signal for a job:user chat."""
        if key not in self.chat_abort_signals:
            self.chat_abort_signals[key] = asyncio.Event()
        return self.chat_abort_signals[key]

    def cleanup_chat_state(self, key: str) -> None:
        """Remove the abort signal and finished partial buffer for a key.

        Per-user locks stay in ``chat_locks`` until ``hold_chat_lock`` refcount
        hits zero, so waiters keep the same lock object.
        """
        self.chat_abort_signals.pop(key, None)
        self.chat_partials.pop(key, None)
        channel = self.chat_deltas.get(key)
        if channel is not None and not channel.has_listeners:
            self.chat_deltas.pop(key, None)

    async def cleanup_deleted_job_chat_workspaces(self, job_id: str) -> bool:
        """Remove chat workspaces after a job delete, serialized with in-flight chat."""
        self.chat_jobs_deleting.add(job_id)
        try:
            await self.cancel_tracked_chat_job_tasks(job_id)
            async with self.get_chat_job_barrier(job_id):
                outcome = await self.host.cleanup_path_off_loop(
                    job_id,
                    chat_engine.get_chat_workspace(job_id),
                    partial(chat_engine.cleanup_chat_workspace, job_id),
                )
        except Exception:
            logger.warning(
                "Failed to cleanup chat workspace for %s", job_id, exc_info=True
            )
            return False
        finally:
            for key in [k for k in self.chat_cleared_pr_prompts if k[0] == job_id]:
                self.chat_cleared_pr_prompts.discard(key)
            self.chat_jobs_deleting.discard(job_id)
            self.chat_job_tasks.pop(job_id, None)
            self.discard_idle_chat_job_barrier(job_id)
        return outcome is CleanupOutcome.CLEAN

    # -- Preparation phase & handshake tracking --

    def set_chat_prep_phase(
        self, job_id: str, username: str, phase: str, detail: str = ""
    ) -> None:
        """Record the current chat workspace-preparation phase and notify listeners."""
        self.chat_prep_phases[f"{job_id}:{username}"] = {
            "phase": phase,
            "detail": detail,
        }
        self._call_notify_chat_changed(job_id, username=username)

    def clear_chat_prep_phase(self, job_id: str, username: str) -> None:
        """Drop the preparation phase once init finished (or failed)."""
        self.chat_prep_phases.pop(f"{job_id}:{username}", None)

    def live_chat_prep_phase(self, key: str) -> dict[str, Any]:
        """The phase a client may act on; a live preparation always has one."""
        return self.chat_prep_phases.get(key) or {"phase": "preparing", "detail": ""}

    def end_chat_preparation(
        self, job_id: str, username: str, task: asyncio.Task[Any] | None
    ) -> None:
        """Drop a finished preparation's registry entry and phase — only its own."""
        key = f"{job_id}:{username}"
        entry = self.chat_prep_tasks.get(key)
        if entry is None or entry.task is not task:
            return
        self.chat_prep_tasks.pop(key, None)
        self.clear_chat_prep_phase(job_id, username)

    def settle_chat_preparation(
        self,
        job_id: str,
        username: str,
        handshake: ChatInitHandshake,
        task: asyncio.Task[Any],
    ) -> None:
        """Settle every exit a preparation can take, then end it."""
        if not handshake.settled.is_set() and not task.cancelled():
            handshake.error = task.exception()
        handshake.settled.set()
        self.end_chat_preparation(job_id, username, task)

    def refuse_while_preparing(self, job_id: str, username: str) -> None:
        """Answer ``425`` while a preparation owns this job's workspace."""
        key = f"{job_id}:{username}"
        if self.chat_prep_tasks.get(key) is None:
            return
        phase = self.live_chat_prep_phase(key)
        label = phase["phase"] + (f" {phase['detail']}" if phase.get("detail") else "")
        raise HTTPException(
            status_code=425, detail=_CHAT_PREPARING_DETAIL.format(phase=label)
        )

    # -- Tool fingerprint tracking --

    @staticmethod
    def chat_tool_fingerprint(
        targets: tuple[str, ...],
        tools: list[dict[str, Any]],
        *,
        pr_targets: tuple[str, ...] = (),
        pr_repos: tuple[str, ...] = (),
        gitlab_issue_repos: tuple[str, ...] = (),
        pr_prompt_paths: tuple[Path | str, ...] = (),
    ) -> tuple[str, ...]:
        """The creation-time tool set a resumed chat session has to match."""
        parts: list[str] = list(targets)
        for target in pr_targets:
            parts.append(f"pr:{target}")
        for repo in pr_repos:
            parts.append(f"pr-repo:{repo}")
        for repo in gitlab_issue_repos:
            parts.append(f"gl-issue-repo:{repo}")
        for path in pr_prompt_paths:
            parts.append(f"pr-prompt:{path}")
        if any(tool.get("name", "").startswith("graft_") for tool in tools):
            parts.append(_GRAPH_TOOL_FINGERPRINT)
        return tuple(parts)

    async def _clone_job_chat_repos(
        self,
        *,
        workspace: Path,
        job_id: str,
        username: str,
        decrypted_params: dict[str, Any],
        github_token: str,
        user_tokens: dict[str, str],
        settings: Settings,
        on_repo: Callable[[str], None] | None = None,
        failed: list[str] | None = None,
        pr_prompt_override: str | None = None,
    ) -> bool:
        """Clone job chat repos (tests, analysis, and PR repos) and sync workspace prompt."""
        personal_github_token = str(user_tokens.get("github_token") or "").strip()
        personal_gitlab_token = (
            str(user_tokens.get("gitlab_token") or "").strip()
            if settings.gitlab_url
            else ""
        )

        if pr_prompt_override is not None:
            self.set_chat_pr_prompt_cleared(
                job_id, username, not pr_prompt_override.strip()
            )
        effective_pr_prompt: str | None = pr_prompt_override
        if (
            effective_pr_prompt is None
            and (job_id, username) in self.chat_cleared_pr_prompts
        ):
            effective_pr_prompt = ""

        clone_kwargs: dict[str, Any] = {"user_repo_token": github_token}
        if on_repo is not None:
            clone_kwargs["on_repo"] = on_repo
        if failed is not None:
            clone_kwargs["failed"] = failed
        optional_kwargs: dict[str, Any] = {}
        if personal_github_token:
            optional_kwargs["user_github_token"] = personal_github_token
        if personal_gitlab_token:
            optional_kwargs["user_gitlab_token"] = personal_gitlab_token
        if effective_pr_prompt is not None:
            optional_kwargs["pr_prompt"] = effective_pr_prompt
        if optional_kwargs:
            params = inspect.signature(chat_engine.clone_chat_repos).parameters
            accepts_var_kw = any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            for k, v in optional_kwargs.items():
                if accepts_var_kw or k in params:
                    clone_kwargs[k] = v
        return await chat_engine.clone_chat_repos(
            workspace, decrypted_params, **clone_kwargs
        )

    async def _prepare_job_chat_tooling(
        self,
        *,
        job_id: str,
        username: str,
        workspace: Path,
        decrypted_params: dict[str, Any],
        settings: Settings,
        user_tokens: dict[str, str],
        jira_email: str,
        jira_token: str,
        jira_connection: JiraConnection | None,
        github_token: str,
        github_repo: str,
        refuse_storage_fault: bool = False,
    ) -> dict[str, Any]:
        """Build job-chat custom tools, issue/PR capability state, prompt paths, and fingerprint."""
        has_profile = await self.host.account_has_profile(username)

        issue_repos = tuple(sorted(self.host.job_issue_repo_slugs(decrypted_params)[1]))
        gitlab_issue_repos = tuple(
            sorted(
                self.host.job_gitlab_repo_slugs(decrypted_params, settings.gitlab_url)[
                    1
                ]
            )
        )
        gh_pr_repos = self.host.job_pr_repo_slugs(
            decrypted_params,
            settings,
            "github",
        )
        gl_pr_repos = self.host.job_pr_repo_slugs(
            decrypted_params,
            settings,
            "gitlab",
        )
        pr_repos = tuple(dict.fromkeys((*gh_pr_repos, *gl_pr_repos)))

        tracker_targets, tracker_unavailable = self.host.chat_tracker_state(
            settings,
            user_tokens,
            github_repo_available=bool(issue_repos),
            gitlab_repo_available=bool(gitlab_issue_repos),
            has_profile=has_profile,
            job_chat=True,
        )
        pr_targets, pr_unavailable = self.host.chat_pr_state(
            settings,
            user_tokens,
            github_repo_available=bool(gh_pr_repos),
            gitlab_repo_available=bool(gl_pr_repos),
            has_profile=has_profile,
            job_chat=True,
        )
        pr_prompt_paths = tuple(
            chat_engine.discover_workspace_pr_prompt_paths(workspace)
        )
        workspace_repos = tuple(
            sorted(await asyncio.to_thread(graft_http.cloned_graph_roots, workspace))
        )

        auth_kwargs: dict[str, Any] = (
            {"refuse_storage_fault": True} if refuse_storage_fault else {}
        )
        auth_header = await self.host.create_ai_auth_header(username, **auth_kwargs)
        custom_tools: list[dict[str, Any]] = []
        if auth_header:
            server_url = self.host.build_internal_server_url()
            custom_tools = chat_engine.build_chat_custom_tools(
                server_url=server_url,
                auth_token=auth_header.removeprefix("Bearer ").strip(),
                job_id=job_id,
                jira_cloud_url=settings.jira_cloud_url,
                jira_server_url=settings.jira_server_url,
                jira_email=jira_email,
                jira_token=jira_token,
                github_token=github_token,
                github_repo=github_repo,
                jira_connection=jira_connection,
                tracker_targets=tracker_targets,
                issue_repos=issue_repos,
                gitlab_issue_repos=gitlab_issue_repos,
                pr_targets=pr_targets,
                pr_repos=pr_repos,
            )
        else:
            logger.warning(
                "Chat: internal tools token unavailable for %s — tools unavailable",
                username,
            )

        self.raise_if_chat_job_deleted(job_id)
        session = await session_tools.build_session_tools(
            builtin=list(CHAT_BUILTIN_TOOLS),
            custom_base=custom_tools,
            workspace=workspace,
            job_id=job_id,
            # The graph is built off-turn, never blocking init or turns.
            wait_for_index=False,
        )
        custom_tools = session.custom
        tool_fingerprint = self.chat_tool_fingerprint(
            tracker_targets,
            custom_tools,
            pr_targets=pr_targets,
            pr_repos=pr_repos,
            gitlab_issue_repos=gitlab_issue_repos,
            pr_prompt_paths=pr_prompt_paths,
        )
        return {
            "custom_tools": custom_tools,
            "tool_fingerprint": tool_fingerprint,
            "tracker_unavailable": tracker_unavailable,
            "issue_repos": issue_repos,
            "gitlab_issue_repos": gitlab_issue_repos,
            "pr_unavailable": pr_unavailable,
            "pr_repos": pr_repos,
            "pr_prompt_paths": pr_prompt_paths,
            "workspace_repos": workspace_repos,
        }

    def enable_tools_for_session(
        self, session_id: str | None, targets: tuple[str, ...]
    ) -> str | None:
        """The session to resume, or ``None`` when its tools are out of date."""
        if not session_id:
            return None
        known = self.chat_session_tracker_targets.get(session_id)
        if known is None:
            self.chat_session_tracker_targets[session_id] = targets
            return session_id
        if known == targets:
            return session_id
        if (
            _GRAPH_TOOL_FINGERPRINT in known
            and _GRAPH_TOOL_FINGERPRINT not in targets
            and tuple(item for item in known if item != _GRAPH_TOOL_FINGERPRINT)
            == targets
        ):
            logger.info(
                "Chat: no graph tools this turn (%s); keeping session %s rather than "
                "rebuilding it — the graph read is inconclusive while a build runs",
                targets,
                session_id,
            )
            return session_id
        logger.info(
            "Chat: tool set changed (%s -> %s); starting a fresh session instead of "
            "resuming %s",
            known,
            targets,
            session_id,
        )
        return None

    def remember_chat_session_tools(
        self, session_id: str | None, targets: tuple[str, ...]
    ) -> None:
        """Record the tracker/graph tools a fresh chat session was created with."""
        if not session_id:
            return
        if len(self.chat_session_tracker_targets) > 512:
            self.chat_session_tracker_targets.clear()
        self.chat_session_tracker_targets[session_id] = targets

    # -- Workspace helpers & off-turn indexing --

    def build_ci_workspace_params(
        self, decrypted_params: dict[str, Any], result_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Build params dict for CI chat workspace setup from stored request params."""
        return {
            **decrypted_params,
            "job_name": result_data.get("job_name", ""),
            "build_number": self.host.resolve_display_build_id(result_data),
            "analysis_type": decrypted_params.get(
                "analysis_type", result_data.get("analysis_type", "jenkins")
            ),
        }

    def schedule_chat_index(
        self,
        workspace: Path,
        repos: dict[str, Path] | None = None,
        job_id: str = "",
        deadline: float | None = None,
    ) -> None:
        """Start a chat's graph build in the background and return at once."""
        session_tools.schedule_workspace_index(
            workspace, job_id=job_id, repos=repos, deadline=deadline
        )

    @staticmethod
    def chat_workspace_unknown_message(job_id: str, username: str) -> str:
        """What to tell a user whose chat workspace could not be established."""
        return (
            "The chat workspace could not be prepared: "
            f"{chat_engine.get_chat_workspace(job_id, username)} is still in use by a running "
            "workspace build, or a cleanup could not delete all of it. Wait for the "
            "build to finish and try again. If it keeps failing, an administrator has "
            "to remove that directory."
        )

    async def enter_chat_workspace(
        self, job_id: str, username: str, what: str
    ) -> Path | None:
        """Create the chat workspace under its path lock, or ``None`` if it cannot be."""
        try:
            async with chat_engine.chat_workspace_lock(job_id, username):
                return chat_engine.ensure_chat_workspace(job_id, username=username)
        except PathStateUnknown:
            logger.warning(
                "%s blocked by an unestablished workspace for job %s, user %s",
                what,
                job_id,
                username,
            )
            return None

    # -- Session selection, availability, versioning, and history reads --

    async def normalize_and_validate_ai_params(
        self,
        ai_provider: str | None,
        ai_model: str | None,
        *,
        username: str,
    ) -> ai_catalog.ResolvedAiSelection | None:
        """Normalize and validate AI provider/model from request body."""
        provider_raw = (ai_provider or "").strip()
        provider = (normalize_provider(provider_raw) or None) if provider_raw else None
        model = (ai_model or "").strip() or None
        if (provider and not model) or (model and not provider):
            raise HTTPException(
                status_code=422,
                detail="Both ai_provider and ai_model are required when either is set",
            )
        if provider and model:
            return await self.host.validate_catalog_selection(
                provider, model, username=username
            )
        return None

    async def validate_chat_selection(
        self, body: ChatInitRequest, username: str
    ) -> ai_catalog.ResolvedAiSelection:
        """Validate the chosen pair as this user, never as the analysis job."""
        selection = await self._call_normalize_and_validate_ai_params(
            body.ai_provider,
            body.ai_model,
            username=username,
        )
        if selection is None:
            raise HTTPException(
                status_code=422, detail="Select an AI provider and model"
            )
        source = selection.credential_source
        if source == "server":
            try:
                await ai_catalog.check_server_provider_grant(
                    username, selection.provider, selection.model
                )
            except ai_client.InactiveServerProviderError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        elif source != "user":
            raise HTTPException(
                status_code=422, detail="Chat credential source unavailable"
            )
        logger.debug(
            "Chat selection validated for user=%s provider=%s source=%s",
            username,
            selection.provider,
            source,
        )
        return selection

    async def available_chat_session(
        self, job_id: str, username: str, session: Any = _UNSET_SESSION
    ) -> dict[str, str] | None:
        """Describe only a session the current owner can still use."""
        active = (
            await storage.get_latest_chat_session(job_id, username)
            if session is _UNSET_SESSION
            else session
        )
        if not active:
            return None
        try:
            source = await storage.get_ai_session_source(
                active["session_id"], username, active["ai_provider"]
            )
            if source == "server":
                try:
                    await ai_catalog.check_server_provider_grant(
                        username, active["ai_provider"], active["ai_model"]
                    )
                except ValueError:
                    return None
            elif source == "user":
                if (
                    await ai_client.provider_accepts_user_keys(active["ai_provider"])
                    is False
                ):
                    return None
                from pi_sidecar_client import _validate_api_key

                key, generation = await storage.get_user_ai_credential_with_generation(
                    username, active["ai_provider"]
                )
                if not key or generation is None or _validate_api_key(key):
                    return None
            else:
                return None
        except ValueError, LookupError, OSError:
            logger.debug("Chat session unavailable for user=%s", username)
            return None
        session_thinking = ai_client.normalize_thinking_level(
            active.get("thinking_level")
        )
        if source == "server":
            ceiling = await ai_client.free_model_thinking_ceiling(
                username, "server", raise_on_error=True
            )
            if (
                ceiling is not None
                and not await ai_client.is_session_allowed_under_free_cap(
                    active["session_id"], ceiling, raise_on_error=True
                )
            ):
                logger.info(
                    "Chat session retired for user=%s: session=%s ineligible under free cap=%s",
                    username,
                    active["session_id"],
                    ceiling,
                )
                return None
        payload = {
            "ai_provider": active["ai_provider"],
            "ai_model": active["ai_model"],
            "credential_source": source,
        }
        if session_thinking != ai_client.DEFAULT_THINKING_LEVEL:
            payload["thinking_level"] = session_thinking
        return payload

    async def _check_chat_thinking_level(
        self,
        conversation_id: str,
        username: str,
        ai_provider: str,
        ai_model: str,
        credential_source: str,
        raw_thinking_level: str | None,
    ) -> None:
        """Reject explicit thinking_level changes on an already-active chat session.

        Omitting ``thinking_level`` (``None``) reuses the active session cleanly,
        and repeating the same request when pi-sidecar clamped the level (e.g.
        non-reasoning model or unsupported upper tier) does not trigger a 409.
        """
        if raw_thinking_level is None:
            return
        active_row = await storage.get_latest_chat_session(conversation_id, username)
        active_thinking = ai_client.normalize_thinking_level(
            (active_row or {}).get("thinking_level")
        )
        stored_requested = (active_row or {}).get("requested_thinking_level") or ""
        requested_thinking = await ai_client.effective_thinking_level_for_call(
            username,
            ai_provider,
            ai_model,
            credential_source,
            raw_thinking_level,
        )
        if requested_thinking == active_thinking:
            return
        if stored_requested and requested_thinking == stored_requested:
            return
        if (
            active_thinking == ai_client.DEFAULT_THINKING_LEVEL
            and ai_client._catalog_model_reasoning(ai_provider, ai_model) is False
        ):
            return
        raise HTTPException(status_code=409, detail=_CHAT_PAIR_CONFLICT_DETAIL)

    async def current_chat_choice(
        self, job_id: str, username: str
    ) -> tuple[dict[str, Any], str]:
        """Load the selected session and its persisted credential source."""
        active = await storage.get_latest_chat_session(job_id, username)
        if not active:
            raise HTTPException(
                status_code=409, detail="Start a new chat session first"
            )
        try:
            source = await storage.get_ai_session_source(
                active["session_id"], username, active["ai_provider"]
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=409, detail="Chat session unavailable; start a new chat"
            ) from exc
        if source not in ("user", "server"):
            raise HTTPException(
                status_code=409, detail="Chat session unavailable; start a new chat"
            )
        return active, source

    async def check_chat_session_choice(
        self,
        job_id: str,
        username: str,
        provider: str,
        model: str,
        source: str | None,
        *,
        allow_empty: bool = False,
    ) -> tuple[str, str]:
        """Pin chat turns to the last Start's owner, model and credential source."""
        if allow_empty and not await self.available_chat_session(job_id, username):
            return "", ""
        active, active_source = await self.current_chat_choice(job_id, username)
        if (provider, model) != (active["ai_provider"], active["ai_model"]) or (
            source is not None and source != active_source
        ):
            raise HTTPException(
                status_code=409,
                detail=_CHAT_PAIR_CONFLICT_DETAIL,
            )
        return active["session_id"], active_source

    async def resolve_chat_credentials(
        self, decrypted_params: dict[str, Any], username: str
    ) -> tuple[str, str, JiraConnection | None, str, str]:
        """Resolve user-scoped Jira and GitHub credentials for chat."""
        settings = self.host.get_settings()
        user_tokens = await storage.get_user_tokens(username)

        github_repo = ""
        tests_repo_url = decrypted_params.get("tests_repo_url", "")
        if tests_repo_url:
            match = re.search(
                r"github\.com[/:]([^/]+/[^/]+?)(?:\.git)?/?$", str(tests_repo_url)
            )
            if match:
                github_repo = match.group(1)

        # User-scoped credentials only — never job-stored or server deployment tokens
        jira_email = user_tokens.get("jira_email", "")
        jira_token = user_tokens.get("jira_token", "")
        jira_sa_token = user_tokens.get("jira_sa_token", "")
        github_token = (user_tokens.get("github_token") or "").strip()

        jira_connection: JiraConnection | None = None
        if jira_token or jira_sa_token:
            regular_token = jira_token.strip()
            sa_secret = jira_sa_token.strip()
            atst_token = ""
            sa_kind = classify_jira_secret(sa_secret)
            token_kind = classify_jira_secret(regular_token)
            if sa_kind == "atst":
                atst_token = sa_secret
                sa_secret = ""
            elif not sa_kind and token_kind:
                if token_kind == "oauth":
                    sa_secret = regular_token
                else:
                    atst_token = regular_token
                regular_token = ""
            jira_connection = resolve_jira_connection_from_params(
                jira_cloud_url=settings.jira_cloud_url,
                jira_server_url=settings.jira_server_url,
                jira_email=jira_email,
                jira_token=regular_token,
                jira_oauth_client_secret=sa_secret,
                atlassian_oauth_client_id=str(settings.atlassian_oauth_client_id or ""),
                atlassian_oauth_cloud_id=str(settings.atlassian_oauth_cloud_id or ""),
                jira_site_url=str(settings.jira_site_url or ""),
                jira_atst_token=atst_token,
                jira_cloud_ssl_verify=settings.jira_cloud_ssl_verify,
                jira_server_ssl_verify=settings.jira_server_ssl_verify,
                jira_oauth_ssl_verify=settings.jira_oauth_ssl_verify,
            )
            if jira_connection.mode == "none":
                jira_connection = _JIRA_CHAT_SELECTION_FAILED
            else:
                if jira_connection.mode in ("sa", "atst"):
                    try:
                        jira_connection = await complete_jira_connection(
                            jira_connection
                        )
                    except JiraOAuthMintError as exc:
                        logger.warning(
                            "Chat credentials: %s; Jira tools unavailable", exc
                        )
                        jira_connection = _JIRA_CHAT_SELECTION_FAILED
                if jira_connection.mode != "none" and not jira_connection.api_base:
                    logger.warning(
                        "Chat credentials: could not resolve the selected Jira "
                        "method's API base; Jira tools unavailable"
                    )
                    jira_connection = _JIRA_CHAT_SELECTION_FAILED

        return (
            jira_email,
            jira_token,
            jira_connection,
            github_token,
            github_repo,
        )

    @staticmethod
    def chat_session_version(job_id: str, username: str, session_id: str | None) -> str:
        """Opaque, scoped version for conditional chat clears; never expose session IDs."""
        payload = json.dumps([job_id, username, session_id], separators=(",", ":"))
        return hmac.new(
            get_hmac_secret().encode(), payload.encode(), hashlib.sha256
        ).hexdigest()

    async def current_chat_session_version(self, job_id: str, username: str) -> str:
        active = await storage.get_latest_chat_session(job_id, username)
        return self.chat_session_version(
            job_id, username, active["session_id"] if active else None
        )

    async def require_chat_clear_version(
        self, job_id: str, username: str, supplied: str
    ) -> None:
        """Call while holding the per-user chat lock shared with Start."""
        current = await self.current_chat_session_version(job_id, username)
        if not supplied or not hmac.compare_digest(supplied, current):
            logger.info("Chat clear conflict for job %s, user %s", job_id, username)
            raise HTTPException(
                status_code=409,
                detail="Chat session changed; refresh history before clearing",
            )

    async def read_chat_history_payload(
        self, job_id: str, username: str, *, limit: int, offset: int
    ) -> dict[str, Any]:
        """Read chat history from one SQLite WAL snapshot without blocking on chat locks.

        Active turns and workspace preparations hold ``hold_chat_lock`` across
        multi-minute AI calls and git clones. Acquiring that lock here blocked
        ``GET /api/chat/{job_id}`` and ``GET /api/admin/chat`` until reverse
        proxies returned 504 Gateway Time-out. ``get_chat_history_snapshot``
        pins a single WAL read transaction so messages, total, active_session,
        and version stay consistent while reads return immediately.
        """
        messages, total, session = await storage.get_chat_history_snapshot(
            job_id, limit=limit, offset=offset, username=username
        )
        # Filter out hidden init messages (empty content + completed status,
        # used for session_id storage). Keep pending/failed rows even if empty.
        messages = [
            {k: v for k, v in m.items() if k != "session_id"}
            for m in messages
            if m.get("content") or m.get("status") in ("pending", "failed")
        ]
        active = await self.available_chat_session(job_id, username, session=session)
        version = self.chat_session_version(
            job_id, username, session["session_id"] if session else None
        )
        return {
            "messages": messages,
            "total": total,
            "active_session": active,
            "active_session_version": version,
        }

    # -- Failure rows, warnings, and session revocation --

    async def fail_chat_assistant_placeholder(
        self,
        assistant_msg_id: int,
        job_id: str,
        username: str,
        content: str,
    ) -> None:
        """Best-effort: mark a pending assistant row failed so it is never left pending."""
        try:
            await storage.update_chat_message_content(assistant_msg_id, content)
            await storage.update_chat_message_status(assistant_msg_id, "failed")
            self._call_notify_chat_changed(job_id, username=username)
        except Exception:
            logger.exception(
                "Failed to update error status for chat msg %d",
                assistant_msg_id,
            )

    async def store_chat_turn_warning(
        self, job_id: str, username: str, warnings: Sequence[str]
    ) -> None:
        """Best-effort: record an accepted-but-incomplete turn as a visible notice."""
        if not warnings:
            return
        try:
            await self.host.post_server_notice(
                conversation=job_id,
                username=username,
                content=(
                    "This reply may be incomplete — the AI provider reported: "
                    + "; ".join(warnings)
                ),
            )
        except Exception:
            logger.exception("Failed to store the turn warning for %s", job_id)

    async def chat_prep_failure_row(
        self, job_id: str, username: str, sentence: str
    ) -> None:
        """One failed assistant row carrying a constant, redacted sentence."""
        try:
            await storage.add_chat_message(
                job_id=job_id,
                role="assistant",
                content=sentence,
                username=username,
                status="failed",
            )
        except Exception:
            logger.exception(
                "Chat preparation could not record its failed row for job %s, user %s",
                job_id,
                username,
            )

    async def discard_unsaved_chat_response(
        self,
        message_id: int,
        job_id: str,
        username: str,
        provider: str,
        session_id: str | None,
        label: str,
    ) -> None:
        """Revoke an unsaved response and fail only an open placeholder."""
        if session_id:
            await self._call_discard_unsaved_ai_session(session_id, username, provider)
        logger.info(
            "%s: discarded response for message %d (stale credentials or closed placeholder)",
            label,
            message_id,
        )
        if await storage.fail_pending_chat_message(
            message_id, "AI credentials changed during processing. Please try again."
        ):
            self._call_notify_chat_changed(job_id, username=username)

    async def discard_unsaved_ai_session(
        self, session_id: str, username: str, provider: str
    ) -> None:
        """Tombstone an owned unsaved session before best-effort sidecar deletion."""
        if await storage.revoke_ai_session_source(
            session_id, username=username, provider=provider
        ):
            await self._call_revoke_ai_sessions([session_id])

    async def revoke_ai_sessions(self, sessions: list[str]) -> None:
        """Delete revoked sessions without racing a replacement using the same ID."""
        from pi_sidecar_client import get_sidecar_client

        cleanup_state = _REVOKED_CLEANUP_STATE.get()
        deadline: float | None = cleanup_state[0] if cleanup_state is not None else None

        async def _delete_with_timeout(sid: str) -> None:
            timeout = _REVOKED_SESSION_DELETE_TIMEOUT_SECONDS
            if deadline is not None:
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                timeout = min(timeout, remaining)
            # shortcut: timeout assumes delete_session honors CancelledError; upgrade to detached task if a shielding client is ever introduced
            await asyncio.wait_for(
                get_sidecar_client().delete_session(sid),
                timeout=timeout,
            )

        attempted = 0
        for session_id in sessions:
            if deadline is not None and _time.monotonic() >= deadline:
                if cleanup_state is not None:
                    cleanup_state[1] = True
                break
            try:
                await storage.delete_revoked_ai_session(
                    session_id,
                    _delete_with_timeout,
                )
            except Exception:
                logger.exception("Failed to delete revoked AI session", exc_info=False)
            attempted += 1
            if cleanup_state is not None:
                cleanup_state[2] = session_id
        if attempted:
            logger.info("Revoked %d AI sessions", attempted)

    async def cleanup_revoked_ai_sessions(self) -> None:
        """Retry claimable tombstones left by failed sidecar deletions in bounded batches."""
        deadline = _time.monotonic() + _REVOKED_SESSION_CLEANUP_MAX_SECONDS
        started_after = self._revoked_cleanup_cursor
        after_session_id = started_after
        wrapped = False
        while _time.monotonic() < deadline:
            batch = await storage.list_revoked_ai_sessions(
                limit=_REVOKED_SESSION_CLEANUP_BATCH_SIZE,
                after_session_id=after_session_id,
                claimable_only=True,
            )
            if not batch:
                if started_after is not None and not wrapped:
                    after_session_id = None
                    wrapped = True
                    self._revoked_cleanup_cursor = None
                    continue
                self._revoked_cleanup_cursor = None
                break
            hit_start = False
            if wrapped and started_after is not None:
                hit_start = any(sid >= started_after for sid in batch)
                batch = [sid for sid in batch if sid <= started_after]
                if not batch:
                    self._revoked_cleanup_cursor = None
                    break
            cleanup_state: list[Any] = [deadline, False, None]
            token = _REVOKED_CLEANUP_STATE.set(cleanup_state)
            try:
                await self._call_revoke_ai_sessions(batch)
            finally:
                _REVOKED_CLEANUP_STATE.reset(token)
            if cleanup_state[1]:
                if cleanup_state[2] is not None:
                    self._revoked_cleanup_cursor = cleanup_state[2]
                break
            after_session_id = batch[-1]
            if hit_start:
                self._revoked_cleanup_cursor = None
                break
            if len(batch) < _REVOKED_SESSION_CLEANUP_BATCH_SIZE:
                if started_after is not None and not wrapped:
                    after_session_id = None
                    wrapped = True
                    self._revoked_cleanup_cursor = None
                else:
                    self._revoked_cleanup_cursor = None
                    break
            else:
                self._revoked_cleanup_cursor = after_session_id
            await asyncio.sleep(0)

    # -- Shared credential scoping and session persistence for init & turns --

    @staticmethod
    async def _credential_generation_for_source(
        username: str, ai_provider: str, credential_source: str
    ) -> int | None:
        """Resolve the user's credential generation for user-keyed sessions."""
        if credential_source == "server":
            return None
        return await storage.get_user_ai_credential_generation(username, ai_provider)

    @asynccontextmanager
    async def _scoped_chat_init_context(
        self, username: str, ai_provider: str, credential_source: str
    ) -> AsyncIterator[int | None]:
        """Resolve credential generation and bind initiator username context."""
        credential_generation = await self._credential_generation_for_source(
            username, ai_provider, credential_source
        )
        with ai_catalog.scoped_ai_context(username):
            yield credential_generation

    async def _persist_init_session(
        self,
        *,
        conversation_id: str,
        username: str,
        ai_provider: str,
        ai_model: str,
        session_id: str | None,
        credential_generation: int | None,
        tool_fingerprint: tuple[str, ...],
        thinking_level: str = ai_client.DEFAULT_THINKING_LEVEL,
        requested_thinking_level: str | None = None,
    ) -> str | None:
        if not session_id:
            return session_id
        self.remember_chat_session_tools(session_id, tool_fingerprint)
        saved = await storage.add_chat_message(
            job_id=conversation_id,
            role="assistant",
            content="",
            username=username,
            ai_provider=ai_provider,
            ai_model=ai_model,
            session_id=session_id,
            status="completed",
            credential_generation=credential_generation,
            thinking_level=thinking_level,
            requested_thinking_level=requested_thinking_level or "",
        )
        if not saved:
            await self._call_discard_unsaved_ai_session(
                session_id, username, ai_provider
            )
            return None
        return session_id

    # -- Job chat initialization (async background preparation + handshake) --

    async def init_job_chat_under_barrier(
        self,
        job_id: str,
        username: str,
        body: ChatInitRequest,
        *,
        handshake: ChatInitHandshake | None = None,
    ) -> dict[str, Any]:
        """Run job-chat preflight inline and workspace preparation under the chat lock."""
        self.raise_if_chat_job_deleted(job_id)
        stored = await self.host.get_result(job_id, strip_sensitive=False)
        if not stored or not stored.get("result"):
            raise HTTPException(status_code=404, detail="Job not found")
        result_data = stored["result"]
        params = result_data.get("request_params", {})
        selection = await self._call_validate_chat_selection(body, username)
        ai_provider, ai_model = selection.as_pair()
        credential_source = selection.credential_source
        raw_thinking = getattr(body, "thinking_level", None)
        thinking_level = await ai_client.effective_thinking_level_for_call(
            username,
            ai_provider,
            ai_model,
            credential_source,
            raw_thinking,
        )
        existing_session_id, _ = await self._call_check_chat_session_choice(
            job_id,
            username,
            ai_provider,
            ai_model,
            credential_source,
            allow_empty=True,
        )
        if existing_session_id:
            await self._check_chat_thinking_level(
                job_id,
                username,
                ai_provider,
                ai_model,
                credential_source,
                raw_thinking,
            )

        self.raise_if_chat_job_deleted(job_id)
        workspace = await self._call_enter_chat_workspace(job_id, username, "Chat init")
        if workspace is None:
            raise HTTPException(
                status_code=409,
                detail=self.chat_workspace_unknown_message(job_id, username),
            )

        decrypted_params: dict[str, Any] = {}
        try:
            decrypted_params = decrypt_sensitive_fields(dict(params))
        except Exception:
            logger.warning(
                "Failed to decrypt request_params for chat init", exc_info=True
            )

        settings = self.host.get_settings()

        pr_prompt_override = getattr(body, "pr_prompt", None)

        (
            jira_email,
            jira_token,
            jira_connection,
            github_token,
            github_repo,
        ) = await self._call_resolve_chat_credentials(decrypted_params, username)

        # Preflight is over: the caller can answer 202, everything below is slow.
        if handshake is not None:
            handshake.started = True
            handshake.settled.set()

        async with self.hold_chat_lock(f"{job_id}:{username}"):
            session_id: str | None = existing_session_id
            self.raise_if_chat_job_deleted(job_id)
            user_tokens = await storage.get_user_tokens(username)
            failed_repos: list[str] = []
            await self._clone_job_chat_repos(
                workspace=workspace,
                job_id=job_id,
                username=username,
                decrypted_params=decrypted_params,
                github_token=github_token,
                user_tokens=user_tokens,
                settings=settings,
                on_repo=lambda name: self._call_set_chat_prep_phase(
                    job_id, username, "cloning", name
                ),
                failed=failed_repos,
                pr_prompt_override=pr_prompt_override,
            )
            repos_available = bool(
                await asyncio.to_thread(graft_http.cloned_graph_roots, workspace)
            )
            self.raise_if_chat_job_deleted(job_id)
            self._call_set_chat_prep_phase(job_id, username, "fetching_build_data")
            ci_build_data_available = await self.host.setup_ci_workspace(
                workspace,
                self.build_ci_workspace_params(decrypted_params, result_data),
                github_token=github_token,
                settings=settings,
            )
            self.raise_if_chat_job_deleted(job_id)
            previous_row = await storage.get_latest_chat_session(job_id, username)
            previous_session_id = (
                previous_row["session_id"]
                if previous_row and previous_row.get("session_id")
                else None
            )
            if not await self.available_chat_session(job_id, username):
                tooling = await self._prepare_job_chat_tooling(
                    job_id=job_id,
                    username=username,
                    workspace=workspace,
                    decrypted_params=decrypted_params,
                    settings=settings,
                    user_tokens=user_tokens,
                    jira_email=jira_email,
                    jira_token=jira_token,
                    jira_connection=jira_connection,
                    github_token=github_token,
                    github_repo=github_repo,
                    refuse_storage_fault=True,
                )
                async with self._scoped_chat_init_context(
                    username, ai_provider, credential_source
                ) as credential_generation:
                    self._call_set_chat_prep_phase(job_id, username, "starting_session")
                    session_id = await chat_engine.init_chat_session(
                        job_id=job_id,
                        job_name=result_data.get("job_name", "unknown"),
                        build_number=self.host.resolve_display_build_id(result_data),
                        ai_provider=ai_provider,
                        ai_model=ai_model,
                        repo_path=workspace,
                        custom_tools=tooling["custom_tools"],
                        repos_available=repos_available,
                        ci_build_data_available=ci_build_data_available,
                        issue_repos=tooling["issue_repos"],
                        gitlab_issue_repos=tooling["gitlab_issue_repos"],
                        tracker_unavailable=tooling["tracker_unavailable"],
                        pr_unavailable=tooling["pr_unavailable"],
                        pr_repos=tooling["pr_repos"],
                        pr_prompt_paths=tooling["pr_prompt_paths"],
                        workspace_repos=tooling["workspace_repos"],
                        pinned_credential_source=credential_source,
                        thinking_level=thinking_level,
                    )
                if job_id in self.chat_jobs_deleting and session_id:
                    await self._call_discard_unsaved_ai_session(
                        session_id, username, ai_provider
                    )
                self.raise_if_chat_job_deleted(job_id)
                applied_thinking = (
                    ai_client.get_session_thinking_level(session_id) or thinking_level
                )
                session_id = await self._persist_init_session(
                    conversation_id=job_id,
                    username=username,
                    ai_provider=ai_provider,
                    ai_model=ai_model,
                    session_id=session_id,
                    credential_generation=credential_generation,
                    tool_fingerprint=tooling["tool_fingerprint"],
                    thinking_level=applied_thinking,
                    requested_thinking_level=thinking_level,
                )
                if (
                    session_id
                    and previous_session_id
                    and previous_session_id != session_id
                ):
                    await self._revoke_superseded_chat_session(previous_session_id)
                welcome_text = chat_engine.build_welcome_message(
                    job_name=result_data.get("job_name", "unknown"),
                    build_number=self.host.resolve_display_build_id(result_data),
                    repos_available=repos_available,
                    ci_build_data_available=ci_build_data_available,
                    jira_available=bool(jira_connection),
                    github_available=bool(github_token and github_repo),
                )
                if session_id:
                    await storage.delete_chat_welcome_messages(job_id, username)
                    await storage.add_chat_message(
                        job_id=job_id,
                        role="assistant",
                        content=welcome_text,
                        username=username,
                        status="completed",
                    )

        if repos_available:
            self._call_schedule_chat_index(
                workspace,
                job_id=job_id,
                deadline=_time.monotonic() + CHAT_INDEX_DEADLINE_SECONDS,
            )

        if session_id and failed_repos:
            await storage.add_chat_message(
                job_id=job_id,
                role="system",
                content=(
                    "Not in this workspace: "
                    + ", ".join(sorted(failed_repos))
                    + ". The chat still works; start a new session once it can be cloned."
                ),
                username=username,
                status="completed",
            )

        logger.info(
            "Chat init for job %s: workspace=%s, repos=%s, session=%s",
            job_id,
            workspace,
            repos_available,
            session_id,
        )
        return {"session_id": session_id or ""}

    async def run_chat_preparation(
        self,
        job_id: str,
        username: str,
        body: ChatInitRequest,
        handshake: ChatInitHandshake,
    ) -> None:
        """Prepare one chat workspace off the request, and report how it ended."""
        notify = False
        async with self.track_chat_job_task(job_id):
            try:
                try:
                    prepared = await self.init_job_chat_under_barrier(
                        job_id, username, body, handshake=handshake
                    )
                    session_id = prepared["session_id"]
                except asyncio.CancelledError:
                    logger.info(
                        "Chat preparation cancelled for job %s, user %s (phase=%s)",
                        job_id,
                        username,
                        self.chat_prep_phases.get(f"{job_id}:{username}", {}).get(
                            "phase", "none"
                        ),
                    )
                    raise
                except HTTPException as exc:
                    if not handshake.settled.is_set():
                        logger.info(
                            "Chat preparation refused before it started for job %s, "
                            "user %s: %s",
                            job_id,
                            username,
                            exc.status_code,
                        )
                        handshake.error = exc
                        handshake.settled.set()
                    elif job_id in self.chat_jobs_deleting:
                        logger.info(
                            "Chat preparation stopped for deleted job %s, user %s",
                            job_id,
                            username,
                        )
                    else:
                        logger.warning(
                            "Chat preparation failed for job %s, user %s: %s",
                            job_id,
                            username,
                            exc.status_code,
                        )
                        await self.chat_prep_failure_row(
                            job_id, username, _CHAT_PREP_FAILED_DETAIL
                        )
                        notify = True
                except SessionCreationRefused as exc:
                    logger.warning(
                        "Chat preparation refused for job %s, user %s: %s",
                        job_id,
                        username,
                        redacted_error(exc),
                    )
                    await self.chat_prep_failure_row(job_id, username, str(exc))
                    notify = True
                except httpx.HTTPStatusError as exc:
                    await self.chat_prep_failure_row(
                        job_id, username, chat_start_sidecar_error(exc).detail
                    )
                    notify = True
                except Exception as exc:  # noqa: BLE001 - report, never escape silently
                    if not handshake.settled.is_set():
                        handshake.error = exc
                        handshake.settled.set()
                    else:
                        logger.warning(
                            "Chat preparation failed for job %s, user %s: %s",
                            job_id,
                            username,
                            redacted_error(exc),
                        )
                        await self.chat_prep_failure_row(
                            job_id, username, _CHAT_PREP_FAILED_DETAIL
                        )
                        notify = True
                else:
                    if not session_id:
                        logger.warning(
                            "Chat preparation for job %s, user %s produced no session",
                            job_id,
                            username,
                        )
                        await self.chat_prep_failure_row(
                            job_id, username, _CHAT_PREP_FAILED_DETAIL
                        )
                    notify = True
            finally:
                self.end_chat_preparation(job_id, username, asyncio.current_task())
        if notify:
            self._call_notify_chat_changed(job_id, username=username)

    async def start_job_chat_init(
        self,
        job_id: str,
        username: str,
        body: ChatInitRequest,
    ) -> dict[str, Any]:
        """Start preparing a job chat workspace in the background with handshake."""
        key = f"{job_id}:{username}"
        pair = (ai_client.public_provider_name(body.ai_provider), body.ai_model)
        thinking_level = ai_client.normalize_thinking_level(
            getattr(body, "thinking_level", None)
        )
        live = self.chat_prep_tasks.get(key)
        if live is not None and not live.task.done():
            if live.pair != pair or live.thinking_level != thinking_level:
                raise HTTPException(status_code=409, detail=_CHAT_PAIR_CONFLICT_DETAIL)
            return {"ready": False, "preparing": self.live_chat_prep_phase(key)}

        self._call_set_chat_prep_phase(job_id, username, "preparing")
        seeded = self.live_chat_prep_phase(key)
        handshake = ChatInitHandshake()
        task = self.host.spawn_background(
            self.run_chat_preparation(job_id, username, body, handshake)
        )
        self.chat_prep_tasks[key] = ChatPreparation(
            pair=pair, task=task, thinking_level=thinking_level
        )
        task.add_done_callback(
            partial(self.settle_chat_preparation, job_id, username, handshake)
        )

        await handshake.settled.wait()
        if handshake.error is not None:
            if isinstance(handshake.error, HTTPException):
                raise handshake.error
            logger.warning(
                "Chat init failed before preparation for job %s, user %s: %s",
                job_id,
                username,
                redacted_error(handshake.error),
            )
            raise HTTPException(status_code=500, detail=_CHAT_PREP_FAILED_DETAIL)
        if not handshake.started:
            if job_id in self.chat_jobs_deleting:
                raise HTTPException(status_code=404, detail="Job not found")
            raise HTTPException(status_code=503, detail=_CHAT_PREP_CANCELLED_DETAIL)
        return {"ready": False, "preparing": seeded}

    # -- Admin chat initialization (synchronous under chat lock) --

    async def init_admin_chat(
        self, username: str, body: ChatInitRequest
    ) -> dict[str, Any]:
        """Initialize admin chat workspace and AI session."""
        session_id: str | None = ""
        async with self.hold_chat_lock(f"{ADMIN_CHAT_JOB_ID}:{username}"):
            selection = await self._call_validate_chat_selection(body, username)
            ai_provider, ai_model = selection.as_pair()
            credential_source = selection.credential_source
            raw_thinking = getattr(body, "thinking_level", None)
            thinking_level = await ai_client.effective_thinking_level_for_call(
                username,
                ai_provider,
                ai_model,
                credential_source,
                raw_thinking,
            )
            session_id, _ = await self._call_check_chat_session_choice(
                ADMIN_CHAT_JOB_ID,
                username,
                ai_provider,
                ai_model,
                credential_source,
                allow_empty=True,
            )
            if session_id:
                await self._check_chat_thinking_level(
                    ADMIN_CHAT_JOB_ID,
                    username,
                    ai_provider,
                    ai_model,
                    credential_source,
                    raw_thinking,
                )
            workspace = await self._call_enter_chat_workspace(
                ADMIN_CHAT_JOB_ID, username, "Admin chat init"
            )
            if workspace is None:
                raise HTTPException(
                    status_code=409,
                    detail=self.chat_workspace_unknown_message(
                        ADMIN_CHAT_JOB_ID, username
                    ),
                )
            previous_row = await storage.get_latest_chat_session(
                ADMIN_CHAT_JOB_ID, username
            )
            previous_session_id = (
                previous_row["session_id"]
                if previous_row and previous_row.get("session_id")
                else None
            )
            if not await self.available_chat_session(ADMIN_CHAT_JOB_ID, username):
                custom_tools: list[dict[str, Any]] = []
                settings = self.host.get_settings()
                tracker_targets, tracker_unavailable = self.host.chat_tracker_state(
                    settings,
                    await storage.get_user_tokens(username),
                    github_repo_available=self.host.settings_github_repo_available(
                        settings
                    ),
                    has_profile=await self.host.account_has_profile(username),
                )
                try:
                    auth_header = await self.host.create_ai_auth_header(
                        username, is_admin=True, refuse_storage_fault=True
                    )
                except Exception as exc:  # noqa: BLE001 - a fault, never a lock
                    logger.warning(
                        "Admin chat init: internal tools token failed for %s: %s",
                        username,
                        redacted_error(exc),
                    )
                    raise HTTPException(
                        status_code=500, detail=_CHAT_PREP_FAILED_DETAIL
                    ) from None
                if auth_header:
                    server_url = self.host.build_internal_server_url()
                    custom_tools = chat_engine.build_admin_custom_tools(
                        server_url=server_url,
                        auth_token=auth_header.removeprefix("Bearer ").strip(),
                        tracker_targets=tracker_targets,
                        conversation=ADMIN_CHAT_JOB_ID,
                    )
                else:
                    logger.warning("Admin chat init: no auth token for %s", username)
                    if not await self.host.ai_admin_role_current(username):
                        raise HTTPException(
                            status_code=403, detail="Admin access required"
                        )

                async with self._scoped_chat_init_context(
                    username, ai_provider, credential_source
                ) as credential_generation:
                    try:
                        session_id = await chat_engine.init_admin_chat_session(
                            ai_provider=ai_provider,
                            ai_model=ai_model,
                            repo_path=workspace,
                            custom_tools=custom_tools,
                            tracker_unavailable=tracker_unavailable,
                            pinned_credential_source=credential_source,
                            thinking_level=thinking_level,
                        )
                    except SessionCreationRefused as exc:
                        raise HTTPException(status_code=422, detail=str(exc)) from None
                    except httpx.HTTPStatusError as exc:
                        raise chat_start_sidecar_error(exc) from None
                applied_thinking = (
                    ai_client.get_session_thinking_level(session_id) or thinking_level
                )
                session_id = await self._persist_init_session(
                    conversation_id=ADMIN_CHAT_JOB_ID,
                    username=username,
                    ai_provider=ai_provider,
                    ai_model=ai_model,
                    session_id=session_id,
                    credential_generation=credential_generation,
                    tool_fingerprint=tracker_targets,
                    thinking_level=applied_thinking,
                    requested_thinking_level=thinking_level,
                )
                if (
                    session_id
                    and previous_session_id
                    and previous_session_id != session_id
                ):
                    await self._revoke_superseded_chat_session(previous_session_id)
        logger.info("Admin chat init: workspace=%s, session=%s", workspace, session_id)
        if session_id:
            self._call_notify_chat_changed(ADMIN_CHAT_JOB_ID, username=username)
        return {"ready": True, "session_id": session_id or ""}

    # -- Support chat initialization & enqueue (#752) --

    def support_chat_config_payload(self) -> dict[str, Any]:
        """Return live Support Chat configuration state for admin UI/CLI."""
        settings = self.host.get_settings()
        provider = ai_client.resolve_cached_provider_spelling(
            settings.support_chat_provider
        )
        model = (settings.support_chat_model or "").strip()
        thinking_level = ai_client.normalize_thinking_level(
            settings.support_chat_thinking_level
        )
        return {
            "enabled": bool(settings.enable_support_chat),
            "configured": bool(provider and model),
            "provider": provider,
            "model": model,
            "thinking_level": thinking_level,
            "allow_writes": bool(settings.support_chat_allow_writes),
        }

    async def _resolve_support_chat_selection(
        self, username: str
    ) -> tuple[ai_catalog.ResolvedAiSelection, bool]:
        """Validate live Support Chat settings and resolve server-only AI selection."""
        settings = self.host.get_settings()
        if not settings.enable_support_chat:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Support Chat is disabled. Enable it in "
                    "Server Settings → Server → Support Chat."
                ),
            )
        provider = (settings.support_chat_provider or "").strip()
        model = (settings.support_chat_model or "").strip()
        if not provider or not model:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Support Chat requires an explicit AI provider and model. "
                    "Configure them in Server Settings → Server → Support Chat."
                ),
            )
        try:
            selection = await ai_catalog.resolve_ai_selection(
                provider,
                model,
                username=username,
                preferred_source="server",
            )
        except ai_client.InactiveServerProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if selection.credential_source != "server":
            raise HTTPException(
                status_code=400,
                detail=(
                    "Support Chat uses server credentials only. Configure a server "
                    "provider and model in Server Settings → Server → Support Chat."
                ),
            )
        try:
            await ai_catalog.check_server_provider_grant(
                username, selection.provider, selection.model
            )
        except ai_client.InactiveServerProviderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return selection, bool(settings.support_chat_allow_writes)

    async def _revoke_superseded_chat_session(self, old_session_id: str | None) -> None:
        """Tombstone and delete a superseded chat sidecar session."""
        if not old_session_id:
            return
        self.chat_session_tracker_targets.pop(old_session_id, None)
        await storage.revoke_ai_session_source(old_session_id)
        await self._call_revoke_ai_sessions([old_session_id])

    async def _revoke_superseded_support_session(
        self, old_session_id: str | None
    ) -> None:
        """Tombstone and delete a superseded Support Chat sidecar session."""
        if not old_session_id:
            return
        support_chat.revoke_support_session_token(old_session_id)
        await self._revoke_superseded_chat_session(old_session_id)

    async def _create_and_persist_support_session(
        self,
        username: str,
        selection: ai_catalog.ResolvedAiSelection,
        allow_writes: bool,
        *,
        thinking_level: str = ai_client.DEFAULT_THINKING_LEVEL,
        previous_session_id: str | None = None,
    ) -> str:
        """Create and persist a fresh Support Chat sidecar session with bound tools."""
        cwd = support_chat.ensure_support_chat_cwd()
        ai_provider, ai_model = selection.as_pair()
        effective_thinking = ai_client.normalize_thinking_level(thinking_level)
        session_token = support_chat.mint_support_session_token(
            username=username,
            allow_writes=allow_writes,
        )
        custom_tools = support_chat.build_support_custom_tools(
            server_url=self.host.build_internal_server_url(),
            support_token=session_token,
            allow_writes=allow_writes,
        )
        async with self._scoped_chat_init_context(
            username, ai_provider, "server"
        ) as credential_generation:
            try:
                session_id = await support_chat.init_support_chat_session(
                    ai_provider=ai_provider,
                    ai_model=ai_model,
                    cwd=cwd,
                    allow_writes=allow_writes,
                    custom_tools=custom_tools,
                    thinking_level=effective_thinking,
                )
            except SessionCreationRefused as exc:
                support_chat.discard_support_session_token(session_token)
                raise HTTPException(status_code=422, detail=str(exc)) from None
            except httpx.HTTPStatusError as exc:
                support_chat.discard_support_session_token(session_token)
                raise chat_start_sidecar_error(exc) from None
            except Exception:
                support_chat.discard_support_session_token(session_token)
                raise
        if not session_id:
            support_chat.discard_support_session_token(session_token)
            return ""
        applied_thinking = (
            ai_client.get_session_thinking_level(session_id) or effective_thinking
        )
        support_chat.bind_support_session_token(session_token, session_id)
        persisted = await self._persist_init_session(
            conversation_id=SUPPORT_CHAT_JOB_ID,
            username=username,
            ai_provider=ai_provider,
            ai_model=ai_model,
            session_id=session_id,
            credential_generation=credential_generation,
            tool_fingerprint=_support_chat_fingerprint(
                allow_writes, effective_thinking
            ),
            thinking_level=applied_thinking,
        )
        if not persisted:
            support_chat.revoke_support_session_token(session_id)
            return ""
        if previous_session_id and previous_session_id != persisted:
            await self._revoke_superseded_support_session(previous_session_id)
        return persisted

    async def _ensure_support_chat_session(
        self,
        username: str,
        *,
        log_auto_init: bool = False,
    ) -> tuple[str, ai_catalog.ResolvedAiSelection, bool, str]:
        """Resolve live Support Chat settings and reuse or recreate the session.

        Caller MUST hold ``self.hold_chat_lock(f"{SUPPORT_CHAT_JOB_ID}:{username}")``.
        """
        selection, allow_writes = await self._resolve_support_chat_selection(username)
        ai_provider, ai_model = selection.as_pair()
        support_thinking = ai_client.normalize_thinking_level(
            self.host.get_settings().support_chat_thinking_level
        )
        active = await self.available_chat_session(SUPPORT_CHAT_JOB_ID, username)
        latest = await storage.get_latest_chat_session(SUPPORT_CHAT_JOB_ID, username)
        existing_fp = (
            self.chat_session_tracker_targets.get(latest["session_id"])
            if latest
            else None
        )
        desired_fp = _support_chat_fingerprint(allow_writes, support_thinking)
        needs_reinit = (
            not active
            or not latest
            or (active["ai_provider"], active["ai_model"]) != (ai_provider, ai_model)
            or active.get("credential_source") != "server"
            or existing_fp != desired_fp
            or not support_chat.has_support_session_token(latest["session_id"])
        )
        if needs_reinit or latest is None:
            if log_auto_init:
                logger.info(
                    "Support chat: auto-initializing session for user=%s (%s/%s, thinking=%s, writes=%s)",
                    username,
                    ai_provider,
                    ai_model,
                    support_thinking,
                    allow_writes,
                )
            session_id = await self._create_and_persist_support_session(
                username,
                selection,
                allow_writes,
                thinking_level=support_thinking,
                previous_session_id=latest["session_id"] if latest else None,
            )
        else:
            session_id = latest["session_id"]
        return session_id, selection, allow_writes, support_thinking

    async def init_support_chat(self, username: str) -> dict[str, Any]:
        """Initialize or reuse Support Chat session from live server Settings."""
        async with self.hold_chat_lock(f"{SUPPORT_CHAT_JOB_ID}:{username}"):
            (
                session_id,
                selection,
                allow_writes,
                support_thinking,
            ) = await self._ensure_support_chat_session(username)
        ai_provider, ai_model = selection.as_pair()

        logger.info(
            "Support chat init: user=%s provider=%s model=%s thinking_level=%s allow_writes=%s session=%s",
            username,
            ai_provider,
            ai_model,
            support_thinking,
            allow_writes,
            session_id,
        )
        if session_id:
            self._call_notify_chat_changed(SUPPORT_CHAT_JOB_ID, username=username)
        applied_thinking = (
            ai_client.get_session_thinking_level(session_id) or support_thinking
        )
        return {
            "ready": True,
            "session_id": session_id,
            "ai_provider": ai_provider,
            "ai_model": ai_model,
            "thinking_level": applied_thinking,
            "allow_writes": allow_writes,
            "active_session_version": self.chat_session_version(
                SUPPORT_CHAT_JOB_ID, username, session_id or None
            ),
        }

    async def enqueue_support_chat_message(
        self,
        *,
        message: str,
        username: str,
        background_tasks: BackgroundTasks,
        background_runner: Callable[..., Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Queue a Support Chat message, auto-reinitializing if settings changed."""
        adapter = SupportChatAdapter()
        async with self.hold_chat_lock(f"{SUPPORT_CHAT_JOB_ID}:{username}"):
            (
                _,
                selection,
                _,
                _,
            ) = await self._ensure_support_chat_session(username, log_auto_init=True)
            ai_provider, ai_model = selection.as_pair()

            user_msg_id, assistant_msg_id = await storage.add_chat_message_pair(
                job_id=SUPPORT_CHAT_JOB_ID,
                user_content=message,
                username=username,
                ai_provider=ai_provider,
                ai_model=ai_model,
            )

        logger.info(
            "Support chat: queued user message %d for %s", user_msg_id, username
        )
        self._call_notify_chat_changed(SUPPORT_CHAT_JOB_ID, username=username)

        if background_runner is not None:
            background_tasks.add_task(
                background_runner,
                user_msg_id=user_msg_id,
                assistant_msg_id=assistant_msg_id,
                message=message,
                ai_provider_override=ai_provider,
                ai_model_override=ai_model,
                username=username,
                is_admin=True,
                credential_source="server",
            )
        else:
            background_tasks.add_task(
                self.process_turn,
                adapter,
                user_msg_id=user_msg_id,
                assistant_msg_id=assistant_msg_id,
                message=message,
                ai_provider_override=ai_provider,
                ai_model_override=ai_model,
                username=username,
                is_admin=True,
                credential_source="server",
            )

        return {
            "user_message": {
                "id": user_msg_id,
                "role": "user",
                "content": message,
                "username": username,
                "status": "completed",
            },
            "assistant_message_id": assistant_msg_id,
        }

    # -- Unified abort --

    async def abort_chat_turn(
        self, job_id: str, username: str, *, admin: bool = False
    ) -> int:
        """Abort one user's live turn — shared by both job chat and admin chat."""
        if job_id == SUPPORT_CHAT_JOB_ID:
            support_chat.disarm_support_tool_turns_for_user(username)
        self.get_chat_abort_signal(f"{job_id}:{username}").set()

        pending = await storage.get_pending_chat_messages(job_id, username=username)
        for msg in pending:
            await self.fail_chat_assistant_placeholder(
                msg["id"], job_id, username, "Aborted by user."
            )

        target_session_id = self.active_turn_session_ids.get(f"{job_id}:{username}")
        if not target_session_id:
            for msg in pending:
                if msg.get("session_id"):
                    target_session_id = msg["session_id"]
                    break
        if not target_session_id:
            active = await storage.get_latest_chat_session(job_id, username)
            if active:
                target_session_id = active["session_id"]
        if not target_session_id:
            total = await storage.count_chat_messages(job_id, username=username)
            if total > 0:
                tail_offset = max(total - 10, 0)
                recent = await storage.get_chat_messages(
                    job_id, username=username, limit=10, offset=tail_offset
                )
                for msg in reversed(recent):
                    if msg.get("role") == "assistant" and msg.get("session_id"):
                        target_session_id = msg["session_id"]
                        break

        if target_session_id:
            try:
                from pi_sidecar_client import get_sidecar_client

                client = get_sidecar_client()
                await client.abort(target_session_id)
                if admin:
                    logger.debug("Admin chat: aborted sidecar session")
                else:
                    logger.debug("Chat: aborted sidecar session for job %s", job_id)
            except Exception:
                logger.debug("Chat: sidecar abort best-effort failed", exc_info=True)
        return len(pending)

    # -- Unified message enqueue --

    async def enqueue_message(
        self,
        adapter: ChatModeAdapter,
        *,
        body: ChatMessageRequest,
        username: str,
        is_admin: bool,
        background_tasks: BackgroundTasks,
        background_runner: Callable[..., Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Queue a chat message and schedule background turn execution."""
        conversation_id = adapter.conversation_id
        adapter.before_enqueue(self, username)
        async with self.hold_chat_lock(f"{conversation_id}:{username}"):
            if bool(body.ai_provider) != bool(body.ai_model):
                raise HTTPException(
                    status_code=422, detail="Select both provider and model"
                )
            session, _ = await self._call_current_chat_choice(conversation_id, username)
            selection = await self._call_normalize_and_validate_ai_params(
                body.ai_provider or session["ai_provider"],
                body.ai_model or session["ai_model"],
                username=username,
            )
            if selection is None:
                raise HTTPException(
                    status_code=422, detail="Select both provider and model"
                )
            ai_provider, ai_model = selection.as_pair()
            credential_source = selection.credential_source
            await self._call_check_chat_session_choice(
                conversation_id,
                username,
                ai_provider,
                ai_model,
                credential_source,
            )
            await self._check_chat_thinking_level(
                conversation_id,
                username,
                ai_provider,
                ai_model,
                credential_source,
                getattr(body, "thinking_level", None),
            )
            notice = await adapter.issue_blocked_notice(
                self, message=body.message, username=username
            )
            user_msg_id, assistant_msg_id = await storage.add_chat_message_pair(
                job_id=conversation_id,
                user_content=body.message,
                username=username,
                ai_provider=ai_provider,
                ai_model=ai_model,
                notice=notice,
            )

        if adapter.is_admin_mode:
            logger.info("Admin chat: queued user message %d", user_msg_id)
        else:
            logger.info(
                "Chat: queued user message %d for job %s", user_msg_id, conversation_id
            )

        self._call_notify_chat_changed(conversation_id, username=username)

        if background_runner is not None:
            background_tasks.add_task(
                background_runner,
                user_msg_id=user_msg_id,
                assistant_msg_id=assistant_msg_id,
                message=body.message,
                ai_provider_override=ai_provider,
                ai_model_override=ai_model,
                username=username,
                is_admin=is_admin,
                credential_source=credential_source,
            )
        else:
            background_tasks.add_task(
                self.process_turn,
                adapter,
                user_msg_id=user_msg_id,
                assistant_msg_id=assistant_msg_id,
                message=body.message,
                ai_provider_override=ai_provider,
                ai_model_override=ai_model,
                username=username,
                is_admin=is_admin,
                credential_source=credential_source,
            )

        return {
            "user_message": {
                "id": user_msg_id,
                "role": "user",
                "content": body.message,
                "username": username,
                "status": "completed",
            },
            "assistant_message_id": assistant_msg_id,
        }

    # -- Unified turn execution (job chat + admin chat) --

    async def process_turn(
        self,
        adapter: ChatModeAdapter,
        *,
        user_msg_id: int,
        assistant_msg_id: int,
        message: str,
        ai_provider_override: str | None,
        ai_model_override: str | None,
        username: str,
        is_admin: bool = False,
        credential_source: str | None = None,
    ) -> None:
        """Execute one chat turn end-to-end for either job chat or admin chat."""
        conversation_id = adapter.conversation_id
        lock_key = f"{conversation_id}:{username}"
        label = adapter.log_label
        effective_admin = is_admin or adapter.is_admin_mode

        with ai_catalog.scoped_ai_context(username):
            async with adapter.track_turn(self):
                try:
                    async with self.hold_chat_lock(lock_key):
                        try:
                            async with adapter.setup_barrier(self):
                                deleted_msg = adapter.check_deleted_message(self)
                                if deleted_msg is not None:
                                    logger.info(
                                        "%s: skip processing for deleted job %s user %s",
                                        label,
                                        conversation_id,
                                        username,
                                    )
                                    await self.fail_chat_assistant_placeholder(
                                        assistant_msg_id,
                                        conversation_id,
                                        username,
                                        deleted_msg,
                                    )
                                    return

                                context = await adapter.load_turn_context(self)

                                ai_provider, ai_model = (
                                    ai_provider_override,
                                    ai_model_override,
                                )
                                if not ai_provider or not ai_model:
                                    raise ValueError("Chat selection missing")
                                (
                                    session_id,
                                    credential_source,
                                ) = await self._call_check_chat_session_choice(
                                    conversation_id,
                                    username,
                                    ai_provider,
                                    ai_model,
                                    credential_source,
                                )
                                active_session_row = (
                                    await storage.get_latest_chat_session(
                                        conversation_id, username
                                    )
                                )
                                session_thinking_level = (
                                    ai_client.normalize_thinking_level(
                                        (active_session_row or {}).get("thinking_level")
                                    )
                                )

                                credential_generation = (
                                    await self._credential_generation_for_source(
                                        username, ai_provider, credential_source
                                    )
                                )

                                msg_count = await storage.count_chat_messages(
                                    conversation_id, username=username
                                )
                                all_history = await storage.get_chat_messages(
                                    conversation_id,
                                    username=username,
                                    limit=max(msg_count, 1),
                                )
                                # Ends at this turn: the prompt adds the question
                                # itself, and every later row is another turn's.
                                history = [
                                    m
                                    for m in all_history
                                    if m.get("status") != "pending"
                                    and m.get("content")
                                    and m["id"] < assistant_msg_id
                                    and m["id"] != user_msg_id
                                ]

                                # Scan all_history (not filtered history) because the
                                # init message has empty content but carries session_id.
                                last_session_id: str | None = session_id
                                for msg in reversed(all_history):
                                    if (
                                        msg.get("role") == "assistant"
                                        and msg.get("session_id")
                                        and msg.get("ai_provider") == ai_provider
                                        and msg.get("ai_model") == ai_model
                                    ):
                                        last_session_id = msg["session_id"]
                                        logger.debug(
                                            "%s: found session %s from history (provider=%s, model=%s)",
                                            label,
                                            last_session_id,
                                            ai_provider,
                                            ai_model,
                                        )
                                        break

                                workspace: Path | None
                                if adapter.uses_chat_workspace:
                                    workspace = await self._call_enter_chat_workspace(
                                        conversation_id, username, f"{label} message"
                                    )
                                else:
                                    workspace = adapter.isolated_workspace_path()
                                if workspace is None:
                                    await self.fail_chat_assistant_placeholder(
                                        assistant_msg_id,
                                        conversation_id,
                                        username,
                                        f"Error: {self.chat_workspace_unknown_message(conversation_id, username)}",
                                    )
                                    return

                                current_version = self.chat_session_version(
                                    conversation_id,
                                    username,
                                    last_session_id or None,
                                )
                                prepared = await adapter.prepare_turn(
                                    self,
                                    workspace=workspace,
                                    username=username,
                                    context=context,
                                    assistant_msg_id=assistant_msg_id,
                                    session_version=current_version,
                                    session_id=last_session_id,
                                )
                                if prepared.refusal_message is not None:
                                    await self.fail_chat_assistant_placeholder(
                                        assistant_msg_id,
                                        conversation_id,
                                        username,
                                        prepared.refusal_message,
                                    )
                                    return

                                if prepared.override_session_id is not None:
                                    last_session_id = prepared.override_session_id
                                    session_thinking_level = (
                                        ai_client.get_session_thinking_level(
                                            last_session_id
                                        )
                                        or _thinking_level_from_fingerprint(
                                            prepared.tool_fingerprint,
                                            session_thinking_level,
                                        )
                                    )

                                # A resumed session keeps its creation-time tools, so
                                # rebuild when the tool/graph fingerprint changed.
                                last_session_id = self.enable_tools_for_session(
                                    last_session_id, prepared.tool_fingerprint
                                )

                                abort_signal = self.get_chat_abort_signal(lock_key)
                                if abort_signal.is_set():
                                    abort_signal.clear()
                                    await self.fail_chat_assistant_placeholder(
                                        assistant_msg_id,
                                        conversation_id,
                                        username,
                                        "Aborted by user.",
                                    )
                                    logger.info(
                                        "%s: aborted before AI call for %s, user %s",
                                        label,
                                        conversation_id,
                                        username,
                                    )
                                    return

                            # Lifecycle barrier is released before the AI call so job
                            # deletion is not blocked behind AI timeouts.
                            deleted_msg = adapter.check_deleted_message(self)
                            if deleted_msg is not None:
                                await self.fail_chat_assistant_placeholder(
                                    assistant_msg_id,
                                    conversation_id,
                                    username,
                                    deleted_msg,
                                )
                                return

                            if last_session_id:
                                self.active_turn_session_ids[lock_key] = last_session_id
                            turn_warnings: list[str] = []
                            turn_started = _time.monotonic()
                            (
                                success,
                                response_text,
                                new_session_id,
                            ) = await adapter.call_ai(
                                prepared,
                                message=message,
                                history=history,
                                ai_provider=ai_provider,
                                ai_model=ai_model,
                                workspace=workspace,
                                session_id=last_session_id,
                                pinned_credential_source=credential_source,
                                on_delta=self.chat_delta_publisher(
                                    conversation_id, username, assistant_msg_id
                                ),
                                on_warning=turn_warnings.append,
                                thinking_level=session_thinking_level,
                            )
                            turn_elapsed = _time.monotonic() - turn_started

                            if abort_signal.is_set():
                                abort_signal.clear()
                                if new_session_id and new_session_id != last_session_id:
                                    await self._call_discard_unsaved_ai_session(
                                        new_session_id, username, ai_provider
                                    )
                                await self.fail_chat_assistant_placeholder(
                                    assistant_msg_id,
                                    conversation_id,
                                    username,
                                    "Aborted by user.",
                                )
                                logger.info(
                                    "%s: aborted after AI call for %s, user %s",
                                    label,
                                    conversation_id,
                                    username,
                                )
                                return

                            if not success:
                                if new_session_id and new_session_id != last_session_id:
                                    await self._call_discard_unsaved_ai_session(
                                        new_session_id, username, ai_provider
                                    )
                                logger.error(
                                    "%s AI call failed for %s (provider=%s, model=%s, elapsed=%.1fs): %s",
                                    label,
                                    conversation_id,
                                    ai_provider,
                                    ai_model,
                                    turn_elapsed,
                                    response_text,
                                )
                                user_error = format_chat_ai_user_error(
                                    response_text,
                                    is_admin=effective_admin,
                                    ai_provider=ai_provider,
                                    ai_model=ai_model,
                                    credential_source=credential_source,
                                )
                                await self.fail_chat_assistant_placeholder(
                                    assistant_msg_id,
                                    conversation_id,
                                    username,
                                    f"Error: {user_error}",
                                )
                                return

                            post_access_error = await adapter.verify_post_ai_access(
                                self, username
                            )
                            if post_access_error is not None:
                                if new_session_id and new_session_id != last_session_id:
                                    await self._call_discard_unsaved_ai_session(
                                        new_session_id, username, ai_provider
                                    )
                                await self.fail_chat_assistant_placeholder(
                                    assistant_msg_id,
                                    conversation_id,
                                    username,
                                    post_access_error,
                                )
                                return

                            if credential_source == "server":
                                # Same predicate Start applied (#582): the full grant,
                                # or the free grant for a pair still declared free.
                                try:
                                    await ai_catalog.check_server_provider_grant(
                                        username, ai_provider, ai_model
                                    )
                                except ValueError as exc:
                                    logger.info(
                                        "%s: %s/%s refused on server credentials for user=%s: %s",
                                        label,
                                        ai_provider,
                                        ai_model,
                                        username,
                                        exc,
                                    )
                                    await self.fail_chat_assistant_placeholder(
                                        assistant_msg_id,
                                        conversation_id,
                                        username,
                                        str(exc),
                                    )
                                    return

                            current_status = await storage.get_chat_message_status(
                                assistant_msg_id
                            )
                            if current_status == "failed":
                                if new_session_id and new_session_id != last_session_id:
                                    await self._call_discard_unsaved_ai_session(
                                        new_session_id, username, ai_provider
                                    )
                                logger.info(
                                    "Chat: message %d was aborted during processing, discarding response",
                                    assistant_msg_id,
                                )
                                return

                            self.remember_chat_session_tools(
                                new_session_id, prepared.tool_fingerprint
                            )
                            persisted_thinking_level = (
                                ai_client.get_session_thinking_level(new_session_id)
                                or _thinking_level_from_fingerprint(
                                    prepared.tool_fingerprint,
                                    session_thinking_level,
                                )
                            )
                            saved = await storage.complete_chat_message_if_generation(
                                assistant_msg_id,
                                content=response_text,
                                ai_provider=ai_provider,
                                ai_model=ai_model,
                                session_id=new_session_id or "",
                                credential_generation=credential_generation,
                                server_source=credential_source == "server",
                                thinking_level=persisted_thinking_level,
                            )
                            if not saved:
                                await self.discard_unsaved_chat_response(
                                    assistant_msg_id,
                                    conversation_id,
                                    username,
                                    ai_provider,
                                    new_session_id
                                    if new_session_id != last_session_id
                                    else None,
                                    label,
                                )
                                return

                            try:
                                await adapter.after_session_persisted(
                                    self,
                                    username=username,
                                    assistant_msg_id=assistant_msg_id,
                                    previous_session_id=last_session_id,
                                    new_session_id=new_session_id,
                                )
                            except Exception:
                                # The reply is already committed to storage; never
                                # let post-persist cleanup overwrite it with an error.
                                logger.exception(
                                    "%s: post-persist session cleanup failed for %s, msg %d",
                                    label,
                                    conversation_id,
                                    assistant_msg_id,
                                )
                            logger.info(
                                "%s: message %d processed for %s (session=%s, provider=%s, model=%s, elapsed=%.1fs)",
                                label,
                                assistant_msg_id,
                                conversation_id,
                                new_session_id,
                                ai_provider,
                                ai_model,
                                turn_elapsed,
                            )
                            await self.store_chat_turn_warning(
                                conversation_id, username, turn_warnings
                            )
                            adapter.after_turn_completed(self, workspace)
                            self._call_notify_chat_changed(
                                conversation_id, username=username
                            )

                        except Exception:
                            logger.exception(
                                "%s processing failed for %s, msg %d",
                                label,
                                conversation_id,
                                assistant_msg_id,
                            )
                            await self.fail_chat_assistant_placeholder(
                                assistant_msg_id,
                                conversation_id,
                                username,
                                "An error occurred while processing your message. Please try again.",
                            )
                except asyncio.CancelledError:
                    await self.fail_chat_assistant_placeholder(
                        assistant_msg_id,
                        conversation_id,
                        username,
                        "Chat processing was cancelled.",
                    )
                    raise
                finally:
                    self.active_turn_session_ids.pop(lock_key, None)
                    self.cleanup_chat_state(lock_key)
                    adapter.cleanup_after_turn(self)
                    # Do NOT revoke auth_header — it's embedded in custom tool HTTP
                    # headers and must stay alive for the sidecar session lifetime.

    # -- Unified clear history --

    async def clear_history(
        self,
        adapter: ChatModeAdapter,
        *,
        username: str,
        if_match: str | Callable[[], str],
    ) -> dict[str, Any]:
        """Clear chat history, revoke tombstoned sessions, and clean workspaces."""
        conversation_id = adapter.conversation_id
        lock_key = f"{conversation_id}:{username}"
        pre_clear_state = await adapter.before_clear(self, username)

        async with self.hold_chat_lock(lock_key):
            supplied = if_match() if callable(if_match) else if_match
            await self.require_chat_clear_version(conversation_id, username, supplied)
            count = await storage.delete_chat_messages(
                conversation_id, username=username
            )
            await self.cleanup_revoked_ai_sessions()
            await adapter.on_clear_locked(self, username)
            self.chat_cleared_pr_prompts.discard((conversation_id, username))
            self._call_notify_chat_changed(conversation_id, username=username)
            if adapter.cleanup_workspace_on_clear:
                await self.host.cleanup_path_off_loop(
                    conversation_id,
                    chat_engine.get_chat_workspace(conversation_id, username),
                    partial(
                        chat_engine.cleanup_chat_repos,
                        conversation_id,
                        username=username,
                    ),
                )

        await adapter.after_clear(self, username, pre_clear_state)
        self.cleanup_chat_state(lock_key)
        if adapter.is_admin_mode:
            logger.info("Admin chat: cleared %d messages for user %s", count, username)
        else:
            logger.info(
                "Chat: cleared %d messages for job %s, user %s",
                count,
                conversation_id,
                username,
            )
        return {"deleted": count}
