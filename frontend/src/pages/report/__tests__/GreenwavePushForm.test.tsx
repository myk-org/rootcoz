import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { useEffect } from 'react'
import { api, ApiError } from '@/lib/api'
import { formatTimestamp } from '@/lib/utils'
import { useReportDispatch } from '@/pages/report/reportState'
import { ReportProvider } from '../ReportContext'
import { GreenwavePushForm } from '../GreenwavePushForm'
import type {
  AnalysisResult,
  Capabilities,
  ExporterPushResult,
  FailureAnalysis,
  GreenwaveStatusResponse,
  GreenwaveTestcaseStatus,
  ReviewState,
  WaiverConfig,
} from '@/types'

const getSpy = vi.spyOn(api, 'get')
const postSpy = vi.spyOn(api, 'post')

vi.mock('@/lib/auth', () => ({
  useAuth: () => ({
    username: 'alice',
    isAdmin: false,
    isOperator: true,
    canViewReports: true,
    canUseServerProviders: false,
    canUseFreeProviders: false,
    role: 'operator',
    loading: false,
    authenticated: true,
    login: vi.fn(),
    logout: vi.fn(),
    refreshAuth: vi.fn(),
  }),
}))

function makeFailure(testName: string, classification = 'PRODUCT BUG'): FailureAnalysis {
  return {
    id: `f-${testName}`,
    test_name: testName,
    error: 'err',
    analysis: {
      classification,
      pattern: '',
      affected_tests: [testName],
      details: '',
      artifacts_evidence: '',
    },
    error_signature: `sig-${testName}`,
  }
}

function makeResult(overrides: Partial<AnalysisResult> = {}): AnalysisResult {
  return {
    job_id: 'job-1',
    job_name: 'ci-suite',
    build_number: 42,
    jenkins_url: null,
    status: 'completed',
    summary: '',
    ai_provider: 'claude',
    ai_model: 'sonnet',
    failures: [makeFailure('test-a', 'PRODUCT BUG')],
    child_job_analyses: [],
    ...overrides,
  }
}

function makeCapabilities(overrides: Partial<Capabilities> = {}): Capabilities {
  return {
    github_issues_enabled: false,
    jira_issues_enabled: false,
    ai_system_username: 'rootcoz-ai',
    issue_attachments: {
      max_files: 3,
      max_file_bytes: 5242880,
      max_total_bytes: 10485760,
      max_run_bytes: 209715200,
      max_owner_bytes: 524288000,
      types: ['text/plain'],
      report_github: { available: false, reason: 'tracker_disabled' },
      report_jira: { available: false, reason: 'tracker_disabled' },
      feedback: { available: false, reason: 'tracker_disabled' },
      chat_ui: { available: false, reason: 'browser_chat_unsupported' },
      direct_chat: { available: false, reason: 'tracker_disabled' },
    },
    ...overrides,
  }
}

const DEFAULT_WAIVER: WaiverConfig = {
  subject_type: 'product-build',
  subject_identifier: 'my-package-1.0.0-1',
  product_version: 'product-1.0',
  testcases: ['suite.tier1.storage', 'suite.tier1.network'],
}

const DEFAULT_REVIEWS: Record<string, ReviewState> = {
  'test-a': { reviewed: true, username: 'bob', updated_at: '2026-01-01T00:00:00Z' },
}

function Seed({
  result,
  waiver,
  capabilities,
  reviews,
  classifications,
}: {
  result?: AnalysisResult
  waiver?: WaiverConfig | null
  capabilities?: Capabilities | null
  reviews?: Record<string, ReviewState>
  classifications?: Record<string, string>
}) {
  const dispatch = useReportDispatch()
  useEffect(() => {
    dispatch({
      type: 'SET_RESULT',
      payload: {
        result: result ?? makeResult(),
        waiver: waiver === undefined ? DEFAULT_WAIVER : waiver,
        createdAt: '',
        completedAt: '',
        analysisStartedAt: '',
      },
    })
    if (capabilities !== undefined) {
      dispatch({ type: 'SET_CAPABILITIES', payload: capabilities })
    }
    if (reviews) {
      dispatch({ type: 'SET_COMMENTS_AND_REVIEWS', payload: { comments: [], reviews } })
    }
    if (classifications) {
      dispatch({ type: 'SET_CLASSIFICATIONS', payload: classifications })
    }
  }, [result, waiver, capabilities, reviews, classifications, dispatch])
  return null
}

