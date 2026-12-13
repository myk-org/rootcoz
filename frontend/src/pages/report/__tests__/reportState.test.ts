import { describe, expect, it } from 'vitest'
import {
  collectReportProviderIds,
  initialState,
  reportReducer,
  type ReportAction,
  type ReportState,
} from '../reportState'
import { scopeKey, type SelectedGroup } from '../failureUpdates'
import type { AnalysisResult, ChildJobAnalysis, FailureAnalysis } from '@/types'

function makeFailure(
  testName: string,
  signature = `sig-${testName}`,
  overrides: Partial<FailureAnalysis> = {},
): FailureAnalysis {
  return {
    id: `uuid-${testName}`,
    test_name: testName,
    error: 'boom',
    error_signature: signature,
    analysis: {
      classification: 'PRODUCT BUG',
      pattern: 'UNKNOWN',
      affected_tests: [testName],
      details: 'details',
      artifacts_evidence: '',
      code_fix: { file: 'a.py', line: '1', change: 'fix' },
      product_bug_report: { title: 'bug', severity: 'high', component: 'core', description: 'desc', evidence: '', jira_search_keywords: [], jira_matches: [] },
    },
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

function makeResult(overrides: Partial<AnalysisResult> = {}): AnalysisResult {
  return {
    job_id: 'job-1',
    job_name: 'main-job',
    build_number: 10,
    jenkins_url: null,
    status: 'completed',
    summary: '',
    ai_provider: 'claude',
    ai_model: 'sonnet',
    failures: [makeFailure('shared'), makeFailure('root-b')],
    child_job_analyses: [
      makeChild('child-a', 5, [makeFailure('shared', 'sig-c5')], [
        makeChild('grandchild', 9, [makeFailure('shared', 'sig-g9')]),
      ]),
      makeChild('child-a', 7, [makeFailure('shared', 'sig-c7')]),
    ],
    ...overrides,
  }
}

function withResult(result: AnalysisResult = makeResult()): ReportState {
  return reportReducer(initialState, {
    type: 'SET_RESULT',
    payload: { result, createdAt: '2025-01-01T00:00:00Z', completedAt: '', analysisStartedAt: '' },
  })
}

describe('reportReducer draft count floor', () => {
  it.each([
    { name: 'decrement from zero stays at zero', actions: ['dec', 'dec', 'dec'] as const, expected: 0 },
    { name: 'balanced inc and dec returns to zero', actions: ['inc', 'inc', 'dec', 'dec'] as const, expected: 0 },
    { name: 'extra decrements never go negative before incrementing', actions: ['dec', 'inc', 'dec', 'dec', 'inc'] as const, expected: 1 },
  ])('$name', ({ actions, expected }) => {
    let state = initialState
    for (const op of actions) {
      state = reportReducer(state, {
        type: op === 'inc' ? 'INCREMENT_DRAFT_COUNT' : 'DECREMENT_DRAFT_COUNT',
      })
      expect(state.commentDraftCount).toBeGreaterThanOrEqual(0)
    }
    expect(state.commentDraftCount).toBe(expected)
  })
})

describe('reportReducer selection transitions', () => {
  const topGroup: SelectedGroup = { id: 'group-uuid-shared', testNames: ['shared'] }
  const child5Group: SelectedGroup = {
    id: 'group-uuid-shared',
    testNames: ['shared'],
    childJobName: 'child-a',
    childBuildNumber: 5,
  }
  const child7Group: SelectedGroup = {
    id: 'group-uuid-shared',
    testNames: ['shared'],
    childJobName: 'child-a',
    childBuildNumber: 7,
  }

  it('isolates identical group IDs across scopes and makes toggle an involution', () => {
    let state = withResult()
    state = reportReducer(state, { type: 'TOGGLE_GROUP_SELECTION', payload: topGroup })
    state = reportReducer(state, { type: 'TOGGLE_GROUP_SELECTION', payload: child5Group })
    state = reportReducer(state, { type: 'TOGGLE_GROUP_SELECTION', payload: child7Group })
    expect(Object.keys(state.selection).sort()).toEqual([
      scopeKey(topGroup, topGroup.id),
      scopeKey(child5Group, child5Group.id),
      scopeKey(child7Group, child7Group.id),
    ].sort())

    // Toggling one scope off leaves the other scopes untouched.
    state = reportReducer(state, { type: 'TOGGLE_GROUP_SELECTION', payload: child5Group })
    expect(state.selection[scopeKey(child5Group, child5Group.id)]).toBeUndefined()
    expect(state.selection[scopeKey(topGroup, topGroup.id)]).toEqual(topGroup)
    expect(state.selection[scopeKey(child7Group, child7Group.id)]).toEqual(child7Group)
  })

  it('SET_GROUP_SELECTION is idempotent and scoped', () => {
    let state = withResult()
    state = reportReducer(state, {
      type: 'SET_GROUP_SELECTION',
      payload: { groups: [topGroup, child5Group], selected: true },
    })
    const once = state.selection
    state = reportReducer(state, {
      type: 'SET_GROUP_SELECTION',
      payload: { groups: [topGroup, child5Group], selected: true },
    })
    expect(state.selection).toEqual(once)

    state = reportReducer(state, {
      type: 'SET_GROUP_SELECTION',
      payload: { groups: [child5Group], selected: false },
    })
    expect(Object.keys(state.selection)).toEqual([scopeKey(topGroup, topGroup.id)])
  })

  it('reconciles selection on same-job SET_RESULT and clears selection on different job_id', () => {
    let state = withResult()
    state = reportReducer(state, {
      type: 'SET_GROUP_SELECTION',
      payload: { groups: [topGroup, { id: 'group-uuid-root-b', testNames: ['root-b'] }], selected: true },
    })

    // Same job refresh drops root-b: selection prunes root-b and keeps shared.
    const refreshed = makeResult({ failures: [makeFailure('shared')] })
    state = reportReducer(state, {
      type: 'SET_RESULT',
      payload: { result: refreshed, createdAt: '', completedAt: '', analysisStartedAt: '' },
    })
    expect(Object.values(state.selection).map((g) => g.testNames)).toEqual([['shared']])

    // Switching to another job_id resets selection even if test names overlap.
    const otherJob = makeResult({ job_id: 'job-2', failures: [makeFailure('shared')] })
    state = reportReducer(state, {
      type: 'SET_RESULT',
      payload: { result: otherJob, createdAt: '', completedAt: '', analysisStartedAt: '' },
    })
    expect(state.selection).toEqual({})
  })
})

describe('reportReducer scoped overrides', () => {
  it('is a no-op when result is null', () => {
    const a = reportReducer(initialState, {
      type: 'OVERRIDE_CLASSIFICATION',
      payload: { testName: 'shared', classification: 'CODE ISSUE' },
    })
    const b = reportReducer(initialState, {
      type: 'OVERRIDE_PATTERN',
      payload: { testName: 'shared', pattern: 'FLAKY' },
    })
    expect(a).toBe(initialState)
    expect(b).toBe(initialState)
  })

  it.each([
    {
      name: 'CODE ISSUE clears product_bug_report and keeps code_fix',
      classification: 'CODE ISSUE',
      expectCodeFix: true,
      expectBugReport: false,
    },
    {
      name: 'PRODUCT BUG clears code_fix and keeps product_bug_report',
      classification: 'PRODUCT BUG',
      expectCodeFix: false,
      expectBugReport: true,
    },
    {
      name: 'INFRASTRUCTURE clears both code_fix and product_bug_report',
      classification: 'INFRASTRUCTURE',
      expectCodeFix: false,
      expectBugReport: false,
    },
  ])('$name', ({ classification, expectCodeFix, expectBugReport }) => {
    const base = withResult()
    const next = reportReducer(base, {
      type: 'OVERRIDE_CLASSIFICATION',
      payload: { testName: 'shared', classification },
    })
    const patched = next.result!.failures.find((f) => f.test_name === 'shared')!
    expect(patched.analysis.classification).toBe(classification)
    expect(patched.analysis.code_fix !== undefined).toBe(expectCodeFix)
    expect(patched.analysis.product_bug_report !== undefined).toBe(expectBugReport)
    // Parent override must never mutate or clone child jobs.
    expect(next.result!.child_job_analyses).toBe(base.result!.child_job_analyses)
    expect(next.classifications['shared']).toBe(classification)
  })

  it.each([
    {
      name: 'exact child build override mutates only matching child build',
      payload: { testName: 'shared', classification: 'CODE ISSUE', childJobName: 'child-a', childBuildNumber: 5 },
      expectedRoot: 'PRODUCT BUG',
      expectedChild5: 'CODE ISSUE',
      expectedChild7: 'PRODUCT BUG',
      expectedGrandchild: 'PRODUCT BUG',
      expectedClassKeys: { 'child-a#5::shared': 'CODE ISSUE' },
    },
    {
      name: 'wildcard child build 0 mutates all builds of that child job only',
      payload: { testName: 'shared', classification: 'INFRASTRUCTURE', childJobName: 'child-a', childBuildNumber: 0 },
      expectedRoot: 'PRODUCT BUG',
      expectedChild5: 'INFRASTRUCTURE',
      expectedChild7: 'INFRASTRUCTURE',
      expectedGrandchild: 'PRODUCT BUG',
      expectedClassKeys: {
        'child-a#5::shared': 'INFRASTRUCTURE',
        'child-a#7::shared': 'INFRASTRUCTURE',
        'child-a#0::shared': 'INFRASTRUCTURE',
      },
    },
    {
      name: 'nested grandchild override isolates grandchild without touching parent or outer child',
      payload: { testName: 'shared', classification: 'CODE ISSUE', childJobName: 'grandchild', childBuildNumber: 9 },
      expectedRoot: 'PRODUCT BUG',
      expectedChild5: 'PRODUCT BUG',
      expectedChild7: 'PRODUCT BUG',
      expectedGrandchild: 'CODE ISSUE',
      expectedClassKeys: { 'grandchild#9::shared': 'CODE ISSUE' },
    },
  ])('$name', ({ payload, expectedRoot, expectedChild5, expectedChild7, expectedGrandchild, expectedClassKeys }) => {
    const base = withResult()
    const next = reportReducer(base, { type: 'OVERRIDE_CLASSIFICATION', payload })
    const res = next.result!
    expect(res.failures[0].analysis.classification).toBe(expectedRoot)
    expect(res.child_job_analyses[0].failures[0].analysis.classification).toBe(expectedChild5)
    expect(res.child_job_analyses[1].failures[0].analysis.classification).toBe(expectedChild7)
    expect(res.child_job_analyses[0].failed_children[0].failures[0].analysis.classification).toBe(expectedGrandchild)
    expect(next.classifications).toEqual(expectedClassKeys)
  })

  it('OVERRIDE_PATTERN isolates parent vs exact child build scopes', () => {
    const base = withResult()
    const afterChild = reportReducer(base, {
      type: 'OVERRIDE_PATTERN',
      payload: { testName: 'shared', pattern: 'FLAKY', childJobName: 'child-a', childBuildNumber: 7 },
    })
    expect(afterChild.result!.failures[0].analysis.pattern).toBe('UNKNOWN')
    expect(afterChild.result!.child_job_analyses[0].failures[0].analysis.pattern).toBe('UNKNOWN')
    expect(afterChild.result!.child_job_analyses[1].failures[0].analysis.pattern).toBe('FLAKY')

    const afterRoot = reportReducer(afterChild, {
      type: 'OVERRIDE_PATTERN',
      payload: { testName: 'shared', pattern: 'REGRESSION' },
    })
    expect(afterRoot.result!.failures[0].analysis.pattern).toBe('REGRESSION')
    expect(afterRoot.result!.child_job_analyses).toBe(afterChild.result!.child_job_analyses)
  })
})

describe('reportReducer multi-step command sequence', () => {
  it('maintains localMutationRev monotonicity and cross-action consistency', () => {
    const actions: ReportAction[] = [
      {
        type: 'SET_RESULT',
        payload: { result: makeResult(), createdAt: 't0', completedAt: 't1', analysisStartedAt: 't0', reanalyzedToJobIds: ['r1', 'r2'] },
      },
      { type: 'TOGGLE_GROUP_SELECTION', payload: { id: 'group-uuid-shared', testNames: ['shared'] } },
      { type: 'SET_REVIEW', payload: { key: 'shared', state: { reviewed: true, username: 'alice', updated_at: 't2' } } },
      {
        type: 'ADD_COMMENT',
        payload: { id: 10, job_id: 'job-1', test_name: 'shared', child_job_name: '', child_build_number: 0, comment: 'looks flaky', username: 'alice', created_at: 't3' },
      },
      { type: 'OVERRIDE_CLASSIFICATION', payload: { testName: 'shared', classification: 'CODE ISSUE' } },
      { type: 'SET_CLASSIFICATIONS', payload: { shared: 'PRODUCT BUG', 'root-b': 'INFRASTRUCTURE' } },
      { type: 'REMOVE_COMMENT', payload: 10 },
      { type: 'CLEAR_SELECTION' },
    ]

    let state = initialState
    let prevRev = 0
    for (const action of actions) {
      state = reportReducer(state, action)
      expect(state.localMutationRev).toBeGreaterThanOrEqual(prevRev)
      prevRev = state.localMutationRev
    }

    expect(state.localMutationRev).toBe(3)
    expect(state.loading).toBe(false)
    expect(state.reanalyzedToJobId).toBe('r2')
    expect(state.comments).toEqual([])
    expect(state.selection).toEqual({})
    expect(state.reviews['shared']?.reviewed).toBe(true)
    // Local optimistic override beats server payload on SET_CLASSIFICATIONS, while server fills missing keys.
    expect(state.classifications).toEqual({ shared: 'CODE ISSUE', 'root-b': 'INFRASTRUCTURE' })
  })
})

describe('collectReportProviderIds', () => {
  it('returns empty list for null/undefined result with no extra failures', () => {
    expect(collectReportProviderIds(null)).toEqual([])
    expect(collectReportProviderIds(undefined)).toEqual([])
  })

  it('collects and deduplicates providers across top-level, peer debates, history, nested children, and extras', () => {
    const result = makeResult({
      ai_provider: 'claude',
      request_params: {
        ai_provider: 'gemini',
        ai_model: 'pro',
        peer_ai_configs: [{ ai_provider: 'openai', ai_model: 'gpt-4' }],
      },
      failures: [
        makeFailure('f1', 's1', {
          reanalyzed_with: { ai_provider: 're-prov', ai_model: 'm1' },
          previous_analysis: {
            classification: 'CODE ISSUE',
            pattern: '',
            affected_tests: [],
            details: '',
            artifacts_evidence: '',
            _superseded_by: { ai_provider: 'prev-single', ai_model: 'm', timestamp: 't' },
          } as FailureAnalysis['previous_analysis'],
          previous_analyses: [
            {
              classification: 'CODE ISSUE',
              pattern: '',
              affected_tests: [],
              details: '',
              artifacts_evidence: '',
              _superseded_by: { ai_provider: 'prev-list', ai_model: 'm', timestamp: 't' },
            },
          ],
          peer_debate: {
            consensus_reached: true,
            rounds_used: 1,
            max_rounds: 2,
            ai_configs: [{ ai_provider: 'debate-cfg', ai_model: 'm' }],
            rounds: [
              {
                round: 1,
                ai_provider: 'debate-round',
                ai_model: 'm',
                role: 'peer',
                classification: 'CODE ISSUE',
                pattern: '',
                details: '',
                agrees_with_orchestrator: true,
              },
            ],
          },
        }),
      ],
      child_job_analyses: [
        makeChild('c', 1, [
          makeFailure('cf', 'cs', { reanalyzed_with: { ai_provider: 'child-prov', ai_model: 'm' } }),
        ]),
      ],
    })
    const extra = [makeFailure('ef', 'es', { reanalyzed_with: { ai_provider: 'extra-prov', ai_model: 'm' } })]

    const ids = collectReportProviderIds(result, extra)
    expect(ids).toEqual(
      expect.arrayContaining([
        'claude',
        'gemini',
        'openai',
        're-prov',
        'prev-single',
        'prev-list',
        'debate-cfg',
        'debate-round',
        'child-prov',
        'extra-prov',
      ]),
    )
    expect(new Set(ids).size).toBe(ids.length)
  })
})
