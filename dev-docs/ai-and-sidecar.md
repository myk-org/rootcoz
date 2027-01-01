# AI, pi-sidecar and project customization reference

Read before changing AI calls, chat tools, `pi-sidecar` versions, model resolution or `.rootcoz/` handling.

## Pi SDK Sidecar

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
- Renovate groups both packages. `tests/test_sidecar_version_parity.py` checks the declared ranges and the versions resolved in both lockfiles, including lockfile-only updates.
- Never bump one without the other — a half-applied bump leaves two runtimes disagreeing with nothing reporting the error.
- Never pin either with an exact version; use a range (`>=X.Y.Z`). An exact pin never moves, so no upstream fix can ever reach it. rootcoz sat on an exact `4.6.2` pin and missed the 4.6.4 manifest fix that cleared five transitive advisories.
- Regenerating `sidecar-helper/package-lock.json` requires **deleting** it, not refreshing it. `npm install` preserves lock entries that still satisfy their ranges, so a stale transitive tree survives the bump and the result audits as if it were fixed. Use `git checkout -- sidecar-helper/package-lock.json && rm -rf node_modules package-lock.json && npm install`, then verify with `npm ls --all` (no `invalid`, `extraneous`, `missing`, or `UNMET`) and `npm pack @myk-org/pi-sidecar` (the published tarball must not ship an `npm-shrinkwrap.json`).
- Do not add an `overrides` block to work around a stale lock. A range resolves correctly on its own; an override protects only this repo and leaves every other consumer exposed.

## AI Provider/Model Resolution

AI provider and model are resolved in this order (first non-empty wins):
1. Per-request value (`ai_provider`/`ai_model` in request body)
2. `.rootcoz/settings.json` in the cloned test repo (when a tests repo is used)
3. Settings DB value (admin server settings page → AI category)
4. Environment variable (`AI_PROVIDER`/`AI_MODEL`)

Other keys allowed in `.rootcoz/settings.json` (`ai_thinking_level`, `ai_call_timeout`,
`max_concurrent_ai_calls`, `peer_ai_configs`, `peer_analysis_max_rounds`,
`analysis_repos` [deprecated alias `additional_repos`, canonical wins], `fix_target_repos`,
`fix_target_include_analysis_repos`, `issue_repo_url`) use the same order:
request → `settings.json` → server (where a server default exists).

When not configured, error messages are role-aware: admins are pointed to Server Settings → AI, users are told to contact an administrator. If a tests repo URL is set but AI is still unset at submit time, resolution may defer until after clone so `settings.json` can supply it. Unsupported `ai_provider` values fail immediately (even when deferring for a missing model).

## Project Customization (`.rootcoz/` folder)

Analyzed repositories can provide project-specific customization files under a `.rootcoz/` directory:

```text
<analyzed-repo>/
  .rootcoz/
    settings.json                  # Per-repo AI analysis settings (see below)
    ROOTCOZ_PROMPT.md              # Custom analysis instructions for the AI
    ROOTCOZ_HISTORY_PROMPT.md      # Custom history analysis instructions
    ROOTCOZ_ISSUE_PROMPT.md        # Custom issue generation prompt
    ROOTCOZ_PR_PROMPT.md           # Custom PR/MR creation prompt
    agents/                        # Custom pi agents for this project
    skills/                        # Custom pi skills for this project
    extensions/                    # Custom pi extensions for this project
```

