export type DiffFileStatus = 'added' | 'deleted' | 'modified'

export type DiffLineType = 'context' | 'add' | 'del'

export type DiffSide = 'old' | 'new'

export interface ParsedDiffLine {
  type: DiffLineType
  oldLine: number | null
  newLine: number | null
  text: string
}

export interface ParsedDiffHunk {
  header: string
  oldStart: number
  oldCount: number
  newStart: number
  newCount: number
  lines: ParsedDiffLine[]
}

export interface ParsedDiffFile {
  path: string
  oldPath: string | null
  newPath: string | null
  status: DiffFileStatus
  additions: number
  deletions: number
  hunks: ParsedDiffHunk[]
}

export interface SplitDiffRow {
  left: ParsedDiffLine | null
  right: ParsedDiffLine | null
}

export interface DiffSummary {
  files: number
  additions: number
  deletions: number
}

export interface DiffCommentReply {
  id: string
  body: string
  createdAt: string
}

export interface DiffCommentThread {
  id: string
  file: string
  side: DiffSide
  lineNumber: number
  lineText: string
  body: string
  resolved: boolean
  createdAt: string
  replies: DiffCommentReply[]
}

export interface ReviewDraftSummary {
  target: 'github' | 'gitlab'
  title: string
}

/** Deterministic DOM id for a diff file card. */
export function fileAnchorId(path: string): string {
  return `diff-file-${encodeURIComponent(path)}`
}

/** Deterministic DOM id for an inline comment thread card. */
export function commentAnchorId(commentId: string): string {
  return `diff-comment-${encodeURIComponent(commentId)}`
}

const HUNK_HEADER_RE = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/

/** Normalize a diff header path (`--- a/foo.py\t2026-...` or `/dev/null`). */
function normalizeHeaderPath(rawHeaderValue: string, expectedPrefix: 'a/' | 'b/'): string | null {
  const withoutTimestamp = rawHeaderValue.split('\t', 1)[0].trim()
  if (!withoutTimestamp || withoutTimestamp === '/dev/null') return null
  const unquoted =
    withoutTimestamp.startsWith('"') && withoutTimestamp.endsWith('"')
      ? withoutTimestamp.slice(1, -1)
      : withoutTimestamp
  if (unquoted === '/dev/null') return null
  return unquoted.startsWith(expectedPrefix) ? unquoted.slice(expectedPrefix.length) : unquoted
}

/**
 * Parse standard unified diff text (such as Python `difflib.unified_diff` or
 * `git diff` output) into structured files, hunks, and numbered lines.
 */
export function parseUnifiedDiff(raw: string): ParsedDiffFile[] {
  if (!raw || !raw.trim()) return []

  const lines = raw.replace(/\r\n/g, '\n').split('\n')
  const files: ParsedDiffFile[] = []
  let currentFile: ParsedDiffFile | null = null
  let currentHunk: ParsedDiffHunk | null = null
  let oldLineCursor = 0
  let newLineCursor = 0

  let i = 0
  while (i < lines.length) {
    const line = lines[i]

    // Skip git preamble lines outside hunks.
    if (
      !currentHunk &&
      (line.startsWith('diff --git ') ||
        line.startsWith('index ') ||
        line.startsWith('new file mode ') ||
        line.startsWith('deleted file mode ') ||
        line.startsWith('old mode ') ||
        line.startsWith('new mode '))
    ) {
      i++
      continue
    }

    // File header pair: `--- <old>` followed by `+++ <new>`.
    if (line.startsWith('--- ') && i + 1 < lines.length && lines[i + 1].startsWith('+++ ')) {
      const oldPath = normalizeHeaderPath(line.slice(4), 'a/')
      const newPath = normalizeHeaderPath(lines[i + 1].slice(4), 'b/')
      const status: DiffFileStatus =
        oldPath === null ? 'added' : newPath === null ? 'deleted' : 'modified'
      const path = newPath ?? oldPath ?? 'unknown'

      currentFile = {
        path,
        oldPath,
        newPath,
        status,
        additions: 0,
        deletions: 0,
        hunks: [],
      }
      files.push(currentFile)
      currentHunk = null
      i += 2
      continue
    }

    // Hunk header: `@@ -oldStart,oldCount +newStart,newCount @@ ...`
    const hunkMatch = HUNK_HEADER_RE.exec(line)
    if (hunkMatch && currentFile) {
      const oldStart = parseInt(hunkMatch[1], 10)
      const oldCount = hunkMatch[2] !== undefined ? parseInt(hunkMatch[2], 10) : 1
      const newStart = parseInt(hunkMatch[3], 10)
      const newCount = hunkMatch[4] !== undefined ? parseInt(hunkMatch[4], 10) : 1
      currentHunk = {
        header: line,
        oldStart,
        oldCount,
        newStart,
        newCount,
        lines: [],
      }
      currentFile.hunks.push(currentHunk)
      oldLineCursor = oldStart
      newLineCursor = newStart
      i++
      continue
    }

    if (currentFile && currentHunk) {
      if (line.startsWith('\\ No newline at end of file')) {
        i++
        continue
      }

      const prefix = line[0]
      if (prefix === '+') {
        currentHunk.lines.push({
          type: 'add',
          oldLine: null,
          newLine: newLineCursor++,
          text: line.slice(1),
        })
        currentFile.additions++
        i++
        continue
      }
      if (prefix === '-') {
        currentHunk.lines.push({
          type: 'del',
          oldLine: oldLineCursor++,
          newLine: null,
          text: line.slice(1),
        })
        currentFile.deletions++
        i++
        continue
      }
      if (prefix === ' ') {
        currentHunk.lines.push({
          type: 'context',
          oldLine: oldLineCursor++,
          newLine: newLineCursor++,
          text: line.slice(1),
        })
        i++
        continue
      }

      // Trailing empty string from split('\n') at EOF — do not add as phantom line.
      if (line === '' && i === lines.length - 1) {
        i++
        continue
      }

      // Empty line within a hunk when trailing space was stripped by a serializer.
      const consumedOld = oldLineCursor - currentHunk.oldStart
      const consumedNew = newLineCursor - currentHunk.newStart
      if (line === '' && consumedOld < currentHunk.oldCount && consumedNew < currentHunk.newCount) {
        currentHunk.lines.push({
          type: 'context',
          oldLine: oldLineCursor++,
          newLine: newLineCursor++,
          text: '',
        })
        i++
        continue
      }

      // Leaving hunk body (e.g. blank separator before next `diff --git`).
      currentHunk = null
    }

    i++
  }

  return files
}

