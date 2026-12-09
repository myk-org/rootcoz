import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { api } from '@/lib/api'
import { SETTINGS_CHANGED_EVENT } from '@/lib/supportChat'
import { Layout } from '../Layout'

// Mock useAuth to control role/admin state
const mockAuth = {
  username: 'testuser',
  isAdmin: false,
  isOperator: false,
  canViewReports: false,
  role: 'reviewer',
  loading: false,
  authenticated: true,
  login: vi.fn(),
  logout: vi.fn(),
  refreshAuth: vi.fn(),
}

vi.mock('@/lib/auth', () => ({
  useAuth: () => mockAuth,
}))

import { useSSE } from '@/lib/useSSE'

const mockUseSSE = useSSE as unknown as ReturnType<typeof vi.fn>

vi.mock('@/lib/api', () => ({
  api: {
    get: vi.fn().mockResolvedValue({}),
    post: vi.fn(),
  },
}))

vi.mock('../UserBadge', () => ({
  UserBadge: () => <div data-testid="user-badge">UserBadge</div>,
}))

vi.mock('@/components/shared/SupportChatDrawer', () => ({
  SupportChatDrawer: ({ onClose }: { onClose: () => void }) => (
    <aside data-testid="support-chat-drawer">
      <button type="button" onClick={onClose}>Close Drawer</button>
    </aside>
  ),
}))

// Mock useSSE — no-op in tests (SSEProvider not mounted)
vi.mock('@/lib/useSSE', () => ({
  useSSE: vi.fn(),
}))

beforeEach(() => {
  localStorage.clear()
  mockAuth.isAdmin = false
  mockAuth.isOperator = false
  mockAuth.role = 'reviewer'
  mockAuth.authenticated = true
  mockAuth.loading = false
  mockUseSSE.mockClear()
  vi.mocked(api.get).mockReset()
  vi.mocked(api.get).mockResolvedValue({})
})

function renderLayout(pathname = '/') {
  return render(
    <MemoryRouter initialEntries={[pathname]}>
      <Routes>
        <Route element={<Layout />}>
          <Route index element={<div data-testid="page-content">Dashboard Content</div>} />
          <Route path="/history" element={<div data-testid="page-content">History Content</div>} />
          <Route path="/new-analysis" element={<div data-testid="new-analysis-page">New Analysis Content</div>} />
        </Route>
      </Routes>
    </MemoryRouter>,
  )
}

