# Backend architecture reference

Read before adding or moving a backend module, or changing how results are analyzed, stored, streamed or logged.

## Backend Module Layout

```text
src/rootcoz/
  engine/                   # CI-agnostic analysis core
    core.py                 # Failure grouping, AI orchestration (per-group with agent
                            # system_prompt + cross-failure detection), prompt building,
                            # JSON response parsing, deduplication. Has ZERO knowledge
                            # of any specific CI system.
    chat.py                 # Chat engine: workspace, AI session, prompt builder
    chat_runtime.py         # Unified chat runtime: session lifecycle, locks, barriers,
                            # aborts, prep handshakes, delta streaming, unified turn loop
                            # (JobChatAdapter & AdminChatAdapter)
  sources/                  # CI source plugins (data fetching)
    base.py                 # CISource ABC, CISourceResult, WorkspaceFile, and shared workspace setup helpers
    jenkins_source.py       # Jenkins plugin: JenkinsSource, analyze_job, analyze_child_job,
                            # wait_for_jenkins_completion, Jenkins helpers (handle_jenkins_exception, extract_*, etc.)
    file_source.py          # JUnit XML plugin: FileSource
    raw_source.py           # Raw failure list plugin: RawSource
    prow_source.py          # Prow CI plugin: ProwSource (GCS artifacts)
    chat_workspace.py       # CI-source chat workspace population dispatcher
    prow_validation.py      # Re-export shim of rootcoz.prow_validation for plugin imports
    registry.py             # CI source plugin registry: analysis_type → CISource class mapping
  exporters/                # Exporter plugins (push results to external systems)
    base.py                 # Exporter ABC, ExportContext, ExporterResult, ExporterPrerequisiteError
    reportportal.py         # Report Portal exporter: ReportPortalClient
    datadog.py              # Datadog events exporter: DatadogExporter
    greenwave_exporter.py   # Greenwave / WaiverDB exporter: GreenwaveExporter (WaiverDB-only)
    greenwave_auth.py       # Greenwave auth strategies: build_greenwave_auth for the mode
                            # selected by DB-only greenwave_auth_mode — 7 modes including
                            # `sso` (the caller's own Red Hat SSO browser-session OIDC
                            # token, with optional RFC 8693 `GREENWAVE_SSO_AUDIENCE`
                            # exchange for WaiverDB). Stays a pure, storage-free strategy
                            # builder: delegated browser-session token refresh and the
                            # RFC 8693 audience exchange live in auth/sso/tokens.py, never
                            # here; required-field and UI visibility metadata live in
                            # config.greenwave_method_missing_fields and
                            # settings_registry.SETTING_VISIBLE_WHEN
  auth/                     # Authentication strategies & deep identity/SSO modules
    base.py                 # AuthStrategy ABC, AuthContext, AuthIdentity, AuthSideEffects,
                            # cookie names + read/set/clear helpers, reserved admin username,
                            # bootstrap-admin check, role/admin and session→identity mapping
    principal.py            # Typed Principal, explicit PUBLIC_EXACT_PATHS/PUBLIC_ROUTE_PATTERNS
                            # contract, authenticate_request, grant guards (require_* /
                            # check_allow_list), live admin SSE re-authorization & epoch polling
    lifecycle.py            # Atomic user deletion/revocation orchestration (lock, marker,
                            # DB purge, attachment/artifact cleanup, AI session revocation)
    registry.py             # AUTH_CHAIN, build_chain, resolve_auth, resolve_identity, may_replace
    session.py              # rootcoz_session cookie + sliding-window renewal
    api_key.py              # Authorization: Bearer (ADMIN_KEY, user key, session token)
    proxy.py                # X-Forwarded-User under TRUST_PROXY_HEADERS + /login redirect
    password.py             # POST /api/auth/login credential verification (not in the chain)
    approval.py             # status-gate decisions: pending/rejected body, account-block
                            # reason, account_eligibility_refusal; refusal applied by main/flows
    identity.py             # SSO claims → local account: link by (provider, subject) only;
                            # translates typed IdentityStorageError into AuthError
    sso/                    # SSO providers + deep flow orchestration: base.py (SSOProvider ABC,
                            # AuthError, ClaimSet), http.py, oidc.py, google.py, github.py,
                            # openshift.py, redhat.py, state.py, flows.py (browser login/link,
                            # ticket lifecycle, unlink, device flow, IdP logout), tokens.py
                            # (delegated Red Hat SSO browser-session token refresh under a
                            # per-session lock + RFC 8693 audience exchange), __init__.py
  sso_store.py              # SSO persistence (user_identities, sso_device_codes, sso_link_tickets),
                            # typed IdentityStorageError hierarchy & DeviceCodeExchangeResult
                            # (re-exported on storage.py; zero imports of auth/ or config/)
  prow_validation.py        # Canonical Prow validators (+ URL helper re-exports for compatibility)
  url_utils.py              # Cross-cutting URL helpers: HTTP(S) sanitization (userinfo, href)
                            # and the navigation-safety predicate shared by the SSO logout path
  main.py                   # FastAPI app, unified POST /analyze endpoint, background tasks
  xml_enrichment.py          # JUnit XML parsing: extract_all_tests_from_xml (pass/skip/fail),
                            # extract_failures_from_xml/extract_test_failures wrappers,
                            # apply_analysis_to_xml, build_enriched_xml
  models.py                 # Pydantic request/response models (BaseTestEntry, FailedTest, etc.)
  config.py                 # Settings (env vars)
  settings_registry.py      # Single-source Server Settings registry: SettingSpec descriptors,
                            # SSO provider setting derivation, validation, masking, export/import,
                            # and write/persist/reset/runtime-hook lifecycle
  storage.py                # SQLite persistence (includes test_entries table)
  agents/                    # Built-in pi agents (e.g. test-analyzer) copied to workspace .pi/agents/
  ai_client.py              # AI provider constants and usage recording setup
  sidecar-helper/            # Pi SDK sidecar service (Node.js/TypeScript)
    src/server.ts           # Thin wrapper calling @myk-org/pi-sidecar startSidecar()
  cli/                      # CLI client (rootcoz command)
  transcripts.py           # pi-sidecar session transcript access: dir constant,
                            # UUID session-id gate (traversal-safe), env bridge
                            # for RECORD_TRANSCRIPTS, read-only listing
  peer_analysis.py          # Multi-AI peer debate loop
  gitlab.py                 # Shared GitLab helpers: token probe, repo URL parsing, issue operations
  pr_creation.py            # Two-phase GitHub PR / GitLab MR engine: read-only prepare_* and
                            # caller-token write create_*
  ...                       # Other modules (jira, github_issues, monitoring, etc.)
```

