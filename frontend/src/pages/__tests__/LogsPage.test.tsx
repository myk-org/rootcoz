import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { LogsPage } from '../LogsPage'

HTMLElement.prototype.hasPointerCapture = () => false
HTMLElement.prototype.setPointerCapture = () => {}
HTMLElement.prototype.releasePointerCapture = () => {}
HTMLElement.prototype.scrollIntoView = () => {}

const createdUrls: string[] = []

class FakeEventSource {
  url: string
  listeners: Record<string, Array<(e: MessageEvent) => void>> = {}
  onopen: (() => void) | null = null
  onerror: (() => void) | null = null
  closed = false

  constructor(url: string) {
    this.url = url
    createdUrls.push(url)
  }

  addEventListener(type: string, cb: (e: MessageEvent) => void) {
    this.listeners[type] ??= []
    this.listeners[type].push(cb)
  }

  close() {
    this.closed = true
  }
}

function LocationProbe() {
  const location = useLocation()
  const navigate = useNavigate()
  return (
    <>
      <div data-testid="loc-search">{location.search}</div>
      <div data-testid="loc-hash">{location.hash}</div>
      <button type="button" onClick={() => navigate(-1)}>Go back</button>
    </>
  )
}

function renderLogs(initialEntries: string[] = ['/admin/logs']) {
  return render(
    <MemoryRouter initialEntries={initialEntries}>
      <Routes>
        <Route
          path="/admin/logs"
          element={
            <>
              <LogsPage />
              <LocationProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  )
}

describe('LogsPage URL state persistence', () => {
  const OriginalEventSource = globalThis.EventSource

  beforeEach(() => {
    createdUrls.length = 0
    vi.stubGlobal('EventSource', FakeEventSource)
  })

  afterEach(() => {
    vi.stubGlobal('EventSource', OriginalEventSource)
  })

  it('renders exact level and initial-lines option lists matching URL allowlists', () => {
    renderLogs(['/admin/logs'])
    const comboboxes = screen.getAllByRole('combobox')

    fireEvent.click(comboboxes[0])
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual([
      'All levels',
      'DEBUG',
      'INFO',
      'WARNING',
      'ERROR',
    ])
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' })

    fireEvent.click(comboboxes[1])
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual([
      'Last 100',
      'Last 500',
      'Last 1000',
      'Last 2000',
    ])
  })

  it('hydrates level, lines, auto_scroll from query and filter from URL fragment (#filter=)', () => {
    renderLogs(['/admin/logs?level=WARNING&lines=1000&auto_scroll=0#filter=timeout'])

    expect(createdUrls[0]).toBe('/api/admin/logs/stream?lines=1000&level=WARNING')
    expect(screen.getByPlaceholderText('Filter logs...')).toHaveValue('timeout')
  })

  it('falls back to defaults on invalid level (e.g. CRITICAL) and lines (e.g. 250)', () => {
    renderLogs(['/admin/logs?level=CRITICAL&lines=250&auto_scroll=bogus'])

    expect(createdUrls[0]).toBe('/api/admin/logs/stream?lines=500')
  })

  it('stores text filter only in URL hash fragment (never query string) and preserves hash across toolbar updates', async () => {
    renderLogs(['/admin/logs'])

    // Typing filter writes #filter=worker to hash only, never to query string
    fireEvent.change(screen.getByPlaceholderText('Filter logs...'), {
      target: { value: 'worker' },
    })
    await act(async () => {
      await new Promise((r) => setTimeout(r, 350))
    })

    await waitFor(() => {
      expect(screen.getByTestId('loc-hash').textContent).toBe('#filter=worker')
      expect(screen.getByTestId('loc-search').textContent).toBe('')
    })

    // Changing level and lines preserves #filter=worker
    const comboboxes = screen.getAllByRole('combobox')
    fireEvent.click(comboboxes[0])
    fireEvent.click(screen.getByRole('option', { name: 'ERROR' }))
    expect(screen.getByTestId('loc-search').textContent).toBe('?level=ERROR')
    expect(screen.getByTestId('loc-hash').textContent).toBe('#filter=worker')

    fireEvent.click(comboboxes[1])
    fireEvent.click(screen.getByRole('option', { name: 'Last 2000' }))
    expect(screen.getByTestId('loc-search').textContent).toBe('?level=ERROR&lines=2000')
    expect(screen.getByTestId('loc-hash').textContent).toBe('#filter=worker')

    // Toggle auto-scroll off -> writes auto_scroll=0 and preserves hash; toggling back omits it
    const buttons = screen.getAllByRole('button')
    fireEvent.click(buttons[0])
    expect(screen.getByTestId('loc-search').textContent).toContain('auto_scroll=0')
    expect(screen.getByTestId('loc-hash').textContent).toBe('#filter=worker')

    fireEvent.click(buttons[0])
    expect(screen.getByTestId('loc-search').textContent).not.toContain('auto_scroll')
    expect(screen.getByTestId('loc-hash').textContent).toBe('#filter=worker')
  })

  it('restores level, lines, and hash filter on browser Back navigation', () => {
    renderLogs([
      '/admin/logs?level=DEBUG&lines=100#filter=first',
      '/admin/logs?level=ERROR&lines=2000#filter=second',
    ])

    expect(createdUrls.at(-1)).toBe('/api/admin/logs/stream?lines=2000&level=ERROR')
    expect(screen.getByPlaceholderText('Filter logs...')).toHaveValue('second')

    fireEvent.click(screen.getByRole('button', { name: 'Go back' }))

    expect(createdUrls.at(-1)).toBe('/api/admin/logs/stream?lines=100&level=DEBUG')
    expect(screen.getByPlaceholderText('Filter logs...')).toHaveValue('first')
  })
})
