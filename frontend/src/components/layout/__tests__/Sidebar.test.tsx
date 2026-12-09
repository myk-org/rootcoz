import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { Sidebar } from '../Sidebar'
import { resetLastAppliedPresetForTests, type FilterPreset } from '@/lib/filterPresets'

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

vi.mock('@/lib/api', () => ({
  api: {
    get: vi.fn(),
  },
}))

import { api } from '@/lib/api'

const mockApiGet = api.get as unknown as ReturnType<typeof vi.fn>

const DASH_SERVER: FilterPreset = {
  id: 11,
  name: 'mtv-2.11',
  page: 'dashboard',
  scope: 'server',
  filters: { version: ['2.11'] },
  created_at: '2026-01-01T00:00:00',
  updated_at: '2026-01-01T00:00:00',
}

const DASH_USER: FilterPreset = {
  id: 12,
  name: 'My recent failures',
  page: 'dashboard',
  scope: 'user',
  filters: { status: ['failed'], submitted_by: 'testuser' },
  created_at: '2026-01-02T00:00:00',
  updated_at: '2026-01-02T00:00:00',
}

const REPORTS_SERVER: FilterPreset = {
  id: 21,
  name: 'cnv-5.0',
  page: 'reports',
  scope: 'server',
  filters: { version: ['5.0'] },
  created_at: '2026-01-03T00:00:00',
  updated_at: '2026-01-03T00:00:00',
}

const REPORTS_USER: FilterPreset = {
  id: 22,
  name: 'My weekly report',
  page: 'reports',
  scope: 'user',
  filters: { submitted_by: 'testuser' },
  created_at: '2026-01-04T00:00:00',
  updated_at: '2026-01-04T00:00:00',
}

function mockEndpoints(options?: {
  version?: { version: string; build?: { label?: string } } | Error
  dashboard?: FilterPreset[] | Promise<FilterPreset[]>
  reports?: FilterPreset[] | Promise<FilterPreset[]>
}) {
  mockApiGet.mockImplementation((path: string) => {
    if (path === '/api/version') {
      if (options?.version instanceof Error) return Promise.reject(options.version)
      return Promise.resolve(options?.version ?? { version: '4.5.0' })
    }
    if (path.includes('page=dashboard')) {
      return Promise.resolve(options?.dashboard ?? [])
    }
    if (path.includes('page=reports')) {
      return Promise.resolve(options?.reports ?? [])
    }
    return Promise.resolve([])
  })
}

function presetRequestCalls() {
  return mockApiGet.mock.calls.filter(([path]) =>
    String(path).startsWith('/api/user/filter-presets'),
  )
}

function LocationProbe() {
  const location = useLocation()
  return (
    <div data-testid="sidebar-location">
      {location.pathname}
      {location.search}
    </div>
  )
}

const zeroBadges = { activeCount: 0, unreadCount: 0, pendingCount: 0 }
const defaultProps = { badges: zeroBadges, mobileOpen: false, onMobileClose: vi.fn() }

