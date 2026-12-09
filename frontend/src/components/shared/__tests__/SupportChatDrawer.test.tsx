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

    const drawer = screen.getByTestId('support-chat-drawer')
    expect(drawer).toBeInTheDocument()
    expect(drawer.className).toContain('fixed')
    expect(drawer.className).toContain('md:right-4')
    expect(drawer.className).toContain('md:top-16')
    expect(drawer.className).toContain('md:bottom-4')
    expect(drawer.className).toContain('md:rounded-xl')
    expect(drawer.className).toContain('md:shadow-2xl')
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

  describe('desktop resize handle', () => {
    function setupIdleMocks() {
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
    }

    function setViewportWidth(value: number) {
      Object.defineProperty(window, 'innerWidth', {
        writable: true,
        configurable: true,
        value,
      })
    }

    it('loads persisted width from localStorage and clamps invalid, undersized, and oversized values', () => {
      setupIdleMocks()
      setViewportWidth(1200) // maxWidth = floor(1200 * 0.75) = 900

      // Valid persisted width
      localStorage.setItem('rootcoz-support-chat-width', '560')
      const { unmount } = renderDrawer()
      const drawer = screen.getByTestId('support-chat-drawer')
      const handle = screen.getByRole('separator', { name: 'Resize Support Chat drawer' })
      expect(drawer.style.getPropertyValue('--support-chat-width')).toBe('560px')
      expect(handle).toHaveAttribute('aria-orientation', 'vertical')
      expect(handle).toHaveAttribute('aria-valuemin', '320')
      expect(handle).toHaveAttribute('aria-valuemax', '900')
      expect(handle).toHaveAttribute('aria-valuenow', '560')
      expect(handle).toHaveAttribute('tabindex', '0')
      unmount()

      // Invalid / NaN -> fallback to 440
      localStorage.setItem('rootcoz-support-chat-width', 'not-a-number')
      const rInvalid = renderDrawer()
      expect(screen.getByTestId('support-chat-drawer').style.getPropertyValue('--support-chat-width')).toBe('440px')
      rInvalid.unmount()

      // Empty string -> fallback to 440 (not clamped 0 -> 320)
      localStorage.setItem('rootcoz-support-chat-width', '   ')
      const rEmpty = renderDrawer()
      expect(screen.getByTestId('support-chat-drawer').style.getPropertyValue('--support-chat-width')).toBe('440px')
      rEmpty.unmount()

      // Below MIN_WIDTH -> clamped to 320
      localStorage.setItem('rootcoz-support-chat-width', '120')
      const rMin = renderDrawer()
      expect(screen.getByTestId('support-chat-drawer').style.getPropertyValue('--support-chat-width')).toBe('320px')
      rMin.unmount()

      // Above maxWidth -> clamped to 900, and shrinking viewport re-clamps live
      localStorage.setItem('rootcoz-support-chat-width', '2000')
      renderDrawer()
      expect(screen.getByTestId('support-chat-drawer').style.getPropertyValue('--support-chat-width')).toBe('900px')

      act(() => {
        setViewportWidth(800) // nextMax = floor(800 * 0.75) = 600
        window.dispatchEvent(new Event('resize'))
      })
      expect(screen.getByTestId('support-chat-drawer').style.getPropertyValue('--support-chat-width')).toBe('600px')
      expect(screen.getByRole('separator', { name: 'Resize Support Chat drawer' })).toHaveAttribute(
        'aria-valuemax',
        '600',
      )
    })

    it('drags to resize, persists to localStorage, and restores body styles cleanly', () => {
      setupIdleMocks()
      setViewportWidth(1280) // maxWidth = 960
      renderDrawer()

      const drawer = screen.getByTestId('support-chat-drawer')
      const handle = screen.getByTestId('support-chat-resize-handle')
      expect(drawer.style.getPropertyValue('--support-chat-width')).toBe('440px')

      // Start drag at clientX=800 with pointerId=1
      fireEvent.pointerDown(handle, { button: 0, clientX: 800, pointerId: 1 })
      expect(document.body.style.cursor).toBe('col-resize')
      expect(document.body.style.userSelect).toBe('none')

      // Drag left by 120px -> wider (440 + 120 = 560)
      fireEvent.pointerMove(window, { clientX: 680, pointerId: 1 })
      expect(drawer.style.getPropertyValue('--support-chat-width')).toBe('560px')
      expect(handle).toHaveAttribute('aria-valuenow', '560')

      // A second touch/pointer must neither move the panel nor terminate the active drag
      fireEvent.pointerMove(window, { clientX: 400, pointerId: 2 })
      expect(drawer.style.getPropertyValue('--support-chat-width')).toBe('560px')
      fireEvent.pointerUp(window, { pointerId: 2 })
      expect(document.body.style.cursor).toBe('col-resize')
      expect(localStorage.getItem('rootcoz-support-chat-width')).toBeNull()

      // Finish drag with originating pointerId=1 -> persists and restores body styles
      fireEvent.pointerUp(window, { pointerId: 1 })
      expect(document.body.style.cursor).toBe('')
      expect(document.body.style.userSelect).toBe('')
      expect(localStorage.getItem('rootcoz-support-chat-width')).toBe('560')

      // Double-click resets to 440px and persists
      fireEvent.doubleClick(handle)
      expect(drawer.style.getPropertyValue('--support-chat-width')).toBe('440px')
      expect(handle).toHaveAttribute('aria-valuenow', '440')
      expect(localStorage.getItem('rootcoz-support-chat-width')).toBe('440')
    })

    it('restores body cursor and userSelect if unmounted mid-drag', () => {
      setupIdleMocks()
      setViewportWidth(1280)
      const { unmount } = renderDrawer()

      const handle = screen.getByTestId('support-chat-resize-handle')
      fireEvent.pointerDown(handle, { button: 0, clientX: 800 })
      expect(document.body.style.cursor).toBe('col-resize')
      expect(document.body.style.userSelect).toBe('none')

      unmount()
      expect(document.body.style.cursor).toBe('')
      expect(document.body.style.userSelect).toBe('')
    })

    it('supports keyboard ArrowLeft, ArrowRight, Enter, and Home resizing', () => {
      setupIdleMocks()
      setViewportWidth(1280)
      renderDrawer()

      const drawer = screen.getByTestId('support-chat-drawer')
      const handle = screen.getByRole('separator', { name: 'Resize Support Chat drawer' })

      // ArrowLeft widens by 24px (440 -> 464)
      fireEvent.keyDown(handle, { key: 'ArrowLeft' })
      expect(drawer.style.getPropertyValue('--support-chat-width')).toBe('464px')
      expect(handle).toHaveAttribute('aria-valuenow', '464')
      expect(localStorage.getItem('rootcoz-support-chat-width')).toBe('464')

      // ArrowRight narrows by 24px (464 -> 440 -> 416)
      fireEvent.keyDown(handle, { key: 'ArrowRight' })
      fireEvent.keyDown(handle, { key: 'ArrowRight' })
      expect(drawer.style.getPropertyValue('--support-chat-width')).toBe('416px')
      expect(localStorage.getItem('rootcoz-support-chat-width')).toBe('416')

      // Enter resets to 440
      fireEvent.keyDown(handle, { key: 'Enter' })
      expect(drawer.style.getPropertyValue('--support-chat-width')).toBe('440px')
      expect(localStorage.getItem('rootcoz-support-chat-width')).toBe('440')

      // Widen again then Home resets to 440
      fireEvent.keyDown(handle, { key: 'ArrowLeft' })
      expect(drawer.style.getPropertyValue('--support-chat-width')).toBe('464px')
      fireEvent.keyDown(handle, { key: 'Home' })
      expect(drawer.style.getPropertyValue('--support-chat-width')).toBe('440px')
      expect(localStorage.getItem('rootcoz-support-chat-width')).toBe('440')
    })

    it('moves focus into the drawer on open and wraps Tab/Shift+Tab inside the full-screen mobile overlay (including matchMedia 48rem)', () => {
      setupIdleMocks()
      // Simulate large root font size (e.g. 20px => 48rem = 960px) on an 800px viewport:
      // innerWidth > 768, yet matchMedia('(min-width: 48rem)').matches is false.
      setViewportWidth(800)
      const originalMatchMedia = window.matchMedia
      Object.defineProperty(window, 'matchMedia', {
        writable: true,
        configurable: true,
        value: vi.fn().mockImplementation((query: string) => ({
          matches: query !== '(min-width: 48rem)',
          media: query,
          addEventListener: vi.fn(),
          removeEventListener: vi.fn(),
        })),
      })

      try {
        render(
          <MemoryRouter>
            <button type="button" data-testid="background-control">
              Behind Panel
            </button>
            <SupportChatDrawer config={BASE_CONFIG} onClose={vi.fn()} />
          </MemoryRouter>,
        )

        const drawer = screen.getByTestId('support-chat-drawer')
        const closeBtn = screen.getByRole('button', { name: 'Close Support Chat' })
        const bgBtn = screen.getByTestId('background-control')

        expect(drawer).toHaveAttribute('role', 'dialog')
        expect(drawer).toHaveAttribute('aria-modal', 'true')
        expect(closeBtn).toHaveFocus()

        const focusables = Array.from(
          drawer.querySelectorAll<HTMLElement>(
            'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
          ),
        ).filter(el => !el.classList.contains('hidden'))
        expect(focusables.length).toBeGreaterThan(1)
        const lastFocusable = focusables[focusables.length - 1]
        expect(lastFocusable).not.toBe(closeBtn)

        // Shift+Tab from first focusable wraps specifically to the LAST focusable control inside the panel
        fireEvent.keyDown(window, { key: 'Tab', shiftKey: true })
        expect(lastFocusable).toHaveFocus()
        expect(closeBtn).not.toHaveFocus()
        expect(bgBtn).not.toHaveFocus()

        // Tab from last focusable wraps specifically back to the FIRST focusable control (closeBtn)
        fireEvent.keyDown(window, { key: 'Tab' })
        expect(closeBtn).toHaveFocus()
        expect(lastFocusable).not.toHaveFocus()
        expect(bgBtn).not.toHaveFocus()
      } finally {
        Object.defineProperty(window, 'matchMedia', {
          writable: true,
          configurable: true,
          value: originalMatchMedia,
        })
        setViewportWidth(1280)
      }
    })
  })
})
