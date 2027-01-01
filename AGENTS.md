# Project Coding Principles

Keep this file under 28 KB: some agents stop reading at 32 KiB. It holds the rules that always apply. Put reference detail in `dev-docs/`.

**MANDATORY: before you change one of these areas, read its file in full.** The rules in it are as binding as the ones here.

| Before you change | Read |
|---|---|
| login, SSO, sessions, users, roles, permissions, public routes | `dev-docs/auth.md` |
| backend modules, analysis, signatures, auto-review, stored results, streams, reports, logging | `dev-docs/architecture.md` |
| anything under `frontend/` | `dev-docs/frontend.md` |
| a setting, environment variable or request field | `dev-docs/settings.md` |
| Jira, GitHub, Report Portal, Datadog, Greenwave / WaiverDB, exporters, cloning, credentials, issue creation | `dev-docs/integrations.md` |
| pages under `docs/` | `dev-docs/docs-site.md` |
| AI calls, chat tools, `pi-sidecar`, model resolution, `.rootcoz/` | `dev-docs/ai-and-sidecar.md` |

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

**Before every commit, run the tests the change can affect, and they must pass.** CI runs all of `tox` on every PR, so do not repeat the full suite locally for a small change.

| Changed | Run locally |
|---|---|
| Only text (`*.md`, `docs/nav.json`, comments) | Nothing, unless a test reads that file (`git grep -l '<file name>' tests`): then only those tests |
| Only tests | The changed test files |
| Backend code | The tests of the changed modules and their callers: `uv run --extra tests pytest <paths> -q` |
| Frontend code | In `frontend/`: `npm run build` and the affected tests (`npx vitest run <paths>`) |
| `chart/` | `uvx --with tox-uv tox -e chart` |
| Shared or wide changes (`storage.py`, `config.py`, auth, dependencies, `tox.toml`, many modules) | The tox environments they affect |

A failure the change did not cause does not block the commit: prove that it is unrelated and report it in the PR. **The PR merges only when CI is green.**

