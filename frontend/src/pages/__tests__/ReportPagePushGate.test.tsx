import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { ReportPage } from '@/pages/ReportPage'
import { api } from '@/lib/api'
import type { ChildJobAnalysis, ExporterInfo, FailureAnalysis, ResultResponse } from '@/types'

const { sseHandlers } = vi.hoisted(() => ({
  sseHandlers: {} as Record<string, () => void | Promise<void>>,
}))

vi.mock('@/lib/api', () => ({ api: { get: vi.fn(), post: vi.fn() } }))
vi.mock('@/lib/useSSE', () => ({
  useSSE: (_topic: string | null, events: Record<string, () => void | Promise<void>>) => {
    Object.assign(sseHandlers, events)
  },
}))
vi.mock('@/lib/auth', () => ({
  useAuth: () => ({ role: 'operator', isOperator: true, isViewer: false }),
}))

function makeFailure(id: string, testName: string): FailureAnalysis {
  return {
    id,
    test_name: testName,
    error: `error-${testName}`,
    analysis: { classification: 'PRODUCT BUG', pattern: '', affected_tests: [testName], details: '', artifacts_evidence: '' },
    error_signature: `sig-${testName}`,
  }
}

const CHILD_JOB: ChildJobAnalysis = {
  id: 'child-1',
  job_name: 'child-job',
  build_number: 7,
  jenkins_url: null,
  summary: null,
  failures: [makeFailure('f-child', 'child-test-a')],
  failed_children: [],
  note: null,
}

interface ReportOptions {
  jobName?: string
  failures?: FailureAnalysis[]
  childJobAnalyses?: ChildJobAnalysis[]
  exporters?: ExporterInfo[]
  reportportal?: boolean
  datadog?: boolean
}

function makeResponse(allowUnreviewedPush: boolean, opts: ReportOptions = {}): ResultResponse {
  const {
    jobName = 'gate-job',
    failures = [makeFailure('f-a', 'test-a')],
    childJobAnalyses = [],
    exporters = [{ name: 'datadog', display_name: 'Datadog', enabled: true, allow_unreviewed_push: allowUnreviewedPush }],
    reportportal = false,
    datadog = true,
  } = opts
  return {
    job_id: 'job-1',
    jenkins_url: null,
    status: 'completed',
    created_at: '',
    base_url: null,
    result_url: null,
    result: {
      job_id: 'job-1',
      job_name: jobName,
      build_number: 1,
      jenkins_url: null,
      status: 'completed',
      summary: '',
      ai_provider: '',
      ai_model: '',
      failures,
      child_job_analyses: childJobAnalyses,
    },
    capabilities: {
      github_issues_enabled: false,
      jira_issues_enabled: false,
      issue_attachments: {
        max_files: 3,
        max_file_bytes: 5242880,
        max_total_bytes: 10485760,
        max_run_bytes: 209715200,
        max_owner_bytes: 524288000,
        types: ['text/plain', 'image/png', 'image/jpeg', 'image/gif', 'image/webp'],
        report_github: { available: false, reason: 'tracker_disabled' },
        report_jira: { available: false, reason: 'tracker_disabled' },
        feedback: { available: false, reason: 'tracker_disabled' },
        chat_ui: { available: false, reason: 'browser_chat_unsupported' },
        direct_chat: { available: false, reason: 'tracker_disabled' },
      },
      reportportal,
      datadog,
      exporters,
    },
  }
}

/** Renders the report with the given hatch state and returns a switch that
 *  flips it for subsequent result fetches. */
function renderReport(allowUnreviewedPush: boolean, opts: ReportOptions = {}) {
  let hatchOn = allowUnreviewedPush
  vi.mocked(api.get).mockImplementation(async (path) => {
    if (path === '/results/job-1') return makeResponse(hatchOn, opts)
    if (path === '/results/job-1/comments') return { comments: [], reviews: {} }
    if (path === '/api/ai-models') return { providers: {} }
    if (path.startsWith('/history/classifications')) return { classifications: [] }
    if (path === '/results/job-1/enrich-comments') return { enrichments: {} }
    throw new Error(`Unexpected request: ${path}`)
  })
  const view = render(
    <MemoryRouter initialEntries={['/report/job-1']}>
      <Routes>
        <Route path="/report/:jobId" element={<ReportPage />} />
      </Routes>
    </MemoryRouter>,
  )
  return {
    flipHatch: () => {
      hatchOn = true
    },
    ...view,
  }
}

