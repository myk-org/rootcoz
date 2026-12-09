import { Fragment, useEffect, useId, useMemo, useRef, useState, type KeyboardEventHandler, type ReactNode } from 'react'
import { CheckSquare, ChevronDown, ChevronRight, Loader2, Square, Upload, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { api, extractApiDetail } from '@/lib/api'
import { useAuth } from '@/lib/auth'
import { useSubmitGuard } from '@/lib/useSubmitGuard'
import {
  composeGreenwaveCommentPreview,
  dedupeStrings,
  findLiteralPlaceholders,
  placeholdersNeedBuildTag,
  resolveGreenwaveDefaults,
  resolveGreenwaveUnresolvedTemplates,
  type GreenwaveDefaults,
} from '@/lib/greenwaveDefaults'
import { useReportState } from './reportState'
import { pushFullySucceeded, useExporterPush } from './useExporterPush'
import { greenwavePushState } from './greenwavePushState'
import { GreenwavePushResultView } from './GreenwavePushResultView'
import type {
  ExporterPushResult,
  GreenwaveRecommendationReason,
  GreenwaveSuggestionCandidate,
  GreenwaveSuggestionsResponse,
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

function listSeparator(index: number, total: number): string {
  if (index === 0) return ''
  if (total === 2) return ' and '
  return index === total - 1 ? ', and ' : ', '
}

function joinList(items: readonly string[]): string {
  return items.map((item, idx) => `${listSeparator(idx, items.length)}${item}`).join('')
}

const EMPTY_EDITS: Partial<GreenwaveDefaults> = {}
const EMPTY_TESTCASES: string[] = []

function extractStringList(raw: unknown): string[] {
  if (!Array.isArray(raw)) return []
  return dedupeStrings(raw.filter((v): v is string => typeof v === 'string'))
}

const SUGGESTION_BADGE_BASE =
  'shrink-0 rounded-full border px-1.5 py-0.5 text-[10px] font-medium'
const THIS_JOB_BADGE_LABEL = 'This job'

function getCandidateStatusBadge(
  candidate: GreenwaveSuggestionCandidate,
): { label: string; className: string } | null {
  switch (candidate.status) {
    case 'failed':
      return {
        label: candidate.in_policy === false ? 'Failed' : 'Failed gate',
        className: 'border-signal-red/30 bg-signal-red/10 text-signal-red',
      }
    case 'missing':
      return {
        label: 'Missing gate',
        className: 'border-signal-amber/30 bg-signal-amber/10 text-signal-amber',
      }
    case 'waived':
      return {
        label: 'Waived',
        className: 'border-signal-blue/30 bg-signal-blue/10 text-signal-blue',
      }
    case 'passed':
      return {
        label: 'Passed',
        className: 'border-signal-green/30 bg-signal-green/10 text-signal-green',
      }
    default:
      return null
  }
}

function getCandidateSubtitle(candidate: GreenwaveSuggestionCandidate): string | null {
  if (candidate.in_policy === false) return 'ResultsDB · not in gating policy'
  const parts = [candidate.policy_id, candidate.decision_context].filter(Boolean)
  return parts.length > 0 ? parts.join(' · ') : null
}

function getRecommendationBanner(
  reason: GreenwaveRecommendationReason | undefined,
  recommendedCandidate: GreenwaveSuggestionCandidate | undefined,
): { text: string; className: string } | null {
  switch (reason) {
    case 'matched_job_blocking': {
      const gateState = recommendedCandidate?.status === 'failed' ? 'Failed gate' : 'Missing gate'
      const policySuffix = recommendedCandidate?.policy_id
        ? ` · ${recommendedCandidate.policy_id}`
        : ''
      return {
        text: `Auto-selected: matched this job (${gateState}${policySuffix}).`,
        className: 'text-xs text-signal-blue',
      }
    }
    case 'failed_gate_match': {
      const policySuffix = recommendedCandidate?.policy_id
        ? ` (${recommendedCandidate.policy_id})`
        : ''
      return {
        text: `Auto-selected: matched failing gate${policySuffix}.`,
        className: 'text-xs text-signal-blue',
      }
    }
    case 'matched_job_passed':
      return {
        text: "This job's gating rule already passed or was waived in Greenwave — no waiver needed unless choosing another gate below.",
        className: 'text-xs text-signal-green',
      }
    case 'matched_job_non_policy':
      return {
        text: 'This job reported testcases in ResultsDB that are not required gating rules — pick one below or choose a gating rule.',
        className: 'text-xs text-signal-amber',
      }
    case 'ambiguous':
      return {
        text: 'No blocking gate matched this job automatically — pick a testcase below or enter one.',
        className: 'text-xs text-text-secondary',
      }
    default:
      return null
  }
}

function PlaceholderHint({
  id,
  placeholders,
}: {
  id: string
  placeholders: readonly string[]
}) {
  const needsTag = placeholdersNeedBuildTag(placeholders)
  const target = placeholders.length === 1 ? 'the actual value' : 'actual values'
  const suffix = needsTag
    ? ` with ${target} — or add a build tag to this job.`
    : ` with ${target}.`
  return (
    <p id={id} className="text-xs text-text-tertiary break-words">
      Replace{' '}
      {placeholders.map((name, idx) => (
        <Fragment key={name}>
          {listSeparator(idx, placeholders.length)}
          <code className="font-mono">{`{${name}}`}</code>
        </Fragment>
      ))}
      {suffix}
    </p>
  )
}

interface GreenwaveRequiredFieldProps {
  id: string
  label: string
  labelExtra?: ReactNode
  value: string
  placeholder: string
  onChange: (value: string) => void
  onKeyDown?: KeyboardEventHandler<HTMLInputElement>
  placeholders: readonly string[]
  children?: ReactNode
}

function GreenwaveRequiredField({
  id,
  label,
  labelExtra,
  value,
  placeholder,
  onChange,
  onKeyDown,
  placeholders,
  children,
}: GreenwaveRequiredFieldProps) {
  const hintId = `${id}-hint`
  const hasPlaceholders = placeholders.length > 0
  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <label htmlFor={id} className="text-xs font-display uppercase tracking-widest text-text-tertiary">
          {label}
        </label>
        {labelExtra}
      </div>
      <Input
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={onKeyDown}
        placeholder={placeholder}
        aria-describedby={hasPlaceholders ? hintId : undefined}
      />
      {hasPlaceholders && <PlaceholderHint id={hintId} placeholders={placeholders} />}
      {children}
    </div>
  )
}

/**
 * The one Greenwave WaiverDB submit surface — rendered by both GreenwaveButton's
 * dialog and the all-reviewed prompt. Fields are pre-filled with editable defaults
 * from `resolveGreenwaveDefaults`: the three gating identifiers
 * (`subjectIdentifier`, `testcase`, `productVersion`) are required while
 * `waiverComment` is an optional note appended to the composed WaiverDB comment.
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
  const { username } = useAuth()
  const {
    result: reportResult,
    metadata,
    childMetadata,
    greenwaveTagVars,
    capabilities,
    classifications,
    reviews,
  } = useReportState()
  const resolvedDefaults = useMemo(
    () =>
      resolveGreenwaveDefaults({
        result: reportResult,
        metadata,
        childMetadata,
        greenwaveTagVars,
        capabilities,
        childJobName,
        childBuildNumber,
      }),
    [reportResult, metadata, childMetadata, greenwaveTagVars, capabilities, childJobName, childBuildNumber],
  )
  const unresolvedTemplates = useMemo(
    () =>
      resolveGreenwaveUnresolvedTemplates({
        result: reportResult,
        metadata,
        childMetadata,
        greenwaveTagVars,
        capabilities,
        childJobName,
        childBuildNumber,
      }),
    [reportResult, metadata, childMetadata, greenwaveTagVars, capabilities, childJobName, childBuildNumber],
  )

  const { push, pushing, result, error } = useExporterPush({ jobId, plugin: 'greenwave', childJobName, childBuildNumber })
  const guardSubmit = useSubmitGuard()
  const scopeKey = `${jobId}:${childJobName ?? ''}:${childBuildNumber ?? ''}`
  // Only store user-edited fields (including intentionally cleared ''); untouched
  // fields read directly from resolvedDefaults (or an editable unresolved template
  // draft) so late-arriving context updates populate them without overwriting user input.
  // Both edits and selectedTestcases are keyed by scopeKey so switching scopes starts clean.
  const [editsState, setEditsState] = useState<{
    scopeKey: string
    values: Partial<GreenwaveDefaults>
  }>({ scopeKey, values: EMPTY_EDITS })
  const [selectedTestcasesState, setSelectedTestcasesState] = useState<{
    scopeKey: string
    values: string[]
  }>({ scopeKey, values: EMPTY_TESTCASES })
  const edits = editsState.scopeKey === scopeKey ? editsState.values : EMPTY_EDITS
  const selectedTestcases =
    selectedTestcasesState.scopeKey === scopeKey ? selectedTestcasesState.values : EMPTY_TESTCASES
  const defaultSubject =
    resolvedDefaults.subjectIdentifier || unresolvedTemplates.subjectIdentifier || ''
  const defaultProductVersion =
    resolvedDefaults.productVersion || unresolvedTemplates.productVersion || ''
  const subjectIdentifier = edits.subjectIdentifier ?? defaultSubject
  const productVersion = edits.productVersion ?? defaultProductVersion
  const comment = edits.waiverComment ?? resolvedDefaults.waiverComment

  const trimmedSubject = subjectIdentifier.trim()
  const trimmedProductVersion = productVersion.trim()
  const subjectPlaceholders = findLiteralPlaceholders(trimmedSubject)
  const productVersionPlaceholders = findLiteralPlaceholders(trimmedProductVersion)
  const suggestionsSubject = subjectPlaceholders.length > 0 ? '' : trimmedSubject
  const suggestionsProductVersion =
    productVersionPlaceholders.length > 0 ? '' : trimmedProductVersion

  const policyConfigured = Boolean(capabilities?.greenwave_policy_configured)
  const suggestionsUrl = useMemo(() => {
    if (!policyConfigured || !jobId) return ''
    const params = new URLSearchParams()
    if (childJobName) params.set('child_job_name', childJobName)
    if (childBuildNumber != null && childBuildNumber > 0) {
      params.set('child_build_number', String(childBuildNumber))
    }
    if (suggestionsSubject || edits.subjectIdentifier !== undefined) {
      params.set('subject_identifier', suggestionsSubject)
    }
    if (suggestionsProductVersion || edits.productVersion !== undefined) {
      params.set('product_version', suggestionsProductVersion)
    }
    const qs = params.toString()
    return `/api/results/${encodeURIComponent(jobId)}/greenwave-suggestions${qs ? `?${qs}` : ''}`
  }, [
    policyConfigured,
    jobId,
    childJobName,
    childBuildNumber,
    suggestionsSubject,
    suggestionsProductVersion,
    edits.subjectIdentifier,
    edits.productVersion,
  ])

  const [suggestionsState, setSuggestionsState] = useState<{
    url: string
    data: GreenwaveSuggestionsResponse | null
    error: string | null
  }>({ url: '', data: null, error: null })
  const [suggestionFilter, setSuggestionFilter] = useState('')
  const [suggestionsOpenOverride, setSuggestionsOpenOverride] = useState<{
    url: string
    open: boolean
  } | null>(null)
  const hasFetchedSuggestionsRef = useRef(false)

  useEffect(() => {
    if (!suggestionsUrl) {
      hasFetchedSuggestionsRef.current = false
      return
    }
    let cancelled = false
    const controller = new AbortController()
    const delay = hasFetchedSuggestionsRef.current ? 250 : 0
    hasFetchedSuggestionsRef.current = true

    const fetchSuggestions = async () => {
      try {
        const data = await api.get<GreenwaveSuggestionsResponse>(suggestionsUrl, {
          signal: controller.signal,
        })
        if (!cancelled) {
          setSuggestionsState({ url: suggestionsUrl, data, error: null })
        }
      } catch (err) {
        if (
          cancelled ||
          controller.signal.aborted ||
          (err instanceof DOMException && err.name === 'AbortError')
        ) {
          return
        }
        const detail = extractApiDetail(err)
        const message = detail ?? (err instanceof Error ? err.message : 'Could not load Greenwave policy testcases.')
        setSuggestionsState({ url: suggestionsUrl, data: null, error: message })
      }
    }

    const timer = delay > 0 ? window.setTimeout(() => { void fetchSuggestions() }, delay) : null
    if (delay === 0) void fetchSuggestions()

    return () => {
      cancelled = true
      if (timer !== null) window.clearTimeout(timer)
      controller.abort()
    }
  }, [suggestionsUrl])

  const activeSuggestions =
    policyConfigured && suggestionsState.url === suggestionsUrl ? suggestionsState.data : null
  const suggestionsLoading = Boolean(suggestionsUrl) && suggestionsState.url !== suggestionsUrl
  const suggestionsError =
    policyConfigured && suggestionsState.url === suggestionsUrl
      ? (suggestionsState.error || activeSuggestions?.error || null)
      : null
  const suggestionCandidates = useMemo(
    () => activeSuggestions?.candidates ?? [],
    [activeSuggestions],
  )
  const filteredCandidates = useMemo(() => {
    const query = suggestionFilter.trim().toLowerCase()
    if (!query) return suggestionCandidates
    return suggestionCandidates.filter((c) => {
      const statusLabel = getCandidateStatusBadge(c)?.label ?? ''
      const subtitle = getCandidateSubtitle(c) ?? ''
      return [
        c.testcase,
        c.policy_id ?? '',
        c.decision_context ?? '',
        c.status,
        statusLabel,
        subtitle,
        c.matched_job ? THIS_JOB_BADGE_LABEL : '',
      ].some((field) => field.toLowerCase().includes(query))
    })
  }, [suggestionCandidates, suggestionFilter])

  // Auto-fill top policy match when the user has not manually edited testcase
  // and no explicit GREENWAVE_DEFAULT_TESTCASE template is configured.
  const hasExplicitTestcaseTemplate = Boolean(capabilities?.greenwave_defaults?.testcase?.trim())
  const autoSuggestedTestcase = !hasExplicitTestcaseTemplate
    ? (activeSuggestions?.recommended_testcase?.trim() ?? '')
    : ''
  const defaultTestcase = hasExplicitTestcaseTemplate
    ? resolvedDefaults.testcase || unresolvedTemplates.testcase || ''
    : autoSuggestedTestcase
      ? autoSuggestedTestcase
      : policyConfigured &&
          (suggestionsLoading || (activeSuggestions && suggestionCandidates.length > 0))
        ? ''
        : resolvedDefaults.testcase
  const testcase = edits.testcase ?? defaultTestcase

  const defaultSuggestionsOpen =
    !hasExplicitTestcaseTemplate && !autoSuggestedTestcase && suggestionCandidates.length > 0
  const suggestionsOpen =
    suggestionsOpenOverride?.url === suggestionsUrl
      ? suggestionsOpenOverride.open
      : defaultSuggestionsOpen

  const recommendedCandidate = autoSuggestedTestcase
    ? suggestionCandidates.find((c) => c.testcase === autoSuggestedTestcase)
    : undefined
  const recommendationBanner =
    !suggestionsLoading &&
    activeSuggestions &&
    !hasExplicitTestcaseTemplate &&
    edits.testcase === undefined &&
    selectedTestcases.length === 0
      ? getRecommendationBanner(activeSuggestions.recommendation_reason, recommendedCandidate)
      : null

  const composedCommentPreview = useMemo(
    () =>
      composeGreenwaveCommentPreview({
        username,
        comment,
        result: reportResult,
        capabilities,
        classifications,
        reviews,
        childJobName,
        childBuildNumber,
      }),
    [username, comment, reportResult, capabilities, classifications, reviews, childJobName, childBuildNumber],
  )

  const uid = useId()

  const setField = (field: keyof GreenwaveDefaults, value: string) => {
    setEditsState((prev) => ({
      scopeKey,
      values: prev.scopeKey === scopeKey ? { ...prev.values, [field]: value } : { [field]: value },
    }))
  }

  const setSelectedTestcases = (updater: string[] | ((prev: string[]) => string[])) => {
    setSelectedTestcasesState((prev) => {
      const current = prev.scopeKey === scopeKey ? prev.values : EMPTY_TESTCASES
      const next = typeof updater === 'function' ? updater(current) : updater
      return { scopeKey, values: next }
    })
  }

  const trimmedTestcase = testcase.trim()
  const effectiveTestcases = useMemo(
    () => dedupeStrings([...selectedTestcases, trimmedTestcase]),
    [selectedTestcases, trimmedTestcase],
  )
  const effectiveTestcaseSet = useMemo(
    () => new Set(effectiveTestcases),
    [effectiveTestcases],
  )
  const inputTestcasePlaceholders = useMemo(
    () => findLiteralPlaceholders(trimmedTestcase),
    [trimmedTestcase],
  )
  const testcasePlaceholders = useMemo(
    () =>
      dedupeStrings([
        ...inputTestcasePlaceholders,
        ...selectedTestcases.flatMap((tc) => findLiteralPlaceholders(tc)),
      ]),
    [inputTestcasePlaceholders, selectedTestcases],
  )

  const failedMatchedJobTestcases = useMemo(
    () =>
      dedupeStrings(
        suggestionCandidates
          .filter((c) => c.matched_job && c.status === 'failed')
          .map((c) => c.testcase),
      ),
    [suggestionCandidates],
  )
  const allFailedMatchedSelected =
    failedMatchedJobTestcases.length >= 2 &&
    failedMatchedJobTestcases.every((tc) => effectiveTestcaseSet.has(tc))

  const handleTestcaseKeyDown: KeyboardEventHandler<HTMLInputElement> = (e) => {
    if (e.nativeEvent.isComposing || e.key !== 'Enter') return
    e.preventDefault()
    if (!trimmedTestcase || inputTestcasePlaceholders.length > 0) return
    setSelectedTestcases((prev) => dedupeStrings([...prev, trimmedTestcase]))
    setField('testcase', '')
  }

  const removeSelectedTestcase = (tc: string) => {
    setSelectedTestcases((prev) => prev.filter((item) => item !== tc))
    if (trimmedTestcase === tc) {
      setField('testcase', '')
    }
  }

  const toggleCandidate = (candidateTestcase: string) => {
    const trimmed = candidateTestcase.trim()
    if (!trimmed) return
    if (effectiveTestcaseSet.has(trimmed)) {
      removeSelectedTestcase(trimmed)
      return
    }
    if (trimmedTestcase && inputTestcasePlaceholders.length === 0) {
      setSelectedTestcases((prev) => dedupeStrings([...prev, trimmedTestcase, trimmed]))
      setField('testcase', '')
      return
    }
    setSelectedTestcases((prev) => dedupeStrings([...prev, trimmed]))
    if (inputTestcasePlaceholders.length > 0) {
      setField('testcase', '')
    }
  }

  const handleSelectAllFailed = () => {
    setSelectedTestcases((prev) => dedupeStrings([...prev, ...failedMatchedJobTestcases]))
    if (
      inputTestcasePlaceholders.length > 0 ||
      (trimmedTestcase && failedMatchedJobTestcases.includes(trimmedTestcase))
    ) {
      setField('testcase', '')
    }
  }

  const handleClearSelected = () => {
    setSelectedTestcases([])
    if (trimmedTestcase) {
      setField('testcase', '')
    }
  }

  const missingFields = [
    !trimmedSubject && 'subject identifier',
    effectiveTestcases.length === 0 && 'testcase',
    !trimmedProductVersion && 'product version',
  ].filter(Boolean) as string[]

  const placeholderFields = [
    subjectPlaceholders.length > 0 && 'subject identifier',
    testcasePlaceholders.length > 0 && 'testcase',
    productVersionPlaceholders.length > 0 && 'product version',
  ].filter(Boolean) as string[]

  const canPush = missingFields.length === 0 && placeholderFields.length === 0
  const disabledReason = (() => {
    const reasons: string[] = []
    if (missingFields.length > 0) {
      reasons.push(`Fill in ${joinList(missingFields)}`)
    }
    if (placeholderFields.length > 0) {
      reasons.push(`replace placeholders in ${joinList(placeholderFields)}`)
    }
    if (reasons.length === 0) return null
    const combined = reasons.join(' and ')
    return `${combined[0].toUpperCase()}${combined.slice(1)} to push.`
  })()

  const handlePush = async () => {
    if (!canPush || pushing) return
    await guardSubmit(async () => {
      const res = await push({
        subject_identifier: subjectIdentifier,
        testcase: effectiveTestcases,
        product_version: productVersion,
        waiver_comment: comment,
      })
      const waivedTestcases = extractStringList(res?.details?.waived_testcases)
      const failedTestcases = extractStringList(res?.details?.failed_testcases)
      if (waivedTestcases.length > 0 && failedTestcases.length > 0) {
        setSelectedTestcases(failedTestcases)
        setField('testcase', '')
      }
      onPushed?.(res)
    })
  }

  const pushButtonLabel = pushing
    ? 'Pushing...'
    : effectiveTestcases.length > 1
      ? `Push ${effectiveTestcases.length} waivers to Greenwave`
      : 'Push to Greenwave'

  const pushSucceeded =
    pushFullySucceeded(result) && greenwavePushState(result, error)?.outcome === 'success'

  if (pushSucceeded) {
    return (
      <div className={scrollable ? 'flex flex-col min-h-0 flex-1 gap-3' : 'space-y-4'}>
        <div className={scrollable ? 'min-h-0 flex-1 overflow-y-auto pr-1' : undefined}>
          <GreenwavePushResultView result={result} error={null} />
        </div>
        {onDone && (
          <div
            className={
              scrollable
                ? 'shrink-0 border-t border-border-default pt-3 flex justify-end'
                : 'flex justify-end'
            }
          >
            <Button onClick={onDone} autoFocus>Done</Button>
          </div>
        )}
      </div>
    )
  }

  return (
    <div className={scrollable ? 'flex flex-col min-h-0 flex-1 gap-3' : 'space-y-4'}>
      <div className={scrollable ? 'min-h-0 flex-1 overflow-y-auto space-y-3 pr-1' : 'space-y-3'}>
        <GreenwaveRequiredField
          id={`${uid}-subject`}
          label="Subject identifier (required)"
          value={subjectIdentifier}
          placeholder="e.g. my-package-1.2.3-1.el9"
          onChange={(value) => setField('subjectIdentifier', value)}
          placeholders={subjectPlaceholders}
        />

        <GreenwaveRequiredField
          id={`${uid}-testcase`}
          label="Testcase (required)"
          labelExtra={
            selectedTestcases.length > 0 ? (
              <span className="font-mono text-[11px] text-text-secondary">
                ({effectiveTestcases.length} selected)
              </span>
            ) : undefined
          }
          value={testcase}
          placeholder={
            selectedTestcases.length > 0
              ? 'Add another testcase (press Enter)...'
              : 'e.g. ci.gating.e2e'
          }
          onChange={(value) => setField('testcase', value)}
          onKeyDown={handleTestcaseKeyDown}
          placeholders={testcasePlaceholders}
        >
          {selectedTestcases.length > 0 && (
            <div className="flex flex-wrap gap-1.5" data-testid="selected-testcases">
              {selectedTestcases.map((tc) => (
                <span
                  key={tc}
                  className="inline-flex max-w-full items-center gap-1 rounded-md border border-border-accent bg-glow-blue px-2 py-0.5 font-mono text-xs text-text-primary"
                >
                  <span className="break-all">{tc}</span>
                  <button
                    type="button"
                    aria-label={`Remove ${tc}`}
                    onClick={() => removeSelectedTestcase(tc)}
                    className="shrink-0 rounded p-0.5 text-text-secondary hover:bg-surface-hover hover:text-text-primary"
                  >
                    <X className="h-3 w-3" aria-hidden="true" />
                  </button>
                </span>
              ))}
            </div>
          )}
          {recommendationBanner && (
            <p className={recommendationBanner.className}>{recommendationBanner.text}</p>
          )}
        </GreenwaveRequiredField>

        {policyConfigured && (suggestionsLoading || suggestionsError || suggestionCandidates.length > 0) && (
          <div className="space-y-1.5">
            {suggestionsLoading && (
              <p className="flex items-center gap-1.5 text-xs text-text-tertiary">
                <Loader2 className="h-3 w-3 animate-spin" />
                Loading Greenwave policy testcases...
              </p>
            )}
            {!suggestionsLoading && suggestionsError && (
              <p className="text-xs text-signal-amber">{suggestionsError}</p>
            )}
            {suggestionCandidates.length > 0 && (
              <div className="rounded-md border border-border-default bg-surface-elevated p-2 space-y-1.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <button
                    type="button"
                    aria-expanded={suggestionsOpen}
                    onClick={() =>
                      setSuggestionsOpenOverride({ url: suggestionsUrl, open: !suggestionsOpen })
                    }
                    className="flex items-center gap-1 text-left text-xs text-text-secondary hover:text-text-primary"
                  >
                    <span className="flex items-center gap-1 font-display uppercase tracking-wider text-[10px] text-text-tertiary">
                      {suggestionsOpen ? (
                        <ChevronDown className="h-3.5 w-3.5 shrink-0" />
                      ) : (
                        <ChevronRight className="h-3.5 w-3.5 shrink-0" />
                      )}
                      Policy testcases ({suggestionCandidates.length})
                    </span>
                  </button>
                  {(failedMatchedJobTestcases.length >= 2 && !allFailedMatchedSelected ||
                    selectedTestcases.length > 0) && (
                    <div className="flex flex-wrap items-center gap-1.5">
                      {failedMatchedJobTestcases.length >= 2 && !allFailedMatchedSelected && (
                        <button
                          type="button"
                          onClick={handleSelectAllFailed}
                          className="rounded border border-border-accent bg-glow-blue px-2 py-0.5 text-[11px] font-medium text-signal-blue hover:bg-surface-hover transition-colors"
                        >
                          Select all failed for this job ({failedMatchedJobTestcases.length})
                        </button>
                      )}
                      {selectedTestcases.length > 0 && (
                        <button
                          type="button"
                          onClick={handleClearSelected}
                          className="rounded border border-border-default px-2 py-0.5 text-[11px] font-medium text-text-secondary hover:bg-surface-hover hover:text-text-primary transition-colors"
                        >
                          Clear
                        </button>
                      )}
                    </div>
                  )}
                </div>
                {suggestionsOpen && (
                  <div className="space-y-1.5">
                    <Input
                      value={suggestionFilter}
                      onChange={(e) => setSuggestionFilter(e.target.value)}
                      placeholder="Filter suggestions..."
                      aria-label="Filter Greenwave suggestions"
                      className="h-7 px-2.5 text-xs"
                    />
                    <div className="max-h-44 overflow-y-auto space-y-1">
                      {filteredCandidates.length === 0 ? (
                        <p className="px-1.5 py-1 text-xs text-text-tertiary">
                          No matching policy testcases.
                        </p>
                      ) : (
                        filteredCandidates.map((candidate) => {
                          const isSelected = effectiveTestcaseSet.has(candidate.testcase.trim())
                          const statusBadge = getCandidateStatusBadge(candidate)
                          const subtitle = getCandidateSubtitle(candidate)
                          return (
                            <button
                              key={`${candidate.decision_context ?? ''}:${candidate.policy_id ?? ''}:${candidate.testcase}`}
                              type="button"
                              aria-pressed={isSelected}
                              onClick={() => toggleCandidate(candidate.testcase)}
                              className={`flex w-full flex-col gap-0.5 rounded border px-2 py-1.5 text-left transition-colors ${
                                isSelected
                                  ? 'border-border-accent bg-glow-blue'
                                  : 'border-transparent hover:bg-surface-hover'
                              }`}
                            >
                              <div className="flex w-full items-start justify-between gap-2">
                                <span className="flex min-w-0 flex-1 items-start gap-1.5">
                                  {isSelected ? (
                                    <CheckSquare
                                      className="mt-0.5 h-3.5 w-3.5 shrink-0 text-signal-blue"
                                      aria-hidden="true"
                                    />
                                  ) : (
                                    <Square
                                      className="mt-0.5 h-3.5 w-3.5 shrink-0 text-text-tertiary"
                                      aria-hidden="true"
                                    />
                                  )}
                                  <span className="min-w-0 flex-1 break-all font-mono text-xs text-text-primary">
                                    {candidate.testcase}
                                  </span>
                                </span>
                                {(candidate.matched_job || statusBadge) && (
                                  <span className="flex flex-wrap items-center justify-end gap-1 shrink-0">
                                    {candidate.matched_job && (
                                      <span
                                        className={`${SUGGESTION_BADGE_BASE} border-signal-blue/30 bg-signal-blue/10 text-signal-blue`}
                                      >
                                        {THIS_JOB_BADGE_LABEL}
                                      </span>
                                    )}
                                    {statusBadge && (
                                      <span
                                        className={`${SUGGESTION_BADGE_BASE} ${statusBadge.className}`}
                                      >
                                        {statusBadge.label}
                                      </span>
                                    )}
                                  </span>
                                )}
                              </div>
                              {subtitle && (
                                <span className="w-full break-all pl-5 text-[11px] text-text-tertiary">
                                  {subtitle}
                                </span>
                              )}
                            </button>
                          )
                        })
                      )}
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        <GreenwaveRequiredField
          id={`${uid}-product-version`}
          label="Product version (required)"
          value={productVersion}
          placeholder="e.g. product-1.0"
          onChange={(value) => setField('productVersion', value)}
          placeholders={productVersionPlaceholders}
        />

        <div className="space-y-1.5">
          <label htmlFor={`${uid}-comment`} className="text-xs font-display uppercase tracking-widest text-text-tertiary">
            Waiver comment (optional)
          </label>
          <Textarea
            id={`${uid}-comment`}
            rows={3}
            className="max-h-32 overflow-y-auto"
            value={comment}
            onChange={(e) => setField('waiverComment', e.target.value)}
            placeholder="Add an optional note to append to the preview below..."
            aria-describedby={`${uid}-comment-hint`}
          />
          <p id={`${uid}-comment-hint`} className="text-xs text-text-tertiary">
            Optional — see the WaiverDB comment preview below; any text you enter is appended to it.
          </p>
        </div>

        <div className="rounded-md border border-border-default bg-surface-elevated p-2.5">
          <div className="text-[10px] font-display uppercase tracking-widest text-text-tertiary">
            WaiverDB comment preview
          </div>
          <p
            data-testid="greenwave-comment-preview"
            className="mt-1 font-mono text-xs text-text-secondary whitespace-pre-wrap break-words"
          >
            {composedCommentPreview}
          </p>
        </div>
      </div>

      <div className={scrollable ? 'shrink-0 space-y-2.5 border-t border-border-default pt-3' : 'space-y-2.5'}>
        <div className="space-y-1.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Button onClick={handlePush} disabled={!canPush || pushing}>
              {pushing ? <Loader2 className="h-4 w-4 animate-spin" /> : <Upload className="h-4 w-4" />}
              {pushButtonLabel}
            </Button>
            {footerActions}
          </div>
          {disabledReason && <p className="text-xs text-text-tertiary">{disabledReason}</p>}
        </div>

        {(result || error) && (
          <div className="max-h-28 overflow-y-auto">
            <GreenwavePushResultView result={result} error={error} />
          </div>
        )}
      </div>
    </div>
  )
}
