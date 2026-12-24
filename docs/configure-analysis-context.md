# Configuring Analysis Context

RootCoz's analysis quality comes from what you give it: the repository that owns the failing tests, any additional repositories the failure touches, the AI models that review each other, the tracker it searches for duplicates, and the build artifacts it reads. This page covers those inputs, plus the per-project `.rootcoz/` files a repository can ship to teach RootCoz about itself.

## Prerequisites

- You can submit analyses, so your role is `operator` or `admin`.
- A reachable clone URL for the tests repository. Only `https://` and `git://` URLs are accepted.
- For a private tests repository, a token with read access to it.
- For Jira search, a Jira URL, project key, and credentials that can read the project.
- For per-project customization, write access to the repository that holds the `.rootcoz/` files.

## Quick Example

In `New Analysis`, fill the `Source Repositories` section:

| Field | Value |
| --- | --- |
| `Tests Repo URL` | `https://github.com/org/my-tests` |
| `Ref / Branch` | `main` |
| `Analysis Repos` | Two rows, one per repository: `Name` `api` with `URL` `https://github.com/org/api`, and `Name` `web` with `URL` `https://github.com/org/web` |
| `Fix Target Repos` | Optional rows for repositories allowed as PR/MR targets (cloned only for chat and `LLM-Assisted Fix`, not during analysis), such as `Name` `quarantine` with `URL` `https://github.com/org/quarantine`, plus the `Include analysis repos as fix target repos` checkbox (`fix_target_include_analysis_repos`, default `false`); the run's tests repository is always an allowed PR/MR target |

`Analysis Repos` and `Fix Target Repos` are lists of inputs, not a single string: click `Add Repository` once per extra repository and fill the `Name`, `URL`, and optional `Ref` fields on that row (a repository may appear in both lists). The comma-separated `name:url` spelling belongs to the `analysis_repos` (deprecated alias `additional_repos`) and `fix_target_repos` server settings and the CLI `--analysis-repo` / `--fix-target-repo` flags, not to this form.

This clones the tests repository plus both extra repositories into the analysis workspace and tells the AI that all three are available to read.

## Step-by-Step

