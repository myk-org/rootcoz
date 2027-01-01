import { describe, expect, it } from 'vitest'
import {
  buildSplitRows,
  formatReviewCommentsForChat,
  parseUnifiedDiff,
  summarizeUnifiedDiff,
  type DiffCommentThread,
  type DiffFileStatus,
} from '@/lib/unifiedDiff'

const MULTI_FILE_DIFF = [
  '--- a/src/app.py',
  '+++ b/src/app.py',
  '@@ -10,4 +10,5 @@ def run():',
  '     init()',
  '-    old_call()',
  '+    new_call()',
  '+    extra_check()',
  '     done()',
  '--- /dev/null',
  '+++ b/tests/test_app.py',
  '@@ -0,0 +1,2 @@',
  '+def test_new_call():',
  '+    assert True',
  '--- a/legacy.py',
  '+++ /dev/null',
  '@@ -1,2 +0,0 @@',
  '-def obsolete():',
  '-    pass',
].join('\n')

describe('parseUnifiedDiff', () => {
  it.each<{
    label: string
    raw: string
    expectedFiles: Array<{ path: string; status: DiffFileStatus; additions: number; deletions: number }>
  }>([
    {
      label: 'modified, added, and deleted files in one unified diff',
      raw: MULTI_FILE_DIFF,
      expectedFiles: [
        { path: 'src/app.py', status: 'modified', additions: 2, deletions: 1 },
        { path: 'tests/test_app.py', status: 'added', additions: 2, deletions: 0 },
        { path: 'legacy.py', status: 'deleted', additions: 0, deletions: 2 },
      ],
    },
    {
      label: 'single-line hunk headers without explicit counts and CRLF endings',
      raw: '--- a/foo.txt\t2026-01-01\r\n+++ b/foo.txt\t2026-01-01\r\n@@ -1 +1 @@\r\n-old\r\n+new\r\n\\ No newline at end of file',
      expectedFiles: [{ path: 'foo.txt', status: 'modified', additions: 1, deletions: 1 }],
    },
    {
      label: 'empty diff string',
      raw: '   ',
      expectedFiles: [],
    },
  ])('parses $label', ({ raw, expectedFiles }) => {
    const parsed = parseUnifiedDiff(raw)
    expect(
      parsed.map((f) => ({
        path: f.path,
        status: f.status,
        additions: f.additions,
        deletions: f.deletions,
      })),
    ).toEqual(expectedFiles)
  })

  it('assigns exact old and new line numbers across context, del, and add lines', () => {
    const [file] = parseUnifiedDiff(MULTI_FILE_DIFF)
    expect(file.hunks).toHaveLength(1)
    expect(file.hunks[0].lines).toEqual([
      { type: 'context', oldLine: 10, newLine: 10, text: '    init()' },
      { type: 'del', oldLine: 11, newLine: null, text: '    old_call()' },
      { type: 'add', oldLine: null, newLine: 11, text: '    new_call()' },
      { type: 'add', oldLine: null, newLine: 12, text: '    extra_check()' },
      { type: 'context', oldLine: 12, newLine: 13, text: '    done()' },
    ])
  })

  it('summarizes total files, additions, and deletions', () => {
    expect(summarizeUnifiedDiff(MULTI_FILE_DIFF)).toEqual({
      files: 3,
      additions: 4,
      deletions: 3,
    })
  })
})

describe('buildSplitRows', () => {
  it('pairs consecutive deletions and additions side-by-side and pads uneven runs', () => {
    const [file] = parseUnifiedDiff(MULTI_FILE_DIFF)
    const rows = buildSplitRows(file.hunks[0])

    expect(
      rows.map((r) => [
        r.left ? `${r.left.type}:${r.left.oldLine}:${r.left.text.trim()}` : null,
        r.right ? `${r.right.type}:${r.right.newLine}:${r.right.text.trim()}` : null,
      ]),
    ).toEqual([
      ['context:10:init()', 'context:10:init()'],
      ['del:11:old_call()', 'add:11:new_call()'],
      [null, 'add:12:extra_check()'],
      ['context:12:done()', 'context:13:done()'],
    ])
  })
})

describe('formatReviewCommentsForChat', () => {
  const baseComments: DiffCommentThread[] = [
    {
      id: 'c1',
      file: 'src/app.py',
      side: 'new',
      lineNumber: 12,
      lineText: '    extra_check()',
      body: 'Guard against None here.',
      resolved: false,
      createdAt: '2026-01-01T00:00:00Z',
      replies: [{ id: 'r1', body: 'Also log a warning.', createdAt: '2026-01-01T00:01:00Z' }],
    },
    {
      id: 'c2',
      file: 'src/app.py',
      side: 'old',
      lineNumber: 11,
      lineText: '    old_call()',
      body: 'Keep backward compatibility.',
      resolved: false,
      createdAt: '2026-01-01T00:02:00Z',
      replies: [],
    },
    {
      id: 'c3',
      file: 'tests/test_app.py',
      side: 'new',
      lineNumber: 2,
      lineText: '    assert True',
      body: 'Already resolved nit.',
      resolved: true,
      createdAt: '2026-01-01T00:03:00Z',
      replies: [],
    },
  ]

  it.each<{
    label: string
    target: 'github' | 'gitlab'
    expectedForge: string
  }>([
    { label: 'GitHub PR target', target: 'github', expectedForge: 'GitHub PR' },
    { label: 'GitLab MR target', target: 'gitlab', expectedForge: 'GitLab MR' },
  ])('formats unresolved comments with replies and propose_pr instruction for $label', ({ target, expectedForge }) => {
    const out = formatReviewCommentsForChat({ target, title: 'Fix flaky check' }, baseComments)
    expect(out).toContain(expectedForge)
    expect(out).toContain('Fix flaky check')
    expect(out).toContain('### `src/app.py`')
    expect(out).toContain('**src/app.py:11 (old)**')
    expect(out).toContain('**src/app.py:12 (new)**')
    expect(out).toContain('Guard against None here.')
    expect(out).toContain('- Reply: Also log a warning.')
    expect(out).toContain('propose_pr')
    expect(out).not.toContain('Already resolved nit.')
  })

  it('returns empty string when all comments are resolved', () => {
    const resolvedOnly = baseComments.map((c) => ({ ...c, resolved: true }))
    expect(formatReviewCommentsForChat({ target: 'github', title: 'Fix' }, resolvedOnly)).toBe('')
  })
})
