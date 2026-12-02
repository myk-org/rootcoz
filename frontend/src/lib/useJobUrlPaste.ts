import { useEffect } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { useAuth } from '@/lib/auth'
import { parseJobUrl, type ParsedJobUrl } from '@/lib/jobUrlParser'

export interface PastedJobNavigationState {
  pastedJob: ParsedJobUrl
  pasteId: string
}

const OPEN_DIALOG_SELECTOR =
  '[role="dialog"][data-state="open"], [role="alertdialog"][data-state="open"], dialog[open], [aria-modal="true"]'

const EDITABLE_SELECTOR =
  'input, textarea, select, [contenteditable="true"], [contenteditable=""], [role="textbox"]'

function isEditableElement(node: EventTarget | null | undefined): boolean {
  if (!node) return false
  let el: Element | null = null
  if (node instanceof Element) {
    el = node
  } else if (typeof Node !== 'undefined' && node instanceof Node) {
    el = node.parentElement
  }
  if (!el) return false
  if (
    el instanceof HTMLInputElement ||
    el instanceof HTMLTextAreaElement ||
    el instanceof HTMLSelectElement
  ) {
    return true
  }
  if (el instanceof HTMLElement && el.isContentEditable) {
    return true
  }
  return el.closest(EDITABLE_SELECTOR) !== null
}

/** Return true when a paste targets (or focus sits inside) an editable control. */
export function isEditablePasteTarget(
  target: EventTarget | null,
  activeElement: Element | null = typeof document !== 'undefined' ? document.activeElement : null,
): boolean {
  return isEditableElement(target) || isEditableElement(activeElement)
}

/**
 * Listen for global clipboard pastes of supported Jenkins/Prow build URLs and
 * navigate operators/admins to `/new-analysis` with pre-filled fields (never
 * auto-submitting).
 */
export function useJobUrlPaste(): void {
  const { authenticated, loading, isOperator } = useAuth()
  const navigate = useNavigate()
  const location = useLocation()

  useEffect(() => {
    if (!authenticated || loading || !isOperator) return

    const handlePaste = (event: ClipboardEvent) => {
      if (event.defaultPrevented) return
      if (isEditablePasteTarget(event.target, document.activeElement)) return
      if (document.querySelector(OPEN_DIALOG_SELECTOR) !== null) return

      const text = event.clipboardData?.getData('text/plain')
      if (!text) return

      const parsed = parseJobUrl(text)
      if (!parsed) return

      event.preventDefault()
      navigate('/new-analysis', {
        state: {
          pastedJob: parsed,
          pasteId: crypto.randomUUID(),
        } satisfies PastedJobNavigationState,
        replace: location.pathname === '/new-analysis',
      })
    }

    window.addEventListener('paste', handlePaste)
    return () => window.removeEventListener('paste', handlePaste)
  }, [authenticated, loading, isOperator, location.pathname, navigate])
}
