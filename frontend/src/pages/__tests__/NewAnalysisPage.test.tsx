import { StrictMode } from 'react'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiError } from '@/lib/api'
import { AuthProvider } from '@/lib/AuthProvider'
import { NewAnalysisPage } from '@/pages/NewAnalysisPage'
import { ReAnalyzeDialog } from '@/pages/report/ReAnalyzeDialog'
import { resetProviderCatalogCache } from '@/lib/providerCatalog'
import type { AnalysisResult, RepoEntry } from '@/types'
import { useJobUrlPaste, type PastedJobNavigationState } from '@/lib/useJobUrlPaste'

const get = vi.fn()
const post = vi.fn()
vi.mock('@/lib/api', async (importActual) => ({
  ...(await importActual<typeof import('@/lib/api')>()),
  api: { get: (...args: unknown[]) => get(...args), post: (...args: unknown[]) => post(...args) },
}))

const baseDefaults = {
  ai_provider: 'openai',
  ai_model: 'gpt',
  ai_call_timeout: 10,
  tests_repo_url: '',
  analysis_repos: [] as RepoEntry[],
  fix_target_repos: [] as RepoEntry[],
  fix_target_include_analysis_repos: false,
  additional_repos: [] as RepoEntry[],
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
  jenkins_url: 'https://default-jenkins.example.com',
  prow_url: 'https://default-prow.example.com',
  gcs_bucket: 'default-bucket',
}

function setupApi(defaultsPromise?: Promise<typeof baseDefaults>) {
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
    if (path === '/api/default-server-settings' && defaultsPromise) {
      return defaultsPromise
    }
    return baseDefaults
  })
  post.mockResolvedValue({ job_id: 'job-123' })
}

function LocationStateSpy() {
  const location = useLocation()
  const navigate = useNavigate()
  return (
    <>
      <div data-testid="loc-state">{JSON.stringify(location.state)}</div>
      <div data-testid="loc-search">{location.search}</div>
      <button type="button" onClick={() => navigate(-1)}>Go back</button>
    </>
  )
}

function PasteEnabledPage() {
  useJobUrlPaste()
  return (
    <>
      <LocationStateSpy />
      <NewAnalysisPage />
    </>
  )
}

function dispatchWindowPaste(text: string) {
  const event = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent
  Object.defineProperty(event, 'clipboardData', {
    value: {
      getData: (type: string) => (type === 'text/plain' ? text : ''),
    },
  })
  window.dispatchEvent(event)
  return event
}

HTMLElement.prototype.hasPointerCapture = () => false
HTMLElement.prototype.setPointerCapture = () => {}
HTMLElement.prototype.releasePointerCapture = () => {}
HTMLElement.prototype.scrollIntoView = () => {}

let granted = false

afterEach(() => {
  act(() => resetProviderCatalogCache())
  get.mockReset()
  post.mockReset()
  granted = false
})

