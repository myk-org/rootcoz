import { describe, expect, it } from 'vitest'
import {
  reconcileSelection,
  scopeKey,
  selectedScopes,
  trackedInUrlError,
  widenToSignatureGroups,
  type SelectedGroup,
} from '../failureUpdates'
import { detectTrackerType } from '../trackerType'
import { scopedGroups } from '@/lib/grouping'
import { reviewKey } from '@/lib/reviewKey'
import type { AnalysisResult, ChildJobAnalysis, FailureAnalysis } from '@/types'

function makeFailure(
  testName: string,
  signature: string,
  id = `id-${testName}`,
): FailureAnalysis {
  return {
    id,
    test_name: testName,
    error: 'boom',
    error_signature: signature,
    analysis: {
      classification: 'CODE ISSUE',
      pattern: '',
      affected_tests: [],
      details: '',
      artifacts_evidence: '',
    },
  }
}

function makeChild(
  jobName: string,
  buildNumber: number,
  failures: FailureAnalysis[],
): ChildJobAnalysis {
  return {
    id: `${jobName}-${buildNumber}`,
    job_name: jobName,
    build_number: buildNumber,
    jenkins_url: null,
    summary: null,
    note: null,
    failures,
    failed_children: [],
  }
}

function makeResult(
  failures: FailureAnalysis[],
  childJobAnalyses: ChildJobAnalysis[] = [],
): AnalysisResult {
  return {
    job_id: 'job-1',
    job_name: 'main-job',
    build_number: 1,
    jenkins_url: null,
    status: 'completed',
    summary: '',
    ai_provider: 'claude',
    ai_model: 'sonnet',
    failures,
    child_job_analyses: childJobAnalyses,
  }
}

function toSelection(groups: SelectedGroup[]): Record<string, SelectedGroup> {
  return Object.fromEntries(groups.map((g) => [scopeKey(g, g.id), g]))
}

describe('reconcileSelection union-find closure & idempotence', () => {
  it.each([
    {
      name: 'empty selection stays empty',
      live: makeResult([makeFailure('a', 's1')]),
      selection: [] as SelectedGroup[],
      expectedEntries: [] as Array<{ key: string; id: string; testNames: string[]; narrowed: boolean }>,
    },
    {
      name: 'all-removed tests collapse selection to empty',
      live: makeResult([makeFailure('other', 's2')]),
      selection: [{ id: 'group-id-a', testNames: ['a'] }],
      expectedEntries: [],
    },
    {
      name: 'transitive 3-group bridge folds into one closed component',
      live: makeResult([
        makeFailure('t1', 's1'),
        makeFailure('t2', 's2'),
        makeFailure('t3', 's3'),
      ]),
      selection: [
        { id: 'group-id-t1', testNames: ['t1', 't2'] },
        { id: 'group-id-t2', testNames: ['t2', 't3'] },
        { id: 'group-id-t3', testNames: ['t3'] },
      ],
      expectedEntries: [
        { key: '#0:group-id-t1', id: 'group-id-t1', testNames: ['t1', 't2', 't3'], narrowed: false },
      ],
    },
    {
      name: 'preserves first contributor live id even when split puts another live group first',
      live: makeResult([
        makeFailure('t1', 's-new'),
        makeFailure('t2', 's-orig'),
      ]),
      selection: [
        { id: 'group-id-t2', testNames: ['t1', 't2'] },
      ],
      expectedEntries: [
        { key: '#0:group-id-t2', id: 'group-id-t2', testNames: ['t1', 't2'], narrowed: false },
      ],
    },
    {
      name: 'deduplicates repeated test names on a single narrowed contributor',
      live: makeResult([makeFailure('t1', 's1'), makeFailure('t2', 's1')]),
      selection: [{ id: 'group-id-t1', testNames: ['t1', 't1'], narrowed: true }],
      expectedEntries: [
        { key: '#0:group-id-t1', id: 'group-id-t1', testNames: ['t1'], narrowed: true },
      ],
    },
    {
      name: 'isolates identical legacy group IDs across parent and two child builds',
      live: makeResult(
        [makeFailure('t-root', 'shared-sig', '')],
        [
          makeChild('child', 5, [makeFailure('t-c5', 'shared-sig', '')]),
          makeChild('child', 7, [makeFailure('t-c7', 'shared-sig', '')]),
        ],
      ),
      selection: [
        { id: 'group-shared-sig', testNames: ['t-root'] },
        { id: 'group-shared-sig', testNames: ['t-c5'], childJobName: 'child', childBuildNumber: 5 },
        { id: 'group-shared-sig', testNames: ['t-c7'], childJobName: 'child', childBuildNumber: 7 },
      ],
      expectedEntries: [
        { key: '#0:group-shared-sig', id: 'group-shared-sig', testNames: ['t-root'], narrowed: false },
        { key: 'child#5:group-shared-sig', id: 'group-shared-sig', testNames: ['t-c5'], narrowed: false },
        { key: 'child#7:group-shared-sig', id: 'group-shared-sig', testNames: ['t-c7'], narrowed: false },
      ],
    },
  ])('$name', ({ live, selection, expectedEntries }) => {
    const once = reconcileSelection(live, toSelection(selection))
    const twice = reconcileSelection(live, once)

    // Idempotence: reconcile(reconcile(s)) === reconcile(s).
    expect(twice).toEqual(once)

    // Closure: no live group is claimed by more than one emitted entry in any scope.
    const groups = Object.values(once)
    const claims = groups.flatMap((g) =>
      scopedGroups(live, g.childJobName, g.childBuildNumber)
        .filter((x) => x.tests.some((t) => g.testNames.includes(t.test_name)))
        .map((x) => scopeKey(g, x.id)),
    )
    expect(new Set(claims).size).toBe(claims.length)

    // Distinctness: selectedScopes has zero duplicate (scope, testName) triples.
    const scopes = selectedScopes(groups)
    const scopeKeys = scopes.map((s) => reviewKey(s.testName, s.childJobName, s.childBuildNumber))
    expect(new Set(scopeKeys).size).toBe(scopeKeys.length)

    expect(
      Object.entries(once).map(([key, g]) => ({
        key,
        id: g.id,
        testNames: g.testNames,
        narrowed: !!g.narrowed,
      })),
    ).toEqual(expectedEntries)
  })
})

