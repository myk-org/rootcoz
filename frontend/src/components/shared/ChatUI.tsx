import { useState, useEffect, useLayoutEffect, useRef, useCallback, useMemo, type FormEvent, type KeyboardEvent, type ReactNode, type WheelEvent } from 'react'
import { api, ApiError, extractApiDetail } from '@/lib/api'
import { useSSE } from '@/lib/useSSE'
import { useLatestRef } from '@/lib/useLatestRef'
import { useRegisterBottomBar } from '@/lib/bottomBar'
import { Button } from '@/components/ui/button'
import { AnalysisModelNotice, AnalysisProviderSelect, AnalysisModelSelect } from '@/components/shared/AnalysisAiPicker'
import { ThinkingLevelPicker } from '@/components/shared/ThinkingLevelPicker'
import { formatProviderModelLabel, isAnalysisAiAvailable, isModelReasoningSupported, useAiSelection, useCatalogProviderLabels } from '@/lib/providerCatalog'
import { CredentialAccessNotice } from '@/components/shared/CredentialAccessNotice'
import { useAuth } from '@/lib/auth'
import { formatDuration, formatTimestamp, parseApiTimestamp, repoNameFromUrl, INVALID_DATE_FALLBACK } from '@/lib/utils'
import { Tooltip, TooltipTrigger, TooltipContent } from '@/components/ui/tooltip'
import { TooltipProvider } from '@/components/ui/tooltip'
import { Textarea } from '@/components/ui/textarea'
import { LinkedText } from '@/components/shared/LinkedText'
import { ChatMarkdown } from '@/components/shared/ChatMarkdown'
import type { RepoUrl } from '@/lib/autoLink'
import type { ChatMessage } from '@/types'
import { Send, Loader2, Bot, User, Copy, Check, Info, X, GitPullRequest } from 'lucide-react'
import { CHAT_CONSENT_REJECT_MESSAGE, parseChatConsentNotice, prDiffReviewPath } from '@/lib/chatConsent'

export type { ChatMessage } from '@/types'

const EMPTY_REPO_URLS: RepoUrl[] = []

/** Roles allowed to abort a turn — mirrors the server's `_require_reviewer`. */
const ABORT_ROLES = ['reviewer', 'operator', 'admin']

const POLL_INITIAL_DELAY_MS = 2000
const POLL_RECOVERY_DELAY_MS = 500
const POLL_INTERVAL_MS = 3000
const POLL_MAX_BACKOFF_MS = 10000
// Silence watchdog: if an open SSE stream goes completely quiet (no chat-changed
// and no chat-delta frames) while a turn is pending, probe history once so a
// silently stalled proxy/NAT connection cannot hide a completed reply.
const SSE_STALL_WATCHDOG_MS = 60_000
// Generous upper bound so slow multi-minute turns stay alive while an orphaned
// pending row (e.g. after a server restart) never polls an open tab forever.
const POLL_MAX_DURATION_MS = 30 * 60 * 1000
// Require consecutive clean 200 snapshots with no lock-holding pending turn
// before concluding a 5xx/dropped POST never reached the server.
const SEND_RECOVERY_CLEAN_CHECKS = 2
// Distance from the bottom edge within which new messages/deltas keep auto-scrolling.
const AUTO_SCROLL_BOTTOM_THRESHOLD_PX = 50
// Minimum distance away from the bottom to treat a decreasing scrollTop as
// user scroll-up rather than sub-pixel rounding or container height clamping.
const SCROLL_UP_EPSILON_PX = 4

const GATEWAY_TURN_SYNC_NOTICE =
  'Connection interrupted while waiting for the reply — reconnecting automatically. Your turn is still running on the server; no need to resend.'
const GATEWAY_SEND_RECOVERY_NOTICE =
  'Connection interrupted while sending — checking whether your message is already running. No need to resend.'
const GATEWAY_SEND_LOST_ERROR =
  'The connection timed out before your message reached the server. Your text has been restored — check the thread before sending again.'
const GATEWAY_HISTORY_ERROR =
  'Could not reach the server to load chat history (gateway timeout). Click Retry history to try again.'
const GATEWAY_ACTION_ERROR =
  'The server gateway timed out while handling that request. Please try again.'
const POLL_TIMEOUT_ERROR =
  'Still waiting for a reply after 30 minutes. Click Retry history to check again, or Stop to cancel this turn.'

/** True for reverse-proxy / gateway 5xx responses (no FastAPI JSON `detail`). */
function isTransientGatewayError(err: unknown): boolean {
  return err instanceof ApiError && err.status >= 500 && err.status < 600 && extractApiDetail(err) === null
}

/** True for transient gateway 5xx or dropped fetch connections (`TypeError` per Fetch spec). */
function isTransientTransportError(err: unknown): boolean {
  return isTransientGatewayError(err) || err instanceof TypeError
}

/** True when history contains the exact user message submitted after `prevMaxId`. */
function hasSubmittedUserMessage(messages: ChatMessage[], prevMaxId: number, content: string): boolean {
  return messages.some(m => m.id > prevMaxId && m.role === 'user' && m.content.trim() === content)
}

/** Log transport/gateway failures with provider, model, and elapsed time for diagnostics. */
function logChatTransportError(
  action: string,
  err: unknown,
  choice: SessionChoice | null,
  sinceMs: number | null,
) {
  const detail = err instanceof ApiError
    ? `HTTP ${err.status} ${err.statusText}`.trim()
    : err instanceof Error ? err.message : 'unknown error'
  const elapsed = sinceMs !== null ? `${Math.max(0, Math.round((Date.now() - sinceMs) / 1000))}s` : 'n/a'
  const pair = choice ? `${choice.provider}/${choice.model}` : 'none'
  console.warn(`[ChatUI] ${action} failed (${detail}, pair=${pair}, elapsed=${elapsed})`)
}

/** Replace raw "API error 504: Gateway Time-out" with actionable user-facing copy. */
function formatChatError(err: unknown, fallback: string, gatewayCopy: string): string {
  const detail = extractApiDetail(err)
  if (detail) return detail
  if (isTransientGatewayError(err)) return gatewayCopy
  return err instanceof Error ? err.message : fallback
}

const INIT_STEPS = [
  'Initializing workspace and cloning repositories...',
  'Loading chat history...',
  'Ready',
] as const

/** Workspace-preparation phases reported by POST /init, in order. */
const PREP_STEPS = [
  { phase: 'preparing', label: 'Preparing workspace' },
  { phase: 'cloning', label: 'Cloning repositories' },
  { phase: 'fetching_build_data', label: 'Fetching CI build data' },
  { phase: 'starting_session', label: 'Starting AI session' },
] as const

type ChatHistory = { messages: ChatMessage[]; total?: number; active_session_version: string; active_session?: { ai_provider: string; ai_model: string; credential_source: string; thinking_level?: string } | null; preparing?: { phase: string; detail: string } | null }
type SessionChoice = { provider: string; model: string; credentialSource: string; thinkingLevel?: string }

export interface PrWorkContext {
  target: 'github' | 'gitlab' | 'auto'
  targetRepo: string
  jobId: string
}

interface ChatUIProps {
  /** API base path — e.g. '/api/chat/job123' or '/api/admin/chat' */
  apiBasePath: string
  /** SSE topic for the multiplexed stream (e.g. 'chat:job123' or 'admin-chat') */
  sseTopic: string
  /** Header content rendered above the chat */
  header: ReactNode
  /** Initial AI provider */
  defaultProvider?: string
  /** Initial AI model */
  defaultModel?: string
  /** Empty state message */
  emptyMessage?: string
  /** Empty state subtitle */
  emptySubtitle?: string
  /** Layout variant: full page (default) or compact right-hand drawer */
  variant?: 'page' | 'drawer'
  /** When true, provider/model/credentials are server-managed (hides per-chat pickers) */
  serverManagedModel?: boolean
  /** Optional notice rendered above the thread that disables input (e.g. unconfigured model) */
  disabledNotice?: ReactNode
  /** Optional inline extras rendered directly beneath each non-pending message */
  renderMessageExtras?: (msg: ChatMessage) => ReactNode
  /** Optional footer rendered at the bottom of the scrollable messages list */
  messagesFooter?: ReactNode
  /** Called whenever history loads or refreshes with the full payload */
  onHistoryLoaded?: (payload: Record<string, unknown>) => void
  /** Extra fields merged into POST `${apiBasePath}/init`. */
  initExtraBody?: Record<string, unknown>
  /** When set and `key` has not yet been sent, ensures a session is active and sends `message`. */
  autoStartAndSend?: { key: string; message: string } | null
  /** Optional PR/MR assistant context for displaying the working/review status banner. */
  prWorkContext?: PrWorkContext | null
  /** Optional override for the in-chat thinking/busy indicator label. */
  busyLabel?: string
}

function StepIndicator({ label, done, active }: { label: string; done: boolean; active: boolean }) {
  return (
    <div className={`flex items-center gap-2 ${done ? 'text-signal-green' : active ? 'text-accent-blue' : 'text-text-tertiary'}`}>
      {done ? (
        <Check className="h-3 w-3" />
      ) : active ? (
        <Loader2 className="h-3 w-3 animate-spin" />
      ) : (
        <div className="h-3 w-3 rounded-full border border-current opacity-30" />
      )}
      <span>{label}</span>
    </div>
  )
}

