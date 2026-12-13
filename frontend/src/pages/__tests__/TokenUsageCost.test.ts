import { describe, expect, it } from 'vitest'
import {
  aggregateJobCallTypes,
  compareBreakdownRows,
  computeCacheHitPct,
  computeSharePct,
  formatBreakdownCopyText,
  formatJobUsageLabel,
  reconcileExpandedJobRow,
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

  it('conserves calls, tokens, and valid costs across call types and guards invalid entries', () => {
    const records: JobUsageRecord[] = [
      rec({ call_type: 'primary', input_tokens: 120, output_tokens: 30, cache_read_tokens: 40, cache_write_tokens: 10, cost_usd: 0.3, duration_ms: 100 }),
      rec({ call_type: 'primary', input_tokens: 80, output_tokens: 20, cache_read_tokens: 60, cache_write_tokens: 5, cost_usd: null, duration_ms: 200 }),
      rec({ call_type: 'peer', input_tokens: 50, output_tokens: 10, cache_read_tokens: 0, cache_write_tokens: 0, cost_usd: 0.2, duration_ms: 50 }),
      rec({ call_type: 'peer', input_tokens: -10, output_tokens: Number.NaN, cache_read_tokens: Number.POSITIVE_INFINITY, cache_write_tokens: -1, cost_usd: -0.5, duration_ms: Number.NaN }),
      rec({ call_type: 'peer', input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0, cost_usd: Number.NaN, duration_ms: 0 }),
    ]
    const groups = aggregateJobCallTypes(records)
    const sum = (fn: (r: typeof groups[number]) => number) => groups.reduce((acc, g) => acc + fn(g), 0)

    expect(sum(g => g.calls)).toBe(records.length)
    expect(sum(g => g.input_tokens)).toBe(250)
    expect(sum(g => g.output_tokens)).toBe(60)
    expect(sum(g => g.cache_read_tokens)).toBe(100)
    expect(sum(g => g.cache_write_tokens)).toBe(15)
    expect(sum(g => g.cost_usd ?? 0)).toBeCloseTo(0.5)
    expect(sum(g => g.priced_calls)).toBe(2)

    for (const g of groups) {
      expect(g.priced_calls).toBeGreaterThanOrEqual(0)
      expect(g.priced_calls).toBeLessThanOrEqual(g.calls)
      expect(g.cache_hit_pct).toBeGreaterThanOrEqual(0)
      expect(g.cache_hit_pct).toBeLessThanOrEqual(100)
      expect(g.share_pct).toBeGreaterThanOrEqual(0)
      expect(g.share_pct).toBeLessThanOrEqual(100)
      expect(g.cost_partial).toBe(true)
    }
    expect(aggregateJobCallTypes([])).toEqual([])
  })

  it('excludes invalid durations from avg_duration_ms and guards cost sum overflow', () => {
    const [timingGroup] = aggregateJobCallTypes([
      rec({ call_type: 'primary', duration_ms: 100 }),
      rec({ call_type: 'primary', duration_ms: -50 }),
      rec({ call_type: 'primary', duration_ms: Number.NaN }),
      rec({ call_type: 'primary', duration_ms: Number.POSITIVE_INFINITY }),
    ])
    expect(timingGroup.avg_duration_ms).toBe(100)

    const [overflowGroup] = aggregateJobCallTypes([
      rec({ call_type: 'primary', cost_usd: Number.MAX_VALUE, input_tokens: 100, output_tokens: 0 }),
      rec({ call_type: 'primary', cost_usd: Number.MAX_VALUE, input_tokens: 100, output_tokens: 0 }),
    ])
    expect(overflowGroup.cost_usd).toBeNull()
    expect(overflowGroup.share_pct).toBe(100)
  })

  it('reconciles an expanded job row cost and call counts with its loaded sub-rows', () => {
    const parent = row({ group: 'job-1', calls: 2, cost_usd: 0.2, priced_calls: 2, cost_partial: false })
    const subRows = aggregateJobCallTypes([
      rec({ call_type: 'primary', cost_usd: 0.3 }),
      rec({ call_type: 'peer', cost_usd: -0.1 }),
      rec({ call_type: 'peer', cost_usd: null }),
    ])
    const reconciled = reconcileExpandedJobRow(parent, subRows)
    expect(reconciled.calls).toBe(3)
    expect(reconciled.cost_usd).toBeCloseTo(0.3)
    expect(reconciled.priced_calls).toBe(1)
    expect(reconciled.cost_partial).toBe(true)
    expect(reconcileExpandedJobRow(parent, undefined)).toBe(parent)
  })
})

