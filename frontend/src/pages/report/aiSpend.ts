import type { AnalysisResult, TokenUsageEntry, TokenUsageSummary } from '@/types'
import { walkChildTree } from '@/lib/failureKeys'
import {
  hasPartialOrUnpricedCall,
  isFloorUsage,
  isValidCost,
  nonNegativeFinite,
  resolveUsageCost,
  sumValidCosts,
  type UsageCost,
} from '@/lib/usageCost'
import { groupingKey } from '@/lib/grouping'
import { groupPeerRounds } from '@/lib/peerDebate'

/**
 * Job-level AI spend attribution for the Report page.
 *
 * Everything here is derived from stored data with explicit denominators:
 * a `null` cost means *unavailable*, never zero. Cache tokens are reported
 * apart from input/output and are never added to the billed `totalTokens`.
 */

export interface StageUsage {
  callType: string
  calls: number
  inputTokens: number
  outputTokens: number
  cacheReadTokens: number
  cacheWriteTokens: number
  /** Input + output only — cache tokens are not billed the same way. */
  totalTokens: number
  /** Null when any call in the stage has no recorded cost. */
  costUsd: number | null
  /** Calls with a recorded `success: false` outcome. */
  failedCalls: number
  /** False when any call predates outcome tracking, so `failedCalls` is a lower bound. */
  outcomeKnown: boolean
  /** Cost of failed calls; unpriced failed calls count as $0, null on overflow. */
  failedCostUsd: number | null
  /** True when a call's recorded cost covers only some turns (a lower bound). */
  partial: boolean
  /** Partialness of the FAILED calls alone, which is what `failedCostUsd` sums.
   *  Distinct from `partial`: a stage whose unpriced calls all succeeded has a
   *  complete failed-spend figure and must not be disclosed as a floor. */
  failedPartial: boolean
}

/** Breakdown of the job summary by recorded `call_type`. */
export function stageBreakdown(usage: TokenUsageSummary | null | undefined): StageUsage[] {
  const byType = new Map<string, TokenUsageEntry[]>()
  for (const call of usage?.calls ?? []) {
    const key = call.call_type || 'unknown'
    const bucket = byType.get(key)
    if (bucket) bucket.push(call)
    else byType.set(key, [call])
  }
  return [...byType.entries()].map(([callType, calls]) => {
    const failed = calls.filter(call => call.success === false)
    const costUsd = sumValidCosts(calls)
    const failedCostUsd = failed.length > 0 ? sumValidCosts(failed) : 0
    return {
      callType,
      calls: calls.length,
      inputTokens: calls.reduce((sum, c) => sum + nonNegativeFinite(c.input_tokens), 0),
      outputTokens: calls.reduce((sum, c) => sum + nonNegativeFinite(c.output_tokens), 0),
      cacheReadTokens: calls.reduce((sum, c) => sum + nonNegativeFinite(c.cache_read_tokens), 0),
      cacheWriteTokens: calls.reduce((sum, c) => sum + nonNegativeFinite(c.cache_write_tokens), 0),
      totalTokens: calls.reduce((sum, c) => sum + nonNegativeFinite(c.total_tokens), 0),
      costUsd,
      failedCalls: failed.length,
      outcomeKnown: calls.every(call => call.success != null),
      failedCostUsd,
      // A stage total is a floor when any call's price is unknown, not just
      // when pi-sidecar flagged a prompt as partially priced.
      partial: costUsd != null && hasPartialOrUnpricedCall(calls),
      failedPartial: failedCostUsd != null && hasPartialOrUnpricedCall(failed),
    }
  })
}

export interface PrimaryGroup {
  /** `childLabel::signature` — child scope plus signature, so name collisions stay distinct. */
  key: string
  childLabel: string
  signature: string
  testName: string
  /** Failures sharing this signature within this child scope. */
  failureCount: number
  /** Null when usage was withheld (ambiguous legacy rows) or never recorded. */
  usage: TokenUsageSummary | null
}

export interface PeerCallRow {
  round: number
  role: 'orchestrator' | 'peer'
  /** `provider/model`, or just the model when the provider is blank. */
  agent: string
  /** Stable per-round agent identity so same-model peers stay distinct. */
  agentLabel: string
  usage: TokenUsageEntry | null
}