/** Busy bubble shared by the transient `Sending...` row and the persistent pending row. */
function ChatBusyRow({ label, since, canStop, onStop, text = '' }: { label: string; since?: Date | null; canStop: boolean; onStop: () => void; text?: string }) {
  // Ticks only while this bubble is mounted, i.e. only while something is busy.
  const [now, setNow] = useState(() => Date.now())
  const sinceMs = since ? since.getTime() : null
  useEffect(() => {
    if (sinceMs === null) return
    const id = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(id)
  }, [sinceMs])
  // formatDuration falls back to a dash when the browser clock is behind the
  // server; render the bubble without a number rather than a nonsense one.
  const elapsed = sinceMs === null ? '' : formatDuration(new Date(sinceMs), new Date(now))
  const showElapsed = elapsed !== '' && elapsed !== INVALID_DATE_FALLBACK
  return (
    <div className="flex gap-3 justify-start">
      <div className="shrink-0 mt-1">
        <div className="h-7 w-7 rounded-full bg-accent-blue/15 flex items-center justify-center">
          <Bot className="h-4 w-4 text-accent-blue" />
        </div>
      </div>
      <div className="max-w-[75%] rounded-lg px-4 py-3 text-sm bg-surface-elevated text-text-secondary">
        <div className="flex items-center gap-2 text-text-tertiary">
          <Loader2 className="h-4 w-4 animate-spin" />
          {/* The ticking label is hidden from assistive tech — a live region that
              re-announces "Thinking... 12s" every second is noise. Transitions
              are announced by the hidden role="status" region instead. */}
          <span className="text-sm" aria-hidden="true">{showElapsed ? `${label} ${elapsed}` : label}</span>
          {canStop && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-6 px-2 text-xs text-signal-red border-signal-red/30 hover:bg-signal-red/10 ml-2"
              onClick={onStop}
            >
              Stop
            </Button>
          )}
        </div>
        {/* Provisional answer: display only — never in a live region (the hidden
            role="status" below announces state transitions, not tokens). The
            stored reply replaces it when the pending row goes away. */}
        {text && (
          <div className="mt-2">
            <ChatMarkdown content={text} />
          </div>
        )}
      </div>
    </div>
  )
}

