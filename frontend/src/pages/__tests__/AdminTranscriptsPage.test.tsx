import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import { AdminTranscriptsPage } from '@/pages/AdminTranscriptsPage'
import { ApiError } from '@/lib/api'

const apiGet = vi.fn()
const apiGetText = vi.fn()
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    api: {
      get: (...args: unknown[]) => apiGet(...args),
      getText: (...args: unknown[]) => apiGetText(...args),
    },
  }
})

const SESSION = '00000000-0000-0000-0000-000000000001'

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

function renderPage(entry: string | string[] = '/admin/transcripts') {
  const entries = Array.isArray(entry) ? entry : [entry]
  return render(
    <MemoryRouter initialEntries={entries}>
      <Routes>
        <Route
          path="/admin/transcripts"
          element={
            <>
              <AdminTranscriptsPage />
              <LocationProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  )
}

const listed = (items: unknown[]) =>
  Promise.resolve({ recording_enabled: true, count: items.length, items })

describe('AdminTranscriptsPage', () => {
  it('lists transcripts with context and turns', async () => {
    apiGet.mockResolvedValue({
      recording_enabled: true,
      count: 1,
      items: [
        {
          session_id: SESSION,
          size_bytes: 2048,
          modified_at: 1700000000,
          turns: 7,
          context: { job_id: 'job-1', call_type: 'primary', ai_model: 'opus-4-6' },
        },
      ],
    })
    renderPage()
    await waitFor(() => expect(screen.getByText(/primary/)).toBeInTheDocument())
    expect(screen.getByText('7')).toBeInTheDocument()
    expect(screen.getByText('2.0 KiB')).toBeInTheDocument()
  })

  it('shows the disabled-recording notice', async () => {
    apiGet.mockResolvedValue({
      recording_enabled: false,
      count: 0,
      items: [],
    })
    renderPage()
    await waitFor(() =>
      expect(screen.getByText(/recording is currently disabled/i)).toBeInTheDocument(),
    )
  })

  it('shows an empty state when no transcripts exist', async () => {
    apiGet.mockResolvedValue({
      recording_enabled: true,
      count: 0,
      items: [],
    })
    renderPage()
    await waitFor(() => expect(screen.getByText(/No transcripts/i)).toBeInTheDocument())
  })

  it('opens the transcript named by ?session= so an audit link lands on it', async () => {
    apiGet.mockResolvedValue({
      recording_enabled: true,
      count: 1,
      items: [{ session_id: SESSION, size_bytes: 10, modified_at: 1700000000, turns: 1, context: {} }],
    })
    apiGetText.mockResolvedValue('{"type":"turn"}\n')
    renderPage(`/admin/transcripts?session=${SESSION}`)

    await waitFor(() => expect(apiGetText).toHaveBeenCalledWith(`/api/admin/transcripts/${SESSION}`))
    expect(await screen.findByText('{"type":"turn"}')).toBeInTheDocument()
  })

  it('says a pruned ?session= transcript is not found instead of showing an HTTP status', async () => {
    apiGet.mockResolvedValue(listed([]) as never)
    apiGetText.mockRejectedValue(new ApiError(404, 'Not Found', { detail: 'Transcript not found' }))
    renderPage(`/admin/transcripts?session=${SESSION}`)

    await waitFor(() => expect(apiGetText).toHaveBeenCalledWith(`/api/admin/transcripts/${SESSION}`))
    expect(await screen.findByText(/^not found/)).toBeInTheDocument()
    expect(screen.getByText(/retention/)).toBeInTheDocument()
    expect(screen.queryByText(/API error 404/)).not.toBeInTheDocument()
  })

  it('surfaces load errors', async () => {
    apiGet.mockRejectedValue(new Error('boom'))
    renderPage()
    await waitFor(() => expect(screen.getByText('boom')).toBeInTheDocument())
  })

  it('hydrates ?job_id= on mount and updates/clears it while preserving ?session=', async () => {
    apiGet.mockClear()
    apiGetText.mockClear()
    apiGet.mockResolvedValue(listed([]) as never)
    apiGetText.mockResolvedValue('{"type":"turn"}\n')
    renderPage(`/admin/transcripts?session=${SESSION}&job_id=job-abc`)

    await waitFor(() => {
      expect(apiGet).toHaveBeenCalledWith('/api/admin/transcripts?job_id=job-abc')
      expect(apiGetText).toHaveBeenCalledWith(`/api/admin/transcripts/${SESSION}`)
    })
    // Close the auto-opened ?session= dialog before interacting with the background filter form
    fireEvent.click(screen.getByRole('button', { name: 'Close' }))

    const input = screen.getByPlaceholderText('Filter by job id…')
    expect(input).toHaveValue('job-abc')

    // Update filter -> updates job_id and preserves session
    fireEvent.change(input, { target: { value: 'job-xyz' } })
    fireEvent.click(screen.getByRole('button', { name: /Filter/i }))
    await waitFor(() => {
      expect(apiGet).toHaveBeenCalledWith('/api/admin/transcripts?job_id=job-xyz')
    })
    const locParams = new URLSearchParams(screen.getByTestId('loc').textContent?.split('?')[1] ?? '')
    expect(locParams.get('job_id')).toBe('job-xyz')
    expect(locParams.get('session')).toBe(SESSION)

    // Clear filter -> removes job_id and still preserves session
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }))
    await waitFor(() => {
      expect(apiGet).toHaveBeenCalledWith('/api/admin/transcripts')
    })
    const clearedParams = new URLSearchParams(
      screen.getByTestId('loc').textContent?.split('?')[1] ?? '',
    )
    expect(clearedParams.get('job_id')).toBeNull()
    expect(clearedParams.get('session')).toBe(SESSION)
  })

  it('bounds overlong ?job_id=, ignores whitespace-only ?job_id=, and restores filter on Back navigation', async () => {
    apiGet.mockClear()
    apiGet.mockResolvedValue(listed([]) as never)
    const { unmount } = renderPage('/admin/transcripts?job_id=%20%20%20')

    await waitFor(() => {
      expect(apiGet).toHaveBeenCalledWith('/api/admin/transcripts')
    })
    unmount()

    apiGet.mockClear()
    const longId = 'a'.repeat(600)
    const { unmount: unmountLong } = renderPage(`/admin/transcripts?job_id=${longId}`)
    await waitFor(() => {
      expect(apiGet).toHaveBeenCalledWith(`/api/admin/transcripts?job_id=${'a'.repeat(500)}`)
    })
    unmountLong()

    apiGet.mockClear()
    renderPage(['/admin/transcripts?job_id=job-first', '/admin/transcripts?job_id=job-second'])
    await waitFor(() => {
      expect(apiGet).toHaveBeenCalledWith('/api/admin/transcripts?job_id=job-second')
    })
    expect(screen.getByPlaceholderText('Filter by job id…')).toHaveValue('job-second')

    fireEvent.click(screen.getByRole('button', { name: 'Go back' }))
    await waitFor(() => {
      expect(apiGet).toHaveBeenCalledWith('/api/admin/transcripts?job_id=job-first')
    })
    expect(screen.getByPlaceholderText('Filter by job id…')).toHaveValue('job-first')
  })
})
