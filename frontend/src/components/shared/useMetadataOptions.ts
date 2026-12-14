import { useEffect, useState } from 'react'
import { api } from '@/lib/api'
import type { FilterMetadataOptionsResponse } from '@/types'

export interface MetadataOptions {
  teams: string[]
  tiers: string[]
  versions: string[]
  allLabels: string[]
}

const EMPTY_OPTIONS: MetadataOptions = { teams: [], tiers: [], versions: [], allLabels: [] }

/** Fetches distinct metadata filter options across analyses and jobs from the API. */
export function useMetadataOptions(): { options: MetadataOptions; loadError: boolean; loaded: boolean } {
  const [options, setOptions] = useState<MetadataOptions>(EMPTY_OPTIONS)
  const [loadError, setLoadError] = useState(false)
  const [loaded, setLoaded] = useState(false)

  useEffect(() => {
    let cancelled = false
    api.get<FilterMetadataOptionsResponse>('/api/filters/metadata-options').then((data) => {
      if (cancelled) return
      setLoadError(false)
      const teams = new Set<string>(data?.teams ?? [])
      const tiers = new Set<string>((data?.tiers ?? []).map(String))
      const versions = new Set<string>(data?.versions ?? [])
      const allLabels = new Set<string>(data?.labels ?? [])
      setOptions({
        teams: [...teams].sort(),
        tiers: [...tiers].sort((a, b) => {
          const na = Number(a), nb = Number(b)
          if (!isNaN(na) && !isNaN(nb)) return na - nb
          if (!isNaN(na)) return -1
          if (!isNaN(nb)) return 1
          return a.localeCompare(b)
        }),
        versions: [...versions].sort(),
        allLabels: [...allLabels].sort(),
      })
      setLoaded(true)
    }).catch(() => {
      if (!cancelled) {
        setLoadError(true)
        setLoaded(true)
      }
    })
    return () => { cancelled = true }
  }, [])

  return { options, loadError, loaded }
}
