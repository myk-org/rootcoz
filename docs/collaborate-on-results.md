# Collaborating on Results

Use per-job chat and comments when you need to understand one analysis together with other people: ask the AI questions about a specific result, leave context for the next reviewer, and pull teammates into the discussion with `@mentions`. Both features live on a single result page and are scoped to one job.

> **Note:** This page covers chat on one result. For questions that span many jobs — trends, review accuracy, cross-job reporting — use the admin-only Server Chat. See [Use Server Chat for Cross-Job Analysis](use-server-chat-for-cross-job-analysis.html) for details.

## Prerequisites

- A completed analysis result. See [Reviewing and Classifying Failures](review-and-classify-failures.html) for details.
- `reviewer`, `operator`, or `admin` access. Both chat and posting comments are gated at reviewer level.
- An AI provider and model you can select when you start a chat, either your own key or server credentials.
- Optional: a `GitHub Token`, `GitLab Token`, and Jira credentials on your profile if you want the assistant to search GitHub issues and Jira tickets, or file a GitHub, GitLab, or Jira issue for you. See [Managing Your Account and Notifications](manage-account-and-notifications.html) for details.
- For the CLI examples, an authenticated CLI profile. See [Automating Common Tasks with the CLI](automate-common-tasks-with-the-cli.html) for details.

## Quick Example

```bash
rootcoz chat init JOB_ID --provider claude --model claude-opus-4-6
rootcoz chat send JOB_ID "Which failures share the same error signature?"
rootcoz comments add JOB_ID --test "tests.test_auth.test_login" -m "Reproduced locally, see PROJ-1234."
```

`chat init` starts the session and is required: `chat send` needs a provider and model selected and returns `409 Start a new chat session first` until you do. `chat init` waits for the workspace to be ready — up to ten minutes for a large repository set — and while a workspace is being prepared, `chat send` and `chat clear` answer `425` and name the phase being worked on; both work as soon as it finishes. Both `--provider` and `--model` are mandatory options on `chat init` — omitting either fails argument validation before the session is created. Both commands need at least the `reviewer` role.

This asks the job's assistant for a cross-failure answer and leaves the evidence in the result's comment thread for the next reviewer.

## Step-by-Step

### 1. Open the result and start the chat

