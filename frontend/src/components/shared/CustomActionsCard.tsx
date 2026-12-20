import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { api, ApiError, extractApiDetail } from '@/lib/api'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { ConfirmDialog } from '@/components/shared/ConfirmDialog'
import { Loader2, Lock, Pencil, Plus, RefreshCw, Trash2 } from 'lucide-react'

export type CustomActionScope = 'failure' | 'job'
export type CustomActionMinRole = 'reviewer' | 'operator' | 'admin'
export type CustomActionInputType = 'text' | 'select' | 'checkbox' | 'password'
export type CustomActionTokenType = 'jira' | 'github' | 'gitlab'

export interface CustomActionInputSpec {
  name: string
  label: string
  type: CustomActionInputType
  required: boolean
  default: string | boolean | null
  placeholder: string
  description: string
  options: string[]
}

export interface CustomActionWhenSpec {
  tier: string[]
  team: string[]
  labels: string[]
  classification: string[]
  analysis_type: string[]
}

export interface AdminCustomAction {
  id: string
  label: string
  description: string
  scope: CustomActionScope
  min_role: CustomActionMinRole
  when: CustomActionWhenSpec
  confirm: string
  inputs: CustomActionInputSpec[]
  url: string
  timeout: number
  forward_caller_tokens: CustomActionTokenType[]
  has_secret: boolean
  source: 'db' | 'file'
}

interface AdminCustomActionsResponse {
  actions: AdminCustomAction[]
  custom_actions_file: string | null
  http_allowlist: string
}

interface CustomActionsCardProps {
  /** Bumped by the parent whenever custom_actions_* settings are saved or reset. */
  refreshToken?: number
}

interface InputDraft {
  key: string
  name: string
  label: string
  type: CustomActionInputType
  required: boolean
  defaultValue: string
  placeholder: string
  description: string
  optionsCsv: string
}

interface ActionDraft {
  mode: 'create' | 'edit' | 'override'
  originalHasSecret: boolean
  id: string
  label: string
  description: string
  scope: CustomActionScope
  min_role: CustomActionMinRole
  url: string
  timeout: string
  confirm: string
  whenTier: string
  whenTeam: string
  whenLabels: string
  whenClassification: string
  whenAnalysisType: string
  forward_caller_tokens: CustomActionTokenType[]
  inputs: InputDraft[]
  secret: string
  clearSecret: boolean
}

const ACTION_ID_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/
const INPUT_NAME_RE = /^[A-Za-z_][A-Za-z0-9_-]{0,63}$/

const TOKEN_CHOICES: ReadonlyArray<{ id: CustomActionTokenType; label: string }> = [
  { id: 'jira', label: 'Jira' },
  { id: 'github', label: 'GitHub' },
  { id: 'gitlab', label: 'GitLab' },
]

const TOKEN_LABELS: Record<CustomActionTokenType, string> = {
  jira: 'Jira',
  github: 'GitHub',
  gitlab: 'GitLab',
}

function parseCsv(raw: string): string[] {
  const seen = new Set<string>()
  const out: string[] = []
  for (const part of raw.split(',')) {
    const trimmed = part.trim()
    if (trimmed && !seen.has(trimmed)) {
      seen.add(trimmed)
      out.push(trimmed)
    }
  }
  return out
}

function newInputDraft(): InputDraft {
  return {
    key: crypto.randomUUID(),
    name: '',
    label: '',
    type: 'text',
    required: false,
    defaultValue: '',
    placeholder: '',
    description: '',
    optionsCsv: '',
  }
}

function inputSpecToDraft(spec: CustomActionInputSpec): InputDraft {
  let defaultValue = ''
  if (spec.type === 'checkbox') {
    defaultValue = spec.default === true ? 'true' : spec.default === false ? 'false' : ''
  } else if (typeof spec.default === 'string') {
    defaultValue = spec.default
  }
  return {
    key: crypto.randomUUID(),
    name: spec.name,
    label: spec.label,
    type: spec.type,
    required: spec.required,
    defaultValue,
    placeholder: spec.placeholder,
    description: spec.description,
    optionsCsv: spec.options.join(', '),
  }
}

function createEmptyDraft(): ActionDraft {
  return {
    mode: 'create',
    originalHasSecret: false,
    id: '',
    label: '',
    description: '',
    scope: 'failure',
    min_role: 'reviewer',
    url: '',
    timeout: '15',
    confirm: '',
    whenTier: '',
    whenTeam: '',
    whenLabels: '',
    whenClassification: '',
    whenAnalysisType: '',
    forward_caller_tokens: [],
    inputs: [],
    secret: '',
    clearSecret: false,
  }
}

