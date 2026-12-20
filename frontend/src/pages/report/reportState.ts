import { createContext, useContext, useMemo, type Dispatch } from 'react'
import { reviewKey } from '@/lib/reviewKey'
import { collectProviderIds, extractOriginalProviderIds, useProviderLabels } from '@/lib/providerCatalog'
import type { CustomActionLink, JobCustomActionsResponse } from '@/lib/api'
import type { SelectedGroup } from './failureUpdates'
import { reconcileSelection, scopeKey } from './failureUpdates'
import type { AnalysisResult, Capabilities, ChildJobAnalysis, ExporterInfo, FailureAnalysis, Comment, ReviewState, CommentsAndReviews, CommentEnrichment, AiModel, TrackedInEntry, PreviousAnalysis, JobMetadata, WaiverConfig } from '@/types'

export interface ReportState {
  result: AnalysisResult | null
  metadata: JobMetadata | null
  childMetadata: Record<string, JobMetadata>
  waiver: WaiverConfig | null
  graftEstimatedTokensSaved: number
  createdAt: string
  completedAt: string
  analysisStartedAt: string
  comments: Comment[]
  reviews: Record<string, ReviewState>
  enrichments: Record<string, CommentEnrichment[]>
  classifications: Record<string, string>
  /** Tracked-in links keyed by composite key (reviewKey format). */
  trackedIn: Record<string, TrackedInEntry[]>
  /** Matching admin-defined custom actions and attached links for this job. */
  customActions: JobCustomActionsResponse | null
  /** Selected failure groups for bulk updates, keyed by `scopeKey(group, group.id)`
   *  — scope-qualified, because two scopes can hold the same group id. */
  selection: Record<string, SelectedGroup>
  capabilities: Capabilities | null
  capabilitiesLoaded: boolean
  githubIssuesEnabled: boolean
  jiraIssuesEnabled: boolean
  reportportalProject: string
  reportportalAvailable: boolean
  datadogAvailable: boolean
  /** Escape hatches allowing pushes of jobs with unreviewed failures
   *  (RP_ALLOW_UNREVIEWED_PUSH / DD_ALLOW_UNREVIEWED_PUSH server settings). */
  rpAllowUnreviewedPush: boolean
  ddAllowUnreviewedPush: boolean
  /** Exporters advertised by the result's capabilities (e.g. greenwave). */
  exporters: ExporterInfo[]
  serverJiraProjectKey: string
  aiModels: Record<string, AiModel[]>
  loading: boolean
  error: string
  /** Number of comment editors with non-empty text (pauses comment polling when > 0). */
  commentDraftCount: number
  reAnalyzeOpen: boolean
  /** Incremented on every optimistic local mutation (ADD_COMMENT, REMOVE_COMMENT, SET_REVIEW)
   *  so that in-flight poll responses can detect stale data and skip overwriting. */
  localMutationRev: number
  /** Original job ID when this is a re-analysis. */
  reanalyzedFromJobId: string
  /** Display name of the original job. */
  originJobName: string
  /** Most recent re-analysis job ID when this job was re-analyzed. */
  reanalyzedToJobId: string
}

