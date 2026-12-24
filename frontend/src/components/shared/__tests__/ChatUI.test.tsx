import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeAll, expect, it, vi } from 'vitest'
import { ChatUI, type ChatMessage } from '@/components/shared/ChatUI'
import { AdminChatPage } from '@/pages/AdminChatPage'
import { ChatPage } from '@/pages/ChatPage'
import { ApiError } from '@/lib/api'
import { INVALID_DATE_FALLBACK } from '@/lib/utils'
import { resetProviderCatalogCache } from '@/lib/providerCatalog'
import { readLastAiPair, writeLastAiPair } from '@/lib/lastAiPair'
import { useSSE } from '@/lib/useSSE'
import { MockEventSource } from '@/test/MockEventSource'

const get = vi.fn()
const post = vi.fn()
const remove = vi.fn()
let grant = true
let currentRole = 'reviewer'
vi.mock('@/lib/api', async importOriginal => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get: (...args: unknown[]) => get(...args), post: (...args: unknown[]) => post(...args), delete: (...args: unknown[]) => remove(...args) },
}))
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ username: 'alice', isAdmin: currentRole === 'admin', authenticated: true, canUseServerProviders: grant, role: currentRole }) }))
vi.mock('@/lib/useSSE', () => ({ useSSE: vi.fn() }))

HTMLElement.prototype.hasPointerCapture = () => false
HTMLElement.prototype.setPointerCapture = () => {}
HTMLElement.prototype.releasePointerCapture = () => {}
HTMLElement.prototype.scrollIntoView = () => {}

// ChatUI cancels its poll timer on SSE events and New Session, but never on
// unmount — a test that sends a message leaks a live 2s setTimeout into
// whichever test runs 2s later. On slow CI it fires mid-test, its fetch lands
// in the current get() mock, and index-based expectations shift. Track every
// real timer and clear the survivors between tests.
const liveTimers = new Set<ReturnType<typeof setTimeout>>()
const rawSetTimeout = globalThis.setTimeout.bind(globalThis)
const rawClearTimeout = globalThis.clearTimeout.bind(globalThis)
globalThis.setTimeout = ((handler: TimerHandler, timeout?: number, ...args: unknown[]) => {
  const id = rawSetTimeout(handler, timeout, ...args)
  liveTimers.add(id)
  return id
}) as typeof setTimeout
globalThis.clearTimeout = ((id?: ReturnType<typeof setTimeout>) => {
  if (id !== undefined) liveTimers.delete(id)
  rawClearTimeout(id)
}) as typeof clearTimeout
// RTL's asyncWrapper/waitFor only advance mocked timers through a `jest`
// global (testing-library/dom checks `typeof jest`); without it every
// userEvent/waitFor call hangs forever under vi.useFakeTimers(). Give it the
// one method it calls — inert while real timers are active.
beforeAll(() => {
  ;(globalThis as unknown as { jest?: unknown }).jest = { advanceTimersByTime: (ms: number) => vi.advanceTimersByTime(ms) }
})

const history = { messages: [] as Array<{ id: number; job_id: string; role: string; content: string; username: string; ai_provider: string; ai_model: string; status: string; created_at: string }>, total: 0, active_session_version: 'no-session-version' }
const catalog = { providers: {
  openai: [{ id: 'gpt', name: 'GPT', provider: 'openai', credential_sources: ['user'] }],
  claude: [{ id: 'sonnet', name: 'Sonnet', provider: 'claude', credential_sources: ['server'] }],
  openrouter: [{ id: 'hint', name: 'Hint', provider: 'openrouter', credential_sources: ['user'], verified: false }],
}, provider_status: { openrouter: { has_api_key: true, modelListingSupported: false } } }
function setup(chat: Omit<typeof history, 'active_session_version'> & { active_session_version?: string; active_session?: { ai_provider: string; ai_model: string; credential_source: string } | null } = history) {
  get.mockImplementation(async (path: string) => path.startsWith('/api/ai-models') ? catalog : { active_session_version: chat.active_session ? 'session-version' : history.active_session_version, ...chat })
  post.mockResolvedValue({ ready: true, session_id: 'session', user_message: { id: 2, username: 'alice' }, assistant_message_id: 3 })
  remove.mockResolvedValue({})
}
function page(provider = 'openai', model = 'gpt') {
  return <ChatUI apiBasePath="/api/chat/job" sseTopic="chat:job" header={<h1>Job chat</h1>} defaultProvider={provider} defaultModel={model} />
}
afterEach(() => {
  vi.useRealTimers()
  for (const id of liveTimers) rawClearTimeout(id)
  liveTimers.clear()
  localStorage.clear()
  cleanup()
  // A still-registered composer bar (or an unmount outside act) can leak the
  // offset into the next test, so always drop it after the tree is gone.
  document.documentElement.style.removeProperty('--bottom-bar-offset')
  grant = true; currentRole = 'reviewer'; act(() => resetProviderCatalogCache()); get.mockReset(); post.mockReset(); remove.mockReset()
})

it.each([
  { role: 'viewer', apiBasePath: '/api/chat/job', sseTopic: 'chat:job' },
  { role: 'reviewer', apiBasePath: '/api/chat/job', sseTopic: 'chat:job' },
  { role: 'operator', apiBasePath: '/api/chat/job', sseTopic: 'chat:job' },
  { role: 'admin', apiBasePath: '/api/chat/job', sseTopic: 'chat:job' },
  { role: 'admin', apiBasePath: '/api/admin/chat', sseTopic: 'admin-chat' },
])('renders no attachment control or cannot-attach copy for $role ($apiBasePath)', async ({ role, apiBasePath, sseTopic }) => {
  currentRole = role
  setup()
  render(<ChatUI apiBasePath={apiBasePath} sseTopic={sseTopic} header={<h1>Chat</h1>} />)
  expect(await screen.findByRole('button', { name: 'Start Chat' })).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /attach files/i })).not.toBeInTheDocument()
  expect(screen.queryByLabelText(/issue attachments/i)).not.toBeInTheDocument()
  expect(screen.queryByText(/cannot attach files/i)).not.toBeInTheDocument()
})

it('loads history without POST init and starts only with a valid catalog pair', async () => {
  setup()
  const user = userEvent.setup()
  render(page('openai', 'missing'))
  expect(await screen.findByRole('button', { name: 'Start Chat' })).toBeDisabled()
  expect(get).toHaveBeenCalledWith('/api/chat/job')
  expect(post).not.toHaveBeenCalledWith('/api/chat/job/init', expect.anything())
  // The seeded pair names a model the catalog does not serve, so it never became a
  // selection (#591): the pair is picked from the catalog instead.
  expect(screen.getByRole('combobox', { name: 'AI Provider' })).toHaveTextContent('Select provider...')
  await user.click(screen.getByRole('combobox', { name: 'AI Provider' }))
  await user.click(await screen.findByRole('option', { name: /openai.*User/i }))
  await user.click(screen.getByRole('combobox', { name: 'AI Model' }))
  await user.click(await screen.findByRole('option', { name: /gpt.*User/i }))
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  await waitFor(() => expect(post).toHaveBeenCalledWith('/api/chat/job/init', { ai_provider: 'openai', ai_model: 'gpt', thinking_level: 'off' }))
  expect(screen.queryByRole('combobox', { name: 'AI Provider' })).not.toBeInTheDocument()
  expect(screen.getByText('OpenAI / gpt · User')).toBeInTheDocument()
  await user.type(screen.getByPlaceholderText(/Ask a question/), 'hello')
  await user.click(screen.getByRole('button', { name: 'Send message' }))
  expect(post).toHaveBeenCalledWith('/api/chat/job', { message: 'hello', ai_provider: 'openai', ai_model: 'gpt' })
})

it('offers server models only with the grant, and pins the reported source in messages', async () => {
  setup()
  grant = false
  const user = userEvent.setup()
  const { unmount } = render(page('claude', 'sonnet'))
  expect(await screen.findByRole('button', { name: 'Start Chat' })).toBeDisabled()
  // No switch overrides the user's own credentials: the grant alone decides.
  expect(screen.queryByRole('switch', { name: 'Use server credentials' })).not.toBeInTheDocument()
  expect(screen.getByText(/Server credentials are restricted/)).toBeInTheDocument()
  expect(post).not.toHaveBeenCalledWith('/api/chat/job/init', expect.anything())
  unmount()
  grant = true
  render(page('claude', 'sonnet'))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  await waitFor(() => expect(post).toHaveBeenCalledWith('/api/chat/job/init', { ai_provider: 'claude', ai_model: 'sonnet', thinking_level: 'off' }))
  await user.type(screen.getByPlaceholderText(/Ask a question/), 'hello')
  await user.click(screen.getByRole('button', { name: 'Send message' }))
  expect(post).toHaveBeenCalledWith('/api/chat/job', { message: 'hello', ai_provider: 'claude', ai_model: 'sonnet' })
})

it('opens on the remembered pair and offers no server-default reset', async () => {
  setup()
  writeLastAiPair('alice', { provider: 'claude', model: 'sonnet' })
  const user = userEvent.setup()
  // The job analysed with openai/gpt; the user last chose claude/sonnet.
  render(page('openai', 'gpt'))
  await waitFor(() => expect(screen.getByRole('combobox', { name: 'AI Model' })).toHaveValue('sonnet'))

  await user.click(screen.getByRole('combobox', { name: 'AI Provider' }))
  expect(await screen.findByRole('option', { name: /claude.*Server/i })).toBeInTheDocument()
  // Chat cannot start on an empty pair, so it must not offer the reset either.
  expect(screen.queryByRole('option', { name: /server default/i })).not.toBeInTheDocument()
  await user.keyboard('{Escape}')

  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  await waitFor(() => expect(post).toHaveBeenCalledWith('/api/chat/job/init', { ai_provider: 'claude', ai_model: 'sonnet', thinking_level: 'off' }))
})

it('ignores a cleared remembered pair so chat starts on the analysed pair', async () => {
  setup()
  writeLastAiPair('alice', { provider: '', model: '' })
  render(page('openai', 'gpt'))
  await waitFor(() => expect(screen.getByRole('combobox', { name: 'AI Model' })).toHaveValue('gpt'))
  expect(await screen.findByRole('button', { name: 'Start Chat' })).toBeEnabled()
})

it('persists an explicit chat pick to localStorage so chat remembers its last pair', async () => {
  setup()
  const user = userEvent.setup()
  render(page('openai', 'gpt'))
  await waitFor(() => expect(screen.getByRole('combobox', { name: 'AI Model' })).toHaveValue('gpt'))

  await user.click(screen.getByRole('combobox', { name: 'AI Provider' }))
  await user.click(await screen.findByRole('option', { name: /claude.*Server/i }))
  await user.click(screen.getByRole('combobox', { name: 'AI Model' }))
  await user.click(await screen.findByRole('option', { name: /sonnet/i }))

  await waitFor(() =>
    expect(readLastAiPair('alice')?.pair).toEqual({
      provider: 'claude',
      model: 'sonnet',
    }),
  )
})
it('does not POST init after a history load failure', async () => {
  setup()
  get.mockImplementation(async (path: string) => {
    if (path.startsWith('/api/ai-models')) return catalog
    throw new Error('History unavailable')
  })
  render(page())
  expect(await screen.findByRole('alert')).toHaveTextContent('History unavailable')
  expect(screen.getByRole('button', { name: 'Start Chat' })).toBeDisabled()
  get.mockImplementation(async (path: string) => path.startsWith('/api/ai-models') ? catalog : history)
  await userEvent.setup().click(screen.getByRole('button', { name: 'Retry history' }))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  expect(post).not.toHaveBeenCalledWith('/api/chat/job/init', expect.anything())
})

