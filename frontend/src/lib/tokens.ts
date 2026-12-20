import { api, extractApiDetail, isExpectedTokenSyncError } from './api'

export interface PersistTokensResult {
  ok: boolean
  error?: string
}

/** Persist tracker tokens to the server.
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
): Promise<PersistTokensResult> {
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
    return { ok: true }
  } catch (err) {
    if (!isExpectedTokenSyncError(err)) {
      console.error('Failed to sync tokens to server:', err)
    }
    return {
      ok: false,
      error: extractApiDetail(err) ?? 'Could not save tracker tokens.',
    }
  }
}
