import { useEffect, useId, useMemo, useState, type ReactNode } from 'react'
import { AlertTriangle, CheckCircle2, CheckSquare, Loader2, Square, Upload } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { api, extractApiDetail } from '@/lib/api'
import { useAuth } from '@/lib/auth'
import { useSubmitGuard } from '@/lib/useSubmitGuard'
import { formatTimestamp } from '@/lib/utils'
import {
  composeGreenwaveCommentPreview,
  dedupeStrings,
  hasValidWaiverConfig,
  sanitizeGatingFreeText,
  summarizeGreenwaveScopeReviews,
} from '@/lib/greenwaveDefaults'
import { useReportState } from './reportState'
import { pushFullySucceeded, useExporterPush } from './useExporterPush'
import { greenwavePushState } from './greenwavePushState'
import { GreenwavePushResultView } from './GreenwavePushResultView'
import type {
  ExporterPushResult,
  GreenwaveStatusResponse,
  GreenwaveTestcaseStatus,
} from '@/types'

interface GreenwavePushFormProps {
  jobId: string
  childJobName?: string
  childBuildNumber?: number
  /** Called after a push roundtrip; receives the result (null when the request failed). */
  onPushed?: (result: ExporterPushResult | null) => void
  /** Called when the user dismisses the confirmation view after a successful push. */
  onDone?: () => void
  /** Secondary actions rendered beside the Push button in the pinned footer (e.g. Cancel). */
  footerActions?: ReactNode
  /** When true, splits into a scrollable body and a pinned bottom footer (for dialogs). */
  scrollable?: boolean
}

const TESTCASE_LIST_CLASS =
  'space-y-1 rounded-md border border-border-default bg-surface-elevated p-1.5'

const AMBER_BANNER_CLASS =
  'rounded-md border border-signal-amber/30 bg-signal-amber/10 px-2.5 py-1.5 text-xs text-signal-amber'

const WAIVED_COMMENT_PREVIEW_CHARS = 400

function extractStringList(raw: unknown): string[] {
  if (!Array.isArray(raw)) return []
  return dedupeStrings(raw.filter((v): v is string => typeof v === 'string'))
}

/**
 * Shared Greenwave WaiverDB push form used by both `GreenwaveButton` and
 * `AllReviewedPrompt`. Displays the job's read-only waiver metadata, a
 * multi-select testcase checklist (all selected by default), an optional
 * `Additional comment` input, and a read-only live-updating `Waiver comment` preview.
 */