it('retries history after confirmed init without reinitializing or deleting the session', async () => {
  const previous = { id: 1, job_id: 'job', role: 'user', content: 'previous question', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' }
  const existingHistory = { messages: [previous], total: 1 }
  setup(existingHistory)
  const user = userEvent.setup()
  let historyGets = 0
  get.mockImplementation(async (path: string) => {
    if (path.startsWith('/api/ai-models')) return catalog
    historyGets++
    if (historyGets === 2) throw new Error('History temporarily unavailable')
    return existingHistory
  })
  render(page())
  expect(await screen.findByText('previous question')).toBeInTheDocument()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('History temporarily unavailable')
  expect(screen.getAllByText('previous question')).toHaveLength(1)
  expect(screen.queryByRole('button', { name: 'Start Chat' })).not.toBeInTheDocument()
  expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled()
  expect(screen.getByRole('button', { name: 'Retry history' })).toBeEnabled()
  await user.click(screen.getByRole('button', { name: 'Retry history' }))
  await waitFor(() => expect(historyGets).toBe(3))
  expect(screen.getAllByText('previous question')).toHaveLength(1)
  expect(screen.queryByRole('button', { name: 'Start Chat' })).not.toBeInTheDocument()
  expect(screen.getByText('OpenAI / gpt · User')).toBeInTheDocument()
  await user.type(screen.getByPlaceholderText(/Ask a question/), 'followup')
  await user.click(screen.getByRole('button', { name: 'Send message' }))
  expect(post).toHaveBeenCalledWith('/api/chat/job', { message: 'followup', ai_provider: 'openai', ai_model: 'gpt' })
  expect(post.mock.calls.filter(([path]) => path === '/api/chat/job/init')).toHaveLength(1)
  expect(remove).not.toHaveBeenCalled()
})

it('does not duplicate a pending init or fetch history after unmount', async () => {
  setup()
  let finish!: (value: unknown) => void
  post.mockImplementation((path: string) => path.endsWith('/init')
    ? new Promise(resolve => { finish = resolve }) : Promise.resolve({}))
  const { unmount } = render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  const startButton = screen.getByRole('button', { name: 'Start Chat' })
  expect(get.mock.calls.filter(([path]) => path === '/api/chat/job')).toHaveLength(1)
  fireEvent.click(startButton)
  fireEvent.click(startButton)
  expect(post.mock.calls.filter(([path]) => path === '/api/chat/job/init')).toHaveLength(1)
  expect(get.mock.calls.filter(([path]) => path === '/api/chat/job')).toHaveLength(1)
  unmount()
  await act(async () => { finish({ ready: true, session_id: 'session' }) })
  expect(get.mock.calls.filter(([path]) => path === '/api/chat/job')).toHaveLength(1)
})

it('does not POST init when no usable catalog pair exists', async () => {
  setup()
  const user = userEvent.setup()
  render(page('', ''))
  await screen.findByRole('button', { name: 'Start Chat' })
  await waitFor(() => expect(get).toHaveBeenCalledWith('/api/ai-models'))
  expect(screen.getByRole('button', { name: 'Start Chat' })).toBeDisabled()
  await user.click(screen.getByRole('combobox', { name: 'AI Provider' }))
  await user.click(screen.getByRole('option', { name: /OpenAI · User/ }))
  expect(screen.getByRole('button', { name: 'Start Chat' })).toBeDisabled()
  expect(post).not.toHaveBeenCalledWith('/api/chat/job/init', expect.anything())
})

it('shows existing history before starting and clears explicitly without reinitializing', async () => {
  setup({ total: 2, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }, messages: [{ id: 1, job_id: 'job', role: 'user', content: 'previous question', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' }] })
  const user = userEvent.setup()
  render(page())
  expect(await screen.findByText('previous question')).toBeInTheDocument()
  expect(post).not.toHaveBeenCalledWith('/api/chat/job/init', expect.anything())
  expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled()
  expect(screen.queryByRole('button', { name: 'Start Chat' })).not.toBeInTheDocument()
  expect(screen.getByText('OpenAI / gpt · User')).toBeInTheDocument()
  await user.type(screen.getByPlaceholderText(/Ask a question/), 'followup')
  await user.click(screen.getByRole('button', { name: 'Send message' }))
  expect(post).toHaveBeenCalledWith('/api/chat/job', { message: 'followup', ai_provider: 'openai', ai_model: 'gpt' })
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models') ? catalog : { messages: [{ id: 3, job_id: 'job', role: 'assistant', content: 'done', username: '', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' }], total: 1, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }, active_session_version: 'current-version' }))
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  await screen.findByText('done')
  await user.click(screen.getByRole('button', { name: 'New Session' }))
  await waitFor(() => expect(remove).toHaveBeenCalledWith('/api/chat/job', undefined, { headers: { 'If-Match': 'current-version' } }))
  expect(post.mock.calls.filter(([path]) => path === '/api/chat/job/init')).toHaveLength(0)
  expect(screen.getByRole('combobox', { name: 'AI Provider' })).not.toBeDisabled()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
})

it('renders a server-written notice verbatim, not as the assistant', async () => {
  const notice = 'Proposed GitHub issue — nothing has been filed yet.\n\nDestination: GitHub repository org/repo\n\nConfirmation code: ABCDEF'
  setup({ total: 3, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }, messages: [
    { id: 1, job_id: 'job', role: 'user', content: 'file this', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' },
    { id: 2, job_id: 'job', role: 'system', content: notice, username: 'alice', ai_provider: '', ai_model: '', status: 'completed', created_at: '2026-01-01T00:00:01Z' },
    { id: 3, job_id: 'job', role: 'assistant', content: 'reply with the code', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:02Z' },
  ] })
  render(page())

  const label = await screen.findByText('Server notice')
  const noticeRow = label.parentElement?.parentElement
  expect(noticeRow).toHaveTextContent('Destination: GitHub repository org/repo')
  expect(noticeRow).toHaveTextContent('Confirmation code: ABCDEF')
  // The model's own words stay a separate, assistant-styled bubble.
  expect(await screen.findByText('reply with the code')).toBeInTheDocument()
})

it('restores a hidden init session with no visible messages', async () => {
  setup({ total: 1, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }, messages: [] })
  render(page('', ''))
  await waitFor(() => expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled())
  expect(screen.queryByRole('button', { name: 'Start Chat' })).not.toBeInTheDocument()
  expect(post).not.toHaveBeenCalledWith('/api/chat/job/init', expect.anything())
})

it('keeps orphaned history readable but requires Start before sending', async () => {
  setup({ total: 1, active_session: null, messages: [{ id: 1, job_id: 'job', role: 'user', content: 'old question', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' }] })
  const user = userEvent.setup()
  render(page())
  expect(await screen.findByText('old question')).toBeInTheDocument()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  expect(screen.getByPlaceholderText(/Ask a question/)).toBeDisabled()
  expect(remove).not.toHaveBeenCalled()
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  expect(post).toHaveBeenCalledWith('/api/chat/job/init', { ai_provider: 'openai', ai_model: 'gpt', thinking_level: 'off' })
  expect(remove).not.toHaveBeenCalled()
})

it('blocks sends while clearing an existing session', async () => {
  setup({ total: 1, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }, messages: [] })
  let finish!: (value: unknown) => void
  remove.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  const user = userEvent.setup()
  render(page())
  await waitFor(() => expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled())
  await user.type(screen.getByPlaceholderText(/Ask a question/), 'hello')
  await user.click(screen.getByRole('button', { name: 'New Session' }))
  expect(screen.getByRole('button', { name: 'Clearing chat session' })).toBeDisabled()
  await act(async () => { finish({}); })
})

it('does not clear a session if delete fails', async () => {
  setup({ total: 1, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }, messages: [] })
  remove.mockRejectedValueOnce(new Error('Could not clear'))
  const user = userEvent.setup()
  render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'New Session' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: 'New Session' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('Could not clear')
  expect(screen.queryByRole('button', { name: 'Start Chat' })).not.toBeInTheDocument()
  expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled()
})

it('explains how to recover if init returns no session', async () => {
  setup()
  post.mockImplementation(async (path: string) => path.endsWith('/init') ? { ready: true, session_id: '' } : {})
  render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  await userEvent.setup().click(screen.getByRole('button', { name: 'Start Chat' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('Clear chat and Start a new session')
  expect(screen.getByPlaceholderText(/Ask a question/)).toBeDisabled()
})

it('keeps history visible and permits retry after Start fails', async () => {
  setup({ total: 0, messages: [] })
  post.mockImplementation((path: string) => path.endsWith('/init') ? Promise.reject(new Error('No usable credential')) : Promise.resolve({}))
  const user = userEvent.setup()
  render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('No usable credential')
  expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled()
  expect(screen.getByPlaceholderText(/Ask a question/)).toBeDisabled()
  expect(post.mock.calls.filter(([path]) => path === '/api/chat/job')).toHaveLength(0)
})

it.each(['event', 'reconnect'])('ignores a stale %s history GET after New Session succeeds', async trigger => {
  const old = { id: 7, job_id: 'job', role: 'user', content: 'deleted question', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' }
  setup({ messages: [old], total: 1, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } })
  let finishGet!: (value: unknown) => void
  const stale = new Promise(resolve => { finishGet = resolve })
  const user = userEvent.setup()
  render(page())
  expect(await screen.findByText('deleted question')).toBeInTheDocument()
  await waitFor(() => expect(screen.getByRole('button', { name: 'New Session' })).toBeEnabled())
  let historyGets = 0
  get.mockImplementation((path: string) => path.startsWith('/api/ai-models') ? Promise.resolve(catalog) : ++historyGets === 1 ? stale : Promise.resolve({ messages: [old], total: 1, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }, active_session_version: 'session-version' }))
  const sse = vi.mocked(useSSE).mock.lastCall!
  act(() => { if (trigger === 'event') sse[1]['chat-changed'](''); else sse[2]?.onReconnect?.() })
  await waitFor(() => expect(historyGets).toBeGreaterThanOrEqual(1))
  await user.click(screen.getByRole('button', { name: 'New Session' }))
  await waitFor(() => expect(screen.queryByText('deleted question')).not.toBeInTheDocument())
  await act(async () => { finishGet({ messages: [old], total: 1 }) })
  expect(screen.queryByText('deleted question')).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled()
})

it.each(['event', 'reconnect'])('syncs session metadata on %s after another tab clears, without reinitializing or hiding history', async trigger => {
  const old = { id: 7, job_id: 'job', role: 'user', content: 'old question', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' }
  setup({ messages: [old], total: 1, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } })
  render(page())
  expect(await screen.findByText('old question')).toBeInTheDocument()
  await waitFor(() => expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled())
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models') ? catalog : { messages: [old], total: 1, active_session: null }))
  const sse = vi.mocked(useSSE).mock.lastCall!
  act(() => { if (trigger === 'event') sse[1]['chat-changed'](''); else sse[2]?.onReconnect?.() })
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  expect(screen.getByText('old question')).toBeInTheDocument()
  expect(screen.getByPlaceholderText(/Ask a question/)).toBeDisabled()
  expect(post).not.toHaveBeenCalledWith('/api/chat/job/init', expect.anything())
  expect(remove).not.toHaveBeenCalled()
})

it('pins an externally started session from SSE history', async () => {
  setup()
  render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models') ? catalog : { messages: [], total: 0, active_session: { ai_provider: 'claude', ai_model: 'sonnet', credential_source: 'server' } }))
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  await waitFor(() => expect(screen.getByText('Claude / sonnet · Server')).toBeInTheDocument())
  await userEvent.setup().type(screen.getByPlaceholderText(/Ask a question/), 'hello{enter}')
  expect(post).toHaveBeenCalledWith('/api/chat/job', { message: 'hello', ai_provider: 'claude', ai_model: 'sonnet' })
})

it('ignores an older SSE history response after a newer reconnect response', async () => {
  setup({ messages: [], total: 0, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } })
  render(page())
  await waitFor(() => expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled())
  let resolveOld!: (value: unknown) => void
  get.mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve }))
  const sse = vi.mocked(useSSE).mock.lastCall!
  act(() => { sse[1]['chat-changed']('') })
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models') ? catalog : { messages: [], total: 0, active_session: null }))
  act(() => { sse[2]?.onReconnect?.() })
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  await act(async () => { resolveOld({ messages: [], total: 0, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } }) })
  expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled()
})

it('does not delete a replacement with different metadata when New Session sees stale history', async () => {
  setup({ messages: [], total: 0, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } })
  render(page())
  await waitFor(() => expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled())
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models') ? catalog : { messages: [], total: 0, active_session: { ai_provider: 'claude', ai_model: 'sonnet', credential_source: 'server' } }))
  await userEvent.setup().click(screen.getByRole('button', { name: 'New Session' }))
  expect(remove).not.toHaveBeenCalled()
  expect(await screen.findByText('Claude / sonnet · Server')).toBeInTheDocument()
})

it.each(['/api/chat/job', '/api/admin/chat'])('rejects a same-choice replacement between preflight and DELETE on %s and resyncs without clearing', async path => {
  const previous = { id: 7, job_id: 'job', role: 'user', content: 'kept question', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' }
  const replacement = { ...previous, id: 8, content: 'replacement question' }
  const active_session = { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }
  const oldHistory = { messages: [previous], total: 1, active_session, active_session_version: 'old-version' }
  const newHistory = { messages: [replacement], total: 1, active_session, active_session_version: 'new-version' }
  setup(oldHistory)
  const pageWithPath = <ChatUI apiBasePath={path} sseTopic="chat:job" header={<h1>Chat</h1>} />
  render(pageWithPath)
  expect(await screen.findByText('kept question')).toBeInTheDocument()
  let current = oldHistory
  get.mockImplementation(async (url: string) => url.startsWith('/api/ai-models') ? catalog : current)
  remove.mockImplementation(async (_url: string, _body: unknown, options: { headers: { 'If-Match': string } }) => {
    current = newHistory
    if (options.headers['If-Match'] !== current.active_session_version) throw new ApiError(409, 'Conflict', { detail: 'Chat session changed; refresh history before clearing' })
    return {}
  })
  await userEvent.setup().click(screen.getByRole('button', { name: 'New Session' }))
  await waitFor(() => expect(remove).toHaveBeenCalledWith(path, undefined, { headers: { 'If-Match': 'old-version' } }))
  expect(await screen.findByText('replacement question')).toBeInTheDocument()
  expect(screen.getByRole('alert')).toHaveTextContent('Chat session changed')
  expect(screen.getByText('OpenAI / gpt · User')).toBeInTheDocument()
  expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled()
  expect(screen.queryByRole('button', { name: 'Start Chat' })).not.toBeInTheDocument()
  expect(post).not.toHaveBeenCalledWith(`${path}/init`, expect.anything())
})

it('uses the no-session version when clearing orphaned history', async () => {
  const old = { id: 1, job_id: 'job', role: 'user', content: 'orphaned question', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' }
  setup({ messages: [old], total: 1, active_session: null, active_session_version: 'no-session-version' })
  render(page())
  expect(await screen.findByText('orphaned question')).toBeInTheDocument()
  await userEvent.setup().click(screen.getByRole('button', { name: 'New Session' }))
  await waitFor(() => expect(remove).toHaveBeenCalledWith('/api/chat/job', undefined, { headers: { 'If-Match': 'no-session-version' } }))
  expect(screen.queryByText('orphaned question')).not.toBeInTheDocument()
})

it('does not delete when an SSE update overtakes the New Session preflight', async () => {
  setup({ messages: [], total: 0, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } })
  render(page())
  await waitFor(() => expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled())
  let resolvePreflight!: (value: unknown) => void
  get.mockImplementationOnce(() => new Promise(resolve => { resolvePreflight = resolve }))
  fireEvent.click(screen.getByRole('button', { name: 'New Session' }))
  await waitFor(() => expect(resolvePreflight).toBeDefined())
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models') ? catalog : { messages: [], total: 0, active_session: { ai_provider: 'claude', ai_model: 'sonnet', credential_source: 'server' } }))
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  await act(async () => { resolvePreflight({ messages: [], total: 0, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } }) })
  expect(remove).not.toHaveBeenCalled()
  expect(await screen.findByText('Claude / sonnet · Server')).toBeInTheDocument()
})

