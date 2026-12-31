import { useState, useEffect, useCallback, type FormEvent } from 'react'
import { api, ApiError, extractApiDetail, isExpectedTokenSyncError } from '@/lib/api'
import { persistTokensToServer } from '@/lib/tokens'
import { setUsername, getUsername } from '@/lib/cookies'
import { Card, CardContent } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Button } from '@/components/ui/button'
import { SectionDivider } from '@/components/shared/SectionDivider'
import { type TokenValidationResult } from '@/components/shared/TokenField'
import { CONTROL_CLASS } from '@/lib/controlStyles'
import { TrackerTokensFields } from '@/components/shared/TrackerTokensFields'
import { NotificationToggle } from '@/components/shared/NotificationToggle'
import { useAuth } from '@/lib/auth'

interface ProfileFormProps {
  onSaved: () => void | Promise<void>
  /** When true, the username field is read-only (settings page — user is already authenticated) */
  readOnlyUsername?: boolean
}

export function ProfileForm({ onSaved, readOnlyUsername }: ProfileFormProps) {
  const { username: authUsername, role } = useAuth()
  // Tracker tokens are a reviewer capability (server requires reviewer+), so viewers
  // get neither the fields nor any token save/sync path.
  const isViewer = role === 'viewer'
  const [initialUsername] = useState(() => readOnlyUsername && authUsername ? authUsername : getUsername())
  const [username, setUsernameValue] = useState(initialUsername)
  const [rotating, setRotating] = useState(false)
  const [rotateError, setRotateError] = useState<string | null>(null)
  const [newApiKey, setNewApiKey] = useState('')
  const [keyCopied, setKeyCopied] = useState(false)
  // Empty until the server answers: the browser keeps no trailer-token copy.
  const [githubToken, setGithubTokenValue] = useState('')
  const [gitlabToken, setGitlabTokenValue] = useState('')
  const [jiraEmail, setJiraEmailValue] = useState('')
  const [jiraToken, setJiraTokenValue] = useState('')
  const [jiraSaToken, setJiraSaTokenValue] = useState('')
  const [validatingGithub, setValidatingGithub] = useState(false)
  const [validatingGitlab, setValidatingGitlab] = useState(false)
  const [validatingJira, setValidatingJira] = useState(false)
  const [validatingJiraSa, setValidatingJiraSa] = useState(false)
  const [githubValidation, setGithubValidation] = useState<TokenValidationResult | null>(null)
  const [gitlabValidation, setGitlabValidation] = useState<TokenValidationResult | null>(null)
  const [jiraValidation, setJiraValidation] = useState<TokenValidationResult | null>(null)
  const [jiraSaValidation, setJiraSaValidation] = useState<TokenValidationResult | null>(null)

  const [saving, setSaving] = useState(false)
  const [usernameError, setUsernameError] = useState<string | null>(null)
  const [tokensLoaded, setTokensLoaded] = useState(false)
  /** True once the server actually answered: only then do the fields describe
   *  what is stored, and only then may a save write them back. */
  const [tokensHydrated, setTokensHydrated] = useState(false)
  /** Shown when the account read failed: the fields are unknown, not empty. */
  const [tokensError, setTokensError] = useState<string | null>(null)
  /** Token values as last returned by the server. A save only re-validates what
   *  differs from these, so an untouched stored credential is not re-checked and
   *  a stale browser-cached one is (#294). */
  const [baseline, setBaseline] = useState({ gh: '', gl: '', je: '', jt: '', jst: '' })
  const [gitlabUrl, setGitlabUrl] = useState('')
  const [gitlabUrlLoaded, setGitlabUrlLoaded] = useState(false)
  const [gitlabTokenUnreadable, setGitlabTokenUnreadable] = useState(false)
  const [clearingUnreadableGitlab, setClearingUnreadableGitlab] = useState(false)

  const hydrateTokensFromServer = useCallback(async () => {
    try {
      const tokens = await api.get<{
        github_token: string
        gitlab_token?: string
        gitlab_token_unreadable?: boolean
        jira_email: string
        jira_token: string
        jira_sa_token: string
      }>('/api/user/tokens')
      const server = {
        gh: (tokens.github_token || '').trim(),
        gl: (tokens.gitlab_token || '').trim(),
        je: (tokens.jira_email || '').trim(),
        jt: (tokens.jira_token || '').trim(),
        jst: (tokens.jira_sa_token || '').trim(),
      }
      // The server is the only source: its value is both what the fields show
      // and the baseline a save compares against, so an untouched credential is
      // never re-validated and a stale value cannot win (#294).
      setBaseline(server)
      setGitlabTokenUnreadable(Boolean(tokens.gitlab_token_unreadable))
      setTokensHydrated(true)
      setTokensError(null)
      // Only fill a field the user has not typed into yet (empty): a slow read
      // must not throw away an edit started before it landed.
      setGithubTokenValue((prev) => prev || server.gh)
      setGitlabTokenValue((prev) => prev || server.gl)
      setJiraEmailValue((prev) => prev || server.je)
      setJiraTokenValue((prev) => prev || server.jt)
      setJiraSaTokenValue((prev) => prev || server.jst)
    } catch (err) {
      // 401 (no cookie yet) and 404 (account has no DB row, e.g. unregistered
      // user or bootstrap admin) are expected and skip console.error noise;
      // still surface the server's detail in the banner so no failure is silent.
      if (!isExpectedTokenSyncError(err)) {
        console.error('Failed to hydrate tokens from server:', err)
      }
      const detail = extractApiDetail(err)
      setTokensError(
        detail
          ? `Could not read your saved tracker credentials: ${detail}`
          : 'Could not read your saved tracker credentials.',
      )
    }
  }, [])

  useEffect(() => {
    if (!initialUsername) {
      setTokensLoaded(true) // no user yet, nothing to load
      return
    }
    hydrateTokensFromServer().finally(() => setTokensLoaded(true))
  // eslint-disable-next-line react-hooks/exhaustive-deps -- initialUsername (lazy useState) and hydrateTokensFromServer (useCallback) are stable; run once on mount
  }, [])

  useEffect(() => {
    if (isViewer) return
    let ignore = false
    api
      .get<{ gitlab_url?: string }>('/api/default-server-settings')
      .then((settings) => {
        if (!ignore) {
          setGitlabUrl(settings?.gitlab_url ?? '')
          setGitlabUrlLoaded(true)
        }
      })
      .catch((err) => {
        // Best-effort: never disrupt token hydration or save.
        if (!isExpectedTokenSyncError(err)) {
          console.debug('Failed to load default server settings for GitLab token link:', err)
        }
      })
    return () => {
      ignore = true
    }
  }, [isViewer])

  async function refreshTokensFromServer() {
    await hydrateTokensFromServer()
  }

  async function handleClearUnreadableGitlabToken() {
    setClearingUnreadableGitlab(true)
    setTokensError(null)
    try {
      await api.put('/api/user/tokens', { gitlab_token: '' })
      setGitlabTokenUnreadable(false)
      setGitlabTokenValue('')
      setBaseline((prev) => ({ ...prev, gl: '' }))
      setGitlabValidation(null)
      setTokensError(null)
    } catch (err) {
      const detail = extractApiDetail(err)
      setTokensError(
        detail
          ? `Could not clear the unreadable GitLab token: ${detail}`
          : 'Could not clear the unreadable GitLab token.',
      )
    } finally {
      setClearingUnreadableGitlab(false)
    }
  }

  async function handleRotateKey() {
    setRotating(true)
    setRotateError(null)
    setNewApiKey('')
    try {
      const result = await api.post<{ new_api_key: string }>('/api/auth/rotate-key')
      setNewApiKey(result.new_api_key)
    } catch (err) {
      setRotateError(extractApiDetail(err) ?? (err instanceof Error ? err.message : 'Failed to rotate key'))
    } finally {
      setRotating(false)
    }
  }

  async function handleSubmit(e: FormEvent) {
    e.preventDefault()
    const trimmed = username.trim()
    if (!readOnlyUsername && !trimmed) return

    setUsernameError(null)
    setSaving(true)

    // A save writes every credential field, empty ones included (#294). After a
    // failed read the fields do not describe what is stored, so write nothing
    // and do not report success — the banner offers the retry instead.
    if (!isViewer && !tokensHydrated) {
      setSaving(false)
      return
    }

    async function commitProfile(trimmedUsername: string) {
      setUsername(trimmedUsername)
      // Nothing is written until the server's own values are known: the fields
      // are empty after a failed read, and sending them would clear every
      // stored credential (#294 clears deliberately, this is not one).
      if (isViewer || !tokensHydrated) return
      // Every field is sent, including empty ones: the server reads an empty
      // field as a clear for that credential (#294).
      const gh = githubToken.trim()
      const gl = gitlabToken.trim()
      const je = jiraEmail.trim()
      const jt = jiraToken.trim()
      const jst = jiraSaToken.trim()
      await persistTokensToServer(gh, gl, je, jt, jst, gitlabUrlLoaded ? gitlabUrl : undefined)
      if (gl !== '') {
        setGitlabTokenUnreadable(false)
      }
    }

    // Block introducing a new GitLab token until the server's configured GitLab
    // URL is known and non-empty, so neither validation nor save can target an
    // unpinned or unseen instance.
    const introducingGitlabToken = !!gitlabToken.trim() && gitlabToken.trim() !== baseline.gl
    if (!isViewer && introducingGitlabToken && (!gitlabUrlLoaded || !gitlabUrl.trim())) {
      setGitlabValidation({
        valid: false,
        username: '',
        message: !gitlabUrlLoaded
          ? 'Could not confirm the server GitLab URL yet. Refresh the page and retry.'
          : 'GitLab URL is not configured on this server.',
      })
      setSaving(false)
      return
    }

    // Validate only what this save introduces. A stored token the user never
    // touched is not re-checked, so an already-invalid credential cannot block
    // clearing a different field (#294).
    const needsGithubValidation =
      !!githubToken.trim() && githubToken.trim() !== baseline.gh && (!githubValidation || !githubValidation.valid)
    const needsGitlabValidation =
      introducingGitlabToken && (!gitlabValidation || !gitlabValidation.valid)
    // Jira authenticates with email + token, so a new pair is worth checking.
    // Clearing the email is not: with no email the backend falls back to bearer
    // auth, so validating that would test a different credential than the one
    // being stored and could block the clear (#294).
    const jiraEmailCleared = !jiraEmail.trim() && baseline.je !== ''
    const needsJiraValidation =
      !!jiraToken.trim() &&
      (jiraToken.trim() !== baseline.jt || (jiraEmail.trim() !== baseline.je && !jiraEmailCleared)) &&
      (!jiraValidation || !jiraValidation.valid)
    // The service account token gets the same pre-save check as the regular
    // Jira credential — a mistyped ATST token must not be saved silently.
    const needsJiraSaValidation =
      !!jiraSaToken.trim() &&
      jiraSaToken.trim() !== baseline.jst &&
      (!jiraSaValidation || !jiraSaValidation.valid)

    if (!isViewer && (needsGithubValidation || needsGitlabValidation || needsJiraValidation || needsJiraSaValidation)) {
      const validations = await Promise.allSettled([
        needsGithubValidation ? validateGithub() : Promise.resolve(),
        needsGitlabValidation ? validateGitlab() : Promise.resolve(),
        needsJiraValidation ? validateJira() : Promise.resolve(),
        needsJiraSaValidation ? validateJiraSa() : Promise.resolve(),
      ])

      const results = validations.map((r) => r.status === 'fulfilled' ? r.value : false)
      if (needsGithubValidation && results[0] === false) { setSaving(false); return }
      if (needsGitlabValidation && results[1] === false) { setSaving(false); return }
      if (needsJiraValidation && results[2] === false) { setSaving(false); return }
      if (needsJiraSaValidation && results[3] === false) { setSaving(false); return }
    }

    try {
      await commitProfile(trimmed)
      // Re-fetch tokens from server before navigating away (onSaved unmounts the component)
      await refreshTokensFromServer()
      await onSaved()
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setGitlabValidation({
          valid: false,
          username: '',
          message: extractApiDetail(err) ?? 'GitLab URL changed on the server. Refresh the page and retry.',
        })
        return
      }
      throw err
    } finally {
      setSaving(false)
    }
  }

  async function validateToken(
    tokenType: 'github' | 'gitlab' | 'jira',
    payload: Record<string, string>,
    setValidating: (v: boolean) => void,
    setValidation: (r: TokenValidationResult | null) => void,
  ): Promise<boolean> {
    setValidating(true)
    setValidation(null)
    try {
      const result = await api.post<TokenValidationResult>('/api/validate-token', {
        token_type: tokenType,
        ...payload,
      })
      setValidation(result)
      return result.valid
    } catch {
      setValidation({ valid: false, username: '', message: 'Validation request failed' })
      return false
    } finally {
      setValidating(false)
    }
  }

  function validateGithub(): Promise<boolean> {
    return validateToken('github', { token: githubToken.trim() }, setValidatingGithub, setGithubValidation)
  }

  function validateGitlab(): Promise<boolean> {
    return validateToken(
      'gitlab',
      { token: gitlabToken.trim(), expected_gitlab_url: gitlabUrl },
      setValidatingGitlab,
      setGitlabValidation,
    )
  }

  function validateJira(): Promise<boolean> {
    const email = jiraEmail.trim()
    return validateToken('jira', email ? { token: jiraToken.trim(), email } : { token: jiraToken.trim() }, setValidatingJira, setJiraValidation)
  }

  function validateJiraSa(): Promise<boolean> {
    // The backend detects the ATST prefix and validates against the scoped
    // Atlassian gateway — no email is involved for service account tokens.
    return validateToken('jira', { token: jiraSaToken.trim() }, setValidatingJiraSa, setJiraSaValidation)
  }

  return (
    <Card className="border-border-muted">
      <CardContent className="p-5">
        <form onSubmit={handleSubmit} className="space-y-4">
          <fieldset disabled={saving || clearingUnreadableGitlab || validatingGithub || validatingGitlab || validatingJira || validatingJiraSa} className="space-y-4">
          {/* Username field */}
          <div className="space-y-1.5">
            <label
              htmlFor={readOnlyUsername ? undefined : 'username'}
              className="block font-display text-xs font-medium uppercase tracking-widest text-text-secondary"
            >
              Username
            </label>
            {readOnlyUsername ? (
              // Read-only stand-in for the Input above: same control shape.
              <div className={`${CONTROL_CLASS} flex items-center px-3`}>
                <span className="font-mono text-sm text-text-primary">{username}</span>
              </div>
            ) : (
              <Input
                id="username"
                value={username}
                onChange={(e) => { setUsernameValue(e.target.value); setUsernameError(null) }}
                placeholder="e.g. jdoe"
                autoFocus
                autoComplete="username"
                className="h-10 font-mono"
              />
            )}
            {usernameError && (
              <p className="text-xs text-signal-red">{usernameError}</p>
            )}
          </div>

          {readOnlyUsername && (
            <>
              <SectionDivider title="API Key" />
              {newApiKey ? (
                <div className="space-y-3">
                  <div className="rounded-lg border border-signal-orange/30 bg-signal-orange/10 p-4">
                    <p className="text-sm font-medium text-signal-orange">⚠️ Save this API key — you won't see it again!</p>
                    <p className="mt-1 text-xs text-text-tertiary">Your old key has been invalidated. Use this new key to log in.</p>
                  </div>
                  <div className="flex items-center gap-2 rounded-md bg-surface-elevated p-3">
                    <code className="flex-1 font-mono text-sm text-text-primary break-all select-all">{newApiKey}</code>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={async () => {
                        try {
                          await navigator.clipboard.writeText(newApiKey)
                          setKeyCopied(true)
                          setTimeout(() => setKeyCopied(false), 2000)
                        } catch { /* clipboard not available */ }
                      }}
                    >
                      {keyCopied ? 'Copied!' : 'Copy'}
                    </Button>
                  </div>
                </div>
              ) : (
                <div className="space-y-2">
                  <p className="text-xs text-text-tertiary">
                    Generate a new API key. Your current key and all sessions will be invalidated.
                  </p>
                  <Button type="button" variant="outline" className="w-full" disabled={rotating} onClick={handleRotateKey}>
                    {rotating ? 'Rotating...' : 'Rotate API Key'}
                  </Button>
                  {rotateError && (
                    <p className="text-xs text-signal-red">{rotateError}</p>
                  )}
                </div>
              )}
            </>
          )}

          {/* An unsaved edit disables the test button: the endpoint only reads
              the saved row, so testing would silently answer for the old token. */}
          {!isViewer && <TrackerTokensFields
            githubToken={githubToken}
            onGithubTokenChange={(v) => { setGithubTokenValue(v); setGithubValidation(null) }}
            gitlabToken={gitlabToken}
            onGitlabTokenChange={(v) => { setGitlabTokenValue(v); setGitlabValidation(null) }}
            jiraEmail={jiraEmail}
            onJiraEmailChange={(v) => { setJiraEmailValue(v); setJiraValidation(null) }}
            jiraToken={jiraToken}
            onJiraTokenChange={(v) => { setJiraTokenValue(v); setJiraValidation(null) }}
            jiraSaToken={jiraSaToken}
            onJiraSaTokenChange={(v) => { setJiraSaTokenValue(v); setJiraSaValidation(null) }}
            jiraSaValidation={jiraSaValidation}
            githubValidation={githubValidation}
            gitlabValidation={gitlabValidation}
            jiraValidation={jiraValidation}
            newPasswordAutoComplete
            testable
            tokensHydrated={tokensHydrated}
            gitlabUrl={gitlabUrl}
            gitlabTokenUnreadable={gitlabTokenUnreadable}
            clearingUnreadableGitlab={clearingUnreadableGitlab}
            onClearUnreadableGitlabToken={handleClearUnreadableGitlabToken}
            unsaved={{
              github: githubToken.trim() !== baseline.gh,
              gitlab: gitlabToken.trim() !== baseline.gl,
              jira:
                jiraEmail.trim() !== baseline.je ||
                jiraToken.trim() !== baseline.jt ||
                jiraSaToken.trim() !== baseline.jst,
            }}
          />}

          {!isViewer && tokensError && (
            <div className="flex items-center justify-between gap-2 rounded-md border border-signal-red/30 bg-signal-red/10 px-3 py-2">
              <p className="text-xs text-signal-red">{tokensError}</p>
              <Button type="button" variant="outline" size="sm" onClick={refreshTokensFromServer}>
                Retry
              </Button>
            </div>
          )}

          <Button type="submit" className="w-full" disabled={(!readOnlyUsername && !username.trim()) || saving || clearingUnreadableGitlab || validatingGithub || validatingGitlab || validatingJira || validatingJiraSa || !tokensLoaded}>
            {saving ? 'Saving...' : 'Save'}
          </Button>
          </fieldset>

          {/* Push Notifications */}
          {initialUsername && <NotificationToggle />}

        </form>
      </CardContent>
    </Card>
  )
}
