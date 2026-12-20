import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError, type CustomAction, type CustomActionExecuteResponse } from '@/lib/api'
import { CustomActionDialog } from '@/components/shared/CustomActionDialog'

const executeMock = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api', async (importActual) => {
  const actual = await importActual<typeof import('@/lib/api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      executeJobCustomAction: executeMock,
    },
  }
})

const SAMPLE_ACTION: CustomAction = {
  id: 'rerun-pipeline',
  label: 'Rerun Pipeline',
  description: 'Trigger an external CI rerun.',
  scope: 'job',
  min_role: 'reviewer',
  confirm: 'Are you sure you want to rerun?',
  url: 'https://hooks.example.com/rerun',
  timeout: 15,
  forward_caller_tokens: ['gitlab', 'jira'],
  inputs: [
    {
      name: 'branch',
      label: 'Target Branch',
      type: 'text',
      required: true,
      default: '',
      placeholder: 'main',
      description: 'Branch to run against',
      options: [],
    },
    {
      name: 'api_secret',
      label: 'One-time Secret',
      type: 'password',
      required: true,
      default: null,
      placeholder: 'Enter secret',
      description: '',
      options: [],
    },
    {
      name: 'dry_run',
      label: 'Dry Run',
      type: 'checkbox',
      required: false,
      default: true,
      placeholder: '',
      description: '',
      options: [],
    },
  ],
}

describe('CustomActionDialog', () => {
  beforeEach(() => {
    localStorage.clear()
    executeMock.mockReset()
  })

  it('shows credential forwarding disclosure with token labels and target URL', () => {
    render(
      <CustomActionDialog
        open
        onOpenChange={vi.fn()}
        jobId="job-1"
        action={SAMPLE_ACTION}
      />,
    )
    const disclosure = screen.getByTestId('credential-forwarding-disclosure')
    expect(disclosure).toHaveTextContent('GitLab, Jira')
    expect(disclosure).toHaveTextContent('https://hooks.example.com/rerun')
    expect(screen.getByText('Are you sure you want to rerun?')).toBeInTheDocument()
  })

  it('validates required fields before calling the API', async () => {
    render(
      <CustomActionDialog
        open
        onOpenChange={vi.fn()}
        jobId="job-1"
        action={SAMPLE_ACTION}
      />,
    )
    await userEvent.click(screen.getByRole('button', { name: 'Rerun Pipeline' }))
    expect(screen.getByLabelText(/Target Branch/i)).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByLabelText(/One-time Secret/i)).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getAllByRole('alert')).toHaveLength(2)
    expect(executeMock).not.toHaveBeenCalled()
  })

  it('clears password input on submit, invokes onExecuted, and sanitizes returned links', async () => {
    const response: CustomActionExecuteResponse = {
      ok: true,
      action_id: 'rerun-pipeline',
      message: 'Pipeline triggered',
      links: [
        {
          id: 1,
          action_id: 'rerun-pipeline',
          action_label: 'Rerun Pipeline',
          label: 'Pipeline #42',
          url: 'https://gitlab.example.com/pipelines/42',
          created_by: 'alice',
          created_at: '2026-01-01T00:00:00Z',
        },
        {
          id: 2,
          action_id: 'rerun-pipeline',
          action_label: 'Rerun Pipeline',
          label: 'Bad link',
          url: 'javascript:alert(1)',
          created_by: 'alice',
          created_at: '2026-01-01T00:00:00Z',
        },
      ],
    }
    executeMock.mockResolvedValueOnce(response)
    const onExecuted = vi.fn()

    render(
      <CustomActionDialog
        open
        onOpenChange={vi.fn()}
        jobId="job-1"
        action={SAMPLE_ACTION}
        onExecuted={onExecuted}
      />,
    )

    const branchInput = screen.getByLabelText(/Target Branch/i)
    const secretInput = screen.getByLabelText(/One-time Secret/i)
    expect(secretInput).toHaveAttribute('type', 'password')
    expect(secretInput).toHaveAttribute('autocomplete', 'off')

    await userEvent.type(branchInput, 'release-1')
    await userEvent.type(secretInput, 'super-secret-value')
    await userEvent.click(screen.getByRole('button', { name: 'Rerun Pipeline' }))

    await waitFor(() => expect(onExecuted).toHaveBeenCalledWith(response))
    expect(executeMock).toHaveBeenCalledWith('job-1', 'rerun-pipeline', {
      inputs: { branch: 'release-1', api_secret: 'super-secret-value', dry_run: true },  // pragma: allowlist secret
    })

    // Password must never touch localStorage
    expect(JSON.stringify(localStorage)).not.toContain('super-secret-value')

    // Safe link rendered as anchor, unsafe link rendered without href
    const safeLink = screen.getByRole('link', { name: /Pipeline #42/i })
    expect(safeLink).toHaveAttribute('href', 'https://gitlab.example.com/pipelines/42')
    expect(safeLink).toHaveAttribute('target', '_blank')
    expect(safeLink).toHaveAttribute('rel', 'noopener noreferrer')
    expect(screen.getByText('Bad link').closest('a')).toBeNull()
  })

  it('surfaces inline error for HTTP ApiError and { ok: false } responses and clears password', async () => {
    executeMock.mockRejectedValueOnce(
      new ApiError(400, 'Bad Request', { detail: 'Missing GitLab token in profile settings.' }),
    )

    render(
      <CustomActionDialog
        open
        onOpenChange={vi.fn()}
        jobId="job-1"
        action={SAMPLE_ACTION}
      />,
    )

    await userEvent.type(screen.getByLabelText(/Target Branch/i), 'main')
    const secretInput = screen.getByLabelText(/One-time Secret/i)
    await userEvent.type(secretInput, 'ephemeral-pass')
    await userEvent.click(screen.getByRole('button', { name: 'Rerun Pipeline' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Missing GitLab token in profile settings.')
    // Password was wiped immediately on submit
    expect(secretInput).toHaveValue('')

    executeMock.mockResolvedValueOnce({
      ok: false,
      action_id: 'rerun-pipeline',
      message: 'Remote webhook rejected payload',
      links: [],
    })
    await userEvent.type(secretInput, 'retry-pass')
    await userEvent.click(screen.getByRole('button', { name: 'Rerun Pipeline' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Remote webhook rejected payload')
    expect(secretInput).toHaveValue('')
  })
})
