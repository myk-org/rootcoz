import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { ApiError } from '@/lib/api'
import { CHAT_CONSENT_REJECT_MESSAGE } from '@/lib/chatConsent'
import { PrDiffReviewPage, type ChatPrDraftDetail } from '@/pages/PrDiffReviewPage'

const mockGet = vi.fn()
const mockPost = vi.fn()
const mockUseSSE = vi.fn()

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      get: (...args: unknown[]) => mockGet(...args),
      post: (...args: unknown[]) => mockPost(...args),
    },
  }
})

vi.mock('@/lib/useSSE', () => ({
  useSSE: (...args: unknown[]) => mockUseSSE(...args),
}))

const SAMPLE_DIFF = [
  '--- a/src/handler.py',
  '+++ b/src/handler.py',
  '@@ -5,3 +5,4 @@ def handle():',
  '     setup()',
  '-    legacy_run()',
  '+    fixed_run()',
  '+    verify_result()',
  '     teardown()',
].join('\n')

function makeDraft(overrides: Partial<ChatPrDraftDetail> = {}): ChatPrDraftDetail {
  return {
    confirmation_id: 'draft-1',
    confirmation_code: 'CONF99',
    status: 'pending',
    job_id: 'job-42',
    target: 'github',
    target_repo: 'https://github.com/org/repo',
    head_repo: 'https://github.com/alice/repo',
    base_branch: 'main',
    head_branch: 'fix/flaky-handler',
    using_fork: true,
    fork_exists: false,
    draft: true,
    title: 'Fix flaky handler timeout',
    body: 'Replaces `legacy_run()` with `fixed_run()`.',
    commit_message: 'fix: replace legacy_run with fixed_run',
    unified_diff: SAMPLE_DIFF,
    similar_prs: [
      { number: 123, title: 'Related timeout PR', url: 'https://github.com/org/repo/pull/123' },
    ],
    ...overrides,
  }
}

function renderPage(initialEntry = '/results/job-42/pr-diff/draft-1') {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route path="/results/:jobId/pr-diff/:draftId" element={<PrDiffReviewPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  sessionStorage.clear()
  mockPost.mockResolvedValue({ ok: true })
})

afterEach(() => {
  cleanup()
})

