import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { aiDefaults } from '@/test/aiSelection'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { useEffect, useState, type ReactNode } from 'react'
import { TooltipProvider } from '@/components/ui/tooltip'
import { ReportProvider } from '../ReportContext'
import { useReportDispatch, useReportState } from '../reportState'
import { BugCreationDialog, type BugTarget } from '../BugCreationDialog'
import { FailureCard } from '../FailureCard'
import { resetProviderCatalogCache } from '@/lib/providerCatalog'
import { readLastAiPair, writeLastAiPair } from '@/lib/lastAiPair'
import { ApiError } from '@/lib/api'
import { SERVER_ACCESS_HELP } from '@/components/shared/CredentialSourceLabel'
import type { AnalysisResult, Capabilities, GroupedFailure, IssueAttachmentSummary } from '@/types'

HTMLElement.prototype.hasPointerCapture = () => false
HTMLElement.prototype.setPointerCapture = () => {}
HTMLElement.prototype.releasePointerCapture = () => {}
HTMLElement.prototype.scrollIntoView = () => {}

const get = vi.fn()
const post = vi.fn()
let grant = true

/** The caller's stored tracker credentials — the dialog's only token source. */
const mockUserTokens = vi.fn<() => {
  github_token: string
  gitlab_token: string
  gitlab_token_unreadable?: boolean
  jira_email: string
  jira_token: string
  jira_sa_token: string
}>(() => ({
  github_token: 'ghp_test_token',
  gitlab_token: 'glpat_test_token',
  jira_email: '',
  jira_token: 'jira-tok',
  jira_sa_token: '',
}))

/** A `get` implementation that starts from the account row, so no case has to mock it. */
function withAccountRow(impl: (path: string) => unknown) {
  return async (path: string) => {
    if (path === '/api/user/tokens') return mockUserTokens()
    if (path === '/api/default-server-settings') return aiDefaults
    return impl(path)
  }
}

vi.mock('@/lib/api', () => {
  class _ApiError extends Error {
    status: number
    statusText: string
    body: unknown
    constructor(status: number, statusText: string, body: unknown) {
      super(`API error ${status}: ${statusText}`)
      this.status = status
      this.statusText = statusText
      this.body = body
    }
  }
  return {
    api: { get: (...args: unknown[]) => get(...args), post: (...args: unknown[]) => post(...args) },
    ApiError: _ApiError,
    extractApiDetail: (err: unknown): string | null => {
      if (!(err instanceof _ApiError)) return null
      const detail = (err.body as { detail?: unknown } | null)?.detail
      if (typeof detail === 'string') return detail
      if (Array.isArray(detail)) {
        const msgs = detail
          .map((item) => (typeof item?.msg === 'string' ? item.msg.replace(/^Value error, /, '') : ''))
          .filter(Boolean)
        return msgs.length > 0 ? msgs.join('; ') : null
      }
      return null
    },
  }
})
vi.mock('@/lib/auth', () => ({
  useAuth: () => ({ role: 'operator', isOperator: true, isAdmin: false, username: 'alice', authenticated: true, canUseServerProviders: grant }),
}))

const catalog = {
  providers: {
    openai: [{ id: 'gpt-4o', name: 'GPT-4o', provider: 'openai', credential_sources: ['user'] }],
    claude: [{ id: 'sonnet', name: 'Sonnet', provider: 'claude', credential_sources: ['server'] }],
  },
  provider_status: {},
}

/** Waits for the issue-prompt fetch to land and the top-of-dialog picker to appear. */
async function openPicker() {
  render(
    <MemoryRouter>
      <ReportProvider>
        <BugCreationDialog
          open
          onOpenChange={() => {}}
          jobId="job-1"
          testName="test-a"
          target="github"
        />
      </ReportProvider>
    </MemoryRouter>,
  )
  await waitFor(() => expect(screen.getByLabelText('Issue Prompt')).toBeInTheDocument())
  expect(screen.getByText('AI for issue generation')).toBeInTheDocument()
}

beforeEach(() => {
  vi.clearAllMocks()
  grant = true
  mockUserTokens.mockReturnValue({
    github_token: 'ghp_test_token',
    gitlab_token: 'glpat_test_token',
    jira_email: '',
    jira_token: 'jira-tok',
    jira_sa_token: '',
  })
  get.mockImplementation(withAccountRow((path) => {
    if (path.startsWith('/api/ai-models')) return catalog
    if (path.endsWith('/issue-prompt')) return { issue_prompt: 'Describe the bug' }
    return {}
  }))
  post.mockResolvedValue({ title: 'Issue title', body: 'Issue body', similar_issues: [] })
})

afterEach(() => {
  cleanup()
  localStorage.clear()
  resetProviderCatalogCache()
})

describe('BugCreationDialog AI picker', () => {
  it('starts on Server default (ignoring remembered chat pairs) and labels every provider option with its credential source', async () => {
    writeLastAiPair('alice', { provider: 'claude', model: 'sonnet' })
    const user = userEvent.setup()
    await openPicker()

    expect(screen.getByRole('combobox', { name: 'AI Provider' })).toHaveTextContent(/Server default/i)
    expect(screen.getByRole('combobox', { name: 'AI Model' })).toHaveValue('')

    await user.click(screen.getByRole('combobox', { name: 'AI Provider' }))
    expect(await screen.findByRole('option', { name: /openai.*User/i })).toBeInTheDocument()
    expect(screen.getByRole('option', { name: /claude.*Server/i })).toBeInTheDocument()
  })

  it('gates a server-backed provider when the user has no server grant', async () => {
    grant = false
    const user = userEvent.setup()
    await openPicker()

    expect(screen.getAllByText(SERVER_ACCESS_HELP).length).toBeGreaterThan(0)
    expect(screen.getByRole('combobox', { name: 'AI Provider' })).not.toHaveTextContent('Server default')
    const next = screen.getByRole('button', { name: /continue/i })
    expect(next).toBeDisabled()
    await user.click(next)
    expect(post).not.toHaveBeenCalled()
    await user.click(screen.getByRole('combobox', { name: 'AI Provider' }))
    const serverProvider = await screen.findByRole('option', { name: /claude.*Server/i })
    expect(serverProvider).toHaveAttribute('aria-disabled', 'true')
    expect(screen.queryByRole('option', { name: /server default/i })).not.toBeInTheDocument()

    // A personal-key pair is usable, so the gate clears.
    await user.click(await screen.findByRole('option', { name: /openai.*User/i }))
    await user.click(screen.getByRole('combobox', { name: 'AI Model' }))
    await user.click(await screen.findByRole('option', { name: /gpt-4o/ }))
    expect(next).toBeEnabled()
    await user.click(next)
    expect(post).toHaveBeenCalledWith('/results/job-1/preview-github-issue',
      expect.objectContaining({ ai_provider: 'openai', ai_model: 'gpt-4o' }), expect.anything())
  })

  it('refuses to send a pair the catalog cannot serve, instead of letting the server 400', async () => {
    const user = userEvent.setup()
    await openPicker()

    await user.click(screen.getByRole('combobox', { name: 'AI Provider' }))
    await user.click(await screen.findByRole('option', { name: /openai.*User/i }))
    await user.type(screen.getByRole('combobox', { name: 'AI Model' }), 'gpt-4o-nope')
    expect(screen.getByRole('alert')).toBeVisible()
    expect(screen.getByRole('button', { name: /continue/i })).toBeDisabled()
  })

  it('sends empty provider/model by default so the server resolves its configured default', async () => {
    const user = userEvent.setup()
    await openPicker()

    expect(screen.getByRole('combobox', { name: 'AI Provider' })).toHaveTextContent(/Server default/i)
    expect(screen.getByRole('button', { name: /continue/i })).toBeEnabled()
    await user.click(screen.getByRole('button', { name: /continue/i }))
    await waitFor(() => expect(post).toHaveBeenCalled())
    expect(post).toHaveBeenCalledWith('/results/job-1/preview-github-issue',
      expect.objectContaining({ ai_provider: '', ai_model: '' }),
      expect.objectContaining({ signal: expect.any(AbortSignal) }))
  })
  it('sends an explicit override for that dialog instance without persisting or carrying over to later opens', async () => {
    const user = userEvent.setup()
    await openPicker()

    await user.click(screen.getByRole('combobox', { name: 'AI Provider' }))
    await user.click(await screen.findByRole('option', { name: /claude.*Server/i }))
    expect(screen.getByRole('combobox', { name: 'AI Model' })).toHaveValue('')
    await user.click(screen.getByRole('combobox', { name: 'AI Model' }))
    await user.click(await screen.findByRole('option', { name: /sonnet/ }))

    expect(readLastAiPair('alice')).toBeNull()
    await user.click(screen.getByRole('button', { name: /continue/i }))
    await waitFor(() => expect(post).toHaveBeenCalled())
    expect(post).toHaveBeenCalledWith('/results/job-1/preview-github-issue',
      expect.objectContaining({ ai_provider: 'claude', ai_model: 'sonnet' }),
      expect.objectContaining({ signal: expect.any(AbortSignal) }))
    cleanup()

    // Reopening starts fresh on Server default.
    await openPicker()
    expect(screen.getByRole('combobox', { name: 'AI Provider' })).toHaveTextContent(/Server default/i)
    expect(screen.getByRole('combobox', { name: 'AI Model' })).toHaveValue('')
  })
})

