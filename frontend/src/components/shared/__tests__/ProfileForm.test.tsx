import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '@/lib/api'
import { ProfileForm } from '@/components/shared/ProfileForm'

const apiMock = vi.hoisted(() => ({
  get: vi.fn<(path: string) => Promise<Record<string, unknown>>>(async (path: string) =>
    path === '/api/user/tokens'
      ? { github_token: '', gitlab_token: '', jira_email: '', jira_token: '', jira_sa_token: '' }
      : {},
  ),
  post: vi.fn(async (path: string) => (path === '/api/validate-token' ? { valid: true, username: 'jdoe', message: 'ok' } : {})),
  put: vi.fn(async () => ({})),
  delete: vi.fn(async () => ({})),
  testUserTokens: vi.fn(async () => ({ ok: true, message: 'ok' })),
}))
vi.mock('@/lib/api', async (importActual) => {
  const actual = await importActual<typeof import('@/lib/api')>()
  return { ...actual, api: apiMock }
})

const role = vi.hoisted(() => ({ value: 'viewer' }))
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ username: 'jdoe', role: role.value, isAdmin: false }) }))

function renderForm() {
  const onSaved = vi.fn()
  render(<ProfileForm onSaved={onSaved} readOnlyUsername />)
  return onSaved
}

describe('ProfileForm tracker tokens', () => {
  beforeEach(() => {
    localStorage.clear()
    // mockReset, not mockClear: these tests swap implementations per case and a
    // clear would let one test's response leak into the next.
    apiMock.get.mockReset()
    apiMock.get.mockImplementation(async (path: string) =>
      path === '/api/user/tokens'
        ? { github_token: '', gitlab_token: '', jira_email: '', jira_token: '', jira_sa_token: '' }
        : {},
    )
    apiMock.post.mockReset()
    apiMock.post.mockImplementation(async (path: string) =>
      path === '/api/validate-token' ? { valid: true, username: 'jdoe', message: 'ok' } : {},
    )
    apiMock.put.mockReset()
    apiMock.put.mockImplementation(async () => ({}))
    apiMock.testUserTokens.mockReset()
    apiMock.testUserTokens.mockImplementation(async () => ({ ok: true, message: 'ok' }))
    role.value = 'viewer'
  })

  it('hides tracker-token fields from viewers and never syncs tokens to the server for them', async () => {
    const onSaved = renderForm()
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith('/api/user/tokens'))
    expect(screen.queryByText('Tracker Tokens')).not.toBeInTheDocument()
    expect(screen.queryByLabelText(/GitHub Token/i)).not.toBeInTheDocument()
    expect(screen.queryByLabelText(/GitLab Token/i)).not.toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))

    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(apiMock.put).not.toHaveBeenCalledWith('/api/user/tokens', expect.anything())
    expect(apiMock.post).not.toHaveBeenCalled()
  })

  it('shows tracker-token fields to reviewers, opted out of saved-login autofill', () => {
    role.value = 'reviewer'
    renderForm()
    expect(screen.getByText('Tracker Tokens')).toBeInTheDocument()
    expect(screen.getByLabelText(/GitHub Token/i)).toBeInTheDocument()
    expect(screen.getByLabelText(/GitLab Token/i)).toBeInTheDocument()
    // Chrome must not insert saved logins into these management fields.
    expect(screen.getByLabelText(/GitHub Token/i)).toHaveAttribute('autocomplete', 'new-password')
    expect(screen.getByLabelText(/GitLab Token/i)).toHaveAttribute('autocomplete', 'new-password')
    expect(screen.getByLabelText(/Jira Token/i)).toHaveAttribute('autocomplete', 'new-password')
    expect(screen.getByLabelText(/Jira Service Account Token/i)).toHaveAttribute('autocomplete', 'new-password')
    expect(screen.getByLabelText(/jira email/i)).toHaveAttribute('autocomplete', 'email')
  })

  it('syncs tokens to the server for a reviewer', async () => {
    role.value = 'reviewer'
    const onSaved = renderForm()
    const github = await screen.findByLabelText(/GitHub Token/i)
    await userEvent.clear(github)
    await userEvent.type(github, 'ghp_valid')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(apiMock.put).toHaveBeenCalledWith('/api/user/tokens', expect.objectContaining({ github_token: 'ghp_valid' }))
  })

  it('sends empty strings when a reviewer clears every token', async () => {
    role.value = 'reviewer'
    const onSaved = renderForm()
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(apiMock.put).toHaveBeenCalledWith('/api/user/tokens', {
      github_token: '',
      gitlab_token: '',
      jira_email: '',
      jira_token: '',
      jira_sa_token: '',
      expected_gitlab_url: '',
    })
  })

  it('hydrates, validates, saves, and clears gitlab_token via /api/validate-token and /api/user/tokens', async () => {
    role.value = 'reviewer'
    let storedGitlab = 'glpat_stored'
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === '/api/user/tokens') {
        return { github_token: '', gitlab_token: storedGitlab, jira_email: '', jira_token: '', jira_sa_token: '' }
      }
      if (path === '/api/default-server-settings') {
        return { gitlab_url: 'https://gitlab.example.com' }
      }
      return {}
    })
    const onSaved = renderForm()
    const gitlabHelp = screen.getByText('api', { selector: 'code' }).closest('p')!
    await within(gitlabHelp).findByRole('link', { name: 'Generate token →' })
    const gitlab = await screen.findByLabelText(/GitLab Token/i)
    await waitFor(() => expect(gitlab).toHaveValue('glpat_stored'))

    // Invalid new GitLab token blocks save after POST /api/validate-token
    apiMock.post.mockResolvedValueOnce({ valid: false, username: '', message: 'Invalid GitLab token' })
    await userEvent.clear(gitlab)
    await userEvent.type(gitlab, 'glpat_bad')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() =>
      expect(apiMock.post).toHaveBeenCalledWith('/api/validate-token', {
        token_type: 'gitlab',
        token: 'glpat_bad',
        expected_gitlab_url: 'https://gitlab.example.com',
      }),
    )
    expect(apiMock.put).not.toHaveBeenCalled()
    expect(onSaved).not.toHaveBeenCalled()

    // Valid new GitLab token passes validation and persists via PUT /api/user/tokens
    apiMock.post.mockResolvedValueOnce({ valid: true, username: 'jdoe', message: 'ok' })
    storedGitlab = 'glpat_valid'
    await userEvent.clear(gitlab)
    await userEvent.type(gitlab, 'glpat_valid')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
    expect(apiMock.post).toHaveBeenLastCalledWith('/api/validate-token', {
      token_type: 'gitlab',
      token: 'glpat_valid',
      expected_gitlab_url: 'https://gitlab.example.com',
    })
    expect(apiMock.put).toHaveBeenLastCalledWith(
      '/api/user/tokens',
      expect.objectContaining({ gitlab_token: 'glpat_valid', expected_gitlab_url: 'https://gitlab.example.com' }),
    )

    // Clearing the hydrated GitLab token skips validation and sends gitlab_token: ''
    apiMock.post.mockClear()
    storedGitlab = ''
    await userEvent.clear(gitlab)
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(2))
    expect(apiMock.post).not.toHaveBeenCalledWith('/api/validate-token', expect.anything())
    expect(apiMock.put).toHaveBeenLastCalledWith(
      '/api/user/tokens',
      expect.objectContaining({ gitlab_token: '', expected_gitlab_url: 'https://gitlab.example.com' }),
    )
  })

  it('forwards expected_gitlab_url from /api/default-server-settings on validate and save', async () => {
    role.value = 'reviewer'
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === '/api/user/tokens') {
        return { github_token: '', gitlab_token: '', jira_email: '', jira_token: '', jira_sa_token: '' }
      }
      if (path === '/api/default-server-settings') {
        return { gitlab_url: 'https://gitlab.example.com' }
      }
      return {}
    })
    const onSaved = renderForm()
    const gitlabHelp = screen.getByText('api', { selector: 'code' }).closest('p')!
    await within(gitlabHelp).findByRole('link', { name: 'Generate token →' })
    const gitlab = await screen.findByLabelText(/GitLab Token/i)

    await userEvent.type(gitlab, 'glpat_instance')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))

    expect(apiMock.post).toHaveBeenCalledWith('/api/validate-token', {
      token_type: 'gitlab',
      token: 'glpat_instance',
      expected_gitlab_url: 'https://gitlab.example.com',
    })
    expect(apiMock.put).toHaveBeenCalledWith(
      '/api/user/tokens',
      expect.objectContaining({
        gitlab_token: 'glpat_instance',
        expected_gitlab_url: 'https://gitlab.example.com',
      }),
    )
  })

  it('surfaces a 409 GitLab URL conflict on save without calling onSaved', async () => {
    role.value = 'reviewer'
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === '/api/user/tokens') {
        return { github_token: '', gitlab_token: '', jira_email: '', jira_token: '', jira_sa_token: '' }
      }
      if (path === '/api/default-server-settings') {
        return { gitlab_url: 'https://gitlab.example.com' }
      }
      return {}
    })
    apiMock.put.mockRejectedValueOnce(
      new ApiError(409, 'Conflict', { detail: 'GitLab URL changed on the server to https://gitlab-new.example.com.' }),
    )

    const onSaved = renderForm()
    const gitlabHelp = screen.getByText('api', { selector: 'code' }).closest('p')!
    await within(gitlabHelp).findByRole('link', { name: 'Generate token →' })
    const gitlab = await screen.findByLabelText(/GitLab Token/i)

    await userEvent.type(gitlab, 'glpat_conflict')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('gitlab-new.example.com')
    expect(onSaved).not.toHaveBeenCalled()
  })

  it.each([
    {
      label: 'pending',
      settingsCall: () => new Promise<Record<string, unknown>>(() => {}),
    },
    {
      label: 'failed',
      settingsCall: () => Promise.reject(new Error('defaults unavailable')),
    },
    {
      label: 'unconfigured',
      settingsCall: () => Promise.resolve({ gitlab_url: '' }),
    },
  ])(
    'blocks submitting a new gitlab_token when /api/default-server-settings is $label',
    async ({ label, settingsCall }) => {
      role.value = 'reviewer'
      const debugSpy = vi.spyOn(console, 'debug').mockImplementation(() => {})
      apiMock.get.mockImplementation((path: string) => {
        if (path === '/api/user/tokens') {
          return Promise.resolve({ github_token: '', gitlab_token: '', jira_email: '', jira_token: '', jira_sa_token: '' })
        }
        if (path === '/api/default-server-settings') {
          return settingsCall()
        }
        return Promise.resolve({})
      })

      try {
        const onSaved = renderForm()
        const gitlab = await screen.findByLabelText(/GitLab Token/i)
        await waitFor(() => expect(screen.getByRole('button', { name: /^save$/i })).toBeEnabled())
        if (label === 'failed') {
          await waitFor(() => expect(debugSpy).toHaveBeenCalled())
        } else if (label === 'unconfigured') {
          await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith('/api/default-server-settings'))
        }

        await userEvent.type(gitlab, 'glpat_unpinned')
        await userEvent.click(screen.getByRole('button', { name: /^save$/i }))

        expect(await screen.findByRole('alert')).toBeInTheDocument()
        expect(apiMock.post).not.toHaveBeenCalledWith('/api/validate-token', expect.anything())
        expect(apiMock.put).not.toHaveBeenCalledWith('/api/user/tokens', expect.anything())
        expect(onSaved).not.toHaveBeenCalled()
      } finally {
        debugSpy.mockRestore()
      }
    },
  )

  it.each([
    {
      label: 'pending',
      settingsCall: () => new Promise<Record<string, unknown>>(() => {}),
    },
    {
      label: 'failed',
      settingsCall: () => Promise.reject(new Error('defaults unavailable')),
    },
  ])(
    'allows saving an unrelated token and clearing an existing gitlab_token when /api/default-server-settings is $label',
    async ({ label, settingsCall }) => {
      role.value = 'reviewer'
      const debugSpy = vi.spyOn(console, 'debug').mockImplementation(() => {})
      let stored = { github_token: '', gitlab_token: 'glpat_existing', jira_email: '', jira_token: '', jira_sa_token: '' }
      apiMock.get.mockImplementation((path: string) => {
        if (path === '/api/user/tokens') return Promise.resolve({ ...stored })
        if (path === '/api/default-server-settings') return settingsCall()
        return Promise.resolve({})
      })

      try {
        const onSaved = renderForm()
        const github = await screen.findByLabelText(/GitHub Token/i)
        const gitlab = screen.getByLabelText(/GitLab Token/i)
        await waitFor(() => expect(gitlab).toHaveValue('glpat_existing'))
        if (label === 'failed') {
          await waitFor(() => expect(debugSpy).toHaveBeenCalled())
        }

        // Saving an unrelated field (github_token) succeeds while gitlab_token is unchanged
        stored = { ...stored, github_token: 'ghp_updated' }
        await userEvent.type(github, 'ghp_updated')
        await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
        await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
        expect(apiMock.put).toHaveBeenLastCalledWith('/api/user/tokens', {
          github_token: 'ghp_updated',
          gitlab_token: 'glpat_existing',
          jira_email: '',
          jira_token: '',
          jira_sa_token: '',
        })

        // Clearing the existing gitlab_token succeeds without validation
        apiMock.post.mockClear()
        stored = { ...stored, gitlab_token: '' }
        await userEvent.clear(gitlab)
        await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
        await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(2))
        expect(apiMock.post).not.toHaveBeenCalledWith('/api/validate-token', expect.anything())
        expect(apiMock.put).toHaveBeenLastCalledWith('/api/user/tokens', {
          github_token: 'ghp_updated',
          gitlab_token: '',
          jira_email: '',
          jira_token: '',
          jira_sa_token: '',
        })
      } finally {
        debugSpy.mockRestore()
      }
    },
  )

  it('hydrates and persists the Jira service account token', async () => {
    role.value = 'reviewer'
    apiMock.get.mockImplementation(async (path: string) =>
      path === '/api/user/tokens'
        ? { github_token: '', jira_email: '', jira_token: '', jira_sa_token: 'ATST_stored' }
        : {},
    )
    const onSaved = renderForm()
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith('/api/user/tokens'))

    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(apiMock.put).toHaveBeenCalledWith('/api/user/tokens', expect.objectContaining({
      jira_sa_token: 'ATST_stored',
    }))
  })

  it('clears a stored Jira email without blocking on validation (#294)', async () => {
    role.value = 'reviewer'
    apiMock.get.mockImplementation(async (path: string) =>
      path === '/api/user/tokens'
        ? { github_token: '', jira_email: 'old@test.com', jira_token: 'jira_tok', jira_sa_token: '' }
        : {},
    )
    apiMock.post.mockImplementation(async (path: string) =>
      path === '/api/validate-token' ? { valid: false, username: '', message: 'Bad credentials' } : {},
    )

    const onSaved = renderForm()
    const email = await screen.findByLabelText(/jira email/i)
    await userEvent.clear(email)
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))

    // An email-only clear is not a credential change: validating with no email
    // switches the backend to bearer auth and would block the save.
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(apiMock.post).not.toHaveBeenCalledWith('/api/validate-token', expect.anything())
    expect(apiMock.put).toHaveBeenCalledWith(
      '/api/user/tokens',
      expect.objectContaining({ jira_email: '', jira_token: 'jira_tok' }),
    )
  })

  it('validates when only the Jira email changes (#294)', async () => {
    role.value = 'reviewer'
    apiMock.get.mockImplementation(async (path: string) =>
      path === '/api/user/tokens'
        ? { github_token: '', jira_email: 'old@test.com', jira_token: 'jira_tok', jira_sa_token: '' }
        : {},
    )

    const onSaved = renderForm()
    const email = await screen.findByLabelText(/jira email/i)
    await userEvent.clear(email)
    await userEvent.type(email, 'new@test.com')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))

    // Jira authenticates with the email, so changing it alone must re-check.
    await waitFor(() =>
      expect(apiMock.post).toHaveBeenCalledWith(
        '/api/validate-token',
        expect.objectContaining({ token_type: 'jira', email: 'new@test.com' }),
      ),
    )
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
  })

  it('does not re-validate a token that matches the server (#294)', async () => {
    role.value = 'reviewer'
    apiMock.get.mockImplementation(async (path: string) =>
      path === '/api/user/tokens'
        ? { github_token: 'ghp_server_current', jira_email: '', jira_token: '', jira_sa_token: '' }
        : {},
    )

    const onSaved = renderForm()
    await screen.findByLabelText(/GitHub Token/i) // hydrated from the server
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))

    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(apiMock.post).not.toHaveBeenCalledWith('/api/validate-token', expect.anything())
  })

  it('test_server_value_wins_over_a_stale_local_copy', async () => {
    role.value = 'reviewer'
    // A browser that upgraded still holds a copy — it must never win.
    localStorage.setItem('rootcoz_github_token', 'ghp_stale_local')
    apiMock.get.mockImplementation(async (path: string) =>
      path === '/api/user/tokens'
        ? { github_token: 'ghp_server', jira_email: '', jira_token: '', jira_sa_token: '' }
        : {},
    )

    const onSaved = renderForm()
    // The field shows what the server holds, not the stored copy.
    await waitFor(() =>
      expect(screen.getByLabelText(/GitHub Token/i)).toHaveValue('ghp_server'),
    )
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))

    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(apiMock.put).toHaveBeenCalledWith(
      '/api/user/tokens',
      expect.objectContaining({ github_token: 'ghp_server' }),
    )
    // The stale copy was never what the save sent.
    expect(apiMock.put).not.toHaveBeenCalledWith(
      '/api/user/tokens',
      expect.objectContaining({ github_token: 'ghp_stale_local' }),
    )
  })

  it('test_saving_leaves_no_token_in_storage', async () => {
    role.value = 'reviewer'
    const onSaved = renderForm()
    const github = await screen.findByLabelText(/GitHub Token/i)
    await userEvent.type(github, 'ghp_valid')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())

    const keys = Object.keys(localStorage).filter((k) => /token|email/.test(k))
    expect(keys).toEqual([])
  })

  it('never clears stored tokens when the account read fails', async () => {
    role.value = 'reviewer'
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === '/api/user/tokens') throw new Error('server unavailable')
      return {}
    })

    const onSaved = renderForm()
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith('/api/user/tokens'))
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))

    // The fields are empty because the read failed, not because the account is
    // empty: writing that back would erase the credentials the server holds,
    // and a save that writes nothing must not report success either.
    expect(
      await screen.findByText(/could not read your saved tracker credentials/i),
    ).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^retry$/i })).toBeInTheDocument()
    expect(onSaved).not.toHaveBeenCalled()
    expect(apiMock.put).not.toHaveBeenCalled()
  })

  it('saves once the retried account read succeeds', async () => {
    role.value = 'reviewer'
    let failing = true
    apiMock.get.mockImplementation(async (path: string) => {
      if (path !== '/api/user/tokens') return {}
      if (failing) {
        failing = false
        throw new Error('server unavailable')
      }
      return { github_token: '', jira_email: '', jira_token: '', jira_sa_token: '' }
    })

    const onSaved = renderForm()
    const github = await screen.findByLabelText(/GitHub Token/i)
    await userEvent.type(github, 'ghp_after_retry')
    await userEvent.click(await screen.findByRole('button', { name: /^retry$/i }))
    await waitFor(() =>
      expect(
        screen.queryByText(/could not read your saved tracker credentials/i),
      ).not.toBeInTheDocument(),
    )

    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(apiMock.put).toHaveBeenCalledWith(
      '/api/user/tokens',
      expect.objectContaining({ github_token: 'ghp_after_retry' }),
    )
  })

  it('keeps a credential typed before the account read lands', async () => {
    role.value = 'reviewer'
    let resolveTokens: (tokens: Record<string, string>) => void = () => {}
    apiMock.get.mockImplementation((path: string) =>
      path === '/api/user/tokens'
        ? new Promise<Record<string, string>>((resolve) => { resolveTokens = resolve })
        : Promise.resolve({}),
    )

    renderForm()
    const github = await screen.findByLabelText(/GitHub Token/i)
    await userEvent.type(github, 'ghp_typed')

    resolveTokens({ github_token: 'ghp_server', jira_email: '', jira_token: '', jira_sa_token: '' })
    // Save turns on only once the read has landed, so the field has taken it.
    const save = screen.getByRole('button', { name: /^save$/i })
    await waitFor(() => expect(save).toBeEnabled())
    expect(github).toHaveValue('ghp_typed')
  })

  it('clears one token even when an unchanged stored token is invalid (#294)', async () => {
    role.value = 'reviewer'
    // Server hands back a stored GitHub token that no longer validates.
    apiMock.get.mockImplementation(async (path: string) =>
      path === '/api/user/tokens'
        ? { github_token: 'ghp_revoked', jira_email: '', jira_token: '', jira_sa_token: '' }
        : {},
    )
    apiMock.post.mockImplementation(async (path: string) =>
      path === '/api/validate-token'
        ? { valid: false, username: '', message: 'Bad credentials' }
        : {},
    )

    const onSaved = renderForm()
    const jira = await screen.findByLabelText(/Jira Token/i)
    await userEvent.type(jira, 'jira_tok')
    await userEvent.clear(jira)
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))

    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(apiMock.put).toHaveBeenCalledWith(
      '/api/user/tokens',
      expect.objectContaining({ github_token: 'ghp_revoked', jira_token: '' }),
    )
  })

  it('surfaces an unreadable saved GitLab token, keeps alert on clear error, and clears via single-field PUT', async () => {
    role.value = 'reviewer'
    apiMock.get.mockImplementation(async (path: string) =>
      path === '/api/user/tokens'
        ? {
            github_token: '',
            gitlab_token: '',
            gitlab_token_unreadable: true,
            jira_email: '',
            jira_token: '',
            jira_sa_token: '',
          }
        : {},
    )

    renderForm()

    const alert = await screen.findByRole('alert')
    const clearBtn = within(alert).getByRole('button', { name: /clear unreadable token/i })

    // Clear error surfaces server detail and keeps the unreadable alert intact
    apiMock.put.mockRejectedValueOnce(new ApiError(500, 'Internal Server Error', { detail: 'Database busy' }))
    await userEvent.click(clearBtn)
    expect(await screen.findByText(/Database busy/)).toBeInTheDocument()
    expect(screen.getByRole('alert')).toBeInTheDocument()

    // Retry clear sends single-field { gitlab_token: '' } and dismisses alert and error
    apiMock.put.mockResolvedValueOnce({})
    await userEvent.click(clearBtn)
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument())
    expect(screen.queryByText(/Database busy/)).not.toBeInTheDocument()
    expect(apiMock.put).toHaveBeenLastCalledWith('/api/user/tokens', { gitlab_token: '' })
  })

  it('sends all 5 fields on ordinary save without triggering single-field clear while GitLab token is unreadable', async () => {
    role.value = 'reviewer'
    apiMock.get.mockImplementation(async (path: string) =>
      path === '/api/user/tokens'
        ? {
            github_token: '',
            gitlab_token: '',
            gitlab_token_unreadable: true,
            jira_email: '',
            jira_token: '',
            jira_sa_token: '',
          }
        : {},
    )

    const onSaved = renderForm()
    await screen.findByRole('alert')
    const github = screen.getByLabelText(/GitHub Token/i)
    await userEvent.type(github, 'ghp_other')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))

    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(apiMock.put).toHaveBeenCalledTimes(1)
    expect(apiMock.put).toHaveBeenCalledWith('/api/user/tokens', {
      github_token: 'ghp_other',
      gitlab_token: '',
      jira_email: '',
      jira_token: '',
      jira_sa_token: '',
      expected_gitlab_url: '',
    })
  })

  it('drops an in-flight GitLab connection test when clearing an unreadable token', async () => {
    role.value = 'reviewer'
    apiMock.get.mockImplementation(async (path: string) =>
      path === '/api/user/tokens'
        ? {
            github_token: '',
            gitlab_token: '',
            gitlab_token_unreadable: true,
            jira_email: '',
            jira_token: '',
            jira_sa_token: '',
          }
        : {},
    )
    let resolveTest: (value: { ok: boolean; message: string }) => void = () => {}
    apiMock.testUserTokens.mockReturnValueOnce(
      new Promise((resolve) => { resolveTest = resolve }),
    )
    apiMock.put.mockResolvedValueOnce({})

    renderForm()
    const alert = await screen.findByRole('alert')
    const testBtn = screen.getByRole('button', { name: /test gitlab connection/i })

    await userEvent.click(testBtn)
    await waitFor(() => expect(apiMock.testUserTokens).toHaveBeenCalledWith('gitlab'))
    expect(testBtn).toBeDisabled()

    await userEvent.click(within(alert).getByRole('button', { name: /clear unreadable token/i }))
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument())

    resolveTest({ ok: false, message: 'Stored GitLab token could not be decrypted' })
    await waitFor(() => expect(testBtn).toBeEnabled())
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })
})

