import { useEffect } from 'react'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { TooltipProvider } from '@/components/ui/tooltip'
import { ReportProvider } from '../ReportContext'
import { useReportDispatch, useReportState } from '../reportState'
import { CustomActionButtons, CustomActionLinks } from '../CustomActionButtons'
import type { JobCustomActionsResponse } from '@/lib/api'

const apiMock = vi.hoisted(() => ({
  getJobCustomActions: vi.fn(),
  executeJobCustomAction: vi.fn(),
}))

vi.mock('@/lib/api', async (importActual) => {
  const actual = await importActual<typeof import('@/lib/api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      getJobCustomActions: apiMock.getJobCustomActions,
      executeJobCustomAction: apiMock.executeJobCustomAction,
    },
  }
})

const INITIAL_ACTIONS: JobCustomActionsResponse = {
  job_id: 'job-9',
  job_actions: [],
  failure_actions: {
    'child-a#5::test.alpha': [
      {
        id: 'file-gl',
        label: 'File GitLab Issue',
        description: 'Open an issue in GitLab',
        scope: 'failure',
        min_role: 'reviewer',
        confirm: '',
        inputs: [],
        url: 'https://hooks.example.com/gl',
        timeout: 15,
        forward_caller_tokens: ['gitlab'],
      },
    ],
  },
  links: {
    job: [],
    failures: {},
  },
}

function Harness() {
  const state = useReportState()
  const dispatch = useReportDispatch()
  useEffect(() => {
    dispatch({ type: 'SET_CUSTOM_ACTIONS', payload: INITIAL_ACTIONS })
  }, [dispatch])
  const key = 'child-a#5::test.alpha'
  return (
    <div>
      <CustomActionButtons
        jobId="job-9"
        actions={state.customActions?.failure_actions[key] ?? []}
        testName="test.alpha"
        childJobName="child-a"
        childBuildNumber={5}
      />
      <CustomActionLinks links={state.customActions?.links.failures[key] ?? []} />
    </div>
  )
}

describe('CustomActionButtons & CustomActionLinks', () => {
  beforeEach(() => {
    apiMock.getJobCustomActions.mockReset()
    apiMock.executeJobCustomAction.mockReset()
  })

  it('executes a failure-scoped action with child job coordinates and updates attached links immediately', async () => {
    const newLink = {
      id: 11,
      action_id: 'file-gl',
      action_label: 'File GitLab Issue',
      label: 'GL #101',
      url: 'https://gitlab.example.com/org/repo/-/issues/101',
      created_by: 'alice',
      created_at: '2026-01-01T00:00:00Z',
    }
    apiMock.executeJobCustomAction.mockResolvedValueOnce({
      ok: true,
      action_id: 'file-gl',
      message: 'Created GL #101',
      links: [newLink],
    })
    apiMock.getJobCustomActions.mockResolvedValueOnce({
      ...INITIAL_ACTIONS,
      links: { job: [], failures: { 'child-a#5::test.alpha': [newLink] } },
    })

    render(
      <TooltipProvider delayDuration={0}>
        <ReportProvider>
          <Harness />
        </ReportProvider>
      </TooltipProvider>,
    )

    await userEvent.click(screen.getByRole('button', { name: 'File GitLab Issue' }))
    // Click the submit button inside the dialog
    const buttons = screen.getAllByRole('button', { name: 'File GitLab Issue' })
    await userEvent.click(buttons[buttons.length - 1])

    await waitFor(() =>
      expect(apiMock.executeJobCustomAction).toHaveBeenCalledWith('job-9', 'file-gl', {
        inputs: {},
        test_name: 'test.alpha',
        child_job_name: 'child-a',
        child_build_number: 5,
      }),
    )

    await userEvent.click(screen.getByRole('button', { name: 'Done' }))

    const link = await screen.findByRole('link', { name: /GL #101/i })
    expect(link).toHaveAttribute('href', 'https://gitlab.example.com/org/repo/-/issues/101')
    expect(apiMock.getJobCustomActions).toHaveBeenCalledWith('job-9')
  })

  it('renders unsafe link URLs as plain text without an anchor', () => {
    render(
      <TooltipProvider delayDuration={0}>
        <CustomActionLinks
          links={[
            {
              id: 99,
              action_id: 'x',
              action_label: 'Action X',
              label: 'Unsafe',
              url: 'javascript:alert(1)',
              created_by: 'bob',
              created_at: '2026-01-01T00:00:00Z',
            },
          ]}
        />
      </TooltipProvider>,
    )
    const textEl = screen.getByText('Unsafe')
    expect(textEl.closest('a')).toBeNull()
  })
})
