import { reviewKey } from '@/lib/reviewKey'
import type { AnalysisDetail, ChildJobAnalysis, FailureAnalysis, ReviewState } from '@/types'

/** Walk the child-job tree once, calling `visitor` at each node.
 *  Centralises the recursion so every consumer stays in sync. */
export function walkChildTree(
  failures: { test_name: string }[],
  children: ChildJobAnalysis[],
  visitor: (failures: { test_name: string }[], parentJobName?: string, parentBuildNumber?: number) => void,
  parentJobName?: string,
  parentBuildNumber?: number,
): void {
  visitor(failures ?? [], parentJobName, parentBuildNumber)
  for (const child of children ?? []) {
    walkChildTree(child.failures ?? [], child.failed_children ?? [], visitor, child.job_name, child.build_number)
  }
}

/** Recursively collect all review keys from failures + nested children. */
export function collectAllTestKeys(
  failures: { test_name: string }[],
  children: ChildJobAnalysis[],
  parentJobName?: string,
  parentBuildNumber?: number,
): string[] {
  const keys: string[] = []
  walkChildTree(failures, children, (nodeFailures, jobName, buildNumber) => {
    for (const f of nodeFailures) {
      keys.push(reviewKey(f.test_name, jobName, buildNumber))
    }
  }, parentJobName, parentBuildNumber)
  return keys
}

/** Recursively count all failures including nested children. */
export function countAllFailures(failures: { test_name: string }[], children: ChildJobAnalysis[]): number {
  let count = 0
  walkChildTree(failures, children, (nodeFailures) => {
    count += nodeFailures.length
  })
  return count
}

/** One traversal behind both incomplete-failure counts: walk the child tree and
 *  count the failures `include` selects that have no effective classification.
 *  A live reviewer override wins over the stored classification, so classifying
 *  a failure clears it from either total without a refetch. A `submitted` job
 *  never counts: its analysis has not run, so its empty classifications are not
 *  a failed analysis (storage.incomplete_failures). */
function countIncompleteFailures(
  failures: { test_name: string; analysis?: AnalysisDetail }[],
  children: ChildJobAnalysis[],
  classifications: Record<string, string>,
  analysisState: string | undefined,
  include: (f: FailureAnalysis) => boolean,
): number {
  if (analysisState === 'submitted') return 0
  let count = 0
  walkChildTree(failures, children, (nodeFailures, jobName, buildNumber) => {
    for (const f of nodeFailures) {
      if (!include(f as FailureAnalysis)) continue
      const exact = classifications[reviewKey(f.test_name, jobName, buildNumber)]?.trim()
      const wildcard = !exact && jobName && buildNumber
        ? classifications[reviewKey(f.test_name, jobName, 0)]?.trim()
        : ''
      const stored = (f as FailureAnalysis).analysis?.classification?.trim() ?? ''
      // The server strips before deciding and falls back to wildcard build 0 (storage.effective_override).
      if (!(exact || wildcard || stored)) count += 1
    }
  })
  return count
}

/** Failures with no effective classification, mirroring the server's
 *  `incomplete_count`. */
export function countUnclassifiedFailures(
  failures: { test_name: string; analysis?: AnalysisDetail }[],
  children: ChildJobAnalysis[],
  classifications: Record<string, string>,
  analysisState?: string,
): number {
  return countIncompleteFailures(failures, children, classifications, analysisState, () => true)
}

/** The placeholder a group carries when the provider call itself failed. */
export const PROVIDER_FAILURE_DETAILS = 'Analysis failed; check server logs for details'

/** The prefix of a refusal sentence (server `SESSION_REFUSAL_MARKER`). A group
 *  whose session was refused carries that sentence instead of the placeholder:
 *  the provider call failed, the model never answered. */
export const SESSION_REFUSAL_PREFIX = 'AI session refused'

/** Recursively count failures whose missing analysis is still attributed to a
 *  failed AI call. Mirrors `countUnclassifiedFailures`: a reviewer override
 *  classifies a provider placeholder, so it must drop out of this total too —
 *  otherwise the banner blames the provider for failures that are no longer
 *  incomplete. The placeholder is shared with a group whose answer carried no
 *  usable classification (engine/core._failed_group_analyses), which explains
 *  itself in `analysis_error`; only a row without a reason is a provider
 *  outage, so the banner stops blaming credentials for a narration-only reply.
 *  `analysis_error` is written from the error type alone
 *  (engine/core.incomplete_reason), so its absence means "not the model" — a
 *  crashed re-analysis keeps its message in `reanalysis_error` instead. */