From the report header, click `Chat`. The button is hidden for viewers, and the chat page opens at `/chat/{job_id}` for the job you came from. The header preselects the provider and model you last used in chat on this account (falling back to the job's analysis pair if none is remembered or available) — check they are the ones you want, or pick another pair — then click `Start Chat`. Chat picks stay scoped to chat and never carry over to new analyses, feedback, or issue creation. There is no reset to the analysed pair here: both fields are required to start, and a session you already started keeps the pair it was started with. `Use server credentials` chooses whose AI key runs the session; the toggle is only available when your account may use server providers.

Starting a chat creates a per-user, per-job workspace and session. RootCoz clones the job's tests repo and any additional repositories, then copies CI build data into that workspace when the source provides it. Chat clones through the same fan-out as an analysis and competes for the same slots: `max_concurrent_repo_clones` is the width for both, and each repository is cloned to `chat_clone_depth` commits (default `1`, because the assistant reads the working tree and never git history). Both are Server Settings; the depth is also settable from the CLI — `rootcoz admin settings set chat_clone_depth 1`, and `rootcoz admin settings history --key chat_clone_depth` shows its changes.

That preparation runs in the background: `Start Chat` returns at once and the page shows a step list — preparing, cloning each repository, fetching CI build data, starting the session — while the server works. While cloning, the step names how many clones are in flight (`cloning 3 of 17`), so a narrow clone width is visible on the page and not only in the server log. The list is the server's own progress, so reloading the page mid-preparation shows the same steps instead of losing them, and the message box becomes usable when the session appears, without another click. Because nothing waits on a proxy timeout, a workspace with many repositories no longer fails to start. A failure is reported as a message in the transcript with `Start Chat` ready to retry. If the server cannot record that message either, **no new message appears in the transcript**, `Start Chat` is still ready to retry, and the server log names the cause. If a repository could not be cloned, the transcript says which ones are missing and the chat still starts. RootCoz keeps that workspace — its sessions, clones and code graph — for as long as the job exists: `New Session` and `rootcoz chat clear` remove it (a clear that did not finish is completed by your next message in that job), and deleting the job removes it (a job removal that did not finish is reclaimed at the next server start). Whether it also outlives a server restart depends on where the server's temp root lives.

> **Note:** Chat history and sessions are scoped to your own account on that job. Two reviewers opening the same result get two separate conversations, and RootCoz pins the provider, model, and credential source you started with for the life of the session.

### 2. Check what the assistant can reach before you ask

The welcome message at the top of a new session lists the resources available for that job — and the transcript names any repository the server could not clone, so a partial workspace is never silent — and the assistant's working context is this one job's result and comments. Its history tools are the exception: `get_failure_history` and `get_classification_history` query by test name across the server and exclude only the current job, so the assistant can pull how a test has failed in *other* jobs. It has read-only filesystem tools (`read`, `ls`, `find`, `grep`, `subagent`) plus authenticated HTTP tools:

| Tool | What it returns |
| --- | --- |
| `get_job_result` | The full result: failures, classifications, AI analysis |
| `get_job_comments` | Comments and review discussion on this job |
| `get_job_tests` | Paginated test entries (`passed`, `skipped`, `failed`) |
| `get_failure_history` | Pass/fail history for one test, plus prior classifications |
| `get_classification_history` | Who changed a test's classification, when, and from what to what, plus `error_signature` / `error_signature_v2` and whether each row is a direct override or carried forward (`is_carried_forward`) |
| `search_jira` / `get_jira_issue` | Jira search and issue lookup — only when your account has Jira credentials |
| `search_github_issues` / `get_github_issue` | GitHub issue and PR search in the test repository — only when your account has a GitHub token |

When the workspace has source or CI data, the assistant can also read the cloned repositories and the build files `console-output.txt`, `build-info.json`, and `build-artifacts/`.

> **Warning:** The assistant has no shell and cannot write or edit files. It reads what RootCoz gave it and calls only the endpoints listed above; it will not execute commands or make changes on your behalf.

### 3. Ask your question

Type in the `Ask a question...` box and press `Enter` to send, `Shift+Enter` for a newline. The answer streams into the bubble as the model writes it, while `Thinking...` with the elapsed time and, for reviewers and above, a `Stop` button stay visible. `Stop` aborts the turn mid-stream and leaves `Aborted by user.` The stored reply is the final text — a reload, or a second tab, shows it whole — so you can close the page and come back later.

> **Tip:** Because the assistant can read the cloned test code, questions like `Why does test_login assert on the old token format?` are often answered faster than asking for a re-analysis with a different model.

A good answer can become the issue itself: ask the assistant to file it — a GitHub issue, a GitLab issue, or a Jira ticket — and it drafts the title and body from the conversation. Filing is two steps: the assistant calls `propose_tracker_issue`, the server posts the preview with a six-character confirmation code to this chat, and only after you reply in the chat with that code does the assistant call `create_github_issue`, `create_gitlab_issue`, or `create_jira_issue`. The issue uses the token saved in your account, so add one in Profile Settings if it says you have none. For GitHub and GitLab the destination `repo` is bounded to this run's repositories — its test repo and additional repos, never the server's `TESTS_REPO_URL` — named as `owner/name` for GitHub or `group/project` / `group/subgroup/project` for GitLab (GitLab offers only the run's repos hosted on the server's `GITLAB_URL`); leave it empty for the test repo. Browser job chat renders `Attach files` disabled with a tooltip, and the assistant's issue-creation tools explicitly refuse file attachments and local paths, because browser chat has no user-controlled local byte-approval flow. To attach log or screenshot files, file from the report page's `GitHub Issue`, `GitLab Issue`, or `Jira Ticket` dialog, the header `Feedback` dialog, or the terminal CLI workflow using repeatable `--attach PATH` on `rootcoz propose-chat-issue` and `rootcoz create-chat-issue`; see [Creating Follow-Up Issues and Pushing Results](create-follow-up-issues-and-push-results.html) and [CLI Command Reference](cli-reference.html).

### 4. Comment on the failure, not just in the chat

Expand a failure card and use the `Add a comment...` box, then click `Post`. Comments are attached to the specific test — including grouped cards, where the comment covers the group you clicked — and they persist independently of any chat session.

Type `@` in the comment box to get a list of usernames you can mention. A mentioned teammate gets a navbar badge and unread entry in `Mentions`; if web push is configured on the server, they also get a push notification.

Jira keys and GitHub PR links pasted into a comment are enriched with their current status as a badge next to the link.

> **Note:** After you post, RootCoz checks whether the comment suggests the failure is already resolved. If it does, it asks `Mark as reviewed?` and you confirm. That suggestion never marks anything on its own.

### 5. Delete or clear when you are done

Comments show a delete control to their author; admins can delete any comment. For chat, `New Session` clears your messages, session, and cloned repositories for that job so you can start again with a different model. While a workspace is being prepared, `New Session` — like sending a message — answers `425` and names the phase; it works once the preparation finishes.

> **Warning:** `New Session` deletes your chat history for that job. It is per-user, so it does not touch a colleague's conversation.

### 6. Use the same workflow from the CLI

```bash
rootcoz chat init JOB_ID --provider claude --model claude-opus-4-6
rootcoz chat send JOB_ID "Which failures are infrastructure rather than code issues?"
rootcoz chat history JOB_ID --limit 20
rootcoz chat abort JOB_ID
rootcoz chat clear JOB_ID
rootcoz chat close JOB_ID

rootcoz comments list JOB_ID
rootcoz comments add JOB_ID --test "tests.test_auth.test_login" -m "Fixed in PROJ-1234."
rootcoz comments delete JOB_ID 42
```

`chat send` waits for the assistant reply and prints it; when the server accepted the turn with a recorded error it also prints the whole answer followed by a `Note: This reply may be incomplete — the AI provider reported: …` line, so a partial reply never reads as a finished one (the same notice is a `[SYSTEM]` row in `rootcoz chat history`). It exits with `1` when the answer failed, was aborted or did not arrive in time, so a script can rely on the exit code. `chat close` tells the server you left the page, while `chat clear` removes the conversation.

## Advanced Usage

Check your mention inbox and tracker status from the terminal:

```bash
rootcoz mentionable-users
rootcoz mentions --unread --limit 20
rootcoz mentions-mark-read --ids 91,92
rootcoz mentions-mark-all-read
rootcoz results enrich-comments JOB_ID
```

`enrich-comments` re-reads the status of the Jira tickets and GitHub PRs found in that job's comments, though a repeat read may be served from the server's short-lived per-job cache (see [API Reference](api-reference.html#comments-and-mentions)); `analyze-comment-intent` returns the reviewed/not-reviewed judgment behind the `Mark as reviewed?` prompt:

```bash
rootcoz analyze-comment-intent "Fixed by updating the token fixture." --job-id JOB_ID
```

These prompts match the tools the job assistant actually has:

| Goal | Example question |
| --- | --- |
| Group related failures | `Which failures share this error signature?` |
| Check flakiness | `Has tests.test_auth.test_login failed in previous runs of this job?` |
| Review the discussion | `What did reviewers say about the failures we marked reviewed?` |
| Trace the change | `Which code in the test repo asserts on the old token format?` |
| Check for existing work | `Is there an open Jira issue for this product bug?` |

Use `--json` on any of these commands when you want machine-readable output. For every flag, see [CLI Command Reference](cli-reference.html) for details. For the raw endpoints, see [API Endpoint Reference](api-reference.html) for details.

## Troubleshooting

- The `Chat` button is missing from the report header.  
  Chat requires `reviewer` access. Viewers can read results and comments but cannot start or use chat.

- `Start Chat` shows a failure message in the transcript.  
  An invalid provider/model selection still answers `422` immediately, before anything is prepared. A refused session no longer answers `422 AI session refused` — it appears in the transcript with that sentence, and `Start Chat` stays available to retry once the cause is fixed: declare the model in that provider's `models.json`, or re-enter the key, or ask an administrator to check the server log. Clearing the chat cannot fix a model the sidecar will not open a session with.   And when a storage error the server cannot retry past interrupts the preparation after `Start Chat` has answered, `Start Chat` ends with the generic preparation-failure message `The chat workspace could not be prepared. Start it again.` — starting it again retries; a momentary lock is retried and does not end the chat. See [Configuration Reference](configuration-reference.html#adding-a-custom-provider) for the `models.json` rule.

- The transcript says some repositories are not in the workspace.  
  Cloning those repositories failed, and the chat started without them: the transcript names them, so the assistant's answers about that code are limited to what is present. Start a new session once the repository can be cloned.

- The assistant says Jira or GitHub search is not available.  
  Those tools need BOTH halves: your own credential (add it on your profile settings page, then start a new chat session so the new tool list is picked up) AND a Jira/GitHub configuration on the server. For GitHub, a job chat additionally needs the run itself to name a repository — a token cannot add one. If saving your credential does not enable it, the cause is one of those two: a run that names no repository (analyse a different run) or a server configuration an administrator has to fix in Server Settings. See [Managing Your Account and Notifications](manage-account-and-notifications.html) for details.

- The assistant's reply is `Error: The AI returned an empty answer.`  
  The model ended its turn without any text. Send the question again, or start a new chat with another model. The tokens of the empty turn still count in the usage.

- The assistant refuses to answer your question.  
  Job chat is scoped to that one analysis. Off-topic questions are rejected by design. For cross-job or server-wide questions, use [Use Server Chat for Cross-Job Analysis](use-server-chat-for-cross-job-analysis.html) for details.

- My teammate is not notified about an `@mention`.  
  The navbar badge and `Mentions` list always update for signed-in users. Browser push notifications additionally require web push to be configured on the server.

- I cannot delete a comment someone else wrote.  
  Deleting is limited to the comment author; admins can delete any comment.

## Related Pages

- [Reviewing and Classifying Failures](review-and-classify-failures.html)
- [Use Server Chat for Cross-Job Analysis](use-server-chat-for-cross-job-analysis.html)
- [Creating Follow-Up Issues and Pushing Results](create-follow-up-issues-and-push-results.html)
- [Managing Your Account and Notifications](manage-account-and-notifications.html)
- [CLI Command Reference](cli-reference.html)
