import { useEffect, useMemo, useState, type KeyboardEvent } from 'react'
import {
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  MessageSquare,
  Pencil,
  Plus,
  Reply,
  RotateCcw,
  Trash2,
} from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import {
  buildSplitRows,
  commentAnchorId,
  fileAnchorId,
  type DiffCommentThread,
  type DiffFileStatus,
  type DiffSide,
  type ParsedDiffFile,
  type ParsedDiffLine,
} from '@/lib/unifiedDiff'
import { cn } from '@/lib/utils'

export type DiffStyle = 'split' | 'unified'

export interface InlineCommentTarget {
  file: string
  side: DiffSide
  lineNumber: number
  lineText: string
}

export interface DiffJumpTarget {
  file: string
  commentId?: string
  nonce: number
}

export interface UnifiedDiffViewerProps {
  files: ParsedDiffFile[]
  diffStyle: DiffStyle
  interactive?: boolean
  comments?: DiffCommentThread[]
  onAddComment?: (target: InlineCommentTarget, body: string) => void
  onEditComment?: (commentId: string, body: string) => void
  onDeleteComment?: (commentId: string) => void
  onReplyComment?: (commentId: string, body: string) => void
  onToggleResolveComment?: (commentId: string) => void
  activeJumpTarget?: DiffJumpTarget | null
}

const FILE_STATUS_META: Record<
  DiffFileStatus,
  { code: 'A' | 'M' | 'D'; label: string; variant: 'success' | 'default' | 'destructive' }
> = {
  added: { code: 'A', label: 'Added', variant: 'success' },
  modified: { code: 'M', label: 'Modified', variant: 'default' },
  deleted: { code: 'D', label: 'Deleted', variant: 'destructive' },
}

function lineAnchorKey(file: string, side: DiffSide, lineNumber: number): string {
  return `${file}\0${side}\0${lineNumber}`
}

function formatLineBadge(side: DiffSide, lineNumber: number): string {
  return side === 'old' ? `old L${lineNumber}` : `L${lineNumber}`
}

function handleSubmitShortcut(
  e: KeyboardEvent<HTMLTextAreaElement>,
  onSubmit: () => void,
  onCancel: () => void,
) {
  if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
    e.preventDefault()
    onSubmit()
  } else if (e.key === 'Escape') {
    e.preventDefault()
    onCancel()
  }
}

interface InlineCommentFormProps {
  target: InlineCommentTarget
  onSubmit: (body: string) => void
  onCancel: () => void
}

function InlineCommentForm({ target, onSubmit, onCancel }: InlineCommentFormProps) {
  const [body, setBody] = useState('')
  const trimmed = body.trim()

  const submit = () => {
    if (!trimmed) return
    onSubmit(trimmed)
  }

  return (
    <div
      data-testid="inline-comment-form"
      className="my-2 mx-3 rounded-lg border border-border-accent bg-surface-elevated p-3 space-y-2"
    >
      <div className="flex items-center justify-between gap-2 text-xs text-text-tertiary">
        <span className="font-mono">
          Comment on <span className="text-text-primary">{formatLineBadge(target.side, target.lineNumber)}</span>
        </span>
        <span className="text-[11px]">Cmd/Ctrl+Enter to submit</span>
      </div>
      <Textarea
        autoFocus
        rows={3}
        value={body}
        onChange={(e) => setBody(e.target.value)}
        onKeyDown={(e) => handleSubmitShortcut(e, submit, onCancel)}
        placeholder="Leave a review comment..."
        aria-label={`Comment on ${target.file} ${formatLineBadge(target.side, target.lineNumber)}`}
        className="text-sm rounded-md"
      />
      <div className="flex items-center justify-end gap-2">
        <Button type="button" variant="outline" size="sm" onClick={onCancel}>
          Cancel
        </Button>
        <Button type="button" size="sm" disabled={!trimmed} onClick={submit}>
          Add comment
        </Button>
      </div>
    </div>
  )
}

interface InlineCommentThreadCardProps {
  thread: DiffCommentThread
  interactive: boolean
  onEdit?: (commentId: string, body: string) => void
  onDelete?: (commentId: string) => void
  onReply?: (commentId: string, body: string) => void
  onToggleResolve?: (commentId: string) => void
}