## Dependency direction

**Dependency direction:** `main` → `sources/` + `engine/` + `exporters/` + `auth/`. `sources/` → `engine/`. `auth/` → `storage` + `config` + `encryption` + `url_utils` + `sso_providers` + `fastapi` + package logging only, and does **not** import `main` (main imports it). Those three shared modules are there because the two things a credential strategy cannot sensibly re-implement are reading a stored secret (the provider client secrets at rest) and validating a URL before it is fetched or handed to a browser — each already has exactly one implementation, in `encryption.py` and `url_utils.py`, and a second copy inside `auth/` is the duplication this rule exists to prevent. `sso_providers.py` holds the provider-name tuple both `auth/` and storage validate against. `engine/` does NOT import `sources/` or `exporters/`. `engine/core.py` has a lazy import of `peer_analysis` (only when `peer_ai_configs` is set). Adding a new CI plugin means adding a file under `sources/` and registering it in `sources/registry.py`. Adding a new exporter means adding a file under `exporters/` and updating `_create_exporter()` in `main.py`. Adding a new auth mechanism means adding a strategy module under `auth/` and registering it in `auth/registry.AUTH_CHAIN` — the approval gate stays in `auth/approval.py`, never in a strategy. `engine/core.py` stays untouched.

## Streams, reports and result fields

