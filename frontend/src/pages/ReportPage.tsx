import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useParams, useNavigate, useLocation, Link } from 'react-router-dom'
import { useSSE } from '@/lib/useSSE'
import { api } from '@/lib/api'
import { useClipboard } from '@/lib/useClipboard'
import { parseApiTimestamp, isAnalysisTimeout, formatDuration, formatTimestamp, ciSourceLabel, resolveBuildUrl, resolveBuildDisplayId, resolveJobDisplayName } from '@/lib/utils'
import { buildRepoUrls, type RepoUrl } from '@/lib/autoLink'
import { groupFailures } from '@/lib/grouping'
import { useExpandCollapseAll } from '@/lib/useExpandCollapseAll'
import type { ResultResponse, CommentsAndReviews, AiModelsResponse } from '@/types'
import { useReportState, useReportDispatch, useRefreshEnrichments, useRefreshCustomActions, useReportProviderLabels } from '@/pages/report/reportState'
import { reviewKey } from '@/lib/reviewKey'
import { ReportProvider } from './report/ReportContext'
import { FailureCard } from './report/FailureCard'
import { BulkUpdateBar } from './report/BulkUpdateBar'
import { GroupSelectAll } from './report/GroupSelectAll'
import { ChildJobSection } from './report/ChildJobSection'
import { PeerAnalysisSummary } from './report/PeerAnalysisSummary'
import { AiSpendBreakdown } from './report/AiSpendBreakdown'
import { CrossFailurePatterns } from './report/CrossFailurePatterns'
import { TestListSection } from './report/TestListSection'
import { AllReviewedPrompt } from './report/AllReviewedPrompt'
import { collectChildExpandKeys, expandKey } from '@/lib/childJobHash'
import { collectAllTestKeys, countAllFailures, countProviderFailures, countUnclassifiedFailures, reviewedKeyCount } from '@/lib/failureKeys'
import { Badge } from '@/components/ui/badge'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import { Skeleton } from '@/components/ui/skeleton'
import { StatusChip } from '@/components/shared/StatusChip'
import { JobMetadataAndTags } from '@/components/shared/MetadataBadges'
import { ExpandCollapseButtons } from '@/components/shared/ExpandCollapseButtons'
import { Button } from '@/components/ui/button'
import { ExternalLink, CheckCircle2, Clock, Calendar, Timer, FolderGit2, RotateCw, Copy, Check, MessageCircle } from 'lucide-react'
import { JobAttribution } from '@/components/shared/JobAttribution'
import { ReAnalyzeDialog } from './report/ReAnalyzeDialog'
import { ReportPortalButton } from './report/ReportPortalButton'
import { DatadogButton } from './report/DatadogButton'
import { GreenwaveButton } from './report/GreenwaveButton'
import { CustomActionButtons, CustomActionLinks } from './report/CustomActionButtons'
import { TokenUsageBadge } from '@/components/shared/TokenUsageBadge'
import { OriginJobBanner, ReanalyzedForwardBanner } from '@/components/shared/ReanalysisBanner'
import { formatProviderLabel, formatProviderModelLabel } from '@/lib/providerCatalog'
import { originJobLabel } from '@/lib/originJobLabel'
import { useAuth } from '@/lib/auth'



export function ReportPage() {
  const { jobId } = useParams<{ jobId: string }>()
  return (
    <ReportProvider key={jobId ?? 'unknown'}>
      <ReportContent />
    </ReportProvider>
  )
}