describe('NewAnalysisPage Job URL Paste & Quick-Fill', () => {
  it('consumes Jenkins location.state under StrictMode, clears state, shows sanitized banner, and never auto-submits', async () => {
    setupApi()
    const initialState: PastedJobNavigationState = {
      pasteId: 'paste-1',
      pastedJob: {
        type: 'jenkins',
        jenkinsUrl: 'https://custom-jenkins.example.com',
        jobName: 'folder/my-job',
        buildNumber: 456,
      },
    }

    render(
      <StrictMode>
        <AuthProvider>
          <MemoryRouter initialEntries={[{ pathname: '/new-analysis', state: initialState }]}>
            <Routes>
              <Route
                path="/new-analysis"
                element={
                  <>
                    <LocationStateSpy />
                    <NewAnalysisPage />
                  </>
                }
              />
            </Routes>
          </MemoryRouter>
        </AuthProvider>
      </StrictMode>,
    )

    await waitFor(() => {
      expect((screen.getByPlaceholderText('folder/job-name') as HTMLInputElement).value).toBe(
        'folder/my-job',
      )
    })
    expect((screen.getByPlaceholderText('123') as HTMLInputElement).value).toBe('456')
    expect(
      (screen.getByPlaceholderText('https://jenkins.example.com (overrides server default)') as HTMLInputElement).value,
    ).toBe('https://custom-jenkins.example.com')

    const status = screen.getByRole('status')
    expect(status).toHaveTextContent('Auto-filled Jenkins job folder/my-job #456')
    expect(status).not.toHaveTextContent('https://custom-jenkins.example.com')
    expect(screen.getByTestId('loc-state').textContent).toBe('null')
    expect(post).not.toHaveBeenCalled()

    // Dismiss banner
    await userEvent.setup().click(screen.getByRole('button', { name: 'Dismiss auto-fill notice' }))
    expect(screen.queryByRole('status')).toBeNull()
  })

  it('does not clobber pasted jenkinsUrl, prowUrl, or gcsBucket when server defaults resolve after paste', async () => {
    let resolveDefaults!: (value: typeof baseDefaults) => void
    const defaultsPromise = new Promise<typeof baseDefaults>((resolve) => {
      resolveDefaults = resolve
    })
    setupApi(defaultsPromise)

    const initialState: PastedJobNavigationState = {
      pasteId: 'paste-prow-race',
      pastedJob: {
        type: 'prow',
        prowUrl: 'https://prow.custom.org',
        gcsBucket: 'custom-bucket',
        gcsPrefix: 'logs/custom-job/9876543210987654321',
        prowJobName: 'custom-job',
        buildId: '9876543210987654321',
      },
    }

    render(
      <AuthProvider>
        <MemoryRouter initialEntries={[{ pathname: '/new-analysis', state: initialState }]}>
          <Routes>
            <Route path="/new-analysis" element={<NewAnalysisPage />} />
          </Routes>
        </MemoryRouter>
      </AuthProvider>,
    )

    // Defaults are still loading, now resolve them after state was applied
    await act(async () => {
      resolveDefaults(baseDefaults)
      await defaultsPromise
    })

    await waitFor(() => {
      expect(
        (screen.getByPlaceholderText('pull-kubevirt-e2e-k8s-1.36-sig-operator') as HTMLInputElement)
          .value,
      ).toBe('custom-job')
    })
    expect((screen.getByPlaceholderText('2072664659076321280') as HTMLInputElement).value).toBe(
      '9876543210987654321',
    )
    expect(
      (screen.getByPlaceholderText('https://prow.ci.kubevirt.io (overrides server default)') as HTMLInputElement).value,
    ).toBe('https://prow.custom.org')
    expect(
      (screen.getByPlaceholderText('kubevirt-prow (overrides server default)') as HTMLInputElement)
        .value,
    ).toBe('custom-bucket')
    expect(
      (
        screen.getByPlaceholderText(
          'Auto-resolved (override: pr-logs/pull/org_repo/pr/job/build)',
        ) as HTMLInputElement
      ).value,
    ).toBe('logs/custom-job/9876543210987654321')
  })

  it('direct GCS paste inherits server default prow_url and resets prior custom prowUrl on sequential re-paste', async () => {
    setupApi()

    render(
      <AuthProvider>
        <MemoryRouter initialEntries={['/new-analysis']}>
          <Routes>
            <Route path="/new-analysis" element={<PasteEnabledPage />} />
          </Routes>
        </MemoryRouter>
      </AuthProvider>,
    )

    // Wait for defaults to finish loading
    await screen.findByLabelText('Paste a Jenkins or Prow job URL')

    // First paste a custom Prow Deck URL
    act(() => {
      dispatchWindowPaste('https://prow.custom.org/view/gs/custom-bucket/logs/first-job/11111')
    })

    await waitFor(() => {
      expect(
        (screen.getByPlaceholderText('https://prow.ci.kubevirt.io (overrides server default)') as HTMLInputElement).value,
      ).toBe('https://prow.custom.org')
    })

    // Second paste a direct GCS URL (prowUrl === '') -> must reset to server default prow_url
    act(() => {
      dispatchWindowPaste('https://storage.googleapis.com/gcs-bucket/logs/second-job/22222')
    })

    await waitFor(() => {
      expect(
        (screen.getByPlaceholderText('pull-kubevirt-e2e-k8s-1.36-sig-operator') as HTMLInputElement)
          .value,
      ).toBe('second-job')
    })
    expect(
      (screen.getByPlaceholderText('https://prow.ci.kubevirt.io (overrides server default)') as HTMLInputElement).value,
    ).toBe('https://default-prow.example.com')
    expect(
      (screen.getByPlaceholderText('kubevirt-prow (overrides server default)') as HTMLInputElement)
        .value,
    ).toBe('gcs-bucket')
  })

  it('clears Jenkins credentials when pasting a different Jenkins host and preserves them on the same host', async () => {
    setupApi()
    const user = userEvent.setup()

    render(
      <AuthProvider>
        <MemoryRouter initialEntries={['/new-analysis']}>
          <Routes>
            <Route path="/new-analysis" element={<NewAnalysisPage />} />
          </Routes>
        </MemoryRouter>
      </AuthProvider>,
    )

    const quickFill = (await screen.findByLabelText(
      'Paste a Jenkins or Prow job URL',
    )) as HTMLInputElement
    const userInput = screen.getByPlaceholderText('Username') as HTMLInputElement
    const passInput = screen.getByPlaceholderText('API token') as HTMLInputElement
    const urlInput = screen.getByPlaceholderText(
      'https://jenkins.example.com (overrides server default)',
    ) as HTMLInputElement

    // Server default is https://default-jenkins.example.com
    await waitFor(() => expect(urlInput.value).toBe('https://default-jenkins.example.com'))
    await user.type(userInput, 'alice')
    await user.type(passInput, 'demo-pass-1')

    // Paste another job on the SAME host -> credentials preserved
    fireEvent.paste(quickFill, {
      clipboardData: {
        getData: () => 'https://default-jenkins.example.com/job/same-host-job/10/',
      },
    })
    await waitFor(() => {
      expect((screen.getByPlaceholderText('folder/job-name') as HTMLInputElement).value).toBe(
        'same-host-job',
      )
    })
    expect(userInput.value).toBe('alice')
    expect(passInput.value).toBe('demo-pass-1')

    // Paste a job on a DIFFERENT host -> credentials cleared
    fireEvent.paste(quickFill, {
      clipboardData: {
        getData: () => 'https://other-jenkins.example.com/job/other-host-job/20/',
      },
    })
    await waitFor(() => {
      expect((screen.getByPlaceholderText('folder/job-name') as HTMLInputElement).value).toBe(
        'other-host-job',
      )
    })
    expect(urlInput.value).toBe('https://other-jenkins.example.com')
    expect(userInput.value).toBe('')
    expect(passInput.value).toBe('')

    // Clearing Jenkins URL while credentials are populated and then pasting a server clears them too
    await user.clear(urlInput)
    await user.type(userInput, 'bob')
    await user.type(passInput, 'demo-token-2')
    fireEvent.paste(quickFill, {
      clipboardData: {
        getData: () => 'https://third-jenkins.example.org/job/third-job/30/',
      },
    })
    await waitFor(() => {
      expect((screen.getByPlaceholderText('folder/job-name') as HTMLInputElement).value).toBe(
        'third-job',
      )
    })
    expect(urlInput.value).toBe('https://third-jenkins.example.org')
    expect(userInput.value).toBe('')
    expect(passInput.value).toBe('')
  })

  it('sends explicit empty Jenkins credentials when submitting a cross-origin pasted URL, and omits them for the server default origin', async () => {
    setupApi()
    const user = userEvent.setup()

    render(
      <AuthProvider>
        <MemoryRouter initialEntries={['/new-analysis']}>
          <Routes>
            <Route path="/new-analysis" element={<NewAnalysisPage />} />
            <Route path="/status/:jobId" element={<div>Status Page</div>} />
          </Routes>
        </MemoryRouter>
      </AuthProvider>,
    )

    const quickFill = (await screen.findByLabelText(
      'Paste a Jenkins or Prow job URL',
    )) as HTMLInputElement
    const urlInput = screen.getByPlaceholderText(
      'https://jenkins.example.com (overrides server default)',
    ) as HTMLInputElement
    await waitFor(() => expect(urlInput.value).toBe('https://default-jenkins.example.com'))

    // Paste cross-origin Jenkins URL and submit -> explicit empty credentials prevent server secret inheritance
    fireEvent.paste(quickFill, {
      clipboardData: {
        getData: () => 'https://other-jenkins.example.org/job/ext-job/55/',
      },
    })
    await waitFor(() => expect(urlInput.value).toBe('https://other-jenkins.example.org'))
    const submitBtn = screen.getByRole('button', { name: 'Submit Analysis' })
    await waitFor(() => expect(submitBtn).toBeEnabled())
    await user.click(submitBtn)

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1))
    expect(post).toHaveBeenCalledWith(
      '/analyze',
      expect.objectContaining({
        type: 'jenkins',
        jenkins_url: 'https://other-jenkins.example.org',
        jenkins_user: '',
        jenkins_password: '',
      }),
    )
  })

  it('quick-fill onPaste prevents default and never leaks credentials into DOM on valid or invalid pastes', async () => {
    setupApi()
    const { container } = render(
      <AuthProvider>
        <MemoryRouter initialEntries={['/new-analysis']}>
          <Routes>
            <Route path="/new-analysis" element={<NewAnalysisPage />} />
          </Routes>
        </MemoryRouter>
      </AuthProvider>,
    )

    const quickFill = (await screen.findByLabelText(
      'Paste a Jenkins or Prow job URL',
    )) as HTMLInputElement

    // Valid credential-bearing Jenkins URL
    const validPass = 'demo-pw-one'
    const validUrl = [
      'https://',
      'alice',
      ':',
      validPass,
      '@jenkins.example.com/job/my-job/5/?token=demo-tok-one#frag',
    ].join('')
    const validEvent = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent
    Object.defineProperty(validEvent, 'clipboardData', {
      value: {
        getData: () => validUrl,
      },
    })
    act(() => {
      quickFill.dispatchEvent(validEvent)
    })
    expect(validEvent.defaultPrevented).toBe(true)
    expect(quickFill.value).toBe('')
    expect(container.innerHTML).not.toContain(validPass)
    expect(container.innerHTML).not.toContain('demo-tok-one')
    expect((screen.getByPlaceholderText('folder/job-name') as HTMLInputElement).value).toBe(
      'my-job',
    )

    // Invalid credential-bearing plaintext Prow URL
    const invalidPass = 'demo-pw-two'
    const invalidUrl = [
      'http://',
      'alice',
      ':',
      invalidPass,
      '@prow.example.com/view/gs/bucket/logs/j/1',
    ].join('')
    const invalidEvent = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent
    Object.defineProperty(invalidEvent, 'clipboardData', {
      value: {
        getData: () => invalidUrl,
      },
    })
    act(() => {
      quickFill.dispatchEvent(invalidEvent)
    })
    expect(invalidEvent.defaultPrevented).toBe(true)
    expect(quickFill.value).toBe('')
    expect(container.innerHTML).not.toContain(invalidPass)
    expect(screen.getByRole('alert')).toHaveTextContent(/Unrecognized job URL/)
  })

  it('supports manual typing and Parse button in quick-fill input', async () => {
    setupApi()
    const user = userEvent.setup()

    render(
      <AuthProvider>
        <MemoryRouter initialEntries={['/new-analysis']}>
          <Routes>
            <Route path="/new-analysis" element={<NewAnalysisPage />} />
          </Routes>
        </MemoryRouter>
      </AuthProvider>,
    )

    const quickFill = (await screen.findByLabelText(
      'Paste a Jenkins or Prow job URL',
    )) as HTMLInputElement
    const parseBtn = screen.getByRole('button', { name: 'Parse' })

    await user.type(quickFill, 'not-a-job-url')
    await user.click(parseBtn)
    expect(screen.getByRole('alert')).toHaveTextContent(/Unrecognized job URL/)

    await user.clear(quickFill)
    await user.type(quickFill, 'https://jenkins.example.com/job/typed-job/77/')
    await user.click(parseBtn)

    await waitFor(() => {
      expect((screen.getByPlaceholderText('folder/job-name') as HTMLInputElement).value).toBe(
        'typed-job',
      )
    })
    expect(quickFill.value).toBe('')
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('persists ?source= tab in URL, falls back on invalid value, and preserves ?source=prow after global paste', async () => {
    setupApi()
    const user = userEvent.setup()

    const { unmount } = render(
      <AuthProvider>
        <MemoryRouter initialEntries={['/new-analysis?source=bogus']}>
          <Routes>
            <Route
              path="/new-analysis"
              element={
                <>
                  <LocationStateSpy />
                  <NewAnalysisPage />
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </AuthProvider>,
    )

    // Invalid ?source=bogus falls back to Jenkins tab
    expect(await screen.findByPlaceholderText('folder/job-name')).toBeInTheDocument()

    // Switch to Prow Job tab -> writes ?source=prow
    await user.click(screen.getByRole('button', { name: 'Prow Job' }))
    expect(screen.getByTestId('loc-search').textContent).toBe('?source=prow')
    expect(screen.getByPlaceholderText('pull-kubevirt-e2e-k8s-1.36-sig-operator')).toBeInTheDocument()

    // Switch back to Jenkins Job -> omits ?source=
    await user.click(screen.getByRole('button', { name: 'Jenkins Job' }))
    expect(screen.getByTestId('loc-search').textContent).toBe('')

    unmount()

    // Global Prow paste via location.state clears state while keeping ?source=prow in one navigate()
    const prowPasteState: PastedJobNavigationState = {
      pasteId: 'paste-prow-url-persist',
      pastedJob: {
        type: 'prow',
        prowUrl: 'https://prow.custom.org',
        gcsBucket: 'custom-bucket',
        gcsPrefix: 'logs/custom-job/123456789',
        prowJobName: 'custom-job',
        buildId: '123456789',
      },
    }
    render(
      <StrictMode>
        <AuthProvider>
          <MemoryRouter initialEntries={[{ pathname: '/new-analysis', state: prowPasteState }]}>
            <Routes>
              <Route
                path="/new-analysis"
                element={
                  <>
                    <LocationStateSpy />
                    <NewAnalysisPage />
                  </>
                }
              />
            </Routes>
          </MemoryRouter>
        </AuthProvider>
      </StrictMode>,
    )

    await waitFor(() => {
      expect(
        (screen.getByPlaceholderText('pull-kubevirt-e2e-k8s-1.36-sig-operator') as HTMLInputElement)
          .value,
      ).toBe('custom-job')
    })
    expect(screen.getByTestId('loc-state').textContent).toBe('null')
    expect(screen.getByTestId('loc-search').textContent).toBe('?source=prow')
  })

  it('restores ?source= tab across browser Back navigation', async () => {
    setupApi()
    const user = userEvent.setup()

    render(
      <AuthProvider>
        <MemoryRouter initialEntries={['/new-analysis?source=prow', '/new-analysis?source=paste']}>
          <Routes>
            <Route
              path="/new-analysis"
              element={
                <>
                  <LocationStateSpy />
                  <NewAnalysisPage />
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </AuthProvider>,
    )

    expect(await screen.findByText('JUnit XML Content *')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Go back' }))

    expect(
      await screen.findByPlaceholderText('pull-kubevirt-e2e-k8s-1.36-sig-operator'),
    ).toBeInTheDocument()
    expect(screen.getByTestId('loc-search').textContent).toBe('?source=prow')
  })
})

// ---------------------------------------------------------------------------
// Paste XML: Job Name <-> UI binding (XML parsing itself is covered by junitXml.test.ts)
// ---------------------------------------------------------------------------

async function openPasteXmlTab() {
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
  return {
    user,
    jobNameInput: screen.getByLabelText('Job Name') as HTMLInputElement,
    xmlTextarea: screen.getByPlaceholderText('Paste JUnit XML content...'),
    submitButton: screen.getByRole('button', { name: 'Submit Analysis' }),
  }
}

describe('NewAnalysisPage Paste XML Job Name', () => {
  it('auto-prefills Job Name from root <testsuite name> and submits job_name', async () => {
    const { user, jobNameInput, xmlTextarea, submitButton } = await openPasteXmlTab()

    fireEvent.change(xmlTextarea, {
      target: { value: '<testsuite name="qe-ui-check-submit"><testcase name="t1"/></testsuite>' },
    })

    await waitFor(() => expect(jobNameInput.value).toBe('qe-ui-check-submit'))
    await waitFor(() => expect(submitButton).toBeEnabled())
    await user.click(submitButton)

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1))
    expect(post).toHaveBeenCalledWith(
      '/analyze',
      expect.objectContaining({
        type: 'file',
        job_name: 'qe-ui-check-submit',
      }),
    )
  })

  it('preserves a manual Job Name over later XML changes and re-enables auto-prefill once cleared', async () => {
    const { user, jobNameInput, xmlTextarea } = await openPasteXmlTab()

    fireEvent.change(xmlTextarea, { target: { value: '<testsuite name="initial-suite"/>' } })
    await waitFor(() => expect(jobNameInput.value).toBe('initial-suite'))

    await user.clear(jobNameInput)
    await user.type(jobNameInput, 'manual-override-name')
    fireEvent.change(xmlTextarea, { target: { value: '<testsuite name="later-suite"/>' } })
    await new Promise((resolve) => setTimeout(resolve, 200))
    expect(jobNameInput.value).toBe('manual-override-name')

    await user.clear(jobNameInput)
    fireEvent.change(xmlTextarea, { target: { value: '<testsuite name="suite-b"/>' } })
    await waitFor(() => expect(jobNameInput.value).toBe('suite-b'))
  })

  it('shows inline validation error and blocks submit for hostile explicit Job Name input', async () => {
    const { user, jobNameInput, xmlTextarea, submitButton } = await openPasteXmlTab()

    fireEvent.change(xmlTextarea, { target: { value: '<testsuite/>' } })
    await waitFor(() => expect(submitButton).toBeEnabled())

    await user.type(jobNameInput, '../etc/passwd')
    expect(jobNameInput.value).toBe('../etc/passwd')
    expect(jobNameInput).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('alert')).toHaveTextContent(/path separators/)
    expect(submitButton).toBeDisabled()

    await user.clear(jobNameInput)
    await user.type(jobNameInput, 'a/b')
    expect(jobNameInput.value).toBe('a/b')
    expect(screen.getByRole('alert')).toHaveTextContent(/path separators/)
    expect(submitButton).toBeDisabled()
    expect(post).not.toHaveBeenCalled()
  })
})

