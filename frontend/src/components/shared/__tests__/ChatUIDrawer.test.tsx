import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatUI, type ChatMessage } from '@/components/shared/ChatUI'
import { resetProviderCatalogCache } from '@/lib/providerCatalog'

const get = vi.fn()
const post = vi.fn()
const remove = vi.fn()

vi.mock('@/lib/api', async importOriginal => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: {
    get: (...args: unknown[]) => get(...args),
    post: (...args: unknown[]) => post(...args),
    delete: (...args: unknown[]) => remove(...args),
  },
}))
vi.mock('@/lib/auth', () => ({
  useAuth: () => ({
    username: 'admin',
    isAdmin: true,
    authenticated: true,
    canUseServerProviders: true,
    canUseFreeProviders: true,
    role: 'admin',
  }),
}))
vi.mock('@/lib/useSSE', () => ({ useSSE: vi.fn() }))

afterEach(() => {
  cleanup()
  localStorage.clear()
  act(() => resetProviderCatalogCache())
  get.mockReset()
  post.mockReset()
  remove.mockReset()
})

const CATALOG = {
  providers: {
    claude: [{ id: 'sonnet', name: 'Sonnet', provider: 'claude', credential_sources: ['server'] }],
  },
  provider_status: {},
}

function mockSupportHistory(overrides: Record<string, unknown> = {}) {
  get.mockImplementation(async (path: string) => {
    if (path.startsWith('/api/ai-models')) return CATALOG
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
}

describe('ChatUI drawer & serverManagedModel mode', () => {
  it('uses h-full, hides pickers, auto-inits with server credentials, and sends using support-chat payload', async () => {
    mockSupportHistory()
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

    const { container, unmount } = render(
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

    // Full container height instead of page-level calc(100vh-6rem)
    const root = container.firstElementChild as HTMLElement
    expect(root.className).toContain('h-full')
    expect(root.className).not.toContain('calc(100vh')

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
    // Drawer uses a concise single-line placeholder so text never clips at 440px width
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
    expect(screen.getByText(/Thinking\.\.\./)).toBeInTheDocument()

    // Unmounting serverManagedModel drawer must NOT call /close
    unmount()
    expect(post).not.toHaveBeenCalledWith('/api/admin/support-chat/close', expect.anything())
  })

  it('disables input and skips auto-init when disabledNotice is provided', async () => {
    mockSupportHistory()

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

  it('renders renderMessageExtras under assistant messages and clears session with If-Match', async () => {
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
    mockSupportHistory({
      messages: [msg],
      active_session_version: 'ver-42',
    })
    post.mockResolvedValue({
      session_id: 'sess-1',
      ai_provider: 'claude',
      ai_model: 'sonnet',
      active_session_version: 'ver-42',
    })
    remove.mockResolvedValue({ cleared: true })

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
})
