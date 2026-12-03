import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { greenwavePushState } from '../greenwavePushState'
import { GreenwavePushResultView } from '../GreenwavePushResultView'

describe('greenwavePushState', () => {
  it('returns null when neither result nor error is present', () => {
    expect(greenwavePushState(null, null)).toBeNull()
  })

  it('returns failure on error string or result.success=false', () => {
    expect(greenwavePushState(null, 'boom')).toEqual({
      outcome: 'failure',
      title: 'Failed to submit waiver to Greenwave.',
    })
    expect(greenwavePushState({ success: false, message: 'bad', waived: 0 }, null)).toEqual({
      outcome: 'failure',
      title: 'Failed to submit waiver to Greenwave.',
    })
  })

  it('returns success when result.success=true and waived > 0', () => {
    expect(greenwavePushState({ success: true, message: 'ok', waived: 1 }, null)).toEqual({
      outcome: 'success',
      title: 'Submitted waiver to Greenwave.',
    })
  })

  it('returns noop when result.success=true and waived is 0 or absent', () => {
    expect(greenwavePushState({ success: true, message: 'none', waived: 0 }, null)).toEqual({
      outcome: 'noop',
      title: 'No waiver was submitted to Greenwave.',
    })
    expect(greenwavePushState({ success: true, message: 'none' }, null)).toEqual({
      outcome: 'noop',
      title: 'No waiver was submitted to Greenwave.',
    })
  })
})

describe('GreenwavePushResultView', () => {
  it('renders waived count, waiver IDs, and message without Pushed/Skipped', () => {
    render(
      <GreenwavePushResultView
        result={{
          success: true,
          message: 'Waiver created',
          waived: 1,
          pushed: 0,
          skipped: 0,
          details: { waiver_ids: [555, 556] },
        }}
        error={null}
      />,
    )

    expect(screen.getByText('Submitted waiver to Greenwave.')).toBeDefined()
    expect(screen.getByText('Waived: 1')).toBeDefined()
    expect(screen.getByText('Waiver IDs: 555, 556')).toBeDefined()
    expect(screen.getByText('Waiver created')).toBeDefined()
    expect(screen.queryByText(/Pushed:/i)).toBeNull()
    expect(screen.queryByText(/Skipped:/i)).toBeNull()
  })

  it('renders result errors when present', () => {
    render(
      <GreenwavePushResultView
        result={{
          success: false,
          message: 'WaiverDB rejected request',
          waived: 0,
          errors: ['invalid subject_identifier'],
        }}
        error={null}
      />,
    )

    expect(screen.getByText('Failed to submit waiver to Greenwave.')).toBeDefined()
    expect(screen.getByRole('alert')).toHaveTextContent('invalid subject_identifier')
  })

  it('renders network/HTTP error alert', () => {
    render(<GreenwavePushResultView result={null} error="422: missing field" />)

    expect(screen.getByText('Failed to submit waiver to Greenwave.')).toBeDefined()
    expect(screen.getByRole('alert')).toHaveTextContent('422: missing field')
  })
})