describe('BugCreationDialog Jira pickers', () => {
  it.each([
    { mode: 'mouse', clickPick: true },
    { mode: 'keyboard', clickPick: false },
  ] as const)('picks a Jira project by $mode while focus stays in the field', async ({ clickPick }) => {
    const user = userEvent.setup()
    post.mockImplementation(async (path: string) => {
      if (path === previewPathFor('jira')) return { title: 'Issue title', body: 'Issue body', similar_issues: [] }
      if (path === '/api/jira-projects') return [
        { key: 'MTV', name: 'Migration Toolkit for Virtualization' },
        { key: 'MTA', name: 'Migration Toolkit for Applications' },
      ]
      if (path === '/api/jira-security-levels') return []
      return {}
    })
    await openGeneratedPreview(user, 'jira')

    const input = screen.getByLabelText('Jira Project')
    await user.type(input, 'mt')
    await screen.findByRole('listbox', { name: 'Jira projects' })

    if (clickPick) {
      // Clicking the already-focused field to move the caret must not dismiss the list.
      await user.click(input)
      await new Promise((resolve) => setTimeout(resolve, 50))
      expect(screen.getByRole('listbox', { name: 'Jira projects' })).toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: /MTV/ }))
    } else {
      // The options are portaled away from the field, so Tab leaves the dialog: the
      // arrows have to reach them, and Enter has to pick the highlighted one.
      await user.keyboard('{ArrowDown}')
      expect(input).toHaveAttribute('aria-activedescendant', 'bug-jira-project-options-option-0')
      await user.keyboard('{ArrowDown}')
      expect(input).toHaveAttribute('aria-activedescendant', 'bug-jira-project-options-option-1')
      await user.keyboard('{ArrowUp}')
      await user.keyboard('{Enter}')
    }

    expect(input).toHaveValue('MTV')
    expect(screen.queryByRole('listbox')).toBeNull()
  })

  it('picks a security level with the keyboard', async () => {
    const user = userEvent.setup()
    post.mockImplementation(async (path: string) => {
      if (path === previewPathFor('jira')) return { title: 'Issue title', body: 'Issue body', similar_issues: [] }
      if (path === '/api/jira-projects') return [{ key: 'MTV', name: 'Migration Toolkit for Virtualization' }]
      if (path === '/api/jira-security-levels') return [
        { id: '1', name: 'Restricted', description: 'Internal only' },
        { id: '2', name: 'Confidential', description: 'Sensitive' },
      ]
      return {}
    })
    await openGeneratedPreview(user, 'jira')

    await user.type(screen.getByLabelText('Jira Project'), 'mt')
    await screen.findByRole('listbox', { name: 'Jira projects' })
    await user.click(screen.getByRole('button', { name: /MTV/ }))

    const security = screen.getByLabelText('Security Level')
    await user.type(security, 'restr')
    await screen.findByRole('listbox', { name: 'Jira security levels' })
    // The first row is "None (public)", so one arrow down is the first real level.
    await user.keyboard('{ArrowDown}{ArrowDown}{Enter}')

    expect(security).toHaveValue('Restricted')
  })
})

/** Opens the dialog, generates the preview, and leaves it on the Create button. */
async function openGeneratedPreview(user: ReturnType<typeof userEvent.setup>, target: BugTarget = 'github') {
  render(
    <MemoryRouter>
      <ReportProvider>
        <BugCreationDialog open onOpenChange={() => {}} jobId="job-1" testName="test-a" target={target} />
      </ReportProvider>
    </MemoryRouter>,
  )
  await waitFor(() => expect(screen.getByLabelText('Issue Prompt')).toBeInTheDocument())
  await user.click(screen.getByRole('button', { name: /continue/i }))
  await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())
}

const previewPathFor = (target: BugTarget) =>
  target === 'github'
    ? '/results/job-1/preview-github-issue'
    : target === 'gitlab'
      ? '/results/job-1/preview-gitlab-issue'
      : '/results/job-1/preview-jira-bug'
const createPathFor = (target: BugTarget) =>
  target === 'github'
    ? '/results/job-1/create-github-issue'
    : target === 'gitlab'
      ? '/results/job-1/create-gitlab-issue'
      : '/results/job-1/create-jira-bug'
const createButtonNameFor = (target: BugTarget) =>
  target === 'github'
    ? /create github issue/i
    : target === 'gitlab'
      ? /create gitlab issue/i
      : /create jira ticket/i
const createdSuccessTextFor = (target: BugTarget) =>
  target === 'github'
    ? 'GitHub Issue created successfully.'
    : target === 'gitlab'
      ? 'GitLab Issue created successfully.'
      : 'Jira Ticket created successfully.'

/** Preview resolves, create fails `failures` times with `failure`, then succeeds. */
function mockCreateFlow(target: BugTarget, failure: unknown, failures = 1) {
  let attempts = 0
  post.mockImplementation(async (path: string) => {
    if (path === previewPathFor(target)) return { title: 'Issue title', body: 'Issue body', similar_issues: [] }
    if (path === createPathFor(target)) {
      attempts += 1
      if (attempts <= failures) throw failure
      return { url: 'https://tracker/issue/1', key: 'KEY-1', title: 'Issue title', comment_id: 1 }
    }
    return {}
  })
}

describe('BugCreationDialog submit retry', () => {
  it.each(['github', 'gitlab', 'jira'] as const)(
    'keeps the generated issue after a failed %s create, and Retry resubmits the same payload',
    async (target) => {
      const user = userEvent.setup()
      const detail =
        target === 'github'
          ? 'GitHub is unavailable right now.'
          : target === 'gitlab'
            ? 'GitLab is unavailable right now.'
            : 'Jira is unavailable right now.'
      mockCreateFlow(target, new ApiError(502, 'Bad Gateway', { detail }))
      await openGeneratedPreview(user, target)

      await user.click(screen.getByRole('button', { name: createButtonNameFor(target) }))

      expect(await screen.findByRole('alert')).toHaveTextContent(detail)
      expect(screen.getByLabelText('Title')).toHaveValue('Issue title')
      expect(screen.getByLabelText('Body')).toHaveValue('Issue body')
      expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument()

      const before = post.mock.calls.filter(([path]) => path === createPathFor(target))
      await user.click(screen.getByRole('button', { name: /retry/i }))
      await waitFor(() =>
        expect(screen.getByText(createdSuccessTextFor(target))).toBeInTheDocument(),
      )

      // The preview is never regenerated, and the create payload is sent untouched.
      expect(post.mock.calls.filter(([path]) => path === previewPathFor(target))).toHaveLength(1)
      const createCalls = post.mock.calls.filter(([path]) => path === createPathFor(target))
      expect(createCalls).toHaveLength(before.length + 1)
      expect(createCalls[1][1]).toEqual(createCalls[0][1])
    },
  )

  // Uncertain-create warnings: when the retry may duplicate an already-filed
  // issue (5xx / no server answer) the user is told, and the server's own
  // proof that nothing was filed is never contradicted.
  it.each([
    {
      name: 'falls back to the generic message when the server sends no detail',
      failure: new ApiError(502, 'Bad Gateway', {}),
      expectAlert: 'Failed to create issue',
      // The HTTP status text is never shown to the user.
      alertWithout: 'Bad Gateway',
    },
    {
      name: 'warns that a 5xx create may already have filed the issue',
      failure: new ApiError(502, 'Bad Gateway', { detail: 'GitHub did not answer.' }),
      expectStatus: 'the issue may already have been filed. Check GitHub Issue before you retry',
    },
    {
      name: 'does not warn when the 5xx detail says the issue was not filed',
      // The server's own outage refusal already tells the user to retry, so an
      // amber "may already have been filed" under it would contradict it.
      failure: new ApiError(502, 'Bad Gateway', {
        detail: 'GitHub is unavailable right now, so your bug report was not filed. Try again in a few minutes.',
      }),
      expectAlert: 'your bug report was not filed. Try again in a few minutes.',
      noWarning: true,
    },
    {
      name: 'warns when no server answer came back at all',
      failure: new TypeError('Failed to fetch'),
      expectStatus: 'may already have been filed',
    },
    {
      name: 'does not warn when a 4xx refusal proves nothing was filed',
      failure: new ApiError(403, 'Forbidden', { detail: 'GitHub token is missing the repo scope.' }),
      expectAlert: 'missing the repo scope',
      noWarning: true,
    },
  ] as Array<{
    name: string
    failure: unknown
    expectAlert?: string
    alertWithout?: string
    expectStatus?: string
    noWarning?: boolean
  }>)('$name', async ({ failure, expectAlert, alertWithout, expectStatus, noWarning }) => {
    const user = userEvent.setup()
    mockCreateFlow('github', failure)
    await openGeneratedPreview(user)

    await user.click(screen.getByRole('button', { name: /create github issue/i }))
    if (expectStatus) {
      expect(await screen.findByText(expectStatus, { exact: false })).toHaveAttribute('role', 'status')
    } else {
      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent(expectAlert!)
      if (alertWithout) expect(alert).not.toHaveTextContent(alertWithout)
    }
    if (noWarning) expect(screen.queryByText(/may already have been filed/i)).not.toBeInTheDocument()
  })

  it('adopts an issue filed while the create was failing instead of duplicating it', async () => {
    const user = userEvent.setup()
    mockCreateFlow('github', new ApiError(502, 'Bad Gateway', { detail: 'GitHub is unavailable right now.' }))
    // The POST reports a failure, but the server did file the issue: its
    // tracked-in link appears between the snapshot and the failure.
    let reads = 0
    get.mockImplementation(withAccountRow((path) => {
      if (path.startsWith('/api/ai-models')) return catalog
      if (path.endsWith('/issue-prompt')) return { issue_prompt: 'Describe the bug' }
      if (path.endsWith('/tracked-in')) {
        reads += 1
        return reads === 1 ? { tracked_in: {} } : { tracked_in: { 'test-a': [{ id: 7, tracked_in_url: 'https://tracker/issue/7', tracked_in_type: 'github', tracked_in_by: 'alice' }] } }
      }
      return {}
    }))
    await openGeneratedPreview(user)

    await user.click(screen.getByRole('button', { name: /create github issue/i }))

    expect(await screen.findByText('GitHub Issue created successfully.')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /open github issue/i })).toHaveAttribute('href', 'https://tracker/issue/7')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    // No duplicate POST: one create attempt, and the failure was not retried.
    expect(post.mock.calls.filter(([path]) => path === createPathFor('github'))).toHaveLength(1)
  })

  it('omits the success link when the returned createdUrl is unsafe', async () => {
    const user = userEvent.setup()
    post.mockImplementation(async (path: string) => {
      if (path === previewPathFor('github')) return { title: 'Issue title', body: 'Issue body', similar_issues: [] }
      if (path === createPathFor('github')) {
        return { url: 'javascript:alert(1)', key: 'KEY-1', title: 'Issue title', comment_id: 1 }
      }
      return {}
    })
    await openGeneratedPreview(user, 'github')

    await user.click(screen.getByRole('button', { name: createButtonNameFor('github') }))

    expect(await screen.findByText('GitHub Issue created successfully.')).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /open github issue/i })).not.toBeInTheDocument()
    expect(document.querySelector('a[href^="javascript:"]')).toBeNull()
  })

  it('never adopts another user\'s issue for the same failure', async () => {
    const user = userEvent.setup()
    mockCreateFlow('github', new ApiError(502, 'Bad Gateway', { detail: 'GitHub is unavailable right now.' }))
    // Bob files an issue for this same failure while our POST fails: the link is
    // scoped to our failure and tracker, but it is not the issue we created.
    let reads = 0
    get.mockImplementation(withAccountRow((path) => {
      if (path.startsWith('/api/ai-models')) return catalog
      if (path.endsWith('/issue-prompt')) return { issue_prompt: 'Describe the bug' }
      if (path.endsWith('/tracked-in')) {
        reads += 1
        return reads === 1 ? { tracked_in: {} } : { tracked_in: { 'test-a': [{ id: 7, tracked_in_url: 'https://tracker/issue/7', tracked_in_type: 'github', tracked_in_by: 'bob' }] } }
      }
      return {}
    }))
    await openGeneratedPreview(user)

    await user.click(screen.getByRole('button', { name: /create github issue/i }))

    expect(await screen.findByRole('alert')).toHaveTextContent('GitHub is unavailable right now.')
    expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument()
    expect(screen.queryByText('GitHub Issue created successfully.')).not.toBeInTheDocument()
  })

  it('never reports another failure\'s new link as this create succeeding', async () => {
    const user = userEvent.setup()
    mockCreateFlow('github', new ApiError(502, 'Bad Gateway', { detail: 'GitHub is unavailable right now.' }))
    // Someone else files an issue for a different test while our POST fails.
    get.mockImplementation(withAccountRow((path) => {
      if (path.startsWith('/api/ai-models')) return catalog
      if (path.endsWith('/issue-prompt')) return { issue_prompt: 'Describe the bug' }
      if (path.endsWith('/tracked-in')) {
        return { tracked_in: { 'test-b': [{ id: 9, tracked_in_url: 'https://tracker/issue/9', tracked_in_type: 'github', tracked_in_by: 'bob' }] } }
      }
      return {}
    }))
    await openGeneratedPreview(user)

    await user.click(screen.getByRole('button', { name: /create github issue/i }))

    expect(await screen.findByRole('alert')).toHaveTextContent('GitHub is unavailable right now.')
    expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument()
    expect(screen.queryByText('GitHub Issue created successfully.')).not.toBeInTheDocument()
  })

  it('still offers the retry when the tracked-in check itself fails', async () => {
    const user = userEvent.setup()
    mockCreateFlow('github', new ApiError(502, 'Bad Gateway', { detail: 'GitHub is unavailable right now.' }))
    get.mockImplementation(withAccountRow((path) => {
      if (path.startsWith('/api/ai-models')) return catalog
      if (path.endsWith('/issue-prompt')) return { issue_prompt: 'Describe the bug' }
      if (path.endsWith('/tracked-in')) throw new Error('tracked-in unavailable')
      return {}
    }))
    await openGeneratedPreview(user)

    await user.click(screen.getByRole('button', { name: /create github issue/i }))

    // The create still runs and the failure is reported, not left spinning.
    expect(await screen.findByRole('alert')).toHaveTextContent('GitHub is unavailable right now.')
    expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument()
    expect(post.mock.calls.filter(([path]) => path === createPathFor('github'))).toHaveLength(1)
  })

  it('double-clicking Retry submits once', async () => {
    const user = userEvent.setup()
    mockCreateFlow('github', new ApiError(502, 'Bad Gateway', { detail: 'GitHub is unavailable right now.' }))
    await openGeneratedPreview(user)

    await user.click(screen.getByRole('button', { name: /create github issue/i }))
    await waitFor(() => expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument())

    const retryButton = screen.getByRole('button', { name: /retry/i })
    fireEvent.click(retryButton)
    fireEvent.click(retryButton)
    await waitFor(() => expect(screen.getByText('GitHub Issue created successfully.')).toBeInTheDocument())

    // One failed create + exactly one retry.
    expect(post.mock.calls.filter(([path]) => path === createPathFor('github'))).toHaveLength(2)
  })
})

