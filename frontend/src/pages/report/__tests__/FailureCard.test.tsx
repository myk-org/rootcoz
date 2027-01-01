import { useEffect, type ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { TooltipProvider } from '@/components/ui/tooltip'
import { ReportProvider } from '../ReportContext'
import { useReportDispatch, useReportState } from '../reportState'
import { FailureCard, CodeFixLiteralBlock } from '../FailureCard'
import type { AnalysisResult, FailureAnalysis, GroupedFailure, PeerDebate, TokenUsageSummary } from '@/types'

const auth = { role: 'reviewer', isOperator: false, isAdmin: false, username: 'tester' }
vi.mock('@/lib/auth', () => ({ useAuth: () => auth }))

const bugCreationDialogSpy = vi.fn()
vi.mock('../BugCreationDialog', () => ({
  BugCreationDialog: (props: { open: boolean; target: string; availableRepos?: Array<{ name: string; url: string; ref?: string }> }) => {
    bugCreationDialogSpy(props)
    return props.open ? <div data-testid="bug-creation-dialog" data-target={props.target} /> : null
  },
}))

const usage: TokenUsageSummary = {
  total_input_tokens: 1500,
  total_output_tokens: 200,
  total_cache_read_tokens: 100,
  total_cache_write_tokens: 50,
  total_tokens: 1700,
  total_cost_usd: 0.005,
  total_duration_ms: 300,
  total_calls: 1,
  calls: [{ provider: 'openai', model: 'gpt-4', call_type: 'primary', input_tokens: 1500, output_tokens: 200, cache_read_tokens: 100, cache_write_tokens: 50, total_tokens: 1700, cost_usd: 0.005, duration_ms: 300 }],
}

type FailureWithUsage = FailureAnalysis & { token_usage?: TokenUsageSummary | null }

const realAnalysis = { classification: 'CODE ISSUE', pattern: '', affected_tests: [], details: '', artifacts_evidence: '' }
const unclassifiedAnalysis = { classification: '', pattern: '', affected_tests: [], details: '', artifacts_evidence: '' }
const legacyAnalysis = { pattern: '', affected_tests: [], details: 'legacy narration', artifacts_evidence: '' }

function member(name: string, analysis: FailureAnalysis['analysis'], analysisError?: string): FailureWithUsage {
  return {
    id: `id-${name}`, test_name: name, error: 'boom', error_signature: 'shared',
    analysis, ...(analysisError ? { analysis_error: analysisError } : {}),
  }
}

function showGroup(tests: FailureWithUsage[]) {
  const group: GroupedFailure = { id: 'group-id-0', signature: 'shared', tests, count: tests.length }
  render(
    <MemoryRouter>
      <TooltipProvider delayDuration={0}>
        <ReportProvider>
          <FailureCard group={group} jobId="job-1" index={0} />
        </ReportProvider>
      </TooltipProvider>
    </MemoryRouter>,
  )
  fireEvent.click(screen.getByRole('button', { name: /test-0/i }))
}

function showCard(count: number, tokenUsage?: TokenUsageSummary | null, peerDebate?: PeerDebate, analysisError = '') {
  showGroup(Array.from({ length: count }, (_, i) => ({
    id: `id-${i}`, test_name: `test-${i}`, error: 'boom', error_signature: 'shared',
    // A row with a reason has no classification: that is what makes it incomplete.
    analysis: { classification: analysisError ? '' : 'CODE ISSUE', pattern: '', affected_tests: [], details: '', artifacts_evidence: '' },
    token_usage: tokenUsage,
    peer_debate: peerDebate,
    ...(analysisError ? { analysis_error: analysisError } : {}),
  })))
}

describe('FailureCard primary usage', () => {
  beforeEach(() => { sessionStorage.clear(); auth.role = 'reviewer' })
  it('shows attributed tokens and cost for a single failure', async () => {
    showCard(1, usage)
    expect(screen.getByText('Primary AI usage')).toBeTruthy()
    expect(screen.getByText(/1.5K in \/ 200 out/)).toBeTruthy()
    expect(screen.getByText(/\$0.0050/)).toBeTruthy()
    await userEvent.hover(screen.getByText(/1.5K in \/ 200 out/))
    expect((await screen.findAllByText(/Cache read: 100/)).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/Cache write: 50/).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/Total tokens: 1,700/).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/primary · openai\/gpt-4/).length).toBeGreaterThan(0)
  })

  it('labels usage shared by failures with the same signature', () => {
    showCard(2, usage)
    expect(screen.getByText('Shared group usage')).toBeTruthy()
    expect(screen.getByText(/Job total includes other AI calls/)).toBeTruthy()
    expect(screen.getAllByText(/1.5K in \/ 200 out/)).toHaveLength(1)
  })

  it.each([null, undefined])('does not invent usage for old jobs without attribution (%s)', (missing) => {
    showCard(1, missing)
    expect(screen.queryByText(/usage/i)).toBeNull()
    expect(screen.queryByText(/\$0.00/)).toBeNull()
  })

  it('shows the group primary usage in the first orchestrator round', () => {
    showCard(1, usage, {
      consensus_reached: true, rounds_used: 1, max_rounds: 1, ai_configs: [],
      rounds: [{ round: 1, role: 'orchestrator', ai_provider: 'openai', ai_model: 'gpt-4', classification: 'CODE ISSUE', pattern: '', details: 'initial assessment', agrees_with_orchestrator: true, token_usage: null }],
    })
    fireEvent.click(screen.getByRole('button', { name: /peer analysis/i }))
    expect(screen.getByText('Primary (shared)')).toBeInTheDocument()
    expect(screen.getAllByText(/1.5K in \/ 200 out/)).toHaveLength(2)
    expect(screen.queryByText('Usage unavailable')).not.toBeInTheDocument()
  })

  it('shows a $0.00 floor, marked as a lower bound, when cost is unpriced', () => {
    showCard(1, { ...usage, total_cost_usd: null, cost_partial: true })
    expect(screen.queryByText(/Unavailable/)).toBeNull()
    expect(screen.getAllByText(/\$0.00/).length).toBeGreaterThan(0)
  })
})

