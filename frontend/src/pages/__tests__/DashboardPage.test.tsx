import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DashboardPage } from '@/pages/DashboardPage'
import { notifyPresetApplied, resetLastAppliedPresetForTests } from '@/lib/filterPresets'

const apiGet = vi.fn()
const apiPost = vi.fn()
const apiPut = vi.fn()
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    api: {
      get: (...args: unknown[]) => apiGet(...args),
      post: (...args: unknown[]) => apiPost(...args),
      put: (...args: unknown[]) => apiPut(...args),
    },
  }
})

vi.mock('@/lib/auth', () => ({
  useAuth: () => ({
    username: 'alice',
    isAdmin: true,
    isOperator: true,
    canViewReports: true,
    canUseServerProviders: false,
    canUseFreeProviders: false,
    role: 'admin',
    loading: false,
    authenticated: true,
    login: vi.fn(),
    logout: vi.fn(),
    refreshAuth: vi.fn(),
  }),
}))

// Radix Select opens its listbox through pointer capture, which jsdom lacks.
HTMLElement.prototype.hasPointerCapture = () => false
HTMLElement.prototype.setPointerCapture = () => {}
HTMLElement.prototype.releasePointerCapture = () => {}
HTMLElement.prototype.scrollIntoView = () => {}

function job(overrides: Record<string, unknown> = {}) {
  return {
    job_id: 'job-1',
    job_name: 'my-test-job',
    status: 'completed',
    created_at: '2024-01-02 10:00:00',
    failure_count: 2,
    passed_count: 5,
    skipped_count: 0,
    reviewed_count: 0,
    comment_count: 0,
    child_job_count: 0,
    analysis_state: 'analyzed',
    submitted_by: 'alice',
    metadata: { labels: [] },
    ...overrides,
  }
}

/** Serve the requested page of jobs; records the limit/offset the page asked for. */
const requests: URLSearchParams[] = []

/** Odd rows belong to yuval, even rows to alice, so a submitter filter narrows. */
const submitted = (index: number) => (index % 2 === 1 ? 'yuval' : 'alice')

function mockApi(total: number, submitters = ['alice', 'yuval']) {
  requests.length = 0
  apiGet.mockImplementation((path: string) => {
    if (path === '/api/filters/metadata-options') {
      return Promise.resolve({ teams: [], tiers: [], versions: [], labels: [] })
    }
    if (path === '/api/dashboard/submitters') {
      return Promise.resolve({ submitters })
    }
    if (path.startsWith('/api/dashboard/filtered')) {
      const params = new URLSearchParams(path.split('?')[1] ?? '')
      requests.push(params)
      const wanted = params.getAll('submitted_by').map((v) => v.toLowerCase()).filter(Boolean)
      const jobs = Array.from({ length: total }, (_, i) =>
        job({ job_id: `job-${i + 1}`, job_name: `job-${i + 1}`, submitted_by: submitted(i) }),
      ).filter((j) => wanted.length === 0 || wanted.some((w) => j.submitted_by.toLowerCase().includes(w)))
      const limit = Number(params.get('limit') ?? 20)
      const offset = Number(params.get('offset') ?? 0)
      return Promise.resolve({ jobs: jobs.slice(offset, offset + limit), total: jobs.length })
    }
    return Promise.resolve([])
  })
}

function LocationProbe() {
  const location = useLocation()
  return <div data-testid="location-probe">{location.pathname}{location.search}</div>
}

function NavControls() {
  const navigate = useNavigate()
  return (
    <>
      <button type="button" onClick={() => navigate(-1)}>Go back</button>
      <button type="button" onClick={() => navigate('/?search=external&team=net')}>Nav external</button>
      <button type="button" onClick={() => navigate('/')}>Nav clean</button>
      <button
        type="button"
        onClick={() => {
          notifyPresetApplied(1, 'dashboard')
          navigate('/?team=storage')
        }}
      >
        Sidebar preset no search
      </button>
    </>
  )
}

function renderPage(route = '/', initialEntries?: string[]) {
  return render(
    <MemoryRouter initialEntries={initialEntries ?? [route]}>
      <Routes>
        <Route
          path="/"
          element={
            <>
              <DashboardPage />
              <LocationProbe />
              <NavControls />
            </>
          }
        />
        <Route path="/other" element={<LocationProbe />} />
      </Routes>
    </MemoryRouter>,
  )
}

/** Open the submitter picker and type a term. */
async function searchSubmitter(value: string) {
  await userEvent.click(screen.getByRole('combobox', { name: 'Add Submitted by' }))
  await userEvent.type(screen.getByRole('combobox', { name: 'Search Submitted by' }), value)
}

/** The filter row must hold filters only; presentation controls live in the summary row. */
async function rows() {
  await waitFor(() => expect(screen.getByTestId('dashboard-summary')).toBeInTheDocument())
  return {
    filters: within(screen.getByTestId('dashboard-filters')),
    summary: within(screen.getByTestId('dashboard-summary')),
  }
}

