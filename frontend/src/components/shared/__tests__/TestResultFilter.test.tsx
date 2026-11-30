import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { TestResultFilter } from '@/components/shared/TestResultFilter'
import { TEST_RESULT_DESCRIPTIONS, TEST_RESULT_LABELS, TEST_RESULT_OPTIONS } from '@/lib/test-result'

// Radix Select opens through pointer capture, which jsdom lacks.
HTMLElement.prototype.hasPointerCapture = () => false
HTMLElement.prototype.setPointerCapture = () => {}
HTMLElement.prototype.releasePointerCapture = () => {}
HTMLElement.prototype.scrollIntoView = () => {}

describe('TestResultFilter', () => {
  it('exposes exact option accessible names and descriptions while stabilizing trigger width', async () => {
    const onChange = vi.fn()
    render(<TestResultFilter value="all" onChange={onChange} />)

    const trigger = screen.getByRole('combobox', { name: 'Test result filter' })
    expect(trigger).toHaveTextContent('Results: All')
    expect(trigger).toHaveClass('sm:min-w-[11.5rem]')

    await userEvent.click(trigger)

    for (const opt of TEST_RESULT_OPTIONS) {
      const option = await screen.findByRole('option', { name: TEST_RESULT_LABELS[opt] })
      expect(option).toHaveAccessibleDescription(TEST_RESULT_DESCRIPTIONS[opt])
    }

    await userEvent.click(screen.getByRole('option', { name: 'Passed' }))
    expect(onChange).toHaveBeenCalledWith('passed')
  })

  it('retains active border and min-width class when a non-default option is selected', () => {
    render(<TestResultFilter value="no_failures" onChange={vi.fn()} />)

    const trigger = screen.getByRole('combobox', { name: 'Test result filter' })
    expect(trigger).toHaveTextContent('Results: No failures')
    expect(trigger).toHaveClass('border-signal-blue')
    expect(trigger).toHaveClass('sm:min-w-[11.5rem]')
  })
})
