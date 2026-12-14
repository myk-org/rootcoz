import { renderHook, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useMetadataOptions } from '@/components/shared/useMetadataOptions'

const apiGet = vi.fn()
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return { ...actual, api: { get: (...args: unknown[]) => apiGet(...args) } }
})

describe('useMetadataOptions', () => {
  afterEach(() => {
    apiGet.mockReset()
  })

  it('folds one metadata-options fetch into deduped, sorted options', async () => {
    apiGet.mockResolvedValue({
      teams: ['storage', 'compute', 'storage'],
      tiers: ['10', '9'],
      versions: ['8.3.4', '8.2.4'],
      labels: ['repo-ga', 'repo-stage', 'repo-ga'],
    })

    const { result } = renderHook(() => useMetadataOptions())

    await waitFor(() => expect(result.current.options.teams).toEqual(['compute', 'storage']))
    expect(apiGet).toHaveBeenCalledTimes(1)
    expect(apiGet).toHaveBeenCalledWith('/api/filters/metadata-options')
    // Tiers sort numerically, so "9" precedes "10" — the filter bar's order.
    expect(result.current.options.tiers).toEqual(['9', '10'])
    expect(result.current.options.versions).toEqual(['8.2.4', '8.3.4'])
    expect(result.current.options.allLabels).toEqual(['repo-ga', 'repo-stage'])
    expect(result.current.loadError).toBe(false)
  })

  it('reports a failed fetch without pretending it has options', async () => {
    apiGet.mockRejectedValue(new Error('API error 500: boom'))

    const { result } = renderHook(() => useMetadataOptions())

    await waitFor(() => expect(result.current.loadError).toBe(true))
    expect(result.current.options).toEqual({
      teams: [],
      tiers: [],
      versions: [],
      allLabels: [],
    })
  })
})