describe('DashboardPage presentation controls', () => {
  beforeEach(() => {
    mockApi(5)
  })

  afterEach(() => {
    apiGet.mockReset()
  })

  it('puts presentation controls in the summary row, search and grouped-expand in place', async () => {
    mockApi(25)
    renderPage()
    const { filters, summary } = await rows()

    expect(summary.getByText(/analysis runs?/)).toBeInTheDocument()
    expect(summary.getByLabelText('Rows per page')).toBeInTheDocument()
    expect(summary.getByLabelText('Flat list view')).toBeInTheDocument()
    expect(summary.getByLabelText('Grouped by job view')).toBeInTheDocument()

    expect(filters.getByPlaceholderText('Filter jobs...')).toBeInTheDocument()
    expect(filters.queryByLabelText('Rows per page')).not.toBeInTheDocument()
    expect(filters.queryByLabelText('Flat list view')).not.toBeInTheDocument()
    expect(filters.queryByLabelText('Grouped by job view')).not.toBeInTheDocument()
    expect(filters.queryByRole('button', { name: 'Expand All' })).not.toBeInTheDocument()

    await userEvent.click(summary.getByLabelText('Grouped by job view'))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Expand All' })).toBeInTheDocument(),
    )
    expect(screen.getByRole('button', { name: 'Collapse All' })).toBeInTheDocument()
  })

  it('changing page size refetches with the new limit and resets to page 1', async () => {
    mockApi(25)
    renderPage()
    const { summary } = await rows()
    await waitFor(() => expect(requests[0]?.get('limit')).toBe('20'))

    await userEvent.click(screen.getByRole('button', { name: 'Next' }))
    await waitFor(() => expect(requests.at(-1)?.get('offset')).toBe('20'))

    await userEvent.click(summary.getByLabelText('Rows per page'))
    await userEvent.click(await screen.findByRole('option', { name: '50' }))

    await waitFor(() => expect(requests.at(-1)?.get('limit')).toBe('50'))
    expect(requests.at(-1)?.get('offset')).toBe('0')
  })
})

describe('DashboardPage submitter filter', () => {
  afterEach(() => {
    apiGet.mockReset()
  })

  it('lists every endpoint name as an option, and picks one into the request', async () => {
    mockApi(5, ['Yuval', 'alice'])
    renderPage()
    await waitFor(() => expect(requests.length).toBeGreaterThan(0))

    await searchSubmitter('yuva')
    expect(screen.getAllByRole('option')).toHaveLength(2) // Yuval + Add "yuva"
    await userEvent.click(screen.getByRole('option', { name: 'Yuval' }))

    await waitFor(() => expect(requests.at(-1)?.getAll('submitted_by')).toEqual(['Yuval']))
    expect(screen.queryByText('job-1')).not.toBeInTheDocument()
    expect(await screen.findByText('2 analysis runs')).toBeInTheDocument()
  })

  it.each([
    // One URL value is one SQL filter even when the name carries a comma:
    // splitting on it would send `Doe` and ` Jane` and mix their jobs in.
    ['Doe, Jane', ['Doe, Jane', 'alice'], ['Doe, Jane']],
    // Matching is case-insensitive server-side, so ALICE and alice are one pick.
    ['ALICE', ['alice', 'yuval'], ['alice']],
    // Code points, not UTF-16 units: the server counts characters, so an emoji
    // name must not be dropped for a length the endpoint would have accepted.
    ['\u{1F600}'.repeat(33), ['\u{1F600}'.repeat(33), 'alice'], ['\u{1F600}'.repeat(33)]],
  ])(
    'folds a shared ?submitted_by= link onto the name the server knows (%s)',
    async (link, options, sent) => {
      mockApi(5, options)
      renderPage(`/?submitted_by=${encodeURIComponent(link)}`)

      await waitFor(() => expect(requests.at(-1)?.getAll('submitted_by')).toEqual(sent))
      await rows()
    },
  )

  it('drops shared-link submitters the server rejects instead of failing the whole load', async () => {
    // 50 values is the server's cap and 64 chars its per-value limit; sending
    // them as-is would 400 the dashboard with a load error.
    const long = 'x'.repeat(65)
    const many = Array.from({ length: 51 }, (_, i) => `user-${i}`)
    const query = [...many, long]
      .map((value) => `submitted_by=${encodeURIComponent(value)}`)
      .join('&')
    mockApi(5)
    renderPage(`/?${query}`)

    await waitFor(() => expect(requests.length).toBeGreaterThan(0))
    const sent = requests.at(-1)?.getAll('submitted_by') ?? []
    expect(sent).toHaveLength(50)
    expect(sent).not.toContain(long)
    await rows()
  })

  it('sends a typed partial that no option offers', async () => {
    mockApi(5)
    renderPage()
    await waitFor(() => expect(requests.length).toBeGreaterThan(0))

    await searchSubmitter('yuva')
    // Not an option and not an exact name: the free-entry row is the only way.
    await userEvent.click(screen.getByRole('option', { name: 'Add "yuva"' }))

    await waitFor(() => expect(requests.at(-1)?.getAll('submitted_by')).toEqual(['yuva']))
    expect(await screen.findByText('2 analysis runs')).toBeInTheDocument()
  })

  it('combines with another filter and resets the offset', async () => {
    mockApi(25)
    renderPage('/?status=completed')
    await waitFor(() => expect(requests[0]?.get('offset')).toBe('0'))

    await userEvent.click(screen.getByRole('button', { name: 'Next' }))
    await waitFor(() => expect(requests.at(-1)?.get('offset')).toBe('20'))

    await searchSubmitter('yuval')
    await userEvent.click(screen.getByRole('option', { name: 'yuval' }))

    await waitFor(() => expect(requests.at(-1)?.get('submitted_by')).toBe('yuval'))
    const last = requests.at(-1)
    expect(last?.getAll('status')).toEqual(['completed'])
    expect(last?.get('offset')).toBe('0')
  })
})