function getPushButtonContainers(): { headerActions: HTMLElement; childHeader: HTMLElement } {
  const headerActions = screen.getByRole('link', { name: /chat/i }).parentElement
  const childHeader = screen.getByRole('button', { name: /child-job/i }).parentElement
  if (!headerActions || !childHeader) {
    throw new Error('Expected header actions and child job header containers')
  }
  return { headerActions, childHeader }
}

beforeEach(() => {
  vi.clearAllMocks()
  for (const key of Object.keys(sseHandlers)) delete sseHandlers[key]
})

describe('report push-gate flag freshness', () => {
  it('disables the push button while the hatch is off and unreviewed failures exist', async () => {
    renderReport(false)
    const button = await screen.findByRole('button', { name: /push to datadog/i })
    expect(button).toBeDisabled()
  })

  it('updates the push button when a later fetch returns changed gate flags', async () => {
    const { flipHatch } = renderReport(false)
    const button = await screen.findByRole('button', { name: /push to datadog/i })
    expect(button).toBeDisabled()

    // Admin flips the escape hatch while the report is open; the SSE
    // status-changed event triggers a result refetch carrying new flags.
    flipHatch()
    await sseHandlers['status-changed']()

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /push to datadog/i })).toBeEnabled()
    })
  })

  it('renders the derived JUnit suite job_name on the report page heading', async () => {
    renderReport(false, { jobName: 'qe-ui-check-submit' })
    expect(await screen.findByText('qe-ui-check-submit')).toBeInTheDocument()
  })
})

describe('pipeline push button visibility', () => {
  const greenwaveExporters: ExporterInfo[] = [
    { name: 'greenwave', display_name: 'Greenwave', enabled: true },
  ]

  it('renders header and child push buttons for all enabled exporters when a pipeline job also has root-level failures', async () => {
    renderReport(false, {
      failures: [makeFailure('f-root', 'root-test')],
      childJobAnalyses: [CHILD_JOB],
      exporters: greenwaveExporters,
      reportportal: true,
      datadog: true,
    })

    const buttons = await screen.findAllByRole('button', { name: /push to greenwave/i })
    expect(buttons).toHaveLength(2)

    const { headerActions, childHeader } = getPushButtonContainers()
    for (const label of [/push to greenwave/i, /push to report portal/i, /push to datadog/i]) {
      expect(within(headerActions).getByRole('button', { name: label })).toBeInTheDocument()
      expect(within(childHeader).getByRole('button', { name: label })).toBeInTheDocument()
    }
  })

  it('omits header push buttons for all enabled exporters when a pipeline job has no root-level failures', async () => {
    renderReport(false, {
      failures: [],
      childJobAnalyses: [CHILD_JOB],
      exporters: greenwaveExporters,
      reportportal: true,
      datadog: true,
    })

    const buttons = await screen.findAllByRole('button', { name: /push to greenwave/i })
    expect(buttons).toHaveLength(1)

    const { headerActions, childHeader } = getPushButtonContainers()
    for (const label of [/push to greenwave/i, /push to report portal/i, /push to datadog/i]) {
      expect(within(headerActions).queryByRole('button', { name: label })).not.toBeInTheDocument()
      expect(within(childHeader).getByRole('button', { name: label })).toBeInTheDocument()
    }
  })

  it('still renders a disabled header Push to Greenwave button on a non-pipeline report with zero failures', async () => {
    renderReport(false, {
      failures: [],
      childJobAnalyses: [],
      exporters: greenwaveExporters,
    })

    const button = await screen.findByRole('button', { name: /push to greenwave/i })
    expect(button).toBeDisabled()
  })
})
