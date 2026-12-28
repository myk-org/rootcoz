import { describe, it, expect, vi, beforeEach } from 'vitest'
import { aiDefaults, personalCatalog } from '@/test/aiSelection'
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react'
import { useEffect } from 'react'
import { CommentsSection, MENTION_RE } from '../CommentsSection'
import { useReportDispatch } from '@/pages/report/reportState'
import { CommentDefaultsProvider, ReportProvider } from '../ReportContext'
import { resetProviderCatalogCache } from '@/lib/providerCatalog'
import type { Comment } from '@/types'

/* ------------------------------------------------------------------ */
/*  Mocks                                                              */
/* ------------------------------------------------------------------ */

const mockUsername = 'testuser'

vi.mock('@/lib/cookies', () => ({
  getUsername: () => mockUsername,
}))

vi.mock('@/lib/auth', () => ({
  useAuth: () => ({ role: 'reviewer', isAdmin: false, canViewReports: false, username: mockUsername,
    authenticated: true, loading: false, canUseServerProviders: false, canUseFreeProviders: false }),
}))

const mockDelete = vi.fn()
const mockPost = vi.fn()
const mockGet = vi.fn()

vi.mock('@/lib/api', () => ({
  api: {
    get: (...args: unknown[]) => mockGet(...args),
    delete: (...args: unknown[]) => mockDelete(...args),
    post: (...args: unknown[]) => mockPost(...args),
  },
}))

/* ------------------------------------------------------------------ */
/*  Helpers                                                            */
/* ------------------------------------------------------------------ */

function makeComment(overrides: Partial<Comment> = {}): Comment {
  return {
    id: 1,
    job_id: 'job-1',
    test_name: 'test-a',
    child_job_name: '',
    child_build_number: 0,
    comment: 'A test comment',
    username: mockUsername,
    created_at: '2025-01-01T00:00:00Z',
    ...overrides,
  }
}

/**
 * Helper child that injects comments into ReportContext, then renders CommentsSection.
 */
function Injector({ comments }: { comments: Comment[] }) {
  const dispatch = useReportDispatch()
  useEffect(() => {
    dispatch({
      type: 'SET_COMMENTS_AND_REVIEWS',
      payload: { comments, reviews: {} },
    })
  }, []) // eslint-disable-line react-hooks/exhaustive-deps
  return (
    <CommentsSection
      jobId="job-1"
      testNames={['test-a']}
    />
  )
}

function renderWithComments(comments: Comment[]) {
  return render(
    <ReportProvider>
      <Injector comments={comments} />
    </ReportProvider>,
  )
}

/* ------------------------------------------------------------------ */
/*  Tests                                                              */
/* ------------------------------------------------------------------ */

beforeEach(async () => {
  resetProviderCatalogCache()
  vi.clearAllMocks()
  mockDelete.mockResolvedValue({})
  mockPost.mockResolvedValue({ id: 1 })
  mockGet.mockImplementation(async (url: string) => {
    if (url === '/api/default-server-settings') return aiDefaults
    if (url === '/api/ai-models') return personalCatalog
    return url === '/results/job-1/enrich-comments' ? { enrichments: {} } : { users: [] }
  })
  // Reset mention cache between tests
  const { _resetMentionCache } = await import('../mentionUsers')
  _resetMentionCache()
})

it('shares one default lookup across expanded failures', async () => {
  await act(async () => {
    render(<ReportProvider><CommentDefaultsProvider>
      {['a', 'b'].map(name => <CommentsSection key={name} jobId="job-1" testNames={[name]} />)}
    </CommentDefaultsProvider></ReportProvider>)
  })
  expect(mockGet.mock.calls.filter(([path]) => path === '/api/default-server-settings')).toHaveLength(1)
})

