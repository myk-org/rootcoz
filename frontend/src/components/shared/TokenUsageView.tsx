import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useLatestRef } from '@/lib/useLatestRef'
import { useSSE } from '@/lib/useSSE'
import {
  dateRangePatch,
  patchSearchParams,
  readDateParam,
  readEnumParam,
  readStringParam,
  useUrlTextParam,
} from '@/lib/urlState'
import { api } from '@/lib/api'
import { formatCompactNumber } from '@/lib/format'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { Card, CardContent } from '@/components/ui/card'
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  Table,
  TableBody,
  TableCell,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { SortableHeader } from '@/components/shared/SortableHeader'
import { DateRangePresetFilter } from '@/components/shared/DateRangePresetFilter'
import { CostCell } from '@/components/shared/TokenUsageCostCell'
import {
  aggregateJobCallTypes,
  compareBreakdownRows,
  formatBreakdownCopyText,
  formatJobUsageLabel,
  reconcileExpandedJobRow,
  type BreakdownRow,
  type JobUsageRecord,
} from '@/pages/tokenUsageBreakdown'
import {
  formatCostCell,
  isPartial,
  lowerBoundSentence,
  LOWER_BOUND_FALLBACK_NOTE,
} from '@/lib/usageCost'
import { useTableSort } from '@/lib/useTableSort'
import {
  Activity,
  ArrowLeft,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Database,
  DollarSign,
  Info,
  Layers,
  Loader2,
  Users,
} from 'lucide-react'
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip'

export interface TokenUsageViewProps {
  mode: 'admin' | 'user'
}

type CredentialScope = 'server' | 'user' | 'all'

type GroupByValue =
  | 'model'
  | 'provider'
  | 'call_type'
  | 'credential_source'
  | 'user'
  | 'day'
  | 'week'
  | 'month'
  | 'job'

interface RawBreakdownRow {
  group_key: string
  call_count: number
  priced_calls: number
  cost_partial: boolean | number
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
  cache_hit_pct?: number
  share_pct?: number
  cost_usd: number | null
  avg_duration_ms: number
  job_name?: string
  build_number?: number
  build_id?: string
}

interface TokenUsageBreakdownResponse {
  total_input_tokens: number
  total_output_tokens: number
  total_cache_read_tokens: number
  total_cache_write_tokens: number
  total_cache_hit_pct?: number
  total_cost_usd: number | null
  total_calls: number
  priced_calls: number
  cost_partial: boolean | number
  total_duration_ms: number
  breakdown: RawBreakdownRow[]
}

interface UsageTotals {
  total_input_tokens: number
  total_output_tokens: number
  total_cache_read_tokens: number
  total_cache_write_tokens: number
  total_cache_hit_pct: number
  total_cost_usd: number | null
  total_calls: number
  priced_calls: number
  cost_partial: boolean | number
  total_duration_ms: number
}

const BASE_GROUP_BY_OPTIONS: ReadonlyArray<{ value: GroupByValue; label: string }> = [
  { value: 'model', label: 'Model' },
  { value: 'provider', label: 'Provider' },
  { value: 'call_type', label: 'Call Type' },
  { value: 'day', label: 'Day' },
  { value: 'week', label: 'Week' },
  { value: 'month', label: 'Month' },
  { value: 'job', label: 'Job' },
]

const BASE_GROUP_BY_VALUES: readonly GroupByValue[] = BASE_GROUP_BY_OPTIONS.map((o) => o.value)

const CREDENTIAL_SCOPE_OPTIONS: ReadonlyArray<{ value: CredentialScope; label: string }> = [
  { value: 'server', label: 'Server' },
  { value: 'user', label: 'Users' },
  { value: 'all', label: 'Combined' },
]

const CREDENTIAL_SCOPES: readonly CredentialScope[] = CREDENTIAL_SCOPE_OPTIONS.map((o) => o.value)

const CALL_TYPE_LABELS: Record<string, string> = {
  primary: 'Analysis',
  reanalysis: 'Re-analysis',
  peer: 'Peer Debate',
  revision: 'Peer Revision',
  github_preview: 'GitHub Issue',
  gitlab_preview: 'GitLab Issue',
  jira_preview: 'Jira Bug',
  comment_intent: 'Comment Review',
  feedback: 'Feedback',
}

const CREDENTIAL_SOURCE_LABELS: Record<string, string> = {
  server: 'Server',
  user: 'User',
  unknown: 'Unknown',
}

const UNATTRIBUTED_USER = '(unattributed)'

const DESC_SORT_KEYS = [
  'cost_usd',
  'calls',
  'input_tokens',
  'output_tokens',
  'cache_read_tokens',
  'cache_hit_pct',
  'share_pct',
  'avg_duration_ms',
]

const VALID_SORT_KEYS = new Set(['group', ...DESC_SORT_KEYS])

function formatCallType(raw: string): string {
  return CALL_TYPE_LABELS[raw] ?? raw
}

function formatCredentialSource(raw: string): string {
  return CREDENTIAL_SOURCE_LABELS[raw] ?? raw
}

function formatDurationMs(ms: number): string {
  if (ms <= 0) return '—'
  if (ms < 1000) return `${Math.round(ms)}ms`
  return `${(ms / 1000).toFixed(1)}s`
}