export interface PeerGroup {
  key: string
  childLabel: string
  testName: string
  /** Other failures sharing this debate via the same signature. */
  siblingCount: number
  rounds: PeerCallRow[]
  /** Attributable round cost; unpriced rounds count as $0, null on overflow (see `partial`). */
  costUsd: number | null
  /** True when rounds were unattributable or unpriced, so `costUsd` is a floor. */
  partial: boolean
  /** Rounds that carried usage — the honest denominator for a per-debate average. */
  attributedRounds: number
}

interface TreeNode {
  failures: AnalysisResult['failures']
  child_job_analyses: AnalysisResult['child_job_analyses']
}

/** Label identifying a child-job scope; empty string for the top-level job. */
function scopeLabel(jobName?: string, buildNumber?: number): string {
  if (!jobName) return ''
  return buildNumber ? `${jobName} #${buildNumber}` : jobName
}

type Failure = NonNullable<TreeNode['failures']>[number]

/** Walk unique failure groups, keyed by child scope + signature. */
function uniqueFailureGroups(result: TreeNode): { childLabel: string; signature: string; testName: string; failures: Failure[] }[] {
  const groups = new Map<string, { childLabel: string; signature: string; testName: string; failures: Failure[] }>()
  walkChildTree(result.failures ?? [], result.child_job_analyses ?? [], (failures, jobName, buildNumber) => {
    const childLabel = scopeLabel(jobName, buildNumber)
    for (const failure of failures as Failure[]) {
      // Key on the same resolved signature the backend attributes usage by, so
      // siblings that share a v2 signature never split into duplicate spend rows.
      const signature = groupingKey(failure)
      const key = `${childLabel}::${signature}`
      const existing = groups.get(key)
      if (existing) existing.failures.push(failure)
      else groups.set(key, { childLabel, signature, testName: failure.test_name, failures: [failure] })
    }
  })
  return [...groups.values()]
}

/** Primary usage per unique failure signature and child scope. */
export function primaryGroups(result: TreeNode): PrimaryGroup[] {
  return uniqueFailureGroups(result).map(({ childLabel, signature, testName, failures }) => ({
    key: `${childLabel}::${signature}`,
    childLabel,
    signature,
    testName,
    failureCount: failures.length,
    // A re-analyzed failure carries that attempt's usage, not the group's original
    // primary calls. Without an unattempted failure the group cost stays unavailable
    // rather than being reported as primary spend.
    usage: failures.find(f => f.token_usage && !f.usage_attempt)?.token_usage ?? null,
  }))
}

/** Round 1's orchestrator deliberately reuses the primary call, so it has no own usage. */
function reusesPrimaryCall(round: PeerCallRow): boolean {
  return round.round === 1 && round.role === 'orchestrator'
}

/** Peer/revision usage per debate, by round and agent identity. */
export function peerGroups(result: TreeNode): PeerGroup[] {
  const debates: PeerGroup[] = []
  for (const { childLabel, signature, failures } of uniqueFailureGroups(result)) {
    // Failures sharing a signature can hold different current debates after one is
    // re-analyzed. `debate_id` identifies one execution; legacy results fall back to
    // serialized content, which can only merge debates that are genuinely identical.
    const byDebate = new Map<string, Failure[]>()
    for (const failure of failures) {
      if (!failure.peer_debate) continue
      const id = failure.peer_debate.debate_id ?? JSON.stringify(failure.peer_debate)
      const members = byDebate.get(id)
      if (members) members.push(failure)
      else byDebate.set(id, [failure])
    }
    let index = 0
    for (const members of byDebate.values()) {
      debates.push(buildPeerGroup(`${childLabel}::${signature}#${index++}`, childLabel, members))
    }
  }
  return debates
}

function buildPeerGroup(key: string, childLabel: string, members: Failure[]): PeerGroup {
  const debate = members[0].peer_debate!
  const peerCounters = new Map<number, number>()
  const rounds: PeerCallRow[] = groupPeerRounds(debate.rounds ?? []).flatMap(({ round, entries }) =>
    entries.map(entry => {
      const isPeer = entry.role === 'peer'
      // Number peers within the round: same-model peers stay distinguishable.
      const peerIndex = isPeer ? (peerCounters.get(round) ?? 0) + 1 : 0
      if (isPeer) peerCounters.set(round, peerIndex)
      // Name the model that was actually billed; the round's configured identity
      // can differ from what the call reported.
      const provider = entry.token_usage?.provider || entry.ai_provider
      const model = entry.token_usage?.model || entry.ai_model || 'unknown'
      return {
        round,
        role: entry.role,
        agent: provider ? `${provider}/${model}` : model,
        agentLabel: isPeer ? `Peer ${peerIndex}` : 'Main AI',
        usage: entry.token_usage ?? null,
      }
    }),
  )
  const used = rounds.filter(r => r.usage)
  // An attempted round without usage means part of the spend was never recorded;
  // Unattributable rounds are excluded from the sum, so the reported figure is
  // a floor rather than the debate's full cost.
  const unattributed = rounds.some(r => !r.usage && !reusesPrimaryCall(r))
  const usages = used.map(r => r.usage!)
  const costUsd = sumValidCosts(usages)
  return {
    key,
    childLabel,
    testName: members[0].test_name,
    siblingCount: members.length - 1,
    rounds,
    costUsd,
    partial: costUsd == null || unattributed || hasPartialOrUnpricedCall(usages),
    attributedRounds: used.length,
  }
}

