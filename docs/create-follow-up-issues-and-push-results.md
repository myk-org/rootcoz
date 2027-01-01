# Creating Follow-Up Issues and Pushing Results

Turn a reviewed failure into real follow-up work: file a GitHub or GitLab issue, or a Jira ticket, from the report, link a failure to a ticket that already exists, and push the finished classifications into Report Portal. Every action here starts from a result page, a chat answer, or the CLI, and the issue content is generated from the same AI analysis you already reviewed. GitHub, GitLab, and Jira issues can all be filed from the report page, the CLI, or a chat answer (both job chat and admin chat).

## Prerequisites

- A completed analysis result, ideally with its failures reviewed. See [Reviewing and Classifying Failures](review-and-classify-failures.html) for details.
- A `GitHub Token`, `GitLab Token`, or Jira credentials on your own profile. Issue creation always uses your token, never a stored server credential. See [Managing Your Account and Notifications](manage-account-and-notifications.html) for details.
- `PUBLIC_BASE_URL` configured on the server and an active registered user profile row whenever you attach files to a GitHub, GitLab, Jira, direct-chat, or feedback issue. Text-only issue creation works without `PUBLIC_BASE_URL`. See [Configuration Reference](configuration-reference.html) for details.
- `reviewer` or above to link an existing issue with `Track`.
- `operator` or `admin` to push results to an exporter. Push is rejected for reviewers.
- Report Portal enabled on the server (`ENABLE_REPORTPORTAL`, with `REPORTPORTAL_URL`, `REPORTPORTAL_API_TOKEN`, and `REPORTPORTAL_PROJECT`) if you want to push classifications. See [Configuration Reference](configuration-reference.html) for details.
- For the CLI examples, an authenticated CLI profile. See [Automating Common Tasks with the CLI](automate-common-tasks-with-the-cli.html) for details.

## Quick Example

```bash
rootcoz preview-issue JOB_ID --test "tests.test_auth.test_login" --type github --include-links
rootcoz create-issue JOB_ID --test "tests.test_auth.test_login" --type github \
  --title "Login fails after token refresh" --body "$(cat issue-body.md)"
rootcoz exporters
rootcoz push JOB_ID --plugin reportportal
```

This generates and reviews issue content, creates the issue, confirms which exporters are available, and pushes the reviewed classifications.

## Step-by-Step

1. Finish the review first.

   Issue content and pushed classifications are generated from the current analysis, so correct the labels before you file anything. The `Create` action on a failure card also offers `Mark as reviewed?` right after the issue is created.

2. Generate a preview from the failure card.

   Expand a failure, then use the issue button in the `Actions` row: `FailureCard` chooses strictly from the job's `tests_repo_url` — `GitLab Issue` for any valid non-`github.com` repository URL (greyed out with its tooltip if `GITLAB_URL` is unset or `ENABLE_GITLAB_ISSUES=false`), otherwise `GitHub Issue`; both buttons never appear on the same card. RootCoz opens the issue prompt: any run can use the `issue_prompt` stored with the job, while the automatic `.rootcoz/ROOTCOZ_ISSUE_PROMPT.md` repository-file fallback applies only to GitHub test repositories (for GitLab runs without a stored `issue_prompt`, edit the prompt directly in the dialog). Edit it if you want to steer the title and body, then click `Continue`. A greyed-out `GitLab Issue` button names the cause in its tooltip: `GitLab issues are disabled on this server` (`ENABLE_GITLAB_ISSUES=false`) or `GitLab URL is not configured on this server`.

   RootCoz calls `POST /results/{job_id}/preview-github-issue`, `POST /results/{job_id}/preview-gitlab-issue`, or `POST /results/{job_id}/preview-jira-bug`, which draft a title and body, and search for issues that look like duplicates of the same bug. That duplicate search uses the tracker token saved in `Settings` → `Tracker Tokens`, read by the server at the moment of the call — the browser holds no copy and the request carries none, so a token rotated in another browser takes effect here immediately. A saved GitLab PAT is bound to the server's configured `GITLAB_URL` at save time; if an administrator changes `GITLAB_URL` to another instance (or configures it for the first time after a token was already stored), save a new GitLab PAT for the new instance in Profile Settings before probing, searching duplicates, or creating GitLab issues (or, if reusing the same PAT, clear and save first before re-entering it, or send a single-field `PUT /api/user/tokens` containing only `gitlab_token` — a multi-field Profile Settings save with an unchanged PAT preserves the previous instance binding).

   `Include links` adds clickable report and build URLs. `AI for issue generation` offers `Server default` only if you can use the configured provider and model. Otherwise, choose a free model, add your own provider key in Profile Settings, or ask an administrator for server access. The same choices apply to comment review suggestions, but you can post comments without AI. Any override stays scoped to that dialog instance and is not carried over to later issue drafts, feedback, new analyses, or chat. The preview also lists any similar issues it found, so you can link existing work instead of filing a duplicate.

   > **Note:** `Include links` only has an effect when the server has a public base URL configured, because relative links would resolve against the tracker instead of RootCoz. See [Configuration Reference](configuration-reference.html) for details.

