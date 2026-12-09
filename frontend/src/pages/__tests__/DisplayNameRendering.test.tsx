import { beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { api } from '@/lib/api'
import { ReportPage } from '@/pages/ReportPage'
import { StatusPage } from '@/pages/StatusPage'
import { ChatPage } from '@/pages/ChatPage'
import type { ResultResponse } from '@/types'

Element.prototype.scrollIntoView = vi.fn()

vi.mock('@/lib/api', () => ({
  api: {
    get: vi.fn(),
    post: vi.fn().mockResolvedValue({}),
    delete: vi.fn().mockResolvedValue({}),
  },
  ApiError: class extends Error {},
}))
vi.mock('@/lib/useSSE', () => ({ useSSE: vi.fn() }))
vi.mock('@/lib/auth', () => ({
  useAuth: () => ({ role: 'operator', isOperator: true, isAdmin: false, isViewer: false, username: 'alice', authenticated: true, canUseServerProviders: true }),
}))
vi.mock('@/lib/providerCatalog', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/providerCatalog')>()
  const emptyCatalog = {
    providerKeys: [],
    providers: {},
    enabled: [],
    providerStatus: {},
    originalIds: {},
    settled: true,
    loaded: true,
  }
  return {
    ...actual,
    useProviderCatalog: () => emptyCatalog,
    useCatalogProviderLabels: (extraIds: Iterable<string | null | undefined> = []) => ({
      ...emptyCatalog,
      providerLabels: actual.useProviderLabels(emptyCatalog.providerKeys, extraIds, emptyCatalog.originalIds),
    }),
  }
})

function makeResultResponse(overrides: Partial<ResultResponse> = {}): ResultResponse {
  return {
    job_id: 'job-759',
    build_url: 'https://ci.example.com/job/cli-suite/310/',
    jenkins_url: 'https://ci.example.com/job/cli-suite/310/',
    status: 'completed',
    created_at: '2026-01-01T00:00:00Z',
    base_url: null,
    result_url: null,
    result: {
      job_id: 'job-759',
      job_name: 'cli-suite',
      display_name: 'cli-suite-8.3.3-ga-direct',
      build_number: 310,
      build_url: 'https://ci.example.com/job/cli-suite/310/',
      jenkins_url: 'https://ci.example.com/job/cli-suite/310/',
      status: 'completed',
      summary: '1 failure',
      ai_provider: '',
      ai_model: '',
      request_params: { analysis_type: 'file', ai_provider: '', ai_model: '' },
      failures: [
        {
          id: 'f-1',
          test_name: 'tests.test_one',
          error: 'boom',
          analysis: { classification: 'PRODUCT BUG', pattern: '', affected_tests: ['tests.test_one'], details: '', artifacts_evidence: '' },
          error_signature: 'sig-1',
        },
      ],
      child_job_analyses: [],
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
      datadog: true,
      exporters: [{ name: 'datadog', display_name: 'Datadog', enabled: true, allow_unreviewed_push: true }],
    },
    ...overrides,
  }
}

describe('Separate display_name and stable job_name rendering (#759)', () => {
  beforeEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  it('ReportPage renders display_name in heading, stable job_name badge, build #310 and CI Build link', async () => {
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === '/results/job-759') return makeResultResponse()
      if (path === '/results/job-759/comments') return { comments: [], reviews: {} }
      if (path === '/api/ai-models') return { providers: {} }
      if (path.startsWith('/history/classifications')) return { classifications: [] }
      if (path === '/results/job-759/enrich-comments') return { enrichments: {} }
      throw new Error(`Unexpected request: ${path}`)
    })

    render(
      <MemoryRouter initialEntries={['/results/job-759']}>
        <Routes><Route path="/results/:jobId" element={<ReportPage />} /></Routes>
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: 'cli-suite-8.3.3-ga-direct' })).toBeInTheDocument()
    expect(screen.getByTestId('stable-job-name')).toHaveTextContent('cli-suite')
    const buildLink = screen.getByRole('link', { name: '#310' })
    expect(buildLink).toHaveAttribute('href', 'https://ci.example.com/job/cli-suite/310/')
    const ciLink = screen.getByRole('link', { name: /CI Build/i })
    expect(ciLink).toHaveAttribute('href', 'https://ci.example.com/job/cli-suite/310/')
  })

  it('StatusPage renders both NAME and stable JOB rows when display_name differs from job_name', async () => {
    const failedRes = makeResultResponse({ status: 'failed' })
    failedRes.result!.status = 'failed'
    vi.mocked(api.get).mockResolvedValueOnce(failedRes)

    render(
      <MemoryRouter initialEntries={['/status/job-759']}>
        <Routes><Route path="/status/:jobId" element={<StatusPage />} /></Routes>
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: 'cli-suite-8.3.3-ga-direct' })).toBeInTheDocument()
    expect(screen.getByText('NAME')).toBeInTheDocument()
    expect(screen.getByText('JOB')).toBeInTheDocument()
    expect(screen.getByText('cli-suite')).toBeInTheDocument()
  })

  it('ChatPage renders display_name and build number in header', async () => {
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === '/results/job-759') {
        return {
          result: {
            job_name: 'cli-suite',
            display_name: 'cli-suite-8.3.3-ga-direct',
            build_number: 310,
            summary: '1 failure',
            ai_provider: 'openai',
            ai_model: 'gpt',
          },
        }
      }
      if (path.startsWith('/api/ai-models')) return { providers: {} }
      return { messages: [], total: 0 }
    })

    render(
      <MemoryRouter initialEntries={['/chat/job-759']}>
        <Routes><Route path="/chat/:jobId" element={<ChatPage />} /></Routes>
      </MemoryRouter>,
    )

    expect(await screen.findByRole('heading', { name: 'Chat: cli-suite-8.3.3-ga-direct #310' })).toBeInTheDocument()
  })
})