describe('FailureCard incomplete analysis', () => {
  beforeEach(() => { sessionStorage.clear(); auth.role = 'reviewer' })

  // The backend stores the reason on the row; without it the card showed only
  // "check server logs" — and a classified representative must not mask a
  // member whose own analysis is missing or has no classification field at all.
  it.each([
    {
      name: 'renders the reason the analysis is missing',
      members: () => [member('test-0', unclassifiedAnalysis, 'AI analysis incomplete: response has no usable classification')],
    },
    {
      name: 'renders the reason of a grouped member that is still unclassified',
      members: () => [member('test-0', realAnalysis), member('test-1', unclassifiedAnalysis, 'AI analysis incomplete: no usable classification')],
    },
    {
      name: 'renders the reason of a legacy member whose analysis has no classification',
      members: () => [member('test-0', realAnalysis), member('test-1', legacyAnalysis, 'AI analysis incomplete: no usable classification')],
    },
  ])('$name', ({ members }) => {
    showGroup(members())
    expect(screen.getByTestId('analysis-incomplete-reason')).toHaveTextContent(
      'no usable classification',
    )
  })

  it('renders nothing when the row has a real analysis', () => {
    showCard(1)
    expect(screen.queryByTestId('analysis-incomplete-reason')).toBeNull()
  })
})

describe('FailureCard review controls', () => {
  beforeEach(() => { sessionStorage.clear(); auth.role = 'reviewer' })

  it('hides every review control from viewers', () => {
    auth.role = 'viewer'
    showCard(3)
    // Header bulk control and the expanded "Review All" button both stay hidden.
    expect(screen.queryByRole('button', { name: /Review All|Review \d+\/3/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /reviewed/i })).toBeNull()
  })

  it('shows the bulk review control to reviewers', () => {
    showCard(3)
    expect(screen.getByRole('button', { name: /Review All \(0\/3\)/ })).toBeInTheDocument()
  })
})

