import { formatCostCell, isPartial, isValidCost, nonNegativeFinite, sumValidCosts } from '@/lib/usageCost'
import { resolveBuildDisplayId } from '@/lib/utils'

export interface BreakdownRow {
  group: string
  calls: number
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
  cache_hit_pct: number
  share_pct: number
  /** Floor of the group's spend: unpriced calls count as $0, so a total is
   *  always shown. `priced_calls` below `calls` means it is incomplete. */
  cost_usd: number | null
  /** Calls with a recorded price; fewer than `calls` means `cost_usd` is a floor. */
  priced_calls: number
  /** True when any call's recorded cost covers only some turns. */
  cost_partial: boolean
  avg_duration_ms: number
  job_name?: string
  build_number?: number
  build_id?: string
}

export interface JobUsageRecord {
  call_type: string
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
  cost_usd: number | null
  /** Raw endpoint value: SQLite stores 0/1, the aggregates report a boolean. */
  cost_partial?: boolean | number
  duration_ms: number
}

function clampPct(pct: number): number {
  if (!Number.isFinite(pct) || pct <= 0) return 0
  return Math.min(100, pct)
}

function computeRatioPct(
  numerator: number | null | undefined,
  denominator: number | null | undefined,
): number {
  const safeDenom = nonNegativeFinite(denominator)
  if (safeDenom <= 0) return 0
  const safeNum = nonNegativeFinite(numerator)
  return clampPct(Math.round((safeNum / safeDenom) * 1000) / 10)
}

/** Cache hit percentage: cache_read / (input + cache_read) * 100, rounded to 1 decimal. */
export function computeCacheHitPct(inputTokens: number, cacheReadTokens: number): number {
  const input = nonNegativeFinite(inputTokens)
  const read = nonNegativeFinite(cacheReadTokens)
  return computeRatioPct(read, input + read)
}

/** Share percentage: cost-based when totalCost > 0, else 4-component token fallback. */
export function computeSharePct(
  rowCost: number | null,
  totalCost: number | null,
  rowTokens: number,
  totalTokens: number,
): number {
  if (nonNegativeFinite(totalCost) > 0) {
    return computeRatioPct(rowCost, totalCost)
  }
  return computeRatioPct(rowTokens, totalTokens)
}

/** Format a job breakdown row with CI-agnostic build display id, falling back to job UUID. */
export function formatJobUsageLabel(row: {
  group: string
  job_name?: string
  build_number?: number
  build_id?: string
}): string {
  if (row.job_name) {
    const displayId = resolveBuildDisplayId(row)
    return displayId ? `${row.job_name} #${displayId}` : row.job_name
  }
  return row.group
}

/** Format a breakdown list into plain-text lines for clipboard copy. */
export function formatBreakdownCopyText(
  title: string,
  rows: BreakdownRow[],
  labelFn: (row: BreakdownRow) => string = (r) => r.group,
): string {
  const lines = [title]
  for (const row of rows) {
    lines.push(
      `${labelFn(row)}: ${row.calls.toLocaleString()} calls · ${formatCostCell(row.cost_usd)} · ${row.share_pct.toFixed(1)}% share · ${row.cache_hit_pct.toFixed(1)}% cache hit`,
    )
  }
  return lines.join('\n')
}

/** Aggregate a job's per-call records by call type for the expanded job row.
 *
 *  An unpriced call counts as $0 and is tracked in the row's `priced_calls`, so
 *  the group total is always a number. `cost_partial` marks a total that
 *  excluded an unpriced call, keeping a floor from reading as a complete sum. */
