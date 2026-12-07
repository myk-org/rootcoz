import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { HistoryPage } from '../HistoryPage'

const mockApiGet = vi.fn()

vi.mock('@/lib/api', () => ({
  api: {
    get: (...args: unknown[]) => mockApiGet(...args),
  },
}))

HTMLElement.prototype.hasPointerCapture = () => false
HTMLElement.prototype.setPointerCapture = () => {}
HTMLElement.prototype.releasePointerCapture = () => {}
HTMLElement.prototype.scrollIntoView = () => {}

function LocationProbe() {
  const location = useLocation()
  const navigate = useNavigate()
  return (
    <>
      <div data-testid="loc">{location.pathname}{location.search}</div>
      <button type="button" onClick={() => navigate(-1)}>Go back</button>
    </>
  )
}

function renderHistory(entry: string | string[] = '/history') {
  const entries = Array.isArray(entry) ? entry : [entry]
  return render(
    <MemoryRouter initialEntries={entries}>
      <Routes>
        <Route
          path="/history"
          element={
            <>
              <HistoryPage />
              <LocationProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  )
}

describe('HistoryPage URL state persistence', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    sessionStorage.clear()
    mockApiGet.mockResolvedValue({
      failures: [
        {
          id: 1,
          job_id: 'job-1',
          job_name: 'ci-job',
          test_name: 'tests.test_login',
          classification: 'PRODUCT BUG',
          analyzed_at: '2025-01-15T10:00:00Z',
        },
      ],
      total: 120,
    })
  })

  it('hydrates search, classification, date range, and page from URL params', async () => {
    renderHistory(
      '/history?search=login&classification=PRODUCT+BUG&date_from=2025-01-01&date_to=2025-01-31&page=2',
    )

    await waitFor(() => {
      const url = String(mockApiGet.mock.calls[0]?.[0] ?? '')
      expect(url).toContain('search=login')
      expect(url).toContain('classification=PRODUCT+BUG')
      expect(url).toContain('from=2025-01-01')
      expect(url).toContain('to=2025-01-31')
      expect(url).toContain('offset=50')
      expect(url).toContain('limit=50')
    })

    expect(screen.getByPlaceholderText('Search test names...')).toHaveValue('login')
    expect(screen.getByText('2 / 3')).toBeInTheDocument()
  })

  it('falls back safely on invalid classification, dates, and oversized page', async () => {
    renderHistory(
      '/history?classification=BOGUS&date_from=2025-99-99&date_to=2025-02-30&page=999999999999999999999999',
    )

    await waitFor(() => {
      const url = String(mockApiGet.mock.calls[0]?.[0] ?? '')
      expect(url).toBe('/history/failures?limit=50&offset=0')
    })
  })

  it('writes classification, search, and page updates to URL and resets page when filter changes', async () => {
    renderHistory('/history?page=2')
    await waitFor(() => expect(screen.getByText('2 / 3')).toBeInTheDocument())

    // Change classification -> resets page atomically
    fireEvent.click(screen.getByRole('combobox'))
    fireEvent.click(screen.getByRole('option', { name: 'PRODUCT BUG' }))

    await waitFor(() => {
      expect(screen.getByTestId('loc').textContent).toBe('/history?classification=PRODUCT+BUG')
    })

    // Navigate to page 2
    fireEvent.click(screen.getByRole('button', { name: /Next/i }))
    await waitFor(() => {
      expect(screen.getByTestId('loc').textContent).toBe('/history?classification=PRODUCT+BUG&page=2')
    })

    // Typing search debounces and clears page back to 1
    fireEvent.change(screen.getByPlaceholderText('Search test names...'), {
      target: { value: 'timeout' },
    })
    await act(async () => {
      await new Promise((r) => setTimeout(r, 350))
    })

    await waitFor(() => {
      const params = new URLSearchParams(screen.getByTestId('loc').textContent?.split('?')[1] ?? '')
      expect(params.get('search')).toBe('timeout')
      expect(params.get('classification')).toBe('PRODUCT BUG')
      expect(params.get('page')).toBeNull()
    })
  })

  it('clamps stale ?page= links when rows exist on earlier pages and restores state on Back navigation', async () => {
    mockApiGet.mockImplementation((url: string) => {
      const offset = new URL(url, 'http://localhost').searchParams.get('offset')
      return Promise.resolve({
        failures: offset === '0'
          ? [
              {
                id: 1,
                job_id: 'job-1',
                job_name: 'ci-job',
                test_name: 'tests.surviving_row',
                classification: 'PRODUCT BUG',
                analyzed_at: '2025-01-15T10:00:00Z',
              },
            ]
          : [],
        total: 1,
      })
    })

    const { unmount } = renderHistory('/history?page=3')
    await waitFor(() => {
      expect(screen.getByTestId('loc').textContent).toBe('/history')
      expect(screen.getByText('tests.surviving_row')).toBeInTheDocument()
    })
    unmount()

    mockApiGet.mockClear()
    renderHistory([
      '/history?search=alpha&classification=PRODUCT+BUG',
      '/history?search=beta',
    ])
    await waitFor(() => expect(screen.getByPlaceholderText('Search test names...')).toHaveValue('beta'))

    fireEvent.click(screen.getByRole('button', { name: 'Go back' }))
    await waitFor(() => {
      expect(screen.getByPlaceholderText('Search test names...')).toHaveValue('alpha')
      expect(screen.getByTestId('loc').textContent).toBe('/history?search=alpha&classification=PRODUCT+BUG')
    })
  })
})
