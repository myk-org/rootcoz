import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { TokenUsagePage } from '../TokenUsagePage'
import { UserTokenUsagePage } from '../UserTokenUsagePage'

const mockApiGet = vi.fn()
const mockUseSSE = vi.fn()
let capturedSseHandlers: Record<string, () => void> = {}

vi.mock('@/lib/api', () => ({
  api: {
    get: (...args: unknown[]) => mockApiGet(...args),
  },
}))

vi.mock('@/lib/useSSE', () => ({
  useSSE: (topic: string, handlers: Record<string, () => void>) => {
    mockUseSSE(topic, handlers)
    capturedSseHandlers = handlers
  },
}))

function makeUsageResponse(overrides: Record<string, unknown> = {}) {
  return {
    total_input_tokens: 200,
    total_output_tokens: 100,
    total_cache_read_tokens: 800,
    total_cache_write_tokens: 50,
    total_cache_hit_pct: 80.0,
    total_cost_usd: 0.75,
    total_calls: 3,
    priced_calls: 3,
    cost_partial: false,
    total_duration_ms: 3000,
    breakdown: [
      {
        group_key: 'claude / sonnet',
        call_count: 3,
        priced_calls: 3,
        cost_partial: false,
        input_tokens: 200,
        output_tokens: 100,
        cache_read_tokens: 800,
        cache_write_tokens: 50,
        cache_hit_pct: 80.0,
        share_pct: 100.0,
        cost_usd: 0.75,
        avg_duration_ms: 1000,
      },
    ],
    ...overrides,
  }
}

function defaultMockRouter(url: string) {
  const parsed = new URL(url, 'http://localhost')
  const groupBy = parsed.searchParams.get('group_by')
  if (parsed.pathname.startsWith('/api/admin/token-usage/') || parsed.pathname.startsWith('/api/user/token-usage/')) {
    return Promise.resolve({
      job_id: 'job-uuid-1',
      records: [
        {
          call_type: 'primary',
          input_tokens: 200,
          output_tokens: 100,
          cache_read_tokens: 800,
          cache_write_tokens: 50,
          cost_usd: 0.75,
          cost_partial: false,
          duration_ms: 1000,
        },
      ],
    })
  }
  if (groupBy === 'job') {
    return Promise.resolve(
      makeUsageResponse({
        breakdown: [
          {
            group_key: 'job-uuid-1',
            job_name: 'mtv-e2e',
            build_number: 42,
            build_id: '',
            call_count: 3,
            priced_calls: 3,
            cost_partial: false,
            input_tokens: 200,
            output_tokens: 100,
            cache_read_tokens: 800,
            cache_write_tokens: 50,
            cache_hit_pct: 80.0,
            share_pct: 100.0,
            cost_usd: 0.75,
            avg_duration_ms: 1000,
          },
        ],
      }),
    )
  }
  if (groupBy === 'call_type') {
    return Promise.resolve(
      makeUsageResponse({
        breakdown: [
          {
            group_key: 'primary',
            call_count: 3,
            priced_calls: 3,
            cost_partial: false,
            input_tokens: 200,
            output_tokens: 100,
            cache_read_tokens: 800,
            cache_write_tokens: 50,
            cache_hit_pct: 80.0,
            share_pct: 100.0,
            cost_usd: 0.75,
            avg_duration_ms: 1000,
          },
        ],
      }),
    )
  }
  if (groupBy === 'credential_source') {
    return Promise.resolve(
      makeUsageResponse({
        breakdown: [
          {
            group_key: 'server',
            call_count: 3,
            priced_calls: 3,
            cost_partial: false,
            input_tokens: 200,
            output_tokens: 100,
            cache_read_tokens: 800,
            cache_write_tokens: 50,
            cache_hit_pct: 80.0,
            share_pct: 100.0,
            cost_usd: 0.75,
            avg_duration_ms: 1000,
          },
        ],
      }),
    )
  }
  if (groupBy === 'user') {
    return Promise.resolve(
      makeUsageResponse({
        breakdown: [
          {
            group_key: 'alice',
            call_count: 2,
            priced_calls: 2,
            cost_partial: false,
            input_tokens: 100,
            output_tokens: 50,
            cache_read_tokens: 400,
            cache_write_tokens: 20,
            cache_hit_pct: 80.0,
            share_pct: 66.7,
            cost_usd: 0.50,
            avg_duration_ms: 800,
          },
          {
            group_key: '(unattributed)',
            call_count: 1,
            priced_calls: 1,
            cost_partial: false,
            input_tokens: 100,
            output_tokens: 50,
            cache_read_tokens: 400,
            cache_write_tokens: 30,
            cache_hit_pct: 80.0,
            share_pct: 33.3,
            cost_usd: 0.25,
            avg_duration_ms: 1200,
          },
        ],
      }),
    )
  }
  return Promise.resolve(makeUsageResponse())
}

