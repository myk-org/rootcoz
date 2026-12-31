import { api, ApiError, isExpectedTokenSyncError } from './api'

/** Persist tracker tokens to the server. Best-effort — errors are logged, not thrown,
 * except a 409 GitLab instance-change conflict when `expectedGitlabUrl` was supplied.
 *
 * Sends all five fields every time: the server clears a field it receives as an
 * empty string and keeps one it never receives, so skipping an all-empty save
 * would make a cleared token impossible to remove (#294).
 */
export async function persistTokensToServer(
  gh: string,
  gl: string,
  je: string,
  jt: string,
  jst: string,
  expectedGitlabUrl?: string,
): Promise<void> {
  try {
    await api.put('/api/user/tokens', {
      github_token: gh,
      gitlab_token: gl,
      jira_email: je,
      jira_token: jt,
      jira_sa_token: jst,
      ...(expectedGitlabUrl !== undefined ? { expected_gitlab_url: expectedGitlabUrl } : {}),
    })
  } catch (err) {
    if (expectedGitlabUrl !== undefined && err instanceof ApiError && err.status === 409) {
      throw err
    }
    if (!isExpectedTokenSyncError(err)) {
      console.error('Failed to sync tokens to server:', err)
    }
  }
}
