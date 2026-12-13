import { describe, expect, it } from 'vitest'
import {
  PROVIDER_FAILURE_DETAILS,
  collectAllTestKeys,
  countAllFailures,
  countProviderFailures,
  countUnclassifiedFailures,
  countUnreviewedFailures,
  findChildNode,
  reviewedKeyCount,
  unreviewedKeyCount,
} from '@/lib/failureKeys'
import type { ChildJobAnalysis, FailureAnalysis, ReviewState } from '@/types'

/** One failure with the classification the server stored for it. */
function makeFailure(
  testName: string,
  classification: string,
  extra: Partial<FailureAnalysis> = {},
): FailureAnalysis {
  return {
    id: `${testName}-id`,
    test_name: testName,
    error: 'boom',
    analysis: { classification, pattern: '', affected_tests: [], details: '', artifacts_evidence: '' },
    error_signature: 'sig',
    ...extra,
  }
}

/** One failure the provider placeholder was stored on, unclassified. */
function makeProviderFailure(testName: string, analysisError?: string): FailureAnalysis {
  return {
    ...makeFailure(testName, ''),
    analysis: {
      classification: '',
      pattern: '',
      affected_tests: [],
      details: PROVIDER_FAILURE_DETAILS,
      artifacts_evidence: '',
    },
    ...(analysisError ? { analysis_error: analysisError } : {}),
  }
}

/** One child job with a single failing test at the given build. */
function makeChild(jobName: string, buildNumber: number): ChildJobAnalysis {
  return {
    id: `${jobName}-${buildNumber}`,
    job_name: jobName,
    build_number: buildNumber,
    jenkins_url: null,
    summary: null,
    note: null,
    failures: [
      {
        id: `${jobName}-${buildNumber}-f`,
        test_name: 'test-x',
        error: 'error-x',
        analysis: { classification: 'PRODUCT BUG', pattern: '', affected_tests: ['test-x'], details: '', artifacts_evidence: '' },
        error_signature: 'sig-x',
      },
    ],
    failed_children: [],
  }
}

const child5 = () => [makeChild('child', 5)]