function InlineCommentThreadCard({
  thread,
  interactive,
  onEdit,
  onDelete,
  onReply,
  onToggleResolve,
}: InlineCommentThreadCardProps) {
  const [editing, setEditing] = useState(false)
  const [editText, setEditText] = useState(thread.body)
  const [replying, setReplying] = useState(false)
  const [replyText, setReplyText] = useState('')

  const saveEdit = () => {
    const trimmed = editText.trim()
    if (!trimmed) return
    onEdit?.(thread.id, trimmed)
    setEditing(false)
  }

  const submitReply = () => {
    const trimmed = replyText.trim()
    if (!trimmed) return
    onReply?.(thread.id, trimmed)
    setReplyText('')
    setReplying(false)
  }

  if (thread.resolved) {
    return (
      <div
        id={commentAnchorId(thread.id)}
        data-testid={`comment-thread-${thread.id}`}
        className="my-1.5 mx-3 flex items-center justify-between gap-2 rounded-md border border-border-muted bg-surface-elevated px-3 py-1.5 text-xs text-text-tertiary"
      >
        <div className="flex min-w-0 items-center gap-2">
          <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-signal-green" aria-hidden="true" />
          <Badge variant="outline" className="font-mono text-[10px] px-1.5 py-0">
            {formatLineBadge(thread.side, thread.lineNumber)}
          </Badge>
          <span className="font-medium text-text-secondary">Resolved</span>
          <span className="truncate">{thread.body}</span>
        </div>
        {interactive && onToggleResolve && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-6 px-2 text-xs shrink-0"
            onClick={() => onToggleResolve(thread.id)}
          >
            <RotateCcw className="h-3 w-3" />
            Unresolve
          </Button>
        )}
      </div>
    )
  }

  return (
    <div
      id={commentAnchorId(thread.id)}
      data-testid={`comment-thread-${thread.id}`}
      className="my-2 mx-3 rounded-lg border border-border-default bg-surface-elevated p-3 space-y-2 text-sm"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <Badge variant="default" className="font-mono text-[11px] px-2 py-0">
            {formatLineBadge(thread.side, thread.lineNumber)}
          </Badge>
          {thread.lineText && (
            <code className="truncate max-w-md rounded bg-surface-card px-1.5 py-0.5 font-mono text-[11px] text-text-tertiary">
              {thread.lineText.trim()}
            </code>
          )}
        </div>
        {interactive && (
          <div className="flex items-center gap-1 shrink-0">
            {onEdit && !editing && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs"
                onClick={() => {
                  setEditText(thread.body)
                  setEditing(true)
                }}
              >
                <Pencil className="h-3 w-3" />
                Edit
              </Button>
            )}
            {onReply && !replying && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs"
                onClick={() => setReplying(true)}
              >
                <Reply className="h-3 w-3" />
                Reply
              </Button>
            )}
            {onToggleResolve && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs"
                onClick={() => onToggleResolve(thread.id)}
              >
                <CheckCircle2 className="h-3 w-3" />
                Resolve
              </Button>
            )}
            {onDelete && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs text-signal-red hover:text-signal-red"
                onClick={() => onDelete(thread.id)}
              >
                <Trash2 className="h-3 w-3" />
                Delete
              </Button>
            )}
          </div>
        )}
      </div>

      {editing ? (
        <div className="space-y-2">
          <Textarea
            autoFocus
            rows={3}
            value={editText}
            onChange={(e) => setEditText(e.target.value)}
            onKeyDown={(e) => handleSubmitShortcut(e, saveEdit, () => setEditing(false))}
            aria-label="Edit review comment"
            className="text-sm rounded-md"
          />
          <div className="flex items-center justify-end gap-2">
            <Button type="button" variant="outline" size="sm" onClick={() => setEditing(false)}>
              Cancel
            </Button>
            <Button type="button" size="sm" disabled={!editText.trim()} onClick={saveEdit}>
              Save
            </Button>
          </div>
        </div>
      ) : (
        <p className="whitespace-pre-wrap break-words text-sm text-text-primary">{thread.body}</p>
      )}

      {thread.replies.length > 0 && (
        <div className="space-y-1.5 border-l-2 border-border-default pl-3">
          {thread.replies.map((reply) => (
            <div key={reply.id} className="text-xs text-text-secondary whitespace-pre-wrap break-words">
              {reply.body}
            </div>
          ))}
        </div>
      )}

      {replying && (
        <div className="space-y-2 pt-1">
          <Textarea
            autoFocus
            rows={2}
            value={replyText}
            onChange={(e) => setReplyText(e.target.value)}
            onKeyDown={(e) => handleSubmitShortcut(e, submitReply, () => setReplying(false))}
            placeholder="Write a reply..."
            aria-label="Reply to review comment"
            className="text-sm rounded-md"
          />
          <div className="flex items-center justify-end gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => {
                setReplyText('')
                setReplying(false)
              }}
            >
              Cancel
            </Button>
            <Button type="button" size="sm" disabled={!replyText.trim()} onClick={submitReply}>
              Send reply
            </Button>
          </div>
        </div>
      )}
    </div>
  )
}

