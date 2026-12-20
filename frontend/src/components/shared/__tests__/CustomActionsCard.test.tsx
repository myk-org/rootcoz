import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError } from '@/lib/api'
import { CustomActionsCard, type AdminCustomAction } from '../CustomActionsCard'

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      get: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
  }
})

HTMLElement.prototype.hasPointerCapture = () => false
globalThis.ResizeObserver ??= class ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const DB_ACTION: AdminCustomAction = {
  id: 'rerun-ci',
  label: 'Rerun CI',
  description: 'Trigger a fresh Jenkins run',
  scope: 'failure',
  min_role: 'operator',
  when: {
    tier: ['tier1'],
    team: [],
    labels: [],
    classification: ['flake'],
    analysis_type: [],
  },
  confirm: 'Rerun this build?',
  inputs: [
    {
      name: 'reason',
      label: 'Reason',
      type: 'text',
      required: true,
      default: null,
      placeholder: 'Why rerun?',
      description: '',
      options: [],
    },
  ],
  url: 'https://actions.example.com/rerun',
  timeout: 30,
  forward_caller_tokens: ['jira'],
  has_secret: true,
  source: 'db',
}

const FILE_ACTION: AdminCustomAction = {
  id: 'file-notify',
  label: 'Notify Slack',
  description: '',
  scope: 'job',
  min_role: 'reviewer',
  when: {
    tier: [],
    team: [],
    labels: [],
    classification: [],
    analysis_type: [],
  },
  confirm: '',
  inputs: [],
  url: 'https://hooks.example.com/notify',
  timeout: 15,
  forward_caller_tokens: [],
  has_secret: false,
  source: 'file',
}

