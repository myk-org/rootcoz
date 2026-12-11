import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  allowsUnverified,
  analysisAiUnavailablePart,
  buildProviderOptions,
  completeAiPairOverride,
  credentialLabel,
  disambiguateProviderLabels,
  fetchModelsForProvider,
  foldCatalogKeys,
  formatProviderLabel,
  formatProviderModelLabel,
  isAnalysisAiAvailable,
  isAnalysisFormAiUnavailable,
  isModelReasoningSupported,
  refreshAdminProviderCatalog,
  resetProviderCatalogCache,
  usableModels,
  useCatalogProviderLabels,
  useEnabledProviders,
  useProviderCatalog,
  useProviderModels,
  visibleModels,
} from '@/lib/providerCatalog'
import type { AiModel, AiModelsResponse, ProviderStatus } from '@/types'

const getMock = vi.fn()
const postMock = vi.fn()

vi.mock('@/lib/api', () => ({
  api: {
    get: (...args: unknown[]) => getMock(...args),
    post: (...args: unknown[]) => postMock(...args),
  },
}))

const authState = {
  username: 'alice',
  isAdmin: true,
  isOperator: true,
  canViewReports: true,
  canUseServerProviders: true,
  canUseFreeProviders: false,
  role: 'admin',
  loading: false,
  authenticated: true,
  login: vi.fn(),
  logout: vi.fn(),
  refreshAuth: vi.fn(),
}

vi.mock('@/lib/auth', () => ({
  useAuth: () => authState,
}))

afterEach(() => {
  cleanup()
  act(() => {
    resetProviderCatalogCache()
  })
  getMock.mockReset()
  postMock.mockReset()
  authState.username = 'alice'
  authState.isAdmin = true
  authState.authenticated = true
  authState.canUseServerProviders = true
  authState.canUseFreeProviders = false
})

