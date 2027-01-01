// Consolidated ReportPage tests — folded from 9 per-PR fragment files:
// ReportPageMetadataTags, ReportPagePushGate, IncompleteAnalysisBanner,
// DisplayNameRendering (ReportPage test only), HeaderLayout, GraftSavings,
// ClassificationSorting, PartialReport, CloneWarnings.
// Pure banner/blame/tagging logic stays unit-tested in failureKeys.test.ts,
// MetadataBadges.test.tsx and TokenUsageCost.test.ts.
import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, within, fireEvent, act } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { ReportPage } from '@/pages/ReportPage'
import { api } from '@/lib/api'
import { PROVIDER_FAILURE_DETAILS } from '@/lib/failureKeys'
import type { ChildJobAnalysis, ExporterInfo, FailureAnalysis, JobMetadata, ResultResponse, TokenUsageSummary } from '@/types'

Element.prototype.scrollIntoView = vi.fn()

const { sseHandlers, authState } = vi.hoisted(() => ({
  sseHandlers: {} as Record<string, () => void | Promise<void>>,
  authState: {} as Record<string, unknown>,
}))

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}))
vi.mock('@/lib/useSSE', () => ({
  useSSE: (_topic: string | null, events: Record<string, () => void | Promise<void>>) => {
    Object.assign(sseHandlers, events)
  },
}))
vi.mock('@/lib/auth', () => ({
  useAuth: () => {
    const role = (authState.role as string) ?? 'viewer'
    return {
      role,
      isOperator: role === 'operator',
      isAdmin: role === 'admin',
      // ReportPage only reads `role` and `isOperator`; non-viewer roles see the Chat link.
      isViewer: role === 'viewer',
      username: 'tester',
      authenticated: true,
      loading: false,
      canViewReports: true,
    }
  },
}))

function setRole(role: string) {
  authState.role = role
}

beforeEach(() => {
  vi.clearAllMocks()
  for (const key of Object.keys(sseHandlers)) delete sseHandlers[key]
  for (const key of Object.keys(authState)) delete authState[key]
})

type ResultOverrides = Partial<NonNullable<ResultResponse['result']>>

function makeResultResponse(opts: { response?: Partial<ResultResponse>; result?: ResultOverrides } = {}): ResultResponse {
  return {
    job_id: 'job-1',
    jenkins_url: null,
    status: 'completed',
    created_at: '',
    base_url: null,
    result_url: null,
    ...opts.response,
    result: {
      job_id: 'job-1',
      job_name: 'example',
      build_number: 1,
      jenkins_url: null,
      status: 'completed',
      summary: '',
      ai_provider: '',
      ai_model: '',
      failures: [],
      child_job_analyses: [],
      ...opts.result,
    },
  }
}

const tokenUsage: TokenUsageSummary = {
  total_input_tokens: 100,
  total_output_tokens: 50,
  total_tokens: 150,
  total_cache_read_tokens: 0,
  total_cache_write_tokens: 0,
  total_calls: 1,
  total_duration_ms: 0,
  total_cost_usd: 0.02,
  calls: [],
}

const classify = (testName: string, classification: string, createdAt: string | null) => ({
  test_name: testName,
  classification,
  job_name: '',
  parent_job_name: '',
  reason: '',
  references_info: '',
  created_by: 'alice',
  job_id: 'job-1',
  child_build_number: 0,
  created_at: createdAt,
})