describe('DashboardPage test-name filter', () => {
  afterEach(() => {
    apiGet.mockReset()
  })

  it('filters by test_name and writes a non-default mode beside it', async () => {
    mockApi(5)
    renderPage('/?test_name=checkout')

    await waitFor(() => expect(requests.at(-1)?.get('test_name')).toBe('checkout'))
    // Absent mode is the default one: the clean URL carries the name alone.
    expect(requests.at(-1)?.get('test_name_mode')).toBeNull()

    await userEvent.click(screen.getByRole('combobox', { name: 'Test name match mode' }))
    await userEvent.click(await screen.findByRole('option', { name: 'ends with' }))

    await waitFor(() => expect(requests.at(-1)?.get('test_name_mode')).toBe('ends_with'))
    expect(requests.at(-1)?.get('test_name')).toBe('checkout')
  })

  it('applies a legacy from/to link and keeps the dates when the test name changes', async () => {
    mockApi(5)
    renderPage('/?from=2024-01-01&to=2024-01-05&test_name=checkout')

    // The aliases are read, so the link opens the range it was saved with.
    await waitFor(() => expect(requests.at(-1)?.get('date_from')).toBe('2024-01-01'))
    expect(requests.at(-1)?.get('date_to')).toBe('2024-01-05')
    expect(requests.at(-1)?.get('test_name')).toBe('checkout')

    await userEvent.click(screen.getByRole('button', { name: 'Clear test name' }))

    // Writing the pair drops the aliases, and writes what they said: no dates lost.
    await waitFor(() => expect(requests.at(-1)?.get('test_name')).toBeNull())
    expect(requests.at(-1)?.get('date_from')).toBe('2024-01-01')
    expect(requests.at(-1)?.get('date_to')).toBe('2024-01-05')
  })
})