describe('ProfileForm saved-token connection test (#537)', () => {
  beforeEach(() => {
    apiMock.testUserTokens.mockReset()
    apiMock.testUserTokens.mockImplementation(async () => ({ ok: true, message: 'ok' }))
    role.value = 'reviewer'
  })

  it.each([
    {
      tracker: 'github' as const,
      button: /test github connection/i,
      result: { ok: true, message: 'GitHub token is valid for jdoe' },
      heading: 'Connection successful',
    },
    {
      tracker: 'gitlab' as const,
      button: /test gitlab connection/i,
      result: { ok: true, message: 'GitLab token is valid for jdoe' },
      heading: 'Connection successful',
    },
    {
      tracker: 'jira' as const,
      button: /test jira connection/i,
      result: { ok: false, message: 'Jira rejected the API token' },
      heading: 'Connection failed',
    },
  ])('tests the saved $tracker token and shows the server banner', async ({ tracker, button, result, heading }) => {
    role.value = 'reviewer'
    apiMock.testUserTokens.mockResolvedValue(result)
    renderForm()
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith('/api/user/tokens'))

    await userEvent.click(screen.getByRole('button', { name: button }))

    await waitFor(() => expect(apiMock.testUserTokens).toHaveBeenCalledWith(tracker))
    const banner = await screen.findByRole('status')
    expect(banner).toHaveTextContent(heading)
    expect(banner).toHaveTextContent(result.message)
  })

  it('disables the button in flight and issues one request for two rapid clicks', async () => {
    role.value = 'reviewer'
    let resolveTest: (value: { ok: boolean; message: string }) => void = () => {}
    apiMock.testUserTokens.mockReturnValue(
      new Promise((resolve) => { resolveTest = resolve }),
    )
    renderForm()
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith('/api/user/tokens'))

    const button = screen.getByRole('button', { name: /test github connection/i })
    fireEvent.click(button)
    fireEvent.click(button)

    await waitFor(() => expect(button).toBeDisabled())
    expect(apiMock.testUserTokens).toHaveBeenCalledTimes(1)

    resolveTest({ ok: true, message: 'ok' })
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Connection successful'))
    expect(apiMock.testUserTokens).toHaveBeenCalledTimes(1)
  })

  it.each([
    {
      label: 'GitHub',
      input: /GitHub Token/i,
      typed: 'ghp_unsaved',
      disabledButton: /test github connection/i,
      enabledButtons: [/test gitlab connection/i, /test jira connection/i],
    },
    {
      label: 'GitLab',
      input: /GitLab Token/i,
      typed: 'glpat_unsaved',
      disabledButton: /test gitlab connection/i,
      enabledButtons: [/test github connection/i, /test jira connection/i],
    },
  ])('refuses to test unsaved $label input: an edit disables only its test button until saved', async ({ input, typed, disabledButton, enabledButtons }) => {
    role.value = 'reviewer'
    renderForm()
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith('/api/user/tokens'))

    await userEvent.type(screen.getByLabelText(input), typed)

    expect(screen.getByRole('button', { name: disabledButton })).toBeDisabled()
    for (const other of enabledButtons) {
      expect(screen.getByRole('button', { name: other })).toBeEnabled()
    }
  })

  it('drops a result that arrives after an edit invalidated its test', async () => {
    role.value = 'reviewer'
    let resolveTest: (value: { ok: boolean; message: string }) => void = () => {}
    apiMock.testUserTokens.mockReturnValue(
      new Promise((resolve) => { resolveTest = resolve }),
    )
    renderForm()
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith('/api/user/tokens'))

    fireEvent.click(screen.getByRole('button', { name: /test github connection/i }))
    // An edit while the request is in flight: the answer describes the token
    // that was saved when it started, not what the fields now show.
    await userEvent.type(screen.getByLabelText(/GitHub Token/i), 'ghp_edited')

    resolveTest({ ok: true, message: 'GitHub token is valid for jdoe' })
    await waitFor(() => expect(apiMock.testUserTokens).toHaveBeenCalledTimes(1))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /test github connection/i })).toBeDisabled(),
    )
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it('keeps all test buttons disabled until the saved tokens have loaded', async () => {
    role.value = 'reviewer'
    let resolveTokens: (value: Record<string, string>) => void = () => {}
    apiMock.get.mockImplementation((path: string) =>
      path === '/api/user/tokens'
        ? new Promise((resolve) => {
            resolveTokens = resolve as (value: Record<string, string>) => void
          })
        : Promise.resolve({}),
    )
    renderForm()

    const github = screen.getByRole('button', { name: /test github connection/i })
    const gitlab = screen.getByRole('button', { name: /test gitlab connection/i })
    const jira = screen.getByRole('button', { name: /test jira connection/i })
    // The fields are empty because nothing has been read yet, not because
    // nothing is saved — testing now would report a credential that exists.
    expect(github).toBeDisabled()
    expect(gitlab).toBeDisabled()
    expect(jira).toBeDisabled()

    resolveTokens({ github_token: 'ghp_saved', gitlab_token: 'glpat_saved', jira_email: '', jira_token: 'jira_saved', jira_sa_token: '' })
    await waitFor(() => expect(github).toBeEnabled())
    expect(gitlab).toBeEnabled()
    expect(jira).toBeEnabled()
  })

  it('never echoes a form token into the request or the banner', async () => {
    role.value = 'reviewer'
    apiMock.get.mockImplementation(async (path: string) =>
      path === '/api/user/tokens'
        ? { github_token: 'ghp_secret', gitlab_token: 'glpat_secret', jira_email: 'jdoe@test.com', jira_token: 'jira_secret', jira_sa_token: 'ATST_secret' }
        : {},
    )
    apiMock.testUserTokens.mockResolvedValue({ ok: true, message: 'Connected' })
    renderForm()
    await waitFor(() => expect(screen.getByLabelText(/GitHub Token/i)).toHaveValue('ghp_secret'))

    await userEvent.click(screen.getByRole('button', { name: /test github connection/i }))
    await waitFor(() => expect(apiMock.testUserTokens).toHaveBeenCalledWith('github'))
    await userEvent.click(screen.getByRole('button', { name: /test gitlab connection/i }))
    await waitFor(() => expect(apiMock.testUserTokens).toHaveBeenCalledWith('gitlab'))
    await userEvent.click(screen.getByRole('button', { name: /test jira connection/i }))
    await waitFor(() => expect(apiMock.testUserTokens).toHaveBeenCalledWith('jira'))

    const banner = await screen.findByRole('status')
    for (const secret of ['ghp_secret', 'glpat_secret', 'jira_secret', 'ATST_secret']) {
      expect(banner).not.toHaveTextContent(secret)
    }
    // The endpoint reads the caller's row: the body carries nothing at all.
    expect(apiMock.testUserTokens.mock.calls).toEqual([['github'], ['gitlab'], ['jira']])
  })
})