describe('providerCatalog unified module', () => {
  describe('useProviderModels admin refresh & race safety', () => {
    it('posts admin refresh, resets shared useProviderCatalog synchronously, and reloads active provider models', async () => {
      let catalogVersion = 1
      getMock.mockImplementation((url: string) => {
        if (url === '/api/ai-models') {
          if (catalogVersion === 1) {
            return Promise.resolve({
              providers: { openai: [{ id: 'gpt-4o', name: 'GPT-4o', provider: 'openai', credential_sources: ['server'] }] },
              provider_status: {},
            } satisfies AiModelsResponse)
          }
          return Promise.resolve({
            providers: {
              openai: [
                { id: 'gpt-4o', name: 'GPT-4o', provider: 'openai', credential_sources: ['server'] },
                { id: 'gpt-5', name: 'GPT-5', provider: 'openai', credential_sources: ['server'] },
              ],
            },
            provider_status: {},
          } satisfies AiModelsResponse)
        }
        if (url === '/api/ai-models?provider=openai') {
          return Promise.resolve({
            models: catalogVersion === 1
              ? [{ id: 'gpt-4o', name: 'GPT-4o' }]
              : [{ id: 'gpt-4o', name: 'GPT-4o' }, { id: 'gpt-5', name: 'GPT-5' }],
          })
        }
        throw new Error(`Unexpected GET ${url}`)
      })
      postMock.mockImplementation(async (url: string) => {
        expect(url).toBe('/api/admin/ai-models/refresh')
        catalogVersion = 2
        return { ok: true }
      })

      const catalogHook = renderHook(() => useProviderCatalog())
      const modelsHook = renderHook(() => useProviderModels('openai'))

      await waitFor(() => expect(catalogHook.result.current.providers.openai).toHaveLength(1))
      await waitFor(() => expect(modelsHook.result.current.models.map((m) => m.id)).toEqual(['gpt-4o']))

      await act(async () => {
        await modelsHook.result.current.refresh()
      })

      expect(postMock).toHaveBeenCalledTimes(1)
      expect(postMock).toHaveBeenCalledWith('/api/admin/ai-models/refresh')
      expect(modelsHook.result.current.refreshing).toBe(false)
      expect(modelsHook.result.current.models.map((m) => m.id)).toEqual(['gpt-4o', 'gpt-5'])
      await waitFor(() =>
        expect(catalogHook.result.current.providers.openai?.map((m) => m.id)).toEqual(['gpt-4o', 'gpt-5']),
      )
    })

    it('guards against stale refresh writes when switching providers mid-refresh', async () => {
      let resolveRefreshPost!: () => void
      getMock.mockImplementation((url: string) => {
        if (url === '/api/ai-models?provider=openai') {
          return Promise.resolve({ models: [{ id: 'gpt-4o', name: 'GPT-4o' }] })
        }
        if (url === '/api/ai-models?provider=gemini') {
          return Promise.resolve({ models: [{ id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro' }] })
        }
        throw new Error(`Unexpected GET ${url}`)
      })
      postMock.mockImplementation(
        () => new Promise<void>((resolve) => {
          resolveRefreshPost = resolve
        }),
      )

      const { result, rerender } = renderHook(
        ({ provider }: { provider: string }) => useProviderModels(provider),
        { initialProps: { provider: 'openai' } },
      )

      await waitFor(() => expect(result.current.models.map((m) => m.id)).toEqual(['gpt-4o']))

      let refreshPromise!: Promise<void>
      act(() => {
        refreshPromise = result.current.refresh()
      })
      expect(result.current.refreshing).toBe(true)

      // Switch provider while refresh POST is still in flight.
      rerender({ provider: 'gemini' })
      // Synchronously empties previous provider's models before gemini loads.
      expect(result.current.models).toEqual([])
      await waitFor(() => expect(result.current.models.map((m) => m.id)).toEqual(['gemini-2.5-pro']))

      await act(async () => {
        resolveRefreshPost()
        await refreshPromise
      })

      expect(result.current.refreshing).toBe(false)
      // Must NOT have refetched openai or overwritten gemini's models.
      expect(result.current.models.map((m) => m.id)).toEqual(['gemini-2.5-pro'])
      const openaiCalls = getMock.mock.calls.filter(([url]) => url === '/api/ai-models?provider=openai')
      expect(openaiCalls).toHaveLength(1)
    })

    it('drops stale refresh results even when switching A -> B -> A while refresh is in flight', async () => {
      let resolvePost!: () => void
      let openaiCallCount = 0
      getMock.mockImplementation((url: string) => {
        if (url === '/api/ai-models?provider=openai') {
          openaiCallCount++
          return Promise.resolve({
            models: [{ id: `gpt-v${openaiCallCount}`, name: `GPT v${openaiCallCount}` }],
          })
        }
        if (url === '/api/ai-models?provider=gemini') {
          return Promise.resolve({ models: [{ id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro' }] })
        }
        throw new Error(`Unexpected GET ${url}`)
      })
      postMock.mockImplementation(() => new Promise<void>((resolve) => { resolvePost = resolve }))

      const { result, rerender } = renderHook(
        ({ provider }: { provider: string }) => useProviderModels(provider),
        { initialProps: { provider: 'openai' } },
      )
      await waitFor(() => expect(result.current.models.map((m) => m.id)).toEqual(['gpt-v1']))

      let refreshPromise!: Promise<void>
      act(() => {
        refreshPromise = result.current.refresh()
      })

      rerender({ provider: 'gemini' })
      await waitFor(() => expect(result.current.models.map((m) => m.id)).toEqual(['gemini-2.5-pro']))
      rerender({ provider: 'openai' })
      await waitFor(() => expect(result.current.models.map((m) => m.id)).toEqual(['gpt-v2']))

      await act(async () => {
        resolvePost()
        await refreshPromise
      })

      // Refresh captured providerSeq from before A -> B -> A, so it does not trigger an extra stale reload.
      expect(result.current.refreshing).toBe(false)
      expect(result.current.models.map((m) => m.id)).toEqual(['gpt-v2'])
      expect(openaiCallCount).toBe(2)
    })

    it('still applies in-flight initial fetch when a concurrent refresh POST fails', async () => {
      let resolveInitial!: (value: { models: Array<{ id: string; name: string }> }) => void
      getMock.mockImplementation((url: string) => {
        if (url === '/api/ai-models?provider=openai') {
          return new Promise((resolve) => {
            resolveInitial = resolve
          })
        }
        throw new Error(`Unexpected GET ${url}`)
      })
      postMock.mockRejectedValueOnce(new Error('refresh failed'))
      const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {})

      try {
        const { result } = renderHook(() => useProviderModels('openai'))
        expect(result.current.models).toEqual([])

        await act(async () => {
          await result.current.refresh()
        })
        expect(result.current.refreshing).toBe(false)

        await act(async () => {
          resolveInitial({ models: [{ id: 'gpt-4o', name: 'GPT-4o' }] })
        })

        expect(result.current.models.map((m) => m.id)).toEqual(['gpt-4o'])
        expect(result.current.refreshing).toBe(false)
        expect(errorSpy).toHaveBeenCalledTimes(1)
      } finally {
        errorSpy.mockRestore()
      }
    })

    it('discards a late stale initial fetch when a concurrent refresh commits fresh models first', async () => {
      let resolveInitial!: (value: { models: Array<{ id: string; name: string }> }) => void
      let callCount = 0
      getMock.mockImplementation((url: string) => {
        if (url === '/api/ai-models?provider=openai') {
          callCount++
          if (callCount === 1) {
            return new Promise((resolve) => {
              resolveInitial = resolve
            })
          }
          return Promise.resolve({
            models: [
              { id: 'gpt-4o', name: 'GPT-4o' },
              { id: 'gpt-5', name: 'GPT-5' },
            ],
          })
        }
        throw new Error(`Unexpected GET ${url}`)
      })
      postMock.mockResolvedValueOnce({ ok: true })

      const { result } = renderHook(() => useProviderModels('openai'))
      expect(result.current.models).toEqual([])

      await act(async () => {
        await result.current.refresh()
      })
      expect(result.current.refreshing).toBe(false)
      expect(result.current.models.map((m) => m.id)).toEqual(['gpt-4o', 'gpt-5'])

      // Late stale initial fetch resolves after refresh has already committed.
      await act(async () => {
        resolveInitial({ models: [{ id: 'gpt-stale', name: 'GPT Stale' }] })
      })

      expect(result.current.models.map((m) => m.id)).toEqual(['gpt-4o', 'gpt-5'])
    })
  })

  describe('mixed-case custom provider (EnMaaS) round-trip', () => {
    it('preserves exact casing across catalog, labels, options, availability, and per-provider listing', async () => {
      const enmaasModel: AiModel = {
        id: 'enmaas/model-1',
        name: 'Model 1',
        provider: 'EnMaaS',
        credential_sources: ['server'],
        verified: true,
      }
      getMock.mockImplementation((url: string) => {
        if (url === '/api/ai-models') {
          return Promise.resolve({
            providers: {
              EnMaaS: [enmaasModel],
              google: [{ id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro', provider: 'google', credential_sources: ['server'] }],
            },
            provider_status: {
              EnMaaS: { has_api_key: true, modelListingSupported: true },
            },
          } satisfies AiModelsResponse)
        }
        if (url === '/api/ai-models?provider=enmaas') {
          return Promise.resolve({ models: [{ id: 'enmaas/model-1', name: 'Model 1' }] })
        }
        throw new Error(`Unexpected GET ${url}`)
      })

      const { result } = renderHook(() => useCatalogProviderLabels(['EnMaaS']))
      await waitFor(() => expect(result.current.loaded).toBe(true))

      // Catalog keys are folded to lowercase while originalIds preserves exact spelling.
      expect(result.current.providerKeys).toEqual(['enmaas', 'google'])
      expect(result.current.originalIds).toEqual({ enmaas: 'EnMaaS', google: 'google' })
      expect(result.current.providerLabels).toEqual({ enmaas: 'EnMaaS', google: 'Gemini' })

      const options = buildProviderOptions(
        result.current.providerKeys,
        ['EnMaaS'],
        result.current.originalIds,
        result.current.providerLabels,
      )
      expect(options).toEqual([
        { value: 'enmaas', label: 'EnMaaS' },
        { value: 'google', label: 'Gemini' },
      ])

      // Mixed-case lookup succeeds in usableModels & isAnalysisAiAvailable.
      expect(usableModels(result.current.providers, 'EnMaaS', false, result.current.providerStatus, true, false)).toHaveLength(1)
      expect(isAnalysisAiAvailable(result.current.providers, result.current.providerStatus, 'EnMaaS', 'enmaas/model-1', false, true, false)).toBe(true)

      // fetchModelsForProvider normalizes mixed-case input before querying.
      const listed = await fetchModelsForProvider('EnMaaS')
      expect(listed).toEqual([{ id: 'enmaas/model-1', name: 'Model 1' }])
      expect(getMock).toHaveBeenCalledWith('/api/ai-models?provider=enmaas')
    })
  })

  describe('grant matrix (server, free, forceServer, personal-key fallback)', () => {
    const models: Record<string, AiModel[]> = {
      openai: [
        { id: 'user-only', name: 'User Only', provider: 'openai', credential_sources: ['user'], verified: true },
        { id: 'server-paid', name: 'Server Paid', provider: 'openai', credential_sources: ['server'], verified: true },
        { id: 'server-free', name: 'Server Free', provider: 'openai', credential_sources: ['server'], verified: true, free: true },
        { id: 'both-sources', name: 'Both Sources', provider: 'openai', credential_sources: ['user', 'server'], verified: true },
      ],
    }
    const status: Record<string, ProviderStatus> = {}

    it.each([
      {
        name: 'no grants, forceServer=false -> personal-key models only',
        forceServer: false, canUseServer: false, canUseFree: false,
        expectedIds: ['user-only', 'both-sources'],
        lockedIds: ['server-paid', 'server-free'],
      },
      {
        name: 'free grant only, forceServer=false -> personal-key + free server models',
        forceServer: false, canUseServer: false, canUseFree: true,
        expectedIds: ['user-only', 'server-free', 'both-sources'],
        lockedIds: ['server-paid'],
      },
      {
        name: 'free grant only, forceServer=true -> free server models only',
        forceServer: true, canUseServer: false, canUseFree: true,
        expectedIds: ['server-free'],
        lockedIds: ['server-paid', 'both-sources'],
      },
      {
        name: 'no grants, forceServer=true -> nothing usable',
        forceServer: true, canUseServer: false, canUseFree: false,
        expectedIds: [],
        lockedIds: ['server-paid', 'server-free', 'both-sources'],
      },
      {
        name: 'server grant, forceServer=false -> all models usable',
        forceServer: false, canUseServer: true, canUseFree: false,
        expectedIds: ['user-only', 'server-paid', 'server-free', 'both-sources'],
        lockedIds: [],
      },
      {
        name: 'server grant, forceServer=true -> all server-backed models usable',
        forceServer: true, canUseServer: true, canUseFree: false,
        expectedIds: ['server-paid', 'server-free', 'both-sources'],
        lockedIds: [],
      },
    ])('$name', ({ forceServer, canUseServer, canUseFree, expectedIds, lockedIds }) => {
      const usable = usableModels(models, 'openai', forceServer, status, canUseServer, canUseFree)
      expect(usable.map((m) => m.id)).toEqual(expectedIds)

      const visible = visibleModels(models, 'openai', forceServer, status, canUseServer, canUseFree)
      expect(visible.filter((m) => m.serverLocked).map((m) => m.id)).toEqual(lockedIds)

      for (const id of expectedIds) {
        expect(isAnalysisAiAvailable(models, status, 'openai', id, forceServer, canUseServer, canUseFree)).toBe(true)
      }
      for (const id of lockedIds) {
        expect(isAnalysisAiAvailable(models, status, 'openai', id, forceServer, canUseServer, canUseFree)).toBe(false)
      }
    })
  })

  describe('free vs paid model grant boundaries', () => {
    const models: Record<string, AiModel[]> = {
      enmaas: [
        { id: 'free-model', name: 'Free', provider: 'enmaas', credential_sources: ['server'], verified: true, free: true },
        { id: 'paid-model', name: 'Paid', provider: 'enmaas', credential_sources: ['server'], verified: true },
      ],
    }

    it.each([
      {
        name: 'free-only access: the free server model stays usable and the paid one is visible but locked',
        canUseServer: false, canUseFree: true,
        usable: ['free-model'], locked: ['paid-model'],
      },
      {
        name: 'full server access: every server model usable, nothing locked',
        canUseServer: true, canUseFree: false,
        usable: ['free-model', 'paid-model'], locked: [],
      },
      {
        name: 'no grant at all: both server models locked',
        canUseServer: false, canUseFree: false,
        usable: [], locked: ['free-model', 'paid-model'],
      },
    ])('$name', ({ canUseServer, canUseFree, usable, locked }) => {
      const visible = visibleModels(models, 'enmaas', false, {}, canUseServer, canUseFree)
      // Lock state: visibleModels marks exactly the unavailable ones serverLocked.
      expect(visible.filter((m) => m.serverLocked).map((m) => m.id)).toEqual(locked)
      expect(visible.filter((m) => !m.serverLocked).map((m) => m.id)).toEqual(usable)
      for (const id of usable) {
        expect(isAnalysisAiAvailable(models, {}, 'enmaas', id, false, canUseServer, canUseFree)).toBe(true)
      }
      for (const id of locked) {
        expect(isAnalysisAiAvailable(models, {}, 'enmaas', id, false, canUseServer, canUseFree)).toBe(false)
      }
    })
  })

  describe('useProviderCatalog cache isolation & reset notification', () => {
    it('isolates cached catalogs per auth cacheKey and wakes mounted consumers on reset', async () => {
      let calls = 0
      getMock.mockImplementation(() => {
        calls++
        return Promise.resolve({
          providers: {
            [`prov${calls}`]: [{ id: `m-${calls}`, name: `M ${calls}`, provider: `prov${calls}` }],
          },
        } satisfies AiModelsResponse)
      })

      authState.username = 'alice'
      authState.isAdmin = false
      const { result, rerender } = renderHook(() => useProviderCatalog())
      await waitFor(() => expect(result.current.providerKeys).toEqual(['prov1']))

      // Switch user -> different cacheKey triggers a separate fetch.
      authState.username = 'bob'
      authState.isAdmin = true
      rerender()
      await waitFor(() => expect(result.current.providerKeys).toEqual(['prov2']))

      // Switching back to alice serves alice's cached catalog without refetching.
      authState.username = 'alice'
      authState.isAdmin = false
      rerender()
      expect(result.current.providerKeys).toEqual(['prov1'])
      expect(getMock).toHaveBeenCalledTimes(2)

      // resetProviderCatalogCache wakes the mounted consumer without a cacheKey change.
      act(() => {
        resetProviderCatalogCache()
      })
      await waitFor(() => expect(result.current.providerKeys).toEqual(['prov3']))
      expect(getMock).toHaveBeenCalledTimes(3)
    })

    it('refreshAdminProviderCatalog waits for the triggered catalog GET before resolving and usableModels ignores prototype keys', async () => {
      // Prototype keys on a plain object must never throw
      expect(usableModels({}, 'constructor', true, {})).toEqual([])
      expect(visibleModels({}, 'toString', false, {}, true, false)).toEqual([])

      let resolveReload!: (v: AiModelsResponse) => void
      let fetchCount = 0
      getMock.mockImplementation(() => {
        fetchCount++
        if (fetchCount === 1) {
          return Promise.resolve({
            providers: { openai: [{ id: 'm1', name: 'M1', provider: 'openai', credential_sources: ['server'] }] },
            provider_status: {},
          } satisfies AiModelsResponse)
        }
        return new Promise<AiModelsResponse>((r) => {
          resolveReload = r
        })
      })
      postMock.mockResolvedValue({ ok: true })

      const { result, unmount } = renderHook(() => useProviderCatalog())
      await waitFor(() => expect(result.current.providers.openai?.map((m) => m.id)).toEqual(['m1']))

      let settled = false
      const refreshPromise = refreshAdminProviderCatalog().then(() => {
        settled = true
      })

      // POST finishes, GET is still pending -> refreshPromise must stay unsettled
      await waitFor(() => expect(fetchCount).toBe(2))
      expect(settled).toBe(false)

      await act(async () => {
        resolveReload({
          providers: {
            openai: [
              { id: 'm1', name: 'M1', provider: 'openai', credential_sources: ['server'] },
              { id: 'm2', name: 'M2', provider: 'openai', credential_sources: ['server'] },
            ],
          },
          provider_status: {},
        })
        await refreshPromise
      })

      expect(settled).toBe(true)
      expect(getMock).toHaveBeenCalledTimes(2)
      await waitFor(() => expect(result.current.providers.openai?.map((m) => m.id)).toEqual(['m1', 'm2']))

      // A mid-flight reset whose first replacement fails (leaving the hook on
      // SETTLED_EMPTY_CATALOG) followed by a successful retry must wake mounted
      // hooks with the retried models; an active-generation failure still rejects.
      let resolveSuperseded!: (v: AiModelsResponse) => void
      let rejectMidFlight!: (e: Error) => void
      let resolveRetry!: (v: AiModelsResponse) => void
      getMock.mockImplementationOnce(() => new Promise<AiModelsResponse>((r) => { resolveSuperseded = r }))
      getMock.mockImplementationOnce(() => new Promise<AiModelsResponse>((_r, rej) => { rejectMidFlight = rej }))
      getMock.mockImplementationOnce(() => new Promise<AiModelsResponse>((r) => { resolveRetry = r }))

      let secondOutcome: 'pending' | 'resolved' | 'rejected' = 'pending'
      const secondRefresh = refreshAdminProviderCatalog()
        .then(() => { secondOutcome = 'resolved' })
        .catch(() => { secondOutcome = 'rejected' })

      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(3))
      act(() => {
        resetProviderCatalogCache()
      })
      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(4))
      // Mid-flight replacement fails -> hook settles to empty catalog
      await act(async () => {
        rejectMidFlight(new Error('transient error'))
        await Promise.resolve()
      })
      await waitFor(() => expect(result.current.providerKeys).toEqual([]))
      // Superseded request now settles -> refreshAdminProviderCatalog starts retry (call 5)
      await act(async () => {
        resolveSuperseded({ providers: {}, provider_status: {} })
        await Promise.resolve()
      })
      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(5))
      expect(secondOutcome).toBe('pending')

      // Retry succeeds -> refreshAdminProviderCatalog wakes hooks so models return
      await act(async () => {
        resolveRetry({
          providers: {
            openai: [{ id: 'm3', name: 'M3', provider: 'openai', credential_sources: ['server'] }],
          },
          provider_status: {},
        })
        await secondRefresh
      })
      expect(secondOutcome).toBe('resolved')
      await waitFor(() => expect(result.current.providers.openai?.map((m) => m.id)).toEqual(['m3']))

      // Active-generation reload failure rejects so callers can surface the error
      getMock.mockRejectedValueOnce(new Error('sidecar unavailable'))
      await act(async () => {
        await expect(refreshAdminProviderCatalog()).rejects.toThrow('sidecar unavailable')
      })
      unmount()
    })

    it('reports an empty catalog as loaded, a failed fetch as not loaded, and reuses the warm cache until reset', async () => {
      // An answer with no providers is an answer; a failed request says nothing.
      getMock.mockImplementation(async () => ({ providers: {}, provider_status: {} }))
      const empty = renderHook(() => useProviderCatalog())
      await waitFor(() => expect(empty.result.current.settled).toBe(true))
      expect(empty.result.current.loaded).toBe(true)
      expect(empty.result.current.providerKeys).toEqual([])
      empty.unmount()

      act(() => resetProviderCatalogCache())
      getMock.mockRejectedValue(new Error('503 Service Unavailable'))
      const failed = renderHook(() => useProviderCatalog())
      await waitFor(() => expect(failed.result.current.settled).toBe(true))
      expect(failed.result.current.loaded).toBe(false)
      expect(failed.result.current.providerKeys).toEqual([])
      failed.unmount()

      // A successful catalog is cached: a later mount reads it without refetching.
      act(() => resetProviderCatalogCache())
      getMock.mockReset()
      getMock.mockResolvedValue({ providers: { openai: [{ id: 'gpt-5', name: 'GPT-5' }] } })
      const mounted = renderHook(() => useProviderCatalog())
      await waitFor(() => expect(mounted.result.current.providerKeys).toEqual(['openai']))
      expect(getMock).toHaveBeenCalledTimes(1)
      const later = renderHook(() => useProviderCatalog())
      expect(later.result.current.providerKeys).toEqual(['openai'])
      expect(getMock).toHaveBeenCalledTimes(1)

      // resetProviderCatalogCache wakes the mounted consumer with a refetch.
      act(() => resetProviderCatalogCache())
      await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2))
    })
  })
})

describe('shared catalog fetch dedupe', () => {
  it('shares one /api/ai-models request across concurrent catalog consumers', async () => {
    const pending: Array<(value: unknown) => void> = []
    getMock.mockImplementation(() => new Promise((resolve) => pending.push(resolve)))
    act(() => resetProviderCatalogCache())

    const a = renderHook(() => useProviderCatalog())
    const b = renderHook(() => useEnabledProviders())

    expect(getMock).toHaveBeenCalledTimes(1)
    expect(getMock).toHaveBeenCalledWith('/api/ai-models')

    await act(async () => {
      for (const resolve of pending) {
        resolve({
          providers: {
            openai: [{ id: 'gpt-5', name: 'GPT-5' }],
            claude: [],
            gemini: [],
          },
          provider_status: {
            openai: { has_api_key: true, modelListingSupported: true, model_count: 1 },
          },
        })
      }
    })

    await waitFor(() => {
      expect(a.result.current.enabled).toEqual(['openai'])
      expect(b.result.current).toEqual(['openai'])
      expect(a.result.current.providerStatus.openai?.has_api_key).toBe(true)
    })

    expect(getMock).toHaveBeenCalledTimes(1)
    a.unmount()
    b.unmount()
  })

  it('drops case-distinct provider variants instead of overwriting one with the other', async () => {
    getMock.mockImplementation(async () => ({
      providers: {
        Foo: [{ id: 'foo-model', credential_sources: ['server'], verified: true }],
        foo: [{ id: 'other-model', credential_sources: ['server'], verified: true }],
        openai: [{ id: 'gpt-5', credential_sources: ['server'], verified: true }],
      },
      provider_status: {
        Foo: { has_api_key: true, modelListingSupported: true },
        foo: { has_api_key: true, modelListingSupported: false },
      },
    }))
    act(() => resetProviderCatalogCache())
    const { result } = renderHook(() => useProviderCatalog())
    // Ambiguous case-variant IDs are unusable downstream (the backend
    // refuses ambiguous case-insensitive matches) — hide both rather than
    // letting one silently win.
    await waitFor(() => expect(result.current.providerKeys).toEqual(['openai']))
    expect(result.current.providers.foo).toBeUndefined()
    expect(result.current.providerStatus.foo).toBeUndefined()
  })
})

describe('resetProviderCatalogCache race guards', () => {
  it('ignores a pre-reset response while the refreshed request is pending', async () => {
    const pending: Array<(value: unknown) => void> = []
    getMock.mockImplementation(() => new Promise((resolve) => pending.push(resolve)))
    act(() => resetProviderCatalogCache())
    const { result, unmount } = renderHook(() => useProviderCatalog())
    expect(getMock).toHaveBeenCalledTimes(1)
    expect(getMock).toHaveBeenCalledWith('/api/ai-models')

    await act(async () => {
      resetProviderCatalogCache()
      // Stale pre-reset answer arrives after the reset was issued.
      pending[0]({ providers: { claude: [{ id: 'old' }] } })
      await Promise.resolve()
    })
    // Generation guard discards the stale answer; the hook stays empty until refreshed.
    expect(result.current.providerKeys).toEqual([])
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2))

    await act(async () => {
      pending[1]({ providers: { openai: [{ id: 'new' }] } })
    })
    expect(result.current.providerKeys).toEqual(['openai'])
    // A later mount reads the committed fresh catalog without refetching.
    const second = renderHook(() => useProviderCatalog())
    expect(second.result.current.providerKeys).toEqual(['openai'])
    expect(getMock).toHaveBeenCalledTimes(2)
    second.unmount()
    unmount()
  })

  it('keeps the refreshed catalog when the old response arrives last', async () => {
    const pending: Array<(value: unknown) => void> = []
    getMock.mockImplementation(() => new Promise((resolve) => pending.push(resolve)))
    act(() => resetProviderCatalogCache())
    const { result, unmount } = renderHook(() => useProviderCatalog())
    expect(getMock).toHaveBeenCalledTimes(1)

    act(() => resetProviderCatalogCache())
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2))

    // Fresh answer commits first...
    await act(async () => {
      pending[1]({ providers: { openai: [{ id: 'new' }] } })
    })
    expect(result.current.providerKeys).toEqual(['openai'])

    // ...then the stale pre-reset answer arrives last and must not overwrite it.
    await act(async () => {
      pending[0]({ providers: { claude: [{ id: 'old' }] } })
    })
    expect(result.current.providerKeys).toEqual(['openai'])
    unmount()
  })
})