- **`settings.json`**: Optional non-sensitive analysis settings for the test repo. Validated against the JSON Schema in `src/rootcoz/schemas/rootcoz-settings.schema.json` (Pydantic model `RootcozRepoSettings`). Allowed keys only: `ai_provider`, `ai_model`, `ai_thinking_level`, `ai_call_timeout`, `max_concurrent_ai_calls`, `peer_ai_configs`, `peer_analysis_max_rounds`, `analysis_repos` (legacy `additional_repos` is accepted as a deprecated alias; canonical wins when both are set), `fix_target_repos`, `fix_target_include_analysis_repos`, `issue_repo_url`. No secrets (tokens rejected). Priority for all allowed keys: request → `settings.json` → server. Loaded after the test repo is cloned (`rootcoz_repo_settings.py`).
- **Prompt files**: `build_resources_section()` and `build_prompt_sections()` in `engine/core.py` scan `<repo>/.rootcoz/` for `ROOTCOZ_PROMPT.md` and `ROOTCOZ_HISTORY_PROMPT.md`. `.rootcoz/ROOTCOZ_ISSUE_PROMPT.md` and `.rootcoz/ROOTCOZ_PR_PROMPT.md` share one GitHub/GitLab fetch path in `main.py` (`_get_job_rootcoz_prompt()` → `_fetch_rootcoz_prompt_file()`, using the GitHub Contents API or the GitLab Repository Files API): issue prompts check `issue_repo_url` (when set) then `tests_repo_url`; PR/MR prompts check `tests_repo_url` then configured `fix_target_repos`. Deployment/per-repo read tokens are attached only for repos belonging to the run (`tests_repo_url`, `analysis_repos`, or `fix_target_repos`). For LLM-Assisted Fix chat sessions, `engine/chat.py` copies the built-in workflow prompt `src/rootcoz/agents/pr-workflow.md` to `<workspace>/base-pr-prompt.md`, overridden by per-request `pr_prompt` (`<workspace>/pr-prompt.md`) and repo-level `.rootcoz/ROOTCOZ_PR_PROMPT.md` files.
- **Pi resources**: After cloning repos (analysis, re-analysis, and chat paths), `.rootcoz/{agents,skills,extensions}/` are copied into `<workspace>/.pi/` via `copy_rootcoz_pi_resources()` so pi's `DefaultResourceLoader` discovers them. Built-in agents from `src/rootcoz/agents/` are then copied via `copy_builtin_agents_to_workspace()` — existing user agent files with the same name are NOT overwritten (user agents take precedence). Analysis sessions use exactly the builtin tools `["read", "ls", "find", "grep"]` (no `subagent`); the `test-analyzer` agent file is loaded as `system_prompt`. Chat sessions still include `subagent`.
- This is a **breaking change** — the previous legacy prompt filenames in the repo root are no longer supported. Only `.rootcoz/` is recognized.

## Chat and analysis tools

- **Data access**: Use HTTP-backed custom tools via pi-sidecar (pi-sidecar ≥4.3.4) directly — no cwd MCP files are written. Rule 2598216's four-tool restriction applies to the analysis **builtin** list, not the separate authenticated HTTP `custom_tools`: existing history lookup and `classify_test_pattern` remain available through `analysis_http_tools()`. The read-only code-graph tools (`graft_find_code`, `graft_find_all`, `graft_file_api`, `graft_trace_calls`, `graft_repo_map`, `graft_check_freshness`) are available to **analysis and chat alike** — they are custom tools, never builtins, so the four-tool analysis list is unchanged and nothing writable or executable is added; they are built by one shared function (`graft_http.graph_http_tools`), the workspace is indexed once per process, and a stale, partial or unavailable graph degrades to `read`/`ls`/`find`/`grep`. No `subagent` in analysis builtins. Analysis, job chat, and admin chat each pass their existing builder output (Jira/GitHub only when credentials exist).
- Per-job chat tools:
  - Read tools: `get_job_result`, `get_job_comments`, `get_job_tests`, `search_jira`, `get_jira_issue`, `search_github_issues`, `get_github_issue` (conditional on credentials)
  - Confirmed write tools (two-step draft + user confirmation code; conditional on server toggles and caller credentials): tracker issue tools (`propose_tracker_issue` + `create_github_issue` / `create_gitlab_issue` / `create_jira_issue`, where `gitlab` requires `GITLAB_URL` and the caller's saved `gitlab_token`) and PR/MR tools (`propose_pr` + `create_pr` for `github` / `gitlab`, gated on `enable_llm_assisted_fix`, the caller's saved forge token, and at least one effective `fix_target_repos` entry — strictly enforced server-side for all callers including admins)
- Admin chat tools: `db_schema`, `db_query` (read-only SQL against the database), `get_report_totals`, `get_classification_overrides`, `get_issues_created` (pre-built analytics reports), `save_report` (generate downloadable HTML report)