function lineSurfaceClass(type: ParsedDiffLine['type'] | null): string {
  if (type === 'add') return 'bg-glow-green'
  if (type === 'del') return 'bg-glow-red'
  if (type === 'context') return 'bg-surface-card'
  return 'bg-surface-elevated/50'
}

function lineSign(type: ParsedDiffLine['type']): string {
  if (type === 'add') return '+'
  if (type === 'del') return '-'
  return ' '
}

function lineSignClass(type: ParsedDiffLine['type']): string {
  if (type === 'add') return 'text-signal-green'
  if (type === 'del') return 'text-signal-red'
  return 'text-text-tertiary'
}

export function UnifiedDiffViewer({
  files,
  diffStyle,
  interactive = true,
  comments = [],
  onAddComment,
  onEditComment,
  onDeleteComment,
  onReplyComment,
  onToggleResolveComment,
  activeJumpTarget = null,
}: UnifiedDiffViewerProps) {
  const [collapsedFiles, setCollapsedFiles] = useState<Record<string, boolean>>({})
  const [draftTarget, setDraftTarget] = useState<InlineCommentTarget | null>(null)
  const [lastJumpNonce, setLastJumpNonce] = useState<number | null>(null)

  // Expand a collapsed file synchronously during render when the sidebar jumps to it.
  if (activeJumpTarget && activeJumpTarget.nonce !== lastJumpNonce) {
    setLastJumpNonce(activeJumpTarget.nonce)
    if (collapsedFiles[activeJumpTarget.file]) {
      setCollapsedFiles((prev) => ({ ...prev, [activeJumpTarget.file]: false }))
    }
  }

  // Group comments by (file, side, lineNumber) and count unresolved comments per file.
  const { commentsByAnchor, unresolvedByFile } = useMemo(() => {
    const byAnchor = new Map<string, DiffCommentThread[]>()
    const byFile = new Map<string, number>()
    for (const c of comments) {
      const key = lineAnchorKey(c.file, c.side, c.lineNumber)
      const list = byAnchor.get(key)
      if (list) list.push(c)
      else byAnchor.set(key, [c])
      if (!c.resolved) {
        byFile.set(c.file, (byFile.get(c.file) ?? 0) + 1)
      }
    }
    return { commentsByAnchor: byAnchor, unresolvedByFile: byFile }
  }, [comments])

  // Scroll smoothly once the target element is rendered/expanded.
  useEffect(() => {
    if (!activeJumpTarget) return
    const { file, commentId } = activeJumpTarget
    const timer = window.setTimeout(() => {
      const targetEl =
        (commentId ? document.getElementById(commentAnchorId(commentId)) : null) ??
        document.getElementById(fileAnchorId(file))
      targetEl?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }, 0)
    return () => window.clearTimeout(timer)
  }, [activeJumpTarget])

  const toggleCollapse = (path: string) => {
    setCollapsedFiles((prev) => ({ ...prev, [path]: !prev[path] }))
  }

  const openCommentForm = (target: InlineCommentTarget) => {
    if (!interactive) return
    setDraftTarget((prev) =>
      prev &&
      prev.file === target.file &&
      prev.side === target.side &&
      prev.lineNumber === target.lineNumber
        ? null
        : target,
    )
  }

  const submitDraftComment = (body: string) => {
    if (!draftTarget) return
    onAddComment?.(draftTarget, body)
    setDraftTarget(null)
  }

  const isTargetActive = (file: string, side: DiffSide, lineNumber: number | null) =>
    Boolean(
      draftTarget &&
        lineNumber !== null &&
        draftTarget.file === file &&
        draftTarget.side === side &&
        draftTarget.lineNumber === lineNumber,
    )

  if (files.length === 0) {
    return (
      <div className="rounded-lg border border-border-default bg-surface-card p-6 text-center text-sm text-text-tertiary">
        No file changes in this diff.
      </div>
    )
  }

  return (
    <div className="space-y-4" data-testid="unified-diff-viewer" data-diff-style={diffStyle}>
      {files.map((file) => {
        const isCollapsed = Boolean(collapsedFiles[file.path])
        const statusMeta = FILE_STATUS_META[file.status]
        const fileCommentCount = unresolvedByFile.get(file.path) ?? 0

        return (
          <section
            key={file.path}
            id={fileAnchorId(file.path)}
            data-testid={`diff-file-${file.path}`}
            className="overflow-hidden rounded-lg border border-border-default bg-surface-card"
          >
            {/* File Header */}
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border-default bg-surface-elevated px-3 py-2">
              <div className="flex min-w-0 items-center gap-2">
                <button
                  type="button"
                  onClick={() => toggleCollapse(file.path)}
                  aria-expanded={!isCollapsed}
                  aria-label={`${isCollapsed ? 'Expand' : 'Collapse'} ${file.path}`}
                  className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-text-tertiary hover:bg-surface-hover hover:text-text-primary transition-colors"
                >
                  {isCollapsed ? (
                    <ChevronRight className="h-4 w-4" aria-hidden="true" />
                  ) : (
                    <ChevronDown className="h-4 w-4" aria-hidden="true" />
                  )}
                </button>
                <Badge
                  variant={statusMeta.variant}
                  title={statusMeta.label}
                  className="h-5 w-5 justify-center px-0 text-[11px]"
                >
                  {statusMeta.code}
                </Badge>
                <span className="truncate font-mono text-xs font-medium text-text-primary" title={file.path}>
                  {file.path}
                </span>
              </div>

              <div className="flex items-center gap-2 shrink-0 font-mono text-xs">
                {fileCommentCount > 0 && (
                  <Badge variant="default" className="gap-1 px-2 py-0 text-[11px]">
                    <MessageSquare className="h-3 w-3" aria-hidden="true" />
                    {fileCommentCount}
                  </Badge>
                )}
                <span className="text-signal-green">+{file.additions}</span>
                <span className="text-signal-red">-{file.deletions}</span>
              </div>
            </div>

            {/* File Hunks */}
            {!isCollapsed && (
              <div className="overflow-x-auto">
                {file.hunks.map((hunk, hunkIdx) => (
                  <div key={`${hunk.header}-${hunkIdx}`} className="border-t first:border-t-0 border-border-muted">
                    <div className="bg-glow-blue px-3 py-1 font-mono text-xs text-signal-blue border-b border-border-muted">
                      {hunk.header}
                    </div>

                    {diffStyle === 'unified' ? (
                      <table className="w-full border-collapse font-mono text-xs">
                        <tbody>
                          {hunk.lines.map((line, lineIdx) => {
                            const primarySide: DiffSide = line.type === 'del' ? 'old' : 'new'
                            const primaryLine = primarySide === 'old' ? line.oldLine : line.newLine
                            const oldComments =
                              line.oldLine !== null
                                ? commentsByAnchor.get(lineAnchorKey(file.path, 'old', line.oldLine)) ?? []
                                : []
                            const newComments =
                              line.newLine !== null
                                ? commentsByAnchor.get(lineAnchorKey(file.path, 'new', line.newLine)) ?? []
                                : []
                            const lineComments =
                              line.type === 'del'
                                ? oldComments
                                : line.type === 'add'
                                  ? newComments
                                  : [...oldComments, ...newComments]

                            const showForm =
                              isTargetActive(file.path, 'old', line.oldLine) ||
                              isTargetActive(file.path, 'new', line.newLine)

                            const handleLineClick = () => {
                              if (!interactive || primaryLine === null) return
                              openCommentForm({
                                file: file.path,
                                side: primarySide,
                                lineNumber: primaryLine,
                                lineText: line.text,
                              })
                            }

                            return (
                              <UnifiedLineRows
                                key={`${lineIdx}-${line.oldLine ?? 'n'}-${line.newLine ?? 'n'}`}
                                file={file.path}
                                line={line}
                                interactive={interactive}
                                onOpenForm={handleLineClick}
                                comments={lineComments}
                                showForm={showForm}
                                draftTarget={draftTarget}
                                onSubmitComment={submitDraftComment}
                                onCancelComment={() => setDraftTarget(null)}
                                onEditComment={onEditComment}
                                onDeleteComment={onDeleteComment}
                                onReplyComment={onReplyComment}
                                onToggleResolveComment={onToggleResolveComment}
                              />
                            )
                          })}
                        </tbody>
                      </table>
                    ) : (
                      <table className="w-full table-fixed border-collapse font-mono text-xs">
                        <tbody>
                          {buildSplitRows(hunk).map((row, rowIdx) => {
                            const leftComments =
                              row.left?.oldLine != null
                                ? commentsByAnchor.get(lineAnchorKey(file.path, 'old', row.left.oldLine)) ?? []
                                : []
                            const rightComments =
                              row.right?.newLine != null
                                ? commentsByAnchor.get(lineAnchorKey(file.path, 'new', row.right.newLine)) ?? []
                                : []
                            const rowComments = [...leftComments, ...rightComments]
                            const showForm =
                              isTargetActive(file.path, 'old', row.left?.oldLine ?? null) ||
                              isTargetActive(file.path, 'new', row.right?.newLine ?? null)

                            return (
                              <SplitLineRows
                                key={`${rowIdx}-${row.left?.oldLine ?? 'n'}-${row.right?.newLine ?? 'n'}`}
                                file={file.path}
                                left={row.left}
                                right={row.right}
                                interactive={interactive}
                                onOpenLeft={() => {
                                  if (row.left?.oldLine != null) {
                                    openCommentForm({
                                      file: file.path,
                                      side: 'old',
                                      lineNumber: row.left.oldLine,
                                      lineText: row.left.text,
                                    })
                                  }
                                }}
                                onOpenRight={() => {
                                  if (row.right?.newLine != null) {
                                    openCommentForm({
                                      file: file.path,
                                      side: 'new',
                                      lineNumber: row.right.newLine,
                                      lineText: row.right.text,
                                    })
                                  }
                                }}
                                comments={rowComments}
                                showForm={showForm}
                                draftTarget={draftTarget}
                                onSubmitComment={submitDraftComment}
                                onCancelComment={() => setDraftTarget(null)}
                                onEditComment={onEditComment}
                                onDeleteComment={onDeleteComment}
                                onReplyComment={onReplyComment}
                                onToggleResolveComment={onToggleResolveComment}
                              />
                            )
                          })}
                        </tbody>
                      </table>
                    )}
                  </div>
                ))}
              </div>
            )}
          </section>
        )
      })}
    </div>
  )
}