export type ReportAction =
  | { type: 'SET_RESULT'; payload: { result: AnalysisResult; metadata?: JobMetadata | null; childMetadata?: Record<string, JobMetadata>; waiver?: WaiverConfig | null; createdAt: string; completedAt: string; analysisStartedAt: string; graftEstimatedTokensSaved?: number; reanalyzedFromJobId?: string; originJobName?: string; reanalyzedToJobIds?: string[] } }
  | { type: 'SET_COMMENTS_AND_REVIEWS'; payload: CommentsAndReviews }
  | { type: 'ADD_COMMENT'; payload: Comment }
  | { type: 'REMOVE_COMMENT'; payload: number }
  | { type: 'SET_REVIEW'; payload: { key: string; state: ReviewState } }
  | { type: 'SET_CAPABILITIES'; payload: Capabilities | null }
  | { type: 'SET_GITHUB_ISSUES_ENABLED'; payload: boolean }
  | { type: 'SET_JIRA_ISSUES_ENABLED'; payload: boolean }
  | { type: 'SET_REPORTPORTAL_PROJECT'; payload: string }
  | { type: 'SET_REPORTPORTAL_AVAILABLE'; payload: boolean }
  | { type: 'SET_DATADOG_AVAILABLE'; payload: boolean }
  | { type: 'SET_EXPORTER_ALLOW_UNREVIEWED'; payload: { reportportal: boolean; datadog: boolean } }
  | { type: 'SET_EXPORTERS'; payload: ExporterInfo[] }
  | { type: 'SET_SERVER_JIRA_PROJECT_KEY'; payload: string }
  | { type: 'SET_AI_MODELS'; payload: Record<string, AiModel[]> }
  | { type: 'SET_ENRICHMENTS'; payload: Record<string, CommentEnrichment[]> }
  | { type: 'SET_TRACKED_IN'; payload: Record<string, TrackedInEntry[]> }
  | { type: 'SET_TRACKED_IN_ENTRY'; payload: { testName: string; entry: TrackedInEntry } }
  | { type: 'SET_CUSTOM_ACTIONS'; payload: JobCustomActionsResponse | null }
  | {
      type: 'MERGE_CUSTOM_ACTION_LINKS'
      payload: { scope: 'job' | 'failure'; key?: string; links: CustomActionLink[] }
    }
  | { type: 'TOGGLE_GROUP_SELECTION'; payload: SelectedGroup }
  | { type: 'SET_GROUP_SELECTION'; payload: { groups: SelectedGroup[]; selected: boolean } }
  | { type: 'CLEAR_SELECTION' }
  | { type: 'REPLACE_SELECTION'; payload: Record<string, SelectedGroup> }
  | { type: 'SET_CLASSIFICATIONS'; payload: Record<string, string> }
  | { type: 'SET_LOADING'; payload: boolean }
  | { type: 'SET_ERROR'; payload: string }
  | { type: 'INCREMENT_DRAFT_COUNT' }
  | { type: 'DECREMENT_DRAFT_COUNT' }
  | { type: 'SET_RE_ANALYZE_OPEN'; payload: boolean }
  | {
      type: 'OVERRIDE_CLASSIFICATION'
      payload: {
        testName: string
        testNames?: string[]
        classification: string
        childJobName?: string
        childBuildNumber?: number
      }
    }
  | {
      type: 'OVERRIDE_PATTERN'
      payload: {
        testName: string
        testNames?: string[]
        pattern: string
        childJobName?: string
        childBuildNumber?: number
      }
    }

export const initialState: ReportState = {
  result: null,
  metadata: null,
  childMetadata: {},
  waiver: null,
  graftEstimatedTokensSaved: 0,
  createdAt: '',
  completedAt: '',
  analysisStartedAt: '',
  comments: [],
  reviews: {},
  enrichments: {},
  classifications: {},
  trackedIn: {},
  customActions: null,
  selection: {},
  capabilities: null,
  capabilitiesLoaded: false,
  githubIssuesEnabled: false,
  jiraIssuesEnabled: false,
  reportportalProject: '',
  reportportalAvailable: false,
  datadogAvailable: false,
  rpAllowUnreviewedPush: false,
  ddAllowUnreviewedPush: false,
  exporters: [],
  serverJiraProjectKey: '',
  aiModels: {},
  loading: true,
  error: '',
  commentDraftCount: 0,
  reAnalyzeOpen: false,
  localMutationRev: 0,
  reanalyzedFromJobId: '',
  originJobName: '',
  reanalyzedToJobId: '',
}

/**
 * Shared traversal helper for applying an override (classification or pattern)
 * to matching failures in the result tree.
 */
function applyOverrideToResult(
  result: AnalysisResult,
  payload: { names: string[]; childJobName?: string; childBuildNumber?: number },
  patchFn: (f: FailureAnalysis) => FailureAnalysis,
): AnalysisResult {
  const { names, childJobName, childBuildNumber } = payload
  const nameSet = new Set(names)
  const normalizedChildBuildNumber = childJobName ? (childBuildNumber ?? 0) : childBuildNumber
  const isWildcard = normalizedChildBuildNumber === 0
  const isChildMatch = (c: { job_name: string; build_number: number }) =>
    !!childJobName && c.job_name === childJobName && (isWildcard || c.build_number === normalizedChildBuildNumber)
  const patchFailures = (fs: FailureAnalysis[]) =>
    (fs ?? []).map((f) => nameSet.has(f.test_name) ? patchFn(f) : f)
  const patchChildren = (cs: ChildJobAnalysis[]): ChildJobAnalysis[] =>
    (cs ?? []).map((c) =>
      isChildMatch(c)
        ? { ...c, failures: patchFailures(c.failures), failed_children: patchChildren(c.failed_children) }
        : { ...c, failed_children: patchChildren(c.failed_children) },
    )
  return {
    ...result,
    failures: childJobName ? result.failures : patchFailures(result.failures),
    child_job_analyses: childJobName ? patchChildren(result.child_job_analyses) : result.child_job_analyses,
  }
}

