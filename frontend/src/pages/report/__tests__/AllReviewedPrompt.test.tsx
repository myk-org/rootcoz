import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react'
import { useEffect, useImperativeHandle, forwardRef, createRef } from 'react'
import { AllReviewedPrompt } from '../AllReviewedPrompt'
import { useReportDispatch } from '@/pages/report/reportState'
import { ReportProvider } from '../ReportContext'
import { ApiError } from '@/lib/api'
import type { AnalysisResult, ChildJobAnalysis, ReviewState } from '@/types'

/* ------------------------------------------------------------------ */
/*  Mocks                                                              */
/* ------------------------------------------------------------------ */

const mockPost = vi.fn()

// Keep the real module (ApiError, extractApiDetail) so rejection-reason
// extraction is exercised exactly as in production; only api.post is mocked.
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      post: (...args: unknown[]) => mockPost(...args),
    },
  }
})

const mockAuth = {
  username: 'testuser',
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
}

vi.mock('@/lib/auth', () => ({
  useAuth: () => mockAuth,
}))

/* ------------------------------------------------------------------ */
/*  Helpers                                                            */
/* ------------------------------------------------------------------ */

const RP_PROMPT = 'All failures reviewed. Update Report Portal?'
const DD_PROMPT = 'All failures reviewed. Update Datadog?'
const BOTH_PROMPT = 'All failures reviewed. Update Report Portal and Datadog?'

function makeAnalysis(
  classification: string,
  affected: string[],
): AnalysisResult['failures'][number]['analysis'] {
  return {
    classification,
    pattern: '',
    affected_tests: affected,
    details: '',
    artifacts_evidence: '',
  }
}

function makeResult(overrides: Partial<AnalysisResult> = {}): AnalysisResult {
  return {
    job_id: 'job-1',
    job_name: 'test-job',
    build_number: 1,
    jenkins_url: null,
    status: 'completed',
    summary: 'Test summary',
    ai_provider: 'test',
    ai_model: 'test-model',
    failures: [
      {
        id: 'f-a',
        test_name: 'test-a',
        error: 'error-a',
        analysis: makeAnalysis('PRODUCT BUG', ['test-a']),
        error_signature: 'sig-a',
      },
      {
        id: 'f-b',
        test_name: 'test-b',
        error: 'error-b',
        analysis: makeAnalysis('CODE ISSUE', ['test-b']),
        error_signature: 'sig-b',
      },
    ],
    child_job_analyses: [],
    ...overrides,
  }
}

function makeReview(reviewed: boolean): ReviewState {
  return { reviewed, username: 'user', updated_at: '2025-01-01T00:00:00Z' }
}

function makeChildJob(overrides: Partial<ChildJobAnalysis> = {}): ChildJobAnalysis {
  return {
    id: 'child-1',
    job_name: 'child-job',
    build_number: 42,
    jenkins_url: null,
    summary: null,
    failures: [
      {
        id: 'f-child',
        test_name: 'child-test',
        error: 'err',
        analysis: makeAnalysis('CODE ISSUE', ['child-test']),
        error_signature: 'sig-c',
      },
    ],
    failed_children: [],
    note: null,
    ...overrides,
  }
}

/** A parent-only failure used by the child-scope rows. */
const PARENT_RESULT = makeResult({
  failures: [
    {
      id: 'f-parent',
      test_name: 'parent-test',
      error: 'err',
      analysis: makeAnalysis('PRODUCT BUG', ['parent-test']),
      error_signature: 'sig-p',
    },
  ],
  child_job_analyses: [makeChildJob()],
})

const ALL_REVIEWED = { 'test-a': makeReview(true), 'test-b': makeReview(true) }
const PARENT_AND_CHILD_REVIEWED = {
  'parent-test': makeReview(true),
  'child-job#42::child-test': makeReview(true),
}

/**
 * Helper that injects state into ReportContext, then renders AllReviewedPrompt.
 * Dispatches initial state, then allows further review updates via onMount callback.
 */
