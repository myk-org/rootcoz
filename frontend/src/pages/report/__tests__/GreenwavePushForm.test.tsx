import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { api, ApiError } from '@/lib/api'
import { StateCtx, initialState, type ReportState } from '../reportState'
import { GreenwavePushForm } from '../GreenwavePushForm'
import type {
  AnalysisResult,
  Capabilities,
  ExporterPushResult,
  FailureAnalysis,
  GreenwaveSuggestionsResponse,
  JobMetadata,
} from '@/types'

/* ------------------------------------------------------------------ */
/*  Mocks / helpers                                                    */
/* ------------------------------------------------------------------ */

const getSpy = vi.spyOn(api, 'get')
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

function renderForm(
  opts: {
    onPushed?: (res: ExporterPushResult | null) => void
    onDone?: () => void
    footerActions?: ReactNode
  } = {},
) {
  return render(
    <GreenwavePushForm
      jobId="job-1"
      onPushed={opts.onPushed}
      onDone={opts.onDone}
      footerActions={opts.footerActions}
    />,
  )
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

beforeEach(() => {
  mockUsername = 'alice'
  getSpy.mockReset()
  postSpy.mockReset()
  postSpy.mockResolvedValue({
    success: true,
    message: 'Waiver submitted',
    waived: 1,
    details: { waiver_ids: [42] },
  } as never)
})

describe('GreenwavePushForm', () => {
  it('renders 3 required fields and optional waiver comment with hint and live comment preview outside ReportProvider', () => {
    renderForm()

    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('')

    const commentField = screen.getByLabelText('Waiver comment (optional)')
    expect(commentField).toHaveValue('')

    const hintText =
      'Optional — see the WaiverDB comment preview below; any text you enter is appended to it.'
    const hint = screen.getByText(hintText)
    expect(hint).toBeDefined()
    expect(commentField.getAttribute('aria-describedby')).toBe(hint.id)

    expect(screen.queryByText(/server default/i)).toBeNull()
    expect(screen.queryByText(/ResultsDB/i)).toBeNull()

    // Redundant monospace echo box for the other 3 fields is NOT rendered
    expect(screen.queryByText(/^Subject identifier:/i)).toBeNull()
    expect(screen.queryByText(/^Testcase:/i)).toBeNull()
    expect(screen.queryByText(/^Product version:/i)).toBeNull()
    expect(screen.queryByText(/^Comment:/i)).toBeNull()

    expect(screen.getByText('WaiverDB comment preview')).toBeDefined()
    expect(screen.getByTestId('greenwave-comment-preview').textContent).toBe(
      [
        'Pushed by: alice. Reviewed by: <reviewer>.',
        'Reviewed in RootCoz.',
        'Classification: UNCLASSIFIED.',
      ].join('\n'),
    )
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(screen.queryByText('I approve the waiver details above.')).toBeNull()
  })

  it('renders Subject identifier, Testcase, and Product version as uniform single-line inputs', () => {
    renderForm()

    for (const label of [
      'Subject identifier (required)',
      'Testcase (required)',
      'Product version (required)',
    ]) {
      const field = screen.getByLabelText(label)
      expect(field.tagName).toBe('INPUT')
      expect(field).toHaveClass('h-9')
      expect(field.closest('[class*="grid-cols"]')).toBeNull()
    }

    expect(screen.getByLabelText('Waiver comment (optional)').tagName).toBe('TEXTAREA')
  })

  it('keeps untouched pre-filled inputs unlocked for late resolvedDefaults updates', () => {
    const initial = makeReportState({
      result: makeResult(),
      metadata: {
        job_name: 'cnv-e2e-tier2',
        team: 'cnv-qe',
        tier: 'tier-2',
        version: '4.18',
        labels: [],
      },
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'hco-{version}-{build_number}',
          testcase: '{team}.{tier}.{job_name}',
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

    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(pushButton).toHaveProperty('disabled', false)

    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('hco-4.18-42')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('cnv-qe.tier-2.cnv-e2e-tier2')
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('ocp-4.18')

    const updated = makeReportState({
      result: makeResult(),
      metadata: {
        job_name: 'cnv-e2e-tier2',
        team: 'cnv-qe',
        tier: 'tier-2',
        version: '4.19',
        labels: [],
      },
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'hco-{version}-{build_number}',
          testcase: 'updated.{tier}.{job_name}',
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

    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('hco-4.19-42')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('updated.tier-2.cnv-e2e-tier2')
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('ocp-4.19')
  })

  it('pre-fills unresolved template drafts with inline placeholder hints and hides each hint once placeholders are replaced', async () => {
    const user = userEvent.setup()
    const state = makeReportState({
      result: makeResult(),
      metadata: {
        job_name: 'cnv-e2e-tier2',
        team: null,
        tier: null,
        version: 'v4.19',
        labels: [],
      },
      greenwaveTagVars: undefined,
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{tag}',
          testcase: '{team}.{tier}.{job_name}',
          product_version: 'foo-v{ver}',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    const subjectInput = screen.getByLabelText('Subject identifier (required)')
    const testcaseInput = screen.getByLabelText('Testcase (required)')
    const productVersionInput = screen.getByLabelText('Product version (required)')
    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })

    // {ver} fell back to metadata.version (stripping leading v), so Product version resolves with no hint
    expect(productVersionInput).toHaveValue('foo-v4.19')
    expect(productVersionInput.getAttribute('aria-describedby')).toBeNull()

    // Subject identifier pre-fills the editable draft and renders a build-tag hint via aria-describedby
    expect(subjectInput).toHaveValue('hco-bundle-registry-container-{tag}')
    const subjectHintId = subjectInput.getAttribute('aria-describedby')
    expect(subjectHintId).toBeTruthy()
    const subjectHint = document.getElementById(subjectHintId!)
    expect(subjectHint).not.toBeNull()
    expect(subjectHint).toHaveClass('text-xs', 'text-text-tertiary')
    expect(subjectHint?.textContent).toBe(
      'Replace {tag} with the actual value — or add a build tag to this job.',
    )
    expect(subjectHint?.querySelectorAll('code').length).toBe(1)

    // Testcase pre-fills the partially rendered draft ({job_name} resolved) with metadata-only hint
    expect(testcaseInput).toHaveValue('{team}.{tier}.cnv-e2e-tier2')
    const testcaseHintId = testcaseInput.getAttribute('aria-describedby')
    expect(testcaseHintId).toBeTruthy()
    const testcaseHint = document.getElementById(testcaseHintId!)
    expect(testcaseHint?.textContent).toBe(
      'Replace {team} and {tier} with actual values.',
    )

    // Push stays disabled while placeholders remain
    expect(pushButton).toBeDisabled()
    expect(
      screen.getByText('Replace placeholders in subject identifier and testcase to push.'),
    ).toBeInTheDocument()

    // Replacing {tag} with a concrete value hides Subject identifier's hint while keeping Testcase's hint visible
    await user.clear(subjectInput)
    await user.type(subjectInput, 'hco-bundle-registry-container-v4.19.48.rhel9-3')
    expect(subjectInput).toHaveValue('hco-bundle-registry-container-v4.19.48.rhel9-3')
    expect(subjectInput.getAttribute('aria-describedby')).toBeNull()
    expect(document.getElementById(subjectHintId!)).toBeNull()
    expect(document.getElementById(testcaseHintId!)).not.toBeNull()
    expect(pushButton).toBeDisabled()
    expect(screen.getByText('Replace placeholders in testcase to push.')).toBeInTheDocument()
  })

  it('renders live multi-line WaiverDB comment preview with username, classifications, reviewers, and appends multi-line optional note live', () => {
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
        public_base_url: 'https://rootcoz.example.com',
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
    expect(screen.getByLabelText('Waiver comment (optional)')).toHaveValue('')

    const basePreview = [
      'Pushed by: rnetser. Reviewed by: dana.',
      'Reviewed in RootCoz: https://rootcoz.example.com/results/job-1.',
      'Classification: PRODUCT BUG, INFRASTRUCTURE.',
    ].join('\n')
    const preview = screen.getByTestId('greenwave-comment-preview')
    expect(preview.textContent).toBe(basePreview)
    // Preview must not echo subject_identifier, testcase, or product_version
    expect(preview.textContent).not.toContain('hco-bundle-registry-container-v4.23.0.rhel9-146')
    expect(preview.textContent).not.toContain('cnv-qe.test')
    expect(preview.textContent).not.toContain('cnv-4.23')

    // Typing a multi-line optional note appends it on a new line preserving intentional line & paragraph breaks
    fireEvent.change(screen.getByLabelText(/waiver comment/i), {
      target: { value: '\r\nKnown flake\r\nin CNV-999\n\n\nSecond paragraph\n' },
    })
    expect(preview.textContent).toBe(`${basePreview}\nKnown flake\nin CNV-999\n\nSecond paragraph`)
  })

  it('pre-fills editable defaults from report context and server templates on mount and enables push directly', () => {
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
    expect(screen.getByLabelText('Waiver comment (optional)')).toHaveValue('')

    // Push is enabled directly once the 3 required fields are pre-filled (no approval checkbox)
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(screen.queryByText('I approve the waiver details above.')).toBeNull()
    expect(screen.queryByText(/approve the waiver details/i)).toBeNull()
    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })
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

    // Unresolved {version} with no metadata.version pre-fills editable draft 'ocp-{version}' and empty comment stays ''
    expect(screen.getByLabelText(/subject identifier/i)).toHaveValue('initial-42')
    expect(screen.getByLabelText(/testcase/i)).toHaveValue('initial.testcase')
    expect(screen.getByLabelText(/product version/i)).toHaveValue('ocp-{version}')
    expect(screen.getByLabelText(/waiver comment/i)).toHaveValue('')

    // User customizes subject and intentionally clears testcase
    fireEvent.change(screen.getByLabelText(/subject identifier/i), {
      target: { value: 'custom-nvr-999' },
    })
    fireEvent.change(screen.getByLabelText(/testcase/i), { target: { value: '' } })

    // Context updates later with metadata + capabilities
    const updated = makeReportState({
      result: makeResult(),
      metadata: {
        job_name: 'cnv-e2e-tier2',
        team: 'cnv-qe',
        tier: 'tier-2',
        version: '4.19',
        labels: [],
      },
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'server-template-{build_number}',
          testcase: 'server.testcase',
          product_version: 'ocp-{version}',
          waiver_comment: 'Waived {team} #{build_number}',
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
    expect(screen.getByLabelText(/waiver comment/i)).toHaveValue('Waived cnv-qe #42')
  })

  it('disables push and names the missing required field when any required field is cleared (never listing waiver comment)', () => {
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
    expect(pushButton).toHaveProperty('disabled', false)

    for (const [label, fieldName, restoreValue] of [
      [/subject identifier/i, 'subject identifier', 'hco-4.18-42'],
      [/testcase/i, 'testcase', 'ci.cnv-e2e-tier2'],
      [/product version/i, 'product version', 'ocp-4.18'],
    ] as const) {
      fireEvent.change(screen.getByLabelText(label), { target: { value: '' } })
      expect(pushButton).toHaveProperty('disabled', true)
      const hint = screen.getByText(`Fill in ${fieldName} to push.`)
      expect(hint).toBeDefined()
      expect(hint.textContent).not.toMatch(/waiver comment/i)

      fireEvent.change(screen.getByLabelText(label), { target: { value: restoreValue } })
      expect(pushButton).toHaveProperty('disabled', false)
    }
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
    expect(screen.getByLabelText('Waiver comment (optional)')).toHaveValue('Waived storage tier-2 4.21')
  })

  it('falls back to parent metadata when child metadata is absent or label-only, and fails closed for partial child metadata with configured templates', () => {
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

    // Version-only child wins over parent (team/tier stay unresolved -> partially rendered editable drafts, push disabled)
    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" childJobName="child-version-only" childBuildNumber={8} />
      </StateCtx.Provider>,
    )
    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('{team}-4.21-8')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('{team}.{tier}.child-version-only')
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('ocp-4.21')
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toHaveProperty('disabled', true)
    expect(
      screen.getByText('Replace placeholders in subject identifier and testcase to push.'),
    ).toBeDefined()
  })

  it('pre-fills unresolved template drafts and disables push when configured templates have missing placeholders, while unset templates still use generic fallbacks', () => {
    const metadata: JobMetadata = {
      job_name: 'cnv-e2e-tier2',
      team: null,
      tier: null,
      version: '4.23',
      labels: [],
    }

    // Configured templates with missing {tag}, {tier}, {release} pre-fill editable drafts even though metadata.version='4.23'
    const configuredState = makeReportState({
      result: makeResult(),
      metadata,
      greenwaveTagVars: undefined,
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{tag}',
          testcase: 'cnv-qe.{tier}.{job_name}',
          product_version: 'cnv-{release}',
          waiver_comment: '',
        },
      }),
    })

    const { unmount } = render(
      <StateCtx.Provider value={configuredState}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue(
      'hco-bundle-registry-container-{tag}',
    )
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('cnv-qe.{tier}.cnv-e2e-tier2')
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('cnv-{release}')

    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })
    expect(pushButton).toHaveProperty('disabled', true)
    expect(
      screen.getByText(
        'Replace placeholders in subject identifier, testcase, and product version to push.',
      ),
    ).toBeDefined()

    // Filling concrete values in the 3 required fields directly enables Push to Greenwave
    fillAllFields({ comment: '' })
    expect(pushButton).toHaveProperty('disabled', false)
    unmount()

    // Unset/blank templates still fall back generically
    const unsetState = makeReportState({
      result: makeResult(),
      metadata,
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: '',
          testcase: '   ',
          product_version: '',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={unsetState}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('cnv-e2e-tier2-42')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('cnv-e2e-tier2')
    expect(screen.getByLabelText('Product version (required)')).toHaveValue('4.23')
  })

  it('blocks push until the 3 required fields are filled and enables push directly with empty optional waiver comment', async () => {
    renderForm()
    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })

    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(screen.queryByText('I approve the waiver details above.')).toBeNull()
    expect(pushButton).toHaveProperty('disabled', true)
    expect(
      screen.getByText('Fill in subject identifier, testcase, and product version to push.'),
    ).toBeDefined()

    // Filling 2 of 3 required fields names the remaining missing required field (never waiver comment)
    fireEvent.change(screen.getByLabelText(/subject identifier/i), { target: { value: 'nvr-1' } })
    fireEvent.change(screen.getByLabelText(/testcase/i), { target: { value: 'tc-1' } })
    expect(pushButton).toHaveProperty('disabled', true)
    expect(screen.getByText('Fill in product version to push.')).toBeDefined()

    // Filling the 3rd required field with empty waiver comment enables Push directly and sends explicit waiver_comment=
    fireEvent.change(screen.getByLabelText(/product version/i), { target: { value: 'pv-1' } })
    expect(pushButton).toHaveProperty('disabled', false)
    expect(screen.queryByText(/to push\./i)).toBeNull()

    fireEvent.click(pushButton)
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?subject_identifier=nvr-1&waiver_comment=&product_version=pv-1&testcase=tc-1',
      )
    })
  })

  it('clearing a template-prefilled comment removes extra text from live preview and sends waiver_comment=', async () => {
    const state = makeReportState({
      result: makeResult({ failures: [makeFailure('test-a')] }),
      reviews: {
        'test-a': { reviewed: true, username: 'dana', updated_at: '2025-01-01T00:00:00Z' },
      },
      capabilities: makeCapabilities({
        public_base_url: 'https://rootcoz.example.com',
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: 'ci.{job_name}',
          product_version: 'rhel-9',
          waiver_comment: 'Template note',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    const basePreview = [
      'Pushed by: alice. Reviewed by: dana.',
      'Reviewed in RootCoz: https://rootcoz.example.com/results/job-1.',
      'Classification: PRODUCT BUG.',
    ].join('\n')
    const preview = screen.getByTestId('greenwave-comment-preview')

    expect(screen.getByLabelText('Waiver comment (optional)')).toHaveValue('Template note')
    expect(preview.textContent).toBe(`${basePreview}\nTemplate note`)

    // Clearing the pre-filled comment strips the extra text from the live preview
    fireEvent.change(screen.getByLabelText('Waiver comment (optional)'), { target: { value: '' } })
    expect(preview.textContent).toBe(basePreview)
    expect(preview.textContent).not.toContain('Template note')

    // Pushing still works directly and sends explicit waiver_comment= to suppress backend template
    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })
    expect(pushButton).toHaveProperty('disabled', false)
    fireEvent.click(pushButton)

    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?subject_identifier=pkg-42&waiver_comment=&product_version=rhel-9&testcase=ci.cnv-e2e-tier2',
      )
    })
  })

  it('rejects whitespace-only values for every required field', () => {
    renderForm()
    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })

    for (const [overrides, fieldName] of [
      [{ subject: '   ', testcase: 'tc-1', productVersion: 'pv-1', comment: '' }, 'subject identifier'],
      [{ subject: 'nvr-1', testcase: '   ', productVersion: 'pv-1', comment: '' }, 'testcase'],
      [{ subject: 'nvr-1', testcase: 'tc-1', productVersion: '   ', comment: '' }, 'product version'],
    ] as const) {
      fillAllFields(overrides)
      expect(pushButton).toHaveProperty('disabled', true)
      expect(screen.getByText(`Fill in ${fieldName} to push.`)).toBeDefined()
    }
  })

  it('updates multi-line preview when live report classifications or reviews change', () => {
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
    const preview = screen.getByTestId('greenwave-comment-preview')

    expect(preview.textContent).toBe(
      [
        'Pushed by: alice. Reviewed by: dana.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
        'Classification: PRODUCT BUG.',
        'Known flake',
      ].join('\n'),
    )
    expect(pushButton).toHaveProperty('disabled', false)

    // Live SSE classification change updates preview
    const updatedClassification = makeReportState({
      ...baseState,
      classifications: { 'test-a': 'INFRASTRUCTURE' },
    })
    rerender(
      <StateCtx.Provider value={updatedClassification}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )
    expect(preview.textContent).toBe(
      [
        'Pushed by: alice. Reviewed by: dana.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
        'Classification: INFRASTRUCTURE.',
        'Known flake',
      ].join('\n'),
    )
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
    expect(preview.textContent).toBe(
      [
        'Pushed by: alice. Reviewed by: erin.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
        'Classification: INFRASTRUCTURE.',
        'Known flake',
      ].join('\n'),
    )
    expect(pushButton).toHaveProperty('disabled', false)
  })

  it('sends all 4 trimmed fields on push', async () => {
    renderForm()
    fillAllFields({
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
    fillAllFields()
    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))

    expect(await screen.findByRole('alert')).toHaveTextContent('product_version is required')
    expect(screen.getByText('Failed to submit waiver to Greenwave.')).toBeDefined()
  })

  it('calls onPushed with the result after a successful roundtrip', async () => {
    const onPushed = vi.fn()
    renderForm({ onPushed })
    fillAllFields()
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
    fillAllFields()
    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))

    await waitFor(() => expect(onPushed).toHaveBeenCalledOnce())
    expect(onPushed).toHaveBeenCalledWith(null)
  })

  it('replaces the form and Push/Cancel buttons with the confirmation view and Done after a full success', async () => {
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Waiver submitted',
      waived: 1,
      details: { waiver_ids: [313835] },
    } as never)
    const onDone = vi.fn()
    renderForm({
      onDone,
      footerActions: <button type="button">Cancel</button>,
    })
    fillAllFields()
    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))

    await waitFor(() => {
      expect(screen.getByText('Submitted waiver to Greenwave.')).toBeInTheDocument()
    })
    expect(screen.getByText('Waived: 1')).toBeInTheDocument()
    expect(screen.getByText('Waiver IDs: 313835')).toBeInTheDocument()
    expect(screen.queryByLabelText(/subject identifier/i)).toBeNull()
    expect(screen.queryByRole('button', { name: /push to greenwave/i })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Cancel' })).toBeNull()

    const doneButton = screen.getByRole('button', { name: 'Done' })
    fireEvent.click(doneButton)
    expect(onDone).toHaveBeenCalledOnce()
  })

  it('omits the Done footer action after a full success when onDone is not provided', async () => {
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Waiver submitted',
      waived: 1,
      details: { waiver_ids: [313835] },
    } as never)
    renderForm({
      footerActions: <button type="button">Cancel</button>,
    })
    fillAllFields()
    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))

    await waitFor(() => {
      expect(screen.getByText('Submitted waiver to Greenwave.')).toBeInTheDocument()
    })
    expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
    expect(screen.queryByRole('button', { name: /push to greenwave/i })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Cancel' })).toBeNull()
  })

  it.each([
    {
      label: 'API error',
      setup: () =>
        postSpy.mockRejectedValueOnce(
          new ApiError(502, 'Bad Gateway', { detail: 'upstream down' }),
        ),
      expectedText: 'Failed to submit waiver to Greenwave.',
    },
    {
      label: 'no-op (waived === 0)',
      setup: () =>
        postSpy.mockResolvedValueOnce({
          success: true,
          message: 'No waivable failures',
          waived: 0,
        } as never),
      expectedText: 'No waiver was submitted to Greenwave.',
    },
    {
      label: 'partial errors (errors.length > 0)',
      setup: () =>
        postSpy.mockResolvedValueOnce({
          success: true,
          message: 'Partial waiver',
          waived: 1,
          errors: ['waiver rejected for second test'],
        } as never),
      expectedText: 'waiver rejected for second test',
    },
  ])(
    'keeps the form, Push, and Cancel visible for retry on $label',
    async ({ setup, expectedText }) => {
      setup()
      const onDone = vi.fn()
      renderForm({
        onDone,
        footerActions: <button type="button">Cancel</button>,
      })
      fillAllFields()
      fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))

      await waitFor(() => {
        expect(screen.getByText(expectedText)).toBeInTheDocument()
      })
      expect(screen.getByLabelText(/subject identifier/i)).toBeInTheDocument()
      expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Cancel' })).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
      expect(onDone).not.toHaveBeenCalled()
    },
  )
})

