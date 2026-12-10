import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, RouterProvider, createMemoryRouter, useLocation } from 'react-router-dom'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { UsersPage } from '@/pages/UsersPage'

const { get, put, post, del, ApiError } = vi.hoisted(() => {
  class ApiError extends Error {
    status: number
    body: unknown
    constructor(status: number, body: unknown) {
      super('api error')
      this.status = status
      this.body = body
    }
  }
  return { get: vi.fn(), put: vi.fn(), post: vi.fn(), del: vi.fn(), ApiError }
})

vi.mock('@/lib/api', () => ({
  api: { get, put, post, delete: del },
  ApiError,
  extractApiDetail: (err: unknown) => {
    if (err instanceof ApiError) {
      const body = err.body as { detail?: string } | null
      return body?.detail ?? null
    }
    return null
  },
}))
vi.mock('@/lib/auth', () => ({ useAuth: () => ({ username: 'root', refreshAuth: vi.fn() }) }))

// Radix Select pokes at pointer-capture and scrolling APIs jsdom does not have.
HTMLElement.prototype.hasPointerCapture = () => false
HTMLElement.prototype.setPointerCapture = () => {}
HTMLElement.prototype.releasePointerCapture = () => {}
HTMLElement.prototype.scrollIntoView = () => {}

const user = (username: string, extra: Record<string, unknown> = {}) => ({
  username,
  role: 'reviewer',
  status: 'active',
  can_use_server_providers: false,
  can_view_reports: false,
  created_at: '',
  last_seen: null,
  locked: false,
  locked_at: null,
  disabled: false,
  failed_login_count: 0,
  ...extra,
})

// Fake server for GET /api/admin/users: it honours limit/offset/q and counts the
// whole match, so the page's range is checked against real arithmetic. The
// lockout threshold is a Server Setting, asked for only when a row is locked.
const LOCKOUT_HINT_THRESHOLD = '5'
/** The page's debounce, so a search test can wait exactly past it. */
const SEARCH_DEBOUNCE_MS = 300

function mockServer(
  all: Array<{ username: string }>,
  // A promise lets a test hold the threshold open and settle it on demand.
  lockoutThreshold: string | null | Promise<string | null> = LOCKOUT_HINT_THRESHOLD,
) {
  get.mockImplementation(async (url: string) => {
    if (url === '/api/admin/settings') {
      const value = await lockoutThreshold
      return value === null ? [] : [{ key: 'login_lockout_threshold', value }]
    }
    const params = new URL(url, 'http://localhost').searchParams
    const limit = Number(params.get('limit'))
    const offset = Number(params.get('offset'))
    const q = (params.get('q') ?? '').toLowerCase()
    const matched = q ? all.filter((u) => u.username.toLowerCase().includes(q)) : all
    return { users: matched.slice(offset, offset + limit), total: matched.length, limit, offset }
  })
}

const mockUsers = (
  users: Array<{ username: string }>,
  lockoutThreshold?: string | null | Promise<string | null>,
) => mockServer(users, lockoutThreshold)

/** Every request the page made for rows, in order. */
const usersRequests = () =>
  get.mock.calls.map(([url]) => String(url)).filter((url) => url.startsWith('/api/admin/users?'))

/** 137 accounts named user-001…user-137, so a range has something to count. */
const manyUsers = (count: number) =>
  Array.from({ length: count }, (_, i) => user(`user-${String(i + 1).padStart(3, '0')}`))

function renderPage(entry = '/admin/users') {
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <UsersPage />
    </MemoryRouter>,
  )
}

function LocationProbe() {
  const location = useLocation()
  return <span data-testid="location">{`${location.pathname}${location.search}`}</span>
}

/** A router whose history stack the test can walk, like a real Back button. */
function renderRouted(initialEntries: string[], initialIndex = 0) {
  const router = createMemoryRouter(
    [
      {
        path: '/admin/users',
        element: (
          <>
            <UsersPage />
            <LocationProbe />
          </>
        ),
      },
    ],
    { initialEntries, initialIndex },
  )
  const view = render(<RouterProvider router={router} />)
  return { router, ...view }
}

beforeEach(() => {
  get.mockReset()
  put.mockReset()
  post.mockReset()
  del.mockReset()
  mockUsers([user('alice'), user('bob')])
})

