import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { api, ApiError } from '@/lib/api'
import { StateCtx, initialState, type ReportState } from '../reportState'
import { GreenwavePushForm } from '../GreenwavePushForm'
import type { AnalysisResult, Capabilities, ExporterPushResult, FailureAnalysis, JobMetadata } from '@/types'

/* ------------------------------------------------------------------ */
/*  Mocks / helpers                                                    */
/* ------------------------------------------------------------------ */

const postSpy = vi.spyOn(api, 'post')

let mockUsername = 'alice'

vi.mock('@/lib/auth', () => ({
  useAuth: () => ({
    username: mockUsername,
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

function renderForm(opts: { onPushed?: (res: ExporterPushResult | null) => void } = {}) {
  return render(<GreenwavePushForm jobId="job-1" onPushed={opts.onPushed} />)
}

function makeReportState(overrides: Partial<ReportState> = {}): ReportState {
  return { ...initialState, ...overrides }
}

function makeFailure(testName: string): FailureAnalysis {
  return {
    id: `f-${testName}`,
    test_name: testName,
    error: 'err',
    analysis: {
      classification: 'PRODUCT BUG',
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
    job_name: 'cnv-e2e-tier2',
    build_number: 42,
    jenkins_url: null,
    status: 'completed',
    summary: '',
    ai_provider: 'claude',
    ai_model: 'sonnet',
    failures: [makeFailure('test-a')],
    child_job_analyses: [],
    ...overrides,
  }
}

function makeCapabilities(overrides: Partial<Capabilities> = {}): Capabilities {
  return {
    github_issues_enabled: false,
    jira_issues_enabled: false,
    issue_attachments: {} as Capabilities['issue_attachments'],
    ...overrides,
  }
}

function fillAllFields({
  subject = 'hco-bundle-registry-container-v4.23.0.rhel9-146',
  testcase = 'cnv-qe.product-build.tier-2.test-storage',
  productVersion = 'hco-bundle-registry-container-v4.23.0',
  comment = 'Known flake tracked in OCPBUGS-1234',
} = {}) {
  fireEvent.change(screen.getByLabelText(/subject identifier/i), { target: { value: subject } })
  fireEvent.change(screen.getByLabelText(/testcase/i), { target: { value: testcase } })
  fireEvent.change(screen.getByLabelText(/product version/i), { target: { value: productVersion } })
  fireEvent.change(screen.getByLabelText(/waiver comment/i), { target: { value: comment } })
}

function approve() {
  fireEvent.click(screen.getByRole('checkbox'))
}

function readyToPush(overrides?: Parameters<typeof fillAllFields>[0]) {
  fillAllFields(overrides)
  approve()
}

beforeEach(() => {
  mockUsername = 'alice'
  postSpy.mockReset()
  postSpy.mockResolvedValue({
    success: true,
    message: 'Waiver submitted',
    waived: 1,
    details: { waiver_ids: [42] },
  } as never)
})

describe('GreenwavePushForm', () => {
  it('renders all 4 required fields empty outside ReportProvider with live comment preview and no redundant echo box', () => {
    renderForm()

    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('')
    expect(screen.getByLabelText('Waiver comment (required)')).toHaveValue('')

    expect(screen.queryByText(/optional/i)).toBeNull()
    expect(screen.queryByText(/server default/i)).toBeNull()
    expect(screen.queryByText(/ResultsDB/i)).toBeNull()

    // Redundant monospace echo box for the other 3 fields is NOT rendered
    expect(screen.queryByText(/^Subject identifier:/i)).toBeNull()
    expect(screen.queryByText(/^Testcase:/i)).toBeNull()
    expect(screen.queryByText(/^Product version:/i)).toBeNull()
    expect(screen.queryByText(/^Comment:/i)).toBeNull()

    expect(screen.getByText('WaiverDB comment preview')).toBeDefined()
    expect(screen.getByTestId('greenwave-comment-preview')).toHaveTextContent(
      'alice: <comment> — rootcoz: UNCLASSIFIED, reviewed by <reviewer>',
    )
    expect(screen.getByText('I approve the waiver details above.')).toBeDefined()
  })

  it('renders live composed WaiverDB comment preview with username, classifications, reviewers, and updates while typing', () => {
    mockUsername = 'rnetser'
    const state = makeReportState({
      result: makeResult({
        failures: [makeFailure('test-a'), makeFailure('test-b')],
      }),
      classifications: {
        'test-b': 'INFRASTRUCTURE',
      },
      reviews: {
        'test-a': { reviewed: true, username: 'dana', updated_at: '2025-01-01T00:00:00Z' },
        'test-b': { reviewed: true, username: 'rootcoz-ai', updated_at: '2025-01-01T00:00:00Z' },
      },
      greenwaveTagVars: {
        tag: 'v4.23.0.rhel9-146',
        release: '4.23',
      },
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{tag}',
          testcase: 'cnv-qe.test',
          product_version: 'cnv-{release}',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    // greenwaveTagVars populated subject_identifier & product_version
    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue(
      'hco-bundle-registry-container-v4.23.0.rhel9-146',
    )
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('cnv-4.23')

    const preview = screen.getByTestId('greenwave-comment-preview')
    expect(preview).toHaveTextContent(
      'rnetser: Reviewed in RootCoz (cnv-e2e-tier2 #42) — rootcoz: PRODUCT BUG, INFRASTRUCTURE, reviewed by dana',
    )
    // Preview must not echo subject_identifier, testcase, or product_version
    expect(preview.textContent).not.toContain('hco-bundle-registry-container-v4.23.0.rhel9-146')
    expect(preview.textContent).not.toContain('cnv-qe.test')
    expect(preview.textContent).not.toContain('cnv-4.23')

    // Typing in Waiver comment updates preview live
    fireEvent.change(screen.getByLabelText(/waiver comment/i), {
      target: { value: 'Known flake\nin CNV-999' },
    })
    expect(preview).toHaveTextContent(
      'rnetser: Known flake in CNV-999 — rootcoz: PRODUCT BUG, INFRASTRUCTURE, reviewed by dana',
    )
  })

  it('pre-fills editable defaults from report context and server templates on mount', () => {
    const metadata: JobMetadata = {
      job_name: 'cnv-e2e-tier2',
      team: 'cnv-qe',
      tier: 'tier-2',
      version: '4.18',
      labels: [],
    }
    const state = makeReportState({
      result: makeResult(),
      metadata,
      capabilities: makeCapabilities({
        public_base_url: 'https://rootcoz.example.com',
        greenwave_defaults: {
          subject_identifier: 'hco-{version}-{build_number}',
          testcase: '{team}.{tier}.{job_name}',
          product_version: 'ocp-{version}',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('hco-4.18-42')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('cnv-qe.tier-2.cnv-e2e-tier2')
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('ocp-4.18')
    expect(screen.getByLabelText('Waiver comment (required)')).toHaveValue(
      'Reviewed in RootCoz: https://rootcoz.example.com/results/job-1',
    )

    // Approval still gates submission even when all 4 fields are pre-filled
    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })
    expect(pushButton).toHaveProperty('disabled', true)
    expect(screen.getByText('Approve the waiver details above to push.')).toBeDefined()

    approve()
    expect(pushButton).toHaveProperty('disabled', false)
  })

  it('preserves user edits (including cleared fields) when report context updates later', () => {
    const initial = makeReportState({
      result: makeResult(),
      metadata: null,
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'initial-{build_number}',
          testcase: 'initial.testcase',
          product_version: 'ocp-{version}',
          waiver_comment: '',
        },
      }),
    })

    const { rerender } = render(
      <StateCtx.Provider value={initial}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    // Unresolved {version} fails closed to '', while resolved templates & comment auto-fill
    expect(screen.getByLabelText(/subject identifier/i)).toHaveValue('initial-42')
    expect(screen.getByLabelText(/testcase/i)).toHaveValue('initial.testcase')
    expect(screen.getByLabelText(/product version/i)).toHaveValue('')
    expect(screen.getByLabelText(/waiver comment/i)).toHaveValue(
      'Reviewed in RootCoz (cnv-e2e-tier2 #42)',
    )

    // User customizes subject and intentionally clears testcase
    fireEvent.change(screen.getByLabelText(/subject identifier/i), {
      target: { value: 'custom-nvr-999' },
    })
    fireEvent.change(screen.getByLabelText(/testcase/i), { target: { value: '' } })

    // Context updates later with metadata + capabilities + trackedIn
    const updated = makeReportState({
      result: makeResult(),
      metadata: {
        job_name: 'cnv-e2e-tier2',
        team: 'cnv-qe',
        tier: 'tier-2',
        version: '4.19',
        labels: [],
      },
      trackedIn: {
        'test-a': [
          {
            id: 1,
            tracked_in_url: 'https://issues.redhat.com/browse/CNV-555',
            tracked_in_type: 'jira',
            tracked_in_by: 'alice',
          },
        ],
      },
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'server-template-{build_number}',
          testcase: 'server.testcase',
          product_version: 'ocp-{version}',
          waiver_comment: '',
        },
      }),
    })

    rerender(
      <StateCtx.Provider value={updated}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    // User-edited and user-cleared fields are NEVER overwritten
    expect(screen.getByLabelText(/subject identifier/i)).toHaveValue('custom-nvr-999')
    expect(screen.getByLabelText(/testcase/i)).toHaveValue('')

    // Untouched fields pick up the updated defaults
    expect(screen.getByLabelText(/product version/i)).toHaveValue('ocp-4.19')
    expect(screen.getByLabelText(/waiver comment/i)).toHaveValue(
      'Tracked in https://issues.redhat.com/browse/CNV-555',
    )
  })

  it('disables push and names the missing field when a pre-filled field is cleared', () => {
    const state = makeReportState({
      result: makeResult(),
      metadata: {
        job_name: 'cnv-e2e-tier2',
        team: null,
        tier: null,
        version: '4.18',
        labels: [],
      },
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'hco-{version}-{build_number}',
          testcase: 'ci.{job_name}',
          product_version: 'ocp-{version}',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })
    approve()
    expect(pushButton).toHaveProperty('disabled', false)

    fireEvent.change(screen.getByLabelText(/product version/i), { target: { value: '' } })
    expect(pushButton).toHaveProperty('disabled', true)
    expect(screen.getByText('Fill in product version to push.')).toBeDefined()
  })

  it('pre-fills child metadata dimensions on child-scoped form instead of parent metadata', () => {
    const state = makeReportState({
      result: makeResult({ job_name: 'parent-pipeline', build_number: 10 }),
      metadata: {
        job_name: 'parent-pipeline',
        version: '4.20',
        team: 'core',
        tier: 'tier-1',
        labels: [],
      },
      childMetadata: {
        'child-storage': {
          job_name: 'child-storage',
          version: '4.21',
          team: 'storage',
          tier: 'tier-2',
          labels: [],
        },
      },
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: '{team}-{version}-{build_number}',
          testcase: '{team}.{tier}.{job_name}',
          product_version: 'ocp-{version}',
          waiver_comment: 'Waived {team} {tier} {version}',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" childJobName="child-storage" childBuildNumber={7} />
      </StateCtx.Provider>,
    )

    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('storage-4.21-7')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('storage.tier-2.child-storage')
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('ocp-4.21')
    expect(screen.getByLabelText('Waiver comment (required)')).toHaveValue('Waived storage tier-2 4.21')
  })

  it('falls back to parent metadata when child metadata is absent or label-only, and does not merge partial child metadata', () => {
    const parentMetadata: JobMetadata = {
      job_name: 'parent-pipeline',
      version: '4.20',
      team: 'core',
      tier: 'tier-1',
      labels: [],
    }
    const capabilities = makeCapabilities({
      greenwave_defaults: {
        subject_identifier: '{team}-{version}-{build_number}',
        testcase: '{team}.{tier}.{job_name}',
        product_version: 'ocp-{version}',
        waiver_comment: '',
      },
    })
    const state = makeReportState({
      result: makeResult({ job_name: 'parent-pipeline', build_number: 10 }),
      metadata: parentMetadata,
      childMetadata: {
        'child-labels-only': {
          job_name: 'child-labels-only',
          version: null,
          team: null,
          tier: null,
          labels: ['nightly'],
        },
        'child-version-only': {
          job_name: 'child-version-only',
          version: '4.21',
          team: null,
          tier: null,
          labels: [],
        },
      },
      capabilities,
    })

    // Label-only child falls back to parent metadata
    const { unmount } = render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" childJobName="child-labels-only" childBuildNumber={3} />
      </StateCtx.Provider>,
    )
    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('core-4.20-3')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('core.tier-1.child-labels-only')
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('ocp-4.20')
    unmount()

    // Version-only child wins over parent (team/tier stay empty -> {team} templates fail closed)
    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" childJobName="child-version-only" childBuildNumber={8} />
      </StateCtx.Provider>,
    )
    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('ocp-4.21')
  })

  it('blocks push until all 4 required fields are filled and approved', () => {
    renderForm()
    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })

    expect(pushButton).toHaveProperty('disabled', true)
    expect(
      screen.getByText('Fill in subject identifier, testcase, product version, and waiver comment to push.'),
    ).toBeDefined()

    // Approving with missing fields still blocks push
    approve()
    expect(pushButton).toHaveProperty('disabled', true)
    expect(
      screen.getByText('Fill in subject identifier, testcase, product version, and waiver comment to push.'),
    ).toBeDefined()

    // Filling 3 of 4 fields names the remaining missing field
    fireEvent.change(screen.getByLabelText(/subject identifier/i), { target: { value: 'nvr-1' } })
    fireEvent.change(screen.getByLabelText(/testcase/i), { target: { value: 'tc-1' } })
    fireEvent.change(screen.getByLabelText(/product version/i), { target: { value: 'pv-1' } })
    expect(pushButton).toHaveProperty('disabled', true)
    expect(screen.getByText('Fill in waiver comment to push.')).toBeDefined()

    // Filling the last field switches the reason to approval
    fireEvent.change(screen.getByLabelText(/waiver comment/i), { target: { value: 'Jira link' } })
    expect(pushButton).toHaveProperty('disabled', true)
    expect(screen.getByText('Approve the waiver details above to push.')).toBeDefined()

    // Approving unlocks the push button
    approve()
    expect(pushButton).toHaveProperty('disabled', false)
    expect(screen.queryByText(/to push\./i)).toBeNull()
    expect(postSpy).not.toHaveBeenCalled()
  })

  it('rejects whitespace-only values for every required field', () => {
    renderForm()
    fillAllFields({ subject: '   ', testcase: 'tc-1', productVersion: 'pv-1', comment: 'reason' })
    approve()
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toHaveProperty('disabled', true)
    expect(screen.getByText('Fill in subject identifier to push.')).toBeDefined()
  })

  it('voids approval when any of the 4 inputs is edited', () => {
    renderForm()
    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })
    readyToPush()
    expect(pushButton).toHaveProperty('disabled', false)

    for (const [label, value] of [
      [/subject identifier/i, 'other-nvr'],
      [/testcase/i, 'other.testcase'],
      [/product version/i, 'other-version'],
      [/waiver comment/i, 'edited reason'],
    ] as const) {
      fireEvent.change(screen.getByLabelText(label), { target: { value } })
      expect(pushButton).toHaveProperty('disabled', true)
      approve()
      expect(pushButton).toHaveProperty('disabled', false)
    }
  })

  it('voids approval and updates preview when live report classifications or reviews change', () => {
    const baseState = makeReportState({
      result: makeResult({ failures: [makeFailure('test-a')] }),
      classifications: {},
      reviews: {
        'test-a': { reviewed: true, username: 'dana', updated_at: '2025-01-01T00:00:00Z' },
      },
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: 'ci.{job_name}',
          product_version: 'rhel-9',
          waiver_comment: 'Known flake',
        },
      }),
    })

    const { rerender } = render(
      <StateCtx.Provider value={baseState}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })
    const checkbox = screen.getByRole('checkbox')
    const preview = screen.getByTestId('greenwave-comment-preview')

    expect(preview).toHaveTextContent('alice: Known flake — rootcoz: PRODUCT BUG, reviewed by dana')
    approve()
    expect(checkbox).toHaveAttribute('data-state', 'checked')
    expect(pushButton).toHaveProperty('disabled', false)

    // Live SSE classification change updates preview and voids approval
    const updatedClassification = makeReportState({
      ...baseState,
      classifications: { 'test-a': 'INFRASTRUCTURE' },
    })
    rerender(
      <StateCtx.Provider value={updatedClassification}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )
    expect(preview).toHaveTextContent('alice: Known flake — rootcoz: INFRASTRUCTURE, reviewed by dana')
    expect(checkbox).toHaveAttribute('data-state', 'unchecked')
    expect(pushButton).toHaveProperty('disabled', true)

    // Re-approving enables Push again, then a live review change voids it
    approve()
    expect(checkbox).toHaveAttribute('data-state', 'checked')
    expect(pushButton).toHaveProperty('disabled', false)

    const updatedReviews = makeReportState({
      ...updatedClassification,
      reviews: {
        'test-a': { reviewed: true, username: 'erin', updated_at: '2025-01-01T00:01:00Z' },
      },
    })
    rerender(
      <StateCtx.Provider value={updatedReviews}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )
    expect(preview).toHaveTextContent('alice: Known flake — rootcoz: INFRASTRUCTURE, reviewed by erin')
    expect(checkbox).toHaveAttribute('data-state', 'unchecked')
    expect(pushButton).toHaveProperty('disabled', true)
  })

  it('sends all 4 trimmed fields on push', async () => {
    renderForm()
    readyToPush({
      subject: '  my-nvr-1.0  ',
      testcase: '  custom.tc.name  ',
      productVersion: '  rhel-9.4  ',
      comment: '  known flake  ',
    })
    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?subject_identifier=my-nvr-1.0&waiver_comment=known+flake&product_version=rhel-9.4&testcase=custom.tc.name',
      )
    })
  })

  it('surfaces the server 422 detail on failure', async () => {
    postSpy.mockRejectedValueOnce(
      new ApiError(422, 'Unprocessable Entity', { detail: 'product_version is required' }),
    )
    renderForm()
    readyToPush()
    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))

    expect(await screen.findByRole('alert')).toHaveTextContent('product_version is required')
    expect(screen.getByText('Failed to submit waiver to Greenwave.')).toBeDefined()
  })

  it('calls onPushed with the result after a successful roundtrip', async () => {
    const onPushed = vi.fn()
    renderForm({ onPushed })
    readyToPush()
    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))

    await waitFor(() => expect(onPushed).toHaveBeenCalledOnce())
    expect(onPushed).toHaveBeenCalledWith({
      success: true,
      message: 'Waiver submitted',
      waived: 1,
      details: { waiver_ids: [42] },
    })
  })

  it('calls onPushed with null when the request fails', async () => {
    postSpy.mockRejectedValueOnce(new ApiError(502, 'Bad Gateway', { detail: 'upstream down' }))
    const onPushed = vi.fn()
    renderForm({ onPushed })
    readyToPush()
    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))

    await waitFor(() => expect(onPushed).toHaveBeenCalledOnce())
    expect(onPushed).toHaveBeenCalledWith(null)
  })

  it('cannot re-send the same approved payload after a success', async () => {
    renderForm()
    readyToPush()
    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))
    await waitFor(() => expect(postSpy).toHaveBeenCalledTimes(1))

    await waitFor(() =>
      expect(screen.getByRole('button', { name: /push to greenwave/i })).toHaveProperty('disabled', true),
    )
    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))
    expect(postSpy).toHaveBeenCalledTimes(1)
  })
})
