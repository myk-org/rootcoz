import { describe, expect, it } from 'vitest'
import {
  aggregateJobCallTypes,
  compareBreakdownRows,
  computeCacheHitPct,
  computeSharePct,
  formatBreakdownCopyText,
  formatJobUsageLabel,
  type JobUsageRecord,
} from '../tokenUsageBreakdown'
import {
  formatCostCell,
  formatResolvedCost,
  isFloorUsage,
  lowerBoundSentence,
  LOWER_BOUND_FALLBACK_NOTE,
  pricedCallCount,
  resolveUsageCost,
  UNAVAILABLE_COST,
} from '@/lib/usageCost'

const row = (over: Partial<Parameters<typeof compareBreakdownRows>[0]> = {}) => ({
  group: 'g',
  calls: 1,
  input_tokens: 0,
  output_tokens: 0,
  cache_read_tokens: 0,
  cache_write_tokens: 0,
  cache_hit_pct: 0,
  share_pct: 0,
  cost_usd: null as number | null,
  priced_calls: 0,
  cost_partial: false,
  avg_duration_ms: 0,
  ...over,
})

const rec = (over: Partial<JobUsageRecord> = {}): JobUsageRecord => ({
  call_type: 'primary',
  input_tokens: 10,
  output_tokens: 5,
  cache_read_tokens: 0,
  cache_write_tokens: 0,
  cost_usd: 0.02,
  duration_ms: 100,
  ...over,
})

describe('aggregateJobCallTypes', () => {
  it.each([
    {
      name: 'sums priced calls of the same type',
      records: [rec(), rec({ cost_usd: 0.03 })],
      expected: { calls: 2, cost_usd: 0.05, priced_calls: 2, cost_partial: false, avg_duration_ms: 100 },
    },
    {
      name: 'keeps a priced call when an unpriced one precedes it (unpriced counts as $0 and is flagged)',
      records: [rec({ cost_usd: null }), rec({ cost_usd: 0.02 })],
      expected: { cost_usd: 0.02, priced_calls: 1, cost_partial: true },
    },
    {
      name: 'keeps a priced call when an unpriced one follows it',
      records: [rec({ cost_usd: 0.02 }), rec({ cost_usd: null })],
      expected: { cost_usd: 0.02, priced_calls: 1, cost_partial: true },
    },
    {
      name: 'reports an all-unpriced group as a $0 floor',
      records: [rec({ cost_usd: null })],
      expected: { cost_usd: 0, priced_calls: 0, cost_partial: true },
    },
    {
      name: 'treats a free model priced at $0 as a complete total',
      records: [rec({ cost_usd: 0 })],
      expected: { cost_usd: 0, priced_calls: 1, cost_partial: false },
    },
    {
      name: 'propagates the partial flag without inventing a cost',
      records: [rec({ cost_partial: true })],
      expected: { cost_partial: true, cost_usd: 0.02, priced_calls: 1 },
    },
    {
      name: 'normalizes SQLite integer 1 to a partial flag',
      records: [rec({ cost_partial: 1 })],
      expected: { cost_partial: true },
    },
    {
      name: 'treats an integer 0 flag as complete',
      records: [rec({ cost_partial: 0 })],
      expected: { cost_partial: false },
    },
    {
      name: 'buckets a missing call type under unknown',
      records: [rec({ call_type: '' })],
      group: 'unknown',
    },
  ])('$name', ({ records, expected, group }) => {
    const [first] = aggregateJobCallTypes(records)
    if (group !== undefined) expect(first.group).toBe(group)
    if (expected?.calls !== undefined) expect(first.calls).toBe(expected.calls)
    if (expected?.cost_usd !== undefined) expect(first.cost_usd).toBeCloseTo(expected.cost_usd)
    if (expected?.priced_calls !== undefined) expect(first.priced_calls).toBe(expected.priced_calls)
    if (expected?.cost_partial !== undefined) expect(first.cost_partial).toBe(expected.cost_partial)
    if (expected?.avg_duration_ms !== undefined) expect(first.avg_duration_ms).toBe(expected.avg_duration_ms)
  })

  it('computes cache_hit_pct and per-job share_pct for expanded call types', () => {
    const groups = aggregateJobCallTypes([
      rec({ call_type: 'primary', input_tokens: 200, cache_read_tokens: 800, cost_usd: 0.75 }),
      rec({ call_type: 'peer', input_tokens: 100, cache_read_tokens: 0, cost_usd: 0.25 }),
    ])
    const primary = groups.find(g => g.group === 'primary')!
    const peer = groups.find(g => g.group === 'peer')!
    expect(primary.cache_hit_pct).toBe(80)
    expect(primary.share_pct).toBe(75)
    expect(peer.cache_hit_pct).toBe(0)
    expect(peer.share_pct).toBe(25)
  })
})

