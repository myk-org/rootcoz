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

  it('renders "All time" by default and lists the presets when opened', () => {
    const { unmount } = renderFilter()
    expect(screen.getByRole('button', { name: 'Date range filter' })).toBeDefined()
    expect(screen.getByText('All time')).toBeDefined()
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    for (const label of ['Today', 'Last 7 days', 'Last 14 days', 'Last 30 days', 'Last year', 'Custom range…']) {
      expect(screen.getByText(label)).toBeDefined()
    }
    unmount()
  })

  it.each([
    { preset: 'Today', from: '2025-06-15', to: '2025-06-15' },
    { preset: 'Last 7 days', from: '2025-06-08', to: '2025-06-15' },
    { preset: 'All time', initial: { from: '2025-01-01', to: '2025-06-15' }, from: '', to: '' },
  ])('applies the "$preset" preset with a single onChange call', ({ preset, initial, from, to }) => {
    const { props } = renderFilter(initial)
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    fireEvent.click(screen.getByText(preset))
    expect(props.onChange).toHaveBeenCalledOnce()
    expect(props.onChange).toHaveBeenCalledWith(from, to)
  })

  it('uses UTC calendar day for Today preset near day boundary', () => {
    vi.setSystemTime(new Date('2025-06-15T23:30:00Z'))
    const { props } = renderFilter()
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    fireEvent.click(screen.getByText('Today'))
    expect(props.onChange).toHaveBeenCalledWith('2025-06-15', '2025-06-15')
  })

  it('reveals custom date inputs and reports each bound against the other', () => {
    const { props } = renderFilter({ from: '2025-01-01' })
    fireEvent.click(screen.getByRole('button', { name: 'Date range filter' }))
    fireEvent.click(screen.getByText('Custom range…'))
    expect(screen.getByLabelText('Custom from date')).toBeDefined()
    expect(screen.getByLabelText('Custom to date')).toBeDefined()

    fireEvent.change(screen.getByLabelText('Custom from date'), { target: { value: '2025-03-01' } })
    expect(props.onChange).toHaveBeenCalledWith('2025-03-01', '')
    fireEvent.change(screen.getByLabelText('Custom to date'), { target: { value: '2025-04-15' } })
    expect(props.onChange).toHaveBeenCalledWith('2025-01-01', '2025-04-15')
  })

  it('labels the trigger from the active preset and custom ranges', () => {
    const { unmount } = renderFilter()
    expect(screen.getByText('All time')).toBeDefined()
    unmount()
    const second = renderFilter({ from: '2025-06-08', to: '2025-06-15' })
    expect(screen.getByText('Last 7 days')).toBeDefined()
    second.unmount()
    const third = renderFilter({ from: '2025-05-01', to: '2025-05-28' })
    expect(screen.getByText('May 1 – May 28')).toBeDefined()
    third.unmount()
  })
})

describe('formatDateLabel', () => {
  const now2026 = new Date('2026-06-15T12:00:00Z')
  const boundary = new Date('2025-12-31T23:30:00Z')

  it.each([
    // both bounds in the current UTC year omit the year
    ['May 1 – May 28', '2026-05-01', '2026-05-28', now2026],
    ['From May 1', '2026-05-01', '', now2026],
    ['Until May 28', '', '2026-05-28', now2026],
    // prior-year bounds include the year
    ['Jan 1, 2025 – Jan 2, 2025', '2025-01-01', '2025-01-02', now2026],
    ['From Jan 1, 2025', '2025-01-01', '', now2026],
    ['Until Dec 31, 2025', '', '2025-12-31', now2026],
    ['Dec 20, 2025 – Jan 5, 2026', '2025-12-20', '2026-01-05', now2026],
    // UTC year at the year boundary
    ['Dec 1 – Dec 31', '2025-12-01', '2025-12-31', boundary],
    ['Jan 1, 2026 – Jan 5, 2026', '2026-01-01', '2026-01-05', boundary],
    ['Dec 20, 2025 – Jan 5, 2026', '2025-12-20', '2026-01-05', boundary],
    ['All time', '', '', now2026],
    // invalid date strings fall back to the raw text
    ['From not-a-date', 'not-a-date', '', now2026],
    ['Until not-a-date', '', 'not-a-date', now2026],
  ])('labels %s %s..%s as %s', (expected, from, to, now) => {
    expect(formatDateLabel(from, to, now)).toBe(expected)
  })
})
