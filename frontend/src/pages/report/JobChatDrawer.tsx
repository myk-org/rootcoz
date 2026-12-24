import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { GitPullRequest, MessageCircle, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import { ChatUI } from '@/components/shared/ChatUI'
import { parseChatConsentNotice } from '@/lib/chatConsent'
import type { ChatMessage } from '@/types'
import type { ChatDrawerSeed } from './reportState'

export interface JobChatDrawerProps {
  jobId: string
  open: boolean
  seed: ChatDrawerSeed | null
  defaultProvider?: string
  defaultModel?: string
  onClose: () => void
}

export function JobChatDrawer({
  jobId,
  open,
  seed,
  defaultProvider = '',
  defaultModel = '',
  onClose,
}: JobChatDrawerProps) {
  const panelRef = useRef<HTMLElement | null>(null)
  const [hasPrProposal, setHasPrProposal] = useState(false)

  // Move focus into the drawer panel on open (not the Close button, whose Radix
  // TooltipTrigger would open a tooltip and swallow the first Escape keypress).
  useEffect(() => {
    if (!open) return
    panelRef.current?.focus()
  }, [open])

  // Close drawer on Escape when nothing inner handled it.
  useEffect(() => {
    if (!open) return
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !e.defaultPrevented) {
        onClose()
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [open, onClose])

  const handleHistoryLoaded = useCallback((payload: Record<string, unknown>) => {
    if (!Array.isArray(payload.messages)) {
      setHasPrProposal(false)
      return
    }
    const found = (payload.messages as ChatMessage[]).some(
      (msg) => Boolean(parseChatConsentNotice(msg)?.isPrProposal),
    )
    setHasPrProposal(found)
  }, [])

  if (!open) return null

  const prActive = Boolean(seed?.prMode || hasPrProposal)

  return (
    <>
      <div
        aria-hidden="true"
        data-testid="job-chat-backdrop"
        onClick={onClose}
        className="fixed inset-0 z-40 bg-black/60"
      />
      <aside
        ref={panelRef}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label="Job Chat"
        data-testid="job-chat-drawer"
        className="fixed inset-0 z-50 flex flex-col overflow-hidden bg-surface-card outline-none md:inset-auto md:right-4 md:top-16 md:bottom-4 md:w-[560px] md:max-w-[75vw] md:rounded-xl md:border md:border-border-default md:shadow-2xl"
      >
        <TooltipProvider delayDuration={200}>
          <div className="shrink-0 border-b border-border-default bg-surface-elevated/60 px-4 py-3">
            <div className="flex items-center justify-between gap-2">
              <div className="flex min-w-0 items-center gap-2">
                <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-glow-blue text-signal-blue">
                  <MessageCircle className="h-4 w-4" aria-hidden="true" />
                </span>
                <h2 className="font-display text-sm font-semibold text-text-primary truncate">
                  Job Chat
                </h2>
                {prActive && (
                  <span
                    data-testid="job-chat-pr-badge"
                    className="inline-flex shrink-0 items-center gap-1 rounded-full border border-signal-blue/30 bg-glow-blue px-2 py-0.5 text-[11px] font-medium text-signal-blue"
                  >
                    <GitPullRequest className="h-3 w-3" aria-hidden="true" />
                    PR / MR
                  </span>
                )}
              </div>
              <div className="flex items-center gap-1 shrink-0">
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Link
                      to={`/chat/${jobId}`}
                      className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-xs text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary"
                    >
                      <span>Open full page ↗</span>
                    </Link>
                  </TooltipTrigger>
                  <TooltipContent>Open full chat page</TooltipContent>
                </Tooltip>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      variant="ghost"
                      size="icon"
                      onClick={onClose}
                      aria-label="Close Job Chat"
                      className="h-7 w-7 shrink-0 text-text-tertiary hover:text-text-primary"
                    >
                      <X className="h-4 w-4" />
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent>Close</TooltipContent>
                </Tooltip>
              </div>
            </div>
          </div>
        </TooltipProvider>

        <div className="min-h-0 flex-1">
          <ChatUI
            variant="drawer"
            apiBasePath={`/api/chat/${jobId}`}
            sseTopic={`chat:${jobId}`}
            header={null}
            defaultProvider={defaultProvider}
            defaultModel={defaultModel}
            emptyMessage="Ask a question about this analysis"
            emptySubtitle="The AI has access to all failure details, classifications, and repos"
            autoStartAndSend={seed ? { key: seed.key, message: seed.message } : null}
            prWorkContext={seed?.prMode ? { target: 'auto', targetRepo: '', jobId } : null}
            onHistoryLoaded={handleHistoryLoaded}
          />
        </div>
      </aside>
    </>
  )
}