1. **Point RootCoz at the tests repository.**

   `Tests Repo URL` is the repository that owns the failing tests — usually a test repository rather than the product repository. `Ref / Branch` pins the checkout; leave it empty to use the remote default branch. RootCoz clones with a shallow history bounded by `analysis_clone_depth` (default `1` — Git's `depth` is a graph depth rather than a commit count, so deeper values on merge-heavy histories pull many commits), using `--filter=blob:none` partial cloning whenever a full-history fallback is needed (with automatic fallback when a remote does not support partial-clone filtering) while bounded shallow clones retain blobs for the requested depth so raised depths remain usable offline after credential scrubbing. The ref may be a branch, a tag or a full 40-character commit id; the clone is then exposed to the AI as a readable resource.

   The field is per submission. Setting it once on the server (`tests_repo_url` in the `Repos & workspace` tab of Server Settings) makes it the default for every later submission.

   | Detail | Behaviour |
   | --- | --- |
   | URL schemes | `https://` and `git://` only |
   | Clone directory | Derived from the repository name; it must not collide with an additional repository name |
   | Files it unlocks | Any `.rootcoz/` files in that repository, which are loaded after the clone completes |

2. **Authenticate with the tests repository.**

   Private repositories need a token. There are two ways to supply one:

   | Source | Field | Notes |
   | --- | --- | --- |
   | Per submission | `tests_repo_token` on the request | Encrypted at rest with the rest of the job parameters |
   | Server default | `tests_repo_token` in the `Repos & workspace` tab in Server Settings | A database override wins over the environment variable |

   Additional repositories use their own per-repository token, set in the request, not in `.rootcoz/settings.json`.

   > **Note:** A token given in the request takes priority over the server setting for that job. Leave both empty for public repositories.

3. **Add repositories the failure actually touches.**

   `Analysis Repos` (`analysis_repos`, deprecated alias `additional_repos`) accepts a list of `name`, `url`, and optional `ref` entries. Each clone becomes a subdirectory of the analysis and chat workspace, and the AI is told the path and what is in it — for example that a repository contains VCS metadata it can browse.

   `Fix Target Repos` (`fix_target_repos`) uses the same `name`, `url`, and optional `ref` structure, but is **cloned only for chat and `LLM-Assisted Fix` — never during analysis**. It defines the strict server-enforced allowlist of repositories eligible for PR/MR creation (enforced on `POST /api/chat-pr/propose` and `POST /api/chat-pr` for all callers including admins). A repository may appear in both `Analysis Repos` and `Fix Target Repos`. The run's tests repository (`tests_repo_url`) is always part of the allowed set. Check **Include analysis repos as fix target repos** (`fix_target_include_analysis_repos`, default `false`) to additionally include `analysis_repos` in the allowed `fix_target_repos` set.

   Every declared analysis repository is cloned before the analysis starts — never lazily on a first lookup miss, and never trimmed to a subset to keep a job fast. `max_concurrent_repo_clones` slows the clones down, it does not drop any. A repository that fails to clone is reported in `Source Warnings` with the reason the clone failed on the report page, and the analysis continues with the rest.

   | Rule | Behaviour |
   | --- | --- |
   | `name` | Becomes the clone directory name. No slashes, no `..`, no leading dot. |
   | Reserved name | `build-artifacts` is reserved for downloaded artifacts and is rejected. |
   | Collision | A name matching the tests repository clone directory fails the job. |
   | Duplicate name | Two repositories with the same `name` are rejected — one of them would otherwise be lost. |
   | `ref` | Branch, tag, or commit. Empty means the remote default branch. |

   **Commit refs.** A **full 40-character** commit id is fetched directly by object id, so a commit that no branch or tag advertises can be obtained without cloning the whole history, bounded by `analysis_clone_depth`. An **abbreviated** id cannot be fetched from a remote — use all 40 characters. A remote that refuses object ids (or an abbreviated commit id) is retried with a blobless `--no-checkout` clone (`--filter=blob:none --no-checkout`) followed by an explicit checkout so only the target commit's blobs are transferred, falling back cleanly to an unfiltered clone if the remote rejects partial-clone filtering or promisor policy fetches. If the ref is then still absent the clone fails and **the repository's own entry names the cause** (`Commit or ref not found`), while the repository, the ref and the wrapped cause chain — the git command's class and its labelled reason — are written to the server log for an administrator. Whether an unadvertised commit can be obtained at all is the remote's policy, not RootCoz's: the fetch asks for exactly the object the ref names. Every clone is bounded by `repo_clone_timeout_seconds`: fetch, clone, and checkout each run in their own process group and are killed as a group at the deadline, so a remote that accepts and then never answers fails with a reason instead of holding the job.

   The server-side equivalents live in Server Settings: `analysis_repos` (`ANALYSIS_REPOS`, deprecated alias `additional_repos` / `ADDITIONAL_REPOS`) under `Repos & workspace`, and `fix_target_repos` (`FIX_TARGET_REPOS`) and `fix_target_include_analysis_repos` (`FIX_TARGET_INCLUDE_ANALYSIS_REPOS`, default `false`) under `AI & Workflows` → `LLM-Assisted Fix`, with repo lists stored as comma-separated `name:url` or `name:url:ref` entries or a JSON list of `{name, url, ref}` objects. `max_concurrent_repo_clones` caps how many clones run at once.

4. **Add peer AI configs for cross-model review.**

   Turn on `Enable peer review` in the `Peer Analysis` section and add one entry per peer model. Round 1 runs blind. After the orchestrator produces its initial analysis, each peer runs independently without seeing the orchestrator's classification or reasoning. Peers work from the same workspace evidence: failure details, console output, build artifacts, cloned repositories, `.rootcoz/` prompt gates, and read-only failure history.

   If all valid participants agree on the classification after Round 1, the debate reaches consensus and stops. If verdicts diverge, the orchestrator revises its analysis and starts Round 2. From Round 2 onward, each peer receives the orchestrator's analysis and the other peers' previous-round assessments. A peer can also explicitly disagree (`agrees: false`) on factual, timeline, or root-cause errors even when the classification label matches. That disagreement triggers another revision round, up to `peer_analysis_max_rounds`.

   Each peer review call and orchestrator revision call retries once on recoverable transient errors, empty responses, or unparseable output (bounded by the call timeout budget, failing fast on authentication, grant, or session-refusal errors) before excluding the peer from consensus or keeping the prior orchestrator analysis.

   | Field | Server setting | Default |
   | --- | --- | --- |
   | Peer list | `peer_ai_configs`, stored as `provider:model[:thinking=level],...` | empty (no peers) |
   | Debate rounds | `peer_analysis_max_rounds`, between 1 and 10 | 3 |

   `claude` and `gemini` are convenience aliases, not the only accepted values — as with `AI_PROVIDER`, any exact provider ID that pi-sidecar reports is accepted. Peer models cost real tokens and real wall-clock time, so start with one peer and a small round limit.

   > **Tip:** Peer models need credentials. Either they use your own stored key or the server's, depending on the `Use server credentials` permission you were granted.

5. **Turn on duplicate search for existing tickets.**

   Enable `Enable Jira search` in the `Jira Integration` section, select an auth method in Server Settings, and supply `Project Key`. While analyzing, RootCoz asks the model for three to five short `jira_search_keywords` for each `PRODUCT BUG` instead of generic words, and uses them to find existing bugs before creating a new one. The same pattern produces `tests_repo_search_keywords` for matching GitHub issues.

   **One set of keywords, two trackers.** The terms are tracker-neutral, so the same `jira_search_keywords` also drive a GitHub duplicate search: RootCoz searches the run's own repositories — the effective `TESTS_REPO_URL` plus every additional repository, GitHub URLs only — for an issue that has already been filed for this bug. That search is read-only and uses the deployment's `GITHUB_TOKEN`; no user credential is read, and an explicit `ENABLE_GITHUB_ISSUES=false` turns it off. Before building the GitHub Search query, RootCoz strips embedded URL credentials (userinfo, query strings, and fragments) from repository URLs, rejects repository slugs containing whitespace or control characters, and sanitizes keywords: embedded URL credentials are redacted, GitHub search qualifiers (such as `repo:`, `org:`, `user:`, and `is:`) and standalone boolean operators (`AND`, `OR`, `NOT`) are dropped so keywords cannot widen the search outside the configured repository, and surviving tokens carrying syntax-significant characters such as `:` or parentheses (for example `status:500` or `error:timeout`) are quoted literally. Duplicate tokens are collapsed case-insensitively and trailing tokens are dropped at whole-token boundaries so `q=` stays within GitHub's 256-character Search API limit with `repo:` and `is:issue` intact; if sanitization or the 256-character budget leaves no searchable token, the search is skipped and a warning is logged. Within an analysis run, GitHub searches are paced serially with a short inter-request interval, retry once on bounded `Retry-After` or `X-RateLimit-Reset` waits (within a per-run wait cap), and short-circuit remaining searches in the run when GitHub returns an HTTP `403`/`429` rate limit or exhausts `X-RateLimit-Remaining`, logging sanitized API error messages and allowlisted rate-limit headers without credentials. Matches land in `product_bug_report.github_matches` and are rendered under **Matching GitHub Issues** in the `Bug Report` section. They are deliberately not the same field as `code_fix.tests_repo_matches`, which answers a different question: whether there is test-side code to change. Filing is unchanged and still uses your own credential.

   | Server setting | What it controls |
   | --- | --- |
   | `enable_jira` | Whether the search runs |
   | `jira_cloud_url` | Jira Cloud site URL for the `basic` (email + API token) method |
   | `jira_server_url` | Jira Server/DC base URL for the `pat` method |
   | `atlassian_oauth_cloud_id` | Cloud ID (a plain UUID) locating the `oauth`/`atst` methods' scoped gateway — get it from `https://your-site.atlassian.net/_edge/tenant_info`; see [Configuration Reference](configuration-reference.html) |
   | `jira_project_key` | Project to search in |
   | `jira_max_results` | Maximum matches returned per search; default 5 |
   | `enable_jira_issues` | Whether new Jira bugs can be created, independently of search |

   Search is enrichment only. Creating issues still requires working credentials, and a per-user `Jira Email` and `Jira Token` lets created issues land under your name. See [Managing Your Account and Notifications](manage-account-and-notifications.html) for details.

   **Why a tracker was not searched.** Every result carries `result.tracker_search` with one record per tracker — `tracker_search.jira` and `tracker_search.github` — each with the full shape:

   | Field | Meaning |
   | --- | --- |
   | `searched` | `true` only when at least one search request actually succeeded |
   | `reason` | Why it did not search, why it searched only partially, or `""` |
   | `scope` | What was searched: GitHub repository URLs, or `[jira_project_key]` |
   | `keyword_sets` | Distinct keyword sets searched |
   | `candidates` | Raw candidates the tracker returned |
   | `matches` | Candidates that survived relevance filtering and were attached |

   `searched: true` with `candidates: 0` means *looked and found nothing*; `searched: false` with a `reason` means *could not look* — no token, no repository in scope, the tracker disabled, or every search failing. A missing `tracker_search` key means "not recorded" (a result written before this field existed, or an analysis that failed before enrichment), never "nothing found". On a deployment with no AI provider and model configured the relevance filter does not run at all, so every candidate is attached and `matches` there is "whatever the tracker returned", not "judged relevant".

6. **Collect build artifacts when text output is not enough.**

   For a Jenkins run, `Fetch build artifacts` downloads the build's artifacts into a `build-artifacts/` directory in the workspace, subject to `Max Size (MB)` (`jenkins_artifacts_max_size_mb`, default 500). For a Prow run the same toggle downloads the non-JUnit artifacts from GCS.

   The prompt tells the AI that `build-artifacts/` exists, and every classification it produces carries an `artifacts_evidence` field with file references in the form `[build-artifacts/logs/app.log]: ...`. That is how screenshots and log files become evidence in the report instead of guesswork from the JUnit XML alone.

   | Setting | Default | Notes |
   | --- | --- | --- |
   | `get_job_artifacts` | on | Runtime toggle per submission or server-wide |
   | `jenkins_artifacts_max_size_mb` | 500 | Size cap per artifact in MB (1–2048; per-request overrides cannot exceed the server setting); total extracted artifact disk usage across a build is capped at 10× this limit |

   Turn artifact collection off for large builds where the console output already tells the whole story — it is the slowest part of setting up a job.

7. **Let the repository configure itself with `.rootcoz/`.**

   Any cloned repository can carry a `.rootcoz/` directory that changes how it is analyzed:

   ```text
   <analyzed-repo>/
     .rootcoz/
       settings.json                  # Per-repo analysis settings
       ROOTCOZ_PROMPT.md              # Custom analysis instructions
       ROOTCOZ_HISTORY_PROMPT.md      # Custom history analysis instructions
       ROOTCOZ_ISSUE_PROMPT.md        # Custom issue generation prompt
      ROOTCOZ_PR_PROMPT.md           # Custom pull request / merge request prompt
       agents/                        # Project pi agents
       skills/                        # Project pi skills
       extensions/                    # Project pi extensions
   ```

   RootCoz discovers this after the tests repository is cloned. Only files under `.rootcoz/` are recognized; the old prompt filenames in the repository root are no longer supported.

8. **Use `.rootcoz/settings.json` for per-repo defaults.**

   This file is the only schema-validated file in the directory. Every key is optional, unknown keys are rejected, and secrets are not allowed.

   ```json
   {
     "ai_provider": "claude",
     "ai_model": "claude-sonnet-4",
     "ai_thinking_level": "medium",
     "ai_call_timeout": 15,
     "max_concurrent_ai_calls": 4,
     "peer_ai_configs": [
       { "ai_provider": "gemini", "ai_model": "gemini-2.5-pro", "thinking_level": "high" }
     ],
     "peer_analysis_max_rounds": 2,
     "analysis_repos": [
       { "name": "api", "url": "https://github.com/org/api", "ref": "main" }
     ],
     "fix_target_repos": [
       { "name": "product", "url": "https://gitlab.example.com/org/product", "ref": "main" }
     ],
     "fix_target_include_analysis_repos": false,
     "issue_repo_url": "https://github.com/org/product"
   }
   ```

   | Key | Type | Purpose |
   | --- | --- | --- |
   | `ai_provider` | string | Provider for this repository's analyses |
   | `ai_model` | string | Model for this repository's analyses |
   | `ai_thinking_level` | `off` \| `minimal` \| `low` \| `medium` \| `high` \| `xhigh` \| `max` | Thinking effort for reasoning models (default `off`) |
   | `ai_call_timeout` | integer > 0 | Per-call timeout, in minutes |
   | `max_concurrent_ai_calls` | integer > 0 | Parallel AI calls |
   | `peer_ai_configs` | array of `{ai_provider, ai_model, thinking_level?}` | Peer reviewers; optional `thinking_level` overrides primary `ai_thinking_level` per peer |
   | `peer_analysis_max_rounds` | integer 1–10 | Debate round limit |
   | `analysis_repos` | array of `{name, url, ref}` | Repositories to clone alongside the tests repo for analysis and chat (deprecated alias `additional_repos` is still accepted; canonical `analysis_repos` wins when both are present) |
   | `fix_target_repos` | array of `{name, url, ref}` | Repositories allowed as PR/MR targets (cloned only for chat and `LLM-Assisted Fix`, not during analysis), on GitHub or the server's configured `GITLAB_URL`; a repo may also appear in `analysis_repos` |
   | `fix_target_include_analysis_repos` | boolean | When `true`, additionally includes `analysis_repos` in the allowed `fix_target_repos` set for PR/MR creation; the run's `tests_repo_url` is always included (default `false`) |
   | `issue_repo_url` | HTTP(S) URL | Target repository for issue creation when it differs from the tests repository — e.g. a GitLab project when the tests repository is on GitHub |

   **Which AI credentials are used is decided by permission, not by a repository option.** A user holding `can_use_server_providers` may run an analysis or chat with the server's credentials or with their own key; a user without it must use their own. Admins always count as permitted. There is no setting that forces server credentials over a user's own key.

   Resolution order for every one of these keys is **request → `.rootcoz/settings.json` → server settings**, with one exception: `issue_repo_url` has no server-level equivalent, so it resolves **request → `.rootcoz/settings.json`** only, and an invalid URL fails the whole file's validation. Because the file is read from a repository you do not control, loading is deliberately strict:

   | Constraint | Behaviour |
   | --- | --- |
   | Schema | Validated against `src/rootcoz/schemas/rootcoz-settings.schema.json` |
   | Unknown or secret keys | Rejected. A `token` key anywhere in the file fails validation. |
   | Size | 256 KiB maximum |
   | Path | Must be a regular file inside the repository. Symlinks and paths escaping the repo are rejected. |
   | Invalid file | The job fails with a validation error rather than silently ignoring the file. |

   > **Warning:** Do not put credentials in this file. It is read from an untrusted clone and is not encrypted anywhere in the pipeline. Use per-repository tokens in the request or server settings instead.

9. **Write the prompt files for project-specific instructions.**

   | File | Applies to | How it is loaded |
   | --- | --- | --- |
   | `ROOTCOZ_PROMPT.md` | Failure analysis | Discovered in each cloned repository; the prompt advertises the path and the AI is instructed to open it before analyzing. |
   | `ROOTCOZ_HISTORY_PROMPT.md` | History-aware classification | Only advertised when history-aware classification is active — the job has a server URL and a bearer token. |
   | `ROOTCOZ_ISSUE_PROMPT.md` | Issue and bug generation | Fetched from `issue_repo_url` (when set) or the tests repository through the GitHub Contents API or the GitLab Repository Files API, so a repo token is needed for private repositories. |
   | `ROOTCOZ_PR_PROMPT.md` | Pull request / merge request creation | Fetched from `tests_repo_url` or configured `fix_target_repos` through the shared GitHub/GitLab fetch helper and exposed as `GET /results/{job_id}/pr-prompt` (after checking stored `pr_prompt`). In a chat workspace, RootCoz always copies the built-in base PR workflow (`src/rootcoz/agents/pr-workflow.md`) to `<workspace>/base-pr-prompt.md`, writes any per-request `pr_prompt` to `<workspace>/pr-prompt.md`, and discovers `.rootcoz/ROOTCOZ_PR_PROMPT.md` in every cloned repository (`tests_repo_url`, `analysis_repos`, `fix_target_repos`). |

   The prompt body is never inlined into the analysis prompt. RootCoz tells the AI that the file exists and requires it to read the file with its `read` tool, which keeps prompts small and lets you iterate on instructions without touching RootCoz.

   The default `test-analyzer` agent prompt ships a built-in Classification Decision Rubric (covering primary trigger over test hardening, CI runner setup & version skew, and product vs coupled platform/dependent component boundaries & regression checks), with classification boundary precedence: per-request `Raw Prompt` (`ADDITIONAL INSTRUCTIONS`) > `.rootcoz/ROOTCOZ_PROMPT.md` > built-in rubric.

   For PR/MR creation in chat, RootCoz always seeds the built-in base workflow prompt (`base-pr-prompt.md`, copied from `src/rootcoz/agents/pr-workflow.md`) so the AI inspects the failure, checks every cloned repository, respects the strict `fix_target_repos` target restriction (enforced by the server on both `POST /api/chat-pr/propose` and `POST /api/chat-pr` for all callers including admins), and proposes what to open and where before calling `propose_pr`. Precedence is: repo-specific `.rootcoz/ROOTCOZ_PR_PROMPT.md` and per-request `pr_prompt` (`pr-prompt.md`) overrides > built-in `base-pr-prompt.md` — so a repository's own templates, branch naming, labels, quarantine formats, or prerequisite issue steps always override the built-in defaults.

   > **Note:** `ROOTCOZ_ISSUE_PROMPT.md` is only consulted when the job does not already carry an issue prompt from the request. On `GET /results/{job_id}/pr-prompt`, stored `pr_prompt` takes precedence over fetching `.rootcoz/ROOTCOZ_PR_PROMPT.md`.

10. **Ship project pi resources.**

    After cloning, `agents/`, `skills/`, and `extensions/` are copied from `.rootcoz/` into the workspace's `.pi/` directory so the agent runtime discovers them for analysis, re-analysis, and chat. Project agents are listed to the AI in a first-step gate and named in the resources section. Built-in agents are copied afterwards and never overwrite a project agent with the same name.

    | Directory | Purpose |
    | --- | --- |
    | `agents/` | Project agents whose files the AI is pointed at for analysis guidance |
    | `skills/` | Project skills the agent runtime loads |
    | `extensions/` | Project extensions the agent runtime loads |

    Symlinks are skipped rather than followed. However, a `settings.json` that exists but fails validation is not merely logged — the analysis stops and the job is marked failed with the reason redacted. Treat a malformed `.rootcoz/settings.json` as a job-failing condition, not a warning.

    > **Warning:** Anything you add under `.rootcoz/` ships with your repository and steers AI behavior for everyone who analyzes it. Treat it as reviewed code, and document every new file you add — the repository's `AGENTS.md` requires that each repo-side customization file is described alongside the code that reads it.

## Advanced Usage

- **Per-request raw prompt.** `Raw Prompt` on `New Analysis` is appended to the analysis prompt for that one submission. Use it for one-off nudges; use `ROOTCOZ_PROMPT.md` for instructions that should apply every time.
- **Tune timeouts and concurrency.** `ai_call_timeout` (minutes, default 10) and `max_concurrent_ai_calls` (default 3) are the two knobs most worth raising for large, slow analyses. Both can be set per submission, in `.rootcoz/settings.json`, or server-wide.
- **Defer the AI choice.** When a tests repository is set and no provider or model is chosen, RootCoz can resolve the AI configuration from `.rootcoz/settings.json` after the clone, so the repository picks its own model.
- **Repository-wide defaults.** `tests_repo_url`, `analysis_repos` (deprecated alias `additional_repos`), `fix_target_repos`, `fix_target_include_analysis_repos`, `peer_ai_configs`, `peer_analysis_max_rounds`, `ai_call_timeout`, and `max_concurrent_ai_calls` all exist as server settings in the `AI & Workflows` and `Repos & workspace` categories, which makes them defaults for every submission. See [Managing Users and Server Settings](manage-users-and-server-settings.html) for details.
- **Metadata rules.** `metadata_rules_file` extracts team, tier, and version metadata from job names so history and reports can filter by them. It requires a restart when changed. Explicit `team`, `tier`, and `version` fields on `POST /analyze` / `POST /submit` (or `--team`, `--tier`, `--version` on the CLI) take per-field precedence over `metadata_rules_file` whenever the stored column is NULL; non-NULL stored values are never overwritten by ingest.
- **Auto-review.** `enable_auto_review` marks a failure reviewed automatically when the same job, test, and error signature was reviewed by a human before — useful once you have history to match against. Results retention shrinks that window: with `results_retention_days` set, a pruned job's failure history and reviews are gone, so nothing older than the retained window can be auto-reviewed from. See [Managing Users and Server Settings](manage-users-and-server-settings.html).

## Troubleshooting

- The AI cannot find the test source.  
  The tests repository is not set for this submission, or the clone failed. Check `Tests Repo URL` on the submission and the clone progress on the status page.

- The analysis does not mention `.rootcoz/ROOTCOZ_PROMPT.md`.  
  The file lives in the repository root, not in `.rootcoz/`, or it is in a repository that was not cloned. Only `.rootcoz/` is recognized.

- `settings.json` is ignored.  
  It is only read from the tests repository, after that repository is cloned. A `settings.json` in an additional repository is not read.

- The job fails with `Unknown keys in .rootcoz/settings.json`.  
  Only the eleven keys in the table above (plus the deprecated `additional_repos` alias for `analysis_repos`) are allowed. Remove anything else — including secrets like `token`.

- The submission is refused with `Invalid additional repos URL…` or `422` naming a URL field.  
  A **caller-supplied** malformed URL (API payload, CLI flag) is rejected at submission with `422` naming the field, and no job is created: the URL must be a valid HTTP(S) URL — `analysis_repos` (and `additional_repos`) and `fix_target_repos` entries are validated as `HttpUrl`, so `git://` is rejected — and the entry must have a non-empty `name`. A **stored** malformed value (in `.rootcoz/settings.json`, the tests-repo setting, or a saved job parameter) is skipped with a warning instead, and the analysis runs without that repository.

- The job fails with `additional_repos contains name '…' which collides with the tests repo clone directory`.  
  Rename the additional repository so it differs from the tests repository's clone directory name.

- Peer review never converges and burns tokens.  
  Lower `peer_analysis_max_rounds` or reduce the number of peers. Ten rounds across several models is the most expensive configuration.

- Jira or GitHub search returns nothing.  
  Check that search is enabled, that the credentials can read the target, and that the generated keywords are specific. The model is told to avoid generic terms like `timeout` or `failure`; keyword quality is what narrows the results.

- A private repository fails to clone.  
  Supply `tests_repo_token`, or a per-repository token for an additional repository. Embedded credentials in the clone URL are not used.

- Artifacts are missing from the report.  
  Artifact collection was off, the size cap was hit, or the artifacts live outside what the job uploaded. `build-artifacts/` only contains what the CI system published.

## Related Pages

- [Submitting Analyses](submit-analyses.html)
- [Reviewing and Classifying Failures](review-and-classify-failures.html)
- [Managing Users and Server Settings](manage-users-and-server-settings.html)
- [Creating Follow-Up Issues and Pushing Results](create-follow-up-issues-and-push-results.html)
- [Configuration Reference](configuration-reference.html)