describe('CustomActionsCard', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('lists DB and File actions with badges and hides Delete on File actions', async () => {
    vi.mocked(api.get).mockResolvedValueOnce({
      actions: [DB_ACTION, FILE_ACTION],
      custom_actions_file: 'actions.yaml',
      http_allowlist: 'localhost:8080',
    })

    render(<CustomActionsCard />)

    expect(await screen.findByText('Rerun CI')).toBeInTheDocument()
    expect(screen.getByText('Notify Slack')).toBeInTheDocument()
    expect(screen.getByText('Secret set')).toBeInTheDocument()
    expect(screen.getAllByText('Secret set')).toHaveLength(1)
    expect(screen.getByText('DB')).toBeInTheDocument()
    expect(screen.getByText('File')).toBeInTheDocument()
    expect(screen.getByText('Jira')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Delete rerun-ci' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Delete file-notify' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Override file-notify in DB' })).toBeInTheDocument()
  })

  it('creates a new custom action with filters, tokens, inputs, and secret', async () => {
    const user = userEvent.setup()
    vi.mocked(api.get)
      .mockResolvedValueOnce({ actions: [], custom_actions_file: null, http_allowlist: '' })
      .mockResolvedValueOnce({ actions: [DB_ACTION], custom_actions_file: null, http_allowlist: '' })
    vi.mocked(api.put).mockResolvedValueOnce(DB_ACTION)

    render(<CustomActionsCard />)
    expect(await screen.findByText('No custom actions configured.')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Add action/i }))
    await user.type(screen.getByLabelText('Action ID'), 'rerun-ci')
    await user.type(screen.getByLabelText('Button label'), 'Rerun CI')
    await user.type(screen.getByLabelText('Target URL'), 'https://actions.example.com/rerun')
    await user.type(screen.getByLabelText('Tier'), 'tier1, tier2')
    await user.click(screen.getByLabelText('GitHub'))
    await user.type(screen.getByLabelText(/Shared secret/i), 'top-secret')

    await user.click(screen.getByRole('button', { name: /Add input/i }))
    await user.type(screen.getByLabelText('Name'), 'branch')
    await user.type(screen.getByLabelText('Label'), 'Target branch')

    await user.click(screen.getByRole('button', { name: 'Save action' }))

    await waitFor(() => {
      expect(api.put).toHaveBeenCalledWith(
        '/api/admin/custom-actions/rerun-ci',
        expect.objectContaining({
          id: 'rerun-ci',
          label: 'Rerun CI',
          url: 'https://actions.example.com/rerun',
          timeout: 15,
          forward_caller_tokens: ['github'],
          when: expect.objectContaining({ tier: ['tier1', 'tier2'] }),
          inputs: [
            expect.objectContaining({
              name: 'branch',
              label: 'Target branch',
              type: 'text',
            }),
          ],
          secret: 'top-secret',  // pragma: allowlist secret
        }),
      )
    })
  })

  it('preserves secret when left blank on edit and sends empty string when Clear saved secret is checked', async () => {
    const user = userEvent.setup()
    vi.mocked(api.get).mockResolvedValue({
      actions: [DB_ACTION],
      custom_actions_file: null,
      http_allowlist: '',
    })
    vi.mocked(api.put).mockResolvedValue(DB_ACTION)

    render(<CustomActionsCard />)
    await user.click(await screen.findByRole('button', { name: 'Edit rerun-ci' }))

    expect(screen.getByLabelText('Action ID')).toBeDisabled()
    expect(screen.getByLabelText(/Shared secret/i)).toHaveValue('')

    // Save without touching secret -> secret omitted
    await user.click(screen.getByRole('button', { name: 'Save action' }))
    await waitFor(() => expect(api.put).toHaveBeenCalledTimes(1))
    const firstBody = vi.mocked(api.put).mock.calls[0][1] as Record<string, unknown>
    expect('secret' in firstBody).toBe(false)

    // Edit again and check Clear saved secret -> secret: ""
    await user.click(screen.getByRole('button', { name: 'Edit rerun-ci' }))
    await user.click(screen.getByLabelText('Clear saved secret'))
    expect(screen.getByLabelText(/Shared secret/i)).toBeDisabled()
    await user.click(screen.getByRole('button', { name: 'Save action' }))

    await waitFor(() => expect(api.put).toHaveBeenCalledTimes(2))
    const secondBody = vi.mocked(api.put).mock.calls[1][1] as Record<string, unknown>
    expect(secondBody.secret).toBe('')
  })

  it('requires confirmation before deleting a DB action and surfaces API errors inline', async () => {
    const user = userEvent.setup()
    vi.mocked(api.get)
      .mockResolvedValueOnce({ actions: [DB_ACTION], custom_actions_file: null, http_allowlist: '' })
      .mockResolvedValueOnce({ actions: [], custom_actions_file: null, http_allowlist: '' })
    vi.mocked(api.delete)
      .mockRejectedValueOnce(new ApiError(500, 'Server Error', { detail: 'Database locked' }))
      .mockResolvedValueOnce({ ok: true, deleted: 'rerun-ci' })

    render(<CustomActionsCard />)
    await user.click(await screen.findByRole('button', { name: 'Delete rerun-ci' }))

    // Not deleted until confirmed
    expect(api.delete).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: 'Delete' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Database locked')

    // Retry succeeds
    await user.click(screen.getByRole('button', { name: 'Delete' }))
    await waitFor(() => {
      expect(api.delete).toHaveBeenCalledWith('/api/admin/custom-actions/rerun-ci')
    })
    expect(await screen.findByText('No custom actions configured.')).toBeInTheDocument()
  })

  it('creates a DB override for a File action with read-only ID', async () => {
    const user = userEvent.setup()
    const overridden: AdminCustomAction = { ...FILE_ACTION, label: 'Notify Team', source: 'db' }
    vi.mocked(api.get)
      .mockResolvedValueOnce({ actions: [FILE_ACTION], custom_actions_file: 'actions.yaml', http_allowlist: '' })
      .mockResolvedValueOnce({ actions: [overridden], custom_actions_file: 'actions.yaml', http_allowlist: '' })
    vi.mocked(api.put).mockResolvedValueOnce(overridden)

    render(<CustomActionsCard />)
    await user.click(await screen.findByRole('button', { name: 'Override file-notify in DB' }))

    expect(screen.getByLabelText('Action ID')).toBeDisabled()
    const labelInput = screen.getByLabelText('Button label')
    await user.clear(labelInput)
    await user.type(labelInput, 'Notify Team')
    await user.click(screen.getByRole('button', { name: 'Save DB override' }))

    await waitFor(() => {
      expect(api.put).toHaveBeenCalledWith(
        '/api/admin/custom-actions/file-notify',
        expect.objectContaining({
          id: 'file-notify',
          label: 'Notify Team',
          scope: 'job',
          min_role: 'reviewer',
        }),
      )
    })
    expect(await screen.findByText('Notify Team')).toBeInTheDocument()
  })
})
