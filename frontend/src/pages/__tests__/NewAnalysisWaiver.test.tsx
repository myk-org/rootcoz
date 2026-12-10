import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AuthProvider } from '@/lib/AuthProvider'
import { NewAnalysisPage } from '@/pages/NewAnalysisPage'
import { resetProviderCatalogCache } from '@/lib/providerCatalog'

const get = vi.fn()
const post = vi.fn()
vi.mock('@/lib/api', async (importActual) => ({
  ...(await importActual<typeof import('@/lib/api')>()),
  api: { get: (...args: unknown[]) => get(...args), post: (...args: unknown[]) => post(...args) },
}))

const defaults = {
  ai_provider: 'openai',
  ai_model: 'gpt',
  ai_call_timeout: 10,
  tests_repo_url: '',
  additional_repos: [],
  peer_ai_configs: [],
  peer_analysis_max_rounds: 3,
  jira_enabled: false,
  jira_url: '',
  jira_project_key: '',
  get_job_artifacts: false,
  jenkins_artifacts_max_size_mb: 50,
  wait_for_completion: false,
  poll_interval_minutes: 2,
  max_wait_minutes: 0,
}

function setupApi() {
  get.mockImplementation(async (path: string) => {
    if (path === '/api/auth/me') {
      return {
        username: 'alice',
        role: 'operator',
        is_admin: false,
        can_view_reports: true,
        can_use_server_providers: false,
      }
    }
    if (path === '/api/user/tokens') {
      return { github_token: '', jira_email: '', jira_token: '' }
    }
    if (path.startsWith('/api/ai-models')) {
      return {
        providers: {
          openai: [{ id: 'gpt', name: 'GPT', provider: 'openai', credential_sources: ['user'] }],
        },
        provider_status: {},
      }
    }
    return defaults
  })
  post.mockResolvedValue({ job_id: 'job-123' })
}

HTMLElement.prototype.hasPointerCapture = () => false
HTMLElement.prototype.setPointerCapture = () => {}
HTMLElement.prototype.releasePointerCapture = () => {}
HTMLElement.prototype.scrollIntoView = () => {}

afterEach(() => {
  act(() => resetProviderCatalogCache())
  get.mockReset()
  post.mockReset()
})

async function renderPageWithPasteXml() {
  setupApi()
  const user = userEvent.setup()
  render(
    <AuthProvider>
      <MemoryRouter>
        <NewAnalysisPage />
      </MemoryRouter>
    </AuthProvider>,
  )
  await user.click(await screen.findByRole('button', { name: 'Paste XML' }))
  fireEvent.change(screen.getByPlaceholderText('Paste JUnit XML content...'), {
    target: { value: '<testsuite name="suite-1"><testcase name="t1"/></testsuite>' },
  })
  await user.click(screen.getByRole('button', { name: /greenwave \/ waiver/i }))

  return {
    user,
    subjectType: screen.getByLabelText('Subject type'),
    subjectIdentifier: screen.getByLabelText('Subject identifier'),
    productVersion: screen.getByLabelText('Product version'),
    testcases: screen.getByLabelText('Testcases'),
    submitButton: screen.getByRole('button', { name: 'Submit Analysis' }),
  }
}

