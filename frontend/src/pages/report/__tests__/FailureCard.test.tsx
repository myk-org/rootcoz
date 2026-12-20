import { useEffect } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { TooltipProvider } from '@/components/ui/tooltip'
import { ReportProvider } from '../ReportContext'
import { useReportDispatch } from '../reportState'
import { FailureCard, CodeFixLiteralBlock } from '../FailureCard'
import { api, type JobCustomActionsResponse } from '@/lib/api'
import type { FailureAnalysis, GroupedFailure, PeerDebate, TokenUsageSummary } from '@/types'

const auth = { role: 'reviewer', isOperator: false, isAdmin: false, username: 'tester' }
vi.mock('@/lib/auth', () => ({ useAuth: () => auth }))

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

describe('FailureCard grouped custom actions (#821)', () => {
  beforeEach(() => {
    sessionStorage.clear()
    auth.role = 'reviewer'
  })

  it('aggregates actions and deduplicated links across non-representative members and targets the matching test_name', async () => {
    const execSpy = vi.spyOn(api, 'executeJobCustomAction').mockResolvedValueOnce({
      ok: true,
      action_id: 'member-only',
      message: 'ok',
      links: [],
    })
    const getSpy = vi.spyOn(api, 'getJobCustomActions').mockResolvedValueOnce({
      job_id: 'job-1',
      job_actions: [],
      failure_actions: {},
      links: { job: [], failures: {} },
    })

    const sharedLink = {
      id: 7,
      action_id: 'member-only',
      action_label: 'Member Action',
      label: 'Shared Ticket',
      url: 'https://tracker.example.com/7',
      created_by: 'alice',
      created_at: '2026-01-01T00:00:00Z',
    }
    const memberOnlyLink = {
      id: 8,
      action_id: 'member-only',
      action_label: 'Member Action',
      label: 'Member Ticket',
      url: 'https://tracker.example.com/8',
      created_by: 'bob',
      created_at: '2026-01-01T00:00:00Z',
    }
    const payload: JobCustomActionsResponse = {
      job_id: 'job-1',
      job_actions: [],
      failure_actions: {
        'test-1': [
          {
            id: 'member-only',
            label: 'Run Member Action',
            description: '',
            scope: 'failure',
            min_role: 'reviewer',
            confirm: '',
            inputs: [],
            url: 'https://hooks.example.com/member',
            timeout: 15,
            forward_caller_tokens: [],
          },
        ],
      },
      links: {
        job: [],
        failures: {
          'test-0': [sharedLink],
          'test-1': [sharedLink, memberOnlyLink],
        },
      },
    }

    function Seeder() {
      const dispatch = useReportDispatch()
      useEffect(() => {
        dispatch({ type: 'SET_CUSTOM_ACTIONS', payload })
      }, [dispatch])
      return null
    }

    const group: GroupedFailure = {
      id: 'group-id-0',
      signature: 'shared',
      tests: [member('test-0', realAnalysis), member('test-1', realAnalysis)],
      count: 2,
    }

    try {
      render(
        <MemoryRouter>
          <TooltipProvider delayDuration={0}>
            <ReportProvider>
              <Seeder />
              <FailureCard group={group} jobId="job-1" index={0} />
            </ReportProvider>
          </TooltipProvider>
        </MemoryRouter>,
      )

      fireEvent.click(screen.getByRole('button', { name: /test-0/i }))

      // Deduplicated links across both members are rendered
      expect(await screen.findAllByRole('link', { name: /Shared Ticket/i })).toHaveLength(1)
      expect(screen.getByRole('link', { name: /Member Ticket/i })).toBeInTheDocument()

      // Clicking the action matched only on test-1 sends test-1 (not rep test-0)
      await userEvent.click(screen.getByRole('button', { name: 'Run Member Action' }))
      const buttons = screen.getAllByRole('button', { name: 'Run Member Action' })
      await userEvent.click(buttons[buttons.length - 1])

      await waitFor(() =>
        expect(execSpy).toHaveBeenCalledWith('job-1', 'member-only', {
          inputs: {},
          test_name: 'test-1',
          child_job_name: '',
          child_build_number: 0,
        }),
      )
    } finally {
      execSpy.mockRestore()
      getSpy.mockRestore()
    }
  })
})
