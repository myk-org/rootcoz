import { useState, useEffect, useMemo, useRef, type ReactNode } from 'react'
import { useLocation } from 'react-router-dom'
import { useClipboard } from '@/lib/useClipboard'
import type { GroupedFailure, PreviousAnalysis } from '@/types'
import { buildFileUrl, buildRepoUrls, isSafeHref, matchRepo, type RepoUrl } from '@/lib/autoLink'
import { isGitHubRepoUrl, isGitLabRepoUrl, prependPreferredRepo } from '@/lib/repoOptions'
import { isCommentInScope } from '@/lib/grouping'
import { expandKey } from '@/lib/childJobHash'
import { api, extractApiDetail } from '@/lib/api'
import { useSessionState } from '@/lib/useSessionState'
import { unescapeCodeContent } from '@/lib/format'
import { formatRelativeTime } from '@/lib/utils'
import { useReportState, useReportDispatch, useReportProviderLabels } from '@/pages/report/reportState'
import { reviewKey } from '@/lib/reviewKey'
import { getTrackedIn, notifyReviewChanged, putReviewed, runBatched, scopeKey, scopedReviewState } from './failureUpdates'
import { BULK_SELECT_CHECKBOX_CLASS } from '@/lib/constants'
import { Card, CardContent } from '@/components/ui/card'
import { Tooltip, TooltipTrigger, TooltipContent } from '@/components/ui/tooltip'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { ClassificationBadge } from '@/components/shared/ClassificationBadge'
import { TokenUsageBadge } from '@/components/shared/TokenUsageBadge'
import { LinkedText } from '@/components/shared/LinkedText'
import { PeerDebateSection } from './PeerDebateSection'
import { ReviewToggle } from './ReviewToggle'
import { CommentsSection } from './CommentsSection'
import { ClassificationSelect } from './ClassificationSelect'
import { PatternSelect } from './PatternSelect'
import { BugCreationDialog, type BugTarget } from './BugCreationDialog'
import { IssueMatchList } from './IssueMatchList'
import { TrackInDialog, TrackerIcon } from './TrackedInBadge'
import { ReAnalyzeDialog } from './ReAnalyzeDialog'
import { useReviewSuggestion } from './useReviewSuggestion'
import { ConfirmDialog } from '@/components/shared/ConfirmDialog'
import { UuidCopyButton } from '@/components/shared/UuidCopyButton'
import { formatProviderModelLabel } from '@/lib/providerCatalog'
import { useAuth } from '@/lib/auth'
import { ChevronDown, ChevronRight, Bug, GitPullRequest, MessageSquare, CheckCircle2, Copy, Check, RotateCw, Link2, X } from 'lucide-react'

function PreviousAnalysisEntry({ prev, index, repoUrls, originalIds, providerLabels }: {
  prev: PreviousAnalysis
  index: number
  repoUrls: RepoUrl[]
  originalIds?: Readonly<Record<string, string>>
  providerLabels?: Readonly<Record<string, string>>
}) {
  const superseded = prev._superseded_by
  const supersededLabel = superseded
    ? ` — re-analyzed with ${formatProviderModelLabel(superseded.ai_provider, superseded.ai_model, originalIds, '/', providerLabels)}${superseded.timestamp ? ` (${formatRelativeTime(superseded.timestamp)})` : ''}`
    : ''

  return (
    <details className="group/prev">
      <summary className="flex items-center gap-2 cursor-pointer text-xs font-display uppercase tracking-widest text-text-tertiary hover:text-text-secondary transition-colors">
        <ChevronRight className="h-3 w-3 group-open/prev:rotate-90 transition-transform" />
        <span>Previous Analysis #{index + 1}</span>
        {prev.classification && (
          <ClassificationBadge classification={prev.classification} className="opacity-60 text-[10px]" />
        )}
        {supersededLabel && <span className="normal-case tracking-normal font-normal text-text-tertiary">{supersededLabel}</span>}
      </summary>
      <div className="mt-2 rounded-md bg-surface-elevated/50 border border-border-muted p-3 opacity-75 space-y-3">
        {prev.details && (
          <div>
            <h4 className="text-xs font-display uppercase tracking-widest text-text-tertiary mb-1">Details</h4>
            <div className="text-sm text-text-tertiary whitespace-pre-wrap">
              <LinkedText text={prev.details} repoUrls={repoUrls} />
            </div>
          </div>
        )}
        {prev.artifacts_evidence && (
          <div>
            <h4 className="text-xs font-display uppercase tracking-widest text-text-tertiary mb-1">Artifacts Evidence</h4>
            <div className="overflow-x-auto rounded-md bg-surface-elevated p-2 text-xs text-text-tertiary font-mono whitespace-pre-wrap max-h-48 overflow-y-auto">
              <LinkedText text={prev.artifacts_evidence} repoUrls={repoUrls} />
            </div>
          </div>
        )}
        {prev.code_fix && typeof prev.code_fix === 'object' && (
          <div>
            <h4 className="text-xs font-display uppercase tracking-widest text-text-tertiary mb-1">Suggested Fix</h4>
            <div className="rounded-md bg-surface-elevated p-2 text-sm text-text-tertiary space-y-1">
              {prev.code_fix.file && (
                <p className="font-mono text-xs">{prev.code_fix.file}{prev.code_fix.line && `:${prev.code_fix.line}`}</p>
              )}
              {prev.code_fix.change && <p className="whitespace-pre-wrap text-xs"><LinkedText text={prev.code_fix.change} repoUrls={repoUrls} /></p>}
              {prev.code_fix.original_code != null && (
                <CodeFixLiteralBlock title="Original Code" content={prev.code_fix.original_code} className="text-text-tertiary" />
              )}
              {prev.code_fix.suggested_code != null && (
                <CodeFixLiteralBlock title="Suggested Code" content={prev.code_fix.suggested_code} className="text-text-tertiary" />
              )}
            </div>
          </div>
        )}
        {prev.product_bug_report && typeof prev.product_bug_report === 'object' && (
          <div>
            <h4 className="text-xs font-display uppercase tracking-widest text-text-tertiary mb-1">Bug Report</h4>
            <div className="rounded-md bg-surface-elevated p-2 text-sm text-text-tertiary space-y-1">
              {prev.product_bug_report.title && <p className="font-medium">{prev.product_bug_report.title}</p>}
              {prev.product_bug_report.severity && <Badge variant="outline" className="text-[10px] opacity-75">{prev.product_bug_report.severity}</Badge>}
              {prev.product_bug_report.description && <p className="whitespace-pre-wrap text-xs"><LinkedText text={prev.product_bug_report.description} repoUrls={repoUrls} /></p>}
            </div>
          </div>
        )}
      </div>
    </details>
  )
}

