import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { AlertTriangle, LifeBuoy, Settings2, X } from 'lucide-react'
import { ChatUI, type ChatMessage } from '@/components/shared/ChatUI'
import { SupportProposalCard } from '@/components/shared/SupportProposalCard'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import type { SupportChatConfig, SupportChatProposal } from '@/types'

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

  // Keep local config synced whenever Layout refreshes /api/admin/support-chat/config.
  useEffect(() => {
    setLiveConfig(config)
  }, [config])

  // Close drawer on Escape (ignore if an inner popover/dialog already handled it).
  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !e.defaultPrevented) {
        onClose()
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

  return (
    <aside
      role="complementary"
      aria-label="Support Chat"
      data-testid="support-chat-drawer"
      className="fixed inset-0 z-50 flex flex-col bg-surface-card md:static md:inset-auto md:z-auto md:h-full md:w-[440px] md:shrink-0 md:border-l md:border-border-default"
    >
      {/* Drawer Header */}
      <TooltipProvider delayDuration={200}>
        <div className="shrink-0 border-b border-border-default px-4 py-3 space-y-2">
          <div className="flex items-center justify-between gap-2">
            <div className="flex min-w-0 items-center gap-2">
              <LifeBuoy className="h-4 w-4 shrink-0 text-signal-blue" aria-hidden="true" />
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