3. Set the Jira specifics when you file a Jira ticket.

   In the preview step, pick or type the `Jira Project` (the server searches your projects as you type), choose an `Issue Type` from `Bug`, `Task`, `Story`, `Epic`, `Sub-task`, or `Custom...`, and optionally pick a `Security Level`. A project key must be available on the server or in the request, otherwise ticket creation fails. The project search (`/api/jira-projects`) and the security-level lookup (`/api/jira-security-levels`) authenticate with the Jira credential saved on your account — the request body names only the query or the project key, never a token.

   GitHub issues need a repository, and resolve it the same way GitLab does: the explicit `github_repo_url` choice (the CLI's `--github-repo-url`), then the job's own `tests_repo_url`, then the deployment's `TESTS_REPO_URL` — taking the first candidate the GitHub issue API can serve (`400` naming the fixes when none resolves). The job's `additional_repos` are not picked automatically; filing into one requires an explicit `github_repo_url` override. An explicit override that is malformed or not a GitHub repository URL is a `400`, so it cannot silently retarget another repo.

   GitLab issues pick their target differently: the `GitLab Issue` button appears for any valid non-`github.com` `tests_repo_url` (never alongside `GitHub Issue` on the same card), while the dialog's repository picker filters options to repositories hosted on the server's configured `GITLAB_URL`, and the server resolves the project from that explicit choice, then the job's own `tests_repo_url`, then the deployment's `TESTS_REPO_URL` — taking the first candidate hosted on the server's `GITLAB_URL`. The job's `additional_repos` are not picked automatically; filing into one requires an explicit `gitlab_repo_url` override. A server with no `GITLAB_URL` configured cannot file GitLab issues at all — an administrator has to set it up in Server Settings.

   For either tracker, when `tests_repo_url` does not match the tracker (for example, empty on GitHub or hosted on another instance on GitLab) but matching `additional_repos` exist, the dialog's **Repository** picker defaults to `Default (server / job)` (never auto-selecting an additional repo) while letting you explicitly pick one of those matching additional repositories. You can select a compatible repository in the prompt step before generating the preview (so duplicate detection searches that repository), or change it in the preview step (which clears stale duplicate matches from the previous repository).

4. Create the issue and let RootCoz record the link.

   Edit the `Title` and `Body` if the draft is not right, then click `Create GitHub Issue`, `Create GitLab Issue`, or `Create Jira Ticket`. On success RootCoz automatically:

   - adds a comment on the failure containing the new issue link, and
   - adds a tracked-in link for that issue, shown as a `GitHub`, `GitLab`, or `Jira` badge under the failure, which you can remove later like any other tracked link.

   Creation uses the tracker token saved on your own account (`Settings` → `Tracker Tokens`), which the server reads when it handles the call; nothing is sent from the browser. A GitLab issue is always filed with the `gitlab_token` saved in your own Profile Settings — it never falls back to the server's `GITLAB_TOKEN`, so a missing or expired token returns an error that points back to your profile settings. The same holds for GitHub and Jira: a missing or expired token returns an error that points back to your profile settings — when the server itself can file. And for GitLab and Jira alike, a token that turns out to be the server's own deployment credential is refused too: that one can only read, so filing needs a personal token.

   Every created issue appends a reporter footer before any attachments and final AI attribution: `_Reported by: <username> via rootcoz_` on GitHub and GitLab, and `Reported by: <username> via rootcoz` on Jira, with `rootcoz chat` or `rootcoz feedback` on those entry points.

   When you file a Jira ticket, RootCoz converts the description at filing time from Markdown or existing Jira wiki markup into Jira wiki markup for REST v2 connections (`basic` / `pat`) and Atlassian Document Format (ADF) for REST v3 gateway connections (`oauth` / `atst`). Headings, fenced code blocks, inline code, emphasis, links, lists, tables, blockquotes, horizontal rules, and the attribution footer render cleanly without manual reformatting, and JSON blocks keep their braces verbatim without triggering Jira macro splitting.

   Use `Attach files` in the preview step to include up to 3 text or image files up to 5 MiB each and 10 MiB total. Supported suffixes are `.log`, `.txt`, `.json`, `.xml`, `.csv`, `.yaml`, `.yml`, `.md`, `.png`, `.jpg`, `.jpeg`, `.gif`, and `.webp`, validated on the server by content rather than client MIME type. The picker reads its limits and availability from `GET /api/capabilities`, lists each chosen file's name, size, and remove button, and disables with the server's reason when `PUBLIC_BASE_URL` is unset, the tracker is disabled, or capabilities could not be loaded. Closing or resetting the dialog clears the selection, and reloading starts empty because file bytes are never stored in browser storage.

   GitHub has no supported issue binary upload API, so RootCoz stores the files and appends absolute `/api/issue-attachments/{id}` links to the issue body with `delivery: "hosted"`. GitLab issues take the same hosted links. For Jira tickets, RootCoz pre-stores all files and includes those hosted `/api/issue-attachments/{id}` fallback links in the initial issue description, then uploads each file once as a native Jira attachment using your Jira credential. Hosted links remain in the Jira body even when native upload succeeds as `native_and_hosted`, avoiding a second issue-edit write and leaving fallback links ready if Jira refuses an upload as `fallback_only` or times out as `native_outcome_unknown`. When native upload fails or times out after the ticket is created, creation still succeeds with a per-file delivery summary and warns never to rerun create, since retrying would file a duplicate ticket. Hosted links require RootCoz sign-in: report and job-bound chat files follow job-read access and expire when the job is deleted or pruned by retention, whereas feedback and unbound chat files allow only the immutable uploader account or an `admin` and expire when that account is deleted. Native copies uploaded to Jira follow Jira's own permissions and retention.

   If creation fails, the dialog stays on the preview with the generated `Title` and `Body` — and the repository, Jira project, issue type, and security level you chose — still filled in and editable. When the failure provably happened before filing — such as a `400`, `401`, `403`, `429`, connection refusal, or a GitHub or Jira `5xx` outage (which reports `"was not filed"`) — the dialog retains your selected files and `Retry` remains safe to resubmit the same draft and files without calling the AI model again. When the tracker outcome is uncertain — after a timeout, dropped connection, unreadable response, or a GitLab `5xx` server error — the dialog warns not to resubmit blindly so you do not create a duplicate issue, disables `Retry` while attachments are selected, keeps your selected files on screen for inspection, and retains any hosted blobs on the server. A credential problem is refused again with the same message until the token is corrected, and any message mentioning a token gets a link to `Profile Settings` next to it.

   A failure is refused with a fixed detail instead of a generic string, and the dialog shows that wording verbatim. GitHub uses one shared set of refusals for both entry points — `Create GitHub Issue` on a failure and the `Feedback` form — and only the word changes: your *bug report* was not filed on a failure, your *feedback* was not filed on the feedback form. The one exception is a `404`: only the `Feedback` form blames your token, because only it files into a repository your token is supposed to already see — a failure's issue goes to the resolved repository (the job's own, an explicit override, or `TESTS_REPO_URL`), and the `404` detail names the one that failed.

   | GitHub answered | Detail shown | What it means for you |
   | --- | --- | --- |
   | nothing reached GitHub (checked before the request) | `Refusing to create a GitHub issue with the deployment's own GitHub token. Configure your personal GitHub token in Profile Settings.` — a `400` | The token saved on your account matches the server's own deployment `GITHUB_TOKEN`. A deployment credential is read-only by design, so configure a personal GitHub token in Profile Settings and retry. |
   | `5xx` | `GitHub is unavailable right now, so your bug report was not filed. Try again in a few minutes.` (or `feedback`) — a `502` | An outage. Nothing is wrong with your draft or your token: `Retry` later. |
   | timeout | `GitHub did not answer before the request timed out: the request may have been sent and your bug report may already be filed. Check the repository before retrying — filing it again could create a duplicate.` — a `502` | A timeout can mean the issue was created after the answer was lost: check GitHub before `Retry`, or you may file it twice. On a failure report the dialog first re-reads the failure's tracked-in links and adopts the issue that was filed instead of creating a second one. |
   | no connection at all | `GitHub API unreachable: <error>` — the same `502` class | Also worth a `Retry`; the request never reached GitHub. |
   | the answer was lost or unreadable | `GitHub dropped the connection before answering, so your bug report may have been filed. Check GitHub before retrying — filing it again could create a duplicate.` (an unreadable answer says `GitHub answered with something this server could not read, so your bug report may have been filed.`) — a `502` | The request reached GitHub and its answer was lost, so nothing proves it filed nothing: check GitHub before `Retry`, or you may file it twice. |
   | `404` | `GitHub cannot see the repository <repo>, so your bug report was not filed. Check that the repository exists and that your token can access it in Profile Settings.` — a `403` naming the resolved repository (an unnamed deployment default still reads `in TESTS_REPO_URL`); the `Feedback` form gets `GitHub token cannot access the feedback repository. Regenerate it in Profile Settings with access to that repository.` | GitHub answers `404`, not `403`, for a repository the token cannot see. A failure's issue files into the resolved repository — the job's own, an explicit override, or `TESTS_REPO_URL` — so a mistyped or deleted repository answers the same way as a token that lost access — a retry with the same content changes neither. |
   | `401` | `GitHub token is invalid or expired. Generate a new token in Profile Settings.` | The token is dead. Generate a new one before retrying. |
   | `403` without rate-limit evidence | `GitHub token is missing the 'repo' scope. Regenerate it in Profile Settings with repo access.` | The token authenticates but is under-scoped. |
   | `429`, or `403` with rate-limit headers or body | `GitHub API rate limit reached. Try again later.` | A spent quota: a new token cannot fix it, so wait. |
   | anything else | `GitHub API error: <status>`, reported as `502` | Read the status; the draft is still safe to retry. |

   Jira bug creation splits the same way with its own wording:

   | Jira answered | Detail shown | What it means for you |
   | --- | --- | --- |
   | nothing reached Jira (checked before the request) | `This Jira token is the server's own deployment credential, which can only be used for reading. Filing uses your own token — supply a personal Jira token and try again.` — a `400` | The token you supplied is the server's own deployment credential. A deployment credential is read-only by design, so supply a personal Jira token and retry. |
   | `401` or `403` | `Jira token is invalid or expired. Update your token in settings.` — a `401` | The credential or its project permission is the problem, so fix the token before retrying. |
   | `5xx` | `Jira is unavailable right now, so the bug was not filed. Try again in a few minutes.` — a `502` | An outage. `Retry` later with the draft still on screen. |
   | the answer was lost or unreadable | `Jira dropped the connection before answering, so the bug may have been filed. Check Jira before retrying — filing it again could create a duplicate.` — a `502` | The request reached Jira and its answer was lost, so nothing proves it filed nothing: check Jira before `Retry`, or you may file it twice. |
   | `404` | `Jira token cannot access that Jira project. Check the project key and update your token in settings so it can see the project.` — a `403` | Jira answers `404`, not `403`, for a project the token cannot see — and also for a project key that does not exist, and the two are indistinguishable from the status alone, which is why the wording names both. A retry will not change either: fix the project key or the token first. |
   | anything else | `Jira API error: <status>`, reported as `502` | Read the status; no wording is invented for it. |

   Jira has no separate rate-limit detail: a throttled request arrives under `Jira API error: <status>` like any other unclassified status.

   GitLab splits the same way with its own wording: `401` becomes a `403` telling you the `GitLab token is invalid or expired`, `403` becomes a `403` naming the missing `api` scope or project permission, a `404` — GitLab hiding a project the token cannot see — becomes a `403` naming the project, and `429` keeps its rate-limit detail. Other GitLab `4xx` rejections (such as `400` or `422` validation errors) map to `400`, telling you the issue was not filed and to check the title, description, or project settings. Everything else is `502`: an unreachable instance, an SSL verification failure (check `GITLAB_SSL_VERIFY` in Server Settings), an unexpected redirect (check `GITLAB_URL`), a timeout, a dropped connection, an unreadable `2xx` response, or a `5xx` server error. Unlike GitHub and Jira outages, GitLab `5xx` server errors are treated as uncertain outcomes rather than provable pre-filing outages and return `502` with the `"may already be filed"` duplicate warning alongside timeouts, dropped connections, and unreadable `2xx` replies.

   That deployment-credential check compares **personal** credentials only — an e-mail plus API token pair, or a PAT. With an `ATOA` OAuth 2.0 credential the credential belongs to the site's service account, so filing by that account is the designed behaviour and the check does not compare it; an `ATST` scoped token carries no comparable personal secret either. Those deployments are never refused for this reason.

   > **Warning:** GitHub, GitLab, and Jira issue creation can be disabled per server with `ENABLE_GITHUB_ISSUES`, `ENABLE_GITLAB_ISSUES`, and `ENABLE_JIRA_ISSUES`. When disabled, the buttons are greyed out and the endpoints refuse the request.

   > **From chat:** a chat answer can become an issue too. In job chat or admin chat, ask the assistant to file it — "create a GitHub issue for this", "file a GitLab issue for this", or "open a Jira ticket". All three trackers work from both chats, so GitLab issue creation is not limited to the report UI. It drafts the title and body, and **the server posts the preview to the chat itself**: the tracker, the **destination** it resolved (the repository — plus the server's normalized `gitlab_url` instance for GitLab — or the Jira project and issue type), the **proposal id**, the title, the body and a six-character **confirmation code**. What you approve is that server-written message, not the assistant's summary of it. Nothing is filed until **you** reply in that chat with the code, in a message newer than the preview: the server records your own message, never the assistant's, so a model that proposes and creates in one turn is refused and told which step it skipped. The code and its id are single-use and expire after ten minutes, and they authorise that text **for that destination only**, so the same title and body cannot be redirected to another repository, GitLab instance, run, or Jira project — including by changing a server default between the two steps. The proposal id in that message is what a rebuilt chat session reads, so the draft you already approved can still be filed after the assistant's session restarts. The tool is offered for a tracker only when the server enables it, your account holds that tracker's token, **and** there is somewhere to file: a run's own test or additional repo in job chat (which never falls back to `TESTS_REPO_URL`; for GitLab, the run's repos hosted on the server's `GITLAB_URL`), the server's `TESTS_REPO_URL` in admin chat (for GitLab, `TESTS_REPO_URL` hosted on the configured `GITLAB_URL`). A tracker you have no token for, one the server disabled, or one with nowhere to file is not offered at all, and the assistant names the matching fix — Profile Settings for an account-side credential, an administrator for a disable switch, a missing server repository or a server that cannot authenticate — instead of claiming it can file. That sentence is written by the **server**, with the turn and above the answer, so the actor it names does not depend on the model. A refusal from a tool it does have (`400`, `403`, `401`, `502`) is relayed verbatim — including the `400` that names the server's own Jira credential, so you see what to change rather than a generic failure. The same gate from a terminal, with the same account credential and no token flags:

```bash
rootcoz propose-chat-issue --target github --job-id JOB_ID \
  --title "Login fails after token refresh" --body "$(cat issue-body.md)" \
  --attach failure.log --attach screenshot.png
# review the preview, then run the create command it printed, for example:
rootcoz create-chat-issue --target github --job-id JOB_ID \
  --confirmation-id CONFIRMATION_ID --confirmation-code CONFIRMATION_CODE \
  --title "Login fails after token refresh" --body "$(cat issue-body.md)" \
  --attach failure.log --attach screenshot.png
```

   The code is printed by `propose-chat-issue` and shown in the preview: typing it here is the confirmation. A draft proposed from a browser chat is redeemable only after you reply in that chat with the code; a terminal run of `create-chat-issue` cannot confirm it.

   Browser chat in both job chat and admin Server Chat displays `Attach files` disabled with a tooltip, and AI chat model tools explicitly refuse attachment payloads and local file paths, because browser chat has no user-controlled local byte-approval flow. To attach files to a chat-drafted issue, pass repeatable `--attach PATH` to `rootcoz propose-chat-issue` and `rootcoz create-chat-issue` in the terminal, or file from the report or feedback dialogs. `propose-chat-issue` validates the files without storing blobs and binds an ordered manifest of filename, media type, byte size, and SHA-256 into the draft. `create-chat-issue` rereads each local file before sending, and the server refuses with `400` without spending the draft if any file's bytes, name, order, or count changed since you approved the preview; run `propose-chat-issue` again to approve updated files.

   `--job-id` is required for a GitHub or GitLab issue from a non-admin account: only that run's repositories (its test repo and additional repos) may receive it, and `--repo` narrows the choice — `owner/name` for GitHub, `group/project` or `group/subgroup/project` for GitLab. Admins may name any GitHub repository or any project on the server's configured `GITLAB_URL`. The run and repo named at `propose-chat-issue` must be the ones named at `create-chat-issue` — a confirmation id approves one destination, and a different one is refused. Chat-created issues carry no comment and no tracked-in link: there is no failure to attach them to.

5. Link a failure to an issue that already exists.

   Use the `Track` button on the `Classify` row, paste the `Issue URL` into the `Track In` dialog, and click `Save`. RootCoz detects `GitHub`, `GitLab`, or `Jira` from the URL itself and shows the detected type before you save. You can link several issues to the same failure.

   Creators can remove their own links; admins can remove any link.

6. Review what the duplicate searches already found during analysis.

   Analysis for a `PRODUCT BUG` searches for related tickets in every tracker the deployment can reach before you open the report:

   1. The AI generates search keywords as part of the failure analysis.
   2. Identical keyword sets are deduplicated into one search per tracker; Jira searches run in parallel, while GitHub searches are paced serially within a run and short-circuit on HTTP `403`/`429` rate limits or exhausted `X-RateLimit-Remaining`.
   3. Each candidate is scored for relevance by the AI.
   4. Only relevant matches are attached to the result, under `Matching Jira Issues` (project matches) or `Matching GitHub Issues` (the run's own repositories) in the `Bug Report` section, with their status.

   The GitHub search is read-only and uses the deployment's `GITHUB_TOKEN` over the run's repositories — the effective `TESTS_REPO_URL` plus the additional repositories. Embedded credentials are stripped from repository URLs before parsing, and AI-generated keywords are sanitized and bounded to GitHub's 256-character `q=` Search API limit at whole-token boundaries before querying GitHub Search (qualifiers such as `repo:`, `org:`, and `is:` plus standalone `AND`/`OR`/`NOT` operators are removed, tokens with `:` or parentheses such as `status:500` are quoted literally, duplicate tokens are deduplicated, and a warning is logged if no searchable token fits). It is separate from the tests-repo code-fix matches on a `CODE ISSUE`.

   Tracker problems never break an analysis. Search failures are logged and swallowed, so a result without matching tickets does not by itself mean the analysis is wrong — and it no longer leaves you guessing: `GET /results/{job_id}` carries `result.tracker_search` with `jira` and `github` records, each with `searched`, `reason`, `scope`, `keyword_sets`, `candidates` and `matches`. `searched: true` with `candidates: 0` means the lookup ran and found nothing; `searched: false` means it could not run: a **connection** problem is answered by one cause-free reason instead of a field name (a per-request setting can be what removed the connection, and the reason is persisted and replayed on re-analysis), while the feature-switch and repository reasons still name their settings (`ENABLE_JIRA`, `JIRA_PROJECT_KEY`, `ENABLE_GITHUB_ISSUES`, `GITHUB_TOKEN`, `TESTS_REPO_URL`).

7. Push reviewed classifications to Report Portal.

   Click `Push to Report Portal` in the report header, confirm, and RootCoz matches the job to its Report Portal launch, updates the matching test items, and reports how many classifications were pushed, plus any items pushed as `TO INVESTIGATE` and any errors.

   A failure whose classification is empty or unknown is not dropped from the push: it has no defect type to map to, so it is pushed with the neutral `TO INVESTIGATE` defect type and, with `RP_PUSH_CLASSIFICATIONS` enabled, is listed under `defaulted` as `<item name> (classification: <value>)` — `<value>` is `none` when the classification is empty. The exception is a test the project history already classifies as `INFRASTRUCTURE` (a recorded `rootcoz classify` entry): that history classification takes precedence whatever the AI said, so the item is pushed with the `INFRASTRUCTURE` → `SYSTEM_ISSUE` (System Issue) defect type and is never listed under `defaulted`, because it does have a defect type to map to. With classification pushing disabled every item is sent as `TO INVESTIGATE`, so there is nothing to single out and `defaulted` stays empty.

   `defaulted` is informational: those items were pushed, so they never count as skipped and never shrink the batch. That includes an item that carries no analysis at all — a provider outage left the placeholder `Analysis failed; check server logs for details`, or the model narrated an answer with no classification — because an empty classification falls back to `TO INVESTIGATE` exactly like an unmapped one, so the test still reaches the launch and the dialog says `N test(s) were pushed as TO INVESTIGATE because they have no mappable classification`. `unmatched` is always empty and kept only for clients that still read it; `errors` names anything that could not be pushed at all.

   Those statements describe the current server's push response. A historical push result, or a response from an older server, may still carry `unmatched` entries worded as `<item name> (classification: <value>)` or `<item name> (no analysis)`; the dialog renders both honestly.

   You can also check what is available before pushing:

   ```bash
   rootcoz exporters
   ```

   The list shows each exporter plugin with its display name and whether it is ready. Report Portal is reported as disabled when the integration is unconfigured, when every push-content toggle is off, or when `PUBLIC_BASE_URL` is missing while the rootcoz-URL toggle is on.

   Report Portal push content is controlled by three toggles:

   | Toggle | Effect when enabled |
   | --- | --- |
   | `RP_PUSH_CLASSIFICATIONS` | Maps RootCoz classifications to Report Portal defect types |
   | `RP_PUSH_ROOTCOZ_URL` | Adds the RootCoz report URL as a comment on the test item |
   | `RP_PUSH_TRACKER_LINKS` | Adds linked GitHub and Jira issues as external system issues |

   At least one of the three must be enabled or the push is refused. Embedded credentials (userinfo) are stripped from CI build, report, and tracked-in URLs before storage and export.

   Manual pushes are also gated on review completion: until every failure **in the pushed scope** is reviewed, the push is refused with `409 job has N unreviewed failure(s) — review them before pushing`. A child-scoped push is a scope of its own, so a fully reviewed child can be pushed while the parent or a sibling still waits for review — the error names the scope it is about (`child job 'x' #5`). The event exporters each have their own server-level escape hatch, and they are independent — enabling one does not ungate the other. Greenwave has none: it stays gated:

   | Toggle | Effect when enabled |
   | --- | --- |
   | `RP_ALLOW_UNREVIEWED_PUSH` | Allows Report Portal pushes of jobs that still have unreviewed failures |
   | `DD_ALLOW_UNREVIEWED_PUSH` | Allows Datadog pushes of jobs that still have unreviewed failures |

8. Push failure events to Datadog.

   The Datadog exporter emits **one event per failed test** to the Datadog v2 event intake (`https://event-management-intake.{site}/api/v2/events`). The v2 intake authenticates with **both** Datadog keys: the API key (32 hex characters, sent as `DD-API-KEY`) and the application key (`ddapp…` or exactly 40 hex characters, sent as `DD-APPLICATION-KEY`) — an API key on its own is rejected, so both are required. An application key pasted into the API key slot is rejected with an error telling you to move it to the application key setting, and the reverse is rejected the same way. Service Access Tokens (`ddsat…` prefix — Datadog has no event write scope) are rejected in either slot. Leave the scopes unset (unscoped) on the application key: Datadog has no `events_write` scope, so scoping the key strips event-write access and pushes fail with `403 Forbidden`. For least privilege, use an unscoped application key on a dedicated Datadog service account; `Actions API access` is not required. Enable it with `ENABLE_DATADOG=true` plus `DATADOG_API_KEY`, `DATADOG_APP_KEY`, and `DATADOG_SITE` — there is no built-in default site, the exporter stays disabled until `DATADOG_SITE` is configured — see [Configuration Reference](configuration-reference.html) for the `DATADOG_SITE`, `DATADOG_SERVICE`, and `DATADOG_ENV` settings. The Server Settings **Test connection** button validates the API key (`/api/v1/validate`) and checks that the application key is present and well-formed; Datadog validates the application key's event-write permission when the first event is published, so only a real push can prove it.

   Each event is a v2 envelope — `{"data": {"type": "event", "attributes": {...}}}` — and carries:

   - A title like `[PRODUCT BUG] test_login_flow (Build #42)` — the classification stays verbatim in the title and message. When the `DD_PUSH_CLASSIFICATIONS` toggle (`false`) is off, the classification is left out entirely: plain title, no `tfa.classification` tag, no classification line. Console-only analyses (no JUnit results, console output analyzed instead) have no test to name, so their title is `[PRODUCT BUG] build failure (Build #42)` and the message heading is `### Build failure` — the job name is never presented as a test. Titles are capped at Datadog's 500-character limit and messages at 4000, each cut visibly with a `… [truncated]` marker.
   - `category: alert`. The v2 `category` field is a required enum of `change` | `alert` and has no generic event category; a failed test is an alert. The `alert` branch also requires `status` (enum `warn` | `error` | `ok`), and every event RootCoz emits reports a failing test, so `status` is always `error` — classification is deliberately not mapped to severity, because the two are unrelated axes. `priority` is left unset (optional, no documented default).
   - `timestamp` as ISO 8601 UTC (for example `2026-01-01T00:00:00Z`), set to the **push time**. Datadog cannot update or delete an event, so a re-push always creates a new one; stamping it with the original analysis time put that new event outside the recent-events view where a reviewer looks for it. The analysis time travels as the `rootcoz.analysis_timestamp` tag, so the original run is still identifiable.
   - A markdown message — wrapped in `%%%` markers, because Datadog renders markdown (bold, bullets, links) only inside them; without the wrapper every link shows up as literal `[label](url)` text — with the test name, classification, job and build, the RootCoz report link (when `PUBLIC_BASE_URL` is set and `DD_PUSH_ROOTCOZ_URL` is on), the CI build link when available, the tracked-in Jira/GitHub issue links for the test (when `DD_PUSH_TRACKER_LINKS` is on — the same tracked-in data Report Portal consumes), and the AI diagnosis. Untrusted text fields are Markdown-escaped (including `%%%` delimiters), and embedded URL credentials are stripped from links and diagnosis text before emission. The failure pattern (the previous classification for that test) is both a message line and a `tfa.failure_pattern:<value>` tag — lowercased, with spaces and hyphens folded to underscores (`CODE ISSUE` → `code_issue`) — because a message line is not searchable in Datadog.
   - An `aggregation_key` of `rootcoz-{analysis_id}-{test_name}` so reruns of the same test group in the Datadog event stream.
   - Free-form custom attributes under `attributes.custom`: `test.name` is the **verbatim** test identifier (a pytest node id such as `tests/test_x.py::test_concurrent_uploads[a-b:param]` keeps its brackets, colons, and parametrize ids), and `rootcoz.scope` is `test` for a real test failure or `console` for a console-only analysis, which carries no `test` attribute at all. Datadog documents `attributes.custom` as a free-form JSON object of up to 100 properties and 10 nesting levels, but does **not** document that its nested keys become `@`-searchable facets — treat the payload as structured data and do not rely on a `@test.name` facet existing.
   - A tag taxonomy: `service:{DATADOG_SERVICE}` and `env:{DATADOG_ENV}` (both optional — the tags are omitted when unset), `tfa.stage:automated`, `tfa.classification:{classification}` (when classifications are pushed), `job_name`, `build_number`, `rootcoz.analysis_id`, `rootcoz.analysis_timestamp`, `rootcoz.failure_id` (the stored failure's own id — identical on every re-push of the same analysis, so a dashboard can count unique failures and ignore the duplicates a re-push creates), `rootcoz.push_id` (a UUID unique to one push run, so repeated events can be filtered to a single push), `child_job_name` when the push is scoped to a child job, `team`, `tier`, and `version` when the job declares them (via `--team`/`--tier`/`--version` on `rootcoz analyze` or `submit`, `metadata-rules.yaml`, the UI, or the API — an undeclared dimension is omitted, never sent empty), `reviewed_by` when the test was human-reviewed, and `pushed_by` (the triggering user, or `rootcoz-ai` for auto-push). There is **no `test_name` tag** — sanitizing a test name mangles it into a value that can never match a real test, so the name travels as the `test.name` custom attribute instead. Other tag values are still sanitized for Datadog: spaces and most punctuation become underscores, and the two classification tags are lowercased, so `PRODUCT BUG` appears as `product_bug` in tags. The `--tag` and `--label` flags on `rootcoz analyze`/`rootcoz submit` are RootCoz-only categorization and filtering fields and are **not** forwarded to Datadog — `team`, `tier`, and `version` are the job metadata that is exported. And because `--source file` and `--source raw` carry no CI build number, their events export `build_number:0`.

   The same push also writes a metrics scoreboard: one `POST https://api.{site}/api/v2/series` after the events, with two gauges — `rootcoz.failures.classification` (tags `job_name`, `build_number`, `tfa.classification`) and `rootcoz.failures.pattern` (tags `job_name`, `build_number`, `tfa.failure_pattern`). Every category is sent on every push, zeros included, because Datadog keeps the last value of a series it stops receiving — a skipped category would leave the previous build's count in place and the dashboard would double-count. Each value is the current number of that build's failed tests in that category within the pushed scope (a re-push sets the same counts, it does not add; a child-scoped push counts only that child), and the point timestamp is the push time, the same second the events carry. A child-scoped push adds its scope to the identity (`child_job_name`, `child_build_number`, and `rootcoz.scope_id` — a hash of the two, because the readable name tag is lossy and a gauge is keyed on its tags) — the same tags its events carry — so it writes its own series instead of overwriting the parent build's scoreboard or another child's. The per-push ids stay off the metrics on purpose (`rootcoz.push_id`, `rootcoz.analysis_id`): a tag that changes every push would leave the previous push's last value in place and bill each new tag combination as a new custom metric — both ids remain on the events. Metric tag values are lowercase and identical to the event tags, so one dashboard filter matches both. The same request carries one more series, `rootcoz.jobs.by_metadata`: a count series (type `1`, `interval` `1`) with the value `1.0`, tagged **only** with the declared `team`, `tier`, and `version` — deliberately no `job_name`, no `build_number`, and no other per-build identity, because a series is keyed on its tags and identity would give one series per job, the cardinality this metric exists to avoid. The aggregation happens in the Datadog query instead (`.as_count()` summed by `team`), which is why the type is a count: a gauge would average to `1` instead of counting. It is sent on every push, including a child-scoped push and a run with no failures, so the total is never short a job; it is append-only, so a re-push adds a point (the count is pushes, not jobs) and a changed `team`/`tier`/`version` starts a point on its own series rather than rewriting an earlier one. A dimension the job does not declare yields no tag for that dimension, never an empty one.

   Push it like any other exporter:

   ```bash
   rootcoz push JOB_ID --plugin datadog
   ```

   To put that data on one screen next to your test runs, see [Building a Datadog Dashboard with RootCoz Data](build-a-datadog-dashboard.html).

   Datadog is a fire-and-forget sink: a failed event (network or HTTP error) is recorded per event in the push result and never breaks the analysis pipeline or the remaining events. The result also reports the scoreboard: `series` is the number of gauge series Datadog accepted and `series_error` the metrics failure, if any. A metrics failure does not undo the events already sent — the result says the events went through, with the series error alongside — and the scoreboard is skipped when the push aborted because Datadog rejected the credentials (`401`/`403`), since the same keys would fail again. When Datadog answers with a non-2xx status, the push error carries the intake's own verdict — the body's `errors[0].detail` and its `source.pointer`, the JSON pointer to the value that caused the error — for example `Failed to emit Datadog event for 'test_login_flow' (HTTP 400: Missing required attribute in body at /data/attributes/attributes/status)`. A body that is not JSON, is empty, or carries no usable detail falls back to the plain `(HTTP 400)` form. Manual Datadog pushes obey the same review gate as Report Portal — the `DD_ALLOW_UNREVIEWED_PUSH` row in the toggle table above is their escape hatch.

9. Submit waivers to Greenwave (WaiverDB).

   The Greenwave exporter is **WaiverDB-only**: it submits a waiver (`POST <GREENWAVE_URL>/api/v1.0/waivers/`) to lift an existing failed gating testcase — CI owns ResultsDB results. It is configured in Server Settings → `Results exporters` → `Greenwave`: turn `ENABLE_GREENWAVE` on and select an auth method there (`bearer`, `oidc`, `kerberos`, `mtls`, `basic`, `none`, or `sso`) with that method's fields (including the WaiverDB URL `GREENWAVE_URL`) configured — there is no `GREENWAVE_AUTH_MODE` environment variable, and with no method selected or the toggle off the exporter stays disabled no matter what credentials are set (see [Configuration Reference](configuration-reference.html) for the upgrade note). `Results exporters` holds all three exporters as horizontal sub-tabs in alphabetical order — `Datadog`, `Greenwave`, `Report Portal` — and each has its own `Test connection` button below the sub-tab bar. The WaiverDB gating metadata itself is supplied per job: submit the analysis with a `waiver` object (`subject_type`, `subject_identifier`, `product_version`, `testcases`) — CLI `--waiver-subject-type`, `--waiver-subject-identifier`, `--waiver-product-version`, repeatable `--waiver-testcase`, or the New Analysis `Greenwave / Waiver` section — and a push without stored waiver metadata fails with HTTP `422`. Review is the sole waiver gate — any reviewed failure, human-reviewed or `rootcoz-ai` auto-reviewed, may be waived, regardless of classification.

   In `sso` mode every push authenticates with the **caller's own Red Hat SSO browser session**, optionally exchanged for a WaiverDB target audience via RFC 8693 (`GREENWAVE_SSO_AUDIENCE`). CLI and API-key pushes are therefore refused in `sso` mode: OIDC user tokens are strictly browser-session scoped, so the caller must sign in through Red Hat SSO in a browser.

   A Greenwave waiver push (`POST /results/{job_id}/push/greenwave`, CLI `rootcoz push --plugin greenwave`) reads `subject_type`, `subject_identifier`, and `product_version` from the job's stored `waiver`, and waives either all of its `testcases` or the subset you select (`testcase` is repeatable on the API — `?testcase=a&testcase=b` — and on the CLI): entries are sanitized, deduplicated in order, capped at 50 distinct testcases per push (HTTP `422` beyond, and `422` for a blank entry or a testcase outside the job's `waiver.testcases`), and the push submits one WaiverDB waiver per accepted testcase. A partial failure reports `Submitted N of M waivers to Greenwave` with `testcases`, `waived_testcases`, `failed_testcases`, and `waiver_ids` in the response `details`, so a retry resubmits only the failed ones. `waiver_comment` is the optional user comment: every waiver's comment always includes the admin-generated comment rendered from the server's `GREENWAVE_DEFAULT_WAIVER_COMMENT` template (default `Reviewed by: {reviewed_by}.\nWaived by: {waived_by}.\nGenerated by RootCoz (AI).` — three newline-separated lines), and a non-blank `waiver_comment` is appended on a new line at its end — it never replaces or removes the admin-generated comment. On the CLI an omitted `--waiver-comment` falls back to `greenwave_waiver_comment` from `config.toml`; a blank `--waiver-comment ""` suppresses that config value and sends only the admin-generated comment. **Review gate**: any failure in the pushed scope that was reviewed — by a human or auto-reviewed by `rootcoz-ai` — may be waived; genuinely unreviewed failures are never waived (the push is refused with `409`, and no setting re-enables it). `{reviewed_by}` renders the unique human reviewers, or `Auto-reviewed by RootCoz` when every failure in scope was auto-reviewed; a mixed scope lists the human reviewers followed by `Auto-reviewed by RootCoz`.

   Before pushing you can check what is already waived: `GET /api/results/{job_id}/greenwave-status` (CLI `rootcoz results greenwave-status JOB_ID`, `viewer`+) queries WaiverDB for the job's `waiver` metadata and returns each configured testcase's latest state — `waived: true` with its `waiver_id`, `username`, `timestamp`, and `comment`, or `waived: false` when a later explicit un-waive superseded an earlier waiver.

   You can push from the report page: click `Push to Greenwave` in the report header. The button does not appear while Greenwave is disabled or not configured on the server — it is hidden even for a job that carries `waiver` metadata. When Greenwave is enabled on the server, the button is visible but disabled with a tooltip when the job has no `waiver` metadata, has no failures, or still has unreviewed failures in scope; it is enabled only when the job has `waiver` metadata, has failures to waive, and every failure in scope is reviewed (human-reviewed or auto-reviewed by `rootcoz-ai`). When any failure in scope was auto-reviewed, a notice banner above the form says so — `All N failures in this scope were auto-reviewed by RootCoz`, or `N of M failures…` for a mixed scope. The dialog shows the read-only `subject_type`, `subject_identifier`, and `product_version` from `job.waiver`, checks existing waivers via `/api/results/{job_id}/greenwave-status`, and lists the job's testcases: already-waived ones appear with a `Waived` badge, their existing waiver ID, username, timestamp, and stored WaiverDB comment (no checkbox), while un-waived (`waived: false`) ones appear with checkboxes checked by default (uncheck to narrow the push). When un-waived testcases remain, the optional `Additional comment` field takes your own note, and below it sits the read-only `Waiver comment` preview — the admin-generated comment rendered from the `GREENWAVE_DEFAULT_WAIVER_COMMENT` template, always included in the push — which live-updates: any text you type in the `Additional comment` field is appended on a new line at the end of the admin-generated comment and appears in the preview; it never replaces it. When every testcase for the job is already waived, the outgoing `Additional comment` input and `Waiver comment` preview are hidden so only the existing WaiverDB details are shown. A partial failure — some waivers accepted, some refused by WaiverDB — keeps the dialog open and automatically reduces the selection to only the `failed_testcases`, so already-waived ones are never re-submitted when you retry. A fully successful push replaces the form with the result summary and a single `Done` button.

   The server posts one waiver per selected testcase — each an identical `{"subject_type", "subject_identifier", "testcase", "product_version", "waived": true, "comment"}` payload carrying that testcase's name — to `POST <GREENWAVE_URL>/api/v1.0/waivers/`, with the final WaiverDB `comment` being the rendered `GREENWAVE_DEFAULT_WAIVER_COMMENT` template (`{reviewed_by}`, `{waived_by}`, `{report_url}`, `{classification}`, `{job_name}`, `{build_number}`) — always included — followed by your additional comment on a new line when one was supplied.

   When every failure in the job has been reviewed, the `All failures reviewed` prompt offers the same push alongside Report Portal and Datadog when those exporters are enabled, and mounts the identical form with the same optional `Additional comment` field followed by the live read-only `Waiver comment` preview. For a pipeline job the prompt covers the root result; each child job has its own push button and its own waiver form.

   Push from the CLI (the job must have been submitted with `waiver` metadata — check its current status with `rootcoz results greenwave-status JOB_ID` first):

   ```bash
   rootcoz exporters
   rootcoz push JOB_ID --plugin greenwave \
     --testcase "ci.tier-1.smoke" \
     --waiver-comment "known flake tracked in MYPROJ-123"
   ```

   Omit `--testcase` to waive every testcase configured on the job.

   `AUTO_PUSH_EXPORTERS=greenwave` is opt-in: the automatic path pushes Greenwave waivers when `ENABLE_AUTO_REVIEW=true`, `ENABLE_GREENWAVE=true`, a non-`sso` auth mode is selected, the job carries valid `waiver` metadata, and every failure was auto-reviewed by `rootcoz-ai` — recorded under `rootcoz-ai`, at most once per job. When the `waiver` metadata is missing or invalid, Greenwave is disabled, or `sso` mode is selected, the push is skipped cleanly with a log line and an audit row naming the reason. Push from the button or the CLI when you need `sso` mode or a human-reviewed scope.

   Manual Greenwave pushes obey the same unreviewed-failure gate as the event exporters: until every failure in the pushed scope is reviewed the request is refused with `409`, and Greenwave has **no** escape-hatch toggle (waivers require review by design), so there is no way to push unreviewed failures to it.

## Advanced Usage

Push through the generic exporter endpoint when you want the plugin dispatch rather than the Report Portal shortcut. `POST /results/{job_id}/push/{plugin_name}` takes the same optional `child_job_name` and `child_build_number` parameters, plus the Greenwave query parameters — repeatable `testcase` (a subset of the job's stored `waiver.testcases`, omit for all) and optional `waiver_comment` — and returns the exporter's own result fields plus `success` and `message`. A Greenwave push through it requires `ENABLE_GREENWAVE=true` with a selected auth method and stored `job.waiver` metadata (`422` when the waiver is missing). The Report Portal-specific endpoint `POST /results/{job_id}/push-reportportal` remains available for API clients while the UI uses the generic `/results/{job_id}/push/{plugin_name}` route.

Let the pipeline push for you. When `AUTO_PUSH_EXPORTERS` is set to a comma-separated plugin list (for example `reportportal,datadog`) and auto-review is enabled, RootCoz pushes to those exporters once every failure in the job has been auto-reviewed by `rootcoz-ai` — a failure a human reviewed stops the automatic push, so a push is never attributed to the AI for human work — recording the push under the reserved `rootcoz-ai` identity. An empty `AUTO_PUSH_EXPORTERS` disables this, and auto-push failures are logged rather than surfaced in the UI. The setting is editable at runtime in Server Settings → `Server` (`auto_push_exporters`, applies immediately); the deployment environment's `AUTO_PUSH_EXPORTERS` provides the default. `greenwave` in the list is the opt-in described in step 9 above.

Create issues from the terminal, including for nested child-job failures:

```bash
rootcoz get-issue-prompt JOB_ID
rootcoz preview-issue JOB_ID --test "TEST_NAME" --type jira --jira-project-key PROJ
rootcoz create-issue JOB_ID --test "TEST_NAME" --type jira \
  --title "Short summary" --body "What failed, and where it was reproduced." \
  --jira-project-key PROJ --jira-issue-type Bug --jira-security-level "Internal" \
  --attach build.log --attach failure.png
rootcoz create-issue JOB_ID --test "TEST_NAME" --type github \
  --title "Short summary" --body "What failed, and where it was reproduced." \
  --child-job "CHILD_JOB" --child-build 12345 --attach build.log
rootcoz feedback-create --title "Search filter resets on reload" \
  --body "Steps to reproduce..." --label bug --attach console.log
rootcoz download-attachment ATTACHMENT_ID -o ./downloaded-build.log
rootcoz push-reportportal JOB_ID --child-job-name "CHILD_JOB" --child-build-number 12345
rootcoz push JOB_ID --plugin reportportal --json
```

The *destination* flags (`--jira-project-key`, `--jira-security-level`, `--github-repo-url`, `--gitlab-repo-url`) fall back to the values in your CLI server profile, so pass them explicitly only when you need to override. A tracker credential is always the account token saved in `Settings` → `Tracker Tokens` — never a CLI flag and never a `~/.config/rootcoz/config.toml` key, so a credential key left in an older profile is ignored. See [CLI Command Reference](cli-reference.html) for details.

Send feedback about RootCoz itself through the `Feedback` button in the application header or from the terminal with `rootcoz feedback-create`. In the browser you describe the problem, RootCoz collects browser context and recent console and API errors automatically, and drafts a GitHub issue targeted at `FEEDBACK_REPO_URL`, which defaults to `https://github.com/myk-org/rootcoz`. You can edit the draft and use the shared `Attach files` picker to include up to 3 text or image files when `PUBLIC_BASE_URL` is configured; feedback attachments publish hosted `/api/issue-attachments/{id}` links readable only by your immutable account or an `admin` until your account is deleted. A provably unfiled submission keeps the draft and selected files on screen with `Retry`, while an uncertain timeout or dropped connection warns you to check GitHub before resubmitting, using the same error classes as step 4. In the terminal, `rootcoz feedback-create` submits direct text with `ai_used=false` or preserves signed AI provenance when given an unmodified preview body.

Feedback starts on `Server default` only when your account can use that pair. If the default is unavailable, select an accessible provider and model before clicking `Preview`. If the settings request fails, click `Retry lookup` to keep your draft. Without AI, use `Open a new issue` to file feedback directly on GitHub. If the server rejects the preview, the dialog shows the reason it returned. Any provider or model override you pick stays scoped to that dialog instance and is not carried over to later feedback drafts, issue creation, new analyses, or chat.

For raw endpoints, see [API Endpoint Reference](api-reference.html) for details.

## Troubleshooting

- The `GitHub Issue`, `GitLab Issue`, or `Jira Ticket` button is greyed out.  
  Issue creation is disabled for this server, or the job was analyzed without a repository or Jira project to target. Ask an administrator to check `ENABLE_GITHUB_ISSUES`, `ENABLE_GITLAB_ISSUES` (plus `GITLAB_URL` — without it there is no GitLab to file into), and `ENABLE_JIRA_ISSUES`.

- Creation fails with `GitHub token is required`, `GitLab token is required`, or `Jira token is required`.  
  Issue creation uses only your own credentials and is refused with `400` before anything is filed when you have none — and only when the server itself can file. When the server cannot (no usable tracker configuration), the `400` names an administrator and Server Settings instead, because adding a token cannot fix it. A server-configured `GITHUB_TOKEN`, `GITLAB_TOKEN`, or Jira credential is never used on your behalf — that includes the bootstrap `admin` account, which has no profile tokens of its own. Add the token on your profile settings page and try again. The bootstrap `admin` has no profile to save a token into, so that account is instead told to sign in with its own registered account — the `400` it gets never points at a page it cannot use.

- The preview has no `Include links` effect, or `Attach files` is disabled.
  Report and feedback attachments require `PUBLIC_BASE_URL` on the server, and an active registered user profile row when submitting files; text-only issue creation still works without `PUBLIC_BASE_URL`. In browser job chat and Server Chat, `Attach files` is always disabled because browser chat has no local byte-approval flow; use the report or feedback dialogs or `rootcoz propose-chat-issue` and `rootcoz create-chat-issue` with `--attach`.

- An `/api/issue-attachments/{id}` link returns `404`.
  Sign in to RootCoz first, as attachment URLs never allow anonymous access. Run-scoped links return `404` once the job is deleted or pruned by retention; run-less feedback and unbound chat links return `404` to everyone except the immutable uploader account and `admin`, and after that uploader account is deleted.

- No `Matching Jira Issues` or `Matching GitHub Issues` appear on a product bug.  
  Read `result.tracker_search.<tracker>.searched` and `.reason` in `GET /results/{job_id}` to tell the two cases apart. `searched: true` with `candidates: 0` means the lookup ran and found nothing; `searched: false` with a reason means it could not run — no credential, no repository or project in scope, the tracker disabled, or every search failing. Failures are logged and ignored, so the analysis result itself is still valid.

- `Exporters` shows Report Portal as disabled.  
  Run `rootcoz exporters` and check the reason: the integration is off, all three `RP_PUSH_*` toggles are off, or `PUBLIC_BASE_URL` is missing while `RP_PUSH_ROOTCOZ_URL` is on.

- `Exporters` shows Greenwave as disabled.  
  The Greenwave integration toggle (`ENABLE_GREENWAVE`) is off, no auth method is selected in Server Settings → `Results exporters` → `Greenwave` (an unset method disables the exporter entirely — see the upgrade note in [Configuration Reference](configuration-reference.html)), or the selected method's required fields (including `GREENWAVE_URL`) are incomplete or invalid. The readiness check mirrors what the exporter itself requires, so a plugin advertised as enabled always constructs.

- A Greenwave push returns `409` (`has N unreviewed failure(s)`).  
  The manual-push review gate applies to Greenwave like every exporter, and Greenwave has no escape-hatch toggle — every failure must be reviewed (by a human or auto-reviewed by `rootcoz-ai`) before waiving. There is no setting that bypasses this for Greenwave.

- A Greenwave push returns `503` (classification overrides or reviewer data unavailable).  
  The server could not read the classification-override table or reviewer records it needs before submitting a waiver, so the push was refused **before** anything was sent — waivers must reflect the reviewer's classification and confirm reviewed status, never stale data. Nothing was written; retry once the database is reachable.

- A Greenwave push returns `422` (missing required waiver fields or prerequisites).  
  The job has no stored `waiver` metadata (send a `waiver` object with `POST /analyze` / `POST /submit` — CLI `--waiver-subject-type`, `--waiver-subject-identifier`, `--waiver-product-version`, repeatable `--waiver-testcase` — or the New Analysis `Greenwave / Waiver` section), the selected `testcase` values are blank or outside the job's `waiver.testcases`, more than 50 testcases were requested, or the server prerequisites are missing (`ENABLE_GREENWAVE=true` plus the selected auth method's complete fields). The `422` detail names which input was wrong; the push is refused before anything is written.

- A Greenwave push fails with `WaiverDB returned HTTP ...`.  
  WaiverDB refused the request. The text after the status is WaiverDB's own reason, for example `WaiverDB returned HTTP 403: user ... is not authorized to submit a waiver ...`. Fix what it names, such as a missing permission, a wrong testcase or an invalid field, and push again. When only the status is shown, the response had no reason that RootCoz can read, for example because a proxy answered instead of WaiverDB; ask the WaiverDB administrator with the time of the push. The same message appears when the waiver status cannot be loaded.

- A Greenwave push returns `502`.  
  WaiverDB transport and HTTP errors are reported inside the push response's `errors` list (`success: false`) rather than as `502`. An HTTP `502` on a Greenwave push indicates a Red Hat SSO audience-exchange failure (`GREENWAVE_SSO_AUDIENCE`) or an unexpected exporter failure — check the configured SSO audience value and server logs.

- The push returns `Operator access required.`  
  Exporter pushes need `operator` or `admin`. Reviewers can create and link issues, but not push.

- The push reports items it could not classify.  
  Those failures have no classification (or an unknown one) to map to a Report Portal defect type, so they were still pushed as `TO INVESTIGATE`; the entry names the classification it could not map, `none` when the analysis carried no classification at all. Re-analyze the job to classify them and push again. A failure that matches no item in the launch cannot be pushed at all, so it is named in the server log rather than in `errors`, which lists only items that failed to push: if a test you expected to reach the launch is missing altogether, confirm the job name and build number match the Report Portal launch and look for that log line.

## Related Pages

- [Reviewing and Classifying Failures](review-and-classify-failures.html)
- [Collaborating on Results](collaborate-on-results.html)
- [Managing Your Account and Notifications](manage-account-and-notifications.html)
- [Managing Users and Server Settings](manage-users-and-server-settings.html)
- [CLI Command Reference](cli-reference.html)
