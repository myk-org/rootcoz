import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { api, ApiError, extractApiDetail, type TestIntegrationResult } from '@/lib/api'
import { patchSearchParams, readStringParam, useUrlTextParam } from '@/lib/urlState'
import { useLatestRef } from '@/lib/useLatestRef'
import { useSSE } from '@/lib/useSSE'
import { useAuth } from '@/lib/auth'
import { formatBytes, formatUptime } from '@/lib/format'
import { triggerBlobDownload } from '@/lib/download'
import { formatTimestamp } from '@/lib/utils'
import { Card, CardContent } from '@/components/ui/card'
import { Tabs, TabsList, TabsTrigger, TabsContent } from '@/components/ui/tabs'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { Switch } from '@/components/ui/switch'
import { Checkbox } from '@/components/ui/checkbox'
import { SearchableMultiSelect } from '@/components/ui/searchable-multi-select'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import {
  Search,
  ChevronDown,
  ChevronRight,
  Eye,
  EyeOff,
  AlertTriangle,
  RotateCcw,
  Loader2,
  Clock,
  RefreshCw,
  Zap,
  Download,
  Upload,
  Database,
  X,
} from 'lucide-react'
import { PeerConfigList } from '@/components/shared/PeerConfigList'
import type { PeerConfigWithId } from '@/components/shared/PeerConfigList'
import { NON_REASONING_HINT } from '@/components/shared/ThinkingLevelPicker'
import { parsePeerConfigString, serializePeerConfigs } from '@/lib/peerConfigs'
import { ProviderSelect } from '@/components/shared/ProviderSelect'
import { ModelCombobox } from '@/components/shared/ModelCombobox'
import { TestResultBanner } from '@/components/shared/TestResultBanner'
import {
  analysisAiUnavailablePart,
  formatProviderLabel,
  isAnalysisAiAvailable,
  isModelReasoningSupported,
  refreshAdminProviderCatalog,
  useProviderCatalog,
  visibleModels,
  type AnalysisAiUnavailablePart,
  type ProviderStatus,
} from '@/lib/providerCatalog'
import { ServerProvidersCard } from '@/components/shared/ServerProvidersCard'
import { DbBackupPanel } from '@/components/shared/DbBackupPanel'
import { AdditionalReposList } from '@/components/shared/AdditionalReposList'
import type { RepoWithId } from '@/components/shared/AdditionalReposList'
import { TagFacetsEditor } from '@/components/shared/TagFacetsEditor'
import { emitSettingsChanged, isSupportChatSettingKey, onSettingsChanged } from '@/lib/supportChat'
import { parseTagFacetsJson, serializeTagFacets } from '@/lib/tagFacets'
import type {
  AiModel,
  AiModelsResponse,
  DbBackupDestinationInfo,
  ServerSetting,
  ServerSettingOptionSource as OptionSource,
  ServerStatusDisk,
  TagFacet,
} from '@/types'

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

interface CategoryGroup {
  category: string
  settings: ServerSetting[]
}

// POST /api/admin/settings/import response — sensitive values arrive masked.
interface SettingsImportResult {
  applied: Record<string, { from: string | null; to: string }>
  unchanged: string[]
  restart_required: string[]
  warnings?: string[]
  dry_run?: boolean
}

// Categories with a card-level test-connection endpoint (category -> integration id).
const TEST_INTEGRATIONS: Record<string, string> = {
  Jira: 'jira',
}

// Sections with a section-level test-connection endpoint (section id -> integration id).
const SECTION_TEST_INTEGRATIONS: Record<string, string> = {
  jenkins: 'jenkins',
  prow: 'prow',
  git_github: 'github',
  git_gitlab: 'gitlab',
  datadog: 'datadog',
  greenwave: 'greenwave',
  reportportal: 'reportportal',
}

// Legacy tab names redirected to their unified tab and target section so
// existing bookmarks and saved localStorage values land on the right place (#749, #769, #824).
const LEGACY_TAB_ALIASES: Record<string, { tab: string; section: string }> = {
  Jenkins: { tab: 'CI Sources', section: 'jenkins' },
  Prow: { tab: 'CI Sources', section: 'prow' },
  'GitHub issues': { tab: 'Git providers', section: 'git_github' },
  Analysis: { tab: 'AI & Workflows', section: 'analysis' },
}

// Jira auth methods (exactly one is selected in Server Settings; none = Jira disabled)
type JiraMethod = 'oauth' | 'basic' | 'pat' | 'atst'
// Only the choices and their labels live here: which field belongs to which
// method arrives as `visible_when` metadata from the API, so the page and the
// server can never drift apart (#585).
const JIRA_METHODS: { id: JiraMethod; label: string }[] = [
  { id: 'oauth', label: 'Atlassian OAuth (client secret / cloud ID)' },
  { id: 'basic', label: 'Email + API token' },
  { id: 'pat', label: 'PAT (Bearer)' },
  { id: 'atst', label: 'Atlassian service account token (ATST, Bearer)' },
]

// Greenwave auth modes (exactly one is persisted as greenwave_auth_mode;
// unset = exporter disabled, 'none' = enabled without credentials). Like Jira,
// only the choices and labels live here: which field belongs to which mode
// arrives as `visible_when` metadata from the API.
type GreenwaveMethod = 'bearer' | 'oidc' | 'kerberos' | 'mtls' | 'basic' | 'none' | 'sso'
const GREENWAVE_METHODS: { id: GreenwaveMethod; label: string }[] = [
  { id: 'bearer', label: 'Bearer token' },
  { id: 'oidc', label: 'OIDC (client credentials)' },
  { id: 'kerberos', label: 'Kerberos (keytab)' },
  { id: 'mtls', label: 'mTLS (client certificate)' },
  { id: 'basic', label: 'Basic (user + password)' },
  { id: 'none', label: 'None (unauthenticated)' },
  { id: 'sso', label: 'Red Hat SSO (user OIDC token)' },
]

const jiraMethodLabel = (id: JiraMethod) => JIRA_METHODS.find(m => m.id === id)!.label

function jiraSharedFieldHint(method: JiraMethod | null, setting: ServerSetting): string | undefined {
  if (!method || setting.visible_when?.key !== 'jira_auth_mode' || setting.visible_when.in.length < 2) {
    return undefined
  }
  const other = parseJiraMethod(setting.visible_when.in.find(m => m !== method))
  return other ? `Shared with the ${jiraMethodLabel(other)} method — both target the same Atlassian gateway tenant.` : undefined
}

// Per-setting hints come from backend registry metadata, plus the dynamic
// cross-method hint for Jira fields shared by multiple auth modes.
function settingHint(category: string, method: JiraMethod | null, setting: ServerSetting): string | undefined {
  if (setting.hint) return setting.hint
  return category === 'Jira' ? jiraSharedFieldHint(method, setting) : undefined
}

// Why the threshold cannot be edited while the switch is off (E2E-F34).
const LOCKOUT_OFF_HINT =
  'Lockout is disabled — this threshold is ignored until login lockout is turned on.'

// A field declaring `visible_when` renders only while the controlling setting
// holds one of its values. A mode that shares a field (atlassian_oauth_cloud_id
// and jira_oauth_ssl_verify belong to both oauth and atst) just lists both, so
// one metadata source covers every method. No field entry, no filtering.
function visibleWhenMet(setting: ServerSetting, valueOf: (key: string) => string): boolean {
  const when = setting.visible_when
  if (!when) return true
  return when.in.includes(valueOf(when.key))
}

// Value warnings delivered from backend registry metadata (#585, #663),
// rendered next to the control so non-obvious values like "0 waits forever"
// are visible without hovering.
function valueTrap(setting: ServerSetting, value: string): string | undefined {
  return setting.value_traps?.[value]
}

// How long a ?highlight= row stays marked after the audit link lands on it.
const HIGHLIGHT_MS = 2500
const HIGHLIGHT_BG_CLASS = 'bg-signal-blue/10'

// A valid method id or null ('' / anything else = unset: integration disabled).
function parseMethodId<T extends string>(ids: readonly T[], value?: string): T | null {
  return ids.includes(value as T) ? (value as T) : null
}

function parseJiraMethod(value?: string): JiraMethod | null {
  return parseMethodId(['oauth', 'basic', 'pat', 'atst'] as const, value)
}

function parseGreenwaveMethod(value?: string): GreenwaveMethod | null {
  return parseMethodId(
    ['bearer', 'oidc', 'kerberos', 'mtls', 'basic', 'none', 'sso'] as const,
    value,
  )
}

// ---------------------------------------------------------------------------
// State reducer
// ---------------------------------------------------------------------------

interface HistoryEntry {
  id: number
  key: string
  value: string
  previous_value: string | null
  action: string
  changed_by: string
  changed_at: string
}

interface PageState {
  settings: ServerSetting[]
  loading: boolean
  error: string | null
  collapsedCategories: Set<string>
  editingKey: string | null
  editValue: string
  saving: boolean
  saveError: string | null
  refreshError: string | null
  resetError: string | null
  resettingKeys: Set<string>
  revealedKeys: Set<string>
  revealedValues: Record<string, string>
  // Bumped by CLEAR_REVEALED: a reveal response whose captured generation no
  // longer matches is dropped, so a late response can't resurrect an old secret.
  revealGenerations: Record<string, number>
  historyKey: string
  history: HistoryEntry[]
  historyLoading: boolean
}

type PageAction =
  | { type: 'FETCH_START' }
  | { type: 'FETCH_SUCCESS'; settings: ServerSetting[] }
  | { type: 'FETCH_ERROR'; error: string }
  | { type: 'TOGGLE_CATEGORY'; category: string }
  | { type: 'START_EDIT'; key: string; currentValue: string }
  | { type: 'CANCEL_EDIT'; keys?: string[] }
  | { type: 'SET_EDIT_VALUE'; value: string }
  | { type: 'SAVE_START' }
  | { type: 'SAVE_SUCCESS'; keepEditor?: boolean }
  | { type: 'SAVE_ERROR'; error: string }
  | { type: 'REFRESH_ERROR'; error: string }
  | { type: 'CLEAR_REFRESH_ERROR' }
  | { type: 'RESET_START'; key: string }
  | { type: 'RESET_ERROR'; key: string; error: string }
  | { type: 'CLEAR_RESET_ERROR' }
  | { type: 'RESET_DONE'; key: string }
  | { type: 'REVEAL_VALUE'; key: string; value: string; generation: number }
  | { type: 'HIDE_VALUE'; key: string }
  | { type: 'CLEAR_REVEALED'; keys: string[] }
  | { type: 'SHOW_HISTORY'; key: string }
  | { type: 'HIDE_HISTORY' }
  | { type: 'SET_HISTORY'; history: HistoryEntry[] }
  | { type: 'SET_HISTORY_LOADING'; loading: boolean }

function reducer(state: PageState, action: PageAction): PageState {
  switch (action.type) {
    case 'FETCH_START':
      return { ...state, loading: true, error: null }
    case 'FETCH_SUCCESS':
      return { ...state, loading: false, settings: action.settings, error: null }
    case 'FETCH_ERROR':
      return { ...state, loading: false, error: action.error }
    case 'TOGGLE_CATEGORY': {
      const next = new Set(state.collapsedCategories)
      if (next.has(action.category)) next.delete(action.category)
      else next.add(action.category)
      return { ...state, collapsedCategories: next }
    }
    case 'START_EDIT':
      return { ...state, editingKey: action.key, editValue: action.currentValue, saveError: null }
    case 'CANCEL_EDIT':
      // Optional keys scope the cancel (import): an editor on a setting the
      // document does not touch keeps its draft (#361 Qodo r2).
      if (action.keys && state.editingKey && !action.keys.includes(state.editingKey))
        return state
      return { ...state, editingKey: null, editValue: '', saveError: null }
    case 'SET_EDIT_VALUE':
      return { ...state, editValue: action.value }
    case 'SAVE_START':
      return { ...state, saving: true, saveError: null, resetError: null }
    case 'SAVE_SUCCESS':
      // keepEditor: a Jira method switch saves auth mode without touching the
      // field being edited — an editor on a field still visible under the new
      // method keeps its draft across the switch (#346).
      if (action.keepEditor) return { ...state, saving: false, resetError: null }
      return { ...state, saving: false, editingKey: null, editValue: '', resetError: null }
    case 'SAVE_ERROR':
      return { ...state, saving: false, saveError: action.error }
    case 'REFRESH_ERROR':
      return { ...state, refreshError: action.error }
    case 'CLEAR_REFRESH_ERROR':
      return { ...state, refreshError: null }
    case 'RESET_START': {
      const next = new Set(state.resettingKeys)
      next.add(action.key)
      return { ...state, resettingKeys: next, resetError: null }
    }
    case 'RESET_ERROR': {
      const next = new Set(state.resettingKeys)
      next.delete(action.key)
      return { ...state, resettingKeys: next, resetError: action.error }
    }
    case 'CLEAR_RESET_ERROR':
      return { ...state, resetError: null }
    case 'RESET_DONE': {
      const next = new Set(state.resettingKeys)
      next.delete(action.key)
      return { ...state, resettingKeys: next }
    }
    case 'REVEAL_VALUE': {
      // A reveal whose generation was invalidated (save/reset cleared the key
      // while the request was in flight) must not re-cache the old secret (#343).
      if ((state.revealGenerations[action.key] ?? 0) !== action.generation) return state
      const nextKeys = new Set(state.revealedKeys)
      nextKeys.add(action.key)
      return {
        ...state,
        revealedKeys: nextKeys,
        revealedValues: { ...state.revealedValues, [action.key]: action.value },
      }
    }
    case 'HIDE_VALUE': {
      const nextKeys = new Set(state.revealedKeys)
      nextKeys.delete(action.key)
      const revealedValues = { ...state.revealedValues }
      delete revealedValues[action.key]
      return { ...state, revealedKeys: nextKeys, revealedValues }
    }
    case 'CLEAR_REVEALED': {
      // Saved/reset values invalidate cached reveals — the row must fall back to
      // the fresh (masked) refetched value until the user reveals again (#343).
      const keys = new Set(action.keys)
      const nextKeys = new Set([...state.revealedKeys].filter(k => !keys.has(k)))
      const revealedValues = { ...state.revealedValues }
      const revealGenerations = { ...state.revealGenerations }
      for (const k of keys) {
        delete revealedValues[k]
        revealGenerations[k] = (revealGenerations[k] ?? 0) + 1
      }
      return { ...state, revealedKeys: nextKeys, revealedValues, revealGenerations }
    }
    case 'SHOW_HISTORY':
      return { ...state, historyKey: action.key, history: [], historyLoading: true }
    case 'HIDE_HISTORY':
      return { ...state, historyKey: '', history: [], historyLoading: false }
    case 'SET_HISTORY':
      return { ...state, history: action.history, historyLoading: false }
    case 'SET_HISTORY_LOADING':
      return { ...state, historyLoading: action.loading }
    default:
      return state
  }
}

const initialState: PageState = {
  settings: [],
  loading: true,
  error: null,
  collapsedCategories: new Set(),
  editingKey: null,
  editValue: '',
  saving: false,
  saveError: null,
  refreshError: null,
  resetError: null,
  resettingKeys: new Set(),
  revealedKeys: new Set(),
  revealedValues: {},
  revealGenerations: {},
  historyKey: '',
  history: [],
  historyLoading: false,
}

// ---------------------------------------------------------------------------
// Parse / serialize helpers
// ---------------------------------------------------------------------------

function parseAdditionalReposString(raw: string): RepoWithId[] {
  const trimmedRaw = raw?.trim()
  if (!trimmedRaw) return []
  if (trimmedRaw.startsWith('[')) {
    try {
      const parsed: unknown = JSON.parse(trimmedRaw)
      if (Array.isArray(parsed)) {
        const repos: RepoWithId[] = []
        for (const item of parsed) {
          if (!item || typeof item !== 'object') continue
          const rec = item as Record<string, unknown>
          const name = typeof rec.name === 'string' ? rec.name.trim() : ''
          const url = typeof rec.url === 'string' ? rec.url.trim() : ''
          if (!name || !url) continue
          const ref = typeof rec.ref === 'string' ? rec.ref.trim() : typeof rec.ref === 'number' ? String(rec.ref) : ''
          repos.push({ id: crypto.randomUUID(), name, url, ref })
        }
        return repos
      }
    } catch {
      // Fall back to comma-separated name:url[:ref] parser below.
    }
  }
  const result: RepoWithId[] = []
  for (const entry of raw.split(',')) {
    const trimmed = entry.trim()
    if (!trimmed.includes(':')) continue
    const colonIdx = trimmed.indexOf(':')
    const name = trimmed.slice(0, colonIdx).trim()
    if (!name) continue
    const urlAndRef = trimmed.slice(colonIdx + 1).trim()

    // URL contains :// — find the path portion after the netloc
    // Format: https://host/org/repo or https://host/org/repo:ref
    // The ref is after the LAST colon in the path (not in the scheme)
    let url = urlAndRef
    let ref = ''

    // Find the end of scheme+netloc (after ://)
    const schemeEnd = urlAndRef.indexOf('://')
    if (schemeEnd >= 0) {
      const pathStart = urlAndRef.indexOf('/', schemeEnd + 3)
      if (pathStart >= 0) {
        const pathPortion = urlAndRef.slice(pathStart)
        const lastColon = pathPortion.lastIndexOf(':')
        if (lastColon > 0) {
          // There's a colon in the path — it's the ref separator
          ref = pathPortion.slice(lastColon + 1)
          url = urlAndRef.slice(0, pathStart + lastColon)
        }
      }
    }

    result.push({ id: crypto.randomUUID(), name, url, ref })
  }
  return result
}

function serializeAdditionalRepos(repos: RepoWithId[]): string {
  return repos
    .filter(r => r.name.trim() && r.url.trim())
    .map(r => {
      let entry = `${r.name.trim()}:${r.url.trim()}`
      if (r.ref.trim()) entry += `:${r.ref.trim()}`
      return entry
    })
    .join(',')
}

type RepoListSettingKey = 'analysis_repos' | 'fix_target_repos'

function isRepoListSettingKey(key: string): key is RepoListSettingKey {
  return key === 'analysis_repos' || key === 'fix_target_repos'
}

// Empty value means ALL server providers are active (backward compatible).
// The backend matches provider IDs case-insensitively, so canonicalize each
// saved ID to its catalog spelling; unknown IDs are preserved as-is.
function canonicalProvider(id: string, options: string[]): string {
  return options.find(o => o.toLowerCase() === id.toLowerCase()) ?? id
}

function parseActiveServerProviders(raw: string, options: string[]): string[] {
  if (!raw.trim()) return [...options]
  return [...new Set(raw.split(',').map(s => canonicalProvider(s.trim(), options)).filter(Boolean))]
}

function sameProviderSet(a: string[], b: string[]): boolean {
  return a.length === b.length && a.every(p => b.includes(p))
}

