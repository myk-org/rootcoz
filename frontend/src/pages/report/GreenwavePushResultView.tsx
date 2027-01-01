import { CheckCircle2, AlertTriangle, XCircle } from 'lucide-react'
import type { ExporterPushResult } from '@/types'
import { greenwavePushState } from './greenwavePushState'

function extractWaiverIds(details?: Record<string, unknown>): string[] {
  const raw = details?.waiver_ids
  if (!Array.isArray(raw)) return []
  return raw
    .filter((id): id is string | number => typeof id === 'string' || typeof id === 'number')
    .map(String)
}

/**
 * The one Greenwave WaiverDB push result display: failure (red), partial/no-op
 * (amber), and success (green) with waived count, optional waiver IDs, message,
 * and errors. Rendered inside GreenwavePushForm wherever a push was attempted.
 */
export function GreenwavePushResultView({ result, error }: {
  result: ExporterPushResult | null
  error: string | null
}) {
  const state = greenwavePushState(result, error)
  if (!state) return null

  const waived = result?.waived ?? 0
  const waiverIds = extractWaiverIds(result?.details)
  const hasResultErrors = (result?.errors?.length ?? 0) > 0
  const icon =
    state.outcome === 'failure' ? <XCircle className="h-5 w-5 text-signal-red" />
    : state.outcome === 'success' ? <CheckCircle2 className="h-5 w-5 text-signal-green" />
    : <AlertTriangle className="h-5 w-5 text-signal-orange" />

  return (
    <div
      role={state.outcome === 'success' ? 'status' : undefined}
      className="space-y-3 pt-2 min-w-0 text-xs text-text-tertiary"
    >
      <p className="flex items-center gap-2 text-sm font-medium text-text-primary">
        {icon}
        {state.title}
      </p>
      {error ? (
        <p className="break-words text-signal-red" role="alert">{error}</p>
      ) : result && (
        <>
          {hasResultErrors && (
            <ul className="list-disc pl-4 space-y-1 text-signal-orange" role="alert">
              {result.errors!.map((e, i) => (
                <li key={i} className="break-words">{e}</li>
              ))}
            </ul>
          )}
          <div className="flex flex-wrap gap-x-4 gap-y-0.5">
            <span>Waived: {waived}</span>
            {waiverIds.length > 0 && <span>Waiver IDs: {waiverIds.join(', ')}</span>}
          </div>
          {result.message && <p>{result.message}</p>}
        </>
      )}
    </div>
  )
}