function mapBreakdownRows(rows: RawBreakdownRow[]): BreakdownRow[] {
  return rows.map((row) => ({
    group: row.group_key,
    calls: row.call_count,
    input_tokens: row.input_tokens,
    output_tokens: row.output_tokens,
    cache_read_tokens: row.cache_read_tokens,
    cache_write_tokens: row.cache_write_tokens,
    cache_hit_pct: row.cache_hit_pct ?? 0,
    share_pct: row.share_pct ?? 0,
    cost_usd: row.cost_usd,
    priced_calls: row.priced_calls,
    cost_partial: isPartial(row.cost_partial),
    avg_duration_ms: row.avg_duration_ms,
    job_name: row.job_name,
    build_number: row.build_number,
    build_id: row.build_id,
  }))
}

function AdminUsageSSE({ onUsageChanged }: { onUsageChanged: () => void }) {
  const onChangedRef = useLatestRef(onUsageChanged)
  const events = useMemo(
    () => ({
      'usage-changed': () => onChangedRef.current(),
    }),
    [onChangedRef],
  )
  useSSE('token-usage', events)
  return null
}

function CollapsibleBreakdownPanel({
  title,
  rows,
  labelFn,
  defaultOpen = true,
}: {
  title: string
  rows: BreakdownRow[]
  labelFn: (row: BreakdownRow) => string
  defaultOpen?: boolean
}) {
  const [open, setOpen] = useState(defaultOpen)
  const [copied, setCopied] = useState(false)
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  useEffect(() => {
    return () => {
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current)
    }
  }, [])

  async function handleCopy() {
    if (!navigator.clipboard?.writeText) return
    const text = formatBreakdownCopyText(title, rows, labelFn)
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      if (copyTimerRef.current) clearTimeout(copyTimerRef.current)
      copyTimerRef.current = setTimeout(() => setCopied(false), 1500)
    } catch {
      // Clipboard API may be unavailable or denied
    }
  }

  return (
    <Card>
      <CardContent className="p-4">
        <Collapsible open={open} onOpenChange={setOpen}>
          <div className="flex items-center justify-between gap-2">
            <CollapsibleTrigger asChild>
              <Button
                variant="ghost"
                size="sm"
                className="h-8 gap-1.5 px-2 text-sm font-display font-medium text-text-primary"
              >
                {open ? (
                  <ChevronDown className="h-3.5 w-3.5 text-text-tertiary" aria-hidden="true" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5 text-text-tertiary" aria-hidden="true" />
                )}
                {title}
                <span className="text-xs font-mono text-text-tertiary">({rows.length})</span>
              </Button>
            </CollapsibleTrigger>
            <Button
              variant="outline"
              size="sm"
              className="h-8 gap-1.5 px-2.5 text-xs"
              onClick={handleCopy}
              aria-label={`Copy ${title}`}
            >
              {copied ? (
                <>
                  <Check className="h-3.5 w-3.5 text-signal-green" aria-hidden="true" />
                  Copied
                </>
              ) : (
                <>
                  <Copy className="h-3.5 w-3.5 text-text-tertiary" aria-hidden="true" />
                  Copy
                </>
              )}
            </Button>
          </div>
          <CollapsibleContent className="mt-3 space-y-2">
            {rows.map((row) => (
              <div
                key={row.group}
                className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border-muted bg-surface-elevated/40 px-3 py-2 text-xs"
              >
                <span className="font-medium text-text-primary">{labelFn(row)}</span>
                <div className="flex items-center gap-3 font-mono">
                  <span className="text-text-tertiary">{row.calls.toLocaleString()} calls</span>
                  <span className="text-text-secondary">{row.cache_hit_pct.toFixed(1)}% cache</span>
                  <span className="text-text-secondary">{row.share_pct.toFixed(1)}%</span>
                  <CostCell
                    cost={row.cost_usd}
                    partial={row.cost_partial}
                    pricedCalls={row.priced_calls}
                    totalCalls={row.calls}
                    className="text-signal-green"
                  />
                </div>
              </div>
            ))}
          </CollapsibleContent>
        </Collapsible>
      </CardContent>
    </Card>
  )
}