export function aggregateJobCallTypes(records: JobUsageRecord[]): BreakdownRow[] {
  const byType = new Map<string, BreakdownRow>()
  const durationCounts = new Map<string, number>()
  for (const r of records) {
    const key = r.call_type || 'unknown'
    const existing = byType.get(key) || {
      group: key,
      calls: 0,
      input_tokens: 0,
      output_tokens: 0,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
      cache_hit_pct: 0,
      share_pct: 0,
      cost_usd: 0 as number | null,
      priced_calls: 0,
      cost_partial: false,
      avg_duration_ms: 0,
    }
    existing.calls += 1
    existing.input_tokens += nonNegativeFinite(r.input_tokens)
    existing.output_tokens += nonNegativeFinite(r.output_tokens)
    existing.cache_read_tokens += nonNegativeFinite(r.cache_read_tokens)
    existing.cache_write_tokens += nonNegativeFinite(r.cache_write_tokens)
    // Unpriced or invalid-cost calls contribute $0 but stay out of priced_calls,
    // so the total reads as a floor rather than a complete spend.
    if (isValidCost(r.cost_usd)) {
      if (existing.cost_usd != null) {
        const nextCost = existing.cost_usd + r.cost_usd
        existing.cost_usd = Number.isFinite(nextCost) ? nextCost : null
      }
      existing.priced_calls += 1
    } else {
      existing.cost_partial = true
    }
    existing.cost_partial = existing.cost_partial || isPartial(r.cost_partial)
    if (r.duration_ms != null && Number.isFinite(r.duration_ms) && r.duration_ms >= 0) {
      existing.avg_duration_ms += r.duration_ms
      durationCounts.set(key, (durationCounts.get(key) ?? 0) + 1)
    }
    byType.set(key, existing)
  }

  const rows = [...byType.values()]
  const totalCost = rows.some(row => row.cost_usd == null) ? null : sumValidCosts(rows)
  const totalTokens = rows.reduce(
    (sum, row) =>
      sum + row.input_tokens + row.output_tokens + row.cache_read_tokens + row.cache_write_tokens,
    0,
  )

  return rows.map((row) => {
    const rowTokens =
      row.input_tokens + row.output_tokens + row.cache_read_tokens + row.cache_write_tokens
    const durationCount = durationCounts.get(row.group) ?? 0
    const avgDuration =
      durationCount > 0 && Number.isFinite(row.avg_duration_ms)
        ? row.avg_duration_ms / durationCount
        : 0
    return {
      ...row,
      cache_hit_pct: computeCacheHitPct(row.input_tokens, row.cache_read_tokens),
      share_pct: computeSharePct(row.cost_usd, totalCost, rowTokens, totalTokens),
      avg_duration_ms: avgDuration,
    }
  })
}

/** Reconcile an expanded job row's cost disclosure with its loaded call-type breakdown
 *  so the parent row and expanded sub-rows always agree on valid spend and partialness. */
export function reconcileExpandedJobRow(
  row: BreakdownRow,
  subRows: BreakdownRow[] | undefined,
): BreakdownRow {
  if (!subRows || subRows.length === 0) return row
  const hasOverflow = subRows.some(sub => sub.cost_usd == null)
  const costUsd = hasOverflow ? null : sumValidCosts(subRows)
  const calls = subRows.reduce((sum, sub) => sum + sub.calls, 0)
  const pricedCalls = subRows.reduce((sum, sub) => sum + sub.priced_calls, 0)
  const costPartial = hasOverflow || subRows.some(sub => sub.cost_partial)
  return {
    ...row,
    calls,
    cost_usd: costUsd,
    priced_calls: pricedCalls,
    cost_partial: costPartial,
  }
}

const NUMERIC_SORT_KEYS = new Set([
  'calls',
  'input_tokens',
  'output_tokens',
  'cache_read_tokens',
  'cache_write_tokens',
  'cache_hit_pct',
  'share_pct',
  'avg_duration_ms',
  'cost_usd',
])

/** Sort breakdown rows. Missing/NaN values always sort last: an unavailable value
 *  is not zero, and flipping that placement by direction would put them first in
 *  the default descending view. */
export function compareBreakdownRows(
  a: BreakdownRow,
  b: BreakdownRow,
  sortKey: string,
  dir: 1 | -1,
): number {
  if (!NUMERIC_SORT_KEYS.has(sortKey)) return 0
  const va = extractNumericSortValue(a, sortKey)
  const vb = extractNumericSortValue(b, sortKey)
  const aMissing = va == null || Number.isNaN(va)
  const bMissing = vb == null || Number.isNaN(vb)
  if (aMissing || bMissing) {
    return (aMissing ? 1 : 0) - (bMissing ? 1 : 0)
  }
  if (va === vb) return 0
  return (va < vb ? -1 : 1) * dir
}

function extractNumericSortValue(row: BreakdownRow, key: string): number | null | undefined {
  switch (key) {
    case 'calls': return row.calls
    case 'input_tokens': return row.input_tokens
    case 'output_tokens': return row.output_tokens
    case 'cache_read_tokens': return row.cache_read_tokens
    case 'cache_write_tokens': return row.cache_write_tokens
    case 'cache_hit_pct': return row.cache_hit_pct
    case 'share_pct': return row.share_pct
    case 'avg_duration_ms': return row.avg_duration_ms
    case 'cost_usd': return row.cost_usd
    default: return undefined
  }
}
