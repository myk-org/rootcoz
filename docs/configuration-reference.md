# Configuration Reference

RootCoz reads its configuration from environment variables at startup and lets admins override most of it later from the Server Settings page. This page lists every variable, its default, whether it is a secret, and whether a restart is needed — organised into the same categories the Server Settings UI uses.

## Prerequisites
- A running or planned RootCoz deployment. See [Deploying RootCoz](deploy-rootcoz.html) for the Kubernetes and OpenShift paths.
- Admin access if you plan to change settings after login. See [Managing Users and Server Settings](manage-users-and-server-settings.html).
- One AI credential for a configured provider (such as `claude`, `gemini`, or `anthropic`) if you want analysis to run at all.

## Quick Example

```dotenv
AI_PROVIDER=claude
AI_MODEL=<a model id from GET /api/ai-models>
ANTHROPIC_API_KEY=your-anthropic-api-key
DEFAULT_USER_ROLE=operator
REQUIRE_APPROVAL=false
SECURE_COOKIES=false
```

Those six lines are enough to run the local Docker stack at `http://localhost:8000` and submit your first analysis.

Only `AI_PROVIDER` and `AI_MODEL` are hard-required. `docker-compose.yaml` fails fast without them, and the Helm chart requires `ai.provider` and `ai.model`. `ADMIN_KEY` is optional: the chart auto-generates it on first install. Everything else has a working default.

> **Note:** Fill `AI_MODEL` in from your own deployment. There is no built-in default model list — the catalogue is discovered from the Pi-sidecar at runtime, so a model id copied from elsewhere may not resolve. Run `rootcoz ai-models` (or `GET /api/ai-models`) against a running server and pick an id that is actually listed.

`AI_PROVIDER` and `AI_MODEL` are resolved as a pair at submit time, and the resolution is strict:

- An **exact** `provider/model` pair that appears in the sidecar catalogue is used as-is.
- The friendly names `claude` and `gemini` are **not** provider IDs. Each maps to a native sidecar provider (`claude` to `google-vertex-claude`, `gemini` to `google`), and that mapping is applied only when the requested model id appears under **exactly one** catalogue provider *and* that provider is the mapped one.
- Anything else is rejected with `Unknown Pi-sidecar provider/model pair`, including an id that appears under two providers.

The practical consequence is that `ANTHROPIC_API_KEY` alone does not authenticate `AI_PROVIDER=claude`: that key authenticates the `anthropic` provider, while the `claude` alias maps to `google-vertex-claude`, so a literal model id such as `claude-sonnet-4` is rejected unless your sidecar happens to expose it solely under `google-vertex-claude`. Check `rootcoz ai-models` before choosing an id, or set `AI_PROVIDER` to the exact provider ID that endpoint lists alongside the model.

## Step-by-Step

1. **Understand the two configuration layers.**

   Environment variables (and `.env`) provide the base values. Settings saved by an admin in the Server Settings UI are stored in the database, encrypted when sensitive, and merged over the environment values at request time. Emptying a field in the UI deletes the override and falls back to the environment value, then to the code default.

   | Layer | Set by | Scope |
   | --- | --- | --- |
   | Environment variable | Deployment (`.env`, ConfigMap, Helm values) | Bootstrap defaults for the whole server |
   | Server Settings | Admin, after login | Overrides one server-wide value, applied without restart for most fields |

   Two further override layers sit above both for analysis settings: the per-request body, and `.rootcoz/settings.json` in the cloned tests repository. Resolution order is request → `settings.json` → Server Settings → environment variable. See [Configuring Analysis Context](configure-analysis-context.html).

2. **Read the tables below as a matrix.**

   Columns:

   | Column | Meaning |
   | --- | --- |
   | Variable | Environment variable name, always the field name uppercased |
   | Default | Value used when nothing else sets it |
   | Secret | Encrypted at rest and masked in API responses and the UI |
   | Restart | Server restart required for a change to take effect |
   | After login | Whether an admin can change it in Server Settings without a restart |

   Fields marked `after login: yes (restart)` are settable in Server Settings but only take effect after a server restart. `DB_PATH` and `DEBUG` remain env-only (`PUT /api/admin/settings` rejects them — they are process bootstrap with no Settings field). `ADMIN_KEY` is env-only too: it has a Settings field for read-only display, but every write path (`PUT`, persist, reset) rejects it — it is a server-only bootstrap secret, never settable at runtime.

3. **Jenkins settings (CI Sources tab, Jenkins sub-tab).**

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `JENKINS_URL` | empty | string | no | no | yes |
   | `JENKINS_USER` | empty | string | yes | no | yes |
   | `JENKINS_PASSWORD` | empty | string | yes | no | yes |
   | `JENKINS_SSL_VERIFY` | `true` | boolean | no | no | yes |
   | `JENKINS_TIMEOUT` | `30` | integer > 0 | no | no | yes |
   | `JENKINS_ARTIFACTS_MAX_SIZE_MB` | `500` | integer 1–2048 | no | no | yes |
   | `GET_JOB_ARTIFACTS` | `true` | boolean | no | no | yes |
   | `WAIT_FOR_COMPLETION` | `true` | boolean | no | no | yes |
   | `POLL_INTERVAL_MINUTES` | `2` | integer > 0 | no | no | yes |
   | `MAX_WAIT_MINUTES` | `0` | integer ≥ 0 | no | no | yes |

   `WAIT_FOR_COMPLETION`, `POLL_INTERVAL_MINUTES`, and `MAX_WAIT_MINUTES` apply to Jenkins only: they control whether, how often, and for how long RootCoz polls a running Jenkins build before analyzing it. `MAX_WAIT_MINUTES=0` means wait indefinitely. Other sources, including Prow, never wait for a build to finish.

   An empty `JENKINS_URL` means Jenkins is not configured, and each request can still carry its own credentials. For the service account, API token, least-privilege permissions, and build artifact handling, see [Configure Jenkins and build artifacts](configure-jenkins.html).

4. **AI & Workflows category** (UI: one `AI & Workflows` tab with three horizontal sub-tabs, in order: `Analysis`, `Server providers`, and `LLM-Assisted Fix`).

   **Analysis** sub-tab:

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `AI_PROVIDER` | empty | string | no | no | yes |
   | `AI_MODEL` | empty | string | no | no | yes |
   | `AI_THINKING_LEVEL` | `off` | `off` \| `minimal` \| `low` \| `medium` \| `high` \| `xhigh` \| `max` | no | no | yes |
   | `ENABLE_FREE_MODELS` | `false` | boolean | no | no | **no** |
   | `FREE_MODELS_MAX_THINKING_LEVEL` | `off` | `off` \| `minimal` \| `low` \| `medium` \| `high` \| `xhigh` \| `max` | no | no | yes |
   | `AI_CALL_TIMEOUT` | `10` | integer > 0 (minutes) | no | no | yes |
   | `MAX_CONCURRENT_AI_CALLS` | `3` | integer > 0 | no | no | yes |
   | `PEER_AI_CONFIGS` | empty | string | no | no | yes |
   | `PEER_ANALYSIS_MAX_ROUNDS` | `3` | integer 1–10 | no | no | yes |
   | `RECORD_TRANSCRIPTS` | `false` | boolean | no | no | yes |

   `AI_PROVIDER` accepts any exact provider ID that pi-sidecar reports, provided the `provider/model` pair appears in its catalogue. `claude` and `gemini` are convenience aliases that resolve through the mapping described above; they are not the only accepted values. The chart's `ai.provider` accepts the same freedom — any provider ID string, including a custom provider registered through the sidecar agent dir (the chart's install-time credential checks only apply to the two built-in aliases). Values are lowercased on load. To see what your sidecar actually exposes, read the provider list from `GET /api/ai-models` (each model also carries `reasoning: true|false`). `AI_THINKING_LEVEL` sets the default reasoning effort (`off` by default; non-reasoning models clamp safely to `off` in the sidecar). `FREE_MODELS_MAX_THINKING_LEVEL` caps the thinking level for users accessing admin-declared free pairs without a full `can_use_server_providers` grant (`off` by default to prevent unbounded server reasoning token spend). `PEER_AI_CONFIGS` uses `provider:model[:thinking=<level>]`, comma-separated; model names may contain colons (for example `openrouter:deepseek/deepseek-r1:free:thinking=high`) and commas inside square brackets (for example `openai:gpt-5.4[context=272k,reasoning=medium]:thinking=medium`). Omit `:thinking=<level>` on a peer to inherit the primary `ai_thinking_level`.

   > **Note:** An unsupported `AI_PROVIDER` value fails at submit time, immediately, even when the model is not yet resolved. Blank provider strings mean "not configured" and defer the error to a clearer message later.

   The `Analysis` sub-tab also renders `ENABLE_AUTO_REVIEW`, `MAX_CONCURRENT_ANALYSES`, `TAG_FACETS`, and `GET_JOB_ARTIFACTS` — documented under the **Server** category below (`GET_JOB_ARTIFACTS` under **CI Sources**, the one setting both sources read).

   **Server providers** sub-tab:

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `AMBIENT_AUTH_PROVIDERS` | `google-vertex-claude` | comma-separated provider IDs | no | no | yes |
   | `ACTIVE_SERVER_PROVIDERS` | empty | comma-separated provider IDs | no | no | yes |

   `ACTIVE_SERVER_PROVIDERS` (default empty — every provider is active) restricts which providers offer their models on the server's own credentials: uncheck a provider to stop offering its models on server credentials (users who add their own API key can still use them); an ambient-auth provider has no user-key fallback, so unchecking one hides it from users entirely. Below the settings rows, the sub-tab carries the *Server AI providers* credentials card — per-provider key storage and verification plus the Active server providers picker described in [Managing Users and Server Settings](manage-users-and-server-settings.html).

   **LLM-Assisted Fix** sub-tab:

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `ENABLE_LLM_ASSISTED_FIX` | `false` | boolean | no | no | yes |
   | `FIX_TARGET_INCLUDE_ANALYSIS_REPOS` | `false` | boolean | no | no | yes |
   | `FIX_TARGET_REPOS` | empty | string | no | no | yes |

   `ENABLE_LLM_ASSISTED_FIX` (`enable_llm_assisted_fix`) is the single LLM-Assisted Fix toggle — PR/MR creation from reports and chat for repositories in `fix_target_repos`. It has no auto-enable rule — it defaults to `false`, so an administrator has to turn it on explicitly. When `true`, a report's failure cards offer an `LLM-Assisted Fix` action (opening the shared job chat drawer) and chat sessions can open pull requests through their `propose_pr` / `create_pr` tools; `GET /api/capabilities` reports `llm_assisted_fix_enabled: true`. GitLab merge requests additionally require `GITLAB_URL` configured — without one, MR creation stays off (a GitHub-hosted tests repository can open MRs on a GitLab project configured in `fix_target_repos` once `GITLAB_URL` is set). When `false` the PR/MR creation endpoints answer `403` telling you an administrator has to enable it in Server Settings → AI & Workflows → LLM-Assisted Fix, and chat does not advertise the PR tools at all. The toggle gates creation, never the credential: a PR/MR is always opened with the token saved in the caller's Profile Settings — a GitHub fine-grained personal access token with `Contents: Read & Write` and `Pull requests: Read & Write` (covering the target repository and the caller's fork when one is used), a classic GitHub token with the `repo` scope, or a GitLab personal access token with the `api` scope honouring `GITLAB_SSL_VERIFY` like every other GitLab call — never the server's `GITHUB_TOKEN`/`GITLAB_TOKEN`, and a saved token equal to the deployment's own is refused outright. While chat can inspect all workspace repositories (`tests_repo_url`, `analysis_repos`, and `fix_target_repos`), PR/MR creation is **strictly restricted** to the effective `fix_target_repos` set (`fix_target_repos` set per request, in `.rootcoz/settings.json`, or via `FIX_TARGET_REPOS`, plus the run's `tests_repo_url` always and `analysis_repos` when `fix_target_include_analysis_repos` / `FIX_TARGET_INCLUDE_ANALYSIS_REPOS` is enabled; a repository may appear in both lists) — enforced on `POST /api/chat-pr/propose` and `POST /api/chat-pr` for all callers including admins (`403`, audited as `denied` with `reason: "repo_not_in_fix_target_repos"`). In chat, the AI follows the built-in base PR workflow prompt (`base-pr-prompt.md`, copied from `src/rootcoz/agents/pr-workflow.md`), overridden by any per-request `pr_prompt` (`pr-prompt.md`) and repo-specific `.rootcoz/ROOTCOZ_PR_PROMPT.md` files. See [Creating Follow-Up Issues and Pushing Results](create-follow-up-issues-and-push-results.html).

   `FIX_TARGET_REPOS` (`fix_target_repos`) configures repositories allowed as PR/MR targets, cloned **only for chat and `LLM-Assisted Fix` — never cloned during analysis**. It uses the same comma-separated `name:url[:ref][@token]` or JSON list of `{name, url, ref}` format; a repository may appear in both `analysis_repos` and `fix_target_repos`. Both `POST /api/chat-pr/propose` and `POST /api/chat-pr` strictly reject (`403`, audited as `denied` with `reason: "repo_not_in_fix_target_repos"`) any repository outside the effective `fix_target_repos` set for **all callers including admins** (re-checked at create time as well).

   `FIX_TARGET_INCLUDE_ANALYSIS_REPOS` (`fix_target_include_analysis_repos`, default `false`) additionally includes `analysis_repos` in the allowed `fix_target_repos` set for PR/MR creation when enabled (`tests_repo_url` is always included; deduplicated by canonical URL, preserving `fix_target_repos` entry metadata first).