export function reportReducer(state: ReportState, action: ReportAction): ReportState {
  switch (action.type) {
    case 'SET_RESULT': {
      // The selection survives background SSE refreshes (progress, usage, abort)
      // for the same job, reconciled against the refreshed result so removed or
      // regrouped failures cannot linger in the bulk bar or feed dead test names
      // to a mutation. Switching to a different job_id resets selection.
      const sameJob = !state.result?.job_id || !action.payload.result.job_id || state.result.job_id === action.payload.result.job_id
      return { ...state, result: action.payload.result, metadata: action.payload.metadata ?? null, childMetadata: action.payload.childMetadata ?? {}, waiver: action.payload.waiver ?? action.payload.result.waiver ?? null, selection: sameJob ? reconcileSelection(action.payload.result, state.selection) : {}, customActions: sameJob ? state.customActions : null, graftEstimatedTokensSaved: action.payload.graftEstimatedTokensSaved ?? 0, createdAt: action.payload.createdAt, completedAt: action.payload.completedAt, analysisStartedAt: action.payload.analysisStartedAt, reanalyzedFromJobId: action.payload.reanalyzedFromJobId ?? '', originJobName: action.payload.originJobName ?? '', reanalyzedToJobId: action.payload.reanalyzedToJobIds?.at(-1) ?? '', loading: false, error: '' }
    }
    case 'SET_COMMENTS_AND_REVIEWS':
      return { ...state, comments: action.payload.comments, reviews: action.payload.reviews }
    case 'ADD_COMMENT':
      return { ...state, comments: [...state.comments, action.payload], localMutationRev: state.localMutationRev + 1 }
    case 'REMOVE_COMMENT':
      return { ...state, comments: state.comments.filter((c) => c.id !== action.payload), localMutationRev: state.localMutationRev + 1 }
    case 'SET_REVIEW':
      return { ...state, reviews: { ...state.reviews, [action.payload.key]: action.payload.state }, localMutationRev: state.localMutationRev + 1 }
    case 'SET_CAPABILITIES':
      return { ...state, capabilities: action.payload, capabilitiesLoaded: true }
    case 'SET_GITHUB_ISSUES_ENABLED':
      return { ...state, githubIssuesEnabled: action.payload }
    case 'SET_JIRA_ISSUES_ENABLED':
      return { ...state, jiraIssuesEnabled: action.payload }
    case 'SET_REPORTPORTAL_PROJECT':
      return { ...state, reportportalProject: action.payload }
    case 'SET_REPORTPORTAL_AVAILABLE':
      return { ...state, reportportalAvailable: action.payload }
    case 'SET_DATADOG_AVAILABLE':
      return { ...state, datadogAvailable: action.payload }
    case 'SET_EXPORTER_ALLOW_UNREVIEWED':
      return { ...state, rpAllowUnreviewedPush: action.payload.reportportal, ddAllowUnreviewedPush: action.payload.datadog }
    case 'SET_EXPORTERS':
      return { ...state, exporters: action.payload }
    case 'SET_SERVER_JIRA_PROJECT_KEY':
      return { ...state, serverJiraProjectKey: action.payload }
    case 'SET_AI_MODELS':
      return { ...state, aiModels: action.payload }
    case 'SET_ENRICHMENTS':
      return { ...state, enrichments: action.payload }
    case 'SET_TRACKED_IN':
      return { ...state, trackedIn: action.payload }
    case 'SET_TRACKED_IN_ENTRY':
      return { ...state, trackedIn: { ...state.trackedIn, [action.payload.testName]: [...(state.trackedIn[action.payload.testName] || []), action.payload.entry] } }
    case 'SET_CUSTOM_ACTIONS': {
      if (
        action.payload !== null &&
        state.result?.job_id &&
        action.payload.job_id !== state.result.job_id
      ) {
        return state
      }
      return { ...state, customActions: action.payload }
    }
    case 'MERGE_CUSTOM_ACTION_LINKS': {
      if (!state.customActions || action.payload.links.length === 0) return state
      const mergeList = (existing: CustomActionLink[], incoming: CustomActionLink[]): CustomActionLink[] => {
        const next = [...existing]
        for (const item of incoming) {
          const idx = next.findIndex(
            (e) =>
              (item.id != null && e.id === item.id) ||
              (e.action_id === item.action_id && e.url === item.url),
          )
          if (idx >= 0) next[idx] = item
          else next.push(item)
        }
        return next
      }
      if (action.payload.scope === 'job') {
        return {
          ...state,
          customActions: {
            ...state.customActions,
            links: {
              ...state.customActions.links,
              job: mergeList(state.customActions.links.job, action.payload.links),
            },
          },
        }
      }
      const key = action.payload.key
      if (!key) return state
      return {
        ...state,
        customActions: {
          ...state.customActions,
          links: {
            ...state.customActions.links,
            failures: {
              ...state.customActions.links.failures,
              [key]: mergeList(state.customActions.links.failures[key] ?? [], action.payload.links),
            },
          },
        },
      }
    }
    case 'TOGGLE_GROUP_SELECTION': {
      // Keyed the way every other site keys a record — the card, the section
      // header and `reconcileSelection` all derive it from the same helper, so a
      // toggle always finds the entry its card is rendering.
      const id = scopeKey(action.payload, action.payload.id)
      if (state.selection[id]) {
        const rest = { ...state.selection }
        delete rest[id]
        return { ...state, selection: rest }
      }
      return { ...state, selection: { ...state.selection, [id]: action.payload } }
    }
    case 'SET_GROUP_SELECTION': {
      const next = { ...state.selection }
      for (const g of action.payload.groups) {
        const id = scopeKey(g, g.id)
        if (action.payload.selected) next[id] = g
        else delete next[id]
      }
      return { ...state, selection: next }
    }
    case 'CLEAR_SELECTION':
      return { ...state, selection: {} }
    case 'REPLACE_SELECTION':
      return { ...state, selection: action.payload }
    case 'SET_CLASSIFICATIONS':
      return { ...state, classifications: { ...action.payload, ...state.classifications } }
    case 'SET_LOADING':
      return { ...state, loading: action.payload }
    case 'SET_ERROR':
      return { ...state, error: action.payload, loading: false }
    case 'INCREMENT_DRAFT_COUNT':
      return { ...state, commentDraftCount: state.commentDraftCount + 1 }
    case 'DECREMENT_DRAFT_COUNT':
      return { ...state, commentDraftCount: Math.max(0, state.commentDraftCount - 1) }
    case 'SET_RE_ANALYZE_OPEN':
      return { ...state, reAnalyzeOpen: action.payload }
    case 'OVERRIDE_CLASSIFICATION': {
      if (!state.result) return state
      const { testName, testNames: explicitNames, classification, childJobName, childBuildNumber } = action.payload
      const names = explicitNames ?? [testName]
      // Determine which classification-specific fields to clear based on the new classification
      const clearFields: Partial<Record<'code_fix' | 'product_bug_report', undefined>> =
        classification === 'CODE ISSUE' ? { product_bug_report: undefined }
        : classification === 'PRODUCT BUG' ? { code_fix: undefined }
        : classification === 'INFRASTRUCTURE' ? { code_fix: undefined, product_bug_report: undefined }
        : {}
      const patchFn = (f: FailureAnalysis): FailureAnalysis => ({
        ...f, analysis: { ...f.analysis, classification, ...clearFields },
      })
      const updatedResult = applyOverrideToResult(
        state.result, { names, childJobName, childBuildNumber }, patchFn,
      )
      // Materialize classification entries for review state tracking
      const normalizedChildBuildNumber = childJobName ? (childBuildNumber ?? 0) : childBuildNumber
      const isWildcard = normalizedChildBuildNumber === 0
      const classificationEntries: Record<string, string> = {}
      if (isWildcard && childJobName) {
        const isChildMatch = (c: { job_name: string; build_number: number }) =>
          c.job_name === childJobName
        const walkChildren = (cs: ChildJobAnalysis[]) => {
          for (const c of cs ?? []) {
            if (isChildMatch(c)) {
              for (const name of names) {
                classificationEntries[reviewKey(name, childJobName, c.build_number)] = classification
              }
            }
            walkChildren(c.failed_children)
          }
        }
        walkChildren(state.result.child_job_analyses)
        for (const name of names) {
          classificationEntries[reviewKey(name, childJobName, 0)] = classification
        }
      } else {
        for (const name of names) {
          classificationEntries[reviewKey(name, childJobName, normalizedChildBuildNumber)] = classification
        }
      }
      return {
        ...state,
        result: updatedResult,
        classifications: { ...state.classifications, ...classificationEntries },
      }
    }
    case 'OVERRIDE_PATTERN': {
      if (!state.result) return state
      const { testName: pTestName, testNames: pExplicitNames, pattern, childJobName: pChildJobName, childBuildNumber: pChildBuildNumber } = action.payload
      const pNames = pExplicitNames ?? [pTestName]
      const patchFn = (f: FailureAnalysis): FailureAnalysis => ({
        ...f, analysis: { ...f.analysis, pattern },
      })
      const updatedResult = applyOverrideToResult(
        state.result, { names: pNames, childJobName: pChildJobName, childBuildNumber: pChildBuildNumber }, patchFn,
      )
      return { ...state, result: updatedResult }
    }
    default:
      return state
  }
}