function renderReportPage(opts: {
  getResponse: () => ResultResponse
  jobId?: string
  classifications?: unknown[]
}) {
  const jobId = opts.jobId ?? 'job-1'
  vi.mocked(api.get).mockImplementation(async (path: string) => {
    if (path === `/results/${jobId}`) return opts.getResponse()
    if (path === `/results/${jobId}/comments`) return { comments: [], reviews: {} }
    if (path === '/api/ai-models') return { providers: {} }
    if (path === '/api/providers' || path === '/api/providers/status') return { providers: [] }
    if (path === `/api/chat/${jobId}`) return { messages: [], active_session_version: '0', active_session: null }
    if (path.startsWith('/history/classifications')) return { classifications: opts.classifications ?? [] }
    if (path === `/results/${jobId}/enrich-comments`) return { enrichments: {} }
    throw new Error(`Unexpected request: ${path}`)
  })
  return render(
    <MemoryRouter initialEntries={[`/results/${jobId}`]}>
      <Routes>
        <Route path="/results/:jobId" element={<ReportPage />} />
        <Route path="/status/:jobId" element={<div>Status page</div>} />
      </Routes>
    </MemoryRouter>,
  )
}

function triggerStatusChanged() {
  return sseHandlers['status-changed']()
}

describe('ReportPage', () => {
  describe('metadata tags', () => {
    it('displays metadata badges (team, tier, version, labels) and per-job tags in the header', async () => {
      const metadata: JobMetadata = {
        job_name: 'mtv-2.12-ocp-4.22-test-release-gate',
        team: 'mtv',
        tier: 'critical',
        version: '2.12',
        labels: ['gating', 'vsphere8'],
      }
      renderReportPage({
        getResponse: () =>
          makeResultResponse({
            response: { metadata },
            result: { job_name: 'mtv-2.12-ocp-4.22-test-release-gate', tags: ['re-analyze', 'rnetser'] },
          }),
      })

      const row = await screen.findByTestId('job-metadata-tags')
      for (const label of ['mtv', 'critical', '2.12', 'gating', 'vsphere8', 're-analyze', 'rnetser']) {
        expect(within(row).getByText(label)).toBeInTheDocument()
      }
    })

    it('updates displayed metadata and tags after an SSE status-changed refresh', async () => {
      let current = makeResultResponse({ result: { job_name: 'mtv-2.12-ocp-4.22-test-release-gate', tags: [] } })
      renderReportPage({ getResponse: () => current })

      await screen.findByRole('heading', { name: 'mtv-2.12-ocp-4.22-test-release-gate' })
      expect(screen.queryByTestId('job-metadata-tags')).not.toBeInTheDocument()

      current = makeResultResponse({
        response: {
          metadata: { job_name: 'mtv-2.12-ocp-4.22-test-release-gate', team: 'mtv', tier: null, version: '2.12', labels: ['gating'] },
        },
        result: { job_name: 'mtv-2.12-ocp-4.22-test-release-gate', tags: ['verified'] },
      })
      await triggerStatusChanged()

      await waitFor(() => {
        const row = screen.getByTestId('job-metadata-tags')
        expect(within(row).getByText('gating')).toBeInTheDocument()
        expect(within(row).getByText('verified')).toBeInTheDocument()
      })
    })
  })

  const makeFailure = (id: string, testName: string): FailureAnalysis => ({
    id,
    test_name: testName,
    error: `error-${testName}`,
    analysis: { classification: 'PRODUCT BUG', pattern: '', affected_tests: [testName], details: '', artifacts_evidence: '' },
    error_signature: `sig-${testName}`,
  })

  const makePushResponse = (opts: {
    allowUnreviewedPush?: boolean
    exporters?: ExporterInfo[]
    reportportal?: boolean
    datadog?: boolean
    failures?: FailureAnalysis[]
    childJobAnalyses?: ChildJobAnalysis[]
  } = {}) =>
    makeResultResponse({
      response: {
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
          reportportal: opts.reportportal ?? false,
          datadog: opts.datadog ?? true,
          exporters: opts.exporters ?? [
            { name: 'datadog', display_name: 'Datadog', enabled: true, allow_unreviewed_push: opts.allowUnreviewedPush ?? false },
          ],
        },
      },
      result: {
        failures: opts.failures ?? [makeFailure('f-a', 'test-a')],
        child_job_analyses: opts.childJobAnalyses ?? [],
      },
    })

  describe('push gate', () => {
    beforeEach(() => setRole('operator'))

    it('disables the push button while the hatch is off and unreviewed failures exist', async () => {
      renderReportPage({ getResponse: () => makePushResponse({ allowUnreviewedPush: false }) })
      expect(await screen.findByRole('button', { name: /push to datadog/i })).toBeDisabled()
    })

    it('updates the push button when a later fetch returns changed gate flags', async () => {
      let hatchOn = false
      renderReportPage({ getResponse: () => makePushResponse({ allowUnreviewedPush: hatchOn }) })
      expect(await screen.findByRole('button', { name: /push to datadog/i })).toBeDisabled()

      // Admin flips the escape hatch while the report is open; the SSE
      // status-changed event triggers a result refetch carrying new flags.
      hatchOn = true
      await triggerStatusChanged()

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /push to datadog/i })).toBeEnabled()
      })
    })
  })

  describe('pipeline push button visibility', () => {
    const childJob: ChildJobAnalysis = {
      id: 'child-1',
      job_name: 'child-job',
      build_number: 7,
      jenkins_url: null,
      summary: null,
      failures: [makeFailure('f-child', 'child-test-a')],
      failed_children: [],
      note: null,
    }
    const greenwaveExporters: ExporterInfo[] = [
      { name: 'greenwave', display_name: 'Greenwave', enabled: true },
    ]
    const exporterLabels = [/push to greenwave/i, /push to report portal/i, /push to datadog/i]

    function getPushButtonContainers(): { headerActions: HTMLElement; childHeader: HTMLElement } {
      const headerActions = screen.getByRole('button', { name: /^Chat$/i }).parentElement
      const childHeader = screen.getByRole('button', { name: /child-job/i }).parentElement
      if (!headerActions || !childHeader) {
        throw new Error('Expected header actions and child job header containers')
      }
      return { headerActions, childHeader }
    }

    beforeEach(() => setRole('operator'))

    it('renders header and child push buttons for all enabled exporters when a pipeline job also has root-level failures', async () => {
      renderReportPage({
        getResponse: () =>
          makePushResponse({
            failures: [makeFailure('f-root', 'root-test')],
            childJobAnalyses: [childJob],
            exporters: greenwaveExporters,
            reportportal: true,
            datadog: true,
          }),
      })

      expect(await screen.findAllByRole('button', { name: /push to greenwave/i })).toHaveLength(2)

      const { headerActions, childHeader } = getPushButtonContainers()
      for (const label of exporterLabels) {
        expect(within(headerActions).getByRole('button', { name: label })).toBeInTheDocument()
        expect(within(childHeader).getByRole('button', { name: label })).toBeInTheDocument()
      }
    })

    it('omits header push buttons for all enabled exporters when a pipeline job has no root-level failures', async () => {
      renderReportPage({
        getResponse: () =>
          makePushResponse({
            failures: [],
            childJobAnalyses: [childJob],
            exporters: greenwaveExporters,
            reportportal: true,
            datadog: true,
          }),
      })

      expect(await screen.findAllByRole('button', { name: /push to greenwave/i })).toHaveLength(1)

      const { headerActions, childHeader } = getPushButtonContainers()
      for (const label of exporterLabels) {
        expect(within(headerActions).queryByRole('button', { name: label })).not.toBeInTheDocument()
        expect(within(childHeader).getByRole('button', { name: label })).toBeInTheDocument()
      }
    })

    it('still renders a disabled header Push to Greenwave button on a non-pipeline report with zero failures', async () => {
      renderReportPage({
        getResponse: () =>
          makePushResponse({
            failures: [],
            childJobAnalyses: [],
            exporters: greenwaveExporters,
          }),
      })

      expect(await screen.findByRole('button', { name: /push to greenwave/i })).toBeDisabled()
    })
  })

  describe('incomplete analysis banner', () => {
    // The banner reads the failures, not `incomplete_count`: a reviewer
    // override classifies a failure without refetching the result.
    const incompleteFailures = (count: number, analysisState?: 'submitted' | 'analyzed') =>
      makeResultResponse({
        result: {
          analysis_state: analysisState,
          request_params: { ai_provider: '', ai_model: '' },
          incomplete_count: count,
          failures: Array.from({ length: count }, (_, i) => ({
            id: `id-${i}`,
            test_name: `test-${i}`,
            error: 'boom',
            analysis: { classification: '', pattern: '', affected_tests: [], details: '', artifacts_evidence: '' },
            analysis_error: 'AI analysis incomplete: response has no usable classification',
            error_signature: `sig-${i}`,
          })),
        },
      })

    beforeEach(() => setRole('operator'))

    it('shows the failure count and the Re-Analyze action for an operator', async () => {
      renderReportPage({ getResponse: () => incompleteFailures(2) })
      const banner = await screen.findByTestId('incomplete-analysis-banner')
      expect(banner).toHaveTextContent('2 failure(s) have no usable analysis')
      expect(within(banner).getByRole('button', { name: /Re-Analyze/ })).toBeInTheDocument()
    })

    it('hides the banner when nothing is incomplete or the analysis has not run yet', async () => {
      const clean = renderReportPage({ getResponse: () => incompleteFailures(0) })
      expect(await screen.findByText('example')).toBeInTheDocument()
      expect(screen.queryByTestId('incomplete-analysis-banner')).not.toBeInTheDocument()
      clean.unmount()

      renderReportPage({ getResponse: () => incompleteFailures(2, 'submitted') })
      expect(await screen.findByText('Awaiting AI analysis')).toBeInTheDocument()
      expect(screen.queryByTestId('incomplete-analysis-banner')).not.toBeInTheDocument()
    })

    it('shows the banner count for a viewer but hides the Re-Analyze action', async () => {
      setRole('viewer')
      renderReportPage({ getResponse: () => incompleteFailures(1) })
      const banner = await screen.findByTestId('incomplete-analysis-banner')
      expect(banner).toHaveTextContent('1 failure(s) have no usable analysis')
      expect(within(banner).queryByRole('button', { name: /Re-Analyze/ })).not.toBeInTheDocument()
    })

    /** Incomplete rows with per-row provider-failure bookkeeping. */
    const providerFailures = (details: string[], analysisError: string, incompleteCount: number) =>
      makeResultResponse({
        result: {
          analysis_state: 'analyzed',
          request_params: { ai_provider: '', ai_model: '' },
          incomplete_count: incompleteCount,
          failures: details.map((d, i) => ({
            id: `id-${i}`, test_name: `test-${i}`, error: 'boom',
            analysis: { classification: '', pattern: '', affected_tests: [], details: d, artifacts_evidence: '' },
            analysis_error: analysisError,
            error_signature: `sig-${i}`,
          })),
        },
      })

    it.each([
      // A provider failure stores the placeholder with no reason on the row.
      {
        name: 'blames the provider for a real provider failure',
        details: [PROVIDER_FAILURE_DETAILS, PROVIDER_FAILURE_DETAILS],
        analysis_error: '',
        blame: 'the AI provider call failed',
        overrides: [],
      },
      // Same placeholder, but the row carries the reason the analysis is missing:
      // the answer arrived and carried no classification (#397).
      {
        name: 'does not blame the provider when the model returned nothing classifiable',
        details: [PROVIDER_FAILURE_DETAILS, PROVIDER_FAILURE_DETAILS],
        analysis_error: 'AI analysis incomplete: response has no usable classification',
        blame: 'the model returned nothing that could be classified',
        overrides: [],
      },
      // A classified provider placeholder is no longer incomplete, so it must
      // not count towards the outage cause either.
      {
        name: 'does not blame the provider once a reviewer classified the failure',
        details: [PROVIDER_FAILURE_DETAILS, ''],
        analysis_error: '',
        blame: 'the model returned nothing that could be classified',
        overrides: [{ test_name: 'test-0', classification: 'INFRASTRUCTURE' }],
      },
    ])('$name', async ({ details, analysis_error: analysisError, blame, overrides }) => {
      renderReportPage({
        getResponse: () => providerFailures(details, analysisError, details.length - (overrides?.length ?? 0)),
        classifications: (overrides ?? []).map((o) => classify(o.test_name, o.classification, '2026-01-01T00:00:00Z')),
      })
      const banner = await screen.findByTestId('incomplete-analysis-banner')
      expect(banner).toHaveTextContent(blame)
      if (blame.includes('provider call failed')) {
        expect(banner).not.toHaveTextContent('the model returned nothing')
      } else {
        expect(banner).not.toHaveTextContent('the AI provider call failed')
        expect(banner).not.toHaveTextContent('had a failed AI provider call')
      }
    })
  })

  describe('display name rendering', () => {
    it('renders display_name in heading, stable job_name badge, build #310 and CI Build link', async () => {
      const buildUrl = 'https://ci.example.com/job/cli-suite/310/'
      renderReportPage({
        jobId: 'job-759',
        getResponse: () =>
          makeResultResponse({
            response: { job_id: 'job-759', build_url: buildUrl, jenkins_url: buildUrl },
            result: {
              job_id: 'job-759',
              job_name: 'cli-suite',
              display_name: 'cli-suite-8.3.3-ga-direct',
              build_number: 310,
              build_url: buildUrl,
              jenkins_url: buildUrl,
              request_params: { analysis_type: 'file', ai_provider: '', ai_model: '' },
            },
          }),
      })

      expect(await screen.findByRole('heading', { name: 'cli-suite-8.3.3-ga-direct' })).toBeInTheDocument()
      expect(screen.getByTestId('stable-job-name')).toHaveTextContent('cli-suite')
      const buildLink = screen.getByRole('link', { name: '#310' })
      expect(buildLink).toHaveAttribute('href', buildUrl)
      expect(screen.getByRole('link', { name: /CI Build/i })).toHaveAttribute('href', buildUrl)
    })
  })

  describe('header layout', () => {
    // jsdom has no layout engine, so "same rendered row" cannot be measured
    // here. This pins the structure that makes the regression impossible: the
    // identity row (h1 + status) and the summary row are separate siblings,
    // and the model chip / token badge / actions are direct children of the
    // summary row — flex-wrap on a long job name can never pull them into the
    // badge row.
    const longJobName = `job-${'a'.repeat(236)}`

    function showHeaderReport(jobName: string) {
      renderReportPage({
        getResponse: () =>
          makeResultResponse({ result: { job_name: jobName, ai_provider: 'gemini', ai_model: 'pro', token_usage: tokenUsage } }),
      })
    }

    beforeEach(() => setRole('user'))

    it.each(['example', longJobName])(
      'keeps the model chip, token badge and actions in the summary row, below the identity row (%s)',
      async (jobName) => {
        showHeaderReport(jobName)
        const heading = await screen.findByRole('heading', { level: 1 })
        const identityRow = heading.parentElement as HTMLElement
        const modelChip = screen.getByText('Gemini / pro')
        const tokenBadge = screen.getByText(/100 in \/ 50 out/)
        const summaryRow = tokenBadge.parentElement as HTMLElement

        expect(heading).toHaveTextContent(jobName)
        expect(summaryRow).not.toBe(identityRow)
        expect(summaryRow.parentElement).toBe(identityRow.parentElement)

        // direct children of the summary row, model before tokens
        const summaryChildren = Array.from(summaryRow.children)
        expect(summaryChildren).toContain(modelChip)
        expect(summaryChildren).toContain(tokenBadge)
        expect(summaryChildren.indexOf(modelChip)).toBeLessThan(summaryChildren.indexOf(tokenBadge))

        // action group belongs to the summary row; the chip and badge are
        // never descendants of the identity row
        const actionGroup = screen.getByRole('button', { name: /^Chat$/ }).parentElement as HTMLElement
        expect(summaryChildren).toContain(actionGroup)
        expect(identityRow).not.toContainElement(modelChip)
        expect(identityRow).not.toContainElement(tokenBadge)
        expect(identityRow).not.toContainElement(actionGroup)
      },
    )
  })

  describe('Graft savings', () => {
    const graftResponse = (saved: number | undefined, usage?: TokenUsageSummary) =>
      makeResultResponse({
        response: saved === undefined ? {} : { graft_estimated_tokens_saved: saved },
        result: { token_usage: usage },
      })

    it('shows the Graft estimate inside the usage tooltip without changing billed usage or cost', async () => {
      renderReportPage({ getResponse: () => graftResponse(1234, tokenUsage) })
      const badge = await screen.findByText(/100 in \/ 50 out/)
      expect(screen.getAllByText(/100 in \/ 50 out/)).toHaveLength(1)
      expect(badge).toHaveTextContent('$0.02')
      expect(screen.queryByText(/Estimated Graft tokens saved/)).not.toBeInTheDocument()
      fireEvent.focus(badge)
      expect(screen.getAllByText('Total tokens: 150')[0]).toBeInTheDocument()
      expect(
        screen.getAllByText(/Estimated Graft tokens saved: 1,234, estimate versus reading whole referenced files, not billed AI tokens/)[0],
      ).toBeInTheDocument()
      expect(screen.getAllByText('Credential source: Unknown')[0]).toBeInTheDocument()
    })

    it('shows one job-level savings-only badge without AI usage, with the estimate in its tooltip', async () => {
      renderReportPage({ getResponse: () => graftResponse(1234) })
      const badge = await screen.findByText(/Graft saved ~1,234 tokens/)
      expect(screen.getAllByText(/Graft saved ~1,234 tokens/)).toHaveLength(1)
      expect(screen.queryByText(/in \/ .* out/)).not.toBeInTheDocument()
      fireEvent.focus(badge)
      expect(
        screen.getAllByText(/Estimated Graft tokens saved: 1,234, estimate versus reading whole referenced files, not billed AI tokens/)[0],
      ).toBeInTheDocument()
      expect(screen.queryByText(/Credential source:/)).not.toBeInTheDocument()
    })

    it('hides savings UI entirely for zero/undefined estimates, keeping billed usage unchanged', async () => {
      for (const [saved, usage] of [
        [0, tokenUsage],
        [undefined, tokenUsage],
        [0, undefined],
        [undefined, undefined],
      ] as const) {
        const view = renderReportPage({ getResponse: () => graftResponse(saved, usage) })
        await screen.findByText('example')
        expect(screen.queryByText(/Estimated Graft tokens saved|Graft saved/)).not.toBeInTheDocument()
        if (usage) expect(screen.getByText(/100 in \/ 50 out/)).toHaveTextContent('$0.02')
        view.unmount()
      }
    })

    it('prefers the SQL aggregate credential source even when detailed calls are absent', async () => {
      const usage: TokenUsageSummary = { ...tokenUsage, credential_source: 'mixed', calls: [] }
      renderReportPage({ getResponse: () => graftResponse(undefined, usage) })
      const badge = await screen.findByText(/100 in \/ 50 out/)
      fireEvent.focus(badge)
      expect(screen.getAllByText('Credential source: Mixed')[0]).toBeInTheDocument()
    })
  })

  describe('classification sorting', () => {
    it('prefers newest dated classification over null timestamps and preserves API order for ties', async () => {
      renderReportPage({
        getResponse: () =>
          makeResultResponse({
            result: {
              job_name: 'sort-job',
              failures: [
                {
                  id: 'f-dated',
                  test_name: 'test-dated-vs-null',
                  error: 'error-dated',
                  analysis: { classification: 'CODE ISSUE', pattern: '', affected_tests: ['test-dated-vs-null'], details: '', artifacts_evidence: '' },
                  error_signature: 'sig-dated',
                },
                {
                  id: 'f-null',
                  test_name: 'test-both-null',
                  error: 'error-null',
                  analysis: { classification: 'CODE ISSUE', pattern: '', affected_tests: ['test-both-null'], details: '', artifacts_evidence: '' },
                  error_signature: 'sig-null',
                },
              ],
            },
          }),
        classifications: [
          classify('test-dated-vs-null', 'INFRASTRUCTURE', null),
          classify('test-dated-vs-null', 'CODE ISSUE', '2026-11-20 12:00:00'),
          classify('test-dated-vs-null', 'PRODUCT BUG', '2026-11-20 14:27:56'),
          classify('test-both-null', 'INFRASTRUCTURE', null),
          classify('test-both-null', 'PRODUCT BUG', null),
        ],
      })

      expect(await screen.findByText('test-dated-vs-null')).toBeInTheDocument()
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()

      const datedCard = screen.getByText('test-dated-vs-null').closest('[id]') as HTMLElement
      const nullCard = screen.getByText('test-both-null').closest('[id]') as HTMLElement

      await waitFor(() => {
        expect(within(datedCard).getByText('PRODUCT BUG')).toBeInTheDocument()
        expect(within(nullCard).getByText('INFRASTRUCTURE')).toBeInTheDocument()
      })
      expect(within(datedCard).queryByText('INFRASTRUCTURE')).not.toBeInTheDocument()
      expect(within(nullCard).queryByText('PRODUCT BUG')).not.toBeInTheDocument()
    })
  })

  describe('partial report', () => {
    const partialResponse = (childOnly = false) =>
      makeResultResponse({
        result: {
          summary: '1 analyzed successfully. 1 group(s) could not be analyzed: re-analyze the job, or classify them manually.',
          failed_analysis_groups: 1,
          passed_count: 3,
          child_job_analyses: childOnly
            ? [{
                id: 'leaf-2', job_name: 'leaf', build_number: 2, jenkins_url: null, summary: null,
                failures: [], failed_children: [], all_groups_failed: true,
                note: 'Child console analysis failed',
              }]
            : [],
        },
      })

    it('shows the persisted warning even when only a child failed', async () => {
      renderReportPage({ getResponse: () => partialResponse(true) })
      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('1 group(s) could not be analyzed')
      // The warning must name the user's options, not point at server logs.
      expect(alert).toHaveTextContent('Re-analyze the job, or classify the failures manually')
      expect(alert).not.toHaveTextContent('server logs')
      expect(screen.queryByText('All Tests Passed')).not.toBeInTheDocument()
    })

    it('opens the report and visibly warns of failed groups alongside successful tests', async () => {
      renderReportPage({ getResponse: () => partialResponse() })
      expect(await screen.findByText('example')).toBeInTheDocument()
      expect(screen.getByRole('alert')).toHaveTextContent('1 group(s) could not be analyzed')
      expect(screen.getByRole('button', { name: /Passed Tests.*3/ })).toBeInTheDocument()
      expect(screen.queryByText('All Tests Passed')).not.toBeInTheDocument()
      expect(screen.queryByText('Status page')).not.toBeInTheDocument()
    })
  })

  describe('clone warnings', () => {
    type Log = NonNullable<NonNullable<ResultResponse['result']>['progress_log']>
    const cloneResponse = (log?: Log, warnings?: string[]) =>
      makeResultResponse({
        result: { summary: 'Analysis succeeded', progress_log: log, source_warnings: warnings },
      })

    it('warns for only final failed clones, without leaking URLs or hiding successful analysis', async () => {
      renderReportPage({
        getResponse: () =>
          cloneResponse(
            [
              { phase: 'cloning', repo: 'tests', state: 'failed', timestamp: 1, url: 'https://user:secret@example.com/tests' }, // pragma: allowlist secret
              { phase: 'cloning', repo: 'tests', state: 'cloned', timestamp: 2 },
              { phase: 'cloning', repo: 'extra', state: 'failed', timestamp: 3, ref: 'secret-ref' },
              { phase: 'routing', timestamp: 4 },
              { phase: 'cloning', repo: 'extra', state: 'failed', timestamp: 5 },
              { phase: 'cloning', repo: 'https://user:secret@example.com/unsafe', state: 'failed', timestamp: 6 }, // pragma: allowlist secret
            ],
            ['Other source issue'],
          ),
      })
      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent('Repository clone failed: extra')
      expect(alert).toHaveTextContent('Other source issue')
      expect(alert.textContent?.match(/Repository clone failed:/g)).toHaveLength(1)
      expect(alert).not.toHaveTextContent('tests')
      expect(document.body).not.toHaveTextContent('secret')
      expect(screen.getByText('Analysis succeeded')).toBeInTheDocument()
    })

    it('shows the stored reason as the cause of a failed clone', async () => {
      renderReportPage({
        getResponse: () =>
          cloneResponse([{ phase: 'cloning', repo: 'extra', state: 'failed', timestamp: 1, reason: 'Commit or ref not found' }]),
      })
      const alert = await screen.findByRole('alert')
      expect(alert).toHaveTextContent(
        'Repository clone failed: extra — Commit or ref not found. Analysis results remain available below.',
      )
    })

    it('drops a warning after a successful retry on result refresh', async () => {
      const response = cloneResponse([{ phase: 'cloning', repo: 'extra', state: 'failed', timestamp: 1 }])
      renderReportPage({ getResponse: () => response })
      await screen.findByRole('alert')

      response.result!.progress_log?.push(
        { phase: 'cloning', repo: 'extra', state: 'cloning', timestamp: 2 },
        { phase: 'cloning', repo: 'extra', state: 'cloned', timestamp: 3 },
      )
      await act(async () => {
        await triggerStatusChanged()
      })
      await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument())
      expect(screen.getByText('Analysis succeeded')).toBeInTheDocument()
    })

    it('does not invent a clone warning without a failed final state', async () => {
      renderReportPage({ getResponse: () => cloneResponse(undefined) })
      await screen.findByText('Analysis succeeded')
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    })
  })

  describe('JobChatDrawer integration', () => {
    it('opens the shared Job Chat drawer from the header Chat button with no auto-sent seed', async () => {
      setRole('reviewer')
      vi.mocked(api.post).mockResolvedValue({})
      renderReportPage({ getResponse: () => makeResultResponse() })
      const chatBtn = await screen.findByRole('button', { name: /^Chat$/ })
      expect(screen.queryByTestId('job-chat-drawer')).not.toBeInTheDocument()

      fireEvent.click(chatBtn)
      const drawer = await screen.findByTestId('job-chat-drawer')
      expect(drawer).toBeInTheDocument()
      expect(within(drawer).getByRole('link', { name: /Open full page/i })).toHaveAttribute('href', '/chat/job-1')
      expect(within(drawer).queryByTestId('job-chat-pr-badge')).not.toBeInTheDocument()

      fireEvent.click(within(drawer).getByRole('button', { name: 'Close Job Chat' }))
      expect(screen.queryByTestId('job-chat-drawer')).not.toBeInTheDocument()
    })

    it.each([
      { label: 'shows', enabled: true, expected: true },
      { label: 'hides when false', enabled: false, expected: false },
      { label: 'hides when omitted', enabled: undefined, expected: false },
    ])('$label the LLM-Assisted Fix button from capabilities.llm_assisted_fix_enabled', async ({ enabled, expected }) => {
      setRole('reviewer')
      renderReportPage({
        getResponse: () => {
          const res = makePushResponse()
          if (enabled !== undefined) res.capabilities!.llm_assisted_fix_enabled = enabled
          return res
        },
      })
      fireEvent.click(await screen.findByText('test-a'))
      const btn = screen.queryByRole('button', { name: 'LLM-Assisted Fix' })
      if (expected) expect(btn).toBeInTheDocument()
      else expect(btn).toBeNull()
    })
  })
})
