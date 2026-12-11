import { describe, expect, it } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { AiSpendBreakdown } from '../AiSpendBreakdown'
import { analyzedFailingTests, peerGroups, primaryGroups, spendAverages, stageBreakdown } from '../aiSpend'
import { TooltipProvider } from '@/components/ui/tooltip'
import type {
  AnalysisResult, ChildJobAnalysis, FailureAnalysis, PeerDebate, TokenUsageEntry, TokenUsageSummary,
} from '@/types'

const call = (over: Partial<TokenUsageEntry> = {}): TokenUsageEntry => ({
  provider: 'gemini', model: 'pro', call_type: 'primary',
  input_tokens: 10, output_tokens: 5, cache_read_tokens: 0, cache_write_tokens: 0,
  total_tokens: 15, cost_usd: 0.02, duration_ms: 100, success: true, ...over,
})

const uiCall = (over: Partial<TokenUsageEntry> = {}): TokenUsageEntry =>
  call({ cache_read_tokens: 4, cache_write_tokens: 2, ...over })

const summary = (over: Partial<TokenUsageSummary> = {}): TokenUsageSummary => ({
  total_input_tokens: 10, total_output_tokens: 5, total_cache_read_tokens: 0,
  total_cache_write_tokens: 0, total_tokens: 15, total_cost_usd: 0.02,
  total_duration_ms: 100, total_calls: 1, calls: [call()], ...over,
})

const uiSummary = (calls: TokenUsageEntry[], over: Partial<TokenUsageSummary> = {}): TokenUsageSummary =>
  summary({ total_cache_read_tokens: 4, total_cache_write_tokens: 2, total_calls: calls.length, calls, ...over })

const usageSummary = (calls: TokenUsageEntry[], extra: Partial<TokenUsageSummary> = {}) =>
  summary({ calls, total_calls: calls.length, ...extra })

const failure = (over: Partial<FailureAnalysis> = {}): FailureAnalysis => ({
  id: 'f1', test_name: 'test_a', error: 'boom', analysis: {} as FailureAnalysis['analysis'],
  error_signature: 'sig-a', ...over,
})

const child = (over: Partial<ChildJobAnalysis> = {}): ChildJobAnalysis => ({
  id: 'c1', job_name: 'child', build_number: 7, jenkins_url: null, summary: null,
  failures: [], failed_children: [], note: null, ...over,
})

const result = (over: Partial<AnalysisResult> = {}): AnalysisResult => ({
  job_id: 'j1', job_name: 'job', build_number: 1, jenkins_url: null, status: 'completed',
  summary: '', ai_provider: 'gemini', ai_model: 'pro', failures: [], child_job_analyses: [],
  ...over,
})

const expand = () => fireEvent.click(screen.getByRole('button', { name: /ai spend/i }))

const renderSection = (r: AnalysisResult) =>
  render(<TooltipProvider><AiSpendBreakdown result={r} /></TooltipProvider>)

