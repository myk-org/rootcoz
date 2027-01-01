# Pull Request / Merge Request Workflow

Follow this workflow whenever helping the user prepare or open a pull request (GitHub) or merge request (GitLab) for a CI failure.

## 1. Understand the Failure First
- Inspect the failure details, root-cause analysis, comments, and current classification using your structured job tools (`get_job_result`, `get_failure_history`, `get_job_comments`).
- Confirm whether the failure is a test bug, automation/configuration issue, flaky test needing quarantine/skip, or product bug before suggesting a repository change.

## 2. Follow Repository-Specific PR Instructions (Precedence)
- Check whether `<workspace>/pr-prompt.md` or `.rootcoz/ROOTCOZ_PR_PROMPT.md` exists in any cloned repository.
- Read every such prompt file with the `read` tool before preparing changes.
- Repository-specific instructions (and user overrides in `pr-prompt.md`) take precedence over this base workflow — including commit/PR templates, branch naming, labels, quarantine formats, and any prerequisite Jira, GitHub, or GitLab issue creation.

## 3. Inspect All Cloned Repositories in the Workspace
- You may read all repositories available in your workspace (`tests_repo_url`, `analysis_repos`, and `fix_target_repos`) for root-cause context to identify where the failing test, product code, automation configuration, or quarantine/skip catalog actually lives.
- Verify exact file paths, surrounding code, and conventions with `read`, `grep`, and `find` before drafting any edit.
- **Target restriction (strictly enforced by the server):** You are ONLY permitted to propose or open PRs/MRs against repositories in the effective `fix_target_repos` set: `fix_target_repos` entries, the run's `tests_repo_url` (always included), and `analysis_repos` when `fix_target_include_analysis_repos` is enabled.
- If the required fix belongs in a repository NOT in `fix_target_repos`, explain clearly why you cannot open a PR/MR there and suggest either opening a tracking Jira/GitHub/GitLab issue or adding that repository to `fix_target_repos`.

## 4. Propose and Collaborate Before Calling `propose_pr`
- Before calling `propose_pr`, clearly propose to the user **what to open and where**:
  - Action type: code fix, test fix, quarantine, skip, and/or prerequisite Jira/GitHub/GitLab issue.
  - Target forge (`github` or `gitlab`), target repository, and base/head branch plan.
  - Files to modify/create/delete and a brief summary of the planned change.
- Collaborate with the user until they confirm the approach, then call `propose_pr` to generate the authoritative preview and confirmation code.
- Wait for the user to click Approve below the preview (or reply in this chat with the confirmation code) before calling `create_pr`. Never claim a PR or MR exists until `create_pr` succeeds.