interface SharedThreadRowProps {
  colSpan: number
  comments: DiffCommentThread[]
  showForm: boolean
  draftTarget: InlineCommentTarget | null
  interactive: boolean
  onSubmitComment: (body: string) => void
  onCancelComment: () => void
  onEditComment?: (commentId: string, body: string) => void
  onDeleteComment?: (commentId: string) => void
  onReplyComment?: (commentId: string, body: string) => void
  onToggleResolveComment?: (commentId: string) => void
}

function ThreadAndFormRows({
  colSpan,
  comments,
  showForm,
  draftTarget,
  interactive,
  onSubmitComment,
  onCancelComment,
  onEditComment,
  onDeleteComment,
  onReplyComment,
  onToggleResolveComment,
}: SharedThreadRowProps) {
  if (comments.length === 0 && !(showForm && draftTarget)) return null

  return (
    <tr className="bg-surface-card border-y border-border-muted">
      <td colSpan={colSpan} className="p-0 font-sans">
        {comments.map((thread) => (
          <InlineCommentThreadCard
            key={thread.id}
            thread={thread}
            interactive={interactive}
            onEdit={onEditComment}
            onDelete={onDeleteComment}
            onReply={onReplyComment}
            onToggleResolve={onToggleResolveComment}
          />
        ))}
        {showForm && draftTarget && (
          <InlineCommentForm
            target={draftTarget}
            onSubmit={onSubmitComment}
            onCancel={onCancelComment}
          />
        )}
      </td>
    </tr>
  )
}

