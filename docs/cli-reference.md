# CLI Command Reference

Every RootCoz web action has a `rootcoz` CLI counterpart. This page is the lookup table: what each command group does, the exact usage line, and the flags that actually exist. For task-oriented walkthroughs instead of a flag list, see [Automating Common Tasks with the CLI](automate-common-tasks-with-the-cli.html).

## Prerequisites

- The `rootcoz` CLI on your `PATH`. It is installed with the project, and the web UI's Docker image already includes it.
- A reachable RootCoz server, either from `--server`/`ROOTCOZ_SERVER` or from `~/.config/rootcoz/config.toml`.
- An API key from `rootcoz register`, an admin key, or a key issued by an administrator.

## Quick Example

```bash
rootcoz --json results dashboard --limit 5
```

That single command resolves the server, authenticates, and returns machine-readable JSON you can pipe into `jq`.

## Step-by-Step

1. **Set up the global options.** These go before the command group and apply to everything that follows.

| Option | Env var | Purpose |
| --- | --- | --- |
| `--server`, `-s` | `ROOTCOZ_SERVER` | Config server name or full URL. |
| `--json` | — | Emit JSON instead of tables. |
| `--user` | `ROOTCOZ_USERNAME` | Username shown in comments and reviews. |
| `--api-key` | `ROOTCOZ_API_KEY` | Bearer token for a user or admin account. |
| `--no-verify-ssl` | `ROOTCOZ_NO_VERIFY_SSL` | Skip TLS certificate verification. |
| `--verify-ssl` | — | Force verification on, overriding the config profile. |
| `--insecure` | — | Alias for `--no-verify-ssl`. |
| `--install-completion` | — | Install shell completion. |
| `--show-completion` | — | Print completion script to stdout. |

> **Note:** `--json` is also accepted after the subcommand, so `rootcoz --json results list` and `rootcoz results list --json` are equivalent. `--verify-ssl` and `--insecure` together are an error.

2. **Check server state.**

| Command | Purpose |
| --- | --- |
| `rootcoz register USERNAME` | Register a user and print the new API key once. |
| `rootcoz health` | Server health, per-check status, and recent error rate. |
| `rootcoz version` | The same line the sidebar footer shows — `RootCoz v4.14.1`, plus the build identity when the image carries one (`RootCoz v4.14.1 · latest@d6a1f3c`); `--json` keeps the raw shape, with the `build` block (`commit`, `ref`, `built_at`, `label`) beside `version`. |

3. **Manage authentication and AI keys.**

| Command | Purpose |
| --- | --- |
| `rootcoz auth login --username NAME --api-key KEY` | Validate credentials and print the resolved role. Does not persist anything. |
| `rootcoz auth whoami` | Current username, role, admin flag, and report access. |
| `rootcoz auth rotate-key` | Issue a new API key for yourself, shown once. |
| `rootcoz auth logout` | Clear the browser session cookie. See the note below — this does not remove a configured API key. |
| `rootcoz auth sso [--provider NAME] [--client-name LABEL] [--list-providers]` | Sign in with SSO from the terminal: prints the approval URL and a short code, waits for approval, then prints a session token once. Nothing on disk is rewritten and your API key is not rotated — store the token as `api_key` for that server or export `ROOTCOZ_API_KEY`. It expires; run it again when it does. `--list-providers` prints the providers this server has configured and exits, so you can pick a `--provider` value instead of guessing — an unknown one is refused before a code is printed. |
| `rootcoz auth sso-identities` | List the SSO providers linked to your account, and whether the last one may be removed. |
| `rootcoz auth sso-unlink PROVIDER [--yes]` | Disconnect a provider from your account (reviewer or above, like connecting one). The last one is refused: an account created through SSO is shown its API key once and may never have saved it, so removing the only way in could lock you out. `--yes` skips the confirmation and is **required** under `--json` (no silent consent). |
| `rootcoz admin users identities USERNAME` | List any account's linked SSO providers. |
| `rootcoz admin users unlink-identity USERNAME PROVIDER [--yes]` | Disconnect a provider from any account. The last one is refused here too — use `admin users disable` to cut access instead. `--yes` is **required** under `--json`, as above. |
| `rootcoz auth sso-approve CODE [--yes]` | Approve a device code from a terminal you are already signed in on — the same action the browser approval page performs. It prints the requesting client's name and provider **before** asking for confirmation, because that name is the only defence against approving a code somebody else sent you; `--yes` skips the prompt, and is required under `--json` (no silent consent). |
| `rootcoz auth ai-keys list` | Show which providers already have a key for your account, and whether each provider still accepts user keys. |
| `rootcoz auth ai-keys set PROVIDER --model MODEL [--stdin]` | Store a provider key, verified against `MODEL`. |
| `rootcoz auth ai-keys delete PROVIDER` | Remove your stored key for one provider. |
| `rootcoz user token-usage` | View your own non-server AI token usage and cost (`--period`, `--start-date`, `--end-date`, `--provider`, `--model`, `--call-type`, `--search`, `--group-by`, `--job-id`, `--format table\|json\|csv`). |
| `rootcoz user tokens test INTEGRATION` | Test the tracker credential saved in your account (`github`, `gitlab`, or `jira`) — it tests what is **saved**, not what you type. Prints `INTEGRATION: OK/FAILED - <message>` plus detail lines and exits `1` on failure. The GitLab test probes the server-configured `GITLAB_URL` and never falls back to the server's own token |

Roles reported by `auth whoami` are `viewer`, `reviewer`, `operator`, and `admin`.

> **Note:** `auth sso` is a **device flow**, not a browser hand-off: the terminal never opens a browser and never receives your password. It asks the server for a code pair, prints the approval URL plus a short user code, and polls. A person who is already signed in opens that URL, sees the client name the terminal reported, and approves — and only then does the CLI's next poll return a token. A stolen `device_code` on its own is useless without that approval, and the server refuses polls faster than the advertised interval (`slow_down`), widening it by 5 seconds each time. The token it returns is a **session token** — bounded by `SESSION_TTL_HOURS` — not a replacement API key, so signing in on a second machine never invalidates the first. It is printed once and the CLI writes nothing to your configuration; add it as `api_key` for that server (`--server` selects the entry) or export it as `ROOTCOZ_API_KEY`. Removing that token from your local config or environment does not revoke the server session (`auth logout` only clears browser cookies); to revoke an exposed CLI session token early, rotate your account key with `rootcoz auth rotate-key` (which invalidates all active sessions for the account) or ask an admin to disable the account. Approving is also possible without a browser via `rootcoz auth sso-approve CODE` from a terminal that already has a credential.

> **Note:** `auth logout` posts to `POST /api/auth/logout`, which deletes the `rootcoz_session` and `jji_session` browser cookies. The CLI never holds those cookies, and it stores no session of its own — `auth login` only validates the key and prints your role. So `logout` is effectively a no-op for CLI use: it leaves the `api_key` in `~/.config/rootcoz/config.toml` untouched, and every later command keeps authenticating with it. To end CLI access, remove the key from the config file (or unset `ROOTCOZ_API_KEY`), or run `rootcoz auth rotate-key` to issue a replacement — the old key stops working immediately, but you must then update the config file or environment with the new key, which is shown once. The response also carries `idp_logout_url`; for the CLI it is always `null` — there is no session cookie to read a provider from — and a terminal could not follow it anyway, because ending an IdP session is a browser action.

4. **Manage the local config file.** These read `~/.config/rootcoz/config.toml` (or `$XDG_CONFIG_HOME/rootcoz/config.toml`) and do not need a running server, except `config defaults`.

