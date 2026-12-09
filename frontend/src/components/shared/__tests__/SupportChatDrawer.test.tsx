import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SupportChatDrawer } from '@/components/shared/SupportChatDrawer'
import { resetProviderCatalogCache } from '@/lib/providerCatalog'
import { SETTINGS_CHANGED_EVENT } from '@/lib/supportChat'
import type { ChatMessage, SupportChatConfig, SupportChatProposal } from '@/types'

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

const BASE_CONFIG: SupportChatConfig = {
  enabled: true,
  allow_writes: false,
  provider: 'claude',
  model: 'claude-sonnet-4',
  configured: true,
}

const CATALOG = {
  providers: {
    claude: [{ id: 'claude-sonnet-4', name: 'Claude Sonnet 4', provider: 'claude', credential_sources: ['server'] }],
  },
  provider_status: {},
}

function makeProposal(overrides: Partial<SupportChatProposal> = {}): SupportChatProposal {
  return {
    id: 'prop-1',
    assistant_message_id: 20,
    setting_key: 'max_wait_minutes',
    setting_label: 'Max wait minutes',
    action: 'set',
    current_value: '60',
    current_source: 'default',
    proposed_value: '90',
    restart_required: false,
    value_trap: '',
    reason: 'Allow longer Jenkins builds.',
    status: 'pending',
    created_at: '2026-04-10T10:00:00Z',
    expires_at: '2026-04-10T11:00:00Z',
    resolved_at: null,
    ...overrides,
  }
}

function renderDrawer(
  config: SupportChatConfig = BASE_CONFIG,
  onClose = vi.fn(),
  onConfigUpdated = vi.fn(),
) {
  return {
    onClose,
    onConfigUpdated,
    ...render(
      <MemoryRouter>
        <SupportChatDrawer config={config} onClose={onClose} onConfigUpdated={onConfigUpdated} />
      </MemoryRouter>,
    ),
  }
}

