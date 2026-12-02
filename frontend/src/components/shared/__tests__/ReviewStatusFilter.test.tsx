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

    for (const opt of REVIEW_STATUS_OPTIONS) {
      const option = await screen.findByRole('option', { name: REVIEW_STATUS_LABELS[opt] })
      expect(option).toHaveAccessibleDescription(REVIEW_STATUS_DESCRIPTIONS[opt])
    }

    await userEvent.click(screen.getByRole('option', { name: 'Not reviewed' }))
    expect(onChange).toHaveBeenCalledWith('not_reviewed')
  })

  it('applies active border class when a non-default option is selected', () => {
    render(<ReviewStatusFilter value="not_reviewed" onChange={vi.fn()} />)

    const trigger = screen.getByRole('combobox', { name: 'Review status filter' })
    expect(trigger).toHaveTextContent('Review: Not reviewed')
    expect(trigger).toHaveClass('border-signal-blue')
  })
})