function Injector({
  jobId = 'job-1',
  result,
  reviews,
  reportportalAvailable,
  datadogAvailable,
  additionalReviews,
}: {
  jobId?: string
  result: AnalysisResult
  reviews: Record<string, ReviewState>
  reportportalAvailable: boolean
  datadogAvailable?: boolean
  additionalReviews?: Record<string, ReviewState>
}) {
  const dispatch = useReportDispatch()
  useEffect(() => {
    dispatch({
      type: 'SET_RESULT',
      payload: { result, createdAt: '', completedAt: '', analysisStartedAt: '' },
    })
    dispatch({ type: 'SET_REPORTPORTAL_AVAILABLE', payload: reportportalAvailable })
    dispatch({ type: 'SET_DATADOG_AVAILABLE', payload: datadogAvailable ?? false })
    dispatch({ type: 'SET_COMMENTS_AND_REVIEWS', payload: { comments: [], reviews } })
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // Dispatch additional reviews after a tick to simulate a real user action
  // (must happen in a separate render cycle from the initial data load)
  useEffect(() => {
    if (additionalReviews) {
      const id = setTimeout(() => {
        for (const [key, state] of Object.entries(additionalReviews)) {
          dispatch({ type: 'SET_REVIEW', payload: { key, state } })
        }
        // Fire event in a separate tick so React processes the SET_REVIEW state updates first
        setTimeout(() => window.dispatchEvent(new CustomEvent('rootcoz:review-changed', { detail: { jobId: 'job-1' } })), 0)
      }, 0)
      return () => clearTimeout(id)
    }
  }, [additionalReviews]) // eslint-disable-line react-hooks/exhaustive-deps

  return <AllReviewedPrompt jobId={jobId} />
}

function renderPrompt(opts: {
  jobId?: string
  result?: AnalysisResult
  reviews?: Record<string, ReviewState>
  reportportalAvailable?: boolean
  datadogAvailable?: boolean
  additionalReviews?: Record<string, ReviewState>
}) {
  return render(
    <ReportProvider>
      <Injector
        jobId={opts.jobId}
        result={opts.result ?? makeResult()}
        reviews={opts.reviews ?? {}}
        reportportalAvailable={opts.reportportalAvailable ?? true}
        datadogAvailable={opts.datadogAvailable}
        additionalReviews={opts.additionalReviews}
      />
    </ReportProvider>,
  )
}

/** Imperative handle exposed by DynamicInjector for dispatching reviews on demand. */
interface DynamicInjectorHandle {
  setReviews: (reviews: Record<string, ReviewState>) => void
}

const DynamicInjector = forwardRef<DynamicInjectorHandle, {
  result: AnalysisResult
  reviews: Record<string, ReviewState>
  reportportalAvailable: boolean
}>(function DynamicInjector({ result, reviews, reportportalAvailable }, ref) {
  const dispatch = useReportDispatch()
  useEffect(() => {
    dispatch({
      type: 'SET_RESULT',
      payload: { result, createdAt: '', completedAt: '', analysisStartedAt: '' },
    })
    dispatch({ type: 'SET_REPORTPORTAL_AVAILABLE', payload: reportportalAvailable })
    dispatch({ type: 'SET_COMMENTS_AND_REVIEWS', payload: { comments: [], reviews } })
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  useImperativeHandle(ref, () => ({
    setReviews(newReviews: Record<string, ReviewState>) {
      for (const [key, state] of Object.entries(newReviews)) {
        dispatch({ type: 'SET_REVIEW', payload: { key, state } })
      }
      window.dispatchEvent(new CustomEvent('rootcoz:review-changed', { detail: { jobId: 'job-1' } }))
    },
  }))

  return <AllReviewedPrompt jobId="job-1" />
})

/* ------------------------------------------------------------------ */
/*  Tests                                                              */
/* ------------------------------------------------------------------ */

beforeEach(() => {
  vi.clearAllMocks()
  mockPost.mockResolvedValue({})
  mockAuth.isOperator = true
})

describe('AllReviewedPrompt', () => {
  it('shows the dialog when all failures transition to reviewed, and dismisses on No without calling the API', async () => {
    renderPrompt({ additionalReviews: ALL_REVIEWED })

    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })

    fireEvent.click(screen.getByRole('button', { name: 'No' }))

    await waitFor(() => {
      expect(screen.queryByText(RP_PROMPT)).toBeNull()
    })
    expect(mockPost).not.toHaveBeenCalled()
  })

  // Negative-gating: every condition under which the dialog must NOT appear.
  const GATING_CASES: Array<{ name: string; opts: Parameters<typeof renderPrompt>[0]; absent: string[] }> = [
    {
      name: 'does not show dialog when reportportal is not available',
      opts: { reportportalAvailable: false, additionalReviews: ALL_REVIEWED },
      absent: [RP_PROMPT],
    },
    {
      name: 'does not show dialog when neither reportportal nor datadog is available',
      opts: { reportportalAvailable: false, datadogAvailable: false, additionalReviews: ALL_REVIEWED },
      absent: [RP_PROMPT, DD_PROMPT],
    },
    {
      name: 'does not show dialog when not all failures are reviewed',
      opts: { additionalReviews: { 'test-a': makeReview(true) } },
      absent: [RP_PROMPT],
    },
    {
      name: 'does not show dialog when no failures exist',
      opts: { result: makeResult({ failures: [], child_job_analyses: [] }) },
      absent: [RP_PROMPT],
    },
    {
      name: 'does not show dialog when report loads with all failures already reviewed',
      opts: { reviews: ALL_REVIEWED },
      absent: [RP_PROMPT],
    },
    {
      name: 'does not show dialog while a child job failure is still unreviewed',
      opts: { result: PARENT_RESULT, additionalReviews: { 'parent-test': makeReview(true) } },
      absent: [RP_PROMPT],
    },
  ]
  it.each(GATING_CASES)('$name', async ({ opts, absent }) => {
    renderPrompt(opts)

    // Wait a tick to ensure effects have run
    await new Promise((r) => setTimeout(r, 50))
    for (const text of absent) {
      expect(screen.queryByText(text)).toBeNull()
    }
  })

  // RBAC invariant: the prompt offers a bulk push, which non-operators must never see.
  it('does not show the dialog for non-operators even when all failures are reviewed', async () => {
    mockAuth.isOperator = false

    renderPrompt({ additionalReviews: ALL_REVIEWED })

    await new Promise((r) => setTimeout(r, 50))
    expect(screen.queryByText(RP_PROMPT)).toBeNull()
    expect(mockPost).not.toHaveBeenCalled()
  })

  // Confirm flows: which exporters are offered, and which scopes each push covers.
  it.each([
    {
      name: 'calls push-reportportal API on confirm',
      opts: { additionalReviews: ALL_REVIEWED },
      dialog: RP_PROMPT,
      calls: ['/results/job-1/push-reportportal'],
    } as const,
    {
      name: 'calls push datadog API on confirm when only datadog is available',
      opts: { reportportalAvailable: false, datadogAvailable: true, additionalReviews: ALL_REVIEWED },
      dialog: DD_PROMPT,
      calls: ['/results/job-1/push/datadog'],
    },
    {
      name: 'pushes to both reportportal and datadog when both are available',
      opts: { reportportalAvailable: true, datadogAvailable: true, additionalReviews: ALL_REVIEWED },
      dialog: BOTH_PROMPT,
      calls: ['/results/job-1/push-reportportal', '/results/job-1/push/datadog'],
    },
    {
      name: 'pushes the parent scope and each child scope when child jobs have failures',
      opts: { result: PARENT_RESULT, additionalReviews: PARENT_AND_CHILD_REVIEWED },
      dialog: RP_PROMPT,
      calls: [
        '/results/job-1/push-reportportal',
        '/results/job-1/push-reportportal?child_job_name=child-job&child_build_number=42',
      ],
    },
    {
      name: 'pushes only child scopes when failures exist only in child jobs',
      opts: {
        result: makeResult({ failures: [], child_job_analyses: [makeChildJob()] }),
        additionalReviews: { 'child-job#42::child-test': makeReview(true) },
      },
      dialog: RP_PROMPT,
      calls: ['/results/job-1/push-reportportal?child_job_name=child-job&child_build_number=42'],
    },
    {
      name: 'pushes child scopes to datadog too when both exporters are available',
      opts: {
        result: makeResult({ failures: [], child_job_analyses: [makeChildJob()] }),
        reportportalAvailable: true,
        datadogAvailable: true,
        additionalReviews: { 'child-job#42::child-test': makeReview(true) },
      },
      dialog: BOTH_PROMPT,
      calls: [
        '/results/job-1/push-reportportal?child_job_name=child-job&child_build_number=42',
        '/results/job-1/push/datadog?child_job_name=child-job&child_build_number=42',
      ],
    },
  ])('$name', async ({ opts, dialog, calls }) => {
    renderPrompt(opts)

    await waitFor(() => {
      expect(screen.getByText(dialog)).toBeDefined()
    })

    fireEvent.click(screen.getByRole('button', { name: 'Yes' }))

    await waitFor(() => {
      for (const url of calls) expect(mockPost).toHaveBeenCalledWith(url)
    })
    expect(mockPost).toHaveBeenCalledTimes(calls.length)
  })

  it('re-triggers dialog after cycle: all-reviewed → one unreviewed → all-reviewed', async () => {
    const injectorRef = createRef<DynamicInjectorHandle>()

    render(
      <ReportProvider>
        <DynamicInjector
          ref={injectorRef}
          result={makeResult()}
          reviews={{}}
          reportportalAvailable={true}
        />
      </ReportProvider>,
    )

    // Step 1: Mark all as reviewed → dialog should open
    await act(async () => {
      injectorRef.current!.setReviews(ALL_REVIEWED)
    })

    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })

    // Dismiss dialog
    fireEvent.click(screen.getByRole('button', { name: 'No' }))
    await waitFor(() => {
      expect(screen.queryByText(RP_PROMPT)).toBeNull()
    })

    // Step 2: Un-review one failure
    await act(async () => {
      injectorRef.current!.setReviews({
        'test-a': makeReview(false),
      })
    })

    await new Promise((r) => setTimeout(r, 50))
    expect(screen.queryByText(RP_PROMPT)).toBeNull()

    // Step 3: Mark all reviewed again → dialog should re-open
    await act(async () => {
      injectorRef.current!.setReviews(ALL_REVIEWED)
    })

    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })
  })

  it.each([
    {
      name: 'surfaces the rejection reason from the API error detail',
      rejection: new ApiError(403, 'Forbidden', { detail: 'Viewer role cannot push' }),
      expected: 'Viewer role cannot push',
    },
    {
      name: 'falls back to the error message when the API error has no detail',
      rejection: new Error('Network error'),
      expected: 'Network error',
    },
  ])('$name', async ({ rejection, expected }) => {
    mockPost.mockRejectedValueOnce(rejection)

    renderPrompt({ additionalReviews: ALL_REVIEWED })

    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })

    fireEvent.click(screen.getByRole('button', { name: 'Yes' }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toBeDefined()
    })
    expect(screen.getByRole('alert').textContent).toContain(expected)
    // Dialog stays open so the failure is not silently discarded
    expect(screen.getByText(RP_PROMPT)).toBeDefined()
  })

  it('treats unmatched Report Portal tests as a failure and keeps the dialog open', async () => {
    mockPost.mockResolvedValueOnce({
      pushed: 0,
      total: 2,
      unmatched: [
        'test-a (classification: UNKNOWN)',
        'test-b (classification: UNKNOWN)',
      ],
      errors: [],
      launch_id: null,
    })

    renderPrompt({ additionalReviews: ALL_REVIEWED })

    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })

    fireEvent.click(screen.getByRole('button', { name: 'Yes' }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toBeDefined()
    })
    const alert = screen.getByRole('alert')
    expect(alert.textContent).toContain(
      '2 test(s) have no classification to map to a Report Portal defect type',
    )
    // Nothing was pushed: there is no split to state, only the reason
    expect(alert.textContent).not.toContain('Pushed 0')
    // The old copy blamed Report Portal matching for an analysis problem
    expect(alert.textContent).not.toContain('could not be matched')
    // The offending entries (they name the classification) on a second line
    expect(screen.getByText(/test-a \(classification: UNKNOWN\)/)).toBeDefined()
    expect(screen.getByText(RP_PROMPT)).toBeDefined()
  })

  it('shows the pushed/skipped split for a partial push', async () => {
    mockPost.mockResolvedValueOnce({
      pushed: 3,
      total: 4,
      unmatched: ['test-c (classification: UNKNOWN)'],
      errors: [],
      launch_id: 7,
    })

    renderPrompt({ additionalReviews: ALL_REVIEWED })

    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })

    fireEvent.click(screen.getByRole('button', { name: 'Yes' }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toBeDefined()
    })
    const alert = screen.getByRole('alert')
    expect(alert.textContent).toContain('Pushed 3 · skipped 1')
    expect(alert.textContent).toContain(
      '1 test(s) have no classification to map to a Report Portal defect type',
    )
    expect(alert.textContent).not.toContain('could not be matched')
  })

  it('retries only the failed scope/exporter combinations', async () => {
    renderPrompt({
      reportportalAvailable: true,
      datadogAvailable: true,
      additionalReviews: ALL_REVIEWED,
    })

    await waitFor(() => {
      expect(screen.getByText(BOTH_PROMPT)).toBeDefined()
    })

    // First attempt: Report Portal succeeds, Datadog is rejected
    mockPost.mockResolvedValueOnce({ pushed: 2, unmatched: [], errors: [], launch_id: 5 })
    mockPost.mockRejectedValueOnce(
      new ApiError(502, 'Bad Gateway', { detail: 'Datadog unavailable' }),
    )

    fireEvent.click(screen.getByRole('button', { name: 'Yes' }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toBeDefined()
    })
    expect(mockPost).toHaveBeenCalledTimes(2)
    expect(mockPost).toHaveBeenNthCalledWith(1, '/results/job-1/push-reportportal')
    expect(mockPost).toHaveBeenNthCalledWith(2, '/results/job-1/push/datadog')
    expect(screen.getByRole('alert').textContent).toContain('Datadog unavailable')

    // Retry: only the failed Datadog push is re-sent
    mockPost.mockResolvedValueOnce({
      success: true,
      message: 'ok',
      pushed: 2,
      total: 2,
      errors: [],
      skipped: 0,
    })
    fireEvent.click(screen.getByRole('button', { name: 'Yes' }))

    await waitFor(() => {
      expect(screen.queryByText(BOTH_PROMPT)).toBeNull()
    })
    expect(mockPost).toHaveBeenCalledTimes(3)
    expect(mockPost).toHaveBeenNthCalledWith(3, '/results/job-1/push/datadog')
    expect(mockPost.mock.calls.filter((c) => c[0] === '/results/job-1/push-reportportal')).toHaveLength(1)
  })

  it('clears pushError when the dialog is closed and reopened', async () => {
    mockPost.mockRejectedValueOnce(
      new ApiError(403, 'Forbidden', { detail: 'push rejected' }),
    )

    renderPrompt({ additionalReviews: ALL_REVIEWED })

    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })

    fireEvent.click(screen.getByRole('button', { name: 'Yes' }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toBeDefined()
    })

    // Close via "No" — the error must be discarded
    fireEvent.click(screen.getByRole('button', { name: 'No' }))
    await waitFor(() => {
      expect(screen.queryByText(RP_PROMPT)).toBeNull()
    })

    // Re-trigger the dialog — the old red message must not reappear
    await act(async () => {
      window.dispatchEvent(new CustomEvent('rootcoz:review-changed', { detail: { jobId: 'job-1' } }))
    })
    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('does not set pushError when a push completes after the job changed', async () => {
    const views = renderPrompt({
      jobId: 'job-1',
      additionalReviews: ALL_REVIEWED,
    })

    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })

    let rejectPush!: (err: unknown) => void
    mockPost.mockImplementationOnce(
      () => new Promise((_resolve, reject) => { rejectPush = reject }),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Yes' }))

    // Navigate to another job while the push is still in flight
    views.rerender(
      <ReportProvider>
        <Injector
          jobId="job-2"
          result={makeResult()}
          reviews={{}}
          reportportalAvailable={true}
        />
      </ReportProvider>,
    )
    await waitFor(() => {
      expect(screen.queryByText(RP_PROMPT)).toBeNull()
    })

    // The stale job-1 push now fails — it must not write state
    await act(async () => {
      rejectPush(new ApiError(403, 'Forbidden', { detail: 'old job failure' }))
    })
    await new Promise((r) => setTimeout(r, 50))

    // job-2's reviews are all set — open its dialog via the event
    await act(async () => {
      window.dispatchEvent(new CustomEvent('rootcoz:review-changed', { detail: { jobId: 'job-2' } }))
    })
    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('pushes duplicate child scopes only once', async () => {
    const dupChild = (): ChildJobAnalysis =>
      makeChildJob({ job_name: 'dup-job', build_number: 7 })

    renderPrompt({
      result: makeResult({
        failures: [],
        child_job_analyses: [
          dupChild(),
          makeChildJob({
            job_name: 'other-job',
            build_number: 8,
            failed_children: [dupChild()],
          }),
        ],
      }),
      additionalReviews: {
        'dup-job#7::child-test': makeReview(true),
        'other-job#8::child-test': makeReview(true),
      },
    })

    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })

    fireEvent.click(screen.getByRole('button', { name: 'Yes' }))

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledTimes(2)
    })
    expect(mockPost).toHaveBeenCalledWith(
      '/results/job-1/push-reportportal?child_job_name=dup-job&child_build_number=7',
    )
    expect(mockPost).toHaveBeenCalledWith(
      '/results/job-1/push-reportportal?child_job_name=other-job&child_build_number=8',
    )
    expect(
      mockPost.mock.calls.filter(
        (c) => c[0] === '/results/job-1/push-reportportal?child_job_name=dup-job&child_build_number=7',
      ),
    ).toHaveLength(1)
  })

  it('surfaces failed (success=false) push responses and keeps the dialog open', async () => {
    mockPost.mockResolvedValueOnce({
      success: false,
      message: 'Datadog API key rejected',
      pushed: 0,
      total: 0,
      errors: [],
      skipped: 0,
    })

    renderPrompt({
      reportportalAvailable: false,
      datadogAvailable: true,
      additionalReviews: ALL_REVIEWED,
    })

    await waitFor(() => {
      expect(screen.getByText(DD_PROMPT)).toBeDefined()
    })

    fireEvent.click(screen.getByRole('button', { name: 'Yes' }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toBeDefined()
    })
    expect(screen.getByRole('alert').textContent).toContain('Datadog API key rejected')
    expect(screen.getByText(DD_PROMPT)).toBeDefined()
  })

  it('closes the dialog only when all pushes succeed', async () => {
    renderPrompt({ additionalReviews: ALL_REVIEWED })

    await waitFor(() => {
      expect(screen.getByText(RP_PROMPT)).toBeDefined()
    })

    fireEvent.click(screen.getByRole('button', { name: 'Yes' }))

    await waitFor(() => {
      expect(screen.queryByText(RP_PROMPT)).toBeNull()
    })
    expect(screen.queryByRole('alert')).toBeNull()
  })
})