/** Failures carrying an analysis — the denominator for cost per failing test. */
export function analyzedFailingTests(result: TreeNode): number {
  let count = 0
  walkChildTree(result.failures ?? [], result.child_job_analyses ?? [], (failures) => {
    for (const failure of failures as Failure[]) {
      if (failure.analysis != null) count += 1
    }
  })
  return count
}

export interface SpendAverages {
  /** job total cost / analyzed failed tests; null when cost or failures are unknown. */
  costPerFailingTest: number | null
  /** True when that job total is a floor, so the average inherits the disclosure. */
  costPerFailingTestPartial: boolean
  /** Sum of attributable group costs / groups whose cost is a complete sum. */
  costPerUniqueGroup: number | null
  /** Unique groups in the job, including those with no usable usage. */
  totalGroups: number
  /** Groups contributing to `costPerUniqueGroup` — excludes floor-only groups. */
  groupsWithKnownCost: number
  /** Groups priced but excluded because their figure is a floor. */
  groupsWithFloorCost: number
  /** Peer cost / debated groups; null when no debate has a complete cost. */
  peerCostPerDebatedGroup: number | null
  debatedGroups: number
  /** Debates contributing to `peerCostPerDebatedGroup` — the real denominator. */
  peersWithKnownCost: number
  /** Debates priced but excluded because their figure is a floor. */
  peersWithFloorCost: number
}

function safeAverage(total: number | null, count: number): number | null {
  if (total == null || !Number.isFinite(total) || !Number.isFinite(count) || count <= 0) {
    return null
  }
  const avg = total / count
  return Number.isFinite(avg) ? avg : null
}

export function spendAverages(
  usage: UsageCost | null | undefined,
  failedTests: number,
  groups: PrimaryGroup[],
  peers: PeerGroup[],
): SpendAverages {
  // The job total is resolved once, so a legacy null total recovers the same figure
  // the header shows instead of silently blanking the average.
  const jobCost = resolveUsageCost(usage).value
  // An average is only as trustworthy as its weakest member, so a group whose cost
  // is a FLOOR cannot be averaged in as a complete sum — that both drags the mean
  // down and presents the result as known spend. Floors are counted, then excluded
  // from the numerator AND the denominator.
  const priced = groups.filter(g => isValidCost(g.usage?.total_cost_usd))
  const withCost = priced.filter(g => !isFloorUsage(g.usage))
  const groupCost = sumValidCosts(withCost.map(g => ({ cost_usd: g.usage!.total_cost_usd! })))
  const peerPriced = peers.filter(
    p => Number.isFinite(p.attributedRounds) && p.attributedRounds > 0 && isValidCost(p.costUsd),
  )
  const peersWithCost = peerPriced.filter(p => !p.partial)
  const peerCost = sumValidCosts(peersWithCost.map(p => ({ cost_usd: p.costUsd })))
  return {
    costPerFailingTest: safeAverage(jobCost, failedTests),
    // The job total is itself a floor when any call was unpriced, so this average
    // inherits that and must be disclosed rather than shown as an exact mean.
    costPerFailingTestPartial: isFloorUsage(usage),
    costPerUniqueGroup: safeAverage(groupCost, withCost.length),
    totalGroups: groups.length,
    groupsWithKnownCost: withCost.length,
    groupsWithFloorCost: priced.length - withCost.length,
    peerCostPerDebatedGroup: safeAverage(peerCost, peersWithCost.length),
    debatedGroups: peers.length,
    peersWithKnownCost: peersWithCost.length,
    peersWithFloorCost: peerPriced.length - peersWithCost.length,
  }
}