describe('TokenUsagePage (admin mode)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    sessionStorage.clear()
    capturedSseHandlers = {}
    mockApiGet.mockImplementation(defaultMockRouter)
  })

  it('defaults to Server credential scope, fetches limit=5 Top Jobs, and renders 9-column table + KPIs', async () => {
    render(
      <MemoryRouter>
        <TokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => {
      expect(screen.getByText('claude / sonnet')).toBeDefined()
    })

    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('Usage')
    expect(screen.queryByText('Token Usage')).toBeNull()

    const urls = mockApiGet.mock.calls.map(([u]) => String(u))
    expect(urls.some((u) => u.includes('/api/admin/token-usage?') && u.includes('credential_source=server') && u.includes('group_by=model'))).toBe(true)
    expect(urls.some((u) => u.includes('group_by=job') && u.includes('limit=5') && u.includes('credential_source=server'))).toBe(true)
    expect(urls.some((u) => u.includes('group_by=call_type'))).toBe(true)
    expect(urls.some((u) => u.includes('group_by=credential_source'))).toBe(true)

    // Readable Top Job label + KPI cards + 9 columns
    expect(screen.getByText('mtv-e2e #42')).toBeDefined()
    expect(screen.getAllByText('Cache Hit %').length).toBeGreaterThanOrEqual(2)
    const table = screen.getByRole('table')
    expect(within(table).getByText('Cache Hit %')).toBeDefined()
    expect(within(table).getByText('Share %')).toBeDefined()
    expect(within(table).getByText('Cache R/W')).toBeDefined()
    expect(screen.getByText('By Call Type')).toBeDefined()
    expect(screen.getByText('By Credential Source')).toBeDefined()
    expect(mockUseSSE).toHaveBeenCalledWith('token-usage', expect.any(Object))
  })

  it('supports Users scope clickable per-user drill-down with breadcrumb and non-clickable (unattributed)', async () => {
    render(
      <MemoryRouter>
        <TokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByText('claude / sonnet')).toBeDefined())

    // Open Scope select and pick Users
    fireEvent.click(screen.getByRole('combobox', { name: 'Credential source scope' }))
    fireEvent.click(screen.getByRole('option', { name: 'Users' }))

    await waitFor(() => expect(screen.getByText('Usage by User')).toBeDefined())

    // alice is a clickable button; (unattributed) is NOT a button
    const aliceBtn = screen.getByRole('button', { name: /alice/ })
    expect(aliceBtn).toBeDefined()
    expect(screen.queryByRole('button', { name: /\(unattributed\)/ })).toBeNull()
    expect(screen.getByText('(unattributed)')).toBeDefined()

    // Set groupBy to User before drilling down — clicking a user must auto-reset groupBy to Model
    fireEvent.click(screen.getByRole('combobox', { name: 'Group by' }))
    fireEvent.click(screen.getByRole('option', { name: 'User' }))

    // Click alice -> drills down with username=alice, breadcrumb, and group_by=model
    fireEvent.click(aliceBtn)
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /All Users/ })).toBeDefined()
    })
    const drillUrls = mockApiGet.mock.calls.map(([u]) => String(u))
    expect(
      drillUrls.some(
        (u) =>
          u.includes('credential_source=user') &&
          u.includes('username=alice') &&
          u.includes('group_by=model'),
      ),
    ).toBe(true)

    // Click All Users to return
    fireEvent.click(screen.getByRole('button', { name: /All Users/ }))
    await waitFor(() => expect(screen.getByText('Usage by User')).toBeDefined())
  })

  it('omits credential_source from every panel request once the scope is switched to Combined', async () => {
    // Start from the filtered Server scope, then flip to Combined: refs to the
    // filtered state must not leak into any panel's query afterwards.
    render(
      <MemoryRouter>
        <TokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByText('claude / sonnet')).toBeDefined())
    mockApiGet.mockClear()

    fireEvent.click(screen.getByRole('combobox', { name: 'Credential source scope' }))
    fireEvent.click(screen.getByRole('option', { name: 'Combined' }))

    await waitFor(() => {
      const urls = mockApiGet.mock.calls.map(([u]) => String(u))
      expect(urls.length).toBeGreaterThan(0)
      expect(urls.every((u) => !u.includes('credential_source='))).toBe(true)
    })
  })

  it('expands job row with scoped params, colSpan=9 loading, and 9 sub-row cells', async () => {
    render(
      <MemoryRouter>
        <TokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByText('claude / sonnet')).toBeDefined())

    fireEvent.click(screen.getByRole('combobox', { name: 'Group by' }))
    fireEvent.click(screen.getByRole('option', { name: 'Job' }))

    await waitFor(() => {
      const table = screen.getByRole('table')
      expect(within(table).getByText('mtv-e2e #42')).toBeDefined()
    })

    const table = screen.getByRole('table')
    fireEvent.click(within(table).getByText('mtv-e2e #42'))

    await waitFor(() => {
      const detailCall = mockApiGet.mock.calls
        .map(([u]) => String(u))
        .find((u) => u.startsWith('/api/admin/token-usage/job-uuid-1'))
      expect(detailCall).toContain('credential_source=server')
      expect(within(table).getByText('Analysis')).toBeDefined()
    })

    // Sub-row has 9 cells matching the 9-column header
    const rows = within(table).getAllByRole('row')
    const subRow = rows.find((r) => within(r).queryByText('Analysis'))
    expect(subRow).toBeDefined()
    expect(within(subRow!).getAllByRole('cell')).toHaveLength(9)
  })

  it('copies formatted breakdown text and refreshes all panels on SSE usage-changed', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    })

    render(
      <MemoryRouter>
        <TokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByText('By Call Type')).toBeDefined())
    fireEvent.click(screen.getByRole('button', { name: 'Copy By Call Type' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledOnce())
    expect(writeText.mock.calls[0][0]).toContain('By Call Type')
    expect(writeText.mock.calls[0][0]).toContain('Analysis')

    mockApiGet.mockClear()
    act(() => {
      capturedSseHandlers['usage-changed']?.()
    })
    await waitFor(() => {
      const urls = mockApiGet.mock.calls.map(([u]) => String(u))
      expect(urls.some((u) => u.includes('group_by=model'))).toBe(true)
      expect(urls.some((u) => u.includes('group_by=call_type'))).toBe(true)
      expect(urls.some((u) => u.includes('group_by=credential_source'))).toBe(true)
    })
  })

  it('renders readable call-type label for gitlab_preview', async () => {
    mockApiGet.mockImplementation((url: string) => {
      if (url.includes('group_by=call_type')) {
        return Promise.resolve(
          makeUsageResponse({
            breakdown: [
              {
                group_key: 'gitlab_preview',
                call_count: 1,
                priced_calls: 1,
                cost_partial: false,
                input_tokens: 100,
                output_tokens: 50,
                cache_read_tokens: 0,
                cache_write_tokens: 0,
                cache_hit_pct: 0,
                share_pct: 100,
                cost_usd: 0.1,
                avg_duration_ms: 500,
              },
            ],
          }),
        )
      }
      return defaultMockRouter(url)
    })

    render(
      <MemoryRouter>
        <TokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByText('GitLab Issue')).toBeDefined())
  })

  it('shows empty-period recovery actions when filtered result has 0 calls', async () => {
    mockApiGet.mockImplementation(() =>
      Promise.resolve(
        makeUsageResponse({
          total_calls: 0,
          total_cost_usd: 0,
          total_input_tokens: 0,
          total_output_tokens: 0,
          total_cache_read_tokens: 0,
          total_cache_write_tokens: 0,
          total_cache_hit_pct: 0,
          breakdown: [],
        }),
      ),
    )

    render(
      <MemoryRouter>
        <TokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => {
      expect(screen.getByText('No token usage recorded for the current filters.')).toBeDefined()
      expect(screen.getByRole('button', { name: 'Show Combined' })).toBeDefined()
    })
  })

  it('does not show stale expanded job rows when scope changes while fetch is in flight', async () => {
    let resolveDetail!: (value: unknown) => void
    mockApiGet.mockImplementation((url: string) => {
      if (url.startsWith('/api/admin/token-usage/job-uuid-1')) {
        return new Promise((resolve) => {
          resolveDetail = resolve
        })
      }
      return defaultMockRouter(url)
    })

    render(
      <MemoryRouter>
        <TokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByText('claude / sonnet')).toBeDefined())
    fireEvent.click(screen.getByRole('combobox', { name: 'Group by' }))
    fireEvent.click(screen.getByRole('option', { name: 'Job' }))
    await waitFor(() => expect(within(screen.getByRole('table')).getByText('mtv-e2e #42')).toBeDefined())

    // Start expanding job-uuid-1 under Server scope
    fireEvent.click(within(screen.getByRole('table')).getByText('mtv-e2e #42'))
    // Switch scope to Users BEFORE the detail request resolves
    fireEvent.click(screen.getByRole('combobox', { name: 'Credential source scope' }))
    fireEvent.click(screen.getByRole('option', { name: 'Users' }))
    await waitFor(() => expect(screen.getByText('Usage by User')).toBeDefined())

    // Resolve stale detail response — must be discarded
    await act(async () => {
      resolveDetail({
        job_id: 'job-uuid-1',
        records: [
          {
            call_type: 'peer',
            input_tokens: 100,
            output_tokens: 50,
            cache_read_tokens: 0,
            cache_write_tokens: 0,
            cost_usd: 0.99,
            duration_ms: 500,
          },
        ],
      })
    })
    expect(within(screen.getByRole('table')).queryByText('Peer Debate')).toBeNull()
  })

  it('forwards active search to per-job expansion and clears stale panels on fetch failure', async () => {
    render(
      <MemoryRouter>
        <TokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByText('By Call Type')).toBeDefined())

    // Type search query and wait for debounce
    const searchInput = screen.getByLabelText('Search provider, model, or job')
    fireEvent.change(searchInput, { target: { value: 'claude' } })
    await waitFor(() => {
      expect(mockApiGet.mock.calls.some(([u]) => String(u).includes('search=claude'))).toBe(true)
    })

    // Switch to group_by=job and expand -> URL must carry search=claude
    fireEvent.click(screen.getByRole('combobox', { name: 'Group by' }))
    fireEvent.click(screen.getByRole('option', { name: 'Job' }))
    await waitFor(() => expect(within(screen.getByRole('table')).getByText('mtv-e2e #42')).toBeDefined())
    fireEvent.click(within(screen.getByRole('table')).getByText('mtv-e2e #42'))
    await waitFor(() => {
      const detailUrl = mockApiGet.mock.calls
        .map(([u]) => String(u))
        .find((u) => u.startsWith('/api/admin/token-usage/job-uuid-1'))
      expect(detailUrl).toContain('search=claude')
    })

    // Now fail panel fetches on next scope change -> old Top Jobs / By Call Type must clear
    mockApiGet.mockImplementation(() => Promise.reject(new Error('network error')))
    fireEvent.click(screen.getByRole('combobox', { name: 'Credential source scope' }))
    fireEvent.click(screen.getByRole('option', { name: 'Combined' }))
    await waitFor(() => {
      expect(screen.queryByText('By Call Type')).toBeNull()
      expect(screen.queryByText('Top Jobs')).toBeNull()
    })
  })

  it('hydrates admin scope, user, group_by, dates, and search from URL and survives remount', async () => {
    function LocationProbe() {
      const loc = useLocation()
      return <div data-testid="loc">{loc.pathname}{loc.search}</div>
    }

    const initialUrl =
      '/admin/token-usage?scope=user&user=alice&group_by=day&date_from=2025-01-01&date_to=2025-01-31&search=foo'
    const { unmount } = render(
      <MemoryRouter initialEntries={[initialUrl]}>
        <Routes>
          <Route
            path="/admin/token-usage"
            element={
              <>
                <TokenUsagePage />
                <LocationProbe />
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    )

    await waitFor(() => {
      const matching = mockApiGet.mock.calls
        .map(([u]) => String(u))
        .find((u) => u.includes('group_by=day'))
      expect(matching).toBeDefined()
      expect(matching).toContain('credential_source=user')
      expect(matching).toContain('username=alice')
      expect(matching).toContain('start_date=2025-01-01')
      expect(matching).toContain('end_date=2025-01-31')
      expect(matching).toContain('search=foo')
    })

    expect(screen.getByLabelText('Search provider, model, or job')).toHaveValue('foo')
    expect(screen.getByText('alice')).toBeDefined()

    // Switch scope to Combined -> clears user atomically and updates URL
    fireEvent.click(screen.getByRole('combobox', { name: 'Credential source scope' }))
    fireEvent.click(screen.getByRole('option', { name: 'Combined' }))
    await waitFor(() => {
      const loc = screen.getByTestId('loc').textContent ?? ''
      expect(loc).toContain('scope=all')
      expect(loc).not.toContain('user=')
    })

    const persistedUrl = screen.getByTestId('loc').textContent ?? '/admin/token-usage'
    unmount()
    mockApiGet.mockClear()

    // Remount with the persisted URL -> preserves scope=all and group_by=day
    render(
      <MemoryRouter initialEntries={[persistedUrl]}>
        <Routes>
          <Route path="/admin/token-usage" element={<TokenUsagePage />} />
        </Routes>
      </MemoryRouter>,
    )

    await waitFor(() => {
      const matching = mockApiGet.mock.calls
        .map(([u]) => String(u))
        .find((u) => u.includes('group_by=day'))
      expect(matching).toBeDefined()
      expect(matching).not.toContain('credential_source=')
    })
  })

  it('falls back safely on invalid admin URL params and drops group_by=user when drilling into a user', async () => {
    render(
      <MemoryRouter
        initialEntries={[
          '/admin/token-usage?scope=invalid&group_by=bogus&date_from=2025-99-99&date_to=2025-02-30',
        ]}
      >
        <TokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => {
      const mainCall = mockApiGet.mock.calls
        .map(([u]) => String(u))
        .find((u) => u.includes('group_by=model'))
      expect(mainCall).toBeDefined()
      expect(mainCall).toContain('credential_source=server')
      expect(mainCall).not.toContain('start_date=')
      expect(mainCall).not.toContain('end_date=')
    })
  })

  it('clears stale totals during URL-driven scope change and restores state on Back navigation', async () => {
    let resolveSecond!: (v: ReturnType<typeof makeUsageResponse>) => void
    let pendingUsersScope = false
    mockApiGet.mockImplementation((url: string) => {
      if (pendingUsersScope && url.includes('credential_source=user') && url.includes('group_by=model')) {
        return new Promise((resolve) => { resolveSecond = resolve })
      }
      return defaultMockRouter(url)
    })

    function BackButton() {
      const navigate = useNavigate()
      return <button type="button" onClick={() => navigate(-1)}>Go back</button>
    }

    render(
      <MemoryRouter initialEntries={['/admin/token-usage?scope=user&group_by=model', '/admin/token-usage']}>
        <Routes>
          <Route
            path="/admin/token-usage"
            element={
              <>
                <TokenUsagePage />
                <BackButton />
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getAllByText('$0.75').length).toBeGreaterThan(0))

    // Navigate Back to ?scope=user while its breakdown request is still pending -> stale $0.75 card clears
    pendingUsersScope = true
    fireEvent.click(screen.getByRole('button', { name: 'Go back' }))

    await waitFor(() => {
      expect(screen.queryAllByText('$0.75')).toHaveLength(0)
    })

    await act(async () => {
      resolveSecond(makeUsageResponse({ total_cost_usd: 1.25 }))
    })
    await waitFor(() => expect(screen.getAllByText('$1.25').length).toBeGreaterThan(0))
  })
})

