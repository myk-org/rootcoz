import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { TestHistoryPage } from '@/pages/TestHistoryPage'
import { api } from '@/lib/api'
import type { TestHistory } from '@/types'

vi.mock('@/lib/api', () => ({
  api: {
    get: vi.fn(),
  },
}))

const mockedGet = vi.mocked(api.get)

function renderPage(testName = 'tests.storage.TestPVC.test_bind') {
  return render(
    <MemoryRouter initialEntries={[`/history/test/${encodeURIComponent(testName)}`]}>
      <Routes>
        <Route path="/history/test/:testName" element={<TestHistoryPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

function makeHistory(overrides: Partial<TestHistory> = {}): TestHistory {
  return {
    total_runs: 5,
    failures: 1,
    passes: 4,
    skipped: 0,
    failure_rate: 0.2,
    first_seen: '2026-04-01 10:00:00',
    last_seen: '2026-04-05 10:00:00',
    last_classification: 'PRODUCT BUG',
    classifications: {},
    recent_runs: [],
    comments: [],
    consecutive_failures: 1,
    note: 'Pass/fail stats from recorded test runs.',
    ...overrides,
  }
}

describe('TestHistoryPage', () => {
  beforeEach(() => {
    mockedGet.mockReset()
  })

  it('renders Passes stat card with numeric value and hides Skipped when 0', async () => {
    mockedGet.mockResolvedValueOnce(makeHistory({ total_runs: 4, passes: 4, failures: 0, skipped: 0, failure_rate: 0, consecutive_failures: 0 }))
    renderPage()

    await waitFor(() => {
      expect(screen.getByText('Passes')).toBeInTheDocument()
    })
    expect(screen.getByText('0%')).toBeInTheDocument()
    expect(screen.getByText('Passes').nextElementSibling?.textContent).toBe('4')
    expect(screen.getByText('Total Runs').nextElementSibling?.textContent).toBe('4')
    expect(screen.getByText('Failures').nextElementSibling?.textContent).toBe('0')
    expect(screen.getByText('Consecutive').nextElementSibling?.textContent).toBe('0')
    expect(screen.queryByText('Skipped')).not.toBeInTheDocument()
  })

  it('renders N/A for Passes and Failure Rate when passes is null', async () => {
    mockedGet.mockResolvedValueOnce(
      makeHistory({
        total_runs: 3,
        passes: null,
        failures: 3,
        failure_rate: null,
        first_seen: null,
        last_seen: null,
      }),
    )
    renderPage()

    await waitFor(() => {
      expect(screen.getByText('Passes')).toBeInTheDocument()
    })
    expect(screen.getByText('Passes').nextElementSibling?.textContent).toBe('N/A')
    expect(screen.getByText('Failure Rate').nextElementSibling?.textContent).toBe('N/A')
  })

  it('renders Skipped stat card when skipped > 0', async () => {
    mockedGet.mockResolvedValueOnce(makeHistory({ total_runs: 3, passes: 2, failures: 1, skipped: 2, failure_rate: 0.3333 }))
    renderPage()

    await waitFor(() => {
      expect(screen.getByText('Skipped')).toBeInTheDocument()
    })
    expect(screen.getByText('Skipped').nextElementSibling?.textContent).toBe('2')
    expect(screen.getByText('Passes').nextElementSibling?.textContent).toBe('2')
  })
})