describe('widenToSignatureGroups', () => {
  it('returns input unchanged when result is null', () => {
    const input: SelectedGroup[] = [{ id: 'g1', testNames: ['t1'] }]
    expect(widenToSignatureGroups(null, input)).toBe(input)
  })

  it.each([
    {
      name: 'widens narrowed selection to full signature group and collapses duplicate entries',
      result: makeResult([makeFailure('t1', 'sig-a'), makeFailure('t2', 'sig-a')]),
      groups: [
        { id: 'g1', testNames: ['t1'], narrowed: true },
        { id: 'g2', testNames: ['t2'] },
      ] as SelectedGroup[],
      expectedTestLists: [['t1', 't2']],
    },
    {
      name: 'does not collide distinct groups whose test names contain commas',
      result: makeResult([
        makeFailure('test[a,b]', 'sig-1'),
        makeFailure('test[a', 'sig-2'),
        makeFailure('b]', 'sig-2'),
      ]),
      groups: [
        { id: 'g1', testNames: ['test[a,b]'] },
        { id: 'g2', testNames: ['test[a'] },
      ] as SelectedGroup[],
      expectedTestLists: [['test[a,b]'], ['test[a', 'b]']],
    },
    {
      name: 'isolates widening across parent and child scopes',
      result: makeResult(
        [makeFailure('shared', 'sig-1'), makeFailure('root-sib', 'sig-1')],
        [makeChild('child', 5, [makeFailure('shared', 'sig-1'), makeFailure('child-sib', 'sig-1')])],
      ),
      groups: [
        { id: 'g1', testNames: ['shared'] },
        { id: 'g2', testNames: ['shared'], childJobName: 'child', childBuildNumber: 5 },
      ] as SelectedGroup[],
      expectedTestLists: [['shared', 'root-sib'], ['shared', 'child-sib']],
    },
    {
      name: 'keeps unmatched fallback group once without duplicating',
      result: makeResult([makeFailure('other', 'sig-1')]),
      groups: [
        { id: 'g1', testNames: ['gone'] },
        { id: 'g2', testNames: ['gone'] },
      ] as SelectedGroup[],
      expectedTestLists: [['gone']],
    },
  ])('$name', ({ result, groups, expectedTestLists }) => {
    const once = widenToSignatureGroups(result, groups)
    const twice = widenToSignatureGroups(result, once)

    expect(once.map((g) => g.testNames)).toEqual(expectedTestLists)
    expect(twice).toEqual(once)
  })
})