describe('UsersPage search', () => {
  it('pre-fills the search from ?user= so the audit link lands on that account', async () => {
    renderPage('/admin/users?user=alice')

    expect(await screen.findByText('alice')).toBeInTheDocument()
    expect(screen.getByLabelText('Search users')).toHaveValue('alice')
    expect(screen.queryByText('bob')).not.toBeInTheDocument()
    // The name is a server-side filter, so the count describes the match only.
    expect(get).toHaveBeenCalledWith('/api/admin/users?limit=25&offset=0&q=alice')
  })

  it('lists every user when the page is opened without the param', async () => {
    renderPage()

    expect(await screen.findByText('alice')).toBeInTheDocument()
    expect(screen.getByText('bob')).toBeInTheDocument()
    expect(screen.getByLabelText('Search users')).toHaveValue('')
  })
})

describe('UsersPage pagination', () => {
  it('asks for the first window and reports the range from the server total', async () => {
    mockServer(manyUsers(137))
    renderPage()

    expect(await screen.findByText('user-001')).toBeInTheDocument()
    expect(get).toHaveBeenCalledWith('/api/admin/users?limit=25&offset=0')
    // Header row plus exactly one page of accounts.
    expect(screen.getAllByRole('row')).toHaveLength(26)
    expect(screen.getByRole('status')).toHaveTextContent('1–25 of 137')
  })

  it('moves to the next window and back, and stops at both ends', async () => {
    mockServer(manyUsers(137))
    const user1 = userEvent.setup()
    renderPage()

    expect(await screen.findByRole('button', { name: 'Previous' })).toBeDisabled()

    await user1.click(screen.getByRole('button', { name: 'Next' }))
    expect(await screen.findByText('user-026')).toBeInTheDocument()
    expect(get).toHaveBeenCalledWith('/api/admin/users?limit=25&offset=25')
    expect(screen.getByRole('status')).toHaveTextContent('26–50 of 137')

    await user1.click(screen.getByRole('button', { name: 'Previous' }))
    expect(await screen.findByText('user-001')).toBeInTheDocument()
    expect(get).toHaveBeenCalledWith('/api/admin/users?limit=25&offset=0')
    expect(screen.getByRole('status')).toHaveTextContent('1–25 of 137')
  })

  it('disables Next on the last window', async () => {
    mockServer(manyUsers(60))
    renderPage('/admin/users?limit=25&offset=50')

    expect(await screen.findByText('user-051')).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('51–60 of 60')
    expect(screen.getByRole('button', { name: 'Next' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Previous' })).toBeEnabled()
  })

  it('honours ?limit=50&offset=50 on mount', async () => {
    mockServer(manyUsers(137))
    renderPage('/admin/users?limit=50&offset=50')

    expect(await screen.findByText('user-051')).toBeInTheDocument()
    expect(get).toHaveBeenCalledWith('/api/admin/users?limit=50&offset=50')
    expect(screen.getByRole('status')).toHaveTextContent('51–100 of 137')
  })

  it('adopts a Back navigation instead of rewriting the search it left', async () => {
    mockUsers([user('alice'), user('bob')])
    // The browser stack: bob first, then the page was opened on alice.
    const { router } = renderRouted(['/admin/users?q=bob', '/admin/users?q=alice'], 1)

    expect(await screen.findByText('alice')).toBeInTheDocument()
    expect(get).toHaveBeenCalledWith('/api/admin/users?limit=25&offset=0&q=alice')

    await act(async () => {
      await router.navigate(-1)
    })

    // The input follows the URL and the request follows the input.
    await waitFor(() => expect(screen.getByLabelText('Search users')).toHaveValue('bob'))
    expect(await screen.findByText('bob')).toBeInTheDocument()
    expect(get).toHaveBeenCalledWith('/api/admin/users?limit=25&offset=0&q=bob')
    // ...and the debounce never writes the previous needle back over it.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, SEARCH_DEBOUNCE_MS + 50))
    })
    expect(screen.getByTestId('location')).toHaveTextContent('/admin/users?q=bob')
    expect(screen.getByLabelText('Search users')).toHaveValue('bob')
    expect(usersRequests().some((url) => url.endsWith('q=alice'))).toBe(true)
    expect(usersRequests().at(-1)).toContain('q=bob')
  })

  it('ignores a page that resolves after the admin already moved on', async () => {
    // Two requests in flight; the older one must not paint over the newer.
    const pending: Array<{ resolve: (value: unknown) => void }> = []
    get.mockImplementation(() =>
      new Promise((resolve) => {
        pending.push({ resolve })
      }),
    )
    vi.useFakeTimers()
    try {
      renderPage()
      await act(async () => { await vi.advanceTimersByTimeAsync(0) })
      expect(pending).toHaveLength(1)

      fireEvent.change(screen.getByLabelText('Search users'), { target: { value: 'alice' } })
      await act(async () => { await vi.advanceTimersByTimeAsync(SEARCH_DEBOUNCE_MS) })
      expect(pending).toHaveLength(2)

      const [stale, fresh] = pending
      await act(async () => {
        fresh.resolve({ users: [user('alice')], total: 1, limit: 25, offset: 0 })
        await vi.advanceTimersByTimeAsync(0)
      })
      expect(screen.getByText('alice')).toBeInTheDocument()

      await act(async () => {
        stale.resolve({ users: [user('bob')], total: 1, limit: 25, offset: 0 })
        await vi.advanceTimersByTimeAsync(0)
      })
      // The newest answer stands: no row for a search the admin already left.
      expect(screen.queryByText('bob')).not.toBeInTheDocument()
      expect(screen.getByText('alice')).toBeInTheDocument()
      expect(screen.getByRole('status')).toHaveTextContent('1–1 of 1')
    } finally {
      vi.useRealTimers()
    }
  })

  it('starts over at the first window when the page size changes', async () => {
    mockServer(manyUsers(137))
    const user1 = userEvent.setup()
    renderPage('/admin/users?limit=25&offset=25')

    await screen.findByText('user-026')
    await user1.click(screen.getByRole('combobox', { name: 'Rows per page' }))
    await user1.click(await screen.findByRole('option', { name: '50' }))

    expect(get).toHaveBeenCalledWith('/api/admin/users?limit=50&offset=0')
    expect(await screen.findByText('user-001')).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('1–50 of 137')
  })

  it('debounces the search into q and returns to the first window', async () => {
    mockServer(manyUsers(137))
    // Timers are the subject here: a keystroke must not reach the API until it stops.
    vi.useFakeTimers()
    try {
      renderPage('/admin/users?limit=50&offset=50')
      await act(async () => { await vi.advanceTimersByTimeAsync(0) })
      expect(screen.getByText('user-051')).toBeInTheDocument()

      fireEvent.change(screen.getByLabelText('Search users'), { target: { value: 'user-13' } })
      await act(async () => { await vi.advanceTimersByTimeAsync(299) })
      expect(usersRequests().filter((url) => url.includes('q='))).toHaveLength(0)

      await act(async () => { await vi.advanceTimersByTimeAsync(1) })
      expect(get).toHaveBeenCalledWith('/api/admin/users?limit=50&offset=0&q=user-13')
      expect(usersRequests().filter((url) => url.includes('q='))).toHaveLength(1)
      // The count now describes the match, not the unfiltered list.
      expect(screen.getByRole('status')).toHaveTextContent('1–8 of 8')
      expect(screen.getByText('user-137')).toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('UsersPage account state', () => {
  it('shows active, disabled and locked state in the row without opening anything', async () => {
    mockUsers([
      user('alice'),
      user('bob', { disabled: true }),
      user('carol', { locked: true, locked_at: '2025-01-01T00:00:00Z', failed_login_count: 3 }),
    ])
    renderPage()

    // Disabled reads as disabled two ways: the badge says so and the name is muted.
    const disabledRow = (await screen.findByText('alice')).closest('tr')!
    expect(within(disabledRow).getByText('active')).toBeInTheDocument()

    const aliceRow = screen.getByText('bob').closest('tr')!
    expect(within(aliceRow).getByText('disabled')).toBeInTheDocument()

    // The denominator is the live login_lockout_threshold setting.
    const lockedRow = screen.getByText('carol').closest('tr')!
    expect(await within(lockedRow).findByText('locked (3/5)')).toBeInTheDocument()
    expect(get).toHaveBeenCalledWith('/api/admin/settings')
  })

  it('does not read the lockout setting when no row is locked', async () => {
    renderPage()
    await screen.findByText('alice')

    expect(get).not.toHaveBeenCalledWith('/api/admin/settings')
  })

  it('shows a disabled account as disabled whatever its registration status says', async () => {
    mockUsers([
      user('dana', { status: 'pending', disabled: true }),
      user('evan', { status: 'rejected', disabled: true }),
    ])
    renderPage()

    const dana = (await screen.findByText('dana')).closest('tr')!
    expect(within(dana).getByText('disabled')).toBeInTheDocument()
    expect(within(dana).queryByText('pending')).not.toBeInTheDocument()

    const evan = screen.getByText('evan').closest('tr')!
    expect(within(evan).getByText('disabled')).toBeInTheDocument()
    expect(within(evan).queryByText('rejected')).not.toBeInTheDocument()
  })

  it('still shows a locked account as locked over a stale registration status', async () => {
    mockUsers([user('carol', { status: 'active', locked: true, failed_login_count: 3 })])
    renderPage()

    const carol = (await screen.findByText('carol')).closest('tr')!
    expect(await within(carol).findByText('locked (3/5)')).toBeInTheDocument()
  })

  it('disables only after confirmation, then refetches instead of patching the row', async () => {
    put.mockResolvedValue({})
    const user1 = userEvent.setup()
    renderPage()

    await user1.click(await screen.findByRole('button', { name: 'Disable alice' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/cannot log in until you enable/i)).toBeInTheDocument()
    expect(put).not.toHaveBeenCalled()

    // The server is the truth: the row flips only because the refetch says so.
    mockUsers([user('alice', { disabled: true }), user('bob')])
    await user1.click(within(dialog).getByRole('button', { name: 'Disable' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/users/alice/disabled', { disabled: true }),
    )
    expect(await screen.findByRole('button', { name: 'Enable alice' })).toBeInTheDocument()
    expect(screen.getByText('disabled')).toBeInTheDocument()
  })

  it('enables immediately, without asking for confirmation', async () => {
    mockUsers([user('alice', { disabled: true })])
    put.mockResolvedValue({})
    const user1 = userEvent.setup()
    renderPage()

    await user1.click(await screen.findByRole('button', { name: 'Enable alice' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/users/alice/disabled', { disabled: false }),
    )
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('offers Unlock only on a locked row and calls the unlock endpoint', async () => {
    mockUsers([user('alice'), user('carol', { locked: true, failed_login_count: 3 })])
    post.mockResolvedValue({})
    const user1 = userEvent.setup()
    renderPage()

    expect(await screen.findByRole('button', { name: 'Unlock carol' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Unlock alice' })).not.toBeInTheDocument()

    await user1.click(screen.getByRole('button', { name: 'Unlock carol' }))

    await waitFor(() => expect(post).toHaveBeenCalledWith('/api/admin/users/carol/unlock'))
    // Unlock is not destructive-leaning: no confirmation step.
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('surfaces a failed unlock inline and keeps the row', async () => {
    mockUsers([user('carol', { locked: true, failed_login_count: 3 })])
    post.mockRejectedValue(new ApiError(409, { detail: 'Account is not locked' }))
    const user1 = userEvent.setup()
    renderPage()

    await user1.click(await screen.findByRole('button', { name: 'Unlock carol' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Account is not locked')
    expect(screen.getByText('carol')).toBeInTheDocument()
    expect(screen.getByText('locked (3/5)')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Unlock carol' })).toBeInTheDocument()
  })

  // The actions read the same answer as the badge, so a disabled or locked
  // account can be brought back whatever its registration status says.
  it.each([
    {
      desc: 'offers Enable on a disabled pending account, and not Approve',
      row: () => user('dana', { status: 'pending', disabled: true }),
      expect: (row: HTMLTableRowElement) => {
        expect(within(row).getByRole('button', { name: 'Enable dana' })).toBeInTheDocument()
        expect(within(row).queryByRole('button', { name: /Approve|Reject/ })).not.toBeInTheDocument()
      },
    },
    {
      desc: 'offers Unlock on a locked pending account',
      row: () => user('frank', { status: 'pending', locked: true, failed_login_count: 2 }),
      expect: (row: HTMLTableRowElement) => {
        expect(within(row).getByRole('button', { name: 'Unlock frank' })).toBeInTheDocument()
        // A lock is not a disable: no Enable/Disable control is offered beside it.
        expect(within(row).queryByRole('button', { name: /Enable|Disable/ })).not.toBeInTheDocument()
      },
    },
    {
      desc: 'keeps Approve and Reject on a pending account that is neither disabled nor locked',
      row: () => user('dana', { status: 'pending' }),
      expect: (row: HTMLTableRowElement) => {
        expect(within(row).getByRole('button', { name: 'Approve dana' })).toBeInTheDocument()
        expect(within(row).getByRole('button', { name: 'Reject dana' })).toBeInTheDocument()
        expect(within(row).queryByRole('button', { name: 'Unlock dana' })).not.toBeInTheDocument()
      },
    },
    {
      desc: 'keeps Enable on a disabled active account',
      row: () => user('bob', { disabled: true }),
      expect: (row: HTMLTableRowElement) => {
        expect(within(row).getByRole('button', { name: 'Enable bob' })).toBeInTheDocument()
        expect(within(row).queryByRole('button', { name: 'Disable bob' })).not.toBeInTheDocument()
      },
    },
  ])('$desc', async ({ row, expect: assert }) => {
    mockUsers([row()])
    renderPage()

    const tr = (await screen.findByText(row().username)).closest('tr')!
    assert(tr)
  })
})

describe('UsersPage locked badge', () => {
  const locked = (extra: Record<string, unknown> = {}) =>
    user('carol', { locked: true, locked_at: '2025-01-01T00:00:00Z', ...extra })

  it.each([
    { desc: 'divides by the threshold when there is one', threshold: LOCKOUT_HINT_THRESHOLD, expected: 'locked (5/5)' },
    { desc: 'stays a bare locked when the threshold is not readable', threshold: null, expected: 'locked' },
  ])('$desc', async ({ threshold, expected }) => {
    mockUsers([locked({ failed_login_count: 5 })], threshold)
    renderPage()

    const row = (await screen.findByText('carol')).closest('tr')!
    await waitFor(() => expect(get).toHaveBeenCalledWith('/api/admin/settings'))
    if (threshold !== null) {
      expect(await within(row).findByText(expected)).toBeInTheDocument()
    } else {
      expect(within(row).getByText('locked')).toBeInTheDocument()
      expect(within(row).queryByText(/locked \(/)).not.toBeInTheDocument()
    }
  })

  it('stays a bare locked when the lockout is turned off, never locked (5/0)', async () => {
    mockUsers([locked({ failed_login_count: 5 })], '0')
    renderPage()

    const row = (await screen.findByText('carol')).closest('tr')!
    expect(get).toHaveBeenCalledWith('/api/admin/settings')
    expect(within(row).getByText('locked')).toBeInTheDocument()
    expect(row).not.toHaveTextContent('/0')
  })
})

describe('UsersPage Sign-in column', () => {
  const identity = (provider: string, display_name: string | null = null, email: string | null = null) =>
    ({ provider, display_name, email, created_at: '2025-01-01T00:00:00Z' })

  it.each([
    { desc: 'API key only for a user with has_api_key: true and no SSO identities', extra: { has_api_key: true, identities: [] }, expected: 'API key only' },
    { desc: 'an older server omitting identity fields', extra: {}, expected: 'API key only' },
    { desc: 'None for a keyless account with no SSO identities', extra: { has_api_key: false, identities: [] }, expected: 'None' },
    { desc: 'a keyless SSO-only user has the SSO badge and no unlink button', extra: {
      has_api_key: false,
      identities: [identity('redhat', 'Red Hat SSO', 'devuser@example.com')],
      identities_unlinkable: false,
    }, expected: 'Red Hat SSO' },
    { desc: 'a server-supplied display_name for an unknown provider', extra: {
      identities: [identity('my-keycloak-instance', 'Keycloak')],
      identities_unlinkable: false,
    }, expected: 'Keycloak' },
    { desc: 'the provider id when display_name is absent', extra: {
      identities: [identity('saml-corp')],
      identities_unlinkable: false,
    }, expected: 'saml-corp' },
  ])('$desc', async ({ extra, expected }) => {
    mockUsers([user('alice', extra)])
    renderPage()

    const row = (await screen.findByText('alice')).closest('tr')!
    expect(within(row).getByText(expected)).toBeInTheDocument()
    expect(within(row).queryByText('Local')).not.toBeInTheDocument()
  })

  it('serves a keyless SSO-only user no unlink button', async () => {
    mockUsers([
      user('devuser', {
        has_api_key: false,
        identities: [identity('redhat', 'Red Hat SSO', 'devuser@example.com')],
        identities_unlinkable: false,
      }),
    ])
    renderPage()

    const row = (await screen.findByText('devuser')).closest('tr')!
    expect(within(row).queryByRole('button', { name: /Unlink/ })).not.toBeInTheDocument()
  })

  it('unlinks the only SSO from a user with an API key, leaving API key only', async () => {
    mockUsers([
      user('devuser', {
        has_api_key: true,
        identities: [identity('redhat', 'Red Hat SSO', 'dev@rh.com')],
        identities_unlinkable: true,
      }),
    ])
    del.mockResolvedValue({ ok: true })
    const user1 = userEvent.setup()
    renderPage()

    const row = (await screen.findByText('devuser')).closest('tr')!
    expect(within(row).queryByLabelText(/Show \d+ more/)).not.toBeInTheDocument()
    await user1.click(within(row).getByRole('button', { name: 'Unlink Red Hat SSO from devuser' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/Remove Red Hat SSO sign-in from "devuser"/)).toBeInTheDocument()
    await user1.click(within(dialog).getByRole('button', { name: 'Unlink' }))

    await waitFor(() => expect(within(row).queryByText('Red Hat SSO')).not.toBeInTheDocument())
    expect(within(row).getByText('API key only')).toBeInTheDocument()
    expect(within(row).queryByText('Local')).not.toBeInTheDocument()
  })

  it('collapses extra SSOs behind a +N pill that expands, collapses, and lists every provider', async () => {
    mockUsers([
      user('duo', {
        has_api_key: true,
        identities: [identity('github', 'GitHub', 'duo@gh.com'), identity('redhat', 'Red Hat SSO', 'duo@rh.com')],
        identities_unlinkable: true,
      }),
    ])
    const user1 = userEvent.setup()
    renderPage()

    const row = (await screen.findByText('duo')).closest('tr')!
    expect(within(row).getByText('GitHub')).toBeInTheDocument()
    expect(within(row).queryByText('Red Hat SSO')).not.toBeInTheDocument()

    const pill = within(row).getByLabelText('Show 1 more SSO provider for duo')
    expect(pill).toHaveTextContent('+1')
    expect(pill).toHaveAttribute('aria-expanded', 'false')

    await user1.click(pill)
    expect(within(row).getByText('Red Hat SSO')).toBeInTheDocument()
    expect(within(row).getByLabelText('Unlink Red Hat SSO from duo')).toBeInTheDocument()

    await user1.click(screen.getByLabelText('Show fewer SSO providers for duo'))
    expect(within(row).queryByText('Red Hat SSO')).not.toBeInTheDocument()
    expect(within(row).getByLabelText('Show 1 more SSO provider for duo')).toBeInTheDocument()
  })

  it('keeps remaining SSOs unlinkable after unlinking one of two on an API-key user', async () => {
    mockUsers([
      user('multi', {
        has_api_key: true,
        identities: [identity('redhat', 'Red Hat SSO', 'multi@rh.com'), identity('github', 'GitHub', 'multi@gh.com')],
        identities_unlinkable: true,
      }),
    ])
    del.mockResolvedValue({ ok: true })
    const user1 = userEvent.setup()
    renderPage()

    const row = (await screen.findByText('multi')).closest('tr')!
    await user1.click(within(row).getByLabelText('Show 1 more SSO provider for multi'))
    await user1.click(within(row).getByRole('button', { name: 'Unlink Red Hat SSO from multi' }))
    const dialog = await screen.findByRole('dialog')
    await user1.click(within(dialog).getByRole('button', { name: 'Unlink' }))
    await waitFor(() => expect(del).toHaveBeenCalledWith('/api/admin/users/multi/identities/redhat'))

    // Remaining GitHub badge still has unlink button (has_api_key: true).
    await waitFor(() => expect(within(row).queryByText('Red Hat SSO')).not.toBeInTheDocument())
    expect(within(row).getByText('GitHub')).toBeInTheDocument()
    expect(within(row).getByRole('button', { name: 'Unlink GitHub from multi' })).toBeInTheDocument()
  })

  it('removes the unlink button from the last SSO of a keyless user', async () => {
    mockUsers([
      user('keyless', {
        has_api_key: false,
        identities: [identity('redhat', 'Red Hat SSO'), identity('github', 'GitHub')],
        identities_unlinkable: true,
      }),
    ])
    del.mockResolvedValue({ ok: true })
    const user1 = userEvent.setup()
    renderPage()

    const row = (await screen.findByText('keyless')).closest('tr')!
    await user1.click(within(row).getByLabelText('Show 1 more SSO provider for keyless'))
    await user1.click(within(row).getByRole('button', { name: 'Unlink Red Hat SSO from keyless' }))
    const dialog = await screen.findByRole('dialog')
    await user1.click(within(dialog).getByRole('button', { name: 'Unlink' }))
    await waitFor(() => expect(del).toHaveBeenCalledWith('/api/admin/users/keyless/identities/redhat'))

    // Remaining sole provider: no unlink button (keyless, 1 identity left).
    await waitFor(() => expect(within(row).queryByText('Red Hat SSO')).not.toBeInTheDocument())
    expect(within(row).getByText('GitHub')).toBeInTheDocument()
    expect(within(row).queryByRole('button', { name: /Unlink/ })).not.toBeInTheDocument()
  })

  it('surfaces unlink error (409) in the alert without dropping the badge', async () => {
    mockUsers([
      user('clash', {
        identities: [identity('redhat', 'Red Hat SSO'), identity('github', 'GitHub')],
        identities_unlinkable: true,
      }),
    ])
    del.mockRejectedValue(new ApiError(409, { detail: 'Cannot unlink the last sign-in method' }))
    const user1 = userEvent.setup()
    renderPage()

    const row = (await screen.findByText('clash')).closest('tr')!
    await user1.click(within(row).getByRole('button', { name: 'Unlink Red Hat SSO from clash' }))
    const dialog = await screen.findByRole('dialog')
    await user1.click(within(dialog).getByRole('button', { name: 'Unlink' }))

    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent('Cannot unlink the last sign-in method'),
    )
    expect(within(row).getByText('Red Hat SSO')).toBeInTheDocument()
    expect(within(row).getByLabelText('Show 1 more SSO provider for clash')).toBeInTheDocument()
  })
})

// Folded from UsersGrant.test.tsx: cameel server grants on the shared setup.
const GRANT_USERS = [
  user('alice', { can_use_server_providers: false, can_view_reports: false, created_at: '', last_seen: null }),
  user('bob', { status: 'pending', can_use_server_providers: false, can_view_reports: false }),
  user('legacy', { role: 'viewer', status: 'pending', can_use_server_providers: true }),
  user('admin2', { role: 'admin' }),
]

describe('UsersPage server provider grants', () => {
  it('sends explicit grants on create and approval, then revokes via row switch', async () => {
    mockUsers(GRANT_USERS)
    post.mockResolvedValue({ username: 'new', api_key: '' })
    put.mockResolvedValue({})
    const user1 = userEvent.setup()
    renderPage()
    await user1.click(await screen.findByRole('button', { name: 'Add User' }))
    await user1.type(screen.getByPlaceholderText('e.g. john.doe'), 'new')
    expect(screen.getByRole('switch', { name: 'Allow server providers' })).toHaveAttribute('aria-checked', 'false')
    await user1.click(screen.getByRole('switch', { name: 'Allow server providers' }))
    await user1.click(screen.getByRole('button', { name: 'Create' }))
    await waitFor(() => expect(post).toHaveBeenCalledWith('/api/admin/users/create', expect.objectContaining({ can_use_server_providers: true })))
    await user1.click(screen.getByRole('button', { name: 'Done' }))
    await user1.click(screen.getByRole('button', { name: 'Approve bob' }))
    expect(post).not.toHaveBeenCalledWith('/api/admin/users/bob/approve', expect.anything())
    await user1.click(screen.getByRole('switch', { name: 'Allow server providers on approval' }))
    await user1.click(screen.getByRole('button', { name: 'Approve user' }))
    await waitFor(() => expect(post).toHaveBeenCalledWith('/api/admin/users/bob/approve', { can_use_server_providers: true }))
    await user1.click(screen.getByRole('switch', { name: 'Allow server providers for alice' }))
    await waitFor(() => expect(put).toHaveBeenCalledWith('/api/admin/users/alice/can-use-server-providers', { can_use_server_providers: true }))
    await user1.click(screen.getByRole('switch', { name: 'Allow server providers for alice' }))
    await waitFor(() => expect(put).toHaveBeenCalledWith('/api/admin/users/alice/can-use-server-providers', { can_use_server_providers: false }))
  })

  it('shows migrated grants, but admins always have access even when the stored flag is false', async () => {
    mockUsers(GRANT_USERS)
    post.mockResolvedValue({})
    const user1 = userEvent.setup()
    renderPage()
    const adminRow = (await screen.findByText('admin2')).closest('tr')!
    expect(within(adminRow).getAllByText('Always')).toHaveLength(2)
    expect(within(adminRow).queryByRole('switch', { name: 'Allow server providers for admin2' })).not.toBeInTheDocument()
    expect(screen.getByRole('switch', { name: 'Allow server providers for alice' })).toHaveAttribute('aria-checked', 'false')
    expect(screen.getByRole('switch', { name: 'Allow server providers for legacy' })).toBeDisabled()
    expect(screen.getByRole('switch', { name: 'Allow server providers for legacy' })).toHaveAttribute('aria-checked', 'true')
    await user1.click(screen.getByRole('button', { name: 'Approve legacy' }))
    expect(screen.getByRole('switch', { name: 'Allow server providers on approval' })).toHaveAttribute('aria-checked', 'true')
    await user1.click(screen.getByRole('button', { name: 'Approve user' }))
    await waitFor(() => expect(post).toHaveBeenCalledWith('/api/admin/users/legacy/approve', { can_use_server_providers: true }))
    expect(put).not.toHaveBeenCalledWith('/api/admin/users/admin2/can-use-server-providers', expect.anything())
  })

  it('does not persist an implicit grant when a new admin is demoted', async () => {
    // A live roster: the created admin appears once `create` answers, and
    // the role change rewrites it so the refetch renders the demoted row.
    const roster = [...GRANT_USERS]
    let bossUser: ReturnType<typeof user> | undefined
    mockUsers(roster)
    post.mockImplementation(async (_path: string, payload: Record<string, unknown>) => {
      bossUser = user(String(payload.username), {
        role: String(payload.role),
        can_use_server_providers: Boolean(payload.can_use_server_providers),
        status: 'active',
      })
      roster.push(bossUser)
      return { username: bossUser.username, api_key: 'secret' } // pragma: allowlist secret
    })
    put.mockImplementation(async (_path: string, payload: { role: string }) => {
      if (bossUser) Object.assign(bossUser, { role: payload.role })
      return { username: bossUser?.username, role: payload.role }
    })
    const user1 = userEvent.setup()
    renderPage()
    await user1.click(await screen.findByRole('button', { name: 'Add User' }))
    await user1.type(screen.getByPlaceholderText('e.g. john.doe'), 'boss')
    await user1.click(screen.getByRole('switch', { name: 'Allow server providers' }))
    await user1.click(within(screen.getByRole('dialog')).getByRole('combobox'))
    await user1.click(screen.getByRole('option', { name: 'Admin' }))
    expect(screen.queryByRole('switch', { name: 'Allow server providers' })).not.toBeInTheDocument()
    await user1.click(screen.getByRole('button', { name: 'Create' }))
    await waitFor(() => expect(post).toHaveBeenCalledWith('/api/admin/users/create', expect.objectContaining({ role: 'admin', can_use_server_providers: false })))
    await user1.click(screen.getByRole('button', { name: 'Done' }))
    const bossRow = (await screen.findByText('boss')).closest('tr')!
    expect(within(bossRow).getAllByText('Always')).toHaveLength(2)
    await user1.click(within(bossRow).getByRole('combobox'))
    await user1.click(screen.getByRole('option', { name: 'reviewer' }))
    await user1.click(screen.getByRole('button', { name: 'Change Role' }))
    await user1.click(screen.getByRole('button', { name: 'Done' }))
    await waitFor(() => expect(within(bossRow).getByRole('switch', { name: 'Allow server providers for boss' })).toHaveAttribute('aria-checked', 'false'))
    await user1.click(screen.getByRole('button', { name: 'Add User' }))
    await user1.click(within(screen.getByRole('dialog')).getByRole('combobox'))
    await user1.click(screen.getByRole('option', { name: 'Admin' }))
    await user1.click(within(screen.getByRole('dialog')).getByRole('combobox'))
    await user1.click(screen.getByRole('option', { name: 'Reviewer' }))
    expect(screen.getByRole('switch', { name: 'Allow server providers' })).toHaveAttribute('aria-checked', 'false')
  })
})

// Folded from UsersRotateKey.test.tsx: admin API key rotation on the shared setup.
describe('UsersPage admin API key rotation', () => {
  const users = [
    user('alice'),
    user('mallory', { status: 'rejected' }),
    user('admin2', { role: 'admin' }),
  ]

  it('confirms first, then shows the new key once with a copy button', async () => {
    mockUsers(users)
    post.mockResolvedValue({ username: 'alice', new_api_key: 'rk_new_secret' }) // pragma: allowlist secret
    const user1 = userEvent.setup()
    renderPage()

    await user1.click(await screen.findByRole('button', { name: 'Rotate key for alice' }))

    // Confirmation step — nothing is sent until the admin confirms.
    const confirmDialog = await screen.findByRole('dialog')
    expect(post).not.toHaveBeenCalled()

    await user1.click(within(confirmDialog).getByRole('button', { name: 'Rotate Key' }))

    await waitFor(() => expect(post).toHaveBeenCalledWith('/api/admin/users/alice/rotate-key'))
    // The key is shown exactly once, with a copy button and a save-now warning.
    const resultDialog = await screen.findByRole('dialog')
    expect(within(resultDialog).getByText('rk_new_secret')).toBeInTheDocument()
    expect(within(resultDialog).getByRole('button', { name: 'Copy to clipboard' })).toBeInTheDocument()

    // Closing discards the key for good.
    await user1.click(within(resultDialog).getByRole('button', { name: 'Done' }))
    expect(screen.queryByText('rk_new_secret')).not.toBeInTheDocument()
  })

  it('offers no rotate action for a rejected user', async () => {
    mockUsers(users)
    renderPage()

    expect(await screen.findByText('mallory')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Rotate key for mallory' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Rotate key for alice' })).toBeInTheDocument()
    expect(post).not.toHaveBeenCalled()
  })

  it('keeps the confirmation open and shows the error when rotation fails', async () => {
    mockUsers(users)
    post.mockRejectedValue(new ApiError(404, { detail: 'User not found' }))
    const user1 = userEvent.setup()
    renderPage()

    await user1.click(await screen.findByRole('button', { name: 'Rotate key for alice' }))
    const confirmDialog = await screen.findByRole('dialog')
    await user1.click(within(confirmDialog).getByRole('button', { name: 'Rotate Key' }))

    await waitFor(() =>
      expect(within(screen.getByRole('dialog')).getByRole('alert')).toHaveTextContent('User not found'),
    )
    expect(screen.queryByText(/New API Key/)).not.toBeInTheDocument()
  })
})