interface UnifiedLineRowsProps {
  file: string
  line: ParsedDiffLine
  interactive: boolean
  onOpenForm: () => void
  comments: DiffCommentThread[]
  showForm: boolean
  draftTarget: InlineCommentTarget | null
  onSubmitComment: (body: string) => void
  onCancelComment: () => void
  onEditComment?: (commentId: string, body: string) => void
  onDeleteComment?: (commentId: string) => void
  onReplyComment?: (commentId: string, body: string) => void
  onToggleResolveComment?: (commentId: string) => void
}

function UnifiedLineRows({
  file,
  line,
  interactive,
  onOpenForm,
  comments,
  showForm,
  draftTarget,
  onSubmitComment,
  onCancelComment,
  onEditComment,
  onDeleteComment,
  onReplyComment,
  onToggleResolveComment,
}: UnifiedLineRowsProps) {
  const lineNumber = line.type === 'del' ? line.oldLine : line.newLine
  const side: DiffSide = line.type === 'del' ? 'old' : 'new'
  const colSpan = interactive ? 5 : 4

  return (
    <>
      <tr
        className={cn(
          'group leading-5',
          lineSurfaceClass(line.type),
          interactive && 'cursor-pointer hover:bg-surface-hover',
        )}
        onClick={interactive ? onOpenForm : undefined}
      >
        {interactive && (
          <td className="w-7 select-none px-1 text-center align-top">
            {lineNumber !== null && (
              <button
                type="button"
                aria-label={`Add comment on ${file} ${formatLineBadge(side, lineNumber)}`}
                onClick={(e) => {
                  e.stopPropagation()
                  onOpenForm()
                }}
                className="inline-flex h-4 w-4 items-center justify-center rounded bg-signal-blue text-white opacity-0 transition-opacity group-hover:opacity-100 focus-visible:opacity-100"
              >
                <Plus className="h-3 w-3" aria-hidden="true" />
              </button>
            )}
          </td>
        )}
        <td className="w-12 select-none border-r border-border-muted px-2 text-right align-top text-text-tertiary">
          {line.oldLine ?? ''}
        </td>
        <td className="w-12 select-none border-r border-border-muted px-2 text-right align-top text-text-tertiary">
          {line.newLine ?? ''}
        </td>
        <td className={cn('w-5 select-none pl-2 pr-1 align-top font-semibold', lineSignClass(line.type))}>
          {lineSign(line.type)}
        </td>
        <td
          className={cn(
            'whitespace-pre-wrap break-all pr-3 align-top',
            line.type === 'context' ? 'text-text-secondary' : 'text-text-primary',
          )}
        >
          {line.text || '\u00A0'}
        </td>
      </tr>
      <ThreadAndFormRows
        colSpan={colSpan}
        comments={comments}
        showForm={showForm}
        draftTarget={draftTarget}
        interactive={interactive}
        onSubmitComment={onSubmitComment}
        onCancelComment={onCancelComment}
        onEditComment={onEditComment}
        onDeleteComment={onDeleteComment}
        onReplyComment={onReplyComment}
        onToggleResolveComment={onToggleResolveComment}
      />
    </>
  )
}