describe('ProfileForm server error detail surfacing (#645)', () => {
  beforeEach(() => {
    localStorage.clear()
    apiMock.get.mockReset()
    apiMock.get.mockImplementation(async () => ({}))
    apiMock.post.mockReset()
    role.value = 'reviewer'
  })

  it.each([
    {
      name: 'surfaces server detail alongside context on a 404 from /api/user/tokens',
      error: () => new ApiError(404, 'Not Found', { detail: 'User not found. Register first.' }),
      assert: async () => {
        expect(
          await screen.findByText('Could not read your saved tracker credentials: User not found. Register first.'),
        ).toBeInTheDocument()
      },
    },
    {
      name: 'falls back to generic copy on a 404 without server detail',
      error: () => new ApiError(404, 'Not Found', null),
      assert: async () => {
        expect(await screen.findByText(/could not read your saved tracker credentials/i)).toBeInTheDocument()
      },
    },
  ])('$name without console noise', async ({ error, assert }) => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      apiMock.get.mockImplementation(async (path: string) => {
        if (path === '/api/user/tokens') throw error()
        return {}
      })
      renderForm()
      await assert()
      expect(errorSpy).not.toHaveBeenCalled()
    } finally {
      errorSpy.mockRestore()
    }
  })

  it('surfaces server detail when rotate-key fails for bootstrap admin', async () => {
    apiMock.get.mockResolvedValue({ github_token: '', jira_email: '', jira_token: '', jira_sa_token: '' })
    apiMock.post.mockRejectedValueOnce(
      new ApiError(400, 'Bad Request', {
        detail: 'Bootstrap admin cannot rotate key via this endpoint. Use ADMIN_KEY env var.',
      }),
    )
    renderForm()
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith('/api/user/tokens'))

    await userEvent.click(screen.getByRole('button', { name: /rotate api key/i }))

    expect(
      await screen.findByText('Bootstrap admin cannot rotate key via this endpoint. Use ADMIN_KEY env var.'),
    ).toBeInTheDocument()
  })
})