function CliCommand({ jobId }: { jobId: string }) {
  const { isCopied, copy } = useClipboard()
  const command = `rootcoz results show ${jobId} --json`

  return (
    <p className="flex items-center gap-1.5">
      CLI:{' '}
      <code className="font-mono bg-background-offset px-1.5 py-0.5 rounded">{command}</code>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            onClick={() => copy(command)}
            className="inline-flex items-center hover:text-text-secondary transition-colors"
            aria-label={isCopied() ? 'CLI command copied' : 'Copy CLI command'}
          >
            {isCopied() ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
          </button>
        </TooltipTrigger>
        <TooltipContent>Copy CLI command</TooltipContent>
      </Tooltip>
    </p>
  )
}

function ReportContent() {
  const { jobId } = useParams<{ jobId: string }>()
  const navigate = useNavigate()
  const location = useLocation()
  const state = useReportState()
  const dispatch = useReportDispatch()
  const refreshEnrichments = useRefreshEnrichments()
  const refreshCustomActionsCtx = useRefreshCustomActions()
  const { role, isOperator } = useAuth()
  const isViewer = role === 'viewer'

  const mountedRef = useRef(true)
  const activeJobIdRef = useRef(jobId)
  useEffect(() => {
    activeJobIdRef.current = jobId
  }, [jobId])
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  // Capture hash fragment on mount and listen for changes (child-job deep linking)
  const [activeHash, setActiveHash] = useState(() => window.location.hash.replace(/^#/, ''))

  useEffect(() => {
    const onHashChange = () => setActiveHash(window.location.hash.replace(/^#/, ''))
    window.addEventListener('hashchange', onHashChange)
    return () => window.removeEventListener('hashchange', onHashChange)
  }, [])

  // Single-flight comment fetcher shared by initial hydrate and polling.
  // Prevents overlapping /comments requests: if a request is in-flight,
  // subsequent calls are queued and only the latest is executed when the
  // current one finishes.
  const commentSeqRef = useRef(0)
  const prevCommentsJsonRef = useRef<string>('')
  const commentInFlightRef = useRef(false)
  const pendingCommentFetchRef = useRef<string | null>(null)
  const latestLocalMutationRevRef = useRef(state.localMutationRev)
  latestLocalMutationRevRef.current = state.localMutationRev

  const fetchComments = useCallback((fetchJobId: string) => {
    if (commentInFlightRef.current) {
      pendingCommentFetchRef.current = fetchJobId
      commentSeqRef.current += 1
      return
    }
    commentInFlightRef.current = true
    pendingCommentFetchRef.current = null
    const thisSeq = ++commentSeqRef.current
    // Snapshot the current local mutation revision so we can detect
    // optimistic edits that happened while the request was in-flight.
    const mutationRevAtFetch = latestLocalMutationRevRef.current
    api.get<CommentsAndReviews>(`/results/${fetchJobId}/comments`)
      .then((res) => {
        if (thisSeq === commentSeqRef.current && mutationRevAtFetch === latestLocalMutationRevRef.current) {
          const json = JSON.stringify(res)
          if (json !== prevCommentsJsonRef.current) {
            prevCommentsJsonRef.current = json
            dispatch({ type: 'SET_COMMENTS_AND_REVIEWS', payload: res })
            refreshEnrichments(fetchJobId)
          }
        }
      })
      .catch(() => { /* comment fetch is best-effort */ })
      .finally(() => {
        commentInFlightRef.current = false
        const pending = pendingCommentFetchRef.current
        if (pending) {
          pendingCommentFetchRef.current = null
          fetchComments(pending)
        }
      })
  }, [dispatch, refreshEnrichments])

  // Capability flags ride on every result fetch. Re-applying them on later
  // refetches (not just the initial load) keeps the push-button gates in
  // sync when an admin flips an escape hatch while the report is open.
  const applyCapabilities = useCallback((caps: ResultResponse['capabilities']) => {
    dispatch({ type: 'SET_CAPABILITIES', payload: caps ?? null })
    if (!caps) return
    dispatch({ type: 'SET_GITHUB_ISSUES_ENABLED', payload: caps.github_issues_enabled ?? false })
    dispatch({ type: 'SET_JIRA_ISSUES_ENABLED', payload: caps.jira_issues_enabled ?? false })
    dispatch({ type: 'SET_REPORTPORTAL_AVAILABLE', payload: caps.reportportal ?? false })
    dispatch({ type: 'SET_REPORTPORTAL_PROJECT', payload: caps.reportportal_project ?? '' })
    dispatch({ type: 'SET_DATADOG_AVAILABLE', payload: caps.datadog ?? false })
    dispatch({ type: 'SET_SERVER_JIRA_PROJECT_KEY', payload: caps.server_jira_project_key ?? '' })
    // Per-exporter escape hatches for the unreviewed-failure push gate
    const exporters = caps.exporters ?? []
    dispatch({
      type: 'SET_EXPORTER_ALLOW_UNREVIEWED',
      payload: {
        reportportal: exporters.find((e) => e.name === 'reportportal')?.allow_unreviewed_push ?? false,
        datadog: exporters.find((e) => e.name === 'datadog')?.allow_unreviewed_push ?? false,
      },
    })
    // Greenwave reads the same advertised exporter list.
    dispatch({ type: 'SET_EXPORTERS', payload: exporters })
  }, [dispatch])

  const applyResultResponse = useCallback((resultRes: ResultResponse) => {
    if (!resultRes.result) return
    dispatch({
      type: 'SET_RESULT',
      payload: {
        result: resultRes.result,
        metadata: resultRes.metadata ?? null,
        childMetadata: resultRes.child_metadata ?? {},
        waiver: resultRes.waiver ?? resultRes.result.waiver ?? null,
        createdAt: resultRes.created_at,
        completedAt: resultRes.completed_at ?? '',
        analysisStartedAt: resultRes.analysis_started_at ?? '',
        graftEstimatedTokensSaved: resultRes.graft_estimated_tokens_saved,
        reanalyzedFromJobId: resultRes.reanalyzed_from_job_id,
        originJobName: resultRes.origin_job_name,
        reanalyzedToJobIds: resultRes.reanalyzed_to_job_ids,
      },
    })
    // Tracked-in data (keyed by reviewKey → {tracked_in_url, tracked_in_type})
    dispatch({ type: 'SET_TRACKED_IN', payload: resultRes.tracked_in ?? {} })
    // Use capabilities from the result response (job-scoped, avoids separate call)
    applyCapabilities(resultRes.capabilities)
  }, [dispatch, applyCapabilities])

  useEffect(() => {
    if (!jobId) return
    const id = jobId

    let cancelled = false

    async function load() {
      dispatch({ type: 'SET_LOADING', payload: true })
      try {
        // Result is required
        const resultRes = await api.get<ResultResponse>(`/results/${id}`)
        if (cancelled) return

        // Check status first to avoid flash of wrong state
        if (resultRes.status === 'pending' || resultRes.status === 'running' || resultRes.status === 'waiting') {
          navigate(`/status/${id}`, { replace: true })
          return
        }

        if (resultRes.status === 'failed') {
          navigate(`/status/${id}`, { replace: true })
          return
        }

        if (!resultRes.result) {
          dispatch({ type: 'SET_ERROR', payload: 'No result data found.' })
          return
        }

        applyResultResponse(resultRes)

        // Initial comment fetch via the shared single-flight helper
        fetchComments(id)

        // AI configs, classifications, and custom actions are best-effort
        const [aiModelsResult, classificationsResult] = await Promise.allSettled([
          api.get<AiModelsResponse>('/api/ai-models'),
          api.get<{ classifications: Array<{ test_name: string; classification: string; job_name: string; parent_job_name: string; reason: string; references_info: string; created_by: string; job_id: string; child_build_number: number; created_at: string | null | undefined }> }>(
            `/history/classifications?job_id=${id}`,
          ),
          refreshCustomActionsCtx ? refreshCustomActionsCtx(id) : Promise.resolve(),
        ])
        if (cancelled) return

        if (aiModelsResult.status === 'fulfilled') {
          dispatch({ type: 'SET_AI_MODELS', payload: aiModelsResult.value.providers ?? {} })
        }
        if (classificationsResult.status === 'fulfilled') {
          const classMap: Record<string, string> = {}
          const parseCreatedAt = (ts: string | null | undefined): number =>
            ts ? parseApiTimestamp(ts).getTime() : Number.NaN
          const sorted = [...(classificationsResult.value.classifications ?? [])]
            .sort((a, b) => {
              const aTime = parseCreatedAt(a.created_at)
              const bTime = parseCreatedAt(b.created_at)
              if (Number.isNaN(aTime) && Number.isNaN(bTime)) return 0
              if (Number.isNaN(aTime)) return 1
              if (Number.isNaN(bTime)) return -1
              return bTime - aTime
            })
          for (const c of sorted) {
            // Use composite key to handle same test_name across different child jobs
            const key = reviewKey(c.test_name, c.job_name, c.child_build_number)
            // API returns newest first — only keep the latest classification per key
            if (!(key in classMap)) {
              classMap[key] = c.classification
            }
          }
          dispatch({ type: 'SET_CLASSIFICATIONS', payload: classMap })
        }
      } catch (err) {
        if (!cancelled) {
          dispatch({ type: 'SET_ERROR', payload: err instanceof Error ? err.message : 'Failed to load report' })
        }
      }
    }

    load()
    return () => { cancelled = true }
  }, [jobId, navigate, dispatch, refreshEnrichments, refreshCustomActionsCtx, fetchComments, applyResultResponse])

  // Ref to track draft count without re-running SSE effect
  const commentDraftCountRef = useRef(state.commentDraftCount)
  const pendingCommentRefreshRef = useRef(false)
  useEffect(() => {
    commentDraftCountRef.current = state.commentDraftCount
    if (state.commentDraftCount === 0 && pendingCommentRefreshRef.current && jobId) {
      pendingCommentRefreshRef.current = false
      fetchComments(jobId)
    }
  }, [state.commentDraftCount, jobId, fetchComments])

  // Multiplexed SSE stream for real-time comment updates
  const fetchCommentsRef = useRef(fetchComments)
  fetchCommentsRef.current = fetchComments

  const commentsEvents = useMemo(() => ({
    'comments-changed': () => {
      if (commentDraftCountRef.current === 0) {
        fetchCommentsRef.current(jobId!)
      } else {
        pendingCommentRefreshRef.current = true
      }
    },
  }), [jobId])

  useSSE(jobId ? `comments:${jobId}` : null, commentsEvents)

  // Multiplexed SSE stream for real-time result updates (e.g., per-failure re-analysis completion)
  const resultEvents = useMemo(() => ({
    'status-changed': async () => {
      const targetJobId = jobId
      if (!targetJobId) return
      try {
        const resultRes = await api.get<ResultResponse>(`/results/${targetJobId}`)
        if (!mountedRef.current || activeJobIdRef.current !== targetJobId) return
        if (resultRes.result) {
          applyResultResponse(resultRes)
          if (refreshCustomActionsCtx) {
            void refreshCustomActionsCtx(targetJobId)
          }
        }
      } catch {
        // best-effort refresh
      }
    },
  }), [jobId, applyResultResponse, refreshCustomActionsCtx])

  useSSE(jobId ? `results:${jobId}` : null, resultEvents)

  // Preserve scroll position across F5 refreshes
  const scrollKey = `rootcoz-scroll-${jobId}`

  // Restore scroll after data loads (not on mount — skeleton is too short)
  useEffect(() => {
    if (state.loading || state.error) return
    if (window.location.hash) return
    let saved: string | null = null
    try {
      saved = sessionStorage.getItem(scrollKey)
    } catch {
      /* storage may be blocked in privacy mode */
    }
    let raf1 = 0
    let raf2 = 0
    if (saved) {
      // Double rAF: first lets React commit DOM, second lets browser layout
      raf1 = requestAnimationFrame(() => {
        raf2 = requestAnimationFrame(() => {
          window.scrollTo(0, parseInt(saved, 10))
        })
      })
    }
    return () => {
      cancelAnimationFrame(raf1)
      cancelAnimationFrame(raf2)
    }
  }, [state.loading, state.error, scrollKey])

  // Scroll to comment when ?comment=ID or #comment-ID names one
  useEffect(() => {
    const params = new URLSearchParams(location.search)
    const commentId = params.get('comment') ?? location.hash.match(/^#comment-(.+)$/)?.[1]
    if (!commentId || state.loading || state.error) return

    let cancelled = false
    let attempts = 0
    const maxAttempts = 20 // 20 × 200ms = 4s max wait

    const tryScroll = () => {
      if (cancelled) return
      const el = document.getElementById(`comment-${commentId}`)
      if (el) {
        el.scrollIntoView({ behavior: 'smooth', block: 'center' })
        el.classList.add('ring-2', 'ring-accent-blue', 'ring-offset-2')
        setTimeout(() => {
          if (!cancelled) el.classList.remove('ring-2', 'ring-accent-blue', 'ring-offset-2')
        }, 3000)
        return
      }
      attempts++
      if (attempts < maxAttempts) {
        setTimeout(tryScroll, 200)
      }
    }

    tryScroll()
    return () => { cancelled = true }
  }, [location.search, location.hash, state.loading, state.error])

  // Save scroll position on scroll (debounced)
  useEffect(() => {
    let timeout: ReturnType<typeof setTimeout>
    function handleScroll() {
      clearTimeout(timeout)
      timeout = setTimeout(() => {
        try {
          sessionStorage.setItem(scrollKey, String(window.scrollY))
        } catch {
          /* scroll persistence is best-effort */
        }
      }, 150)
    }
    window.addEventListener('scroll', handleScroll, { passive: true })
    return () => {
      clearTimeout(timeout)
      window.removeEventListener('scroll', handleScroll)
    }
  }, [scrollKey])

  // Derived values (safe to compute even when result is null)
  const result = state.result
  const groups = useMemo(
    () => (result ? groupFailures(result.failures ?? []) : []),
    [result],
  )
  const totalFailures = useMemo(
    () => (result ? countAllFailures(result.failures ?? [], result.child_job_analyses ?? []) : 0),
    [result],
  )
  // Live count, not `result.incomplete_count`: a reviewer override classifies a
  // failure without a refetch, and the banner must clear with the card. A
  // `submitted` job's empty classifications mean analysis has not run yet.
  const incompleteCount = useMemo(
    () => (result
      ? countUnclassifiedFailures(result.failures ?? [], result.child_job_analyses ?? [], state.classifications, result.analysis_state)
      : 0),
    [result, state.classifications],
  )
  const allTestKeys = useMemo(
    () => (result ? collectAllTestKeys(result.failures ?? [], result.child_job_analyses ?? []) : []),
    [result],
  )
  // Same overrides and state gate as `incompleteCount`: a reviewer override
  // classifies a provider placeholder, so the banner must stop blaming the
  // provider for it.
  const providerFailureCount = useMemo(
    () => (result
      ? countProviderFailures(
        result.failures ?? [],
        result.child_job_analyses ?? [],
        state.classifications,
        result.analysis_state,
      )
      : 0),
    [result, state.classifications],
  )
  const repoUrls = useMemo<RepoUrl[]>(
    () => buildRepoUrls(result?.request_params),
    [result?.request_params],
  )
  // The persisted log is append-only; later attempts supersede earlier failures.
  const cloneStates = new Map<string, { state: string; reason?: string }>()
  for (const event of result?.progress_log ?? []) {
    if (event.phase === 'cloning' && event.repo && event.state) cloneStates.set(event.repo, { state: event.state, reason: event.reason })
  }
  const failedClones = [...cloneStates]
    .filter(([repo, clone]) => clone.state === 'failed' && !repo.includes('://') && !repo.includes('@'))
    .map(([repo, clone]) => ({ name: repo, reason: clone.reason }))
  const reviewedCount = reviewedKeyCount(allTestKeys, state.reviews)

  const { originalProviderIds, catalogProviderIds, providerLabels } = useReportProviderLabels()

  // Expand/collapse all for top-level failure cards
  const getFailureKeys = useCallback(
    () => (result ? groups.map((g) => expandKey(result.job_id, g.id)) : []),
    [groups, result],
  )
  const { remountKey: failureRemountKey, expandAll: expandAllFailures, collapseAll: collapseAllFailures } =
    useExpandCollapseAll(getFailureKeys)

  // Expand/collapse all for child job sections (and their nested failure cards)
  const getChildKeys = useCallback(() => {
    if (!result) return []
    return collectChildExpandKeys(result.child_job_analyses ?? [], result.job_id)
  }, [result])
  const { remountKey: childRemountKey, expandAll: expandAllChildren, collapseAll: collapseAllChildren } =
    useExpandCollapseAll(getChildKeys)

  /* ---- Loading skeleton ---- */
  if (state.loading) {
    return (
      <div className="space-y-6" aria-busy="true" aria-label="Loading report">
        <Skeleton className="h-10 w-96" />
        <Skeleton className="h-24 w-full" />
        {Array.from({ length: 3 }).map((_, i) => (
          <Skeleton key={i} className="h-32 w-full" />
        ))}
      </div>
    )
  }

  /* ---- Error ---- */
  if (state.error) {
    return (
      <div className="flex flex-col items-center justify-center py-20 animate-fade-in" role="alert">
        <p className="text-signal-red text-sm">{state.error}</p>
      </div>
    )
  }

  // After early returns, result is guaranteed to be non-null
  if (!result) return null

  const submitted = result.analysis_state === 'submitted'

  const buildUrl = resolveBuildUrl(result)
  const buildDisplayId = resolveBuildDisplayId(result)
  const hasRootFailures = (result.failures ?? []).length > 0
  const showRootPushActions = (result.child_job_analyses ?? []).length === 0 || hasRootFailures

  return (
    <TooltipProvider delayDuration={200}>
    <div className="space-y-6 animate-fade-in">
      {/* ---- Header ---- */}
      <div className="-mx-4 px-4 py-3 border-b border-border-muted sm:-mx-6 sm:px-6 lg:-mx-8 lg:px-8">
        <div className="flex flex-wrap items-center gap-3">
          <h1 className="font-display text-lg font-bold text-text-primary truncate">
            {resolveJobDisplayName(result)}
          </h1>
          {result.display_name && result.job_name && result.display_name !== result.job_name && (
            <span
              className="font-mono text-xs text-text-tertiary"
              title="Stable job name"
              data-testid="stable-job-name"
            >
              {result.job_name}
            </span>
          )}
          {buildDisplayId && (
            buildUrl ? (
              <a href={buildUrl} target="_blank" rel="noopener noreferrer" className="font-mono text-sm text-text-link hover:underline">
                #{buildDisplayId}
              </a>
            ) : (
              <span className="font-mono text-sm text-text-tertiary">#{buildDisplayId}</span>
            )
          )}
          <StatusChip status={isAnalysisTimeout(result.status, result.error, result.summary) ? 'timeout' : result.status} />
          {totalFailures > 0 && (
            <Badge variant="destructive" className="font-mono">
              {totalFailures} {totalFailures === 1 ? 'failure' : 'failures'}
            </Badge>
          )}
          {/* Review progress badge */}
          {totalFailures > 0 && (
            <span
              className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 text-xs font-semibold font-display ${
                reviewedCount === totalFailures
                  ? 'bg-signal-green/15 text-signal-green'
                  : reviewedCount > 0
                    ? 'bg-signal-orange/15 text-signal-orange'
                    : 'bg-signal-red/12 text-signal-red'
              }`}
            >
              {reviewedCount === totalFailures ? (
                <><CheckCircle2 className="h-3 w-3" /> Reviewed</>
              ) : reviewedCount > 0 ? (
                `${reviewedCount}/${totalFailures} Reviewed`
              ) : (
                'Needs Review'
              )}
            </span>
          )}
        </div>

        {/* ---- Job metadata labels & per-job tags ---- */}
        <JobMetadataAndTags
          metadata={state.metadata}
          tags={result.tags}
          className="mt-1.5 flex flex-wrap items-center gap-1.5"
          testId="job-metadata-tags"
        />

        {/* ---- Job-scoped custom action attached links ---- */}
        {(state.customActions?.links?.job?.length ?? 0) > 0 && (
          <CustomActionLinks
            links={state.customActions!.links.job}
            className="mt-2"
          />
        )}

        {/* ---- Model + token summary + actions ---- */}
        <div className="mt-2 flex flex-wrap items-center gap-3">
          {result.ai_provider && (
            <Badge variant="outline" className="whitespace-nowrap text-[10px]">
              {formatProviderModelLabel(result.ai_provider, result.ai_model, originalProviderIds, ' / ', providerLabels)}
            </Badge>
          )}
          {result.token_usage ? (
            <TokenUsageBadge usage={result.token_usage} graftEstimatedTokensSaved={state.graftEstimatedTokensSaved} />
          ) : state.graftEstimatedTokensSaved > 0 ? (
            <TokenUsageBadge graftEstimatedTokensSaved={state.graftEstimatedTokensSaved} />
          ) : null}
          <div className="ml-auto flex flex-wrap items-center gap-3">
            <CustomActionButtons
              jobId={result.job_id}
              actions={state.customActions?.job_actions ?? []}
              variant="outline"
              className="text-xs"
            />
            {isOperator && state.reportportalAvailable && showRootPushActions && (
              <ReportPortalButton jobId={result.job_id} jobName={result.job_name ?? result.job_id} buildNumber={resolveBuildDisplayId(result) ?? result.build_number} hasFailures={hasRootFailures} />
            )}
            {isOperator && state.datadogAvailable && showRootPushActions && (
              <DatadogButton jobId={result.job_id} jobName={result.job_name ?? result.job_id} buildNumber={resolveBuildDisplayId(result) ?? result.build_number} hasFailures={hasRootFailures} />
            )}
            {isOperator && showRootPushActions && (
              <GreenwaveButton
                jobId={result.job_id}
                failures={result.failures ?? []}
              />
            )}
            {!isViewer && (
              <Button variant="ghost" size="sm" className="gap-1.5 text-xs" asChild>
                <Link to={`/chat/${jobId}`}>
                  <MessageCircle className="h-3.5 w-3.5" />
                  Chat
                </Link>
              </Button>
            )}
            {isOperator && result.request_params && (
              <Button
                variant="ghost"
                size="sm"
                className="gap-1.5 text-xs"
                onClick={() => dispatch({ type: 'SET_RE_ANALYZE_OPEN', payload: true })}
                disabled={result.status === 'running' || result.status === 'pending' || result.status === 'waiting'}
              >
                <RotateCw className="h-3.5 w-3.5" />
                {submitted ? 'Analyze' : 'Re-Analyze'}
              </Button>
            )}
            {buildUrl && (
              <a
                href={buildUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="flex items-center gap-1 text-xs text-text-link hover:underline"
              >
                {ciSourceLabel(result.request_params)} <ExternalLink className="h-3 w-3" />
              </a>
            )}
          </div>
        </div>

      {/* ---- Origin job reference for re-analyses ---- */}
      {state.reanalyzedFromJobId && (
        <OriginJobBanner originJobId={state.reanalyzedFromJobId} originJobName={originJobLabel(state.originJobName, state.reanalyzedFromJobId)} />
      )}

      {/* ---- Forward link to this job's latest re-analysis ---- */}
      {state.reanalyzedToJobId && (
        <ReanalyzedForwardBanner reanalysisJobId={state.reanalyzedToJobId} />
      )}

      {/* ---- Metadata detail row ---- */}
      <div className="flex flex-wrap items-center gap-x-5 gap-y-1 text-xs text-text-tertiary animate-slide-up">
          <JobAttribution
            submittedBy={
              typeof result.request_params?.submitted_by === 'string'
                ? result.request_params.submitted_by
                : undefined
            }
            analyzedBy={typeof result.analyzed_by === 'string' ? result.analyzed_by : undefined}
          />
          {state.createdAt && (
            <span className="inline-flex items-center gap-1">
              <Calendar className="h-3 w-3" />
              {formatTimestamp(state.createdAt)}
            </span>
          )}
          {state.completedAt && (state.analysisStartedAt || state.createdAt) && (
            (() => {
              const start = parseApiTimestamp(state.analysisStartedAt || state.createdAt)
              const end = parseApiTimestamp(state.completedAt)
              if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) return null
              return (
                <span className="inline-flex items-center gap-1">
                  <Timer className="h-3 w-3" />
                  {formatDuration(start, end)}
                </span>
              )
            })()
          )}
          {repoUrls.length > 0 && (
            <Tooltip>
              <TooltipTrigger asChild>
                <span className="inline-flex items-center gap-1 cursor-default">
                  <FolderGit2 className="h-3 w-3" />
                  {repoUrls.length} repo{repoUrls.length !== 1 ? 's' : ''}: {repoUrls.map(r => r.name).join(', ')}
                </span>
              </TooltipTrigger>
              <TooltipContent className="max-w-sm">
                <div className="flex flex-col gap-1">
                  {repoUrls.map((r) => (
                    <div key={`${r.name}::${r.url}`} className="flex flex-col">
                      <span className="font-medium">{r.name}</span>
                      <span className="text-text-tertiary break-all">{r.url}</span>
                    </div>
                  ))}
                </div>
              </TooltipContent>
            </Tooltip>
          )}
          {state.completedAt && (
            <span className="inline-flex items-center gap-1">
              <Clock className="h-3 w-3" />
              Completed {formatTimestamp(state.completedAt)}
            </span>
          )}
        </div>
      </div>

      {submitted && result.status === 'completed' && (
        <div className="rounded-lg border-l-4 border-l-signal-amber bg-signal-amber/5 p-4 animate-slide-up">
          <h2 className="text-sm font-medium text-signal-amber">Awaiting AI analysis</h2>
          <p className="mt-1 text-xs text-text-tertiary">
            CI results are stored. Use Analyze in the header to classify failures.
          </p>
        </div>
      )}

      {result.failed_analysis_groups ? (
        <div role="alert" className="rounded-lg border-l-4 border-l-signal-amber bg-signal-amber/5 p-4 animate-slide-up">
          <h2 className="text-sm font-medium text-signal-amber">Partial analysis</h2>
          <p className="mt-1 text-xs text-text-secondary">
            {result.failed_analysis_groups} group(s) could not be analyzed. Re-analyze the job, or classify the failures manually. Successful analyses remain available below.
          </p>
        </div>
      ) : null}

      {/* ---- Unclassified failures banner ---- */}
      {incompleteCount > 0 && (
        <div
          role="status"
          data-testid="incomplete-analysis-banner"
          className="rounded-lg border border-border-muted bg-background-offset p-4 animate-slide-up"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-xs text-text-tertiary">
              {incompleteCount} failure(s) have no usable analysis —{' '}
              {providerFailureCount === 0
                ? 'the model returned nothing that could be classified.'
                : providerFailureCount >= incompleteCount
                  ? 'the AI provider call failed, so no analysis was produced.'
                  : `${providerFailureCount} of them had a failed AI provider call, and the rest returned nothing classifiable.`}{' '}
              Re-analyze to classify them.
            </p>
            {isOperator && result.request_params && (
              <Button
                variant="ghost"
                size="sm"
                className="gap-1.5 text-xs"
                onClick={() => dispatch({ type: 'SET_RE_ANALYZE_OPEN', payload: true })}
                disabled={result.status === 'running' || result.status === 'pending' || result.status === 'waiting'}
              >
                <RotateCw className="h-3.5 w-3.5" />
                {submitted ? 'Analyze' : 'Re-Analyze'}
              </Button>
            )}
          </div>
        </div>
      )}

      {/* ---- Zero-failure banner ---- */}
      {totalFailures === 0 && result.status === 'completed' && !submitted && !result.failed_analysis_groups && (
        <div className="rounded-lg border-l-4 border-l-signal-green bg-signal-green/5 p-4 animate-slide-up">
          <div className="flex items-center gap-2">
            <CheckCircle2 className="h-5 w-5 text-signal-green" />
            <h2 className="text-sm font-medium text-signal-green">All Tests Passed</h2>
          </div>
          <p className="mt-1 text-xs text-text-tertiary">
            No test failures found.
            {(result.passed_count ?? 0) > 0 && ` ${result.passed_count} test${result.passed_count === 1 ? '' : 's'} passed.`}
            {(result.skipped_count ?? 0) > 0 && ` ${result.skipped_count} skipped.`}
          </p>
        </div>
      )}

      {/* ---- Key takeaway ---- */}
      {result.summary && (
        <div className="rounded-lg border-l-4 border-l-signal-orange bg-glow-orange p-4 animate-slide-up">
          <h2 className="text-xs font-display uppercase tracking-widest text-signal-orange mb-2">Key Takeaway</h2>
          <p className="text-sm text-text-secondary whitespace-pre-wrap">{result.summary}</p>
        </div>
      )}

      {(failedClones.length > 0 || (result.source_warnings?.length ?? 0) > 0) && (
        <div role="alert" className="rounded-lg border-l-4 border-l-signal-amber bg-signal-amber/5 p-4 animate-slide-up">
          <h2 className="text-sm font-medium text-signal-amber mb-2">Source Warnings</h2>
          <ul className="list-disc pl-4 space-y-1 text-sm text-text-secondary">
            {failedClones.map((clone) => (
              <li key={clone.name}>Repository clone failed: {clone.name}{clone.reason ? ` — ${clone.reason}` : ''}. Analysis results remain available below.</li>
            ))}
            {result.source_warnings?.map((warning, i) => (
              <li key={`sw-${i}`}>{warning}</li>
            ))}
          </ul>
        </div>
      )}

      {/* ---- Cross-failure patterns ---- */}
      <CrossFailurePatterns patterns={result.cross_failure_patterns ?? []} />

      {/* ---- Peer analysis summary ---- */}
      <PeerAnalysisSummary
        failures={result.failures ?? []}
        childJobAnalyses={result.child_job_analyses ?? []}
        repoUrls={repoUrls}
        originalIds={originalProviderIds}
        catalogProviderIds={catalogProviderIds}
        providerLabels={providerLabels}
      />

      {/* ---- AI spend breakdown ---- */}
      <AiSpendBreakdown result={result} />

      {/* ---- Top-level failures ---- */}
      {groups.length > 0 && (
        <section>
          <div className="flex items-center justify-between mb-3">
            <div className="flex items-center gap-3">
              <h2 className="text-xs font-display uppercase tracking-widest text-text-tertiary">
                Failures ({(result.failures ?? []).length})
              </h2>
              <GroupSelectAll groups={groups} scopeLabel="Failures" />
            </div>
            {groups.length >= 2 && (
              <ExpandCollapseButtons onExpandAll={expandAllFailures} onCollapseAll={collapseAllFailures} />
            )}
          </div>
          <div className="space-y-3" key={failureRemountKey}>
            {groups.map((g, i) => (
              <FailureCard key={g.id} group={g} jobId={result.job_id} index={i} activeHash={activeHash} />
            ))}
          </div>
        </section>
      )}

      {/* ---- Passed/Skipped test sections ---- */}
      {(result.passed_count ?? 0) > 0 && (
        <TestListSection
          jobId={result.job_id}
          status="passed"
          count={result.passed_count ?? 0}
          defaultExpanded={totalFailures === 0}
        />
      )}
      {(result.skipped_count ?? 0) > 0 && (
        <TestListSection
          jobId={result.job_id}
          status="skipped"
          count={result.skipped_count ?? 0}
        />
      )}

      {/* ---- Child jobs ---- */}
      {(result.child_job_analyses ?? []).length > 0 && (
        <section>
          <div className="flex items-center justify-between mb-3">
            <h2 className="text-xs font-display uppercase tracking-widest text-text-tertiary">
              Child Jobs ({(result.child_job_analyses ?? []).length})
            </h2>
            <ExpandCollapseButtons onExpandAll={expandAllChildren} onCollapseAll={collapseAllChildren} />
          </div>
          <div className="space-y-6" key={childRemountKey}>
            {(result.child_job_analyses ?? []).map((child) => (
              <ChildJobSection key={`${child.job_name}-${child.build_number}`} child={child} jobId={result.job_id} activeHash={activeHash} />
            ))}
          </div>
        </section>
      )}

      {/* ---- Footer ---- */}
      <footer className="border-t border-border-muted pt-4 pb-8 text-xs text-text-tertiary space-y-1">
        <p>
          Job ID: <span className="font-mono">{result.job_id}</span>
        </p>
        <CliCommand jobId={result.job_id} />
        {state.completedAt && <p>Completed: {formatTimestamp(state.completedAt)}</p>}
        {result.ai_provider && (
          <p>
            AI: {formatProviderLabel(result.ai_provider, originalProviderIds, providerLabels)}
            {result.ai_model ? ` (${result.ai_model})` : ''}
          </p>
        )}
      </footer>
    </div>
      <AllReviewedPrompt jobId={result.job_id} />
      <BulkUpdateBar />
      {result.request_params && (
        <ReAnalyzeDialog
          open={state.reAnalyzeOpen}
          onOpenChange={(v) => dispatch({ type: 'SET_RE_ANALYZE_OPEN', payload: v })}
          result={result}
          jobId={jobId!}
          inPlaceAnalyze={submitted}
        />
      )}
    </TooltipProvider>
  )
}
