import { useCallback, useState } from 'react'
import { api, extractApiDetail } from '@/lib/api'
import { dedupeStrings } from '@/lib/greenwaveDefaults'
import { pushScopeQuery, type PushScope } from '@/lib/pushScopes'
import type { ExporterPushResult } from '@/types'

/** True only for a fully successful push: the request returned a body, the
 * exporter reported success, and no per-failure errors came back. Used by
 * `AllReviewedPrompt` to decide whether a Greenwave push may be marked done:
 * partial errors or a failed roundtrip must stay visible.
 */
export function pushFullySucceeded(result: ExporterPushResult | null): boolean {
  return !!result?.success && (result.errors?.length ?? 0) === 0
}

/** Extra push inputs the generic exporter endpoint accepts beyond the scope. */
export interface ExporterPushExtras {
  subject_identifier?: string
  waiver_comment?: string
  product_version?: string
  testcase?: string | string[]
}

/**
 * POST /results/{job_id}/push/{plugin} — the ONLY place that builds this
 * request, for every exporter (reportportal, datadog, greenwave, …).
 * Scope params come from `pushScopeQuery`, so every caller gets an
 * identical URL. Extras are only sent when non-empty, except `waiver_comment`,
 * which is serialized whenever defined (including `''`) so clearing the field
 * explicitly suppresses any server-side default template. Greenwave WaiverDB
 * requires `subject_identifier`, `testcase`, and `product_version`, with an
 * optional `waiver_comment`, while non-gating exporters (reportportal, datadog)
 * omit them. Any non-empty `waiver_comment` is appended by the server to the
 * composed WaiverDB comment (pusher name, reviewers, source link, classification).
 *
 * The response is exporter-specific: pass the plugin's result type
 * (`ReportPortalPushResult`, `DatadogPushResult`, …); `ExporterPushResult`
 * is the default.
 */
export function pushToExporter<T = ExporterPushResult>(
  jobId: string,
  plugin: string,
  scope: PushScope = {},
  extra?: ExporterPushExtras,
): Promise<T> {
  const params = new URLSearchParams(pushScopeQuery(scope).slice(1))
  const subject = extra?.subject_identifier?.trim()
  if (subject) params.set('subject_identifier', subject)
  if (extra?.waiver_comment !== undefined) {
    params.set('waiver_comment', extra.waiver_comment.trim())
  }
  const productVersion = extra?.product_version?.trim()
  if (productVersion) params.set('product_version', productVersion)
  const rawTestcases = Array.isArray(extra?.testcase)
    ? extra.testcase
    : extra?.testcase !== undefined
      ? [extra.testcase]
      : []
  for (const tc of dedupeStrings(rawTestcases)) {
    params.append('testcase', tc)
  }
  const qs = params.toString()
  return api.post<T>(`/results/${jobId}/push/${plugin}${qs ? `?${qs}` : ''}`)
}

/**
 * Push-state wrapper around `pushToExporter` for components that render
 * the outcome themselves (e.g. the Greenwave push form). Callers that need
 * the raw rejection (gate messages) call `pushToExporter` directly.
 */
export function useExporterPush({ jobId, plugin, childJobName, childBuildNumber }: {
  jobId: string
  plugin: string
  childJobName?: string
  childBuildNumber?: number
}) {
  const [pushing, setPushing] = useState(false)
  const [result, setResult] = useState<ExporterPushResult | null>(null)
  const [error, setError] = useState<string | null>(null)

  const push = useCallback(async (extra?: ExporterPushExtras) => {
    setPushing(true)
    setError(null)
    setResult(null)
    try {
      const res = await pushToExporter(jobId, plugin, { childJobName, childBuildNumber }, extra)
      setResult(res)
      return res
    } catch (err) {
      // A 422 prerequisite message (e.g. missing required Greenwave waiver fields) must reach the UI as the server's detail text.
      setError(extractApiDetail(err) ?? 'Push failed')
      return null
    } finally {
      setPushing(false)
    }
  }, [jobId, plugin, childJobName, childBuildNumber])

  const reset = useCallback(() => {
    setResult(null)
    setError(null)
  }, [])

  return { push, pushing, result, error, reset }
}
