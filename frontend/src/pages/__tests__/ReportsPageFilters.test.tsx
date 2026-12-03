import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { ReportsPage } from '@/pages/ReportsPage'

const apiGet = vi.fn()
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return { ...actual, api: { get: (...args: unknown[]) => apiGet(...args) } }
})

vi.mock('@/lib/auth', () => ({
  useAuth: () => ({
    username: 'alice',
    role: 'admin',
    isAdmin: true,
    isOperator: true,
    isViewer: false,
    canViewReports: true,
  }),
}))

// Radix Select opens through pointer capture, which jsdom lacks.
HTMLElement.prototype.hasPointerCapture = () => false
HTMLElement.prototype.setPointerCapture = () => {}
HTMLElement.prototype.releasePointerCapture = () => {}
HTMLElement.prototype.scrollIntoView = () => {}

/** The reports requests this page made, in order. */
const reportRequests: URLSearchParams[] = []

function mockApi() {
  reportRequests.length = 0
  apiGet.mockImplementation((path: string) => {
    if (path === '/api/jobs/metadata') return Promise.resolve([])
    if (path === '/api/dashboard/submitters') {
      return Promise.resolve({ submitters: ['alice', 'yuval'] })
    }
    if (path.startsWith('/api/user/filter-presets')) return Promise.resolve([])
    if (path.startsWith('/api/reports/totals')) {
      reportRequests.push(new URLSearchParams(path.split('?')[1] ?? ''))
      return Promise.resolve({
        total_jobs: 0,
        total_failures: 0,
        total_reviewed: 0,
        total_details: 0,
        jobs: [],
      })
    }
    return Promise.resolve([])
  })
}

function LocationProbe() {
  const location = useLocation()
  return <div data-testid="location-probe">{location.pathname}{location.search}</div>
}