describe('BugCreationDialog similar issues', () => {
  it('lists similar issues through the shared match list', async () => {
    const user = userEvent.setup()
    post.mockResolvedValue({
      title: 'Issue title',
      body: 'Issue body',
      similar_issues: [
        { number: 42, key: '', title: 'Login 500', url: 'https://github.com/org/repo/issues/42', status: 'open' },
      ],
    })
    await openGeneratedPreview(user)

    expect(screen.getByText('1 similar issue found')).toBeInTheDocument()
    const link = screen.getByText('#42: Login 500').closest('a')
    expect(link).toHaveAttribute('href', 'https://github.com/org/repo/issues/42')
    expect(screen.getByText('open')).toBeInTheDocument()
  })
})

describe('BugCreationDialog tracker credential', () => {
  const CREDENTIAL_KEYS = ['github_token', 'gitlab_token', 'jira_token', 'jira_email', 'jira_sa_token']

  it.each(['github', 'gitlab'] as const)(
    'sends no tracker credential in the %s preview or create payload',
    async (target) => {
      const user = userEvent.setup()
      await openGeneratedPreview(user, target)
      await user.click(screen.getByRole('button', { name: createButtonNameFor(target) }))
      await waitFor(() => expect(screen.getByText(createdSuccessTextFor(target))).toBeInTheDocument())

      const trackerBodies = post.mock.calls
        .filter(([path]) => path === previewPathFor(target) || path === createPathFor(target))
        .map(([, body]) => body as Record<string, unknown>)
      expect(trackerBodies).toHaveLength(2)
      for (const body of trackerBodies) {
        for (const key of CREDENTIAL_KEYS) expect(body).not.toHaveProperty(key)
      }
    },
  )

  it.each([
    ['github', '/results/job-1/preview-github-issue', 'GitHub'],
    ['gitlab', '/results/job-1/preview-gitlab-issue', 'GitLab'],
    ['jira', '/results/job-1/preview-jira-bug', 'Jira'],
  ] as const)(
    'disables Create and points at Profile Settings when the row holds no %s token',
    async (target, previewPath, providerLabel) => {
      mockUserTokens.mockReturnValue({
        github_token: '',
        gitlab_token: '',
        jira_email: '',
        jira_token: '',
        jira_sa_token: '',
      })
      const user = userEvent.setup()
      await openGeneratedPreview(user, target)

      expect(post.mock.calls.filter(([path]) => path === previewPath)).toHaveLength(1)
      const profileLink = await screen.findByRole('link', { name: /Open Profile Settings/ })
      expect(profileLink).toBeInTheDocument()
      expect(screen.getByText(new RegExp(`${providerLabel} token required`, 'i'))).toBeInTheDocument()
      expect(screen.getByRole('button', { name: createButtonNameFor(target) })).toBeDisabled()
    },
  )

  it('explains when a saved GitLab token could not be read and disables Create', async () => {
    mockUserTokens.mockReturnValue({
      github_token: '',
      gitlab_token: '',
      gitlab_token_unreadable: true,
      jira_email: '',
      jira_token: '',
      jira_sa_token: '',
    })
    const user = userEvent.setup()
    await openGeneratedPreview(user, 'gitlab')

    const profileLink = await screen.findByRole('link', { name: /Open Profile Settings/ })
    expect(profileLink).toHaveAttribute('href', '/settings')
    expect(screen.getByText('GitLab token could not be read')).toBeInTheDocument()
    expect(screen.getByText(/Your saved GitLab token could not be read/i)).toBeInTheDocument()
    expect(screen.queryByText(/GitLab token required/i)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /create gitlab issue/i })).toBeDisabled()
  })

  it('keeps Create usable when the credential read fails, and enabled when the row holds a token', async () => {
    get.mockImplementation(async (path) => {
      if (path === '/api/user/tokens') throw new Error('server unavailable')
      if (path === '/api/default-server-settings') return aiDefaults
      if (path.startsWith('/api/ai-models')) return catalog
      if (path.endsWith('/issue-prompt')) return { issue_prompt: 'Describe the bug' }
      return {}
    })
    let user = userEvent.setup()
    await openGeneratedPreview(user)

    // A failed read leaves the row unknown, not empty: the server's own refusal
    // names the fix, while a disabled button leaves no way to try.
    expect(screen.getByRole('button', { name: /create github issue/i })).toBeEnabled()
    expect(screen.queryByRole('link', { name: /Open Profile Settings/ })).not.toBeInTheDocument()

    cleanup()
    get.mockImplementation(withAccountRow((path) => {
      if (path.startsWith('/api/ai-models')) return catalog
      if (path.endsWith('/issue-prompt')) return { issue_prompt: 'Describe the bug' }
      return {}
    }))
    user = userEvent.setup()
    await openGeneratedPreview(user)
    expect(screen.getByRole('button', { name: /create github issue/i })).toBeEnabled()
    expect(screen.queryByRole('link', { name: /Open Profile Settings/ })).not.toBeInTheDocument()
  })
})

function makeAttachmentCapabilities(
  overrides?: Partial<Capabilities['issue_attachments']>,
): Capabilities {
  return {
    github_issues_enabled: true,
    jira_issues_enabled: true,
    issue_attachments: {
      max_files: 3,
      max_file_bytes: 5242880,
      max_total_bytes: 10485760,
      max_run_bytes: 209715200,
      max_owner_bytes: 524288000,
      types: ['text/plain', 'image/png', 'image/jpeg', 'image/gif', 'image/webp'],
      report_github: { available: true, reason: 'available' },
      report_gitlab: { available: true, reason: 'available' },
      report_jira: { available: true, reason: 'available' },
      feedback: { available: true, reason: 'available' },
      chat_ui: { available: false, reason: 'browser_chat_unsupported' },
      direct_chat: { available: true, reason: 'available' },
      ...overrides,
    },
  }
}