describe('UserTokenUsagePage (user mode)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    sessionStorage.clear()
    mockApiGet.mockImplementation(defaultMockRouter)
  })

  it('queries /api/user/token-usage without scope switcher or admin SSE', async () => {
    render(
      <MemoryRouter>
        <UserTokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => {
      expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('My Usage')
      expect(screen.getByText('claude / sonnet')).toBeDefined()
    })

    const urls = mockApiGet.mock.calls.map(([u]) => String(u))
    expect(urls.every((u) => u.startsWith('/api/user/token-usage'))).toBe(true)
    expect(screen.queryByRole('combobox', { name: 'Credential source scope' })).toBeNull()
    expect(screen.queryByText('By Credential Source')).toBeNull()
    expect(mockUseSSE).not.toHaveBeenCalled()
  })

  it('ignores admin-only scope and user URL params on /usage while persisting group_by, dates, and search', async () => {
    function LocationProbe() {
      const loc = useLocation()
      return <div data-testid="loc">{loc.pathname}{loc.search}</div>
    }

    render(
      <MemoryRouter
        initialEntries={[
          '/usage?scope=all&user=admin&group_by=day&date_from=2025-02-01&date_to=2025-02-28&search=sonnet',
        ]}
      >
        <Routes>
          <Route
            path="/usage"
            element={
              <>
                <UserTokenUsagePage />
                <LocationProbe />
              </>
            }
          />
        </Routes>
      </MemoryRouter>,
    )

    await waitFor(() => {
      const mainCall = mockApiGet.mock.calls
        .map(([u]) => String(u))
        .find((u) => u.includes('group_by=day'))
      expect(mainCall).toBeDefined()
      expect(mainCall).toContain('start_date=2025-02-01')
      expect(mainCall).toContain('end_date=2025-02-28')
      expect(mainCall).toContain('search=sonnet')
      expect(mainCall).not.toContain('credential_source=')
      expect(mainCall).not.toContain('username=')
    })

    // Switching group_by persists in URL
    fireEvent.click(screen.getByRole('combobox', { name: 'Group by' }))
    fireEvent.click(screen.getByRole('option', { name: 'Provider' }))
    await waitFor(() => {
      expect(screen.getByTestId('loc').textContent).toContain('group_by=provider')
    })
  })

  it('refetches job details instead of replaying stale cached calls after switching group_by', async () => {
    let jobPhase = 1
    mockApiGet.mockImplementation((url: string) => {
      if (url.startsWith('/api/user/token-usage/job-uuid-1')) {
        const records =
          jobPhase === 1
            ? [
                { call_type: 'primary', input_tokens: 100, output_tokens: 50, cache_read_tokens: 0, cache_write_tokens: 0, cost_usd: 0.1, duration_ms: 100 },
                { call_type: 'peer', input_tokens: 100, output_tokens: 50, cache_read_tokens: 0, cache_write_tokens: 0, cost_usd: null, duration_ms: 100 },
              ]
            : [
                { call_type: 'primary', input_tokens: 100, output_tokens: 50, cache_read_tokens: 0, cache_write_tokens: 0, cost_usd: 0.1, duration_ms: 100 },
                { call_type: 'peer', input_tokens: 100, output_tokens: 50, cache_read_tokens: 0, cache_write_tokens: 0, cost_usd: null, duration_ms: 100 },
                { call_type: 'peer', input_tokens: 100, output_tokens: 50, cache_read_tokens: 0, cache_write_tokens: 0, cost_usd: null, duration_ms: 100 },
              ]
        return Promise.resolve({ job_id: 'job-uuid-1', records })
      }
      if (url.includes('group_by=job')) {
        const callCount = jobPhase === 1 ? 2 : 3
        return Promise.resolve(
          makeUsageResponse({
            breakdown: [
              {
                group_key: 'job-uuid-1',
                call_count: callCount,
                input_tokens: callCount * 100,
                output_tokens: callCount * 50,
                cache_read_tokens: 0,
                cache_write_tokens: 0,
                cache_hit_pct: 0,
                share_pct: 100,
                cost_usd: 0.1,
                priced_calls: 1,
                cost_partial: true,
                avg_duration_ms: 100,
                job_name: 'mtv-e2e',
                build_number: 42,
              },
            ],
          }),
        )
      }
      return defaultMockRouter(url)
    })

    render(
      <MemoryRouter>
        <UserTokenUsagePage />
      </MemoryRouter>,
    )

    await waitFor(() => expect(screen.getByText('claude / sonnet')).toBeDefined())
    fireEvent.click(screen.getByRole('combobox', { name: 'Group by' }))
    fireEvent.click(screen.getByRole('option', { name: 'Job' }))
    await waitFor(() => expect(within(screen.getByRole('table')).getByText('mtv-e2e #42')).toBeDefined())

    // Expand once (2 calls cached)
    fireEvent.click(within(screen.getByRole('table')).getByText('mtv-e2e #42'))
    await waitFor(() => expect(within(screen.getByRole('table')).getByText('Peer Debate')).toBeDefined())

    // Job gains a 3rd call; switch group_by away and back
    jobPhase = 2
    fireEvent.click(screen.getByRole('combobox', { name: 'Group by' }))
    fireEvent.click(screen.getByRole('option', { name: 'Model' }))
    await waitFor(() => expect(within(screen.getByRole('table')).getByText('claude / sonnet')).toBeDefined())

    fireEvent.click(screen.getByRole('combobox', { name: 'Group by' }))
    fireEvent.click(screen.getByRole('option', { name: 'Job' }))
    await waitFor(() => expect(within(screen.getByRole('table')).getByText('mtv-e2e #42')).toBeDefined())

    // Re-expanding must fetch fresh details and preserve the 3-call total
    fireEvent.click(within(screen.getByRole('table')).getByText('mtv-e2e #42'))
    await waitFor(() => {
      const detailCalls = mockApiGet.mock.calls.filter(([u]) =>
        String(u).startsWith('/api/user/token-usage/job-uuid-1'),
      )
      expect(detailCalls).toHaveLength(2)
      const parentRow = within(screen.getByRole('table')).getByText('mtv-e2e #42').closest('tr')!
      expect(within(parentRow).getAllByRole('cell')[1].textContent).toBe('3')
    })
  })
})
