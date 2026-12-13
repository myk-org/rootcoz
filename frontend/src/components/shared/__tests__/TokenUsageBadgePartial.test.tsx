import { describe, expect, it } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { vi } from 'vitest'
import { TokenUsageBadge } from '../TokenUsageBadge'
import { CostCell } from '@/components/shared/TokenUsageCostCell'
import { TooltipProvider } from '@/components/ui/tooltip'
import type { TokenUsageSummary } from '@/types'

const usage = (over: Partial<TokenUsageSummary> = {}): TokenUsageSummary => ({
  total_input_tokens: 100,
  total_output_tokens: 50,
  total_cache_read_tokens: 0,
  total_cache_write_tokens: 0,
  total_tokens: 150,
  total_cost_usd: 0.25,
  total_duration_ms: 1000,
  total_calls: 1,
  calls: [],
  ...over,
})

const pricedCall = (cost_usd: number | null) => ({
  call_type: 'primary', provider: 'openrouter', model: 'm',
  input_tokens: 0, output_tokens: 0, total_tokens: 0,
  cache_read_tokens: 0, cache_write_tokens: 0,
  cost_usd, cost_partial: false, success: true, duration_ms: 1,
  credential_source: 'user',
})

const renderBadge = (summary: TokenUsageSummary) =>
  render(<TooltipProvider><TokenUsageBadge usage={summary} /></TooltipProvider>)

describe('TokenUsageBadge partial cost', () => {
  it.each([
    {
      name: 'marks a numeric cost that is only a lower bound',
      over: { cost_partial: true },
      expectText: '$0.25+',
    },
    {
      // A legacy summary has no recorded total. It is not free, and there is
      // no floor to disclose — rendering `$0.00` here would reintroduce the
      // exact "unavailable reads as free" bug this reporting removed.
      name: 'shows an unavailable cost as unavailable, not as a free $0',
      over: { total_cost_usd: null, cost_partial: true },
      expectText: 'Unavailable',
      rejectText: '$0.00',
    },
    {
      // Same legacy null, but the per-call records survive — the spend is provable.
      name: 'derives a floor from a legacy null total when the calls support one',
      over: {
        total_cost_usd: null,
        cost_partial: false,
        calls: [pricedCall(0.4), pricedCall(null)] as TokenUsageSummary['calls'],
      },
      expectText: '$0.40',
      expectPlus: true,
    },
    {
      name: 'shows no marker for a complete cost',
      over: { cost_partial: false },
      expectText: '$0.25',
      rejectPlus: true,
    },
    {
      // pi-sidecar reports cost_usd 0 with cost_partial false for a free model
      name: 'shows a genuine free-model zero as a complete $0.00',
      over: { total_cost_usd: 0, cost_partial: false },
      expectText: '$0.00',
      rejectPlus: true,
    },
  ])('$name', ({ over, expectText, expectPlus, rejectText, rejectPlus }) => {
    renderBadge(usage(over))
    const badge = screen.getByText(/100 in \/ 50 out/)
    expect(badge).toHaveTextContent(expectText)
    if (expectPlus) expect(badge).toHaveTextContent('+')
    if (rejectPlus) expect(badge.textContent).not.toContain('+')
    if (rejectText) expect(badge.textContent).not.toContain(rejectText)
  })

  it('counts invalid non-null call prices as excluded in the lower-bound tooltip', async () => {
    renderBadge(usage({
      total_cost_usd: 0.2,
      cost_partial: false,
      calls: [pricedCall(0.3), pricedCall(-0.1), pricedCall(null)] as TokenUsageSummary['calls'],
    }))
    const trigger = screen.getByText(/100 in \/ 50 out/)
    expect(trigger).toHaveTextContent('$0.30+')
    fireEvent.focus(trigger)
    expect((await screen.findAllByText(/2 of 3 calls had no recorded price/)).length).toBeGreaterThan(0)
  })
})

describe('CostCell lower-bound marker', () => {
  const renderCell = (cost: number | null, partial: boolean | number, priced?: number, total?: number) =>
    render(
      <TooltipProvider>
        <CostCell cost={cost} partial={partial} pricedCalls={priced} totalCalls={total} />
      </TooltipProvider>,
    )

  it.each([
    { name: 'marks a numeric partial cost as a lower bound', cost: 0.10, partial: true, marker: true, text: '$0.10' },
    { name: 'accepts the integer flag SQLite returns', cost: 0.10, partial: 1, marker: true },
    {
      name: 'renders an unavailable cost as unavailable, with no floor to mark',
      cost: null, partial: true, priced: 1, total: 3, marker: false, text: 'Unavailable',
    },
    {
      name: 'renders a negative cost as unavailable, with no floor to mark',
      cost: -0.5, partial: true, priced: 1, total: 3, marker: false, text: 'Unavailable',
    },
    { name: 'shows no marker for a complete numeric cost', cost: 0.10, partial: false, marker: false },
  ])('$name', ({ cost, partial, priced, total, marker, text }) => {
    renderCell(cost, partial, priced, total)
    expect(!!screen.queryByRole('button', { name: /lower bound/i })).toBe(marker)
    if (text) expect(screen.getByText(text)).toBeInTheDocument()
  })

  it.each([
    // 3 calls, 2 priced — the ONE unpriced call is what was excluded.
    { priced: 2, total: 3, excluded: '1 of 3 calls had no recorded price' },
    // The real shape of the regression: 339 of 351 calls priced.
    { priced: 339, total: 351, excluded: '12 of 351 calls had no recorded price', reject: '339 of 351 calls had no recorded price' },
  ])('explains how many calls were excluded from the floor (priced $priced of $total)', async ({ priced, total, excluded, reject }) => {
    renderCell(0.25, true, priced, total)
    fireEvent.focus(screen.getByRole('button', { name: /lower bound/i }))
    expect((await screen.findAllByText(new RegExp(excluded))).length).toBeGreaterThan(0)
    if (reject) expect(screen.queryByText(reject)).toBeNull()
  })
})

describe('CostCell inside a clickable job row', () => {
  it('does not toggle the surrounding row when the explanation is clicked', () => {
    const onRowClick = vi.fn()
    render(
      <TooltipProvider>
        <table><tbody>
          <tr onClick={onRowClick}>
            <td><CostCell cost={0.10} partial /></td>
          </tr>
        </tbody></table>
      </TooltipProvider>,
    )
    fireEvent.click(screen.getByRole('button', { name: /lower bound/i }))
    expect(onRowClick).not.toHaveBeenCalled()
  })
})