/** Whether a named exporter is present and enabled in the capabilities list.
 *  `exporters[].enabled` mirrors the server's `_available_exporters()` (which
 *  folds in PUBLIC_BASE_URL and push-content readiness), so a gate on it shows
 *  the control only when a push can actually succeed. */
export function exporterEnabled(exporters: ExporterInfo[], name: string): boolean {
  return exporters.some((e) => e.name === name && e.enabled)
}

export const StateCtx = createContext<ReportState>(initialState)
export const DispatchCtx = createContext<Dispatch<ReportAction>>(() => {})
export const RefreshEnrichmentsCtx = createContext<(jobId: string) => void>(() => {})
export const RefreshCustomActionsCtx = createContext<((jobId: string) => Promise<void>) | null>(null)

export const useReportState = () => useContext(StateCtx)
export const useReportDispatch = () => useContext(DispatchCtx)
export const useRefreshEnrichments = () => useContext(RefreshEnrichmentsCtx)
export const useRefreshCustomActions = () => useContext(RefreshCustomActionsCtx)

function collectFailureProviderIds(failures: readonly FailureAnalysis[] | undefined, out: string[]): void {
  for (const f of failures ?? []) {
    if (f.reanalyzed_with?.ai_provider) out.push(f.reanalyzed_with.ai_provider)
    const prevSingle = f.previous_analysis as PreviousAnalysis | null | undefined
    if (prevSingle?._superseded_by?.ai_provider) out.push(prevSingle._superseded_by.ai_provider)
    for (const prev of f.previous_analyses ?? []) {
      if (prev._superseded_by?.ai_provider) out.push(prev._superseded_by.ai_provider)
    }
    if (f.peer_debate) {
      for (const cfg of f.peer_debate.ai_configs ?? []) {
        if (cfg.ai_provider) out.push(cfg.ai_provider)
      }
      for (const round of f.peer_debate.rounds ?? []) {
        if (round.ai_provider) out.push(round.ai_provider)
      }
    }
  }
}