describe('AiSpendBreakdown', () => {
  it('does not toggle the spend panel when the lower-bound explanation is clicked', () => {
    // The trigger used to be nested inside the expansion button, so reading the
    // explanation also expanded the panel. It now lives outside the button.
    renderSection(result({
      token_usage: uiSummary([uiCall({ cost_usd: 0.02 }), uiCall({ cost_usd: null })], {
        total_cost_usd: 0.02, cost_partial: true,
      }),
      failures: [{ id: 'f1', test_name: 'test_a', error: '', analysis: {} as never, error_signature: 'sig' }],
    }))
    const trigger = screen.getByRole('button', { name: /why this cost is a lower bound/i })
    fireEvent.click(trigger)
    expect(screen.queryByRole('button', { name: /by stage/i })).toBeNull()
    expect(screen.getByRole('button', { name: /ai spend/i })).toHaveAttribute('aria-expanded', 'false')
  })

  it('breaks usage down by stage and reports failed-call waste', () => {
    renderSection(result({
      token_usage: uiSummary([
        uiCall(),
        uiCall({ call_type: 'agent_routing', cost_usd: 0.01 }),
        uiCall({ call_type: 'primary', success: false, cost_usd: 0.08 }),
      ], { total_cost_usd: 0.11, total_duration_ms: 300 }),
    }))
    expand()

    const stages = screen.getByRole('table', { name: '' }).closest('section')!
    expect(within(stages).getByText('agent_routing')).toBeInTheDocument()
    // cache read/write reported apart from billed input/output
    expect(within(stages).getByText(/4 \+2w/)).toBeInTheDocument()

    expect(screen.getByText(/1 failed call/)).toBeInTheDocument()
    expect(screen.getByText(/\$0\.08/)).toBeInTheDocument()
    expect(screen.getByText(/not wall-clock/)).toBeInTheDocument()
  })

  it('shows a $0.00 floor for unpriced costs without inventing a spend', () => {
    renderSection(result({ token_usage: uiSummary([uiCall({ cost_usd: null, success: null })], { total_cost_usd: 0, cost_partial: true }) }))
    expand()
    expect(screen.queryByText('Unavailable')).not.toBeInTheDocument()
    expect(screen.getAllByText('N/A').length).toBeGreaterThanOrEqual(1)
    expect(screen.getAllByText(/\$0\.00/).length).toBeGreaterThan(0)
    // legacy rows have no recorded outcome, so zero failures is not proof of success
    expect(screen.getByText(/Some calls predate outcome tracking/)).toBeInTheDocument()
  })

  it('marks the failed-call count as a lower bound when any stage has unknown outcomes', () => {
    renderSection(result({
      token_usage: uiSummary([
        uiCall({ call_type: 'primary', success: false, cost_usd: 0.08 }),
        uiCall({ call_type: 'agent_routing', success: null }),
      ], { total_cost_usd: 0.1 }),
    }))
    expand()
    expect(screen.getByText(/1 failed call \(lower bound/)).toBeInTheDocument()
  })

  it('exposes every spend hint as a keyboard-focusable control', () => {
    renderSection(result({ token_usage: uiSummary([uiCall()]) }))
    expand()
    expect(screen.getByRole('button', { name: /cache read and write tokens/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /billed tokens include/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /what counts in cost per failing test/i })).toBeInTheDocument()
  })

  it('reports the billed token total separately from cache tokens', () => {
    renderSection(result({ token_usage: uiSummary([uiCall()]) }))
    expand()
    // 10 in + 5 out billed, cache 4 read / 2 write listed apart
    expect(screen.getByText('15')).toBeInTheDocument()
  })

  it('labels a lower-bound stage cost instead of presenting it as the full spend', () => {
    renderSection(result({
      token_usage: uiSummary([
        uiCall({ cost_partial: true }),
        uiCall({ call_type: 'agent_routing', cost_usd: 0.01, cost_partial: false }),
      ], { total_cost_usd: 0.03, cost_partial: true }),
    }))
    expand()
    // the partial stage row and the job-level note both disclose the lower bound
    expect(screen.getAllByText(/lower bound/).length).toBeGreaterThanOrEqual(2)
    expect(screen.getByText(/this job's cost is a lower bound/)).toBeInTheDocument()
  })

  it('renders nothing for a legacy result with no usage and no failures', () => {
    const { container } = renderSection(result())
    expect(container).toBeEmptyDOMElement()
  })

  it('lists primary groups with shared-failure counts and peer rounds', () => {
    const peerRound = { round: 1, ai_provider: 'gemini', ai_model: 'pro', role: 'peer' as const, classification: '', pattern: '', details: '', agrees_with_orchestrator: true, token_usage: uiCall({ call_type: 'peer', cost_usd: 0.05 }) }
    renderSection(result({
      failures: [
        { id: 'f1', test_name: 'test_a', error: '', analysis: {} as never, error_signature: 'sig', token_usage: uiSummary([uiCall()]) },
        { id: 'f2', test_name: 'test_b', error: '', analysis: {} as never, error_signature: 'sig',
          peer_debate: { consensus_reached: true, rounds_used: 1, max_rounds: 1, ai_configs: [], rounds: [peerRound] } },
      ],
    }))
    expand()
    expect(screen.getByText(/shared by 2 tests/)).toBeInTheDocument()
    expect(screen.getByText('R1 Peer 1 · gemini/pro: 15 tokens · $0.05')).toBeInTheDocument()
  })
})

describe('stageBreakdown', () => {
  it('groups every recorded call type and keeps cache tokens out of the billed total', () => {
    const stages = stageBreakdown(usageSummary([
      call({ call_type: 'primary', input_tokens: 10, output_tokens: 5, cache_read_tokens: 7, cache_write_tokens: 3, total_tokens: 15 }),
      call({ call_type: 'peer', input_tokens: 1, output_tokens: 1, total_tokens: 2, cost_usd: 0.01 }),
      call({ call_type: 'agent_routing', input_tokens: 2, output_tokens: 2, total_tokens: 4, cost_usd: 0.03 }),
      call({ call_type: 'cross_failure', input_tokens: 5, output_tokens: 5, total_tokens: 10, cost_usd: 0.05 }),
    ], { total_cost_usd: 0.11 }))

    expect(stages.map(s => s.callType)).toEqual(['primary', 'peer', 'agent_routing', 'cross_failure'])
    const primary = stages[0]
    expect(primary.calls).toBe(1)
    expect(primary.inputTokens).toBe(10)
    expect(primary.outputTokens).toBe(5)
    expect(primary.cacheReadTokens).toBe(7)
    expect(primary.cacheWriteTokens).toBe(3)
    // cache tokens are reported apart, never folded into the billed total
    expect(primary.totalTokens).toBe(15)
    expect(primary.costUsd).toBeCloseTo(0.02)
  })

  it.each([
    { name: 'counts a card rendered many times once per stored call', calls: () => { const one = call(); return [one, one, one] }, expected: { calls: 3 } },
    // The unpriced call counts as $0 but is disclosed, not discarded.
    { name: 'reports stage cost as a lower bound when any call cost is unknown', calls: () => [call({ cost_usd: 0.02 }), call({ cost_usd: null })], expected: { costUsd: 0.02, partial: true } },
    { name: 'keeps a genuine zero cost as zero', calls: () => [call({ cost_usd: 0 })], expected: { costUsd: 0, partial: false } },
    { name: 'marks a stage whose cost is a lower bound', calls: () => [call({ cost_usd: 0.02, cost_partial: true }), call({ cost_usd: 0.01 })], expected: { costUsd: 0.03, partial: true } },
    { name: 'is not partial when no call was flagged', calls: () => [call()], expected: { partial: false } },
  ])('$name', ({ calls, expected: exp }) => {
    const [stage] = stageBreakdown(usageSummary(calls()))
    if (exp.calls !== undefined) expect(stage.calls).toBe(exp.calls)
    if (exp.costUsd !== undefined) expect(stage.costUsd).toBeCloseTo(exp.costUsd)
    if (exp.partial !== undefined) expect(stage.partial).toBe(exp.partial)
  })

  it.each([
    { name: 'attributes failed-call waste', calls: () => [call({ call_type: 'primary', success: true, cost_usd: 0.02 }), call({ call_type: 'primary', success: false, cost_usd: 0.05 })], expected: { failedCalls: 1, outcomeKnown: true, failedCostUsd: 0.05 } },
    { name: 'flags unknown outcomes', calls: () => [call({ call_type: 'reanalysis', success: undefined, cost_usd: 0.01 })], expected: { failedCalls: 0, outcomeKnown: false, failedCostUsd: 0 } },
    // The failed call is fully priced, so `failedCostUsd` is a complete figure.
    // Stage-wide partialness comes from the successful unpriced call and must not
    // leak into the wasted-cost disclosure.
    { name: 'does not flag a failed-spend figure because a SUCCEEDED call was unpriced', calls: () => [call({ success: false, cost_usd: 0.4 }), call({ success: true, cost_usd: null })], expected: { failedCostUsd: 0.4, partial: true, failedPartial: false } },
    { name: 'flags the failed figure when a FAILED call is itself unpriced', calls: () => [call({ success: false, cost_usd: null }), call({ success: true, cost_usd: 0.2 })], expected: { failedPartial: true } },
    { name: 'flags a failed call whose recorded cost covers only some turns', calls: () => [call({ success: false, cost_usd: 0.4, cost_partial: true })], expected: { failedPartial: true } },
  ])('$name', ({ calls, expected: exp }) => {
    const [stage] = stageBreakdown(usageSummary(calls()))
    if (exp.failedCalls !== undefined) expect(stage.failedCalls).toBe(exp.failedCalls)
    if (exp.outcomeKnown !== undefined) expect(stage.outcomeKnown).toBe(exp.outcomeKnown)
    if (exp.failedCostUsd !== undefined) expect(stage.failedCostUsd).toBeCloseTo(exp.failedCostUsd)
    if (exp.partial !== undefined) expect(stage.partial).toBe(exp.partial)
    if (exp.failedPartial !== undefined) expect(stage.failedPartial).toBe(exp.failedPartial)
  })

  it('has no stages at all for a legacy result without usage', () => {
    expect(stageBreakdown(null)).toEqual([])
    expect(stageBreakdown(undefined)).toEqual([])
  })

  it('conserves totals across stages and guards negative/non-finite call entries', () => {
    const calls: TokenUsageEntry[] = [
      call({ call_type: 'primary', input_tokens: 100, output_tokens: 50, cache_read_tokens: 20, cache_write_tokens: 10, total_tokens: 150, cost_usd: 0.2, success: true }),
      call({ call_type: 'primary', input_tokens: 40, output_tokens: 10, cache_read_tokens: 0, cache_write_tokens: 0, total_tokens: 50, cost_usd: 0.1, success: false }),
      call({ call_type: 'peer', input_tokens: -5, output_tokens: Number.NaN, cache_read_tokens: Number.POSITIVE_INFINITY, cache_write_tokens: -2, total_tokens: Number.NaN, cost_usd: -0.5, success: false }),
      call({ call_type: '', input_tokens: 10, output_tokens: 5, cache_read_tokens: 0, cache_write_tokens: 0, total_tokens: 15, cost_usd: Number.NaN, success: true }),
    ]
    const stages = stageBreakdown(usageSummary(calls))
    const sum = (fn: (s: typeof stages[number]) => number) => stages.reduce((acc, s) => acc + fn(s), 0)

    expect(stages.map(s => s.callType)).toEqual(['primary', 'peer', 'unknown'])
    expect(sum(s => s.calls)).toBe(calls.length)
    expect(sum(s => s.inputTokens)).toBe(150)
    expect(sum(s => s.outputTokens)).toBe(65)
    expect(sum(s => s.cacheReadTokens)).toBe(20)
    expect(sum(s => s.cacheWriteTokens)).toBe(10)
    expect(sum(s => s.totalTokens)).toBe(215)
    expect(sum(s => s.costUsd ?? 0)).toBeCloseTo(0.3)
    expect(sum(s => s.failedCalls)).toBe(2)
    expect(sum(s => s.failedCostUsd ?? 0)).toBeCloseTo(0.1)

    for (const s of stages) {
      expect(s.failedCalls).toBeGreaterThanOrEqual(0)
      expect(s.failedCalls).toBeLessThanOrEqual(s.calls)
      expect(s.failedCostUsd ?? 0).toBeGreaterThanOrEqual(0)
      expect(s.failedCostUsd ?? 0).toBeLessThanOrEqual(s.costUsd ?? 0)
    }
    const peerStage = stages.find(s => s.callType === 'peer')!
    expect(peerStage.partial).toBe(true)
    expect(peerStage.failedPartial).toBe(true)

    const [overflowStage] = stageBreakdown(usageSummary([
      call({ call_type: 'primary', cost_usd: Number.MAX_VALUE, success: false }),
      call({ call_type: 'primary', cost_usd: Number.MAX_VALUE, success: false }),
    ]))
    expect(overflowStage.costUsd).toBeNull()
    expect(overflowStage.failedCostUsd).toBeNull()
  })
})

describe('primaryGroups', () => {
  it('groups by signature, counts shared failures, and keeps child scopes distinct', () => {
    const groups = primaryGroups(result({
      failures: [
        failure({ test_name: 'test_a' }),
        failure({ test_name: 'test_b', token_usage: summary() }),
      ],
      child_job_analyses: [
        child({
          failures: [
            failure({ test_name: 'test_c', token_usage: summary({ total_cost_usd: 0.5 }) }),
            failure({ test_name: 'test_d' }),
          ],
        }),
      ],
    }))

    expect(groups).toHaveLength(2)
    const top = groups.find(g => g.childLabel === '')!
    expect(top.testName).toBe('test_a')
    expect(top.failureCount).toBe(2)
    expect(top.usage?.total_cost_usd).toBe(0.02)

    const nested = groups.find(g => g.childLabel === 'child #7')!
    expect(nested.failureCount).toBe(2)
    expect(nested.usage?.total_cost_usd).toBe(0.5)
  })

  it('keeps same-named children in different builds apart', () => {
    const usageA = summary({ total_cost_usd: 0.1 })
    const usageB = summary({ total_cost_usd: 0.2 })
    const groups = primaryGroups(result({
      child_job_analyses: [
        child({ build_number: 1, failures: [failure({ token_usage: usageA })] }),
        child({ build_number: 2, failures: [failure({ token_usage: usageB })] }),
      ],
    }))
    expect(groups.map(g => g.childLabel)).toEqual(['child #1', 'child #2'])
    expect(groups.map(g => g.usage?.total_cost_usd)).toEqual([0.1, 0.2])
  })

  it.each([
    {
      // one debate, one spend row — not two rows repeating the same cost
      name: 'keeps failures with differing legacy signatures but one v2 signature in one group',
      failures: () => [
        failure({ test_name: 'test_a', error_signature: 'legacy-a', error_signature_v2: 'v2-sig', token_usage: summary({ total_cost_usd: 0.7 }) }),
        failure({ test_name: 'test_b', error_signature: 'legacy-b', error_signature_v2: 'v2-sig', token_usage: summary({ total_cost_usd: 0.7 }) }),
      ],
      groupCount: 1, failureCounts: [2], usageCosts: [0.7],
      averages: { total: 1.4, failing: 2, costPerUniqueGroup: 0.7 },
    },
    {
      name: 'keeps failures with different v2 signatures in separate groups',
      failures: () => [
        failure({ test_name: 'test_a', error_signature: 'legacy', error_signature_v2: 'v2-a' }),
        failure({ test_name: 'test_b', error_signature: 'legacy', error_signature_v2: 'v2-b' }),
      ],
      groupCount: 2,
    },
    {
      name: 'falls back to the test name when a legacy failure has no signature',
      failures: () => [failure({ error_signature: '', test_name: 'legacy' })],
      groupCount: 1, usageNull: true,
    },
    {
      // Re-analysis leaves the attempt summary on the failure and no primary one.
      name: 'never reports a re-analysis attempt as the group primary cost',
      failures: () => [
        failure({ test_name: 'reanalyzed', usage_attempt: 'attempt-1', token_usage: summary({ total_cost_usd: 9 }) }),
        failure({ test_name: 'original', token_usage: summary({ total_cost_usd: 0.4 }) }),
      ],
      usageCosts: [0.4],
    },
    {
      name: 'leaves group cost unavailable when only a re-analysis attempt has usage',
      failures: () => [failure({ usage_attempt: 'attempt-1', token_usage: summary({ total_cost_usd: 9 }) })],
      groupCount: 1, usageNull: true,
      averages: { total: 0.5, failing: 1, costPerUniqueGroup: null },
    },
  ])('$name', ({ failures: build, groupCount, failureCounts, usageCosts, usageNull, averages }) => {
    const job = result({ failures: build() })
    const groups = primaryGroups(job)
    if (groupCount !== undefined) expect(groups).toHaveLength(groupCount)
    if (failureCounts !== undefined) expect(groups.map(g => g.failureCount)).toEqual(failureCounts)
    if (usageCosts !== undefined) expect(groups.map(g => g.usage?.total_cost_usd)).toEqual(usageCosts)
    if (usageNull) expect(groups[0].usage).toBeNull()
    if (averages) {
      expect(peerGroups(job)).toHaveLength(0)
      const computed = spendAverages({ total_cost_usd: averages.total }, averages.failing, groups, [])
      if (averages.costPerUniqueGroup === null) {
        expect(computed.costPerUniqueGroup).toBeNull()
      } else {
        expect(computed.totalGroups).toBe(1)
        expect(computed.costPerUniqueGroup).toBeCloseTo(averages.costPerUniqueGroup)
      }
    }
  })
})

describe('peerGroups', () => {
  const debate = (): PeerDebate => ({
    consensus_reached: true, rounds_used: 2, max_rounds: 2,
    ai_configs: [{ ai_provider: 'gemini', ai_model: 'pro' }, { ai_provider: 'gemini', ai_model: 'pro' }],
    rounds: [
      { round: 1, ai_provider: 'gemini', ai_model: 'pro', role: 'orchestrator', classification: 'CODE ISSUE', pattern: '', details: '', agrees_with_orchestrator: true, token_usage: call({ call_type: 'peer', cost_usd: 0.1 }) },
      { round: 1, ai_provider: 'gemini', ai_model: 'pro', role: 'peer', classification: 'CODE ISSUE', pattern: '', details: '', agrees_with_orchestrator: true, token_usage: call({ call_type: 'peer', cost_usd: 0.2 }) },
      { round: 1, ai_provider: 'gemini', ai_model: 'pro', role: 'peer', classification: 'CODE ISSUE', pattern: '', details: '', agrees_with_orchestrator: false, token_usage: call({ call_type: 'peer', cost_usd: 0.3 }) },
      { round: 2, ai_provider: 'gemini', ai_model: 'pro', role: 'orchestrator', classification: 'CODE ISSUE', pattern: '', details: '', agrees_with_orchestrator: true, token_usage: call({ call_type: 'peer', cost_usd: 0.4 }) },
      { round: 2, ai_provider: 'gemini', ai_model: 'pro', role: 'peer', classification: 'CODE ISSUE', pattern: '', details: '', agrees_with_orchestrator: null, token_usage: null },
    ],
  })

  /** The same debate with usage on every round (no unattributed spend). */
  const complete = (d: PeerDebate): PeerDebate => ({ ...d, rounds: d.rounds.map(r => r.token_usage ? r : { ...r, token_usage: call({ call_type: 'peer', cost_usd: 0.5 }) }) })

  it('distinguishes rounds and same-model peers', () => {
    const [group] = peerGroups(result({ failures: [failure({ peer_debate: debate() })] }))
    expect(group.rounds.map(r => `R${r.round} ${r.agentLabel}`)).toEqual([
      'R1 Main AI', 'R1 Peer 1', 'R1 Peer 2', 'R2 Main AI', 'R2 Peer 1',
    ])
    expect(group.rounds.map(r => r.agent).every(a => a === 'gemini/pro')).toBe(true)
    // the round-2 peer has no recorded usage
    expect(group.rounds[4].usage).toBeNull()
  })

  it.each([
    {
      name: 'counts a debate shared by sibling failures once',
      failures: () => { const shared = debate(); return [failure({ peer_debate: shared }), failure({ test_name: 'test_b', peer_debate: shared })] },
      groupCount: 1, siblingCounts: [1], partial: true, roundUsageNullAt: 4,
    },
    {
      name: 'reports a lower bound when an attributable round cost is unknown',
      failures: () => [failure({ peer_debate: { ...debate(), rounds: debate().rounds.map(r => r.token_usage ? { ...r, token_usage: { ...r.token_usage, cost_usd: null } } : r) } })],
      costUsd: 0, partial: true,
    },
    // the round-2 peer keeps no usage after a failed call, so the debate total is partial
    { name: 'is a marked floor when an attempted round has no usage at all', failures: () => [failure({ peer_debate: debate() })], roundUsageNullAt: 4, partial: true },
    {
      name: 'keeps a debate cost when only the round-1 orchestrator lacks usage',
      failures: () => {
        const full = complete(debate())
        const rounds = full.rounds.map(r => (r.round === 1 && r.role === 'orchestrator') ? { ...r, token_usage: null } : r)
        return [failure({ peer_debate: { ...full, rounds } })]
      },
      costUsd: 0.2 + 0.3 + 0.4 + 0.5,
    },
    {
      // a re-analysis produces a new execution, even with identical content;
      // both debates are reported in full, neither dropped in favour of the first
      name: 'counts sibling debates separately when one sibling was re-analyzed',
      failures: () => {
        const original = complete(debate())
        const reanalyzed = { ...original, debate_id: 'exec-2', rounds: original.rounds.map(r => ({ ...r, details: 'new attempt', token_usage: { ...r.token_usage!, cost_usd: 0.01 } })) }
        return [failure({ test_name: 'test_a', peer_debate: original }), failure({ test_name: 'test_b', peer_debate: reanalyzed }), failure({ test_name: 'test_c', peer_debate: original })]
      },
      groupCount: 2, siblingCounts: [0, 1], testNames: ['test_a', 'test_b'], costs: [0.05, 1.5],
    },
    {
      name: 'keeps identical-content debates apart when they have different execution ids',
      failures: () => { const first = { ...complete(debate()), debate_id: 'exec-1' }; return [failure({ peer_debate: first }), failure({ test_name: 'test_b', peer_debate: { ...first, debate_id: 'exec-2' } })] },
      groupCount: 2, siblingCounts: [0, 0],
    },
    {
      name: 'shares one debate across failures carrying the same execution id',
      failures: () => { const shared = { ...complete(debate()), debate_id: 'exec-1' }; return [failure({ peer_debate: shared }), failure({ test_name: 'test_b', peer_debate: { ...shared } })] },
      groupCount: 1, siblingCounts: [1],
    },
  ])('$name', ({ failures: build, groupCount, siblingCounts, testNames, costs, partial, costUsd, roundUsageNullAt }) => {
    const groups = peerGroups(result({ failures: build() }))
    if (groupCount !== undefined) expect(groups).toHaveLength(groupCount)
    if (siblingCounts !== undefined) expect(groups.map(g => g.siblingCount).sort()).toEqual(siblingCounts)
    if (testNames !== undefined) expect(groups.map(g => g.testName).sort()).toEqual(testNames)
    if (costs !== undefined) {
      const sorted = groups.map(g => g.costUsd).sort((a, b) => (a ?? 0) - (b ?? 0))
      sorted.forEach((cost, i) => expect(cost).toBeCloseTo(costs[i]))
    }
    if (costUsd !== undefined) expect(groups[0].costUsd).toBeCloseTo(costUsd)
    if (partial !== undefined) expect(groups[0].partial).toBe(partial)
    if (roundUsageNullAt !== undefined) expect(groups[0].rounds[roundUsageNullAt].usage).toBeNull()
  })

  it.each([
    { name: 'names the model the call was actually billed on', configuredModel: 'configured-model', usage: { provider: 'openrouter', model: 'billed-model', cost_usd: 0.4 }, agent: 'openrouter/billed-model' },
    { name: 'falls back to the configured identity when usage records none', configuredModel: 'pro', usage: { provider: '', model: '', cost_usd: 0.4 }, agent: 'gemini/pro' },
  ])('$name', ({ configuredModel, usage, agent }) => {
    const [group] = peerGroups(result({ failures: [failure({ peer_debate: { ...complete(debate()), rounds: [{ ...complete(debate()).rounds[0], ai_provider: 'gemini', ai_model: configuredModel, token_usage: call(usage as Partial<TokenUsageEntry>) }] } })] }))
    expect(group.rounds[0].agent).toBe(agent)
  })

  it.each([
    { name: 'excludes a debate with unattributed rounds from the peer cost average', priced: false, expected: { peerCostPerDebatedGroup: null, peersWithKnownCost: 0, peersWithFloorCost: 1, debatedGroups: 1 } },
    { name: 'averages a fully priced debate and counts it in the denominator', priced: true, expected: { peersWithKnownCost: 1, peersWithFloorCost: 0 } },
  ])('$name', ({ priced, expected: exp }) => {
    const [group] = peerGroups(result({ failures: [failure({ peer_debate: priced ? complete(debate()) : debate() })] }))
    expect(group.partial).toBe(!priced)
    const averages = spendAverages({ total_cost_usd: priced ? 2.0 : 1.0 }, 1, [], [group])
    const asRecord = averages as unknown as Record<string, number | null>
    for (const [key, value] of Object.entries(exp)) expect(asRecord[key]).toBe(value)
    if (priced) expect(averages.peerCostPerDebatedGroup).toBeCloseTo(group.costUsd ?? 0)
  })
})

describe('spendAverages', () => {
  const groups = primaryGroups(result({
    failures: [failure({ token_usage: summary({ total_cost_usd: 0.2 }) })],
    child_job_analyses: [child({ failures: [failure({ test_name: 'test_b' })] })],
  }))

  const singlePeerDebate = () => peerGroups(result({ failures: [failure({ peer_debate: {
    consensus_reached: true, rounds_used: 1, max_rounds: 1, ai_configs: [],
    rounds: [{ round: 1, ai_provider: 'g', ai_model: 'p', role: 'orchestrator', classification: '', pattern: '', details: '', agrees_with_orchestrator: true, token_usage: call({ cost_usd: 0.4 }) }],
  } })] }))

  const unpricedPeerDebate = () => peerGroups(result({ failures: [failure({ test_name: 'test_b', error_signature: 'sig-b', peer_debate: {
    consensus_reached: false, rounds_used: 2, max_rounds: 2, ai_configs: [],
    rounds: [
      { round: 1, ai_provider: 'g', ai_model: 'p', role: 'orchestrator', classification: '', pattern: '', details: '', agrees_with_orchestrator: true, token_usage: null },
      { round: 1, ai_provider: 'g', ai_model: 'p', role: 'peer', classification: '', pattern: '', details: '', agrees_with_orchestrator: null, token_usage: null },
    ],
  } })] }))

  it.each([
    { name: 'divides job cost by analyzed failing tests', run: () => spendAverages({ total_cost_usd: 0.5 }, 4, groups, []), expected: { costPerFailingTest: 0.125, totalGroups: 2 } },
    { name: 'is N/A with zero analyzed failures', run: () => spendAverages({ total_cost_usd: 0.5 }, 0, groups, []), expected: { costPerFailingTest: null } },
    { name: 'is N/A with an unknown total cost', run: () => spendAverages(null, 4, groups, []), expected: { costPerFailingTest: null } },
    { name: 'keeps the unique-group denominator honest when cost is unavailable', run: () => spendAverages({ total_cost_usd: 0.5 }, 2, groups, []), expected: { groupsWithKnownCost: 1, totalGroups: 2, costPerUniqueGroup: 0.2 } },
    { name: 'is N/A when no group has a known cost', run: () => spendAverages({ total_cost_usd: 0.5 }, 1, primaryGroups(result({ failures: [failure()] })), []), expected: { costPerUniqueGroup: null } },
    { name: 'averages peer cost only over debates with a known cost', run: () => spendAverages({ total_cost_usd: 0.5 }, 1, groups, singlePeerDebate()), expected: { debatedGroups: 1, peerCostPerDebatedGroup: 0.4, peersWithKnownCost: 1 } },
    { name: 'reports the peer denominator as debates with a known cost', run: () => spendAverages({ total_cost_usd: 0.9 }, 2, groups, [...singlePeerDebate(), ...unpricedPeerDebate()]), expected: { debatedGroups: 2, peersWithKnownCost: 1, peerCostPerDebatedGroup: 0.4 } },
    { name: 'returns null per-failing-test cost for negative, NaN, and infinite denominators', run: () => spendAverages({ total_cost_usd: 0.5 }, -3, groups, []), expected: { costPerFailingTest: null } },
    { name: 'returns null per-failing-test cost for NaN denominator', run: () => spendAverages({ total_cost_usd: 0.5 }, Number.NaN, groups, []), expected: { costPerFailingTest: null } },
    { name: 'returns null per-failing-test cost for infinite denominator', run: () => spendAverages({ total_cost_usd: 0.5 }, Number.POSITIVE_INFINITY, groups, []), expected: { costPerFailingTest: null } },
    {
      name: 'excludes invalid group and peer costs without poisoning averages or denominator bounds',
      run: () => spendAverages(
        { total_cost_usd: Number.NaN },
        2,
        [...groups, ...primaryGroups(result({ failures: [failure({ error_signature: 'bad', token_usage: summary({ total_cost_usd: Number.NaN }) })] }))],
        [
          ...singlePeerDebate(),
          { key: 'bad', childLabel: '', testName: 'bad', siblingCount: 0, rounds: [], costUsd: Number.NaN, partial: false, attributedRounds: 1 },
          { key: 'neg', childLabel: '', testName: 'neg', siblingCount: 0, rounds: [], costUsd: -1, partial: false, attributedRounds: 1 },
        ],
      ),
      expected: {
        costPerFailingTest: null,
        costPerUniqueGroup: 0.2,
        totalGroups: 3,
        groupsWithKnownCost: 1,
        groupsWithFloorCost: 0,
        peerCostPerDebatedGroup: 0.4,
        debatedGroups: 3,
        peersWithKnownCost: 1,
        peersWithFloorCost: 0,
      },
    },
    {
      name: 'returns null averages when summed group or peer costs overflow to Infinity',
      run: () => spendAverages(
        { total_cost_usd: Number.MAX_VALUE },
        0.1,
        [
          ...primaryGroups(result({ failures: [failure({ error_signature: 'max1', token_usage: summary({ total_cost_usd: Number.MAX_VALUE }) })] })),
          ...primaryGroups(result({ failures: [failure({ error_signature: 'max2', token_usage: summary({ total_cost_usd: Number.MAX_VALUE }) })] })),
        ],
        [
          { key: 'p1', childLabel: '', testName: 'p1', siblingCount: 0, rounds: [], costUsd: Number.MAX_VALUE, partial: false, attributedRounds: 1 },
          { key: 'p2', childLabel: '', testName: 'p2', siblingCount: 0, rounds: [], costUsd: Number.MAX_VALUE, partial: false, attributedRounds: 1 },
        ],
      ),
      expected: {
        costPerFailingTest: null,
        costPerUniqueGroup: null,
        peerCostPerDebatedGroup: null,
      },
    },
  ])('$name', ({ run, expected: exp }) => {
    const averages = run()
    expect(averages.groupsWithKnownCost + averages.groupsWithFloorCost).toBeLessThanOrEqual(averages.totalGroups)
    expect(averages.peersWithKnownCost + averages.peersWithFloorCost).toBeLessThanOrEqual(averages.debatedGroups)
    const asRecord = averages as unknown as Record<string, number | null>
    for (const [key, value] of Object.entries(exp)) {
      if (value === null) expect(asRecord[key]).toBeNull()
      else expect(asRecord[key]).toBeCloseTo(value)
    }
  })
})

describe('analyzedFailingTests', () => {
  it('counts only failures carrying an analysis, across the child tree', () => {
    const analyzed = result({
      failures: [failure(), failure({ test_name: 'test_b' })],
      child_job_analyses: [child({ failures: [failure({ test_name: 'test_c', analysis: null as never })] })],
    })
    expect(analyzedFailingTests(analyzed)).toBe(2)
  })
})

describe('spendAverages excludes floor-only costs from known-cost averages', () => {
  const floorGroup = primaryGroups(result({ failures: [failure({ error_signature: 'floor', token_usage: summary({ total_cost_usd: 0.5, cost_partial: true, calls: [call({ cost_usd: 0.5, cost_partial: true })] }) })] }))
  const exactGroup = primaryGroups(result({ failures: [failure({ error_signature: 'exact', token_usage: summary({ total_cost_usd: 0.2 }) })] }))
  const unpricedCallGroup = primaryGroups(result({ failures: [failure({ error_signature: 'unpriced', token_usage: summary({ total_cost_usd: 0.9, cost_partial: false, calls: [call({ cost_usd: null })] }) })] }))

  it.each([
    // Only the exact group counts, so the mean is 0.2 — not (0.2 + 0.5) / 2.
    { name: 'excludes a partial group rather than averaging its floor as known spend', run: () => spendAverages({ total_cost_usd: 0.7 }, 2, [...exactGroup, ...floorGroup], []), expected: { costPerUniqueGroup: 0.2, groupsWithKnownCost: 1, groupsWithFloorCost: 1, totalGroups: 2 } },
    { name: 'excludes a group whose own calls carry an unpriced entry', run: () => spendAverages({ total_cost_usd: 0.9 }, 1, unpricedCallGroup, []), expected: { costPerUniqueGroup: null, groupsWithFloorCost: 1 } },
    { name: 'reports N/A when every priced group is a floor', run: () => spendAverages({ total_cost_usd: 0.5 }, 1, floorGroup, []), expected: { costPerUniqueGroup: null } },
  ])('$name', ({ run, expected: exp }) => {
    const asRecord = run() as unknown as Record<string, number | null>
    for (const [key, value] of Object.entries(exp)) {
      if (value === null) expect(asRecord[key]).toBeNull()
      else expect(asRecord[key]).toBeCloseTo(value)
    }
  })
})

describe('costPerFailingTest inherits the job total disclosure', () => {
  it.each([
    { name: 'marks the average a lower bound when the job total is a floor', usage: () => summary({ total_cost_usd: 0.03, cost_partial: true, calls: [call({ cost_usd: 0.03 }), call({ cost_usd: null })] }), failing: 2, expectedPer: 0.015, expectedPartial: true },
    { name: 'leaves a completely priced job total unmarked', usage: () => summary({ total_cost_usd: 0.4, cost_partial: false, calls: [call({ cost_usd: 0.4 })] }), failing: 2, expectedPartial: false },
    { name: 'flags a free $0 as complete, not as a floor', usage: () => summary({ total_cost_usd: 0, cost_partial: false, calls: [call({ cost_usd: 0 })] }), failing: 1, expectedPartial: false },
    // The header resolves the same figure; the average must not stay N/A while the
    // header shows a real dollar amount.
    { name: 'recovers a legacy null total from the surviving calls instead of blanking', usage: () => summary({ total_cost_usd: null, calls: [call({ cost_usd: 0.4 }), call({ cost_usd: 0.2 })] }), failing: 2, expectedPer: 0.3 },
    { name: 'keeps the average N/A when there is nothing to recover from', usage: () => summary({ total_cost_usd: null, calls: [] }), failing: 2, expectedPer: null },
    { name: 'keeps the average N/A when there is no summary at all', usage: () => null, failing: 2, expectedPer: null },
  ])('$name', ({ usage, failing, expectedPer, expectedPartial }) => {
    const averages = spendAverages(usage(), failing, [], [])
    if (expectedPer === null) expect(averages.costPerFailingTest).toBeNull()
    else if (expectedPer !== undefined) expect(averages.costPerFailingTest).toBeCloseTo(expectedPer)
    if (expectedPartial !== undefined) expect(averages.costPerFailingTestPartial).toBe(expectedPartial)
  })
})