describe('cache hit %, share %, readable job labels, and copy formatter', () => {
  it.each([
    [200, 800, 80],
    [0, 0, 0],
    [0, 500, 100],
    [100, -50, 0],
    [-50, 100, 100],
    [Number.NaN, 100, 100],
    [Number.POSITIVE_INFINITY, Number.POSITIVE_INFINITY, 0],
  ])('computeCacheHitPct(%s, %s) stays in [0, 100] -> %s', (input, read, expected) => {
    const pct = computeCacheHitPct(input, read)
    expect(pct).toBe(expected)
    expect(pct).toBeGreaterThanOrEqual(0)
    expect(pct).toBeLessThanOrEqual(100)
  })

  it.each([
    [0.25, 1.0, 100, 1000, 25],
    [0, 0, 750, 1000, 75],
    [null, null, 250, 1000, 25],
    [0, 0, 0, 0, 0],
    [2.0, 1.0, 0, 0, 100],
    [-0.5, 1.0, 0, 0, 0],
    [Number.NaN, 1.0, 0, 0, 0],
    [Number.POSITIVE_INFINITY, Number.POSITIVE_INFINITY, 250, 1000, 25],
    [null, null, 1500, 1000, 100],
    [null, null, -100, 1000, 0],
    [null, null, Number.NaN, 1000, 0],
  ])('computeSharePct(%s, %s, %s, %s) stays in [0, 100] -> %s', (rc, tc, rt, tt, expected) => {
    const pct = computeSharePct(rc, tc, rt, tt)
    expect(pct).toBe(expected)
    expect(pct).toBeGreaterThanOrEqual(0)
    expect(pct).toBeLessThanOrEqual(100)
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

  it.each([
    { key: 'cost_usd', dir: -1 as const },
    { key: 'cost_usd', dir: 1 as const },
    { key: 'input_tokens', dir: -1 as const },
    { key: 'input_tokens', dir: 1 as const },
    { key: 'calls', dir: 1 as const },
    { key: 'unknown_key', dir: -1 as const },
  ])('satisfies strict weak ordering for $key (dir=$dir) including undefined, null, NaN, and Infinity', ({ key, dir }) => {
    const sampleValues: (number | null | undefined)[] = [
      undefined,
      null,
      Number.NaN,
      Number.NEGATIVE_INFINITY,
      -1,
      0,
      0.05,
      0.5,
      Number.POSITIVE_INFINITY,
    ]
    const items = sampleValues.map((v, i) =>
      row({
        group: `g${i}`,
        cost_usd: v as number | null,
        input_tokens: v as number,
        calls: v as number,
      }),
    )

    for (const a of items) {
      const selfCmp = compareBreakdownRows(a, a, key, dir)
      expect(Number.isNaN(selfCmp)).toBe(false)
      expect(selfCmp).toBe(0)
      for (const b of items) {
        const ab = compareBreakdownRows(a, b, key, dir)
        const ba = compareBreakdownRows(b, a, key, dir)
        expect(Number.isNaN(ab)).toBe(false)
        expect(Math.sign(ab)).toBe(-Math.sign(ba) || 0)
        for (const c of items) {
          const bc = compareBreakdownRows(b, c, key, dir)
          const ac = compareBreakdownRows(a, c, key, dir)
          if (ab < 0 && bc < 0) expect(ac).toBeLessThan(0)
          if (ab === 0 && bc === 0) expect(ac).toBe(0)
        }
      }
    }

    if (key === 'cost_usd' || key === 'input_tokens') {
      const sorted = [...items].sort((a, b) => compareBreakdownRows(a, b, key, dir))
      const tail = sorted.slice(-3).map(r => (key === 'cost_usd' ? r.cost_usd : r.input_tokens))
      expect(tail.every(v => v == null || Number.isNaN(v))).toBe(true)
    }
  })
})

describe('formatCostCell', () => {
  it.each([
    [0, '$0.00'],
    [-0.005, UNAVAILABLE_COST],
    [null, UNAVAILABLE_COST],
    [undefined, UNAVAILABLE_COST],
    [Number.NaN, UNAVAILABLE_COST],
    [Number.POSITIVE_INFINITY, UNAVAILABLE_COST],
    [Number.NEGATIVE_INFINITY, UNAVAILABLE_COST],
  ])('formatCostCell(%s) -> %s', (value, expected) => {
    expect(formatCostCell(value)).toBe(expected)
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
    { name: 'treats a negative stored total as unavailable', summary: { total_cost_usd: -0.5, calls: [{ cost_usd: 0.2 }] }, expected: { value: null, partial: false } },
    { name: 'treats a NaN stored total as unavailable', summary: { total_cost_usd: Number.NaN }, expected: { value: null, partial: false } },
    { name: 'treats an infinite stored total as unavailable', summary: { total_cost_usd: Number.POSITIVE_INFINITY }, expected: { value: null, partial: false } },
    {
      name: 'recomputes from valid calls when stored total includes a negative call price',
      summary: { total_cost_usd: 0.2, cost_partial: false, calls: [{ cost_usd: 0.3 }, { cost_usd: -0.1 }] },
      expected: { value: 0.3, partial: true },
    },
    {
      name: 'treats overflowing call sum as unavailable instead of $0',
      summary: { total_cost_usd: null, calls: [{ cost_usd: Number.MAX_VALUE }, { cost_usd: Number.MAX_VALUE }] },
      expected: { value: null, partial: false },
    },
    {
      name: 'derives a floor and a partial flag from a legacy null total with calls',
      summary: { total_cost_usd: null, calls: [{ cost_usd: 0.4 }, { cost_usd: null }] },
      expected: { value: 0.4, partial: true },
    },
    {
      name: 'ignores negative, NaN, and infinite call costs and flags partial',
      summary: { total_cost_usd: null, calls: [{ cost_usd: 0.4 }, { cost_usd: -0.2 }, { cost_usd: Number.NaN }, { cost_usd: Number.POSITIVE_INFINITY }] },
      expected: { value: 0.4, partial: true },
    },
    {
      name: 'preserves summary cost_partial when deriving from legacy null total',
      summary: { total_cost_usd: null, cost_partial: true, calls: [{ cost_usd: 0.4 }] },
      expected: { value: 0.4, partial: true },
    },
  ])('$name', ({ summary, expected }) => {
    expect(resolveUsageCost(summary)).toEqual(expected)
  })

  it('formats an unavailable figure as unavailable', () => {
    expect(formatResolvedCost(resolveUsageCost(null))).toBe(UNAVAILABLE_COST)
    expect(formatResolvedCost(resolveUsageCost({ total_cost_usd: 0.25 }))).toBe('$0.25')
    expect(formatResolvedCost({ value: Number.NaN, partial: false })).toBe(UNAVAILABLE_COST)
  })
})

describe('lowerBoundSentence', () => {
  it.each([
    // 2 priced of 3 total means ONE call was excluded.
    { name: 'counts the calls that were EXCLUDED, not the ones priced', totalCalls: 3, pricedCalls: 2, contains: '1 of 3 calls had no recorded price' },
    { name: 'handles zero priced calls out of positive total', totalCalls: 3, pricedCalls: 0, contains: '3 of 3 calls had no recorded price' },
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
    { name: 'rejects negative pricedCalls', totalCalls: 5, pricedCalls: -1 },
    { name: 'rejects zero or negative totalCalls', totalCalls: 0, pricedCalls: 0 },
    { name: 'rejects negative totalCalls with smaller negative pricedCalls', totalCalls: -5, pricedCalls: -6 },
    { name: 'rejects NaN inputs', totalCalls: Number.NaN, pricedCalls: 1 },
    { name: 'rejects NaN pricedCalls', totalCalls: 5, pricedCalls: Number.NaN },
    { name: 'rejects infinite inputs', totalCalls: Number.POSITIVE_INFINITY, pricedCalls: 1 },
    { name: 'rejects non-integer call counts', totalCalls: 5.5, pricedCalls: 2 },
    { name: 'rejects non-integer pricedCalls', totalCalls: 5, pricedCalls: 2.5 },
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
  it('counts only calls carrying a valid non-negative finite price', () => {
    expect(
      pricedCallCount({
        total_cost_usd: 1,
        calls: [
          { cost_usd: 0.5 },
          { cost_usd: 0 },
          { cost_usd: null },
          { cost_usd: -0.1 },
          { cost_usd: Number.NaN },
          { cost_usd: Number.POSITIVE_INFINITY },
        ],
      }),
    ).toBe(2)
    expect(pricedCallCount({ total_cost_usd: 1, calls: [] })).toBe(0)
    expect(pricedCallCount(null)).toBe(0)
  })

  it.each([
    { name: 'flags partial summary', usage: { total_cost_usd: 1, cost_partial: true }, expected: true },
    { name: 'flags unpriced call inside numeric total', usage: { total_cost_usd: 1, calls: [{ cost_usd: null }] }, expected: true },
    { name: 'flags negative total_cost_usd', usage: { total_cost_usd: -1 }, expected: true },
    { name: 'flags NaN total_cost_usd', usage: { total_cost_usd: Number.NaN }, expected: true },
    { name: 'flags infinite total_cost_usd', usage: { total_cost_usd: Number.POSITIVE_INFINITY }, expected: true },
    { name: 'flags invalid call cost_usd', usage: { total_cost_usd: 1, calls: [{ cost_usd: Number.NaN }] }, expected: true },
    { name: 'flags null total with empty calls', usage: { total_cost_usd: null, calls: [] }, expected: true },
    { name: 'flags absent summary', usage: null, expected: true },
    { name: 'accepts complete summary with valid calls', usage: { total_cost_usd: 1, cost_partial: false, calls: [{ cost_usd: 1 }] }, expected: false },
    { name: 'accepts legacy null total when all surviving calls are validly priced', usage: { total_cost_usd: null, calls: [{ cost_usd: 0.4 }] }, expected: false },
  ])('isFloorUsage: $name -> $expected', ({ usage, expected }) => {
    expect(isFloorUsage(usage)).toBe(expected)
  })

  it('keeps display resolution separate from strict floor check', () => {
    expect(resolveUsageCost({ total_cost_usd: 1, calls: [{ cost_usd: null }] })).toEqual({ value: 1, partial: false })
    expect(resolveUsageCost(null).value).toBeNull()
  })
})