function actionToDraft(action: AdminCustomAction): ActionDraft {
  return {
    mode: action.source === 'db' ? 'edit' : 'override',
    originalHasSecret: action.has_secret,
    id: action.id,
    label: action.label,
    description: action.description,
    scope: action.scope,
    min_role: action.min_role,
    url: action.url,
    timeout: String(action.timeout),
    confirm: action.confirm,
    whenTier: action.when.tier.join(', '),
    whenTeam: action.when.team.join(', '),
    whenLabels: action.when.labels.join(', '),
    whenClassification: action.when.classification.join(', '),
    whenAnalysisType: action.when.analysis_type.join(', '),
    forward_caller_tokens: [...action.forward_caller_tokens],
    inputs: action.inputs.map(inputSpecToDraft),
    secret: '',
    clearSecret: false,
  }
}

function formatWhenSummary(when: CustomActionWhenSpec): string | null {
  const parts: string[] = []
  if (when.tier.length) parts.push(`tier=${when.tier.join('|')}`)
  if (when.team.length) parts.push(`team=${when.team.join('|')}`)
  if (when.labels.length) parts.push(`labels=${when.labels.join('|')}`)
  if (when.classification.length) parts.push(`classification=${when.classification.join('|')}`)
  if (when.analysis_type.length) parts.push(`analysis_type=${when.analysis_type.join('|')}`)
  return parts.length ? parts.join(', ') : null
}

function buildPayload(draft: ActionDraft): {
  actionId: string
  body: Record<string, unknown>
} | { error: string } {
  const actionId = draft.id.trim()
  if (!ACTION_ID_RE.test(actionId)) {
    return {
      error:
        'Action ID must start with a lowercase letter or digit and use only lowercase letters, digits, hyphens, or underscores (max 64 chars).',
    }
  }
  const label = draft.label.trim()
  if (!label) return { error: 'Label is required.' }
  const url = draft.url.trim()
  if (!url) return { error: 'Target URL is required.' }

  const timeoutNum = Number(draft.timeout.trim())
  if (!Number.isInteger(timeoutNum) || timeoutNum < 1 || timeoutNum > 120) {
    return { error: 'Timeout must be a whole number between 1 and 120 seconds.' }
  }

  const seenInputs = new Set<string>()
  const inputs: CustomActionInputSpec[] = []
  for (let i = 0; i < draft.inputs.length; i++) {
    const row = draft.inputs[i]
    const name = row.name.trim()
    const rowLabel = row.label.trim()
    if (!INPUT_NAME_RE.test(name)) {
      return {
        error: `Input #${i + 1}: name must start with a letter or underscore and use only letters, digits, hyphens, or underscores.`,
      }
    }
    if (seenInputs.has(name)) {
      return { error: `Duplicate input name "${name}".` }
    }
    seenInputs.add(name)
    if (!rowLabel) {
      return { error: `Input "${name}": label is required.` }
    }

    const options = row.type === 'select' ? parseCsv(row.optionsCsv) : []
    if (row.type === 'select' && options.length === 0) {
      return { error: `Input "${name}": select inputs require at least one option.` }
    }

    let defaultVal: string | boolean | null = null
    if (row.type === 'checkbox') {
      if (row.defaultValue === 'true') defaultVal = true
      else if (row.defaultValue === 'false') defaultVal = false
    } else if (row.type === 'select') {
      const def = row.defaultValue.trim()
      if (def) {
        if (!options.includes(def)) {
          return { error: `Input "${name}": default must match one of its options.` }
        }
        defaultVal = def
      }
    } else if (row.type === 'text') {
      defaultVal = row.defaultValue.trim() ? row.defaultValue : null
    }

    inputs.push({
      name,
      label: rowLabel,
      type: row.type,
      required: row.required,
      default: defaultVal,
      placeholder: row.type === 'checkbox' ? '' : row.placeholder.trim(),
      description: row.description.trim(),
      options,
    })
  }

  const body: Record<string, unknown> = {
    id: actionId,
    label,
    description: draft.description.trim(),
    scope: draft.scope,
    min_role: draft.min_role,
    when: {
      tier: parseCsv(draft.whenTier),
      team: parseCsv(draft.whenTeam),
      labels: parseCsv(draft.whenLabels),
      classification: parseCsv(draft.whenClassification),
      analysis_type: parseCsv(draft.whenAnalysisType),
    },
    confirm: draft.confirm.trim(),
    inputs,
    url,
    timeout: timeoutNum,
    forward_caller_tokens: draft.forward_caller_tokens,
  }

  // Secret semantics: omit to preserve existing secret (DB or file override), "" to clear, non-empty to set.
  if (draft.mode !== 'create' && draft.clearSecret) {
    body.secret = ''
  } else if (draft.secret !== '') {
    body.secret = draft.secret
  }

  return { actionId, body }
}