describe('DashboardPage search URL contract', () => {
  beforeEach(() => {
    resetLastAppliedPresetForTests()
  })

  afterEach(() => {
    apiGet.mockReset()
    apiPost.mockReset()
    apiPut.mockReset()
  })

  it('seeds input and first API request from ?search= with zero unfiltered flash', async () => {
    mockApi(5)
    renderPage('/?search=kubevirt')

    expect(screen.getByPlaceholderText('Filter jobs...')).toHaveValue('kubevirt')
    await waitFor(() => expect(requests.length).toBeGreaterThan(0))
    expect(requests[0]?.get('search')).toBe('kubevirt')
    expect(screen.getByTestId('location-probe').textContent).toBe('/?search=kubevirt')
  })

  it('debounces typing into URL using replace: true', async () => {
    mockApi(5)
    renderPage('/', ['/other', '/'])
    await waitFor(() => expect(requests.length).toBeGreaterThan(0))

    const input = screen.getByPlaceholderText('Filter jobs...')
    await userEvent.type(input, 'kubevirt')

    await waitFor(() =>
      expect(screen.getByTestId('location-probe').textContent).toBe('/?search=kubevirt'),
    )
    await waitFor(() => expect(requests.at(-1)?.get('search')).toBe('kubevirt'))

    // replace: true means going back returns to /other instead of '/'
    await userEvent.click(screen.getByRole('button', { name: 'Go back' }))
    await waitFor(() => expect(screen.getByTestId('location-probe').textContent).toBe('/other'))
  })

  it('preserves search in URL when clicking status and label filters, without clobbering mid-debounce typing', async () => {
    mockApi(5)
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) =>
      path === '/api/filters/metadata-options'
        ? Promise.resolve({ teams: ['storage'], tiers: [], versions: [], labels: ['nightly'] })
        : fallback(path),
    )

    renderPage('/?search=kube')
    await waitFor(() => expect(requests[0]?.get('search')).toBe('kube'))
    const labelChip = await screen.findByRole('button', { name: /nightly/i })

    // Start typing mid-debounce, then click tag & status before 300ms elapses
    const input = screen.getByPlaceholderText('Filter jobs...')
    fireEvent.change(input, { target: { value: 'kubevirt' } })
    expect(input).toHaveValue('kubevirt')

    await userEvent.click(labelChip)
    await userEvent.click(screen.getByRole('button', { name: 'All statuses' }))
    await userEvent.click(await screen.findByText('failed'))
    await userEvent.keyboard('{Escape}')

    // Mid-debounce typing survived the other filter clicks
    expect(input).toHaveValue('kubevirt')

    await waitFor(() => {
      const sp = new URLSearchParams(screen.getByTestId('location-probe').textContent?.split('?')[1] ?? '')
      expect(sp.get('search')).toBe('kubevirt')
      expect(sp.getAll('status')).toEqual(['failed'])
      expect(sp.getAll('label')).toEqual(['nightly'])
    })
  })

  it('saves and restores search in filter presets and clears search when applying a preset without search', async () => {
    const presetWithoutSearch = {
      id: 1,
      name: 'Storage only',
      page: 'dashboard',
      scope: 'user',
      filters: { team: ['storage'] },
      created_at: '2026-01-01T00:00:00',
      updated_at: '2026-01-01T00:00:00',
    }
    const presetWithSearch = {
      id: 2,
      name: 'Kubevirt failed',
      page: 'dashboard',
      scope: 'user',
      filters: { search: 'kubevirt', status: ['failed'] },
      created_at: '2026-01-02T00:00:00',
      updated_at: '2026-01-02T00:00:00',
    }
    const savedPreset = {
      id: 3,
      name: 'Saved search',
      page: 'dashboard',
      scope: 'user',
      filters: { search: 'kubevirt', status: 'failed' },
      created_at: '2026-01-03T00:00:00',
      updated_at: '2026-01-03T00:00:00',
    }
    mockApi(5)
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) =>
      path.startsWith('/api/user/filter-presets')
        ? Promise.resolve([presetWithoutSearch, presetWithSearch])
        : fallback(path),
    )
    apiPost.mockResolvedValue(savedPreset)

    renderPage('/?search=kubevirt&status=failed')
    await waitFor(() => expect(requests[0]?.get('search')).toBe('kubevirt'))

    // Save preset containing search
    await userEvent.click(screen.getByTestId('filter-presets-trigger'))
    await userEvent.click(screen.getByTestId('filter-preset-save-as'))
    fireEvent.change(screen.getByTestId('filter-preset-save-name'), {
      target: { value: 'Saved search' },
    })
    await userEvent.click(screen.getByTestId('filter-preset-save-confirm'))

    await waitFor(() =>
      expect(apiPost).toHaveBeenCalledWith('/api/user/filter-presets', {
        name: 'Saved search',
        page: 'dashboard',
        scope: 'user',
        filters: { search: 'kubevirt', status: 'failed' },
      }),
    )

    // Apply preset without search -> replaces all FILTER_PRESET_KEYS, clearing search
    await userEvent.click(screen.getByTestId('filter-presets-trigger'))
    await userEvent.click(screen.getByTestId('filter-preset-1'))

    await waitFor(() => expect(screen.getByPlaceholderText('Filter jobs...')).toHaveValue(''))
    expect(screen.getByTestId('location-probe').textContent).toBe('/?team=storage')
    await waitFor(() => {
      const last = requests.at(-1)
      expect(last?.get('search')).toBeNull()
      expect(last?.getAll('team')).toEqual(['storage'])
    })

    // Apply preset with search -> restores search in URL, input, and API query
    await userEvent.click(screen.getByTestId('filter-presets-trigger'))
    await userEvent.click(screen.getByTestId('filter-preset-2'))

    await waitFor(() =>
      expect(screen.getByPlaceholderText('Filter jobs...')).toHaveValue('kubevirt'),
    )
    const sp = new URLSearchParams(screen.getByTestId('location-probe').textContent?.split('?')[1] ?? '')
    expect(sp.get('search')).toBe('kubevirt')
    expect(sp.getAll('status')).toEqual(['failed'])
    await waitFor(() => {
      const last = requests.at(-1)
      expect(last?.get('search')).toBe('kubevirt')
      expect(last?.getAll('status')).toEqual(['failed'])
    })
  })

  it('syncs external URL changes into input and cancels any pending debounce timer', async () => {
    mockApi(5)
    renderPage('/?search=initial')
    await waitFor(() => expect(requests[0]?.get('search')).toBe('initial'))

    // Start typing (schedules 300ms debounce)
    const input = screen.getByPlaceholderText('Filter jobs...')
    fireEvent.change(input, { target: { value: 'initialtyping' } })
    expect(input).toHaveValue('initialtyping')

    // External URL change before debounce settles — single fetch with new search+team (no stale request)
    const countBeforeNav = requests.length
    await userEvent.click(screen.getByRole('button', { name: 'Nav external' }))

    await waitFor(() => expect(input).toHaveValue('external'))
    await waitFor(() => {
      const last = requests.at(-1)
      expect(last?.get('search')).toBe('external')
      expect(last?.getAll('team')).toEqual(['net'])
    })
    const navRequests = requests.slice(countBeforeNav)
    expect(navRequests).toHaveLength(1)
    expect(navRequests[0]?.get('search')).toBe('external')
    expect(navRequests[0]?.getAll('team')).toEqual(['net'])

    // Wait past the 300ms debounce window to ensure the cancelled timer never overwrites URL
    await new Promise((r) => setTimeout(r, 350))
    expect(input).toHaveValue('external')
    expect(screen.getByTestId('location-probe').textContent).toBe('/?search=external&team=net')

    // External navigation to clean URL clears search
    await userEvent.click(screen.getByRole('button', { name: 'Nav clean' }))
    await waitFor(() => expect(input).toHaveValue(''))
    await waitFor(() => expect(requests.at(-1)?.get('search')).toBeNull())
  })

  it('uses immediate typed search for preset modified-state and quick Update before debounce settles', async () => {
    const activePreset = {
      id: 2,
      name: 'Kubevirt failed',
      page: 'dashboard',
      scope: 'user',
      filters: { search: 'kubevirt', status: ['failed'] },
      created_at: '2026-01-02T00:00:00',
      updated_at: '2026-01-02T00:00:00',
    }
    mockApi(5)
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) =>
      path.startsWith('/api/user/filter-presets')
        ? Promise.resolve([activePreset])
        : fallback(path),
    )
    apiPut.mockResolvedValue({
      ...activePreset,
      filters: { search: 'kubevirt-v2', status: 'failed' },
    })

    renderPage('/?search=kubevirt&status=failed')
    await waitFor(() => expect(requests[0]?.get('search')).toBe('kubevirt'))

    // Apply preset so it becomes active
    await userEvent.click(screen.getByTestId('filter-presets-trigger'))
    await userEvent.click(screen.getByTestId('filter-preset-2'))
    await waitFor(() =>
      expect(screen.getByTestId('filter-presets-trigger').textContent).toContain('Kubevirt failed'),
    )

    // Edit search and immediately click Update before 300ms debounce completes
    const input = screen.getByPlaceholderText('Filter jobs...')
    fireEvent.change(input, { target: { value: 'kubevirt-v2' } })

    const updateBtn = await screen.findByTestId('filter-preset-update')
    await userEvent.click(updateBtn)

    await waitFor(() =>
      expect(apiPut).toHaveBeenCalledWith('/api/user/filter-presets/2', {
        filters: { search: 'kubevirt-v2', status: 'failed' },
      }),
    )
  })

  it('cancels pending search typing on sidebar preset navigation even when URL search stays empty', async () => {
    mockApi(5)
    renderPage('/')
    await waitFor(() => expect(requests.length).toBeGreaterThan(0))

    // Start typing mid-debounce while URL search is empty
    const input = screen.getByPlaceholderText('Filter jobs...')
    fireEvent.change(input, { target: { value: 'draft' } })
    expect(input).toHaveValue('draft')

    // Click a sidebar preset that omits `search` (URL search remains empty)
    await userEvent.click(screen.getByRole('button', { name: 'Sidebar preset no search' }))

    await waitFor(() => expect(input).toHaveValue(''))
    expect(screen.getByTestId('location-probe').textContent).toBe('/?team=storage')

    // Wait past the 300ms debounce window — pending 'draft' must not overwrite the preset
    await new Promise((r) => setTimeout(r, 350))
    expect(input).toHaveValue('')
    expect(screen.getByTestId('location-probe').textContent).toBe('/?team=storage')
    expect(requests.at(-1)?.get('search')).toBeNull()
    expect(requests.at(-1)?.getAll('team')).toEqual(['storage'])
  })
})