describe('trackedInUrlError', () => {
  it.each([
    { name: 'empty string is allowed (caller handles blank)', url: '', valid: true },
    { name: 'whitespace-only string is treated as blank', url: '   \t ', valid: true },
    { name: 'standard https GitHub issue URL', url: 'https://github.com/org/repo/issues/123', valid: true },
    { name: 'standard http internal Jira URL with port', url: 'http://jira.internal:8080/browse/PROJ-1', valid: true },
    { name: 'uppercase scheme with surrounding spaces', url: '  HTTPS://JIRA.EXAMPLE.COM/browse/PROJ-1  ', valid: true },
    { name: 'IPv6 host URL', url: 'https://[::1]:8443/issues/42', valid: true },
    { name: 'rejects javascript: scheme', url: 'javascript:alert(1)', valid: false },
    { name: 'rejects data: scheme', url: 'data:text/html,<script>alert(1)</script>', valid: false },
    { name: 'rejects ftp: scheme', url: 'ftp://example.com/file', valid: false },
    { name: 'rejects file: scheme', url: 'file:///etc/passwd', valid: false },
    { name: 'rejects http: without double slash', url: 'http:example.com/issues/1', valid: false },
    { name: 'rejects https with backslashes instead of //', url: 'https:\\\\example.com/issues/1', valid: false },
    { name: 'rejects empty host https://', url: 'https://', valid: false },
    { name: 'rejects triple-slash empty authority', url: 'https:///path/to/issue', valid: false },
    { name: 'rejects query-only empty authority', url: 'https://?foo=bar', valid: false },
    { name: 'rejects fragment-only empty authority', url: 'https://#frag', valid: false },
    { name: 'rejects embedded space', url: 'https://example.com/issues/1 2', valid: false },
    { name: 'rejects embedded newline', url: 'https://example.com/issues/1\n2', valid: false },
    { name: 'rejects embedded tab', url: 'https://example.com/issues/1\t2', valid: false },
    { name: 'rejects embedded NUL byte', url: 'https://example.com/issues/\u00001', valid: false },
    { name: 'rejects BiDi override format character', url: 'https://example.com/issues/\u202e123', valid: false },
    { name: 'rejects private-use code point (Co)', url: 'https://example.com/issues/\ue0001', valid: false },
    { name: 'rejects unassigned code point (Cn)', url: 'https://example.com/issues/\u03781', valid: false },
    { name: 'rejects lone surrogate code unit (Cs)', url: 'https://example.com/issues/\ud8001', valid: false },
    { name: 'rejects protocol-relative URL', url: '//github.com/org/repo/issues/1', valid: false },
    { name: 'rejects out-of-range port', url: 'https://example.com:99999/issues/1', valid: false },
    { name: 'rejects bare non-URL text', url: 'PROJ-123', valid: false },
  ])('$name', ({ url, valid }) => {
    const err = trackedInUrlError(url)
    if (valid) expect(err).toBeNull()
    else expect(err).toEqual(expect.any(String))
  })
})