// Serializes the picker selection back to a setting value.
// The "all active" decision must be made on the visible selection BEFORE the
// undiscovered stored IDs are appended: otherwise unchecking every visible
// provider while a stored ID is undiscovered yields a one-provider allowlist
// instead of the empty "all" value, silently disabling the rest (#380).
function serializeActiveServerProviders(
  checked: string[],
  options: string[],
  undiscovered: string[],
): string {
  const visibleChecked = options.filter(o => checked.includes(o))
  // None selected and all selected both mean "all active" (there is no "none").
  if (visibleChecked.length === 0 || sameProviderSet(visibleChecked, options)) return ''
  // A real subset: carry undiscovered stored IDs through unchanged — they have
  // no checkbox, so dropping them would silently narrow the restriction.
  return [...new Set([...visibleChecked, ...undiscovered])].join(',')
}

// ---------------------------------------------------------------------------
// Enumerated setting choices (#379)
// ---------------------------------------------------------------------------

interface DynamicOptions {
  status: 'loading' | 'ready' | 'failed'
  options: string[]
  /** option -> why it cannot be picked (an exporter that is not configured) */
  disabled: Record<string, string>
}

const LOADING_OPTIONS: DynamicOptions = { status: 'loading', options: [], disabled: {} }

/** A stored list value: comma-separated, order preserved, no empties. */
function parseSettingList(raw: string): string[] {
  return raw.split(',').map(v => v.trim()).filter(Boolean)
}

async function fetchSettingOptions(
  source: OptionSource,
): Promise<Pick<DynamicOptions, 'options' | 'disabled'>> {
  if (source === 'exporters') {
    const exporters = await api.get<{ name: string; enabled: boolean }[]>('/api/exporters')
    const disabled: Record<string, string> = {}
    // An exporter that is not configured would never run, so it must not be
    // selectable — but the admin still sees it exists and why it is out.
    for (const exporter of exporters) if (!exporter.enabled) disabled[exporter.name] = 'not configured'
    return { options: exporters.map(e => e.name), disabled }
  }
  if (source === 'providers') {
    // The same catalog the AI pickers use. Fetched here rather than through
    // useProviderCatalog because that hook reports an empty catalog for both
    // "no providers" and "fetch failed", and a failed fetch must fall back to
    // a plain input instead of a picker with nothing to pick.
    const catalog = await api.get<AiModelsResponse>('/api/ai-models')
    return { options: Object.keys(catalog.providers ?? {}), disabled: {} }
  }
  if (source === 'backup_destinations') {
    const destinations = await api.get<DbBackupDestinationInfo[]>('/api/admin/db-backup/destinations')
    return { options: destinations.map(d => d.name), disabled: {} }
  }
  const data = await api.get<{ users: { username: string }[] }>('/api/admin/users')
  return { options: data.users.map(u => u.username), disabled: {} }
}

/** Fetch each needed dynamic list once per mount; a failed list stays failed. */
function useDynamicSettingOptions(
  sources: OptionSource[],
): Partial<Record<OptionSource, DynamicOptions>> {
  const [state, setState] = useState<Partial<Record<OptionSource, DynamicOptions>>>({})
  const requested = useRef(new Set<OptionSource>())
  const alive = useRef(true)
  // StrictMode mounts, unmounts and remounts in development: the flag must be
  // set again on mount, or every resolved fetch after the remount is discarded
  // and the control sits on "Loading choices…" forever (live-only bug).
  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  // Keyed by the set, so a settings refetch with the same sources is free.
  const key = sources.join(',')
  useEffect(() => {
    const pending = (key ? (key.split(',') as OptionSource[]) : []).filter(s => !requested.current.has(s))
    for (const source of pending) {
      requested.current.add(source)
      fetchSettingOptions(source)
        .then(v => {
          if (alive.current) setState(prev => ({ ...prev, [source]: { status: 'ready', ...v } }))
        })
        .catch(() => {
          // Allow a later refetch to retry this source instead of pinning the
          // field to its fallback input for the rest of the session.
          requested.current.delete(source)
          if (alive.current) {
            setState(prev => ({ ...prev, [source]: { status: 'failed', options: [], disabled: {} } }))
          }
        })
    }
  }, [key])
  return state
}

// ---------------------------------------------------------------------------
// Source badge
// ---------------------------------------------------------------------------

