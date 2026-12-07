import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { MentionsPage } from '../MentionsPage'

const mockApiGet = vi.fn()
const mockApiPost = vi.fn()

vi.mock('@/lib/api', () => ({
  api: {
    get: (...args: unknown[]) => mockApiGet(...args),
    post: (...args: unknown[]) => mockApiPost(...args),
  },
}))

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

function renderMentions(entry: string | string[] = '/mentions') {
  const entries = Array.isArray(entry) ? entry : [entry]
  return render(
    <MemoryRouter initialEntries={entries}>
      <Routes>
        <Route
          path="/mentions"
          element={
            <>
              <MentionsPage />
              <LocationProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  )
}

describe('MentionsPage URL state persistence', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockApiGet.mockResolvedValue({
      mentions: [
        {
          id: 1,
          job_id: 'job-1',
          test_name: 'test_foo',
          child_job_name: '',
          child_build_number: 0,
          comment: 'Hey @alice check this',
          username: 'bob',
          created_at: '2025-01-15T10:00:00Z',
          is_read: false,
        },
      ],
      total: 120,
      unread_count: 1,
    })
  })

  it('hydrates page from ?page= URL param', async () => {
    renderMentions('/mentions?page=2')

    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/users/mentions?offset=50&limit=50&unread_only=false',
      )
    })
    expect(screen.getByText('2 / 3')).toBeInTheDocument()
  })

  it('falls back to page 1 on invalid or oversized ?page=', async () => {
    renderMentions('/mentions?page=999999999999999999999999')

    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledWith(
        '/api/users/mentions?offset=0&limit=50&unread_only=false',
      )
    })
    expect(screen.getByText('1 / 3')).toBeInTheDocument()
  })

  it('updates ?page= in URL on Next/Previous and omits page=1', async () => {
    renderMentions('/mentions')
    await waitFor(() => expect(screen.getByText('1 / 3')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: /Next/i }))
    await waitFor(() => {
      expect(screen.getByTestId('loc').textContent).toBe('/mentions?page=2')
    })

    fireEvent.click(screen.getByRole('button', { name: /Previous/i }))
    await waitFor(() => {
      expect(screen.getByTestId('loc').textContent).toBe('/mentions')
    })
  })

  it('clamps stale ?page= links when mentions exist on an earlier page and restores page on Back navigation', async () => {
    mockApiGet.mockImplementation((url: string) => {
      const offset = new URL(url, 'http://localhost').searchParams.get('offset')
      return Promise.resolve({
        mentions: offset === '0'
          ? [
              {
                id: 7,
                job_id: 'job-7',
                test_name: 'test_bar',
                child_job_name: '',
                child_build_number: 0,
                comment: 'Surviving mention',
                username: 'bob',
                created_at: '2025-01-15T10:00:00Z',
                is_read: false,
              },
            ]
          : [],
        total: 1,
        unread_count: 1,
      })
    })

    const { unmount } = renderMentions('/mentions?page=3')
    await waitFor(() => {
      expect(screen.getByTestId('loc').textContent).toBe('/mentions')
      expect(screen.getByText('Surviving mention')).toBeInTheDocument()
    })
    unmount()

    mockApiGet.mockResolvedValue({
      mentions: [],
      total: 120,
      unread_count: 0,
    })
    renderMentions(['/mentions?page=2', '/mentions?page=3'])
    await waitFor(() => expect(screen.getByText('3 / 3')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: 'Go back' }))
    await waitFor(() => {
      expect(screen.getByTestId('loc').textContent).toBe('/mentions?page=2')
      expect(screen.getByText('2 / 3')).toBeInTheDocument()
    })
  })
})