describe('detectTrackerType', () => {
  it.each([
    ['GitHub issue URL', 'https://github.com/org/repo/issues/42', undefined, 'github'],
    ['GitLab.com issue URL', 'https://gitlab.com/group/project/-/issues/7', undefined, 'gitlab'],
    ['GitLab.com URL without /-/issues/', 'https://gitlab.com/group/project/issues/7', undefined, 'gitlab'],
    ['self-hosted GitLab /-/issues/ URL', 'https://git.corp.internal/team/sub/project/-/issues/99', undefined, 'gitlab'],
    ['uppercase self-hosted GitLab /-/issues/ URL', 'HTTPS://GIT.EXAMPLE.COM/GROUP/PROJ/-/ISSUES/12', undefined, 'gitlab'],
    ['self-hosted GitLab /-/work_items/ URL without gitlabUrl', 'https://code.example.com/group/proj/-/work_items/42', undefined, 'gitlab'],
    ['uppercase self-hosted GitLab /-/work_items/ URL', 'HTTPS://CODE.EXAMPLE.COM/GROUP/PROJ/-/WORK_ITEMS/42', undefined, 'gitlab'],
    ['non-URL string with /-/work_items/', 'code.example.com/group/proj/-/work_items/42', undefined, 'gitlab'],
    ['URL with /-/work_items/ in query string does not trigger gitlab', 'https://code.example.com/ticket?next=/-/work_items/42', undefined, ''],
    ['self-hosted GitLab host containing gitlab with jira in path', 'https://gitlab.corp.internal/jira-team/proj', undefined, 'gitlab'],
    ['self-hosted GitLab URL containing jira in path when gitlabUrl matches', 'https://git.example.com/jira-team/proj', 'https://git.example.com', 'gitlab'],
    ['self-hosted GitLab URL with subpath and jira in path when gitlabUrl matches', 'https://git.example.com/gitlab/jira-team/proj/-/merge_requests/3', 'https://git.example.com/gitlab', 'gitlab'],
    ['Jira browse URL when gitlabUrl is configured to another host', 'https://jira.example.com/browse/PROJ-123', 'https://git.example.com', 'jira'],
    ['Jira browse URL', 'https://jira.example.com/browse/PROJ-123', undefined, 'jira'],
    ['Atlassian Cloud URL', 'https://org.atlassian.net/browse/PROJ-123', undefined, 'jira'],
    ['Atlassian Cloud host with gitlab subdomain', 'https://gitlab.atlassian.net/browse/PROJ-1', undefined, 'jira'],
    ['Atlassian.com host with gitlab subdomain', 'https://gitlab.atlassian.com/browse/PROJ-1', undefined, 'jira'],
    ['Jira host containing gitlab', 'https://jira-gitlab.example.com/browse/PROJ-1', undefined, 'jira'],
    ['GitLab host with explicit /-/issues/ path', 'https://gitlab.example.com/group/proj/-/issues/42', undefined, 'gitlab'],
    ['GitLab host without /-/issues/ path', 'https://gitlab.example.com/group/proj', undefined, 'gitlab'],
    ['GitLab URL containing github.com in path', 'https://gitlab.example.com/github.com-mirror/proj/-/issues/5', undefined, 'gitlab'],
    ['Jira URL with /-/issues/ in query string', 'https://jira.example.com/browse/PROJ-123?ref=https://git.corp.internal/org/repo/-/issues/123', 'https://git.corp.internal', 'jira'],
    ['Jira URL with /-/issues/ in fragment', 'https://jira.example.com/browse/PROJ-123#/-/issues/123', undefined, 'jira'],
    ['Atlassian Cloud URL with configured gitlabUrl in query string', 'https://org.atlassian.net/browse/PROJ-9?next=https://git.corp.internal/org/repo', 'https://git.corp.internal', 'jira'],
    ['Atlassian Cloud URL with configured gitlabUrl in fragment', 'https://org.atlassian.net/browse/PROJ-9#https://git.corp.internal/org/repo/-/issues/123', 'https://git.corp.internal', 'jira'],
    ['self-hosted GitLab URL with query and fragment matching gitlabUrl', 'https://git.example.com/org/proj?tab=issues#top', 'https://git.example.com', 'gitlab'],
    ['Enterprise GitHub subdomain', 'https://sub.github.com/org/repo/issues/1', undefined, 'github'],
    ['Non-URL fallback with github.com', 'github.com/org/repo/issues/1', undefined, 'github'],
    ['unknown tracker URL', 'https://tracker.example.com/tickets/1', undefined, ''],
  ])('%s -> %j', (_label, url, gitlabUrl, expected) => {
    expect(detectTrackerType(url, gitlabUrl)).toBe(expected)
  })
})