describe('CommentsSection – delete confirmation', () => {
  it('shows a confirmation dialog on delete, and Cancel leaves the comment untouched', async () => {
    renderWithComments([makeComment()])

    fireEvent.click(screen.getByRole('button', { name: 'Delete comment' }))

    expect(screen.getByText('Are you sure you want to delete this comment? This action cannot be undone.')).toBeDefined()
    expect(screen.getByRole('button', { name: 'Delete' })).toBeDefined()

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(mockDelete).not.toHaveBeenCalled()
  })

  it('calls the delete API on confirm and closes the dialog after success', async () => {
    renderWithComments([makeComment({ id: 42 })])

    fireEvent.click(screen.getByRole('button', { name: 'Delete comment' }))
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }))

    await waitFor(() => {
      expect(mockDelete).toHaveBeenCalledWith('/results/job-1/comments/42')
    })
    await waitFor(() => {
      expect(screen.queryByText('Are you sure you want to delete this comment? This action cannot be undone.')).toBeNull()
    })
  })

  it('does not show delete button for comments by other users', () => {
    renderWithComments([makeComment({ username: 'other-user' })])

    expect(screen.queryByRole('button', { name: 'Delete comment' })).toBeNull()
  })

  it('shows an error when deletion fails', async () => {
    mockDelete.mockRejectedValueOnce(new Error('Network error'))
    renderWithComments([makeComment()])

    fireEvent.click(screen.getByRole('button', { name: 'Delete comment' }))
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }))

    await waitFor(() => {
      expect(screen.getByRole('alert')).toBeDefined()
      expect(screen.getByText('Network error')).toBeDefined()
    })
  })
})

describe('CommentsSection – review suggestion errors', () => {
  it.each(['pending', 'denied'])('posts the comment without intent when the default is %s', async (status) => {
    mockGet.mockImplementation(async (url: string) => {
      if (url === '/api/default-server-settings') return status === 'pending'
        ? new Promise(() => {}) : aiDefaults
      if (url === '/api/ai-models') return { providers: {}, provider_status: {} }
      return { users: [], enrichments: {} }
    })
    await act(async () => { renderWithComments([]) })
    fireEvent.change(screen.getByPlaceholderText('Add a comment...'), { target: { value: 'already fixed' } })
    fireEvent.click(screen.getByRole('button', { name: 'Post' }))
    expect(await screen.findByText('already fixed')).toBeInTheDocument()
    expect(mockPost).toHaveBeenCalledExactlyOnceWith('/results/job-1/comments', expect.objectContaining({ comment: 'already fixed' }))
  })

  it('shows an error when the comment-intent request fails', async () => {
    mockPost.mockImplementation((url: string) =>
      url === '/api/analyze-comment-intent'
        ? Promise.reject(new Error('Intent check failed'))
        : Promise.resolve({ id: 2 }),
    )
    renderWithComments([makeComment()])
    await waitFor(() => expect(screen.getByLabelText('AI Provider for comment intent')).toHaveTextContent(/server default/i))

    fireEvent.change(screen.getByPlaceholderText('Add a comment...'), { target: { value: 'already fixed' } })
    fireEvent.click(screen.getByRole('button', { name: 'Post' }))

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('Intent check failed')
    })
    expect(screen.queryByText('Mark as reviewed?')).toBeNull()
  })

  it('keeps the newest error when an earlier intent request resolves late', async () => {
    // Two comment posts in a row: the first intent request hangs, the second fails fast.
    let intentCalls = 0
    let resolveFirst!: () => void
    const firstIntent = new Promise<{ suggests_reviewed: boolean }>((res) => {
      resolveFirst = () => res({ suggests_reviewed: false })
    })
    mockPost.mockImplementation((url: string) => {
      if (url === '/api/analyze-comment-intent') {
        intentCalls += 1
        return intentCalls === 1 ? firstIntent : Promise.reject(new Error('Intent check failed'))
      }
      return Promise.resolve({ id: intentCalls + 1 })
    })
    renderWithComments([makeComment()])
    await waitFor(() => expect(screen.getByLabelText('AI Provider for comment intent')).toHaveTextContent(/server default/i))

    const textarea = screen.getByPlaceholderText('Add a comment...')
    fireEvent.change(textarea, { target: { value: 'first comment' } })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Post' }))
    })
    fireEvent.change(textarea, { target: { value: 'second comment' } })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Post' }))
    })

    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('Intent check failed')
    })

    // The first request lands late with a success; the newer failure must survive it.
    await act(async () => {
      resolveFirst()
    })
    expect(screen.getByRole('alert').textContent).toContain('Intent check failed')
    expect(screen.queryByText('Mark as reviewed?')).toBeNull()
  })
})

