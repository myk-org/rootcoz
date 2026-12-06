import type { ExporterPushResult } from '@/types'

export const GREENWAVE_ROOT_ONLY_SCOPE_NOTE =
  "This submits a waiver for the root result only. Failures of child jobs are pushed from each child's own row."

export type GreenwavePushOutcome = 'failure' | 'noop' | 'success'

export interface GreenwavePushState {
  outcome: GreenwavePushOutcome
  title: string
}

/**
 * Maps a Greenwave WaiverDB push roundtrip to one of three result states —
 * the single source for every Greenwave result display.
 */
export function greenwavePushState(
  result: ExporterPushResult | null,
  error: string | null,
): GreenwavePushState | null {
  if (result === null && !error) return null
  if (error || (result !== null && !result.success)) {
    return { outcome: 'failure', title: 'Failed to submit waiver to Greenwave.' }
  }
  if (result !== null && (result.waived ?? 0) > 0) {
    return { outcome: 'success', title: 'Submitted waiver to Greenwave.' }
  }
  return { outcome: 'noop', title: 'No waiver was submitted to Greenwave.' }
}