describe('session support (session_supported refusal)', () => {
  const providers: Record<string, AiModel[]> = {
    enmaas: [
      { id: 'listed-only', name: 'Listed only', provider: 'EnMaaS', credential_sources: ['server'], verified: true, session_supported: false },
      { id: 'usable', name: 'Usable', provider: 'EnMaaS', credential_sources: ['server'], verified: true, session_supported: true },
    ],
  }

  it('a pair the sidecar would refuse is not available even when it is listed', () => {
    // A saved or preselected NO SESSION pair must not leave Start enabled.
    expect(isAnalysisAiAvailable(providers, {}, 'enmaas', 'listed-only', false)).toBe(false)
    expect(isAnalysisAiAvailable(providers, {}, 'enmaas', 'usable', false)).toBe(true)
  })

  it('the unverified-model bypass does not admit a refused listed row', () => {
    // A user key without a model listing allows free typing, but a listed row
    // the sidecar refuses still must not leave Start enabled.
    const status = { enmaas: { has_api_key: true, modelListingSupported: false } }
    expect(isAnalysisAiAvailable(providers, status, 'enmaas', 'listed-only', false)).toBe(false)
    expect(isAnalysisAiAvailable(providers, status, 'enmaas', 'typed-by-hand', false)).toBe(true)
  })

  it('a model without the flag is unaffected', () => {
    expect(
      isAnalysisAiAvailable(
        { enmaas: [{ id: 'plain', name: 'Plain', provider: 'EnMaaS', credential_sources: ['server'] }] },
        {},
        'enmaas',
        'plain',
        false,
      ),
    ).toBe(true)
  })
})