it('preserves history on failed DELETE despite a stale SSE GET', async () => {
  const old = { id: 7, job_id: 'job', role: 'user', content: 'kept question', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' }
  setup({ messages: [old], total: 1, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } })
  const user = userEvent.setup()
  render(page())
  expect(await screen.findByText('kept question')).toBeInTheDocument()
  let finishGet!: (value: unknown) => void
  let historyGets = 0
  get.mockImplementation((path: string) => path.startsWith('/api/ai-models') ? Promise.resolve(catalog) : ++historyGets === 1 ? new Promise(resolve => { finishGet = resolve }) : Promise.resolve({ messages: [old], total: 1, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }, active_session_version: 'session-version' }))
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  await waitFor(() => expect(finishGet).toBeDefined())
  remove.mockRejectedValueOnce(new Error('Could not clear'))
  await user.click(screen.getByRole('button', { name: 'New Session' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('Could not clear')
  await act(async () => { finishGet({ messages: [], total: 0 }) })
  expect(screen.getByText('kept question')).toBeInTheDocument()
})

it('blocks rapid Enter and Send while POST is in flight and until a reply arrives', async () => {
  setup({ messages: [], total: 0, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } })
  let finishPost!: (value: unknown) => void
  post.mockImplementation((path: string) => path === '/api/chat/job' ? new Promise(resolve => { finishPost = resolve }) : Promise.resolve({}))
  const user = userEvent.setup()
  render(page())
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  await user.type(composer, 'hello')
  fireEvent.keyDown(composer, { key: 'Enter', code: 'Enter' })
  fireEvent.keyDown(composer, { key: 'Enter', code: 'Enter' })
  fireEvent.click(screen.getByRole('button', { name: /send message|wait for|type a message/i }))
  expect(post.mock.calls.filter(([path]) => path === '/api/chat/job')).toHaveLength(1)
  expect(composer).toBeDisabled()
  await act(async () => { finishPost({ user_message: { id: 2, username: 'alice' }, assistant_message_id: 3 }) })
  expect(composer).toBeDisabled()
  const reply = { id: 3, job_id: 'job', role: 'assistant', content: 'answer', username: '', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' }
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models') ? catalog : { messages: [reply], total: 1, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } }))
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  expect(await screen.findByText('answer')).toBeInTheDocument()
  expect(composer).toBeEnabled()
})

it('does not queue a second POST on a double click', async () => {
  setup({ messages: [], total: 0, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } })
  let finishPost!: (value: unknown) => void
  post.mockImplementation((path: string) => path === '/api/chat/job' ? new Promise(resolve => { finishPost = resolve }) : Promise.resolve({}))
  render(page())
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  await userEvent.setup().type(composer, 'hello')
  const send = screen.getByRole('button', { name: 'Send message' })
  fireEvent.click(send)
  fireEvent.click(send)
  expect(post.mock.calls.filter(([path]) => path === '/api/chat/job')).toHaveLength(1)
  expect(send).toBeDisabled()
  await act(async () => { finishPost({ user_message: { id: 2, username: 'alice' }, assistant_message_id: 3 }) })
})

it('restores the composer when send POST fails', async () => {
  setup({ messages: [], total: 0, active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } })
  post.mockRejectedValueOnce(new Error('Send failed'))
  render(page())
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  await userEvent.setup().type(composer, 'retry me{enter}')
  expect(await screen.findByRole('alert')).toHaveTextContent('Send failed')
  expect(composer).toBeEnabled()
  expect(composer).toHaveValue('retry me')
})

it('accepts manual model IDs only when a user key cannot list models', async () => {
  setup()
  const user = userEvent.setup()
  render(page('openrouter', ''))
  // A seeded pair with no model is not a selection (#591), so the provider comes from
  // the catalog first — then the model is typed, because this key cannot list them.
  await user.click(screen.getByRole('combobox', { name: 'AI Provider' }))
  await user.click(await screen.findByRole('option', { name: /openrouter/i }))
  await user.type(screen.getByRole('combobox', { name: 'AI Model' }), 'manual-id')
  expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled()
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  expect(post).toHaveBeenCalledWith('/api/chat/job/init', { ai_provider: 'openrouter', ai_model: 'manual-id', thinking_level: 'off' })
})

it('disables a session-refused model in the job chat model picker', async () => {
  // ChatUI renders AnalysisModelSelect with `disableUnsessionable` on, so a
  // catalog row the sidecar would refuse for chat is offered but not pickable.
  const sessionCatalog = { providers: {
    enmaas: [
      { id: 'glm-5.3', name: 'GLM 5.3', provider: 'enmaas', credential_sources: ['user'], session_supported: true },
      { id: 'no-session-model', name: 'No Session Model', provider: 'enmaas', credential_sources: ['user'], session_supported: false, session_unsupported_reason: 'not declared in models.json' },
    ],
  }, provider_status: {} }
  setup()
  get.mockImplementation(async (path: string) => path.startsWith('/api/ai-models') ? sessionCatalog : { messages: [], total: 0, active_session_version: 'no-session-version' })
  const user = userEvent.setup()
  render(page('enmaas', 'glm-5.3'))
  await user.click(await screen.findByRole('combobox', { name: 'AI Model' }))
  const blocked = await screen.findByRole('option', { name: /no session model/i })
  // The sessionable neighbour stays selectable, so "no session" is readable as
  // a per-model refusal, not a broken list.
  expect(screen.getByRole('option', { name: /glm-5\.3/i })).not.toHaveAttribute('aria-disabled')
  expect(blocked).toHaveAttribute('aria-disabled', 'true')
  expect(within(blocked).getByText('NO SESSION')).toBeInTheDocument()
})

it('does not delete a same-metadata replacement started in another tab before preflight', async () => {
  const previous = { id: 7, job_id: 'job', role: 'user', content: 'kept question', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' }
  const replacement = { ...previous, id: 8, content: 'replacement question' }
  const active_session = { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }
  setup({ messages: [previous], total: 1, active_session, active_session_version: 'old-version' })
  render(page())
  expect(await screen.findByText('kept question')).toBeInTheDocument()
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models')
    ? catalog
    : { messages: [replacement], total: 1, active_session, active_session_version: 'replacement-version' }))
  await userEvent.setup().click(screen.getByRole('button', { name: 'New Session' }))
  expect(remove).not.toHaveBeenCalled()
  expect(await screen.findByText('replacement question')).toBeInTheDocument()
  expect(screen.getByText('OpenAI / gpt · User')).toBeInTheDocument()
})

it('shows the server-reported workspace preparation phase while init runs', async () => {
  setup()
  let finishInit: (v: unknown) => void = () => {}
  post.mockImplementation((path: string) => path.endsWith('/init')
    ? new Promise(resolve => { finishInit = resolve })
    : Promise.resolve({}))
  render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  // Fake timers from here on: no leaked or component-scheduled real timer can
  // fire into the mocks below (testing-library's jest-only fake-timer support
  // means every wait after this point must already hold on its first check,
  // which the act() drains below guarantee).
  vi.useFakeTimers()
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models')
    ? catalog
    : { messages: [], total: 0, active_session_version: 'no-session-version', preparing: { phase: 'cloning', detail: 'tests-repo' } }))
  await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(screen.getByRole('button', { name: 'Start Chat' }))
  await act(async () => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  expect(screen.getByText('Cloning repositories: tests-repo...')).toBeInTheDocument()
  expect(screen.getByText('Preparing workspace')).toBeInTheDocument()
  await act(async () => { finishInit({ ready: true, session_id: 'session' }) })
  expect(screen.queryByText('Cloning repositories: tests-repo...')).not.toBeInTheDocument()
})

it('ignores an out-of-order history response instead of rewinding preparation', async () => {
  setup()
  render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  // Fake timers from here on — see the sibling preparation test above.
  vi.useFakeTimers()
  let finishInit: (v: unknown) => void = () => {}
  post.mockImplementation((path: string) => path.endsWith('/init')
    ? new Promise(resolve => { finishInit = resolve })
    : Promise.resolve({}))
  const pending: Array<(h: unknown) => void> = []
  get.mockImplementation((path: string) => path.startsWith('/api/ai-models')
    ? Promise.resolve(catalog)
    : new Promise(resolve => pending.push(resolve)))
  await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(screen.getByRole('button', { name: 'Start Chat' }))
  const sse = vi.mocked(useSSE).mock.lastCall!
  // Grab each event's resolver by position inside the same synchronous act —
  // index arithmetic across awaits could be shifted by any stray fetch.
  let stale!: (h: unknown) => void
  let fresh!: (h: unknown) => void
  act(() => { const n = pending.length; sse[1]['chat-changed'](''); stale = pending[n] })
  act(() => { const n = pending.length; sse[1]['chat-changed'](''); fresh = pending[n] })
  await waitFor(() => expect(pending.length).toBeGreaterThanOrEqual(2))
  const base = { messages: [], total: 0, active_session_version: 'no-session-version' }
  // Newer response lands first; the stale one must not move progress backwards.
  await act(async () => { fresh({ ...base, preparing: { phase: 'starting_session', detail: '' } }) })
  expect(screen.getByText('Starting AI session...')).toBeInTheDocument()
  await act(async () => { stale({ ...base, preparing: { phase: 'cloning', detail: 'tests-repo' } }) })
  expect(screen.getByText('Starting AI session...')).toBeInTheDocument()
  expect(screen.queryByText('Cloning repositories: tests-repo...')).not.toBeInTheDocument()
  await act(async () => { finishInit({ ready: true, session_id: 'session' }) })
})

// --- Busy indicator (#406) ---------------------------------------------------

const ACTIVE_SESSION = { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }
function pendingRow(createdAt: string) {
  return { id: 3, job_id: 'job', role: 'assistant', content: '', username: '', ai_provider: 'openai', ai_model: 'gpt', status: 'pending', created_at: createdAt }
}
async function readyComposer() {
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  await userEvent.setup().type(composer, 'hello')
  return composer
}

it('shows the busy bubble and a Stop as soon as the send POST resolves', async () => {
  setup({ messages: [], total: 0, active_session: ACTIVE_SESSION })
  render(page())
  const composer = await readyComposer()
  const getsBefore = get.mock.calls.filter(([path]) => path === '/api/chat/job').length
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
  // No SSE event and no poll tick: the bubble must come from the POST response.
  expect(await screen.findByText(/^Thinking\.\.\./)).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Stop' })).toBeInTheDocument()
  expect(get.mock.calls.filter(([path]) => path === '/api/chat/job')).toHaveLength(getsBefore)
  expect(composer).toBeDisabled()
})

it('shows elapsed time from the pending row timestamp and ticks it', async () => {
  // Both writers exist: SQLite `YYYY-MM-DD HH:MM:SS` (no zone) and the optimistic
  // row's toISOString(). Reading either with plain `new Date` shifts the start by
  // the UTC offset, so both must render the same value here.
  for (const createdAt of ['2026-01-01 00:00:00', '2026-01-01T00:00:00.000Z']) {
    setup({ messages: [pendingRow(createdAt)], total: 1, active_session: ACTIVE_SESSION })
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-01-01T00:00:12Z'))
    const { unmount } = render(page())
    expect(await screen.findByText('Thinking... 12s')).toBeInTheDocument()
    await act(async () => { vi.advanceTimersByTime(2000) })
    expect(screen.getByText('Thinking... 14s')).toBeInTheDocument()
    unmount()
    vi.useRealTimers()
  }
})

it.each(['without a session', 'with a live session'])('never offers a viewer a Stop it cannot use %s', async variant => {
  currentRole = 'viewer'
  setup({ messages: [pendingRow(new Date(Date.now() - 5000).toISOString())], total: 1, active_session: variant === 'with a live session' ? ACTIVE_SESSION : null })
  render(page())
  expect(await screen.findByText(/^Thinking\.\.\. \d+s/)).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Stop' })).not.toBeInTheDocument()
  expect(post).not.toHaveBeenCalledWith('/api/chat/job/abort', expect.anything())
})

it('offers a Stop for a pending turn that outlived its session', async () => {
  // abort_chat only requires the reviewer role — it never checks for a session.
  // Hiding Stop when the session is gone would wedge an authorized reviewer with
  // no way to end the turn this bubble represents.
  setup({ messages: [pendingRow(new Date(Date.now() - 5000).toISOString())], total: 1, active_session: null })
  render(page())
  const stop = await screen.findByRole('button', { name: 'Stop' })
  fireEvent.click(stop)
  await waitFor(() => expect(post).toHaveBeenCalledWith('/api/chat/job/abort', {}))
  expect(post.mock.calls.filter(([path]) => path === '/api/chat/job/abort')).toHaveLength(1)
})

it('reports a refused abort once and keeps the turn running until the reply lands', async () => {
  setup({ messages: [], total: 0, active_session: ACTIVE_SESSION })
  render(page())
  const composer = await readyComposer()
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
  const stop = await screen.findByRole('button', { name: 'Stop' })
  post.mockRejectedValueOnce(new ApiError(403, 'Forbidden', { detail: 'Reviewer role required' }))
  fireEvent.click(stop)
  expect(await screen.findByRole('alert')).toHaveTextContent('Reviewer role required')
  expect(screen.getAllByText('Reviewer role required')).toHaveLength(1)
  // The server row is still pending, so the bubble keeps counting and the
  // composer stays blocked — flipping it locally would lie for a few seconds.
  expect(screen.getByText(/^Thinking\.\.\./)).toBeInTheDocument()
  expect(composer).toBeDisabled()
  const reply = { ...pendingRow(new Date().toISOString()), content: 'answer', status: 'completed' }
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models') ? catalog : { messages: [reply], total: 1, active_session: ACTIVE_SESSION }))
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  expect(await screen.findByText('answer')).toBeInTheDocument()
  await waitFor(() => expect(composer).toBeEnabled())
})

it('Stop clears the busy state even when no server row ever arrives', async () => {
  setup({ messages: [], total: 0, active_session: ACTIVE_SESSION })
  render(page())
  const composer = await readyComposer()
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Stop' }))
  await waitFor(() => expect(post).toHaveBeenCalledWith('/api/chat/job/abort', {}))
  await waitFor(() => expect(composer).toBeEnabled())
  expect(screen.queryByText(/^Thinking\.\.\./)).not.toBeInTheDocument()
})

