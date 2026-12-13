import { describe, it, expect } from 'vitest'
import { groupingKey, groupFailures, isCommentInScope, resolvedSignature, scopedGroups } from '../grouping'
import type { AnalysisResult, ChildJobAnalysis, FailureAnalysis } from '@/types'

function makeFailure(
  testName: string,
  errorSig: string,
  overrides: Partial<FailureAnalysis> = {},
): FailureAnalysis {
  return {
    id: `test-uuid-${testName}`,
    test_name: testName,
    error: 'some error',
    analysis: {
      classification: 'CODE ISSUE',
      pattern: '',
      affected_tests: [],
      details: '',
      artifacts_evidence: '',
    },
    error_signature: errorSig,
    ...overrides,
  }
}

function makeChild(
  jobName: string,
  buildNumber: number,
  failures: FailureAnalysis[],
  failedChildren: ChildJobAnalysis[] = [],
): ChildJobAnalysis {
  return {
    id: `${jobName}-${buildNumber}`,
    job_name: jobName,
    build_number: buildNumber,
    jenkins_url: null,
    summary: null,
    note: null,
    failures,
    failed_children: failedChildren,
  }
}

describe('groupingKey', () => {
  it('returns error_signature when present', () => {
    const f = makeFailure('test1', 'sig-abc')
    expect(groupingKey(f)).toBe('sig-abc')
  })

  it('prefers error_signature_v2 over the legacy anchor', () => {
    const f = { ...makeFailure('test1', 'sig-abc'), error_signature_v2: 'sig-v2' }
    expect(groupingKey(f)).toBe('sig-v2')
  })

  it('falls back to unique-{test_name} when no signature', () => {
    const f = makeFailure('test1', '')
    expect(groupingKey(f)).toBe('unique-test1')
  })
})

describe('groupFailures', () => {
  it('groups failures by signature', () => {
    const failures = [
      makeFailure('test1', 'sig-a'),
      makeFailure('test2', 'sig-a'),
      makeFailure('test3', 'sig-b'),
    ]
    const groups = groupFailures(failures)
    expect(groups).toHaveLength(2)
    expect(groups[0].count).toBe(2)
    expect(groups[0].tests).toHaveLength(2)
    expect(groups[1].count).toBe(1)
  })

  it('keeps one group for differing legacy signatures sharing error_signature_v2', () => {
    const failures = [
      { ...makeFailure('test1', 'legacy-a'), error_signature_v2: 'sig-v2' },
      { ...makeFailure('test2', 'legacy-b'), error_signature_v2: 'sig-v2' },
      { ...makeFailure('test3', 'legacy-c'), error_signature_v2: 'sig-v2' },
    ]
    const groups = groupFailures(failures)
    expect(groups).toHaveLength(1)
    expect(groups[0].count).toBe(3)
    expect(groups[0].signature).toBe('sig-v2')
    // legacy anchors survive untouched on each member
    expect(groups[0].tests.map((t) => t.error_signature)).toEqual([
      'legacy-a',
      'legacy-b',
      'legacy-c',
    ])
  })

  it('treats empty signature as unique per test', () => {
    const failures = [
      makeFailure('test1', ''),
      makeFailure('test2', ''),
    ]
    const groups = groupFailures(failures)
    expect(groups).toHaveLength(2)
  })

  it('returns empty array for no failures', () => {
    expect(groupFailures([])).toEqual([])
  })

  it('applies prefix to group IDs', () => {
    const failures = [makeFailure('test1', 'sig-a')]
    const groups = groupFailures(failures, 'child')
    expect(groups[0].id).toBe('child-test-uuid-test1')
  })

  it.each([
    { name: 'empty input', failures: [] as FailureAnalysis[], prefix: '' },
    { name: 'single failure with legacy sig', failures: [makeFailure('t1', 'sig-1')], prefix: '' },
    {
      name: 'interleaved shared and unique signatures',
      failures: [
        makeFailure('t1', 'sig-a'),
        makeFailure('t2', ''),
        makeFailure('t3', 'sig-a'),
        makeFailure('t4', 'sig-b'),
        makeFailure('t5', ''),
      ],
      prefix: 'grp',
    },
    {
      name: 'mixed legacy anchors unified by error_signature_v2',
      failures: [
        makeFailure('t1', 'old-1', { error_signature_v2: 'v2-x' }),
        makeFailure('t2', 'old-2', { error_signature_v2: 'v2-x' }),
        makeFailure('t3', 'v2-x'),
      ],
      prefix: '',
    },
    {
      name: 'duplicate test names with empty signatures and missing UUIDs',
      failures: [
        makeFailure('dup/test[a,b]', '', { id: '' }),
        makeFailure('dup/test[a,b]', '', { id: '' }),
        makeFailure('other', 'sig/with spaces', { id: '' }),
      ],
      prefix: 'child-1',
    },
  ])('preserves partition invariant: $name', ({ failures, prefix }) => {
    const groups = groupFailures(failures, prefix)
    const flattened = groups.flatMap((g) => g.tests)

    // Every input failure lands in exactly one group (zero lost, zero duplicated).
    expect(flattened).toHaveLength(failures.length)
    expect(new Set(flattened).size).toBe(new Set(failures).size)
    for (const f of failures) {
      expect(flattened.filter((x) => x === f)).toHaveLength(1)
    }

    // Group metadata and key consistency.
    const signatures = groups.map((g) => g.signature)
    expect(new Set(signatures).size).toBe(groups.length)
    for (const g of groups) {
      expect(g.tests.length).toBeGreaterThan(0)
      expect(g.count).toBe(g.tests.length)
      expect(g.id.startsWith(`${prefix || 'group'}-`)).toBe(true)
      for (const t of g.tests) {
        expect(groupingKey(t)).toBe(g.signature)
        expect(resolvedSignature(t)).toBe(t.error_signature_v2 || t.error_signature || '')
      }
    }
  })
})