async function openPreviewWithCapabilities(
  user: ReturnType<typeof userEvent.setup>,
  target: BugTarget,
  capabilities?: Capabilities | null,
) {
  const view = render(
    <MemoryRouter>
      <ReportProvider>
        <BugCreationDialog
          open
          onOpenChange={() => {}}
          jobId="job-1"
          testName="test-a"
          target={target}
          capabilities={capabilities}
        />
      </ReportProvider>
    </MemoryRouter>,
  )
  await waitFor(() => expect(screen.getByLabelText('Issue Prompt')).toBeInTheDocument())
  await user.click(screen.getByRole('button', { name: /continue/i }))
  await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())
  return view
}

describe('BugCreationDialog issue attachments', () => {
  afterEach(() => vi.restoreAllMocks())

  it('disables the picker while capabilities are pending or unavailable', async () => {
    const user = userEvent.setup()
    get.mockImplementation(withAccountRow((path) => {
      if (path === '/api/capabilities') return new Promise(() => {})
      if (path.startsWith('/api/ai-models')) return catalog
      if (path.endsWith('/issue-prompt')) return { issue_prompt: 'Describe the bug' }
      return {}
    }))
    await openGeneratedPreview(user, 'github')

    expect(screen.getByRole('button', { name: 'Attach files' })).toBeDisabled()
    expect(screen.getByText('Checking attachment capabilities...')).toBeInTheDocument()
  })

  it('reads capabilities from ReportState without fetching /api/capabilities', async () => {
    const user = userEvent.setup()
    function WithLoadedReportCapabilities({ caps, children }: { caps: Capabilities | null; children: ReactNode }) {
      const dispatch = useReportDispatch()
      const { capabilitiesLoaded } = useReportState()
      useEffect(() => {
        dispatch({ type: 'SET_CAPABILITIES', payload: caps })
      }, [caps, dispatch])
      return capabilitiesLoaded ? <>{children}</> : null
    }
    render(
      <MemoryRouter>
        <ReportProvider>
          <WithLoadedReportCapabilities caps={makeAttachmentCapabilities()}>
            <BugCreationDialog open onOpenChange={() => {}} jobId="job-1" testName="test-a" target="jira" />
          </WithLoadedReportCapabilities>
        </ReportProvider>
      </MemoryRouter>,
    )
    await waitFor(() => expect(screen.getByLabelText('Issue Prompt')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: /continue/i }))
    await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())

    expect(screen.getByRole('button', { name: 'Attach files' })).toBeEnabled()
    expect(screen.getByText('Up to 3 files (5 MiB each, 10 MiB total).')).toBeInTheDocument()
    expect(get.mock.calls.filter(([path]) => path === '/api/capabilities')).toHaveLength(0)
  })

  it('disables the picker with mapped reasons per target tracker and shows limits when available', async () => {
    const user = userEvent.setup()
    const caps = makeAttachmentCapabilities({
      report_github: { available: false, reason: 'public_base_url_required' },
      report_gitlab: { available: false, reason: 'tracker_disabled' },
      report_jira: { available: false, reason: 'tracker_disabled' },
    })

    await openPreviewWithCapabilities(user, 'github', caps)
    expect(screen.getByRole('button', { name: 'Attach files' })).toBeDisabled()
    expect(screen.getByText(/PUBLIC_BASE_URL/)).toBeInTheDocument()
    // Preloaded capabilities skip /api/capabilities network fetch
    expect(get.mock.calls.filter(([path]) => path === '/api/capabilities')).toHaveLength(0)
    cleanup()

    await openPreviewWithCapabilities(user, 'gitlab', caps)
    expect(screen.getByRole('button', { name: 'Attach files' })).toBeDisabled()
    expect(screen.getByText(/issue tracker is disabled/i)).toBeInTheDocument()
    cleanup()

    await openPreviewWithCapabilities(user, 'jira', caps)
    expect(screen.getByRole('button', { name: 'Attach files' })).toBeDisabled()
    expect(screen.getByText(/issue tracker is disabled/i)).toBeInTheDocument()
    cleanup()

    await openPreviewWithCapabilities(user, 'gitlab', makeAttachmentCapabilities())
    expect(screen.getByRole('button', { name: 'Attach files' })).toBeEnabled()
    expect(screen.getByText('Up to 3 files (5 MiB each, 10 MiB total).')).toBeInTheDocument()
    cleanup()

    await openPreviewWithCapabilities(user, 'github', makeAttachmentCapabilities())
    expect(screen.getByRole('button', { name: 'Attach files' })).toBeEnabled()
    expect(screen.getByText('Up to 3 files (5 MiB each, 10 MiB total).')).toBeInTheDocument()
  })

  it('omits attachments when none are selected and encodes selected files inside guarded create', async () => {
    const user = userEvent.setup()
    const summary: IssueAttachmentSummary = {
      count: 1,
      types: ['text/plain'],
      native_attached: 0,
      linked: 1,
      failed_count: 0,
      files: [{ filename: 'keep.log', id: 'att-1', delivery: 'hosted', reason: 'hosted' }],
    }
    post.mockImplementation(async (path: string) => {
      if (path === previewPathFor('github')) return { title: 'Issue title', body: 'Issue body', similar_issues: [] }
      if (path === createPathFor('github')) {
        return { url: 'https://github.com/org/repo/issues/10', key: '', number: 10, title: 'Issue title', comment_id: 1, attachments: summary }
      }
      return {}
    })

    await openPreviewWithCapabilities(user, 'github', makeAttachmentCapabilities())
    const fileInput = screen.getByLabelText('Issue attachments')
    fireEvent.change(fileInput, {
      target: {
        files: [
          new File(['drop-me'], 'drop.log'),
          new File(['hello'], 'keep.log'),
        ],
      },
    })
    expect(screen.getByText('drop.log')).toBeInTheDocument()
    expect(screen.getByText('keep.log')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Remove drop.log' }))
    expect(screen.queryByText('drop.log')).not.toBeInTheDocument()

    // Double-click Create: submit guard prevents concurrent FileReader + POST execution
    const createBtn = screen.getByRole('button', { name: /create github issue/i })
    fireEvent.click(createBtn)
    fireEvent.click(createBtn)

    await waitFor(() => expect(screen.getByText('GitHub Issue created successfully.')).toBeInTheDocument())

    const previewCalls = post.mock.calls.filter(([path]) => path === previewPathFor('github'))
    expect(previewCalls[0][1]).not.toHaveProperty('attachments')

    const createCalls = post.mock.calls.filter(([path]) => path === createPathFor('github'))
    expect(createCalls).toHaveLength(1)
    expect(createCalls[0][1]).toMatchObject({
      title: 'Issue title',
      body: 'Issue body',
      attachments: [{ filename: 'keep.log', data_b64: btoa('hello') }],
    })

    // Hosted summary rendered without fallback/unknown warning
    const summaryBox = screen.getByTestId('attachment-delivery-summary')
    expect(summaryBox).toHaveTextContent('Attachments (1)')
    expect(summaryBox).toHaveTextContent('text/plain')
    expect(summaryBox).toHaveTextContent('keep.log')
    expect(summaryBox).toHaveTextContent('Hosted link in issue body')
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it('revalidates selected files against capability limits tightened after the selection', async () => {
    const user = userEvent.setup()
    const readSpy = vi.spyOn(FileReader.prototype, 'readAsDataURL')
    const { rerender } = await openPreviewWithCapabilities(user, 'github', makeAttachmentCapabilities({
      max_files: 2, max_file_bytes: 10, max_total_bytes: 15,
    }))

    // A file valid under the limits that were live when it was picked.
    fireEvent.change(screen.getByLabelText('Issue attachments'), {
      target: { files: [new File(['0123456789'], 'ten.log')] },
    })
    expect(screen.getByText('ten.log')).toBeInTheDocument()

    // The server tightens the per-file limit before the submit.
    rerender(
      <MemoryRouter>
        <ReportProvider>
          <BugCreationDialog
            open
            onOpenChange={() => {}}
            jobId="job-1"
            testName="test-a"
            target="github"
            capabilities={makeAttachmentCapabilities({ max_files: 2, max_file_bytes: 8, max_total_bytes: 15 })}
          />
        </ReportProvider>
      </MemoryRouter>,
    )
    readSpy.mockClear()
    await user.click(screen.getByRole('button', { name: /create github issue/i }))

    // Submit revalidates against the CURRENT limits: the error is surfaced and
    // the now-oversized file is neither read nor posted.
    expect(await screen.findByRole('alert')).toHaveTextContent('ten.log (10 bytes) exceeds the 8 bytes per-file limit.')
    expect(readSpy).not.toHaveBeenCalled()
    expect(post.mock.calls.filter(([path]) => path === createPathFor('github'))).toHaveLength(0)
  })

  it('surfaces FileReader failure without POST or uncertain warning and retains files for retry', async () => {
    const user = userEvent.setup()
    post.mockImplementation(async (path: string) => {
      if (path === previewPathFor('github')) return { title: 'Issue title', body: 'Issue body', similar_issues: [] }
      if (path === createPathFor('github')) {
        return { url: 'https://github.com/org/repo/issues/11', key: '', number: 11, title: 'Issue title', comment_id: 1 }
      }
      return {}
    })
    await openPreviewWithCapabilities(user, 'github', makeAttachmentCapabilities())

    const fileInput = screen.getByLabelText('Issue attachments')
    fireEvent.change(fileInput, { target: { files: [new File(['bad'], 'unreadable.log')] } })

    const spy = vi.spyOn(FileReader.prototype, 'readAsDataURL').mockImplementationOnce(function (this: FileReader) {
      this.dispatchEvent(new ProgressEvent('error'))
    })

    await user.click(screen.getByRole('button', { name: /create github issue/i }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Could not read unreadable.log')
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(post.mock.calls.filter(([path]) => path === createPathFor('github'))).toHaveLength(0)
    expect(screen.getByText('unreadable.log')).toBeInTheDocument()

    spy.mockRestore()
    await user.click(screen.getByRole('button', { name: /retry/i }))
    await waitFor(() => expect(screen.getByText('GitHub Issue created successfully.')).toBeInTheDocument())
    expect(post.mock.calls.filter(([path]) => path === createPathFor('github'))).toHaveLength(1)
  })

  it.each([
    [400, 'Bad Request', { detail: 'Unsupported attachment extension .svg on diagram.svg.' }, 'Unsupported attachment extension .svg'],
    [413, 'Payload Too Large', { detail: 'Request body exceeds 15 MiB attachment limit.' }, 'exceeds 15 MiB attachment limit'],
    [422, 'Unprocessable Entity', { detail: [{ msg: 'Invalid attachment payload schema' }] }, 'Invalid attachment payload schema'],
  ])('surfaces %i refusal visibly while retaining selected files for safe retry', async (status, statusText, body, expectedText) => {
    const user = userEvent.setup()
    mockCreateFlow('github', new ApiError(status, statusText, body))
    await openPreviewWithCapabilities(user, 'github', makeAttachmentCapabilities())

    fireEvent.change(screen.getByLabelText('Issue attachments'), {
      target: { files: [new File(['log-bytes'], 'trace.log')] },
    })

    await user.click(screen.getByRole('button', { name: /create github issue/i }))

    expect(await screen.findByRole('alert')).toHaveTextContent(expectedText)
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(screen.getByText('trace.log')).toBeInTheDocument()
    const retryBtn = screen.getByRole('button', { name: /retry/i })
    expect(retryBtn).toBeEnabled()

    await user.click(retryBtn)
    await waitFor(() => expect(screen.getByText('GitHub Issue created successfully.')).toBeInTheDocument())
  })

  it('warns never to resubmit on uncertain create while retaining files for inspection and blocking blind retry', async () => {
    const user = userEvent.setup()
    mockCreateFlow('github', new ApiError(502, 'Bad Gateway', { detail: 'GitHub did not answer.' }))
    await openPreviewWithCapabilities(user, 'github', makeAttachmentCapabilities())

    fireEvent.change(screen.getByLabelText('Issue attachments'), {
      target: { files: [new File(['evidence'], 'evidence.log')] },
    })

    await user.click(screen.getByRole('button', { name: /create github issue/i }))

    // The loading spinner is a status too, so wait for the text and not only for the role.
    const warning = await screen.findByText(/may already have been filed.*never resubmit blindly/i)
    expect(warning).toHaveAttribute('role', 'status')
    expect(warning).toHaveTextContent(/Selected files remain listed below for inspection/i)
    expect(screen.getByText('evidence.log')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /retry/i })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Remove evidence.log' })).toBeDisabled()
  })

  it('clears selected files when the dialog closes and reopens', async () => {
    const user = userEvent.setup()
    const caps = makeAttachmentCapabilities()
    const { rerender } = render(
      <MemoryRouter>
        <ReportProvider>
          <BugCreationDialog open onOpenChange={() => {}} jobId="job-1" testName="test-a" target="github" capabilities={caps} />
        </ReportProvider>
      </MemoryRouter>,
    )
    await waitFor(() => expect(screen.getByLabelText('Issue Prompt')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: /continue/i }))
    await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())

    fireEvent.change(screen.getByLabelText('Issue attachments'), {
      target: { files: [new File(['abc'], 'session1.log')] },
    })
    expect(screen.getByText('session1.log')).toBeInTheDocument()

    rerender(
      <MemoryRouter>
        <ReportProvider>
          <BugCreationDialog open={false} onOpenChange={() => {}} jobId="job-1" testName="test-a" target="github" capabilities={caps} />
        </ReportProvider>
      </MemoryRouter>,
    )
    rerender(
      <MemoryRouter>
        <ReportProvider>
          <BugCreationDialog open onOpenChange={() => {}} jobId="job-1" testName="test-a" target="github" capabilities={caps} />
        </ReportProvider>
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())
    expect(screen.queryByText('session1.log')).not.toBeInTheDocument()
  })

  it('renders Jira fallback_only and native_outcome_unknown delivery summaries with duplicate-create warnings', async () => {
    const user = userEvent.setup()
    const jiraSummary: IssueAttachmentSummary = {
      count: 3,
      types: ['image/png', 'text/plain'],
      native_attached: 1,
      linked: 3,
      failed_count: 2,
      files: [
        { filename: 'ok.png', id: 'id-1', delivery: 'native_and_hosted', reason: 'native_attached' },
        { filename: 'denied.log', id: 'id-2', delivery: 'fallback_only', reason: 'native_refused' },
        { filename: 'slow.log', id: 'id-3', delivery: 'native_outcome_unknown', reason: 'native_outcome_unknown' },
      ],
    }
    post.mockImplementation(async (path: string) => {
      if (path === previewPathFor('jira')) return { title: 'Jira bug', body: 'Bug details', similar_issues: [] }
      if (path === createPathFor('jira')) {
        return { url: 'https://jira.example.com/browse/MTV-9', key: 'MTV-9', title: 'Jira bug', comment_id: 2, attachments: jiraSummary }
      }
      return {}
    })

    await openPreviewWithCapabilities(user, 'jira', makeAttachmentCapabilities())
    fireEvent.change(screen.getByLabelText('Issue attachments'), {
      target: { files: [new File(['1'], 'ok.png'), new File(['2'], 'denied.log'), new File(['3'], 'slow.log')] },
    })

    await user.click(screen.getByRole('button', { name: /create jira ticket/i }))
    await waitFor(() => expect(screen.getByText('Jira Ticket created successfully.')).toBeInTheDocument())

    const summaryBox = screen.getByTestId('attachment-delivery-summary')
    expect(summaryBox).toHaveTextContent('Attachments (3)')
    expect(summaryBox).toHaveTextContent('ok.png')
    expect(summaryBox).toHaveTextContent('Attached in Jira + hosted link')
    expect(summaryBox).toHaveTextContent('denied.log')
    expect(summaryBox).toHaveTextContent('Hosted fallback link only (Jira refused native upload)')
    expect(summaryBox).toHaveTextContent('slow.log')
    expect(summaryBox).toHaveTextContent('Jira native outcome unknown; hosted link in issue body')

    const statusBox = screen.getByRole('status')
    expect(statusBox).toHaveTextContent(/One or more Jira native uploads were unavailable.*Do not resubmit/i)
    expect(statusBox).toHaveTextContent(/Jira native upload outcome is unknown.*Never resubmit/i)
  })
})