function collectChildProviderIds(children: readonly ChildJobAnalysis[] | undefined, out: string[]): void {
  for (const child of children ?? []) {
    collectFailureProviderIds(child.failures, out)
    collectChildProviderIds(child.failed_children, out)
  }
}

/**
 * Collect every provider ID referenced anywhere in an analysis report (top-level
 * AI, peer configs, failure re-analysis / superseded history, peer debates, and
 * nested child jobs) so every report surface shares one disambiguation context.
 */
export function collectReportProviderIds(
  result: AnalysisResult | null | undefined,
  extraFailures?: readonly FailureAnalysis[],
): string[] {
  const out: string[] = []
  if (result) {
    if (result.ai_provider) out.push(result.ai_provider)
    if (result.request_params?.ai_provider) out.push(result.request_params.ai_provider)
    for (const cfg of result.request_params?.peer_ai_configs ?? []) {
      if (cfg.ai_provider) out.push(cfg.ai_provider)
    }
    collectFailureProviderIds(result.failures, out)
    collectChildProviderIds(result.child_job_analyses, out)
  }
  collectFailureProviderIds(extraFailures, out)
  return collectProviderIds(out)
}

/**
 * Report-wide provider casing and collision-aware labels derived from the
 * report context's catalog (`aiModels`) plus every provider ID in the report.
 */
export function useReportProviderLabels(extraFailures?: readonly FailureAnalysis[]) {
  const { aiModels, result } = useReportState()
  const originalProviderIds = useMemo(() => extractOriginalProviderIds(aiModels), [aiModels])
  const catalogProviderIds = useMemo(() => Object.keys(aiModels), [aiModels])
  const reportProviderIds = useMemo(
    () => collectReportProviderIds(result, extraFailures),
    [result, extraFailures],
  )
  const providerLabels = useProviderLabels(catalogProviderIds, reportProviderIds, originalProviderIds)
  return { originalProviderIds, catalogProviderIds, providerLabels }
}