function renderForm(
  opts: {
    jobId?: string
    childJobName?: string
    childBuildNumber?: number
    result?: AnalysisResult
    waiver?: WaiverConfig | null
    capabilities?: Capabilities | null
    reviews?: Record<string, ReviewState>
    classifications?: Record<string, string>
    onPushed?: (result: ExporterPushResult | null) => void
    onDone?: () => void
    footerActions?: React.ReactNode
  } = {},
) {
  return render(
    <ReportProvider>
      <Seed
        result={opts.result}
        waiver={opts.waiver}
        capabilities={opts.capabilities}
        reviews={opts.reviews ?? DEFAULT_REVIEWS}
        classifications={opts.classifications}
      />
      <GreenwavePushForm
        jobId={opts.jobId ?? 'job-1'}
        childJobName={opts.childJobName}
        childBuildNumber={opts.childBuildNumber}
        onPushed={opts.onPushed}
        onDone={opts.onDone}
        footerActions={opts.footerActions}
      />
    </ReportProvider>,
  )
}

function makeStatusResponse(
  testcases: GreenwaveTestcaseStatus[] = [],
  overrides: Partial<GreenwaveStatusResponse> = {},
): GreenwaveStatusResponse {
  return {
    job_id: 'job-1',
    subject_type: DEFAULT_WAIVER.subject_type,
    subject_identifier: DEFAULT_WAIVER.subject_identifier,
    product_version: DEFAULT_WAIVER.product_version,
    testcases,
    ...overrides,
  }
}

beforeEach(() => {
  getSpy.mockReset()
  postSpy.mockReset()
  getSpy.mockResolvedValue(makeStatusResponse() as never)
})