it('ignores a history fetch that started before the send so the reply stays pending', async () => {
  setup({ messages: [], total: 0, active_session: ACTIVE_SESSION })
  render(page())
  const composer = await readyComposer()
  let finishPost!: (value: unknown) => void
  post.mockImplementation((path: string) => path === '/api/chat/job' ? new Promise(resolve => { finishPost = resolve }) : Promise.resolve({}))
  let finishStale!: (value: unknown) => void
  get.mockImplementation((path: string) => path.startsWith('/api/ai-models')
    ? Promise.resolve(catalog)
    : new Promise(resolve => { finishStale = resolve }))
  // A sync fetch starts before the send, so its snapshot predates the turn.
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  await waitFor(() => expect(finishStale).toBeDefined())
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
  await act(async () => { finishPost({ user_message: { id: 2, username: 'alice' }, assistant_message_id: 3 }) })
  expect(screen.getByText(/^Thinking\.\.\./)).toBeInTheDocument()
  await act(async () => { finishStale({ messages: [], total: 0, active_session: ACTIVE_SESSION }) })
  // Without invalidating the pre-send fetch this snapshot drops the pending row
  // and re-enables the composer while the turn is still running.
  expect(screen.getByText(/^Thinking\.\.\./)).toBeInTheDocument()
  expect(composer).toBeDisabled()
  const reply = { ...pendingRow(new Date().toISOString()), content: 'answer', status: 'completed' }
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models') ? catalog : { messages: [reply], total: 1, active_session: ACTIVE_SESSION }))
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  expect(await screen.findByText('answer')).toBeInTheDocument()
  await waitFor(() => expect(composer).toBeEnabled())
})

// #423: a refused session is a 422 whose `detail` names the cause. The error
// line used to read "API error 422: Unprocessable Entity", which tells the user
// nothing they can act on.
it('shows the refusal detail from a 422', async () => {
  setup()
  const detail =
    'AI session refused: Model metadata missing reliable input/output token limits for unknown model. Declare the model in the agent-dir models.json with contextWindow and maxTokens to use it with a session API key.'
  post.mockRejectedValueOnce(new ApiError(422, 'Unprocessable Entity', { detail }))
  const user = userEvent.setup()
  render(page('claude', 'sonnet'))
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('Declare the model in the agent-dir models.json')
  expect(screen.getByRole('alert')).not.toHaveTextContent('API error 422')
})

// ---------------------------------------------------------------------------
// Streamed fragments (issue #475). The delta stream is a raw EventSource; the
// shared double from src/test/setup.ts records every instance.
// ---------------------------------------------------------------------------

const ACTIVE = { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' }

function deltaStream() {
  const source = MockEventSource.latest
  expect(source).toBeDefined()
  return source!
}

/** The stream only opens once a turn is busy, which needs the history loaded. */
async function openDeltaStream() {
  expect(await screen.findByText(/^Thinking\.\.\./)).toBeInTheDocument()
  return deltaStream()
}

it('renders each fragment inside the pending bubble and keeps the timer and Stop', async () => {
  MockEventSource.reset()
  setup({ messages: [pendingRow('2026-01-01 00:00:00')], total: 1, active_session: ACTIVE })
  render(page())
  expect(await screen.findByText(/^Thinking\.\.\./)).toBeInTheDocument()
  const source = deltaStream()
  expect(source.url).toBe('/api/chat/job/stream')

  act(() => source.emit('chat-delta', JSON.stringify({ id: 3, delta: 'Hel' })))
  expect(await screen.findByText('Hel')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Stop' })).toBeInTheDocument()
  expect(screen.getByText(/^Thinking\.\.\./)).toBeInTheDocument()

  act(() => source.emit('chat-delta', JSON.stringify({ id: 3, delta: 'lo' })))
  expect(await screen.findByText('Hello')).toBeInTheDocument()
})

it('replaces the provisional text with a catch-up frame instead of appending it', async () => {
  MockEventSource.reset()
  setup({ messages: [pendingRow(new Date().toISOString())], total: 1, active_session: ACTIVE })
  render(page())
  const source = await openDeltaStream()
  act(() => source.emit('chat-delta', JSON.stringify({ id: 3, delta: 'Hel' })))
  expect(await screen.findByText('Hel')).toBeInTheDocument()

  // A stream that subscribes mid-turn (or reconnects) receives the turn so far as
  // ONE snapshot frame; appending it would render the same text twice.
  act(() => source.emit('chat-delta', JSON.stringify({ id: 3, snapshot: 'Hello wor' })))
  expect(await screen.findByText('Hello wor')).toBeInTheDocument()
  expect(screen.queryByText('HelHello wor')).not.toBeInTheDocument()

  act(() => source.emit('chat-delta', JSON.stringify({ id: 3, delta: 'ld' })))
  expect(await screen.findByText('Hello world')).toBeInTheDocument()
})

it('replaces the provisional text with the stored reply and closes the stream', async () => {
  MockEventSource.reset()
  const pending = pendingRow(new Date().toISOString())
  setup({ messages: [pending], total: 1, active_session: ACTIVE })
  render(page())
  const source = await openDeltaStream()
  act(() => source.emit('chat-delta', JSON.stringify({ id: 3, delta: 'Hel' })))
  expect(await screen.findByText('Hel')).toBeInTheDocument()

  const done = { ...pending, content: 'Hello world', status: 'completed' }
  setup({ messages: [done], total: 1, active_session: ACTIVE })
  const changes = (useSSE as unknown as { mock: { calls: Array<[string, Record<string, (e?: unknown) => void>]> } }).mock.calls
  const handlers = changes[changes.length - 1][1]
  act(() => handlers['chat-changed'](''))

  expect(await screen.findByText('Hello world')).toBeInTheDocument()
  await waitFor(() => expect(source.closed).toBe(true))
  expect(screen.queryByText('Hel')).not.toBeInTheDocument()
  expect(screen.getAllByText(/Hello world/)).toHaveLength(1)
})

it('ignores fragments for another message id', async () => {
  MockEventSource.reset()
  setup({ messages: [pendingRow(new Date().toISOString())], total: 1, active_session: ACTIVE })
  render(page())
  const source = await openDeltaStream()
  act(() => source.emit('chat-delta', JSON.stringify({ id: 3, delta: 'mine' })))
  expect(await screen.findByText('mine')).toBeInTheDocument()
  act(() => source.emit('chat-delta', JSON.stringify({ id: 999, delta: 'not mine' })))
  await waitFor(() => expect(screen.queryByText(/not mine/)).not.toBeInTheDocument())
  expect(screen.getByText('mine')).toBeInTheDocument()
})

it('a failed turn surfaces the error and leaves no partial text', async () => {
  MockEventSource.reset()
  const pending = pendingRow(new Date().toISOString())
  setup({ messages: [pending], total: 1, active_session: ACTIVE })
  render(page())
  const source = await openDeltaStream()
  act(() => source.emit('chat-delta', JSON.stringify({ id: 3, delta: 'partial' })))
  expect(await screen.findByText('partial')).toBeInTheDocument()

  const failed = { ...pending, content: 'Error: sidecar unavailable', status: 'failed' }
  setup({ messages: [failed], total: 1, active_session: ACTIVE })
  const changes = (useSSE as unknown as { mock: { calls: Array<[string, Record<string, (e?: unknown) => void>]> } }).mock.calls
  act(() => changes[changes.length - 1][1]['chat-changed'](''))

  expect(await screen.findByText(/sidecar unavailable/)).toBeInTheDocument()
  await waitFor(() => expect(screen.queryByText('partial')).not.toBeInTheDocument())
  expect(screen.queryByText(/^Thinking\.\.\./)).not.toBeInTheDocument()
})

it('closes the delta stream on unmount', async () => {
  MockEventSource.reset()
  setup({ messages: [pendingRow(new Date().toISOString())], total: 1, active_session: ACTIVE })
  const { unmount } = render(page())
  const source = await openDeltaStream()
  unmount()
  expect(source.closed).toBe(true)
})

it('opens no delta stream when nothing is pending', async () => {
  MockEventSource.reset()
  const done = { ...pendingRow(new Date().toISOString()), content: 'answer', status: 'completed' }
  setup({ messages: [done], total: 1, active_session: ACTIVE })
  render(page())
  expect(await screen.findByText('answer')).toBeInTheDocument()
  expect(MockEventSource.instances).toHaveLength(0)
})

it('a 202 keeps Start owned until the server reports the preparation ended', async () => {
  setup({ total: 0, messages: [] })
  let finishInit: (v: unknown) => void = () => {}
  post.mockImplementation((path: string) => path.endsWith('/init')
    ? new Promise(resolve => { finishInit = resolve })
    : Promise.resolve({}))
  const user = userEvent.setup()
  render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  // This sync was answered before the server registered the preparation, so its
  // "no preparing" cannot be read as "the preparation ended".
  act(() => {
    const handlers = (useSSE as unknown as { mock: { calls: Array<[string, Record<string, () => void>]> } }).mock.calls
    handlers[handlers.length - 1][1]['chat-changed']()
  })
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  await act(async () => { finishInit({ ready: false, preparing: { phase: 'preparing', detail: '' } }) })
  expect(screen.getByText(/Preparing workspace/)).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Start Chat' })).toBeDisabled()
  // The end of the preparation is what hands it back — a failed row and no
  // phase — so Start answers the server's own refusal instead of staying inert.
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models')
    ? catalog
    : { messages: [{ id: 1, job_id: 'job', role: 'assistant', content: 'The chat workspace could not be prepared. Start it again.', username: 'alice', ai_provider: '', ai_model: '', status: 'failed', created_at: '' }], total: 1, active_session_version: 'no-session-version' }))
  act(() => {
    const handlers = (useSSE as unknown as { mock: { calls: Array<[string, Record<string, () => void>]> } }).mock.calls
    handlers[handlers.length - 1][1]['chat-changed']()
  })
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
})

it('a stale 202 cannot take Start back after the preparation already failed', async () => {
  setup({ total: 0, messages: [] })
  let finishInit: (v: unknown) => void = () => {}
  post.mockImplementation((path: string) => path.endsWith('/init')
    ? new Promise(resolve => { finishInit = resolve })
    : Promise.resolve({}))
  const user = userEvent.setup()
  render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  // The preparation fails before the browser reads the POST: the server writes
  // its failed row and pushes `chat-changed` on a different connection, so this
  // sync reports the end of a preparation the 202 body still says is running.
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models')
    ? catalog
    : { messages: [{ id: 1, job_id: 'job', role: 'assistant', content: 'The chat workspace could not be prepared. Start it again.', username: 'alice', ai_provider: '', ai_model: '', status: 'failed', created_at: '' }], total: 1, active_session_version: 'no-session-version' }))
  act(() => {
    const handlers = (useSSE as unknown as { mock: { calls: Array<[string, Record<string, () => void>]> } }).mock.calls
    handlers[handlers.length - 1][1]['chat-changed']()
  })
  expect(await screen.findByText(/could not be prepared/)).toBeInTheDocument()
  // Now the 202 lands. Nothing re-syncs on its own, so taking Start back here
  // would leave it disabled behind a spinner until the user reloads.
  await act(async () => { finishInit({ ready: false, preparing: { phase: 'preparing', detail: '' } }) })
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  expect(screen.queryByText(/Preparing workspace/)).not.toBeInTheDocument()
})

it('a reload during preparation shows the phase and enables the composer once the session appears', async () => {
  setup({ total: 0, messages: [], preparing: { phase: 'cloning', detail: 'openshift-origin' } } as never)
  const { rerender } = render(page())
  expect(await screen.findByText(/Cloning repositories: openshift-origin/)).toBeInTheDocument()
  expect(screen.getByPlaceholderText(/Ask a question/)).toBeDisabled()

  // The server pushes `chat-changed` when the session exists; the same GET now
  // reports it, and the composer enables without another click.
  setup({ total: 0, messages: [], active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } })
  rerender(page())
  act(() => {
    const handlers = (useSSE as unknown as { mock: { calls: Array<[string, Record<string, () => void>]> } }).mock.calls
    handlers[handlers.length - 1][1]['chat-changed']()
  })
  await waitFor(() => expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled())
  expect(screen.queryByText(/Cloning repositories/)).not.toBeInTheDocument()
})