function renderReports(route = '/reports') {
  return render(
    <MemoryRouter initialEntries={[route]}>
      <Routes>
        <Route
          path="/reports"
          element={
            <>
              <ReportsPage />
              <LocationProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  )
}

describe('ReportsPage filters', () => {
  beforeEach(() => {
    mockApi()
  })
  afterEach(() => {
    apiGet.mockReset()
  })

  it('renders the submitter and analysis-state filters next to the others', async () => {
    renderReports()

    expect(await screen.findByRole('combobox', { name: 'Add Submitted by' })).toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: 'Mode filter' })).toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: 'Test result filter' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'All statuses' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Date range filter' })).toBeInTheDocument()
  })

  it('writes the canonical date keys and sends them', async () => {
    // An old bookmark still carries from/to; the page reads them and then
    // writes the canonical pair the dashboard uses.
    renderReports('/reports?from=2026-01-01&to=2026-02-01')

    await waitFor(() =>
      expect(screen.getByTestId('location-probe').textContent).toBe(
        '/reports?date_from=2026-01-01&date_to=2026-02-01',
      ),
    )
    await waitFor(() =>
      expect(reportRequests.at(-1)?.get('date_from')).toBe('2026-01-01'),
    )
    expect(reportRequests.at(-1)?.get('date_to')).toBe('2026-02-01')
    expect(reportRequests.at(-1)?.get('from')).toBeNull()
  })

  it('writes a picked submitter into the URL and the request', async () => {
    renderReports()
    await waitFor(() => expect(reportRequests.length).toBeGreaterThan(0))

    await userEvent.click(screen.getByRole('combobox', { name: 'Add Submitted by' }))
    await userEvent.click(await screen.findByRole('option', { name: 'yuval' }))

    await waitFor(() => expect(reportRequests.at(-1)?.getAll('submitted_by')).toEqual(['yuval']))
    expect(screen.getByTestId('location-probe').textContent).toContain('submitted_by=yuval')
  })

  it('writes the analysis state into the URL and the request', async () => {
    renderReports()
    await waitFor(() => expect(reportRequests.length).toBeGreaterThan(0))

    await userEvent.click(screen.getByRole('combobox', { name: 'Mode filter' }))
    await userEvent.click(await screen.findByRole('option', { name: 'Submitted' }))

    await waitFor(() => expect(reportRequests.at(-1)?.get('analysis_state')).toBe('submitted'))
    expect(screen.getByTestId('location-probe').textContent).toContain('analysis_state=submitted')
  })

  it('folds a shared link onto the server spelling, so one name is one pick', async () => {
    // The link was written with a different case; the endpoint matches
    // case-insensitively, so two chips here would be one filter twice.
    renderReports('/reports?submitted_by=ALICE')

    await waitFor(() => expect(reportRequests.at(-1)?.getAll('submitted_by')).toEqual(['alice']))
    expect(screen.getByRole('button', { name: 'Remove alice' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Remove ALICE' })).toBeNull()
  })

  it('drops a submitter the endpoint would reject instead of failing the request', async () => {
    // Over the 64-character cap the reports endpoint answers 400: the shared
    // normalizer bounds the value here instead of shipping a broken request.
    const tooLong = 'a'.repeat(65)
    renderReports(`/reports?submitted_by=${tooLong}`)

    await waitFor(() => expect(reportRequests.length).toBeGreaterThan(0))
    expect(reportRequests.at(-1)?.getAll('submitted_by')).toEqual([])
  })

  it('narrows the report by failing test name, like the dashboard', async () => {
    renderReports('/reports?test_name=needle&test_name_mode=exact')

    await waitFor(() => expect(reportRequests.at(-1)?.get('test_name')).toBe('needle'))
    expect(reportRequests.at(-1)?.get('test_name_mode')).toBe('exact')
    // The pick is visible, not applied behind the user's back.
    expect(screen.getByRole('combobox', { name: 'Select Test name' })).toHaveTextContent('needle')
  })

  it('honours a link that already carries both new filters', async () => {
    renderReports('/reports?submitted_by=yuval&analysis_state=analyzed')

    await waitFor(() => expect(reportRequests.length).toBeGreaterThan(0))
    const sent = reportRequests.at(-1)
    expect(sent?.getAll('submitted_by')).toEqual(['yuval'])
    expect(sent?.get('analysis_state')).toBe('analyzed')
    // The picks are visible, not just applied behind the user's back.
    expect(screen.getByRole('button', { name: 'Remove yuval' })).toBeInTheDocument()
    expect(screen.getByText('Mode: Analyzed')).toBeInTheDocument()
  })

  it('keeps search in URL and presets without sending search to the reports API', async () => {
    const presetWithoutSearch = {
      id: 1,
      name: 'Storage only',
      page: 'reports',
      scope: 'user',
      filters: { team: ['storage'] },
      created_at: '2026-01-01T00:00:00',
      updated_at: '2026-01-01T00:00:00',
    }
    const presetWithSearch = {
      id: 2,
      name: 'Virt search',
      page: 'reports',
      scope: 'user',
      filters: { search: 'virt', team: ['storage'] },
      created_at: '2026-01-02T00:00:00',
      updated_at: '2026-01-02T00:00:00',
    }
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) =>
      path.startsWith('/api/user/filter-presets')
        ? Promise.resolve([presetWithoutSearch, presetWithSearch])
        : fallback(path),
    )

    renderReports('/reports?search=kubevirt')
    const input = screen.getByPlaceholderText('Filter reports...')
    expect(input).toHaveValue('kubevirt')
    await waitFor(() => expect(reportRequests.length).toBeGreaterThan(0))
    expect(reportRequests.at(-1)?.get('search')).toBeNull()
    expect(screen.getByTestId('location-probe').textContent).toBe('/reports?search=kubevirt')

    // Applying a preset without search clears search from input and URL
    await userEvent.click(screen.getByTestId('filter-presets-trigger'))
    await userEvent.click(screen.getByTestId('filter-preset-1'))
    await waitFor(() => expect(input).toHaveValue(''))
    await waitFor(() =>
      expect(screen.getByTestId('location-probe').textContent).toBe('/reports?team=storage'),
    )
    expect(reportRequests.at(-1)?.get('search')).toBeNull()

    // Applying a preset with search restores search in input and URL, still omitted from API
    await userEvent.click(screen.getByTestId('filter-presets-trigger'))
    await userEvent.click(screen.getByTestId('filter-preset-2'))
    await waitFor(() => expect(input).toHaveValue('virt'))
    await waitFor(() => {
      const sp = new URLSearchParams(screen.getByTestId('location-probe').textContent?.split('?')[1] ?? '')
      expect(sp.get('search')).toBe('virt')
      expect(sp.getAll('team')).toEqual(['storage'])
    })
    expect(reportRequests.at(-1)?.get('search')).toBeNull()
  })

  it('shows Clear filters and inline clear for search-only state on reports and clears both', async () => {
    renderReports('/reports?search=kubevirt')
    const input = screen.getByPlaceholderText('Filter reports...')
    expect(input).toHaveValue('kubevirt')

    expect(screen.getByRole('button', { name: 'Clear search' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Clear filters' })).toBeInTheDocument()

    // Inline clear resets search and hides both buttons
    await userEvent.click(screen.getByRole('button', { name: 'Clear search' }))
    expect(input).toHaveValue('')
    await waitFor(() =>
      expect(screen.getByTestId('location-probe').textContent).toBe('/reports'),
    )
    expect(screen.queryByRole('button', { name: 'Clear search' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull()

    // Typing again shows Clear filters; clicking Clear filters resets input and URL
    await userEvent.type(input, 'storage')
    expect(screen.getByRole('button', { name: 'Clear filters' })).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Clear filters' }))
    expect(input).toHaveValue('')
    await waitFor(() =>
      expect(screen.getByTestId('location-probe').textContent).toBe('/reports'),
    )
    expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull()
  })

  it('shows Clear filters for date-only state on reports and clears date range and request', async () => {
    renderReports('/reports?date_from=2026-11-01&date_to=2026-11-10')
    await waitFor(() =>
      expect(reportRequests.at(-1)?.get('date_from')).toBe('2026-11-01'),
    )
    expect(reportRequests.at(-1)?.get('date_to')).toBe('2026-11-10')

    const clearAllBtn = screen.getByRole('button', { name: 'Clear filters' })
    expect(clearAllBtn).toBeInTheDocument()

    await userEvent.click(clearAllBtn)

    await waitFor(() =>
      expect(screen.getByTestId('location-probe').textContent).toBe('/reports'),
    )
    await waitFor(() => {
      const last = reportRequests.at(-1)
      expect(last?.get('date_from')).toBeNull()
      expect(last?.get('date_to')).toBeNull()
    })
    expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull()
  })

  it('clears all filters on reports while preserving the active report tab', async () => {
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) => {
      if (path.startsWith('/api/reports/classification-overrides')) {
        reportRequests.push(new URLSearchParams(path.split('?')[1] ?? ''))
        return Promise.resolve({
          total: 0,
          total_reviewed: 0,
          ai_correct: 0,
          ai_accuracy_pct: 100,
          groups: [],
          details: [],
        })
      }
      return fallback(path)
    })

    renderReports('/reports?report=classification-overrides&search=virt&date_from=2026-11-01&team=storage&test_name=test_x')
    await waitFor(() => expect(reportRequests.at(-1)?.get('date_from')).toBe('2026-11-01'))

    await userEvent.click(screen.getByRole('button', { name: 'Clear filters' }))

    expect(screen.getByPlaceholderText('Filter reports...')).toHaveValue('')
    await waitFor(() =>
      expect(screen.getByTestId('location-probe').textContent).toBe('/reports?report=classification-overrides'),
    )
    await waitFor(() => {
      const last = reportRequests.at(-1)
      expect(last?.get('date_from')).toBeNull()
      expect(last?.get('team')).toBeNull()
      expect(last?.get('test_name')).toBeNull()
    })
    expect(screen.queryByRole('button', { name: 'Clear filters' })).toBeNull()
  })

  it('writes test_result into URL and /api/reports/* requests across tabs, hydrates from URL, clears, and applies presets', async () => {
    const presetWithTestResult = {
      id: 7,
      name: 'Passed runs',
      page: 'reports',
      scope: 'user',
      filters: { test_result: 'passed' },
      created_at: '2026-01-01T00:00:00',
      updated_at: '2026-01-01T00:00:00',
    }
    const fallback = apiGet.getMockImplementation()!
    const allReportPaths: string[] = []
    apiGet.mockImplementation((path: string) => {
      if (path.startsWith('/api/user/filter-presets')) {
        return Promise.resolve([presetWithTestResult])
      }
      if (path.startsWith('/api/reports/classification-overrides')) {
        allReportPaths.push(path)
        reportRequests.push(new URLSearchParams(path.split('?')[1] ?? ''))
        return Promise.resolve({
          total: 0,
          total_reviewed: 0,
          ai_correct: 0,
          ai_accuracy_pct: 100,
          groups: [],
          details: [],
        })
      }
      if (path.startsWith('/api/reports/issues-created')) {
        allReportPaths.push(path)
        reportRequests.push(new URLSearchParams(path.split('?')[1] ?? ''))
        return Promise.resolve({ total: 0, github_total: 0, jira_total: 0, issues: [] })
      }
      if (path.startsWith('/api/reports/totals')) {
        allReportPaths.push(path)
      }
      return fallback(path)
    })

    // URL hydration
    renderReports('/reports?test_result=has_failures')
    await waitFor(() => expect(reportRequests.at(-1)?.get('test_result')).toBe('has_failures'))
    const trigger = screen.getByRole('combobox', { name: 'Test result filter' })
    expect(trigger).toHaveTextContent('Results: Has failures')

    // Switching tabs forwards test_result to overrides and issues endpoints
    await userEvent.click(screen.getByRole('button', { name: 'Classification Overrides' }))
    await waitFor(() =>
      expect(allReportPaths.at(-1)).toBe('/api/reports/classification-overrides?test_result=has_failures'),
    )
    await userEvent.click(screen.getByRole('button', { name: 'Issues Created' }))
    await waitFor(() =>
      expect(allReportPaths.at(-1)).toBe('/api/reports/issues-created?test_result=has_failures'),
    )

    // Combobox selection updates URL and request
    await userEvent.click(trigger)
    await userEvent.click(await screen.findByRole('option', { name: 'No failures' }))
    await waitFor(() => expect(reportRequests.at(-1)?.get('test_result')).toBe('no_failures'))
    expect(screen.getByTestId('location-probe').textContent).toContain('test_result=no_failures')

    // Clear filters removes test_result from URL and request
    await userEvent.click(screen.getByRole('button', { name: 'Clear filters' }))
    await waitFor(() => expect(reportRequests.at(-1)?.get('test_result')).toBeNull())
    expect(trigger).toHaveTextContent('Results: All')
    expect(screen.getByTestId('location-probe').textContent).not.toContain('test_result')

    // Preset apply restores test_result in URL, trigger, and request
    await userEvent.click(screen.getByTestId('filter-presets-trigger'))
    await userEvent.click(screen.getByTestId('filter-preset-7'))
    await waitFor(() => expect(reportRequests.at(-1)?.get('test_result')).toBe('passed'))
    expect(trigger).toHaveTextContent('Results: Passed')
    expect(screen.getByTestId('location-probe').textContent).toContain('test_result=passed')
  })

  it('renders Test Results with passed, skipped, and failure counts in Job Details', async () => {
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) => {
      if (path.startsWith('/api/reports/totals')) {
        reportRequests.push(new URLSearchParams(path.split('?')[1] ?? ''))
        return Promise.resolve({
          total_jobs: 4,
          total_failures: 2,
          total_reviewed: 1,
          total_details: 4,
          jobs: [
            {
              job_id: 'j-passed',
              job_name: 'suite-passed',
              build_number: 101,
              failure_count: 0,
              passed_count: 3,
              reviewed_count: 0,
              created_at: '2026-03-01 10:00:00',
            },
            {
              job_id: 'j-mixed',
              job_name: 'suite-mixed',
              build_number: 102,
              failure_count: 2,
              passed_count: 5,
              reviewed_count: 1,
              created_at: '2026-03-01 11:00:00',
            },
            {
              job_id: 'j-skipped',
              job_name: 'suite-skipped',
              build_number: 103,
              failure_count: 0,
              passed_count: 0,
              skipped_count: 4,
              reviewed_count: 0,
              created_at: '2026-03-01 11:30:00',
            },
            {
              job_id: 'j-empty',
              job_name: 'suite-empty',
              build_number: 104,
              failure_count: 0,
              passed_count: 0,
              skipped_count: 0,
              reviewed_count: 0,
              created_at: '2026-03-01 12:00:00',
            },
          ],
        })
      }
      return fallback(path)
    })

    renderReports('/reports?test_result=passed')

    const header = await screen.findByRole('columnheader', { name: 'Test Results' })
    expect(header).toBeInTheDocument()
    expect(screen.queryByRole('columnheader', { name: 'Failures' })).toBeNull()

    const rows = screen.getAllByRole('row').slice(1)
    expect(rows).toHaveLength(4)

    // Passed-only row shows passed count (3) with signal-green token
    const passedRow = rows[0]
    expect(within(passedRow).getByText('suite-passed')).toBeInTheDocument()
    const passedBadge = within(passedRow).getByText('3')
    expect(passedBadge).toHaveClass('text-signal-green')

    // Mixed row shows both failure count (2) and passed count (5)
    const mixedRow = rows[1]
    expect(within(mixedRow).getByText('suite-mixed')).toBeInTheDocument()
    expect(within(mixedRow).getByText('2')).toHaveClass('text-signal-red')
    expect(within(mixedRow).getByText('5')).toHaveClass('text-signal-green')

    // Skipped-only row shows skipped count (4) with signal-orange token instead of placeholder
    const skippedRow = rows[2]
    expect(within(skippedRow).getByText('suite-skipped')).toBeInTheDocument()
    expect(within(skippedRow).getByText('4')).toHaveClass('text-signal-orange')
    expect(within(skippedRow).queryByText('—')).toBeNull()

    // Zero-test row renders em-dash placeholder
    const emptyRow = rows[3]
    expect(within(emptyRow).getByText('suite-empty')).toBeInTheDocument()
    expect(within(emptyRow).getByText('—')).toBeInTheDocument()
  })

  it('renders human AI accuracy, error-group accuracy, and auto-reviewed breakdown cards on Classification Overrides tab', async () => {
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) => {
      if (path.startsWith('/api/reports/classification-overrides')) {
        return Promise.resolve({
          total: 4,
          total_reviewed: 12,
          ai_correct: 8,
          ai_accuracy_pct: 66.7,
          human_reviewed: 7,
          auto_reviewed: 3,
          human_ai_accuracy_pct: 42.9,
          reviewed_groups: 4,
          overridden_groups: 1,
          group_accuracy_pct: 75,
          groups: [],
          details: [],
        })
      }
      return fallback(path)
    })

    renderReports('/reports?report=classification-overrides')

    const humanAccCard = await screen.findByTestId('stat-human-ai-accuracy')
    expect(within(humanAccCard).getByText('Human AI Accuracy')).toBeInTheDocument()
    expect(within(humanAccCard).getByText('42.9%')).toHaveClass('text-signal-red')
    expect(within(humanAccCard).getByText('7 human-reviewed (by review date)')).toBeInTheDocument()

    const groupAccCard = screen.getByTestId('stat-group-accuracy')
    expect(within(groupAccCard).getByText('Error-Group Accuracy')).toBeInTheDocument()
    expect(within(groupAccCard).getByText('75%')).toHaveClass('text-signal-orange')
    expect(within(groupAccCard).getByText('3/4 groups correct · 1 overridden (by review date)')).toBeInTheDocument()

    const totalOverridesCard = screen.getByTestId('stat-total-overrides')
    expect(within(totalOverridesCard).getByText('Total Overrides')).toBeInTheDocument()
    expect(within(totalOverridesCard).getByText('4')).toHaveClass('text-signal-orange')
    expect(within(totalOverridesCard).getByText('By override date (all axes)')).toBeInTheDocument()

    const humanReviewedCard = screen.getByTestId('stat-human-reviewed')
    expect(within(humanReviewedCard).getByText('Human Reviewed')).toBeInTheDocument()
    expect(within(humanReviewedCard).getByText('7')).toHaveClass('text-text-primary')
    expect(within(humanReviewedCard).getByText('4 unique error groups')).toBeInTheDocument()

    const autoReviewedCard = screen.getByTestId('stat-auto-reviewed')
    expect(within(autoReviewedCard).getByText('Auto-Reviewed')).toBeInTheDocument()
    expect(within(autoReviewedCard).getByText('3')).toHaveClass('text-text-secondary')
    expect(within(autoReviewedCard).getByText('Excluded from accuracy')).toBeInTheDocument()

    const totalReviewedCard = screen.getByTestId('stat-total-reviewed')
    expect(within(totalReviewedCard).getByText('Total Reviewed')).toBeInTheDocument()
    expect(within(totalReviewedCard).getByText('12')).toHaveClass('text-text-primary')
    expect(within(totalReviewedCard).getByText('All reviews (incl. auto & submitted)')).toBeInTheDocument()
  })

  it('applies accuracy tone thresholds (>=80 green, >=60 orange, <60 red) and muted tone when denominator is 0', async () => {
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) => {
      if (path.startsWith('/api/reports/classification-overrides')) {
        return Promise.resolve({
          total: 1,
          total_reviewed: 5,
          ai_correct: 4,
          ai_accuracy_pct: 80,
          human_reviewed: 5,
          auto_reviewed: 0,
          human_ai_accuracy_pct: 80,
          reviewed_groups: 5,
          overridden_groups: 2,
          group_accuracy_pct: 60,
          groups: [],
          details: [],
        })
      }
      return fallback(path)
    })

    const { unmount } = renderReports('/reports?report=classification-overrides')

    const humanGreen = await screen.findByTestId('stat-human-ai-accuracy')
    expect(within(humanGreen).getByText('80%')).toHaveClass('text-signal-green')
    const groupOrange = screen.getByTestId('stat-group-accuracy')
    expect(within(groupOrange).getByText('60%')).toHaveClass('text-signal-orange')
    expect(within(groupOrange).getByText('3/5 groups correct · 2 overridden (by review date)')).toBeInTheDocument()
    unmount()

    // Zero denominator (e.g. submitted-only filter or legacy payload missing optional fields) uses muted text-text-tertiary
    apiGet.mockImplementation((path: string) => {
      if (path.startsWith('/api/reports/classification-overrides')) {
        return Promise.resolve({
          total: 2,
          total_reviewed: 2,
          ai_correct: 0,
          ai_accuracy_pct: 0,
          groups: [],
          details: [],
        })
      }
      return fallback(path)
    })

    renderReports('/reports?report=classification-overrides')

    const zeroHumanCard = await screen.findByTestId('stat-human-ai-accuracy')
    const zeroHumanVal = within(zeroHumanCard).getByText('0%')
    expect(zeroHumanVal).toHaveClass('text-text-tertiary')
    expect(zeroHumanVal).not.toHaveClass('text-signal-red')
    expect(within(zeroHumanCard).getByText('0 human-reviewed (by review date)')).toBeInTheDocument()

    const zeroGroupCard = screen.getByTestId('stat-group-accuracy')
    const zeroGroupVal = within(zeroGroupCard).getByText('0%')
    expect(zeroGroupVal).toHaveClass('text-text-tertiary')
    expect(zeroGroupVal).not.toHaveClass('text-signal-red')
    expect(within(zeroGroupCard).getByText('0/0 groups correct · 0 overridden (by review date)')).toBeInTheDocument()
  })

  it('keeps override-date total separate from review-date group accuracy on cross-day date filters', async () => {
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) => {
      if (path.startsWith('/api/reports/classification-overrides')) {
        return Promise.resolve({
          total: 0,
          total_reviewed: 2,
          ai_correct: 1,
          ai_accuracy_pct: 50,
          human_reviewed: 2,
          auto_reviewed: 0,
          human_ai_accuracy_pct: 50,
          reviewed_groups: 2,
          overridden_groups: 1,
          group_accuracy_pct: 50,
          groups: [],
          details: [],
        })
      }
      return fallback(path)
    })

    renderReports('/reports?report=classification-overrides&date_from=2026-03-02&date_to=2026-03-02')

    const totalOverridesCard = await screen.findByTestId('stat-total-overrides')
    expect(within(totalOverridesCard).getByText('0')).toBeInTheDocument()
    expect(within(totalOverridesCard).getByText('By override date (all axes)')).toBeInTheDocument()
    expect(within(totalOverridesCard).queryByText(/groups overridden/)).toBeNull()

    const groupAccCard = screen.getByTestId('stat-group-accuracy')
    expect(within(groupAccCard).getByText('50%')).toBeInTheDocument()
    expect(within(groupAccCard).getByText('1/2 groups correct · 1 overridden (by review date)')).toBeInTheDocument()
  })
})
