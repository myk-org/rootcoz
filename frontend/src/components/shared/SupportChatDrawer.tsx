import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent as ReactKeyboardEvent, type PointerEvent as ReactPointerEvent } from 'react'
import { Link } from 'react-router-dom'
import { AlertTriangle, LifeBuoy, Settings2, X } from 'lucide-react'
import { ChatUI, type ChatMessage } from '@/components/shared/ChatUI'
import { SupportProposalCard } from '@/components/shared/SupportProposalCard'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import type { SupportChatConfig, SupportChatProposal } from '@/types'

const LS_WIDTH_KEY = 'rootcoz-support-chat-width'
const DEFAULT_WIDTH = 440
const MIN_WIDTH = 320
const KEYBOARD_RESIZE_STEP = 24
// Match Tailwind's `md:` breakpoint (`48rem`) so browser default font-size
// scaling keeps JS focus trapping aligned with the CSS full-screen sheet.
const DESKTOP_MEDIA_QUERY = '(min-width: 48rem)'
const MOBILE_FALLBACK_BREAKPOINT_PX = 768
const FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'

function isMobileViewport(): boolean {
  if (typeof window === 'undefined') return false
  if (typeof window.matchMedia === 'function') {
    return !window.matchMedia(DESKTOP_MEDIA_QUERY).matches
  }
  return window.innerWidth < MOBILE_FALLBACK_BREAKPOINT_PX
}

function getMaxWidth(): number {
  const viewportWidth = typeof window !== 'undefined' ? window.innerWidth : 1280
  return Math.max(DEFAULT_WIDTH, Math.floor(viewportWidth * 0.75))
}

function clampWidth(value: number, maxWidth: number): number {
  return Math.max(MIN_WIDTH, Math.min(maxWidth, Math.round(value)))
}

function readPersistedWidth(maxWidth: number): number {
  try {
    const saved = localStorage.getItem(LS_WIDTH_KEY)
    if (saved === null || saved.trim() === '') return DEFAULT_WIDTH
    const parsed = Number(saved)
    return Number.isFinite(parsed) ? clampWidth(parsed, maxWidth) : DEFAULT_WIDTH
  } catch {
    return DEFAULT_WIDTH
  }
}

function persistWidth(width: number): void {
  try {
    localStorage.setItem(LS_WIDTH_KEY, String(width))
  } catch {
    /* storage unavailable */
  }
}

export interface SupportChatDrawerProps {
  config: SupportChatConfig
  onClose: () => void
  onConfigUpdated?: (config: SupportChatConfig) => void
}

function isSupportChatConfig(value: unknown): value is SupportChatConfig {
  if (!value || typeof value !== 'object') return false
  const obj = value as Record<string, unknown>
  return typeof obj.enabled === 'boolean' && typeof obj.allow_writes === 'boolean'
}

