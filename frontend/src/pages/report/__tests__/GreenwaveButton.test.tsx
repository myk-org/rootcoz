import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useEffect } from 'react'
import { api, ApiError } from '@/lib/api'
import { GreenwaveButton } from '../GreenwaveButton'
import { GREENWAVE_ROOT_ONLY_SCOPE_NOTE } from '../greenwavePushState'
import { reviewKey } from '@/lib/reviewKey'
import { useReportDispatch } from '@/pages/report/reportState'
import { ReportProvider } from '../ReportContext'
import type {
  AnalysisResult,
  ChildJobAnalysis,
  ExporterInfo,
  FailureAnalysis,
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

const EXPORTERS: ExporterInfo[] = [
  { name: 'reportportal', display_name: 'Report Portal', enabled: true },
  { name: 'greenwave', display_name: 'Greenwave', enabled: true },
]

const DISABLED_EXPORTERS: ExporterInfo[] = [
  { name: 'greenwave', display_name: 'Greenwave', enabled: false },
]

const SAMPLE_WAIVER: WaiverConfig = {
  subject_type: 'product-build',
  subject_identifier: 'my-package-1.0.0-1',
  product_version: 'product-1.0',
  testcases: ['suite.tc.1'],
}

const MULTI_WAIVER: WaiverConfig = {
  subject_type: 'product-build',
  subject_identifier: 'my-package-1.0.0-1',
  product_version: 'product-1.0',
  testcases: ['tc.one', 'tc.two', 'tc.three'],
}

function makeFailure(classification: string, testName: string): FailureAnalysis {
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
  } as FailureAnalysis
}

const FAILURES = [makeFailure('PRODUCT BUG', 'test-a'), makeFailure('CODE ISSUE', 'test-b')]

const REVIEWED: ReviewState = { reviewed: true, username: 'bob', updated_at: '2025-01-01T00:00:00Z' }
const UNREVIEWED: ReviewState = { ...REVIEWED, reviewed: false }

const ALL_REVIEWED = {
  [reviewKey('test-a')]: REVIEWED,
  [reviewKey('test-b')]: REVIEWED,
}

const CHILD_JOB: ChildJobAnalysis = {
  id: 'child-1',
  job_name: 'child-job',
  build_number: 7,
  jenkins_url: null,
  summary: null,
  failures: [makeFailure('PRODUCT BUG', 'child-test')],
  failed_children: [],
  note: null,
}

function Injector({
  exporters,
  failures,
  reviews,
  waiver,
  childJobName,
  childBuildNumber,
  childJobAnalyses,
}: {
  exporters: ExporterInfo[]
  failures?: FailureAnalysis[]
  reviews?: Record<string, ReviewState>
  waiver?: WaiverConfig | null
  childJobName?: string
  childBuildNumber?: number
  childJobAnalyses?: ChildJobAnalysis[]
}) {
  const dispatch = useReportDispatch()
  useEffect(() => {
    dispatch({ type: 'SET_EXPORTERS', payload: exporters })
    dispatch({
      type: 'SET_RESULT',
      payload: {
        result: {
          job_id: 'job-1',
          job_name: 'my-job',
          build_number: 42,
          failures: failures ?? FAILURES,
          child_job_analyses: childJobAnalyses ?? [],
        } as AnalysisResult,
        waiver: waiver ?? null,
        createdAt: '',
        completedAt: '',
        analysisStartedAt: '',
      },
    })
    if (reviews) {
      dispatch({ type: 'SET_COMMENTS_AND_REVIEWS', payload: { comments: [], reviews } })
    }
  }, []) // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <GreenwaveButton
      jobId="job-1"
      childJobName={childJobName}
      childBuildNumber={childBuildNumber}
      failures={failures ?? FAILURES}
    />
  )
}

function renderButton(
  opts: {
    exporters?: ExporterInfo[]
    failures?: FailureAnalysis[]
    reviews?: Record<string, ReviewState>
    waiver?: WaiverConfig | null
    childJobName?: string
    childBuildNumber?: number
    childJobAnalyses?: ChildJobAnalysis[]
  } = {},
) {
  return render(
    <ReportProvider>
      <Injector
        exporters={opts.exporters ?? EXPORTERS}
        failures={opts.failures}
        reviews={opts.reviews ?? ALL_REVIEWED}
        waiver={opts.waiver === undefined ? SAMPLE_WAIVER : opts.waiver}
        childJobName={opts.childJobName}
        childBuildNumber={opts.childBuildNumber}
        childJobAnalyses={opts.childJobAnalyses}
      />
    </ReportProvider>,
  )
}

