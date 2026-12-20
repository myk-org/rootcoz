# Reviewing and Classifying Failures

Use the report page when you need to decide whether RootCoz got a failure right and save the final answer your team should trust. This is where you compare the AI’s reasoning, finish human review, and correct the labels before the result drives follow-up work or downstream reporting.

## Prerequisites
- A completed analysis result.
- A signed-in account with at least the `reviewer` role, since `PUT /results/{job_id}/reviewed` requires one and a `viewer` receives `403`.
- `reviewer`, `operator`, or `admin` access to change a failure's classification or pattern.
- `operator` or `admin` access if you plan to re-analyze a job or a single failure.
- If you want to use the CLI examples, a configured CLI profile.

See [Tracking Analysis Progress](track-analysis-progress.html) for details. See [Automating Common Tasks with the CLI](automate-common-tasks-with-the-cli.html) for details.

## Quick Example
```bash
rootcoz results review-status JOB_ID
rootcoz results set-reviewed JOB_ID --test "TEST_NAME" --reviewed
rootcoz override-classification JOB_ID --test "TEST_NAME" --classification "PRODUCT BUG"
rootcoz override-pattern JOB_ID --test "TEST_NAME" --pattern "REGRESSION"
```

Use this when you already know the job ID and test name and only need to confirm review state, mark the failure reviewed, and correct both labels. The rest of this page shows the same workflow in the web report, where you can inspect grouped failures and compare AI reasoning first.

## Step-by-Step
1. Open the result you want to review.

   Start from a completed job in the dashboard or history. If you need to find an older run or a recurring failure first, see [Exploring History and Reports](explore-history-and-reports.html) for details.

2. Triage the report header before you open individual failures.

   The header shows total failures, review progress, and the AI used for the run. If peer analysis was enabled, the `Peer Analysis` summary near the top also shows how many debates reached `Consensus` and how many did not. The dashboard's `Review` filter narrows this list: `Has unreviewed` holds the full remaining triage queue (nothing reviewed plus partially reviewed), while `Partially reviewed` shows only the runs already in flight.

   If a banner reads `N failure(s) have no usable analysis`, at least one failure was stored without a classification. An answer is only accepted as an analysis when it names `CODE ISSUE`, `PRODUCT BUG`, or `INFRASTRUCTURE`; a reply that only narrates the failure is retried, and when the retries carry no classification either the failure is stored as *analysis incomplete* with the reason in `analysis_error`. The model's narration is never used as the diagnosis, so these failures have nothing to review — `Re-Analyze` in the banner re-runs the job and classifies them, and it needs `operator` or `admin`. The same count travels as `result.incomplete_count` (see [API Endpoint Reference](api-reference.html)), on dashboard rows, and in `rootcoz results incomplete` (see [CLI Command Reference](cli-reference.html)).

3. Expand one failure card and confirm the scope.

   A card can represent one failing test or several tests with the same error. When a group contains more than one test, RootCoz shows `Affected Tests` and gives you a group-level `Review All` button.

> **Note:** Review state is tracked per test, but classification and pattern changes apply to the whole same-error group. Check `Affected Tests` before you change a grouped card.

4. Compare the current answer with the evidence.

   Start with `Analysis`, then read `Artifacts Evidence`. If the failure has been re-run before, open `Previous Analysis` to compare the earlier answer with the current one.

   If peer analysis was enabled, expand `Peer Analysis` on the failure card to inspect each round and see whether the models agreed. A round that produced no usable review shows a `Failed` badge and the sanitized reason, while a round that finished its review despite a transient mid-turn error shows a `Turn warning` badge with the warning detail. A failed round's stored answer keeps the line breaks the model wrote: a log excerpt or a list of suspects reads as it was written, not as one run-on line. This is the fastest way to decide whether the current answer looks solid or needs correction.