describe('FailureCard duplicate matches', () => {
  beforeEach(() => { sessionStorage.clear(); auth.role = 'reviewer' })

  function showBugReport(extra: Record<string, unknown>) {
    showGroup([{
      id: 'id-0', test_name: 'test-0', error: 'boom', error_signature: 'shared',
      analysis: {
        classification: 'PRODUCT BUG', pattern: '', affected_tests: [], details: '', artifacts_evidence: '',
        product_bug_report: {
          title: 'Login fails', severity: 'high', component: 'auth', description: 'broken',
          evidence: '', jira_search_keywords: [], jira_matches: [], github_matches: [],
          ...extra,
        },
      },
    }])
  }

  it('renders GitHub duplicate matches beside the Jira matches', () => {
    // Same transport, different question: two headings, two destinations.
    showBugReport({
      jira_matches: [
        { key: 'PROJ-1', summary: 'Login fails', status: 'Open', priority: 'High', url: 'https://jira.example.com/browse/PROJ-1', score: 0.9 },
      ],
      github_matches: [
        { number: 42, key: '', title: 'Login 500', url: 'https://github.com/org/repo/issues/42', status: 'open' },
      ],
    })

    expect(screen.getByText('Matching Jira Issues')).toBeInTheDocument()
    expect(screen.getByText('Matching GitHub Issues')).toBeInTheDocument()
    expect(screen.getByText('PROJ-1: Login fails').closest('a')).toHaveAttribute(
      'href', 'https://jira.example.com/browse/PROJ-1',
    )
    expect(screen.getByText('#42: Login 500').closest('a')).toHaveAttribute(
      'href', 'https://github.com/org/repo/issues/42',
    )
    expect(screen.getByText('open')).toBeInTheDocument()
  })

  it('renders no heading when there are no duplicates in either tracker', () => {
    // A result written before #501 carries no github_matches at all.
    showBugReport({ jira_matches: [], github_matches: undefined })
    expect(screen.queryByText('Matching Jira Issues')).toBeNull()
    expect(screen.queryByText('Matching GitHub Issues')).toBeNull()
  })
})

// Folded here from CodeFixLiteralBlock.test.tsx — the block is exported by
// FailureCard, and only this clipboard wiring was not already unit-tested in
// format.test.ts (unescapeCodeContent).
describe('CodeFixLiteralBlock', () => {
  it('copies unescaped suggested code via the copy button', async () => {
    Object.assign(navigator, {
      clipboard: { writeText: vi.fn().mockResolvedValue(undefined) },
    })
    render(
      <TooltipProvider>
        <CodeFixLiteralBlock title="Suggested Code" className="text-green" content={'def fix():\\n    return 1'} />
      </TooltipProvider>,
    )
    fireEvent.click(screen.getByRole('button', { name: /Copy Suggested Code to clipboard/i }))
    await waitFor(() => {
      expect(navigator.clipboard.writeText).toHaveBeenCalledWith('def fix():\n    return 1')
    })
  })
})

