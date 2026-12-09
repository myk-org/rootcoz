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
import type { AnalysisResult, ChildJobAnalysis, ExporterInfo, FailureAnalysis, ReviewState } from '@/types'

/* ------------------------------------------------------------------ */
/*  Mocks / helpers                                                    */
/* ------------------------------------------------------------------ */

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

const REVIEWED: ReviewState = { reviewed: true, username: 'user', updated_at: '2025-01-01T00:00:00Z' }
const UNREVIEWED: ReviewState = { ...REVIEWED, reviewed: false }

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

function Injector({ exporters, failures, reviews, childJobName, childBuildNumber, childJobAnalyses }: {
  exporters: ExporterInfo[]
  failures?: FailureAnalysis[]
  reviews?: Record<string, ReviewState>
  childJobName?: string
  childBuildNumber?: number
  childJobAnalyses?: ChildJobAnalysis[]
}) {
  const dispatch = useReportDispatch()
  useEffect(() => {
    dispatch({ type: 'SET_EXPORTERS', payload: exporters })
    if (reviews || childJobAnalyses) {
      // The gate counts reviews over the report result, so it needs both.
      dispatch({
        type: 'SET_RESULT',
        payload: {
          result: {
            job_id: 'job-1',
            job_name: 'my-job',
            build_number: 42,
            failures: failures ?? FAILURES,
            child_job_analyses: childJobAnalyses,
          } as AnalysisResult,
          createdAt: '',
          completedAt: '',
          analysisStartedAt: '',
        },
      })
    }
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

function renderButton(opts: {
  exporters?: ExporterInfo[]
  reviews?: Record<string, ReviewState>
  childJobName?: string
  childBuildNumber?: number
  childJobAnalyses?: ChildJobAnalysis[]
} = {}) {
  return render(
    <ReportProvider>
      <Injector
        exporters={opts.exporters ?? EXPORTERS}
        reviews={opts.reviews}
        childJobName={opts.childJobName}
        childBuildNumber={opts.childBuildNumber}
        childJobAnalyses={opts.childJobAnalyses}
      />
    </ReportProvider>,
  )
}

async function openConfirmDialog() {
  fireEvent.click(screen.getByRole('button', { name: 'Push to Greenwave' }))
  await waitFor(() => {
    expect(screen.getByLabelText(/waiver comment/i)).toBeDefined()
  })
}

/** Two buttons carry the label while the dialog is open (the page-level ghost
 *  button behind the overlay and the form's submit) — the form's is last. */
function formPushButton(): HTMLButtonElement {
  return screen.getAllByRole('button', { name: 'Push to Greenwave' }).at(-1) as HTMLButtonElement
}

function fillForm({
  subject = 'my-nvr-1.0',
  testcase = 'cnv-qe.test',
  productVersion = 'v4.23.0',
  comment = 'known flake',
} = {}) {
  fireEvent.change(screen.getByLabelText(/subject identifier/i), { target: { value: subject } })
  fireEvent.change(screen.getByLabelText(/testcase/i), { target: { value: testcase } })
  fireEvent.change(screen.getByLabelText(/product version/i), { target: { value: productVersion } })
  fireEvent.change(screen.getByLabelText(/waiver comment/i), { target: { value: comment } })
}

beforeEach(() => {
  postSpy.mockReset()
  postSpy.mockResolvedValue({
    success: true,
    message: 'Waiver created',
    waived: 1,
    details: { waiver_ids: [101] },
  } as never)
})

describe('GreenwaveButton', () => {
  it('is not rendered when the greenwave exporter is not enabled', () => {
    renderButton({
      exporters: [{ name: 'reportportal', display_name: 'Report Portal', enabled: true }],
    })
    expect(screen.queryByRole('button', { name: /push to greenwave/i })).toBeNull()
  })

  it('is not rendered when the exporter is present but disabled', () => {
    renderButton({
      exporters: [{ name: 'greenwave', display_name: 'Greenwave', enabled: false }],
    })
    expect(screen.queryByRole('button', { name: /push to greenwave/i })).toBeNull()
  })

  it('is rendered when the greenwave exporter is enabled', () => {
    renderButton()
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeDefined()
  })

  it('is disabled with a hint when there are no failures to push', () => {
    render(
      <ReportProvider>
        <Injector exporters={EXPORTERS} failures={[]} />
      </ReportProvider>,
    )
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toHaveProperty('disabled', true)
  })

  it('is enabled when every failure is reviewed', () => {
    renderButton({ reviews: { 'test-a': REVIEWED, 'test-b': REVIEWED } })
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toHaveProperty('disabled', false)
  })

  it('disables the button and names the unreviewed gate — with no escape hatch to offer', async () => {
    renderButton({ reviews: { 'test-a': REVIEWED, 'test-b': UNREVIEWED } })

    const button = screen.getByRole('button', { name: 'Push to Greenwave' })
    expect(button).toHaveProperty('disabled', true)

    // Radix hangs the trigger on the wrapper span, as with the other exporters.
    await userEvent.hover(button.closest('span')!)
    const hint = await screen.findByTestId('greenwave-push-gate-hint')
    expect(hint.textContent).toBe('1 failure(s) not yet reviewed — review them before pushing')
    // Greenwave has no ALLOW_UNREVIEWED_PUSH setting to point admins at.
    expect(hint.textContent).not.toMatch(/admin|enable/i)
    expect(postSpy).not.toHaveBeenCalled()
  })

  it('blocks submit without rendering an approval checkbox and shows an inline reason when required fields are blank', async () => {
    renderButton()
    await openConfirmDialog()
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(screen.queryByText('I approve the waiver details above.')).toBeNull()
    expect(screen.getByLabelText('Waiver comment (optional)')).toHaveValue('')
    expect(
      screen.getByText(
        'Optional — see the WaiverDB comment preview below; any text you enter is appended to it.',
      ),
    ).toBeDefined()

    expect(formPushButton()).toHaveProperty('disabled', true)
    expect(
      screen.getByText('Fill in subject identifier, testcase, and product version to push.'),
    ).toBeDefined()
    expect(postSpy).not.toHaveBeenCalled()
  })

  it('enables push directly once required fields are filled even when optional waiver comment is empty and sends waiver_comment=', async () => {
    renderButton()
    await openConfirmDialog()
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(screen.queryByText('I approve the waiver details above.')).toBeNull()
    fillForm({
      subject: 'my-package-1.0',
      testcase: 'cnv.tc.1',
      productVersion: 'rhel-9',
      comment: '',
    })
    expect(formPushButton()).toHaveProperty('disabled', false)
    fireEvent.click(formPushButton())

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?subject_identifier=my-package-1.0&waiver_comment=&product_version=rhel-9&testcase=cnv.tc.1',
      )
    })
  })

  it('posts all 4 WaiverDB parameters when filled', async () => {
    renderButton()
    await openConfirmDialog()
    fillForm({
      subject: 'my-package-1.0',
      testcase: 'cnv.tc.1',
      productVersion: 'rhel-9',
      comment: 'known flake',
    })
    fireEvent.click(formPushButton())

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?subject_identifier=my-package-1.0&waiver_comment=known+flake&product_version=rhel-9&testcase=cnv.tc.1',
      )
    })
  })

  it('renders waived count and waiver IDs on a successful push, replaces Push/Cancel with Done, and closes on Done', async () => {
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Waiver created',
      waived: 1,
      details: { waiver_ids: [313835] },
    } as never)
    renderButton()
    await openConfirmDialog()
    fillForm()
    fireEvent.click(formPushButton())

    await waitFor(() => {
      expect(screen.getByText('Submitted waiver to Greenwave.')).toBeDefined()
    })
    expect(screen.getByText('Waived: 1')).toBeDefined()
    expect(screen.getByText('Waiver IDs: 313835')).toBeDefined()
    expect(screen.queryByText(/Pushed:/i)).toBeNull()

    const dialog = screen.getByRole('dialog')
    expect(dialog.querySelector('input')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Cancel' })).toBeNull()
    // Only the page-level trigger remains; the dialog's Push to Greenwave button is gone.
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
      message: 'Waivers created',
      waived: 3,
      details: {
        waiver_ids: [101, 102, 103],
        testcases: ['tc.one', 'tc.two', 'tc.three'],
        waived_testcases: ['tc.one', 'tc.two', 'tc.three'],
      },
    } as never)
    renderButton()
    await openConfirmDialog()

    fireEvent.change(screen.getByLabelText(/subject identifier/i), {
      target: { value: 'pkg-1.0' },
    })
    fireEvent.change(screen.getByLabelText(/product version/i), {
      target: { value: 'prod-1.0' },
    })
    const tcInput = screen.getByLabelText(/testcase/i)
    fireEvent.change(tcInput, { target: { value: 'tc.one' } })
    fireEvent.keyDown(tcInput, { key: 'Enter' })
    fireEvent.change(tcInput, { target: { value: 'tc.two' } })
    fireEvent.keyDown(tcInput, { key: 'Enter' })
    fireEvent.change(tcInput, { target: { value: 'tc.three' } })

    const pushButton = screen.getByRole('button', { name: 'Push 3 waivers to Greenwave' })
    fireEvent.click(pushButton)

    await waitFor(() =>
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?subject_identifier=pkg-1.0&waiver_comment=&product_version=prod-1.0&testcase=tc.one&testcase=tc.two&testcase=tc.three',
      ),
    )
    await waitFor(() => {
      expect(screen.getByText('Waived: 3')).toBeDefined()
    })
    expect(screen.getByText('Waiver IDs: 101, 102, 103')).toBeDefined()
    const doneButton = screen.getByRole('button', { name: 'Done' })
    expect(doneButton).toHaveFocus()
  })

  it('renders a no-op amber result when success=true and waived=0 and keeps Push and Cancel for retry', async () => {
    postSpy.mockResolvedValue({ success: true, message: 'No waivable failures', waived: 0 } as never)
    renderButton()
    await openConfirmDialog()
    fillForm()
    fireEvent.click(formPushButton())

    await waitFor(() => {
      expect(screen.getByText('No waiver was submitted to Greenwave.')).toBeDefined()
    })
    expect(screen.getByText('No waivable failures')).toBeDefined()
    expect(screen.queryByText(/Failed to submit waiver/)).toBeNull()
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
    } as never)
    renderButton()
    await openConfirmDialog()
    fillForm()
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
    await openConfirmDialog()
    fillForm()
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
    await openConfirmDialog()

    const pushBtn = formPushButton()
    const cancelBtn = screen.getByRole('button', { name: 'Cancel' })
    expect(pushBtn.parentElement).toBe(cancelBtn.parentElement)

    fireEvent.click(cancelBtn)
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull()
    })
  })

  it.each([
    {
      label: 'shows root-only scope note for root button on a mixed pipeline',
      childJobName: undefined,
      childBuildNumber: undefined,
      childJobAnalyses: [CHILD_JOB],
      expected: true,
    },
    {
      label: 'omits root-only scope note for a child-scoped button on a pipeline',
      childJobName: 'child-job',
      childBuildNumber: 7,
      childJobAnalyses: [CHILD_JOB],
      expected: false,
    },
    {
      label: 'omits root-only scope note when child_job_analyses is empty',
      childJobName: undefined,
      childBuildNumber: undefined,
      childJobAnalyses: [],
      expected: false,
    },
  ])('$label', async ({ childJobName, childBuildNumber, childJobAnalyses, expected }) => {
    renderButton({
      childJobName,
      childBuildNumber,
      childJobAnalyses,
      reviews: {
        'test-a': REVIEWED,
        'test-b': REVIEWED,
        [reviewKey('child-test', 'child-job', 7)]: REVIEWED,
      },
    })
    await openConfirmDialog()

    const note = screen.queryByText(GREENWAVE_ROOT_ONLY_SCOPE_NOTE)
    if (expected) {
      expect(note).toBeInTheDocument()
    } else {
      expect(note).toBeNull()
    }
  })
})