describe('GreenwavePushForm live policy testcase suggestions', () => {
  function makeSuggestionsResponse(
    overrides: Partial<GreenwaveSuggestionsResponse> = {},
  ): GreenwaveSuggestionsResponse {
    return {
      configured: true,
      recommended_testcase: 'cnv-qe.product-build.tier-2.storage',
      decision_checked: true,
      candidates: [
        {
          testcase: 'cnv-qe.product-build.tier-2.storage',
          decision_context: 'cvp_default',
          policy_id: 'cnv-tier2-policy',
          status: 'failed',
          score: 100,
        },
        {
          testcase: 'cnv-qe.product-build.tier-2.network',
          decision_context: 'cvp_default',
          policy_id: 'cnv-tier2-policy',
          status: 'missing',
          score: 80,
        },
        {
          testcase: 'cnv-qe.product-build.tier-2.compute',
          decision_context: 'cvp_default',
          policy_id: 'cnv-tier2-policy',
          status: 'policy',
          score: 50,
        },
      ],
      ...overrides,
    }
  }

  it('fetches suggestions with scope, subject_identifier, and product_version and auto-fills recommended_testcase when no template is pinned', async () => {
    getSpy.mockResolvedValueOnce(makeSuggestionsResponse() as never)
    const state = makeReportState({
      result: makeResult({ job_name: 'parent-pipeline', build_number: 10 }),
      greenwaveTagVars: { tag: 'v4.23.0.rhel9-146', release: '4.23' },
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{tag}',
          testcase: '',
          product_version: 'cnv-{release}',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" childJobName="child-storage" childBuildNumber={7} />
      </StateCtx.Provider>,
    )

    await waitFor(() =>
      expect(getSpy).toHaveBeenCalledWith(
        '/api/results/job-1/greenwave-suggestions?child_job_name=child-storage&child_build_number=7&subject_identifier=hco-bundle-registry-container-v4.23.0.rhel9-146&product_version=cnv-4.23',
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      ),
    )

    await waitFor(() =>
      expect(screen.getByLabelText('Testcase (required)')).toHaveValue(
        'cnv-qe.product-build.tier-2.storage',
      ),
    )
  })

  it('does not overwrite testcase when user already typed before suggestions resolve', async () => {
    let resolveSuggestions!: (value: GreenwaveSuggestionsResponse) => void
    getSpy.mockReturnValueOnce(
      new Promise<GreenwaveSuggestionsResponse>((resolve) => {
        resolveSuggestions = resolve
      }) as never,
    )

    const state = makeReportState({
      result: makeResult(),
      greenwaveTagVars: { tag: 'v4.23.0.rhel9-146', release: '4.23' },
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{tag}',
          testcase: '',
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

    await waitFor(() => expect(getSpy).toHaveBeenCalledOnce())

    // While initial suggestions are loading, testcase stays blank (no raw CI job-name flash) and push stays disabled
    expect(screen.getByText('Loading Greenwave policy testcases...')).toBeInTheDocument()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeDisabled()

    // User enters a custom testcase while suggestions are still in flight
    fireEvent.change(screen.getByLabelText('Testcase (required)'), {
      target: { value: 'manual.user.testcase' },
    })

    resolveSuggestions(makeSuggestionsResponse())

    expect(await screen.findByText('Policy testcases (3)')).toBeInTheDocument()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('manual.user.testcase')
  })

  it('does not overwrite testcase when an explicit GREENWAVE_DEFAULT_TESTCASE template resolved', async () => {
    getSpy.mockResolvedValueOnce(makeSuggestionsResponse() as never)
    const state = makeReportState({
      result: makeResult(),
      metadata: {
        job_name: 'cnv-e2e-tier2',
        team: 'cnv-qe',
        tier: 'tier-2',
        version: '4.23',
        labels: [],
      },
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'hco-{version}-{build_number}',
          testcase: '{team}.{tier}.{job_name}',
          product_version: 'cnv-{version}',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    expect(await screen.findByText('Policy testcases (3)')).toBeInTheDocument()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('cnv-qe.tier-2.cnv-e2e-tier2')
  })

  it('fails closed when explicit GREENWAVE_DEFAULT_TESTCASE cannot resolve even with recommended_testcase, while keeping picker usable', async () => {
    getSpy.mockResolvedValueOnce(makeSuggestionsResponse() as never)
    const state = makeReportState({
      result: makeResult(),
      metadata: {
        job_name: 'cnv-e2e-tier2',
        team: null,
        tier: 'tier-2',
        version: '4.23',
        labels: [],
      },
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'hco-{version}-{build_number}',
          testcase: '{team}.{job_name}',
          product_version: 'cnv-{version}',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    expect(await screen.findByText('Policy testcases (3)')).toBeInTheDocument()
    // Explicit template with missing {team} pre-fills editable draft instead of auto-filling recommended_testcase
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('{team}.cnv-e2e-tier2')
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeDisabled()
    expect(screen.getByText('Replace placeholders in testcase to push.')).toBeInTheDocument()

    // Searchable policy testcase picker starts collapsed under explicit template and opens on click
    const toggleButton = screen.getByRole('button', { name: /Policy testcases \(3\)/ })
    expect(toggleButton).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(toggleButton)
    expect(toggleButton).toHaveAttribute('aria-expanded', 'true')

    fireEvent.change(screen.getByLabelText('Filter Greenwave suggestions'), {
      target: { value: 'network' },
    })
    fireEvent.click(screen.getByRole('button', { name: /cnv-qe\.product-build\.tier-2\.network/ }))
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByRole('button', { name: 'Remove cnv-qe.product-build.tier-2.network' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeEnabled()
  })

  it('clears stale suggestions and recommended_testcase when scope or product_version changes or a follow-up fetch fails', async () => {
    getSpy
      .mockResolvedValueOnce(makeSuggestionsResponse() as never)
      .mockResolvedValueOnce(
        makeSuggestionsResponse({
          recommended_testcase: 'cnv-qe.product-build.tier-2.network',
          candidates: [
            {
              testcase: 'cnv-qe.product-build.tier-2.network',
              decision_context: 'cvp_default',
              policy_id: 'cnv-tier2-policy',
              status: 'failed',
              score: 95,
            },
          ],
        }) as never,
      )
      .mockRejectedValueOnce(
        new ApiError(502, 'Bad Gateway', { detail: 'Greenwave policy lookup failed' }),
      )

    const state = makeReportState({
      result: makeResult({ job_name: 'parent-pipeline', build_number: 10 }),
      greenwaveTagVars: { tag: 'v4.23.0.rhel9-146', release: '4.23' },
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{tag}',
          testcase: '',
          product_version: 'cnv-{release}',
          waiver_comment: '',
        },
      }),
    })

    const { rerender } = render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" childJobName="child-storage" childBuildNumber={7} />
      </StateCtx.Provider>,
    )

    expect(await screen.findByText('Policy testcases (3)')).toBeInTheDocument()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue(
      'cnv-qe.product-build.tier-2.storage',
    )

    // Changing child scope immediately drops stale candidates & recommended_testcase while refetching
    rerender(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" childJobName="child-network" childBuildNumber={8} />
      </StateCtx.Provider>,
    )

    expect(screen.queryByText(/Policy testcases/)).toBeNull()
    expect(screen.getByText('Loading Greenwave policy testcases...')).toBeInTheDocument()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeDisabled()

    expect(await screen.findByText('Policy testcases (1)')).toBeInTheDocument()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue(
      'cnv-qe.product-build.tier-2.network',
    )

    // Changing product_version immediately clears stale suggestions; a failed follow-up fetch must not resurrect them
    fireEvent.change(screen.getByLabelText('Product version (required)'), {
      target: { value: 'cnv-4.24' },
    })

    expect(screen.queryByText(/Policy testcases/)).toBeNull()
    expect(screen.getByText('Loading Greenwave policy testcases...')).toBeInTheDocument()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeDisabled()

    expect(await screen.findByText('Greenwave policy lookup failed')).toBeInTheDocument()
    expect(screen.queryByText(/Policy testcases/)).toBeNull()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('child-network')
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeEnabled()
  })

  it('keeps testcase empty and push disabled during initial suggestions fetch and falls back to resolved default when 0 candidates return', async () => {
    let resolveSuggestions!: (value: GreenwaveSuggestionsResponse) => void
    getSpy.mockReturnValueOnce(
      new Promise<GreenwaveSuggestionsResponse>((resolve) => {
        resolveSuggestions = resolve
      }) as never,
    )

    const state = makeReportState({
      result: makeResult({ job_name: 'raw-ci-job-name' }),
      greenwaveTagVars: { tag: 'v4.23.0.rhel9-146', release: '4.23' },
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{tag}',
          testcase: '',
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

    await waitFor(() => expect(getSpy).toHaveBeenCalledOnce())
    expect(screen.getByText('Loading Greenwave policy testcases...')).toBeInTheDocument()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeDisabled()

    resolveSuggestions(
      makeSuggestionsResponse({
        recommended_testcase: '',
        candidates: [],
      }),
    )

    await waitFor(() =>
      expect(screen.queryByText('Loading Greenwave policy testcases...')).toBeNull(),
    )
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('raw-ci-job-name')
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeEnabled()
  })

  it('filters candidates cleanly when policy_id or decision_context is omitted', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: '',
        candidates: [
          {
            testcase: 'ci.minimal.testcase',
            status: 'policy',
            score: 40,
          },
          {
            testcase: 'ci.with-policy.testcase',
            policy_id: 'only-policy-id',
            status: 'failed',
            score: 80,
          },
          {
            testcase: 'ci.with-context.testcase',
            decision_context: 'only_decision_ctx',
            status: 'missing',
            score: 60,
          },
        ],
      }) as never,
    )

    const state = makeReportState({
      result: makeResult(),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: '',
          product_version: 'rhel-9',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    expect(await screen.findByText('Policy testcases (3)')).toBeInTheDocument()
    const filterInput = screen.getByLabelText('Filter Greenwave suggestions')

    fireEvent.change(filterInput, { target: { value: 'minimal' } })
    expect(screen.getByRole('button', { name: /ci\.minimal\.testcase/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /ci\.with-policy\.testcase/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /ci\.with-context\.testcase/ })).toBeNull()

    fireEvent.change(filterInput, { target: { value: 'only-policy-id' } })
    expect(screen.getByRole('button', { name: /ci\.with-policy\.testcase/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /ci\.minimal\.testcase/ })).toBeNull()

    fireEvent.change(filterInput, { target: { value: 'only_decision_ctx' } })
    expect(screen.getByRole('button', { name: /ci\.with-context\.testcase/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /ci\.with-policy\.testcase/ })).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: /ci\.with-context\.testcase/ }))
    expect(screen.getByRole('button', { name: 'Remove ci.with-context.testcase' })).toBeInTheDocument()
  })

  it('matches rendered badge and subtitle text ("ResultsDB", "Failed gate", "This job") in the filter box', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: '',
        candidates: [
          {
            testcase: 'ci.resultsdb.informational-suite',
            status: 'failed',
            score: 90,
            in_policy: false,
            matched_job: true,
          },
          {
            testcase: 'ci.gating.failed-policy-suite',
            decision_context: 'release_gate',
            policy_id: 'main-policy',
            status: 'failed',
            score: 80,
            in_policy: true,
          },
          {
            testcase: 'ci.gating.missing-policy-suite',
            decision_context: 'release_gate',
            policy_id: 'main-policy',
            status: 'missing',
            score: 60,
            in_policy: true,
          },
        ],
      }) as never,
    )

    const state = makeReportState({
      result: makeResult(),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: '',
          product_version: 'rhel-9',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    expect(await screen.findByText('Policy testcases (3)')).toBeInTheDocument()
    const filterInput = screen.getByLabelText('Filter Greenwave suggestions')

    fireEvent.change(filterInput, { target: { value: 'ResultsDB' } })
    expect(screen.getByRole('button', { name: /ci\.resultsdb\.informational-suite/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /ci\.gating\.failed-policy-suite/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /ci\.gating\.missing-policy-suite/ })).toBeNull()

    fireEvent.change(filterInput, { target: { value: 'Failed gate' } })
    expect(screen.getByRole('button', { name: /ci\.gating\.failed-policy-suite/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /ci\.resultsdb\.informational-suite/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /ci\.gating\.missing-policy-suite/ })).toBeNull()

    fireEvent.change(filterInput, { target: { value: 'This job' } })
    expect(screen.getByRole('button', { name: /ci\.resultsdb\.informational-suite/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /ci\.gating\.failed-policy-suite/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /ci\.gating\.missing-policy-suite/ })).toBeNull()
  })

  it('renders searchable policy testcase picker with Failed gate and Missing gate badges, filters candidates, and fills testcase on click', async () => {
    getSpy.mockResolvedValueOnce(makeSuggestionsResponse() as never)
    const state = makeReportState({
      result: makeResult(),
      greenwaveTagVars: { tag: 'v4.23.0.rhel9-146', release: '4.23' },
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{tag}',
          testcase: '',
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

    const toggleButton = await screen.findByRole('button', { name: /Policy testcases \(3\)/ })
    // High-confidence recommended_testcase keeps picker collapsed by default
    expect(toggleButton).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(toggleButton)
    expect(toggleButton).toHaveAttribute('aria-expanded', 'true')

    expect(screen.getByText('Failed gate')).toBeInTheDocument()
    expect(screen.getByText('Missing gate')).toBeInTheDocument()
    expect(screen.getAllByText('cnv-tier2-policy · cvp_default')).toHaveLength(3)

    // Filter narrows the list to the network candidate
    const filterInput = screen.getByLabelText('Filter Greenwave suggestions')
    fireEvent.change(filterInput, { target: { value: 'network' } })

    expect(screen.getByRole('button', { name: /cnv-qe\.product-build\.tier-2\.network/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /cnv-qe\.product-build\.tier-2\.storage/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /cnv-qe\.product-build\.tier-2\.compute/ })).toBeNull()

    // Clicking a 2nd candidate promotes the auto-filled storage input into chips alongside network and clears the input
    fireEvent.click(screen.getByRole('button', { name: /cnv-qe\.product-build\.tier-2\.network/ }))
    expect(screen.getByRole('button', { name: 'Remove cnv-qe.product-build.tier-2.storage' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove cnv-qe.product-build.tier-2.network' })).toBeInTheDocument()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByRole('button', { name: 'Push 2 waivers to Greenwave' })).toBeEnabled()

    // Non-matching filter shows empty state
    fireEvent.change(filterInput, { target: { value: 'nonexistent-testcase' } })
    expect(screen.getByText('No matching policy testcases.')).toBeInTheDocument()
  })

  it('auto-fills matched_job_blocking, renders 1-line explanation banner, keeps picker collapsed by default, and toggles cleanly', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: 'ci.gating.storage',
        recommendation_reason: 'matched_job_blocking',
        candidates: [
          {
            testcase: 'ci.gating.storage',
            decision_context: 'release_gate',
            policy_id: 'tier2-gating',
            status: 'failed',
            score: 120,
            in_policy: true,
            matched_job: true,
          },
          {
            testcase: 'ci.gating.network',
            decision_context: 'release_gate',
            policy_id: 'tier2-gating',
            status: 'missing',
            score: 70,
            in_policy: true,
          },
        ],
      }) as never,
    )

    const state = makeReportState({
      result: makeResult({ job_name: 'e2e-storage-job' }),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: '',
          product_version: 'prod-1.0',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    await waitFor(() =>
      expect(screen.getByLabelText('Testcase (required)')).toHaveValue('ci.gating.storage'),
    )
    expect(
      screen.getByText('Auto-selected: matched this job (Failed gate · tier2-gating).'),
    ).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeEnabled()

    const toggleButton = screen.getByRole('button', { name: /Policy testcases \(2\)/ })
    expect(toggleButton).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByLabelText('Filter Greenwave suggestions')).toBeNull()

    fireEvent.click(toggleButton)
    expect(toggleButton).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText('This job')).toBeInTheDocument()
    expect(screen.getByText('Failed gate')).toBeInTheDocument()
    expect(screen.getAllByText('tier2-gating · release_gate')).toHaveLength(2)

    fireEvent.click(toggleButton)
    expect(toggleButton).toHaveAttribute('aria-expanded', 'false')
  })

  it('handles matched_job_non_policy with empty testcase, auto-opened picker, amber banner, badges, ResultsDB subtitle, and click-to-enable submit', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: '',
        recommendation_reason: 'matched_job_non_policy',
        candidates: [
          {
            testcase: 'ci.resultsdb.informational-suite',
            status: 'failed',
            score: 90,
            in_policy: false,
            matched_job: true,
          },
          {
            testcase: 'ci.gating.required-suite',
            decision_context: 'release_gate',
            policy_id: 'main-policy',
            status: 'missing',
            score: 60,
            in_policy: true,
          },
        ],
      }) as never,
    )

    const state = makeReportState({
      result: makeResult({ job_name: 'raw-ci-job-name' }),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: '',
          product_version: 'prod-1.0',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    const banner = await screen.findByText(
      'This job reported testcases in ResultsDB that are not required gating rules — pick one below or choose a gating rule.',
    )
    expect(banner).toHaveClass('text-signal-amber')

    // Must NOT fall back to raw CI job name when live suggestions deliberately left recommended_testcase empty
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeDisabled()

    // Picker auto-opens with badges & subtitles
    expect(screen.getByRole('button', { name: /Policy testcases \(2\)/ })).toHaveAttribute(
      'aria-expanded',
      'true',
    )
    expect(screen.getByText('This job')).toBeInTheDocument()
    expect(screen.getByText('Failed')).toBeInTheDocument()
    expect(screen.queryByText('Failed gate')).toBeNull()
    expect(screen.getByText('ResultsDB · not in gating policy')).toBeInTheDocument()
    expect(screen.getByText('main-policy · release_gate')).toBeInTheDocument()

    // Filter matches "this job", "not in gating policy", policy_id, and decision_context
    const filterInput = screen.getByLabelText('Filter Greenwave suggestions')
    fireEvent.change(filterInput, { target: { value: 'not in gating policy' } })
    expect(screen.getByRole('button', { name: /ci\.resultsdb\.informational-suite/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /ci\.gating\.required-suite/ })).toBeNull()

    fireEvent.change(filterInput, { target: { value: 'this job' } })
    expect(screen.getByRole('button', { name: /ci\.resultsdb\.informational-suite/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /ci\.gating\.required-suite/ })).toBeNull()

    fireEvent.change(filterInput, { target: { value: 'release_gate' } })
    expect(screen.getByRole('button', { name: /ci\.gating\.required-suite/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /ci\.resultsdb\.informational-suite/ })).toBeNull()

    // Clicking a candidate selects it as a chip and enables Submit
    fireEvent.click(screen.getByRole('button', { name: /ci\.gating\.required-suite/ }))
    expect(screen.getByRole('button', { name: 'Remove ci.gating.required-suite' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeEnabled()
  })

  it('handles matched_job_passed with Passed/Waived badges, green banner, auto-opened picker, and empty testcase instead of choosing an unrelated Missing gate', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: '',
        recommendation_reason: 'matched_job_passed',
        candidates: [
          {
            testcase: 'ci.gating.this-job-passed',
            decision_context: 'release_gate',
            policy_id: 'gate-policy',
            status: 'passed',
            score: 95,
            in_policy: true,
            matched_job: true,
          },
          {
            testcase: 'ci.gating.already-waived',
            decision_context: 'release_gate',
            policy_id: 'gate-policy',
            status: 'waived',
            score: 85,
            in_policy: true,
          },
          {
            testcase: 'ci.gating.unrelated-missing',
            decision_context: 'release_gate',
            policy_id: 'gate-policy',
            status: 'missing',
            score: 50,
            in_policy: true,
          },
        ],
      }) as never,
    )

    const state = makeReportState({
      result: makeResult({ job_name: 'passed-ci-job' }),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: '',
          product_version: 'prod-1.0',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    const banner = await screen.findByText(
      "This job's gating rule already passed or was waived in Greenwave — no waiver needed unless choosing another gate below.",
    )
    expect(banner).toHaveClass('text-signal-green')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByRole('button', { name: /Policy testcases \(3\)/ })).toHaveAttribute(
      'aria-expanded',
      'true',
    )
    expect(screen.getByText('Passed')).toBeInTheDocument()
    expect(screen.getByText('Waived')).toBeInTheDocument()
    expect(screen.getByText('Missing gate')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /push to greenwave/i })).toBeDisabled()
  })

  it('never overrides an explicit GREENWAVE_DEFAULT_TESTCASE template even when recommended_testcase is empty', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: '',
        recommendation_reason: 'matched_job_non_policy',
        candidates: [
          {
            testcase: 'ci.resultsdb.other',
            status: 'failed',
            score: 80,
            in_policy: false,
            matched_job: true,
          },
        ],
      }) as never,
    )

    const state = makeReportState({
      result: makeResult({ job_name: 'job-alpha' }),
      metadata: {
        job_name: 'job-alpha',
        team: 'platform',
        tier: 'tier-1',
        version: '1.0',
        labels: [],
      },
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{version}-{build_number}',
          testcase: '{team}.{tier}.{job_name}',
          product_version: 'prod-{version}',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    expect(await screen.findByText('Policy testcases (1)')).toBeInTheDocument()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('platform.tier-1.job-alpha')
    expect(
      screen.queryByText(/not required gating rules/i),
    ).toBeNull()
  })

  it('displays a non-blocking note on suggestions.error while keeping manual entry and push working', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: '',
        decision_checked: false,
        candidates: [],
        error: 'Greenwave decision lookup timed out; enter testcase manually.',
      }) as never,
    )

    const state = makeReportState({
      result: makeResult(),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{tag}',
          testcase: '',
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

    expect(
      await screen.findByText('Greenwave decision lookup timed out; enter testcase manually.'),
    ).toBeInTheDocument()

    // Manual entry + push still works
    fillAllFields({
      subject: 'hco-bundle-v4.23',
      testcase: 'manual.policy.testcase',
      productVersion: 'cnv-4.23',
      comment: 'manual waiver',
    })
    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })
    expect(pushButton).toHaveProperty('disabled', false)
    fireEvent.click(pushButton)

    await waitFor(() =>
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?subject_identifier=hco-bundle-v4.23&waiver_comment=manual+waiver&product_version=cnv-4.23&testcase=manual.policy.testcase',
      ),
    )
  })

  it('does not call /greenwave-suggestions when greenwave_policy_configured is false or omitted', async () => {
    for (const capabilities of [
      makeCapabilities({ greenwave_policy_configured: false }),
      makeCapabilities(),
    ]) {
      const state = makeReportState({
        result: makeResult(),
        capabilities,
      })

      const { unmount } = render(
        <StateCtx.Provider value={state}>
          <GreenwavePushForm jobId="job-1" />
        </StateCtx.Provider>,
      )

      expect(screen.queryByText(/Policy testcases/i)).toBeNull()
      expect(getSpy).not.toHaveBeenCalled()
      unmount()
    }
  })

  it('sends explicit empty subject_identifier and product_version params when cleared', async () => {
    getSpy.mockResolvedValue(makeSuggestionsResponse() as never)
    const state = makeReportState({
      result: makeResult(),
      greenwaveTagVars: { tag: 'v4.23.0.rhel9-146', release: '4.23' },
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{tag}',
          testcase: '',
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

    await waitFor(() =>
      expect(getSpy).toHaveBeenCalledWith(
        '/api/results/job-1/greenwave-suggestions?subject_identifier=hco-bundle-registry-container-v4.23.0.rhel9-146&product_version=cnv-4.23',
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      ),
    )

    fireEvent.change(screen.getByLabelText('Subject identifier (required)'), {
      target: { value: '' },
    })
    fireEvent.change(screen.getByLabelText('Product version (required)'), {
      target: { value: '' },
    })

    await waitFor(() =>
      expect(getSpy).toHaveBeenLastCalledWith(
        '/api/results/job-1/greenwave-suggestions?subject_identifier=&product_version=',
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      ),
    )
  })

  it('pre-fills unresolved {tag} and {ver} drafts, omits literal placeholders from /greenwave-suggestions, and probes + enables push once replaced', async () => {
    getSpy
      .mockResolvedValueOnce(
        makeSuggestionsResponse({
          recommended_testcase: undefined,
          recommendation_reason: 'ambiguous',
          candidates: [],
        }) as never,
      )
      .mockResolvedValue(
        makeSuggestionsResponse({
          recommended_testcase: 'cnv-qe.product-build.tier-2.storage',
          recommendation_reason: 'matched_job_blocking',
        }) as never,
      )

    const state = makeReportState({
      result: makeResult(),
      metadata: null,
      greenwaveTagVars: undefined,
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{tag}',
          testcase: '',
          product_version: 'hco-bundle-registry-container-v{ver}',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    const subjectInput = screen.getByLabelText('Subject identifier (required)')
    const productVersionInput = screen.getByLabelText('Product version (required)')
    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })

    // Pre-fills both unresolved template drafts with inline hints wired via aria-describedby and keeps Push disabled
    expect(subjectInput).toHaveValue('hco-bundle-registry-container-{tag}')
    expect(productVersionInput).toHaveValue('hco-bundle-registry-container-v{ver}')
    const subjectHintId = subjectInput.getAttribute('aria-describedby')
    const pvHintId = productVersionInput.getAttribute('aria-describedby')
    expect(subjectHintId).toBeTruthy()
    expect(pvHintId).toBeTruthy()
    expect(document.getElementById(subjectHintId!)?.textContent).toBe(
      'Replace {tag} with the actual value — or add a build tag to this job.',
    )
    expect(document.getElementById(pvHintId!)?.textContent).toBe(
      'Replace {ver} with the actual value — or add a build tag to this job.',
    )
    expect(pushButton).toBeDisabled()
    expect(
      screen.getByText(
        'Fill in testcase and replace placeholders in subject identifier and product version to push.',
      ),
    ).toBeInTheDocument()

    // Initial /greenwave-suggestions call must NOT pass literal {tag} or {ver} placeholders
    await waitFor(() =>
      expect(getSpy).toHaveBeenCalledWith(
        '/api/results/job-1/greenwave-suggestions',
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      ),
    )
    // After empty suggestions resolve, testcase falls back to job_name while placeholders still disable Push
    expect(
      await screen.findByText(
        'Replace placeholders in subject identifier and product version to push.',
      ),
    ).toBeInTheDocument()
    for (const [url] of getSpy.mock.calls) {
      expect(String(url)).not.toContain('{tag}')
      expect(String(url)).not.toContain('%7Btag%7D')
      expect(String(url)).not.toContain('{ver}')
      expect(String(url)).not.toContain('%7Bver%7D')
    }

    // Replacing {tag} and {ver} with concrete values hides hints, probes /greenwave-suggestions, and enables Push
    fireEvent.change(subjectInput, {
      target: { value: 'hco-bundle-registry-container-v4.19.48.rhel9-3' },
    })
    fireEvent.change(productVersionInput, {
      target: { value: 'hco-bundle-registry-container-v4.19' },
    })

    expect(subjectInput.getAttribute('aria-describedby')).toBeNull()
    expect(productVersionInput.getAttribute('aria-describedby')).toBeNull()
    expect(document.getElementById(subjectHintId!)).toBeNull()
    expect(document.getElementById(pvHintId!)).toBeNull()

    await waitFor(() =>
      expect(getSpy).toHaveBeenLastCalledWith(
        '/api/results/job-1/greenwave-suggestions?subject_identifier=hco-bundle-registry-container-v4.19.48.rhel9-3&product_version=hco-bundle-registry-container-v4.19',
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      ),
    )

    expect(await screen.findByDisplayValue('cnv-qe.product-build.tier-2.storage')).toBeInTheDocument()
    expect(pushButton).toBeEnabled()
  })

  it('catches uppercase literal placeholders like {TAG}, disables push, and shows the Replace {TAG} hint', () => {
    const state = makeReportState({
      result: makeResult(),
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'hco-bundle-registry-container-{TAG}',
          testcase: 'cnv-qe.product-build.tier-2.storage',
          product_version: 'hco-bundle-registry-container-v4.19',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    const subjectInput = screen.getByLabelText('Subject identifier (required)')
    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })

    expect(subjectInput).toHaveValue('hco-bundle-registry-container-{TAG}')
    const subjectHintId = subjectInput.getAttribute('aria-describedby')
    expect(subjectHintId).toBeTruthy()
    expect(document.getElementById(subjectHintId!)?.textContent).toBe(
      'Replace {TAG} with the actual value.',
    )
    expect(pushButton).toBeDisabled()
    expect(
      screen.getByText('Replace placeholders in subject identifier to push.'),
    ).toBeInTheDocument()

    fireEvent.change(subjectInput, {
      target: { value: 'hco-bundle-registry-container-v4.19.48.rhel9-3' },
    })
    expect(subjectInput.getAttribute('aria-describedby')).toBeNull()
    expect(pushButton).toBeEnabled()
  })

  it('guards synchronous rapid double-clicks from sending concurrent pushes and releases on failed/partial pushes for retry', async () => {
    let rejectFirst!: (err: Error) => void
    postSpy
      .mockImplementationOnce(
        () =>
          new Promise((_, reject) => {
            rejectFirst = reject
          }) as never,
      )
      .mockResolvedValueOnce({
        success: true,
        message: 'Partial waiver',
        waived: 1,
        errors: ['waiver-2 failed'],
      } as never)
      .mockResolvedValueOnce({
        success: true,
        message: 'Waiver submitted',
        waived: 1,
        details: { waiver_ids: [99] },
      } as never)

    renderForm()
    fillAllFields()

    const pushButton = screen.getByRole('button', { name: /push to greenwave/i })
    fireEvent.click(pushButton)
    fireEvent.click(pushButton)

    expect(postSpy).toHaveBeenCalledTimes(1)

    rejectFirst(new ApiError(502, 'Bad Gateway', { detail: 'Greenwave unavailable' }))
    expect(await screen.findByText(/greenwave unavailable/i)).toBeInTheDocument()

    // Guard released after failure so retry runs; partial push also keeps form open and releases guard
    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))
    await waitFor(() => expect(postSpy).toHaveBeenCalledTimes(2))
    expect(await screen.findByText(/waiver-2 failed/i)).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /push to greenwave/i }))
    await waitFor(() => expect(postSpy).toHaveBeenCalledTimes(3))
    expect(await screen.findByText(/waiver submitted/i)).toBeInTheDocument()
  })

  it('supports multi-select toggling in Policy testcases, chip removal, Push N waivers label, and repeated testcase query params', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: '',
        recommendation_reason: 'ambiguous',
        candidates: [
          {
            testcase: 'ci.gating.alpha',
            decision_context: 'release_gate',
            policy_id: 'main-policy',
            status: 'failed',
            score: 100,
            in_policy: true,
          },
          {
            testcase: 'ci.gating.beta',
            decision_context: 'release_gate',
            policy_id: 'main-policy',
            status: 'missing',
            score: 80,
            in_policy: true,
          },
          {
            testcase: 'ci.gating.gamma',
            decision_context: 'release_gate',
            policy_id: 'main-policy',
            status: 'policy',
            score: 60,
            in_policy: true,
          },
        ],
      }) as never,
    )
    postSpy.mockResolvedValueOnce({
      success: true,
      message: 'Waivers submitted',
      waived: 3,
      details: {
        waiver_ids: [101, 102, 103],
        testcases: ['ci.gating.alpha', 'ci.gating.beta', 'ci.gating.gamma'],
        waived_testcases: ['ci.gating.alpha', 'ci.gating.beta', 'ci.gating.gamma'],
      },
    } as never)

    const onDone = vi.fn()
    const state = makeReportState({
      result: makeResult(),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: '',
          product_version: 'prod-1.0',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" onDone={onDone} />
      </StateCtx.Provider>,
    )

    expect(await screen.findByText('Policy testcases (3)')).toBeInTheDocument()

    // Select 3 candidates
    fireEvent.click(screen.getByRole('button', { name: /ci\.gating\.alpha/ }))
    fireEvent.click(screen.getByRole('button', { name: /ci\.gating\.beta/ }))
    fireEvent.click(screen.getByRole('button', { name: /ci\.gating\.gamma/ }))

    expect(screen.getByText('(3 selected)')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove ci.gating.alpha' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove ci.gating.beta' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove ci.gating.gamma' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Push 3 waivers to Greenwave' })).toBeEnabled()

    // Remove one chip via × button, then re-add it via picker toggle
    fireEvent.click(screen.getByRole('button', { name: 'Remove ci.gating.beta' }))
    expect(screen.queryByRole('button', { name: 'Remove ci.gating.beta' })).toBeNull()
    expect(screen.getByText('(2 selected)')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Push 2 waivers to Greenwave' })).toBeEnabled()

    fireEvent.click(screen.getByRole('button', { name: /ci\.gating\.beta/ }))
    expect(screen.getByRole('button', { name: 'Push 3 waivers to Greenwave' })).toBeEnabled()

    // Push sends repeated ?testcase=... query params in selected order
    fireEvent.click(screen.getByRole('button', { name: 'Push 3 waivers to Greenwave' }))

    await waitFor(() =>
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?subject_identifier=pkg-42&waiver_comment=&product_version=prod-1.0&testcase=ci.gating.alpha&testcase=ci.gating.gamma&testcase=ci.gating.beta',
      ),
    )

    // Full multi-waiver success view renders plural title, Waived: 3, Waiver IDs, and auto-focused Done button
    await waitFor(() => {
      expect(screen.getByText('Submitted waivers to Greenwave.')).toBeInTheDocument()
    })
    expect(screen.getByText('Waived: 3')).toBeInTheDocument()
    expect(screen.getByText('Waiver IDs: 101, 102, 103')).toBeInTheDocument()
    const doneButton = screen.getByRole('button', { name: 'Done' })
    expect(doneButton).toHaveFocus()
    expect(screen.queryByRole('button', { name: /push/i })).toBeNull()
  })

  it('shows Select all failed for this job (N) only when 2+ failed matched_job candidates exist and Clear unchecks all', async () => {
    getSpy
      .mockResolvedValueOnce(
        makeSuggestionsResponse({
          recommended_testcase: '',
          recommendation_reason: 'ambiguous',
          candidates: [
            {
              testcase: 'ci.job.failed-1',
              status: 'failed',
              score: 100,
              matched_job: true,
              in_policy: true,
            },
            {
              testcase: 'ci.other.failed',
              status: 'failed',
              score: 80,
              matched_job: false,
              in_policy: true,
            },
          ],
        }) as never,
      )
      .mockResolvedValueOnce(
        makeSuggestionsResponse({
          recommended_testcase: '',
          recommendation_reason: 'ambiguous',
          candidates: [
            {
              testcase: 'ci.job.failed-1',
              status: 'failed',
              score: 100,
              matched_job: true,
              in_policy: true,
            },
            {
              testcase: 'ci.job.failed-2',
              status: 'failed',
              score: 95,
              matched_job: true,
              in_policy: true,
            },
            {
              testcase: 'ci.job.failed-3',
              status: 'failed',
              score: 90,
              matched_job: true,
              in_policy: true,
            },
            {
              testcase: 'ci.job.passed',
              status: 'passed',
              score: 70,
              matched_job: true,
              in_policy: true,
            },
            {
              testcase: 'ci.other.failed',
              status: 'failed',
              score: 60,
              matched_job: false,
              in_policy: true,
            },
          ],
        }) as never,
      )

    const state = makeReportState({
      result: makeResult(),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: '',
          product_version: 'prod-1.0',
          waiver_comment: '',
        },
      }),
    })

    // First render: only 1 failed matched_job candidate -> button must NOT appear
    const { unmount } = render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )
    expect(await screen.findByText('Policy testcases (2)')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Select all failed for this job/ })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Clear' })).toBeNull()
    unmount()

    // Second render: 3 failed matched_job candidates -> button appears and selects only those 3
    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )
    expect(await screen.findByText('Policy testcases (5)')).toBeInTheDocument()

    const selectAllButton = screen.getByRole('button', {
      name: 'Select all failed for this job (3)',
    })
    fireEvent.click(selectAllButton)

    // Button hides once all failed matched_job testcases are selected
    expect(screen.queryByRole('button', { name: /Select all failed for this job/ })).toBeNull()
    expect(screen.getByRole('button', { name: 'Remove ci.job.failed-1' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove ci.job.failed-2' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove ci.job.failed-3' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Remove ci.job.passed' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Remove ci.other.failed' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Push 3 waivers to Greenwave' })).toBeEnabled()

    // Clear unchecks all selected testcases cleanly and restores Select all failed button
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }))
    expect(screen.queryByTestId('selected-testcases')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Clear' })).toBeNull()
    expect(
      screen.getByRole('button', { name: 'Select all failed for this job (3)' }),
    ).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeDisabled()
  })

  it('toggles an auto-filled single testcase off cleanly when clicking its row in Policy testcases', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: 'ci.gating.storage',
        recommendation_reason: 'matched_job_blocking',
        candidates: [
          {
            testcase: 'ci.gating.storage',
            status: 'failed',
            score: 120,
            matched_job: true,
            in_policy: true,
          },
          {
            testcase: 'ci.gating.network',
            status: 'missing',
            score: 70,
            in_policy: true,
          },
        ],
      }) as never,
    )

    const state = makeReportState({
      result: makeResult(),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: '',
          product_version: 'prod-1.0',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    await waitFor(() =>
      expect(screen.getByLabelText('Testcase (required)')).toHaveValue('ci.gating.storage'),
    )

    fireEvent.click(screen.getByRole('button', { name: /Policy testcases \(2\)/ }))
    const storageRow = screen.getByRole('button', { name: /ci\.gating\.storage/ })
    expect(storageRow).toHaveAttribute('aria-pressed', 'true')

    // Clicking the auto-filled row toggles it off and clears the input so it is never stuck
    fireEvent.click(storageRow)
    expect(storageRow).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeDisabled()
  })

  it('supports Enter to add custom testcase chips while keeping single direct input effortless', async () => {
    renderForm()
    fireEvent.change(screen.getByLabelText(/subject identifier/i), {
      target: { value: 'pkg-1.0' },
    })
    fireEvent.change(screen.getByLabelText(/product version/i), {
      target: { value: 'prod-1.0' },
    })

    const testcaseInput = screen.getByLabelText('Testcase (required)')

    // Enter adds first custom chip and clears input
    fireEvent.change(testcaseInput, { target: { value: 'custom.tc.one' } })
    fireEvent.keyDown(testcaseInput, { key: 'Enter' })
    expect(testcaseInput).toHaveValue('')
    expect(screen.getByRole('button', { name: 'Remove custom.tc.one' })).toBeInTheDocument()

    // Typing a second custom testcase without pressing Enter pushes BOTH chips + input
    fireEvent.change(testcaseInput, { target: { value: 'custom.tc.two' } })
    expect(screen.getByRole('button', { name: 'Push 2 waivers to Greenwave' })).toBeEnabled()

    fireEvent.click(screen.getByRole('button', { name: 'Push 2 waivers to Greenwave' }))
    await waitFor(() =>
      expect(postSpy).toHaveBeenCalledWith(
        '/results/job-1/push/greenwave?subject_identifier=pkg-1.0&waiver_comment=&product_version=prod-1.0&testcase=custom.tc.one&testcase=custom.tc.two',
      ),
    )
  })

  it('disables Push when a placeholder exists in either a selected chip or the testcase input', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: '',
        recommendation_reason: 'ambiguous',
        candidates: [
          {
            testcase: 'ci.gating.valid',
            status: 'failed',
            score: 100,
            in_policy: true,
          },
          {
            testcase: 'ci.{env}.unresolved',
            status: 'policy',
            score: 50,
            in_policy: true,
          },
        ],
      }) as never,
    )

    const state = makeReportState({
      result: makeResult(),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: '',
          product_version: 'prod-1.0',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    expect(await screen.findByText('Policy testcases (2)')).toBeInTheDocument()

    // Select a valid chip first
    fireEvent.click(screen.getByRole('button', { name: /ci\.gating\.valid/ }))
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeEnabled()

    // Placeholder in a selected chip disables Push and shows Replace hint
    fireEvent.click(screen.getByRole('button', { name: /ci\.\{env\}\.unresolved/ }))
    expect(screen.getByRole('button', { name: 'Push 2 waivers to Greenwave' })).toBeDisabled()
    expect(screen.getByText('Replace placeholders in testcase to push.')).toBeInTheDocument()

    // Removing the placeholder chip re-enables Push
    fireEvent.click(screen.getByRole('button', { name: 'Remove ci.{env}.unresolved' }))
    expect(screen.getByRole('button', { name: 'Push to Greenwave' })).toBeEnabled()

    // Placeholder in the input alongside a valid chip also disables Push and Enter refuses to chip it
    const testcaseInput = screen.getByLabelText('Testcase (required)')
    fireEvent.change(testcaseInput, { target: { value: 'custom.{tier}.suite' } })
    fireEvent.keyDown(testcaseInput, { key: 'Enter' })
    expect(testcaseInput).toHaveValue('custom.{tier}.suite')
    expect(screen.queryByRole('button', { name: 'Remove custom.{tier}.suite' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Push 2 waivers to Greenwave' })).toBeDisabled()
    expect(screen.getByText('Replace placeholders in testcase to push.')).toBeInTheDocument()
  })

  it('reduces selection to only failed_testcases on partial multi-waiver failure so retry never re-waives succeeded testcases', async () => {
    postSpy
      .mockResolvedValueOnce({
        success: true,
        message: '2 of 3 waivers submitted',
        waived: 2,
        errors: ['c: 500'],
        details: {
          waiver_ids: [101, 102],
          testcases: ['a', 'b', 'c'],
          waived_testcases: ['a', 'b'],
          failed_testcases: ['c'],
        },
      } as never)
      .mockResolvedValueOnce({
        success: true,
        message: 'Waiver submitted',
        waived: 1,
        details: {
          waiver_ids: [103],
          testcases: ['c'],
          waived_testcases: ['c'],
          failed_testcases: [],
        },
      } as never)

    renderForm()
    fireEvent.change(screen.getByLabelText(/subject identifier/i), {
      target: { value: 'pkg-1.0' },
    })
    fireEvent.change(screen.getByLabelText(/product version/i), {
      target: { value: 'prod-1.0' },
    })

    const testcaseInput = screen.getByLabelText('Testcase (required)')
    fireEvent.change(testcaseInput, { target: { value: 'a' } })
    fireEvent.keyDown(testcaseInput, { key: 'Enter' })
    fireEvent.change(testcaseInput, { target: { value: 'b' } })
    fireEvent.keyDown(testcaseInput, { key: 'Enter' })
    // Leave 'c' in the input to verify input is also cleaned up on partial failure
    fireEvent.change(testcaseInput, { target: { value: 'c' } })

    fireEvent.click(screen.getByRole('button', { name: 'Push 3 waivers to Greenwave' }))

    await waitFor(() => {
      expect(screen.getByText('Some waivers failed to submit to Greenwave.')).toBeInTheDocument()
    })
    expect(screen.getByText('c: 500')).toBeInTheDocument()
    expect(screen.getByText('Waived: 2')).toBeInTheDocument()
    expect(screen.getByText('Waiver IDs: 101, 102')).toBeInTheDocument()

    // Form stays open and selection is automatically reduced to ['c'] only
    expect(screen.queryByRole('button', { name: 'Remove a' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Remove b' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Remove c' })).toBeInTheDocument()
    expect(testcaseInput).toHaveValue('')

    // Clicking retry pushes ONLY testcase=c
    const retryButton = screen.getByRole('button', { name: 'Push to Greenwave' })
    fireEvent.click(retryButton)

    await waitFor(() => expect(postSpy).toHaveBeenCalledTimes(2))
    expect(postSpy).toHaveBeenLastCalledWith(
      '/results/job-1/push/greenwave?subject_identifier=pkg-1.0&waiver_comment=&product_version=prod-1.0&testcase=c',
    )
    await waitFor(() => {
      expect(screen.getByText('Submitted waiver to Greenwave.')).toBeInTheDocument()
    })
    expect(screen.getByText('Waiver IDs: 103')).toBeInTheDocument()
  })

  it('promotes an auto-filled or typed testcase into chips and locks edits.testcase when toggling a 2nd candidate', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: 'ci.gating.storage',
        recommendation_reason: 'matched_job_blocking',
        candidates: [
          {
            testcase: ' ci.gating.storage ',
            status: 'failed',
            score: 120,
            matched_job: true,
            in_policy: true,
          },
          {
            testcase: 'ci.gating.network',
            status: 'missing',
            score: 80,
            in_policy: true,
          },
        ],
      }) as never,
    )

    const state = makeReportState({
      result: makeResult(),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: '',
          product_version: 'prod-1.0',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    await waitFor(() =>
      expect(screen.getByLabelText('Testcase (required)')).toHaveValue('ci.gating.storage'),
    )

    fireEvent.click(screen.getByRole('button', { name: /Policy testcases \(2\)/ }))
    // Trimmed candidate comparison marks storage as selected even with surrounding whitespace
    expect(screen.getByRole('button', { name: /ci\.gating\.storage/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    )

    // Toggling network promotes auto-filled storage into chips alongside network and clears the input
    fireEvent.click(screen.getByRole('button', { name: /ci\.gating\.network/ }))
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByRole('button', { name: 'Remove ci.gating.storage' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove ci.gating.network' })).toBeInTheDocument()
    expect(screen.getByText('(2 selected)')).toBeInTheDocument()

    // Removing storage chip keeps input empty (edits.testcase locked to '') instead of reviving auto-fill
    fireEvent.click(screen.getByRole('button', { name: 'Remove ci.gating.storage' }))
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.queryByRole('button', { name: 'Remove ci.gating.storage' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Remove ci.gating.network' })).toBeInTheDocument()
  })

  it('clears default testcase on partial failure even when edits.testcase was undefined so waived testcase is never re-sent on retry', async () => {
    getSpy.mockResolvedValueOnce(
      makeSuggestionsResponse({
        recommended_testcase: '',
        recommendation_reason: 'ambiguous',
        candidates: [
          {
            testcase: 'ci.job.failed-1',
            status: 'failed',
            score: 100,
            matched_job: true,
            in_policy: true,
          },
          {
            testcase: 'ci.job.failed-2',
            status: 'failed',
            score: 90,
            matched_job: true,
            in_policy: true,
          },
        ],
      }) as never,
    )
    postSpy
      .mockResolvedValueOnce({
        success: false,
        message: 'Submitted 2 of 3 waivers to Greenwave',
        waived: 2,
        errors: ['ci.job.failed-2: 500'],
        details: {
          waiver_ids: [201, 202],
          testcases: ['ci.job.failed-1', 'ci.job.failed-2', 'cnv-e2e-tier2'],
          waived_testcases: ['ci.job.failed-1', 'cnv-e2e-tier2'],
          failed_testcases: ['ci.job.failed-2'],
        },
      } as never)
      .mockResolvedValueOnce({
        success: true,
        message: 'Submitted waiver to Greenwave',
        waived: 1,
        details: {
          waiver_ids: [203],
          testcases: ['ci.job.failed-2'],
          waived_testcases: ['ci.job.failed-2'],
          failed_testcases: [],
        },
      } as never)

    // Explicit testcase template resolves to 'cnv-e2e-tier2' while edits.testcase remains undefined
    const state = makeReportState({
      result: makeResult({ job_name: 'cnv-e2e-tier2' }),
      capabilities: makeCapabilities({
        greenwave_policy_configured: true,
        greenwave_defaults: {
          subject_identifier: 'pkg-{build_number}',
          testcase: '{job_name}',
          product_version: 'prod-1.0',
          waiver_comment: '',
        },
      }),
    })

    render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    expect(await screen.findByText('Policy testcases (2)')).toBeInTheDocument()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('cnv-e2e-tier2')

    // Select all failed adds both chips without touching edits.testcase (remains undefined)
    fireEvent.click(screen.getByRole('button', { name: 'Select all failed for this job (2)' }))
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('cnv-e2e-tier2')
    expect(screen.getByRole('button', { name: 'Push 3 waivers to Greenwave' })).toBeEnabled()

    fireEvent.click(screen.getByRole('button', { name: 'Push 3 waivers to Greenwave' }))

    await waitFor(() => {
      expect(screen.getByText('Some waivers failed to submit to Greenwave.')).toBeInTheDocument()
    })
    // Input is cleared & locked to '' so default 'cnv-e2e-tier2' is NOT re-injected on retry
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('')
    expect(screen.getByRole('button', { name: 'Remove ci.job.failed-2' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Remove ci.job.failed-1' })).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Push to Greenwave' }))

    await waitFor(() => expect(postSpy).toHaveBeenCalledTimes(2))
    expect(postSpy).toHaveBeenLastCalledWith(
      '/results/job-1/push/greenwave?subject_identifier=pkg-42&waiver_comment=&product_version=prod-1.0&testcase=ci.job.failed-2',
    )
  })

  it('resets selectedTestcases and edits when switching job or child scope', () => {
    const state = makeReportState({
      result: makeResult({ job_name: 'root-job', build_number: 42 }),
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: '{job_name}-{build_number}',
          testcase: '',
          product_version: 'prod-1.0',
          waiver_comment: '',
        },
      }),
    })

    const { rerender } = render(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" />
      </StateCtx.Provider>,
    )

    fireEvent.change(screen.getByLabelText('Subject identifier (required)'), {
      target: { value: 'custom-subject-root' },
    })
    const testcaseInput = screen.getByLabelText('Testcase (required)')
    fireEvent.change(testcaseInput, { target: { value: 'root.tc.one' } })
    fireEvent.keyDown(testcaseInput, { key: 'Enter' })

    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('custom-subject-root')
    expect(screen.getByRole('button', { name: 'Remove root.tc.one' })).toBeInTheDocument()

    // Switch to child job scope -> edits and selectedTestcases both reset cleanly
    rerender(
      <StateCtx.Provider value={state}>
        <GreenwavePushForm jobId="job-1" childJobName="child-a" childBuildNumber={7} />
      </StateCtx.Provider>,
    )

    expect(screen.getByLabelText('Subject identifier (required)')).toHaveValue('child-a-7')
    expect(screen.queryByRole('button', { name: 'Remove root.tc.one' })).toBeNull()
    expect(screen.queryByTestId('selected-testcases')).toBeNull()
    expect(screen.getByLabelText('Testcase (required)')).toHaveValue('child-a')
  })
})
