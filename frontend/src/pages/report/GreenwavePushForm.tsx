import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react'
import { ChevronDown, ChevronRight, Loader2, Upload } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { api, extractApiDetail } from '@/lib/api'
import { useAuth } from '@/lib/auth'
import { composeGreenwaveCommentPreview, resolveGreenwaveDefaults, type GreenwaveDefaults } from '@/lib/greenwaveDefaults'
import { useReportState } from './reportState'
import { useExporterPush } from './useExporterPush'
import { GreenwavePushResultView } from './GreenwavePushResultView'
import type { ExporterPushResult, GreenwaveSuggestionsResponse } from '@/types'

interface GreenwavePushFormProps {
  jobId: string
  childJobName?: string
  childBuildNumber?: number
  /** Called after a push roundtrip; receives the result (null when the request failed). */
  onPushed?: (result: ExporterPushResult | null) => void
  /** Secondary actions rendered beside the Push button in the pinned footer (e.g. Cancel). */
  footerActions?: ReactNode
  /** When true, splits into a scrollable body and a pinned bottom footer (for dialogs). */
  scrollable?: boolean
}

function formatMissingFields(fields: string[]): string {
  if (fields.length <= 1) return fields[0] ?? ''
  if (fields.length === 2) return `${fields[0]} and ${fields[1]}`
  return `${fields.slice(0, -1).join(', ')}, and ${fields[fields.length - 1]}`
}

function stripLineBreaks(value: string): string {
  return value.replace(/[\r\n]+/g, '')
}

interface SingleLineTextareaFieldProps {
  id: string
  label: string
  value: string
  placeholder: string
  onChange: (value: string) => void
}