describe('cache hit %, share %, readable job labels, and copy formatter', () => {
  it('computes cache hit percentage safely', () => {
    expect(computeCacheHitPct(200, 800)).toBe(80)
    expect(computeCacheHitPct(0, 0)).toBe(0)
  })

  it('computes share percentage from cost or 4-component token fallback', () => {
    expect(computeSharePct(0.25, 1.0, 100, 1000)).toBe(25)
    expect(computeSharePct(0, 0, 750, 1000)).toBe(75)
    expect(computeSharePct(null, null, 250, 1000)).toBe(25)
    expect(computeSharePct(0, 0, 0, 0)).toBe(0)
  })

  it('formats job usage labels for Jenkins, Prow, job-name-only, and UUID fallback', () => {
    expect(formatJobUsageLabel({ group: 'u1', job_name: 'mtv-e2e', build_number: 42 })).toBe('mtv-e2e #42')
    expect(formatJobUsageLabel({ group: 'u2', job_name: 'prow-job', build_id: '1987654321' })).toBe('prow-job #1987654321')
    expect(formatJobUsageLabel({ group: 'u3', job_name: 'file-job', build_number: 0, build_id: '' })).toBe('file-job')
    expect(formatJobUsageLabel({ group: 'uuid-raw' })).toBe('uuid-raw')
  })

  it('formats copyable breakdown text', () => {
    const text = formatBreakdownCopyText('By Call Type', [
      row({ group: 'primary', calls: 3, cost_usd: 0.12, share_pct: 60, cache_hit_pct: 45.5 }),
    ])
    expect(text).toContain('By Call Type')
    expect(text).toContain('primary: 3 calls')
    expect(text).toContain('$0.12')
    expect(text).toContain('60.0% share')
    expect(text).toContain('45.5% cache hit')
  })

  it('sorts by cache_hit_pct and share_pct', () => {
    const low = row({ cache_hit_pct: 10, share_pct: 20 })
    const high = row({ cache_hit_pct: 90, share_pct: 80 })
    expect(compareBreakdownRows(high, low, 'cache_hit_pct', -1)).toBeLessThan(0)
    expect(compareBreakdownRows(high, low, 'share_pct', -1)).toBeLessThan(0)
  })
})

describe('compareBreakdownRows by cost', () => {
  const priced = row({ cost_usd: 0.05 })
  const pricier = row({ cost_usd: 0.5 })
  const unknown = row({ cost_usd: null })

  it.each([
    // Unknown-cost rows sort last in the default descending view...
    { name: 'sorts unknown-cost rows last in the default descending view', dir: -1, expected: [0.5, 0.05, null] },
    // ...and stay last when ascending, too.
    { name: 'keeps unknown-cost rows last when ascending too', dir: 1, expected: [0.05, 0.5, null] },
  ])('$name', ({ dir, expected }) => {
    const sorted = [unknown, priced, pricier].sort((a, b) => compareBreakdownRows(a, b, 'cost_usd', dir as 1 | -1))
    expect(sorted.map(r => r.cost_usd)).toEqual(expected)
  })

  it('orders priced rows by amount in both directions', () => {
    expect(compareBreakdownRows(pricier, priced, 'cost_usd', -1)).toBeLessThan(0)
    expect(compareBreakdownRows(priced, pricier, 'cost_usd', 1)).toBeLessThan(0)
  })
})

describe('formatCostCell', () => {
  it('renders a genuine zero as $0.00, not a dash', () => {
    expect(formatCostCell(0)).toBe('$0.00')
  })

  it('renders a null cost as unavailable rather than a free $0', () => {
    // A null aggregate total means unavailable, NOT unpriced-calls-counted-as-zero.
    // Coercing it to $0 would reintroduce the bug this reporting removed.
    expect(formatCostCell(null)).toBe(UNAVAILABLE_COST)
    expect(formatCostCell(undefined)).toBe(UNAVAILABLE_COST)
  })
})

