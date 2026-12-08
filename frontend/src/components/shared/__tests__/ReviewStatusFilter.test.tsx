import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ReviewStatusFilter } from '@/components/shared/ReviewStatusFilter'
import {
  REVIEW_STATUS_DESCRIPTIONS,
  REVIEW_STATUS_LABELS,
  REVIEW_STATUS_OPTIONS,
} from '@/lib/review-status'

// Radix Select opens through pointer capture, which jsdom lacks.
HTMLElement.prototype.hasPointerCapture = () => false
HTMLElement.prototype.setPointerCapture = () => {}
HTMLElement.prototype.releasePointerCapture = () => {}
HTMLElement.prototype.scrollIntoView = () => {}

describe('ReviewStatusFilter', () => {
  it('exposes exact option accessible names and descriptions and notifies on selection', async () => {
    const onChange = vi.fn()
    render(<ReviewStatusFilter value="all" onChange={onChange} />)

    const trigger = screen.getByRole('combobox', { name: 'Review status filter' })
    expect(trigger).toHaveTextContent('Review: All')

    await userEvent.click(trigger)

    const options = await screen.findAllByRole('option')
    expect(options).toHaveLength(6)
    expect(options.map((el) => el.textContent)).toEqual(
      REVIEW_STATUS_OPTIONS.map((opt) => `${REVIEW_STATUS_LABELS[opt]}${REVIEW_STATUS_DESCRIPTIONS[opt]}`),
    )

    for (const opt of REVIEW_STATUS_OPTIONS) {
      const option = await screen.findByRole('option', { name: REVIEW_STATUS_LABELS[opt] })
      expect(option).toHaveAccessibleDescription(REVIEW_STATUS_DESCRIPTIONS[opt])
    }

    await userEvent.click(screen.getByRole('option', { name: 'Partially reviewed' }))
    expect(onChange).toHaveBeenCalledWith('partially_reviewed')
  })

  it.each([
    ['has_unreviewed', 'Has unreviewed'],
    ['not_reviewed', 'Not reviewed'],
    ['partially_reviewed', 'Partially reviewed'],
    ['fully_reviewed', 'Fully reviewed'],
    ['reviewed', 'Reviewed'],
  ] as const)('applies active border class and label when %s is selected', (value, label) => {
    render(<ReviewStatusFilter value={value} onChange={vi.fn()} />)

    const trigger = screen.getByRole('combobox', { name: 'Review status filter' })
    expect(trigger).toHaveTextContent(`Review: ${label}`)
    expect(trigger).toHaveClass('border-signal-blue')
  })
})
