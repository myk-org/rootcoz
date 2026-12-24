import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import {
  AlertCircle,
  ArrowLeft,
  Check,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FileCode2,
  GitBranch,
  GitFork,
  GitPullRequest,
  MessageSquare,
  Send,
  Sparkles,
  X,
} from 'lucide-react'
import { api, ApiError, extractApiDetail } from '@/lib/api'
import { isSafeHref } from '@/lib/autoLink'
import {
  CHAT_CONSENT_REJECT_MESSAGE,
  parseChatConsentNotice,
  prDiffReviewPath,
} from '@/lib/chatConsent'
import {
  formatReviewCommentsForChat,
  parseUnifiedDiff,
  type DiffCommentThread,
  type DiffFileStatus,
} from '@/lib/unifiedDiff'
import { useSSE } from '@/lib/useSSE'
import { cn, repoNameFromUrl } from '@/lib/utils'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ChatMarkdown } from '@/components/shared/ChatMarkdown'
import { LoadingSpinner } from '@/components/shared/LoadingSpinner'
import { ThemeToggle } from '@/components/shared/ThemeToggle'
import {
  UnifiedDiffViewer,
  type DiffJumpTarget,
  type DiffStyle,
  type InlineCommentTarget,
} from '@/components/shared/UnifiedDiffViewer'
import type { ChatMessage } from '@/types'

export interface ChatPrDraftDetail {
  confirmation_id: string
  confirmation_code: string
  status: 'pending' | 'expired' | 'consumed'
  job_id: string
  target: 'github' | 'gitlab'
  target_repo: string
  head_repo: string
  base_branch: string
  head_branch: string
  using_fork: boolean
  fork_exists: boolean
  draft: boolean
  title: string
  body: string
  commit_message: string
  unified_diff: string
  similar_prs: Array<{ number: number; title: string; url: string }>
}

const COMMENTS_STORAGE_PREFIX = 'rootcoz-pr-diff-comments:'

const FILE_STATUS_BADGE: Record<
  DiffFileStatus,
  { code: 'A' | 'M' | 'D'; variant: 'success' | 'default' | 'destructive' }
> = {
  added: { code: 'A', variant: 'success' },
  modified: { code: 'M', variant: 'default' },
  deleted: { code: 'D', variant: 'destructive' },
}

let commentSeq = 0
function createCommentId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `comment-${Date.now()}-${++commentSeq}`
}

function commentsStorageKey(draftId: string): string {
  return `${COMMENTS_STORAGE_PREFIX}${draftId}`
}

function loadStoredComments(draftId: string): DiffCommentThread[] {
  try {
    const raw = sessionStorage.getItem(commentsStorageKey(draftId))
    if (!raw) return []
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed.filter(
      (item): item is DiffCommentThread =>
        Boolean(item) &&
        typeof item === 'object' &&
        typeof (item as DiffCommentThread).id === 'string' &&
        typeof (item as DiffCommentThread).file === 'string' &&
        ((item as DiffCommentThread).side === 'old' || (item as DiffCommentThread).side === 'new') &&
        typeof (item as DiffCommentThread).lineNumber === 'number' &&
        typeof (item as DiffCommentThread).body === 'string' &&
        typeof (item as DiffCommentThread).resolved === 'boolean' &&
        Array.isArray((item as DiffCommentThread).replies),
    )
  } catch {
    return []
  }
}

function saveStoredComments(draftId: string, comments: DiffCommentThread[]): void {
  try {
    if (comments.length === 0) {
      sessionStorage.removeItem(commentsStorageKey(draftId))
    } else {
      sessionStorage.setItem(commentsStorageKey(draftId), JSON.stringify(comments))
    }
  } catch {
    // Ignore storage quota or private browsing errors.
  }
}

interface ActionBanner {
  tone: 'success' | 'error'
  message: string
}