export function SupportChatDrawer({ config, onClose, onConfigUpdated }: SupportChatDrawerProps) {
  const [liveConfig, setLiveConfig] = useState<SupportChatConfig>(config)
  const [activeSession, setActiveSession] = useState<{
    ai_provider: string
    ai_model: string
    thinking_level?: string
  } | null>(null)
  const [proposals, setProposals] = useState<SupportChatProposal[]>([])
  const [renderedMessageIds, setRenderedMessageIds] = useState<Set<number>>(() => new Set())
  const [maxWidth, setMaxWidth] = useState<number>(() => getMaxWidth())
  const [width, setWidth] = useState<number>(() => readPersistedWidth(getMaxWidth()))
  const [isMobile, setIsMobile] = useState<boolean>(() => isMobileViewport())
  const [isDragging, setIsDragging] = useState(false)

  const panelRef = useRef<HTMLElement | null>(null)
  const closeButtonRef = useRef<HTMLButtonElement | null>(null)
  const widthRef = useRef(width)
  const maxWidthRef = useRef(maxWidth)
  const activePointerId = useRef<number | null>(null)
  const dragStartX = useRef(0)
  const dragStartWidth = useRef(width)

  useEffect(() => {
    widthRef.current = width
  }, [width])

  useEffect(() => {
    maxWidthRef.current = maxWidth
  }, [maxWidth])

  // Move keyboard focus into the panel on open so unmounting the launcher
  // never strands focus on document.body.
  useEffect(() => {
    if (closeButtonRef.current) {
      closeButtonRef.current.focus()
    } else {
      panelRef.current?.focus()
    }
  }, [])

  // Re-clamp width whenever the viewport resizes so the drawer never overflows,
  // and keep mobile/desktop modal state aligned with the `48rem` media query.
  useEffect(() => {
    const handleResize = () => {
      const nextMax = getMaxWidth()
      maxWidthRef.current = nextMax
      setMaxWidth(nextMax)
      setIsMobile(isMobileViewport())
      setWidth(prev => {
        const clamped = clampWidth(prev, nextMax)
        widthRef.current = clamped
        return clamped
      })
    }
    const mediaQuery =
      typeof window.matchMedia === 'function'
        ? window.matchMedia(DESKTOP_MEDIA_QUERY)
        : null
    window.addEventListener('resize', handleResize)
    mediaQuery?.addEventListener('change', handleResize)
    return () => {
      window.removeEventListener('resize', handleResize)
      mediaQuery?.removeEventListener('change', handleResize)
    }
  }, [])

  const applyWidth = useCallback((nextWidth: number, persist: boolean) => {
    const clamped = clampWidth(nextWidth, maxWidthRef.current)
    widthRef.current = clamped
    setWidth(clamped)
    if (persist) {
      persistWidth(clamped)
    }
  }, [])

  const resetWidth = useCallback(() => {
    applyWidth(DEFAULT_WIDTH, true)
  }, [applyWidth])

  const handleResizePointerDown = useCallback((e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0 || activePointerId.current !== null) return
    e.preventDefault()
    activePointerId.current = typeof e.pointerId === 'number' ? e.pointerId : null
    dragStartX.current = e.clientX
    dragStartWidth.current = widthRef.current
    setIsDragging(true)
  }, [])

  useEffect(() => {
    if (!isDragging) return

    const prevCursor = document.body.style.cursor
    const prevUserSelect = document.body.style.userSelect
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'

    const handlePointerMove = (e: PointerEvent) => {
      if (activePointerId.current !== null && e.pointerId !== activePointerId.current) return
      // Left-edge handle on a right-side drawer: moving left increases width.
      const delta = dragStartX.current - e.clientX
      applyWidth(dragStartWidth.current + delta, false)
    }

    const handlePointerEnd = (e: PointerEvent) => {
      if (activePointerId.current !== null && e.pointerId !== activePointerId.current) return
      activePointerId.current = null
      persistWidth(widthRef.current)
      setIsDragging(false)
    }

    window.addEventListener('pointermove', handlePointerMove)
    window.addEventListener('pointerup', handlePointerEnd)
    window.addEventListener('pointercancel', handlePointerEnd)
    return () => {
      window.removeEventListener('pointermove', handlePointerMove)
      window.removeEventListener('pointerup', handlePointerEnd)
      window.removeEventListener('pointercancel', handlePointerEnd)
      activePointerId.current = null
      document.body.style.cursor = prevCursor
      document.body.style.userSelect = prevUserSelect
    }
  }, [isDragging, applyWidth])

  const handleResizeKeyDown = useCallback(
    (e: ReactKeyboardEvent<HTMLDivElement>) => {
      if (e.key === 'ArrowLeft') {
        e.preventDefault()
        applyWidth(widthRef.current + KEYBOARD_RESIZE_STEP, true)
      } else if (e.key === 'ArrowRight') {
        e.preventDefault()
        applyWidth(widthRef.current - KEYBOARD_RESIZE_STEP, true)
      } else if (e.key === 'Enter' || e.key === 'Home') {
        e.preventDefault()
        resetWidth()
      }
    },
    [applyWidth, resetWidth],
  )

  // Keep local config synced whenever Layout refreshes /api/admin/support-chat/config.
  useEffect(() => {
    setLiveConfig(config)
  }, [config])

  // Close drawer on Escape (ignore if an inner popover/dialog already handled it),
  // and trap Tab focus inside the full-screen panel on mobile viewports (<md).
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !e.defaultPrevented) {
        onClose()
        return
      }
      if (e.key !== 'Tab' || !isMobileViewport()) return
      const panel = panelRef.current
      if (!panel) return
      const focusable = Array.from(
        panel.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
      ).filter(el => !el.classList.contains('hidden'))
      if (focusable.length === 0) {
        e.preventDefault()
        panel.focus()
        return
      }
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      const active = document.activeElement as HTMLElement | null
      if (!active || !panel.contains(active)) {
        e.preventDefault()
        ;(e.shiftKey ? last : first).focus()
      } else if (e.shiftKey && (active === first || active === panel)) {
        e.preventDefault()
        last.focus()
      } else if (!e.shiftKey && active === last) {
        e.preventDefault()
        first.focus()
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [onClose])

  const handleHistoryLoaded = useCallback(
    (payload: Record<string, unknown>) => {
      if (Array.isArray(payload.proposals)) {
        setProposals(payload.proposals as SupportChatProposal[])
      }
      if (Array.isArray(payload.messages)) {
        const ids = new Set<number>()
        for (const item of payload.messages) {
          if (item && typeof item === 'object' && typeof (item as ChatMessage).id === 'number') {
            ids.add((item as ChatMessage).id)
          }
        }
        setRenderedMessageIds(ids)
      }
      if (isSupportChatConfig(payload.config)) {
        setLiveConfig(payload.config)
        onConfigUpdated?.(payload.config)
      }
      if (payload.active_session && typeof payload.active_session === 'object') {
        const sessionObj = payload.active_session as {
          ai_provider?: string
          ai_model?: string
          thinking_level?: string
        }
        if (sessionObj.ai_provider && sessionObj.ai_model) {
          setActiveSession({
            ai_provider: sessionObj.ai_provider,
            ai_model: sessionObj.ai_model,
            thinking_level: sessionObj.thinking_level || 'off',
          })
        } else {
          setActiveSession(null)
        }
      } else {
        setActiveSession(null)
      }
    },
    [onConfigUpdated],
  )

  const handleProposalUpdated = useCallback((updated: SupportChatProposal) => {
    setProposals(prev => prev.map(p => (p.id === updated.id ? updated : p)))
  }, [])

  const renderMessageExtras = useCallback(
    (msg: ChatMessage) => {
      if (msg.role !== 'assistant') return null
      const attached = proposals.filter(p => p.assistant_message_id === msg.id)
      if (attached.length === 0) return null
      return (
        <>
          {attached.map(proposal => (
            <SupportProposalCard
              key={proposal.id}
              proposal={proposal}
              onProposalUpdated={handleProposalUpdated}
            />
          ))}
        </>
      )
    },
    [proposals, handleProposalUpdated],
  )

  const unlinkedPendingProposals = useMemo(
    () =>
      proposals.filter(
        p =>
          p.status === 'pending' &&
          (p.assistant_message_id === null || !renderedMessageIds.has(p.assistant_message_id)),
      ),
    [proposals, renderedMessageIds],
  )

  const isConfigured = Boolean(liveConfig.configured && liveConfig.provider && liveConfig.model)
  const sessionMatchesLiveConfig = Boolean(
    activeSession &&
      activeSession.ai_provider === liveConfig.provider &&
      activeSession.ai_model === liveConfig.model,
  )
  const effectiveThinking = sessionMatchesLiveConfig
    ? (activeSession?.thinking_level || 'off')
    : (liveConfig.thinking_level || 'off')
  const thinkingSuffix =
    effectiveThinking && effectiveThinking !== 'off'
      ? ` · Thinking: ${effectiveThinking}`
      : ''
  const modelLabel = isConfigured
    ? `${liveConfig.provider} / ${liveConfig.model}${thinkingSuffix}`
    : 'Not configured'

  const drawerStyle = { '--support-chat-width': `${width}px` } as CSSProperties

  return (
    <aside
      ref={panelRef}
      tabIndex={-1}
      role={isMobile ? 'dialog' : 'complementary'}
      aria-modal={isMobile ? true : undefined}
      aria-label="Support Chat"
      data-testid="support-chat-drawer"
      style={drawerStyle}
      className="fixed inset-0 z-50 flex flex-col overflow-hidden bg-surface-card outline-none md:inset-auto md:right-4 md:top-16 md:bottom-4 md:w-[var(--support-chat-width)] md:rounded-xl md:border md:border-border-default md:shadow-2xl"
    >
      {/* Desktop left-edge resize handle */}
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize Support Chat drawer"
        aria-valuemin={MIN_WIDTH}
        aria-valuemax={maxWidth}
        aria-valuenow={width}
        tabIndex={0}
        data-testid="support-chat-resize-handle"
        onPointerDown={handleResizePointerDown}
        onDoubleClick={resetWidth}
        onKeyDown={handleResizeKeyDown}
        className={`hidden md:block absolute left-0 top-0 z-10 h-full w-1.5 cursor-col-resize touch-none transition-colors hover:bg-signal-blue/30 active:bg-signal-blue/50 focus-visible:outline-none focus-visible:bg-signal-blue/40 focus-visible:ring-1 focus-visible:ring-signal-blue ${isDragging ? 'bg-signal-blue/50' : ''}`}
      />
      {/* Drawer Header */}
      <TooltipProvider delayDuration={200}>
        <div className="shrink-0 border-b border-border-default bg-surface-elevated/60 px-4 py-3 space-y-2">
          <div className="flex items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-2">
              <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-glow-blue text-signal-blue">
                <LifeBuoy className="h-4 w-4" aria-hidden="true" />
              </span>
              <h2 className="font-display text-sm font-semibold text-text-primary truncate">
                Support Chat
              </h2>
              <span
                data-testid="support-chat-mode-badge"
                className={
                  liveConfig.allow_writes
                    ? 'inline-flex shrink-0 items-center rounded-full border border-signal-amber/30 bg-signal-amber/15 px-2 py-0.5 text-[11px] font-medium text-signal-amber'
                    : 'inline-flex shrink-0 items-center rounded-full border border-border-muted bg-surface-elevated px-2 py-0.5 text-[11px] font-medium text-text-tertiary'
                }
              >
                {liveConfig.allow_writes ? 'Read / Write' : 'Read-only'}
              </span>
            </div>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  ref={closeButtonRef}
                  variant="ghost"
                  size="icon"
                  onClick={onClose}
                  aria-label="Close Support Chat"
                  className="h-7 w-7 shrink-0 text-text-tertiary hover:text-text-primary"
                >
                  <X className="h-4 w-4" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>Close Support Chat</TooltipContent>
            </Tooltip>
          </div>
          <div className="flex items-center gap-2">
            <Tooltip>
              <TooltipTrigger asChild>
                <Link
                  to="/admin/settings?tab=Server"
                  data-testid="support-chat-model-pill"
                  className={
                    isConfigured
                      ? 'inline-flex max-w-full items-center gap-1.5 rounded-md border border-border-muted bg-surface-elevated px-2 py-0.5 font-mono text-[11px] text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary truncate'
                      : 'inline-flex items-center gap-1.5 rounded-md border border-signal-amber/30 bg-signal-amber/15 px-2 py-0.5 text-[11px] font-medium text-signal-amber transition-colors hover:bg-signal-amber/20'
                  }
                >
                  <Settings2 className="h-3 w-3 shrink-0" aria-hidden="true" />
                  <span className="truncate">{modelLabel}</span>
                </Link>
              </TooltipTrigger>
              <TooltipContent>Configure Support Chat in Server Settings</TooltipContent>
            </Tooltip>
          </div>
        </div>
      </TooltipProvider>

      {/* Shared ChatUI body */}
      <div className="min-h-0 flex-1">
        <ChatUI
          variant="drawer"
          serverManagedModel
          apiBasePath="/api/admin/support-chat"
          sseTopic="support-chat"
          header={null}
          defaultProvider={liveConfig.provider}
          defaultModel={liveConfig.model}
          emptyMessage="Ask about RootCoz docs, settings, or diagnostics"
          emptySubtitle={
            liveConfig.allow_writes
              ? 'Read / Write mode — proposed setting changes require your approval.'
              : 'Read-only mode — inspect docs, source, and live configuration.'
          }
          disabledNotice={
            !isConfigured ? (
              <div
                role="status"
                data-testid="support-chat-unconfigured-notice"
                className="flex items-start gap-2 rounded-md border border-signal-amber/30 bg-signal-amber/10 px-3 py-2 text-xs text-signal-amber"
              >
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                <span>
                  Select a provider and model in{' '}
                  <Link
                    to="/admin/settings?tab=Server"
                    className="font-medium underline hover:text-text-primary"
                  >
                    Server Settings → Server → Support Chat
                  </Link>{' '}
                  to start chatting.
                </span>
              </div>
            ) : undefined
          }
          onHistoryLoaded={handleHistoryLoaded}
          renderMessageExtras={renderMessageExtras}
          messagesFooter={
            unlinkedPendingProposals.length > 0 ? (
              <div data-testid="support-chat-unlinked-proposals" className="space-y-2 pt-2">
                {unlinkedPendingProposals.map(proposal => (
                  <SupportProposalCard
                    key={proposal.id}
                    proposal={proposal}
                    onProposalUpdated={handleProposalUpdated}
                  />
                ))}
              </div>
            ) : undefined
          }
        />
      </div>
    </aside>
  )
}