describe('DashboardPage clear filters and inline clear (#652)', () => {
  beforeEach(() => {
    resetLastAppliedPresetForTests()
  })

  afterEach(() => {
    apiGet.mockReset()
    apiPost.mockReset()
    apiPut.mockReset()
  })

  it.each([
    ['search-only', '/?search=kubevirt'],
    ['date-only (legacy from/to aliases)', '/?from=2026-11-01&to=2026-11-10'],
    ['test-name-only', '/?test_name=test_login&test_name_mode=exact'],
    ['search, dates and test name together', '/?search=kube&date_from=2026-11-01&date_to=2026-11-10&test_name=test_login&test_name_mode=exact'],
  ])('shows Clear filters for %s state and clears it', async (_label, url) => {
    mockApi(5)
    renderPage(url)
    await waitFor(() => expect(requests.length).toBeGreaterThan(0))

    const clearAllBtn = screen.getByRole('button', { name: 'Clear filters' })
    expect(clearAllBtn).toBeInTheDocument()

    await userEvent.click(clearAllBtn)

    expect(screen.getByPlaceholderText('Filter jobs...')).toHaveValue('')
    expect(screen.getByTestId('location-probe').textContent).toBe('/')
    await waitFor(() => {
      const last = requests.at(-1)
      expect(last?.get('search')).toBeNull()
      expect(last?.get('date_from')).toBeNull()
      expect(last?.get('date_to')).toBeNull()
      expect(last?.get('test_name')).toBeNull()
      expect(last?.get('test_name_mode')).toBeNull()
    })
    expect(screen.queryByRole('button', { name: 'Clear filters' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Clear search' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Clear test name' })).not.toBeInTheDocument()
  })

  it('clears search immediately via inline clear without disturbing other active filters', async () => {
    mockApi(5)
    renderPage('/?search=kubevirt&team=storage')
    await waitFor(() => expect(requests[0]?.get('search')).toBe('kubevirt'))

    const input = screen.getByPlaceholderText('Filter jobs...')
    fireEvent.change(input, { target: { value: 'kubevirt-typing' } })
    await userEvent.click(screen.getByRole('button', { name: 'Clear search' }))

    expect(input).toHaveValue('')
    expect(input).toHaveFocus()
    expect(screen.queryByRole('button', { name: 'Clear search' })).not.toBeInTheDocument()
    expect(screen.getByTestId('location-probe').textContent).toBe('/?team=storage')
    await waitFor(() => {
      const last = requests.at(-1)
      expect(last?.get('search')).toBeNull()
      expect(last?.getAll('team')).toEqual(['storage'])
    })
    // Global Clear filters remains visible because team=storage is still active
    expect(screen.getByRole('button', { name: 'Clear filters' })).toBeInTheDocument()
  })

  it('Clear filters cancels a pending draft search, and an ordinary debounce commits exactly once', async () => {
    // Fake timers: the whole debounce window runs on the clock, no real 300ms sleep.
    vi.useFakeTimers()
    // RTL's async utilities hang under vi fake timers without this shim (ChatUI.test.tsx #3).
    ;(globalThis as unknown as { jest?: unknown }).jest = {
      advanceTimersByTime: vi.advanceTimersByTime,
    }
    try {
      mockApi(5)
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
      renderPage('/?search=kubevirt')
      await waitFor(() => expect(requests[0]?.get('search')).toBe('kubevirt'))

      const input = screen.getByPlaceholderText('Filter jobs...')
      requests.length = 0
      // Uncommitted draft typing: schedules the one debounce timer to be cancelled.
      await user.type(input, '-draft')

      await user.click(screen.getByRole('button', { name: 'Clear filters' }))

      expect(input).toHaveValue('')
      expect(screen.getByTestId('location-probe').textContent).toBe('/')
      await waitFor(() => expect(requests.at(-1)?.get('search')).toBeNull())

      // The full debounce window passes; the cancelled draft never commits stale
      // text to the URL and never fires an extra fetch.
      const afterClear = requests.length
      await act(async () => {
        vi.advanceTimersByTime(300)
      })
      expect(screen.getByTestId('location-probe').textContent).toBe('/')
      expect(input).toHaveValue('')
      expect(requests).toHaveLength(afterClear)
      expect(requests.every((r) => r.get('search') === null)).toBe(true)

      // The debounce path alone: finished typing commits once, with one fetch.
      await user.type(input, 'kube')
      await act(async () => {
        vi.advanceTimersByTime(300)
      })
      expect(screen.getByTestId('location-probe').textContent).toBe('/?search=kube')
      expect(requests.slice(afterClear)).toHaveLength(1)
      expect(requests.at(-1)?.get('search')).toBe('kube')
    } finally {
      vi.useRealTimers()
      delete (globalThis as unknown as { jest?: unknown }).jest
    }
  })
})