it('renders a 425 by its detail, not the bare API error', async () => {
  setup({ total: 0, messages: [], active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' } })
  post.mockImplementation(async (path: string) => {
    if (path === '/api/chat/job') {
      throw new ApiError(425, 'Too Early', { detail: 'Chat is being prepared (cloning repo). Wait for it to be ready.' })
    }
    return {}
  })
  const user = userEvent.setup()
  render(page())
  await waitFor(() => expect(screen.getByPlaceholderText(/Ask a question/)).toBeEnabled())
  await user.type(screen.getByPlaceholderText(/Ask a question/), 'hello')
  await user.click(screen.getByRole('button', { name: 'Send message' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('Chat is being prepared (cloning repo). Wait for it to be ready.')
})

it('does not clear while the initial Start request is in flight', async () => {
  setup()
  let finishInit: (v: unknown) => void = () => {}
  post.mockImplementation((path: string) => path.endsWith('/init')
    ? new Promise(resolve => { finishInit = resolve })
    : Promise.resolve({}))
  const user = userEvent.setup()
  render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  // Before the 202 the server has no preparation to refuse, so a DELETE here
  // would complete and then the session this Start creates would appear anyway.
  await user.click(screen.getByRole('button', { name: 'New Session' }))
  expect(remove).not.toHaveBeenCalled()
  await act(async () => { finishInit({ ready: false, preparing: { phase: 'preparing', detail: '' } }) })
})

it('keeps Start disabled when a sync lands while the init request is in flight', async () => {
  setup()
  let finishInit: (v: unknown) => void = () => {}
  post.mockImplementation((path: string) => path.endsWith('/init')
    ? new Promise(resolve => { finishInit = resolve })
    : Promise.resolve({}))
  const user = userEvent.setup()
  render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  // A sync now reports the clone the server is already running — the state the
  // browser sees while the POST it just sent has not been answered yet.
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models')
    ? catalog
    : { messages: [], total: 0, active_session_version: 'no-session-version', preparing: { phase: 'cloning', detail: 'tests-repo' } }))
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  act(() => {
    const handlers = (useSSE as unknown as { mock: { calls: Array<[string, Record<string, () => void>]> } }).mock.calls
    handlers[handlers.length - 1][1]['chat-changed']()
  })
  expect(await screen.findByText(/Cloning repositories: tests-repo/)).toBeInTheDocument()
  // The 202 answers for a preparation that sync could not have seen: it owns
  // Start for the rest of the preparation, whatever the history decided.
  await act(async () => { finishInit({ ready: false, preparing: { phase: 'preparing', detail: '' } }) })
  expect(screen.getByRole('button', { name: 'Start Chat' })).toBeDisabled()
  fireEvent.click(screen.getByRole('button', { name: 'Start Chat' }))
  expect(post.mock.calls.filter(([path]) => String(path).endsWith('/init'))).toHaveLength(1)
})

it('re-enables Start when the preparation ended with no row at all', async () => {
  // #534's docs sentence promises this: if the server cannot record its failure
  // message either, no new message appears and Start is still ready to retry.
  setup({ total: 0, messages: [] })
  let finishInit: (v: unknown) => void = () => {}
  post.mockImplementation((path: string) => path.endsWith('/init')
    ? new Promise(resolve => { finishInit = resolve })
    : Promise.resolve({}))
  const user = userEvent.setup()
  render(page())
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  await act(async () => { finishInit({ ready: false, preparing: { phase: 'starting_session', detail: '' } }) })
  expect(screen.getByRole('button', { name: 'Start Chat' })).toBeDisabled()
  // The end of the preparation, with no row and no session: only `preparing: null`
  // distinguishes it, and it must hand Start back.
  get.mockImplementation((path: string) => Promise.resolve(path.startsWith('/api/ai-models')
    ? catalog
    : { messages: [], total: 0, active_session_version: 'no-session-version', preparing: null }))
  act(() => {
    const handlers = (useSSE as unknown as { mock: { calls: Array<[string, Record<string, () => void>]> } }).mock.calls
    handlers[handlers.length - 1][1]['chat-changed']()
  })
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
})

// --- Gateway 5xx / 504 recovery (#640) --------------------------------------

it('treats a gateway 504 during an active turn as transient, keeps polling, and delivers the reply without reload', async () => {
  vi.useFakeTimers()
  const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
  setup({ messages: [], total: 0, active_session: ACTIVE_SESSION })
  render(page())
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  fireEvent.change(composer, { target: { value: 'Is this failure ours?' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
  expect(await screen.findByText(/^Thinking\.\.\./)).toBeInTheDocument()
  expect(composer).toBeDisabled()

  // Simulate reverse-proxy 504 on both an SSE-triggered sync and the next poll.
  let getsDuringTurn = 0
  const userRow = {
    id: 2,
    job_id: 'job',
    role: 'user',
    content: 'Is this failure ours?',
    username: 'alice',
    ai_provider: '',
    ai_model: '',
    status: 'completed',
    created_at: '2026-01-01T00:00:00Z',
  }
  const doneRow = {
    ...pendingRow('2026-01-01T00:00:00Z'),
    content: 'Six of the 10 failures are infrastructure.',
    status: 'completed',
  }
  get.mockImplementation(async (path: string) => {
    if (path.startsWith('/api/ai-models')) return catalog
    getsDuringTurn++
    if (getsDuringTurn <= 2) throw new ApiError(504, 'Gateway Time-out', '<html>504</html>')
    return { messages: [userRow, doneRow], total: 2, active_session: ACTIVE_SESSION, active_session_version: 'session-version' }
  })

  // SSE chat-changed hits 504 — must NOT show dead-end error or Retry history.
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  expect(await screen.findByText(/reconnecting automatically/i)).toBeInTheDocument()
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  expect(screen.queryByText(/API error 504/i)).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Retry history' })).not.toBeInTheDocument()
  expect(screen.getByText(/^Thinking\.\.\./)).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Stop' })).toBeInTheDocument()
  expect(composer).toBeDisabled()
  expect(warnSpy).toHaveBeenCalledWith(expect.stringMatching(/HTTP 504.*openai\/gpt.*elapsed=/))

  // First poll also hits 504, second poll succeeds with the completed reply.
  await act(async () => { vi.advanceTimersByTime(3000) })
  expect(screen.queryByText(/API error 504/i)).not.toBeInTheDocument()
  expect(composer).toBeDisabled()

  await act(async () => { vi.advanceTimersByTime(6000) })
  expect(await screen.findByText('Six of the 10 failures are infrastructure.')).toBeInTheDocument()
  expect(screen.getAllByText('Is this failure ours?')).toHaveLength(1)
  expect(screen.queryByText(/reconnecting automatically/i)).not.toBeInTheDocument()
  expect(composer).toBeEnabled()
  expect(post.mock.calls.filter(([path]) => path === '/api/chat/job')).toHaveLength(1)
  warnSpy.mockRestore()
})

it('recovers without duplicating when POST itself hits a gateway 504 after the server persisted the turn', async () => {
  vi.useFakeTimers()
  const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
  const earlier = {
    id: 1,
    job_id: 'job',
    role: 'user',
    content: 'earlier question',
    username: 'alice',
    ai_provider: '',
    ai_model: '',
    status: 'completed',
    created_at: '2026-01-01T00:00:00Z',
  }
  setup({ messages: [earlier], total: 1, active_session: ACTIVE_SESSION })
  post.mockImplementation(async (path: string) => {
    if (path === '/api/chat/job') throw new ApiError(504, 'Gateway Time-out', '')
    return {}
  })
  render(page())
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  fireEvent.change(composer, { target: { value: 'why did it fail?' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

  // During recovery, composer stays disabled and no raw 504 alert invites a duplicate send.
  expect(await screen.findByText(/checking whether your message is already running/i)).toBeInTheDocument()
  expect(screen.getByText(/^Reconnecting\.\.\./)).toBeInTheDocument()
  expect(composer).toBeDisabled()
  expect(composer).toHaveValue('')
  expect(screen.queryByText(/API error 504/i)).not.toBeInTheDocument()

  const newUser = { ...earlier, id: 2, content: 'why did it fail?' }
  const pending = pendingRow('2026-01-01T00:00:05Z')
  const completed = { ...pending, content: 'Infra flake on node-3.', status: 'completed' }
  let polls = 0
  get.mockImplementation(async (path: string) => {
    if (path.startsWith('/api/ai-models')) return catalog
    polls++
    return {
      messages: [earlier, newUser, polls === 1 ? pending : completed],
      total: 3,
      active_session: ACTIVE_SESSION,
      active_session_version: 'session-version',
    }
  })

  // First recovery poll finds the pending row persisted server-side.
  await act(async () => { vi.advanceTimersByTime(500) })
  expect(await screen.findByText(/^Thinking\.\.\./)).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Stop' })).toBeInTheDocument()
  expect(composer).toBeDisabled()

  // Next poll delivers the completed answer — deduplicated, single POST.
  await act(async () => { vi.advanceTimersByTime(3000) })
  expect(await screen.findByText('Infra flake on node-3.')).toBeInTheDocument()
  expect(screen.getAllByText('why did it fail?')).toHaveLength(1)
  expect(composer).toBeEnabled()
  expect(post.mock.calls.filter(([path]) => path === '/api/chat/job')).toHaveLength(1)
  warnSpy.mockRestore()
})

it('restores input with actionable copy when POST hits a 504 and consecutive history checks confirm the server never received it', async () => {
  vi.useFakeTimers()
  const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
  setup({ messages: [], total: 0, active_session: ACTIVE_SESSION })
  post.mockImplementation(async (path: string) => {
    if (path === '/api/chat/job') throw new ApiError(504, 'Gateway Time-out', '')
    return {}
  })
  render(page())
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  fireEvent.change(composer, { target: { value: 'lost question' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

  expect(await screen.findByText(/checking whether your message is already running/i)).toBeInTheDocument()
  // First clean check (500ms) does not restore yet — a slow server write may still be landing.
  await act(async () => { vi.advanceTimersByTime(500) })
  expect(composer).toBeDisabled()
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()

  // Second clean check confirms the turn never persisted; draft is restored with actionable copy.
  await act(async () => { vi.advanceTimersByTime(3000) })
  expect(await screen.findByRole('alert')).toHaveTextContent(/before your message reached the server/i)
  expect(screen.getByRole('alert')).not.toHaveTextContent(/API error 504/i)
  expect(composer).toHaveValue('lost question')
  expect(composer).toBeEnabled()
  warnSpy.mockRestore()
})

it('surfaces application-level 503 detail on send instead of misclassifying it as a gateway timeout', async () => {
  const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
  setup({ messages: [], total: 0, active_session: ACTIVE_SESSION })
  post.mockImplementation(async (path: string) => {
    if (path === '/api/chat/job') {
      throw new ApiError(503, 'Service Unavailable', { detail: 'AI model catalog is temporarily unavailable' })
    }
    return {}
  })
  render(page())
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  fireEvent.change(composer, { target: { value: 'catalog check' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

  expect(await screen.findByRole('alert')).toHaveTextContent('AI model catalog is temporarily unavailable')
  expect(screen.queryByText(/^Reconnecting\.\.\./)).not.toBeInTheDocument()
  expect(composer).toHaveValue('catalog check')
  expect(composer).toBeEnabled()
  warnSpy.mockRestore()
})

it('enters send-recovery on a dropped network fetch and ignores unrelated rows from another tab', async () => {
  vi.useFakeTimers()
  const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
  setup({ messages: [], total: 0, active_session: ACTIVE_SESSION })
  post.mockImplementation(async (path: string) => {
    if (path === '/api/chat/job') throw new TypeError('Failed to fetch')
    return {}
  })
  render(page())
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  fireEvent.change(composer, { target: { value: 'my exact prompt' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))

  expect(await screen.findByText(/^Reconnecting\.\.\./)).toBeInTheDocument()
  expect(composer).toBeDisabled()

  // Another tab posts a different message — must NOT falsely mark our prompt as persisted.
  const otherTabRow = {
    id: 10,
    job_id: 'job',
    role: 'user',
    content: 'different prompt from another tab',
    username: 'alice',
    ai_provider: '',
    ai_model: '',
    status: 'completed',
    created_at: '2026-01-01T00:00:01Z',
  }
  get.mockImplementation(async (path: string) => path.startsWith('/api/ai-models')
    ? catalog
    : { messages: [otherTabRow], total: 1, active_session: ACTIVE_SESSION, active_session_version: 'session-version' })

  await act(async () => { vi.advanceTimersByTime(500) })
  expect(composer).toBeDisabled()
  await act(async () => { vi.advanceTimersByTime(3000) })
  expect(await screen.findByRole('alert')).toHaveTextContent(/before your message reached the server/i)
  expect(composer).toHaveValue('my exact prompt')
  expect(composer).toBeEnabled()
  warnSpy.mockRestore()
})

it('cancels fallback polling once SSE chat-changed succeeds and bounds orphaned pending turns at 30 minutes', async () => {
  vi.useFakeTimers()
  const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
  setup({ messages: [], total: 0, active_session: ACTIVE_SESSION })
  render(page())
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  fireEvent.change(composer, { target: { value: 'watch sse' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
  expect(await screen.findByText(/^Thinking\.\.\./)).toBeInTheDocument()

  const userRow = {
    id: 2,
    job_id: 'job',
    role: 'user',
    content: 'watch sse',
    username: 'alice',
    ai_provider: '',
    ai_model: '',
    status: 'completed',
    created_at: '2026-01-01T00:00:00Z',
  }
  const pending = pendingRow('2026-01-01T00:00:00Z')
  get.mockImplementation(async (path: string) => path.startsWith('/api/ai-models')
    ? catalog
    : { messages: [userRow, pending], total: 2, active_session: ACTIVE_SESSION, active_session_version: 'session-version' })

  // Healthy SSE chat-changed cancels fallback polling — no steady-state poll beside SSE.
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  await act(async () => { await Promise.resolve() })
  const getsAfterSse = get.mock.calls.filter(([path]) => path === '/api/chat/job').length
  await act(async () => { vi.advanceTimersByTime(15000) })
  expect(get.mock.calls.filter(([path]) => path === '/api/chat/job')).toHaveLength(getsAfterSse)

  // If SSE sync then hits 504, fallback polling starts and stops cleanly at 30m if orphaned.
  get.mockImplementationOnce(async (path: string) => {
    if (path.startsWith('/api/ai-models')) return catalog
    throw new ApiError(504, 'Gateway Time-out', '')
  })
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  expect(await screen.findByText(/reconnecting automatically/i)).toBeInTheDocument()
  // Advance past 30 minutes (1800s): polling stops and surfaces actionable retry/stop copy.
  vi.setSystemTime(Date.now() + 31 * 60 * 1000)
  await act(async () => { vi.advanceTimersByTime(3000) })
  expect(await screen.findByRole('alert')).toHaveTextContent(/30 minutes/i)
  expect(screen.getByRole('button', { name: 'Retry history' })).toBeEnabled()
  warnSpy.mockRestore()
})

it('recovers via silence watchdog when SSE stalls silently after a pending chat-changed', async () => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-01-01T00:00:00Z'))
  setup({ messages: [], total: 0, active_session: ACTIVE_SESSION })
  render(page())
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  fireEvent.change(composer, { target: { value: 'stalled stream question' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
  expect(await screen.findByText(/^Thinking\.\.\./)).toBeInTheDocument()

  const userRow = {
    id: 2,
    job_id: 'job',
    role: 'user',
    content: 'stalled stream question',
    username: 'alice',
    ai_provider: '',
    ai_model: '',
    status: 'completed',
    created_at: '2026-01-01T00:00:00Z',
  }
  const pending = pendingRow('2026-01-01T00:00:00Z')
  let completed = false
  get.mockImplementation(async (path: string) => path.startsWith('/api/ai-models')
    ? catalog
    : {
        messages: [userRow, completed ? { ...pending, content: 'Recovered after SSE stall.', status: 'completed' } : pending],
        total: 2,
        active_session: ACTIVE_SESSION,
        active_session_version: 'session-version',
      })

  // SSE delivers the initial pending chat-changed (cancelling fast polling), then stalls silently.
  act(() => { vi.mocked(useSSE).mock.lastCall![1]['chat-changed']('') })
  await act(async () => { await Promise.resolve() })
  completed = true

  // Before 60s, no unnecessary poll fires beside SSE.
  await act(async () => { vi.advanceTimersByTime(30000) })
  expect(screen.queryByText('Recovered after SSE stall.')).not.toBeInTheDocument()

  // At 60s of total silence, the watchdog probes history and delivers the reply without reload.
  await act(async () => { vi.advanceTimersByTime(30000) })
  expect(await screen.findByText('Recovered after SSE stall.')).toBeInTheDocument()
  expect(composer).toBeEnabled()
})

it('does not invalidate an in-flight fallback poll when the delta stream errors repeatedly', async () => {
  vi.useFakeTimers()
  MockEventSource.reset()
  setup({ messages: [pendingRow('2026-01-01T00:00:00Z')], total: 1, active_session: ACTIVE_SESSION })
  render(page())
  const source = await openDeltaStream()

  // Initial load armed fallback polling; replace GET with a slow deferred promise.
  let resolveSlowPoll!: (value: unknown) => void
  get.mockImplementation((path: string) => path.startsWith('/api/ai-models')
    ? Promise.resolve(catalog)
    : new Promise(resolve => { resolveSlowPoll = resolve }))

  // Trigger the poll so fetchMessages() is now in flight (pollTimerRef is null, pollActiveRef is true).
  await act(async () => { vi.advanceTimersByTime(2000) })
  expect(resolveSlowPoll).toBeDefined()

  // Repeated delta stream failures while the poll fetch is in flight must NOT restart/invalidate it.
  act(() => { source.fail(); source.fail() })

  const done = { ...pendingRow('2026-01-01T00:00:00Z'), content: 'Survived stream flap.', status: 'completed' }
  await act(async () => {
    resolveSlowPoll({ messages: [done], total: 1, active_session: ACTIVE_SESSION, active_session_version: 'session-version' })
  })
  expect(await screen.findByText('Survived stream flap.')).toBeInTheDocument()
})

it('replaces raw 504 with actionable copy on initial history load failure', async () => {
  const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {})
  setup()
  get.mockImplementation(async (path: string) => {
    if (path.startsWith('/api/ai-models')) return catalog
    throw new ApiError(504, 'Gateway Time-out', '<html>504</html>')
  })
  render(page())
  const alert = await screen.findByRole('alert')
  expect(alert).toHaveTextContent(/gateway timeout/i)
  expect(alert).not.toHaveTextContent(/API error 504/i)
  expect(screen.getByRole('button', { name: 'Retry history' })).toBeEnabled()
  warnSpy.mockRestore()
})

it('keeps polling past 5 minutes for a slow turn and delivers the reply when it completes', async () => {
  vi.useFakeTimers()
  setup({ messages: [], total: 0, active_session: ACTIVE_SESSION })
  render(page())
  const composer = await screen.findByPlaceholderText(/Ask a question/)
  await waitFor(() => expect(composer).toBeEnabled())
  fireEvent.change(composer, { target: { value: 'deep investigation' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
  expect(await screen.findByText(/^Thinking\.\.\./)).toBeInTheDocument()

  const userRow = {
    id: 2,
    job_id: 'job',
    role: 'user',
    content: 'deep investigation',
    username: 'alice',
    ai_provider: '',
    ai_model: '',
    status: 'completed',
    created_at: '2026-01-01T00:00:00Z',
  }
  const pending = pendingRow('2026-01-01T00:00:00Z')
  let completed = false
  get.mockImplementation(async (path: string) => {
    if (path.startsWith('/api/ai-models')) return catalog
    return {
      messages: [
        userRow,
        completed ? { ...pending, content: 'Finished after 6 minutes.', status: 'completed' } : pending,
      ],
      total: 2,
      active_session: ACTIVE_SESSION,
      active_session_version: 'session-version',
    }
  })

  // Advance well past the old 5-minute timeout cap while still pending.
  for (let i = 0; i < 120; i++) {
    await act(async () => { vi.advanceTimersByTime(3000) })
  }
  expect(screen.getByText(/^Thinking\.\.\./)).toBeInTheDocument()

  completed = true
  await act(async () => { vi.advanceTimersByTime(3000) })
  expect(await screen.findByText('Finished after 6 minutes.')).toBeInTheDocument()
  expect(composer).toBeEnabled()
})

it.each([
  { label: 'job chat', role: 'reviewer', apiBasePath: '/api/chat/job', sseTopic: 'chat:job' },
  { label: 'admin chat', role: 'admin', apiBasePath: '/api/admin/chat', sseTopic: 'admin-chat' },
])('renders user, assistant, and system message timestamps in local time from naive UTC strings ($label)', async ({ label, role, apiBasePath, sseTopic }) => {
  currentRole = role
  const naiveUtc = '2026-11-20 14:27:56'
  const offsetTs = '2026-11-20T16:27:56+02:00'
  const expectedLocal = new Date(Date.UTC(2026, 10, 20, 14, 27, 56)).toLocaleString()
  setup({
    messages: [
      { id: 1, job_id: 'job', role: 'user', content: 'user msg', username: 'alice', ai_provider: '', ai_model: '', status: 'completed', created_at: naiveUtc },
      { id: 2, job_id: 'job', role: 'assistant', content: 'assistant msg', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: offsetTs },
      { id: 3, job_id: 'job', role: 'system', content: 'server notice msg', username: '', ai_provider: '', ai_model: '', status: 'completed', created_at: naiveUtc },
      { id: 4, job_id: 'job', role: 'assistant', content: 'missing ts msg', username: 'alice', ai_provider: '', ai_model: '', status: 'completed', created_at: '' },
    ],
    total: 4,
    active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' },
  })
  render(<ChatUI apiBasePath={apiBasePath} sseTopic={sseTopic} header={<h1>{label}</h1>} defaultProvider="openai" defaultModel="gpt" />)
  expect(await screen.findByText('server notice msg')).toBeInTheDocument()
  // User, assistant (+02:00 equivalent), and system messages all resolve to the same local instant.
  expect(screen.getAllByText(expectedLocal)).toHaveLength(3)
  // Missing/invalid timestamp falls back via formatTimestamp instead of "Invalid Date".
  expect(screen.queryByText('Invalid Date')).not.toBeInTheDocument()
  expect(screen.getByText(INVALID_DATE_FALLBACK)).toBeInTheDocument()
  // When running outside UTC, confirm the naive string was not treated as local time.
  const misparsedLocal = new Date(naiveUtc).toLocaleString()
  if (misparsedLocal !== expectedLocal) {
    expect(screen.queryByText(misparsedLocal)).not.toBeInTheDocument()
  }
})

// ---------------------------------------------------------------------------
// Sticky-bottom auto-scroll (issue #682)
// ---------------------------------------------------------------------------

function stubScrollMetrics(
  el: HTMLElement,
  metrics: { scrollHeight: number; clientHeight: number; scrollTop?: number },
) {
  Object.defineProperty(el, 'scrollHeight', { value: metrics.scrollHeight, configurable: true })
  Object.defineProperty(el, 'clientHeight', { value: metrics.clientHeight, configurable: true })
  if (metrics.scrollTop !== undefined) el.scrollTop = metrics.scrollTop
}

function makeMessage(id: number, role: 'user' | 'assistant', content: string, status = 'completed') {
  return {
    id,
    job_id: 'job',
    role,
    content,
    username: 'alice',
    ai_provider: role === 'assistant' ? 'openai' : '',
    ai_model: role === 'assistant' ? 'gpt' : '',
    status,
    created_at: '2026-01-01T00:00:00Z',
  }
}

it('auto-scrolls to the bottom on initial load of a scrollable conversation', async () => {
  setup()
  let finishHistory!: (value: unknown) => void
  get.mockImplementation((path: string) => path.startsWith('/api/ai-models')
    ? Promise.resolve(catalog)
    : new Promise(resolve => { finishHistory = resolve }))
  render(page())
  const scroller = screen.getByText('Loading chat history...').closest('.overflow-y-auto') as HTMLElement
  stubScrollMetrics(scroller, { scrollHeight: 2400, clientHeight: 600, scrollTop: 0 })

  await act(async () => {
    finishHistory({
      messages: [makeMessage(1, 'user', 'first msg'), makeMessage(2, 'assistant', 'latest reply')],
      total: 2,
      active_session: ACTIVE_SESSION,
      active_session_version: 'session-version',
    })
  })
  expect(await screen.findByText('latest reply')).toBeInTheDocument()
  expect(scroller.scrollTop).toBe(1800)
})

it.each([
  { label: 'job chat', role: 'reviewer', apiBasePath: '/api/chat/job', sseTopic: 'chat:job' },
  { label: 'admin chat', role: 'admin', apiBasePath: '/api/admin/chat', sseTopic: 'admin-chat' },
])('stays at the user scroll position when scrolled up across SSE refresh, reconnect, and new messages ($label)', async ({ label, role, apiBasePath, sseTopic }) => {
  currentRole = role
  setup()
  const initialMessages = [
    makeMessage(1, 'user', 'older question'),
    makeMessage(2, 'assistant', 'older answer'),
  ]
  let currentMessages = initialMessages
  get.mockImplementation(async (path: string) => path.startsWith('/api/ai-models')
    ? catalog
    : { messages: currentMessages, total: currentMessages.length, active_session: ACTIVE_SESSION, active_session_version: 'session-version' })

  render(<ChatUI apiBasePath={apiBasePath} sseTopic={sseTopic} header={<h1>{label}</h1>} defaultProvider="openai" defaultModel="gpt" />)
  expect(await screen.findByText('older answer')).toBeInTheDocument()
  const scroller = screen.getByText('older answer').closest('.overflow-y-auto') as HTMLElement
  // Simulate being pinned at the bottom, then scrolling up to read earlier messages.
  stubScrollMetrics(scroller, { scrollHeight: 2000, clientHeight: 500, scrollTop: 1500 })
  fireEvent.scroll(scroller)
  scroller.scrollTop = 350
  fireEvent.scroll(scroller)

  // 1) SSE reconnect returning the same history must not jump back down.
  const sseCall = vi.mocked(useSSE).mock.lastCall!
  await act(async () => { sseCall[2]?.onReconnect?.() })
  await waitFor(() => expect(get).toHaveBeenCalledWith(apiBasePath))
  expect(scroller.scrollTop).toBe(350)

  // 2) SSE chat-changed delivering a brand new message must not jump back down.
  currentMessages = [...initialMessages, makeMessage(3, 'assistant', 'new incoming reply')]
  stubScrollMetrics(scroller, { scrollHeight: 2400, clientHeight: 500 })
  await act(async () => { sseCall[1]['chat-changed']('') })
  expect(await screen.findByText('new incoming reply')).toBeInTheDocument()
  expect(scroller.scrollTop).toBe(350)
})

it('does not jump back to the bottom on streaming deltas or completion after scrolling up, and resumes when re-pinned', async () => {
  MockEventSource.reset()
  setup()
  const base = [makeMessage(1, 'user', 'question'), pendingRow('2026-01-01T00:00:00Z')]
  let currentMessages = base
  get.mockImplementation(async (path: string) => path.startsWith('/api/ai-models')
    ? catalog
    : { messages: currentMessages, total: currentMessages.length, active_session: ACTIVE_SESSION, active_session_version: 'session-version' })

  render(page())
  const source = await openDeltaStream()
  const scroller = screen.getByText('question').closest('.overflow-y-auto') as HTMLElement
  stubScrollMetrics(scroller, { scrollHeight: 2000, clientHeight: 500, scrollTop: 1500 })
  fireEvent.scroll(scroller)

  // While pinned at bottom, incoming deltas auto-scroll with growing height.
  stubScrollMetrics(scroller, { scrollHeight: 2150, clientHeight: 500 })
  act(() => source.emit('chat-delta', JSON.stringify({ id: 3, delta: 'First chunk. ' })))
  expect(await screen.findByText(/First chunk\./)).toBeInTheDocument()
  expect(scroller.scrollTop).toBe(1650)

  // User scrolls up away from the bottom (wheel + scroll).
  fireEvent.wheel(scroller, { deltaY: -120 })
  scroller.scrollTop = 420
  fireEvent.scroll(scroller)

  // Further streaming deltas must leave the user's scroll position untouched.
  stubScrollMetrics(scroller, { scrollHeight: 2500, clientHeight: 500 })
  act(() => source.emit('chat-delta', JSON.stringify({ id: 3, delta: 'Second chunk growing taller.' })))
  expect(await screen.findByText(/Second chunk growing taller\./)).toBeInTheDocument()
  expect(scroller.scrollTop).toBe(420)

  // Reply completion via SSE chat-changed must still leave scrollTop untouched.
  currentMessages = [
    makeMessage(1, 'user', 'question'),
    makeMessage(3, 'assistant', 'First chunk. Second chunk growing taller.'),
  ]
  stubScrollMetrics(scroller, { scrollHeight: 2600, clientHeight: 500 })
  const sseCall = vi.mocked(useSSE).mock.lastCall!
  await act(async () => { sseCall[1]['chat-changed']('') })
  expect(await screen.findByText('First chunk. Second chunk growing taller.')).toBeInTheDocument()
  expect(scroller.scrollTop).toBe(420)

  // Scrolling back near the bottom re-pins auto-scroll for subsequent messages.
  scroller.scrollTop = 2070 // distanceFromBottom = 30 <= 50
  fireEvent.scroll(scroller)
  currentMessages = [...currentMessages, makeMessage(4, 'assistant', 'Follow-up after re-pin')]
  stubScrollMetrics(scroller, { scrollHeight: 2900, clientHeight: 500 })
  await act(async () => { sseCall[1]['chat-changed']('') })
  expect(await screen.findByText('Follow-up after re-pin')).toBeInTheDocument()
  expect(scroller.scrollTop).toBe(2400)
})

it('auto-scrolls back to the bottom when the user explicitly submits a new message while scrolled up', async () => {
  setup({
    messages: [makeMessage(1, 'user', 'old question'), makeMessage(2, 'assistant', 'old answer')],
    total: 2,
    active_session: ACTIVE_SESSION,
  })
  post.mockImplementation((path: string) => path === '/api/chat/job' ? new Promise(() => {}) : Promise.resolve({}))
  render(page())
  const composer = await readyComposer()
  const scroller = screen.getByText('old answer').closest('.overflow-y-auto') as HTMLElement
  stubScrollMetrics(scroller, { scrollHeight: 2000, clientHeight: 500, scrollTop: 1500 })
  fireEvent.scroll(scroller)

  // Scroll up to read old messages.
  scroller.scrollTop = 200
  fireEvent.scroll(scroller)
  expect(scroller.scrollTop).toBe(200)

  // Submitting a new message re-pins and scrolls down to show Sending...
  stubScrollMetrics(scroller, { scrollHeight: 2150, clientHeight: 500 })
  fireEvent.click(screen.getByRole('button', { name: 'Send message' }))
  expect(screen.getByText('Sending...')).toBeInTheDocument()
  await waitFor(() => expect(scroller.scrollTop).toBe(1650))
  expect(composer).toBeDisabled()
})

it('unpins immediately on upward wheel before a scroll event fires so rapid deltas cannot pull back down', async () => {
  MockEventSource.reset()
  setup({ messages: [makeMessage(1, 'user', 'question'), pendingRow('2026-01-01T00:00:00Z')], total: 2, active_session: ACTIVE_SESSION })
  render(page())
  const source = await openDeltaStream()
  const scroller = screen.getByText('question').closest('.overflow-y-auto') as HTMLElement
  stubScrollMetrics(scroller, { scrollHeight: 2000, clientHeight: 500, scrollTop: 1500 })
  fireEvent.scroll(scroller)

  // Upward wheel before the browser dispatches its scroll event.
  fireEvent.wheel(scroller, { deltaY: -80 })
  stubScrollMetrics(scroller, { scrollHeight: 2300, clientHeight: 500 })
  act(() => source.emit('chat-delta', JSON.stringify({ id: 3, delta: 'Streaming token' })))
  expect(await screen.findByText('Streaming token')).toBeInTheDocument()
  expect(scroller.scrollTop).toBe(1500)
})

it('resets the scroll pin and scrolls to bottom when another tab replaces the active session', async () => {
  setup()
  let sessionVersion = 'session-v1'
  let currentMessages = [
    makeMessage(1, 'user', 'first session question'),
    makeMessage(2, 'assistant', 'first session answer'),
  ]
  get.mockImplementation(async (path: string) => path.startsWith('/api/ai-models')
    ? catalog
    : {
      messages: currentMessages,
      total: currentMessages.length,
      active_session: ACTIVE_SESSION,
      active_session_version: sessionVersion,
    })

  render(page())
  expect(await screen.findByText('first session answer')).toBeInTheDocument()
  const scroller = screen.getByText('first session answer').closest('.overflow-y-auto') as HTMLElement
  stubScrollMetrics(scroller, { scrollHeight: 2000, clientHeight: 500, scrollTop: 1500 })
  fireEvent.scroll(scroller)

  // Scroll up in session-v1; ordinary refresh in the same session stays put.
  scroller.scrollTop = 300
  fireEvent.scroll(scroller)
  const sseCall = vi.mocked(useSSE).mock.lastCall!
  await act(async () => { sseCall[1]['chat-changed']('') })
  await waitFor(() => expect(get.mock.calls.filter(([p]) => p === '/api/chat/job')).toHaveLength(2))
  expect(scroller.scrollTop).toBe(300)

  // Another tab replaces the session (new active_session_version): scroll pin
  // resets so the replacement conversation lands at the bottom.
  sessionVersion = 'session-v2'
  currentMessages = [
    makeMessage(10, 'user', 'replacement session question'),
    makeMessage(11, 'assistant', 'replacement session answer'),
  ]
  stubScrollMetrics(scroller, { scrollHeight: 2200, clientHeight: 500 })
  await act(async () => { sseCall[1]['chat-changed']('') })
  expect(await screen.findByText('replacement session answer')).toBeInTheDocument()
  expect(scroller.scrollTop).toBe(1700)
})

// ---------------------------------------------------------------------------
// Drawer (serverManagedModel) mode & page wrappers
// ---------------------------------------------------------------------------

const SUPPORT_CATALOG = {
  providers: {
    claude: [{ id: 'sonnet', name: 'Sonnet', provider: 'claude', credential_sources: ['server'] }],
  },
  provider_status: {},
}

function setupSupportChat(overrides: Record<string, unknown> = {}) {
  get.mockImplementation(async (path: string) => {
    if (path.startsWith('/api/ai-models')) return SUPPORT_CATALOG
    return {
      messages: [],
      proposals: [],
      active_session_version: 'v1',
      processing: false,
      config: {
        enabled: true,
        allow_writes: false,
        provider: 'claude',
        model: 'sonnet',
        configured: true,
      },
      ...overrides,
    }
  })
  remove.mockResolvedValue({ cleared: true })
}

it('drawer hides per-chat pickers, auto-inits with server credentials, and sends the support-chat payload', async () => {
  setupSupportChat()
  post.mockImplementation(async (path: string) => {
    if (path.endsWith('/init')) {
      return {
        session_id: 'sess-1',
        ai_provider: 'claude',
        ai_model: 'sonnet',
        active_session_version: 'v2',
      }
    }
    return { message_id: 10, assistant_message_id: 11, status: 'pending' }
  })

  const onHistoryLoaded = vi.fn()
  const user = userEvent.setup()

  const { unmount } = render(
    <ChatUI
      variant="drawer"
      serverManagedModel
      apiBasePath="/api/admin/support-chat"
      sseTopic="support-chat"
      header={null}
      defaultProvider="claude"
      defaultModel="sonnet"
      onHistoryLoaded={onHistoryLoaded}
    />,
  )

  // No per-chat provider/model pickers or Start Chat button
  await waitFor(() =>
    expect(post).toHaveBeenCalledWith('/api/admin/support-chat/init', {
      ai_provider: 'claude',
      ai_model: 'sonnet',
      credential_source: 'server',
    }),
  )
  expect(screen.queryByRole('combobox', { name: 'AI Provider' })).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Start Chat' })).not.toBeInTheDocument()
  expect(onHistoryLoaded).toHaveBeenCalledWith(
    expect.objectContaining({ active_session_version: 'v1', proposals: [] }),
  )

  // Send a message with { message_id, assistant_message_id, status } response
  const textarea = screen.getByPlaceholderText('Ask a question... (Enter to send)')
  await user.type(textarea, 'Where is Jira configured?')
  await user.click(screen.getByRole('button', { name: 'Send message' }))

  await waitFor(() =>
    expect(post).toHaveBeenCalledWith('/api/admin/support-chat', {
      message: 'Where is Jira configured?',
      ai_provider: 'claude',
      ai_model: 'sonnet',
      credential_source: 'server',
    }),
  )
  expect(await screen.findByText('Where is Jira configured?')).toBeInTheDocument()
  expect(screen.getByText(/Thinking\.\../)).toBeInTheDocument()

  // Unmounting a serverManagedModel drawer must NOT call /close
  unmount()
  expect(post).not.toHaveBeenCalledWith('/api/admin/support-chat/close', expect.anything())
})

it('drawer disables input and skips auto-init when disabledNotice is provided', async () => {
  setupSupportChat()

  render(
    <ChatUI
      variant="drawer"
      serverManagedModel
      apiBasePath="/api/admin/support-chat"
      sseTopic="support-chat"
      header={null}
      defaultProvider=""
      defaultModel=""
      disabledNotice={<div data-testid="notice">Configure model first</div>}
    />,
  )

  expect(await screen.findByTestId('notice')).toBeInTheDocument()
  expect(screen.getByPlaceholderText(/Ask a question/)).toBeDisabled()
  expect(post).not.toHaveBeenCalled()
})

it('drawer renders renderMessageExtras under assistant messages and clears session with If-Match', async () => {
  const msg: ChatMessage = {
    id: 7,
    job_id: '__support__',
    role: 'assistant',
    content: 'I propose updating max_wait_minutes.',
    username: 'admin',
    ai_provider: 'claude',
    ai_model: 'sonnet',
    status: 'completed',
    created_at: '2026-04-10T10:00:00Z',
  }
  setupSupportChat({ messages: [msg], active_session_version: 'ver-42' })
  post.mockResolvedValue({
    session_id: 'sess-1',
    ai_provider: 'claude',
    ai_model: 'sonnet',
    active_session_version: 'ver-42',
  })

  const onHistoryLoaded = vi.fn()
  const user = userEvent.setup()

  render(
    <ChatUI
      variant="drawer"
      serverManagedModel
      apiBasePath="/api/admin/support-chat"
      sseTopic="support-chat"
      header={null}
      defaultProvider="claude"
      defaultModel="sonnet"
      onHistoryLoaded={onHistoryLoaded}
      renderMessageExtras={m =>
        m.id === 7 ? <div data-testid="inline-extra">Extra card for #{m.id}</div> : null
      }
      messagesFooter={<div data-testid="footer-extra">Unlinked proposal</div>}
    />,
  )

  expect(await screen.findByTestId('inline-extra')).toHaveTextContent('Extra card for #7')
  expect(screen.getByTestId('footer-extra')).toBeInTheDocument()

  await waitFor(() =>
    expect(post).toHaveBeenCalledWith('/api/admin/support-chat/init', expect.anything()),
  )

  await user.click(screen.getByRole('button', { name: 'New Session' }))

  await waitFor(() =>
    expect(remove).toHaveBeenCalledWith('/api/admin/support-chat', undefined, {
      headers: { 'If-Match': 'ver-42' },
    }),
  )
  expect(screen.queryByTestId('inline-extra')).not.toBeInTheDocument()
  expect(onHistoryLoaded).toHaveBeenLastCalledWith(
    expect.objectContaining({ messages: [], proposals: [] }),
  )
})

it('AdminChatPage prefills admin defaults without starting chat', async () => {
  currentRole = 'admin'
  post.mockResolvedValue({})
  get.mockImplementation(async (path: string) => path === '/api/default-server-settings'
    ? { ai_provider: 'openai', ai_model: 'gpt' }
    : path.startsWith('/api/ai-models')
      ? { providers: { openai: [{ id: 'gpt', provider: 'openai', name: 'GPT', credential_sources: ['server'] }] } }
      : { messages: [], total: 0 })
  render(<AdminChatPage />)
  expect(await screen.findByRole('button', { name: 'Start Chat' })).toBeInTheDocument()
  await waitFor(() => expect(screen.getByRole('combobox', { name: 'AI Model' })).toHaveValue('gpt'))
  expect(screen.queryByRole('switch', { name: 'Use server credentials' })).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled()
  expect(post).not.toHaveBeenCalledWith('/api/admin/chat/init', expect.anything())
})

it('AdminChatPage renders naive UTC timestamps in local time with no attachment UI', async () => {
  currentRole = 'admin'
  post.mockResolvedValue({})
  const naiveUtc = '2026-11-20 14:27:56'
  const expectedLocal = new Date(Date.UTC(2026, 10, 20, 14, 27, 56)).toLocaleString()
  get.mockImplementation(async (path: string) => path === '/api/default-server-settings'
    ? { ai_provider: 'openai', ai_model: 'gpt' }
    : path.startsWith('/api/ai-models')
      ? { providers: { openai: [{ id: 'gpt', provider: 'openai', name: 'GPT', credential_sources: ['server'] }] } }
      : {
        messages: [
          { id: 1, job_id: '', role: 'assistant', content: 'admin reply', username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: naiveUtc },
        ],
        total: 1,
        active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'server' },
      })
  render(<AdminChatPage />)
  expect(await screen.findByText('admin reply')).toBeInTheDocument()
  expect(screen.getByText(expectedLocal)).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /attach files/i })).not.toBeInTheDocument()
  expect(screen.queryByText(/cannot attach files/i)).not.toBeInTheDocument()
})

it.each([
  { displayName: 'cli-suite-8.3.3-ga-direct', buildNumber: 310, summary: '1 failure' },
  {
    displayName: 'openshift-virtualization-mtv-4.20-ocp-4.20-tier2-vsphere-cold-migration-storage-offload-e2e-regression-suite',
    buildNumber: 12345,
    summary: '12 failed tests across vsphere cold-migration and storage-offload suites with several flaky reboots',
  },
])('ChatPage renders header and pre-start toolbar, then starts a session for $displayName #$buildNumber', async ({ displayName, buildNumber, summary }) => {
  get.mockImplementation(async (path: string) => path === '/results/job-759'
    ? {
      result: {
        job_name: 'cli-suite',
        display_name: displayName,
        build_number: buildNumber,
        summary,
        ai_provider: 'openai',
        ai_model: 'gpt',
      },
    }
    : path.startsWith('/api/ai-models')
      ? { providers: { openai: [{ id: 'gpt', provider: 'openai', name: 'GPT', credential_sources: ['user'] }] } }
      : { messages: [], total: 0 })
  post.mockResolvedValue({ ready: true, session_id: 'session' })
  const user = userEvent.setup()
  render(
    <MemoryRouter initialEntries={['/chat/job-759']}>
      <Routes>
        <Route path="/chat/:jobId" element={<ChatPage />} />
      </Routes>
    </MemoryRouter>,
  )
  const heading = await screen.findByRole('heading', { name: `Chat: ${displayName} #${buildNumber}` })
  expect(heading).toBeInTheDocument()
  const buildLabel = within(heading).getByText(`#${buildNumber}`)
  expect(buildLabel).toBeInTheDocument()
  expect(within(heading).getByText(`Chat: ${displayName}`)).not.toBe(buildLabel)
  expect(screen.getByText(summary)).toBeInTheDocument()
  expect(screen.getByRole('link', { name: 'Results' })).toBeInTheDocument()
  expect(screen.getByRole('combobox', { name: 'AI Provider' })).toBeInTheDocument()
  expect(screen.getByRole('combobox', { name: 'AI Model' })).toBeInTheDocument()
  expect(screen.getByRole('combobox', { name: 'Select Chat thinking level' })).toBeInTheDocument()
  await waitFor(() => expect(screen.getByRole('button', { name: 'Start Chat' })).toBeEnabled())
  expect(screen.getByRole('button', { name: 'Copy all messages' })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'New Session' })).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: 'Start Chat' }))
  await waitFor(() => expect(post).toHaveBeenCalledWith('/api/chat/job-759/init', { ai_provider: 'openai', ai_model: 'gpt', thinking_level: 'off' }))
  expect(await screen.findByText('OpenAI / gpt · User')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Copy all messages' })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'New Session' })).toBeInTheDocument()
})

// The page chat's composer sits at the bottom of the viewport: its height
// feeds --bottom-bar-offset so floating bottom-right controls lift above it.
// The drawer support chat renders inside an overlay panel, so it must never
// publish a height of its own nor disturb a page chat registered alongside it
// (#794).
const bottomBarOffset = () => document.documentElement.style.getPropertyValue('--bottom-bar-offset')

it.each<{
  variant: 'page' | 'drawer'
  serverManagedModel: boolean
  apiBasePath: string
  sseTopic: string
  afterMount: string
  afterResize: string
}>([
  { variant: 'page', serverManagedModel: false, apiBasePath: '/api/chat/job', sseTopic: 'chat:job', afterMount: '69px', afterResize: '140px' },
  { variant: 'page', serverManagedModel: false, apiBasePath: '/api/admin/chat', sseTopic: 'admin-chat', afterMount: '69px', afterResize: '140px' },
  { variant: 'drawer', serverManagedModel: true, apiBasePath: '/api/admin/support-chat', sseTopic: 'support-chat', afterMount: '', afterResize: '' },
])('keeps --bottom-bar-offset in sync with the $variant composer lifecycle ($apiBasePath)', ({ variant, serverManagedModel, apiBasePath, sseTopic, afterMount, afterResize }) => {
  setup()
  const renderChat = (path: string, topic: string, v: 'page' | 'drawer', managed: boolean) =>
    render(
      <ChatUI
        variant={v}
        serverManagedModel={managed}
        apiBasePath={path}
        sseTopic={topic}
        header={<h1>Chat</h1>}
        defaultProvider="openai"
        defaultModel="gpt"
      />,
    )
  // jsdom lays out every element at height 0, so the real useRegisterBottomBar
  // would measure nothing: patch getBoundingClientRect only on the composer
  // wrapper (a DIV whose first child is the composer FORM) and pass every other
  // element through to the untouched implementation.
  let composerHeight = 69
  const realRect = HTMLElement.prototype.getBoundingClientRect
  const rectSpy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    if (this.tagName === 'DIV' && this.firstElementChild?.tagName === 'FORM') {
      return { width: 400, height: composerHeight, top: 0, left: 0, right: 400, bottom: composerHeight, x: 0, y: 0, toJSON: () => ({}) } as DOMRect
    }
    return realRect.call(this)
  })
  try {
    const { unmount } = renderChat(apiBasePath, sseTopic, variant, serverManagedModel)
    expect(bottomBarOffset()).toBe(afterMount)
    composerHeight = 140
    window.dispatchEvent(new Event('resize'))
    expect(bottomBarOffset()).toBe(afterResize)
    unmount()
    expect(bottomBarOffset()).toBe('')

    if (variant === 'drawer') {
      // Mounted concurrently over an active page chat, the drawer neither
      // overrides nor clears the page chat's offset — including on unmount.
      composerHeight = 69
      const page = renderChat('/api/chat/job', 'chat:job', 'page', false)
      expect(bottomBarOffset()).toBe('69px')
      // Mount the drawer taller than the page chat: if it (wrongly)
      // registered, the max-based sync would lift the offset to 140px.
      composerHeight = 140
      const drawer = renderChat(apiBasePath, sseTopic, 'drawer', true)
      expect(bottomBarOffset()).toBe('69px')
      drawer.unmount()
      expect(bottomBarOffset()).toBe('69px')
      page.unmount()
      expect(bottomBarOffset()).toBe('')
    }
  } finally {
    rectSpy.mockRestore()
  }
})

const PR_CONSENT_NOTICE =
  'Proposed GitHub pull request — nothing has been pushed or opened yet.\n\n' +
  'Forge: GitHub\nTarget repository: https://github.com/org/repo\n\n' +
  'Confirmation code: CODE77\n\n' +
  'To create exactly this pull request, reply in this chat with the confirmation code CODE77 within 15 minutes.\n\n' +
  'Proposal id: draft-pr-77'

it.each<{
  label: string
  action: 'Approve' | 'Reject'
  expectedMessage: string
}>([
  { label: 'Approve sends the confirmation code through POST apiBasePath', action: 'Approve', expectedMessage: 'CODE77' },
  { label: 'Reject sends the rejection reply through POST apiBasePath', action: 'Reject', expectedMessage: 'Reject — do not proceed with this draft.' },
])('1-click consent bar: $label and hides once answered', async ({ action, expectedMessage }) => {
  const user = userEvent.setup()
  setup({
    active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' },
    messages: [
      {
        id: 10,
        job_id: 'job',
        role: 'system',
        content: PR_CONSENT_NOTICE,
        username: 'alice',
        ai_provider: '',
        ai_model: '',
        status: 'completed',
        created_at: '2026-01-01T00:00:00Z',
      },
    ],
    total: 1,
  })

  render(page())
  const bar = await screen.findByTestId('chat-consent-actions-draft-pr-77')
  expect(within(bar).getByRole('button', { name: 'Approve' })).toBeInTheDocument()
  expect(within(bar).getByRole('button', { name: 'Reject' })).toBeInTheDocument()
  await user.click(within(bar).getByRole('button', { name: action }))

  await waitFor(() => expect(post).toHaveBeenCalledWith('/api/chat/job', {
    message: expectedMessage,
    ai_provider: 'openai',
    ai_model: 'gpt',
  }))
  expect(screen.queryByTestId('chat-consent-actions-draft-pr-77')).not.toBeInTheDocument()
})

it.each<{ label: string; messages: typeof history.messages }>([
  {
    label: 'a later user message already exists in the thread',
    messages: [
      { id: 10, job_id: 'job', role: 'system', content: PR_CONSENT_NOTICE, username: 'alice', ai_provider: '', ai_model: '', status: 'completed', created_at: '2026-01-01T00:00:00Z' },
      { id: 11, job_id: 'job', role: 'user', content: 'CODE77', username: 'alice', ai_provider: '', ai_model: '', status: 'completed', created_at: '2026-01-01T00:01:00Z' },
    ],
  },
  {
    label: 'the consent-shaped text was written by the assistant role instead of system',
    messages: [
      { id: 10, job_id: 'job', role: 'assistant', content: PR_CONSENT_NOTICE, username: 'alice', ai_provider: 'openai', ai_model: 'gpt', status: 'completed', created_at: '2026-01-01T00:00:00Z' },
    ],
  },
])('hides 1-click consent actions when $label', async ({ messages }) => {
  setup({
    active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' },
    messages,
    total: messages.length,
  })
  render(page())
  expect(await screen.findByText(/Proposed GitHub pull request/i)).toBeInTheDocument()
  expect(screen.queryByTestId('chat-consent-actions-draft-pr-77')).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Reject' })).not.toBeInTheDocument()
})

it('merges initExtraBody into POST /init and sends autoStartAndSend once per key', async () => {
  setup()
  const initExtraBody = { pr_repo_url: 'https://github.com/org/repo', pr_prompt: 'Open an issue first.' }
  const autoStartAndSend = { key: 'launch-1', message: 'Create a GitHub PR in https://github.com/org/repo.' }

  const { rerender } = render(
    <ChatUI
      variant="drawer"
      apiBasePath="/api/chat/job"
      sseTopic="chat:job"
      header={null}
      defaultProvider="openai"
      defaultModel="gpt"
      initExtraBody={initExtraBody}
      autoStartAndSend={autoStartAndSend}
    />,
  )

  await waitFor(() => expect(post).toHaveBeenCalledWith('/api/chat/job/init', {
    pr_repo_url: 'https://github.com/org/repo',
    pr_prompt: 'Open an issue first.',
    ai_provider: 'openai',
    ai_model: 'gpt',
    thinking_level: 'off',
  }))

  await waitFor(() => expect(post).toHaveBeenCalledWith('/api/chat/job', {
    message: 'Create a GitHub PR in https://github.com/org/repo.',
    ai_provider: 'openai',
    ai_model: 'gpt',
  }))

  // Re-rendering with the same key must not re-init or re-send.
  rerender(
    <ChatUI
      variant="drawer"
      apiBasePath="/api/chat/job"
      sseTopic="chat:job"
      header={null}
      defaultProvider="openai"
      defaultModel="gpt"
      initExtraBody={initExtraBody}
      autoStartAndSend={{ ...autoStartAndSend }}
    />,
  )
  const initCalls = post.mock.calls.filter(([path]) => path === '/api/chat/job/init')
  const sendCalls = post.mock.calls.filter(([path]) => path === '/api/chat/job')
  expect(initCalls).toHaveLength(1)
  expect(sendCalls).toHaveLength(1)
})

const PR_CONSENT_WITH_DIFF =
  'Proposed GitHub pull request — nothing has been pushed or opened yet.\n\n' +
  'Forge: GitHub\nTarget repository: https://github.com/org/repo\nBranches: fix/branch -> main\n\n' +
  'Diff:\n```diff\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1,2 +1,3 @@\n keep()\n-old()\n+new()\n+added()\n```\n\n' +
  'Confirmation code: CODE88\n\n' +
  'To create exactly this pull request, reply in this chat with the confirmation code CODE88 within 15 minutes.\n\n' +
  'Proposal id: draft-pr-88'

it.each<{
  target: 'github' | 'gitlab' | 'auto'
  targetRepo: string
  expectedBanner: string
  expectedBusy: string
}>([
  { target: 'github', targetRepo: 'https://github.com/org/tests-repo', expectedBanner: 'Working on GitHub PR…', expectedBusy: 'Working on GitHub PR…' },
  { target: 'gitlab', targetRepo: 'https://github.com/org/tests-repo', expectedBanner: 'Working on GitLab MR…', expectedBusy: 'Working on GitLab MR…' },
  { target: 'auto', targetRepo: '', expectedBanner: 'Working on PR / MR…', expectedBusy: 'Working on PR / MR…' },
])('shows PR working banner and busy thinking text for $target while pending', async ({ target, targetRepo, expectedBanner, expectedBusy }) => {
  setup({
    active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' },
    messages: [
      {
        id: 1,
        job_id: 'job',
        role: 'user',
        content: 'Create PR',
        username: 'alice',
        ai_provider: 'openai',
        ai_model: 'gpt',
        status: 'completed',
        created_at: '2026-01-01T00:00:00Z',
      },
      {
        id: 2,
        job_id: 'job',
        role: 'assistant',
        content: '',
        username: 'alice',
        ai_provider: 'openai',
        ai_model: 'gpt',
        status: 'pending',
        created_at: '2026-01-01T00:00:01Z',
      },
    ],
    total: 2,
  })

  render(
    <ChatUI
      variant="drawer"
      apiBasePath="/api/chat/job"
      sseTopic="chat:job"
      header={null}
      defaultProvider="openai"
      defaultModel="gpt"
      prWorkContext={{ target, targetRepo, jobId: 'job' }}
    />,
  )

  const banner = await screen.findByTestId('chat-pr-working-banner')
  expect(banner).toHaveTextContent(expectedBanner)
  if (targetRepo) expect(banner).toHaveTextContent('tests-repo')
  expect(screen.getAllByText(new RegExp(expectedBusy))).toHaveLength(2)
  expect(screen.queryByTestId('chat-pr-review-banner')).not.toBeInTheDocument()
})

it('shows clickable Review Changes banner and Open Diff link in _blank when a PR proposal lands (including auto context)', async () => {
  setup({
    active_session: { ai_provider: 'openai', ai_model: 'gpt', credential_source: 'user' },
    messages: [
      {
        id: 20,
        job_id: 'job',
        role: 'system',
        content: PR_CONSENT_WITH_DIFF,
        username: 'alice',
        ai_provider: '',
        ai_model: '',
        status: 'completed',
        created_at: '2026-01-01T00:00:00Z',
      },
    ],
    total: 1,
  })

  render(
    <ChatUI
      variant="drawer"
      apiBasePath="/api/chat/job"
      sseTopic="chat:job"
      header={null}
      defaultProvider="openai"
      defaultModel="gpt"
      prWorkContext={{ target: 'auto', targetRepo: '', jobId: 'job' }}
    />,
  )

  const reviewBanner = await screen.findByTestId('chat-pr-review-banner')
  expect(reviewBanner).toHaveAttribute('href', '/results/job/pr-diff/draft-pr-88')
  expect(reviewBanner).toHaveAttribute('target', '_blank')
  expect(reviewBanner).toHaveAttribute('rel', 'noopener noreferrer')
  expect(reviewBanner).toHaveTextContent(/PR \/ MR changes ready — Review diff & comment \(1 file, \+2 -1\)/)
  expect(screen.queryByTestId('chat-pr-working-banner')).not.toBeInTheDocument()

  const openDiffLink = screen.getByTestId('chat-open-diff-draft-pr-88')
  expect(openDiffLink).toHaveAttribute('href', '/results/job/pr-diff/draft-pr-88')
  expect(openDiffLink).toHaveAttribute('target', '_blank')
  expect(openDiffLink).toHaveAttribute('rel', 'noopener noreferrer')
})
