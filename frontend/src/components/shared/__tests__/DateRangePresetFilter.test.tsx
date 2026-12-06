import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { DateRangePresetFilter } from '../DateRangePresetFilter'
import { formatDateLabel } from '@/lib/dateRange'
import type { ComponentProps } from 'react'

function renderFilter(overrides: Partial<ComponentProps<typeof DateRangePresetFilter>> = {}) {
  const props = {
    from: '',
    to: '',
    onChange: vi.fn(),
    ...overrides,
  }
  const result = render(<DateRangePresetFilter {...props} />)
  return { ...result, props }
}

describe('DateRangePresetFilter', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2025-06-15T12:00:00Z'))
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('renders trigger button with "All time" by default', () => {
    renderFilter()
    expect(screen.getByRole('button', { name: 'Date range filter' })).toBeDefined()
    expect(screen.getByText('All time')).toBeDefined()
  })

  it('shows preset options when opened', () => {
    renderFilter()
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    expect(screen.getByText('Today')).toBeDefined()
    expect(screen.getByText('Last 7 days')).toBeDefined()
    expect(screen.getByText('Last 14 days')).toBeDefined()
    expect(screen.getByText('Last 30 days')).toBeDefined()
    expect(screen.getByText('Last year')).toBeDefined()
    expect(screen.getByText('Custom range…')).toBeDefined()
  })

  it('applies "Today" preset with from === to === today', () => {
    const { props } = renderFilter()
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    fireEvent.click(screen.getByText('Today'))
    expect(props.onChange).toHaveBeenCalledOnce()
    expect(props.onChange).toHaveBeenCalledWith('2025-06-15', '2025-06-15')
  })

  it('shows "Today" label when from and to both equal today', () => {
    renderFilter({ from: '2025-06-15', to: '2025-06-15' })
    expect(screen.getByText('Today')).toBeDefined()
  })

  it('uses UTC calendar day for Today preset near day boundary', () => {
    vi.setSystemTime(new Date('2025-06-15T23:30:00Z'))
    const { props } = renderFilter()
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    fireEvent.click(screen.getByText('Today'))
    expect(props.onChange).toHaveBeenCalledWith('2025-06-15', '2025-06-15')
  })

  it('applies "Last 7 days" preset with single onChange call', () => {
    const { props } = renderFilter()
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    fireEvent.click(screen.getByText('Last 7 days'))
    expect(props.onChange).toHaveBeenCalledOnce()
    expect(props.onChange).toHaveBeenCalledWith('2025-06-08', '2025-06-15')
  })

  it('applies "All time" preset (clears both dates in single call)', () => {
    const { props } = renderFilter({ from: '2025-01-01', to: '2025-06-15' })
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    fireEvent.click(screen.getByText('All time'))
    expect(props.onChange).toHaveBeenCalledOnce()
    expect(props.onChange).toHaveBeenCalledWith('', '')
  })

  it('shows "Last 7 days" label when matching preset is active', () => {
    renderFilter({ from: '2025-06-08', to: '2025-06-15' })
    expect(screen.getByText('Last 7 days')).toBeDefined()
  })

  it('shows custom date label for non-preset range', () => {
    renderFilter({ from: '2025-05-01', to: '2025-05-28' })
    expect(screen.getByText('May 1 – May 28')).toBeDefined()
  })

  it('reveals custom date inputs when "Custom range…" is clicked', () => {
    renderFilter()
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    fireEvent.click(screen.getByText('Custom range…'))
    expect(screen.getByLabelText('Custom from date')).toBeDefined()
    expect(screen.getByLabelText('Custom to date')).toBeDefined()
  })

  it('calls onChange with new from and existing to when custom from changes', () => {
    const { props } = renderFilter()
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    fireEvent.click(screen.getByText('Custom range…'))
    fireEvent.change(screen.getByLabelText('Custom from date'), { target: { value: '2025-03-01' } })
    expect(props.onChange).toHaveBeenCalledWith('2025-03-01', '')
  })

  it('calls onChange with existing from and new to when custom to changes', () => {
    const { props } = renderFilter({ from: '2025-01-01' })
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    fireEvent.click(screen.getByText('Custom range…'))
    fireEvent.change(screen.getByLabelText('Custom to date'), { target: { value: '2025-04-15' } })
    expect(props.onChange).toHaveBeenCalledWith('2025-01-01', '2025-04-15')
  })

  it('shows "From" label when only from is set', () => {
    renderFilter({ from: '2025-03-01' })
    expect(screen.getByText('From Mar 1')).toBeDefined()
  })

  it('shows "Until" label when only to is set', () => {
    renderFilter({ to: '2025-05-28' })
    expect(screen.getByText('Until May 28')).toBeDefined()
  })

  it('includes year in button label for prior-year custom range', () => {
    renderFilter({ from: '2024-01-01', to: '2024-01-02' })
    expect(screen.getByText('Jan 1, 2024 – Jan 2, 2024')).toBeDefined()
  })

  it('includes year in button label for cross-year custom range', () => {
    renderFilter({ from: '2024-12-20', to: '2025-01-05' })
    expect(screen.getByText('Dec 20, 2024 – Jan 5, 2025')).toBeDefined()
  })

  it('includes year when single bound is in a prior year', () => {
    renderFilter({ from: '2024-01-01' })
    expect(screen.getByText('From Jan 1, 2024')).toBeDefined()
  })

  it('includes year when upper bound alone is in a prior year', () => {
    renderFilter({ to: '2024-12-31' })
    expect(screen.getByText('Until Dec 31, 2024')).toBeDefined()
  })
})

describe('formatDateLabel', () => {
  const now2026 = new Date('2026-06-15T12:00:00Z')

  it('omits year when both bounds are in the current UTC year', () => {
    expect(formatDateLabel('2026-05-01', '2026-05-28', now2026)).toBe('May 1 – May 28')
    expect(formatDateLabel('2026-05-01', '', now2026)).toBe('From May 1')
    expect(formatDateLabel('', '2026-05-28', now2026)).toBe('Until May 28')
  })

  it('includes year for prior-year double and single bounds', () => {
    expect(formatDateLabel('2025-01-01', '2025-01-02', now2026)).toBe('Jan 1, 2025 – Jan 2, 2025')
    expect(formatDateLabel('2025-01-01', '', now2026)).toBe('From Jan 1, 2025')
    expect(formatDateLabel('', '2025-12-31', now2026)).toBe('Until Dec 31, 2025')
  })

  it('includes year on both bounds for cross-year ranges', () => {
    expect(formatDateLabel('2025-12-20', '2026-01-05', now2026)).toBe('Dec 20, 2025 – Jan 5, 2026')
  })

  it('uses UTC year at the year boundary (2025-12-31T23:30:00Z)', () => {
    const boundary = new Date('2025-12-31T23:30:00Z')
    expect(formatDateLabel('2025-12-01', '2025-12-31', boundary)).toBe('Dec 1 – Dec 31')
    expect(formatDateLabel('2026-01-01', '2026-01-05', boundary)).toBe('Jan 1, 2026 – Jan 5, 2026')
    expect(formatDateLabel('2025-12-20', '2026-01-05', boundary)).toBe('Dec 20, 2025 – Jan 5, 2026')
  })

  it('returns "All time" when both bounds are empty', () => {
    expect(formatDateLabel('', '', now2026)).toBe('All time')
  })

  it('falls back safely for invalid date strings', () => {
    expect(formatDateLabel('not-a-date', '', now2026)).toBe('From not-a-date')
    expect(formatDateLabel('', 'not-a-date', now2026)).toBe('Until not-a-date')
  })
})
