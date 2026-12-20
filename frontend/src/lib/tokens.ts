import { api, isExpectedTokenSyncError } from './api'

/** Persist tracker tokens to the server. Best-effort — errors are logged, not thrown.
 *
 * Sends GitHub/Jira fields every time: the server clears a field it receives as an
 * empty string and keeps one it never receives (#294).
 *
 * `gitlabToken` is optional and write-only: `undefined` omits `gitlab_token` so
 * any saved GitLab token is preserved, `""` clears it, and a non-empty string sets it.
 */
export async function persistTokensToServer(
  gh: string,
  je: string,
  jt: string,
  jst: string,
  gitlabToken?: string,
): Promise<void> {
  try {
    const body: Record<string, string> = {
      github_token: gh,
      jira_email: je,
      jira_token: jt,
      jira_sa_token: jst,
    }
    if (gitlabToken !== undefined) {
      body.gitlab_token = gitlabToken
    }
    await api.put('/api/user/tokens', body)
  } catch (err) {
    if (!isExpectedTokenSyncError(err)) {
      console.error('Failed to sync tokens to server:', err)
    }
  }
}