5. Mark the review complete.

   Click `Review` on a single failure when you are satisfied with it. On grouped cards, use `Review All` when the whole group is ready, or review individual tests from the `Affected Tests` list if only part of the group is ready.

   The button changes to `Reviewed` and shows who reviewed it last and when it was first reviewed (`by <user> · first reviewed <timestamp>`); the tooltip says the same. The timestamp is labelled as the first review because the two are independent: reopening the failure and marking it again preserves the original moment, and a re-mark by someone else shows their name next to that first-review moment, not their own. Only a review recorded before reviews carried a timestamp shows just the reviewer. Click it again if you need to reopen the failure.

6. Correct the labels when the default answer is wrong.

   Use the `Classify` row on the failure card to change the root cause and the failure pattern.

   | Change this | Choices | Use it when |
   | --- | --- | --- |
   | Root cause | `CODE ISSUE`, `PRODUCT BUG`, `INFRASTRUCTURE` | The AI blamed the wrong owner or system |
   | Pattern | `NEW`, `REGRESSION`, `FLAKY`, `INTERMITTENT`, `KNOWN BUG`, `PERSISTENT` | The root cause is right, but the failure's behavior over time is wrong |

   > **Note:** Direct human root-cause overrides — whether made on an analyzed job or an ingest-only submission (`POST /submit`) — carry forward to later runs of the same test and parent job (`POST /analyze` and `POST /submit`) whenever the failure's error signature matches. Carried-forward copies do not chain onto subsequent runs, and any manual classification already set on a submitted job is preserved if you later run `POST /results/{job_id}/analyze`.

7. Repeat the same flow inside child jobs when the report contains nested failures.

   If the result includes a `Child Jobs` section, expand the relevant job and review it the same way. Review and classification controls stay scoped to that child job instead of the top-level failure list.

8. Finish the job after everything is reviewed.

   When every failure in the result is marked reviewed and Report Portal is available, RootCoz prompts you to update Report Portal. If you need to create or link follow-up issues after the review is final, see [Creating Follow-Up Issues and Pushing Results](create-follow-up-issues-and-push-results.html) for details.

## Advanced Usage
Use re-analysis when you want a better answer, not just a different badge. `Re-Analyze` in the page header creates a new result for the whole job, while `Re-analyze` on a failure card updates only that failure in place and keeps the earlier answer under `Previous Analysis`.

If peer analysis showed disagreement, or if the explanation is thin, re-run with different AI settings instead of stacking manual overrides. You can change the AI provider and model, peer analysis settings, tests repo, additional repositories, Jira search, artifact collection, and raw prompt. See [Configuring Analysis Context](configure-analysis-context.html) for details.

For child-job failures, add child scope in the CLI:

```bash
rootcoz results set-reviewed JOB_ID --test "TEST_NAME" --reviewed --child-job "CHILD_JOB" --child-build 12345
rootcoz override-pattern JOB_ID --test "TEST_NAME" --pattern "KNOWN_BUG" --child-job "CHILD_JOB" --child-build 12345
```

> **Tip:** The UI label `KNOWN BUG` uses the CLI value `KNOWN_BUG`.

Use `--not-reviewed` instead of `--reviewed` when you need to reopen a failure from the terminal. See [CLI Command Reference](cli-reference.html) for details.

The `AI Spend` section of the report page attributes what the job spent: a breakdown by stage (primary, peer, revision, agent routing, cross-failure), failed-call cost, primary cost per unique failure group with the number of tests sharing it, and peer cost per debate round and agent. Cache tokens are shown apart from input/output because they are not billed the same way. Anything the server cannot attribute — cost it never recorded, or usage from an older run — is reported as unavailable or `N/A`, never as zero, so hover any average to see the exact denominator.

## Troubleshooting
- `I can open the report but my changes are rejected.`  
  Changing the root cause or pattern needs `reviewer` access or above (`Reviewer access required. Viewers cannot perform this action.`), and re-analysis needs `operator` or `admin` (`Operator access required.`).