export function countProviderFailures(
  failures: { test_name: string; analysis?: AnalysisDetail }[],
  children: ChildJobAnalysis[],
  classifications: Record<string, string>,
  analysisState?: string,
): number {
  return countIncompleteFailures(
    failures,
    children,
    classifications,
    analysisState,
    (f) =>
      (f.analysis?.details === PROVIDER_FAILURE_DETAILS ||
        f.analysis?.details?.startsWith(SESSION_REFUSAL_PREFIX)) &&
      !f.analysis_error,
  )
}

/** Check whether a reviewKey string is marked reviewed, honoring the wildcard
 *  build-0 fallback (`child#0::test`) for child-scoped keys so key-based counts
 *  stay consistent with `countUnreviewedFailures` and `resolve_failure_review`. */
function isReviewKeyReviewed(
  key: string,
  reviews: Record<string, ReviewState>,
): boolean {
  if (reviews[key]?.reviewed) return true
  const sep = key.indexOf('::')
  if (sep <= 0) return false
  const hash = key.lastIndexOf('#', sep - 1)
  if (hash <= 0) return false
  const build = key.slice(hash + 1, sep)
  if (!/^[1-9]\d*$/.test(build)) return false
  return !!reviews[`${key.slice(0, hash)}#0${key.slice(sep)}`]?.reviewed
}

/** How many of the given review keys are marked reviewed. */
export function reviewedKeyCount(
  keys: string[],
  reviews: Record<string, ReviewState>,
): number {
  return keys.filter((k) => isReviewKeyReviewed(k, reviews)).length
}

/** How many of the given review keys are NOT yet reviewed. */
export function unreviewedKeyCount(
  keys: string[],
  reviews: Record<string, ReviewState>,
): number {
  return keys.length - reviewedKeyCount(keys, reviews)
}

/** Resolve whether a single failure is reviewed, mirroring the server's
 *  `resolve_failure_review` precedence: for a child-scoped test the exact-build
 *  key wins, with the wildcard (build 0) key as fallback — a review stored
 *  without a build number covers any build of that child job. A child-scoped
 *  test never matches a bare top-level review and vice versa. */
function isFailureReviewed(
  testName: string,
  childJobName: string | undefined,
  childBuildNumber: number | undefined,
  reviews: Record<string, ReviewState>,
): boolean {
  if (!childJobName) return !!reviews[testName]?.reviewed
  if (reviews[reviewKey(testName, childJobName, childBuildNumber)]?.reviewed) return true
  // Build 0 IS the wildcard key — the lookup above already covered it.
  if (childBuildNumber === 0) return false
  return !!reviews[reviewKey(testName, childJobName, 0)]?.reviewed
}

/** Job-wide unreviewed failure count (parent + nested children), resolving
 *  each child failure through the same exact-then-wildcard precedence the
 *  server's push gate uses (`resolve_failure_review`). */
/** Find a child node by (job name, build number), searching nested children. */
export function findChildNode(
  children: ChildJobAnalysis[],
  jobName: string,
  buildNumber?: number,
): ChildJobAnalysis | undefined {
  for (const child of children ?? []) {
    if (child.job_name === jobName && child.build_number === buildNumber) return child
    const found = findChildNode(child.failed_children ?? [], jobName, buildNumber)
    if (found) return found
  }
  return undefined
}

/** Job-wide unreviewed failure count (parent + nested children), resolving
 *  each child failure through the same exact-then-wildcard precedence the
 *  server's push gate uses (`resolve_failure_review`).
 *
 *  With a `scope`, only that subtree is counted — the server gates a push
 *  against exactly what it exports, so a fully reviewed child must not show
 *  "unreviewed failures" because a sibling or the parent is not reviewed
 *  yet. */
export function countUnreviewedFailures(
  failures: { test_name: string }[],
  children: ChildJobAnalysis[],
  reviews: Record<string, ReviewState>,
  scope?: { childJobName?: string; childBuildNumber?: number },
): number {
  const node = scope?.childJobName
    ? findChildNode(children, scope.childJobName, scope.childBuildNumber)
    : undefined
  if (scope?.childJobName && !node) return 0
  let unreviewed = 0
  walkChildTree(
    node ? node.failures ?? [] : failures,
    node ? node.failed_children ?? [] : children,
    (nodeFailures, jobName, buildNumber) => {
      for (const f of nodeFailures) {
        if (!isFailureReviewed(f.test_name, jobName, buildNumber, reviews)) unreviewed += 1
      }
    },
    node?.job_name,
    node?.build_number,
  )
  return unreviewed
}