5. **Jira category.**

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `JIRA_EMAIL` | unset | string | yes | no | yes |
   | `JIRA_API_TOKEN` | unset | string | yes | no | yes |
   | `JIRA_CLOUD_URL` | unset | string | no | no | yes |
   | `JIRA_CLOUD_SSL_VERIFY` | `true` | boolean | no | no | yes |
   | `JIRA_PAT` | unset | string | yes | no | yes |
   | `JIRA_SERVER_URL` | unset | string | no | no | yes |
   | `JIRA_SERVER_SSL_VERIFY` | `true` | boolean | no | no | yes |
   | `JIRA_OAUTH_CLIENT_SECRET` | unset | string | yes | no | yes |
   | `ATLASSIAN_OAUTH_CLOUD_ID` | unset | string | no | no | yes |
   | `ATLASSIAN_OAUTH_CLIENT_ID` | unset | string | no | no | yes |
   | `JIRA_ATST_TOKEN` | unset | string | yes | no | yes |
   | `JIRA_OAUTH_SSL_VERIFY` | `true` | boolean | no | no | yes |
   | `JIRA_SITE_URL` | unset | string | no | no | yes |
   | `JIRA_PROJECT_KEY` | unset | string | no | no | yes |
   | `JIRA_MAX_RESULTS` | `5` | integer > 0 | no | no | yes |
   | `ENABLE_JIRA` | unset | boolean | no | no | yes |
   | `ENABLE_JIRA_ISSUES` | `true` | boolean | no | no | yes |

   Each Jira auth method is a **fully self-contained definition** with its own URL and TLS verification — only `JIRA_PROJECT_KEY`, `JIRA_MAX_RESULTS`, `JIRA_SITE_URL`, `ENABLE_JIRA`, and `ENABLE_JIRA_ISSUES` are shared across methods:

   - **`basic`** (Jira Cloud email + API token): `JIRA_EMAIL`, `JIRA_API_TOKEN`, `JIRA_CLOUD_URL`, `JIRA_CLOUD_SSL_VERIFY`
   - **`pat`** (Jira Server/Data Center bearer PAT): `JIRA_PAT`, `JIRA_SERVER_URL`, `JIRA_SERVER_SSL_VERIFY`
   - **`oauth`** (Atlassian OAuth 2.0 credential): `JIRA_OAUTH_CLIENT_SECRET`, `ATLASSIAN_OAUTH_CLIENT_ID`, `ATLASSIAN_OAUTH_CLOUD_ID`, `JIRA_OAUTH_SSL_VERIFY`
   - **`atst`** (Atlassian service-account scoped token): `JIRA_ATST_TOKEN`, `ATLASSIAN_OAUTH_CLOUD_ID`, `JIRA_OAUTH_SSL_VERIFY`

   **Extracting the cloud ID (`ATLASSIAN_OAUTH_CLOUD_ID`):** the `oauth` and `atst` methods locate your site at the scoped `api.atlassian.com` gateway by cloud ID — a plain UUID, not your site name and not an Atlassian account ID. Get it with an unauthenticated request to your site:

   ```bash
   curl https://your-site.atlassian.net/_edge/tenant_info
   # {"cloudId": "...", "cloudIdEpoch": ...}
   ```

   The authenticated alternative is `POST https://api.atlassian.com/oauth/token/accessible-resources` with a valid OAuth token, which lists every site the token can access along with its `id` (the cloud ID). **Warning:** an Atlassian *account ID* — shaped `digits:uuid`, like the identifiers shown in your Atlassian profile — is **not** a cloud ID. Pasting one as `ATLASSIAN_OAUTH_CLOUD_ID` silently breaks the connection with a confusing HTTP 404 from the gateway, because no site exists at that gateway path; rootcoz rejects account-ID-shaped values at save/request time with a 422 pointing back to `_edge/tenant_info`.

   There are four connection methods — `oauth`, `basic`, `pat`, and `atst` — and the **Server Settings** `jira_auth_mode` row (UI: `Jira → Auth method`) chooses which one is used; availability is one boolean (`jira_availability`) that every consumer asks, so an unavailable Jira is answered by one server-written line naming who must act rather than by a method or field name; there is no `JIRA_AUTH_MODE` environment variable. `oauth` is the Atlassian **OAuth 2.0 credential for service accounts** method: an admin creates the credential in Atlassian Administration (it yields a client ID and a permanent ATOA-prefixed client secret), and rootcoz stores the secret in `JIRA_OAUTH_CLIENT_SECRET` with the client ID in `ATLASSIAN_OAUTH_CLIENT_ID`. The secret is never sent to Jira itself — on each connection rootcoz exchanges it for a short-lived access token (about 1 hour) via the `client_credentials` grant at `https://auth.atlassian.com/oauth/token`, caches it in-process, and sends that token as the Bearer against the scoped `https://api.atlassian.com/ex/jira/{cloud-id}` gateway using REST v3. `JIRA_OAUTH_CLIENT_SECRET`, `ATLASSIAN_OAUTH_CLIENT_ID`, and `ATLASSIAN_OAUTH_CLOUD_ID` are all required for this method — the cloud ID is the method's sole API locator. `JIRA_SITE_URL` supplies `/browse` links (the scoped gateway URL cannot yield a site URL); it must be the site URL itself — rootcoz warns when it is unset, omits the link rather than rendering a broken one when it is set to the `api.atlassian.com` gateway (or anything that is not an absolute http(s) URL), and rejects such a value in Server Settings with a 422. Both the token mint and the gateway calls use `JIRA_OAUTH_SSL_VERIFY`. OAuth 2.0 credentials typically carry only the `read:jira-work`/`write:jira-work` scopes, so the connection test probes project visibility (`/rest/api/3/project`) rather than the current-user endpoint (which needs `read:jira-users` and fails with a scope-mismatch 401).

   The `jira_auth_mode` Server Setting explicitly selects the connection method: `oauth` (client ID + client secret — an access token is minted automatically and sent as the Bearer), `basic` (`JIRA_EMAIL` + `JIRA_API_TOKEN` against `JIRA_CLOUD_URL`), `pat` (`JIRA_PAT` as a Server/DC Bearer token against `JIRA_SERVER_URL`), or `atst` (`JIRA_ATST_TOKEN` — an already-minted Atlassian service-account scoped token, sent as Bearer directly against the scoped `https://api.atlassian.com/ex/jira/{cloud-id}` gateway using REST v3; no token exchange, and `ATLASSIAN_OAUTH_CLOUD_ID` is the method's sole API locator with `JIRA_SITE_URL` supplying `/browse` links, exactly like `oauth`). **An auth method selection is required for the Jira integration** — only the selected method's fields are used, with no prefix sniffing, no precedence chain, and no fallback to the other methods' credentials. When no method is selected, Jira is disabled entirely: no credentials are read, and `jira_enabled` is false regardless of which credentials are configured. The connection test reports `Jira is not configured on this server — an administrator has to set it up in Server Settings.` — the same sentence every other surface returns — and the method-and-field detail (for example, `the 'oauth' Jira auth method needs atlassian_oauth_client_id, atlassian_oauth_cloud_id`) is written to the server log at `DEBUG` instead, where an administrator can read it. Setting `ENABLE_JIRA=false` forces Jira off; setting it to `true` without a selected auth method or a project key logs a warning and stays off. A typical split setup: a local insecure Jira Server via `pat` with `JIRA_SERVER_SSL_VERIFY=false`, and Atlassian Cloud via `oauth` with `JIRA_OAUTH_SSL_VERIFY=true` — the two are configured and verified independently.

   Jira credentials and per-method URLs are **Server Settings only**: `JIRA_EMAIL`, `JIRA_API_TOKEN`, `JIRA_PAT`, `JIRA_OAUTH_CLIENT_SECRET`, `JIRA_ATST_TOKEN`, `JIRA_CLOUD_URL`, `JIRA_SERVER_URL`, and the three `*_SSL_VERIFY` flags (and the `jira_auth_mode` selection) are read exclusively from the environment and the Server Settings DB row. Analysis requests — API bodies and CLI analyze flags alike — cannot carry or override them. Other Jira fields (`JIRA_PROJECT_KEY`, `JIRA_MAX_RESULTS`, `ATLASSIAN_OAUTH_CLOUD_ID`, `JIRA_SITE_URL`, `ENABLE_JIRA`) remain request-tunable. Per-user Jira tokens saved in Profile Settings are a separate path used only for bug creation, project listing, and chat, and are unaffected.

   **Upgrade note (oauth rename):** the setting previously named `jira_oauth_access_token` (`JIRA_OAUTH_ACCESS_TOKEN`) is now `jira_oauth_client_secret` (`JIRA_OAUTH_CLIENT_SECRET`), reflecting what the value really is: the permanent client secret of an Atlassian OAuth 2.0 credential, not a bearer token. On startup a one-time DB migration copies an existing `jira_oauth_access_token` Server Settings row to the new key (the old row is left in place; the new key wins once set), and the old `JIRA_OAUTH_ACCESS_TOKEN` environment variable still works as a deprecated alias when `JIRA_OAUTH_CLIENT_SECRET` is unset. `ATLASSIAN_OAUTH_CLIENT_ID` changed from an inert pass-through to a required field of the `oauth` method.

   **Upgrade note (per-method URL/SSL split):** the shared `JIRA_URL` and `JIRA_SSL_VERIFY` settings were removed — each auth method now carries its own URL and TLS verification (`jira_cloud_url`/`jira_cloud_ssl_verify` for `basic`, `jira_server_url`/`jira_server_ssl_verify` for `pat`, `jira_oauth_ssl_verify` for `oauth`; the `oauth` method's API locator is `atlassian_oauth_cloud_id`, not a URL). On startup a one-time DB migration copies an existing `jira_url` Server Settings row to both `jira_cloud_url` and `jira_server_url`, and a `jira_ssl_verify` row to all three verify flags (old rows are left in place; new keys win once set). The old `JIRA_URL` environment variable still works as a deprecated alias that feeds both URL fields when their canonical env vars (`JIRA_CLOUD_URL`, `JIRA_SERVER_URL`) are unset, and `JIRA_SSL_VERIFY` feeds all three verify flags when their canonical env vars are unset — canonical names always win. Per-request `jira_url`/`jira_ssl_verify` overrides (API bodies, CLI `--jira-url`/`--jira-ssl-verify`) were removed together with the shared settings.

   **Upgrade note (env selection removed):** older releases selected the auth method via the `JIRA_AUTH_MODE` environment variable (and, before that, inferred it from the configured credentials). Neither exists anymore — a `JIRA_AUTH_MODE` env var is ignored. Deployments that previously relied on it must select the method in the Server Settings UI (`Jira → Auth method`) or via `PUT /api/admin/settings`, or Jira will be disabled.

6. **Git providers category** (UI: one `Git providers` tab with two horizontal sub-tabs: `GitHub` and `GitLab`, with `GitHub` active by default).

   GitHub sub-tab:

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `GITHUB_TOKEN` | unset | string | yes | no | yes |
   | `FEEDBACK_REPO_URL` | `https://github.com/myk-org/rootcoz` | string | no | no | yes |
   | `ENABLE_GITHUB_ISSUES` | unset | boolean | no | no | yes |

   `TESTS_REPO_URL` and `TESTS_REPO_TOKEN` are not part of this sub-tab — they live under the **Repos & workspace** tab.

   With `ENABLE_GITHUB_ISSUES` unset, GitHub issue creation auto-enables when both `TESTS_REPO_URL` and `GITHUB_TOKEN` are configured. The user-facing feedback dialog stays available whenever the toggle is not explicitly `false`. `FEEDBACK_REPO_URL` sets the GitHub repository URL where user feedback issues from `POST /api/feedback/create` and `rootcoz feedback-create` are filed. A blank or whitespace-only value coerces back to `https://github.com/myk-org/rootcoz` and never falls through to `TESTS_REPO_URL`. Embedded URL userinfo is stripped in `GET /api/default-server-settings`, and an invalid URL fails feedback creation with `400` naming `FEEDBACK_REPO_URL` without echoing its value.

   When `GITHUB_TOKEN` is set on the server, RootCoz also sends it on read-only release-metadata lookups (`GET /api/releases/latest`, independent of `ENABLE_GITHUB_ISSUES`) to avoid unauthenticated GitHub rate limits; when unset, release lookups stay unauthenticated, and failed upstream lookups are cached for 60 seconds (cleared immediately if `GITHUB_TOKEN` changes).

   The toggle also governs the read-only GitHub duplicate search that runs during analysis, and there it means only *creation*: an explicit `false` disables the duplicate search too, but leaving it unset keeps that search available on a deployment that cannot file issues (no `TESTS_REPO_URL`) as long as `GITHUB_TOKEN` is set and the run has a GitHub repository in scope. The search uses the deployment token only — never a user's.

   PR/MR creation is no longer configured here: the single `ENABLE_LLM_ASSISTED_FIX` toggle lives under **AI & Workflows → LLM-Assisted Fix** together with `FIX_TARGET_REPOS` and `FIX_TARGET_INCLUDE_ANALYSIS_REPOS` (see category 4).

   GitLab sub-tab:

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `GITLAB_URL` | empty | string | no | no | yes |
   | `GITLAB_TOKEN` | unset | string | yes | no | yes |
   | `GITLAB_SSL_VERIFY` | `true` | boolean | no | no | yes |
   | `ENABLE_GITLAB_ISSUES` | unset | boolean | no | no | yes |

   `GITLAB_URL` is the base URL of the GitLab instance (for example `https://gitlab.com` or a self-hosted `https://gitlab.example.com`); an empty value disables the GitLab integration. The URL is normalised (a trailing slash is stripped, anything that is not a valid `http://` or `https://` URL is rejected — query strings, fragments, and control characters are refused too — and any embedded username/password userinfo is stripped and discarded — it is never used for auth) and `GITLAB_SSL_VERIFY` turns TLS verification off for instances with self-signed certificates. `GITLAB_TOKEN` is the server's GitLab personal access token for server-scoped GitLab API access. The GitLab sub-tab carries its own `Test connection` button, which probes `GET <GITLAB_URL>/api/v4/user` with the configured token and never follows redirects.

   Per-user GitLab tokens saved in Profile Settings are a separate credential: they are validated and tested against the server's `GITLAB_URL` and `GITLAB_SSL_VERIFY`, but never fall back to the server's `GITLAB_TOKEN` — a caller without a saved token of their own gets a no-credential result, never a probe with the deployment token.

   `ENABLE_GITLAB_ISSUES` is the explicit GitLab issue-creation toggle. When unset, GitLab issue creation auto-enables as soon as `GITLAB_URL` is configured: the smart `GitLab Issue` button on a report's failure cards (it appears when the job's test or additional repositories are hosted on the configured GitLab instance), `POST /results/{job_id}/preview-gitlab-issue`, and `POST /results/{job_id}/create-gitlab-issue` all become available, and `GET /api/capabilities` reports `gitlab_issues_enabled: true`. An explicit `false` disables issue creation only: the endpoints answer `403`, the button is greyed out with `GitLab issues are disabled on this server`, and the rest of the GitLab integration (token validation, `Test connection`) keeps working. An explicit `true` without `GITLAB_URL` logs a warning and the integration stays off. The toggle gates creation, never the credential: issue creation always uses the `gitlab_token` saved in the caller's Profile Settings and never falls back to the server's `GITLAB_TOKEN`.

   MR creation is likewise governed by `ENABLE_LLM_ASSISTED_FIX` under **AI & Workflows → LLM-Assisted Fix** — GitLab targets additionally require `GITLAB_URL` configured (see category 4).

   **Upgrade note (tab rename):** the tab was previously named `GitHub issues`; the GitHub rows above are unchanged, and a saved `GitHub issues` bookmark opens the `Git providers` tab with the `GitHub` sub-tab active.

7. **Report Portal category.**

   The three exporter categories — `Report Portal`, `Datadog` and `Greenwave` — are one Server Settings tab, `Results exporters`, holding them as three horizontal sub-tabs in alphabetical order (`Datadog`, `Greenwave`, `Report Portal`). Each sub-tab carries its own `Test connection` button below the sub-tab bar.

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `REPORTPORTAL_URL` | unset | string | no | no | yes |
   | `REPORTPORTAL_API_TOKEN` | unset | string | yes | no | yes |
   | `REPORTPORTAL_PROJECT` | unset | string | no | no | yes |
   | `REPORTPORTAL_VERIFY_SSL` | `true` | boolean | no | no | yes |
   | `ENABLE_REPORTPORTAL` | unset | boolean | no | no | yes |
   | `RP_PUSH_CLASSIFICATIONS` | `true` | boolean | no | no | yes |
   | `RP_PUSH_ROOTCOZ_URL` | `true` | boolean | no | no | yes |
   | `RP_PUSH_TRACKER_LINKS` | `true` | boolean | no | no | yes |
   | `RP_ALLOW_UNREVIEWED_PUSH` | `false` | boolean | no | no | yes |

   Auto-detection mirrors GitHub: with the toggle unset, Report Portal is on when URL, token, and project are all set. `RP_PUSH_CLASSIFICATIONS` maps RootCoz classifications to Report Portal defect types (`PRODUCT_BUG`, `AUTOMATION_BUG`, `SYSTEM_ISSUE`). `RP_ALLOW_UNREVIEWED_PUSH` is the escape hatch for the manual-push review gate: by default a manual push is refused with `409 job has N unreviewed failure(s) — review them before pushing` until every failure in the pushed scope is reviewed; set it to `true` to let Report Portal pushes through regardless. The gate covers the scope the push is about, not the whole job: a child-scoped push (`child_job_name` + `child_build_number`) is reviewed against that child's failures alone, so a fully reviewed child can be published while a sibling or the parent still waits. The `409` names this setting, so an operator reading the error knows the hatch exists. It is a server-level toggle (env var or Server Settings) with no request-payload or CLI equivalent.

8. **Datadog category** (UI: `Server Settings → Results exporters → Datadog`).

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `DATADOG_API_KEY` | unset | string | yes | no | yes |
   | `DATADOG_APP_KEY` | unset | string | yes | no | yes |
   | `DATADOG_SITE` | unset | string | no | no | yes |
   | `DATADOG_SERVICE` | unset | string | no | no | yes |
   | `DATADOG_ENV` | unset | string | no | no | yes |
   | `ENABLE_DATADOG` | unset | boolean | no | no | yes |
   | `DD_PUSH_CLASSIFICATIONS` | `true` | boolean | no | no | yes |
   | `DD_PUSH_ROOTCOZ_URL` | `true` | boolean | no | no | yes |
   | `DD_PUSH_TRACKER_LINKS` | `true` | boolean | no | no | yes |
   | `DD_ALLOW_UNREVIEWED_PUSH` | `false` | boolean | no | no | yes |

   Same enable semantics as Report Portal: when `ENABLE_DATADOG` is unset, the exporter is enabled automatically once `DATADOG_API_KEY`, `DATADOG_APP_KEY`, **and** `DATADOG_SITE` are all configured; set `ENABLE_DATADOG=false` to force it off. RootCoz posts to the Datadog **v2 event intake** (`https://event-management-intake.{site}/api/v2/events`), which authenticates every request with **both** keys. `DATADOG_API_KEY` is the API key (32 hex characters, sent as the `DD-API-KEY` header) that identifies the organization; `DATADOG_APP_KEY` is the application key (`ddapp…` prefix or exactly 40 hex characters, sent as the `DD-APPLICATION-KEY` header) that authorizes the request. The v2 intake rejects an API key on its own, which is why the exporter stays disabled until both are set. A missing key fails fast with its own message naming that setting. An application key pasted into `DATADOG_API_KEY` is rejected with an error telling you to move it to `DATADOG_APP_KEY`, and a 32-hex API key pasted into `DATADOG_APP_KEY` is rejected the same way. Service Access Tokens (`ddsat…` prefix — no event write scope exists in Datadog) are rejected in either slot. Leave the application key's scopes empty (unscoped) when creating it in Datadog: Datadog defines no `events_write` scope, so selecting any scope restricts the key to only those scopes and causes `POST /api/v2/events` to fail with `403 Forbidden`. For least privilege, create an unscoped application key under a dedicated Datadog service account — `Actions API access` is not needed. `DATADOG_SITE` is the Datadog site hostname (`datadoghq.eu`, `datadoghq.com`, …) — there is no built-in default, you choose your regional site. Server Settings offers Datadog's published sites as a picker rather than a free-text box, and the server stores the bare hostname: a pasted `https://datadoghq.eu/` or `api.datadoghq.com` is saved as `datadoghq.eu` / `datadoghq.com`, so one site never ends up with two spellings. A value that is not a hostname is rejected at save time with the accepted sites named, instead of being stored and failing later at push time; the picker still accepts a typed hostname, so a newly published region works before the list is updated — and it is used both for the intake host and for the connection test. `DATADOG_SERVICE` and `DATADOG_ENV` optionally feed the `service:` and `env:` tags on emitted events; the tags are omitted when unset. The Server Settings **Test connection** button validates the API key only, with the documented `GET https://api.{site}/api/v1/validate`. There is no documented side-effect-free probe for the event-write permission the intake needs, so the application key is checked for presence and shape (prefix/hex format, right slot, not a Service Access Token) and reported as present; Datadog validates its write permission when the first event is published — a failed first push is the only true test of that permission.

   The three `DD_PUSH_*` toggles mirror the `RP_PUSH_*` trio and control what goes into each event: `DD_PUSH_CLASSIFICATIONS` adds the `tfa.classification` tag, the `[classification]` title prefix, and the classification line in the event message; `DD_PUSH_ROOTCOZ_URL` adds the RootCoz report link to the event message (only when `PUBLIC_BASE_URL` is set); `DD_PUSH_TRACKER_LINKS` adds the tracked-in Jira/GitHub/GitLab issue links to the event message. Every event is sent with `category: alert` — the v2 schema's `category` is an enum of `change` | `alert` with no generic event category, and a failed test is an alert — and the exporter never sets a severity: classification (root cause) and severity are unrelated axes. Datadog's documented v2 limits are enforced: a title over 500 characters or a message over 4000 is truncated and marked `… [truncated]`, never silently cut. `DD_ALLOW_UNREVIEWED_PUSH` is the Datadog-side escape hatch for the manual-push review gate: by default a manual push is refused with `409 job has N unreviewed failure(s) — review them before pushing` until every failure in the pushed scope is reviewed (same child-scoping as Report Portal); set it to `true` to let Datadog pushes through regardless. Each exporter's toggle is independent — enabling the Report Portal one does not ungate Datadog, and unknown/future exporters have no toggle and stay gated.

   Every push also writes a metrics scoreboard: one `POST https://api.{site}/api/v2/series` after the events, carrying two gauges (series type `3`). `rootcoz.failures.classification` is tagged `job_name`, `build_number`, and `tfa.classification`; `rootcoz.failures.pattern` is tagged `job_name`, `build_number`, and `tfa.failure_pattern`. A child-scoped push adds `child_job_name`, `child_build_number` and `rootcoz.scope_id` to that identity — the same scope tags its events carry — so a child writes its own series instead of overwriting the parent build's scoreboard or another child's. `rootcoz.scope_id` is a hash of the child job name and child build number: the readable `child_job_name` tag is lossy by construction (`linux/py311` and `linux_py311` collapse to the same value), and a gauge is keyed on its tags, so the pair needs one value that cannot collide. Every category the vocabulary can produce is sent on every push, zeros included, because Datadog keeps the last value of a series it stops receiving — a skipped category would leave the previous build's count in place and the dashboard would double-count. A value is the current number of that build's failed tests in that category within the pushed scope: a re-push sets the same counts instead of adding, and a child-scoped push counts only that child. Points carry the push time, the same second the events of that run carry. A value outside the stored vocabulary is folded into an `unknown` series rather than published under its own name: the series list has to stay enumerable, or nothing can ever reset that value. With `DD_PUSH_CLASSIFICATIONS` off the classification gauges are still sent, all zeros — a gauge is overwritten or not, and omitting it leaves the counts a previous push published in place. A push with no failures still posts the zero-filled series, so a job that re-runs clean resets its scoreboard instead of keeping the last failed counts. `rootcoz.push_id` and `rootcoz.analysis_id` are deliberately **not** metric tags — a tag that changes every push would leave the previous push's last value in place (the double-count returns) and each new tag combination would bill as a new custom metric; both ids remain on the events. Metric tag values are lowercase and identical to the event tags (`CODE ISSUE` → `code_issue`; `tfa.classification` on events is lowercase too), so one dashboard filter matches either. The events also carry `team`, `tier`, and `version` when the job declares them (`--team`/`--tier`/`--version`, `metadata-rules.yaml`, the UI, or the API; an undeclared dimension is omitted, never empty) and `reviewed_by` when the test was human-reviewed. The `--tag` and `--label` CLI flags stay RootCoz-only and are never forwarded to Datadog, and `--source file` and `--source raw` pushes export `build_number:0` because neither source has a CI build number. The same metrics request also carries one count series, `rootcoz.jobs.by_metadata` (series type `1`, `interval` `1`, value `1.0`), tagged **only** with the declared `team`, `tier`, and `version`: no `job_name`, no `build_number`, no other per-build identity, so a series is not minted per job. Summed with `.as_count()` and grouped by `team`, it counts pushes — it is sent on every push, including a child-scoped push and a run with no failures, and it is append-only, so a re-push adds a point and a changed metadata value starts a point on its own series. The scoreboard is skipped when the push aborted on rejected credentials (`401`/`403`), and a metrics failure never undoes the events already sent: it is reported in the push result as `series` (the count Datadog accepted) and `series_error`, and the dialog says the events went through.

9. **Greenwave category** (UI: `Server Settings → Results exporters → Greenwave`).

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `ENABLE_GREENWAVE` | `false` | boolean | no | no | yes |
   | `GREENWAVE_URL` | unset | string | no | no | yes |
   | `GREENWAVE_API_TOKEN` | unset | string | yes | no | yes |
   | `GREENWAVE_OIDC_TOKEN_URL` | unset | string | no | no | yes |
   | `GREENWAVE_OIDC_CLIENT_ID` | unset | string | no | no | yes |
   | `GREENWAVE_OIDC_CLIENT_SECRET` | unset | string | yes | no | yes |
   | `GREENWAVE_KEYTAB_PATH` | unset | string | no | no | yes |
   | `GREENWAVE_KEYTAB_PRINCIPAL` | unset | string | no | no | yes |
   | `GREENWAVE_KRB5_SERVICE` | `HTTP` | string | no | no | yes |
   | `GREENWAVE_KRB5_REALM` | unset | string | no | no | yes |
   | `GREENWAVE_CLIENT_CERT` | unset | string | no | no | yes |
   | `GREENWAVE_CLIENT_KEY` | unset | string | no | no | yes |
   | `GREENWAVE_CA_BUNDLE` | unset | string | no | no | yes |
   | `GREENWAVE_BASIC_USER` | unset | string | no | no | yes |
   | `GREENWAVE_BASIC_PASSWORD` | unset | string | yes | no | yes |
   | `GREENWAVE_SSO_AUDIENCE` | unset | string | no | no | yes |
   | `GREENWAVE_DEFAULT_WAIVER_COMMENT` | built-in template (see below) | string | no | no | yes |
   | `GREENWAVE_VERIFY_SSL` | `true` | boolean | no | no | yes |

   The Greenwave exporter is **WaiverDB-only**: it submits waivers to `POST <GREENWAVE_URL>/api/v1.0/waivers/` to lift failed gating testcases (CI owns ResultsDB results). Every Greenwave setting is editable at runtime through Server Settings — none are server-only or restart-required. The Greenwave sub-tab of `Results exporters` holds 19 settings — 18 env-backed settings plus the DB-only `greenwave_auth_mode`, which has no environment variable. `GREENWAVE_SSO_AUDIENCE` is visible and editable only while `sso` is the selected auth mode, and each auth mode exposes only its own credential fields.

   **Enable Greenwave first.** `ENABLE_GREENWAVE` is a plain boolean, default `false`: the exporter is off until it is explicitly set to `true`, and it must be turned on together with `GREENWAVE_URL` and a selected auth method whose required fields are configured. `ENABLE_GREENWAVE=true` never bypasses a missing prerequisite — when the selected method's fields, the URL scheme, or the token shape are still bad, the server logs a warning and the exporter stays off (a push or test-connection is refused with the reason, and the exporter is reported as not enabled).

   The auth method is selected by the **Server Settings** `greenwave_auth_mode` row (UI: `Results exporters → Greenwave → Auth method`): `bearer`, `oidc`, `kerberos`, `mtls`, `basic`, `none`, or `sso`. There is no `GREENWAVE_AUTH_MODE` environment variable — like `JIRA_AUTH_MODE`, the selection is deliberately database-only, and an env var of that name is ignored, so an operator who sets it will see nothing happen. **An auth method selection is required for the Greenwave exporter** — only the selected method's fields are used, with no credential sniffing and no fallback. With no method selected, the exporter is disabled entirely regardless of which credentials are configured.

   `GREENWAVE_URL` (the WaiverDB URL), `GREENWAVE_CA_BUNDLE`, `GREENWAVE_VERIFY_SSL`, and `GREENWAVE_DEFAULT_WAIVER_COMMENT` are shared across methods:

   - **`bearer`** (static WaiverDB API token): `GREENWAVE_API_TOKEN`
   - **`oidc`** (OIDC client-credentials grant): `GREENWAVE_OIDC_TOKEN_URL`, `GREENWAVE_OIDC_CLIENT_ID`, `GREENWAVE_OIDC_CLIENT_SECRET`
   - **`kerberos`** (SPNEGO/Negotiate with a static client keytab): `GREENWAVE_KEYTAB_PATH`, `GREENWAVE_KEYTAB_PRINCIPAL`, `GREENWAVE_KRB5_SERVICE`, `GREENWAVE_KRB5_REALM`
   - **`mtls`** (TLS client certificate): `GREENWAVE_CLIENT_CERT`, `GREENWAVE_CLIENT_KEY`
   - **`basic`** (HTTP Basic): `GREENWAVE_BASIC_USER`, `GREENWAVE_BASIC_PASSWORD`
   - **`none`** (no authentication): only `GREENWAVE_URL` — for unauthenticated or test WaiverDB instances
   - **`sso`** (Red Hat SSO user OIDC token): `GREENWAVE_URL` (strict HTTPS) plus the Red Hat SSO provider (`SSO_REDHAT_ISSUER`, `SSO_REDHAT_CLIENT_ID`, `SSO_REDHAT_CLIENT_SECRET`), and optionally `GREENWAVE_SSO_AUDIENCE` — each push authenticates as the **requesting caller's own active Red Hat SSO browser session**. An expired access token is refreshed with Red Hat SSO's `refresh_token` and written back to the session row; the browser session's encrypted token blob (`sessions.sso_tokens_enc`, Fernet-encrypted at rest) is deleted with the session on logout, expiry, account disable, or deletion, cleared immediately when Red Hat SSO is unlinked, and rendered unreadable — so refused — after a `ROOTCOZ_ENCRYPTION_KEY` rotation. `GREENWAVE_SSO_AUDIENCE` is an optional target audience for an RFC 8693 token exchange against Red Hat SSO for the WaiverDB write; when unset, the caller's refreshed access token is forwarded directly. There is no fallback to any deployment/server credential: `sso` mode is **browser-session only**, so a CLI, API-key, proxy, or non-Red-Hat-SSO caller is refused with an actionable error telling them to sign in through Red Hat SSO in the browser (CLI device-flow sessions deliberately do not store IdP OIDC tokens). The `Test connection` button in this mode probes WaiverDB with the calling admin's own Red Hat SSO browser session.

   `GREENWAVE_API_TOKEN` applies **only** in `bearer` mode (as the WaiverDB bearer token); in every other mode it is neither required nor used.

   **Upgrade note (auth mode and enable toggle required):** the Greenwave exporter no longer auto-enables from configured credentials — an admin must set `ENABLE_GREENWAVE=true` and select an auth method in Server Settings (`Results exporters → Greenwave`) or via `PUT /api/admin/settings`. With `ENABLE_GREENWAVE=false` (the default) or no method selected, the exporter is **disabled** no matter what is configured. A deployment that previously worked with only `GREENWAVE_URL` and `GREENWAVE_API_TOKEN` in the environment is disabled after upgrading until an admin enables the toggle and selects `bearer` there. This is a breaking change: plan the Server Settings visit as part of the upgrade.

   URL validation: `GREENWAVE_URL` must be HTTPS with a hostname, and must not embed userinfo, a query string, a fragment, or an invalid port — a malformed or credential-bearing URL is a configuration error, not a silent skip. `none` is the sole mode allowing plain `http://` on loopback hosts — `localhost` / `127.0.0.1` / `::1`; remote WaiverDB hosts always require `https://`, every other mode requires HTTPS, and `GREENWAVE_OIDC_TOKEN_URL` is HTTPS-only in all modes. Structural problems (userinfo, query, fragment, invalid port, no hostname) reject the value when it is saved or the server starts. The **scheme** rule is deliberately enforced one step later — at the push boundary and in the settings write path — because the URL can come from the environment while the auth mode only ever comes from the database: validating the scheme at startup would make a merged environment+database configuration unbuildable, which would discard every database override. The settings write path includes the env→DB **save-to-database** action on a Server Settings row: promoting an environment value is a settings write, so a value the current mode would refuse is refused there too, with the same reason a PUT gives. The visible effect of a credential-bearing mode over plain HTTP is therefore an exporter reported as **not enabled** (and a push or test-connection refused with the reason), never a silently accepted configuration.

   Kerberos operational setup: the keytab must be **mounted into the container** — `GREENWAVE_KEYTAB_PATH` points at the mounted file and `GREENWAVE_KEYTAB_PRINCIPAL` is the client principal it holds (`user@REALM`). `GREENWAVE_KRB5_SERVICE` is the service class of the target SPN (default `HTTP`). When `GREENWAVE_KRB5_REALM` is unset (the default), RootCoz passes the bare target hostname as a GSSAPI hostbased service (`<service>@<host>`) so `krb5.conf` (`[domain_realm]` / `default_realm`) resolves the service realm (this avoids MIT Kerberos escaping `@REALM` into the hostname). Set `GREENWAVE_KRB5_REALM` only when you need to explicitly pin the Kerberos service principal `<service>/<host>@<REALM>` (for example, in cross-realm deployments where `krb5.conf`'s `[domain_realm]` does not map the target host to the desired service realm). A `krb5.conf` describing your realm and KDC is required — set the standard `KRB5_CONFIG` environment variable to its path. The container image ships `pyspnego[kerberos]` and the krb5 runtime libraries, so no extra install is needed. A Kubernetes deployment mounts these files through the Helm chart: set `greenwave.keytabBase64` and `greenwave.krb5Conf` (the raw `krb5.conf` contents) in the chart values — the chart writes `krb5.conf` into the mounted Secret and exports `KRB5_CONFIG=<greenwave.mountPath>/krb5.conf` automatically, so Kerberos mode works on Kubernetes/OpenShift without relying on DNS SRV records to discover the realm. See `chart/README.md`; where the chart values differ from this description, follow the chart.

   **Waiver metadata is per-job, not server-side.** The settings above configure the connection only. The WaiverDB gating metadata travels with each analysis request: `POST /analyze` and `POST /submit` accept an optional `waiver` object — `{"waiver": {"subject_type": "product-build", "subject_identifier": "my-package-1.0.0-1", "product_version": "product-1.0", "testcases": ["ci.tier-1.smoke"]}}` — persisted on the job (CLI `rootcoz analyze` / `rootcoz submit --waiver-subject-type`, `--waiver-subject-identifier`, `--waiver-product-version`, repeatable `--waiver-testcase`; Report UI New Analysis collapsible `Greenwave / Waiver` section). All 4 fields are required together when a `waiver` is sent, with at most 50 testcases. Server Settings holds no `subject_type`, build-tag pattern, or default subject/testcase/product-version templates: a Greenwave push (`POST /results/{job_id}/push/greenwave`, CLI `rootcoz push --plugin greenwave`) reads them from the stored `job.waiver` and returns `422` for a job that has none. The push accepts optional repeatable `testcase` query params — a subset of `job.waiver.testcases` (omit to waive all) — and an optional `waiver_comment` (the user's additional comment — see `GREENWAVE_DEFAULT_WAIVER_COMMENT` below). Before pushing, `GET /api/results/{job_id}/greenwave-status` (CLI `rootcoz results greenwave-status JOB_ID`) queries WaiverDB for each configured testcase's latest waiver state, including `waived: false` un-waives.

   `GREENWAVE_DEFAULT_WAIVER_COMMENT` (`greenwave_default_waiver_comment`, non-sensitive, runtime-editable) is the default WaiverDB comment template. Its built-in default is the three-line, newline-separated template `Reviewed by: {reviewed_by}.\nWaived by: {waived_by}.\nGenerated by RootCoz (AI).` (one sentence per line), and it supports `{reviewed_by}` (the unique human reviewers of the pushed scope; failures auto-reviewed by `rootcoz-ai` render `Auto-reviewed by RootCoz`, and a mixed scope lists the human reviewers followed by `Auto-reviewed by RootCoz`), `{waived_by}` (the pushing user), `{report_url}`, `{classification}` (the unique effective classifications of the pushed scope), `{job_name}`, and `{build_number}`. The template is always rendered and always included in the WaiverDB comment. A non-blank `waiver_comment` on a push (API `waiver_comment`, CLI `--waiver-comment`, the push dialog's `Additional comment` field) is the optional user comment, **appended on a new line at the end** of the admin-generated comment — it never replaces or removes it. On the CLI, an omitted `--waiver-comment` falls back to the CLI-side `greenwave_waiver_comment` value from `config.toml`; a blank `--waiver-comment ""` suppresses that config value and sends only the admin-generated comment. A template that renders empty falls back to the built-in default. The comment is rendered once for the whole push and sent with every waiver.

   > **Tip:** You can inspect WaiverDB permissions read-only via `GET <waiverdb-url>/api/v1.0/permissions` to verify allowed `testcases` prefixes and authorized groups/users. The `Test connection` button (and `rootcoz settings test greenwave`) exercises the selected auth mode end-to-end against WaiverDB with one read-only authenticated `GET {GREENWAVE_URL}/api/v1.0/waivers/?limit=1` — WaiverDB write permission for a specific gating testcase is proven only on the push itself.

   In the Report UI, the `Push to Greenwave` button does not appear when Greenwave is disabled or not configured on the server — it is hidden even for a job that carries `waiver` metadata. When Greenwave **is** enabled on the server, the button is visible but disabled with a tooltip when the job has no `waiver` metadata, has no failures, or still has unreviewed failures in scope; it is enabled only when the job has `waiver` metadata, has failures to waive, and every failure in scope is reviewed — human-reviewed or auto-reviewed by `rootcoz-ai` (a notice banner in the dialog says how many failures were auto-reviewed). The push dialog shows the read-only `subject_type`, `subject_identifier`, and `product_version` from `job.waiver`, checks existing waivers via `/api/results/{job_id}/greenwave-status` (already-waived testcases appear with a `Waived` badge and no checkbox; un-waived — `waived: false` — testcases appear with checkboxes checked by default), shows the optional `Additional comment` field first, followed by the read-only `Waiver comment` preview — the admin-generated comment rendered from the default template, which the backend always includes in the push — and the preview live-updates so that text typed in the `Additional comment` field is appended on a new line at its end (it never replaces the admin-generated comment), supports narrowing the testcase selection on a partial-failure retry (`failed_testcases` only), and ends in a post-push confirmation view with a single `Done` button. The authenticated identity (service account or, in `sso` mode, the caller) must also hold **WaiverDB write permission for the target gating testcase** — without it, WaiverDB rejects the waiver with HTTP `403`. Waivers are submitted only when every failure in the pushed scope is reviewed — by a human or auto-reviewed by `rootcoz-ai` (`{reviewed_by}` renders `Auto-reviewed by RootCoz` for the latter); unreviewed failures block the push, and no setting bypasses them.

10. **Auth and Security category.**

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `SECURE_COOKIES` | `true` | boolean | no | **yes** | yes (restart) |
   | `TRUST_PROXY_HEADERS` | `false` | boolean | no | **yes** | yes (restart) |
   | `REQUIRE_APPROVAL` | `true` | boolean | no | no | yes |
   | `ADMIN_WAIT_APPROVE_MSG` | empty | string | no | no | yes |
   | `ALLOWED_USERS` | empty | string | no | no | yes |
   | `DEFAULT_USER_ROLE` | `reviewer` | string | no | **yes** | yes (restart) |
   | `SESSION_TTL_HOURS` | `720` | integer 1–87600 | no | no | yes |
   | `AUDIT_RETENTION_DAYS` | `90` | integer 0–36500 | no | no | yes |
   | `AUDIT_MAX_ROWS` | `0` | integer ≥ 0 | no | no | yes |
   | `AUDIT_AUTH_FAILURE_MAX_PER_MINUTE` | `20` | integer ≥ 0 | no | no | yes |
   | `LOGIN_LOCKOUT_ENABLED` | `true` | boolean | no | no | yes |
   | `LOGIN_LOCKOUT_THRESHOLD` | `5` | integer ≥ 0 | no | no | yes |

   `ADMIN_KEY` bootstraps the `admin` superuser that lives outside the database; log in as `admin` with that key. It is environment-only: Server Settings shows it masked (read-only) but rejects any attempt to set, persist, or reset it — keep the env var authoritative. `DEFAULT_USER_ROLE` accepts only `viewer`, `reviewer`, or `operator` — any other value fails validation at startup. `ALLOWED_USERS` is the deployment's **write** allow-list — it exists for the case where a wide population can authenticate (self-registration, or a trusted proxy/SSO through `TRUST_PROXY_HEADERS`) while only a known team should be able to create or modify data. It is a comma-separated list of usernames and is empty by default, which means no username restriction: every authenticated user is then limited only by their role. Setting it does not grant anything — a listed reviewer is still a reviewer — it restricts the write routes to the listed accounts. When it is non-empty it bounds **creation** as well as writes, at four points: at registration, where a username that is not on the list is rejected with `403 Registration is restricted. Contact an admin.` before the account is created; at the first SSO login, where an unlisted name is refused before any account is created (the choice screen reports it and the one-time ticket stays usable, so the person can pick another name); at **proxy provisioning**, where an `X-Forwarded-User` name that is not on the list is not authenticated at all and no account row is created — the same rule as the SSO path, because a proxy header is not an exemption from it; and after authentication, on the protected routes that call the allow-list check, where admins always bypass it and any other off-list or unauthenticated caller gets `403 User not allowed. Contact an administrator to be added to the allow list.` A user who was registered before the list tightened can therefore still hold an account but gets 403 on those routes, and an operator who is not listed loses the writes their role would otherwise allow — which is the intended effect of a non-empty list. It is editable in Server Settings like any other server-wide setting (the deployment env supplies the default, a saved value overrides it) — one console for the server, and an admin bypasses the list so tightening it can never lock them out.

   **First-party SSO (Google, GitHub, OpenShift, Red Hat SSO).** A provider is offered only when **all** of its settings are present, so a half-configured provider never renders a button and its login route answers a generic refusal. `PUBLIC_BASE_URL` is required as well: the OAuth callback and the post-logout redirect are built from it and never from request headers, so a deployment behind a proxy must set the public origin it is reached at. Register `{PUBLIC_BASE_URL}/api/auth/sso/{provider}/callback` as the authorized redirect URI at the app you create — the Google Cloud Console, a GitHub OAuth App, the cluster's OpenShift OAuth server, or the Red Hat SSO realm client — where `{provider}` is one of `google`, `github`, `openshift`, `redhat` (e.g. `https://rootcoz.example.com/api/auth/sso/redhat/callback`). To have signing out end the provider's session as well, also register `{PUBLIC_BASE_URL}/login` as a **post-logout redirect URI** (Keycloak and Red Hat SSO: the client's *Valid post logout redirect URIs*). Google and GitHub have no such setting and only log out locally: their own session survives, so use a private browser profile or sign out at the provider too if that matters. Google needs its client pair; GitHub needs its pair and the `user:email` scope — without that scope GitHub answers its email endpoint with a 403, so the login fails outright (independently of whether a domain allow-list is set). The GitHub provider talks to `github.com` / `api.github.com`; a GitHub Enterprise Server installation serves its own endpoints and is not supported yet. Red Hat SSO additionally needs `SSO_REDHAT_ISSUER` (a Keycloak realm issuer — see below). OpenShift uses two origins instead (with no OIDC discovery): `SSO_OPENSHIFT_ISSUER` is the cluster's **OAuth server origin** used for `/oauth/*` code exchange (an OpenShift OAuth server is not an OIDC provider, never issues an ID token, and has no `iss` claim to match), and `SSO_OPENSHIFT_API_URL` is the cluster **API server** (`https://api.<cluster>:6443`), where the account is read — so OpenShift sign-in is offered only when both are set, and a login configured with the OAuth origin alone fails at the account lookup. Both are held to the `https` rule below. See [Sign in with SSO](sign-in-with-sso.html) for creating the cluster-scoped `OAuthClient` and configuring a combined cluster CA bundle via `SSL_CERT_FILE`. `SSO_REDHAT_ISSUER` is a Keycloak **realm issuer**, and the realm path is part of it: give the full value the realm publishes, e.g. `https://sso.redhat.com/auth/realms/redhat-external`. Keep `/auth/realms/<realm>` — dropping it makes discovery request the wrong URL and the login cannot complete. What must *not* be appended is a `/.well-known/…` suffix or a trailing slash: discovery is fetched at `{issuer}/.well-known/openid-configuration`, and the value has to equal the ID token's `iss` claim exactly. Either way the value must be **https**: discovery, JWKS (where the provider publishes them) and the token exchange all cross it, so plaintext is refused (http is accepted only for a loopback development server, e.g. `http://localhost:8443`). A malformed issuer is rejected when the setting is written, rather than silently removing the provider's button. Without `SSO_GOOGLE_CLIENT_ID`/`SSO_GOOGLE_CLIENT_SECRET` nothing changes for an existing deployment: no public surface is added that a non-SSO user can reach. `SSO_ALLOWED_DOMAINS` is the deployment's own admission rule, independent of any provider: a comma-separated list of email domains (`redhat.com,example.org`, a leading `@` is accepted). An entry matches that domain and its real subdomains — `alice@eng.redhat.com` passes for `redhat.com`, while `notredhat.com` and `redhat.com.evil.io` do not. It is checked on **every** SSO login before any account is looked up, so removing a domain also cuts off an account that is already linked, on its next sign-in; a login whose address is missing is refused, and an address is accepted only when it is positively verified — the provider asserts `email_verified` as `true` — or authoritative, meaning only the deployment's IdP or cluster admin can write it (while an OpenShift identity email would be authoritative without `email_verified`, RootCoz's `user:info` scope cannot read `identities`, so OpenShift logins return no email and are refused while `SSO_ALLOWED_DOMAINS` is set — see [Sign in with SSO](sign-in-with-sso.html); Red Hat SSO, Google and GitHub publish `email_verified` and must send `true`). A GitHub account with no verified address is refused while the list is set, and its unverified profile address is never stored on the identity. It never applies to username + API-key logins or to `ADMIN_KEY`, so an administrator cannot lock themselves out. Leave it empty to accept any domain the provider verifies, and pair it with `REQUIRE_APPROVAL` when the provider's tenant is wider than the team that should have access — the domain list decides *who may sign in*, approval decides *when they may act*.

   `SSO_STATE_TTL_SECONDS` bounds how long a login attempt (the sealed CSRF/PKCE cookie) stays valid — the default of 600 seconds is enough for a human to pick an account and too short to replay a captured link.

   **Command-line sign-in (device flow).** `rootcoz auth sso` asks the server for a code pair, prints `{PUBLIC_BASE_URL}/login/device` and a short user code, and waits. The person opens that URL in any browser, is already signed in, sees the client name the terminal reported, and approves; the CLI's next poll receives a **session token** — bounded by `SESSION_TTL_HOURS` — which it prints once and never writes to disk for you (put it in the server's `api_key`, or export `ROOTCOZ_API_KEY`). Nothing here rotates your API key: a login on a second machine never invalidates the first. Removing the token locally does not revoke its server session (logout only deletes cookie-backed browser sessions); to revoke an exposed token before it expires, rotate the account's API key (which invalidates all sessions for that account) or disable the account. `SSO_DEVICE_CODE_TTL_SECONDS` (default `600`) is how long a code stays approvable, and `SSO_DEVICE_POLL_INTERVAL_SECONDS` (default `5`) is the minimum spacing between polls — the server refuses an earlier poll with `slow_down` and the CLI widens its interval by 5 seconds each time, so the pair is what bounds how fast an unapproved code can be probed. Live pending codes are capped both globally (500) and per caller (50); hitting either limit returns `429` (the start route is anonymous and the hourly purge is much slower than a caller can insert). The flow needs at least one configured provider (otherwise it answers `404`) and `PUBLIC_BASE_URL` for an absolute approval URL — without it the CLI receives the bare path and joins it with its own `--server`. Approving a code stamps the session with the approver's provider when they signed in through SSO, so a later logout can end that IdP session too; approving with a username + API key leaves the session without a provider, which is why the CLI's token never depends on one.

   > **Warning:** Set `SECURE_COOKIES=false` only for local HTTP development. Behind a TLS-terminating proxy, leave it `true` or sessions will not be stored by the browser.

   `TRUST_PROXY_HEADERS=true` makes `X-Forwarded-User` a valid identity for every route, which means the proxy becomes the authentication boundary. Only enable it behind a proxy you control. A name with no account gets one on its first request: `created_via='proxy'`, the role from `DEFAULT_USER_ROLE`, and the status every new account gets — `pending` while `REQUIRE_APPROVAL` is on (an admin then approves it from the pending list) and `active` when it is off. The proxy proves *who* someone is, not that they may act, so approval is not bypassed; each provisioning is audited as `auth.proxy_provisioned`, and each refusal as `auth.proxy_provision_refused` with its reason. A name outside `ALLOWED_USERS` is refused **entirely** — no account is created and the request is not authenticated (unlike a password user off the list, who still signs in and can read, because the list bounds writes for them) — so a proxy deployment that sets `ALLOWED_USERS` limits which forwarded names may reach the app at all. A **malformed** name that the user store refuses is **not** authenticated at all, and neither is a name outside `ALLOWED_USERS`: a row-less identity would sit outside the approval gate, which is the one thing this path must not allow. Reserved names never reach the store either: `admin` and `rootcoz-ai` are always refused before any lookup, because the bootstrap administrator has no row to resolve and a system identity is not a person — a proxy forwarding one of those names grants nothing. Provisioning a new `rootcoz*` name is also refused, while any pre-existing legacy `rootcoz*` account remains able to authenticate.

   `LOGIN_LOCKOUT_ENABLED` is the switch that turns account lockout on or off at runtime (Server Settings → Auth & Security, no restart): while it is off the threshold is ignored and no account is locked, but accounts locked earlier stay locked until an admin unlocks them — a security control never releases people silently. `LOGIN_LOCKOUT_THRESHOLD` is a different control from the audit cap below, and the two must not be confused: it counts **consecutive failed logins for one account** and locks that account after this many, refusing further attempts (with the same `401` as a wrong key) until an administrator unlocks it. `0` disables lockout entirely. The lock does not expire on its own — an attacker who can wait out a timer is not deterred by one. A lock only refuses **new sign-ins**: existing sessions and API keys keep working, so nobody can use the public login endpoint as a kill-switch for another account's CI access (`disabled`, by contrast, refuses every path). Every lock, unlock, disable and enable is audited, and a locked or disabled account still produces `auth.login_blocked` rows with `reason: locked` / `reason: disabled`.

      `AUDIT_AUTH_FAILURE_MAX_PER_MINUTE` bounds the cheap-to-produce end of the audit trail. It guards four kinds of row, and **not every guarded row is a refusal**: credential failures (`auth.login_failed`, `auth.login_blocked`, `auth.sso_login_failed`, `auth.sso_login_blocked`), the entry points anyone can drive at request rate without a credential — `auth.sso_login_start` and `auth.sso_device_started`, which record a *successful* start, `auth.sso_device_approve_refused`, and `auth.proxy_provision_refused` (asked on `/login` and again on every request the middleware resolves, so an unlisted forwarded name would otherwise write a row per retry) — `admin.db_backup` `403` denials (`admin_required`, `cross_origin`, and `tool_session_forbidden`), isolated to `outcome="denied"` in their own `admin.db_backup` family, and `auth.tool_session_denied` (`reason="tool_session_forbidden"`, for internal AI/chat tool sessions hitting blocked user/SSO/credential/server-provider endpoints), isolated to `outcome="denied"` in its own `auth.tool_session_denied` family. Before storing one of those rows the server counts its family's rows in the last 60 seconds — per username at this limit, and server-wide at ten times it — and once either budget is spent the row is skipped. The budget is spent **per family, never across them** — the four groups above each have their own per-username and server-wide allowance — so a flood of public SSO starts cannot spend the budget that records failed password logins: the noisy family must not be able to quiet the one an investigation reads. The server-wide budget is what bounds a distributed flood, and it is deliberately larger than the per-username one: with equal budgets, 20 junk usernames would exhaust the shared allowance and the trail would then lose the rows for a targeted account (say `admin`), which is the evidence that matters. The trail also guarantees at least one row per minute for an attempt against an existing account even when both budgets are spent, so a flood of invented usernames can never erase the first sign that someone is attacking a real one. Those rescued rows are themselves capped at this limit per window server-wide, so the hard ceiling on failed-login rows is 11 × the limit per minute no matter how many accounts exist or who creates them — the rescue cannot be farmed by registering accounts, and it cannot be used to flood the table. The check and the insert run in one transaction, so parallel attempts cannot all pass a stale count. The attempt is still logged as its usual `[AUDIT]` line, one summary line is logged per window with the number of drops, and the running total is reported as `suppressed_auth_events` in `checks.audit` on `GET /api/health`. Only the actions listed above are throttled — every other action, including a successful password `auth.login` and normal `admin.db_backup` `success`, `failure`, and `409` events, is always stored. Because `auth.sso_login_start` is one of them, a spent anonymous-start budget can also drop the row for a **signed-in reviewer** starting an account link; the link itself still works, only its row is missing, which is why the drop count matters when reading the trail. A dropped row changes nothing but the trail: the refusal, its status and its reason are decided by the auth layer, never by whether the row was stored. `0` disables the limit.

   The audit trail also records the events an operator needs to explain a job or an account after the fact, each as its own id: `analysis.rerun` (target `job`, details `provider`, `model`, `trigger`, and `previous_classification` when the job already had a classified failure), `auth.logout`, `comment.delete` (target `comment`, details `job_id`), and `user.tracker_token_set` / `user.tracker_token_delete` (details name the tracker — `jira` or `github` — never the token). Comment edits are not audited because no comment-edit endpoint exists, and there is no session-revocation endpoint to audit: sessions end by logging out, rotating a key, or deleting the account, and each of those is recorded.

11. **Prow settings (CI Sources tab, Prow sub-tab).**

   | Variable | Default | Type | Secret | Restart | After login |
   | --- | --- | --- | --- | --- | --- |
   | `PROW_URL` | empty | string | no | no | yes |
   | `GCS_BUCKET` | empty | string | no | no | yes |

   Both are validated on load rather than transformed. `PROW_URL` must start with `https://`, must contain a hostname, and must not embed credentials (`prow_validation.normalize_prow_url`) — surrounding whitespace is trimmed, but a trailing slash is left in place, so `https://prow.example.com/` and `https://prow.example.com` are both accepted and stay as written. `GCS_BUCKET` must match `[a-z0-9][a-z0-9._-]*` after trimming (`normalize_gcs_bucket`), so a `gs://` prefix is **rejected** rather than stripped; pass the bare bucket name. Both are also request-tunable, so a per-build submission can override the server default.

12. **Repos & workspace and Server categories.**

    **Repos & workspace** tab:

    | Variable | Default | Type | Secret | Restart | After login |
    | --- | --- | --- | --- | --- | --- |
    | `TESTS_REPO_URL` | unset | string | no | no | yes |
    | `TESTS_REPO_TOKEN` | unset | string | yes | no | yes |
    | `ANALYSIS_REPOS` | empty | string | no | no | yes |
    | `MAX_CONCURRENT_REPO_CLONES` | `10` | integer > 0 | no | no | yes |
    | `ANALYSIS_CLONE_DEPTH` | `1` | integer ≥ 1 | no | no | yes |
    | `CHAT_CLONE_DEPTH` | `1` | integer ≥ 1 | no | no | yes |
    | `REPO_CLONE_TIMEOUT_SECONDS` | `900` | integer > 0 | no | no | yes |
    | `MAX_WORKSPACE_GRAPH_MB` | `1024` | integer 16–1048576 | no | no | yes |
    | `GRAFT_BUILD_TIMEOUT_SECONDS` | `120` | integer 30–1800 | no | no | yes |
    | `MAX_CONCURRENT_GRAFT_BUILDS` | `4` | integer 1–16 | no | no | yes |

    **Server** category:

    | Variable | Default | Type | Secret | Restart | After login |
    | --- | --- | --- | --- | --- | --- |
    | `PUBLIC_BASE_URL` | unset | string | no | no | yes |
    | `MAX_CONCURRENT_ANALYSES` | `10` | integer > 0 | no | no | yes |
    | `METADATA_RULES_FILE` | empty | string | no | **yes** | yes (restart) |
    | `TAG_FACETS` | `[]` | JSON array | no | no | yes |
    | `LOG_LEVEL` | empty (`INFO`) | string | no | **yes** | yes (restart) |
    | `LOG_MAX_BYTES` | `0` (derive) | integer ≥ 0 | no | no | yes |
    | `LOG_BACKUP_COUNT` | `0` (derive) | integer ≥ 0 | no | no | yes |
    | `LOG_MIN_FREE_BYTES` | `0` (derive) | integer ≥ 0 | no | no | yes |
    | `ENABLE_AUTO_REVIEW` | `true` | boolean | no | no | yes |
    | `AUTO_PUSH_EXPORTERS` | empty | string | no | no | yes |
    | `ENABLE_SUPPORT_CHAT` | `false` | boolean | no | no | yes |
    | `SUPPORT_CHAT_PROVIDER` | empty | string | no | no | yes |
    | `SUPPORT_CHAT_MODEL` | empty | string | no | no | yes |
    | `SUPPORT_CHAT_ALLOW_WRITES` | `false` | boolean | no | no | yes |

   `MAX_WORKSPACE_GRAPH_MB` is the **only** size limit on the code-graph indexes and lives on the **Repos & workspace** tab. It caps the total bytes of all graphs in one analysis workspace; a graph that would push the workspace over the budget is dropped and retried after a backoff, so the workspace never ends above the limit. The budget covers the graphs **and** the source snapshots they are built from: `kubev2v/forklift` alone indexes 27,257 files in ~28s and occupies ~608 MB (a 557 MB source snapshot plus a 48 MB graph), which is why the default is 1 GB. The former per-repository (40 MB) and per-snapshot (2,000 files / 20 MB) caps were removed deliberately: they silently excluded the largest and most relevant clones — `kubev2v/forklift` alone is 27,257 tracked files occupying ~608 MB of workspace. Raise this value for very large repositories. Run the analysis from the container and the indexer (`trail`) ships with it; a host install must provide it itself.

   `GRAFT_BUILD_TIMEOUT_SECONDS` (default `120`, range `30`–`1800`) is the per-repository wall-clock timeout for building a code graph (`trail build`). The per-repository clock starts **after** the repository acquires a process-wide build slot, so on analysis builds (which have no overall deadline) time spent queued behind other jobs never eats into a repository's own build timeout; interactive chat indexing still enforces its overall 180-second preparation deadline across slot wait and build time. Raising this setting at runtime immediately lifts the 24-hour unchanged-HEAD backoff for repositories that previously timed out at a lower timeout. The workspace-cleanup reaper scales its lock wait dynamically with `min(2 * graft_build_timeout_seconds, 600)` so raising the build timeout never stalls cleanup indefinitely.

   `MAX_CONCURRENT_GRAFT_BUILDS` (default `4`, range `1`–`16`) bounds how many `trail build` processes run at once **across the whole server** (shared by all concurrent analyses and chats, with priority-FIFO admission so bounded chat builds are not starved behind an analysis backlog). Applies live at runtime — raising it wakes queued builds promptly (including additional repositories in already-running jobs) without a restart. Both `GRAFT_BUILD_TIMEOUT_SECONDS` and `MAX_CONCURRENT_GRAFT_BUILDS` are server-only settings under **Repos & workspace**.

   **Chat sessions have a second, independent reason a graph can be skipped: a time limit.** Indexing a chat workspace is bounded (about three minutes), and repositories the clock did not reach get the same backoff marker — so raising `MAX_WORKSPACE_GRAPH_MB` cannot prevent it. The chat still starts: the model keeps `read`, `ls`, `find` and `grep` and simply has no code-graph tools for those repositories. This applies to chat only; an analysis workspace is indexed with no deadline.

    `ANALYSIS_REPOS` (`analysis_repos`, deprecated alias `ADDITIONAL_REPOS` / `additional_repos`) configures extra repositories cloned beside the test repository during analysis and chat so the AI can read the code under test. It accepts comma-separated `name:url` entries (with optional `:ref` and `@token` suffixes per entry) or a JSON list of `{name, url, ref}` objects; repository names must be unique. When `ANALYSIS_REPOS` is unset, `ADDITIONAL_REPOS` is still read as a deprecated fallback (canonical `ANALYSIS_REPOS` always wins).

    `FIX_TARGET_REPOS` and `FIX_TARGET_INCLUDE_ANALYSIS_REPOS` are not part of this tab — they live under **AI & Workflows → LLM-Assisted Fix** (see category 4).

    `PUBLIC_BASE_URL` is the only origin RootCoz builds absolute links from; request `Host` and `X-Forwarded-*` headers are never trusted, which blocks host-header injection in result and tracker links. `PUBLIC_BASE_URL` must use `http://` or `https://` with a hostname and no userinfo, query string, or fragment, and any configured deployment path prefix is preserved. Setting `PUBLIC_BASE_URL` is required whenever attaching files to any GitHub, Jira, direct-chat, or feedback issue because RootCoz publishes absolute `/api/issue-attachments/{attachment_id}` links in the issue body, including pre-published fallback links on Jira. Without `PUBLIC_BASE_URL`, file-bearing creates fail with `400` before any tracker write and `GET /api/capabilities` reports `reason: "public_base_url_required"`, while text-only issue creation remains available. Hosted attachment links require RootCoz authentication with no anonymous exception or signed bearer URL: run-scoped attachments allow `viewer` and above while the job exists and expire when the job is deleted or pruned by retention, whereas run-less feedback and unbound chat attachments allow only the active immutable uploader account or an `admin` and expire when that account is deleted. Native copies uploaded to Jira follow Jira's own permissions and retention.

    `MAX_CONCURRENT_REPO_CLONES` is the clone width for **both** paths — analysis and chat clone through the same fan-out and compete for the same process-wide slots. It is the only clone limit: `max_concurrent_ai_calls` describes LLM call width and has no bearing on cloning, so raising the clone ceiling raises the observed concurrency (and lowering it lowers it) with no other setting to cap it. Extra clone slots are consumed by the prompt's resource section, `copy_rootcoz_pi_resources` and graph indexing before the first AI call, not wasted.

    `ANALYSIS_CLONE_DEPTH` is the number of commits cloned per repository when an analysis or re-analysis workspace is prepared, for the tests repository and every additional repository alike. **1 is the default on purpose:** analysis tools read the working tree and code graph (`read`, `ls`, `find`, `grep`, `graft_*`) and never git history, so deeper clones transfer unnecessary commits on every run. Raise it only if custom `.rootcoz/` tooling genuinely requires local git history (`git show` / `git log -p` keep working offline after credentials are scrubbed, because bounded shallow clones retain blobs for the requested depth, while full-history commit-SHA fallback clones use `--filter=blob:none --no-checkout` with automatic fallback when a remote rejects partial-clone filtering). Manage it live via Server Settings (`Repos & workspace`) or `rootcoz admin settings set analysis_clone_depth 1`, with `rootcoz admin settings history --key analysis_clone_depth` for its audit trail.

    `CHAT_CLONE_DEPTH` is the number of commits cloned per repository when a chat workspace is prepared, for the tests repository and every additional repository alike. **1 is the default on purpose:** the chat AI reads the working tree — `read`, `ls`, `find`, `grep`, the code graph — and never git history, so extra commits are transferred and stored once per repository and paid again on every re-clone, while nothing reads them. Raise it only if a chat session genuinely needs `git log` or `git show` from the agent's shell; a value of 50 on a 17-repository job is tens of times the clone cost for history nothing opens. The CLI takes the same value: `rootcoz admin settings set chat_clone_depth 1`, with `rootcoz admin settings history --key chat_clone_depth` for the audit trail of who changed it.

    `METADATA_RULES_FILE` points at a YAML or JSON file of name-based metadata rules. Rules load once and cache for the process lifetime, so edits need a restart. A broken rules file logs a warning and yields no rules rather than failing the server.

    `TAG_FACETS` defines admin-configured filter facets over existing job metadata tags (JSON array of `{id, name, options: [{label, tags}]}`). Applies at runtime without restart. Startup tolerates an env default on an empty database without failing; saves via the API or CLI validate limits and verify every referenced tag exists in `job_metadata_labels`.

    `REPO_CLONE_TIMEOUT_SECONDS` is the wall-clock ceiling, in seconds, for **one** repository clone — the whole ladder (a by-id fetch or a full clone, the SSL retry, the checkout) shares it, so it cannot multiply into an hour per repository. When the deadline passes the clone is killed and fails with the reason `Clone timed out`, and the job continues without that repository. 900 s is deliberately generous: the issue that introduced this setting measured a single branch fetch taking over 300 s on a large repository, so a hard-coded ceiling would sit within a factor of two of real traffic and give an operator a failure they could not raise.

    `LOG_MAX_BYTES`, `LOG_BACKUP_COUNT` and `LOG_MIN_FREE_BYTES` bound the application log file — see [Bounding the application log file](deploy-rootcoz.html#bounding-the-application-log-file). All three default to `0`, which means "derive it from the filesystem holding the data directory", and all three apply at runtime: saving one rebuilds the file handler without a restart. An explicit value is used as given — the `100 MiB x 21` cap applies to the derived default, not to a value you chose.

    `AUTO_PUSH_EXPORTERS` takes a comma-separated exporter list such as `reportportal`, and only applies when `ENABLE_AUTO_REVIEW` is also on. It runs once every failure in the job has been auto-reviewed by `rootcoz-ai` — a failure a human reviewed stops the automatic push, so a push is never attributed to the AI for human work — and it pushes one analysis per scope: the job's own failures plus each child job that has failures, so a pipeline whose failures live only in child jobs still publishes them instead of sending an empty list. `greenwave` is supported opt-in: it auto-pushes only for jobs carrying valid `waiver` metadata when `ENABLE_GREENWAVE=true` and the selected auth mode is not `sso`, at most once per job; jobs without `waiver` metadata, a disabled Greenwave, or `sso` mode skip it cleanly and leave an audit row naming the reason.

   The four Support Chat variables configure the admin-only assistant described in [Managing Users and Server Settings](manage-users-and-server-settings.html). `ENABLE_SUPPORT_CHAT` is opt-in and defaults to `false`, and turning it on does not finish the setup: `SUPPORT_CHAT_PROVIDER` and `SUPPORT_CHAT_MODEL` must be selected explicitly, with no fallback to `AI_PROVIDER` / `AI_MODEL` — a missing pair is refused with `400` naming Server Settings → Server → Support Chat. The three dependent rows are shown only while `ENABLE_SUPPORT_CHAT` is on; hiding them never clears a stored value. `SUPPORT_CHAT_ALLOW_WRITES` (default `false`) keeps the chat in Read-Only mode; `true` lets it propose setting changes that an admin applies through an explicit Apply / Cancel card, never through a direct write. All four apply at runtime without a restart.
   
   `ENABLE_FREE_MODELS` lets every user run the admin-declared free provider+model pairs (Server Settings → AI & Workflows → Server providers → *Server AI providers* card) on server credentials; the free-providers grant is not needed for admins or users who already have `can_use_server_providers`.

   `AMBIENT_AUTH_PROVIDERS` lists provider IDs that authenticate via ambient credentials (ADC, OAuth, CLI login) and never consume a per-session user API key. They are excluded from the user credential flow even when the sidecar reports them as key-capable — without this, users can store a key the provider ignores (and any garbage key passes verification, because the provider authenticates via ADC regardless). Their models remain available with server credentials. Set it to an empty string to trust the sidecar's capability reporting entirely.

13. **Web Push category.**

    | Variable | Default | Type | Secret | Restart | After login |
    | --- | --- | --- | --- | --- | --- |
    | `VAPID_PUBLIC_KEY` | empty | string | no | **yes** | yes (restart) |
    | `VAPID_PRIVATE_KEY` | empty | string | yes | **yes** | yes |
    | `VAPID_CLAIM_EMAIL` | empty | string | no | **yes** | yes (restart) |

    Leave both keys empty to auto-generate a pair on first use. Setting only one of them logs a partial-configuration warning but does **not** disable Web Push: the missing key is auto-generated and persisted, and the pair in effect may therefore not match what you set. Because notification signing resolves keys through `get_vapid_config()`, which reads environment variables or the generated key file and never the database, a `VAPID_PRIVATE_KEY` saved through Server Settings is not used for signing. Set the keys in the environment to take effect. Note also that changing the public key or claim email invalidates subscriptions already registered with browsers — they are restart-required and best managed at deployment time.

14. **Notifications category** (added with #347).

    | Variable | Default | Type | Secret | Restart | After login |
    | --- | --- | --- | --- | --- | --- |
    | `SMTP_HOST` | empty | string | no | no | yes |
    | `SMTP_PORT` | `587` | integer > 0 | no | no | yes |
    | `SMTP_USER` | empty | string | no | no | yes |
    | `SMTP_PASSWORD` | unset | string | yes | no | yes |
    | `SMTP_FROM` | empty | string | no | no | yes |
    | `ALERT_EMAIL_TO` | empty | string | no | no | yes |
    | `SLACK_WEBHOOK_URL` | unset | string | yes | no | yes |
    | `ENABLE_HEALTH_MONITOR` | `false` | boolean | no | no | yes |
    | `HEALTH_MONITOR_INTERVAL_SECONDS` | `60` | integer 5-3600 | no | no | yes |
    | `HEALTH_ALERT_UNHEALTHY_SECONDS` | `300` | integer 1-604800 | no | no | yes |
    | `HEALTH_ALERT_ERROR_RATE_PERCENT` | `10` | integer 1-100 | no | no | yes |
    | `HEALTH_ALERT_ERROR_RATE_SECONDS` | `600` | integer 1-604800 | no | no | yes |
    | `HEALTH_ALERT_STUCK_ANALYSIS_SECONDS` | `7200` | integer 1-604800 | no | no | yes |

    Email alerts need `SMTP_HOST` + `ALERT_EMAIL_TO` (from address defaults to `SMTP_USER`, then `rootcoz@<host>`); Slack alerts need `SLACK_WEBHOOK_URL`. The env var stays the deployment default — a saved setting overrides it.

    A webhook saved here drives only the in-process alert path. It has **no effect on the chart's health-alert CronJob** (`alerts.enabled`): that job runs outside the application and reads the release Secret under `alerts.slackSecretKey`, so configure the two separately or the CronJob will print its messages into the job log instead of posting them. The same webhook is what lets the in-process health monitor below notify anyone, so a deployment that saves it here and enables the monitor should leave `alerts.enabled` at `false` — see **Built-in health monitor** below.

    **Built-in health monitor.** `ENABLE_HEALTH_MONITOR` opts into an in-process loop that watches three conditions and notifies the channels above **only when a condition starts or stops being true** (`ok → firing`, `firing → ok`). Nothing else is required: no Prometheus, no Alertmanager, no Kubernetes CronJob.

    | Condition | What it reads | Default threshold and duration |
    | --- | --- | --- |
    | Health down | the same probes `/api/health` runs; fires only on `unhealthy` | unhealthy for `HEALTH_ALERT_UNHEALTHY_SECONDS` (5 min) |
    | Error rate | the 5xx share of the same 300 s rolling window `rootcoz_error_rate` counts | above `HEALTH_ALERT_ERROR_RATE_PERCENT` (10 %) for `HEALTH_ALERT_ERROR_RATE_SECONDS` (10 min) |
    | Analysis stuck | the oldest `running` analysis, from its analysis start | running longer than `HEALTH_ALERT_STUCK_ANALYSIS_SECONDS` (2 h) |

    A `degraded` server never fires Health down: only `unhealthy` counts, exactly what `rootcoz_health_up` reports. Error rate counts **server errors (5xx)**, not the all-class rate behind `rootcoz_error_rate`, so an unauthenticated client cannot pace the notification channel with 404s. [The chart health-alert CronJob](deploy-rootcoz.html) uses the same definition — it counts 5xx only and names 4xx only as a high-threshold storm — but, unlike this monitor, its 5xx check has **no request floor**, because it samples once per schedule instead of holding a condition out of consecutive readings. Analysis stuck measures a **running** analysis from its analysis start; a `waiting` job is waiting on its Jenkins build (which can legitimately take hours) and is never "stuck".

    Health down and Error rate must **hold** for their duration, and Error rate needs at least 10 requests in the same 5-minute window as well as the 5xx share — a quiet deployment therefore never fires on a lone 5xx, and the health condition is the total-failure signal. 1-9 requests above the threshold and an **empty** window are both *unjudgeable*: they do not fire, do not clear, and do not accrue hold time, so the duration counts consecutive judged readings only. Because the share lives in a 300 s rolling window, the default 600 s hold needs requests arriving to stay held, and the condition clears only once traffic returns with a share at or below the threshold. Analysis stuck has no separate duration: the analysis age *is* the duration.

    `HEALTH_MONITOR_INTERVAL_SECONDS` is the sampling cadence (its floor of 5 s is deliberate — each tick runs the same dependency probes `/api/health` runs). Enabling or disabling applies within about 5 seconds without a restart; a changed interval applies after the next sampling deadline. State is in memory: a restart re-arms every duration, so a condition that is still true alerts again after its full duration, and a disable/enable toggle never announces a recovery for an alert it dropped.

    A row claimed *before* the analysis-window fix below can still carry its pre-fix ingest start stamp, so such an analysis may alert once when the monitor is first enabled and clears when it ends. There is no backfill: a stale stamp is indistinguishable from a genuinely long run.

    Which mechanism is authoritative: the in-app monitor, for the three conditions it owns, wherever it is enabled; the chart's CronJob is the alternative for deployments that will not enable it, and the two cannot see each other, so choose one. The instantaneous in-process 5xx trigger (`> 50 %` 5xx in the window) is not part of that choice — it keeps firing in both configurations, because a 50 % instant burst is a different signal from a 10 % share held for ten minutes.

15. **Sidecar category** (added with #347 — restart required).

    The pi-sidecar starts **once** at container boot and reads these from its process environment. A value saved here is persisted to `/data/pi-sidecar/env`, which the container entrypoint sources before starting the sidecar — the same bridge `RECORD_TRANSCRIPTS` uses. Having no database override lets the deployment environment govern, and `Reset` (or `DELETE /api/admin/settings/{key}`) removes the override and falls back to it. Saving `""` is a different thing: on the string fields above it stores an explicit blank override that beats the deployment environment (that is how you clear, say, `PI_SIDECAR_LOG_LEVEL`), while the integer fields (`PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS`, `PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB`, `SIDECAR_PORT`) and `sidecar_host`/`sidecar_port` reject an empty save with `400`. On both retention budgets `0` disables that budget.

    | Variable | Default | Type | Secret | Restart | After login |
    | --- | --- | --- | --- | --- | --- |
    | `SIDECAR_HOST` | empty | string | no | **yes** | yes (restart) |
    | `SIDECAR_PORT` | empty | string | no | **yes** | yes (restart) |
    | `SIDECAR_URL` | empty | string | no | **yes** | yes (restart) |
    | `PI_SIDECAR_LOG_LEVEL` | empty | string | no | **yes** | yes (restart) |
    | `NODE_BINARY` | empty | string | no | **yes** | yes (restart) |
    | `PI_SIDECAR_TRANSCRIPTS_DIR` | empty | string | no | **yes** | yes (restart) |
    | `PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS` | `0` | integer 0–999999 | no | **yes** | yes (restart) |
    | `PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB` | `0` | integer 0–999999999 | no | **yes** | yes (restart) |

    `SIDECAR_HOST` accepts only values the container's loopback health probe can still reach: loopback addresses, `0.0.0.0`/`::` (wildcard binds that also answer on `127.0.0.1`), or empty. A specific non-loopback address is rejected with a `400` on save — the entrypoint probes `http://127.0.0.1:$SIDECAR_PORT` before every boot and aborts when it fails, so such a value would brick every restart. `0.0.0.0` is accepted with a trust warning: the sidecar will listen on an external interface, the same trust class as `TRUST_PROXY_HEADERS` — only do it on a network you control. `SIDECAR_PORT` must be an integer between 1 and 65535. When `SIDECAR_PORT` is overridden and `SIDECAR_URL` is not set, rootcoz derives `SIDECAR_URL=http://127.0.0.1:<port>` so the Python client follows the listener; an explicit `SIDECAR_URL` always wins. Because the derived value is exported into the process environment, `SIDECAR_URL` shows as env-sourced in Server Settings, but the persist path rejects it — persisting the derived URL would pin it and silently beat the port derivation after a later `sidecar_port` change. Persist `sidecar_port` instead. The two transcript retention budgets have no runtime toggle in the sidecar — unlike `RECORD_TRANSCRIPTS` — so a saved budget applies at the next restart; see [Transcript retention](#transcript-retention).

16. **Storage category** (added with #455).

    Retention for **stored analysis results**. Both limits default to `0`, which keeps every analysis forever, so an upgrade changes no behaviour. This is operator policy, never a default.

    | Variable | Default | Type | Secret | Restart | After login |
    | --- | --- | --- | --- | --- | --- |
    | `RESULTS_RETENTION_DAYS` | `0` | integer 0–36500 | no | no | yes |
    | `RESULTS_MAX_ROWS` | `0` | integer 0–9223372036854775807 | no | no | yes |

    The unit of retention is the whole analysis (job): the result payload, its test entries, its failure history and reviews, its classifications, its comments, its job chat, its token-usage rows and its tracker links. `RESULTS_RETENTION_DAYS` deletes analysed jobs older than that many days; `RESULTS_MAX_ROWS` keeps at most that many analysed jobs, oldest first. Both `0` disables the pass entirely.

    The two limits are **OR-ed, not a floor**: a job older than `RESULTS_RETENTION_DAYS` is deleted even when it is among the newest `RESULTS_MAX_ROWS`. Ingest-only jobs (`analysis_state: submitted`), jobs still being analysed, and jobs with a chat turn or single-failure re-analysis in flight are never pruned. The pass runs in the background at most once a day, at startup and then on the hourly wake; a failed, truncated or cleanup-incomplete pass keeps the slot open so the next hourly wake retries, and every pass that selected a candidate writes one audit row (`storage.results_retention`) naming every deleted job id. Preview before saving anything with `rootcoz admin retention preview` or `GET /api/admin/results-retention` — a read-only dry run that deletes nothing. The full contract, the retained data and the four consequences are in [Managing Users and Server Settings](manage-users-and-server-settings.html), step 14.

19. ### Scheduled DB backups

    Built-in, runtime-editable SQLite backup scheduler with pluggable destination plugins (shipping `local` for PVCs, NFS mounts, Docker volumes, or host bind mounts).

    | Variable | Default | Type | Secret | Restart | After login |
    | --- | --- | --- | --- | --- | --- |
    | `DB_BACKUP_SCHEDULE_ENABLED` | `false` | boolean | no | no | yes |
    | `DB_BACKUP_DESTINATION` | `local` | string | no | no | yes |
    | `DB_BACKUP_DIR` | empty | string (absolute path) | no | no | yes |
    | `DB_BACKUP_SCHEDULE_MODE` | `daily` | `minutes` \| `hourly` \| `daily` \| `weekly` | no | no | yes |
    | `DB_BACKUP_INTERVAL_MINUTES` | `30` | integer 1–59 | no | no | yes |
    | `DB_BACKUP_INTERVAL_HOURS` | `6` | integer 1–168 | no | no | yes |
    | `DB_BACKUP_INTERVAL_DAYS` | `1` | integer 1–30 | no | no | yes |
    | `DB_BACKUP_SCHEDULE_WEEKDAY` | `sun` | `mon`..`sun` | no | no | yes |
    | `DB_BACKUP_SCHEDULE_TIME` | `02:00` | string `HH:MM` UTC | no | no | yes |
    | `DB_BACKUP_RETENTION_COUNT` | `7` | integer 1–365 | no | no | yes |
    | `DB_BACKUP_IO_TIMEOUT_SECONDS` | `60` | integer 5–3600 | no | no | yes |

### Environment variable audit (#347)

Every environment variable rootcoz or the sidecar consumes, in exactly one row. "Setting key" is the Server Settings field (empty field name in the UI clears the override and falls back to the env value). "Runtime" means a saved change applies without a restart; "restart" means it applies at the next boot (sidecar rows apply through the `/data/pi-sidecar/env` bridge).

| Env var | Setting key | Category | Runtime / Restart |
| --- | --- | --- | --- |
| `JENKINS_URL` | `jenkins_url` | CI Sources | runtime |
| `JENKINS_USER` | `jenkins_user` | CI Sources | runtime (sensitive) |
| `JENKINS_PASSWORD` | `jenkins_password` | CI Sources | runtime (sensitive) |
| `JENKINS_SSL_VERIFY` | `jenkins_ssl_verify` | CI Sources | runtime |
| `JENKINS_TIMEOUT` | `jenkins_timeout` | CI Sources | runtime |
| `JENKINS_ARTIFACTS_MAX_SIZE_MB` | `jenkins_artifacts_max_size_mb` | CI Sources | runtime |
| `GET_JOB_ARTIFACTS` | `get_job_artifacts` | AI & Workflows | runtime |
| `AI_PROVIDER` | `ai_provider` | AI & Workflows | runtime |
| `AI_MODEL` | `ai_model` | AI & Workflows | runtime |
| `AI_THINKING_LEVEL` | `ai_thinking_level` | AI & Workflows | runtime |
| `AI_CALL_TIMEOUT` | `ai_call_timeout` | AI & Workflows | runtime |
| `MAX_CONCURRENT_AI_CALLS` | `max_concurrent_ai_calls` | AI & Workflows | runtime |
| `PEER_AI_CONFIGS` | `peer_ai_configs` | AI & Workflows | runtime |
| `PEER_ANALYSIS_MAX_ROUNDS` | `peer_analysis_max_rounds` | AI & Workflows | runtime |
| `RECORD_TRANSCRIPTS` | `record_transcripts` | AI & Workflows | runtime (sidecar live toggle) |
| `ENABLE_FREE_MODELS` | `enable_free_models` | AI & Workflows | runtime |
| `FREE_MODELS_MAX_THINKING_LEVEL` | `free_models_max_thinking_level` | AI & Workflows | runtime |
| `AMBIENT_AUTH_PROVIDERS` | `ambient_auth_providers` | AI & Workflows | runtime |
| `ACTIVE_SERVER_PROVIDERS` | `active_server_providers` | AI & Workflows | runtime |
| `ENABLE_LLM_ASSISTED_FIX` | `enable_llm_assisted_fix` | AI & Workflows | runtime |
| `FIX_TARGET_REPOS` | `fix_target_repos` | AI & Workflows | runtime |
| `FIX_TARGET_INCLUDE_ANALYSIS_REPOS` | `fix_target_include_analysis_repos` | AI & Workflows | runtime |
| `JIRA_EMAIL` | `jira_email` | Jira | runtime (sensitive) |
| `JIRA_API_TOKEN` | `jira_api_token` | Jira | runtime (sensitive) |
| `JIRA_CLOUD_URL` | `jira_cloud_url` | Jira | runtime |
| `JIRA_CLOUD_SSL_VERIFY` | `jira_cloud_ssl_verify` | Jira | runtime |
| `JIRA_PAT` | `jira_pat` | Jira | runtime (sensitive) |
| `JIRA_SERVER_URL` | `jira_server_url` | Jira | runtime |
| `JIRA_SERVER_SSL_VERIFY` | `jira_server_ssl_verify` | Jira | runtime |
| `JIRA_OAUTH_CLIENT_SECRET` | `jira_oauth_client_secret` | Jira | runtime (sensitive) |
| `ATLASSIAN_OAUTH_CLOUD_ID` | `atlassian_oauth_cloud_id` | Jira | runtime |
| `ATLASSIAN_OAUTH_CLIENT_ID` | `atlassian_oauth_client_id` | Jira | runtime |
| `JIRA_ATST_TOKEN` | `jira_atst_token` | Jira | runtime (sensitive) |
| `JIRA_OAUTH_SSL_VERIFY` | `jira_oauth_ssl_verify` | Jira | runtime |
| `JIRA_SITE_URL` | `jira_site_url` | Jira | runtime |
| `JIRA_PROJECT_KEY` | `jira_project_key` | Jira | runtime |
| `JIRA_MAX_RESULTS` | `jira_max_results` | Jira | runtime |
| `ENABLE_JIRA` | `enable_jira` | Jira | runtime |
| `ENABLE_JIRA_ISSUES` | `enable_jira_issues` | Jira | runtime |
| `GITHUB_TOKEN` | `github_token` | Git providers | runtime (sensitive) |
| `FEEDBACK_REPO_URL` | `feedback_repo_url` | Git providers | runtime |
| `ENABLE_GITHUB_ISSUES` | `enable_github_issues` | Git providers | runtime |
| `GITLAB_URL` | `gitlab_url` | Git providers | runtime |
| `GITLAB_TOKEN` | `gitlab_token` | Git providers | runtime (sensitive) |
| `GITLAB_SSL_VERIFY` | `gitlab_ssl_verify` | Git providers | runtime |
| `ENABLE_GITLAB_ISSUES` | `enable_gitlab_issues` | Git providers | runtime |
| `TESTS_REPO_URL` | `tests_repo_url` | Repos & workspace | runtime |
| `TESTS_REPO_TOKEN` | `tests_repo_token` | Repos & workspace | runtime (sensitive) |
| `ENABLE_REPORTPORTAL` | `enable_reportportal` | Report Portal | runtime |
| `REPORTPORTAL_URL` | `reportportal_url` | Report Portal | runtime |
| `REPORTPORTAL_API_TOKEN` | `reportportal_api_token` | Report Portal | runtime (sensitive) |
| `REPORTPORTAL_PROJECT` | `reportportal_project` | Report Portal | runtime |
| `REPORTPORTAL_VERIFY_SSL` | `reportportal_verify_ssl` | Report Portal | runtime |
| `RP_PUSH_CLASSIFICATIONS` | `rp_push_classifications` | Report Portal | runtime |
| `RP_PUSH_ROOTCOZ_URL` | `rp_push_rootcoz_url` | Report Portal | runtime |
| `RP_PUSH_TRACKER_LINKS` | `rp_push_tracker_links` | Report Portal | runtime |
| `RP_ALLOW_UNREVIEWED_PUSH` | `rp_allow_unreviewed_push` | Report Portal | runtime |
| `ENABLE_DATADOG` | `enable_datadog` | Datadog | runtime |
| `DATADOG_API_KEY` | `datadog_api_key` | Datadog | runtime (sensitive) |
| `DATADOG_APP_KEY` | `datadog_app_key` | Datadog | runtime (sensitive) |
| `DATADOG_SITE` | `datadog_site` | Datadog | runtime |
| `DATADOG_SERVICE` | `datadog_service` | Datadog | runtime |
| `DATADOG_ENV` | `datadog_env` | Datadog | runtime |
| `DD_PUSH_CLASSIFICATIONS` | `dd_push_classifications` | Datadog | runtime |
| `DD_PUSH_ROOTCOZ_URL` | `dd_push_rootcoz_url` | Datadog | runtime |
| `DD_PUSH_TRACKER_LINKS` | `dd_push_tracker_links` | Datadog | runtime |
| `DD_ALLOW_UNREVIEWED_PUSH` | `dd_allow_unreviewed_push` | Datadog | runtime |
| `ENABLE_GREENWAVE` | `enable_greenwave` | Greenwave | runtime |
| `GREENWAVE_URL` | `greenwave_url` | Greenwave | runtime |
| `GREENWAVE_API_TOKEN` | `greenwave_api_token` | Greenwave | runtime (sensitive) |
| `GREENWAVE_OIDC_TOKEN_URL` | `greenwave_oidc_token_url` | Greenwave | runtime |
| `GREENWAVE_OIDC_CLIENT_ID` | `greenwave_oidc_client_id` | Greenwave | runtime |
| `GREENWAVE_OIDC_CLIENT_SECRET` | `greenwave_oidc_client_secret` | Greenwave | runtime (sensitive) |
| `GREENWAVE_KEYTAB_PATH` | `greenwave_keytab_path` | Greenwave | runtime |
| `GREENWAVE_KEYTAB_PRINCIPAL` | `greenwave_keytab_principal` | Greenwave | runtime |
| `GREENWAVE_KRB5_REALM` | `greenwave_krb5_realm` | Greenwave | runtime |
| `GREENWAVE_KRB5_SERVICE` | `greenwave_krb5_service` | Greenwave | runtime |
| `GREENWAVE_CLIENT_CERT` | `greenwave_client_cert` | Greenwave | runtime |
| `GREENWAVE_CLIENT_KEY` | `greenwave_client_key` | Greenwave | runtime |
| `GREENWAVE_BASIC_USER` | `greenwave_basic_user` | Greenwave | runtime |
| `GREENWAVE_BASIC_PASSWORD` | `greenwave_basic_password` | Greenwave | runtime (sensitive) |
| `GREENWAVE_SSO_AUDIENCE` | `greenwave_sso_audience` | Greenwave | runtime |
| `GREENWAVE_VERIFY_SSL` | `greenwave_verify_ssl` | Greenwave | runtime |
| `GREENWAVE_CA_BUNDLE` | `greenwave_ca_bundle` | Greenwave | runtime |
| `GREENWAVE_DEFAULT_WAIVER_COMMENT` | `greenwave_default_waiver_comment` | Greenwave | runtime |
| `ADMIN_KEY` | `admin_key` | Auth & Security | env-only (read-only display) |
| `SECURE_COOKIES` | `secure_cookies` | Auth & Security | restart |
| `TRUST_PROXY_HEADERS` | `trust_proxy_headers` | Auth & Security | restart |
| `SSO_ALLOWED_DOMAINS` | `sso_allowed_domains` | Auth & Security | runtime |
| `SSO_GOOGLE_CLIENT_ID` | `sso_google_client_id` | Auth & Security | runtime |
| `SSO_GOOGLE_CLIENT_SECRET` | `sso_google_client_secret` | Auth & Security | runtime |
| `SSO_GITHUB_CLIENT_ID` | `sso_github_client_id` | Auth & Security | runtime |
| `SSO_GITHUB_CLIENT_SECRET` | `sso_github_client_secret` | Auth & Security | runtime |
| `SSO_OPENSHIFT_CLIENT_ID` | `sso_openshift_client_id` | Auth & Security | runtime |
| `SSO_OPENSHIFT_CLIENT_SECRET` | `sso_openshift_client_secret` | Auth & Security | runtime |
| `SSO_OPENSHIFT_ISSUER` | `sso_openshift_issuer` | Auth & Security | runtime |
| `SSO_OPENSHIFT_API_URL` | `sso_openshift_api_url` | Auth & Security | runtime |
| `SSO_REDHAT_CLIENT_ID` | `sso_redhat_client_id` | Auth & Security | runtime |
| `SSO_REDHAT_CLIENT_SECRET` | `sso_redhat_client_secret` | Auth & Security | runtime |
| `SSO_REDHAT_ISSUER` | `sso_redhat_issuer` | Auth & Security | runtime |
| `SSO_STATE_TTL_SECONDS` | `sso_state_ttl_seconds` | Auth & Security | runtime |
| `SSO_DEVICE_CODE_TTL_SECONDS` | `sso_device_code_ttl_seconds` | Auth & Security | runtime |
| `SSO_DEVICE_POLL_INTERVAL_SECONDS` | `sso_device_poll_interval_seconds` | Auth & Security | runtime |
| `REQUIRE_APPROVAL` | `require_approval` | Auth & Security | runtime |
| `ADMIN_WAIT_APPROVE_MSG` | `admin_wait_approve_msg` | Auth & Security | runtime |
| `ALLOWED_USERS` | `allowed_users` | Auth & Security | runtime |
| `DEFAULT_USER_ROLE` | `default_user_role` | Auth & Security | restart |
| `SESSION_TTL_HOURS` | `session_ttl_hours` | Auth & Security | runtime |
| `AUDIT_RETENTION_DAYS` | `audit_retention_days` | Auth & Security | runtime |
| `AUDIT_MAX_ROWS` | `audit_max_rows` | Auth & Security | runtime |
| `AUDIT_AUTH_FAILURE_MAX_PER_MINUTE` | `audit_auth_failure_max_per_minute` | Auth & Security | runtime |
| `LOGIN_LOCKOUT_ENABLED` | `login_lockout_enabled` | Auth & Security | runtime |
| `LOGIN_LOCKOUT_THRESHOLD` | `login_lockout_threshold` | Auth & Security | runtime |
| `PROW_URL` | `prow_url` | CI Sources | runtime |
| `GCS_BUCKET` | `gcs_bucket` | CI Sources | runtime |
| `PROW_ARTIFACTS_MAX_SIZE_MB` | `prow_artifacts_max_size_mb` | CI Sources | runtime |
| `PROW_ARTIFACT_MAX_FILE_SIZE_MB` | `prow_artifact_max_file_size_mb` | CI Sources | runtime |
| `PROW_ARTIFACTS_MAX_OBJECTS` | `prow_artifacts_max_objects` | CI Sources | runtime |
| `PUBLIC_BASE_URL` | `public_base_url` | Server | runtime |
| `ANALYSIS_REPOS` (deprecated alias: `ADDITIONAL_REPOS`) | `analysis_repos` (alias: `additional_repos`) | Repos & workspace | runtime |
| `MAX_CONCURRENT_REPO_CLONES` | `max_concurrent_repo_clones` | Repos & workspace | runtime |
| `MAX_CONCURRENT_ANALYSES` | `max_concurrent_analyses` | AI & Workflows | runtime |
| `ANALYSIS_CLONE_DEPTH` | `analysis_clone_depth` | Repos & workspace | runtime |
| `CHAT_CLONE_DEPTH` | `chat_clone_depth` | Repos & workspace | runtime |
| `REPO_CLONE_TIMEOUT_SECONDS` | `repo_clone_timeout_seconds` | Repos & workspace | runtime |
| `MAX_WORKSPACE_GRAPH_MB` | `max_workspace_graph_mb` | Repos & workspace | runtime |
| `GRAFT_BUILD_TIMEOUT_SECONDS` | `graft_build_timeout_seconds` | Repos & workspace | runtime |
| `MAX_CONCURRENT_GRAFT_BUILDS` | `max_concurrent_graft_builds` | Repos & workspace | runtime |
| `WAIT_FOR_COMPLETION` | `wait_for_completion` | CI Sources | runtime |
| `POLL_INTERVAL_MINUTES` | `poll_interval_minutes` | CI Sources | runtime |
| `MAX_WAIT_MINUTES` | `max_wait_minutes` | CI Sources | runtime |
| `METADATA_RULES_FILE` | `metadata_rules_file` | Dashboard | restart |
| `TAG_FACETS` | `tag_facets` | AI & Workflows | live |
| `LOG_LEVEL` | `log_level` | Server | restart |
| `LOG_MAX_BYTES` | `log_max_bytes` | Server | runtime |
| `LOG_BACKUP_COUNT` | `log_backup_count` | Server | runtime |
| `LOG_MIN_FREE_BYTES` | `log_min_free_bytes` | Server | runtime |
| `ENABLE_AUTO_REVIEW` | `enable_auto_review` | AI & Workflows | runtime |
| `AUTO_PUSH_EXPORTERS` | `auto_push_exporters` | Server | runtime |
| `ENABLE_SUPPORT_CHAT` | `enable_support_chat` | Server | runtime |
| `SUPPORT_CHAT_PROVIDER` | `support_chat_provider` | Server | runtime |
| `SUPPORT_CHAT_MODEL` | `support_chat_model` | Server | runtime |
| `SUPPORT_CHAT_THINKING_LEVEL` | `support_chat_thinking_level` | Server | runtime |
| `SUPPORT_CHAT_ALLOW_WRITES` | `support_chat_allow_writes` | Server | runtime |
| `VAPID_PUBLIC_KEY` | `vapid_public_key` | Web Push | restart |
| `VAPID_PRIVATE_KEY` | `vapid_private_key` | Web Push | restart (sensitive) |
| `VAPID_CLAIM_EMAIL` | `vapid_claim_email` | Web Push | restart |
| `SMTP_HOST` | `smtp_host` | Notifications | runtime |
| `SMTP_PORT` | `smtp_port` | Notifications | runtime |
| `SMTP_USER` | `smtp_user` | Notifications | runtime |
| `SMTP_PASSWORD` | `smtp_password` | Notifications | runtime (sensitive) |
| `SMTP_FROM` | `smtp_from` | Notifications | runtime |
| `ALERT_EMAIL_TO` | `alert_email_to` | Notifications | runtime |
| `SLACK_WEBHOOK_URL` | `slack_webhook_url` | Notifications | runtime (sensitive) |
| `ENABLE_HEALTH_MONITOR` | `enable_health_monitor` | Notifications | runtime |
| `HEALTH_MONITOR_INTERVAL_SECONDS` | `health_monitor_interval_seconds` | Notifications | runtime |
| `HEALTH_ALERT_UNHEALTHY_SECONDS` | `health_alert_unhealthy_seconds` | Notifications | runtime |
| `HEALTH_ALERT_ERROR_RATE_PERCENT` | `health_alert_error_rate_percent` | Notifications | runtime |
| `HEALTH_ALERT_ERROR_RATE_SECONDS` | `health_alert_error_rate_seconds` | Notifications | runtime |
| `HEALTH_ALERT_STUCK_ANALYSIS_SECONDS` | `health_alert_stuck_analysis_seconds` | Notifications | runtime |
| `SIDECAR_HOST` | `sidecar_host` | Sidecar | restart (env bridge) |
| `SIDECAR_PORT` | `sidecar_port` | Sidecar | restart (env bridge) |
| `SIDECAR_URL` | `sidecar_url` | Sidecar | restart (env bridge; derived from `sidecar_port` when unset — not persistable) |
| `PI_SIDECAR_LOG_LEVEL` | `pi_sidecar_log_level` | Sidecar | restart (env bridge) |
| `NODE_BINARY` | `node_binary` | Sidecar | restart (env bridge) |
| `PI_SIDECAR_TRANSCRIPTS_DIR` | `pi_sidecar_transcripts_dir` | Sidecar | restart (env bridge) |
| `PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS` | `pi_sidecar_transcripts_max_age_days` | Sidecar | restart (env bridge) |
| `PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB` | `pi_sidecar_transcripts_max_size_mb` | Sidecar | restart (env bridge) |
| `RESULTS_RETENTION_DAYS` | `results_retention_days` | Storage | runtime |
| `RESULTS_MAX_ROWS` | `results_max_rows` | Storage | runtime |
| `DB_BACKUP_SCHEDULE_ENABLED` | `db_backup_schedule_enabled` | Data & retention | runtime |
| `DB_BACKUP_DESTINATION` | `db_backup_destination` | Data & retention | runtime |
| `DB_BACKUP_DIR` | `db_backup_dir` | Data & retention | runtime |
| `DB_BACKUP_SCHEDULE_MODE` | `db_backup_schedule_mode` | Data & retention | runtime |
| `DB_BACKUP_INTERVAL_MINUTES` | `db_backup_interval_minutes` | Data & retention | runtime |
| `DB_BACKUP_INTERVAL_HOURS` | `db_backup_interval_hours` | Data & retention | runtime |
| `DB_BACKUP_INTERVAL_DAYS` | `db_backup_interval_days` | Data & retention | runtime |
| `DB_BACKUP_SCHEDULE_WEEKDAY` | `db_backup_schedule_weekday` | Data & retention | runtime |
| `DB_BACKUP_SCHEDULE_TIME` | `db_backup_schedule_time` | Data & retention | runtime |
| `DB_BACKUP_RETENTION_COUNT` | `db_backup_retention_count` | Data & retention | runtime |
| `DB_BACKUP_IO_TIMEOUT_SECONDS` | `db_backup_io_timeout_seconds` | Data & retention | runtime |
| `DB_PATH` | — (no setting) | excluded | env-only |
| `ROOTCOZ_ENCRYPTION_KEY` | — (no setting) | excluded | env-only |
| `PORT` | — (no setting) | excluded | env-only |
| `XDG_CONFIG_HOME` / `XDG_DATA_HOME` | — (no setting) | excluded | env-only |
| `DEV_MODE` / `DEBUG` | — (no setting) | excluded | env-only |
| `GEMINI_API_KEY` | — (no setting) | excluded | env-only (sidecar credential) |
| `ANTHROPIC_API_KEY` | — (no setting) | excluded | env-only (sidecar credential) |
| `CLOUD_ML_REGION` | — (no setting) | excluded | env-only (Vertex) |
| `ANTHROPIC_VERTEX_PROJECT_ID` | — (no setting) | excluded | env-only (Vertex) |
| `GOOGLE_APPLICATION_CREDENTIALS` | — (no setting) | excluded | env-only (Vertex gcloud credential mount) |
| `CLOUDSDK_CONFIG` | — (no setting) | excluded | env-only (Vertex gcloud config mount) |
| `PI_SIDECAR_AGENT_DIR` | — (no setting) | excluded | env-only (sidecar agent dir) |
| `ROOTCOZ_BUILD_COMMIT` | — (no setting) | Build | restart (image build) |
| `ROOTCOZ_BUILD_REF` | — (no setting) | Build | restart (image build) |
| `ROOTCOZ_BUILD_BUILT_AT` | — (no setting) | Build | restart (image build) |

`ADMIN_KEY` also bootstraps the `admin` superuser before any settings exist; keep the env var authoritative for bootstrap. Admin-managed server provider API keys (the `GEMINI_API_KEY` replacement for server-credential sessions) live in the encrypted `server_ai_providers` table, managed under Server Settings → AI & Workflows → Server providers — they are not env vars. Likewise, `greenwave_auth_mode` (and `jira_auth_mode`) is DB-only in Server Settings and has no environment variable.

### Variables that never reach the Server Settings UI

These are read straight from the process environment and have no `Settings` field, so they are bootstrap-only. Set them in `.env`, the Compose file, the Helm chart, or a ConfigMap.

| Variable | Default | Purpose |
| --- | --- | --- |
| `ROOTCOZ_ENCRYPTION_KEY` | auto-generated file key | Fernet key for at-rest encryption and the HMAC secret for API key hashes |
| `XDG_DATA_HOME` | `~/.local/share` | Where the auto-generated `.encryption_key` file lives |
| `XDG_CONFIG_HOME` | user default | Writable config directory the container points at `/tmp/config`; the container's entrypoint creates it at start and exits 1, naming the path and uid/gid, if it cannot |
| `DEV_MODE` / `DEBUG` | unset | Set to `true` to enable uvicorn auto-reload |
| `PORT` | `8000` | Port the ASGI server binds |
| `ANTHROPIC_API_KEY` | unset | Claude credential for the sidecar |
| `GEMINI_API_KEY` | unset | Gemini credential for the sidecar |
| `CLOUD_ML_REGION` | unset | Vertex AI region for `@myk-org/pi-vertex-claude` in the sidecar |
| `ANTHROPIC_VERTEX_PROJECT_ID` | unset | Vertex AI project ID for `@myk-org/pi-vertex-claude` in the sidecar |
| `GOOGLE_APPLICATION_CREDENTIALS` | unset | Path to the Vertex service-account key file (mounted at `/gcloud-credentials/application_default_credentials.json` by the Helm chart) |
| `CLOUDSDK_CONFIG` | unset | gcloud config directory for the Vertex credential mount (`/gcloud-credentials` in the chart) |
| `PI_SIDECAR_AGENT_DIR` | unset | Sidecar agent dir for custom providers and settings (see below) |
| `ROOTCOZ_BUILD_COMMIT`, `ROOTCOZ_BUILD_REF`, `ROOTCOZ_BUILD_BUILT_AT` | empty | Which build this image is — see [Build identity](#build-identity) |
| `ROOTCOZ_DOCS_SITE_DIR` | `/usr/share/rootcoz/docs-site` | Override directory for the built static documentation site served **publicly without authentication** at `/guide/`. If unset or not an existing directory, falls back to `/usr/share/rootcoz/docs-site`; when neither exists (such as local dev from source), `/guide/` and `/guide/index.html` redirect (`302`) to `https://myk-org.github.io/rootcoz/` and other doc subpaths return `404` |

#### Build identity

`ROOTCOZ_BUILD_COMMIT`, `ROOTCOZ_BUILD_REF` and `ROOTCOZ_BUILD_BUILT_AT` are facts about the image, not configuration: they cannot change at runtime, so they are read straight from the process environment and have no Server Setting — the same class as `PUBLIC_BASE_URL`. All three are optional; empty means the builder supplied nothing and every surface degrades to the bare version.

The image exports them from three build args, which are the names the CI contract passes, so they are not a free choice:

| Build arg | Exported as | Holds |
| --- | --- | --- |
| `GIT_COMMIT` | `ROOTCOZ_BUILD_COMMIT` | full commit sha |
| `GIT_REF` | `ROOTCOZ_BUILD_REF` | the tag the image is published under |
| `BUILT_AT` | `ROOTCOZ_BUILD_BUILT_AT` | build timestamp |

They reach the image through whatever builds it:

- **The CI publisher** — `container.build-args` in the webhook-server configuration, with the placeholders it substitutes: `GIT_COMMIT: "{revision}"`, `GIT_REF: "{tag}"`, `BUILT_AT: "{created}"`. `{tag}` is the tag the image is published under (a release tag, `latest` for a main build, `pr-<n>` for a PR build), which is why `latest` is displayed verbatim — it is literally what the deployment pulls, not a synonym for `main`. A `--build-arg` whose name the Dockerfile does not declare is silently dropped, so the names must match the table above.
- **A local `docker build`** — `--build-arg GIT_COMMIT=$(git rev-parse HEAD) --build-arg GIT_REF=latest --build-arg BUILT_AT=$(date -u +%FT%TZ)`. The bundled `docker-compose.yaml` forwards the same three environment variables to its build.
- **An OpenShift `--branch` build** — a BuildConfig has no git metadata in the image, so set them in `spec.strategy.dockerStrategy.env` as `GIT_COMMIT`, `GIT_REF` and `BUILT_AT` (build args, exactly as above). Without them the build carries no identity.

The footer reads `v<version> · <ref>@<commit>` whenever the ref is not the release itself; a ref equal to the version (a release build) and an image with no args both render the bare `v<version>`.

`gemini` resolves to the `google` provider, and `GEMINI_API_KEY` is the credential RootCoz documents and charts for it (`ai.provider=gemini` pairs with `ai.geminiApiKey`). For `claude`, see the resolution rules above: the alias maps to `google-vertex-claude`, so `ANTHROPIC_API_KEY` on its own is not the credential that provider uses — `ANTHROPIC_API_KEY` authenticates the `anthropic` provider, while `claude` / `google-vertex-claude` uses Vertex AI. RootCoz passes the environment through to the sidecar and cannot say which credentials a provider accepts, so confirm the requirement in that provider's own documentation.

RootCoz does not read the Vertex variables itself — `config.py` documents `CLOUD_ML_REGION` and `ANTHROPIC_VERTEX_PROJECT_ID` as variables consumed by `@myk-org/pi-vertex-claude` in the sidecar alongside GCP credentials (`GOOGLE_APPLICATION_CREDENTIALS` or Application Default Credentials), and the server only passes them through the process environment to the sidecar. What this repo guarantees is limited to that pass-through. The Helm chart is the more useful reference, because it treats Vertex as a unit: setting `ai.vertex.enabled` writes `CLOUD_ML_REGION` and `ANTHROPIC_VERTEX_PROJECT_ID`, and separately mounts `ai.vertex.serviceAccountKey` and points `GOOGLE_APPLICATION_CREDENTIALS` at the mounted `application_default_credentials.json`. Install fails outright if `ai.vertex.enabled` is set without `ai.vertex.projectId` or `ai.vertex.serviceAccountKey`, so the chart's own definition of "Vertex enabled" includes a credential file, not just the region and project variables.

Whether the provider ends up registered and usable, and what credentials it actually requires, is decided inside the Pi-sidecar and `@myk-org/pi-vertex-claude`, not here. Confirm credential requirements against your Vertex AI setup and `@myk-org/pi-vertex-claude`. This matters for `AI_PROVIDER=claude` in particular, because that alias resolves to the `google-vertex-claude` provider — so Vertex is the path on which `claude` is expected to resolve at all.

### Transcript retention

Recording is **off by default** — an administrator must enable it (Server Settings → AI & Workflows → Analysis, or `RECORD_TRANSCRIPTS`), and rootcoz never deletes transcript files. Retention is the sidecar's pruning job, controlled by two budgets it reads at container start:

| Setting | Variable | Default | Bounds | Meaning |
| --- | --- | --- | --- | --- |
| `pi_sidecar_transcripts_max_age_days` | `PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS` | `0` (disabled) | `0`–`999999` | Delete transcript files older than this many days |
| `pi_sidecar_transcripts_max_size_mb` | `PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB` | `0` (disabled) | `0`–`999999999` | Keep the transcripts directory under this total size |

Both defaults mean **no pruning**: every recorded session stays until an operator sets a budget or cleans the directory manually. Set them wherever the deployment is configured:

- **Server Settings → `Sidecar`** — saved to the database and written to `/data/pi-sidecar/env`, which the entrypoint sources at the next container start. This is the way to override a value the Compose file or chart already set (`0` disables a budget a deployment env enabled).
- **Docker Compose** — `PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS` / `PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB` in the shell or in `.env`; the bundled `docker-compose.yaml` passes both through when they are set and leaves them unset otherwise.
- **Helm** — `env.sidecarTranscriptsMaxAgeDays` / `env.sidecarTranscriptsMaxSizeMb`; the template renders the env var only when the value is set, so the default pod template stays unchanged on upgrade. While the chart value is empty the env name stays available to `sidecar.agentDir.env` (and to a value an earlier release preserved in the credentials Secret), so an upgrade never silently stops pruning; setting the chart value takes the name over and rejects an `sidecar.agentDir.env` entry for it.

A value that is **not a whole number in range never blocks startup**. Both variables were env-only before they became server settings, and the sidecar parses them with `Number()`, so a deployment may already hold `0.5` or `1500.5`. RootCoz reads such a value as unusable: it logs one warning at boot and treats that budget as `0` (disabled) — an existing deployment env still governs the sidecar until a Server Settings override is saved, and the server always comes up. The write paths (Server Settings, `rootcoz admin settings set`, import) stay strict and refuse a fractional or out-of-range value with `400`.

A budget needs a **restart** in every one of those surfaces: unlike `RECORD_TRANSCRIPTS`, the sidecar exposes no runtime toggle for it, which is why the Server Settings rows carry the `Restart` badge. The pruning itself is best-effort and runs from the sidecar's session activity — at most one scan per minute, only when sessions are created or turns are written — and **active sessions are never pruned**, so a long-running session (or an idle sidecar) can exceed the age or size budget temporarily. Plan disk usage accordingly — a transcript stores the full redacted turn history of its session. `GET /api/admin/server-status` (and `rootcoz admin server-status`) reports the live directory usage: total bytes, the top-level `.jsonl` file count, and the oldest file's age.

### Sidecar custom providers (agent dir)

Pi-sidecar >=4.9.0 reads an **agent dir** at process start: `models.json` registers custom pi providers (listed by `GET /api/ai-models`, usable as `AI_PROVIDER`/`AI_MODEL`), `auth.json` supplies provider credentials, and `settings.json` seeds the sidecar's in-memory settings store. Point the sidecar at a persistent dir with `PI_SIDECAR_AGENT_DIR` (unset means an ephemeral scratch dir, i.e. no custom providers). A `models.json` `apiKey` may reference an environment variable — `"$MYGATEWAY_API_KEY"` resolves against the sidecar process environment, so the variable must be exported on the same container.

Only an entry that carries an `apiKey` authenticates its provider. An entry that merely names a provider without one — typically `modelOverrides` only, e.g. `{"openai": {"modelOverrides": {"gpt-5.6-sol": {"contextWindow": 1050000}}}}` — changes model metadata and nothing else; the provider's key then comes from pi's own environment resolution, `<PROVIDER_ID>_API_KEY` with every non-alphanumeric character folded to `_` (`openai` → `OPENAI_API_KEY`), or `GEMINI_API_KEY` / `GOOGLE_API_KEY` for `google`/`gemini`. That environment credential is also what RootCoz offers as a deployment credential for the provider in Server Settings → AI & Workflows → Server providers. A provider whose entry carries an `apiKey` of its own (literal or `"$VAR"`) is a server credential held by the sidecar: no key is stored in RootCoz and none is resolved from the deployment env, yet the provider is offered in the **Active server providers** picker and listed as a row in Server providers — saving a restriction there must not silently block a provider the deployment configured.

Two operational rules follow from "read at process start": changing any file requires a sidecar restart (the Helm chart handles this with a checksum-annotated rolling restart; in Docker Compose restart the container), and `rootcoz ai-models` refresh does not re-read the directory. There is no provider allowlist on the RootCoz side — any exact provider/model pair present in the sidecar catalogue is accepted, so a custom provider is selected the same way as a built-in one.

#### Key-scoped model listing (`trustKeyScopedListing`)

By default the sidecar refuses to send a user's request-scoped key to any host that is not a provider-owned builtin endpoint or a loopback address, so custom providers return no per-key model list. A provider-level `trustKeyScopedListing` flag in `models.json` opts one provider into key-scoped model listing:

- Opt-in, per provider, boolean. Requires pi-sidecar >=4.9.0.
- When `true`, the sidecar performs key-scoped model listing against that provider's configured `baseUrl` with a **user's request-scoped key** — the same trust boundary the manifest's server credential (`apiKey`) already crosses.
- Effect for RootCoz users: a user who stored their own key for that provider gets a **live, per-key model list in the model pickers** (like builtin providers such as `openai`) instead of hand-typing model IDs.
- Only useful when the gateway implements an OpenAI-compatible `/models` endpoint on its `baseUrl`.
- Security: the flag is honored **only** from the admin-controlled `models.json` manifest — request- or session-level input can never set it. The admin thereby declares exactly which hosts may receive user keys.

```json
{
  "providers": {
    "mygateway": {
      "baseUrl": "https://mygateway.example.com/v1",
      "api": "openai-completions",
      "apiKey": "$MYGATEWAY_API_KEY",
      "trustKeyScopedListing": true,
      "models": [
        { "id": "mygateway/gpt-4o", "name": "GPT-4o via MyGateway" }
      ]
    }
  }
}
```

For a flagged provider, the listing response is the union of the live gateway listing and the manifest-configured `models[]` — admin-declared models appear even when the gateway's `/models` endpoint does not list them. When the native listing fails, the flag has no effect.

RootCoz reuses the flag for the **server** credential pool. When the manifest `apiKey` is an environment reference (`"$VAR"` / `"${VAR}"`), RootCoz resolves the variable from its own process environment (the sidecar's container) and captures the provider's key-scoped listing at startup, when an admin opens Server Settings → Server providers (at most once every five minutes), and on a forced model refresh. That listing becomes the provider's offered model set — the same effect a stored key has — with **no stored server key needed**: unless an admin promotes it (see below), the credential stays in the deployment env, is never written to the database, and never appears in a log line or API response. A failed or unsupported re-capture leaves the last captured listing in place, so a sidecar hiccup never reverts the offered models to the static manifest.

In `GET /api/admin/server-providers`, `key_scoped_source` says which credential produced the listing: `"deployment"` for an env-referenced manifest key, `"stored"` for a key added in the UI, and `null` when no key-scoped listing was captured. `has_key` stays `false` for the deployment case because nothing is stored. `Refresh models` on such a provider re-runs the listing with the deployment key, exactly as it does with a stored one. `has_deployment_credential` says whether a deployment credential is resolvable for that provider at all (an env-referenced manifest key or an ambient `<PROVIDER_ID>_API_KEY`), independently of whether a key-scoped listing was ever captured: it drives the `Deployment credentials` badge and the `Store API key` action, so a provider whose sidecar cannot list models can still have its key promoted into the DB. `key_scoped_source` keeps describing the *listing*, not the credential. `can_refresh_models` says whether `Refresh models` applies to that provider: `true` for a stored key or a capturable deployment credential (an env-referenced manifest key, or an ambient `<PROVIDER_ID>_API_KEY` — see below), `false` when neither resolves. A literal (non-env) `apiKey`, an unflagged provider with no ambient variable, or an unset variable produces no capture at all, and a provider whose sidecar reports no key-scoped listing (`modelListingSupported: false`) captures nothing and keeps its static catalog. A deployment credential is only captured for a provider the sidecar reports as supporting session API keys (`supportsSessionApiKey`), the same answer that gates user keys: `trustKeyScopedListing` never overrides it, so an unsupported provider is never sent to the key-scoped listing endpoint (which would answer it with a `400`), keeps its static catalog, reports `can_refresh_models: false`, and its `Refresh models` request is refused with a `400` instead of a sidecar call.

The listing carries every provider the sidecar registers as accepting session API keys, not only the ones with a model in the catalog: a registered provider with no catalog model appears with `models: []`, `supports_key: true`, `has_key: false`, and `can_refresh_models: false`, so an admin can still add a key for it (the models then arrive with the key's own listing). A provider the sidecar reports as not key-capable (`supportsSessionApiKey: false`, e.g. `github-copilot`) is never added.

An admin who wants the deployment credential in the encrypted store instead of the environment uses `Store API key` on that row, which calls `POST /api/admin/server-providers/{provider}/store-deployment-key` with only `{ "verification_model": "<model id>" }`: **nothing is pasted** — the server promotes the credential it already resolves for the provider, verifying it with a real sidecar turn before writing it, and the write is the same encrypted, generation-bumping, listing-capturing, selection-seeding store the add and rotate endpoints use. The response never contains the key, a prefix of it, or the variable's value, and the audit record names only the admin and the provider — as its own action id, `provider.key.promote`, so a promoted deployment credential is distinguishable from a key an admin typed (`provider.key.store`) or replaced (`provider.key.rotate`). Afterwards the row is an ordinary stored-key provider: `has_key` becomes `true`, `key_scoped_source` becomes `"stored"`, and `Rotate` / `Remove` replace the `Store API key` action. A provider with no resolvable credential (unset variable, unreadable manifest, no manifest entry) answers `404`, a provider that already has a stored key answers `409` (rotate instead), and a failed verification is a `200` with `ok: false` and nothing stored.

A provider authenticated from the **environment** needs no manifest at all. Builtin and registered providers are resolved the same way: RootCoz derives the variable name from the provider ID — uppercased, every non-alphanumeric character folded to `_`, suffixed with `_API_KEY` — so `openai` reads `OPENAI_API_KEY`, `xai` reads `XAI_API_KEY`, `mistral` reads `MISTRAL_API_KEY`, and a registered provider `my-gateway` reads `MY_GATEWAY_API_KEY`. `google` (and the `gemini` alias) is the documented exception: `GEMINI_API_KEY` is read first and `GOOGLE_API_KEY` second. Only variables that are set and non-empty resolve, and their values are never logged or persisted. Such a provider's live listing is captured and refreshed exactly like an env-referenced manifest key — `has_key` stays `false`, `key_scoped_source` is `"deployment"`, and `Refresh models` is offered; with the variable unset nothing resolves, so the row keeps its static catalog and offers no `Refresh models`. A provider the manifest declares is keyed by the manifest, not by an ambient variable.

#### Adding a custom provider

An end-to-end walkthrough for registering a custom provider behind an OpenAI-compatible gateway. The `models.json` below registers the provider, wires its credential to an environment variable, and opts it into key-scoped listing in one snippet:

**1. Write `models.json` into a persistent agent dir** (e.g. `/etc/rootcoz/pi-sidecar-agent/models.json`):

```json
{
  "providers": {
    "mygateway": {
      "baseUrl": "https://mygateway.example.com/v1",
      "api": "openai-completions",
      "apiKey": "$MYGATEWAY_API_KEY",
      "trustKeyScopedListing": true,
      "models": [
        {
          "id": "mygateway/gpt-4o",
          "name": "GPT-4o via MyGateway",
          "contextWindow": 128000,
          "maxTokens": 16384
        },
        {
          "id": "mygateway/llama-4",
          "name": "Llama 4 via MyGateway",
          "contextWindow": 128000,
          "maxTokens": 8192
        }
      ]
    }
  }
}
```

`id` must be prefixed with the provider id (`mygateway/...`). `contextWindow` and `maxTokens` are optional and surface as the model's input/output token limits in the pickers. They are optional for a model declared here — pi's defaults (`128000`/`16384`) apply, so declaring it is enough to start a session. A model your gateway **lists** but this file does not declare needs both limits from one of two places — the gateway's own listing capabilities, or an entry here — or the session is refused.

**2a. Docker Compose wiring.** Mount the agent dir into the container, point the sidecar at it, and export the referenced key in `.env`:

```yaml
services:
  rootcoz:
    volumes:
      - ./pi-sidecar-agent:/etc/rootcoz/pi-sidecar-agent:ro
    environment:
      PI_SIDECAR_AGENT_DIR: /etc/rootcoz/pi-sidecar-agent
      MYGATEWAY_API_KEY: ${MYGATEWAY_API_KEY}
```

```dotenv
# .env
MYGATEWAY_API_KEY=your-gateway-api-key
```

The `"$MYGATEWAY_API_KEY"` reference in `models.json` resolves against the sidecar process environment, so the variable must be exported on the same container.

**2b. Helm wiring.** Pass the same files as chart values — no manual volume management:

```yaml
sidecar:
  agentDir:
    modelsJson:
      providers:
        mygateway:
          baseUrl: https://mygateway.example.com/v1
          api: openai-completions
          apiKey: $MYGATEWAY_API_KEY
          trustKeyScopedListing: true
          models:
            - id: mygateway/gpt-4o
              name: GPT-4o via MyGateway
              contextWindow: 128000
              maxTokens: 16384
    env:
      MYGATEWAY_API_KEY: "your-gateway-api-key"
```

The chart stores the files in a Secret, copies them into a writable agent dir at `/etc/pi-sidecar-agent` via an initContainer, and sets `PI_SIDECAR_AGENT_DIR`. `sidecar.agentDir.env` supplies the Secret-backed env vars for every `"$VAR"` reference in `models.json`.

**3. Restart the sidecar.** The agent dir is read once at process start — restart the container (Compose) or upgrade the release (the chart's checksum annotation rolls the Deployment automatically).

**4. Verify.** Run `rootcoz ai-models` (or `GET /api/ai-models`): the provider's models appear in the catalogue, and `mygateway` is selectable as `AI_PROVIDER`/`AI_MODEL` like any built-in provider.

> **Warning:** `ROOTCOZ_ENCRYPTION_KEY` is the one variable worth getting right before you have real data. Rotating it invalidates every encrypted stored token *and* every stored API key hash, so all keys must be re-issued afterwards. Existing sessions use plain SHA-256 hashing and survive. If you do not set it, RootCoz generates a file under `$XDG_DATA_HOME/rootcoz/.encryption_key` and warns you in the health endpoint.

### Helm chart coverage

The Helm chart exists for the bootstrap-only variables, since those cannot be set after login, plus the integration settings `chart/values.yaml` documents (Jenkins, Jira, GitHub, Report Portal, notifications and feature toggles):

| Chart value | Variable |
| --- | --- |
| `ai.provider`, `ai.model` | `AI_PROVIDER`, `AI_MODEL` |
| `ai.geminiApiKey` | `GEMINI_API_KEY` |
| `ai.anthropicApiKey` | `ANTHROPIC_API_KEY` |
| `ai.vertex.enabled`, `ai.vertex.projectId`, `ai.vertex.region`, `ai.vertex.serviceAccountKey` | `ANTHROPIC_VERTEX_PROJECT_ID`, `CLOUD_ML_REGION`, plus `GOOGLE_APPLICATION_CREDENTIALS` pointing at the mounted GCP key |
| `sidecar.agentDir.modelsJson`, `sidecar.agentDir.authJson`, `sidecar.agentDir.settingsJson` | `PI_SIDECAR_AGENT_DIR` pointing at a writable emptyDir at `/etc/pi-sidecar-agent`, populated by an initContainer from the rendered Secret (pi writes `models-store.json` next to `models.json`, so the dir must be writable); `sidecar.agentDir.env` adds Secret-backed env vars for `"$VAR"` API key references in `models.json` (omitting a key preserves its stored value on upgrade, `""` removes it; chart-managed variable names are rejected) |
| `admin.key` | `ADMIN_KEY` |
| `encryptionKey` | `ROOTCOZ_ENCRYPTION_KEY` |
| `env.xdgDataHome`, `env.xdgConfigHome` | `XDG_DATA_HOME`, `XDG_CONFIG_HOME` |
| `env.secureCookies`, `env.publicBaseUrl` | `SECURE_COOKIES`, `PUBLIC_BASE_URL`; both auto-derived when left empty, as described below |
| `env.metadataRulesFile` | `METADATA_RULES_FILE` |
| `env.recordTranscripts`, `env.sidecarTranscriptsDir`, `env.sidecarTranscriptsMaxAgeDays`, `env.sidecarTranscriptsMaxSizeMb` | `RECORD_TRANSCRIPTS`, `PI_SIDECAR_TRANSCRIPTS_DIR`, `PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS`, `PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB`; the two budgets render only when set, and empty means "no env var", not "disabled" (which is `0`) |
| `tuning.logLevel` | `LOG_LEVEL` |
| `route.*`, `ingress.*` | Routing for the deployment, including the derived `PUBLIC_BASE_URL` origin |

`admin.key` and `encryptionKey` are auto-generated on first install when empty. Database-configurable fields outside the table have no chart values — the chart comment says so explicitly — and you set those from Server Settings after the first login.

When `env.secureCookies` and `env.publicBaseUrl` are left empty, the chart derives them in `_helpers.tpl`, and the two do not follow the same rule:

| Configuration | `SECURE_COOKIES` | `PUBLIC_BASE_URL` |
| --- | --- | --- |
| `route.enabled` with `route.host` set | `true` | `https://<route.host>` |
| `route.enabled` with `route.host` empty (the chart default on OpenShift) | `true` | unset (empty) |
| Ingress with `ingress.host` set and `ingress.tls.enabled` | `true` | `https://<ingress.host>` |
| Ingress with `ingress.host` set but **no** TLS | `false` | `http://<ingress.host>` |
| Neither Route nor Ingress enabled | `false` | unset (empty) |

The Ingress requires `ingress.host` — `helm install` fails without it — so the "Ingress enabled with no host" case cannot occur.

So a plain-HTTP Ingress still gets a derived base URL — as an `http://` origin — while `SECURE_COOKIES` stays `false`, because that value only flips to `true` for a Route or a TLS Ingress. Session cookies are consequently issued without the `Secure` attribute on a non-TLS Ingress. Set `env.secureCookies` and `env.publicBaseUrl` explicitly if you terminate TLS upstream of the Ingress or need the cookies hardened anyway.

## Advanced Usage

Change settings after login without touching a restart. Open Server Settings, edit the field, and save. The value is validated against the same Pydantic constraints as the environment variable, encrypted if sensitive, and applied to the running process immediately. Setting a field to an empty string deletes the override.

Sensitive values are returned masked as `••••••••`. `GET /api/admin/settings?reveal_key=ADMIN_KEY` unmasks one key, and `reveal_key=__all__` unmasks everything. Responses also report whether the value came from the database, the environment, or the code default, and flag when an environment variable of the same name also exists. See [API Endpoint Reference](api-reference.html).

Encryption uses Fernet (AES-128-CBC plus HMAC-SHA256). Sensitive fields are `JENKINS_USER`, `JENKINS_PASSWORD`, `JIRA_EMAIL`, `JIRA_API_TOKEN`, `JIRA_PAT`, `JIRA_OAUTH_CLIENT_SECRET`, `JIRA_ATST_TOKEN`, `GITHUB_TOKEN`, `GITLAB_TOKEN`, `TESTS_REPO_TOKEN`, `REPORTPORTAL_API_TOKEN`, `DATADOG_API_KEY`, `DATADOG_APP_KEY`, `GREENWAVE_API_TOKEN`, `GREENWAVE_OIDC_CLIENT_SECRET`, `GREENWAVE_BASIC_PASSWORD`, `SMTP_PASSWORD`, `SLACK_WEBHOOK_URL`, `ADMIN_KEY`, and `VAPID_PRIVATE_KEY`. They are encrypted before storage and never logged at any level. They are stripped from ordinary API responses, with one exception an administrator should know about: `GET /api/admin/settings` decrypts them and masks them by default, but returns them in full when called with `reveal_key`. Treat that response as secret-bearing.

Blank strings normalise consistently: optional strings become unset, `AI_PROVIDER` is lowercased and normalised, `DEFAULT_USER_ROLE` is validated against the three allowed roles, and secret strings lose surrounding whitespace — but only thirteen of them: `GITHUB_TOKEN`, `GITLAB_TOKEN`, `TESTS_REPO_TOKEN`, `JIRA_API_TOKEN`, `JIRA_PAT`, `JIRA_OAUTH_CLIENT_SECRET`, `JIRA_ATST_TOKEN`, `REPORTPORTAL_API_TOKEN`, `DATADOG_API_KEY`, `DATADOG_APP_KEY`, `GREENWAVE_API_TOKEN`, `GREENWAVE_OIDC_CLIENT_SECRET`, and `GREENWAVE_BASIC_PASSWORD`. `ADMIN_KEY`, `VAPID_PRIVATE_KEY`, `SMTP_PASSWORD`, and `SLACK_WEBHOOK_URL` are **not** trimmed, so a value pasted with surrounding whitespace keeps it, and a trailing newline — easy to pick up from a mounted Kubernetes Secret or `echo` — stays part of the value and will not match on comparison. Pass those without surrounding whitespace.

## Troubleshooting
- `AI_PROVIDER is required` at startup.  
  The entrypoint hard-fails without a provider and model. Set both in `.env` and restart the stack.

- `docker compose up` fails but the UI shows no error.  
  The entrypoint exits before the server binds. Run `docker compose logs` and read the first lines.

- `400 Server-only settings (env var only)`.  
  You tried to set an environment-only field from Server Settings. Change it in `.env`, the ConfigMap, or the Helm values and restart.

- A Server Settings change has no effect.  
  Check the `restart_required` marker on the field. `SECURE_COOKIES`, `TRUST_PROXY_HEADERS`, `DEFAULT_USER_ROLE`, `METADATA_RULES_FILE`, and all three Web Push fields only apply after a restart.

- A secret looks like `••••••••` in the API response.  
  That is intentional. Use `reveal_key` to unmask a specific key, and never log the full response.

- `ROOTCOZ_ENCRYPTION_KEY is not set` in `/api/health`.  
  Expected outside production. Set the variable for real deployments; otherwise the key lives in a local file and any container rebuild discards it.

- `Peer config` errors mentioning an unmatched bracket or an empty entry.  
  `PEER_AI_CONFIGS` is comma-separated and bracket-aware. Check for a trailing comma or a model name with an unclosed `[`.

- Metadata rules are ignored after editing the file.  
  `METADATA_RULES_FILE` is cached for the process lifetime. Restart the server.

## Related Pages
- [Deploying RootCoz](deploy-rootcoz.html)
- [Managing Users and Server Settings](manage-users-and-server-settings.html)
- [Configuring Analysis Context](configure-analysis-context.html)
- [Quickstart](quickstart.html)
- [Configure Jenkins and build artifacts](configure-jenkins.html)
- [API Endpoint Reference](api-reference.html)
- [CLI Command Reference](cli-reference.html)