- `The report shows "N failure(s) have no usable analysis".`  
  The model answered without a classification, so RootCoz stored the failure as analysis incomplete instead of treating its narration as a diagnosis. Use `Re-Analyze` to re-run the job, or `rootcoz results incomplete` to list every job in that state.

- `I need to know what the model actually answered.`  
  At the default `LOG_LEVEL=INFO` the server logs only the answer's length and a 12-character SHA-256 fingerprint — never the text, because narration can quote CI logs, artifacts or credentials. Raise `LOG_LEVEL` to `DEBUG` and the *whole* answer is logged, scrubbed first: `AI answer with no usable classification (scrubbed): …` for the analysis call, and `Peer analysis: main AI answer with no usable classification (scrubbed): …` when the main model narrated during a peer debate. Neither path stores the answer on the job, and it is never forwarded to another provider.

- `My change affected several tests.`  
  That card represents a same-error group. RootCoz applies classification and pattern changes across the whole group, so confirm the `Affected Tests` list before you save.

- `The label changed, but the explanation still needs work.`  
  Overrides update the labels immediately, but they do not replace the full AI narrative. Use `Re-analyze` if you want a fresh explanation that matches your corrected label.

- `A section disappeared after I changed the classification.`  
  That is expected. Switching to `CODE ISSUE` removes old bug-report content, switching to `PRODUCT BUG` removes old suggested-fix content, and switching to `INFRASTRUCTURE` removes both.

- `I never see the Report Portal prompt.`  
  The `All failures reviewed` prompt only appears when every failure in the job is reviewed and at least one exporter is enabled for the server — Report Portal, Datadog, or Greenwave. It then offers each enabled exporter's push.

- `What comment is sent on a Greenwave push?`  
  The Greenwave exporter is WaiverDB-only — it never writes to ResultsDB. The push dialog reads the job's stored `waiver` metadata: `Subject type`, `Subject identifier`, and `Product version` are read-only (they were submitted with the analysis — CLI `--waiver-*` flags or the New Analysis `Greenwave / Waiver` section), and the testcase checkboxes come from `waiver.testcases` enriched by a live WaiverDB status check (`GET /api/results/{job_id}/greenwave-status`): already-waived testcases show a `Waived` badge and no checkbox, while un-waived (`waived: false`) testcases appear with checkboxes checked by default. The optional `Additional comment` field takes your own note, and below it the admin-generated `Waiver comment`, rendered from the `GREENWAVE_DEFAULT_WAIVER_COMMENT` template (default `Reviewed by: {reviewed_by}.\nWaived by: {waived_by}.\nGenerated by RootCoz (AI).` — three newline-separated lines — supporting `{reviewed_by}`, `{waived_by}`, `{report_url}`, `{classification}`, `{job_name}`, `{build_number}`), is displayed **read-only** — the backend always includes it in every waiver — and its preview live-updates: any text typed in the `Additional comment` field is appended on a new line at the end of the admin-generated comment; it never replaces or removes it. A partial failure keeps the dialog open with the selection automatically reduced to only the failed testcases (the accepted ones are never re-submitted on retry), and a fully successful push swaps the form for the result summary with a single `Done` button. Pushing still requires all failures in scope to be reviewed — human-reviewed or auto-reviewed by `rootcoz-ai` (a notice banner in the dialog names the auto-reviewed ones); clicking **Push to Greenwave** posts `waived: true` with that comment (admin-generated, plus your additional comment when supplied) to WaiverDB — one waiver per selected testcase. For a pipeline job the prompt pushes the root result only — child jobs carry their own push button and their own waiver form.

## Related Pages

- [Tracking Analysis Progress](track-analysis-progress.html)
- [Collaborating on Results](collaborate-on-results.html)
- [Creating Follow-Up Issues and Pushing Results](create-follow-up-issues-and-push-results.html)
- [Exploring History and Reports](explore-history-and-reports.html)
- [Configuring Analysis Context](configure-analysis-context.html)
