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
    if (path === '/api/filters/metadata-options') {
      return Promise.resolve({ teams: [], tiers: [], versions: [], labels: [] })
    }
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

  it('writes picked submitters and analysis state into the URL and the request', async () => {
    renderReports()
    await waitFor(() => expect(reportRequests.length).toBeGreaterThan(0))

    await userEvent.click(screen.getByRole('combobox', { name: 'Add Submitted by' }))
    await userEvent.click(await screen.findByRole('option', { name: 'yuval' }))
    await waitFor(() => expect(reportRequests.at(-1)?.getAll('submitted_by')).toEqual(['yuval']))
    expect(screen.getByTestId('location-probe').textContent).toContain('submitted_by=yuval')

    await userEvent.click(screen.getByRole('combobox', { name: 'Mode filter' }))
    await userEvent.click(await screen.findByRole('option', { name: 'Submitted' }))
    await waitFor(() => expect(reportRequests.at(-1)?.get('analysis_state')).toBe('submitted'))
    expect(screen.getByTestId('location-probe').textContent).toContain('analysis_state=submitted')
  })

  it('folds a shared submitter link onto the server spelling, so one name is one pick', async () => {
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

    // Passed-only row shows the passed count (3)
    const passedRow = rows[0]
    expect(within(passedRow).getByText('suite-passed')).toBeInTheDocument()
    expect(within(passedRow).getByText('3')).toBeInTheDocument()

    // Mixed row shows both failure count (2) and passed count (5)
    const mixedRow = rows[1]
    expect(within(mixedRow).getByText('suite-mixed')).toBeInTheDocument()
    expect(within(mixedRow).getByText('2')).toBeInTheDocument()
    expect(within(mixedRow).getByText('5')).toBeInTheDocument()

    // Skipped-only row shows the skipped count (4) instead of a placeholder
    const skippedRow = rows[2]
    expect(within(skippedRow).getByText('suite-skipped')).toBeInTheDocument()
    expect(within(skippedRow).getByText('4')).toBeInTheDocument()
    expect(within(skippedRow).queryByText('—')).toBeNull()

    // Zero-test row renders em-dash placeholder
    const emptyRow = rows[3]
    expect(within(emptyRow).getByText('suite-empty')).toBeInTheDocument()
    expect(within(emptyRow).getByText('—')).toBeInTheDocument()
  })

  it('renders GitLab Issues count and distinct badge styling in the Issues Created report', async () => {
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) => {
      if (path.startsWith('/api/reports/issues-created')) {
        return Promise.resolve({
          total: 4,
          github_total: 1,
          gitlab_total: 2,
          jira_total: 1,
          issues: [
            {
              issue_type: 'GitHub Issue',
              title: 'GH flaky test',
              url: 'https://github.com/org/repo/issues/10',
              test_name: 'test_gh',
              job_name: 'job-gh',
              job_id: 'j-gh',
              build_number: 11,
              created_by: 'alice',
              created_at: '2026-04-01 10:00:00',
            },
            {
              issue_type: 'GitLab Issue',
              title: 'GL regression',
              url: 'https://gitlab.example.com/group/proj/-/issues/42',
              test_name: 'test_gl',
              job_name: 'job-gl',
              job_id: 'j-gl',
              build_number: 22,
              created_by: 'bob',
              created_at: '2026-04-02 11:00:00',
            },
            {
              issue_type: 'Jira Bug',
              title: 'PROJ-123 crash',
              url: 'https://jira.example.com/browse/PROJ-123',
              test_name: 'test_jira',
              job_name: 'job-jira',
              job_id: 'j-jira',
              build_number: 33,
              created_by: 'carol',
              created_at: '2026-04-03 12:00:00',
            },
          ],
        })
      }
      return fallback(path)
    })

    renderReports('/reports?report=issues-created')

    const gitlabCard = (await screen.findByText('GitLab Issues')).parentElement!
    expect(within(gitlabCard).getByText('2')).toBeInTheDocument()
    expect(within(screen.getByText('Total Issues').parentElement!).getByText('4')).toBeInTheDocument()
    expect(within(screen.getByText('GitHub Issues').parentElement!).getByText('1')).toBeInTheDocument()
    expect(within(screen.getByText('Jira Tickets').parentElement!).getByText('1')).toBeInTheDocument()

    const ghBadge = screen.getByText('GitHub Issue')
    const glBadge = screen.getByText('GitLab Issue')
    const jiraBadge = screen.getByText('Jira Bug')

    expect(ghBadge).toBeInTheDocument()
    expect(glBadge).toBeInTheDocument()
    expect(jiraBadge).toBeInTheDocument()

    expect(screen.getByRole('link', { name: 'GH flaky test' })).toHaveAttribute(
      'href',
      'https://github.com/org/repo/issues/10',
    )
    expect(screen.getByRole('link', { name: 'GL regression' })).toHaveAttribute(
      'href',
      'https://gitlab.example.com/group/proj/-/issues/42',
    )
    expect(screen.getByRole('link', { name: 'PROJ-123 crash' })).toHaveAttribute(
      'href',
      'https://jira.example.com/browse/PROJ-123',
    )

    expect(glBadge.className).not.toBe(jiraBadge.className)
    expect(glBadge.className).not.toBe(ghBadge.className)
    expect(ghBadge.className).not.toBe(jiraBadge.className)
  })

  it('defaults GitLab Issues count to 0 when gitlab_total is omitted', async () => {
    const fallback = apiGet.getMockImplementation()!
    apiGet.mockImplementation((path: string) => {
      if (path.startsWith('/api/reports/issues-created')) {
        return Promise.resolve({
          total: 1,
          github_total: 1,
          jira_total: 0,
          issues: [],
        })
      }
      return fallback(path)
    })

    renderReports('/reports?report=issues-created')

    const gitlabCard = (await screen.findByText('GitLab Issues')).parentElement!
    expect(within(gitlabCard).getByText('0')).toBeInTheDocument()
  })

})