describe('DashboardPage Test Results column (#671)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    sessionStorage.clear()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('labels the multi-status column "Test Results" in flat and grouped view and sorts by failure_count', async () => {
    apiGet.mockImplementation((path: string) => {
      if (path === '/api/dashboard/submitters') {
        return Promise.resolve({ submitters: ['alice'] })
      }
      if (path.startsWith('/api/dashboard/filtered')) {
        return Promise.resolve({
          jobs: [
            job({ job_id: 'j-low', job_name: 'job-low', failure_count: 1, passed_count: 10, skipped_count: 2, created_at: '2024-01-03 10:00:00' }),
            job({ job_id: 'j-high', job_name: 'job-high', failure_count: 7, passed_count: 3, skipped_count: 0, created_at: '2024-01-02 10:00:00' }),
            job({ job_id: 'j-empty', job_name: 'job-empty', failure_count: 0, passed_count: 0, skipped_count: 0, created_at: '2024-01-01 10:00:00' }),
          ],
          total: 3,
        })
      }
      return Promise.resolve([])
    })
    renderPage('/')

    const header = await screen.findByRole('columnheader', { name: 'Test Results' })
    expect(header).toHaveAttribute('title', 'Sort by failure count')
    expect(header).toHaveAttribute('aria-sort', 'none')
    expect(screen.queryByRole('columnheader', { name: 'Failures' })).toBeNull()

    // A row displays all three status counts (1 failed, 10 passed, 2 skipped)
    const rowsBefore = screen.getAllByRole('row').slice(1)
    expect(within(rowsBefore[0]).getByText('10')).toBeInTheDocument()
    expect(within(rowsBefore[0]).getByText('2')).toBeInTheDocument()

    // Click header to sort ascending by failure_count (0, 1, 7), then descending
    await userEvent.click(header)
    expect(header).toHaveAttribute('aria-sort', 'ascending')
    expect(screen.getAllByRole('row').slice(1)[0]).toHaveTextContent('job-empty')
    await userEvent.click(header)
    expect(header).toHaveAttribute('aria-sort', 'descending')
    expect(screen.getAllByRole('row').slice(1)[0]).toHaveTextContent('job-high')

    // Grouped view keeps the column and the counts per grouped row.
    await userEvent.click(screen.getByRole('button', { name: 'Grouped by job view' }))
    await userEvent.click(await screen.findByRole('button', { name: /job-high/i }))
    const groupedHeader = await screen.findByRole('columnheader', { name: 'Test Results' })
    expect(groupedHeader).toBeInTheDocument()
    expect(screen.queryByRole('columnheader', { name: 'Failures' })).toBeNull()
    const groupedRows = screen.getAllByRole('row').slice(1)
    expect(within(groupedRows[0]).getByText('7')).toBeInTheDocument()
    expect(within(groupedRows[0]).getByText('3')).toBeInTheDocument()
  })
})

describe('DashboardPage test result filter (#684)', () => {
  beforeEach(() => {
    resetLastAppliedPresetForTests()
  })

  afterEach(() => {
    apiGet.mockReset()
    apiPost.mockReset()
    apiPut.mockReset()
  })

  it('selects test result via combobox: URL, API query, pagination reset, and omits All', async () => {
    mockApi(25)
    renderPage()
    await waitFor(() => expect(requests[0]?.get('offset')).toBe('0'))

    await userEvent.click(screen.getByRole('button', { name: 'Next' }))
    await waitFor(() => expect(requests.at(-1)?.get('offset')).toBe('20'))

    const trigger = screen.getByRole('combobox', { name: 'Test result filter' })
    await userEvent.click(trigger)
    await userEvent.click(await screen.findByRole('option', { name: 'Has failures' }))

    await waitFor(() => {
      const last = requests.at(-1)
      expect(last?.get('test_result')).toBe('has_failures')
      // A new result class on page 2 would skip the first matches: it starts over.
      expect(last?.get('offset')).toBe('0')
    })
    expect(screen.getByTestId('location-probe').textContent).toContain('test_result=has_failures')
    expect(trigger).toHaveTextContent('Results: Has failures')

    await userEvent.click(trigger)
    await userEvent.click(await screen.findByRole('option', { name: 'All' }))

    await waitFor(() => expect(requests.at(-1)?.get('test_result')).toBeNull())
    expect(screen.getByTestId('location-probe').textContent).toBe('/')
    expect(trigger).toHaveTextContent('Results: All')
  })

  it('hydrates from URL and falls back to All on invalid values', async () => {
    mockApi(5)
    const { unmount } = renderPage('/?test_result=passed')
    await waitFor(() => expect(requests.at(-1)?.get('test_result')).toBe('passed'))
    expect(screen.getByRole('combobox', { name: 'Test result filter' })).toHaveTextContent('Results: Passed')
    unmount()

    mockApi(5)
    renderPage('/?test_result=bogus')
    await waitFor(() => expect(requests.length).toBeGreaterThan(0))
    expect(requests.at(-1)?.get('test_result')).toBeNull()
    expect(screen.getByRole('combobox', { name: 'Test result filter' })).toHaveTextContent('Results: All')
  })

  it('clears test_result on Clear filters and restores it when applying a preset', async () => {
    const failingPreset = {
      id: 10,
      name: 'Failing jobs',
      page: 'dashboard',
      scope: 'user',
      filters: { test_result: 'has_failures' },
      created_at: '2026-01-01T00:00:00',
      updated_at: '2026-01-01T00:00:00',
    }
    mockApi(5)
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) =>
      path.startsWith('/api/user/filter-presets') ? Promise.resolve([failingPreset]) : fallback(path),
    )

    renderPage('/?test_result=has_failures')
    await waitFor(() => expect(requests.at(-1)?.get('test_result')).toBe('has_failures'))

    await userEvent.click(screen.getByRole('button', { name: 'Clear filters' }))
    expect(screen.getByTestId('location-probe').textContent).toBe('/')
    expect(screen.getByRole('combobox', { name: 'Test result filter' })).toHaveTextContent('Results: All')
    await waitFor(() => expect(requests.at(-1)?.get('test_result')).toBeNull())

    await userEvent.click(screen.getByTestId('filter-presets-trigger'))
    await userEvent.click(screen.getByTestId('filter-preset-10'))

    await waitFor(() => expect(requests.at(-1)?.get('test_result')).toBe('has_failures'))
    expect(screen.getByTestId('location-probe').textContent).toBe('/?test_result=has_failures')
    expect(screen.getByRole('combobox', { name: 'Test result filter' })).toHaveTextContent('Results: Has failures')
  })
})