describe('countUnreviewedFailures', () => {
  it.each([
    // No review at all: unreviewed.
    { name: 'child failure is unreviewed when no review exists', reviews: {}, expected: 1 },
    { name: 'exact-build child review marks reviewed', reviews: { 'child#5::test-x': true }, expected: 0 },
    // A child test reviewed without a build number is stored under the wildcard
    // key — the server accepts it for any build of that child job.
    { name: 'wildcard (build 0) review covers any build, mirroring the server gate', reviews: { 'child#0::test-x': true }, expected: 0 },
    // Exact key reviewed → reviewed, even when the wildcard entry is unreviewed.
    { name: 'exact-build review wins over an unreviewed wildcard review', reviews: { 'child#5::test-x': true, 'child#0::test-x': false }, expected: 0 },
    // resolve_failure_review skips non-completed exact entries and tries the
    // wildcard — the frontend count must match or the button blocks a push
    // the server would allow.
    { name: 'falls back to the wildcard review when the exact-build entry is not reviewed', reviews: { 'child#5::test-x': false, 'child#0::test-x': true }, expected: 0 },
    // A review pinned to build 3 never covers the same test at build 5.
    { name: "does not cover a different build with that build's exact review", reviews: { 'child#3::test-x': true }, expected: 1 },
    // Wildcard reviews stay scoped to their own child job…
    { name: 'keeps a wildcard review scoped to its own child job', reviews: { 'child-a#0::test-x': true }, children: [makeChild('child-b', 5)], expected: 1 },
    // …and never cover a top-level test with the same name.
    { name: 'keeps a wildcard review away from top-level tests', reviews: { 'child-a#0::test-x': true }, failures: [{ test_name: 'test-x' }], children: [], expected: 1 },
    // Parent and child failures each resolve review through their own precedence.
    {
      name: 'counts parent and child failures together, each through its own precedence',
      reviews: { 'test-parent': true, 'child#0::test-x': true },
      failures: [{ test_name: 'test-parent' }, { test_name: 'test-unreviewed' }],
      children: [makeChild('child', 7)],
      expected: 1,
    },
    // The server gates a push against the subtree it exports; reviewing the
    // subtree's own key must clear its failures without touching the parent.
    { name: 'reviewed child stays reviewed while its parent is unreviewed (no scope)', reviews: { 'child#5::test-x': true }, failures: [{ test_name: 'test-parent' }], expected: 1 },
    { name: 'a reviewed child subtree passes the gate when scoped to it', reviews: { 'child#5::test-x': true }, failures: [{ test_name: 'test-parent' }], scope: { childJobName: 'child', childBuildNumber: 5 }, expected: 0 },
    {
      name: 'finds a nested child scope inside a failed child tree',
      reviews: { 'inner#9::test-x': true },
      children: [{ ...makeChild('outer', 5), failures: [], failed_children: [makeChild('inner', 9)] }],
      scope: { childJobName: 'inner', childBuildNumber: 9 },
      expected: 0,
    },
    // Fail closed for the push gate: an unmatched child scope falls back to the full tree.
    {
      name: 'falls back to full tree (fail closed) when scoped child job does not exist',
      reviews: {},
      failures: [{ test_name: 'test-parent' }],
      children: [makeChild('child', 5)],
      scope: { childJobName: 'nonexistent', childBuildNumber: 5 },
      expected: 2,
    },
    {
      name: 'falls back to full tree (fail closed) when scoped child build does not match any node',
      reviews: {},
      failures: [{ test_name: 'test-parent' }],
      children: [makeChild('child', 5)],
      scope: { childJobName: 'child', childBuildNumber: 999 },
      expected: 2,
    },
  ])('$name', ({ reviews, failures = [] as Array<{ test_name: string }>, children = child5(), scope, expected }) => {
    const reviewState: Record<string, ReviewState> = {}
    for (const [key, reviewed] of Object.entries(reviews)) {
      reviewState[key] = { reviewed, username: 'user', updated_at: '2025-01-01T00:00:00Z' }
    }
    expect(countUnreviewedFailures(failures, children, reviewState, scope)).toBe(expected)
  })

  it.each<
    { name: string; reviews: Record<string, ReviewState>; expected: number }
  >([
    {
      name: 'rejects unattributed exact review (empty username)',
      reviews: { 'child#5::test-x': { reviewed: true, username: '', updated_at: '2025-01-01T00:00:00Z' } },
      expected: 1,
    },
    {
      name: 'rejects unattributed wildcard build-0 review (empty username)',
      reviews: { 'child#0::test-x': { reviewed: true, username: '', updated_at: '2025-01-01T00:00:00Z' } },
      expected: 1,
    },
    {
      name: 'falls back to attributed wildcard review when exact review has empty username',
      reviews: {
        'child#5::test-x': { reviewed: true, username: '', updated_at: '2025-01-01T00:00:00Z' },
        'child#0::test-x': { reviewed: true, username: 'alice', updated_at: '2025-01-01T00:00:00Z' },
      },
      expected: 0,
    },
  ])('$name', ({ reviews, expected }) => {
    expect(countUnreviewedFailures([], child5(), reviews)).toBe(expected)
  })
})

