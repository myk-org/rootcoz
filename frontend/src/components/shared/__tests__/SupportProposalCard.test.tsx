import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SupportProposalCard } from '@/components/shared/SupportProposalCard'
import { ApiError } from '@/lib/api'
import { SETTINGS_CHANGED_EVENT } from '@/lib/supportChat'
import type { SupportChatProposal } from '@/types'

const post = vi.fn()

vi.mock('@/lib/api', async importOriginal => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: {
    post: (...args: unknown[]) => post(...args),
  },
}))

function makeProposal(overrides: Partial<SupportChatProposal> = {}): SupportChatProposal {
  return {
    id: 'prop-1',
    assistant_message_id: 42,
    setting_key: 'max_wait_minutes',
    setting_label: 'Max wait minutes',
    action: 'set',
    current_value: '60',
    current_source: 'default',
    proposed_value: '120',
    restart_required: false,
    value_trap: '',
    reason: 'Increase wait timeout for long-running CI jobs.',
    status: 'pending',
    created_at: '2026-04-10T10:00:00Z',
    expires_at: '2026-04-10T11:00:00Z',
    resolved_at: null,
    ...overrides,
  }
}

afterEach(() => {
  post.mockReset()
})

describe('SupportProposalCard', () => {
  it('renders setting label, key, diff, reason, Pending badge, and action buttons', () => {
    render(<SupportProposalCard proposal={makeProposal()} onProposalUpdated={vi.fn()} />)

    expect(screen.getByText('Max wait minutes')).toBeInTheDocument()
    expect(screen.getByText('max_wait_minutes')).toBeInTheDocument()
    expect(screen.getByText(/60 \(default\)/)).toBeInTheDocument()
    expect(screen.getByText('120')).toBeInTheDocument()
    expect(screen.getByText('Increase wait timeout for long-running CI jobs.')).toBeInTheDocument()
    expect(screen.getByTestId('proposal-status-prop-1')).toHaveTextContent('Pending')
    expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeEnabled()
  })

  it('renders Reset to default / env, Restart required badge, and value_trap warning', () => {
    render(
      <SupportProposalCard
        proposal={makeProposal({
          action: 'reset',
          proposed_value: null,
          restart_required: true,
          value_trap: '0 means wait forever — builds are polled indefinitely.',
        })}
        onProposalUpdated={vi.fn()}
      />,
    )

    expect(screen.getByText('Reset to default / env')).toBeInTheDocument()
    expect(screen.getByText('Restart required')).toBeInTheDocument()
    expect(screen.getByText('0 means wait forever — builds are polled indefinitely.')).toBeInTheDocument()
  })

  it('applies proposal, calls onProposalUpdated, and dispatches rootcoz:settings-changed', async () => {
    const user = userEvent.setup()
    const applied = makeProposal({ status: 'applied', resolved_at: '2026-04-10T10:01:00Z' })
    let resolveApply!: (value: { proposal: SupportChatProposal; applied: boolean }) => void
    post.mockReturnValue(
      new Promise(resolve => {
        resolveApply = resolve
      }),
    )

    const onUpdated = vi.fn()
    const onSettingsEvent = vi.fn()
    window.addEventListener(SETTINGS_CHANGED_EVENT, onSettingsEvent)

    try {
      render(<SupportProposalCard proposal={makeProposal()} onProposalUpdated={onUpdated} />)

      const applyBtn = screen.getByRole('button', { name: 'Apply' })
      const cancelBtn = screen.getByRole('button', { name: 'Cancel' })
      await user.click(applyBtn)

      expect(post).toHaveBeenCalledWith('/api/admin/support-chat/proposals/prop-1/apply', {})
      expect(applyBtn).toBeDisabled()
      expect(cancelBtn).toBeDisabled()

      resolveApply({ proposal: applied, applied: true })

      await waitFor(() => expect(onUpdated).toHaveBeenCalledWith(applied))
      expect(onSettingsEvent).toHaveBeenCalledTimes(1)
    } finally {
      window.removeEventListener(SETTINGS_CHANGED_EVENT, onSettingsEvent)
    }
  })

  it('cancels proposal and calls onProposalUpdated without dispatching settings-changed', async () => {
    const user = userEvent.setup()
    const cancelled = makeProposal({ status: 'cancelled', resolved_at: '2026-04-10T10:01:00Z' })
    post.mockResolvedValue({ proposal: cancelled })

    const onUpdated = vi.fn()
    const onSettingsEvent = vi.fn()
    window.addEventListener(SETTINGS_CHANGED_EVENT, onSettingsEvent)

    try {
      render(<SupportProposalCard proposal={makeProposal()} onProposalUpdated={onUpdated} />)
      await user.click(screen.getByRole('button', { name: 'Cancel' }))

      await waitFor(() => expect(onUpdated).toHaveBeenCalledWith(cancelled))
      expect(post).toHaveBeenCalledWith('/api/admin/support-chat/proposals/prop-1/cancel', {})
      expect(onSettingsEvent).not.toHaveBeenCalled()
    } finally {
      window.removeEventListener(SETTINGS_CHANGED_EVENT, onSettingsEvent)
    }
  })

  it.each([
    { status: 'applied' as const, label: 'Applied' },
    { status: 'cancelled' as const, label: 'Cancelled' },
    { status: 'expired' as const, label: 'Expired' },
  ])('renders $label badge and hides action buttons when resolved', ({ status, label }) => {
    render(<SupportProposalCard proposal={makeProposal({ status })} onProposalUpdated={vi.fn()} />)

    expect(screen.getByTestId('proposal-status-prop-1')).toHaveTextContent(label)
    expect(screen.queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument()
  })

  it('surfaces 409 conflict detail inline without dispatching settings-changed', async () => {
    const user = userEvent.setup()
    post.mockRejectedValue(
      new ApiError(409, 'Conflict', { detail: 'Setting value changed since proposal was created.' }),
    )
    const onSettingsEvent = vi.fn()
    window.addEventListener(SETTINGS_CHANGED_EVENT, onSettingsEvent)

    try {
      render(<SupportProposalCard proposal={makeProposal()} onProposalUpdated={vi.fn()} />)
      await user.click(screen.getByRole('button', { name: 'Apply' }))

      expect(await screen.findByRole('alert')).toHaveTextContent(
        'Setting value changed since proposal was created.',
      )
      expect(onSettingsEvent).not.toHaveBeenCalled()
    } finally {
      window.removeEventListener(SETTINGS_CHANGED_EVENT, onSettingsEvent)
    }
  })

  it('surfaces 403 and network errors cleanly inline', async () => {
    const user = userEvent.setup()
    post.mockRejectedValueOnce(new ApiError(403, 'Forbidden', null))
    render(<SupportProposalCard proposal={makeProposal()} onProposalUpdated={vi.fn()} />)

    await user.click(screen.getByRole('button', { name: 'Apply' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(/write access is disabled/i)

    post.mockRejectedValueOnce(new Error('Network offline'))
    await user.click(screen.getByRole('button', { name: 'Apply' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Network offline')
  })
})