describe('CommentsSection – @mention highlighting', () => {
  it('highlights @mentions in rendered comments', () => {
    renderWithComments([makeComment({ comment: 'Hey @alice check this' })])
    const mention = screen.getByText('@alice')
    expect(mention.tagName).toBe('SPAN')
  })

  it('does not highlight @domain in email addresses as a mention', () => {
    renderWithComments([makeComment({ comment: 'Contact user@domain.com for info' })])
    expect(screen.getByText('Contact user@domain.com for info')).toBeDefined()
    // The email renders as one plain text node: no standalone '@domain' mention.
    expect(screen.queryByText('@domain')).toBeNull()
  })

  it('renders plain text without @mention styling', () => {
    renderWithComments([makeComment({ comment: 'No mentions here' })])
    expect(screen.getByText('No mentions here')).toBeDefined()
    expect(screen.queryByText(/@/)).toBeNull()
  })
})

/* ------------------------------------------------------------------ */
/*  Mention regex parity with Python backend                           */
/* ------------------------------------------------------------------ */
// These test cases are shared with Python tests/test_mentions.py::TestMentionRegexParity
// If you change these, update the Python side too.

/** Extract mention usernames from text using MENTION_RE (same as backend). */
function extractMentions(text: string): string[] {
  MENTION_RE.lastIndex = 0
  const seen = new Set<string>()
  const mentions: string[] = []
  let m: RegExpExecArray | null
  while ((m = MENTION_RE.exec(text)) !== null) {
    if (!seen.has(m[1])) {
      seen.add(m[1])
      mentions.push(m[1])
    }
  }
  return mentions
}

// Shared mention regex test cases — MUST match Python's _MENTION_PATTERN in comment_enrichment.py
// Pattern: (?<![a-zA-Z0-9.])@([a-zA-Z0-9_-]+)
const MENTION_TEST_CASES = [
  { input: 'hello @alice', expected: ['alice'] },
  { input: '@bob test', expected: ['bob'] },
  { input: 'cc @alice @bob', expected: ['alice', 'bob'] },
  { input: 'email user@domain.com', expected: [] },          // email — no match
  { input: 'no mentions here', expected: [] },
  { input: '@alice-bob', expected: ['alice-bob'] },           // hyphens allowed
  { input: '@alice_bob', expected: ['alice_bob'] },           // underscores allowed
  { input: '@alice123', expected: ['alice123'] },             // digits allowed
  { input: '.@alice', expected: [] },                          // preceded by dot — no match
  { input: 'x@alice', expected: [] },                          // preceded by letter — no match
  { input: '1@alice', expected: [] },                          // preceded by digit — no match
  { input: '(@alice)', expected: ['alice'] },                  // parens ok
  { input: '@alice.', expected: ['alice'] },                   // trailing dot ok
  { input: '@alice ping @alice', expected: ['alice'] },        // deduplication — same user only once
]

describe('MENTION_RE – parity with Python _MENTION_PATTERN', () => {
  it.each(MENTION_TEST_CASES)(
    'extracts $expected from "$input"',
    ({ input, expected }) => {
      expect(extractMentions(input)).toEqual(expected)
    },
  )
})