describe('tree counting conservation', () => {
  const buildReviewMap = (entries: Record<string, boolean>): Record<string, ReviewState> =>
    Object.fromEntries(
      Object.entries(entries).map(([k, reviewed]) => [
        k,
        { reviewed, username: 'alice', updated_at: '2025-01-01T00:00:00Z' },
      ]),
    )

  const deepTree = (): { failures: FailureAnalysis[]; children: ChildJobAnalysis[] } => ({
    failures: [makeFailure('shared-test', 'CODE ISSUE'), makeFailure('suite#1::case', 'PRODUCT BUG')],
    children: [
      {
        ...makeChild('child-a', 5),
        failures: [makeFailure('shared-test', 'CODE ISSUE'), makeFailure('tests/a.py::test_x[p#1]', 'CODE ISSUE')],
        failed_children: [
          {
            ...makeChild('grandchild', 9),
            failures: [makeFailure('shared-test', 'CODE ISSUE')],
          },
        ],
      },
      {
        ...makeChild('child-a', 7),
        failures: [makeFailure('shared-test', 'PRODUCT BUG')],
      },
    ],
  })

  it.each([
    { name: 'empty tree', failures: [] as FailureAnalysis[], children: [] as ChildJobAnalysis[], reviews: {} as Record<string, boolean>, expectedUnreviewed: 0 },
    { name: 'deep tree with no reviews', ...deepTree(), reviews: {} as Record<string, boolean>, expectedUnreviewed: 6 },
    {
      name: 'duplicate test names across parent and two child builds isolate cleanly',
      ...deepTree(),
      reviews: { 'shared-test': true, 'child-a#5::shared-test': true } as Record<string, boolean>,
      expectedUnreviewed: 4,
    },
    {
      name: 'parent test name containing #1:: does not match a suite#0::case review',
      ...deepTree(),
      reviews: { 'suite#0::case': true } as Record<string, boolean>,
      expectedUnreviewed: 6,
    },
    {
      name: 'fully reviewed nested tree with exact keys',
      ...deepTree(),
      reviews: {
        'shared-test': true,
        'suite#1::case': true,
        'child-a#5::shared-test': true,
        'child-a#7::shared-test': true,
        'child-a#5::tests/a.py::test_x[p#1]': true,
        'grandchild#9::shared-test': true,
      } as Record<string, boolean>,
      expectedUnreviewed: 0,
    },
  ])('$name', ({ failures, children, reviews, expectedUnreviewed }) => {
    const reviewMap = buildReviewMap(reviews)
    const total = countAllFailures(failures, children)
    const keys = collectAllTestKeys(failures, children)
    const reviewed = reviewedKeyCount(keys, reviewMap)
    const unreviewedByKey = unreviewedKeyCount(keys, reviewMap)
    const unreviewedByTree = countUnreviewedFailures(failures, children, reviewMap)

    expect(keys).toHaveLength(total)
    expect(unreviewedByKey).toBe(expectedUnreviewed)
    expect(unreviewedByTree).toBe(expectedUnreviewed)
    expect(reviewed + unreviewedByKey).toBe(total)
    expect(reviewed + unreviewedByTree).toBe(total)
  })

  it('conserves reviewed + unreviewed === subtree total at every child scope', () => {
    const { failures, children } = deepTree()
    const reviewMap = buildReviewMap({
      'child-a#5::shared-test': true,
      'grandchild#9::shared-test': true,
    })

    for (const scope of [
      { childJobName: 'child-a', childBuildNumber: 5 },
      { childJobName: 'child-a', childBuildNumber: 7 },
      { childJobName: 'grandchild', childBuildNumber: 9 },
    ]) {
      const node = findChildNode(children, scope.childJobName, scope.childBuildNumber)
      expect(node).toBeDefined()
      const subtreeKeys = collectAllTestKeys(
        node!.failures,
        node!.failed_children,
        node!.job_name,
        node!.build_number,
      )
      const subtreeTotal = countAllFailures(node!.failures, node!.failed_children)
      const subtreeReviewed = reviewedKeyCount(subtreeKeys, reviewMap)
      const subtreeUnreviewed = countUnreviewedFailures(failures, children, reviewMap, scope)

      expect(subtreeKeys).toHaveLength(subtreeTotal)
      expect(subtreeReviewed + subtreeUnreviewed).toBe(subtreeTotal)
    }
  })
})

describe('countUnclassifiedFailures', () => {
  it.each([
    { name: 'counts failures whose stored classification is empty', failures: [makeFailure('test-a', ''), makeFailure('test-b', 'CODE ISSUE')], overrides: {}, expected: 1 },
    // storage._effective_classification strips before deciding.
    { name: 'treats a whitespace-only classification as empty, as the server does', failures: [makeFailure('test-a', '  ')], overrides: {}, expected: 1 },
    // The banner is derived from this count, so a classification the reviewer
    // just saved must clear it immediately.
    { name: 'lets a live reviewer override clear a failure without a refetch', failures: [makeFailure('test-a', '')], overrides: { 'test-a': 'PRODUCT BUG' }, expected: 0 },
    // Child failures resolve overrides through their own review key…
    { name: 'counts child failures through their own review key', children: [{ ...makeChild('child', 5), failures: [makeFailure('test-x', '')] }], overrides: {}, expected: 1 },
    { name: 'a child-scoped review key clears the child failure', children: [{ ...makeChild('child', 5), failures: [makeFailure('test-x', '')] }], overrides: { 'child#5::test-x': 'CODE ISSUE' }, expected: 0 },
    { name: 'a wildcard child override clears any build of that child, matching server effective_override', children: [{ ...makeChild('child', 5), failures: [makeFailure('test-x', '')] }], overrides: { 'child#0::test-x': 'PRODUCT BUG' }, expected: 0 },
    { name: 'a whitespace-only override falls back to wildcard or stored classification', children: [{ ...makeChild('child', 5), failures: [makeFailure('test-x', 'CODE ISSUE')] }], overrides: { 'child#5::test-x': '   ' }, expected: 0 },
    // …a top-level override for the same test name never covers a child scope.
    { name: 'a top-level override never covers a child scope', children: [{ ...makeChild('child', 5), failures: [makeFailure('test-x', '')] }], overrides: { 'test-x': 'CODE ISSUE' }, expected: 1 },
    // Pins the shared `walkChildTree` traversal: a hand-rolled walk that stops
    // after one level would drift from `countAllFailures` here.
    {
      name: 'counts unclassified failures at every depth of the child tree',
      children: [{
        ...makeChild('child', 5),
        failures: [makeFailure('test-c', '')],
        failed_children: [{
          ...makeChild('grandchild', 9),
          failures: [makeFailure('test-g', ''), makeFailure('test-h', '  ')],
        }],
      }],
      failures: [makeFailure('test-p', ''), makeFailure('test-ok', 'CODE ISSUE')],
      overrides: {},
      expected: 4,
    },
    { name: 'a reviewer override at any depth clears exactly its own failure', children: [{
        ...makeChild('child', 5),
        failures: [makeFailure('test-c', '')],
        failed_children: [{
          ...makeChild('grandchild', 9),
          failures: [makeFailure('test-g', ''), makeFailure('test-h', '  ')],
        }],
      }],
      failures: [makeFailure('test-p', ''), makeFailure('test-ok', 'CODE ISSUE')],
      overrides: { 'grandchild#9::test-g': 'PRODUCT BUG', 'child#5::test-c': 'CODE ISSUE' },
      expected: 2,
    },
    // Same empty classifications as a failed analysis, but the model was never
    // asked — mirrors the server's `incomplete_failures` analysis-state gate.
    { name: 'never counts an ingest-only job, whose analysis has not run yet', failures: [makeFailure('test-a', ''), makeFailure('test-b', '')], overrides: {}, state: 'submitted', expected: 0 },
    { name: '…but the same failures after an analysis that produced nothing do count', failures: [makeFailure('test-a', ''), makeFailure('test-b', '')], overrides: {}, state: 'analyzed', expected: 2 },
  ])('$name', ({ failures = [], children = [], overrides = {}, state, expected }) => {
    expect(countUnclassifiedFailures(failures, children, overrides as Record<string, string>, state)).toBe(expected)
  })
})