The tox environments, run with `uvx --with tox-uv tox -e <name>`:
- `backend` — Python tests via `uv run pytest tests/ -q`
- `frontend` — Frontend build (`vite build`) + Vitest tests (`npm test`)
- `chart` — Helm lint + template smoke tests. Needs [Helm 3](https://helm.sh/docs/intro/install/); installs it if missing

### End-to-end means the real product (MANDATORY)

**An e2e test exercises the real product on a running instance, not a mock of it.** For a **UI path** that means a real browser driving the real UI — not jsdom, not Testing Library, not Vitest, not a unit suite. For an **API-only change** the e2e step is a real request against a running instance; `curl` is the tool, there is no UI to drive, and no screenshot is expected.

- `tox -e backend`, `tox -e frontend`, `tox -e chart` and `prek` are **suites**. They prove the code compiles and its contracts hold — never that a behaviour works.
- Every e2e claim carries the evidence its path produces: **UI path** — the URL, the clicks, a screenshot, and the console/network errors; **API path** — the exact request (method, URL, status) and the response body. Capture with credentials trimmed.
- Verdicts are `pass` / `fail` / `blocked`; a `blocked` names the exact request or URL that failed.
- **"Covered by unit tests" is not an acceptable reason** to skip e2e. An undeployed branch is verified by running that branch's own dev server or API from its worktree on a free port — never by restarting the maintainer's container.

### Unit-Test Hygiene (MANDATORY)

Keep the unit-test suite lean, readable, and coupled to behavior rather than implementation trivia. Every new or modified test (Python and frontend) MUST follow these six rules:

1. **Table-driven / parametrized (`@pytest.mark.parametrize`, `it.each`):** One test per invariant. Never copy-paste separate test functions for each input/expected pair, status code, role, or error case — extract shared fixtures/helpers instead of repeating mock/DB seeding.
2. **No test theater:** Never write tests for test helpers, fixtures, conftest spies, or private test-file utilities, and never duplicate identical assertions across multiple classes or files.
3. **Extend existing module files — no per-PR micro-files:** Add new tests to the owning module's test file (e.g., `tests/test_ai_client.py`, `tests/test_settings_registry.py`), not standalone `test_issue_NNN.py` or `test_<pr_feature>.py` files. Bump monotonic version-floor checks in place instead of appending one test per PR, and never maintain static mirrors of production registries/constants already enforced dynamically.
4. **Behavior and state over cosmetic CSS/prose:** Assert user-visible behavior, state transitions, permissions, and HTTP/data contracts — never exact Tailwind utility classes, icon markup, exact error/UI prose, or log-wording trivia.
5. **No doc or source-text grepping:** Never inspect `inspect.getsource(...)`, `entrypoint.sh.read_text()`, `Dockerfile`, TSX source, or markdown prose to verify runtime behavior. The only allowed exceptions are explicitly mandated architectural contract tests (`test_audit_coverage.py`, `test_public_routes.py`, `test_cli_parity.py`, `test_allow_list_coverage.py`, `test_sso_settings_metadata.py`, `test_sidecar_version_parity.py`, `test_dockerfile.py`).
6. **Public contracts over private helpers and stdlib tautologies:** Test through public APIs, routes, and custom validators — never test Pydantic default values, `model_dump()` echoes, `Literal`/enum stdlib validation, constant-array echoes, or trivial private helpers.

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

### Provider-Agnostic AI Integrations (MANDATORY)

**AI providers are discovered dynamically from `pi-sidecar`; new code must stay provider-agnostic.**

- **Never write per-provider special cases, hardcoded provider workarounds, or provider-specific fixes.** Dynamic provider IDs, model catalogs, and capabilities (such as reasoning support) come from `pi-sidecar` — never from branching on a specific provider name or vendor quirk.
- **Preserve RootCoz's existing compatibility layer:** RootCoz owns the public compatibility aliases (`claude`/`gemini` → sidecar provider IDs), ambient credential resolution, and the offline fallback model snapshot (`src/rootcoz/ai_client.py`). When touching those shared paths, keep deployed credential names and public aliases working without adding new provider-specific branches.
- **Fix the shared provider-agnostic path.** When one provider behaves differently across surfaces (analysis, peer debate, chat, support chat, settings, CLI, or UI pickers), find and fix the shared provider-agnostic code path — and eliminate any duplicated selector, normalization, or catalog logic instead of patching one surface or one provider.

### Tech Stack

- **Backend**: Python + FastAPI + SQLite (aiosqlite)
- **Frontend**: Vite + React 19 + TypeScript + Tailwind CSS + shadcn/ui (in `/frontend/`)
- **AI Integration**: Pi SDK sidecar — Node.js service wrapping the Pi coding agent SDK. Provides Claude (via Vertex or Anthropic API), Gemini (via Google API), and other native API or custom providers discovered by pi-sidecar. No bash in analysis/chat tool lists. `AI_PROVIDER` env var selects a provider (`claude`, `gemini`, or any exact sidecar provider ID).
- **CLI**: `rootcoz` CLI tool for querying the API — run `rootcoz --help` for available commands. Sub-commands include `results`, `history`, `comments`, `classifications`, `metadata`, `failure`, `chat`, `reports`, `config`, `auth`, `admin`, `admin-chat`

### Backend Module Layout

All backend code is in `src/rootcoz/`. The full module map is in `dev-docs/architecture.md`.

**Dependency direction:** `main` → `sources/` + `engine/` + `exporters/` + `auth/`. `sources/` → `engine/`. `engine/` never imports `sources/` or `exporters/`, and `auth/` never imports `main`. New plugins go in their own file and registry:

- CI source: `sources/`, registered in `sources/registry.py`
- Exporter: `exporters/`, added to `_create_exporter()` in `main.py`
- Auth mechanism: `auth/`, registered in `auth/registry.AUTH_CHAIN`; the approval gate stays in `auth/approval.py`

### Frontend Patterns

- **State**: Page-scoped `useReducer` (e.g., `ReportContext` for the report page) — each page owns its own context; do NOT introduce global state (Redux, Zustand, etc.)
- **API**: Centralized `api.get/post/put/delete` wrapper in `lib/api.ts` — do NOT use raw `fetch` calls
- **Theme**: colors come only from the tokens in `frontend/src/theme.css`; a new token needs a dark and a light value. Reuse `components/ui/*` and `CONTROL_CLASS`.
- **URL state**: views, filters, tabs and paging persist through the helpers in `frontend/src/lib/urlState.ts`. Never put secrets in URLs.
- **Settings UI**: one control per setting, visible state with text and not only color, empty looks empty, known values are picked from the shared picker, runtime-editable values live in Server Settings.

### Server Settings Page

**SSO provider settings are declared on the provider class** in `auth/sso/`, never listed by hand in the registry. See `dev-docs/auth.md`.

Every **other** new environment variable added to `Settings` in `config.py` — i.e. anything not declared on an SSO provider, including deployment-wide SSO settings such as `SSO_ALLOWED_DOMAINS` and state/device TTLs — **MUST** be registered once as a `SettingSpec` in `src/rootcoz/settings_registry.py` (under `_RAW_CATEGORY_LAYOUT`):
1. Place its `SettingSpec` under the appropriate category tab (tab order is emitted to the frontend via `category_order`, so `ServerSettingsPage.tsx` needs no mirrored list)
2. Set `sensitive=True` if it contains passwords/tokens/keys, `restart_required=True` if it requires a restart, `defaults_hidden=True` if it should not appear in `/api/default-server-settings`, and any UI metadata (`options`/`options_source`, `visible_when`, `group`, `hint`, `value_traps`) or post-write hook flags (`log_file_hook`, `sidecar_bridge`, `jira_verified_invalidating`) on that same `SettingSpec`

### Documentation Site (`docs/`)

User docs live in `docs/*.md` and `docs/nav.json`. Edit only those. **Never run `pi-docsite` in a PR and never commit generated files**; CI builds the site after merge. Link between pages with `.html`. Details: `dev-docs/docs-site.md`.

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
- **Never**: `bash`, `exec`, `write`, `edit` — the AI must not execute arbitrary commands or modify files
- Custom tools define exactly which API endpoints the AI can call — nothing else is reachable
- Analysis uses exactly `["read", "ls", "find", "grep"]`, without `subagent`. Data tools are separate read-only HTTP custom tools, listed in `dev-docs/ai-and-sidecar.md`.

### CLI Parity

Every new API endpoint MUST also be supported via the `rootcoz` CLI tool. When adding a new endpoint:
1. Add the client method to `src/rootcoz/cli/client.py`
2. Add the CLI command to `src/rootcoz/cli/main.py`
3. Add tests for both in `tests/test_cli_client.py` and `tests/test_cli_main.py`

**Exceptions (no CLI equivalent needed):**
- SSE streaming endpoints (`/api/navbar/stream`, `/api/dashboard/stream`, `/api/results/*/stream`, `/api/admin/token-usage/stream`, `/api/chat/*/stream`, `/api/admin/chat/stream`, `/api/admin/logs/stream`) — CLI is a one-shot tool, not a long-lived stream consumer. Equivalent GET endpoints remain available for CLI use.
- SPA bootstrap helpers (`/api/auth/needs-key`) — browser-only identity probes with no CLI use case
- The browser SSO routes — `/api/auth/sso/{provider}/login`, `/api/auth/sso/{provider}/callback`, `/api/auth/sso/ticket`, `/api/auth/sso/create`, `/api/auth/sso/link` — their credential exists only inside the browser. The CLI uses the device flow (`rootcoz auth sso`) instead.

`tests/test_cli_parity.py` checks this list against the route table.

### Mock Server Parity (`e2e/mock-servers/`) — MANDATORY

Every new external integration, outbound HTTP/network endpoint, auth mode, or protocol call added to RootCoz **MUST** also be added to `e2e/mock-servers/` in the same PR:
1. Implement the matching mock endpoint/protocol in `e2e/mock-servers/` (`app.py` / `serve.py`) and register its route and fault key in `e2e/mock-servers/annotations.yaml`.
2. Add live verification in `e2e/mock-servers/tests/test_clients_live.py`, add its test case row to `e2e/TESTPLAN.md` in the same PR, and pass `./e2e/run.sh check` + `./e2e/mock-servers/run.sh test`.
3. Whenever **any** file under `e2e/` is modified, every section (`T1`–`T6`) in `e2e/TESTPLAN.md` MUST pass before merging.
4. Never mark an E2E row `blocked` or leave an auth mode or integration untested because the mock server lacks support — extend `e2e/mock-servers/` instead. Sole architectural exemption: SSRF public-IP-pinned paths (such as Web Push in `src/rootcoz/notifications.py`) that refuse private/container-network addresses by construction.
5. Keep `e2e/` 100% generic — zero internal, corporate, or personal references (enforced by `./e2e/run.sh check`).

### Domain Rules

These hold everywhere. Details are in the `dev-docs/` files.

- **Users and roles**: roles are `viewer`, `reviewer`, `operator` and `admin`. Every endpoint needs authentication unless it is on the public list in `dev-docs/auth.md`, which `tests/test_public_routes.py` enforces.
- **SSO**: an external identity is linked by `(provider, subject)` only, never by username or email.
- **`rootcoz-ai`** is the reserved identity for AI actions. Use `AI_SYSTEM_USERNAME`; AI must never override a human classification.
- **Failure signatures**: compare with `storage.signatures_match()`, never a raw column. Never rewrite stored signatures.
- **AI provider and model** resolve in this order: request, the repo's `.rootcoz/settings.json`, Settings DB, environment.
- **Integrations are optional.** Jira errors never crash the analysis. A new exporter implements `Exporter` in `exporters/base.py`.
- **Greenwave** submits waivers only, with metadata from the job and never from server defaults. Unreviewed failures always block a push.
- **LLM-Assisted Fix (PRs/MRs)**: `POST /api/chat-pr/propose` and `POST /api/chat-pr` enforce `resolve_effective_fix_target_repos()` for all callers including admins (`403`, audited `denied`), and write using the caller's own GitHub/GitLab token.
- **SSE** carries real-time updates; the available streams are in `dev-docs/architecture.md`.

### Credentials: Reads May Use the Deployment, Writes Never Do (MANDATORY — every integration)

**Classify every external call as a read or a write.** This holds for every integration, now and later.

- **Reads may use the deployment credential** or a per-repo token: cloning, searching, fetching. Never restrict a read to one host or provider "for safety"; fix the write path instead.
- **Writes always use the requesting user's own credential, with no fallback.** Server settings supply configuration, never identity. Without a credential, block the action with a `400` that names what to add.
- **A write helper cannot resolve a deployment credential**: it takes the credential as a required parameter, has no `Settings` argument, and refuses the deployment's own secret.
- If a helper could do both, it is two helpers. Say in the docs and the issue which calls read and which write.

Details and the known violation in chat cloning: `dev-docs/integrations.md`.

### Issue Creation Uses the User's Own Credentials (MANDATORY)

The write half of the credentials rule. Creating an issue always uses the requesting user's credentials, with no fallback to a server or deployment credential and no exception for the bootstrap `admin`. A caller without credentials gets a `400` that names the setting to add. A write helper takes the credential as a required parameter, has no `Settings` argument, and refuses the deployment's own secret. Details: `dev-docs/integrations.md`.

### Pi SDK Sidecar

All AI calls go through the Node.js sidecar in the same container. Architecture, endpoints and the Python client are in `dev-docs/ai-and-sidecar.md`.

**Version alignment — MANDATORY:** `@myk-org/pi-sidecar` (npm) and `pi-sidecar-client` (PyPI) share one version. Bump both together, use a range and never an exact pin, regenerate both lockfiles, and add no `overrides`. Read the lockfile steps in `dev-docs/ai-and-sidecar.md` first.

### Audit Coverage (MANDATORY)

The audit trail is the only place an admin can learn what happened on the server. **Every new feature that changes server state or touches security MUST be audited in the same PR** — there is no "we'll add audit later".

When adding an endpoint, a setting, a background action or a permission change:

1. Write the row with `record_audit(...)` — one row per attempt, `success`/`failure`/`denied`, a short reason code on failure, and details that name the subject (what was cleared, which field changed, which provider, which reason). A row whose details say nothing is a defect.
2. Never store a credential value, a message body, a comment text or SQL text — names, ids, keys and reasons only. Identity (actor, target, message) is stored verbatim, never redacted.
3. Add the action id to the coverage contract in issue #379, and let `tests/test_audit_coverage.py` enforce it by **control flow**: every non-raising branch of a mutating route must call `record_audit` (directly or through a helper that always does), or the route must be in the full (`AUDIT_EXEMPT`) or partial-branch (`AUDIT_BRANCH_EXEMPT`) list with a written reason. A route that audits one branch and returns 200 on another fails the build.
4. Add rows to the E2E plan of the change **before writing the code**. They trigger the new behaviour against a running server and assert its audit row (success **and** refusal path). A planned row that does not run fails the run; a behaviour without a row is an incomplete change.
5. Update `docs/` (`manage-users-and-server-settings.md` for behaviour, `api-reference.md` for fields, `cli-reference.md` for commands) — edit the `.md` only; CI builds the site.

Gating/admin controls (lockout thresholds, allow-lists, enable/disable) are security changes: they need the audit row, the setting entry in Server Settings metadata, and a CLI equivalent under the "Configuration Parity" rule.

### Bundled Dependencies Are Requirements

Anything the container image ships — Node.js, `@trailhq/trail-code` (`trail`), the Pi SDK sidecar — is a **hard requirement**, not a maybe-present dependency. Do not add fallback binaries, dual package names, "try X then Y" branches, or degraded modes for their absence: the image guarantees them, and a host install is the operator's responsibility (documented under Prerequisites). A missing bundled tool should fail visibly, not silently reduce capability.

### Logging

Use `get_child_logger(__name__)` only: INFO for milestones, DEBUG for details. Never pass `filename=`, add a second handler or install another formatter. The shared log file and its limits are described in `dev-docs/architecture.md`.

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

Every setting that is server-only, and why, is listed in `dev-docs/settings.md`, with the request-tunable and request-only fields. Never expose `ADMIN_KEY`, `ROOTCOZ_ENCRYPTION_KEY` or VAPID private keys through request payloads, CLI flags or shared config files.

### Sensitive Data Handling

Sensitive data (passwords, API tokens, credentials) must be:
1. **Encrypted at rest** — use `encrypt_sensitive_fields()` before storing to the database
2. **Stripped from responses** — use `strip_sensitive_from_response()` before returning to API consumers
3. **Never logged or pasted** — do not log passwords, tokens, or credentials at any log level, and never paste a live cookie, bearer token or API key into a PR body, a doc, a transcript or captured e2e evidence

Sensitive fields: `jenkins_password`, `jenkins_user`, `jira_api_token`, `jira_pat`, `jira_oauth_client_secret`, `jira_atst_token`, `jira_email`, `jira_sa_token`, `github_token`, `gitlab_token`, `tests_repo_token`, `reportportal_api_token`, `datadog_api_key`, `datadog_app_key`, `greenwave_api_token`, `greenwave_oidc_client_secret`, `greenwave_basic_password`, `smtp_password`, `slack_webhook_url`, `vapid_private_key`

Encryption uses Fernet (AES-128-CBC + HMAC-SHA256). Set `ROOTCOZ_ENCRYPTION_KEY` env var for production; falls back to an auto-generated file-based key under `$XDG_DATA_HOME/rootcoz/.encryption_key` (default: `~/.local/share/rootcoz/.encryption_key`) for development.

**Exception:** a response that carries a raw API key carries it exactly once and always sets `Cache-Control: no-store`. Those responses are `POST /api/auth/register` (at registration time), `POST /api/auth/sso/create` (only when the first-login choice screen created the account — never for `link`, a resolved login or the device flow), `POST /api/auth/rotate-key` and `POST /api/admin/users/{username}/rotate-key` (`new_api_key`), and the admin user create/update routes when they mint a key. The rule is the property, not the list: a raw key is never returned by a second response and cannot be read back; every other response, log line and audit row carries its hash only.
