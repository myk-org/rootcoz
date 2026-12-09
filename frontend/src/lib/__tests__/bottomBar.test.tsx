import { useRef } from 'react'
import { cleanup, render } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useRegisterBottomBar } from '@/lib/bottomBar'

function TestBar({ active, height }: { active: boolean; height: number }) {
  const ref = useRef<HTMLDivElement | null>(null)
  useRegisterBottomBar(ref, active)
  return (
    <div
      ref={(el) => {
        ref.current = el
        if (el) {
          vi.spyOn(el, 'getBoundingClientRect').mockReturnValue({
            width: 390,
            height,
            top: 0,
            left: 0,
            bottom: height,
            right: 390,
            x: 0,
            y: 0,
            toJSON: () => ({}),
          })
        }
      }}
    />
  )
}

afterEach(() => {
  cleanup()
  document.documentElement.style.removeProperty('--bottom-bar-offset')
})

describe('useRegisterBottomBar', () => {
  it('sets --bottom-bar-offset to the tallest active bar height and clears it on unmount', () => {
    const first = render(<TestBar active height={72} />)
    expect(document.documentElement.style.getPropertyValue('--bottom-bar-offset')).toBe('72px')

    // A taller concurrent bar wins; unmounting it falls back to the remaining bar.
    const second = render(<TestBar active height={116} />)
    expect(document.documentElement.style.getPropertyValue('--bottom-bar-offset')).toBe('116px')

    second.unmount()
    expect(document.documentElement.style.getPropertyValue('--bottom-bar-offset')).toBe('72px')

    first.unmount()
    expect(document.documentElement.style.getPropertyValue('--bottom-bar-offset')).toBe('')
  })

  it('clears --bottom-bar-offset when active flips to false', () => {
    const { rerender } = render(<TestBar active height={88} />)
    expect(document.documentElement.style.getPropertyValue('--bottom-bar-offset')).toBe('88px')

    rerender(<TestBar active={false} height={88} />)
    expect(document.documentElement.style.getPropertyValue('--bottom-bar-offset')).toBe('')
  })
})
