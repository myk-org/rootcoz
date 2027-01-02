import { renderHook, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useUserTokenPresence } from '@/lib/useUserTokens'

const apiMock = vi.hoisted(() => ({ get: vi.fn() }))
vi.mock('@/lib/api', () => ({ api: apiMock }))

describe('useUserTokenPresence', () => {
  beforeEach(() => {
    apiMock.get.mockReset()
  })

  it.each([
    {
      label: 'gitlab token only',
      response: { github_token: '', gitlab_token: 'glpat_123', jira_token: '', jira_sa_token: '' },
      expected: { github: false, gitlab: true, gitlabUnreadable: false, jira: false, loaded: true },
    },
    {
      label: 'github, gitlab, and jira tokens present',
      response: { github_token: 'ghp_1', gitlab_token: 'glpat_1', jira_sa_token: 'ATST_1' },
      expected: { github: true, gitlab: true, gitlabUnreadable: false, jira: true, loaded: true },
    },
    {
      label: 'no tokens stored',
      response: { github_token: '', gitlab_token: '', jira_token: '', jira_sa_token: '' },
      expected: { github: false, gitlab: false, gitlabUnreadable: false, jira: false, loaded: true },
    },
    {
      label: 'unreadable gitlab token',
      response: { github_token: '', gitlab_token: '', gitlab_token_unreadable: true, jira_token: '', jira_sa_token: '' },
      expected: { github: false, gitlab: false, gitlabUnreadable: true, jira: false, loaded: true },
    },
  ])('reports presence for $label', async ({ response, expected }) => {
    apiMock.get.mockResolvedValueOnce(response)
    const { result } = renderHook(() => useUserTokenPresence(true))
    await waitFor(() => expect(result.current).toEqual(expected))
  })

  it('defaults all trackers including gitlab to present when the read fails', async () => {
    apiMock.get.mockRejectedValueOnce(new Error('network error'))
    const { result } = renderHook(() => useUserTokenPresence(true))
    await waitFor(() =>
      expect(result.current).toEqual({
        github: true,
        gitlab: true,
        gitlabUnreadable: false,
        jira: true,
        loaded: true,
      }),
    )
  })

  it('reports the row as pending while a reopened dialog re-reads it', async () => {
    apiMock.get
      .mockResolvedValueOnce({ github_token: 'ghp_old', gitlab_token: 'glpat_old' })
      .mockReturnValueOnce(new Promise(() => {})) // the reopen's read never settles
    const { result, rerender } = renderHook(
      ({ open }: { open: boolean }) => useUserTokenPresence(open),
      { initialProps: { open: true } },
    )
    await waitFor(() =>
      expect(result.current).toEqual({
        github: true,
        gitlab: true,
        gitlabUnreadable: false,
        jira: false,
        loaded: true,
      }),
    )

    rerender({ open: false })
    rerender({ open: true })

    // The previous answer belongs to the last opening: until this read lands the
    // row is unknown, not "no token" and not the stale one.
    expect(result.current).toEqual({
      github: false,
      gitlab: false,
      gitlabUnreadable: false,
      jira: false,
      loaded: false,
    })
  })
})