describe('ProfileForm GitLab Generate token link', () => {
  beforeEach(() => {
    localStorage.clear()
    apiMock.get.mockReset()
    apiMock.post.mockReset()
    apiMock.put.mockClear()
    role.value = 'reviewer'
  })

  it.each([
    {
      label: 'standard host',
      gitlabUrl: 'https://gitlab.example.com',
      expectedHref: 'https://gitlab.example.com/-/user_settings/personal_access_tokens',
    },
    {
      label: 'trailing slash',
      gitlabUrl: 'https://gitlab.example.com/',
      expectedHref: 'https://gitlab.example.com/-/user_settings/personal_access_tokens',
    },
    {
      label: 'subpath deployment with trailing slash',
      gitlabUrl: 'https://git.example.com/gitlab/',
      expectedHref: 'https://git.example.com/gitlab/-/user_settings/personal_access_tokens',
    },
    {
      label: 'http with port and subpath',
      gitlabUrl: 'http://gitlab.internal:8080/sub',
      expectedHref: 'http://gitlab.internal:8080/sub/-/user_settings/personal_access_tokens',
    },
  ])('renders GitLab Generate token link for $label', async ({ gitlabUrl, expectedHref }) => {
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === '/api/user/tokens') {
        return { github_token: '', gitlab_token: '', jira_email: '', jira_token: '', jira_sa_token: '' }
      }
      if (path === '/api/default-server-settings') {
        return { gitlab_url: gitlabUrl }
      }
      return {}
    })

    renderForm()

    const gitlabHelp = screen.getByText('api', { selector: 'code' }).closest('p')!
    const link = await within(gitlabHelp).findByRole('link', { name: 'Generate token →' })
    expect(link).toHaveAttribute('href', expectedHref)
    expect(link).toHaveAttribute('target', '_blank')
    expect(link).toHaveAttribute('rel', 'noopener noreferrer')
  })

  it.each([
    { label: 'unset', settings: {} },
    { label: 'empty string', settings: { gitlab_url: '' } },
    { label: 'whitespace', settings: { gitlab_url: '   ' } },
    { label: 'javascript scheme', settings: { gitlab_url: 'javascript:alert(1)' } },
    { label: 'embedded credentials', settings: { gitlab_url: 'https://user:pass@gitlab.example.com' } }, // pragma: allowlist secret
    { label: 'non-http scheme', settings: { gitlab_url: 'ftp://gitlab.example.com' } },
  ])('omits GitLab Generate token link when gitlab_url is $label', async ({ settings }) => {
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === '/api/user/tokens') {
        return { github_token: '', gitlab_token: '', jira_email: '', jira_token: '', jira_sa_token: '' }
      }
      if (path === '/api/default-server-settings') {
        return settings
      }
      return {}
    })

    renderForm()
    await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith('/api/default-server-settings'))

    const gitlabHelp = screen.getByText('api', { selector: 'code' }).closest('p')!
    expect(within(gitlabHelp).queryByRole('link', { name: /Generate token/i })).not.toBeInTheDocument()
  })

  it('logs unexpected /api/default-server-settings errors at debug without blocking hydration or save', async () => {
    const debugSpy = vi.spyOn(console, 'debug').mockImplementation(() => {})
    const err = new Error('defaults unavailable')
    apiMock.get.mockImplementation(async (path: string) => {
      if (path === '/api/user/tokens') {
        return { github_token: '', gitlab_token: '', jira_email: '', jira_token: '', jira_sa_token: '' }
      }
      if (path === '/api/default-server-settings') {
        throw err
      }
      return {}
    })

    try {
      const onSaved = renderForm()
      await waitFor(() => expect(apiMock.get).toHaveBeenCalledWith('/api/default-server-settings'))
      await waitFor(() => expect(screen.getByRole('button', { name: /^save$/i })).toBeEnabled())

      expect(debugSpy).toHaveBeenCalledWith('Failed to load default server settings for GitLab token link:', err)
      const gitlabHelp = screen.getByText('api', { selector: 'code' }).closest('p')!
      expect(within(gitlabHelp).queryByRole('link', { name: /Generate token/i })).not.toBeInTheDocument()

      await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
      await waitFor(() => expect(onSaved).toHaveBeenCalled())
    } finally {
      debugSpy.mockRestore()
    }
  })
})
