import asyncio
import contextlib
import contextvars
import copy
import csv
import hashlib
import html
import io
import ipaddress
import itertools
import json
import logging
import logging.handlers
import math
import os
import re
import secrets
import sqlite3
import stat
import string
import threading
import time as _time
import uuid
from collections import Counter, OrderedDict, defaultdict, deque
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from compression import zstd
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from html.parser import HTMLParser
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal, NoReturn
from urllib.parse import quote as _urlquote
from urllib.parse import urlparse

import aiosqlite
import httpx
import uvicorn
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi import Path as ApiPath
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pi_sidecar_client import (
    check_sidecar_available,
    run_parallel_with_limit,
)
from pydantic import BaseModel, Field, SecretStr, ValidationError
from starlette.background import BackgroundTask
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware

from rootcoz import (
    ai_catalog,
    analysis_slots,
    get_child_logger,
    issue_attachments,
    issue_matching,
    job_filters,
    server_status,
    settings_registry,
    storage,
)
from rootcoz import transcripts as sidecar_transcripts
from rootcoz.ai_client import (
    SESSION_REFUSAL_MARKER,
    RejectedUserKeyError,
    _setup_usage_recorder,
    ai_user_id,
    ai_username,
    bounded_model_catalog,
    build_friendly_catalog,
    call_ai_once,
    format_ai_diagnostic,
    list_models,
    normalize_provider,
    registered_provider_ids,
    supported_key_providers,
    update_model_catalog,
)
from rootcoz.attribution import AiProvenance, apply_ai_attribution
from rootcoz.auth import approval as auth_approval
from rootcoz.auth import lifecycle as auth_lifecycle
from rootcoz.auth import password as auth_password
from rootcoz.auth import principal as auth_principal
from rootcoz.auth import proxy as auth_proxy
from rootcoz.auth.base import (
    RESERVED_ADMIN_USERNAME,
    SESSION_COOKIE,
    USERNAME_COOKIE,
    AuthContext,
    AuthSideEffects,
    ProxyProvisionedEvent,
    ProxyProvisionRefusedEvent,
    clear_session_cookie,
    effective_can_view_reports,
    read_cookie,
    set_session_cookie,
    set_username_cookie,
)
from rootcoz.auth.sso import flows as auth_sso_flows
from rootcoz.auth.sso import state as auth_sso_state
from rootcoz.bug_creation import (
    create_github_issue,
    create_jira_bug,
    generate_github_issue_content,
    generate_jira_bug_content,
    parse_github_repo_url,
    search_github_duplicates,
    search_jira_duplicates,
)
from rootcoz.comment_enrichment import (
    detect_github_issues,
    detect_github_prs,
    detect_jira_keys,
    detect_mentions,
    fetch_github_issue_status,
    fetch_github_pr_status,
    fetch_jira_ticket_status,
)
from rootcoz.config import (
    RESULTS_RETENTION_DAYS_MAX,
    SQLITE_INT_MAX,
    Settings,
    get_settings,
    jira_availability,
    jira_unavailable_reason,
    normalize_jira_auth_mode,
    parse_peer_configs,
    parse_repo_ref,
    safe_parse_repo_ref,
)
from rootcoz.encryption import (
    SENSITIVE_KEYS,
    decrypt_sensitive_fields,
    encrypt_sensitive_fields,
    strip_sensitive_from_response,
)
from rootcoz.engine import chat_runtime as _chat_runtime_mod
from rootcoz.engine.chat import (
    CHAT_TOOL_REJECTED_FIELDS,
    CHAT_TOOL_REJECTED_TEMPLATE,
)
from rootcoz.engine.chat_runtime import (
    _UNSET_SESSION,
    ADMIN_CHAT_JOB_ID,
    AdminChatAdapter,
    ChatInitHandshake,
    ChatPreparation,
    ChatRuntime,
    ChatRuntimeHost,
    JobChatAdapter,
    _PayloadBroadcast,
    _PayloadSubscription,
    chat_start_sidecar_error,
    redacted_error,
    render_chat_frame,
    resolve_chat_ai_config,
)
from rootcoz.engine.core import (
    ROOTCOZ_ISSUE_PROMPT_FILENAME,
    RepoTarget,
    _failed_group_analyses,
    analyze_failure_group,
    clone_additional_repos,
    copy_rootcoz_pi_resources,
    extract_json_dict,
    get_failure_signature,
    incomplete_reason,
    prepare_workspace_repos,
    resolve_additional_repos,
    run_orchestrated_analysis,
    safe_update_clone_progress,
    safe_update_progress,
    set_progress_callback,
    tests_repo_target,
)
from rootcoz.error_messages import (
    jira_api_base_unresolved_message,
    make_user_friendly_error,
    tracker_credential_message,
    unavailable_sentence,
)
from rootcoz.exporters.base import (
    JOB_METADATA_DIMENSIONS,
    ExportContext,
    Exporter,
)
from rootcoz.exporters.datadog import (
    DatadogExporter,
    _auth_headers,
    validate_datadog_credentials,
)
from rootcoz.exporters.reportportal import (
    INVALID_STORED_FAILURES,
    ReportPortalClient,
    format_rp_error,
)
from rootcoz.feedback import (
    generate_feedback_preview,
    prepare_feedback_issue,
    scrub_sensitive_data,
)
from rootcoz.github_issues import (
    UPSTREAM_ERROR_MESSAGE_LIMIT,
    duplicate_search_blocker,
    enrich_with_github_duplicate_matches,
    enrich_with_tests_repo_matches,
    format_github_response_diagnostic,
    github_search_run_scope,
    is_github_rate_limited,
    run_repo_urls,
)
from rootcoz.health_monitor import run_health_monitor
from rootcoz.issue_matching import TrackerSearch
from rootcoz.jenkins import JenkinsClient
from rootcoz.jira import (
    JiraClient,
    JiraConnection,
    JiraDeploymentCredentialRefused,
    JiraOAuthMintError,
    add_jira_attachment,
    classify_jira_secret,
    complete_jira_connection,
    enrich_with_jira_matches,
    filter_matches_with_ai,
    jira_method_url,
    require_caller_connection,
    resolve_jira_connection,
    resolve_jira_connection_from_params,
)
from rootcoz.logging_context import (
    JobIdFilter,
    _known_loggers,
    enable_log_file,
    get_log_file,
    job_id_var,
    user_var,
)
from rootcoz.metadata_rules import match_job_metadata
from rootcoz.models import (
    _REPO_SLUG_RE,
    _SYSTEM_TAGS,
    AddCommentRequest,
    AdditionalRepo,
    AdminCreateUserRequest,
    AnalyzeCommentRequest,
    AnalyzeCommentResponse,
    BaseAnalysisRequest,
    BulkDeleteRequest,
    BulkJobMetadataRequest,
    ChatInitRequest,
    ChatIssueProposeRequest,
    ChatIssueRequest,
    ChatMessageRequest,
    ChildJobAnalysis,
    ClassifyTestRequest,
    CreateFilterPresetRequest,
    CreateIssueRequest,
    CrossFailurePattern,
    ExporterInfo,
    FailedTest,
    FailureAnalysis,
    FailureAnalysisResult,
    FeedbackCreateRequest,
    FeedbackPreviewResponse,
    FeedbackRequest,
    FeedbackResponse,
    FilterPresetResponse,
    IssueAttachmentFileSummary,
    IssueAttachmentSummary,
    IssueAttachmentUpload,
    JobMetadataInput,
    OverrideClassificationRequest,
    OverridePatternRequest,
    PreviewIssueRequest,
    ProductBugReport,
    PushSubscriptionRequest,
    ReAnalyzeFailureRequest,
    ReAnalyzeRequest,
    ReportPortalPushResult,
    ServerProviderCanRefreshModels,
    ServerProviderHasDeploymentCredential,
    ServerProviderHoldsCredential,
    ServerProviderKeyInput,
    ServerProviderKeyScopedSource,
    SetCanUseServerProvidersRequest,
    SetCanViewReportsRequest,
    SetFreeAiModelsRequest,
    SetReviewedRequest,
    SetServerProviderModelsRequest,
    SetTrackedInRequest,
    SetUserDisabledRequest,
    StoreDeploymentProviderKeyRequest,
    UnifiedAnalyzeRequest,
    UnsubscribeRequest,
    UpdateFilterPresetRequest,
    _JenkinsParamsMixin,
    _validate_repo_slug,
    coerce_stored_additional_repos,
    is_failed_analysis,
)
from rootcoz.monitoring import (
    ERROR_RATE_MIN_REQUESTS,
    _get_app_version,
    audit_health_check,
    build_health_response,
    dispatch_alert,
    error_tracker,
    get_component_versions,
    health_up_from_status,
    read_data_usage,
    record_audit_auth_suppression,
    record_audit_write_failure,
    render_prometheus_metrics,
    server_error_share,
    validate_startup_config,
)
from rootcoz.notifications import send_mention_notifications
from rootcoz.repository import (
    RepositoryManager,
    clone_failure_reason,
    redact_url,
)
from rootcoz.request_resolution import resolve_tests_repo_token
from rootcoz.result_fields import (
    RESULT_FIELD_PATHS,
    filter_result_fields,
    parse_fields_param,
)
from rootcoz.rootcoz_repo_settings import (
    RootcozSettingsError,
    assert_no_tests_repo_name_collision,
    resolve_repo_analysis_settings,
    resolve_tests_repo_url,
    tests_repo_available,
)
from rootcoz.sources import (
    CI_SOURCE_REGISTRY,
    CISource,
    append_repo_context,
    apply_source_workspace_files,
    create_source_from_request,
    link_refetched_artifacts,
    run_console_only_analysis,
    setup_analysis_workspace,
)
from rootcoz.sources import chat_workspace as source_chat_workspace
from rootcoz.sources.base import (
    GENERIC_FALLBACK_DISPLAY_NAMES,
    INGEST_COMPLETE_SUMMARY,
    CISourceResult,
    resolve_display_build_id,
)
from rootcoz.storage import (
    ACTIVE_STATUSES,
    AI_SYSTEM_USERNAME,
    ANALYSIS_STATE_ANALYZED,
    ANALYSIS_STATE_SUBMITTED,
    DB_PATH,
    ENDED_STATUSES,
    MAX_INCOMPLETE_LIST_LIMIT,
    UnsupportedResultEncoding,
    backfill_result_json_compression,
    backfill_results_denorm,
    claim_submitted_job_for_analyze,
    copy_stable_analysis_ids,
    delete_failure_history,
    fail_job_without_result_write,
    get_effective_classification,
    get_history_classification,
    get_result,
    incomplete_failures,
    init_db,
    list_distinct_job_names,
    list_results,
    list_results_for_dashboard,
    list_results_for_dashboard_filtered,
    parse_result_json_lenient,
    patch_result_json,
    populate_failure_history,
    release_submitted_job_analyze_claim,
    replace_job_test_entries,
    save_result,
    set_enriched_xml_omission_sink,
    stamp_build_url,
    update_status,
)
from rootcoz.tag_facets import (
    FilterFacetsResponse,
)
from rootcoz.temp_paths import (
    DeleteResult,
    cleanup_off_loop,
    cleanup_path_off_loop,
    delete_tree,
    reaper_idle,
    wait_for_reaper,
)
from rootcoz.token_tracking import (
    build_token_usage_summary,
    child_usage_scope,
    reanalysis_usage_scope,
    set_usage_callback,
)
from rootcoz.transcripts import (
    transcript_path,
    transcript_summary,
)
from rootcoz.url_utils import (
    _parse_valid_url,
    is_same_origin,
    mask_url_value,
    redact_urls_in_text,
    sanitize_http_href,
    strip_nonprintable,
    strip_url_userinfo,
)
from rootcoz.utils import (
    is_sensitive_key,
    mask_sensitive_fields,
    single_line_diagnostic,
)
from rootcoz.vapid import get_vapid_config
from rootcoz.xml_enrichment import (
    build_enriched_xml,
)

# Module-level Depends singletons (B008: avoid function calls in defaults)
_SETTINGS_DEP = Depends(get_settings)

# Process-lifecycle & hook helpers owned by settings_registry.py
_apply_log_level_setting = settings_registry.apply_log_level_setting
_audit_setting_details = settings_registry.audit_setting_details
_deployment_authenticated_provider_ids = (
    settings_registry.deployment_authenticated_provider_ids
)
_derive_sidecar_url_from_port = settings_registry.derive_sidecar_url_from_port
_live_provider_spellings = settings_registry.live_provider_spellings

# --- SSE broadcast for navbar badges ---
_active_count_listeners: set[asyncio.Event] = set()
_mention_listeners: dict[str, set[asyncio.Event]] = {}
_pending_count_listeners: set[asyncio.Event] = set()
# Seconds an SSE stream waits before emitting a keepalive.
_SSE_KEEPALIVE_SECONDS = 30
# Seconds before a failed pending-count lookup is role-checked again.  The
# navbar streams wait for whichever comes first: this retry or the keepalive,
# so unrelated events cannot postpone the retry.
_PENDING_RETRY_SECONDS = 10


async def _periodic_session_cleanup() -> None:
    """Periodically clean up expired sessions and prune the audit trail."""
    while True:
        await asyncio.sleep(3600)  # Every hour
        try:
            count = await storage.cleanup_expired_sessions()
            if count:
                logger.info("Periodic cleanup: removed %d expired sessions", count)
            await storage.purge_expired_sso_tickets()
            device_codes = await storage.purge_expired_device_codes()
            if device_codes:
                logger.info(
                    "Periodic cleanup: removed %d expired SSO device codes",
                    device_codes,
                )
            await _cleanup_revoked_ai_sessions()
            await prune_audit_events_periodically()
            await prune_results_periodically()
        except Exception:
            logger.debug("Periodic session cleanup failed", exc_info=True)


def notify_active_count_changed() -> None:
    """Signal all SSE listeners that the active analysis count has changed."""
    for event in _active_count_listeners:
        event.set()


def notify_pending_count_changed() -> None:
    """Signal all navbar SSE listeners that the pending user count has changed."""
    for event in _pending_count_listeners:
        event.set()


async def _pending_user_count() -> int | None:
    """Pending approval count for navbar SSE; ``None`` when storage cannot answer."""
    try:
        return len(await storage.list_pending_users())
    except aiosqlite.Error, OSError, TypeError, ValueError:
        logger.debug("Failed to fetch pending user count for navbar SSE", exc_info=True)
        return None


class _PendingFeed:
    """Per-connection pending-count state for a navbar SSE stream.

    Owns the admin re-check, the recount, the dedup bookkeeping and the retry
    deadline so the navbar and multiplexed streams share one implementation.
    """

    def __init__(
        self,
        event: asyncio.Event | None,
        username: str,
        name: str,
        auth_check: Callable[[], Awaitable[bool]] | None = None,
    ):
        self.event = event
        self.username = username
        self.name = name
        self._auth_check = auth_check
        # ``None`` = no count delivered to this stream yet.
        self.last: int | None = None
        # ``None`` = nothing to retry; otherwise the monotonic retry deadline.
        self.retry_at: float | None = None

    async def step(self) -> str | None:
        """Re-verify the admin role/credential and recount; return the chunk to emit."""
        if self.event is None:
            return None
        try:
            still_admin = (
                await self._auth_check()
                if self._auth_check is not None
                else await _ai_admin_role_current(self.username)
            )
        except aiosqlite.Error, OSError, TypeError, ValueError:
            # Unverifiable is not revoked: send nothing, but stay registered and
            # retry, so a transient database error does not freeze the badge.
            logger.debug("Failed to re-check admin role for navbar SSE", exc_info=True)
            self._defer()
            return None
        if not still_admin:
            # Confirmed revocation: unregister for good and clear the badge.
            _pending_count_listeners.discard(self.event)
            self.event = None
            self.last = None
            self.retry_at = None
            return f"event: {self.name}\ndata: 0\n\n"
        count = await _pending_user_count()
        if count is None:
            # Storage failure: keep the last good count on the badge and retry
            # instead of waiting for the next pending-user mutation.
            self._defer()
            return None
        self.retry_at = None
        if count != self.last:
            self.last = count
            return f"event: {self.name}\ndata: {count}\n\n"
        return None

    def _defer(self) -> None:
        """Schedule a role-checked retry; nothing is sent to the stream."""
        self.retry_at = _time.monotonic() + _PENDING_RETRY_SECONDS

    def retry_due(self) -> bool:
        """True when a scheduled retry has come due."""
        return self.retry_at is not None and _time.monotonic() >= self.retry_at

    def wait_timeout(self) -> float:
        """Seconds to wait: the earliest of the keepalive and the retry."""
        if self.retry_at is None:
            return _SSE_KEEPALIVE_SECONDS
        return min(_SSE_KEEPALIVE_SECONDS, max(0.0, self.retry_at - _time.monotonic()))


def notify_mentions_changed(username: str) -> None:
    """Signal SSE listeners for a specific user that their mention count changed."""
    listeners = _mention_listeners.get(username)
    if listeners:
        for event in listeners:
            event.set()


# Dashboard job list change notifications
_dashboard_listeners: set[asyncio.Event] = set()

# Per-job status change notifications
_job_status_listeners: dict[str, set[asyncio.Event]] = {}

# Per-job comment change notifications
_comment_listeners: dict[str, set[asyncio.Event]] = {}

# Token usage change notifications
_token_usage_listeners: set[asyncio.Event] = set()

# Unified chat runtime (owns locks, barriers, aborts, preparation, streaming, and turns).
_chat_runtime = ChatRuntime(
    ChatRuntimeHost(
        get_settings=lambda: get_settings(),
        get_result=lambda job_id, **kwargs: get_result(job_id, **kwargs),
        resolve_display_build_id=resolve_display_build_id,
        setup_ci_workspace=lambda workspace, params, **kwargs: (
            source_chat_workspace.setup_ci_build_workspace(workspace, params, **kwargs)
        ),
        create_ai_auth_header=lambda username, **kwargs: _create_ai_auth_header(
            username, **kwargs
        ),
        cleanup_ai_session=lambda auth_header: _cleanup_ai_session(auth_header),
        ai_admin_role_current=lambda username: _ai_admin_role_current(username),
        account_has_profile=lambda username: _account_has_profile(username),
        build_internal_server_url=lambda: _build_internal_server_url(),
        chat_tracker_state=lambda *args, **kwargs: _chat_tracker_state(*args, **kwargs),
        settings_github_repo_available=lambda settings: _settings_github_repo_available(
            settings
        ),
        job_issue_repo_slugs=lambda params: _job_issue_repo_slugs(params),
        issue_blocked_notice=lambda **kwargs: _issue_blocked_notice(**kwargs),
        post_server_notice=lambda **kwargs: _post_server_notice(**kwargs),
        validate_catalog_selection=lambda provider, model, *, username=None: (
            _validate_catalog_selection(provider, model, username=username)
        ),
        spawn_background=lambda coro: _spawn_background(coro),
        resolve_admin_artifacts_owner_id=lambda username: (
            _resolve_admin_artifacts_owner_id(username)
        ),
        cleanup_admin_artifacts=lambda username, owner_id: cleanup_off_loop(
            ADMIN_CHAT_JOB_ID,
            partial(_cleanup_admin_artifacts, username, owner_id=owner_id),
        ),
        cleanup_path_off_loop=lambda *args, **kwargs: cleanup_path_off_loop(
            *args, **kwargs
        ),
        on_notify_chat_changed=lambda job_id, username="": notify_chat_changed(
            job_id, username=username
        ),
        on_set_chat_prep_phase=lambda job_id, username, phase, detail="": (
            set_chat_prep_phase(job_id, username, phase, detail)
        ),
        on_schedule_chat_index=lambda workspace, repos=None, job_id="", deadline=None: (
            _schedule_chat_index(
                workspace, repos=repos, job_id=job_id, deadline=deadline
            )
        ),
        on_validate_chat_selection=lambda body, username: _validate_chat_selection(
            body, username
        ),
        on_normalize_and_validate_ai_params=lambda ai_provider, ai_model, *, username: (
            _normalize_and_validate_ai_params(ai_provider, ai_model, username=username)
        ),
        on_resolve_chat_credentials=lambda decrypted_params, username: (
            _resolve_chat_credentials(decrypted_params, username)
        ),
        on_enter_chat_workspace=lambda job_id, username, what: _enter_chat_workspace(
            job_id, username, what
        ),
        on_current_chat_choice=lambda job_id, username: _current_chat_choice(
            job_id, username
        ),
        on_check_chat_session_choice=lambda job_id, username, provider, model, source, *, allow_empty=False: (
            _check_chat_session_choice(
                job_id,
                username,
                provider,
                model,
                source,
                allow_empty=allow_empty,
            )
        ),
        on_discard_unsaved_ai_session=lambda session_id, username, provider: (
            _discard_unsaved_ai_session(session_id, username, provider)
        ),
        on_revoke_ai_sessions=lambda sessions: _revoke_ai_sessions(sessions),
    )
)

# Direct references to runtime-owned state maps/sets so SSE multiplexing and
# existing tests inspect live runtime state with zero divergence.
_chat_listeners = _chat_runtime.chat_listeners
_chat_deltas = _chat_runtime.chat_deltas
_chat_partials = _chat_runtime.chat_partials
_chat_prep_phases = _chat_runtime.chat_prep_phases
_chat_prep_tasks = _chat_runtime.chat_prep_tasks
_chat_locks = _chat_runtime.chat_locks
_chat_lock_refs = _chat_runtime.chat_lock_refs
_chat_job_barriers = _chat_runtime.chat_job_barriers
_chat_jobs_deleting = _chat_runtime.chat_jobs_deleting
_chat_job_tasks = _chat_runtime.chat_job_tasks
_chat_abort_signals = _chat_runtime.chat_abort_signals
_chat_session_tracker_targets = _chat_runtime.chat_session_tracker_targets
_ChatInitHandshake = ChatInitHandshake
_ChatPreparation = ChatPreparation
_settle_chat_preparation = _chat_runtime.settle_chat_preparation
_chat_start_sidecar_error = chat_start_sidecar_error
_redacted_error = redacted_error
_render_chat_frame = render_chat_frame
_resolve_chat_ai_config = resolve_chat_ai_config
_SSE_QUEUE_MAXSIZE = _chat_runtime_mod._SSE_QUEUE_MAXSIZE
_CHAT_PAIR_CONFLICT_DETAIL = _chat_runtime_mod._CHAT_PAIR_CONFLICT_DETAIL
_CHAT_PREP_CANCELLED_DETAIL = _chat_runtime_mod._CHAT_PREP_CANCELLED_DETAIL
_CHAT_PREP_FAILED_DETAIL = _chat_runtime_mod._CHAT_PREP_FAILED_DETAIL
_TRANSIENT_CHAT_START_DETAIL = _chat_runtime_mod._TRANSIENT_CHAT_START_DETAIL
CHAT_BUILTIN_TOOLS = _chat_runtime_mod.CHAT_BUILTIN_TOOLS
CHAT_INDEX_DEADLINE_SECONDS = _chat_runtime_mod.CHAT_INDEX_DEADLINE_SECONDS

# Live SSE connections: one increment per stream, so a client subscribed to ten
# topics is one client, not ten.
_sse_connections = 0

# Regex for validating job IDs in multiplexed SSE topics — prevents
# SSE header injection via control characters in the event prefix.
_VALID_JOB_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _sse_client_count() -> int:
    """Live SSE connections, one per stream.

    A multiplexed connection counts once however many topics it subscribed to;
    the log and audit broadcasts each hold one listener per connection, and so
    does every chat fragment channel (those streams bypass `_make_sse_stream`).
    """
    return (
        _sse_connections
        + _log_broadcast.listener_count
        + _audit_broadcast.listener_count
        + _chat_runtime.chat_delta_listener_count()
    )


def _chat_turns_in_flight() -> int:
    """Chat init/message tasks running right now (one per turn)."""
    return _chat_runtime.chat_turns_in_flight()


def notify_dashboard_changed() -> None:
    """Signal all dashboard SSE listeners that the job list changed."""
    for event in _dashboard_listeners:
        event.set()


def notify_job_status_changed(job_id: str) -> None:
    """Signal SSE listeners for a specific job that its status changed."""
    listeners = _job_status_listeners.get(job_id)
    if listeners:
        for event in listeners:
            event.set()


# Register progress callback so engine/core.py can trigger SSE
# notifications without importing from main.py.
set_progress_callback(notify_job_status_changed)
set_usage_callback(notify_job_status_changed)


async def _audit_enriched_xml_omission(job_id: str, omitted: dict[str, Any]) -> None:
    """Audit a full-size ``enriched_xml`` document that was not stored (#456)."""
    await record_audit(
        action="result.enriched_xml_omitted",
        actor="rootcoz",  # the server itself: this event has no user behind it
        actor_role="system",
        message=(
            f"enriched_xml for job {job_id} was not stored: "
            f"{omitted.get('characters')} characters, limit {omitted.get('limit')}"
        ),
        target_type="job",
        target_id=job_id,
        details={
            "characters": omitted.get("characters"),
            "limit": omitted.get("limit"),
        },
    )


set_enriched_xml_omission_sink(_audit_enriched_xml_omission)


def notify_comments_changed(job_id: str) -> None:
    """Signal SSE listeners for a specific job that comments changed."""
    _invalidate_enrichments_cache(job_id)
    listeners = _comment_listeners.get(job_id)
    if listeners:
        for event in listeners:
            event.set()


def notify_token_usage_changed() -> None:
    """Signal all token usage SSE listeners."""
    for event in _token_usage_listeners:
        event.set()


def _chat_channel_key(job_id: str, username: str) -> str:
    """SSE channel key shared by chat notifications and fragment streams."""
    return _chat_runtime.chat_channel_key(job_id, username)


def notify_chat_changed(job_id: str, username: str = "") -> None:
    """Signal SSE listeners for a specific job+user that chat messages changed."""
    _chat_runtime.notify_chat_changed(job_id, username=username)


_log_broadcast = _PayloadBroadcast()
_audit_broadcast = _PayloadBroadcast()


def _chat_delta_channel(job_id: str, username: str) -> _PayloadBroadcast:
    """The fragment channel for one authenticated user's turn."""
    return _chat_runtime.chat_delta_channel(job_id, username)


def publish_chat_delta(key: str, frame: dict[str, Any]) -> None:
    """Push one chat frame to that channel's streams."""
    _chat_runtime.publish_chat_delta(key, frame)


def _chat_delta_publisher(
    job_id: str, username: str, message_id: int
) -> Callable[[str], None]:
    """The ``on_delta`` callable for one turn: fragments tagged with their row id."""
    return _chat_runtime.chat_delta_publisher(job_id, username, message_id)


def notify_audit_event(event: dict[str, Any]) -> None:
    """Broadcast one stored audit event to /api/admin/audit/stream listeners."""
    _audit_broadcast.publish(event)


async def _queue_sse_events(
    request: Request,
    subscription: _PayloadSubscription,
    render: Callable[[Any], str | None],
    gap_event: str = "",
    auth_check: Callable[[], Awaitable[bool]] | None = None,
) -> AsyncIterator[str]:
    """Yield rendered SSE chunks from a subscription's queue until the client leaves.

    ``render`` returns the wire chunk, or ``None`` to drop a payload the
    subscription does not want. A quiet queue yields a keepalive comment. When
    payloads were dropped for a slow subscriber, a ``gap_event`` chunk reports the
    count at the next payload **or** at the next keepalive — a burst dropped into
    an emptying queue is reported within one keepalive window, not "eventually, if
    something else follows". An empty ``gap_event`` stays silent.
    """
    # Flush a comment immediately: the browser fires EventSource.onopen on the
    # first bytes, so without this the client shows "connecting" until the first
    # event or the keepalive window elapses.
    yield ": connected\n\n"
    while not await request.is_disconnected():
        timed_out = False
        try:
            payload = await asyncio.wait_for(
                subscription.queue.get(), timeout=_SSE_KEEPALIVE_SECONDS
            )
        except TimeoutError:
            timed_out = True
        if auth_check is not None and not await auth_check():
            break
        if gap_event and (dropped := subscription.take_dropped()):
            yield f"event: {gap_event}\ndata: {json.dumps({'dropped': dropped})}\n\n"
        if timed_out:
            yield ": keepalive\n\n"
            continue
        if (chunk := render(payload)) is not None:
            yield chunk


def set_chat_prep_phase(
    job_id: str, username: str, phase: str, detail: str = ""
) -> None:
    """Record the current chat workspace-preparation phase and notify listeners."""
    _chat_runtime.set_chat_prep_phase(job_id, username, phase, detail)


def clear_chat_prep_phase(job_id: str, username: str) -> None:
    """Drop the preparation phase once init finished (or failed)."""
    _chat_runtime.clear_chat_prep_phase(job_id, username)


def _make_sse_stream(
    request: Request,
    listeners: set[asyncio.Event],
    event_name: str,
    per_key_listeners: dict[str, set[asyncio.Event]] | None = None,
    listener_key: str = "",
    *,
    auth_check: Callable[[], Awaitable[bool]] | None = None,
) -> StreamingResponse:
    """Create a generic SSE stream that sends a named event when signaled.

    Args:
        request: The incoming HTTP request (for disconnect detection).
        listeners: Global listener set (used when per_key_listeners is None).
        event_name: SSE event name to send (e.g. 'dashboard-changed').
        per_key_listeners: Optional per-key listener dict (e.g. per job_id).
        listener_key: Key into per_key_listeners (e.g. the job_id).
        auth_check: Optional async re-authorization check run on each wake/keepalive.
    """

    async def event_generator() -> AsyncIterator[str]:
        global _sse_connections
        my_event = asyncio.Event()
        wait_task: asyncio.Task[Any] | None = None

        # Register
        if per_key_listeners is not None:
            per_key_listeners.setdefault(listener_key, set()).add(my_event)
        else:
            listeners.add(my_event)
        _sse_connections += 1

        try:
            while True:
                my_event.clear()
                try:
                    wait_task = asyncio.create_task(my_event.wait())
                    done, pending = await asyncio.wait(
                        [wait_task],
                        timeout=_SSE_KEEPALIVE_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    wait_task = None
                except asyncio.CancelledError:
                    break

                if auth_check is not None and not await auth_check():
                    break

                if not done:
                    yield ": keepalive\n\n"
                    continue

                if await request.is_disconnected():
                    break

                if my_event.is_set():
                    yield f"event: {event_name}\ndata: refresh\n\n"
        finally:
            _sse_connections -= 1
            if wait_task is not None:
                wait_task.cancel()
            if per_key_listeners is not None:
                bucket = per_key_listeners.get(listener_key)
                if bucket is not None:
                    bucket.discard(my_event)
                    if not bucket:
                        per_key_listeners.pop(listener_key, None)
            else:
                listeners.discard(my_event)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# Semaphore to limit concurrent track_user tasks
_track_user_semaphore = asyncio.Semaphore(10)


async def _safe_track_user(username: str) -> None:
    """Track user activity with bounded concurrency, swallowing any errors."""
    try:
        async with _track_user_semaphore:
            await storage.track_user(username)
    except Exception:
        logger.debug("Failed to track user activity for %s", username, exc_info=True)


_LOG_FILE = get_log_file()

logger = get_child_logger(__name__)

# Install job_id filter on ALL logger handlers so module loggers
# (which use propagate=False via python-simple-logger) get the prefix.
_job_id_filter = JobIdFilter()


def _install_job_id_filter() -> None:
    """Attach JobIdFilter to every handler on every known logger."""
    for _logger in _known_loggers():
        for handler in _logger.handlers:
            if _job_id_filter not in handler.filters:
                handler.addFilter(_job_id_filter)


def _apply_log_file_settings() -> None:
    """(Re)build the shared file handler with the current log-budget settings."""
    enable_log_file(reconfigure=True)
    # Unconditional: the sweep covers the console handlers too, so gating it on
    # a non-None file handler would drop [job_id=…] from the console whenever
    # the data directory is not writable. Its own guard keeps it idempotent.
    _install_job_id_filter()


# One file handler for the whole process, enabled before the job_id filter is
# installed so the shared handler carries it (#477). Server only — never the CLI.
_apply_log_file_settings()


async def _attach_token_usage(
    job_id: str, result_data: dict[str, Any], *, detailed: bool = True
) -> None:
    """Attach token usage summary to result data. Best-effort \u2014 never raises."""
    try:
        token_summary = await build_token_usage_summary(job_id, detailed=detailed)
        if token_summary:
            result_data["token_usage"] = token_summary.model_dump(mode="json")
    except Exception:  # best-effort token tracking must never fail the job
        logger.debug("Failed to attach token usage for job %s", job_id, exc_info=True)


async def _bind_job_id(job_id: str) -> None:
    """FastAPI dependency that binds job_id to the logging context."""
    job_id_var.set(job_id)


# --- Audit trail (#379) ---

# Audit detail names that carry an *identifier* (a setting/provider name), not a
# value. ``is_sensitive_key`` matches the "key" substring in all of them, so
# they are exempted explicitly — the value they name is never included.
_AUDIT_SAFE_DETAIL_KEYS: frozenset[str] = frozenset(
    {
        "key",
        "keys",
        "changed_keys",
        "redacted_keys",
        # A yes/no fact about a provider's stored credential, added by the
        # details matrix (#379) — the credential itself is never recorded.
        "had_stored_key",
    }
)

# The only actions the volume guard throttles (#379) — the ones any caller can
# emit per request, so no flood of them may push a real event out of the trail.
# Most are unauthenticated (logins, SSO refusals, device starts); two are not:
# `auth.sso_login_start` is also written for a `mode=link` start by a signed-in
# reviewer, which is why the guard is about *repeatability* rather than about the
# absence of a credential. Named for the property, not for "failure": one member
# (`auth.sso_device_started`) is a success row that is equally cheap to produce.
# The budget itself is `audit_auth_failure_max_per_minute`, whose name predates
# these members and is kept for config compatibility.
#: The throttle budget is spent **per family**, never across them. A single shared
#: budget let an anonymous flood of SSO starts drop the `auth.login_failed` rows
#: an incident is reconstructed from — the noisy family must not be able to spend
#: the quiet one's allowance.
_AUDIT_THROTTLE_GROUPS: dict[str, frozenset[str]] = {
    # What a credential guesser produces: the trail an investigation reads. The
    # SSO flow has the same unauthenticated-refusal surface (callback refusals,
    # ticket failures, /link credential failures), so it belongs here.
    "credential_failure": frozenset(
        {
            "auth.login_failed",
            "auth.login_blocked",
            "auth.sso_login_failed",
            "auth.sso_login_blocked",
        }
    ),
    # Anonymous entry points a stranger can drive at request rate. Each row is
    # cheap to produce without a credential: a device-flow start is a public POST,
    # an SSO login/link start is a public GET whose provider names are enumerable
    # from /api/auth/sso/providers, a refused approval is reached by trying codes,
    # and a proxy name outside ALLOWED_USERS is refused on every request.
    "anonymous_start": frozenset(
        {
            "auth.sso_device_started",
            "auth.sso_login_start",
            "auth.sso_device_approve_refused",
            "auth.proxy_provision_refused",
        }
    ),
}

#: Union of the families: what the throttle applies to at all. Kept derived, so a
#: new action cannot join one list and be missed by the other.
_AUDIT_THROTTLED_ACTIONS: frozenset[str] = frozenset().union(
    *_AUDIT_THROTTLE_GROUPS.values()
)


def audit_throttle_actions(action: str) -> tuple[str, ...] | None:
    """The actions sharing ``action``'s per-minute budget, or ``None``.

    Args:
        action: The audit action about to be written.

    Returns:
        The family's actions (what the budget counts), or ``None`` when the action
        is not throttled at all.
    """
    for actions in _AUDIT_THROTTLE_GROUPS.values():
        if action in actions:
            return tuple(sorted(actions))
    return None


# Credential-shaped content inside a free-text detail value (#379). Each
# alternative matches only the secret itself, so the sentence around it survives:
# a PEM private key block or a known credential prefix.
_AUDIT_SECRET_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|(?:sk-|ddsat_|ddapp_|ghp_|github_pat_|xox[baprs]-|AKIA)[A-Za-z0-9_-]+",
    re.DOTALL,
)
# A long bare run is only credential-shaped if it *looks* random (see the
# predicate below): pytest node ids are dot-separated and identifiers are
# camelCase, so neither is a single random-looking run.
_AUDIT_RUN_RE = re.compile(r"[A-Za-z0-9_-]{24,}")
# A bare lowercase hex string is a digest we record on purpose, not a
# credential: leave the whole value alone. Only the detail names below qualify —
# they are the hashes we compute ourselves. Anywhere else a hex token is
# scrubbed like any other run.
_AUDIT_HEX_DIGEST_RE = re.compile(r"\A[0-9a-f]{24,}\Z")
_AUDIT_DIGEST_DETAIL_KEYS: frozenset[str] = frozenset({"sql_hash"})
# A detail that names a destination the create call used (the tracker's link,
# repository, site or project). Those are identifiers, and a repository named
# ``OpenShiftVirtualization2024`` is credential-shaped to the bare-run heuristic
# below — which would leave the row's own destination unreadable. A known
# credential prefix is still scrubbed. The exemption covers a destination this
# process RESOLVED or validated, never text a caller typed: a value that is
# merely stored under one of these names still has to be shaped like one (see
# :func:`_refused_issue_details`).
_AUDIT_DESTINATION_DETAIL_KEYS: frozenset[str] = frozenset(
    {"url", "repo", "site", "jira_project"}
)
# A lowercase letters-and-digits run of this length with no separator is the
# shape of a hex/base32 blob, the one id-like form that is also credential-like.
_AUDIT_BARE_BLOB_MIN_LENGTH = 32
_AUDIT_LOWER_ALNUM_RE = re.compile(r"\A[0-9a-z]+\Z")

# Longest username the login endpoint will consider. Anything longer cannot
# name an account (usernames are at most 50 characters), so it is refused like
# a bad credential and only its first 256 characters are recorded.
_LOGIN_MAX_USERNAME_LENGTH = 256


def _looks_like_secret_run(run: str) -> bool:
    """Is this bare run a random token rather than an identifier or an id?

    A random token almost always changes letter case from one character to the
    next (``AbCdEf...``); a camelCase/PascalCase identifier changes case only at
    word boundaries (``testChargeDeclinesWhenCardExpired``: 5 of 32). So a run
    without digits is credential-shaped when case changes on at least half the
    letter-to-letter transitions.

    A digit on its own proves nothing: ``uuid4`` job ids, ``test_foo_20240101``
    style names and ``claude-sonnet-4-5-20250929`` all carry digits and must
    stay readable in the trail. With digits in it, a run is credential-shaped
    only when it is *also* credential-like: mixed case, or a bare lowercase
    hex/base32 blob of 32+ characters. A known credential prefix never reaches
    this predicate — ``_AUDIT_SECRET_RE`` already matched it.
    """
    letters = [char for char in run if char.isalpha()]
    if any(char.isdigit() for char in run):
        if any(char.isupper() for char in letters) and any(
            char.islower() for char in letters
        ):
            return True
        return (
            len(run) >= _AUDIT_BARE_BLOB_MIN_LENGTH
            and _AUDIT_LOWER_ALNUM_RE.match(run) is not None
        )
    transitions = len(letters) - 1
    if transitions < 1:
        return False
    changes = sum(
        1
        for previous, current in itertools.pairwise(letters)
        if previous.isupper() != current.isupper()
    )
    return changes / transitions >= 0.5


def _scrub_audit_text(
    value: str, *, digest: bool = False, destination: bool = False
) -> str:
    """Replace credential-shaped substrings in one free-text value.

    ``digest`` keeps a whole-value lowercase hex digest. Only
    :func:`_redact_details` sets it, and only for
    :data:`_AUDIT_DIGEST_DETAIL_KEYS` — hashes this process computes itself.
    ``destination`` keeps the bare runs of a value named in
    :data:`_AUDIT_DESTINATION_DETAIL_KEYS`: those name a destination, not free
    text.

    Detail values only: identity is not a detail. A username is what the trail
    exists to show ("what did user X do", "which name is under attack"), so
    ``actor``, ``target_id`` and the message are stored verbatim.
    """
    if digest and _AUDIT_HEX_DIGEST_RE.match(value):
        return value
    scrubbed = _AUDIT_SECRET_RE.sub("[redacted]", value)
    if destination:
        return scrubbed
    return _AUDIT_RUN_RE.sub(
        lambda match: (
            "[redacted]" if _looks_like_secret_run(match.group()) else match.group()
        ),
        scrubbed,
    )


def _redact_audit_value(
    value: Any, *, digest: bool = False, destination: bool = False
) -> Any:
    """Scrub one detail value: names for dicts, text for strings, else as-is."""
    if isinstance(value, dict):
        return _redact_details(value)
    if isinstance(value, list):
        return [_redact_audit_value(item) for item in value]
    if isinstance(value, str):
        return _scrub_audit_text(value, digest=digest, destination=destination)
    return value


def _redact_details(details: dict[str, Any] | None) -> dict[str, Any]:
    """Drop detail entries whose name marks them as secret, scrub the rest.

    Reuses ``is_sensitive_key`` (SENSITIVE_KEYS plus the password/token/secret/
    key name heuristic), so a newly added credential field is scrubbed from the
    audit trail without a second list to maintain. Values are never truncated:
    an entry that survives is stored whole; a secret pasted into free text
    (no credential-shaped key name) is replaced in place, never the entry.
    """
    return {
        name: _redact_audit_value(
            value,
            digest=name in _AUDIT_DIGEST_DETAIL_KEYS,
            destination=name in _AUDIT_DESTINATION_DETAIL_KEYS,
        )
        for name, value in (details or {}).items()
        if name in _AUDIT_SAFE_DETAIL_KEYS or not is_sensitive_key(name)
    }


def _is_port(text: str) -> bool:
    """A bounded decimal port (1-65535).

    ``str.isdigit()`` alone admits Unicode digits and text of any length; both
    make ``int()`` raise on caller-supplied input.
    """
    return (
        text.isascii() and text.isdigit() and len(text) <= 5 and 1 <= int(text) <= 65535
    )


def _parse_forwarded_ip(raw_hop: str) -> str | None:
    """The canonical address in one ``X-Forwarded-For`` hop, or ``None``.

    The header is caller text until it is parsed, so a hop that is not a
    well-formed address is rejected whole (``unknown``, a token, a scoped IPv6
    literal, an empty or out-of-range port, trailing junk): no bare address is
    salvaged out of a malformed hop. Ports are accepted and dropped; an
    unbracketed token is taken whole, because a bare IPv6 literal has no port to
    strip and its last group is an address, never a port.
    """
    candidate = raw_hop.strip()
    if not candidate or "%" in candidate:
        return None
    if candidate.startswith("["):
        host, separator, remainder = candidate[1:].partition("]")
        if not separator:
            return None
        if remainder and (not remainder.startswith(":") or not _is_port(remainder[1:])):
            return None
        return _canonical_ip(host)
    address = _canonical_ip(candidate)
    if address is not None:
        return address
    # Only a single colon can be host:port — more would be a bare IPv6 literal.
    if candidate.count(":") == 1:
        host, _, port = candidate.partition(":")
        if _is_port(port):
            return _canonical_ip(host)
    return None


def _canonical_ip(value: str) -> str | None:
    """``ipaddress``-validated canonical text, or ``None``."""
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def _audit_request_ip(request: Request | None) -> str | None:
    """Client IP for the audit row, from the proxy when one is trusted.

    ``X-Forwarded-For`` is caller text unless a proxy is trusted, so it is used
    only behind ``TRUST_PROXY_HEADERS`` and only once validated as an address.
    Only the first (client) hop is read; when it is absent or malformed the
    socket peer is recorded — the header is not trusted for the next hop.
    ``None`` only when there is no peer at all — a non-request background event.
    """
    if request is None:
        return None
    if get_settings().trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            parsed = _parse_forwarded_ip(forwarded.split(",")[0])
            if parsed:
                return parsed
    peer = getattr(getattr(request, "client", None), "host", None)
    return (_sanitize_control_chars(peer).strip() or None) if peer else None


async def record_audit(
    *,
    action: str,
    actor: str,
    message: str,
    actor_role: str | None = None,
    is_admin: bool = False,
    target_type: str | None = None,
    target_id: str | None = None,
    outcome: Literal["success", "failure", "denied"] = "success",
    details: dict[str, Any] | None = None,
    request: Request | None = None,
) -> dict[str, Any] | None:
    """Record one audited action: the ``[AUDIT]`` log line plus a DB row.

    ``message`` is the human-readable half (the pre-existing wording, so log
    consumers keep matching); ``details`` is the structured half, scrubbed by
    :func:`_redact_details` so no secret can reach the table.

    ``actor``, ``target_id`` and the log line are stored verbatim (#379): the
    trail exists to attribute actions to a name, so redacting identity made it
    useless for its purpose. A username that happens to look like a token is
    still a username. The login endpoint bounds what it accepts, so an
    over-long attempt is truncated there, never here.

    Role and admin flag default to the request's authenticated state. Never
    raises: an audit failure must not fail the action being audited. Returns the
    stored event, or ``None`` when nothing was stored (a write failure or a
    throttled attempt) — callers that must not silently lose the record check it.

    ``auth.login_failed`` / ``auth.login_blocked`` are volume-guarded (#379):
    once one actor has ``audit_auth_failure_max_per_minute`` rows for those
    actions in the last minute — or the server as a whole has ten times that,
    so cycling usernames buys nothing — the row is skipped. The budget is
    bounded per username N, N×10 server-wide, plus at most N rescued rows per
    window for attempts against existing accounts, so no flood of junk
    usernames can starve the evidence for the real target and the window total
    never exceeds N×11 rows. The budget is checked in the same
    transaction as the insert, so parallel attempts cannot all pass a stale
    count. The log line above still fires, a summary line is logged per window,
    and the drop is counted in health. Every other action is always stored.
    """
    # Fully formatted on purpose: the wording is what log consumers match on.
    # ``dedup_exempt`` (see logging_context.RootcozDuplicateFilter) keeps a
    # repeated audit line: two identical attempts are two pieces of evidence.
    logger.info(f"[AUDIT] {message}", extra={"dedup_exempt": True})
    resolved_actor = actor or "anonymous"
    throttle: storage.AuditThrottle | None = None
    family = audit_throttle_actions(action)
    if family is not None:
        limit = get_settings().audit_auth_failure_max_per_minute
        if limit > 0:
            throttle = storage.AuditThrottle(
                limit=limit,
                actions=family,
                since=storage.audit_timestamp(
                    datetime.now(UTC) - timedelta(seconds=60)
                ),
            )
    resolved_role = actor_role
    resolved_admin = is_admin
    if request is not None:
        principal = auth_principal.get_principal(request)
        resolved_role = resolved_role or (
            principal.role if principal.authenticated else None
        )
        resolved_admin = resolved_admin or principal.is_admin
    try:
        event = await storage.insert_audit_event(
            action=action,
            actor=resolved_actor,
            actor_role=resolved_role,
            is_admin=resolved_admin,
            target_type=target_type,
            target_id=target_id,
            outcome=outcome,
            details=_redact_details(details),
            request_ip=_audit_request_ip(request),
            throttle=throttle,
        )
    except sqlite3.Error, OSError:
        failures = record_audit_write_failure()
        logger.exception(
            "[AUDIT] Failed to persist audit event '%s' by '%s'"
            " (%d audit write failure(s) this process)",
            action,
            resolved_actor,
            failures,
            extra={"dedup_exempt": True},
        )
        return None
    if event is None:
        assert throttle is not None  # only a throttled insert can skip
        record_audit_auth_suppression(resolved_actor, throttle.limit)
        return None
    notify_audit_event(event)
    return event


# Reason code per refusal class: short, stable and never derived from the
# request body, so an audit row cannot carry what it is meant to protect.
_AUDIT_REASON_BY_STATUS = {
    400: "invalid_request",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "payload_too_large",
    422: "invalid_payload",
    502: "upstream_failure",
}
_AUDIT_DENIED_STATUSES = frozenset({401, 403})


def _audit_rejection(exc: HTTPException) -> tuple[Literal["failure", "denied"], str]:
    """``(outcome, reason)`` for a request the handler refused."""
    return (
        "denied" if exc.status_code in _AUDIT_DENIED_STATUSES else "failure",
        _AUDIT_REASON_BY_STATUS.get(exc.status_code, f"http_{exc.status_code}"),
    )


async def _record_refused_attempt(
    *,
    action: str,
    request: Request,
    message: str,
    target_type: str | None = None,
    target_id: str = "",
    exc: HTTPException,
    details: dict[str, Any] | None = None,
    denied: bool = False,
) -> None:
    """Audit one attempt the handler refused, so an early exit still leaves a row.

    Called from ``except HTTPException`` on every endpoint that must record one
    row per attempt: the reason is a fixed code (never request text) and the
    error detail the client sees is not copied into the trail. ``denied`` marks
    a handler whose every refusal is an access/shape denial rather than a
    failed action.

    ``target_type``/``target_id`` are optional: a refusal can happen before
    there is a target to name (a submission that never produced a job, a bulk
    write with no single job), and an unnamed target stays NULL rather than
    being invented.
    """
    outcome, reason = _audit_rejection(exc)
    if denied:
        outcome = "denied"
    await record_audit(
        action=action,
        actor=auth_principal.get_principal(request).username,
        message=f"{message} ({outcome}: {reason})",
        target_type=target_type,
        target_id=target_id or None,
        outcome=outcome,
        details={"reason": reason, **(details or {})},
        request=request,
    )


def _refusal_exception(exc: Exception, *, status_code: int = 400) -> HTTPException:
    """The ``HTTPException`` a refusal surfaced as.

    The storage layer raises ``ValueError`` for a payload it rejects, which the
    endpoint already converts to a 4xx (``status_code``); auditing the attempt
    and answering the client must therefore come from the same exception.
    """
    if isinstance(exc, HTTPException):
        return exc
    return HTTPException(status_code=status_code, detail=str(exc))


async def _record_failed_attempt(
    *,
    action: str,
    request: Request,
    message: str,
    target_type: str | None = None,
    target_id: str = "",
    reason: str = "internal_error",
    details: dict[str, Any] | None = None,
) -> None:
    """Audit one attempt that failed for a reason with no HTTP status.

    The error twin of :func:`_record_refused_attempt`: an unexpected error
    (a write that raised, a dependency that broke) still leaves the one row the
    endpoint promised, and the handler re-raises so the client sees the same
    error it saw before auditing existed.
    """
    await record_audit(
        action=action,
        actor=auth_principal.get_principal(request).username,
        message=f"{message} (failure: {reason})",
        target_type=target_type,
        target_id=target_id or None,
        outcome="failure",
        details={"reason": reason, **(details or {})},
        request=request,
    )


# Statuses that indicate the analysis is still in progress.
IN_PROGRESS_STATUSES = ("pending", "running", "waiting")

# Monotonic timestamp of the last audit prune — retention runs at most daily.
_DAILY_PRUNE_INTERVAL_SECONDS = 24 * 3600
_last_audit_prune_at: float = 0.0


def _daily_prune_slot_open(last_run: float) -> bool:
    """True when a daily-throttled prune may run now (never run ⇒ open)."""
    return not last_run or _time.monotonic() - last_run >= _DAILY_PRUNE_INTERVAL_SECONDS


async def prune_audit_events_periodically() -> int:
    """Delete expired audit events and enforce ``AUDIT_MAX_ROWS``, at most daily.

    ``audit_retention_days`` = 0 disables age pruning (events kept forever) and
    ``audit_max_rows`` = 0 disables the size ceiling; with both off nothing is
    deleted. Returns the number of rows deleted — zero when the interval has
    not elapsed or both limits are off.
    """
    global _last_audit_prune_at
    settings = get_settings()
    days = settings.audit_retention_days
    max_rows = settings.audit_max_rows
    if days <= 0 and max_rows <= 0:
        return 0
    now = _time.monotonic()
    if not _daily_prune_slot_open(_last_audit_prune_at):
        return 0
    deleted = 0
    try:
        if days > 0:
            cutoff = storage.audit_timestamp(datetime.now(UTC) - timedelta(days=days))
            expired = await storage.prune_audit_events(cutoff)
            deleted += expired
            if expired:
                logger.info(
                    "Audit retention: deleted %d audit event(s) older than %d days",
                    expired,
                    days,
                )
        over_cap = await storage.enforce_audit_row_cap(max_rows)
        deleted += over_cap
        if over_cap:
            logger.info(
                "Audit size cap: deleted %d oldest audit event(s) beyond"
                " AUDIT_MAX_ROWS=%d",
                over_cap,
                max_rows,
            )
    except sqlite3.Error, OSError:
        logger.warning("Audit pruning failed", exc_info=True)
        return 0
    # Stamped only on success: a failed prune must not consume the daily
    # slot, so the next hourly call retries instead of skipping 24 hours.
    _last_audit_prune_at = now
    return deleted


_last_results_prune_at: float = 0.0
_results_retention_stuck_ids: set[str] = set()  # ids that failed to delete
_results_retention_cleanup_pending: set[str] = set()  # deleted ids, cleanup failed
_results_prune_in_flight: bool = False


def _retention_row_needed(stats: Mapping[str, Any]) -> bool:
    """True when a pass must leave an audit row: it attempted something or failed."""
    return bool(
        stats.get("candidates")
        or stats.get("failed")
        or stats.get("error")
        or stats.get("cleanup_failed")
    )


async def _record_results_retention_audit(
    retention_days: int, max_rows: int, stats: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Write the pass's one summary row; ``None`` when it could not be stored.

    ``details["job_ids"]`` carries every deleted id — never truncated, because a
    truncated list is a list nobody can act on. Every value is an integer, an id,
    a fixed code or a timestamp, so ``_redact_details`` has nothing to scrub and
    no exception text can reach the trail.
    """
    failed = list(stats.get("failed") or [])
    cleanup_failed = list(stats.get("cleanup_failed") or [])
    error = str(stats.get("error") or "")
    if error:
        reason = error
    elif cleanup_failed:
        reason = "cleanup_failed"
    elif failed:
        reason = "partial_failure"
    else:
        reason = ""
    details: dict[str, Any] = {
        "retention_days": retention_days,
        "max_rows": max_rows,
        "deleted_jobs": int(stats.get("deleted") or 0),
        "failed_jobs": len(failed),
        "skipped_jobs": int(stats.get("skipped") or 0),
        "cleanup_failed_jobs": len(cleanup_failed),
        "truncated": bool(stats.get("truncated")),
        "job_ids": list(stats.get("deleted_ids") or []),
    }
    # Only when something went: an empty window is an absence, and a "" would
    # read as a value an operator has to interpret.
    oldest = str(stats.get("oldest_deleted_at") or "")
    newest = str(stats.get("newest_deleted_at") or "")
    if oldest and newest:
        details["oldest_deleted_at"] = oldest
        details["newest_deleted_at"] = newest
    if reason:
        details["reason"] = reason
    return await record_audit(
        action="storage.results_retention",
        actor="system",
        actor_role="system",
        message=(
            f"Results retention deleted {details['deleted_jobs']} job(s)"
            f" (retention_days={retention_days}, max_rows={max_rows})"
        ),
        target_type="storage",
        outcome="failure" if (failed or error or cleanup_failed) else "success",
        details=details,
    )


async def _report_results_retention(
    retention_days: int, max_rows: int, stats: dict[str, Any]
) -> int:
    """Audit, log, apply the stuck guard and stamp the slot when the pass succeeded."""
    global _last_results_prune_at

    failed = list(stats.get("failed") or [])
    cleanup_failed = list(stats.get("cleanup_failed") or [])
    deleted = int(stats.get("deleted") or 0)
    skipped = int(stats.get("skipped") or 0)
    if (
        _retention_row_needed(stats)
        and (await _record_results_retention_audit(retention_days, max_rows, stats))
        is None
    ):
        # ``record_audit`` never raises, so a failed insert is only visible as
        # ``None``. The row is not retried: the next wake finds nothing left to
        # delete, so this line is the only record of what went.
        stats["error"] = "audit_write_failed"
        logger.warning(
            "Results retention: the audit row could not be written — %s",
            json.dumps(stats, default=str),
        )
    if deleted or skipped:
        logger.info(
            "Results retention: deleted %d job(s), skipped %d"
            " (retention_days=%d, max_rows=%d, window %s..%s)",
            deleted,
            skipped,
            retention_days,
            max_rows,
            stats.get("oldest_deleted_at") or "-",
            stats.get("newest_deleted_at") or "-",
        )
    else:
        logger.debug("Results retention: nothing to delete")
    if failed:
        logger.warning(
            "Results retention: %d job(s) could not be deleted: %s",
            len(failed),
            ", ".join(str(item.get("job_id")) for item in failed),
        )
    if stats.get("truncated"):
        logger.warning(
            "Results retention: more candidates than one pass may delete;"
            " the rest continues on the next hourly check"
        )
    # A job that cannot be deleted costs one row per process, not an hourly
    # storm: the next pass excludes it, does nothing and stamps the slot.
    stuck = {str(item.get("job_id")) for item in failed}
    if stuck - _results_retention_stuck_ids:
        logger.warning(
            "Results retention: leaving %d job(s) out of later passes this process: %s",
            len(stuck - _results_retention_stuck_ids),
            ", ".join(sorted(stuck - _results_retention_stuck_ids)),
        )
    _results_retention_stuck_ids.update(stuck)
    # Same predicate as the audit row: a failed, truncated or cleanup-failed pass
    # must not consume the daily slot, so the next hourly wake retries.
    if (
        not stats.get("error")
        and not failed
        and not cleanup_failed
        and not stats.get("truncated")
    ):
        _last_results_prune_at = _time.monotonic()
    return deleted


async def prune_results_periodically() -> int:
    """Delete the jobs the retention settings name, at most once a day.

    Both limits ``0`` disables the whole pass — the default, so an upgrade changes
    no behaviour. Returns the number of jobs deleted.
    """
    global _results_prune_in_flight

    settings = get_settings()
    days = settings.results_retention_days
    max_rows = settings.results_max_rows
    if days <= 0 and max_rows <= 0:
        return 0
    # Ahead of every gate: these jobs are already deleted and only their cleanup
    # is left, so the retry is not a second prune.
    for pending_id in list(_results_retention_cleanup_pending):
        if await _cleanup_deleted_job_disk_state(pending_id):
            _results_retention_cleanup_pending.discard(pending_id)
    if not _daily_prune_slot_open(_last_results_prune_at) or _results_prune_in_flight:
        return 0
    _results_prune_in_flight = True
    # The accumulator is created here and filled by the callee, so the committed
    # counts stay readable however this pass ends.
    stats: dict[str, Any] = {}
    try:
        await storage.prune_results(
            days,
            max_rows,
            exclude=_results_retention_stuck_ids,
            is_protected=_retention_is_protected,
            prepare=_retention_prepare,
            finish=_finish_job_deletion,
            around_chunk=_hold_attachment_run_locks,
            stats=stats,
        )
    except asyncio.CancelledError:
        # Shutdown is the normal path (SHUTDOWN_DRAIN_SECONDS cancels background
        # tasks). Shielded, so the row survives the cancellation it is reporting.
        if _retention_row_needed(stats):
            await asyncio.shield(_record_results_retention_audit(days, max_rows, stats))
        raise
    except Exception:
        # A broad catch, not ``sqlite3.Error``: an unhandled exception would end
        # this task silently, mid-run, with rows already committed.
        logger.warning("Results retention pass failed", exc_info=True)
        stats["error"] = stats.get("error") or "prune_failed"
        await asyncio.shield(_record_results_retention_audit(days, max_rows, stats))
        return 0
    finally:
        _results_prune_in_flight = False
        # Queued here, not in the hook, so a cleanup that *raised* is retried too:
        # these jobs are already deleted and only their workspace is left.
        _results_retention_cleanup_pending.update(
            str(job_id) for job_id in stats.get("cleanup_failed") or ()
        )
    return await _report_results_retention(days, max_rows, stats)


_VALID_GROUP_BY = frozenset(
    {
        "provider",
        "model",
        "call_type",
        "credential_source",
        "user",
        "day",
        "week",
        "month",
        "job",
    }
)
_USER_VALID_GROUP_BY = _VALID_GROUP_BY - {"credential_source", "user"}


def _normalize_optional_param(value: str | None) -> str | None:
    """Normalize blank query parameters to None at the FastAPI boundary."""
    if value is None:
        return None
    return value.strip() or None


def _validate_group_by_param(
    group_by: str | None, valid_values: frozenset[str]
) -> str | None:
    normalized = _normalize_optional_param(group_by)
    if normalized and normalized not in valid_values:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid group_by value. Valid: {', '.join(sorted(valid_values))}",
        )
    return normalized


def _validate_credential_source_param(credential_source: str | None) -> str | None:
    normalized = _normalize_optional_param(credential_source)
    if normalized and normalized not in storage.VALID_CREDENTIAL_SOURCES:
        raise HTTPException(
            status_code=422,
            detail=(
                "Invalid credential_source value. Valid: "
                f"{', '.join(sorted(storage.VALID_CREDENTIAL_SOURCES))}"
            ),
        )
    return normalized


def _read_app_port() -> int:
    """Parse and validate the PORT environment variable.

    Returns:
        The validated integer port number.

    Raises:
        SystemExit: If PORT is not a valid integer or is out of range.
    """
    raw_port = os.environ.get("PORT", "8000")
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise SystemExit(
            f"Invalid PORT environment variable: {raw_port!r}. Must be an integer."
        ) from exc
    if not 1 <= port <= 65535:
        raise SystemExit(
            f"Invalid PORT environment variable: {raw_port!r}. Must be between 1 and 65535."
        )
    return port


# APP_PORT is the single source of truth for the server port.
# Used by both uvicorn bind (run()) and internal AI self-calls (_build_internal_server_url()).
# If overriding, set the PORT env var — the Dockerfile's --port should match.
APP_PORT = _read_app_port()


def _build_internal_server_url() -> str:
    """Build the internal server URL for AI tool access."""
    url = f"http://localhost:{APP_PORT}"
    logger.debug(f"Built internal server_url={url} for AI tool access")
    return url


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _sanitize_control_chars(value: str) -> str:
    """Strip control characters from a string."""
    return _CONTROL_CHAR_RE.sub("", value)


# Brackets let a caller-supplied value forge a bracketed log tag when it is
# echoed into a message (``evil][user=admin]`` rendered ``[user=admin]``), and
# control characters let it start a new line that looks like a real ``[AUDIT]``
# record. Control bytes are dropped by the one helper the URL funnel uses, so
# only the bracket rule lives here.
_ECHO_UNSAFE_RE = re.compile(r"[\[\]]")


def _echo_safe_text(value: str) -> str:
    """The text a caller-supplied identifier may contribute to a message.

    Removes control characters and brackets so the value can neither split the
    line nor reproduce a ``[user=…]`` / ``[AUDIT]`` tag, then scrubs
    credential-shaped substrings. Stored identity and detail values keep their
    raw form -- this is only for the copy that is rendered.
    """
    if not value:
        return ""
    return _scrub_audit_text(_ECHO_UNSAFE_RE.sub("", strip_nonprintable(value)))


def resolve_failure_review(
    reviews: dict[str, dict[str, Any]],
    test_name: str,
    child_job_name: str = "",
    child_build_number: int = 0,
) -> dict[str, Any] | None:
    """Resolve the review entry for a single test, honoring child scoping.

    Exact-build child reviews take precedence over wildcard (build 0) ones.
    A child-scoped test never matches a top-level (bare-name) review and
    vice versa, matching report-page semantics. Returns the review dict only
    when it represents a completed review carrying a username.
    """
    keys: tuple[str, ...]
    if child_job_name:
        keys = (
            storage.review_key(test_name, child_job_name, child_build_number),
            storage.review_key(test_name, child_job_name),
        )
    else:
        keys = (test_name,)
    for key in keys:
        entry = reviews.get(key)
        if entry and entry.get("reviewed") and entry.get("username"):
            return entry
    return None


def _extract_base_url() -> str:
    """Extract the external base URL for building public-facing links.

    When ``PUBLIC_BASE_URL`` is set, it is used directly as the trusted
    origin.  Otherwise the function returns an empty string so that
    callers produce relative URLs, avoiding host-header injection.

    Returns:
        Base URL without trailing slash (e.g. "https://example.com"),
        or an empty string when no trusted origin is configured.
    """
    settings = get_settings()
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")

    logger.debug(
        "PUBLIC_BASE_URL is not set; returning empty base URL (relative paths)"
    )
    return ""


def _build_report_context(
    include_links: bool,
    base_url: str,
    job_id: str,
    result_data: dict[str, Any],
    child_job_name: str = "",
    child_build_number: int = 0,
    matched_child: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Build report URL and Jenkins URL for bug preview endpoints.

    When ``include_links`` is *True* the returned URLs are fully-qualified
    hyperlinks.  Otherwise plain-text identifiers are returned so that
    previews remain useful without clickable links.

    When ``child_job_name`` is provided, the Jenkins URL is scoped to the
    specific child job instead of the parent pipeline.  This prevents
    sibling child job context from leaking into issue previews.

    Args:
        include_links: Whether to produce full hyperlinks.
        base_url: The external base URL of the service.
        job_id: The stored job identifier.
        result_data: Raw result dict from storage (contains jenkins_url, job_name, etc.).
        child_job_name: Optional child job name to scope the Jenkins URL.
        child_build_number: Optional child build number (0 = match by name only).
        matched_child: Pre-resolved child dict to avoid a redundant lookup.

    Returns:
        A ``(report_url, jenkins_url)`` tuple.
    """
    jenkins_url = result_data.get("jenkins_url", "")

    # Scope to child job when specified
    child: dict[str, Any] | None = matched_child
    if child_job_name and child is None:
        child = _find_child_job_in_result(
            result_data, child_job_name, child_build_number
        )
    if child_job_name and child:
        jenkins_url = child.get("jenkins_url") or ""
    elif child_job_name:
        logger.debug(
            "Child job '%s' not found in result; falling back to parent URL",
            child_job_name,
        )

    if include_links and base_url:
        report_url = f"{base_url}/results/{job_id}"
    else:
        report_url = f"/results/{job_id}"

    # Always fall back to display_name/job_name when there is no real
    # Jenkins URL so that file/raw analyses retain a human-readable label
    # in GitHub/Jira previews.
    if not jenkins_url:
        # Use child job context when scoped to a child, parent context otherwise
        if child_job_name and child:
            job_name = child.get("job_name", "")
            build_number = child.get("build_number")
        else:
            job_name = result_data.get("display_name") or result_data.get(
                "job_name", ""
            )
            build_number = result_data.get("build_number")
        if job_name and build_number:
            jenkins_url = f"{job_name} #{build_number}"
        else:
            jenkins_url = job_name or ""

    return report_url, jenkins_url


def _attach_result_links(
    payload: dict[str, Any], base_url: str, job_id: str
) -> dict[str, Any]:
    """Attach ``base_url`` and ``result_url`` to a response payload."""
    payload["base_url"] = base_url
    result_url = f"{base_url}/results/{job_id}"
    payload["result_url"] = result_url
    return payload


async def _attach_origin_job_info(result: dict[str, Any]) -> None:
    """Attach re-analysis links (both directions) to the top-level response.

    ``reanalyzed_to_job_ids`` lists the re-analyses of this job (forward
    links, appended in enqueue order); ``reanalyzed_from_job_id`` and
    ``origin_job_name`` describe this job's origin.  Prefers the
    denormalized ``reanalyzed_from_job_name`` stored at creation time;
    falls back to a DB lookup for legacy data.
    """
    params = (result.get("result") or {}).get("request_params", {})
    forward_links = params.get("reanalyzed_to_job_ids") or []
    if isinstance(forward_links, list) and forward_links:
        result["reanalyzed_to_job_ids"] = forward_links
    origin_id = params.get("reanalyzed_from_job_id", "")
    if not origin_id:
        return
    result["reanalyzed_from_job_id"] = origin_id

    # Fast path: use denormalized name stored at re-analysis creation time
    stored_name = params.get("reanalyzed_from_job_name", "")
    if stored_name:
        result["origin_job_name"] = stored_name
        return

    # Fallback for legacy data: resolve via DB lookup
    try:
        origin = await get_result(origin_id)
    except Exception:
        logger.warning("Failed to resolve origin job %s", origin_id, exc_info=True)
        origin = None
    if origin and origin.get("result"):
        origin_result = origin["result"]
        result["origin_job_name"] = (
            origin_result.get("display_name")
            or origin_result.get("job_name")
            or origin_id
        )
    else:
        result["origin_job_name"] = origin_id


def _recompose_repo_spec(url: str, ref: str) -> str:
    """Recompose 'url:ref' from stored components. Returns url alone when ref is empty."""
    if not url:
        return ""
    return f"{url}:{ref}" if ref else url


def _is_encrypted_value(value: Any) -> bool:
    """Return True if *value* looks like an undecrypted encrypted field."""
    return isinstance(value, str) and value.startswith("enc:")


def _validate_decrypted_sensitive_fields(decrypted_params: dict[str, Any]) -> None:
    """Fail fast if any sensitive field is still encrypted (key changed / corrupt)."""
    for key in SENSITIVE_KEYS:
        value = decrypted_params.get(key)
        if _is_encrypted_value(value):
            raise HTTPException(
                status_code=400,
                detail=f"Cannot re-analyze: stored {key} could not be decrypted",
            )
    for repo in decrypted_params.get("additional_repos") or []:
        if isinstance(repo, dict) and _is_encrypted_value(repo.get("token")):
            raise HTTPException(
                status_code=400,
                detail="Cannot re-analyze: stored additional_repos token could not be decrypted",
            )


_ANALYSIS_SETTINGS_FIELDS = (
    "ai_provider",
    "ai_model",
    "raw_prompt",
    "issue_prompt",
    "tests_repo_url",
    "tests_repo_token",
    "peer_analysis_max_rounds",
    "enable_jira",
    "jira_project_key",
    "jira_max_results",
    "github_token",
    "ai_call_timeout",
    "max_concurrent_ai_calls",
    "team",
    "tier",
    "version",
    "labels",
)


def _copy_analysis_settings(
    decrypted_params: dict[str, Any], unified_fields: dict[str, Any]
) -> None:
    """Copy analysis settings from stored params to unified request fields."""
    for field in _ANALYSIS_SETTINGS_FIELDS:
        if field in decrypted_params and decrypted_params[field] is not None:
            if field == "tests_repo_url":
                ref = decrypted_params.get("tests_repo_ref", "")
                url = decrypted_params[field]
                unified_fields[field] = f"{url}:{ref}" if ref else url
            else:
                unified_fields[field] = decrypted_params[field]

    if "peer_ai_configs" in decrypted_params:
        unified_fields["peer_ai_configs"] = decrypted_params["peer_ai_configs"]
    if (
        "additional_repos" in decrypted_params
        and decrypted_params["additional_repos"] is not None
    ):
        unified_fields["additional_repos"] = coerce_stored_additional_repos(
            decrypted_params["additional_repos"]
        )

    # Legacy fallback: old stored params may use metadata_labels instead of labels
    if "labels" not in unified_fields and "metadata_labels" in decrypted_params:
        val = decrypted_params["metadata_labels"]
        if val is not None:
            unified_fields["labels"] = val


def _reconstruct_from_params(
    result_data: dict[str, Any],
) -> tuple[UnifiedAnalyzeRequest, Settings]:
    """Reconstruct a UnifiedAnalyzeRequest and Settings from stored request_params.

    Used to resume waiting Jenkins jobs after a server restart.

    Args:
        result_data: Stored result dict containing ``job_name``,
            ``build_number``, and ``request_params``.

    Returns:
        Tuple of (UnifiedAnalyzeRequest, Settings).
    """
    params = decrypt_sensitive_fields(result_data["request_params"])
    # Fail fast if any sensitive field is still encrypted (key changed / corrupt)
    for _key in SENSITIVE_KEYS:
        _val = params.get(_key)
        if _is_encrypted_value(_val):
            raise ValueError(
                f"Cannot resume waiting job: stored {_key} could not be decrypted"
            )
    for _repo in params.get("additional_repos") or []:
        if isinstance(_repo, dict):
            _token = _repo.get("token")
            if _is_encrypted_value(_token):
                raise ValueError(
                    "Cannot resume waiting job: stored additional_repos token "
                    "could not be decrypted"
                )

    analysis_type = params.get("analysis_type", "jenkins")
    unified_fields: dict[str, Any] = {
        "type": analysis_type,
        "job_name": result_data.get("job_name") or params.get("job_name"),
        "build_number": result_data.get("build_number") or params.get("build_number"),
        "name": params.get("name") or None,
        "ai_provider": params.get("ai_provider", ""),
        "ai_model": params.get("ai_model", ""),
        "wait_for_completion": params.get("wait_for_completion", True),
        "poll_interval_minutes": params.get("poll_interval_minutes", 2),
        "max_wait_minutes": params.get("max_wait_minutes", 0),
        "enable_jira": params.get("enable_jira"),
        "raw_prompt": params.get("raw_prompt") or None,
        "issue_prompt": params.get("issue_prompt") or None,
        "tests_repo_url": _recompose_repo_spec(
            params.get("tests_repo_url", ""), params.get("tests_repo_ref", "")
        )
        or None,
        "peer_ai_configs": params.get("peer_ai_configs", []),
        "peer_analysis_max_rounds": params.get("peer_analysis_max_rounds", 3),
        "additional_repos": (
            coerce_stored_additional_repos(params["additional_repos"])
            if params.get("additional_repos") is not None
            else None
        ),
        "tests_repo_token": params.get("tests_repo_token", None),
        "team": params.get("team") or None,
        "tier": params.get("tier") or None,
        "version": params.get("version") or None,
        "labels": params.get("labels", params.get("metadata_labels", [])),
    }
    for jenkins_field in (
        "jenkins_url",
        "jenkins_user",
        "jenkins_password",
        "jenkins_ssl_verify",
        "jenkins_timeout",
        "jenkins_artifacts_max_size_mb",
        "get_job_artifacts",
    ):
        if jenkins_field in params:
            unified_fields[jenkins_field] = params[jenkins_field]

    # The other types' own fields, stored by their source's
    # ``build_request_params``: without them a replay of a prow/file/raw run
    # fails its type validator, so the run cannot be replayed at all.
    for type_field in (
        "prow_job_name",
        "build_id",
        "prow_url",
        "gcs_bucket",
        "gcs_prefix",
        "raw_xml",
        "failures",
        "passed_tests",
        "skipped_tests",
    ):
        if type_field in params:
            unified_fields[type_field] = params[type_field]

    # Rule 2 of #562: a stored malformed URL must degrade, never raise here.
    body = UnifiedAnalyzeRequest.model_validate(
        unified_fields, context={"stored_replay": True}
    )

    # Build Settings from env defaults, then layer stored overrides
    base_settings = get_settings()
    overrides: dict[str, Any] = {}
    settings_fields = [
        "jenkins_url",
        "jenkins_user",
        "jenkins_password",
        "jenkins_ssl_verify",
        "jenkins_timeout",
        "wait_for_completion",
        "poll_interval_minutes",
        "max_wait_minutes",
        "jira_email",
        "jira_project_key",
        "jira_max_results",
        "atlassian_oauth_cloud_id",
        "jira_site_url",
        "ai_call_timeout",
        "max_concurrent_ai_calls",
        "jenkins_artifacts_max_size_mb",
        "get_job_artifacts",
        "peer_analysis_max_rounds",
    ]
    for field in settings_fields:
        if field in params:
            overrides[field] = params[field]
    if "jenkins_artifacts_max_size_mb" in overrides:
        if body.jenkins_artifacts_max_size_mb is None:
            overrides.pop("jenkins_artifacts_max_size_mb", None)
        else:
            overrides["jenkins_artifacts_max_size_mb"] = min(
                body.jenkins_artifacts_max_size_mb,
                base_settings.jenkins_artifacts_max_size_mb,
            )

    # Tests repo URL — use `is not None` so an explicit empty string
    # (clearing the field) is preserved instead of silently dropped.
    stored_tests_repo_url = params.get("tests_repo_url")
    if stored_tests_repo_url is not None:
        recomposed = _recompose_repo_spec(
            stored_tests_repo_url, params.get("tests_repo_ref", "")
        )
        overrides["tests_repo_url"] = recomposed

    # SecretStr fields — use `is not None` to preserve explicit clears.
    if params.get("jira_api_token") is not None:
        overrides["jira_api_token"] = (
            SecretStr(params["jira_api_token"]) if params["jira_api_token"] else None
        )
    if params.get("jira_pat") is not None:
        overrides["jira_pat"] = (
            SecretStr(params["jira_pat"]) if params["jira_pat"] else None
        )
    if params.get("jira_atst_token") is not None:
        overrides["jira_atst_token"] = (
            SecretStr(params["jira_atst_token"]) if params["jira_atst_token"] else None
        )
    # New key wins; the old jira_oauth_access_token key is accepted so
    # request_params stored before the rename still replay exactly.
    stored_oauth_secret = params.get(
        "jira_oauth_client_secret", params.get("jira_oauth_access_token")
    )
    if stored_oauth_secret is not None:
        overrides["jira_oauth_client_secret"] = (
            SecretStr(stored_oauth_secret) if stored_oauth_secret else None
        )
    if params.get("github_token") is not None:
        overrides["github_token"] = (
            SecretStr(params["github_token"]) if params["github_token"] else None
        )
    if "tests_repo_token" in params:
        token_value = params["tests_repo_token"]
        overrides["tests_repo_token"] = (
            SecretStr(token_value) if token_value is not None else None
        )

    # Enable jira
    if params.get("enable_jira") is not None:
        overrides["enable_jira"] = params["enable_jira"]

    if overrides:
        merged_data = base_settings.model_dump(mode="python") | overrides
        merged = Settings.model_validate(merged_data)
    else:
        merged = base_settings

    return body, merged


_background_tasks: set[asyncio.Task[Any]] = set()

#: When this process started. A workspace written after this cannot be a leftover
#: of a dead process, so the startup reclaim leaves it alone.
_PROCESS_STARTED_AT = _time.time()

# Track analysis background tasks by job_id for abort support
_job_tasks: dict[str, asyncio.Task[Any]] = {}

#: How long the shutdown may spend recording the restart mark and letting
#: cancelled tasks unwind -- one budget for both, so the arithmetic below covers
#: the whole shutdown. Task ``finally`` blocks can delete a workspace tree for
#: minutes (#402 A1), so the mark is written *first*: whatever is still running
#: when the budget expires is abandoned by *this* process on its own terms (log
#: line written, DB handle closed) instead of by the kubelet's SIGKILL
#: mid-delete. The number is the residual budget, not a round guess:
#: 60 s grace - 15 s uvicorn ceiling - 5 s to exit = 40, which is all the
#: cleanup time the grace period can actually give. The 15 s lives only in
#: entrypoint.sh (see the chart/tox assertions); app-side code does not repeat
#: it, because a second copy under a "must match" comment is a number nothing
#: checks.
SHUTDOWN_DRAIN_SECONDS = 40


def _remove_job_task(job_id: str) -> Callable[[asyncio.Task[object]], None]:
    """Create a done-callback that removes a job from the task tracker."""

    def _callback(_task: asyncio.Task[object]) -> None:
        _job_tasks.pop(job_id, None)

    return _callback


def _register_job_task(job_id: str, task: asyncio.Task[Any]) -> None:
    """Register an analysis task for tracking and abort support."""
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    task.add_done_callback(_remove_job_task(job_id))
    _job_tasks[job_id] = task


def _spawn_background(coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    """Track *coro* as a background task pinned to the database it starts on.

    A background task outlives the request or the startup pass that spawned it,
    so it must not follow a later ``DB_PATH`` rebind into another file: the
    shutdown drain would then be waiting on a write into a database that is not
    the one the app serves (#409).
    """
    context = contextvars.copy_context()
    context.run(storage.pin_db_path)
    task = asyncio.create_task(coro, context=context)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


async def _preserve_request_params(job_id: str, result_data: dict[str, Any]) -> None:
    """Copy persisted enqueue-time fields from the stored result into result_data.

    The initial ``save_result`` persists ``request_params``, ``tags``,
    ``display_name``, identity fields (``job_name``, ``build_number``,
    ``build_id``), and ``analyzed_by`` / ``analyzed_at`` but the
    ``AnalysisResult`` model dump produced when analysis finishes does not
    include those keys.  Without this merge the fields would be silently
    lost when ``update_status`` overwrites ``result_json``.

    Args:
        job_id: The analysis job identifier.
        result_data: Mutable dict that will be written to ``result_json``.
            Modified in place to add preserved fields when available.
    """
    stored = await get_result(job_id, strip_sensitive=False)
    if stored and stored.get("result"):
        stored_result = stored["result"]
        for key in (
            "request_params",
            "tags",
            "display_name",
            "job_name",
            "build_number",
            "build_id",
            "analyzed_by",
            "analyzed_at",
        ):
            if key in stored_result and key not in result_data:
                result_data[key] = stored_result[key]
        copy_stable_analysis_ids(stored_result, result_data)


async def _fail_resumed_waiting_job(
    job_id: str, result_data: dict[str, Any], error: str
) -> None:
    """Mark a resumed waiting job as failed with a standard payload.

    Args:
        job_id: The job identifier.
        result_data: The stored result data dict for the job.
        error: Human-readable error message.
    """
    fail_data = {
        "job_name": result_data.get("job_name", ""),
        "display_name": result_data.get("display_name")
        or result_data.get("job_name", ""),
        "build_number": resolve_display_build_id(result_data),
        "error": error,
    }
    if "request_params" in result_data:
        fail_data["request_params"] = result_data["request_params"]
    if "tags" in result_data:
        fail_data["tags"] = result_data["tags"]
    await storage.update_status(job_id, "failed", fail_data)
    notify_active_count_changed()
    notify_dashboard_changed()
    notify_job_status_changed(job_id)


async def _resume_waiting_jobs(waiting_jobs: list[dict[str, Any]]) -> None:
    """Resume waiting jobs by re-creating their background tasks.

    Args:
        waiting_jobs: List of dicts with ``job_id`` and ``result_data``
            returned by ``mark_stale_results_failed``.
    """
    for job in waiting_jobs:
        result_data = job["result_data"]
        params = result_data.get("request_params")
        if not params:
            logger.warning(
                f"Waiting job {job['job_id']} has no request_params, marking as failed"
            )
            await _fail_resumed_waiting_job(
                job["job_id"],
                result_data,
                "Cannot resume: no request_params stored (queued before resume support)",
            )
            continue

        try:
            body, merged = _reconstruct_from_params(result_data)
        except (ValueError, KeyError, TypeError, ValidationError, RuntimeError) as exc:
            logger.warning(
                f"Failed to reconstruct params for waiting job {job['job_id']}: {exc}"
            )
            await _fail_resumed_waiting_job(
                job["job_id"],
                result_data,
                f"Cannot resume: failed to reconstruct request params: {exc}",
            )
            continue

        # Adjust max_wait_minutes to account for time already elapsed before
        # the restart, so the original deadline is honoured. Only a job whose stored
        # status is ``waiting`` is still inside that wait -- a ``pending`` job that
        # finished it and is now queued for an analysis slot still carries
        # wait_started_at, and its deadline has already served its purpose.
        raw_wait_started_at = params.get("wait_started_at")
        wait_started_at: float | None = None
        if (
            job.get("status", "waiting") == "waiting"
            and raw_wait_started_at is not None
        ):
            try:
                wait_started_at = float(raw_wait_started_at)
            except TypeError, ValueError:
                await _fail_resumed_waiting_job(
                    job["job_id"],
                    result_data,
                    f"Cannot resume: malformed wait_started_at value: {raw_wait_started_at!r}",
                )
                continue
            if not math.isfinite(wait_started_at):
                await _fail_resumed_waiting_job(
                    job["job_id"],
                    result_data,
                    f"Cannot resume: non-finite wait_started_at value: {raw_wait_started_at!r}",
                )
                continue
        if merged.max_wait_minutes > 0 and wait_started_at is not None:
            elapsed_minutes = (_time.time() - wait_started_at) / 60
            remaining = merged.max_wait_minutes - elapsed_minutes
            if remaining <= 0:
                await _fail_resumed_waiting_job(
                    job["job_id"],
                    result_data,
                    (
                        f"Timed out waiting for Jenkins job "
                        f"{result_data.get('display_name') or result_data.get('job_name')} #{result_data.get('build_number')} "
                        f"after {merged.max_wait_minutes} minutes (deadline passed during restart)"
                    ),
                )
                continue
            merged_data = merged.model_dump(mode="python")
            merged_data["max_wait_minutes"] = max(1, math.ceil(remaining))
            merged = Settings.model_validate(merged_data)

        # Re-check status in case job was aborted during startup
        current = await storage.get_result(job["job_id"])
        if current and current.get("status") in ("aborted", "completed", "failed"):
            logger.info(
                f"Skipping resumed job {job['job_id']} — status is {current['status']}"
            )
            continue

        analyzed_by = str(result_data.get("analyzed_by") or "").strip()
        stored_params = result_data.get("request_params", {})
        if analyzed_by:
            resumed_username = analyzed_by
            resumed_user_id_raw = stored_params.get("analyzed_by_user_id")
        else:
            resumed_username = stored_params.get("submitted_by", "")
            resumed_user_id_raw = stored_params.get("submitted_by_user_id")
        resumed_user_id = (
            resumed_user_id_raw if isinstance(resumed_user_id_raw, int) else None
        )
        if not resumed_username:
            logger.warning(
                "Resumed job %s has no submitted_by in stored params "
                "(pre-migration job); history-aware classification will be disabled",
                job["job_id"],
            )

        # Two producers of a ``pending`` + ``analysis_state='submitted'`` row, and
        # they must be told apart: an ingest-only ``/submit`` (which is allowed to
        # run with no AI configured) and a claimed in-place analyse, which sets
        # ``analysis_started_at`` before its task exists. Treating the second as an
        # ingest would discard the analysis the user asked for.
        ingest_only = job.get("analysis_state") == "submitted" and not job.get(
            "analysis_started_at"
        )
        resolved_peers: list[Any] | None = None
        if ingest_only:
            ai_provider, ai_model = "", ""
        else:
            token = ai_username.set(resumed_username)
            uid_token = ai_user_id.set(resumed_user_id)
            try:
                ai_provider, ai_model = await _resolve_ai_config_allow_defer(
                    body, merged
                )
                resolved_peers = await _validate_peer_configs(body, merged)
            except Exception as exc:
                reason = (
                    exc.detail
                    if isinstance(exc, HTTPException)
                    else "AI/peer validation unavailable (grant or catalog lookup failed)"
                )
                logger.exception(
                    "Cannot resume waiting job %s", job["job_id"], exc_info=False
                )
                await _fail_resumed_waiting_job(
                    job["job_id"],
                    result_data,
                    f"Cannot resume: AI/peer validation failed: {reason}",
                )
                continue
            finally:
                ai_user_id.reset(uid_token)
                ai_username.reset(token)
        tests_repo_url_raw = resolve_tests_repo_url(body, merged)
        tests_repo_url, tests_repo_ref = safe_parse_repo_ref(tests_repo_url_raw)
        resolved_tests_repo_token = (
            resolve_tests_repo_token(body, merged) if tests_repo_url else ""
        )
        try:
            additional_repos_list = _resolve_additional_repos_validated(body, merged)
        except HTTPException as exc:
            # No client is waiting on a resume (startup), so the refusal that
            # would be a 422 on the analysis path fails just this job.
            logger.warning(f"Cannot resume waiting job {job['job_id']}: {exc.detail}")
            await _fail_resumed_waiting_job(
                job["job_id"], result_data, f"Cannot resume: {exc.detail}"
            )
            continue
        display_name = (
            result_data.get("display_name")
            or result_data.get("job_name")
            or body.job_name
            or ""
        )

        task = _spawn_background(
            _process_ci_source_analysis(
                job_id=job["job_id"],
                body=body,
                merged=merged,
                display_name=display_name,
                ai_provider=ai_provider,
                ai_model=ai_model,
                peer_ai_configs=resolved_peers,
                tests_repo_url=tests_repo_url,
                tests_repo_ref=tests_repo_ref,
                resolved_tests_repo_token=resolved_tests_repo_token,
                additional_repos_list=additional_repos_list,
                base_url=_build_internal_server_url(),
                username=resumed_username,
                user_id=resumed_user_id,
                ingest_only=ingest_only,
            )
        )
        _register_job_task(job["job_id"], task)
        logger.info(
            f"Resumed {job.get('status', 'waiting')} job {job['job_id']} "
            f"({result_data.get('display_name') or result_data.get('job_name')} #{result_data.get('build_number', '')})"
        )


async def _safe_preload_sidecar_models() -> None:
    """Pre-populate the sidecar model catalog in background. Best-effort."""
    try:
        await list_models()
    except Exception:
        logger.debug("Failed to preload sidecar models", exc_info=True)
    # Startup model discovery also captures deployment-credential listings
    # (#372): a provider keyed from the deployment env has no stored key whose
    # add/rotate would capture its key-scoped listing. Best-effort by design.
    await capture_deployment_provider_listings()


async def _backfill_job_metadata(rules: list[dict[str, Any]]) -> None:
    """Retroactively assign metadata to existing jobs missing metadata. Best-effort."""
    try:
        # Get all unique job names from results
        job_names = await list_distinct_job_names()
        logger.info(
            "Backfill: scanning %d distinct job name(s) for metadata", len(job_names)
        )

        assigned = 0
        for name in job_names:
            result = await storage.auto_assign_job_metadata(name, rules)
            if result is not None:
                assigned += 1

        if assigned:
            logger.info("Backfilled metadata for %d job(s)", assigned)
    except Exception:
        logger.debug("Failed to backfill job metadata", exc_info=True)


async def _compress_stored_results() -> None:
    """Derive the denormalized columns, then compress legacy result_json rows.

    Background and best-effort (#409): both passes parse or rewrite every legacy
    payload, so neither may run inside ``init_db`` — on a large database they
    outlive the startup probe and the rollout crash-loops. Sequential in one
    task: the compression predicate skips a row whose columns are not derived.
    """
    try:
        await backfill_results_denorm()
    except Exception:
        logger.exception("Failed to derive denormalized result columns")
        return
    try:
        await backfill_result_json_compression()
    except Exception:
        logger.exception("Failed to compress stored result_json rows")


#: A directory name the startup reclaim may hand to the reaper as ``what`` and
#: interpolate into a log line: server-generated ids only. Anything else is
#: skipped, so a crafted name cannot forge a log line in any phase.
_SAFE_NAME = re.compile(r"[A-Za-z0-9._-]+")


async def _startup_job_ids() -> set[str] | None:
    """Snapshot the job table for the startup reclaim; ``None`` when unreadable.

    Read here, in ``lifespan`` and before the sweep's task is spawned, because
    this is the one moment no request can change the table. ``None`` means "no
    decision": phases 2 and 3 then delete nothing. The empty set is a real
    answer — a readable table with no jobs — and it is "no decision" too, because
    that is also what a fresh sqlite file looks like when the data volume is not
    mounted at boot.
    """
    try:
        return await storage.list_job_ids()
    except Exception as exc:  # noqa: BLE001 - a degraded sweep must not abort startup
        logger.warning(
            "Startup reclaim: cannot read the job table (%s), chat workspaces "
            "stay on disk",
            type(exc).__name__,
        )
        return None


def _known_chat_names(job_ids: set[str] | None) -> set[str] | None:
    """The chat workspace names a request can still reach; ``None`` = no decision.

    A chat workspace is opened only through chat init, which 404s before touching
    the tree when there is no stored result — so a ``results`` row *is* the
    reachability proof. The admin chat has no row and is whitelisted by name, both
    built from the same :func:`~rootcoz.engine.chat.chat_workspace_name` that
    creates them, so creator and sweeper cannot disagree.
    """
    from rootcoz.engine.chat import chat_workspace_name

    if job_ids is None:
        # ``_startup_job_ids`` already logged why.
        return None
    if not job_ids:
        logger.info(
            "Startup reclaim: the job table has no jobs, chat workspaces stay on disk"
        )
        return None
    names = {chat_workspace_name(job_id) for job_id in job_ids}
    names.add(chat_workspace_name(ADMIN_CHAT_JOB_ID))
    return names


def _is_leftover(path: Path) -> bool:
    """A tree this process did not create and no delete of it is in flight."""
    from rootcoz.temp_paths import delete_marker

    if path.is_symlink() or not path.is_dir():
        return False
    try:
        newest = path.lstat().st_mtime
        marker = delete_marker(path)
        if marker.exists():
            # A delete *this* process queued writes a fresh marker for a tree it
            # still owns, so the newest of the two decides.
            newest = max(newest, marker.lstat().st_mtime)
    except OSError:
        return False
    return newest < _PROCESS_STARTED_AT


def _linked_artifact_targets(kept_chats: list[Path]) -> set[Path]:
    """Extract dirs a kept chat workspace still hands to its session.

    ``link_artifacts_to_workspace`` symlinks an extract dir into the chat
    workspace, and the extract is *not* deleted with it: the job-level delete
    unlinks only top-level children and ``delete_tree`` never follows a link. So
    the target outlives the workspace and the startup reclaim is what reclaims it
    — except for a chat that is still reachable, where deleting it would silently
    drop ``build-artifacts`` until the next message re-downloads them.
    """
    targets: set[Path] = set()
    for chat_dir in kept_chats:
        try:
            links = list(chat_dir.glob("*/build-artifacts"))
            links += list(chat_dir.glob("*/*/build-artifacts"))
        except OSError:
            continue
        for link in links:
            if link.is_symlink():
                targets.add(Path(os.path.realpath(link)))
    return targets


async def _reclaim_workspace_trees(base: Path) -> tuple[int, int]:
    """Phase 1: the uuid analysis workspaces and marked children of ``base``.

    Returns ``(reclaimed, considered)``. ``workspace-*`` is reclaimed
    unconditionally (its ``finally`` abandoned it and nothing looks at that name
    again); any *other* child only when it carries a delete marker, which is the
    generic safety net for an abandoned delete of a reusable tree. Real chat
    workspaces are ``rootcoz-chat-*`` at the process temp root, i.e. not children
    of this base at all — phase 2 sweeps those.
    """
    from rootcoz.engine.graft import _root
    from rootcoz.temp_paths import CleanupOutcome, cleanup_off_loop, delete_marker

    try:
        # Snapshot before the first await: a job resumed from the DB clones into
        # a *new* workspace in this directory, and that one must not be in the list.
        children = sorted(base.iterdir())
    except FileNotFoundError:
        # ``rootcoz_temp_base`` only joins a path; the base is created lazily by
        # the first ``RepositoryManager``, i.e. *after* this task runs. A fresh
        # container has no base, and that means no abandoned workspace — not a
        # listing failure.
        return (0, 0)
    except OSError:
        logger.warning(
            "Startup reclaim: cannot list %s, abandoned workspaces stay on disk",
            base,
            exc_info=True,
        )
        return (0, 0)

    leftovers: list[Path] = []
    for path in children:
        # Before anything reads the name: it becomes the reaper's ``what``, which
        # is interpolated verbatim into its log line.
        if not _SAFE_NAME.fullmatch(path.name):
            logger.debug(f"Startup reclaim: candidate {path!r} reason=unsafe-name")
            continue
        if path.name.startswith("workspace-"):
            reason = "workspace-leftover"
        elif delete_marker(path).exists():
            reason = "marked-leftover"
        else:
            continue
        if not _is_leftover(path):
            continue
        logger.debug(f"Startup reclaim: candidate {path!r} reason={reason}")
        leftovers.append(path)

    reclaimed = 0
    for workspace in leftovers:
        outcome = await cleanup_off_loop(
            workspace.name,
            partial(delete_tree, _root(workspace)),
            partial(delete_tree, workspace),
        )
        if outcome is CleanupOutcome.CLEAN:
            reclaimed += 1
    if reclaimed:
        logger.info(
            "Startup reclaim: deleted %d abandoned workspace(s) under %s",
            reclaimed,
            base,
        )
    if survivors := len(leftovers) - reclaimed:
        logger.warning(
            "Startup reclaim: %d abandoned workspace(s) under %s survived their "
            "delete and stay until the next restart",
            survivors,
            base,
        )
    return (reclaimed, len(leftovers))


async def _reclaim_chat_workspaces(
    job_ids: set[str] | None,
) -> tuple[int, int, list[Path] | None]:
    """Phase 2: chat workspaces whose job row is gone.

    Returns ``(reclaimed, considered, kept)``. ``kept is None`` means no decision
    was available (unreadable or empty table, an unresolvable or unlistable chat
    root) and phase 3 must then delete nothing. The delete is the shipped
    job-delete protocol, :func:`_cleanup_deleted_job_chat_workspaces` — marker,
    deleting-mark, per-job barrier, reaper — so an init racing this sweep is
    refused instead of reusing a tree that is about to go.
    """
    from rootcoz.engine import chat

    names = _known_chat_names(job_ids)
    if names is None:
        return (0, 0, None)
    try:
        root = chat.chat_workspace_root()
    except OSError:
        logger.warning(
            "Startup reclaim: cannot resolve the chat workspace root, chat "
            "workspaces stay on disk"
        )
        return (0, 0, None)
    try:
        entries = sorted(root.iterdir())
    except OSError:
        logger.warning(
            f"Startup reclaim: cannot list {root}, chat workspaces stay on disk"
        )
        return (0, 0, None)

    kept: list[Path] = []
    candidates: list[tuple[Path, str]] = []
    for path in entries:
        name = path.name
        if not name.startswith(chat._CHAT_WORKSPACE_PREFIX):
            continue
        if name in names:
            kept.append(path)
            continue
        if not _SAFE_NAME.fullmatch(name):
            logger.debug(f"Startup reclaim: candidate {path!r} reason=unsafe-name")
            kept.append(path)
            continue
        if not _is_leftover(path):
            kept.append(path)
            continue
        # A chat workspace never carries a top-level link (``build-artifacts``
        # lives at ``<job>/<user>/build-artifacts``), and the shipped delete hands
        # every top-level link to ``_safe_remove_symlink``, which deletes the
        # link's *target* anywhere under the temp root. A planted
        # ``x -> rootcoz-chat-<live job>`` would therefore delete a live tree.
        try:
            links = any(child.is_symlink() for child in path.iterdir())
        except OSError:
            kept.append(path)
            continue
        if links:
            logger.warning(
                f"Startup reclaim: {name!r} contains a top-level symlink, "
                "leaving it on disk"
            )
            kept.append(path)
            continue
        job_id = name.removeprefix(chat._CHAT_WORKSPACE_PREFIX)
        try:
            expected = chat.get_chat_workspace(job_id)
        except ValueError:
            logger.debug(f"Startup reclaim: candidate {path!r} reason=outside-root")
            kept.append(path)
            continue
        if expected.resolve() != path.resolve():
            logger.warning(
                f"Startup reclaim: {name!r} does not resolve to its chat "
                "workspace path, leaving it on disk"
            )
            kept.append(path)
            continue
        logger.debug(f"Startup reclaim: candidate {path!r} reason=job-gone")
        candidates.append((path, job_id))

    reclaimed = 0
    considered = 0
    for path, job_id in candidates:
        if not os.path.lexists(path):
            continue
        considered += 1
        await _cleanup_deleted_job_chat_workspaces(job_id)
        # The helper logs its own failures and this sweep keeps no counter for
        # them, so the filesystem is the only thing that can say whether the
        # tree went.
        if not os.path.lexists(path):
            reclaimed += 1
    if reclaimed:
        logger.info(
            f"Startup reclaim: deleted {reclaimed} abandoned chat workspace(s) under {root}"
        )
    if survivors := considered - reclaimed:
        logger.warning(
            f"Startup reclaim: {survivors} abandoned chat workspace(s) under {root} "
            "survived their delete and stay until the next restart"
        )
    return (reclaimed, considered, kept)


async def _reclaim_artifact_extracts(
    base: Path, kept: list[Path] | None
) -> tuple[int, int]:
    """Phase 3: leftover CI artifact extract dirs, one root per creator.

    Returns ``(reclaimed, considered)``. Three creators, each mapped to the one
    root it writes, so no root is ever searched for a name its creator does not
    write there — on a host install the process temp root is the machine's ``/tmp``.
    ``kept is None`` means the chat decision was unavailable, and that must never
    be read as "nothing is kept".
    """
    from rootcoz.engine import chat
    from rootcoz.jenkins_artifacts import ARTIFACTS_PREFIX, JENKINS_ARTIFACTS_PREFIX
    from rootcoz.sources.prow_source import PROW_ARTIFACTS_PREFIX
    from rootcoz.temp_paths import CleanupOutcome, cleanup_off_loop

    if kept is None:
        return (0, 0)

    roots: list[tuple[Path, tuple[str, ...]]] = [
        (base, (JENKINS_ARTIFACTS_PREFIX, ARTIFACTS_PREFIX))
    ]
    try:
        roots.append((chat.chat_workspace_root(), (PROW_ARTIFACTS_PREFIX,)))
    except OSError:
        logger.warning(
            "Startup reclaim: cannot resolve the chat workspace root, leftover "
            "artifact extract(s) stay on disk"
        )

    protected = _linked_artifact_targets(kept)
    total_reclaimed = 0
    total_considered = 0
    for root, prefixes in roots:
        try:
            entries = sorted(root.iterdir())
        except FileNotFoundError:
            # A fresh container has no base yet: nothing to reclaim, not a failure.
            continue
        except OSError:
            logger.warning(
                f"Startup reclaim: cannot list {root}, leftover artifact "
                "extract(s) stay on disk"
            )
            continue
        candidates: list[Path] = []
        for path in entries:
            if not path.name.startswith(prefixes):
                continue
            if not _SAFE_NAME.fullmatch(path.name):
                logger.debug(f"Startup reclaim: candidate {path!r} reason=unsafe-name")
                continue
            if not _is_leftover(path):
                continue
            if Path(os.path.realpath(path)) in protected:
                continue
            logger.debug(f"Startup reclaim: candidate {path!r} reason=extract-leftover")
            candidates.append(path)
        reclaimed = 0
        for path in candidates:
            outcome = await cleanup_off_loop(path.name, partial(delete_tree, path))
            if outcome is CleanupOutcome.CLEAN:
                reclaimed += 1
        if reclaimed:
            logger.info(
                f"Startup reclaim: deleted {reclaimed} leftover artifact "
                f"extract(s) under {root}"
            )
        if survivors := len(candidates) - reclaimed:
            logger.warning(
                f"Startup reclaim: {survivors} leftover artifact extract(s) under "
                f"{root} survived their delete and stay until the next restart"
            )
        total_reclaimed += reclaimed
        total_considered += len(candidates)
    return (total_reclaimed, total_considered)


async def _startup_owner_ids() -> set[int] | None:
    """Snapshot immutable ``users.id`` values for startup reclaim; ``None`` when unreadable."""
    try:
        return await storage.list_user_ids()
    except Exception as exc:  # noqa: BLE001 - a degraded sweep must not abort startup
        logger.warning(
            "Startup reclaim: cannot read the users table (%s), user attachments "
            "stay on disk",
            type(exc).__name__,
        )
        return None


_OWNER_MARKER_NAME_RE = re.compile(r"\A\.([1-9][0-9]*)\.rootcoz-deleting\Z")
_JOB_MARKER_NAME_RE = re.compile(
    r"\A\.job-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.rootcoz-deleting\Z"
)
_POSITIVE_INT_NAME_RE = re.compile(r"\A[1-9][0-9]*\Z")
_attachment_scope_locks: dict[str, asyncio.Lock] = {}
_attachment_scope_lock_refs: dict[str, int] = {}
_held_attachment_scope_locks: contextvars.ContextVar[frozenset[str]] = (
    contextvars.ContextVar("_held_attachment_scope_locks", default=frozenset())
)
_in_flight_attachment_submissions: set[str] = set()


@asynccontextmanager
async def _hold_attachment_scope_locks(*keys: str) -> AsyncIterator[None]:
    """Acquire owner-then-run attachment scope locks with refcounted cleanup."""
    already_held = _held_attachment_scope_locks.get()
    ordered = sorted(
        {k for k in keys if k and k not in already_held},
        key=lambda item: (0 if item.startswith("owner:") else 1, item),
    )
    if not ordered:
        yield
        return
    acquired_locks: list[tuple[str, asyncio.Lock]] = []
    for key in ordered:
        lock = _attachment_scope_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _attachment_scope_locks[key] = lock
        _attachment_scope_lock_refs[key] = _attachment_scope_lock_refs.get(key, 0) + 1
        acquired_locks.append((key, lock))
    entered: list[asyncio.Lock] = []
    token = _held_attachment_scope_locks.set(already_held | frozenset(ordered))
    try:
        for _key, lock in acquired_locks:
            await lock.acquire()
            entered.append(lock)
        yield
    finally:
        _held_attachment_scope_locks.reset(token)
        for lock in reversed(entered):
            lock.release()
        for key, lock in reversed(acquired_locks):
            refs = _attachment_scope_lock_refs.get(key, 1) - 1
            if refs > 0:
                _attachment_scope_lock_refs[key] = refs
            else:
                _attachment_scope_lock_refs.pop(key, None)
                if _attachment_scope_locks.get(key) is lock and not lock.locked():
                    _attachment_scope_locks.pop(key, None)


def _canonical_uuid(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


@asynccontextmanager
async def _hold_attachment_run_locks(job_ids: Sequence[str]) -> AsyncIterator[None]:
    """Hold attachment run locks for every canonical UUID in *job_ids*."""
    canonical_ids = [jid for jid in job_ids if _canonical_uuid(jid)]
    keys = [f"job:{jid}" for jid in canonical_ids]
    async with _hold_attachment_scope_locks(*keys):
        try:
            yield
        except BaseException:
            for jid in canonical_ids:
                with contextlib.suppress(Exception):
                    if await asyncio.shield(storage.get_result(jid)) is None:
                        await asyncio.shield(
                            issue_attachments.write_job_delete_marker(
                                jid, only_if_dir_exists=True
                            )
                        )
            raise


async def _record_interrupted_job_delete_marker(job_id: str) -> None:
    """Persist ``.job-<job_id>.rootcoz-deleting`` only when inline run cleanup failed."""
    try:
        await issue_attachments.write_job_delete_marker(job_id)
    except OSError as exc:
        logger.warning(
            "Failed to record delete marker for job %s (errno=%s)",
            job_id,
            exc.errno,
        )


async def _cleanup_deleted_job_attachments(job_id: str) -> bool:
    """Remove ``issue-attachments/jobs/<job_id>`` synchronously under the run lock.

    Writes ``.job-<job_id>.rootcoz-deleting`` only if inline cleanup fails so an
    interrupted run-deletion request can be retried explicitly without scanning
    arbitrary directories for orphans.
    """
    from rootcoz.temp_paths import CleanupOutcome, cleanup_off_loop

    if not _canonical_uuid(job_id):
        return True
    async with _hold_attachment_scope_locks(f"job:{job_id}"):
        try:
            outcome = await cleanup_off_loop(
                f"attachments-{job_id}",
                partial(issue_attachments.delete_job_attachments_dir, job_id),
            )
        except Exception:
            logger.warning(
                "Failed to cleanup job attachments for %s", job_id, exc_info=True
            )
            await _record_interrupted_job_delete_marker(job_id)
            return False
        if outcome is not CleanupOutcome.CLEAN:
            await _record_interrupted_job_delete_marker(job_id)
            return False
        try:
            await storage.delete_issue_attachment_rows_for_job(job_id)
        except Exception:
            logger.warning(
                "Failed to delete attachment rows for deleted job %s; "
                "recording delete marker for explicit retry",
                job_id,
                exc_info=True,
            )
            await _record_interrupted_job_delete_marker(job_id)
            return False
        try:
            await issue_attachments.remove_job_delete_marker(job_id)
        except OSError as exc:
            logger.warning(
                "Failed to remove delete marker for job %s (errno=%s)",
                job_id,
                exc.errno,
            )
            return False
    return True


async def _cleanup_deleted_job_disk_state(job_id: str) -> bool:
    """Run chat workspace cleanup and attachment cleanup independently."""
    chat_clean = await _cleanup_deleted_job_chat_workspaces(job_id)
    att_clean = await _cleanup_deleted_job_attachments(job_id)
    return chat_clean and att_clean


async def _cleanup_deleted_owner_attachments(owner_id: int) -> bool:
    """Unlink ``users/<owner_id>``, delete run-less rows, then remove marker."""
    from rootcoz.temp_paths import CleanupOutcome, cleanup_off_loop

    async with _hold_attachment_scope_locks(f"owner:{owner_id}"):
        try:
            outcome = await cleanup_off_loop(
                f"owner-attachments-{owner_id}",
                partial(issue_attachments.delete_owner_attachments_dir, owner_id),
            )
        except Exception:
            logger.warning(
                "Failed to unlink attachments for deleted owner %d",
                owner_id,
                exc_info=True,
            )
            return False
        if outcome is not CleanupOutcome.CLEAN:
            return False
        try:
            await storage.delete_issue_attachment_rows_for_user(owner_id)
        except Exception:
            logger.warning(
                "Failed to delete run-less attachment rows for deleted owner %d; "
                "retaining delete marker for startup recovery",
                owner_id,
                exc_info=True,
            )
            return False
        try:
            await issue_attachments.remove_owner_delete_marker(owner_id)
        except OSError as exc:
            logger.warning(
                "Failed to remove delete marker for owner %d (errno=%s)",
                owner_id,
                exc.errno,
            )
            return False
        logger.info("Cleaned up run-less attachments for deleted owner %d", owner_id)
        return True


async def _reclaim_issue_attachments(
    job_ids: set[str] | None, owner_ids: set[int] | None
) -> tuple[int, int]:
    """Retry explicit interrupted attachment deletion markers and pending submission rows.

    Attachment blobs and rows are deleted synchronously inline on run deletion,
    retention chunks, submission rollback, attachment deletion, and account
    deletion. This pass never scans unmarked directories for orphans; it only
    retries explicit ``.job-<job_id>.rootcoz-deleting`` markers,
    ``.<owner_id>.rootcoz-deleting`` markers, and ``reserved``/``cleanup_pending``
    submission rows left behind when a specific deletion or create request was
    interrupted.
    """
    reclaimed = 0
    considered = 0

    # 1. Explicit interrupted run-deletion markers (.job-<job_id>.rootcoz-deleting) only.
    if job_ids is not None:
        job_entries = await asyncio.to_thread(
            issue_attachments.list_scope_entries, "jobs"
        )
        if job_entries is not None:
            by_job_name = dict(job_entries)
            candidate_jobs: list[str] = []
            seen_jobs: set[str] = set()
            for name, st in job_entries:
                marker_match = _JOB_MARKER_NAME_RE.fullmatch(name)
                if not marker_match:
                    continue
                jid = marker_match.group(1)
                if (
                    not _canonical_uuid(jid)
                    or jid in job_ids
                    or jid in seen_jobs
                    or stat.S_ISLNK(st.st_mode)
                    or st.st_mtime >= _PROCESS_STARTED_AT
                ):
                    continue
                dir_st = by_job_name.get(jid)
                if dir_st is not None and (
                    stat.S_ISLNK(dir_st.st_mode)
                    or not stat.S_ISDIR(dir_st.st_mode)
                    or dir_st.st_mtime >= _PROCESS_STARTED_AT
                ):
                    continue
                seen_jobs.add(jid)
                candidate_jobs.append(jid)
            for jid in candidate_jobs:
                considered += 1
                try:
                    if await storage.get_result(jid) is not None:
                        continue
                    if await _cleanup_deleted_job_attachments(jid):
                        reclaimed += 1
                except Exception:
                    logger.warning(
                        "Startup recovery: failed to retry interrupted job attachment delete for %r",
                        jid,
                        exc_info=True,
                    )

    # 2. Explicit interrupted owner-deletion markers (.<owner_id>.rootcoz-deleting) only.
    if owner_ids:
        user_entries = await asyncio.to_thread(
            issue_attachments.list_scope_entries, "users"
        )
        if user_entries is not None:
            by_name = dict(user_entries)
            candidate_owners: list[int] = []
            seen_owners: set[int] = set()
            for name, st in user_entries:
                marker_match = _OWNER_MARKER_NAME_RE.fullmatch(name)
                if marker_match:
                    oid = int(marker_match.group(1))
                    if (
                        oid in owner_ids
                        or oid in seen_owners
                        or stat.S_ISLNK(st.st_mode)
                        or st.st_mtime >= _PROCESS_STARTED_AT
                    ):
                        continue
                    dir_st = by_name.get(str(oid))
                    if dir_st is not None and (
                        stat.S_ISLNK(dir_st.st_mode)
                        or not stat.S_ISDIR(dir_st.st_mode)
                        or dir_st.st_mtime >= _PROCESS_STARTED_AT
                    ):
                        continue
                    seen_owners.add(oid)
                    candidate_owners.append(oid)
                elif not _POSITIVE_INT_NAME_RE.fullmatch(name):
                    logger.debug(
                        "Startup recovery: attachment user entry %r ignored (non-marker)",
                        name,
                    )
            for oid in candidate_owners:
                considered += 1
                try:
                    if await storage.user_id_exists(oid):
                        continue
                    if await _cleanup_deleted_owner_attachments(oid):
                        reclaimed += 1
                except Exception:
                    logger.warning(
                        "Startup recovery: failed to retry attachments for deleted owner %d",
                        oid,
                        exc_info=True,
                    )

    # 3. Interrupted reserved or cleanup_pending submissions (exact recorded ids only).
    try:
        pending_rows = await storage.list_pending_issue_attachment_rows()
    except Exception:
        logger.warning(
            "Startup recovery: cannot read pending issue attachment rows",
            exc_info=True,
        )
        pending_rows = []
    by_submission: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in pending_rows:
        sub_id = str(row.get("submission_id") or "")
        if sub_id and sub_id not in _in_flight_attachment_submissions:
            by_submission[sub_id].append(row)
    for sub_id, sub_rows in by_submission.items():
        if sub_id in _in_flight_attachment_submissions:
            continue
        considered += 1
        try:
            scope_keys = {f"owner:{int(r['owner_id'])}" for r in sub_rows}
            scope_keys.update(
                f"job:{r['job_id']}"
                for r in sub_rows
                if r.get("job_id") and _canonical_uuid(str(r["job_id"]))
            )
            async with _hold_attachment_scope_locks(*scope_keys):
                if sub_id in _in_flight_attachment_submissions:
                    considered -= 1
                    continue
                all_clean = True
                for row in sub_rows:
                    if not await issue_attachments.unlink_attachment_row(row):
                        all_clean = False
                if all_clean:
                    reclaimed += 1
        except Exception:
            logger.warning(
                "Startup recovery: failed to recover pending attachment submission %s",
                sub_id,
                exc_info=True,
            )

    if reclaimed:
        logger.info(
            "Startup recovery: completed %d interrupted attachment deletion/submission item(s)",
            reclaimed,
        )
    if survivors := considered - reclaimed:
        logger.warning(
            "Startup recovery: %d interrupted attachment cleanup item(s) survived and remain retryable",
            survivors,
        )
    return (reclaimed, considered)


def _purge_legacy_http_tools_dumps(base: Path) -> int:
    """Purge stale pre-#622 ``.*.rootcoz-http-tools.json`` dumps across temp roots."""
    from rootcoz.engine import chat
    from rootcoz.temp_paths import purge_legacy_http_tools_dumps

    removed = purge_legacy_http_tools_dumps(base)
    try:
        chat_root = chat.chat_workspace_root()
    except OSError:
        return removed
    removed += purge_legacy_http_tools_dumps(chat_root)
    try:
        root_fd = os.open(
            chat_root,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
    except OSError:
        return removed
    try:
        with os.scandir(root_fd) as it:
            chat_dirs = [
                chat_root / entry.name
                for entry in it
                if entry.name.startswith(chat._CHAT_WORKSPACE_PREFIX)
                and entry.is_dir(follow_symlinks=False)
            ]
    except OSError:
        chat_dirs = []
    finally:
        os.close(root_fd)
    for chat_dir in chat_dirs:
        removed += purge_legacy_http_tools_dumps(chat_dir)
    return removed


async def _reclaim_abandoned_workspaces(
    job_ids: set[str] | None = None,
    owner_ids: set[int] | None = None,
) -> int:
    """Delete leftover temp workspaces and retry interrupted attachment deletion markers.

    One pass across the process temp roots and explicit interrupted deletion
    markers in ``issue-attachments``: analysis workspaces and marked children of
    the temp base, chat workspaces whose ``results`` row is gone, leftover CI
    artifact extracts, and explicit ``.rootcoz-deleting`` / ``cleanup_pending``
    attachment retry records (never an unmarked attachment orphan scan).

    ``job_ids`` and ``owner_ids`` are snapshots ``lifespan`` took *before* spawning
    this task. ``None`` or empty means "no decision available" for that half.

    Returned count is what was really deleted: a step that abandons or leaves
    paths/rows behind reclaims nothing. One ``startup.workspace_reclaim`` audit row
    per boot that changed something records the counts across temp and data dirs.
    """
    from rootcoz.temp_paths import rootcoz_temp_base

    base = rootcoz_temp_base()
    trees, trees_seen = await _reclaim_workspace_trees(base)
    chats, chats_seen, kept = await _reclaim_chat_workspaces(job_ids)
    extracts, extracts_seen = await _reclaim_artifact_extracts(base, kept)
    attachments, attachments_seen = await _reclaim_issue_attachments(job_ids, owner_ids)
    await asyncio.to_thread(_purge_legacy_http_tools_dumps, base)
    reclaimed = trees + chats + extracts + attachments
    survivors = (
        (trees_seen - trees)
        + (chats_seen - chats)
        + (extracts_seen - extracts)
        + (attachments_seen - attachments)
    )
    if reclaimed or survivors:
        await record_audit(
            action="startup.workspace_reclaim",
            actor="system",
            message=(
                f"Startup reclaim reclaimed {reclaimed} leftover item(s) across "
                "process temp roots and data directory"
            ),
            outcome="failure" if survivors else "success",
            details={
                "workspace_trees": trees,
                "chat_workspaces": chats,
                "artifact_extracts": extracts,
                "issue_attachments": attachments,
                "survived": survivors,
            },
        )
    return reclaimed


async def _deferred_resume_waiting_jobs(waiting_jobs: list[dict[str, Any]]) -> None:
    """Resume waiting jobs after startup is complete.

    Waits briefly so uvicorn finishes binding and the app is ready to
    serve internal API requests before any resumed job transitions to
    the "running" phase.
    """
    await asyncio.sleep(1)
    try:
        await _resume_waiting_jobs(waiting_jobs)
    except Exception:
        logger.exception("Failed to resume waiting jobs after startup")


def _settings_hooks() -> settings_registry.SettingsRuntimeHooks:
    """Process-local callbacks passed into the settings registry lifecycle."""
    return settings_registry.SettingsRuntimeHooks(
        apply_log_file=_apply_log_file_settings,
        sync_transcript_recording=sidecar_transcripts.sync_transcript_recording,
        broadcast_change=_broadcast_settings_change,
        exporter_names=lambda: list(_EXPORTER_CLASSES),
        live_provider_spellings=_live_provider_spellings,
        deployment_authenticated_providers=_deployment_authenticated_provider_ids,
    )


async def _apply_transcript_recording_setting() -> bool:
    """Persist + live-apply the record_transcripts DB state and sidecar bridge."""
    return await settings_registry.apply_transcript_recording_setting(
        hooks=_settings_hooks()
    )


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    _install_job_id_filter()
    _install_sse_log_handler()
    _setup_usage_recorder()
    _derive_sidecar_url_from_port()

    await init_db()
    await _migrate_legacy_admin_artifacts()
    await storage.cleanup_expired_sessions()
    await _cleanup_revoked_ai_sessions()

    # Before load_db_settings, so a stale server-only override cannot be
    # cached (and applied) even once.

    # Load DB setting overrides BEFORE config validation so
    # validate_startup_config() sees merged env + DB values.
    from rootcoz.config import load_db_settings

    await load_db_settings()
    _apply_log_level_setting()
    _apply_log_file_settings()

    # After load_db_settings, so the persisted audit_retention_days applies:
    # a saved 0 (keep forever) must not be overridden by the env/default value.
    await prune_audit_events_periodically()
    # Spawned, never awaited: this one decodes payloads and touches the
    # filesystem per job, so awaiting it would hold startup and the health probe
    # for the length of a first pass and get the pod killed mid-prune.
    _spawn_background(prune_results_periodically())

    # Keep the transcript recording state in sync everywhere: the env bridge
    # persists the DB value for the next boot, and the sidecar runtime toggle
    # applies it to the running sidecar immediately (pi-sidecar >= 4.14.0).
    await _apply_transcript_recording_setting()

    # Startup config validation (after DB settings loaded)
    config_result = validate_startup_config()
    for error in config_result.errors:
        logger.error("[startup] %s", error)
    for warning in config_result.warnings:
        logger.warning("[startup] %s", warning)
    if config_result.errors:
        raise RuntimeError("Startup configuration validation failed")

    try:
        cleanup_task = _spawn_background(_periodic_session_cleanup())
        # Created before any job is resumed: an abandoned workspace from the
        # previous process is reaped while nothing can be building it. Ownership
        # there is mtime versus process start, which holds only for one process
        # on the temp dir — the single replica the chart and docs require.
        logger.info(
            "[startup] Workspace reclaim assumes a single server process "
            "(single-replica deployment)"
        )
        # The snapshot is taken here, before the task is spawned: this is the one
        # moment no request can change the job table, and the sweep must never
        # re-read it (§460). ``None`` means "no decision" and deletes nothing.
        job_ids = await _startup_job_ids()
        owner_ids = await _startup_owner_ids()
        _spawn_background(_reclaim_abandoned_workspaces(job_ids, owner_ids))
        # One sampler for the event-loop lag the admin status page reports.
        server_status.start_loop_lag_watchdog()

        # Pre-populate sidecar models in background (don't block startup)
        _spawn_background(_safe_preload_sidecar_models())

        # Retroactively assign metadata to jobs that don't have it yet
        settings = get_settings()
        # The in-process health monitor (#464). Spawned unconditionally: the loop
        # idles on a 5 s settings poll while disabled, so enabling it at runtime
        # needs no restart, and the existing shutdown drain cancels it like any
        # other background task.
        logger.info(
            "[startup] Health monitor %s",
            f"enabled (interval {settings.health_monitor_interval_seconds}s)"
            if settings.enable_health_monitor
            else "disabled",
        )
        _spawn_background(run_health_monitor())
        if settings.admin_wait_approve_msg:
            logger.info("[startup] ADMIN_WAIT_APPROVE_MSG configured")
        if settings.metadata_rules:
            _spawn_background(_backfill_job_metadata(settings.metadata_rules))

        # Compress legacy result_json rows written before they were stored
        # compressed (#409). Background, chunked and off the event loop: a
        # multi-GB sweep must not delay startup or /health.
        _spawn_background(_compress_stored_results())

        waiting_jobs, recovered_jobs = await storage.mark_stale_results_failed()
        for rj in recovered_jobs:
            logger.info(
                "Recovered orphaned job %s (was %s) — marked failed",
                rj["job_id"],
                rj["previous_status"],
            )
        notify_active_count_changed()
        notify_dashboard_changed()
        if waiting_jobs:
            # Schedule resumption as a background task so it runs after the
            # app is fully started and ready to serve internal API requests.
            _spawn_background(_deferred_resume_waiting_jobs(waiting_jobs))

        yield
    finally:
        server_status.stop_loop_lag_watchdog()
        # Read before the cancel: a cancelled task's done-callback pops it from
        # _job_tasks, and the mark needs the ids that were in flight.
        in_flight = list(_job_tasks)
        pending = list(_background_tasks)
        for task in pending:
            task.cancel()
        # Marking and draining share ONE budget, because they are one shutdown:
        # the chart asserts 60 s grace > 15 s uvicorn + SHUTDOWN_DRAIN_SECONDS,
        # and a mark outside this timeout spends time that budget never counted.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(SHUTDOWN_DRAIN_SECONDS):
                # Before the drain, not after: this write is the only thing that
                # keeps a SIGTERM from looking like a crash on the next boot, and
                # the drain below can outlive the kubelet's grace period.
                await storage.mark_jobs_failed_for_restart(in_flight)
                # Nothing tracked may outlive the app: a surviving task keeps
                # reading the module-global DB_PATH and races whatever runs next.
                # asyncio.wait, never gather: gather's future resolves only once
                # every child has, so a child that swallows cancellation (the
                # clone-thread wait at #458) would hold the shutdown past the
                # budget; wait() is cancelled here instead, and those tasks are
                # abandoned below -- which is what having a budget means.
                if pending:
                    done, _ = await asyncio.wait(pending)
                    for task in done:
                        if not task.cancelled():
                            task.exception()  # retrieved: there is no caller to raise to
                # Then the reaper, with whatever the budget has left: it inherits
                # the deletes of the tasks cancelled above (a shielded future that
                # is ``done()`` while its thread still deletes), and exiting here
                # would cut a delete that had time to finish and leave its tree
                # behind for the next boot's reclaim.
                await wait_for_reaper()
        unfinished = [task for task in pending if not task.done()]
        # The escape is the ceiling, and it fires for every way work can outlive
        # this lifespan: a tracked task that is not ``done()`` (a cancelled task
        # that has not finished is still running), and the reaper still holding a
        # delete whose asyncio task is already done -- the shielded run_in_executor
        # in cleanup_off_loop leaves the thread behind, and interpreter exit joins
        # it past the grace period. When everything finished inside the budget
        # this is skipped and the fast path below runs.
        reaper_busy = not reaper_idle()
        if unfinished or reaper_busy:
            logger.warning(
                f"Shutdown budget ({SHUTDOWN_DRAIN_SECONDS}s) expired or work is "
                f"still running: abandoning {len(unfinished)} in-flight task(s)"
                + (" and a running reaper delete" if reaper_busy else "")
            )
            # Returning would hand the pod back to the grace deadline: uvicorn's
            # asyncio.run() cancels every task still on the loop and gathers it
            # with no timeout (its executor join allows 300 s), so a child that
            # suppresses cancellation holds the process open no matter what this
            # lifespan did. The budget is a budget only if the process stops
            # here -- mark committed, log line written.
            os._exit(0)
        _background_tasks.clear()
        _job_tasks.clear()
        cleanup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cleanup_task


app = FastAPI(
    title="rootcoz",
    description="Analyzes Jenkins job failures and classifies them as code or product issues",
    version="0.1.0",
    lifespan=lifespan,
)

# React frontend static assets
_FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"
if _FRONTEND_DIR.is_dir():
    app.mount(
        "/assets",
        StaticFiles(directory=str(_FRONTEND_DIR / "assets")),
        name="frontend-assets",
    )
    logger.info("Static assets directory mounted at /assets/")


class ErrorTrackingMiddleware(BaseHTTPMiddleware):
    """Track request counts and error rates for monitoring."""

    _SKIP_PATHS = frozenset(
        {"/health", "/api/health", "/metrics", "/favicon.ico", "/favicon.svg"}
    )

    def _schedule_high_error_rate_alert(self) -> None:
        """Check 5xx error rate and schedule an alert if it exceeds the threshold."""
        try:
            snap = error_tracker.snapshot()
            server_error_rate, server_errors, total_requests = server_error_share(snap)
            if server_error_rate > 0.5 and total_requests >= ERROR_RATE_MIN_REQUESTS:
                _spawn_background(
                    dispatch_alert(
                        "high_error_rate",
                        f"\u26a0\ufe0f rootcoz high 5xx error rate: {server_error_rate:.0%} "
                        f"({server_errors}/{total_requests} requests "
                        f"in {snap['window_seconds']}s window)",
                    )
                )
        except Exception:  # alert scheduling must never break request handling
            logger.debug("Failed to schedule high-error-rate alert", exc_info=True)

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.path in self._SKIP_PATHS:
            return await call_next(request)
        method = request.method
        try:
            response = await call_next(request)
        except Exception:
            error_tracker.record_request(500, method=method)
            self._schedule_high_error_rate_alert()
            raise
        error_tracker.record_request(response.status_code, method=method)
        if response.status_code >= 500:
            self._schedule_high_error_rate_alert()
        return response


async def _record_proxy_provisioning(
    provisioned: ProxyProvisionedEvent, *, request: Request
) -> None:
    """Record the first request of a proxy-vouched account."""
    username = provisioned.username
    status = provisioned.status
    role = provisioned.role or None
    await record_audit(
        action="auth.proxy_provisioned",
        actor=username,
        actor_role=role,
        is_admin=False,
        message=(
            f"Proxy account provisioned: user='{username}' status='{status}'"
            " (created_via='proxy')"
        ),
        target_type="user",
        target_id=username,
        details={"status": status, "created_via": "proxy", "role": role},
        request=request,
    )
    if status == "pending":
        notify_pending_count_changed()


async def _record_proxy_provision_refused(
    refused: ProxyProvisionRefusedEvent, *, request: Request
) -> None:
    """Record a proxy identity that was refused an account."""
    username = refused.username
    reason = refused.reason
    await record_audit(
        action="auth.proxy_provision_refused",
        actor=username,
        is_admin=False,
        message=(
            f"Proxy account refused: user='{username}' reason='{reason}'"
            " (no account is created, and the identity is not authenticated)"
        ),
        target_type="user",
        target_id=username,
        outcome="denied",
        details={"reason": reason},
        request=request,
    )


async def _record_proxy_provision_outcome(
    side_effects: AuthSideEffects, request: Request
) -> None:
    """Write audit trail rows for typed proxy provisioning side effects."""
    if side_effects.proxy_provisioned is not None:
        await _record_proxy_provisioning(
            side_effects.proxy_provisioned, request=request
        )
    if side_effects.proxy_provision_refused is not None:
        await _record_proxy_provision_refused(
            side_effects.proxy_provision_refused, request=request
        )


async def _record_account_blocked(
    *, username: str, reason: str, role: str | None, request: Request
) -> None:
    """Audit the refusal of an identity whose account is disabled or locked (#379).

    The reason is for the admin reading the trail, never for the caller: every
    path answers the same generic 401 a bad credential gets. ``auth.login_blocked``
    is volume-guarded, so a client polling with a stale session cannot flood the
    trail. A disabled account is reported before the lock, the condition an
    admin would act on first.
    """
    await record_audit(
        action="auth.login_blocked",
        actor=username,
        message=f"Login blocked for '{reason}' user '{username}'",
        actor_role=role,
        target_type="user",
        target_id=username,
        outcome="denied",
        details={"reason": reason},
        request=request,
    )


#: Chat issue endpoints whose every attempt is audited (#407, row G2). The auth
#: layer can refuse one before the handler runs, and that refusal is an attempt
#: the trail promises a row for — no other action names it.
_AUDITED_ISSUE_PATHS = frozenset({"/api/chat-issue", "/api/chat-issue/propose"})


async def _audit_refused_issue_call(
    request: Request,
    username: str,
    reason: str,
    details: dict[str, Any] | None = None,
) -> None:
    """One ``issue.create`` row for an issue attempt refused before its handler.

    Two layers can refuse one: the auth layer, and request-model validation
    (``422``), which raises before the handler body runs. Neither is seen by
    the handler, so this is the only place such an attempt can be recorded.
    ``reason``, ``step`` and whatever ``details`` adds — the failing field
    names, for a ``422`` — are fixed codes and schema names, never the request
    body, which is where a pasted credential would be.

    ``username`` is empty for a request the auth layer could not authenticate:
    the only name such a request carries is the caller-supplied
    ``rootcoz_username`` cookie, which is trusted only once a session, a bearer
    key or a ``TRUST_PROXY_HEADERS`` proxy identity has authenticated it — so an
    unauthenticated call site passes ``""``. ``record_audit`` stores that as
    ``anonymous``, and the forged name reaches neither the row nor the message.
    """
    path = request.url.path.rstrip("/")
    if path not in _AUDITED_ISSUE_PATHS:
        return
    step = "propose" if path.endswith("propose") else "create"
    subject = f"'{username}'" if username else "an unauthenticated caller"
    await record_audit(
        action="issue.create",
        actor=username,
        message=f"Refused {step} {path} for {subject} (denied: {reason})",
        target_type="chat",
        target_id=username or None,
        outcome="denied",
        details={
            "reason": reason,
            "result": "refused",
            "step": step,
            **(details or {}),
        },
        request=request,
    )


def _unauthenticated_response(request: Request, path: str) -> Response:
    """What an unauthenticated request gets: the login page, or the generic 401.

    The single place that decides, so a refused account is byte-identical to a
    bad credential on every path.
    """
    if "text/html" in request.headers.get("accept", "") and not path.startswith(
        "/api/"
    ):
        return RedirectResponse(url="/login", status_code=303)
    return JSONResponse(
        status_code=401,
        content={"detail": auth_approval.UNAUTHENTICATED_DETAIL},
    )


async def _resolve_user_id_safe(username: str) -> int | None:
    """Resolve users.id for a username without failing on uninitialized DBs or partial mocks."""
    if not username or storage._normalize_username(username) == RESERVED_ADMIN_USERNAME:
        return None
    try:
        user_row = await storage.get_user_by_username(username)
    except sqlite3.OperationalError:
        return None
    raw_id = user_row.get("id") if isinstance(user_row, dict) else None
    return int(raw_id) if isinstance(raw_id, int) else None


class AuthMiddleware(BaseHTTPMiddleware):
    """Require an authenticated identity on every request.

    Delegates public-path matching, 4-path credential resolution, typed
    :class:`~rootcoz.auth.principal.Principal` construction, disabled-account
    detection, and response cookie side effects to :mod:`rootcoz.auth.principal`.
    """

    _PUBLIC_PATHS = auth_principal.PUBLIC_EXACT_PATHS

    @classmethod
    def _is_public_path(cls, path: str) -> bool:
        """True when *path* (or its non-root trailing-slash form) is public."""
        return auth_principal.is_public_path(path)

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # CORS preflight requests must pass through without authentication
        if request.method == "OPTIONS":
            auth_principal.attach_principal(request, auth_principal.ANONYMOUS_PRINCIPAL)
            origin = request.headers.get("origin", "*")
            return Response(
                status_code=200,
                headers={
                    "Access-Control-Allow-Origin": origin,
                    "Access-Control-Allow-Methods": request.headers.get(
                        "access-control-request-method",
                        "GET, POST, PUT, DELETE, OPTIONS",
                    ),
                    "Access-Control-Allow-Headers": request.headers.get(
                        "access-control-request-headers", "authorization, content-type"
                    ),
                    "Access-Control-Max-Age": "86400",
                    "Vary": "Origin, Access-Control-Request-Method, Access-Control-Request-Headers",
                },
            )

        path = request.url.path
        auth_principal.attach_principal(request, auth_principal.ANONYMOUS_PRINCIPAL)

        # Public paths and static assets pass through (except /login which may
        # need a trusted-proxy redirect).
        path_key = path if path == "/" else path.rstrip("/")
        if path.startswith("/assets/") or (
            self._is_public_path(path) and path_key != "/login"
        ):
            return await call_next(request)

        settings = get_settings()

        if path_key == "/login":
            proxy_ctx = AuthContext(request=request, settings=settings)
            redirect = await auth_proxy.proxy_login_redirect(proxy_ctx)
            await _record_proxy_provision_outcome(proxy_ctx.side_effects, request)
            return redirect if redirect is not None else await call_next(request)

        outcome = await auth_principal.authenticate_request(request, settings)
        principal = outcome.principal
        username = principal.username
        has_valid_session = principal.authenticated
        is_admin = principal.is_admin

        # Attribute log lines only for authenticated identities (never display cookie).
        user_token = (
            user_var.set(username)
            if (has_valid_session or outcome.disabled_block_reason) and username
            else None
        )
        try:
            await _record_proxy_provision_outcome(outcome.side_effects, request)

            if outcome.disabled_block_reason == "disabled":
                logger.debug("Refused disabled account '%s' on %s", username, path)
                await _record_account_blocked(
                    username=username,
                    reason=outcome.disabled_block_reason,
                    role=principal.role,
                    request=request,
                )
                await _audit_refused_issue_call(request, username, "account_disabled")
                return _unauthenticated_response(request, path)

            auth_principal.attach_principal(request, principal)

            if has_valid_session and username:
                _spawn_background(_safe_track_user(username))

            if path.startswith("/api/admin/") and not is_admin:
                return JSONResponse(
                    status_code=403, content={"detail": "Admin access required"}
                )

            if not has_valid_session and not self._is_public_path(path):
                await _audit_refused_issue_call(request, "", "unauthenticated")
                return _unauthenticated_response(request, path)

            if (
                has_valid_session
                and username
                and not self._is_public_path(path)
                and auth_approval.approval_gate_applies(
                    is_admin=is_admin, settings=settings
                )
            ):
                user_status = await storage.get_user_status(username)
                blocked = auth_approval.blocked_user_status_response(
                    user_status, settings
                )
                if blocked is not None:
                    await _audit_refused_issue_call(
                        request, username, f"account_{user_status}"
                    )
                    return blocked

            resolved_uid = await _resolve_user_id_safe(username)
            username_token = ai_username.set(username)
            user_id_token = ai_user_id.set(resolved_uid)
            try:
                response = await call_next(request)
            finally:
                ai_user_id.reset(user_id_token)
                ai_username.reset(username_token)

            auth_principal.apply_auth_response_cookies(
                request, response, outcome.side_effects, settings
            )
            return response
        finally:
            if user_token is not None:
                user_var.reset(user_token)


_REPORT_CREATE_ISSUE_PATH_RE = re.compile(
    r"\A/results/([^/]+)/create-(github-issue|jira-bug)\Z"
)
_ATTACHMENT_ENVELOPE_EXACT_PATHS = frozenset(
    {
        "/api/feedback/create",
        "/api/chat-issue/propose",
        "/api/chat-issue",
    }
)


def _normalize_request_path(path: str) -> str:
    """Normalize HTTP request path consistently across middleware and 422 redaction."""
    return path.rstrip("/") or "/"


def _is_report_create_issue_path(path: str) -> bool:
    return (
        _REPORT_CREATE_ISSUE_PATH_RE.fullmatch(_normalize_request_path(path))
        is not None
    )


def _is_audit_safe_job_id(job_id: str) -> bool:
    return (
        bool(job_id)
        and len(job_id) <= 64
        and _SAFE_NAME.fullmatch(job_id) is not None
        and _AUDIT_SECRET_RE.search(job_id) is None
        and (_canonical_uuid(job_id) or not _looks_like_secret_run(job_id))
    )


async def _audit_envelope_refusal(
    request: Request, normalized_path: str, status_code: int
) -> None:
    """Record one actor-attributed refusal row when envelope middleware rejects early."""
    username = auth_principal.get_principal(request).username
    exc = HTTPException(status_code=status_code, detail="Envelope rejected")
    if normalized_path == "/api/feedback/create":
        await _record_refused_attempt(
            action="feedback.create",
            request=request,
            message=f"User '{username}' created a feedback issue",
            target_type="feedback",
            exc=exc,
            details={"kind": "github_issue"},
        )
        return
    if normalized_path in {"/api/chat-issue", "/api/chat-issue/propose"}:
        step = "propose" if normalized_path.endswith("propose") else "create"
        await _record_refused_attempt(
            action="issue.create",
            request=request,
            message=f"User '{username}' {step}d an issue from chat",
            target_type="chat",
            exc=exc,
            details={"result": "refused", "step": step},
        )
        return
    match = _REPORT_CREATE_ISSUE_PATH_RE.fullmatch(normalized_path)
    if match:
        raw_job_id, suffix = match.groups()
        tracker = "github" if suffix == "github-issue" else "jira"
        safe_job = raw_job_id if _is_audit_safe_job_id(raw_job_id) else ""
        msg = (
            f"User '{username}' created {tracker} issue for job {safe_job}"
            if safe_job
            else f"User '{username}' created {tracker} issue"
        )
        await _record_refused_attempt(
            action="issue.create",
            request=request,
            message=msg,
            target_type="job",
            target_id=safe_job,
            exc=exc,
            details={"tracker": tracker},
        )


class AttachmentEnvelopeBoundMiddleware:
    """Inner authenticated ASGI middleware enforcing a 15 MiB actual-body limit."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        normalized = _normalize_request_path(scope.get("path") or "")
        if (
            normalized not in _ATTACHMENT_ENVELOPE_EXACT_PATHS
            and _REPORT_CREATE_ISSUE_PATH_RE.fullmatch(normalized) is None
        ):
            await self.app(scope, receive, send)
            return

        req = Request(scope)
        limit = issue_attachments.MAX_ENVELOPE_BYTES
        content_encoding = req.headers.get("content-encoding", "").strip().lower()
        if content_encoding and content_encoding != "identity":
            await _audit_envelope_refusal(req, normalized, 400)
            resp = JSONResponse(
                status_code=400,
                content={
                    "detail": "Compressed request bodies are not supported on attachment endpoints."
                },
            )
            await resp(scope, receive, send)
            return

        declared = req.headers.get("content-length")
        if declared is not None:
            try:
                declared_bytes = int(declared)
            except ValueError:
                declared_bytes = -1
            if declared_bytes < 0:
                await _audit_envelope_refusal(req, normalized, 400)
                resp = JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid Content-Length header."},
                )
                await resp(scope, receive, send)
                return
            if declared_bytes > limit:
                await _audit_envelope_refusal(req, normalized, 413)
                resp = JSONResponse(
                    status_code=413,
                    content={
                        "detail": (
                            f"Request body exceeds the {limit // (1024 * 1024)} MiB "
                            "attachment envelope limit."
                        )
                    },
                )
                await resp(scope, receive, send)
                return

        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            msg_type = message.get("type")
            if msg_type == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if chunk:
                total += len(chunk)
                if total > limit:
                    await _audit_envelope_refusal(req, normalized, 413)
                    resp = JSONResponse(
                        status_code=413,
                        content={
                            "detail": (
                                f"Request body exceeds the {limit // (1024 * 1024)} MiB "
                                "attachment envelope limit."
                            )
                        },
                    )
                    await resp(scope, receive, send)
                    return
                chunks.append(chunk)
            if not message.get("more_body", False):
                break

        full_body = b"".join(chunks)
        replayed = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": full_body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)


app.add_middleware(AttachmentEnvelopeBoundMiddleware)


_BODY_LOGGING_SKIP_PATHS = frozenset(
    {
        "/api/feedback/preview",
        "/api/feedback/create",
        "/analyze",
        # Chat text is not structurally secret, so key-based masking misses a
        # pasted credential — the same reason the chat prefix is skipped.
        "/api/chat-issue",
        "/api/chat-issue/propose",
    }
)

#: Skip prefixes, matched by both body-reading handlers below. Skipped by prefix
#: so a route added later under one of them is covered without being listed: the
#: five chat/AI-credential paths carry secrets no field name marks, and every SSO
#: surface carries a live credential in its body (the CLI's ``device_code``, the
#: ``user_code`` a human types, a one-time ``ticket``, a session token) that
#: ``mask_sensitive_fields`` would print unmasked at DEBUG.
_BODY_LOGGING_SKIP_PREFIXES = (
    "/api/auth/sso/",
    "/api/chat/",
    "/api/user/ai-credentials",
)


class RequestBodyLoggingMiddleware(BaseHTTPMiddleware):
    """Log incoming request bodies at DEBUG level with sensitive data masked."""

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        normalized_path = _normalize_request_path(request.url.path)
        if (
            normalized_path in _BODY_LOGGING_SKIP_PATHS
            or _is_report_create_issue_path(normalized_path)
            or normalized_path == "/api/chat"
            or normalized_path.startswith(_BODY_LOGGING_SKIP_PREFIXES)
        ):
            return await call_next(request)
        if logger.isEnabledFor(logging.DEBUG) and request.method in (
            "POST",
            "PUT",
            "PATCH",
        ):
            content_type = request.headers.get("content-type", "")
            if "application/json" not in content_type.lower():
                return await call_next(request)
            body_bytes = await request.body()
            if body_bytes:
                try:
                    body_json = json.loads(body_bytes)
                    masked = mask_sensitive_fields(body_json)
                    logger.debug(
                        "Incoming %s %s body: %s",
                        request.method,
                        request.url.path,
                        json.dumps(masked),
                    )
                except json.JSONDecodeError, UnicodeDecodeError:
                    logger.debug(
                        "Incoming %s %s body: <non-JSON, %d bytes>",
                        request.method,
                        request.url.path,
                        len(body_bytes),
                    )
        return await call_next(request)


app.add_middleware(RequestBodyLoggingMiddleware)
# After the body logger: in Starlette's LIFO stack this makes AuthMiddleware the
# outer one, so a DEBUG body line is already authenticated (and tagged) and an
# unauthenticated body is never parsed.
app.add_middleware(AuthMiddleware)
# Added last, so it is the outermost: ErrorTrackingMiddleware must see the
# refusals AuthMiddleware returns itself, or 401/403 traffic and auth-layer
# errors vanish from the error-rate counters.
app.add_middleware(ErrorTrackingMiddleware)


class CacheControlMiddleware(BaseHTTPMiddleware):
    """Add long-lived cache headers for Vite-hashed static assets."""

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        if (
            request.url.path.startswith("/assets/")
            and 200 <= response.status_code < 400
        ):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


app.add_middleware(CacheControlMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=500)


def _mask_pydantic_error(error: dict[str, Any]) -> dict[str, Any]:
    """Mask sensitive input values in a Pydantic validation error dict."""
    result = dict(error)
    loc = error.get("loc") or ()
    field = loc[-1] if loc else ""
    if isinstance(field, str) and is_sensitive_key(field) and "input" in result:
        result["input"] = "***"
    elif "input" in result:
        result["input"] = mask_sensitive_fields(result["input"])
    return result


def _invalid_field_names(exc: RequestValidationError) -> list[str]:
    """The request-model fields a call failed to satisfy, as names only.

    ``loc``'s last element is a schema field name, never a value, and anything
    that is not an identifier falls back to ``body`` so no caller text can
    reach the audit row.
    """
    names = set()
    for error in exc.errors():
        loc = error.get("loc") or ()
        name = loc[-1] if loc else ""
        names.add(name if isinstance(name, str) and name.isidentifier() else "body")
    return sorted(names)


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Log 422 validation error details and return standard response."""
    # A chat-issue call rejected here never reaches its handler, so this is the
    # only place its attempt can reach the trail (#407). Scoped to those paths:
    # every other 422 in the product is unchanged.
    await _audit_refused_issue_call(
        request,
        auth_principal.get_principal(request).username,
        "invalid_request",
        {"fields": _invalid_field_names(exc)},
    )
    normalized_path = _normalize_request_path(request.url.path)
    if (
        normalized_path in _BODY_LOGGING_SKIP_PATHS
        or _is_report_create_issue_path(normalized_path)
        or normalized_path == "/api/chat"
        or normalized_path.startswith(_BODY_LOGGING_SKIP_PREFIXES)
    ):
        raw_errors = jsonable_encoder(exc.errors())
        masked_errors = [_mask_pydantic_error(e) for e in raw_errors]
        for error in masked_errors:
            if "input" in error:
                error["input"] = "<redacted>"
        logger.warning(
            "RequestValidationError on %s %s: errors=%s body=<skipped>",
            request.method,
            request.url.path,
            masked_errors,
        )
        return JSONResponse(
            status_code=422,
            content={"detail": masked_errors},
        )
    masked_body = None
    if exc.body is not None:
        try:
            if isinstance(exc.body, (dict, list)):
                masked_body = mask_sensitive_fields(exc.body)
            elif isinstance(exc.body, (str, bytes, bytearray)):
                size = (
                    len(exc.body.encode("utf-8"))
                    if isinstance(exc.body, str)
                    else len(exc.body)
                )
                masked_body = f"<non-JSON, {size} bytes>"
            else:
                masked_body = f"<non-JSON body: {type(exc.body).__name__}>"
        except TypeError, ValueError, AttributeError, RecursionError:
            # masking must never break the 422 response
            masked_body = "<unable to mask>"
    raw_errors = jsonable_encoder(exc.errors())
    masked_errors = [_mask_pydantic_error(e) for e in raw_errors]
    logger.warning(
        "RequestValidationError on %s %s: errors=%s",
        request.method,
        request.url.path,
        masked_errors,
    )
    logger.debug(
        "RequestValidationError body on %s %s: %s",
        request.method,
        request.url.path,
        masked_body,
    )
    # Mask sensitive values in the response body as well.
    response_errors = jsonable_encoder(exc.errors())
    masked_response = [_mask_pydantic_error(e) for e in response_errors]
    return JSONResponse(
        status_code=422,
        content={"detail": masked_response},
    )


@app.get("/", include_in_schema=False)
async def root() -> HTMLResponse:
    """Serve the React SPA."""
    return _serve_spa()


def _ai_not_configured_message(
    request: Request | None,
    what: str,
    *,
    is_admin: bool | None = None,
) -> str:
    """Build a role-aware error message when AI provider/model is not configured."""
    from rootcoz.error_messages import ai_not_configured_message

    if is_admin is None:
        is_admin = bool(
            getattr(getattr(request, "state", None), "is_admin", False)
            if request
            else False
        )
    return ai_not_configured_message(what, is_admin=bool(is_admin))


def _resolve_ai_provider_model(
    ai_provider: str | None = None,
    ai_model: str | None = None,
    settings: Settings | None = None,
) -> tuple[str, str]:
    """Resolve AI provider and model without validation.

    Resolution order (first non-empty wins):
    1. Per-request value (ai_provider/ai_model arguments)
    2. Merged settings (env var base + DB overrides via get_settings())

    Returns:
        Tuple of (resolved_provider, resolved_model). May be empty strings.
    """
    return ai_catalog.resolve_provider_model_values(
        ai_provider,
        ai_model,
        settings=get_settings() if settings is None else settings,
    )


def _resolve_ai_config_values(
    ai_provider: str | None, ai_model: str | None, *, request: Request | None = None
) -> tuple[str, str]:
    """Resolve and validate AI provider and model.

    Uses ``_resolve_ai_provider_model`` for resolution, then validates
    that provider and model are configured and the provider is supported.

    Args:
        ai_provider: Provider from request body (or None).
        ai_model: Model from request body (or None).

    Returns:
        Tuple of (ai_provider, ai_model).

    Raises:
        HTTPException: If provider or model is not configured.
    """
    provider, model = _resolve_ai_provider_model(ai_provider, ai_model)
    if not provider:
        raise HTTPException(
            status_code=400,
            detail=_ai_not_configured_message(request, "AI provider"),
        )
    if not model:
        raise HTTPException(
            status_code=400,
            detail=_ai_not_configured_message(request, "AI model"),
        )
    return provider, model


async def _validate_catalog_selection(
    provider: str,
    model: str,
    *,
    username: str | None = None,
) -> ai_catalog.ResolvedAiSelection:
    """Return a catalog-backed AI selection or a clear client error."""
    from rootcoz.ai_client import InactiveServerProviderError

    try:
        return await ai_catalog.resolve_ai_selection(provider, model, username=username)
    except InactiveServerProviderError as exc:
        logger.info(
            "Rejected server credentials for deactivated provider: %s/%s",
            provider,
            model,
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RejectedUserKeyError as exc:
        # The caller's stored key, not the pair: a maintainer must see this.
        logger.warning(
            "Rejected AI provider/model pair %s/%s: %s", provider, model, exc
        )
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        # The reason, never "unknown pair" — an existing pair can be refused
        # by a grant or a model selection too.
        logger.info("Rejected AI provider/model pair %s/%s: %s", provider, model, exc)
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Unable to validate AI provider/model pair", exc_info=True)
        raise HTTPException(
            status_code=503, detail="AI model catalog is temporarily unavailable"
        ) from exc


async def _validate_catalog_pair(provider: str, model: str) -> tuple[str, str]:
    """Return a catalog-backed AI pair or a clear client error."""
    return (await _validate_catalog_selection(provider, model)).as_pair()


async def _resolve_ai_config(
    body: BaseAnalysisRequest, request: Request | None = None
) -> tuple[str, str]:
    """Resolve AI config from an AnalyzeRequest."""
    provider, model = _resolve_ai_config_values(
        body.ai_provider, body.ai_model, request=request
    )
    return await _validate_catalog_pair(provider, model)


async def _resolve_ai_config_allow_defer(
    body: BaseAnalysisRequest,
    settings: Settings,
    request: Request | None = None,
) -> tuple[str, str]:
    """Resolve AI config, deferring when a tests repo can supply ``settings.json``.

    Priority after clone is request → ``.rootcoz/settings.json`` → server.
    When neither request nor server provides AI but a tests repo URL exists,
    return empty strings so analysis can load ``settings.json`` after clone.

    Unsupported providers fail immediately even when model is missing (defer
    only applies to incomplete config, not invalid providers).
    """
    provider, model = _resolve_ai_provider_model(
        body.ai_provider, body.ai_model, settings=settings
    )
    request_pair = bool(body.ai_provider and body.ai_model)
    if request_pair:
        return await _validate_catalog_pair(provider, model)
    if tests_repo_available(body, settings):
        logger.info(
            "AI provider/model not explicitly set; "
            "deferring to .rootcoz/settings.json after tests repo clone"
        )
        return "", ""
    if provider and model:
        return await _validate_catalog_pair(provider, model)
    # Validate using the already-resolved values from *settings* — do not
    # re-resolve via _resolve_ai_config_values (that uses global get_settings()).
    if not provider:
        raise HTTPException(
            status_code=400,
            detail=_ai_not_configured_message(request, "AI provider"),
        )
    if not model:
        raise HTTPException(
            status_code=400,
            detail=_ai_not_configured_message(request, "AI model"),
        )
    return provider, model


def _resolve_peer_ai_configs(
    body: BaseAnalysisRequest, settings: Settings
) -> list[Any] | None:
    """Resolve peer AI configs from request body or env var default.

    Priority:
    - Request field absent (None) -> use server default from PEER_AI_CONFIGS env var
    - Request field present and empty ([]) -> explicitly disable peers
    - Request field present and non-empty -> use request value

    Returns:
        List of peer config dicts/AiConfigEntry, or None if no peers configured.
    """
    if body.peer_ai_configs is not None:
        return body.peer_ai_configs or None  # [] -> None (disable)
    # Fall back to env var default (string format)
    if settings.peer_ai_configs:
        return parse_peer_configs(settings.peer_ai_configs) or None
    return None


def _peer_catalog_pair(peer: Any) -> tuple[str, str]:
    """Return a peer provider/model pair from request models or server dictionaries."""
    if hasattr(peer, "ai_provider"):
        return peer.ai_provider, peer.ai_model
    return peer["ai_provider"], peer["ai_model"]


async def _validate_peer_configs(
    body: BaseAnalysisRequest, settings: Settings
) -> list[Any] | None:
    """Resolve and catalog-validate peer AI configs."""
    if tests_repo_available(body, settings) and body.peer_ai_configs is None:
        logger.info(
            "Deferring server peer validation to .rootcoz/settings.json overlay"
        )
        return None
    try:
        peers = _resolve_peer_ai_configs(body, settings)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    for peer in peers or []:
        await _validate_catalog_pair(*_peer_catalog_pair(peer))
    return peers


def _resolve_enable_jira(body: BaseAnalysisRequest, settings: Settings) -> bool:
    """Resolve enable_jira flag from request or settings.

    Priority order:
    1. Request body field (highest)
    2. settings.jira_enabled property (requires a selected jira_auth_mode)

    Args:
        body: The analysis request.
        settings: Application settings (should be merged settings).

    Returns:
        True if Jira enrichment should run, False otherwise.
    """
    if body.enable_jira is not None:
        return body.enable_jira
    return settings.jira_enabled


def _merge_settings(body: BaseAnalysisRequest, settings: Settings) -> Settings:
    """Create a copy of settings with per-request overrides applied.

    Request values take precedence over environment variable defaults.
    Only non-None request values are applied as overrides.

    Always returns a **new** ``Settings`` instance so later in-place mutations
    (e.g. ``propagate_repo_settings_overlay``) cannot alter the cached
    ``get_settings()`` object.

    Args:
        body: The analysis request with optional override fields.
        settings: Base application settings from environment.

    Returns:
        New Settings instance with overrides applied (copy even when empty).
    """
    overrides: dict[str, Any] = {}

    # Direct field mappings (request field name == settings field name).
    # Keep in sync with BaseAnalysisRequest and Settings when adding new overrides.
    # Fields intentionally NOT listed here are handled by their own resolvers:
    #   tests_repo_url   - HttpUrl vs str type mismatch; resolved in endpoint code
    #   ai_provider      - resolved + validated by _resolve_ai_config()
    #   ai_model         - resolved + validated by _resolve_ai_config()
    #   additional_repos - list vs str type mismatch; resolved by resolve_additional_repos()
    # Jira credentials (jira_email/jira_api_token/jira_pat/
    # jira_oauth_client_secret/jira_atst_token) are intentionally absent: they
    # are Server Settings only and can never be supplied per request.
    direct_fields = [
        "jira_project_key",
        "jira_max_results",
        "atlassian_oauth_cloud_id",
        "jira_site_url",
        "ai_call_timeout",
        "max_concurrent_ai_calls",
        "enable_jira",
        "get_job_artifacts",
    ]
    for field in direct_fields:
        value = getattr(body, field, None)
        if value is not None:
            overrides[field] = value

    req_artifacts_max_size = getattr(body, "jenkins_artifacts_max_size_mb", None)
    if req_artifacts_max_size is not None:
        if req_artifacts_max_size > settings.jenkins_artifacts_max_size_mb:
            logger.warning(
                "Capping request jenkins_artifacts_max_size_mb (%d MB) to "
                "server limit (%d MB)",
                req_artifacts_max_size,
                settings.jenkins_artifacts_max_size_mb,
            )
        overrides["jenkins_artifacts_max_size_mb"] = min(
            req_artifacts_max_size, settings.jenkins_artifacts_max_size_mb
        )

    # peer_analysis_max_rounds has a non-None default in the model;
    # only apply as override when explicitly sent by the caller.
    if "peer_analysis_max_rounds" in body.model_fields_set:
        overrides["peer_analysis_max_rounds"] = body.peer_analysis_max_rounds

    # SecretStr fields need wrapping
    if body.github_token is not None:
        overrides["github_token"] = SecretStr(body.github_token)
    if body.tests_repo_token is not None:
        overrides["tests_repo_token"] = SecretStr(body.tests_repo_token)

    # Jenkins connection + polling overrides (AnalyzeRequest and
    # UnifiedAnalyzeRequest both inherit _JenkinsParamsMixin).
    if isinstance(body, _JenkinsParamsMixin):
        jenkins_fields = [
            "jenkins_url",
            "jenkins_user",
            "jenkins_password",
            "jenkins_ssl_verify",
            "jenkins_timeout",
        ]
        for field in jenkins_fields:
            value = getattr(body, field, None)
            if value is not None:
                overrides[field] = value

        # Never pair the deployment's Jenkins credentials with a different
        # Jenkins origin supplied per request (e.g. a pasted third-party URL).
        if body.jenkins_url and not is_same_origin(
            body.jenkins_url, settings.jenkins_url
        ):
            if body.jenkins_user is None:
                overrides["jenkins_user"] = ""
            if body.jenkins_password is None:
                overrides["jenkins_password"] = ""

        # Monitoring fields have non-None defaults in the model.  Only
        # apply them as overrides when explicitly sent by the caller
        # (present in ``model_fields_set``) so that omitted fields fall
        # back to the environment/settings default instead of always
        # overriding with the model default.
        for field in (
            "wait_for_completion",
            "poll_interval_minutes",
            "max_wait_minutes",
        ):
            if field in body.model_fields_set:
                overrides[field] = getattr(body, field)

    # UnifiedAnalyzeRequest-specific fields (Prow overrides)
    if isinstance(body, UnifiedAnalyzeRequest):
        if "prow_url" in body.model_fields_set and body.prow_url:
            overrides["prow_url"] = body.prow_url
        if "gcs_bucket" in body.model_fields_set and body.gcs_bucket:
            overrides["gcs_bucket"] = body.gcs_bucket

    merged_data = settings.model_dump(mode="python") | overrides
    return Settings.model_validate(merged_data)


# Truncation length for error signatures in log messages (SHA-256 prefix for readability)
_SIG_PREVIEW_LEN = 12


async def _apply_auto_review(
    job_id: str,
    test_name: str,
    error_sig: str,
    prev_job_id: str,
    prev_build: int | str,
    child_job_name: str = "",
    child_build_number: int = 0,
    error_sig_v2: str = "",
) -> None:
    """Apply auto-review to a single failure: mark reviewed, add comment, log.

    Args:
        job_id: Current analysis job ID.
        test_name: Name of the test being auto-reviewed.
        error_sig: Anchor signature that matched.
        error_sig_v2: Current-rules signature of the same failure, dual-written
            onto the comment so signature lookups find it either way.
        prev_job_id: Job ID of the previous matching analysis.
        prev_build: Build number of the previous matching analysis.
        child_job_name: Child job name (empty for top-level failures).
        child_build_number: Child build number (0 for top-level failures).
    """
    base_url = _extract_base_url()
    if base_url:
        job_link = f"{base_url}/results/{prev_job_id}"
        comment = (
            f"Auto-reviewed: identical failure signature found in previous "
            f"analysis {job_link} (build #{prev_build})"
        )
    else:
        comment = (
            f"Auto-reviewed: identical failure signature found in previous "
            f"analysis `{prev_job_id}` (build #{prev_build})"
        )
    await storage.set_reviewed(
        job_id,
        test_name,
        reviewed=True,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
        username=AI_SYSTEM_USERNAME,
    )
    await storage.add_comment(
        job_id,
        test_name,
        comment=comment,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
        error_signature=error_sig,
        error_signature_v2=error_sig_v2,
        username=AI_SYSTEM_USERNAME,
    )

    if child_job_name:
        logger.info(
            "Auto-reviewed %s (child %s#%d): identical signature %s found in "
            "previous analysis %s",
            test_name,
            child_job_name,
            child_build_number,
            error_sig[:_SIG_PREVIEW_LEN],
            prev_job_id,
        )
    else:
        logger.info(
            "Auto-reviewed %s: identical signature %s found in previous analysis %s",
            test_name,
            error_sig[:_SIG_PREVIEW_LEN],
            prev_job_id,
        )


async def _match_and_auto_review_failures(
    job_id: str,
    job_name: str,
    failures: list[dict[str, Any]],
    child_job_name: str = "",
    child_build_number: int = 0,
) -> tuple[int, int]:
    """Check failures against previous analyses and auto-review matches.

    For each failure, looks up the same test_name in the same job_name from a
    previous analysis. If the signatures match (either column -- see
    storage.previous_analysis_matches), applies auto-review.

    Args:
        job_id: Current analysis job ID.
        job_name: Jenkins job name.
        failures: List of failure dicts to check.
        child_job_name: Child job name (empty for top-level failures).
        child_build_number: Child build number (0 for top-level failures).

    Returns:
        Tuple of (auto_reviewed_count, total_failure_count).
    """
    reviewed = 0
    total = 0

    for failure in failures:
        total += 1
        test_name = failure.get("test_name", "")
        if not test_name or not storage.signature_hashes(failure):
            continue

        previous = await storage.find_matching_previous_analysis(
            job_name,
            test_name,
            job_id,
            child_job_name=child_job_name,
        )
        if previous is None:
            continue
        # Hash-set match, not equality on one column: the previous row may predate
        # the v2 rules and carry only its anchor, while this failure carries both.
        # Comparing a single column is what would silently stop auto-review from
        # chaining across a deploy. That helper, not signatures_match, carries
        # the wider "same normalized message" last resort -- a human confirms the
        # chain on the report, so only the history lookup may lean on it.
        if not storage.previous_analysis_matches(previous, failure):
            continue

        prev_job_id = previous["job_id"]
        prev_build = previous["build_number"] or previous.get("build_id") or 0
        await _apply_auto_review(
            job_id,
            test_name,
            failure.get("error_signature", ""),
            prev_job_id,
            prev_build,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
            error_sig_v2=failure.get("error_signature_v2", ""),
        )
        reviewed += 1

    return reviewed, total


async def _auto_review_matching_failures(
    job_id: str,
    job_name: str,
    build_number: int | str,
    result_data: dict[str, Any],
    settings: Settings,
) -> None:
    """Auto-review failures with identical signatures from previous analyses.

    For each failure in the result, looks up the same test_name in the same
    job_name from a previous analysis. If the signatures match (either column --
    see storage.previous_analysis_matches), marks the failure as reviewed with
    username=AI_SYSTEM_USERNAME and adds an explanatory comment.

    If all failures end up reviewed, pushes to exporters configured in
    AUTO_PUSH_EXPORTERS.

    Args:
        job_id: Current analysis job ID.
        job_name: Jenkins job name.
        build_number: Build number being analyzed.
        result_data: Stored result dict containing failures.
        settings: Application settings.
    """
    if not settings.enable_auto_review:
        logger.debug("Auto-review disabled, skipping for job_id=%s", job_id)
        return
    auto_reviewed_count = 0
    total_failures = 0

    # Process top-level failures
    reviewed, total = await _match_and_auto_review_failures(
        job_id, job_name, result_data.get("failures", [])
    )
    auto_reviewed_count += reviewed
    total_failures += total

    # Process child job failures (recursive)
    for child in result_data.get("child_job_analyses", []):
        child_reviewed, child_total = await _auto_review_child_failures(
            job_id, job_name, child
        )
        auto_reviewed_count += child_reviewed
        total_failures += child_total

    if auto_reviewed_count > 0:
        logger.info(
            "Auto-reviewed %d/%d failures for job %s (build #%s)",
            auto_reviewed_count,
            total_failures,
            job_name,
            build_number,
        )
        notify_job_status_changed(job_id)

        # Check if ALL failures are now reviewed → auto-push to configured exporters
        _raw_names = [
            _sanitize_control_chars(n.strip())
            for n in (settings.auto_push_exporters or "").split(",")
        ]
        auto_push_names = list(
            dict.fromkeys(n for n in _raw_names if n and n in _EXPORTER_CLASSES)
        )
        if (
            auto_push_names
            and total_failures > 0
            and await _unreviewed_failure_count(job_id, result_data) == 0
        ):
            # Auto-push must emit the same event timestamp as the manual
            # push endpoint: reuse the stored analysis timestamp instead
            # of push time.
            stored = await get_result(job_id)
            analysis_timestamp = _stored_analysis_timestamp(stored) if stored else None
            # One context per scope: a whole-job context carries only the
            # top-level failures, so a child-only pipeline would push nothing.
            for scope_job, scope_build in _push_scopes(result_data):
                context = await _build_export_context(
                    job_id=job_id,
                    result_data=result_data,
                    settings=settings,
                    child_job_name=scope_job,
                    child_build_number=scope_build,
                    pushed_by=AI_SYSTEM_USERNAME,
                    fetch_history=_exporter_needs_history_classifications(
                        auto_push_names
                    ),
                    fetch_tracked_in_links=_exporter_needs_tracked_in_links(
                        auto_push_names, settings
                    ),
                    analysis_timestamp=analysis_timestamp,
                )
                for plugin_name in auto_push_names:
                    logger.info(
                        "All failures auto-reviewed for job %s%s, pushing to "
                        "'%s' (pushed_by=%s)",
                        job_id,
                        f" scope {scope_job}#{scope_build}" if scope_job else "",
                        plugin_name,
                        AI_SYSTEM_USERNAME,
                    )
                    await _auto_push_context(
                        job_id, plugin_name, context, settings=settings
                    )


async def _auto_push_context(
    job_id: str,
    plugin_name: str,
    context: ExportContext,
    *,
    settings: Settings,
) -> None:
    """Push one already-built context to one exporter; never raises.

    Auto-push runs inside the analysis pipeline, so a broken exporter must
    degrade to a warning: the analysis itself already succeeded.
    """
    try:
        exporter = _create_exporter(plugin_name, settings)
    except (ValueError, TimeoutError, OSError, TypeError, RuntimeError) as exc:
        logger.warning(
            "Auto-push skipped for exporter '%s', job_id=%s: %s",
            plugin_name,
            job_id,
            exc,
        )
        return
    try:
        with exporter:
            result = await exporter.push(context)
        if not result.success:
            logger.warning(
                "Auto-push to '%s' returned failure for job_id=%s: %s",
                plugin_name,
                job_id,
                result.message,
            )
    except Exception:
        logger.warning(
            "Auto-push to '%s' failed for job_id=%s",
            plugin_name,
            job_id,
            exc_info=True,
        )


async def _auto_review_child_failures(
    job_id: str,
    job_name: str,
    child: dict[str, Any],
) -> tuple[int, int]:
    """Auto-review failures within a child job analysis.

    Returns:
        Tuple of (auto_reviewed_count, total_failure_count).
    """
    child_job_name = child.get("job_name", "")
    child_build_number = child.get("build_number", 0)

    reviewed, total = await _match_and_auto_review_failures(
        job_id,
        job_name,
        child.get("failures", []),
        child_job_name=child_job_name,
        child_build_number=child_build_number,
    )

    # Recurse into nested failed_children
    for nested_child in child.get("failed_children", []):
        nested_reviewed, nested_total = await _auto_review_child_failures(
            job_id, job_name, nested_child
        )
        reviewed += nested_reviewed
        total += nested_total

    return reviewed, total


def _collect_all_failures(
    items: Sequence[FailureAnalysis | ChildJobAnalysis],
) -> list[FailureAnalysis]:
    """Recursively collect all FailureAnalysis objects from a mixed list.

    Recurses into ChildJobAnalysis objects to find nested failures.

    Args:
        items: Mixed list of FailureAnalysis and ChildJobAnalysis objects.

    Returns:
        Flat list of all FailureAnalysis objects found.
    """
    result: list[FailureAnalysis] = []
    for item in items:
        if isinstance(item, FailureAnalysis):
            result.append(item)
        elif isinstance(item, ChildJobAnalysis):
            result.extend(_collect_all_failures(item.failures))
            result.extend(_collect_all_failures(item.failed_children))
    return result


async def _enrich_result_with_jira(
    failures: Sequence[FailureAnalysis | ChildJobAnalysis],
    settings: Settings,
    ai_provider: str = "",
    ai_model: str = "",
    job_id: str = "",
    *,
    requested_enable_jira: bool | None = None,
    deployment: Settings,
) -> TrackerSearch:
    """Enrich PRODUCT BUG failures with Jira matches.

    Collects all FailureAnalysis objects from the provided list,
    recursing into ChildJobAnalysis objects, then searches Jira
    for matching issues. Results are attached in-place.

    Args:
        failures: Mixed list of FailureAnalysis and ChildJobAnalysis objects.
        settings: The request's effective settings (may carry per-request
            overrides such as ``jira_project_key``).
        ai_provider: AI provider for Jira relevance filtering.
        ai_model: AI model for Jira relevance filtering.
        job_id: Job identifier for token usage tracking.
        requested_enable_jira: The request's own ``enable_jira`` flag, ``None``
            when the request did not mention it.
        deployment: The deployment settings, used only to word the reason a
            search did not run.

    Returns:
        The per-tracker record to stamp on the result; never raises.
    """
    if not (settings.jira_enabled and requested_enable_jira is not False):
        # Word the refusal truthfully, in this order: the request refused (on a
        # deployment that is fine), the deployment is unconfigured, or the run's
        # own settings lack a field the request did not supply.
        if requested_enable_jira is False and not jira_unavailable_reason(deployment):
            reason = (
                "Jira search is disabled by this analysis request (enable_jira=false)"
            )
        elif not deployment.jira_enabled:
            reason = jira_unavailable_reason(deployment) or "Jira search is disabled"
        else:
            reason = (
                jira_unavailable_reason(settings)
                or "Jira search is disabled by this analysis request"
            )
        logger.info("Jira search not run for job=%s: %s", job_id, reason)
        return issue_matching.tracker_search(
            reason=reason,
            scope=[settings.jira_project_key] if settings.jira_project_key else [],
        )

    all_failures = _collect_all_failures(failures)
    if not any(
        isinstance(failure.analysis.product_bug_report, ProductBugReport)
        and failure.analysis.product_bug_report.jira_search_keywords
        for failure in all_failures
    ):
        reason = "no PRODUCT BUG failure carried search keywords"
        logger.info("Jira search not run for job=%s: %s", job_id, reason)
        return issue_matching.tracker_search(
            reason=reason,
            scope=[settings.jira_project_key] if settings.jira_project_key else [],
        )
    await safe_update_progress(job_id, "enriching_jira")
    logger.info("Enriching failures with Jira for job=%s", job_id)
    return await enrich_with_jira_matches(
        all_failures,
        settings,
        ai_provider,
        ai_model,
        job_id=job_id,
    )


async def _enrich_result_with_github_duplicates(
    failures: Sequence[FailureAnalysis | ChildJobAnalysis],
    settings: Settings,
    deployment: Settings,
    ai_provider: str = "",
    ai_model: str = "",
    job_id: str = "",
    tests_repo_url: str = "",
    additional_repos: Sequence[Any] = (),
) -> TrackerSearch:
    """Enrich PRODUCT BUG failures with already-filed GitHub issues.

    Searches the run's own repositories — the existing-issue question, kept
    distinct from the tests-repo code-fix search. Uses the deployment
    credential only: no user or session credential is read.

    Args:
        failures: Mixed list of FailureAnalysis and ChildJobAnalysis objects.
        settings: Settings the AI call is configured from.
        deployment: Deployment settings (the token and the on/off gate).
        ai_provider: AI provider for relevance filtering.
        ai_model: AI model for relevance filtering.
        job_id: Job identifier for token usage tracking.
        tests_repo_url: The run's effective tests repo URL.
        additional_repos: The run's additional repositories.

    Returns:
        The per-tracker record to stamp on the result; never raises.
    """
    repo_urls, skipped_repos = run_repo_urls(tests_repo_url, additional_repos)
    github_token = (
        deployment.github_token.get_secret_value() if deployment.github_token else ""
    )
    blocker = duplicate_search_blocker(
        deployment, github_token, repo_urls, skipped_repos=skipped_repos
    )
    if blocker:
        logger.info("GitHub duplicate search not run for job=%s: %s", job_id, blocker)
        return issue_matching.tracker_search(reason=blocker, scope=repo_urls)

    all_failures = _collect_all_failures(failures)
    if not any(
        isinstance(failure.analysis.product_bug_report, ProductBugReport)
        and failure.analysis.product_bug_report.jira_search_keywords
        for failure in all_failures
    ):
        reason = "no PRODUCT BUG failure carried search keywords"
        logger.info("GitHub duplicate search not run for job=%s: %s", job_id, reason)
        return issue_matching.tracker_search(reason=reason, scope=repo_urls)

    await safe_update_progress(job_id, "enriching_github_search")
    logger.info("Enriching failures with GitHub duplicate matches for job=%s", job_id)
    return await enrich_with_github_duplicate_matches(
        all_failures,
        settings,
        github_token,
        ai_provider,
        ai_model,
        job_id=job_id,
        repo_urls=repo_urls,
    )


def _stamp_tracker_search(
    data: dict[str, Any],
    jira_record: TrackerSearch,
    github_record: TrackerSearch,
) -> None:
    """Attach the per-tracker search record to the stored result."""
    data["tracker_search"] = {"jira": jira_record, "github": github_record}


async def _enrich_result_with_tests_repo_matches(
    failures: Sequence[FailureAnalysis | ChildJobAnalysis],
    settings: Settings,
    ai_provider: str = "",
    ai_model: str = "",
    job_id: str = "",
    tests_repo_url: str | None = None,
) -> None:
    """Enrich CODE ISSUE failures with tests repo issue matches.

    Collects all FailureAnalysis objects from the provided list,
    recursing into ChildJobAnalysis objects, then searches GitHub
    Issues for matching issues. Results are attached in-place.

    Args:
        failures: Mixed list of FailureAnalysis and ChildJobAnalysis objects.
        settings: Application settings with tests repo configuration.
        ai_provider: AI provider for relevance filtering.
        ai_model: AI model for relevance filtering.
        job_id: Job identifier for token usage tracking.
        tests_repo_url: Per-request tests repo URL override.  When
            not None and ``settings.tests_repo_url`` is unset, a
            temporary settings copy is created so that
            ``enrich_with_tests_repo_matches`` sees the URL.
    """
    effective_url = (
        tests_repo_url
        if tests_repo_url is not None
        else str(settings.tests_repo_url or "")
    )
    effective_url, _ = safe_parse_repo_ref(effective_url)
    if not effective_url:
        return

    # When the URL came from the request (not env), inject it into a
    # settings copy so downstream helpers see it.
    if effective_url != str(settings.tests_repo_url or ""):
        merged_data = settings.model_dump(mode="python")
        merged_data["tests_repo_url"] = effective_url
        settings = Settings.model_validate(merged_data)

    all_failures = _collect_all_failures(failures)
    await enrich_with_tests_repo_matches(
        all_failures,
        settings,
        ai_provider,
        ai_model,
        job_id=job_id,
    )


_AI_SESSION_TTL_HOURS = 8  # Short-lived for AI internal API calls


def _extract_explicit_metadata(
    body: BaseAnalysisRequest,
) -> dict[str, str] | None:
    """Extract non-empty request-supplied scalar metadata (team/tier/version)."""
    explicit = {
        key: value
        for key, value in (
            ("team", body.team),
            ("tier", body.tier),
            ("version", body.version),
        )
        if value
    }
    return explicit or None


async def _resolve_audit_actor_meta(
    actor: str,
) -> tuple[str, str | None, bool]:
    """Resolve ``(actor, actor_role, is_admin)`` for background audit events.

    Background tasks have no HTTP ``request`` from which ``record_audit`` can
    inherit role/admin state, and startup resume does not pass ``is_admin``.
    Resolving from storage keeps live and resumed audit rows consistent.
    """
    if not actor:
        return "system", "system", False
    if actor == "admin":
        return "admin", "admin", True
    try:
        user = await storage.get_user_by_username(actor)
    except sqlite3.Error, OSError:
        return actor, None, False
    if not user:
        return actor, None, False
    role = user.get("role") or None
    return actor, role, role == "admin"


async def _auto_assign_metadata(
    display_name: str,
    metadata_rules: list[dict[str, Any]] | None,
    extra_labels: list[str] | None = None,
    *,
    explicit: dict[str, str] | None = None,
    actor: str = "",
    job_id: str = "",
) -> None:
    """Best-effort metadata auto-assignment, label merge, and ingest audit."""
    rules = metadata_rules or []
    extras = extra_labels or []
    explicit_clean = {k: v for k, v in (explicit or {}).items() if v}
    if not rules and not extras and not explicit_clean:
        return
    try:
        assigned = await storage.auto_assign_job_metadata(
            display_name,
            rules,
            extra_labels=extras or None,
            explicit=explicit_clean or None,
        )
    except Exception:
        logger.warning(
            "Failed to auto-assign metadata for job '%s'",
            display_name,
            exc_info=True,
        )
        resolved_actor, actor_role, is_admin = await _resolve_audit_actor_meta(actor)
        failure_details: dict[str, Any] = {
            "trigger": "ingest",
            "reason": "internal_error",
        }
        if job_id:
            failure_details["job_id"] = job_id
        await record_audit(
            action="job.metadata_set",
            actor=resolved_actor,
            actor_role=actor_role,
            is_admin=is_admin,
            message=f"Ingest failed to assign metadata for job '{display_name}'",
            target_type="job",
            target_id=display_name,
            outcome="failure",
            details=failure_details,
        )
        return
    sources = (assigned or {}).get("sources") or {}
    if sources:
        resolved_actor, actor_role, is_admin = await _resolve_audit_actor_meta(actor)
        summary = ", ".join(f"{k}={v}" for k, v in sorted(sources.items()))
        details: dict[str, Any] = {
            "trigger": "ingest",
            "keys": sorted(sources),
            "sources": sources,
        }
        if job_id:
            details["job_id"] = job_id
        await record_audit(
            action="job.metadata_set",
            actor=resolved_actor,
            actor_role=actor_role,
            is_admin=is_admin,
            message=f"Ingest assigned metadata for job '{display_name}' ({summary})",
            target_type="job",
            target_id=display_name,
            outcome="success",
            details=details,
        )


async def _ai_admin_role_current(username: str) -> bool:
    """Check the live role and enabled state, not a role captured when chat was queued."""
    return await auth_principal.is_admin_role_current(username)


_ADMIN_MULTIPLEX_TOPICS = frozenset({"token-usage", "settings", "admin-chat"})
_ADMIN_SSE_RECHECK_INTERVAL_SECONDS = auth_principal.ADMIN_SSE_RECHECK_INTERVAL_SECONDS


async def _is_admin_sse_authorized(
    request: Request, *, raise_on_error: bool = False
) -> bool:
    """Re-verify that a long-lived admin SSE caller is still an active admin."""
    return await auth_principal.is_admin_sse_authorized(
        request,
        settings_getter=get_settings,
        admin_role_check=_ai_admin_role_current,
        raise_on_error=raise_on_error,
    )


def _make_admin_sse_auth_check(
    request: Request,
    *,
    recheck_interval: float = _ADMIN_SSE_RECHECK_INTERVAL_SECONDS,
) -> Callable[[], Awaitable[bool]]:
    """Build a per-stream admin auth check with revocation-epoch polling."""
    return auth_principal.make_admin_sse_auth_check(
        request,
        authorize_fn=_is_admin_sse_authorized,
        recheck_interval=recheck_interval,
    )


async def _create_ai_auth_header(
    username: str,
    is_admin: bool = False,
    *,
    refuse_storage_fault: bool = False,
    is_ai_session: bool = False,
) -> str:
    """Create a short-lived session token for AI internal API calls.

    Returns a Bearer auth header string, or empty string on failure/no user.

    ``is_ai_session`` marks tokens minted for server-initiated analysis runs
    that legitimately invoke ``POST /history/classify`` as ``rootcoz-ai``.
    Job chat and admin chat callers must leave it False.

    ``refuse_storage_fault`` is for a caller that cannot serve a useful result
    without the token (the two chat Starts): a non-transient storage fault is
    re-raised instead of returning ``""``, which every other caller needs so a
    run still proceeds.
    A lock is never re-raised — it is transient and already retried by
    ``storage.create_session``. Neither the empty-username exit nor the two
    ``is_admin`` role re-checks are affected: they return ``""`` before any
    exception exists, so the flag is a no-op for a demoted admin.
    """
    if not username:
        return ""
    try:
        if is_admin and not await _ai_admin_role_current(username):
            logger.info("AI admin session denied: user %s is no longer admin", username)
            return ""
        session_token = await storage.create_session(
            username,
            is_admin=is_admin,
            ttl_hours=_AI_SESSION_TTL_HOURS,
            is_ai_session=is_ai_session,
        )
        if is_admin and not await _ai_admin_role_current(username):
            await storage.delete_session(session_token)
            logger.info(
                "AI admin session discarded: user %s is no longer admin", username
            )
            return ""
        return f"Bearer {session_token}"
    except Exception as exc:
        logger.warning("Failed to create AI session", exc_info=True)
        if refuse_storage_fault and not storage.is_lock_failure(exc):
            raise
        return ""


async def _cleanup_ai_session(auth_header: str) -> None:
    """Revoke the short-lived AI session token created for an analysis run."""
    if not auth_header:
        return
    try:
        token = auth_header.removeprefix("Bearer ").strip()
        if token:
            await storage.delete_session(token)
    except Exception:
        logger.warning("Failed to delete AI session token", exc_info=True)


async def _preflight_sidecar_check(
    job_id: str,
    ai_provider: str,
    ai_model: str,
    display_name: str,
    build_number: int | str | None = None,
    jenkins_url: str = "",
    job_name: str = "",
    source_warnings: list[str] | None = None,
) -> bool:
    """Check sidecar availability, fail the job if unreachable. Returns True if available."""
    available, msg = await check_sidecar_available()
    if available:
        return True
    logger.error(
        "AI sidecar sanity check failed for job %s (%s/%s)",
        job_id,
        ai_provider,
        ai_model,
    )
    logger.error("AI preflight failed for job %s: %s", job_id, msg)
    fail_result = FailureAnalysisResult(
        job_id=job_id,
        status="failed",
        summary=make_user_friendly_error(msg),
        ai_provider=ai_provider,
        ai_model=ai_model,
    )
    fail_data = fail_result.model_dump(mode="json")
    fail_data["error"] = fail_result.summary
    fail_data["job_name"] = job_name or display_name
    if build_number is not None:
        fail_data["build_number"] = build_number
    if jenkins_url:
        stamp_build_url(fail_data, jenkins_url)
    if source_warnings:
        fail_data["source_warnings"] = source_warnings
    await _preserve_request_params(job_id, fail_data)
    await update_status(job_id, "failed", fail_data)
    notify_active_count_changed()
    notify_dashboard_changed()
    notify_job_status_changed(job_id)
    return False


async def _carry_forward_overrides(job_id: str, result_data: dict[str, Any]) -> None:
    """Carry forward user classification overrides from previous jobs. Best-effort."""
    try:
        carried = await storage.carry_forward_user_overrides(job_id, result_data)
        if carried:
            logger.info(
                "Carried forward %d user classification override(s) for job_id=%s",
                carried,
                job_id,
            )
    except Exception:
        logger.warning(
            "Failed to carry forward user overrides for job_id=%s",
            job_id,
            exc_info=True,
        )


def _build_base_request_params(
    ai_provider: str,
    ai_model: str,
    peer_ai_configs_resolved: list[Any] | None = None,
    *,
    tests_repo_url: str = "",
    tests_repo_token: str = "",
    tests_repo_ref: str = "",
    additional_repos: list[Any] | None = None,
) -> dict[str, Any]:
    """Serialize the common request parameters shared by all analysis endpoints.

    Captures the AI configuration, peer configs, tests repo, and additional
    repos.  Callers pass the **resolved** (effective) values so that env-var
    and config-file defaults are persisted, not just request-body values.

    Args:
        ai_provider: Resolved AI provider name.
        ai_model: Resolved AI model name.
        peer_ai_configs_resolved: Resolved peer AI configs (already validated).
        tests_repo_url: Effective tests repo URL (already resolved from
            request body / env / config).
        tests_repo_token: Authentication token for cloning private tests repo.
        tests_repo_ref: Git ref (branch/tag) for tests repo checkout.
        additional_repos: Effective additional repos list (already resolved).

    Returns:
        Dict of serializable base request parameters.
    """
    return {
        "ai_provider": ai_provider,
        "ai_model": ai_model,
        "peer_ai_configs": [
            c.model_dump() if hasattr(c, "model_dump") else c
            for c in (peer_ai_configs_resolved or [])
        ],
        "additional_repos": [
            ar.model_dump(mode="json") if hasattr(ar, "model_dump") else ar
            for ar in additional_repos
        ]
        if additional_repos is not None
        else None,
        "tests_repo_url": tests_repo_url,
        "tests_repo_token": tests_repo_token,
        "tests_repo_ref": tests_repo_ref,
    }


def _apply_base_analysis_overrides(
    params: dict[str, Any],
    body: BaseAnalysisRequest,
    merged: Settings,
) -> None:
    """Apply BaseAnalysisRequest overrides to a base params dict.

    Centralises the serialisation of per-request overrides that both the
    unified ``/analyze`` endpoint and the file/raw re-analyze path need.
    Mutates *params* in place.
    """
    params["enable_jira"] = _resolve_enable_jira(body, merged)
    # Jira credentials are Server Settings only — persist the effective
    # (server) values so stored request_params replay exactly what the
    # analysis ran with; requests cannot supply or override them.
    params["jira_email"] = merged.jira_email or ""
    params["jira_api_token"] = (
        merged.jira_api_token.get_secret_value() if merged.jira_api_token else ""
    )
    params["jira_pat"] = merged.jira_pat.get_secret_value() if merged.jira_pat else ""
    params["jira_oauth_client_secret"] = (
        merged.jira_oauth_client_secret.get_secret_value()
        if merged.jira_oauth_client_secret
        else ""
    )
    params["jira_atst_token"] = (
        merged.jira_atst_token.get_secret_value() if merged.jira_atst_token else ""
    )
    params["atlassian_oauth_cloud_id"] = (
        body.atlassian_oauth_cloud_id
        if body.atlassian_oauth_cloud_id is not None
        else (merged.atlassian_oauth_cloud_id or "")
    )
    params["jira_site_url"] = (
        body.jira_site_url
        if body.jira_site_url is not None
        else (merged.jira_site_url or "")
    )
    params["jira_project_key"] = (
        body.jira_project_key
        if body.jira_project_key is not None
        else (merged.jira_project_key or "")
    )
    params["jira_max_results"] = (
        body.jira_max_results
        if body.jira_max_results is not None
        else merged.jira_max_results
    )
    # Only persist explicitly submitted tokens — never the server deployment
    # default. Chat sessions must not inherit GITHUB_TOKEN from job params.
    params["github_token"] = body.github_token if body.github_token is not None else ""
    params["ai_call_timeout"] = (
        body.ai_call_timeout
        if body.ai_call_timeout is not None
        else merged.ai_call_timeout
    )
    params["max_concurrent_ai_calls"] = (
        body.max_concurrent_ai_calls
        if body.max_concurrent_ai_calls is not None
        else merged.max_concurrent_ai_calls
    )
    # Always persist peer_analysis_max_rounds so non-default values survive
    # re-analyze round-trips.
    params["peer_analysis_max_rounds"] = merged.peer_analysis_max_rounds
    # Persist job metadata overrides & labels for resume/re-analyze round-trips
    for meta_key in ("team", "tier", "version"):
        meta_val = getattr(body, meta_key, None)
        if meta_val:
            params[meta_key] = meta_val
    if body.labels:
        params["labels"] = body.labels


def _stamp_reanalysis_metadata(
    request_params: dict[str, Any],
    reanalyzed_from_job_id: str,
    reanalyzed_from_job_name: str,
) -> None:
    """Write re-analysis origin fields into *request_params* when present."""
    if reanalyzed_from_job_id:
        request_params["reanalyzed_from_job_id"] = reanalyzed_from_job_id
        if reanalyzed_from_job_name:
            request_params["reanalyzed_from_job_name"] = reanalyzed_from_job_name


def _append_reanalysis_forward_link(
    result_data: dict[str, Any], new_job_id: str
) -> None:
    """Record *new_job_id* in the original job's ``reanalyzed_to_job_ids``."""
    params = result_data.get("request_params")
    if not new_job_id or not isinstance(params, dict):
        return
    links = params.get("reanalyzed_to_job_ids") or []
    if not isinstance(links, list):
        links = []
    if new_job_id not in links:
        links.append(new_job_id)
    params["reanalyzed_to_job_ids"] = links


def _remove_reanalysis_forward_link(result_data: dict[str, Any], job_id: str) -> None:
    """Drop *job_id* from the original job's ``reanalyzed_to_job_ids``."""
    params = result_data.get("request_params")
    if not isinstance(params, dict):
        return
    links = params.get("reanalyzed_to_job_ids")
    if isinstance(links, list) and job_id in links:
        params["reanalyzed_to_job_ids"] = [j for j in links if j != job_id]


def _make_unlinker(job_id: str) -> Callable[[dict[str, Any]], None]:
    """Return a ``patch_result_json`` callback unlinking *job_id*.

    A factory rather than an inline lambda: the value is bound instead of the
    loop variable (ruff B023) and the callback type is inferable by mypy.
    """

    def _unlink(data: dict[str, Any]) -> None:
        _remove_reanalysis_forward_link(data, job_id)

    return _unlink


async def _reanalysis_origins(job_ids: Iterable[str]) -> dict[str, str]:
    """Map each re-analysis job id to the origin job it points back to.

    Read before the rows are deleted.  A failed lookup is logged, never
    raised — the deletion itself must still succeed.
    """
    origins: dict[str, str] = {}
    for job_id in job_ids:
        origin_id = ""
        try:
            stored = await storage.get_result(job_id)
            params = ((stored or {}).get("result") or {}).get("request_params") or {}
            origin_id = str(params.get("reanalyzed_from_job_id") or "")
        except Exception:
            logger.warning(
                f"Failed to look up the origin of deleted job {job_id}",
                exc_info=True,
            )
        if origin_id:
            origins[job_id] = origin_id
    return origins


async def _unlink_reanalysis_origins(origins: Mapping[str, str]) -> None:
    """Remove the deleted job ids in *origins* from their origins' links.

    Called *after* the rows are deleted so a link committed while the deletion
    was in flight is unlinked too, and a link created afterwards is skipped by
    the job-existence check on the enqueue patch.  A failed patch is logged,
    never raised — the deletion itself must still succeed.
    """
    for job_id, origin_id in origins.items():
        try:
            await patch_result_json(origin_id, _make_unlinker(job_id))
            notify_job_status_changed(origin_id)
        except Exception:
            logger.warning(
                f"Failed to remove deleted re-analysis {job_id} from origin {origin_id}",
                exc_info=True,
            )


# Per-failure in-place re-analysis (#455). Mirrors ``_chat_job_tasks``: a set per
# job, because the "already running" refusal is per *failure*, so two failures of
# one job can be re-analysed concurrently and the first completion must not
# release protection for the second.
_failure_reanalysis_jobs: dict[str, set[asyncio.Task[Any]]] = {}


def _retention_is_protected(job_id: str) -> bool:
    """True while a live analysis, a chat turn or a per-failure re-analysis holds this job."""
    return (
        job_id in _job_tasks
        or job_id in _chat_job_tasks
        or job_id in _failure_reanalysis_jobs
    )


async def _retention_prepare(job_ids: list[str]) -> Mapping[str, str]:
    """Read the re-analysis origins before retention deletes the rows."""
    return await _reanalysis_origins(job_ids)


def _track_failure_reanalysis(
    job_id: str, task: asyncio.Task[Any], reservation: asyncio.Task[Any] | None
) -> None:
    """Swap a re-analysis reservation for the spawned task.

    The reservation is the request's own task, held from before the payload patch
    until the background task exists; it is dropped here so an in-place
    re-analysis protects the job for exactly its own lifetime. The id leaves the
    registry only when the last task of this job finishes.
    """
    tasks = _failure_reanalysis_jobs.setdefault(job_id, set())
    if reservation is not None:
        tasks.discard(reservation)
    tasks.add(task)

    def _release(_finished: asyncio.Task[Any]) -> None:
        remaining = _failure_reanalysis_jobs.get(job_id)
        if remaining is None:
            return
        remaining.discard(task)
        if not remaining:
            _failure_reanalysis_jobs.pop(job_id, None)

    task.add_done_callback(_release)


def _release_failure_reanalysis(
    job_id: str, reservation: asyncio.Task[Any] | None
) -> None:
    """Drop a reservation whose background task was never spawned (a refusal)."""
    if reservation is None:
        return
    tasks = _failure_reanalysis_jobs.get(job_id)
    if tasks is None:
        return
    tasks.discard(reservation)
    if not tasks:
        _failure_reanalysis_jobs.pop(job_id, None)


async def _finish_job_deletion(
    requested_ids: list[str], deleted_ids: list[str], origins: Mapping[str, str]
) -> list[str]:
    """Everything a deleted job leaves behind: caches, links, sessions, disk.

    ``requested_ids`` are invalidated (over-invalidating a job whose deletion failed
    costs one extra read), ``deleted_ids`` are the ones that really went. Returns the
    ids whose workspace cleanup did not clear, so the retention task can retry them.

    One helper for every deletion path, so a pruned job ends exactly as an
    interactively deleted one does.
    """
    # Before any await below: the deletion is committed, so a read arriving during
    # the cleanup must not serve the deleted jobs' badges.
    for job_id in requested_ids:
        _invalidate_enrichments_cache(job_id)
    deleted = set(deleted_ids)
    # A job whose deletion failed keeps its row, so its origin keeps the link.
    await _unlink_reanalysis_origins(
        {jid: origin_id for jid, origin_id in origins.items() if jid in deleted}
    )
    await _cleanup_revoked_ai_sessions()
    cleanup_failed: list[str] = []
    for job_id in deleted_ids:
        if not await _cleanup_deleted_job_disk_state(job_id):
            cleanup_failed.append(job_id)
    notify_active_count_changed()
    notify_dashboard_changed()
    return cleanup_failed


def _ensure_submitter_tag(tags: list[str] | None, username: str) -> list[str]:
    """Return *tags* with *username* included (lowercased, deduplicated)."""
    result = list(tags) if tags else []
    normalized = username.strip().lower()
    if not normalized or normalized in _SYSTEM_TAGS:
        return result
    # If any existing tag matches case-insensitively, keep list as-is
    if any(isinstance(t, str) and t.lower() == normalized for t in result):
        return result
    result.append(normalized)
    return result


def _strip_old_submitter_tag(tags: list[str], result_data: dict[str, Any]) -> list[str]:
    """Remove the old submitter's username tag so re-analyze adds only the new one."""
    old_submitter = (result_data.get("request_params") or {}).get("submitted_by", "")
    if not old_submitter:
        return tags
    old_normalized = old_submitter.strip().lower()
    if old_normalized in _SYSTEM_TAGS:
        return tags
    return [t for t in tags if not (isinstance(t, str) and t.lower() == old_normalized)]


def _analysis_state_for_ingest(
    ingest_only: bool,
) -> Literal["submitted", "analyzed"]:
    return ANALYSIS_STATE_SUBMITTED if ingest_only else ANALYSIS_STATE_ANALYZED


async def _finish_ci_ingest(
    *,
    job_id: str,
    display_name: str,
    source_result: CISourceResult,
    extra_labels: list[str] | None,
    metadata_job_name: str,
    metadata_rules: Any,
    ingest_only: bool,
    source: CISource | None,
    explicit_metadata: dict[str, str] | None = None,
    actor: str = "",
) -> None:
    """Persist fetched CI results and stop before AI when ingest_only."""
    _all_entries = source_result.test_entry_dicts()
    passed_count, skipped_count, failed_count = source_result.test_counts()
    analysis_state = _analysis_state_for_ingest(ingest_only)
    if ingest_only:
        summary = INGEST_COMPLETE_SUMMARY
        failures = source_result.unanalyzed_failure_analyses()
    else:
        summary = "No test failures found in the provided input."
        failures = []
    analysis_result = FailureAnalysisResult(
        job_id=job_id,
        status="completed",
        summary=summary,
        enriched_xml=getattr(source, "raw_xml", None),
        passed_count=passed_count,
        skipped_count=skipped_count,
        failed_count=failed_count,
        failures=failures,
        analysis_state=analysis_state,
    )
    result_data = analysis_result.model_dump(mode="json")
    result_data["job_name"] = display_name
    _stamp_result_metadata(result_data, source_result)
    child_job_analyses: list[Any] = []
    child_test_scopes: list[tuple[str, int, list[dict[str, Any]]]] = []
    if ingest_only and source is not None and source_result.child_job_infos:
        child_job_analyses, child_test_scopes = await source.analyze_children(
            source_result,
            settings=getattr(source, "settings", None),
            ingest_only=True,
        )
        if child_job_analyses:
            result_data["child_job_analyses"] = [
                c.model_dump(mode="json") for c in child_job_analyses
            ]
        _apply_cached_test_counts(result_data, _all_entries, child_test_scopes)
    await replace_job_test_entries(job_id, _all_entries, child_test_scopes)
    await _preserve_request_params(job_id, result_data)
    if ingest_only and (failures or child_job_analyses):
        await _carry_forward_overrides(job_id, result_data)
    logger.info(
        "Job %s: ingest complete (%s), %d failed, %d passed, %d skipped",
        job_id,
        analysis_state,
        result_data.get("failed_count", failed_count),
        result_data.get("passed_count", passed_count),
        result_data.get("skipped_count", skipped_count),
    )
    await _auto_assign_metadata(
        metadata_job_name,
        metadata_rules,
        extra_labels=extra_labels,
        explicit=explicit_metadata,
        actor=actor,
        job_id=job_id,
    )
    await update_status(job_id, "completed", result_data)
    notify_active_count_changed()
    notify_dashboard_changed()
    notify_job_status_changed(job_id)


def _resolve_additional_repos_validated(
    request: BaseAnalysisRequest, settings: Settings
) -> list[AdditionalRepo]:
    """Additional repos from the request or the stored server setting.

    A duplicate name inherited from a setting written before the write path
    validated it must be refused with the same 422 a duplicate in the request
    body gets — not escape as a server error (#402).
    """
    try:
        return resolve_additional_repos(request, settings)
    except ValidationError as exc:
        # No ``input_value``: it can be a credential.
        raise HTTPException(status_code=422, detail=_replay_shortfall(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=mask_url_value(str(exc))) from exc


async def _enqueue_ci_source_analysis(
    body: UnifiedAnalyzeRequest,
    merged: Settings,
    resolved_peers: list[Any] | None,
    display_name: str,
    analysis_type: str,
    base_url: str,
    username: str,
    *,
    tags: list[str] | None = None,
    message_prefix: str = "Analysis",
    reanalyzed_from_job_id: str = "",
    reanalyzed_from_job_name: str = "",
    is_admin: bool = False,
    ingest_only: bool = False,
    existing_job_id: str = "",
    is_generic_fallback: bool | None = None,
) -> dict[str, Any]:
    """Build params, persist initial state, spawn task, and return response.

    Shared enqueue path for all CISource plugins (file/raw/prow/jenkins).

    Args:
        body: The analysis request (``UnifiedAnalyzeRequest`` or similar).
        merged: Merged settings.
        resolved_peers: Validated peer AI configs.
        display_name: Human-readable job name.
        analysis_type: Source type key (``"file"``, ``"raw"``, ``"prow"``,
            ``"jenkins"``).
        base_url: Server base URL for result links.
        username: Authenticated user who submitted the request.
        tags: Optional pre-built tags list. When ``None``, uses ``body.tags``.
        message_prefix: Prefix for the queued-message ("Analysis" or
            "Re-analysis").

    Returns:
        JSON-serialisable response dict with ``status``, ``job_id``, links.
    """
    persist_merged = merged
    if ingest_only:
        ai_provider, ai_model = "", ""
        # Skip artifact download during ingest only; keep the caller's artifact
        # preference in stored request_params for a later in-place analyze.
        merged = merged.model_copy(update={"get_job_artifacts": False})
        resolved_peers = None
    else:
        token = ai_username.set(username)
        try:
            ai_provider, ai_model = await _resolve_ai_config_allow_defer(
                body, persist_merged, request=None
            )
        finally:
            ai_username.reset(token)

    # Resolve repos
    tests_repo_url_raw = resolve_tests_repo_url(body, persist_merged)
    tests_repo_url, tests_repo_ref = safe_parse_repo_ref(tests_repo_url_raw)
    resolved_tests_repo_token = (
        resolve_tests_repo_token(body, persist_merged) if tests_repo_url else ""
    )
    additional_repos_list = _resolve_additional_repos_validated(body, persist_merged)

    job_id = existing_job_id or str(uuid.uuid4())
    job_id_var.set(job_id)

    # Append short job_id suffix to generic fallback names for uniqueness
    should_suffix = (
        is_generic_fallback
        if is_generic_fallback is not None
        else (display_name in GENERIC_FALLBACK_DISPLAY_NAMES and not body.name)
    )
    if should_suffix:
        display_name = f"{display_name}-{job_id[:8]}"

    # Build and persist initial state
    base_params = _build_base_request_params(
        ai_provider,
        ai_model,
        resolved_peers,
        tests_repo_url=tests_repo_url,
        tests_repo_token=resolved_tests_repo_token,
        tests_repo_ref=tests_repo_ref,
        additional_repos=additional_repos_list,
    )
    base_params["raw_prompt"] = body.raw_prompt or ""
    base_params["issue_prompt"] = body.issue_prompt or ""
    base_params["analysis_type"] = analysis_type
    base_params["original_name"] = body.name or ""
    _apply_base_analysis_overrides(base_params, body, persist_merged)

    source_cls = CI_SOURCE_REGISTRY.get(analysis_type)
    if source_cls is None:
        raise HTTPException(
            status_code=422, detail=f"Unsupported analysis type: {analysis_type}"
        )
    try:
        source_cls.validate_request(body, persist_merged)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    source_cls.build_request_params(body, persist_merged, base_params)

    initial_result: dict[str, Any] = {
        "job_name": display_name,
        "display_name": display_name,
        "request_params": encrypt_sensitive_fields(base_params),
    }
    # Persist real identity for history matching and auto-review
    initial_result.update(source_cls.pre_persist_identity_from_request(body))
    prior: dict[str, Any] | None = None
    if existing_job_id:
        stored = await get_result(existing_job_id, strip_sensitive=False)
        prior_raw = stored.get("result") if stored else None
        if isinstance(prior_raw, dict):
            prior = prior_raw
    prior_submitted = ""
    prior_submitted_user_id: int | None = None
    if prior:
        prior_params = prior.get("request_params") or {}
        prior_submitted = str(prior_params.get("submitted_by") or "").strip()
        raw_prior_uid = prior_params.get("submitted_by_user_id")
        if isinstance(raw_prior_uid, int):
            prior_submitted_user_id = raw_prior_uid
    submitter = prior_submitted or username
    resolved_enqueue_user_id = ai_user_id.get()
    if resolved_enqueue_user_id is None:
        resolved_enqueue_user_id = await _resolve_user_id_safe(username)
    submitter_user_id = (
        prior_submitted_user_id if prior_submitted else resolved_enqueue_user_id
    )
    initial_result["request_params"]["submitted_by"] = submitter
    if submitter_user_id is not None:
        initial_result["request_params"]["submitted_by_user_id"] = submitter_user_id
    _stamp_reanalysis_metadata(
        initial_result["request_params"],
        reanalyzed_from_job_id,
        reanalyzed_from_job_name,
    )
    effective_tags = tags if tags is not None else (body.tags or None)
    initial_result["tags"] = _ensure_submitter_tag(effective_tags, submitter)
    initial_result["analysis_state"] = _analysis_state_for_ingest(ingest_only)
    if ingest_only:
        initial_result["analyzed_by"] = ""
        initial_result["analyzed_at"] = ""
    elif existing_job_id:
        initial_result["analyzed_by"] = username
        initial_result["analyzed_at"] = datetime.now(UTC).isoformat()
        if resolved_enqueue_user_id is not None:
            initial_result["request_params"]["analyzed_by_user_id"] = (
                resolved_enqueue_user_id
            )
    initial_status = source_cls.initial_status(body, persist_merged)
    # Prefer a known build URL at enqueue time (e.g. Jenkins waiting jobs).
    initial_build_url = source_cls.pre_enqueue_build_url(body, persist_merged)
    if prior:
        merged_result = dict(prior)
        for key, value in initial_result.items():
            if key == "failures" and not value:
                continue
            merged_result[key] = value
        initial_result = merged_result
        # request_params was rebuilt above, so carry the recorded re-analysis
        # links of the job analyzed in place over to the new params.
        prior_links = (prior.get("request_params") or {}).get("reanalyzed_to_job_ids")
        if isinstance(prior_links, list) and prior_links:
            initial_result["request_params"]["reanalyzed_to_job_ids"] = list(
                prior_links
            )
    await save_result(job_id, initial_build_url, initial_status, initial_result)
    notify_active_count_changed()
    notify_dashboard_changed()

    # Spawn background task
    task = _spawn_background(
        _process_ci_source_analysis(
            job_id=job_id,
            body=body,
            merged=merged,
            display_name=display_name,
            ai_provider=ai_provider,
            ai_model=ai_model,
            peer_ai_configs=resolved_peers,
            tests_repo_url=tests_repo_url,
            tests_repo_ref=tests_repo_ref,
            resolved_tests_repo_token=resolved_tests_repo_token,
            additional_repos_list=additional_repos_list,
            base_url=base_url,
            username=username,
            user_id=resolved_enqueue_user_id,
            is_admin=is_admin,
            ingest_only=ingest_only,
        )
    )
    _register_job_task(job_id, task)

    if reanalyzed_from_job_id:
        # Point the original job at this re-analysis (accumulating list) and
        # wake its open report.  The patch is conditional on this job still
        # existing, so a concurrent deletion can never be left with a dead link.
        # The job is already running, so a failed patch is logged rather than
        # raised — it must not orphan the new job.
        try:
            await patch_result_json(
                reanalyzed_from_job_id,
                lambda data: _append_reanalysis_forward_link(data, job_id),
                require_job_id=job_id,
            )
            notify_job_status_changed(reanalyzed_from_job_id)
        except Exception:
            logger.warning(
                f"Failed to record re-analysis {job_id} on origin "
                f"{reanalyzed_from_job_id}",
                exc_info=True,
            )

    response: dict[str, Any] = {
        "status": "queued",
        "job_id": job_id,
        "message": f"{message_prefix} job queued. Poll /results/{job_id} for status.",
    }
    return _attach_result_links(response, base_url, job_id)


# Keys that CISourceResult.identity is allowed to override on result dicts.
_ALLOWED_IDENTITY_KEYS = {"job_name", "build_number", "build_id"}


def _stamp_source_identity(
    data: dict[str, Any], source_result: CISourceResult | None
) -> None:
    """Apply source identity overrides (e.g. Prow job_name/build_number)."""
    if source_result is not None and source_result.identity:
        for key, value in source_result.identity.items():
            if key in _ALLOWED_IDENTITY_KEYS:
                data[key] = value


def _stamp_source_warnings(
    data: dict[str, Any], source_result: CISourceResult | None
) -> None:
    """Attach source warnings (GCS errors, oversize artifacts) to result."""
    if source_result is not None and source_result.warnings:
        data["source_warnings"] = source_result.warnings


def _stamp_source_metadata(
    data: dict[str, Any], source_result: CISourceResult | None
) -> None:
    """Attach Prow job metadata from the source plugin when available."""
    if source_result is not None and source_result.source_metadata:
        data["source_metadata"] = source_result.source_metadata


def _stamp_result_metadata(
    data: dict[str, Any], source_result: CISourceResult | None
) -> None:
    """Apply source identity, warnings, metadata, and build URL to result dict."""
    _stamp_source_identity(data, source_result)
    _stamp_source_warnings(data, source_result)
    _stamp_source_metadata(data, source_result)
    if source_result is not None and source_result.build_url:
        stamp_build_url(data, source_result.build_url)


def _count_test_entry_statuses(entries: list[dict[str, Any]]) -> tuple[int, int, int]:
    """Count passed/skipped/failed in normalized test entry dicts."""
    passed = skipped = failed = 0
    for entry in entries:
        status = entry.get("status")
        if status == "passed":
            passed += 1
        elif status == "skipped":
            skipped += 1
        elif status == "failed":
            failed += 1
    return passed, skipped, failed


def _apply_cached_test_counts(
    result_data: dict[str, Any],
    top_entries: list[dict[str, Any]],
    child_scopes: list[tuple[str, int, list[dict[str, Any]]]],
) -> None:
    """Cache job-level passed/skipped/failed counts on ``result_data``."""
    passed, skipped, failed = _count_test_entry_statuses(top_entries)
    for _, _, entries in child_scopes:
        c_passed, c_skipped, c_failed = _count_test_entry_statuses(entries)
        passed += c_passed
        skipped += c_skipped
        failed += c_failed
    result_data["passed_count"] = passed
    result_data["skipped_count"] = skipped
    result_data["failed_count"] = failed


async def _populate_failure_history_or_clear(
    job_id: str, result_data: dict[str, Any]
) -> bool:
    """Populate failure_history, clearing stale rows if the rewrite fails.

    Returns True when failure_history was rewritten or cleared, False when both
    failed so the caller can clear stale rows atomically inside ``update_status``.
    """
    try:
        await populate_failure_history(job_id, result_data)
        return True
    except Exception:
        logger.warning(
            "Failed to populate failure_history for job_id=%s",
            job_id,
            exc_info=True,
        )
        try:
            await delete_failure_history(job_id)
            return True
        except Exception:
            logger.warning(
                "Failed to clear stale failure_history for job_id=%s",
                job_id,
                exc_info=True,
            )
            return False


async def _persist_test_entries_and_cache_counts(
    job_id: str,
    source_result: CISourceResult | None,
    child_test_scopes: list[tuple[str, int, list[dict[str, Any]]]] | None,
    result_data: dict[str, Any],
) -> None:
    """Persist test outcomes and cache counts BEFORE update_status.

    Used by every early-exit completion path so the stored result carries
    the same cached counts as the normal completion path. On persist
    failure, counts are NOT cached — the stored result must never claim
    test outcomes the DB does not have.
    """
    all_test_entries = (
        source_result.test_entry_dicts() if source_result is not None else []
    )
    scopes = child_test_scopes or []
    try:
        await replace_job_test_entries(job_id, all_test_entries, scopes)
    except Exception:
        logger.warning(
            "Failed to persist test entries for job_id=%s",
            job_id,
            exc_info=True,
        )
    else:
        _apply_cached_test_counts(result_data, all_test_entries, scopes)


async def _run_per_group_analysis(
    *,
    groups: dict[str, list[Any]],
    console_context: str,
    repo_path: Path | None,
    ai_provider: str,
    ai_model: str,
    ai_call_timeout: int | None,
    custom_prompt: str,
    artifacts_context: str,
    server_url: str,
    job_id: str,
    additional_repos: dict[str, Path] | None,
    max_concurrent_ai_calls: int,
    auth_header: str,
    peer_ai_configs: list[Any] | None = None,
    peer_analysis_max_rounds: int = 3,
) -> list[Any]:
    """Run per-group analysis with parallel execution.

    Shared by the peer analysis path and the orchestrator fallback path.
    Creates one ``analyze_failure_group`` coroutine per failure group and
    runs them in parallel via ``run_parallel_with_limit``.

    Args:
        groups: Failure groups keyed by error signature.
        Other args: Forwarded to ``analyze_failure_group``.

    Returns:
        Flat list of FailureAnalysis objects from all groups.
    """

    async def _analyze_group(group_failures: list[Any], number: int) -> list[Any]:
        await safe_update_progress(
            job_id, f"analyzing_failures (group {number}/{len(groups)})"
        )
        logger.info(
            "Analyzing fallback group %d/%d for job=%s", number, len(groups), job_id
        )
        return await analyze_failure_group(
            failures=group_failures,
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
            additional_repos=additional_repos,
            max_concurrent_ai_calls=max_concurrent_ai_calls,
            auth_header=auth_header,
            all_groups=groups,
        )

    coroutines: list[Coroutine[Any, Any, Any]] = [
        _analyze_group(group_failures, number)
        for number, group_failures in enumerate(groups.values(), 1)
    ]

    results = await run_parallel_with_limit(
        coroutines, max_concurrency=max_concurrent_ai_calls
    )
    logger.debug(
        "AI analysis complete: %d results from %d groups",
        len(results),
        len(groups),
    )

    from rootcoz.engine.chat import safe_exception_frames

    all_analyses: list[FailureAnalysis] = []
    for (signature, failures), result in zip(groups.items(), results):
        if isinstance(result, Exception):
            logger.error(
                "Failed to analyze fallback group %s: %s\n%s",
                signature,
                type(result).__name__,
                safe_exception_frames(result),
            )
            all_analyses.extend(
                _failed_group_analyses(
                    signature,
                    failures,
                    analysis_error=incomplete_reason(result),
                    error_text=str(result),
                )
            )
        elif result:
            all_analyses.extend(result)
        else:
            logger.warning("Fallback group %s returned no analyses", signature)
            all_analyses.extend(_failed_group_analyses(signature, failures))
    return all_analyses


async def _analyze_failures_or_exit(
    *,
    job_id: str,
    test_failures: list[Any],
    console_context: str,
    artifacts_context: str,
    metadata_job_name: str,
    display_name: str,
    repo_path: Path,
    ai_provider: str,
    ai_model: str,
    merged: Settings,
    custom_prompt: str,
    server_url: str,
    peer_ai_configs: list[Any] | None,
    cloned_repos: dict[str, Any],
    auth_header: str,
    groups: dict[str, list[Any]],
    source_result: CISourceResult | None,
    child_job_analyses: list[ChildJobAnalysis] | None = None,
    child_test_scopes: list[tuple[str, int, list[dict[str, Any]]]] | None = None,
    extra_labels: list[str] | None = None,
    explicit_metadata: dict[str, str] | None = None,
    actor: str = "",
) -> tuple[list[Any], list[Any], int, list[CrossFailurePattern]] | None:
    """Resolve console-only / no-failure / junit analysis paths.

    Returns ``(all_analyses, test_failures, unique_errors, cross_failure_patterns)``,
    or ``None`` when an early-exit path already updated job status.
    """
    # Console-only analysis when no JUnit failures found but console
    # context exists (e.g. Prow build with no JUnit artifacts)
    if not test_failures and console_context:
        success, console_results, error_text = await run_console_only_analysis(
            test_name=metadata_job_name,
            console_context=console_context,
            artifacts_context=artifacts_context,
            repo_path=repo_path,
            ai_provider=ai_provider,
            ai_model=ai_model,
            ai_call_timeout=merged.ai_call_timeout,
            custom_prompt=custom_prompt,
            server_url=server_url,
            job_id=job_id,
            peer_ai_configs=peer_ai_configs,
            peer_analysis_max_rounds=merged.peer_analysis_max_rounds,
            additional_repos=cloned_repos or None,
            max_concurrent_ai_calls=merged.max_concurrent_ai_calls,
            auth_header=auth_header,
            call_type="console",
        )
        if not success:
            logger.error("Console-only analysis failed: %s", error_text)
            fail_result = FailureAnalysisResult(
                job_id=job_id,
                status="failed",
                summary=make_user_friendly_error(error_text),
                ai_provider=ai_provider,
                ai_model=ai_model,
                # A narration-only answer still carries a placeholder row with
                # its analysis_error, so the report says why it is unclassified.
                failures=console_results,
            )
            fail_data = fail_result.model_dump(mode="json")
            fail_data["error"] = fail_result.summary
            fail_data["job_name"] = display_name
            _stamp_result_metadata(fail_data, source_result)
            await _preserve_request_params(job_id, fail_data)
            await _attach_token_usage(job_id, fail_data)
            await update_status(job_id, "failed", fail_data)
            notify_active_count_changed()
            notify_dashboard_changed()
            notify_job_status_changed(job_id)
            notify_token_usage_changed()
            return None

        all_analyses = list(console_results)
        synthetic_failure = FailedTest(
            test_name=metadata_job_name,
            error_message=console_context,
        )
        return all_analyses, [synthetic_failure], 1, []

    if not test_failures:
        if source_result is not None and source_result.warnings and not console_context:
            # All data sources errored — report as failed, not clean
            analysis_result = FailureAnalysisResult(
                job_id=job_id,
                status="failed",
                summary=f"Could not fetch test data: {'; '.join(source_result.warnings)}",
                ai_provider=ai_provider,
                ai_model=ai_model,
            )
            result_data = analysis_result.model_dump(mode="json")
            result_data["error"] = analysis_result.summary
            result_data["job_name"] = display_name
            _stamp_result_metadata(result_data, source_result)
            await _preserve_request_params(job_id, result_data)
            await update_status(job_id, "failed", result_data)
            notify_active_count_changed()
            notify_dashboard_changed()
            notify_job_status_changed(job_id)
            return None

        # No failures and no console context — nothing to analyze
        analysis_result = FailureAnalysisResult(
            job_id=job_id,
            status="completed",
            summary="No test failures found and no console output to analyze.",
        )
        result_data = analysis_result.model_dump(mode="json")
        result_data["job_name"] = display_name
        _stamp_result_metadata(result_data, source_result)
        await _preserve_request_params(job_id, result_data)
        # Persist test outcomes and cache counts so /full and the dashboard
        # report real numbers instead of zeros on this no-failure path.
        await _persist_test_entries_and_cache_counts(
            job_id, source_result, child_test_scopes, result_data
        )
        await _auto_assign_metadata(
            metadata_job_name,
            merged.metadata_rules,
            extra_labels=extra_labels,
            explicit=explicit_metadata,
            actor=actor,
            job_id=job_id,
        )
        await update_status(job_id, "completed", result_data)
        notify_active_count_changed()
        notify_dashboard_changed()
        notify_job_status_changed(job_id)
        return None

    # Normal path: structured test failures
    logger.info(
        f"Starting AI analysis for {len(groups)} failure groups (provider={ai_provider}, model={ai_model})"
    )

    cross_failure_patterns: list[CrossFailurePattern] = []

    try:
        all_analyses, cross_failure_patterns = await run_orchestrated_analysis(
            groups=groups,
            console_context=console_context,
            repo_path=repo_path,
            ai_provider=ai_provider,
            ai_model=ai_model,
            ai_call_timeout=merged.ai_call_timeout,
            custom_prompt=custom_prompt,
            artifacts_context=artifacts_context,
            server_url=server_url,
            job_id=job_id,
            additional_repos=cloned_repos or None,
            auth_header=auth_header,
            max_concurrent_ai_calls=merged.max_concurrent_ai_calls,
            peer_ai_configs=peer_ai_configs,
            peer_analysis_max_rounds=merged.peer_analysis_max_rounds,
        )
    except (RuntimeError, ValueError, OSError, TypeError) as exc:
        from rootcoz.engine.chat import safe_exception_frames

        logger.warning(
            "Orchestrated analysis failed for job_id=%s; falling back to per-group analysis (%s)\n%s",
            job_id,
            type(exc).__name__,
            safe_exception_frames(exc),
        )
        logger.debug("Retrying analysis per group for job_id=%s", job_id)
        try:
            all_analyses = await _run_per_group_analysis(
                groups=groups,
                console_context=console_context,
                repo_path=repo_path,
                ai_provider=ai_provider,
                ai_model=ai_model,
                ai_call_timeout=merged.ai_call_timeout,
                custom_prompt=custom_prompt,
                artifacts_context=artifacts_context,
                server_url=server_url,
                job_id=job_id,
                peer_ai_configs=peer_ai_configs,
                peer_analysis_max_rounds=merged.peer_analysis_max_rounds,
                additional_repos=cloned_repos or None,
                max_concurrent_ai_calls=merged.max_concurrent_ai_calls,
                auth_header=auth_header,
            )
        except (RuntimeError, ValueError, OSError, TypeError) as fallback_exc:
            logger.error(
                "Fallback per-group analysis failed for job_id=%s (%s)\n%s",
                job_id,
                type(fallback_exc).__name__,
                safe_exception_frames(fallback_exc),
            )
            all_analyses = [
                analysis
                for signature, failures in groups.items()
                for analysis in _failed_group_analyses(
                    signature,
                    failures,
                    analysis_error=incomplete_reason(fallback_exc),
                    error_text=str(fallback_exc),
                )
            ]

    unique_errors = len(groups)

    # Placeholders keep failed tests visible but are not successful analyses.
    from rootcoz.sources.jenkins_source import child_has_successful_analysis

    if not any(not is_failed_analysis(a) for a in all_analyses) and not any(
        child_has_successful_analysis(c) for c in (child_job_analyses or [])
    ):
        error_msg = (
            f"All failure group(s) failed during analysis "
            f"({len(test_failures)} test failures, {unique_errors} unique errors)"
        )
        # A refusal is what the job records: the aggregate line names no cause,
        # and this is the one path that reaches a fully-failed job's summary.
        for analysis in all_analyses:
            details = (analysis.analysis.details or "").lstrip()
            if analysis.analysis.placeholder and details.startswith(
                SESSION_REFUSAL_MARKER
            ):
                error_msg = details
                break
        logger.error(f"Analysis fully failed for job_id={job_id}: {error_msg}")
        fail_result = FailureAnalysisResult(
            job_id=job_id,
            status="failed",
            summary=error_msg,
            ai_provider=ai_provider,
            ai_model=ai_model,
            failures=all_analyses,
        )
        fail_data = fail_result.model_dump(mode="json")
        fail_data["error"] = fail_result.summary
        fail_data["job_name"] = display_name
        if child_job_analyses:
            fail_data["child_job_analyses"] = [
                c.model_dump(mode="json") for c in child_job_analyses
            ]
        fail_data["failed_analysis_groups"] = len(groups) + _count_failed_child_groups(
            child_job_analyses or []
        )
        _stamp_result_metadata(fail_data, source_result)
        await _preserve_request_params(job_id, fail_data)
        await _attach_token_usage(job_id, fail_data)
        # Persist test outcomes and cache counts BEFORE update_status, so the
        # stored result carries them. Mirrors the normal completion path.
        await _persist_test_entries_and_cache_counts(
            job_id, source_result, child_test_scopes, fail_data
        )
        await update_status(job_id, "failed", fail_data)
        notify_active_count_changed()
        notify_dashboard_changed()
        notify_job_status_changed(job_id)
        notify_token_usage_changed()
        return None

    return all_analyses, test_failures, unique_errors, cross_failure_patterns


def _count_failed_child_groups(children: list[ChildJobAnalysis]) -> int:
    """Count failed signatures within each child build, including nested builds."""
    total = 0
    for child in children:
        signatures = {
            storage.resolve_signature(failure)
            for failure in child.failures
            if is_failed_analysis(failure)
        }
        total += len(signatures)
        if child.all_groups_failed and not child.failures:
            total += 1  # Console-only child analysis has no failure signature.
        total += _count_failed_child_groups(child.failed_children)
    return total


async def _reap_analysis_workspace(
    *,
    job_id: str,
    auth_header: str,
    source: CISource | None,
    repo_manager: RepositoryManager | None,
    repo_path: Path | None,
) -> None:
    """Revoke the AI session and reap one analysis run's workspace, off the loop.

    The single copy of the whole sequence both analysis ``finally`` blocks run:
    the graph/artifact steps first, then the session revoke. Kept here because
    the ordering only holds if it is edited in one place — the two copies had
    already drifted (#424).

    The revoke is last on purpose: a run cancelled mid-prompt leaves the sidecar
    executing a prompt whose history tools authenticate with this token, and
    analyses never abort their sidecar session (only chat does, ``client.abort``),
    so revoking first only makes that prompt's tool calls fail. Revoking last
    still guarantees the token is gone — ``create_task`` is not an await, so no
    cancellation can skip it, and ``shield`` keeps the revoke running after the
    caller's cancellation is delivered.
    """
    logger.debug(f"Cleaning up workspace for job_id={job_id}")
    steps: list[Callable[[], object]] = []
    # Downloaded CI artifacts are not the tree a live graph builder owns, so an
    # abandoned graph delete must not skip them: nothing else sweeps that dir.
    always: tuple[Callable[[], object], ...] = (
        (source.cleanup,) if source is not None else ()
    )
    if repo_manager is not None:
        from rootcoz.engine.graft import reap_graph
        from rootcoz.engine.graft_http import unregister_workspace

        if repo_path is not None:
            steps += [
                partial(unregister_workspace, repo_path),
                partial(reap_graph, job_id, repo_path),
            ]
        steps.append(repo_manager.cleanup)
    try:
        if steps or always:
            await cleanup_off_loop(job_id, *steps, always=always)
    finally:
        # Created in the ``finally`` so a cancelled cleanup cannot skip the
        # revoke, and after the steps so the token outlives them.
        await asyncio.shield(asyncio.create_task(_cleanup_ai_session(auth_header)))


async def _mark_queued_for_slot(job_id: str) -> None:
    """Show a job waiting for a free analysis slot as ``pending`` (#544).

    ``expect_status`` is not decoration: the acquire awaits this, so an abort can
    land first, and an unguarded write would put an aborted row back to ``pending``
    -- which the next boot would then resume.
    """
    snapshot = analysis_slots.snapshot(job_id)
    await update_status(
        job_id,
        "pending",
        expect_status=("pending", "running", "waiting"),
    )
    # ``analysis_started_at`` is left alone: a submitted job claimed for in-place
    # analysis is recognisable to the restart resume by its non-NULL stamp, so
    # clearing it here would resume the queued analysis as an ingest-only run.
    # The wait is kept out of the run length by re-stamping on admission instead.
    notify_active_count_changed()
    notify_dashboard_changed()
    notify_job_status_changed(job_id)
    logger.info(
        "Analysis %s queued for a slot (%d running, limit %d)",
        job_id,
        snapshot["running"],
        snapshot["limit"],
    )


async def _process_ci_source_analysis(
    *,
    job_id: str,
    body: UnifiedAnalyzeRequest,
    merged: Settings,
    display_name: str,
    ai_provider: str,
    ai_model: str,
    peer_ai_configs: list[Any] | None,
    tests_repo_url: str,
    tests_repo_ref: str,
    resolved_tests_repo_token: str,
    additional_repos_list: list[Any],
    base_url: str,
    username: str = "",
    user_id: int | None = None,
    is_admin: bool = False,
    ingest_only: bool = False,
) -> None:
    """Background task for CISource plugin analysis (file/raw/prow/jenkins)."""
    job_id_var.set(job_id)
    ai_username.set(username)
    ai_user_id.set(user_id)

    auth_header = ""
    repo_manager: RepositoryManager | None = None
    repo_path: Path | None = None
    source: CISource | None = None  # set after source creation; used by cleanup
    source_result = None  # set after source.fetch(); used by _stamp_source_warnings
    metadata_job_name = display_name  # updated from source_result.identity after fetch
    extra_labels = body.labels or None
    explicit_metadata = _extract_explicit_metadata(body)

    try:
        logger.info(
            f"Starting {body.type} analysis for job_id={job_id}, display_name={display_name}"
        )

        # Create source plugin via registry
        source = create_source_from_request(body.type, body, merged)

        # Pre-fetch hook (e.g. wait for Jenkins build completion)
        if source.requires_pre_fetch():
            await update_status(job_id, "waiting")
            notify_active_count_changed()
            notify_dashboard_changed()
            notify_job_status_changed(job_id)
            await safe_update_progress(job_id, source.pre_fetch_phase())
            notify_job_status_changed(job_id)

            pre_fetch_error = await source.pre_fetch(job_id)
            if pre_fetch_error:
                fail_data = {
                    "job_name": display_name,
                    "display_name": display_name,
                    "error": pre_fetch_error,
                    "analysis_state": _analysis_state_for_ingest(ingest_only),
                }
                _stamp_result_metadata(fail_data, None)
                await _preserve_request_params(job_id, fail_data)
                await update_status(job_id, "failed", fail_data)
                notify_active_count_changed()
                notify_dashboard_changed()
                notify_job_status_changed(job_id)
                return

        # Fetch failures from source. Waiting jobs switch only after pre-fetch completes.
        await update_status(job_id, "running")
        notify_active_count_changed()
        notify_dashboard_changed()
        notify_job_status_changed(job_id)
        await safe_update_progress(job_id, "fetching")
        source_result = await source.fetch()
        logger.debug(
            f"Source fetch complete: {len(source_result.failures)} failures, "
            f"{len(source_result.passed_tests)} passed, {len(source_result.skipped_tests)} skipped, "
            f"skip_analysis={source_result.skip_analysis}"
        )

        # Use source-provided job identity for metadata matching
        identity_job = source_result.identity.get("job_name")
        if identity_job:
            metadata_job_name = identity_job

        # Log and track source warnings (e.g. GCS access errors, oversize artifacts)
        for warning in source_result.warnings:
            logger.warning("Source warning for job %s: %s", job_id, warning)

        # Persist build URL to DB column (available after source fetch)
        if source_result.build_url:
            await storage.update_build_url(job_id, source_result.build_url)

        await source.persist_fetch_metadata(job_id, source_result)

        if ingest_only or source_result.skip_analysis:
            await _finish_ci_ingest(
                job_id=job_id,
                display_name=display_name,
                source_result=source_result,
                extra_labels=extra_labels,
                metadata_job_name=metadata_job_name,
                metadata_rules=merged.metadata_rules,
                ingest_only=ingest_only,
                source=source,
                explicit_metadata=explicit_metadata,
                actor=username,
            )
            return

        test_failures = source_result.failures
        console_context = source_result.console_context

        # A slot is held only by something that runs the AI pipeline (#544): the
        # two no-AI exits above (ingest-only and skip_analysis) have already
        # returned, and the CI build wait earlier is not an analysis. The queue is
        # ordered by the job's own created_at, so the oldest waiting analysis
        # starts first. The job shows 'pending' while it waits.
        await analysis_slots.acquire(
            job_id,
            created_at=await storage.get_job_created_at(job_id),
            on_queued=partial(_mark_queued_for_slot, job_id),
        )

        await update_status(job_id, "running")
        # The run starts on admission, not at the ``running`` the fetch wrote
        # before the gate, so the wait is not counted as analysis time (#544).
        await storage.restamp_analysis_started_at(job_id)
        notify_active_count_changed()
        notify_dashboard_changed()
        notify_job_status_changed(job_id)

        # Pre-flight: verify AI is reachable before spawning parallel tasks
        _preflight_build_number: int | str | None = source_result.identity.get(
            "build_number"
        )
        if not await _preflight_sidecar_check(
            job_id,
            ai_provider,
            ai_model,
            display_name,
            job_name=metadata_job_name,
            build_number=_preflight_build_number,
            jenkins_url=source_result.build_url or "",
            source_warnings=source_result.warnings or None,
        ):
            return

        auth_header = await _create_ai_auth_header(username, is_ai_session=True)

        # Group failures by error signature
        groups: dict[str, list[Any]] = defaultdict(list)
        for failure in test_failures:
            sig = get_failure_signature(failure)
            groups[sig].append(failure)

        logger.info(
            f"Grouped {len(test_failures)} failures into {len(groups)} unique error signatures (job_id: {job_id})"
        )
        logger.debug(
            f"Failure grouping complete: {len(groups)} unique signatures from {len(test_failures)} failures"
        )

        # Track whether AI was already resolved (settings.json cannot change it).
        # Post-overlay preflight below runs only when this is False.
        ai_resolved_before_overlay = bool(ai_provider and ai_model)

        # Clone repos, copy resources, link artifacts
        repo_manager = RepositoryManager()
        ws_result, artifacts_context = await setup_analysis_workspace(
            repo_manager,
            tests_repo_url=str(tests_repo_url) if tests_repo_url else "",
            tests_repo_ref=tests_repo_ref,
            tests_repo_token=resolved_tests_repo_token or "",
            additional_repos=additional_repos_list or None,
            extract_path=source_result.extract_path,
            artifacts_context=source_result.artifacts_context,
            job_id=job_id,
        )
        repo_path = ws_result.repo_path
        cloned_repos = ws_result.cloned_repos

        async def _fail_settings_overlay(error: str) -> None:
            fail_data: dict[str, Any] = {
                "job_name": metadata_job_name,
                "display_name": display_name,
                "error": error,
            }
            _stamp_result_metadata(fail_data, source_result)
            await _preserve_request_params(job_id, fail_data)
            await update_status(job_id, "failed", fail_data)
            notify_active_count_changed()
            notify_dashboard_changed()
            notify_job_status_changed(job_id)

        # Taken from the setup result rather than re-derived: the resolver may
        # have rewritten the name, and a name that no longer matches would
        # silently stop .rootcoz/settings.json being read from the clone.
        tests_cloned_path = ws_result.tests_repo_path

        try:
            effective = await resolve_repo_analysis_settings(
                job_id,
                tests_cloned_path,
                body,
                merged,
                ai_provider=ai_provider,
                ai_model=ai_model,
                peer_ai_configs=peer_ai_configs,
                additional_repos=additional_repos_list,
            )
        except RootcozSettingsError as exc:
            logger.error("Invalid .rootcoz/settings.json (details redacted)")
            await _fail_settings_overlay(str(exc))
            return

        ai_provider = effective.ai_provider
        ai_model = effective.ai_model
        peer_ai_configs = effective.peer_ai_configs
        additional_repos_list = effective.additional_repos
        merged = effective.settings

        tests_dir_name = (
            tests_cloned_path.name if tests_cloned_path is not None else None
        )
        try:
            assert_no_tests_repo_name_collision(tests_dir_name, additional_repos_list)
        except RootcozSettingsError as exc:
            logger.error(
                "Invalid .rootcoz/settings.json after overlay (details redacted)"
            )
            await _fail_settings_overlay(str(exc))
            return

        if not ai_provider or not ai_model:
            await _fail_settings_overlay(
                _ai_not_configured_message(None, "AI provider/model", is_admin=is_admin)
            )
            return

        ai_provider, ai_model = await _validate_catalog_pair(ai_provider, ai_model)
        for peer in peer_ai_configs or []:
            await _validate_catalog_pair(*_peer_catalog_pair(peer))

        # Post-overlay preflight only when AI was deferred / changed by settings.json
        if not ai_resolved_before_overlay and not await _preflight_sidecar_check(
            job_id,
            ai_provider,
            ai_model,
            display_name,
            job_name=body.job_name or "",
        ):
            return

        if additional_repos_list:
            additional_repos_cloned, repo_path = await clone_additional_repos(
                repo_manager,
                additional_repos_list,
                repo_path,
                job_id=job_id,
            )
            cloned_repos.update(additional_repos_cloned)

        await safe_update_progress(job_id, "analyzing")

        # Copy .rootcoz/{agents,skills,extensions}/ to workspace .pi/
        if cloned_repos:
            copy_rootcoz_pi_resources(cloned_repos, repo_path)

        custom_prompt = append_repo_context(
            (body.raw_prompt or "").strip(), ws_result.repo_context
        )
        server_url = _build_internal_server_url()

        # Write source-specific workspace context files via the plugin hook.
        if source is not None and repo_path:
            try:
                github_token = (
                    merged.github_token.get_secret_value()
                    if merged.github_token
                    else ""
                )
                custom_prompt = await apply_source_workspace_files(
                    source,
                    repo_path,
                    custom_prompt,
                    job_id,
                    github_token=github_token,
                )
            except Exception:
                logger.warning(
                    "Failed to prepare workspace files for job %s",
                    job_id,
                    exc_info=True,
                )

        # Handle child jobs (Jenkins pipeline sub-jobs)
        from rootcoz.sources.jenkins_source import child_has_successful_analysis

        child_job_analyses: list[ChildJobAnalysis] = []
        child_test_scopes: list[tuple[str, int, list[dict[str, Any]]]] = []
        if source_result.child_job_infos and source is not None:
            await safe_update_progress(job_id, "analyzing_child_jobs")
            notify_job_status_changed(job_id)
            child_job_analyses, child_test_scopes = await source.analyze_children(
                source_result,
                settings=merged,
                repo_path=repo_path,
                ai_provider=ai_provider,
                ai_model=ai_model,
                custom_prompt=custom_prompt,
                server_url=server_url,
                job_id=job_id,
                peer_ai_configs=peer_ai_configs,
                cloned_repos=cloned_repos,
                auth_header=auth_header,
            )

            # Pipeline/orchestrator: failed children, no direct test failures
            if child_job_analyses and not test_failures:
                analyzed_children = [
                    c for c in child_job_analyses if child_has_successful_analysis(c)
                ]
                if not analyzed_children:
                    summary = f"All {len(child_job_analyses)} child job analyses failed"
                    # A child's refusal names the cause; the count alone does
                    # not, and this path also reaches a fully-failed summary.
                    for child in child_job_analyses:
                        note = (child.note or "").lstrip()
                        if note.startswith(SESSION_REFUSAL_MARKER):
                            summary = note
                            break
                    fail_result = FailureAnalysisResult(
                        job_id=job_id,
                        status="failed",
                        summary=summary,
                        ai_provider=ai_provider,
                        ai_model=ai_model,
                    )
                    result_data = fail_result.model_dump(mode="json")
                    result_data["error"] = summary
                    result_data["job_name"] = display_name
                    result_data["child_job_analyses"] = [
                        c.model_dump(mode="json") for c in child_job_analyses
                    ]
                    _stamp_result_metadata(result_data, source_result)
                    await _preserve_request_params(job_id, result_data)
                    await _attach_token_usage(job_id, result_data)
                    # Aggregate available child counts so /full and the
                    # dashboard report real numbers on this path too.
                    await _persist_test_entries_and_cache_counts(
                        job_id, source_result, child_test_scopes, result_data
                    )
                    await update_status(job_id, "failed", result_data)
                    notify_active_count_changed()
                    notify_dashboard_changed()
                    notify_job_status_changed(job_id)
                    notify_token_usage_changed()
                    return

                total_failures = sum(
                    len(child.failures) for child in child_job_analyses
                )
                summary = (
                    f"Pipeline failed due to {len(child_job_analyses)} child job(s)."
                )
                if total_failures > 0:
                    summary += (
                        f" Total: {total_failures} failure(s) analyzed. "
                        "See child analyses below."
                    )

                # Enrich child failures before saving
                deployment = get_settings()
                jira_record = await _enrich_result_with_jira(
                    child_job_analyses,
                    merged,
                    ai_provider,
                    ai_model,
                    job_id=job_id,
                    requested_enable_jira=body.enable_jira,
                    deployment=deployment,
                )
                with github_search_run_scope():
                    if merged.tests_repo_url or tests_repo_url:
                        await _enrich_result_with_tests_repo_matches(
                            child_job_analyses,
                            merged,
                            ai_provider,
                            ai_model,
                            job_id=job_id,
                            tests_repo_url=tests_repo_url,
                        )
                    github_record = await _enrich_result_with_github_duplicates(
                        child_job_analyses,
                        merged,
                        deployment,
                        ai_provider,
                        ai_model,
                        job_id=job_id,
                        tests_repo_url=resolve_tests_repo_url(body, merged),
                        additional_repos=additional_repos_list,
                    )

                analysis_result = FailureAnalysisResult(
                    job_id=job_id,
                    status="completed",
                    summary=summary,
                    ai_provider=ai_provider,
                    ai_model=ai_model,
                    failures=[],
                )
                result_data = analysis_result.model_dump(mode="json")
                result_data["job_name"] = display_name
                result_data["child_job_analyses"] = [
                    c.model_dump(mode="json") for c in child_job_analyses
                ]
                result_data["failed_analysis_groups"] = _count_failed_child_groups(
                    child_job_analyses
                )
                _stamp_tracker_search(result_data, jira_record, github_record)
                if result_data["failed_analysis_groups"]:
                    logger.warning(
                        "Analysis job %s: %d child group(s) failed",
                        job_id,
                        result_data["failed_analysis_groups"],
                    )
                _stamp_result_metadata(result_data, source_result)
                await _preserve_request_params(job_id, result_data)
                await _attach_token_usage(job_id, result_data)
                fh_synced = await _populate_failure_history_or_clear(
                    job_id, result_data
                )

                # Persist top-level + child-scoped test entries
                await safe_update_progress(job_id, "saving")
                logger.info("Saving child job analysis for job=%s", job_id)
                _top_entries = source_result.test_entry_dicts()
                await replace_job_test_entries(job_id, _top_entries, child_test_scopes)
                _apply_cached_test_counts(result_data, _top_entries, child_test_scopes)

                await _carry_forward_overrides(job_id, result_data)
                try:
                    await _auto_review_matching_failures(
                        job_id,
                        metadata_job_name,
                        resolve_display_build_id(result_data),
                        result_data,
                        merged,
                    )
                except Exception:
                    logger.warning(
                        "Auto-review failed for job_id=%s",
                        job_id,
                        exc_info=True,
                    )
                await _auto_assign_metadata(
                    metadata_job_name,
                    merged.metadata_rules,
                    extra_labels=extra_labels,
                    explicit=explicit_metadata,
                    actor=username,
                    job_id=job_id,
                )
                if fh_synced:
                    await update_status(job_id, "completed", result_data)
                else:
                    await update_status(
                        job_id,
                        "completed",
                        result_data,
                        clear_stale_failure_history=True,
                    )
                notify_active_count_changed()
                notify_dashboard_changed()
                notify_job_status_changed(job_id)
                notify_token_usage_changed()
                await storage.make_classifications_visible(job_id)
                return

        analysis_result_tuple = await _analyze_failures_or_exit(
            job_id=job_id,
            test_failures=test_failures,
            console_context=console_context,
            artifacts_context=artifacts_context,
            metadata_job_name=metadata_job_name,
            display_name=display_name,
            repo_path=repo_path,
            ai_provider=ai_provider,
            ai_model=ai_model,
            merged=merged,
            custom_prompt=custom_prompt,
            server_url=server_url,
            peer_ai_configs=peer_ai_configs,
            cloned_repos=cloned_repos,
            auth_header=auth_header,
            groups=groups,
            source_result=source_result,
            child_job_analyses=child_job_analyses,
            child_test_scopes=child_test_scopes,
            extra_labels=extra_labels,
            explicit_metadata=explicit_metadata,
            actor=username,
        )
        if analysis_result_tuple is None:
            return
        all_analyses, test_failures, unique_errors, cross_failure_patterns = (
            analysis_result_tuple
        )

        failed_tests = [a for a in all_analyses if is_failed_analysis(a)]
        failed_analyses = len({storage.resolve_signature(a) for a in failed_tests})
        analysis_status: Literal["completed", "failed"] = (
            "completed"
            if len(all_analyses) > len(failed_tests)
            or any(child_has_successful_analysis(child) for child in child_job_analyses)
            else "failed"
        )
        if failed_analyses and not child_job_analyses:
            logger.warning(
                "Analysis job %s: %d group(s) failed; status=%s",
                job_id,
                failed_analyses,
                analysis_status,
            )
        summary = (
            f"Analyzed {len(test_failures)} test failures "
            f"({unique_errors} unique errors). "
            f"{len(all_analyses) - len(failed_tests)} analyzed successfully."
        )
        if failed_analyses:
            summary += (
                f" {failed_analyses} group(s) could not be analyzed: "
                "re-analyze the job, or classify them manually."
            )
        if child_job_analyses:
            summary = (
                f"{summary} Additionally, {len(child_job_analyses)} failed child "
                f"job(s) were analyzed recursively."
            )

        enrich_targets: list[Any] = list(all_analyses) + list(child_job_analyses)

        # Enrich with Jira matches
        logger.debug(
            f"Enriching with Jira matches (enable_jira={_resolve_enable_jira(body, merged)})"
        )
        deployment = get_settings()
        jira_record = await _enrich_result_with_jira(
            enrich_targets,
            merged,
            ai_provider,
            ai_model,
            job_id=job_id,
            requested_enable_jira=body.enable_jira,
            deployment=deployment,
        )

        # Share one GitHub search limiter across tests-repo and duplicate
        # enrichment so pacing, the 15s wait budget, and rate-limit
        # short-circuiting carry across both phases of the run.
        with github_search_run_scope():
            # Enrich with tests repo matches
            logger.debug(
                f"Enriching with tests repo matches (tests_repo_url={redact_url(str(tests_repo_url or ''))})"
            )
            if merged.tests_repo_url or tests_repo_url:
                await _enrich_result_with_tests_repo_matches(
                    enrich_targets,
                    merged,
                    ai_provider,
                    ai_model,
                    job_id=job_id,
                    tests_repo_url=tests_repo_url,
                )

            # Enrich with already-filed GitHub issues over the run's repositories
            github_record = await _enrich_result_with_github_duplicates(
                enrich_targets,
                merged,
                deployment,
                ai_provider,
                ai_model,
                job_id=job_id,
                tests_repo_url=resolve_tests_repo_url(body, merged),
                additional_repos=additional_repos_list,
            )

        # Build enriched XML if applicable (FileSource exposes raw_xml)
        enriched_xml = None
        source_raw_xml = getattr(source, "raw_xml", None)
        if source_raw_xml is not None:
            enriched_xml = build_enriched_xml(
                source_raw_xml, all_analyses, f"{base_url}/results/{job_id}"
            )

        analysis_result = FailureAnalysisResult(
            job_id=job_id,
            status=analysis_status,
            summary=summary,
            ai_provider=ai_provider,
            ai_model=ai_model,
            failures=all_analyses,
            enriched_xml=enriched_xml,
            cross_failure_patterns=cross_failure_patterns,
        )

        result_data = analysis_result.model_dump(mode="json")
        result_data["failed_analysis_groups"] = (
            failed_analyses + _count_failed_child_groups(child_job_analyses)
        )
        if child_job_analyses and result_data["failed_analysis_groups"]:
            logger.warning(
                "Analysis job %s: %d failed group(s) across direct and child scopes",
                job_id,
                result_data["failed_analysis_groups"],
            )
        result_data["job_name"] = display_name
        if child_job_analyses:
            result_data["child_job_analyses"] = [
                c.model_dump(mode="json") for c in child_job_analyses
            ]
        _stamp_tracker_search(result_data, jira_record, github_record)
        _stamp_result_metadata(result_data, source_result)
        logger.info(f"Analysis completed for job_id={job_id}: {summary}")
        await _preserve_request_params(job_id, result_data)

        # Attach token usage summary before persisting
        await _attach_token_usage(job_id, result_data)

        # Populate failure history and auto-review BEFORE marking completed
        await safe_update_progress(job_id, "saving")
        logger.info("Saving analysis for job=%s", job_id)
        fh_synced = await _populate_failure_history_or_clear(job_id, result_data)

        # Save ALL test entries (passed/skipped/failed) to test_entries table
        _all_test_entries = source_result.test_entry_dicts()
        await replace_job_test_entries(job_id, _all_test_entries, child_test_scopes)

        # Cache job-level test counts in result_json for dashboard display
        _apply_cached_test_counts(result_data, _all_test_entries, child_test_scopes)

        await _carry_forward_overrides(job_id, result_data)

        # Auto-review failures with matching signatures from previous analyses.
        # enable_auto_review toggle is enforced inside the function (early return)
        # to keep a single enforcement point and avoid DRY violation at call sites.
        try:
            await _auto_review_matching_failures(
                job_id,
                metadata_job_name,
                resolve_display_build_id(result_data),
                result_data,
                merged,
            )
        except Exception:
            _build_number = resolve_display_build_id(result_data)
            logger.warning(
                "Auto-review failed for job_id=%s, job_name=%s, build=%s",
                job_id,
                metadata_job_name,
                _build_number,
                exc_info=True,
            )

        # Auto-assign job metadata from request fields / rules / labels before
        # flipping status to completed so dashboard filters see it immediately.
        await _auto_assign_metadata(
            metadata_job_name,
            merged.metadata_rules,
            extra_labels=extra_labels,
            explicit=explicit_metadata,
            actor=username,
            job_id=job_id,
        )

        if fh_synced:
            await update_status(job_id, analysis_status, result_data)
        else:
            await update_status(
                job_id,
                analysis_status,
                result_data,
                clear_stale_failure_history=True,
            )
        notify_active_count_changed()
        notify_dashboard_changed()
        notify_job_status_changed(job_id)
        notify_token_usage_changed()

        # Reveal classifications created during analysis
        await storage.make_classifications_visible(job_id)

    except asyncio.CancelledError:
        logger.info(f"Analysis task cancelled for job_id={job_id}")
        return

    except UnsupportedResultEncoding as exc:
        # The stored payload is a newer build's, so this build can never store
        # this job's status or result. Fail it visibly, payload untouched,
        # instead of reporting an update that never happened.
        logger.error(f"Analysis for job_id={job_id} was not stored: {exc}")
        await fail_job_without_result_write(job_id, str(exc))
        notify_active_count_changed()
        notify_dashboard_changed()
        notify_job_status_changed(job_id)
        notify_token_usage_changed()
        return

    except Exception as e:
        logger.exception(f"Analysis failed for job {job_id}")
        user_error = make_user_friendly_error(e)
        fail_result = FailureAnalysisResult(
            job_id=job_id,
            status="failed",
            summary=user_error,
            ai_provider=ai_provider,
            ai_model=ai_model,
            analysis_state=_analysis_state_for_ingest(ingest_only),
        )
        fail_data = fail_result.model_dump(mode="json")
        fail_data["error"] = fail_result.summary
        _stamp_result_metadata(fail_data, source_result)
        await _preserve_request_params(job_id, fail_data)
        fail_data.setdefault("job_name", display_name)

        # Attach token usage even on failure
        await _attach_token_usage(job_id, fail_data)

        try:
            await update_status(job_id, "failed", fail_data)
        except UnsupportedResultEncoding as exc:
            # The failure result was refused as well: still end the job, visibly.
            logger.error(f"Failure result for job_id={job_id} was not stored: {exc}")
            await fail_job_without_result_write(job_id, str(exc))
        notify_active_count_changed()
        notify_dashboard_changed()
        notify_job_status_changed(job_id)
        notify_token_usage_changed()

    finally:
        # The slot is held through the reap -- the cap then bounds live workspaces,
        # not only live prompts -- and released in a nested finally so a raise or a
        # shutdown cancellation in the reap cannot keep it for the life of the
        # process. ``release`` itself stays synchronous: no ``await`` between here
        # and it means no second cancellation can land first.
        try:
            await _reap_analysis_workspace(
                job_id=job_id,
                auth_header=auth_header,
                source=source,
                repo_manager=repo_manager,
                repo_path=repo_path,
            )
        finally:
            analysis_slots.release(job_id)


async def _resolve_request_display_name(
    body: UnifiedAnalyzeRequest,
) -> tuple[str, bool]:
    """Resolve ``(display_name, is_generic_fallback)`` off the event loop."""
    display_name: str = body.name or ""
    if display_name:
        return display_name, False
    from rootcoz.sources.registry import SOURCE_REGISTRY

    source_cls = SOURCE_REGISTRY.get(body.type)
    if source_cls is None:
        return f"{body.type}-analysis", True
    return await asyncio.to_thread(source_cls.resolve_display_name, body)


def _resolve_submitted_job_name(body: UnifiedAnalyzeRequest, display_name: str) -> str:
    """The job name the caller submitted (#379).

    ``_resolve_request_display_name`` answers what the dashboard shows, which
    for file/raw is a generic fallback — an audit row has to name the job the
    caller asked for, so a submitted name wins and the fallback only fills in
    when the request carried none.
    """
    return body.job_name or body.prow_job_name or display_name


@app.post("/analyze", status_code=202, response_model=None, operation_id="analyze")
async def analyze(
    request: Request,
    body: UnifiedAnalyzeRequest,
    *,
    settings: Settings = _SETTINGS_DEP,
) -> dict[str, Any]:
    """Queue an end-to-end analysis job (CI ingest + AI).

    Dispatches to the appropriate CI source plugin based on the ``type`` field.
    All types return 202 with a job_id for async polling.
    Requires operator or admin role.
    """
    base_url = _extract_base_url()

    async def _run() -> tuple[
        str, str, str, str, Callable[[], Coroutine[Any, Any, dict[str, Any]]]
    ]:
        # Every preliminary check lives inside the audited scope: a denial, an
        # AI/peer config error or a settings-merge failure is an attempt too.
        _require_operator(request)
        _check_allow_list(request)
        token = ai_username.set(auth_principal.get_principal(request).username)
        try:
            provider, model = await _resolve_ai_config_allow_defer(
                body, settings, request
            )
            merged = _merge_settings(body, settings)
            resolved_peers = await _validate_peer_configs(body, merged)
        finally:
            ai_username.reset(token)

        display_name, is_generic_fallback = await _resolve_request_display_name(body)
        job_name = _resolve_submitted_job_name(body, display_name)

        async def _enqueue() -> dict[str, Any]:
            return await _enqueue_ci_source_analysis(
                body=body,
                merged=merged,
                resolved_peers=resolved_peers,
                display_name=display_name,
                analysis_type=body.type,
                base_url=base_url,
                username=auth_principal.get_principal(request).username,
                message_prefix="Analysis",
                is_admin=bool(auth_principal.get_principal(request).is_admin),
                is_generic_fallback=is_generic_fallback,
            )

        return provider, model, job_name, display_name, _enqueue

    return await _enqueue_audited_analysis(
        request=request, ingest_only=False, prepare=_run
    )


@app.post("/submit", status_code=202, response_model=None, operation_id="submit")
async def submit(
    request: Request,
    body: UnifiedAnalyzeRequest,
    *,
    settings: Settings = _SETTINGS_DEP,
) -> dict[str, Any]:
    """Queue CI ingest without AI analysis.

    Same source validation and test-result collection as ``POST /analyze``,
    then stops before repository clone and AI. Requires operator or admin.
    """
    base_url = _extract_base_url()

    async def _run() -> tuple[
        str, str, str, str, Callable[[], Coroutine[Any, Any, dict[str, Any]]]
    ]:
        # Preliminary checks stay inside the audited scope (see ``analyze``).
        _require_operator(request)
        _check_allow_list(request)
        display_name, is_generic_fallback = await _resolve_request_display_name(body)
        job_name = _resolve_submitted_job_name(body, display_name)
        merged = _merge_settings(body, settings)

        async def _enqueue() -> dict[str, Any]:
            return await _enqueue_ci_source_analysis(
                body=body,
                merged=merged,
                resolved_peers=None,
                display_name=display_name,
                analysis_type=body.type,
                base_url=base_url,
                username=auth_principal.get_principal(request).username,
                message_prefix="Submit",
                is_admin=bool(auth_principal.get_principal(request).is_admin),
                ingest_only=True,
                is_generic_fallback=is_generic_fallback,
            )

        return "", "", job_name, display_name, _enqueue

    return await _enqueue_audited_analysis(
        request=request, ingest_only=True, prepare=_run
    )


def _dominant_classification(result_data: dict[str, Any]) -> str | None:
    """The most common failure classification in a stored result, if any.

    What the previous run concluded, computed from the stored failures the
    re-analyze path already holds — no extra query, no failure bodies.
    """
    counts: Counter[str] = Counter()
    for failure, _child_job, _child_build in _iter_scoped_failures(result_data):
        analysis = failure.get("analysis")
        if isinstance(analysis, dict) and analysis.get("classification"):
            counts[analysis["classification"]] += 1
    return counts.most_common(1)[0][0] if counts else None


async def _audit_analysis_rerun(
    *,
    request: Request,
    job_id: str,
    result_data: dict[str, Any],
    provider: str,
    model: str,
    outcome: Literal["success", "failure"],
    trigger: str = "manual",
    failure_uuid: str = "",
    test_name: str = "",
) -> None:
    """Record one ``analysis.rerun`` — who re-ran what, with what, and why.

    ``provider``/``model`` are the pair the run was queued with (empty when it
    defers to the tests repo's ``settings.json``). ``trigger`` names the entry
    point: ``manual`` for a whole job, ``failure`` for one failure re-analyzed
    in place, which also records that failure's uuid and test name.

    ``previous_classification`` is the job's dominant classification — what the
    whole-job rerun may overturn — so it is absent for a single-failure rerun,
    which leaves every other failure's classification alone.
    """
    details: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "trigger": trigger,
    }
    subject = f"job {job_id}"
    if failure_uuid:
        details["failure_uuid"] = failure_uuid
        details["test_name"] = test_name
        subject = f"failure {failure_uuid} of job {job_id}"
    else:
        previous_classification = _dominant_classification(result_data)
        if previous_classification:
            details["previous_classification"] = previous_classification
    await record_audit(
        action="analysis.rerun",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"User '{auth_principal.get_principal(request).username}' re-ran the analysis of {subject}"
            f" with {provider or '<deferred>'}/{model or '<deferred>'}"
            f" ({trigger}, {outcome})"
        ),
        target_type="job",
        target_id=job_id,
        outcome=outcome,
        details=details,
        request=request,
    )


async def _enqueue_audited_analysis(
    *,
    request: Request,
    ingest_only: bool,
    prepare: Callable[
        [],
        Coroutine[
            Any,
            Any,
            tuple[
                str,
                str,
                str,
                str,
                Callable[[], Coroutine[Any, Any, dict[str, Any]]],
            ],
        ],
    ],
) -> dict[str, Any]:
    """Enqueue a CI analysis as exactly one ``analysis.submit`` row.

    Shared by ``POST /analyze`` and ``POST /submit``, which promise the same
    thing: one row per attempt whatever the outcome. ``prepare`` performs every
    preliminary check and returns ``(provider, model, job_name, display_name,
    enqueue)`` with the AI pair actually resolved by
    ``_resolve_ai_config_allow_defer`` — never the raw request fields, so a
    server default is recorded as the model that ran. ``job_name`` is the name
    the caller submitted; ``display_name`` is what the dashboard will show and
    is recorded only when it says something else. ``ingest_only`` says which
    endpoint it came from, and the job id is recorded only once the enqueue
    produced one. The row is written from ``finally`` so a refusal and a crash
    leave the same evidence as a success, through one call site.
    """
    # ``ingest_only`` first: it is the one thing every submission knows. The
    # provider/model pair joins it only when a real analysis was resolved, so a
    # row never ships an empty string as a value.
    details: dict[str, Any] = {"ingest_only": ingest_only}
    outcome: Literal["success", "failure", "denied"] = "success"
    queued: dict[str, Any] = {}
    job_id = ""
    try:
        provider, model, job_name, display_name, enqueue = await prepare()
        details["job_name"] = job_name
        if display_name != job_name:
            details["display_name"] = display_name
        if provider:
            details["provider"] = provider
        if model:
            details["model"] = model
        queued = await enqueue()
        job_id = str(queued.get("job_id") or "")
    except HTTPException as exc:
        outcome, reason = _audit_rejection(exc)
        details["reason"] = reason
        raise
    except asyncio.CancelledError:
        # A cancelled request never produced a job, so it is not a success.
        outcome = "failure"
        details["reason"] = "cancelled"
        raise
    except Exception:
        outcome = "failure"
        details["reason"] = "internal_error"
        raise
    finally:
        what = "an ingest-only job" if ingest_only else "an analysis"
        provider = details.get("provider") or "<deferred>"
        model = details.get("model") or "<deferred>"
        await record_audit(
            action="analysis.submit",
            actor=auth_principal.get_principal(request).username,
            message=(
                f"User '{auth_principal.get_principal(request).username}' submitted {what}"
                f"{' ' + job_id if job_id else ''} with"
                f" {provider}/{model} ({outcome})"
            ),
            target_type="job",
            target_id=job_id or None,
            outcome=outcome,
            details=details,
            request=request,
        )
    return queued


@app.post(
    "/results/{job_id}/analyze",
    status_code=202,
    response_model=None,
    operation_id="analyzeSubmittedJob",
)
async def analyze_submitted_job(
    job_id: str,
    request: Request,
    body: ReAnalyzeRequest | None = None,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Run the AI pipeline in place on a submitted (ingest-only) job."""
    _check_allow_list(request)
    _require_operator(request)

    stored = await get_result(job_id, strip_sensitive=False)
    if not stored or not stored.get("result"):
        raise HTTPException(status_code=404, detail=f"Result {job_id} not found")

    result_data = stored["result"]
    state = result_data.get("analysis_state") or stored.get("analysis_state")
    if state != ANALYSIS_STATE_SUBMITTED:
        raise HTTPException(
            status_code=409,
            detail="Only submitted jobs can be analyzed in place. Use re-analyze for analyzed jobs.",
        )
    if stored.get("status") in ACTIVE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail="Job is still ingesting; wait until submit completes.",
        )

    if "request_params" not in result_data:
        raise HTTPException(
            status_code=400,
            detail="Submitted job has no stored request_params; cannot analyze",
        )

    params = result_data.get("request_params", {})
    analysis_type = params.get("analysis_type", "jenkins")
    try:
        decrypted_params = decrypt_sensitive_fields(dict(params))
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Failed to decrypt stored params: {exc}",
        ) from exc
    _validate_decrypted_sensitive_fields(decrypted_params)

    unified_fields = _unified_fields_from_stored_params(decrypted_params, analysis_type)
    if body is not None:
        for field_name in body.model_fields_set:
            unified_fields[field_name] = getattr(body, field_name)
    if "get_job_artifacts" not in unified_fields:
        unified_fields["get_job_artifacts"] = True
    try:
        unified_body = UnifiedAnalyzeRequest.model_validate(
            unified_fields, context={"stored_replay": True}
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_replay_shortfall(exc)) from exc
    source_cls = CI_SOURCE_REGISTRY.get(analysis_type)
    if source_cls is None:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported analysis type: {analysis_type}",
        )

    await _resolve_ai_config_allow_defer(unified_body, get_settings(), request)
    merged = _merge_settings(unified_body, get_settings())
    resolved_peers = await _validate_peer_configs(unified_body, merged)
    existing_name = (
        unified_body.name
        or result_data.get("display_name")
        or result_data.get("job_name")
    )
    if existing_name:
        display_name = existing_name
        is_generic_fallback = False
    else:
        display_name, is_generic_fallback = await asyncio.to_thread(
            source_cls.resolve_display_name, unified_body
        )
    claim = await claim_submitted_job_for_analyze(job_id)
    if claim is None:
        raise HTTPException(
            status_code=409,
            detail="Job is already being analyzed or is no longer submitted.",
        )
    (
        previous_status,
        previous_failure_reason,
        previous_analysis_started_at,
        previous_completed_at,
    ) = claim
    rerun = {
        "request": request,
        "job_id": job_id,
        "result_data": result_data,
        "provider": unified_body.ai_provider or "",
        "model": unified_body.ai_model or "",
    }
    try:
        queued = await _enqueue_ci_source_analysis(
            body=unified_body,
            merged=merged,
            resolved_peers=resolved_peers,
            display_name=display_name,
            analysis_type=analysis_type,
            base_url=_extract_base_url(),
            username=auth_principal.get_principal(request).username,
            tags=list(result_data.get("tags") or []),
            message_prefix="Analysis",
            is_admin=bool(auth_principal.get_principal(request).is_admin),
            existing_job_id=job_id,
            is_generic_fallback=is_generic_fallback,
        )
    except Exception:
        await release_submitted_job_analyze_claim(
            job_id,
            previous_status,
            previous_failure_reason,
            previous_analysis_started_at,
            previous_completed_at,
        )
        await _audit_analysis_rerun(**rerun, outcome="failure")
        raise
    await _audit_analysis_rerun(**rerun, outcome="success")
    return queued


def _unified_fields_from_stored_params(
    decrypted_params: dict[str, Any], analysis_type: str
) -> dict[str, Any]:
    """Rebuild UnifiedAnalyzeRequest fields from stored request_params."""
    unified_fields: dict[str, Any] = {"type": analysis_type}
    stored_name = decrypted_params.get("original_name", "")
    if stored_name:
        unified_fields["name"] = stored_name
    source_cls = CI_SOURCE_REGISTRY.get(analysis_type)
    if source_cls is None:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported analysis type for re-analysis: {analysis_type}",
        )
    try:
        unified_fields.update(source_cls.restore_reanalyze_fields(decrypted_params))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _copy_analysis_settings(decrypted_params, unified_fields)
    return unified_fields


@app.post(
    "/re-analyze/{job_id}",
    status_code=202,
    response_model=None,
    operation_id="reAnalyze",
)
async def re_analyze(
    job_id: str,
    request: Request,
    body: ReAnalyzeRequest,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Re-analyze a previously analyzed job with the same (or overridden) settings.

    Loads stored request_params from the original analysis, applies any
    overrides from the request body, and queues a new analysis with a
    fresh job_id.
    """
    _check_allow_list(request)
    _require_operator(request)
    base_url = _extract_base_url()

    # Load the original result (with sensitive fields for credential reuse)
    stored = await get_result(job_id, strip_sensitive=False)
    if not stored or not stored.get("result"):
        raise HTTPException(status_code=404, detail=f"Result {job_id} not found")

    result_data = stored["result"]

    # Resolve origin display name now so it can be denormalized into request_params
    origin_job_display_name = (
        result_data.get("display_name") or result_data.get("job_name") or job_id
    )

    if "request_params" not in result_data:
        raise HTTPException(
            status_code=400,
            detail="Original analysis has no stored request_params; cannot re-analyze",
        )

    # Detect analysis type from stored params
    params = result_data.get("request_params", {})
    analysis_type = params.get(
        "analysis_type", "jenkins"
    )  # default to jenkins for backward compat

    # Rebuild a UnifiedAnalyzeRequest and re-submit via the shared CI source path
    try:
        decrypted_params = decrypt_sensitive_fields(dict(params))
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Failed to decrypt stored params: {exc}",
        ) from exc

    _validate_decrypted_sensitive_fields(decrypted_params)

    unified_fields = _unified_fields_from_stored_params(decrypted_params, analysis_type)
    source_cls = CI_SOURCE_REGISTRY.get(analysis_type)
    if source_cls is None:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported analysis type for re-analysis: {analysis_type}",
        )

    # Apply overrides from request body
    for field_name in body.model_fields_set:
        unified_fields[field_name] = getattr(body, field_name)

    try:
        unified_body = UnifiedAnalyzeRequest.model_validate(
            unified_fields, context={"stored_replay": True}
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_replay_shortfall(exc)) from exc

    # Tags: carry forward + auto-add re-analyze
    existing_tags = list(result_data.get("tags", []))
    if "re-analyze" not in existing_tags:
        existing_tags.append("re-analyze")
    # Remove old submitter tag — enqueue will add the current submitter
    existing_tags = _strip_old_submitter_tag(existing_tags, result_data)
    if "tags" in body.model_fields_set:
        for t in getattr(body, "tags", None) or []:
            if t not in existing_tags:
                existing_tags.append(t)
    unified_body.tags = existing_tags

    # Validate and merge settings
    provider, model = await _resolve_ai_config_allow_defer(
        unified_body, get_settings(), request
    )
    try:
        merged = _merge_settings(unified_body, get_settings())
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=_replay_shortfall(exc)) from exc
    resolved_peers = await _validate_peer_configs(unified_body, merged)

    # Resolve display name — prefer original name, then plugin fallback
    if unified_body.name:
        display_name = unified_body.name
        is_generic_fallback = False
    else:
        display_name, is_generic_fallback = await asyncio.to_thread(
            source_cls.resolve_display_name, unified_body
        )

    rerun = {
        "request": request,
        "job_id": job_id,
        "result_data": result_data,
        "provider": provider,
        "model": model,
    }
    try:
        queued = await _enqueue_ci_source_analysis(
            body=unified_body,
            merged=merged,
            resolved_peers=resolved_peers,
            display_name=display_name,
            analysis_type=analysis_type,
            base_url=base_url,
            username=auth_principal.get_principal(request).username,
            tags=unified_body.tags,
            message_prefix="Re-analysis",
            reanalyzed_from_job_id=job_id,
            reanalyzed_from_job_name=origin_job_display_name,
            is_admin=bool(auth_principal.get_principal(request).is_admin),
            is_generic_fallback=is_generic_fallback,
        )
    except Exception:
        await _audit_analysis_rerun(**rerun, outcome="failure")
        raise
    await _audit_analysis_rerun(**rerun, outcome="success")
    return queued


def _push_scopes(
    result_data: dict[str, Any],
) -> list[tuple[str | None, int | None]]:
    """Every scope that has failures: the job itself plus each child node.

    Auto-push must build one context per scope — a whole-job context contains
    only the top-level ``failures`` list, so a pipeline whose failures live in
    child jobs would push nothing at all. Two child nodes can share a
    (name, build) pair; they resolve to the same subtree, so a duplicate
    scope is pushed once.
    """
    scopes: list[tuple[str | None, int | None]] = []
    if result_data.get("failures"):
        scopes.append((None, None))
    seen: set[tuple[str | None, int | None]] = set(scopes)

    def _walk(children: list[Any]) -> None:
        for child in children:
            if not isinstance(child, dict):
                continue
            if child.get("failures"):
                scope = (child.get("job_name") or None, child.get("build_number"))
                if scope not in seen:
                    seen.add(scope)
                    scopes.append(scope)
            _walk(child.get("failed_children", []))

    _walk(result_data.get("child_job_analyses", []))
    return scopes


def _iter_scoped_failures(
    result_data: dict[str, Any],
    *,
    scope_job: str = "",
    scope_build: int = 0,
) -> Iterator[tuple[dict[str, Any], str, int]]:
    """Yield ``(failure, child_job_name, child_build_number)`` across the tree.

    Walks the top-level ``failures`` list (child scope ``""``/``0``), then
    ``child_job_analyses`` and nested ``failed_children`` recursively.

    ``scope_job``/``scope_build`` give the identity of the subtree's own
    failures: a child-scoped push passes the child's name and build, so its
    failures resolve against the review key they are stored under.
    """
    for failure in result_data.get("failures", []):
        if isinstance(failure, dict):
            yield failure, scope_job, scope_build

    def _walk_children(
        children: list[Any],
    ) -> Iterator[tuple[dict[str, Any], str, int]]:
        for child in children:
            if not isinstance(child, dict):
                continue
            child_job = child.get("job_name", "")
            child_build = child.get("build_number", 0)
            for failure in child.get("failures", []):
                if isinstance(failure, dict):
                    yield failure, child_job, child_build
            # Recurse into nested failed_children
            yield from _walk_children(child.get("failed_children", []))

    yield from _walk_children(result_data.get("child_job_analyses", []))


async def _apply_effective_classifications(
    job_id: str, result_data: dict[str, Any]
) -> None:
    """Apply user classification overrides to failures in result_data.

    Batch-queries all overrides for the job, then walks all failures
    (top-level, children, and nested failed_children) applying them.
    Clears stale subtype fields consistent with _resolve_effective_failure.
    """
    overrides = await storage.get_all_effective_classifications(job_id)
    if not overrides:
        return

    def _apply_override(
        failure: dict[str, Any], child_job_name: str, child_build_number: int
    ) -> None:
        if not isinstance(failure, dict):
            return
        test_name = failure.get("test_name", "")
        if not test_name:
            return
        analysis = failure.get("analysis")
        effective = storage.effective_override(
            overrides, str(test_name), child_job_name, child_build_number
        )
        if not effective:
            return
        if not isinstance(analysis, dict):
            # A legacy plain-text analysis carries no classification, so the
            # override has nowhere to land. Materialise it here — otherwise the
            # listing (which reads overrides directly) calls the failure
            # complete while the report still shows it unclassified.
            failure["analysis"] = {
                "classification": effective,
                "details": analysis if isinstance(analysis, str) else "",
            }
            return
        current = analysis.get("classification", "")
        if effective == current:
            return
        analysis["classification"] = effective
        analysis["_original_classification"] = current
        # Clear stale subtype fields (consistent with _resolve_effective_failure)
        if effective == "CODE ISSUE":
            analysis["product_bug_report"] = False
        elif effective == "PRODUCT BUG":
            analysis["code_fix"] = False
        elif effective == "INFRASTRUCTURE":
            analysis["code_fix"] = False
            analysis["product_bug_report"] = False

    for failure, child_job_name, child_build_number in _iter_scoped_failures(
        result_data
    ):
        _apply_override(failure, child_job_name, child_build_number)


@app.get("/api/results/fields", operation_id="listResultFields")
async def list_result_fields() -> dict[str, Any]:
    """Return the allowlist of field paths for sparse GET /results/{job_id}."""
    return {"fields": sorted(RESULT_FIELD_PATHS)}


@app.get("/api/results/incomplete", operation_id="apiIncompleteAnalyses")
async def api_incomplete_analyses(
    limit: int = Query(
        default=100,
        ge=1,
        description=(
            "Max jobs to return; values above the cap are clamped to it, since "
            "this listing reads result_json (see #392)."
        ),
    ),
) -> dict[str, Any]:
    """List jobs whose stored failures have no usable classification (viewer+).

    Read-only: identifies analyses that were never classified (or whose AI
    answer carried nothing classifiable) so they can be re-analyzed. The
    response carries ``jobs`` plus ``truncated``/``scanned``, so a caller can
    tell that the listing stopped before examining every row.
    """
    return await storage.list_incomplete_analyses(
        limit=min(limit, MAX_INCOMPLETE_LIST_LIMIT)
    )


@app.get("/results/{job_id}", response_model=None, operation_id="getJobResult")
async def get_job_result(
    request: Request,
    job_id: str,
    response: Response,
    _: None = Depends(_bind_job_id),
    fields: str | None = Query(
        default=None,
        description=(
            "Comma-separated allowlisted field paths to return (full values, "
            "never truncated). Omit for the full response. Unknown paths return "
            "400. Discover paths via GET /api/results/fields."
        ),
    ),
) -> Any:
    """Retrieve stored result by job_id, or serve SPA for browser requests.

    Optional ``fields`` query selects allowlisted paths only (no truncation).
    Unknown fields yield HTTP 400. See ``GET /api/results/fields``.
    """
    # Content negotiation: browsers requesting HTML get the SPA
    accept = request.headers.get("accept", "")
    if "text/html" in accept and "application/json" not in accept:
        result = await get_result(job_id)
        if result and result.get("status") in IN_PROGRESS_STATUSES:
            return RedirectResponse(url=f"/status/{job_id}", status_code=302)
        return _serve_spa()

    try:
        field_list = parse_fields_param(fields)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.debug(f"GET /results/{job_id}")
    result = await get_result(job_id)
    if not result:
        raise HTTPException(status_code=404, detail="Job not found")
    # Apply user classification overrides so the UI shows effective classifications
    if result.get("result"):
        await _apply_effective_classifications(job_id, result["result"])
        await _apply_failure_reviews(job_id, result["result"])
        status = result.get("status")
        if status in IN_PROGRESS_STATUSES:
            await _attach_token_usage(job_id, result["result"], detailed=False)
        elif (
            status in ("failed", "aborted")
            and result["result"].get("token_usage") is None
        ):
            await _attach_token_usage(job_id, result["result"])
    _attach_result_links(result, _extract_base_url(), job_id)
    await _attach_origin_job_info(result)
    # Count failures with no usable classification so the report can flag
    # analyses that were never actually classified (computed after overrides).
    if isinstance(result.get("result"), dict):
        result["result"]["incomplete_count"] = len(
            incomplete_failures(result["result"])
        )
    # Attach tracked-in data per failure
    result["tracked_in"] = await storage.get_tracked_in_for_job(job_id)
    # Attach job-level metadata (team, tier, version, labels) matching dashboard rows
    job_name = (
        result["result"].get("job_name")
        if isinstance(result.get("result"), dict)
        else None
    )
    result["metadata"] = (
        await storage.get_job_metadata(job_name)
        if isinstance(job_name, str) and job_name
        else None
    )
    settings = get_settings()
    result["capabilities"] = _build_capabilities(settings)
    _attach_slot_queue(result, job_id)
    if result.get("status") in IN_PROGRESS_STATUSES:
        response.status_code = 202
    if field_list is not None:
        return filter_result_fields(result, field_list)
    return result


def _attach_slot_queue(result: dict[str, Any], job_id: str) -> None:
    """Say why a job is waiting, only while it really is queued (#544).

    Computed at read time, never stored: the running count moves constantly, and a
    computed field needs no migration and cannot go stale across a restart. Queue
    membership is the discriminator, not the ``pending`` status -- that is the
    initial status of every job.
    """
    snapshot = analysis_slots.snapshot(job_id)
    if snapshot["position"] is None:
        return
    result["queue"] = {
        "position": snapshot["position"],
        "running": snapshot["running"],
        "limit": snapshot["limit"],
        "message": (
            "waiting for a free analysis slot "
            f"({snapshot['running']} running, limit {snapshot['limit']})"
        ),
    }


def _validate_test_status_filter(status: list[str] | None) -> list[str] | None:
    """Sanitize sidecar placeholders and validate test status filter values.

    Returns the sanitized list, or ``None`` when nothing remains. Raises
    HTTP 400 for invalid status values.
    """
    if not status:
        return None
    # Sidecar may leave unsubstituted "{status}" when optional tool arg omitted
    sanitized = [
        s for raw in status if (s := _sanitize_sidecar_placeholder(raw))
    ] or None
    if not sanitized:
        return None
    valid_statuses = {"passed", "skipped", "failed"}
    invalid = [s for s in sanitized if s not in valid_statuses]
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status values: {', '.join(invalid)}. "
            f"Valid values are: {', '.join(sorted(valid_statuses))}",
        )
    return sanitized


@app.get("/api/results/{job_id}/tests", operation_id="getJobTests")
async def get_job_tests(
    job_id: str,
    status: Annotated[
        list[str] | None,
        Query(
            description="Filter by test status: passed, skipped, failed (repeatable)"
        ),
    ] = None,
    child_job_name: str | None = Query(
        default=None,
        description="Filter by child job name",
    ),
    child_build_number: int | None = Query(
        default=None,
        description="Filter by child build number",
    ),
    offset: int = Query(default=0, ge=0, description="Pagination offset"),
    limit: int = Query(default=50, ge=1, le=200, description="Page size"),
) -> dict[str, Any]:
    """Get paginated test entries for a job (viewer+)."""
    status = _validate_test_status_filter(status)

    # Verify job exists
    result = await get_result(job_id)
    if not result:
        raise HTTPException(status_code=404, detail="Job not found")

    data = await storage.get_test_entries(
        job_id,
        status=status,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
        offset=offset,
        limit=limit,
    )
    return data


@app.get("/api/results/{job_id}/full", operation_id="getJobResultFull")
async def get_job_result_full(
    response: Response,
    job_id: str,
    _: None = Depends(_bind_job_id),
    status: Annotated[
        list[str] | None,
        Query(
            description="Filter the tests section by status: "
            "passed, skipped, failed (repeatable)"
        ),
    ] = None,
    child_job_name: str | None = Query(
        default=None,
        description="Filter the tests section by child job name",
    ),
    child_build_number: int | None = Query(
        default=None,
        description="Filter the tests section by child build number",
    ),
    offset: int = Query(default=0, ge=0, description="Tests section pagination offset"),
    limit: int = Query(default=50, ge=1, le=200, description="Tests section page size"),
) -> dict[str, Any]:
    """Get complete job data in one response (viewer+).

    Combines what today needs several calls into a single payload:
    job metadata, test counts, failures (flattened across child jobs,
    with effective classifications and review state joined server-side),
    a precomputed summary, a paginated ``tests`` page, comments, and
    tracked-in links.

    The ``tests`` section accepts the same filters and pagination as
    ``GET /api/results/{job_id}/tests`` and reports ``total`` so
    consumers can page through large jobs.
    """
    status = _validate_test_status_filter(status)

    result = await get_result(job_id)
    if not result:
        raise HTTPException(status_code=404, detail="Job not found")

    payload = await _build_full_result_payload(
        job_id,
        result,
        status=status,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
        offset=offset,
        limit=limit,
    )

    if result.get("status") in IN_PROGRESS_STATUSES:
        response.status_code = 202

    return payload


async def _build_full_result_payload(
    job_id: str,
    result: dict[str, Any],
    *,
    include_tests: bool = True,
    status: list[str] | None = None,
    child_job_name: str | None = None,
    child_build_number: int | None = None,
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """Shape one job into the ``/full`` payload (minus ``tests`` if asked).

    The single shared shaping path for ``GET /api/results/{job_id}/full`` and
    the batch ``GET /api/results/full``: same effective classifications, same
    failure flattening, same review resolution, same sanitising. Sanitising
    lives *here* so neither route can return an unscrubbed payload. Never
    raises 404 — the caller owns that.
    """
    result_data = result.get("result") or {}
    await _apply_effective_classifications(job_id, result_data)

    reviews = await storage.get_reviews_for_job(job_id)

    failures: list[dict[str, Any]] = []
    reviewed_count = 0
    classification_counts: Counter[str] = Counter()
    for failure, child_job, child_build in _iter_scoped_failures(result_data):
        analysis = failure.get("analysis")
        if not isinstance(analysis, dict):
            # Legacy results stored the analysis as plain text — no
            # classification/pattern to extract (raw text stays available
            # via GET /results/{job_id}).
            analysis = {}
        classification = analysis.get("classification", "")
        if classification:
            classification_counts[classification] += 1
        review_fields = _failure_review_fields(
            reviews, failure.get("test_name", ""), child_job, child_build
        )
        if review_fields["reviewed"]:
            reviewed_count += 1
        failures.append(
            {
                "test_name": failure.get("test_name", ""),
                "classification": classification,
                "pattern": analysis.get("pattern", ""),
                "error": failure.get("error", ""),
                "error_signature": failure.get("error_signature", ""),
                "child_job_name": child_job,
                "child_build_number": child_build,
                **review_fields,
            }
        )

    tests = None
    if include_tests:
        tests = await storage.get_test_entries(
            job_id,
            status=status,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
            offset=offset,
            limit=limit,
        )
    comments = await storage.get_comments_for_job(job_id)
    tracked_in = await storage.get_tracked_in_for_job(job_id)

    payload: dict[str, Any] = {
        "job": {
            "job_id": result.get("job_id", job_id),
            "job_name": result_data.get("job_name", ""),
            "build_number": resolve_display_build_id(result_data),
            "status": result.get("status", ""),
            "analysis_state": result_data.get("analysis_state", "analyzed"),
            "created_at": result.get("created_at", ""),
        },
        "counts": {
            "passed": result_data.get("passed_count", 0),
            "skipped": result_data.get("skipped_count", 0),
            "failed": result_data.get("failed_count", 0),
        },
        "failures": failures,
        "summary": {
            "total_failures": len(failures),
            "reviewed_count": reviewed_count,
            "classifications": dict(classification_counts),
        },
        "tests": tests,
        "comments": comments,
        "tracked_in": tracked_in,
    }
    # Same key order as before the batch existed: the single-job response stays
    # byte-identical, and a batch item simply never carries the key.
    if not include_tests:
        del payload["tests"]
    # Scrubbed in the shared builder, not per route: a batch item and a
    # single-job response cannot diverge on redaction.
    return strip_sensitive_from_response(payload)


MAX_BATCH_JOB_IDS = 50
# Deliberately its own name, not storage.MAX_SUBMITTED_BY_LENGTH: a job id is a
# different concept, and binding the wire bound to the username limit would widen
# this contract silently the day that limit changes. Equal value by convention.
MAX_JOB_ID_CHARS = 64


def _normalize_job_ids(values: list[str] | None) -> list[str]:
    """Normalise batch ``job_ids``; 400 on blank, on either bound, else dedupe.

    A blank value is rejected, never dropped: dropping it would answer for
    fewer ids than the caller named with no signal, and would let a blank pad a
    51-value request under the cap. The id count is checked **before** dedupe:
    the bound exists to bound the request, so repeating one id 51 times is still
    a rejection. Order is preserved for the parent route's logging.
    """
    trimmed = [value.strip() for value in values or []]
    if not trimmed:
        raise HTTPException(
            status_code=400, detail="job_ids is required: name at least one id"
        )
    if any(not value for value in trimmed):
        raise HTTPException(status_code=400, detail="job_ids must not be blank")
    if len(trimmed) > MAX_BATCH_JOB_IDS:
        raise HTTPException(
            status_code=400,
            detail=(f"Too many job_ids ({len(trimmed)}, max {MAX_BATCH_JOB_IDS})"),
        )
    too_long = [value for value in trimmed if len(value) > MAX_JOB_ID_CHARS]
    if too_long:
        raise HTTPException(
            status_code=400,
            detail=(
                f"job_ids value too long ({len(too_long[0])} chars, "
                f"max {MAX_JOB_ID_CHARS})"
            ),
        )
    return list(dict.fromkeys(trimmed))


@app.get("/api/results/full", operation_id="getJobResultsFull")
async def get_job_results_full(
    job_ids: Annotated[
        list[str] | None,
        Query(description="Repeatable job id (1-50 ids, 64 chars each)"),
    ] = None,
) -> dict[str, Any]:
    """Get the ``/full`` summary for up to 50 jobs in one response (viewer+).

    Each item is the ``GET /api/results/{job_id}/full`` payload minus the
    ``tests`` section; page a job's tests via ``GET /api/results/{job_id}/tests``.
    Unknown ids land in ``missing`` and the call still answers 200 — a batch is
    never failed by one absent id. An in-progress job is likewise a 200: its
    ``job.status``/``job.analysis_state`` say it is unfinished.

    ``forbidden`` is always empty today because there is no per-id read rule:
    any authenticated user may read any job (see ``get_job_result_full``).
    """
    local_ids = _normalize_job_ids(job_ids)
    logger.debug(f"GET /api/results/full: requested={len(local_ids)}")

    jobs: list[dict[str, Any]] = []
    missing: list[str] = []
    for job_id in local_ids:
        result = await get_result(job_id)
        if not result:
            missing.append(job_id)
            continue
        jobs.append(
            await _build_full_result_payload(job_id, result, include_tests=False)
        )

    logger.debug(f"GET /api/results/full: found={len(jobs)}, missing={len(missing)}")
    # shortcut: always [] — start populating it the day a per-id read rule lands
    return {"jobs": jobs, "missing": missing, "forbidden": []}


@app.get("/api/failures/{failure_uuid}", operation_id="getFailureByUuid")
async def get_failure_by_uuid(failure_uuid: str) -> dict[str, Any]:
    """Look up a single failure analysis by its UUID.

    Searches across all stored jobs for a failure with the given UUID.
    Returns the failure details plus the parent job_id.
    """
    result = await storage.find_failure_by_uuid(failure_uuid)
    if not result:
        raise HTTPException(status_code=404, detail=f"Failure {failure_uuid} not found")
    return result


async def _mark_failure_reanalysis_not_started(
    job_id: str, failure_uuid: str, reason: str
) -> None:
    """End a failure-level re-analysis that never reached the AI, visibly.

    The request marks the failure ``running`` before spawning, which renders a
    spinner with the retry disabled, and nothing resets it at boot -- so a wait
    that ends before admission has to write the outcome itself. Best-effort: this
    runs from a cancellation or a shutdown path.
    """

    def _patch(result_data: dict[str, Any]) -> None:
        failure = _find_failure_by_uuid_in_result(result_data, failure_uuid)
        if failure:
            failure["reanalysis_status"] = "failed"
            failure["reanalysis_error"] = reason

    try:
        await patch_result_json(job_id, _patch)
    except Exception:
        logger.warning(
            "Could not record that the re-analysis of failure %s in job %s never "
            "started (%s)",
            failure_uuid,
            job_id,
            reason,
            exc_info=True,
        )


async def _reanalyze_failure_background(
    job_id: str,
    failure_uuid: str,
    failure_dict: dict[str, Any],
    ai_provider: str,
    ai_model: str,
    ai_call_timeout: int | None,
    raw_prompt: str,
    peer_ai_configs: list[Any] | None,
    peer_analysis_max_rounds: int,
    tests_repo_url: str,
    tests_repo_ref: str,
    tests_repo_token: str,
    additional_repos_list: list[Any] | None,
    username: str,
    max_concurrent_ai_calls: int,
    analysis_type: str = "",
    source_params: dict[str, Any] | None = None,
    settings: Settings | None = None,
    child_job_name: str = "",
    child_build_number: int = 0,
    *,
    user_id: int | None = None,
    is_admin: bool = False,
) -> None:
    """Background task: re-analyze a single failure in-place."""
    job_id_var.set(job_id)
    ai_username.set(username)
    ai_user_id.set(user_id)
    auth_header = ""
    repo_manager: RepositoryManager | None = None
    repo_path: Path | None = None
    source: CISource | None = None
    slot_key = f"{job_id}/{failure_uuid}"

    try:
        # Inside the try, so the finally below covers every exit after admission --
        # a cancellation here would otherwise keep the slot for the life of the
        # process and permanently shrink the cap.
        try:
            await analysis_slots.acquire(slot_key)
        except BaseException:
            # Never admitted: the request already marked this failure 'running', and
            # no pass resumes a failure-level re-analysis, so end it visibly instead
            # of leaving a spinner with a disabled retry.
            await _mark_failure_reanalysis_not_started(
                job_id, failure_uuid, "interrupted while queued"
            )
            raise

        # Admission can come after the parent was aborted: abort_analysis cancels
        # only the job's own task, never this one, and the success patch below is
        # not terminal-guarded -- so this would spend an AI call to rewrite an
        # aborted job's report.
        current = await get_result(job_id)
        if current is None or current.get("status") == "aborted":
            await _mark_failure_reanalysis_not_started(
                job_id,
                failure_uuid,
                "the job was aborted while this re-analysis waited",
            )
            return

        auth_header = await _create_ai_auth_header(username, is_ai_session=True)

        # Clone repos if configured (no artifact linking here — done after refetch)
        repo_manager = RepositoryManager()
        cloned_repos: dict[str, Path] = {}
        repo_path = repo_manager.create_workspace()

        target = (
            tests_repo_target(
                str(tests_repo_url),
                tests_repo_ref,
                additional_repos_list or [],
                depth=get_settings().analysis_clone_depth,
            )
            if tests_repo_url
            else None
        )
        if target is not None:

            async def _tests_repo_started(repo: RepoTarget) -> None:
                await safe_update_clone_progress(
                    job_id,
                    repo.name,
                    True,
                    reanalysis=True,
                    operation_id=f"{failure_uuid}:tests",
                    url=str(repo.url),
                    ref=repo.ref,
                )

            async def _tests_repo_finished(
                repo: RepoTarget, state: str, error: BaseException | None
            ) -> None:
                await safe_update_clone_progress(
                    job_id,
                    repo.name,
                    False,
                    state=state,
                    reanalysis=True,
                    operation_id=f"{failure_uuid}:tests",
                    reason=clone_failure_reason(error) if error is not None else "",
                )

            outcome = await prepare_workspace_repos(
                repo_manager,
                repo_path,
                [target],
                # The tests-repo token may be the deployment's own setting: it
                # rides to whatever host the tests repo names, deliberately.
                credential=tests_repo_token,
                cancellation="propagate",
                admit=False,
                on_repo_start=_tests_repo_started,
                on_repo_end=_tests_repo_finished,
            )
            # No raise_first_unexpected: re-analysis warns for every exception
            # and carries on to its AI step with the repository missing.
            cloned_repos.update(outcome.cloned)
        tests_cloned_path = (
            next(iter(cloned_repos.values()), None) if cloned_repos else None
        )
        # Non-empty parent/override values act as request-tier (win over settings.json).
        # Unset fields stay off the shim so settings.json can fill gaps.
        shim_data: dict[str, Any] = {}
        if ai_provider:
            shim_data["ai_provider"] = ai_provider
        if ai_model:
            shim_data["ai_model"] = ai_model
        if ai_call_timeout is not None:
            shim_data["ai_call_timeout"] = ai_call_timeout
        if peer_ai_configs is not None:
            shim_data["peer_ai_configs"] = peer_ai_configs
        # Stored/override concurrency + peer rounds are request-tier
        shim_data["peer_analysis_max_rounds"] = peer_analysis_max_rounds
        shim_data["max_concurrent_ai_calls"] = max_concurrent_ai_calls
        # Preserve [] (explicit disable) vs None (unset / inherit settings.json)
        if additional_repos_list is not None:
            shim_data["additional_repos"] = additional_repos_list
        shim = BaseAnalysisRequest.model_validate(
            shim_data, context={"stored_replay": True}
        )
        try:
            effective = await resolve_repo_analysis_settings(
                job_id,
                tests_cloned_path,
                shim,
                get_settings(),
                ai_provider=ai_provider,
                ai_model=ai_model,
                peer_ai_configs=peer_ai_configs,
                additional_repos=additional_repos_list,
            )
            ai_provider = effective.ai_provider
            ai_model = effective.ai_model
            peer_ai_configs = effective.peer_ai_configs
            additional_repos_list = effective.additional_repos
            # Request-tier values win; effective mirrors shim for these fields
            peer_analysis_max_rounds = effective.settings.peer_analysis_max_rounds
            if ai_call_timeout is None:
                ai_call_timeout = effective.settings.ai_call_timeout
            max_concurrent_ai_calls = effective.settings.max_concurrent_ai_calls
            tests_dir_name = (
                tests_cloned_path.name if tests_cloned_path is not None else None
            )
            assert_no_tests_repo_name_collision(tests_dir_name, additional_repos_list)
        except RootcozSettingsError as exc:
            logger.error(
                "Invalid .rootcoz/settings.json during failure re-analysis "
                "(details redacted)"
            )
            fail_data = {"error": str(exc)}
            await _preserve_request_params(job_id, fail_data)
            await update_status(job_id, "failed", fail_data)
            return

        if not ai_provider or not ai_model:
            fail_data = {
                "error": _ai_not_configured_message(
                    None, "AI provider/model", is_admin=is_admin
                ),
            }
            await _preserve_request_params(job_id, fail_data)
            await update_status(job_id, "failed", fail_data)
            return

        if additional_repos_list:
            additional_repos_cloned, repo_path = await clone_additional_repos(
                repo_manager,
                additional_repos_list,
                repo_path,
                job_id=job_id,
                reanalysis=True,
                operation_id=failure_uuid,
            )
            cloned_repos.update(additional_repos_cloned)

        # Copy .rootcoz/{agents,skills,extensions}/ to workspace .pi/
        if cloned_repos:
            copy_rootcoz_pi_resources(cloned_repos, repo_path)

        # Re-download console output and artifacts from the original CI source
        console_context = ""
        artifacts_context = ""
        if source_params and analysis_type and settings:
            try:
                source = source_chat_workspace.reconstruct_source(
                    analysis_type,
                    source_params,
                    settings,
                    child_job_name=child_job_name,
                    child_build_number=child_build_number,
                )
                if source is None:
                    logger.warning(
                        "Could not reconstruct %s source; "
                        "proceeding without console/artifacts",
                        analysis_type,
                    )
                else:
                    ctx = await source.refetch_context()
                    console_context = ctx.console_context
                    artifacts_context = link_refetched_artifacts(
                        repo_path,
                        ctx.extract_path,
                        ctx.artifacts_context,
                        job_id,
                    )
                    for warning in ctx.warnings:
                        logger.warning(
                            "Refetch warning for job %s: %s", job_id, warning
                        )
            except Exception:
                logger.warning(
                    "Failed to refetch source context for reanalysis; "
                    "proceeding without console/artifacts",
                    exc_info=True,
                )

        if source is not None and repo_path:
            try:
                github_token = (
                    settings.github_token.get_secret_value()
                    if settings and settings.github_token
                    else ""
                )
                raw_prompt = await apply_source_workspace_files(
                    source,
                    repo_path,
                    raw_prompt,
                    job_id,
                    github_token=github_token,
                )
            except Exception:
                logger.warning(
                    "Failed to prepare workspace files for reanalysis",
                    exc_info=True,
                )

        # Build a FailedTest from the failure dict
        _ft_kwargs: dict[str, Any] = {
            "test_name": failure_dict.get("test_name", ""),
            "error_message": failure_dict.get("error", ""),
        }
        if "stack_trace" in failure_dict:
            _ft_kwargs["stack_trace"] = failure_dict["stack_trace"]
        if "duration" in failure_dict:
            _ft_kwargs["duration"] = failure_dict["duration"]
        if "status" in failure_dict:
            _ft_kwargs["status"] = failure_dict["status"]
        test_failure = FailedTest(**_ft_kwargs)

        server_url = _build_internal_server_url()

        # Scope only this attempt's AI calls, not clone/refetch or result writes.
        with (
            reanalysis_usage_scope(failure_uuid) as usage_attempt,
            child_usage_scope(child_job_name, child_build_number)
            if child_job_name
            else contextlib.nullcontext(),
        ):
            analyses = await analyze_failure_group(
                failures=[test_failure],
                console_context=console_context,
                repo_path=repo_path,
                ai_provider=ai_provider,
                ai_model=ai_model,
                ai_call_timeout=ai_call_timeout,
                custom_prompt=raw_prompt,
                artifacts_context=artifacts_context,
                server_url=server_url,
                job_id=job_id,
                peer_ai_configs=peer_ai_configs,
                peer_analysis_max_rounds=peer_analysis_max_rounds,
                additional_repos=cloned_repos or None,
                max_concurrent_ai_calls=max_concurrent_ai_calls,
                auth_header=auth_header,
            )

        if not analyses:
            raise RuntimeError("analyze_failure_group returned no results")

        new_analysis = analyses[0]
        # get_result attaches the original card's usage without changing storage.
        current = await get_result(job_id, strip_sensitive=False)
        previous_usage = None
        if current and current.get("result"):
            previous = _find_failure_by_uuid_in_result(current["result"], failure_uuid)
            if previous:
                previous_usage = previous.get("token_usage")
        if previous_usage is None:
            logger.info(
                "Previous analysis usage unavailable for failure %s in job %s",
                failure_uuid,
                job_id,
            )

        # Patch the failure in the parent job result on success
        def _patch_success(result_data: dict[str, Any]) -> None:
            failure = _find_failure_by_uuid_in_result(result_data, failure_uuid)
            if not failure:
                logger.error(
                    "Failure %s not found in result during success patch", failure_uuid
                )
                return
            # Save previous analysis
            if "analysis" in failure:
                prev_entry = copy.deepcopy(failure)
                # Remove nested previous_analyses to avoid recursion
                prev_entry.pop("previous_analyses", None)
                prev_entry.pop("previous_analysis", None)
                # Strip transient re-analysis fields from archived entry
                prev_entry.pop("reanalysis_status", None)
                prev_entry.pop("reanalyzed_with", None)
                prev_entry.pop("reanalysis_error", None)
                # Raw stored snapshots can contain legacy mixed primary totals.
                # Only archive usage recalculated from attributable call rows.
                prev_entry.pop("token_usage", None)
                if previous_usage is not None:
                    prev_entry["token_usage"] = previous_usage
                # Keep the previous attempt ID for archived usage, if any.
                # Tag: this analysis was superseded by a re-analysis using the new provider/model
                prev_entry["_superseded_by"] = {
                    "ai_provider": ai_provider,
                    "ai_model": ai_model,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
                if "previous_analyses" not in failure:
                    # Migrate: if old single previous_analysis exists, start the list with it
                    failure["previous_analyses"] = []
                    if "previous_analysis" in failure:
                        failure["previous_analyses"].append(
                            failure.pop("previous_analysis")
                        )
                # Prepend current analysis (most recent previous first)
                failure["previous_analyses"].insert(0, prev_entry)
                # Clean up old field if still present
                failure.pop("previous_analysis", None)
            # Replace with new analysis
            new_data = new_analysis.model_dump(mode="json")
            failure["analysis"] = new_data.get("analysis")
            failure["usage_attempt"] = usage_attempt
            # The persisted usage summary belongs to the previous analysis.
            failure.pop("token_usage", None)
            if new_data.get("peer_debate"):
                failure["peer_debate"] = new_data["peer_debate"]
            else:
                failure.pop("peer_debate", None)
            # Remove running status and any previous error
            failure.pop("reanalysis_status", None)
            failure.pop("reanalysis_error", None)
            # The reason tracks the new analysis: a pass that still has no
            # classification carries its own explanation, a classified row none.
            if new_data.get("analysis_error"):
                failure["analysis_error"] = new_data["analysis_error"]
            else:
                failure.pop("analysis_error", None)

        await patch_result_json(job_id, _patch_success)
        logger.info(
            "Failure %s re-analysis completed successfully in job %s",
            failure_uuid,
            job_id,
        )

    except Exception as exc:
        # Only a narration-only answer (AnalysisIncompleteError) is our own
        # diagnosis. Any other failure is a crash whose text may echo a
        # credential, so it keeps the generic message.
        model_reason = incomplete_reason(exc)
        error_msg = (
            model_reason
            or "Re-analysis failed unexpectedly. Check server logs for details."
        )
        logger.exception(
            "Failure %s re-analysis failed in job %s: %s",
            failure_uuid,
            job_id,
            type(exc).__name__,
        )

        # Patch failure status to "failed" with error message
        def _patch_error(result_data: dict[str, Any]) -> None:
            failure = _find_failure_by_uuid_in_result(result_data, failure_uuid)
            if failure:
                failure["reanalysis_status"] = "failed"
                failure["reanalysis_error"] = error_msg
                # analysis_error explains a *missing* analysis, and only the
                # error type may write it: the report reads its presence as "the
                # model answered without a classification"
                # (frontend countProviderFailures), so a crash must not land
                # there. A classified row keeps the analysis it already had.
                analysis = failure.get("analysis")
                if model_reason and not (
                    analysis.get("classification") if isinstance(analysis, dict) else ""
                ):
                    failure["analysis_error"] = model_reason

        try:
            await patch_result_json(job_id, _patch_error)
        except Exception:
            logger.exception(
                "Failed to patch error status for failure %s",
                failure_uuid,
            )

    finally:
        # Held through the reap, released in a nested finally: one acquire, exactly
        # one release, on every path -- including a raise or a cancellation in the
        # reap itself.
        try:
            notify_job_status_changed(job_id)
            await _reap_analysis_workspace(
                job_id=job_id,
                auth_header=auth_header,
                source=source,
                repo_manager=repo_manager,
                repo_path=repo_path,
            )
        finally:
            analysis_slots.release(slot_key)


@app.post(
    "/api/failures/{failure_uuid}/re-analyze",
    status_code=202,
    operation_id="reAnalyzeFailure",
)
async def re_analyze_failure(
    failure_uuid: str,
    request: Request,
) -> dict[str, Any]:
    """Re-analyze a single failure in-place within its parent job.

    Patches the failure directly in the parent job's stored result instead
    of creating a new job.  Accepts an optional JSON body with settings
    overrides; defaults come from the parent job's request_params.
    """
    _check_allow_list(request)
    _require_operator(request)
    parent_job_id = ""
    # Held from before the payload patch (the earlier write) until the background
    # task exists, so results retention cannot delete a job mid-re-analysis.
    reanalysis_reservation: asyncio.Task[Any] | None = None

    try:
        # Parse optional body
        body_data: dict[str, Any] = {}
        raw_body = await request.body()
        if raw_body:
            try:
                body_data = await request.json()
            except Exception as exc:
                raise HTTPException(
                    status_code=400, detail=f"Invalid JSON body: {exc}"
                ) from exc
            if not isinstance(body_data, dict):
                raise HTTPException(
                    status_code=400, detail="Request body must be a JSON object"
                )
        try:
            overrides = ReAnalyzeFailureRequest(**body_data)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=_replay_shortfall(exc)) from exc

        # Find the failure across all stored results
        match = await storage.find_failure_by_uuid(failure_uuid)
        if not match:
            raise HTTPException(
                status_code=404, detail=f"Failure {failure_uuid} not found"
            )

        parent_job_id = match["job_id"]
        failure_dict = match["failure"]

        # Load the parent job to get AI config
        stored = await get_result(parent_job_id, strip_sensitive=False)
        if not stored or not stored.get("result"):
            raise HTTPException(
                status_code=404, detail=f"Parent job {parent_job_id} not found"
            )

        result_data = stored["result"]
        params = result_data.get("request_params", {})

        if not params:
            raise HTTPException(
                status_code=400,
                detail="Original analysis has no stored request_params; cannot re-analyze",
            )

        # Decrypt parent settings
        try:
            decrypted_params = decrypt_sensitive_fields(dict(params))
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Failed to decrypt stored params: {exc}",
            ) from exc

        _validate_decrypted_sensitive_fields(decrypted_params)

        # Resolve settings: parent defaults + overrides from request body
        ai_provider = decrypted_params.get("ai_provider", "")
        ai_model = decrypted_params.get("ai_model", "")
        if overrides.ai_provider is not None:
            ai_provider = overrides.ai_provider
        if overrides.ai_model is not None:
            ai_model = overrides.ai_model

        ai_call_timeout = decrypted_params.get("ai_call_timeout")
        if overrides.ai_call_timeout is not None:
            ai_call_timeout = overrides.ai_call_timeout

        raw_prompt = decrypted_params.get("raw_prompt", "")
        if overrides.raw_prompt is not None:
            raw_prompt = overrides.raw_prompt

        peer_ai_configs = decrypted_params.get("peer_ai_configs")
        if overrides.peer_ai_configs is not None:
            peer_ai_configs = overrides.peer_ai_configs

        peer_analysis_max_rounds = decrypted_params.get("peer_analysis_max_rounds", 3)
        if overrides.peer_analysis_max_rounds is not None:
            peer_analysis_max_rounds = overrides.peer_analysis_max_rounds

        # A stored malformed URL degrades to "no repo" (one warning); the
        # override is already validated at the boundary, so it cannot raise.
        tests_repo_url, suffix_ref = safe_parse_repo_ref(
            str(decrypted_params.get("tests_repo_url") or "")
        )
        tests_repo_ref = decrypted_params.get("tests_repo_ref", "") or suffix_ref
        tests_repo_token = decrypted_params.get("tests_repo_token", "")
        if overrides.tests_repo_url is not None:
            tests_repo_url, tests_repo_ref = parse_repo_ref(overrides.tests_repo_url)

        # Defer AI validation when a tests repo can supply .rootcoz/settings.json
        # (same as submit-time deferred AI). Background applies settings.json after clone.
        settings = get_settings()
        token = ai_username.set(auth_principal.get_principal(request).username)
        try:
            ai_provider, ai_model = await _resolve_ai_config_allow_defer(
                BaseAnalysisRequest.model_validate(
                    {
                        "ai_provider": ai_provider or None,
                        "ai_model": ai_model or None,
                        "tests_repo_url": tests_repo_url or None,
                    },
                    context={"stored_replay": True},
                ),
                settings,
                request=request,
            )
            for peer in peer_ai_configs or []:
                await _validate_catalog_pair(*_peer_catalog_pair(peer))
        finally:
            ai_username.reset(token)

        if "additional_repos" not in decrypted_params:
            additional_repos_list: list[AdditionalRepo] | None = None
        else:
            additional_repos_list_raw = decrypted_params.get("additional_repos")
            if additional_repos_list_raw is None:
                additional_repos_list = None
            else:
                additional_repos_list = coerce_stored_additional_repos(
                    additional_repos_list_raw
                )
        if overrides.additional_repos is not None:
            additional_repos_list = list(overrides.additional_repos)

        max_concurrent_ai_calls = decrypted_params.get("max_concurrent_ai_calls", 3)

        # Immediately patch the failure as "running"
        already_running = False
        marked = False

        def _patch_running(result_data: dict[str, Any]) -> None:
            nonlocal already_running, marked
            # Both verdicts come from the payload this attempt writes, so they are
            # reset per attempt: ``patch_result_json`` re-runs this callback on a
            # fresh payload after a lost race, and a flag left over from an earlier
            # attempt would answer for a payload it no longer describes (409 with
            # no worker, or 202 for work that was never recorded).
            already_running = False
            marked = False
            # A failure the stored result no longer holds is not marked, and
            # answering 202 for it would start work whose state was never recorded.
            failure = _find_failure_by_uuid_in_result(result_data, failure_uuid)
            if failure:
                marked = True
                if failure.get("reanalysis_status") == "running":
                    already_running = True
                    return
                failure["reanalysis_status"] = "running"
                failure["reanalyzed_with"] = {
                    "ai_provider": ai_provider,
                    "ai_model": ai_model,
                }

        # Registered before the payload patch — the patch is the earlier write,
        # and it is what makes the job look "done" with a paid re-analysis in
        # flight. The response's task is the reservation token.
        reanalysis_reservation = asyncio.current_task()
        if reanalysis_reservation is not None:
            _failure_reanalysis_jobs.setdefault(parent_job_id, set()).add(
                reanalysis_reservation
            )
        await patch_result_json(parent_job_id, _patch_running)

        if not marked:
            # The failure this request found was removed from the result before
            # the patch landed (a concurrent rewrite), so there is nothing left to
            # re-analyze.
            raise HTTPException(
                status_code=404,
                detail=f"Failure {failure_uuid} no longer exists in {parent_job_id}",
            )

        if already_running:
            # Nothing was written for this attempt, so refusing here costs no work.
            raise HTTPException(
                status_code=409,
                detail=f"Failure {failure_uuid} is already being re-analyzed",
            )
    except HTTPException as exc:
        # One row per attempt: a re-analyze that stopped at a guard (unknown
        # failure, unreadable params, already running) still says who tried.
        # The row names the same target as the success row — the parent job —
        # so a filter by job shows both; the failure uuid goes in the details.
        #
        # The release is in ``finally``: a cancellation during that audit write
        # would otherwise skip it and protect the job from retention for the
        # rest of the process. Releasing is idempotent.
        try:
            await _record_refused_attempt(
                action="analysis.rerun",
                request=request,
                message=(
                    f"User '{auth_principal.get_principal(request).username}' re-ran the analysis of"
                    f" failure {failure_uuid}"
                ),
                target_type="job",
                target_id=parent_job_id,
                exc=exc,
                details={"trigger": "failure", "failure_uuid": failure_uuid},
            )
        finally:
            _release_failure_reanalysis(parent_job_id, reanalysis_reservation)
        raise
    except BaseException:
        # Any other way out of the patch (a database error, a cancelled request)
        # would leave this job in the registry, and so protected from retention,
        # for the rest of the process. Releasing is idempotent.
        _release_failure_reanalysis(parent_job_id, reanalysis_reservation)
        raise
    notify_job_status_changed(parent_job_id)

    # Start background task. Only the handoff clears the reservation, so any
    # failure here releases it rather than leaving the job protected from
    # retention for the rest of the process.
    try:
        task = _spawn_background(
            _reanalyze_failure_background(
                job_id=parent_job_id,
                failure_uuid=failure_uuid,
                failure_dict=failure_dict,
                ai_provider=ai_provider,
                ai_model=ai_model,
                ai_call_timeout=ai_call_timeout,
                raw_prompt=raw_prompt,
                peer_ai_configs=peer_ai_configs,
                peer_analysis_max_rounds=peer_analysis_max_rounds,
                tests_repo_url=tests_repo_url,
                tests_repo_ref=tests_repo_ref,
                tests_repo_token=tests_repo_token,
                additional_repos_list=additional_repos_list,
                username=auth_principal.get_principal(request).username,
                max_concurrent_ai_calls=max_concurrent_ai_calls,
                analysis_type=decrypted_params.get("analysis_type", "jenkins"),
                source_params={
                    **decrypted_params,
                },
                settings=get_settings(),
                child_job_name=match.get("child_job_name", ""),
                child_build_number=match.get("child_build_number", 0),
                user_id=ai_user_id.get(),
                is_admin=bool(auth_principal.get_principal(request).is_admin),
            )
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        _track_failure_reanalysis(parent_job_id, task, reanalysis_reservation)
    except BaseException:
        _release_failure_reanalysis(parent_job_id, reanalysis_reservation)
        raise

    await _audit_analysis_rerun(
        request=request,
        job_id=parent_job_id,
        result_data=result_data,
        provider=ai_provider,
        model=ai_model,
        outcome="success",
        trigger="failure",
        failure_uuid=failure_uuid,
        test_name=str(failure_dict.get("test_name") or ""),
    )
    return {
        "status": "accepted",
        "job_id": parent_job_id,
        "failure_uuid": failure_uuid,
    }


def _find_test_in_children(
    children: list[dict[str, Any]],
    test_name: str,
    child_job_name: str,
    child_build_number: int = 0,
) -> bool:
    """Recursively search child job analyses for a test."""
    for child in children:
        if _child_matches(child, child_job_name, child_build_number):
            for f in child.get("failures", []):
                if f.get("test_name") == test_name:
                    return True
        if _find_test_in_children(
            child.get("failed_children", []),
            test_name,
            child_job_name,
            child_build_number,
        ):
            return True
    return False


async def _validate_test_name_in_result(
    job_id: str, test_name: str, child_job_name: str = "", child_build_number: int = 0
) -> None:
    """Validate that a test_name exists in the stored result.

    Also checks job status before looking for the test -- if the job is still
    pending/running or has failed, the caller gets a clear status-based error
    instead of a misleading "Test not found".
    """
    echo_test_name = _echo_safe_text(test_name)
    echo_child_job_name = _echo_safe_text(child_job_name)
    logger.debug(
        f"_validate_test_name_in_result: job_id={job_id}, test_name={echo_test_name}, child_job_name={echo_child_job_name}"
    )
    stored = await storage.get_result(job_id)
    if not stored:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

    status = stored.get("status", "unknown")
    if status in IN_PROGRESS_STATUSES:
        raise HTTPException(status_code=202, detail=f"Job {job_id} is still pending")
    if status == "failed":
        raise HTTPException(status_code=409, detail=f"Job {job_id} failed")

    result_data = stored.get("result") or {}

    if child_job_name:
        if _find_test_in_children(
            result_data.get("child_job_analyses", []),
            test_name,
            child_job_name,
            child_build_number,
        ):
            return
        raise HTTPException(
            status_code=400,
            detail=(
                f"Test '{echo_test_name}' not found in child job "
                f"'{echo_child_job_name}' of job {job_id}"
            ),
        )
    else:
        for f in result_data.get("failures", []):
            if f.get("test_name") == test_name:
                return
        raise HTTPException(
            status_code=400,
            detail=f"Test '{echo_test_name}' not found in job {job_id}",
        )


def _failure_review_fields(
    reviews: dict[str, dict[str, Any]],
    test_name: str,
    child_job_name: str = "",
    child_build_number: int = 0,
) -> dict[str, Any]:
    """The review projection every failure payload carries (#566).

    ``reviewed_at`` is the immutable first-review anchor: ``NULL`` while the
    failure is unreviewed (or was recorded before the anchor existed).
    """
    entry = resolve_failure_review(
        reviews, test_name, child_job_name, child_build_number
    )
    return {
        "reviewed": entry is not None,
        "reviewed_by": _sanitize_control_chars(entry["username"]) if entry else "",
        "reviewed_at": entry.get("reviewed_at") if entry else None,
    }


async def _apply_failure_reviews(job_id: str, result_data: dict[str, Any]) -> None:
    """Attach the review projection to every failure in the result tree.

    Read-only, and skipped entirely when the result has no failures.
    """
    scoped = list(_iter_scoped_failures(result_data))
    if not scoped:
        return
    reviews = await storage.get_reviews_for_job(job_id)
    for failure, child_job, child_build in scoped:
        failure.update(
            _failure_review_fields(
                reviews, failure.get("test_name", ""), child_job, child_build
            )
        )


def _child_matches(child: dict[str, Any], job_name: str, build_number: int = 0) -> bool:
    """Return True if *child* matches the given job name and optional build number.

    When ``build_number`` is 0 the match is by name only (wildcard).
    """
    return child.get("job_name") == job_name and (
        build_number == 0 or child.get("build_number") == build_number
    )


def _find_failure_in_children(
    children: list[dict[str, Any]],
    test_name: str,
    child_job_name: str,
    child_build_number: int = 0,
) -> dict[str, Any] | None:
    """Recursively find a failure dict in child job analyses."""
    for child in children:
        if _child_matches(child, child_job_name, child_build_number):
            for f in child.get("failures", []):
                if f.get("test_name") == test_name:
                    return f
        result = _find_failure_in_children(
            child.get("failed_children", []),
            test_name,
            child_job_name,
            child_build_number,
        )
        if result is not None:
            return result
    return None


def _find_failure_in_result(
    result_data: dict[str, Any],
    test_name: str,
    child_job_name: str = "",
    child_build_number: int = 0,
) -> dict[str, Any] | None:
    """Find a specific failure dict in the stored result data."""
    if child_job_name:
        return _find_failure_in_children(
            result_data.get("child_job_analyses", []),
            test_name,
            child_job_name,
            child_build_number,
        )
    for f in result_data.get("failures", []):
        if f.get("test_name") == test_name:
            return f
    return None


def _find_failure_by_uuid_in_child(
    child: dict[str, Any], failure_uuid: str
) -> dict[str, Any] | None:
    """Recursively search a child job dict for a failure by UUID."""
    for f in child.get("failures", []):
        if f.get("id") == failure_uuid:
            return f
    for nested in child.get("failed_children", []):
        found = _find_failure_by_uuid_in_child(nested, failure_uuid)
        if found:
            return found
    return None


def _find_failure_by_uuid_in_result(
    result_data: dict[str, Any], failure_uuid: str
) -> dict[str, Any] | None:
    """Find a failure dict by UUID in the result data (top-level + children)."""
    for f in result_data.get("failures", []):
        if f.get("id") == failure_uuid:
            return f
    for child in result_data.get("child_job_analyses", []):
        found = _find_failure_by_uuid_in_child(child, failure_uuid)
        if found:
            return found
    return None


def _find_child_job_in_children(
    children: list[dict[str, Any]],
    child_job_name: str,
    child_build_number: int = 0,
) -> dict[str, Any] | None:
    """Recursively find a child job dict by name and optional build number.

    Uses the same wildcard semantics as ``_find_failure_in_children``:
    ``child_build_number == 0`` matches by name only.
    """
    for child in children:
        if _child_matches(child, child_job_name, child_build_number):
            return child
        found = _find_child_job_in_children(
            child.get("failed_children", []),
            child_job_name,
            child_build_number,
        )
        if found:
            return found
    return None


def _find_child_job_in_result(
    result_data: dict[str, Any],
    child_job_name: str,
    child_build_number: int = 0,
) -> dict[str, Any] | None:
    """Find a child job dict in the stored result data."""
    return _find_child_job_in_children(
        result_data.get("child_job_analyses", []),
        child_job_name,
        child_build_number,
    )


def _resolve_push_scope(
    result_data: dict[str, Any],
    child_job_name: str | None,
    child_build_number: int | None,
) -> tuple[dict[str, Any], str, int]:
    """Subtree a push covers, plus the review identity of its own failures.

    Shared by the export context and the unreviewed-failure gate: a push is
    reviewed against exactly the failures it is about to export, so a fully
    reviewed child can be pushed while a sibling or the parent still has
    unreviewed work.

    Args:
        result_data: Stored result dict.
        child_job_name: Child job name, or ``None`` for the whole job.
        child_build_number: Child build number (required with a child name).

    Returns:
        ``(subtree, scope_job_name, scope_build_number)`` — the identity is
        ``""/0`` for a whole-job push.

    Raises:
        ValueError: Invalid child job parameters, or no such child.
    """
    if child_job_name is None:
        if child_build_number is not None:
            raise ValueError("child_build_number requires child_job_name to be set")
        return result_data, "", 0
    if child_build_number is None or child_build_number == 0:
        raise ValueError(
            "child_build_number is required when child_job_name is provided"
        )
    child = _find_child_job_in_children(
        result_data.get("child_job_analyses", []),
        child_job_name,
        child_build_number,
    )
    if not child:
        raise ValueError(
            f"Child job '{child_job_name}' #{child_build_number} not found"
        )
    return child, child_job_name, child_build_number


async def _get_failure_signatures(
    job_id: str,
    test_name: str,
    child_job_name: str = "",
    child_build_number: int = 0,
) -> tuple[str, str]:
    """Return the stored ``(error_signature, error_signature_v2)`` pair for a test.

    Both are written together on new failures (see rootcoz.storage's signature
    notes); a failure stored before the v2 rules existed returns an empty v2.
    """
    stored = await storage.get_result(job_id)
    if not stored or not stored.get("result"):
        return "", ""
    failure = _find_failure_in_result(
        stored["result"],
        test_name,
        child_job_name,
        child_build_number,
    )
    if not failure:
        return "", ""
    return failure.get("error_signature", ""), failure.get("error_signature_v2", "")


async def _resolve_effective_failure(
    job_id: str,
    failure: FailureAnalysis,
    child_job_name: str = "",
    child_build_number: int = 0,
) -> FailureAnalysis:
    """Resolve the effective classification and return an updated failure.

    Checks test_classifications for overrides. If an override exists,
    updates the failure's classification and clears stale subtype data.
    Falls back to the original classification if no override found.
    """
    effective_cls = await get_effective_classification(
        job_id, failure.test_name, child_job_name, child_build_number
    )
    if not effective_cls or effective_cls == failure.analysis.classification:
        return failure
    updates: dict[str, Any] = {"classification": effective_cls}
    if effective_cls == "CODE ISSUE":
        updates["product_bug_report"] = False
    elif effective_cls == "PRODUCT BUG":
        updates["code_fix"] = False
    elif effective_cls == "INFRASTRUCTURE":
        updates["code_fix"] = False
        updates["product_bug_report"] = False
    return failure.model_copy(
        update={"analysis": failure.analysis.model_copy(update=updates)}
    )


@app.get("/results/{job_id}/comments", operation_id="getComments")
async def get_comments(job_id: str, _: None = Depends(_bind_job_id)) -> dict[str, Any]:
    """Get all comments and review states for a job."""
    logger.debug(f"GET /results/{job_id}/comments")
    comments = await storage.get_comments_for_job(job_id)
    reviews = await storage.get_reviews_for_job(job_id)
    return {"comments": comments, "reviews": reviews}


@app.post("/results/{job_id}/comments", status_code=201, operation_id="addComment")
async def add_comment(
    job_id: str,
    body: AddCommentRequest,
    request: Request,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Add a comment to a test failure."""
    logger.debug(f"POST /results/{job_id}/comments: test_name={body.test_name}")

    username = auth_principal.get_principal(request).username
    message = f"User '{username}' commented on '{body.test_name}' in job {job_id}"
    try:
        # Authorization is part of the attempt: a denied call still leaves one
        # row, so these checks live inside the refusal block.
        _check_allow_list(request)
        _require_reviewer(request)
        await _validate_test_name_in_result(
            job_id, body.test_name, body.child_job_name, body.child_build_number
        )

        error_signature, error_signature_v2 = await _get_failure_signatures(
            job_id, body.test_name, body.child_job_name, body.child_build_number
        )

        comment_id = await storage.add_comment(
            job_id=job_id,
            test_name=body.test_name,
            comment=body.comment,
            child_job_name=body.child_job_name,
            child_build_number=body.child_build_number,
            error_signature=error_signature,
            error_signature_v2=error_signature_v2,
            username=username,
        )
    except (HTTPException, ValueError) as exc:
        refusal = _refusal_exception(exc)
        await _record_refused_attempt(
            action="comment.add",
            request=request,
            message=message,
            target_type="job",
            target_id=job_id,
            exc=refusal,
            details={"test_name": body.test_name},
        )
        raise refusal from None

    # Detect @mentions once and reuse for both web-push and SSE notifications
    mentioned = detect_mentions(body.comment)

    settings = get_settings()
    if settings.web_push_enabled and username and mentioned:
        vapid_cfg = get_vapid_config()
        if vapid_cfg and "private_key" in vapid_cfg and "claim_email" in vapid_cfg:
            _spawn_background(
                send_mention_notifications(
                    mentioned_usernames=mentioned,
                    comment_author=username,
                    job_id=job_id,
                    test_name=body.test_name,
                    vapid_private_key=vapid_cfg["private_key"],
                    vapid_claim_email=vapid_cfg["claim_email"],
                    public_base_url=settings.public_base_url,
                )
            )

    # Notify mentioned users for SSE badge updates
    for mentioned_user in mentioned:
        notify_mentions_changed(mentioned_user)

    notify_comments_changed(job_id)

    await record_audit(
        action="comment.add",
        actor=username,
        message=message,
        target_type="job",
        target_id=job_id,
        details={"test_name": body.test_name, "comment_id": comment_id},
        request=request,
    )
    return {"id": comment_id}


@app.delete(
    "/results/{job_id}/comments/{comment_id}", operation_id="deleteCommentEndpoint"
)
async def delete_comment_endpoint(
    job_id: str, comment_id: int, request: Request, _: None = Depends(_bind_job_id)
) -> dict[str, Any]:
    """Delete a comment. Username scoping is a UI courtesy.

    Admin users can delete any comment. Regular users can only delete
    their own comments (matched by username).
    """
    _check_allow_list(request)
    _require_reviewer(request)
    logger.debug(f"DELETE /results/{job_id}/comments/{comment_id}")
    username = auth_principal.get_principal(request).username
    if not username:
        raise HTTPException(status_code=401, detail="Username required")

    # Admins can delete any comment; regular users only their own
    delete_username = "" if auth_principal.get_principal(request).is_admin else username

    # Fetch comment text before deletion to notify mentioned users
    comment_text = ""
    comment_test = ""
    try:
        comments = await storage.get_comments_for_job(job_id)
        for c in comments:
            if c.get("id") == comment_id:
                comment_text = c.get("comment", "")
                comment_test = c.get("test_name", "")
                break
    except Exception:
        logger.debug(
            "Failed to fetch comment text for mention notification", exc_info=True
        )

    deleted = await storage.delete_comment(comment_id, delete_username, job_id=job_id)
    if deleted:
        notify_mentions_changed(auth_principal.get_principal(request).username)
        notify_comments_changed(job_id)
        if comment_text:
            for mentioned_user in detect_mentions(comment_text):
                notify_mentions_changed(mentioned_user)
    if not deleted:
        detail = (
            "Comment not found"
            if auth_principal.get_principal(request).is_admin
            else "Comment not found or not owned by you"
        )
        raise HTTPException(status_code=404, detail=detail)

    await record_audit(
        action="comment.delete",
        actor=username,
        message=f"User '{username}' deleted comment {comment_id} in job {job_id}",
        target_type="comment",
        target_id=str(comment_id),
        # Which failure the deleted comment belonged to, not only which job.
        # The lookup can fail (mentions are best-effort), so an unknown test
        # name is left out rather than recorded as an empty string.
        details={
            "job_id": job_id,
            **({"test_name": comment_test} if comment_test else {}),
        },
        request=request,
    )
    return {"status": "deleted"}


@app.put("/results/{job_id}/reviewed", operation_id="setReviewed")
async def set_reviewed(
    job_id: str,
    body: SetReviewedRequest,
    request: Request,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Toggle the reviewed state for a test failure."""
    safe_username = _sanitize_control_chars(
        auth_principal.get_principal(request).username or ""
    )
    safe_job_id = _sanitize_control_chars(job_id)
    safe_test_name = _sanitize_control_chars(body.test_name)
    safe_child_job_name = _sanitize_control_chars(body.child_job_name)
    # The rendered copy: brackets and control characters stripped, credential
    # shapes scrubbed, so a forged name cannot mint a tag or an [AUDIT] line.
    echo_username = _echo_safe_text(
        auth_principal.get_principal(request).username or ""
    )
    action = "review.marked" if body.reviewed else "review.delete"
    details = {
        "test_name": safe_test_name,
        "child_job_name": safe_child_job_name,
        "child_build_number": body.child_build_number,
    }
    logger.debug(
        f"PUT /results/{safe_job_id}/reviewed: test_name={safe_test_name},"
        f" reviewed={body.reviewed}"
    )
    # ``test_name`` is unvalidated here, so a refusal names only the job: a
    # secret pasted into the body must not reach ``audit_events.message``.
    refused_message = (
        f"User '{echo_username}' attempted to "
        f"{'mark a failure as reviewed' if body.reviewed else 'clear a failure review'}"
        f" in job {_scrub_audit_text(safe_job_id)}"
    )
    try:
        _check_allow_list(request)
        _require_reviewer(request)
        await _validate_test_name_in_result(
            job_id, body.test_name, body.child_job_name, body.child_build_number
        )
        first_reviewed_at = await storage.set_reviewed(
            job_id=job_id,
            test_name=body.test_name,
            reviewed=body.reviewed,
            child_job_name=body.child_job_name,
            child_build_number=body.child_build_number,
            username=safe_username,
        )
    except (HTTPException, ValueError) as exc:
        # ``_record_refused_attempt`` reads ``exc.status_code``, so the storage
        # layer's ``ValueError`` is converted in the one place it can be.
        refusal = _refusal_exception(exc, status_code=400)
        await _record_refused_attempt(
            action=action,
            request=request,
            message=refused_message,
            target_type="job",
            target_id=safe_job_id,
            exc=refusal,
            details=details,
        )
        raise refusal from None
    notify_comments_changed(job_id)
    await record_audit(
        action=action,
        actor=safe_username,
        message=(
            f"User '{safe_username}' marked '{_scrub_audit_text(safe_test_name)}'"
            f" as reviewed in job {safe_job_id}"
            if body.reviewed
            else f"User '{safe_username}' cleared the review of"
            f" '{_scrub_audit_text(safe_test_name)}' in job {safe_job_id}"
        ),
        target_type="job",
        target_id=safe_job_id,
        details=details,
        request=request,
    )
    return {
        "status": "ok",
        "reviewed_by": safe_username if body.reviewed else "",
        "reviewed_at": first_reviewed_at if body.reviewed else None,
    }


class EnrichmentSnapshot(dict[str, list[dict[str, Any]]]):
    """A job's enrichments, plus whether a lookup behind them failed.

    Carried rather than raised: the endpoint reports it so a client can tell
    "nothing to enrich" from "the lookup broke" — both are an empty mapping
    (issue #452).
    """

    failed: bool = False


# Per-job enrichment cache: every report load asks for the live badges, and each
# miss costs one rate-limited GitHub/Jira call per link in the thread. Comment
# links change rarely, so 60 s of staleness is invisible while it removes the
# repeated upstream traffic. Nothing that failed is cached — neither a raising
# collection nor a single link lookup that returned None — and the entry is
# dropped whenever the job's comments change (see notify_comments_changed).
# Entries are keyed by (job_id, settings fingerprint): a snapshot may only be
# replayed under the tracker configuration that produced it.
_ENRICHMENTS_TTL_SECONDS = 60
# Nothing keeps an unknown job id out of the cache (its collection succeeds —
# storage simply has no comments for it), so the cap is what bounds an
# authenticated caller minting distinct ids. Worst case for a wrong eviction is
# one extra collection.
_ENRICHMENTS_CACHE_MAX_ENTRIES = 512
_enrichments_cache: dict[tuple[str, str], tuple[float, EnrichmentSnapshot]] = {}
# Collections in flight, keyed like the cache: a report load that arrives while
# the first one is still looking up links joins it instead of repeating its
# GitHub/Jira calls.
_enrichments_inflight: dict[tuple[str, str], asyncio.Task[EnrichmentSnapshot]] = {}
# Bumped on every comment change. A collector notes it after its cache miss and
# skips its write once it moved — otherwise a snapshot read before the change
# would overwrite the invalidation and leave the new link badge-less for a whole
# TTL. One global counter rather than per job: a false skip only costs one
# re-fetch, while a per-job map would need its own pruning.
_enrichments_epoch = 0


def _invalidate_enrichments_cache(job_id: str) -> None:
    """Drop a job's cached enrichments so the next read re-fetches them."""
    global _enrichments_epoch
    _enrichments_epoch += 1
    # Every configuration's entry for this job, and a read after the change
    # must not join a collection that started before it.
    for cache in (_enrichments_cache, _enrichments_inflight):
        for stale_key in [k for k in cache if k[0] == job_id]:
            cache.pop(stale_key, None)


def _enrichments_settings_fingerprint(settings: Settings) -> str:
    """Short, non-reversible identity of the tracker config of a snapshot.

    A cached snapshot is only valid under the settings that produced it:
    disabling Jira, rotating a tracker credential, or tightening TLS must show
    on the next read instead of after the TTL. Hashed — a cache key never holds
    a secret.
    """
    connection = resolve_jira_connection(settings) if settings.jira_enabled else None
    identity = (
        ()
        if connection is None
        else (
            connection.mode,
            connection.api_base,
            connection.browse_base,
            connection.site_url,
            connection.api_path,
            connection.search_path,
            # A result fetched with verification off must not outlive enabling it.
            connection.ssl_verify,
            connection.sa_client_id,
            connection.sa_client_secret,
            connection.auth or (),
            tuple(connection.headers.values()),
        )
    )
    github_token = (
        settings.github_token.get_secret_value() if settings.github_token else ""
    )
    return hashlib.sha256(repr((identity, github_token)).encode()).hexdigest()[:16]


def _remember_enrichments(
    cache_key: tuple[str, str], now: float, enrichments: EnrichmentSnapshot
) -> None:
    """Store one snapshot: drop expired entries, then evict down to the cap."""
    for stale_key, (cached_at, _) in list(_enrichments_cache.items()):
        if now - cached_at >= _ENRICHMENTS_TTL_SECONDS:
            _enrichments_cache.pop(stale_key, None)
    _enrichments_cache[cache_key] = (now, enrichments)
    while len(_enrichments_cache) > _ENRICHMENTS_CACHE_MAX_ENTRIES:
        oldest = min(_enrichments_cache, key=lambda k: _enrichments_cache[k][0])
        _enrichments_cache.pop(oldest, None)


async def _collect_comment_enrichments(
    job_id: str, settings: Settings
) -> EnrichmentSnapshot:
    """Resolve live statuses for every tracker link found in a job's comments.

    Serves a cached result when the job was collected with the same tracker
    configuration within ``_ENRICHMENTS_TTL_SECONDS``, and joins an already
    running collection of the same job. Errors propagate and leave no cache
    entry; so does a collection where any single link lookup failed, so the
    next read retries it.
    """
    cache_key = (job_id, _enrichments_settings_fingerprint(settings))
    cached = _enrichments_cache.get(cache_key)
    if cached is not None and _time.monotonic() - cached[0] < _ENRICHMENTS_TTL_SECONDS:
        logger.debug(f"enrich_comments: job_id={job_id}, served from cache")
        return cached[1]
    epoch = _enrichments_epoch
    inflight = _enrichments_inflight.get(cache_key)
    if inflight is not None:
        logger.debug(f"enrich_comments: job_id={job_id}, joined in-flight collection")
        # Shielded: a reader whose client goes away must not cancel the
        # collection the other readers of this job are waiting on.
        return await asyncio.shield(inflight)
    task = asyncio.create_task(_fetch_comment_enrichments(cache_key, settings, epoch))
    _enrichments_inflight[cache_key] = task

    def _forget(done: asyncio.Task[EnrichmentSnapshot]) -> None:
        if _enrichments_inflight.get(cache_key) is done:
            _enrichments_inflight.pop(cache_key, None)
        if not done.cancelled():
            done.exception()  # shielded and now unread: never "never retrieved"

    task.add_done_callback(_forget)
    return await asyncio.shield(task)


async def _fetch_comment_enrichments(
    cache_key: tuple[str, str], settings: Settings, epoch: int
) -> EnrichmentSnapshot:
    """Look up every tracker link in a job's comments and cache the result."""
    job_id = cache_key[0]
    comments = await storage.get_comments_for_job(job_id)
    logger.debug(f"enrich_comments: job_id={job_id}, comments_count={len(comments)}")

    # Jira connection resolution (single source of truth): the selected
    # `jira_auth_mode` decides oauth (scoped gateway) / basic (Cloud) /
    # pat (Server/DC Bearer) / atst (scoped gateway, raw Bearer). Unset
    # mode → jira_enabled is False and the connection is skipped entirely.
    jira_connection: JiraConnection | None = (
        resolve_jira_connection(settings) if settings.jira_enabled else None
    )
    # A Jira connection that cannot be completed leaves the Jira badges out of
    # this snapshot; that is a failure to retry, not an answer to cache.
    jira_failed = False
    if jira_connection is not None and jira_connection.mode == "none":
        jira_connection = None
    if jira_connection is not None and jira_connection.mode in ("sa", "atst"):
        # Complete the cloud ID and mint the access token ONCE here —
        # otherwise every per-key status task would fire its own
        # tenant_info lookup / token mint on a cold cache. (ATST needs no
        # minting — only the cloud-ID resolution.)
        try:
            jira_connection = await complete_jira_connection(jira_connection)
        except JiraOAuthMintError as exc:
            logger.warning("Comment enrichment: %s; skipping Jira keys", exc)
            jira_connection = None
            jira_failed = True
        if jira_connection is not None and not jira_connection.api_base:
            logger.warning(
                "Comment enrichment: gateway cloud ID unresolvable; skipping Jira keys"
            )
            jira_connection = None
            jira_failed = True

    github_token = (
        settings.github_token.get_secret_value() if settings.github_token else None
    )

    # Collect all enrichment tasks for parallel execution
    tasks: list[Coroutine[Any, Any, Any]] = []
    task_map: dict[int, tuple[str, dict[str, Any]]] = {}

    # Detected even when no connection is usable: a job whose comments carry
    # Jira keys must not have its GitHub result cached while Jira is down.
    jira_keys_seen = False

    for c in comments:
        for pr in detect_github_prs(c["comment"]):
            idx = len(tasks)
            tasks.append(
                fetch_github_pr_status(
                    pr["owner"],
                    pr["repo"],
                    pr["number"],
                    token=github_token,
                )
            )
            task_map[idx] = (
                str(c["id"]),
                {
                    "type": "github_pr",
                    "key": f"{pr['owner']}/{pr['repo']}#{pr['number']}",
                },
            )

        for issue in detect_github_issues(c["comment"]):
            idx = len(tasks)
            tasks.append(
                fetch_github_issue_status(
                    issue["owner"],
                    issue["repo"],
                    issue["number"],
                    token=github_token,
                )
            )
            task_map[idx] = (
                str(c["id"]),
                {
                    "type": "github_issue",
                    "key": f"{issue['owner']}/{issue['repo']}#{issue['number']}",
                },
            )

        for jira_key in detect_jira_keys(c["comment"]):
            jira_keys_seen = True
            if jira_connection is None:
                continue
            idx = len(tasks)
            tasks.append(fetch_jira_ticket_status(jira_connection, jira_key))
            task_map[idx] = (str(c["id"]), {"type": "jira", "key": jira_key})

    enrichments = EnrichmentSnapshot()
    failed = jira_failed and jira_keys_seen
    logger.debug(f"enrich_comments: job_id={job_id}, enrichment_tasks={len(tasks)}")

    if tasks:
        results = await run_parallel_with_limit(tasks)
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                logger.debug("Enrichment task %d failed: %s", i, result)
                failed = True
                continue
            if result is None:
                # The fetch helpers return None on any failure, so a missing
                # badge here is not an answer — see the cache write below.
                failed = True
                continue
            comment_id, info = task_map[i]
            info["status"] = result
            enrichments.setdefault(comment_id, []).append(info)

    enrichments.failed = failed
    logger.debug(
        f"enrich_comments: job_id={job_id}, enrichments_count={len(enrichments)}, "
        f"failed={failed}"
    )
    if failed:
        logger.debug(f"enrich_comments: job_id={job_id}, a lookup failed; not cached")
    elif epoch != _enrichments_epoch:
        logger.debug(
            f"enrich_comments: job_id={job_id}, comments changed mid-collect; "
            "not cached"
        )
    else:
        _remember_enrichments(cache_key, _time.monotonic(), enrichments)
    return enrichments


@app.get("/results/{job_id}/enrich-comments", operation_id="enrichComments")
async def enrich_comments(
    job_id: str,
    request: Request,
    settings: Settings = _SETTINGS_DEP,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Fetch live statuses for GitHub PRs and Jira tickets found in comments.

    Read-only: no storage writes, no external mutations. Any authenticated user
    may call it, since the statuses are rendered beside the comment links a
    viewer can already read.

    A read is not audited — opening a report used to leave a ``Comment Enrich``
    row in the audit trail, which buried the events worth reading. The refusal
    and failure rows stay: probing a job you may not see is a security event.
    """
    logger.debug(f"GET /results/{job_id}/enrich-comments")
    message = f"User '{auth_principal.get_principal(request).username}' enriched comments in job {job_id}"
    try:
        _check_allow_list(request)
        enrichments = await _collect_comment_enrichments(job_id, settings)
    except HTTPException as exc:
        await _record_refused_attempt(
            action="comment.enrich",
            request=request,
            message=message,
            target_type="job",
            target_id=job_id,
            exc=exc,
            details={"job_id": job_id},
        )
        raise
    except Exception:
        await _record_failed_attempt(
            action="comment.enrich",
            request=request,
            message=message,
            target_type="job",
            target_id=job_id,
            details={"job_id": job_id},
        )
        raise
    return {"enrichments": enrichments, "failed": enrichments.failed}


def _resolve_analyzed_repo(
    settings: Settings, result_data: dict[str, Any]
) -> tuple[str, str, str]:
    """Resolve tests repo URL, ref, and token from stored result and settings.

    Resolution order for each component:
      - **URL**: stored ``request_params.tests_repo_url`` → ``settings.tests_repo_url``
      - **ref**: stored ``request_params.tests_repo_ref`` → ref parsed from URL suffix
      - **token**: decrypted ``request_params.tests_repo_token`` → ``settings.tests_repo_token``

    Returns:
        Tuple of ``(url, ref, token)`` — any element may be an empty string.
    """
    request_params = result_data.get("request_params", {})

    # URL: prefer stored, fall back to server default
    repo_spec = str(request_params.get("tests_repo_url", ""))
    if not repo_spec:
        repo_spec = str(settings.tests_repo_url or "")
    url, parsed_ref = safe_parse_repo_ref(repo_spec)

    # Ref: prefer explicit stored ref, then parsed from URL suffix
    ref = str(request_params.get("tests_repo_ref", ""))
    if not ref:
        ref = parsed_ref

    # Token: decrypt stored value, fall back to server token only when
    # the resolved URL matches the server-configured repo to prevent a
    # user-specified repo from borrowing the deployment token.
    token = ""
    if request_params:
        try:
            decrypted = decrypt_sensitive_fields(request_params)
        except Exception:
            logger.warning(
                "Failed to decrypt stored request_params; "
                "falling back to server token only",
                exc_info=True,
            )
            decrypted = {}
        stored_token = decrypted.get("tests_repo_token", "")
        if not _is_encrypted_value(stored_token):
            token = stored_token
    if not token and settings.tests_repo_token:
        server_url_normalized, _ = safe_parse_repo_ref(
            str(settings.tests_repo_url or "")
        )
        # Both may normalize to "" — an absent repo must not borrow the token.
        if url and url == server_url_normalized:
            token = settings.tests_repo_token.get_secret_value()
        else:
            logger.debug(
                "Skipping server tests_repo_token: resolved URL %s differs from "
                "server-configured %s",
                redact_url(url),
                redact_url(server_url_normalized),
            )

    return url, ref, token


def _resolve_github_repo_url(settings: Settings) -> str:
    """Resolve GitHub repo URL from server config only.

    Only the deployment-level ``TESTS_REPO_URL`` setting is used.
    Stored analysis ``request_params`` are intentionally **not** consulted
    so that callers cannot retarget issue creation or duplicate search away
    from the deployment-configured repository while using server credentials.

    Returns:
        The resolved repo URL, or an empty string when unavailable.
    """
    url, _ref = safe_parse_repo_ref(str(getattr(settings, "tests_repo_url", "") or ""))
    return url


async def _load_effective_failure(
    job_id: str,
    test_name: str,
    child_job_name: str,
    child_build_number: int,
) -> tuple[FailureAnalysis, dict[str, Any], dict[str, Any] | None]:
    """Shared lookup for preview/create endpoints: validate, load, and resolve a failure.

    Returns:
        Tuple of (resolved FailureAnalysis, result_data dict, matched child dict or None).

    Raises:
        HTTPException: 404 if the job is not found, 400 if the test is not found.
    """
    await _validate_test_name_in_result(
        job_id, test_name, child_job_name, child_build_number
    )
    stored = await storage.get_result(job_id)
    if not stored or not stored.get("result"):
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    result_data = stored["result"]
    failure_dict = _find_failure_in_result(
        result_data, test_name, child_job_name, child_build_number
    )
    if not failure_dict:
        raise HTTPException(
            status_code=400,
            detail=f"Test '{test_name}' not found in job {job_id}",
        )
    matched_child: dict[str, Any] | None = None
    if child_job_name:
        matched_child = _find_child_job_in_result(
            result_data, child_job_name, child_build_number
        )
    failure = FailureAnalysis.model_validate(failure_dict)
    failure = await _resolve_effective_failure(
        job_id, failure, child_job_name, child_build_number
    )
    return failure, result_data, matched_child


@app.get("/results/{job_id}/issue-prompt", operation_id="getIssuePrompt")
async def get_issue_prompt(
    job_id: str,
    request: Request,
    settings: Settings = _SETTINGS_DEP,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Return the issue generation prompt for a job.

    Resolution order:
    1. Stored ``issue_prompt`` from analysis request params (if provided at submission time)
    2. ``.rootcoz/ROOTCOZ_ISSUE_PROMPT.md`` fetched from the test repo via GitHub Contents API

    Returns ``{"prompt": ""}`` when no prompt is available.
    """
    _check_allow_list(request)

    stored = await storage.get_result(job_id, strip_sensitive=False)
    if not stored or not stored.get("result"):
        return {"prompt": ""}

    result_data = stored["result"]

    # Check for stored issue_prompt from analysis request first
    request_params = result_data.get("request_params") or {}
    stored_issue_prompt = (request_params.get("issue_prompt") or "").strip()
    if stored_issue_prompt:
        logger.debug(
            "Using stored issue_prompt (%d chars) for job %s",
            len(stored_issue_prompt),
            job_id,
        )
        return {"prompt": stored_issue_prompt}

    tests_repo_url, tests_repo_ref, tests_repo_token = _resolve_analyzed_repo(
        settings, result_data
    )
    if not tests_repo_url:
        return {"prompt": ""}

    try:
        owner, repo = parse_github_repo_url(tests_repo_url)
    except ValueError:
        logger.warning(
            "Cannot parse GitHub repo URL for issue prompt: %s",
            redact_url(tests_repo_url),
        )
        return {"prompt": ""}

    api_url = f"https://api.github.com/repos/{owner}/{repo}/contents/.rootcoz/{ROOTCOZ_ISSUE_PROMPT_FILENAME}"
    if tests_repo_ref:
        api_url += f"?ref={tests_repo_ref}"

    headers: dict[str, str] = {"Accept": "application/vnd.github.raw+json"}
    if tests_repo_token:
        headers["Authorization"] = f"Bearer {tests_repo_token}"

    logger.debug(
        "Fetching issue prompt from %s/%s ref=%s",
        owner,
        repo,
        tests_repo_ref or "(default)",
    )

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(api_url, headers=headers)

        if resp.status_code == 200:
            content = resp.text
            logger.debug(
                "Issue prompt found (%d chars) for job %s", len(content), job_id
            )
            return {"prompt": content}

        if resp.status_code == 404:
            logger.debug("No issue prompt file in %s/%s", owner, repo)
            return {"prompt": ""}

        logger.warning(
            "Failed to fetch issue prompt from %s/%s: HTTP %d",
            owner,
            repo,
            resp.status_code,
        )
        return {"prompt": ""}

    except httpx.TimeoutException:
        logger.warning("Timeout fetching issue prompt from %s/%s", owner, repo)
        return {"prompt": ""}
    except Exception:  # never crash; empty prompt is safe
        logger.warning(
            "Failed to fetch issue prompt from %s/%s",
            owner,
            repo,
            exc_info=True,
        )
        return {"prompt": ""}


async def _read_user_tokens_for_preview(username: str, job_id: str) -> dict[str, str]:
    """The caller's row for a preview, or an empty row if it cannot be read.

    A preview drafts content and searches duplicates best-effort: a failed read
    must not abort the draft, and it must never fall back to a server
    credential — so it reads as an empty row, which skips the duplicate search
    and leaves the create endpoint's own refusal as the authority.
    """
    try:
        return await storage.get_user_tokens(username)
    except Exception:
        logger.warning(
            "Could not read stored tracker tokens for job_id=%s — "
            "previewing without duplicate detection",
            job_id,
            exc_info=True,
        )
        return {}


# NOTE: Preview/create bug endpoints intentionally bypass _merge_settings().
# These are server-level operations (GITHUB_TOKEN, TESTS_REPO_URL, Jira config)
# that act on behalf of the server, not per-request analysis overrides. The
# credentials and repo targets are fixed at deployment, not caller-supplied.
@app.post("/results/{job_id}/preview-github-issue", operation_id="previewGithubIssue")
async def preview_github_issue(
    job_id: str,
    body: PreviewIssueRequest,
    request: Request,
    settings: Settings = _SETTINGS_DEP,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Generate preview content for a GitHub issue from a failure analysis."""
    _require_reviewer(request)
    _check_allow_list(request)
    logger.debug(
        f"POST /results/{job_id}/preview-github-issue: test_name={body.test_name}"
    )
    if settings.enable_github_issues is False:
        raise _tracker_refusal("github", "server_disabled")
    failure, result_data, matched_child = await _load_effective_failure(
        job_id, body.test_name, body.child_job_name, body.child_build_number
    )

    # AI config is best-effort for preview — fallback content is generated if not configured
    ai_provider = body.ai_provider or get_settings().ai_provider
    ai_model = body.ai_model or get_settings().ai_model
    base_url = _extract_base_url()
    effective_include_links = body.include_links and bool(base_url)
    report_url, jenkins_url = _build_report_context(
        include_links=effective_include_links,
        base_url=base_url,
        job_id=job_id,
        result_data=result_data,
        child_job_name=body.child_job_name,
        child_build_number=body.child_build_number,
        matched_child=matched_child,
    )

    issue_prompt = (body.issue_prompt or "").strip()
    token = ai_username.set(auth_principal.get_principal(request).username)
    try:
        content = await generate_github_issue_content(
            failure=failure,
            report_url=report_url,
            ai_provider=ai_provider,
            ai_model=ai_model,
            jenkins_url=jenkins_url,
            include_links=effective_include_links,
            job_id=job_id,
            issue_prompt=issue_prompt,
        )
    finally:
        ai_username.reset(token)

    # Duplicate detection (best-effort: failures must not break preview)
    # Uses the caller's stored token — no body token, no server token.
    # If no stored token, skip duplicate detection (preview still works).
    tests_repo_url = _resolve_github_repo_url(settings)
    user_tokens = await _read_user_tokens_for_preview(
        auth_principal.get_principal(request).username, job_id
    )
    github_token = (user_tokens.get("github_token", "") or "").strip()
    _debug_credential_source("github", bool(github_token))
    similar: list[dict[str, Any]] = []
    if tests_repo_url and github_token:
        try:
            similar = await search_github_duplicates(
                title=content["title"],
                repo_url=tests_repo_url,
                github_token=github_token,
            )
        except Exception:
            logger.warning(
                "GitHub duplicate search failed for job_id=%s",
                job_id,
                exc_info=True,
            )

    return {
        "title": content["title"],
        "body": content["body"],
        "similar_issues": similar,
    }


@app.post("/results/{job_id}/preview-jira-bug", operation_id="previewJiraBug")
async def preview_jira_bug(
    job_id: str,
    body: PreviewIssueRequest,
    request: Request,
    settings: Settings = _SETTINGS_DEP,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Generate preview content for a Jira bug from a failure analysis."""
    _require_reviewer(request)
    _check_allow_list(request)
    logger.debug(f"POST /results/{job_id}/preview-jira-bug: test_name={body.test_name}")
    if not _jira_issue_creation_enabled(settings):
        raise _tracker_refusal("jira", "server_disabled")
    # A legacy (non-ATOA) service-account secret must be rejected, not
    # silently dropped (which would fall back to the server credentials).
    user_tokens = await _read_user_tokens_for_preview(
        auth_principal.get_principal(request).username, job_id
    )
    user_jira_token = (user_tokens.get("jira_token", "") or "").strip()
    user_jira_sa_token = (user_tokens.get("jira_sa_token", "") or "").strip()
    _debug_credential_source("jira", bool(user_jira_token or user_jira_sa_token))
    # Effective settings first (Finding 9): the caller's credential pins the
    # auth method, so the method-configured check must run against the
    # EFFECTIVE settings — a stored credential can satisfy a method
    # the server's own secret cannot.
    effective_jira_settings = _build_effective_jira_settings(
        settings,
        user_jira_token,
        user_tokens.get("jira_email", "") or "",
        body.jira_project_key,
        user_jira_sa_token=user_jira_sa_token,
    )
    _require_jira_available(
        settings,
        effective_jira_settings,
        caller_has_credential=bool(user_jira_token or user_jira_sa_token),
        has_profile=await _account_has_profile(
            auth_principal.get_principal(request).username
        ),
    )
    # The deployment's answer precedes any verdict on this caller's credential:
    # the legacy service-account sentence points at Profile Settings, which
    # cannot fix a server that serves no Jira credential.
    _require_usable_jira_sa_token(user_jira_token, user_jira_sa_token)
    failure, result_data, matched_child = await _load_effective_failure(
        job_id, body.test_name, body.child_job_name, body.child_build_number
    )

    # AI config is best-effort for preview — fallback content is generated if not configured
    ai_provider = body.ai_provider or get_settings().ai_provider
    ai_model = body.ai_model or get_settings().ai_model
    base_url = _extract_base_url()
    effective_include_links = body.include_links and bool(base_url)
    report_url, jenkins_url = _build_report_context(
        include_links=effective_include_links,
        base_url=base_url,
        job_id=job_id,
        result_data=result_data,
        child_job_name=body.child_job_name,
        child_build_number=body.child_build_number,
        matched_child=matched_child,
    )

    issue_prompt = (body.issue_prompt or "").strip()
    token = ai_username.set(auth_principal.get_principal(request).username)
    try:
        content = await generate_jira_bug_content(
            failure=failure,
            report_url=report_url,
            ai_provider=ai_provider,
            ai_model=ai_model,
            jenkins_url=jenkins_url,
            include_links=effective_include_links,
            job_id=job_id,
            issue_prompt=issue_prompt,
        )
    finally:
        ai_username.reset(token)

    # Duplicate detection (best-effort: failures must not break preview)
    # Uses the caller's stored credential — no body token, no server token.
    # If no stored credential, skip duplicate detection (preview still works).
    similar: list[dict[str, Any]] = []
    if (
        (user_jira_token or user_jira_sa_token)
        and jira_availability(effective_jira_settings)[0]
        and jira_method_url(effective_jira_settings)
        and effective_jira_settings.jira_project_key
    ):
        try:
            candidates = await search_jira_duplicates(
                title=content["title"],
                settings=effective_jira_settings,
            )
            # AI relevance filtering — only if AI is configured and candidates exist
            request_params = result_data.get("request_params") or {}
            ai_provider = (
                body.ai_provider
                or request_params.get("ai_provider", "")
                or get_settings().ai_provider
            )
            ai_model = (
                body.ai_model
                or request_params.get("ai_model", "")
                or get_settings().ai_model
            )
            if candidates and ai_provider and ai_model:
                try:
                    token = ai_username.set(
                        auth_principal.get_principal(request).username
                    )
                    try:
                        matches = await filter_matches_with_ai(
                            bug_title=content["title"],
                            bug_description=content["body"],
                            candidates=candidates,
                            ai_provider=ai_provider,
                            ai_model=ai_model,
                            job_id=job_id,
                        )
                    finally:
                        ai_username.reset(token)
                    if matches is None:
                        # The filter could not judge — not the same as judging
                        # every candidate irrelevant.
                        logger.warning(
                            "Jira relevance filter returned no verdict for %d "
                            "candidate(s) for job_id=%s, returning unfiltered "
                            "candidates",
                            len(candidates),
                            job_id,
                        )
                        similar = candidates
                    else:
                        # Merge AI score into original candidate data to preserve all fields
                        candidate_by_key = {c["key"]: c for c in candidates}
                        similar = [
                            {**candidate_by_key[m.key], "score": m.score}
                            for m in matches
                            if m.key in candidate_by_key
                        ]
                except Exception:
                    logger.warning(
                        "AI relevance filtering failed for job_id=%s, "
                        "returning unfiltered candidates",
                        job_id,
                        exc_info=True,
                    )
                    similar = candidates
            else:
                similar = candidates
        except Exception:
            logger.warning(
                "Jira duplicate search failed for job_id=%s",
                job_id,
                exc_info=True,
            )

    return {
        "title": content["title"],
        "body": content["body"],
        "similar_issues": similar,
    }


def _require_jira_available(
    settings: Settings,
    effective: Settings,
    *,
    caller_has_credential: bool,
    has_profile: bool = True,
) -> None:
    """400/403 unless *effective* can carry a Jira draft.

    A draft needs no credential of its own: the deployment's own credential
    carries it (only the duplicate search needs this caller's). So the
    availability answer decides first, and *effective* — the caller's
    credential pinned onto the deployment's settings — is what is asked.

    When it is unavailable, the refusal names the actor exactly as filing does
    (:func:`_jira_unavailable`): an administrator for a deployment that can
    serve no credential, the account for one that can (re-save a rejected
    credential, or add the missing one).
    """
    if jira_availability(effective)[0]:
        return
    answer = _jira_unavailable(
        settings,
        effective,
        caller_has_credential=caller_has_credential,
        has_profile=has_profile,
    )
    if answer is not None:
        raise answer[1]


def _jira_issue_creation_enabled(settings: Settings) -> bool:
    """Check whether Jira issue creation is enabled.

    Controlled only by ``ENABLE_JIRA_ISSUES``.  Defaults to enabled
    when not explicitly set.  Independent of ``ENABLE_JIRA`` (which
    controls Jira enrichment during analysis).
    """
    return settings.enable_jira_issues is not False


def _rp_has_push_content(settings: Settings) -> bool:
    """True when at least one Report Portal push content toggle is enabled."""
    rp = settings.rp
    return bool(rp.push_classifications or rp.push_rootcoz_url or rp.push_tracker_links)


def _available_exporters(settings: Settings) -> list[ExporterInfo]:
    """Build the list of available exporter plugins with their status."""
    rp_enabled = settings.reportportal_enabled
    if rp_enabled and settings.rp.push_rootcoz_url and not _extract_base_url():
        rp_enabled = False
    if rp_enabled and not _rp_has_push_content(settings):
        # Match ReportPortalClient.push() readiness — avoid advertising a
        # plugin that will hard-fail every push due to all toggles off.
        rp_enabled = False
    return [
        ExporterInfo(
            name=ReportPortalClient.NAME,
            display_name=ReportPortalClient.DISPLAY_NAME,
            enabled=rp_enabled,
            allow_unreviewed_push=_allows_unreviewed_push(
                ReportPortalClient.NAME, settings
            ),
        ),
        ExporterInfo(
            name=DatadogExporter.NAME,
            display_name=DatadogExporter.DISPLAY_NAME,
            enabled=settings.datadog_enabled,
            allow_unreviewed_push=_allows_unreviewed_push(
                DatadogExporter.NAME, settings
            ),
        ),
    ]


def _attachment_public_base_url(settings: Settings) -> str | None:
    """Return validated settings-only ``PUBLIC_BASE_URL`` without trailing slash, or ``None``."""
    raw = (settings.public_base_url or "").strip()
    if not raw:
        return None
    # The shared predicate subsumes upstream's scheme/hostname checks and is
    # the single definition of "a usable URL" (#562).
    parsed = _parse_valid_url(raw, allowed_schemes=("http", "https"))
    if parsed is None:
        return None
    if (
        parsed.username is not None
        or parsed.password is not None
        or "@" in parsed.netloc
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        return None
    return raw.rstrip("/")


def _require_attachment_base_url(settings: Settings) -> str:
    """Require a valid settings-only ``PUBLIC_BASE_URL`` for file-bearing creates."""
    base = _attachment_public_base_url(settings)
    if not base:
        raise HTTPException(
            status_code=400,
            detail=(
                "PUBLIC_BASE_URL must be configured on the server as a valid "
                "http(s) URL without credentials, query, or fragment before "
                "creating issues with attachments."
            ),
        )
    return base


def _attachment_capability_entry(
    tracker_enabled: bool, has_base_url: bool
) -> dict[str, Any]:
    if not tracker_enabled:
        return {"available": False, "reason": "tracker_disabled"}
    if not has_base_url:
        return {"available": False, "reason": "public_base_url_required"}
    return {"available": True, "reason": "available"}


def _build_capabilities(settings: Settings) -> dict[str, Any]:
    """Build the capabilities dict for API responses."""
    github_on = settings.enable_github_issues is not False
    jira_on = _jira_issue_creation_enabled(settings)
    has_base_url = _attachment_public_base_url(settings) is not None
    return {
        "github_issues_enabled": github_on,
        "jira_issues_enabled": jira_on,
        "server_github_token": bool(
            settings.github_token and settings.github_token.get_secret_value()
        ),
        "server_jira_token": bool(
            (settings.jira_api_token and settings.jira_api_token.get_secret_value())
            or (settings.jira_pat and settings.jira_pat.get_secret_value())
            or (
                settings.jira_oauth_client_secret
                and settings.jira_oauth_client_secret.get_secret_value()
            )
            or (
                settings.jira_atst_token and settings.jira_atst_token.get_secret_value()
            )
        ),
        "server_jira_email": bool(settings.jira_email),
        "server_jira_project_key": settings.jira_project_key or "",
        "reportportal": settings.reportportal_enabled,
        "datadog": settings.datadog_enabled,
        "exporters": _available_exporters(settings),
        "reportportal_project": settings.reportportal_project or "",
        "feedback_enabled": settings.feedback_enabled
        and bool(settings.ai_provider)
        and bool(settings.ai_model),
        "issue_attachments": {
            "max_files": issue_attachments.MAX_FILES,
            "max_file_bytes": issue_attachments.MAX_FILE_BYTES,
            "max_total_bytes": issue_attachments.MAX_TOTAL_BYTES,
            "max_run_bytes": issue_attachments.MAX_RUN_BYTES,
            "max_owner_bytes": issue_attachments.MAX_OWNER_BYTES,
            "types": [
                "text/plain",
                "image/png",
                "image/jpeg",
                "image/gif",
                "image/webp",
            ],
            "report_github": _attachment_capability_entry(github_on, has_base_url),
            "report_jira": _attachment_capability_entry(jira_on, has_base_url),
            "feedback": _attachment_capability_entry(
                settings.feedback_enabled, has_base_url
            ),
            "chat_ui": {"available": False, "reason": "browser_chat_unsupported"},
            "direct_chat": _attachment_capability_entry(
                github_on or jira_on, has_base_url
            ),
        },
    }


def _jira_auth_mode_for_credentials(
    *,
    oauth_token: str | None = None,
    api_token: str | None = None,
    pat: str | None = None,
    email: str | None = None,
) -> str | None:
    """Auth mode pinned by present Jira credentials; None when none supplied.

    Field-presence only — no value sniffing, no fallback chain. Shared by
    ``_build_effective_jira_settings`` (user credentials) and
    ``_merge_settings`` (per-request credentials) so a server-pinned
    ``jira_auth_mode`` cannot silently override or discard them: an OAuth
    2.0 client secret pins ``oauth``, an api token with an email pins
    ``basic``, a bare token (no email / the pat field) pins ``pat``.
    """
    if oauth_token and oauth_token.strip():
        return "oauth"
    if api_token and api_token.strip():
        return "basic" if email and email.strip() else "pat"
    if pat and pat.strip():
        return "pat"
    return None


def _build_effective_jira_settings(
    settings: Settings,
    user_jira_token: str,
    user_jira_email: str,
    user_jira_project_key: str = "",
    user_jira_sa_token: str = "",
) -> Settings:
    """Build effective settings with user Jira credentials overriding server defaults.

    Uses ``model_copy()`` to follow the same pattern as ``_merge_settings()``.

    The auth mode is pinned to the user's credential choice (which field
    they filled in the credentials UI), with one exception:

    Prefix detection wins over field placement: an ATOA-prefixed value
    (OAuth 2.0 credential client secret) routes to ``oauth`` mode and an
    ATST-prefixed scoped token routes to ``atst`` mode (Bearer against
    the api.atlassian.com gateway, no minting) — whichever field they
    arrived in, so validation (which detects the prefixes) and actual
    use agree. The service-account field takes precedence when both
    fields carry classified values.

    A service-account OAuth 2.0 credential client secret replaces the
    server's secret and clears the other credentials so the effective
    credentials are unambiguous; ``jira_auth_mode`` is set to ``oauth``.
    The client ID stays whatever the server configures
    (``atlassian_oauth_client_id``) — the ID and secret must belong to
    the same Atlassian OAuth 2.0 credential.

    Regular token mode: with an email, ``jira_auth_mode`` is ``basic`` and
    the token goes to ``jira_api_token``; without an email the token is a
    bearer PAT — mode ``pat`` with the token in ``jira_pat``. The other
    methods' fields are cleared so the user token takes precedence in all
    auth resolution paths.

    When the user provides a token but no email, ``jira_email`` is also cleared
    to prevent pairing the server's email with the user's token (which would
    incorrectly trigger Cloud Basic auth). Cloud users must explicitly provide
    their email; without it, the bearer path is used, which may fail against
    Cloud-only Jira hosts.

    An optional *user_jira_project_key* overrides the server-level project key
    so that duplicate searches and bug creation target the user's chosen project.
    """
    overrides: dict[str, Any] = {}
    sa_value = (user_jira_sa_token or "").strip()
    token_value = (user_jira_token or "").strip()
    sa_kind = classify_jira_secret(sa_value)
    token_kind = classify_jira_secret(token_value)
    if sa_kind:
        kind, value = sa_kind, sa_value
    elif token_kind:
        kind, value = token_kind, token_value
    else:
        kind, value = "", ""
    if kind == "oauth":
        # OAuth 2.0 credential override — only an ATOA-prefixed client
        # secret selects oauth mode; the client ID stays whatever the
        # server configures (the ID and secret must belong to the same
        # Atlassian OAuth 2.0 credential).
        overrides["jira_oauth_client_secret"] = SecretStr(value)
        overrides["jira_api_token"] = None
        overrides["jira_pat"] = None
        overrides["jira_email"] = None
        overrides["jira_atst_token"] = None
        overrides["jira_auth_mode"] = _jira_auth_mode_for_credentials(oauth_token=value)
    elif kind == "atst":
        # ATST scoped-token override — an already-minted access token sent
        # as Bearer against the api.atlassian.com gateway (atst mode). No
        # minting, so no client ID is needed; the cloud ID and site URL
        # stay whatever the server configures.
        overrides["jira_atst_token"] = SecretStr(value)
        overrides["jira_api_token"] = None
        overrides["jira_pat"] = None
        overrides["jira_email"] = None
        overrides["jira_oauth_client_secret"] = None
        overrides["jira_auth_mode"] = "atst"
    elif token_value:
        email = (
            user_jira_email.strip()
            if user_jira_email and user_jira_email.strip()
            else None
        )
        if email:
            overrides["jira_api_token"] = SecretStr(token_value)
            overrides["jira_pat"] = None
        else:
            # No email: the user token is a bearer PAT, not a basic-auth pair.
            overrides["jira_pat"] = SecretStr(token_value)
            overrides["jira_api_token"] = None
        overrides["jira_auth_mode"] = _jira_auth_mode_for_credentials(
            api_token=token_value, email=email
        )
        overrides["jira_oauth_client_secret"] = None
        overrides["jira_atst_token"] = None
        overrides["jira_email"] = email
    if user_jira_project_key and user_jira_project_key.strip():
        overrides["jira_project_key"] = user_jira_project_key.strip()
    if not overrides:
        return settings
    return settings.model_copy(update=overrides)


#: Why an unrecognized service-account value is refused. The same wording
#: serves the 400 from a tracker action and the ``ok: false`` result of a
#: user token test — the remedy is the caller's own profile either way.
_JIRA_SA_TOKEN_UNRECOGNIZED = (
    "The saved Jira service account token is not a recognized "
    "Atlassian service-account credential (client secrets start "
    "with 'ATOA', scoped tokens with 'ATST'). Re-enter your "
    "token in Profile Settings."
)


def _unusable_jira_sa_token(jira_token: str, jira_sa_token: str) -> bool:
    """True when an unrecognized service-account value is supplied.

    Shared with ``_require_usable_jira_sa_token`` so the always-200 test
    route fails closed by the same rule as every endpoint that acts on
    ``jira_sa_token``. Dropping such a value instead would leave the probe
    running as the SERVER's Jira identity.
    """
    token = (jira_token or "").strip()
    sa_token = (jira_sa_token or "").strip()
    if not (sa_token and classify_jira_secret(sa_token) is None):
        return False
    logger.info(
        "Rejecting request with an unrecognized Jira service account token%s",
        " alongside a regular token" if token else "",
    )
    return True


def _require_usable_jira_sa_token(jira_token: str, jira_sa_token: str) -> None:
    """400 when an unrecognized SA token is supplied — fail closed.

    The service-account field accepts exactly two token kinds: an ATOA
    OAuth 2.0 credential client secret (routes to the oauth method) and
    an ATST scoped access token (routes to the atst method). Any other
    value is ALWAYS rejected, even when a regular ``jira_token`` is also
    supplied: invalid input is never silently dropped in favor of the
    other credential (which could mask the mistake and run with a
    credential the user did not verify). Shared by every endpoint that
    consumes ``jira_sa_token`` from a request body.

    Raises:
        HTTPException: 400 when the SA token is set but neither
            ATOA- nor ATST-prefixed, regardless of any regular token.
    """
    if _unusable_jira_sa_token(jira_token, jira_sa_token):
        raise HTTPException(status_code=400, detail=_JIRA_SA_TOKEN_UNRECOGNIZED)


def _require_tracker_url(result: dict[str, Any], tracker_name: str) -> str:
    """Extract and validate the issue URL from a tracker API response.

    Raises:
        HTTPException: 502 when the response does not contain a ``url`` field.
    """
    issue_url = str(result.get("url", ""))
    if not issue_url:
        exc = HTTPException(
            status_code=502,
            detail=f"{tracker_name} API returned unexpected response: missing url",
        )
        # The tracker answered, so it may have filed the issue even though the
        # answer carried no url: a caller must not read this as "nothing filed".
        exc.issue_may_exist = True
        raise exc
    return issue_url


async def _add_tracker_comment(
    tracker_label: str,
    job_id: str,
    body: CreateIssueRequest,
    result: dict[str, Any],
    username: str,
    *,
    tracked_type: str = "",
) -> int:
    """Best-effort auto-add a comment linking to the created tracker issue.

    Also sets the tracked-in URL on the failure_history row when
    *tracked_type* is provided (``"github"`` or ``"jira"``).

    Args:
        tracker_label: Human-readable tracker name (e.g. "GitHub Issue", "Jira Bug").
        job_id: Analysis job ID.
        body: The create-issue request (carries test_name, child_job_name, etc.).
        result: The tracker API response (must contain ``url`` and optionally ``key``).
        username: Username from the request cookie.
        tracked_type: Tracker type for failure_history (``"github"`` or ``"jira"``).

    Returns:
        The comment ID on success, or ``0`` on failure.
    """
    comment_id = 0
    issue_url = str(result.get("url", ""))
    try:
        if not issue_url:
            raise ValueError("Tracker response missing url")
        key = result.get("key", "")
        key_suffix = f" [{key}]" if key else ""
        comment_text = f"{tracker_label}{key_suffix}: [{body.title}]({issue_url})"
        error_signature, error_signature_v2 = await _get_failure_signatures(
            job_id, body.test_name, body.child_job_name, body.child_build_number
        )
        comment_id = await storage.add_comment(
            job_id=job_id,
            test_name=body.test_name,
            comment=comment_text,
            child_job_name=body.child_job_name,
            child_build_number=body.child_build_number,
            error_signature=error_signature,
            error_signature_v2=error_signature_v2,
            username=username,
        )
        for mentioned_user in detect_mentions(comment_text):
            notify_mentions_changed(mentioned_user)
        notify_comments_changed(job_id)
    except Exception:
        logger.warning(
            f"Failed to add comment after {tracker_label} creation "
            f"for job_id={job_id}, issue url={issue_url or '<missing>'}",
            exc_info=True,
        )

    # Auto-add tracked-in link
    if tracked_type and issue_url:
        try:
            await storage.add_tracked_in_link(
                job_id,
                body.test_name,
                issue_url,
                tracked_type,
                child_job_name=body.child_job_name,
                child_build_number=body.child_build_number,
                tracked_by=username,
            )
        except Exception:
            logger.warning(
                f"Failed to set tracked-in after {tracker_label} creation "
                f"for job_id={job_id}, test_name={body.test_name}",
                exc_info=True,
            )

    return comment_id


#: The chat prompt's reason code for a caller with no ``users`` row: it cannot
#: save a token at all, so neither the 400 nor the prompt may point it at
#: Profile Settings (see :func:`tracker_credential_message`).
_CHAT_NO_PROFILE_REASON = "no_token_no_profile"


async def _account_has_profile(username: str) -> bool:
    """Whether this caller has a ``users`` row — false only for the bootstrap
    ``admin``, which has nowhere to save a token."""
    return bool(username) and await storage.get_user_by_username(username) is not None


def _debug_credential_source(target: str, present: bool) -> None:
    """Name where a create/preview credential came from — never its value."""
    logger.debug(
        "issuing %s create with the caller's stored token (present=%s)",
        target,
        present,
    )


async def _require_user_tracker_credential(username: str, kind: str) -> str:
    """The 400 detail for a caller with no *kind* credential in their account.

    Returns the detail instead of raising, so a caller can attach its own
    follow-up context; ``kind`` is the tracker name (``"GitHub"``/``"Jira"``).
    """
    if not username:
        return tracker_credential_message(kind)
    return tracker_credential_message(
        kind, has_profile=await _account_has_profile(username)
    )


#: Everything a tracker create call can raise for a handled reason. Anything
#: else is a real bug and stays a 500.
_ISSUE_CREATE_REFUSALS: tuple[type[Exception], ...] = (
    JiraOAuthMintError,
    ValueError,
    httpx.HTTPStatusError,
    httpx.RequestError,
    TypeError,
    KeyError,
    json.JSONDecodeError,
)


def _dropped_connection_refusal(label: str, what: str) -> HTTPException:
    """502 for a tracker answer lost AFTER the request was accepted.

    A read or protocol error happens after the POST reached the tracker, so
    nothing proves it filed nothing: say so, so the user checks before a retry
    that could create a duplicate.
    """
    return HTTPException(
        status_code=502,
        detail=(
            f"{label} dropped the connection before answering, so {what} may "
            f"have been filed. Check {label} before retrying — filing it again "
            "could create a duplicate."
        ),
    )


def _map_create_refusal(
    target: Literal["github", "jira"],
    exc: Exception,
    *,
    subject: str = "bug report",
    repo: str = "",
    repo_setting: str = "TESTS_REPO_URL",
) -> HTTPException:
    """The refusal a failed tracker create answers with."""
    github = target == "github"
    label = "GitHub" if github else "Jira"
    if isinstance(exc, JiraOAuthMintError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, (json.JSONDecodeError, TypeError, KeyError)):
        # The tracker answered and its answer could not be read, so it may have
        # filed the issue: this is not the "try again" wording.
        return HTTPException(
            status_code=502,
            detail=(
                f"{label} answered with something this server could not read, so "
                f"your {subject} may have been filed. Check {label} before "
                "retrying — filing it again could create a duplicate."
            ),
        )
    if isinstance(exc, ValueError):
        if github and repo_setting == "FEEDBACK_REPO_URL":
            return HTTPException(
                status_code=400,
                detail=(
                    "Invalid FEEDBACK_REPO_URL: must be a valid GitHub "
                    "repository URL (https://github.com/owner/repo)."
                ),
            )
        return HTTPException(
            status_code=400,
            detail=f"Invalid {repo_setting}: {exc}" if github else str(exc),
        )
    if github and isinstance(exc, (httpx.HTTPStatusError, httpx.RequestError)):
        return _github_issue_refusal(exc, subject=subject, repo=repo)
    if not github and isinstance(exc, httpx.HTTPStatusError):
        return _jira_bug_refusal(exc)
    if isinstance(exc, httpx.RequestError):
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            return HTTPException(
                status_code=502, detail=f"{label} API unreachable: {exc}"
            )
        return _dropped_connection_refusal(label, "the bug")
    return HTTPException(
        status_code=502,
        detail=f"{label} API returned unexpected response: {exc}",
    )


def _require_tracker_enabled(
    target: Literal["github", "jira"], settings: Settings
) -> None:
    """Refuse a tracker the deployment disabled, before any credential is read.

    The enable gate runs first so a disabled tracker answers ``403`` even for a
    caller with no credential for it: adding a token cannot turn it on.
    """
    if target == "github":
        if settings.enable_github_issues is False:
            raise _tracker_refusal(target, "server_disabled")
        return
    if not _jira_issue_creation_enabled(settings):
        raise _tracker_refusal(target, "server_disabled")


def _tracker_refusal(target: Literal["github", "jira"], reason: str) -> HTTPException:
    """The refusal a reason code answers with: 403 for a disabled tracker, else 400.

    One constructor for the ``(reason, refusal)`` pair the gate and the Jira
    split both return, so the sentence a user reads for a code lives in one
    place (:func:`~rootcoz.error_messages.unavailable_sentence`).
    """
    return HTTPException(
        status_code=403 if reason == "server_disabled" else 400,
        detail=unavailable_sentence(target, reason),
    )


def _jira_unavailable(
    settings: Settings,
    effective: Settings,
    *,
    caller_has_credential: bool,
    has_profile: bool = True,
) -> tuple[str, HTTPException] | None:
    """``None`` when Jira can file with *effective*; else ``(reason, refusal)``.

    The order is the actor's, and it is the point of this function:

    1. the deployment first — can ANY credential this account could save file
       here (:func:`_jira_server_can_serve_a_credential`)? No ⇒
       ``server_unconfigured``, the administrator sentence. Asked before
       anything else so a tokenless caller on an unusable deployment is never
       told to add a token that cannot file.
    2. then this caller: no credential supplied ⇒ ``no_token``, the account-side
       sentence (re-saving is the fix). The deployment's own secret is NOT a
       fallback — filing always uses the caller's credential.
    3. ``effective`` resolves a usable connection ⇒ nothing to say.
    4. otherwise the caller's credential does not resolve here ⇒
       ``unusable_credential``, the re-save sentence.

    Args:
        settings: The deployment's own settings — what it can serve.
        effective: ``settings`` with the caller's credential pinned on it.
        caller_has_credential: Did this caller supply a credential at all?
        has_profile: False for a caller with no ``users`` row (see
            :func:`tracker_credential_message`).
    """
    if not _jira_server_can_serve_a_credential(settings):
        return "server_unconfigured", _tracker_refusal("jira", "server_unconfigured")
    if not caller_has_credential:
        return "no_token", HTTPException(
            status_code=400,
            detail=tracker_credential_message("Jira", has_profile=has_profile),
        )
    if jira_availability(effective)[0]:
        return None
    return "unusable_credential", _tracker_refusal("jira", "unusable_credential")


def _chat_tracker_gate(
    target: Literal["github", "jira"],
    settings: Settings,
    user_tokens: dict[str, str],
    *,
    github_repo_available: bool = True,
    job_chat: bool = False,
) -> tuple[str, HTTPException | None]:
    """``(reason, refusal)``: why chat cannot file in ``target``, else ``('', None)``.

    The ONE tracker gate: the chat tool list (:func:`_chat_tracker_state`) and
    the create endpoints (:func:`_require_tracker_can_file`) both read it, so a
    tool is advertised exactly when the endpoint would file.

    A GitHub ``no_token`` is corrected here: the credential is read before the
    destination, so the pair (no token, no repository) says nothing about the
    token — the blocker is the deployment's repository set (or the run's own),
    which no token can add. Jira never needs that correction: its answer comes
    from :func:`_jira_unavailable`, which asks what the deployment can serve
    before it asks what this caller supplied.

    Never silent: a reason from here always has a server-authored sentence.
    """
    reason, refusal = _chat_tracker_gate_uncorrected(
        target,
        settings,
        user_tokens,
        github_repo_available=github_repo_available,
        job_chat=job_chat,
    )
    if target == "github" and reason == "no_token" and not github_repo_available:
        reason = "no_run_repository" if job_chat else "no_repository"
        return reason, _tracker_refusal(target, reason)
    return reason, refusal


def _chat_tracker_gate_uncorrected(
    target: Literal["github", "jira"],
    settings: Settings,
    user_tokens: dict[str, str],
    *,
    github_repo_available: bool = True,
    job_chat: bool = False,
) -> tuple[str, HTTPException | None]:
    """The endpoint's own order, without :func:`_chat_tracker_gate`'s correction.

    Two different orders, because the two trackers ask different questions:

    - GitHub: the deployment switch, then the caller's own token, then the
      destination. That is why :func:`_chat_tracker_gate` corrects the pair
      (no token, no repository) — nothing in it is the token's fault.
    - Jira: the deployment switch, then the legacy service-account refusal,
      then :func:`_jira_unavailable`, which asks what the DEPLOYMENT can serve
      before it asks what this caller supplied. A Jira ``no_token`` therefore
      already means a credential this account could save would file, so
      :func:`_chat_tracker_gate` never re-classifies one.

    ``github_repo_available`` answers "is there a repository this caller may
    file in?". The tool list knows its run's repos and says so; a create request
    keeps the default, because it resolves its destination itself and its own
    refusal names the run, the allow-list or ``TESTS_REPO_URL``. ``job_chat``
    says the caller is a run's chat, whose empty repo set has its own reason: a
    job chat never files in ``TESTS_REPO_URL``, so no setting can fix it.
    """
    try:
        _require_tracker_enabled(target, settings)
    except HTTPException as exc:
        return "server_disabled", exc
    if target == "github":
        if not user_tokens.get("github_token"):
            return "no_token", None
        if not github_repo_available:
            reason = "no_run_repository" if job_chat else "no_repository"
            return reason, _tracker_refusal("github", reason)
        return "", None
    jira_token = user_tokens.get("jira_token", "")
    jira_sa_token = user_tokens.get("jira_sa_token", "")
    try:
        # A legacy (non-ATOA) service-account secret is refused by the create
        # call, so it must not read as usable here either. Its own sentence
        # names the field to fix, so it is passed through rather than replaced
        # by the generic re-save one.
        _require_usable_jira_sa_token(jira_token, jira_sa_token)
    except HTTPException as exc:
        # That sentence points at Profile Settings, which cannot fix a
        # deployment that serves no Jira credential at all. Ask the deployment
        # first, exactly as :func:`_jira_unavailable` does, so a legacy token on
        # an unconfigured server names the administrator, not the account.
        if not _jira_server_can_serve_a_credential(settings):
            return "server_unconfigured", _tracker_refusal(
                "jira", "server_unconfigured"
            )
        return "unusable_credential", exc
    effective = _build_effective_jira_settings(
        settings,
        jira_token,
        user_tokens.get("jira_email", ""),
        user_jira_sa_token=jira_sa_token,
    )
    return _jira_unavailable(
        settings,
        effective,
        caller_has_credential=bool(jira_token or jira_sa_token),
    ) or ("", None)


#: Placeholder credentials the gate accepts, per tracker: the probe below asks
#: the gate "would a real one file?" without ever reading the caller's. Jira
#: lists every shape a token can be saved in — bare (a PAT), with an email
#: (Cloud basic auth), and the service-account field either way (an ATOA OAuth
#: 2.0 client secret or an ATST scoped token) — because which one files is the
#: deployment's, not a choice the probe may make for it.
_PROBE_TOKENS: dict[str, tuple[dict[str, str], ...]] = {
    "github": ({"github_token": "probe"},),
    "jira": (
        {"jira_token": "probe"},
        {"jira_token": "probe", "jira_email": "probe@example.com"},
        {"jira_sa_token": "ATOAprobe"},
        {"jira_sa_token": "ATSTprobe"},
    ),
}


def _jira_server_can_serve_a_credential(settings: Settings) -> bool:
    """Could ANY Jira credential this account can save file on this deployment?

    The split :func:`_jira_unavailable` needs: when no connection resolves, ask
    whether a re-save in Profile Settings could produce one that does. Each
    shape :data:`_PROBE_TOKENS` lists is resolved against the settings the same
    way the create call resolves it — through :func:`jira_availability`, the one
    availability answer — so a deployment with no usable Jira configuration
    answers ``False``: the reason an administrator setting fixes, not the user.
    """
    for probe in _PROBE_TOKENS["jira"]:
        try:
            _require_usable_jira_sa_token(
                probe.get("jira_token", ""), probe.get("jira_sa_token", "")
            )
        except HTTPException:
            continue
        if jira_availability(
            _build_effective_jira_settings(
                settings,
                probe.get("jira_token", ""),
                probe.get("jira_email", ""),
                user_jira_sa_token=probe.get("jira_sa_token", ""),
            )
        )[0]:
            return True
    return False


async def _require_tracker_can_file(
    tracker: Literal["github", "jira"],
    settings: Settings,
    user_tokens: dict[str, str],
    *,
    username: str = "",
    github_repo_available: bool = True,
    job_chat: bool = False,
) -> dict[str, str]:
    """Raise the refusal ``tracker`` cannot file with, else return *user_tokens*.

    Both API paths (``POST /api/chat-issue`` and the report endpoints' shared
    create) read the gate through here, so a server-side cause is answered with
    the administrator sentence and only a genuine account-side ``no_token`` is
    answered with :func:`_require_user_tracker_credential` — the one 400 whose
    wording is profile-aware.
    """
    reason, refusal = _chat_tracker_gate(
        tracker,
        settings,
        user_tokens,
        github_repo_available=github_repo_available,
        job_chat=job_chat,
    )
    if reason == "no_token":
        raise HTTPException(
            status_code=400,
            detail=await _require_user_tracker_credential(
                username, "GitHub" if tracker == "github" else "Jira"
            ),
        )
    if refusal is not None:
        raise refusal
    return user_tokens


def _chat_tracker_state(
    settings: Settings,
    user_tokens: dict[str, str],
    *,
    github_repo_available: bool,
    has_profile: bool = True,
    job_chat: bool = False,
) -> tuple[tuple[str, ...], dict[str, str]]:
    """``(trackers chat may offer this user, why each other tracker is absent)``.

    Reads :func:`_chat_tracker_gate` for both trackers, so a chat tool is
    advertised only when ``POST /api/chat-issue`` would actually file.
    ``user_tokens`` is the caller's own ``storage.get_user_tokens`` row — never
    a deployment credential.

    The reasons are what the system prompt needs to tell a server-disabled
    tracker from a token this account has not saved: telling a user to add a
    token cannot fix a tracker an administrator turned off. ``has_profile`` is
    ``False`` for an account with no ``users`` row (the bootstrap ``admin``),
    which gets its own reason code — the prompt must not send it to Profile
    Settings, which answers 404 for it. ``job_chat`` reaches
    :func:`_chat_tracker_gate` so a run's empty repo set reads as its own reason.
    """
    targets: list[str] = []
    unavailable: dict[str, str] = {}
    for target in ("github", "jira"):
        reason, _refusal = _chat_tracker_gate(
            target,
            settings,
            user_tokens,
            github_repo_available=github_repo_available,
            job_chat=job_chat,
        )
        if reason:
            unavailable[target] = (
                _CHAT_NO_PROFILE_REASON
                if reason == "no_token" and not has_profile
                else reason
            )
        else:
            targets.append(target)
    return tuple(targets), unavailable


def _chat_tracker_targets(
    settings: Settings,
    user_tokens: dict[str, str],
    *,
    github_repo_available: bool,
) -> tuple[str, ...]:
    """Only the trackers chat may offer this user (see :func:`_chat_tracker_state`)."""
    return _chat_tracker_state(
        settings, user_tokens, github_repo_available=github_repo_available
    )[0]


def _chat_tool_fingerprint(
    targets: tuple[str, ...], tools: list[dict[str, Any]]
) -> tuple[str, ...]:
    """The creation-time tool set a resumed chat session has to match."""
    return _chat_runtime.chat_tool_fingerprint(targets, tools)


def _enable_tools_for_session(
    session_id: str | None, targets: tuple[str, ...]
) -> str | None:
    """The session to resume, or ``None`` when its tools are out of date."""
    return _chat_runtime.enable_tools_for_session(session_id, targets)


def _remember_chat_session_tools(
    session_id: str | None, targets: tuple[str, ...]
) -> None:
    """Record the tracker tools a fresh chat session was created with."""
    _chat_runtime.remember_chat_session_tools(session_id, targets)


def _github_repo_slug(repo_url: Any) -> str:
    """``owner/name`` for a GitHub repo URL, ``''`` for any other host.

    Existing parsers do the work: ``parse_repo_ref`` drops a ``:ref`` suffix and
    ``parse_github_repo_url`` accepts github.com only — the host the issue API
    this server calls actually serves. So a GitLab URL can never contribute a
    slug that would point at some unrelated GitHub repository.
    """
    try:
        url, _ref = parse_repo_ref(str(repo_url or ""))
        owner, name = parse_github_repo_url(url)
    except ValueError:  # Malformed authority: no slug, never a raise (Rule 2).
        return ""
    return f"{owner}/{name}"


def _settings_github_repo_available(settings: Settings) -> bool:
    """True when the deployment's own repo is one GitHub chat can file in.

    ``TESTS_REPO_URL`` may name a host the GitHub issue API cannot serve, so a
    chat that has no run of its own asks the same parser the create call uses
    instead of testing the setting for emptiness.
    """
    return bool(_github_repo_slug(_resolve_github_repo_url(settings)))


def _replay_shortfall(exc: Exception) -> str:
    """``field: message`` for each validation error — never the input value.

    A replay fails on a field the stored params do not carry (``ValueError``
    from the type validator) or cannot hold (Pydantic). Naming it makes the
    degraded chat diagnosable; Pydantic's own error text quotes
    ``input_value``, which for a stored request can be a credential, so only
    the location and message are returned.
    """
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return str(exc)
    parts = []
    for err in errors():
        loc = ".".join(str(part) for part in err.get("loc") or ())
        msg = str(err.get("msg", ""))
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts) or str(exc)


def _job_issue_repo_slugs(
    params: dict[str, Any], *, refuse_invalid_repos: bool = False
) -> tuple[str, frozenset[str]]:
    """``(the run's test repo slug, every slug a job chat may file into)``.

    Only the run's stored ``tests_repo_url`` and ``additional_repos``, resolved
    by the same helpers the analysis itself used, so the allow-list cannot
    drift from the repos the run actually had. The deployment's own
    ``TESTS_REPO_URL`` is deliberately absent: a job chat is bounded by its
    run, and a default changed after the analysis must not widen that set.

    A run whose stored params cannot be replayed yields ``('', frozenset())``
    (logged with the field that stopped it), so such a chat cannot choose a
    repository.
    """
    try:
        body, merged = _reconstruct_from_params(
            {
                "request_params": params,
                "job_name": params.get("job_name"),
                "build_number": params.get("build_number"),
            }
        )
    except Exception as exc:  # noqa: BLE001 - a run that cannot replay is logged, not raised
        logger.warning(
            "Chat issue: cannot replay stored params to build the repo allow-list: %s",
            _replay_shortfall(exc),
        )
        return "", frozenset()
    default = _github_repo_slug(resolve_tests_repo_url(body, merged))
    slugs: set[str] = set()
    if default:
        slugs.add(default)
    try:
        resolved = _resolve_additional_repos_validated(body, merged)
    except HTTPException:
        if refuse_invalid_repos:
            raise
        # Chat must still start: a malformed stored setting is one repo fewer,
        # logged without the value (Rule 2 of #562).
        logger.warning(
            "Chat issue: ignoring the run's malformed additional_repos for the "
            "repo allow-list"
        )
        return default, frozenset(slugs)
    for repo in resolved:
        slug = _github_repo_slug(repo.url)
        if slug:
            slugs.add(slug)
    return default, frozenset(slugs)


async def _chat_issue_repo_slugs(job_id: str) -> tuple[str, frozenset[str]]:
    """The allow-list of the run a chat issue names (see _job_issue_repo_slugs)."""
    # The raw stored value: an API response masks credentials inside a repo URL,
    # and a masked URL no longer parses back to an ``owner/name`` slug.
    stored = await storage.get_result(job_id, strip_sensitive=False)
    params = ((stored or {}).get("result") or {}).get("request_params") or {}
    if not params:
        raise HTTPException(
            status_code=400,
            detail=(
                f"No issue was filed: job '{job_id}' has no stored run to take "
                "repositories from."
            ),
        )
    return _job_issue_repo_slugs(params, refuse_invalid_repos=True)


def _chat_issue_is_admin(request: Request) -> bool:
    """True for an admin caller — the bootstrap ``admin`` included."""
    return bool(auth_principal.get_principal(request).is_admin) or (
        auth_principal.get_principal(request).role == "admin"
    )


def _require_repo_slug(repo: str) -> str:
    """The validated ``owner/name`` slug, or a 400 naming the accepted shape."""
    # An omitted optional tool argument can reach the server as the literal
    # ``{repo}`` placeholder, which means "the default repository" — not a slug.
    try:
        return _validate_repo_slug(_sanitize_sidecar_placeholder(repo))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _chat_issue_github_repo(
    request: Request,
    body: ChatIssueRequest | ChatIssueProposeRequest,
) -> str:
    """The repo URL this chat issue files into (``''`` = the server's own).

    A job chat is bounded by that run: its test repo plus its additional repos.
    An admin is not — an administrator may name any GitHub repo.
    """
    repo = _require_repo_slug(body.repo)
    if _chat_issue_is_admin(request):
        return f"https://github.com/{repo}" if repo else ""
    if not body.job_id:
        raise HTTPException(
            status_code=400,
            detail=(
                "No issue was filed: an issue from job chat must be tied to a "
                "run, because only that run's repos may receive it. Open the "
                "chat from a job analysis and ask again."
            ),
        )
    default, allowed = await _chat_issue_repo_slugs(body.job_id)
    if not repo:
        # An empty repo is the run's test repo — never the deployment default,
        # which is not part of this run and would escape the allow-list.
        if default:
            return f"https://github.com/{default}"
        names = ", ".join(sorted(allowed)) or "none (this run has no GitHub repo)"
        raise HTTPException(
            status_code=400,
            detail=(
                "No issue was filed: this run has no GitHub test repository to "
                "file in by default, and an issue from job chat may only go to "
                f"this run's test repo and additional repos: {names}."
            ),
        )
    if repo not in allowed:
        names = ", ".join(sorted(allowed)) or "none (this run has no GitHub repo)"
        raise HTTPException(
            status_code=400,
            detail=(
                f"No issue was filed: '{repo}' is not available to this chat — "
                "an issue from job chat may only go to this run's test repo and "
                f"additional repos: {names}."
            ),
        )
    return f"https://github.com/{repo}"


# Pending chat issue drafts, keyed by their single-use confirmation id.
# In-memory like the rest of the chat state: a restart drops them and the model
# is told to propose again. Each entry holds a title and body until it expires,
# so both the account and the whole map are capped.
_ISSUE_DRAFT_TTL_SECONDS = 600
#: Live previews one account keeps; a new proposal replaces its oldest.
_ISSUE_DRAFTS_PER_USER = 5
#: Live previews the process keeps for every account together.
_ISSUE_DRAFTS_MAX = 200
_chat_issue_drafts: dict[str, dict[str, Any]] = {}


def _release_issue_draft(confirmation_id: str, draft: dict[str, Any]) -> None:
    """Hand a claimed draft back, so a refused or failed create can be retried.

    The claim is single use, not single attempt: only a create that FILED
    something uses the draft up. An outage, an upstream refusal or a bad
    request leaves the user's confirmation intact instead of asking them to
    approve the same text again.

    Bounded like a proposal: the claim freed a slot, and a proposal made since
    then keeps it. Restoring on top of that one would hold more drafts than the
    caps allow, so the caps win and this draft is dropped instead.
    """
    now = _time.monotonic()
    if draft["expires_at"] <= now or confirmation_id in _chat_issue_drafts:
        return
    _prune_issue_drafts(now)
    mine = [
        held
        for held in _chat_issue_drafts.values()
        if held["username"] == draft["username"]
    ]
    if (
        len(_chat_issue_drafts) >= _ISSUE_DRAFTS_MAX
        or len(mine) >= _ISSUE_DRAFTS_PER_USER
    ):
        return
    _chat_issue_drafts[confirmation_id] = draft


def _create_may_have_filed(exc: BaseException) -> bool:
    """True when a failed create cannot prove the tracker filed nothing.

    Only a failure that provably happened BEFORE the request reached the
    tracker hands the draft back: a connect error never sent it, and a refusal
    (an ``HTTPStatusError``, or a gate raised before the create call) is its own
    "nothing filed". Everything after the POST — a timeout, a connection dropped
    while reading the answer, an answer that could not be parsed — may have
    filed the issue, and spending the draft is what stops the same confirmation
    from filing it a second time.
    """
    if getattr(exc, "issue_may_exist", False):
        return True
    cause = exc.__cause__
    if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout)):
        return False
    if isinstance(cause, httpx.HTTPStatusError):
        return False
    if isinstance(exc, HTTPException) and cause is None:
        # A gate inside _create_issue_from_text (a disabled tracker, no
        # credential, an unresolved repo) raises before the create call.
        return False
    # Configuration errors raised before the call prove nothing was sent: an
    # unmintable OAuth credential, an unusable repo URL. A JSON decode error is
    # NOT one of them — that is a tracker answer that could not be read.
    return not (
        isinstance(cause, (JiraOAuthMintError, ValueError))
        and not isinstance(cause, json.JSONDecodeError)
    )


def _prune_issue_drafts(now: float) -> None:
    """Drop every draft past its expiry, so the map cannot outgrow its use."""
    for draft_id, draft in list(_chat_issue_drafts.items()):
        if draft["expires_at"] <= now:
            _chat_issue_drafts.pop(draft_id, None)


def _issue_destination(
    *,
    target: Literal["github", "jira"],
    repo: str = "",
    job_id: str = "",
    jira_project_key: str = "",
    jira_security_level: str = "",
    jira_issue_type: str = "",
) -> dict[str, str]:
    """Where an issue would be filed — the half of a draft the user approves.

    Bound into the draft at propose time and compared at create time, so a
    confirmation id approves "this text in this destination" and can never be
    reused to file the same text somewhere else (another run's repo, another
    Jira project or visibility). ``repo`` must already be a slug, and every
    value here is already resolved: an omitted field is shown and bound as the
    default it falls back to, never as "".
    """
    if target == "github":
        return {"repo": repo, "job_id": job_id}
    return {
        "jira_project_key": jira_project_key,
        "jira_security_level": jira_security_level,
        "jira_issue_type": jira_issue_type or "Bug",
    }


#: The step a create call skips when nobody has confirmed its draft. Quoted
#: once so every refusal names the same missing step.
_CONFIRM_STEP = "the user must confirm by replying with the code shown in the preview"

#: No ``I``/``O``/``0``/``1``: the user retypes this code from the preview.
_ISSUE_CODE_ALPHABET = "".join(
    char
    for char in string.ascii_uppercase + string.digits
    if char not in {"I", "J", "L", "O", "0", "1"}
)
_ISSUE_CODE_LENGTH = 6


def _new_issue_code(*, conversation: str) -> str:
    """A short code the user replies with, unique among this chat's live drafts.

    Two open drafts of one conversation must not share a code, so a reply can
    only ever confirm the draft it was shown for.
    """
    live = {
        draft["code"]
        for draft in _chat_issue_drafts.values()
        if draft["conversation"] == conversation
    }
    while True:
        code = "".join(
            secrets.choice(_ISSUE_CODE_ALPHABET) for _ in range(_ISSUE_CODE_LENGTH)
        )
        if code not in live:
            return code


def _message_confirms_code(content: str, code: str) -> bool:
    """True when *content* contains *code* as its own token, in any case."""
    if not code:
        return False
    pattern = rf"(?<![A-Za-z0-9]){re.escape(code)}(?![A-Za-z0-9])"
    return re.search(pattern, content or "", re.IGNORECASE) is not None


async def _chat_last_message_id(conversation: str, username: str) -> int:
    """The id of the newest stored message in *conversation*, 0 when empty.

    A draft records this watermark so only a message stored AFTER the draft
    existed can confirm it.
    """
    if not conversation:
        return 0
    return await storage.get_chat_message_max_id(conversation, username)


#: How many of the user's OWN messages one consent page reads, newest first.
#: The page is the smallest read per create attempt; a confirmation older than
#: it is looked for in the next page rather than read past.
_CONFIRM_SCAN_MESSAGES = 50

#: The role of the server-authored consent message. The model never writes this
#: role, the chat renders it as a notice, and the consent scan reads only
#: ``user`` rows — so a draft can never be confirmed by this message itself.
_ISSUE_CONSENT_ROLE = "system"


async def _post_server_notice(*, conversation: str, username: str, content: str) -> int:
    """Write a server-authored ``system`` row into a chat and return its id.

    The model never writes this role, so a row in it is text the model cannot
    author. Mid-turn notices come from here; the no-credential answer belongs
    above the answer it corrects, so it is stored with the turn itself (see
    :func:`_issue_blocked_notice`).
    """
    return await storage.add_chat_message(
        conversation, role=_ISSUE_CONSENT_ROLE, content=content, username=username
    )


async def _issue_blocked_notice(
    *,
    message: str,
    username: str,
    settings: Settings,
    github_repo_available: bool,
    job_chat: bool = False,
) -> str:
    """Why the issue this message asks for cannot be filed, ``""`` when it can.

    The narrow trigger: the message itself asks to file an issue in a named
    tracker (:func:`asked_issue_tracker`) and that tracker is unavailable to
    this caller. Every unavailable state answers — the sentence names the actor
    who fixes it (an administrator for a server-side cause, the run for its own
    empty repository set, the account for a credential), so a server-side cause
    can never be read as the account's fault. ``""`` only for no request, or a
    tracker that is available.

    The caller stores the text with the turn, BEFORE the assistant placeholder,
    so the cause renders above the model's answer rather than after it: the
    reader must not meet the wrong answer first. Best effort — a failure here
    costs the notice, never the turn.
    """
    from rootcoz.engine.chat import (
        asked_issue_tracker,
        credential_blocked_issue_notice,
    )

    try:
        tracker = asked_issue_tracker(message)
        if not tracker:
            return ""
        _targets, unavailable = _chat_tracker_state(
            settings,
            await storage.get_user_tokens(username),
            github_repo_available=github_repo_available,
            has_profile=await _account_has_profile(username),
            job_chat=job_chat,
        )
        reason = unavailable.get(tracker, "")
        notice = credential_blocked_issue_notice(tracker, reason)
        if notice:
            logger.info(
                "Chat: the server answers the %s filing request for %s (reason=%s)",
                tracker,
                username,
                reason,
            )
        return notice
    except Exception:
        logger.warning(
            "Chat: could not compose the no-credential issue notice for %s",
            username,
            exc_info=True,
        )
        return ""


async def _post_issue_consent_request(
    *,
    conversation: str,
    username: str,
    confirmation_id: str,
    kind: str,
    shown: str,
    code: str,
    minutes: int,
) -> int:
    """Store the consent request in the chat itself and return its message id.

    The ``preview`` handed back to the model is narration: a model steered by
    job or database content can summarise it wrongly, leave the destination out,
    or tell the user to "reply with the code to cancel" — and the code it holds
    still authorises the stored draft. So the same words the preview states are
    written here, by this server, into the conversation the draft belongs to:
    what the user approves is text the model cannot write, and the returned id
    is the draft's watermark, so only a USER message newer than this one counts
    as consent. The proposal id is in the message too, so a rebuilt AI session —
    which keeps only stored chat text — can still file exactly what was approved.
    """
    message_id = await _post_server_notice(
        conversation=conversation,
        username=username,
        content=(
            f"Proposed {kind} issue — nothing has been filed yet.\n\n"
            f"{shown}\n\n"
            "To file exactly this, reply in this chat with the confirmation "
            f"code {code} within {minutes} minutes. Nothing is filed until that "
            "reply arrives, and only a reply from you can confirm it.\n\n"
            f"Proposal id: {confirmation_id}"
        ),
    )
    if not message_id:
        raise HTTPException(
            status_code=503,
            detail=(
                "No issue was drafted: the preview could not be recorded in "
                "this chat. Propose the issue again."
            ),
        )
    return message_id


async def _user_replied_with_code(
    *, conversation: str, username: str, code: str, after_id: int
) -> bool:
    """True when this user STORED a user-role message with *code* after a draft.

    Only the persisted chat row counts: the model writes assistant messages and
    tool calls, never user rows, so the model cannot confirm its own draft.
    ``after_id`` is the id of the server's own consent message, so the code has
    to arrive in a reply NEWER than the preview the user was shown — consent
    binds to the server's text, not to the model's summary of it. Bounded query:
    only this user's user-role messages newer than the watermark are read (the
    storage query filters on ``id > after_id``, the role and the username),
    ``_CONFIRM_SCAN_MESSAGES`` at a time, and the scan stops at the first page
    that holds the code or is shorter than the page size — so a confirmation
    followed by any number of later replies still counts.
    """
    if not conversation:
        return False
    limit = _CONFIRM_SCAN_MESSAGES
    while True:
        messages = await storage.get_chat_user_messages_since(
            conversation,
            after_id=after_id,
            limit=limit,
            username=username,
        )
        if any(
            # Spelled out again: an empty username's query returns every user.
            message["username"] == username
            and _message_confirms_code(message["content"], code)
            for message in messages
        ):
            return True
        # A short page means every message after the watermark was read.
        if len(messages) < limit:
            return False
        limit *= 2


async def _store_issue_draft(
    *,
    username: str,
    target: Literal["github", "jira"],
    title: str,
    body: str,
    destination: dict[str, str],
    conversation: str = "",
    attachment_manifest: list[dict[str, Any]] | None = None,
) -> tuple[str, str, str]:
    """Store a scrubbed draft and return ``(confirmation_id, code, preview)``.

    The preview states the tracker, the RESOLVED destination, the exact title and
    body, and the code the user has to reply with — what is shown is what would
    be filed. For a chat draft (``conversation`` non-empty) the same words are
    also stored IN that chat by this server, and that message — not the model's
    echo of this text — is what the user approves: the draft's watermark is its
    id, so only a user message newer than it can confirm. ``""`` is a direct,
    non-chat call (the CLI), where the human typing the code is the confirmation.

    Bounded: a proposal is title and body held until it expires, so this
    account's oldest draft is evicted before it exceeds
    ``_ISSUE_DRAFTS_PER_USER``, and a store already at ``_ISSUE_DRAFTS_MAX``
    refuses the new draft instead of growing.
    """
    now = _time.monotonic()
    # Read the watermark FIRST: everything that can fail or wait happens before
    # the caps are applied, so a failed read evicts nothing — and the check,
    # the eviction and the insert below are one block with no ``await`` between
    # them, which the event loop cannot interleave. Two concurrent proposals
    # therefore cannot both pass the checks (#416).
    watermark = await _chat_last_message_id(conversation, username)
    _prune_issue_drafts(now)
    if len(_chat_issue_drafts) >= _ISSUE_DRAFTS_MAX:
        # Checked before evicting: a full store must not cost this user a draft.
        raise HTTPException(
            status_code=503,
            detail=(
                "No issue was drafted: this server is holding too many "
                "unconfirmed issue previews right now. Wait a few minutes for "
                "the older ones to expire, then propose the issue again."
            ),
        )
    # ``expires_at`` is a fixed TTL from a monotonic clock, so sorting by it is
    # sorting by age: the oldest draft of this account goes first.
    mine = sorted(
        (
            (draft_id, draft)
            for draft_id, draft in _chat_issue_drafts.items()
            if draft["username"] == username
        ),
        key=lambda item: item[1]["expires_at"],
    )
    for draft_id, _draft in mine[: max(len(mine) - _ISSUE_DRAFTS_PER_USER + 1, 0)]:
        _chat_issue_drafts.pop(draft_id, None)
    code = _new_issue_code(conversation=conversation)
    draft_id = uuid.uuid4().hex
    manifest = list(attachment_manifest or [])
    draft: dict[str, Any] = {
        "username": username,
        "target": target,
        "title": title,
        "body": body,
        "destination": destination,
        "conversation": conversation,
        "attachment_manifest": manifest,
        "code": code,
        "watermark": watermark,
        "expires_at": now + _ISSUE_DRAFT_TTL_SECONDS,
    }
    _chat_issue_drafts[draft_id] = draft
    kind = "GitHub" if target == "github" else "Jira"
    if target == "github":
        where = f"Destination: GitHub repository {destination['repo']}"
    else:
        where = (
            f"Destination: Jira project {destination['jira_project_key']}, "
            f"issue type {destination['jira_issue_type']}"
        )
        if destination.get("jira_security_level"):
            where += f", security level {destination['jira_security_level']}"
    minutes = _ISSUE_DRAFT_TTL_SECONDS // 60
    manifest_block = ""
    if manifest:
        manifest_lines = "\n".join(
            f"- {m['filename']} ({m['media_type']}, {m['size_bytes']} bytes, sha256:{m['sha256']})"
            for m in manifest
        )
        manifest_block = f"\n\nAttachments:\n{manifest_lines}"
    shown = (
        f"Tracker: {kind}\n{where}\nTitle: {title}\n\nBody:\n{body}"
        f"{manifest_block}\n\nConfirmation code: {code}"
    )
    preview = (
        f"Proposed {kind} issue — nothing has been filed yet.\n\n"
        f"{shown}\n\n"
        "To file exactly this, the user has to reply in this chat with the "
        f"confirmation code {code} within {minutes} minutes. The server has "
        "posted this preview to the chat itself: show it to the user and wait "
        "for their reply. Nothing is filed until that reply arrives, and the "
        "code has to come from the user.\n\n"
        f"Then call create_{target}_issue with confirmation_id {draft_id} and "
        f"confirmation_code {code}, with the title, body and destination above "
        "unchanged."
    )
    if conversation:
        try:
            # The text the user approves is written by THIS server into the chat
            # itself, and its id becomes the draft's watermark. Consent is
            # therefore bound to what was posted here, never to the model's
            # narration of it. Written on the draft object, not via the map: a
            # concurrent proposal may evict this draft while the message is
            # being stored, and that must not turn into a 500 after the fact.
            message_id = await _post_issue_consent_request(
                conversation=conversation,
                username=username,
                confirmation_id=draft_id,
                kind=kind,
                shown=shown,
                code=code,
                minutes=minutes,
            )
            if _chat_issue_drafts.get(draft_id) is not draft:
                # A proposal in between evicted this draft (the per-user cap), so
                # the notice just written authorises nothing: take it back and
                # refuse, instead of returning a code that only answers "unknown
                # or already used".
                try:
                    await storage.delete_chat_message_by_id(message_id)
                except Exception:
                    logger.warning(
                        "Could not delete the evicted issue preview %s for %s",
                        message_id,
                        username,
                        exc_info=True,
                    )
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "No issue was drafted: this account proposed too many "
                        "issues at once, so this preview was replaced by a newer "
                        "one. Propose the issue again."
                    ),
                )
            draft["watermark"] = message_id
        except BaseException:
            # Without the recorded preview there is nothing to consent to, so the
            # draft must not linger as a code the user never saw.
            _chat_issue_drafts.pop(draft_id, None)
            raise
    return draft_id, code, preview


async def _consume_issue_draft(
    confirmation_id: str,
    *,
    code: str,
    username: str,
    target: Literal["github", "jira"],
    title: str,
    body: str,
    destination: dict[str, str],
    attachment_manifest: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Claim a draft for this caller, once, or refuse with the next step.

    This is the consent gate, and consent is something the model cannot supply:
    a create call without a live draft of its own files nothing, the code must
    match the one the server posted, and a chat draft is only live once a
    USER-authored message newer than the server's own consent message carries
    the code. A model that proposes and creates in one turn therefore gets a
    refusal naming the step it skipped. The draft also binds the destination, so
    an approved "this text for this repo" cannot authorise another repo, run or
    Jira project.

    The claim is atomic: the draft is popped before the first ``await``, so of
    two concurrent creates with the same id exactly one wins it and the other
    reads it as already used. A refusal OR a failure while checking the claim
    hands it back (:func:`_release_issue_draft`) — only a create that files
    something, or a failure after it (:func:`create_chat_issue`), spends it.
    Returns the claimed draft.
    """
    propose = (
        "call propose_tracker_issue first, show the user the preview and file "
        "only after they approve it"
    )
    if not confirmation_id:
        raise HTTPException(
            status_code=400,
            detail=(
                "No issue was filed: a confirmation id is required. To file an "
                f"issue, {propose}. Creating without a confirmation id always "
                "fails."
            ),
        )
    draft = _chat_issue_drafts.pop(confirmation_id, None)
    expired = draft is not None and draft["expires_at"] <= _time.monotonic()
    if draft is None or expired:
        raise HTTPException(
            status_code=400,
            detail=(
                "No issue was filed: that confirmation id is unknown, expired "
                f"or already used. To file the issue, {propose} again."
            ),
        )
    try:
        _require_draft_matches(
            draft,
            code=code,
            username=username,
            target=target,
            title=title,
            body=body,
            destination=destination,
            propose=propose,
            attachment_manifest=attachment_manifest,
        )
        if draft["conversation"] and not await _user_replied_with_code(
            conversation=draft["conversation"],
            username=username,
            code=draft["code"],
            after_id=draft["watermark"],
        ):
            # The structural half: the code alone proves nothing, because the
            # model reads it in the proposal result. Only a stored USER message
            # newer than the server's own preview counts.
            raise HTTPException(
                status_code=400,
                detail=(
                    "No issue was filed: nobody confirmed this draft — "
                    f"{_CONFIRM_STEP}. Show the user the preview and wait for "
                    "that reply before calling create again; you cannot confirm "
                    "it for them."
                ),
            )
    except BaseException:
        # A refused or failed attempt is not a use: a code mismatch, an
        # unanswered confirmation and a storage read that raised all hand the
        # draft back, so it is still retryable and the user need not approve
        # the same text again. Re-raised unchanged either way.
        _release_issue_draft(confirmation_id, draft)
        raise
    return draft


def _require_draft_matches(
    draft: dict[str, Any],
    *,
    code: str,
    username: str,
    target: Literal["github", "jira"],
    title: str,
    body: str,
    destination: dict[str, str],
    propose: str,
    attachment_manifest: list[dict[str, Any]] | None = None,
) -> None:
    """Refuse a claim whose caller, code, text or destination is not the draft's.

    Echoing the title and body EXACTLY is required on purpose: that is what
    binds the filed text to the approved text, so a paraphrase is refused and
    has to be proposed and approved again. The draft is process state (a restart
    drops it), but the proposal id, the code and the exact text stay in the
    chat's consent message, so a rebuilt AI session can still read them back from
    the history.
    """
    if draft["username"] != username:
        # Never a 404 and never a success: the id is real but not this caller's.
        raise HTTPException(
            status_code=400,
            detail=(
                "No issue was filed: that confirmation id belongs to another "
                f"account. To file an issue, {propose} for this account."
            ),
        )
    if (code or "").strip().upper() != draft["code"]:
        raise HTTPException(
            status_code=400,
            detail=(
                "No issue was filed: the confirmation code is missing or does "
                f"not match this draft. To file the issue, {propose} and pass "
                f"the code it returned — {_CONFIRM_STEP}."
            ),
        )
    if (
        draft["target"] != target
        or draft["title"] != title
        or draft["body"] != body
        or draft["destination"] != destination
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "No issue was filed: the title, body, tracker or destination "
                "(repo, run or Jira project) differ from what the user was "
                f"shown. To file the edited issue, {propose} again and approve "
                "the new preview."
            ),
        )
    if draft.get("attachment_manifest", []) != list(attachment_manifest or []):
        raise HTTPException(
            status_code=400,
            detail=(
                "No issue was filed: the attachments (count, order, names or "
                "byte contents) differ from the approved draft. Propose the "
                "issue again to change attachments."
            ),
        )


def _build_attachment_manifest(
    validated: list[issue_attachments.ValidatedAttachment],
) -> list[dict[str, Any]]:
    return [
        {
            "filename": item.display_name,
            "media_type": item.media_type,
            "size_bytes": len(item.data),
            "sha256": item.sha256,
        }
        for item in validated
    ]


async def _resolve_attachment_owner_id(username: str) -> int:
    """Resolve active immutable ``users.id`` for file-bearing creates (R1/R5)."""
    user_row = await storage.get_user_by_username(username) if username else None
    owner_id = user_row.get("id") if user_row else None
    if (
        not user_row
        or type(owner_id) is not int
        or owner_id <= 0
        or user_row.get("disabled")
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Issue attachments require an active user profile; bootstrap or "
                "unregistered identities may only submit text issues."
            ),
        )
    return owner_id


_CHAT_TOOL_ATTACHMENT_REFUSAL = (
    "Chat model tools cannot attach files or read local paths; use the report "
    "dialog, feedback dialog, or rootcoz CLI --attach instead."
)
_CHAT_TOOL_REJECTED_FIELD_SET = frozenset(CHAT_TOOL_REJECTED_FIELDS)
_CHAT_TOOL_BODY_ONLY_REJECTED_FIELDS = _CHAT_TOOL_REJECTED_FIELD_SET - {"attachments"}


async def _reject_model_chat_tool_attachments(
    request: Request,
    attachments: Sequence[IssueAttachmentUpload],
    *,
    conversation: str = "",
) -> None:
    is_chat_tool = request.headers.get("x-rootcoz-chat-tool") == "1"
    if not is_chat_tool and not conversation:
        return
    raw_body: Any = None
    with contextlib.suppress(Exception):
        raw_body = await request.json()
    raw_keys = set(raw_body.keys()) if isinstance(raw_body, dict) else set()
    if is_chat_tool:
        rejected_hdr = request.headers.get(
            "x-rootcoz-chat-tool-rejected", CHAT_TOOL_REJECTED_TEMPLATE
        )
        if (
            attachments
            or rejected_hdr != CHAT_TOOL_REJECTED_TEMPLATE
            or bool(raw_keys & _CHAT_TOOL_REJECTED_FIELD_SET)
        ):
            logger.info(
                "Rejected chat tool attachment/path parameter on %s",
                request.url.path,
            )
            raise HTTPException(status_code=400, detail=_CHAT_TOOL_ATTACHMENT_REFUSAL)
    if conversation and (
        attachments or bool(raw_keys & _CHAT_TOOL_BODY_ONLY_REJECTED_FIELDS)
    ):
        logger.info(
            "Rejected conversation-bound attachment/path parameter on %s",
            request.url.path,
        )
        raise HTTPException(status_code=400, detail=_CHAT_TOOL_ATTACHMENT_REFUSAL)


_JIRA_ATTACHMENT_PER_FILE_TIMEOUT_SECONDS = 30.0
_JIRA_ATTACHMENTS_TOTAL_TIMEOUT_SECONDS = 65.0


async def _create_issue_from_text(
    target: Literal["github", "jira"],
    title: str,
    body: str,
    *,
    username: str,
    settings: Settings,
    github_token: str = "",
    jira_token: str = "",
    jira_email: str = "",
    jira_sa_token: str = "",
    jira_project_key: str = "",
    jira_security_level: str = "",
    jira_issue_type: str = "Bug",
    github_repo_url: str = "",
    via: str = "rootcoz",
    subject: str = "bug report",
    pre_check: Callable[[], Awaitable[Any]] | None = None,
    attachments: list[IssueAttachmentUpload] | None = None,
    job_id: str = "",
    labels: list[str] | None = None,
    attribution: AiProvenance | None = None,
    repo_setting: str = "TESTS_REPO_URL",
) -> dict[str, Any]:
    """File one tracker issue from an already-written title and body.

    The one create sequence in the codebase: the enable gate, the credential
    gate, target resolution, the create call with attribution and the refusal
    mapping live here, so the report endpoints and chat cannot drift apart.

    Every credential is the caller's account token, resolved by the caller and
    passed in; this function never reads a deployment credential and the request
    body never carries one.

    Args:
        target: Which tracker to write to.
        title: Issue title.
        body: Issue body, without the attribution footer (added here).
        username: The caller, for the attribution footer.
        settings: Effective settings, used to resolve the repo / project key.
        github_repo_url: The GitHub repo the caller is allowed to file in;
            ``""`` means the deployment's own ``TESTS_REPO_URL``.
        via: How the issue was produced (``rootcoz``, ``rootcoz chat``).
        subject: What the caller submitted, for the refusal wording.
        pre_check: Runs after the gates and before the create call — the report
            path uses it to reject an unknown test name without filing an
            issue.

    Returns:
        The created issue payload (``url``/``title`` plus ``number`` for GitHub
        or ``key`` for Jira).
    """
    github = target == "github"
    label = "GitHub" if github else "Jira"
    # The shared gate answers: the enable 403, the administrator sentence for a
    # server-side cause, the re-save sentence for this caller's rejected
    # credential, and the account-side 400 only for a genuine missing token.
    # ``github_repo_available`` stays True here: this function resolves its
    # destination itself, a step later, and its own refusal names it.
    await _require_tracker_can_file(
        target,
        settings,
        {
            "github_token": github_token,
            "jira_token": jira_token,
            # The email must be carried: it is what pins ``basic`` for a Cloud
            # caller, and without it that caller's credential would be answered
            # "re-save it" on a deployment that files it correctly.
            "jira_email": jira_email,
            "jira_sa_token": jira_sa_token,
        },
        username=username,
    )
    if not github:
        # Effective settings first: the user's credential pins the auth method,
        # so the connection and the project key are resolved against the
        # EFFECTIVE settings — a user credential can satisfy a method the
        # server's own secret cannot.
        effective_jira_settings = _build_effective_jira_settings(
            settings,
            jira_token,
            jira_email,
            jira_project_key,
            user_jira_sa_token=jira_sa_token,
        )

    if pre_check is not None:
        await pre_check()

    effective_attribution = (
        attribution if attribution is not None else AiProvenance(ai_used=True)
    )

    tests_repo_url = ""
    if github:
        tests_repo_url = github_repo_url or _resolve_github_repo_url(settings)
        if not tests_repo_url:
            raise HTTPException(
                status_code=400,
                detail=(
                    "No test repository URL available: this server has no "
                    "TESTS_REPO_URL configured and the job was analyzed without "
                    "tests_repo_url, so there is nowhere to file the issue."
                ),
            )
    else:
        if not effective_jira_settings.jira_project_key:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Jira project key is required. Provide it in the"
                    " request or configure JIRA_PROJECT_KEY on the server."
                ),
            )
    named_repo = _github_repo_slug(github_repo_url)

    def _build_body(attachment_rows: list[dict[str, Any]], base_url: str = "") -> str:
        text = body
        if username:
            text += (
                f"\n\n---\n_Reported by: {username} via {via}_"
                if github
                else f"\n\n----\nReported by: {username} via {via}"
            )
        if attachment_rows:
            text += issue_attachments.attachments_section(
                attachment_rows, base_url, tracker=target
            )
        if github:
            text = apply_ai_attribution(text, effective_attribution)
        return text

    if not attachments:
        issue_body = _build_body([])
        try:
            if github:
                result = await create_github_issue(
                    title=title,
                    body=issue_body,
                    repo_url=tests_repo_url,
                    github_token=github_token.strip(),
                    labels=labels,
                    attribution=effective_attribution,
                )
            else:
                result = await create_jira_bug(
                    title=title,
                    body=issue_body,
                    connection=resolve_jira_connection(effective_jira_settings),
                    project_key=jira_project_key
                    or effective_jira_settings.jira_project_key
                    or "",
                    security_level=jira_security_level,
                    issue_type=jira_issue_type,
                )
        except _ISSUE_CREATE_REFUSALS as exc:
            raise _map_create_refusal(
                target,
                exc,
                subject=subject,
                repo=named_repo,
                repo_setting=repo_setting,
            ) from exc

        issue_url = _require_tracker_url(result, label)
        if github:
            return {
                "url": issue_url,
                "number": result.get("number", 0),
                "key": "",
                "repo": _github_repo_slug(tests_repo_url),
                "title": title,
            }
        return {
            "url": issue_url,
            "key": result.get("key", ""),
            "jira_project": jira_project_key
            or effective_jira_settings.jira_project_key,
            "title": title,
        }

    # File-bearing create orchestration (shared across report, chat, feedback).
    base_url = _require_attachment_base_url(settings)
    try:
        validated = issue_attachments.validate_attachments(attachments)
    except issue_attachments.IssueAttachmentRejected as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    owner_id = await _resolve_attachment_owner_id(username)
    if job_id and not _canonical_uuid(job_id):
        raise HTTPException(
            status_code=400,
            detail="Attachments on a run require a valid canonical job UUID.",
        )

    jira_conn: JiraConnection | None = None
    try:
        if github:
            parse_github_repo_url(tests_repo_url)
        else:
            jira_conn = resolve_jira_connection(effective_jira_settings)
            require_caller_connection(jira_conn)
    except _ISSUE_CREATE_REFUSALS as exc:
        raise _map_create_refusal(
            target,
            exc,
            subject=subject,
            repo=named_repo,
            repo_setting=repo_setting,
        ) from exc

    scope_keys = [f"owner:{owner_id}", *([f"job:{job_id}"] if job_id else [])]
    async with _hold_attachment_scope_locks(*scope_keys):
        try:
            reserved_rows = await storage.reserve_issue_attachments(
                validated,
                owner_id=owner_id,
                job_id=job_id,
                tracker=target,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        submission_id = str(reserved_rows[0]["submission_id"])
        _in_flight_attachment_submissions.add(submission_id)
        try:
            await issue_attachments.store(reserved_rows, validated)
        finally:
            _in_flight_attachment_submissions.discard(submission_id)

        if not await storage.is_active_user_id(owner_id) or (
            job_id and await storage.get_result(job_id) is None
        ):
            await issue_attachments.delete_stored(reserved_rows)
            raise HTTPException(
                status_code=400,
                detail="Attachment owner or analysis run was removed before issue creation.",
            )

        issue_body = _build_body(reserved_rows, base_url)

    # Release attachment scope locks before calling the external tracker so a slow
    # GitHub/Jira response cannot block job deletion, retention chunks, user
    # deletion, or other file-bearing creates on the same scope.
    try:
        try:
            if github:
                result = await create_github_issue(
                    title=title,
                    body=issue_body,
                    repo_url=tests_repo_url,
                    github_token=github_token.strip(),
                    labels=labels,
                    attribution=effective_attribution,
                )
            else:
                assert jira_conn is not None
                result = await create_jira_bug(
                    title=title,
                    body=issue_body,
                    connection=jira_conn,
                    project_key=jira_project_key
                    or effective_jira_settings.jira_project_key
                    or "",
                    security_level=jira_security_level,
                    issue_type=jira_issue_type,
                )
        except _ISSUE_CREATE_REFUSALS as exc:
            raise _map_create_refusal(
                target,
                exc,
                subject=subject,
                repo=named_repo,
                repo_setting=repo_setting,
            ) from exc
        issue_url = _require_tracker_url(result, label)
    except BaseException as exc:
        if not _create_may_have_filed(exc):
            async with _hold_attachment_scope_locks(*scope_keys):
                await issue_attachments.delete_stored(reserved_rows)
        else:
            logger.warning(
                "Retaining %d hosted attachment(s) after ambiguous %s create outcome",
                len(reserved_rows),
                target,
            )
        raise

    # Issue is now known-created; native Jira upload failures never undo or fail the 201.
    file_summaries: list[IssueAttachmentFileSummary] = []
    if github:
        file_summaries = [
            IssueAttachmentFileSummary(
                filename=row["display_name"],
                id=row["id"],
                delivery="hosted",
                reason="hosted",
            )
            for row in reserved_rows
        ]
    else:
        assert jira_conn is not None
        issue_key = str(result.get("key", ""))
        try:
            async with asyncio.timeout(_JIRA_ATTACHMENTS_TOTAL_TIMEOUT_SECONDS):
                for row, item in zip(reserved_rows, validated, strict=True):
                    try:
                        async with asyncio.timeout(
                            _JIRA_ATTACHMENT_PER_FILE_TIMEOUT_SECONDS
                        ):
                            outcome = await add_jira_attachment(
                                jira_conn,
                                issue_key,
                                item.display_name,
                                item.data,
                                item.media_type,
                            )
                    except TimeoutError:
                        logger.warning(
                            "Jira attachment upload exceeded %.1fs per-file deadline for %s; marking outcome unknown",
                            _JIRA_ATTACHMENT_PER_FILE_TIMEOUT_SECONDS,
                            issue_key,
                        )
                        outcome = "native_outcome_unknown"
                    except Exception:
                        logger.warning(
                            "Unexpected error during Jira attachment upload; marking outcome unknown",
                            exc_info=True,
                        )
                        outcome = "native_outcome_unknown"
                    if outcome == "native_attached":
                        delivery: Literal[
                            "hosted",
                            "native_and_hosted",
                            "fallback_only",
                            "native_outcome_unknown",
                        ] = "native_and_hosted"
                    elif outcome == "native_outcome_unknown":
                        delivery = "native_outcome_unknown"
                    else:
                        delivery = "fallback_only"
                    file_summaries.append(
                        IssueAttachmentFileSummary(
                            filename=row["display_name"],
                            id=row["id"],
                            delivery=delivery,
                            reason=outcome,
                        )
                    )
        except TimeoutError:
            remaining_rows = reserved_rows[len(file_summaries) :]
            if remaining_rows:
                logger.warning(
                    "Jira attachment upload loop exceeded %.1fs total deadline for %s; marking %d remaining file(s) outcome unknown",
                    _JIRA_ATTACHMENTS_TOTAL_TIMEOUT_SECONDS,
                    issue_key,
                    len(remaining_rows),
                )
                for row in remaining_rows:
                    file_summaries.append(
                        IssueAttachmentFileSummary(
                            filename=row["display_name"],
                            id=row["id"],
                            delivery="native_outcome_unknown",
                            reason="native_outcome_unknown",
                        )
                    )

    summary = IssueAttachmentSummary(
        count=len(reserved_rows),
        types=sorted({item.media_type for item in validated}),
        native_attached=sum(
            1 for f in file_summaries if f.delivery == "native_and_hosted"
        ),
        linked=len(reserved_rows),
        failed_count=(
            0
            if github
            else sum(1 for f in file_summaries if f.delivery != "native_and_hosted")
        ),
        files=file_summaries,
    )
    logger.info(
        "Created %s issue with attachments: count=%d native=%d linked=%d failed=%d",
        target,
        summary.count,
        summary.native_attached,
        summary.linked,
        summary.failed_count,
    )
    if github:
        return {
            "url": issue_url,
            "number": result.get("number", 0),
            "key": "",
            "repo": _github_repo_slug(tests_repo_url),
            "title": title,
            "attachments": summary.model_dump(mode="json"),
        }
    return {
        "url": issue_url,
        "key": result.get("key", ""),
        "jira_project": jira_project_key or effective_jira_settings.jira_project_key,
        "title": title,
        "attachments": summary.model_dump(mode="json"),
    }


def _known_created_bookkeeping_error(
    label: str, issue_url: str, exc: Exception
) -> HTTPException:
    """Preserve a known-created issue URL if post-create bookkeeping fails."""
    logger.warning(
        "Post-create bookkeeping failed after %s issue %s was created",
        label,
        issue_url,
        exc_info=exc,
    )
    err = HTTPException(
        status_code=502,
        detail=(
            f"{label} issue was already created at {issue_url}, so do not "
            "submit it again (post-create bookkeeping failed)."
        ),
    )
    err.issue_may_exist = True
    return err


def _attachment_refusal_audit_details(
    attachments: Sequence[IssueAttachmentUpload],
) -> dict[str, Any]:
    """Safe count/type-only attachment audit fields for refused/failed attempts."""
    if not attachments:
        return {}
    details: dict[str, Any] = {"attachment_count": len(attachments)}
    with contextlib.suppress(issue_attachments.IssueAttachmentRejected):
        validated = issue_attachments.validate_attachments(list(attachments))
        details["attachment_types"] = sorted({item.media_type for item in validated})
    return details


@app.post(
    "/results/{job_id}/create-github-issue",
    status_code=201,
    operation_id="createGithubIssueEndpoint",
)
async def create_github_issue_endpoint(
    job_id: str,
    body: CreateIssueRequest,
    request: Request,
    settings: Settings = _SETTINGS_DEP,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Create a GitHub issue from a failure analysis."""
    username = auth_principal.get_principal(request).username
    safe_job = job_id if _is_audit_safe_job_id(job_id) else ""
    refusal_msg = (
        f"User '{username}' was refused a GitHub issue for job {safe_job}"
        if safe_job
        else f"User '{username}' was refused a GitHub issue"
    )
    try:
        _require_reviewer(request)
        _check_allow_list(request)
        logger.debug(
            "POST /results/%s/create-github-issue: test_name=%s",
            safe_job or "<invalid>",
            body.test_name,
        )
        user_tokens = await storage.get_user_tokens(username)
        github_token = user_tokens.get("github_token", "") or ""
        _debug_credential_source("github", bool(github_token))
        result = await _create_issue_from_text(
            "github",
            body.title,
            body.body,
            username=username,
            settings=settings,
            github_token=github_token,
            pre_check=lambda: _load_effective_failure(
                job_id, body.test_name, body.child_job_name, body.child_build_number
            ),
            attachments=body.attachments,
            job_id=job_id,
        )
    except HTTPException as exc:
        ref_details: dict[str, Any] = {
            "tracker": "github",
            **_attachment_refusal_audit_details(body.attachments),
        }
        upstream_status = _upstream_status(exc)
        if upstream_status is not None:
            ref_details["upstream_status"] = upstream_status
        await _record_refused_attempt(
            action="issue.create",
            request=request,
            exc=exc,
            message=refusal_msg,
            target_type="job",
            target_id=safe_job,
            details=ref_details,
        )
        raise
    except Exception:
        await _record_failed_attempt(
            action="issue.create",
            request=request,
            message=refusal_msg,
            target_type="job",
            target_id=safe_job,
            details={
                "tracker": "github",
                **_attachment_refusal_audit_details(body.attachments),
            },
        )
        raise

    issue_url = result["url"]
    comment_id = await _add_tracker_comment(
        "GitHub Issue", job_id, body, result, username, tracked_type="github"
    )

    await record_audit(
        action="issue.create",
        actor=username,
        message=(
            f"User '{username}' created GitHub issue {issue_url} for job {safe_job}"
            if safe_job
            else f"User '{username}' created GitHub issue {issue_url}"
        ),
        target_type="job",
        target_id=safe_job or None,
        details=_filed_issue_details("github", result, test_name=body.test_name),
        request=request,
    )

    return strip_sensitive_from_response({**result, "comment_id": comment_id})


@app.post(
    "/results/{job_id}/create-jira-bug",
    status_code=201,
    operation_id="createJiraBugEndpoint",
)
async def create_jira_bug_endpoint(
    job_id: str,
    body: CreateIssueRequest,
    request: Request,
    settings: Settings = _SETTINGS_DEP,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Create a Jira bug from a failure analysis."""
    username = auth_principal.get_principal(request).username
    safe_job = job_id if _is_audit_safe_job_id(job_id) else ""
    refusal_msg = (
        f"User '{username}' was refused a Jira issue for job {safe_job}"
        if safe_job
        else f"User '{username}' was refused a Jira issue"
    )
    try:
        _require_reviewer(request)
        _check_allow_list(request)
        logger.debug(
            "POST /results/%s/create-jira-bug: test_name=%s",
            safe_job or "<invalid>",
            body.test_name,
        )
        user_tokens = await storage.get_user_tokens(username)
        jira_token = user_tokens.get("jira_token", "") or ""
        jira_sa_token = user_tokens.get("jira_sa_token", "") or ""
        _debug_credential_source("jira", bool(jira_token or jira_sa_token))
        result = await _create_issue_from_text(
            "jira",
            body.title,
            body.body,
            username=username,
            settings=settings,
            jira_token=jira_token,
            jira_email=user_tokens.get("jira_email", "") or "",
            jira_sa_token=jira_sa_token,
            jira_project_key=body.jira_project_key,
            jira_security_level=body.jira_security_level,
            jira_issue_type=body.jira_issue_type,
            pre_check=lambda: _load_effective_failure(
                job_id, body.test_name, body.child_job_name, body.child_build_number
            ),
            attachments=body.attachments,
            job_id=job_id,
        )
    except HTTPException as exc:
        is_deployment_denial = isinstance(
            exc.__cause__, JiraDeploymentCredentialRefused
        )
        att_details = _attachment_refusal_audit_details(body.attachments)
        if is_deployment_denial and not att_details:
            ref_details: dict[str, Any] | None = None
        else:
            ref_details = {"tracker": "jira", **att_details}
            upstream_status = _upstream_status(exc)
            if upstream_status is not None and not is_deployment_denial:
                ref_details["upstream_status"] = upstream_status
        await _record_refused_attempt(
            action="issue.create",
            request=request,
            denied=is_deployment_denial,
            exc=exc,
            message=refusal_msg,
            target_type="job",
            target_id=safe_job,
            details=ref_details,
        )
        raise
    except Exception:
        await _record_failed_attempt(
            action="issue.create",
            request=request,
            message=refusal_msg,
            target_type="job",
            target_id=safe_job,
            details={
                "tracker": "jira",
                **_attachment_refusal_audit_details(body.attachments),
            },
        )
        raise

    issue_url = result["url"]
    comment_id = await _add_tracker_comment(
        "Jira Bug", job_id, body, result, username, tracked_type="jira"
    )

    await record_audit(
        action="issue.create",
        actor=username,
        message=(
            f"User '{username}' created Jira issue {issue_url} for job {safe_job}"
            if safe_job
            else f"User '{username}' created Jira issue {issue_url}"
        ),
        target_type="job",
        target_id=safe_job or None,
        details=_filed_issue_details("jira", result, test_name=body.test_name),
        request=request,
    )

    return strip_sensitive_from_response({**result, "comment_id": comment_id})


def _filed_issue_details(
    tracker: str, result: dict[str, Any], **details: Any
) -> dict[str, Any]:
    """``details`` for a filed issue, naming the subject: ``url`` and its place.

    The URL is what a reader clicks to reach the issue the row is about, so a
    success row carries it; the issue's own title and body never do. Every
    tracker also records the destination its create call used (``repo`` for
    GitHub, ``jira_project``/``site`` for Jira), so the row is still readable
    when the link itself does not survive. The Jira identifier is ``key``
    (``_AUDIT_SAFE_DETAIL_KEYS``), never ``issue_key``: a detail named ``*_key``
    is dropped as credential-shaped by :func:`_redact_details`, and an issue key
    is not a credential.

    These details are best-effort decoration on an issue that is already filed:
    nothing here may raise, because the caller cannot undo a successful create.
    """
    url = str(result.get("url", ""))
    filed: dict[str, Any] = {
        "tracker": tracker,
        "result": "success",
        "url": url,
    }
    if tracker == "github":
        filed["number"] = result.get("number", 0)
        filed["repo"] = result.get("repo", "")
    else:
        filed["key"] = result.get("key", "")
        filed["jira_project"] = result.get("jira_project", "")
        # The site the link points at; userinfo never reaches the trail.
        filed["site"] = _audit_url_host(url)
    summary = result.get("attachments")
    if isinstance(summary, dict):
        filed["attachment_count"] = summary.get("count", 0)
        filed["attachment_types"] = list(summary.get("types") or [])
    if "job_id" in details and not _is_audit_safe_job_id(str(details["job_id"])):
        details["job_id"] = ""
    return {**details, **filed}


def _audit_url_host(url: str) -> str:
    """Host of ``url`` for an audit row; ``""`` when it cannot be parsed.

    A malformed site setting must not turn a filed issue into a failed request:
    the audit row is decoration on a create that already happened — hence the
    shared predicate, which answers ``None`` instead of raising.
    """
    parsed = _parse_valid_url(url, allowed_schemes=("http", "https"))
    return (parsed.hostname or "") if parsed is not None else ""


#: Shape a caller-typed value must have before a refusal row may store it as a
#: destination: a bare ``owner/name`` GitHub slug, and a Jira project key or id
#: (16 characters at most, short of the 24-character run the audit heuristic
#: scrubs). Anything else is only text the caller typed, and the destination
#: exemption — meant for a name this process resolved — must not cover it: a
#: bare 40-hex token is neither shape, so it is dropped, never stored verbatim.
_JIRA_PROJECT_KEY_RE = re.compile(r"\A(?:[A-Za-z][A-Za-z0-9_]{0,15}|[0-9]{1,10})\Z")


def _refused_issue_details(
    body: ChatIssueRequest | ChatIssueProposeRequest, tracker: str, step: str
) -> dict[str, Any]:
    """Audit details for a refused chat issue attempt: what and where, never the text.

    The job and the destination the caller asked for, so a refusal row names its
    subject; the draft's title and body are deliberately absent. ``repo`` and
    ``jira_project`` are exempt from the bare-run heuristic because they name a
    destination — an exemption the caller's own text must not enjoy, so a value
    is stored only when it is shaped like that destination and dropped
    otherwise. Raw input is what reaches here, and a pasted credential is not a
    repo slug.
    """
    return {
        "tracker": tracker,
        "result": "refused",
        "step": step,
        "job_id": body.job_id if _is_audit_safe_job_id(body.job_id) else "",
        "repo": (
            body.repo
            if tracker == "github" and _REPO_SLUG_RE.fullmatch(body.repo)
            else ""
        ),
        # Not ``jira_project_key``: a detail named ``*_key`` is dropped as
        # credential-shaped by ``_redact_details``, and a project key is not one.
        "jira_project": (
            body.jira_project_key
            if tracker == "jira"
            and _JIRA_PROJECT_KEY_RE.fullmatch(body.jira_project_key)
            else ""
        ),
        **_attachment_refusal_audit_details(body.attachments),
    }


async def _chat_issue_tracker_tokens(
    username: str,
    tracker: Literal["github", "jira"],
    settings: Settings,
) -> dict[str, str]:
    """The caller's own tokens, once the shared tracker gate says it can file.

    The gate is :func:`_chat_tracker_gate` — the same one the chat tool list
    reads — so a tool is advertised exactly when this endpoint would file.
    Credentials are always the caller's account row: there is no deployment
    fallback and no bootstrap-``admin`` exception. Access control
    (``_require_reviewer``/``_check_allow_list``) stays in each handler so it
    runs before anything else there.

    The repo question (``github_repo_available``) is deliberately not asked
    here: :func:`_chat_issue_github_repo` resolves this request's destination and
    refuses with a wording that names the run, the allow-list or
    ``TESTS_REPO_URL``, which a yes/no could not.
    """
    user_tokens = await storage.get_user_tokens(username)
    return await _require_tracker_can_file(
        tracker, settings, user_tokens, username=username
    )


async def _chat_issue_resolved_destination(
    request: Request,
    body: ChatIssueProposeRequest | ChatIssueRequest,
    settings: Settings,
    user_tokens: dict[str, str],
) -> tuple[dict[str, str], str]:
    """``(destination the issue would land in, GitHub repo URL)``, resolved now.

    Both steps resolve it from the same request and the same settings, so the
    preview states the real destination (an omitted ``repo`` is the run's test
    repo, or ``TESTS_REPO_URL`` for an admin's chat with no run; an omitted
    Jira project is the configured one) and the create call can only file in
    the one the user approved. A change to a default between the two steps
    therefore lands as a mismatch, not as a silently different destination.

    The refusals are the create call's own (this chat may not use that repo,
    nowhere to file, no Jira project), moved to the proposal so they arrive
    before the user is asked to approve anything.
    """
    if body.target == "github":
        repo_url = await _chat_issue_github_repo(request, body)
        # An empty ``repo_url`` stays empty: the create call falls back to
        # ``TESTS_REPO_URL`` itself, which is how a 404 knows that setting is the
        # repository in play and can name it.
        slug = _github_repo_slug(repo_url or _resolve_github_repo_url(settings))
        if not slug:
            raise _tracker_refusal("github", "no_repository")
        return (
            _issue_destination(target="github", repo=slug, job_id=body.job_id),
            repo_url,
        )
    effective = _build_effective_jira_settings(
        settings,
        user_tokens.get("jira_token", ""),
        user_tokens.get("jira_email", ""),
        user_jira_sa_token=user_tokens.get("jira_sa_token", ""),
    )
    project_key = body.jira_project_key or effective.jira_project_key
    if not project_key:
        raise HTTPException(
            status_code=400,
            detail=(
                "Jira project key is required. Provide it in the request or "
                "configure JIRA_PROJECT_KEY on the server."
            ),
        )
    return (
        _issue_destination(
            target="jira",
            jira_project_key=project_key,
            jira_security_level=body.jira_security_level,
            jira_issue_type=body.jira_issue_type,
        ),
        "",
    )


@app.post("/api/chat-issue/propose", status_code=201, operation_id="proposeChatIssue")
async def propose_chat_issue(
    request: Request,
    body: ChatIssueProposeRequest,
    settings: Settings = _SETTINGS_DEP,
) -> dict[str, Any]:
    """Draft a chat issue for the user to approve — files nothing.

    Step one of the two-step gate. The scrubbed title and body are kept under a
    single-use id for this caller together with the RESOLVED destination they
    were written for and a confirmation code; the returned ``preview`` states
    the tracker, that destination, the title and the code, and the same words
    are posted to the chat by the server, which is what the user is asked to
    approve. ``POST /api/chat-issue`` files that exact text only with a live id,
    the same code and a user message NEWER than that posted preview carrying the
    code — so an injected instruction cannot file an issue the user never saw,
    nor redirect an approved one.
    """
    username = auth_principal.get_principal(request).username
    tracker = body.target
    message = f"User '{username}' proposed a {tracker} issue from chat"
    try:
        # Inside the try on purpose: a viewer, an allow-list or a credential
        # refusal is an attempt the trail promises a row for — a proposal is the
        # half of the gate a chat model reaches most often.
        _require_reviewer(request)
        _check_allow_list(request)
        await _reject_model_chat_tool_attachments(
            request, body.attachments, conversation=body.conversation
        )
        if tracker == "github":
            _require_repo_slug(body.repo)
        user_tokens = await _chat_issue_tracker_tokens(username, tracker, settings)
        destination, _repo_url = await _chat_issue_resolved_destination(
            request, body, settings, user_tokens
        )
        manifest: list[dict[str, Any]] = []
        if body.attachments:
            _require_attachment_base_url(settings)
            await _resolve_attachment_owner_id(username)
            if body.job_id and not _canonical_uuid(body.job_id):
                raise HTTPException(
                    status_code=400,
                    detail="Attachments on a run require a valid canonical job UUID.",
                )
            try:
                validated_att = issue_attachments.validate_attachments(body.attachments)
            except issue_attachments.IssueAttachmentRejected as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            manifest = _build_attachment_manifest(validated_att)
        # Also inside: a full draft store (503) or a storage failure is an
        # attempt too, and the trail promises a row for every one of them.
        title = scrub_sensitive_data(body.title)
        issue_body = scrub_sensitive_data(body.body)
        confirmation_id, code, preview = await _store_issue_draft(
            username=username,
            target=tracker,
            title=title,
            body=issue_body,
            destination=destination,
            conversation=body.conversation,
            attachment_manifest=manifest,
        )
    except HTTPException as exc:
        logger.info("Chat issue draft refused for %s: %s", username, exc.detail)
        # The tracker and the destination asked for — never the draft text.
        await _record_refused_attempt(
            action="issue.create",
            request=request,
            message=message,
            target_type="chat",
            exc=exc,
            details=_refused_issue_details(body, tracker, "propose"),
        )
        raise
    except Exception:
        # A scrubbing or draft-storage failure is not a decision, but it is still
        # one attempt: record it, then let the caller see the same error.
        await _record_failed_attempt(
            action="issue.create",
            request=request,
            message=message,
            target_type="chat",
            details={"tracker": tracker},
        )
        raise
    logger.info(
        "Chat issue draft %s prepared for %s (%s, conversation=%r, "
        "destination=%s, %d chars)",
        confirmation_id,
        username,
        tracker,
        body.conversation,
        destination,
        len(issue_body),
    )
    return strip_sensitive_from_response(
        {
            "confirmation_id": confirmation_id,
            "confirmation_code": code,
            "target": tracker,
            "repo": destination.get("repo", ""),
            "destination": destination,
            "title": title,
            "body": issue_body,
            "preview": preview,
            "attachment_manifest": manifest,
            "expires_in_seconds": _ISSUE_DRAFT_TTL_SECONDS,
        }
    )


@app.post("/api/chat-issue", status_code=201, operation_id="createChatIssue")
async def create_chat_issue(
    request: Request,
    body: ChatIssueRequest,
    settings: Settings = _SETTINGS_DEP,
) -> dict[str, Any]:
    """Open a GitHub issue or Jira ticket from a chat conversation.

    The only tracker write reachable from chat, and it needs a ``confirmation_id``
    and ``confirmation_code`` from ``POST /api/chat-issue/propose``: the title,
    body and destination filed are the ones the user approved, and for a draft
    proposed in a chat the code only works once the USER has replied with it in
    that chat, so a model that proposes and creates in one turn files nothing.
    Credentials come from the caller's account row — never a deployment
    credential, and there is no bootstrap-``admin`` exception: a missing token is
    a followable 400 that the model relays to the user.
    """
    username = auth_principal.get_principal(request).username
    tracker = body.target
    message = f"User '{username}' created a {tracker} issue from chat"
    try:
        # Inside the try on purpose: a viewer or allow-list denial is an attempt
        # the docs promise a row for, and this endpoint has no other refusal path.
        _require_reviewer(request)
        _check_allow_list(request)
        await _reject_model_chat_tool_attachments(request, body.attachments)
        user_tokens = await _chat_issue_tracker_tokens(username, tracker, settings)
        title = scrub_sensitive_data(body.title)
        issue_body = scrub_sensitive_data(body.body)
        # Resolved exactly as the proposal resolved it, so the draft has to name
        # the same destination and the issue is filed where it was approved.
        destination, github_repo_url = await _chat_issue_resolved_destination(
            request, body, settings, user_tokens
        )
        manifest: list[dict[str, Any]] = []
        if body.attachments:
            try:
                validated_att = issue_attachments.validate_attachments(body.attachments)
            except issue_attachments.IssueAttachmentRejected as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            manifest = _build_attachment_manifest(validated_att)
        # The consent gate: without a live draft of its own and the user's reply,
        # nothing is filed.
        draft = await _consume_issue_draft(
            body.confirmation_id,
            code=body.confirmation_code,
            username=username,
            target=tracker,
            title=title,
            body=issue_body,
            destination=destination,
            attachment_manifest=manifest,
        )
        try:
            result = await _create_issue_from_text(
                tracker,
                title,
                issue_body,
                username=username,
                settings=settings,
                github_token=user_tokens.get("github_token", ""),
                jira_token=user_tokens.get("jira_token", ""),
                jira_email=user_tokens.get("jira_email", ""),
                jira_sa_token=user_tokens.get("jira_sa_token", ""),
                jira_project_key=destination.get("jira_project_key", ""),
                jira_security_level=destination.get("jira_security_level", ""),
                jira_issue_type=destination.get("jira_issue_type", "Bug"),
                github_repo_url=github_repo_url,
                via="rootcoz chat",
                subject="issue",
                attachments=body.attachments,
                job_id=body.job_id,
            )
        except Exception as exc:
            # An outage or a refusal is not a decision: the confirmation survives
            # so the user can retry it once the tracker is back, and only a filed
            # issue spends it. A timeout, or an answer that carried no issue url,
            # may already have filed it — that one spends the draft, because the
            # same code would otherwise file the issue twice without the user
            # approving a retry.
            if not _create_may_have_filed(exc):
                _release_issue_draft(body.confirmation_id, draft)
            raise
    except HTTPException as exc:
        details: dict[str, Any] = _refused_issue_details(body, tracker, "create")
        upstream_status = _upstream_status(exc)
        if upstream_status is not None:
            # The number that tells an outage from a lost token; never the
            # upstream message, which can echo the submitted text.
            details["upstream_status"] = upstream_status
        await _record_refused_attempt(
            action="issue.create",
            request=request,
            message=message,
            target_type="chat",
            exc=exc,
            details=details,
        )
        raise
    except Exception:
        # Anything else (a token row that will not decrypt, a storage failure)
        # is still one attempt: the chat trail promises a row per attempt.
        await _record_failed_attempt(
            action="issue.create",
            request=request,
            message=message,
            target_type="chat",
            details={"tracker": tracker},
        )
        raise

    # Never the body: the tracker, the repo, the outcome and the issue produced.
    await record_audit(
        action="issue.create",
        actor=username,
        message=f"{message}: {result['url']}",
        target_type="chat",
        target_id=None,
        details=_filed_issue_details(
            tracker,
            result,
            job_id=body.job_id,
        ),
        request=request,
    )
    return strip_sensitive_from_response(result)


_DOWNLOAD_AUDIT_DEDUPE_MAX = 4096
_download_audit_dedupe: OrderedDict[tuple[int | str, str, str], None] = OrderedDict()


def _should_record_download_audit(
    caller_key: int | str,
    attachment_id: str,
    outcome: str,
    row: Mapping[str, Any] | None = None,
) -> bool:
    """Bounded 4096-entry LRU dedupe keyed by (immutable caller id, issue submission, outcome)."""
    scope_id = (
        str(row.get("submission_id") or attachment_id)
        if row is not None
        else attachment_id
    )
    key = (caller_key, scope_id, outcome)
    if key in _download_audit_dedupe:
        _download_audit_dedupe.move_to_end(key)
        logger.debug(
            "Attachment download audit deduplicated: submission_or_id=%s outcome=%s",
            scope_id,
            outcome,
        )
        return False
    _download_audit_dedupe[key] = None
    while len(_download_audit_dedupe) > _DOWNLOAD_AUDIT_DEDUPE_MAX:
        _download_audit_dedupe.popitem(last=False)
    return True


async def _iter_attachment_stream(stream_file: BinaryIO) -> AsyncIterator[bytes]:
    """Stream chunks from *stream_file* and guarantee fd closure on completion or disconnect."""
    try:
        while True:
            chunk = await asyncio.to_thread(stream_file.read, 65536)
            if not chunk:
                break
            yield chunk
    finally:
        with contextlib.suppress(OSError):
            await asyncio.to_thread(stream_file.close)


@app.get(
    "/api/issue-attachments/{attachment_id}",
    operation_id="downloadIssueAttachment",
)
async def download_issue_attachment(
    attachment_id: str,
    request: Request,
) -> StreamingResponse:
    """Stream an authorised issue attachment from its checked regular-file fd."""
    if not _canonical_uuid(attachment_id):
        raise HTTPException(status_code=404, detail="Attachment not found")
    row = await storage.get_issue_attachment(attachment_id)
    if row is None or row.get("state") != "stored":
        raise HTTPException(status_code=404, detail="Attachment not found")

    username = auth_principal.get_principal(request).username
    is_admin = bool(auth_principal.get_principal(request).is_admin)
    role = auth_principal.get_principal(request).role
    caller_row = await storage.get_user_by_username(username) if username else None
    caller_key: int | str = (
        int(caller_row["id"]) if caller_row is not None else f"bootstrap:{username}"
    )

    base_audit_details = {
        "attachment_id": str(row["id"]),
        "media_type": str(row["media_type"]),
        "size_bytes": int(row["size_bytes"]),
        "tracker": str(row["tracker"]),
    }

    async def _deny(refused_kind: str) -> NoReturn:
        if _should_record_download_audit(caller_key, row["id"], "denied", row):
            await record_audit(
                action="issue_attachment.download",
                actor=username,
                message=(
                    f"User '{username}' was denied attachment {row['id']} "
                    f"({refused_kind})"
                ),
                target_type="issue_attachment",
                target_id=str(row["id"]),
                outcome="denied",
                details={**base_audit_details, "refused_kind": refused_kind},
                request=request,
            )
        raise HTTPException(status_code=404, detail="Attachment not found")

    if not username or role not in ("viewer", "reviewer", "operator", "admin"):
        await _deny("forbidden")
    if caller_row is not None and caller_row.get("disabled"):
        await _deny("account_disabled")

    job_id = str(row.get("job_id") or "")
    owner_id = int(row["owner_id"])
    if job_id:
        if await storage.get_result(job_id) is None:
            raise HTTPException(status_code=404, detail="Attachment not found")
    else:
        if not await storage.is_active_user_id(owner_id):
            raise HTTPException(status_code=404, detail="Attachment not found")
        if not is_admin and (caller_row is None or int(caller_row["id"]) != owner_id):
            await _deny("not_owner")

    try:
        stream_file = await asyncio.to_thread(issue_attachments.open_attachment, row)
    except (OSError, ValueError) as exc:
        logger.warning(
            "Attachment blob unavailable on download: attachment_id=%s errno=%s",
            row["id"],
            getattr(exc, "errno", None),
        )
        raise HTTPException(status_code=404, detail="Attachment not found") from None

    try:
        headers = {
            "Content-Disposition": issue_attachments.content_disposition(
                str(row["display_name"]), str(row["id"])
            ),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Length": str(row["size_bytes"]),
        }
        if _should_record_download_audit(caller_key, row["id"], "success", row):
            await record_audit(
                action="issue_attachment.download",
                actor=username,
                message=f"User '{username}' downloaded attachment {row['id']}",
                target_type="issue_attachment",
                target_id=str(row["id"]),
                outcome="success",
                details=base_audit_details,
                request=request,
            )
        return StreamingResponse(
            _iter_attachment_stream(stream_file),
            media_type=str(row["media_type"]),
            headers=headers,
            background=BackgroundTask(stream_file.close),
        )
    except BaseException:
        with contextlib.suppress(OSError):
            stream_file.close()
        raise


@app.delete(
    "/api/issue-attachments/{attachment_id}",
    operation_id="deleteIssueAttachment",
)
async def delete_issue_attachment(
    attachment_id: str,
    request: Request,
) -> dict[str, Any]:
    """Delete an issue attachment (uploader or admin) to free quota immediately."""
    username = auth_principal.get_principal(request).username
    safe_id = attachment_id if _canonical_uuid(attachment_id) else ""
    try:
        _check_allow_list(request)
    except HTTPException as exc:
        logger.debug(
            "DELETE /api/issue-attachments/%s refused by allow list for user=%s",
            safe_id or "<invalid>",
            username,
        )
        refusal_msg = (
            f"User '{username}' deleted attachment {safe_id}"
            if safe_id
            else f"User '{username}' deleted attachment"
        )
        await _record_refused_attempt(
            action="issue_attachment.delete",
            request=request,
            message=refusal_msg,
            target_type="issue_attachment",
            target_id=safe_id,
            exc=exc,
            details={"attachment_id": safe_id} if safe_id else None,
        )
        raise

    if not safe_id:
        raise HTTPException(status_code=404, detail="Attachment not found")
    row = await storage.get_issue_attachment(attachment_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Attachment not found")

    is_admin = bool(auth_principal.get_principal(request).is_admin)
    role = auth_principal.get_principal(request).role
    caller_row = await storage.get_user_by_username(username) if username else None

    job_id = str(row.get("job_id") or "")
    owner_id = int(row["owner_id"])
    base_audit_details: dict[str, Any] = {
        "attachment_id": str(row["id"]),
        "media_type": str(row["media_type"]),
        "size_bytes": int(row["size_bytes"]),
        "tracker": str(row["tracker"]),
        **({"job_id": job_id} if job_id else {}),
    }

    async def _deny_delete(refused_kind: str) -> NoReturn:
        await record_audit(
            action="issue_attachment.delete",
            actor=username,
            message=(
                f"User '{username}' was denied deleting attachment {row['id']} "
                f"({refused_kind})"
            ),
            target_type="issue_attachment",
            target_id=str(row["id"]),
            outcome="denied",
            details={**base_audit_details, "refused_kind": refused_kind},
            request=request,
        )
        raise HTTPException(status_code=404, detail="Attachment not found")

    if not username or role not in ("viewer", "reviewer", "operator", "admin"):
        await _deny_delete("forbidden")
    if caller_row is not None and caller_row.get("disabled"):
        await _deny_delete("account_disabled")
    if not is_admin:
        if caller_row is None or int(caller_row["id"]) != owner_id:
            await _deny_delete("not_owner")
        if not await storage.is_active_user_id(owner_id):
            await _deny_delete("inactive_owner")

    scope_keys = [
        f"owner:{owner_id}",
        *([f"job:{job_id}"] if job_id and _canonical_uuid(job_id) else []),
    ]
    async with _hold_attachment_scope_locks(*scope_keys):
        current_row = await storage.get_issue_attachment(attachment_id)
        if current_row is None:
            raise HTTPException(status_code=404, detail="Attachment not found")
        await storage.mark_issue_attachments_stored(
            [attachment_id], cleanup_pending=True
        )
        cleaned = await issue_attachments.unlink_attachment_row(current_row)
        if not cleaned:
            await record_audit(
                action="issue_attachment.delete",
                actor=username,
                message=f"Failed to delete attachment {current_row['id']}",
                target_type="issue_attachment",
                target_id=str(current_row["id"]),
                outcome="failure",
                details=base_audit_details,
                request=request,
            )
            raise HTTPException(status_code=500, detail="Failed to delete attachment")

    freed_bytes = int(current_row["size_bytes"])
    logger.info(
        "Deleted issue attachment %s (owner_id=%d, size_bytes=%d)",
        current_row["id"],
        owner_id,
        freed_bytes,
    )
    await record_audit(
        action="issue_attachment.delete",
        actor=username,
        message=f"User '{username}' deleted attachment {current_row['id']}",
        target_type="issue_attachment",
        target_id=str(current_row["id"]),
        outcome="success",
        details=base_audit_details,
        request=request,
    )
    return {
        "status": "deleted",
        "attachment_id": str(current_row["id"]),
        "freed_bytes": freed_bytes,
    }


def _detect_tracker_type(url: str) -> str:
    """Detect tracker type from URL string patterns.

    Returns ``'github'``, ``'jira'``, or ``''`` when unrecognized.
    String-only — no HTTP requests (SSRF-safe).
    """
    url_lower = url.lower()
    if "github.com" in url_lower:
        return "github"
    if "jira" in url_lower or "atlassian" in url_lower:
        return "jira"
    return ""


@app.put("/results/{job_id}/tracked-in", operation_id="setTrackedInEndpoint")
async def set_tracked_in_endpoint(
    job_id: str,
    body: SetTrackedInRequest,
    request: Request,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Add a tracked-in link for a failure.

    Reviewers+ can add tracked-in links. Use DELETE to remove.
    """
    _require_reviewer(request)
    _check_allow_list(request)
    logger.debug(f"PUT /results/{job_id}/tracked-in: test_name={body.test_name}")
    message = f"User '{auth_principal.get_principal(request).username}' linked '{body.test_name}' in job {job_id}"
    try:
        result = await get_result(job_id)
        if not result:
            raise HTTPException(status_code=404, detail="Job not found")

        # Auto-detect type from URL if not provided
        if not body.url:
            raise HTTPException(
                status_code=400,
                detail="URL is required. Use DELETE to remove links.",
            )

        tracked_type = body.type
        if not tracked_type:
            tracked_type = _detect_tracker_type(body.url)

        # The upsert keys on (job, test, scope, url): the same url again updates
        # an existing link, anything else adds one.
        existing_urls = {
            link["tracked_in_url"]
            for link in (
                await storage.get_tracked_in_for_scope(
                    job_id, body.child_job_name, body.child_build_number
                )
            ).get(body.test_name, [])
        }
        changed = "updated" if body.url in existing_urls else "added"

        link_id = await storage.add_tracked_in_link(
            job_id,
            body.test_name,
            body.url,
            tracked_type,
            child_job_name=body.child_job_name,
            child_build_number=body.child_build_number,
            tracked_by=auth_principal.get_principal(request).username,
        )
    except HTTPException as exc:
        await _record_refused_attempt(
            action="tracked_in.set",
            request=request,
            message=message,
            target_type="job",
            target_id=job_id,
            exc=exc,
            details={"test_name": body.test_name, "type": body.type},
        )
        raise

    await record_audit(
        action="tracked_in.set",
        actor=auth_principal.get_principal(request).username,
        message=message,
        target_type="job",
        target_id=job_id,
        details={
            "test_name": body.test_name,
            "type": tracked_type,
            "link_id": link_id,
            "changed": changed,
        },
        request=request,
    )
    return {
        "status": "ok",
        "id": link_id,
        "test_name": body.test_name,
        "tracked_in_url": body.url,
        "tracked_in_type": tracked_type,
        "tracked_in_by": auth_principal.get_principal(request).username,
    }


@app.get("/results/{job_id}/tracked-in", operation_id="getTrackedInEndpoint")
async def get_tracked_in_endpoint(
    job_id: str,
    request: Request,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Return tracked-in data for all failures in a job."""
    _require_reviewer(request)
    result = await get_result(job_id)
    if not result:
        raise HTTPException(status_code=404, detail="Job not found")
    tracked = await storage.get_tracked_in_for_job(job_id)
    return {"job_id": job_id, "tracked_in": tracked}


@app.delete(
    "/results/{job_id}/tracked-in/{link_id}", operation_id="deleteTrackedInEndpoint"
)
async def delete_tracked_in_endpoint(
    job_id: str,
    link_id: int,
    request: Request,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Delete a tracked-in link by ID.

    Creators can delete their own links. Admins can delete any link.
    """
    _require_reviewer(request)
    _check_allow_list(request)
    message = f"User '{auth_principal.get_principal(request).username}' removed a link in job {job_id}"
    link = await storage.get_tracked_in_link(link_id)
    try:
        if not link:
            raise HTTPException(status_code=404, detail="Link not found")
        if link.get("job_id") != job_id:
            raise HTTPException(status_code=404, detail="Link not found")
        if (
            not auth_principal.get_principal(request).is_admin
            and link["created_by"] != auth_principal.get_principal(request).username
        ):
            raise HTTPException(
                status_code=403,
                detail="You can only delete your own tracked links",
            )
        await storage.delete_tracked_in_link(link_id)
    except HTTPException as exc:
        await _record_refused_attempt(
            action="tracked_in.delete",
            request=request,
            message=message,
            target_type="job",
            target_id=job_id,
            exc=exc,
            details={"link_id": link_id},
        )
        raise

    await record_audit(
        action="tracked_in.delete",
        actor=auth_principal.get_principal(request).username,
        message=message,
        target_type="job",
        target_id=job_id,
        details={
            "link_id": link_id,
            "type": link.get("type", ""),
            "test_name": link.get("test_name", ""),
            "changed": "cleared",
        },
        request=request,
    )
    return {"status": "ok", "deleted_id": link_id}


async def _unreviewed_failure_count(
    job_id: str,
    result_data: dict[str, Any],
    *,
    child_job_name: str | None = None,
    child_build_number: int | None = None,
) -> int:
    """Count a job's failures that have no completed review.

    Shared review-completion check: the auto-push path and the manual push
    endpoints both gate on this. Each failure is resolved against its review
    identity — test name plus child-job scoping, via
    :func:`resolve_failure_review` (the same matching the report page and
    export context use) — so stale or unrelated review rows can never
    satisfy the gate, and a wildcard/exact-build review covers exactly the
    failures its scoping matches.

    With child parameters the count covers only the subtree that push
    exports (see :func:`_resolve_push_scope`), so a fully reviewed child is
    never blocked by an unreviewed sibling or parent.

    Args:
        job_id: Analysis job identifier.
        result_data: Stored result dict containing failures.
        child_job_name: Child job name when the push is child-scoped.
        child_build_number: Child build number for that child.

    Returns:
        Number of failures lacking a review.

    Raises:
        ValueError: Invalid child job parameters, or no such child.
    """
    scope_data, scope_job, scope_build = _resolve_push_scope(
        result_data, child_job_name, child_build_number
    )
    reviews = await storage.get_reviews_for_job(job_id)
    unreviewed = 0
    for failure, job_name, build_number in _iter_scoped_failures(
        scope_data, scope_job=scope_job, scope_build=scope_build
    ):
        test_name = failure.get("test_name", "")
        if not resolve_failure_review(reviews, test_name, job_name, build_number):
            unreviewed += 1
    if unreviewed:
        logger.debug(
            "Job %s scope %r has %d unreviewed failure(s)",
            job_id,
            scope_job or "whole job",
            unreviewed,
        )
    return unreviewed


# Exporter name → Settings field allowing manual pushes of unreviewed jobs.
# Unknown/future exporters have no entry, so they stay gated by default.
_UNREVIEWED_PUSH_TOGGLE_FIELDS: dict[str, str] = {
    ReportPortalClient.NAME: "rp_allow_unreviewed_push",
    DatadogExporter.NAME: "dd_allow_unreviewed_push",
}


def _allows_unreviewed_push(plugin_name: str, settings: Settings) -> bool:
    """Whether the named exporter may push jobs with unreviewed failures.

    Per-exporter escape hatch (``rp_allow_unreviewed_push`` /
    ``dd_allow_unreviewed_push``); exporters without a toggle are gated.
    """
    toggle_field = _UNREVIEWED_PUSH_TOGGLE_FIELDS.get(plugin_name)
    if not toggle_field:
        return False
    return bool(getattr(settings, toggle_field))


async def _gate_unreviewed_push(
    job_id: str,
    result_data: dict[str, Any],
    plugin_name: str,
    settings: Settings,
    *,
    child_job_name: str | None = None,
    child_build_number: int | None = None,
) -> None:
    """Reject a manual exporter push when the pushed scope has unreviewed failures.

    Raises:
        HTTPException: 400 for invalid child parameters, 409 when any
            failure in the pushed scope is unreviewed and the exporter's
            per-plugin toggle does not allow unreviewed pushes.
    """
    try:
        unreviewed = await _unreviewed_failure_count(
            job_id,
            result_data,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if unreviewed and not _allows_unreviewed_push(plugin_name, settings):
        scope = (
            f"child job '{child_job_name}' #{child_build_number}"
            if child_job_name
            else "job"
        )
        toggle = _UNREVIEWED_PUSH_TOGGLE_FIELDS.get(plugin_name)
        escape_hatch = (
            f" — an admin can allow this with {toggle.upper()}=true" if toggle else ""
        )
        logger.warning(
            "Blocking manual push to '%s' for job %s (%s): %d unreviewed failure(s)",
            plugin_name,
            job_id,
            scope,
            unreviewed,
        )
        raise HTTPException(
            status_code=409,
            detail=(
                f"{scope} has {unreviewed} unreviewed failure(s)"
                f" — review them before pushing{escape_hatch}"
            ),
        )


@app.post(
    "/results/{job_id}/push-reportportal",
    response_model=ReportPortalPushResult,
    operation_id="pushToReportportal",
)
async def push_to_reportportal(
    job_id: str,
    request: Request,
    child_job_name: str | None = Query(
        default=None, description="Child job name for pipeline child push"
    ),
    child_build_number: int | None = Query(
        default=None, description="Child build number for pipeline child push"
    ),
    settings: Settings = _SETTINGS_DEP,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Push rootcoz classifications into Report Portal test items.

    Finds the matching RP launch, matches failed items to rootcoz failures,
    and updates each item's defect type and comment.
    """
    _require_operator(request)
    _check_allow_list(request)
    username = auth_principal.get_principal(request).username
    # Sanitize control characters to prevent log forging (trusted-proxy
    # mode populates username from X-Forwarded-User with minimal validation)
    safe_username = _sanitize_control_chars(username)
    try:
        logger.info("RP push requested by '%s' for job %s", safe_username, job_id)
        if not settings.reportportal_enabled:
            raise HTTPException(
                status_code=400,
                detail="Report Portal integration is disabled or not configured",
            )

        stored = await get_result(job_id)
        if not stored or not stored.get("result"):
            raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

        result_data = stored["result"]

        await _gate_unreviewed_push(
            job_id,
            result_data,
            "reportportal",
            settings,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
        )

        try:
            push_result = await _execute_rp_push(
                job_id,
                result_data,
                settings,
                child_job_name=child_job_name,
                child_build_number=child_build_number,
                pushed_by=safe_username,
            )
            if push_result.get("error_type") == INVALID_STORED_FAILURES:
                errors = push_result.get("errors") or []
                detail = errors[0] if errors else push_result.get("message", "")
                raise HTTPException(
                    status_code=422, detail=detail or "Invalid stored failures"
                )
            outcome: Literal["success", "failure"] = (
                "failure" if push_result.get("errors") else "success"
            )
            await record_audit(
                action="export.push",
                actor=safe_username,
                message=(
                    f"Exporter push by '{safe_username}' for job {job_id},"
                    " plugin=reportportal"
                ),
                target_type="job",
                target_id=job_id,
                outcome=outcome,
                details={
                    "plugin": "reportportal",
                    "pushed": int(push_result.get("pushed") or 0),
                    "outcome": outcome,
                },
                request=request,
            )
            return push_result
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException as exc:
        # One row per attempt: a push that never reached the exporter still
        # says who tried what and why it stopped.
        await _record_refused_attempt(
            action="export.push",
            request=request,
            message=(
                f"Exporter push by '{safe_username}' for job {job_id},"
                " plugin=reportportal"
            ),
            target_type="job",
            target_id=job_id,
            exc=exc,
            details={"plugin": "reportportal"},
        )
        raise


@app.post(
    "/results/{job_id}/push/{plugin_name}",
    operation_id="pushToExporter",
)
async def push_to_exporter(
    job_id: str,
    request: Request,
    plugin_name: str = ApiPath(pattern=r"^[a-z][a-z0-9_-]{0,49}$"),
    child_job_name: str | None = Query(
        default=None, description="Child job name for pipeline child push"
    ),
    child_build_number: int | None = Query(
        default=None, description="Child build number for pipeline child push"
    ),
    settings: Settings = _SETTINGS_DEP,
    _job: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Push analysis results to an exporter plugin.

    Generic endpoint that dispatches to the named exporter.
    Requires operator role.
    """
    _require_operator(request)
    _check_allow_list(request)
    username = auth_principal.get_principal(request).username
    safe_username = _sanitize_control_chars(username)
    try:
        logger.info(
            "Exporter push requested by '%s' for job %s, plugin=%s",
            safe_username,
            job_id,
            plugin_name,
        )

        stored = await get_result(job_id)
        if not stored or not stored.get("result"):
            raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

        result_data = stored["result"]

        await _gate_unreviewed_push(
            job_id,
            result_data,
            plugin_name,
            settings,
            child_job_name=child_job_name,
            child_build_number=child_build_number,
        )

        try:
            context = await _build_export_context(
                job_id=job_id,
                result_data=result_data,
                settings=settings,
                child_job_name=child_job_name,
                child_build_number=child_build_number,
                pushed_by=safe_username,
                fetch_history=_exporter_needs_history_classifications([plugin_name]),
                fetch_tracked_in_links=_exporter_needs_tracked_in_links(
                    [plugin_name], settings
                ),
                analysis_timestamp=_stored_analysis_timestamp(stored),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            exporter = _create_exporter(plugin_name, settings)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (TimeoutError, OSError, TypeError, RuntimeError) as exc:
            # Constructor/transport failures are server-side, not client input.
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        try:
            with exporter:
                result = await exporter.push(context)
        except Exception as exc:
            # Guard against unexpected exporter failures leaking as raw 500s.
            # Expected error modes are already returned inside push() as a
            # failed ExporterResult; this catches genuinely unforeseen faults.
            logger.exception(
                "Exporter '%s' push raised unexpectedly for job %s",
                plugin_name,
                job_id,
            )
            raise HTTPException(
                status_code=502,
                detail=f"Exporter '{plugin_name}' failed unexpectedly",
            ) from exc

        outcome: Literal["success", "failure"] = (
            "success" if result.success else "failure"
        )
        await record_audit(
            action="export.push",
            actor=safe_username,
            message=(
                f"Exporter push by '{safe_username}' for job {job_id},"
                f" plugin={plugin_name}"
            ),
            target_type="job",
            target_id=job_id,
            outcome=outcome,
            details={
                "plugin": plugin_name,
                "pushed": int(result.details.get("pushed") or 0),
                "outcome": outcome,
            },
            request=request,
        )
        return {**result.details, "success": result.success, "message": result.message}
    except HTTPException as exc:
        # One row per attempt: a push that never reached the exporter still
        # says who tried what and why it stopped.
        await _record_refused_attempt(
            action="export.push",
            request=request,
            message=(
                f"Exporter push by '{safe_username}' for job {job_id},"
                f" plugin={plugin_name}"
            ),
            target_type="job",
            target_id=job_id,
            exc=exc,
            details={"plugin": plugin_name},
        )
        raise


def _rp_push_error_result(
    message: str,
    *,
    launch_id: int | None = None,
) -> dict[str, Any]:
    """Build a standard RP push failure response."""
    return {
        "pushed": 0,
        "unmatched": [],
        "errors": [message],
        "launch_id": launch_id,
    }


def _log_and_return_rp_error(
    user_msg: str,
    *,
    log_msg: str = "",
    job_name: str = "",
    build_number: int | str | None = None,
    jenkins_url: str = "",
    launch_id: int | None = None,
) -> dict[str, Any]:
    """Log an RP push error and return the standardised error dict.

    Centralises the repeated log-then-return pattern so each call-site
    is a single expression instead of a multi-line logger.error + return
    block.

    Args:
        user_msg: Short, user-facing error for the API response.
        log_msg: Detailed message for the server log.  Falls back to
            *user_msg* when empty.
    """
    detail = log_msg or user_msg
    if launch_id is not None:
        logger.error(
            f"RP push failed: {detail}, job='{job_name}' #{build_number}, launch_id={launch_id}"
        )
    elif jenkins_url:
        logger.error(
            f"RP push failed: {detail}, job='{job_name}' #{build_number}, jenkins_url='{jenkins_url}'"
        )
    elif build_number is not None:
        logger.error(f"RP push failed: {detail}, job='{job_name}' #{build_number}")
    else:
        logger.error(f"RP push failed: {detail}")
    return _rp_push_error_result(
        user_msg,
        launch_id=launch_id,
    )


def _rp_error_message(exc: Exception, operation: str) -> tuple[str, str]:
    """Build a short user-facing message and a detailed log message.

    Thin wrapper around :func:`rootcoz.exporters.reportportal.format_rp_error`
    kept for call-sites and unit tests in ``main``.
    """
    return format_rp_error(exc, operation)


def _stored_analysis_timestamp(stored: dict[str, Any]) -> int | None:
    """Unix timestamp of a stored job's analysis, or ``None`` when unknown.

    Prefers the completion time, then the analysis start, then job creation.
    SQLite ``CURRENT_TIMESTAMP`` values are UTC; naive strings are parsed
    as UTC so the timestamp is absolute.
    """
    for key in ("completed_at", "analysis_started_at", "created_at"):
        value = stored.get(key)
        if isinstance(value, datetime):
            dt = value if value.tzinfo else value.replace(tzinfo=UTC)
            return int(dt.timestamp())
        if isinstance(value, str) and value.strip():
            try:
                dt = datetime.fromisoformat(value.strip())
            except ValueError:
                continue
            dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
            return int(dt.timestamp())
    return None


async def _build_export_context(
    *,
    job_id: str,
    result_data: dict[str, Any],
    settings: Settings,
    child_job_name: str | None = None,
    child_build_number: int | None = None,
    pushed_by: str = "",
    fetch_history: bool = True,
    fetch_tracked_in_links: bool = True,
    analysis_timestamp: int | None = None,
) -> ExportContext:
    """Build an ExportContext from stored result data.

    Handles child job scoping, report URL, job metadata, history
    classifications, tracked-in links, and reviewer resolution.

    Args:
        job_id: The analysis job identifier.
        result_data: Stored result dict containing failures and Jenkins metadata.
        settings: Application settings.
        child_job_name: Optional child job name for scoped push.
        child_build_number: Optional child build number.
        pushed_by: Username of the user who triggered the push.
        fetch_history: When ``False``, skip the per-test history classification
            lookups (they hit the DB once per unique test name).  Set to
            ``False`` when no target exporter reads
            ``ExportContext.history_classifications`` — see
            :func:`_exporter_needs_history_classifications`.
        fetch_tracked_in_links: When ``False``, skip
            ``storage.get_tracked_in_for_scope``.  Set to ``False`` when no
            target exporter will read ``ExportContext.tracked_in_links`` —
            see :func:`_exporter_needs_tracked_in_links`.
        analysis_timestamp: Unix timestamp of the analysis, when the caller
            knows it (e.g. from the stored results row).  ``None`` lets
            exporters fall back to push time.

    Returns:
        Populated ExportContext.

    Raises:
        ValueError: Invalid child job parameters.
    """
    base_url = sanitize_http_href(_extract_base_url()).rstrip("/")
    report_url = f"{base_url}/results/{job_id}" if base_url else ""
    # The top-level job name, read before scoping replaces result_data with
    # the child subtree: it is the fallback key for the job metadata.
    parent_job_name = result_data.get("job_name", "")

    # Scope to child job when requested. The same resolver serves the push
    # gate, so a push can never be reviewed against a different subtree
    # than the one it exports.
    result_data, scope_job, scope_build = _resolve_push_scope(
        result_data, child_job_name, child_build_number
    )
    if scope_job and report_url:
        anchor = f"child-{_urlquote(scope_job, safe='')}-{scope_build}"
        report_url = f"{report_url}#{anchor}"

    failures_data = result_data.get("failures", [])

    # Declared job metadata (team/tier/version) travels on the context because
    # exporters never touch storage. A child-scoped push prefers the child's
    # own declaration and falls back to the parent job's, so a pipeline whose
    # children have no row of their own still exports its team. A row that
    # declares only labels is not a declaration — it must not shadow the
    # parent's team, so the fallback keys on the dimensions themselves.
    job_metadata: dict[str, Any] = {}
    for metadata_job in dict.fromkeys(
        name for name in (child_job_name, parent_job_name) if name
    ):
        try:
            row = await storage.get_job_metadata(metadata_job) or {}
        except Exception:
            logger.debug(
                "Failed to fetch job metadata for '%s'", metadata_job, exc_info=True
            )
            continue
        if any(row.get(dimension) for dimension in JOB_METADATA_DIMENSIONS):
            job_metadata = row
            break

    # Build history classifications, tracked-in links, and reviewer data
    history_classifications: dict[str, str] = {}
    tracked_in_data: dict[str, list[dict[str, Any]]] = {}
    reviewed_by: dict[str, str] = {}

    if failures_data:
        if fetch_history:
            seen: set[str] = set()
            test_names: list[str] = []
            for f in failures_data:
                if not isinstance(f, dict):
                    continue
                tn = f.get("test_name", "")
                if tn and tn not in seen:
                    seen.add(tn)
                    test_names.append(tn)

            scope_name = child_job_name or ""
            scope_build = child_build_number or 0
            classification_results = await run_parallel_with_limit(
                [
                    get_history_classification(job_id, name, scope_name, scope_build)
                    for name in test_names
                ]
            )
            for name, result in zip(test_names, classification_results, strict=True):
                if isinstance(result, BaseException):
                    logger.debug(
                        "Export: failed to fetch history classification"
                        " for test='%s', job_id='%s'",
                        name,
                        job_id,
                        exc_info=result,
                    )
                    continue
                if result:
                    history_classifications[name] = result

        if fetch_tracked_in_links:
            try:
                tracked_in_data = await storage.get_tracked_in_for_scope(
                    job_id,
                    child_job_name=child_job_name or "",
                    child_build_number=child_build_number or 0,
                )
            except Exception:
                logger.warning(
                    "Failed to fetch tracked-in links for export push, job_id=%s",
                    job_id,
                    exc_info=True,
                )

        try:
            reviews = await storage.get_reviews_for_job(job_id)
            scope_name = child_job_name or ""
            scope_build = child_build_number or 0
            for f in failures_data:
                if not isinstance(f, dict):
                    continue
                name = f.get("test_name", "")
                if not name or name in reviewed_by:
                    continue
                entry = resolve_failure_review(reviews, name, scope_name, scope_build)
                if entry:
                    safe = _sanitize_control_chars(entry["username"])
                    if safe:
                        reviewed_by[name] = safe
        except Exception:
            logger.debug("Failed to fetch reviews for job %s", job_id, exc_info=True)

        if reviewed_by:
            logger.debug("Export push reviewed_by for job %s: %s", job_id, reviewed_by)

    return ExportContext(
        job_id=job_id,
        job_name=result_data.get("job_name", ""),
        build_number=str(resolve_display_build_id(result_data)),
        jenkins_url=sanitize_http_href(
            str(result_data.get("build_url") or result_data.get("jenkins_url") or "")
        ),
        failures=failures_data,
        report_url=report_url,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
        pushed_by=pushed_by,
        history_classifications=history_classifications,
        tracked_in_links=tracked_in_data,
        reviewed_by=reviewed_by,
        analysis_timestamp=analysis_timestamp,
        job_metadata=job_metadata,
    )


# Exporter plugin classes by machine name, used to read static capabilities
# (e.g. ``needs_history_classifications``) without instantiating an exporter.
# Instance construction with per-exporter config validation lives in
# ``_create_exporter()``.
_EXPORTER_CLASSES: dict[str, type[Exporter]] = {
    ReportPortalClient.NAME: ReportPortalClient,
    DatadogExporter.NAME: DatadogExporter,
}


def _exporter_needs_history_classifications(plugin_names: Iterable[str]) -> bool:
    """Whether any named exporter consumes per-test history classifications.

    Lets the push pipeline skip the per-test, DB-backed history classification
    lookups in :func:`_build_export_context` when no target exporter will use
    them.  Unknown names are ignored here — :func:`_create_exporter` raises for
    them when the push is actually attempted.

    Args:
        plugin_names: Exporter identifiers to check.

    Returns:
        ``True`` if at least one known exporter needs history classifications.
    """
    return any(
        name in _EXPORTER_CLASSES
        and _EXPORTER_CLASSES[name].needs_history_classifications
        for name in plugin_names
    )


# Exporter name → Settings field gating tracked-in link fetches: when the
# exporter's tracker-links content toggle is off, the push pipeline skips
# ``storage.get_tracked_in_for_scope`` for it.
_TRACKED_IN_LINKS_TOGGLE_FIELDS: dict[str, str] = {
    ReportPortalClient.NAME: "rp_push_tracker_links",
    DatadogExporter.NAME: "dd_push_tracker_links",
}


def _exporter_needs_tracked_in_links(
    plugin_names: Iterable[str], settings: Settings
) -> bool:
    """Whether any named exporter consumes tracked-in link lookups.

    Lets the push pipeline skip ``storage.get_tracked_in_for_scope`` when no
    target exporter will read ``ExportContext.tracked_in_links``. Exporters
    with a tracker-links content toggle additionally require it to be on
    (``rp_push_tracker_links`` / ``dd_push_tracker_links``).

    Args:
        plugin_names: Exporter identifiers to check.
        settings: Application settings (exporter content toggles).

    Returns:
        ``True`` if at least one target exporter needs tracked-in links.
    """
    for name in plugin_names:
        if name not in _EXPORTER_CLASSES:
            continue
        if not _EXPORTER_CLASSES[name].needs_tracked_in_links:
            continue
        toggle_field = _TRACKED_IN_LINKS_TOGGLE_FIELDS.get(name)
        if toggle_field and not getattr(settings, toggle_field):
            continue
        return True
    return False


def _create_exporter(plugin_name: str, settings: Settings) -> Exporter:
    """Create an exporter instance by plugin name.

    Args:
        plugin_name: Exporter identifier (e.g. ``'reportportal'``).
        settings: Application settings for exporter configuration.

    Returns:
        Configured exporter instance.

    Raises:
        ValueError: Unknown plugin name or missing configuration.
    """
    if plugin_name == "reportportal":
        if not settings.reportportal_enabled:
            raise ValueError("Report Portal integration is disabled or not configured")
        rp = settings.rp
        if not _rp_has_push_content(settings):
            raise ValueError(
                "All Report Portal push content toggles are disabled. "
                "Enable at least one of: rp_push_classifications, "
                "rp_push_rootcoz_url, rp_push_tracker_links."
            )
        if rp.push_rootcoz_url and not _extract_base_url():
            raise ValueError(
                "PUBLIC_BASE_URL must be set to push rootcoz URL to Report Portal"
                " (relative URLs resolve against the RP domain)"
            )
        if rp.url is None:
            raise ValueError("reportportal_url is required")
        if rp.api_token is None or not rp.api_token.get_secret_value():
            raise ValueError("reportportal_api_token is required")
        if rp.project is None:
            raise ValueError("reportportal_project is required")
        return ReportPortalClient(
            url=rp.url,
            token=rp.api_token.get_secret_value(),
            project=rp.project,
            verify_ssl=rp.verify_ssl,
            push_classifications=rp.push_classifications,
            push_rootcoz_url=rp.push_rootcoz_url,
            push_tracker_links=rp.push_tracker_links,
        )
    if plugin_name == DatadogExporter.NAME:
        if not settings.datadog_enabled:
            raise ValueError("Datadog integration is disabled or not configured")
        api_key = settings.datadog_api_key
        app_key = settings.datadog_app_key
        # The exporter validates the pair (both keys + site) and fails fast with
        # a distinct message per missing or wrong-shaped piece.
        return DatadogExporter(
            api_key=api_key.get_secret_value() if api_key else "",
            app_key=app_key.get_secret_value() if app_key else "",
            site=settings.datadog_site or "",
            service=settings.datadog_service,
            env=settings.datadog_env,
            push_classifications=settings.dd_push_classifications,
            push_rootcoz_url=settings.dd_push_rootcoz_url,
            push_tracker_links=settings.dd_push_tracker_links,
        )
    raise ValueError(f"Unknown exporter plugin: '{plugin_name}'")


async def _execute_rp_push(
    job_id: str,
    result_data: dict[str, Any],
    settings: Settings,
    *,
    child_job_name: str | None = None,
    child_build_number: int | None = None,
    pushed_by: str = "",
) -> dict[str, Any]:
    """Shared logic for pushing classifications to Report Portal.

    Builds an ExportContext and delegates to ReportPortalClient.push().

    Args:
        job_id: The analysis job identifier.
        result_data: Stored result dict containing failures and Jenkins metadata.
        settings: Application settings with Report Portal configuration.
        child_job_name: Optional child job name for scoping push to a child.
        child_build_number: Optional child build number (required with child_job_name).
        pushed_by: Username of the user who triggered the push.

    Returns:
        Dict with keys: ``pushed``, ``unmatched``, ``defaulted``, ``errors``,
        ``launch_id``. An unmappable classification -- including the empty one
        of an item with no analysis at all -- is pushed as ``TO INVESTIGATE``
        and named in ``defaulted``; ``unmatched`` is always empty since #397.
    """
    context = await _build_export_context(
        job_id=job_id,
        result_data=result_data,
        settings=settings,
        child_job_name=child_job_name,
        child_build_number=child_build_number,
        pushed_by=pushed_by,
        fetch_history=_exporter_needs_history_classifications(["reportportal"]),
        fetch_tracked_in_links=_exporter_needs_tracked_in_links(
            ["reportportal"], settings
        ),
    )

    try:
        exporter = _create_exporter("reportportal", settings)
    except ValueError as exc:
        return _log_and_return_rp_error(str(exc))
    except (TimeoutError, OSError, TypeError, RuntimeError) as exc:
        # Preserve legacy constructor-failure shaping for the RP endpoint.
        user_msg, log_msg = _rp_error_message(
            exc,
            "connecting to Report Portal",
        )
        try:
            rp_host = (
                urlparse(settings.rp.url).netloc.rsplit("@", 1)[-1] or "unknown"
                if settings.rp.url
                else "unknown"
            )
        except ValueError, TypeError, AttributeError:
            rp_host = "unknown"
        log_msg = f"{log_msg}, reportportal_host='{rp_host}'"
        return _log_and_return_rp_error(user_msg, log_msg=log_msg)

    with exporter:
        exporter_result = await exporter.push(context)

    return exporter_result.details


def _patch_failures(
    failures: list[dict[str, Any]],
    test_names: set[str],
    field: str,
    value: str,
    *,
    extra_patch: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    """Patch ``analysis[field] = value`` for matching failures in a single pass.

    Uses ``setdefault`` so the analysis dict is created and attached to the
    failure when the key is missing.

    Args:
        extra_patch: Optional callback for classification-specific cleanup
            (clearing stale subtype fields like code_fix / product_bug_report).
    """
    for f in failures:
        if isinstance(f, dict) and f.get("test_name") in test_names:
            analysis = f.setdefault("analysis", {})
            if isinstance(analysis, dict):
                analysis[field] = value
                if extra_patch:
                    extra_patch(analysis)


def _classification_extra_patch(
    classification: str,
) -> Callable[[dict[str, Any]], None] | None:
    """Return an extra_patch callback that clears stale subtype fields."""

    def _patch(analysis: dict[str, Any]) -> None:
        if classification == "CODE ISSUE":
            analysis.pop("product_bug_report", None)
        elif classification == "PRODUCT BUG":
            analysis.pop("code_fix", None)
        elif classification == "INFRASTRUCTURE":
            analysis.pop("product_bug_report", None)
            analysis.pop("code_fix", None)

    return _patch


def _resolve_override_patch_targets(
    affected_targets: set[tuple[str, int]],
    group_tests: list[str],
    child_job_name: str,
    child_build_number: int,
) -> set[tuple[str, int]]:
    """Return exact ``(test_name, build_number)`` targets to patch in ``result_json``."""
    if affected_targets or (child_job_name and child_build_number == 0):
        return affected_targets
    return {(t, child_build_number) for t in group_tests}


def _apply_override_to_failures(
    result_data: dict[str, Any],
    targets: set[tuple[str, int]],
    field: str,
    value: str,
    child_job_name: str,
    *,
    extra_patch: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    """Mutate *result_data* to apply an override to exact ``(test_name, build)`` targets.

    Traverses top-level failures (when *child_job_name* is empty) or
    child_job_analyses / nested failed_children recursively in a single pass.
    """
    if not targets:
        return
    if child_job_name:
        tests_by_build: dict[int, set[str]] = {}
        for test_name, build_num in targets:
            tests_by_build.setdefault(build_num, set()).add(test_name)
        _apply_override_to_children(
            result_data.get("child_job_analyses", []),
            tests_by_build,
            field,
            value,
            child_job_name,
            extra_patch=extra_patch,
        )
    else:
        _patch_failures(
            result_data.get("failures", []),
            {test_name for test_name, _build_num in targets},
            field,
            value,
            extra_patch=extra_patch,
        )


def _apply_override_to_children(
    children: list[dict[str, Any]],
    tests_by_build: dict[int, set[str]],
    field: str,
    value: str,
    child_job_name: str,
    *,
    extra_patch: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    """Recursively patch ``analysis[field]`` in matching child build entries."""
    for child in children:
        if child.get("job_name") == child_job_name:
            c_build = storage._coerce_sqlite_build_number(child.get("build_number"))
            matched_names = tests_by_build.get(c_build)
            if matched_names:
                _patch_failures(
                    child.get("failures", []),
                    matched_names,
                    field,
                    value,
                    extra_patch=extra_patch,
                )
        _apply_override_to_children(
            child.get("failed_children", []),
            tests_by_build,
            field,
            value,
            child_job_name,
            extra_patch=extra_patch,
        )


def _apply_classification_override(
    result_data: dict[str, Any],
    targets: set[tuple[str, int]],
    classification: str,
    child_job_name: str,
) -> None:
    """Mutate result_data to apply a classification override to exact targets."""
    _apply_override_to_failures(
        result_data,
        targets,
        "classification",
        classification,
        child_job_name,
        extra_patch=_classification_extra_patch(classification),
    )


def _apply_pattern_override(
    result_data: dict[str, Any],
    targets: set[tuple[str, int]],
    pattern: str,
    child_job_name: str,
) -> None:
    """Mutate result_data to apply a pattern override to exact targets."""
    _apply_override_to_failures(
        result_data,
        targets,
        "pattern",
        pattern,
        child_job_name,
    )


@app.put("/results/{job_id}/tags", operation_id="updateTags")
async def update_tags(
    job_id: str,
    request: Request,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Update tags on an existing result. System tags (re-analyze, submitter username) cannot be removed."""
    _require_reviewer(request)
    _check_allow_list(request)
    message = f"User '{auth_principal.get_principal(request).username}' set the tags of job {job_id}"
    try:
        # Malformed JSON is an attempt too: read inside the refusal scope so
        # the 400 leaves one row instead of nothing.
        body = await _read_json_object(request)
        raw_tags = body.get("tags")
        if not isinstance(raw_tags, list) or not all(
            isinstance(t, str) for t in raw_tags
        ):
            raise HTTPException(
                status_code=400, detail="tags must be a list of strings"
            )

        # Normalize: strip, lowercase, deduplicate, remove blanks
        seen: set[str] = set()
        tags: list[str] = []
        for t in raw_tags:
            normalized = t.strip().lower()
            if normalized and normalized not in seen and normalized not in _SYSTEM_TAGS:
                seen.add(normalized)
                tags.append(normalized)

        stored = await get_result(job_id)
        if not stored or not stored.get("result"):
            raise HTTPException(status_code=404, detail=f"Result {job_id} not found")

        result_data = stored["result"]
        old_tags = result_data.get("tags", [])

        # Preserve system tags
        # re-analyze tag
        if "re-analyze" in [str(t).lower() for t in old_tags] and (
            "re-analyze" not in tags
        ):
            tags.append("re-analyze")
        # Submitter tag
        submitted_by = (result_data.get("request_params") or {}).get("submitted_by", "")
        if submitted_by:
            tags = _ensure_submitter_tag(tags, submitted_by)

        await patch_result_json(job_id, lambda d: d.update({"tags": tags}))
    except HTTPException as exc:
        await _record_refused_attempt(
            action="job.tags_set",
            request=request,
            message=message,
            target_type="job",
            target_id=job_id,
            exc=exc,
        )
        raise
    notify_dashboard_changed()
    await record_audit(
        action="job.tags_set",
        actor=auth_principal.get_principal(request).username,
        message=message,
        target_type="job",
        target_id=job_id,
        # The diff is what an admin can read; the absolute list alone is not.
        details={
            "added": [tag for tag in tags if tag not in old_tags],
            "removed": [tag for tag in old_tags if tag not in tags],
            "tags": tags,
        },
        request=request,
    )
    return {"job_id": job_id, "tags": tags}


@app.put(
    "/results/{job_id}/override-classification",
    operation_id="overrideClassificationEndpoint",
)
async def override_classification_endpoint(
    job_id: str,
    body: OverrideClassificationRequest,
    request: Request,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Override the classification of a failure (CODE ISSUE, PRODUCT BUG, or INFRASTRUCTURE)."""
    _check_allow_list(request)
    _require_reviewer(request)
    logger.debug(
        f"PUT /results/{job_id}/override-classification: test_name={body.test_name}, "
        f"classification={body.classification}"
    )
    await _validate_test_name_in_result(
        job_id, body.test_name, body.child_job_name, body.child_build_number
    )
    username = auth_principal.get_principal(request).username

    # Look up parent_job_name for the test_classifications entry
    parent_job_name = await storage.get_parent_job_name_for_test(
        body.test_name, job_id=job_id
    )

    affected_targets: set[tuple[str, int]] = set()
    group_tests = await storage.override_classification(
        job_id=job_id,
        test_name=body.test_name,
        classification=body.classification,
        child_job_name=body.child_job_name,
        child_build_number=body.child_build_number,
        username=username,
        parent_job_name=parent_job_name,
        affected_targets=affected_targets,
    )
    patch_targets = _resolve_override_patch_targets(
        affected_targets, group_tests, body.child_job_name, body.child_build_number
    )

    # Persist the override into result_json so page refresh reflects it.
    # Uses an atomic read-modify-write inside a single SQLite transaction
    # so concurrent overrides by different reviewers cannot clobber each other.
    # Wrapped in try/except: the authoritative override is already committed
    # above; a failure here should not turn the response into a 500.
    # Patch ONLY the exact (test_name, build_number) targets written above in one pass.
    def _patch_group(rd: dict[str, Any]) -> None:
        _apply_classification_override(
            rd,
            patch_targets,
            body.classification,
            body.child_job_name,
        )

    try:
        await patch_result_json(job_id, _patch_group)
    except Exception:
        logger.warning(
            f"Failed to patch stored result_json after override for job_id={job_id}",
            exc_info=True,
        )

    await record_audit(
        action="classification.override",
        actor=username,
        message=(
            f"User '{username}' overrode classification of '{body.test_name}'"
            f" in job {job_id} to '{body.classification}'"
        ),
        target_type="job",
        target_id=job_id,
        details={
            "test_name": body.test_name,
            "classification": body.classification,
            "child_job_name": body.child_job_name,
            "child_build_number": body.child_build_number,
        },
        request=request,
    )

    return {"status": "ok", "classification": body.classification}


@app.put("/results/{job_id}/override-pattern", operation_id="overridePatternEndpoint")
async def override_pattern_endpoint(
    job_id: str,
    body: OverridePatternRequest,
    request: Request,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Override the pattern axis of a failure (NEW, REGRESSION, FLAKY, etc.)."""
    _check_allow_list(request)
    _require_reviewer(request)
    logger.debug(
        f"PUT /results/{job_id}/override-pattern: test_name={body.test_name}, "
        f"pattern={body.pattern}"
    )
    username = auth_principal.get_principal(request).username
    message = (
        f"User '{username}' overrode the pattern of '{body.test_name}'"
        f" in job {job_id} to '{body.pattern}'"
    )
    try:
        await _validate_test_name_in_result(
            job_id, body.test_name, body.child_job_name, body.child_build_number
        )
    except HTTPException as exc:
        await _record_refused_attempt(
            action="pattern.override",
            request=request,
            message=message,
            target_type="job",
            target_id=job_id,
            exc=exc,
            details={"test_name": body.test_name, "pattern": body.pattern},
        )
        raise

    parent_job_name = await storage.get_parent_job_name_for_test(
        body.test_name, job_id=job_id
    )

    # What the pattern axis said before this change, from the same lookup the
    # classification override uses, so both rows read "from → to".
    previous_pattern = await storage.get_history_classification(
        job_id,
        body.test_name,
        child_job_name=body.child_job_name,
        child_build_number=body.child_build_number,
    )

    affected_targets: set[tuple[str, int]] = set()
    group_tests = await storage.override_pattern(
        job_id=job_id,
        test_name=body.test_name,
        pattern=body.pattern,
        child_job_name=body.child_job_name,
        child_build_number=body.child_build_number,
        username=username,
        parent_job_name=parent_job_name,
        affected_targets=affected_targets,
    )
    patch_targets = _resolve_override_patch_targets(
        affected_targets, group_tests, body.child_job_name, body.child_build_number
    )

    def _patch_group(rd: dict[str, Any]) -> None:
        _apply_pattern_override(
            rd,
            patch_targets,
            body.pattern,
            body.child_job_name,
        )

    try:
        await patch_result_json(job_id, _patch_group)
    except Exception:
        logger.warning(
            f"Failed to patch stored result_json after pattern override for job_id={job_id}",
            exc_info=True,
        )

    await record_audit(
        action="pattern.override",
        actor=username,
        message=message,
        target_type="job",
        target_id=job_id,
        # "from" is absent when there was no pattern before, never an empty
        # string; the pair reads from → to like the classification override.
        details={
            "test_name": body.test_name,
            **({"from": previous_pattern} if previous_pattern else {}),
            "to": body.pattern,
        },
        request=request,
    )
    return {"status": "ok", "pattern": body.pattern}


@app.get("/results/{job_id}/review-status", operation_id="getReviewStatus")
async def get_review_status(
    job_id: str, _: None = Depends(_bind_job_id)
) -> dict[str, Any]:
    """Get review summary for a job (used by dashboard)."""
    logger.debug(f"GET /results/{job_id}/review-status")
    return await storage.get_review_status(job_id)


@app.get("/results", operation_id="listJobResults")
async def list_job_results(
    limit: int = Query(50, le=100),
    analysis_state: str = Query(
        default="",
        description="Filter: submitted, analyzed (empty = all)",
    ),
) -> list[dict[str, Any]]:
    """List recent analysis jobs."""
    logger.debug(f"GET /results: limit={limit}")
    try:
        return await list_results(limit, analysis_state=analysis_state)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/results/bulk", operation_id="bulkDeleteJobsEndpoint")
async def bulk_delete_jobs_endpoint(
    body: BulkDeleteRequest, request: Request
) -> dict[str, Any]:
    """Delete multiple jobs and all related data. Operator+ only.

    Operators can only delete their own jobs; admins can delete any.
    """
    _check_allow_list(request)
    _require_operator(request)

    # Operators can only delete their own jobs; filter unauthorized ones
    job_ids = body.job_ids
    unauthorized_ids: list[str] = []
    if not auth_principal.get_principal(request).is_admin:
        username = auth_principal.get_principal(request).username
        submitters = await storage.get_job_submitters(job_ids)
        job_ids = [jid for jid in job_ids if submitters.get(jid) == username]
        unauthorized_ids = [jid for jid in body.job_ids if jid not in job_ids]

    origins = await _reanalysis_origins(job_ids)
    async with _hold_attachment_run_locks(job_ids):
        result = await storage.delete_jobs_bulk(job_ids)
        await _finish_job_deletion(job_ids, result["deleted"], origins)
    result["unauthorized"] = unauthorized_ids

    # Audit log each deletion individually
    actor = auth_principal.get_principal(request).username
    job_action = (
        "admin.job_delete"
        if auth_principal.get_principal(request).is_admin
        else "user.job_delete"
    )
    for job_id in result["deleted"]:
        await record_audit(
            action=job_action,
            actor=actor,
            message=f"User '{actor}' deleted job {job_id}",
            target_type="job",
            target_id=job_id,
            request=request,
        )

    return result


@app.delete("/results/{job_id}", operation_id="deleteJobEndpoint")
async def delete_job_endpoint(
    job_id: str, request: Request, _: None = Depends(_bind_job_id)
) -> dict[str, Any]:
    """Delete an analyzed job and all related data.

    Operators can delete their own jobs; admins can delete any.
    """
    _check_allow_list(request)
    _require_operator(request)

    result = await storage.get_result(job_id)
    if not result:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

    # Operators can only delete their own jobs
    if (
        not auth_principal.get_principal(request).is_admin
        and _get_job_submitter(result) != auth_principal.get_principal(request).username
    ):
        raise HTTPException(
            status_code=403,
            detail="You can only delete jobs you submitted",
        )

    origins = await _reanalysis_origins([job_id])
    async with _hold_attachment_run_locks([job_id]):
        deleted_ids = [job_id] if await storage.delete_job(job_id) else []
        await _finish_job_deletion([job_id], deleted_ids, origins)
    await record_audit(
        action="admin.job_delete"
        if auth_principal.get_principal(request).is_admin
        else "user.job_delete",
        actor=auth_principal.get_principal(request).username,
        message=f"User '{auth_principal.get_principal(request).username}' deleted job {job_id}",
        target_type="job",
        target_id=job_id,
        request=request,
    )
    return {"status": "deleted", "job_id": job_id}


@app.post("/results/{job_id}/abort", operation_id="abortAnalysis")
async def abort_analysis(
    job_id: str,
    request: Request,
    _: None = Depends(_bind_job_id),
) -> dict[str, Any]:
    """Abort a running or waiting analysis."""
    _check_allow_list(request)
    _require_reviewer(request)

    result = await storage.get_result(job_id)
    if not result:
        raise HTTPException(status_code=404, detail="Job not found")

    # Enforce ownership: only submitter or admin can abort
    username = auth_principal.get_principal(request).username
    is_admin_user = auth_principal.get_principal(request).is_admin
    submitter = _get_job_submitter(result)

    if not is_admin_user and (not username or username != submitter):
        raise HTTPException(
            status_code=403,
            detail="Only the submitter or an admin can abort this job",
        )

    status = result.get("status", "")
    if status in ENDED_STATUSES:
        return {"status": status, "message": f"Job already {status}"}

    # Cancel the background task if it exists
    task = _job_tasks.get(job_id)
    if task and not task.done():
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
        except asyncio.CancelledError:
            pass  # Expected — task was cancelled
        except TimeoutError:
            logger.debug(f"Timed out waiting for task cancellation for job_id={job_id}")
        except Exception:
            logger.warning(
                f"Unexpected error while waiting for task cancellation for job_id={job_id}",
                exc_info=True,
            )
        if task.done():
            _job_tasks.pop(job_id, None)
            logger.info(f"Cancelled background task for job_id={job_id}")
        else:
            logger.warning(
                f"Task for job_id={job_id} still running after cancel timeout, keeping tracked"
            )
    else:
        _job_tasks.pop(job_id, None)
        logger.warning(
            f"No active background task found for job_id={job_id}, updating status only"
        )

    # Update status to aborted
    abort_data: dict[str, Any] = {
        "error": "Analysis was aborted by user",
    }
    # Preserve existing result data
    existing = await storage.get_result(job_id, strip_sensitive=False)
    if existing and existing.get("result"):
        abort_data = {**existing["result"], "error": "Analysis was aborted by user"}

    # Re-check status — task may have completed between cancel and here
    current = await storage.get_result(job_id)
    if current and current["status"] in ENDED_STATUSES:
        logger.info(f"Job {job_id} completed/failed during abort — not overwriting")
        return {
            "status": current["status"],
            "message": f"Job finished as {current['status']} during abort",
        }

    # The abort is valid against any active status, so a job that merely started
    # (``waiting`` -> ``running``) does not refuse it; a terminal one does, and its
    # own status is reported instead of a status the abort did not write.
    try:
        aborted = await update_status(
            job_id,
            "aborted",
            abort_data,
            refusal_log_level=logging.WARNING,
            expect_status=ACTIVE_STATUSES,
        )
    except UnsupportedResultEncoding:
        # The abort is the status transition, and the job's task is already gone,
        # so the row must not stay 'active'. Only the payload rewrite was refused:
        # that stored report belongs to a build with a newer codec, so it stays
        # byte-identical and the job is ended with a status-only update. The
        # refusal was already logged (once, at WARNING) by the write itself.
        aborted = await update_status(job_id, "aborted", expect_status=ACTIVE_STATUSES)
    if not aborted:
        # A status newer than the one this abort was decided from landed first;
        # reporting the job as aborted would contradict the row.
        current = await storage.get_result(job_id)
        current_status = current["status"] if current else None
        if current_status in ENDED_STATUSES:
            logger.info(
                f"Job {job_id} reached {current_status} during abort — not overwriting"
            )
            return {
                "status": current_status,
                "message": f"Job finished as {current_status} during abort",
            }
        # Still active: the abort lost the race to other writes, not to an ended
        # job, so say that instead of claiming a status that was never written.
        logger.warning(
            f"Job {job_id} is still {current_status or 'gone'} after the abort "
            "attempts, so the abort was not applied"
        )
        return {
            "status": current_status or "gone",
            "message": (
                f"Job is {current_status} and the abort was not applied; retry"
                if current_status
                else "Job no longer exists and the abort was not applied"
            ),
        }
    notify_active_count_changed()
    notify_dashboard_changed()
    notify_job_status_changed(job_id)

    await record_audit(
        action="user.abort_job",
        actor=auth_principal.get_principal(request).username,
        message=f"User '{auth_principal.get_principal(request).username}' aborted job {job_id}",
        target_type="job",
        target_id=job_id,
        request=request,
    )
    return {"status": "aborted", "job_id": job_id}


@app.get("/api/dashboard/active-count", operation_id="getActiveAnalysisCount")
async def get_active_analysis_count() -> dict[str, Any]:
    """Get count of currently active analyses (running/pending/waiting)."""
    logger.debug("GET /api/dashboard/active-count")
    try:
        count = await storage.count_active_analyses()
    except Exception as exc:
        logger.warning("Failed to get active analysis count", exc_info=True)
        raise HTTPException(
            status_code=503,
            detail="Failed to get active analysis count",
        ) from exc
    return {"count": count}


@app.get("/api/navbar/stream", operation_id="streamNavbarCounts")
async def stream_navbar_counts(request: Request) -> StreamingResponse:
    """SSE stream that pushes active analysis count, unread mention count and
    (admins only) the pending user approval count."""
    username = auth_principal.get_principal(request).username
    is_admin = auth_principal.get_principal(request).is_admin
    _check_allow_list(request)

    async def event_generator() -> AsyncIterator[str]:
        # Per-connection events
        active_event = asyncio.Event()
        mention_event = asyncio.Event() if username else None
        pending_event = asyncio.Event() if is_admin else None

        # Register
        _active_count_listeners.add(active_event)
        if username and mention_event is not None:
            _mention_listeners.setdefault(username, set()).add(mention_event)
        if pending_event is not None:
            _pending_count_listeners.add(pending_event)
        pending_feed = _PendingFeed(
            pending_event,
            username,
            "pending-count",
            auth_check=partial(_is_admin_sse_authorized, request, raise_on_error=True),
        )

        try:
            # Send both counts immediately on connect
            try:
                active = await storage.count_active_analyses()
                last_active = active
                yield f"event: active-count\ndata: {active}\n\n"
            except aiosqlite.Error, OSError, TypeError, ValueError:
                last_active = 0
                yield "event: active-count\ndata: 0\n\n"

            last_unread = -1
            if username:
                try:
                    unread = await storage.get_unread_mention_count(username)
                    last_unread = unread
                    yield f"event: unread-count\ndata: {unread}\n\n"
                except aiosqlite.Error, OSError, TypeError, ValueError:
                    last_unread = 0
                    yield "event: unread-count\ndata: 0\n\n"

            if chunk := await pending_feed.step():
                yield chunk

            active_wait_tasks: list[asyncio.Task[Any]] = []
            while True:
                # Wait for either event or timeout
                active_wait_tasks = [asyncio.create_task(active_event.wait())]
                if mention_event is not None:
                    active_wait_tasks.append(asyncio.create_task(mention_event.wait()))
                if pending_event is not None:
                    active_wait_tasks.append(asyncio.create_task(pending_event.wait()))

                try:
                    done, pending = await asyncio.wait(
                        active_wait_tasks,
                        timeout=pending_feed.wait_timeout(),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    active_wait_tasks = []
                except asyncio.CancelledError:
                    for task in active_wait_tasks:
                        task.cancel()
                    active_wait_tasks = []
                    break

                if not done and not pending_feed.retry_due():
                    if pending_feed.event is not None and (
                        chunk := await pending_feed.step()
                    ):
                        yield chunk
                        continue
                    yield ": keepalive\n\n"
                    continue

                if await request.is_disconnected():
                    break

                # Re-fetch and send only if changed
                if active_event.is_set():
                    active_event.clear()
                    try:
                        active = await storage.count_active_analyses()
                        if active != last_active:
                            yield f"event: active-count\ndata: {active}\n\n"
                            last_active = active
                    except Exception:
                        logger.debug(
                            "Failed to fetch active count for SSE", exc_info=True
                        )

                if mention_event is not None and mention_event.is_set():
                    mention_event.clear()
                    try:
                        unread = await storage.get_unread_mention_count(username)
                        if unread != last_unread:
                            yield f"event: unread-count\ndata: {unread}\n\n"
                            last_unread = unread
                    except Exception:
                        logger.debug(
                            "Failed to fetch unread count for SSE", exc_info=True
                        )

                if pending_event is not None and (
                    pending_event.is_set() or pending_feed.retry_due()
                ):
                    pending_event.clear()
                    if chunk := await pending_feed.step():
                        yield chunk
        finally:
            # Cancel any pending wait tasks on disconnect
            for task in active_wait_tasks:
                task.cancel()
            # Cleanup: remove per-connection events
            _active_count_listeners.discard(active_event)
            if username and mention_event is not None:
                listeners = _mention_listeners.get(username)
                if listeners is not None:
                    listeners.discard(mention_event)
                    if not listeners:
                        _mention_listeners.pop(username, None)
            if pending_event is not None:
                _pending_count_listeners.discard(pending_event)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/dashboard/stream", operation_id="streamDashboard")
async def stream_dashboard(request: Request) -> StreamingResponse:
    """SSE stream that notifies when the dashboard job list changes."""
    _check_allow_list(request)
    return _make_sse_stream(request, _dashboard_listeners, "dashboard-changed")


@app.get("/api/results/{job_id}/stream", operation_id="streamJobStatus")
async def stream_job_status(job_id: str, request: Request) -> StreamingResponse:
    """SSE stream that notifies when a specific job's status changes."""
    _check_allow_list(request)
    return _make_sse_stream(
        request,
        set(),
        "status-changed",
        per_key_listeners=_job_status_listeners,
        listener_key=job_id,
    )


@app.get("/api/results/{job_id}/comments/stream", operation_id="streamComments")
async def stream_comments(job_id: str, request: Request) -> StreamingResponse:
    """SSE stream that notifies when comments change for a specific job."""
    _check_allow_list(request)
    return _make_sse_stream(
        request,
        set(),
        "comments-changed",
        per_key_listeners=_comment_listeners,
        listener_key=job_id,
    )


@app.get("/api/admin/token-usage/stream", operation_id="streamTokenUsage")
async def stream_token_usage(request: Request) -> StreamingResponse:
    """SSE stream that notifies when token usage data changes."""
    _require_admin(request)
    return _make_sse_stream(
        request,
        _token_usage_listeners,
        "usage-changed",
        auth_check=_make_admin_sse_auth_check(request),
    )


@app.get("/api/stream", operation_id="streamMultiplexed")
async def stream_multiplexed(
    request: Request,
    topics: str = Query("", description="Comma-separated topic subscriptions"),
) -> StreamingResponse:
    """Multiplexed SSE endpoint — one connection for all event topics.

    Accepts a comma-separated ``topics`` query parameter.  Each topic
    registers the connection into the matching listener set so that a
    single SSE connection can receive events from multiple sources.

    Supported topics:

    - ``navbar`` — active analysis count + unread mention count + pending
      user approval count (pending count is admin only)
    - ``dashboard`` — job list changes
    - ``results:{job_id}`` — per-job status changes
    - ``comments:{job_id}`` — per-job comment changes
    - ``chat:{job_id}`` — per-job chat message changes
    - ``token-usage`` — token usage changes (admin only)
    - ``settings`` — server settings changes (admin only)
    """
    _check_allow_list(request)
    username = auth_principal.get_principal(request).username
    if not username:
        raise HTTPException(status_code=401, detail="Authentication required")
    is_admin = auth_principal.get_principal(request).is_admin

    topic_list = list(dict.fromkeys(t.strip() for t in topics.split(",") if t.strip()))
    if not topic_list:
        raise HTTPException(status_code=400, detail="No topics specified")
    if len(topic_list) > 50:
        raise HTTPException(status_code=400, detail="Too many topics (max 50)")

    # Validate topics and build registration plan
    # Each entry: (event_prefix, asyncio.Event, listener_set_or_dict, key_or_none)
    registrations: list[
        tuple[
            str,
            asyncio.Event,
            set[asyncio.Event] | None,
            dict[str, set[asyncio.Event]] | None,
            str,
        ]
    ] = []
    navbar_requested = False

    for topic in topic_list:
        if topic == "navbar":
            navbar_requested = True
            # navbar has custom handling (active + mention events)
            continue
        elif topic == "dashboard":
            ev = asyncio.Event()
            registrations.append(("dashboard", ev, _dashboard_listeners, None, ""))
        elif topic.startswith("results:"):
            job_id = topic[len("results:") :]
            if not job_id or not _VALID_JOB_ID_RE.match(job_id):
                continue
            ev = asyncio.Event()
            registrations.append(
                (f"results:{job_id}", ev, None, _job_status_listeners, job_id)
            )
        elif topic.startswith("comments:"):
            job_id = topic[len("comments:") :]
            if not job_id or not _VALID_JOB_ID_RE.match(job_id):
                continue
            ev = asyncio.Event()
            registrations.append(
                (f"comments:{job_id}", ev, None, _comment_listeners, job_id)
            )
        elif topic.startswith("chat:"):
            job_id = topic[len("chat:") :]
            if not job_id or not _VALID_JOB_ID_RE.match(job_id):
                continue
            listener_key = _chat_channel_key(job_id, username)
            ev = asyncio.Event()
            registrations.append(
                (f"chat:{job_id}", ev, None, _chat_listeners, listener_key)
            )
        elif topic == "token-usage":
            if not is_admin:
                continue  # silently skip admin-only topics for non-admins
            ev = asyncio.Event()
            registrations.append(("token-usage", ev, _token_usage_listeners, None, ""))
        elif topic == "settings":
            if not is_admin:
                continue
            ev = asyncio.Event()
            registrations.append(("settings", ev, _settings_listeners, None, ""))
        elif topic == "admin-chat":
            if not is_admin:
                continue
            listener_key = _chat_channel_key(ADMIN_CHAT_JOB_ID, username)
            ev = asyncio.Event()
            registrations.append(
                ("admin-chat", ev, None, _chat_listeners, listener_key)
            )
        # Unknown topics are silently ignored

    if not registrations and not navbar_requested:
        raise HTTPException(status_code=400, detail="No valid topics specified")

    has_admin_topics = any(
        prefix in _ADMIN_MULTIPLEX_TOPICS for prefix, *_ in registrations
    )

    async def event_generator() -> AsyncIterator[str]:
        global _sse_connections
        # Register all events in their listener sets
        for _prefix, ev, global_set, per_key_dict, key in registrations:
            if per_key_dict is not None:
                per_key_dict.setdefault(key, set()).add(ev)
            elif global_set is not None:
                global_set.add(ev)

        # Navbar events (special handling)
        active_event: asyncio.Event | None = None
        mention_event: asyncio.Event | None = None
        pending_event: asyncio.Event | None = None
        last_active = -1
        last_unread = -1

        if navbar_requested:
            active_event = asyncio.Event()
            _active_count_listeners.add(active_event)
            if username:
                mention_event = asyncio.Event()
                _mention_listeners.setdefault(username, set()).add(mention_event)
            if is_admin:
                pending_event = asyncio.Event()
                _pending_count_listeners.add(pending_event)
        pending_feed = _PendingFeed(
            pending_event,
            username,
            "navbar:pending-count",
            auth_check=partial(_is_admin_sse_authorized, request, raise_on_error=True),
        )

        wait_tasks: list[asyncio.Task[Any]] = []
        _sse_connections += 1
        admin_auth_check = (
            _make_admin_sse_auth_check(request) if has_admin_topics else None
        )

        try:
            if admin_auth_check is not None and not await admin_auth_check():
                return

            # Send initial navbar data on connect
            if navbar_requested:
                try:
                    active = await storage.count_active_analyses()
                    last_active = active
                    yield f"event: navbar:active-count\ndata: {active}\n\n"
                except aiosqlite.Error, OSError, TypeError, ValueError:
                    last_active = 0
                    yield "event: navbar:active-count\ndata: 0\n\n"
                if username:
                    try:
                        unread = await storage.get_unread_mention_count(username)
                        last_unread = unread
                        yield f"event: navbar:unread-count\ndata: {unread}\n\n"
                    except aiosqlite.Error, OSError, TypeError, ValueError:
                        last_unread = 0
                        yield "event: navbar:unread-count\ndata: 0\n\n"
                if chunk := await pending_feed.step():
                    yield chunk

            while True:
                # Build wait list from all registered events
                wait_tasks = []
                all_events: list[tuple[str, asyncio.Event]] = []
                for prefix, ev, _gs, _pkd, _k in registrations:
                    all_events.append((prefix, ev))
                if active_event is not None:
                    all_events.append(("navbar:active", active_event))
                if mention_event is not None:
                    all_events.append(("navbar:mention", mention_event))
                if pending_event is not None:
                    all_events.append(("navbar:pending", pending_event))

                wait_tasks = [asyncio.create_task(ev.wait()) for _, ev in all_events]

                try:
                    done, pending = await asyncio.wait(
                        wait_tasks,
                        timeout=pending_feed.wait_timeout(),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                    wait_tasks = []
                except asyncio.CancelledError:
                    for task in wait_tasks:
                        task.cancel()
                    wait_tasks = []
                    break

                if not done and not pending_feed.retry_due():
                    if admin_auth_check is not None and not await admin_auth_check():
                        break
                    if pending_feed.event is not None and (
                        chunk := await pending_feed.step()
                    ):
                        yield chunk
                        continue
                    yield ": keepalive\n\n"
                    continue

                if await request.is_disconnected():
                    break

                if admin_auth_check is not None and not await admin_auth_check():
                    break

                # Emit events for all fired topics, plus a due pending retry
                retry = pending_feed.retry_due()
                for prefix, ev in all_events:
                    if not ev.is_set() and not (retry and prefix == "navbar:pending"):
                        continue
                    ev.clear()

                    if prefix == "navbar:active":
                        try:
                            active = await storage.count_active_analyses()
                            if active != last_active:
                                yield f"event: navbar:active-count\ndata: {active}\n\n"
                                last_active = active
                        except Exception:
                            logger.debug(
                                "Failed to fetch active count for multiplexed SSE",
                                exc_info=True,
                            )
                    elif prefix == "navbar:mention":
                        try:
                            unread = await storage.get_unread_mention_count(username)
                            if unread != last_unread:
                                yield f"event: navbar:unread-count\ndata: {unread}\n\n"
                                last_unread = unread
                        except Exception:
                            logger.debug(
                                "Failed to fetch unread count for multiplexed SSE",
                                exc_info=True,
                            )
                    elif prefix == "navbar:pending":
                        if chunk := await pending_feed.step():
                            yield chunk
                    else:
                        # Simple notification topics — emit event with topic prefix
                        event_map = {
                            "dashboard": "dashboard-changed",
                            "token-usage": "usage-changed",
                            "settings": "settings-changed",
                            "admin-chat": "chat-changed",
                        }
                        # For results:X, comments:X, chat:X — extract the base topic
                        base = prefix.split(":")[0] if ":" in prefix else prefix
                        if base == "results":
                            event_name = "status-changed"
                        elif base == "comments":
                            event_name = "comments-changed"
                        elif base == "chat":
                            event_name = "chat-changed"
                        else:
                            event_name = event_map.get(prefix, "refresh")
                        yield f"event: {prefix}:{event_name}\ndata: refresh\n\n"

        finally:
            _sse_connections -= 1
            for task in wait_tasks:
                task.cancel()

            # Cleanup all registrations
            for _prefix, ev, global_set, per_key_dict, key in registrations:
                if per_key_dict is not None:
                    bucket = per_key_dict.get(key)
                    if bucket is not None:
                        bucket.discard(ev)
                        if not bucket:
                            per_key_dict.pop(key, None)
                elif global_set is not None:
                    global_set.discard(ev)

            # Cleanup navbar events
            if active_event is not None:
                _active_count_listeners.discard(active_event)
            if mention_event is not None and username:
                listeners = _mention_listeners.get(username)
                if listeners is not None:
                    listeners.discard(mention_event)
                    if not listeners:
                        _mention_listeners.pop(username, None)
            if pending_event is not None:
                _pending_count_listeners.discard(pending_event)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/dashboard", operation_id="apiDashboard")
async def api_dashboard(
    limit: int = Query(default=500, ge=0, description="Max results (0 = no limit)"),
    offset: int = Query(default=0, ge=0, description="Rows to skip"),
) -> list[dict[str, Any]]:
    """Return dashboard job list as JSON for the React frontend."""
    return await list_results_for_dashboard(limit=limit, offset=offset)


@app.get("/api/exporters", operation_id="listExporters")
async def list_exporters(
    settings: Settings = _SETTINGS_DEP,
) -> list[ExporterInfo]:
    """List available exporter plugins and their status."""
    return _available_exporters(settings)


@app.get("/api/capabilities", operation_id="getCapabilities")
async def get_capabilities(settings: Settings = _SETTINGS_DEP) -> dict[str, Any]:
    """Report server-level feature toggles and credential availability.

    Feature toggles (ENABLE_GITHUB_ISSUES, ENABLE_JIRA_ISSUES) control
    whether issue creation is available at all.  Credential flags tell
    the frontend whether the server has its own tokens configured so the
    UI can decide if user-supplied tokens are required or optional.
    """
    return _build_capabilities(settings)


def _strip_url_userinfo(url: str) -> str:
    """Remove userinfo (username/password) from a URL for safe API responses."""
    return strip_url_userinfo(url)


@app.get("/api/default-server-settings", operation_id="getDefaultServerSettings")
async def get_default_server_settings(
    settings: Settings = _SETTINGS_DEP,
) -> dict[str, Any]:
    """Return all non-sensitive server settings."""
    return settings_registry.get_default_server_settings_payload(
        settings, _resolve_ai_provider_model
    )


class JiraProjectsRequest(BaseModel):
    """Request body for listing Jira projects with the caller's stored credentials."""

    query: str = Field(default="", description="Search query to filter projects")


def _jira_client_from_body(
    settings: Settings, jira_token: str, jira_email: str, jira_sa_token: str = ""
) -> tuple[Settings, str] | None:
    """Normalize the caller's stored Jira credentials and return effective settings.

    Returns ``(effective_settings, stripped_token)`` when the caller's row holds a
    non-empty token (regular or service account), or *None* when no usable
    token is present.

    Raises:
        HTTPException: 400 when a service-account secret with an
            unrecognized prefix is stored — it must be rejected, not
            silently dropped in favor of another credential.
    """
    _require_usable_jira_sa_token(jira_token, jira_sa_token)
    token = jira_token.strip() if jira_token else ""
    sa_token = jira_sa_token.strip() if jira_sa_token else ""
    if not token and not sa_token:
        return None
    effective = _build_effective_jira_settings(
        settings, token, jira_email, user_jira_sa_token=sa_token
    )
    return effective, token or sa_token


@app.post("/api/jira-projects", operation_id="listJiraProjects")
async def list_jira_projects(
    body: JiraProjectsRequest,
    request: Request,
    settings: Settings = _SETTINGS_DEP,
) -> list[dict[str, Any]]:
    """List Jira projects accessible to the caller.

    Uses the caller's stored Jira credential to list projects they can see.
    Always includes the server's configured project key.
    """
    user_tokens = await storage.get_user_tokens(
        auth_principal.get_principal(request).username
    )
    result = _jira_client_from_body(
        settings,
        user_tokens.get("jira_token", ""),
        user_tokens.get("jira_email", ""),
        user_tokens.get("jira_sa_token", ""),
    )
    # Effective settings first: the user's credential pins the auth method,
    # so the method-URL gate must check the EFFECTIVE method's URL — the
    # server-selected method's URL being empty must not blank the list for
    # a user whose own method is fully configured (and vice versa).
    effective_settings = result[0] if result is not None else settings
    if not jira_method_url(effective_settings):
        return []
    if result is None:
        # No user token — return just the server's configured project
        if settings.jira_project_key:
            return [
                {"key": settings.jira_project_key, "name": settings.jira_project_key}
            ]
        return []

    projects: list[dict[str, Any]] = []
    try:
        async with JiraClient(effective_settings) as client:
            projects = await client.list_projects(query=body.query)
    except Exception:
        logger.warning("Failed to list Jira projects", exc_info=True)

    # Ensure the server's configured project is always included
    if settings.jira_project_key:
        configured_key = settings.jira_project_key
        if not any(p["key"] == configured_key for p in projects):
            projects.insert(0, {"key": configured_key, "name": configured_key})

    return projects


class JiraSecurityLevelsRequest(BaseModel):
    """Request body for listing a project's levels with stored credentials."""

    project_key: str = Field(description="Jira project key")


@app.post("/api/jira-security-levels", operation_id="listJiraSecurityLevels")
async def list_jira_security_levels(
    body: JiraSecurityLevelsRequest,
    request: Request,
    settings: Settings = _SETTINGS_DEP,
) -> list[dict[str, Any]]:
    """List available security levels for a Jira project."""
    if not body.project_key:
        return []

    user_tokens = await storage.get_user_tokens(
        auth_principal.get_principal(request).username
    )
    result = _jira_client_from_body(
        settings,
        user_tokens.get("jira_token", ""),
        user_tokens.get("jira_email", ""),
        user_tokens.get("jira_sa_token", ""),
    )
    if result is None:
        return []

    effective_settings, _ = result
    # Effective settings first: check the EFFECTIVE method's URL — the
    # server-selected method's URL must not decide for a user whose own
    # method is (not) configured.
    if not jira_method_url(effective_settings):
        return []

    try:
        async with JiraClient(effective_settings) as client:
            return await client.list_security_levels(body.project_key)
    except Exception:
        logger.warning("Failed to list Jira security levels", exc_info=True)
        return []


class ValidateTokenRequest(BaseModel):
    """Request body for validating a tracker token."""

    token_type: Literal["github", "jira"] = Field(description="Token type")
    token: str = Field(description="Token value to validate")
    email: str = Field(default="", description="Email for Jira Cloud auth")


@app.post("/api/validate-token", operation_id="validateToken")
async def validate_token(
    body: ValidateTokenRequest,
    settings: Settings = _SETTINGS_DEP,
) -> dict[str, Any]:
    """Validate a GitHub or Jira token by making a lightweight API call.

    GitHub: GET /user (returns authenticated user info)
    Jira: GET /rest/api/2/myself (Cloud basic / Server Bearer), or project
    visibility for OAuth 2.0 credential secrets (read:jira-work scope only)
    """
    token = body.token.strip()
    if not token:
        return {"valid": False, "username": "", "message": "Token is required"}

    def _invalid(msg: str) -> dict[str, Any]:
        return {"valid": False, "username": "", "message": msg}

    def _status_message(status_code: int) -> str:
        if status_code in (401, 403):
            return f"Invalid token (HTTP {status_code})"
        return f"Tracker API returned HTTP {status_code}"

    if body.token_type == "github":
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(
                    "https://api.github.com/user",
                    headers={
                        "Accept": "application/vnd.github.v3+json",
                        "Authorization": f"Bearer {token}",
                    },
                )
                resp.raise_for_status()
                try:
                    data = resp.json()
                except ValueError, json.JSONDecodeError:
                    return _invalid("Tracker API returned an unexpected response")
                return {
                    "valid": True,
                    "username": data.get("login", ""),
                    "message": f"Authenticated as {data.get('login', 'unknown')}",
                }
        except httpx.HTTPStatusError as exc:
            return _invalid(_status_message(exc.response.status_code))
        except httpx.RequestError:
            return _invalid("Could not reach GitHub API")

    elif body.token_type == "jira":
        # ATOA-prefixed values are OAuth 2.0 credential client secrets —
        # they authenticate (via a minted access token) against the scoped
        # api.atlassian.com gateway (REST v3); ATST-prefixed values are
        # already-minted service-account scoped tokens sent as Bearer to
        # the same gateway; other tokens follow the email → Cloud basic /
        # no-email → Server Bearer split. Each method reads its own
        # server-configured URL and TLS verification.
        email = body.email.strip()
        kind = classify_jira_secret(token)
        is_sa_secret = kind == "oauth"
        is_atst_token = kind == "atst"
        connection = resolve_jira_connection_from_params(
            jira_cloud_url=settings.jira_cloud_url,
            jira_server_url=settings.jira_server_url,
            jira_email=email,
            jira_token="" if is_sa_secret or is_atst_token else token,
            jira_oauth_client_secret=token if is_sa_secret else "",
            atlassian_oauth_client_id=settings.atlassian_oauth_client_id or "",
            atlassian_oauth_cloud_id=settings.atlassian_oauth_cloud_id or "",
            jira_site_url=settings.jira_site_url or "",
            jira_atst_token=token if is_atst_token else "",
            jira_cloud_ssl_verify=settings.jira_cloud_ssl_verify,
            jira_server_ssl_verify=settings.jira_server_ssl_verify,
            jira_oauth_ssl_verify=settings.jira_oauth_ssl_verify,
        )
        if is_sa_secret:
            try:
                connection = await complete_jira_connection(connection)
            except JiraOAuthMintError as exc:
                return _invalid(f"Jira connection failed: {exc}")
            if not connection.api_base:
                return _invalid(jira_api_base_unresolved_message())
        elif is_atst_token:
            # No minting — the ATST token is already an access token; only
            # the cloud ID may still need resolving from the site URL.
            connection = await complete_jira_connection(connection)
            if not connection.api_base:
                return _invalid(jira_api_base_unresolved_message())
        elif not connection.api_base:
            # One text per state, whatever shape the submitted token has: this
            # endpoint sees a token, not the deployment, so it cannot know
            # which side is missing — and a *submitted* token is not the
            # caller's saved credential, so it must not say "your saved
            # credential". The cause goes to the log.
            logger.debug(
                "validate-token: the deployment cannot resolve a Jira API base "
                "for this token shape (email=%s, kind=%s)",
                bool(email),
                kind or "none",
            )
            return _invalid(jira_api_base_unresolved_message())
        # OAuth 2.0 credentials carry read:jira-work only — /myself needs
        # read:jira-users and 401s — so SA connections probe project
        # visibility instead of the current-user endpoint. ATST scoped
        # tokens get the same probe: their scopes are admin-chosen.
        if connection.mode in ("sa", "atst"):
            probe_path = "/rest/api/3/project"
            probe_params = {"maxResults": 1}
        else:
            probe_path = "/rest/api/2/myself"
            probe_params = {}
        try:
            async with httpx.AsyncClient(
                verify=connection.ssl_verify, timeout=10, auth=connection.auth
            ) as client:
                resp = await client.get(
                    f"{connection.api_base}{probe_path}",
                    params=probe_params,
                    headers={"Accept": "application/json", **connection.headers},
                )
                resp.raise_for_status()
                try:
                    data = resp.json()
                except ValueError, json.JSONDecodeError:
                    return _invalid("Tracker API returned an unexpected response")
                if connection.mode == "sa":
                    if not isinstance(data, list):
                        return _invalid("Tracker API returned an unexpected response")
                    return {
                        "valid": True,
                        "username": "service account",
                        "message": "OAuth 2.0 credential valid (service account)",
                    }
                if connection.mode == "atst":
                    if not isinstance(data, list):
                        return _invalid("Tracker API returned an unexpected response")
                    return {
                        "valid": True,
                        "username": "service account",
                        "message": "ATST service-account token valid",
                    }
                display = data.get("displayName", data.get("name", ""))
                return {
                    "valid": True,
                    "username": display,
                    "message": f"Authenticated as {display}",
                }
        except httpx.HTTPStatusError as exc:
            return _invalid(_status_message(exc.response.status_code))
        except httpx.RequestError:
            return _invalid("Could not reach Jira API")


def _sanitize_sidecar_placeholder(value: str) -> str:
    """Clear unsubstituted sidecar placeholders (e.g. ``{job_name}`` → ``\"\"``).

    When the model omits an optional tool arg, the sidecar may leave the
    literal ``{param}`` string in query/body fields. Treat that as empty.
    """
    if not value:
        return ""
    stripped = value.strip()
    if stripped.startswith("{") and stripped.endswith("}") and len(stripped) > 2:
        inner = stripped[1:-1]
        if inner.isidentifier():
            return ""
    return value


@app.get("/history/failures", operation_id="getAllFailuresEndpoint")
async def get_all_failures_endpoint(
    search: str = Query(default=""),
    job_name: str = Query(default=""),
    classification: str = Query(default=""),
    limit: int = Query(default=50, le=200),
    offset: int = Query(default=0, ge=0),
    date_from: str = Query(default="", alias="from"),
    date_to: str = Query(default="", alias="to"),
) -> dict[str, Any]:
    """Get paginated failure history."""
    logger.debug(
        f"GET /history/failures: search={search!r}, "
        f"job_name={job_name!r}, classification={classification!r}, "
        f"limit={limit}, offset={offset}, from={date_from!r}, to={date_to!r}"
    )
    return await storage.get_all_failures(
        search=search,
        job_name=job_name,
        classification=classification,
        limit=limit,
        offset=offset,
        date_from=date_from,
        date_to=date_to,
    )


@app.get("/history/test/{test_name:path}", operation_id="getTestHistoryEndpoint")
async def get_test_history_endpoint(
    request: Request,
    test_name: str,
    limit: int = Query(default=20, le=100),
    job_name: str = Query(default=""),
    exclude_job_id: str = Query(
        default="", description="Exclude results from this job ID"
    ),
) -> dict[str, Any]:
    """Get pass/fail history for a specific test."""
    _require_authenticated(request)
    job_name = _sanitize_sidecar_placeholder(job_name)
    exclude_job_id = _sanitize_sidecar_placeholder(exclude_job_id)
    logger.debug(f"GET /history/test/{test_name}: limit={limit}, job_name={job_name!r}")
    result = await storage.get_test_history(
        test_name, limit=limit, job_name=job_name, exclude_job_id=exclude_job_id
    )
    return strip_sensitive_from_response(result)


@app.get("/history/search", operation_id="searchBySignatureEndpoint")
async def search_by_signature_endpoint(
    request: Request,
    signature: str = Query(...),
    exclude_job_id: str = Query(
        default="", description="Exclude results from this job ID"
    ),
) -> dict[str, Any]:
    """Find all tests that failed with the same error signature.

    ``signature`` accepts a comma-separated set, so one request covers every
    hash of a failure group.
    """
    _require_authenticated(request)
    logger.debug(f"GET /history/search: signature={signature}")
    result = await storage.search_by_signature(signature, exclude_job_id=exclude_job_id)
    return strip_sensitive_from_response(result)


@app.get("/history/stats/{job_name:path}", operation_id="getJobStatsEndpoint")
async def get_job_stats_endpoint(
    request: Request,
    job_name: str,
    exclude_job_id: str = Query(
        default="", description="Exclude results from this job ID"
    ),
) -> dict[str, Any]:
    """Get aggregate statistics for a specific job."""
    _require_authenticated(request)
    logger.debug(f"GET /history/stats/{job_name}")
    result = await storage.get_job_stats(job_name, exclude_job_id=exclude_job_id)
    return strip_sensitive_from_response(result)


@app.post("/history/classify", status_code=201, operation_id="classifyTest")
async def classify_test(request: Request, body: ClassifyTestRequest) -> dict[str, Any]:
    """Classify a test as FLAKY, REGRESSION, etc. Used by AI and humans."""
    _check_allow_list(request)
    _require_reviewer(request)
    logger.debug(
        f"POST /history/classify: test_name={body.test_name!r}, classification={body.classification!r}, "
        f"is_ai_session={bool(auth_principal.get_principal(request).is_ai_session)}"
    )
    test_name = body.test_name.strip()
    classification = body.classification
    reason = body.reason
    job_name = body.job_name
    # Sidecar body_template leaves "{references}" when the model omits the arg.
    references = _sanitize_sidecar_placeholder(body.references)
    classify_job_id = body.job_id
    message = (
        f"User '{auth_principal.get_principal(request).username}' classified '{test_name}' as"
        f" '{classification}' in job {classify_job_id}"
    )

    try:
        if not test_name:
            raise HTTPException(status_code=400, detail="test_name is required")

        if classification == "KNOWN_BUG" and not str(references).strip():
            raise HTTPException(
                status_code=400,
                detail="KNOWN_BUG requires non-empty references (e.g., Jira tickets or historical bug URLs).",
            )

        # Detect AI caller: require BOTH a server-minted AI analysis session
        # (verified in AuthMiddleware) AND source="ai" in the request body.
        # AI_SYSTEM_USERNAME is a reserved system identity (blocked from registration)
        # used consistently for all AI-originated actions (auto-review, classification).
        is_ai_caller = (
            bool(auth_principal.get_principal(request).is_ai_session)
            and body.source == "ai"
        )
        if body.source == "ai" and not is_ai_caller:
            logger.warning(
                "POST /history/classify: ignoring source='ai' from non-AI session "
                "(user=%s, job_id=%r, test_name=%r)",
                auth_principal.get_principal(request).username,
                classify_job_id,
                test_name,
            )

        # Force created_by: AI callers are always attributed to AI_SYSTEM_USERNAME,
        # regardless of the authenticated session username.
        # Human callers must have an authenticated username — reject if missing
        # to prevent misattribution as AI_SYSTEM_USERNAME.
        if not is_ai_caller and not auth_principal.get_principal(request).username:
            raise HTTPException(
                status_code=401, detail="Authentication required to classify tests"
            )
        created_by = (
            AI_SYSTEM_USERNAME
            if is_ai_caller
            else auth_principal.get_principal(request).username
        )

        # Human classifications are visible immediately.
        # AI classifications become visible after analysis completes
        # and calls make_classifications_visible().
        visible = 0 if is_ai_caller else 1

        # What the pattern axis said before this change, so the audit row can
        # read "from → to".
        previous_pattern = ""
        if not is_ai_caller:
            previous_pattern = await storage.get_history_classification(
                classify_job_id,
                test_name,
                child_job_name=job_name,
                child_build_number=body.child_build_number,
            )

        # Look up parent job name from failure_history (with results fallback)
        parent_job_name = await storage.get_parent_job_name_for_test(
            test_name, job_id=classify_job_id
        )

        try:
            classification_id = await storage.set_test_classification(
                test_name=test_name,
                classification=classification,
                reason=reason,
                job_name=job_name,
                parent_job_name=parent_job_name,
                created_by=created_by,
                references=references,
                job_id=classify_job_id,
                child_build_number=body.child_build_number,
                visible=visible,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException as exc:
        await _record_refused_attempt(
            action="classification.override",
            request=request,
            message=message,
            target_type="job",
            target_id=classify_job_id,
            exc=exc,
            details={"test_name": test_name, "to": classification},
        )
        raise
    # A human classification is an override and gets its own row. The AI's own
    # classifications belong to the analysis that produced them (#379), and one
    # row per classified test would bury the rest of the trail.
    if not is_ai_caller:
        await record_audit(
            action="classification.override",
            actor=created_by,
            message=message,
            target_type="job",
            target_id=classify_job_id,
            details={
                "test_name": test_name,
                "from": previous_pattern,
                "to": classification,
            },
            request=request,
        )
    if classify_job_id:
        notify_comments_changed(classify_job_id)
    return {"id": classification_id}


@app.get("/history/classifications", operation_id="getClassifications")
async def get_classifications(
    request: Request,
    test_name: str = Query(default=""),
    classification: str = Query(default=""),
    job_name: str = Query(default=""),
    parent_job_name: str = Query(default=""),
    job_id: str = Query(default=""),
) -> dict[str, Any]:
    """Get test classifications."""
    _require_authenticated(request)
    test_name = _sanitize_sidecar_placeholder(test_name)
    classification = _sanitize_sidecar_placeholder(classification)
    job_name = _sanitize_sidecar_placeholder(job_name)
    parent_job_name = _sanitize_sidecar_placeholder(parent_job_name)
    job_id = _sanitize_sidecar_placeholder(job_id)
    logger.debug(
        f"GET /history/classifications: test_name={test_name!r}, classification={classification!r}, "
        f"job_name={job_name!r}, parent_job_name={parent_job_name!r}, job_id={job_id!r}"
    )
    classifications = await storage.get_test_classifications(
        test_name=test_name,
        classification=classification,
        job_name=job_name,
        parent_job_name=parent_job_name,
        job_id=job_id,
    )
    return strip_sensitive_from_response({"classifications": classifications})


async def scoped_models_for_request(
    request: Request,
) -> ai_catalog.ScopedCatalog:
    """Discover models using the authenticated caller's credential scope."""
    return await ai_catalog.load_scoped_catalog(
        auth_principal.get_principal(request).username
    )


@app.get("/api/ai-models", operation_id="listAiModels")
async def list_ai_models(
    request: Request,
    provider: str = Query(
        "",
        description="Filter by an exact Pi-sidecar provider identifier.",
    ),
) -> dict[str, Any]:
    """List available AI models for one or all configured providers."""
    _require_authenticated(request)
    logger.debug("GET /api/ai-models provider=%s", provider)
    try:
        catalog = await scoped_models_for_request(request)
        if provider:
            exact_provider, models, status_entry = catalog.models_for(provider)
            if not models and status_entry is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unknown Pi-sidecar provider: {exact_provider}",
                )
            payload: dict[str, Any] = {"provider": exact_provider, "models": models}
            if status_entry is not None:
                payload["modelListingSupported"] = status_entry["modelListingSupported"]
                if status_entry.get("unavailable"):
                    payload["unavailable"] = True
            return strip_sensitive_from_response(payload)

        # No provider specified — use the shared successful sidecar catalog.
        return strip_sensitive_from_response(
            {
                "providers": catalog.providers,
                "provider_status": dict(catalog.provider_status),
            }
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except Exception:
        logger.warning(
            "Failed to list AI models for provider=%s", provider, exc_info=True
        )
        if provider:
            return strip_sensitive_from_response({"provider": provider, "models": []})
        return strip_sensitive_from_response({"providers": {}, "provider_status": {}})


@app.post("/api/admin/ai-models/refresh", operation_id="refreshAiModels")
async def refresh_ai_models(request: Request) -> dict[str, Any]:
    """Trigger model re-discovery on the sidecar and return updated list."""
    _require_admin(request)
    logger.info("POST /api/admin/ai-models/refresh: refreshing models")
    try:
        from pi_sidecar_client import get_sidecar_client

        client = get_sidecar_client()
        models = await client.refresh_models()
        update_model_catalog(models)
        catalog = build_friendly_catalog(models)
        # A forced refresh also re-reads every deployment-credential listing
        # (#372): the admin asked for live models, and a custom provider keyed
        # from the deployment env has no stored key to refresh.
        deployment_counts = await capture_deployment_provider_listings(force=True)
        logger.info(
            "Model refresh complete: %d models available across %d provider(s)",
            len(models),
            len(catalog),
        )
        payload: dict[str, Any] = {
            "models": models,
            "count": len(models),
            "deployment_providers": deployment_counts,
        }
        # One action id for every model refresh (#379): ``scope`` says whether
        # the whole catalog was re-read or a single provider (see
        # ``refresh_server_provider_models``). Never the model list itself.
        await record_audit(
            action="provider.models_refresh",
            actor=auth_principal.get_principal(request).username,
            message=(
                f"Admin '{auth_principal.get_principal(request).username}' refreshed every provider's"
                f" models ({len(catalog)} providers)"
            ),
            details={"scope": "all", "provider_count": len(catalog)},
            request=request,
        )
        return strip_sensitive_from_response(payload)
    except Exception as exc:
        logger.exception("Failed to refresh AI models")
        refusal = HTTPException(
            status_code=502, detail="Failed to refresh AI models from sidecar"
        )
        await _record_refused_attempt(
            action="provider.models_refresh",
            request=request,
            message=(
                f"Admin '{auth_principal.get_principal(request).username}' refreshed every provider's models"
            ),
            exc=refusal,
            details={"scope": "all"},
        )
        raise refusal from exc


@app.get("/health", operation_id="healthCheck")
async def health_check() -> dict[str, Any]:
    """Basic health check endpoint (legacy, lightweight)."""
    return {"status": "healthy"}


@app.get("/api/version", operation_id="getVersion")
async def get_version() -> dict[str, Any]:
    """Return the application version (lightweight, no dependency checks).

    ``build`` appears only when the image was built with its identity args, so
    the UI can tell "unknown" from an actual ref and a plain ``version``
    consumer keeps seeing exactly what it saw before #520.
    """
    payload: dict[str, Any] = {"version": _get_app_version()}
    build = server_status.read_build_info()
    if build:
        payload["build"] = build
    logger.debug("Reported version %s build %s", payload["version"], build)
    return payload


@app.get("/api/health", operation_id="healthCheckDetailed")
async def health_check_detailed() -> Response:
    """Detailed health endpoint with dependency checks and error rates.

    Returns:
        200 for healthy/degraded, 503 for unhealthy.
    """
    settings = get_settings()
    db_path = str(storage.DB_PATH)
    result = await build_health_response(settings, db_path)
    status_code = 200 if health_up_from_status(result["status"]) else 503
    return JSONResponse(content=result, status_code=status_code)


@app.get("/api/admin/component-versions", operation_id="adminGetComponentVersions")
async def admin_get_component_versions(request: Request) -> dict[str, Any]:
    """Installed AI-sidecar component versions (admin only).

    Split from the public /api/health response so exact versions are never
    disclosed without authentication (fingerprinting surface).
    """
    _require_admin(request)
    return strip_sensitive_from_response({"components": await get_component_versions()})


# Dedicated daemon worker for the /metrics filesystem probe. It is not a
# ThreadPoolExecutor: the executor's workers are joined at interpreter exit, so a probe
# stuck in a filesystem call (a hung mount) would block shutdown. A daemon thread is
# never joined — the stuck probe simply dies with the process — and the single-slot
# mailbox means a timed-out scrape never leaves work queued behind it: a new scrape
# displaces the pending request, so the worker only ever runs the most recent one. A
# timeout cancels the wait, not the probe, so later scrapes each pay the 2 s timeout
# until the hung call returns.
_DATA_PROBE_TIMEOUT_SECONDS = 2.0
_data_probe_mailbox: deque[tuple[Callable[[], Any], list[Any]]] = deque()
# Wakes the worker; deque.append/popleft are atomic, so no other lock is needed.
_data_probe_ready = threading.Event()


def _data_probe_worker() -> None:
    while True:
        _data_probe_ready.wait()
        _data_probe_ready.clear()
        try:
            func, box = _data_probe_mailbox.popleft()
        except IndexError:
            continue
        try:
            box.append(func())
        except Exception:
            # A result must land in the box either way, or the scrape waits out its
            # whole timeout for a worker that is already done.
            box.append(None)
            logger.debug("Data usage probe failed", exc_info=True)


threading.Thread(target=_data_probe_worker, name="data-probe", daemon=True).start()


@app.get("/api/admin/server-status", operation_id="adminServerStatus")
async def admin_server_status(request: Request) -> dict[str, Any]:
    """Live server status for the admin page (admin only, read-only).

    Disk, CPU, memory, process, database, sidecar and the warnings derived from
    them. Every block reports its own ``available`` flag: a probe that cannot
    read what it needs degrades that block, never the request.
    """
    _require_admin(request)
    return strip_sensitive_from_response(
        await server_status.collect_server_status(
            db_path=storage.DB_PATH,
            transcripts_dir=sidecar_transcripts.resolve_transcripts_dir(),
            log_dir=Path(_LOG_FILE).parent if _LOG_FILE else None,
            sse_clients=_sse_client_count(),
            chat_turns=_chat_turns_in_flight(),
        )
    )


@app.get("/metrics", operation_id="prometheusMetrics")
async def prometheus_metrics() -> Response:
    """Prometheus metrics endpoint."""
    # Compute health_up from a lightweight health check
    settings = get_settings()
    db_path = str(storage.DB_PATH)
    try:
        health = await build_health_response(settings, db_path)
        health_up = health_up_from_status(health["status"])
    except Exception:
        logger.debug("Failed to compute health status for metrics", exc_info=True)
        health_up = 0

    # Count active analyses, and the age of the longest-running one. Both here, in
    # this try: the health handler above sets health_up = 0, so a failed age read
    # there would publish a false rootcoz_health_up 0 and a false health_down.
    active_analyses: int | None = None
    oldest_analysis_age_seconds: int | None = None
    try:
        active_analyses = await storage.count_active_analyses()
        oldest_analysis_age_seconds = storage.elapsed_seconds_since(
            await storage.oldest_running_analysis_started_at()
        )
    except Exception:
        logger.debug("Failed to compute active analyses for metrics", exc_info=True)

    # Filesystem probe for the data directory. Never raises: a failing or timing-out
    # probe leaves the gauges absent so the scrape still answers 200.
    data_used_bytes: int | None = None
    data_capacity_bytes: int | None = None
    try:
        box: list[Any] = []
        # Single slot: a displaced request is answered with None right away, otherwise
        # its scrape waits out the whole timeout for a probe that will never run.
        while _data_probe_mailbox:
            try:
                _, displaced_box = _data_probe_mailbox.popleft()
            except IndexError:  # the worker took it first
                break
            displaced_box.append(None)
        request = (partial(read_data_usage, db_path), box)
        _data_probe_mailbox.append(request)
        _data_probe_ready.set()
        try:
            async with asyncio.timeout(_DATA_PROBE_TIMEOUT_SECONDS):
                while not box:
                    await asyncio.sleep(0.05)
        finally:
            # Withdraw an abandoned request so the worker does not run it later.
            with contextlib.suppress(ValueError):
                _data_probe_mailbox.remove(request)
        probe_result = box[0]
        if probe_result is not None:
            data_used_bytes, data_capacity_bytes = probe_result
    except Exception:
        logger.debug("Failed to read data usage for metrics", exc_info=True)

    return Response(
        content=render_prometheus_metrics(
            health_up=health_up,
            active_analyses=active_analyses,
            oldest_analysis_age_seconds=oldest_analysis_age_seconds,
            audit_write_failures=audit_health_check()["write_failures"],
            data_used_bytes=data_used_bytes,
            data_capacity_bytes=data_capacity_bytes,
        ),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


# Module-level cache for GitHub release data (raw filtered release list)
_release_cache: dict[str, Any] = {}
_RELEASE_CACHE_TTL = 3600  # 1 hour
_RELEASE_FAILURE_TTL = 60
_release_cache_lock = asyncio.Lock()

# The release list endpoint and payload shaping constants (#341)
_RELEASES_LIST_URL = "https://api.github.com/repos/myk-org/rootcoz/releases"
_RELEASES_PER_PAGE = 20
_RELEASES_PAYLOAD_BOUND = 15
# Enough eligible releases to fill the aggregate plus the latest slot
_RELEASES_FETCH_TARGET = _RELEASES_PAYLOAD_BOUND + 1
# Hard cap on the page walk so a repo of only drafts/prereleases terminates
_RELEASES_MAX_PAGES = 5


_VERSION_RE = re.compile(r"^(\d+(?:\.\d+)*)(?:([.\-])(.+))?(?:\+(.*))?$")
# Suffixes that make a version a PRERELEASE of its numbers (semver §9 + dev)
_PRERELEASE_PREFIXES = ("dev", "a", "alpha", "b", "beta", "rc", "pre")

# A parsed version: numeric components + prerelease identifiers.
# ``prerelease`` is None for releases (and for post/local builds, which are
# never older than their release); a tuple of sortable identifiers for
# prereleases — numeric identifiers sort below alphanumeric ones (semver §11.4).
ParsedVersion = tuple[tuple[int, ...], tuple[tuple[int, int, str], ...] | None]


def _prerelease_identifier(identifier: str) -> tuple[int, int, str]:
    """Sortable semver prerelease identifier (numeric < alphanumeric)."""
    if identifier.isdigit():
        return (0, int(identifier), "")
    return (1, 0, identifier)


def _parse_version(version: str) -> ParsedVersion | None:
    """Parse a semver-ish version; None when unparseable.

    ``v4.7.0`` → ``((4, 7, 0), None)``; ``4.7.0-rc2`` → ``((4, 7, 0), ((1, 0, "rc"), (0, 2, "")))``.
    Post-releases (``.post1``) and local/build labels (``+local``) are not
    prereleases — a server running them is not older than the release.
    """
    if len(version) > 128:
        return None
    match = _VERSION_RE.match(version.strip().lstrip("vV"))
    if not match:
        return None
    nums = tuple(int(part) for part in match.group(1).split("."))
    # Build metadata ("+local", "+build.5") is ignored entirely; only a
    # "."/"-" separated suffix can make this a prerelease or post-release
    suffix = (match.group(3) or "").lower()
    if not suffix or suffix.startswith("post"):
        return nums, None
    identifiers = suffix.split(".")
    if identifiers[0].isdigit() or any(
        suffix.startswith(prefix) for prefix in _PRERELEASE_PREFIXES
    ):
        return nums, tuple(_prerelease_identifier(i) for i in identifiers)
    # Unrecognized suffix — treat as the plain release, never older
    return nums, None


def _padded(numbers: tuple[int, ...], width: int) -> tuple[int, ...]:
    """Zero-pad numeric components so 4.7 compares equal to 4.7.0."""
    return numbers + (0,) * (width - len(numbers))


def _compare_prerelease(
    first: tuple[tuple[int, int, str], ...] | None,
    second: tuple[tuple[int, int, str], ...] | None,
) -> int:
    """Semver prerelease precedence: negative when first < second.

    A release (None) sorts above any prerelease; identifiers compare
    left-to-right (numeric numerically, alphanumeric lexically), and a
    shorter identifier list sorts below a longer one when it is a prefix.
    """
    if first is None and second is None:
        return 0
    if first is None:
        return 1
    if second is None:
        return -1
    for left, right in zip(first, second):
        if left != right:
            return -1 if left < right else 1
    if len(first) == len(second):
        return 0
    return -1 if len(first) < len(second) else 1


def _is_newer_release(release_version: str, server_version: str) -> bool | None:
    """True when the release is strictly newer than the running version.

    None when either side is unparseable (e.g. ``"unknown"``) — an
    indeterminate comparison must never become a definite update notice.
    """
    release = _parse_version(release_version)
    server = _parse_version(server_version)
    if release is None or server is None:
        return None
    width = max(len(release[0]), len(server[0]))
    rel = _padded(release[0], width)
    srv = _padded(server[0], width)
    if rel != srv:
        return rel > srv
    return _compare_prerelease(release[1], server[1]) > 0


def _is_same_release(release_version: str, server_version: str) -> bool | None:
    """True when both sides denote the same release (equivalent spellings).

    ``4.7`` == ``4.7.0`` == ``4.7.0.post1``; ``4.7.0-rc1`` != ``4.7.0``.
    None when either side is unparseable.
    """
    release = _parse_version(release_version)
    server = _parse_version(server_version)
    if release is None or server is None:
        return None
    width = max(len(release[0]), len(server[0]))
    if _padded(release[0], width) != _padded(server[0], width):
        return False
    return _compare_prerelease(release[1], server[1]) == 0


def _release_sort_key(
    entry: dict[str, Any], width: int
) -> tuple[int, tuple[int, ...], tuple[Any, ...]]:
    """Rank a release entry for a newest-first sort; unparseable last.

    GitHub lists releases by publication date, not version order (#341) —
    an out-of-order publish must not misreport the latest release.
    """
    parsed = _parse_version(entry["version"])
    if parsed is None:
        # Rank 0 loses to any parseable version under the descending sort
        return (0, (), ())
    numbers, prerelease = parsed
    # A release (no prerelease) sorts above any prerelease of the same numbers
    pre_key = (1,) if prerelease is None else (0, *prerelease)
    return (1, _padded(numbers, width), pre_key)


def _release_payload(
    releases: list[dict[str, Any]], since: str | None = None
) -> dict[str, Any]:
    """Build the /api/releases/latest payload from a release list.

    Top-level fields describe the newest release (unchanged shape, #333);
    ``releases`` aggregates every release strictly newer than the baseline,
    oldest→newest, bounded at 15 entries (#341). The baseline is the running
    server version in update-nag mode (a stale ``since`` must not resurface
    already-installed releases); otherwise the older of ``since`` (when
    parseable) and the server version — a ``since`` newer than the server
    (browser saved a higher version, server rolled back) is clamped down so
    releases between the two are not skipped.
    """
    server_version = _get_app_version()
    entries = [
        {
            # GitHub can send explicit JSON nulls — normalize so the
            # frontend never trips on them (#341)
            "version": (r.get("tag_name") or "").lstrip("v"),
            "name": r.get("name") or "",
            "body": r.get("body") or "",
            "published_at": r.get("published_at") or "",
            "html_url": r.get("html_url") or "",
        }
        for r in releases
    ]
    width = max(
        (len(p[0]) for e in entries if (p := _parse_version(e["version"]))),
        default=0,
    )
    # Stable newest-first sort: unparseable and equal versions keep API order
    entries.sort(key=lambda e: _release_sort_key(e, width), reverse=True)
    latest = (
        entries[0]
        if entries
        else {
            "version": "",
            "name": "",
            "body": "",
            "published_at": "",
            "html_url": "",
        }
    )
    if _is_newer_release(latest["version"], server_version):
        # Update nag: only what the running server is missing (#341)
        baseline = server_version
    elif (
        since and _parse_version(since) and not _is_newer_release(since, server_version)
    ):
        baseline = since
    else:
        baseline = server_version
    newer = [e for e in entries if _is_newer_release(e["version"], baseline)]
    # The list is newest-first: keep the newest 15, then flip to oldest-first
    newer = list(reversed(newer[:_RELEASES_PAYLOAD_BOUND]))
    return {
        "version": latest["version"],
        "name": latest["name"],
        "body": latest["body"],
        "published_at": latest["published_at"],
        "html_url": latest["html_url"],
        "server_version": server_version,
        # The What's New dialog must not advertise features the running
        # server does not have (#333) — compare against the running version.
        # None = indeterminate (unparseable version), never a definite nag.
        "update_available": _is_newer_release(latest["version"], server_version),
        # Explicit equivalence decision so the dialog never string-compares
        # versions: 4.7 and 4.7.0 are the same release. None = indeterminate.
        "running_latest": _is_same_release(latest["version"], server_version),
        "releases": newer,
    }


@app.get("/api/releases/latest", operation_id="getLatestRelease")
async def get_latest_release(since: str | None = None) -> JSONResponse:
    """Return the latest GitHub release info (cached for 1 hour).

    Used by the What's New dialog. ``since`` sets the aggregation baseline
    for the ``releases`` array (#341); it defaults to the running server
    version. Falls back gracefully if GitHub is unreachable.
    """

    def _current_token() -> tuple[str, str]:
        secret = get_settings().github_token
        token = secret.get_secret_value().strip() if secret else ""
        digest = hashlib.sha256(
            token.encode("utf-8", errors="surrogatepass")
        ).hexdigest()
        return token, digest

    def _cached_response(now: float, token_digest: str) -> JSONResponse | None:
        cached = _release_cache.get("releases")
        if cached is not None and (
            now - _release_cache.get("fetched_at", 0) < _RELEASE_CACHE_TTL
        ):
            return JSONResponse(content=_release_payload(cached, since))
        failed_at = _release_cache.get("failed_at")
        if (
            failed_at is not None
            and _release_cache.get("failed_token_digest") == token_digest
            and now - failed_at < _RELEASE_FAILURE_TTL
        ):
            logger.debug("Serving fallback GitHub releases during failure cooldown")
            return JSONResponse(
                content=_release_payload(cached if cached is not None else [], since)
            )
        return None

    token, token_digest = _current_token()
    now = _time.monotonic()
    if (hit := _cached_response(now, token_digest)) is not None:
        return hit

    async with _release_cache_lock:
        token, token_digest = _current_token()
        now = _time.monotonic()
        if (hit := _cached_response(now, token_digest)) is not None:
            return hit

        result_releases: list[dict[str, Any]] = []
        try:
            headers: dict[str, str] = {"Accept": "application/vnd.github.v3+json"}
            if token:
                if not all(0x21 <= ord(ch) <= 0x7E for ch in token):
                    raise ValueError(
                        "Configured GitHub token contains invalid HTTP header characters"
                    )
                headers["Authorization"] = f"Bearer {token}"
            async with httpx.AsyncClient(timeout=10) as client:
                releases: list[dict[str, Any]] = []
                for page in range(1, _RELEASES_MAX_PAGES + 1):
                    resp = await client.get(
                        _RELEASES_LIST_URL,
                        params={
                            "per_page": _RELEASES_PER_PAGE,
                            "page": page,
                        },
                        headers=headers,
                    )
                    resp.raise_for_status()
                    batch = resp.json()
                    if not isinstance(batch, list):
                        raise TypeError(
                            "Unexpected GitHub releases payload: expected list"
                        )
                    for r in batch:
                        if r.get("draft") or r.get("prerelease"):
                            continue
                        if (
                            not isinstance(r.get("tag_name"), str)
                            or not r["tag_name"].strip()
                        ):
                            raise ValueError("Unexpected GitHub release entry shape")
                        for k in ("name", "body", "published_at", "html_url"):
                            v = r.get(k)
                            if v is not None and not isinstance(v, str):
                                raise ValueError(
                                    "Unexpected GitHub release entry shape"
                                )
                    releases.extend(
                        r
                        for r in batch
                        if not r.get("draft") and not r.get("prerelease")
                    )
                    if (
                        len(batch) < _RELEASES_PER_PAGE
                        or len(releases) >= _RELEASES_FETCH_TARGET
                    ):
                        break
            _release_cache["releases"] = releases
            _release_cache["fetched_at"] = now
            _release_cache.pop("failed_at", None)
            _release_cache.pop("failed_token_digest", None)
            logger.info("Fetched %d GitHub releases", len(releases))
            result_releases = releases
        except Exception:
            _release_cache["failed_at"] = _time.monotonic()
            _release_cache["failed_token_digest"] = token_digest
            logger.debug(
                "Failed to fetch GitHub releases (cooldown=%ds)",
                _RELEASE_FAILURE_TTL,
                exc_info=True,
            )
            result_releases = _release_cache.get("releases", [])
        return JSONResponse(content=_release_payload(result_releases, since))


def _resolve_frontend_public_file(filename: str) -> Path | None:
    """Locate a static file in built frontend/dist/ with dev fallback to frontend/public/."""
    candidate = _FRONTEND_DIR / filename
    if candidate.is_file():
        return candidate
    fallback = _FRONTEND_DIR.parent / "public" / filename
    if fallback.is_file():
        return fallback
    return None


_favicon_cache: tuple[Path, bytes] | None = None


def _serve_favicon() -> Response:
    """Serve the single-source SVG favicon from frontend dist/ or public/."""
    global _favicon_cache
    if _favicon_cache is not None and _favicon_cache[0] == _FRONTEND_DIR:
        content = _favicon_cache[1]
    else:
        favicon_file = _resolve_frontend_public_file("favicon.svg")
        if favicon_file is None:
            logger.warning(
                "Favicon asset not found in %s or public fallback", _FRONTEND_DIR
            )
            raise HTTPException(status_code=404, detail="Favicon not found")
        logger.debug("Serving favicon from %s", favicon_file)
        content = favicon_file.read_bytes()
        _favicon_cache = (_FRONTEND_DIR, content)
    return Response(
        content=content,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    """Serve the application favicon as an SVG image."""
    return _serve_favicon()


@app.get("/favicon.svg", include_in_schema=False)
async def favicon_svg() -> Response:
    """Serve the application SVG favicon."""
    return _serve_favicon()


@app.get("/sw.js", include_in_schema=False)
async def service_worker() -> Response:
    """Serve the service worker for push notifications."""
    sw_file = _resolve_frontend_public_file("sw.js")
    if sw_file is None:
        raise HTTPException(status_code=404, detail="Service worker not found")
    return Response(
        content=sw_file.read_text(encoding="utf-8"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


def _serve_spa() -> HTMLResponse:
    """Read and serve the React SPA index.html."""
    index_file = _FRONTEND_DIR / "index.html"
    if not index_file.is_file():
        raise HTTPException(status_code=404, detail="Frontend not built")
    # no-cache: the shell names the hashed bundle, so a stale shell keeps loading
    # the previous deploy's UI until a hard refresh.
    return HTMLResponse(
        content=index_file.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-cache"},
    )


# --- Auth endpoints ---


async def _read_json_object(request: Request) -> dict[str, Any]:
    """Parse request body as a JSON object. Raises HTTPException on invalid input."""
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="JSON body must be an object")
    return body


def _require_admin(request: Request) -> None:
    """Raise 403 if the request is not from an authenticated admin."""
    auth_principal.require_admin(request)


def _require_can_view_reports(request: Request) -> None:
    """Raise 403 unless the caller may access /api/reports/*."""
    auth_principal.require_can_view_reports(request)


def _require_authenticated(request: Request) -> None:
    """Raise 401 if the request has no authenticated username."""
    auth_principal.require_authenticated(request)


def _require_reviewer(request: Request) -> None:
    """Raise 403 if the request is not from at least a reviewer."""
    auth_principal.require_reviewer(request)


def _require_operator(request: Request) -> None:
    """Raise 403 if the request is not from an operator or admin."""
    auth_principal.require_operator(request)


def _get_job_submitter(result: dict[str, Any]) -> str:
    """Extract the submitted_by username from a stored result dict."""
    result_data = result.get("result") or {}
    return (result_data.get("request_params") or {}).get("submitted_by", "")


def _check_allow_list(request: Request) -> None:
    """Raise 403 if the requesting user is not on the allow list."""
    auth_principal.check_allow_list(request, get_settings())


async def _login_authentication_method(request: Request, settings: Settings) -> str:
    """How the caller of ``POST /api/auth/login`` was authenticated (#379).

    The endpoint's own credential is the API key, but an admin reading the row
    needs the whole answer: an identity the trusted proxy vouched for (SSO),
    a caller who already holds a live session, or a key typed by a fresh
    client. The proxy wins because it is the outermost credential; a live
    session beats the key because the caller was already logged in.
    """
    # Deliberately NOT the chain order in rootcoz.auth.registry: here the
    # question is which credential named the caller at login time, and the proxy
    # is the outermost of them.
    if settings.trust_proxy_headers:
        proxy_user = request.headers.get(auth_proxy.PROXY_USER_HEADER, "").strip()
        if proxy_user:
            return "proxy"
    session_token = read_cookie(request, SESSION_COOKIE)
    if session_token and await storage.get_session(session_token):
        return "session"
    return "api_key"


async def _login_failure_reason(
    *,
    overlong: bool,
    username: str,
    settings: Settings,
    account: dict[str, Any] | None,
) -> str:
    """Why a login attempt was refused (#379), from the decisions already made.

    ``bad_key`` means the username names an account and the key did not match
    it; ``unknown_user`` is reserved for a username that names nothing. Which
    of the two it is never reaches the caller — both answers are the same 401.

    ``blocked`` is not decided here: a pending/rejected account is refused on
    its own ``auth.login_blocked`` row, after the key was verified. The extra
    read below only runs for a key that belongs to no account, so a login that
    the key resolves never pays for it.
    """
    if overlong:
        return "overlong"
    if account is not None or (username == "admin" and settings.admin_key):
        # The key resolved to a real account, or the name is the bootstrap
        # admin, which exists outside the users table.
        return "bad_key"
    known = await storage.get_user_by_username(username) is not None
    return "bad_key" if known else "unknown_user"


async def _lock_after_failed_login(
    username: str, settings: Settings, request: Request
) -> dict[str, Any] | None:
    """Count a failed login and write ``auth.account_locked`` at the threshold.

    Returns the state from :func:`storage.record_failed_login` (``None`` for a
    username that names no account, which never increments anything). The lock
    is the security event: one row, with the threshold that fired and how many
    attempts reached it.

    Lockout is active only when ``login_lockout_enabled`` is true AND the
    threshold is positive: either one off means no counting and no lock, so a
    later threshold change cannot lock an account on failures suffered while
    lockout was off.
    """
    threshold = (
        settings.login_lockout_threshold if settings.login_lockout_enabled else 0
    )
    state = await storage.record_failed_login(username, threshold=threshold)
    if state is not None and state["newly_locked"]:
        logger.warning(
            "Account '%s' locked after %d consecutive failed logins (threshold %d)",
            username,
            state["failed_attempts"],
            threshold,
        )
        await record_audit(
            action="auth.account_locked",
            actor=username,
            message=(
                f"Account '{username}' locked after {state['failed_attempts']}"
                f" consecutive failed logins (threshold {threshold})"
            ),
            target_type="user",
            target_id=username,
            outcome="failure",
            details={
                "threshold": threshold,
                "failed_attempts": state["failed_attempts"],
            },
            request=request,
        )
    return state


@app.post("/api/auth/login", operation_id="login")
async def login(request: Request) -> JSONResponse:
    """Authenticate any user with username + API key.

    Returns a session cookie and user info including ``can_view_reports``
    (True for admins; otherwise the stored DB flag).
    """
    body = await _read_json_object(request)

    username = str(body.get("username", "")).strip().lower()
    api_key = str(body.get("api_key", ""))

    overlong = len(username) > _LOGIN_MAX_USERNAME_LENGTH
    if overlong:
        # An over-long name cannot name an account (usernames are at most 50
        # characters), so it is refused like any bad credential. Keep the
        # attempt visible in the trail, but bounded, so the row never grows
        # with the request body.
        username = f"{username[:_LOGIN_MAX_USERNAME_LENGTH]}…"

    if not username or not api_key:
        raise HTTPException(status_code=400, detail="Username and api_key are required")

    settings = get_settings()
    # Credential verification lives with the auth strategies; audit rows,
    # lockout, approval gating, session creation and cookies stay in this route.
    verified = await auth_password.PasswordLogin().verify(username, api_key, settings)
    authenticated = verified.authenticated
    is_admin = verified.is_admin
    resolved_role = verified.role
    can_view_reports = verified.can_view_reports
    can_use_server_providers = verified.can_use_server_providers
    can_use_free_providers = verified.can_use_free_providers
    account = verified.account

    if not authenticated:
        reason = await _login_failure_reason(
            overlong=overlong, username=username, settings=settings, account=account
        )
        await record_audit(
            action="auth.login_failed",
            actor=username or "anonymous",
            message=f"Failed login attempt for username '{username}' ({reason})",
            target_type="user",
            target_id=username,
            outcome="failure",
            details={"reason": reason},
            request=request,
        )
        locked = await _lock_after_failed_login(username, settings, request)
        logger.debug(
            "Login refused for '%s' (%s) failed_attempts=%s newly_locked=%s",
            username,
            reason,
            locked["failed_attempts"] if locked else 0,
            bool(locked and locked["newly_locked"]),
        )
        raise HTTPException(status_code=401, detail="Invalid username or API key")

    # Lockout and disable state is refused with the same body as a wrong key:
    # the caller learns "not allowed", never which of the three applied.
    block_reason = await storage.settle_login_attempt(username)
    if block_reason is not None:
        await _record_account_blocked(
            username=username,
            reason=block_reason,
            role=resolved_role,
            request=request,
        )
        raise HTTPException(status_code=401, detail="Invalid username or API key")

    # Check pending/rejected status before creating a session (non-admin only)
    if auth_approval.approval_gate_applies(is_admin=is_admin, settings=settings):
        user_status = await storage.get_user_status(username)
        blocked = auth_approval.blocked_user_status_response(user_status, settings)
        if blocked is not None:
            await record_audit(
                action="auth.login_blocked",
                actor=username,
                message=f"Login blocked for {user_status} user '{username}'",
                actor_role=resolved_role,
                target_type="user",
                target_id=username,
                outcome="denied",
                details={"status": user_status, "reason": "blocked"},
                request=request,
            )
            return blocked

    session_token = await storage.create_session(
        username, is_admin=is_admin, role=resolved_role
    )
    response = JSONResponse(
        content={
            "username": username,
            "role": resolved_role,
            "is_admin": is_admin,
            "can_view_reports": can_view_reports,
            "can_use_server_providers": can_use_server_providers,
            "can_use_free_providers": can_use_free_providers,
        }
    )
    set_session_cookie(response, session_token, secure=settings.secure_cookies)
    set_username_cookie(response, username, secure=settings.secure_cookies)
    await record_audit(
        action="auth.login",
        actor=username,
        message=f"Login success: user='{username}' is_admin={is_admin}",
        actor_role=resolved_role,
        is_admin=is_admin,
        target_type="user",
        target_id=username,
        details={"method": await _login_authentication_method(request, settings)},
        request=request,
    )
    return response


@app.post("/api/auth/logout", operation_id="logout")
async def logout(request: Request) -> JSONResponse:
    """Clear the session, and say where to end the provider's session too.

    Callable while anonymous: a cookie that outlived its session TTL still names
    the provider whose session should end, and the audit actor is read from that
    row rather than from the middleware.
    """
    session_token = read_cookie(request, SESSION_COOKIE)
    session = (
        await storage.get_session_identity(session_token) if session_token else None
    )
    auth_provider = session["auth_provider"] if session else None
    principal = auth_principal.get_principal(request)
    actor = (session["username"] if session else "") or principal.username
    if session_token:
        await storage.delete_session(session_token)
    settings = get_settings()
    idp_logout_url, idp_logout_reason = await auth_sso_flows.idp_logout_url(
        auth_provider, settings
    )
    response = JSONResponse(content={"ok": True, "idp_logout_url": idp_logout_url})
    clear_session_cookie(response, secure=settings.secure_cookies)
    if session is not None or actor:
        await record_audit(
            action="auth.logout",
            actor=actor,
            message=f"Logout: user='{actor or 'anonymous'}'",
            actor_role=(session["role"] if session else None),
            is_admin=bool(session and session["is_admin"]),
            target_type="user",
            target_id=actor,
            details={
                "session_cleared": bool(session_token),
                "idp_logout": idp_logout_reason,
            },
            request=request,
        )
    return response


@app.get("/api/auth/me", operation_id="authMe")
async def auth_me(request: Request) -> JSONResponse:
    """Return current user info from the typed :class:`Principal`."""
    principal = auth_principal.get_principal(request)
    return JSONResponse(
        content={
            "username": principal.username,
            "role": principal.role,
            "is_admin": principal.is_admin,
            "can_view_reports": principal.can_view_reports,
            "can_use_server_providers": principal.can_use_server_providers,
            "can_use_free_providers": principal.can_use_free_providers,
        }
    )


@app.post("/api/auth/rotate-key", operation_id="rotateOwnKeyEndpoint")
async def rotate_own_key_endpoint(request: Request) -> JSONResponse:
    """Rotate the current user's API key. Returns the new key (shown once).

    The old key and all sessions are invalidated immediately.
    """
    _check_allow_list(request)
    username = auth_principal.get_principal(request).username
    if not username:
        raise HTTPException(status_code=401, detail="Authentication required")
    if username == "admin":
        raise HTTPException(
            status_code=400,
            detail="Bootstrap admin cannot rotate key via this endpoint. Use ADMIN_KEY env var.",
        )

    try:
        new_key = await storage.rotate_own_key(username)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    # Create a new session for the user so they stay logged in
    is_admin = auth_principal.get_principal(request).is_admin
    current_role = auth_principal.get_principal(request).role
    session_token = await storage.create_session(
        username, is_admin=is_admin, role=current_role
    )
    settings = get_settings()

    response = JSONResponse(
        content={"username": username, "new_api_key": new_key},
        headers={"Cache-Control": "no-store"},
    )
    set_session_cookie(response, session_token, secure=settings.secure_cookies)

    await record_audit(
        action="user.self_key_rotate",
        actor=username,
        message=f"User '{username}' rotated their own API key",
        target_type="user",
        target_id=username,
        request=request,
    )
    return response


# --- First-party SSO (issue #197 / #662) ------------------------------------
# Thin HTTP route adapters delegating all browser SSO, first-login ticket,
# identity unlink, and CLI device-flow orchestration to ``rootcoz.auth.sso.flows``.


def _sso_flow_hooks() -> auth_sso_flows.SSOFlowHooks:
    """Build runtime hooks injected into :mod:`rootcoz.auth.sso.flows`."""
    return auth_sso_flows.SSOFlowHooks(
        record_audit=record_audit,
        notify_pending_count_changed=notify_pending_count_changed,
        lock_after_failed_login=_lock_after_failed_login,
        read_json_object=_read_json_object,
    )


@app.get("/api/auth/sso/providers", operation_id="ssoProviders")
async def sso_providers() -> JSONResponse:
    """List the SSO providers this deployment offers."""
    return JSONResponse(content=auth_sso_flows.sso_providers_payload(get_settings()))


@app.get("/api/auth/sso/{provider}/login", operation_id="ssoLogin")
async def sso_login(provider: str, request: Request) -> RedirectResponse:
    """Start an ordinary browser SSO login for one provider."""
    mode = request.query_params.get("mode", auth_sso_state.MODE_LOGIN)
    return await auth_sso_flows.sso_start_flow(
        request, provider, mode, hooks=_sso_flow_hooks()
    )


@app.post("/api/auth/sso/{provider}/login", operation_id="ssoLinkStart")
async def sso_link_start(provider: str, request: Request) -> RedirectResponse:
    """Start attaching a provider identity to the account already signed in."""
    return await auth_sso_flows.sso_start_flow(
        request, provider, auth_sso_state.MODE_LINK, hooks=_sso_flow_hooks()
    )


@app.get("/api/auth/sso/{provider}/callback", operation_id="ssoCallback")
async def sso_callback(provider: str, request: Request) -> Response:
    """Finish a browser SSO login or link callback."""
    return await auth_sso_flows.sso_callback_flow(
        provider, request, hooks=_sso_flow_hooks()
    )


@app.post("/api/auth/sso/ticket", operation_id="ssoTicket")
async def sso_ticket(request: Request) -> JSONResponse:
    """Describe the identity a first-login ticket stands for."""
    return await auth_sso_flows.sso_inspect_ticket_flow(
        request, hooks=_sso_flow_hooks()
    )


@app.post("/api/auth/sso/create", operation_id="ssoCreateAccount")
async def sso_create_account(request: Request) -> Response:
    """Finish a first login by creating an account with the chosen name."""
    return await auth_sso_flows.sso_create_account_flow(
        request, hooks=_sso_flow_hooks()
    )


@app.post("/api/auth/sso/link", operation_id="ssoLinkAccount")
async def sso_link_account(request: Request) -> Response:
    """Finish a first login by connecting the identity to an existing account."""
    return await auth_sso_flows.sso_link_account_flow(request, hooks=_sso_flow_hooks())


@app.post("/api/auth/sso/device/start", operation_id="ssoDeviceStart")
async def sso_device_start(request: Request) -> JSONResponse:
    """Open a CLI device-authorization flow."""
    return await auth_sso_flows.sso_device_start_flow(request, hooks=_sso_flow_hooks())


@app.post("/api/auth/sso/device/poll", operation_id="ssoDevicePoll")
async def sso_device_poll(request: Request) -> JSONResponse:
    """Answer the CLI's poll: pending, slow_down, expired, denied, or approved."""
    return await auth_sso_flows.sso_device_poll_flow(request, hooks=_sso_flow_hooks())


@app.post("/api/auth/sso/device/approve/lookup", operation_id="ssoDeviceApproveLookup")
async def sso_device_approve_lookup(request: Request) -> JSONResponse:
    """Describe a pending code so a signed-in person can recognise it."""
    return await auth_sso_flows.sso_device_lookup_flow(request, hooks=_sso_flow_hooks())


@app.post("/api/auth/sso/device/approve", operation_id="ssoDeviceApprove")
async def sso_device_approve(request: Request) -> JSONResponse:
    """Approve a device code for the signed-in principal."""
    return await auth_sso_flows.sso_device_approve_flow(
        request, hooks=_sso_flow_hooks()
    )


@app.post("/api/auth/register", operation_id="registerUser")
async def register_user(request: Request) -> JSONResponse:
    """Register a new user or generate API key for existing user without one.

    Returns the generated API key (shown once).
    When REQUIRE_APPROVAL is True, new users are created with 'pending' status
    and must be approved by an admin before accessing protected endpoints.
    """
    body = await _read_json_object(request)
    raw_username = body.get("username", "")
    if not isinstance(raw_username, str):
        raise HTTPException(status_code=400, detail="Username must be a string")
    username = raw_username.strip().lower()
    if not username:
        raise HTTPException(status_code=400, detail="Username is required")

    # Block reserved username prefixes (e.g., rootcoz-ai)
    if username.startswith("rootcoz"):
        raise HTTPException(
            status_code=400,
            detail="Usernames starting with 'rootcoz' are reserved for system use",
            headers={"Cache-Control": "no-store"},
        )

    settings = get_settings()
    allowed = settings.allowed_users_set
    if allowed and username.lower() not in allowed:
        raise HTTPException(
            status_code=403, detail="Registration is restricted. Contact an admin."
        )

    # Determine user status based on REQUIRE_APPROVAL setting
    user_status = auth_approval.initial_user_status(settings)

    try:
        _, raw_key = await storage.create_user(username, status=user_status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if user_status == "pending":
        notify_pending_count_changed()

    # Create a session for the user with the default role
    default_role = settings.default_user_role
    session_token = await storage.create_session(
        username, is_admin=False, role=default_role
    )

    content: dict[str, Any] = {
        "username": username,
        "api_key": raw_key,
        "role": default_role,
        "is_admin": False,
        "status": user_status,
    }
    if user_status == "pending":
        content["message"] = (
            "Your account has been created and is awaiting admin approval. "
            "Save this API key \u2014 you'll need it to log in once approved."
        )
    else:
        content["message"] = "Save this API key \u2014 you won't see it again."

    response = JSONResponse(
        content=content,
        headers={"Cache-Control": "no-store"},
    )
    set_session_cookie(response, session_token, secure=settings.secure_cookies)
    set_username_cookie(response, username, secure=settings.secure_cookies)

    await record_audit(
        action="auth.register",
        actor=username,
        message=f"User registered: {username} (status={user_status})",
        target_type="user",
        target_id=username,
        details={"status": user_status, "role": default_role},
        request=request,
    )
    return response


@app.get("/api/auth/needs-key", operation_id="checkNeedsKey")
async def check_needs_key(request: Request) -> JSONResponse:
    """Check if the current user needs to generate an API key.

    Uses session or cookie username to determine if the user needs registration.
    This is a public endpoint — does not require authentication.
    """
    cache_headers = {"Cache-Control": "no-store"}

    # Try session first (authenticated identity)
    session_token = read_cookie(request, SESSION_COOKIE)
    if session_token:
        session = await storage.get_session(session_token)
        if session:
            return JSONResponse(
                content={"needs_key": False, "username": str(session["username"])},
                headers=cache_headers,
            )

    # Check trusted proxy header (SSO)
    settings = get_settings()
    if settings.trust_proxy_headers:
        proxy_user = auth_proxy.proxy_username(request, settings)
        if proxy_user:
            return JSONResponse(
                content={"needs_key": False, "username": proxy_user},
                headers=cache_headers,
            )

    # Fall back to cookie username (for migration — user may need a key)
    cookie_username = read_cookie(request, USERNAME_COOKIE)
    if cookie_username and cookie_username.lower() != "admin":
        has_key = await storage.user_has_key(cookie_username)
        return JSONResponse(
            content={"needs_key": not has_key, "username": cookie_username},
            headers=cache_headers,
        )

    return JSONResponse(
        content={"needs_key": True, "username": ""},
        headers=cache_headers,
    )


@app.get("/api/auth/pending-status", operation_id="pendingStatus")
async def pending_status(request: Request) -> JSONResponse:
    """Return pending status info for unauthenticated users."""
    settings = get_settings()
    content: dict[str, Any] = {
        "status": "pending",
        "message": "Your account is awaiting admin approval. Please wait for an admin to approve your registration.",
    }
    auth_approval.maybe_add_custom_approval_msg(content, settings)
    return JSONResponse(content=content)


# --- User AI credentials ---


async def _credential_user(request: Request) -> str:
    _require_authenticated(request)
    username = auth_principal.get_principal(request).username
    if not await storage.get_user_by_username(username):
        raise HTTPException(
            status_code=403,
            detail="AI credentials require a database user; bootstrap admin has no credential store.",
        )
    return username


@app.get("/api/user/identities", operation_id="getUserIdentities")
async def get_user_identities(request: Request) -> JSONResponse:
    """List the SSO identities linked to the calling account.

    Available to every signed-in role, viewer included: which sign-in methods
    your own account holds is what the settings card renders, and reading it is
    neither a write nor a privilege. The read is scoped to the caller by
    construction — there is no username or provider argument that could point it
    at another account. The writes are the reviewer-level ones: link start,
    link and unlink each call ``_require_reviewer``, which is where the role
    distinction belongs and why the sibling ``delete_user_identity`` checks.

    Self-service only: an account's own linked providers, by provider name and
    the address the provider reported. The provider's subject id is deliberately
    not returned — it is the correlation key, not something a person needs.

    Args:
        request: The authenticated request.

    Returns:
        ``{"identities": [{"provider", "email", "created_at"}],
        "unlinkable": bool}``. ``unlinkable`` is False when a single identity is
        all that connects the account, so a client shows the refusal before the
        person clicks rather than after.

    Raises:
        HTTPException: 401 from the auth middleware, before this handler runs,
            when the request carries no session — with no caller there is no
            account to scope the read to.
    """
    username = auth_principal.get_principal(request).username
    identities = await storage.list_user_identities(username)
    return JSONResponse(
        content=auth_sso_flows.identities_payload(
            identities, has_api_key=await storage.user_has_api_key(username)
        )
    )


@app.delete("/api/user/identities/{provider}", operation_id="deleteUserIdentity")
async def delete_user_identity(provider: str, request: Request) -> JSONResponse:
    """Unlink one provider from the calling account."""
    _require_reviewer(request)
    _check_allow_list(request)
    username = auth_principal.get_principal(request).username
    await auth_sso_flows.unlink_identity_flow(
        request,
        username,
        provider,
        audit_action="auth.identity_unlinked",
        as_admin=False,
        hooks=_sso_flow_hooks(),
    )
    return JSONResponse(content={"ok": True, "provider": provider})


@app.get("/api/user/ai-credentials", operation_id="getUserAiCredentials")
async def get_user_ai_credentials(request: Request) -> JSONResponse:
    """List supported provider IDs and configured flags; never return keys."""
    username = await _credential_user(request)
    # Advertise the sidecar's exact-case provider ids; a key stored under
    # any case spelling folds into the catalog entry it belongs to (the
    # write path canonicalizes, but older rows and cross-case duplicates
    # must not split one provider into two rows).
    supported = await supported_key_providers()
    try:
        configured = await storage.get_user_ai_credentials(username)
    except storage.UnreadableAiCredentialsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    supported_set = set(supported)

    # A legacy row stored under a non-canonical spelling folds into the
    # exact-case catalog entry when one exists; only providers that left
    # the catalog entirely keep their stored spelling (configured, no
    # longer key-supported) so the UI can still render and clear them.
    def _fold(provider: str) -> str:
        # Exact registered spelling wins — two case-differing registered
        # providers must never fold into each other.
        if provider in supported_set:
            return provider
        return next(
            (s for s in supported_set if s.lower() == provider.lower()), provider
        )

    # Drifted legacy spellings (stored under a case variant that is no
    # longer registered) belong to the catalog entry; a stored spelling
    # that is itself registered belongs to that entry alone — the user
    # credential store keeps case-distinct registered providers as
    # separate credentials, so one must never mark the other configured.
    drifted_lower = {p.lower() for p in configured if p not in supported_set}

    providers: list[dict[str, Any]] = [
        {
            "provider": p,
            "configured": p in configured or p.lower() in drifted_lower,
            "supports_user_keys": p in supported_set,
        }
        for p in sorted(supported_set | {_fold(p) for p in configured})
    ]
    return JSONResponse(
        content=strip_sensitive_from_response({"providers": providers}),
        headers={"Cache-Control": "no-store"},
    )


async def _discard_unsaved_chat_response(
    message_id: int,
    job_id: str,
    username: str,
    provider: str,
    session_id: str | None,
    label: str,
) -> None:
    """Revoke an unsaved response and fail only an open placeholder."""
    await _chat_runtime.discard_unsaved_chat_response(
        message_id, job_id, username, provider, session_id, label
    )


async def _discard_unsaved_ai_session(
    session_id: str, username: str, provider: str
) -> None:
    """Tombstone an owned unsaved session before best-effort sidecar deletion."""
    await _chat_runtime.discard_unsaved_ai_session(session_id, username, provider)


async def _revoke_ai_sessions(sessions: list[str]) -> None:
    """Delete revoked sessions without racing a replacement using the same ID."""
    await _chat_runtime.revoke_ai_sessions(sessions)


async def _cleanup_revoked_ai_sessions() -> None:
    """Retry tombstones left by a failed sidecar deletion on the next cleanup."""
    await _chat_runtime.cleanup_revoked_ai_sessions()


class AiCredentialInput(BaseModel):
    api_key: SecretStr
    model: str


def _validate_submitted_api_key(key: str) -> str | None:
    """Rejection detail for a submitted provider key, or None when valid.

    Shared by the user and admin (server provider) credential flows: strip
    Unicode whitespace (including the BOM), cap at 1024 UTF-16 code units.
    """
    try:
        valid = (
            bool(
                key.strip(
                    "\ufeff\u0009\u000a\u000b\u000c\u000d \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
                )
            )
            and len(key.encode("utf-16-le")) // 2 <= 1024
        )
    except UnicodeEncodeError:
        valid = False
    if valid and len(key) < 8:
        valid = False
    return None if valid else "API key must be 8-1024 characters"


async def _canonical_key_provider_id(provider: str) -> str | None:
    """The sidecar's exact-case id for a provider.

    The sidecar's catalog — and its ``/sessions`` endpoint — is
    case-sensitive: it reports mixed-case IDs like ``EnMaaS`` and rejects
    a lowercase spelling, so a caller posting ``enmaas`` passes the
    support gate yet fails sidecar verification as "inconclusive" (#347).
    Verification and storage must therefore use the canonical id this
    returns. ``None`` means the catalog does not list the provider;
    callers gate on that.

    Exact match wins: when the catalog registers two providers that
    differ only by case (``Foo`` and ``foo``), a request for ``foo`` must
    target ``foo`` — case-insensitive fallback only when the submitted
    spelling is not itself registered.
    """
    supported = await supported_key_providers()
    if provider in supported:
        return provider
    lowered = provider.lower()
    for candidate in supported:
        if candidate.lower() == lowered:
            return candidate
    return None


@app.put("/api/user/ai-credentials/{provider:path}", operation_id="setUserAiCredential")
async def set_user_ai_credential(
    provider: str, body: AiCredentialInput, request: Request
) -> JSONResponse:
    """Encrypt and save a key for a sidecar-confirmed provider."""
    username = auth_principal.get_principal(request).username
    message = f"User '{username}' set their {provider} AI credential"
    # The model is known before verification, so a failed row names the key's
    # provider and the model it was checked against (#379) — never the key.
    model = body.model.strip()
    details: dict[str, Any] = {"provider": provider}
    if model:
        details["model"] = model
    replaced = False
    try:
        _require_reviewer(request)
        _check_allow_list(request)
        username = await _credential_user(request)
        # Resolve to the sidecar's exact-case id: the gate below accepts any
        # caller spelling (#347), but verification and storage must use the
        # canonical id or the sidecar rejects the session and the stored row
        # drifts from the catalog's spelling.
        canonical = await _canonical_key_provider_id(provider)
        if canonical is None:
            raise HTTPException(
                status_code=400, detail="Provider does not support session API keys"
            )
        provider = canonical
        details["provider"] = provider
        key = body.api_key.get_secret_value()
        if error := _validate_submitted_api_key(key):
            raise HTTPException(status_code=400, detail=error)
        from rootcoz.ai_client import verify_ai_key

        if not model:
            raise HTTPException(
                status_code=400, detail="Select a model to verify the key"
            )
        outcome = await verify_ai_key(provider, model, key)
        if outcome == "accepted":
            # Read before the write, or every save looks like a replace. Only
            # the exact stored spelling counts: the write below overwrites that
            # key, while a case variant can be a genuinely different provider.
            existing = await storage.get_user_ai_credentials(username)
            replaced = provider in existing
            sessions = await storage.update_user_ai_credential(
                username,
                provider,
                key,
                registered_providers=await registered_provider_ids(),
            )
            await _revoke_ai_sessions(sessions)
    except storage.UnreadableAiCredentialsError as exc:
        refusal = _refusal_exception(exc, status_code=409)
        await _record_refused_attempt(
            action="user.ai_credential_set",
            request=request,
            message=message,
            target_type="provider",
            target_id=provider,
            exc=refusal,
            details={"reason": "unreadable_credentials", **details},
        )
        raise refusal from exc
    except HTTPException as exc:
        await _record_refused_attempt(
            action="user.ai_credential_set",
            request=request,
            message=message,
            target_type="provider",
            target_id=provider,
            exc=exc,
            details=details,
        )
        raise
    except Exception:
        await _record_failed_attempt(
            action="user.ai_credential_set",
            request=request,
            message=message,
            target_type="provider",
            target_id=provider,
            reason="internal_error",
            details=details,
        )
        raise
    message_body = {
        "rejected": "Check the key and selected model; existing credential unchanged.",
        "inconclusive": "Try again when the provider is available; existing credential unchanged.",
    }.get(outcome)
    details["replaced"] = replaced
    if outcome != "accepted":
        details["reason"] = outcome
    await record_audit(
        action="user.ai_credential_set",
        actor=username,
        message=(
            f"User '{username}' set their {provider} AI credential"
            f" (outcome={outcome}, model={model})"
        ),
        target_type="provider",
        target_id=provider,
        outcome="success" if outcome == "accepted" else "failure",
        # ``model`` is what the key was verified against and ``replaced`` tells
        # an add from a rotation afterwards (#379) — never the key itself.
        details=details,
        request=request,
    )
    return JSONResponse(
        content=strip_sensitive_from_response(
            {
                "outcome": outcome,
                "ok": outcome == "accepted",
                **({"message": message_body} if message_body else {}),
            }
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.delete(
    "/api/user/ai-credentials/{provider:path}", operation_id="deleteUserAiCredential"
)
async def delete_user_ai_credential(provider: str, request: Request) -> JSONResponse:
    """Remove one credential; do not reveal whether a key was present.

    Deliberately not allow-list gated. This is self-service revocation: a user
    removed from ALLOWED_USERS must still be able to delete the key they
    previously stored, otherwise taking them off the list leaves a live
    credential they have no way to remove. Adding a key is gated; removing
    one is not.
    """
    _require_reviewer(request)
    username = await _credential_user(request)
    try:
        sessions = await storage.update_user_ai_credential(
            username,
            provider,
            None,
            registered_providers=await registered_provider_ids(),
        )
    except storage.UnreadableAiCredentialsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await _revoke_ai_sessions(sessions)
    await record_audit(
        action="user.ai_credential_delete",
        actor=username,
        message=f"User '{username}' deleted their {provider} AI credential",
        target_type="provider",
        target_id=provider,
        details={"provider": provider},
        request=request,
    )
    return JSONResponse(content={"ok": True}, headers={"Cache-Control": "no-store"})


# --- Filter presets (#179) ---


def _validate_filter_preset_filters(page: str, filters: dict[str, Any]) -> None:
    """Reject unknown or invalid filter preset values for the page with 422."""
    try:
        job_filters.validate_filter_preset_filters(page, filters)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# SQLite integers are signed 64-bit; an out-of-range preset id cannot exist.
# ``SQLITE_INT_MAX`` is imported from ``rootcoz.config`` (single source).


def _validate_preset_id(preset_id: int) -> None:
    """Reject ids SQLite cannot store (404) instead of raising OverflowError."""
    if preset_id < 1 or preset_id > SQLITE_INT_MAX:
        raise HTTPException(status_code=404, detail="Preset not found")


@app.get(
    "/api/user/filter-presets",
    operation_id="listFilterPresets",
    response_model=list[FilterPresetResponse],
)
async def list_filter_presets(
    page: str, request: Request, response: Response
) -> list[FilterPresetResponse]:
    """List the user's personal presets plus all server presets for a page."""
    _require_authenticated(request)
    if page not in job_filters.FILTER_PRESET_PAGES:
        raise HTTPException(
            status_code=422,
            detail="page must be one of: " + ", ".join(job_filters.FILTER_PRESET_PAGES),
        )
    presets = await storage.list_filter_presets(
        auth_principal.get_principal(request).username, page
    )
    response.headers["Cache-Control"] = "no-store"
    return [FilterPresetResponse(**preset) for preset in presets]


@app.post(
    "/api/user/filter-presets",
    operation_id="createFilterPreset",
    response_model=FilterPresetResponse,
    status_code=201,
)
async def create_filter_preset(
    body: CreateFilterPresetRequest, request: Request
) -> FilterPresetResponse:
    """Save a filter combination as a named preset (server scope: operator+)."""
    _require_authenticated(request)
    _check_allow_list(request)
    if body.scope == "server":
        _require_operator(request)
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Preset name cannot be empty")
    _validate_filter_preset_filters(body.page, body.filters)
    try:
        preset = await storage.create_filter_preset(
            auth_principal.get_principal(request).username,
            body.page,
            body.scope,
            name,
            body.filters,
        )
    except storage.FilterPresetLimitExceeded as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except storage.FilterPresetNameConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return FilterPresetResponse(**preset)


@app.put(
    "/api/user/filter-presets/{preset_id}",
    operation_id="updateFilterPresetEndpoint",
    response_model=FilterPresetResponse,
)
async def update_filter_preset_endpoint(
    preset_id: int, body: UpdateFilterPresetRequest, request: Request
) -> FilterPresetResponse:
    """Rename and/or replace the filters of a preset the user may manage."""
    _require_authenticated(request)
    _check_allow_list(request)
    _validate_preset_id(preset_id)
    # Ownership-scoped fetch: another user's personal preset is
    # indistinguishable from a missing one, before any body validation.
    existing = await storage.get_manageable_filter_preset(
        preset_id, auth_principal.get_principal(request).username
    )
    if existing is None:
        raise HTTPException(status_code=404, detail="Preset not found")
    if existing["scope"] == "server":
        _require_operator(request)
    name = body.name.strip() if body.name is not None else None
    if name == "":
        raise HTTPException(status_code=422, detail="Preset name cannot be empty")
    if body.filters is not None:
        _validate_filter_preset_filters(existing["page"], body.filters)
    try:
        preset = await storage.update_filter_preset(
            preset_id,
            auth_principal.get_principal(request).username,
            name,
            body.filters,
        )
    except storage.FilterPresetNotFound as exc:
        raise HTTPException(status_code=404, detail="Preset not found") from exc
    except storage.FilterPresetNameConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return FilterPresetResponse(**preset)


@app.delete(
    "/api/user/filter-presets/{preset_id}",
    operation_id="deleteFilterPresetEndpoint",
    status_code=204,
)
async def delete_filter_preset_endpoint(preset_id: int, request: Request) -> None:
    """Delete a preset the user may manage (own personal or server)."""
    _require_authenticated(request)
    _check_allow_list(request)
    _validate_preset_id(preset_id)
    existing = await storage.get_manageable_filter_preset(
        preset_id, auth_principal.get_principal(request).username
    )
    if existing is None:
        raise HTTPException(status_code=404, detail="Preset not found")
    if existing["scope"] == "server":
        _require_operator(request)
    try:
        await storage.delete_filter_preset(
            preset_id, auth_principal.get_principal(request).username
        )
    except storage.FilterPresetNotFound as exc:
        raise HTTPException(status_code=404, detail="Preset not found") from exc


# --- User token endpoints ---

# Which stored credential field each submitted token belongs to is the field
# itself (#379): "the jira token changed" cannot tell an email from a secret,
# so the audit row names the field. The value is never recorded.
_TRACKER_TOKEN_FIELDS: tuple[str, ...] = (
    "github_token",
    "jira_email",
    "jira_token",
    "jira_sa_token",
)


@app.get("/api/user/tokens", operation_id="getUserTokensEndpoint")
async def get_user_tokens_endpoint(request: Request) -> JSONResponse:
    """Get the current user's saved tokens."""
    username = auth_principal.get_principal(request).username
    if not username:
        raise HTTPException(status_code=401, detail="Username required")
    # Verify user exists in DB (prevents reading tokens for unregistered usernames)
    user = await storage.get_user_by_username(username)
    if not user:
        return JSONResponse(
            content={
                "github_token": "",
                "jira_email": "",
                "jira_token": "",
                "jira_sa_token": "",
            },
            headers={"Cache-Control": "no-store"},
        )
    tokens = await storage.get_user_tokens(username)
    return JSONResponse(
        content=tokens,
        headers={"Cache-Control": "no-store"},
    )


@app.put("/api/user/tokens", operation_id="saveUserTokensEndpoint")
async def save_user_tokens_endpoint(request: Request) -> JSONResponse:
    """Save tokens for the current user. Tokens are encrypted at rest.

    Each field is set independently: an omitted field is left unchanged, an
    empty string or ``null`` clears that one field, and a string sets it.
    Clearing one field never touches the others.
    """
    username = auth_principal.get_principal(request).username
    message = f"User '{username}' saved tracker tokens"
    submitted: list[str] = []
    kwargs: dict[str, str] = {}
    action = "user.tracker_token_set"
    try:
        _require_reviewer(request)
        _check_allow_list(request)
        if not username:
            raise HTTPException(status_code=401, detail="Username required")
        # Verify user exists in DB
        user = await storage.get_user_by_username(username)
        if not user:
            raise HTTPException(
                status_code=404, detail="User not found. Register first."
            )
        body = await _read_json_object(request)

        # Presence-based, so an omitted field keeps its stored value and an
        # empty one clears it. Stringifying first would store a null as the
        # literal "None".
        for field in _TRACKER_TOKEN_FIELDS:
            if field not in body:
                continue
            submitted.append(field)
            value = body[field]
            if value is None:
                kwargs[field] = ""
            elif isinstance(value, str):
                kwargs[field] = value.strip()
            else:
                raise HTTPException(
                    status_code=400, detail=f"{field} must be a string or null"
                )
            if (
                field == "jira_sa_token"
                and kwargs[field]
                and classify_jira_secret(kwargs[field]) is None
            ):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "jira_sa_token must be an ATOA-prefixed Atlassian OAuth "
                        "2.0 credential client secret or an ATST-prefixed "
                        "service-account scoped token — use jira_token for "
                        "regular credentials"
                    ),
                )

        if not kwargs:
            return JSONResponse(content={"ok": True, "saved": False})
        action = (
            "user.tracker_token_delete"
            if not any(kwargs.values())
            else "user.tracker_token_set"
        )

        # One row per field and only for a field that really changed: the
        # profile form resubmits every field on each save, so an unchanged
        # value (or clearing one that was never set) must not write a row. Read
        # the stored values first — afterwards every submitted value trivially
        # "matches".
        stored = await storage.get_user_tokens(username)
        changed = {
            field: value for field, value in kwargs.items() if value != stored[field]
        }
        await storage.save_user_tokens(username, **kwargs)
    except HTTPException as exc:
        # One row for the attempt, never one per submitted field, and never the
        # value that was rejected.
        await _record_refused_attempt(
            action=action,
            request=request,
            message=message,
            target_type="user",
            target_id=username,
            exc=exc,
            details={"fields": submitted},
        )
        raise
    except Exception:
        await _record_failed_attempt(
            action=action,
            request=request,
            message=message,
            target_type="user",
            target_id=username,
            reason="storage_error",
            details={"fields": submitted},
        )
        raise
    logger.debug(f"Saved tokens for user '{username}': {sorted(kwargs)}")
    for field, value in changed.items():
        kind = "set" if value else "delete"
        await record_audit(
            action=f"user.tracker_token_{kind}",
            actor=username,
            message=f"User '{username}' {kind} {field}",
            target_type="user",
            target_id=username,
            details={"field": field},
            request=request,
        )
    return JSONResponse(content={"ok": True, "saved": True})


# --- Admin endpoints ---


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


class _SSELogHandler(logging.Handler):
    """Logging handler that broadcasts formatted records to SSE listeners."""

    def emit(self, record: logging.LogRecord) -> None:
        if not _log_broadcast.has_listeners:
            return
        try:
            _log_broadcast.publish(_ANSI_RE.sub("", self.format(record)))
        except Exception:
            logger.debug("SSE log emit failed", exc_info=True)


# Singleton handler instance — attached to all loggers once.
_sse_log_handler: _SSELogHandler | None = None


def _install_sse_log_handler() -> None:
    """Install SSE broadcast handler on all known loggers.

    simple_logger creates per-module loggers with propagate=False,
    so attaching to the root logger alone catches nothing.
    This mirrors _install_job_id_filter's approach of walking
    every registered logger.
    """
    global _sse_log_handler
    if _sse_log_handler is not None:
        return
    handler = _SSELogHandler()
    handler.setLevel(logging.DEBUG)
    # ``_install_job_id_filter()`` swept the handlers that existed one line
    # before this one, so the stream would otherwise publish untagged lines.
    handler.addFilter(_job_id_filter)
    # Copy formatter from the first RotatingFileHandler we find
    for lg in _known_loggers():
        for h in lg.handlers:
            if isinstance(h, logging.handlers.RotatingFileHandler) and h.formatter:
                handler.setFormatter(h.formatter)
                break
        if handler.formatter:
            break
    # Attach to every logger
    for lg in _known_loggers():
        lg.addHandler(handler)
    _sse_log_handler = handler


_MAX_LOG_TAIL_BYTES = 8 * 1024 * 1024  # 8 MiB hard cap independent of line count
_LOG_TAIL_CHUNK_BYTES = 256 * 1024  # 256 KiB backwards reads


def _read_log_tail(
    path: Path,
    n: int,
    *,
    max_bytes: int = _MAX_LOG_TAIL_BYTES,
    chunk_size: int = _LOG_TAIL_CHUNK_BYTES,
) -> list[str]:
    """Read last ``n`` lines from a log file with a hard max-byte budget.

    Reads backwards in fixed-size chunks until ``n`` lines are collected or
    ``max_bytes`` is reached (whichever first). Intended for ``asyncio.to_thread``.
    """
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        if size == 0:
            return []
        parts: list[bytes] = []
        pos = size
        bytes_read = 0
        newline_count = 0
        while pos > 0 and bytes_read < max_bytes and newline_count <= n:
            to_read = min(chunk_size, pos, max_bytes - bytes_read)
            pos -= to_read
            f.seek(pos)
            chunk = f.read(to_read)
            parts.append(chunk)
            bytes_read += to_read
            newline_count += chunk.count(b"\n")
        raw = b"".join(reversed(parts))
        text = raw.decode("utf-8", errors="replace")
        return text.splitlines()[-n:]


@app.get("/api/admin/logs/stream", operation_id="streamLogs")
async def stream_logs(
    request: Request,
    lines: int = Query(100, ge=1, le=2000, description="Initial tail lines"),
    level: str = Query(
        "", description="Filter by log level (INFO, WARNING, ERROR, DEBUG)"
    ),
) -> StreamingResponse:
    """Stream server logs via SSE (admin only)."""
    _require_admin(request)

    level_filter = level.upper().strip() if level else ""

    def _matches_level(line: str) -> bool:
        if not level_filter:
            return True
        return level_filter in line

    def _log_chunk(line: str) -> str:
        return f"event: log\ndata: {line.replace(chr(10), '  ')}\n\n"

    async def event_generator() -> AsyncIterator[str]:
        admin_auth_check = _make_admin_sse_auth_check(request)
        # Subscribe before reading the tail: a line logged while the tail is
        # being read then lands in the queue instead of falling into the gap
        # between the two sources.
        async with _log_broadcast.subscribe() as subscription:
            # De-duplication: an exact-content multiset of the tail lines. A live
            # line matching one already sent is that same line read twice, so it
            # is skipped once. Cheap, and a duplicate log line is only ever
            # suppressed for the tail window.
            tail_seen: Counter[str] = Counter()

            # Send initial tail from log file
            if _LOG_FILE:
                log_path = Path(_LOG_FILE)
                if log_path.exists():
                    try:
                        tail_lines = await asyncio.to_thread(
                            _read_log_tail, log_path, lines
                        )
                        if not await admin_auth_check():
                            return
                        for line in tail_lines:
                            clean = _ANSI_RE.sub("", line)
                            tail_seen[clean] += 1
                            if _matches_level(clean):
                                if not await admin_auth_check():
                                    return
                                yield _log_chunk(clean)
                    except OSError:
                        pass

            # Stream live logs via the payload broadcast queue
            def _render(line: str) -> str | None:
                if tail_seen[line] > 0:
                    tail_seen[line] -= 1
                    return None
                return _log_chunk(line) if _matches_level(line) else None

            async for chunk in _queue_sse_events(
                request,
                subscription,
                _render,
                auth_check=admin_auth_check,
            ):
                yield chunk

    logger.info(
        "GET /api/admin/logs/stream: streaming logs (lines=%s, level=%s)",
        lines,
        level_filter or "ALL",
    )
    # Recorded once per connection, not per streamed line: the stream is
    # long-lived, and the initial tail is the same request.
    username = auth_principal.get_principal(request).username or "anonymous"
    await record_audit(
        action="logs.stream",
        actor=username,
        message=(
            f"Admin '{username}' streamed server logs"
            f" (lines={lines}, level={level_filter or 'ALL'})"
        ),
        target_type="logs",
        details={"lines": lines, "level": level_filter or "ALL"},
        request=request,
    )
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- Audit trail browsing (#379) ---


def _audit_iso_bound(
    value: str | None, name: str, *, end_of_day: bool = False
) -> str | None:
    """Normalize an ISO 8601 query bound to the stored ``created_at`` format.

    A bare ``YYYY-MM-DD`` means a UTC day: ``since`` starts at 00:00:00 UTC and
    ``until`` (``end_of_day``) runs to the last microsecond of that UTC day. An
    explicit offset is honoured; a naive timestamp is read as UTC. Either way the
    value is converted to UTC and rendered by ``storage.audit_timestamp``, the
    one format the rows are stored in.
    """
    if not value:
        return None
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"{name} must be an ISO 8601 timestamp"
        ) from exc
    if end_of_day and len(raw) == 10:  # date-only YYYY-MM-DD
        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
    return storage.audit_timestamp(parsed)


# CSV column order for the audit export — the documented header. The hash
# columns make the export independently verifiable, row by row;
# ``hash_payload`` is the exact text ``entry_hash`` covers and ``hash_version``
# says which field list that payload was built from (v1 = the original list,
# v2 adds ``throttle_rescue``).
_AUDIT_EXPORT_COLUMNS: tuple[str, ...] = (
    "id",
    "created_at",
    "actor",
    "actor_role",
    "is_admin",
    "action",
    "target_type",
    "target_id",
    "outcome",
    "request_ip",
    "details",
    "hash_version",
    "prev_hash",
    "entry_hash",
    "hash_payload",
)
# Free-text columns can be attacker-controlled (a failed login records the
# typed username), so a spreadsheet would execute a leading formula prefix.
# ``hash_payload`` is JSON object text, which never starts with one.
_AUDIT_EXPORT_TEXT_COLUMNS: frozenset[str] = frozenset(
    {
        "actor",
        "action",
        "target_type",
        "target_id",
        "details",
        "request_ip",
        "hash_payload",
    }
)
_AUDIT_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
# Rows per storage round-trip and the CSV buffer size that triggers a flush:
# an export streams the whole matched set without holding it in memory.
_AUDIT_EXPORT_BATCH = 500
_AUDIT_EXPORT_FLUSH_BYTES = 64 * 1024


def _audit_filter_params(
    actor: Annotated[
        str | None, Query(description="Exact actor username (case-insensitive)")
    ] = None,
    action: Annotated[
        list[str] | None,
        Query(description="Action id; repeat the parameter or comma-separate"),
    ] = None,
    target_type: Annotated[
        str | None, Query(description="Target type, e.g. job")
    ] = None,
    target_id: Annotated[
        str | None, Query(description="Target id, e.g. a job id")
    ] = None,
    outcome: Annotated[
        str | None, Query(description="success, failure, or denied")
    ] = None,
    q: Annotated[
        str | None,
        Query(
            description=(
                "Case-insensitive substring search over actor, target_id, "
                "action and details"
            )
        ),
    ] = None,
    since: Annotated[
        str | None,
        Query(
            description=(
                "ISO 8601 lower bound (inclusive). A date-only value means 00:00 "
                "UTC that day; a naive timestamp is read as UTC."
            )
        ),
    ] = None,
    until: Annotated[
        str | None,
        Query(
            description=(
                "ISO 8601 upper bound (inclusive). A date-only value means the "
                "last microsecond of that UTC day; a naive timestamp is read as UTC."
            )
        ),
    ] = None,
) -> dict[str, Any]:
    """Shared list/export filters, normalized for ``storage.list_audit_events``."""
    actions = [
        part.strip()
        for value in action or []
        for part in value.split(",")
        if part.strip()
    ]
    return {
        "actor": actor or None,
        "action": actions or None,
        "target_type": target_type or None,
        "target_id": target_id or None,
        "outcome": outcome or None,
        "q": q or None,
        "date_from": _audit_iso_bound(since, "since"),
        "date_to": _audit_iso_bound(until, "until", end_of_day=True),
    }


def _audit_csv_cell(name: str, value: Any) -> Any:
    """Neutralize a spreadsheet formula in an attacker-controlled text cell.

    A leading ``=``/``+``/``-``/``@``/tab/CR makes Excel and Sheets treat the
    cell as a formula, so it is quoted with ``'``. A value that already starts
    with ``'`` is quoted too, which keeps the escaping invertible: removing one
    leading apostrophe always recovers the stored value, including one that
    began with an apostrophe. Numeric and id columns keep their value verbatim
    — they are not attacker text and must stay castable.
    """
    if (
        name in _AUDIT_EXPORT_TEXT_COLUMNS
        and isinstance(value, str)
        and value.startswith((*_AUDIT_CSV_FORMULA_PREFIXES, "'"))
    ):
        return f"'{value}"
    return value


def _audit_export_record(event: dict[str, Any]) -> dict[str, Any]:
    """One CSV row: the export columns, ``details`` as its stored JSON text."""
    record: dict[str, Any] = {}
    for name in _AUDIT_EXPORT_COLUMNS:
        value = event.get(name)
        if name == "details":
            value = json.dumps(value or {}, ensure_ascii=False, separators=(",", ":"))
        elif name == "is_admin":
            value = int(bool(value))
        record[name] = _audit_csv_cell(name, "" if value is None else value)
    return record


def _audit_public_event(event: dict[str, Any]) -> dict[str, Any]:
    """Strip credential fields from an audit event before it leaves the API.

    ``details`` can nest a ``request_params`` blob, which the shared
    :func:`strip_sensitive_from_response` (a no-op one level up) redacts.
    """
    details = event.get("details")
    if isinstance(details, dict):
        event = {**event, "details": strip_sensitive_from_response(details)}
    return strip_sensitive_from_response(event)


def _audit_export_event(event: dict[str, Any]) -> dict[str, Any]:
    """Public event plus ``hash_payload``: the bytes ``entry_hash`` covers.

    Verification is then ``sha256(hash_payload + prev_hash) == entry_hash``,
    with nothing re-mapped. A row written before details were scrubbed carries
    its secrets in those bytes, so the raw fields are withheld when read-time
    redaction changed the details: an unverifiable row beats a leaked
    credential.
    """
    public = _audit_public_event(event)
    if public["details"] == event["details"]:
        return public
    return {
        name: value
        for name, value in public.items()
        if name not in {"details_raw", "hash_payload"}
    }


def _audit_action_label(action: str) -> str:
    """Human label for an action id: ``auth.login_failed`` → ``Auth Login Failed``."""
    return action.replace(".", " ").replace("_", " ").title()


@app.get("/api/admin/audit", operation_id="listAuditEventsEndpoint")
async def list_audit_events_endpoint(
    request: Request,
    filters: Annotated[dict[str, Any], Depends(_audit_filter_params)],
    event_id: Annotated[
        int | None, Query(alias="id", ge=1, description="Return only this event id")
    ] = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    """List recorded audit events newest-first, with the total match count.

    ``id`` returns just that event, which is what an "this job was deleted"
    link opens; an unknown id is an empty list, not a 404 — a list endpoint
    answers "no match" the same way it does for any other filter.
    """
    _require_admin(request)
    result = await storage.list_audit_events(
        **filters, event_id=event_id, limit=limit, offset=offset
    )
    result["events"] = [_audit_public_event(event) for event in result["events"]]
    logger.debug(
        "GET /api/admin/audit: returning %d of %d events (limit=%d offset=%d)",
        len(result["events"]),
        result["total"],
        limit,
        offset,
    )
    return strip_sensitive_from_response({**result, "limit": limit, "offset": offset})


@app.get("/api/admin/audit/verify", operation_id="verifyAuditChainEndpoint")
async def verify_audit_chain_endpoint(
    request: Request,
    limit: int | None = Query(
        None, ge=1, description="Verify only the newest N chained events"
    ),
) -> dict[str, Any]:
    """Recompute the audit hash chain and report the first tampered event.

    "``legacy`` counts rows written before the chain existed (NULL hashes): they
    are reported separately, never counted as broken and never given a
    fabricated hash. ``truncated``/``truncated_before_id`` mark the boundary
    left by retention pruning, which is not a break. Each row is verified with
    its own ``hash_version`` (v1 = the original field list; v2 adds
    ``throttle_rescue``), so a trail mixing both versions verifies cleanly.
    """
    _require_admin(request)
    result = await storage.verify_audit_chain(limit=limit)
    logger.info(
        "Audit chain verification: ok=%s checked=%d legacy=%d first_broken_id=%s",
        result["ok"],
        result["checked"],
        result["legacy"],
        result["first_broken_id"],
    )
    return strip_sensitive_from_response(result)


@app.get("/api/admin/audit/export", operation_id="exportAuditEventsEndpoint")
async def export_audit_events_endpoint(
    request: Request,
    filters: Annotated[dict[str, Any], Depends(_audit_filter_params)],
    format: Literal["json", "csv"] = Query(
        "json", description="Export format: json or csv"
    ),
) -> StreamingResponse:
    """Export every audit event matching the list filters, streamed in batches.

    The way to retain evidence before retention or the row cap deletes it: the
    full matched set is streamed, so no page size limits the export and memory
    stays bounded. CSV columns are ``id, created_at, actor, actor_role,
    is_admin, action, target_type, target_id, outcome, request_ip, details,
    hash_version, prev_hash, entry_hash, hash_payload`` — the hash columns let a
    retained export be verified on its own: ``hash_payload`` is the exact
    canonical text ``entry_hash`` covers, so ``sha256(hash_payload + prev_hash)``
    matches with no field re-mapping, and ``hash_version`` names the field list
    that payload was built from (v1 = the original list, v2 adds
    ``throttle_rescue``). Each JSON event carries the same ``hash_version`` and
    ``hash_payload`` plus ``details_raw``, the stored ``details`` text inside it.
    """
    _require_admin(request)
    logger.info(
        "Admin '%s' exported the audit trail as %s",
        auth_principal.get_principal(request).username,
        format,
    )

    async def _events() -> AsyncIterator[dict[str, Any]]:
        exported = 0
        try:
            async for batch in storage.iter_audit_events(
                batch_size=_AUDIT_EXPORT_BATCH, **filters
            ):
                for event in batch:
                    exported += 1
                    yield _audit_export_event(event)
        finally:
            # Recorded once the rows have gone out, so the export record can
            # never land in its own snapshot and ``count`` is exactly what this
            # response wrote — including a stream the client cut short.
            await record_audit(
                action="audit.export",
                actor=auth_principal.get_principal(request).username,
                message=(
                    f"Admin '{auth_principal.get_principal(request).username}' exported the audit trail as"
                    f" {format} ({exported} events)"
                ),
                target_type="audit",
                details={
                    "format": format,
                    "filters": {
                        name: value for name, value in filters.items() if value
                    },
                    "count": exported,
                },
                request=request,
            )

    async def _json_chunks() -> AsyncIterator[str]:
        yield "["
        separator = "\n"
        async for event in _events():
            yield separator + json.dumps(event, default=str)
            separator = ",\n"
        yield "]\n"

    async def _csv_chunks() -> AsyncIterator[str]:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=list(_AUDIT_EXPORT_COLUMNS))
        writer.writeheader()
        async for event in _events():
            writer.writerow(_audit_export_record(event))
            if buffer.tell() >= _AUDIT_EXPORT_FLUSH_BYTES:
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate()
        if buffer.tell():
            yield buffer.getvalue()

    return StreamingResponse(
        _json_chunks() if format == "json" else _csv_chunks(),
        media_type=(
            "application/json" if format == "json" else "text/csv; charset=utf-8"
        ),
        headers={
            "Content-Disposition": f"attachment; filename=audit-export.{format}",
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/admin/audit/actions", operation_id="listAuditActions")
async def list_audit_actions(request: Request) -> dict[str, Any]:
    """Distinct recorded actions with count, last activity, and a display label."""
    _require_admin(request)
    actions = await storage.distinct_audit_actions()
    return strip_sensitive_from_response(
        {
            "actions": [
                {**entry, "label": _audit_action_label(entry["action"])}
                for entry in actions
            ]
        }
    )


@app.get("/api/admin/audit/stream", operation_id="streamAuditEvents")
async def stream_audit_events(request: Request) -> StreamingResponse:
    """SSE stream of audit events as they are recorded (admin only).

    Each event is sent as ``event: audit:event`` with the same public
    projection as the list endpoint (credentials in nested ``details`` are
    stripped). One event at a time, so ``target_label`` is not resolved here:
    the client keeps the ids it already has. If a slow subscriber's queue
    overflows, the skipped payloads are not silently lost: ``event: audit-gap``
    carries ``{"dropped": N}`` before the stream resumes, so the client can
    refetch the missed range.
    """
    _require_admin(request)

    def _render(event: dict[str, Any]) -> str:
        public = _audit_public_event(event)
        return f"event: audit:event\ndata: {json.dumps(public, default=str)}\n\n"

    async def event_generator() -> AsyncIterator[str]:
        async with _audit_broadcast.subscribe() as subscription:
            async for chunk in _queue_sse_events(
                request,
                subscription,
                _render,
                gap_event="audit-gap",
                auth_check=_make_admin_sse_auth_check(request),
            ):
                yield chunk

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/admin/token-usage", operation_id="getTokenUsage")
async def get_token_usage(
    request: Request,
    start_date: str | None = None,
    end_date: str | None = None,
    ai_provider: str | None = None,
    ai_model: str | None = None,
    call_type: str | None = None,
    group_by: str | None = None,
    credential_source: str | None = None,
    username: str | None = None,
    search: str | None = None,
    limit: int | None = Query(default=None, ge=1, le=1000),
) -> dict[str, Any]:
    """Get aggregated token usage with optional filters and grouping. Admin only."""
    _require_admin(request)
    normalized_group_by = _validate_group_by_param(group_by, _VALID_GROUP_BY)
    normalized_source = _validate_credential_source_param(credential_source)
    return await storage.get_token_usage_summary(
        start_date=_normalize_optional_param(start_date),
        end_date=_normalize_optional_param(end_date),
        ai_provider=_normalize_optional_param(ai_provider),
        ai_model=_normalize_optional_param(ai_model),
        call_type=_normalize_optional_param(call_type),
        group_by=normalized_group_by,
        credential_source=normalized_source,
        username=_normalize_optional_param(username),
        search=_normalize_optional_param(search),
        limit=limit,
    )


@app.get("/api/admin/token-usage/summary", operation_id="getTokenUsageDashboard")
async def get_token_usage_dashboard(
    request: Request,
    credential_source: str | None = None,
) -> dict[str, Any]:
    """Get high-level token usage summary for dashboard. Admin only."""
    _require_admin(request)
    normalized_source = _validate_credential_source_param(credential_source)
    return await storage.get_token_usage_dashboard_summary(
        credential_source=normalized_source
    )


@app.get("/api/admin/token-usage/{job_id}", operation_id="getTokenUsageForJob")
async def get_token_usage_for_job(
    request: Request,
    job_id: str,
    credential_source: str | None = None,
    username: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    """Get token usage breakdown for a specific job. Admin only."""
    _require_admin(request)
    normalized_source = _validate_credential_source_param(credential_source)
    records = await storage.get_token_usage_for_job(
        job_id,
        username=_normalize_optional_param(username),
        credential_source=normalized_source,
        start_date=_normalize_optional_param(start_date),
        end_date=_normalize_optional_param(end_date),
        search=_normalize_optional_param(search),
    )
    if not records:
        raise HTTPException(
            status_code=404, detail="No token usage records found for this job"
        )
    return {"job_id": job_id, "records": records}


async def _resolve_caller_usage_scope(caller: str) -> tuple[str | None, int | None]:
    """Resolve personal usage scope to immutable user_id (or bootstrap admin username).

    Fail-closed: an empty caller or a deleted user row maps to ``user_id=-1``
    so no rows can ever match.
    """
    if not caller:
        return None, -1
    user_row = await storage.get_user_by_username(caller)
    if user_row is not None:
        return None, int(user_row["id"])
    if storage._normalize_username(caller) == RESERVED_ADMIN_USERNAME:
        return caller, None
    return None, -1


@app.get("/api/user/token-usage", operation_id="getUserTokenUsage")
async def get_user_token_usage(
    request: Request,
    start_date: str | None = None,
    end_date: str | None = None,
    ai_provider: str | None = None,
    ai_model: str | None = None,
    call_type: str | None = None,
    search: str | None = None,
    group_by: str | None = None,
    limit: int | None = Query(default=None, ge=1, le=1000),
) -> dict[str, Any]:
    """Get caller's own non-server AI token usage. Viewer+ authenticated."""
    _require_authenticated(request)
    caller = auth_principal.get_principal(request).username
    scope_username, scope_user_id = await _resolve_caller_usage_scope(caller)
    normalized_group_by = _validate_group_by_param(group_by, _USER_VALID_GROUP_BY)
    return await storage.get_token_usage_summary(
        start_date=_normalize_optional_param(start_date),
        end_date=_normalize_optional_param(end_date),
        ai_provider=_normalize_optional_param(ai_provider),
        ai_model=_normalize_optional_param(ai_model),
        call_type=_normalize_optional_param(call_type),
        group_by=normalized_group_by,
        credential_source="user",
        username=scope_username,
        user_id=scope_user_id,
        search=_normalize_optional_param(search),
        limit=limit,
    )


@app.get("/api/user/token-usage/{job_id}", operation_id="getUserTokenUsageForJob")
async def get_user_token_usage_for_job(
    request: Request,
    job_id: str,
    start_date: str | None = None,
    end_date: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    """Get caller's own non-server token usage for a specific job. Viewer+ authenticated."""
    _require_authenticated(request)
    caller = auth_principal.get_principal(request).username
    scope_username, scope_user_id = await _resolve_caller_usage_scope(caller)
    records = await storage.get_token_usage_for_job(
        job_id,
        username=scope_username,
        user_id=scope_user_id,
        credential_source="user",
        start_date=_normalize_optional_param(start_date),
        end_date=_normalize_optional_param(end_date),
        search=_normalize_optional_param(search),
    )
    if not records:
        raise HTTPException(
            status_code=404, detail="No token usage records found for this job"
        )
    return {"job_id": job_id, "records": records}


@app.get("/api/admin/transcripts", operation_id="listSessionTranscripts")
async def list_session_transcripts(
    request: Request,
    job_id: str = Query("", description="Filter to transcripts of one run"),
) -> dict[str, Any]:
    """List recorded pi-sidecar session transcripts with business context.

    Admin only — transcripts contain full (redacted) prompt/response/tool
    content. ``job_id`` filters to sessions whose ``ai_token_usage`` rows
    belong to that run (join via session_id, #328).
    """
    _require_admin(request)

    infos = await asyncio.to_thread(sidecar_transcripts.list_transcripts)
    if job_id:
        usage_rows = await storage.get_token_usage_for_job(job_id)
        job_sessions = {
            row["session_id"] for row in usage_rows if row.get("session_id")
        }
        infos = [info for info in infos if info.session_id in job_sessions]

    usage_context = await storage.get_usage_context_for_sessions(
        [info.session_id for info in infos]
    )
    chat_context = await storage.get_chat_context_for_sessions(
        [info.session_id for info in infos]
    )

    items = []
    for info in infos:
        context: dict[str, Any] = {}
        usage = usage_context.get(info.session_id)
        if usage:
            context.update(
                {
                    "job_id": usage.get("job_id", ""),
                    "call_type": usage.get("call_type", ""),
                    "ai_provider": usage.get("ai_provider", ""),
                    "ai_model": usage.get("ai_model", ""),
                    "total_tokens": usage.get("total_tokens", 0),
                }
            )
        chat = chat_context.get(info.session_id)
        if chat:
            context.update(
                {
                    "chat_username": chat.get("username", ""),
                    "chat_last_activity": chat.get("last_activity", ""),
                }
            )
        items.append(transcript_summary(info, context))

    live_recording = await sidecar_transcripts.live_recording_enabled()
    await record_audit(
        action="transcript.list",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"Admin '{auth_principal.get_principal(request).username}' listed {len(items)} transcript(s)"
            + (f" for job {job_id}" if job_id else "")
        ),
        target_type="transcript",
        target_id=job_id or None,
        details={"count": len(items)},
        request=request,
    )
    return strip_sensitive_from_response(
        {
            # Live sidecar state when reachable; the setting value otherwise.
            # None (unreachable) is distinct from False (recording off).
            "recording_enabled": (
                get_settings().record_transcripts
                if live_recording is None
                else live_recording
            ),
            "count": len(items),
            "items": items,
        }
    )


@app.get(
    "/api/admin/transcripts/{session_id}", operation_id="downloadSessionTranscript"
)
async def download_session_transcript(
    request: Request,
    session_id: str,
) -> Response:
    """Download one session transcript JSONL file. Admin only, streaming.

    The session_id is validated against the strict UUID pattern before any
    filesystem access — a malformed value can never traverse paths. Full
    content, never truncated.
    """
    _require_admin(request)

    # Which transcript, and the run it belongs to when the usage rows know it:
    # without this the row says someone downloaded *a* transcript.
    details: dict[str, Any] = {"session_id": session_id}
    usage = (await storage.get_usage_context_for_sessions([session_id])).get(session_id)
    if usage and usage.get("job_id"):
        details["job_id"] = usage["job_id"]

    path = transcript_path(session_id)
    if path is None:
        await record_audit(
            action="transcript.download",
            actor=auth_principal.get_principal(request).username,
            message=(
                f"Admin '{auth_principal.get_principal(request).username}' requested an invalid transcript id"
            ),
            target_type="transcript",
            target_id=session_id,
            outcome="failure",
            details=details,
            request=request,
        )
        raise HTTPException(
            status_code=400,
            detail="Invalid session id — expected a sidecar session UUID",
        )
    if not path.is_file():
        await record_audit(
            action="transcript.download",
            actor=auth_principal.get_principal(request).username,
            message=(
                f"Admin '{auth_principal.get_principal(request).username}' downloaded missing transcript"
                f" {session_id}"
            ),
            target_type="transcript",
            target_id=session_id,
            outcome="failure",
            details=details,
            request=request,
        )
        raise HTTPException(status_code=404, detail="Transcript not found")

    # Sync generator: Starlette iterates sync generators in a threadpool, so
    # blocking chunk reads never stall the event loop.
    def file_stream() -> Iterator[bytes]:
        with path.open("rb") as handle:
            while chunk := handle.read(64 * 1024):
                yield chunk

    await record_audit(
        action="transcript.download",
        actor=auth_principal.get_principal(request).username,
        message=f"Admin '{auth_principal.get_principal(request).username}' downloaded transcript {session_id}",
        target_type="transcript",
        target_id=session_id,
        details=details,
        request=request,
    )

    return StreamingResponse(
        file_stream(),
        media_type="application/x-ndjson",
        headers={
            "Content-Disposition": f'attachment; filename="{session_id}.jsonl"',
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/admin/users/create", operation_id="adminCreateUserEndpoint")
async def admin_create_user_endpoint(
    request: Request, body: AdminCreateUserRequest
) -> JSONResponse:
    """Admin creates a new user. Does NOT set session cookies (admin stays logged in).

    Response ``can_view_reports`` is the *effective* value (True for admins),
    matching ``GET /api/auth/me``. The stored DB flag remains the request value
    and is not force-set for admins.
    """
    _require_admin(request)

    username = body.username.strip().lower()
    if not username:
        raise HTTPException(status_code=400, detail="Username is required")

    # Block reserved username prefixes (e.g., rootcoz-ai)
    if username.startswith("rootcoz"):
        raise HTTPException(
            status_code=400,
            detail="Usernames starting with 'rootcoz' are reserved for system use",
        )

    role = body.role
    if role not in storage.VALID_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Role must be one of: {', '.join(sorted(storage.VALID_ROLES))}",
        )

    # Store the request flag as-is (do not force True for admins — demotion
    # must not leave an accidental grant). Response uses effective value.
    stored_can_view_reports = body.can_view_reports
    server_grant = body.can_use_server_providers
    # An admin-created account is usable immediately, never pending approval.
    status = "active"

    try:
        if role == "admin":
            username, raw_key = await storage.create_admin_user(
                username,
                can_view_reports=stored_can_view_reports,
                can_use_server_providers=server_grant,
            )
        else:
            _, raw_key = await storage.create_user(
                username,
                status=status,
                role=role,
                can_view_reports=stored_can_view_reports,
                can_use_server_providers=server_grant,
                # Every account created here was created by an administrator.
                created_via="admin",
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to create user '%s'", username)
        raise HTTPException(status_code=500, detail="Internal server error") from exc

    await record_audit(
        action="admin.user_create",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"Admin '{auth_principal.get_principal(request).username}' created {role} user '{username}'"
            f" (can_view_reports={stored_can_view_reports}, "
            f"can_use_server_providers={server_grant})"
        ),
        target_type="user",
        target_id=username,
        details={
            "role": role,
            "can_view_reports": stored_can_view_reports,
            "can_use_server_providers": server_grant,
            # Creation is not approval: the row says which one happened.
            "approval": status,
        },
        request=request,
    )
    return JSONResponse(
        content={
            "username": username,
            "api_key": raw_key,
            "role": role,
            "can_use_server_providers": role == "admin" or server_grant,
            "can_view_reports": effective_can_view_reports(
                role == "admin", stored_can_view_reports
            ),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.delete("/api/admin/users/{username}", operation_id="deleteUserEndpoint")
async def delete_user_endpoint(request: Request, username: str) -> dict[str, Any]:
    """Delete a user. Bootstrap admin (ADMIN_KEY) is always available as fallback."""
    _require_admin(request)
    principal = auth_principal.get_principal(request)
    result = await auth_lifecycle.delete_user_atomic(
        username,
        actor_username=principal.username,
        hooks=auth_lifecycle.UserDeleteHooks(
            hold_scope_lock=_hold_attachment_scope_locks,
            write_owner_delete_marker=issue_attachments.write_owner_delete_marker,
            remove_owner_delete_marker=issue_attachments.remove_owner_delete_marker,
            cleanup_owner_attachments=_cleanup_deleted_owner_attachments,
            cleanup_admin_artifacts=lambda stored_user, owner_id: cleanup_off_loop(
                f"owner:{owner_id}",
                partial(_cleanup_admin_artifacts, stored_user, owner_id=owner_id),
            ),
            notify_pending_count_changed=notify_pending_count_changed,
            cleanup_revoked_ai_sessions=_cleanup_revoked_ai_sessions,
        ),
    )
    await record_audit(
        action="admin.user_delete",
        actor=principal.username,
        message=f"Admin '{principal.username}' deleted user '{username}'",
        target_type="user",
        target_id=username,
        details=result.audit_snapshot,
        request=request,
    )
    return strip_sensitive_from_response({"deleted": username})


@app.put("/api/admin/users/{username}/role", operation_id="changeUserRoleEndpoint")
async def change_user_role_endpoint(request: Request, username: str) -> JSONResponse:
    """Change a user's role (reviewer, operator, or admin).

    When promoting to admin, an API key is generated and returned only if
    the user doesn't already have one.
    For other role changes, the existing API key is preserved.
    """
    _require_admin(request)
    if username == auth_principal.get_principal(request).username:
        raise HTTPException(status_code=400, detail="Cannot change your own role")

    body = await _read_json_object(request)

    new_role = body.get("role", "")
    if not new_role:
        raise HTTPException(status_code=400, detail="Role is required")

    try:
        username, raw_key = await storage.change_user_role(username, new_role)
    except ValueError as exc:
        detail = str(exc)
        status = 404 if "not found" in detail.lower() else 400
        raise HTTPException(status_code=status, detail=detail) from exc

    # Promoting a pending user removes them from the pending list.
    notify_pending_count_changed()

    await record_audit(
        action="admin.user_role_change",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"Admin '{auth_principal.get_principal(request).username}' changed role of '{username}'"
            f" to '{new_role}'"
        ),
        target_type="user",
        target_id=username,
        details={"role": new_role},
        request=request,
    )

    content: dict[str, Any] = {"username": username, "role": new_role}
    if raw_key:
        content["api_key"] = raw_key
    return JSONResponse(
        content=content,
        headers={"Cache-Control": "no-store"},
    )


@app.put(
    "/api/admin/users/{username}/can-view-reports",
    operation_id="setUserCanViewReports",
)
async def set_user_can_view_reports_endpoint(
    request: Request, username: str, body: SetCanViewReportsRequest
) -> JSONResponse:
    """Set whether a user can access /api/reports/* (orthogonal to role)."""
    _require_admin(request)
    value = body.can_view_reports

    try:
        updated = await storage.set_user_can_view_reports(username, value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail=f"User '{username}' not found")

    await record_audit(
        action="admin.user_can_view_reports",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"Admin '{auth_principal.get_principal(request).username}' set can_view_reports={value}"
            f" for user '{username}'"
        ),
        target_type="user",
        target_id=username,
        details={"value": value},
        request=request,
    )
    return JSONResponse(
        content={"username": username, "can_view_reports": value},
    )


@app.put(
    "/api/admin/users/{username}/can-use-server-providers",
    operation_id="setUserCanUseServerProviders",
)
async def set_user_can_use_server_providers(
    request: Request, username: str, body: SetCanUseServerProvidersRequest
) -> JSONResponse:
    """Grant or revoke access to server AI credentials."""
    _require_admin(request)
    try:
        updated = await storage.set_user_can_use_server_providers(
            username, body.can_use_server_providers
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail=f"User '{username}' not found")
    await record_audit(
        action="admin.user_can_use_server_providers",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"Admin '{auth_principal.get_principal(request).username}' set can_use_server_providers="
            f"{body.can_use_server_providers} for user '{username}'"
        ),
        target_type="user",
        target_id=username,
        details={"value": body.can_use_server_providers},
        request=request,
    )
    return JSONResponse(
        content={
            "username": username,
            "can_use_server_providers": body.can_use_server_providers,
        }
    )


@app.get("/api/admin/free-models", operation_id="listFreeAiModelsEndpoint")
async def list_free_ai_models_endpoint(request: Request) -> dict[str, Any]:
    """List admin-declared free provider+model pairs (admin only)."""
    _require_admin(request)
    models = await storage.list_free_ai_models()
    return {"models": models, "version": storage.free_models_version(models)}


@app.put("/api/admin/free-models", operation_id="setFreeAiModelsEndpoint")
async def set_free_ai_models_endpoint(
    request: Request, body: SetFreeAiModelsRequest
) -> dict[str, Any]:
    """Replace the free provider+model list (admin only).

    New pairs are validated against the current sidecar catalog (provider
    case-insensitively, model id exactly) so typos cannot silently create
    free entries that never match anything. Pairs already stored are
    passed through unvalidated: their model may have left the catalog
    since they were saved, and a stale survivor must not block unrelated
    edits — the CLI and Users page resubmit the existing list for every
    add/remove. Stale pairs are ignored gracefully at runtime.

    ``free ⊆ included`` is normalized here: a free pair on a managed
    provider (stored key or selection) is auto-included in that
    provider's selection, mirroring the server-providers PUT — otherwise
    scoped_models would filter it out of the restricted catalog.
    """
    _require_admin(request)
    existing = {
        (row["provider"].lower(), row["model"])
        for row in await storage.list_free_ai_models()
    }
    catalog = await bounded_model_catalog()
    if catalog is None:
        raise HTTPException(
            status_code=503, detail="AI model catalog is temporarily unavailable"
        )
    catalog_pairs = {
        (str(entry.get("provider") or "").lower(), str(entry.get("id") or ""))
        for entry in catalog
    }
    # Key-scoped pairs (#350): a keyed provider's captured listing is a
    # valid free-model target even for models the static catalog lacks.
    key_scoped_pairs = {
        (row["provider"].lower(), row["model"])
        for row in await storage.list_server_provider_key_models()
    }
    unknown: list[dict[str, str]] = []
    for entry in body.models:
        if (entry.provider.lower(), entry.model) in existing:
            continue
        if (entry.provider.lower(), entry.model) not in catalog_pairs and (
            entry.provider.lower(),
            entry.model,
        ) not in key_scoped_pairs:
            unknown.append({"provider": entry.provider, "model": entry.model})
    if unknown:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "Unknown provider/model pairs in free-models list",
                "unknown": unknown,
            },
        )
    try:
        stored = await storage.set_free_ai_models(
            [(entry.provider, entry.model) for entry in body.models],
            auth_principal.get_principal(request).username,
            expected_version=body.expected_version,
        )
    except storage.FreeModelsConflict as exc:
        # Surface the current list so the losing client can re-merge
        # instead of guessing what changed underneath it.
        current = await storage.list_free_ai_models()
        raise HTTPException(
            status_code=409,
            detail={
                "error": str(exc),
                "models": current,
                "version": storage.free_models_version(current),
            },
        ) from exc
    free_pairs = [(entry.provider, entry.model) for entry in body.models]
    await record_audit(
        action="free_models.set",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"Admin '{auth_principal.get_principal(request).username}' set free AI models:"
            f" {len(stored)} pair(s)"
        ),
        details={"count": len(stored)},
        request=request,
    )
    # free ⊆ included (#347): a managed provider (stored key or selection)
    # only exposes its selection, so a free pair outside it would vanish
    # from the restricted catalog. Auto-include it — the same normalization
    # the server-providers PUT applies.
    auto_included = await storage.auto_include_free_pairs(
        free_pairs,
        auth_principal.get_principal(request).username or "admin",
    )
    if auto_included:
        await record_audit(
            action="provider.free_selection_auto_include",
            actor=auth_principal.get_principal(request).username,
            message=(
                f"Admin '{auth_principal.get_principal(request).username}' auto-included"
                f" {len(auto_included)} free pair(s) into managed provider selections"
            ),
            details={"count": len(auto_included)},
            request=request,
        )
    return {
        "models": stored,
        "version": storage.free_models_version(stored),
    }


# --- Admin server provider credentials (#347) ---


async def _seed_server_provider_selection(
    provider: str,
    updated_by: str,
    request: Request | None = None,
    *,
    catalog_models: list[str] | None,
) -> None:
    """Seed a selection for a newly-keyed provider (#347 r4, #350).

    A stored key makes a provider *managed* (see
    ``ai_client._load_server_pool_selection``), and a managed provider with
    no selection rows exposes nothing — so adding a verified key to a
    provider that served its whole catalog via deployment credentials
    would silently withdraw every model from discovery and
    ``require_selected_server_pair``. Seeding one row per model keeps the
    exposure exactly as it was: the key-scoped listing when the last
    add/rotate captured one (#350), ``catalog_models`` otherwise. An existing
    admin selection stays authoritative — a restriction must survive a key
    add — and the rotate path never reseeds for the same reason.

    ``catalog_models`` is resolved by the caller *before* it stores the
    credential (``_selection_seed_catalog_models``): the add path seeds after
    the write, so this function must never need to ask for the catalog — a
    refusal raised here would land on a provider that is already managed
    (#586 r7). ``None`` means the caller did not resolve one.
    """
    if any(
        row["provider"].lower() == provider.lower()
        for row in await storage.list_server_provider_models()
    ):
        return
    free_models = {
        row["model"]
        for row in await storage.list_free_ai_models()
        if row["provider"].lower() == provider.lower()
    }
    key_scoped_rows = [
        row
        for row in await storage.list_server_provider_key_models()
        if row["provider"].lower() == provider.lower()
    ]
    if key_scoped_rows:
        # Key-scoped (#350): seed exactly what the key can access — the
        # static catalog may list models this key cannot use, and may lack
        # models it can. A sentinel-only listing (verified empty) seeds
        # nothing: the key can access no models at all.
        base_models = [row["model"] for row in key_scoped_rows if row["model"]]
    else:
        base_models = list(catalog_models or [])
    entries = [{"id": model, "free": model in free_models} for model in base_models]
    # Free pairs whose model left the catalog survive the seeding (stale
    # pairs are ignored at runtime) so a key add never rewrites unrelated
    # free-model state.
    entries.extend(
        {"id": model, "free": True} for model in sorted(free_models - set(base_models))
    )
    if entries:
        await storage.set_server_provider_models(provider, entries, updated_by)
        await record_audit(
            action="provider.selection_seed",
            actor=updated_by,
            message=(
                f"Seeded full-catalog model selection for newly-keyed"
                f" provider '{provider}' ({len(entries)} models)"
            ),
            target_type="provider",
            target_id=provider,
            details={"provider": provider, "count": len(entries)},
            request=request,
        )


async def _key_scoped_capture_superseded(
    provider: str, key: str, generation: int | None
) -> bool:
    """Whether the credential moved on from the one a discovery used (#350 r2).

    A capture is superseded when the stored key no longer equals the key
    the discovery ran with (unreadable counts as moved on), or when the
    credential generation changed — which also covers a rotation to the
    same key value and a concurrent removal.
    """
    try:
        current_key = await storage.get_server_ai_credential(provider)
    except storage.UnreadableAiCredentialsError:
        return True
    if current_key != key:
        return True
    return await storage.get_server_credential_generation(provider) != generation


async def _store_supported_key_listing(
    provider: str,
    discovery_models: list[dict[str, Any]],
    *,
    expected_generation: int | None,
    only_without_stored_credential: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Persist a supported key-scoped listing (#350, shared with #372).

    Manifest-only models are the provider manifest's, not the key's — a
    restricted key must never see them as verified (#350 r1). A supported
    listing with zero key-accessible models stores the empty-id sentinel row
    so "verified empty" stays distinct from "no listing" and the pool
    exposes nothing instead of falling back to the static catalog.

    ``expected_generation`` binds the write to a stored credential's
    generation; a deployment-env credential (#372) has no stored row, so it
    passes ``None`` and instead sets ``only_without_stored_credential`` so the
    storage guard rejects the write if a key was stored meanwhile. Returns
    ``(listing_models, stored)``.
    """
    listing_models = [
        entry for entry in discovery_models if entry.get("source") != "manifest"
    ]
    stored = await storage.set_server_provider_key_models(
        provider,
        listing_models or [{"id": "", "sentinel": True}],
        status="supported",
        expected_generation=expected_generation,
        only_without_stored_credential=only_without_stored_credential,
    )
    return listing_models, stored


async def _discover_key_scoped_models(provider: str, key: str) -> dict[str, Any] | None:
    """The key's own model listing, or ``None`` when discovery is unavailable.

    Run by the caller of :func:`_capture_key_scoped_models` instead of by it:
    a fresh key add must know *before* it stores the credential whether the
    capture will yield rows, because only an empty one makes the selection
    seed fall back to the catalog (#586 r8).
    """
    try:
        from rootcoz.ai_client import models_for_api_key

        return await models_for_api_key(provider, key)
    except httpx.HTTPError, ValueError, KeyError, TypeError, RuntimeError:
        logger.warning(
            "Key-scoped model discovery unavailable for provider=%s", provider
        )
        return None


async def _capture_key_scoped_models(
    provider: str,
    key: str,
    *,
    discovery: dict[str, Any] | None,
    keep_on_failure: bool,
    generation: int | None,
) -> tuple[list[dict[str, Any]], str]:
    """Run key-scoped discovery and persist its result (#350).

    ``discovery`` is what :func:`_discover_key_scoped_models` fetched (``None``
    for an unavailable one); it is handed in, not fetched here, so the add path
    can decide about the catalog before it stores the credential.

    Returns ``(models, status)`` where status is ``"supported"`` (rows
    stored), ``"unsupported"`` (no listing endpoint — rows cleared),
    ``"unavailable"`` (discovery failed — rows kept on refresh
    (``keep_on_failure=True``, key unchanged) so a sidecar hiccup never
    reverts the provider to the static catalog; cleared after add/rotate
    (``keep_on_failure=False``) so the previous key's listing is never
    exposed as the new key's), or ``"superseded"`` (the credential changed
    during discovery — the capture is discarded so one key never wears
    another key's listing; a rotation to the same key value still bumps
    the generation and supersedes). Every row write is bound to
    ``generation`` — the credential generation this discovery ran against —
    so a capture that loses the race to a concurrent add/rotate/remove
    writes nothing — and a rotation landing between the superseded check
    and the write makes the conditional write itself return ``False``, which
    this function reports as ``"superseded"`` too (#350 r3): a skipped
    write is never reported as a stored capture. Only ``source: "listing"`` models are stored:
    manifest-only models are not key-verified. A supported listing with
    zero accessible models is stored as a sentinel row — "verified empty"
    — so the pool exposes nothing instead of falling back to the catalog.
    """
    if discovery is None:
        # A failed capture after add/rotate must not leave the previous
        # key's rows exposed as the new key's verified listing; a failed
        # refresh (same key) keeps the last captured listing instead.
        if not await _key_scoped_capture_superseded(provider, key, generation):
            if keep_on_failure:
                stored = await storage.set_server_provider_key_capture_status(
                    provider, "unavailable", expected_generation=generation
                )
            else:
                stored = await storage.set_server_provider_key_models(
                    provider,
                    [],
                    status="unavailable",
                    expected_generation=generation,
                )
            # A skipped write (rotation landed between the superseded check
            # and the conditional write) is a superseded capture, never a
            # success — nothing was stored (#350 r3).
            if not stored:
                return [], "superseded"
        return [], "unavailable"
    if await _key_scoped_capture_superseded(provider, key, generation):
        logger.warning(
            "Key-scoped capture superseded for provider=%s (credential changed"
            " during discovery); discarding",
            provider,
        )
        return [], "superseded"
    if not discovery["modelListingSupported"]:
        stored = await storage.set_server_provider_key_models(
            provider,
            [],
            status="unsupported",
            expected_generation=generation,
        )
        return ([], "unsupported") if stored else ([], "superseded")
    listing_models, stored = await _store_supported_key_listing(
        provider, discovery["models"], expected_generation=generation
    )
    return (listing_models, "supported") if stored else ([], "superseded")


async def _stored_provider_ids() -> set[str]:
    """Normalized ids of the providers that have a stored server key (#376).

    The single storage query behind "does this provider have a stored key":
    ``_deployment_capture_scope`` uses the whole set to pick what a capture
    pass may touch. The deployment write itself does not re-read it — the
    scope set is only a snapshot, so the row replacement carries its own
    in-transaction guard instead (``only_without_stored_credential``).
    """
    return {
        normalize_provider(row["provider"])
        for row in await storage.list_server_ai_providers()
    }


async def _has_stored_server_key(provider: str) -> bool:
    """Whether this provider already has a stored key (admin write endpoints).

    Case-insensitive exact spelling — the same match the storage layer uses
    (``lower(provider) = lower(?)``). Distinct from
    :func:`_stored_provider_ids`, which normalizes legacy aliases for the
    capture scope; an admin write must not answer "409 already stored" for a
    differently-named alias.
    """
    return any(
        row["provider"].lower() == provider.lower()
        for row in await storage.list_server_ai_providers()
    )


async def _capture_deployment_provider_listing(
    provider: str, key: str
) -> tuple[list[dict[str, Any]], str]:
    """Discover and store one deployment credential's key-scoped listing (#372).

    Returns ``(models, status)``: ``"supported"`` (rows stored),
    ``"unsupported"`` (the sidecar serves no key-scoped listing for this
    provider), ``"unavailable"`` (discovery failed) or ``"superseded"`` (a
    server key was stored for the provider while the discovery ran, so the
    write was rejected — the stored key owns the rows). Rows are written
    without a generation binding — a deployment credential has no stored row
    to bind to — and the "no stored key" test runs inside the write's own
    transaction, so a key stored between any check and the write still wins
    (#376). Every failure leaves the existing rows untouched: a deployment
    credential never clears a listing, so a sidecar hiccup can never downgrade
    the admin view to the static manifest.
    """
    try:
        from rootcoz.ai_client import models_for_api_key

        discovery = await models_for_api_key(provider, key)
    except httpx.HTTPError, ValueError, KeyError, TypeError, RuntimeError:
        logger.warning(
            "Deployment key-scoped model discovery unavailable for provider=%s",
            provider,
        )
        return [], "unavailable"
    if not discovery["modelListingSupported"]:
        logger.warning(
            "Deployment key-scoped model listing unsupported for provider=%s",
            provider,
        )
        return [], "unsupported"
    try:
        # The write is guarded inside storage (#376): the discovery above is a
        # sidecar round-trip, and a key stored in that window (another tab,
        # startup task, forced refresh) owns the rows from then on, so the
        # replacement must not overwrite it.
        models, stored = await _store_supported_key_listing(
            provider,
            discovery["models"],
            expected_generation=None,
            only_without_stored_credential=True,
        )
    except sqlite3.Error, OSError:
        logger.warning(
            "Unable to store deployment key-scoped models for provider=%s", provider
        )
        return [], "unavailable"
    if not stored:
        logger.warning(
            "Deployment key-scoped capture superseded for provider=%s (a stored"
            " key appeared during discovery); discarding",
            provider,
        )
        return [], "superseded"
    logger.info(
        "Captured deployment key-scoped listing for provider=%s (%d models)",
        provider,
        len(models),
    )
    return models, "supported"


async def _capture_deployment_listing_for(
    provider: str, key_capable: frozenset[str] | None = None
) -> tuple[list[dict[str, Any]], str]:
    """Capture the listing of one provider keyed by the deployment env (#372).

    ``(models, status)`` with status ``"missing"`` when the provider has no
    resolved deployment credential (no manifest entry or flag, its variable
    unset, no ambient ``<PROVIDER_ID>_API_KEY``) — the caller decides whether
    that is a 404 — and ``"unknown"`` when the manifest could not be read:
    nothing can be resolved right now, so the caller must report a transient
    failure, never "no stored key". A provider the sidecar does not report as
    key-capable answers ``"unsupported"`` without a sidecar call (#376).
    ``key_capable`` reuses an already-fetched capability answer.
    """
    from rootcoz.ai_client import deployment_provider_credentials

    credentials = deployment_provider_credentials()
    if credentials is None:
        return [], "unknown"
    match = next(
        (
            (name, key)
            for name, key in credentials.items()
            if name.lower() == provider.lower()
        ),
        None,
    )
    if match is None:
        return [], "missing"
    name, key = match
    if key_capable is None:
        key_capable = _key_capable_ids(await supported_key_providers())
    if not _key_scoped_listing_supported(name, key_capable):
        logger.debug(
            "Refusing key-scoped deployment refresh for provider=%s (sidecar"
            " reports no session API key support)",
            name,
        )
        return [], "unsupported"
    return await _capture_deployment_provider_listing(name, key)


# Deployment-credential capture (#372) costs one sidecar round-trip per
# provider. The admin page reads it on every load; a short TTL keeps repeated
# loads from re-querying the sidecar, and a forced model refresh bypasses it.
# The TTL is bound to a digest of the capturable credentials (#376): a key
# added, rotated, removed, or shadowed by a new stored key must capture at
# once instead of waiting out the window.
_DEPLOYMENT_LISTING_TTL_SEC = 300.0
# ``(captured_at, digest)`` of the last capture pass; None before the first.
_deployment_listing_state: tuple[float, str] | None = None


def _deployment_credentials_digest(credentials: dict[str, str]) -> str:
    """Stable digest of a capturable credential map — key values never stored."""
    return hashlib.sha256(json.dumps(sorted(credentials.items())).encode()).hexdigest()


def _key_capable_ids(providers: list[str]) -> frozenset[str]:
    """Normalized capability set of the sidecar's ``supported_key_providers()``.

    Derived once per capture pass / endpoint request, never per provider
    (#376). Every gate compares through :func:`normalize_provider`, like the
    rest of the provider handling, so a mixed-case catalog id still matches.
    """
    return frozenset(normalize_provider(provider) for provider in providers)


def _key_scoped_listing_supported(provider: str, key_capable: frozenset[str]) -> bool:
    """Whether ``/models/for-api-key`` may be called for this provider (#376).

    The single capability rule shared by the capture scope, the refreshability
    flag and the per-provider refresh path: the sidecar answers every other
    provider with a 400 ("Provider does not support session API keys"), so no
    capture path may issue the request.
    """
    return normalize_provider(provider) in key_capable


async def _deployment_capture_scope(
    credentials: dict[str, str], key_capable: frozenset[str]
) -> tuple[dict[str, str], set[str]]:
    """Split resolved deployment credentials into capturable / leave-alone (#376).

    A provider with a stored key owns its rows and its own generation-bound
    capture path: capturing it with the deployment key would overwrite the
    stored key's listing, which the API then reports as ``stored`` while
    sessions use the stored key. A provider the sidecar does not report as
    key-capable is skipped too: ``/models/for-api-key`` only answers it with a
    400, so its static manifest listing stands and no request is made.

    Returns ``(capturable, keep)``. ``keep`` is the normalized set of providers
    whose captured rows a pass must leave alone — stored-key providers plus the
    credential-backed providers this pass will not capture. A capability
    answer alone never sweeps: ``supported_key_providers()`` fails closed, so a
    sidecar blip must not clear rows a live credential still backs. Logs
    provider names only, at DEBUG, once per skipped provider per pass.
    """
    stored = await _stored_provider_ids()
    capturable: dict[str, str] = {}
    keep = set(stored)
    for name, key in credentials.items():
        if normalize_provider(name) in stored:
            continue
        if not _key_scoped_listing_supported(name, key_capable):
            keep.add(normalize_provider(name))
            logger.debug(
                "Skipping key-scoped deployment listing for provider=%s (sidecar"
                " reports no session API key support)",
                name,
            )
            continue
        capturable[name] = key
    return capturable, keep


async def _clear_stale_deployment_listings(
    credentials: dict[str, str], keep: set[str]
) -> list[str]:
    """Clear captured key-scoped rows whose deployment credential is gone (#372).

    A capture pass only writes providers that still resolve a deployment
    credential, so a provider whose env variable was removed (or whose
    ``trustKeyScopedListing`` flag was dropped from ``models.json``) would keep
    its last captured listing forever — still reported as
    ``key_scoped_source: "deployment"`` — a frozen list no credential can back.

    Rows are cleared only for providers with **no stored key**: a stored key
    owns its own rows and its own capture path, so this must never touch them.
    Without a stored key the remaining rows can only be deployment-captured or
    orphaned — ``key_scoped_source`` cannot tell those apart for rows written
    before this change — and clearing is the correct outcome either way: no
    credential exists to back the listing. ``keep`` comes from
    ``_deployment_capture_scope`` (the same skip rule the capture uses). Logs
    provider names only. Best-effort: a storage failure logs a warning naming
    the provider that was being processed and keeps its rows plus those of the
    providers not yet swept (rows cleared before the failure stay cleared) —
    this runs inside page loads, model refreshes and the startup task, none of
    which may fail because of a sweep (#376).
    """
    deployment = {normalize_provider(name) for name in credentials}
    try:
        # One spelling per provider: the row write is case-insensitive, so a
        # drifted duplicate spelling must not be cleared (and logged) twice.
        rows = await storage.list_server_provider_key_models()
    except (sqlite3.Error, OSError) as exc:
        logger.warning(
            "Unable to read key-scoped listings for the deployment sweep (%s);"
            " keeping every captured row",
            exc,
            exc_info=True,
        )
        return []
    by_lower: dict[str, str] = {}
    for row in rows:
        by_lower.setdefault(row["provider"].lower(), row["provider"])
    cleared: list[str] = []
    providers = sorted(by_lower.values())
    for index, provider in enumerate(providers):
        normalized = normalize_provider(provider)
        if normalized in deployment or normalized in keep:
            continue
        try:
            stored_cleared = await storage.set_server_provider_key_models(
                provider, [], status=None
            )
        except (sqlite3.Error, OSError) as exc:
            # A failed read and a failed per-provider write are different
            # faults, and a failure mid-sweep says nothing about the rows
            # already cleared — say all three (#376).
            logger.warning(
                "Unable to clear the stale deployment key-scoped listing for"
                " provider=%s (%s); keeping its rows and those of the providers"
                " not yet swept (%s). Already cleared before the failure: %s",
                provider,
                exc,
                providers[index + 1 :],
                cleared,
                exc_info=True,
            )
            return cleared
        if stored_cleared:
            cleared.append(provider)
    if cleared:
        logger.info(
            "Cleared captured deployment key-scoped listings for providers that"
            " no longer resolve a deployment credential: %s",
            cleared,
        )
    return cleared


async def capture_deployment_provider_listings(
    *,
    force: bool = False,
    credentials: dict[str, str] | None = None,
    key_capable: frozenset[str] | None = None,
) -> dict[str, int]:
    """Capture key-scoped listings for deployment-env provider credentials (#372).

    A custom provider whose key comes from the deployment env (``models.json``
    ``apiKey: "$VAR"``, ``trustKeyScopedListing: true``) — or a registered
    provider keyed from the ambient environment (``OPENAI_API_KEY``, #376) —
    has no stored credential, so the add/rotate capture (#350) never runs and
    the server provider listing falls back to the provider's static manifest.
    The sidecar serves a live key-scoped listing for exactly that credential —
    capture it so the offered set matches what the gateway serves.

    Best-effort per provider: a failure logs a warning and leaves its existing
    rows untouched, never propagating. Runs at most once per
    ``_DEPLOYMENT_LISTING_TTL_SEC`` unless ``force`` (model refresh, per
    provider refresh) or the capturable credential map changed since the last
    pass (#376) — a key add/rotate/remove is never invisible for a TTL.
    Never touches the admin's model selection. ``credentials`` reuses an
    already-resolved map so one request reads the manifest once; ``None``
    means the manifest read failed (or is unresolved), which keeps every
    captured row and sweeps nothing. Each pass also clears captured rows whose
    deployment credential disappeared (``_clear_stale_deployment_listings``)
    — including a pass that resolves no credential at all. Only providers the
    sidecar reports as key-capable are captured (#376): an unsupported provider
    is never sent to ``/models/for-api-key``, which would answer it with a 400.
    ``key_capable`` reuses an already-fetched capability answer, so one request
    performs one ``supported_key_providers()`` lookup. Returns
    ``{provider: captured model count}`` for the providers captured by this
    call; a provider that gains a stored key during the pass is skipped rather
    than overwritten (#376).
    """
    global _deployment_listing_state
    if credentials is None:
        from rootcoz.ai_client import deployment_provider_credentials

        credentials = deployment_provider_credentials()
    if credentials is None:
        # The manifest could not be read (#376): nothing is known about which
        # rows a live credential still backs, so a sweep here would clear
        # them all. The resolver already logged the warning.
        return {}
    if key_capable is None:
        key_capable = _key_capable_ids(await supported_key_providers())
    try:
        capturable, keep = await _deployment_capture_scope(credentials, key_capable)
    except sqlite3.Error, OSError:
        logger.warning(
            "Unable to read stored server providers; skipping deployment"
            " key-scoped capture"
        )
        return {}
    digest = _deployment_credentials_digest(capturable)
    now = _time.monotonic()
    if (
        not force
        and _deployment_listing_state is not None
        and _deployment_listing_state[1] == digest
        and now - _deployment_listing_state[0] < _DEPLOYMENT_LISTING_TTL_SEC
    ):
        return {}
    _deployment_listing_state = (now, digest)
    await _clear_stale_deployment_listings(capturable, keep)
    captured: dict[str, int] = {}
    for provider, key in capturable.items():
        models, status = await _capture_deployment_provider_listing(provider, key)
        if status == "supported":
            captured[provider] = len(models)
    return captured


# Each candidate costs a real sidecar turn, so verification is bounded; this is
# an attempt bound, not data truncation.
# shortcut: verification tries at most 5 discovered models; raise this if a
# provider ever front-loads more than 5 unusable models.
_MAX_VERIFICATION_CANDIDATES = 5


async def _resolve_verification_model(
    provider: str, key: str, requested: str | None
) -> tuple[list[str], HTTPException | None]:
    """Model ids to verify a key with — ``(models, error)``, one always set.

    Shared by add, rotate and store-deployment-key (#378). A caller-supplied
    model always wins and never triggers discovery. Without one, the key's own
    scoped listing supplies the candidates, which is the only way a key-capable
    provider with no catalog model template can be verified at all — a
    hand-typed id would be rejected by the sidecar. Every usable entry is
    returned, usable first, so one unusable id cannot block a key that a later
    listed model verifies (#378). Manifest-only entries are skipped: they are
    not key-verified. An unsupported/empty listing is an error telling the
    admin to type a model id; a rejected credential is an error telling them to
    fix the key, since discovery fails the same way as verification would. The
    key never reaches the logs.
    """
    model = (requested or "").strip()
    if model:
        return [model], None
    from rootcoz.ai_client import (
        _listing_entry_usable,
        auth_failure_status,
        models_for_api_key,
    )

    try:
        discovery = await models_for_api_key(provider, key)
        entries = [
            entry for entry in discovery["models"] if entry.get("source") != "manifest"
        ]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        if auth_status := auth_failure_status(exc):
            logger.info(
                "Key-scoped model discovery rejected the credential for"
                " provider=%s (HTTP %s)",
                provider,
                auth_status,
            )
            return [], HTTPException(
                status_code=400,
                detail=(
                    "The credential was rejected by the provider"
                    f" (HTTP {auth_status}); check the key before retrying"
                ),
            )
        logger.debug(
            "Key-scoped model discovery unavailable for provider=%s;"
            " verification needs an explicit model id",
            provider,
        )
        entries = []
    ordered = sorted(entries, key=lambda entry: not _listing_entry_usable(entry))
    models = list(dict.fromkeys(entry["id"] for entry in ordered))
    if not models:
        return [], HTTPException(
            status_code=400,
            detail=(
                f"Provider '{provider}' exposes no models for this credential;"
                " enter a model id to verify against"
            ),
        )
    logger.debug(
        "Verifying server provider key for %s against discovered model ids %s",
        provider,
        models[:_MAX_VERIFICATION_CANDIDATES],
    )
    return models, None


async def _selection_seed_catalog_models(
    provider: str, *, discovery: dict[str, Any] | None
) -> list[str] | None:
    """The catalog ids a fresh key add would seed, resolved before the write.

    ``None`` when the seed needs no catalog: the provider already has a
    selection (the seed is a no-op), or the key-scoped capture stores a
    listing of its own — including the empty-id sentinel of a verified-empty
    one — which the seed always prefers. Only an empty capture (discovery
    unavailable, or no listing endpoint) makes the seed fall back to the
    catalog, and this answers that fallback *before* the credential is
    stored — the seed runs after that write, so a refusal there would leave a
    managed provider with no selection (every model withdrawn), no audit row,
    and a ``409 use rotate-key`` on the retry (#586 r7).
    """
    if any(
        row["provider"].lower() == provider.lower()
        for row in await storage.list_server_provider_models()
    ):
        return None
    if discovery is not None and discovery["modelListingSupported"]:
        # The capture stores this listing, sentinel included, so the seed reads
        # the key-scoped rows and never asks for the catalog.
        return None
    catalog = await bounded_model_catalog()
    if catalog is None:
        # Unknowable where the seed would land: refuse while nothing is stored.
        raise HTTPException(
            status_code=503, detail="AI model catalog is temporarily unavailable"
        )
    return [
        entry["id"]
        for entry in catalog
        if isinstance(entry.get("provider"), str)
        and entry["provider"].lower() == provider.lower()
        and isinstance(entry.get("id"), str)
        and entry["id"]
    ]


async def _verify_and_store_server_provider_key(
    provider: str,
    body: ServerProviderKeyInput,
    request: Request,
    *,
    replacing: bool,
    promoted: bool = False,
    include_model_count: bool = False,
) -> JSONResponse:
    """Shared add/rotate/store path: verify the key with a real turn, then store.

    ``promoted`` is set by ``store-deployment-key``, which hands over the
    credential the deployment already resolves instead of one an admin typed:
    the audit action then distinguishes it (``provider.key.promote``) while the
    target/outcome/details shape stays identical to add/rotate (#379).

    ``include_model_count`` adds the captured key-scoped model count to the
    success payload (#378) — reported only when the capture actually produced
    a listing, so a caller never presents a zero as "this key reaches nothing".
    """
    # Resolve to the sidecar's exact-case id up front (#347): verification,
    # the duplicate check, and storage all see the canonical spelling, so
    # a lowercase add behaves identically to the catalog's ``EnMaaS`` and
    # cannot create a mixed-case duplicate row.
    canonical = await _canonical_key_provider_id(provider)
    if canonical is None:
        raise HTTPException(
            status_code=400, detail="Provider does not support session API keys"
        )
    provider = canonical
    key = body.api_key.get_secret_value()
    if error := _validate_submitted_api_key(key):
        raise HTTPException(status_code=400, detail=error)
    from rootcoz.ai_client import verify_ai_key

    # Never empty: capability and key are validated above, and discovery only
    # runs for a key-capable provider (#378).
    models, model_error = await _resolve_verification_model(
        provider, key, body.verification_model
    )
    if model_error is not None:
        raise model_error
    # Try the discovered candidates in order: a listed id pi-config cannot open
    # a session for must not block a key a later listed model verifies (#378).
    # The last outcome is the answer once every attempt failed.
    outcome = "inconclusive"
    for model in models[:_MAX_VERIFICATION_CANDIDATES]:
        outcome = await verify_ai_key(provider, model, key)
        if outcome == "accepted":
            break
    if outcome != "accepted":
        # Mirror the user flow: report the outcome, never store an untested key.
        if promoted:
            # A promotion that never stores its credential still happened: the
            # attempt is the trail entry (the success row is written below).
            await record_audit(
                action="provider.key.promote",
                actor=auth_principal.get_principal(request).username,
                message=(
                    f"Admin '{auth_principal.get_principal(request).username}' promoted the deployment"
                    f" credential for '{provider}' (failure: verification_{outcome})"
                ),
                target_type="provider",
                target_id=provider,
                outcome="failure",
                details={"provider": provider, "reason": f"verification_{outcome}"},
                request=request,
            )
        message = {
            "rejected": "Check the key and selected model; existing credential unchanged.",
            "inconclusive": "Try again when the provider is available; existing credential unchanged.",
        }.get(outcome)
        return JSONResponse(
            content=strip_sensitive_from_response(
                {
                    "outcome": outcome,
                    "ok": False,
                    **({"message": message} if message else {}),
                }
            ),
            headers={"Cache-Control": "no-store"},
        )
    # Re-check the credential AFTER verification and BEFORE the write: the
    # sidecar round-trip above can take seconds, and a concurrent add during
    # it must not be silently overwritten by this one, nor a concurrent
    # removal resurrected without its model selections.
    exists = await _has_stored_server_key(provider)
    if exists and not replacing:
        raise HTTPException(
            status_code=409,
            detail=f"Provider '{provider}' already has a stored key; use rotate-key",
        )
    if replacing and not exists:
        raise HTTPException(
            status_code=404, detail=f"Provider '{provider}' has no stored key"
        )
    # Compare-and-swap expectation for the credential write below (#350 r3): a
    # rotate expects the generation read here, a fresh add expects no row. Both
    # are tested inside the write's own transaction, so an overlapping
    # add/rotate landing after the re-check above is refused with a 409 instead
    # of settling on whichever write runs last — an older rotation never
    # replaces a newer key.
    expected_generation: int | None = None
    if replacing:
        expected_generation = await storage.get_server_credential_generation(provider)
        if expected_generation is None:
            raise HTTPException(
                status_code=404, detail=f"Provider '{provider}' has no stored key"
            )
    # One action per attempt, named before the first mutation so a failure
    # after it still lands on the right action (#586 r7).
    action = (
        "provider.key.rotate"
        if replacing
        else "provider.key.promote"
        if promoted
        else "provider.key.store"
    )
    try:
        # The seed below runs after the credential write, so everything it
        # needs is resolved here, while a refusal still changes nothing: a
        # refusal after the write would leave the provider managed with no
        # selection rows (every model withdrawn), no audit row, and a 409
        # "use rotate-key" on the retry (#586 r7). The capture's own discovery
        # is what decides whether a catalog is needed at all — an empty one is
        # the only case that falls back to it — so it runs first and the
        # capture reuses its answer (#586 r8). A rotate reseeds nothing, by
        # design, so it needs no catalog.
        discovery = await _discover_key_scoped_models(provider, key)
        seed_catalog_models = (
            None
            if replacing
            else await _selection_seed_catalog_models(provider, discovery=discovery)
        )
        # The generation this write assigned, returned from inside the upsert's
        # transaction — never re-read: an overlapping rotation (even to the same
        # key) landing before a separate read would hand this capture the newer
        # credential's generation and let its stale snapshot through (#350 r3).
        try:
            generation = await storage.set_server_ai_credential(
                provider,
                key,
                auth_principal.get_principal(request).username or "admin",
                expected_generation=expected_generation,
                expect_absent=not replacing,
            )
        except storage.ServerCredentialConflictError as exc:
            # Nothing was written: the newer credential stays exactly as the
            # concurrent add/rotate left it. The refusal is audited once by the
            # HTTPException handler below (reason ``conflict``).
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Provider '{provider}' changed concurrently (another add or"
                    " rotate landed first); retry, or check the current key"
                ),
            ) from exc
        # Key-scoped capture (#350): after a successful verification, record the
        # models this key can actually access. A listing-unsupported provider or
        # a transient discovery failure never blocks the add — a failed
        # discovery clears any previous key's rows (this key's listing is
        # unknown, never the old key's), and the server pool falls back to the
        # static catalog for this provider. The capture is bound to the
        # credential generation just written (#350 r2): a concurrent rotate
        # bumps it and this capture's writes are skipped.
        key_models, capture_status = await _capture_key_scoped_models(
            provider,
            key,
            discovery=discovery,
            keep_on_failure=False,
            generation=generation,
        )
        if not replacing:
            # Last write of the add: the credential is durable by now, so this
            # seed cannot refuse — its catalog answer was resolved above.
            await _seed_server_provider_selection(
                provider,
                auth_principal.get_principal(request).username or "admin",
                request=request,
                catalog_models=seed_catalog_models,
            )
        await record_audit(
            action=action,
            actor=auth_principal.get_principal(request).username,
            message=(
                f"Admin '{auth_principal.get_principal(request).username}' "
                + (
                    "promoted the deployment credential"
                    if promoted
                    else "stored server provider key"
                )
                + f" for '{provider}' (verified"
                + (
                    f", {len(key_models)} key-scoped models"
                    if capture_status == "supported"
                    else ""
                )
                + ")"
            ),
            target_type="provider",
            target_id=provider,
            details={"provider": provider, "outcome": "accepted"},
            request=request,
        )
    except HTTPException as exc:
        # A promotion's own route writes its refusal rows (exactly one per
        # attempt); add/rotate answer their refusals here.
        if not promoted:
            await _record_refused_attempt(
                action=action,
                request=request,
                message=(
                    f"Admin '{auth_principal.get_principal(request).username}' stored server provider"
                    f" key for '{provider}'"
                ),
                target_type="provider",
                target_id=provider,
                exc=exc,
                details={"provider": provider},
            )
        raise
    except Exception:
        # A mutating attempt is never invisible because a later step broke.
        # shortcut: a storage failure between the credential write and the seed
        # leaves the provider keyed with no selection (a 500, not a rollback —
        # undoing needs a generation-bound credential delete); upgrade if a real
        # database failure is ever seen here (#586 r7).
        await _record_failed_attempt(
            action=action,
            request=request,
            message=(
                f"Admin '{auth_principal.get_principal(request).username}' stored server provider key"
                f" for '{provider}'"
            ),
            target_type="provider",
            target_id=provider,
            reason="store_interrupted",
            details={"provider": provider},
        )
        raise
    return JSONResponse(
        content=strip_sensitive_from_response(
            {
                "outcome": "accepted",
                "ok": True,
                **(
                    {"model_count": len(key_models)}
                    if include_model_count and capture_status == "supported"
                    else {}
                ),
            }
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/admin/server-providers", operation_id="listServerProvidersEndpoint")
async def list_server_providers_endpoint(request: Request) -> JSONResponse:
    """List server provider key state and per-model selection (admin only).

    Never returns keys. One entry per catalog provider, plus stored
    providers that left the catalog and every provider the sidecar registers
    as key-capable (#378 — a provider with no catalog model would otherwise
    be invisible and could never be offered a key), each with key presence,
    verification state, a ``managed`` flag, and its models with ``included`` +
    ``free`` flags — unmanaged providers (no stored key, no selection rows)
    report their whole catalog as included, matching what the server pool
    actually exposes for them.
    """
    _require_admin(request)
    # Catalog first: ambient deployment credentials (#376) resolve against the
    # last-known catalog, so a cold cache would report a provider keyed from
    # the environment as not refreshable on this page load. Bounded like every
    # catalog surface: a hung sidecar leaves the card to answer from stored,
    # registry and manifest rows instead of holding the page.
    catalog = await bounded_model_catalog() or []
    # Deployment-env credentials (#372) have no stored key whose add/rotate
    # would capture their key-scoped listing. Capture it here (TTL-cached) so
    # the offered set is the live listing, not the provider's static manifest.
    # One resolved map feeds both the capture and the source field below.
    from rootcoz.ai_client import (
        server_credential_providers,
        server_credential_sources,
    )

    # One capability answer per page load (#376): it gates the deployment
    # capture below and feeds the ``supports_key`` flag further down.
    key_providers = await supported_key_providers()
    key_capable = _key_capable_ids(key_providers)
    # Deployment credentials before the capture below needs them; the stored
    # rows are read after it — a key stored while the capture runs must win
    # (``test_stored_key_appearing_mid_capture_wins``), so the two halves of
    # ``ai_client.server_provider_options()`` (#586) cannot be one read here.
    # Membership itself is not decided here: ``holds_credential`` below comes
    # from ``ai_client.server_credential_providers()``, the one rule the picker
    # uses too, once the stored rows have been read. Both manifest-derived
    # answers come from one read of ``models.json`` (#586 r2).
    deployment_credentials, sidecar_declared = server_credential_sources()
    # Providers this load holds a deployment credential for — the same
    # ``capturable`` scope the capture writes with, so a stored key is not
    # counted here (it owns its rows) and the refresh flag below cannot drift
    # from what a capture would actually do. A provider the sidecar reports as
    # not key-capable drops out here too, so it is neither listed as key-scoped
    # nor offered a refresh it cannot serve (#376). ``None`` = manifest
    # unreadable.
    capturable: set[str] | None = None
    if deployment_credentials is not None:
        await capture_deployment_provider_listings(
            credentials=deployment_credentials, key_capable=key_capable
        )
        capturable_credentials, _keep = await _deployment_capture_scope(
            deployment_credentials, key_capable
        )
        capturable = {normalize_provider(name) for name in capturable_credentials}
    # Providers the deployment env resolves a credential for, capture aside
    # (#378): this is what ``store-deployment-key`` reads, so it must answer
    # from the resolution alone — a provider is storable before (and without)
    # any key-scoped listing. An unreadable manifest resolves nothing.
    deployment_credential_ids = frozenset(
        normalize_provider(name) for name in deployment_credentials or ()
    )
    # Case-insensitive join (#347): storage matches providers ignoring case,
    # so a key stored as "Google" must key the catalog's "google" entry —
    # an exact-name lookup would split it into keyed + unkeyed rows.
    stored = {
        normalize_provider(row["provider"]): row
        for row in await storage.list_server_ai_providers()
    }
    # Which providers hold a server credential, from the one shared rule (#586)
    # — the same answer the settings picker derives its options from, so the
    # card and the picker cannot drift apart. Both spellings of every holder
    # are keys, so a catalog ID and a public name both match.
    credential_providers = server_credential_providers(
        stored=(row["provider"] for row in stored.values()),
        deployment=deployment_credentials,
        sidecar_declared=sidecar_declared,
    )
    selections: dict[str, dict[str, bool]] = {}
    for row in await storage.list_server_provider_models():
        selections.setdefault(row["provider"].lower(), {})[row["model"]] = True
    free_by_provider: dict[str, set[str]] = {}
    for row in await storage.list_free_ai_models():
        free_by_provider.setdefault(row["provider"].lower(), set()).add(row["model"])
    supported = {p.lower() for p in key_providers}
    # Key-scoped listings captured at add/rotate (#350): for a keyed
    # provider these replace the static catalog as the offered model set —
    # a restricted key must not offer models it cannot use. Providers with
    # no rows (listing unsupported / discovery failed) keep the catalog.
    key_scoped: dict[str, dict[str, dict[str, Any]]] = {}
    # Stored spelling per lowercase join key (#350 r2): fallback entries for
    # providers the catalog no longer lists must keep the stored casing —
    # pi-config matches session providers by their exact id.
    key_scoped_ids: dict[str, str] = {}
    for row in await storage.list_server_provider_key_models():
        key_scoped.setdefault(row["provider"].lower(), {})[row["model"]] = row
        key_scoped_ids.setdefault(row["provider"].lower(), row["provider"])

    models_by_provider: dict[str, list[dict[str, Any]]] = {}
    for entry in catalog:
        provider = entry.get("provider")
        model = entry.get("id")
        if not isinstance(provider, str) or not isinstance(model, str) or not model:
            continue
        scoped_rows = key_scoped.get(provider.lower())
        if scoped_rows is not None and model not in scoped_rows:
            # Key-scoped (#350): the catalog model is not accessible to the
            # stored key — do not offer it.
            continue
        models_by_provider.setdefault(provider, []).append(
            {"id": model, "name": entry.get("name") or model}
        )
    # Key-scoped models the static catalog lacks still belong to the offered
    # set (#350) — the listing is the source of truth for a keyed provider.
    # The empty-string sentinel (verified-empty listing) contributes no
    # offered model but still marks the provider key-scoped.
    for provider_lower, scoped_rows in key_scoped.items():
        provider = next(
            (p for p in models_by_provider if p.lower() == provider_lower),
            key_scoped_ids.get(provider_lower, provider_lower),
        )
        known = {m["id"] for m in models_by_provider.get(provider, [])}
        for model, row in sorted(scoped_rows.items()):
            if model and model not in known:
                models_by_provider.setdefault(provider, []).append(
                    {"id": model, "name": row.get("name") or model}
                )
    # Stored selections whose model left the offered set stay visible so
    # the UI can render and clear them (stale pairs are ignored at runtime).
    for provider_lower, selected in selections.items():
        provider = next(
            (p for p in models_by_provider if p.lower() == provider_lower),
            provider_lower,
        )
        known = {m["id"] for m in models_by_provider.get(provider, [])}
        for model in selected:
            if model not in known:
                models_by_provider.setdefault(provider, []).append({"id": model})

    providers = []
    # Case-insensitive union (#347): the stored map is keyed by the
    # normalized (lowercase) spelling, so its keys must fold into the
    # catalog's mixed-case entry (e.g. ``EnMaaS``) instead of splitting
    # the listing into a second lowercase row.
    listed_ids = {p.lower(): p for p in models_by_provider}
    for stored_id in stored:
        listed_ids.setdefault(stored_id.lower(), stored_id)
    # Registry-only providers (#378): the sidecar registers ~30 key-capable
    # providers, but only one with a model in the catalog reaches the UI's
    # "Find a provider" picker — an admin could never store a key for the
    # rest. Union the capability answer already fetched above (one lookup per
    # request, never a second call); the sidecar's exact spelling wins, and
    # the case-insensitive join keeps a catalog/stored entry's casing. A
    # ``supportsSessionApiKey: false`` provider is not in this list at all.
    for key_provider in key_providers:
        listed_ids.setdefault(key_provider.lower(), key_provider)
    # A provider the sidecar's own manifest authenticates gets a row even with
    # no catalog model and no key-capability entry: the picker offers it
    # (``holds_credential``), so the card must show it too (#586). The declared
    # ID is what the runtime resolves, so it is the row's spelling — but it is
    # folded on the lowercase key, or a mixed-case ``EnMaaS`` would get a
    # second row beside the catalog's ``enmaas``.
    for declared_id in sidecar_declared:
        listed_ids[declared_id.lower()] = declared_id
    # Catalog rows by the same folded key, each bucket keeping its own spelling:
    # the row's spelling may now come from the manifest while the catalog bucket
    # keeps its own casing. Two providers that differ only in case are distinct
    # providers (``_catalog_provider_spelling`` refuses to pick between them), so
    # one bucket must never overwrite the other — that would attach one
    # provider's models to the other's row (#586 r5).
    catalog_models: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for catalog_id, rows in models_by_provider.items():
        catalog_models.setdefault(catalog_id.lower(), {})[catalog_id] = rows
    for provider in sorted(listed_ids.values()):
        provider_lower = provider.lower()
        # Managed = stored selection rows or a stored key — the same rule
        # ``ai_client._load_server_pool_selection`` scopes the server pool
        # with. An unmanaged provider exposes its whole catalog, so the
        # listing must report every catalog model included: reporting them
        # unchecked would let one Free-pill click PUT a draft with a single
        # model and silently withdraw the rest of the catalog (#347 r4).
        managed = provider_lower in selections or normalize_provider(provider) in stored
        selected = selections.get(provider_lower, {})
        # The row's own spelling first, so a case-distinct provider lists exactly
        # its own models. A row whose spelling no bucket carries takes the one
        # bucket only when there is exactly one candidate — the manifest-declared
        # ``EnMaaS`` beside a catalog ``enmaas`` (#586 r4). With more than one
        # case-variant the row has no models of its own and guessing would serve
        # another provider's models, so it lists none (#586 r6).
        catalog_buckets = catalog_models.get(provider_lower, {})
        if provider in catalog_buckets:
            catalog_rows = catalog_buckets[provider]
        elif len(catalog_buckets) == 1:
            catalog_rows = next(iter(catalog_buckets.values()))
        else:
            catalog_rows = []
        models = [
            {
                "id": m["id"],
                "name": m.get("name") or m["id"],
                "included": (m["id"] in selected) if managed else True,
                "free": m["id"] in free_by_provider.get(provider_lower, set()),
            }
            for m in catalog_rows
        ]
        record = stored.get(normalize_provider(provider))
        # Which credential captured the key-scoped listing above (#372): a
        # stored server key or the deployment env's env-referenced manifest
        # key. The deployment case keeps has_key False — nothing is stored —
        # so the UI can show a live, deployment-verified listing alongside it.
        # Both sources require captured rows (#376): a stored credential with
        # no listing (unsupported discovery / failed capture) is not a source,
        # or ``key_scoped: false`` would come with ``key_scoped_source:
        # "stored"``.
        key_scoped_source: ServerProviderKeyScopedSource | None = None
        if record is not None and provider_lower in key_scoped:
            key_scoped_source = "stored"
        elif record is None and (
            capturable is not None
            and provider_lower in capturable
            and provider_lower in key_scoped
        ):
            key_scoped_source = "deployment"
        # Whether the refresh-models endpoint can act for this provider (#376):
        # it reads a stored key or re-captures with a capturable deployment
        # credential the sidecar reports as key-capable. With the manifest
        # unreadable (``capturable`` None) no deployment credential can be
        # resolved — the retained listing has nothing to refresh with — so only
        # a stored key keeps it offered. Boolean only.
        can_refresh_models: ServerProviderCanRefreshModels = record is not None or (
            capturable is not None and provider_lower in capturable
        )
        # Whether the deployment env resolves this provider's credential
        # (#378). A stored key is the provider's credential — nothing is left
        # for the deployment env to contribute (``store-deployment-key``
        # answers 409 for it), so it reports False.
        has_deployment_credential: ServerProviderHasDeploymentCredential = (
            record is None and normalize_provider(provider) in deployment_credential_ids
        )
        # Whether any source holds a server credential for this provider (#586)
        # — a stored key, a deployment/ambient credential, or the sidecar's own
        # ``models.json`` key. The row membership the card renders and the
        # admin picker both read, from ``server_credential_providers()``.
        holds_credential: ServerProviderHoldsCredential = (
            provider_lower in credential_providers
        )
        providers.append(
            {
                "provider": provider,
                "managed": managed,
                "has_key": record is not None,
                "verified": record is not None,
                "verified_at": record.get("verified_at", "") if record else "",
                "supports_key": provider.lower() in supported,
                # True when the last add/rotate captured a key-scoped listing
                # (#350) — the models above are exactly what the key can
                # access. A keyed provider without it falls back to the
                # static catalog (no listing endpoint / failed discovery).
                "key_scoped": provider_lower in key_scoped,
                # Outcome of the last key-scoped capture (#350 r2):
                # supported / unsupported / unavailable. "unavailable" can
                # coexist with key_scoped true — a failed refresh kept the
                # last snapshot — telling the admin the listed models are
                # stale, not that no listing endpoint exists.
                "key_scoped_status": record.get("key_capture_status")
                if record
                else None,
                "key_scoped_source": key_scoped_source,
                "can_refresh_models": can_refresh_models,
                "has_deployment_credential": has_deployment_credential,
                "holds_credential": holds_credential,
                "models": models,
            }
        )
    return JSONResponse(
        content=strip_sensitive_from_response({"providers": providers}),
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/admin/server-providers", operation_id="addServerProvider")
async def add_server_provider(
    request: Request, body: ServerProviderKeyInput
) -> JSONResponse:
    """Add a server provider key (admin only) — verified before storing."""
    _require_admin(request)
    provider = body.provider.strip()
    if await _has_stored_server_key(provider):
        raise HTTPException(
            status_code=409,
            detail=f"Provider '{provider}' already has a stored key; use rotate-key",
        )
    return await _verify_and_store_server_provider_key(
        provider, body, request, replacing=False
    )


@app.post(
    "/api/admin/server-providers/{provider:path}/store-deployment-key",
    operation_id="storeDeploymentProviderKey",
)
async def store_deployment_provider_key(
    provider: str, request: Request, body: StoreDeploymentProviderKeyRequest
) -> JSONResponse:
    """Promote a deployment credential into the stored key store (admin only, #378).

    A provider keyed from the deployment env (``models.json`` ``"$VAR"`` or an
    ambient ``<PROVIDER_ID>_API_KEY``) already resolves a working credential,
    so the admin never re-enters it: this reads the same in-memory resolution
    and hands it to the shared add path, which verifies with a real turn,
    encrypts, bumps the credential generation, captures the key-scoped listing,
    seeds the selection, and writes the ``[AUDIT]`` line naming the admin and
    the provider. Nothing here reads, returns or logs key material, a prefix of
    it, or the resolved value of the variable behind it.

    Only the states that make the action impossible are HTTP errors: a key
    already stored (``409`` — rotate instead) and no deployment credential
    resolved (``404``; an unreadable manifest resolves nothing either, which is
    never a ``500``). A rejected or inconclusive verification follows the
    add/rotate convention — ``200`` with ``ok: false`` and nothing stored.
    ``verification_model`` is optional: omitted, the credential's own first
    discovered model verifies it, and a ``400`` asks for one when discovery
    exposes none (#378).

    Every exit writes exactly one ``provider.key.promote`` row: the shared add
    path writes ``success`` (or a rejected verification's ``failure``) and the
    refusals below are audited here from their status code, with a reason code
    and never the key.
    """
    try:
        _require_admin(request)
        # Stored first: that answer needs no credential, so it must not hide
        # behind a "no deployment credential" 404.
        if await _has_stored_server_key(provider):
            raise HTTPException(
                status_code=409,
                detail=f"Provider '{provider}' already has a stored key; use rotate-key",
            )
        from rootcoz.ai_client import deployment_provider_credentials

        credentials = deployment_provider_credentials()
        # ``None`` is an unreadable manifest (the resolver logged why): it
        # resolves nothing right now, so it answers like "no credential", never
        # a 500.
        match = next(
            (
                (name, key)
                for name, key in (credentials or {}).items()
                if normalize_provider(name) == normalize_provider(provider)
            ),
            None,
        )
        if match is None:
            raise HTTPException(
                status_code=404,
                detail=f"Provider '{provider}' has no deployment credential to store",
            )
        name, key = match
        # The resolved credential is handed over as the submitted key, so the
        # add path does every part of the store exactly once, for both entry
        # points.
        return await _verify_and_store_server_provider_key(
            name,
            ServerProviderKeyInput(
                provider=name,
                api_key=SecretStr(key),
                verification_model=body.verification_model,
            ),
            request,
            replacing=False,
            promoted=True,
            include_model_count=True,
        )
    except HTTPException as exc:
        await _record_refused_attempt(
            action="provider.key.promote",
            request=request,
            message=(
                f"Promotion of the deployment credential for '{provider}'"
                f" by '{auth_principal.get_principal(request).username}'"
            ),
            target_type="provider",
            target_id=provider,
            exc=exc,
            details={"provider": provider},
        )
        raise


@app.post(
    "/api/admin/server-providers/{provider:path}/rotate-key",
    operation_id="rotateServerProviderKey",
)
async def rotate_server_provider_key(
    provider: str, request: Request, body: ServerProviderKeyInput
) -> JSONResponse:
    """Replace a server provider key (admin only) — re-verified before storing."""
    _require_admin(request)
    if not await _has_stored_server_key(provider):
        raise HTTPException(
            status_code=404, detail=f"Provider '{provider}' has no stored key"
        )
    # The rotate body carries the provider again; the path is authoritative.
    return await _verify_and_store_server_provider_key(
        provider, body, request, replacing=True
    )


@app.post(
    "/api/admin/server-providers/{provider:path}/refresh-models",
    operation_id="refreshServerProviderModels",
)
async def refresh_server_provider_models(
    provider: str, request: Request
) -> JSONResponse:
    """Re-run key-scoped discovery with the stored key (admin only).

    Captures permission drift since add/rotate without re-entering the key:
    the refreshed listing replaces the stored rows, existing admin
    selections survive (runtime filtering withdraws newly inaccessible
    models), and the selection is NEVER reseeded — a deliberately empty
    selection (an admin who deselected every model) must survive a
    refresh instead of quietly re-including the whole listing. Never
    re-verifies with an LLM call; a dead key simply reports
    ``unavailable`` and keeps the last captured listing.

    A provider with no stored key is refreshed with its deployment-env
    credential instead (#372) — an env-referenced ``models.json`` key or the
    provider's ambient ``<PROVIDER_ID>_API_KEY`` (#376) is never stored, but it
    is what the sidecar lists models for. When that manifest is unreadable no
    credential can be resolved, so the answer is a retryable 503, never the
    "no stored key" 404 (#376).
    """
    _require_admin(request)
    canonical = await _canonical_key_provider_id(provider)
    if canonical is None:
        raise HTTPException(
            status_code=400, detail="Provider does not support session API keys"
        )
    provider = canonical
    try:
        key = await storage.get_server_ai_credential(provider)
    except storage.UnreadableAiCredentialsError:
        raise HTTPException(
            status_code=500, detail="Stored server AI credentials are unreadable"
        ) from None
    if key is None:
        # Deployment-env credential (#372): nothing is stored to read, but the
        # provider is keyed by the manifest's env reference and flagged for
        # key-scoped listing — a capture with that key is what refresh means.
        models, status = await _capture_deployment_listing_for(provider)
        if status == "unknown":
            # The manifest could not be read, so no credential could be
            # resolved — a transient dependency failure, not a missing key.
            raise HTTPException(
                status_code=503,
                detail="Deployment model manifest is unreadable; retry in a moment",
            )
        if status == "missing":
            raise HTTPException(
                status_code=404, detail=f"Provider '{provider}' has no stored key"
            )
        if status == "unsupported":
            # The sidecar does not serve a key-scoped listing for this provider
            # (#376): nothing was requested, so do not report a capture.
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Provider '{provider}' does not support key-scoped model listing"
                ),
            )
        await record_audit(
            action="provider.deployment_refresh",
            actor=auth_principal.get_principal(request).username,
            message=(
                f"Admin '{auth_principal.get_principal(request).username}' refreshed deployment"
                f" key-scoped models for '{provider}' ({status},"
                f" {len(models)} models)"
            ),
            target_type="provider",
            target_id=provider,
            details={"provider": provider, "count": len(models)},
            request=request,
        )
        return JSONResponse(
            content=strip_sensitive_from_response(
                {"ok": True, "status": status, "model_count": len(models)}
            ),
            headers={"Cache-Control": "no-store"},
        )
    # A None generation means the provider was removed between the key read
    # and this read — never bind a capture to "no credential" (#350 r3): an
    # unbound write would re-insert the rows the removal just deleted.
    generation = await storage.get_server_credential_generation(provider)
    if generation is None:
        raise HTTPException(
            status_code=404, detail=f"Provider '{provider}' has no stored key"
        )
    # Same key, so a failed discovery keeps the last captured listing
    # (#350 r2); the generation binding still discards the refresh when a
    # concurrent rotation moves the credential on.
    discovery = await _discover_key_scoped_models(provider, key)
    models, status = await _capture_key_scoped_models(
        provider,
        key,
        discovery=discovery,
        keep_on_failure=True,
        generation=generation,
    )
    await record_audit(
        action="provider.models_refresh",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"Admin '{auth_principal.get_principal(request).username}' refreshed key-scoped models"
            f" for '{provider}' ({status}, {len(models)} models)"
        ),
        target_type="provider",
        target_id=provider,
        details={"provider": provider, "count": len(models)},
        request=request,
    )
    return JSONResponse(
        content=strip_sensitive_from_response(
            {"ok": True, "status": status, "model_count": len(models)}
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.put(
    "/api/admin/server-providers/{provider:path}/models",
    operation_id="setServerProviderModelsEndpoint",
)
async def set_server_provider_models_endpoint(
    provider: str, request: Request, body: SetServerProviderModelsRequest
) -> JSONResponse:
    """Replace one provider's selected models and free pairs (admin only).

    ``free ⊆ included`` is normalized here: marking a model free auto-includes
    it, unchecking include clears the free flag. New pairs are validated
    against the current sidecar catalog (provider case-insensitively, model
    id exactly) like the standalone free-models save; stored selections and
    free pairs pass through unvalidated so stale survivors never block an
    unrelated edit.
    """
    _require_admin(request)
    # Last entry per model id wins; flags are normalized after the merge.
    merged: dict[str, dict[str, bool]] = {}
    for entry in body.models:
        merged[entry.id] = {"included": entry.included, "free": entry.free}
    entries = [
        {
            "id": model_id,
            "included": flags["included"] or flags["free"],
            "free": flags["free"] and (flags["included"] or flags["free"]),
        }
        for model_id, flags in merged.items()
    ]

    existing = {
        row["model"]
        for row in await storage.list_server_provider_models()
        if row["provider"].lower() == provider.lower()
    } | {
        row["model"]
        for row in await storage.list_free_ai_models()
        if row["provider"].lower() == provider.lower()
    }
    catalog = await bounded_model_catalog()
    if catalog is None:
        raise HTTPException(
            status_code=503, detail="AI model catalog is temporarily unavailable"
        )
    catalog_pairs = {
        (
            str(entry.get("provider") or "").lower(),
            str(entry.get("id") or ""),
        )
        for entry in catalog
    }
    # Key-scoped pairs (#350): a keyed provider's captured listing is a
    # valid selection target even for models the static catalog lacks.
    key_scoped_pairs = {
        (row["provider"].lower(), row["model"])
        for row in await storage.list_server_provider_key_models()
    }
    unknown = [
        {"provider": provider, "model": e["id"]}
        for e in entries
        if e["id"] not in existing
        and (provider.lower(), e["id"]) not in catalog_pairs
        and (provider.lower(), e["id"]) not in key_scoped_pairs
    ]
    if unknown:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "Unknown models in server provider selection",
                "unknown": unknown,
            },
        )
    await storage.set_server_provider_models(
        provider, entries, auth_principal.get_principal(request).username or "admin"
    )
    await record_audit(
        action="provider.models_set",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"Admin '{auth_principal.get_principal(request).username}' set server provider models"
            f" for '{provider}': {sum(1 for e in entries if e['included'])} included,"
            f" {sum(1 for e in entries if e['free'])} free"
        ),
        target_type="provider",
        target_id=provider,
        details={
            "provider": provider,
            "included": sum(1 for e in entries if e["included"]),
            "free": sum(1 for e in entries if e["free"]),
            # How many models the selection was judged against: "0 included
            # of 23" is legible, "0 included" alone is not.
            "total": len(entries),
        },
        request=request,
    )
    return JSONResponse(
        content=strip_sensitive_from_response(
            {"provider": provider, "models": entries}
        ),
        headers={"Cache-Control": "no-store"},
    )


@app.delete(
    "/api/admin/server-providers/{provider:path}",
    operation_id="deleteServerProviderEndpoint",
)
async def delete_server_provider_endpoint(
    provider: str, request: Request
) -> JSONResponse:
    """Remove a server provider's key, selection, and free pairs (admin only).

    Returns 200 with a warning payload listing the affected selected/free
    models — the frontend renders the pre-delete confirm from the GET list,
    and the response records what the deletion actually removed.
    """
    _require_admin(request)
    has_key = provider.lower() in {
        row["provider"].lower() for row in await storage.list_server_ai_providers()
    }
    # A free pair alone configures a provider too (#347 r4): deletion removes
    # them, so the existence check must see them or a free-pairs-only
    # provider 404s while its free pairs survive untouched.
    if provider.lower() not in await storage.list_configured_server_providers():
        raise HTTPException(
            status_code=404, detail=f"Provider '{provider}' is not configured"
        )
    affected = await storage.delete_server_ai_provider(provider)
    await record_audit(
        action="provider.remove",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"Admin '{auth_principal.get_principal(request).username}' deleted server provider '{provider}'"
            f" (selected={len(affected['selected_models'])}"
            f", free={len(affected['free_models'])})"
        ),
        target_type="provider",
        target_id=provider,
        details={
            "provider": provider,
            # A removal that discarded a key is not the same event as one that
            # removed a selection only.
            "had_stored_key": has_key,
            "models": len(affected["selected_models"]),
        },
        request=request,
    )
    return JSONResponse(
        content=strip_sensitive_from_response({"ok": True, "warnings": affected}),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/admin/users", operation_id="listUsersEndpoint")
async def list_users_endpoint(
    request: Request,
    limit: int | None = Query(
        None, ge=1, le=500, description="Page size (omit for every user)"
    ),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    q: str = Query(
        "", description="Case-insensitive substring search over the username"
    ),
) -> dict[str, Any]:
    """List all users (admin and regular), optionally paged and searched."""
    _require_admin(request)
    users, total = await storage.list_users_page(limit=limit, offset=offset, q=q)
    identities_by_user = await storage.list_identities_for_users(
        [u["username"] for u in users]
    )
    for user in users:
        has_api_key = bool(user.get("has_api_key", False))
        payload = auth_sso_flows.identities_payload(
            identities_by_user.get(user["username"], []), has_api_key=has_api_key
        )
        user["has_api_key"] = has_api_key
        user["identities"] = payload["identities"]
        user["identities_unlinkable"] = payload["unlinkable"]
    return {
        "users": users,
        "total": total,
        # An omitted limit means everything was returned, and then offset was
        # not applied either — report what the server did, not what was asked.
        "limit": total if limit is None else limit,
        "offset": 0 if limit is None else offset,
    }


@app.get("/api/admin/users/pending", operation_id="listPendingUsersEndpoint")
async def list_pending_users_endpoint(request: Request) -> dict[str, Any]:
    """List users awaiting approval."""
    _require_admin(request)
    users = await storage.list_pending_users()
    return {"users": users}


@app.post("/api/admin/users/{username}/approve", operation_id="approveUser")
async def approve_user(
    username: str, request: Request, body: SetCanUseServerProvidersRequest | None = None
) -> dict[str, Any]:
    """Approve a pending user registration."""
    _require_admin(request)
    grant = body.can_use_server_providers if body else None
    if not await storage.approve_pending_user(username, grant):
        status = await storage.get_user_status(username)
        if status is None:
            raise HTTPException(status_code=404, detail=f"User '{username}' not found")
        raise HTTPException(
            status_code=400,
            detail=f"User '{username}' is not pending (current status: {status})",
        )
    effective_grant = await storage.can_user_use_server_providers(username)
    notify_pending_count_changed()
    await record_audit(
        action="admin.user_approve",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"Admin '{auth_principal.get_principal(request).username}' approved user '{username}'"
            f" (can_use_server_providers={effective_grant})"
        ),
        target_type="user",
        target_id=username,
        details={"can_use_server_providers": effective_grant},
        request=request,
    )
    return {
        "username": username,
        "status": "active",
        "can_use_server_providers": effective_grant,
        "message": f"User '{username}' has been approved.",
    }


@app.post("/api/admin/users/{username}/reject", operation_id="rejectUser")
async def reject_user(username: str, request: Request) -> dict[str, Any]:
    """Reject a pending user registration."""
    _require_admin(request)
    snapshot = await storage.get_user_audit_snapshot(username)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"User '{username}' not found")
    status = snapshot["status"]
    if status != "pending":
        raise HTTPException(
            status_code=400,
            detail=f"User '{username}' is not pending (current status: {status})",
        )
    await storage.set_user_status(username, "rejected")
    notify_pending_count_changed()
    await record_audit(
        action="admin.user_reject",
        actor=auth_principal.get_principal(request).username,
        message=f"Admin '{auth_principal.get_principal(request).username}' rejected user '{username}'",
        target_type="user",
        target_id=username,
        # What the rejected account was asking for.
        details={"requested_role": snapshot["role"]},
        request=request,
    )
    return {
        "username": username,
        "status": "rejected",
        "message": f"User '{username}' has been rejected.",
    }


@app.post("/api/admin/users/{username}/rotate-key", operation_id="rotateKeyEndpoint")
async def rotate_key_endpoint(request: Request, username: str) -> JSONResponse:
    """Rotate a user's API key. Works for both admin and regular users."""
    _require_admin(request)
    try:
        body_bytes = await request.body()
        if body_bytes and body_bytes.strip():
            body = await request.json()
            if not isinstance(body, dict):
                raise HTTPException(
                    status_code=400, detail="JSON body must be an object"
                )
            custom_key = body.get("new_key")
        else:
            custom_key = None
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid JSON body: {exc}"
        ) from exc

    # Try admin key rotation first (supports custom keys)
    try:
        new_key = await storage.rotate_admin_key(username, custom_key=custom_key)
    except ValueError as exc:
        detail = str(exc)
        # If the user is not an admin, try rotating as regular user
        if "not found" in detail.lower() and not custom_key:
            try:
                new_key = await storage.rotate_user_key(username)
            except ValueError as user_exc:
                raise HTTPException(status_code=404, detail=str(user_exc)) from user_exc
        else:
            status = 404 if "not found" in detail.lower() else 400
            raise HTTPException(status_code=status, detail=detail) from exc

    await record_audit(
        action="admin.user_key_rotate",
        actor=auth_principal.get_principal(request).username,
        message=f"Admin '{auth_principal.get_principal(request).username}' rotated key for '{username}'",
        target_type="user",
        target_id=username,
        # Rotation is not a silent session kill: both stores delete every
        # session of the account, and the row says so.
        details={"sessions_invalidated": True},
        request=request,
    )
    return JSONResponse(
        content={"username": username, "new_api_key": new_key},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/admin/users/{username}/unlock", operation_id="unlockUserEndpoint")
async def unlock_user_endpoint(username: str, request: Request) -> dict[str, Any]:
    """Clear an account lock and its consecutive-failure counter (#379 §I.3)."""
    _require_admin(request)
    prior = await storage.unlock_user(username)
    if prior is None:
        raise HTTPException(status_code=404, detail=f"User '{username}' not found")
    logger.info(
        "Admin '%s' unlocked user '%s' (was_locked_at=%s failed_attempts=%d)",
        auth_principal.get_principal(request).username,
        username,
        prior["locked_at"],
        prior["failed_login_count"],
    )
    await record_audit(
        action="admin.user_unlock",
        actor=auth_principal.get_principal(request).username,
        message=f"Admin '{auth_principal.get_principal(request).username}' unlocked user '{username}'",
        target_type="user",
        target_id=username,
        details={
            "was_locked_at": prior["locked_at"],
            "failed_attempts": prior["failed_login_count"],
        },
        request=request,
    )
    return {
        "username": username,
        "locked": False,
        "failed_login_count": 0,
        "was_locked_at": prior["locked_at"],
    }


#: Detail answered for each refused disable (#379). A refusal is the caller's
#: own mistake, so it is a 400, and the admin surface is the thing protected.
_DISABLE_REFUSAL_DETAIL: dict[str, str] = {
    "self": "You cannot disable your own account",
    "last_admin": "Cannot disable the last enabled admin",
}


@app.get("/api/admin/users/{username}/identities", operation_id="adminUserIdentities")
async def admin_user_identities(username: str, request: Request) -> JSONResponse:
    """List any account's linked SSO identities (admin).

    Args:
        username: The account to inspect.
        request: The admin request.

    Returns:
        ``{"identities": [{"provider", "email", "created_at"}],
        "unlinkable": bool}`` — the same shape the self-service route returns, so
        one client component serves both.

    Raises:
        HTTPException: 403 for a non-admin, 404 when the account does not exist.
    """
    _require_admin(request)
    if await storage.get_user_by_username(username) is None:
        raise HTTPException(status_code=404, detail="User not found")
    identities = await storage.list_user_identities(username)
    return JSONResponse(
        content=auth_sso_flows.identities_payload(
            identities, has_api_key=await storage.user_has_api_key(username)
        )
    )


@app.delete(
    "/api/admin/users/{username}/identities/{provider}",
    operation_id="adminDeleteUserIdentity",
)
async def admin_delete_user_identity(
    username: str, provider: str, request: Request
) -> JSONResponse:
    """Unlink a provider from any account (admin)."""
    _require_admin(request)
    await auth_sso_flows.unlink_identity_flow(
        request,
        username,
        provider,
        audit_action="admin.identity_unlinked",
        as_admin=True,
        hooks=_sso_flow_hooks(),
    )
    return JSONResponse(
        content={"ok": True, "username": username, "provider": provider}
    )


@app.put("/api/admin/users/{username}/disabled", operation_id="setUserDisabledEndpoint")
async def set_user_disabled_endpoint(
    username: str, request: Request, body: SetUserDisabledRequest
) -> dict[str, Any]:
    """Disable or re-enable an account without deleting it (#379 §I.2).

    Refused inside storage, in one transaction, when the target is the caller
    or the last enabled admin: either would end the caller's own sessions or
    lock the admin surface until ``ADMIN_KEY`` intervenes. Re-enabling is
    always allowed.
    """
    _require_admin(request)
    actor = auth_principal.get_principal(request).username
    prior = await storage.set_user_disabled(username, body.disabled, requester=actor)
    if prior is None:
        raise HTTPException(status_code=404, detail=f"User '{username}' not found")
    if prior["refused"] is not None:
        await record_audit(
            action="admin.user_disabled",
            actor=actor,
            message=(
                f"Admin '{actor}' refused to disable user '{username}'"
                f" ({prior['refused']})"
            ),
            target_type="user",
            target_id=username,
            outcome="denied",
            details={"reason": prior["refused"], "role": prior["role"]},
            request=request,
        )
        raise HTTPException(
            status_code=400, detail=_DISABLE_REFUSAL_DETAIL[prior["refused"]]
        )
    state = "disabled" if body.disabled else "enabled"
    logger.info(
        "Admin '%s' %s user '%s' (was_disabled=%s sessions_invalidated=%s)",
        actor,
        state,
        username,
        prior["disabled"],
        prior["sessions_invalidated"],
    )
    await record_audit(
        action="admin.user_disabled" if body.disabled else "admin.user_enabled",
        actor=actor,
        message=f"Admin '{actor}' {state} user '{username}'",
        target_type="user",
        target_id=username,
        details={
            "role": prior["role"],
            "disabled": prior["disabled"],
            "sessions_invalidated": prior["sessions_invalidated"],
        },
        request=request,
    )
    return {
        "username": username,
        "disabled": body.disabled,
        "role": prior["role"],
        "sessions_invalidated": prior["sessions_invalidated"],
    }


# --- SSE for settings changes ---
_settings_listeners: set[asyncio.Event] = set()


def _broadcast_settings_change() -> None:
    """Signal all SSE listeners that settings changed."""
    for ev in _settings_listeners:
        ev.set()


@app.get("/api/admin/settings/stream", operation_id="settingsStream")
async def settings_stream(request: Request) -> StreamingResponse:
    """SSE stream for server settings changes."""
    _require_admin(request)
    return _make_sse_stream(
        request,
        _settings_listeners,
        "settings-changed",
        auth_check=_make_admin_sse_auth_check(request),
    )


@app.get("/api/admin/settings", operation_id="getAdminSettings")
async def get_admin_settings(
    request: Request,
    reveal_key: str = Query(
        "", description="Setting key to reveal (or '__all__' for all)"
    ),
) -> JSONResponse:
    """Get all server settings with metadata, current values, and sources."""
    _require_admin(request)
    return JSONResponse(
        content=await settings_registry.list_admin_settings(reveal_key=reveal_key)
    )


_TAG_FACET_AUDIT_ACTIONS: dict[str, str] = {
    "create": "tag_facet.create",
    "update": "tag_facet.update",
    "delete": "tag_facet.delete",
}


async def _record_tag_facet_audit_rows(
    changes: Sequence[dict[str, Any]],
    *,
    actor: str,
    request: Request,
) -> None:
    """Write one audit row per created/updated/deleted tag facet (never the blob)."""
    for change in changes:
        op = change["op"]
        facet_id = change["facet_id"]
        changed_fields = change["changed_fields"]
        fields_note = f" ({', '.join(changed_fields)})" if changed_fields else ""
        await record_audit(
            action=_TAG_FACET_AUDIT_ACTIONS[op],
            actor=actor,
            message=f"Tag facet '{facet_id}' {op}d{fields_note} by {actor}",
            target_type="tag_facet",
            target_id=facet_id,
            details={
                "facet_id": facet_id,
                "changed_fields": changed_fields,
            },
            request=request,
        )


def _tag_facet_audit_hook(
    *, actor: str, request: Request
) -> settings_registry.TagFacetAuditCallback:
    """Emit per-facet audit rows inside ``TAG_FACETS_WRITE_LOCK`` in DB write order."""

    async def _emit(changes: Sequence[dict[str, Any]]) -> None:
        await _record_tag_facet_audit_rows(changes, actor=actor, request=request)

    return _emit


@app.put("/api/admin/settings", operation_id="updateAdminSettings")
async def update_admin_settings(request: Request) -> JSONResponse:
    """Update one or more server settings. Body: {"settings": {"key": "value", ...}}"""
    _require_admin(request)
    body = await request.json()
    settings_updates = body.get("settings", {})
    username = auth_principal.get_principal(request).username or "admin"

    result = await settings_registry.update_settings(
        settings_updates,
        username,
        hooks=_settings_hooks(),
        on_tag_facet_changes=_tag_facet_audit_hook(actor=username, request=request),
    )
    logger.info(
        "Admin settings updated: keys=%s, by=%s",
        result.changed_keys,
        username,
    )
    await record_audit(
        action="settings.update",
        actor=username,
        message=f"Admin settings updated: keys={result.changed_keys}, by={username}",
        target_type="setting",
        details={
            "changed_keys": result.changed_keys,
            "redacted_keys": result.redacted_keys,
            # Kept for consumers of the original shape.
            "keys": result.changed_keys,
        },
        request=request,
    )

    content: dict[str, Any] = {"updated": result.changed_keys}
    if result.warnings:
        content["warnings"] = result.warnings
    return JSONResponse(content=content, status_code=200)


@app.get("/api/admin/settings/export", operation_id="exportServerSettings")
async def export_server_settings(
    request: Request,
    include_sensitive: bool = Query(
        False, description="Include decrypted sensitive settings in the export"
    ),
) -> JSONResponse:
    """Export all DB-stored server settings as a JSON document."""
    _require_admin(request)
    result = await settings_registry.export_settings(
        include_sensitive=include_sensitive
    )
    logger.info(
        "Admin settings exported: keys=%d, include_sensitive=%s, by=%s",
        result.key_count,
        include_sensitive,
        auth_principal.get_principal(request).username,
    )
    await record_audit(
        action="admin.settings_export",
        actor=auth_principal.get_principal(request).username,
        message=(
            f"Admin '{auth_principal.get_principal(request).username}' exported {result.key_count} server"
            f" settings (include_sensitive={include_sensitive})"
        ),
        target_type="settings",
        details={
            "include_sensitive": include_sensitive,
            "keys": result.key_count,
        },
        request=request,
    )
    return JSONResponse(content=result.content, headers={"Cache-Control": "no-store"})


@app.post("/api/admin/settings/import", operation_id="importServerSettings")
async def import_server_settings(request: Request) -> JSONResponse:
    """Import a settings export document (validated, atomic, with a diff)."""
    _require_admin(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(
            status_code=422, detail="Body must be a JSON settings export document"
        )
    username = auth_principal.get_principal(request).username or "admin"
    result = await settings_registry.import_settings(
        body,
        username,
        hooks=_settings_hooks(),
        on_tag_facet_changes=_tag_facet_audit_hook(actor=username, request=request),
    )
    if result.dry_run:
        return JSONResponse(content=result.content)

    logger.info(
        "Admin settings imported: applied=%d, unchanged=%d, by=%s",
        len(result.changed_keys),
        result.unchanged_count,
        username,
    )
    await record_audit(
        action="settings.import",
        actor=username,
        message=(
            f"Admin settings imported: applied={len(result.changed_keys)},"
            f" unchanged={result.unchanged_count}, by={username}"
        ),
        target_type="setting",
        details={
            "changed_keys": result.changed_keys,
            "redacted_keys": result.redacted_keys,
            # Kept for consumers of the original shape.
            "keys": result.changed_keys,
        },
        request=request,
    )
    return JSONResponse(content=result.content)


@app.post("/api/admin/settings/{key}/persist", operation_id="persistAdminSetting")
async def persist_admin_setting(request: Request, key: str) -> JSONResponse:
    """Persist an env-sourced setting's current value to the DB store."""
    _require_admin(request)
    username = auth_principal.get_principal(request).username or "admin"
    result = await settings_registry.persist_setting(
        key,
        username,
        hooks=_settings_hooks(),
        on_tag_facet_changes=_tag_facet_audit_hook(actor=username, request=request),
    )
    await record_audit(
        action="admin.setting_persist",
        actor=username,
        message=f"Admin setting persisted from env: key={key}, by={username}",
        target_type="setting",
        target_id=key,
        details=_audit_setting_details(key),
        request=request,
    )
    return JSONResponse(content={"key": result.key, "source": "db"})


@app.get("/api/admin/settings/history", operation_id="getSettingsHistory")
async def get_settings_history(
    request: Request,
    key: str = Query("", description="Filter by setting key"),
    limit: int = Query(100, description="Max entries to return", gt=0, le=1000),
) -> JSONResponse:
    """Get server settings change history."""
    _require_admin(request)
    return JSONResponse(
        content=await settings_registry.get_masked_settings_history(
            key=key, limit=limit
        )
    )


@app.delete("/api/admin/settings/{key}", operation_id="resetAdminSetting")
async def reset_admin_setting(request: Request, key: str) -> JSONResponse:
    """Reset a server setting to its env/default value (removes DB override)."""
    _require_admin(request)
    username = auth_principal.get_principal(request).username or "admin"
    result = await settings_registry.reset_setting(
        key,
        username,
        hooks=_settings_hooks(),
        on_tag_facet_changes=_tag_facet_audit_hook(actor=username, request=request),
    )
    logger.info(
        "Admin setting reset: key=%s, by=%s",
        key,
        auth_principal.get_principal(request).username,
    )
    await record_audit(
        action="settings.reset",
        actor=username,
        message=f"Admin setting reset: key={key}, by={auth_principal.get_principal(request).username}",
        target_type="setting",
        target_id=key,
        details=_audit_setting_details(key),
        request=request,
    )
    return JSONResponse(content=result.content)


# -- Integration connection tests --------------------------------------------


class _IntegrationTestError(Exception):
    """A failed integration connection test — message is safe to return."""


#: Short timeout so an admin "Test connection" click never hangs the UI.
_INTEGRATION_TEST_TIMEOUT = 10.0


def _test_result(ok: bool, message: str, **details: Any) -> dict[str, Any]:
    """Build the wire shape of a connection test result."""
    result: dict[str, Any] = {"ok": ok, "message": message}
    if details:
        result["details"] = details
    return result


async def _integration_test_request(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    auth: tuple[str, str] | None = None,
    verify: bool = True,
    params: dict[str, Any] | None = None,
) -> httpx.Response:
    """GET a URL for a connection test; never follows redirects into errors.

    Raises :class:`_IntegrationTestError` with a human-readable, secret-free
    message on transport failure — the caller turns that into ``ok: false``.
    """
    try:
        async with httpx.AsyncClient(
            verify=verify,
            timeout=_INTEGRATION_TEST_TIMEOUT,
            auth=auth,
            headers=headers,
            follow_redirects=True,
        ) as client:
            return await client.get(url, params=params)
    except httpx.HTTPError as exc:
        raise _IntegrationTestError(
            redact_urls_in_text(f"connection failed ({type(exc).__name__}): {exc}")
        ) from exc


async def _integration_test_get_json(url: str, **kwargs: Any) -> dict[str, Any]:
    """GET a JSON payload for a connection test.

    Raises :class:`_IntegrationTestError` on HTTP >= 400 or non-JSON bodies.
    """
    response = await _integration_test_request(url, **kwargs)
    if response.status_code in (401, 403):
        raise _IntegrationTestError(
            f"authentication failed (HTTP {response.status_code})"
        )
    if response.status_code >= 400:
        raise _IntegrationTestError(
            f"HTTP {response.status_code} from {redact_urls_in_text(url)}"
        )
    try:
        return response.json()
    except ValueError as exc:
        raise _IntegrationTestError("response was not valid JSON") from exc


async def _test_jenkins_connection(settings: Settings) -> dict[str, Any]:
    """Authenticated whoAmI ping against the effective Jenkins settings."""
    if not settings.jenkins_url:
        return _test_result(False, "Jenkins URL is not configured")
    try:
        client = JenkinsClient(
            url=settings.jenkins_url,
            username=settings.jenkins_user,
            password=settings.jenkins_password,
            ssl_verify=settings.jenkins_ssl_verify,
            timeout=int(_INTEGRATION_TEST_TIMEOUT),
        )
    except Exception as exc:
        logger.debug("Jenkins client init failed", exc_info=True)
        return _test_result(
            False,
            redact_urls_in_text(
                f"Failed to initialize Jenkins client: {type(exc).__name__}: {exc}"
            ),
        )
    try:
        whoami = await asyncio.to_thread(client.get_whoami_security)
    except Exception as exc:
        logger.debug("Jenkins whoAmI ping failed", exc_info=True)
        if "authentication failed" in str(exc):
            return _test_result(
                False,
                "Jenkins reachable but credentials are invalid "
                f"({exc} — check the configured username/password)",
            )
        return _test_result(
            False, f"Jenkins connection failed: {type(exc).__name__}: {exc}"
        )
    if not isinstance(whoami, dict):
        return _test_result(
            False, "Jenkins connection failed: unexpected whoAmI response"
        )
    user = str(whoami.get("name") or "")
    # SSO Jenkins reports authenticated:true even for anonymous requests, so
    # only the anonymous flag and the reported name are trusted. A missing
    # anonymous flag is treated as anonymous (conservative).
    if whoami.get("anonymous") is not False or user == "anonymous":
        return _test_result(
            False,
            "Jenkins reachable but credentials are invalid "
            "(anonymous access — check the configured username/password)",
            authenticated_user=user,
        )
    message = "Jenkins reachable and credentials valid"
    if not user:
        message += " (server did not report an authenticated user)"
    return _test_result(True, message, authenticated_user=user)


def _jira_settings_fingerprint(settings: Settings) -> str:
    """Cheap fingerprint of the Jira settings a connection test exercises.

    Covers the selected auth mode, that method's URL and TLS-verification
    fields, and its credential fields (the same fields
    ``jira_method_missing_fields`` checks). Values are SHA-256 hashed so
    the fingerprint can be compared but never decoded or logged — no
    secrets in comparisons or logs.
    """
    mode = normalize_jira_auth_mode(settings.jira_auth_mode)

    def _secret(value: SecretStr | None) -> str:
        return value.get_secret_value() if value else ""

    parts = [mode]
    if mode == "oauth":
        parts.append(_secret(settings.jira_oauth_client_secret))
        parts.append((settings.atlassian_oauth_client_id or "").strip())
        parts.append((settings.atlassian_oauth_cloud_id or "").strip())
        parts.append(str(settings.jira_oauth_ssl_verify))
    elif mode == "basic":
        parts.append((settings.jira_email or "").strip())
        parts.append(_secret(settings.jira_api_token))
        parts.append(settings.jira_cloud_url.strip())
        parts.append(str(settings.jira_cloud_ssl_verify))
    elif mode == "pat":
        parts.append(_secret(settings.jira_pat))
        parts.append(settings.jira_server_url.strip())
        parts.append(str(settings.jira_server_ssl_verify))
    elif mode == "atst":
        parts.append(_secret(settings.jira_atst_token))
        parts.append((settings.atlassian_oauth_cloud_id or "").strip())
        parts.append(str(settings.jira_oauth_ssl_verify))
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


async def _test_jira_connection(
    settings: Settings, *, admin: bool = False
) -> dict[str, Any]:
    """Current-user ping against the effective Jira connection resolution.

    *settings* carries the credentials this test probes: the admin route
    passes the server's own settings, the user route the caller's saved row
    merged onto the server's non-secrets (``_build_effective_jira_settings``)
    — one probe, two callers.

    ``admin`` enables what only an admin may have: the pre-flight that names
    server-side settings, the settings fingerprint and the
    ``jira_verified_method`` record. A user-scoped test must neither read nor
    write that state, and must never be told how to change server
    configuration a non-admin cannot change.
    """
    if admin and not jira_availability(settings)[0]:
        # The same sentence an end user reads: the method-and-field detail is
        # operator output (``jira_availability``'s DEBUG line), never this
        # endpoint's answer.
        return _test_result(False, unavailable_sentence("jira", "server_unconfigured"))
    connection = resolve_jira_connection(settings)
    if connection.mode == "none":
        # Unreachable for the admin route (its pre-flight above answered) and
        # for a user row with a saved credential — a guard so no probe is
        # attempted against an empty API base.
        return _test_result(
            False, "Jira connection failed: no usable credential was resolved"
        )
    # Snapshot of the Jira settings this test exercises — compared after
    # the network call so a mid-flight admin update cannot leave a
    # verification record for the untested configuration.
    tested_fingerprint = _jira_settings_fingerprint(settings) if admin else ""
    try:
        connection = await complete_jira_connection(connection)
    except JiraOAuthMintError as exc:
        return _test_result(False, f"Jira connection failed: {exc}")
    if not connection.api_base:
        if not admin:
            # Say the server cannot serve the saved credential without naming
            # a setting or the auth method a non-admin cannot see or change.
            return _test_result(
                False,
                "The server's Jira configuration does not cover the "
                "credential you saved — ask a server administrator to "
                "configure Jira",
            )
        return _test_result(
            False,
            # No cause claim: the pre-flight passed, so this is a cloud-ID
            # lookup that did not resolve — not a method or a field.
            jira_api_base_unresolved_message(),
        )
    if connection.mode in ("sa", "atst"):
        # OAuth 2.0 credentials carry read:jira-work only — /myself needs
        # read:jira-users and 401s with "scope does not match" — so probe
        # project visibility instead (any 200 proves auth + gateway access).
        # ATST scoped tokens get the same treatment: their scopes are
        # admin-chosen and must not be assumed to include read:jira-users.
        try:
            data = await _integration_test_get_json(
                f"{connection.api_base}{connection.api_path}/project",
                params={"maxResults": 1},
                headers=dict(connection.headers),
                auth=connection.auth,
                verify=connection.ssl_verify,
            )
        except _IntegrationTestError as exc:
            return _test_result(False, f"Jira connection failed: {exc}")
        if not isinstance(data, list):
            return _test_result(
                False, "Jira connection failed: unexpected /project response"
            )
        user = "service account"
    else:
        try:
            data = await _integration_test_get_json(
                f"{connection.api_base}{connection.api_path}/myself",
                headers=dict(connection.headers),
                auth=connection.auth,
                verify=connection.ssl_verify,
            )
        except _IntegrationTestError as exc:
            return _test_result(False, f"Jira connection failed: {exc}")
        # Validate the payload before recording anything: HTTP 200 with a
        # non-object body is a failed test, not a verified method.
        if not isinstance(data, dict):
            return _test_result(
                False, "Jira connection failed: unexpected /myself response"
            )
        user = str(
            data.get("displayName") or data.get("name") or data.get("accountId") or ""
        )
    auth_mode = {"sa": "oauth", "cloud": "basic", "server": "pat", "atst": "atst"}[
        connection.mode
    ]
    if not admin:
        return _test_result(
            True, "Jira connection successful", auth_mode=auth_mode, user=user
        )
    # A method counts as configured only once its test succeeded — record
    # the tested (selected) method as an internal DB row. Not cleared on
    # failure: the record reflects the last success, not the latest attempt.
    # Written only on change so repeated tests don't flood settings history.
    # But not when the Jira settings changed while the test was in flight:
    # update_admin_settings already deleted the record for the previous
    # setup, and this test proved the OLD credentials — re-writing the
    # marker would verify the untested new configuration.
    if _jira_settings_fingerprint(get_settings()) != tested_fingerprint:
        logger.info(
            "Jira settings changed during the connection test — "
            "verified method not recorded"
        )
        return _test_result(
            True,
            "Jira connection successful",
            auth_mode=auth_mode,
            user=user,
            note=(
                "Jira settings changed during the test — verification not "
                "recorded; re-run the test for the current settings"
            ),
        )
    try:
        existing = await storage.get_server_setting("jira_verified_method")
        if existing is None or existing.get("value") != auth_mode:
            await storage.set_server_setting("jira_verified_method", auth_mode)
            logger.info("Jira verified method recorded: %s", auth_mode)
    except Exception:
        logger.warning("Failed to record jira_verified_method", exc_info=True)
        # The confirmation gate must match the reported result — a marker
        # that could not be persisted would leave the UI inconsistent.
        return _test_result(
            False,
            "Jira connection succeeded but verification could not be recorded",
        )
    return _test_result(
        True, "Jira connection successful", auth_mode=auth_mode, user=user
    )


async def _test_github_connection(token: str) -> dict[str, Any]:
    """Current-user ping against api.github.com with *token*.

    Takes the token itself so the admin route can pass the server's own and
    the user route the caller's saved one — one probe, two callers.
    """
    if not token:
        return _test_result(False, "GitHub token is not configured")
    try:
        data = await _integration_test_get_json(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {token}"},
        )
    except _IntegrationTestError as exc:
        return _test_result(False, f"GitHub connection failed: {exc}")
    return _test_result(
        True, "GitHub connection successful", login=str(data.get("login") or "")
    )


async def _test_reportportal_connection(settings: Settings) -> dict[str, Any]:
    """Project-visibility ping against the effective Report Portal settings."""
    token = settings.reportportal_api_token
    missing = [
        name
        for name, value in (
            ("reportportal_url", settings.reportportal_url),
            ("reportportal_api_token", token),
            ("reportportal_project", settings.reportportal_project),
        )
        if not value
    ]
    if missing:
        return _test_result(
            False, f"Report Portal is not configured (missing: {', '.join(missing)})"
        )
    assert token is not None  # guaranteed by the missing-settings check above
    url = str(settings.reportportal_url).rstrip("/")
    project = str(settings.reportportal_project)
    try:
        await _integration_test_get_json(
            f"{url}/api/v1/project/{project}",
            headers={"Authorization": f"Bearer {token.get_secret_value()}"},
            verify=settings.reportportal_verify_ssl,
        )
    except _IntegrationTestError as exc:
        return _test_result(False, f"Report Portal connection failed: {exc}")
    return _test_result(
        True, f"Report Portal project '{project}' is visible", project=project
    )


async def _test_datadog_connection(settings: Settings) -> dict[str, Any]:
    """Credential validation against the effective Datadog settings.

    Only the API key is validated against Datadog, with the documented
    ``GET /api/v1/validate`` (a 200 with ``{"valid": true}``). There is no
    documented side-effect-free probe for the event-write permission the
    v2 event intake needs from the application key — a dashboard or events
    read would test a different permission and misreport keys in both
    directions. The application key is therefore only checked for presence
    and shape by the shared credential validator, and the result message
    says so; Datadog validates its write permission when the first event is
    published. Missing or wrong-shaped values fail fast through the shared
    validator, so the test button and the exporter report the same thing.
    Neither key is ever logged or echoed into the result.
    """
    api_key = settings.datadog_api_key
    app_key = settings.datadog_app_key
    missing = [
        name
        for name, value in (
            ("datadog_api_key", api_key and api_key.get_secret_value()),
            ("datadog_app_key", app_key and app_key.get_secret_value()),
            ("datadog_site", settings.datadog_site),
        )
        if not value
    ]
    if missing:
        return _test_result(
            False, f"Datadog is not configured (missing: {', '.join(missing)})"
        )
    assert api_key is not None  # guaranteed by the missing-settings check above
    assert app_key is not None  # ditto
    try:
        site = validate_datadog_credentials(
            api_key=api_key.get_secret_value(),
            app_key=app_key.get_secret_value(),
            site=settings.datadog_site,
        )
    except ValueError as exc:
        return _test_result(False, str(exc))
    headers = _auth_headers(api_key.get_secret_value(), app_key.get_secret_value())
    try:
        data = await _integration_test_get_json(
            f"https://api.{site}/api/v1/validate", headers=headers
        )
    except _IntegrationTestError as exc:
        message = str(exc)
        if "authentication failed" in message:
            message = "API key rejected (invalid or unauthorized)"
        return _test_result(False, f"Datadog connection failed: {message}")
    if not isinstance(data, dict) or data.get("valid") is not True:
        return _test_result(
            False, "Datadog connection failed: API key rejected (invalid key)"
        )
    return _test_result(
        True,
        f"Datadog API key is valid (site {site}); application key present — "
        "Datadog validates its event-write permission when the first event is"
        " published",
        site=site,
    )


async def _test_prow_connection(settings: Settings) -> dict[str, Any]:
    """Prow deck reachability plus GCS bucket listability check.

    The analysis path reads artifacts from the GCS bucket via public HTTP,
    so the bucket check is the authoritative one; the deck check is a
    lightweight reachability ping (any HTTP response below 500 counts).
    """
    if not settings.prow_url:
        return _test_result(False, "Prow URL is not configured")
    if not settings.gcs_bucket:
        return _test_result(False, "GCS bucket is not configured")
    prow_url = str(settings.prow_url).rstrip("/")
    try:
        deck_response = await _integration_test_request(f"{prow_url}/api/jobs")
    except _IntegrationTestError as exc:
        return _test_result(False, f"Prow unreachable: {exc}")
    deck_reachable = deck_response.status_code < 500
    try:
        # Same public-HTTP GCS mechanism the Prow source uses; maxResults=1
        # keeps it a visibility probe, not a listing.
        await _integration_test_get_json(
            f"https://storage.googleapis.com/storage/v1/b/{settings.gcs_bucket}/o",
            params={"maxResults": 1},
        )
    except _IntegrationTestError as exc:
        return _test_result(
            False,
            f"GCS bucket '{settings.gcs_bucket}' is not listable: {exc}",
            prow_http_status=deck_response.status_code,
        )
    message = f"GCS bucket '{settings.gcs_bucket}' is listable"
    if deck_reachable:
        message += f" and Prow is reachable (HTTP {deck_response.status_code})"
    else:
        message += (
            f"; Prow deck returned HTTP {deck_response.status_code} but the "
            "GCS artifact path (used for analysis) works"
        )
    return _test_result(True, message, prow_http_status=deck_response.status_code)


async def _test_jira_settings_connection(settings: Settings) -> dict[str, Any]:
    """Admin entry for Jira: the server's own settings, and the admin-only
    fingerprint + verified-method record."""
    return await _test_jira_connection(settings, admin=True)


async def _test_github_settings_connection(settings: Settings) -> dict[str, Any]:
    """Admin entry for GitHub: the server's own configured token."""
    token = settings.github_token.get_secret_value() if settings.github_token else ""
    return await _test_github_connection(token)


_INTEGRATION_TESTERS: dict[str, Callable[[Settings], Awaitable[dict[str, Any]]]] = {
    "jenkins": _test_jenkins_connection,
    "jira": _test_jira_settings_connection,
    "github": _test_github_settings_connection,
    "reportportal": _test_reportportal_connection,
    "datadog": _test_datadog_connection,
    "prow": _test_prow_connection,
}


async def _finish_integration_test(
    key: str, username: str, probe: Awaitable[dict[str, Any]]
) -> JSONResponse:
    """Run one connection probe under the shared contract.

    Always returns HTTP 200 with ``{ok, message, details?}`` — a failed
    connection is a test result, not a transport error — and logs one line
    naming the integration, the outcome and the caller. A token value is
    never part of the result or that line.
    """
    try:
        # Overall deadline: testers may make several sequential requests
        # (Prow deck + GCS, Jira cloud-ID resolution), each with its own
        # timeout — one click must never consume several timeout periods.
        result = await asyncio.wait_for(probe, timeout=_INTEGRATION_TEST_TIMEOUT)
    except TimeoutError:
        result = _test_result(
            False,
            f"Connection test timed out after {_INTEGRATION_TEST_TIMEOUT:.0f} seconds",
        )
    except Exception as exc:  # noqa: BLE001 - a broken integration must never 500
        message = redact_urls_in_text(
            f"Connection test failed unexpectedly: {type(exc).__name__}: {exc}"
        )
        logger.warning(
            "Integration connection test crashed for %s: %s: %s",
            key,
            type(exc).__name__,
            message,
        )
        result = _test_result(False, message)
    logger.info(
        "Integration connection test: integration=%s ok=%s by=%s",
        key,
        result["ok"],
        username,
    )
    return JSONResponse(content=result)


@app.post(
    "/api/admin/settings/test/{integration}", operation_id="testIntegrationConnection"
)
async def test_integration_connection(
    request: Request, integration: str
) -> JSONResponse:
    """Test connectivity and credentials for an external integration.

    Always returns HTTP 200 with ``{ok, message, details?}`` — a failed
    connection is a test result, not a transport error. Tests run against
    the current effective settings (DB overrides applied).
    """
    _require_admin(request)
    key = integration.lower().strip()
    tester = _INTEGRATION_TESTERS.get(key)
    if tester is None:
        raise HTTPException(
            status_code=400, detail=f"Unknown integration: {integration}"
        )
    return await _finish_integration_test(
        key, auth_principal.get_principal(request).username, tester(get_settings())
    )


#: Integrations a caller may test against their OWN saved credential row.
#: Restricted on purpose: the other testers probe server-side transports
#: (Jenkins, Prow, Datadog…) that a user's row says nothing about.
_USER_TOKEN_TEST_INTEGRATIONS: tuple[str, ...] = ("github", "jira")


async def _rejected_jira_sa_token() -> dict[str, Any]:
    """A test result for an unrecognized saved service-account token."""
    return _test_result(False, _JIRA_SA_TOKEN_UNRECOGNIZED)


async def _no_saved_credential(username: str, kind: str) -> dict[str, Any]:
    """A test result for a caller with no saved *kind* credential.

    The same actionable wording every other tracker path uses (#519/#500),
    so the bootstrap ``admin`` — which has no ``users`` row to save one in —
    reads where to go instead of a dead end.
    """
    return _test_result(False, await _require_user_tracker_credential(username, kind))


@app.post("/api/user/tokens/test/{integration}", operation_id="testUserTokenConnection")
async def test_user_token_connection(
    request: Request, integration: str
) -> JSONResponse:
    """Test the tracker credential saved in the caller's own account.

    Mirrors ``/api/admin/settings/test/{integration}``: always HTTP 200 with
    ``{ok, message, details?}``, the same deadline and the same redaction, so
    the UI renders one banner. The credential is read from storage only —
    never the request body — so the answer describes what is SAVED, and the
    username comes from the session, so a caller can only test their own row.
    """
    _require_reviewer(request)
    _check_allow_list(request)
    key = integration.lower().strip()
    if key not in _USER_TOKEN_TEST_INTEGRATIONS:
        raise HTTPException(
            status_code=400, detail=f"Unknown integration: {integration}"
        )
    username = auth_principal.get_principal(request).username
    tokens = await storage.get_user_tokens(username)
    if key == "github":
        token = (tokens.get("github_token") or "").strip()
        probe = (
            _test_github_connection(token)
            if token
            else _no_saved_credential(username, "GitHub")
        )
    else:
        jira_token = (tokens.get("jira_token") or "").strip()
        sa_token = (tokens.get("jira_sa_token") or "").strip()
        if not (jira_token or sa_token):
            probe = _no_saved_credential(username, "Jira")
        elif _unusable_jira_sa_token(jira_token, sa_token):
            # Same rule the tracker actions apply, for the same reason: an
            # unrecognized service-account value must be reported, never
            # silently dropped — dropped, the probe runs as the SERVER's
            # Jira identity and reports a success the caller cannot reproduce.
            probe = _rejected_jira_sa_token()
        else:
            # The server's URLs, cloud ID, client ID and TLS flags are the
            # non-secrets a real tracker action pairs with this saved
            # credential — testing anything else would test a connection the
            # caller's tokens never take. Only the credential comes from the
            # row, and the admin-only fingerprint/record stays off.
            probe = _test_jira_connection(
                _build_effective_jira_settings(
                    get_settings(),
                    jira_token,
                    tokens.get("jira_email") or "",
                    "",
                    sa_token,
                )
            )
    return await _finish_integration_test(key, username, probe)


# -- Job Metadata Endpoints ---------------------------------------------------


@app.get(
    "/api/filters/facets",
    operation_id="getFilterFacets",
    response_model=FilterFacetsResponse,
)
async def get_filter_facets() -> dict[str, Any]:
    """Return admin-defined tag facets with per-option match counts and missing tags."""
    facets = await storage.get_filter_facets_with_counts()
    return {"facets": facets}


@app.get("/api/jobs/metadata", operation_id="listJobsMetadata")
async def list_jobs_metadata(
    team: Annotated[list[str] | None, Query()] = None,
    tier: Annotated[list[str] | None, Query()] = None,
    version: Annotated[list[str] | None, Query()] = None,
    label: Annotated[list[str] | None, Query()] = None,
) -> list[dict[str, Any]]:
    """List all job metadata, optionally filtered by team, tier, version, or labels."""
    try:
        team_list = list(job_filters.parse_filter_list(team, split_csv=False))
        tier_list = list(job_filters.parse_filter_list(tier, split_csv=False))
        version_list = list(job_filters.parse_filter_list(version, split_csv=False))
        label_list = list(job_filters.parse_filter_list(label, split_csv=False))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.debug(
        "GET /api/jobs/metadata: team=%r, tier=%r, version=%r, label=%r",
        team_list,
        tier_list,
        version_list,
        label_list,
    )
    return await storage.list_jobs_with_metadata(
        team=team_list,
        tier=tier_list,
        version=version_list,
        labels=label_list or None,
    )


@app.get("/api/jobs/{job_name:path}/metadata", operation_id="getJobMetadataEndpoint")
async def get_job_metadata_endpoint(job_name: str) -> dict[str, Any]:
    """Get metadata for a specific job."""
    logger.debug(f"GET /api/jobs/{job_name}/metadata")
    result = await storage.get_job_metadata(job_name)
    if not result:
        raise HTTPException(status_code=404, detail=f"No metadata for job '{job_name}'")
    return result


@app.put("/api/jobs/{job_name:path}/metadata", operation_id="setJobMetadataEndpoint")
async def set_job_metadata_endpoint(
    request: Request,
    job_name: str,
    body: JobMetadataInput,
) -> dict[str, Any]:
    """Set or update metadata for a job."""
    _require_admin(request)
    logger.debug(f"PUT /api/jobs/{job_name}/metadata")
    message = f"Admin '{auth_principal.get_principal(request).username}' set metadata for job '{job_name}'"
    try:
        current = await storage.get_job_metadata(job_name) or {}
        saved = await storage.set_job_metadata(
            job_name,
            team=body.team if "team" in body.model_fields_set else current.get("team"),
            tier=body.tier if "tier" in body.model_fields_set else current.get("tier"),
            version=body.version
            if "version" in body.model_fields_set
            else current.get("version"),
            labels=body.labels
            if "labels" in body.model_fields_set
            else current.get("labels", []),
        )
    except Exception:
        # A storage failure still leaves the one row the contract promises;
        # the client keeps getting the same 500 from the re-raised error.
        await _record_failed_attempt(
            action="job.metadata_set",
            request=request,
            message=message,
            target_type="job",
            target_id=job_name,
        )
        raise
    await record_audit(
        action="job.metadata_set",
        actor=auth_principal.get_principal(request).username,
        message=message,
        target_type="job",
        target_id=job_name,
        # Which fields this write touched: a replace and a single-field edit
        # must be distinguishable afterwards.
        details={"keys": sorted(body.model_fields_set)},
        request=request,
    )
    return saved


@app.delete(
    "/api/jobs/{job_name:path}/metadata", operation_id="deleteJobMetadataEndpoint"
)
async def delete_job_metadata_endpoint(
    request: Request, job_name: str
) -> dict[str, Any]:
    """Delete metadata for a job."""
    _require_admin(request)
    logger.debug(f"DELETE /api/jobs/{job_name}/metadata")
    message = f"Admin '{auth_principal.get_principal(request).username}' deleted the metadata of job '{job_name}'"
    try:
        # Read before deleting: the point of a delete row is what was lost.
        current = await storage.get_job_metadata(job_name) or {}
        cleared = {
            key: value
            for key, value in current.items()
            if key != "job_name" and value not in (None, "", [])
        }
        deleted = await storage.delete_job_metadata(job_name)
        if not deleted:
            raise HTTPException(
                status_code=404, detail=f"No metadata for job '{job_name}'"
            )
    except HTTPException as exc:
        await _record_refused_attempt(
            action="job.metadata_delete",
            request=request,
            message=message,
            target_type="job",
            target_id=job_name,
            exc=exc,
        )
        raise
    await record_audit(
        action="job.metadata_delete",
        actor=auth_principal.get_principal(request).username,
        message=message,
        target_type="job",
        target_id=job_name,
        # Deliberately ``{"cleared": {}}`` when the stored row held nothing:
        # the row still says a delete happened and that nothing was lost.
        details={"cleared": cleared},
        request=request,
    )
    return {"status": "deleted", "job_name": job_name}


@app.put("/api/jobs/metadata/bulk", operation_id="bulkSetJobMetadata")
async def bulk_set_job_metadata(
    request: Request,
    body: BulkJobMetadataRequest,
) -> dict[str, Any]:
    """Bulk import job metadata.

    Unlike PUT /api/jobs/{job_name}/metadata which preserves omitted fields,
    bulk import performs a full replace — omitted optional fields are set to
    their defaults (None/empty list).
    """
    _require_admin(request)
    logger.debug(f"PUT /api/jobs/metadata/bulk: {len(body.items)} items")
    message = (
        f"Admin '{auth_principal.get_principal(request).username}' bulk-imported metadata for"
        f" {len(body.items)} job(s)"
    )
    try:
        items = [item.model_dump() for item in body.items]
        saved = await storage.bulk_set_metadata(items)
    except ValueError as exc:
        refusal = _refusal_exception(exc, status_code=422)
        await _record_refused_attempt(
            action="job.metadata_set",
            request=request,
            message=message,
            target_type="metadata",
            exc=refusal,
            details={"bulk": True, "count": len(body.items)},
        )
        raise refusal from None
    await record_audit(
        action="job.metadata_set",
        actor=auth_principal.get_principal(request).username,
        message=message,
        target_type="metadata",
        details={
            "bulk": True,
            "count": saved["updated"],
            # ``job_name`` is the identity, not a field the import set.
            "keys": sorted(
                {field for item in body.items for field in item.model_fields_set}
                - {"job_name"}
            ),
        },
        request=request,
    )
    return saved


@app.get("/api/jobs/metadata/rules", operation_id="listMetadataRules")
async def list_metadata_rules() -> dict[str, Any]:
    """List configured metadata rules for auto-assignment."""
    logger.debug("GET /api/jobs/metadata/rules")
    settings = get_settings()
    rules = settings.metadata_rules
    return {
        "rules_file": (
            Path(settings.metadata_rules_file).name
            if settings.metadata_rules_file
            else None
        ),
        "rules": rules,
    }


@app.post("/api/jobs/metadata/rules/preview", operation_id="previewMetadataRules")
async def preview_metadata_rules(body: dict[str, Any]) -> dict[str, Any]:
    """Preview what metadata would be assigned to a job name by rules.

    Request body: {"job_name": "..."}
    """
    logger.debug("POST /api/jobs/metadata/rules/preview")
    job_name = body.get("job_name", "")
    if not isinstance(job_name, str) or not job_name.strip():
        raise HTTPException(status_code=422, detail="job_name is required")
    job_name = job_name.strip()

    settings = get_settings()
    rules = settings.metadata_rules
    matched = match_job_metadata(job_name, rules)
    return {
        "job_name": job_name,
        "matched": matched is not None,
        "metadata": matched,
    }


def _make_job_filters_dep(*, split_csv: bool) -> Any:
    """Build a FastAPI Depends wrapper around ``job_filters.parse_job_filters_query``.

    Dashboard passes ``split_csv=False`` so literal commas in repeated metadata
    and label values are preserved intact; Reports passes ``split_csv=True`` for
    backwards-compatible CSV query strings while also accepting repeatable params.
    DB-free on purpose: FastAPI resolves this before route guards run.
    """

    def _parse(
        team: Annotated[list[str] | None, Query(description="Filter by team")] = None,
        tier: Annotated[list[str] | None, Query(description="Filter by tier")] = None,
        version: Annotated[
            list[str] | None, Query(description="Filter by version")
        ] = None,
        label: Annotated[
            list[str] | None,
            Query(description="Include jobs with labels"),
        ] = None,
        exclude_label: Annotated[
            list[str] | None,
            Query(description="Exclude jobs with labels"),
        ] = None,
        search: Annotated[str, Query(description="Search job name or ID")] = "",
        status: Annotated[
            list[str] | None, Query(description="Filter by status")
        ] = None,
        date_from: Annotated[str | None, Query(description="Start date (ISO)")] = None,
        date_to: Annotated[str | None, Query(description="End date (ISO)")] = None,
        review_status: Annotated[
            str,
            Query(
                description=(
                    "Filter: all, reviewed (at least 1 saved review record), "
                    "not_reviewed (at least 1 failure and 0 reviewed failures; "
                    "excludes zero-failure runs), partially_reviewed (at least 1 "
                    "failure with some, but not all, failures reviewed), "
                    "has_unreviewed (at least 1 failure with unreviewed failures "
                    "remaining; combines not_reviewed and partially_reviewed), "
                    "fully_reviewed (at least 1 failure with all failures reviewed) "
                    "(empty = all)"
                )
            ),
        ] = "",
        analysis_state: Annotated[
            str, Query(description="Filter: submitted, analyzed (empty = all)")
        ] = "",
        test_result: Annotated[
            str,
            Query(
                description=(
                    "Filter: all, has_failures, passed (completed only), "
                    "no_failures (completed only) (empty = all)"
                )
            ),
        ] = "",
        submitted_by: Annotated[
            list[str] | None,
            Query(description="Filter by submitter (repeatable, substring match)"),
        ] = None,
        test_name: Annotated[
            str,
            Query(
                max_length=job_filters.MAX_TEST_NAME_LENGTH,
                description="Keep only jobs with a failing test whose name matches this text.",
            ),
        ] = "",
        test_name_mode: Annotated[
            str,
            Query(description="One of: " + ", ".join(job_filters.TEST_NAME_MODES)),
        ] = job_filters.DEFAULT_TEST_NAME_MODE,
        # Legacy read aliases — accepted on both dashboard and reports for backwards compatibility.
        legacy_from: Annotated[str, Query(alias="from", include_in_schema=False)] = "",
        legacy_to: Annotated[str, Query(alias="to", include_in_schema=False)] = "",
        legacy_tags: Annotated[
            list[str] | None, Query(alias="tags", include_in_schema=False)
        ] = None,
        legacy_exclude_tags: Annotated[
            list[str] | None, Query(alias="exclude_tags", include_in_schema=False)
        ] = None,
    ) -> job_filters.JobFilters:
        try:
            return job_filters.parse_job_filters_query(
                team=team,
                tier=tier,
                version=version,
                label=label,
                exclude_label=exclude_label,
                tags=legacy_tags,
                exclude_tags=legacy_exclude_tags,
                search=search,
                status=status,
                date_from=date_from,
                date_to=date_to,
                legacy_from=legacy_from,
                legacy_to=legacy_to,
                review_status=review_status,
                analysis_state=analysis_state,
                test_result=test_result,
                submitted_by=submitted_by,
                test_name=test_name,
                test_name_mode=test_name_mode,
                split_csv=split_csv,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return Depends(_parse)


# Module-level singletons matching the house Depends pattern (see _SETTINGS_DEP).
_DASHBOARD_FILTERS_DEP = _make_job_filters_dep(split_csv=False)
_REPORTS_FILTERS_DEP = _make_job_filters_dep(split_csv=True)


def _log_job_filters(endpoint: str, filters: job_filters.JobFilters) -> None:
    """Log parsed canonical job filters at DEBUG level."""
    logger.debug(
        "%s: team=%r, tier=%r, version=%r, labels=%r, exclude_labels=%r,"
        " search=%r, status=%r, date_from=%r, date_to=%r, review_status=%r,"
        " analysis_state=%r, test_result=%r, submitted_by=%r, test_name=%r, test_name_mode=%r",
        endpoint,
        filters.team,
        filters.tier,
        filters.version,
        filters.labels,
        filters.exclude_labels,
        filters.search,
        filters.status,
        filters.date_from,
        filters.date_to,
        filters.review_status,
        filters.analysis_state,
        filters.test_result,
        sorted(filters.submitters),
        filters.test_name,
        filters.test_name_mode,
    )


@app.get("/api/dashboard/filtered", operation_id="apiDashboardFiltered")
async def api_dashboard_filtered(
    filters: job_filters.JobFilters = _DASHBOARD_FILTERS_DEP,
    limit: int = Query(default=500, ge=0, description="Max results (0 = no limit)"),
    offset: int = Query(default=0, ge=0, description="Rows to skip"),
) -> dict[str, Any]:
    """Return dashboard job list filtered by metadata and job dimensions.

    Filters are compiled directly into SQL via ``rootcoz.job_filters`` before
    LIMIT, so older jobs are reachable when filters match them. Returns
    ``{jobs, total}`` for pagination.
    """
    _log_job_filters("GET /api/dashboard/filtered", filters)
    try:
        result = await list_results_for_dashboard_filtered(
            filters=filters,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    jobs = result["jobs"]

    metadata_by_name = await storage.get_job_metadata_bulk(
        [job.get("job_name", "") for job in jobs]
    )
    for job in jobs:
        jn = job.get("job_name", "")
        job["metadata"] = metadata_by_name.get(jn, None)

    return {"jobs": jobs, "total": result["total"]}


@app.get("/api/dashboard/submitters", operation_id="listDashboardSubmitters")
async def list_dashboard_submitters() -> dict[str, list[str]]:
    """Return the submitted_by values shown on the dashboard (viewer+).

    Viewers already receive ``submitted_by`` on every dashboard row, so this
    aggregate discloses no new identity.
    """
    logger.debug("GET /api/dashboard/submitters")
    return {"submitters": await storage.list_dashboard_submitters()}


@app.get("/api/dashboard/test-names", operation_id="listDashboardTestNames")
async def list_dashboard_test_names(
    q: str = Query(default="", max_length=200, description="Name fragment"),
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, list[dict[str, Any]]]:
    """Return the top failing test names matching *q*, with failure counts.

    Viewer+, like ``/api/dashboard/submitters``: a name is already visible on
    every dashboard row that carries failures. The name space is 3,299 distinct
    failing names on the measured dataset, so this never returns more than
    *limit* rows — no request ships the whole list. Empty *q* returns the most
    frequent names.
    """
    logger.debug("GET /api/dashboard/test-names: q=%r limit=%r", q, limit)
    return {"test_names": await storage.list_failed_test_names(q, limit)}


# --- Reports endpoints ---


@app.get("/api/reports/totals", operation_id="reportsTotals")
async def reports_totals(
    request: Request,
    filters: job_filters.JobFilters = _REPORTS_FILTERS_DEP,
    limit: int = Query(default=0, ge=0, le=1000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Aggregate totals: total jobs, failures, reviewed, with per-job detail list.

    Requires admin or can_view_reports.
    """
    _require_can_view_reports(request)
    _log_job_filters("GET /api/reports/totals", filters)
    return await storage.get_report_totals(
        filters=filters,
        limit=limit,
        offset=offset,
    )


@app.get(
    "/api/reports/classification-overrides",
    operation_id="reportsClassificationOverrides",
)
async def reports_classification_overrides(
    request: Request,
    filters: job_filters.JobFilters = _REPORTS_FILTERS_DEP,
    limit: int = Query(default=0, ge=0, le=1000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Classification overrides grouped by from→to transition.

    Requires admin or can_view_reports.
    """
    _require_can_view_reports(request)
    _log_job_filters("GET /api/reports/classification-overrides", filters)
    return await storage.get_report_classification_overrides(
        filters=filters,
        limit=limit,
        offset=offset,
    )


@app.get("/api/reports/issues-created", operation_id="reportsIssuesCreated")
async def reports_issues_created(
    request: Request,
    filters: job_filters.JobFilters = _REPORTS_FILTERS_DEP,
    limit: int = Query(default=0, ge=0, le=1000),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """GitHub/Jira issues created from analysis results.

    Requires admin or can_view_reports.
    """
    _require_can_view_reports(request)
    _log_job_filters("GET /api/reports/issues-created", filters)
    return await storage.get_report_issues_created(
        filters=filters,
        limit=limit,
        offset=offset,
    )


# --- Notification endpoints ---


@app.get("/api/notifications/vapid-public-key", operation_id="getVapidPublicKey")
async def get_vapid_public_key() -> dict[str, Any]:
    """Return the VAPID public key for frontend push subscription."""
    settings = get_settings()
    if not settings.web_push_enabled:
        raise HTTPException(
            status_code=404, detail="Web Push notifications not configured"
        )
    vapid_cfg = get_vapid_config()
    if not vapid_cfg or "public_key" not in vapid_cfg:
        raise HTTPException(status_code=503, detail="VAPID keys unavailable")
    return {"vapid_public_key": vapid_cfg["public_key"]}


@app.post("/api/notifications/subscribe", operation_id="subscribeNotifications")
async def subscribe_notifications(
    body: PushSubscriptionRequest, request: Request
) -> dict[str, Any]:
    """Register a push subscription for the current user."""
    settings = get_settings()
    if not settings.web_push_enabled:
        raise HTTPException(
            status_code=404, detail="Web Push notifications not configured"
        )
    username = auth_principal.get_principal(request).username
    if not username:
        raise HTTPException(status_code=401, detail="Username required")
    _check_allow_list(request)
    await storage.save_push_subscription(
        username=username,
        endpoint=body.endpoint,
        p256dh_key=body.p256dh_key,
        auth_key=body.auth_key,
    )
    return {"status": "subscribed"}


@app.post("/api/notifications/unsubscribe", operation_id="unsubscribeNotifications")
async def unsubscribe_notifications(
    body: UnsubscribeRequest, request: Request
) -> dict[str, Any]:
    """Remove a push subscription."""
    settings = get_settings()
    if not settings.web_push_enabled:
        raise HTTPException(
            status_code=404, detail="Web Push notifications not configured"
        )
    username = auth_principal.get_principal(request).username
    if not username:
        raise HTTPException(status_code=401, detail="Username required")
    _check_allow_list(request)
    deleted = await storage.delete_push_subscription(body.endpoint, username)
    if not deleted:
        raise HTTPException(status_code=404, detail="Subscription not found")
    return {"status": "unsubscribed"}


@app.get("/api/users/mentions", operation_id="getUserMentions")
async def get_user_mentions(request: Request) -> dict[str, Any]:
    """Get comments that mention the current user."""
    username = auth_principal.get_principal(request).username
    if not username:
        raise HTTPException(status_code=401, detail="Username required")
    _check_allow_list(request)
    try:
        offset = max(0, int(request.query_params.get("offset", "0")))
        limit = min(200, max(1, int(request.query_params.get("limit", "50"))))
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="offset and limit must be integers"
        ) from exc
    unread_only = request.query_params.get("unread_only", "false").lower() in (
        "true",
        "1",
        "yes",
    )
    result = await storage.get_mentions_for_user(
        username=username, offset=offset, limit=limit, unread_only=unread_only
    )
    return {
        "mentions": result["mentions"],
        "total": result["total"],
        "unread_count": result["unread_count"],
    }


@app.post("/api/users/mentions/read-all", operation_id="markAllMentionsReadEndpoint")
async def mark_all_mentions_read_endpoint(request: Request) -> dict[str, Any]:
    """Mark ALL mentions as read for the current user."""
    username = auth_principal.get_principal(request).username
    if not username:
        raise HTTPException(status_code=401, detail="Username required")
    _check_allow_list(request)
    count = await storage.mark_all_mentions_read(username)
    notify_mentions_changed(username)
    return {"marked_read": count}


@app.post("/api/users/mentions/read", operation_id="markMentionsAsRead")
async def mark_mentions_as_read(request: Request) -> dict[str, Any]:
    """Mark specific mentions as read."""
    username = auth_principal.get_principal(request).username
    if not username:
        raise HTTPException(status_code=401, detail="Username required")
    _check_allow_list(request)
    body = await _read_json_object(request)
    comment_ids = body.get("comment_ids", [])
    if (
        not isinstance(comment_ids, list)
        or not comment_ids
        or not all(
            isinstance(cid, int) and not isinstance(cid, bool) for cid in comment_ids
        )
    ):
        raise HTTPException(
            status_code=400,
            detail="comment_ids must be a non-empty list of integers",
        )
    await storage.mark_mentions_read(username, comment_ids)
    notify_mentions_changed(username)
    return {"ok": True}


@app.get("/api/users/mentions/unread-count", operation_id="getUnreadMentionsCount")
async def get_unread_mentions_count(request: Request) -> dict[str, Any]:
    """Get count of unread mentions for navbar badge."""
    username = auth_principal.get_principal(request).username
    if not username:
        raise HTTPException(status_code=401, detail="Username required")
    _check_allow_list(request)
    count = await storage.get_unread_mention_count(username)
    return {"count": count}


@app.get("/api/users/mentionable", operation_id="getMentionableUsers")
async def get_mentionable_users(request: Request) -> dict[str, Any]:
    """Return list of usernames that can be mentioned in comments."""
    username = auth_principal.get_principal(request).username
    if not username:
        raise HTTPException(status_code=401, detail="Username required")
    _check_allow_list(request)
    users = await storage.list_users()
    return {"usernames": [u["username"] for u in users]}


@app.post(
    "/api/analyze-comment-intent",
    response_model=AnalyzeCommentResponse,
    operation_id="analyzeCommentIntent",
)
async def analyze_comment_intent(
    request: Request, body: AnalyzeCommentRequest
) -> AnalyzeCommentResponse:
    """Analyze a comment to determine if it implies a failure has been reviewed/resolved."""
    _check_allow_list(request)
    _require_reviewer(request)

    ai_provider = body.ai_provider or get_settings().ai_provider
    ai_model = body.ai_model or get_settings().ai_model
    # Fall back to the job's stored AI config as an atomic pair
    # Only use stored config when request doesn't set either field
    if not ai_provider and not ai_model and body.job_id:
        stored = await storage.get_result(body.job_id)
        if stored and stored.get("result"):
            params = stored["result"].get("request_params", {})
            ai_provider = params.get("ai_provider", "")
            ai_model = params.get("ai_model", "")
    ai_provider, ai_model = _resolve_ai_config_values(
        ai_provider, ai_model, request=request
    )
    token = ai_username.set(auth_principal.get_principal(request).username)
    try:
        ai_provider, ai_model = await _validate_catalog_pair(ai_provider, ai_model)
    finally:
        ai_username.reset(token)

    prompt = """You are analyzing a comment left on a test failure report.
Does this comment imply the failure has been reviewed or resolved?

Examples that SUGGEST reviewed/resolved:
- Bug filed with a link (e.g., "Filed JIRA-123 for this")
- Root cause identified (e.g., "This is caused by the config change in PR #456")
- Known issue noted (e.g., "Known flaky test, tracked in BUG-789")
- Fix merged (e.g., "Fixed in commit abc123")

Examples that DO NOT suggest reviewed/resolved:
- Asking for more info (e.g., "Can someone check the logs?")
- Sharing logs for context (e.g., "Here's the full stack trace: ...")
- Linking docs (e.g., "See the troubleshooting guide: ...")
- General discussion (e.g., "This started happening after the last deploy")

Comment:
"""
    prompt += body.comment
    prompt += """

Respond with ONLY a JSON object:
{"suggests_reviewed": true/false, "reason": "brief explanation"}"""

    logger.info(
        "AI call: provider=%s, model=%s, call_type=comment_intent",
        ai_provider,
        ai_model,
    )
    token = ai_username.set(auth_principal.get_principal(request).username)
    try:
        result = await call_ai_once(
            prompt,
            ai_provider=ai_provider,
            ai_model=ai_model,
            ai_call_timeout=None,
            tools=[],
            # An error-bearing turn is usable only when it already is the JSON
            # object this endpoint parses.
            accept_turn=lambda text: extract_json_dict(text) is not None,
        )
    finally:
        ai_username.reset(token)

    await result.record_usage(
        request_id="comment-intent",
        call_type="comment_intent",
        prompt_chars=len(prompt),
        ai_provider=ai_provider,
        ai_model=ai_model,
    )

    if not result.success:
        logger.debug(
            "AI call failed for comment intent analysis: %s",
            single_line_diagnostic(format_ai_diagnostic(result)),
        )
        return AnalyzeCommentResponse(suggests_reviewed=False)

    parsed = extract_json_dict(result.text)
    if parsed is not None:
        return AnalyzeCommentResponse(
            suggests_reviewed=bool(parsed.get("suggests_reviewed", False)),
            reason=str(parsed.get("reason", "")),
        )

    logger.debug(
        "Failed to parse AI response for comment intent (text_length=%d)",
        len(result.text),
    )
    return AnalyzeCommentResponse(suggests_reviewed=False)


@app.post(
    "/api/feedback/preview",
    status_code=200,
    response_model=FeedbackPreviewResponse,
    operation_id="previewFeedback",
)
async def preview_feedback(
    request: Request, body: FeedbackRequest
) -> FeedbackPreviewResponse:
    """Preview user feedback as a formatted GitHub issue.

    Accepts bug reports or feature requests, uses AI to format them
    into well-structured GitHub issues, scrubs sensitive data from
    attached logs, and returns the preview without creating the issue.
    """
    _check_allow_list(request)
    settings = get_settings()
    if not settings.feedback_enabled:
        raise HTTPException(
            status_code=503, detail="Feedback submission is disabled on this server"
        )
    ai_provider, ai_model = _resolve_ai_config_values(
        body.ai_provider, body.ai_model, request=request
    )
    token = ai_username.set(auth_principal.get_principal(request).username)
    try:
        ai_provider, ai_model = await _validate_catalog_pair(ai_provider, ai_model)
        try:
            return await generate_feedback_preview(
                body, settings, ai_provider=ai_provider, ai_model=ai_model
            )
        except Exception as exc:  # non-fatal feedback preview
            logger.exception("Failed to generate feedback preview")
            raise HTTPException(
                status_code=500,
                detail="Failed to generate feedback preview",
            ) from exc
    finally:
        ai_username.reset(token)


def _upstream_error_message(response: httpx.Response) -> str:
    """Jira's own error text, parsed defensively.

    Only Jira's ``message`` and ``errorMessages`` are read and the result is
    capped at ``UPSTREAM_ERROR_MESSAGE_LIMIT``: the raw response text is never
    logged (it can echo the request) and neither is the request itself, so no
    token can reach the log. Control characters are stripped too, so a newline
    in the tracker's own text cannot start a forged record inside the WARNING
    line that carries it.
    """
    try:
        payload = response.json()
    except ValueError:  # an HTML outage page or an empty body
        return ""
    if not isinstance(payload, dict):
        return ""
    parts: list[str] = []
    message = payload.get("message")
    if isinstance(message, str) and message.strip():
        parts.append(message.strip())
    error_messages = payload.get("errorMessages")
    if isinstance(error_messages, list):
        parts.extend(
            item.strip()
            for item in error_messages
            if isinstance(item, str) and item.strip()
        )
    return _sanitize_control_chars(" ".join(parts))[:UPSTREAM_ERROR_MESSAGE_LIMIT]


def _upstream_status(exc: BaseException) -> int | None:
    """The upstream status behind a failure or a refusal, when there was one.

    ``_map_create_refusal`` raises the client-facing ``HTTPException`` with the
    tracker/transport error as its cause, so a refusal's audit row can still
    name the upstream number without the mapping having to carry it. Every
    status is returned, 401/403/429 included: GitHub answers 403 both for a
    token without repository access and for a rate limit, so the number itself
    is what tells an administrator reading the trail which one it was.
    """
    cause = exc.__cause__ if isinstance(exc, HTTPException) else exc
    if not isinstance(cause, httpx.HTTPStatusError):
        return None
    return cause.response.status_code


def _github_issue_refusal(
    exc: Exception, *, subject: str = "feedback", repo: str = ""
) -> HTTPException:
    """The refusal a failed GitHub issue creation answers with.

    ``subject`` names what the user submitted (the feedback form or a report's
    bug report) so the same wording is not claimed for both. ``repo`` is the
    ``owner/name`` the call actually used, or ``""`` when it used the
    deployment's ``TESTS_REPO_URL`` — which is what a 404 names, so the user is
    pointed at the repository that failed and not at an unrelated setting.

    401 means the token is bad; 403 means it is valid but either lacks the repo
    scope or is rate limited. A classic PAT authenticates fine without `repo`,
    so identity checks cannot tell these apart. Reporting both as "invalid or
    expired" made a scope problem look like a lost key. Neither is a gateway
    failure: 502 stays reserved for an unreachable or failing GitHub API.

    Rate limiting is classified up front, before any status branch, so a new
    rate-limit status cannot fall through to the generic 502. GitHub uses 403
    for the primary limit and 429 for the secondary limit; 429 is
    definitionally a rate limit, while 403 needs header/body evidence.

    The upstream status and GitHub's message are logged so a 5xx outage, a
    token that lost repository access and a timeout are told apart afterwards.
    The client only ever sees one of the fixed details below: no response body,
    no repository internals, nothing that changes between two outages.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        logger.warning(
            "GitHub refused the issue creation: %s",
            format_github_response_diagnostic(response),
        )
        if is_github_rate_limited(response):
            # A new token cannot fix a spent quota, so never point at the token.
            return HTTPException(
                status_code=429,
                detail="GitHub API rate limit reached. Try again later.",
            )
        if response.status_code == 401:
            return HTTPException(
                status_code=403,
                detail="GitHub token is invalid or expired. "
                "Generate a new token in Profile Settings.",
            )
        if response.status_code == 403:
            # Reaching here means no rate-limit signal, so it is a real scope
            # failure and the token is the thing to fix.
            return HTTPException(
                status_code=403,
                detail="GitHub token is missing the 'repo' scope. "
                "Regenerate it in Profile Settings with repo access.",
            )
        if response.status_code == 404:
            # GitHub answers 404 instead of 403 for a repository the token
            # cannot see, so this is a credential problem, not an outage. The
            # feedback form only offers repositories the user's own token
            # already sees, but a report's issue goes to the deployment's
            # TESTS_REPO_URL, so a mistyped or deleted repository lands here
            # too — that one is not the user's token to fix.
            if subject == "feedback":
                return HTTPException(
                    status_code=403,
                    detail=f"GitHub token cannot access the {subject} repository. "
                    "Regenerate it in Profile Settings with access to that repository.",
                )
            # The repository that actually failed: chat files into a run's repo
            # or one the caller named, and only an unnamed deployment default is
            # TESTS_REPO_URL.
            unseen = (
                f"GitHub cannot see the repository {repo}"
                if repo
                else "GitHub cannot see the repository in TESTS_REPO_URL"
            )
            return HTTPException(
                status_code=403,
                detail=f"{unseen}, so your {subject} was not filed. Check that "
                "the repository exists and that your token can access it in "
                "Profile Settings.",
            )
        if response.status_code >= 500:
            return HTTPException(
                status_code=502,
                detail=f"GitHub is unavailable right now, so your {subject} was "
                "not filed. Try again in a few minutes.",
            )
        return HTTPException(
            status_code=502, detail=f"GitHub API error: {response.status_code}"
        )
    if isinstance(exc, httpx.TimeoutException):
        # A timeout is not a failed send: GitHub may have filed the issue and
        # lost the answer, so a blind retry can file the same bug twice.
        logger.warning(
            "GitHub timed out during the issue creation: %s: %s",
            type(exc).__name__,
            exc,
        )
        return HTTPException(
            status_code=502,
            detail=(
                "GitHub did not answer before the request timed out: the "
                f"request may have been sent and your {subject} may already "
                "be filed. Check the repository before retrying — filing it "
                "again could create a duplicate."
            ),
        )
    if isinstance(exc, httpx.RequestError):
        logger.warning(
            "GitHub API failed the issue creation: %s: %s",
            type(exc).__name__,
            exc,
        )
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            return HTTPException(
                status_code=502, detail=f"GitHub API unreachable: {exc}"
            )
        return _dropped_connection_refusal("GitHub", f"your {subject}")
    logger.exception("Failed to create feedback issue")
    return HTTPException(status_code=500, detail="Failed to create feedback issue")


def _jira_bug_refusal(exc: httpx.HTTPStatusError) -> HTTPException:
    """The refusal a failed Jira bug creation answers with.

    Same split as the GitHub side: 401/403 is the credential's own answer, a
    404 is Jira hiding a project the token cannot see (it answers 404, not
    403, for an invisible project key), a 5xx is an outage worth retrying, and
    anything else keeps the generic status it always had. The upstream status
    and Jira's own message are logged so an outage is not mistaken for a bad
    project key afterwards; the client only ever sees a fixed detail.
    """
    response = exc.response
    logger.warning(
        "Jira refused the bug creation: status=%s message=%s",
        response.status_code,
        _upstream_error_message(response) or "<none>",
    )
    if response.status_code in (401, 403):
        return HTTPException(
            status_code=401,
            detail="Jira token is invalid or expired. Update your token in settings.",
        )
    if response.status_code == 404:
        # Jira answers 404 instead of 403 for a project key the token cannot
        # see (or one that does not exist), so this is a credential/project
        # problem, not an outage: a retry alone never fixes it.
        return HTTPException(
            status_code=403,
            detail="Jira token cannot access that Jira project. Check the project "
            "key and update your token in settings so it can see the project.",
        )
    if response.status_code >= 500:
        return HTTPException(
            status_code=502,
            detail="Jira is unavailable right now, so the bug was not filed. "
            "Try again in a few minutes.",
        )
    return HTTPException(
        status_code=502, detail=f"Jira API error: {response.status_code}"
    )


@app.post(
    "/api/feedback/create",
    status_code=201,
    response_model=FeedbackResponse,
    response_model_exclude_none=True,
    operation_id="createFeedback",
)
async def create_feedback(
    request: Request, body: FeedbackCreateRequest
) -> FeedbackResponse:
    """Create a GitHub issue from a previewed feedback via shared orchestration."""
    settings = get_settings()
    username = auth_principal.get_principal(request).username
    message = f"User '{username}' created a feedback issue"
    try:
        _check_allow_list(request)
        if not settings.feedback_enabled:
            raise HTTPException(
                status_code=503, detail="Feedback submission is disabled on this server"
            )

        user_tokens = await storage.get_user_tokens(username)
        github_token = user_tokens.get("github_token", "") or ""
        prepared = prepare_feedback_issue(
            title=body.title,
            body=body.body,
            labels=body.labels,
        )
        result = await _create_issue_from_text(
            "github",
            prepared.title,
            prepared.body,
            username=username,
            settings=settings,
            github_token=github_token,
            github_repo_url=settings.feedback_repo_url,
            via="rootcoz feedback",
            subject="feedback",
            attachments=body.attachments,
            labels=prepared.labels,
            attribution=prepared.provenance,
            repo_setting="FEEDBACK_REPO_URL",
        )
        try:
            issue = FeedbackResponse(
                issue_url=result["url"],
                issue_number=result["number"],
                title=result["title"],
                attachments=(
                    IssueAttachmentSummary.model_validate(result["attachments"])
                    if "attachments" in result
                    else None
                ),
            )
        except Exception as exc:
            raise _known_created_bookkeeping_error(
                "GitHub", str(result["url"]), exc
            ) from exc
    except HTTPException as exc:
        details: dict[str, Any] = {
            "kind": "github_issue",
            **_attachment_refusal_audit_details(body.attachments),
        }
        upstream_status = _upstream_status(exc)
        if upstream_status is not None and upstream_status not in (401, 403, 429):
            details["upstream_status"] = upstream_status
        await _record_refused_attempt(
            action="feedback.create",
            request=request,
            message=message,
            target_type="feedback",
            exc=exc,
            details=details,
        )
        raise
    except Exception:
        await _record_failed_attempt(
            action="feedback.create",
            request=request,
            message=message,
            target_type="feedback",
            details={
                "kind": "github_issue",
                **_attachment_refusal_audit_details(body.attachments),
            },
        )
        raise

    success_details: dict[str, Any] = {
        "kind": "github_issue",
        "issue_number": issue.issue_number,
        "issue_url": issue.issue_url,
    }
    if issue.attachments is not None:
        success_details["attachment_count"] = issue.attachments.count
        success_details["attachment_types"] = list(issue.attachments.types)
    await record_audit(
        action="feedback.create",
        actor=username,
        message=f"{message} (#{issue.issue_number})",
        target_type="feedback",
        target_id=str(issue.issue_number),
        details=success_details,
        request=request,
    )
    return FeedbackResponse.model_validate(
        strip_sensitive_from_response(issue.model_dump(exclude_none=True))
    )


# -- Chat runtime adapters & HTTP/SSE routes --


def _job_chat_adapter(
    job_id: str, *, stored_result: dict[str, Any] | None = None
) -> JobChatAdapter:
    return JobChatAdapter(job_id, stored_result=stored_result)


def _admin_chat_adapter() -> AdminChatAdapter:
    return AdminChatAdapter()


def _build_ci_workspace_params(
    decrypted_params: dict[str, Any], result_data: dict[str, Any]
) -> dict[str, Any]:
    return _chat_runtime.build_ci_workspace_params(decrypted_params, result_data)


async def _validate_chat_selection(
    body: ChatInitRequest, username: str
) -> ai_catalog.ResolvedAiSelection:
    return await _chat_runtime.validate_chat_selection(body, username)


async def _available_chat_session(
    job_id: str, username: str, session: Any = _UNSET_SESSION
) -> dict[str, str] | None:
    return await _chat_runtime.available_chat_session(job_id, username, session=session)


async def _current_chat_choice(
    job_id: str, username: str
) -> tuple[dict[str, Any], str]:
    return await _chat_runtime.current_chat_choice(job_id, username)


async def _check_chat_session_choice(
    job_id: str,
    username: str,
    provider: str,
    model: str,
    source: str | None,
    *,
    allow_empty: bool = False,
) -> tuple[str, str]:
    return await _chat_runtime.check_chat_session_choice(
        job_id, username, provider, model, source, allow_empty=allow_empty
    )


async def _resolve_chat_credentials(
    decrypted_params: dict[str, Any], username: str
) -> tuple[str, str, JiraConnection | None, str, str]:
    return await _chat_runtime.resolve_chat_credentials(decrypted_params, username)


def _chat_session_version(job_id: str, username: str, session_id: str | None) -> str:
    return _chat_runtime.chat_session_version(job_id, username, session_id)


async def _current_chat_session_version(job_id: str, username: str) -> str:
    return await _chat_runtime.current_chat_session_version(job_id, username)


async def _require_chat_clear_version(
    job_id: str, username: str, request: Request
) -> None:
    await _chat_runtime.require_chat_clear_version(
        job_id, username, request.headers.get("if-match", "")
    )


async def _read_chat_history_payload(
    job_id: str, username: str, *, limit: int, offset: int
) -> dict[str, Any]:
    return await _chat_runtime.read_chat_history_payload(
        job_id, username, limit=limit, offset=offset
    )


def _schedule_chat_index(
    workspace: Path,
    repos: dict[str, Path] | None = None,
    job_id: str = "",
    deadline: float | None = None,
) -> None:
    _chat_runtime.schedule_chat_index(
        workspace, repos=repos, job_id=job_id, deadline=deadline
    )


def _chat_workspace_unknown_message(job_id: str, username: str) -> str:
    return _chat_runtime.chat_workspace_unknown_message(job_id, username)


async def _enter_chat_workspace(job_id: str, username: str, what: str) -> Path | None:
    return await _chat_runtime.enter_chat_workspace(job_id, username, what)


async def _init_chat_under_barrier(
    job_id: str,
    username: str,
    body: ChatInitRequest,
    *,
    handshake: ChatInitHandshake | None = None,
) -> dict[str, Any]:
    return await _chat_runtime.init_job_chat_under_barrier(
        job_id, username, body, handshake=handshake
    )


async def _run_chat_preparation(
    job_id: str,
    username: str,
    body: ChatInitRequest,
    handshake: ChatInitHandshake,
) -> None:
    await _chat_runtime.run_chat_preparation(job_id, username, body, handshake)


def _refuse_while_preparing(job_id: str, username: str) -> None:
    _chat_runtime.refuse_while_preparing(job_id, username)


async def _abort_chat_turn(job_id: str, username: str, *, admin: bool = False) -> int:
    return await _chat_runtime.abort_chat_turn(job_id, username, admin=admin)


def _get_chat_lock(job_id: str) -> asyncio.Lock:
    return _chat_runtime.get_chat_lock(job_id)


def _hold_chat_lock(key: str) -> contextlib.AbstractAsyncContextManager[asyncio.Lock]:
    return _chat_runtime.hold_chat_lock(key)


def _get_chat_job_barrier(job_id: str) -> asyncio.Lock:
    return _chat_runtime.get_chat_job_barrier(job_id)


def _discard_idle_chat_job_barrier(job_id: str) -> None:
    _chat_runtime.discard_idle_chat_job_barrier(job_id)


def _raise_if_chat_job_deleted(job_id: str) -> None:
    _chat_runtime.raise_if_chat_job_deleted(job_id)


def _track_chat_job_task(job_id: str) -> contextlib.AbstractAsyncContextManager[None]:
    return _chat_runtime.track_chat_job_task(job_id)


async def _cancel_tracked_chat_job_tasks(job_id: str) -> None:
    await _chat_runtime.cancel_tracked_chat_job_tasks(job_id)


async def _fail_chat_assistant_placeholder(
    assistant_msg_id: int,
    job_id: str,
    username: str,
    content: str,
) -> None:
    await _chat_runtime.fail_chat_assistant_placeholder(
        assistant_msg_id, job_id, username, content
    )


async def _store_chat_turn_warning(
    job_id: str, username: str, warnings: Sequence[str]
) -> None:
    await _chat_runtime.store_chat_turn_warning(job_id, username, warnings)


async def _cleanup_deleted_job_chat_workspaces(job_id: str) -> bool:
    return await _chat_runtime.cleanup_deleted_job_chat_workspaces(job_id)


def _get_chat_abort_signal(key: str) -> asyncio.Event:
    return _chat_runtime.get_chat_abort_signal(key)


def _cleanup_chat_state(key: str) -> None:
    _chat_runtime.cleanup_chat_state(key)


async def _normalize_and_validate_ai_params(
    ai_provider: str | None,
    ai_model: str | None,
    *,
    username: str,
) -> ai_catalog.ResolvedAiSelection | None:
    return await _chat_runtime.normalize_and_validate_ai_params(
        ai_provider, ai_model, username=username
    )


def _chat_sse_response(
    request: Request,
    username: str,
    job_id: str,
    *,
    auth_check: Callable[[], Awaitable[bool]] | None = None,
) -> StreamingResponse:
    """Thin SSE framing adapter over ``ChatRuntime.subscribe_chat_stream``."""

    async def event_generator() -> AsyncIterator[str]:
        async with _chat_runtime.subscribe_chat_stream(
            job_id, username
        ) as subscription:
            async for chunk in _queue_sse_events(
                request,
                subscription,
                _render_chat_frame,
                gap_event="chat-changed",
                auth_check=auth_check,
            ):
                yield chunk

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _process_chat_message(
    *,
    job_id: str,
    user_msg_id: int,
    assistant_msg_id: int,
    message: str,
    ai_provider_override: str | None,
    ai_model_override: str | None,
    username: str,
    is_admin: bool = False,
    credential_source: str | None = None,
) -> None:
    """Background task delegate for job chat turns."""
    await _chat_runtime.process_turn(
        _job_chat_adapter(job_id),
        user_msg_id=user_msg_id,
        assistant_msg_id=assistant_msg_id,
        message=message,
        ai_provider_override=ai_provider_override,
        ai_model_override=ai_model_override,
        username=username,
        is_admin=is_admin,
        credential_source=credential_source,
    )


@app.get("/api/chat/{job_id}", operation_id="getChatHistory")
async def get_chat_history(
    job_id: str,
    request: Request,
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Get chat message history for an analyzed job."""
    _check_allow_list(request)
    result = await get_result(job_id)
    if not result:
        raise HTTPException(status_code=404, detail="Job not found")

    username = auth_principal.get_principal(request).username
    preparing = _chat_prep_phases.get(f"{job_id}:{username}")
    payload = await _chat_runtime.read_chat_history_payload(
        job_id, username, limit=limit, offset=offset
    )
    payload["preparing"] = preparing
    return strip_sensitive_from_response(payload)


@app.post("/api/chat/{job_id}/init", status_code=202, operation_id="initChat")
async def init_chat(
    job_id: str, request: Request, body: ChatInitRequest | None = None
) -> dict[str, Any]:
    """Start preparing a chat workspace; the workspace work runs in the background."""
    _check_allow_list(request)
    _require_reviewer(request)
    if body is None:
        raise HTTPException(
            status_code=422, detail="Select provider, model and credential source"
        )
    username = auth_principal.get_principal(request).username
    return await _chat_runtime.start_job_chat_init(job_id, username, body)


@app.post("/api/chat/{job_id}/close", operation_id="closeChat")
async def close_chat(job_id: str, request: Request) -> dict[str, Any]:
    """Signal that a user left the chat page."""
    _check_allow_list(request)
    _require_reviewer(request)
    logger.info("Chat: user left chat page for job %s", job_id)
    return {"status": "ok"}


@app.post("/api/chat/{job_id}/abort", operation_id="abortChat")
async def abort_chat(job_id: str, request: Request) -> dict[str, Any]:
    """Abort the currently processing chat message for this user."""
    _check_allow_list(request)
    _require_reviewer(request)
    username = auth_principal.get_principal(request).username
    logger.info("Chat: user %s aborted chat for job %s", username, job_id)
    return {"aborted": await _chat_runtime.abort_chat_turn(job_id, username)}


@app.get("/api/chat/{job_id}/stream", operation_id="chatStream")
async def chat_stream(job_id: str, request: Request) -> StreamingResponse:
    """SSE stream for real-time chat message updates."""
    _check_allow_list(request)
    _require_authenticated(request)
    return _chat_sse_response(
        request, auth_principal.get_principal(request).username, job_id
    )


@app.post("/api/chat/{job_id}", status_code=202, operation_id="sendChatMessage")
async def send_chat_message(
    job_id: str,
    body: ChatMessageRequest,
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    """Queue a chat message for AI processing."""
    _check_allow_list(request)
    _require_reviewer(request)
    stored = await get_result(job_id, strip_sensitive=False)
    if not stored or not stored.get("result"):
        raise HTTPException(status_code=404, detail="Job not found")
    return await _chat_runtime.enqueue_message(
        _job_chat_adapter(job_id, stored_result=stored),
        body=body,
        username=auth_principal.get_principal(request).username,
        is_admin=bool(auth_principal.get_principal(request).is_admin),
        background_tasks=background_tasks,
    )


@app.delete("/api/chat/{job_id}", operation_id="clearChatHistory")
async def clear_chat_history(job_id: str, request: Request) -> dict[str, Any]:
    """Clear chat messages for the current user on a job."""
    _check_allow_list(request)
    _require_reviewer(request)
    stored = await get_result(job_id)
    if not stored:
        raise HTTPException(status_code=404, detail="Job not found")
    return await _chat_runtime.clear_history(
        _job_chat_adapter(job_id),
        username=auth_principal.get_principal(request).username,
        if_match=lambda: request.headers.get("if-match", ""),
    )


# -- Admin DB endpoints (used by admin chat tools) --

# Fail-closed SQLite authorizer policy for admin chat DB inspection (#596).
# Shared with ``admin_db_schema`` so schema discovery matches query access.
_ADMIN_DB_ALLOWED_ACTIONS: frozenset[int] = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        *((sqlite3.SQLITE_RECURSIVE,) if hasattr(sqlite3, "SQLITE_RECURSIVE") else ()),
    }
)
_ADMIN_DB_BLOCKED_FUNCTIONS: frozenset[str] = frozenset(
    {
        "load_extension",
        "fts3_tokenizer",
        "sqlite_offset",
        "writefile",
        "readfile",
        "edit",
    }
)
_ADMIN_DB_BLOCKED_TABLES: frozenset[str] = frozenset(
    {
        "server_settings",
        "server_settings_history",
    }
)
_ADMIN_DB_BLOCKED_COLUMNS: frozenset[tuple[str, str]] = frozenset(
    {
        ("users", "api_key_hash"),
        ("server_ai_providers", "api_key_enc"),
        ("sessions", "token"),
        ("push_subscriptions", "p256dh_key"),
        ("push_subscriptions", "auth_key"),
        ("ai_session_sources", "claim_token"),
        ("results", "result_json"),
    }
)


def _is_blocked_admin_db_table(table: str) -> bool:
    return table.lower() in _ADMIN_DB_BLOCKED_TABLES


def _is_blocked_admin_db_column(table: str, column: str) -> bool:
    t = table.lower()
    c = column.lower()
    return (
        t in _ADMIN_DB_BLOCKED_TABLES
        or (t, c) in _ADMIN_DB_BLOCKED_COLUMNS
        or c.endswith("_enc")
    )


def _admin_db_authorizer(
    action: int,
    arg1: str | None,
    arg2: str | None,
    db_name: str | None,
    source: str | None,
) -> int:
    """Fail-closed SQLite authorizer for ``admin_db_query`` (#596).

    Permits only read-only SELECT/CTE queries, denies write/file/PRAGMA/ATTACH
    operations (including ``VACUUM INTO``), blocks dangerous functions, and
    blocks sensitive tables/columns regardless of SQL aliasing or expressions.
    """
    if action not in _ADMIN_DB_ALLOWED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        func_name = (arg2 or "").lower()
        if not func_name or func_name in _ADMIN_DB_BLOCKED_FUNCTIONS:
            return sqlite3.SQLITE_DENY
    elif action == sqlite3.SQLITE_READ:
        table = (arg1 or "").lower()
        column = (arg2 or "").lower()
        if _is_blocked_admin_db_table(table):
            return sqlite3.SQLITE_DENY
        if column and _is_blocked_admin_db_column(table, column):
            return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _sanitize_admin_db_value(value: Any) -> Any:
    """Recursively apply ``strip_sensitive_from_response`` to decoded row dicts."""
    if isinstance(value, dict):
        stripped = strip_sensitive_from_response(value)
        return {k: _sanitize_admin_db_value(v) for k, v in stripped.items()}
    if isinstance(value, list):
        return [_sanitize_admin_db_value(item) for item in value]
    return value


@app.get("/api/admin/db/schema", operation_id="adminDbSchema")
async def admin_db_schema(request: Request) -> dict[str, Any]:
    """Get database schema — tables, columns, types, row counts. Admin only."""
    username = auth_principal.get_principal(request).username
    try:
        _require_admin(request)
    except HTTPException as exc:
        await _record_refused_attempt(
            action="admin.db_schema",
            request=request,
            message=f"Admin '{username}' read the DB schema",
            target_type="database",
            target_id="schema",
            exc=exc,
        )
        raise

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = []
        cursor = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        for row in cursor.fetchall():
            table_name = row["name"]
            if _is_blocked_admin_db_table(table_name):
                continue
            cols = conn.execute(f"PRAGMA table_info({table_name})")
            columns = [
                {
                    "name": c["name"],
                    "type": c["type"],
                    "pk": bool(c["pk"]),
                    "notnull": bool(c["notnull"]),
                }
                for c in cols.fetchall()
                if not _is_blocked_admin_db_column(table_name, c["name"])
            ]
            count = conn.execute(
                f"SELECT COUNT(*) as c FROM [{table_name}]"
            ).fetchone()["c"]
            tables.append({"name": table_name, "columns": columns, "row_count": count})
        await record_audit(
            action="admin.db_schema",
            actor=username,
            message=(f"Admin '{username}' read the DB schema ({len(tables)} tables)"),
            target_type="database",
            target_id="schema",
            outcome="success",
            details={"tables": len(tables)},
            request=request,
        )
        return {"tables": tables}
    finally:
        conn.close()


@app.get(
    "/api/admin/results-retention",
    operation_id="adminResultsRetentionPreview",
)
async def admin_results_retention_preview(
    request: Request,
    retention_days: int | None = Query(
        default=None, ge=0, le=RESULTS_RETENTION_DAYS_MAX
    ),
    max_rows: int | None = Query(default=None, ge=0, le=SQLITE_INT_MAX),
) -> dict[str, Any]:
    """Dry run: what the retention settings would delete right now. Admin only.

    Read-only: no audit row, no state change. An omitted parameter falls back to
    the stored setting, so an operator can ask "what would 30 days delete?"
    before saving a value.
    """
    _require_admin(request)
    settings = get_settings()
    days = settings.results_retention_days if retention_days is None else retention_days
    rows = settings.results_max_rows if max_rows is None else max_rows
    preview = await storage.preview_results_retention(
        days,
        rows,
        exclude=_results_retention_stuck_ids,
        is_protected=_retention_is_protected,
    )
    logger.info(
        "Results retention preview: %d job(s) would be deleted"
        " (retention_days=%d, max_rows=%d)",
        preview["jobs"],
        days,
        rows,
    )
    return preview


# A preview decodes at most this much of a frame: the query is read-only but it
# takes arbitrary SQL, so one crafted blob can expand to gigabytes.
_ADMIN_PREVIEW_MAX_BYTES = 1 << 20


def _admin_row_value(value: Any) -> Any:
    """Render one queried row value for the admin query response (#409).

    A compressed ``result_json`` comes back as ``bytes``, which the JSON encoder
    cannot serialise: show the payload the frame holds, and say so when it is
    unreadable instead of failing the whole query.
    """
    if not isinstance(value, (bytes, bytearray)):
        return value
    # ``ZstdDecompressor.decompress`` stops at the end of the first frame and keeps
    # the rest in ``unused_data``, so one call's ``eof`` only vouches for frame one —
    # while ``zstd.decompress`` below inflates every frame. Walk them all and bound
    # the total, or a tiny first frame would carry a gigabyte frame past the cap.
    remaining = bytes(value)
    total = 0
    try:
        while remaining:
            decompressor = zstd.ZstdDecompressor()
            total += len(
                decompressor.decompress(
                    remaining, max_length=_ADMIN_PREVIEW_MAX_BYTES + 1 - total
                )
            )
            if total > _ADMIN_PREVIEW_MAX_BYTES:
                return (
                    f"<{len(value)}-byte frame, decoded payload over"
                    f" {_ADMIN_PREVIEW_MAX_BYTES} bytes: not shown>"
                )
            if not decompressor.eof:
                # Not the cap: a truncated frame stops short of its own end
                # without raising, and calling that "oversized" would hide the
                # damage this console exists to look into.
                return f"<{len(value)} undecodable frame>"
            remaining = decompressor.unused_data
    except zstd.ZstdError:
        return f"<{len(value)} undecodable frame>"
    # Now known to fit the cap, so the shared parser stays bounded here. The
    # lenient wrapper keeps this read-only preview from failing the query, whatever
    # a stored payload turns out to be.
    decoded = parse_result_json_lenient(value)
    return decoded if decoded is not None else f"<{len(value)} undecodable frame>"


@app.post("/api/admin/db/query", operation_id="adminDbQuery")
async def admin_db_query(request: Request) -> dict[str, Any]:
    """Execute a read-only SQL query. Admin only."""
    username = auth_principal.get_principal(request).username
    try:
        _require_admin(request)
        body = await request.json()
        if not await _ai_admin_role_current(
            auth_principal.get_principal(request).username
        ):
            logger.info("Admin DB query denied after role change for %s", username)
            raise HTTPException(status_code=403, detail="Admin access required")
        sql = body.get("sql", "").strip()
        if not sql:
            raise HTTPException(status_code=400, detail="Empty query")

        first_word = sql.split()[0].upper() if sql.split() else ""
        if first_word in (
            "INSERT",
            "UPDATE",
            "DELETE",
            "DROP",
            "ALTER",
            "CREATE",
            "REPLACE",
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Write operations not allowed (got {first_word})",
            )
    except HTTPException as exc:
        # A refused query form, or a caller who lost the role, is an attempt
        # too: the trail records that and never the statement itself.
        await _record_refused_attempt(
            action="admin.db_query",
            request=request,
            message=f"Admin '{username}' ran an admin chat DB query",
            target_type="database",
            target_id="query",
            exc=exc,
            denied=True,
        )
        raise

    sql_hash = hashlib.sha256(sql.encode()).hexdigest()
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    authorizer_denied = False

    def _track_authorizer(
        action: int,
        arg1: str | None,
        arg2: str | None,
        db_name: str | None,
        source: str | None,
    ) -> int:
        nonlocal authorizer_denied
        decision = _admin_db_authorizer(action, arg1, arg2, db_name, source)
        if decision != sqlite3.SQLITE_OK:
            authorizer_denied = True
        return decision

    conn.set_authorizer(_track_authorizer)
    try:
        cursor = conn.execute(sql)
        rows = cursor.fetchall()
        columns = [desc[0] for desc in cursor.description] if cursor.description else []
        results = [
            {key: _admin_row_value(value) for key, value in dict(row).items()}
            for row in rows
        ]
        await record_audit(
            action="admin.db_query",
            actor=username,
            message=(
                f"Admin '{username}' ran an admin chat DB query ({len(results)} rows)"
            ),
            target_type="database",
            outcome="success",
            # Only a hash of the SQL: the statement itself can carry row data
            # (a WHERE literal, an INSERT value) and the rows are never stored.
            details={
                "sql_hash": sql_hash,
                "rows": len(results),
            },
            request=request,
        )
        # Scrub nested ``request_params``/``progress_log`` payloads inside any
        # decoded row dicts first, then mask sensitive-named columns while
        # leaving plain cell text verbatim (#581, #596).
        sanitized_rows = [
            mask_sensitive_fields(_sanitize_admin_db_value(row), sanitize_text=False)
            for row in results
        ]
        return {
            "columns": columns,
            "rows": sanitized_rows,
            "count": len(results),
        }
    except sqlite3.Error as e:
        is_auth_denied = (
            authorizer_denied
            or getattr(e, "sqlite_errorcode", None) == sqlite3.SQLITE_AUTH
        )
        if is_auth_denied:
            logger.warning(
                "Admin DB query blocked by SQLite authorizer for %s (sql_hash=%s): %s",
                username,
                sql_hash[:12],
                e,
            )
        # Any sqlite3 error, not only an operational one: a malformed statement
        # (``SELECT ?`` raises ``ProgrammingError``) is an attempt too, so it
        # leaves a failure row and the same 400 the client expects.
        await record_audit(
            action="admin.db_query",
            actor=username,
            message=(
                f"Admin '{username}' admin chat DB query "
                + ("denied" if is_auth_denied else "failed")
            ),
            target_type="database",
            outcome="denied" if is_auth_denied else "failure",
            details=(
                {"sql_hash": sql_hash, "reason": "not_authorized"}
                if is_auth_denied
                else {"sql_hash": sql_hash}
            ),
            request=request,
        )
        raise HTTPException(status_code=400, detail=f"SQL Error: {e}")
    finally:
        conn.set_authorizer(None)
        conn.close()


# -- Admin chat endpoints --


async def _process_admin_chat_message(
    *,
    user_msg_id: int,
    assistant_msg_id: int,
    message: str,
    ai_provider_override: str | None,
    ai_model_override: str | None,
    username: str,
    credential_source: str | None = None,
) -> None:
    """Background task delegate for admin chat turns."""
    await _chat_runtime.process_turn(
        _admin_chat_adapter(),
        user_msg_id=user_msg_id,
        assistant_msg_id=assistant_msg_id,
        message=message,
        ai_provider_override=ai_provider_override,
        ai_model_override=ai_model_override,
        username=username,
        is_admin=True,
        credential_source=credential_source,
    )


@app.get("/api/admin/chat", operation_id="getAdminChatHistory")
async def get_admin_chat_history(
    request: Request,
    limit: int = Query(default=200, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Get admin chat history."""
    _require_admin(request)
    username = auth_principal.get_principal(request).username
    payload = await _chat_runtime.read_chat_history_payload(
        ADMIN_CHAT_JOB_ID, username, limit=limit, offset=offset
    )
    return strip_sensitive_from_response(payload)


@app.post("/api/admin/chat/init", operation_id="initAdminChat")
async def init_admin_chat(
    request: Request, body: ChatInitRequest | None = None
) -> dict[str, Any]:
    """Initialize admin chat workspace and AI session."""
    _require_admin(request)
    if body is None:
        raise HTTPException(
            status_code=422, detail="Select provider, model and credential source"
        )
    username = auth_principal.get_principal(request).username
    return await _chat_runtime.init_admin_chat(username, body)


@app.post("/api/admin/chat/close", operation_id="closeAdminChat")
async def close_admin_chat(request: Request) -> dict[str, Any]:
    """Signal that a user left the admin chat page."""
    _require_admin(request)
    logger.info("Admin chat: user left admin chat page")
    return {"status": "ok"}


@app.post("/api/admin/chat/abort", operation_id="abortAdminChat")
async def abort_admin_chat(request: Request) -> dict[str, Any]:
    """Abort the currently processing admin chat message for this user."""
    _require_admin(request)
    username = auth_principal.get_principal(request).username
    logger.info("Admin chat: user %s aborted admin chat", username)
    return {
        "aborted": await _chat_runtime.abort_chat_turn(
            ADMIN_CHAT_JOB_ID, username, admin=True
        )
    }


@app.get("/api/admin/chat/stream", operation_id="adminChatStream")
async def admin_chat_stream(request: Request) -> StreamingResponse:
    """SSE stream for real-time admin chat message updates."""
    _require_admin(request)
    _require_authenticated(request)
    return _chat_sse_response(
        request,
        auth_principal.get_principal(request).username,
        ADMIN_CHAT_JOB_ID,
        auth_check=_make_admin_sse_auth_check(request),
    )


@app.post("/api/admin/chat", status_code=202, operation_id="sendAdminChatMessage")
async def send_admin_chat_message(
    body: ChatMessageRequest,
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    """Queue an admin chat message for AI processing."""
    _require_admin(request)
    return await _chat_runtime.enqueue_message(
        _admin_chat_adapter(),
        body=body,
        username=auth_principal.get_principal(request).username,
        is_admin=True,
        background_tasks=background_tasks,
    )


# -- Admin chat artifact helpers --

_ADMIN_ARTIFACTS_BASE = Path("/tmp/rootcoz-admin-artifacts")
# Leading dot is forbidden in valid usernames (storage._validate_username), so
# `.by-id/<owner_id>` is strictly disjoint from every username-named directory.
_ADMIN_ARTIFACTS_BY_ID_DIR = ".by-id"


def _get_admin_artifacts_dir(username: str, *, owner_id: int | None = None) -> Path:
    """Get the artifacts directory for an admin user.

    DB admins use their immutable ``users.id`` under ``.by-id/<id>`` (disjoint
    from every valid username) so recreating the same username never reaches
    surviving artifacts from a prior account nor races with an in-flight
    deletion of the old account (#603). Bootstrap ``admin`` (which has no
    users row) and any non-DB caller use ``user_dir_key(username)`` so distinct
    usernames (e.g. ``alice_1`` vs ``alice..1``) never collide (#607).
    """
    from rootcoz.temp_paths import user_dir_key

    if owner_id is not None:
        return _ADMIN_ARTIFACTS_BASE / _ADMIN_ARTIFACTS_BY_ID_DIR / str(owner_id)
    return _ADMIN_ARTIFACTS_BASE / user_dir_key(username)


async def _migrate_legacy_admin_artifacts() -> None:
    """Migrate pre-upgrade username-keyed admin artifact dirs into ``.by-id/<id>``.

    Runs once at startup before requests are served: existing DB accounts
    (including temporarily demoted admins) keep their saved reports under their
    immutable owner_id path, while orphaned directories from deleted accounts
    are purged. Symlinks are never followed.
    """
    if (
        _ADMIN_ARTIFACTS_BASE.is_symlink()
        or not _ADMIN_ARTIFACTS_BASE.exists()
        or not _ADMIN_ARTIFACTS_BASE.is_dir()
    ):
        return
    by_id_root = _ADMIN_ARTIFACTS_BASE / _ADMIN_ARTIFACTS_BY_ID_DIR
    if by_id_root.is_symlink():
        logger.warning(
            "Admin chat: refusing legacy artifact migration because %s is a symlink",
            by_id_root,
        )
        return
    base_resolved = _ADMIN_ARTIFACTS_BASE.resolve()
    try:
        entries = list(_ADMIN_ARTIFACTS_BASE.iterdir())
    except OSError:
        logger.warning(
            "Admin chat: failed to scan %s for legacy artifact migration",
            _ADMIN_ARTIFACTS_BASE,
            exc_info=True,
        )
        return

    from rootcoz.temp_paths import sanitize_path_part, user_dir_key

    users = await storage.list_users()
    sanitized_to_users: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for user in users:
        uname = str(user.get("username", ""))
        if uname:
            sanitized_to_users[sanitize_path_part(uname)].append(user)

    bootstrap_admin_key = user_dir_key("admin")
    for entry in entries:
        name = entry.name
        if (
            name in ("admin", bootstrap_admin_key)
            or name.startswith(".")
            or entry.is_symlink()
            or not entry.is_dir()
        ):
            continue
        matches = sanitized_to_users.get(name, [])
        # Migrate only when a single DB account maps unambiguously to this
        # sanitized legacy directory name; purge orphaned (0) or colliding
        # (>1, e.g. `a..b` and `a_b`) directories rather than risking cross-
        # account disclosure.
        if len(matches) == 1:
            row = matches[0]
            target_dir = _get_admin_artifacts_dir(
                str(row["username"]), owner_id=int(row["id"])
            )

            def _move_dir(src: Path = entry, dst: Path = target_dir) -> None:
                if src.is_symlink() or dst.parent.is_symlink() or dst.is_symlink():
                    return
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.parent.is_symlink():
                    return
                dst.mkdir(exist_ok=True)
                if dst.is_symlink():
                    return
                if not dst.resolve().is_relative_to(base_resolved):
                    return
                dst.chmod(0o700)
                for item in src.iterdir():
                    if item.is_symlink() or not item.is_file():
                        continue
                    dest_item = dst / item.name
                    if not dest_item.exists() and not dest_item.is_symlink():
                        item.replace(dest_item)
                delete_tree(src)

            try:
                await asyncio.to_thread(_move_dir)
                logger.info(
                    "Admin chat: migrated legacy artifacts for '%s' to owner %s",
                    row["username"],
                    row["id"],
                )
            except OSError:
                logger.warning(
                    "Admin chat: failed to migrate legacy artifacts for '%s'",
                    row["username"],
                    exc_info=True,
                )
        else:
            if len(matches) > 1:
                logger.warning(
                    "Admin chat: purging ambiguous legacy artifact dir '%s' matching %d accounts",
                    name,
                    len(matches),
                )
            await cleanup_off_loop(
                f"legacy-artifacts:{name}", partial(delete_tree, entry)
            )


async def _resolve_admin_artifacts_owner_id(username: str) -> tuple[bool, int | None]:
    """Resolve the immutable owner_id for an admin artifact caller.

    Returns ``(True, None)`` for bootstrap ``admin``, ``(True, id)`` for an
    active DB admin, and ``(False, None)`` otherwise.
    """
    if username == "admin":
        return True, None
    row = await storage.get_user_by_username(username)
    if row is None or row.get("disabled") or row.get("role") != "admin":
        return False, None
    return True, int(row["id"])


def _cleanup_admin_artifacts(
    username: str, *, owner_id: int | None = None
) -> DeleteResult:
    """Delete all artifacts for an admin user; a reaper step, never inline.

    ``delete_tree`` reports failed paths in ``DeleteResult.failed`` instead of
    raising, so that count — not the absence of an exception — says whether the
    artifacts are gone.
    """
    artifacts_dir = (
        _get_admin_artifacts_dir(username, owner_id=owner_id)
        if owner_id is not None
        else _get_admin_artifacts_dir(username)
    )
    if not artifacts_dir.exists():
        return DeleteResult(0, 0)
    reclaimed = delete_tree(artifacts_dir)
    if reclaimed.failed:
        logger.warning(
            "Admin chat: %d artifact path(s) for %s survived their delete",
            reclaimed.failed,
            username,
        )
    else:
        logger.info("Admin chat: cleaned up artifacts for %s", username)
    return reclaimed


_ADMIN_ARTIFACT_META_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:;"
)
_ADMIN_ARTIFACT_HTTP_CSP = f"{_ADMIN_ARTIFACT_META_CSP} sandbox"
_ADMIN_ARTIFACT_CSP_META_TAG = (
    f'<meta http-equiv="Content-Security-Policy" content="{_ADMIN_ARTIFACT_META_CSP}">'
)
_HTML_STRIP_WITH_CONTENT_TAGS: frozenset[str] = frozenset(
    {
        "script",
        "iframe",
        "object",
        "applet",
        "xmp",
        "noembed",
        "noframes",
        "noscript",
    }
)
_HTML_STRIP_VOID_TAGS: frozenset[str] = frozenset(
    {"embed", "base", "link", "plaintext"}
)
_HTML_FOREIGN_CONTAINER_TAGS: frozenset[str] = frozenset({"svg", "math"})
_HTML_FOREIGN_RAW_CONTENT_TAGS: frozenset[str] = frozenset(
    {"style", "title", "textarea"}
)
_HTML_BLOCKED_META_HTTP_EQUIV: frozenset[str] = frozenset(
    {"refresh", "content-security-policy", "set-cookie"}
)
_HTML_RESOURCE_URL_ATTRS: frozenset[str] = frozenset(
    {
        "src",
        "srcset",
        "poster",
        "data",
        "action",
        "formaction",
        "background",
        "ping",
        "codebase",
        "cite",
        "longdesc",
        "archive",
        "classid",
        "usemap",
        "dynsrc",
        "lowsrc",
    }
)
_HTML_HREF_ATTRS: frozenset[str] = frozenset({"href", "xlink:href"})
_HTML_SAFE_DATA_IMAGE_PREFIXES: tuple[str, ...] = (
    "data:image/png",
    "data:image/jpeg",
    "data:image/jpg",
    "data:image/gif",
    "data:image/webp",
    "data:image/avif",
    "data:image/bmp",
    "data:image/x-icon",
)
_HTML_SAFE_CSS_DATA_PREFIXES: tuple[str, ...] = (
    *_HTML_SAFE_DATA_IMAGE_PREFIXES,
    "data:font/",
)
_HTML_SAFE_LINK_PREFIXES: tuple[str, ...] = (
    "https://",
    "http://",
    "mailto:",
    "#",
)
_HTML_ASCII_CTRL_WS_RE = re.compile(r"[\x00-\x20]+")
_CSS_COMMENT_RE = re.compile(r"/\*.*?(?:\*/|$)", re.DOTALL)
_CSS_HEX_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\r\n\f]?")
_CSS_CHAR_ESCAPE_RE = re.compile(r"\\([a-zA-Z@(-])")
_CSS_IMPORT_RE = re.compile(r"@\s*import\b[^;]*(?:;|$)", re.IGNORECASE)
_CSS_URL_RE = re.compile(r"url\s*\(([^)]*)\)", re.IGNORECASE)
_CSS_IMAGE_SET_START_RE = re.compile(r"(?:-[a-z]+-)?image-set\s*\(", re.IGNORECASE)
_CSS_EXPRESSION_RE = re.compile(r"expression\s*\(", re.IGNORECASE)


def _normalize_html_url(value: str) -> str:
    return _HTML_ASCII_CTRL_WS_RE.sub("", value).lower()


def _decode_css_hex_escape(match: re.Match[str]) -> str:
    codepoint = int(match.group(1), 16)
    if codepoint == 0 or codepoint > 0x10FFFF or 0xD800 <= codepoint <= 0xDFFF:
        return "\ufffd"
    ch = chr(codepoint)
    # Never decode into HTML markup delimiters or CSS string/escape delimiters.
    if ch in ("'", '"', "\\", "<", ">", "&"):
        return match.group(0)
    return ch


def _strip_css_image_set(css: str) -> str:
    """Replace CSS image-set(...) calls with 'none' in linear time (no ReDoS)."""
    out: list[str] = []
    pos = 0
    length = len(css)
    while pos < length:
        match = _CSS_IMAGE_SET_START_RE.search(css, pos)
        if match is None:
            out.append(css[pos:])
            break
        out.append(css[pos : match.start()])
        depth = 1
        quote: str | None = None
        idx = match.end()
        while idx < length and depth > 0:
            ch = css[idx]
            if quote is not None:
                if ch == "\\" and idx + 1 < length:
                    idx += 2
                    continue
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            idx += 1
        out.append("none")
        pos = idx
    return "".join(out)


def _is_allowed_html_url(tag: str, attr: str, value: str) -> bool:
    normalized = _normalize_html_url(value)
    if attr in _HTML_RESOURCE_URL_ATTRS:
        # Only inline raster data: URIs on <img src> are allowed; strip all
        # external resource loads and form submission endpoints.
        return (
            tag == "img"
            and attr == "src"
            and normalized.startswith(_HTML_SAFE_DATA_IMAGE_PREFIXES)
        )
    if attr in _HTML_HREF_ATTRS:
        if tag == "a" and attr == "href":
            return normalized.startswith(_HTML_SAFE_LINK_PREFIXES)
        # Non-anchor href / xlink:href (e.g. SVG <use>, <image>) may only target
        # in-document fragments, never external resources or scriptable schemes.
        return normalized.startswith("#")
    return True


def _sanitize_inline_css(css: str) -> str:
    """Strip CSS @import rules, legacy expression(), and external url()/image-set() loads."""
    cleaned = _CSS_COMMENT_RE.sub("", css)
    cleaned = _CSS_HEX_ESCAPE_RE.sub(_decode_css_hex_escape, cleaned)
    cleaned = _CSS_CHAR_ESCAPE_RE.sub(r"\1", cleaned)
    cleaned = _CSS_IMPORT_RE.sub("", cleaned)
    cleaned = _CSS_EXPRESSION_RE.sub("blocked(", cleaned)

    def _replace_url(match: re.Match[str]) -> str:
        raw_target = match.group(1).strip().strip("\"'")
        normalized = _normalize_html_url(raw_target)
        if normalized.startswith("#") or normalized.startswith(
            _HTML_SAFE_CSS_DATA_PREFIXES
        ):
            return match.group(0)
        return "url()"

    cleaned = _CSS_URL_RE.sub(_replace_url, cleaned)
    return _strip_css_image_set(cleaned)


class _AdminReportHTMLSanitizer(HTMLParser):
    """Strip active HTML/external resources and inject a strict CSP meta tag (#606)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._parts: list[str] = []
        self._skip_stack: list[str] = []
        self._csp_injected = False
        self._before_head_eligible = True
        self._seen_html_tag = False
        self._in_style = False
        self._foreign_depth = 0
        self._doctype_end_idx: int | None = None

    def _is_blocked_meta(self, attrs: list[tuple[str, str | None]]) -> bool:
        for name, value in attrs:
            if (
                name.lower() == "http-equiv"
                and (value or "").strip().lower() in _HTML_BLOCKED_META_HTTP_EQUIV
            ):
                return True
        return False

    def _filter_attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> str:
        rendered: list[str] = []
        for raw_name, value in attrs:
            name = raw_name.lower()
            if name.startswith("on") or name == "srcdoc":
                continue
            if (name in _HTML_RESOURCE_URL_ATTRS or name in _HTML_HREF_ATTRS) and (
                value is None or not _is_allowed_html_url(tag, name, value)
            ):
                continue
            if name == "style" and value is not None:
                value = _sanitize_inline_css(value)
            if value is None:
                rendered.append(f" {name}")
            else:
                rendered.append(f' {name}="{html.escape(value, quote=True)}"')
        return "".join(rendered)

    def handle_decl(self, decl: str) -> None:
        if self._skip_stack:
            return
        self._parts.append(f"<!{decl}>")
        if (
            self._doctype_end_idx is None
            and self._before_head_eligible
            and not self._seen_html_tag
            and decl.lstrip().lower().startswith("doctype")
        ):
            self._doctype_end_idx = len(self._parts)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _HTML_STRIP_WITH_CONTENT_TAGS:
            self._skip_stack.append(lower)
            return
        if self._skip_stack:
            return
        # Inside <svg>/<math>, HTML5 parses tags inside <style>/<title>/<textarea>
        # as markup while Python's HTMLParser treats them as CDATA/RCDATA — drop them.
        if self._foreign_depth > 0 and lower in _HTML_FOREIGN_RAW_CONTENT_TAGS:
            self._skip_stack.append(lower)
            return
        if lower in _HTML_STRIP_VOID_TAGS:
            return
        if lower == "meta" and self._is_blocked_meta(attrs):
            return
        self._parts.append(f"<{lower}{self._filter_attrs(lower, attrs)}>")
        if lower == "html":
            self._seen_html_tag = True
        elif lower == "head" and self._before_head_eligible and not self._csp_injected:
            self._parts.append(_ADMIN_ARTIFACT_CSP_META_TAG)
            self._csp_injected = True
            self._before_head_eligible = False
        else:
            self._before_head_eligible = False
        if lower in _HTML_FOREIGN_CONTAINER_TAGS:
            self._foreign_depth += 1
        if lower == "style":
            self._in_style = True

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if self._skip_stack:
            return
        if (
            lower in _HTML_STRIP_WITH_CONTENT_TAGS
            or lower in _HTML_STRIP_VOID_TAGS
            or lower == "style"
            or (self._foreign_depth > 0 and lower in _HTML_FOREIGN_RAW_CONTENT_TAGS)
        ):
            return
        if lower == "meta" and self._is_blocked_meta(attrs):
            return
        self._parts.append(f"<{lower}{self._filter_attrs(lower, attrs)} />")
        if lower == "html":
            self._seen_html_tag = True
        else:
            self._before_head_eligible = False

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if self._skip_stack:
            if lower in self._skip_stack:
                while self._skip_stack:
                    if self._skip_stack.pop() == lower:
                        break
            return
        if lower in _HTML_STRIP_WITH_CONTENT_TAGS or lower in _HTML_STRIP_VOID_TAGS:
            return
        if lower == "style":
            self._in_style = False
        if lower in _HTML_FOREIGN_CONTAINER_TAGS and self._foreign_depth > 0:
            self._foreign_depth -= 1
        self._parts.append(f"</{lower}>")

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if data.strip():
            self._before_head_eligible = False
        if self._in_style:
            data = _sanitize_inline_css(data).replace("<", r"\3c ")
        self._parts.append(data)

    def handle_entityref(self, name: str) -> None:
        if self._skip_stack:
            return
        self._before_head_eligible = False
        self._parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._skip_stack:
            return
        self._before_head_eligible = False
        self._parts.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        if self._skip_stack:
            return
        self._parts.append(f"<!--{data}-->")

    def render(self) -> str:
        if not self._csp_injected:
            insert_at = self._doctype_end_idx or 0
            self._parts.insert(insert_at, _ADMIN_ARTIFACT_CSP_META_TAG)
        return "".join(self._parts)


def _sanitize_admin_report_html(raw_html: str) -> str:
    """Sanitize an admin chat HTML report before saving it to disk (#606)."""
    parser = _AdminReportHTMLSanitizer()
    parser.feed(raw_html)
    parser.close()
    return parser.render()


class SaveArtifactRequest(BaseModel):
    html_content: str = Field(..., min_length=1, max_length=5_000_000)
    filename: str = Field(..., min_length=1, max_length=255)


@app.post("/api/admin-chat/artifacts", operation_id="saveAdminChatArtifact")
async def save_admin_chat_artifact(
    body: SaveArtifactRequest,
    request: Request,
) -> dict[str, Any]:
    """Save an HTML report artifact from admin chat. Returns a download URL."""
    _require_admin(request)
    username = auth_principal.get_principal(request).username
    ok, owner_id = await _resolve_admin_artifacts_owner_id(username)
    if not ok:
        raise HTTPException(status_code=403, detail="Admin access required")

    # Sanitize filename — strip path separators, keep only the basename
    from rootcoz.temp_paths import sanitize_path_part

    safe_filename = sanitize_path_part(body.filename).strip()
    if not safe_filename:
        raise HTTPException(status_code=422, detail="Invalid filename")
    # Ensure .html extension
    if not safe_filename.endswith(".html"):
        safe_filename += ".html"

    sanitized_html = await asyncio.to_thread(
        _sanitize_admin_report_html, body.html_content
    )

    artifact_id = str(uuid.uuid4())

    async def _write_artifact() -> None:
        artifacts_dir = _get_admin_artifacts_dir(username, owner_id=owner_id)
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        artifacts_dir.chmod(0o700)
        artifact_path = artifacts_dir / f"{artifact_id}.html"
        try:
            await asyncio.to_thread(
                artifact_path.write_text, sanitized_html, encoding="utf-8"
            )
        except OSError as exc:
            logger.exception("Failed to save artifact")
            raise HTTPException(
                status_code=500, detail="Failed to save artifact"
            ) from exc

    if owner_id is not None:
        async with _hold_attachment_scope_locks(f"owner:{owner_id}"):
            if not await storage.user_id_exists(owner_id):
                raise HTTPException(status_code=403, detail="Admin access required")
            await _write_artifact()
    else:
        await _write_artifact()

    logger.info(
        "Admin chat: saved artifact %s (%d chars, sanitized=%d chars) for %s",
        artifact_id,
        len(body.html_content),
        len(sanitized_html),
        username,
    )

    return {
        "artifact_id": artifact_id,
        "download_url": f"/api/admin-chat/artifacts/{artifact_id}",
        "filename": safe_filename,
    }


@app.get("/api/admin-chat/artifacts/{artifact_id}", operation_id="getAdminChatArtifact")
async def get_admin_chat_artifact(
    artifact_id: str,
    request: Request,
) -> Response:
    """Download an admin chat HTML report artifact."""
    _require_admin(request)
    username = auth_principal.get_principal(request).username

    # Validate artifact_id is a valid UUID to prevent path traversal
    try:
        uuid.UUID(artifact_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Artifact not found")

    ok, owner_id = await _resolve_admin_artifacts_owner_id(username)
    if not ok:
        raise HTTPException(status_code=404, detail="Artifact not found")

    artifacts_dir = _get_admin_artifacts_dir(username, owner_id=owner_id)
    artifact_path = (artifacts_dir / f"{artifact_id}.html").resolve()
    # Belt-and-suspenders: ensure resolved path stays under the artifacts dir
    if not artifact_path.is_relative_to(artifacts_dir.resolve()):
        raise HTTPException(status_code=404, detail="Artifact not found")
    if not artifact_path.exists():
        raise HTTPException(status_code=404, detail="Artifact not found")

    try:
        content = await asyncio.to_thread(artifact_path.read_text, encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logger.exception("Failed to read artifact %s", artifact_id)
        raise HTTPException(status_code=500, detail="Failed to read artifact") from exc

    download_filename = f"report-{artifact_id[:8]}.html"

    return Response(
        content=content,
        media_type="text/html",
        headers={
            "Content-Disposition": f'attachment; filename="{download_filename}"',
            "Content-Security-Policy": _ADMIN_ARTIFACT_HTTP_CSP,
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.delete("/api/admin/chat", operation_id="clearAdminChatHistory")
async def clear_admin_chat_history(request: Request) -> dict[str, Any]:
    """Clear admin chat messages for the current user."""
    _require_admin(request)
    return await _chat_runtime.clear_history(
        _admin_chat_adapter(),
        username=auth_principal.get_principal(request).username,
        if_match=lambda: request.headers.get("if-match", ""),
    )


# SPA catch-all routes — must be AFTER all API routes
@app.get("/login", include_in_schema=False)
async def serve_spa_known_routes() -> HTMLResponse:
    """Serve the React SPA for known frontend routes."""
    return _serve_spa()


@app.get("/{path:path}", include_in_schema=False)
async def serve_frontend_catchall(request: Request, path: str) -> HTMLResponse:
    """Catch-all: serve the React SPA for any unmatched route."""
    if path == "api" or path.startswith("api/"):
        raise HTTPException(status_code=404, detail="Not found")
    accept = request.headers.get("accept", "")
    if "text/html" not in accept or "application/json" in accept:
        raise HTTPException(status_code=404, detail="Not found")
    return _serve_spa()


def run() -> None:
    """Entry point for the CLI."""
    reload = os.getenv("DEV_MODE", os.getenv("DEBUG", "")).lower() == "true"
    uvicorn.run("rootcoz.main:app", host="0.0.0.0", port=APP_PORT, reload=reload)