export function TokenUsageView({ mode }: TokenUsageViewProps) {
  const isAdmin = mode === 'admin'
  const baseUrl = isAdmin ? '/api/admin/token-usage' : '/api/user/token-usage'

  const [searchParams, setSearchParams] = useSearchParams()

  // Admin-only scope and user drill-down are strictly ignored on /usage (mode === 'user').
  const credentialSource: CredentialScope = isAdmin
    ? readEnumParam(searchParams, 'scope', CREDENTIAL_SCOPES, 'server')
    : 'server'
  const rawUser = isAdmin && credentialSource === 'user'
    ? readStringParam(searchParams, 'user')
    : ''
  const selectedUser: string | null = rawUser && rawUser !== UNATTRIBUTED_USER ? rawUser : null

  const groupByOptions = useMemo(() => {
    if (!isAdmin) return BASE_GROUP_BY_OPTIONS
    const extras: Array<{ value: GroupByValue; label: string }> = [
      { value: 'credential_source', label: 'Credential Source' },
    ]
    if (!selectedUser) {
      extras.unshift({ value: 'user', label: 'User' })
    }
    return [...BASE_GROUP_BY_OPTIONS, ...extras]
  }, [isAdmin, selectedUser])

  const allowedGroupByValues = useMemo(
    () => (isAdmin ? groupByOptions.map((o) => o.value) : BASE_GROUP_BY_VALUES),
    [isAdmin, groupByOptions],
  )
  const groupBy = readEnumParam(searchParams, 'group_by', allowedGroupByValues, 'model')
  const dateFrom = readDateParam(searchParams, 'date_from')
  const dateTo = readDateParam(searchParams, 'date_to')
  const {
    inputValue: searchInput,
    value: debouncedSearch,
    setInputValue: setSearchInput,
    commitNow: commitSearchNow,
  } = useUrlTextParam(searchParams, setSearchParams, 'search')

  const [totals, setTotals] = useState<UsageTotals | null>(null)
  const [breakdown, setBreakdown] = useState<BreakdownRow[]>([])
  const [breakdownLoading, setBreakdownLoading] = useState(true)
  const [breakdownError, setBreakdownError] = useState<string | null>(null)

  const [topJobs, setTopJobs] = useState<BreakdownRow[]>([])
  const [callTypeRows, setCallTypeRows] = useState<BreakdownRow[]>([])
  const [credentialSourceRows, setCredentialSourceRows] = useState<BreakdownRow[]>([])
  const [byUserRows, setByUserRows] = useState<BreakdownRow[]>([])
  const [panelsLoading, setPanelsLoading] = useState(true)

  const [expandedJobs, setExpandedJobs] = useState<Set<string>>(new Set())
  const [jobDetails, setJobDetails] = useState<Record<string, BreakdownRow[]>>({})
  const [jobDetailsLoading, setJobDetailsLoading] = useState<Set<string>>(new Set())

  const { sortKey: rawSortKey, sortDir, handleSort } = useTableSort(
    isAdmin ? 'token-usage' : 'user-token-usage',
    'cost_usd',
    'desc',
    DESC_SORT_KEYS,
  )
  const sortKey = VALID_SORT_KEYS.has(rawSortKey) ? rawSortKey : 'cost_usd'

  // Clear stale expansion & cached per-job details whenever grouping, filters, scope,
  // or the breakdown summary itself reloads so re-expanding never replays stale data.
  const scopeGenRef = useRef(0)
  const resetJobDetails = useCallback(() => {
    scopeGenRef.current += 1
    setExpandedJobs(new Set())
    setJobDetails({})
    setJobDetailsLoading(new Set())
  }, [])

  useEffect(() => {
    resetJobDetails()
  }, [groupBy, resetJobDetails])

  // Clear stale totals, breakdown, job details & expansion when any active filter or scope changes
  // (including URL-driven Back/Forward navigation), so old KPI cards never render under new controls.
  useEffect(() => {
    setTotals(null)
    setBreakdown([])
    resetJobDetails()
  }, [credentialSource, selectedUser, dateFrom, dateTo, debouncedSearch, resetJobDetails])

  const buildQueryParams = useCallback(
    (targetGroupBy: GroupByValue, limit?: number): string => {
      const params = new URLSearchParams()
      params.set('group_by', targetGroupBy)
      if (dateFrom) params.set('start_date', dateFrom)
      if (dateTo) params.set('end_date', dateTo)
      if (debouncedSearch.trim()) params.set('search', debouncedSearch.trim())
      if (isAdmin) {
        if (credentialSource !== 'all') {
          params.set('credential_source', credentialSource)
        }
        if (selectedUser) {
          params.set('username', selectedUser)
        }
      }
      if (limit !== undefined) {
        params.set('limit', String(limit))
      }
      return params.toString()
    },
    [dateFrom, dateTo, debouncedSearch, isAdmin, credentialSource, selectedUser],
  )

  const latestBreakdownReqRef = useRef(0)
  const latestPanelsReqRef = useRef(0)
  const groupByRef = useLatestRef(groupBy)

  const fetchBreakdown = useCallback(() => {
    const reqId = ++latestBreakdownReqRef.current
    resetJobDetails()
    setBreakdownLoading(true)

    api
      .get<TokenUsageBreakdownResponse>(`${baseUrl}?${buildQueryParams(groupBy)}`)
      .then((data) => {
        if (reqId !== latestBreakdownReqRef.current) return
        const mapped = mapBreakdownRows(data.breakdown)
        setTotals({
          total_input_tokens: data.total_input_tokens,
          total_output_tokens: data.total_output_tokens,
          total_cache_read_tokens: data.total_cache_read_tokens,
          total_cache_write_tokens: data.total_cache_write_tokens,
          total_cache_hit_pct: data.total_cache_hit_pct ?? 0,
          total_cost_usd: data.total_cost_usd,
          total_calls: data.total_calls,
          priced_calls: data.priced_calls,
          cost_partial: data.cost_partial,
          total_duration_ms: data.total_duration_ms,
        })
        setBreakdown(mapped)
        if (groupBy === 'call_type') setCallTypeRows(mapped)
        if (isAdmin && groupBy === 'credential_source') setCredentialSourceRows(mapped)
        if (isAdmin && credentialSource === 'user' && !selectedUser && groupBy === 'user') {
          setByUserRows(mapped)
        }
        setBreakdownError(null)
      })
      .catch((err) => {
        if (reqId !== latestBreakdownReqRef.current) return
        setTotals(null)
        setBreakdown([])
        if (groupBy === 'call_type') setCallTypeRows([])
        if (isAdmin && groupBy === 'credential_source') setCredentialSourceRows([])
        if (isAdmin && credentialSource === 'user' && !selectedUser && groupBy === 'user') {
          setByUserRows([])
        }
        setBreakdownError(err instanceof Error ? err.message : 'Failed to load token usage')
      })
      .finally(() => {
        if (reqId === latestBreakdownReqRef.current) {
          setBreakdownLoading(false)
        }
      })
  }, [baseUrl, buildQueryParams, groupBy, isAdmin, credentialSource, selectedUser, resetJobDetails])

  const fetchPanels = useCallback(() => {
    const reqId = ++latestPanelsReqRef.current
    setPanelsLoading(true)

    const currentGroupBy = groupByRef.current
    const tasks: Array<Promise<void>> = []

    // Clear stale panel arrays before fetching so a failed panel fetch never
    // leaves the previous filter or scope's numbers on screen.
    setTopJobs([])
    if (currentGroupBy !== 'call_type') setCallTypeRows([])
    if (isAdmin && currentGroupBy !== 'credential_source') setCredentialSourceRows([])
    if (!(isAdmin && credentialSource === 'user' && !selectedUser)) {
      setByUserRows([])
    } else if (currentGroupBy !== 'user') {
      setByUserRows([])
    }

    // Top 5 jobs bounded via limit=5
    tasks.push(
      api
        .get<TokenUsageBreakdownResponse>(`${baseUrl}?${buildQueryParams('job', 5)}`)
        .then((data) => {
          if (reqId !== latestPanelsReqRef.current) return
          setTopJobs(mapBreakdownRows(data.breakdown))
        })
        .catch(() => {
          if (reqId !== latestPanelsReqRef.current) return
          setTopJobs([])
        }),
    )

    // By Call Type (reuses main response when groupBy is already call_type)
    if (currentGroupBy !== 'call_type') {
      tasks.push(
        api
          .get<TokenUsageBreakdownResponse>(`${baseUrl}?${buildQueryParams('call_type')}`)
          .then((data) => {
            if (reqId !== latestPanelsReqRef.current) return
            setCallTypeRows(mapBreakdownRows(data.breakdown))
          })
          .catch(() => {
            if (reqId !== latestPanelsReqRef.current) return
            setCallTypeRows([])
          }),
      )
    }

    // By Credential Source (admin only)
    if (isAdmin && currentGroupBy !== 'credential_source') {
      tasks.push(
        api
          .get<TokenUsageBreakdownResponse>(
            `${baseUrl}?${buildQueryParams('credential_source')}`,
          )
          .then((data) => {
            if (reqId !== latestPanelsReqRef.current) return
            setCredentialSourceRows(mapBreakdownRows(data.breakdown))
          })
          .catch(() => {
            if (reqId !== latestPanelsReqRef.current) return
            setCredentialSourceRows([])
          }),
      )
    }

    // Clickable Users breakdown (admin Users view without selected user)
    if (isAdmin && credentialSource === 'user' && !selectedUser && currentGroupBy !== 'user') {
      tasks.push(
        api
          .get<TokenUsageBreakdownResponse>(`${baseUrl}?${buildQueryParams('user')}`)
          .then((data) => {
            if (reqId !== latestPanelsReqRef.current) return
            setByUserRows(mapBreakdownRows(data.breakdown))
          })
          .catch(() => {
            if (reqId !== latestPanelsReqRef.current) return
            setByUserRows([])
          }),
      )
    }

    Promise.allSettled(tasks).finally(() => {
      if (reqId === latestPanelsReqRef.current) {
        setPanelsLoading(false)
      }
    })
  }, [baseUrl, buildQueryParams, isAdmin, credentialSource, selectedUser, groupByRef])

  useEffect(() => {
    fetchBreakdown()
  }, [fetchBreakdown])

  useEffect(() => {
    fetchPanels()
  }, [fetchPanels])

  const handleSSEChanged = useCallback(() => {
    resetJobDetails()
    fetchBreakdown()
    fetchPanels()
  }, [resetJobDetails, fetchBreakdown, fetchPanels])

  function handleScopeChange(next: CredentialScope) {
    patchSearchParams(setSearchParams, {
      scope: next === 'server' ? null : next,
      ...(next !== 'user' ? { user: null } : {}),
    })
  }

  function handleGroupByChange(next: GroupByValue) {
    patchSearchParams(setSearchParams, {
      group_by: next === 'model' ? null : next,
    })
  }

  function handleDateRangeChange(from: string, to: string) {
    patchSearchParams(setSearchParams, dateRangePatch(from, to))
  }

  function handleSelectUser(username: string) {
    if (username === UNATTRIBUTED_USER) return
    patchSearchParams(setSearchParams, {
      user: username,
      ...(groupBy === 'user' ? { group_by: null } : {}),
    })
  }

  function handleClearUserDrilldown() {
    patchSearchParams(setSearchParams, { user: null })
  }

  async function toggleJobExpand(jobId: string) {
    if (expandedJobs.has(jobId)) {
      setExpandedJobs((prev) => {
        const next = new Set(prev)
        next.delete(jobId)
        return next
      })
      return
    }

    const gen = scopeGenRef.current
    setExpandedJobs((prev) => new Set(prev).add(jobId))
    if (jobDetails[jobId]) return

    setJobDetailsLoading((prev) => new Set(prev).add(jobId))
    try {
      const scopeParams = new URLSearchParams()
      if (dateFrom) scopeParams.set('start_date', dateFrom)
      if (dateTo) scopeParams.set('end_date', dateTo)
      if (debouncedSearch.trim()) scopeParams.set('search', debouncedSearch.trim())
      if (isAdmin) {
        if (credentialSource !== 'all') {
          scopeParams.set('credential_source', credentialSource)
        }
        if (selectedUser) {
          scopeParams.set('username', selectedUser)
        }
      }
      const qs = scopeParams.toString()
      const url = `${baseUrl}/${encodeURIComponent(jobId)}${qs ? `?${qs}` : ''}`
      const payload = await api.get<{ job_id: string; records: JobUsageRecord[] }>(url)
      if (gen !== scopeGenRef.current) return
      const records = payload.records ?? []
      setJobDetails((prev) => ({ ...prev, [jobId]: aggregateJobCallTypes(records) }))
    } catch {
      if (gen !== scopeGenRef.current) return
      setExpandedJobs((prev) => {
        const next = new Set(prev)
        next.delete(jobId)
        return next
      })
    } finally {
      if (gen === scopeGenRef.current) {
        setJobDetailsLoading((prev) => {
          const copy = new Set(prev)
          copy.delete(jobId)
          return copy
        })
      }
    }
  }

  const sorted = useMemo(() => {
    const copy = [...breakdown]
    const dir = sortDir === 'asc' ? 1 : -1
    copy.sort((a, b) => {
      if (sortKey === 'group') {
        const labelA = groupBy === 'job' ? formatJobUsageLabel(a) : a.group
        const labelB = groupBy === 'job' ? formatJobUsageLabel(b) : b.group
        return labelA.localeCompare(labelB) * dir
      }
      if (sortKey === 'calls') return (a.calls - b.calls) * dir
      return compareBreakdownRows(a, b, sortKey, dir)
    })
    return copy
  }, [breakdown, sortKey, sortDir, groupBy])

  const totalTokens = totals
    ? totals.total_input_tokens +
      totals.total_output_tokens +
      totals.total_cache_read_tokens +
      totals.total_cache_write_tokens
    : 0
  const avgDurationMs =
    totals && totals.total_calls > 0 ? totals.total_duration_ms / totals.total_calls : 0

  const hasActiveFilters = Boolean(
    dateFrom ||
      dateTo ||
      debouncedSearch.trim() ||
      (isAdmin && (credentialSource !== 'all' || selectedUser)),
  )

  const costLowerBound = totals
    ? lowerBoundSentence(totals.total_calls, totals.priced_calls)
    : null
  const costIsPartial = totals ? isPartial(totals.cost_partial) : false

  function formatGroupCellLabel(row: BreakdownRow): string {
    if (groupBy === 'job') return formatJobUsageLabel(row)
    if (groupBy === 'call_type') return formatCallType(row.group)
    if (groupBy === 'credential_source') return formatCredentialSource(row.group)
    return row.group
  }

  return (
    <TooltipProvider delayDuration={200}>
      {isAdmin && <AdminUsageSSE onUsageChanged={handleSSEChanged} />}
      <div className="space-y-6">
        {/* Header */}
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h1 className="font-display text-xl font-bold text-text-primary">
              {isAdmin ? 'Usage' : 'My Usage'}
            </h1>
            <p className="mt-0.5 text-sm text-text-tertiary inline-flex items-center gap-1">
              {isAdmin
                ? 'AI provider token consumption and costs'
                : 'Your personal AI provider usage (non-server credentials only)'}
              <Tooltip>
                <TooltipTrigger asChild>
                  <Info
                    className="h-3.5 w-3.5 text-text-tertiary cursor-help shrink-0"
                    aria-label="Cost calculation info"
                  />
                </TooltipTrigger>
                <TooltipContent className="max-w-xs">
                  Costs are summed from catalog prices reported by the AI sidecar. Calls without
                  a recorded price are counted as $0 and flagged as a lower bound.
                </TooltipContent>
              </Tooltip>
            </p>
          </div>
        </div>

        {/* Unified Filter Bar */}
        <div className="flex flex-wrap items-center gap-3">
          <DateRangePresetFilter
            from={dateFrom}
            to={dateTo}
            onChange={handleDateRangeChange}
          />

          {isAdmin && (
            <div className="flex items-center gap-2">
              <span className="text-xs text-text-tertiary">Scope:</span>
              <Select
                value={credentialSource}
                onValueChange={(v) => handleScopeChange(v as CredentialScope)}
              >
                <SelectTrigger className="w-32 text-xs" aria-label="Credential source scope">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {CREDENTIAL_SCOPE_OPTIONS.map(({ value, label }) => (
                    <SelectItem key={value} value={value}>
                      {label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          )}

          <div className="flex items-center gap-2">
            <span className="text-xs text-text-tertiary">Group by:</span>
            <Select value={groupBy} onValueChange={(v) => handleGroupByChange(v as GroupByValue)}>
              <SelectTrigger className="w-40 text-xs" aria-label="Group by">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {groupByOptions.map(({ value, label }) => (
                  <SelectItem key={value} value={value}>
                    {label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <Input
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            placeholder="Search provider, model, or job..."
            className="w-full sm:w-64 text-xs"
            aria-label="Search provider, model, or job"
          />
        </div>

        {/* Admin per-user drill-down breadcrumb */}
        {isAdmin && selectedUser && (
          <div className="flex items-center gap-2 rounded-md border border-border-default bg-surface-card px-3 py-2 text-xs">
            <Button
              variant="outline"
              size="sm"
              className="h-7 gap-1 px-2 text-xs"
              onClick={handleClearUserDrilldown}
            >
              <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
              All Users
            </Button>
            <span className="text-text-tertiary" aria-hidden="true">
              ›
            </span>
            <span className="font-mono font-medium text-text-primary">{selectedUser}</span>
          </div>
        )}

        {/* Error banner */}
        {breakdownError && (
          <div
            role="alert"
            className="rounded-lg border border-signal-red/40 bg-surface-card p-4 text-sm text-signal-red"
          >
            {breakdownError}
          </div>
        )}

        {/* 4 KPI Cards */}
        {breakdownLoading && !totals ? (
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
            {Array.from({ length: 4 }).map((_, i) => (
              <Skeleton key={i} className="h-28 w-full" />
            ))}
          </div>
        ) : (
          totals && (
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
              {/* Total Cost */}
              <Card>
                <CardContent className="p-4">
                  <div className="flex items-center gap-2 text-xs text-text-tertiary">
                    <DollarSign className="h-4 w-4 text-signal-green" aria-hidden="true" />
                    <span>Total Cost</span>
                  </div>
                  <div className="mt-2 font-mono text-2xl font-semibold text-signal-green">
                    {formatCostCell(totals.total_cost_usd)}
                    {costIsPartial && (
                      <span
                        className="ml-1.5 text-xs font-normal text-text-tertiary underline decoration-dotted"
                        aria-label="Why this cost is a lower bound"
                      >
                        lower bound
                      </span>
                    )}
                  </div>
                  {costLowerBound ? (
                    <p className="mt-1 text-xs text-text-tertiary">{costLowerBound}</p>
                  ) : costIsPartial ? (
                    <p className="mt-1 text-xs text-text-tertiary">{LOWER_BOUND_FALLBACK_NOTE}</p>
                  ) : totals.total_cost_usd === 0 && totals.total_calls > 0 ? (
                    <p className="mt-1 text-xs text-text-tertiary">All calls $0.00 (free)</p>
                  ) : (
                    <p className="mt-1 text-xs text-text-tertiary">
                      {totals.priced_calls.toLocaleString()} priced calls
                    </p>
                  )}
                </CardContent>
              </Card>

              {/* Total Tokens */}
              <Card>
                <CardContent className="p-4">
                  <div className="flex items-center gap-2 text-xs text-text-tertiary">
                    <Layers className="h-4 w-4 text-signal-blue" aria-hidden="true" />
                    <span>Total Tokens</span>
                  </div>
                  <div className="mt-2 font-mono text-2xl font-semibold text-text-primary">
                    {formatCompactNumber(totalTokens)}
                  </div>
                  <p className="mt-1 font-mono text-xs text-text-tertiary">
                    {formatCompactNumber(totals.total_input_tokens)} in ·{' '}
                    {formatCompactNumber(totals.total_output_tokens)} out ·{' '}
                    {formatCompactNumber(totals.total_cache_read_tokens)} /{' '}
                    {formatCompactNumber(totals.total_cache_write_tokens)} cache R/W
                  </p>
                </CardContent>
              </Card>

              {/* Cache Hit % */}
              <Card>
                <CardContent className="p-4">
                  <div className="flex items-center gap-2 text-xs text-text-tertiary">
                    <Database className="h-4 w-4 text-signal-purple" aria-hidden="true" />
                    <span>Cache Hit %</span>
                  </div>
                  <div className="mt-2 font-mono text-2xl font-semibold text-text-primary">
                    {totals.total_cache_hit_pct.toFixed(1)}%
                  </div>
                  <p className="mt-1 font-mono text-xs text-text-tertiary">
                    {formatCompactNumber(totals.total_cache_read_tokens)} cached read tokens
                  </p>
                </CardContent>
              </Card>

              {/* Activity */}
              <Card>
                <CardContent className="p-4">
                  <div className="flex items-center gap-2 text-xs text-text-tertiary">
                    <Activity className="h-4 w-4 text-signal-amber" aria-hidden="true" />
                    <span>Activity</span>
                  </div>
                  <div className="mt-2 font-mono text-2xl font-semibold text-text-primary">
                    {totals.total_calls.toLocaleString()} calls
                  </div>
                  <p className="mt-1 font-mono text-xs text-text-tertiary">
                    Avg {formatDurationMs(avgDurationMs)} / call
                  </p>
                </CardContent>
              </Card>
            </div>
          )
        )}

        {/* Empty-period recovery banner */}
        {!breakdownLoading && !breakdownError && totals && totals.total_calls === 0 && hasActiveFilters && (
          <Card>
            <CardContent className="flex flex-wrap items-center justify-between gap-3 p-4">
              <p className="text-sm text-text-secondary">
                No token usage recorded for the current filters.
              </p>
              <div className="flex flex-wrap items-center gap-2">
                {(dateFrom || dateTo) && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => handleDateRangeChange('', '')}
                  >
                    Show All Time
                  </Button>
                )}
                {(debouncedSearch.trim() || selectedUser) && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => commitSearchNow('', isAdmin ? { user: null } : undefined)}
                  >
                    Clear Filters
                  </Button>
                )}
                {isAdmin && credentialSource !== 'all' && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => handleScopeChange('all')}
                  >
                    Show Combined
                  </Button>
                )}
              </div>
            </CardContent>
          </Card>
        )}

        {/* Admin Users view: clickable per-user breakdown */}
        {isAdmin && credentialSource === 'user' && !selectedUser && byUserRows.length > 0 && (
          <Card>
            <CardContent className="p-4">
              <div className="mb-3 flex items-center gap-2">
                <Users className="h-4 w-4 text-signal-blue" aria-hidden="true" />
                <h2 className="font-display text-sm font-semibold text-text-primary">
                  Usage by User
                </h2>
                <span className="text-xs text-text-tertiary">
                  Click a user to drill down
                </span>
              </div>
              <div className="space-y-1.5">
                {byUserRows.map((row) => {
                  const clickable = row.group !== UNATTRIBUTED_USER
                  const inner = (
                    <>
                      <span className="font-mono font-medium text-text-primary">
                        {row.group}
                      </span>
                      <div className="flex items-center gap-3 font-mono">
                        <span className="text-text-tertiary">
                          {row.calls.toLocaleString()} calls
                        </span>
                        <span className="text-text-secondary">
                          {row.cache_hit_pct.toFixed(1)}% cache
                        </span>
                        <span className="text-text-secondary">{row.share_pct.toFixed(1)}%</span>
                        <CostCell
                          cost={row.cost_usd}
                          partial={row.cost_partial}
                          pricedCalls={row.priced_calls}
                          totalCalls={row.calls}
                          className="text-signal-green"
                        />
                      </div>
                    </>
                  )
                  return clickable ? (
                    <button
                      key={row.group}
                      type="button"
                      onClick={() => handleSelectUser(row.group)}
                      className="flex w-full flex-wrap items-center justify-between gap-2 rounded-md border border-border-muted bg-surface-elevated/40 px-3 py-2 text-left text-xs transition-colors hover:bg-surface-hover"
                    >
                      {inner}
                    </button>
                  ) : (
                    <div
                      key={row.group}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border-muted bg-surface-elevated/20 px-3 py-2 text-xs text-text-tertiary"
                    >
                      {inner}
                    </div>
                  )
                })}
              </div>
            </CardContent>
          </Card>
        )}

        {/* Top Jobs card */}
        {!panelsLoading && topJobs.length > 0 && (
          <Card>
            <CardContent className="p-4">
              <h2 className="mb-3 font-display text-sm font-semibold text-text-primary">
                Top Jobs
              </h2>
              <div className="space-y-2">
                {topJobs.map((job) => (
                  <div
                    key={job.group}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border-muted bg-surface-elevated/40 px-3 py-2 text-xs"
                  >
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <Link
                          to={`/results/${encodeURIComponent(job.group)}`}
                          className="font-mono font-medium text-signal-blue hover:underline truncate max-w-md"
                        >
                          {formatJobUsageLabel(job)}
                        </Link>
                      </TooltipTrigger>
                      <TooltipContent>{job.group}</TooltipContent>
                    </Tooltip>
                    <div className="flex items-center gap-3 font-mono">
                      <span className="text-text-tertiary">
                        {job.calls.toLocaleString()} calls
                      </span>
                      <span className="text-text-secondary">{job.share_pct.toFixed(1)}%</span>
                      <CostCell
                        cost={job.cost_usd}
                        partial={job.cost_partial}
                        pricedCalls={job.priced_calls}
                        totalCalls={job.calls}
                        className="text-signal-green"
                      />
                    </div>
                  </div>
                ))}
              </div>
            </CardContent>
          </Card>
        )}

        {/* Collapsible panels: By Call Type + (admin) By Credential Source */}
        {(callTypeRows.length > 0 || (isAdmin && credentialSourceRows.length > 0)) && (
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {callTypeRows.length > 0 && (
              <CollapsibleBreakdownPanel
                title="By Call Type"
                rows={callTypeRows}
                labelFn={(row) => formatCallType(row.group)}
              />
            )}
            {isAdmin && credentialSourceRows.length > 0 && (
              <CollapsibleBreakdownPanel
                title="By Credential Source"
                rows={credentialSourceRows}
                labelFn={(row) => formatCredentialSource(row.group)}
              />
            )}
          </div>
        )}

        {/* 9-column Breakdown Table */}
        {breakdownLoading ? (
          <div className="space-y-2">
            {Array.from({ length: 5 }).map((_, i) => (
              <Skeleton key={i} className="h-11 w-full" />
            ))}
          </div>
        ) : sorted.length === 0 ? (
          <div className="flex flex-col items-center justify-center rounded-lg border border-border-muted bg-surface-card py-16 text-center">
            <p className="text-text-secondary">No token usage data found.</p>
          </div>
        ) : (
          <Table>
            <TableHeader>
              <TableRow className="bg-surface-card hover:bg-surface-card">
                <SortableHeader
                  label="Group"
                  sortKey="group"
                  currentSort={sortKey}
                  currentDirection={sortDir}
                  onSort={handleSort}
                />
                <SortableHeader
                  label="Calls"
                  sortKey="calls"
                  currentSort={sortKey}
                  currentDirection={sortDir}
                  onSort={handleSort}
                  className="text-right"
                />
                <SortableHeader
                  label="Input"
                  sortKey="input_tokens"
                  currentSort={sortKey}
                  currentDirection={sortDir}
                  onSort={handleSort}
                  className="text-right"
                />
                <SortableHeader
                  label="Output"
                  sortKey="output_tokens"
                  currentSort={sortKey}
                  currentDirection={sortDir}
                  onSort={handleSort}
                  className="text-right"
                />
                <SortableHeader
                  label="Cache R/W"
                  sortKey="cache_read_tokens"
                  currentSort={sortKey}
                  currentDirection={sortDir}
                  onSort={handleSort}
                  className="text-right"
                />
                <SortableHeader
                  label="Cache Hit %"
                  sortKey="cache_hit_pct"
                  currentSort={sortKey}
                  currentDirection={sortDir}
                  onSort={handleSort}
                  className="text-right"
                />
                <SortableHeader
                  label="Cost"
                  sortKey="cost_usd"
                  currentSort={sortKey}
                  currentDirection={sortDir}
                  onSort={handleSort}
                  className="text-right"
                />
                <SortableHeader
                  label="Share %"
                  sortKey="share_pct"
                  currentSort={sortKey}
                  currentDirection={sortDir}
                  onSort={handleSort}
                  className="text-right"
                />
                <SortableHeader
                  label="Avg Duration"
                  sortKey="avg_duration_ms"
                  currentSort={sortKey}
                  currentDirection={sortDir}
                  onSort={handleSort}
                  className="text-right"
                />
              </TableRow>
            </TableHeader>
            <TableBody>
              {sorted.map((row, i) => {
                const isJobGroup = groupBy === 'job'
                const isExpanded = isJobGroup && expandedJobs.has(row.group)
                const isLoading = isJobGroup && jobDetailsLoading.has(row.group)
                const subRows = isExpanded ? jobDetails[row.group] : undefined
                const displayRow = reconcileExpandedJobRow(row, subRows)
                const groupLabel = formatGroupCellLabel(row)

                return (
                  <Fragment key={row.group}>
                    <TableRow
                      className={`${i % 2 === 0 ? 'bg-surface-card' : 'bg-surface-elevated/40'}${isJobGroup ? ' cursor-pointer' : ''}`}
                      onClick={isJobGroup ? () => toggleJobExpand(row.group) : undefined}
                    >
                      <TableCell className="font-mono text-sm text-text-primary">
                        <span className="inline-flex items-center gap-1.5">
                          {isJobGroup && (
                            <ChevronRight
                              className={`h-3.5 w-3.5 text-text-tertiary transition-transform duration-150 ${isExpanded ? 'rotate-90' : ''}`}
                              aria-hidden="true"
                            />
                          )}
                          {isJobGroup ? (
                            <Tooltip>
                              <TooltipTrigger asChild>
                                <span>{groupLabel}</span>
                              </TooltipTrigger>
                              <TooltipContent>{row.group}</TooltipContent>
                            </Tooltip>
                          ) : (
                            groupLabel
                          )}
                        </span>
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs text-text-secondary">
                        {displayRow.calls.toLocaleString()}
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs text-text-secondary">
                        {formatCompactNumber(row.input_tokens)}
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs text-text-secondary">
                        {formatCompactNumber(row.output_tokens)}
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs text-text-secondary">
                        {formatCompactNumber(row.cache_read_tokens)} /{' '}
                        {formatCompactNumber(row.cache_write_tokens)}
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs text-text-secondary">
                        {row.cache_hit_pct.toFixed(1)}%
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs text-signal-green">
                        <CostCell
                          cost={displayRow.cost_usd}
                          partial={displayRow.cost_partial}
                          pricedCalls={displayRow.priced_calls}
                          totalCalls={displayRow.calls}
                        />
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs text-text-secondary">
                        {row.share_pct.toFixed(1)}%
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs text-text-tertiary">
                        {formatDurationMs(row.avg_duration_ms)}
                      </TableCell>
                    </TableRow>
                    {isExpanded && isLoading && (
                      <TableRow key={`${row.group}-loading`} className="bg-surface-elevated/20">
                        <TableCell colSpan={9} className="py-3 text-center">
                          <Loader2 className="h-4 w-4 animate-spin text-text-tertiary inline-block" />
                        </TableCell>
                      </TableRow>
                    )}
                    {isExpanded &&
                      subRows &&
                      subRows.map((sub) => (
                        <TableRow
                          key={`${row.group}-${sub.group}`}
                          className="bg-surface-elevated/20"
                        >
                          <TableCell className="pl-10 font-mono text-xs text-text-secondary italic">
                            {formatCallType(sub.group)}
                          </TableCell>
                          <TableCell className="text-right font-mono text-xs text-text-tertiary">
                            {sub.calls.toLocaleString()}
                          </TableCell>
                          <TableCell className="text-right font-mono text-xs text-text-tertiary">
                            {formatCompactNumber(sub.input_tokens)}
                          </TableCell>
                          <TableCell className="text-right font-mono text-xs text-text-tertiary">
                            {formatCompactNumber(sub.output_tokens)}
                          </TableCell>
                          <TableCell className="text-right font-mono text-xs text-text-tertiary">
                            {formatCompactNumber(sub.cache_read_tokens)} /{' '}
                            {formatCompactNumber(sub.cache_write_tokens)}
                          </TableCell>
                          <TableCell className="text-right font-mono text-xs text-text-tertiary">
                            {sub.cache_hit_pct.toFixed(1)}%
                          </TableCell>
                          <TableCell className="text-right font-mono text-xs text-signal-green/70">
                            <CostCell
                              cost={sub.cost_usd}
                              partial={sub.cost_partial}
                              pricedCalls={sub.priced_calls}
                              totalCalls={sub.calls}
                            />
                          </TableCell>
                          <TableCell className="text-right font-mono text-xs text-text-tertiary">
                            {sub.share_pct.toFixed(1)}%
                          </TableCell>
                          <TableCell className="text-right font-mono text-xs text-text-tertiary">
                            {formatDurationMs(sub.avg_duration_ms)}
                          </TableCell>
                        </TableRow>
                      ))}
                  </Fragment>
                )
              })}
            </TableBody>
          </Table>
        )}
      </div>
    </TooltipProvider>
  )
}
