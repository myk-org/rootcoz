import { useEffect, type RefObject } from 'react'

const BOTTOM_BAR_OFFSET_VAR = '--bottom-bar-offset'
const activeBarHeights = new Map<symbol, number>()

function syncBottomBarOffset(): void {
  if (typeof document === 'undefined') return
  let maxHeight = 0
  for (const height of activeBarHeights.values()) {
    if (height > maxHeight) maxHeight = height
  }
  if (maxHeight > 0) {
    document.documentElement.style.setProperty(
      BOTTOM_BAR_OFFSET_VAR,
      `${Math.ceil(maxHeight)}px`,
    )
  } else {
    document.documentElement.style.removeProperty(BOTTOM_BAR_OFFSET_VAR)
  }
}

/**
 * Publish a fixed bottom bar's live height into `--bottom-bar-offset` so
 * floating bottom-right controls (such as the Support Chat launcher) lift
 * cleanly above it on every viewport width without overlapping its actions.
 */
export function useRegisterBottomBar(
  ref: RefObject<HTMLElement | null>,
  active: boolean,
): void {
  useEffect(() => {
    if (!active) return
    const el = ref.current
    if (!el) return

    const token = Symbol('bottom-bar')
    const measure = () => {
      const rect = el.getBoundingClientRect()
      const height = rect.height || el.offsetHeight || 0
      activeBarHeights.set(token, height)
      syncBottomBarOffset()
    }

    measure()
    const observer =
      typeof ResizeObserver !== 'undefined' ? new ResizeObserver(measure) : null
    observer?.observe(el)
    window.addEventListener('resize', measure)

    return () => {
      observer?.disconnect()
      window.removeEventListener('resize', measure)
      activeBarHeights.delete(token)
      syncBottomBarOffset()
    }
  }, [ref, active])
}