describe('isModelReasoningSupported', () => {
  it('returns true, false, or undefined based on catalog reasoning metadata (case-insensitive provider)', () => {
    const providers: Record<string, AiModel[]> = {
      openai: [
        { id: 'o3', name: 'o3', provider: 'openai', reasoning: true },
        { id: 'gpt-4o', name: 'GPT-4o', provider: 'openai', reasoning: false },
        { id: 'unknown', name: 'Unknown', provider: 'openai' },
      ],
    }
    expect(isModelReasoningSupported(providers, 'OpenAI', 'o3')).toBe(true)
    expect(isModelReasoningSupported(providers, 'openai', 'gpt-4o')).toBe(false)
    expect(isModelReasoningSupported(providers, 'openai', 'unknown')).toBeUndefined()
    expect(isModelReasoningSupported(providers, 'missing', 'o3')).toBeUndefined()
  })
})

describe('pure catalog invariants', () => {
  it.each(['__proto__', 'constructor', 'toString', 'valueOf', 'hasOwnProperty'])(
    'prototype key %s never crashes or leaks inherited properties across pure lookups',
    (protoKey) => {
      const emptyProviders: Record<string, AiModel[]> = {}
      const emptyStatus: Record<string, ProviderStatus> = {}

      expect(isModelReasoningSupported(emptyProviders, protoKey, 'm1')).toBeUndefined()
      expect(allowsUnverified(emptyStatus, protoKey, false)).toBe(false)
      expect(usableModels(emptyProviders, protoKey, false, emptyStatus)).toEqual([])
      expect(visibleModels(emptyProviders, protoKey, false, emptyStatus, true, false)).toEqual([])
      expect(isAnalysisAiAvailable(emptyProviders, emptyStatus, protoKey, 'm1', false)).toBe(false)
      expect(analysisAiUnavailablePart(emptyProviders, emptyStatus, protoKey, 'm1')).toBe('provider')
      expect(formatProviderLabel(protoKey, {}, {})).toBe(protoKey)

      const folded = foldCatalogKeys(Object.assign(Object.create(null), { [protoKey]: [1] }) as Record<string, number[]>)
      expect(Object.getPrototypeOf(folded.folded)).toBeNull()
      expect(Object.getPrototypeOf(folded.originalIds)).toBeNull()
      expect(folded.folded[protoKey.toLowerCase()]).toEqual([1])
      expect(folded.originalIds[protoKey.toLowerCase()]).toBe(protoKey)
    },
  )

  it.each<{
    name: string
    input: Record<string, number[]> | undefined
    expectedKeys: string[]
    expectedOriginals: Record<string, string>
  }>([
    {
      name: 'undefined input returns empty null-prototype maps',
      input: undefined,
      expectedKeys: [],
      expectedOriginals: {},
    },
    {
      name: 'omits blank and whitespace-only keys',
      input: { '': [1], '   ': [2], OpenAI: [3] },
      expectedKeys: ['openai'],
      expectedOriginals: { openai: 'OpenAI' },
    },
    {
      name: 'drops 2-way and 3-way case-distinct collisions while retaining unambiguous keys',
      input: { Foo: [1], foo: [2], FOO: [3], Bar: [4], bar: [5], CleanGate: [6] },
      expectedKeys: ['cleangate'],
      expectedOriginals: { cleangate: 'CleanGate' },
    },
  ])('foldCatalogKeys: $name', ({ input, expectedKeys, expectedOriginals }) => {
    const { folded, originalIds } = foldCatalogKeys(input)
    expect(Object.keys(folded)).toEqual(expectedKeys)
    expect({ ...originalIds }).toEqual(expectedOriginals)
  })

  it.each<{
    name: string
    ids: string[]
    originalIds: Record<string, string> | undefined
    expected: Record<string, string>
  }>([
    {
      name: 'shared disambiguation hint falls back to raw IDs so every label stays unique',
      ids: ['google-vertex-claude', 'vertex-claude'],
      originalIds: undefined,
      expected: {
        'google-vertex-claude': 'Claude (google-vertex-claude)',
        'vertex-claude': 'Claude (vertex-claude)',
      },
    },
    {
      name: 'non-colliding hint stays readable while colliding hints fall back to IDs',
      ids: ['claude', 'google-vertex-claude', 'vertex-claude'],
      originalIds: undefined,
      expected: {
        claude: 'Claude (Default)',
        'google-vertex-claude': 'Claude (google-vertex-claude)',
        'vertex-claude': 'Claude (vertex-claude)',
      },
    },
    {
      name: 'disambiguated hint colliding with a custom provider base label resolves uniquely',
      ids: ['google', 'google-vertex', 'Gemini (API)'],
      originalIds: { 'gemini (api)': 'Gemini (API)' },
      expected: {
        google: 'Gemini (google)',
        'google-vertex': 'Gemini (Vertex)',
        'gemini (api)': 'Gemini (API) (gemini (api))',
      },
    },
    {
      name: 'chained fallback collision with another custom provider base label keeps every pick distinct',
      ids: ['google', 'google-vertex', 'Gemini (API)', 'Gemini (google)'],
      originalIds: {
        'gemini (api)': 'Gemini (API)',
        'gemini (google)': 'Gemini (google)',
      },
      expected: {
        google: 'Gemini (google)',
        'google-vertex': 'Gemini (Vertex)',
        'gemini (api)': 'Gemini (API) (gemini (api))',
        'gemini (google)': 'Gemini (google) (gemini (google))',
      },
    },
  ])('disambiguateProviderLabels uniqueness: $name', ({ ids, originalIds, expected }) => {
    const resolved = disambiguateProviderLabels(ids, originalIds)
    expect({ ...resolved }).toEqual(expected)
    const values = Object.values(resolved)
    expect(new Set(values).size).toBe(values.length)
  })

  it.each([
    { provider: 'openai', model: 'gpt-5', expectedOverride: { ai_provider: 'openai', ai_model: 'gpt-5' }, expectedLabel: 'OpenAI / gpt-5' },
    { provider: '  openai  ', model: '  gpt-5  ', expectedOverride: { ai_provider: 'openai', ai_model: 'gpt-5' }, expectedLabel: 'OpenAI / gpt-5' },
    { provider: '   ', model: 'gpt-5', expectedOverride: {}, expectedLabel: '' },
    { provider: 'openai', model: '   ', expectedOverride: {}, expectedLabel: 'OpenAI' },
  ])('completeAiPairOverride & formatProviderModelLabel trim (%s / %s)', ({ provider, model, expectedOverride, expectedLabel }) => {
    expect(completeAiPairOverride(provider, model)).toEqual(expectedOverride)
    expect(formatProviderModelLabel(provider, model)).toBe(expectedLabel)
  })

  it.each([
    {
      name: 'missing provider reports provider even if status has an entry',
      providers: {} as Record<string, AiModel[]>,
      status: { custom: { has_api_key: true, modelListingSupported: false } } as Record<string, ProviderStatus>,
      provider: 'custom',
      model: 'm1',
      canUseServer: true,
      canUseFree: false,
      expected: 'provider',
    },
    {
      name: 'blank provider reports provider',
      providers: { openai: [] } as Record<string, AiModel[]>,
      status: {} as Record<string, ProviderStatus>,
      provider: '   ',
      model: 'm1',
      canUseServer: true,
      canUseFree: false,
      expected: 'provider',
    },
    {
      name: 'listed model with session_supported=false reports session (ignoring stray spaces)',
      providers: {
        enmaas: [{ id: 'no-sess', name: 'No Sess', provider: 'enmaas', credential_sources: ['server'], session_supported: false }],
      } as Record<string, AiModel[]>,
      status: {} as Record<string, ProviderStatus>,
      provider: 'EnMaaS',
      model: ' no-sess ',
      canUseServer: true,
      canUseFree: false,
      expected: 'session',
    },
    {
      name: 'listed provider with missing or locked model reports model',
      providers: {
        enmaas: [{ id: 'paid', name: 'Paid', provider: 'enmaas', credential_sources: ['server'], session_supported: false }],
      } as Record<string, AiModel[]>,
      status: {} as Record<string, ProviderStatus>,
      provider: 'enmaas',
      model: 'paid',
      canUseServer: false,
      canUseFree: false,
      expected: 'model',
    },
  ])('analysisAiUnavailablePart: $name', ({ providers, status, provider, model, canUseServer, canUseFree, expected }) => {
    expect(analysisAiUnavailablePart(providers, status, provider, model, canUseServer, canUseFree)).toBe(expected)
  })

  it.each([
    {
      name: 'valid primary without peers is available',
      primary: { ai_provider: 'openai', ai_model: 'paid' },
      peers: [] as Array<{ ai_provider: string; ai_model: string }>,
      enablePeers: false,
      forceServer: false,
      canUseServer: true,
      canUseFree: false,
      deferPrimary: false,
      expectedUnavailable: false,
    },
    {
      name: 'deferred empty primary without peers is available',
      primary: { ai_provider: '', ai_model: '' },
      peers: [],
      enablePeers: false,
      forceServer: false,
      canUseServer: false,
      canUseFree: false,
      deferPrimary: true,
      expectedUnavailable: false,
    },
    {
      name: 'enabled peers with empty list is unavailable even when primary is deferred',
      primary: { ai_provider: '', ai_model: '' },
      peers: [],
      enablePeers: true,
      forceServer: false,
      canUseServer: true,
      canUseFree: false,
      deferPrimary: true,
      expectedUnavailable: true,
    },
    {
      name: 'enabled peers fail when any peer lacks required grant',
      primary: { ai_provider: 'openai', ai_model: 'free' },
      peers: [
        { ai_provider: 'openai', ai_model: 'free' },
        { ai_provider: 'openai', ai_model: 'paid' },
      ],
      enablePeers: true,
      forceServer: true,
      canUseServer: false,
      canUseFree: true,
      deferPrimary: false,
      expectedUnavailable: true,
    },
    {
      name: 'enabled peers succeed when all peers satisfy free grant under forceServer',
      primary: { ai_provider: 'openai', ai_model: 'free' },
      peers: [{ ai_provider: 'openai', ai_model: 'free' }],
      enablePeers: true,
      forceServer: true,
      canUseServer: false,
      canUseFree: true,
      deferPrimary: false,
      expectedUnavailable: false,
    },
  ])('isAnalysisFormAiUnavailable: $name', ({ primary, peers, enablePeers, forceServer, canUseServer, canUseFree, deferPrimary, expectedUnavailable }) => {
    const providers: Record<string, AiModel[]> = {
      openai: [
        { id: 'paid', name: 'Paid', provider: 'openai', credential_sources: ['server'], verified: true },
        { id: 'free', name: 'Free', provider: 'openai', credential_sources: ['server'], verified: true, free: true },
      ],
    }
    expect(
      isAnalysisFormAiUnavailable(providers, {}, primary, peers, enablePeers, forceServer, canUseServer, canUseFree, deferPrimary),
    ).toBe(expectedUnavailable)
  })

  it.each([
    {
      name: 'unverified server model is promoted to verified under forceServer when server grant holds',
      forceServer: true,
      status: {} as Record<string, ProviderStatus>,
      expectedVerified: [true],
    },
    {
      name: 'unverified server model is hidden when forceServer=false and listing is supported',
      forceServer: false,
      status: { custom: { has_api_key: true, modelListingSupported: true } } as Record<string, ProviderStatus>,
      expectedVerified: [],
    },
    {
      name: 'unverified server model stays unverified when forceServer=false and allowsUnverified holds',
      forceServer: false,
      status: { custom: { has_api_key: true, modelListingSupported: false } } as Record<string, ProviderStatus>,
      expectedVerified: [false],
    },
  ])('usableModels unverified handling: $name', ({ forceServer, status, expectedVerified }) => {
    const providers: Record<string, AiModel[]> = {
      custom: [{ id: 'm1', name: 'M1', provider: 'custom', credential_sources: ['server'], verified: false }],
    }
    expect(usableModels(providers, 'custom', forceServer, status, true, false).map((m) => m.verified)).toEqual(expectedVerified)
  })

  it.each([
    { sources: ['user'] as const, manualUser: false, forceServer: false, expected: 'User' },
    { sources: ['server'] as const, manualUser: false, forceServer: false, expected: 'Server' },
    { sources: ['user', 'server'] as const, manualUser: false, forceServer: false, expected: 'User + Server' },
    { sources: ['user', 'server'] as const, manualUser: true, forceServer: true, expected: 'Server' },
  ])('credentialLabel($sources, manualUser=$manualUser, forceServer=$forceServer) -> $expected', ({ sources, manualUser, forceServer, expected }) => {
    const models: AiModel[] = [{ id: 'm1', name: 'M1', provider: 'openai', credential_sources: [...sources] }]
    expect(credentialLabel(models, manualUser, forceServer)).toBe(expected)
  })
})