describe('SupportChatDrawer', () => {
  it('shows Read-only badge, model pill linking to Server settings, and closes on Escape or Close button', async () => {
    get.mockImplementation(async (path: string) =>
      path.startsWith('/api/ai-models')
        ? CATALOG
        : {
            messages: [],
            proposals: [],
            active_session_version: 'v1',
            processing: false,
            config: BASE_CONFIG,
          },
    )
    post.mockResolvedValue({
      session_id: 's1',
      ai_provider: 'claude',
      ai_model: 'claude-sonnet-4',
      active_session_version: 'v1',
    })

    const user = userEvent.setup()
    const { onClose } = renderDrawer()

    expect(screen.getByTestId('support-chat-drawer')).toBeInTheDocument()
    expect(screen.getByText('Support Chat')).toBeInTheDocument()
    expect(screen.getByTestId('support-chat-mode-badge')).toHaveTextContent('Read-only')

    const modelPill = screen.getByTestId('support-chat-model-pill')
    expect(modelPill).toHaveTextContent('claude / claude-sonnet-4')
    expect(modelPill).toHaveAttribute('href', '/admin/settings?tab=Server')

    // Escape closes
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledTimes(1)

    // Close button closes
    await user.click(screen.getByRole('button', { name: 'Close Support Chat' }))
    expect(onClose).toHaveBeenCalledTimes(2)
  })

  it('shows Read / Write amber badge when allow_writes is enabled', async () => {
    const rwConfig: SupportChatConfig = { ...BASE_CONFIG, allow_writes: true }
    get.mockImplementation(async (path: string) =>
      path.startsWith('/api/ai-models')
        ? CATALOG
        : {
            messages: [],
            proposals: [],
            active_session_version: 'v1',
            processing: false,
            config: rwConfig,
          },
    )
    post.mockResolvedValue({
      session_id: 's1',
      ai_provider: 'claude',
      ai_model: 'claude-sonnet-4',
      active_session_version: 'v1',
    })

    renderDrawer(rwConfig)
    const badge = screen.getByTestId('support-chat-mode-badge')
    expect(badge).toHaveTextContent('Read / Write')
    expect(badge.className).toContain('text-signal-amber')
  })

  it('shows Not configured badge and actionable notice linking to Server Settings when model is missing', async () => {
    const unconfigured: SupportChatConfig = {
      enabled: true,
      allow_writes: false,
      provider: '',
      model: '',
      configured: false,
    }
    get.mockImplementation(async (path: string) =>
      path.startsWith('/api/ai-models')
        ? CATALOG
        : {
            messages: [],
            proposals: [],
            active_session_version: '',
            processing: false,
            config: unconfigured,
          },
    )

    renderDrawer(unconfigured)

    expect(screen.getByTestId('support-chat-model-pill')).toHaveTextContent('Not configured')
    const notice = await screen.findByTestId('support-chat-unconfigured-notice')
    expect(notice).toBeInTheDocument()
    const link = notice.querySelector('a')
    expect(link).toHaveAttribute('href', '/admin/settings?tab=Server')
    expect(screen.getByPlaceholderText(/Ask a question/)).toBeDisabled()
    expect(post).not.toHaveBeenCalled()
  })

  it('renders linked proposals inline under assistant messages, unlinked pending proposals at bottom, and applies live', async () => {
    const rwConfig: SupportChatConfig = { ...BASE_CONFIG, allow_writes: true }
    const assistantMsg: ChatMessage = {
      id: 20,
      job_id: '__support__',
      role: 'assistant',
      content: 'I can raise max_wait_minutes to 90.',
      username: 'admin',
      ai_provider: 'claude',
      ai_model: 'claude-sonnet-4',
      status: 'completed',
      created_at: '2026-04-10T10:00:00Z',
    }
    const linkedProposal = makeProposal({ id: 'prop-linked', assistant_message_id: 20 })
    const unlinkedProposal = makeProposal({
      id: 'prop-unlinked',
      assistant_message_id: null,
      setting_key: 'poll_interval_minutes',
      setting_label: 'Poll interval minutes',
    })

    get.mockImplementation(async (path: string) =>
      path.startsWith('/api/ai-models')
        ? CATALOG
        : {
            messages: [assistantMsg],
            proposals: [linkedProposal, unlinkedProposal],
            active_session_version: 'v1',
            processing: false,
            config: rwConfig,
          },
    )
    post.mockImplementation(async (path: string) => {
      if (path.endsWith('/init')) {
        return {
          session_id: 's1',
          ai_provider: 'claude',
          ai_model: 'claude-sonnet-4',
          active_session_version: 'v1',
        }
      }
      if (path.endsWith('/proposals/prop-linked/apply')) {
        return {
          applied: true,
          proposal: { ...linkedProposal, status: 'applied', resolved_at: '2026-04-10T10:02:00Z' },
        }
      }
      return {}
    })

    const onSettingsEvent = vi.fn()
    window.addEventListener(SETTINGS_CHANGED_EVENT, onSettingsEvent)
    const user = userEvent.setup()

    try {
      const { onConfigUpdated } = renderDrawer(rwConfig)

      expect(await screen.findByTestId('support-proposal-card-prop-linked')).toBeInTheDocument()
      expect(screen.getByTestId('support-chat-unlinked-proposals')).toBeInTheDocument()
      expect(screen.getByTestId('support-proposal-card-prop-unlinked')).toBeInTheDocument()
      expect(onConfigUpdated).toHaveBeenCalledWith(rwConfig)

      // Apply the linked proposal
      const linkedCard = screen.getByTestId('support-proposal-card-prop-linked')
      const applyBtn = linkedCard.querySelector('button')!
      await user.click(applyBtn)

      await waitFor(() =>
        expect(screen.getByTestId('proposal-status-prop-linked')).toHaveTextContent('Applied'),
      )
      expect(onSettingsEvent).toHaveBeenCalledTimes(1)
    } finally {
      window.removeEventListener(SETTINGS_CHANGED_EVENT, onSettingsEvent)
    }
  })
})