export function PrDiffReviewPage() {
  const { jobId = '', draftId = '' } = useParams<{ jobId: string; draftId: string }>()

  const [draftState, setDraftState] = useState<{
    draftId: string
    loading: boolean
    draft: ChatPrDraftDetail | null
    errorStatus: number | null
    errorMessage: string | null
  }>({
    draftId,
    loading: true,
    draft: null,
    errorStatus: null,
    errorMessage: null,
  })
  const [reloadNonce, setReloadNonce] = useState(0)
  const [diffStyle, setDiffStyle] = useState<DiffStyle>('split')
  const [metadataOpen, setMetadataOpen] = useState(true)

  const [commentsState, setCommentsState] = useState<{
    draftId: string
    items: DiffCommentThread[]
  }>(() => ({ draftId, items: draftId ? loadStoredComments(draftId) : [] }))

  // Synchronize comments cleanly when navigating between draftIds.
  if (commentsState.draftId !== draftId) {
    setCommentsState({ draftId, items: draftId ? loadStoredComments(draftId) : [] })
  }
  const comments = commentsState.items

  const updateComments = useCallback(
    (updater: (prev: DiffCommentThread[]) => DiffCommentThread[]) => {
      setCommentsState((prev) => {
        const base = prev.draftId === draftId ? prev.items : loadStoredComments(draftId)
        const next = updater(base)
        if (draftId) saveStoredComments(draftId, next)
        return { draftId, items: next }
      })
    },
    [draftId],
  )

  const [submitting, setSubmitting] = useState<'publish' | 'approve' | 'reject' | null>(null)
  const [actionBanner, setActionBanner] = useState<ActionBanner | null>(null)
  const [decisionSent, setDecisionSent] = useState<'approved' | 'rejected' | null>(null)
  const [newerProposalId, setNewerProposalId] = useState<string | null>(null)
  const [jumpTarget, setJumpTarget] = useState<DiffJumpTarget | null>(null)
  const jumpSeqRef = useRef(0)

  // Reset per-draft UI banners when draftId changes.
  const [lastDraftId, setLastDraftId] = useState(draftId)
  if (lastDraftId !== draftId) {
    setLastDraftId(draftId)
    setActionBanner(null)
    setDecisionSent(null)
    setNewerProposalId(null)
    setJumpTarget(null)
  }

  // Fetch draft detail.
  useEffect(() => {
    if (!draftId) return
    let cancelled = false
    const controller = new AbortController()
    setDraftState({
      draftId,
      loading: true,
      draft: null,
      errorStatus: null,
      errorMessage: null,
    })

    api
      .get<ChatPrDraftDetail>(`/api/chat-pr/drafts/${encodeURIComponent(draftId)}`, {
        signal: controller.signal,
      })
      .then((data) => {
        if (cancelled) return
        setDraftState({
          draftId,
          loading: false,
          draft: data,
          errorStatus: null,
          errorMessage: null,
        })
      })
      .catch((err) => {
        if (cancelled) return
        if ((err as { name?: unknown } | null)?.name === 'AbortError') return
        const status = err instanceof ApiError ? err.status : null
        const detail = extractApiDetail(err)
        const message =
          status === 404
            ? 'PR / MR draft not found. It may have expired or been removed.'
            : status === 403
              ? 'You do not have permission to view this PR / MR draft.'
              : detail || 'Failed to load PR / MR draft.'
        setDraftState({
          draftId,
          loading: false,
          draft: null,
          errorStatus: status,
          errorMessage: message,
        })
      })

    return () => {
      cancelled = true
      controller.abort()
    }
  }, [draftId, reloadNonce])

  // Watch job chat SSE for a newer PR/MR proposal with a different proposalId.
  const checkLatestProposal = useCallback(async () => {
    if (!jobId || !draftId) return
    try {
      const history = await api.get<{ messages?: ChatMessage[] }>(
        `/api/chat/${encodeURIComponent(jobId)}`,
      )
      const msgs = history.messages ?? []
      for (let i = msgs.length - 1; i >= 0; i--) {
        const notice = parseChatConsentNotice(msgs[i])
        if (notice?.isPrProposal) {
          if (notice.proposalId !== draftId) {
            setNewerProposalId(notice.proposalId)
          }
          break
        }
      }
    } catch {
      // Ignore transient refresh errors during SSE polling.
    }
  }, [jobId, draftId])

  const sseEvents = useMemo(
    () => ({ 'chat-changed': () => void checkLatestProposal() }),
    [checkLatestProposal],
  )
  useSSE(jobId ? `chat:${jobId}` : null, sseEvents)

  const draft = draftState.draftId === draftId ? draftState.draft : null
  const loading = draftState.draftId !== draftId || draftState.loading
  const errorMessage = draftState.draftId === draftId ? draftState.errorMessage : null
  const errorStatus = draftState.draftId === draftId ? draftState.errorStatus : null

  const parsedFiles = useMemo(
    () => (draft ? parseUnifiedDiff(draft.unified_diff) : []),
    [draft],
  )

  const unresolvedComments = useMemo(
    () => comments.filter((c) => !c.resolved),
    [comments],
  )

  const unresolvedCountByFile = useMemo(() => {
    const map = new Map<string, number>()
    for (const c of unresolvedComments) {
      map.set(c.file, (map.get(c.file) ?? 0) + 1)
    }
    return map
  }, [unresolvedComments])

  const handleAddComment = useCallback(
    (target: InlineCommentTarget, body: string) => {
      const next: DiffCommentThread = {
        id: createCommentId(),
        file: target.file,
        side: target.side,
        lineNumber: target.lineNumber,
        lineText: target.lineText,
        body,
        resolved: false,
        createdAt: new Date().toISOString(),
        replies: [],
      }
      updateComments((prev) => [...prev, next])
    },
    [updateComments],
  )

  const handleEditComment = useCallback(
    (commentId: string, body: string) => {
      updateComments((prev) =>
        prev.map((c) => (c.id === commentId ? { ...c, body } : c)),
      )
    },
    [updateComments],
  )

  const handleDeleteComment = useCallback(
    (commentId: string) => {
      updateComments((prev) => prev.filter((c) => c.id !== commentId))
    },
    [updateComments],
  )

  const handleReplyComment = useCallback(
    (commentId: string, body: string) => {
      updateComments((prev) =>
        prev.map((c) =>
          c.id === commentId
            ? {
                ...c,
                replies: [
                  ...c.replies,
                  { id: createCommentId(), body, createdAt: new Date().toISOString() },
                ],
              }
            : c,
        ),
      )
    },
    [updateComments],
  )

  const handleToggleResolve = useCallback(
    (commentId: string) => {
      updateComments((prev) =>
        prev.map((c) => (c.id === commentId ? { ...c, resolved: !c.resolved } : c)),
      )
    },
    [updateComments],
  )

  const handlePublish = async () => {
    if (!draft || !jobId || unresolvedComments.length === 0 || submitting) return
    const message = formatReviewCommentsForChat(draft, comments)
    if (!message) return
    setSubmitting('publish')
    setActionBanner(null)
    try {
      await api.post(`/api/chat/${encodeURIComponent(jobId)}`, { message })
      const publishedCount = unresolvedComments.length
      updateComments((prev) => prev.filter((c) => c.resolved))
      setActionBanner({
        tone: 'success',
        message: `Published ${publishedCount} review ${publishedCount === 1 ? 'comment' : 'comments'} to chat. The AI will update the proposal.`,
      })
    } catch (err) {
      setActionBanner({
        tone: 'error',
        message: extractApiDetail(err) || 'Failed to publish review comments to chat.',
      })
    } finally {
      setSubmitting(null)
    }
  }

  const handleApprove = async () => {
    if (!draft || !jobId || submitting || draft.status !== 'pending') return
    setSubmitting('approve')
    setActionBanner(null)
    try {
      await api.post(`/api/chat/${encodeURIComponent(jobId)}`, {
        message: draft.confirmation_code,
      })
      setDecisionSent('approved')
      setActionBanner({
        tone: 'success',
        message: `Approval code ${draft.confirmation_code} sent to chat — opening ${draft.target === 'gitlab' ? 'GitLab MR' : 'GitHub PR'}.`,
      })
    } catch (err) {
      setActionBanner({
        tone: 'error',
        message: extractApiDetail(err) || 'Failed to send approval to chat.',
      })
    } finally {
      setSubmitting(null)
    }
  }

  const handleReject = async () => {
    if (!draft || !jobId || submitting || draft.status !== 'pending') return
    setSubmitting('reject')
    setActionBanner(null)
    try {
      await api.post(`/api/chat/${encodeURIComponent(jobId)}`, {
        message: CHAT_CONSENT_REJECT_MESSAGE,
      })
      setDecisionSent('rejected')
      setActionBanner({
        tone: 'success',
        message: 'Rejection sent to chat — this draft will not be pushed or opened.',
      })
    } catch (err) {
      setActionBanner({
        tone: 'error',
        message: extractApiDetail(err) || 'Failed to send rejection to chat.',
      })
    } finally {
      setSubmitting(null)
    }
  }

  const triggerJump = (file: string, commentId?: string) => {
    setJumpTarget({ file, commentId, nonce: ++jumpSeqRef.current })
  }

  const forgeLabel = draft?.target === 'gitlab' ? 'GitLab MR' : 'GitHub PR'
  const prNoun = draft?.target === 'gitlab' ? 'MR' : 'PR'
  const effectiveJobId = draft?.job_id || jobId
  const canApproveOrReject = draft?.status === 'pending' && decisionSent === null

  if (loading) {
    return (
      <div className="flex min-h-screen flex-col items-center justify-center gap-3 bg-surface-page text-text-secondary">
        <LoadingSpinner size="lg" />
        <p className="text-sm">Loading PR / MR diff...</p>
      </div>
    )
  }

  if (errorMessage || !draft) {
    return (
      <div className="flex min-h-screen flex-col bg-surface-page text-text-primary">
        <header className="flex items-center justify-between border-b border-border-default bg-surface-card px-4 py-3">
          <Button asChild variant="ghost" size="sm">
            <Link to={jobId ? `/results/${jobId}` : '/'}>
              <ArrowLeft className="h-4 w-4" />
              Back to Report
            </Link>
          </Button>
          <ThemeToggle />
        </header>
        <main className="flex flex-1 items-center justify-center p-6">
          <div
            role="alert"
            className="max-w-md w-full rounded-xl border border-border-default bg-surface-card p-6 space-y-4 text-center"
          >
            <div className="mx-auto flex h-10 w-10 items-center justify-center rounded-full bg-glow-red text-signal-red">
              <AlertCircle className="h-5 w-5" aria-hidden="true" />
            </div>
            <div className="space-y-1">
              <h1 className="font-display text-base font-semibold text-text-primary">
                {errorStatus === 404
                  ? 'Draft Not Found'
                  : errorStatus === 403
                    ? 'Access Denied'
                    : 'Unable to Load Diff'}
              </h1>
              <p className="text-sm text-text-secondary">{errorMessage ?? 'PR / MR draft unavailable.'}</p>
            </div>
            <div className="flex flex-wrap items-center justify-center gap-2">
              {jobId && (
                <>
                  <Button asChild variant="outline" size="sm">
                    <Link to={`/results/${jobId}`}>Back to Report</Link>
                  </Button>
                  <Button asChild variant="outline" size="sm">
                    <Link to={`/chat/${jobId}`}>Open Chat</Link>
                  </Button>
                </>
              )}
              {errorStatus !== 404 && errorStatus !== 403 && (
                <Button size="sm" onClick={() => setReloadNonce((n) => n + 1)}>
                  Retry
                </Button>
              )}
            </div>
          </div>
        </main>
      </div>
    )
  }

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-surface-page text-text-primary">
      {/* Live SSE banner when a newer PR/MR proposal lands in chat */}
      {newerProposalId && (
        <div
          role="status"
          data-testid="newer-proposal-banner"
          className="flex flex-wrap items-center justify-between gap-2 border-b border-border-accent bg-glow-blue px-4 py-2 text-xs text-text-primary shrink-0"
        >
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-signal-blue shrink-0" aria-hidden="true" />
            <span className="font-medium">New diff proposal ready — Load latest</span>
          </div>
          <Button asChild size="sm" className="h-7 px-3 text-xs">
            <Link to={prDiffReviewPath(effectiveJobId, newerProposalId)}>
              Load latest
            </Link>
          </Button>
        </div>
      )}

      {/* Top Header Bar */}
      <header className="shrink-0 border-b border-border-default bg-surface-card px-4 py-3 space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-3">
          {/* Left: Back link, badges, title */}
          <div className="flex min-w-0 flex-1 items-center gap-2.5">
            <Button asChild variant="ghost" size="sm" className="h-8 px-2 shrink-0">
              <Link to={`/results/${effectiveJobId}`}>
                <ArrowLeft className="h-4 w-4" />
                Report
              </Link>
            </Button>
            <Badge variant="default" className="shrink-0 gap-1">
              <GitPullRequest className="h-3 w-3" aria-hidden="true" />
              {forgeLabel}
            </Badge>
            {draft.draft && (
              <Badge variant="outline" className="shrink-0">
                Draft
              </Badge>
            )}
            {draft.status === 'expired' && (
              <Badge variant="warning" className="shrink-0">
                Expired
              </Badge>
            )}
            {draft.status === 'consumed' && (
              <Badge variant="success" className="shrink-0">
                Processed
              </Badge>
            )}
            <h1 className="truncate font-display text-sm font-semibold text-text-primary" title={draft.title}>
              {draft.title}
            </h1>
          </div>

          {/* Right: Split/Unified toggle, Publish, Approve, Reject, ThemeToggle */}
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <div
              role="group"
              aria-label="Diff view style"
              className="inline-flex rounded-md border border-border-default bg-surface-elevated p-0.5"
            >
              <Button
                type="button"
                variant={diffStyle === 'split' ? 'default' : 'ghost'}
                size="sm"
                aria-pressed={diffStyle === 'split'}
                className="h-7 px-2.5 text-xs"
                onClick={() => setDiffStyle('split')}
              >
                Split
              </Button>
              <Button
                type="button"
                variant={diffStyle === 'unified' ? 'default' : 'ghost'}
                size="sm"
                aria-pressed={diffStyle === 'unified'}
                className="h-7 px-2.5 text-xs"
                onClick={() => setDiffStyle('unified')}
              >
                Unified
              </Button>
            </div>

            {unresolvedComments.length > 0 && (
              <Button
                type="button"
                size="sm"
                disabled={submitting !== null}
                onClick={() => void handlePublish()}
                data-testid="publish-comments-btn"
              >
                <Send className="h-3.5 w-3.5" />
                Publish ({unresolvedComments.length})
              </Button>
            )}

            {canApproveOrReject && (
              <>
                <Button
                  type="button"
                  size="sm"
                  disabled={submitting !== null}
                  onClick={() => void handleApprove()}
                  data-testid="approve-pr-btn"
                >
                  <Check className="h-3.5 w-3.5" />
                  Approve &amp; Open {prNoun}
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={submitting !== null}
                  onClick={() => void handleReject()}
                  data-testid="reject-pr-btn"
                >
                  <X className="h-3.5 w-3.5" />
                  Reject
                </Button>
              </>
            )}

            <ThemeToggle />
          </div>
        </div>

        {/* Sub-row: Branch & Repo metadata */}
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-text-secondary">
          <span className="inline-flex items-center gap-1.5 font-mono">
            <GitBranch className="h-3.5 w-3.5 text-text-tertiary shrink-0" aria-hidden="true" />
            <span className="text-text-primary">{draft.head_branch}</span>
            <span className="text-text-tertiary">→</span>
            <span className="text-text-primary">{draft.base_branch}</span>
          </span>
          <span className="font-mono text-text-tertiary truncate" title={draft.target_repo}>
            {draft.target_repo}
          </span>
          {draft.using_fork && (
            <span className="inline-flex items-center gap-1 font-mono text-signal-purple">
              <GitFork className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
              Fork: {repoNameFromUrl(draft.head_repo)}
              {!draft.fork_exists && ' (will be created)'}
            </span>
          )}
        </div>
      </header>

      {/* Expired / Consumed notice */}
      {draft.status !== 'pending' && (
        <div
          role="status"
          data-testid="draft-status-banner"
          className={cn(
            'shrink-0 border-b px-4 py-2 text-xs',
            draft.status === 'expired'
              ? 'border-signal-orange/30 bg-glow-orange text-signal-orange'
              : 'border-signal-green/30 bg-glow-green text-signal-green',
          )}
        >
          {draft.status === 'expired'
            ? 'This PR / MR draft has expired and can no longer be approved directly. Publish comments or return to chat to request a new proposal.'
            : 'This PR / MR draft has already been processed.'}
        </div>
      )}

      {/* Main Split Workspace: Left Sidebar + Right Diff Viewport */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {/* Left Sidebar */}
        <aside
          aria-label="Diff navigation"
          className="hidden md:flex w-72 shrink-0 flex-col border-r border-border-default bg-surface-card overflow-y-auto"
        >
          {/* Files list */}
          <div className="p-3 border-b border-border-muted">
            <h2 className="flex items-center gap-1.5 font-display text-xs font-semibold uppercase tracking-wider text-text-tertiary mb-2">
              <FileCode2 className="h-3.5 w-3.5" aria-hidden="true" />
              Files ({parsedFiles.length})
            </h2>
            {parsedFiles.length === 0 ? (
              <p className="text-xs text-text-tertiary">No files changed</p>
            ) : (
              <ul className="space-y-1">
                {parsedFiles.map((file) => {
                  const statusBadge = FILE_STATUS_BADGE[file.status]
                  const count = unresolvedCountByFile.get(file.path) ?? 0
                  return (
                    <li key={file.path}>
                      <button
                        type="button"
                        onClick={() => triggerJump(file.path)}
                        className="flex w-full items-center justify-between gap-2 rounded-md px-2 py-1.5 text-left text-xs transition-colors hover:bg-surface-hover"
                      >
                        <span className="flex min-w-0 items-center gap-1.5">
                          <Badge
                            variant={statusBadge.variant}
                            className="h-4 w-4 shrink-0 justify-center px-0 text-[10px]"
                          >
                            {statusBadge.code}
                          </Badge>
                          <span className="truncate font-mono text-text-primary" title={file.path}>
                            {file.path}
                          </span>
                        </span>
                        <span className="flex items-center gap-1.5 shrink-0 font-mono text-[11px]">
                          {count > 0 && (
                            <Badge variant="default" className="px-1.5 py-0 text-[10px]">
                              {count}
                            </Badge>
                          )}
                          <span className="text-signal-green">+{file.additions}</span>
                          <span className="text-signal-red">-{file.deletions}</span>
                        </span>
                      </button>
                    </li>
                  )
                })}
              </ul>
            )}
          </div>

          {/* Pending Comments list */}
          <div className="p-3 flex-1">
            <h2 className="flex items-center gap-1.5 font-display text-xs font-semibold uppercase tracking-wider text-text-tertiary mb-2">
              <MessageSquare className="h-3.5 w-3.5" aria-hidden="true" />
              Pending Comments ({unresolvedComments.length})
            </h2>
            {unresolvedComments.length === 0 ? (
              <p className="text-xs text-text-tertiary">
                Click any diff line to add an inline review comment.
              </p>
            ) : (
              <ul className="space-y-1.5">
                {unresolvedComments.map((comment) => (
                  <li key={comment.id}>
                    <button
                      type="button"
                      onClick={() => triggerJump(comment.file, comment.id)}
                      className="w-full rounded-md border border-border-muted bg-surface-elevated p-2 text-left transition-colors hover:bg-surface-hover"
                    >
                      <div className="font-mono text-[11px] font-medium text-signal-blue truncate">
                        {comment.file}:{comment.lineNumber}
                        {comment.side === 'old' ? ' (old)' : ''}
                      </div>
                      <p className="mt-0.5 line-clamp-2 text-xs text-text-secondary">
                        {comment.body}
                      </p>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </aside>

        {/* Right Main Diff Area */}
        <main className="flex-1 min-w-0 overflow-y-auto p-4 space-y-4">
          {/* Action confirmation / error banner */}
          {actionBanner && (
            <div
              role={actionBanner.tone === 'error' ? 'alert' : 'status'}
              data-testid="pr-diff-action-banner"
              className={cn(
                'flex flex-wrap items-center justify-between gap-2 rounded-lg border px-4 py-2.5 text-sm',
                actionBanner.tone === 'success'
                  ? 'border-signal-green/40 bg-glow-green text-text-primary'
                  : 'border-signal-red/40 bg-glow-red text-signal-red',
              )}
            >
              <span>{actionBanner.message}</span>
              {actionBanner.tone === 'success' && (
                <div className="flex items-center gap-2 shrink-0">
                  <Button asChild variant="outline" size="sm" className="h-7 px-2.5 text-xs">
                    <Link to={`/chat/${effectiveJobId}`}>Open Chat</Link>
                  </Button>
                  <Button asChild variant="ghost" size="sm" className="h-7 px-2.5 text-xs">
                    <Link to={`/results/${effectiveJobId}`}>Back to Report</Link>
                  </Button>
                </div>
              )}
            </div>
          )}

          {/* Collapsible PR Metadata Panel */}
          <section className="rounded-lg border border-border-default bg-surface-card overflow-hidden">
            <button
              type="button"
              onClick={() => setMetadataOpen((prev) => !prev)}
              aria-expanded={metadataOpen}
              className="flex w-full items-center justify-between gap-2 bg-surface-elevated px-3 py-2 text-left text-xs font-medium text-text-primary hover:bg-surface-hover transition-colors"
            >
              <span className="flex min-w-0 items-center gap-2">
                {metadataOpen ? (
                  <ChevronDown className="h-4 w-4 text-text-tertiary shrink-0" aria-hidden="true" />
                ) : (
                  <ChevronRight className="h-4 w-4 text-text-tertiary shrink-0" aria-hidden="true" />
                )}
                <span className="font-display uppercase tracking-wider text-text-tertiary shrink-0">
                  {prNoun} Details
                </span>
                {!metadataOpen && draft.commit_message && (
                  <span className="truncate font-mono text-text-secondary">
                    {draft.commit_message}
                  </span>
                )}
              </span>
              {draft.similar_prs.length > 0 && (
                <Badge variant="warning" className="shrink-0">
                  {draft.similar_prs.length} similar open {prNoun}
                  {draft.similar_prs.length === 1 ? '' : 's'}
                </Badge>
              )}
            </button>

            {metadataOpen && (
              <div className="border-t border-border-muted p-4 space-y-4 text-sm">
                <div>
                  <h3 className="text-[11px] font-display uppercase tracking-wider text-text-tertiary mb-1">
                    Commit Message
                  </h3>
                  <p className="rounded-md border border-border-muted bg-surface-elevated px-3 py-2 font-mono text-xs text-text-primary whitespace-pre-wrap">
                    {draft.commit_message}
                  </p>
                </div>

                {draft.body && (
                  <div>
                    <h3 className="text-[11px] font-display uppercase tracking-wider text-text-tertiary mb-1">
                      Description
                    </h3>
                    <div className="rounded-md border border-border-muted bg-surface-elevated px-3 py-2">
                      <ChatMarkdown content={draft.body} />
                    </div>
                  </div>
                )}

                {draft.similar_prs.length > 0 && (
                  <div>
                    <h3 className="text-[11px] font-display uppercase tracking-wider text-text-tertiary mb-1">
                      Similar Open {prNoun}s
                    </h3>
                    <ul className="space-y-1">
                      {draft.similar_prs.map((item) => (
                        <li key={item.number} className="text-xs">
                          {isSafeHref(item.url) ? (
                            <a
                              href={item.url}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="inline-flex items-center gap-1.5 text-text-link hover:underline"
                            >
                              <span className="font-mono">#{item.number}</span>{' '}
                              <span>{item.title}</span>
                              <ExternalLink className="h-3 w-3 shrink-0" aria-hidden="true" />
                            </a>
                          ) : (
                            <span className="text-text-secondary">
                              #{item.number} {item.title}
                            </span>
                          )}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            )}
          </section>

          {/* Interactive Diff Viewer */}
          <UnifiedDiffViewer
            files={parsedFiles}
            diffStyle={diffStyle}
            interactive
            comments={comments}
            onAddComment={handleAddComment}
            onEditComment={handleEditComment}
            onDeleteComment={handleDeleteComment}
            onReplyComment={handleReplyComment}
            onToggleResolveComment={handleToggleResolve}
            activeJumpTarget={jumpTarget}
          />
        </main>
      </div>
    </div>
  )
}