// ---------------------------------------------------------------------------
// Grant refresh races: revocation and refresh races must never wedge the forms
// ---------------------------------------------------------------------------

const serverModel = { id: 'sonnet', name: 'Sonnet', provider: 'claude', credential_sources: ['server'] }
const userModel = { id: 'gpt', name: 'GPT', provider: 'openai', credential_sources: ['user'] }
const grantDefaults = { ...baseDefaults, ai_provider: 'claude', ai_model: 'sonnet' }

function setupGrantApi() {
  get.mockImplementation(async (path: string) => {
    if (path === '/api/auth/me') {
      return {
        username: 'alice',
        role: 'reviewer',
        is_admin: false,
        can_view_reports: true,
        can_use_server_providers: granted,
      }
    }
    if (path === '/api/user/tokens') {
      return { github_token: '', jira_email: '', jira_token: '' }
    }
    if (path.startsWith('/api/ai-models')) {
      return { providers: { claude: [serverModel], openai: [userModel] }, provider_status: {} }
    }
    return grantDefaults
  })
  post.mockResolvedValue({ job_id: 'next' })
}

function grantFormsPage(result: AnalysisResult, showDialog: boolean) {
  return (
    <AuthProvider>
      <MemoryRouter>
        <section aria-label="New analysis">
          <NewAnalysisPage />
        </section>
        {showDialog && (
          <ReAnalyzeDialog open onOpenChange={() => {}} result={result} jobId="job" />
        )}
      </MemoryRouter>
    </AuthProvider>
  )
}