interface SplitLineRowsProps {
  file: string
  left: ParsedDiffLine | null
  right: ParsedDiffLine | null
  interactive: boolean
  onOpenLeft: () => void
  onOpenRight: () => void
  comments: DiffCommentThread[]
  showForm: boolean
  draftTarget: InlineCommentTarget | null
  onSubmitComment: (body: string) => void
  onCancelComment: () => void
  onEditComment?: (commentId: string, body: string) => void
  onDeleteComment?: (commentId: string) => void
  onReplyComment?: (commentId: string, body: string) => void
  onToggleResolveComment?: (commentId: string) => void
}

function SplitHalfCells({
  file,
  line,
  side,
  interactive,
  onOpen,
  withRightBorder,
}: {
  file: string
  line: ParsedDiffLine | null
  side: DiffSide
  interactive: boolean
  onOpen: () => void
  withRightBorder?: boolean
}) {
  const lineNumber = side === 'old' ? line?.oldLine ?? null : line?.newLine ?? null
  const clickable = interactive && line !== null && lineNumber !== null
  const bg = lineSurfaceClass(line ? line.type : null)

  return (
    <>
      <td
        className={cn(
          'w-14 select-none border-r border-border-muted px-1.5 text-right align-top text-text-tertiary',
          bg,
          clickable && 'cursor-pointer',
        )}
        onClick={clickable ? onOpen : undefined}
      >
        <div className="flex items-center justify-end gap-1">
          {clickable && (
            <button
              type="button"
              aria-label={`Add comment on ${file} ${formatLineBadge(side, lineNumber)}`}
              onClick={(e) => {
                e.stopPropagation()
                onOpen()
              }}
              className="inline-flex h-4 w-4 shrink-0 items-center justify-center rounded bg-signal-blue text-white opacity-0 transition-opacity group-hover:opacity-100 focus-visible:opacity-100"
            >
              <Plus className="h-3 w-3" aria-hidden="true" />
            </button>
          )}
          <span>{lineNumber ?? ''}</span>
        </div>
      </td>
      <td
        className={cn(
          'w-5 select-none pl-1.5 pr-1 align-top font-semibold',
          bg,
          line ? lineSignClass(line.type) : 'text-text-tertiary',
          clickable && 'cursor-pointer',
        )}
        onClick={clickable ? onOpen : undefined}
      >
        {line ? lineSign(line.type) : ''}
      </td>
      <td
        className={cn(
          'whitespace-pre-wrap break-all pr-2 align-top',
          bg,
          withRightBorder && 'border-r border-border-default',
          line?.type === 'context' ? 'text-text-secondary' : 'text-text-primary',
          clickable && 'cursor-pointer hover:bg-surface-hover',
        )}
        onClick={clickable ? onOpen : undefined}
      >
        {line ? line.text || '\u00A0' : '\u00A0'}
      </td>
    </>
  )
}

function SplitLineRows({
  file,
  left,
  right,
  interactive,
  onOpenLeft,
  onOpenRight,
  comments,
  showForm,
  draftTarget,
  onSubmitComment,
  onCancelComment,
  onEditComment,
  onDeleteComment,
  onReplyComment,
  onToggleResolveComment,
}: SplitLineRowsProps) {
  return (
    <>
      <tr className="group leading-5">
        <SplitHalfCells
          file={file}
          line={left}
          side="old"
          interactive={interactive}
          onOpen={onOpenLeft}
          withRightBorder
        />
        <SplitHalfCells
          file={file}
          line={right}
          side="new"
          interactive={interactive}
          onOpen={onOpenRight}
        />
      </tr>
      <ThreadAndFormRows
        colSpan={6}
        comments={comments}
        showForm={showForm}
        draftTarget={draftTarget}
        interactive={interactive}
        onSubmitComment={onSubmitComment}
        onCancelComment={onCancelComment}
        onEditComment={onEditComment}
        onDeleteComment={onDeleteComment}
        onReplyComment={onReplyComment}
        onToggleResolveComment={onToggleResolveComment}
      />
    </>
  )
}