/** Count changed files, additions, and deletions in a unified diff string. */
export function summarizeUnifiedDiff(raw: string): DiffSummary {
  const files = parseUnifiedDiff(raw)
  let additions = 0
  let deletions = 0
  for (const file of files) {
    additions += file.additions
    deletions += file.deletions
  }
  return { files: files.length, additions, deletions }
}

/**
 * Pair consecutive deletion and addition runs side-by-side for Split diff mode,
 * keeping context lines aligned across both columns.
 */
export function buildSplitRows(hunk: ParsedDiffHunk): SplitDiffRow[] {
  const rows: SplitDiffRow[] = []
  const lines = hunk.lines
  let i = 0

  while (i < lines.length) {
    const line = lines[i]
    if (line.type === 'context') {
      rows.push({ left: line, right: line })
      i++
      continue
    }

    const dels: ParsedDiffLine[] = []
    while (i < lines.length && lines[i].type === 'del') {
      dels.push(lines[i])
      i++
    }

    const adds: ParsedDiffLine[] = []
    while (i < lines.length && lines[i].type === 'add') {
      adds.push(lines[i])
      i++
    }

    const maxLen = Math.max(dels.length, adds.length)
    for (let j = 0; j < maxLen; j++) {
      rows.push({
        left: dels[j] ?? null,
        right: adds[j] ?? null,
      })
    }
  }

  return rows
}

/**
 * Format unresolved inline review comments into a structured markdown message
 * instructing the chat assistant to address them and re-propose the PR/MR via `propose_pr`.
 */
export function formatReviewCommentsForChat(
  draft: ReviewDraftSummary,
  comments: DiffCommentThread[],
): string {
  const unresolved = comments.filter((c) => !c.resolved && c.body.trim().length > 0)
  if (unresolved.length === 0) return ''

  const prLabel = draft.target === 'gitlab' ? 'GitLab MR' : 'GitHub PR'
  const grouped = new Map<string, DiffCommentThread[]>()
  for (const comment of unresolved) {
    const bucket = grouped.get(comment.file)
    if (bucket) {
      bucket.push(comment)
    } else {
      grouped.set(comment.file, [comment])
    }
  }

  const sections: string[] = []
  for (const [file, fileComments] of grouped) {
    const sorted = [...fileComments].sort((a, b) => {
      if (a.lineNumber !== b.lineNumber) return a.lineNumber - b.lineNumber
      return a.side.localeCompare(b.side)
    })
    const entries = sorted.map((c) => {
      const codePreview = c.lineText.replace(/`/g, "'")
      const lines = [
        `- **${file}:${c.lineNumber} (${c.side})**`,
        `  > \`${codePreview}\``,
        `  ${c.body.trim().replace(/\n/g, '\n  ')}`,
      ]
      for (const reply of c.replies) {
        const replyBody = reply.body.trim()
        if (replyBody) {
          lines.push(`  - Reply: ${replyBody.replace(/\n/g, '\n    ')}`)
        }
      }
      return lines.join('\n')
    })
    sections.push(`### \`${file}\`\n${entries.join('\n')}`)
  }

  const titleSuffix = draft.title.trim() ? ` ("${draft.title.trim()}")` : ''
  return (
    `Review feedback on the proposed ${prLabel}${titleSuffix}:\n\n` +
    `${sections.join('\n\n')}\n\n` +
    `Please address all review comments above and re-propose the updated ${prLabel} using \`propose_pr\` for confirmation.`
  )
}