describe('BugCreationDialog repository picker', () => {
  async function openGitPreviewWithRepos(
    user: ReturnType<typeof userEvent.setup>,
    target: 'github' | 'gitlab',
    availableRepos: Array<{ name: string; url: string; ref?: string }>,
    defaultRepoMatched?: boolean,
    capabilities?: Capabilities | null,
  ) {
    render(
      <MemoryRouter>
        <ReportProvider>
          <BugCreationDialog
            open
            onOpenChange={() => {}}
            jobId="job-1"
            testName="test-a"
            target={target}
            availableRepos={availableRepos}
            defaultRepoMatched={defaultRepoMatched}
            capabilities={capabilities}
          />
        </ReportProvider>
      </MemoryRouter>,
    )
    await waitFor(() => expect(screen.getByRole('button', { name: /continue/i })).toBeEnabled())
    await user.click(screen.getByRole('button', { name: /continue/i }))
    await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())
  }

  it.each([
    {
      target: 'github' as const,
      repoUrl: 'https://github.com/kubevirt/containerized-data-importer',
      payloadKey: 'github_repo_url',
    },
    {
      target: 'gitlab' as const,
      repoUrl: 'https://gitlab.example.com/group/sub/project',
      payloadKey: 'gitlab_repo_url',
    },
  ])(
    'handles a single $target repo without rendering a redundant picker and submits its URL on preview and create',
    async ({ target, repoUrl, payloadKey }) => {
      const user = userEvent.setup()

      await openGitPreviewWithRepos(user, target, [
        { name: 'project', url: repoUrl, ref: 'main' },
      ])

      expect(screen.queryByRole('combobox', { name: 'Repository' })).not.toBeInTheDocument()
      expect(post).toHaveBeenCalledWith(
        previewPathFor(target),
        expect.objectContaining({ [payloadKey]: repoUrl }),
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      )

      await user.click(screen.getByRole('button', { name: createButtonNameFor(target) }))
      await waitFor(() => expect(screen.getByText(createdSuccessTextFor(target))).toBeInTheDocument())
      expect(post).toHaveBeenCalledWith(
        createPathFor(target),
        expect.objectContaining({ [payloadKey]: repoUrl }),
      )
    },
  )

  it('renders a Repository picker for multi-repo GitLab targets and submits the selected gitlab_repo_url', async () => {
    const user = userEvent.setup()
    const firstUrl = 'https://gitlab.example.com/group/tests-repo'
    const secondUrl = 'https://gitlab.example.com/group/product-repo'

    await openGitPreviewWithRepos(user, 'gitlab', [
      { name: 'tests-repo', url: firstUrl, ref: 'main' },
      { name: 'product-repo', url: secondUrl, ref: 'main' },
    ])

    const picker = screen.getByRole('combobox', { name: 'Repository' })
    expect(picker).toHaveTextContent('tests-repo')
    await user.click(picker)
    await user.click(await screen.findByRole('option', { name: 'product-repo' }))

    await user.click(screen.getByRole('button', { name: createButtonNameFor('gitlab') }))
    await waitFor(() => expect(screen.getByText(createdSuccessTextFor('gitlab'))).toBeInTheDocument())
    expect(post).toHaveBeenCalledWith(
      createPathFor('gitlab'),
      expect.objectContaining({ gitlab_repo_url: secondUrl }),
    )
  })

  it.each([
    {
      target: 'github' as const,
      repoName: 'gh-app',
      repoUrl: 'https://github.com/org/app-repo',
      payloadKey: 'github_repo_url',
    },
    {
      target: 'gitlab' as const,
      repoName: 'gl-app',
      repoUrl: 'https://gitlab.example.com/group/app-repo',
      payloadKey: 'gitlab_repo_url',
    },
  ])(
    'when defaultRepoMatched is false for $target with 1 compatible repo, defaults to server/job in prompt step, omits $payloadKey by default, and sends it on preview and create when selected before Continue',
    async ({ target, repoName, repoUrl, payloadKey }) => {
      const user = userEvent.setup()
      const renderDialog = () => render(
        <MemoryRouter>
          <ReportProvider>
            <BugCreationDialog
              open
              onOpenChange={() => {}}
              jobId="job-1"
              testName="test-a"
              target={target}
              availableRepos={[{ name: repoName, url: repoUrl, ref: 'main' }]}
              defaultRepoMatched={false}
            />
          </ReportProvider>
        </MemoryRouter>,
      )

      // First pass: prompt picker defaults to server/job and omits repo URL on both preview and create.
      const first = renderDialog()
      await waitFor(() => expect(screen.getByRole('button', { name: /continue/i })).toBeEnabled())
      expect(screen.getByRole('combobox', { name: 'Repository' })).toHaveTextContent('Default (server / job)')
      await user.click(screen.getByRole('button', { name: /continue/i }))
      await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())

      const previewBody = post.mock.calls.find(([path]) => path === previewPathFor(target))?.[1] as Record<string, unknown>
      expect(previewBody).toBeDefined()
      expect(previewBody).not.toHaveProperty(payloadKey)

      const picker = screen.getByRole('combobox', { name: 'Repository' })
      expect(picker).toHaveTextContent('Default (server / job)')
      await user.click(screen.getByRole('button', { name: createButtonNameFor(target) }))
      await waitFor(() => expect(screen.getByText(createdSuccessTextFor(target))).toBeInTheDocument())

      const defaultCreateBody = post.mock.calls.find(([path]) => path === createPathFor(target))?.[1] as Record<string, unknown>
      expect(defaultCreateBody).toBeDefined()
      expect(defaultCreateBody).not.toHaveProperty(payloadKey)

      first.unmount()
      post.mockClear()

      // Second pass: selecting the compatible repo in the prompt step sends its URL on preview and create.
      renderDialog()
      await waitFor(() => expect(screen.getByRole('button', { name: /continue/i })).toBeEnabled())
      const promptPicker = screen.getByRole('combobox', { name: 'Repository' })
      expect(promptPicker).toHaveTextContent('Default (server / job)')
      await user.click(promptPicker)
      await user.click(await screen.findByRole('option', { name: repoName }))

      await user.click(screen.getByRole('button', { name: /continue/i }))
      await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())
      expect(post).toHaveBeenCalledWith(
        previewPathFor(target),
        expect.objectContaining({ [payloadKey]: repoUrl }),
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      )
      expect(screen.getByRole('combobox', { name: 'Repository' })).toHaveTextContent(repoName)

      await user.click(screen.getByRole('button', { name: createButtonNameFor(target) }))
      await waitFor(() => expect(screen.getByText(createdSuccessTextFor(target))).toBeInTheDocument())
      expect(post).toHaveBeenCalledWith(
        createPathFor(target),
        expect.objectContaining({ [payloadKey]: repoUrl }),
      )
    },
  )

  it.each([
    {
      target: 'github' as const,
      firstUrl: 'https://github.com/org/tests-repo',
      secondUrl: 'https://github.com/org/product-repo',
    },
    {
      target: 'gitlab' as const,
      firstUrl: 'https://gitlab.example.com/group/tests-repo',
      secondUrl: 'https://gitlab.example.com/group/product-repo',
    },
  ])(
    'changing Repository in the $target preview step clears stale similar issues, shows unchecked-duplicates notice, and resets after re-running preview',
    async ({ target, firstUrl, secondUrl }) => {
      const user = userEvent.setup()
      post.mockImplementation(async (path: string) => {
        if (path === previewPathFor(target)) {
          return {
            title: 'Generated title',
            body: 'Generated body',
            similar_issues: [
              { number: 42, key: '', title: 'Existing dup', url: `${firstUrl}/issues/42`, status: 'open' },
            ],
          }
        }
        if (path === createPathFor(target)) {
          throw new ApiError(400, 'Bad Request', { detail: 'Repository rejected the request; issue was not filed.' })
        }
        return {}
      })

      await openGitPreviewWithRepos(user, target, [
        { name: 'tests-repo', url: firstUrl, ref: 'main' },
        { name: 'product-repo', url: secondUrl, ref: 'main' },
      ])

      expect(screen.getByTestId('similar-issues')).toBeInTheDocument()
      expect(screen.queryByTestId('duplicates-unchecked-notice')).not.toBeInTheDocument()

      fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Edited issue title' } })
      fireEvent.change(screen.getByLabelText('Body'), { target: { value: 'Edited issue body' } })

      await user.click(screen.getByRole('button', { name: createButtonNameFor(target) }))
      expect(await screen.findByRole('alert')).toBeInTheDocument()
      expect(screen.queryByRole('status')).not.toBeInTheDocument()
      expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument()

      await user.click(screen.getByRole('combobox', { name: 'Repository' }))
      await user.click(await screen.findByRole('option', { name: 'product-repo' }))

      expect(screen.queryByTestId('similar-issues')).not.toBeInTheDocument()
      expect(screen.getByTestId('duplicates-unchecked-notice')).toBeInTheDocument()
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(screen.queryByRole('status')).not.toBeInTheDocument()
      expect(screen.getByRole('button', { name: createButtonNameFor(target) })).toBeInTheDocument()
      expect(screen.getByLabelText('Title')).toHaveValue('Edited issue title')
      expect(screen.getByLabelText('Body')).toHaveValue('Edited issue body')

      // Switching back to the originally previewed repo keeps the notice because similar issues were already cleared.
      await user.click(screen.getByRole('combobox', { name: 'Repository' }))
      await user.click(await screen.findByRole('option', { name: 'tests-repo' }))
      expect(screen.queryByTestId('similar-issues')).not.toBeInTheDocument()
      expect(screen.getByTestId('duplicates-unchecked-notice')).toBeInTheDocument()

      // Resetting and generating a fresh preview clears the notice and shows fresh duplicate results.
      await user.click(screen.getByRole('button', { name: 'Cancel' }))
      await waitFor(() => expect(screen.getByRole('button', { name: /continue/i })).toBeEnabled())
      await user.click(screen.getByRole('button', { name: /continue/i }))
      await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())
      expect(screen.getByTestId('similar-issues')).toBeInTheDocument()
      expect(screen.queryByTestId('duplicates-unchecked-notice')).not.toBeInTheDocument()
    },
  )

  it('locks #bug-repo on ambiguous 502 create failure with attachment, and keeps it enabled on definitive 400 refusal', async () => {
    const user = userEvent.setup()
    const repos = [
      { name: 'tests-repo', url: 'https://github.com/org/tests-repo', ref: 'main' },
      { name: 'product-repo', url: 'https://github.com/org/product-repo', ref: 'main' },
    ]

    // Ambiguous 502 with an attached file: #bug-repo is disabled, unknown-outcome warning and disabled Retry stay intact.
    mockCreateFlow('github', new ApiError(502, 'Bad Gateway', { detail: 'GitHub did not answer.' }))
    await openGitPreviewWithRepos(user, 'github', repos, undefined, makeAttachmentCapabilities())
    fireEvent.change(screen.getByLabelText('Issue attachments'), {
      target: { files: [new File(['evidence'], 'evidence.log')] },
    })

    await user.click(screen.getByRole('button', { name: createButtonNameFor('github') }))

    // The loading spinner is a status too, so wait for the text and not only for the role.
    const warning = await screen.findByText(/may already have been filed.*never resubmit blindly/i)
    expect(warning).toHaveAttribute('role', 'status')
    const lockedRepoPicker = screen.getByRole('combobox', { name: 'Repository' })
    expect(lockedRepoPicker).toHaveAttribute('id', 'bug-repo')
    expect(lockedRepoPicker).toBeDisabled()
    expect(screen.getByRole('button', { name: /retry/i })).toBeDisabled()

    await user.click(lockedRepoPicker)
    expect(screen.getByRole('status')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /retry/i })).toBeDisabled()
    expect(lockedRepoPicker).toHaveTextContent('tests-repo')

    cleanup()
    post.mockClear()

    // Definitive 400 ("was not filed") with an attached file: #bug-repo stays enabled and user can switch repo, edit, and resubmit.
    mockCreateFlow('github', new ApiError(400, 'Bad Request', { detail: 'Repository rejected the request; issue was not filed.' }))
    await openGitPreviewWithRepos(user, 'github', repos, undefined, makeAttachmentCapabilities())
    fireEvent.change(screen.getByLabelText('Issue attachments'), {
      target: { files: [new File(['evidence'], 'evidence.log')] },
    })

    await user.click(screen.getByRole('button', { name: createButtonNameFor('github') }))

    expect(await screen.findByRole('alert')).toHaveTextContent(/was not filed/i)
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    const enabledRepoPicker = screen.getByRole('combobox', { name: 'Repository' })
    expect(enabledRepoPicker).toHaveAttribute('id', 'bug-repo')
    expect(enabledRepoPicker).toBeEnabled()
    expect(screen.getByRole('button', { name: /retry/i })).toBeEnabled()

    await user.click(enabledRepoPicker)
    await user.click(await screen.findByRole('option', { name: 'product-repo' }))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()

    fireEvent.change(screen.getByLabelText('Title'), { target: { value: 'Updated title' } })
    await user.click(screen.getByRole('button', { name: createButtonNameFor('github') }))
    await waitFor(() => expect(screen.getByText(createdSuccessTextFor('github'))).toBeInTheDocument())
    expect(post).toHaveBeenCalledWith(
      createPathFor('github'),
      expect.objectContaining({
        title: 'Updated title',
        github_repo_url: repos[1].url,
        attachments: [{ filename: 'evidence.log', data_b64: btoa('evidence') }],
      }),
    )
  })

  it('resets selected repository when dialog closes or target changes', async () => {
    const user = userEvent.setup()
    const ghRepo = { name: 'gh-app', url: 'https://github.com/org/app-repo', ref: 'main' }
    const glRepo = { name: 'gl-app', url: 'https://gitlab.example.com/group/app-repo', ref: 'main' }

    const renderDialog = (open: boolean, target: 'github' | 'gitlab') => (
      <MemoryRouter>
        <ReportProvider>
          <BugCreationDialog
            open={open}
            onOpenChange={() => {}}
            jobId="job-1"
            testName="test-a"
            target={target}
            availableRepos={target === 'github' ? [ghRepo] : [glRepo]}
            defaultRepoMatched={false}
          />
        </ReportProvider>
      </MemoryRouter>
    )

    const { rerender } = render(renderDialog(true, 'github'))
    await waitFor(() => expect(screen.getByRole('button', { name: /continue/i })).toBeEnabled())
    await user.click(screen.getByRole('button', { name: /continue/i }))
    await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())

    // Explicitly select gh-app, then close and reopen via props — selection must reset to default.
    await user.click(screen.getByRole('combobox', { name: 'Repository' }))
    await user.click(await screen.findByRole('option', { name: 'gh-app' }))
    expect(screen.getByRole('combobox', { name: 'Repository' })).toHaveTextContent('gh-app')

    rerender(renderDialog(false, 'github'))
    rerender(renderDialog(true, 'github'))
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Repository' })).not.toHaveTextContent('gh-app'))

    // Select gh-app again, switch target to gitlab and back — selection must not leak or revive.
    await user.click(screen.getByRole('combobox', { name: 'Repository' }))
    await user.click(await screen.findByRole('option', { name: 'gh-app' }))
    expect(screen.getByRole('combobox', { name: 'Repository' })).toHaveTextContent('gh-app')

    rerender(renderDialog(true, 'gitlab'))
    expect(screen.getByRole('combobox', { name: 'Repository' })).not.toHaveTextContent('gl-app')
    expect(screen.getByRole('combobox', { name: 'Repository' })).not.toHaveTextContent('gh-app')

    rerender(renderDialog(true, 'github'))
    expect(screen.getByRole('combobox', { name: 'Repository' })).not.toHaveTextContent('gh-app')
  })

  function mockTrackedInAppearance(target: 'github' | 'gitlab', issueUrl: string) {
    let reads = 0
    get.mockImplementation(withAccountRow((path) => {
      if (path.startsWith('/api/ai-models')) return catalog
      if (path.endsWith('/issue-prompt')) return { issue_prompt: 'Describe the bug' }
      if (path.endsWith('/tracked-in')) {
        reads += 1
        return reads === 1
          ? { tracked_in: {} }
          : { tracked_in: { 'test-a': [{ id: 19, tracked_in_url: issueUrl, tracked_in_type: target, tracked_in_by: 'alice' }] } }
      }
      return {}
    }))
    return () => reads
  }

  it.each([
    { status: 400, statusText: 'Bad Request', detail: 'Invalid GitLab project.' },
    { status: 403, statusText: 'Forbidden', detail: 'GitLab token lacks api scope.' },
  ])('never adopts a concurrent tracked-in link on definitive GitLab HTTP $status refusal', async ({
    status,
    statusText,
    detail,
  }) => {
    const user = userEvent.setup()
    const repoUrl = 'https://gitlab.example.com/group/tests-repo'
    mockCreateFlow('gitlab', new ApiError(status, statusText, { detail }))
    const trackedReads = mockTrackedInAppearance('gitlab', `${repoUrl}/-/issues/12`)

    await openGitPreviewWithRepos(user, 'gitlab', [{ name: 'tests-repo', url: repoUrl, ref: 'main' }])
    await user.click(screen.getByRole('button', { name: createButtonNameFor('gitlab') }))

    expect(await screen.findByRole('alert')).toHaveTextContent(detail)
    expect(screen.queryByText(createdSuccessTextFor('gitlab'))).not.toBeInTheDocument()
    expect(screen.queryByText(/may already have been filed/i)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /retry/i })).toBeEnabled()
    expect(trackedReads()).toBe(1)
  })

  it.each([
    {
      label: 'does not adopt a newly-inserted tracked-in link from a different project on ambiguous GitLab 502',
      repoUrl: 'https://gitlab.example.com/group/tests-repo',
      newIssueUrl: 'https://gitlab.example.com/group/other-repo/-/issues/19',
      expectAdopted: false,
    },
    {
      label: 'adopts a newly-inserted tracked-in link from the same project on ambiguous GitLab 502',
      repoUrl: 'https://gitlab.example.com/group/tests-repo',
      newIssueUrl: 'https://gitlab.example.com/group/tests-repo/-/issues/20',
      expectAdopted: true,
    },
    {
      label: 'adopts a newly-inserted tracked-in link on ambiguous GitLab 502 when the selected repo URL ends in %2Egit',
      repoUrl: 'https://gitlab.example.com/group/tests-repo%2Egit',
      newIssueUrl: 'https://gitlab.example.com/group/tests-repo/-/issues/21',
      expectAdopted: true,
    },
  ])('$label', async ({ repoUrl, newIssueUrl, expectAdopted }) => {
    const user = userEvent.setup()
    mockCreateFlow('gitlab', new ApiError(502, 'Bad Gateway', { detail: 'GitLab did not answer.' }))
    mockTrackedInAppearance('gitlab', newIssueUrl)

    await openGitPreviewWithRepos(user, 'gitlab', [
      { name: 'tests-repo', url: repoUrl, ref: 'main' },
      { name: 'other-repo', url: 'https://gitlab.example.com/group/other-repo', ref: 'main' },
    ])
    await user.click(screen.getByRole('button', { name: createButtonNameFor('gitlab') }))

    if (expectAdopted) {
      expect(await screen.findByText(createdSuccessTextFor('gitlab'))).toBeInTheDocument()
      expect(screen.getByRole('link', { name: /open gitlab issue/i })).toHaveAttribute('href', newIssueUrl)
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    } else {
      expect(await screen.findByRole('alert')).toHaveTextContent('GitLab did not answer.')
      expect(screen.getByText(/may already have been filed/i)).toHaveAttribute('role', 'status')
      expect(screen.queryByText(createdSuccessTextFor('gitlab'))).not.toBeInTheDocument()
    }
  })

  it.each([
    {
      label: 'encoded slash in GitLab tests_repo_url falls back to GitHub Issue with Default (server / job) and omits github_repo_url',
      target: 'github' as const,
      buttonLabel: 'GitHub Issue',
      payloadKey: 'github_repo_url',
      testsRepoUrl: 'https://gitlab.example/demo-group/sub%2Frepo',
      additionalRepo: { name: 'app-repo', url: 'https://github.com/org/app-repo', ref: 'main' },
      expectedSubmittedUrl: undefined,
    },
    {
      label: 'valid unreserved percent-escape in GitLab tests_repo_url is matched and submitted as gitlab_repo_url',
      target: 'gitlab' as const,
      buttonLabel: 'GitLab Issue',
      payloadKey: 'gitlab_repo_url',
      testsRepoUrl: 'https://gitlab.example/demo-group/demo%2Drepo',
      additionalRepo: { name: 'app-repo', url: 'https://gitlab.example/demo-group/app-repo', ref: 'main' },
      expectedSubmittedUrl: 'https://gitlab.example/demo-group/demo%2Drepo',
    },
    {
      label: 'percent-escaped GitHub tests_repo_url falls back to Default (server / job) and omits github_repo_url',
      target: 'github' as const,
      buttonLabel: 'GitHub Issue',
      payloadKey: 'github_repo_url',
      testsRepoUrl: 'https://github.com/team/my%2Drepo',
      additionalRepo: { name: 'app-repo', url: 'https://github.com/team/app-repo', ref: 'main' },
      expectedSubmittedUrl: undefined,
    },
    {
      label: 'non-default-port GitHub tests_repo_url falls back to Default (server / job) and omits github_repo_url',
      target: 'github' as const,
      buttonLabel: 'GitHub Issue',
      payloadKey: 'github_repo_url',
      testsRepoUrl: 'https://github.com:8443/org/repo',
      additionalRepo: { name: 'app-repo', url: 'https://github.com/org/app-repo', ref: 'main' },
      expectedSubmittedUrl: undefined,
    },
    {
      label: 'empty explicit port in GitLab tests_repo_url falls back to GitHub Issue with Default (server / job) and omits github_repo_url',
      target: 'github' as const,
      buttonLabel: 'GitHub Issue',
      payloadKey: 'github_repo_url',
      testsRepoUrl: 'https://gitlab.example:/demo-group/tests-repo',
      additionalRepo: { name: 'app-repo', url: 'https://github.com/org/app-repo', ref: 'main' },
      expectedSubmittedUrl: undefined,
    },
    {
      label: 'empty explicit port in GitHub tests_repo_url falls back to Default (server / job) and omits github_repo_url',
      target: 'github' as const,
      buttonLabel: 'GitHub Issue',
      payloadKey: 'github_repo_url',
      testsRepoUrl: 'https://github.com:/org/repo',
      additionalRepo: { name: 'app-repo', url: 'https://github.com/org/app-repo', ref: 'main' },
      expectedSubmittedUrl: undefined,
    },
  ])('$label', async ({ target, buttonLabel, payloadKey, testsRepoUrl, additionalRepo, expectedSubmittedUrl }) => {
    const user = userEvent.setup()
    sessionStorage.clear()
    get.mockImplementation(withAccountRow((path) => {
      if (path.startsWith('/api/ai-models')) return catalog
      if (path.endsWith('/issue-prompt')) return { issue_prompt: 'Describe the bug' }
      if (path.endsWith('/comments')) return { comments: [], reviews: {} }
      return {}
    }))

    function SeedJob({ children }: { children: ReactNode }) {
      const dispatch = useReportDispatch()
      useEffect(() => {
        dispatch({ type: 'SET_GITHUB_ISSUES_ENABLED', payload: true })
        dispatch({ type: 'SET_GITLAB_ISSUES_ENABLED', payload: true })
        dispatch({ type: 'SET_GITLAB_URL', payload: 'https://gitlab.example' })
        const result: AnalysisResult = {
          job_id: 'job-1',
          job_name: 'main-job',
          build_number: 1,
          jenkins_url: null,
          status: 'completed',
          summary: '',
          ai_provider: 'openai',
          ai_model: 'gpt-4',
          failures: [],
          child_job_analyses: [],
          request_params: {
            ai_provider: 'openai',
            ai_model: 'gpt-4',
            tests_repo_url: testsRepoUrl,
            additional_repos: [additionalRepo],
          },
        }
        dispatch({
          type: 'SET_RESULT',
          payload: { result, createdAt: '', completedAt: '', analysisStartedAt: '' },
        })
      }, [dispatch])
      return <>{children}</>
    }

    const group: GroupedFailure = {
      id: 'group-id-0',
      signature: 'shared',
      tests: [{
        id: 'id-test-0',
        test_name: 'test-0',
        error: 'boom',
        error_signature: 'shared',
        analysis: { classification: 'CODE ISSUE', pattern: '', affected_tests: [], details: '', artifacts_evidence: '' },
      }],
      count: 1,
    }

    render(
      <MemoryRouter>
        <TooltipProvider delayDuration={0}>
          <ReportProvider>
            <SeedJob>
              <FailureCard group={group} jobId="job-1" index={0} />
            </SeedJob>
          </ReportProvider>
        </TooltipProvider>
      </MemoryRouter>,
    )

    fireEvent.click(screen.getByRole('button', { name: /test-0/i }))
    await user.click(screen.getByRole('button', { name: buttonLabel }))
    await waitFor(() => expect(screen.getByRole('button', { name: /continue/i })).toBeEnabled())

    const promptPicker = screen.getByRole('combobox', { name: 'Repository' })
    if (expectedSubmittedUrl) {
      expect(promptPicker).not.toHaveTextContent('Default (server / job)')
    } else {
      expect(promptPicker).toHaveTextContent('Default (server / job)')
    }

    await user.click(screen.getByRole('button', { name: /continue/i }))
    await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())

    const previewBody = post.mock.calls.find(([path]) => path === previewPathFor(target))?.[1] as Record<string, unknown>
    expect(previewBody).toBeDefined()
    if (expectedSubmittedUrl) {
      expect(previewBody).toEqual(expect.objectContaining({ [payloadKey]: expectedSubmittedUrl }))
    } else {
      expect(previewBody).not.toHaveProperty(payloadKey)
      expect(screen.getByRole('combobox', { name: 'Repository' })).toHaveTextContent('Default (server / job)')
    }

    await user.click(screen.getByRole('button', { name: createButtonNameFor(target) }))
    await waitFor(() => expect(screen.getByText(createdSuccessTextFor(target))).toBeInTheDocument())

    const createBody = post.mock.calls.find(([path]) => path === createPathFor(target))?.[1] as Record<string, unknown>
    expect(createBody).toBeDefined()
    if (expectedSubmittedUrl) {
      expect(createBody).toEqual(expect.objectContaining({ [payloadKey]: expectedSubmittedUrl }))
    } else {
      expect(createBody).not.toHaveProperty(payloadKey)
    }
  })
})

