import { useEffect } from 'react'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { TooltipProvider } from '@/components/ui/tooltip'
import { ReportProvider } from '../ReportContext'
import { reportReducer, initialState, useReportDispatch, useReportState } from '../reportState'
import { CustomActionButtons, CustomActionLinks } from '../CustomActionButtons'
import type { JobCustomActionsResponse } from '@/lib/api'
import type { AnalysisResult } from '@/types'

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

  it('ignores out-of-order refetch responses so older data never overwrites newer state', async () => {
    let resolveFirst!: (value: JobCustomActionsResponse) => void
    let resolveSecond!: (value: JobCustomActionsResponse) => void
    const firstFetch = new Promise<JobCustomActionsResponse>((r) => {
      resolveFirst = r
    })
    const secondFetch = new Promise<JobCustomActionsResponse>((r) => {
      resolveSecond = r
    })

    const oldLink = {
      id: 1,
      action_id: 'file-gl',
      action_label: 'File GitLab Issue',
      label: 'Stale #1',
      url: 'https://gitlab.example.com/org/repo/-/issues/1',
      created_by: 'alice',
      created_at: '2026-01-01T00:00:00Z',
    }
    const newLink = {
      id: 2,
      action_id: 'file-gl',
      action_label: 'File GitLab Issue',
      label: 'Fresh #2',
      url: 'https://gitlab.example.com/org/repo/-/issues/2',
      created_by: 'alice',
      created_at: '2026-01-01T00:00:01Z',
    }

    apiMock.executeJobCustomAction
      .mockResolvedValueOnce({ ok: true, action_id: 'file-gl', message: 'ok', links: [] })
      .mockResolvedValueOnce({ ok: true, action_id: 'file-gl', message: 'ok', links: [] })
    apiMock.getJobCustomActions
      .mockReturnValueOnce(firstFetch)
      .mockReturnValueOnce(secondFetch)

    render(
      <TooltipProvider delayDuration={0}>
        <ReportProvider>
          <Harness />
        </ReportProvider>
      </TooltipProvider>,
    )

    // First execution starts firstFetch
    await userEvent.click(screen.getByRole('button', { name: 'File GitLab Issue' }))
    let buttons = screen.getAllByRole('button', { name: 'File GitLab Issue' })
    await userEvent.click(buttons[buttons.length - 1])
    await userEvent.click(await screen.findByRole('button', { name: 'Done' }))

    // Second execution starts secondFetch before firstFetch settles
    await userEvent.click(screen.getByRole('button', { name: 'File GitLab Issue' }))
    buttons = screen.getAllByRole('button', { name: 'File GitLab Issue' })
    await userEvent.click(buttons[buttons.length - 1])
    await userEvent.click(await screen.findByRole('button', { name: 'Done' }))

    await waitFor(() => expect(apiMock.getJobCustomActions).toHaveBeenCalledTimes(2))

    // Newer response resolves first
    await act(async () => {
      resolveSecond({
        ...INITIAL_ACTIONS,
        links: { job: [], failures: { 'child-a#5::test.alpha': [newLink] } },
      })
    })
    expect(await screen.findByRole('link', { name: /Fresh #2/i })).toBeInTheDocument()

    // Older response resolves late — must NOT overwrite Fresh #2
    await act(async () => {
      resolveFirst({
        ...INITIAL_ACTIONS,
        links: { job: [], failures: { 'child-a#5::test.alpha': [oldLink] } },
      })
    })
    expect(screen.getByRole('link', { name: /Fresh #2/i })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: /Stale #1/i })).not.toBeInTheDocument()
  })

  it('drops SET_CUSTOM_ACTIONS payloads belonging to a different job_id', () => {
    const withJob = reportReducer(initialState, {
      type: 'SET_RESULT',
      payload: {
        result: { job_id: 'job-current', failures: [] } as unknown as AnalysisResult,
        createdAt: '',
        completedAt: '',
        analysisStartedAt: '',
      },
    })
    const stale = reportReducer(withJob, {
      type: 'SET_CUSTOM_ACTIONS',
      payload: { ...INITIAL_ACTIONS, job_id: 'job-other' },
    })
    expect(stale.customActions).toBeNull()

    const matching = reportReducer(withJob, {
      type: 'SET_CUSTOM_ACTIONS',
      payload: { ...INITIAL_ACTIONS, job_id: 'job-current' },
    })
    expect(matching.customActions?.job_id).toBe('job-current')
  })

  it('uses targetTestByActionId override when executing a failure-scoped action', async () => {
    apiMock.executeJobCustomAction.mockResolvedValueOnce({
      ok: true,
      action_id: 'file-gl',
      message: 'ok',
      links: [],
    })
    apiMock.getJobCustomActions.mockResolvedValueOnce(INITIAL_ACTIONS)

    render(
      <TooltipProvider delayDuration={0}>
        <ReportProvider>
          <CustomActionButtons
            jobId="job-9"
            actions={INITIAL_ACTIONS.failure_actions['child-a#5::test.alpha']}
            testName="test.representative"
            targetTestByActionId={{ 'file-gl': 'test.member-two' }}
            childJobName="child-a"
            childBuildNumber={5}
          />
        </ReportProvider>
      </TooltipProvider>,
    )

    await userEvent.click(screen.getByRole('button', { name: 'File GitLab Issue' }))
    const buttons = screen.getAllByRole('button', { name: 'File GitLab Issue' })
    await userEvent.click(buttons[buttons.length - 1])

    await waitFor(() =>
      expect(apiMock.executeJobCustomAction).toHaveBeenCalledWith('job-9', 'file-gl', {
        inputs: {},
        test_name: 'test.member-two',
        child_job_name: 'child-a',
        child_build_number: 5,
      }),
    )
  })
})