describe('GreenwavePushForm', () => {
  it('shows loading state and disables Push until /greenwave-status resolves, while displaying read-only waiver summary', async () => {
    let resolveStatus!: (val: GreenwaveStatusResponse) => void
    getSpy.mockReturnValueOnce(
      new Promise<GreenwaveStatusResponse>((resolve) => {
        resolveStatus = resolve
      }) as never,
    )

    renderForm()

    const summary = screen.getByTestId('greenwave-waiver-summary')
    expect(within(summary).getByText('Subject type:')).toBeInTheDocument()
    expect(within(summary).getByText('product-build')).toBeInTheDocument()
    expect(within(summary).getByText('Subject identifier:')).toBeInTheDocument()
    expect(within(summary).getByText('my-package-1.0.0-1')).toBeInTheDocument()
    expect(within(summary).getByText('Product version:')).toBeInTheDocument()
    expect(within(summary).getByText('product-1.0')).toBeInTheDocument()

    expect(screen.getByText('Checking existing waivers...')).toBeInTheDocument()
    expect(screen.getByLabelText(/additional comment/i)).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeDisabled()
    expect(screen.queryByRole('group', { name: 'Testcases to waive' })).toBeNull()
    expect(screen.queryByRole('list', { name: 'Already waived testcases' })).toBeNull()
    expect(getSpy).toHaveBeenCalledWith('/api/results/job-1/greenwave-status')

    resolveStatus(makeStatusResponse())

    await waitFor(() => {
      expect(screen.queryByText('Checking existing waivers...')).toBeNull()
    })
    expect(screen.getByLabelText(/additional comment/i)).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Push 2 waivers to Greenwave' })).toBeEnabled()
  })

  it('checks all unwaived testcases by default, supports toggling, Clear/Select all, and disables push when none selected', async () => {
    renderForm()

    const toWaiveGroup = await screen.findByRole('group', { name: 'Testcases to waive' })
    expect(screen.getByText('To waive')).toBeInTheDocument()
    expect(screen.queryByText('Already waived')).toBeNull()
    expect(screen.queryByRole('list', { name: 'Already waived testcases' })).toBeNull()

    const row1 = within(toWaiveGroup).getByRole('button', { name: 'suite.tier1.storage' })
    const row2 = within(toWaiveGroup).getByRole('button', { name: 'suite.tier1.network' })
    expect(row1).toHaveAttribute('aria-pressed', 'true')
    expect(row2).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByText('(2 of 2 selected)')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Push 2 waivers to Greenwave' })).toBeEnabled()

    // Uncheck one row
    fireEvent.click(row1)
    expect(row1).toHaveAttribute('aria-pressed', 'false')
    expect(row2).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByText('(1 of 2 selected)')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Select all' })).toBeInTheDocument()

    // Click Select all -> back to 2/2 and button flips to Clear
    fireEvent.click(screen.getByRole('button', { name: 'Select all' }))
    expect(row1).toHaveAttribute('aria-pressed', 'true')
    expect(row2).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'Clear' })).toBeInTheDocument()

    // Click Clear -> 0/2 selected, Push disabled with inline hint
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }))
    expect(row1).toHaveAttribute('aria-pressed', 'false')
    expect(row2).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByText('(0 of 2 selected)')).toBeInTheDocument()
    expect(screen.getByLabelText(/additional comment/i)).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeDisabled()
    expect(screen.getByText('Select at least one testcase to waive.')).toBeInTheDocument()
  })

  it('renders already-waived testcases with Waived badge and metadata (no checkbox) and only pushes unwaived testcases', async () => {
    getSpy.mockResolvedValueOnce(
      makeStatusResponse([
        {
          testcase: 'suite.tier1.storage',
          waived: true,
          waiver_id: 313835,
          username: 'alice',
          timestamp: '2026-04-01T12:00:00Z',
          comment: 'known issue',
        },
        {
          testcase: 'suite.tier1.network',
          waived: false,
          waiver_id: null,
          username: null,
          timestamp: null,
          comment: null,
        },
      ]) as never,
    )
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Waived',
      waived: 1,
      details: { waiver_ids: [313836] },
    } as never)

    renderForm()

    const toWaiveGroup = await screen.findByRole('group', { name: 'Testcases to waive' })
    const waivedList = screen.getByRole('list', { name: 'Already waived testcases' })
    expect(screen.getByText('Already waived')).toBeInTheDocument()
    expect(screen.getByText('To waive')).toBeInTheDocument()

    const unwaivedBtn = within(toWaiveGroup).getByRole('button', { name: 'suite.tier1.network' })
    expect(unwaivedBtn).toHaveAttribute('aria-pressed', 'true')

    // Waived testcase renders inside Already waived section with NO checkbox/button, plus Waived badge + metadata + existing comment & timestamp
    expect(within(waivedList).queryAllByRole('button')).toHaveLength(0)
    expect(screen.queryByRole('button', { name: 'suite.tier1.storage' })).toBeNull()
    expect(within(waivedList).getByText('suite.tier1.storage')).toBeInTheDocument()
    expect(within(waivedList).getByText('Waived')).toBeInTheDocument()
    expect(within(waivedList).getByText('#313835 by alice')).toBeInTheDocument()
    expect(within(waivedList).getByText(formatTimestamp('2026-04-01T12:00:00Z'))).toBeInTheDocument()
    expect(within(waivedList).getByTestId('greenwave-waived-comment')).toHaveTextContent('known issue')

    // Only 1 unwaived testcase -> no Select all / Clear controls; outgoing comment controls stay visible & enabled
    expect(screen.queryByRole('button', { name: 'Clear' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Select all' })).toBeNull()
    expect(screen.getByLabelText(/additional comment/i)).toBeEnabled()
    expect(screen.getByTestId('greenwave-admin-comment')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Push to Greenwave' }))

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?testcase=suite.tier1.network',
      )
    })
  })

  it('scopes Select all / Clear and selection count only to unwaived testcases when multiple remain', async () => {
    getSpy.mockResolvedValueOnce(
      makeStatusResponse([
        {
          testcase: 'suite.tc.waived',
          waived: true,
          waiver_id: 42,
          username: 'alice',
          timestamp: null,
          comment: null,
        },
      ]) as never,
    )

    renderForm({
      waiver: {
        ...DEFAULT_WAIVER,
        testcases: ['suite.tc.waived', 'suite.tc.one', 'suite.tc.two'],
      },
    })

    await screen.findByRole('button', { name: 'suite.tc.one' })
    expect(screen.queryByRole('button', { name: 'suite.tc.waived' })).toBeNull()
    expect(screen.getByText('(2 of 2 selected)')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Clear' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Clear' }))
    expect(screen.getByText('(0 of 2 selected)')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Select all' })).toBeInTheDocument()
  })

  it('hides outgoing comment inputs/preview, displays existing WaiverDB comments, and disables Push when all testcases are waived', async () => {
    const existingComment = 'Reviewed by: bob.\nWaived by: carol.\nGenerated by RootCoz (AI).'
    getSpy.mockResolvedValueOnce(
      makeStatusResponse([
        {
          testcase: 'suite.tier1.storage',
          waived: true,
          waiver_id: 313835,
          username: 'rootcoz-svc',
          timestamp: '2026-04-01T12:00:00Z',
          comment: existingComment,
        },
        {
          testcase: 'suite.tier1.network',
          waived: true,
          waiver_id: 313836,
          username: 'rootcoz-svc',
          timestamp: 'invalid-date',
          comment: '   ',
        },
      ]) as never,
    )

    renderForm()

    const waivedList = await screen.findByRole('list', { name: 'Already waived testcases' })
    expect(screen.getByText('Already waived')).toBeInTheDocument()
    expect(screen.queryByText('To waive')).toBeNull()
    expect(screen.queryByRole('group', { name: 'Testcases to waive' })).toBeNull()
    expect(within(waivedList).queryAllByRole('button')).toHaveLength(0)
    expect(within(waivedList).getAllByText('Waived')).toHaveLength(2)
    expect(within(waivedList).getByText('#313835 by rootcoz-svc')).toBeInTheDocument()
    expect(within(waivedList).getByText(formatTimestamp('2026-04-01T12:00:00Z'))).toBeInTheDocument()
    expect(within(waivedList).queryByText('—')).toBeNull()

    // Only the non-blank existing WaiverDB comment renders; blank comment omits the box
    const waivedComments = within(waivedList).getAllByTestId('greenwave-waived-comment')
    expect(waivedComments).toHaveLength(1)
    expect(waivedComments[0].textContent).toBe(existingComment)

    expect(screen.getByText('All testcases for this job are already waived.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Clear' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Select all' })).toBeNull()

    // Outgoing Additional comment input & Waiver comment preview are hidden (no false "Waived by: alice")
    expect(screen.queryByLabelText(/additional comment/i)).toBeNull()
    expect(screen.queryByTestId('greenwave-admin-comment')).toBeNull()
    expect(screen.queryByText(/Waived by: alice/)).toBeNull()
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeDisabled()
  })

  it('collapses long existing WaiverDB comments behind an expand toggle without dropping text', async () => {
    const longComment = `${'x'.repeat(420)} TAIL-MARKER`
    getSpy.mockResolvedValueOnce(
      makeStatusResponse([
        {
          testcase: 'suite.tier1.storage',
          waived: true,
          waiver_id: 901,
          username: 'rootcoz-svc',
          timestamp: null,
          comment: longComment,
        },
        {
          testcase: 'suite.tier1.network',
          waived: true,
          waiver_id: 902,
          username: 'rootcoz-svc',
          timestamp: null,
          comment: null,
        },
      ]) as never,
    )

    renderForm()

    const waivedList = await screen.findByRole('list', { name: 'Already waived testcases' })
    const commentBox = within(waivedList).getByTestId('greenwave-waived-comment')
    expect(commentBox.textContent).not.toContain('TAIL-MARKER')

    fireEvent.click(within(waivedList).getByRole('button', { name: 'Show full comment' }))
    expect(commentBox.textContent).toBe(longComment)

    fireEvent.click(within(waivedList).getByRole('button', { name: 'Show less' }))
    expect(commentBox.textContent).not.toContain('TAIL-MARKER')
  })

  it('shows warning banner with Retry and falls back to selectable checkboxes when /greenwave-status fails', async () => {
    getSpy
      .mockRejectedValueOnce(
        new ApiError(502, 'Bad Gateway', { detail: 'WaiverDB temporarily unavailable' }),
      )
      .mockResolvedValueOnce(
        makeStatusResponse([
          {
            testcase: 'suite.tier1.storage',
            waived: true,
            waiver_id: 99,
            username: 'alice',
            timestamp: null,
            comment: null,
          },
        ]) as never,
      )

    renderForm()

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('WaiverDB temporarily unavailable')
    expect(screen.getByRole('button', { name: 'suite.tier1.storage' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'suite.tier1.network' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'Push 2 waivers to Greenwave' })).toBeEnabled()

    // Clicking Retry refetches and updates rows
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))

    await waitFor(() => {
      expect(getSpy).toHaveBeenCalledTimes(2)
      expect(screen.queryByRole('alert')).toBeNull()
    })
    expect(screen.queryByRole('button', { name: 'suite.tier1.storage' })).toBeNull()
    expect(screen.getByText('#99 by alice')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'suite.tier1.network' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('omits Select all / Clear header controls when only one testcase exists', async () => {
    renderForm({
      waiver: { ...DEFAULT_WAIVER, testcases: ['suite.only'] },
    })

    const onlyBtn = await screen.findByRole('button', { name: 'suite.only' })
    expect(onlyBtn).toHaveAttribute('aria-pressed', 'true')
    expect(screen.queryByRole('button', { name: 'Clear' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Select all' })).toBeNull()
    expect(screen.queryByText(/of 1 selected/)).toBeNull()
  })

  it('renders Additional comment before the read-only Waiver comment preview, live-updates on input, and omits waiver_comment when empty', async () => {
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Waived',
      waived: 2,
      details: { waiver_ids: [11, 12] },
    } as never)

    renderForm()

    const extraCommentBox = screen.getByLabelText(/additional comment/i)
    const adminComment = screen.getByTestId('greenwave-admin-comment')

    expect(extraCommentBox.tagName).toBe('TEXTAREA')
    expect(extraCommentBox).toHaveValue('')
    expect(adminComment.tagName).toBe('DIV')
    expect(adminComment).not.toHaveAttribute('contenteditable')
    expect(
      extraCommentBox.compareDocumentPosition(adminComment) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBe(Node.DOCUMENT_POSITION_FOLLOWING)

    const baseComment = 'Reviewed by: bob.\nWaived by: alice.\nGenerated by RootCoz (AI).'
    expect(adminComment.textContent).toBe(baseComment)

    // Typing into Additional comment live-updates the read-only Waiver comment preview
    fireEvent.change(extraCommentBox, { target: { value: 'Tracked in PROJ-42' } })
    expect(adminComment.textContent).toBe(`${baseComment}\nTracked in PROJ-42`)

    // Clearing Additional comment reverts the preview back to the 3-line admin comment
    fireEvent.change(extraCommentBox, { target: { value: '' } })
    expect(adminComment.textContent).toBe(baseComment)

    fireEvent.click(await screen.findByRole('button', { name: 'Push 2 waivers to Greenwave' }))

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?testcase=suite.tier1.storage&testcase=suite.tier1.network',
      )
    })
  })

  it('renders server capability template in read-only preview, updates live, and sends only Additional comment as waiver_comment', async () => {
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Waived',
      waived: 2,
      details: { waiver_ids: [11, 12] },
    } as never)

    renderForm({
      capabilities: makeCapabilities({
        public_base_url: 'https://rootcoz.example.com',
        greenwave_default_waiver_comment:
          'Reviewed by: {reviewed_by}. Waived by: {waived_by}. Report: {report_url}',
      }),
    })

    const adminComment = screen.getByTestId('greenwave-admin-comment')
    const baseTemplateComment =
      'Reviewed by: bob. Waived by: alice. Report: https://rootcoz.example.com/results/job-1'
    expect(adminComment.tagName).toBe('DIV')
    expect(adminComment.textContent).toBe(baseTemplateComment)

    const extraCommentBox = screen.getByLabelText(/additional comment/i)
    expect(extraCommentBox).toHaveValue('')

    fireEvent.change(extraCommentBox, { target: { value: 'Tracked in PROJ-42' } })
    expect(adminComment.textContent).toBe(`${baseTemplateComment}\nTracked in PROJ-42`)

    fireEvent.click(await screen.findByRole('button', { name: 'Push 2 waivers to Greenwave' }))

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?testcase=suite.tier1.storage&testcase=suite.tier1.network&waiver_comment=Tracked+in+PROJ-42',
      )
    })
  })

  it('sanitizes Additional comment identically in the live preview and submitted waiver_comment', async () => {
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Waived',
      waived: 2,
      details: { waiver_ids: [11, 12] },
    } as never)

    renderForm()

    const extraCommentBox = screen.getByLabelText(/additional comment/i)
    const adminComment = screen.getByTestId('greenwave-admin-comment')
    const baseComment = 'Reviewed by: bob.\nWaived by: alice.\nGenerated by RootCoz (AI).'

    fireEvent.change(extraCommentBox, {
      target: {
        value:
          '\x1b[31mSee https://user:secret@ci.example.com/build/7\x1b[0m\n\n\n\nFlake confirmed', // pragma: allowlist secret
      },
    })

    const expectedExtra = 'See https://ci.example.com/build/7\n\nFlake confirmed'
    expect(adminComment.textContent).toBe(`${baseComment}\n${expectedExtra}`)

    fireEvent.click(await screen.findByRole('button', { name: 'Push 2 waivers to Greenwave' }))

    await waitFor(() => {
      const expectedParams = new URLSearchParams()
      expectedParams.append('testcase', 'suite.tier1.storage')
      expectedParams.append('testcase', 'suite.tier1.network')
      expectedParams.set('waiver_comment', expectedExtra)
      expect(postSpy).toHaveBeenCalledWith(
        `/results/job-1/push/greenwave?${expectedParams.toString()}`,
      )
    })
  })

  it('reduces checked testcases to failed_testcases on partial failure so retry never re-waives succeeded ones', async () => {
    postSpy
      .mockResolvedValueOnce({
        success: true,
        message: 'Partial failure',
        waived: 1,
        errors: ['suite.tier1.network: 502 Bad Gateway'],
        details: {
          waiver_ids: [501],
          waived_testcases: ['suite.tier1.storage'],
          failed_testcases: ['suite.tier1.network'],
        },
      } as never)
      .mockResolvedValueOnce({
        success: true,
        message: 'Retried waiver succeeded',
        waived: 1,
        details: { waiver_ids: [502] },
      } as never)

    const onDone = vi.fn()
    renderForm({ onDone })

    fireEvent.click(await screen.findByRole('button', { name: 'Push 2 waivers to Greenwave' }))

    await waitFor(() => {
      expect(screen.getByText('Some waivers failed to submit to Greenwave.')).toBeInTheDocument()
    })

    // Waived testcase is immediately locked as a Waived badge with no checkbox;
    // only the failed testcase remains selectable and checked, and no synthetic local comment is shown.
    expect(screen.queryByRole('button', { name: 'suite.tier1.storage' })).toBeNull()
    expect(screen.getByText('suite.tier1.storage')).toBeInTheDocument()
    expect(screen.getByText('Waived')).toBeInTheDocument()
    expect(screen.getByText('#501 by alice')).toBeInTheDocument()
    expect(screen.queryByTestId('greenwave-waived-comment')).toBeNull()
    expect(screen.getByRole('button', { name: 'suite.tier1.network' })).toHaveAttribute('aria-pressed', 'true')

    // Retry pushes ONLY the failed testcase
    fireEvent.click(screen.getByRole('button', { name: 'Push to Greenwave' }))

    await waitFor(() => {
      expect(postSpy).toHaveBeenLastCalledWith(
        '/results/job-1/push/greenwave?testcase=suite.tier1.network',
      )
    })
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Done' })).toHaveFocus()
    })
  })

  it('locks waived testcases after partial failure so Select all only selects remaining unwaived testcases', async () => {
    const threeTestcaseWaiver: WaiverConfig = {
      ...DEFAULT_WAIVER,
      testcases: ['suite.tier1.storage', 'suite.tier1.network', 'suite.tier1.compute'],
    }
    postSpy.mockResolvedValueOnce({
      success: false,
      message: 'Partial failure',
      waived: 1,
      errors: ['suite.tier1.network: 502', 'suite.tier1.compute: 502'],
      details: {
        waiver_ids: [601],
        waived_testcases: ['suite.tier1.storage'],
        failed_testcases: ['suite.tier1.network', 'suite.tier1.compute'],
      },
    } as never)

    renderForm({ waiver: threeTestcaseWaiver })

    fireEvent.click(await screen.findByRole('button', { name: 'Push 3 waivers to Greenwave' }))

    await waitFor(() => {
      expect(screen.getByText('Some waivers failed to submit to Greenwave.')).toBeInTheDocument()
    })

    // Waived testcase shows locked Waived badge with no checkbox button
    expect(screen.queryByRole('button', { name: 'suite.tier1.storage' })).toBeNull()
    expect(screen.getByText('suite.tier1.storage')).toBeInTheDocument()
    expect(screen.getByText('Waived')).toBeInTheDocument()
    expect(screen.getByText('#601 by alice')).toBeInTheDocument()

    // Clear then Select all only re-selects the 2 failed testcases, never the waived one
    expect(screen.getByText('(2 of 2 selected)')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }))
    expect(screen.getByText('(0 of 2 selected)')).toBeInTheDocument()
    expect(screen.getByLabelText(/additional comment/i)).toBeDisabled()
    expect(screen.getByRole('button', { name: 'suite.tier1.network' })).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByRole('button', { name: 'suite.tier1.compute' })).toHaveAttribute('aria-pressed', 'false')

    fireEvent.click(screen.getByRole('button', { name: 'Select all' }))
    expect(screen.getByText('(2 of 2 selected)')).toBeInTheDocument()
    expect(screen.getByLabelText(/additional comment/i)).toBeEnabled()
    expect(screen.getByRole('button', { name: 'suite.tier1.network' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'suite.tier1.compute' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.queryByRole('button', { name: 'suite.tier1.storage' })).toBeNull()
  })

  it('prevents concurrent duplicate submissions via useSubmitGuard', async () => {
    let resolvePush!: (val: ExporterPushResult) => void
    postSpy.mockReturnValueOnce(
      new Promise<ExporterPushResult>((resolve) => {
        resolvePush = resolve
      }) as never,
    )

    renderForm()
    const btn = await screen.findByRole('button', { name: 'Push 2 waivers to Greenwave' })
    fireEvent.click(btn)
    fireEvent.click(btn)

    expect(postSpy).toHaveBeenCalledTimes(1)
    expect(screen.getByLabelText(/additional comment/i)).toBeDisabled()

    resolvePush({ success: true, message: 'ok', waived: 2, details: { waiver_ids: [1, 2] } })
    await waitFor(() => {
      expect(screen.getByText('Submitted waivers to Greenwave.')).toBeInTheDocument()
    })
  })

  it('resets testcase selection and comment edits when switching jobId', async () => {
    const waiverA: WaiverConfig = {
      subject_type: 'product-build',
      subject_identifier: 'pkg-a-1.0',
      product_version: 'product-1.0',
      testcases: ['tc.a1', 'tc.a2'],
    }
    const waiverB: WaiverConfig = {
      subject_type: 'product-build',
      subject_identifier: 'pkg-b-2.0',
      product_version: 'product-2.0',
      testcases: ['tc.b1', 'tc.b2'],
    }

    const { rerender } = render(
      <ReportProvider>
        <Seed result={makeResult({ job_id: 'job-a' })} waiver={waiverA} reviews={DEFAULT_REVIEWS} />
        <GreenwavePushForm jobId="job-a" />
      </ReportProvider>,
    )

    // Uncheck tc.a1 and enter additional comment on job-a
    const tcA1 = await screen.findByRole('button', { name: 'tc.a1' })
    fireEvent.click(tcA1)
    fireEvent.change(screen.getByLabelText(/additional comment/i), { target: { value: 'Edited for A' } })
    expect(tcA1).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByLabelText(/additional comment/i)).toHaveValue('Edited for A')

    // Switch to job-b -> refetches status, all testcases checked and additional comment reset to empty
    rerender(
      <ReportProvider>
        <Seed result={makeResult({ job_id: 'job-b' })} waiver={waiverB} reviews={DEFAULT_REVIEWS} />
        <GreenwavePushForm jobId="job-b" />
      </ReportProvider>,
    )

    const tcB1 = await screen.findByRole('button', { name: 'tc.b1' })
    expect(tcB1).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'tc.b2' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByLabelText(/additional comment/i)).toHaveValue('')
    expect(screen.getByTestId('greenwave-admin-comment').textContent).toBe(
      'Reviewed by: bob.\nWaived by: alice.\nGenerated by RootCoz (AI).',
    )
    expect(getSpy).toHaveBeenCalledWith('/api/results/job-b/greenwave-status')
  })

  it('disables Push with a clear notice and skips status fetch when waiver metadata is missing', () => {
    renderForm({ waiver: null })
    expect(getSpy).not.toHaveBeenCalled()
    expect(screen.getByLabelText(/additional comment/i)).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeDisabled()
    expect(screen.getAllByText('No waiver metadata attached to this job.').length).toBeGreaterThan(0)
  })

  it('surfaces API error details and keeps form editable for retry', async () => {
    postSpy.mockRejectedValueOnce(
      new ApiError(422, 'Unprocessable Entity', { detail: 'WaiverDB rejected request' }),
    )
    renderForm({ footerActions: <button type="button">Cancel</button> })

    fireEvent.click(await screen.findByRole('button', { name: 'Push 2 waivers to Greenwave' }))

    await waitFor(() => {
      expect(screen.getByText('WaiverDB rejected request')).toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
  })

  it('keeps footerActions rendered in confirmation view when push succeeds without onDone', async () => {
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Waived 2 testcases',
      waived: 2,
      details: { waiver_ids: [701, 702], waived_testcases: DEFAULT_WAIVER.testcases },
    } as never)

    renderForm({ footerActions: <button type="button">Close</button> })

    fireEvent.click(await screen.findByRole('button', { name: 'Push 2 waivers to Greenwave' }))

    await waitFor(() => {
      expect(screen.getByText('Submitted waivers to Greenwave.')).toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: 'Close' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
  })

  it.each<{
    label: string
    failures: FailureAnalysis[]
    reviews: Record<string, ReviewState>
    allWaived: boolean
    expectNotice: boolean
    expectedCountPattern: RegExp | null
    expectedCommentPrefix: string | null
  }>([
    {
      label: 'pure single auto-reviewed failure',
      failures: [makeFailure('test-a')],
      reviews: {
        'test-a': { reviewed: true, username: 'rootcoz-ai', updated_at: '2026-01-01T00:00:00Z' },
      },
      allWaived: false,
      expectNotice: true,
      expectedCountPattern: null,
      expectedCommentPrefix: 'Reviewed by: Auto-reviewed by RootCoz.',
    },
    {
      label: 'pure multiple auto-reviewed failures',
      failures: [makeFailure('test-a'), makeFailure('test-b')],
      reviews: {
        'test-a': { reviewed: true, username: 'rootcoz-ai', updated_at: '2026-01-01T00:00:00Z' },
        'test-b': { reviewed: true, username: 'rootcoz-ai', updated_at: '2026-01-01T00:00:00Z' },
      },
      allWaived: false,
      expectNotice: true,
      expectedCountPattern: /\b2\b/,
      expectedCommentPrefix: 'Reviewed by: Auto-reviewed by RootCoz.',
    },
    {
      label: 'mixed human and auto-reviewed failures',
      failures: [makeFailure('test-a'), makeFailure('test-b')],
      reviews: {
        'test-a': { reviewed: true, username: 'rootcoz-ai', updated_at: '2026-01-01T00:00:00Z' },
        'test-b': { reviewed: true, username: 'bob', updated_at: '2026-01-01T00:00:00Z' },
      },
      allWaived: false,
      expectNotice: true,
      expectedCountPattern: /\b1\b.*\b2\b/,
      expectedCommentPrefix: 'Reviewed by: bob, Auto-reviewed by RootCoz.',
    },
    {
      label: 'pure human reviews omit auto-reviewed notice',
      failures: [makeFailure('test-a')],
      reviews: DEFAULT_REVIEWS,
      allWaived: false,
      expectNotice: false,
      expectedCountPattern: null,
      expectedCommentPrefix: 'Reviewed by: bob.',
    },
    {
      label: 'all testcases already waived omits auto-reviewed notice',
      failures: [makeFailure('test-a')],
      reviews: {
        'test-a': { reviewed: true, username: 'rootcoz-ai', updated_at: '2026-01-01T00:00:00Z' },
      },
      allWaived: true,
      expectNotice: false,
      expectedCountPattern: null,
      expectedCommentPrefix: null,
    },
  ])(
    'handles auto-reviewed status notice and comment preview: $label',
    async ({
      failures,
      reviews,
      allWaived,
      expectNotice,
      expectedCountPattern,
      expectedCommentPrefix,
    }) => {
      if (allWaived) {
        getSpy.mockResolvedValueOnce(
          makeStatusResponse(
            DEFAULT_WAIVER.testcases.map((tc, i) => ({
              testcase: tc,
              waived: true,
              waiver_id: i + 1,
              username: 'alice',
              timestamp: '2026-01-01T00:00:00Z',
              comment: 'already waived',
            })),
          ) as never,
        )
      }

      renderForm({
        result: makeResult({ failures }),
        reviews,
        capabilities: makeCapabilities(),
      })

      await waitFor(() => {
        expect(screen.queryByText('Checking existing waivers...')).toBeNull()
      })

      if (expectNotice) {
        const notice = screen.getByTestId('greenwave-auto-reviewed-notice')
        expect(notice).toHaveAttribute('role', 'status')
        expect(notice).toHaveTextContent(/auto-reviewed/i)
        if (expectedCountPattern) {
          expect(notice).toHaveTextContent(expectedCountPattern)
        }
      } else {
        expect(screen.queryByTestId('greenwave-auto-reviewed-notice')).toBeNull()
      }

      if (expectedCommentPrefix) {
        expect(screen.getByTestId('greenwave-admin-comment').textContent).toContain(
          expectedCommentPrefix,
        )
      }
    },
  )
})