describe('NewAnalysisPage grant refresh races', () => {
  it('updates a mounted new-analysis picker and submit after grant and revoke without losing the server default', async () => {
    setupGrantApi()
    const user = userEvent.setup()
    render(
      <AuthProvider>
        <MemoryRouter>
          <NewAnalysisPage />
        </MemoryRouter>
      </AuthProvider>,
    )
    await user.click(await screen.findByRole('button', { name: 'AI Configuration' }))
    await user.click(screen.getByRole('button', { name: 'Paste XML' }))
    await user.type(screen.getByPlaceholderText('Paste JUnit XML content...'), '<testsuite/>')
    // The server default pair is server-only: without the grant it is unusable.
    expect(screen.getByRole('button', { name: 'Submit Analysis' })).toBeDisabled()
    expect(screen.getByText(/Server credentials are restricted/)).toBeInTheDocument()
    granted = true
    act(() => window.dispatchEvent(new Event('focus')))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Submit Analysis' })).toBeEnabled(),
    )
    // No switch overrides the user's own credentials: the grant alone decides.
    expect(screen.queryByRole('switch', { name: 'Use server credentials' })).not.toBeInTheDocument()
    const catalogCalls = get.mock.calls.filter(([path]) => path === '/api/ai-models').length
    granted = false
    act(() => window.dispatchEvent(new Event('focus')))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Submit Analysis' })).toBeDisabled(),
    )
    await waitFor(() =>
      expect(
        get.mock.calls.filter(([path]) => path === '/api/ai-models').length,
      ).toBeGreaterThan(catalogCalls),
    )
    await user.click(screen.getByRole('combobox', { name: 'AI Provider' }))
    const option = await screen.findByRole('option', { name: /Claude · Server$/ })
    expect(option).toHaveAttribute('data-disabled')
    expect(post).not.toHaveBeenCalled()
  })

  it('ignores an older granted /me after a newer revocation on mounted analysis forms', async () => {
    setupGrantApi()
    granted = true
    const result = {
      request_params: { ai_provider: 'claude', ai_model: 'sonnet' },
    } as unknown as AnalysisResult
    const { container, rerender } = render(grantFormsPage(result, false))
    const newForm = container.querySelector('section')!
    const user = userEvent.setup()
    await user.click(await within(newForm).findByRole('button', { name: 'AI Configuration' }))
    await user.click(within(newForm).getByRole('button', { name: 'Paste XML' }))
    await user.type(within(newForm).getByPlaceholderText('Paste JUnit XML content...'), '<testsuite/>')
    await waitFor(() =>
      expect(within(newForm).getByRole('button', { name: 'Submit Analysis' })).toBeEnabled(),
    )
    rerender(grantFormsPage(result, true))
    const reForm = await screen.findByRole('dialog')
    await waitFor(() =>
      expect(within(reForm).getByRole('button', { name: 'Re-Analyze' })).toBeEnabled(),
    )

    let resolveOlder!: (value: unknown) => void
    let resolveNewer!: (value: unknown) => void
    const older = new Promise((resolve) => {
      resolveOlder = resolve
    })
    const newer = new Promise((resolve) => {
      resolveNewer = resolve
    })
    let meCalls = 0
    get.mockImplementation((path: string) => {
      if (path === '/api/auth/me') return ++meCalls === 1 ? older : newer
      if (path === '/api/user/tokens')
        return Promise.resolve({ github_token: '', jira_email: '', jira_token: '' })
      if (path.startsWith('/api/ai-models'))
        return Promise.resolve({
          providers: { claude: [serverModel], openai: [userModel] },
          provider_status: {},
        })
      return Promise.resolve(grantDefaults)
    })
    act(() => window.dispatchEvent(new Event('focus')))
    act(() => window.dispatchEvent(new Event('focus')))
    await act(async () => {
      resolveNewer({
        username: 'alice',
        role: 'reviewer',
        is_admin: false,
        can_view_reports: true,
        can_use_server_providers: false,
      })
      await newer
    })
    await waitFor(() =>
      expect(
        within(newForm).getByRole('button', { name: 'Submit Analysis', hidden: true }),
      ).toBeDisabled(),
    )
    expect(within(reForm).getByRole('button', { name: 'Re-Analyze' })).toBeDisabled()
    await waitFor(() =>
      expect(get.mock.calls.filter(([p]) => p.startsWith('/api/ai-models')).length).toBeGreaterThan(1),
    )
    const catalogCalls = get.mock.calls.filter(([p]) =>
      p.startsWith('/api/ai-models'),
    ).length
    await act(async () => {
      resolveOlder({
        username: 'alice',
        role: 'reviewer',
        is_admin: false,
        can_view_reports: true,
        can_use_server_providers: true,
      })
      await older
    })
    expect(
      within(newForm).getByRole('button', { name: 'Submit Analysis', hidden: true }),
    ).toBeDisabled()
    expect(within(reForm).getByRole('button', { name: 'Re-Analyze' })).toBeDisabled()
    expect(get.mock.calls.filter(([p]) => p.startsWith('/api/ai-models'))).toHaveLength(catalogCalls)
  })

  it('keeps both active analysis forms enabled on focus network failure, then revokes on 401 and recovers', async () => {
    setupGrantApi()
    granted = true
    const result = {
      request_params: { ai_provider: 'claude', ai_model: 'sonnet' },
    } as unknown as AnalysisResult
    const { container, rerender } = render(grantFormsPage(result, false))
    const newForm = within(container.querySelector('section')!)
    const user = userEvent.setup()
    await user.click(await newForm.findByRole('button', { name: 'AI Configuration' }))
    await user.click(newForm.getByRole('button', { name: 'Paste XML' }))
    await user.type(newForm.getByPlaceholderText('Paste JUnit XML content...'), '<testsuite/>')
    rerender(grantFormsPage(result, true))
    const reForm = within(await screen.findByRole('dialog'))
    const submit = () => newForm.getByRole('button', { name: 'Submit Analysis', hidden: true })
    const reanalyze = () => reForm.getByRole('button', { name: 'Re-Analyze' })
    await waitFor(() => expect(submit()).toBeEnabled())
    await waitFor(() => expect(reanalyze()).toBeEnabled())

    for (const error of [new Error('offline'), new ApiError(503, 'unavailable', null)]) {
      get.mockImplementation((path: string) =>
        path === '/api/auth/me'
          ? Promise.reject(error)
          : path === '/api/user/tokens'
            ? Promise.resolve({ github_token: '', jira_email: '', jira_token: '' })
            : path.startsWith('/api/ai-models')
              ? Promise.resolve({
                  providers: { claude: [serverModel], openai: [userModel] },
                  provider_status: {},
                })
              : Promise.resolve(grantDefaults),
      )
      await act(async () => {
        window.dispatchEvent(new Event('focus'))
      })
      expect(submit()).toBeEnabled()
      expect(reanalyze()).toBeEnabled()
    }

    granted = false
    setupGrantApi()
    await act(async () => {
      window.dispatchEvent(new Event('focus'))
    })
    await waitFor(() => expect(submit()).toBeDisabled())
    expect(reanalyze()).toBeDisabled()
    granted = true
    await act(async () => {
      window.dispatchEvent(new Event('focus'))
    })
    await waitFor(() => expect(submit()).toBeEnabled())
    expect(reanalyze()).toBeEnabled()
    get.mockImplementation((path: string) =>
      path === '/api/auth/me'
        ? Promise.reject(new ApiError(401, 'unauthorized', null))
        : Promise.resolve(grantDefaults),
    )
    await act(async () => {
      window.dispatchEvent(new Event('focus'))
    })
    await waitFor(() => expect(submit()).toBeDisabled())
    expect(reanalyze()).toBeDisabled()
  })
  it('updates mounted re-analysis primary and peer eligibility on visibility grant changes', async () => {
    setupGrantApi()
    granted = true
    const result = {
      request_params: { ai_provider: 'claude', ai_model: 'sonnet', peer_ai_configs: [{ ai_provider: 'claude', ai_model: 'sonnet' }] },
    } as unknown as AnalysisResult
    render(
      <AuthProvider>
        <MemoryRouter>
          <ReAnalyzeDialog open onOpenChange={() => {}} result={result} jobId="job" />
        </MemoryRouter>
      </AuthProvider>,
    )
    await waitFor(() => expect(screen.getByRole('button', { name: 'Re-Analyze' })).toBeEnabled())
    granted = false
    act(() => document.dispatchEvent(new Event('visibilitychange')))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Re-Analyze' })).toBeDisabled())
    await userEvent.setup().click(screen.getByRole('combobox', { name: 'Peer 1 model' }))
    expect(screen.getByRole('option', { name: /sonnet.*Server/i })).toHaveAttribute('aria-disabled', 'true')
    granted = true
    await act(async () => {
      window.dispatchEvent(new Event('focus'))
    })
    await waitFor(() => expect(screen.getByRole('button', { name: 'Re-Analyze' })).toBeEnabled())
    expect(post).not.toHaveBeenCalled()
  })
})