function SourceBadge({ source }: { source: 'default' | 'env' | 'db' }) {
  const styles: Record<string, string> = {
    default: 'bg-surface-elevated text-text-tertiary',
    env: 'bg-signal-blue/10 text-signal-blue',
    db: 'bg-signal-green/10 text-signal-green',
  }
  return (
    <span className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium ${styles[source]}`}>
      {source}
    </span>
  )
}

function SaveToDbButton({ saving, onClick }: { saving: boolean; onClick: () => void }) {
  return (
    <Button
      size="sm"
      variant="ghost"
      onClick={onClick}
      disabled={saving}
      className="h-6 px-2 text-xs text-text-tertiary hover:text-text-secondary"
    >
      {saving && <Loader2 className="mr-1 h-3 w-3 animate-spin" />}
      Save to DB
    </Button>
  )
}

function TestConnectionButton({
  targetLabel,
  testing,
  disabledByEdit,
  onClick,
}: {
  targetLabel: string
  testing: boolean
  disabledByEdit: boolean
  onClick: () => void
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="inline-flex shrink-0">
          <Button
            size="sm"
            variant="outline"
            className="h-7 text-xs"
            aria-label={testing ? `Testing… (${targetLabel})` : `Test connection (${targetLabel})`}
            onClick={onClick}
            disabled={testing || disabledByEdit}
          >
            {testing ? (
              <><Loader2 className="mr-1 h-3 w-3 animate-spin" />Testing…</>
            ) : (
              <><Zap className="mr-1 h-3 w-3" />Test connection</>
            )}
          </Button>
        </span>
      </TooltipTrigger>
      {disabledByEdit && <TooltipContent>Save changes before testing</TooltipContent>}
    </Tooltip>
  )
}

// Every row is titled with its human label. The label's tooltip carries the
// row's whole story: the description (every setting has one, #585) and the env
// var, the operator's link to `.env` and the docs — discoverable, copyable,
// never a permanent second line (E2E-F27). One affordance, every row.
function SettingRowLabel({ setting }: { setting: ServerSetting }) {
  const label = (tabIndex?: number) => (
    <span data-setting-title="" tabIndex={tabIndex} className="text-sm font-semibold text-text-primary">
      {setting.label}
    </span>
  )
  // Nothing to say (no description, no env var): no dead hover.
  if (!setting.description && !setting.env_var) return label()
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        {/* Focusable: the tooltip must open without a pointer, not hover-only. */}
        {label(0)}
      </TooltipTrigger>
      <TooltipContent side="top" className="max-w-xs space-y-1">
        {setting.description && (
          <p data-setting-description="" className="text-xs">{setting.description}</p>
        )}
        {setting.env_var && (
          <span data-setting-env-var="" className="block select-text font-mono text-xs text-text-tertiary">
            {setting.env_var}
          </span>
        )}
      </TooltipContent>
    </Tooltip>
  )
}

/** The trap of a value whose default looks disabled, said beside the control. */
function ValueTrap({ text }: { text: string }) {
  return (
    <p data-setting-trap="" className="flex items-center gap-1.5 text-xs text-signal-amber">
      <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
      {text}
    </p>
  )
}

function SettingRowHeader({
  setting,
  saveToDbNode,
  children,
}: {
  setting: ServerSetting
  saveToDbNode?: React.ReactNode
  children?: React.ReactNode
}) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <SettingRowLabel setting={setting} />
      <SourceBadge source={setting.source} />
      {saveToDbNode}
      <EnvVarWarning setting={setting} />
      {setting.restart_required && <RestartBadge />}
      {children}
    </div>
  )
}

function EnvVarWarning({ setting }: { setting: ServerSetting }) {
  if (setting.source !== 'db' || !setting.has_env_var) return null
  const valuesMatch = setting.env_var_value !== undefined && setting.value === setting.env_var_value
  return (
    <Tooltip>
      <TooltipTrigger>
        <AlertTriangle className="h-3.5 w-3.5 text-signal-amber" />
      </TooltipTrigger>
      <TooltipContent side="top" className="max-w-xs">
        {valuesMatch ? (
          <p className="text-xs">Environment variable <code className="font-mono">{setting.env_var}={setting.env_var_value}</code> is set to the same value. This DB override is redundant — consider resetting it to use the environment variable directly.</p>
        ) : setting.env_var_value === undefined ? (
          <p className="text-xs">Environment variable <code className="font-mono">{setting.env_var}</code> is also set (value hidden). The server setting (DB) takes priority, but consider removing the environment variable to avoid confusion.</p>
        ) : (
          <p className="text-xs">Environment variable <code className="font-mono">{setting.env_var}={setting.env_var_value}</code> is also set. The server setting (DB) takes priority, but consider removing the environment variable to avoid confusion.</p>
        )}
      </TooltipContent>
    </Tooltip>
  )
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

/**
 * Why the stored default cannot be served, in the catalog's own terms. Naming the model
 * (or the session) matters: blaming the provider every time contradicted the picker,
 * which lists a model the sidecar merely refuses to open a session for.
 */
function unservedDefaultReason(part: AnalysisAiUnavailablePart, provider: string, model: string): React.ReactNode {
  const id = (value: string) => <span className="font-mono">{value}</span>
  const pair = model ? <>{id(provider)} / {id(model)}</> : id(provider)
  if (part === 'provider') return <>the provider catalog does not offer {pair}</>
  if (part === 'session') return <>{pair} is listed, but the sidecar cannot open a session for that model</>
  if (!model) return <>{id(provider)} is listed, but the stored default names no model for it</>
  return <>{id(provider)} is listed, but the provider catalog does not offer the model {id(model)}</>
}

/**
 * Shared paired provider+model editor state machine reused by both Analysis
 * (`ai_provider` + `ai_model`) and Support Chat (`support_chat_provider` +
 * `support_chat_model`) so changing a provider clears the model draft, refuses
 * half-configured saves, and persists both (plus any atomic enable flag) together.
 */
function usePairedAiSettingEditor({
  providerKey,
  modelKey,
  savedProvider,
  savedModel,
  extraSaveFields,
  requireCompletePair = false,
  validateSelection,
  saveSettings,
  saveSettingValue,
  onValidationError,
  onSaved,
  onCancelAll,
}: {
  providerKey: string
  modelKey: string
  savedProvider: string
  savedModel: string
  extraSaveFields?: Record<string, string>
  requireCompletePair?: boolean
  validateSelection?: (provider: string, model: string) => string | null
  saveSettings: (updates: Record<string, string>) => Promise<string | null>
  saveSettingValue: (key: string, value: string) => Promise<string | null>
  onValidationError: (message: string) => void
  onSaved?: () => void
  onCancelAll?: () => void
}) {
  const [providerEditing, setProviderEditing] = useState(false)
  const [providerValue, setProviderValue] = useState('')
  const [modelEditing, setModelEditing] = useState(false)
  const [modelValue, setModelValue] = useState('')

  const effectiveProvider = providerEditing ? providerValue : (savedProvider || providerValue)
  const effectiveModel = modelEditing ? modelValue : savedModel
  const hasExtraFields = Boolean(extraSaveFields && Object.keys(extraSaveFields).length > 0)

  const openBoth = useCallback((initialProvider: string, initialModel: string) => {
    setProviderValue(initialProvider)
    setModelValue(initialModel)
    setProviderEditing(true)
    setModelEditing(true)
  }, [])

  const resetDrafts = useCallback(() => {
    setProviderEditing(false)
    setModelEditing(false)
    setProviderValue('')
    setModelValue('')
  }, [])

  const startProviderEdit = useCallback((current: string) => {
    setProviderValue(current)
    setProviderEditing(true)
  }, [])

  const changeProvider = useCallback((nextProvider: string) => {
    setProviderValue(nextProvider)
    setModelValue('')
    setModelEditing(true)
  }, [])

  const cancelProviderEdit = useCallback(() => {
    setProviderEditing(false)
    setProviderValue(savedProvider)
    setModelEditing(false)
    setModelValue(savedModel)
    if (hasExtraFields) {
      onCancelAll?.()
    }
  }, [savedProvider, savedModel, hasExtraFields, onCancelAll])

  const startModelEdit = useCallback((current: string) => {
    const providerChanged = providerEditing && providerValue.trim() !== savedProvider.trim()
    setModelValue(providerChanged ? '' : current)
    setModelEditing(true)
  }, [providerEditing, providerValue, savedProvider])

  const cancelModelEdit = useCallback(() => {
    setModelEditing(false)
    setModelValue(providerEditing && providerValue !== savedProvider ? '' : savedModel)
    if (hasExtraFields) {
      setProviderEditing(false)
      setProviderValue(savedProvider)
      onCancelAll?.()
    }
  }, [savedModel, savedProvider, providerEditing, providerValue, hasExtraFields, onCancelAll])

  const saveProvider = useCallback(async (rawProvider: string) => {
    const trimmedProvider = rawProvider.trim()
    const providerChanged = trimmedProvider !== savedProvider
    const trimmedModel = (providerChanged || modelEditing ? modelValue : savedModel).trim()
    const needsAtomicPair =
      hasExtraFields ||
      providerChanged ||
      (requireCompletePair && (
        !trimmedProvider ||
        !trimmedModel ||
        !savedProvider.trim() ||
        !savedModel.trim() ||
        (modelEditing && trimmedModel !== savedModel.trim())
      ))

    if (needsAtomicPair) {
      if (!trimmedProvider) {
        setProviderEditing(true)
        onValidationError('Select a provider before saving.')
        return
      }
      if (!trimmedModel) {
        setModelEditing(true)
        onValidationError('Select a model for the new provider before saving.')
        return
      }
      if (validateSelection) {
        const selectionError = validateSelection(trimmedProvider, trimmedModel)
        if (selectionError) {
          onValidationError(selectionError)
          return
        }
      }
      const error = await saveSettings({
        ...extraSaveFields,
        [providerKey]: trimmedProvider,
        [modelKey]: trimmedModel,
      })
      if (!error) {
        setProviderEditing(false)
        setModelEditing(false)
        setProviderValue(trimmedProvider)
        onSaved?.()
      }
      return
    }

    const error = await saveSettingValue(providerKey, trimmedProvider)
    if (error) return
    setProviderEditing(false)
    setProviderValue(trimmedProvider)
    onSaved?.()
  }, [
    modelEditing,
    modelValue,
    savedModel,
    hasExtraFields,
    savedProvider,
    requireCompletePair,
    validateSelection,
    extraSaveFields,
    providerKey,
    modelKey,
    saveSettings,
    saveSettingValue,
    onValidationError,
    onSaved,
  ])

  const saveModel = useCallback(async (rawModel: string) => {
    const providerDraft = (providerEditing ? providerValue : (savedProvider || providerValue)).trim()
    const trimmedModel = rawModel.trim()
    const needsAtomicPair =
      hasExtraFields ||
      (Boolean(providerDraft) && providerDraft !== savedProvider) ||
      requireCompletePair

    if (needsAtomicPair) {
      if (!providerDraft) {
        setProviderEditing(true)
        onValidationError('Select a provider before saving.')
        return
      }
      if (!trimmedModel) {
        onValidationError('Select a model for the new provider before saving.')
        return
      }
      if (validateSelection) {
        const selectionError = validateSelection(providerDraft, trimmedModel)
        if (selectionError) {
          onValidationError(selectionError)
          return
        }
      }
      const error = await saveSettings({
        ...extraSaveFields,
        [providerKey]: providerDraft,
        [modelKey]: trimmedModel,
      })
      if (!error) {
        setProviderEditing(false)
        setModelEditing(false)
        setProviderValue(providerDraft)
        onSaved?.()
      }
      return
    }

    const error = await saveSettingValue(modelKey, trimmedModel)
    if (error) return
    setModelEditing(false)
    onSaved?.()
  }, [
    providerEditing,
    providerValue,
    savedProvider,
    hasExtraFields,
    requireCompletePair,
    validateSelection,
    extraSaveFields,
    providerKey,
    modelKey,
    saveSettings,
    saveSettingValue,
    onValidationError,
    onSaved,
  ])

  return {
    providerEditing,
    providerValue,
    modelEditing,
    modelValue,
    setModelValue,
    effectiveProvider,
    effectiveModel,
    openBoth,
    resetDrafts,
    startProviderEdit,
    changeProvider,
    cancelProviderEdit,
    startModelEdit,
    cancelModelEdit,
    saveProvider,
    saveModel,
  }
}

export function ServerSettingsPage() {
  const { isAdmin, canUseServerProviders, canUseFreeProviders } = useAuth()
  const [state, dispatch] = useReducer(reducer, initialState)

  // Peer config structured editor (always inline, E2E-F28..F30). A null draft
  // renders the stored value, so a refetch (SSE, save, reset) never overwrites
  // a change the admin has not saved yet.
  const [peerDraft, setPeerDraft] = useState<PeerConfigWithId[] | null>(null)

  const savedAiProvider = state.settings.find(s => s.key === 'ai_provider')?.value || ''
  const savedAiModel = state.settings.find(s => s.key === 'ai_model')?.value || ''
  const savedSupportChatProvider = state.settings.find(s => s.key === 'support_chat_provider')?.value || ''
  const savedSupportChatModel = state.settings.find(s => s.key === 'support_chat_model')?.value || ''
  // Local unsaved "enabling" draft: flipping Enable Support Chat ON before both
  // provider and model are configured reveals both pickers without writing
  // enable_support_chat="true" until the complete pair is saved atomically.
  const [supportChatEnabling, setSupportChatEnabling] = useState(false)

  // The catalog decides whether the default can be served at all (#591), and names the
  // part it cannot serve: a provider it does not have, a model it does not offer, or a
  // listed model the sidecar opens no session for. The stored value is left as it is.
  const {
    providers: aiProviders,
    providerStatus: aiProviderStatus,
    originalIds: aiOriginalIds,
    loaded: aiCatalogLoaded,
  } = useProviderCatalog()
  // A catalog that answered with no providers is still an answer; one that failed is not.
  const aiDefaultUnserved = savedAiProvider !== '' && aiCatalogLoaded &&
    !isAnalysisAiAvailable(aiProviders, aiProviderStatus, savedAiProvider, savedAiModel, false, canUseServerProviders, canUseFreeProviders)
    ? analysisAiUnavailablePart(aiProviders, aiProviderStatus, savedAiProvider, savedAiModel, canUseServerProviders, canUseFreeProviders)
    : null

  // Single shared admin model-catalog refresh handler used by both ai_model and support_chat_model.
  const [refreshingCatalogModels, setRefreshingCatalogModels] = useState(false)
  const catalogRefreshSeqRef = useRef(0)
  const mountedRef = useRef(false)
  const dbDownloadAbortRef = useRef<AbortController | null>(null)
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      dbDownloadAbortRef.current?.abort()
      dbDownloadAbortRef.current = null
    }
  }, [])
  const refreshCatalogModels = useCallback(async () => {
    const seq = ++catalogRefreshSeqRef.current
    setRefreshingCatalogModels(true)
    dispatch({ type: 'CLEAR_REFRESH_ERROR' })
    try {
      await refreshAdminProviderCatalog()
    } catch (err) {
      if (mountedRef.current && catalogRefreshSeqRef.current === seq) {
        const msg = err instanceof ApiError
          ? extractApiDetail(err) ?? `Model refresh failed (${err.status})`
          : 'Failed to refresh AI models'
        dispatch({ type: 'REFRESH_ERROR', error: msg })
      }
    } finally {
      if (mountedRef.current && catalogRefreshSeqRef.current === seq) {
        setRefreshingCatalogModels(false)
      }
    }
  }, [])
  const canUseServerModels = isAdmin || canUseServerProviders

  // Analysis / fix target repos & tag facets structured editors — same draft contract as peers.
  const [repoDrafts, setRepoDrafts] = useState<Partial<Record<RepoListSettingKey, RepoWithId[] | null>>>({})
  const [tagFacetsDraft, setTagFacetsDraft] = useState<TagFacet[] | null>(null)

  const settingValue = (key: string) => state.settings.find(s => s.key === key)?.value ?? ''
  const savedPeerRows = parsePeerConfigString(settingValue('peer_ai_configs'))
  const savedRepoRowsByKey = useMemo<Record<RepoListSettingKey, RepoWithId[]>>(
    () => ({
      analysis_repos: parseAdditionalReposString(settingValue('analysis_repos')),
      fix_target_repos: parseAdditionalReposString(settingValue('fix_target_repos')),
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [state.settings],
  )
  const savedTagFacets = useMemo(
    () => parseTagFacetsJson(settingValue('tag_facets')),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [state.settings],
  )
  const peers = peerDraft ?? savedPeerRows
  const tagFacets = tagFacetsDraft ?? savedTagFacets
  // Save/Cancel exist exactly while a draft can be saved: any change to the
  // rows. Comparing the serialised rows keeps a revert-to-stored draft clean;
  // comparing lengths keeps an added-but-still-empty row dirty, because it can
  // be saved.
  const peersDirty = peerDraft !== null && (
    peerDraft.length !== savedPeerRows.length ||
    serializePeerConfigs(peerDraft) !== serializePeerConfigs(savedPeerRows)
  )
  const tagFacetsDirty = tagFacetsDraft !== null && (
    tagFacetsDraft.length !== savedTagFacets.length ||
    serializeTagFacets(tagFacetsDraft) !== serializeTagFacets(savedTagFacets)
  )
  const clearRepoDraft = (key: RepoListSettingKey) =>
    setRepoDrafts(prev => ({ ...prev, [key]: null }))
  const setPeers = (action: React.SetStateAction<PeerConfigWithId[]>) =>
    setPeerDraft(prev => (typeof action === 'function' ? action(prev ?? savedPeerRows) : action))
  // Save, Cancel, reset and import all mean "show the stored value again".
  function clearPeerDraft() {
    setPeerDraft(null)
  }

  // Active server providers draft (null = untouched, render the stored value).
  // Keeping the draft null until a toggle means a refetch (SSE, save, reset)
  // never overwrites a selection the admin has not saved yet.
  const [serverProvidersDraft, setServerProvidersDraft] = useState<string[] | null>(null)

  const [searchParams, setSearchParams] = useSearchParams()

  // Remembered settings tab (localStorage fallback when ?tab= is absent)
  const [storedTab, setStoredTab] = useState<string>(() => {
    try {
      return localStorage.getItem('rootcoz_settings_tab') || ''
    } catch {
      return ''
    }
  })
  const urlTab = readStringParam(searchParams, 'tab')
  // Local non-destructive override used when ?highlight=<key> opens another tab
  // without mutating localStorage or ?tab=.
  const [highlightTab, setHighlightTab] = useState('')

  // Jira auth method switch confirmation (target method, or 'none' = disable) + section-local save error
  const [pendingJiraSwitch, setPendingJiraSwitch] = useState<JiraMethod | 'none' | null>(null)
  const [jiraModeError, setJiraModeError] = useState<string | null>(null)
  const [greenwaveModeError, setGreenwaveModeError] = useState<string | null>(null)

  // Test connection state (target is category name or `section:${id}`)
  const [testingTargets, setTestingTargets] = useState<Set<string>>(() => new Set())
  const [testResults, setTestResults] = useState<Record<string, TestIntegrationResult>>({})

  // Save-response warnings (e.g. the non-loopback sidecar_host trust warning).
  const [saveWarning, setSaveWarning] = useState<string | null>(null)
  const [backupRefreshToken, setBackupRefreshToken] = useState(0)

  // "Save to DB" in-flight key (persisting an env-sourced setting into the DB).
  const [persistingKey, setPersistingKey] = useState<string | null>(null)

  // Settings export/import state (#361)
  const [exporting, setExporting] = useState(false)
  const [downloadingDb, setDownloadingDb] = useState(false)
  const [includeSecrets, setIncludeSecrets] = useState(false)
  const [exportOpen, setExportOpen] = useState(false)
  const [importDoc, setImportDoc] = useState<{ name: string; doc: unknown } | null>(null)
  const [importing, setImporting] = useState(false)
  const [importResult, setImportResult] = useState<SettingsImportResult | null>(null)
  const [settingsIoError, setSettingsIoError] = useState<string | null>(null)
  const importFileRef = useRef<HTMLInputElement>(null)

  // Collapsible sections (CI Sources, SSO providers) — collapsed by default.
  const [expandedSections, setExpandedSections] = useState<Set<string>>(() => new Set())
  // Sections manually collapsed while a search query is active; scoped by query
  // so search-time toggles never leak into tab-view `expandedSections`.
  const [searchCollapseState, setSearchCollapseState] = useState<{
    query: string
    collapsed: Set<string>
  }>(() => ({ query: '', collapsed: new Set() }))

  // Debounced URL-persisted search
  const {
    inputValue: searchInput,
    value: committedSearch,
    setInputValue: setSearchInput,
    commitNow: commitSearchNow,
  } = useUrlTextParam(searchParams, setSearchParams, 'search', { delay: 200 })

  // ?highlight=<key> comes from an audit row's target link: mark that setting's
  // row for a moment so the admin sees which one the event changed.
  const highlightKey = searchParams.get('highlight') ?? ''
  const [prevHighlightKey, setPrevHighlightKey] = useState(highlightKey)
  const [prevUrlTab, setPrevUrlTab] = useState(urlTab)
  if (highlightKey !== prevHighlightKey || urlTab !== prevUrlTab) {
    setPrevHighlightKey(highlightKey)
    setPrevUrlTab(urlTab)
    setHighlightTab('')
  }
  const [highlighted, setHighlighted] = useState('')
  // Track which highlight key has already cleared search, jumped tabs, or
  // expanded its collapsible section once so the admin's own typing, manual
  // tab switch, or manual section collapse during the 2.5s window survives.
  const clearedHighlightRef = useRef('')
  const appliedHighlightTabRef = useRef('')
  const appliedHighlightSectionRef = useRef('')
  useEffect(() => {
    if (!highlightKey) {
      setHighlighted('')
      return
    }
    setHighlighted(highlightKey)
    const timer = setTimeout(() => setHighlighted(''), HIGHLIGHT_MS)
    return () => clearTimeout(timer)
  }, [highlightKey])

  // ---- Fetch settings ----
  // silent=true skips the loading skeleton (used after save/reset: keep the
  // already-rendered content mounted so the scroll position is preserved).
  // Generation guard (same pattern as testGenerationsRef): a stale response —
  // e.g. the Jira-test refetch resolving after a method-switch refetch —
  // must not overwrite newer settings (#346). A superseded response also
  // returns null so no caller state is fed from it — only the dispatch is
  // dropped, the stale payload never reaches a caller.
  const settingsGenerationRef = useRef(0)
  const fetchSettings = useCallback(async (silent = false): Promise<ServerSetting[] | null> => {
    const generation = ++settingsGenerationRef.current
    if (!silent) dispatch({ type: 'FETCH_START' })
    try {
      const data = await api.get<ServerSetting[]>('/api/admin/settings')
      if (generation !== settingsGenerationRef.current) return null // superseded
      dispatch({ type: 'FETCH_SUCCESS', settings: data })
      return data
    } catch (err) {
      if (generation === settingsGenerationRef.current) {
        dispatch({
          type: 'FETCH_ERROR',
          error: err instanceof Error ? err.message : 'Failed to load settings',
        })
      }
      return null
    }
  }, [])

  const fetchSettingsRef = useLatestRef(fetchSettings)
  // Latest editing key for async flows (Jira method switch): the closure state
  // captured at call time can be stale once the awaited save resolves (#346).
  const editingKeyRef = useLatestRef(state.editingKey)

  useEffect(() => {
    fetchSettings()
  }, [fetchSettings])

  // ---- Multiplexed SSE ----
  const settingsEvents = useMemo(() => ({
    'settings-changed': () => {
      // Settings are already rendered for any listener of this stream —
      // refetch silently to avoid the loading skeleton collapsing the page.
      fetchSettingsRef.current(true)
    },
  }), [fetchSettingsRef])

  useSSE('settings', settingsEvents)

  // Sync live with Support Chat: refresh when SupportProposalCard applies a change,
  // and broadcast when this page saves/resets/imports Support Chat settings.
  const selfEmittingSettingsRef = useRef(false)
  const notifySettingsChanged = useCallback(() => {
    selfEmittingSettingsRef.current = true
    try {
      emitSettingsChanged()
    } finally {
      selfEmittingSettingsRef.current = false
    }
  }, [])

  useEffect(() => onSettingsChanged(() => {
    if (selfEmittingSettingsRef.current) return
    void fetchSettingsRef.current(true)
  }), [fetchSettingsRef])

  // Choices for the enumerated settings whose list lives in another endpoint
  // (exporters, the provider catalog, the user table). Loaded once per source,
  // off the render path so a slow sidecar never blocks the page.
  const optionSources = useMemo(
    () => [...new Set(
      state.settings
        .map(s => s.options_source)
        .filter((source): source is OptionSource => Boolean(source)),
    )].sort(),
    [state.settings],
  )
  const dynamicOptions = useDynamicSettingOptions(optionSources)

  // ---- Shared save helper (returns null on success, the error message on failure) ----
  // opts.keepEditor: the Jira method switch uses this so the SAVE_SUCCESS it
  // triggers does not close an editor on a field still visible under the new
  // method (#346).
  async function saveSettings(
    updates: Record<string, string>,
    opts?: { keepEditor?: boolean },
  ): Promise<string | null> {
    dispatch({ type: 'SAVE_START' })
    setSaveWarning(null)
    try {
      const result = await api.put<{ warnings?: string[] }>('/api/admin/settings', { settings: updates })
      // Keep controls disabled until the refetched values are rendered —
      // otherwise a re-opened editor can save the stale value over the fresh one.
      await fetchSettings(true)
      // A saved key's cached reveal is stale — clear it so the fresh masked value shows (#343).
      dispatch({ type: 'CLEAR_REVEALED', keys: Object.keys(updates) })
      dispatch({ type: 'SAVE_SUCCESS', keepEditor: opts?.keepEditor })
      if (result?.warnings?.length) setSaveWarning(result.warnings.join(' '))
      if (Object.keys(updates).some(isSupportChatSettingKey)) {
        notifySettingsChanged()
      }
      if (Object.keys(updates).some(k => k.startsWith('db_backup_'))) {
        setBackupRefreshToken(n => n + 1)
      }
      return null
    } catch (err) {
      let msg = 'Failed to save'
      if (err instanceof ApiError) {
        const body = err.body as { detail?: string } | null
        msg = body?.detail ?? `Save failed (${err.status})`
      }
      dispatch({ type: 'SAVE_ERROR', error: msg })
      return msg
    }
  }

  async function saveSettingValue(key: string, value: string, keepEditor = false): Promise<string | null> {
    return saveSettings({ [key]: value }, { keepEditor })
  }

  const reportPairValidationError = useCallback((message: string) => {
    dispatch({ type: 'SAVE_ERROR', error: message })
  }, [])

  const aiEditor = usePairedAiSettingEditor({
    providerKey: 'ai_provider',
    modelKey: 'ai_model',
    savedProvider: savedAiProvider,
    savedModel: savedAiModel,
    saveSettings,
    saveSettingValue,
    onValidationError: reportPairValidationError,
  })

  const supportChatExtraSaveFields = useMemo(
    () => (supportChatEnabling ? { enable_support_chat: 'true' } : undefined),
    [supportChatEnabling],
  )
  const onSupportChatSaved = useCallback(() => {
    setSupportChatEnabling(false)
  }, [])
  const onSupportChatCancelAll = useCallback(() => {
    setSupportChatEnabling(false)
  }, [])

  const validateSupportChatSelection = useCallback(
    (provider: string, model: string): string | null => {
      if (!aiCatalogLoaded) {
        return 'AI model catalog has not loaded yet. Refresh providers and try again.'
      }
      const options = visibleModels(
        aiProviders,
        provider,
        true,
        aiProviderStatus,
        canUseServerModels,
        canUseFreeProviders,
      )
      const match = options.find((opt) => opt.id === model)
      if (!match) {
        return 'Selected model is not available with server credentials for this provider.'
      }
      if (match.session_supported === false) {
        return (
          match.session_unsupported_reason ||
          'Selected model is not supported for Support Chat sessions.'
        )
      }
      return null
    },
    [aiCatalogLoaded, aiProviders, aiProviderStatus, canUseServerModels, canUseFreeProviders],
  )

  const supportChatEditor = usePairedAiSettingEditor({
    providerKey: 'support_chat_provider',
    modelKey: 'support_chat_model',
    savedProvider: savedSupportChatProvider,
    savedModel: savedSupportChatModel,
    extraSaveFields: supportChatExtraSaveFields,
    requireCompletePair: true,
    validateSelection: validateSupportChatSelection,
    saveSettings,
    saveSettingValue,
    onValidationError: reportPairValidationError,
    onSaved: onSupportChatSaved,
    onCancelAll: onSupportChatCancelAll,
  })

  // ---- Save setting ----
  async function handleSave(key: string, value: string) {
    await saveSettingValue(key, value)
  }

  // ---- Reset setting ----
  const isResettingAny = state.resettingKeys.size > 0
  async function handleReset(key: string) {
    const startTabEpoch = tabEpochRef.current
    dispatch({ type: 'RESET_START', key })
    try {
      await api.delete(`/api/admin/settings/${encodeURIComponent(key)}`)
      await fetchSettings(true)
      dispatch({ type: 'CLEAR_REVEALED', keys: [key] })
      // A reset while a provider draft is unsaved must not leave it saveable
      // over the fresh value (#339/#340). Dropping the draft renders whatever
      // the refetch returned — never the pre-reset selection (#346).
      if (key === 'active_server_providers') setServerProvidersDraft(null)
      if (key === 'peer_ai_configs') clearPeerDraft()
      if (isRepoListSettingKey(key)) clearRepoDraft(key)
      if (key.startsWith('db_backup_')) setBackupRefreshToken(n => n + 1)
      if (key === 'tag_facets') setTagFacetsDraft(null)
      if (key === 'enable_support_chat') {
        setSupportChatEnabling(false)
        supportChatEditor.resetDrafts()
      }
      if (key === 'support_chat_provider' || key === 'support_chat_model') {
        supportChatEditor.resetDrafts()
      }
      if (key === 'ai_provider' || key === 'ai_model') {
        aiEditor.resetDrafts()
      }
      if (isSupportChatSettingKey(key)) {
        notifySettingsChanged()
      }
    } catch (err) {
      if (tabEpochRef.current === startTabEpoch) {
        const msg = err instanceof ApiError
          ? extractApiDetail(err) ?? `Reset failed (${err.status})`
          : 'Failed to reset setting'
        dispatch({ type: 'RESET_ERROR', key, error: msg })
      }
    } finally {
      dispatch({ type: 'RESET_DONE', key })
    }
  }

  const cancelSupportChatEnable = useCallback(() => {
    if (state.saving || isResettingAny) return
    setSupportChatEnabling(false)
    supportChatEditor.resetDrafts()
  }, [state.saving, isResettingAny, supportChatEditor])

  // ---- Boolean toggle (save immediately, except enabling Support Chat without a pair) ----
  // keepEditor for the lockout switch: the threshold editor it is about to
  // disable must keep the number the admin already typed (E2E-F34).
  async function handleBooleanToggle(key: string, currentValue: string) {
    if (state.saving || isResettingAny) return
    if (key === 'enable_support_chat') {
      if (supportChatEnabling) {
        cancelSupportChatEnable()
        return
      }
      if (currentValue !== 'true' && (!savedSupportChatProvider.trim() || !savedSupportChatModel.trim())) {
        setSupportChatEnabling(true)
        supportChatEditor.openBoth(savedSupportChatProvider, savedSupportChatModel)
        return
      }
    }
    const newValue = currentValue === 'true' ? 'false' : 'true'
    await saveSettingValue(key, newValue, key === 'login_lockout_enabled')
  }

  // ---- Persist an env-sourced setting into the DB ----
  async function handlePersistEnv(key: string) {
    setPersistingKey(key)
    try {
      await api.persistSetting(key)
      await fetchSettings(true)
      if (isSupportChatSettingKey(key)) {
        notifySettingsChanged()
      }
    } catch (err) {
      const msg = err instanceof ApiError
        ? extractApiDetail(err) ?? `Save to DB failed (${err.status})`
        : 'Failed to save to DB'
      dispatch({ type: 'SAVE_ERROR', error: msg })
    } finally {
      setPersistingKey(null)
    }
  }

  // ---- Export / import server settings (#361) ----
  function formatSettingsIoError(err: unknown, action: string, fallback: string): string {
    return err instanceof ApiError
      ? extractApiDetail(err) ?? `${action} failed (${err.status})`
      : fallback
  }

  async function runExport() {
    setExporting(true)
    setSettingsIoError(null)
    try {
      const doc = await api.get<Record<string, unknown>>(
        `/api/admin/settings/export${includeSecrets ? '?include_sensitive=true' : ''}`,
      )
      const blob = new Blob([JSON.stringify(doc, null, 2)], { type: 'application/json' })
      triggerBlobDownload(blob, `rootcoz-settings-${new Date().toISOString().slice(0, 10)}.json`)
    } catch (err) {
      setSettingsIoError(formatSettingsIoError(err, 'Export', 'Failed to export settings'))
    } finally {
      setExporting(false)
    }
  }

  async function handleDownloadDb() {
    if (dbDownloadAbortRef.current) return
    const controller = new AbortController()
    dbDownloadAbortRef.current = controller
    setDownloadingDb(true)
    setSettingsIoError(null)
    try {
      const { blob, filename } = await api.getBlob('/api/admin/db-backup', controller.signal)
      if (controller.signal.aborted || !mountedRef.current) return
      triggerBlobDownload(blob, filename ?? 'rootcoz-results.db.gz')
    } catch (err) {
      if (controller.signal.aborted || !mountedRef.current) return
      setSettingsIoError(
        formatSettingsIoError(err, 'Database backup', 'Failed to download database backup'),
      )
    } finally {
      if (dbDownloadAbortRef.current === controller) {
        dbDownloadAbortRef.current = null
      }
      if (mountedRef.current) setDownloadingDb(false)
    }
  }

  function handleExport() {
    // The export dialog owns the secrets choice (#361 UI review): the
    // checkbox lives with the action it affects, so the toolbar stays two
    // plain buttons and nothing about "secrets" floats unattached.
    setExportOpen(true)
  }

  function handleImportFile(event: React.ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0]
    event.target.value = '' // allow re-selecting the same file
    if (!file) return
    setSettingsIoError(null)
    void file.text().then(text => {
      try {
        setImportDoc({ name: file.name, doc: JSON.parse(text) })
      } catch {
        setSettingsIoError(`${file.name} is not a valid JSON file`)
      }
    })
  }

  async function handleConfirmImport() {
    if (!importDoc || importing) return
    setImporting(true)
    // A retry must clear the previous attempt's error — the page-level
    // alert would otherwise sit beside the success summary (#361 Qodo r2).
    setSettingsIoError(null)
    try {
      const result = await api.post<SettingsImportResult>(
        '/api/admin/settings/import',
        importDoc.doc,
      )
      setImportResult(result)
      const doc = importDoc.doc as { settings?: Record<string, unknown> }
      const importedKeys = Object.keys(doc.settings ?? {})
      setImportDoc(null)
      // An open editor on an imported key holds a pre-import draft that
      // would overwrite the imported value on Save — cancel it before the
      // refetch lands. Editors on untouched keys keep their drafts.
      dispatch({ type: 'CANCEL_EDIT', keys: importedKeys })
      if (importedKeys.includes('peer_ai_configs')) clearPeerDraft()
      const importedRepoKeys = importedKeys.filter(isRepoListSettingKey)
      if (importedRepoKeys.length > 0) {
        setRepoDrafts(prev => {
          const next = { ...prev }
          for (const k of importedRepoKeys) next[k] = null
          return next
        })
      }
      if (importedKeys.includes('tag_facets')) setTagFacetsDraft(null)
      // Revealed values are pre-import plaintext — clear them so the fresh
      // (masked) values show and editors never pre-fill a stale secret.
      dispatch({ type: 'CLEAR_REVEALED', keys: importedKeys })
      await fetchSettings(true)
      notifySettingsChanged()
    } catch (err) {
      setSettingsIoError(formatSettingsIoError(err, 'Import', 'Failed to import settings'))
      // importDoc is kept — the dialog stays open so the admin can retry
      // the same file without reselecting it.
    } finally {
      setImporting(false)
    }
  }

  // ---- Peer config structured editor ----
  // Rounds are a setting of their own row (E2E-F33): the peer payload is peers only.
  async function handleSavePeerConfig() {
    const error = await saveSettingValue('peer_ai_configs', serializePeerConfigs(peers))
    // Only a saved change returns the editor to its clean state.
    if (!error) clearPeerDraft()
  }

  // ---- Analysis / fix target repos structured editors ----
  async function handleSaveRepos(key: RepoListSettingKey, rows: RepoWithId[]) {
    const reposStr = serializeAdditionalRepos(rows)
    const error = await saveSettingValue(key, reposStr)
    if (!error) clearRepoDraft(key)
  }

  // ---- Tag facets structured editor (#658) ----
  async function handleSaveTagFacets() {
    const payload = serializeTagFacets(tagFacets)
    const error = await saveSettingValue('tag_facets', payload)
    if (!error) setTagFacetsDraft(null)
  }

  // ---- Active server providers editor ----
  async function handleSaveServerProviders(checked: string[], options: string[], undiscovered: string[]) {
    const value = serializeActiveServerProviders(checked, options, undiscovered)
    const error = await saveSettingValue('active_server_providers', value)
    if (error) return
    setServerProvidersDraft(null)
  }

  // ---- Toggle reveal (fetch real value from server) ----
  async function handleToggleReveal(key: string) {
    if (state.revealedKeys.has(key)) {
      dispatch({ type: 'HIDE_VALUE', key })
      return
    }
    try {
      // Capture the generation before awaiting: if a save/reset clears this key
      // while the GET is in flight, the reducer drops this stale response.
      const generation = state.revealGenerations[key] ?? 0
      const data = await api.get<ServerSetting[]>(
        `/api/admin/settings?reveal_key=${encodeURIComponent(key)}`
      )
      const item = data.find(s => s.key === key)
      if (item) {
        dispatch({ type: 'REVEAL_VALUE', key, value: item.value, generation })
      }
    } catch {
      // Silently fail — can't reveal
    }
  }

  // ---- Show history ----
  const historyKeyRef = useRef('')

  async function handleShowHistory(key: string) {
    if (state.historyKey === key) {
      dispatch({ type: 'HIDE_HISTORY' })
      historyKeyRef.current = ''
      return
    }
    dispatch({ type: 'SHOW_HISTORY', key })
    historyKeyRef.current = key
    try {
      const data = await api.get<HistoryEntry[]>(
        `/api/admin/settings/history?key=${encodeURIComponent(key)}&limit=20`
      )
      // Only update if this is still the active history request
      if (historyKeyRef.current === key) {
        dispatch({ type: 'SET_HISTORY', history: data })
      }
    } catch {
      if (historyKeyRef.current === key) {
        dispatch({ type: 'SET_HISTORY', history: [] })
      }
    }
  }

  // ---- Group & filter ----
  const allGroups: CategoryGroup[] = useMemo(() => {
    const categoryMap = new Map<string, ServerSetting[]>()
    const orderMap = new Map<string, number>()
    for (const s of state.settings) {
      const cat = s.category || 'General'
      if (!categoryMap.has(cat)) categoryMap.set(cat, [])
      categoryMap.get(cat)!.push(s)
      if (typeof s.category_order === 'number') {
        const prev = orderMap.get(cat)
        orderMap.set(cat, prev === undefined ? s.category_order : Math.min(prev, s.category_order))
      }
    }

    const order = (cat: string) => orderMap.get(cat) ?? Number.MAX_SAFE_INTEGER
    return Array.from(categoryMap.entries())
      .sort(([a], [b]) => order(a) - order(b) || a.localeCompare(b))
      .map(([category, settings]) => ({ category, settings }))
  }, [state.settings])

  const groups: CategoryGroup[] = useMemo(() => {
    // Every whitespace-separated word must appear somewhere: "audit retention"
    // matches AUDIT_RETENTION_DAYS even though the words are not adjacent.
    const tokens = committedSearch.trim().toLowerCase().split(/\s+/).filter(Boolean)
    if (tokens.length === 0) return allGroups
    // The category and section label are searchable too: "audit security" finds
    // AUDIT_RETENTION_DAYS under "Auth & Security", and "jenkins"/"prow" match
    // every row in their CI Sources section.
    const matches = (s: ServerSetting, group: string) => {
      const text = `${s.label} ${s.key} ${s.env_var} ${s.description} ${group} ${s.section_label ?? ''}`.toLowerCase()
      return tokens.every(token => text.includes(token))
    }
    return allGroups
      .map(({ category, settings }) => ({
        category,
        settings: settings.filter(s => matches(s, category)),
      }))
      .filter(g => g.settings.length > 0)
  }, [allGroups, committedSearch])

  // ---- Jira auth method (explicit selection, persisted as jira_auth_mode) ----
  // The checkbox state comes ONLY from the persisted jira_auth_mode setting.
  const jiraAuthSetting = state.settings.find(s => s.key === 'jira_auth_mode')
  const persistedJiraMethod = parseJiraMethod(jiraAuthSetting?.value)
  // A method counts as configured only after its Test connection succeeded (#346).
  // The server attaches the verified-method marker to one settings item —
  // look it up by the marker, not by a specific key.
  const verifiedJiraMethod = parseJiraMethod(
    state.settings.find(s => s.jira_verified_method !== undefined)?.jira_verified_method,
  )
  function handleJiraMethodChange(method: JiraMethod | null) {
    setJiraModeError(null)
    if (method === null) {
      // Dropping the active method disables Jira — a verified method gets the
      // same confirmation as a switch; an unverified one applies immediately.
      if (persistedJiraMethod === verifiedJiraMethod) {
        setPendingJiraSwitch('none')
      } else {
        void applyJiraMode(null)
      }
    } else if (persistedJiraMethod && persistedJiraMethod === verifiedJiraMethod && persistedJiraMethod !== method) {
      // Switching away from a VERIFIED active method is never silent; a
      // selected-but-unverified method switches without a prompt (#346).
      setPendingJiraSwitch(method)
    } else {
      void applyJiraMode(method)
    }
  }

  // Shared by the Jira and Greenwave auth pickers: both persist a mode key and
  // must leave the admin on a working mode.
  async function switchAuthMode({
    modeKey,
    method,
    testTarget,
    testIntegration,
    onError,
    shouldTest,
  }: {
    modeKey: 'jira_auth_mode' | 'greenwave_auth_mode'
    method: string | null
    testTarget: string
    testIntegration: string
    onError: (err: string | null) => void
    shouldTest: boolean
  }) {
    // Cancel any open edit on a field the new method hides — otherwise the
    // test button stays disabled with no visible editor to save or cancel.
    // Re-checked after the save: keepEditor preserves the draft of a
    // still-visible field across the switch, but an editor opened mid-save on
    // a field the new method hides must still be cancelled (#346).
    const cancelHiddenEdit = () => {
      const key = editingKeyRef.current
      if (!key) return
      const setting = state.settings.find(s => s.key === key)
      const valueOf = (k: string) => (k === modeKey ? method ?? '' : settingValue(k))
      if (setting && !visibleWhenMet(setting, valueOf)) {
        dispatch({ type: 'CANCEL_EDIT' })
      }
    }
    cancelHiddenEdit()
    // keepEditor: a switch must not discard the draft of a field that stays
    // visible under the new method (e.g. jira_project_key) — only fields the new
    // method hides are cancelled above (#346).
    const error = await saveSettings({ [modeKey]: method ?? '' }, { keepEditor: true })
    onError(error)
    if (!error) cancelHiddenEdit()
    // The admin must land on a WORKING method: after a successful switch to a
    // real method, auto-run the existing test for it. Disabling an integration
    // never tests; the result is surfaced, the switch itself never reverts (#346).
    // Force so a switch supersedes any stale in-flight probe.
    if (shouldTest && !error) {
      void handleTestConnection(testTarget, testIntegration, { force: true })
    }
  }

  async function applyJiraMode(method: JiraMethod | null) {
    await switchAuthMode({
      modeKey: 'jira_auth_mode',
      method,
      testTarget: 'Jira',
      testIntegration: TEST_INTEGRATIONS.Jira,
      onError: setJiraModeError,
      shouldTest: Boolean(method),
    })
  }

  // ---- Greenwave auth mode (explicit selection, persisted as greenwave_auth_mode) ----
  // The picker state comes ONLY from the persisted greenwave_auth_mode setting;
  // unset or 'none' disables the exporter, so no credential field renders then.
  const greenwaveAuthSetting = state.settings.find(s => s.key === 'greenwave_auth_mode')
  const persistedGreenwaveMethod = parseGreenwaveMethod(greenwaveAuthSetting?.value)

  async function handleGreenwaveMethodChange(method: GreenwaveMethod) {
    // 'none' never tests (no credentials to test), and neither does an
    // explicitly DISABLED exporter: testing it would report a healthy
    // connection for something the server excludes from every push, which reads
    // as "greenwave works" when it does not. The manual button still tests on
    // demand.
    const greenwaveDisabled = settingValue('enable_greenwave').trim() === 'false'
    await switchAuthMode({
      modeKey: 'greenwave_auth_mode',
      method,
      testTarget: 'section:greenwave',
      testIntegration: SECTION_TEST_INTEGRATIONS.greenwave,
      onError: setGreenwaveModeError,
      shouldTest: method !== 'none' && !greenwaveDisabled,
    })
  }

  // ---- Test connection helpers ----
  const editedSetting = state.editingKey
    ? state.settings.find(s => s.key === state.editingKey) ?? null
    : null
  // Per-target generation counter + tab epoch: concurrent tests on the same
  // tab (e.g. Jenkins + Prow under CI Sources) run and report independently,
  // while any tab change invalidates all in-flight probes.
  const testGenerationsRef = useRef<Record<string, number>>({})
  const tabEpochRef = useRef(0)
  const testingTargetsRef = useRef<Set<string>>(new Set())

  async function handleTestConnection(
    target: string,
    integration: string,
    options?: { force?: boolean },
  ) {
    if (!options?.force && testingTargetsRef.current.has(target)) return
    testingTargetsRef.current.add(target)
    const tabEpoch = tabEpochRef.current
    const generation = (testGenerationsRef.current[target] ?? 0) + 1
    testGenerationsRef.current[target] = generation
    const isCurrent = () =>
      tabEpoch === tabEpochRef.current && generation === testGenerationsRef.current[target]

    setTestResults(prev => {
      if (!(target in prev)) return prev
      const next = { ...prev }
      delete next[target]
      return next
    })
    setTestingTargets(prev => {
      const next = new Set(prev)
      next.add(target)
      return next
    })
    try {
      const result = await api.testIntegration(integration)
      if (isCurrent()) {
        setTestResults(prev => ({ ...prev, [target]: result }))
      }
      // A successful Jira test persists jira_verified_method server-side even
      // after a tab change or retry supersedes the banner — refresh settings
      // for any successful Jira probe while mounted so the switch-confirmation
      // gate never stays stale (#346).
      if (result.ok && integration === 'jira' && mountedRef.current) {
        void fetchSettings(true)
      }
    } catch (err) {
      if (isCurrent()) {
        const message = err instanceof Error ? err.message : 'Test failed'
        setTestResults(prev => ({ ...prev, [target]: { ok: false, message } }))
      }
    } finally {
      if (isCurrent()) {
        testingTargetsRef.current.delete(target)
        setTestingTargets(prev => {
          if (!prev.has(target)) return prev
          const next = new Set(prev)
          next.delete(target)
          return next
        })
      }
    }
  }

  function handleTabChange(tab: string) {
    setHighlightTab('')
    setHighlighted('')
    dispatch({ type: 'CLEAR_RESET_ERROR' })
    setStoredTab(tab)
    // Always write ?tab= explicitly (including Server) so a shared link opens
    // the chosen tab even when the recipient's localStorage remembers another.
    patchSearchParams(setSearchParams, { tab })
    try {
      localStorage.setItem('rootcoz_settings_tab', tab)
    } catch {
      // ignore persistence failures
    }
  }

  // The strip follows the backend order above; the Server tab stays the tab a
  // first-time admin lands on (changing that is a UX decision, not a rename).
  // Precedence: transient ?highlight= tab jump > explicit ?tab= > localStorage > Server.
  const landingTab = allGroups.find(g => g.category === 'Server') ?? allGroups[0]
  const rawCandidateTab = highlightTab || urlTab || storedTab
  const matchedLegacyAlias = allGroups.some(g => g.category === rawCandidateTab)
    ? undefined
    : LEGACY_TAB_ALIASES[rawCandidateTab]
  const candidateTab = matchedLegacyAlias?.tab ?? rawCandidateTab
  const effectiveTab = allGroups.some(g => g.category === candidateTab)
    ? candidateTab
    : landingTab?.category ?? ''

  // Auto-expand the targeted collapsible section once when landing via a legacy
  // ?tab=Jenkins / ?tab=Prow / ?tab=GitHub+issues deep link or saved tab preference (#769, #824).
  const appliedLegacyAliasRef = useRef('')
  useEffect(() => {
    if (!matchedLegacyAlias) {
      appliedLegacyAliasRef.current = ''
      return
    }
    if (highlighted || state.settings.length === 0) return
    if (appliedLegacyAliasRef.current === rawCandidateTab) return
    appliedLegacyAliasRef.current = rawCandidateTab
    setExpandedSections((prev) => {
      if (prev.has(matchedLegacyAlias.section)) return prev
      const next = new Set(prev)
      next.add(matchedLegacyAlias.section)
      return next
    })
  }, [matchedLegacyAlias, rawCandidateTab, highlighted, state.settings.length])

  // Invalidate in-flight connection tests and release testing state on ANY
  // tab change — manual clicks AND Back/Forward URL navigations alike.
  const prevEffectiveTabRef = useRef(effectiveTab)
  useEffect(() => {
    if (prevEffectiveTabRef.current === effectiveTab) return
    prevEffectiveTabRef.current = effectiveTab
    tabEpochRef.current++
    testingTargetsRef.current.clear()
    setTestResults({})
    setTestingTargets(new Set())
    dispatch({ type: 'CLEAR_RESET_ERROR' })
  }, [effectiveTab])

  // ---- Live transcript directory usage (transcripts card) ----
  // The card follows the transcript rows themselves — they ship on Advanced
  // (the directory) and Data & retention (the budgets) — so no category name
  // is hardcoded here and a rename can never orphan it again (#585 E2E).
  const showsTranscriptsUsage = (category: string, settings: ServerSetting[]) =>
    !state.collapsedCategories.has(category)
    && settings.some(s => s.group === 'transcripts')
  // Only fetched while the transcript rows are actually on screen: the probe
  // samples CPU and walks the data directory, which no unrelated tab pays for.
  const transcriptsUsageVisible = groups.some(
    ({ category, settings }) =>
      showsTranscriptsUsage(category, settings)
      && (Boolean(committedSearch) || effectiveTab === category),
  )
  const [transcriptsUsage, setTranscriptsUsage] = useState<ServerStatusDisk | null>(null)
  const [transcriptsUsageLoading, setTranscriptsUsageLoading] = useState(false)
  // Bumped whenever the card becomes visible: a request started before a
  // leave-and-return no longer belongs to the visible card, so its (possibly
  // failed) answer is dropped instead of being shown as the current one.
  const transcriptsUsageGeneration = useRef(0)

  const fetchTranscriptsUsage = useCallback(async (generation = transcriptsUsageGeneration.current) => {
    setTranscriptsUsageLoading(true)
    try {
      const res = await api.get<{ disk?: ServerStatusDisk }>('/api/admin/server-status')
      if (generation !== transcriptsUsageGeneration.current) return
      if (!res || Array.isArray(res) || !res.disk) throw new Error('unexpected server-status payload')
      setTranscriptsUsage(res.disk)
    } catch {
      // A probe the server cannot read must render as "not visible", never 0 B.
      if (generation === transcriptsUsageGeneration.current) setTranscriptsUsage(null)
    } finally {
      if (generation === transcriptsUsageGeneration.current) setTranscriptsUsageLoading(false)
    }
  }, [])

  useEffect(() => {
    if (!transcriptsUsageVisible) return
    // A fresh request on every return, even while an earlier one is pending.
    transcriptsUsageGeneration.current += 1
    void fetchTranscriptsUsage(transcriptsUsageGeneration.current)
  }, [transcriptsUsageVisible, fetchTranscriptsUsage])

  // A highlighted row has to be visible: drop a search that filters it out,
  // open its category, expand it, then scroll to the row. One change per pass,
  // and the saved tab is left alone — following an audit link must not rewrite
  // the admin's own preference.
  useEffect(() => {
    if (!highlighted) {
      clearedHighlightRef.current = ''
      appliedHighlightTabRef.current = ''
      appliedHighlightSectionRef.current = ''
      return
    }
    // A filtered-out row is never rendered, so there would be nothing to mark.
    if (clearedHighlightRef.current !== highlighted) {
      clearedHighlightRef.current = highlighted
      if (searchInput || committedSearch) {
        commitSearchNow('')
        return
      }
    }
    const setting = state.settings.find(s => s.key === highlighted)
    const category = setting?.category
    if (category) {
      if (state.collapsedCategories.has(category)) {
        dispatch({ type: 'TOGGLE_CATEGORY', category })
        return
      }
      if (appliedHighlightTabRef.current !== highlighted) {
        appliedHighlightTabRef.current = highlighted
        if (category !== effectiveTab) {
          setHighlightTab(category)
          return
        }
      }
    }
    // Auto-expand a collapsible section that contains the highlighted setting
    // once per highlight so manually collapsing it during the 2.5s window sticks.
    if (setting && appliedHighlightSectionRef.current !== highlighted) {
      appliedHighlightSectionRef.current = highlighted
      if (setting.section && setting.section_collapsible && !expandedSections.has(setting.section)) {
        setExpandedSections((prev) => new Set(prev).add(setting.section!))
        return
      }
    }
    document
      .querySelector(`[data-setting-key="${CSS.escape(highlighted)}"]`)
      ?.scrollIntoView({ block: 'center' })
  }, [highlighted, searchInput, committedSearch, commitSearchNow, state.settings, state.collapsedCategories, effectiveTab, expandedSections])

  // ---- Per-category card (shared by the tab view and search results) ----
  function renderCategory(category: string, settings: ServerSetting[]) {
    const isCollapsed = state.collapsedCategories.has(category)
    // "Save to DB" affordance for env-sourced rows (null for db/default rows
    // and for server-only settings the backend owns exclusively). The
    // backend's persistable flag is authoritative — derived settings like
    // sidecar_url must not offer persistence even when env-sourced (#352).
    const saveToDbNode = (s: ServerSetting) =>
      s.source === 'env' && !s.server_only && s.persistable !== false ? (
        <SaveToDbButton saving={persistingKey === s.key} onClick={() => handlePersistEnv(s.key)} />
      ) : null
    // An auth-mode setting has no row of its own (E2E-F33): its label,
    // source, env line, reset and history live in its method selector card.
    const methodCardHeader = (setting: ServerSetting | undefined) => setting ? (
      <SettingRowHeader setting={setting} saveToDbNode={saveToDbNode(setting)}>
        {setting.source === 'db' && (
          <Button
            size="sm"
            variant="ghost"
            onClick={() => handleReset(setting.key)}
            disabled={state.resettingKeys.has(setting.key)}
            className="h-6 px-2 text-xs text-text-tertiary hover:text-signal-red"
            aria-label={`Reset ${setting.label}`}
          >
            {state.resettingKeys.has(setting.key) ? (
              <Loader2 className="h-3 w-3 animate-spin" />
            ) : (
              <RotateCcw className="h-3 w-3" />
            )}
          </Button>
        )}
      </SettingRowHeader>
    ) : undefined
    const methodCardHistory = (setting: ServerSetting | undefined) =>
      setting?.source === 'db' ? (
        <HistoryToggle
          settingKey={setting.key}
          sensitive={setting.sensitive}
          historyKey={state.historyKey}
          history={state.history}
          historyLoading={state.historyLoading}
          onShowHistory={() => handleShowHistory(setting.key)}
        />
      ) : null
    // Search must be able to find every field, so hiding only applies in the tab
    // view. The auth-mode settings are edited by their cards' selectors, so they
    // never get rows of their own (E2E-F33). Which field belongs to which mode
    // comes from the server's `visible_when` metadata, for Jira and Greenwave
    // alike. Hiding is rendering only: no hidden setting is ever reset or
    // written back (#585).
    const effectiveSettingValue = (key: string) =>
      key === 'enable_support_chat' && supportChatEnabling ? 'true' : settingValue(key)
    const rowSettings = settings.filter(s =>
      s.key !== 'jira_auth_mode' && s.key !== 'greenwave_auth_mode' && (
        Boolean(committedSearch) || visibleWhenMet(s, effectiveSettingValue)
      )
    )
    // One setting row; the map below supplies the shared key, data attribute and
    // match mark, so no branch can render an unaddressable row.
    const renderSettingRow = (setting: ServerSetting) => {
      if (setting.key === 'ai_provider' || setting.key === 'support_chat_provider') {
        const isSupport = setting.key === 'support_chat_provider'
        const editor = isSupport ? supportChatEditor : aiEditor
        return (
          <AiProviderSettingRow
            key={setting.key}
            setting={setting}
            editing={editor.providerEditing}
            value={editor.providerValue}
            displayValue={isSupport ? formatProviderLabel(setting.value, aiOriginalIds) : undefined}
            showCredentialSources={!isSupport}
            forceServer={isSupport}
            ariaLabel={isSupport ? 'Support Chat provider' : 'AI provider'}
            refreshing={refreshingCatalogModels}
            onRefresh={refreshCatalogModels}
            refreshAriaLabel={isSupport ? 'Refresh Support Chat providers' : 'Refresh AI providers'}
            notConfiguredLabel={
              isSupport ? 'Not configured' : 'Not configured (uses AI_PROVIDER env var)'
            }
            notice={!isSupport && aiDefaultUnserved ? (
              <p role="status" className="flex items-center gap-1.5 text-xs text-signal-amber">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                Not available on this server: {unservedDefaultReason(aiDefaultUnserved, savedAiProvider, savedAiModel)}.
                AI surfaces therefore show no provider selected. The default is left unchanged.
              </p>
            ) : undefined}
            saveToDbNode={saveToDbNode(setting)}
            onStartEdit={editor.startProviderEdit}
            onChange={editor.changeProvider}
            onCancel={editor.cancelProviderEdit}
            onSave={() => editor.saveProvider(editor.providerValue)}
            onReset={() => handleReset(setting.key)}
            saving={state.saving || isResettingAny}
            historyKey={state.historyKey}
            history={state.history}
            historyLoading={state.historyLoading}
            onShowHistory={() => handleShowHistory(setting.key)}
          />
        )
      }

      if (setting.key === 'ai_model' || setting.key === 'support_chat_model') {
        const isSupportChatModel = setting.key === 'support_chat_model'
        const editor = isSupportChatModel ? supportChatEditor : aiEditor
        return (
          <AiModelSettingRow
            key={setting.key}
            setting={setting}
            editing={editor.modelEditing}
            value={editor.modelValue}
            provider={editor.effectiveProvider}
            forceServer={isSupportChatModel}
            disableUnsessionable
            notConfiguredLabel={
              isSupportChatModel ? 'Not configured' : 'Not configured (uses AI_MODEL env var)'
            }
            refreshAriaLabel={isSupportChatModel ? 'Refresh Support Chat models' : undefined}
            saveToDbNode={saveToDbNode(setting)}
            providers={aiProviders}
            providerStatus={aiProviderStatus}
            canUseServer={canUseServerModels}
            canUseFree={canUseFreeProviders}
            refreshing={refreshingCatalogModels}
            onRefresh={refreshCatalogModels}
            onStartEdit={editor.startModelEdit}
            onChange={editor.setModelValue}
            onCancel={editor.cancelModelEdit}
            onSave={() => editor.saveModel(editor.modelValue)}
            onReset={() => handleReset(setting.key)}
            saving={state.saving || isResettingAny}
            historyKey={state.historyKey}
            history={state.history}
            historyLoading={state.historyLoading}
            onShowHistory={() => handleShowHistory(setting.key)}
          />
        )
      }

      // ---- ACTIVE_SERVER_PROVIDERS: always-visible provider picker ----
      if (setting.key === 'active_server_providers') {
        const options = setting.options ?? []
        const stored = parseActiveServerProviders(setting.value, options)
        // Stored IDs with no discovered option have no checkbox, so a
        // save must carry them through instead of dropping them.
        const undiscovered = stored.filter(p => !options.includes(p))
        // Saved selection limited to discovered options: a stale stored
        // ID keeps its place in the DB but has no checkbox to toggle.
        const saved = stored.filter(p => options.includes(p))
        const checked = serverProvidersDraft ?? saved
        const dirty = serverProvidersDraft !== null && !sameProviderSet(checked, saved)
        const toggle = (provider: string) =>
          setServerProvidersDraft(
            checked.includes(provider)
              ? checked.filter(p => p !== provider)
              : [...checked, provider],
          )
        return (
          <div key={setting.key} className="py-3 space-y-2">
            <SettingRowHeader setting={setting} saveToDbNode={saveToDbNode(setting)} />
            {options.length === 0 ? (
              setting.value.trim() ? (
                <div className="space-y-1.5">
                  <span className="text-xs text-text-secondary">
                    Restricted to: <span className="font-mono">{setting.value}</span>
                  </span>
                  <p className="flex items-center gap-1.5 text-xs text-signal-amber">
                    <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                    The restriction above stays in effect, but none of the listed providers currently holds a credential — add one under Server providers below.
                  </p>
                  {setting.source === 'db' && (
                    <Button size="sm" variant="ghost" onClick={() => handleReset(setting.key)} disabled={state.resettingKeys.has(setting.key)} className="h-7 text-xs text-text-tertiary hover:text-signal-red">
                      <RotateCcw className="mr-1 h-3 w-3" /> Reset
                    </Button>
                  )}
                </div>
              ) : (
                <span className="block text-xs text-text-tertiary italic">
                  No server providers configured — add a key under Server providers below.
                </span>
              )
            ) : (
              <div className="space-y-2">
                <div role="group" aria-label="Active server providers" className="space-y-1">
                  {options.map((provider) => (
                    <label key={provider} className="flex items-center gap-2 text-xs">
                      <Checkbox
                        checked={checked.includes(provider)}
                        onCheckedChange={() => toggle(provider)}
                        aria-label={provider}
                      />
                      <span className={`font-mono ${checked.includes(provider) ? 'text-text-primary' : 'text-text-tertiary line-through'}`}>
                        {provider}
                      </span>
                    </label>
                  ))}
                </div>
                {checked.length === 0 && (
                  <p className="flex items-center gap-1.5 text-xs text-signal-amber">
                    <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                    No providers selected — saving this activates ALL server providers (an empty value means all).
                  </p>
                )}
                <div className="flex items-center gap-2 pt-1">
                  {dirty && (
                    <>
                      <Button size="sm" onClick={() => handleSaveServerProviders(checked, options, undiscovered)} disabled={state.saving} className="h-7 text-xs">
                        {state.saving ? <><Loader2 className="mr-1 h-3 w-3 animate-spin" />Saving</> : 'Save'}
                      </Button>
                      <Button size="sm" variant="outline" onClick={() => setServerProvidersDraft(null)} disabled={state.saving} className="h-7 text-xs">Cancel</Button>
                    </>
                  )}
                  {setting.source === 'db' && (
                    <Button size="sm" variant="ghost" onClick={() => handleReset(setting.key)} disabled={state.resettingKeys.has(setting.key)} className="h-7 text-xs text-text-tertiary hover:text-signal-red">
                      <RotateCcw className="mr-1 h-3 w-3" /> Reset
                    </Button>
                  )}
                </div>
              </div>
            )}
            {setting.source === 'db' && setting.updated_by && (
              <p className="text-xs text-text-quaternary">Modified by {setting.updated_by}</p>
            )}
            {setting.source === 'db' && (
              <HistoryToggle
                settingKey={setting.key}
                sensitive={setting.sensitive}
                historyKey={state.historyKey}
                history={state.history}
                historyLoading={state.historyLoading}
                onShowHistory={() => handleShowHistory(setting.key)}
              />
            )}
          </div>
        )
      }

      // ---- PEER_AI_CONFIGS: structured editor ----
      if (setting.key === 'peer_ai_configs') {
        return (
          <div key={setting.key} className="py-3 space-y-2">
            <SettingRowHeader setting={setting} saveToDbNode={saveToDbNode(setting)} />
            {/* The editor is the row (E2E-F28): never hidden behind a link.
                Save/Cancel appear only while a draft differs from the stored
                value (E2E-F29/F30). */}
            <PeerConfigList
              peerConfigs={peers}
              setPeerConfigs={setPeers}
              addLabel="Add peer configuration"
              primaryThinkingLevel={settingValue('ai_thinking_level') || 'off'}
            />
            {(peersDirty || setting.source === 'db') && (
              <div className="flex items-center gap-2 pt-1">
                {peersDirty && (
                  <>
                    <Button size="sm" onClick={handleSavePeerConfig} disabled={state.saving} className="h-7 text-xs">
                      {state.saving ? <><Loader2 className="mr-1 h-3 w-3 animate-spin" />Saving</> : 'Save'}
                    </Button>
                    <Button size="sm" variant="outline" onClick={clearPeerDraft} className="h-7 text-xs">Cancel</Button>
                  </>
                )}
                {setting.source === 'db' && (
                  <Button size="sm" variant="ghost" onClick={() => handleReset(setting.key)} className="h-7 text-xs text-text-tertiary hover:text-signal-red">
                    <RotateCcw className="mr-1 h-3 w-3" /> Reset
                  </Button>
                )}
              </div>
            )}
            {setting.source === 'db' && setting.updated_by && (
              <p className="text-xs text-text-quaternary">Modified by {setting.updated_by}</p>
            )}
            {setting.source === 'db' && (
              <HistoryToggle
                settingKey={setting.key}
                sensitive={setting.sensitive}
                historyKey={state.historyKey}
                history={state.history}
                historyLoading={state.historyLoading}
                onShowHistory={() => handleShowHistory(setting.key)}
              />
            )}
          </div>
        )
      }

      // ---- ANALYSIS_REPOS / FIX_TARGET_REPOS: structured editors ----
      if (isRepoListSettingKey(setting.key)) {
        const repoKey = setting.key
        const savedRows = savedRepoRowsByKey[repoKey]
        const draft = repoDrafts[repoKey] ?? null
        const currentRows = draft ?? savedRows
        const dirty = draft !== null && (
          draft.length !== savedRows.length ||
          serializeAdditionalRepos(draft) !== serializeAdditionalRepos(savedRows)
        )
        const setCurrentRows: React.Dispatch<React.SetStateAction<RepoWithId[]>> = (action) =>
          setRepoDrafts(prev => {
            const base = prev[repoKey] ?? savedRows
            return { ...prev, [repoKey]: typeof action === 'function' ? action(base) : action }
          })
        return (
          <div key={repoKey} className="py-3 space-y-2">
            <SettingRowHeader setting={setting} saveToDbNode={saveToDbNode(setting)} />
            {/* Always inline, same empty/dirty contract as the peers above. */}
            <AdditionalReposList repos={currentRows} setRepos={setCurrentRows} />
            {(dirty || setting.source === 'db') && (
              <div className="flex items-center gap-2 pt-1">
                {dirty && (
                  <>
                    <Button size="sm" onClick={() => handleSaveRepos(repoKey, currentRows)} disabled={state.saving} className="h-7 text-xs">
                      {state.saving ? <><Loader2 className="mr-1 h-3 w-3 animate-spin" />Saving</> : 'Save'}
                    </Button>
                    <Button size="sm" variant="outline" onClick={() => clearRepoDraft(repoKey)} className="h-7 text-xs">Cancel</Button>
                  </>
                )}
                {setting.source === 'db' && (
                  <Button size="sm" variant="ghost" onClick={() => handleReset(repoKey)} className="h-7 text-xs text-text-tertiary hover:text-signal-red">
                    <RotateCcw className="mr-1 h-3 w-3" /> Reset
                  </Button>
                )}
              </div>
            )}
            {setting.source === 'db' && setting.updated_by && (
              <p className="text-xs text-text-quaternary">Modified by {setting.updated_by}</p>
            )}
            {setting.source === 'db' && (
              <HistoryToggle
                settingKey={repoKey}
                sensitive={setting.sensitive}
                historyKey={state.historyKey}
                history={state.history}
                historyLoading={state.historyLoading}
                onShowHistory={() => handleShowHistory(repoKey)}
              />
            )}
          </div>
        )
      }

      // ---- TAG_FACETS: structured inline editor (#658) ----
      if (setting.key === 'tag_facets') {
        return (
          <div key={setting.key} className="py-3 space-y-2">
            <SettingRowHeader setting={setting} saveToDbNode={saveToDbNode(setting)} />
            <TagFacetsEditor
              facets={tagFacets}
              onChange={setTagFacetsDraft}
              disabled={state.saving}
            />
            {(tagFacetsDirty || setting.source === 'db') && (
              <div className="flex items-center gap-2 pt-1">
                {tagFacetsDirty && (
                  <>
                    <Button size="sm" onClick={handleSaveTagFacets} disabled={state.saving} className="h-7 text-xs">
                      {state.saving ? <><Loader2 className="mr-1 h-3 w-3 animate-spin" />Saving</> : 'Save'}
                    </Button>
                    <Button size="sm" variant="outline" onClick={() => setTagFacetsDraft(null)} className="h-7 text-xs">Cancel</Button>
                  </>
                )}
                {setting.source === 'db' && (
                  <Button size="sm" variant="ghost" onClick={() => handleReset(setting.key)} className="h-7 text-xs text-text-tertiary hover:text-signal-red">
                    <RotateCcw className="mr-1 h-3 w-3" /> Reset
                  </Button>
                )}
              </div>
            )}
            {setting.source === 'db' && setting.updated_by && (
              <p className="text-xs text-text-quaternary">Modified by {setting.updated_by}</p>
            )}
            {setting.source === 'db' && (
              <HistoryToggle
                settingKey={setting.key}
                sensitive={setting.sensitive}
                historyKey={state.historyKey}
                history={state.history}
                historyLoading={state.historyLoading}
                onShowHistory={() => handleShowHistory(setting.key)}
              />
            )}
          </div>
        )
      }

      // ---- Enumerated settings: a picker, not a free-text box (#379) ----
      if (setting.options?.length || setting.options_source) {
        const nonReasoningThinking =
          (setting.key === 'ai_thinking_level' &&
            isModelReasoningSupported(
              aiProviders,
              settingValue('ai_provider'),
              settingValue('ai_model'),
            ) === false) ||
          (setting.key === 'support_chat_thinking_level' &&
            isModelReasoningSupported(
              aiProviders,
              supportChatEditor.effectiveProvider,
              supportChatEditor.effectiveModel,
            ) === false)
        const dynamic = setting.options_source
          ? dynamicOptions[setting.options_source] ?? LOADING_OPTIONS
          : undefined
        return (
          <EnumSettingRow
            key={setting.key}
            setting={nonReasoningThinking ? { ...setting, value: 'off' } : setting}
            saveToDbNode={saveToDbNode(setting)}
            dynamic={dynamic}
            disabled={nonReasoningThinking}
            hint={nonReasoningThinking ? NON_REASONING_HINT : undefined}
            saving={state.saving}
            resetting={state.resettingKeys.has(setting.key)}
            historyKey={state.historyKey}
            history={state.history}
            historyLoading={state.historyLoading}
            onShowHistory={() => handleShowHistory(setting.key)}
            onSave={(value) => handleSave(setting.key, value)}
            onReset={() => handleReset(setting.key)}
          />
        )
      }

      // ---- Default: generic SettingRow ----
      // Lockout is one setting with a switch and a number (E2E-F34): while the
      // switch is off the number cannot be edited, and says why.
      const lockoutOff = setting.key === 'login_lockout_threshold' &&
        state.settings.some(s => s.key === 'login_lockout_enabled' && s.value === 'false')
      const isEnablingSupportChatRow = setting.key === 'enable_support_chat' && supportChatEnabling
      const displaySetting = isEnablingSupportChatRow ? { ...setting, value: 'true' } : setting
      const rowEl = (
        <SettingRow
          key={setting.key}
          setting={displaySetting}
          saveToDbNode={saveToDbNode(setting)}
          hint={lockoutOff ? LOCKOUT_OFF_HINT : settingHint(category, persistedJiraMethod, setting)}
          disabled={lockoutOff || (setting.type === 'boolean' && isResettingAny)}
          isEditing={state.editingKey === setting.key}
          editValue={state.editValue}
          saving={state.saving}
          resetting={state.resettingKeys.has(setting.key)}
          revealed={state.revealedKeys.has(setting.key)}
          historyKey={state.historyKey}
          history={state.history}
          historyLoading={state.historyLoading}
          onShowHistory={() => handleShowHistory(setting.key)}
          revealedValue={state.revealedValues[setting.key]}
          onStartEdit={() =>
            dispatch({
              type: 'START_EDIT',
              key: setting.key,
              // Unrevealed sensitive settings must never seed the editor with
              // the server's masked value — start empty so the admin must type
              // a replacement (#585 Qodo finding 15).
              currentValue: setting.sensitive
                ? (state.revealedValues[setting.key] ?? '')
                : setting.value,
            })
          }
          onCancelEdit={() => dispatch({ type: 'CANCEL_EDIT' })}
          onSetEditValue={(v) => dispatch({ type: 'SET_EDIT_VALUE', value: v })}
          onSave={() => handleSave(setting.key, state.editValue)}
          onReset={() => handleReset(setting.key)}
          onToggleReveal={() => handleToggleReveal(setting.key)}
          onBooleanToggle={() => handleBooleanToggle(setting.key, setting.value)}
        />
      )
      if (!isEnablingSupportChatRow) return rowEl
      return (
        <div key={setting.key}>
          {rowEl}
          <div role="status" className="flex items-center gap-2 pb-2 text-xs text-signal-amber">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
            <span>Select a provider and model below and click Save to enable Support Chat.</span>
            <Button size="sm" variant="ghost" disabled={state.saving || isResettingAny} onClick={cancelSupportChatEnable} className="h-6 px-2 text-xs">
              Cancel
            </Button>
          </div>
        </div>
      )
    }

    function renderSettingRowInRow(setting: ServerSetting) {
      return (
        <div
          key={setting.key}
          data-setting-key={setting.key}
          // A mark that costs no layout: no border, no size change.
          className={highlighted === setting.key ? `rounded-md ${HIGHLIGHT_BG_CLASS}` : undefined}
        >
          {renderSettingRow(setting)}
        </div>
      )
    }

    // Section-aware renderer: ungrouped rows on top, then non-collapsible
    // sections (e.g. generic SSO policy), then collapsible sections (providers).
    // The server declares which section owns each setting and whether it is
    // collapsible, so a provider this UI has never heard of still gets its own
    // block — the frontend never enumerates providers.
    function renderSections(rows: ServerSetting[]) {
      const ungrouped = rows.filter((s) => !s.section)
      const nonCollapsible = new Map<string, { label: string; rows: ServerSetting[] }>()
      const collapsible = new Map<string, { label: string; rows: ServerSetting[] }>()
      // Seed every collapsible section from the unfiltered-by-visibility
      // settings in server declaration order first, so a search that matches
      // only one exporter cannot reorder the sections alphabetically.
      // A section whose only setting owns a card instead of a row (an auth
      // mode) also gets its block, so its card stays reachable.
      for (const s of settings) {
        if (!s.section || !s.section_collapsible || collapsible.has(s.section)) continue
        collapsible.set(s.section, { label: s.section_label || s.section, rows: [] })
      }
      for (const s of rows) {
        if (!s.section) continue
        const target = s.section_collapsible ? collapsible : nonCollapsible
        const entry = target.get(s.section) ?? {
          label: s.section_label || s.section,
          rows: [],
        }
        entry.rows.push(s)
        target.set(s.section, entry)
      }

      const greenwaveAuthInView = settings.find((s) => s.key === 'greenwave_auth_mode')
      const isSearching = Boolean(committedSearch)
      const activeSearchCollapsed =
        searchCollapseState.query === committedSearch ? searchCollapseState.collapsed : null

      const isSsoProviderCategory = category === 'Auth & Security'

      const renderSectionTestButton = (id: string, sectionLabel: string) => {
        const sectionIntegration = SECTION_TEST_INTEGRATIONS[id]
        if (!sectionIntegration) return null
        const sectionTarget = `section:${id}`
        return (
          <TestConnectionButton
            targetLabel={sectionLabel}
            testing={testingTargets.has(sectionTarget)}
            disabledByEdit={editedSetting?.category === category && editedSetting?.section === id}
            onClick={() => handleTestConnection(sectionTarget, sectionIntegration)}
          />
        )
      }

      const renderSectionTestBanner = (id: string) => {
        const result = testResults[`section:${id}`]
        return result ? <TestResultBanner result={result} className="mx-0 mb-3" /> : null
      }

      const hasAboveCollapsible = ungrouped.length > 0 || nonCollapsible.size > 0

      return (
        <>
          {ungrouped.length > 0 && (
            <div className="divide-y divide-border-default">
              {ungrouped.map(renderSettingRowInRow)}
            </div>
          )}
          {Array.from(nonCollapsible.entries()).map(([id, { label: sectionLabel, rows }], index) => {
            const showDivider = ungrouped.length > 0 || index > 0
            return (
              <div
                key={id}
                className={showDivider ? 'mt-5 border-t border-border-default pt-4' : undefined}
                data-setting-section={id}
              >
                <div className="mb-2 flex items-center justify-between gap-2">
                  <h4 className="text-xs font-semibold tracking-wide text-text-tertiary uppercase">
                    {sectionLabel}
                  </h4>
                  {renderSectionTestButton(id, sectionLabel)}
                </div>
                {renderSectionTestBanner(id)}
                <div className="divide-y divide-border-default">
                  {rows.map(renderSettingRowInRow)}
                </div>
                {id === 'db_backup' && <DbBackupPanel refreshToken={backupRefreshToken} />}
              </div>
            )
          })}
          {Array.from(collapsible.entries()).map(([id, { label: sectionLabel, rows }], index) => {
            const isOpen = isSearching
              ? !(activeSearchCollapsed?.has(id) ?? false)
              : expandedSections.has(id)
            // The auth mode owns no row of its own, so it must only render and
            // count toward the section's settings count when in view.
            const showGreenwaveAuthCard = id === 'greenwave' && Boolean(greenwaveAuthInView)
            const enableGreenwaveRow =
              id === 'greenwave' ? rows.find((r) => r.key === 'enable_greenwave') : undefined
            const remainingRows = enableGreenwaveRow
              ? rows.filter((r) => r.key !== 'enable_greenwave')
              : rows
            const settingCount = rows.length + (showGreenwaveAuthCard ? 1 : 0)
            const ssoBadge = isSsoProviderCategory
              ? (() => {
                  const setCount = rows.filter((r) => r.is_set ?? Boolean(r.value)).length
                  const badgeClass =
                    setCount === rows.length && rows.length > 0
                      ? 'border-signal-green/30 bg-signal-green/10 text-signal-green'
                      : setCount > 0
                        ? 'border-signal-amber/30 bg-signal-amber/10 text-signal-amber'
                        : 'border-border-muted bg-surface-elevated text-text-tertiary'
                  const badgeText =
                    setCount === rows.length && rows.length > 0
                      ? 'Configured'
                      : setCount > 0
                        ? `Partial (${setCount}/${rows.length})`
                        : 'Not configured'
                  return { badgeClass, badgeText }
                })()
              : null
            const containerClass = hasAboveCollapsible
              ? 'mt-4'
              : index > 0
                ? 'mt-4 border-t border-border-default pt-4'
                : undefined

            return (
              <div
                key={id}
                className={containerClass}
                data-setting-section={id}
                data-sso-provider={isSsoProviderCategory ? id : undefined}
              >
                <div className="flex w-full items-center justify-between gap-2">
                  <button
                    type="button"
                    aria-expanded={isOpen}
                    className="flex min-w-0 flex-1 items-center gap-2 rounded-md px-1 py-1.5 text-left transition-colors hover:bg-surface-hover"
                    onClick={() => {
                      if (isOpen && !state.saving && editedSetting?.category === category && editedSetting?.section === id) {
                        dispatch({ type: 'CANCEL_EDIT' })
                      }
                      if (isSearching) {
                        setSearchCollapseState((prev) => {
                          const base = prev.query === committedSearch ? prev.collapsed : new Set<string>()
                          const next = new Set(base)
                          if (next.has(id)) next.delete(id)
                          else next.add(id)
                          return { query: committedSearch, collapsed: next }
                        })
                      } else {
                        setExpandedSections((prev) => {
                          const next = new Set(prev)
                          if (next.has(id)) next.delete(id)
                          else next.add(id)
                          return next
                        })
                      }
                    }}
                  >
                    {isOpen ? (
                      <ChevronDown className="h-4 w-4 shrink-0 text-text-tertiary" />
                    ) : (
                      <ChevronRight className="h-4 w-4 shrink-0 text-text-tertiary" />
                    )}
                    <span className="text-xs font-semibold tracking-wide text-text-tertiary uppercase">
                      {sectionLabel}
                    </span>
                    {!isSsoProviderCategory && (
                      <span className="text-xs text-text-tertiary">
                        ({settingCount} {settingCount === 1 ? 'setting' : 'settings'})
                      </span>
                    )}
                    {ssoBadge && (
                      <span
                        className={`ml-auto inline-flex items-center rounded-full border px-2 py-0.5 text-xs font-medium ${ssoBadge.badgeClass}`}
                      >
                        {ssoBadge.badgeText}
                      </span>
                    )}
                  </button>
                  {renderSectionTestButton(id, sectionLabel)}
                </div>
                {renderSectionTestBanner(id)}
                {isOpen && (
                  <>
                    {enableGreenwaveRow && (
                      <div className="divide-y divide-border-default">
                        {renderSettingRowInRow(enableGreenwaveRow)}
                      </div>
                    )}
                    {showGreenwaveAuthCard && (
                      <AuthMethodSelectCard
                        settingKey="greenwave_auth_mode"
                        highlighted={highlighted === 'greenwave_auth_mode'}
                        label="Greenwave auth method"
                        methods={GREENWAVE_METHODS}
                        selected={persistedGreenwaveMethod}
                        saving={state.saving}
                        error={greenwaveModeError}
                        header={methodCardHeader(greenwaveAuthSetting)}
                        history={methodCardHistory(greenwaveAuthSetting)}
                        footer="Unset disables the exporter. None is an active mode: it sends no credentials (and is the only mode that may use a loopback http:// URL)."
                        placeholder="Not set — exporter disabled"
                        onSelect={(value) => void handleGreenwaveMethodChange(value as GreenwaveMethod)}
                      />
                    )}
                    {remainingRows.length > 0 && (
                      <div className="divide-y divide-border-default">
                        {remainingRows.map(renderSettingRowInRow)}
                      </div>
                    )}
                    {id === 'server_providers' && <ServerProvidersCard />}
                  </>
                )}
              </div>
            )
          })}
        </>
      )
    }

    return (
      <Card key={category}>
        <div className="flex w-full items-center justify-between gap-2 px-4 py-3">
          <button
            type="button"
            onClick={() => dispatch({ type: 'TOGGLE_CATEGORY', category })}
            className="flex min-w-0 flex-1 items-center gap-2 rounded-md px-1 text-left transition-colors hover:bg-surface-hover"
            aria-expanded={!isCollapsed}
          >
            {isCollapsed ? (
              <ChevronRight className="h-4 w-4 shrink-0 text-text-tertiary" />
            ) : (
              <ChevronDown className="h-4 w-4 shrink-0 text-text-tertiary" />
            )}
            <span className="font-display text-sm font-semibold text-text-primary">
              {category}
            </span>
            <span className="text-xs text-text-tertiary">
              ({settings.length} {settings.length === 1 ? 'setting' : 'settings'})
            </span>
          </button>
          {TEST_INTEGRATIONS[category] && (
            <TestConnectionButton
              targetLabel={category}
              testing={testingTargets.has(category)}
              disabledByEdit={editedSetting?.category === category}
              onClick={() => handleTestConnection(category, TEST_INTEGRATIONS[category])}
            />
          )}
        </div>
        {testResults[category] && <TestResultBanner result={testResults[category]} />}
        {!isCollapsed && (
          <CardContent className="px-4 pb-4 pt-0">
            {category === 'Jira' && (
              <JiraAuthMethodControl
                selected={persistedJiraMethod}
                saving={state.saving}
                pendingSwitch={pendingJiraSwitch}
                error={jiraModeError}
                onChange={handleJiraMethodChange}
                onCancelSwitch={() => setPendingJiraSwitch(null)}
                onConfirmSwitch={() => {
                  const target = pendingJiraSwitch
                  setPendingJiraSwitch(null)
                  if (target) void applyJiraMode(target === 'none' ? null : target)
                }}
                header={methodCardHeader(jiraAuthSetting)}
                history={methodCardHistory(jiraAuthSetting)}
              />
            )}
            {category === 'Jira' && (persistedJiraMethod === 'oauth' || persistedJiraMethod === 'atst') && (
              <JiraOauthUrlRow
                cloudId={state.settings.find(s => s.key === 'atlassian_oauth_cloud_id')?.value ?? ''}
              />
            )}
            {settings.some((s) => s.section)
              ? renderSections(rowSettings)
              : (
                <div className="divide-y divide-border-default">
                  {rowSettings.map(renderSettingRowInRow)}
                </div>
              )}
            {showsTranscriptsUsage(category, rowSettings)
              && (
                <SidecarTranscriptsUsage
                  disk={transcriptsUsage}
                  loading={transcriptsUsageLoading}
                  onRefresh={() => void fetchTranscriptsUsage()}
                />
              )}

          </CardContent>
        )}
      </Card>
    )
  }

  // ---- Render ----
  if (!isAdmin) {
    return (
      <div className="flex flex-col items-center justify-center py-16 text-center">
        <p className="text-text-secondary">Admin access required.</p>
      </div>
    )
  }

  return (
    <TooltipProvider delayDuration={200}>
      <div className="space-y-6">
        {/* Header */}
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0">
            <h1 className="font-display text-xl font-bold text-text-primary">Server Settings</h1>
            <p className="mt-0.5 text-sm text-text-tertiary">
              {state.settings.length} settings across {groups.length} {groups.length === 1 ? 'category' : 'categories'}
            </p>
          </div>
          <div className="flex min-w-0 max-w-full flex-wrap items-center gap-2">
            <div className="relative w-full min-w-[180px] flex-1 sm:w-64 sm:flex-initial">
              <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-text-tertiary" />
              <Input
                value={searchInput}
                onChange={(e) => setSearchInput(e.target.value)}
                placeholder="Search settings..."
                className="h-9 pl-9 text-sm"
                aria-label="Search settings"
              />
            </div>
            <Button
              size="sm"
              variant="outline"
              className="h-9 shrink-0"
              onClick={handleExport}
              disabled={exporting}
            >
              {exporting ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Download className="mr-1 h-3.5 w-3.5" />}
              Export settings
            </Button>
            <Button
              size="sm"
              variant="outline"
              className="h-9 shrink-0"
              onClick={() => importFileRef.current?.click()}
              disabled={importing}
            >
              {importing ? <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" /> : <Upload className="mr-1 h-3.5 w-3.5" />}
              Import settings
            </Button>
            <Button
              size="sm"
              variant="outline"
              className="h-9 shrink-0"
              onClick={handleDownloadDb}
              disabled={downloadingDb}
            >
              {downloadingDb ? (
                <Loader2 className="mr-1 h-3.5 w-3.5 animate-spin" />
              ) : (
                <Database className="mr-1 h-3.5 w-3.5" />
              )}
              Download DB
            </Button>
            <input
              ref={importFileRef}
              type="file"
              accept="application/json"
              className="hidden"
              onChange={handleImportFile}
            />
          </div>
        </div>

        {/* Error */}
        {state.error && (
          <p role="alert" className="text-center text-signal-red py-4">{state.error}</p>
        )}

        {/* Save error toast */}
        {state.saveError && (
          <p role="alert" className="text-center text-signal-red text-sm py-2">{state.saveError}</p>
        )}
        {state.refreshError && (
          <p role="alert" className="text-center text-signal-red text-sm py-2">{state.refreshError}</p>
        )}
        {state.resetError && (
          <p role="alert" className="text-center text-signal-red text-sm py-2">{state.resetError}</p>
        )}

        {/* Save-response warnings (e.g. sidecar_host trust warning) */}
        {saveWarning && (
          <p role="status" className="text-center text-signal-amber text-sm py-2">{saveWarning}</p>
        )}

        {/* Export/import errors (#361) */}
        {settingsIoError && (
          <p role="alert" className="text-center text-signal-red text-sm py-2">{settingsIoError}</p>
        )}

        {/* Import summary (#361) */}
        {importResult && (
          <div role="status" className="space-y-2 rounded-lg border border-border-default bg-surface-card p-4 text-sm">
            <div className="flex items-center justify-between">
              <span className="font-medium text-text-primary">
                Imported {Object.keys(importResult.applied).length} setting{Object.keys(importResult.applied).length === 1 ? '' : 's'}, {importResult.unchanged.length} unchanged
              </span>
              <button
                type="button"
                onClick={() => setImportResult(null)}
                className="rounded-md p-1 text-text-tertiary hover:bg-surface-hover hover:text-text-secondary"
                aria-label="Dismiss import summary"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
            {importResult.restart_required.length > 0 && (
              <p className="flex items-center gap-1.5 text-signal-amber">
                <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                Restart required for: {importResult.restart_required.join(', ')}
              </p>
            )}
            {Object.entries(importResult.applied).map(([key, diff]) => (
              <p key={key} className="font-mono text-xs text-text-secondary">
                {key}: {diff.from ?? '(not set)'} &rarr; {diff.to}
              </p>
            ))}
            {importResult.warnings?.map(warning => (
              <p key={warning} className="text-xs text-signal-amber">{warning}</p>
            ))}
          </div>
        )}

        {/* Export dialog (#361): the secrets choice lives with the export action. */}
        <AlertDialog open={exportOpen} onOpenChange={setExportOpen}>
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>Export settings</AlertDialogTitle>
              <AlertDialogDescription>
                Download a JSON document of the saved server settings, ready to import on another instance.
              </AlertDialogDescription>
            </AlertDialogHeader>
            <label className="flex items-start gap-2 rounded-md border border-border-default p-3 text-sm text-text-primary">
              <Checkbox
                checked={includeSecrets}
                onCheckedChange={(checked) => setIncludeSecrets(checked === true)}
                aria-label="Include secrets in export"
                className="mt-0.5"
              />
              <span>
                Include secrets (API keys, tokens, passwords)
                {includeSecrets && (
                  <span className="mt-1 block text-xs text-signal-amber">
                    The file will contain them in plaintext. Store and transfer it securely, and delete it once imported.
                  </span>
                )}
              </span>
            </label>
            <AlertDialogFooter>
              <AlertDialogCancel>Cancel</AlertDialogCancel>
              <AlertDialogAction
                onClick={() => {
                  setExportOpen(false)
                  void runExport()
                }}
              >
                Export
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>

        {/* Import confirmation (#361) */}
        <AlertDialog open={importDoc !== null} onOpenChange={(open) => !open && setImportDoc(null)}>
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle>Import settings</AlertDialogTitle>
              <AlertDialogDescription>
                Apply the settings from {importDoc?.name}? Values in the file overwrite the current database overrides — the import is validated first and rejected as a whole if any value is invalid.
              </AlertDialogDescription>
            </AlertDialogHeader>
            {/* The page-level alert sits behind the dialog overlay — while the
                dialog stays open for a retry, the error must be visible here. */}
            {importDoc && settingsIoError && (
              <p role="alert" className="text-signal-red text-sm">{settingsIoError}</p>
            )}
            <AlertDialogFooter>
              <AlertDialogCancel>Cancel</AlertDialogCancel>
              <AlertDialogAction
                onClick={e => {
                  // Keep the dialog open — handleConfirmImport closes it via
                  // importDoc only on success; a failed import must stay
                  // retryable without reselecting the file.
                  e.preventDefault()
                  void handleConfirmImport()
                }}
              >
                {importing ? 'Importing…' : 'Import'}
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>

        {/* Loading skeleton */}
        {state.loading ? (
          <div className="space-y-4">
            {Array.from({ length: 3 }).map((_, i) => (
              <Skeleton key={i} className="h-48 w-full" />
            ))}
          </div>
        ) : groups.length === 0 ? (
          <div className="flex flex-col items-center justify-center rounded-lg border border-border-muted bg-surface-card py-16 text-center">
            <p className="text-text-secondary">
              {committedSearch ? 'No settings match your search.' : 'No settings found.'}
            </p>
          </div>
        ) : committedSearch ? (
          <div>
            <h2 className="font-display text-sm font-semibold text-text-primary">Search results</h2>
            <p className="mb-3 mt-0.5 text-xs text-text-tertiary">
              {groups.reduce((n, g) => n + g.settings.length, 0)} settings match &ldquo;{committedSearch}&rdquo;
            </p>
            <div className="space-y-4">
              {groups.map(({ category, settings }) => renderCategory(category, settings))}
            </div>
          </div>
        ) : (
          <Tabs value={effectiveTab} onValueChange={handleTabChange}>
            <TabsList className="flex w-full">
              {allGroups.map(({ category }) => (
                <TabsTrigger key={category} value={category}>
                  {category}
                </TabsTrigger>
              ))}
            </TabsList>
            {allGroups.map(({ category, settings }) => (
              <TabsContent key={category} value={category}>
                {renderCategory(category, settings)}
              </TabsContent>
            ))}
          </Tabs>
        )}
      </div>
    </TooltipProvider>
  )
}

// ---------------------------------------------------------------------------
// AI Setting Row (shared by ai_provider and ai_model)
// ---------------------------------------------------------------------------

interface AiSettingRowProps {
  setting: ServerSetting
  editing: boolean
  /** Formatted display text when collapsed (defaults to `setting.value`). */
  displayValue?: string
  saveToDbNode?: React.ReactNode
  onStartEdit: (currentValue: string) => void
  onCancel: () => void
  onSave: () => void
  onReset: () => void
  saving: boolean
  historyKey: string
  history: HistoryEntry[]
  historyLoading: boolean
  onShowHistory: () => void
  children: React.ReactNode  // The actual editor (ProviderSelect or ModelCombobox)
  /** Row-level warning rendered next to the stored value (never an editor state). */
  notice?: React.ReactNode
  configureLabel: string  // e.g. "Configure provider" or "Configure model"
  notConfiguredLabel: string  // e.g. "Not configured (uses AI_PROVIDER env var)"
}

function AiSettingRow({
  setting,
  editing,
  displayValue,
  saveToDbNode,
  onStartEdit,
  onCancel,
  onSave,
  onReset,
  saving,
  historyKey,
  history,
  historyLoading,
  onShowHistory,
  children,
  notice,
  configureLabel,
  notConfiguredLabel,
}: AiSettingRowProps) {
  const shownValue = displayValue || setting.value
  return (
    <div key={setting.key} className="py-3 space-y-2">
      <SettingRowHeader setting={setting} saveToDbNode={saveToDbNode} />
      {editing ? (
        <div className="space-y-3">
          {children}
          <div className="flex items-center gap-2 pt-1">
            <Button size="sm" onClick={onSave} disabled={saving} className="h-7 text-xs">
              {saving ? <><Loader2 className="mr-1 h-3 w-3 animate-spin" />Saving</> : 'Save'}
            </Button>
            <Button size="sm" variant="outline" onClick={onCancel} disabled={saving} className="h-7 text-xs">Cancel</Button>
            {setting.source === 'db' && (
              <Button size="sm" variant="ghost" onClick={onReset} disabled={saving} className="h-7 text-xs text-text-tertiary hover:text-signal-red">
                <RotateCcw className="mr-1 h-3 w-3" /> Reset
              </Button>
            )}
          </div>
        </div>
      ) : (
        <div>
          {shownValue ? (
            <span className="inline-flex items-center rounded-md bg-surface-elevated px-2 py-0.5 text-xs font-mono border border-border-default text-text-primary truncate max-w-md">
              {shownValue}
            </span>
          ) : (
            <span className="text-xs text-text-tertiary italic">{notConfiguredLabel}</span>
          )}
          <button type="button" onClick={() => onStartEdit(setting.value || '')} className="mt-1.5 block text-xs text-text-link hover:text-signal-blue font-medium">
            {configureLabel}
          </button>
        </div>
      )}
      {notice}
      {setting.source === 'db' && setting.updated_by && (
        <p className="text-xs text-text-quaternary">Modified by {setting.updated_by}</p>
      )}
      {setting.source === 'db' && (
        <HistoryToggle
          settingKey={setting.key}
          sensitive={setting.sensitive}
          historyKey={historyKey}
          history={history}
          historyLoading={historyLoading}
          onShowHistory={() => onShowHistory()}
        />
      )}
    </div>
  )
}

interface AiProviderSettingRowProps {
  setting: ServerSetting
  editing: boolean
  value: string
  displayValue?: string
  showCredentialSources?: boolean
  forceServer?: boolean
  ariaLabel?: string
  refreshing?: boolean
  onRefresh?: () => void
  refreshAriaLabel?: string
  notConfiguredLabel: string
  notice?: React.ReactNode
  saveToDbNode?: React.ReactNode
  onStartEdit: (currentValue: string) => void
  onChange: (value: string) => void
  onCancel: () => void
  onSave: () => void
  onReset: () => void
  saving: boolean
  historyKey: string
  history: HistoryEntry[]
  historyLoading: boolean
  onShowHistory: () => void
}

function AiProviderSettingRow({
  setting,
  editing,
  value,
  displayValue,
  showCredentialSources = false,
  forceServer = false,
  ariaLabel,
  refreshing = false,
  onRefresh,
  refreshAriaLabel = 'Refresh providers',
  notConfiguredLabel,
  notice,
  saveToDbNode,
  onStartEdit,
  onChange,
  onCancel,
  onSave,
  onReset,
  saving,
  historyKey,
  history,
  historyLoading,
  onShowHistory,
}: AiProviderSettingRowProps) {
  return (
    <AiSettingRow
      setting={setting}
      editing={editing}
      displayValue={displayValue}
      saveToDbNode={saveToDbNode}
      onStartEdit={onStartEdit}
      onCancel={onCancel}
      onSave={onSave}
      onReset={onReset}
      saving={saving}
      historyKey={historyKey}
      history={history}
      historyLoading={historyLoading}
      onShowHistory={onShowHistory}
      configureLabel="Configure provider"
      notConfiguredLabel={notConfiguredLabel}
      notice={notice}
    >
      <div className="flex items-center gap-2">
        <div className="min-w-0 flex-1 max-w-3xl">
          <ProviderSelect
            showCredentialSources={showCredentialSources}
            forceServer={forceServer}
            ariaLabel={ariaLabel}
            value={value}
            onChange={onChange}
          />
        </div>
        {onRefresh && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                variant="ghost"
                size="icon"
                onClick={onRefresh}
                disabled={refreshing}
                className="h-8 w-8 shrink-0"
                aria-label={refreshAriaLabel}
              >
                <RefreshCw className={`h-4 w-4 ${refreshing ? 'animate-spin' : ''}`} />
              </Button>
            </TooltipTrigger>
            <TooltipContent>Refresh providers from sidecar</TooltipContent>
          </Tooltip>
        )}
      </div>
    </AiSettingRow>
  )
}

interface AiModelSettingRowProps {
  setting: ServerSetting
  editing: boolean
  value: string
  provider: string
  forceServer?: boolean
  disableUnsessionable?: boolean
  notConfiguredLabel: string
  refreshAriaLabel?: string
  saveToDbNode?: React.ReactNode
  providers: Record<string, AiModel[]>
  providerStatus: Record<string, ProviderStatus>
  canUseServer: boolean
  canUseFree: boolean
  refreshing: boolean
  onRefresh: () => void
  onStartEdit: (currentValue: string) => void
  onChange: (value: string) => void
  onCancel: () => void
  onSave: () => void
  onReset: () => void
  saving: boolean
  historyKey: string
  history: HistoryEntry[]
  historyLoading: boolean
  onShowHistory: () => void
}

function AiModelSettingRow({
  setting,
  editing,
  value,
  provider,
  forceServer = false,
  disableUnsessionable = true,
  notConfiguredLabel,
  refreshAriaLabel,
  saveToDbNode,
  providers,
  providerStatus,
  canUseServer,
  canUseFree,
  refreshing,
  onRefresh,
  onStartEdit,
  onChange,
  onCancel,
  onSave,
  onReset,
  saving,
  historyKey,
  history,
  historyLoading,
  onShowHistory,
}: AiModelSettingRowProps) {
  const trimmedProvider = provider.trim()
  const options = useMemo(
    () =>
      editing && trimmedProvider
        ? visibleModels(providers, trimmedProvider, forceServer, providerStatus, canUseServer, canUseFree)
        : [],
    [editing, providers, trimmedProvider, forceServer, providerStatus, canUseServer, canUseFree],
  )
  return (
    <AiSettingRow
      setting={setting}
      editing={editing}
      saveToDbNode={saveToDbNode}
      onStartEdit={onStartEdit}
      onCancel={onCancel}
      onSave={onSave}
      onReset={onReset}
      saving={saving}
      historyKey={historyKey}
      history={history}
      historyLoading={historyLoading}
      onShowHistory={onShowHistory}
      configureLabel="Configure model"
      notConfiguredLabel={notConfiguredLabel}
    >
      <div className="flex items-center gap-2">
        {/* Grows with the row so ~40-char model ids are readable;
            the refresh button beside it keeps its own size. */}
        <ModelCombobox
          value={value}
          onChange={onChange}
          options={options}
          forceServer={forceServer}
          canUseServer={canUseServer}
          canUseFree={canUseFree}
          disableUnsessionable={disableUnsessionable}
          placeholder="Select model..."
          className="min-w-0 flex-1 max-w-3xl"
        />
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              variant="ghost"
              size="icon"
              onClick={onRefresh}
              disabled={refreshing || !trimmedProvider}
              className="h-8 w-8 shrink-0"
              aria-label={refreshAriaLabel}
            >
              <RefreshCw className={`h-4 w-4 ${refreshing ? 'animate-spin' : ''}`} />
            </Button>
          </TooltipTrigger>
          <TooltipContent>Refresh models from sidecar</TooltipContent>
        </Tooltip>
      </div>
      {!trimmedProvider && (
        <p className="text-xs text-signal-amber">Select a provider first to see available models</p>
      )}
    </AiSettingRow>
  )
}

// ---------------------------------------------------------------------------
// Enumerated setting row (#379): a picker, never free text, so an admin cannot
// guess a value the server already knows.
// ---------------------------------------------------------------------------

interface EnumSettingRowProps {
  setting: ServerSetting
  saveToDbNode?: React.ReactNode
  /** Runtime choices for an options_source setting (undefined = fixed options). */
  dynamic?: DynamicOptions
  disabled?: boolean
  hint?: string
  saving: boolean
  resetting: boolean
  historyKey: string
  history: HistoryEntry[]
  historyLoading: boolean
  onShowHistory: () => void
  onSave: (value: string) => void
  onReset: () => void
}

interface EnumPickerProps {
  setting: ServerSetting
  options: string[]
  disabled?: boolean
  saving: boolean
  onSave: (value: string) => void
}

function EnumSettingRow({
  setting,
  saveToDbNode,
  dynamic,
  disabled = false,
  hint,
  saving,
  resetting,
  historyKey,
  history,
  historyLoading,
  onShowHistory,
  onSave,
  onReset,
}: EnumSettingRowProps) {
  const options = dynamic ? dynamic.options : setting.options ?? []
  const failed = dynamic?.status === 'failed'
  return (
    <div className="py-3 space-y-2">
      <SettingRowHeader setting={setting} saveToDbNode={saveToDbNode}>
        {setting.source === 'db' && (
          <Button
            size="sm"
            variant="ghost"
            onClick={onReset}
            disabled={resetting}
            className="h-6 px-2 text-xs text-text-tertiary hover:text-signal-red"
            aria-label={`Reset ${setting.env_var}`}
          >
            {resetting ? <Loader2 className="h-3 w-3 animate-spin" /> : <RotateCcw className="h-3 w-3" />}
          </Button>
        )}
      </SettingRowHeader>
      {failed ? (
        <FallbackSettingInput setting={setting} saving={saving} onSave={onSave} />
      ) : setting.multiple ? (
        <MultiValuePicker
          setting={setting}
          options={options}
          disabledOptions={dynamic?.disabled ?? {}}
          loading={dynamic?.status === 'loading'}
          disabled={disabled}
          saving={saving}
          onSave={onSave}
        />
      ) : (
        <SingleValuePicker
          setting={setting}
          options={options}
          disabledOptions={dynamic?.disabled}
          disabled={disabled}
          saving={saving}
          onSave={onSave}
        />
      )}
      {hint && <p className="text-xs text-text-tertiary">{hint}</p>}
      {setting.source === 'db' && setting.updated_by && (
        <p className="text-xs text-text-quaternary">Modified by {setting.updated_by}</p>
      )}
      {setting.source === 'db' && (
        <HistoryToggle
          settingKey={setting.key}
          sensitive={setting.sensitive}
          historyKey={historyKey}
          history={history}
          historyLoading={historyLoading}
          onShowHistory={onShowHistory}
        />
      )}
    </div>
  )
}

function ownDisabledHint(
  disabledOptions: Record<string, string> | undefined,
  value: string,
): string | undefined {
  return disabledOptions && Object.hasOwn(disabledOptions, value)
    ? disabledOptions[value]
    : undefined
}

function SingleValuePicker({
  setting,
  options,
  disabledOptions,
  disabled = false,
  saving,
  onSave,
}: EnumPickerProps & { disabledOptions?: Record<string, string> }) {
  // A stored value the server no longer offers must stay visible (and
  // selectable) rather than silently vanish from the control.
  const choices = setting.value && !options.includes(setting.value)
    ? [...options, setting.value]
    : options
  return (
    <SearchableMultiSelect
      label={setting.env_var}
      multiple={false}
      values={setting.value ? [setting.value] : []}
      options={choices.map(value => {
        const disabledHint = ownDisabledHint(disabledOptions, value)
        return {
          value,
          disabled: Boolean(disabledHint),
          hint: disabledHint,
        }
      })}
      // Enumerated values the server lets an admin extend (a newly published
      // Datadog region) must be typable here too, not only pickable.
      allowCustom={setting.allow_custom}
      disabled={saving || disabled}
      placeholder="Not set"
      onChange={next => onSave(next[0])}
    />
  )
}

function MultiValuePicker({
  setting,
  options,
  disabledOptions,
  loading,
  disabled = false,
  saving,
  onSave,
}: EnumPickerProps & {
  disabledOptions: Record<string, string>
  loading: boolean
}) {
  // A long list is searched, not scrolled (E2E-F32); comma-separated with no
  // spaces, in the order the admin picked.
  return (
    <SearchableMultiSelect
      label={setting.env_var}
      values={parseSettingList(setting.value)}
      options={options.map(value => {
        const disabledHint = ownDisabledHint(disabledOptions, value)
        return {
          value,
          disabled: Boolean(disabledHint),
          hint: disabledHint,
        }
      })}
      loading={loading}
      allowCustom={setting.allow_custom}
      disabled={saving || disabled}
      placeholder={loading ? 'Loading choices…' : 'Add…'}
      onChange={next => onSave(next.join(','))}
    />
  )
}

/** The fetch for a dynamic list failed: fall back to typing, never a dead end. */
function FallbackSettingInput({ setting, saving, onSave }: Omit<EnumPickerProps, 'options'>) {
  // A refetch (save, reset, SSE) owns the stored value: a draft made against an
  // older value is dropped instead of being written back over the new one.
  const [draft, setDraft] = useState<{ base: string; text: string } | null>(null)
  const text = draft && draft.base === setting.value ? draft.text : setting.value
  const dirty = text !== setting.value
  return (
    <div className="space-y-1.5">
      <div className="flex items-center gap-2">
        <Input
          value={text}
          onChange={e => setDraft({ base: setting.value, text: e.target.value })}
          onKeyDown={e => {
            if (e.key === 'Enter' && dirty) onSave(text)
          }}
          placeholder={setting.multiple ? 'value1,value2' : 'value'}
          aria-label={`Edit ${setting.env_var}`}
          className="h-9 max-w-xs font-mono text-sm"
        />
        <Button size="sm" onClick={() => onSave(text)} disabled={saving || !dirty} className="h-9 text-xs">
          {saving ? <><Loader2 className="mr-1 h-3 w-3 animate-spin" />Saving</> : 'Save'}
        </Button>
      </div>
      <p className="text-xs text-signal-amber">
        Could not load the choices from the server — type{' '}
        {setting.multiple ? 'the values comma-separated' : 'the value'} and save instead.
      </p>
    </div>
  )
}

/** Return the bound only when JS represents it exactly (guards 64-bit SQLite max). */
function safeNumericBound(bound?: number): number | undefined {
  return bound !== undefined && Number.isSafeInteger(bound) ? bound : undefined
}

/** Validate a numeric setting input string against optional inclusive integer bounds. */
function validateNumericSetting(raw: string, min?: number, max?: number): string | null {
  const trimmed = raw.trim()
  if (trimmed === '' || !/^-?\d+$/.test(trimmed)) {
    return 'Enter a whole number'
  }
  const n = BigInt(trimmed)
  const safeMin = safeNumericBound(min)
  const safeMax = safeNumericBound(max)
  if (safeMin !== undefined && safeMax !== undefined && (n < BigInt(safeMin) || n > BigInt(safeMax))) {
    return `Must be between ${safeMin} and ${safeMax}`
  }
  if (safeMin !== undefined && n < BigInt(safeMin)) {
    return `Must be at least ${safeMin}`
  }
  if (safeMax !== undefined && n > BigInt(safeMax)) {
    return `Must be at most ${safeMax}`
  }
  return null
}

// ---------------------------------------------------------------------------
// Setting Row
// ---------------------------------------------------------------------------

interface SettingRowProps {
  setting: ServerSetting
  saveToDbNode?: React.ReactNode
  hint?: string
  /** Depends on another setting (lockout off): no editing, and why. */
  disabled?: boolean
  isEditing: boolean
  editValue: string
  saving: boolean
  resetting: boolean
  revealed: boolean
  revealedValue?: string
  historyKey: string
  history: HistoryEntry[]
  historyLoading: boolean
  onShowHistory: () => void
  onStartEdit: () => void
  onCancelEdit: () => void
  onSetEditValue: (value: string) => void
  onSave: () => void
  onReset: () => void
  onToggleReveal: () => void
  onBooleanToggle: () => void
}

function SettingRow({
  setting,
  saveToDbNode,
  hint,
  disabled = false,
  isEditing,
  editValue,
  saving,
  resetting,
  revealed,
  revealedValue,
  historyKey,
  history,
  historyLoading,
  onShowHistory,
  onStartEdit,
  onCancelEdit,
  onSetEditValue,
  onSave,
  onReset,
  onToggleReveal,
  onBooleanToggle,
}: SettingRowProps) {
  const inputRef = useRef<HTMLInputElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const isMultiline = setting.type === 'string' && !setting.sensitive && setting.multiline === true
  // The trap follows the value on screen, so typing 0 shows it before saving.
  const trap = valueTrap(setting, isEditing ? editValue : setting.value)

  // Focus input when editing starts
  useEffect(() => {
    if (isEditing) {
      ;(isMultiline ? textareaRef.current : inputRef.current)?.focus()
    }
  }, [isEditing, isMultiline])

  // De-emphasis without a layout change: the row keeps its height and value.
  const disabledClass = disabled ? ' cursor-not-allowed opacity-50' : ''

  // Nothing stored must never look stored (E2E-F31): `is_set` is the API's
  // answer, and a server that predates it only omits it, so a value is the
  // next best signal. Masked dots and the eye exist only for a set secret.
  const isSet = setting.is_set ?? Boolean(setting.value)
  const maskSecret = setting.sensitive && isSet
  const displayValue = !setting.sensitive
    ? setting.value
    : isSet
      ? (revealed && revealedValue !== undefined ? revealedValue : '••••••••')
      : ''

  // ---- Editing mode ----
  // A set, unrevealed secret must not be saveable without a replacement value
  // — submitting empty would send the mask and corrupt the credential (#585).
  const isUnrevealedSecret = setting.sensitive && isSet && revealedValue === undefined
  const safeMin = setting.type === 'integer' ? safeNumericBound(setting.min) : undefined
  const safeMax = setting.type === 'integer' ? safeNumericBound(setting.max) : undefined
  const numericError =
    isEditing && setting.type === 'integer'
      ? validateNumericSetting(editValue, setting.min, setting.max)
      : null
  const saveBlocked = (isUnrevealedSecret && !editValue.trim()) || Boolean(numericError)

  if (isEditing) {
    return (
      <div className="py-3 space-y-2">
        <SettingRowHeader setting={setting} saveToDbNode={saveToDbNode} />
        {isMultiline ? (
          <Textarea
            ref={textareaRef}
            rows={3}
            value={editValue}
            disabled={disabled}
            onChange={(e) => onSetEditValue(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Escape') onCancelEdit()
            }}
            className="font-mono text-sm"
            aria-label={`Edit ${setting.env_var}`}
          />
        ) : (
          <Input
            ref={inputRef}
            type={setting.type === 'integer' ? 'number' : setting.sensitive ? 'password' : 'text'}
            min={safeMin}
            max={safeMax}
            step={setting.type === 'integer' ? 1 : undefined}
            autoComplete={setting.sensitive ? 'new-password' : 'off'}
            value={editValue}
            placeholder={isUnrevealedSecret ? 'Enter new value to replace' : undefined}
            disabled={disabled}
            onChange={(e) => onSetEditValue(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !saveBlocked) onSave()
              if (e.key === 'Escape') onCancelEdit()
            }}
            className="h-9 font-mono text-sm"
            aria-label={`Edit ${setting.env_var}`}
            aria-invalid={numericError ? true : undefined}
          />
        )}
        {numericError && <p role="alert" className="text-xs text-signal-red">{numericError}</p>}
        {trap && <ValueTrap text={trap} />}
        {hint && <p className="text-xs text-text-quaternary">{hint}</p>}
        <div className="flex items-center gap-2">
          <Button size="sm" onClick={onSave} disabled={saving || disabled || saveBlocked} className="h-7 text-xs">
            {saving ? (
              <>
                <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                Saving…
              </>
            ) : (
              'Save'
            )}
          </Button>
          <Button size="sm" variant="ghost" onClick={onCancelEdit} disabled={saving} className="h-7 text-xs">
            Cancel
          </Button>
          {setting.source === 'db' && (
            <Button
              size="sm"
              variant="ghost"
              onClick={onReset}
              disabled={resetting}
              className="h-7 text-xs text-text-tertiary hover:text-signal-red"
            >
              <RotateCcw className="mr-1 h-3 w-3" />
              Reset to default
            </Button>
          )}
        </div>
      </div>
    )
  }

  // ---- Display mode ----
  return (
    <div className="group py-3">
      <div className="flex items-start justify-between gap-4">
        {/* Left side: info */}
        <div className="min-w-0 flex-1 space-y-1">
          <SettingRowHeader setting={setting} saveToDbNode={saveToDbNode}>
            {maskSecret && (
              <button
                type="button"
                onClick={onToggleReveal}
                className="rounded p-0.5 text-text-tertiary transition-colors hover:text-text-secondary"
                aria-label={revealed ? 'Hide value' : 'Reveal value'}
              >
                {revealed ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
              </button>
            )}
          </SettingRowHeader>

          {/* Value display */}
          {setting.type === 'boolean' ? (
            <div className="flex items-center gap-2">
              <Switch
                checked={setting.value === 'true'}
                disabled={disabled || saving}
                onCheckedChange={() => onBooleanToggle()}
                aria-label={`Toggle ${setting.env_var}`}
              />
              <span className="font-mono text-xs text-text-secondary">
                {setting.value === 'true' ? 'Enabled' : 'Disabled'}
              </span>
            </div>
          ) : (
            <button
              type="button"
              onClick={onStartEdit}
              disabled={disabled}
              className={`block max-w-full cursor-pointer ${isMultiline ? 'whitespace-pre-line break-words' : 'truncate'} rounded px-1 py-0.5 text-left font-mono text-sm text-text-secondary transition-colors hover:bg-surface-hover hover:text-text-primary${disabledClass}`}
              aria-label={`Edit ${setting.env_var}`}
            >
              {displayValue || <span className="italic text-text-tertiary">(empty)</span>}
            </button>
          )}

          {/* The description lives in the label tooltip (#585): only the trap stays here. */}
          {trap && <ValueTrap text={trap} />}
          {hint && <p className="text-xs text-text-quaternary">{hint}</p>}

          {/* Modified by info */}
          {setting.source === 'db' && setting.updated_by && (
            <p className="text-xs text-text-tertiary">
              Modified by <span className="font-medium text-text-secondary">{setting.updated_by}</span>
              {setting.updated_at && (
                <> at <span className="font-medium text-text-secondary">{formatTimestamp(setting.updated_at)}</span></>
              )}
            </p>
          )}

          {/* History toggle & entries */}
          {setting.source === 'db' && (
            <HistoryToggle
              settingKey={setting.key}
              sensitive={setting.sensitive}
              historyKey={historyKey}
              history={history}
              historyLoading={historyLoading}
              onShowHistory={onShowHistory}
            />
          )}
        </div>

        {/* Right side: actions */}
        <div className="flex shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover:opacity-100">
          {setting.type !== 'boolean' && (
            <Button
              size="sm"
              variant="ghost"
              onClick={onStartEdit}
              disabled={disabled}
              className="h-7 text-xs"
            >
              Edit
            </Button>
          )}
          {setting.source === 'db' && (
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={onReset}
                  disabled={resetting}
                  className="h-7 text-xs text-text-tertiary hover:text-signal-red"
                  aria-label={`Reset ${setting.env_var}`}
                >
                  {resetting ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" />
                  ) : (
                    <RotateCcw className="h-3.5 w-3.5" />
                  )}
                </Button>
              </TooltipTrigger>
              <TooltipContent>
                {setting.has_env_var
                  ? `Restore from OS env ${setting.env_var}`
                  : 'Reset to default'}
              </TooltipContent>
            </Tooltip>
          )}
        </div>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// History Toggle
// ---------------------------------------------------------------------------

interface HistoryToggleProps {
  settingKey: string
  sensitive: boolean
  historyKey: string
  history: HistoryEntry[]
  historyLoading: boolean
  onShowHistory: () => void
}

function HistoryToggle({
  settingKey,
  sensitive,
  historyKey,
  history,
  historyLoading,
  onShowHistory,
}: HistoryToggleProps) {
  const isOpen = historyKey === settingKey
  return (
    <>
      <div className="flex items-center gap-2 mt-1">
        <button
          type="button"
          onClick={onShowHistory}
          className="inline-flex items-center gap-1 text-xs text-text-link hover:text-signal-blue font-medium"
        >
          <Clock className="h-3 w-3" />
          {isOpen ? 'Hide history' : 'Show history'}
        </button>
      </div>

      {isOpen && (
        <div className="mt-2 space-y-1 border-l-2 border-border-default pl-3">
          {historyLoading ? (
            <p className="text-xs text-text-tertiary">Loading...</p>
          ) : history.length === 0 ? (
            <p className="text-xs text-text-tertiary italic">No history</p>
          ) : (
            history.map((entry) => (
              <div key={entry.id} className="text-xs text-text-secondary">
                <span className="text-text-tertiary">
                  {formatTimestamp(entry.changed_at)}
                </span>
                {' · '}
                <span className={entry.action === 'reset' ? 'text-signal-amber' : 'text-signal-blue'}>
                  {entry.action}
                </span>
                {entry.changed_by && <> by <span className="font-medium">{entry.changed_by}</span></>}
                {entry.action === 'set' && entry.previous_value !== null && (
                  <span className="text-text-quaternary">
                    {' · '}
                    <span className="line-through">{sensitive ? '••••' : (entry.previous_value || '(empty)')}</span>
                    {' → '}
                    {sensitive ? '••••' : (entry.value || '(empty)')}
                  </span>
                )}
              </div>
            ))
          )}
        </div>
      )}
    </>
  )
}

// ---------------------------------------------------------------------------
// Restart Badge
// ---------------------------------------------------------------------------

// Live transcript directory usage shown under the Sidecar retention rows.
// It reports what is on disk (stat-only, from GET /api/admin/server-status) and
// never echoes the budgets — a card that looked like a setting would invite a
// save that needs a restart. Unreadable reads as "not visible", never 0 B.
function SidecarTranscriptsUsage({
  disk,
  loading,
  onRefresh,
}: {
  disk: ServerStatusDisk | null
  loading: boolean
  onRefresh: () => void
}) {
  const bytes = disk?.transcripts_bytes
  const files = disk?.transcripts_files
  const readable = disk != null && bytes != null && files != null
  let summary = 'not visible in this container'
  if (readable) {
    const oldest = files > 0
      ? (disk.transcripts_oldest_age_seconds != null
          ? formatUptime(disk.transcripts_oldest_age_seconds)
          : 'unknown')
      : 'none'
    summary = `${formatBytes(bytes)} · ${files} ${files === 1 ? 'file' : 'files'} · oldest: ${oldest}`
  }
  return (
    <div data-testid="sidecar-transcripts-usage" className="mt-3 rounded-md border border-border-default bg-surface-elevated px-3 py-2.5">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs text-text-secondary">Recorded transcripts on disk</span>
        <Button
          size="sm"
          variant="ghost"
          onClick={onRefresh}
          disabled={loading}
          className="h-6 px-2 text-xs text-text-tertiary hover:text-text-secondary"
        >
          <RefreshCw className={`mr-1 h-3 w-3 ${loading ? 'animate-spin' : ''}`} />
          Refresh
        </Button>
      </div>
      <p className={`mt-1 text-xs ${readable ? 'text-text-primary' : 'text-text-tertiary'}`}>
        {summary}
      </p>
    </div>
  )
}

function RestartBadge() {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span aria-label="Restart required" className="inline-flex cursor-help items-center gap-0.5 rounded-full bg-signal-orange/10 px-1.5 py-0.5 text-xs text-signal-orange">
          <AlertTriangle className="h-3 w-3" />
          ⚠️
        </span>
      </TooltipTrigger>
      <TooltipContent>Requires restart to take effect</TooltipContent>
    </Tooltip>
  )
}

// ---------------------------------------------------------------------------
// Jira auth method control (explicit selection, persisted as jira_auth_mode)
// ---------------------------------------------------------------------------

interface JiraAuthMethodControlProps {
  selected: JiraMethod | null
  saving: boolean
  pendingSwitch: JiraMethod | 'none' | null
  error: string | null
  /** The jira_auth_mode row's own header: it has no row of its own (E2E-F33). */
  header?: React.ReactNode
  history?: React.ReactNode
  /** null = no method: Jira is disabled. */
  onChange: (method: JiraMethod | null) => void
  onCancelSwitch: () => void
  onConfirmSwitch: () => void
}

// Read-only display of the oauth method's derived API base (#352): per
// Atlassian's docs the scoped api.atlassian.com gateway built from the
// cloud ID is the only valid base for OAuth 2.0 credentials — there is
// deliberately no settable URL for this method.
const ATLASSIAN_API_GATEWAY = 'https://api.atlassian.com/ex/jira'

function JiraOauthUrlRow({ cloudId }: { cloudId: string }) {
  const derived = cloudId ? `${ATLASSIAN_API_GATEWAY}/${cloudId}` : ''
  return (
    <div className="mb-3 space-y-1 rounded-md border border-border-default bg-surface-elevated px-3 py-2.5">
      <div className="flex items-center gap-2">
        <span className="font-mono text-xs font-semibold text-text-primary">JIRA_OAUTH_URL</span>
        <span className="rounded bg-surface-hover px-1.5 py-0.5 text-[10px] font-medium text-text-tertiary">derived</span>
      </div>
      {derived ? (
        <p className="break-all font-mono text-xs text-text-secondary">{derived}</p>
      ) : (
        <p className="text-xs text-signal-amber">
          Cannot be derived — ATLASSIAN_OAUTH_CLOUD_ID is not set. Set the cloud ID
          (or JIRA_SITE_URL, used to auto-discover it) to establish the API base.
        </p>
      )}
      <p className="text-xs text-text-quaternary">
        Built from ATLASSIAN_OAUTH_CLOUD_ID — the scoped Atlassian gateway is the
        only valid base for gateway credentials (OAuth 2.0 credentials and ATST
        tokens), so it is not settable.
      </p>
    </div>
  )
}

// A select needs a real value for "nothing" — the backend stores '' when Jira
// has no method, and the five real values are the ones it validates.
const NO_JIRA_METHOD = 'none'

// ---------------------------------------------------------------------------
// Auth method selector card (shared by Jira and Greenwave): the searchable
// picker, its save error and the one-line mode explanation — the first thing
// an admin sees in the category.
// ---------------------------------------------------------------------------

interface AuthMethodSelectCardProps<M extends string> {
  settingKey?: string
  highlighted?: boolean
  /** Picker label — also its accessible name ("Select <label>"). */
  label: string
  methods: { id: M; label: string }[]
  /** Extra choice beyond the methods (Jira's None sentinel). */
  noneChoice?: { value: string; label: string }
  selected: M | null
  saving: boolean
  error: string | null
  header?: React.ReactNode
  history?: React.ReactNode
  footer: string
  placeholder?: string
  /** Raw picker choice: a method id or the noneChoice sentinel. */
  onSelect: (value: string) => void
}

function AuthMethodSelectCard<M extends string>({
  settingKey,
  highlighted,
  label,
  methods,
  noneChoice,
  selected,
  saving,
  error,
  header,
  history,
  footer,
  placeholder,
  onSelect,
}: AuthMethodSelectCardProps<M>) {
  // Same searchable picker as every other enumerated setting (E2E-F32).
  const choices = [
    ...methods.map(m => ({ value: m.id, label: m.label })),
    ...(noneChoice ? [noneChoice] : []),
  ]
  return (
    <div
      data-setting-key={settingKey}
      className={`mb-3 space-y-2 rounded-md border border-border-default ${highlighted ? HIGHLIGHT_BG_CLASS : 'bg-surface-elevated'} px-3 py-2.5`}
    >
      {header ?? <span className="text-xs font-semibold text-text-secondary">Auth method</span>}
      <SearchableMultiSelect
        label={label}
        className="max-w-md"
        multiple={false}
        // With a None sentinel, unset displays as that choice (Jira); without
        // one, unset is an empty picker plus the placeholder (Greenwave).
        values={selected ? [selected] : noneChoice ? [noneChoice.value] : []}
        options={choices}
        disabled={saving}
        placeholder={placeholder}
        onChange={(next) => onSelect(next[0])}
      />
      {error && (
        <p role="alert" className="flex items-center gap-1.5 text-xs text-signal-red">
          <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
          {error}
        </p>
      )}
      <p className="text-xs text-text-quaternary">{footer}</p>
      {history}
    </div>
  )
}

function JiraAuthMethodControl({
  selected,
  saving,
  pendingSwitch,
  error,
  header,
  history,
  onChange,
  onCancelSwitch,
  onConfirmSwitch,
}: JiraAuthMethodControlProps) {
  return (
    <>
      <AuthMethodSelectCard
        label="Jira auth method"
        methods={JIRA_METHODS}
        noneChoice={{ value: NO_JIRA_METHOD, label: 'None — Jira disabled' }}
        selected={selected}
        saving={saving}
        error={error}
        header={header}
        history={history}
        footer="Exactly one method is active. Choose None to disable Jira."
        onSelect={(value) => onChange(value === NO_JIRA_METHOD ? null : (value as JiraMethod))}
      />
      <AlertDialog open={pendingSwitch !== null} onOpenChange={(open) => { if (!open) onCancelSwitch() }}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{pendingSwitch === 'none' ? 'Disable Jira?' : 'Switch Jira auth method?'}</AlertDialogTitle>
            <AlertDialogDescription>
              {pendingSwitch === 'none'
                ? <>Unchecking {selected ? jiraMethodLabel(selected) : 'this method'} disables Jira until another method is selected.</>
                : <>Switch from {selected ? jiraMethodLabel(selected) : 'none'} to{' '}{pendingSwitch ? jiraMethodLabel(pendingSwitch) : ''}?</>
              }
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel onClick={onCancelSwitch}>Cancel</AlertDialogCancel>
            <AlertDialogAction onClick={onConfirmSwitch}>{pendingSwitch === 'none' ? 'Disable' : 'Switch'}</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  )
}
