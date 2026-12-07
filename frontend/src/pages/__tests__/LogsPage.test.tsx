import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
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
  return <div data-testid="loc">{location.pathname}{location.search}</div>
}

function renderLogs(entry = '/admin/logs') {
  return render(
    <MemoryRouter initialEntries={[entry]}>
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
    renderLogs('/admin/logs')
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

  it('hydrates level, lines, filter, and auto_scroll from URL params', () => {
    renderLogs('/admin/logs?level=WARNING&lines=1000&filter=timeout&auto_scroll=0')

    expect(createdUrls[0]).toBe('/api/admin/logs/stream?lines=1000&level=WARNING')
    expect(screen.getByPlaceholderText('Filter logs...')).toHaveValue('timeout')
  })

  it('falls back to defaults on invalid level (e.g. CRITICAL) and lines (e.g. 250)', () => {
    renderLogs('/admin/logs?level=CRITICAL&lines=250&auto_scroll=bogus')

    expect(createdUrls[0]).toBe('/api/admin/logs/stream?lines=500')
  })

  it('persists level, lines, filter, and auto_scroll changes in URL', async () => {
    renderLogs('/admin/logs')

    const comboboxes = screen.getAllByRole('combobox')
    // Level select
    fireEvent.click(comboboxes[0])
    fireEvent.click(screen.getByRole('option', { name: 'ERROR' }))
    expect(screen.getByTestId('loc').textContent).toBe('/admin/logs?level=ERROR')

    // Lines select
    fireEvent.click(comboboxes[1])
    fireEvent.click(screen.getByRole('option', { name: 'Last 2000' }))
    expect(screen.getByTestId('loc').textContent).toBe('/admin/logs?level=ERROR&lines=2000')

    // Filter text debounces to URL
    fireEvent.change(screen.getByPlaceholderText('Filter logs...'), {
      target: { value: 'worker' },
    })
    await act(async () => {
      await new Promise((r) => setTimeout(r, 350))
    })

    await waitFor(() => {
      const params = new URLSearchParams(screen.getByTestId('loc').textContent?.split('?')[1] ?? '')
      expect(params.get('level')).toBe('ERROR')
      expect(params.get('lines')).toBe('2000')
      expect(params.get('filter')).toBe('worker')
    })

    // Toggle auto-scroll off -> writes auto_scroll=0; toggling back omits it
    const buttons = screen.getAllByRole('button')
    fireEvent.click(buttons[0])
    expect(screen.getByTestId('loc').textContent).toContain('auto_scroll=0')

    fireEvent.click(buttons[0])
    expect(screen.getByTestId('loc').textContent).not.toContain('auto_scroll')
  })
})