function SingleLineTextareaField({
  id,
  label,
  value,
  placeholder,
  onChange,
}: SingleLineTextareaFieldProps) {
  return (
    <div className="space-y-1.5">
      <label htmlFor={id} className="text-xs font-display uppercase tracking-widest text-text-tertiary">
        {label}
      </label>
      <Textarea
        id={id}
        rows={2}
        className="min-h-0 max-h-20 overflow-y-auto resize-none"
        value={value}
        placeholder={placeholder}
        onKeyDown={(e) => {
          if (!e.nativeEvent.isComposing && e.key === 'Enter') e.preventDefault()
        }}
        onChange={(e) => {
          const next = stripLineBreaks(e.target.value)
          if (next !== value) onChange(next)
        }}
      />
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

  const { push, pushing, result, error } = useExporterPush({ jobId, plugin: 'greenwave', childJobName, childBuildNumber })
  // Only store user-edited fields (including intentionally cleared ''); untouched
  // fields read directly from resolvedDefaults so late-arriving context updates
  // populate them without ever overwriting user input.
  const [edits, setEdits] = useState<Partial<GreenwaveDefaults>>({})
  const subjectIdentifier = edits.subjectIdentifier ?? resolvedDefaults.subjectIdentifier
  const productVersion = edits.productVersion ?? resolvedDefaults.productVersion
  const comment = edits.waiverComment ?? resolvedDefaults.waiverComment

  const trimmedSubject = subjectIdentifier.trim()
  const trimmedProductVersion = productVersion.trim()

  const policyConfigured = Boolean(capabilities?.greenwave_policy_configured)
  const suggestionsUrl = useMemo(() => {
    if (!policyConfigured || !jobId) return ''
    const params = new URLSearchParams()
    if (childJobName) params.set('child_job_name', childJobName)
    if (childBuildNumber != null && childBuildNumber > 0) {
      params.set('child_build_number', String(childBuildNumber))
    }
    if (trimmedSubject || edits.subjectIdentifier !== undefined) {
      params.set('subject_identifier', trimmedSubject)
    }
    if (trimmedProductVersion || edits.productVersion !== undefined) {
      params.set('product_version', trimmedProductVersion)
    }
    const qs = params.toString()
    return `/api/results/${encodeURIComponent(jobId)}/greenwave-suggestions${qs ? `?${qs}` : ''}`
  }, [
    policyConfigured,
    jobId,
    childJobName,
    childBuildNumber,
    trimmedSubject,
    trimmedProductVersion,
    edits.subjectIdentifier,
    edits.productVersion,
  ])

  const [suggestionsState, setSuggestionsState] = useState<{
    url: string
    data: GreenwaveSuggestionsResponse | null
    error: string | null
  }>({ url: '', data: null, error: null })
  const [suggestionFilter, setSuggestionFilter] = useState('')
  const [suggestionsOpen, setSuggestionsOpen] = useState(true)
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
    return suggestionCandidates.filter(
      (c) =>
        c.testcase.toLowerCase().includes(query) ||
        (c.policy_id ?? '').toLowerCase().includes(query) ||
        (c.decision_context ?? '').toLowerCase().includes(query),
    )
  }, [suggestionCandidates, suggestionFilter])

  // Auto-fill top policy match when the user has not manually edited testcase
  // and no explicit GREENWAVE_DEFAULT_TESTCASE template is configured.
  const hasExplicitTestcaseTemplate = Boolean(capabilities?.greenwave_defaults?.testcase?.trim())
  const autoSuggestedTestcase = !hasExplicitTestcaseTemplate
    ? (activeSuggestions?.recommended_testcase?.trim() ?? '')
    : ''
  const testcase = edits.testcase ?? (autoSuggestedTestcase || resolvedDefaults.testcase)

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
    setEdits((prev) => ({ ...prev, [field]: value }))
  }

  const trimmedTestcase = testcase.trim()

  const missingFields = [
    !trimmedSubject && 'subject identifier',
    !trimmedTestcase && 'testcase',
    !trimmedProductVersion && 'product version',
  ].filter(Boolean) as string[]

  const canPush = missingFields.length === 0
  const disabledReason =
    missingFields.length > 0 ? `Fill in ${formatMissingFields(missingFields)} to push.` : null

  const handlePush = async () => {
    if (!canPush || pushing) return
    const res = await push({
      subject_identifier: subjectIdentifier,
      testcase,
      product_version: productVersion,
      waiver_comment: comment,
    })
    onPushed?.(res)
  }

  return (
    <div className={scrollable ? 'flex flex-col min-h-0 flex-1 gap-3' : 'space-y-4'}>
      <div className={scrollable ? 'min-h-0 flex-1 overflow-y-auto space-y-3 pr-1' : 'space-y-3'}>
        <div className="space-y-1.5">
          <label htmlFor={`${uid}-subject`} className="text-xs font-display uppercase tracking-widest text-text-tertiary">
            Subject identifier (required)
          </label>
          <Input
            id={`${uid}-subject`}
            value={subjectIdentifier}
            onChange={(e) => setField('subjectIdentifier', e.target.value)}
            placeholder="e.g. my-package-1.2.3-1.el9"
          />
        </div>

        <SingleLineTextareaField
          id={`${uid}-testcase`}
          label="Testcase (required)"
          value={testcase}
          placeholder="e.g. ci.gating.e2e"
          onChange={(next) => setField('testcase', next)}
        />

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
                <button
                  type="button"
                  aria-expanded={suggestionsOpen}
                  onClick={() => setSuggestionsOpen((open) => !open)}
                  className="flex w-full items-center justify-between gap-2 text-left text-xs text-text-secondary hover:text-text-primary"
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
                {suggestionsOpen && (
                  <div className="space-y-1.5">
                    <Input
                      value={suggestionFilter}
                      onChange={(e) => setSuggestionFilter(e.target.value)}
                      placeholder="Filter suggestions..."
                      aria-label="Filter Greenwave suggestions"
                      className="h-7 px-2.5 text-xs"
                    />
                    <div className="max-h-36 overflow-y-auto space-y-1">
                      {filteredCandidates.length === 0 ? (
                        <p className="px-1.5 py-1 text-xs text-text-tertiary">
                          No matching policy testcases.
                        </p>
                      ) : (
                        filteredCandidates.map((candidate) => {
                          const isSelected = candidate.testcase === trimmedTestcase
                          return (
                            <button
                              key={`${candidate.decision_context ?? ''}:${candidate.policy_id ?? ''}:${candidate.testcase}`}
                              type="button"
                              onClick={() => setField('testcase', candidate.testcase)}
                              className={`flex w-full items-center justify-between gap-2 rounded border px-2 py-1 text-left transition-colors ${
                                isSelected
                                  ? 'border-border-accent bg-glow-blue'
                                  : 'border-transparent hover:bg-surface-hover'
                              }`}
                            >
                              <span className="min-w-0 flex-1 break-all font-mono text-xs text-text-primary">
                                {candidate.testcase}
                              </span>
                              {candidate.status === 'failed' && (
                                <span className="shrink-0 rounded-full border border-signal-red/30 bg-signal-red/10 px-1.5 py-0.5 text-[10px] font-medium text-signal-red">
                                  Failed gate
                                </span>
                              )}
                              {candidate.status === 'missing' && (
                                <span className="shrink-0 rounded-full border border-signal-amber/30 bg-signal-amber/10 px-1.5 py-0.5 text-[10px] font-medium text-signal-amber">
                                  Missing gate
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

        <SingleLineTextareaField
          id={`${uid}-product-version`}
          label="Product version (required)"
          value={productVersion}
          placeholder="e.g. product-1.0"
          onChange={(next) => setField('productVersion', next)}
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
              {pushing ? 'Pushing...' : 'Push to Greenwave'}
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
