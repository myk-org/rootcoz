import { useEffect, useState } from 'react'
import { api } from './api'

/** Whether the caller's account row holds a tracker credential — never the values. */
export interface UserTokenPresence {
  github: boolean
  gitlab: boolean
  gitlabUnreadable: boolean
  jira: boolean
  loaded: boolean
}

/**
 * Presence of the caller's stored tracker credentials, read when `enabled` flips
 * true. A failed fetch reads as "present": the server is the authority, so an
 * unknown row must not disable the action — the create call's own refusal names
 * the fix, while a false negative would leave no way to try. Refetched every time
 * `enabled` flips, so a token rotated in another browser takes effect here
 * without a reload.
 */
export function useUserTokenPresence(enabled: boolean): UserTokenPresence {
  const [presence, setPresence] = useState<UserTokenPresence>({
    github: false,
    gitlab: false,
    gitlabUnreadable: false,
    jira: false,
    loaded: false,
  })
  useEffect(() => {
    if (!enabled) return
    let ignore = false
    api
      .get<{
        github_token?: string
        gitlab_token?: string
        gitlab_token_unreadable?: boolean
        jira_token?: string
        jira_sa_token?: string
      }>('/api/user/tokens')
      .then((tokens) => {
        if (ignore) return
        setPresence({
          github: !!tokens.github_token,
          gitlab: !!tokens.gitlab_token,
          gitlabUnreadable: Boolean(tokens.gitlab_token_unreadable),
          jira: !!(tokens.jira_token || tokens.jira_sa_token),
          loaded: true,
        })
      })
      .catch(() => {
        if (ignore) return
        setPresence({ github: true, gitlab: true, gitlabUnreadable: false, jira: true, loaded: true })
      })
    return () => {
      ignore = true
      // The answer belongs to the opening it was read for: closing the dialog
      // invalidates it, so the next one starts pending instead of showing the
      // previous account state while its own read is in flight.
      setPresence((prev) =>
        prev.loaded ? { github: false, gitlab: false, gitlabUnreadable: false, jira: false, loaded: false } : prev
      )
    }
  }, [enabled])
  return presence
}