describe('resolveUsageCost', () => {
  it.each([
    { name: 'trusts a recorded total and its complete flag', summary: { total_cost_usd: 0.25, cost_partial: false }, expected: { value: 0.25, partial: false } },
    { name: 'trusts a free $0 total as complete', summary: { total_cost_usd: 0, cost_partial: false }, expected: { value: 0, partial: false } },
    { name: 'trusts a recorded partial flag', summary: { total_cost_usd: 0.03, cost_partial: true }, expected: { value: 0.03, partial: true } },
    { name: 'normalizes the integer flag SQLite returns', summary: { total_cost_usd: 0.03, cost_partial: 1 }, expected: { value: 0.03, partial: true } },
    { name: 'keeps a legacy null total unavailable when no calls survived', summary: { total_cost_usd: null, calls: [] }, expected: { value: null, partial: false } },
    { name: 'treats a missing summary as unavailable', summary: null, expected: { value: null, partial: false } },
    {
      name: 'derives a floor and a partial flag from a legacy null total with calls',
      summary: { total_cost_usd: null, calls: [{ cost_usd: 0.4 }, { cost_usd: null }] },
      expected: { value: 0.4, partial: true },
    },
  ])('$name', ({ summary, expected }) => {
    expect(resolveUsageCost(summary)).toEqual(expected)
  })

  it('formats an unavailable figure as unavailable', () => {
    expect(formatResolvedCost(resolveUsageCost(null))).toBe(UNAVAILABLE_COST)
    expect(formatResolvedCost(resolveUsageCost({ total_cost_usd: 0.25 }))).toBe('$0.25')
  })
})

describe('lowerBoundSentence', () => {
  it.each([
    // 2 priced of 3 total means ONE call was excluded.
    { name: 'counts the calls that were EXCLUDED, not the ones priced', totalCalls: 3, pricedCalls: 2, contains: '1 of 3 calls had no recorded price' },
    {
      name: 'reports 12 excluded from the real 339-of-351 regression',
      totalCalls: 351,
      pricedCalls: 339,
      contains: '12 of 351 calls had no recorded price',
      excludes: '339 of 351 calls had no recorded price',
    },
    { name: 'falls back to null when the total is unknown', totalCalls: null, pricedCalls: 2 },
    { name: 'falls back to null when the priced count is unknown', totalCalls: 3, pricedCalls: null },
    { name: 'falls back to null when the split is complete', totalCalls: 3, pricedCalls: 3 },
    { name: 'falls back to null when priced exceeds total', totalCalls: 3, pricedCalls: 4 },
  ])('$name', ({ totalCalls, pricedCalls, contains, excludes }) => {
    const sentence = lowerBoundSentence(totalCalls, pricedCalls)
    if (contains === undefined) {
      expect(sentence).toBeNull()
    } else {
      expect(sentence).toContain(contains)
      if (excludes) expect(sentence).not.toContain(excludes)
    }
  })

  it('exposes a generic note for when no split can be quoted', () => {
    expect(LOWER_BOUND_FALLBACK_NOTE).toContain('lower bound')
  })
})

describe('shared cost helpers live in lib, not a page module', () => {
  it('counts the calls that carry a real price', () => {
    expect(pricedCallCount({ total_cost_usd: 1, calls: [{ cost_usd: 0.5 }, { cost_usd: null }] })).toBe(1)
    expect(pricedCallCount({ total_cost_usd: 1, calls: [] })).toBe(0)
    expect(pricedCallCount(null)).toBe(0)
  })

  it('treats a floor or an absent summary as a floor', () => {
    expect(isFloorUsage({ total_cost_usd: 1, cost_partial: true })).toBe(true)
    // Stricter than display: an unpriced call inside a numeric total still makes the
    // figure unusable as a complete sum in an average.
    expect(isFloorUsage({ total_cost_usd: 1, calls: [{ cost_usd: null }] })).toBe(true)
    expect(isFloorUsage({ total_cost_usd: 1, cost_partial: false, calls: [{ cost_usd: 1 }] })).toBe(false)
    // No summary at all means nothing is known about the figure.
    expect(isFloorUsage(null)).toBe(true)
    // Display still trusts the stored total, which is the whole point of it.
    expect(resolveUsageCost({ total_cost_usd: 1, calls: [{ cost_usd: null }] })).toEqual({ value: 1, partial: false })
    expect(resolveUsageCost(null).value).toBeNull()
  })
})