| Command | Purpose |
| --- | --- |
| `rootcoz config` or `rootcoz config show` | Config path, default server, and each server's URL, user, and SSL mode. |
| `rootcoz config servers` | List servers; supports `--json`. |
| `rootcoz config completion [bash\|zsh]` | Print the rc-file snippet that wires up completion. |
| `rootcoz config defaults` | Server-side analysis defaults (non-sensitive). Requires a server. |
| `rootcoz config filter-presets list [--page dashboard\|reports]` | Saved filter presets (yours + server) for a page; supports `--json`. Requires a server. |
| `rootcoz config filter-presets add NAME FILTERS_JSON [--page ...] [--scope user\|server]` | Save a preset from a JSON filter object, e.g. `'{"team": ["storage"]}'`. `--scope server` (operator+) shares it with every user. Requires a server. |
| `rootcoz config filter-presets update ID [--name NAME] [--filters FILTERS_JSON]` | Rename a preset and/or replace its filters. Requires a server. |
| `rootcoz config filter-presets delete ID` | Delete a preset you own (personal) or any server preset (operator+). Requires a server. |

Config keys are grouped as `[default] server = "NAME"`, `[servers.NAME]` entries, and a shared `[defaults]` table merged into every server. Per-server keys include `url`, `username`, `api_key`, `no_verify_ssl`, `ai_provider`, `ai_model`, `ai_thinking_level`, `jenkins_*`, the Jira *destination* keys (`jira_project_key`, `jira_security_level`, `jira_site_url`, `atlassian_oauth_cloud_id`, `jira_max_results`, `enable_jira`), the GitHub and GitLab *destination* keys (`github_repo_url`, `gitlab_repo_url` — the `config.toml` fallbacks for `--github-repo-url` and `--gitlab-repo-url` on `preview-issue`/`create-issue`), `github_token`, `peers`, `analysis_repos` (deprecated fallback key `additional_repos`, ignored when `analysis_repos` is present), `fix_target_repos` (both accept a `"name:url[:ref][@token]"` string, a JSON list, a TOML list of strings, or a TOML list of `{name, url, ref?, token?}` tables), `fix_target_include_analysis_repos` (boolean, default `false`), `labels`, `prow_url`, `gcs_bucket`, and `greenwave_waiver_comment` (used as the optional CLI default for `rootcoz push --plugin greenwave` when `--waiver-comment` is omitted; passing explicit blank `--waiver-comment ""` suppresses it and renders the server's `GREENWAVE_DEFAULT_WAIVER_COMMENT` template — the job's `waiver` metadata, not the CLI, supplies `subject_type`, `subject_identifier`, `product_version`, and the allowed `testcases`). Jira *credentials* are not CLI config keys: `jira_token`, `jira_email` and `jira_sa_token` are the account's saved tokens (`Settings` → `Tracker Tokens`), or Server Settings for the deployment. See [Configuration Reference](configuration-reference.html) for the full list.

5. **Submit analyses.**

`rootcoz analyze [OPTIONS]` and `rootcoz submit [OPTIONS]` share one flag set. They are the same command registered under two names, and the CLI switches behaviour on the name you invoke: `submit` posts to `POST /submit` so the run ingests and stores CI results without cloning a repo or calling the AI, while `analyze` posts to `POST /analyze` and runs the full pipeline. Pair `submit` with `rootcoz results analyze JOB_ID` to analyze the stored job later on the same job ID.