- **Real-time updates**: Server-Sent Events (SSE) push real-time updates to the frontend. A polling fallback activates after sending a chat message if the SSE connection is dead, and cancels once SSE delivers an event. Backend broadcasts via per-connection `asyncio.Event` objects, except the two chat streams: those use the payload-carrying `_PayloadBroadcast` path (`_chat_deltas`, one channel per `(job_id, username)`), so one connection carries both the `chat-changed` notice and `chat-delta` fragments of the answer as it is written. Available SSE streams:
  - `/api/navbar/stream` — navbar badge counts (active analyses, unread mentions, pending approvals for admins)
  - `/api/stream?topics=navbar` — multiplexed stream (`SSEProvider`); emits `navbar:active-count`, `navbar:unread-count` and, for admins, `navbar:pending-count`
  - `/api/dashboard/stream` — dashboard job list changes
  - `/api/results/{job_id}/stream` — per-job status changes
  - `/api/results/{job_id}/comments/stream` — per-job comment changes
  - `/api/admin/token-usage/stream` — token usage data changes (admin only)
  - `/api/chat/{job_id}/stream` — per-job chat changes: `chat-changed` (`data: refresh`, or `{"dropped": N}` for a slow subscriber) plus `chat-delta` (`{"id": <assistant message id>, "delta": "<fragment>"}`) carrying the answer as it is written. Fragments are display-only and never stored
  - `/api/admin/chat/stream` — the same two frames for admin chat
  - `/api/admin/logs/stream` — real-time server log tailing (admin only)
- **Reports API**: Analytics endpoints for aggregated metrics (requires admin **or** `can_view_reports`):
  - `GET /api/reports/totals?team=&tier=&version=&from=&to=` — total jobs, failures, reviewed with per-job detail list
  - `GET /api/reports/classification-overrides?...` — user classification overrides grouped by from→to transition
  - `GET /api/reports/issues-created?...` — GitHub/GitLab/Jira issues created from analysis results
- **Sparse result fields**: `GET /results/{job_id}?fields=status,result.summary,...` returns only allowlisted paths (full values, never truncated). Omit `fields` for the full response. Discover paths via `GET /api/results/fields` (CLI: `rootcoz results fields`) or pass `--fields` to `rootcoz results show`. Allowlist and filter helper live in `result_fields.py`.

## Test Entries & Zero-Failure Fast Path

All test outcomes (passed, skipped, failed) are stored in the `test_entries` table with `child_job_name`/`child_build_number` scoping. Counts are cached in `result_json` for dashboard display. The `BaseTestEntry` model (base class of `FailedTest`) provides the shared `test_name`/`duration`/`status` fields.

- **Paginated API**: `GET /api/results/{job_id}/tests?status=passed&status=skipped&offset=0&limit=50` (viewer+ auth, CLI: `rootcoz results tests`)
- **Zero-failure fast path**: When `CISourceResult.skip_analysis=True` (e.g. Jenkins SUCCESS, file with no failures), the pipeline skips AI analysis, repo cloning, and workspace setup. Test entries are still saved and counts cached. Metadata assignment, SSE notifications, and auth enforcement still apply.
- **Submit vs Analyze**: `POST /submit` (`rootcoz submit`) runs the same CI ingest as `POST /analyze` then stops before clone/AI (`analysis_state=submitted`). `POST /results/{job_id}/analyze` (`rootcoz results analyze`) runs the AI pipeline in place. Existing jobs backfill to `analyzed`. Submit does not require AI config.
- **Jenkins FAILURE/UNSTABLE/ABORTED with empty test report**: NOT fast path — console-only analysis runs (preserves existing behavior).

## Failure Deduplication

When multiple tests fail with the same error:
1. Failures are grouped by error signature (SHA-256 hash of normalized error + stack trace)
2. One `call_ai_once` per unique error with `test-analyzer` agent as system_prompt (cross-failure patterns detected in a final pass)
3. Analysis is applied to all failures with matching signature
4. Signatures are normalized before hashing (timestamps, UUIDs, pod name suffixes, build numbers stripped)

## Auto-Review