describe('PrDiffReviewPage', () => {
  it('loads draft metadata, toggles Split/Unified modes, and renders sidebar file list', async () => {
    const user = userEvent.setup()
    mockGet.mockResolvedValueOnce(makeDraft())

    renderPage()

    expect(await screen.findByText('Fix flaky handler timeout')).toBeInTheDocument()
    expect(mockGet).toHaveBeenCalledWith('/api/chat-pr/drafts/draft-1', expect.any(Object))
    expect(screen.getByText('GitHub PR')).toBeInTheDocument()
    expect(screen.getByText('Draft')).toBeInTheDocument()
    expect(screen.getByText('fix/flaky-handler')).toBeInTheDocument()
    expect(screen.getByText('main')).toBeInTheDocument()
    expect(screen.getByText(/Fork: repo \(will be created\)/)).toBeInTheDocument()
    expect(screen.getByText('fix: replace legacy_run with fixed_run')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /#123 Related timeout PR/i })).toHaveAttribute(
      'href',
      'https://github.com/org/repo/pull/123',
    )

    const viewer = screen.getByTestId('unified-diff-viewer')
    expect(viewer).toHaveAttribute('data-diff-style', 'split')

    await user.click(screen.getByRole('button', { name: 'Unified' }))
    expect(viewer).toHaveAttribute('data-diff-style', 'unified')

    await user.click(screen.getByRole('button', { name: 'Split' }))
    expect(viewer).toHaveAttribute('data-diff-style', 'split')
  })

  it('supports adding, editing, replying, resolving, unresolving, persisting, and deleting inline comments', async () => {
    const user = userEvent.setup()
    mockGet.mockResolvedValue(makeDraft())

    const { unmount } = renderPage()
    await screen.findByText('Fix flaky handler timeout')

    // Add comment on new line 6 (`fixed_run()`)
    await user.click(screen.getByRole('button', { name: 'Add comment on src/handler.py L6' }))
    const form = screen.getByTestId('inline-comment-form')
    await user.type(within(form).getByRole('textbox'), 'Please add retry logic.')
    await user.click(within(form).getByRole('button', { name: 'Add comment' }))

    const viewer = screen.getByTestId('unified-diff-viewer')
    const sidebar = screen.getByRole('complementary', { name: 'Diff navigation' })
    expect(await within(viewer).findByText('Please add retry logic.')).toBeInTheDocument()
    expect(within(sidebar).getByText('Please add retry logic.')).toBeInTheDocument()
    expect(screen.getByTestId('publish-comments-btn')).toHaveTextContent('Publish (1)')

    // Edit comment
    await user.click(within(viewer).getByRole('button', { name: 'Edit' }))
    const editBox = within(viewer).getByRole('textbox', { name: 'Edit review comment' })
    await user.clear(editBox)
    await user.type(editBox, 'Please add bounded retry logic.')
    await user.click(within(viewer).getByRole('button', { name: 'Save' }))
    expect(await within(viewer).findByText('Please add bounded retry logic.')).toBeInTheDocument()

    // Reply to comment
    await user.click(within(viewer).getByRole('button', { name: 'Reply' }))
    await user.type(within(viewer).getByRole('textbox', { name: 'Reply to review comment' }), 'Max 3 attempts.')
    await user.click(within(viewer).getByRole('button', { name: 'Send reply' }))
    expect(await within(viewer).findByText('Max 3 attempts.')).toBeInTheDocument()

    // Verify persistence across reload/remount via sessionStorage
    unmount()
    renderPage()
    const remountedViewer = await screen.findByTestId('unified-diff-viewer')
    expect(await within(remountedViewer).findByText('Please add bounded retry logic.')).toBeInTheDocument()
    expect(within(remountedViewer).getByText('Max 3 attempts.')).toBeInTheDocument()

    // Resolve collapses thread and removes Publish count
    await user.click(within(remountedViewer).getByRole('button', { name: 'Resolve' }))
    expect(within(remountedViewer).getByRole('button', { name: 'Unresolve' })).toBeInTheDocument()
    expect(screen.queryByTestId('publish-comments-btn')).not.toBeInTheDocument()

    // Unresolve restores thread
    await user.click(within(remountedViewer).getByRole('button', { name: 'Unresolve' }))
    expect(screen.getByTestId('publish-comments-btn')).toHaveTextContent('Publish (1)')

    // Delete removes thread completely
    await user.click(within(remountedViewer).getByRole('button', { name: 'Delete' }))
    expect(within(remountedViewer).queryByText('Please add bounded retry logic.')).not.toBeInTheDocument()
    expect(screen.queryByTestId('publish-comments-btn')).not.toBeInTheDocument()
  })

  it('publishes formatted review comments to POST /api/chat/:jobId and clears them', async () => {
    const user = userEvent.setup()
    mockGet.mockResolvedValueOnce(makeDraft())

    renderPage()
    await screen.findByText('Fix flaky handler timeout')

    await user.click(screen.getByRole('button', { name: 'Add comment on src/handler.py L7' }))
    await user.type(screen.getByRole('textbox'), 'Log failures when verification fails.')
    await user.click(screen.getByRole('button', { name: 'Add comment' }))

    await user.click(screen.getByTestId('publish-comments-btn'))

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        '/api/chat/job-42',
        expect.objectContaining({
          message: expect.stringContaining('src/handler.py:7 (new)'),
        }),
      )
    })
    const sentPayload = mockPost.mock.calls[0][1] as { message: string }
    expect(sentPayload.message).toContain('Log failures when verification fails.')
    expect(sentPayload.message).toContain('propose_pr')

    expect(screen.queryByTestId('publish-comments-btn')).not.toBeInTheDocument()
    const banner = await screen.findByTestId('pr-diff-action-banner')
    expect(within(banner).getByRole('link', { name: 'Open Chat' })).toHaveAttribute('href', '/chat/job-42')
  })

  it.each<{
    label: string
    buttonTestId: string
    expectedMessage: string
  }>([
    { label: 'Approve sends confirmation code', buttonTestId: 'approve-pr-btn', expectedMessage: 'CONF99' },
    { label: 'Reject sends rejection message', buttonTestId: 'reject-pr-btn', expectedMessage: CHAT_CONSENT_REJECT_MESSAGE },
  ])('$label to POST /api/chat/:jobId', async ({ buttonTestId, expectedMessage }) => {
    const user = userEvent.setup()
    mockGet.mockResolvedValueOnce(makeDraft())

    renderPage()
    await screen.findByText('Fix flaky handler timeout')

    await user.click(screen.getByTestId(buttonTestId))

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith('/api/chat/job-42', { message: expectedMessage })
    })
    expect(screen.queryByTestId('approve-pr-btn')).not.toBeInTheDocument()
    expect(screen.queryByTestId('reject-pr-btn')).not.toBeInTheDocument()
  })

  it.each<{
    label: string
    setupMock: () => void
    expectedHeadingOrText: RegExp
    expectActionsHidden: boolean
  }>([
    {
      label: '404 draft not found',
      setupMock: () => mockGet.mockRejectedValueOnce(new ApiError(404, 'Not Found', { detail: 'Not found' })),
      expectedHeadingOrText: /PR \/ MR draft not found/i,
      expectActionsHidden: true,
    },
    {
      label: '403 access denied',
      setupMock: () => mockGet.mockRejectedValueOnce(new ApiError(403, 'Forbidden', { detail: 'Forbidden' })),
      expectedHeadingOrText: /Access Denied/i,
      expectActionsHidden: true,
    },
    {
      label: 'expired draft hides approve/reject',
      setupMock: () => mockGet.mockResolvedValueOnce(makeDraft({ status: 'expired' })),
      expectedHeadingOrText: /draft has expired/i,
      expectActionsHidden: true,
    },
    {
      label: 'consumed draft hides approve/reject',
      setupMock: () => mockGet.mockResolvedValueOnce(makeDraft({ status: 'consumed' })),
      expectedHeadingOrText: /already been processed/i,
      expectActionsHidden: true,
    },
  ])('handles $label cleanly', async ({ setupMock, expectedHeadingOrText, expectActionsHidden }) => {
    setupMock()
    renderPage()

    expect(await screen.findByText(expectedHeadingOrText)).toBeInTheDocument()
    if (expectActionsHidden) {
      expect(screen.queryByTestId('approve-pr-btn')).not.toBeInTheDocument()
      expect(screen.queryByTestId('reject-pr-btn')).not.toBeInTheDocument()
    }
  })

  it('shows a Load latest banner when SSE chat-changed reports a newer PR proposal', async () => {
    mockGet.mockImplementation(async (path: string) => {
      if (path === '/api/chat-pr/drafts/draft-1') return makeDraft()
      if (path === '/api/chat/job-42') {
        return {
          messages: [
            {
              id: 50,
              job_id: 'job-42',
              role: 'system',
              content:
                'Proposed GitHub pull request — nothing has been pushed or opened yet.\n\n' +
                'Forge: GitHub\nTarget repository: https://github.com/org/repo\n\n' +
                'Confirmation code: NEW222\n\n' +
                'Proposal id: draft-2',
              username: 'alice',
              ai_provider: '',
              ai_model: '',
              status: 'completed',
              created_at: '2026-01-01T00:05:00Z',
            },
          ],
        }
      }
      return {}
    })

    renderPage()
    await screen.findByText('Fix flaky handler timeout')

    const sseCall = mockUseSSE.mock.lastCall
    expect(sseCall?.[0]).toBe('chat:job-42')

    await act(async () => {
      sseCall?.[1]['chat-changed']('')
    })

    const banner = await screen.findByTestId('newer-proposal-banner')
    expect(banner).toHaveTextContent('New diff proposal ready — Load latest')
    expect(within(banner).getByRole('link', { name: 'Load latest' })).toHaveAttribute(
      'href',
      '/results/job-42/pr-diff/draft-2',
    )
  })
})
