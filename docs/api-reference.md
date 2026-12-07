# API Endpoint Reference

Everything the web UI does goes through the same HTTP API the CLI and the AI chat tools use, so you can script RootCoz from CI, from a shell, or from your own tooling. This page groups the endpoints by what they do, states the minimum role each one needs, and points at the live OpenAPI schema for exact field-level detail.

## Prerequisites
- A running RootCoz server. The examples use `http://localhost:8000`; see [Quickstart](quickstart.html).
- An API key. Register or log in in the web UI, or send `Authorization: Bearer <API_KEY>` with any request.
- The role your call needs: `viewer`, `reviewer`, `operator`, or `admin`. See [Managing Users and Server Settings](manage-users-and-server-settings.html).

## Quick Example

```bash
curl -H "Authorization: Bearer $ROOTCOZ_API_KEY" \
  http://localhost:8000/results/JOB_ID
```

That single authenticated GET returns the stored analysis for one job, including failures, classifications, patterns, classification overrides, tracker links, capabilities, and child jobs. It does **not** include the comment thread — call `GET /results/{job_id}/comments` separately for that.

## Step-by-Step

1. **Authenticate.**

   Send your API key as a bearer token. The `rootcoz_session` cookie set at login works too, and `X-Forwarded-User` works when the server runs behind a trusted proxy with `TRUST_PROXY_HEADERS=true`. A name with no account is provisioned on its first request (`created_via='proxy'`, audited as `auth.proxy_provisioned`), so under `REQUIRE_APPROVAL` that identity is `pending` — and refused with `403` — until an admin approves it; reserved names (`admin`, `rootcoz*`) are never accepted from the header, and a name outside `ALLOWED_USERS` is refused entirely (no row, no session) — the list bounds creation on every path, proxy included.

   ```bash
   curl -H "Authorization: Bearer $ROOTCOZ_API_KEY" \
     http://localhost:8000/api/auth/me
   ```

   `GET /api/auth/me` is the cheapest way to confirm your identity, role, and reports access. Send `OPTIONS` requests freely — CORS preflight bypasses authentication everywhere.

2. **Discover the schema instead of guessing field names.**

   | Path | What it is |
   | --- | --- |
   | `GET /openapi.json` | Full OpenAPI schema, public |
   | `GET /docs` | Swagger UI, public |
   | `GET /redoc` | ReDoc UI, public |

   These three are public so an integrator can read the contract without credentials. Every route in the schema sets an explicit camelCase `operation_id` derived from the handler name, so generated clients get stable method names such as `getJobResult` and `analyzeSubmittedJob`.

   > **Note:** This page is a curated map of the endpoints people actually call. The live schema at `/openapi.json` is the exhaustive list.

3. **Know the role ladder before you script anything.**

   | Role | Can do |
   | --- | --- |
   | `viewer` | Read jobs, results, tests, history, dashboards, reports when granted |
   | `reviewer` | Everything a viewer can, plus comments, chat, review state, classification and pattern overrides, tags, tracker links, personal tokens |
   | `operator` | Everything a reviewer can, plus submit analyses, re-analyze, abort, delete own jobs, push to exporters |
   | `admin` | Everything an operator can, plus delete any job, manage users and roles, server settings, token usage, log stream, admin chat |

   `can_view_reports` is a separate flag from role. Admins always have it; anyone else needs an admin to grant it. Most calls that create or modify data also run against the `ALLOWED_USERS` write allow-list — a deployment-level bound for SSO/proxy setups where a wide population authenticates but only a known team should write. It is empty by default (no username restriction; roles decide), never grants a permission, and is always bypassed for admins. The check is per-handler, not global, so it is enforced on data-modifying routes rather than as a middleware boundary; `tests/test_allow_list_coverage.py` enumerates the mutating routes and fails if one that can write data is added without the check. The exemptions are listed exactly in that test: the authentication routes, the read-only Jira and token-validation lookups, the metadata rules preview, and `DELETE /api/user/ai-credentials/{provider}` — revoking your own key stays possible even if you are off the list, otherwise being removed would leave you holding a credential you cannot remove.

   > **Warning:** A role you do not hold returns `403`, not `404`. `403 Admin access required`, `403 Reviewer access required`, and `403 Operator access required` name the exact gate you hit.

### Public and unauthenticated routes

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/health` | Liveness, returns immediately |
| GET | `/api/health` | Detailed health including database and AI sidecar; returns 503 when the database or the sidecar (probed via its effective port) is unreachable. Dependency probes (read-only DB connectivity check, sidecar, Jenkins, Report Portal) are coalesced behind a single-flight lock and cached for 5 seconds (shared with `/metrics` and invalidated when settings change); in-process checks (`audit`, `result_json`, error rates, uptime) are always fresh. `checks.audit` reports `{status, write_failures}`: `degraded` once an audit row has failed to persist since process start |
| GET | `/metrics` | Prometheus metrics (text exposition format): `rootcoz_requests_total`, `rootcoz_errors_total`, `rootcoz_error_rate`, `rootcoz_errors_by_class`, `rootcoz_health_up`, `rootcoz_active_analyses`, `rootcoz_audit_write_failures`, `rootcoz_oldest_analysis_age_seconds` (the age of the longest-running analysis, from its analysis start — **omitted** when nothing is running or when the age could not be read, never `0`), and the unlabelled `rootcoz_data_used_bytes` / `rootcoz_data_capacity_bytes` / `rootcoz_data_used_ratio` for the filesystem that holds the data directory. `rootcoz_errors_by_class` carries a sample only for a class seen in the window, so an absent `status_class` sample means zero errors of that class; the chart health alert reads it with `rootcoz_requests_total` and cross-checks it against `rootcoz_errors_total`. The probe is storage-agnostic: the same gauges work for an OpenShift PVC, a Docker volume, a bind mount or a plain directory, because they measure whatever filesystem backs the data dir — on a shared node filesystem the number can include other tenants' usage, so read it as free space on that filesystem, not as a per-volume quota. The data gauges are **omitted when the filesystem probe fails**, never reported as `0`. The endpoint is unauthenticated, so the absolute used and capacity byte counts of the data filesystem, and the longest running analysis' age, are visible to anyone who can reach it — numbers only, no content, no path and no job names |
| GET | `/api/releases/latest` | Proxies GitHub release metadata (version, changelog) plus `server_version` and `update_available` so clients can tell an update notice from a What's New popup. The server authenticates the upstream GitHub read with `GITHUB_TOKEN` when configured (never exposing any secret in the response), fetches unauthenticated when unset, and caches upstream failures for 60 seconds (invalidated if `GITHUB_TOKEN` changes) while serving the last cached list or an empty fallback |
| GET | `/openapi.json`, `/docs`, `/redoc` | Schema and interactive API browsers |
| GET | `/guide`, `/guide/{path}` | Versioned static documentation built into the image. Only these are public: `/guide` (redirects `307` to `/guide/`), `/guide/`, `/guide/<page>.html`, `/guide/assets/<asset>` (CSS, JS, images, fonts), `/guide/search-index.json`, `/guide/llms.txt`, and `/guide/llms-full.txt` — narrow static-doc patterns, not a whole-prefix wildcard, so arbitrary non-doc subpaths under `/guide/` require authentication. Files are served from `/usr/share/rootcoz/docs-site` (overridable via `ROOTCOZ_DOCS_SITE_DIR`) with `X-Content-Type-Options: nosniff`, `Content-Security-Policy`, and `Cache-Control: no-cache` headers. When no built site is present, `/guide/` and `/guide/index.html` fall back (`302`) to `https://myk-org.github.io/rootcoz/` and other doc subpaths return `404` |
| POST | `/api/auth/register` | Create a user, returns the raw API key once |
| POST | `/api/auth/login` | Exchange username + API key for a session cookie |
| POST | `/api/auth/logout` | Clear the session and return `idp_logout_url` — where the browser should go to end the provider's session too. Acts only on the caller's own session cookie, so a call with no cookie — or one whose session row is already gone — is a no-op and writes **no audit row**, which is what keeps a public endpoint from being used to flood the trail. A cookie that merely outlived its TTL is a different case: its row still names the provider, so the call is what ends that provider's session, and that is why this route must stay reachable while anonymous. The SPA navigates to the URL unchanged (a non-browser client decides for itself) and the URL already carries `post_logout_redirect_uri` and `client_id`. It is `null` when the session was not SSO-backed, the provider advertises no end-session endpoint (Google, GitHub), the deployment has no `PUBLIC_BASE_URL`, or the provider could not be reached; the local logout has already happened in every case. No `id_token_hint` is sent (the flow keeps no ID token) |
| GET | `/api/auth/needs-key` | Browser-only identity probe |
| GET | `/api/auth/pending-status` | Poll while an account awaits approval |
| GET | `/api/auth/sso/providers` | Which first-party providers this deployment has fully configured, as `{"providers": [{"name", "display_name"}]}`. A half-configured provider is absent, so a client never renders a button that cannot work |
| GET | `/api/auth/sso/{provider}/login` | Starts an **ordinary** browser login: `303` to the provider with a sealed state cookie (PKCE `S256`, nonce). `next` is sanitised to a same-site path. Reachable with no session at all, because signing in is what creates one; a `mode=link` query on a `GET` is refused (`link_requires_post`) — linking has its own row below |
| POST | `/api/auth/sso/{provider}/login?mode=link` | Connects a provider to the account already signed in (reviewer or above) instead of resolving an account. Same `303`-to-the-provider answer with a sealed state cookie; the mode and the starting account are sealed into the attempt, and the flow never creates or claims an account. The `POST` must prove it came from this deployment — `Sec-Fetch-Site: same-origin`, else a matching `Origin`/`Referer` host — because a cross-site navigation a browser makes on its own is not consent from the person; unproven is refused, and so is a missing `PUBLIC_BASE_URL` (`link_cross_site` → the settings page with `?sso_error=link_cross_site`). Refused without a **live** session (`link_requires_session` — an expired cookie names its owner but does not prove they are present). A flow begun by one person and finished with another's session is refused (`link_session_changed`), an account outside `ALLOWED_USERS` cannot attach a provider (`?sso_error=denied`, `not_allowed` in the audit row — the same write rule the ticket route applies, from one shared check), and a **disabled, pending or rejected** account cannot finish one (`?sso_error=denied`, reason in the audit row) even from a session that is still valid. A refusal *after the attempt exists and while a live session remains* — a role change during the round-trip, an identity already on another account, a different session finishing the flow, an account no longer usable — returns to that attempt's destination with `?sso_error=<reason>`, not to `/login`, which bounces a signed-in visitor away before the reason can be read. Two cases still answer `/login?sso_error=…`: refusals at the **start** (a `GET`, no session, a viewer, an unknown mode), where no attempt exists yet, and a session that expired or ended during the round-trip, where there is no signed-in page to return to |
| GET | `/api/auth/sso/{provider}/callback` | Finishes a browser login. Ends in one of: `303` to `next` with a session; `303` to `/login?sso_error=<reason>`; or `303` to `/login#sso_ticket=<ticket>` when the identity matches no account. For a `mode=link` attempt it instead ends at that attempt's destination with `?sso_linked=<provider>` appended (`&` when the destination already has a query) — the provider name is the only value added, and the identity it names is the one just attached to the account. The ticket arrives in the URL **fragment**, which no server or access log sees |
| POST | `/api/auth/sso/ticket` | Describes the identity a first-login ticket stands for: `{ticket}` → `{provider, suggested_username, email_domain, expires_at}`. When the body also contains a non-empty `username` string, the response includes `username_exists: bool` (requires the provider to still be configured; a disabled provider cannot probe). The address itself is never returned. Requires the `rootcoz_sso_ticket` binding cookie set with the ticket, so a leaked link cannot be redeemed elsewhere |
| POST | `/api/auth/sso/create` | Creates an account for that identity: `{ticket, username}` → `{username, status, next, api_key?}` plus the session cookies, with `Cache-Control: no-store`. `api_key` is present **only** when this call created the account, and it is returned once — it is the account's only credential the person has ever seen, so a client must show it and not re-request it (there is no way to read it back). Insert-only — it never adopts an existing account (that is what `link` is for) — and `ALLOWED_USERS`, registration rules, the domain list and the provider's `can_provision_user` all apply (`403` when a provider may not create accounts) |
| POST | `/api/auth/sso/link` | Attaches the identity to an existing account: `{ticket, username, api_key}` → session. The key is verified before the single-use ticket is spent. The server cannot see intent, so a client must ask first: show the provider **and** the account being linked ("Attach Google to alice?") as a distinct confirmation, and post nothing until it is accepted |
| DELETE | `/api/user/identities/{provider}` | reviewer | Unlink one provider from your own account: `{ok, provider}`. `404` when that provider is not connected, `409` when the account is **keyless** and this is its **only** sign-in method — a keyless account may never have been shown its API key, so unlinking the only identity would lock it out. When the account holds a local API key, unlinking the sole SSO provider is allowed because local login remains. Both refusals are audited as `auth.identity_unlink_refused` (`details.reason` is `not_connected` or `last_method`), so a person retrying the refusal, or probing another account's providers, leaves a trail |
| GET | `/api/user/identities` | viewer | The providers linked to your account: `{"identities": [{"provider", "display_name", "email", "created_at"}], "unlinkable": bool, "has_api_key": bool}`. `unlinkable` is `true` when 2+ identities are linked **or** the account holds a local API key. `has_api_key` is `true` when `api_key_hash IS NOT NULL` |
| GET | `/api/admin/users/{username}/identities` | admin | Any account's linked identities, same shape as the self-service route (`{"identities": [{"provider", "display_name", "email", "created_at"}], "unlinkable": bool, "has_api_key": bool}`). `404` for an unknown account |
| DELETE | `/api/admin/users/{username}/identities/{provider}` | admin | Unlink a provider from any account: `{ok, username, provider}`. The last identity of a **keyless** account is refused (`409`) — `disabled` is the way to cut access. When the account holds a local API key, unlinking the sole provider is allowed. `404` for an unknown account or a provider that is not connected. Both refusals are audited as `auth.identity_unlink_refused` with `details.as_admin: true` |
| POST | `/api/auth/sso/device/start` | Opens a CLI device flow: `{provider?, client_name?}` → `{device_code, user_code, verification_uri, expires_in, interval}`. The `device_code` is a secret shown once; the `user_code` is what a human types. `404` when no provider is configured, `400` for an unknown provider or a client name over 200 characters, `429` when live pending codes hit the global cap (500) or the per-caller cap (50) — either limit suffices, the route is anonymous, and the hourly purge is far slower than a caller can insert |
| POST | `/api/auth/sso/device/poll` | `{device_code}` → `{"status": "pending"}` until a person approves, `{"status": "slow_down", "interval": n}` for a poll inside the advertised interval (the server enforces it; the client must widen), `{"status": "expired"}` for an unknown or already-spent code, `{"status": "denied"}` when the approved account has since become unusable — disabled or locked, or, while `REQUIRE_APPROVAL` is on, an account an admin has moved back to `pending` or `rejected` (the same gate the password login applies, audited with the reason) — or `{"status": "approved", "token", "username", "provider"}` — the token is a **session token**, handed out exactly once because redemption consumes the code. `provider` is the approver's own issuer, and `null` when they approved from a username-and-key session, even for a code that was opened for a specific provider |