async function openDialog() {
  fireEvent.click(screen.getByRole('button', { name: 'Push to Greenwave' }))
  await waitFor(() => {
    expect(screen.getByTestId('greenwave-admin-comment')).toBeDefined()
    expect(screen.queryByText('Checking existing waivers...')).toBeNull()
  })
}

function formPushButton(): HTMLButtonElement {
  return screen.getAllByRole('button', { name: /push.*to greenwave/i }).at(-1) as HTMLButtonElement
}

beforeEach(() => {
  getSpy.mockReset()
  postSpy.mockReset()
  getSpy.mockResolvedValue({
    job_id: 'job-1',
    subject_type: SAMPLE_WAIVER.subject_type,
    subject_identifier: SAMPLE_WAIVER.subject_identifier,
    product_version: SAMPLE_WAIVER.product_version,
    testcases: [],
  } as never)
})

describe('GreenwaveButton', () => {
  it('is hidden when Greenwave is not enabled and no waiver metadata is attached', () => {
    renderButton({ exporters: [], waiver: null })
    expect(screen.queryByRole('button', { name: /push to greenwave/i })).toBeNull()
  })

  it('is hidden when Greenwave is disabled and no waiver metadata is attached', () => {
    renderButton({ exporters: DISABLED_EXPORTERS, waiver: null })
    expect(screen.queryByRole('button', { name: /push to greenwave/i })).toBeNull()
  })

  it('is hidden when Greenwave is disabled even if waiver metadata is attached', () => {
    renderButton({ exporters: DISABLED_EXPORTERS, waiver: SAMPLE_WAIVER })
    expect(screen.queryByRole('button', { name: /push to greenwave/i })).not.toBeInTheDocument()
  })

  it('renders disabled with missing waiver tooltip when Greenwave is enabled but no waiver metadata is attached', async () => {
    const user = userEvent.setup()
    renderButton({ exporters: EXPORTERS, waiver: null })
    const button = screen.getByRole('button', { name: 'Push to Greenwave' })
    expect(button).toHaveProperty('disabled', true)

    await user.hover(button.parentElement!)
    const tooltips = await screen.findAllByText('No waiver metadata attached to this job')
    expect(tooltips.length).toBeGreaterThan(0)
  })

  it('is disabled with a hint when serverEnabled && hasWaiver but there are no failures to push', async () => {
    const user = userEvent.setup()
    renderButton({ exporters: EXPORTERS, waiver: SAMPLE_WAIVER, failures: [], reviews: {} })
    const button = screen.getByRole('button', { name: 'Push to Greenwave' })
    expect(button).toHaveProperty('disabled', true)

    await user.hover(button.parentElement!)
    const tooltips = await screen.findAllByText('No failures to push')
    expect(tooltips.length).toBeGreaterThan(0)
  })

  it('is enabled when serverEnabled, hasWaiver, hasFailures, and every failure is reviewed', () => {
    renderButton()
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toHaveProperty('disabled', false)
  })

  it('disables the button and names the unreviewed gate when any failure is unreviewed', async () => {
    const user = userEvent.setup()
    renderButton({
      reviews: { [reviewKey('test-a')]: REVIEWED, [reviewKey('test-b')]: UNREVIEWED },
    })
    const button = screen.getByRole('button', { name: 'Push to Greenwave' })
    expect(button).toHaveProperty('disabled', true)

    await user.hover(button.parentElement!)
    const hint = await screen.findByTestId('greenwave-push-gate-hint')
    expect(hint.textContent).toBe('1 failure(s) not yet reviewed — review them before pushing')
    expect(hint.textContent).not.toMatch(/admin|enable/i)
    expect(postSpy).not.toHaveBeenCalled()
  })

  it('pushes selected testcase with read-only admin comment preview directly from the dialog', async () => {
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Waiver submitted',
      waived: 1,
      details: { waiver_ids: [313835] },
    } as never)

    renderButton()
    await openDialog()

    const adminComment = screen.getByTestId('greenwave-admin-comment')
    expect(adminComment.textContent).toBe(
      'Reviewed by: bob.\nWaived by: alice.\nGenerated by RootCoz (AI).',
    )
    expect(screen.getByLabelText(/additional comment/i)).toHaveValue('')
    expect(formPushButton()).toHaveProperty('disabled', false)

    fireEvent.click(formPushButton())

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?testcase=suite.tc.1',
      )
    })

    await waitFor(() => {
      expect(screen.getByText('Submitted waiver to Greenwave.')).toBeDefined()
    })
    expect(screen.getByText('Waived: 1')).toBeDefined()
    expect(screen.getByText('Waiver IDs: 313835')).toBeDefined()
    expect(screen.queryByRole('button', { name: 'Cancel' })).toBeNull()
    expect(screen.queryAllByRole('button', { name: 'Push to Greenwave' })).toHaveLength(0)

    const doneButton = screen.getByRole('button', { name: 'Done' })
    expect(doneButton).toHaveFocus()

    fireEvent.click(doneButton)
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull()
    })
  })

  it('supports multi-waiver push from the dialog with Push N waivers label and auto-focused Done button', async () => {
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Submitted 3 waivers',
      waived: 3,
      details: { waiver_ids: [101, 102, 103] },
    } as never)

    renderButton({ waiver: MULTI_WAIVER })
    await openDialog()

    const pushButton = screen.getByRole('button', { name: 'Push 3 waivers to Greenwave' })
    expect(pushButton).toHaveProperty('disabled', false)
    fireEvent.click(pushButton)

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?testcase=tc.one&testcase=tc.two&testcase=tc.three',
      )
    })
    await waitFor(() => {
      expect(screen.getByText('Waived: 3')).toBeDefined()
    })
    expect(screen.getByText('Waiver IDs: 101, 102, 103')).toBeDefined()
    expect(screen.getByRole('button', { name: 'Done' })).toHaveFocus()
  })

  it('renders a no-op amber result when success=true and waived=0 and keeps Push and Cancel for retry', async () => {
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'No waivable failures',
      waived: 0,
    } as never)

    renderButton()
    await openDialog()
    fireEvent.click(formPushButton())

    await waitFor(() => {
      expect(screen.getByText('No waiver was submitted to Greenwave.')).toBeDefined()
    })
    expect(screen.getByText('No waivable failures')).toBeDefined()
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeDefined()
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDefined()
    expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
  })

  it('keeps Push and Cancel visible when a push returns partial errors', async () => {
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Partial waiver',
      waived: 1,
      errors: ['second waiver rejected'],
      details: { waiver_ids: [101], waived_testcases: ['tc.one'], failed_testcases: ['tc.two'] },
    } as never)

    renderButton({ waiver: { ...MULTI_WAIVER, testcases: ['tc.one', 'tc.two'] } })
    await openDialog()
    fireEvent.click(formPushButton())

    await waitFor(() => {
      expect(screen.getByText('Some waivers failed to submit to Greenwave.')).toBeDefined()
    })
    expect(screen.getByText('second waiver rejected')).toBeDefined()
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeDefined()
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDefined()
    expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
  })

  it('renders the server detail message on a 422 error and keeps Push and Cancel for retry', async () => {
    postSpy.mockRejectedValueOnce(
      new ApiError(422, 'Unprocessable Entity', { detail: 'testcase is required' }),
    )

    renderButton()
    await openDialog()
    fireEvent.click(formPushButton())

    await waitFor(() => {
      expect(screen.getByText('Failed to submit waiver to Greenwave.')).toBeDefined()
    })
    expect(screen.getByText('testcase is required')).toBeDefined()
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeDefined()
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDefined()
    expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
  })

  it('renders Cancel beside Push to Greenwave in the pinned footer and closes on Cancel', async () => {
    renderButton()
    await openDialog()

    const pushBtn = formPushButton()
    const cancelBtn = screen.getByRole('button', { name: 'Cancel' })
    expect(pushBtn.parentElement).toBe(cancelBtn.parentElement)

    fireEvent.click(cancelBtn)
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull()
    })
  })

  it.each([
    { label: 'root of a mixed pipeline', childJobName: undefined, childBuildNumber: undefined, expectNote: true },
    { label: 'non-pipeline job', childJobName: undefined, childBuildNumber: undefined, expectNote: false },
    { label: 'child job row', childJobName: 'child-job', childBuildNumber: 7, expectNote: false },
  ])('root-only scope note for $label', async ({ childJobName, childBuildNumber, expectNote }) => {
    const childJobAnalyses = expectNote || childJobName ? [CHILD_JOB] : []
    const reviews = childJobName
      ? { [reviewKey('child-test', 'child-job', 7)]: REVIEWED }
      : { ...ALL_REVIEWED, [reviewKey('child-test', 'child-job', 7)]: REVIEWED }
    renderButton({
      childJobName,
      childBuildNumber,
      childJobAnalyses,
      failures: childJobName ? CHILD_JOB.failures : FAILURES,
      reviews,
    })
    await openDialog()

    const note = screen.queryByText(GREENWAVE_ROOT_ONLY_SCOPE_NOTE)
    if (expectNote) {
      expect(note).toBeInTheDocument()
    } else {
      expect(note).toBeNull()
    }
  })
})