| Option | Purpose |
| --- | --- |
| `--source` | `jenkins` (default), `file`, `prow`, or `raw`. |
| `--job-name`, `-j` | Stable pipeline job name used for history, auto-review, metadata, and the `job_name` tag on Datadog events and metrics (kept separate from the `--name` UI display name). Required for `jenkins` and `prow`; optional override for `file` and `raw` (`file` otherwise derives from JUnit `<testsuite name>`, falling back to `file-analysis-<id>`; `raw` falls back to `--name` or `raw-analysis-<id>` when omitted). |
| `--build-number`, `-b` | Build number (positive integer for `jenkins`, `file`, or `raw`), or Prow build ID as a numeric string. Required for `jenkins` and `prow`; optional for `file` and `raw` (defaults to `0` when omitted). |
| `--build-url`, `--ci-build-url` | Optional CI build URL (`http://` or `https://`, up to 2,048 characters; credentials, query strings, and fragments stripped) for `file` and `raw` uploads. Shown as the CI build link in RootCoz and in Datadog events. |
| `--file`, `-f` | Path to a JUnit XML file. Required for `file`. |
| `--prow-url`, `--gcs-bucket`, `--gcs-prefix` | Prow Deck URL, artifact bucket, and object prefix. `PROW_URL` and `GCS_BUCKET` also come from the environment. |
| `--name`, `-n` | Human-readable display name shown in the UI (kept separate from `--job-name`). |
| `--provider`, `--model` | Exact provider ID and model to use. |
| `--ai-thinking-level` | Thinking effort for reasoning models (`off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`). Also read from `AI_THINKING_LEVEL` or `ai_thinking_level` in `config.toml`. |
| `--jira` / `--no-jira` | Enable or disable Jira integration for this run. |
| `--jenkins-url`, `--jenkins-user`, `--jenkins-password` | Jenkins credentials. `JENKINS_URL`, `JENKINS_USER`, `JENKINS_PASSWORD`. |
| `--jenkins-ssl-verify` / `--no-jenkins-ssl-verify`, `--jenkins-timeout`, `--jenkins-artifacts-max-size-mb` | Jenkins transport tuning. |
| `--get-job-artifacts` / `--no-get-job-artifacts` | Download build artifacts for AI context. |
| `--tests-repo-url`, `--tests-repo-token` | Tests repository and its token. `TESTS_REPO_URL`, `TESTS_REPO_TOKEN`. |
| `--jira-project-key`, `--jira-site-url`, `--atlassian-oauth-cloud-id` | Jira connection. Each has a matching `JIRA_*`/`ATLASSIAN_*` env var. Jira credentials and per-method URLs (`jira_email`, `jira_api_token`, `jira_pat`, `jira_oauth_client_secret`, `jira_cloud_url`, `jira_server_url`, and the three `jira_*_ssl_verify` flags) are **Server Settings only** — the analyze command has no options for them; configure them server-side (see [Configuration Reference](configuration-reference.html)). |
| `--jira-max-results` | Jira search tuning. |
| `--github-token` | GitHub API token. `GITHUB_TOKEN`. |
| `--ai-call-timeout` | AI timeout in minutes. |
| `--raw-prompt` | Extra instructions appended to the AI prompt. |
| `--issue-prompt` | Custom issue-generation prompt, overriding `.rootcoz/ROOTCOZ_ISSUE_PROMPT.md`. |
| `--pr-prompt` | Custom PR/MR creation prompt, overriding `.rootcoz/ROOTCOZ_PR_PROMPT.md` and the built-in `base-pr-prompt.md` workflow. |
| `--issue-repo-url` | Target repository URL for issue creation — e.g. a GitLab project when the tests repo is on GitHub. |
| `--peers` | Peer models as `"provider:model[:thinking=level],..."` (e.g. `"claude:claude-sonnet-4-6:thinking=high,gemini:gemini-2.5-pro"`). |
| `--peer-analysis-max-rounds` | Debate rounds, 1-10. Server default is 3. |
| `--analysis-repo` (deprecated aliases: `--additional-repo`, `--additional-repos`) | Analysis-context repository as `"name:url[:ref][@token]"` (repeatable, comma-separated, or JSON list of `{name, url, ref?, token?}` objects; duplicate repo names are rejected). Overrides `analysis_repos` (or legacy `additional_repos`) in `config.toml` when passed, and maps to `analysis_repos` on `POST /analyze` / `POST /submit`. |
| `--fix-target-repo` | Repository allowed as a PR/MR target as `"name:url[:ref][@token]"` (repeatable, comma-separated, or JSON list of `{name, url, ref?, token?}` objects; cloned only for chat and `LLM-Assisted Fix`, not during analysis; duplicate repo names within the list are rejected; a repository may also appear in `--analysis-repo`). Overrides `fix_target_repos` in `config.toml` when passed, and maps to `fix_target_repos` on `POST /analyze` / `POST /submit`. |
| `--fix-target-include-analysis-repos` / `--no-fix-target-include-analysis-repos` | Additionally include `analysis_repos` in the allowed `fix_target_repos` set for PR/MR creation (the run's `tests_repo_url` is always included) (default `false`; omit to inherit `config.toml`, `.rootcoz/settings.json`, or server `FIX_TARGET_INCLUDE_ANALYSIS_REPOS`). Maps to `fix_target_include_analysis_repos` on `POST /analyze` / `POST /submit`. |
| `--wait` / `--no-wait`, `--poll-interval`, `--max-wait` | Wait for a still-running Jenkins build. Jenkins only; other sources never wait. |
| `--max-concurrent` | Cap concurrent AI calls. `0` keeps the config or server default. |
| `--failures`, `--passed-tests`, `--skipped-tests` | JSON arrays of raw test entries. Accepted only with `--source raw`; any other source rejects them with a validation error. `--source raw` requires at least one of the three. |
| `--tag` | Categorization tag. Repeatable. User-provided tags are also sanitized and forwarded to Datadog events (`KEY=VALUE` becomes `key:value`; reserved taxonomy keys such as `job_name`, `build_number`, `team`, `tier`, `version`, `tfa.*`, and `rootcoz.*` are skipped). Use `--team`, `--tier`, and `--version` for structured metadata dimensions exported on both events and `rootcoz.jobs.by_metadata`. |
| `--label`, `-l` | Per-analysis metadata label stored on this run (merged with rule labels for this run only; never accumulated across runs into shared `job_metadata`). Repeatable, and distinct from `--tag`. RootCoz-only filtering field, not forwarded to external exporters such as Datadog. |
| `--team` | Per-analysis owning team stored on this run (≤ 64 chars; empty treated as omitted). Effective precedence: explicit request value → `metadata-rules.yaml` (snapshotted at ingest) → `job_metadata` fallback → empty; never overwrites shared `job_metadata`. |
| `--tier` | Per-analysis service tier stored on this run (≤ 32 chars). Same precedence as `--team`. |
| `--version` | Per-analysis version label stored on this run (≤ 64 chars). Same precedence as `--team`. |
| `--waiver-subject-type`, `--waiver-subject-identifier`, `--waiver-product-version`, `--waiver-testcase` | WaiverDB gating metadata persisted with the job for Greenwave waiver pushes. All 4 flags are required together — omitting one while passing another is a validation error — and `--waiver-testcase` is repeatable with at most 50 entries. Maps to the `waiver` object on `POST /analyze` / `POST /submit` (e.g. `--waiver-subject-type product-build --waiver-subject-identifier my-package-1.0.0-1 --waiver-product-version product-1.0 --waiver-testcase ci.tier-1.smoke`). |

Related lifecycle commands:

| Command | Purpose |
| --- | --- |
| `rootcoz results analyze JOB_ID` | Run AI on a job that was only ingested. |
| `rootcoz re-analyze JOB_ID` | Re-run a finished analysis with its original settings. |
| `rootcoz status JOB_ID` | Job status; also names the origin job for a re-analysis, and prints the queue sentence (`waiting for a free analysis slot (N running, limit M)`) while a job is waiting for a slot. |
| `rootcoz abort JOB_ID` | Abort a running or waiting analysis. |

6. **Read and review results.** `rootcoz results ...`

| Command | Flags | Purpose |
| --- | --- | --- |
| `list` | `--limit`/`-l` (50), `--analysis-state` | Recent jobs. Without `--analysis-state`, both `submitted` and `analyzed` jobs are returned; pass `--analysis-state analyzed` to restrict it. |
| `dashboard` | `--label`/`-l` (repeatable), `--exclude-tag` (repeatable), `--submitted-by` (repeatable, substring match), `--search`/`-s`, `--review-status` (`all`, `reviewed`, `not_reviewed`, `partially_reviewed`, `has_unreviewed`, `fully_reviewed`), `--analysis-state`, `--test-result` (`all`, `has_failures`, `passed`, `no_failures`), `--test-name`, `--test-name-mode` (`contains`, `exact`, `starts_with`, `ends_with`), `--limit` (500) | Jobs with failure counts and review progress. `--submitted-by` matches the original submitter as a case-insensitive (ASCII) substring, e.g. `--submitted-by yuva` finds both `yuval` and `yuvalb`. `--test-name` keeps only jobs where a failing test matches the text, which is literal (a `*` is a character); `--test-name-mode` says how it matches and defaults to `contains`. `--test-result` filters by test outcome: `has_failures` matches any run with at least one failure, including non-completed, child-job, and console-only failures; `passed` matches `completed` runs with zero failures and at least one passed test; `no_failures` matches `completed` runs with zero failures (including passed, skipped-only, and zero-test runs, while excluding non-completed runs such as `failed`, `aborted`, `running`, `pending`, `waiting`, and `timeout`); omit or pass `all` for no filter. `--review-status` filters by failure review state: `reviewed` matches runs with at least one saved review record; `not_reviewed` matches failing runs with zero reviewed failures (excluding zero-failure runs such as all-passed, skipped-only, and zero-test runs); `partially_reviewed` matches failing runs with at least one reviewed failure and at least one unreviewed one; `has_unreviewed` matches failing runs with at least one unreviewed failure (`not_reviewed` plus `partially_reviewed`); `fully_reviewed` matches failing runs where every failure is reviewed; omit or pass `all` for no filter. |
| `submitters` | `--json` | Submitter names shown on the dashboard, one per line (sorted, deduped case-insensitively). |
| `test-names` | `--query`/`-q` (name fragment), `--limit` (20, max 100), `--json` | The most frequent failing test names matching the query, one `<failure_count>\t<test_name>` per line. With no query you get the top failing names. Use it to find the exact spelling for `--test-name`. |
| `show JOB_ID` | `--full`/`-f`, `--fields` | Summary by default, full JSON with `--full`, or a sparse projection with `--fields`. |
| `fields` | — | Print the allowlist of field paths accepted by `--fields`. |
| `incomplete` | `--limit` (100, min 1, server caps at 500) | Jobs with failures that have no usable classification: job, build, and the count. `--json` also carries `test_names`. |
| `tests JOB_ID` | `--status`/`-s` (`passed`, `skipped`, `failed`, repeatable), `--child-job`, `--child-build`, `--offset` (0), `--limit` (50, max 200) | Paginated test entries with `total` and `has_more`. |
| `full [JOB_ID ...]` | `--job-ids` (comma-separated and repeatable), `--status`/`-s`, `--child-job`, `--child-build`, `--offset` (0), `--limit` (50, max 200) — the last five scope the `tests` section and apply to a single id only | Complete job data in one call: failures with review state and effective classifications, summary, tests page, comments, tracked-in links. A reviewed failure renders `by <user>, first reviewed <at>`; the timestamp is omitted for a review recorded before reviews carried one. The moment is always labelled as the first review, so a re-mark by another user never reads as their own timestamp. Several ids are read in one batch request, each rendered without the tests section. |
| `review-status JOB_ID` | — | Failure, reviewed, and comment counts. |
| `set-reviewed JOB_ID` | `--test`/`-t`, `--reviewed`/`--not-reviewed`, `--child-job`, `--child-build` | Mark one failure reviewed. Prints `Marked as reviewed (<user>, first reviewed <at>)`; marking again keeps the original moment, so the timestamp never advances and is always labelled as the first review. |
| `set-tracked-in JOB_ID` | `--test`/`-t`, `--url`/`-u`, `--type` (`jira`, `github`, or `gitlab`; omit for auto-detection), `--child-job`, `--child-build` | Link a failure to a ticket. |
| `delete-tracked-in JOB_ID` | `--link-id` | Remove one tracked-in link. |
| `enrich-comments JOB_ID` | — | Refresh PR and ticket status on comments; a repeat read may be served from the server's per-job cache (see [API Reference](api-reference.html#comments-and-mentions)). Prints the comment and badge counts, then `Some lookups failed; these counts may be incomplete.` when the server reports a failed lookup, so an empty result is not read as nothing to enrich. Nothing extra is printed when no lookup failed, or against a server too old to send the flag. `--json` prints neither line: the payload's `failed` key is the signal there. |
| `greenwave-status JOB_ID` | `--json` | Query `GET /api/results/{job_id}/greenwave-status` (`viewer`+) to show the latest WaiverDB waiver state for each of the job's configured waiver testcases — `[waived] <testcase> (waiver #<id>, by <username>, <timestamp>)` or `[unwaived] <testcase>`. Requires Greenwave enabled on the server (`400` when disabled) and `waiver` metadata attached to the job (`422`); upstream WaiverDB failures return a redacted `502` detail. Use it before and after a `push --plugin greenwave` to confirm what is already waived. |
| `delete [JOB_ID ...]` | `--all`, `--confirm` | Delete jobs and related data. `--all` requires `--confirm`. |

Sparse field paths include `result.summary`, `result.failed_count`, `result.failures.test_name`, `result.failures.classification`, `result.failures.details`, `result.failures.reviewed`, `result.failures.reviewed_by`, `result.failures.reviewed_at`, `result.incomplete_count`, `metadata`, `child_metadata`, and `waiver`. The `result.failures.*` paths project the top-level failures list only; ask for `result.child_job_analyses` to see child-job failures. Unknown paths are rejected with HTTP 400, so run `rootcoz results fields` first.

> **Note:** Pass `--child-job` before `--child-build`. The CLI validates the pair and rejects a build number with no job name, because the client drops `child_build_number` when `--child-job` is absent — an unpaired `--child-build` would otherwise be applied unscoped and silently. `results set-tracked-in` is included in that validation.

7. **Query failure history.** `rootcoz history ...`

| Command | Flags | Purpose |
| --- | --- | --- |
| `test TEST_NAME` | `--limit`/`-l` (20), `--job-name`/`-j`, `--exclude-job-id` | Total runs, passes, skipped count (when non-zero), failures, failure rate, consecutive failure streak, last classification, recent runs, and comments for one test. `--job-name` matches both top-level and child job names. |
| `search` | `--signature`/`-s` (required), `--exclude-job-id` | Other tests that failed with the same error signature. |
| `stats JOB_NAME` | `--exclude-job-id` | Aggregate failure rate and most common failures for a top-level or child job name. |
| `failures` | `--limit`/`-l` (50), `--offset`/`-o` (0), `--search`/`-s`, `--classification`/`-c`, `--job-name`/`-j` | Paginated failure list. `--job-name` and `--search` match both top-level and child job names. |

8. **Classify failures and discuss them.**

| Command | Flags | Purpose |
| --- | --- | --- |
| `rootcoz classify TEST_NAME` | `--type`/`-t` (required: `FLAKY`, `REGRESSION`, `INFRASTRUCTURE`, `KNOWN_BUG`, `INTERMITTENT`), `--job-id` (required), `--reason`/`-r`, `--job-name`/`-j`, `--references`, `--child-job`, `--child-build` | Record a classification. |
| `rootcoz classifications list` | `--job-id`, `--test-name`/`-t`, `--type`/`-c`, `--job-name`/`-j`, `--parent-job-name` | Existing classifications, including carried-forward provenance (`is_carried_forward`) and v1/v2 error signatures (`error_signature`, `error_signature_v2`) in table and `--json` output. |
| `rootcoz comments list JOB_ID` | — | Comments on a job. |
| `rootcoz comments add JOB_ID` | `--test`/`-t`, `--message`/`-m`, `--child-job`, `--child-build` | Add a comment. |
| `rootcoz comments delete JOB_ID COMMENT_ID` | — | Remove a comment. |
| `rootcoz override-classification JOB_ID` | `--test`/`-t`, `--classification`/`-c` (`CODE ISSUE`, `PRODUCT BUG`, `INFRASTRUCTURE`), `--child-job`, `--child-build` | Correct the classification. |
| `rootcoz override-pattern JOB_ID` | `--test`/`-t`, `--pattern`/`-p` (`NEW`, `REGRESSION`, `FLAKY`, `INTERMITTENT`, `KNOWN_BUG`, `PERSISTENT`), `--child-job`, `--child-build` | Correct the failure pattern. |
| `rootcoz analyze-comment-intent COMMENT` | `--job-id`, `--ai-provider`, `--ai-model` | Ask AI whether a comment implies the failure was reviewed. |
| `rootcoz mentionable-users` | — | Usernames valid for `@mentions`. |
| `rootcoz mentions` | `--limit`/`-l` (50), `--offset`/`-o`, `--unread` | Your mentions across all reports. |
| `rootcoz mentions-mark-read` | `--ids` (comma-separated) | Mark specific mentions read. |
| `rootcoz mentions-mark-all-read` | — | Mark everything read. |

9. **Look up and re-analyze single failures.** `rootcoz failure ...`

| Command | Purpose |
| --- | --- |
| `failure show FAILURE_UUID` | Job, test, error, classification, and details for one failure, plus the peer debate status, per-peer failure causes, and turn warnings when peer analysis ran. |
| `failure re-analyze FAILURE_UUID` | Re-run analysis for just that failure. |

10. **Manage job metadata.** `rootcoz metadata ...`

| Command | Flags | Purpose |
| --- | --- | --- |
| `list` | `--team`, `--tier`, `--version`, `--label`/`-l` (repeatable) | Filtered metadata rows. |
| `get JOB_NAME` | — | Metadata for one job. |
| `set JOB_NAME` | `--team`, `--tier`, `--version`, `--label`/`-l` (repeatable) | Create or update. |
| `delete JOB_NAME` | — | Remove metadata. |
| `import FILE` | — | Bulk load a JSON or YAML array of `{job_name, team, tier, version, labels}`. |
| `rules` | — | Auto-assignment rules and their source file. |
| `preview JOB_NAME` | — | What the rules would assign to a job name. |
| `options` | `--json` | Distinct `teams`, `tiers`, `versions`, and `labels` across per-analysis and job-level metadata (`GET /api/filters/metadata-options`). |

11. **Create follow-up issues.**

| Command | Flags | Purpose |
| --- | --- | --- |
| `rootcoz capabilities` | — | Whether the server can create GitHub issues, GitLab issues, and Jira bugs, open PRs/MRs (`llm_assisted_fix_enabled`), plus `issue_attachments` limits, allowed MIME types, and per-entry availability. |
| `rootcoz jira-projects` | `--query` | Available Jira projects, as seen by your saved Jira credential. |
| `rootcoz jira-security-levels PROJECT_KEY` | — | Security levels for a project, as seen by your saved Jira credential. |
| `rootcoz preview-issue JOB_ID` | `--test`/`-t`, `--type` `github`, `gitlab`, or `jira`, `--child-job`, `--child-build`, `--include-links`, `--ai-provider`, `--ai-model`, `--github-repo-url`, `--gitlab-repo-url`, `--jira-project-key`, `--jira-security-level`, `--issue-prompt` | Render issue title, body, and similar issues without creating anything. |
| `rootcoz get-issue-prompt JOB_ID` | — | The issue prompt attached to the job — the stored `issue_prompt` or `.rootcoz/ROOTCOZ_ISSUE_PROMPT.md` from `issue_repo_url` (when set) or the tests repo. |
| `rootcoz get-pr-prompt JOB_ID` | — | The PR/MR creation prompt attached to the job — the stored `pr_prompt` or `.rootcoz/ROOTCOZ_PR_PROMPT.md` from `tests_repo_url` or configured `fix_target_repos`. |
| `rootcoz create-issue JOB_ID` | `--test`/`-t`, `--type` `github`, `gitlab`, or `jira`, `--title`, `--body`, `--child-job`, `--child-build`, `--github-repo-url`, `--gitlab-repo-url`, `--jira-project-key`, `--jira-security-level`, `--jira-issue-type` default `Bug`, repeatable `--attach PATH`, `--json` | Create a GitHub issue via `create-github-issue`, a GitLab issue via `create-gitlab-issue`, or a Jira bug via `create-jira-bug`, optionally attaching up to 3 local files. |
| `rootcoz propose-chat-issue` | `--target` `github`, `gitlab`, or `jira`, `--title`, `--body`, `--repo`, `--job-id`, `--jira-project-key`, `--jira-security-level`, `--jira-issue-type` default `Bug`, repeatable `--attach PATH`, `--json` | Draft the issue and print the confirmation id, confirmation code, ordered attachment manifest, and shell-quoted `create-chat-issue` command that redeems them. Files nothing and stores no attachment bytes. The repo, run, project, and ordered file manifest named here belong to the draft. |
| `rootcoz create-chat-issue` | `--target` `github`, `gitlab`, or `jira`, `--confirmation-id`, `--confirmation-code`, `--title`, `--body`, `--repo`, `--job-id`, `--jira-project-key`, `--jira-security-level`, `--jira-issue-type` default `Bug`, repeatable `--attach PATH`, `--json` | File the issue drafted by `propose-chat-issue`, rereading each `--attach` path and verifying the exact approved bytes, names, count, and order before filing. Exposes **no** token flags. |
| `rootcoz propose-chat-pr` | `--target` `github` or `gitlab`, `--head-branch`, `--title`, `--body`, exactly one of `--changes-file PATH` or `--changes-json` (a JSON list of 1–30 file change objects: `modify` with exact-match `hunks`, `create` with `content`, or `delete`), optional `--repo`, `--base-branch`, `--commit-message`, `--draft`/`--no-draft` (default draft), `--use-fork`/`--no-use-fork`, `--fork-repo`, `--job-id`, `--json` | Draft the pull request or merge request and print the confirmation id, confirmation code, the resolved target/head repositories and branches, and the unified diff. Pushes nothing — the same two-step confirmation as the chat flow, from the terminal. Strictly rejects (`403`, `repo_not_in_fix_target_repos`) any target repository outside the effective `fix_target_repos` set for all callers including admins. Exposes **no** token flags. |
| `rootcoz get-chat-pr-draft CONFIRMATION_ID` | `--json` | Fetch the owning caller's PR/MR draft metadata (`status`, target, resolved repositories and branches, confirmation id, confirmation code while `pending`, and title) and unified diff. |
| `rootcoz create-chat-pr` | `--target`, `--head-branch`, `--confirmation-id`, `--confirmation-code`, `--title`, `--body`, optional `--repo`, `--base-branch`, `--commit-message`, `--draft`/`--no-draft`, `--use-fork`/`--no-use-fork`, `--fork-repo`, `--job-id`, `--json` | Commit the approved changes on a new branch and open the PR/MR drafted by `propose-chat-pr`, repeating the exact approved target, repo, branch, title, body, and `--job-id` (when proposed with one). Re-checks the effective `fix_target_repos` allowlist at create time for all callers including admins (`403`, `repo_not_in_fix_target_repos`). Exposes **no** token flags. |
| `rootcoz feedback-create` | `--title`, `--body`, repeatable `--label`, repeatable `--attach PATH`, `--json` | Create a feedback GitHub issue in `FEEDBACK_REPO_URL`. Direct text carries no preview token so the server records `ai_used=false`; an unmodified preview body retains its signed AI provenance. Exposes **no** token flags. |
| `rootcoz download-attachment ID` | `--output`/`-o PATH`, `--json` | Download an authorized issue attachment by UUID to `PATH` via atomic `.part` staging, or pass `-o -` to stream raw binary bytes to stdout with no status line. |
| `rootcoz delete-attachment ATTACHMENT_ID` | `--force`/`-f`, `--json` | Delete a stored issue attachment by UUID as the uploader or `admin`, freeing per-run and per-owner quota. Prompts for confirmation unless you pass `--force`. |
| `rootcoz validate-token github\|gitlab\|jira` | `--token` hidden prompt, `--email` | Check a tracker token before using it. A `gitlab` value is checked against the server's `GITLAB_URL` (honouring `GITLAB_SSL_VERIFY`); a server without a `GITLAB_URL` reports the token as invalid. An ATOA-prefixed Jira value is validated as a service account against the scoped Atlassian gateway using the server's `atlassian_oauth_client_id`; an ATST-prefixed value is sent as Bearer to the same gateway with no exchange. |
| `rootcoz ai-models` | `--provider`/`-p` | Model IDs per provider, with credential sources and a `session` column `yes`, `no`, or `unknown` that says whether the sidecar can open a chat session with that ID. |

`jira-projects`, `jira-security-levels`, `preview-issue`, `create-issue`, `propose-chat-issue`, `create-chat-issue`, `get-pr-prompt`, `propose-chat-pr`, `get-chat-pr-draft`, `create-chat-pr`, and `feedback-create` expose **no tracker token flags**. Every write uses the caller's saved account token from `Settings` -> `Tracker Tokens`. A `jira_token`, `jira_email`, or `jira_sa_token` key left in an old `config.toml` profile is ignored, and passing removed token flags fails at argument parsing instead of being dropped silently.

Repeatable `--attach PATH` reads regular non-symlink local files up to 3 files, 5 MiB each, and 10 MiB total. Missing, unreadable, symlinked, or oversized paths print the path, exit `1`, and send no HTTP request. Browser chat and AI chat tools cannot upload local files because chat has no local byte-approval flow, as `--help` notes on `--attach`; `propose-chat-issue` and `create-chat-issue` provide that terminal consent path, and changing a file on disk after `propose-chat-issue` fails with `400` and exits `1` until you propose again. When an issue is created, including when Jira native upload falls back to `fallback_only` hosted links or reports `native_outcome_unknown`, the CLI prints the issue URL and warning not to rerun create and exits `0`. Local or API errors exit `1`, printing a duplicate-filing warning first when a `502` or `504` timeout or post-create error leaves the tracker outcome uncertain.

12. **Push to exporters.**

| Command | Flags | Purpose |
| --- | --- | --- |
| `rootcoz exporters` | — | Available exporter plugins and their enabled state. |
| `rootcoz push JOB_ID` | `--plugin`/`-p` (required), `--child-job-name`, `--child-build-number`, `--testcase` (repeatable), `--waiver-comment`, `--json` | Push results through a named exporter plugin (`reportportal`, `datadog`, `greenwave`). Exits `1` when the push reports an error, also when only some items failed and with `--json`; a job without failures is such an error for `reportportal` and `greenwave`, while `datadog` only resets the metrics then, and exits `1` only when that request fails. For `greenwave` the job itself must carry `waiver` metadata from analysis (`422` when it does not), and the server must have `ENABLE_GREENWAVE=true` with a selected `greenwave_auth_mode` (`400` when disabled or not configured). `--testcase` is repeatable — `rootcoz push JOB_ID --plugin greenwave --testcase ci.tier-1.smoke --testcase ci.tier-1.integration` waives a subset of the job's `waiver.testcases`: entries are sanitized as gating identifiers, deduplicated preserving first-occurrence order, capped at 50 distinct testcases per push (`422` beyond), and every entry must come from `job.waiver.testcases` (`422` otherwise); omit the flags to waive all of the job's configured testcases. Each accepted testcase gets its own waiver; the response `details` report `testcases`, `waived_testcases`, `failed_testcases`, and `waiver_ids` (plus the singular `testcase` when exactly one was pushed), and a partial failure keeps the accepted `waiver_ids` so a retry resubmits only the `failed_testcases`. `--waiver-comment` is the optional additional WaiverDB comment: the server always includes the admin-generated comment rendered from the `GREENWAVE_DEFAULT_WAIVER_COMMENT` template (`{reviewed_by}`, `{waived_by}`, `{report_url}`, `{classification}`, `{job_name}`, `{build_number}`), and a non-blank value is appended on a new line at its end — it never replaces the admin-generated comment. When the flag is omitted, the CLI falls back to `greenwave_waiver_comment` from `config.toml` as the additional comment; passing explicit blank (`--waiver-comment ""`) suppresses that config value and sends only the admin-generated comment. Review is the sole waiver gate — every failure in scope must be reviewed, by a human or auto-reviewed by `rootcoz-ai` (`409` otherwise). Use `rootcoz results greenwave-status JOB_ID` to check each testcase's current waiver state first. When the server selects `greenwave_auth_mode = sso`, `greenwave` cannot be pushed from the CLI: that mode needs the caller's active browser Red Hat SSO session, so use the report page's `Push to Greenwave` button instead. |
| `rootcoz push-reportportal JOB_ID` | `--child-job-name`, `--child-build-number` | Report Portal shortcut; `push-rp` is a hidden alias. Same exit codes as `rootcoz push`. |
| `rootcoz release` | `--json` | Latest GitHub release, the running server version, and whether an update is available. |

13. **Chat with the analysis.**

| Command | Flags | Purpose |
| --- | --- | --- |
| `rootcoz chat init JOB_ID` | `--provider`/`-p`, `--model`/`-m` (both required), `--thinking-level`, `--server-credentials` | Start a job-scoped chat and wait up to ten minutes for its workspace and session to be ready. |
| `rootcoz chat send JOB_ID MESSAGE` | `--provider`/`-p`, `--model`/`-m`, `--server-credentials` | Send a message and wait up to ten minutes for the reply; a message sent while the workspace is being prepared answers `425` naming the phase. A turn the server accepted with a recorded error prints its reply followed by a `Note: This reply may be incomplete — the AI provider reported: …` line, the same notice `rootcoz chat history` shows as a `[SYSTEM]` row. Exits with `1` when the answer failed, was aborted or did not arrive in time; with `--json` it returns the queued message without waiting. |
| `rootcoz chat history JOB_ID` | `--limit`/`-l` (200) | Full transcript. |
| `rootcoz chat abort JOB_ID` | — | Stop the message being processed. |
| `rootcoz chat clear JOB_ID` | — | Delete job chat history; refused with `425` while the workspace is being prepared. |
| `rootcoz chat close JOB_ID` | — | Signal you left the chat view. |
| `rootcoz admin-chat init` | `--provider`/`-p`, `--model`/`-m` (both required), `--thinking-level`, `--server-credentials` | Start a server-wide admin chat. |
| `rootcoz admin-chat send MESSAGE` | `--provider`/`-p`, `--model`/`-m`, `--server-credentials` | Ask a cross-job question; waits up to two minutes. A warned turn prints the same `Note:` line as `chat send`, and the exit codes are the same. |
| `rootcoz admin-chat history` | `--limit`/`-l` (200) | Admin transcript. |
| `rootcoz admin-chat clear` | — | Clear admin history and saved artifacts. |
| `rootcoz admin-chat save-artifact HTML_FILE` | `--filename`/`-f` | Upload a local HTML report. |
| `rootcoz admin-chat download-artifact ARTIFACT_ID` | `--output`/`-o` | Download an artifact; without `-o` it writes `report-<id>.html`, where `<id>` is the first eight characters of the artifact id. |

See [Use Server Chat for Cross-Job Analysis](use-server-chat-for-cross-job-analysis.html) for prompt patterns and artifact behaviour.

14. **Run analytics reports.** `rootcoz reports ...` — requires `admin` or `can_view_reports`.

`totals`, `overrides`, and `issues` take the same filter set:

| Option | Purpose |
| --- | --- |
| `--team`, `--tier`, `--version` | Metadata filters. |
| `--date-from`, `--date-to` | Date window as `YYYY-MM-DD`. `--from` and `--to` are accepted as the same options. |
| `--status` | Job status. |
| `--tags` | Comma-separated include list. |
| `--exclude-tags` | Comma-separated exclude list. |
| `--review-status` | `all` (or omitted) for no filter; `reviewed` (runs with at least one saved review record); `not_reviewed` (failing runs with zero reviewed failures, excluding zero-failure runs); `partially_reviewed` (failing runs with at least one reviewed and at least one unreviewed failure); `has_unreviewed` (failing runs with at least one unreviewed failure, i.e. `not_reviewed` plus `partially_reviewed`); `fully_reviewed` (failing runs where every failure is reviewed). |
| `--submitted-by` | Submitter; can repeat and matches as a case-insensitive (ASCII) substring. |
| `--analysis-state` | `submitted` or `analyzed`; without it both are reported. |
| `--test-result` | `has_failures` (any run with at least one failure, including non-completed, child-job, and console-only failures), `passed` (`completed` runs with zero failures and at least one passed test), or `no_failures` (`completed` runs with zero failures, including skipped-only and zero-test runs, while excluding non-completed runs such as `failed`, `aborted`, `running`, `pending`, `waiting`, and `timeout`); `all` or omitted applies no filter. Both `passed` and `no_failures` enforce `status=completed` across `totals`, `overrides`, and `issues`. |

`rootcoz reports totals` prints each job's passed count in the `PASSED` column alongside `FAILURES` (and includes `passed_count` per job in `--json` output).

`rootcoz reports overrides` prints human-reviewed counts, auto-reviewed counts, human AI accuracy, and error-group accuracy alongside transition groups (and includes `human_reviewed`, `auto_reviewed`, `human_ai_accuracy_pct`, `reviewed_groups`, `overridden_groups`, and `group_accuracy_pct` in `--json` output).

15. **Administer the server.** `rootcoz admin ...`

| Command | Flags | Purpose |
| --- | --- | --- |
| `component-versions` | — | Installed AI-sidecar component versions. |
| `server-status` | — | Live server status: disk (filesystem usage of the data directory plus database, transcripts and logs sizes — for the transcripts also the top-level `.jsonl` file count and the oldest file's age, shown as `(N files, oldest <age>)`), CPU (process percent and cgroup quota — the cores, `no CPU quota (unlimited)` when `cpu.max` says `max`, or `quota unknown` when it cannot be read), memory (RSS, usage against `memory.max`, working set and its share of the limit, with the same set/unlimited/unknown distinction), process (version, commit, uptime, PID, restarts, worst event-loop stall in the last minute), database size and row counts, sidecar reachability and model counts, activity (analyses running with their elapsed time, chat turns in flight, SSE clients), the health monitor's state (`enabled`/`disabled`, its interval and how long ago it last sampled, plus one line per firing condition), and the derived warnings. A block the server cannot read prints `unavailable` with the reason instead of a zero. |
| `token-usage` | `--period` (`today`, `week`, `month`, `all`), `--start-date`, `--end-date`, `--provider`, `--model`, `--call-type`, `--credential-source` (`server`, `user`, `unknown`), `--username`, `--search`, `--group-by` (`provider`, `model`, `call_type`, `credential_source`, `user`, `day`, `week`, `month`, `job`), `--job-id`, `--format` (`table`, `json`, `csv`) | AI token usage and cost (includes `Cache hit`, `share`, and readable job names). No filters prints the summary dashboard. |
| `transcripts list` | `--job` (filter to one run), `--format` (`table`, `json`) | Recorded AI session transcripts (redacted JSONL) with per-session context. Admin only. |
| `transcripts show SESSION_ID` | `--output`/`-o` FILE | Download one transcript JSONL. Admin only. |
| `audit list` | `--actor`, `--action` (repeatable), `--target-type`, `--target-id`, `--outcome`, `--q`, `--since`, `--until`, `--limit` (50, max 500), `--offset` | Recorded audit events, newest first. Prints time, actor, action, target, and outcome, then the match count. `--actor` is case-insensitive and exact; `--q` searches event details; `--since`/`--until` take ISO 8601 timestamps (a date-only value means a UTC day, a timestamp without an offset is read as UTC). Admin only. |
| `audit actions` | — | Every recorded action id with its event count, last-seen timestamp, and display label. Admin only. |
| `audit verify` | `--limit` (verify only the newest N events) | Recompute the tamper-evidence hash chain. Prints `Audit chain OK: N event(s) verified`, or the first broken event id and exits `1`. Rows written before the chain existed are reported as skipped, not broken, and a chain whose head was removed by retention pruning is reported as truncated (still exit `0` — a pruned boundary is not a break). `--json` prints the full result and still exits `1` on a broken chain. Admin only. |
| `audit export` | `--format` (`json`, `csv`), `--output`/`-o` (file, or `-` for stdout), plus the `audit list` filters | Stream the whole matching set to a file or stdout — uncapped, unlike `audit list`. This is how evidence is retained before retention pruning deletes it, which is why both hash columns travel with it. CSV columns: `id, created_at, actor, actor_role, is_admin, action, target_type, target_id, outcome, request_ip, details, hash_version, prev_hash, entry_hash, hash_payload`; `sha256(hash_payload + prev_hash) == entry_hash` verifies a row offline, and a text cell starting with `'`, `=`, `+`, `-`, `@`, a tab or a CR carries one leading `'` escape (remove exactly one to recover the stored value). A row with no `hash_payload` is not verifiable — never treat it as verified. Admin only. |
| `retention preview` | `--retention-days`, `--max-rows`, `--json` | Dry run: how many analysed jobs `results_retention_days` / `results_max_rows` would delete right now, the affected window, and the per-table row counts. Deletes **nothing** and writes no audit row. An omitted bound uses the server's stored setting, so `--retention-days 30` answers "what would 30 days delete?" before you save it. Admin only. |
| `db-backup` | `-o`/`--output PATH` | Stream a WAL-safe, `gzip`-compressed SQLite database backup from `GET /api/admin/db-backup`. Defaults to `rootcoz-results-<timestamp>.db.gz` in the current directory. File targets write via a unique atomic `.part` staging file and verify `X-Backup-SHA256` (fail-closed if missing, invalid, or mismatched) before renaming into place; `-` streams directly to stdout and verifies `X-Backup-SHA256` at EOF (exiting non-zero on mismatch after bytes have been written). Example: `rootcoz admin db-backup -o backup.db.gz`. Admin only. |
| `db-backup destinations` | `--json` | List registered backup destination plugins and their current configuration status (`GET /api/admin/db-backup/destinations`). Admin only. |
| `db-backup status` | `--json` | Show scheduled DB backup configuration, next scheduled UTC run preview, last run status, and failure counters (`GET /api/admin/db-backup/status`). Admin only. |
| `db-backup test-destination` | `--destination NAME`, `--dir PATH`, `--json` | Probe the configured (or overridden) backup destination for reachability and writability (`POST /api/admin/db-backup/test-destination`). Admin only. |
| `db-backup run` | `--json` | Trigger an immediate two-phase DB backup to the active destination plugin (`POST /api/admin/db-backup/run`). Admin only. |
| `db-backup list` | `--json` | List verified DB backup archives stored at the active destination (`GET /api/admin/db-backup/files`). Admin only. |
| `db-backup download FILENAME` | `-o`/`--output PATH` | Download one stored backup archive from the active destination (`GET /api/admin/db-backup/files/{filename}`). Defaults to `./<FILENAME>`, or `-` for stdout. Admin only. |
| `db-backup delete FILENAME` | `--yes`/`-y`, `--json` | Delete one stored backup archive from the active destination (`DELETE /api/admin/db-backup/files/{filename}`). Admin only. |
| `users list` | `--limit` (1–500), `--offset`, `--query` (case-insensitive username substring) | Users, roles, grants and account state. The table always ends with `Showing 1–25 of 137 user(s)`, so a page never looks like the whole list; without `--limit` every user is returned. |
| `users create USERNAME` | `--role` (required), `--can-view-reports`/`--no-can-view-reports`, `--can-use-server-providers`/`--no-can-use-server-providers` | Create a user; the API key is shown once. |
| `users delete USERNAME` | `--force`/`-f` | Delete a user without the confirmation prompt. |
| `users rotate-key USERNAME` | — | Issue a new key for a user. |
| `users unlock USERNAME` | — | Clear a lockout (and its consecutive-failure counter). Records `admin.user_unlock`. |
| `users disable USERNAME` | — | Disable an account without deleting it. Records `admin.user_disabled`. |
| `users enable USERNAME` | — | Re-enable a previously disabled account. Records `admin.user_enabled`. |
| `users change-role USERNAME ROLE` | — | Change role. Promoting to `admin` issues a key. |
| `users set-can-view-reports USERNAME VALUE` | — | Grant or revoke report access. `VALUE` accepts `true`/`false`, `1`/`0`, `yes`/`no`, `on`/`off`. |
| `users set-can-use-server-providers USERNAME VALUE` | — | Grant or revoke server AI credentials. |
| `users pending` | — | Registrations awaiting approval. |
| `users approve USERNAME` | `--can-use-server-providers`/`--no-can-use-server-providers` | Approve a registration. |
| `users reject USERNAME` | — | Reject a registration. |
| `settings list` | `--category`/`-c`, `--reveal` | Current values, sources, and categories, e.g. `rootcoz admin settings list --category Analysis` shows `max_concurrent_analyses`. Values are masked unless `--reveal`. |
| `settings set KEY VALUE` | — | Persist a server setting, e.g. `rootcoz admin settings set max_concurrent_analyses 5`. |
| `settings history` | `--key`/`-k`, `--limit`/`-l` (50) | Change log. |
| `settings reset KEY` | — | Drop the DB override and fall back to env or default. |
| `settings test INTEGRATION` | — | Test a connection (`jenkins`, `jira`, `github`, `gitlab`, `reportportal`, `datadog`, `greenwave`, `prow`) with the current effective settings; prints `OK`/`FAILED` plus per-detail lines and exits `1` on failure. The `greenwave` test exercises the selected auth mode and reports it. Admin only. |
| `settings export` | `--include-sensitive`, `--output`/`-o` | Write the DB-stored settings to a JSON document (stdout without `--output`). Secrets are excluded unless `--include-sensitive`; without it, embedded credentials (repo `@token`s, URL userinfo) are stripped from the export. An `--output` file is written with owner-only `0600` permissions. |
| `settings import` | `--input`/`-i` (required), `--dry-run` | Apply an export document. Validated and atomic (single transaction); prints a per-setting diff with credentials masked. `--dry-run` validates and shows the diff without applying. |
| `support-chat config` | — | Support Chat availability: enabled state, provider, model, and write mode. Admin only. |
| `support-chat init` | — | Start the Support Chat session. Admin only. |
| `support-chat send MESSAGE` | — | Send a message and wait up to two minutes for the reply. Same exit codes as `chat send`. Admin only. |
| `support-chat history` | `--limit`/`-l` (200) | Support Chat transcript. Admin only. |
| `support-chat abort` | — | Stop the in-flight Support Chat turn. Admin only. |
| `support-chat clear` | — | Clear the Support Chat history and its pending proposals (mirrors `admin-chat clear`). Admin only. |
| `support-chat proposals` | — | List your setting proposals with status and expiry. Admin only. |
| `support-chat apply PROPOSAL_ID` | — | Apply one proposal; a stale snapshot is refused with `409`. Admin only. |
| `support-chat cancel PROPOSAL_ID` | — | Cancel one proposal. Admin only. |
| `tag-facets list` | `--json` | List configured tag facets with per-option match counts and any missing tags (`GET /api/filters/facets`). Viewer-accessible equivalent: `rootcoz filters facets`. |
| `tag-facets set SPEC` | `--json` | Replace `tag_facets` from an inline JSON array or `@path/to/facets.json` (validates schema and live job tags). |
| `tag-facets reset` | `--json` | Drop the `tag_facets` DB override and fall back to env/default. |
| `models refresh` | — | Re-read the model list from the sidecar. |
| `models free-list` | — | List admin-declared free provider+model pairs. |
| `models free-add` | `--provider`, `--model` | Declare one provider+model pair as free (validated against the catalog). |
| `models free-remove` | `--provider`, `--model` | Remove one pair from the free list. |
| `server-providers list` | — | Server provider key state, key-scoped flag, and per-model selection. |
| `server-providers add` | `--provider`, `--api-key`, `--verification-model` | Add a server provider key (verified with a real sidecar turn before storing; the key-scoped model listing is captured). |
| `server-providers rotate-key` | `--provider`, `--api-key`, `--verification-model` | Replace a key (re-verified first; the key-scoped listing is re-captured). |
| `server-providers refresh-models` | `--provider` | Re-run key-scoped discovery with the stored key — picks up permission drift without re-entering the key. |
| `server-providers store-deployment-key` | `--provider`, `--model` | Promote the deployment credential the server already resolves for the provider (manifest env reference or ambient `<PROVIDER_ID>_API_KEY`) into the encrypted store, verified with a real sidecar turn first — no key is passed. |
| `server-providers models` | `--provider`, `--models`, `--free` | Set the provider's exposed models; comma-separated ids passed verbatim (real ids may end in `:free`). `--free` lists the free subset (free implies included; entries not in `--models` are auto-included). Models not listed are deselected. |
| `server-providers remove` | `--provider` | Remove the key, selection, and free pairs. |

See [Managing Users and Server Settings](manage-users-and-server-settings.html) for what these settings mean.

## Advanced Usage

- `rootcoz results show JOB_ID --fields "result.summary,result.failures.test_name,result.failures.classification"` returns only what a report needs, which keeps large results cheap to poll.
- `rootcoz results full JOB_ID --json` returns the complete picture in one call — failures with review state and effective classifications joined server-side, a precomputed summary, a paginated `tests` page, comments, and tracked-in links. Its `--status`/`--child-job`/`--child-build`/`--offset`/`--limit` flags page the `tests` section.
- `rootcoz results full id1 id2 id3 --json` reads several jobs in **one** request and returns `{jobs, missing, forbidden}`: `missing` names the ids that are not stored (the call still succeeds), and each job in `jobs` is the single-job rendering minus the tests section. `--job-ids a,b,c` is the comma form and `--job-ids a --job-ids b` appends; positionals are never comma-split, so an id that itself contains a comma is passed positionally (`rootcoz results full 'a,b'`). Because the batch returns no tests section, `--status`/`--child-job`/`--child-build`/`--offset`/`--limit` are refused when more than one id is named — use `rootcoz results tests JOB_ID` instead.
- `rootcoz admin audit list --since 2026-04-01T00:00:00Z --action admin.job_delete --action user.job_delete --json` reads back who deleted what this month, in one call.
- `rootcoz admin audit export --format csv --output audit-q2.csv --since 2026-04-01 --until 2026-06-30` snapshots a quarter of evidence before retention prunes it, and `rootcoz admin audit verify` proves the stored chain has not been edited.
- `rootcoz admin db-backup -o backup.db.gz` downloads a consistent, `gzip`-compressed SQLite backup through an atomic `.part` write and verifies its `X-Backup-SHA256` checksum before moving it into place.
- `rootcoz admin token-usage --group-by model --format csv > usage.csv` is the only command with a first-class CSV mode; everything else uses `--json`.
- `rootcoz --server staging` switches servers without editing any file, and `rootcoz config servers` shows which name maps to which URL.
- `rootcoz analyze --source file -f results.xml` works with no Jenkins or Prow access at all.
- `rootcoz auth ai-keys set claude --model <MODEL_ID> --stdin` reads the key from a pipe, so it never lands in shell history or a CI log.

## Troubleshooting

- `Error: No server specified.`  
  Pass `--server NAME` or `URL`, set `ROOTCOZ_SERVER`, or add a `[default]` server to `~/.config/rootcoz/config.toml`.
- `Error: Server 'name' not found in config.`  
  The `--server` value was treated as a config name and no `[servers.name]` entry exists. Run `rootcoz config servers`, or pass a full `http://` or `https://` URL to bypass the config lookup.
- `Error: 401` or a hint to use `--api-key`.  
  No credentials reached the server. Set `ROOTCOZ_API_KEY`, add `api_key` to the server entry, or pass `--api-key`.
- `Error: 403` and a hint about the allow list or a higher role.  
  Your account is not approved, or your role is too low for that action. An admin can fix this with `rootcoz admin users approve USERNAME` or `rootcoz admin users change-role USERNAME operator`.
- `rootcoz config show` prints `No config file found`.  
  That is normal on a fresh machine. `rootcoz config show` prints the exact `mkdir` and heredoc needed to create one.
- `rootcoz results show JOB_ID --fields ...` returns HTTP 400.  
  The path is not on the allowlist. Run `rootcoz results fields` and copy the path exactly.
- `--child-build requires --child-job`.  
  Pass both flags together; there is no way to target a child build without naming its job.
- A `push` reports every test under `defaulted`.  
  None of the failures had a classification to map, so they were pushed as `TO INVESTIGATE`; an analysis with none at all is named as `none`. Re-analyze the jobs first. A test that never reached the launch is named under `errors` instead.

## Related Pages

- [Automating Common Tasks with the CLI](automate-common-tasks-with-the-cli.html)
- [Quickstart](quickstart.html)
- [Configuration Reference](configuration-reference.html)
- [API Endpoint Reference](api-reference.html)
- [Reviewing and Classifying Failures](review-and-classify-failures.html)
- [Exploring History and Reports](explore-history-and-reports.html)