describe('FailureCard issue buttons and GitLab routing', () => {
  interface SeedOptions {
    githubIssuesEnabled?: boolean
    gitlabIssuesEnabled?: boolean
    llmAssistedFixEnabled?: boolean
    gitlabUrl?: string
    jiraIssuesEnabled?: boolean
    requestParams?: Partial<NonNullable<AnalysisResult['request_params']>>
  }

  function SeedReportState({ opts, children }: { opts: SeedOptions; children: ReactNode }) {
    const dispatch = useReportDispatch()
    useEffect(() => {
      dispatch({ type: 'SET_GITHUB_ISSUES_ENABLED', payload: opts.githubIssuesEnabled ?? false })
      dispatch({ type: 'SET_GITLAB_ISSUES_ENABLED', payload: opts.gitlabIssuesEnabled ?? false })
      dispatch({ type: 'SET_LLM_ASSISTED_FIX_ENABLED', payload: opts.llmAssistedFixEnabled ?? false })
      dispatch({ type: 'SET_GITLAB_URL', payload: opts.gitlabUrl ?? '' })
      dispatch({ type: 'SET_JIRA_ISSUES_ENABLED', payload: opts.jiraIssuesEnabled ?? false })
      if (opts.requestParams) {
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
            ...opts.requestParams,
          },
        }
        dispatch({
          type: 'SET_RESULT',
          payload: { result, createdAt: '', completedAt: '', analysisStartedAt: '' },
        })
      }
    }, [dispatch, opts])
    return <>{children}</>
  }

  function ChatDrawerStateProbe() {
    const { chatDrawerOpen, chatDrawerSeed } = useReportState()
    return (
      <div
        data-testid="chat-drawer-state"
        data-open={String(chatDrawerOpen)}
        data-pr-mode={String(chatDrawerSeed?.prMode ?? false)}
        data-seed-key={chatDrawerSeed?.key ?? ''}
      >
        {chatDrawerSeed?.message ?? ''}
      </div>
    )
  }

  function renderCardWithState(
    opts: SeedOptions,
    cardProps?: { childJobName?: string; childBuildNumber?: number },
  ) {
    const group: GroupedFailure = {
      id: 'group-id-0',
      signature: 'shared',
      tests: [member('test-0', realAnalysis)],
      count: 1,
    }
    render(
      <MemoryRouter>
        <TooltipProvider delayDuration={0}>
          <ReportProvider>
            <SeedReportState opts={opts}>
              <FailureCard
                group={group}
                jobId="job-1"
                index={0}
                childJobName={cardProps?.childJobName}
                childBuildNumber={cardProps?.childBuildNumber}
              />
              <ChatDrawerStateProbe />
            </SeedReportState>
          </ReportProvider>
        </TooltipProvider>
      </MemoryRouter>,
    )
    fireEvent.click(screen.getByRole('button', { name: /test-0/i }))
  }

  beforeEach(() => {
    sessionStorage.clear()
    auth.role = 'reviewer'
    auth.isOperator = false
    bugCreationDialogSpy.mockClear()
  })

  it.each([
    {
      label: 'GitLab-only configured instance hides GitHub Issue and shows GitLab Issue',
      opts: {
        gitlabUrl: 'https://gitlab.example.com',
        gitlabIssuesEnabled: true,
        requestParams: { tests_repo_url: 'https://gitlab.example.com/group/tests-repo' },
      },
      expectGitHub: false,
      expectGitLab: true,
    },
    {
      label: 'GitLab-only gitlab.com fallback hides GitHub Issue and shows GitLab Issue',
      opts: {
        gitlabUrl: '',
        gitlabIssuesEnabled: false,
        requestParams: { tests_repo_url: 'https://gitlab.com/group/tests-repo' },
      },
      expectGitHub: false,
      expectGitLab: true,
    },
    {
      label: 'mixed GitHub and GitLab repos render both GitHub Issue and GitLab Issue',
      opts: {
        githubIssuesEnabled: true,
        gitlabIssuesEnabled: true,
        gitlabUrl: 'https://gitlab.example.com',
        requestParams: {
          tests_repo_url: 'https://github.com/org/tests-repo',
          additional_repos: [{ name: 'app-repo', url: 'https://gitlab.example.com/group/app-repo', ref: 'main' }],
        },
      },
      expectGitHub: true,
      expectGitLab: true,
    },
    {
      label: 'GitHub-only repo without GitLab issue_repo_url hides GitLab Issue even when gitlabIssuesEnabled and gitlabUrl are set',
      opts: {
        githubIssuesEnabled: true,
        gitlabIssuesEnabled: true,
        gitlabUrl: 'https://gitlab.example.com',
        requestParams: { tests_repo_url: 'https://github.com/org/tests-repo' },
      },
      expectGitHub: true,
      expectGitLab: false,
    },
    {
      label: 'GitHub-only repo with GitLab issue_repo_url shows both GitHub Issue and GitLab Issue',
      opts: {
        githubIssuesEnabled: true,
        gitlabIssuesEnabled: true,
        gitlabUrl: 'https://gitlab.example.com',
        requestParams: {
          tests_repo_url: 'https://github.com/org/tests-repo',
          issue_repo_url: 'https://gitlab.example.com/group/issues-repo',
        },
      },
      expectGitHub: true,
      expectGitLab: true,
    },
    {
      label: 'GitHub-only repo omits GitLab Issue when GitLab issues are disabled',
      opts: {
        githubIssuesEnabled: true,
        gitlabIssuesEnabled: false,
        gitlabUrl: 'https://gitlab.example.com',
        requestParams: { tests_repo_url: 'https://github.com/org/tests-repo' },
      },
      expectGitHub: true,
      expectGitLab: false,
    },
    {
      label: 'no repos omits GitLab Issue when gitlabUrl is empty',
      opts: {
        githubIssuesEnabled: false,
        gitlabIssuesEnabled: true,
        gitlabUrl: '',
      },
      expectGitHub: true,
      expectGitLab: false,
    },
  ])('$label', ({ opts, expectGitHub, expectGitLab }) => {
    renderCardWithState(opts)

    const ghBtn = screen.queryByRole('button', { name: 'GitHub Issue' })
    const glBtn = screen.queryByRole('button', { name: 'GitLab Issue' })
    if (expectGitHub) expect(ghBtn).toBeInTheDocument()
    else expect(ghBtn).toBeNull()
    if (expectGitLab) expect(glBtn).toBeInTheDocument()
    else expect(glBtn).toBeNull()
  })

  it.each([
    {
      label: 'unset gitlabUrl explains GitLab URL is not configured',
      gitlabUrl: '',
      repoUrl: 'https://gitlab.com/group/tests-repo',
      expectedTooltip: /GitLab URL.*not configured/i,
    },
    {
      label: 'configured gitlabUrl with disabled feature explains GitLab issues are disabled',
      gitlabUrl: 'https://gitlab.example.com',
      repoUrl: 'https://gitlab.example.com/group/tests-repo',
      expectedTooltip: /GitLab issues are disabled/i,
    },
  ])('disables GitLab Issue with a specific tooltip when $label', async ({ gitlabUrl, repoUrl, expectedTooltip }) => {
    const user = userEvent.setup()
    renderCardWithState({
      gitlabIssuesEnabled: false,
      gitlabUrl,
      requestParams: { tests_repo_url: repoUrl },
    })

    const btn = screen.getByRole('button', { name: 'GitLab Issue' })
    expect(btn).toBeDisabled()
    await user.hover(btn.parentElement!)
    expect((await screen.findAllByText(expectedTooltip)).length).toBeGreaterThan(0)
  })

  it('opens BugCreationDialog with target="gitlab" and GitLab repos on click', async () => {
    const user = userEvent.setup()
    const repoUrl = 'https://gitlab.example.com/group/tests-repo'
    renderCardWithState({
      gitlabIssuesEnabled: true,
      gitlabUrl: 'https://gitlab.example.com',
      requestParams: { tests_repo_url: repoUrl },
    })

    const btn = screen.getByRole('button', { name: 'GitLab Issue' })
    expect(btn).toBeEnabled()
    await user.click(btn)

    expect(screen.getByTestId('bug-creation-dialog')).toHaveAttribute('data-target', 'gitlab')
    expect(bugCreationDialogSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        open: true,
        target: 'gitlab',
        availableRepos: [expect.objectContaining({ url: repoUrl })],
      }),
    )
  })

  it('passes filtered availableRepos to BugCreationDialog for each target in mixed-repo jobs', async () => {
    const user = userEvent.setup()
    const ghUrl = 'https://github.com/org/tests-repo'
    const glUrl = 'https://gitlab.example.com/group/product-repo'
    renderCardWithState({
      githubIssuesEnabled: true,
      gitlabIssuesEnabled: true,
      gitlabUrl: 'https://gitlab.example.com',
      requestParams: {
        tests_repo_url: ghUrl,
        additional_repos: [{ name: 'product-repo', url: glUrl, ref: 'main' }],
      },
    })

    await user.click(screen.getByRole('button', { name: 'GitHub Issue' }))
    expect(bugCreationDialogSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        open: true,
        target: 'github',
        availableRepos: [expect.objectContaining({ url: ghUrl })],
      }),
    )

    await user.click(screen.getByRole('button', { name: 'GitLab Issue' }))
    expect(bugCreationDialogSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        open: true,
        target: 'gitlab',
        availableRepos: [expect.objectContaining({ url: glUrl })],
      }),
    )
  })

  it.each([
    { label: 'shown when only gitlabIssuesEnabled is true', opts: { githubIssuesEnabled: false, gitlabIssuesEnabled: true, jiraIssuesEnabled: false }, expected: true },
    { label: 'hidden when all issue trackers are disabled', opts: { githubIssuesEnabled: false, gitlabIssuesEnabled: false, jiraIssuesEnabled: false }, expected: false },
  ])('Include links checkbox is $label', ({ opts, expected }) => {
    renderCardWithState(opts)
    const checkbox = screen.queryByRole('checkbox', { name: /include links/i })
    if (expected) expect(checkbox).toBeInTheDocument()
    else expect(checkbox).toBeNull()
  })

  it.each([
    {
      label: 'hidden when llmAssistedFixEnabled is false',
      role: 'reviewer',
      opts: {
        llmAssistedFixEnabled: false,
        gitlabUrl: 'https://gitlab.example.com',
        requestParams: { tests_repo_url: 'https://github.com/org/tests-repo' },
      },
      expectApplyFix: false,
    },
    {
      label: 'hidden for viewer role even when llmAssistedFixEnabled is true',
      role: 'viewer',
      opts: {
        llmAssistedFixEnabled: true,
        gitlabUrl: 'https://gitlab.example.com',
        requestParams: { tests_repo_url: 'https://github.com/org/tests-repo' },
      },
      expectApplyFix: false,
    },
    {
      label: 'shown for reviewer when llmAssistedFixEnabled is true (even without gitlabUrl)',
      role: 'reviewer',
      opts: {
        llmAssistedFixEnabled: true,
        gitlabUrl: '',
        requestParams: { tests_repo_url: 'https://github.com/org/tests-repo' },
      },
      expectApplyFix: true,
    },
    {
      label: 'shown for operator when llmAssistedFixEnabled is true',
      role: 'operator',
      opts: {
        llmAssistedFixEnabled: true,
        gitlabUrl: 'https://gitlab.example.com',
        requestParams: { tests_repo_url: 'https://gitlab.example.com/group/tests-repo' },
      },
      expectApplyFix: true,
    },
  ])('LLM-Assisted Fix button visibility: $label', ({ role, opts, expectApplyFix }) => {
    auth.role = role
    renderCardWithState(opts)

    const applyFix = screen.queryByRole('button', { name: 'LLM-Assisted Fix' })
    if (expectApplyFix) expect(applyFix).toBeInTheDocument()
    else expect(applyFix).toBeNull()
    expect(screen.queryByRole('button', { name: 'Apply Fix' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'GitHub PR' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'GitLab MR' })).toBeNull()
  })

  it('passes issue_repo_url first to BugCreationDialog using analysis_repos', async () => {
    const user = userEvent.setup()
    renderCardWithState({
      githubIssuesEnabled: true,
      requestParams: {
        tests_repo_url: 'https://github.com/org/tests-repo',
        issue_repo_url: 'https://github.com/org/issues-repo',
        analysis_repos: [{ name: 'app', url: 'https://github.com/org/app-repo', ref: 'main' }],
      },
    })

    await user.click(screen.getByRole('button', { name: 'GitHub Issue' }))
    expect(bugCreationDialogSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        target: 'github',
        availableRepos: [
          expect.objectContaining({ url: 'https://github.com/org/issues-repo' }),
          expect.objectContaining({ url: 'https://github.com/org/tests-repo' }),
          expect.objectContaining({ url: 'https://github.com/org/app-repo' }),
        ],
      }),
    )
  })

  it('dispatches OPEN_CHAT_DRAWER with prMode seed, fix_target_repos rule, and unique key on each LLM-Assisted Fix click', async () => {
    const user = userEvent.setup()
    renderCardWithState(
      { llmAssistedFixEnabled: true },
      { childJobName: 'child-suite', childBuildNumber: 42 },
    )

    const probe = screen.getByTestId('chat-drawer-state')
    expect(probe).toHaveAttribute('data-open', 'false')

    await user.click(screen.getByRole('button', { name: 'LLM-Assisted Fix' }))
    expect(probe).toHaveAttribute('data-open', 'true')
    expect(probe).toHaveAttribute('data-pr-mode', 'true')
    const firstKey = probe.getAttribute('data-seed-key')
    expect(firstKey).toBeTruthy()
    expect(probe.textContent).toContain('test-0')
    expect(probe.textContent).toContain('child-suite #42')
    expect(probe.textContent).toContain('boom')
    expect(probe.textContent).toContain('CODE ISSUE')
    expect(probe.textContent).toContain('base-pr-prompt.md')
    expect(probe.textContent).toContain('.rootcoz/ROOTCOZ_PR_PROMPT.md')
    expect(probe.textContent).toMatch(/ONLY be opened against repositories in `fix_target_repos`/i)
    expect(probe.textContent).toMatch(/propose what to open and where/i)

    await user.click(screen.getByRole('button', { name: 'LLM-Assisted Fix' }))
    expect(probe.getAttribute('data-seed-key')).not.toBe(firstKey)
  })

  it('renders Actions row controls in exact order: Re-analyze -> GitHub Issue -> GitLab Issue -> Jira Ticket -> LLM-Assisted Fix -> Include links', () => {
    auth.role = 'operator'
    auth.isOperator = true
    renderCardWithState({
      githubIssuesEnabled: true,
      gitlabIssuesEnabled: true,
      llmAssistedFixEnabled: true,
      jiraIssuesEnabled: true,
      gitlabUrl: 'https://gitlab.example.com',
      requestParams: {
        tests_repo_url: 'https://github.com/org/tests-repo',
        analysis_repos: [{ name: 'gl', url: 'https://gitlab.example.com/group/app', ref: 'main' }],
      },
    })

    const orderedControls = [
      screen.getByRole('button', { name: 'Re-analyze' }),
      screen.getByRole('button', { name: 'GitHub Issue' }),
      screen.getByRole('button', { name: 'GitLab Issue' }),
      screen.getByRole('button', { name: 'Jira Ticket' }),
      screen.getByRole('button', { name: 'LLM-Assisted Fix' }),
      screen.getByRole('checkbox', { name: /include links/i }),
    ]
    for (let i = 0; i < orderedControls.length - 1; i++) {
      expect(orderedControls[i].compareDocumentPosition(orderedControls[i + 1]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    }
  })
})
