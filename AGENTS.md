# Project Coding Principles

## Data Integrity

- Never truncate data arbitrarily (no `[:100]` or `[:2000]` slicing)
- Preserve full information; let consumers handle their own limits

## No Dead Code

- Use everything you create: imports, variables, clones, instantiations
- Remove unused code rather than leaving it dormant

## No Duplicate Code — MANDATORY

**ZERO tolerance for duplicate code. This is a hard rule, not a guideline.**

- If the same logic exists in 2+ places, it is a BUG. Extract it immediately.
- Before writing ANY code, search for existing helpers that do the same thing. Reuse first.
- This applies to ALL code: Python, JavaScript, CSS, HTML templates, SQL queries.
- Shared React components → extract to `components/shared/` or `components/ui/`
- Shared TypeScript logic → extract to `lib/` utilities
- Shared Python logic → extract functions, base classes, or mixins
- Copy-paste is NEVER acceptable. Not even "just this once." Not even "it's small."
- Every PR review will check for duplication. Duplicates found = code rejected.

## Testing — MANDATORY

**`tox` must pass before every commit. No exceptions.** Requires [Helm 3](https://helm.sh/docs/intro/install/) for the `chart` environment.

Run all tests:

```bash
uvx --with tox-uv tox
```

This runs all three environments:
- `backend` — Python tests via `uv run pytest tests/ -q`
- `frontend` — Frontend build (`vite build`) + Vitest tests (`npm test`)
- `chart` — Helm lint + template smoke tests (auto-installs Helm 3 if missing)

Individual environments:

```bash
uvx --with tox-uv tox -e backend    # Python only
uvx --with tox-uv tox -e frontend   # Frontend only
uvx --with tox-uv tox -e chart      # Helm chart only
```

### End-to-end means the real product (MANDATORY)

**An e2e test exercises the real product on a running instance, not a mock of it.** For a **UI path** that means a real browser driving the real UI — not jsdom, not Testing Library, not Vitest, not a unit suite. For an **API-only change** the e2e step is a real request against a running instance; `curl` is the tool, there is no UI to drive, and no screenshot is expected.

- `tox -e backend`, `tox -e frontend`, `tox -e chart` and `prek` are **suites**. They prove the code compiles and its contracts hold — never that a behaviour works.
- Every e2e claim carries the evidence its path produces: **UI path** — the URL, the clicks, a screenshot, and the console/network errors; **API path** — the exact request (method, URL, status) and the response body. Capture with credentials trimmed.
- Verdicts are `pass` / `fail` / `blocked`; a `blocked` names the exact request or URL that failed.
- **"Covered by unit tests" is not an acceptable reason** to skip e2e. An undeployed branch is verified by running that branch's own dev server or API from its worktree on a free port — never by restarting the maintainer's container.

## Smart Context Management

- Prefer structured data (test reports, APIs) over raw logs
- When raw data is necessary, extract relevant content (errors, failures, warnings) instead of full dumps

## Parallel Execution

- Run independent, stateless operations in parallel
- Handle failures gracefully: one failure should not crash all parallel tasks
- Capture exceptions and continue processing

## File Handling

- Preserve user edits when modifying files
- Add missing elements rather than replacing entire content
- Never overwrite user customizations

## Communication

- Explain data flow through the system, not just variable locations
- Show how components connect and interact

## Architecture Rules

### Product Generality (MANDATORY)

**rootcoz is a container product, not one deployment.** It runs with an OpenShift PVC, a Docker Compose volume, a bind mount, or a plain directory; against Jenkins, Prow, JUnit XML, or a raw failure list; on a single node or behind a proxy. A rule written for one of those is a bug in the product.

- **An issue names one environment because that is the reporter's environment — it is evidence of a need, not the specification.** Restate the requirement as the capability behind it, and name the reporter-specific details as incidental. If the two cannot be separated, ask the maintainer instead of guessing.
- **Name by capability, not by one deployment's backend**: `rootcoz_data_*`, "the data directory" — never `rootcoz_pvc_*` or `/data`, unless it is literally the path.
- **The worked example, as the failure it was:** #405 asked for "PVC usage". The first implementation shipped `rootcoz_pvc_used_bytes` on a probe that measures whatever filesystem holds the data directory — so Docker-volume, bind-mount and plain-directory deployments were told by the metric name that they were unsupported.

### Tech Stack

- **Backend**: Python + FastAPI + SQLite (aiosqlite)
- **Frontend**: Vite + React 19 + TypeScript + Tailwind CSS + shadcn/ui (in `/frontend/`)
- **AI Integration**: Pi SDK sidecar — Node.js service wrapping the Pi coding agent SDK. Provides Claude (via Vertex or Anthropic API), Gemini (via Google API), and other native API or custom providers discovered by pi-sidecar. No bash in analysis/chat tool lists. `AI_PROVIDER` env var selects a provider (`claude`, `gemini`, or any exact sidecar provider ID).
- **CLI**: `rootcoz` CLI tool for querying the API — run `rootcoz --help` for available commands. Sub-commands include `results`, `history`, `comments`, `classifications`, `metadata`, `failure`, `chat`, `reports`, `config`, `auth`, `admin`, `admin-chat`

### Backend Module Layout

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
    greenwave_policies.py   # Read-only Greenwave `/policies` and `/decision` auto-discovery:
                            # `inspect_greenwave_policies`, `suggest_greenwave_testcases`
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
  ...                       # Other modules (jira, github_issues, monitoring, etc.)
```

**Dependency direction:** `main` → `sources/` + `engine/` + `exporters/` + `auth/`. `sources/` → `engine/`. `auth/` → `storage` + `config` + `encryption` + `url_utils` + `sso_providers` + `fastapi` + package logging only, and does **not** import `main` (main imports it). Those three shared modules are there because the two things a credential strategy cannot sensibly re-implement are reading a stored secret (the provider client secrets at rest) and validating a URL before it is fetched or handed to a browser — each already has exactly one implementation, in `encryption.py` and `url_utils.py`, and a second copy inside `auth/` is the duplication this rule exists to prevent. `sso_providers.py` holds the provider-name tuple both `auth/` and storage validate against. `engine/` does NOT import `sources/` or `exporters/`. `engine/core.py` has a lazy import of `peer_analysis` (only when `peer_ai_configs` is set). Adding a new CI plugin means adding a file under `sources/` and registering it in `sources/registry.py`. Adding a new exporter means adding a file under `exporters/` and updating `_create_exporter()` in `main.py`. Adding a new auth mechanism means adding a strategy module under `auth/` and registering it in `auth/registry.AUTH_CHAIN` — the approval gate stays in `auth/approval.py`, never in a strategy. `engine/core.py` stays untouched.

### Frontend Patterns

- **Theming**: All colors come from `frontend/src/theme.css` design tokens (`surface-*`, `border-*`, `text-*`, `signal-*`, `glow-*`) — NEVER hard-code `white/`/`black/` alpha classes or hex colors in components. Use/extend the `components/ui/*` primitives (Input, Select, Button, …) so every consumer inherits the theme; single-line controls (inputs, select triggers, filter pills) are **square** — `h-9 rounded-md border-border-default bg-surface-elevated hover:bg-surface-hover` — matching buttons, and the class comes from **one shared source** (`CONTROL_CLASS` in the ui primitives) that every page-local filter control also consumes: a control must never look different from a button beside it, and no page may hand-roll its own radius/border. Badges and status dots stay round; they are not controls. Intentional exceptions: `text-white` on signal-colored backgrounds, and `bg-black/60` overlays. The app has two themes: dark (default, tokens in `@theme`) and light (`html[data-theme='light']` override block in the same file). When adding a NEW token, you MUST add both the dark value and the light override — a token without a light override silently stays dark. The active theme is set pre-paint by the inline script in `frontend/index.html` (localStorage `rootcoz-theme`, falling back to `prefers-color-scheme`) and toggled by `ThemeToggle` in the header.
- **State**: Page-scoped `useReducer` (e.g., `ReportContext` for the report page) — each page owns its own context; do NOT introduce global state (Redux, Zustand, etc.)
- **URL state persistence**: User-selectable view, filter, scope, tab, grouping, search, and pagination controls across UI pages persist in URL search params through the shared allowlist-validating helpers (`readEnumParam`, `readPositiveIntParam`, `readDateParam`, `readBoolParam`, `readStringParam`, `patchSearchParams`, `useUrlTextParam`) in `frontend/src/lib/urlState.ts` and `parsePageSize` in `frontend/src/lib/pageParams.ts`, omitting default values and falling back safely on invalid params (never storing secrets or raw XML in URLs).
- **API**: Centralized `api.get/post/put/delete` wrapper in `lib/api.ts` — do NOT use raw `fetch` calls
- **SSO identity rule**: an external identity is linked by `(provider, subject)` only — the username is **never** used to find an account (a local `ruthn` and an IdP `rnetser` can be the same person; two people can both be `ruth`). An unlinked first login creates nothing: the callback mints a one-time ticket and hands it over in the `#sso_ticket=…` URL **fragment** (a fragment never reaches the server, an access log or a `Referer`; the screen reads it and `POST`s it to `/api/auth/sso/ticket`, never a `GET`, because the ticket is a live credential), 10 min, single use, and the choice screen offers **claim an existing account** (its own username + API key, verified before the ticket is spent) or **create one** with a chosen name (register rules + `ALLOWED_USERS`; a taken name is never auto-suffixed).  Email is never used to merge accounts either. The CLI's device flow adds no second way in: a code grants nothing until a signed-in person approves it on `/login/device` (which shows the `client_name` the terminal reported, and never a token), approval records only *which account* (the bootstrap `admin`, which has no users row, included — the row is an extra, not the record), and the session is minted at redemption for that account — so an approval can never hand out a session issued for somebody else's login. Both approval routes are refused without a same-origin proof when the caller authenticates with an ambient credential (cookie, proxy header); a Bearer credential — how `rootcoz auth sso-approve` approves — cannot be attached by a page and needs no proof. Redemption returns a **session token** (bounded by `SESSION_TTL_HOURS`, invalidated account-wide by key rotation or account disable), never an API key: rotating the caller's only key on a login command would silently break every other machine they use. The poll interval is enforced server-side (`slow_down`), because the client's promise is not a control. The address **domain** is used for exactly one thing: the optional `SSO_ALLOWED_DOMAINS` allow-list (comma-separated, subdomain-aware, checked on every SSO login before the lookup, so revoking a domain also cuts off an already-linked account; it is admission only, never a role or approval grant; while set it also refuses a login whose address is missing or neither positively verified (the provider asserts `email_verified` as `true`) nor authoritative (only the deployment's IdP or cluster admin can write it — how an OpenShift identity is admitted, since its cluster publishes no `email_verified` claim); API-key/`ADMIN_KEY` logins are untouched). Linking is the same identity rule in the other direction: a signed-in account attaches a provider identity through `/api/auth/sso/{provider}/login?mode=link`, where the mode is sealed into the attempt (so the callback acts on what was started, not on what the query string says now), the flow never creates or claims an account, and an identity already held by a different account is refused without naming it. The **last** sign-in method cannot be removed from a **keyless** account, by its owner or by an admin: an account created through a trusted proxy or SSO may never have been shown its API key, so unlinking the only identity from a keyless account is a lockout. When the account **does** hold a local API key (`api_key_hash IS NOT NULL`), unlinking the sole SSO provider is allowed because local username + API-key login remains; both the UI and the CLI explicitly prompt/warn before removing the last SSO provider so the user confirms they still hold their API key (or rotates it first). Disabling is how access is cut for keyless accounts. Its refusals are audited with provider and reason but **not** the address — not even the domain — because `details` carries identity and reason codes, not contact data. Linking writes a credential onto an account, so `ALLOWED_USERS` bounds it on **both** link paths — the credential-verified ticket route and a live browser callback — through one shared check, so an account removed from the list cannot add a sign-in method by either. The identity itself comes only from a verified **ID token**, and which providers that means is a decision, not a gap: **Google** and **Red Hat SSO** sign in through OIDC (discovery pinned to the configured issuer; ID token verified against the issuer's JWKS with the algorithm pinned to RS256; `iss`, `aud`, `azp`, `exp`, `iat` and `nonce` each checked; a token response carrying no `id_token` is refused rather than downgraded, because the userinfo endpoint is authenticated by the access token alone — no signature, no nonce — so a token replayed from another attempt would pass as this one). **GitHub** is OAuth 2.0 (`/user` + `/user/emails`), and **OpenShift** is deliberately OAuth 2.0 too: its cluster publishes OAuth 2.0 metadata with no JWKS and no `id_token`, and the account exists only on the cluster API server (`user.openshift.io/v1/users/~`), reached with the opaque access token the OAuth server issued — requiring OIDC there would not harden that login, it would remove the provider. A provider that cannot mint an ID token gets its own module, never a weaker path through the OIDC one. The session minted at redemption carries the rights the account's **row** holds at that moment, read inside the exchange transaction, so a demotion — which also invalidates sessions — wins over a code approved before it.
- **User identification**: Session-based — all users must register (auto-generated API key) and log in (username + API key → session cookie). The `rootcoz_username` cookie is set for display, but authentication is enforced via `rootcoz_session` cookie or Bearer token. When `TRUST_PROXY_HEADERS` is enabled, trusted `X-Forwarded-User` satisfies authentication without registration — and the first such request **provisions** the row (`created_via='proxy'`, `DEFAULT_USER_ROLE`, `pending` while `REQUIRE_APPROVAL` is on and `active` when it is off, audited as `auth.proxy_provisioned`), because approval is the admission gate for a proxy-vouched account too: the proxy proves identity, never the right to act.
- **Auth roles & permissions**:
  - Four roles: `viewer`, `reviewer`, `operator`, `admin`. A bootstrap `admin` superuser (via `ADMIN_KEY` env var) always exists outside the DB. `DEFAULT_USER_ROLE` env var controls the default role for new registrations (default: `reviewer`).
  - All API endpoints require authentication except public paths (`/login`, `/login/device` (the CLI approval page — the page only), `/health`, `/api/health`, `/api/auth/register`, `/api/auth/login`, `/api/auth/logout` (a stale cookie must still be able to end the provider's session; the route acts only on the caller's own session cookie), `/api/auth/needs-key`, `/api/auth/pending-status`, `/api/releases/latest`, `/metrics`, `/pending`, `/favicon.ico`, `/favicon.svg`, `/sw.js`, `/openapi.json`, `/docs`, `/redoc`), plus the SSO surfaces that must be reachable while anonymous: `/api/auth/sso/providers`, `/api/auth/sso/{provider}/login|callback` (matched by the exact route shape — an authenticated endpoint added under `/api/auth/sso/` is not public and must not be given that shape) the choice-screen routes `/api/auth/sso/ticket`, `/api/auth/sso/create` and `/api/auth/sso/link`, whose credential is the one-time ticket itself, and the CLI device flow's `/api/auth/sso/device/start` and `/api/auth/sso/device/poll`, whose credential is the device code the client polls with (device **approval** — `/api/auth/sso/device/approve` and `/api/auth/sso/device/approve/lookup` — is authenticated and deliberately not public). `tests/test_public_routes.py` asserts this list against `_PUBLIC_PATHS` and `docs/api-reference.md`, so a route cannot change its auth posture without one of the three failing. `/api/releases/latest` is intentionally public — it only proxies GitHub release metadata (version, changelog) with no sensitive data. `/openapi.json`, `/docs`, and `/redoc` are public so API consumers can discover the schema without auth.
  - CORS preflight (OPTIONS) requests bypass authentication on all endpoints.
  - **Viewers** can: view jobs/results only. Cannot chat, comment, re-analyze, or modify anything.
  - **Reviewers** can: everything viewers can, plus chat about jobs, comment on jobs, register, login, rotate their own API key, manage their own tracker tokens.
  - **Operators** can: everything reviewers can, plus submit NEW analyses (`POST /analyze` or ingest-only `POST /submit`), re-analyze any job, delete their own jobs.
  - **Admins** can: everything operators can, plus delete any job, rotate any user's key (`POST /api/admin/users/{username}/rotate-key`), create/delete users, change user roles, manage `can_view_reports`, access admin-only endpoints (`/api/admin/*`). Admins always have reports access.
  - **`can_use_server_providers`** (DB flag, default false, orthogonal to role): when true, the user may send analyses and chat using the server's stored AI credentials instead of their own. Same reload-per-request and admin-implies-`True` semantics as `can_view_reports`. Managed via `PUT /api/admin/users/{username}/can-use-server-providers`, admin user create (`can_use_server_providers` in body), CLI `admin users create --can-use-server-providers` / `admin users set-can-use-server-providers`, and the admin UI (`Server providers` column). Gating the "Use server credentials" toggle.
  - **`ENABLE_FREE_MODELS`** (server setting, default false, Server Settings → AI, runtime toggle): when on, **all** users may use server credentials for admin-declared **free provider+model pairs** (a pair is always provider+model; "free" is an admin decision, never the catalog's cost fields). Bootstrap admin, role admins, and users with `can_use_server_providers` already have the superset. Effective access is exposed as `can_use_free_providers` on `GET /api/auth/me` / login. The free pair list lives in the `free_ai_models` table, managed via `GET`/`PUT /api/admin/free-models` (validated against the sidecar catalog at save time), CLI `admin models free-list` / `free-add` / `free-remove`, and the Server Settings → AI "Free AI models" card. Free models carry `free: true` on `GET /api/ai-models` entries and show a `Free` badge in model pickers.
  - **`can_view_reports`** (DB flag, default false, orthogonal to role): when true, the user may call `/api/reports/*`. Non-admins reload the flag from the users table on each request (so grants/revokes apply without session invalidation); admins have effective access (`True`) without depending on the stored column. Managed via `PUT /api/admin/users/{username}/can-view-reports`, admin user create (`can_view_reports` in body), CLI `admin users create --can-view-reports` / `admin users set-can-view-reports`, and the admin UI. Exposed on `request.state.can_view_reports`, `GET /api/auth/me`, and `POST /api/auth/login`.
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
  - `GET /api/reports/issues-created?...` — GitHub/Jira issues created from analysis results
- **Sparse result fields**: `GET /results/{job_id}?fields=status,result.summary,...` returns only allowlisted paths (full values, never truncated). Omit `fields` for the full response. Discover paths via `GET /api/results/fields` (CLI: `rootcoz results fields`) or pass `--fields` to `rootcoz results show`. Allowlist and filter helper live in `result_fields.py`.

### Server Settings Page

**Provider settings are declared, not listed.** An SSO provider names the `Settings` fields it reads (`settings_fields`) and which hold a secret (`sensitive_settings`) — `settings_registry.py` derives `SETTINGS_CATEGORIES["Auth & Security"]`, `SENSITIVE_SETTINGS`, `RESTART_REQUIRED_SETTINGS`, `FIELD_TO_SSO_PROVIDER`, SSO field whitespace stripping, and issuer/API URL validation directly from `auth.sso.PROVIDER_CLASSES` (`tests/test_sso_settings_metadata.py` and `tests/test_settings_registry.py` enforce the contract). Adding a provider requires one module under `auth/sso/`, an entry in `PROVIDER_CLASSES`, and its name in `sso_providers.SSO_PROVIDERS` — zero edits to `settings_registry.py`, `config.py` validators, or `main.py`.

Every **other** new environment variable added to `Settings` in `config.py` — i.e. anything not declared on an SSO provider, including deployment-wide SSO settings such as `SSO_ALLOWED_DOMAINS` and state/device TTLs — **MUST** be registered once as a `SettingSpec` in `src/rootcoz/settings_registry.py` (under `_RAW_CATEGORY_LAYOUT`):
1. Place its `SettingSpec` under the appropriate category tab (tab order is emitted to the frontend via `category_order`, so `ServerSettingsPage.tsx` needs no mirrored list)
2. Set `sensitive=True` if it contains passwords/tokens/keys, `restart_required=True` if it requires a restart, `defaults_hidden=True` if it should not appear in `/api/default-server-settings`, and any UI metadata (`options`/`options_source`, `visible_when`, `group`, `hint`, `value_traps`) or post-write hook flags (`log_file_hook`, `sidecar_bridge`, `jira_verified_invalidating`) on that same `SettingSpec`

### Documentation Site (`docs/`)

`docs/` is a [pi-docsite](https://pypi.org/project/pi-docsite) site published at <https://myk-org.github.io/rootcoz/>. Only its **sources** live in git: `docs/*.md` and `docs/nav.json`, both hand-authored. The built site is produced by CI, never by a contributor's working tree.

**Authored sources** (edit these, in the PR):

- `docs/*.md` — one page each, exactly one H1 that becomes its sidebar title
- `docs/nav.json` — sidebar layout; array order is display order, a slug with no `.md` is a build error

**Generated output** (`docs/*.html`, `docs/index.html`, `docs/assets/`, `docs/llms.txt`, `docs/llms-full.txt`, `docs/search-index.json`) is **not in git and must not be committed**. It is gitignored, so a local build cannot dirty the tree.

Rules:

- **A PR never runs `pi-docsite` and never commits generated files.** Edit the `.md`, push, done. There is no rebuild step in a contributor's workflow.
- The site is built and deployed by `.github/workflows/docs.yml` after merge — on every push to `main` that touches `docs/**.md` or `docs/nav.json`.
- `.github/workflows/docs-guard.yml` fails any PR whose diff contains a generated path, and tells the author to edit the source instead.

Link between pages with `.html` extensions (`[Quickstart](quickstart.html)`), not `.md` — the built site serves `.html`. Links from outside `docs/` point at the published URL (`https://myk-org.github.io/rootcoz/<page>.html`), never at a `docs/*.html` path.

### Project Customization (`.rootcoz/` folder)

Analyzed repositories can provide project-specific customization files under a `.rootcoz/` directory:

```text
<analyzed-repo>/
  .rootcoz/
    settings.json                  # Per-repo AI analysis settings (see below)
    ROOTCOZ_PROMPT.md              # Custom analysis instructions for the AI
    ROOTCOZ_HISTORY_PROMPT.md      # Custom history analysis instructions
    ROOTCOZ_ISSUE_PROMPT.md        # Custom issue generation prompt
    agents/                        # Custom pi agents for this project
    skills/                        # Custom pi skills for this project
    extensions/                    # Custom pi extensions for this project
```

- **`settings.json`**: Optional non-sensitive analysis settings for the test repo. Validated against the JSON Schema in `src/rootcoz/schemas/rootcoz-settings.schema.json` (Pydantic model `RootcozRepoSettings`). Allowed keys only: `ai_provider`, `ai_model`, `ai_call_timeout`, `max_concurrent_ai_calls`, `peer_ai_configs`, `peer_analysis_max_rounds`, `additional_repos`. No secrets (tokens rejected). Priority for all allowed keys: request → `settings.json` → server. Loaded after the test repo is cloned (`rootcoz_repo_settings.py`).
- **Prompt files**: `build_resources_section()` and `build_prompt_sections()` in `engine/core.py` scan `<repo>/.rootcoz/` for `ROOTCOZ_PROMPT.md` and `ROOTCOZ_HISTORY_PROMPT.md`. The issue prompt (`ROOTCOZ_ISSUE_PROMPT.md`) is fetched via the GitHub Contents API from `.rootcoz/` in `main.py`.
- **Pi resources**: After cloning repos (analysis, re-analysis, and chat paths), `.rootcoz/{agents,skills,extensions}/` are copied into `<workspace>/.pi/` via `copy_rootcoz_pi_resources()` so pi's `DefaultResourceLoader` discovers them. Built-in agents from `src/rootcoz/agents/` are then copied via `copy_builtin_agents_to_workspace()` — existing user agent files with the same name are NOT overwritten (user agents take precedence). Analysis sessions use exactly the builtin tools `["read", "ls", "find", "grep"]` (no `subagent`); the `test-analyzer` agent file is loaded as `system_prompt`. Chat sessions still include `subagent`.
- This is a **breaking change** — the previous legacy prompt filenames in the repo root are no longer supported. Only `.rootcoz/` is recognized.

### AI Tool Access (MANDATORY)

**NEVER embed data in the AI prompt.** All data the AI needs MUST be written to files in the job workspace. The prompt only tells the AI which files exist, what they contain, and that reading them is MANDATORY.

**DO:**
- Write data to files in the job workspace (e.g., `console-output.txt`, `other-failure-groups.txt`)
- Tell the AI in the prompt: "MANDATORY: Read file X before analyzing. It contains Y."
- Expose API endpoints the AI can curl
- Provide skill files documenting available tools
- Let the AI query, explore, and interpret data on its own

**DON'T:**
- Embed data directly in the prompt (console output, cross-reference summaries, etc.)
- Pre-query the database and stuff results into the prompt
- Summarize or filter data before the AI sees it
- Make decisions about what data the AI needs — let the AI decide
- Truncate, cap, or slice data before giving it to the AI — in prompts OR in workspace files

**File-based data pattern:**
```python
# CORRECT — write to file, tell AI to read it
filepath = workspace / "other-failure-groups.txt"
filepath.write_text(content)
prompt = f"MANDATORY: Read {filepath} before analyzing."

# WRONG — embed in prompt
prompt = f"Here is the data: {content}"
```

**Exceptions — when embedding in the prompt IS allowed:**
- **Content formatting** (e.g., `bug_creation.py`): When the AI is formatting already-analyzed data into structured text (issue titles, bodies), not performing new analysis. The input is fully known and the output is a template — no exploration needed.

### AI Chat Tool Restriction (MANDATORY)

AI chat sessions MUST use restricted tool sets — **never give bash access**.

- **Allowed builtin tools**: `["read", "ls", "find", "grep", "subagent"]` — filesystem browsing + delegating to project-provided agents
- **Data access**: Use HTTP-backed custom tools via pi-sidecar (pi-sidecar ≥4.3.4) directly — no cwd MCP files are written. Rule 2598216's four-tool restriction applies to the analysis **builtin** list, not the separate authenticated HTTP `custom_tools`: existing history lookup and `classify_test_pattern` remain available through `analysis_http_tools()`. The read-only code-graph tools (`graft_find_code`, `graft_find_all`, `graft_file_api`, `graft_trace_calls`, `graft_repo_map`, `graft_check_freshness`) are available to **analysis and chat alike** — they are custom tools, never builtins, so the four-tool analysis list is unchanged and nothing writable or executable is added; they are built by one shared function (`graft_http.graph_http_tools`), the workspace is indexed once per process, and a stale, partial or unavailable graph degrades to `read`/`ls`/`find`/`grep`. No `subagent` in analysis builtins. Analysis, job chat, and admin chat each pass their existing builder output (Jira/GitHub only when credentials exist).
- **Never**: `bash`, `exec`, `write`, `edit` — the AI must not execute arbitrary commands or modify files
- Custom tools define exactly which API endpoints the AI can call — nothing else is reachable
- Per-job chat tools: `get_job_result`, `get_job_comments`, `get_job_tests`, `search_jira`, `get_jira_issue`, `search_github_issues`, `get_github_issue` (conditional on user credentials)
- Admin chat tools: `db_schema`, `db_query` (read-only SQL against the database), `get_report_totals`, `get_classification_overrides`, `get_issues_created` (pre-built analytics reports), `save_report` (generate downloadable HTML report)

### CLI Parity

Every new API endpoint MUST also be supported via the `rootcoz` CLI tool. When adding a new endpoint:
1. Add the client method to `src/rootcoz/cli/client.py`
2. Add the CLI command to `src/rootcoz/cli/main.py`
3. Add tests for both in `tests/test_cli_client.py` and `tests/test_cli_main.py`

**Exceptions (no CLI equivalent needed):**
- SSE streaming endpoints (`/api/navbar/stream`, `/api/dashboard/stream`, `/api/results/*/stream`, `/api/admin/token-usage/stream`, `/api/chat/*/stream`, `/api/admin/chat/stream`, `/api/admin/logs/stream`) — CLI is a one-shot tool, not a long-lived stream consumer. Equivalent GET endpoints remain available for CLI use.
- SPA bootstrap helpers (`/api/auth/needs-key`) — browser-only identity probes with no CLI use case
- The browser-redirect and first-login choice routes — `/api/auth/sso/{provider}/login`, `/api/auth/sso/{provider}/callback`, `/api/auth/sso/ticket`, `/api/auth/sso/create`, `/api/auth/sso/link` — because each one's credential only exists **inside a browser** that just ran the IdP flow: the two redirects *are* that journey (they answer with a 302 to the IdP and back, and a terminal has no cookie jar to follow it), and the choice routes' credential is a ticket handed over in a URL fragment and bound to that browser by an HttpOnly cookie, so a terminal has nothing to present and no command could succeed. What a CLI user needs instead is the device flow (`rootcoz auth sso`), which is the supported terminal path and has client methods, commands and tests. `tests/test_cli_parity.py` asserts that this exemption list and the client methods match the route table, so a new endpoint cannot quietly join it.

### AI Provider/Model Resolution

AI provider and model are resolved in this order (first non-empty wins):
1. Per-request value (`ai_provider`/`ai_model` in request body)
2. `.rootcoz/settings.json` in the cloned test repo (when a tests repo is used)
3. Settings DB value (admin server settings page → AI category)
4. Environment variable (`AI_PROVIDER`/`AI_MODEL`)

Other keys allowed in `.rootcoz/settings.json` (`ai_call_timeout`,
`max_concurrent_ai_calls`, `peer_ai_configs`, `peer_analysis_max_rounds`,
`additional_repos`) use the same order: request → `settings.json` → server.

When not configured, error messages are role-aware: admins are pointed to Server Settings → AI, users are told to contact an administrator. If a tests repo URL is set but AI is still unset at submit time, resolution may defer until after clone so `settings.json` can supply it. Unsupported `ai_provider` values fail immediately (even when deferring for a missing model).

### AI System Identity

`rootcoz-ai` is the reserved system identity for all AI-originated actions (auto-review, classification). The identity string is defined as `AI_SYSTEM_USERNAME` in `storage.py` — all code must use this constant instead of hardcoding the string. It is blocked from user registration. The `POST /history/classify` endpoint attributes classifications to `created_by = "rootcoz-ai"` only when both `source="ai"` is sent in the request body and the request authenticates with a server-minted AI analysis session (`sessions.is_ai_session = 1`, exposed on `request.state.is_ai_session`); non-AI callers sending `source="ai"` are attributed to `request.state.username`, visible immediately, and audited. A backend guard prevents AI from overriding user classifications.

### Test Entries & Zero-Failure Fast Path

All test outcomes (passed, skipped, failed) are stored in the `test_entries` table with `child_job_name`/`child_build_number` scoping. Counts are cached in `result_json` for dashboard display. The `BaseTestEntry` model (base class of `FailedTest`) provides the shared `test_name`/`duration`/`status` fields.

- **Paginated API**: `GET /api/results/{job_id}/tests?status=passed&status=skipped&offset=0&limit=50` (viewer+ auth, CLI: `rootcoz results tests`)
- **Zero-failure fast path**: When `CISourceResult.skip_analysis=True` (e.g. Jenkins SUCCESS, file with no failures), the pipeline skips AI analysis, repo cloning, and workspace setup. Test entries are still saved and counts cached. Metadata assignment, SSE notifications, and auth enforcement still apply.
- **Submit vs Analyze**: `POST /submit` (`rootcoz submit`) runs the same CI ingest as `POST /analyze` then stops before clone/AI (`analysis_state=submitted`). `POST /results/{job_id}/analyze` (`rootcoz results analyze`) runs the AI pipeline in place. Existing jobs backfill to `analyzed`. Submit does not require AI config.
- **Jenkins FAILURE/UNSTABLE/ABORTED with empty test report**: NOT fast path — console-only analysis runs (preserves existing behavior).

### Failure Deduplication

When multiple tests fail with the same error:
1. Failures are grouped by error signature (SHA-256 hash of normalized error + stack trace)
2. One `call_ai_once` per unique error with `test-analyzer` agent as system_prompt (cross-failure patterns detected in a final pass)
3. Analysis is applied to all failures with matching signature
4. Signatures are normalized before hashing (timestamps, UUIDs, pod name suffixes, build numbers stripped)

### Jira Integration (Optional)

When configured, searches Jira for existing bugs matching PRODUCT BUG failures. Each auth method (`oauth`, `basic`, `pat`, `atst` — selected via the DB-only `jira_auth_mode` Server Setting) is fully self-contained with its own URL and TLS verification: `basic` → `jira_email`/`jira_api_token`/`jira_cloud_url`/`jira_cloud_ssl_verify`, `pat` → `jira_pat`/`jira_server_url`/`jira_server_ssl_verify`, `oauth` → `jira_oauth_client_secret`/`atlassian_oauth_client_id`/`atlassian_oauth_cloud_id`/`jira_oauth_ssl_verify`, `atst` → `jira_atst_token` (Bearer against the scoped `api.atlassian.com/ex/jira/{cloudId}` gateway, reusing `atlassian_oauth_cloud_id` and `jira_oauth_ssl_verify`). Only `jira_project_key`, `jira_max_results`, `jira_site_url`, `enable_jira`, and `enable_jira_issues` are shared. The removed shared `jira_url`/`jira_ssl_verify` settings have deprecated env aliases (`JIRA_URL` feeds both per-method URLs, `JIRA_SSL_VERIFY` feeds all three verify flags — canonical names win) and a one-time DB migration (see `docs/configuration-reference.md`).

1. AI generates search keywords during analysis
2. Keywords search Jira (configurable issue type, summary search)
3. AI evaluates each candidate's relevance
4. Only relevant matches are attached to the result
5. Jira errors never crash the pipeline — all failures are swallowed gracefully

### Exporter Plugin Architecture

Exporters push analysis results to external systems. Each exporter implements the `Exporter` ABC in `exporters/base.py`.

- **Generic push endpoint**: `POST /results/{job_id}/push/{plugin_name}` (operator+ role)
- **Legacy endpoint**: `POST /results/{job_id}/push-reportportal` (backward compatible)
- **Exporters list**: `GET /api/exporters` — lists available exporters with enabled status
- **Auto-push**: When `AUTO_PUSH_EXPORTERS` is set and every failure has been auto-reviewed by `rootcoz-ai`, results are pushed to the configured exporters; any failure a human reviewed stops it (`pushed_by=rootcoz-ai` must never describe human work), and exporters that declare `requires_subject_identifier` are skipped
- **CLI**: `rootcoz push --plugin <name>`, `rootcoz exporters`, `rootcoz push-reportportal` (backward compat)

### Report Portal Integration (Optional)

When `ENABLE_REPORTPORTAL=true`, users can push test classifications back to Report Portal via the `push-reportportal` endpoint, the generic `push --plugin reportportal` CLI command, or the generic push endpoint.

### Greenwave / WaiverDB Integration (Optional)

When a `greenwave_auth_mode` is selected in Server Settings → `Results exporters` → `Greenwave` (DB-only, like `jira_auth_mode` — no `GREENWAVE_AUTH_MODE` env var; unset disables the exporter entirely), users can submit WaiverDB waivers (`POST <GREENWAVE_URL>/api/v1.0/waivers/`) to lift an existing failed gating testcase (`push --plugin greenwave`, endpoint `POST /results/{job_id}/push/greenwave`). The exporter is **WaiverDB-only**: CI owns ResultsDB results, and rootcoz submits only waivers against a single WaiverDB URL (`GREENWAVE_URL`). `ENABLE_GREENWAVE` (`enable_greenwave`, read from `ENABLE_GREENWAVE` or DB override with no alias) is a **tri-state**, not a plain switch: unset means auto — the exporter is enabled when a mode is selected **and** every required field for that mode is configured; `false` forces it off regardless of configuration; `true` without a selected mode (or with a mode's required fields, scheme, or token shape still bad) logs a warning and stays off — it never bypasses a prerequisite. It governs the advertised/readiness status, never whether a missing credential is inferred. Seven DB-only auth modes, each owning its fields: `bearer` (single WaiverDB token: `GREENWAVE_API_TOKEN`), `oidc` (client-credentials: `GREENWAVE_OIDC_TOKEN_URL`/`_CLIENT_ID`/`_CLIENT_SECRET`), `sso` (Red Hat SSO user OIDC token plus optional single `GREENWAVE_SSO_AUDIENCE` RFC 8693 exchange audience), `kerberos` (SPNEGO keytab: `GREENWAVE_KEYTAB_PATH`/`_KEYTAB_PRINCIPAL`/`GREENWAVE_KRB5_SERVICE`/`GREENWAVE_KRB5_REALM` — unset passes bare `<service>@<host>` so `krb5.conf` resolves the service realm; set pins `<service>/<host>@<REALM>`), `mtls` (client cert: `GREENWAVE_CLIENT_CERT`/`_CLIENT_KEY`/`GREENWAVE_CA_BUNDLE`), `basic` (`GREENWAVE_BASIC_USER`/`_BASIC_PASSWORD`), `none` (`GREENWAVE_URL` only, sole mode allowing plain `http://` on loopback hosts — `localhost` / `127.0.0.1` / `::1`; remote WaiverDB hosts always require `https://`). Shared settings: `GREENWAVE_POLICY_URL` (`greenwave_policy_url`, optional non-sensitive runtime-editable Greenwave decision/policy API URL, e.g. `https://greenwave.example.com/api/v1.0`, for read-only `GET /policies` and `POST /decision`, sharing `GREENWAVE_CA_BUNDLE` and `GREENWAVE_VERIFY_SSL` — powers Server Settings **Import defaults from Greenwave** via `GET /api/admin/greenwave/policies` — deriving `<prefix>-v{ver}` for `GREENWAVE_DEFAULT_PRODUCT_VERSION` when every matched `product_versions` pattern places `v` right after the shared prefix (before version digits or `*`), and `<prefix>-{ver}` otherwise, while keeping `<prefix>-{tag}` for `GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER` — and per-job ranked testcase suggestions via `GET /api/results/{job_id}/greenwave-suggestions`, with CLI counterparts `rootcoz admin greenwave policies` and `rootcoz results greenwave-suggestions JOB_ID`), `GREENWAVE_PRODUCT` (`greenwave_product`, optional non-sensitive runtime-editable persisted product/policy filter, default `""`, scoping both admin default import via `GET /api/admin/greenwave/policies` when `?query=` is omitted and per-job policy suggestions via `GET /api/results/{job_id}/greenwave-suggestions`), `GREENWAVE_SUBJECT_TYPE` (`greenwave_subject_type`, default `""`; required before pushing waivers — pushing while unset fails closed with HTTP `422`; configure manually in Server Settings or via **Import defaults from Greenwave**), optional non-sensitive runtime-editable `GREENWAVE_TAG_PATTERN` (`greenwave_tag_pattern`, default `""`; when unset, RootCoz automatically extracts standard versioned build tags from `result.tags` capturing `{ver}` as the numeric version without a leading `v` — e.g. `v1.2.3.el9-4` → `{tag}`, `{ver}=1.2.3`; `1.2.3-4.el9` → `{ver}=1.2.3` — ignoring non-version tags; when set, acts as an optional override regex for non-standard CI tag formats matched against `result.tags` — first match wins — exposing `{tag}` plus named capture groups `(?P<name>...)` as template placeholders across all 4 `GREENWAVE_DEFAULT_*` templates, disallowing reserved names `job_name`, `build_number`, `team`, `tier`, `version`, `tag` and rejecting ReDoS patterns — nested quantifiers, alternations inside repeating groups, multiple unbounded wildcard/broad quantifiers in the same branch (`.*`, `\S+`, `\w+`, `[^...]+`), adjacent overlapping variable-length/unbounded quantifiers (`a?a?`, `a{0,3}a+`, `\d+\d+`), and patterns exceeding the backtracking choice-budget cap (`64`, blocking chained alternations/optionals like `(?:a|aa)`×N or `(?:\.a)?`×N) — plus any `(?...)` extension other than `(?:...)` and `(?P<name>...)`, disallowing inline flags/comments, lookarounds, conditionals, atomic groups, and backreferences; extracted variables exposed as `greenwave_tag_vars` on `GET /results/{job_id}`, allowlisted in sparse `?fields=`), the 4 optional non-sensitive runtime-editable template settings (`GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER`, `GREENWAVE_DEFAULT_TESTCASE`, `GREENWAVE_DEFAULT_PRODUCT_VERSION`, `GREENWAVE_DEFAULT_WAIVER_COMMENT`, default `""`), `GREENWAVE_CA_BUNDLE` (applies to every HTTPS call across all modes and `GREENWAVE_POLICY_URL`), and `GREENWAVE_VERIFY_SSL` (default `true`). Human review is the sole waiver gate — any human-reviewed failure may be waived, regardless of classification.

Every push sends 4 waiver fields — `subject_identifier`, `testcase`, `product_version`, and optional `waiver_comment`. Templates support safe placeholder substitution with `{job_name}`, `{build_number}`, `{team}`, `{tier}`, `{version}`, plus `{tag}` and `{ver}` (from built-in automatic versioned build-tag extraction when `GREENWAVE_TAG_PATTERN` is unset, capturing `{ver}` without a leading `v`) or `{tag}` and any named capture groups extracted by a custom `GREENWAVE_TAG_PATTERN`; whenever `{ver}` resolves empty (including when no build tag is present or a custom `GREENWAVE_TAG_PATTERN` has no `ver` capture group), it falls back to `job_metadata.version` with any leading `v` stripped so `GREENWAVE_DEFAULT_PRODUCT_VERSION` templates like `<prefix>-v{ver}` / `<prefix>-{ver}` still populate from job metadata. **Unset-template fallbacks vs configured-template unresolved placeholders** for the 3 required gating identifiers (`subject_identifier`, `testcase`, `product_version`): when a `GREENWAVE_DEFAULT_*` template IS explicitly configured (non-empty) and any referenced placeholder (e.g. `{tag}` or `{ver}`) fails to resolve for the job, RootCoz never silently substitutes raw job values — on the **backend / API / CLI**, `resolve_greenwave_defaults` fails closed (`""`), and `validate_push_fields` / `push` reject any gating field (`subject_identifier`, `testcase`, `product_version`) that is missing, blank/whitespace, or contains an unreplaced `{placeholder}` token with HTTP `422` (`ExporterPrerequisiteError`) before calling WaiverDB; in the **Report UI (`Push to Greenwave` dialog)**, the input is pre-filled with the editable format string (resolved placeholders substituted, unresolved `{name}` tokens kept verbatim) alongside an inline hint telling the user to replace the placeholder(s) (or add a build tag), while keeping **Push to Greenwave** disabled and omitting placeholder-bearing `subject_identifier` / `product_version` values from the suggestions query (and `suggest_greenwave_testcases` ignores any placeholder-bearing params server-side so Greenwave `/decision` is never probed with an unreplaced `{placeholder}`). When the template is **unset/blank**, a generic fallback applies — `subject_identifier` uses `{tag}` (from built-in build-tag extraction or a custom `GREENWAVE_TAG_PATTERN` match) → `{job_name}-{build_number}` (or `{job_name}` when there is no build number), `testcase` uses `{job_name}` (child job name when child-scoped), and `product_version` uses child-first `job_metadata.version` (staying empty / HTTP `422` if the job has no version metadata). Explicit blank/whitespace overrides or unreplaced `{placeholder}` tokens for any of those 3 gating identifiers still return HTTP `422`. `waiver_comment` (`GREENWAVE_DEFAULT_WAIVER_COMMENT`) is optional everywhere and never returns HTTP `422` when omitted or blank (there is no `Tracked in <urls>` fallback chain): when omitted on API/CLI, it checks CLI `greenwave_waiver_comment` (CLI only) and then `GREENWAVE_DEFAULT_WAIVER_COMMENT` if resolved, while a `GREENWAVE_DEFAULT_WAIVER_COMMENT` template with an unresolved placeholder is silently suppressed (base structured comment only — never raises `422` and never emits literal `{placeholder}` tokens); passing explicit blank/whitespace (`""`, or clearing the optional textarea in the Report UI) likewise suppresses any configured template/default and sends only the base structured comment. Child-scoped pushes resolve job metadata (`team`, `tier`, `version`) from the child's DB `job_metadata` row first, falling back to matching `metadata-rules.yaml` (`METADATA_RULES_FILE`) for that child when no DB `job_metadata` row exists, before falling back to the parent job's metadata — both server-side (`_build_export_context`) and in `GET /results/{job_id}` (`child_metadata`). In the Report UI `Push to Greenwave` dialog, the 3 gating fields pre-fill from their configured `GREENWAVE_DEFAULT_*` template — when an explicit Server Settings template cannot resolve (e.g. `{tag}` or `{ver}` missing), the input is pre-filled with the editable format string (resolved placeholders substituted, unresolved `{name}` tokens kept verbatim) alongside an inline hint telling the user to replace the placeholder(s) (or add a build tag), while keeping **Push to Greenwave** disabled and omitting placeholder-bearing `subject_identifier` / `product_version` values from the suggestions query (and `suggest_greenwave_testcases` ignores any placeholder-bearing params server-side so Greenwave `/decision` is never probed with an unreplaced `{placeholder}`) — or, when the template is unset/blank, from their generic fallback (opening empty as a required input when unresolved, such as `Product version` with no version metadata); when `GREENWAVE_POLICY_URL` is configured, the dialog also queries `GET /api/results/{job_id}/greenwave-suggestions` (cached `GET /policies` + read-only `POST /api/v1.0/decision` for the build, both bounded by a 5 MiB streaming JSON response cap, sending `verbose: true` on the first decision context when a job name is present — retrying that context non-verbosely on verbose overflow or timeout, and running a 1-shot verbose fallback probe on the first succeeding alternate context, preferring one with requirements, if the first context fails without overflowing or timing out or returns empty `results`; parsing `satisfied_requirements` as `passed`/`waived` alongside unsatisfied `failed`/`missing` gates; matching ResultsDB `ref_url` job/folder/build paths to annotate candidates with `matched_job`/`in_policy` (exact-build matches take precedence — job-name-only matches are annotated only when no exact-build match exists)), ranks matching policy testcases and returns a `recommendation_reason`, auto-fills `Testcase` only on high-confidence matches when no explicit testcase template is set (`matched_job_blocking` — an unambiguous, single or strictly top-ranked, failed or missing in-policy gate matched via `ref_url` — or, only when no `ref_url` rows matched, a uniquely top-scored `failed_gate_match`; ties on either path yield `ambiguous`), and otherwise leaves `Testcase` empty (no `{job_name}` fallback while suggestions load or candidates exist), auto-opening the searchable picker with a 1-line explanation banner (`matched_job_passed`, `matched_job_non_policy`, `ambiguous`) alongside free editing. `Waiver comment (optional)` starts empty unless `GREENWAVE_DEFAULT_WAIVER_COMMENT` resolves (clearing it suppresses the template), and a live **WaiverDB comment preview** renders the exact composed comment 1:1 with the backend; clicking **Push to Greenwave** submits directly once all failures in scope are reviewed and the 3 required gating fields are filled without unreplaced `{placeholder}` tokens. The exporter declares `Exporter.requires_subject_identifier = True`, so auto-push skips it entirely. WaiverDB payload carries `subject_type`, `subject_identifier`, `testcase`, `product_version`, `waived: true`, and `comment` in the 3-line structured base format (`Pushed by: <user>. Reviewed by: <human reviewers>.\nReviewed in RootCoz: <report_url>.\nClassification: <unique classifications>.`, with `#<child-anchor>` on `<report_url>` for child scope; Line 2 falls back to `Reviewed in RootCoz (<job_name> #<build_number>).`, `Reviewed in RootCoz (<job_name>).`, or `Reviewed in RootCoz.` when `PUBLIC_BASE_URL` is unset), with any optional comment (supplied directly or resolved from `GREENWAVE_DEFAULT_WAIVER_COMMENT` / CLI default) appended on a new line below `Classification: ...` preserving intentional `\n` line breaks (while still stripping ANSI/bidi/other control characters and URL userinfo). **Human-only review gate**: human review is the gate — any human-reviewed failure may be waived, while a failure reviewed only by `rootcoz-ai` never waives (lifting a gate needs a human decision, and no setting re-enables it). Per-server CLI default (`greenwave_waiver_comment`) can be set in `config.toml` and is used when `--waiver-comment` is omitted (before `GREENWAVE_DEFAULT_WAIVER_COMMENT`; passing an explicit blank `--waiver-comment ""` suppresses both). `export.push` audit details record `subject_identifier`, `testcase`, `product_version`, and `waived` — never `waiver_comment`.

`sso` mode is the only mode that authenticates with a **person**, not a deployment: every push uses the requesting caller's own active Red Hat SSO browser session (`sessions.sso_tokens_enc`, Fernet-encrypted at rest, deleted with the session on logout, expiry, account disable, or deletion, cleared immediately when Red Hat SSO is unlinked, and rendered unreadable — so refused — after a `ROOTCOZ_ENCRYPTION_KEY` rotation), refreshing an expired access token through Red Hat SSO's `refresh_token` and writing it back to the session row. It requires `GREENWAVE_URL` (strict HTTPS) plus the Red Hat SSO provider (`SSO_REDHAT_ISSUER`, `SSO_REDHAT_CLIENT_ID`, `SSO_REDHAT_CLIENT_SECRET`). `GREENWAVE_SSO_AUDIENCE` is an optional RFC 8693 target audience for the WaiverDB write; when unset, the caller's refreshed access token is forwarded directly. There is no fallback to any deployment/server credential, and the mode is browser-session-only by design: a CLI, API-key, proxy, or non-Red-Hat-SSO caller is refused with an actionable error telling them to sign in through Red Hat SSO in a browser (CLI device-flow sessions deliberately store no IdP OIDC tokens). `POST /api/admin/settings/test/greenwave` in this mode therefore probes WaiverDB with the calling admin's own Red Hat SSO browser session.

### Auto-Review

After any completed analysis, each failure is checked against previous analyses of the same `job_name` for the same `test_name`. If the signatures match **and the previous failure was reviewed by a human** (not auto-reviewed by `rootcoz-ai`), the failure is auto-reviewed (marked reviewed by `rootcoz-ai`). This human-review gate prevents auto-review chains from cascading indefinitely without human validation. The auto-review comment includes a clickable link to the previous job when `PUBLIC_BASE_URL` is set.

Signature comparison goes through `storage.signatures_match()`, never a raw column comparison. Failures carry two hashes: `error_signature` is the frozen **anchor** (the pre-v2 normalization rules, written once and never rewritten — every row ever stored carries it), and `error_signature_v2` is the **current-rules** hash used for grouping. Rows written before the v2 rules exist have no v2 hash. Matching is over both columns of both rows, so a failure analysed today still matches its own history from before the rules changed. Changing the rules never requires rewriting stored rows: there is no backfill, and there is no deploy boundary where old and new stop matching. Use `storage.resolve_signature(row)` when a single canonical signature is needed (grouping/dedup keys, labels). `signatures_match()` is hashes only and is the universal comparison. The one wider rule — the same normalized message as a last resort, for a pre-v2 history row meeting a noisier rerun — belongs to `storage.previous_analysis_matches()` and to the history lookup alone, because a human confirms that chain on the report while every other match is a decision nobody sees.

### Credentials: Reads May Use the Deployment, Writes Never Do (MANDATORY — every integration)

**Every external call is either a read or a write, and the credential rule follows from that — not from which integration it is, and not from which code path it sits in.** This applies to GitHub, Jira, Report Portal, Datadog, and to every integration added later.

**Reads may use the deployment credential.** Cloning a repository, searching issues, fetching a ticket, listing repos, resolving a user — none of them change external state, so they may run on the server/deployment credential or on a per-repo token. Concretely: **cloning is a read, so chat and analysis must use the same token rules there** — the per-repo token goes to that repository's own URL, the run/server token where analysis puts it (analysis hands it to any host), and no path may carry a "this credential is only for GitHub" restriction. Chat still does: `engine/chat.py`'s `_is_github_url()` drops the caller's repo token for a non-GitHub host, so a private non-GitHub tests repo cannot be cloned in chat. That guard is a known violation of this rule — remove it, never copy it. A read guarded like a write is a bug in the other direction: it removes capability with no setting to restore it and nothing naming the cause (the repository just fails to clone) to protect against something a clone cannot do.

**Writes always use the requesting user's own credential. There is never a fallback to a server or deployment credential.** Creating an issue, commenting, transitioning a ticket, uploading an attachment — the credential is read from the caller only; server settings supply *configuration* (project key, site URL, repo URL) and never identity. A caller with no credential gets a clear, actionable error and the action is blocked (`400` naming what to add), never a silent retry under someone else's identity.

Requirements this places on new code:

1. **Classify the operation when you add it.** Read or write — and if a helper could do both, it is two helpers. A read must never be upgradable to a write by configuration.
2. **Shape the write helper so it cannot resolve a deployment credential**: it takes the credential as a required parameter and has no `Settings` argument to resolve one from — `bug_creation.create_github_issue` is exactly that and nothing more — and it refuses the deployment's own secret at the top, which `bug_creation.create_jira_bug` does with `require_caller_connection()` and a new tracker helper must do too.
3. **Do not "harden" a read by removing the deployment credential from it.** If the concern is that the deployment token could be misused, the fix is on the write path, where the rule lives — not on the clone, the search, or the lookup.
4. **Say which is which in the docs and the issue** for any new integration, so the next person does not have to guess from the call site.

### Issue Creation Uses the User's Own Credentials (MANDATORY)

This is the **write** half of the rule above, spelled out for issue creation.

**Creating an issue always uses the requesting user's credentials. There is never a fallback to a server or deployment credential** — not for feedback, not for `POST /results/{job_id}/create-github-issue`, not for `create-jira-bug`. `github_token`, `tests_repo_token` and every Jira credential are read from the caller only; server settings supply *configuration* (project key, site URL, tests repo URL) and never identity.

A caller with no credentials gets a clear, actionable error and the action is blocked (`400` naming the setting to add, e.g. "GitHub token is required. Set up your token in Profile Settings.") — never a silent retry under someone else's token, and never an exception for the bootstrap `admin` account. The error must be followable by the account that receives it: the bootstrap `admin` has no users row, so `PUT /api/user/tokens` answers `404` for it and `POST /api/feedback/create` — the one path that reads the token from the row — tells it to sign in with its own registered account instead of pointing at Profile Settings. The same rule applies to anything added later that writes to an external tracker: if the code is about to hand a server token to a create/write call, it is a bug.

The write helper is also shaped so it *cannot* resolve one: `bug_creation.create_jira_bug` takes a resolved `JiraConnection` and has **no** `Settings` argument (the same structural property `create_github_issue` gets from its required `github_token`), and it runs `jira.require_caller_connection(connection)` first, which refuses a connection whose secret is the deployment's own (`get_settings()`, resolved inside the guard so a caller cannot weaken the reference). A new tracker write helper follows that shape — required credential parameter, no settings to resolve from, a guard at the top.

### Feedback System

Users submit feedback (bugs, feature requests) via the FeedbackDialog component. Feedback is previewed with AI-generated issue content, then created as a GitHub issue. This replaces the old "Report Bug" flow.

### Pi SDK Sidecar

Node.js service running inside the same container, wrapping the Pi coding agent SDK for all AI calls.

**Architecture:**
- HTTP API on `127.0.0.1:9100` (localhost only, `0.0.0.0` in `DEV_MODE`)
- Extensions loaded by path (not from settings.json — no orchestrator):
  - `pi-vertex-claude` — Claude models via Google Vertex AI
- Built-in and custom providers: Google (Gemini), Anthropic (Claude via API key), and any other native API or agent-dir custom providers exposed by pi-sidecar
- `SettingsManager.inMemory()` — no settings.json discovery

**Session lifecycle:**
- `POST /sessions` — create session with provider, model, system prompt, cwd
- `POST /sessions/:id/prompt` — send message, get response (clean text, no chain-of-thought)
- `GET /sessions/:id/events` — the turn stream (`4.20.1+`): SSE frames `session` / `turn_start` / `text_delta` / `turn_end` / `error`, each carrying `turnId`
- `POST /sessions/:id/abort` — cancel in-progress prompt
- `DELETE /sessions/:id` — cleanup session
- `GET /models` — list all available models
- `POST /models/refresh` — re-discover models from extensions
- `GET /health` — returns 503 during startup model discovery, 200 when ready

**Python client (`ai_client.py` → `pi-sidecar-client`):**
- `call_ai_once()` — single-shot AI call with automatic session cleanup
- `call_ai()` — multi-turn AI call (caller manages session lifecycle)
- `AIResult.record_usage()` — record token usage to DB
- `_iter_sse_events()` / `_STREAM_TERMINAL_EVENTS` — chat consumes these with a **concurrent** `_prompt_safely` POST instead of `stream_prompt()`, because `stream_prompt()` discards the `AIResult` and with it the usage row the reply must record. The prompt result stays authoritative; the feed only supplies fragments and `turn_end.text`
- Provider mapping: `claude` → `google-vertex-claude`; `gemini` → `google`; all other native API and custom sidecar providers use their exact provider ID directly.

**Container integration:**
- Dockerfile: sidecar build stage (bundles `@myk-org/pi-sidecar` and `@trailhq/trail-code`)
- Entrypoint: starts sidecar in background, compiles TypeScript in dev mode
- Process supervision: trap + monitor kills container if sidecar dies
- Healthcheck covers both Python backend and sidecar

**Version alignment — MANDATORY:**
`@myk-org/pi-sidecar` (npm, `sidecar-helper/package.json`) and `pi-sidecar-client` (PyPI, `pyproject.toml`) are released together and share one version number. Bump both in the same change and regenerate **both** lockfiles (`npm install` and `uv lock`).
- Never bump one without the other — a half-applied bump leaves two runtimes disagreeing with nothing reporting the error.
- Never pin either with an exact version; use a range (`>=X.Y.Z`). An exact pin never moves, so no upstream fix can ever reach it. rootcoz sat on an exact `4.6.2` pin and missed the 4.6.4 manifest fix that cleared five transitive advisories.
- Regenerating `sidecar-helper/package-lock.json` requires **deleting** it, not refreshing it. `npm install` preserves lock entries that still satisfy their ranges, so a stale transitive tree survives the bump and the result audits as if it were fixed. Use `git checkout -- sidecar-helper/package-lock.json && rm -rf node_modules package-lock.json && npm install`, then verify with `npm ls --all` (no `invalid`, `extraneous`, `missing`, or `UNMET`) and `npm pack @myk-org/pi-sidecar` (the published tarball must not ship an `npm-shrinkwrap.json`).
- Do not add an `overrides` block to work around a stale lock. A range resolves correctly on its own; an override protects only this repo and leaves every other consumer exposed.

### Audit Coverage (MANDATORY)

The audit trail is the only place an admin can learn what happened on the server. **Every new feature that changes server state or touches security MUST be audited in the same PR** — there is no "we'll add audit later".

When adding an endpoint, a setting, a background action or a permission change:

1. Write the row with `record_audit(...)` — one row per attempt, `success`/`failure`/`denied`, a short reason code on failure, and details that name the subject (what was cleared, which field changed, which provider, which reason). A row whose details say nothing is a defect.
2. Never store a credential value, a message body, a comment text or SQL text — names, ids, keys and reasons only. Identity (actor, target, message) is stored verbatim, never redacted.
3. Add the action id to the coverage contract in issue #379, and let `tests/test_audit_coverage.py` enforce it by **control flow**: every non-raising branch of a mutating route must call `record_audit` (directly or through a helper that always does), or the route must be in the full (`AUDIT_EXEMPT`) or partial-branch (`AUDIT_BRANCH_EXEMPT`) list with a written reason. A route that audits one branch and returns 200 on another fails the build.
4. Extend `.pi/tmp/e2e-audit-plan.md` and its runners **before writing the code**, with an ID that triggers the new behaviour against a running server and asserts it (success **and** refusal path). An ID in the plan that does not run fails the run; a behaviour without an ID is an incomplete change.
5. Update `docs/` (`manage-users-and-server-settings.md` for behaviour, `api-reference.md` for fields, `cli-reference.md` for commands) — edit the `.md` only; CI builds the site.

Gating/admin controls (lockout thresholds, allow-lists, enable/disable) are security changes: they need the audit row, the setting entry in Server Settings metadata, and a CLI equivalent under the "Configuration Parity" rule.

### Bundled Dependencies Are Requirements

Anything the container image ships — Node.js, `@trailhq/trail-code` (`trail`), the Pi SDK sidecar — is a **hard requirement**, not a maybe-present dependency. Do not add fallback binaries, dual package names, "try X then Y" branches, or degraded modes for their absence: the image guarantees them, and a host install is the operator's responsibility (documented under Prerequisites). A missing bundled tool should fail visibly, not silently reduce capability.

### Logging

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

## API Design

### Explicit OpenAPI operation IDs

Every new FastAPI route that is included in the OpenAPI schema **MUST** set an explicit `operation_id` (camelCase, derived from the handler name). Do not rely on FastAPI auto-generated operationIds (they produce unstable `*_get` / path-suffix forms). Routes with `include_in_schema=False` (SPA/static) skip this.

### Configuration Parity

For request-tunable analysis settings, keep these interfaces in sync:
1. Environment variable (server-level default)
2. API payload field (per-request override)
3. CLI option (command-line flag)
4. Config file (`~/.config/rootcoz/config.toml` per-server setting)

Client-only transport settings and server-only deployment settings stay scoped to their owning interface.

When adding a new analysis setting:
1. Add the field to `Settings` in `config.py`
2. Add the corresponding request field to `BaseAnalysisRequest` (or `AnalyzeRequest`) in `models.py`
3. Add the field to `_merge_settings()` in `main.py` so request values override env defaults
4. Add the CLI option to the relevant command in `cli/main.py`
5. Add the field to `ServerConfig` in `cli/config.py`

**Helm chart parity (bootstrap-only):** When adding environment variables that **cannot** be configured via Server Settings UI, also update the Helm chart:

- Sidecar AI keys (`GEMINI_API_KEY`, `ANTHROPIC_API_KEY`, Vertex mount path)
- Bootstrap secrets (`ADMIN_KEY`, `ROOTCOZ_ENCRYPTION_KEY`)
- Container runtime env (`XDG_*`, auto-derived `SECURE_COOKIES`, `PUBLIC_BASE_URL` derivation)
- Routing templates (Route/Ingress)

DB-configurable `Settings` fields do **not** require Helm chart changes — users set those after login in Server Settings.

Exceptions (server-level only, no payload equivalent):
- **State must be readable at a glance (UX rule):** never encode state in a tiny icon or a hover. An account that is `disabled` or `locked (3/5)` carries a coloured badge (green active / amber locked / muted disabled), and the row itself is muted when disabled; a switch reflects its state visibly. Colour alone is not enough either — pair it with text, so the state survives a screenshot and a colour-blind reader.
- **One control per setting (UX rule):** a setting is edited in exactly one place, and that place carries its label, env var, source, reset and history. Never render the same value twice (a row plus a card field, or a "Managed via … above. Current: X" echo) — move the affordances to the single owner instead.
- **No decorative metadata (UX rule):** a machine identifier (env var, internal key) is never printed as permanent body text on a row — it is noise for the person reading the screen. Keep it discoverable instead: a tooltip/copy affordance on the label, and search must match it. Same test for any "Current: X" / "Managed via …" echo: if it repeats what the control already shows, delete it.
- **Empty must look empty (UX rule):** a control must never imply content that is not there. An unset secret renders like any other empty value — `(empty)`, no masked dots, no reveal affordance; the API exposes `is_set` so the UI never has to guess. No placeholder row, no disabled control that looks active, no "Not configured · Configure…" link hiding an editor that could simply be shown.
- **Known values are picked, never typed (UX rule):** if the server can enumerate the valid values (roles, log levels, auth modes, exporters, providers, usernames), the settings page uses **one** searchable picker component — the same element for every list, single- or multi-select, and searchable **regardless of how short the list is**. Consistency is the point: one component to maintain, one behaviour to learn, no case-by-case dropdown. Server-side validation rejects anything outside the set, and only genuine free entry (SSO names not yet provisioned) stays typed.
- **One console (UX rule):** if an admin can change a value at runtime, it belongs in **Server Settings**, editable, with an env var only as the deployment default. Reserve env-only for values that genuinely cannot live there: `ADMIN_KEY`/`DB_PATH`/`DEBUG` (needed before the settings store exists, or a bootstrap secret) and deployment secrets that must never be readable through the API. Do not add a setting to the env-only list to avoid designing its UI.
- `ADMIN_KEY` — server-only bootstrap secret for admin superuser authentication; never expose via request payloads, CLI flags, or shared config files. Rotating `ADMIN_KEY` only affects the bootstrap admin login — delegated admin API keys use `ROOTCOZ_ENCRYPTION_KEY` for HMAC hashing and are not affected by `ADMIN_KEY` rotation.
- `DEFAULT_USER_ROLE` — server-only default role for new user registrations (`viewer`, `reviewer`, or `operator`); never expose via request payloads or CLI flags
- `ADMIN_WAIT_APPROVE_MSG` — server-only custom message appended to admin approval notices; tells users how to get approved
- `ALLOWED_USERS` — comma-separated **write** allow-list, evaluated **after** authentication: when set, only the listed usernames may perform create/modify actions; when empty there is no username restriction and each user's role decides what they may do. Admins always bypass. It exists for deployments where a wide population can authenticate — self-registration, or a trusted proxy/SSO via `TRUST_PROXY_HEADERS` — and creation **and** writes must stay limited to a known team (added with that hardening in #33): it is enforced at registration, at the first SSO login, at proxy provisioning, and on the protected write routes, not only the last of those. It never grants a permission: a listed reviewer is still only a reviewer. **Admin-editable in Server Settings** (DB override beats the env default) — an admin bypasses it, so it cannot lock them out.
- `DEBUG` — server reload toggle
- `ENABLE_GITHUB_ISSUES` — server capability toggle for GitHub issue creation
- `ENABLE_REPORTPORTAL` — server capability toggle for Report Portal integration
- `RP_PUSH_CLASSIFICATIONS` — server-only toggle for including classification (defect type mapping) in Report Portal pushes (default: True)
- `RP_PUSH_ROOTCOZ_URL` — server-only toggle for including rootcoz analysis URL comment in Report Portal pushes (default: True)
- `RP_PUSH_TRACKER_LINKS` — server-only toggle for including Jira/GitHub issue links as external system issues in Report Portal pushes (default: True)
- `GREENWAVE_*` settings — server-level configuration parity exception (no analysis-request payload equivalent; intentionally runtime-editable via Server Settings → `Results exporters` → `Greenwave` per the One Console rule, with no restart required; `greenwave_auth_mode` itself is DB-only; `GREENWAVE_API_TOKEN`, `GREENWAVE_OIDC_CLIENT_SECRET`, and `GREENWAVE_BASIC_PASSWORD` are sensitive). Human review is the sole waiver gate (any human-reviewed failure may be waived). Waiver pushes accept `subject_identifier`, `testcase`, `product_version`, and optional `waiver_comment` as optional per-push query params (alongside the shared `child_job_name`/`child_build_number` scope params): for the 3 required gating identifiers (`subject_identifier`, `testcase`, `product_version`), when an explicitly configured (non-empty) `GREENWAVE_DEFAULT_*` template has any unresolved placeholder (e.g. `{tag}` or `{ver}` missing), RootCoz never silently substitutes raw job values — on the backend/API/CLI, `resolve_greenwave_defaults` fails closed (`""`) and `validate_push_fields` / `push` reject any gating field containing an unreplaced `{placeholder}` token with HTTP `422` before calling WaiverDB; in the Report UI (`Push to Greenwave` dialog), the input is pre-filled with the editable format string (resolved placeholders substituted, unresolved `{name}` tokens kept verbatim) alongside an inline hint telling the user to replace the placeholder(s) (or add a build tag), while keeping **Push to Greenwave** disabled and omitting placeholder-bearing `subject_identifier` / `product_version` values from the suggestions query (and `suggest_greenwave_testcases` ignores any placeholder-bearing params server-side so Greenwave `/decision` is never probed with an unreplaced `{placeholder}`) — whereas an **unset/blank** template uses its generic fallback (`subject_identifier`: `{tag}` from built-in build-tag extraction or a custom `GREENWAVE_TAG_PATTERN` match → `{job_name}-{build_number}` / `{job_name}`; `testcase`: `{job_name}`, child job name when child-scoped; `product_version`: child-first `job_metadata.version`, staying empty/`422` if unset); explicit blank/whitespace overrides or unreplaced `{placeholder}` tokens still return `422` for those 3 gating identifiers. `waiver_comment` is optional everywhere and never returns `422` (no `Tracked in <urls>` fallback chain): omitting it uses CLI `greenwave_waiver_comment` (CLI only) then `GREENWAVE_DEFAULT_WAIVER_COMMENT` if resolved — a `GREENWAVE_DEFAULT_WAIVER_COMMENT` template with an unresolved placeholder is silently suppressed (base structured comment only — never raises `422` and never emits literal `{placeholder}` tokens) — while explicit blank/whitespace suppresses configured defaults and sends only the 3-line base structured comment (`Pushed by: <user>. Reviewed by: <human reviewers>.\nReviewed in RootCoz: <report_url>.\nClassification: <unique classifications>.`, with Line 2 falling back to `Reviewed in RootCoz (<job_name> #<build_number>).` / `Reviewed in RootCoz (<job_name>).` / `Reviewed in RootCoz.` when `PUBLIC_BASE_URL` is unset, and any optional comment appended on a new line below `Classification: ...` preserving intentional `\n` line breaks while stripping ANSI/bidi/other control characters and URL userinfo). Child-scoped pushes resolve `team`/`tier`/`version` from child DB `job_metadata` → matching `metadata-rules.yaml` (`METADATA_RULES_FILE`) when no DB row exists for the child → parent metadata, both server-side (`_build_export_context`) and via `child_metadata` on `GET /results/{job_id}`; no other request-tunable fields.
  - `GREENWAVE_POLICY_URL` (`greenwave_policy_url`): optional non-sensitive runtime-editable Greenwave decision/policy API URL (default `""`, e.g. `https://greenwave.example.com/api/v1.0`) for read-only `GET /policies` and `POST /decision`, sharing `GREENWAVE_CA_BUNDLE` and `GREENWAVE_VERIFY_SSL`. Powers Server Settings **Import defaults from Greenwave** (`GET /api/admin/greenwave/policies`, CLI `rootcoz admin greenwave policies` — deriving `<prefix>-v{ver}` for `GREENWAVE_DEFAULT_PRODUCT_VERSION` when every matched `product_versions` pattern places `v` right after the shared prefix (before version digits or `*`), and `<prefix>-{ver}` otherwise, while keeping `<prefix>-{tag}` for `GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER`) and Report UI ranked testcase suggestions (`GET /api/results/{job_id}/greenwave-suggestions`, CLI `rootcoz results greenwave-suggestions JOB_ID`).
  - `GREENWAVE_PRODUCT` (`greenwave_product`): optional non-sensitive runtime-editable persisted product/policy filter (default `""`). Scopes both admin default import (`GET /api/admin/greenwave/policies` when `?query=` is omitted; passing `?query=` overrides it) and per-job policy suggestions (`GET /api/results/{job_id}/greenwave-suggestions`).
  - `GREENWAVE_TAG_PATTERN` (`greenwave_tag_pattern`): optional non-sensitive runtime-editable regex override (default `""`). When unset, RootCoz automatically extracts standard versioned build tags from `result.tags`, capturing `{ver}` as the numeric version without a leading `v` (e.g. `v1.2.3.el9-4` → `{tag}`, `{ver}=1.2.3`; `1.2.3-4.el9` → `{ver}=1.2.3`), ignoring non-version tags. When set, overrides the built-in extractor for non-standard CI tag formats (matched against `result.tags`, first match wins), exposing `{tag}` plus named capture groups `(?P<name>...)` as template placeholders across all 4 `GREENWAVE_DEFAULT_*` templates (reserved names `job_name`, `build_number`, `team`, `tier`, `version`, `tag` disallowed; safety checks reject nested quantifiers, alternations inside repeating groups, multiple unbounded wildcard/broad quantifiers in the same branch (`.*`, `\S+`, `\w+`, `[^...]+`), adjacent overlapping variable-length/unbounded quantifiers (`a?a?`, `a{0,3}a+`, `\d+\d+`), patterns exceeding the backtracking choice-budget cap (`64`, blocking chained alternations/optionals like `(?:a|aa)`×N or `(?:\.a)?`×N), and any `(?...)` extension other than `(?:...)` and `(?P<name>...)` — disallowing inline flags/comments, lookarounds, conditionals, atomic groups, and backreferences; extracted vars exposed as `greenwave_tag_vars` on `GET /results/{job_id}`, allowlisted in sparse `?fields=`).
  - `GREENWAVE_DEFAULT_SUBJECT_IDENTIFIER`, `GREENWAVE_DEFAULT_TESTCASE`, `GREENWAVE_DEFAULT_PRODUCT_VERSION`, `GREENWAVE_DEFAULT_WAIVER_COMMENT` (`greenwave_default_*`): optional non-sensitive runtime-editable template settings (default `""`) supporting `{job_name}`, `{build_number}`, `{team}`, `{tier}`, `{version}`, plus `{tag}` and `{ver}` (from built-in automatic build-tag extraction when `GREENWAVE_TAG_PATTERN` is unset, capturing `{ver}` without a leading `v`) or `{tag}` and named capture groups from a custom `GREENWAVE_TAG_PATTERN` — and whenever `{ver}` resolves empty (including when no build tag is present or a custom `GREENWAVE_TAG_PATTERN` has no `ver` capture group), it falls back to `job_metadata.version` with any leading `v` stripped so `GREENWAVE_DEFAULT_PRODUCT_VERSION` templates like `<prefix>-v{ver}` / `<prefix>-{ver}` still populate from job metadata; for the first three gating identifiers, when a configured template has any unresolved placeholder (e.g. `{tag}` or `{ver}` missing), RootCoz never falls back to raw job values — on the backend/API/CLI `resolve_greenwave_defaults` fails closed (`""`) and `validate_push_fields` / `push` reject any gating field (`subject_identifier`, `testcase`, `product_version`) containing an unreplaced `{placeholder}` token with HTTP `422` before calling WaiverDB, while in the Report UI (`Push to Greenwave` dialog) the input is pre-filled with the editable format string (resolved placeholders substituted, unresolved `{name}` tokens kept verbatim) alongside an inline hint telling the user to replace the placeholder(s) (or add a build tag), keeping **Push to Greenwave** disabled and omitting placeholder-bearing `subject_identifier` / `product_version` values from the suggestions query (and `suggest_greenwave_testcases` ignores any placeholder-bearing params server-side so Greenwave `/decision` is never probed with an unreplaced `{placeholder}`) — while an unset/blank template uses its generic fallback (`subject_identifier`: `{tag}` → `{job_name}-{build_number}` / `{job_name}`; `testcase`: `{job_name}`; `product_version`: child-first `job_metadata.version`, staying empty/`422` if absent). `GREENWAVE_DEFAULT_WAIVER_COMMENT` is optional (never `422`): when resolved it pre-fills the optional UI comment and appends to the base structured comment when `waiver_comment` is omitted on API/CLI (after CLI `greenwave_waiver_comment`), while a template with an unresolved placeholder is silently suppressed (base structured comment only — never raises `422` and never emits literal `{placeholder}` tokens), and explicit blank/whitespace also suppresses it and sends only the base structured comment.
  - `GREENWAVE_SSO_AUDIENCE` (`greenwave_sso_audience`): optional RFC 8693 target audience for `sso`-mode WaiverDB writes. Non-sensitive, visible only while `sso` is the selected mode, editable at runtime. When unset, the caller's refreshed Red Hat SSO access token is forwarded directly.
  - `GREENWAVE_KRB5_REALM` (`greenwave_krb5_realm`): optional `kerberos`-mode service realm — unset (default) passes the bare target hostname as a GSSAPI hostbased service (`<service>@<host>`) so `krb5.conf` (`[domain_realm]` / `default_realm`) resolves the service realm (avoiding MIT Kerberos escaping `@REALM` into the hostname); set only when you need to explicitly pin `<service>/<host>@<REALM>` (e.g., cross-realm deployments where `krb5.conf`'s `[domain_realm]` does not map the target host to the desired service realm).
  - `ENABLE_GREENWAVE` (`enable_greenwave`): tri-state — when unset, enabled automatically if a mode is selected and its required fields are configured; `false` forces off; `true` without a mode warns and stays off.
- `ENABLE_AUTO_REVIEW` — server capability toggle for auto-review of matching failures; when disabled, failures are never automatically marked as reviewed
- `AUTO_PUSH_EXPORTERS` — server-only comma-separated list of exporter plugins to auto-push to when every failure has been **auto**-reviewed by `rootcoz-ai` (a failure a human reviewed stops the automatic push, so a push is never attributed to the AI for human work); empty disables auto-push; requires `ENABLE_AUTO_REVIEW` to also be enabled; exporters declaring `requires_subject_identifier` (Greenwave) are skipped
- `ROOTCOZ_ENCRYPTION_KEY` — server-only secret for at-rest encryption AND HMAC secret for all API key hashes (admin and user); never expose via request payloads, CLI flags, or shared config files. **Rotating this key invalidates both encrypted data (tokens) and all stored API key hashes (admin and user)** — operators must re-issue all API keys after rotation. Stored sessions use plain SHA-256 hashing (no HMAC) and are NOT affected by key rotation.
- `LOG_LEVEL` — server log verbosity
- `PUBLIC_BASE_URL` — trusted server-only origin for building absolute links; never derive from request headers to prevent host-header injection
- `METADATA_RULES_FILE` — server-only path to metadata classification rules file
- `SECURE_COOKIES` — server-only deployment toggle for HTTPS cookie flags (default: True, set False for local HTTP dev)
- `TRUST_PROXY_HEADERS` — server-only trust toggle for reverse-proxy user identification; only enable behind a trusted proxy. When enabled, `X-Forwarded-User` satisfies authentication for all routes without requiring API key registration — the proxy is the authentication boundary.
- `VAPID_CLAIM_EMAIL` — server-only contact email for VAPID claims (Web Push notifications)
- `RECORD_TRANSCRIPTS` — server-only toggle for pi-sidecar session transcript recording (>= 4.12.0); applies immediately via the sidecar runtime toggle (>= 4.14.0, no restart). Registered in Server Settings → AI; rootcoz also persists the value to `/data/pi-sidecar/env` (sourced by the container entrypoint on boot) so restarts keep it. The entrypoint captures the pristine deployment value in `ROOTCOZ_DEPLOY_RECORD_TRANSCRIPTS` before sourcing the bridge, so resetting a DB override pushes the deployment value to the running sidecar instead of falling back to the bridged boot env. Admin-only retrieval: `GET /api/admin/transcripts`, `rootcoz admin transcripts list/show`
- `VAPID_PRIVATE_KEY` — server-only VAPID private key for Web Push notifications; never expose via request payloads, CLI flags, or shared config files
- `VAPID_PUBLIC_KEY` — server-only VAPID public key for Web Push notifications; auto-generated with `VAPID_PRIVATE_KEY` if not set
- Security-sensitive credentials for preview/create-issue endpoints (`GITHUB_TOKEN`, `TESTS_REPO_URL`, Jira credentials, `REPORTPORTAL_URL`, `REPORTPORTAL_API_TOKEN`, `REPORTPORTAL_PROJECT`) — these use deployment config, not per-request overrides

Request-tunable settings with full config parity (env, API payload, CLI, config.toml, Server Settings):
- `prow_url` — Prow Deck base URL (server default; overridable per request via `UnifiedAnalyzeRequest`)
- `gcs_bucket` — GCS bucket for Prow artifacts (server default; overridable per request)

Request-only fields on `UnifiedAnalyzeRequest` (per-build, no server-level default):
- `prow_job_name` — Prow job name for prow source analyses
- `build_id` — Prow build ID (numeric string; may exceed JavaScript safe integer range)
- `gcs_prefix` — GCS path prefix, unique per Prow build (e.g. `pr-logs/pull/org_repo/pr/job/build_id`). When empty, auto-resolves via prowjob.json or pr-logs/directory pointer.
- `raw_xml` — raw JUnit XML content for file source
- `failures` — raw failure list for raw source
- `team`, `tier`, `version` — optional per-job filter metadata on `BaseAnalysisRequest` (`team` ≤ 64, `tier` ≤ 32, `version` ≤ 64, trimmed, empty ⇒ unset, invalid ⇒ `422`); per-field precedence is request → `metadata-rules.yaml` → empty, never overwriting an existing non-NULL stored column, audited via `job.metadata_set` with `trigger: "ingest"` and per-field `sources` (`request` vs `rules`)

### Sensitive Data Handling

Sensitive data (passwords, API tokens, credentials) must be:
1. **Encrypted at rest** — use `encrypt_sensitive_fields()` before storing to the database
2. **Stripped from responses** — use `strip_sensitive_from_response()` before returning to API consumers
3. **Never logged or pasted** — do not log passwords, tokens, or credentials at any log level, and never paste a live cookie, bearer token or API key into a PR body, a doc, a transcript or captured e2e evidence

Sensitive fields: `jenkins_password`, `jenkins_user`, `jira_api_token`, `jira_pat`, `jira_oauth_client_secret`, `jira_atst_token`, `jira_email`, `jira_sa_token`, `github_token`, `tests_repo_token`, `reportportal_api_token`, `datadog_api_key`, `datadog_app_key`, `greenwave_api_token`, `greenwave_oidc_client_secret`, `greenwave_basic_password`, `smtp_password`, `slack_webhook_url`, `vapid_private_key`

Encryption uses Fernet (AES-128-CBC + HMAC-SHA256). Set `ROOTCOZ_ENCRYPTION_KEY` env var for production; falls back to an auto-generated file-based key under `$XDG_DATA_HOME/rootcoz/.encryption_key` (default: `~/.local/share/rootcoz/.encryption_key`) for development.

**Exception:** a response that carries a raw API key carries it exactly once and always sets `Cache-Control: no-store`. Those responses are `POST /api/auth/register` (at registration time), `POST /api/auth/sso/create` (only when the first-login choice screen created the account — never for `link`, a resolved login or the device flow), `POST /api/auth/rotate-key` and `POST /api/admin/users/{username}/rotate-key` (`new_api_key`), and the admin user create/update routes when they mint a key. The rule is the property, not the list: a raw key is never returned by a second response and cannot be read back; every other response, log line and audit row carries its hash only.
