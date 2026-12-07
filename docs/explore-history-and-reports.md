# Exploring History and Reports

Use RootCoz's history views when you need to answer two practical questions quickly: has this failure happened before, and is it part of a broader trend? These screens help you move from one test failure to per-test history and then out to filtered team summaries.

## Prerequisites
- You are signed in to RootCoz.
- At least one analysis result already exists. See [Submitting Analyses](submit-analyses.html) for details.
- Your account has access to `Reports` if you want the team summary views.

## Quick Example
```bash
rootcoz history failures --search tests.test_auth.test_login
rootcoz history test "tests.test_auth.test_login"
rootcoz reports totals --team alpha --from 2025-01-01 --to 2025-06-01 --review-status reviewed
```

Use the first command to find matching failures, the second to inspect one test over time, and the third to compare reviewed work for one team in a date window.

## Step-by-Step
1. Start in the right place.

| If you want to... | Open | Best for |
| --- | --- | --- |
| Check one failing test or result | `History` | Repeats, classifications, and recent runs |
| Compare filtered job totals across teams or releases | `Reports` | Dates, metadata, labels, and review progress |
| See where reviewers changed RootCoz's answer | `Reports` | Classification override patterns |
| See what follow-up work already exists | `Reports` | GitHub and Jira issue summaries |

2. Search recurring failures in `History`.
Open `History`, use the search box to narrow the table by test name, error message, or top-level/child job name, then add a classification filter or date range if the list is still noisy. Click a row to open that result, or click the test name itself to open that test's dedicated history page.

3. Read the test history page.
Start with `Failure Rate`, `Total Runs`, `Passes`, `Failures`, `Skipped` (shown when non-zero), and `Consecutive` to understand whether the test is stable, degrading, or repeatedly broken. Counts reflect recorded passing, skipped, and failing runs, and `Consecutive` tracks the true failing-build streak broken by passes (skipped runs neither break nor extend the streak). Then read the classification badges, comments, `First seen`, and `Last seen`, and open any row in `Recent Runs` to jump back to a specific result.

4. Move to `Reports` for broader trends.
Choose `Total Failures` when you want summary counts, `Classification Overrides` when you want review changes, or `Issues Created` when you want follow-up visibility. Use the filters across the top — `All teams`, `All tiers`, `All versions`, any admin-defined tag facet dropdowns (with live per-option match counts; OR within a facet, AND across facets), `All statuses`, `Review:`, the date range picker, and the `Tags:` include/exclude chips — to narrow the slice.

> **Note:** If you leave the status filter empty, report summaries start with completed jobs only.

5. Read the report detail that matches your question.
In `Total Failures`, expand `Job Details` to compare jobs in the current slice. In `Classification Overrides`, check the summary cards above the transition groups for separate human-reviewed accuracy, error-group accuracy, and auto-reviewed counts, then expand a transition group such as `CODE ISSUE → PRODUCT BUG` to see which tests changed, on which axis (`Root Cause` or `Pattern`), and who changed them; in `Issues Created`, open the external issue link or the linked result to inspect the original analysis.

When you find a specific result you want to confirm or correct, see [Reviewing and Classifying Failures](review-and-classify-failures.html) for details.

## Advanced Usage
Use the CLI when you want repeatable lookups or want to save filters in shell history. Job-name filters and lookups (`history test --job-name`, `history stats`, and `history failures --job-name` / `--search`) match both top-level and child job names.

```bash
rootcoz history failures --classification "INFRASTRUCTURE" --limit 50
rootcoz history test "tests.test_auth.test_login" --limit 50
rootcoz history stats "test-job"
rootcoz reports overrides --status completed --tags nightly,smoke
rootcoz reports issues --team alpha --review-status reviewed
```

> **Tip:** The `Dashboard` and `History` pages keep their active filters, view options, and pagination in the URL, and `Reports` keeps its active tab and filters in the URL, so you can refresh, bookmark, or share the same filtered view.

Saved report presets appear directly under `Reports` in the sidebar, grouped into `Server` and `User` when those groups have entries; both `Reports` and its shortcuts are shown only when your account has reports access (admins always do). Clicking `Reports` opens the page, while its chevron and the `Server`/`User` headers toggle the shortcut lists and remember your open or closed choices per signed-in user in browser storage. Creating, updating, renaming, and deleting presets stays in the `Presets` menu on the filter bar — see [Tracking Analysis Progress](track-analysis-progress.html) for full preset and sidebar disclosure details.

See [CLI Command Reference](cli-reference.html) for all flags, or see [API Endpoint Reference](api-reference.html) if you want to script the same lookups.

## Troubleshooting
- I do not see `Reports` in the sidebar.  
  Reports access is a separate flag from your role. Ask an administrator to grant reports access, then reload the page. Admins always have it.

- `History` is empty for a test I expect to find.  
  Remove the classification filter, widen the date range, or search with the full test name. If the runs you remember are simply gone, results retention may have pruned them — `results_retention_days` / `results_max_rows` delete whole analyses, and there is no tombstone. Check what a pass removed with `rootcoz admin audit list --action storage.results_retention`, and what a pass *would* remove with `rootcoz admin retention preview`. See [Managing Users and Server Settings](manage-users-and-server-settings.html).

- A report looks smaller than expected.  
  Add the statuses you care about, then re-check your team, version, and label filters. Reports aggregate the surviving rows only, so they cannot tell "no failures that day" from "those analyses were pruned" — if results retention is on, that is the first thing to check.

- There is no data to explore yet.  
  Run an analysis first. See [Submitting Analyses](submit-analyses.html) for details.

## Related Pages

- [Reviewing and Classifying Failures](review-and-classify-failures.html)
- [Creating Follow-Up Issues and Pushing Results](create-follow-up-issues-and-push-results.html)
- [Submitting Analyses](submit-analyses.html)
- [Use Server Chat for Cross-Job Analysis](use-server-chat-for-cross-job-analysis.html)
- [CLI Command Reference](cli-reference.html)