// ---------------------------------------------------------------------------
// 422 duplicate-repo submit errors
// ---------------------------------------------------------------------------

/** Fill the form with two additional repos both named `shared-infra`, then submit. */
async function submitDuplicateRepos(rejection: unknown) {
  setupApi()
  post.mockRejectedValue(rejection)
  const user = userEvent.setup()
  render(
    <AuthProvider>
      <MemoryRouter>
        <NewAnalysisPage />
      </MemoryRouter>
    </AuthProvider>,
  )
  await user.click(await screen.findByRole('button', { name: 'Paste XML' }))
  await user.type(screen.getByPlaceholderText('Paste JUnit XML content...'), '<testsuite/>')
  await user.click(await screen.findByRole('button', { name: 'Source Repositories' }))
  const analysisReposSection = screen.getByTestId('analysis-repos-section')
  for (const i of [1, 2]) {
    await user.click(within(analysisReposSection).getByRole('button', { name: 'Add Repository' }))
    await user.type(within(analysisReposSection).getAllByPlaceholderText('Name')[i - 1], 'shared-infra')
    await user.type(
      within(analysisReposSection).getAllByPlaceholderText('URL')[i - 1],
      'https://github.com/org/shared-infra-' + i,
    )
  }
  const submit = screen.getByRole('button', { name: 'Submit Analysis' })
  await waitFor(() => expect(submit).toBeEnabled())
  await user.click(submit)
  await waitFor(() => expect(post).toHaveBeenCalled())
}