export function ChatUI({
  apiBasePath,
  sseTopic,
  header,
  defaultProvider = '',
  defaultModel = '',
  emptyMessage = 'Start a conversation',
  emptySubtitle = '',
  variant = 'page',
  serverManagedModel = false,
  disabledNotice,
  renderMessageExtras,
  messagesFooter,
  onHistoryLoaded,
  initExtraBody,
  autoStartAndSend,
  prWorkContext = null,
  busyLabel,
}: ChatUIProps) {
  const isDrawer = variant === 'drawer'
  const onHistoryLoadedRef = useLatestRef(onHistoryLoaded)
  const initExtraBodyRef = useLatestRef(initExtraBody)
  const serverConfigured = !disabledNotice && Boolean(defaultProvider && defaultModel)
  const serverAutoInitKeyRef = useRef<string | null>(null)
  const autoInitKeyRef = useRef<string | null>(null)
  const autoSentKeyRef = useRef<string | null>(null)
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [input, setInput] = useState('')
  const [error, setError] = useState('')
  const [transientNotice, setTransientNotice] = useState('')
  const [recoveringSend, setRecoveringSend] = useState(false)
  const [sessionStarted, setSessionStarted] = useState(false)
  const [sessionChoice, setSessionChoice] = useState<SessionChoice | null>(null)
  const [thinkingLevel, setThinkingLevel] = useState('off')
  const [starting, setStarting] = useState(false)
  // A 202 means the server prepares the workspace; `starting` then stays true
  // until the server reports a session, a failed row or no preparation at all.
  const prepRunningRef = useRef(false)
  // Counts the history answers in which the client saw a preparation end (a
  // session or a failed row, with no phase). A 202 whose POST began before such
  // an answer describes a preparation already over, so it must not take Start.
  const settleMarkerRef = useRef(0)
  const [initStepIndex, setInitStepIndex] = useState(0)
  const [prepPhase, setPrepPhase] = useState<{ phase: string; detail: string } | null>(null)
  const [clearing, setClearing] = useState(false)
  const [loadingHistory, setLoadingHistory] = useState(true)
  const [historyFailed, setHistoryFailed] = useState(false)
  const [historyRetry, setHistoryRetry] = useState(0)

  // Remembered chat pair; the props only seed the very first use (or when no
  // chat selection is remembered/available). Chat picks stay scoped to chat and
  // Support Chat (serverManagedModel) never reads or writes remembered pairs.
  // An explicit pair launched via autoStartAndSend also overrides any remembered pick.
  const useExplicitDefault = Boolean(defaultProvider && defaultModel && autoStartAndSend)
  const { aiProvider, aiModel, setAiPair } = useAiSelection(defaultProvider, defaultModel, {
    remember: !serverManagedModel && !useExplicitDefault,
    respectCleared: false,
  })
  const { username: authUsername, canUseServerProviders, canUseFreeProviders, role } = useAuth()
  const { providers, providerStatus, originalIds, providerLabels } = useCatalogProviderLabels([
    sessionChoice?.provider,
    ...messages.map((m) => m.ai_provider),
  ])

  const [copiedMsgId, setCopiedMsgId] = useState<number | null>(null)
  const [copiedAll, setCopiedAll] = useState(false)

  const messagesContainerRef = useRef<HTMLDivElement>(null)
  const composerRef = useRef<HTMLDivElement | null>(null)
  useRegisterBottomBar(composerRef, !isDrawer)
  const pinnedToBottomRef = useRef(true)
  const lastScrollTopRef = useRef(0)
  const programmaticScrollTopRef = useRef<number | null>(null)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const pollActiveRef = useRef(false)
  const stallWatchdogRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const pollGenerationRef = useRef(0)
  const historyGenerationRef = useRef(0)
  const clearingRef = useRef(false)
  const preflightRef = useRef(false)
  const sendInFlightRef = useRef(false)
  const recoveringSendRef = useRef(false)
  const pendingSendRef = useRef<{ content: string; prevMaxId: number; startedAt: number; cleanChecks: number } | null>(null)
  const [sending, setSending] = useState(false)
  const mountedRef = useRef(true)
  const startInFlightRef = useRef(false)
  const confirmedInitRef = useRef(false)
  // Opaque version of the session currently rendered; a mismatch against a fresh GET
  // means another tab replaced it, so New Session must not delete the replacement.
  const sessionVersionRef = useRef<string | null>(null)

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  const pendingAssistantMsg = useMemo(
    () => messages.find(m => m.role === 'assistant' && m.status === 'pending') ?? null,
    [messages],
  )
  const hasPending = pendingAssistantMsg !== null
  const sendBusy = sending || recoveringSend || hasPending
  const derivedJobId =
    prWorkContext?.jobId ??
    (apiBasePath.startsWith('/api/chat/') ? apiBasePath.slice('/api/chat/'.length) : '')

  const prProposalState = useMemo(() => {
    for (let i = messages.length - 1; i >= 0; i--) {
      const consent = parseChatConsentNotice(messages[i])
      if (!consent?.isPrProposal) continue
      const answered = messages.some((m, idx) => idx > i && m.role === 'user')
      return { latestAny: consent, latestUnanswered: answered ? null : consent }
    }
    return { latestAny: null, latestUnanswered: null }
  }, [messages])

  const proposalTarget: 'github' | 'gitlab' | null = prProposalState.latestAny
    ? prProposalState.latestAny.kind === 'GitLab merge request'
      ? 'gitlab'
      : 'github'
    : null
  const prTarget: 'github' | 'gitlab' | 'auto' | null =
    prWorkContext?.target === 'auto'
      ? (proposalTarget ?? 'auto')
      : (prWorkContext?.target ?? proposalTarget)
  const prForgeLabel =
    prTarget === 'gitlab'
      ? 'GitLab MR'
      : prTarget === 'github'
        ? 'GitHub PR'
        : 'PR / MR'
  const prTargetRepo = prWorkContext?.targetRepo || prProposalState.latestAny?.targetRepo || ''
  const prActiveBusyLabel =
    busyLabel ??
    (prWorkContext || prProposalState.latestAny ? `Working on ${prForgeLabel}…` : null)
  const thinkingBusyLabel = prActiveBusyLabel ?? 'Thinking...'
  const sendingBusyLabel = prActiveBusyLabel ?? 'Sending...'
  const showPrReadyBanner = Boolean(prProposalState.latestUnanswered && !sendBusy && derivedJobId)
  const showPrWorkingBanner =
    !showPrReadyBanner &&
    Boolean(prWorkContext || prProposalState.latestAny) &&
    (sendBusy || Boolean(prWorkContext && !prProposalState.latestUnanswered))
  const messagesRef = useRef<ChatMessage[]>(messages)
  messagesRef.current = messages
  const pendingAssistantRef = useRef<ChatMessage | null>(pendingAssistantMsg)
  pendingAssistantRef.current = pendingAssistantMsg
  const sessionChoiceRef = useRef<SessionChoice | null>(sessionChoice)
  sessionChoiceRef.current = sessionChoice

  // Provisional answer text per assistant message id (fragments only, never persisted).
  const [streamTexts, setStreamTexts] = useState<Record<number, string>>({})

  // One delta stream per busy stretch: opened when a turn starts (before the
  // assistant id is known), closed when nothing is busy. Frames are buffered per
  // id and flushed at most once per animation frame — a long reply must not be one
  // React render per token.
  useEffect(() => {
    if (!sendBusy) return
    const buffer = new Map<number, string>()
    let frame = 0
    const flush = () => {
      frame = 0
      const added = new Map(buffer)
      buffer.clear()
      if (added.size === 0) return
      setStreamTexts(prev => {
        const next = { ...prev }
        for (const [id, text] of added) next[id] = (next[id] ?? '') + text
        return next
      })
    }
    const source = new EventSource(`${apiBasePath}/stream`)
    const onDelta = (event: MessageEvent) => {
      let frameData: { id?: number; delta?: string; snapshot?: string }
      try {
        frameData = JSON.parse(String(event.data))
      } catch {
        return
      }
      if (typeof frameData.id !== 'number') return
      if (stallWatchdogRef.current && pendingAssistantRef.current) {
        armStallWatchdogRef.current(pendingAssistantRef.current.id)
      }
      if (typeof frameData.snapshot === 'string') {
        // Catch-up frame for a stream that subscribed mid-turn: it replaces the
        // fragments, so a reconnect can never render the same text twice.
        const id = frameData.id
        const snapshot = frameData.snapshot
        buffer.delete(id)
        setStreamTexts(prev => ({ ...prev, [id]: snapshot }))
        return
      }
      if (typeof frameData.delta !== 'string') return
      buffer.set(frameData.id, (buffer.get(frameData.id) ?? '') + frameData.delta)
      if (!frame) frame = requestAnimationFrame(flush)
    }
    source.addEventListener('chat-delta', onDelta)
    source.onerror = () => {
      if (!mountedRef.current || clearingRef.current) return
      const pending = pendingAssistantRef.current
      if (pending && !pollActiveRef.current) {
        startPollRef.current(pending.id, POLL_INTERVAL_MS)
      }
    }
    return () => {
      source.onerror = null
      source.removeEventListener('chat-delta', onDelta)
      source.close()
      if (frame) cancelAnimationFrame(frame)
    }
  }, [sendBusy, apiBasePath])

  // Drop provisional text as soon as its row stops being pending (bounded memory).
  useEffect(() => {
    setStreamTexts(prev => {
      const pendingIds = new Set(messages.filter(m => m.status === 'pending').map(m => m.id))
      const kept = Object.keys(prev).filter(id => pendingIds.has(Number(id)))
      if (kept.length === Object.keys(prev).length) return prev
      return Object.fromEntries(kept.map(id => [id, prev[Number(id)]]))
    })
  }, [messages])
  // Mirrors the server's `_require_reviewer` on abort_chat, which never checks that a
  // session exists. Gating on sessionStarted would hide Stop whenever a pending turn
  // outlives the session (credential or server grant revoked), wedging the composer.
  // A stale role still fails safely: the 403 surfaces and the bubble keeps ticking.
  const canStop = ABORT_ROLES.includes(role)

  const historyIsCurrent = useCallback((generation: number) =>
    mountedRef.current && !clearingRef.current && historyGenerationRef.current === generation, [])
  // Server-driven prep progress: `preparing` is what the server reports, so a
  // reload mid-preparation shows the same list as the click that started it.
  const prepActiveIndex = useMemo(() => {
    const found = PREP_STEPS.findIndex(s => s.phase === prepPhase?.phase)
    return found === -1 ? 0 : found
  }, [prepPhase])
  const prepStatus = prepPhase
    ? `${PREP_STEPS[prepActiveIndex]?.label ?? INIT_STEPS[0]}${prepPhase.detail ? `: ${prepPhase.detail}` : ''}...`
    : INIT_STEPS[initStepIndex]
  const prepVisible = !sessionStarted && (starting || Boolean(prepPhase))
  const validPair = isAnalysisAiAvailable(providers, providerStatus, aiProvider, aiModel, false, canUseServerProviders, canUseFreeProviders)
  const inputDisabled = serverManagedModel
    ? !serverConfigured || clearing || sendBusy || starting
    : !sessionStarted || clearing || sendBusy
  const canSend = serverManagedModel
    ? Boolean(serverConfigured && !clearing && !starting && input.trim() && !sendBusy)
    : Boolean(sessionStarted && !clearing && input.trim() && !sendBusy)
  const sendBlockedReason = serverManagedModel
    ? !serverConfigured
      ? 'Configure Support Chat provider and model in Server Settings'
      : clearing
        ? 'Clearing chat session'
        : starting
          ? 'Starting chat session'
          : recoveringSend
            ? 'Checking whether your previous message is already running'
            : sendBusy
              ? 'Wait for the current reply to finish'
              : !input.trim()
                ? 'Type a message'
                : undefined
    : clearing ? 'Clearing chat session'
    : !sessionStarted
    ? 'Start Chat before sending'
    : recoveringSend
      ? 'Checking whether your previous message is already running'
    : sendBusy
      ? 'Wait for the current reply to finish'
      : !input.trim()
        ? 'Type a message'
        : undefined

  // Fetch messages with pagination (last 200); session metadata belongs to the first page.
  // Callers apply `preparing` themselves, after their generation check — an
  // out-of-order response must not rewind the preparation phase.
  const fetchMessages = useCallback(async (): Promise<{ history: ChatHistory; generation: number }> => {
    const generation = historyGenerationRef.current
    const history = await api.get<ChatHistory>(apiBasePath)
    if ((history.total ?? 0) > 200) {
      const lastPage = await api.get<ChatHistory>(
        `${apiBasePath}?offset=${Math.max((history.total ?? 0) - 200, 0)}`
      )
      return { history: { ...history, messages: lastPage.messages }, generation }
    }
    return { history, generation }
  }, [apiBasePath])

  // The server is the only one that knows when a preparation ended: a session, a
  // failed row, or no `preparing` at all.
  const settlePreparation = useCallback((history: ChatHistory) => {
    const failed = history.messages.some(m => m.role === 'assistant' && m.status === 'failed')
    if (history.active_session || failed || !history.preparing) {
      // Only a positive end product marks a settle: a merely empty history can
      // predate the server registering the preparation, and must not block a
      // 202 that is its own first report.
      if (!history.preparing && (history.active_session || failed)) settleMarkerRef.current++
      if (!prepRunningRef.current) return
      prepRunningRef.current = false
      setStarting(false)
    }
  }, [])

  const resetScrollPin = useCallback(() => {
    pinnedToBottomRef.current = true
    programmaticScrollTopRef.current = null
    lastScrollTopRef.current = 0
  }, [])

  const applySession = useCallback((active: ChatHistory['active_session'], version?: string) => {
    const nextVersion = active ? version ?? null : null
    if (nextVersion !== sessionVersionRef.current) {
      resetScrollPin()
    }
    sessionVersionRef.current = nextVersion
    if (!active) {
      confirmedInitRef.current = false
      setSessionChoice(null)
      setSessionStarted(false)
    } else {
      setSessionChoice({
        provider: active.ai_provider,
        model: active.ai_model,
        credentialSource: active.credential_source,
        thinkingLevel: active.thinking_level || 'off',
      })
      setSessionStarted(true)
    }
  }, [resetScrollPin])

  const clearStallWatchdog = useCallback(() => {
    if (stallWatchdogRef.current) {
      clearTimeout(stallWatchdogRef.current)
      stallWatchdogRef.current = null
    }
  }, [])

  // Cancel active polling
  const cancelPoll = useCallback(() => {
    pollGenerationRef.current++
    pollActiveRef.current = false
    if (pollTimerRef.current) {
      clearTimeout(pollTimerRef.current)
      pollTimerRef.current = null
    }
    clearStallWatchdog()
  }, [clearStallWatchdog])

  const pendingSinceMs = useCallback((): number | null => {
    const pending = pendingAssistantRef.current
    if (pending) return parseApiTimestamp(pending.created_at)?.getTime() ?? null
    return pendingSendRef.current?.startedAt ?? null
  }, [])

  const startPollRef = useRef<(assistantMsgId: number | null, initialDelayMs?: number) => void>(() => {})
  const syncHistoryRef = useRef<() => void>(() => {})
  const armStallWatchdogRef = useRef<(pendingId: number) => void>(() => {})

  const armStallWatchdog = useCallback((pendingId: number) => {
    clearStallWatchdog()
    const since = pendingSinceMs()
    if (since !== null && Date.now() - since >= POLL_MAX_DURATION_MS) return
    stallWatchdogRef.current = setTimeout(() => {
      stallWatchdogRef.current = null
      if (!mountedRef.current || clearingRef.current || pollActiveRef.current) return
      if (pendingAssistantRef.current?.id !== pendingId) return
      console.debug('[ChatUI] SSE silence watchdog fired — probing history for pending msg', pendingId)
      syncHistoryRef.current()
    }, SSE_STALL_WATCHDOG_MS)
  }, [clearStallWatchdog, pendingSinceMs])
  armStallWatchdogRef.current = armStallWatchdog

  /** Single authoritative state updater for every successful history GET. */
  const applyHistoryResponse = useCallback((
    history: ChatHistory,
    options: { updateSession: 'always' | 'if-available'; ensurePoll?: boolean },
  ) => {
    const msgs = history.messages
    setMessages(msgs)
    setPrepPhase(history.preparing ?? null)
    settlePreparation(history)
    setHistoryFailed(false)
    onHistoryLoadedRef.current?.(history as unknown as Record<string, unknown>)
    if (serverManagedModel) {
      if (history.active_session !== undefined) {
        if (options.updateSession === 'always' || history.active_session || !confirmedInitRef.current) {
          applySession(history.active_session, history.active_session_version)
        }
      } else if (typeof history.active_session_version === 'string') {
        sessionVersionRef.current = history.active_session_version
      }
    } else if (options.updateSession === 'always') {
      applySession(history.active_session, history.active_session_version)
    } else if (history.active_session !== undefined && (history.active_session || !confirmedInitRef.current)) {
      applySession(history.active_session, history.active_session_version)
    }

    // Reconcile a POST that hit a gateway 5xx or dropped connection: match the
    // exact submitted prompt (ignoring unrelated rows from another tab) and
    // wait for consecutive clean snapshots with no lock-holding pending turn
    // before concluding the server never received the POST.
    let stillRecoveringSend = false
    if (recoveringSendRef.current && pendingSendRef.current) {
      const pendingSend = pendingSendRef.current
      const persisted = hasSubmittedUserMessage(msgs, pendingSend.prevMaxId, pendingSend.content)
      if (persisted) {
        pendingSendRef.current = null
        recoveringSendRef.current = false
        setRecoveringSend(false)
        setTransientNotice('')
        setError('')
      } else {
        const otherTurnHoldingLock = msgs.some(m => m.role === 'assistant' && m.status === 'pending')
        if (!otherTurnHoldingLock) pendingSend.cleanChecks++
        if (!otherTurnHoldingLock && pendingSend.cleanChecks >= SEND_RECOVERY_CLEAN_CHECKS) {
          pendingSendRef.current = null
          recoveringSendRef.current = false
          setRecoveringSend(false)
          setTransientNotice('')
          setInput(curr => curr || pendingSend.content)
          setError(GATEWAY_SEND_LOST_ERROR)
        } else {
          stillRecoveringSend = true
          setTransientNotice(GATEWAY_SEND_RECOVERY_NOTICE)
        }
      }
    } else {
      setTransientNotice('')
    }

    const pending = msgs.find(m => m.role === 'assistant' && m.status === 'pending')
    if (options.ensurePoll === false) {
      if (stillRecoveringSend && !pollActiveRef.current) {
        startPollRef.current(null, POLL_INTERVAL_MS)
      } else if (pending && !pollActiveRef.current) {
        armStallWatchdog(pending.id)
      } else if (!pending) {
        clearStallWatchdog()
      }
      return
    }
    if (pending || stillRecoveringSend) {
      if (!pollActiveRef.current) startPollRef.current(pending?.id ?? null)
    } else {
      cancelPoll()
    }
  }, [applySession, armStallWatchdog, cancelPoll, clearStallWatchdog, onHistoryLoadedRef, serverManagedModel, settlePreparation])

  // Polling fallback: active when SSE has not yet confirmed delivery or a
  // transport/gateway failure interrupted syncing. Bounded at 30 minutes so
  // slow turns survive while orphaned post-restart pending rows cannot poll forever.
  const startPollForResponse = useCallback((
    assistantMsgId: number | null,
    initialDelayMs: number = POLL_INITIAL_DELAY_MS,
  ) => {
    cancelPoll()
    pollActiveRef.current = true
    const generation = pollGenerationRef.current
    const maxTime = Date.now() + POLL_MAX_DURATION_MS
    let consecutiveFailures = 0
    console.debug('[ChatUI] Poll started — generation', generation, 'waiting for assistant msg', assistantMsgId)

    const poll = () => {
      if (pollGenerationRef.current !== generation) return
      if (Date.now() > maxTime) {
        console.warn('[ChatUI] Poll timed out after 30 minutes')
        pollActiveRef.current = false
        pollTimerRef.current = null
        setTransientNotice('')
        setHistoryFailed(true)
        setError(POLL_TIMEOUT_ERROR)
        return
      }
      pollTimerRef.current = null
      fetchMessages()
        .then(({ history, generation: historyGeneration }) => {
          if (pollGenerationRef.current !== generation || !historyIsCurrent(historyGeneration)) return
          consecutiveFailures = 0
          setError(prev => (prev === GATEWAY_HISTORY_ERROR || prev === POLL_TIMEOUT_ERROR ? '' : prev))
          applyHistoryResponse(history, { updateSession: 'if-available', ensurePoll: false })
          const msgs = history.messages
          const stillPending = assistantMsgId !== null
            ? msgs.some(m => m.id === assistantMsgId && m.status === 'pending')
            : msgs.some(m => m.role === 'assistant' && m.status === 'pending')
          if (!stillPending && !recoveringSendRef.current) {
            console.debug('[ChatUI] Poll completed — assistant response received')
            pollActiveRef.current = false
            pollTimerRef.current = null
          } else {
            pollTimerRef.current = setTimeout(poll, POLL_INTERVAL_MS)
          }
        })
        .catch((err) => {
          if (pollGenerationRef.current !== generation || clearingRef.current || !mountedRef.current) return
          logChatTransportError('Chat poll', err, sessionChoiceRef.current, pendingSinceMs())
          if (!isTransientTransportError(err)) {
            pollActiveRef.current = false
            pollTimerRef.current = null
            setHistoryFailed(true)
            setTransientNotice('')
            setError(formatChatError(err, 'Failed to sync chat', GATEWAY_HISTORY_ERROR))
            return
          }
          consecutiveFailures++
          setTransientNotice(
            recoveringSendRef.current ? GATEWAY_SEND_RECOVERY_NOTICE : GATEWAY_TURN_SYNC_NOTICE,
          )
          const delay = Math.min(POLL_INTERVAL_MS * consecutiveFailures, POLL_MAX_BACKOFF_MS)
          pollTimerRef.current = setTimeout(poll, delay)
        })
    }

    // Start after short delay to give SSE a chance first
    pollTimerRef.current = setTimeout(poll, initialDelayMs)
  }, [fetchMessages, cancelPoll, historyIsCurrent, applyHistoryResponse, pendingSinceMs])
  startPollRef.current = startPollForResponse

  // History is readable without creating a workspace or AI session.
  useEffect(() => {
    let ignore = false
    const generation = historyGenerationRef.current
    setLoadingHistory(true)
    setHistoryFailed(false)
    fetchMessages()
      .then(({ history: res }) => {
        if (ignore || !historyIsCurrent(generation)) return
        applyHistoryResponse(res, { updateSession: 'if-available' })
        console.info('[ChatUI] Chat history loaded, active session:', !!res.active_session)
      })
      .catch(err => {
        if (!ignore && historyIsCurrent(generation)) {
          logChatTransportError('Initial history load', err, sessionChoiceRef.current, null)
          setHistoryFailed(true)
          setError(formatChatError(err, 'Failed to load chat history', GATEWAY_HISTORY_ERROR))
        }
      })
      // Not generation-gated: a send or a sync can invalidate this fetch, and the
      // spinner must still clear once the initial load has settled.
      .finally(() => { if (!ignore && mountedRef.current) setLoadingHistory(false) })
    return () => { ignore = true }
  }, [fetchMessages, historyRetry, historyIsCurrent, applyHistoryResponse])

  const initServerSession = useCallback(async (): Promise<SessionChoice | null> => {
    if (!serverManagedModel || !serverConfigured) return null
    if (startInFlightRef.current) return null
    startInFlightRef.current = true
    setStarting(true)
    setError('')
    try {
      const result = await api.post<{
        ready?: boolean
        session_id?: string
        ai_provider?: string
        ai_model?: string
        active_session_version?: string
      }>(`${apiBasePath}/init`, {
        ...(initExtraBodyRef.current ?? {}),
        ai_provider: defaultProvider,
        ai_model: defaultModel,
        credential_source: 'server',
      })
      if (!mountedRef.current) return null
      if (result.ready === false || !result.session_id) {
        throw new Error('Chat session unavailable. Check Server Settings and try again.')
      }
      const choice: SessionChoice = {
        provider: result.ai_provider || defaultProvider,
        model: result.ai_model || defaultModel,
        credentialSource: 'server',
      }
      confirmedInitRef.current = true
      if (typeof result.active_session_version === 'string') {
        sessionVersionRef.current = result.active_session_version
      }
      setSessionChoice(choice)
      setSessionStarted(true)
      console.info('[ChatUI] Server-managed chat session confirmed')
      return choice
    } catch (err) {
      if (!mountedRef.current) return null
      logChatTransportError('Server-managed chat init', err, { provider: defaultProvider, model: defaultModel, credentialSource: 'server' }, null)
      setError(formatChatError(err, 'Failed to start chat', GATEWAY_ACTION_ERROR))
      return null
    } finally {
      startInFlightRef.current = false
      if (mountedRef.current) setStarting(false)
    }
  }, [apiBasePath, defaultModel, defaultProvider, initExtraBodyRef, serverConfigured, serverManagedModel])

  // Auto-initialize once per configured server pair after initial history loads.
  useEffect(() => {
    if (!serverManagedModel) return
    if (!serverConfigured || loadingHistory || historyFailed || clearing || sessionStarted) return
    const pairKey = `${defaultProvider}::${defaultModel}`
    if (serverAutoInitKeyRef.current === pairKey) return
    serverAutoInitKeyRef.current = pairKey
    void initServerSession()
  }, [serverManagedModel, serverConfigured, loadingHistory, historyFailed, clearing, sessionStarted, defaultProvider, defaultModel, initServerSession])

  // Keep server-managed sessionChoice synced if live settings change the pair.
  useEffect(() => {
    if (!serverManagedModel || !serverConfigured) return
    setSessionChoice(prev => {
      if (!prev) return prev
      if (prev.provider === defaultProvider && prev.model === defaultModel && prev.credentialSource === 'server') {
        return prev
      }
      return { provider: defaultProvider, model: defaultModel, credentialSource: 'server' }
    })
  }, [serverManagedModel, serverConfigured, defaultProvider, defaultModel])

  const handleStart = async () => {
    if (startInFlightRef.current || confirmedInitRef.current || starting || clearing || loadingHistory || historyFailed || sessionStarted || !validPair) return
    startInFlightRef.current = true
    setStarting(true)
    setInitStepIndex(0)
    setPrepPhase(null)
    setError('')
    console.info('[ChatUI] Starting chat session')
    // A 202 hands the wait to `settlePreparation`: `starting` must survive this
    // function's `finally` or Start becomes clickable again mid-preparation.
    const startGeneration = historyGenerationRef.current
    const startSettleMarker = settleMarkerRef.current
    try {
      const effectiveThinkingLevel =
        isModelReasoningSupported(providers, aiProvider, aiModel) === false
          ? 'off'
          : thinkingLevel || 'off'
      const result = await api.post<{
        ready: boolean
        session_id?: string
        preparing?: { phase: string; detail: string } | null
      }>(`${apiBasePath}/init`, {
        ...(initExtraBodyRef.current ?? {}),
        ai_provider: aiProvider,
        ai_model: aiModel,
        thinking_level: effectiveThinkingLevel,
      })
      if (!mountedRef.current) return
      if (!result.ready || !result.session_id) {
        // A 202 means the server is preparing the workspace: there is nothing to
        // report as unavailable, and the phase list is the progress.
        if (result.preparing) {
          // The 202 is the server saying a preparation is running, and it owns
          // `starting` before any generation check: a sync that raced this
          // request was answered before the server registered the preparation,
          // so its "no preparing" cannot be read as "already ended". But a sync
          // that reported the preparation's end after this POST began already
          // answered it — nothing re-syncs, so taking Start here would leave it
          // disabled until a reload. Only the phase text is generation-gated — a
          // newer one must not be rewound.
          if (settleMarkerRef.current === startSettleMarker) prepRunningRef.current = true
          if (historyGenerationRef.current === startGeneration) {
            setPrepPhase(result.preparing)
            setInitStepIndex(0)
          }
          console.info('[ChatUI] Chat preparation started in the background')
          return
        }
        throw new Error('Chat session unavailable. Clear chat and Start a new session.')
      }
      confirmedInitRef.current = true
      setSessionChoice({ provider: aiProvider, model: aiModel, credentialSource: '', thinkingLevel })
      setSessionStarted(true)
      setInitStepIndex(1)
      console.info('[ChatUI] Chat session confirmed')
      try {
        const { history, generation } = await fetchMessages()
        if (!historyIsCurrent(generation)) return
        setMessages(history.messages)
        onHistoryLoadedRef.current?.(history as unknown as Record<string, unknown>)
        if (history.active_session) {
          sessionVersionRef.current = history.active_session_version
          // The server decides both source and effective (clamped) thinking level;
          // active_session omits thinking_level when effective level is 'off'.
          setSessionChoice((choice) => choice && {
            ...choice,
            credentialSource: history.active_session!.credential_source,
            thinkingLevel: history.active_session!.thinking_level || 'off',
          })
        }
        setPrepPhase(history.preparing ?? null)
        setInitStepIndex(2)
        console.info('[ChatUI] Chat history loaded after start')
      } catch (err) {
        if (!mountedRef.current || clearingRef.current) return
        logChatTransportError('Post-start history load', err, sessionChoiceRef.current, null)
        setHistoryFailed(true)
        setError(formatChatError(err, 'Failed to load chat history', GATEWAY_HISTORY_ERROR))
      }
    } catch (err) {
      if (!mountedRef.current) return
      logChatTransportError('Chat start', err, sessionChoiceRef.current, null)
      setError(formatChatError(err, 'Failed to start chat', GATEWAY_ACTION_ERROR))
    } finally {
      startInFlightRef.current = false
      // A handed-off preparation still owns the spinner: `settlePreparation` is
      // the only thing that ends one, and it clears this ref first.
      if (mountedRef.current && !prepRunningRef.current) setStarting(false)
    }
  }

  const handleStartRef = useLatestRef(handleStart)

  // Re-invoke POST /init on an already-active session when autoStartAndSend carries
  // initExtraBody so the server applies extra context before sending.
  const syncExtraInit = useCallback(async (choice: SessionChoice, key: string) => {
    if (startInFlightRef.current) return
    startInFlightRef.current = true
    setStarting(true)
    setError('')
    const startGeneration = historyGenerationRef.current
    const startSettleMarker = settleMarkerRef.current
    try {
      const result = await api.post<{
        ready?: boolean
        session_id?: string
        preparing?: { phase: string; detail: string } | null
      }>(`${apiBasePath}/init`, {
        ...(initExtraBodyRef.current ?? {}),
        ai_provider: choice.provider,
        ai_model: choice.model,
        thinking_level: choice.thinkingLevel || 'off',
      })
      if (!mountedRef.current) return
      if (!result.ready && result.preparing) {
        if (settleMarkerRef.current === startSettleMarker) prepRunningRef.current = true
        if (historyGenerationRef.current === startGeneration) {
          setPrepPhase(result.preparing)
          setInitStepIndex(0)
        }
      }
    } catch (err) {
      if (!mountedRef.current) return
      autoSentKeyRef.current = key
      logChatTransportError('Chat init sync', err, choice, null)
      setError(formatChatError(err, 'Failed to prepare chat session', GATEWAY_ACTION_ERROR))
    } finally {
      startInFlightRef.current = false
      if (mountedRef.current && !prepRunningRef.current) setStarting(false)
    }
  }, [apiBasePath, initExtraBodyRef])

  // Cleanup repos when leaving chat (keep sessions). Server-managed support chat has no /close endpoint.
  useEffect(() => {
    if (serverManagedModel) return
    return () => {
      // Fire-and-forget cleanup — don't await
      api.post(`${apiBasePath}/close`, {}).catch(() => {})
    }
  }, [apiBasePath, serverManagedModel])

  // Multiplexed SSE: listen for chat message updates (AI responses)
  const fetchMessagesRef = useRef(fetchMessages)
  fetchMessagesRef.current = fetchMessages
  const cancelPollRef = useRef(cancelPoll)
  cancelPollRef.current = cancelPoll
  // Stop the response poll on unmount — without this the leaked timer keeps
  // issuing history GETs for up to 5 minutes after leaving the chat page.
  useEffect(() => cancelPollRef.current, [])
  const historyIsCurrentRef = useRef(historyIsCurrent)
  historyIsCurrentRef.current = historyIsCurrent

  const syncHistory = useCallback(() => {
    if (clearingRef.current) {
      if (preflightRef.current) historyGenerationRef.current++
      return
    }
    const generation = ++historyGenerationRef.current
    fetchMessagesRef.current()
      .then(({ history }) => {
        if (!historyIsCurrentRef.current(generation)) return
        setError(prev => (prev === GATEWAY_HISTORY_ERROR || prev === POLL_TIMEOUT_ERROR ? '' : prev))
        // SSE delivered this sync cleanly — keep polling off unless send-recovery
        // still needs another check.
        applyHistoryResponse(history, { updateSession: 'always', ensurePoll: false })
        setLoadingHistory(false)
        console.info('[ChatUI] Chat synchronized, active session:', !!history.active_session)
      })
      .catch((err) => {
        if (!historyIsCurrentRef.current(generation)) return
        logChatTransportError('Chat sync', err, sessionChoiceRef.current, pendingSinceMs())
        setLoadingHistory(false)
        // A gateway 5xx or dropped connection while a turn is in flight is a
        // transient failure of the reporting path, not of the server-side turn:
        // keep the pending state alive and start fallback polling so the reply
        // appears without a manual reload.
        const turnActive = pendingAssistantRef.current !== null || recoveringSendRef.current
        if (turnActive && isTransientTransportError(err)) {
          setTransientNotice(
            recoveringSendRef.current ? GATEWAY_SEND_RECOVERY_NOTICE : GATEWAY_TURN_SYNC_NOTICE,
          )
          if (!pollActiveRef.current) {
            startPollRef.current(pendingAssistantRef.current?.id ?? null, POLL_INTERVAL_MS)
          }
          return
        }
        setHistoryFailed(true)
        setError(formatChatError(err, 'Failed to sync chat', GATEWAY_HISTORY_ERROR))
      })
  }, [applyHistoryResponse, pendingSinceMs])
  syncHistoryRef.current = syncHistory

  const chatEvents = useMemo(() => ({
    'chat-changed': () => {
      console.debug('[ChatUI] SSE chat-changed received, cancelling poll')
      cancelPollRef.current()
      syncHistory()
    },
  }), [syncHistory])

  const chatSseOnReconnect = useCallback(() => {
    console.debug('[ChatUI] SSE reconnected, cancelling poll')
    cancelPollRef.current()
    syncHistory()
  }, [syncHistory])

  useSSE(sseTopic, chatEvents, { onReconnect: chatSseOnReconnect })

  const scrollToBottom = useCallback(() => {
    const el = messagesContainerRef.current
    if (!el) return
    const target = Math.max(0, el.scrollHeight - el.clientHeight)
    if (Math.abs(el.scrollTop - target) > 1) {
      programmaticScrollTopRef.current = target
      el.scrollTop = target
    }
    lastScrollTopRef.current = el.scrollTop
  }, [])

  const handleMessagesScroll = useCallback(() => {
    const el = messagesContainerRef.current
    if (!el) return
    const currentTop = el.scrollTop
    if (programmaticScrollTopRef.current !== null) {
      const expectedTop = programmaticScrollTopRef.current
      programmaticScrollTopRef.current = null
      if (Math.abs(currentTop - expectedTop) <= 1) {
        lastScrollTopRef.current = currentTop
        return
      }
    }
    const distanceFromBottom = el.scrollHeight - currentTop - el.clientHeight
    const scrolledUp = currentTop < lastScrollTopRef.current
    lastScrollTopRef.current = currentTop
    if (scrolledUp && distanceFromBottom > SCROLL_UP_EPSILON_PX) {
      pinnedToBottomRef.current = false
    } else {
      pinnedToBottomRef.current = distanceFromBottom <= AUTO_SCROLL_BOTTOM_THRESHOLD_PX
    }
  }, [])

  const handleMessagesWheel = useCallback((e: WheelEvent<HTMLDivElement>) => {
    const el = messagesContainerRef.current
    if (!el) return
    if (e.deltaY < 0 && el.scrollHeight > el.clientHeight) {
      // Unpin immediately so an animation-frame streaming delta cannot snap
      // back down before the browser dispatches the corresponding scroll event.
      pinnedToBottomRef.current = false
    }
  }, [])

  useLayoutEffect(() => {
    resetScrollPin()
  }, [apiBasePath, resetScrollPin])

  // Sticky-bottom auto-scroll: follow initial load, explicit user sends,
  // transient busy rows, and streamed deltas only while pinned at the bottom.
  useLayoutEffect(() => {
    if (!pinnedToBottomRef.current) return
    scrollToBottom()
  }, [messages, sending, recoveringSend, streamTexts, loadingHistory, scrollToBottom])

  const sendMessage = useCallback(async (
    rawText: string,
    { clearComposer = false }: { clearComposer?: boolean } = {},
  ) => {
    const trimmed = rawText.trim()
    if (serverManagedModel) {
      if (!trimmed || !serverConfigured || clearing || sendBusy || starting || sendInFlightRef.current) return
    } else if (!trimmed || !sessionStarted || clearing || sendBusy || sendInFlightRef.current) {
      return
    }
    sendInFlightRef.current = true
    let activeChoice = sessionChoice
    if (serverManagedModel && !sessionStarted) {
      activeChoice = await initServerSession()
      if (!activeChoice || !mountedRef.current) {
        sendInFlightRef.current = false
        return
      }
    } else if (serverManagedModel && !activeChoice) {
      activeChoice = { provider: defaultProvider, model: defaultModel, credentialSource: 'server' }
    }
    const prevMaxId = messagesRef.current.reduce((max, m) => Math.max(max, m.id), 0)
    const sendStartedAt = Date.now()
    // A history fetch started before this send carries a snapshot without the
    // optimistic row; invalidate it so its late arrival cannot drop the row and
    // re-enable the composer mid-turn.
    historyGenerationRef.current++
    pinnedToBottomRef.current = true
    setSending(true)
    console.info('[ChatUI] Sending message')
    setError('')
    setTransientNotice('')
    if (clearComposer) setInput('')

    try {
      const sendPayload = serverManagedModel
        ? {
            message: trimmed,
            ...(activeChoice && {
              ai_provider: activeChoice.provider,
              ai_model: activeChoice.model,
              credential_source: 'server',
            }),
          }
        : {
            message: trimmed,
            ...(activeChoice && { ai_provider: activeChoice.provider, ai_model: activeChoice.model }),
          }
      const res = await api.post<{
        user_message?: { id: number; role?: string; content?: string; username?: string; status?: string }
        message_id?: number
        assistant_message_id: number
      }>(apiBasePath, sendPayload)

      if (!mountedRef.current) return
      const userMsgId = res.user_message?.id ?? res.message_id
      const userMsgUsername = res.user_message?.username ?? authUsername
      // Insert both rows now so the busy bubble is visible before any refetch lands.
      setMessages(prev => {
        const additions: ChatMessage[] = []
        // Dedupe by id on both rows: an SSE sync may have beaten the POST response,
        // and replacing a synced row would downgrade a finished reply to pending.
        if (typeof userMsgId === 'number' && !prev.some(m => m.id === userMsgId)) {
          additions.push({
            id: userMsgId,
            job_id: '',
            role: 'user',
            content: trimmed,
            username: userMsgUsername,
            ai_provider: '',
            ai_model: '',
            status: 'completed',
            created_at: new Date().toISOString(),
          })
        }
        if (typeof res.assistant_message_id === 'number' && !prev.some(m => m.id === res.assistant_message_id)) {
          additions.push({
            id: res.assistant_message_id,
            job_id: '',
            role: 'assistant',
            content: '',
            status: 'pending',
            created_at: new Date().toISOString(),
            ai_provider: activeChoice?.provider ?? '',
            ai_model: activeChoice?.model ?? '',
            username: userMsgUsername,
          })
        }
        return additions.length ? [...prev, ...additions] : prev
      })

      // Start polling fallback in case SSE connection is dead
      startPollForResponse(res.assistant_message_id)
    } catch (err) {
      if (!mountedRef.current) return
      logChatTransportError('Chat send', err, activeChoice ?? sessionChoiceRef.current, sendStartedAt)
      if (isTransientTransportError(err)) {
        // The server may already have persisted the turn and pushed it over SSE
        // before the gateway timed out or dropped the connection: never encourage
        // a duplicate send until history confirms whether this message landed.
        if (hasSubmittedUserMessage(messagesRef.current, prevMaxId, trimmed)) {
          const pending = pendingAssistantRef.current
          if (pending && !pollActiveRef.current) startPollForResponse(pending.id)
          return
        }
        pendingSendRef.current = { content: trimmed, prevMaxId, startedAt: sendStartedAt, cleanChecks: 0 }
        recoveringSendRef.current = true
        setRecoveringSend(true)
        setTransientNotice(GATEWAY_SEND_RECOVERY_NOTICE)
        startPollForResponse(null, POLL_RECOVERY_DELAY_MS)
        return
      }
      setError(formatChatError(err, 'Failed to send message', GATEWAY_ACTION_ERROR))
      if (clearComposer) setInput(trimmed)
    } finally {
      sendInFlightRef.current = false
      if (mountedRef.current) setSending(false)
    }

    if (clearComposer) inputRef.current?.focus()
  }, [apiBasePath, authUsername, defaultModel, defaultProvider, initServerSession, serverConfigured, serverManagedModel, sessionChoice, sessionStarted, clearing, sendBusy, starting, startPollForResponse])

  const handleSend = useCallback((e?: FormEvent) => {
    e?.preventDefault()
    void sendMessage(input, { clearComposer: true })
  }, [input, sendMessage])

  // Auto-initialize (if needed) and send a structured launch message once per key.
  useEffect(() => {
    if (!autoStartAndSend) return
    const { key, message } = autoStartAndSend
    const trimmed = message.trim()
    if (!trimmed || autoSentKeyRef.current === key) return
    if (loadingHistory || historyFailed || clearing || sendBusy || starting || Boolean(prepPhase)) return

    if (!sessionStarted) {
      if (autoInitKeyRef.current === key || startInFlightRef.current) return
      if (serverManagedModel) {
        if (!serverConfigured) return
        autoInitKeyRef.current = key
        void initServerSession()
      } else if (validPair) {
        autoInitKeyRef.current = key
        void handleStartRef.current()
      }
      return
    }

    const extra = initExtraBodyRef.current
    const hasExtraInit = Boolean(extra && Object.keys(extra).length > 0)
    if (hasExtraInit && !serverManagedModel && sessionChoice && autoInitKeyRef.current !== key && !startInFlightRef.current) {
      autoInitKeyRef.current = key
      void syncExtraInit(sessionChoice, key)
      return
    }

    autoSentKeyRef.current = key
    void sendMessage(trimmed)
  }, [
    autoStartAndSend,
    clearing,
    handleStartRef,
    historyFailed,
    initExtraBodyRef,
    initServerSession,
    loadingHistory,
    prepPhase,
    sendBusy,
    sendMessage,
    serverConfigured,
    serverManagedModel,
    sessionChoice,
    sessionStarted,
    starting,
    syncExtraInit,
    validPair,
  ])

  const copyMessage = useCallback(async (content: string, msgId: number) => {
    try {
      await navigator.clipboard.writeText(content)
      setCopiedMsgId(msgId)
      setTimeout(() => setCopiedMsgId(null), 2000)
    } catch { /* clipboard not available */ }
  }, [])

  const copyAllMessages = useCallback(async () => {
    const text = messages
      .filter(m => m.content && m.status !== 'pending')
      .map(m => `${m.role === 'user' ? `**${m.username || 'User'}:**` : m.role === 'system' ? '**Server notice:**' : '**Assistant:**'}\n${m.content}`)
      .join('\n\n---\n\n')
    try {
      await navigator.clipboard.writeText(text)
      setCopiedAll(true)
      setTimeout(() => setCopiedAll(false), 2000)
    } catch { /* clipboard not available */ }
  }, [messages])

  const handleNewSession = useCallback(async () => {
    // A clear must not overtake the Start request it cannot see yet: before
    // the 202, the server has no preparation to answer 425, so a DELETE here
    // would be followed by the session this Start is about to create.
    if (startInFlightRef.current || clearingRef.current || clearing || sendInFlightRef.current) return
    clearingRef.current = true
    historyGenerationRef.current++
    setClearing(true)
    setError('')
    let resync = false
    try {
      // This preflight catches visible changes; only a server-side conditional DELETE can
      // protect an identical replacement or a session created after this GET.
      preflightRef.current = true
      const { history, generation } = await fetchMessages()
      preflightRef.current = false
      const active = history.active_session
      if (!mountedRef.current || historyGenerationRef.current !== generation) {
        resync = true
        console.info('[ChatUI] New Session cancelled: history changed during preflight')
        return
      }
      const versionMismatch =
        sessionVersionRef.current !== null &&
        history.active_session_version !== sessionVersionRef.current
      const sessionChanged = serverManagedModel
        ? (active !== undefined && Boolean(active) !== sessionStarted) || versionMismatch
        : Boolean(active) !== sessionStarted ||
          (active &&
            (!sessionChoice ||
              active.ai_provider !== sessionChoice.provider ||
              active.ai_model !== sessionChoice.model ||
              active.credential_source !== sessionChoice.credentialSource ||
              sessionVersionRef.current !== history.active_session_version))
      if (sessionChanged) {
        setMessages(history.messages)
        if (active !== undefined || !serverManagedModel) {
          applySession(active, history.active_session_version)
        } else {
          sessionVersionRef.current = history.active_session_version
        }
        onHistoryLoadedRef.current?.(history as unknown as Record<string, unknown>)
        console.info('[ChatUI] New Session cancelled: active session changed in another tab')
        return
      }
      await api.delete(apiBasePath, undefined, { headers: { 'If-Match': history.active_session_version } })
      historyGenerationRef.current++
      confirmedInitRef.current = false
      prepRunningRef.current = false
      pendingSendRef.current = null
      recoveringSendRef.current = false
      setRecoveringSend(false)
      setTransientNotice('')
      setStarting(false)
      cancelPoll()
      setSessionStarted(false)
      setSessionChoice(null)
      sessionVersionRef.current = null
      resetScrollPin()
      setMessages([])
      onHistoryLoadedRef.current?.({ messages: [], proposals: [], active_session_version: '', processing: false })
      console.info('[ChatUI] Chat session cleared')
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        resync = true
        setError('Chat session changed in another tab. History refreshed; review it before clearing again.')
        console.info('[ChatUI] Chat clear conflict, refreshing history')
      } else {
        logChatTransportError('Chat clear', err, sessionChoiceRef.current, null)
        setError(formatChatError(err, 'Failed to clear chat', GATEWAY_ACTION_ERROR))
      }
    } finally {
      preflightRef.current = false
      clearingRef.current = false
      setClearing(false)
      if (resync && mountedRef.current) syncHistory()
    }
  }, [apiBasePath, cancelPoll, clearing, fetchMessages, onHistoryLoadedRef, serverManagedModel, sessionStarted, sessionChoice, applySession, syncHistory, resetScrollPin])

  const handleAbort = useCallback(async () => {
    try {
      await api.post(`${apiBasePath}/abort`, {})
      cancelPoll()
      setTransientNotice('')
      setMessages(prev => prev.map(m =>
        m.status === 'pending'
          ? { ...m, status: 'failed' as const, content: 'Aborted by user.' }
          : m
      ))
    } catch (err) {
      if (!mountedRef.current) return
      // A refused abort leaves the server row pending, so the turn really is still
      // running: say why, keep the bubble ticking, and let the completion sync
      // restore the composer. Flipping locally would re-enable it for the few
      // seconds until the next sync put the pending row back.
      logChatTransportError('Chat abort', err, sessionChoiceRef.current, pendingSinceMs())
      setError(formatChatError(err, 'Failed to stop the reply', GATEWAY_ACTION_ERROR))
    }
  }, [apiBasePath, cancelPoll, pendingSinceMs])

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      handleSend()
    }
  }

  return (
    <TooltipProvider delayDuration={200}>
      <div className={isDrawer ? 'flex flex-col h-full min-h-0 min-w-0' : 'flex flex-col h-[calc(100vh-6rem)] min-w-0'}>
        {/* Header */}
        <div className={`flex flex-wrap items-center justify-between gap-x-4 gap-y-2 border-b border-border-muted shrink-0 ${isDrawer ? 'px-4 py-2' : 'px-6 py-3'}`}>
          {header ? <div className="min-w-0 grow basis-[240px] max-w-full">{header}</div> : <div />}
          <div className="flex flex-wrap items-center gap-2 min-w-0 max-w-full">
            {!serverManagedModel && (sessionStarted ? (
              <span className="min-w-0 break-words text-xs text-text-secondary">{sessionChoice
                ? `${formatProviderModelLabel(sessionChoice.provider, sessionChoice.model, originalIds, ' / ', providerLabels)}${sessionChoice.credentialSource === 'server' ? ' · Server' : ' · User'}${sessionChoice.thinkingLevel && sessionChoice.thinkingLevel !== 'off' ? ` · Thinking: ${sessionChoice.thinkingLevel}` : ''}`
                : 'Existing session · selection pinned by server'}</span>
            ) : <div className="flex flex-col items-start gap-1 min-w-0 max-w-full">
              <div className="flex flex-wrap items-start gap-2 max-w-full">
                <div className="w-[160px] max-w-full"><AnalysisProviderSelect value={aiProvider} onChange={(v) => setAiPair(v, '')} forceServer={false} /></div>
                <div className="w-[220px] max-w-full"><AnalysisModelSelect provider={aiProvider} value={aiModel} onChange={(model) => setAiPair(aiProvider, model, { commit: false })} onCommit={(model) => setAiPair(aiProvider, model)} forceServer={false} hideNotice /></div>
                <div className="w-[140px] max-w-full">
                  <ThinkingLevelPicker
                    value={thinkingLevel}
                    onChange={setThinkingLevel}
                    provider={aiProvider}
                    model={aiModel}
                    label="Chat thinking level"
                    compact
                  />
                </div>
                <Button
                  size="sm"
                  className="shrink-0"
                  onClick={handleStart}
                  disabled={!validPair || starting || clearing || loadingHistory || historyFailed}
                  aria-label="Start Chat"
                >
                  {starting ? <Loader2 className="h-4 w-4 animate-spin" /> : 'Start Chat'}
                </Button>
              </div>
              {/* Below the whole provider+model row, so it cannot distort the controls. */}
              <AnalysisModelNotice provider={aiProvider} forceServer={false} />
            </div>)}
            <div className="flex items-center gap-2 shrink-0">
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    variant="ghost"
                    size="sm"
                    className="h-7 px-2"
                    onClick={copyAllMessages}
                    disabled={messages.length === 0}
                    aria-label="Copy all messages"
                  >
                    {copiedAll ? <Check className="h-3.5 w-3.5 text-signal-green" /> : <Copy className="h-3.5 w-3.5" />}
                  </Button>
                </TooltipTrigger>
                <TooltipContent>{copiedAll ? 'Copied!' : 'Copy all messages'}</TooltipContent>
              </Tooltip>
              <Button
                variant="ghost"
                size="sm"
                className="h-7 px-3 text-xs"
                onClick={handleNewSession}
                disabled={sendBusy || clearing || loadingHistory}
              >
                New Session
              </Button>
            </div>
          </div>
        </div>

        {disabledNotice && (
          <div className={isDrawer ? 'px-4 pt-2 shrink-0' : 'px-6 pt-2 shrink-0'}>
            {disabledNotice}
          </div>
        )}
        {!serverManagedModel && !canUseServerProviders && !canUseFreeProviders && !sessionStarted && (
          <div className="px-6 pt-2">
            <CredentialAccessNotice />
          </div>
        )}
        {!serverManagedModel && !sessionStarted && !loadingHistory && (
          <p className="px-6 pt-2 text-xs text-text-tertiary" role="status">Select an available AI provider and model, then Start Chat. History remains visible until you clear it.</p>
        )}
        {!serverManagedModel && prepVisible && <div className="px-6 pt-2 text-xs" role="status">
          <p>{prepStatus}</p>
          {PREP_STEPS.map((step, i) => <StepIndicator
            key={step.phase}
            label={step.label}
            done={prepActiveIndex > i}
            active={prepActiveIndex === i} />)}
          <StepIndicator label="Load chat history" done={initStepIndex > 1} active={initStepIndex === 1} />
          <StepIndicator label="Ready" done={initStepIndex > 2} active={initStepIndex === 2} />
        </div>}

        {/* PR / MR working & review-ready status banner */}
        {showPrReadyBanner && prProposalState.latestUnanswered && (
          <div className={`shrink-0 border-b border-signal-green/30 bg-glow-green ${isDrawer ? 'px-4 py-2' : 'px-6 py-2.5'}`}>
            <a
              href={prDiffReviewPath(derivedJobId, prProposalState.latestUnanswered.proposalId)}
              target="_blank"
              rel="noopener noreferrer"
              data-testid="chat-pr-review-banner"
              className="flex items-center justify-between gap-2 rounded-md text-xs font-medium text-text-primary hover:underline"
            >
              <span className="flex min-w-0 items-center gap-2">
                <GitPullRequest className="h-4 w-4 shrink-0 text-signal-green" aria-hidden="true" />
                <span className="truncate">
                  PR / MR changes ready — Review diff &amp; comment
                  {prProposalState.latestUnanswered.diffSummary
                    ? ` (${prProposalState.latestUnanswered.diffSummary.files} ${prProposalState.latestUnanswered.diffSummary.files === 1 ? 'file' : 'files'}, +${prProposalState.latestUnanswered.diffSummary.additions} -${prProposalState.latestUnanswered.diffSummary.deletions})`
                    : ''}{' '}
                  ↗
                </span>
              </span>
            </a>
          </div>
        )}
        {showPrWorkingBanner && (
          <div
            role="status"
            data-testid="chat-pr-working-banner"
            className={`shrink-0 flex flex-wrap items-center justify-between gap-2 border-b border-border-accent bg-glow-blue text-xs text-text-primary ${isDrawer ? 'px-4 py-2' : 'px-6 py-2.5'}`}
          >
            <span className="flex items-center gap-2 font-medium">
              <Loader2 className="h-3.5 w-3.5 animate-spin text-signal-blue shrink-0" aria-hidden="true" />
              <span>Working on {prForgeLabel}…</span>
            </span>
            {prTargetRepo && (
              <span
                title={prTargetRepo}
                className="inline-flex max-w-xs truncate rounded-full border border-border-default bg-surface-elevated px-2.5 py-0.5 font-mono text-[11px] text-text-secondary"
              >
                {repoNameFromUrl(prTargetRepo)}
              </span>
            )}
          </div>
        )}

        {/* State transitions only — never the ticking label, which would re-announce every second. */}
        <span className="sr-only" role="status">
          {sending ? 'Sending message' : recoveringSend ? 'Reconnecting to check your message' : hasPending ? 'Waiting for the reply' : ''}
        </span>

        {/* Messages area */}
        <div
          ref={messagesContainerRef}
          onScroll={handleMessagesScroll}
          onWheel={handleMessagesWheel}
          className={isDrawer ? 'flex-1 flex flex-col overflow-y-auto px-4 py-3 space-y-3 min-h-0' : 'flex-1 flex flex-col overflow-y-auto px-6 py-4 space-y-4'}
        >
          {loadingHistory && <p className="text-sm text-text-tertiary">Loading chat history...</p>}
          {!loadingHistory && messages.length === 0 && !sending && !recoveringSend && (
            <div className="flex flex-col items-center justify-center flex-1 text-text-tertiary text-center">
              <Bot className="h-12 w-12 mb-3 opacity-30" />
              <p className="text-sm">{emptyMessage}</p>
              {emptySubtitle && <p className="text-xs mt-1">{emptySubtitle}</p>}
            </div>
          )}
          {messages.map((msg, idx) => {
            if (msg.status === 'pending') {
              return (
                <ChatBusyRow
                  key={msg.id}
                  label={thinkingBusyLabel}
                  since={parseApiTimestamp(msg.created_at)}
                  canStop={canStop}
                  onStop={handleAbort}
                  text={streamTexts[msg.id] ?? ''}
                />
              )
            }
            if (msg.role === 'system') {
              // Server-written notice (an issue or PR/MR preview the user is asked
              // to confirm): rendered verbatim, never as the assistant's words.
              const consent = parseChatConsentNotice(msg)
              const hasLaterUserMessage = consent
                ? messages.some((m, i) => i > idx && m.role === 'user')
                : false
              const showConsentActions = Boolean(consent && !hasLaterUserMessage && !sending && !clearing)
              const consentActionDisabled = serverManagedModel
                ? !serverConfigured || sendBusy || starting
                : !sessionStarted || sendBusy || starting
              const openDiffLink =
                consent?.isPrProposal && derivedJobId ? (
                  <Button asChild variant="outline" size="sm">
                    <a
                      href={prDiffReviewPath(derivedJobId, consent.proposalId)}
                      target="_blank"
                      rel="noopener noreferrer"
                      data-testid={`chat-open-diff-${consent.proposalId}`}
                    >
                      Open Diff &amp; Comment ↗
                    </a>
                  </Button>
                ) : null
              return (
                <div
                  key={msg.id}
                  className="rounded-lg border border-border-default bg-surface-elevated px-4 py-3 text-sm text-text-secondary"
                >
                  <div className="flex items-center gap-2 text-[10px] uppercase tracking-widest text-text-tertiary">
                    <Info className="h-3 w-3" />
                    Server notice
                  </div>
                  <div className="mt-2 whitespace-pre-wrap break-words">
                    <LinkedText text={msg.content} repoUrls={EMPTY_REPO_URLS} />
                  </div>
                  {showConsentActions && consent ? (
                    <div
                      data-testid={`chat-consent-actions-${consent.proposalId}`}
                      className="mt-3 flex flex-wrap items-center gap-2 border-t border-border-muted pt-3"
                    >
                      <Button
                        type="button"
                        size="sm"
                        disabled={consentActionDisabled}
                        onClick={() => void sendMessage(consent.code)}
                      >
                        <Check className="h-3.5 w-3.5 mr-1" />
                        Approve
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={consentActionDisabled}
                        onClick={() => void sendMessage(CHAT_CONSENT_REJECT_MESSAGE)}
                      >
                        <X className="h-3.5 w-3.5 mr-1" />
                        Reject
                      </Button>
                      {openDiffLink}
                    </div>
                  ) : openDiffLink ? (
                    <div className="mt-3 flex flex-wrap items-center gap-2 border-t border-border-muted pt-3">
                      {openDiffLink}
                    </div>
                  ) : null}
                  <div className="mt-2 text-[10px] text-text-tertiary">
                    {formatTimestamp(msg.created_at)}
                  </div>
                </div>
              )
            }
            const extras = renderMessageExtras?.(msg)
            const bubbleRow = (
              <div
                key={extras ? undefined : msg.id}
                className={`flex gap-3 ${msg.role === 'user' ? 'justify-end' : 'justify-start'}`}
              >
                {msg.role === 'assistant' && (
                  <div className="shrink-0 mt-1">
                    <div className="h-7 w-7 rounded-full bg-accent-blue/15 flex items-center justify-center">
                      <Bot className="h-4 w-4 text-accent-blue" />
                    </div>
                  </div>
                )}
                <div
                  className={`${isDrawer ? 'max-w-[85%]' : 'max-w-[75%]'} rounded-lg px-4 py-3 text-sm ${
                    msg.role === 'user'
                      ? 'bg-accent-blue/15 text-text-primary'
                      : msg.status === 'failed'
                        ? 'bg-signal-red/10 text-signal-red border border-signal-red/20'
                        : 'bg-surface-elevated text-text-secondary'
                  }`}
                >
                  {msg.role === 'assistant' ? (
                    <ChatMarkdown content={msg.content} />
                  ) : (
                    <div className="whitespace-pre-wrap break-words">
                      <LinkedText text={msg.content} repoUrls={EMPTY_REPO_URLS} />
                    </div>
                  )}
                  <div className="flex items-center justify-between mt-2">
                    <div className="flex items-center gap-2 text-[10px] text-text-tertiary">
                      {msg.role === 'user' && msg.username && <span>{msg.username}</span>}
                      {msg.role === 'assistant' && msg.ai_provider && (
                        <span>{formatProviderModelLabel(msg.ai_provider, msg.ai_model, originalIds, ' / ', providerLabels)}</span>
                      )}
                      {msg.status === 'failed' && <span className="text-signal-red">Failed</span>}
                      <span>{formatTimestamp(msg.created_at)}</span>
                    </div>
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          className="text-text-tertiary hover:text-text-primary transition-colors"
                          onClick={() => copyMessage(msg.content, msg.id)}
                          aria-label="Copy message"
                        >
                          {copiedMsgId === msg.id ? <Check className="h-3 w-3 text-signal-green" /> : <Copy className="h-3 w-3" />}
                        </button>
                      </TooltipTrigger>
                      <TooltipContent>{copiedMsgId === msg.id ? 'Copied!' : 'Copy message'}</TooltipContent>
                    </Tooltip>
                  </div>
                </div>
                {msg.role === 'user' && (
                  <div className="shrink-0 mt-1">
                    <div className="h-7 w-7 rounded-full bg-surface-elevated flex items-center justify-center">
                      <User className="h-4 w-4 text-text-tertiary" />
                    </div>
                  </div>
                )}
              </div>
            )
            if (!extras) return bubbleRow
            return (
              <div key={msg.id} className="space-y-2">
                {bubbleRow}
                <div className={isDrawer ? 'pl-10 space-y-2' : 'pl-10 max-w-[75%] space-y-2'}>
                  {extras}
                </div>
              </div>
            )
          })}
          {/* Below the thread. Rendering here does not by itself keep it visible:
              the sticky-bottom scroll effect keys on `sending` and `recoveringSend` too. */}
          {sending && !hasPending && <ChatBusyRow label={sendingBusyLabel} canStop={false} onStop={handleAbort} />}
          {recoveringSend && !sending && !hasPending && (
            <ChatBusyRow
              label="Reconnecting..."
              since={pendingSendRef.current ? new Date(pendingSendRef.current.startedAt) : null}
              canStop={false}
              onStop={handleAbort}
            />
          )}
          {messagesFooter}
        </div>

        {/* Transient gateway notice — calm status while reconnecting on an active turn */}
        {transientNotice && (
          <div className={`${isDrawer ? 'px-4' : 'px-6'} py-2 flex items-center gap-2 text-xs text-signal-amber`} role="status">
            <Loader2 className="h-3.5 w-3.5 animate-spin shrink-0" />
            <p>{transientNotice}</p>
          </div>
        )}

        {/* Error */}
        {error && (
          <div className={`${isDrawer ? 'px-4' : 'px-6'} py-2 flex items-center gap-2`} role="alert">
            <p className="text-xs text-signal-red">{error}</p>
            {historyFailed && <Button size="sm" variant="ghost" onClick={() => { setError(''); setHistoryRetry(n => n + 1) }}>Retry history</Button>}
          </div>
        )}

        {/* Input area */}
        <div ref={composerRef} className={`border-t border-border-muted shrink-0 ${isDrawer ? 'px-4 py-3' : 'px-6 py-3'}`}>
          <form onSubmit={handleSend} className="flex gap-2">
            <Textarea
              ref={inputRef}
              value={input}
              onChange={e => {
                setInput(e.target.value)
                const el = e.target
                el.style.height = 'auto'
                el.style.height = `${Math.min(el.scrollHeight, 300)}px`
              }}
              onKeyDown={handleKeyDown}
              disabled={inputDisabled}
              placeholder={
                isDrawer
                  ? 'Ask a question... (Enter to send)'
                  : 'Ask a question... (Enter to send, Shift+Enter for newline)'
              }
              className="flex-1 min-h-[44px] max-h-[300px] resize-y overflow-y-auto"
              rows={1}
            />
            <Tooltip>
              <TooltipTrigger asChild>
                <span className="self-end inline-flex">
                  <Button
                    type="submit"
                    disabled={!canSend}
                    className="h-[44px] w-[44px] shrink-0"
                    aria-label={canSend ? 'Send message' : sendBlockedReason || 'Send message'}
                  >
                    <Send className="h-5 w-5" />
                  </Button>
                </span>
              </TooltipTrigger>
              {!canSend && sendBlockedReason && (
                <TooltipContent>{sendBlockedReason}</TooltipContent>
              )}
            </Tooltip>
          </form>
        </div>
      </div>
    </TooltipProvider>
  )
}
