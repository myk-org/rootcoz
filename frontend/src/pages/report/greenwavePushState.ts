import type { ExporterPushResult } from '@/types'

export const GREENWAVE_ROOT_ONLY_SCOPE_NOTE =
  "This submits a waiver for the root result only. Failures of child jobs are pushed from each child's own row."

export type GreenwavePushOutcome = 'failure' | 'partial' | 'noop' | 'success'

export interface GreenwavePushState {
  outcome: GreenwavePushOutcome
  title: string
}

/**
 * Maps a Greenwave WaiverDB push roundtrip to one of four result states —
 * the single source for every Greenwave result display.
 */
export function greenwavePushState(
  result: ExporterPushResult | null,
  error: string | null,
): GreenwavePushState | null {
  if (result === null && !error) return null
  if (error) {
    return { outcome: 'failure', title: 'Failed to submit waiver to Greenwave.' }
  }
  if (result !== null) {
    const waived = result.waived ?? 0
    const hasErrors = (result.errors?.length ?? 0) > 0
    if (!result.success) {
      if (waived > 0) {
        return { outcome: 'partial', title: 'Some waivers failed to submit to Greenwave.' }
      }
      return { outcome: 'failure', title: 'Failed to submit waiver to Greenwave.' }
    }
    if (waived > 0) {
      if (hasErrors) {
        return { outcome: 'partial', title: 'Some waivers failed to submit to Greenwave.' }
      }
      return {
        outcome: 'success',
        title:
          waived > 1
            ? 'Submitted waivers to Greenwave.'
            : 'Submitted waiver to Greenwave.',
      }
    }
  }
  return { outcome: 'noop', title: 'No waiver was submitted to Greenwave.' }
}