function IssueButton({ disabled, tooltip, label, onClick }: {
  disabled: boolean
  tooltip: string | undefined
  label: string
  onClick: () => void
}) {
  const button = (
    <Button variant="outline" size="sm" onClick={onClick} disabled={disabled}>
      <Bug className="h-3.5 w-3.5 mr-1" /> {label}
    </Button>
  )
  return tooltip ? (
    <Tooltip>
      <TooltipTrigger asChild><span className="inline-flex">{button}</span></TooltipTrigger>
      <TooltipContent>{tooltip}</TooltipContent>
    </Tooltip>
  ) : button
}

function CopyableSectionHeader({ title, content, sectionId, copiedSection, onCopy, extra }: {
  title: string
  content: string
  sectionId: string
  copiedSection: string | null
  onCopy: (text: string, section: string) => void
  extra?: ReactNode
}) {
  return (
    <div className="flex items-center justify-between mb-2">
      <div className="flex items-center gap-2">
        <h4 className="text-xs font-display uppercase tracking-widest text-text-tertiary">{title}</h4>
        {extra}
      </div>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            className="text-text-tertiary hover:text-text-primary transition-colors"
            onClick={() => onCopy(content, sectionId)}
            aria-label={copiedSection === sectionId ? `Copied ${title}` : `Copy ${title} to clipboard`}
          >
            {copiedSection === sectionId ? <Check className="h-3 w-3 text-signal-green" /> : <Copy className="h-3 w-3" />}
          </button>
        </TooltipTrigger>
        <TooltipContent>{copiedSection === sectionId ? `Copied ${title}` : `Copy ${title} to clipboard`}</TooltipContent>
      </Tooltip>
    </div>
  )
}

export function CodeFixLiteralBlock({
  title,
  content,
  className,
}: {
  title: string
  content: string
  className: string
}) {
  const unescaped = unescapeCodeContent(content)
  const { copiedKey: copiedSection, copy: copyToClipboard } = useClipboard()
  return (
    <div className="mt-2">
      <CopyableSectionHeader
        title={title}
        content={unescaped}
        sectionId="code-block"
        copiedSection={copiedSection}
        onCopy={copyToClipboard}
      />
      <pre className={`overflow-x-auto max-h-96 overflow-y-auto rounded bg-surface-elevated p-2 text-xs font-mono whitespace-pre-wrap select-text ${className}`}>
        {unescaped}
      </pre>
    </div>
  )
}

interface FailureCardProps {
  group: GroupedFailure
  jobId: string
  childJobName?: string
  childBuildNumber?: number
  index: number
  /** Hash fragment (without #) from the URL, used for auto-expand & scroll-to on load. */
  activeHash?: string
}