export function GreenwavePushForm({
  jobId,
  childJobName,
  childBuildNumber,
  onPushed,
  onDone,
  footerActions,
  scrollable = false,
}: GreenwavePushFormProps) {
  const uid = useId()
  const { username } = useAuth()
  const {
    result: reportResult,
    capabilities,
    classifications,
    reviews,
    waiver,
  } = useReportState()
  const { push, pushing, result, error, reset } = useExporterPush({
    jobId,
    plugin: 'greenwave',
    childJobName,
    childBuildNumber,
  })
  const guardSubmit = useSubmitGuard()

  const scopeKey = `${jobId}:${childJobName ?? ''}:${childBuildNumber ?? ''}`

  useEffect(() => {
    reset()
  }, [scopeKey, reset])

  const hasWaiver = hasValidWaiverConfig(waiver)
  const availableTestcases = useMemo(
    () => (hasWaiver ? dedupeStrings(waiver.testcases) : []),
    [hasWaiver, waiver],
  )

  const [statusRetryCount, setStatusRetryCount] = useState(0)
  const [statusResult, setStatusResult] = useState<{
    scopeKey: string
    retry: number
    data: GreenwaveStatusResponse | null
    error: string | null
  } | null>(null)

  useEffect(() => {
    if (!hasWaiver) return
    let cancelled = false
    const currentScope = scopeKey
    const currentRetry = statusRetryCount

    api
      .get<GreenwaveStatusResponse>(`/api/results/${encodeURIComponent(jobId)}/greenwave-status`)
      .then((data) => {
        if (cancelled) return
        setStatusResult({ scopeKey: currentScope, retry: currentRetry, data, error: null })
      })
      .catch((err: unknown) => {
        if (cancelled) return
        const message =
          extractApiDetail(err) ??
          (err instanceof Error ? err.message : 'Failed to check existing waivers.')
        setStatusResult({ scopeKey: currentScope, retry: currentRetry, data: null, error: message })
      })

    return () => {
      cancelled = true
    }
  }, [hasWaiver, jobId, scopeKey, statusRetryCount])

  const currentStatus =
    statusResult &&
    statusResult.scopeKey === scopeKey &&
    statusResult.retry === statusRetryCount
      ? statusResult
      : null
  const statusLoading = hasWaiver && currentStatus === null
  const statusError = currentStatus?.error ?? null

  const statusByTestcase = useMemo(() => {
    const map = new Map<string, GreenwaveTestcaseStatus>()
    for (const entry of currentStatus?.data?.testcases ?? []) {
      map.set(entry.testcase, entry)
    }
    return map
  }, [currentStatus])

  const waivedTestcases = useMemo(
    () => availableTestcases.filter((tc) => statusByTestcase.get(tc)?.waived === true),
    [availableTestcases, statusByTestcase],
  )

  const unwaivedTestcases = useMemo(
    () => availableTestcases.filter((tc) => statusByTestcase.get(tc)?.waived !== true),
    [availableTestcases, statusByTestcase],
  )

  const defaultComment = useMemo(
    () =>
      composeGreenwaveCommentPreview({
        username,
        result: reportResult,
        capabilities,
        classifications,
        reviews,
        childJobName,
        childBuildNumber,
      }),
    [username, reportResult, capabilities, classifications, reviews, childJobName, childBuildNumber],
  )

  const reviewSummary = useMemo(
    () =>
      summarizeGreenwaveScopeReviews(
        reportResult,
        reviews,
        childJobName,
        childBuildNumber,
        capabilities,
      ),
    [reportResult, reviews, childJobName, childBuildNumber, capabilities],
  )

  // Scope-keyed selection, comment edits, and expanded waived comments reset cleanly across jobs.
  const [selectedByScope, setSelectedByScope] = useState<Record<string, string[]>>({})
  const [extraCommentByScope, setExtraCommentByScope] = useState<Record<string, string>>({})
  const [expandedCommentsByScope, setExpandedCommentsByScope] = useState<Record<string, string[]>>({})

  const expandedCommentSet = useMemo(
    () => new Set(expandedCommentsByScope[scopeKey] ?? []),
    [expandedCommentsByScope, scopeKey],
  )

  const toggleExpandedComment = (testcase: string) => {
    setExpandedCommentsByScope((prev) => {
      const current = prev[scopeKey] ?? []
      const next = current.includes(testcase)
        ? current.filter((tc) => tc !== testcase)
        : [...current, testcase]
      return { ...prev, [scopeKey]: next }
    })
  }

  const selectedTestcases = useMemo(() => {
    if (!Object.hasOwn(selectedByScope, scopeKey)) {
      return unwaivedTestcases
    }
    const chosen = new Set(selectedByScope[scopeKey])
    return unwaivedTestcases.filter((tc) => chosen.has(tc))
  }, [selectedByScope, scopeKey, unwaivedTestcases])

  const selectedSet = useMemo(() => new Set(selectedTestcases), [selectedTestcases])
  const extraComment = extraCommentByScope[scopeKey] ?? ''
  const cleanedExtra = sanitizeGatingFreeText(extraComment)
  const liveWaiverComment = cleanedExtra
    ? defaultComment
      ? `${defaultComment}\n${cleanedExtra}`
      : cleanedExtra
    : defaultComment

  const setSelectedForScope = (next: string[]) => {
    setSelectedByScope((prev) => ({ ...prev, [scopeKey]: next }))
  }

  const toggleTestcase = (testcase: string) => {
    const next = selectedSet.has(testcase)
      ? selectedTestcases.filter((tc) => tc !== testcase)
      : unwaivedTestcases.filter((tc) => tc === testcase || selectedSet.has(tc))
    setSelectedForScope(next)
  }

  const allWaived = !statusLoading && availableTestcases.length > 0 && unwaivedTestcases.length === 0
  const allSelected =
    unwaivedTestcases.length > 0 && selectedTestcases.length === unwaivedTestcases.length
  const autoReviewedNotice = reviewSummary.allAutoReviewed
    ? reviewSummary.totalFailures === 1
      ? 'This failure was auto-reviewed by RootCoz.'
      : `All ${reviewSummary.totalFailures} failures in this scope were auto-reviewed by RootCoz.`
    : `${reviewSummary.autoReviewedCount} of ${reviewSummary.totalFailures} failures in this scope were auto-reviewed by RootCoz.`

  const canPush = hasWaiver && !statusLoading && selectedTestcases.length > 0
  const pushDisabled = !canPush || pushing
  const disabledReason = !hasWaiver
    ? 'No waiver metadata attached to this job.'
    : statusLoading || allWaived
      ? null
      : selectedTestcases.length === 0
        ? 'Select at least one testcase to waive.'
        : null

  const handlePush = async () => {
    if (pushDisabled) return
    const pushScopeKey = scopeKey
    const pushRetry = statusRetryCount
    await guardSubmit(async () => {
      const res = await push({
        testcase: selectedTestcases,
        waiver_comment: cleanedExtra || undefined,
      })
      const waivedTestcases = extractStringList(res?.details?.waived_testcases)
      const failedTestcases = extractStringList(res?.details?.failed_testcases)
      if (waivedTestcases.length > 0 && failedTestcases.length > 0) {
        const rawWaiverIds = res?.details?.waiver_ids
        const waiverIds =
          Array.isArray(rawWaiverIds) &&
          rawWaiverIds.length === waivedTestcases.length &&
          rawWaiverIds.every((id): id is number => typeof id === 'number')
            ? rawWaiverIds
            : null
        const waivedIdByTc = new Map<string, number | null>()
        waivedTestcases.forEach((tc, idx) => {
          waivedIdByTc.set(tc, waiverIds ? waiverIds[idx] : null)
        })
        setStatusResult((prev) => {
          const sameScope =
            prev !== null && prev.scopeKey === pushScopeKey && prev.retry === pushRetry
          const baseData: GreenwaveStatusResponse =
            sameScope && prev.data
              ? prev.data
              : {
                  job_id: jobId,
                  subject_type: waiver?.subject_type ?? '',
                  subject_identifier: waiver?.subject_identifier ?? '',
                  product_version: waiver?.product_version ?? '',
                  testcases: [],
                }
          const byTc = new Map(baseData.testcases.map((entry) => [entry.testcase, entry]))
          for (const [tc, waiverId] of waivedIdByTc) {
            const existing = byTc.get(tc)
            byTc.set(tc, {
              testcase: tc,
              waived: true,
              waiver_id: waiverId ?? existing?.waiver_id ?? null,
              username: username || existing?.username || null,
              timestamp: null,
              // Leave comment unset until /greenwave-status returns the authoritative stored text
              // (the local preview template may differ from the server's rendered comment).
              comment: null,
            })
          }
          return {
            scopeKey: pushScopeKey,
            retry: pushRetry,
            data: { ...baseData, testcases: Array.from(byTc.values()) },
            error: sameScope ? prev.error : null,
          }
        })
        const failedSet = new Set(failedTestcases)
        const remaining = unwaivedTestcases.filter(
          (tc) => failedSet.has(tc) && !waivedIdByTc.has(tc),
        )
        setSelectedByScope((prev) => ({ ...prev, [pushScopeKey]: remaining }))
      }
      onPushed?.(res)
    })
  }

  const pushButtonLabel = pushing
    ? 'Pushing...'
    : !statusLoading && selectedTestcases.length > 1
      ? `Push ${selectedTestcases.length} waivers to Greenwave`
      : 'Push to Greenwave'

  const pushSucceeded =
    pushFullySucceeded(result) && greenwavePushState(result, error)?.outcome === 'success'

  if (pushSucceeded) {
    return (
      <div className={scrollable ? 'flex flex-col min-h-0 flex-1 gap-3' : 'space-y-4'}>
        <div className={scrollable ? 'min-h-0 flex-1 overflow-y-auto pr-1' : undefined}>
          <GreenwavePushResultView result={result} error={null} />
        </div>
        {(onDone || footerActions) && (
          <div
            className={
              scrollable
                ? 'shrink-0 border-t border-border-default pt-3 flex justify-end'
                : 'flex justify-end'
            }
          >
            {onDone ? <Button onClick={onDone} autoFocus>Done</Button> : footerActions}
          </div>
        )}
      </div>
    )
  }

  return (
    <div className={scrollable ? 'flex flex-col min-h-0 flex-1 gap-3' : 'space-y-4'}>
      <div className={scrollable ? 'min-h-0 flex-1 overflow-y-auto space-y-3 pr-1' : 'space-y-3'}>
        {hasWaiver ? (
          <>
            <dl data-testid="greenwave-waiver-summary" className="space-y-1 text-xs">
              <div className="flex flex-wrap items-baseline gap-x-1.5">
                <dt className="text-text-tertiary">Subject type:</dt>
                <dd className="font-mono text-text-primary break-all">{waiver.subject_type}</dd>
              </div>
              <div className="flex flex-wrap items-baseline gap-x-1.5">
                <dt className="text-text-tertiary">Subject identifier:</dt>
                <dd className="font-mono text-text-primary break-all">{waiver.subject_identifier}</dd>
              </div>
              <div className="flex flex-wrap items-baseline gap-x-1.5">
                <dt className="text-text-tertiary">Product version:</dt>
                <dd className="font-mono text-text-primary break-all">{waiver.product_version}</dd>
              </div>
            </dl>

            {reviewSummary.hasAutoReviewed && !allWaived && (
              <div
                role="status"
                data-testid="greenwave-auto-reviewed-notice"
                className={`flex items-center gap-1.5 ${AMBER_BANNER_CLASS}`}
              >
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span className="min-w-0 break-words">{autoReviewedNotice}</span>
              </div>
            )}

            {statusLoading ? (
              <div className="space-y-1.5">
                <span className="block text-xs font-medium text-text-secondary">Testcases</span>
                <div
                  aria-live="polite"
                  className="flex items-center gap-2 rounded-md border border-border-default bg-surface-elevated px-3 py-2.5 text-xs text-text-secondary"
                >
                  <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-text-tertiary" aria-hidden="true" />
                  <span>Checking existing waivers...</span>
                </div>
              </div>
            ) : (
              <>
                {statusError && (
                  <div
                    role="alert"
                    className={`flex items-center justify-between gap-2 ${AMBER_BANNER_CLASS}`}
                  >
                    <div className="flex min-w-0 items-center gap-1.5">
                      <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                      <span className="min-w-0 break-words">{statusError}</span>
                    </div>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="h-6 shrink-0 px-2 text-xs text-signal-amber hover:bg-signal-amber/15 hover:text-signal-amber"
                      onClick={() => setStatusRetryCount((c) => c + 1)}
                    >
                      Retry
                    </Button>
                  </div>
                )}

                {waivedTestcases.length > 0 && (
                  <div className="space-y-1.5">
                    <span className="block text-xs font-medium text-text-secondary">
                      Already waived
                    </span>
                    <div
                      role="list"
                      aria-label="Already waived testcases"
                      className={TESTCASE_LIST_CLASS}
                    >
                      {waivedTestcases.map((tc) => {
                        const tcStatus = statusByTestcase.get(tc)
                        const waivedMeta = [
                          tcStatus?.waiver_id != null ? `#${tcStatus.waiver_id}` : null,
                          tcStatus?.username ? `by ${tcStatus.username}` : null,
                        ]
                          .filter(Boolean)
                          .join(' ')
                        const formattedTs = tcStatus?.timestamp
                          ? formatTimestamp(tcStatus.timestamp)
                          : null
                        const waivedTimestamp =
                          formattedTs && formattedTs !== '—' ? formattedTs : null
                        const waivedComment = tcStatus?.comment?.trim() || null
                        const isLongComment =
                          waivedComment !== null &&
                          waivedComment.length > WAIVED_COMMENT_PREVIEW_CHARS
                        const isCommentExpanded = isLongComment && expandedCommentSet.has(tc)
                        const displayedComment =
                          waivedComment && isLongComment && !isCommentExpanded
                            ? `${waivedComment.slice(0, WAIVED_COMMENT_PREVIEW_CHARS).trimEnd()}…`
                            : waivedComment
                        return (
                          <div
                            key={tc}
                            role="listitem"
                            className="space-y-1 rounded-md border border-border-muted bg-surface-card/50 px-2.5 py-1.5 text-xs"
                          >
                            <div className="flex items-start justify-between gap-2">
                              <span className="min-w-0 break-all font-mono text-text-secondary">
                                {tc}
                              </span>
                              <span className="inline-flex shrink-0 items-center gap-1 rounded-full border border-signal-green/30 bg-signal-green/10 px-2 py-0.5 text-[11px] font-medium text-signal-green">
                                <CheckCircle2 className="h-3 w-3 shrink-0" aria-hidden="true" />
                                Waived
                              </span>
                            </div>
                            {(waivedMeta || waivedTimestamp) && (
                              <div className="flex flex-wrap items-baseline gap-x-1.5 font-mono text-[11px] text-text-tertiary">
                                {waivedMeta && <span>{waivedMeta}</span>}
                                {waivedMeta && waivedTimestamp && <span aria-hidden="true">·</span>}
                                {waivedTimestamp && <span>{waivedTimestamp}</span>}
                              </div>
                            )}
                            {displayedComment && (
                              <div className="space-y-1">
                                <div
                                  data-testid="greenwave-waived-comment"
                                  className="max-h-36 overflow-y-auto rounded border border-border-muted bg-surface-elevated/60 px-2 py-1 font-mono text-[11px] text-text-secondary whitespace-pre-line break-words"
                                >
                                  {displayedComment}
                                </div>
                                {isLongComment && (
                                  <button
                                    type="button"
                                    onClick={() => toggleExpandedComment(tc)}
                                    className="text-[11px] font-medium text-signal-blue hover:underline"
                                  >
                                    {isCommentExpanded ? 'Show less' : 'Show full comment'}
                                  </button>
                                )}
                              </div>
                            )}
                          </div>
                        )
                      })}
                    </div>
                  </div>
                )}

                {unwaivedTestcases.length > 0 && (
                  <div className="space-y-1.5">
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-xs font-medium text-text-secondary">
                        To waive
                        {unwaivedTestcases.length >= 2 && (
                          <>
                            {' '}
                            <span className="font-mono text-[11px] font-normal text-text-tertiary">
                              ({selectedTestcases.length} of {unwaivedTestcases.length} selected)
                            </span>
                          </>
                        )}
                      </span>
                      {unwaivedTestcases.length >= 2 && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-6 px-2 text-xs text-text-secondary"
                          onClick={() => setSelectedForScope(allSelected ? [] : unwaivedTestcases)}
                        >
                          {allSelected ? 'Clear' : 'Select all'}
                        </Button>
                      )}
                    </div>
                    <div
                      role="group"
                      aria-label="Testcases to waive"
                      className={TESTCASE_LIST_CLASS}
                    >
                      {unwaivedTestcases.map((tc) => {
                        const checked = selectedSet.has(tc)
                        return (
                          <button
                            key={tc}
                            type="button"
                            aria-pressed={checked}
                            onClick={() => toggleTestcase(tc)}
                            className={`flex w-full items-center gap-2 rounded-md border px-2.5 py-1.5 text-left font-mono text-xs transition-colors ${
                              checked
                                ? 'border-border-accent bg-glow-blue text-text-primary'
                                : 'border-transparent text-text-secondary hover:bg-surface-hover'
                            }`}
                          >
                            {checked ? (
                              <CheckSquare className="h-4 w-4 shrink-0 text-signal-blue" aria-hidden="true" />
                            ) : (
                              <Square className="h-4 w-4 shrink-0 text-text-tertiary" aria-hidden="true" />
                            )}
                            <span className="min-w-0 break-all">{tc}</span>
                          </button>
                        )
                      })}
                    </div>
                  </div>
                )}

                {allWaived && (
                  <p className="flex items-center gap-1.5 rounded-md border border-signal-green/30 bg-signal-green/10 px-2.5 py-1.5 text-xs text-signal-green">
                    <CheckCircle2 className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                    All testcases for this job are already waived.
                  </p>
                )}
              </>
            )}
          </>
        ) : (
          <p className="rounded-md border border-border-default bg-surface-elevated px-3 py-2 text-xs text-text-tertiary">
            No waiver metadata attached to this job.
          </p>
        )}

        {!allWaived && (
          <>
            <div className="space-y-1">
              <label
                htmlFor={`${uid}-extra-comment`}
                className="block text-xs font-medium text-text-secondary"
              >
                Additional comment{' '}
                <span className="font-normal text-text-tertiary">(optional)</span>
              </label>
              <Textarea
                id={`${uid}-extra-comment`}
                value={extraComment}
                onChange={(e) =>
                  setExtraCommentByScope((prev) => ({ ...prev, [scopeKey]: e.target.value }))
                }
                disabled={pushDisabled}
                rows={2}
                className="rounded-md font-mono text-xs"
                placeholder="Optional comment appended on a new line..."
              />
            </div>

            <div className="space-y-1">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium text-text-secondary">
                  Waiver comment
                </span>
                <span className="text-[11px] text-text-tertiary">Read-only</span>
              </div>
              <div
                data-testid="greenwave-admin-comment"
                className="rounded-md border border-border-default bg-surface-elevated px-3 py-2 text-xs text-text-secondary whitespace-pre-line font-mono"
              >
                {liveWaiverComment}
              </div>
            </div>
          </>
        )}
      </div>

      <div className={scrollable ? 'shrink-0 space-y-2.5 border-t border-border-default pt-3' : 'space-y-2.5'}>
        <div className="space-y-1.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Button onClick={handlePush} disabled={pushDisabled}>
              {pushing ? <Loader2 className="h-4 w-4 animate-spin" /> : <Upload className="h-4 w-4" />}
              {pushButtonLabel}
            </Button>
            {footerActions}
          </div>
          {disabledReason && <p className="text-xs text-text-tertiary">{disabledReason}</p>}
        </div>

        {(result || error) && (
          <div className="max-h-[30vh] overflow-y-auto">
            <GreenwavePushResultView result={result} error={error} />
          </div>
        )}
      </div>
    </div>
  )
}