function renderSidebar(pathname = '/', props = defaultProps) {
  return render(
    <MemoryRouter initialEntries={[pathname]}>
      <Routes>
        <Route
          path="*"
          element={
            <>
              <Sidebar {...props} />
              <LocationProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  )
}

describe('Sidebar', () => {
  beforeEach(async () => {
    localStorage.clear()
    document.body.style.cursor = ''
    document.body.style.userSelect = ''
    mockAuth.isAdmin = false
    mockAuth.canViewReports = false
    mockAuth.role = 'reviewer'
    mockAuth.username = 'testuser'
    mockAuth.loading = false
    mockAuth.authenticated = true
    resetLastAppliedPresetForTests()
    vi.clearAllMocks()
    mockEndpoints()
  })

  it('renders Dashboard, History, and Usage links for all users', () => {
    for (const role of ['viewer', 'reviewer', 'operator', 'admin']) {
      mockAuth.role = role
      mockAuth.isAdmin = role === 'admin'
      const { container, unmount } = renderSidebar()
      expect(screen.getByText('Dashboard')).toBeDefined()
      expect(screen.getByText('History')).toBeDefined()
      const userUsageLink = screen.getByRole('link', { name: 'My Usage' })
      expect(userUsageLink.getAttribute('href')).toBe('/usage')
      expect(userUsageLink.textContent).toBe('Usage')
      const adminUsageLink = container.querySelector('a[href="/admin/token-usage"]')
      if (role === 'admin') {
        const adminGroup = screen.getByRole('group', { name: 'Administration' })
        expect(within(adminGroup).getByText('Admin')).toBeDefined()
        const adminLink = within(adminGroup).getByRole('link', { name: 'Admin Usage' })
        expect(adminLink).toBe(adminUsageLink)
        expect(adminLink.textContent).toBe('Usage')
      } else {
        expect(screen.queryByRole('group', { name: 'Administration' })).toBeNull()
        expect(adminUsageLink).toBeNull()
      }
      expect(screen.getAllByText('Usage')).toHaveLength(role === 'admin' ? 2 : 1)
      unmount()
    }
  })

  it('uses distinct tooltips for personal and admin Usage links when collapsed', async () => {
    localStorage.setItem('rootcoz_sidebar_collapsed', 'true')
    mockAuth.isAdmin = true
    mockAuth.role = 'admin'
    renderSidebar()

    const userUsageLink = screen.getByRole('link', { name: 'My Usage' })
    const adminUsageLink = screen.getByRole('link', { name: 'Admin Usage' })
    expect(userUsageLink.getAttribute('href')).toBe('/usage')
    expect(adminUsageLink.getAttribute('href')).toBe('/admin/token-usage')

    await userEvent.hover(userUsageLink)
    await waitFor(() => {
      expect(screen.getByRole('tooltip')).toHaveTextContent('My Usage')
    })

    await userEvent.keyboard('{Escape}')
    await waitFor(() => {
      expect(screen.queryByRole('tooltip')).toBeNull()
    })

    await userEvent.hover(adminUsageLink)
    await waitFor(() => {
      expect(screen.getByRole('tooltip')).toHaveTextContent('Admin Usage')
    })
  })

  it.each([
    {
      name: 'a viewer: no Mentions, no Reports, no admin section',
      role: 'viewer',
      visible: ['Dashboard', 'History'],
      hidden: ['Mentions', 'Reports', 'Users', 'Settings', 'Chat', 'Logs', 'Tokens'],
    },
    {
      name: 'a reviewer: Mentions, but no Reports (no grant)',
      role: 'reviewer',
      visible: ['Dashboard', 'History', 'Mentions'],
      hidden: ['Reports', 'Users', 'Settings', 'Chat', 'Logs', 'Tokens'],
    },
    {
      name: 'an admin with canViewReports: full nav and admin section',
      role: 'admin',
      isAdmin: true,
      canViewReports: true,
      visible: ['Dashboard', 'History', 'Mentions', 'Reports', 'Users', 'Settings', 'Chat', 'Logs'],
      hidden: ['Tokens'],
      adminGroup: true,
      hrefs: true,
    },
    {
      // Stale auth: isAdmin true but canViewReports not refreshed — match backend grant
      name: 'an admin with a stale canViewReports flag: still the full nav',
      role: 'admin',
      isAdmin: true,
      canViewReports: false,
      visible: ['Reports', 'Users', 'Settings', 'Chat', 'Logs'],
      hidden: ['Tokens'],
      adminGroup: true,
    },
    {
      name: 'a non-admin with canViewReports: Reports only',
      role: 'reviewer',
      canViewReports: true,
      visible: ['Dashboard', 'History', 'Mentions', 'Reports'],
      hidden: ['Users', 'Settings', 'Chat', 'Logs', 'Tokens'],
    },
    {
      name: 'a non-admin without canViewReports: no Reports, no admin section',
      role: 'reviewer',
      canViewReports: false,
      visible: ['Dashboard', 'History', 'Mentions'],
      hidden: ['Reports', 'Users', 'Settings', 'Chat', 'Logs', 'Tokens'],
    },
    {
      // Never flash admin nav while auth is still resolving
      name: 'auth loading: admin section and Reports masked',
      role: 'admin',
      isAdmin: true,
      canViewReports: true,
      loading: true,
      visible: ['Dashboard', 'History'],
      hidden: ['Reports', 'Users', 'Settings', 'Chat', 'Logs', 'Tokens'],
    },
  ])('nav gating for $name', ({ role: asRole, isAdmin, canViewReports, loading, visible, hidden, adminGroup, hrefs }) => {
    mockAuth.role = asRole
    mockAuth.isAdmin = isAdmin ?? false
    mockAuth.canViewReports = canViewReports ?? false
    mockAuth.loading = loading ?? false
    const { container, unmount } = renderSidebar()

    for (const label of visible) expect(screen.getByText(label)).toBeDefined()
    for (const label of hidden) expect(screen.queryByText(label)).toBeNull()
    expect(!!screen.queryByRole('group', { name: 'Administration' })).toBe(adminGroup ?? false)
    expect(container.querySelector('a[href="/admin/token-usage"]')?.textContent ?? null).toBe(
      adminGroup ? 'Usage' : null,
    )

    if (hrefs) {
      const hrefsToCheck: Array<[label: string, href: string]> = [
        ['Dashboard', '/'],
        ['History', '/history'],
        ['Users', '/admin/users'],
        ['Reports', '/reports'],
      ]
      for (const [label, href] of hrefsToCheck) {
        expect(screen.getByText(label).closest('a')?.getAttribute('href')).toBe(href)
      }
    }
    unmount()
  })

  // ─── Mobile behavior ─────────────────────────────────────────────

  it('toggles the mobile sidebar: hidden when closed, visible with backdrop when open, backdrop click closes', async () => {
    mockAuth.isAdmin = false
    const closed = renderSidebar('/', { ...defaultProps, mobileOpen: false })
    expect(screen.queryByTestId('mobile-sidebar')).toBeNull()
    expect(screen.queryByTestId('mobile-sidebar-backdrop')).toBeNull()
    closed.unmount()

    const onClose = vi.fn()
    renderSidebar('/', { ...defaultProps, mobileOpen: true, onMobileClose: onClose })
    expect(screen.getByTestId('mobile-sidebar')).toBeDefined()
    expect(screen.getByTestId('mobile-sidebar-backdrop')).toBeDefined()
    await userEvent.click(screen.getByTestId('mobile-sidebar-backdrop'))
    expect(onClose).toHaveBeenCalledOnce()
  })

  // ─── Width restore ───────────────────────────────────────────────

  it.each([
    { name: 'default width when localStorage is empty', stored: null, expected: '200px' },
    { name: 'stored width', stored: '250', expected: '250px' },
    { name: 'clamped to MAX_WIDTH', stored: '999', expected: '320px' },
  ])('restores width: $name', ({ stored, expected }) => {
    if (stored) localStorage.setItem('rootcoz_sidebar_width', stored)
    renderSidebar()
    expect(screen.getByTestId('app-sidebar').style.width).toBe(expected)
  })

  // ─── Version footer ──────────────────────────────────────────────

  it('shows the server version linked to its release in desktop and mobile footers', async () => {
    const desktop = renderSidebar()
    await waitFor(() => {
      expect(screen.getByTestId('sidebar-version')).toHaveTextContent('RootCoz v4.5.0')
    })
    const link = screen.getByTestId('sidebar-version').querySelector('a')
    expect(link?.getAttribute('href')).toBe('https://github.com/myk-org/rootcoz/releases/tag/v4.5.0')
    expect(link?.getAttribute('target')).toBe('_blank')
    desktop.unmount()

    renderSidebar('/', { ...defaultProps, mobileOpen: true })
    await waitFor(() => {
      const footers = screen.getAllByTestId('sidebar-version')
      expect(footers.length).toBe(2)
      for (const footer of footers) {
        expect(footer).toHaveTextContent('RootCoz v4.5.0')
      }
    })
  })

  it('shows the build label beside the version — everywhere, including the collapsed tooltip', async () => {
    // #520: a floating-tag build must never read as the release it reports.
    const withBuild = { version: '4.5.0', build: { label: 'latest@d6a1f3c' } }
    mockEndpoints({ version: withBuild })
    const desktop = renderSidebar()
    await waitFor(() => {
      expect(screen.getByTestId('sidebar-version')).toHaveTextContent('RootCoz v4.5.0 · latest@d6a1f3c')
    })
    // D7: the link is the release the version names; the build is not that release,
    // so the suffix sits beside the anchor and never inside it.
    const link = screen.getByTestId('sidebar-version').querySelector('a')
    expect(link?.getAttribute('href')).toBe('https://github.com/myk-org/rootcoz/releases/tag/v4.5.0')
    expect(link?.textContent).toBe('RootCoz v4.5.0')
    expect(screen.getByTestId('sidebar-build')).toHaveTextContent('latest@d6a1f3c')
    desktop.unmount()

    const mobile = renderSidebar('/', { ...defaultProps, mobileOpen: true })
    await waitFor(() => {
      const footers = screen.getAllByTestId('sidebar-version')
      expect(footers.length).toBe(2)
      for (const footer of footers) {
        expect(footer).toHaveTextContent('RootCoz v4.5.0 · latest@d6a1f3c')
      }
    })
    mobile.unmount()

    // Collapsed: the trigger shows only "v"; the tooltip carries the full
    // version (and the build label when the image carries one).
    localStorage.setItem('rootcoz_sidebar_collapsed', 'true')
    const collapsed = renderSidebar()
    await waitFor(() => {
      expect(screen.getByTestId('sidebar-version')).toBeDefined()
    })
    const trigger = screen.getByTestId('sidebar-version').querySelector('a')
    expect(trigger?.textContent).toBe('v')
    await userEvent.hover(trigger!)
    await waitFor(() => {
      expect(screen.getByRole('tooltip')).toHaveTextContent('rootcoz v4.5.0 · latest@d6a1f3c')
    })
    collapsed.unmount()
  })

  it('handles the version fetch lifecycle: skips when unauthenticated, hides on failure, re-reads on focus', async () => {
    // Unauthenticated: never asks the server, no footer
    mockAuth.authenticated = false
    const anon = renderSidebar()
    expect(mockApiGet).not.toHaveBeenCalled()
    expect(screen.queryByTestId('sidebar-version')).toBeNull()
    anon.unmount()
    mockAuth.authenticated = true

    mockEndpoints({ version: { version: '4.5.0', build: { label: 'latest@aaaaaaa' } } })
    const live = renderSidebar()
    await waitFor(() => {
      expect(screen.getByTestId('sidebar-build')).toHaveTextContent('latest@aaaaaaa')
    })
    // A deploy replaced the build under the open page; focus picks up the new one.
    mockEndpoints({ version: { version: '4.5.0', build: { label: 'latest@bbbbbbb' } } })
    act(() => {
      window.dispatchEvent(new Event('focus'))
    })
    await waitFor(() => {
      expect(screen.getByTestId('sidebar-build')).toHaveTextContent('latest@bbbbbbb')
    })
    live.unmount()

    // Failed health endpoint: the footer stays absent
    mockEndpoints({ version: new Error('unavailable') })
    const failing = renderSidebar()
    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith('/api/version', expect.objectContaining({ signal: expect.any(AbortSignal) }))
    })
    expect(screen.queryByTestId('sidebar-version')).toBeNull()
    failing.unmount()
  })

  // ─── Saved-filter placement, viewports, keyboard & resize ────────

  it('places Server then User saved filters directly under Dashboard and Reports links', async () => {
    mockAuth.isAdmin = true
    mockAuth.canViewReports = true
    mockAuth.role = 'admin'
    mockEndpoints({
      dashboard: [DASH_USER, DASH_SERVER],
      reports: [REPORTS_USER, REPORTS_SERVER],
    })

    renderSidebar('/history', {
      badges: { activeCount: 2, unreadCount: 3, pendingCount: 1 },
      mobileOpen: false,
      onMobileClose: vi.fn(),
    })

    const desktop = screen.getByTestId('app-sidebar')
    await within(desktop).findByText('mtv-2.11')

    expect(within(desktop).queryByText('Saved filters')).toBeNull()
    expect(within(desktop).queryByText('Yours')).toBeNull()

    const dashboardLink = within(desktop).getByRole('link', { name: /Dashboard/ })
    const dashServerBtn = within(desktop).getByRole('button', { name: 'Dashboard Server saved filters' })
    const dashServerPreset = within(desktop).getByTestId('sidebar-filter-preset-11')
    const dashUserBtn = within(desktop).getByRole('button', { name: 'Dashboard User saved filters' })
    const dashUserPreset = within(desktop).getByTestId('sidebar-filter-preset-12')
    const historyLink = within(desktop).getByRole('link', { name: 'History' })
    const mentionsLink = within(desktop).getByRole('link', { name: /Mentions/ })
    const reportsLink = within(desktop).getByRole('link', { name: 'Reports' })
    const repServerBtn = within(desktop).getByRole('button', { name: 'Reports Server saved filters' })
    const repServerPreset = within(desktop).getByTestId('sidebar-filter-preset-21')
    const repUserBtn = within(desktop).getByRole('button', { name: 'Reports User saved filters' })
    const repUserPreset = within(desktop).getByTestId('sidebar-filter-preset-22')
    const usersLink = within(desktop).getByRole('link', { name: /Users/ })

    const orderedNodes = [
      dashboardLink,
      dashServerBtn,
      dashServerPreset,
      dashUserBtn,
      dashUserPreset,
      historyLink,
      mentionsLink,
      reportsLink,
      repServerBtn,
      repServerPreset,
      repUserBtn,
      repUserPreset,
      usersLink,
    ]
    for (let i = 0; i < orderedNodes.length - 1; i += 1) {
      expect(
        orderedNodes[i].compareDocumentPosition(orderedNodes[i + 1]) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy()
    }

    // Badges remain rendered accurately alongside saved-filter trees
    expect(within(dashboardLink).getByText('2')).toBeDefined()
    expect(within(mentionsLink).getByText('3')).toBeDefined()
    expect(within(usersLink).getByText('1')).toBeDefined()
  })

  it('fetches presets once for admin even when canViewReports is false', async () => {
    mockAuth.isAdmin = true
    mockAuth.canViewReports = false
    mockAuth.role = 'admin'
    mockEndpoints({
      dashboard: [DASH_SERVER],
      reports: [REPORTS_SERVER],
    })

    renderSidebar()
    const desktop = screen.getByTestId('app-sidebar')
    expect(await within(desktop).findByText('cnv-5.0')).toBeDefined()
    expect(presetRequestCalls().map(([p]) => p)).toEqual([
      '/api/user/filter-presets?page=dashboard',
      '/api/user/filter-presets?page=reports',
    ])
  })

  it('shares one preset loader and mirrors disclosure state across desktop and mobile with unique local ARIA IDs', async () => {
    mockAuth.canViewReports = true
    mockEndpoints({
      dashboard: [DASH_SERVER, DASH_USER],
      reports: [REPORTS_SERVER, REPORTS_USER],
    })

    const onClose = vi.fn()
    const { container, rerender } = render(
      <MemoryRouter initialEntries={['/']}>
        <Sidebar badges={zeroBadges} mobileOpen={true} onMobileClose={onClose} />
      </MemoryRouter>,
    )

    const desktop = screen.getByTestId('app-sidebar')
    const mobile = screen.getByTestId('mobile-sidebar')
    await within(desktop).findByText('mtv-2.11')
    await within(mobile).findByText('mtv-2.11')

    // Exactly one request per permitted page despite two mounted sidebars; version call excluded.
    expect(presetRequestCalls()).toHaveLength(2)

    // No nested interactive controls anywhere in desktop or mobile.
    expect(container.querySelectorAll('a button, button a, button button, a a')).toHaveLength(0)

    // Toggle on desktop -> mobile mirrors immediately without refetching.
    await userEvent.click(within(desktop).getByRole('button', { name: 'Dashboard Server saved filters' }))
    expect(
      within(desktop).getByRole('button', { name: 'Dashboard Server saved filters' }).getAttribute('aria-expanded'),
    ).toBe('false')
    expect(
      within(mobile).getByRole('button', { name: 'Dashboard Server saved filters' }).getAttribute('aria-expanded'),
    ).toBe('false')

    // Toggle on mobile -> desktop mirrors immediately without refetching.
    await userEvent.click(within(mobile).getByRole('button', { name: 'Reports saved filters' }))
    expect(
      within(desktop).getByRole('button', { name: 'Reports saved filters' }).getAttribute('aria-expanded'),
    ).toBe('false')
    expect(
      within(mobile).getByRole('button', { name: 'Reports saved filters' }).getAttribute('aria-expanded'),
    ).toBe('false')

    // Every aria-controls resolves inside its own aside, even for closed lists, and all IDs are unique.
    const allIds = Array.from(container.querySelectorAll('[id]')).map((el) => el.id)
    expect(new Set(allIds).size).toBe(allIds.length)

    for (const root of [desktop, mobile]) {
      const triggers = root.querySelectorAll<HTMLElement>('[aria-controls]')
      expect(triggers.length).toBe(6)
      for (const trigger of triggers) {
        const targetId = trigger.getAttribute('aria-controls')!
        const target = document.getElementById(targetId)
        expect(target).not.toBeNull()
        expect(root.contains(target)).toBe(true)
      }
    }

    // Closing and reopening mobile adds zero preset loads.
    rerender(
      <MemoryRouter initialEntries={['/']}>
        <Sidebar badges={zeroBadges} mobileOpen={false} onMobileClose={onClose} />
      </MemoryRouter>,
    )
    rerender(
      <MemoryRouter initialEntries={['/']}>
        <Sidebar badges={zeroBadges} mobileOpen={true} onMobileClose={onClose} />
      </MemoryRouter>,
    )
    expect(presetRequestCalls()).toHaveLength(2)
    expect(onClose).not.toHaveBeenCalled()
  })

  it('supports keyboard navigation, separates link vs chevron actions, and skips hidden descendants on Tab', async () => {
    const user = userEvent.setup()
    mockAuth.canViewReports = true
    mockEndpoints({
      dashboard: [DASH_SERVER, DASH_USER],
      reports: [REPORTS_SERVER],
    })
    const onClose = vi.fn()
    renderSidebar('/history', { badges: zeroBadges, mobileOpen: false, onMobileClose: onClose })

    const desktop = screen.getByTestId('app-sidebar')
    await within(desktop).findByText('mtv-2.11')

    // Tab into sidebar: first stop is Dashboard link; Enter navigates without changing disclosure.
    await user.tab()
    const dashboardLink = within(desktop).getByRole('link', { name: 'Dashboard' })
    expect(document.activeElement).toBe(dashboardLink)
    await user.keyboard('{Enter}')
    expect(screen.getByTestId('sidebar-location').textContent).toBe('/')
    const dashboardChevron = within(desktop).getByRole('button', { name: 'Dashboard saved filters' })
    expect(dashboardChevron.getAttribute('aria-expanded')).toBe('true')

    // Tab to Dashboard chevron; Enter collapses page tree without navigating or closing mobile.
    await user.tab()
    expect(document.activeElement).toBe(dashboardChevron)
    await user.keyboard('{Enter}')
    expect(dashboardChevron.getAttribute('aria-expanded')).toBe('false')
    expect(onClose).not.toHaveBeenCalled()

    // Next Tab must skip hidden Dashboard Server/User triggers and shortcuts, landing on History link!
    await user.tab()
    expect(document.activeElement).toBe(within(desktop).getByRole('link', { name: 'History' }))

    // Shift+Tab back to Dashboard chevron and press Space to reopen.
    await user.tab({ shift: true })
    expect(document.activeElement).toBe(dashboardChevron)
    await user.keyboard(' ')
    expect(dashboardChevron.getAttribute('aria-expanded')).toBe('true')

    // Tab into Dashboard Server trigger and collapse with Space; Tab skips its hidden shortcut and lands on Dashboard User trigger.
    await user.tab()
    const dashServerTrigger = within(desktop).getByRole('button', { name: 'Dashboard Server saved filters' })
    expect(document.activeElement).toBe(dashServerTrigger)
    await user.keyboard(' ')
    expect(dashServerTrigger.getAttribute('aria-expanded')).toBe('false')
    await user.tab()
    expect(document.activeElement).toBe(
      within(desktop).getByRole('button', { name: 'Dashboard User saved filters' }),
    )
  })

  it('temporarily exposes accessible preset icons with tooltips in the narrow rail without mutating saved disclosures, while mobile stays full text', async () => {
    const user = userEvent.setup()
    mockAuth.canViewReports = true
    localStorage.setItem('rootcoz_sidebar_filters:testuser:Dashboard', 'false')
    localStorage.setItem('rootcoz_sidebar_filters:testuser:DashboardUser', 'false')
    localStorage.setItem('rootcoz_sidebar_collapsed', 'true')
    mockEndpoints({
      dashboard: [DASH_SERVER, DASH_USER],
      reports: [REPORTS_SERVER],
    })

    renderSidebar('/history', { badges: zeroBadges, mobileOpen: true, onMobileClose: vi.fn() })
    const desktop = screen.getByTestId('app-sidebar')
    const mobile = screen.getByTestId('mobile-sidebar')

    // Desktop icon rail hides disclosure buttons, gives icon links & preset shortcuts accessible names,
    // and temporarily displays shortcuts even though Dashboard and DashboardUser are saved as false.
    const railPreset = await within(desktop).findByRole('button', { name: 'My recent failures' })
    expect(within(desktop).getByRole('link', { name: 'Dashboard' })).toBeDefined()
    expect(within(desktop).getByRole('link', { name: 'Reports' })).toBeDefined()
    expect(within(desktop).queryByRole('button', { name: 'Dashboard saved filters' })).toBeNull()

    await user.hover(railPreset)
    await waitFor(() => {
      expect(screen.getByRole('tooltip')).toHaveTextContent('My recent failures')
    })

    // Mobile overlay simultaneously renders the full text tree honoring the saved false states.
    expect(
      within(mobile).getByRole('button', { name: 'Dashboard saved filters' }).getAttribute('aria-expanded'),
    ).toBe('false')
    expect(localStorage.getItem('rootcoz_sidebar_filters:testuser:Dashboard')).toBe('false')
    expect(localStorage.getItem('rootcoz_sidebar_filters:testuser:DashboardUser')).toBe('false')

    // Dragging the desktop rail wide restores the exact saved disclosure states with zero extra preset fetches.
    const handle = screen.getByTestId('sidebar-resize-handle')
    fireEvent.mouseDown(handle, { clientX: 48 })
    fireEvent.mouseMove(document, { clientX: 220 })
    fireEvent.mouseUp(document)

    expect(
      within(desktop).getByRole('button', { name: 'Dashboard saved filters' }).getAttribute('aria-expanded'),
    ).toBe('false')
    await user.click(within(desktop).getByRole('button', { name: 'Dashboard saved filters' }))
    expect(
      within(desktop).getByRole('button', { name: 'Dashboard User saved filters' }).getAttribute('aria-expanded'),
    ).toBe('false')
    expect(presetRequestCalls()).toHaveLength(2)
  })

  it('persists width only on mouseup, clamps/collapses at threshold, leaves disclosure keys untouched, and cleans up mid-drag unmount', async () => {
    mockAuth.canViewReports = true
    localStorage.setItem('rootcoz_sidebar_filters:testuser:Dashboard', 'false')
    mockEndpoints({ dashboard: [DASH_SERVER], reports: [] })

    const { unmount } = renderSidebar('/')
    const desktop = screen.getByTestId('app-sidebar')
    await within(desktop).findByTestId('sidebar-filter-preset-11')
    const handle = screen.getByTestId('sidebar-resize-handle')

    // Drag from 200px to 260px: live width updates, localStorage written only at mouseup.
    fireEvent.mouseDown(handle, { clientX: 200 })
    expect(document.body.style.cursor).toBe('col-resize')
    expect(document.body.style.userSelect).toBe('none')

    fireEvent.mouseMove(document, { clientX: 260 })
    expect(desktop.style.width).toBe('260px')
    expect(localStorage.getItem('rootcoz_sidebar_width')).toBeNull()

    // Clamping at MAX_WIDTH (320px)
    fireEvent.mouseMove(document, { clientX: 500 })
    expect(desktop.style.width).toBe('320px')

    fireEvent.mouseUp(document)
    expect(localStorage.getItem('rootcoz_sidebar_width')).toBe('320')
    expect(document.body.style.cursor).toBe('')
    expect(document.body.style.userSelect).toBe('')

    // Drag below COLLAPSE_THRESHOLD (100px): collapses to 48px rail while remembering last expanded width (320).
    fireEvent.mouseDown(handle, { clientX: 320 })
    fireEvent.mouseMove(document, { clientX: 60 })
    expect(desktop.style.width).toBe('48px')
    fireEvent.mouseUp(document)
    expect(localStorage.getItem('rootcoz_sidebar_collapsed')).toBe('true')
    expect(localStorage.getItem('rootcoz_sidebar_width')).toBe('320')
    expect(localStorage.getItem('rootcoz_sidebar_filters:testuser:Dashboard')).toBe('false')

    // Repeat mouseup is a safe no-op.
    fireEvent.mouseUp(document)
    expect(document.body.style.cursor).toBe('')

    // Mid-drag unmount cleans up body styles and document listeners.
    fireEvent.mouseDown(handle, { clientX: 48 })
    fireEvent.mouseMove(document, { clientX: 210 })
    expect(document.body.style.cursor).toBe('col-resize')
    expect(document.body.style.userSelect).toBe('none')

    localStorage.removeItem('rootcoz_sidebar_width')
    unmount()
    expect(document.body.style.cursor).toBe('')
    expect(document.body.style.userSelect).toBe('')

    fireEvent.mouseMove(document, { clientX: 280 })
    fireEvent.mouseUp(document)
    expect(localStorage.getItem('rootcoz_sidebar_width')).toBeNull()
  })

  it('closes the mobile sidebar on same-path query preset selection', async () => {
    mockAuth.canViewReports = true
    const onClose = vi.fn()
    mockEndpoints({
      dashboard: [DASH_SERVER],
      reports: [REPORTS_SERVER],
    })

    render(
      <MemoryRouter initialEntries={['/?version=2.10']}>
        <Routes>
          <Route
            path="*"
            element={
              <>
                <Sidebar badges={zeroBadges} mobileOpen={true} onMobileClose={onClose} />
                <LocationProbe />
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    )

    const mobile = screen.getByTestId('mobile-sidebar')
    await within(mobile).findByText('mtv-2.11')

    await userEvent.click(within(mobile).getByTestId('sidebar-filter-preset-11'))
    expect(screen.getByTestId('sidebar-location').textContent).toBe('/?version=2.11')
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})