function buildLlmAssistedFixPrompt({
  testName,
  failureSummary,
  classification,
  childJobName,
  childBuildNumber,
}: {
  testName: string
  failureSummary?: string
  classification?: string
  childJobName?: string
  childBuildNumber?: number
}): string {
  const lines = [`Prepare an LLM-assisted fix for this failing test: ${testName}`]
  if (childJobName) {
    lines.push(`Child job: ${childJobName}${childBuildNumber ? ` #${childBuildNumber}` : ''}`)
  }
  if (classification) {
    lines.push(`Classification: ${classification}`)
  }
  if (failureSummary) {
    lines.push(`Failure summary: ${failureSummary}`)
  }
  lines.push(
    '',
    'Inspect the failure details, root cause, classification, PR workflow prompt (`base-pr-prompt.md` and any repo `.rootcoz/ROOTCOZ_PR_PROMPT.md`), and all workspace repos.',
    'Important rule: PRs/MRs may ONLY be opened against repositories in `fix_target_repos` (enforced by the server). If the fix belongs in a repo outside `fix_target_repos`, explain why and propose an issue/Jira or adding that repo to `fix_target_repos` instead of trying to open a PR/MR there.',
    'Before preparing any PR or MR, propose what to open and where (fix, quarantine, prerequisite issue, and target repo/forge) and wait for confirmation.',
  )
  return lines.join('\n')
}

export function FailureCard({ group, jobId, childJobName, childBuildNumber, index, activeHash }: FailureCardProps) {
  const scopedChildJobName = childJobName ?? ''
  const scopedChildBuildNumber = childBuildNumber ?? 0
  const { githubIssuesEnabled, gitlabIssuesEnabled, llmAssistedFixEnabled, gitlabUrl, jiraIssuesEnabled, serverJiraProjectKey, comments, reviews, result, classifications, trackedIn, selection } = useReportState()
  const { originalProviderIds, catalogProviderIds, providerLabels } = useReportProviderLabels(group.tests)
  const dispatch = useReportDispatch()
  const { role, isOperator, isAdmin, username } = useAuth()
  const isViewer = role === 'viewer'
  const cardExpandKey = expandKey(jobId, group.id)
  const [expanded, setExpanded] = useSessionState<boolean>(cardExpandKey, false)
  const cardRef = useRef<HTMLDivElement>(null)
  const expandedByHashRef = useRef(false)

  // Auto-expand and scroll when URL hash targets this failure group
  useEffect(() => {
    if (activeHash === group.id && !expandedByHashRef.current) {
      setExpanded(true)
      expandedByHashRef.current = true
      cardRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    }
    if (activeHash !== group.id) {
      expandedByHashRef.current = false
    }
  }, [activeHash, group.id, expanded, setExpanded])
  const [bugTarget, setBugTarget] = useState<BugTarget | null>(null)
  const applyFixSeqRef = useRef(0)
  const [trackInOpen, setTrackInOpen] = useState(false)
  const [trackedLinkError, setTrackedLinkError] = useState<string | null>(null)
  const [reviewingAll, setReviewingAll] = useState(false)
  const [reviewAllError, setReviewAllError] = useState<string | null>(null)
  const [includeLinks, setIncludeLinks] = useState(false)
  const [reAnalyzeOpen, setReAnalyzeOpen] = useState(false)
  const { copiedKey: copiedSection, copy: copyToClipboard } = useClipboard()

  const rep = group.tests[0]
  const usage = rep.token_usage
  const analysis = rep.analysis
  // `error` holds the message the source reported, which is empty for
  // trace-only failures; the trace stands in for display only, never for the
  // signature the backend hashes (mirrors FailureAnalysis.display_error).
  const displayError = rep.error || rep.stack_trace || ''

  const { showSuggestion: showBugReviewSuggestion, loading: bugReviewLoading, error: bugReviewError, maybeSuggest: maybeSuggestBugReview, dismissSuggestion: dismissBugReviewSuggestion, confirmSuggestion: confirmBugReviewSuggestion } = useReviewSuggestion({
    jobId,
    testName: rep.test_name,
    childJobName,
    childBuildNumber,
  })

  const repoUrls = useMemo<RepoUrl[]>(
    () => buildRepoUrls(result?.request_params),
    [result?.request_params],
  )
  const issueCandidateRepos = useMemo(
    () => prependPreferredRepo(result?.request_params?.issue_repo_url, repoUrls),
    [result?.request_params?.issue_repo_url, repoUrls],
  )
  const githubRepos = useMemo(
    () => issueCandidateRepos.filter((r) => isGitHubRepoUrl(r.url)),
    [issueCandidateRepos],
  )
  const gitlabRepos = useMemo(
    () => issueCandidateRepos.filter((r) => isGitLabRepoUrl(r.url, gitlabUrl)),
    [issueCandidateRepos, gitlabUrl],
  )
  const showGitLabButton = gitlabRepos.length > 0
  const showGitHubButton = githubRepos.length > 0 || gitlabRepos.length === 0
  const showLlmAssistedFixButton = !isViewer && llmAssistedFixEnabled
  const gitlabDisabledTooltip = !gitlabIssuesEnabled
    ? (!gitlabUrl ? 'GitLab URL is not configured on this server' : 'GitLab issues are disabled on this server')
    : undefined
  const dialogRepos =
    bugTarget === 'gitlab'
      ? gitlabRepos
      : bugTarget === 'github' && gitlabRepos.length > 0 && githubRepos.length > 0
        ? githubRepos
        : issueCandidateRepos.length > 0
          ? issueCandidateRepos
          : undefined

  const scopedReviewKey = (testName: string) =>
    reviewKey(testName, scopedChildJobName, scopedChildBuildNumber)

  const repKey = scopedReviewKey(rep.test_name)
  // Can be empty: a legacy plain-text analysis carries no classification, and
  // both consumers below take a plain string (#397).
  const classification = classifications[repKey] ?? analysis.classification ?? ''
  // Grouped failures share a card but not an outcome: a single-failure
  // re-analysis can leave a member unclassified while the representative is
  // classified, so every unclassified member's reason has to show (#397).
  const incompleteReasons = [
    ...new Set(
      group.tests.flatMap((t) => {
        // A legacy analysis stored as plain text has no classification at all,
        // so default it before trimming (failureKeys does the same).
        const effective =
          classifications[scopedReviewKey(t.test_name)] ?? t.analysis.classification ?? ''
        return t.analysis_error && !effective.trim() ? [t.analysis_error] : []
      }),
    ),
  ]
  const pattern = analysis.pattern || ''
  const borderColor = classification === 'PRODUCT BUG' ? 'border-l-signal-orange' : 'border-l-signal-blue'

  // Comment count for ALL tests in the group
  const groupTestNames = group.tests.map((t) => t.test_name)
  const commentsInScope = useMemo(
    () => comments.filter((c) => isCommentInScope(c, groupTestNames, scopedChildJobName, scopedChildBuildNumber)),
    [comments, groupTestNames, scopedChildJobName, scopedChildBuildNumber],
  )
  const commentCount = commentsInScope.length

  // Auto-expand card when navigating to a specific comment (e.g. from Mentions page)
  const location = useLocation()
  useEffect(() => {
    const params = new URLSearchParams(location.search)
    const targetCommentId = params.get('comment')
    if (!targetCommentId || expanded) return
    if (commentsInScope.some((c) => String(c.id) === targetCommentId)) {
      setExpanded(true)
    }
  }, [location.search, commentsInScope, expanded, setExpanded])

  // Review-all: check how many tests in group are reviewed
  const reviewedCount = group.tests.filter((t) => {
    const key = scopedReviewKey(t.test_name)
    return reviews[key]?.reviewed
  }).length
  const isSelected = !!selection[scopeKey({ childJobName: scopedChildJobName, childBuildNumber: scopedChildBuildNumber }, group.id)]
  const allReviewed = reviewedCount === group.tests.length

  async function handleReviewAll() {
    setReviewingAll(true)
    setReviewAllError(null)
    const newState = !allReviewed
    try {
      const failed = await runBatched(group.tests, async (t) => {
        const res = await putReviewed(jobId, { testName: t.test_name, childJobName: scopedChildJobName, childBuildNumber: scopedChildBuildNumber }, newState)
        dispatch({
          type: 'SET_REVIEW',
          payload: { key: scopedReviewKey(t.test_name), state: scopedReviewState(newState, res.reviewed_by, res.reviewed_at) },
        })
      })
      if (failed.length > 0) {
        setReviewAllError(`Failed to update ${failed.length} of ${group.tests.length} tests: ${failed.map((t) => t.test_name).join(', ')}`)
      }
      // Notify AllReviewedPrompt to check if all failures are now reviewed
      notifyReviewChanged(jobId)
    } finally {
      setReviewingAll(false)
    }
  }

  return (
    <>
      <Card
        ref={cardRef}
        id={group.id}
        className={`border-l-4 ${borderColor} animate-slide-up scroll-mt-24${activeHash === group.id ? ' ring-2 ring-signal-blue/50' : ''}${isSelected ? ' ring-2 ring-signal-blue/50' : ''}`}
        style={{ animationDelay: `${index * 50}ms`, animationFillMode: 'backwards' }}
      >
        {/* Header */}
        <div className="flex w-full items-center gap-3 p-4">
          {!isViewer && (
            <input
              type="checkbox"
              checked={isSelected}
              onChange={() => dispatch({ type: 'TOGGLE_GROUP_SELECTION', payload: { id: group.id, testNames: groupTestNames, childJobName: scopedChildJobName, childBuildNumber: scopedChildBuildNumber } })}
              onClick={(e) => e.stopPropagation()}
              className={`${BULK_SELECT_CHECKBOX_CLASS} shrink-0`}
              aria-label={`Select ${rep.test_name}`}
            />
          )}
          <button
            className="flex min-w-0 flex-1 items-center gap-3 text-left"
            onClick={() => setExpanded(!expanded)}
            aria-expanded={expanded}
          >
            {expanded ? <ChevronDown className="h-4 w-4 shrink-0 text-text-tertiary" /> : <ChevronRight className="h-4 w-4 shrink-0 text-text-tertiary" />}
            <div className="min-w-0 flex-1">
              <Tooltip>
                <TooltipTrigger asChild>
                  <p className="truncate font-display text-sm font-medium text-text-primary">{rep.test_name}</p>
                </TooltipTrigger>
                <TooltipContent className="max-w-md break-all">{rep.test_name}</TooltipContent>
              </Tooltip>
              {group.count > 1 && <span className="text-xs text-text-tertiary">+{group.count - 1} more with same error</span>}
            </div>
          </button>
          <div className="flex items-center gap-1.5 shrink-0">
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  className="text-text-tertiary hover:text-text-primary transition-colors"
                  onClick={(e) => { e.stopPropagation(); copyToClipboard(rep.test_name, 'test-name') }}
                  aria-label={copiedSection === 'test-name' ? 'Copied test name' : 'Copy test name to clipboard'}
                >
                  {copiedSection === 'test-name' ? <Check className="h-3 w-3 text-signal-green" /> : <Copy className="h-3 w-3" />}
                </button>
              </TooltipTrigger>
              <TooltipContent>{copiedSection === 'test-name' ? 'Copied test name' : 'Copy test name to clipboard'}</TooltipContent>
            </Tooltip>
            <UuidCopyButton uuid={rep.id} sectionKey="uuid" copiedSection={copiedSection} onCopy={copyToClipboard} />
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {rep.reanalysis_status === 'running' && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="flex items-center gap-1 rounded-md bg-signal-blue/15 px-2 py-1 text-[10px] font-mono text-signal-blue animate-pulse">
                    <RotateCw className="h-3 w-3 animate-spin" />
                    Re-analyzing
                  </span>
                </TooltipTrigger>
                <TooltipContent>
                  Re-analyzing using {formatProviderModelLabel(rep.reanalyzed_with?.ai_provider, rep.reanalyzed_with?.ai_model, originalProviderIds, ' / ', providerLabels) || 'unknown'}...
                </TooltipContent>
              </Tooltip>
            )}
            {rep.reanalysis_status === 'failed' && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="flex items-center gap-1 rounded-md bg-signal-red/15 px-2 py-1 text-[10px] font-mono text-signal-red">
                    Re-analysis failed
                  </span>
                </TooltipTrigger>
                <TooltipContent className="max-w-md break-all">{rep.reanalysis_error || 'Unknown error'}</TooltipContent>
              </Tooltip>
            )}
            <ClassificationBadge classification={classification} />
            {pattern && (
              <>
                <span className="text-text-tertiary text-[10px]">·</span>
                <ClassificationBadge classification={pattern} />
              </>
            )}
            {rep.reanalyzed_with && rep.reanalysis_status !== 'running' && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <span className="rounded-md bg-surface-elevated px-2 py-1 text-[10px] font-mono text-text-tertiary cursor-default">
                    {formatProviderModelLabel(rep.reanalyzed_with.ai_provider, rep.reanalyzed_with.ai_model, originalProviderIds, ' / ', providerLabels)}
                  </span>
                </TooltipTrigger>
                <TooltipContent>Re-analyzed with different AI</TooltipContent>
              </Tooltip>
            )}
            {(() => {
              const secondaryBadges = new Set<string>()
              for (const t of group.tests) {
                const key = scopedReviewKey(t.test_name)
                const cls = classifications[key]
                if (cls && cls !== classification) secondaryBadges.add(cls)
              }
              return [...secondaryBadges].map((cls) => (
                <ClassificationBadge key={cls} classification={cls} />
              ))
            })()}
            {/* Review is a reviewer-only edit (the endpoint returns 403 otherwise), so
                viewers get no control at all rather than an inert one — the same
                read-only rule the bulk selection checkbox and bulk bar already follow. */}
            {!isViewer && (group.count === 1 ? (
              <ReviewToggle jobId={jobId} testName={rep.test_name} childJobName={scopedChildJobName} childBuildNumber={scopedChildBuildNumber} />
            ) : (
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    onClick={(e) => { e.stopPropagation(); handleReviewAll() }}
                    disabled={reviewingAll}
                    className={`flex items-center gap-1 rounded-md px-2 py-1 text-[10px] font-mono transition-colors ${
                      allReviewed
                        ? 'bg-signal-green/15 text-signal-green'
                        : 'bg-surface-elevated text-text-tertiary hover:text-text-secondary'
                    }`}
                  >
                    <CheckCircle2 className="h-3 w-3" />
                    {allReviewed ? 'Reviewed' : `Review ${reviewedCount}/${group.count}`}
                  </button>
                </TooltipTrigger>
                <TooltipContent>{allReviewed ? 'All reviewed' : `Review all ${group.count} tests`}</TooltipContent>
              </Tooltip>
            ))}
            {commentCount > 0 && (
              <span className="flex items-center gap-1 rounded-md bg-surface-elevated px-2 py-1 text-[10px] font-mono text-text-tertiary">
                <MessageSquare className="h-3 w-3" />
                {commentCount}
              </span>
            )}
          </div>
        </div>

        {/* Expanded body */}
        {expanded && (
          <CardContent className="space-y-4 border-t border-border-muted pt-4">
            {/* Review-all toggle for groups */}
            {!isViewer && group.count > 1 && (
              <div className="flex items-center gap-2">
                <button
                  onClick={handleReviewAll}
                  disabled={reviewingAll}
                  className={`flex items-center gap-2 rounded-md px-3 py-1.5 text-xs font-bold transition-colors ${
                    allReviewed
                      ? 'bg-signal-green/15 text-signal-green'
                      : 'bg-surface-elevated text-text-tertiary hover:text-text-secondary'
                  }`}
                >
                  <CheckCircle2 className="h-4 w-4" />
                  {allReviewed ? 'All Reviewed' : `Review All (${reviewedCount}/${group.count})`}
                </button>
                {reviewAllError && <span role="alert" className="text-signal-red text-xs">{reviewAllError}</span>}
              </div>
            )}

            {/* Affected tests list */}
            {group.count > 1 && (
              <div>
                <h4 className="text-xs font-display uppercase tracking-widest text-text-tertiary mb-2">Affected Tests ({group.count})</h4>
                <div className="space-y-1">
                  {group.tests.map((t) => (
                    <div key={t.test_name} className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-1.5 min-w-0">
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <p className="font-mono text-xs text-text-secondary truncate">{t.test_name}</p>
                          </TooltipTrigger>
                          <TooltipContent className="max-w-md break-all">{t.test_name}</TooltipContent>
                        </Tooltip>
                        <UuidCopyButton uuid={t.id} sectionKey={`uuid-${t.id}`} copiedSection={copiedSection} onCopy={copyToClipboard} />
                      </div>
                      {!isViewer && <ReviewToggle jobId={jobId} testName={t.test_name} childJobName={scopedChildJobName} childBuildNumber={scopedChildBuildNumber} disabled={reviewingAll} />}
                    </div>
                  ))}
                </div>
              </div>
            )}

            {usage && (
              <div className="flex flex-wrap items-center gap-2 text-xs text-text-tertiary">
                <span>{group.count > 1 ? 'Shared group usage' : 'Primary AI usage'}</span>
                <TokenUsageBadge usage={usage} />
                <span>Job total includes other AI calls; card usage is not additive.</span>
              </div>
            )}

            {/* Error */}
            <div>
              <CopyableSectionHeader title="Error" content={displayError} sectionId="error" copiedSection={copiedSection} onCopy={copyToClipboard} />
              <pre className="overflow-x-auto rounded-md bg-signal-red/5 border border-signal-red/20 p-3 text-xs text-signal-red font-mono whitespace-pre-wrap max-h-48 overflow-y-auto">
                {displayError}
              </pre>
            </div>

            {/* Why there is no analysis (#397): the backend stores the reason on
                the row, so an unclassified card explains itself instead of
                showing a bare "check server logs". Only while the row has no
                effective classification — a reviewer override completes it. */}
            {incompleteReasons.length > 0 && (
              <div className="space-y-2">
                <h4 className="text-xs font-display uppercase tracking-widest text-text-tertiary mb-2">Analysis Incomplete</h4>
                {incompleteReasons.map((reason) => (
                  <p key={reason} role="alert" data-testid="analysis-incomplete-reason" className="rounded-md bg-signal-orange/5 border border-signal-orange/20 p-3 text-sm text-text-secondary whitespace-pre-wrap">
                    {reason}
                  </p>
                ))}
              </div>
            )}

            {/* Analysis */}
            {analysis.details && (
              <div>
                <CopyableSectionHeader
                  title="Analysis"
                  content={analysis.details}
                  sectionId="analysis"
                  copiedSection={copiedSection}
                  onCopy={copyToClipboard}

                />
                <div className="rounded-md bg-glow-blue p-3 text-sm text-text-secondary whitespace-pre-wrap"><LinkedText text={analysis.details} repoUrls={repoUrls} /></div>
              </div>
            )}

            {/* Artifacts evidence */}
            {analysis.artifacts_evidence && (
              <div>
                <CopyableSectionHeader title="Artifacts Evidence" content={analysis.artifacts_evidence} sectionId="artifacts_evidence" copiedSection={copiedSection} onCopy={copyToClipboard} />
                <div className="overflow-x-auto rounded-md bg-surface-elevated p-3 text-xs text-text-secondary font-mono whitespace-pre-wrap max-h-64 overflow-y-auto">
                  <LinkedText text={analysis.artifacts_evidence} repoUrls={repoUrls} />
                </div>
              </div>
            )}

            {/* Code fix */}
            {classification !== 'PRODUCT BUG' && analysis.code_fix && typeof analysis.code_fix === 'object' && (
              <div>
                <CopyableSectionHeader
                  title="Suggested Fix"
                  content={[
                    analysis.code_fix?.file ? `${analysis.code_fix.file}${analysis.code_fix.line ? `:${analysis.code_fix.line}` : ''}` : '',
                    analysis.code_fix?.change ?? '',
                    analysis.code_fix.original_code != null ? `Original Code:\n${unescapeCodeContent(analysis.code_fix.original_code)}` : '',
                    analysis.code_fix.suggested_code != null ? `Suggested Code:\n${unescapeCodeContent(analysis.code_fix.suggested_code)}` : '',
                  ].filter(Boolean).join('\n\n')}
                  sectionId="suggested_fix"
                  copiedSection={copiedSection}
                  onCopy={copyToClipboard}
                />
                <div className="rounded-md bg-glow-green border border-signal-green/20 p-3 text-sm">
                  {analysis.code_fix.file && (
                    <p className="font-mono text-xs text-signal-green">
                      {repoUrls.length > 0 ? (() => {
                        const { repo, prefixMatched } = matchRepo(analysis.code_fix.file, repoUrls)
                        const relPath = repo && prefixMatched ? analysis.code_fix.file.slice(repo.name.length + 1) : analysis.code_fix.file
                        const href = repo ? buildFileUrl(repo.url, relPath, analysis.code_fix.line, repo.ref) : ''
                        const canLink = !!repo && isSafeHref(href)
                        return canLink ? (
                          <a
                            href={href}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="text-signal-green hover:underline"
                          >
                            {analysis.code_fix.file}{analysis.code_fix.line && `:${analysis.code_fix.line}`}
                          </a>
                        ) : (
                          <>{analysis.code_fix.file}{analysis.code_fix.line && `:${analysis.code_fix.line}`}</>
                        )
                      })() : (
                        <>{analysis.code_fix.file}{analysis.code_fix.line && `:${analysis.code_fix.line}`}</>
                      )}
                    </p>
                  )}
                  {analysis.code_fix.change && <p className="mt-1 text-text-secondary whitespace-pre-wrap"><LinkedText text={analysis.code_fix.change} repoUrls={repoUrls} /></p>}
                  {analysis.code_fix.original_code != null && (
                    <CodeFixLiteralBlock title="Original Code" content={analysis.code_fix.original_code} className="text-text-secondary" />
                  )}
                  {analysis.code_fix.suggested_code != null && (
                    <CodeFixLiteralBlock title="Suggested Code" content={analysis.code_fix.suggested_code} className="text-signal-green" />
                  )}
                </div>
              </div>
            )}

            {/* Product bug report */}
            {classification === 'PRODUCT BUG' && analysis.product_bug_report && typeof analysis.product_bug_report === 'object' && (
              <div>
                <h4 className="text-xs font-display uppercase tracking-widest text-text-tertiary mb-2">Bug Report</h4>
                <div className="rounded-md bg-glow-orange border border-signal-orange/20 p-3 text-sm space-y-2">
                  {analysis.product_bug_report.title && <p className="font-medium text-text-primary">{analysis.product_bug_report.title}</p>}
                  {analysis.product_bug_report.severity && <Badge variant="warning" className="text-[10px]">{analysis.product_bug_report.severity}</Badge>}
                  {analysis.product_bug_report.description && <p className="text-text-secondary whitespace-pre-wrap"><LinkedText text={analysis.product_bug_report.description} repoUrls={repoUrls} /></p>}
                  {analysis.product_bug_report?.jira_matches?.length > 0 && (
                    <IssueMatchList
                      heading="Matching Jira Issues"
                      testId="jira-matches"
                      items={analysis.product_bug_report.jira_matches.map((m) => ({
                        label: `${m.key}: ${m.summary}`,
                        url: m.url,
                        status: m.status,
                      }))}
                    />
                  )}
                  <IssueMatchList
                    heading="Matching GitHub Issues"
                    testId="github-matches"
                    items={(analysis.product_bug_report?.github_matches ?? []).map((m) => ({
                      label: `#${m.number}: ${m.title}`,
                      url: m.url,
                      status: m.status,
                    }))}
                  />
                </div>
              </div>
            )}

            {/* Previous Analyses (from re-analysis) */}
            {(() => {
              const prevList: PreviousAnalysis[] = rep.previous_analyses && rep.previous_analyses.length > 0
                ? rep.previous_analyses
                : rep.previous_analysis
                  ? [rep.previous_analysis]
                  : []
              return prevList.length > 0 && (
                <div className="space-y-2">
                  {prevList.map((prev, idx) => (
                    <PreviousAnalysisEntry key={idx} prev={prev} index={idx} repoUrls={repoUrls} originalIds={originalProviderIds} providerLabels={providerLabels} />
                  ))}
                </div>
              )
            })()}

            {/* Peer debate trail */}
            {rep.peer_debate && (
              <PeerDebateSection
                debate={rep.peer_debate}
                repoUrls={repoUrls}
                primaryUsage={usage}
                originalIds={originalProviderIds}
                catalogProviderIds={catalogProviderIds}
                providerLabels={providerLabels}
              />
            )}

            {/* ACTIONS line: Re-analyze, issue buttons, include links */}
            <div className="flex flex-wrap items-center gap-3 pt-2 border-t border-border-muted">
              <span className="text-[10px] font-bold uppercase tracking-wider text-text-tertiary">Actions</span>
              {isOperator && result?.analysis_state !== 'submitted' && (
                <Button variant="outline" size="sm" onClick={() => setReAnalyzeOpen(true)} disabled={rep.reanalysis_status === 'running'}>
                  <RotateCw className={`h-3.5 w-3.5 mr-1${rep.reanalysis_status === 'running' ? ' animate-spin' : ''}`} />
                  Re-analyze
                </Button>
              )}
              {showGitHubButton && (
                <IssueButton
                  disabled={!githubIssuesEnabled}
                  tooltip={!githubIssuesEnabled ? 'GitHub issues are disabled on this server' : undefined}
                  label="GitHub Issue"
                  onClick={() => setBugTarget('github')}
                />
              )}
              {showGitLabButton && (
                <IssueButton
                  disabled={!gitlabIssuesEnabled}
                  tooltip={gitlabDisabledTooltip}
                  label="GitLab Issue"
                  onClick={() => setBugTarget('gitlab')}
                />
              )}
              <IssueButton
                disabled={!jiraIssuesEnabled}
                tooltip={!jiraIssuesEnabled ? 'Jira issues are disabled on this server' : undefined}
                label="Jira Ticket"
                onClick={() => setBugTarget('jira')}
              />
              {showLlmAssistedFixButton && (
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() =>
                    dispatch({
                      type: 'OPEN_CHAT_DRAWER',
                      payload: {
                        seed: {
                          key: `llm-assisted-fix:${jobId}:${group.id}:${scopedChildJobName}:${scopedChildBuildNumber}:${++applyFixSeqRef.current}`,
                          message: buildLlmAssistedFixPrompt({
                            testName: rep.test_name,
                            failureSummary: rep.error?.trim() || undefined,
                            classification: classification || undefined,
                            childJobName: scopedChildJobName || undefined,
                            childBuildNumber: scopedChildBuildNumber || undefined,
                          }),
                          prMode: true,
                        },
                      },
                    })
                  }
                >
                  <GitPullRequest className="h-3.5 w-3.5 mr-1" />
                  LLM-Assisted Fix
                </Button>
              )}
              {(githubIssuesEnabled || gitlabIssuesEnabled || jiraIssuesEnabled) && (
                <label className="flex items-center gap-1.5 text-xs text-text-secondary cursor-pointer">
                  <input
                    type="checkbox"
                    checked={includeLinks}
                    onChange={(e) => setIncludeLinks(e.target.checked)}
                    className="rounded border-border-default"
                  />
                  Include links
                </label>
              )}
            </div>

            {/* CLASSIFY line: classification, pattern, track button */}
            <div className="flex flex-wrap items-center gap-3">
              <span className="text-[10px] font-bold uppercase tracking-wider text-text-tertiary">Classify</span>
              <ClassificationSelect
                jobId={jobId}
                testName={rep.test_name}
                testNames={groupTestNames}
                currentClassification={classification}
                childJobName={scopedChildJobName}
                childBuildNumber={scopedChildBuildNumber}
              />
              <PatternSelect
                jobId={jobId}
                testName={rep.test_name}
                testNames={groupTestNames}
                currentPattern={pattern}
                childJobName={scopedChildJobName}
                childBuildNumber={scopedChildBuildNumber}
              />
              {!isViewer && (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button variant="outline" size="sm" onClick={() => setTrackInOpen(true)}>
                      <Link2 className="h-3.5 w-3.5 mr-1" />
                      Track
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent>Link to an existing issue</TooltipContent>
                </Tooltip>
              )}
            </div>

            {/* Tracked item links (indented below CLASSIFY) */}
            {trackedIn[repKey]?.length > 0 && (
              <div className="pl-16 space-y-1">
                {trackedIn[repKey].map((link) => (
                  <div key={link.id} className="flex items-center gap-1.5 text-xs">
                    <TrackerIcon type={link.tracked_in_type} />
                    {isSafeHref(link.tracked_in_url) ? (
                      <a
                        href={link.tracked_in_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="text-text-link hover:underline"
                      >
                        {link.tracked_in_url.replace(/^https?:\/\//, '')}
                      </a>
                    ) : (
                      <span className="text-text-tertiary">{link.tracked_in_url.replace(/^https?:\/\//, '')}</span>
                    )}
                    {link.tracked_in_by && <span className="text-text-tertiary">by {link.tracked_in_by}</span>}
                    {(isAdmin || link.tracked_in_by === username) && (
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <button
                            type="button"
                            className="text-text-tertiary hover:text-signal-red transition-colors"
                            onClick={() => {
                              setTrackedLinkError(null)
                              api.delete(`/results/${jobId}/tracked-in/${link.id}`)
                                .then(() => getTrackedIn(jobId))
                                .then((res) => {
                                  dispatch({ type: 'SET_TRACKED_IN', payload: res.tracked_in ?? {} })
                                })
                                .catch((err) => {
                                  const detail = extractApiDetail(err)
                                  if (detail?.includes('only delete your own')) {
                                    setTrackedLinkError('You can only remove links you added.')
                                  } else {
                                    setTrackedLinkError('Failed to remove tracked link. Please try again.')
                                  }
                                })
                            }}
                            aria-label="Remove tracked link"
                          >
                            <X className="h-3 w-3" />
                          </button>
                        </TooltipTrigger>
                        <TooltipContent>Remove tracked link</TooltipContent>
                      </Tooltip>
                    )}
                  </div>
                ))}
              </div>
            )}
            {trackedLinkError && (
              <p className="pl-16 text-xs text-signal-red">{trackedLinkError}</p>
            )}

            {/* Comments */}
            <CommentsSection jobId={jobId} testNames={groupTestNames} childJobName={scopedChildJobName} childBuildNumber={scopedChildBuildNumber} />
          </CardContent>
        )}
      </Card>

      {/* For grouped failures, the dialog creates an issue for the representative test (first in group) */}
      {bugTarget && (
        <BugCreationDialog
          open={bugTarget !== null}
          onOpenChange={(o) => { if (!o) setBugTarget(null) }}
          jobId={jobId}
          testName={rep.test_name}
          includeLinks={includeLinks}
          target={bugTarget}
          childJobName={scopedChildJobName}
          childBuildNumber={scopedChildBuildNumber}
          defaultProjectKey={serverJiraProjectKey}
          availableRepos={dialogRepos}
          onIssueCreated={(url) => {
            // Refetch tracked-in to get real data from server
            getTrackedIn(jobId)
              .then((res) => dispatch({ type: 'SET_TRACKED_IN', payload: res.tracked_in ?? {} }))
              .catch(() => {})
            void maybeSuggestBugReview(url)
          }}
        />
      )}

      <TrackInDialog
        open={trackInOpen}
        onOpenChange={setTrackInOpen}
        jobId={jobId}
        testName={rep.test_name}

        childJobName={scopedChildJobName}
        childBuildNumber={scopedChildBuildNumber}
      />

      <ConfirmDialog
        open={showBugReviewSuggestion}
        onOpenChange={(open) => { if (!open) dismissBugReviewSuggestion() }}
        title="Mark as reviewed?"
        description="A bug issue was linked to this failure. Would you like to mark it as reviewed?"
        confirmLabel="Yes"
        cancelLabel="No"
        onConfirm={confirmBugReviewSuggestion}
        loading={bugReviewLoading}
      />
      {bugReviewError && (
        <span className="text-sm text-destructive" role="alert">{bugReviewError}</span>
      )}
      {result && (
        <ReAnalyzeDialog
          open={reAnalyzeOpen}
          onOpenChange={setReAnalyzeOpen}
          result={result}
          jobId={jobId}
          failureUuid={rep.id}
        />
      )}
    </>
  )
}
