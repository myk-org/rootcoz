import { useEffect, useRef, useCallback, useReducer, type ReactNode } from 'react'
import { api } from '@/lib/api'
import type { CommentEnrichment } from '@/types'
import {
  DispatchCtx,
  RefreshCustomActionsCtx,
  RefreshEnrichmentsCtx,
  StateCtx,
  initialState,
  reportReducer,
} from './reportState'

export function ReportProvider({ children }: { children: ReactNode }) {
  const [state, dispatch] = useReducer(reportReducer, initialState)
  const mountedRef = useRef(true)
  const enrichmentSeqRef = useRef(0)
  const enrichmentInFlightRef = useRef(false)
  const pendingEnrichmentJobIdRef = useRef<string | null>(null)
  const customActionsGenRef = useRef(0)
  const activeCustomActionsJobIdRef = useRef<string | null>(null)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const refreshCustomActions = useCallback(async (targetJobId: string) => {
    if (!targetJobId) return
    activeCustomActionsJobIdRef.current = targetJobId
    const gen = ++customActionsGenRef.current
    try {
      const data = await Promise.resolve().then(() => api.getJobCustomActions(targetJobId))
      if (
        !mountedRef.current ||
        activeCustomActionsJobIdRef.current !== targetJobId ||
        gen !== customActionsGenRef.current ||
        !data
      ) {
        return
      }
      if (data.job_id && data.job_id !== targetJobId) return
      dispatch({ type: 'SET_CUSTOM_ACTIONS', payload: data })
    } catch {
      // best-effort refresh
    }
  }, [])

  const refreshEnrichments = useCallback((jobId: string) => {
    // Local function (not a self-referencing const) so the queued retry below
    // does not read the callback before its declaration.
    const request = (target: string) => {
      if (enrichmentInFlightRef.current) {
        // Record the latest request so it runs when the current one finishes.
        // Advance the sequence counter to invalidate the current in-flight response
        // so stale data does not overwrite state.
        pendingEnrichmentJobIdRef.current = target
        enrichmentSeqRef.current += 1
        return
      }
      enrichmentInFlightRef.current = true
      pendingEnrichmentJobIdRef.current = null
      const seq = ++enrichmentSeqRef.current
      void api.get<{ enrichments: Record<string, CommentEnrichment[]> }>(`/results/${target}/enrich-comments`)
        .then((res) => {
          if (seq === enrichmentSeqRef.current) {
            dispatch({ type: 'SET_ENRICHMENTS', payload: res.enrichments ?? {} })
          }
        })
        .catch(() => {})
        .finally(() => {
          enrichmentInFlightRef.current = false
          const pending = pendingEnrichmentJobIdRef.current
          if (pending) {
            pendingEnrichmentJobIdRef.current = null
            request(pending)
          }
        })
    }
    request(jobId)
  }, [])

  return (
    <StateCtx.Provider value={state}>
      <DispatchCtx.Provider value={dispatch}>
        <RefreshEnrichmentsCtx.Provider value={refreshEnrichments}>
          <RefreshCustomActionsCtx.Provider value={refreshCustomActions}>
            {children}
          </RefreshCustomActionsCtx.Provider>
        </RefreshEnrichmentsCtx.Provider>
      </DispatchCtx.Provider>
    </StateCtx.Provider>
  )
}