describe('DashboardPage URL state persistence (page, per_page, view)', () => {
  it('preserves ?page=3 on reload while initial fetchJobs is still loading', async () => {
    let resolveJobs!: (val: { jobs: unknown[]; total: number }) => void
    const pendingJobs = new Promise<{ jobs: unknown[]; total: number }>((resolve) => {
      resolveJobs = resolve
    })
    apiGet.mockImplementation((path: string) => {
      if (path === '/api/dashboard/submitters') return Promise.resolve({ submitters: [] })
      if (path.startsWith('/api/dashboard/filtered')) return pendingJobs
      return Promise.resolve([])
    })

    renderPage('/?page=3')

    // While loading is true, ?page=3 must NOT be wiped back to 1
    expect(screen.getByTestId('location-probe').textContent).toBe('/?page=3')

    resolveJobs({
      jobs: [job({ job_id: 'job-41', job_name: 'job-41' })],
      total: 60,
    })

    await waitFor(() => expect(screen.getByText('3 / 3')).toBeInTheDocument())
    expect(screen.getByTestId('location-probe').textContent).toBe('/?page=3')
  })

  it('preserves non-1 page across Back/Forward between different filtered pages', async () => {
    mockApi(60)
    renderPage('/', ['/?team=a&page=2', '/?team=b&page=3'])

    await waitFor(() => expect(screen.getByText('3 / 3')).toBeInTheDocument())
    expect(screen.getByTestId('location-probe').textContent).toBe('/?team=b&page=3')

    await userEvent.click(screen.getByRole('button', { name: 'Go back' }))

    await waitFor(() => {
      expect(screen.getByTestId('location-probe').textContent).toBe('/?team=a&page=2')
      expect(screen.getByText('2 / 3')).toBeInTheDocument()
    })
  })

  it('persists view=grouped and per_page allowlist [10, 20, 50] and resets page on filter/per_page change', async () => {
    mockApi(60)
    renderPage('/?page=2&per_page=100&view=invalid')

    // Invalid per_page=100 and view=invalid fall back to 20 and flat; page=2 stays valid (total=60 -> 3 pages)
    await waitFor(() => {
      expect(requests.at(-1)?.get('limit')).toBe('20')
      expect(requests.at(-1)?.get('offset')).toBe('20')
    })

    // Switch to grouped view
    await userEvent.click(screen.getByRole('button', { name: 'Grouped by job view' }))
    expect(screen.getByTestId('location-probe').textContent).toContain('view=grouped')

    // Switch per_page to 50 -> writes per_page=50 and resets page atomically
    await userEvent.click(screen.getByRole('combobox', { name: 'Rows per page' }))
    await userEvent.click(screen.getByRole('option', { name: '50' }))
    await waitFor(() => {
      const params = new URLSearchParams(
        screen.getByTestId('location-probe').textContent?.split('?')[1] ?? '',
      )
      expect(params.get('per_page')).toBe('50')
      expect(params.get('page')).toBeNull()
      expect(params.get('view')).toBe('grouped')
    })
  })

  it('falls back to page 1 on oversized tampered ?page=', async () => {
    mockApi(60)
    renderPage('/?page=999999999999999999999999')

    await waitFor(() => {
      expect(requests.at(-1)?.get('offset')).toBe('0')
    })
  })

  it('does not clamp a valid page-only Back navigation using a stale smaller total from the prior page', async () => {
    let callCount = 0
    let resolvePage2!: (v: { jobs: unknown[]; total: number }) => void
    apiGet.mockImplementation((path: string) => {
      if (path === '/api/dashboard/submitters') return Promise.resolve({ submitters: [] })
      if (path.startsWith('/api/dashboard/filtered')) {
        callCount += 1
        if (callCount === 1) {
          // First page had only 10 jobs
          return Promise.resolve({ jobs: [job({ job_id: 'job-1', job_name: 'job-1' })], total: 10 })
        }
        // Page 2 is now valid because result set grew to 40 jobs
        return new Promise((resolve) => { resolvePage2 = resolve })
      }
      return Promise.resolve([])
    })

    renderPage('/', ['/?team=a&page=2', '/?team=a'])
    await waitFor(() => expect(screen.getByText('10 analysis runs')).toBeInTheDocument())

    // Go back to /?team=a&page=2 (same filters, different page) while page 2 fetch is still pending
    await userEvent.click(screen.getByRole('button', { name: 'Go back' }))
    expect(screen.getByTestId('location-probe').textContent).toBe('/?team=a&page=2')

    resolvePage2({ jobs: [job({ job_id: 'job-21', job_name: 'job-21' })], total: 40 })
    await waitFor(() => expect(screen.getByText('2 / 2')).toBeInTheDocument())
    expect(screen.getByTestId('location-probe').textContent).toBe('/?team=a&page=2')
  })

  it('invalidates fetchedPageKey when starting a new fetch after clamping so returning to that page waits for fresh total', async () => {
    let callCount = 0
    let resolveFallback!: (v: { jobs: unknown[]; total: number }) => void
    let resolveReturn!: (v: { jobs: unknown[]; total: number }) => void
    apiGet.mockImplementation((path: string) => {
      if (path === '/api/dashboard/submitters') return Promise.resolve({ submitters: [] })
      if (path.startsWith('/api/dashboard/filtered')) {
        callCount += 1
        if (callCount === 1) {
          // Initial ?page=2 sees only 10 jobs -> triggers clamp to page 1
          return Promise.resolve({ jobs: [], total: 10 })
        }
        if (callCount === 2) {
          // Clamped page 1 fetch stays pending
          return new Promise((resolve) => { resolveFallback = resolve })
        }
        // Returning to ?page=2 stays pending until server confirms 40 jobs
        return new Promise((resolve) => { resolveReturn = resolve })
      }
      return Promise.resolve([])
    })

    renderPage('/', ['/?page=2', '/?page=2'])
    // First visit clamps to / and starts fallback fetch
    await waitFor(() => expect(screen.getByTestId('location-probe').textContent).toBe('/'))

    // Before fallback completes, go back to earlier history entry /?page=2
    await userEvent.click(screen.getByRole('button', { name: 'Go back' }))
    expect(screen.getByTestId('location-probe').textContent).toBe('/?page=2')

    // Fresh response confirms page 2 is now valid
    resolveFallback({ jobs: [job()], total: 10 })
    resolveReturn({ jobs: [job({ job_id: 'job-21', job_name: 'job-21' })], total: 40 })
    await waitFor(() => expect(screen.getByText('2 / 2')).toBeInTheDocument())
    expect(screen.getByTestId('location-probe').textContent).toBe('/?page=2')
  })

  it('renders separate display_name and stable job_name while grouping by stable job_name (#759)', async () => {
    const runs = [
      job({
        job_id: 'j-310',
        job_name: 'cli-suite',
        display_name: 'cli-suite-8.3.3-ga-direct',
        build_number: 310,
      }),
      job({
        job_id: 'j-311',
        job_name: 'cli-suite',
        display_name: 'cli-suite-8.3.4-stage-indirect',
        build_number: 311,
      }),
    ]
    apiGet.mockImplementation((path: string) => {
      if (path === '/api/dashboard/submitters') return Promise.resolve({ submitters: [] })
      if (path.startsWith('/api/dashboard/filtered')) return Promise.resolve({ jobs: runs, total: 2 })
      return Promise.resolve([])
    })

    renderPage('/', ['/?view=flat'])
    expect(await screen.findByRole('link', { name: 'Open cli-suite-8.3.3-ga-direct #310' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open cli-suite-8.3.4-stage-indirect #311' })).toBeInTheDocument()
    expect(screen.getAllByText('cli-suite')).toHaveLength(2)

    // Switch to grouped view: both runs stay grouped under stable job_name 'cli-suite'.
    cleanup()
    renderPage('/', ['/?view=grouped'])
    const groupBtn = await screen.findByRole('button', { name: /cli-suite.*2 runs/i })
    await userEvent.click(groupBtn)
    expect(await screen.findByRole('link', { name: 'Open cli-suite-8.3.3-ga-direct #310' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open cli-suite-8.3.4-stage-indirect #311' })).toBeInTheDocument()
  })

  it('renders distinct per-analysis version and label badges for runs sharing a job_name (#801)', async () => {
    const runs = [
      job({
        job_id: 'run-113',
        job_name: 'mta-ops-cli-tests',
        build_number: 113,
        metadata: {
          job_name: 'mta-ops-cli-tests',
          team: 'mta',
          tier: 't1',
          version: '8.2.4',
          labels: ['mta-8.2.4', 'repo-stage'],
        },
      }),
      job({
        job_id: 'run-115',
        job_name: 'mta-ops-cli-tests',
        build_number: 115,
        metadata: {
          job_name: 'mta-ops-cli-tests',
          team: 'mta',
          tier: 't1',
          version: '8.3.4',
          labels: ['mta-8.3.4', 'repo-ga'],
        },
      }),
    ]
    apiGet.mockImplementation((path: string) => {
      if (path === '/api/filters/metadata-options') {
        return Promise.resolve({
          teams: ['mta'],
          tiers: ['t1'],
          versions: ['8.2.4', '8.3.4'],
          labels: ['mta-8.2.4', 'mta-8.3.4', 'repo-ga', 'repo-stage'],
        })
      }
      if (path === '/api/dashboard/submitters') return Promise.resolve({ submitters: [] })
      if (path.startsWith('/api/dashboard/filtered')) return Promise.resolve({ jobs: runs, total: 2 })
      return Promise.resolve([])
    })

    renderPage('/', ['/?view=flat'])
    const row113 = (await screen.findByRole('link', { name: 'Open mta-ops-cli-tests #113' })).closest('tr')!
    const row115 = screen.getByRole('link', { name: 'Open mta-ops-cli-tests #115' }).closest('tr')!

    expect(within(row113).getByText('8.2.4')).toBeInTheDocument()
    expect(within(row113).getByText('repo-stage')).toBeInTheDocument()
    expect(within(row113).queryByText('8.3.4')).not.toBeInTheDocument()
    expect(within(row113).queryByText('repo-ga')).not.toBeInTheDocument()

    expect(within(row115).getByText('8.3.4')).toBeInTheDocument()
    expect(within(row115).getByText('repo-ga')).toBeInTheDocument()
    expect(within(row115).queryByText('8.2.4')).not.toBeInTheDocument()
    expect(within(row115).queryByText('repo-stage')).not.toBeInTheDocument()
  })
})