describe('Layout', () => {
  it('renders header, sidebar, and main content', () => {
    renderLayout()
    expect(screen.getByTestId('app-header')).toBeDefined()
    expect(screen.getByTestId('app-sidebar')).toBeDefined()
    expect(screen.getByTestId('page-content')).toBeDefined()
  })

  it('renders child route content via Outlet', () => {
    renderLayout()
    expect(screen.getByText('Dashboard Content')).toBeDefined()
  })

  it('lets the scroll area shrink below its content width', () => {
    // The layout row is overflow-hidden, so without min-w-0 the scroll area
    // keeps its intrinsic width and wide filter rows (History) get clipped.
    const { container } = renderLayout()
    const wrapper = container.querySelector('main')?.parentElement
    expect(wrapper?.className).toContain('min-w-0')
  })

  it('renders the RootCoz logo in the header', () => {
    renderLayout()
    expect(screen.getByText('RootCoz')).toBeDefined()
  })

  it('renders navigation links in the sidebar', () => {
    renderLayout()
    expect(screen.getByText('Dashboard')).toBeDefined()
    expect(screen.getByText('History')).toBeDefined()
  })

  it('renders mobile menu toggle in header', () => {
    renderLayout()
    expect(screen.getByTestId('mobile-menu-toggle')).toBeDefined()
  })

  it('subscribes to the multiplexed navbar topic and handles pending-count', () => {
    // #227: the badge is driven by /api/stream?topics=navbar, which emits
    // topic-prefixed events (navbar:pending-count) that useSSE maps to the
    // unprefixed handler name.
    mockAuth.isAdmin = true
    renderLayout()
    const [topic, events] = mockUseSSE.mock.calls.at(-1)!
    expect(topic).toBe('navbar')
    expect(Object.keys(events)).toContain('pending-count')
  })

  it('updates the pending badge from the navbar pending-count SSE event', () => {
    // #227: the badge is driven by SSE, not a one-shot fetch on mount
    mockAuth.isAdmin = true
    renderLayout()
    expect(screen.queryByText('3')).toBeNull()

    const events = mockUseSSE.mock.calls.at(-1)![1]
    act(() => events['pending-count']('3'))
    expect(screen.getByText('3')).toBeDefined()

    act(() => events['pending-count']('0'))
    expect(screen.queryByText('3')).toBeNull()
  })

  it('hides admin navigation for a non-admin after an admin test', () => {
    // Guards the shared mockAuth: an admin test that leaked isAdmin=true
    // would keep the admin nav items mounted for every later test.
    renderLayout()
    expect(screen.queryByText('Users')).toBeNull()
  })

  it('navigates operator to /new-analysis when pasting a job URL in the layout', () => {
    mockAuth.isOperator = true
    mockAuth.role = 'operator'
    renderLayout('/')

    const event = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent
    Object.defineProperty(event, 'clipboardData', {
      value: {
        getData: (type: string) =>
          type === 'text/plain' ? 'https://jenkins.example.com/job/my-job/42/' : '',
      },
    })
    act(() => {
      window.dispatchEvent(event)
    })

    expect(screen.getByTestId('new-analysis-page')).toBeDefined()
  })

  it('ignores global job URL paste for a reviewer', () => {
    mockAuth.isOperator = false
    mockAuth.role = 'reviewer'
    renderLayout('/')

    const event = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent
    Object.defineProperty(event, 'clipboardData', {
      value: {
        getData: (type: string) =>
          type === 'text/plain' ? 'https://jenkins.example.com/job/my-job/42/' : '',
      },
    })
    act(() => {
      window.dispatchEvent(event)
    })

    expect(screen.queryByTestId('new-analysis-page')).toBeNull()
    expect(screen.getByText('Dashboard Content')).toBeDefined()
  })

  it('does not fetch support-chat config or show Support FAB for non-admins', () => {
    mockAuth.isAdmin = false
    renderLayout()
    expect(api.get).not.toHaveBeenCalledWith('/api/admin/support-chat/config')
    expect(screen.queryByTestId('support-chat-fab')).toBeNull()
    expect(screen.queryByTestId('support-chat-toggle')).toBeNull()
  })

  it('shows floating bottom-right Support FAB for admins when enabled, hides FAB while panel is open, persists across navigation, and closes when disabled', async () => {
    mockAuth.isAdmin = true
    const user = userEvent.setup()
    let enabled = true
    let allowWrites = false
    vi.mocked(api.get).mockImplementation(async (path: string) => {
      if (path === '/api/admin/support-chat/config') {
        return {
          enabled,
          allow_writes: allowWrites,
          provider: 'claude',
          model: 'sonnet',
          configured: true,
        }
      }
      return {}
    })

    renderLayout('/')

    // Bottom-right FAB appears, top-bar toggle is gone, floating panel starts closed
    const fab = await screen.findByTestId('support-chat-fab')
    expect(fab).toHaveAttribute('aria-label', 'Open Support Chat')
    expect(fab.className).toContain('fixed')
    expect(fab.className).toContain('right-5')
    expect(fab.style.bottom).toBe('calc(1.25rem + var(--bottom-bar-offset, 0px))')
    expect(screen.queryByTestId('support-chat-toggle')).toBeNull()
    expect(screen.queryByTestId('support-chat-fab-writes-dot')).toBeNull()
    expect(screen.queryByTestId('support-chat-drawer')).toBeNull()

    // Clicking FAB opens floating panel and hides FAB while open
    await user.click(fab)
    expect(screen.getByTestId('support-chat-drawer')).toBeInTheDocument()
    expect(screen.queryByTestId('support-chat-fab')).toBeNull()

    // Navigating across routes via sidebar keeps floating panel mounted & open
    await user.click(screen.getByText('History'))
    expect(await screen.findByText('History Content')).toBeInTheDocument()
    expect(screen.getByTestId('support-chat-drawer')).toBeInTheDocument()
    expect(screen.queryByTestId('support-chat-fab')).toBeNull()

    // Closing panel restores the FAB and returns keyboard focus to it
    await user.click(screen.getByRole('button', { name: 'Close Drawer' }))
    expect(screen.queryByTestId('support-chat-drawer')).toBeNull()
    const restoredFab = await screen.findByTestId('support-chat-fab')
    expect(restoredFab).toBeInTheDocument()
    expect(restoredFab).toHaveFocus()

    // Re-open, then disable support chat via SETTINGS_CHANGED_EVENT -> auto-closes panel & hides FAB
    await user.click(screen.getByTestId('support-chat-fab'))
    expect(screen.getByTestId('support-chat-drawer')).toBeInTheDocument()
    enabled = false
    act(() => {
      window.dispatchEvent(new CustomEvent(SETTINGS_CHANGED_EVENT))
    })
    await waitFor(() => {
      expect(screen.queryByTestId('support-chat-drawer')).toBeNull()
      expect(screen.queryByTestId('support-chat-fab')).toBeNull()
    })

    // Re-enabling support chat with allow_writes via server 'settings' SSE topic refreshes config live (#17)
    const settingsCall = mockUseSSE.mock.calls.find(([topic]) => topic === 'settings')
    expect(settingsCall).toBeDefined()
    const settingsEvents = settingsCall![1] as Record<string, () => void>
    enabled = true
    allowWrites = true
    act(() => {
      settingsEvents['settings-changed']?.()
    })
    expect(await screen.findByTestId('support-chat-fab')).toBeInTheDocument()
    expect(screen.getByTestId('support-chat-fab-writes-dot')).toBeInTheDocument()

    // Out-of-order config response from an older request must NOT clobber a newer response (#4 r2)
    let resolveSlow!: (v: unknown) => void
    let resolveFast!: (v: unknown) => void
    let callNum = 0
    vi.mocked(api.get).mockImplementation((path: string) => {
      if (path === '/api/admin/support-chat/config') {
        callNum += 1
        if (callNum === 1) return new Promise(r => { resolveSlow = r })
        return new Promise(r => { resolveFast = r })
      }
      return Promise.resolve({})
    })
    act(() => {
      settingsEvents['settings-changed']?.()
      window.dispatchEvent(new CustomEvent(SETTINGS_CHANGED_EVENT))
    })
    await act(async () => {
      resolveFast({ enabled: true, allow_writes: true, provider: 'claude', model: 'sonnet', configured: true })
    })
    await act(async () => {
      // Stale older response says enabled: false — must be ignored!
      resolveSlow({ enabled: false, allow_writes: false, provider: '', model: '', configured: false })
    })
    expect(screen.getByTestId('support-chat-fab')).toBeInTheDocument()
  })
})