describe('NewAnalysisPage Greenwave / Waiver section', () => {
  it('omits waiver from the payload when all four fields are blank', async () => {
    const { user, submitButton } = await renderPageWithPasteXml()

    await waitFor(() => expect(submitButton).toBeEnabled())
    await user.click(submitButton)

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1))
    const [, body] = post.mock.calls[0] as [string, Record<string, unknown>]
    expect('waiver' in body).toBe(false)
  })

  it('shows an inline error and blocks submit when only some waiver fields are filled, then unblocks when cleared or completed', async () => {
    const { user, subjectType, subjectIdentifier, productVersion, testcases, submitButton } =
      await renderPageWithPasteXml()

    await waitFor(() => expect(submitButton).toBeEnabled())

    fireEvent.change(subjectType, { target: { value: 'product-build' } })
    expect(screen.getByRole('alert')).toHaveTextContent(/all four waiver fields/i)
    expect(submitButton).toBeDisabled()

    // Clearing back to blank removes the error and re-enables submit
    fireEvent.change(subjectType, { target: { value: '   ' } })
    expect(screen.queryByRole('alert')).toBeNull()
    expect(submitButton).toBeEnabled()

    // Filling all 4 fields clears the error and submits deduplicated trimmed testcases
    fireEvent.change(subjectType, { target: { value: ' product-build ' } })
    fireEvent.change(subjectIdentifier, { target: { value: ' my-package-1.0.0-1 ' } })
    fireEvent.change(productVersion, { target: { value: ' product-1.0 ' } })
    fireEvent.change(testcases, {
      target: { value: ' suite.tier1.a \n\n  suite.tier1.b\nsuite.tier1.a\n  ' },
    })

    expect(screen.queryByRole('alert')).toBeNull()
    expect(submitButton).toBeEnabled()
    await user.click(submitButton)

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1))
    expect(post).toHaveBeenCalledWith(
      '/analyze',
      expect.objectContaining({
        waiver: {
          subject_type: 'product-build',
          subject_identifier: 'my-package-1.0.0-1',
          product_version: 'product-1.0',
          testcases: ['suite.tier1.a', 'suite.tier1.b'],
        },
      }),
    )
  })

  it('enforces max 50 non-empty testcase lines before deduplication', async () => {
    const { subjectType, subjectIdentifier, productVersion, testcases, submitButton } =
      await renderPageWithPasteXml()

    fireEvent.change(subjectType, { target: { value: 'product-build' } })
    fireEvent.change(subjectIdentifier, { target: { value: 'pkg-1.0' } })
    fireEvent.change(productVersion, { target: { value: 'product-1.0' } })

    const fiftyWithBlanks = [
      ...Array.from({ length: 50 }, (_, i) => `suite.tc.${i + 1}`),
      '   ',
      '',
    ].join('\n')
    fireEvent.change(testcases, { target: { value: fiftyWithBlanks } })
    expect(screen.queryByRole('alert')).toBeNull()
    expect(submitButton).toBeEnabled()

    // 51 raw non-empty lines fails even when the 51st is a duplicate (50 unique)
    const fiftyOneWithDupe = [
      ...Array.from({ length: 50 }, (_, i) => `suite.tc.${i + 1}`),
      'suite.tc.1',
    ].join('\n')
    fireEvent.change(testcases, { target: { value: fiftyOneWithDupe } })
    expect(screen.getByRole('alert')).toHaveTextContent(/at most 50 testcases.*currently 51/i)
    expect(submitButton).toBeDisabled()
  })

  it('shows inline validation errors and blocks submit when waiver fields exceed backend length limits', async () => {
    const { subjectType, subjectIdentifier, productVersion, testcases, submitButton } =
      await renderPageWithPasteXml()

    const setValid = () => {
      fireEvent.change(subjectType, { target: { value: 'product-build' } })
      fireEvent.change(subjectIdentifier, { target: { value: 'pkg-1.0' } })
      fireEvent.change(productVersion, { target: { value: 'product-1.0' } })
      fireEvent.change(testcases, { target: { value: 'suite.tc.1' } })
    }

    setValid()
    await waitFor(() => expect(submitButton).toBeEnabled())

    fireEvent.change(subjectType, { target: { value: 'a'.repeat(257) } })
    expect(screen.getByRole('alert')).toHaveTextContent(/subject type.*256/i)
    expect(submitButton).toBeDisabled()

    setValid()
    fireEvent.change(subjectIdentifier, { target: { value: 'b'.repeat(513) } })
    expect(screen.getByRole('alert')).toHaveTextContent(/subject identifier.*512/i)
    expect(submitButton).toBeDisabled()

    setValid()
    fireEvent.change(productVersion, { target: { value: 'c'.repeat(257) } })
    expect(screen.getByRole('alert')).toHaveTextContent(/product version.*256/i)
    expect(submitButton).toBeDisabled()

    setValid()
    fireEvent.change(testcases, { target: { value: `suite.ok\n${'d'.repeat(513)}` } })
    expect(screen.getByRole('alert')).toHaveTextContent(/each testcase.*512/i)
    expect(submitButton).toBeDisabled()

    setValid()
    expect(screen.queryByRole('alert')).toBeNull()
    expect(submitButton).toBeEnabled()
  })

  it('includes waiver in Jenkins analysis submissions as well', async () => {
    setupApi()
    const user = userEvent.setup()
    render(
      <AuthProvider>
        <MemoryRouter>
          <NewAnalysisPage />
        </MemoryRouter>
      </AuthProvider>,
    )

    await user.type(await screen.findByPlaceholderText('folder/job-name'), 'nightly-job')
    await user.type(screen.getByPlaceholderText('123'), '12')
    await user.click(screen.getByRole('button', { name: /greenwave \/ waiver/i }))

    fireEvent.change(screen.getByLabelText('Subject type'), { target: { value: 'product-build' } })
    fireEvent.change(screen.getByLabelText('Subject identifier'), { target: { value: 'pkg-2.0' } })
    fireEvent.change(screen.getByLabelText('Product version'), { target: { value: 'product-2.0' } })
    fireEvent.change(screen.getByLabelText('Testcases'), { target: { value: 'suite.smoke' } })

    const submitButton = screen.getByRole('button', { name: 'Submit Analysis' })
    await waitFor(() => expect(submitButton).toBeEnabled())
    await user.click(submitButton)

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1))
    expect(post).toHaveBeenCalledWith(
      '/analyze',
      expect.objectContaining({
        type: 'jenkins',
        job_name: 'nightly-job',
        build_number: 12,
        waiver: {
          subject_type: 'product-build',
          subject_identifier: 'pkg-2.0',
          product_version: 'product-2.0',
          testcases: ['suite.smoke'],
        },
      }),
    )
  })
})