After any completed analysis, each failure is checked against previous analyses of the same `job_name` for the same `test_name`. If the signatures match **and the previous failure was reviewed by a human** (not auto-reviewed by `rootcoz-ai`), the failure is auto-reviewed (marked reviewed by `rootcoz-ai`). This human-review gate prevents auto-review chains from cascading indefinitely without human validation. The auto-review comment includes a clickable link to the previous job when `PUBLIC_BASE_URL` is set.

Signature comparison goes through `storage.signatures_match()`, never a raw column comparison. Failures carry two hashes: `error_signature` is the frozen **anchor** (the pre-v2 normalization rules, written once and never rewritten — every row ever stored carries it), and `error_signature_v2` is the **current-rules** hash used for grouping. Rows written before the v2 rules exist have no v2 hash. Matching is over both columns of both rows, so a failure analysed today still matches its own history from before the rules changed. Changing the rules never requires rewriting stored rows: there is no backfill, and there is no deploy boundary where old and new stop matching (for pre-#799 v2 rows whose stored `error`/`stack_trace` contained slash-format timestamps, `storage.resolve_historical_v2_signatures()` recomputes the candidate's current v2 hash on demand during auto-review and override carry-forward without mutating any stored table). Use `storage.resolve_signature(row)` when a single canonical signature is needed (grouping/dedup keys, labels). `signatures_match()` is hashes only and is the universal comparison. The one wider rule — the same normalized message as a last resort, for a pre-v2 history row meeting a noisier rerun — belongs to `storage.previous_analysis_matches()` and to the history lookup alone, because a human confirms that chain on the report while every other match is a decision nobody sees.

## AI System Identity

`rootcoz-ai` is the reserved system identity for all AI-originated actions (auto-review, classification). The identity string is defined as `AI_SYSTEM_USERNAME` in `storage.py` — all code must use this constant instead of hardcoding the string. It is blocked from user registration. The `POST /history/classify` endpoint attributes classifications to `created_by = "rootcoz-ai"` only when both `source="ai"` is sent in the request body and the request authenticates with a server-minted AI analysis session (`sessions.is_ai_session = 1`, exposed on `request.state.is_ai_session`); non-AI callers sending `source="ai"` are attributed to `request.state.username`, visible immediately, and audited. A backend guard prevents AI from overriding user classifications.

## Logging

Uses `python-simple-logger`, through one factory: `get_child_logger(__name__)`. It sets `NOTSET`
so the `rootcoz` parent logger is the single level authority (#347), and `propagate=False` exactly
as `simple_logger` builds it.
- INFO: Milestones (job started, AI calls, completed)
- DEBUG: Detailed operations (response lengths, extracted data)
- Configured via `LOG_LEVEL`, overridable by the `log_level` Server Setting.

The server enables **one** shared file handler (`logging_context.enable_log_file()`, called once
from `rootcoz.main`'s module body); every module logger receives that same instance, so a module's
records reach both the console (stderr), `<data dir>/logs/rootcoz.log` and the
`/api/admin/logs/stream` SSE feed, with identical text and the `[job_id=…][user=…]` prefix
(`[user=…]` alone on authenticated non-job requests; no tag on unauthenticated or background
lines). Both filters strip `[`, `]`, whitespace and control characters from the tag text when the
line is rendered, so a job id or username cannot forge a tag or split a line. Never pass `filename=` to a module logger, never create a second handler,
and never install a second formatter — the file is not a parallel logging pipeline. The CLI and the
test suite never enable it.

The file is bounded, permission-hardened and floor-guarded on whichever filesystem holds the data
directory (#481). The budget is **1 %** of that filesystem's capacity split over a derived backup
count, capped at the historical 100 MiB per file x 21 files, and derived from capacity rather than
free space so filling the disk cannot rotate away the evidence. Free space below 5 % (clamped to
32 MiB…512 MiB) pauses file logging with one root-level WARNING and one INFO on recovery — the
console keeps flowing, and a failing probe fails open. `logs/` is created `0770` and the file
`0660` on **every** open (rollovers re-create it), because group-write is what survives a restart
under a different UID. `log_max_bytes`, `log_backup_count` and `log_min_free_bytes` tune the three
numbers, `0` means "derive", and `main._apply_log_file_settings()` rebuilds the handler at runtime.