### Authentication and your account

| Method | Path | Min role | Notes |
| --- | --- | --- | --- |
| GET | `/api/version` | viewer | Running version, plus `build` when the image was built with its identity args: `{commit, ref, built_at, label?}`. `commit` is the full sha, `ref` the tag the image was published under, `built_at` the build timestamp, and `label` the display suffix the sidebar and `rootcoz version` print (`latest@d6a1f3c`) — absent when the ref *is* the version (a release build prints the bare version). The whole `build` key is omitted when the builder supplied nothing, so `"unknown"` is distinguishable from a real ref, and `version` is a plain string as it always was |
| POST | `/api/auth/logout` | authenticated | Clears the session cookie |
| GET | `/api/auth/me` | viewer | Username, role, `can_view_reports`, `can_use_server_providers` |
| POST | `/api/auth/rotate-key` | viewer | Rotates your own API key; the old key stops working. Known gap — see the note below |
| GET | `/api/user/ai-credentials` | viewer | Supported provider IDs with a `configured` flag and a `supports_user_keys` flag each (a stored key for a provider that stopped accepting user keys — e.g. an ambient-auth provider — stays listed with `supports_user_keys: false`). Keys are never returned |
| POST | `/api/auth/sso/device/approve/lookup` | viewer | `{user_code}` → `{user_code, provider, client_name, expires_at, authorized}`, so the approval page can show **what** is asking. Authenticated: an anonymous visitor learns nothing about pending codes. Refused with `403` when the request proves no same-origin origin (`details.reason: cross_origin`) unless it authenticates with a Bearer credential |
| POST | `/api/auth/sso/device/approve` | viewer | `{user_code}` → `{ok, user_code, provider}`. Records the calling account only — no credential. The session is minted later, at redemption, for the account named here (the bootstrap `admin` included: it has no profile row and is still an approver). `provider` is the issuer of the credential that approved it — the session's own issuer, or `null` for a username-and-key, `ADMIN_KEY` or trusted-proxy approval (a `rootcoz_session` cookie that merely accompanied a Bearer key is never read, so somebody else's — or an expired — session cannot stamp the code). `403` when the request proves no same-origin origin — a cookie-authenticated approval must come from this server's own approval page, while a Bearer credential (the CLI's `auth sso-approve`) needs no proof; `404` for an unknown or expired code, `409` when it was already approved, `400` when it was opened for a different provider than the approver signed in with, `410` when it stopped being approvable in the meantime. Every refusal is audited as `auth.sso_device_approve_refused` with `details.reason` (`code_not_found`, `cross_origin`, `already_approved`, `provider_mismatch`, `expired`) and `details.provider` — never the code |
| PUT | `/api/user/ai-credentials/{provider}` | reviewer | Store a personal key. Body is `{api_key, model}` — `model` is required (`400` without it, since the key is verified against it) and the key is only persisted when the provider returns `accepted`. A `rejected` or `inconclusive` check is not an HTTP error: it returns `200` with `ok: false`, an `outcome`, and an explanatory `message`, leaving any existing credential unchanged, so clients must check `ok` rather than the status code. `{provider}` is an exact provider ID from `GET /api/user/ai-credentials` (for example `anthropic` or `google`), not the `claude`/`gemini` aliases used for analysis settings. Unknown IDs are rejected with 400 |
| DELETE | `/api/user/ai-credentials/{provider}` | reviewer | Remove a personal provider key |
| GET | `/api/user/tokens` | viewer | Stored Jira and GitHub tracker tokens |
| PUT | `/api/user/tokens` | reviewer | Save Jira and GitHub tracker tokens. Each field is independent: a string sets it, `""` or `null` clears just that field, and an omitted field keeps its stored value, so clearing one credential leaves the others intact. Fields are `github_token`, `jira_email`, `jira_token`, and `jira_sa_token` (an Atlassian service-account credential — an ATOA-prefixed OAuth 2.0 client secret or an ATST-prefixed scoped token — which takes precedence over the regular Jira credentials). A body with none of the fields writes nothing and returns `saved: false`; anything other than a string or `null` is rejected with `400` |
| POST | `/api/user/tokens/test/{integration}` | reviewer | Test the tracker credential **saved in your own account** (`{integration}` is `github` or `jira`; anything else is a `400`). Reads the credential from storage only — the body is ignored, so it tests what is saved, and the username comes from the session, so a caller can only ever test their own row. Same contract as `POST /api/admin/settings/test/{integration}`: **always HTTP 200** with `{ok, message, details?}` (a failed connection is a result, not an error), the same deadline, and `details` carries `login` for GitHub or `auth_mode` + `user` for Jira. No token value appears in the response or the logs. A caller with no saved credential — including the bootstrap `admin`, which has no profile to store one — gets `ok: false` with the same actionable message the tracker endpoints use |
| POST | `/api/validate-token` | viewer | Validate a GitHub or Jira token before saving. Jira tokens are validated against the selected method's server URL (`jira_cloud_url` with an email, `jira_server_url` without); an ATOA-prefixed value (an Atlassian OAuth 2.0 credential client secret) is validated as a service account against the scoped Atlassian gateway, so its cloud ID must be resolvable server-side and the server must have `atlassian_oauth_client_id` configured; an ATST-prefixed value (an Atlassian service-account scoped token) is sent as Bearer to the same gateway with no exchange |
| POST | `/api/jira-projects` | viewer | List Jira projects visible to the caller's stored Jira credentials (`PUT /api/user/tokens`). Body carries `query` only |
| POST | `/api/jira-security-levels` | viewer | List Jira security levels for a project, with the caller's stored Jira credentials. Body carries `project_key` only |
| GET | `/api/user/token-usage` | viewer | Your own non-server AI token usage (`credential_source=user` and `username` pinned server-side to the authenticated caller). Query params: `start_date`, `end_date`, `ai_provider`, `ai_model`, `call_type`, `search` (case-insensitive literal substring across provider, model, job ID, and job name), `group_by` (`provider`, `model`, `call_type`, `day`, `week`, `month`, `job`), `limit` (1–1000). Returns totals including `total_cache_hit_pct` plus breakdown rows with `cache_hit_pct`, `share_pct`, and (for `group_by=job`) `job_name`, `build_number`, and `build_id` |
| GET | `/api/user/token-usage/{job_id}` | viewer | Your own non-server AI token usage records for a specific job (`404` when none exist for the caller with `credential_source=user`); optional `start_date`, `end_date`, and `search` filters |
| GET | `/api/user/filter-presets?page={dashboard\|reports}` | viewer | Saved filter presets for a page: your personal presets plus every server preset, newest first. Each entry carries `id`, `name`, `page`, `scope` (`user` or `server`), `filters` (URL query param names as-is; dashboard uses `date_from`/`date_to`, reports uses `from`/`to`), `created_at`, `updated_at` |
| POST | `/api/user/filter-presets` | viewer | Save the current filter combination as a named preset. Body is `{name, page, scope, filters}` — `scope` defaults to `user`; `scope=server` requires operator+ (`403` below that). Name is 1–100 chars, stripped; `filters` accepts at most 50 known keys per page (unknown keys or invalid filter values → `422`). `409` when the name already exists in the same scope+page; `422` at 20 presets per page per scope |
| PUT | `/api/user/filter-presets/{preset_id}` | viewer | Rename and/or replace a preset's filters (`{name}`, `{filters}`, both optional; unknown keys or invalid filter values → `422`). Personal presets: only the owner, `404` otherwise (existence is never leaked). Server presets: operator+ (`403` below that). `409` on a name conflict in the same scope+page |
| DELETE | `/api/user/filter-presets/{preset_id}` | viewer | Delete a preset. Same rules as PUT: own personal preset (`404` for anyone else's), server preset operator+ (`403` below that). Returns `204` |

Registration returns the raw API key exactly once and sends `Cache-Control: no-store`. Store it before you navigate away.

### Submitting and driving analyses

All of these continue in the background and return `202 Accepted`, except `POST /results/{job_id}/abort`, which returns `200 OK`. `POST /submit` ingests only and stops before cloning or AI work; `POST /analyze` runs the full pipeline.

A submission above `max_concurrent_analyses` (default `10`) is still accepted: it returns `202`, its job row reports `status: "pending"`, and it starts when a running analysis finishes — oldest queued job first. A queued job is never rejected and never failed. `POST /submit` and a job with no failures hold no analysis slot and never queue, and neither does the auto-review pass that follows a completed analysis.

| Method | Path | Min role | Body highlights |
| --- | --- | --- | --- |
| POST | `/analyze` | operator | `type` (`jenkins`, `file`, `raw`, `prow`) plus source-specific fields |
| POST | `/submit` | operator | Same body; stops at ingest, `analysis_state=submitted`. When ingested failures match an earlier direct human root-cause override by error signature, those overrides are carried forward with `is_carried_forward = true` (manual overrides remain preserved if `POST /results/{job_id}/analyze` runs later) |
| POST | `/results/{job_id}/analyze` | operator | Runs the AI pipeline on a submitted job; optional `ReAnalyzeRequest`. The claim starts a **fresh analysis window**: `analysis_started_at` and `completed_at` are reset when the job is claimed, so `GET /results/{job_id}` returns those two allowlisted fields with the new run's values rather than the earlier ingest run's |
| POST | `/re-analyze/{job_id}` | operator | Re-runs analysis with a new `ReAnalyzeRequest` |
| POST | `/api/failures/{failure_uuid}/re-analyze` | operator | Re-analyzes one failure in place, keeps the previous answer |
| POST | `/results/{job_id}/abort` | reviewer | Cancels a running analysis |

The shared body accepts the server defaults as per-request overrides:

| Field | Purpose |
| --- | --- |
| `type` | `jenkins`, `file`, `raw`, or `prow` |
| `job_name`, `build_number` | Jenkins job and build (both required for `jenkins`). Both are also optional for `file` and `raw`: `job_name` sets the stable pipeline identity (history, auto-review, metadata, and Datadog correlation — `file` otherwise derives from JUnit `<testsuite name>`, falling back to `file-analysis-<id>`, and `raw` falls back to `name` or `raw-analysis-<id>`), and `build_number` accepts any positive integer |
| `build_url` | Optional CI build URL (`http://` or `https://`, up to 2,048 characters; credentials, query strings, and fragments stripped) for `file` and `raw` uploads; linked in the UI and Datadog events. Rejected for `jenkins` and `prow`, which derive the URL from CI |
| `raw_xml`, `failures`, `passed_tests`, `skipped_tests` | File and raw sources |
| `prow_job_name`, `build_id`, `gcs_prefix` | Prow build identity and artifact prefix |
| `prow_url`, `gcs_bucket` | Prow server defaults, overridable per request |
| `ai_provider`, `ai_model` | `claude`, `gemini`, or any exact Pi-sidecar provider ID and model |
| `ai_thinking_level` | Thinking effort for reasoning models: `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max` (default `off`; non-reasoning models clamp safely to `off` in the sidecar) |
| `ai_call_timeout`, `max_concurrent_ai_calls` | AI budget for this run |
| `peer_ai_configs`, `peer_analysis_max_rounds` | Multi-AI debate settings; each peer object accepts optional `thinking_level` (inherits primary `ai_thinking_level` when omitted) |
| `additional_repos` | Extra repositories to clone for context |
| `tests_repo_url`, `tests_repo_token` | Tests repository used for history and context |
| `atlassian_oauth_cloud_id`, `jira_site_url`, `jira_project_key`, `jira_max_results`, `enable_jira` | Jira search during analysis. Jira credentials and per-method URLs (`jira_email`, `jira_api_token`, `jira_pat`, `jira_oauth_client_secret`, `jira_atst_token`, `jira_cloud_url`, `jira_server_url`, and the three `jira_*_ssl_verify` flags) are **Server Settings only** — analysis requests cannot carry them; the server-selected `jira_auth_mode` and its credentials always apply |
| `github_token` | GitHub access for comment enrichment |
| `raw_prompt`, `issue_prompt` | Additive prompt instructions |
| `team`, `tier`, `version` | Job-level filter metadata (`job_metadata.team`, `.tier`, `.version`): `team` ≤ 64 chars, `tier` ≤ 32 chars, `version` ≤ 64 chars, trimmed; empty or whitespace-only string behaves as omitted; over-length or control/non-printable values return `422`. Per-field precedence is **request → `metadata-rules.yaml` → empty**; an existing non-NULL stored column is never overwritten by ingest (manual `PUT /api/jobs/{job_name}/metadata` edits stay sticky). Each ingest write records a `job.metadata_set` audit row with `details.trigger: "ingest"` and per-field `details.sources` (`"request"` vs `"rules"`) |
| `labels`, `name`, `tags` | Metadata labels (merged into `job_metadata.labels`), human-readable UI display name (`display_name`, kept separate from stable `job_name`), and categorization tags (user tags are also sanitized and forwarded to Datadog events) |

> **Note:** Resolution order for provider, model, thinking level, timeout, concurrency, peers, and additional repos is request → `.rootcoz/settings.json` in the cloned tests repo → server setting → environment variable (`AI_THINKING_LEVEL`, default `off`). Re-analysis replays stored `ai_thinking_level` and per-peer `thinking_level` verbatim unless overridden. `GET /api/ai-models` returns `reasoning: true|false` per model when reported by pi-sidecar, and `POST /api/chat/{job_id}/init` and `POST /api/admin/chat/init` accept optional `thinking_level` (default `off`). See [Configuring Analysis Context](configure-analysis-context.html).

> **URL fields are validated at the request boundary.** A malformed URL override (`tests_repo_url`, `additional_repos`, `jenkins_url`, `build_url`, `prow_url`, `jira_site_url` — on the endpoints that accept each one) is rejected with `422` naming the field, and no job row is created. `tests_repo_url` accepts an `https://` or `git://` repository URL with an optional `:ref`, or `""` to clear the server default (the same clear is available on the CLI as `--tests-repo-url ""`). A plain `http://` value is *not* accepted for new requests — `git clone` refuses that scheme on `main` too, so refusing it at submission only reports the same failure earlier; a stored `http://` value still reaches the clone step and fails there. A URL value may not contain whitespace or control characters, and a rejected value appears only in the `422` detail's `input`, with its credentials masked. Values already *stored* are treated differently: a malformed stored URL, including one with no `scheme://` at all, is skipped with a warning and the run continues without that repository.

### Reading results

| Method | Path | Min role | Query parameters |
| --- | --- | --- | --- |
| GET | `/results` | viewer | `limit` (max 100), `analysis_state` (`submitted`, `analyzed`) |
| GET | `/results/{job_id}` | viewer | `fields` — comma-separated allowlisted paths |
| GET | `/api/results/fields` | viewer | none; returns the allowlist |
| GET | `/api/results/incomplete` | viewer | `limit` (default 100, min 1, capped at 500) |
| GET | `/api/results/{job_id}/tests` | viewer | `status` (repeatable: `passed`, `skipped`, `failed`), `child_job_name`, `child_build_number`, `offset`, `limit` (1–200, default 50) |
| GET | `/api/results/{job_id}/full` | viewer | `status`, `child_job_name`, `child_build_number`, `offset`, `limit` — apply to the `tests` section (same contract as `/tests`) |
| GET | `/api/results/full` | viewer | `job_ids` (repeatable, 1–50 ids of at most 64 chars each) — the batch summary |
| GET | `/api/failures/{failure_uuid}` | viewer | none |
| GET | `/results/{job_id}/review-status` | viewer | none |
| GET | `/api/dashboard` | viewer | `limit`, `offset` |
| GET | `/api/dashboard/filtered` | viewer | `search`, `status`, `date_from`, `date_to`, `review_status`, `analysis_state`, `test_result`, `limit`, `offset`, plus metadata filters `team`, `tier`, `version`, `label`, `exclude_label` (each repeatable). `submitted_by` (repeatable) is also accepted: each value is trimmed and matched as a **case-insensitive substring** on the original submitter (`yuva` matches `yuval` and `yuvalb`), values OR together, and blanks are dropped. At most 50 values of 64 chars each (`400` above either limit); no values means no filter. Matching is case-insensitive for ASCII only — SQLite's `lower()` does not fold non-ASCII names, which then match case-sensitively. `test_name` keeps only jobs holding a failing test whose name matches the text, and `test_name_mode` says how: `contains` (default), `exact`, `starts_with`, `ends_with`. The text is **literal** — `%`, `_` and backslash are escaped, and `*`/`?` are ordinary characters — so a wildcard-looking name is a name, and the mode alone expresses intent. The match is scoped to `status='failed'` test entries, so the query stays on the failing subset rather than scanning every stored test. `test_result` filters by test outcome: `has_failures` matches any job with at least one failure (including non-completed runs, child-job failures, and console-only failures); `passed` matches `status=completed` jobs with zero failures and at least one passed test (excluding skipped-only, zero-test, and non-completed jobs); `no_failures` matches `status=completed` jobs with zero failures (including passed, skipped-only, and zero-test completed jobs, while excluding non-completed runs such as `failed`, `aborted`, `running`, `pending`, `waiting`, and `timeout`); `all` or omitted applies no filter; any other value returns `400`. `review_status` filters by failure review state: `reviewed` matches jobs with at least one saved review record; `not_reviewed` matches failing jobs with zero reviewed failures; `partially_reviewed` matches failing jobs with at least one reviewed failure and at least one unreviewed failure; `has_unreviewed` matches failing jobs with at least one unreviewed failure (`not_reviewed` plus `partially_reviewed`); `fully_reviewed` matches failing jobs where every failure is reviewed; `all` or omitted applies no filter; any other value returns `400`. Failures here include non-completed, child-job, and console-only ones, so a zero-failure run (all-passed, skipped-only, zero-test, or nothing recorded) matches only `reviewed`, and only when a review record was left behind |
| GET | `/api/dashboard/submitters` | viewer | none; returns `{"submitters": ["alice", ...]}` — the distinct names shown on the dashboard, sorted, deduped case-insensitively on the same ASCII rule, blank and over-64-char values dropped. Viewers already receive `submitted_by` on every dashboard row, so this endpoint discloses nothing new |
| GET | `/api/dashboard/test-names` | viewer | `q` (name fragment, literal, case-insensitive, max 200 chars), `limit` (1–100, default 20). Returns `{"test_names": [{"test_name": "...", "failure_count": 42}, ...]}`, most frequent first, over `status='failed'` test entries only. Empty `q` returns the top failing names. This is the typeahead: a call never returns more than `limit` rows, so no request ships the whole name space. It is not the job filter — `/api/dashboard/filtered?test_name=` answers *which jobs had a failing test matching this name* |
| GET | `/api/dashboard/active-count` | viewer | none |

`fields` returns full values for allowlisted paths only and is never truncated. Unknown paths return `400`, so fetch `/api/results/fields` first when you build against it.

`GET /results/{job_id}` carries a `queue` object **only while the job is genuinely waiting for a free analysis slot** — an admitted job, an ingest-only `submit` and a job that skipped AI never carry it, and `pending` alone is not the marker because it is every job's first status:

```json
"queue": {
  "position": 3,
  "running": 10,
  "limit": 10,
  "message": "waiting for a free analysis slot (10 running, limit 10)"
}
```

`position` is 1-based in the queue, `running` and `limit` are live numbers read when you ask (the object is computed, never stored, so it cannot go stale), and `message` is the sentence the report page prints. It discloses no other job's identity. `queue` is an allowlisted path, so `?fields=queue` returns just it; a `GET` for a job that is not queued has no `queue` key at all.

`GET /results/{job_id}` sets `metadata` to the job's `job_metadata` record (`{job_name, team, tier, version, labels}`) when one exists for `result.job_name`, or `null` otherwise — the same shape dashboard rows carry. Both `metadata` and `result.tags` are allowlisted `fields` paths (`?fields=metadata,result.tags`).

`GET /results/{job_id}` always sets `result.incomplete_count`: the number of failures whose effective classification is empty — no `analysis.classification`, or an analysis stored as plain text by an older run. `analysis_error` only explains why there is no analysis; it is not what makes a row incomplete. It counts failures across `failures`, `child_job_analyses`, and nested `failed_children`, and it is computed from the effective classifications, so an override that sets one removes that failure from the count. It is an allowlisted `fields` path, so `?fields=result.incomplete_count` returns just it; dashboard rows carry the same key only when it is above zero.

`GET /results/{job_id}` sets `result.enriched_xml` when the job had one: the source JUnit document re-serialised with each failure's analysis and the result URL injected. It is only ever built from a source that carries a `raw_xml`, so a `jenkins`, `prow` or `raw` job never has one; a `type=file` job with nothing to enrich stores the submitted string verbatim instead. A document above the **1,048,576-character** inline limit is not stored: `result.enriched_xml` is `null` **and** `result.enriched_xml_omitted` is `{"characters": <the document's length>, "limit": 1048576}`. `null` **without** that marker means no enriched document was produced for this job — no list of reasons is given, because the absence has several unrelated causes. Nothing else in the payload changes: `summary`, `failures` and the classifications are complete either way, and each dropped document writes exactly one `result.enriched_xml_omitted` audit row (`GET /api/admin/audit?action=result.enriched_xml_omitted`, actor `rootcoz`, details `characters` and `limit`, never the document). The enriched form is what is not retrievable; the document it was built from still is — `result.request_params.raw_xml` for a `type=file` job (`raw_xml` is not a sensitive key, and `?fields=result.request_params` returns it). Neither key is individually selectable with `fields` (`?fields=result.enriched_xml_omitted` is a `400`), but `?fields=result` returns the whole unprojected result, marker included.

`GET /results/{job_id}` sets `result.tracker_search` when a tracker lookup ran during analysis: one record per tracker, `result.tracker_search.jira` and `result.tracker_search.github`, each with `searched`, `reason`, `scope`, `keyword_sets`, `candidates` and `matches`. `searched: true` with `candidates: 0` means the lookup ran and found nothing; `searched: false` always carries a non-empty `reason` (no credential, no repository or project in scope, the tracker disabled, or every search failing). A missing `tracker_search` key means **not recorded** — a result written before this field existed, a run with no analysis, or an analysis that failed before enrichment — never "nothing found". It is an allowlisted `fields` path, so `?fields=result.tracker_search` returns just it.

`results.failures[*].peer_debate.rounds[*]` carries two optional diagnostics, selectable with `?fields=result.failures.peer_debate`: `error` explains why a participant contributed no usable review (it is set whenever `agrees_with_orchestrator` is `null`) and `warning` records a transient mid-turn error the sidecar reported for a turn that still produced a usable review. Both are sanitized, bounded to 2048 characters and printable — no credential, URL query, control character or terminal escape survives. The peer's answer (`details`) itself is kept whole — never truncated and never flattened: its own line breaks survive, so a multi-line narration arrives as the model wrote it (the report renders it pre-wrapped), and a prompt that re-embeds the answer indents every line so it cannot pose as prompt structure. Both diagnostics are absent (`null`) on a round that had neither, and on results written before they existed.

`GET /api/results/incomplete` lists the jobs holding such failures, newest first. It returns an object, never a bare array: `{"jobs": [...], "truncated": bool, "truncated_by": "limit" | "scan_ceiling" | null, "scanned": int}`. Each entry in `jobs` is `{job_id, job_name, build_number, build_id, incomplete_count, test_names}`: `incomplete_count` is `len(test_names)`, `test_names` names the failures still unclassified, and `job_name`, `build_number` and `build_id` fall back to `""`, `0` and `""` when the stored result does not carry them. Only an analysis that actually ran can be incomplete, so a job whose `analysis_state` is `submitted` is never listed — there is no entry and no count for a job that is still pending (`GET /results/{job_id}` reports `incomplete_count: 0` for it). `limit` is 1–500 (default 100; `0` is rejected with `422`) and counts matching jobs, not scanned rows, so a page is never padded with clean results. `scanned` is the number of rows examined, `truncated` is `true` when the scan stopped before examining every row, and `truncated_by` names the stop that did it: `limit` (raise `limit` to see more) or `scan_ceiling` (the fixed 5000-row bound on the most recent results, where a higher `limit` cannot help — on a very large instance this makes the list a recent window rather than the whole history). There is deliberately no total: counting every match is the full-table scan that bound exists to prevent. The endpoint is read-only and available to `viewer` and above.

Review state is attached to **every** failure object on the unprojected `GET /results/{job_id}` — across `result.failures`, `result.child_job_analyses[*].failures` and nested `failed_children` — as `reviewed` (`bool`), `reviewed_by` (`str`, empty when unreviewed; the caller who marked it **last**) and `reviewed_at` (`str | null`). `reviewed_at` is the immutable moment the failure was **first** marked reviewed, in UTC ISO-8601 with a trailing `Z`; it stays `null` while the failure is currently unreviewed (`reviewed: false`) and on any review recorded before the column existed. Unmarking and marking again never rewrites it: the original moment comes back, even when someone else did the re-mark — so `reviewed_at` is not necessarily `reviewed_by`'s own mark. The projection costs one indexed read of the job's review rows and is skipped entirely for a job with no failures.

`?fields=result.failures.{reviewed,reviewed_by,reviewed_at}` projects the **top-level** `result.failures` list only; use `?fields=result.child_job_analyses` (or `GET /api/results/{job_id}/full`) to see child-job failures.

`GET /api/results/{job_id}/full` returns the complete picture in one call: `job` metadata, `counts` (passed/skipped/failed), a flat `failures` list across child jobs with effective classifications and review state (`reviewed`, `reviewed_by`, `reviewed_at`) joined server-side, a precomputed `summary` (`total_failures`, `reviewed_count`, `classifications`), a paginated `tests` page, `comments`, and `tracked_in` links. Jobs still running return `202` with the sections that exist so far.

`GET /api/results/full` reads up to 50 jobs in one call. `job_ids` is a **repeatable** query parameter (`?job_ids=a&job_ids=b`) — ids are never comma-joined on the wire, because an id is opaque and a comma-joined value would make an id containing a comma unaddressable. The response is an envelope: `jobs` holds one item per **found** id, `missing` names the ids that are not stored, and `forbidden` is the ids the caller may not read. `jobs` and `missing` each follow request order after dedupe, but pair by `item.job.job_id`, never by position: an id in `missing` has no item, so zipping the request against `jobs` misaligns as soon as one id is absent. Each item is exactly the `GET /api/results/{job_id}/full` payload **minus** `tests` (fetch a job's tests with `GET /api/results/{job_id}/tests`); the batch therefore takes no `status`, `child_job_name`, `child_build_number`, `offset`, `limit` or `fields` selector.

The call always answers `200` for a valid request: an unknown id is reported in `missing`, never as a `404` or a `5xx`, and a job still running appears in `jobs` with the sections that exist plus its own `job.status`/`job.analysis_state` saying it is unfinished. `forbidden` is always empty today, because no per-id read rule exists — any authenticated user may read any job, exactly as the single-job read allows — and it stays in the payload so clients can parse by key. The bounds are 1–50 ids **counted before dedupe** and 64 characters per id, the same numbers `submitted_by` uses (the constants are separate on purpose: a job id is not a submitter name). An empty `job_ids`, a blank value beside valid ones, more than 50 values (repeats count), or an over-long id is a `400` naming the count or the length — never a `422`, never a truncation, and never a silently dropped id.

### Review, classification, and job maintenance

| Method | Path | Min role | Body |
| --- | --- | --- | --- |
| PUT | `/results/{job_id}/reviewed` | reviewer | `test_name`, `reviewed`. |
| PUT | `/results/{job_id}/override-classification` | reviewer | `test_name`, `classification` |
| PUT | `/results/{job_id}/override-pattern` | reviewer | `test_name`, `pattern` |
| PUT | `/results/{job_id}/tags` | reviewer | JSON body `{"tags": ["a", "b"]}` — a list of strings. A non-list value is rejected with `400 tags must be a list of strings` |
| DELETE | `/results/{job_id}` | operator | none; deletes your own job, admins delete any |
| DELETE | `/api/results/bulk` | operator | `job_ids` |

Classification values are `CODE ISSUE`, `PRODUCT BUG`, and `INFRASTRUCTURE`. Pattern values are `NEW`, `REGRESSION`, `FLAKY`, `INTERMITTENT`, `KNOWN_BUG`, and `PERSISTENT`. These are the exact API values; the UI renders `KNOWN_BUG` as `Known Bug` and spaces the words for readability.

`PUT /results/{job_id}/reviewed` takes `test_name` (unbounded, like the stored failure name it addresses) and `reviewed`, plus the optional `child_job_name` (max 500 characters) and `child_build_number` pair that scopes the review to one child job; an over-long `child_job_name` is rejected with `422` before the handler runs. The same 500-character `child_job_name` bound applies to every body that carries it — comments, classification/pattern overrides, tracked-in links and issue preview/create. The response is `{"status": "ok", "reviewed_by": <actor or "">, "reviewed_at": <Z timestamp or null>}`, where `reviewed_at` is the preserved first-review moment (it comes back unchanged when a failure is marked again).

Both directions of the toggle write one audit row per attempt: `review.marked` and `review.delete`. Every handler-level refusal of the route is audited too — `403` (`denied`/`forbidden`), `404` (`failure`/`not_found`), `202` for a job still pending (`failure`/`http_202`), `409` for a failed job (`failure`/`conflict`) and `400` for an unknown test name (`failure`/`invalid_request`). A refusal row carries the structured identifiers only (`reason`, then `test_name`, `child_job_name`, `child_build_number`) and never the submitted `test_name` in its message, so a credential pasted into the body cannot reach the trail. A request refused by the auth layer (`401`) or by body validation (`422`) never reaches the handler and writes no `review.*` row.

> **Note:** This table lists the role each route **actually enforces**. One route marked "Known gap" enforces no role beyond authentication — `viewer` is therefore its effective minimum, even though the documented model reserves it for `reviewer`: `POST /api/auth/rotate-key`, tracked in [#289](https://github.com/myk-org/rootcoz/issues/289). Treat it as a bug, not as a supported way to operate. `PUT /results/{job_id}/reviewed` and `PUT /results/{job_id}/tags` were previously gaps as well and now require `reviewer`. Review state is tracked per test; classification and pattern changes apply across the whole same-error group.

### Comments and mentions

`GET /results/{job_id}/comments` returns `{"comments": [...], "reviews": {...}}`. Each `reviews[key]` carries `reviewed` (`bool`), `username` (the reviewer — note the key name, which is `reviewed_by` on `GET /results/{job_id}` and on `/full`), `updated_at` and `reviewed_at`. `reviews[key]["reviewed_at"]` keeps the first-review moment even while `reviewed` is `false` (so a re-mark can restore it) and is `null` only when the failure was never marked or the review predates the column.

| Method | Path | Min role | Notes |
| --- | --- | --- | --- |
| GET | `/results/{job_id}/comments` | viewer | Full thread for one job |
| POST | `/results/{job_id}/comments` | reviewer | `test_name`, `comment`; returns `201` |
| DELETE | `/results/{job_id}/comments/{comment_id}` | reviewer | Comment author or admin |
| GET | `/results/{job_id}/enrich-comments` | viewer | GitHub PR and Jira ticket status, re-read from GitHub and Jira on a cache miss. Read, not audited: the report page calls it on every load and the result is cached per job for 60 s, so a repeat read can return a minute-old status. Only refused and failed attempts are recorded. Returns `{"enrichments": {comment_id: [badges]}, "failed": bool}`: `failed` is `true` when any lookup errored or answered nothing, so an empty `enrichments` mapping is never mistaken for "nothing to enrich". The field is additive — a client that ignores it behaves as before, and a failure is never cached |
| POST | `/api/analyze-comment-intent` | reviewer | Classifies an incoming comment as a question or an action |
| GET | `/api/users/mentions` | viewer | Mentions for the current user |
| GET | `/api/users/mentions/unread-count` | viewer | Navbar badge count |
| POST | `/api/users/mentions/read` | viewer | Mark selected mentions read |
| POST | `/api/users/mentions/read-all` | viewer | Clear the unread badge |
| GET | `/api/users/mentionable` | viewer | Users who can be `@`-mentioned |

### Trackers, issues, and exporters

| Method | Path | Min role | Notes |
| --- | --- | --- | --- |
| GET | `/results/{job_id}/issue-prompt` | viewer | Custom `.rootcoz/ROOTCOZ_ISSUE_PROMPT.md` for the repo |
| POST | `/results/{job_id}/preview-github-issue` | reviewer | `test_name`, `include_links`, AI overrides and the destination choices; returns preview content. The duplicate search uses the caller's stored token |
| POST | `/results/{job_id}/preview-jira-bug` | reviewer | Same shape, Jira flavour; the duplicate search uses the caller's stored Jira credential |
| POST | `/results/{job_id}/create-github-issue` | reviewer | `test_name`, `title`, `body`, optional `attachments`, and the destination choices; the body carries **no credential**. The tracker token is always the caller's stored account token from `PUT /api/user/tokens`, and a body that still sends `github_token` has it ignored. Returns `201`. A missing stored token returns `400`, never the server's `GITHUB_TOKEN`. Uses the same refusal classes as `POST /api/feedback/create`: `502` when GitHub is unreachable or failing, `403` when the token cannot see `TESTS_REPO_URL`, lacks the `repo` scope, or is invalid or expired, `429` when rate limited, `413` above the 15 MiB request envelope, and redacted `422` on schema validation failure |
| POST | `/results/{job_id}/create-jira-bug` | reviewer | Adds `jira_issue_type` and optional `attachments`; returns `201`. Files with the caller's stored Jira credential from `PUT /api/user/tokens` only, and ignores `jira_token`, `jira_email`, or `jira_sa_token` in the body. Returns `400` when the account holds neither credential or when a stored personal credential matches the deployment's own personal email and API token or PAT; gateway `ATOA` and `ATST` service-account credentials are not compared, and server settings supply only the project key and site URL. Returns `401` for an invalid or expired Jira token, `403` when the token cannot access the Jira project, `502` on upstream outages or errors, `413` above the 15 MiB request envelope, and redacted `422` on schema validation failure |
| POST | `/api/chat-issue/propose` | reviewer | `target` `github` or `jira`, `title`, `body`, optional `repo`, `job_id`, Jira overrides, and optional `attachments` for direct non-chat callers; files nothing and returns `201` with `confirmation_id`, `confirmation_code`, `preview`, and `attachment_manifest` |
| POST | `/api/chat-issue` | reviewer | `confirmation_id` and `confirmation_code` from the proposal plus the exact approved `target`, `title`, `body`, destination, and `attachments`; returns `201` |
| GET | `/api/issue-attachments/{attachment_id}` | viewer | Streams an authorized issue attachment with `operation_id` `downloadIssueAttachment`. Run-scoped files require job-read access on the live job; run-less files require the active immutable uploader account or `admin`. Unknown IDs, denied callers, deleted runs or accounts, and missing or symlinked blobs all return `404` |
| DELETE | `/api/issue-attachments/{attachment_id}` | viewer | Deletes a stored issue attachment with `operation_id` `deleteIssueAttachment`. Allows only the active immutable uploader account or `admin`, frees per-run and per-owner quota, writes `issue_attachment.delete`, and returns `404` on unknown IDs or denied callers |
| PUT | `/results/{job_id}/tracked-in` | reviewer | `test_name`, `url`, `type` |
| GET | `/results/{job_id}/tracked-in` | reviewer | Current tracker links |
| DELETE | `/results/{job_id}/tracked-in/{link_id}` | reviewer | Remove one link |
| GET | `/api/exporters` | viewer | Available exporter plugins and enabled state |
| POST | `/results/{job_id}/push/{plugin_name}` | operator | Generic push (e.g. `reportportal`, `datadog`); `child_job_name` and `child_build_number` optional |
| POST | `/results/{job_id}/push-reportportal` | operator | Backward-compatible Report Portal push |

> **Note:** All four issue preview and create endpoints call `_require_reviewer`, so a `viewer` receives `403` before the allow list is consulted. They additionally require valid tracker credentials and the matching `ENABLE_GITHUB_ISSUES` or `ENABLE_JIRA_ISSUES` toggle.

`POST /api/chat-issue` is the chat counterpart: it takes no `test_name` and no credentials. It is what the chat model calls through its `create_github_issue` / `create_jira_issue` tools when the user explicitly asks for an issue, and the title and body are the model's draft. **It always needs a `confirmation_id` and the matching `confirmation_code`** from `POST /api/chat-issue/propose`, which files nothing and returns the preview the user approves: the draft is stored per account, single-use and expires after ten minutes, and the create call must repeat the same title, body, tracker **and destination** (`repo` and `job_id` for GitHub, the project/security-level/issue-type overrides for Jira). A create whose destination differs is a `400` — an id approved for one repository, run or Jira project authorises nothing else — and the chat tools bind the run internally, so the model cannot name another one. The tracker credential is **always** the caller's saved account token (`GET /api/user/tokens` is the source of truth for which trackers are available, and the report endpoints — including their duplicate search — use the same source) — never the deployment's `GITHUB_TOKEN` or Jira credential, and with no exception for the bootstrap `admin`, which has no profile to store one. Status codes: `201` created; `400` for a missing or stale `confirmation_id`, a changed draft or destination, a `repo` that is not a bare `owner/name` slug, a missing account credential, a saved Jira token that is the deployment's own personal credential (gateway `ATOA`/`ATST` credentials are not compared — they belong to the site's service account), a missing `TESTS_REPO_URL` or Jira project key, or an unusable/legacy service-account secret; `403` when the allow list blocks the caller, the caller is a `viewer`, the tracker's `ENABLE_*` toggle is off, or GitHub's own answer is a token that is invalid or expired, lacks the `repo` scope, or cannot see the repository it files in — the run's, the one the caller named, or `TESTS_REPO_URL` (GitHub answers `404` for an invisible repository, and the detail names the repository that failed); `401` when Jira rejects the credential; `429` when GitHub rate limits; `502` when the tracker is unreachable or failing. Every attempt writes one `issue.create` audit row with `target_type="chat"` — the create call, a refused `POST /api/chat-issue/propose`, a call the auth layer refuses (`401`) before the handler runs, and a call these two endpoints reject for request-model validation (`422`), whose row names the `step` and the failing field names (`details.fields`) but never a value: `details.result` is `success`, `refused` (with a reason code, the `step` and, when the tracker answered, its `upstream_status`), or `failure` for an internal error; a proposal names the `job_id` and `repo` it asked for; a `success` names the issue it filed — `url`, plus `number` for GitHub or `key` for Jira; no row carries the issue text or a token. `title` and `body` pass `scrub_sensitive_data` before the draft is stored, so a pasted credential never reaches the tracker.

Direct non-chat callers of `POST /api/chat-issue/propose` and `POST /api/chat-issue`, such as the CLI, may include `attachments`. The proposal validates the files without storing blobs or database rows and binds an ordered `attachment_manifest` of `{filename, media_type, size_bytes, sha256}` entries into the single-use draft. `POST /api/chat-issue` revalidates the submitted `attachments` and compares the ordered manifest before consuming the draft or writing to the tracker; any change in count, order, sanitized filename, media type, or bytes returns `400` without spending the draft. Model HTTP chat tools and conversation-bound proposals where `conversation` is non-empty reject `attachments` and local file paths with `400` naming the report dialog, feedback dialog, and CLI `--attach` alternatives instead of silently ignoring extra arguments.

#### Issue attachments on create, download, and delete

`POST /results/{job_id}/create-github-issue`, `POST /results/{job_id}/create-jira-bug`, `POST /api/chat-issue/propose`, `POST /api/chat-issue`, and `POST /api/feedback/create` accept an optional `attachments` list. Preview endpoints do not accept attachments, and omitting `attachments` or sending `[]` preserves no-file request and response compatibility.

- **Upload item schema.** Each element of `attachments` is `{"filename": "<name>", "data_b64": "<strict base64>"}` with extra keys forbidden. An inner ASGI guard caps the actual received POST body on all five attachment-capable routes at 15 MiB regardless of `Content-Length` or chunked framing, returning `413` before the handler and recording an actor-attributed audit row with `reason: "payload_too_large"`. Schema validation errors on these routes return a redacted `422` that never echoes filenames, base64 payloads, or issue bodies.
- **Limits, types, and semantic `400` refusals.** A request may carry at most 3 files, 5 MiB or `5,242,880` bytes decoded per file, and 10 MiB or `10,485,760` bytes decoded total, within ceilings of 200 MiB or `209,715,200` bytes per run via `max_run_bytes` and 500 MiB or `524,288,000` bytes per uploader account via `max_owner_bytes` across active and pending-cleanup rows. When a request exceeds either quota ceiling, the server refuses with `400` and points callers to `DELETE /api/issue-attachments/{attachment_id}` or `rootcoz delete-attachment` to free per-run or per-owner quota, or run deletion for run-scoped quota. Allowed suffixes are `.log`, `.txt`, `.json`, `.xml`, `.csv`, `.yaml`, `.yml`, and `.md` decoded as strict UTF-8 without NUL or DEL and served as `text/plain`, plus `.png`, `.jpg`, `.jpeg`, `.gif`, and `.webp` verified by magic structure as `image/png`, `image/jpeg`, `image/gif`, and `image/webp`. Client MIME claims are ignored. The validator rejects `.svg`, `.html`, `.htm`, container or executable signatures including PDF, ZIP, gzip, 7z, OLE, ELF, Mach-O, and tar, empty files, family mismatches, dot or control names, and UTF-8 names longer than 120 characters, returning `400` with every offending file and reason named. Attaching files also requires `PUBLIC_BASE_URL` in server settings and an active `users` profile row; bootstrap `admin` and unprovisioned proxy identities without a `users` row receive `400` when `attachments` is non-empty, while text-only creates keep working without `PUBLIC_BASE_URL`.
- **Delivery and `IssueAttachmentSummary`.** The response omits `attachments` when no files were sent. File-bearing creates return `attachments` as `{count, types, native_attached, linked, failed_count, files: [{filename, id, delivery, reason}]}`, where `types` holds sorted unique sniffed MIME strings and `failed_count` counts files whose Jira native upload was not confirmed and stays `0` for GitHub. `delivery` is `hosted`, `native_and_hosted`, `fallback_only`, or `native_outcome_unknown`; `reason` is `hosted`, `native_attached`, `native_refused`, `native_unreachable`, `native_outcome_unknown`, or `invalid_issue_key`. GitHub has no supported issue binary upload API, so RootCoz stores the bytes and appends absolute `/api/issue-attachments/{id}` links with `delivery: "hosted"` and `reason: "hosted"`. Jira pre-stores every file and includes those hosted `/api/issue-attachments/{id}` links in the initial issue body so `linked` equals `count`, then attempts one multipart `POST .../issue/{key}/attachments` upload per file with the caller's Jira credential. Hosted links stay in the Jira description even on `native_and_hosted` success. That avoids a second issue-update write and leaves fallback links in place if native upload is refused as `fallback_only` or times out as `native_outcome_unknown`. Any Jira native failure or timeout after ticket creation still returns `201` with the created issue URL and per-file outcomes, so callers must not retry create. Proven-not-filed tracker errors roll back that submission's stored files synchronously, while ambiguous tracker outcomes retain the hosted files and warn that the issue may already exist.
- **Download contract.** `GET /api/issue-attachments/{attachment_id}` requires authentication and returns `401` when anonymous. Run-scoped files where `job_id` is set require job-read access on the live job, namely `viewer` and above; run-less files where `job_id` is empty, from feedback or unbound chat issues, allow only the active immutable uploader `users.id` or an `admin`. Unknown or non-UUID IDs, unauthorized callers, deleted runs or uploader accounts, and missing or symlinked files all return `404` without exposing filenames. Successful responses stream from the validated `O_NOFOLLOW` file descriptor with sniffed `Content-Type`, `Content-Disposition: attachment` carrying an ASCII UUID `filename` fallback and RFC 5987 `filename*` display name, `X-Content-Type-Options: nosniff`, and `Cache-Control: private, no-store`, without running binary bytes through text secret scrubbing. Reads and denials of existing rows write `issue_attachment.download`, a read-access audit category separate from the single per-issue `issue.create` or `feedback.create` row. `issue_attachment.download` deduplicates in a bounded 4096-entry LRU keyed by caller ID, `submission_id`, and outcome, falling back to `attachment_id` only when `submission_id` is empty, so downloading multiple files from one issue records one row per caller and outcome; unknown IDs write no audit row.
- **Delete contract.** `DELETE /api/issue-attachments/{attachment_id}` has `operation_id` `deleteIssueAttachment`, requires authentication with `401` when anonymous, and allows only the active immutable uploader `users.id` or an `admin` on both run-scoped and run-less attachments. Unknown or non-UUID IDs and unauthorized callers receive `404` without exposing filenames, while denied attempts on an existing row still write `issue_attachment.delete` with `outcome: "denied"`. Authorized calls unlink the blob synchronously, delete the `issue_attachments` row so its `size_bytes` stop counting toward `max_run_bytes` and `max_owner_bytes`, and write `issue_attachment.delete` with `outcome: "success"`. Hosted `/api/issue-attachments/{id}` links already written to a GitHub or Jira issue body return `404` afterward, while native copies uploaded to Jira stay in Jira.

### History and classification lookup

| Method | Path | Min role | Query parameters |
| --- | --- | --- | --- |
| GET | `/history/failures` | viewer | `search`, `job_name`, `classification`, `from`, `to`, `limit`, `offset`. `job_name` matches both top-level and child job names, and `search` matches `test_name`, `error_message`, `job_name`, and `child_job_name` (with literal LIKE escaping). The date bounds are named `from` and `to` on the wire, not `date_from`/`date_to` |
| GET | `/history/test/{test_name}` | viewer | `limit`, `job_name`, `exclude_job_id`. `job_name` matches both top-level and child job names. Incorporates recorded `test_entries` pass and skip runs across completed analyses so `total_runs`, `passes`, `skipped`, `failure_rate`, `first_seen`, `last_seen`, and true `consecutive_failures` streaks are accurate even when `failures == 0`, with legacy build-count fallback for older runs recorded without `test_entries` |
| GET | `/history/search` | viewer | `signature`, `exclude_job_id` |
| GET | `/history/stats/{job_name}` | viewer | `exclude_job_id`. `job_name` matches both top-level and child job names |
| GET | `/history/classifications` | viewer | `test_name`, `classification`, `job_name`, `parent_job_name`, `job_id`. Each returned row includes `error_signature`, `error_signature_v2` (nullable on pre-v2/legacy rows), and boolean `is_carried_forward` (`false` for direct human overrides, `true` for carried-forward copies) |
| POST | `/history/classify` | reviewer | **JSON body** (not query string): `test_name`, `classification`, `reason`, `job_id`, `source`; returns `201` |

Server-minted AI analysis sessions sending `source="ai"` attribute the classification to the reserved `rootcoz-ai` identity (hidden until the analysis completes). Non-AI callers sending `source="ai"` cannot assume `rootcoz-ai`: the classification is attributed to the authenticated caller, made visible immediately, and recorded in the audit log as `classification.override`. The backend blocks AI callers from overriding classifications a human has already set.

### Chat

| Method | Path | Min role | Notes |
| --- | --- | --- | --- |
| GET | `/api/chat/{job_id}` | viewer | `limit` (1–500), `offset`. While a workspace is being prepared, `preparing` is `{phase, detail}` with `phase` one of `preparing`, `cloning`, `fetching_build_data`, `starting_session`; it is `null` when nothing is being prepared. Code-graph indexing is not a preparation phase: it runs in the background after the session starts |
| POST | `/api/chat/{job_id}` | reviewer | `message` plus optional AI overrides; returns `202`, answer arrives over SSE. Answers `425` naming the preparation phase when the workspace is being prepared |
| POST | `/api/chat/{job_id}/init` | reviewer | Explicit `ai_provider`, `ai_model`; returns `202` with `{"ready": false, "preparing": {phase, detail}}` — the workspace is prepared in the background and the session appears in `GET /api/chat/{job_id}`. An unparseable or unclonable stored repository URL does not fail preparation: the session starts without that repository and the transcript records a `Not in this workspace: …` notice. Invalid preconditions still answer inline: `422` for an invalid pair or an unusable credential source, `400` for a deactivated server provider, `404` for a deleted job, `409` for an unusable workspace or a different provider/model already in session. A refused session no longer answers `422 AI session refused: …`: it appears as a failed message in the transcript. A preparation cancelled before it finished its checks answers `503` with a retry sentence, and `404` when the job is being deleted. Once init has answered `202`, a storage fault the server cannot retry past ends it with no session and the generic preparation-failure message `The chat workspace could not be prepared. Start it again.` in the transcript (if the server cannot record that message either, the text is absent and the server log names the cause); a momentary lock is retried and the chat still starts |
| POST | `/api/chat/{job_id}/abort` | reviewer | Cancel the in-flight answer |
| POST | `/api/chat/{job_id}/close` | reviewer | Close the AI session |
| DELETE | `/api/chat/{job_id}` | reviewer | Clear chat history; `425` naming the preparation phase while the workspace is being prepared |
| GET | `/api/chat/{job_id}/stream` | viewer | SSE stream of new messages **and the answer as it is written** (`chat-delta` frames) |

An answer can become a tracker issue: the chat model files it through `POST /api/chat-issue` (see [Trackers, issues, and exporters](#trackers-issues-and-exporters)) when the user asks it to, via its `create_github_issue` / `create_jira_issue` tools. Admin chat (`/api/admin/chat/*`) has no tracker credential of its own; the endpoint uses the caller's account tokens in both chats, so an issue is always filed under the person who asked.

A turn the sidecar finishes with a recorded error is **accepted, not discarded**: the answer is stored whole and the transcript gains one server-authored `role: "system"` row under it reading `This reply may be incomplete — the AI provider reported: <cause>`, where `<cause>` is the provider's own error, sanitized, bounded and flattened to one line (the same text the server logs). Admin chat writes the same row. `GET /api/chat/{job_id}` can therefore return three roles — `user`, `assistant`, and server-written `system` notices (an issue preview, a repository the chat could not clone, a preparation failure, and this turn warning) — so a client that renders only `user`/`assistant` silently hides a partial reply. The notice is written **after** the answer row reaches `completed`, so a client that returns on the assistant row can read a warned turn before its notice exists.

### Server-Sent Events streams

| Path | Min role | Pushes |
| --- | --- | --- |
| `/api/stream` | viewer | Multiplexed stream; subscribe with `?topics=navbar,dashboard,results:JOB_ID,comments:JOB_ID,chat:JOB_ID` |
| `/api/navbar/stream` | viewer | Active analysis count and unread mentions |
| `/api/dashboard/stream` | viewer | Job list changes |
| `/api/results/{job_id}/stream` | viewer | Per-job status changes |
| `/api/results/{job_id}/comments/stream` | viewer | Per-job comment changes |
| `/api/chat/{job_id}/stream` | viewer | One turn's chat messages: `chat-delta` frames carrying the answer as it is written, alongside the unchanged `chat-changed` notice |
| `/api/admin/chat/stream` | admin | The same two frames for admin chat |
| `/api/admin/token-usage/stream` | admin | Token usage changes. Enforced by middleware before the handler runs |
| `/api/admin/logs/stream` | admin | Live server log tail; `lines` and `level` query parameters |
| `/api/admin/audit/stream` | admin | New audit events as they are recorded, one `audit:event` SSE event per row with the same JSON shape as the list endpoint |
| `/api/admin/settings/stream` | admin | Server setting changes |

Use `/api/stream` when you want one connection instead of six. It accepts up to 50 comma-separated topics; `token-usage`, `settings`, and `admin-chat` are delivered only to admins. Every admin SSE stream (`/api/admin/*/stream` and `/api/stream` with admin topics) re-verifies the caller's live admin account and credential on each event and keepalive tick, closing the stream without emitting further events if the session or API key is revoked or the account is disabled, demoted, or deleted.

The two chat streams carry the answer itself. `event: chat-delta` with `data: {"id": <assistant message id>, "delta": "<fragment>"}` is one fragment of the reply as the model writes it: provisional, display only, and **never stored** — the saved reply is the turn's final text, so a reload shows it whole. `event: chat-changed` keeps its meaning on the same connection and carries two payloads there: `data: refresh` (the unchanged completion notice) and `data: {"dropped": N}` (a subscriber that fell behind lost N payloads; both mean "refetch `GET /api/chat/{job_id}`", so a client that treats any `chat-changed` as a refetch needs no change). `chat-delta` is delivered **only** by `/api/chat/{job_id}/stream` and `/api/admin/chat/stream`: `/api/stream?topics=chat:JOB_ID` is a shared notification bus for up to 50 topics, fanned out to every subscriber and relayed to other tabs, not a per-turn payload channel. A fragment reaches only a stream that is open when it is emitted and is **never replayed**, so a stream that joins mid-turn (a second tab, a reconnect) receives only later fragments. Both artifacts introduced this in `>= 4.20.1` of `@myk-org/pi-sidecar` and `pi-sidecar-client`. A deployment whose sidecar cannot serve the feed still gets the whole answer, just without fragments: streaming is best-effort by design.

### Reports and analytics

| Method | Path | Min role | Query parameters |
| --- | --- | --- | --- |
| GET | `/api/reports/totals` | admin or `can_view_reports` | `team`, `tier`, `version`, `date_from`, `date_to`, `status`, `tags`, `exclude_tags`, `review_status`, `submitted_by`, `analysis_state`, `test_result`, `test_name`, `test_name_mode`, `limit`, `offset` |
| GET | `/api/reports/classification-overrides` | admin or `can_view_reports` | same filter set |
| GET | `/api/reports/issues-created` | admin or `can_view_reports` | same filter set |

`test_name`/`test_name_mode` on these three carry the same meaning as on `/api/dashboard/filtered` — the literal text, the four modes, and the `status='failed'` scope — so a reports view answers "every job where this test failed" the way the job list does.

`test_result` uses the same values and semantics as on `/api/dashboard/filtered` (`has_failures`, `passed`, `no_failures`, or `all`/omitted for no filter; any other value returns `400`): both `passed` and `no_failures` enforce `status=completed` uniformly across Dashboard and all three Reports endpoints (even on `/api/reports/classification-overrides` and `/api/reports/issues-created`, which do not otherwise filter by `status` when omitted; only `/api/reports/totals` defaults to `status=completed`). Each job entry in `/api/reports/totals` (`details`) includes `passed_count` and `skipped_count` alongside `failure_count`.

`review_status` uses the same values and semantics across Dashboard and all three Reports endpoints (`/api/reports/totals`, `/api/reports/classification-overrides`, `/api/reports/issues-created`):

| Value | Matches |
| --- | --- |
| `all` (or empty) | No review-status filtering. |
| `reviewed` | Runs with at least one saved review record (`reviewed_count >= 1`). This is broader than `fully_reviewed`: a zero-failure run holding a leftover review record still matches. |
| `not_reviewed` | Failing runs with zero reviewed failures. Failing means at least one failure, so a zero-failure run never matches. |
| `partially_reviewed` | Failing runs with at least one reviewed failure and at least one unreviewed one (`0 < reviewed_count < failure_count`). |
| `has_unreviewed` | Failing runs with at least one unreviewed failure (`failure_count > 0` and `reviewed_count < failure_count`), which is `not_reviewed` plus `partially_reviewed`. |
| `fully_reviewed` | Failing runs where every failure is reviewed (`failure_count > 0`, `reviewed_count > 0`, and `reviewed_count >= failure_count`). |

Any other value returns `400`.

Date bounds use the `date_from` and `date_to` query names. The legacy `from` and `to` names are still accepted and mean the same thing, so links and saved views written before the unified filter contract keep working; they are not advertised in the schema. `submitted_by` is repeatable with the same trimmed, case-insensitive substring match and the same 50-value / 64-char caps as the dashboard, and `analysis_state` takes `submitted` or `analyzed` (empty means both; anything else is a `400`). Without report access you get `403 Reports access required`.

`GET /api/reports/classification-overrides` keeps its backward-compatible fields (`total`, `total_reviewed`, `ai_correct`, `ai_accuracy_pct`, `groups`, and `details`) and adds six accuracy breakdown fields: `human_reviewed`, `auto_reviewed`, `human_ai_accuracy_pct`, `reviewed_groups`, `overridden_groups`, and `group_accuracy_pct`. `human_reviewed` counts human-reviewed failures on analyzed runs and excludes both `rootcoz-ai` auto-reviews and unanalyzed (`analysis_state=submitted`) runs; `auto_reviewed` counts `rootcoz-ai` auto-reviews on analyzed runs. `human_ai_accuracy_pct` measures root-cause (`override_axis=classification`) accuracy across `human_reviewed` failures, keeping `override_axis=pattern` overrides separate. `reviewed_groups`, `overridden_groups`, and `group_accuracy_pct` deduplicate human-reviewed analyzed failures by `(job_id, resolved_error_signature)` (using `error_signature_v2` when present, otherwise `error_signature`, with a per-failure fallback when no signature is recorded) and count only `classification`-axis overrides.

### Metadata assignment

| Method | Path | Min role |
| --- | --- | --- |
| GET | `/api/jobs/metadata` | viewer |
| GET | `/api/jobs/{job_name}/metadata` | viewer |
| PUT | `/api/jobs/{job_name}/metadata` | admin |
| DELETE | `/api/jobs/{job_name}/metadata` | admin |
| PUT | `/api/jobs/metadata/bulk` | admin |
| GET | `/api/jobs/metadata/rules` | viewer |
| POST | `/api/jobs/metadata/rules/preview` | viewer |
| GET | `/api/filters/facets` | viewer |

`GET /api/filters/facets` returns admin-defined tag facets (`tag_facets` Server Setting) enriched with per-option match counts (`count`, distinct analysis runs matching any tag in the option) and `missing_tags` (tags no longer present in `job_metadata_labels`).

On both `/api/dashboard/filtered` (`label=...`) and `/api/reports/*` (`tags=...`), requested tags belonging to the same configured facet combine with **OR**, while selections across different facets and non-facet tags combine with **AND**.

### Notifications and AI discovery

| Method | Path | Min role | Notes |
| --- | --- | --- | --- |
| GET | `/api/notifications/vapid-public-key` | viewer | Web Push public key |
| POST | `/api/notifications/subscribe` | viewer | `endpoint` (public `https://` URL, no credentials or private/loopback/internal hosts), `p256dh_key`, `auth_key` |
| POST | `/api/notifications/unsubscribe` | viewer | Removes a subscription (`endpoint` `https://` URL, including legacy subscriptions) |
| GET | `/api/ai-models` | viewer | `provider`; lists models for the configured sidecar providers (including `claude`, `gemini`, and any native API or custom provider). Each model may carry `session_supported` (boolean) and, when it is `false`, `session_unsupported_reason`; both are **absent** for providers that are not key-scoped (`trustKeyScopedListing`) |
| GET | `/api/capabilities` | viewer | Feature toggles, whether server credentials exist, and `issue_attachments` limits, allowed MIME types, and per-entry availability |
| GET | `/api/default-server-settings` | viewer | Non-sensitive settings and defaults only |
| POST | `/api/feedback/preview` | viewer | AI-drafted feedback issue; does not accept `attachments` |
| POST | `/api/feedback/create` | viewer | Creates the GitHub issue in `FEEDBACK_REPO_URL` with optional `attachments`; returns `201` with `issue_url`, `issue_number`, `title`, and an `attachments` summary when files were sent, omitted on no-file creates. Returns `503` when feedback is disabled, `400` when the caller lacks a stored GitHub token, lacks a `users` profile row for attachments, submits invalid attachments, or when `FEEDBACK_REPO_URL` is invalid without echoing its value, `413` above the 15 MiB envelope, redacted `422` on schema validation failure, `429` when GitHub rate-limits, `403` when the token is invalid, lacks `repo` scope, or cannot see the repository, and `502` when GitHub is unreachable or failing |

`GET /api/capabilities` includes `issue_attachments` with `max_files: 3`, `max_file_bytes: 5242880`, `max_total_bytes: 10485760`, `max_run_bytes: 209715200` for the 200 MiB per-run ceiling, `max_owner_bytes: 524288000` for the 500 MiB per-owner ceiling, `types: ["text/plain", "image/png", "image/jpeg", "image/gif", "image/webp"]`, and `{available, reason}` entries for `report_github`, `report_jira`, `feedback`, `chat_ui`, and `direct_chat`. Reason codes are `available`, `public_base_url_required`, `tracker_disabled`, and `browser_chat_unsupported`. `chat_ui` always reports `available: false` with `reason: "browser_chat_unsupported"`; the remaining entries evaluate `tracker_disabled` before `public_base_url_required` before `available`, where `direct_chat` checks whether either tracker is enabled. These capability flags guide UI pickers and never replace caller role, allow-list, profile, quota, or credential checks.

> **Note:** `POST /api/feedback/create` and `POST /results/{job_id}/create-github-issue` share one refusal helper, so both keep `502` for GitHub trouble (unreachable, timeout, any `5xx`) and `403` for credential trouble, including a `404` from GitHub — that is how GitHub answers a repository the token cannot see, and reporting it as `403` keeps it away from the gateway-failure class. The two are separated on purpose: `502` means retry, `403` means fix the token. Only the subject differs — a refused feedback submission says the feedback was not filed, a refused failure issue says the bug report was not filed. Each refusal is logged at `WARNING` — the upstream status and the tracker's own `message` when there was an answer, the exception type and text when the call never landed — never the token, filename, attachment bytes, or submitted body.
>
> `POST /results/{job_id}/create-jira-bug` applies the same split to Jira: `401` for an invalid or expired token, `403` for a project the token cannot access — Jira hides it behind a `404`, the same trick GitHub plays — and `502` with a retryable outage detail on an upstream `5xx`. Anything else stays `502 Jira API error: <status>`, with no rate-limit wording invented. Its refusals are logged the same way, including Jira's own `errorMessages`.
>
> Every create attempt writes one audit row per issue rather than one per file: `feedback.create` on feedback and `issue.create` on report and chat endpoints. Refused `feedback.create`, `create-github-issue`, and `create-jira-bug` calls record `outcome: "denied"` for role, allow-list, deployment-credential, and mapped `401` or `403` denials, and `outcome: "failure"` for `400` validation, quota, or credential-presence refusals, `413` `payload_too_large` rejections, `429` rate limits, `502` upstream failures, and internal errors. `upstream_status` is recorded when the tracker answered and the reason code does not already name `401`, `403`, or `429`. No-file attempts preserve their existing `details` keys; file-bearing attempts add only `attachment_count` and, once validated, `attachment_types`, never filenames, file contents, digests, issue text, or tokens. Attachment reads use a separate read-access audit category, `issue_attachment.download`, deduplicated per caller, `submission_id`, and outcome, while explicit attachment deletions write `issue_attachment.delete`.

### Admin

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/api/admin/users` | List users. Each user object includes `identities` (`[{provider, display_name, email, created_at}]`), `identities_unlinkable` (bool, `true` when 2+ identities are linked or the account holds a local API key), and `has_api_key` (bool, `true` when `api_key_hash IS NOT NULL`) |
| GET | `/api/admin/users/pending` | Accounts awaiting approval |
| POST | `/api/admin/users/create` | `username`, `role`, `can_view_reports`, `can_use_server_providers` |
| DELETE | `/api/admin/users/{username}` | Delete a user |
| PUT | `/api/admin/users/{username}/role` | Change role |
| POST | `/api/admin/users/{username}/approve` | Approve a pending registration |
| POST | `/api/admin/users/{username}/reject` | Reject a pending registration |
| POST | `/api/admin/users/{username}/rotate-key` | Re-issue a user's API key |
| PUT | `/api/admin/users/{username}/can-view-reports` | Grant or revoke reports access |
| PUT | `/api/admin/users/{username}/can-use-server-providers` | Grant or revoke server AI credentials |
| GET | `/api/admin/free-models` | List admin-declared free provider+model pairs (with `version` fingerprint) |
| PUT | `/api/admin/free-models` | Replace the free pair list (validated against the catalog); optional `expected_version` from a prior GET rejects concurrent edits with `409` |
| GET | `/api/admin/server-providers` | Per provider: `holds_credential` (the one membership rule the Server providers card and the Active server providers picker share: `true` when any source holds a server credential for the provider — a stored key row, verified or not; a credential the deployment env resolves; or the sidecar's own `models.json` `apiKey`; a manifest entry that only names the provider without an `apiKey` does not count, and neither does a `$VAR` reference whose variable is unset (the sidecar cannot authenticate it); a catalog-only provider is `false`), key presence, verification state, `key_scoped` flag, `has_deployment_credential` (a deployment credential is resolvable for it, independently of any captured listing), `key_scoped_source`, `key_scoped_status` (last capture outcome: `supported`/`unsupported`/`unavailable`, null when no capture ran), and its models with `included` + `free` flags — never the keys. One entry per catalog provider, plus stored providers that left the catalog and every provider the sidecar registers as accepting session API keys (such a registry-only provider reports `models: []`, `supports_key: true`, `can_refresh_models: false`, and no selection rows) — a provider the sidecar reports as not key-capable is never added. For a key-scoped provider the model list is exactly what the stored key can access |
| POST | `/api/admin/server-providers` | Add a server provider key: `provider`, `api_key`, `verification_model` — verified with a real sidecar turn before storing, then the key-scoped model listing is captured; `409` when a key is already stored |
| POST | `/api/admin/server-providers/{provider}/store-deployment-key` | Promote the deployment credential RootCoz already resolves for the provider into the encrypted store: body `{ "verification_model" }` only, nothing pasted; verified with a real sidecar turn first, then the same store/capture/seed path as add (`ok`, `outcome`, `model_count`); `404` when no deployment credential resolves, `409` when a key is already stored |
| POST | `/api/admin/server-providers/{provider}/rotate-key` | Replace the key (re-verified first); `404` when none is stored; the key-scoped listing is re-captured |
| POST | `/api/admin/server-providers/{provider}/refresh-models` | Re-run key-scoped discovery with the stored key (no re-entry, no LLM call); reports `status` (`supported`/`unsupported`/`unavailable`) and `model_count`; `404` when no key is stored |
| PUT | `/api/admin/server-providers/{provider}/models` | Replace the provider's model selection `{id, included, free}[]` (validated against the catalog); `free` implies `included`, and the free flags write the same `free_ai_models` pairs |
| DELETE | `/api/admin/server-providers/{provider}` | Remove the key, selection, and free pairs; `200` with a warning payload listing the affected models |
| GET | `/api/admin/settings` | All settings with value, source, and metadata; `reveal_key` unmasks one key or `__all__` |
| PUT | `/api/admin/settings` | `{"settings": {"KEY": "value"}}` |
| GET | `/api/admin/settings/history` | `key`, `limit` change history |
| DELETE | `/api/admin/settings/{key}` | Reset one setting to its default |
| GET | `/api/admin/token-usage` | `start_date`, `end_date`, `ai_provider`, `ai_model`, `call_type`, `credential_source` (`server`, `user`, `unknown`), `username` (case-insensitive attributed user filter), `search` (literal substring across provider, model, job ID, and job name), `group_by` (`provider`, `model`, `call_type`, `credential_source`, `user`, `day`, `week`, `month`, `job`), `limit` (1–1000). Returns totals including `total_cache_hit_pct` and breakdown rows with `cache_hit_pct`, `share_pct`, and (for `group_by=job`) `job_name`, `build_number`, and `build_id` |
| GET | `/api/admin/token-usage/summary` | Dashboard totals (`today`, `this_week`, `this_month` with `cache_read_tokens`, `cache_write_tokens`, and `cache_hit_pct`, plus `top_models` and `top_jobs` with `job_name`, `build_number`, `build_id`, `cache_hit_pct`, and `share_pct`); optional `credential_source` (`server`, `user`, `unknown`) |
| GET | `/api/admin/token-usage/{job_id}` | Per-job usage; optional `credential_source` (`server`, `user`, `unknown`), `username`, `start_date`, `end_date`, and `search` filters |
| GET | `/api/admin/transcripts` | List session transcripts with joined context (`job_id` filter) |
| GET | `/api/admin/transcripts/{session_id}` | Download one transcript JSONL (streaming, no truncation) |
| GET | `/api/admin/audit` | Recorded audit events, newest first: `actor` (exact, case-insensitive), `action` (repeat the parameter or comma-separate), `target_type`, `target_id`, `outcome` (`success`/`failure`/`denied`), `q` (substring over `details`), `since`/`until` (ISO 8601), `limit` (50, max 500), `offset`. Returns `{events, total, limit, offset}` |
| GET | `/api/admin/audit/actions` | Distinct recorded actions as `{actions: [{action, count, last_seen, label}]}` |
| GET | `/api/admin/audit/verify` | Recompute the audit hash chain: `{checked, legacy, ok, first_broken_id}`; `limit` verifies only the newest N events |
| GET | `/api/admin/audit/export` | Stream every event matching the list filters: `format` (`json`/`csv`) plus the same filters as `/api/admin/audit`. Uncapped — the way to retain evidence before retention deletes it |
| POST | `/api/admin/ai-models/refresh` | Re-discover models from the sidecar |
| GET | `/api/admin/component-versions` | Backend, sidecar, and chart versions |
| GET | `/api/admin/server-status` | Live server status: `disk` (filesystem usage of the data directory plus `transcripts_bytes` — every regular file under the transcripts directory, summed recursively — and `transcripts_files` — the top-level `*.jsonl` regular files the sidecar prunes, `0` when the directory exists with none and `null` when it is absent or unreadable — and `transcripts_oldest_age_seconds`, the oldest counted file's age, `null` when there are no files *or* when the probe could not read the directory; `transcripts_files` (`0` vs `null`) tells the two `null` ages apart — plus `database_bytes` and `logs_bytes`), `cpu` (`process_percent`, `quota_cores`, `quota_state` = `set`/`unlimited`/`unknown`), `memory` (`rss_bytes`, `current_bytes`, `working_set_bytes`, `limit_bytes`, `limit_state`, `percent_of_limit` from the working set), `process` (`git_sha`, `restart_count` — `null` inside a container), `database` (size including the WAL, row counts, `compression_ratio`), `sidecar`, `activity` (`analyses_running`, `analyses` with per-analysis `elapsed_seconds`, `chat_turns_in_flight`, `sse_clients`), `health_monitor` (`enabled`, `interval_seconds`, `last_sample_ago_seconds`, and `conditions`: one row per condition with `key`, `label`, `state` = `ok`/`firing`, `held_seconds`, `threshold_seconds`, and `age_seconds`/`age_known` for the stuck-analysis condition — `age_known: false` means the age could not be read, which is *not* the same as `age_seconds: null` with `age_known: true`, meaning nothing is running), and `warnings`. Each probe block carries `available`; a probe that cannot read its source answers `{"available": false, "reason": "..."}` instead of failing the request, the health monitor's block included |
| GET | `/api/admin/db/schema` | Read-only schema dump (excludes blocked sensitive tables and columns) |
| GET | `/api/admin/db-backup` | Stream a WAL-safe, `zstd`-compressed SQLite database snapshot (`application/zstd`; `operation_id`: `downloadDatabaseBackup`). Admin only (`403 Admin access required` for unauthenticated and non-admin requests); single-flight guarded (`409 Conflict` if another backup is in progress, `507 Insufficient Storage` if temp space is insufficient, `404` if the DB file is missing, `500` if `PRAGMA quick_check` or backup creation fails); authenticated attempts are audited as `admin.db_backup`. See [Database backup](#database-backup) below |
| GET | `/api/admin/results-retention` | Dry run for results retention: what the limits would delete right now. Parameters `retention_days` (optional, `0`–`36500`) and `max_rows` (optional, `0`–`9223372036854775807`); an omitted parameter uses the stored setting. Returns `{enabled, retention_days, max_rows, jobs, truncated, oldest_created_at, newest_created_at, rows: {<table>: <count>}}`, where `rows` counts every job-scoped table plus `results` for exactly the jobs listed in `jobs`. With both limits `0` it answers `200` with `enabled: false`, `jobs: 0`, `rows: {}`. Read-only: no audit row, nothing deleted, and it applies the same live-task guards and per-run bound as the prune itself. Admin only |
| POST | `/api/admin/db/query` | Read-only SQL for the admin chat (fail-closed SQLite authorizer blocks writes, `ATTACH`, `VACUUM`, `PRAGMA`, and sensitive tables/columns; nested payloads are recursively redacted) |
| GET | `/api/admin/chat` | Admin chat history |
| POST | `/api/admin/chat` | Send an admin chat message; returns `202` |
| POST | `/api/admin/chat/init`, `/close`, `/abort` | Admin chat session control; admin chat init stays synchronous and answers its own `422 AI session refused: …` (job chat reports a refusal as a transcript message instead). A storage fault the server cannot retry past while minting its internal tools token answers `500 The chat workspace could not be prepared. Start it again.` instead of starting a chat with no admin tools; a lock is retried and, when it outlasts the retries, the chat still starts without them |
| DELETE | `/api/admin/chat` | Clear admin chat history |
| GET | `/api/admin/chat/stream` | Admin chat SSE: new messages **and the answer as it is written** (`chat-delta` frames) |
| POST | `/api/admin-chat/artifacts` | Save a generated HTML report artifact (strips active HTML and external resource tags and injects a strict `<meta http-equiv="Content-Security-Policy">` tag) |
| GET | `/api/admin-chat/artifacts/{artifact_id}` | Download that artifact (`Content-Disposition: attachment`, `Content-Security-Policy`, and `X-Content-Type-Options: nosniff`) |
| GET | `/api/admin/support-chat/config` | Support Chat availability: `enabled`, the configured provider and model, and `allow_writes` |
| POST | `/api/admin/support-chat/init` | Start (or re-initialize) your Support Chat session; a change of provider, model, or write mode since the previous session re-initializes it cleanly |
| GET | `/api/admin/support-chat` | Your Support Chat history |
| POST | `/api/admin/support-chat` | Send a message; returns `202`, the reply arrives on the stream. `403` when the chat is disabled or for non-admins, `400` when provider/model is unset |
| POST | `/api/admin/support-chat/abort` | Stop your in-flight Support Chat turn |
| DELETE | `/api/admin/support-chat` | Clear your Support Chat history; requires an `If-Match` header |
| GET | `/api/admin/support-chat/stream` | Support Chat SSE: messages and `chat-delta` frames as the reply is written (also multiplexed on `/api/stream?topics=support-chat`) |
| GET | `/api/admin/support-chat/proposals` | Your setting proposals with status and expiry |
| POST | `/api/admin/support-chat/proposals/{proposal_id}/apply` | Apply one proposal; `409` when the stored snapshot is stale, `404` for an unknown or cross-admin id |
| POST | `/api/admin/support-chat/proposals/{proposal_id}/cancel` | Cancel one proposal |

See [Configuration Reference](configuration-reference.html) for the full environment variable surface behind these admin settings.

#### Support Chat (admin-only)

Every `/api/admin/support-chat/*` route requires `admin` and answers `403` otherwise; init/send/apply also answer `403` when `enable_support_chat` is off and `400` when `support_chat_provider` / `support_chat_model` is unset. History and proposals are scoped to the calling admin. State-mutating routes enforce same-origin when the request authenticates through ambient credentials (cookie or proxy headers), so browser calls are CSRF-safe while Bearer CLI calls pass.

`POST /api/admin/support-chat` returns `202` and the reply streams on `GET /api/admin/support-chat/stream`. `DELETE /api/admin/support-chat` requires an `If-Match` header and clears the history together with its pending proposals.

`POST /api/admin/support-chat/proposals/{proposal_id}/apply` never trusts the proposal alone. It atomically claims the row, compares both the stored `current_value` and `current_source` against the live setting (a mismatch is `409`, and the card reverts to pending), re-checks the admin role, `enable_support_chat`, and `support_chat_allow_writes`, and re-runs the blocked-settings deny-list (sensitive, server-only, and derived settings, the whole Auth & Security category, the five Support Chat governance keys including `support_chat_thinking_level`, and `additional_repos`) before applying through the ordinary settings update path. An unknown or cross-admin `proposal_id` is `404`. Both apply and cancel write an audit row.

The internal per-turn tool routes under `/api/internal/support-chat/*` are not part of the public API: they are absent from the OpenAPI schema, authenticate only through a short-lived per-turn token, and intentionally have no CLI counterpart. The public routes above all do — see `rootcoz admin support-chat` in [CLI Command Reference](cli-reference.html).

#### Account state

`GET /api/admin/users` rows carry `locked` (bool), `locked_at` (UTC timestamp or null), `disabled` (bool) and `failed_login_count` (int) alongside the role and grants, so an admin can see why an account cannot sign in without opening anything else. Each row also includes `identities` — an array of `{provider, display_name, email, created_at}` for the account's linked SSO sign-in methods — `identities_unlinkable` (bool, `true` when 2+ identities are linked or the account holds a local API key), and `has_api_key` (bool, `true` when `api_key_hash IS NOT NULL`).

`POST /api/admin/users/{username}/unlock` clears both the lock and the consecutive-failure counter and records `admin.user_unlock` (details: `was_locked_at`, `failed_attempts`).

`PUT /api/admin/users/{username}/disabled` with `{"disabled": true|false}` disables or re-enables the account and records `admin.user_disabled` / `admin.user_enabled`. A disabled account is refused with the *same* `401` body as a wrong credential — the response never reveals which condition applied — while its history, comments, jobs and audit rows stay intact.

#### Audit events

Each entry of `GET /api/admin/settings` carries `is_set` (whether a value exists, without revealing a sensitive one), `label` (the human name), `env_var`, `options`/`options_source`/`multiple`/`allow_custom` (for enumerated settings) and `server_only`/`derived`/`persistable`. Integer entries also carry optional inclusive `min` and `max` fields whenever the setting declares numeric bounds (derived from the same Pydantic field constraints enforced on `PUT /api/admin/settings`, with strict `gt`/`lt` converted to inclusive integers; omitted when unbounded and on non-integer settings). A client renders `(empty)` from `is_set: false` rather than masking a value that does not exist.

An entry whose visibility depends on another setting also carries `visible_when`: `{"key": "jira_auth_mode", "in": ["oauth", "atst"]}` — show this row only while the named setting holds one of the listed values. The key is **absent** (never `null`) for a setting that is always shown. Today the rule is on the twelve Jira credential rows, filtered by `jira_auth_mode`: `basic` shows four, `pat` three, `oauth` four and `atst` three, with `atlassian_oauth_cloud_id` and `jira_oauth_ssl_verify` in both `oauth` and `atst`; the other six Jira rows carry no rule. Render the rule the server sends rather than a mode→field map of your own, and re-read the settings after a save so a mode switch shows the new fields. Hiding a row never changes its stored value: `PUT` and `DELETE` are the only things that alter a setting.

`GET /api/admin/audit` returns `{events, total, limit, offset}` newest-first. Each event carries `id`, `created_at` (UTC ISO-8601 with a trailing `Z`), `actor`, `actor_role`, `is_admin`, `action`, `target_type`, `target_id`, `target_label`, `target_job_id`, `outcome`, `details` (the stored JSON object, already parsed), `request_ip`, and the chain columns `prev_hash` and `entry_hash`.

`request_ip` holds the client IP on every request-driven event. With `TRUST_PROXY_HEADERS` on, it is the first `X-Forwarded-For` hop **only when that value parses as an IP address** (IPv6 with an optional bracketed port is accepted, `unknown` or arbitrary text is not); otherwise — header absent, malformed, or `TRUST_PROXY_HEADERS` off — it is the socket peer. It is `null` only for an event with no request behind it (a background pass, a startup action).

`target_label` and `target_job_id` are resolved **when the row is read** and are never stored or hashed: `target_label` is the human name of the target (the job's display name for a `job` target — whether `target_id` holds a uuid or the job name — and the containing job's name for a `comment` target), and `target_job_id` is the job uuid a client can link to, resolved from `target_id` for `job` targets and from `details.job_id` for `comment` targets. Both are `null` when nothing resolves, so a client can tell "no destination" from "destination unknown yet" and never render a dead link.

```bash
curl -s "$BASE/api/admin/audit?actor=alice&action=admin.job_delete&since=2026-04-01T00:00:00Z&limit=20" \
  -H "Authorization: Bearer $KEY"
```

Filters combine with AND. `actor` must match the stored value exactly but ignores case. `action` accepts one id or several, either as a repeated parameter (`?action=a&action=b`) or comma-separated (`?action=a,b`). `q` is a substring match over the event's `details` object. `since` and `until` are inclusive and accept any ISO 8601 timestamp; a value that cannot be parsed is rejected with `400`.

Time bounds are timezone-correct. A bare `YYYY-MM-DD` means a UTC day, so `since=2026-06-15` starts at `00:00:00Z` and `until=2026-06-15` covers through `23:59:59.999999Z`. An explicit offset (`2026-06-15T22:00:00+02:00`) is honoured and converted to UTC; a timestamp with no offset is read as UTC. Every stored `created_at` carries an explicit `Z`, so a filtered result means the same instant no matter which timezone you built the query in.

`GET /api/admin/audit/actions` lists the action ids seen so far with their event count, last-seen timestamp, and a display label (`auth.login_failed` becomes `Auth Login Failed`) for building filter menus.

`GET /api/admin/audit/verify` recomputes the chain: each row's `entry_hash` is `sha256(canonical_json(row) + prev_hash)` and its `prev_hash` is the previous row's `entry_hash`. It returns `{checked, legacy, ok, first_broken_id, truncated, truncated_before_id}`. `checked` is how many chained rows were verified and `legacy` how many rows predate the chain — those are counted separately, never reported as broken. Legacy means a NULL hash on a row **older than the first chained row**; a NULL hash above that boundary is a break, so clearing a row's hash cannot launder an edited row. `ok` is false when a row was edited or deleted, and `first_broken_id` names the oldest offending row. Retention pruning removes the head of the chain by design, so the oldest surviving row points at a deleted hash: that boundary is reported as `truncated: true` with `truncated_before_id`, and the walk continues from the recorded `prev_hash` instead of failing. Truncation is only accepted when it matches the stored prune checkpoint — the id and hash of the last row the retention job (or the row cap) deleted. A prefix removed any other way does not match the checkpoint and is reported as a break (`ok: false`, `first_broken_id` = the oldest surviving row), so deleting old rows by hand is still tampering. A mismatch inside the surviving window always sets `ok: false`.

`GET /api/admin/audit/export` streams every event the same filters match — `format=json` (a JSON array) or `format=csv`, with columns `id, created_at, actor, actor_role, is_admin, action, target_type, target_id, outcome, request_ip, details, hash_version, prev_hash, entry_hash, hash_payload`. Both hash columns are included so an export verifies on its own after the server has pruned the originals. Each JSON event also carries `details_raw` (the exact stored `details` text) and `hash_payload` — the exact canonical JSON that was hashed. Verification is therefore one line on either format: `sha256(hash_payload + prev_hash) == entry_hash`. `hash_version` says which field list the payload covers: version `1` is the original field set (every row written before the rescue counter existed), version `2` adds `throttle_rescue`, so the rescue budget itself is tamper-evident. A trail can mix both versions and verifies row by row; nothing is rewritten when the field list grows. Re-mapping fields yourself will not work, because the API renders `is_admin` as a boolean while the stored row hashed `1`; `hash_payload` carries the stored form. A row written before the chain existed, or one whose stored bytes would expose a credential that read-time redaction removes, ships without `hash_payload` — treat a missing payload as "not verifiable", never as verified. Responses are streamed in batches, and the batches page by row id rather than by offset, so events written mid-export can only join the tail — a row is never repeated and never skipped. This is the supported way to retain audit evidence before retention pruning or the row cap deletes it. CSV text cells that start with `=`, `+`, `-`, `@`, a tab or a carriage return are prefixed with `'` so a spreadsheet cannot execute them as formulas; a cell that already starts with `'` is prefixed too (`'abc` exports as `''abc`), which makes the escaping reversible. To recompute a hash from an exported CSV, remove exactly one leading apostrophe from each text cell — the unescaped value is byte-identical to the stored column. Numbers and ids are never escaped.

All audit read endpoints require `admin` and return `403 Admin access required` otherwise. `GET /api/admin/audit/stream` pushes each new event as it is written, so an audit page can stay live without polling. Events pass through the same redaction as the list endpoint. A subscriber that cannot keep up is never silently starved: when its queue overflows the stream emits an `audit-gap` event with `{"dropped": N}` at the next event **or** at the next keepalive, whichever comes first — so a burst dropped into an emptying queue is reported within one keepalive window rather than waiting for an event that may never come. A client can then tell the administrator that events were missed instead of showing a broken view as live. The event name and the count are unchanged.

#### Database backup

`GET /api/admin/db-backup` (`operation_id`: `downloadDatabaseBackup`) requires `admin` and returns `403 Admin access required` for unauthenticated and non-admin requests (from `AuthMiddleware` / `_require_admin`, matching the audit endpoints). It takes a WAL-safe consistent snapshot of the SQLite database with `sqlite3.Connection.backup()`, verifies the snapshot with `PRAGMA quick_check` in a background worker thread, compresses it with `zstd`, and streams the resulting `application/zstd` archive.

The endpoint is single-flight guarded so concurrent requests cannot contend for snapshot I/O or temporary disk space. Possible error responses:

- `403 Forbidden` (`Admin access required`) when the request is unauthenticated or the caller is not an `admin`.
- `409 Conflict` when another backup is already in progress.
- `507 Insufficient Storage` when available temporary space is insufficient for the snapshot and compressed archive.
- `404 Not Found` when the database file is missing.
- `500 Internal Server Error` when `PRAGMA quick_check` or backup creation fails.

| Header | Value |
| --- | --- |
| `Content-Type` | `application/zstd` |
| `Content-Disposition` | `attachment; filename="rootcoz-results-YYYYMMDDTHHMMSSZ.db.zst"` |
| `Content-Length` | Compressed archive size in bytes |
| `Cache-Control` | `no-store` |
| `X-Backup-SHA256` | Hex SHA-256 digest of the compressed archive |
| `X-Backup-Uncompressed-Bytes` | Size of the uncompressed SQLite snapshot in bytes |

Every authenticated attempt (admin or non-admin) records an `admin.db_backup` audit event — `success` (`200`, with detail fields including `backup_filename` and `backup_sha256`), `denied` (`403` non-admin or `409` concurrent backup in progress), or `failure` (`404`/`507`/`500`) — while unauthenticated middleware rejections do not write an `admin.db_backup` row.

> **Note:** The backup archive contains only the SQLite database. `ROOTCOZ_ENCRYPTION_KEY` is never included and must be backed up separately. For CLI usage and restore verification, see [CLI Reference](cli-reference.html) and [Managing Users and Server Settings](manage-users-and-server-settings.html#database-backups).

## Advanced Usage

Prefer the CLI when you can. Most endpoints above have a `rootcoz` command counterpart. SSE streams have none, because the CLI is a one-shot tool, and the user-token store endpoints (`GET`/`PUT /api/user/tokens`) have client methods but no registered CLI command either — the token *test* endpoint does: `rootcoz user tokens test github|jira`, which exits non-zero when the result is `ok: false`. See [CLI Command Reference](cli-reference.html) and [Automating Common Tasks with the CLI](automate-common-tasks-with-the-cli.html).

A three-call integration that skips the UI entirely:

```bash
KEY="$ROOTCOZ_API_KEY"
BASE=http://localhost:8000

JOB=$(curl -s -X POST "$BASE/analyze" \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"type":"file","raw_xml":"<testsuite>...</testsuite>","labels":["nightly"]}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["job_id"])')

curl -s -H "Authorization: Bearer $KEY" "$BASE/results/$JOB" | jq '.status'

curl -s -H "Authorization: Bearer $KEY" \
  "$BASE/results/$JOB?fields=status,result.summary"
```

For long-lived integrations, open `/api/stream?topics=navbar,results:$JOB` once instead of polling the result endpoint.

## Troubleshooting
- `403 Authentication required` or a `401` on a supposedly public path.  
  The path is not in the public allow list. Use `POST /api/auth/login` for a session cookie or send `Authorization: Bearer <API_KEY>`.

- `403 Admin access required` on `/api/admin/*`.  
  Your account is not `admin`. The bootstrap `admin` superuser is created from `ADMIN_KEY`; see [Managing Users and Server Settings](manage-users-and-server-settings.html).

- `403 Reports access required` from `/api/reports/*`.  
  You need the `can_view_reports` flag, which is independent of role. Admins always have it.

- `400` from `GET /results/{job_id}?fields=...`.  
  One path is not on the allowlist. Fetch `GET /api/results/fields` and use an exact path.

- `404` on `/api/results/{job_id}/tests` for tests you expect.  
  A `404` here means the job ID does not exist — the endpoint checks that before applying any filter, so no amount of `child_job_name` or `child_build_number` will help. An existing job that simply has no matching entries returns `200` with an empty `entries` list; to narrow or widen that, confirm the status filter matches `passed`, `skipped`, or `failed`, and add `child_job_name` and `child_build_number` when the tests live under a child job.

- `403` on `POST /analyze` right after registering.  
  Your default role is `viewer` or the account is still pending approval. Check `GET /api/auth/me`, then ask an admin to raise your role or approve the account.

## Related Pages
- [Configuration Reference](configuration-reference.html)
- [CLI Command Reference](cli-reference.html)
- [Automating Common Tasks with the CLI](automate-common-tasks-with-the-cli.html)
- [Submitting Analyses](submit-analyses.html)
- [Reviewing and Classifying Failures](review-and-classify-failures.html)
- [Using Server Chat for Cross-Job Analysis](use-server-chat-for-cross-job-analysis.html)
- [Exploring History and Reports](explore-history-and-reports.html)
- [Managing Users and Server Settings](manage-users-and-server-settings.html)