describe('BugCreationDialog loading cancel and close', () => {
  /** A promise the test settles on demand, so nothing lands in the dialog before we ask. */
  function deferred<T>() {
    let resolve!: (value: T) => void
    let reject!: (reason?: unknown) => void
    const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
    return { promise, resolve, reject }
  }

  /** The dialog driven by its parent: "Open dialog" flips `open`, onOpenChange is spied. */
  function renderControlledDialog() {
    const onOpenChange = vi.fn()
    function Harness() {
      const [open, setOpen] = useState(false)
      return (
        <MemoryRouter>
          <ReportProvider>
            <button type="button" onClick={() => setOpen(true)}>Open dialog</button>
            <BugCreationDialog
              open={open}
              onOpenChange={(next) => { onOpenChange(next); setOpen(next) }}
              jobId="job-1"
              testName="test-a"
              target="github"
            />
          </ReportProvider>
        </MemoryRouter>
      )
    }
    render(<Harness />)
    return { onOpenChange }
  }

  const dismissals = {
    'cancel-button': (user: ReturnType<typeof userEvent.setup>) =>
      user.click(screen.getByRole('button', { name: 'Cancel' })),
    'close-button': (user: ReturnType<typeof userEvent.setup>) =>
      user.click(screen.getByRole('button', { name: 'Close' })),
    escape: (user: ReturnType<typeof userEvent.setup>) => user.keyboard('{Escape}'),
  } as const

  /** Defers every preview POST, recording each request's AbortSignal in flight order. */
  function deferPreview() {
    const requests: Array<{ settle: ReturnType<typeof deferred<unknown>>; signal?: AbortSignal }> = []
    post.mockImplementation((path: string, _body: unknown, opts?: { signal?: AbortSignal }) => {
      if (path !== previewPathFor('github')) return Promise.resolve({})
      const settle = deferred()
      requests.push({ settle, signal: opts?.signal })
      return settle.promise
    })
    return requests
  }

  /** Opens the dialog through the parent button and waits for the prompt step. */
  async function openToPrompt(user: ReturnType<typeof userEvent.setup>) {
    await user.click(screen.getByRole('button', { name: 'Open dialog' }))
    await waitFor(() => expect(screen.getByLabelText('Issue Prompt')).toBeInTheDocument())
  }

  it.each(['cancel-button', 'close-button', 'escape'] as const)(
    'dismiss by %s while Generating preview aborts the signal, ignores the stale result, and reopens to the prompt',
    async (dismiss) => {
      const user = userEvent.setup()
      const requests = deferPreview()
      const { onOpenChange } = renderControlledDialog()
      await openToPrompt(user)
      await user.click(screen.getByRole('button', { name: /continue/i }))
      expect(screen.getByText('Generating preview...')).toBeInTheDocument()

      await dismissals[dismiss](user)
      expect(onOpenChange).toHaveBeenCalledWith(false)
      expect(screen.queryByText('Generating preview...')).not.toBeInTheDocument()
      expect(requests[0].signal?.aborted).toBe(true)

      // The stale preview settles after the dismissal: it must not resurrect the dialog.
      await act(async () => {
        requests[0].settle.resolve({ title: 'Stale', body: 'Stale body', similar_issues: [] })
      })
      expect(screen.queryByLabelText('Title')).not.toBeInTheDocument()

      await openToPrompt(user)
    },
  )

  it.each(['cancel-button', 'close-button', 'escape'] as const)(
    'dismiss by %s while Loading issue prompt aborts the signal, ignores the stale prompt, and reopens cleanly',
    async (dismiss) => {
      const user = userEvent.setup()
      const requests: Array<{ settle: ReturnType<typeof deferred<{ issue_prompt?: string }>>; signal?: AbortSignal }> = []
      get.mockImplementation(async (path: string, opts?: { signal?: AbortSignal }) => {
        if (path === '/api/user/tokens') return mockUserTokens()
        if (path === '/api/default-server-settings') return aiDefaults
        if (path.startsWith('/api/ai-models')) return catalog
        if (path.endsWith('/issue-prompt')) {
          const settle = deferred<{ issue_prompt?: string }>()
          requests.push({ settle, signal: opts?.signal })
          return settle.promise
        }
        return {}
      })
      const { onOpenChange } = renderControlledDialog()
      await user.click(screen.getByRole('button', { name: 'Open dialog' }))
      expect(await screen.findByText('Loading issue prompt...')).toBeInTheDocument()

      await dismissals[dismiss](user)
      expect(onOpenChange).toHaveBeenCalledWith(false)
      expect(screen.queryByText('Loading issue prompt...')).not.toBeInTheDocument()
      expect(requests[0].signal?.aborted).toBe(true)

      // The stale prompt lands after the dismissal: it must never mount the prompt step.
      await act(async () => {
        requests[0].settle.resolve({ issue_prompt: 'Stale prompt' })
      })
      expect(screen.queryByLabelText('Issue Prompt')).not.toBeInTheDocument()

      await user.click(screen.getByRole('button', { name: 'Open dialog' }))
      await waitFor(() => expect(requests).toHaveLength(2))
      await act(async () => {
        requests[1].settle.resolve({ issue_prompt: 'Fresh prompt' })
      })
      expect(await screen.findByLabelText('Issue Prompt')).toHaveValue('Fresh prompt')
    },
  )

  it.each(['resolve', 'reject'] as const)(
    'ignores a late %s from cancelled preview #1 while preview #2 renders cleanly',
    async (settlement) => {
      const user = userEvent.setup()
      const requests = deferPreview()
      renderControlledDialog()

      // Preview #1 is cancelled, the dialog reopens immediately, preview #2 starts.
      await openToPrompt(user)
      await user.click(screen.getByRole('button', { name: /continue/i }))
      expect(screen.getByText('Generating preview...')).toBeInTheDocument()
      await user.click(screen.getByRole('button', { name: 'Cancel' }))
      expect(requests[0].signal?.aborted).toBe(true)

      await openToPrompt(user)
      await user.click(screen.getByRole('button', { name: /continue/i }))
      expect(requests).toHaveLength(2)
      await act(async () => {
        requests[1].settle.resolve({ title: 'Preview two', body: 'Body two', similar_issues: [] })
      })
      expect(screen.getByLabelText('Title')).toHaveValue('Preview two')

      // Stale preview #1 settles late: preview #2 must stay untouched.
      await act(async () => {
        if (settlement === 'resolve') {
          requests[0].settle.resolve({ title: 'Preview one', body: 'Body one', similar_issues: [] })
        } else {
          requests[0].settle.reject(new ApiError(500, 'Server Error', { detail: 'stale preview failed' }))
        }
      })
      expect(screen.getByLabelText('Title')).toHaveValue('Preview two')
      expect(screen.getByLabelText('Body')).toHaveValue('Body two')
    },
  )

  it('offers no way out while Creating github issue is in flight', async () => {
    const user = userEvent.setup()
    post.mockImplementation(async (path: string) => {
      if (path === previewPathFor('github')) return { title: 'Issue title', body: 'Issue body', similar_issues: [] }
      // The create POST never settles inside this test: the dialog stays in flight.
      if (path === createPathFor('github')) return deferred().promise
      return {}
    })
    const { onOpenChange } = renderControlledDialog()
    await openToPrompt(user)
    await user.click(screen.getByRole('button', { name: /continue/i }))
    await waitFor(() => expect(screen.getByLabelText('Title')).toBeInTheDocument())
    await user.click(screen.getByRole('button', { name: /create github issue/i }))

    expect(await screen.findByText('Creating github issue...')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Close' })).not.toBeInTheDocument()

    await user.keyboard('{Escape}')
    expect(onOpenChange).not.toHaveBeenCalled()
    expect(screen.getByText('Creating github issue...')).toBeInTheDocument()
  })
})
