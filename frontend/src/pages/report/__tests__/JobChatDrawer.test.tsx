import { describe, expect, it, vi, beforeEach } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { JobChatDrawer, type JobChatDrawerProps } from '../JobChatDrawer'

const chatUiSpy = vi.fn()
vi.mock('@/components/shared/ChatUI', () => ({
  ChatUI: (props: Record<string, unknown>) => {
    chatUiSpy(props)
    return <div data-testid="mock-chat-ui" />
  },
}))

const PR_PROPOSAL_SYSTEM_MSG =
  'Proposed GitHub pull request — nothing has been pushed or opened yet.\n\n' +
  'Confirmation code: CODE12\n\nProposal id: draft-pr-12'

function renderDrawer(overrides: Partial<JobChatDrawerProps> = {}) {
  const props: JobChatDrawerProps = {
    jobId: 'job-42',
    open: true,
    seed: null,
    defaultProvider: 'openai',
    defaultModel: 'gpt-4',
    onClose: vi.fn(),
    ...overrides,
  }
  const utils = render(
    <MemoryRouter>
      <JobChatDrawer {...props} />
    </MemoryRouter>,
  )
  return { ...utils, props }
}

describe('JobChatDrawer', () => {
  beforeEach(() => {
    chatUiSpy.mockClear()
  })

  it('renders nothing when closed', () => {
    renderDrawer({ open: false })
    expect(screen.queryByTestId('job-chat-drawer')).not.toBeInTheDocument()
    expect(chatUiSpy).not.toHaveBeenCalled()
  })

  it.each([
    {
      label: 'general chat mode (no seed)',
      seed: null,
      expectBadge: false,
      expectAutoSend: null,
      expectPrContext: null,
    },
    {
      label: 'LLM-Assisted Fix PR mode',
      seed: { key: 'llm-assisted-fix:job-42:1', message: 'Prepare an LLM-assisted fix for test-a', prMode: true },
      expectBadge: true,
      expectAutoSend: { key: 'llm-assisted-fix:job-42:1', message: 'Prepare an LLM-assisted fix for test-a' },
      expectPrContext: { target: 'auto', targetRepo: '', jobId: 'job-42' },
    },
  ])('wires shared ChatUI drawer cleanly in $label', ({ seed, expectBadge, expectAutoSend, expectPrContext }) => {
    renderDrawer({ seed })

    expect(screen.getByRole('dialog', { name: 'Job Chat' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Job Chat' })).toBeInTheDocument()
    const fullPageLink = screen.getByRole('link', { name: /Open full page/i })
    expect(fullPageLink).toHaveAttribute('href', '/chat/job-42')

    if (expectBadge) expect(screen.getByTestId('job-chat-pr-badge')).toBeInTheDocument()
    else expect(screen.queryByTestId('job-chat-pr-badge')).not.toBeInTheDocument()

    expect(chatUiSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        variant: 'drawer',
        apiBasePath: '/api/chat/job-42',
        sseTopic: 'chat:job-42',
        defaultProvider: 'openai',
        defaultModel: 'gpt-4',
        autoStartAndSend: expectAutoSend,
        prWorkContext: expectPrContext,
      }),
    )
  })

  it('shows subtle PR badge in general chat when history contains an active PR proposal', () => {
    renderDrawer({ seed: null })
    expect(screen.queryByTestId('job-chat-pr-badge')).not.toBeInTheDocument()

    const onHistoryLoaded = chatUiSpy.mock.calls.at(-1)?.[0]?.onHistoryLoaded as
      | ((payload: Record<string, unknown>) => void)
      | undefined
    expect(onHistoryLoaded).toBeTypeOf('function')

    act(() => {
      onHistoryLoaded?.({
        messages: [{ id: 1, role: 'system', content: PR_PROPOSAL_SYSTEM_MSG }],
      })
    })
    expect(screen.getByTestId('job-chat-pr-badge')).toBeInTheDocument()
  })

  it.each([
    { trigger: 'Close button', invoke: async (user: ReturnType<typeof userEvent.setup>) => user.click(screen.getByRole('button', { name: 'Close Job Chat' })) },
    { trigger: 'backdrop click', invoke: async (user: ReturnType<typeof userEvent.setup>) => user.click(screen.getByTestId('job-chat-backdrop')) },
    { trigger: 'Escape key', invoke: async () => { fireEvent.keyDown(window, { key: 'Escape' }) } },
  ])('closes drawer via $trigger', async ({ invoke }) => {
    const user = userEvent.setup()
    const { props } = renderDrawer()
    await invoke(user)
    expect(props.onClose).toHaveBeenCalledTimes(1)
  })
})