describe('NewAnalysisPage duplicate repo submit errors', () => {
  it('names every clashing repo when several names collide', async () => {
    await submitDuplicateRepos(
      new ApiError(422, 'Unprocessable Entity', {
        detail: [
          {
            type: 'value_error',
            loc: ['body', 'analysis_repos'],
            msg: 'Value error, Duplicate analysis repo names: monitoring, shared-infra',
            ctx: { error: {} },
          },
          {
            type: 'missing',
            loc: ['body', 'jenkins_url'],
            msg: 'Field required',
          },
        ],
      }),
    )
    expect(
      await screen.findByText(
        'Each additional repo needs a unique name — duplicated: `monitoring, shared-infra`.',
      ),
    ).toBeInTheDocument()
  })

  it('keeps a semicolon that belongs to the repo name', async () => {
    await submitDuplicateRepos(
      new ApiError(422, 'Unprocessable Entity', {
        detail: 'Duplicate additional repo names: foo;bar',
      }),
    )
    expect(
      await screen.findByText('Each additional repo needs a unique name — duplicated: `foo;bar`.'),
    ).toBeInTheDocument()
  })
})

// ---------------------------------------------------------------------------
// Greenwave / Waiver section
// ---------------------------------------------------------------------------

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

  it('hydrates and submits analysis_repos, fix_target_repos, and fix_target_include_analysis_repos on NewAnalysisPage and ReAnalyzeDialog', async () => {
    setupApi(
      Promise.resolve({
        ...baseDefaults,
        analysis_repos: [{ name: 'app', url: 'https://github.com/org/app', ref: 'main' }],
        fix_target_repos: [{ name: 'fixes', url: 'https://github.com/org/fixes', ref: 'dev' }],
        fix_target_include_analysis_repos: false,
      }),
    )
    const user = userEvent.setup()
    render(
      <AuthProvider>
        <MemoryRouter>
          <NewAnalysisPage />
        </MemoryRouter>
      </AuthProvider>,
    )

    await user.click(await screen.findByRole('button', { name: 'Paste XML' }))
    await user.type(screen.getByPlaceholderText('Paste JUnit XML content...'), '<testsuite/>')
    await user.click(screen.getByRole('button', { name: 'Source Repositories' }))

    const analysisSection = screen.getByTestId('analysis-repos-section')
    const fixTargetSection = screen.getByTestId('fix-target-repos-section')
    expect(within(analysisSection).getByDisplayValue('app')).toBeInTheDocument()
    const fixRepoInput = within(fixTargetSection).getByDisplayValue('fixes')
    expect(fixRepoInput).toBeInTheDocument()
    const includeCheckbox = within(fixTargetSection).getByRole('checkbox', {
      name: /Include analysis repos as fix target repos/i,
    })
    expect(
      includeCheckbox.compareDocumentPosition(fixRepoInput) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
    expect(includeCheckbox).not.toBeChecked()
    await user.click(includeCheckbox)
    expect(includeCheckbox).toBeChecked()

    const submit = screen.getByRole('button', { name: 'Submit Analysis' })
    await waitFor(() => expect(submit).toBeEnabled())
    await user.click(submit)

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        '/analyze',
        expect.objectContaining({
          analysis_repos: [{ name: 'app', url: 'https://github.com/org/app', ref: 'main' }],
          fix_target_repos: [{ name: 'fixes', url: 'https://github.com/org/fixes', ref: 'dev' }],
          fix_target_include_analysis_repos: true,
        }),
      ),
    )

    post.mockClear()
    const reanalyzeResult: AnalysisResult = {
      job_id: 'job-9',
      job_name: 'nightly',
      build_number: 9,
      jenkins_url: null,
      status: 'completed',
      summary: '',
      ai_provider: 'openai',
      ai_model: 'gpt',
      failures: [],
      child_job_analyses: [],
      request_params: {
        ai_provider: 'openai',
        ai_model: 'gpt',
        additional_repos: [{ name: 'legacy-app', url: 'https://github.com/org/legacy-app', ref: 'main' }],
        fix_target_repos: [{ name: 'fixes', url: 'https://github.com/org/fixes', ref: 'dev' }],
        fix_target_include_analysis_repos: true,
      },
    }
    render(
      <AuthProvider>
        <MemoryRouter>
          <ReAnalyzeDialog open onOpenChange={() => {}} result={reanalyzeResult} jobId="job-9" />
        </MemoryRouter>
      </AuthProvider>,
    )
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Source Repositories' }))
    const dialogIncludeCheckbox = within(dialog).getByRole('checkbox', {
      name: /Include analysis repos as fix target repos/i,
    })
    expect(dialogIncludeCheckbox).toBeChecked()
    await user.click(dialogIncludeCheckbox)
    expect(dialogIncludeCheckbox).not.toBeChecked()

    const reanalyzeSubmit = within(dialog).getByRole('button', { name: /Re-Analyze/i })
    await waitFor(() => expect(reanalyzeSubmit).toBeEnabled())
    await user.click(reanalyzeSubmit)
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        '/re-analyze/job-9',
        expect.objectContaining({
          analysis_repos: [{ name: 'legacy-app', url: 'https://github.com/org/legacy-app', ref: 'main' }],
          fix_target_repos: [{ name: 'fixes', url: 'https://github.com/org/fixes', ref: 'dev' }],
          fix_target_include_analysis_repos: false,
        }),
      ),
    )
  })
})