/**
 * Admin management of custom HTTP actions (Server Settings → Server → Custom Actions).
 */
export function CustomActionsCard({ refreshToken = 0 }: CustomActionsCardProps) {
  const [actions, setActions] = useState<AdminCustomAction[] | null>(null)
  const [actionsFile, setActionsFile] = useState<string | null>(null)
  const [httpAllowlist, setHttpAllowlist] = useState('')
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)

  const [draft, setDraft] = useState<ActionDraft | null>(null)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const [deleteTarget, setDeleteTarget] = useState<AdminCustomAction | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [deleteError, setDeleteError] = useState<string | null>(null)

  const mountedRef = useRef(true)
  const refreshGenRef = useRef(0)
  const hasLoadedRef = useRef(false)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const fetchActions = useCallback(async (silent = false): Promise<boolean> => {
    const gen = ++refreshGenRef.current
    if (!silent) setLoading(true)
    setLoadError(null)
    try {
      const data = await api.get<AdminCustomActionsResponse>('/api/admin/custom-actions')
      if (!mountedRef.current || gen !== refreshGenRef.current) return false
      setActions(data.actions)
      setActionsFile(data.custom_actions_file)
      setHttpAllowlist(data.http_allowlist)
      return true
    } catch (err) {
      if (!mountedRef.current || gen !== refreshGenRef.current) return false
      setLoadError(extractApiDetail(err) ?? 'Could not load custom actions.')
      return false
    } finally {
      if (mountedRef.current && gen === refreshGenRef.current) {
        hasLoadedRef.current = true
        setLoading(false)
      }
    }
  }, [])

  useEffect(() => {
    const silent = refreshToken > 0 && hasLoadedRef.current
    void fetchActions(silent)
  }, [fetchActions, refreshToken])

  function openCreate() {
    setSaveError(null)
    setNotice(null)
    setDraft(createEmptyDraft())
  }

  function openEdit(action: AdminCustomAction) {
    setSaveError(null)
    setNotice(null)
    setDraft(actionToDraft(action))
  }

  function closeEditor() {
    if (saving) return
    setDraft(null)
    setSaveError(null)
  }

  function updateDraft(updater: (prev: ActionDraft) => ActionDraft) {
    setDraft((prev) => (prev ? updater(prev) : prev))
  }

  function toggleToken(token: CustomActionTokenType, checked: boolean) {
    updateDraft((prev) => ({
      ...prev,
      forward_caller_tokens: checked
        ? prev.forward_caller_tokens.includes(token)
          ? prev.forward_caller_tokens
          : [...prev.forward_caller_tokens, token]
        : prev.forward_caller_tokens.filter((t) => t !== token),
    }))
  }

  function updateInputRow(index: number, updater: (row: InputDraft) => InputDraft) {
    updateDraft((prev) => ({
      ...prev,
      inputs: prev.inputs.map((row, idx) => (idx === index ? updater(row) : row)),
    }))
  }

  function removeInputRow(index: number) {
    updateDraft((prev) => ({
      ...prev,
      inputs: prev.inputs.filter((_, idx) => idx !== index),
    }))
  }

  async function handleSave(e: FormEvent) {
    e.preventDefault()
    if (!draft || saving) return

    const built = buildPayload(draft)
    if ('error' in built) {
      setSaveError(built.error)
      return
    }

    setSaving(true)
    setSaveError(null)
    setNotice(null)
    try {
      await api.put<AdminCustomAction>(
        `/api/admin/custom-actions/${encodeURIComponent(built.actionId)}`,
        built.body,
      )
      if (!mountedRef.current) return
      const savedMode = draft.mode
      setDraft(null)
      const refreshed = await fetchActions(true)
      if (!mountedRef.current) return
      if (refreshed) {
        setNotice(
          savedMode === 'create'
            ? `Custom action "${built.actionId}" created.`
            : savedMode === 'override'
              ? `DB override saved for "${built.actionId}".`
              : `Custom action "${built.actionId}" updated.`,
        )
      }
    } catch (err) {
      if (!mountedRef.current) return
      setSaveError(extractApiDetail(err) ?? 'Could not save custom action.')
    } finally {
      if (mountedRef.current) setSaving(false)
    }
  }

  async function handleConfirmDelete() {
    if (!deleteTarget || deleting) return
    const targetId = deleteTarget.id
    setDeleting(true)
    setDeleteError(null)
    setNotice(null)
    try {
      await api.delete<{ ok: boolean; deleted: string }>(
        `/api/admin/custom-actions/${encodeURIComponent(targetId)}`,
      )
      if (!mountedRef.current) return
      setDeleteTarget(null)
      if (draft && draft.id === targetId) setDraft(null)
      const refreshed = await fetchActions(true)
      if (!mountedRef.current) return
      if (refreshed) {
        setNotice(`Custom action "${targetId}" deleted.`)
      }
    } catch (err) {
      if (!mountedRef.current) return
      if (err instanceof ApiError && err.status === 404) {
        setDeleteTarget(null)
        const refreshed = await fetchActions(true)
        if (mountedRef.current && refreshed) setNotice(`Custom action "${targetId}" was already removed.`)
      } else {
        setDeleteError(extractApiDetail(err) ?? 'Could not delete custom action.')
      }
    } finally {
      if (mountedRef.current) setDeleting(false)
    }
  }

  const list = actions ?? []

  return (
    <Card className="mt-3 border-border-muted" data-testid="custom-actions-card">
      <CardContent className="space-y-4 p-5">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <h3 className="font-display text-sm font-semibold text-text-primary">
              Custom HTTP actions
            </h3>
            <p className="mt-1 text-xs text-text-tertiary">
              Webhook buttons rendered on failure cards and job headers. DB actions override file
              entries with the same ID.
              {actionsFile && (
                <>
                  {' '}
                  File: <span className="font-mono text-text-secondary">{actionsFile}</span>.
                </>
              )}
              {httpAllowlist.trim() ? (
                <>
                  {' '}
                  Plain HTTP allowlist:{' '}
                  <span className="font-mono text-text-secondary">{httpAllowlist}</span>.
                </>
              ) : (
                <> HTTPS required unless hosts are allowlisted above.</>
              )}
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={loading || saving || deleting}
              onClick={() => void fetchActions(false)}
              aria-label="Refresh custom actions"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
            </Button>
            <Button
              type="button"
              size="sm"
              disabled={saving || deleting}
              onClick={openCreate}
            >
              <Plus className="mr-1 h-3.5 w-3.5" />
              Add action
            </Button>
          </div>
        </div>

        {loadError && (
          <p role="alert" className="text-xs text-signal-red">
            {loadError}
          </p>
        )}
        {notice && (
          <p role="status" className="text-xs text-signal-green">
            {notice}
          </p>
        )}

        {draft && (
          <form
            onSubmit={handleSave}
            data-testid="custom-action-form"
            className="space-y-4 rounded-md border border-border-default bg-surface-card p-4"
          >
            <div className="flex items-center justify-between gap-2 border-b border-border-muted pb-2">
              <h4 className="font-display text-sm font-semibold text-text-primary">
                {draft.mode === 'create'
                  ? 'New custom action'
                  : draft.mode === 'override'
                    ? `Override file action in DB: ${draft.id}`
                    : `Edit custom action: ${draft.id}`}
              </h4>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                onClick={closeEditor}
                disabled={saving}
              >
                Cancel
              </Button>
            </div>

            {saveError && (
              <p role="alert" className="text-xs text-signal-red">
                {saveError}
              </p>
            )}

            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <label
                  htmlFor="custom-action-id"
                  className="block text-xs font-medium text-text-secondary"
                >
                  Action ID
                </label>
                <Input
                  id="custom-action-id"
                  value={draft.id}
                  onChange={(e) => updateDraft((p) => ({ ...p, id: e.target.value }))}
                  disabled={saving || draft.mode !== 'create'}
                  placeholder="e.g. rerun-ci-job"
                  maxLength={64}
                  className="font-mono text-xs"
                  required
                />
                <p className="text-[11px] text-text-tertiary">
                  Slug: lowercase letters, digits, hyphens, or underscores.
                </p>
              </div>
              <div className="space-y-1">
                <label
                  htmlFor="custom-action-label"
                  className="block text-xs font-medium text-text-secondary"
                >
                  Button label
                </label>
                <Input
                  id="custom-action-label"
                  value={draft.label}
                  onChange={(e) => updateDraft((p) => ({ ...p, label: e.target.value }))}
                  disabled={saving}
                  placeholder="e.g. Trigger rerun"
                  maxLength={100}
                  required
                />
              </div>
            </div>

            <div className="space-y-1">
              <label
                htmlFor="custom-action-description"
                className="block text-xs font-medium text-text-secondary"
              >
                Description
              </label>
              <Input
                id="custom-action-description"
                value={draft.description}
                onChange={(e) => updateDraft((p) => ({ ...p, description: e.target.value }))}
                disabled={saving}
                placeholder="Optional tooltip / helper text shown to users"
                maxLength={500}
              />
            </div>

            <div className="grid gap-3 sm:grid-cols-3">
              <div className="space-y-1">
                <label
                  htmlFor="custom-action-scope"
                  className="block text-xs font-medium text-text-secondary"
                >
                  Scope
                </label>
                <Select
                  value={draft.scope}
                  onValueChange={(v) =>
                    updateDraft((p) => ({ ...p, scope: v as CustomActionScope }))
                  }
                  disabled={saving}
                >
                  <SelectTrigger id="custom-action-scope" aria-label="Scope">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="failure">Failure</SelectItem>
                    <SelectItem value="job">Job</SelectItem>
                  </SelectContent>
                </Select>
              </div>

              <div className="space-y-1">
                <label
                  htmlFor="custom-action-min-role"
                  className="block text-xs font-medium text-text-secondary"
                >
                  Minimum role
                </label>
                <Select
                  value={draft.min_role}
                  onValueChange={(v) =>
                    updateDraft((p) => ({ ...p, min_role: v as CustomActionMinRole }))
                  }
                  disabled={saving}
                >
                  <SelectTrigger id="custom-action-min-role" aria-label="Minimum role">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="reviewer">Reviewer</SelectItem>
                    <SelectItem value="operator">Operator</SelectItem>
                    <SelectItem value="admin">Admin</SelectItem>
                  </SelectContent>
                </Select>
              </div>

              <div className="space-y-1">
                <label
                  htmlFor="custom-action-timeout"
                  className="block text-xs font-medium text-text-secondary"
                >
                  Timeout (seconds)
                </label>
                <Input
                  id="custom-action-timeout"
                  type="number"
                  min={1}
                  max={120}
                  value={draft.timeout}
                  onChange={(e) => updateDraft((p) => ({ ...p, timeout: e.target.value }))}
                  disabled={saving}
                  required
                />
              </div>
            </div>

            <div className="space-y-1">
              <label
                htmlFor="custom-action-url"
                className="block text-xs font-medium text-text-secondary"
              >
                Target URL
              </label>
              <Input
                id="custom-action-url"
                type="url"
                value={draft.url}
                onChange={(e) => updateDraft((p) => ({ ...p, url: e.target.value }))}
                disabled={saving}
                placeholder="https://actions.example.com/hook"
                className="font-mono text-xs"
                required
              />
            </div>

            <div className="space-y-1">
              <label
                htmlFor="custom-action-confirm"
                className="block text-xs font-medium text-text-secondary"
              >
                Confirmation prompt
              </label>
              <Input
                id="custom-action-confirm"
                value={draft.confirm}
                onChange={(e) => updateDraft((p) => ({ ...p, confirm: e.target.value }))}
                disabled={saving}
                placeholder="Optional confirmation text before sending request"
                maxLength={500}
              />
            </div>

            <fieldset className="space-y-2 rounded-md border border-border-muted p-3">
              <legend className="px-1 text-xs font-medium text-text-secondary">
                Visibility filters (comma-separated, optional)
              </legend>
              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                <div className="space-y-1">
                  <label
                    htmlFor="custom-action-when-tier"
                    className="block text-xs text-text-tertiary"
                  >
                    Tier
                  </label>
                  <Input
                    id="custom-action-when-tier"
                    value={draft.whenTier}
                    onChange={(e) => updateDraft((p) => ({ ...p, whenTier: e.target.value }))}
                    disabled={saving}
                    placeholder="e.g. tier1, tier2"
                  />
                </div>
                <div className="space-y-1">
                  <label
                    htmlFor="custom-action-when-team"
                    className="block text-xs text-text-tertiary"
                  >
                    Team
                  </label>
                  <Input
                    id="custom-action-when-team"
                    value={draft.whenTeam}
                    onChange={(e) => updateDraft((p) => ({ ...p, whenTeam: e.target.value }))}
                    disabled={saving}
                    placeholder="e.g. storage, network"
                  />
                </div>
                <div className="space-y-1">
                  <label
                    htmlFor="custom-action-when-labels"
                    className="block text-xs text-text-tertiary"
                  >
                    Labels
                  </label>
                  <Input
                    id="custom-action-when-labels"
                    value={draft.whenLabels}
                    onChange={(e) => updateDraft((p) => ({ ...p, whenLabels: e.target.value }))}
                    disabled={saving}
                    placeholder="e.g. ocp-4.18, nightly"
                  />
                </div>
                <div className="space-y-1">
                  <label
                    htmlFor="custom-action-when-classification"
                    className="block text-xs text-text-tertiary"
                  >
                    Classification
                  </label>
                  <Input
                    id="custom-action-when-classification"
                    value={draft.whenClassification}
                    onChange={(e) =>
                      updateDraft((p) => ({ ...p, whenClassification: e.target.value }))
                    }
                    disabled={saving}
                    placeholder="e.g. product_bug, flake"
                  />
                </div>
                <div className="space-y-1">
                  <label
                    htmlFor="custom-action-when-analysis-type"
                    className="block text-xs text-text-tertiary"
                  >
                    Analysis type
                  </label>
                  <Input
                    id="custom-action-when-analysis-type"
                    value={draft.whenAnalysisType}
                    onChange={(e) =>
                      updateDraft((p) => ({ ...p, whenAnalysisType: e.target.value }))
                    }
                    disabled={saving}
                    placeholder="e.g. jenkins, prow"
                  />
                </div>
              </div>
            </fieldset>

            <fieldset className="space-y-2 rounded-md border border-border-muted p-3">
              <legend className="px-1 text-xs font-medium text-text-secondary">
                Forward caller tokens
              </legend>
              <div className="flex flex-wrap items-center gap-4">
                {TOKEN_CHOICES.map((token) => {
                  const checked = draft.forward_caller_tokens.includes(token.id)
                  const checkId = `custom-action-token-${token.id}`
                  return (
                    <label
                      key={token.id}
                      htmlFor={checkId}
                      className="flex cursor-pointer items-center gap-2 text-xs text-text-primary"
                    >
                      <Checkbox
                        id={checkId}
                        checked={checked}
                        disabled={saving}
                        onCheckedChange={(val) => toggleToken(token.id, val === true)}
                      />
                      {token.label}
                    </label>
                  )
                })}
              </div>
              <p className="text-[11px] text-text-tertiary">
                Sends only the clicking user&apos;s own saved credentials (never server credentials).
              </p>
            </fieldset>

            <div className="space-y-2 rounded-md border border-border-muted p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium text-text-secondary">User inputs</span>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={saving}
                  onClick={() =>
                    updateDraft((p) => ({ ...p, inputs: [...p.inputs, newInputDraft()] }))
                  }
                >
                  <Plus className="mr-1 h-3.5 w-3.5" />
                  Add input
                </Button>
              </div>
              {draft.inputs.length === 0 ? (
                <p className="text-xs italic text-text-tertiary">
                  No user inputs — action invokes without prompting for extra fields.
                </p>
              ) : (
                <div className="space-y-2">
                  {draft.inputs.map((row, idx) => (
                    <div
                      key={row.key}
                      data-testid={`custom-action-input-row-${idx}`}
                      className="space-y-2 rounded-md border border-border-muted bg-surface-elevated/40 p-3"
                    >
                      <div className="grid gap-2 sm:grid-cols-12 sm:items-end">
                        <div className="space-y-1 sm:col-span-3">
                          <label
                            htmlFor={`ca-input-name-${idx}`}
                            className="block text-[11px] text-text-tertiary"
                          >
                            Name
                          </label>
                          <Input
                            id={`ca-input-name-${idx}`}
                            value={row.name}
                            onChange={(e) =>
                              updateInputRow(idx, (r) => ({ ...r, name: e.target.value }))
                            }
                            disabled={saving}
                            placeholder="param_name"
                            className="font-mono text-xs"
                          />
                        </div>
                        <div className="space-y-1 sm:col-span-3">
                          <label
                            htmlFor={`ca-input-label-${idx}`}
                            className="block text-[11px] text-text-tertiary"
                          >
                            Label
                          </label>
                          <Input
                            id={`ca-input-label-${idx}`}
                            value={row.label}
                            onChange={(e) =>
                              updateInputRow(idx, (r) => ({ ...r, label: e.target.value }))
                            }
                            disabled={saving}
                            placeholder="Display label"
                          />
                        </div>
                        <div className="space-y-1 sm:col-span-3">
                          <label
                            htmlFor={`ca-input-type-${idx}`}
                            className="block text-[11px] text-text-tertiary"
                          >
                            Type
                          </label>
                          <Select
                            value={row.type}
                            onValueChange={(v) =>
                              updateInputRow(idx, (r) => ({
                                ...r,
                                type: v as CustomActionInputType,
                                defaultValue: '',
                              }))
                            }
                            disabled={saving}
                          >
                            <SelectTrigger id={`ca-input-type-${idx}`} aria-label={`Input ${idx + 1} type`}>
                              <SelectValue />
                            </SelectTrigger>
                            <SelectContent>
                              <SelectItem value="text">Text</SelectItem>
                              <SelectItem value="select">Select</SelectItem>
                              <SelectItem value="checkbox">Checkbox</SelectItem>
                              <SelectItem value="password">Password</SelectItem>
                            </SelectContent>
                          </Select>
                        </div>
                        <div className="flex items-center justify-between gap-2 pb-1 sm:col-span-3">
                          <label
                            htmlFor={`ca-input-req-${idx}`}
                            className="flex cursor-pointer items-center gap-1.5 text-xs text-text-secondary"
                          >
                            <Checkbox
                              id={`ca-input-req-${idx}`}
                              checked={row.required}
                              disabled={saving}
                              onCheckedChange={(val) =>
                                updateInputRow(idx, (r) => ({ ...r, required: val === true }))
                              }
                            />
                            Required
                          </label>
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            disabled={saving}
                            onClick={() => removeInputRow(idx)}
                            aria-label={`Remove input ${idx + 1}`}
                            className="h-8 w-8 p-0 text-text-tertiary hover:text-signal-red"
                          >
                            <Trash2 className="h-3.5 w-3.5" />
                          </Button>
                        </div>
                      </div>

                      <div className="grid gap-2 sm:grid-cols-2">
                        {row.type === 'select' && (
                          <div className="space-y-1">
                            <label
                              htmlFor={`ca-input-options-${idx}`}
                              className="block text-[11px] text-text-tertiary"
                            >
                              Options (comma-separated)
                            </label>
                            <Input
                              id={`ca-input-options-${idx}`}
                              value={row.optionsCsv}
                              onChange={(e) =>
                                updateInputRow(idx, (r) => ({ ...r, optionsCsv: e.target.value }))
                              }
                              disabled={saving}
                              placeholder="option-a, option-b"
                            />
                          </div>
                        )}
                        {row.type !== 'checkbox' && (
                          <div className="space-y-1">
                            <label
                              htmlFor={`ca-input-placeholder-${idx}`}
                              className="block text-[11px] text-text-tertiary"
                            >
                              Placeholder
                            </label>
                            <Input
                              id={`ca-input-placeholder-${idx}`}
                              value={row.placeholder}
                              onChange={(e) =>
                                updateInputRow(idx, (r) => ({ ...r, placeholder: e.target.value }))
                              }
                              disabled={saving}
                              placeholder="Optional placeholder"
                            />
                          </div>
                        )}
                        {row.type === 'checkbox' && (
                          <div className="space-y-1">
                            <label
                              htmlFor={`ca-input-default-${idx}`}
                              className="block text-[11px] text-text-tertiary"
                            >
                              Default
                            </label>
                            <Select
                              value={row.defaultValue || 'unset'}
                              onValueChange={(v) =>
                                updateInputRow(idx, (r) => ({
                                  ...r,
                                  defaultValue: v === 'unset' ? '' : v,
                                }))
                              }
                              disabled={saving}
                            >
                              <SelectTrigger id={`ca-input-default-${idx}`} aria-label={`Input ${idx + 1} default`}>
                                <SelectValue />
                              </SelectTrigger>
                              <SelectContent>
                                <SelectItem value="unset">Unset</SelectItem>
                                <SelectItem value="true">Checked</SelectItem>
                                <SelectItem value="false">Unchecked</SelectItem>
                              </SelectContent>
                            </Select>
                          </div>
                        )}
                        {(row.type === 'text' || row.type === 'select') && (
                          <div className="space-y-1">
                            <label
                              htmlFor={`ca-input-default-${idx}`}
                              className="block text-[11px] text-text-tertiary"
                            >
                              Default value
                            </label>
                            <Input
                              id={`ca-input-default-${idx}`}
                              value={row.defaultValue}
                              onChange={(e) =>
                                updateInputRow(idx, (r) => ({ ...r, defaultValue: e.target.value }))
                              }
                              disabled={saving}
                              placeholder={
                                row.type === 'select'
                                  ? 'Must match an option (optional)'
                                  : 'Optional default'
                              }
                            />
                          </div>
                        )}
                        <div className="space-y-1">
                          <label
                            htmlFor={`ca-input-desc-${idx}`}
                            className="block text-[11px] text-text-tertiary"
                          >
                            Help text
                          </label>
                          <Input
                            id={`ca-input-desc-${idx}`}
                            value={row.description}
                            onChange={(e) =>
                              updateInputRow(idx, (r) => ({ ...r, description: e.target.value }))
                            }
                            disabled={saving}
                            placeholder="Optional field description"
                          />
                        </div>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>

            <div className="space-y-2 rounded-md border border-border-muted p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <label
                  htmlFor="custom-action-secret"
                  className="text-xs font-medium text-text-secondary"
                >
                  Shared secret (<span className="font-mono">X-Rootcoz-Action-Secret</span>)
                </label>
                {draft.mode !== 'create' && draft.originalHasSecret && (
                  <label
                    htmlFor="custom-action-clear-secret"
                    className="flex cursor-pointer items-center gap-1.5 text-xs text-text-secondary"
                  >
                    <Checkbox
                      id="custom-action-clear-secret"
                      checked={draft.clearSecret}
                      disabled={saving}
                      onCheckedChange={(val) => {
                        const clear = val === true
                        updateDraft((p) => ({
                          ...p,
                          clearSecret: clear,
                          secret: clear ? '' : p.secret,
                        }))
                      }}
                    />
                    Clear saved secret
                  </label>
                )}
              </div>
              <Input
                id="custom-action-secret"
                type="password"
                autoComplete="new-password"
                value={draft.secret}
                onChange={(e) => updateDraft((p) => ({ ...p, secret: e.target.value }))}
                disabled={saving || draft.clearSecret}
                placeholder={
                  draft.mode !== 'create' && draft.originalHasSecret
                    ? 'Leave blank to keep saved secret'
                    : 'Optional shared secret'
                }
              />
              {draft.mode === 'override' && draft.originalHasSecret && (
                <p className="text-[11px] text-text-tertiary">
                  Leave blank to keep the file action&apos;s secret, or check &quot;Clear saved
                  secret&quot; to remove it.
                </p>
              )}
            </div>

            <div className="flex justify-end gap-2 pt-1">
              <Button type="button" variant="ghost" size="sm" onClick={closeEditor} disabled={saving}>
                Cancel
              </Button>
              <Button type="submit" size="sm" disabled={saving}>
                {saving && <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />}
                {draft.mode === 'override' ? 'Save DB override' : 'Save action'}
              </Button>
            </div>
          </form>
        )}

        {loading && actions === null ? (
          <p className="text-xs text-text-tertiary">Loading custom actions…</p>
        ) : actions !== null && list.length === 0 ? (
          <p className="text-sm text-text-tertiary">No custom actions configured.</p>
        ) : (
          <ul
            aria-label="Configured custom actions"
            className="divide-y divide-border-muted border-t border-border-muted"
          >
            {list.map((action) => {
              const whenSummary = formatWhenSummary(action.when)
              return (
                <li key={action.id} className="space-y-1.5 py-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="mr-auto flex flex-wrap items-center gap-2">
                      <span className="text-sm font-medium text-text-primary">{action.label}</span>
                      <span className="font-mono text-xs text-text-tertiary">{action.id}</span>
                      <Badge variant={action.scope === 'failure' ? 'default' : 'purple'}>
                        {action.scope}
                      </Badge>
                      <Badge variant="outline">{action.min_role}</Badge>
                      <Badge variant={action.source === 'db' ? 'success' : 'outline'}>
                        {action.source === 'db' ? 'DB' : 'File'}
                      </Badge>
                      {action.has_secret && (
                        <Badge variant="warning" className="gap-1">
                          <Lock className="h-3 w-3" />
                          Secret set
                        </Badge>
                      )}
                    </div>
                    <div className="flex items-center gap-1.5">
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={saving || deleting}
                        onClick={() => openEdit(action)}
                        aria-label={
                          action.source === 'db'
                            ? `Edit ${action.id}`
                            : `Override ${action.id} in DB`
                        }
                      >
                        <Pencil className="mr-1 h-3 w-3" />
                        {action.source === 'db' ? 'Edit' : 'Override in DB'}
                      </Button>
                      {action.source === 'db' && (
                        <Button
                          type="button"
                          variant="outline"
                          size="sm"
                          disabled={saving || deleting}
                          onClick={() => {
                            setDeleteError(null)
                            setDeleteTarget(action)
                          }}
                          aria-label={`Delete ${action.id}`}
                        >
                          <Trash2 className="mr-1 h-3 w-3" />
                          Delete
                        </Button>
                      )}
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-text-tertiary">
                    <span className="font-mono text-text-secondary break-all">{action.url}</span>
                    <span>{action.timeout}s timeout</span>
                    {action.inputs.length > 0 && (
                      <span>
                        {action.inputs.length} {action.inputs.length === 1 ? 'input' : 'inputs'}
                      </span>
                    )}
                    {action.forward_caller_tokens.length > 0 && (
                      <span className="inline-flex flex-wrap items-center gap-1">
                        <span>Tokens:</span>
                        {action.forward_caller_tokens.map((tok) => (
                          <Badge key={tok} variant="outline" className="px-1.5 py-0 text-[11px]">
                            {TOKEN_LABELS[tok]}
                          </Badge>
                        ))}
                      </span>
                    )}
                  </div>

                  {action.description && (
                    <p className="text-xs text-text-tertiary">{action.description}</p>
                  )}
                  {whenSummary && (
                    <p className="font-mono text-[11px] text-text-tertiary">
                      when: {whenSummary}
                    </p>
                  )}
                </li>
              )
            })}
          </ul>
        )}
      </CardContent>

      <ConfirmDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && !deleting) {
            setDeleteTarget(null)
            setDeleteError(null)
          }
        }}
        title="Delete custom action"
        description={
          deleteTarget
            ? `Delete DB custom action "${deleteTarget.label}" (${deleteTarget.id})? If an action with this ID also exists in the custom actions file, the file definition will become active again.`
            : ''
        }
        confirmLabel="Delete"
        variant="destructive"
        loading={deleting}
        error={deleteError}
        onConfirm={() => void handleConfirmDelete()}
      />
    </Card>
  )
}