describe('isCommentInScope', () => {
  it.each([
    {
      name: 'parent scope matches bare parent comment',
      comment: { test_name: 'test-a' },
      group: ['test-a', 'test-b'],
      expected: true,
    },
    {
      name: 'parent scope matches explicit empty child fields',
      comment: { test_name: 'test-a', child_job_name: '', child_build_number: 0 },
      group: new Set(['test-a']),
      expected: true,
    },
    {
      name: 'parent scope rejects comment for unlisted test name',
      comment: { test_name: 'test-other' },
      group: ['test-a'],
      expected: false,
    },
    {
      name: 'parent scope rejects child-scoped comment',
      comment: { test_name: 'test-a', child_job_name: 'child-1', child_build_number: 5 },
      group: ['test-a'],
      expected: false,
    },
    {
      name: 'parent scope rejects wildcard child comment',
      comment: { test_name: 'test-a', child_job_name: 'child-1', child_build_number: 0 },
      group: ['test-a'],
      expected: false,
    },
    {
      name: 'parent scope rejects malformed comment with non-zero build number and empty job name',
      comment: { test_name: 'test-a', child_job_name: '', child_build_number: 5 },
      group: ['test-a'],
      expected: false,
    },
    {
      name: 'stray non-zero build number without childJobName rejects parent comment',
      comment: { test_name: 'test-a', child_job_name: '', child_build_number: 0 },
      group: ['test-a'],
      childJobName: '',
      childBuildNumber: 5,
      expected: false,
    },
    {
      name: 'child scope matches exact child job and build',
      comment: { test_name: 'test-a', child_job_name: 'child-1', child_build_number: 5 },
      group: ['test-a'],
      childJobName: 'child-1',
      childBuildNumber: 5,
      expected: true,
    },
    {
      name: 'child scope matches wildcard (build 0) comment for the same child job',
      comment: { test_name: 'test-a', child_job_name: 'child-1', child_build_number: 0 },
      group: ['test-a'],
      childJobName: 'child-1',
      childBuildNumber: 5,
      expected: true,
    },
    {
      name: 'child scope rejects different build of the same child job',
      comment: { test_name: 'test-a', child_job_name: 'child-1', child_build_number: 6 },
      group: ['test-a'],
      childJobName: 'child-1',
      childBuildNumber: 5,
      expected: false,
    },
    {
      name: 'child scope rejects different child job with same build number',
      comment: { test_name: 'test-a', child_job_name: 'child-2', child_build_number: 5 },
      group: ['test-a'],
      childJobName: 'child-1',
      childBuildNumber: 5,
      expected: false,
    },
    {
      name: 'child scope rejects parent comment with same test name',
      comment: { test_name: 'test-a', child_job_name: '', child_build_number: 0 },
      group: ['test-a'],
      childJobName: 'child-1',
      childBuildNumber: 5,
      expected: false,
    },
    {
      name: 'wildcard child scope rejects build-pinned comment',
      comment: { test_name: 'test-a', child_job_name: 'child-1', child_build_number: 5 },
      group: ['test-a'],
      childJobName: 'child-1',
      childBuildNumber: 0,
      expected: false,
    },
  ])('$name', ({ comment, group, childJobName, childBuildNumber, expected }) => {
    expect(isCommentInScope(comment, group, childJobName, childBuildNumber)).toBe(expected)
  })
})

describe('scopedGroups', () => {
  const tree: Pick<AnalysisResult, 'failures' | 'child_job_analyses'> = {
    failures: [makeFailure('shared', 'sig-root'), makeFailure('root-only', 'sig-root')],
    child_job_analyses: [
      makeChild('child-a', 5, [makeFailure('shared', 'sig-c5')], [
        makeChild('grandchild', 9, [makeFailure('shared', 'sig-g9')]),
      ]),
      makeChild('child-a', 7, [makeFailure('shared', 'sig-c7'), makeFailure('c7-only', 'sig-c7')]),
    ],
  }

  it.each([
    { name: 'top-level scope', childJobName: undefined, childBuildNumber: undefined, expectedTests: ['shared', 'root-only'] },
    { name: 'child-a build 5', childJobName: 'child-a', childBuildNumber: 5, expectedTests: ['shared'] },
    { name: 'child-a build 7', childJobName: 'child-a', childBuildNumber: 7, expectedTests: ['shared', 'c7-only'] },
    { name: 'nested grandchild build 9', childJobName: 'grandchild', childBuildNumber: 9, expectedTests: ['shared'] },
    { name: 'unknown child build', childJobName: 'child-a', childBuildNumber: 99, expectedTests: [] },
    { name: 'unknown child job', childJobName: 'missing', childBuildNumber: 5, expectedTests: [] },
  ])('isolates $name', ({ childJobName, childBuildNumber, expectedTests }) => {
    const groups = scopedGroups(tree, childJobName, childBuildNumber)
    expect(groups.flatMap((g) => g.tests.map((t) => t.test_name))).toEqual(expectedTests)
  })
})