describe('countProviderFailures', () => {
  const refused: FailureAnalysis = {
    ...makeFailure('test-r', ''),
    analysis: {
      classification: '',
      pattern: '',
      affected_tests: [],
      // A refusal carries its own sentence instead of the placeholder, so the
      // banner must not say the model returned nothing classifiable.
      details: 'AI session refused: the session could not be created for enmaas/glm',
      artifacts_evidence: '',
    },
  }

  it.each([
    // Same traversal as `countUnclassifiedFailures`, narrower predicate.
    { name: 'counts only failures carrying the provider placeholder', failures: [makeProviderFailure('test-a'), makeFailure('test-b', '')], overrides: {}, expected: 1 },
    // A narration-only reply shares the placeholder but is not a provider
    // outage, so the banner must not blame credentials for it.
    { name: 'skips a placeholder row that explains itself in analysis_error', failures: [makeProviderFailure('test-a'), makeProviderFailure('test-b', 'no classification')], overrides: {}, expected: 1 },
    { name: 'counts a refused session as a failed provider call, not an empty answer', failures: [refused, makeProviderFailure('test-a'), makeFailure('test-b', '')], overrides: {}, expected: 2 },
    { name: 'lets a live reviewer override clear a provider placeholder', failures: [makeProviderFailure('test-a')], overrides: { 'test-a': 'PRODUCT BUG' }, expected: 0 },
    {
      name: 'counts placeholders through their own review key in the child tree',
      failures: [makeProviderFailure('test-p')],
      children: [{
        ...makeChild('child', 5),
        failures: [makeProviderFailure('test-c')],
        failed_children: [{ ...makeChild('grandchild', 9), failures: [makeProviderFailure('test-g')] }],
      }],
      overrides: {},
      expected: 3,
    },
    { name: 'a child-scoped override clears exactly its own failure, at any depth', failures: [makeProviderFailure('test-p')],
      children: [{
        ...makeChild('child', 5),
        failures: [makeProviderFailure('test-c')],
        failed_children: [{ ...makeChild('grandchild', 9), failures: [makeProviderFailure('test-g')] }],
      }],
      overrides: { 'grandchild#9::test-g': 'CODE ISSUE', 'test-p': 'PRODUCT BUG' },
      expected: 1,
    },
    { name: 'never counts an ingest-only job', failures: [makeProviderFailure('test-a')], overrides: {}, state: 'submitted', expected: 0 },
    { name: '…but an analyzed job with the placeholder does count', failures: [makeProviderFailure('test-a')], overrides: {}, state: 'analyzed', expected: 1 },
  ])('$name', ({ failures, children = [], overrides = {}, state, expected }) => {
    expect(countProviderFailures(failures, children, overrides as Record<string, string>, state)).toBe(expected)
  })
})
