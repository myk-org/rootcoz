import { Children, cloneElement, isValidElement, useCallback, useEffect, useMemo, useRef, useState, type ReactElement, type ReactNode } from 'react'
import { api, extractApiDetail } from '@/lib/api'
import { isSafeHref } from '@/lib/autoLink'
import { buildRepoOptions, issueUrlMatchesRepoUrl, type RepoEntry } from '@/lib/repoOptions'
import { createIssueFailureMessage, createOutcomeUnknown } from '@/lib/issueCreateError'
import { IssueCreateError } from '@/components/shared/IssueCreateError'
import { useSubmitGuard } from '@/lib/useSubmitGuard'
import { reviewKey } from '@/lib/reviewKey'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { Select, SelectTrigger, SelectValue, SelectContent, SelectItem } from '@/components/ui/select'
import { Popover, PopoverAnchor, PopoverContent } from '@/components/ui/popover'
import { LoadingSpinner } from '@/components/shared/LoadingSpinner'
import { TokenRequiredBanner } from '@/components/shared/TokenRequiredBanner'
import { AttachmentPicker, IssueAttachmentDeliverySummary } from '@/components/shared/AttachmentPicker'
import {
  attachmentPickerPropsFromCapability,
  filesToAttachmentPayload,
  useCapabilities,
} from '@/lib/attachments'
import { CheckCircle2, ExternalLink, AlertTriangle } from 'lucide-react'
import type {
  Capabilities,
  PreviewIssueResponse,
  CreateIssueResponse,
  IssueAttachmentSummary,
  IssueAttachmentUpload,
  SimilarIssue,
  CommentsAndReviews,
  TrackedInEntry,
} from '@/types'
import { useUserTokenPresence } from '@/lib/useUserTokens'
import { useReportDispatch, useRefreshEnrichments, useReportState } from '@/pages/report/reportState'
import { useDefaultAiSelection } from '@/lib/providerCatalog'
import { DefaultAiPicker } from '@/components/shared/DefaultAiPicker'
import { IssueMatchList } from './IssueMatchList'
import { useAuth } from '@/lib/auth'

export type BugTarget = 'github' | 'gitlab' | 'jira'
type Phase = 'idle' | 'loading-prompt' | 'prompt' | 'loading' | 'preview' | 'creating' | 'success' | 'error'

const TARGET_CONFIG: Record<BugTarget, {
  previewPath: string
  createPath: string
  label: string
  provider: 'GitHub' | 'GitLab' | 'Jira'
  attachmentSurface: 'report_github' | 'report_gitlab' | 'report_jira'
}> = {
  github: {
    previewPath: 'preview-github-issue',
    createPath: 'create-github-issue',
    label: 'GitHub Issue',
    provider: 'GitHub',
    attachmentSurface: 'report_github',
  },
  gitlab: {
    previewPath: 'preview-gitlab-issue',
    createPath: 'create-gitlab-issue',
    label: 'GitLab Issue',
    provider: 'GitLab',
    attachmentSurface: 'report_gitlab',
  },
  jira: {
    previewPath: 'preview-jira-bug',
    createPath: 'create-jira-bug',
    label: 'Jira Ticket',
    provider: 'Jira',
    attachmentSurface: 'report_jira',
  },
}

type JiraProject = { key: string; name: string }
type JiraSecurityLevel = { id: string; name: string; description: string }

const EMPTY_PROJECTS: JiraProject[] = []
const EMPTY_SECURITY_LEVELS: JiraSecurityLevel[] = []
const DEFAULT_REPO_SENTINEL = '__default__'



interface BugCreationDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  jobId: string
  testName: string
  target: BugTarget
  childJobName?: string
  childBuildNumber?: number
  includeLinks?: boolean
  availableRepos?: RepoEntry[]
  defaultRepoMatched?: boolean
  defaultProjectKey?: string
  capabilities?: Capabilities | null
  /** Called after a bug issue is successfully created (with the issue URL). */
  onIssueCreated?: (url: string) => void
}

export function BugCreationDialog({
  open,
  onOpenChange,
  jobId,
  testName,
  target,
  childJobName,
  childBuildNumber,
  includeLinks = false,
  availableRepos,
  defaultRepoMatched = true,
  defaultProjectKey,
  capabilities,
  onIssueCreated,
}: BugCreationDialogProps) {
  const dispatch = useReportDispatch()
  const refreshEnrichments = useRefreshEnrichments()
  const { capabilities: reportCapabilities, capabilitiesLoaded } = useReportState()
  const { username } = useAuth()
  // Empty = server default (resolved server-side). Scoped to this dialog instance only.
  const selection = useDefaultAiSelection(open)
  const { aiProvider, aiModel, resetAiPair, aiUnavailable } = selection
  const [phase, setPhase] = useState<Phase>('idle')
  // The issue prompt belongs to the dialog session (open + job) that requested
  // it; keying it means a stale prompt is never carried into another job.
  const promptKey = `${open}|${jobId}`
  const [promptState, setPromptState] = useState<{ key: string; prompt: string } | null>(null)
  const issuePrompt = promptState?.key === promptKey ? promptState.prompt : ''
  // While the prompt request is still in flight the dialog shows the loading
  // phase; once it settles the stored phase takes over. Deriving it keeps the
  // "set loading, then fetch" step out of the effect body.
  const promptPhase: Phase = open && phase === 'idle' && promptState?.key !== promptKey ? 'loading-prompt' : phase
  const [title, setTitle] = useState('')
  const [body, setBody] = useState('')
  const [similar, setSimilar] = useState<SimilarIssue[]>([])
  const [duplicatesUnchecked, setDuplicatesUnchecked] = useState(false)
  const [createdUrl, setCreatedUrl] = useState('')
  const [attachments, setAttachments] = useState<File[]>([])
  const [attachmentSummary, setAttachmentSummary] = useState<IssueAttachmentSummary | null>(null)
  const [errorMsg, setErrorMsg] = useState('')
  // A failed create returns to the preview with the generated issue intact, so the
  // same title/body/type can be retried without regenerating it.
  const [createError, setCreateError] = useState('')
  // True when the failed attempt could not prove that nothing was filed: a 5xx,
  // a timeout or a lost response may have created the issue, so retrying can
  // duplicate it. Only a 4xx refusal is the server saying it filed nothing.
  const [createMaybeFiled, setCreateMaybeFiled] = useState(false)
  const guardSubmit = useSubmitGuard()
  const repoOptions = useMemo(() => buildRepoOptions(availableRepos), [availableRepos])
  const [selectedRepoKey, setSelectedRepoKey] = useState('')
  const selectedRepoOption = defaultRepoMatched
    ? (repoOptions.find((r) => r.value === selectedRepoKey) ?? repoOptions[0])
    : repoOptions.find((r) => r.value === selectedRepoKey)
  const [jiraProjectKey, setJiraProjectKey] = useState(defaultProjectKey || '')
  const [confirmedProjectKey, setConfirmedProjectKey] = useState(defaultProjectKey || '')
  // Project search results belong to the query they were fetched for.
  const [projectSearch, setProjectSearch] = useState<{ query: string; projects: JiraProject[] } | null>(null)
  const jiraProjects = projectSearch?.query === jiraProjectKey ? projectSearch.projects : EMPTY_PROJECTS
  const [jiraSecurityLevel, setJiraSecurityLevel] = useState('')
  const [showProjectDropdown, setShowProjectDropdown] = useState(false)
  const [showSecurityDropdown, setShowSecurityDropdown] = useState(false)
  // Security levels belong to the open dialog + target + confirmed project.
  const securityLevelsKey = `${open}|${target}|${confirmedProjectKey}`
  const [securityLevelResult, setSecurityLevelResult] = useState<{ key: string; levels: JiraSecurityLevel[] } | null>(null)
  const securityLevels = securityLevelResult?.key === securityLevelsKey ? securityLevelResult.levels : EMPTY_SECURITY_LEVELS
  const [jiraIssueType, setJiraIssueType] = useState('Bug')
  const [customIssueType, setCustomIssueType] = useState('')

  const JIRA_ISSUE_TYPES = ['Bug', 'Task', 'Story', 'Epic', 'Sub-task']


  const { previewPath, createPath, label, provider, attachmentSurface } = TARGET_CONFIG[target]
  const isGitTarget = target === 'github' || target === 'gitlab'
  // "Can I file?" is the account's stored state at the moment the dialog opens —
  // the browser holds no tracker token to read.
  const tokenPresence = useUserTokenPresence(open)
  const hasToken = tokenPresence[target]
  const tokenMissing = tokenPresence.loaded && !hasToken
  const capabilityState = useCapabilities(
    open,
    capabilities !== undefined
      ? { loaded: true, capabilities }
      : { loaded: capabilitiesLoaded, capabilities: reportCapabilities },
  )
  const pickerProps = attachmentPickerPropsFromCapability(
    capabilityState.capabilities,
    capabilityState.loaded,
    attachmentSurface,
  )
  const uncertainAttachmentLock = createMaybeFiled && attachments.length > 0
  const previewAbortRef = useRef<AbortController | null>(null)
  const previewRequestIdRef = useRef(0)

  const abortPreview = useCallback(() => {
    previewRequestIdRef.current += 1
    previewAbortRef.current?.abort()
    previewAbortRef.current = null
  }, [])

  useEffect(() => {
    if (!open) return
    return () => {
      abortPreview()
      setPhase((prev) => (prev === 'loading' ? 'idle' : prev))
      setAttachments((prev) => (prev.length > 0 ? [] : prev))
      setAttachmentSummary(null)
      resetAiPair()
    }
  }, [open, abortPreview, resetAiPair])

  useEffect(() => {
    if (!open) return
    return () => {
      setSelectedRepoKey('')
      setDuplicatesUnchecked(false)
    }
  }, [open, target])

  function getTrackerChoices() {
    return {
      ...(target === 'github' && selectedRepoOption ? { github_repo_url: selectedRepoOption.url } : {}),
      ...(target === 'gitlab' && selectedRepoOption ? { gitlab_repo_url: selectedRepoOption.url } : {}),
      ...(target === 'jira' && jiraProjectKey ? { jira_project_key: jiraProjectKey } : {}),
      ...(target === 'jira' && jiraSecurityLevel ? { jira_security_level: jiraSecurityLevel } : {}),
      ...(target === 'jira' ? { jira_issue_type: jiraIssueType === '__custom__' ? customIssueType : jiraIssueType } : {}),
    }
  }

  // Debounced Jira project search
  useEffect(() => {
    let ignore = false
    if (!open || target !== 'jira') return
    // Below the 2-character minimum there is nothing to search for; the keyed
    // `jiraProjects` lookup already yields an empty list for such a query.
    if (jiraProjectKey.length < 2) return
    const timer = setTimeout(() => {
      api.post<JiraProject[]>('/api/jira-projects', {
        query: jiraProjectKey,
      })
        .then((data) => { if (!ignore) setProjectSearch({ query: jiraProjectKey, projects: data }) })
        .catch((err) => console.warn('Failed to fetch Jira projects:', err))
    }, 300)
    return () => { ignore = true; clearTimeout(timer) }
  }, [open, target, jiraProjectKey])

  // Fetch security levels only after user confirms a project selection
  useEffect(() => {
    let ignore = false
    if (!open || target !== 'jira' || !confirmedProjectKey) return
    api.post<JiraSecurityLevel[]>('/api/jira-security-levels', {
      project_key: confirmedProjectKey,
    })
      .then((data) => { if (!ignore) setSecurityLevelResult({ key: securityLevelsKey, levels: data }) })
      .catch((err) => console.warn('Failed to fetch security levels:', err))
    return () => { ignore = true }
  }, [open, target, confirmedProjectKey, securityLevelsKey])

  // Fetch default issue prompt when dialog opens
  useEffect(() => {
    if (!open || phase !== 'idle') return
    let ignore = false
    const controller = new AbortController()
    api
      .get<{ prompt?: string; issue_prompt?: string }>(`/results/${jobId}/issue-prompt`, { signal: controller.signal })
      .then((res) => {
        if (ignore) return
        setPromptState({ key: promptKey, prompt: res.issue_prompt ?? res.prompt ?? '' })
        setPhase('prompt')
      })
      .catch(() => {
        if (ignore) return
        setPromptState({ key: promptKey, prompt: '' })
        setPhase('prompt')
      })
    return () => {
      ignore = true
      controller.abort()
    }
  }, [open, jobId, phase, promptKey])

  function handleContinueFromPrompt() {
    if (aiUnavailable) return
    abortPreview()
    const requestId = previewRequestIdRef.current
    const controller = new AbortController()
    previewAbortRef.current = controller
    setDuplicatesUnchecked(false)
    setPhase('loading')
    api
      .post<PreviewIssueResponse>(`/results/${jobId}/${previewPath}`, {
        test_name: testName,
        include_links: includeLinks,
        ai_provider: aiProvider,
        ai_model: aiModel,
        child_job_name: childJobName ?? '',
        child_build_number: childBuildNumber ?? 0,
        issue_prompt: issuePrompt,
        ...getTrackerChoices(),
      }, { signal: controller.signal })
      .then((res) => {
        if (previewRequestIdRef.current !== requestId) return
        previewAbortRef.current = null
        setTitle(res.title)
        setBody(res.body)
        setSimilar(res.similar_issues ?? [])
        setDuplicatesUnchecked(false)
        setPhase('preview')
      })
      .catch((err) => {
        if (previewRequestIdRef.current !== requestId || controller.signal.aborted) return
        previewAbortRef.current = null
        setErrorMsg(extractApiDetail(err) ?? (err instanceof Error ? err.message : 'Preview failed'))
        setPhase('error')
      })
  }

  async function handleCreate() {
    await guardSubmit(async () => {
      setCreateError('')
      setCreateMaybeFiled(false)
      setPhase('creating')

      let encodedAttachments: IssueAttachmentUpload[] = []
      if (attachments.length > 0) {
        try {
          encodedAttachments = await filesToAttachmentPayload(attachments, pickerProps)
        } catch (err) {
          setCreateError(err instanceof Error ? err.message : 'Failed to read selected attachment.')
          setCreateMaybeFiled(false)
          setPhase('preview')
          return
        }
      }

      // Snapshot the tracker links that already exist so a failure can be told
      // apart from "nothing was filed" before the retry button offers a resubmit.
      const linksBefore = await trackerLinkIds()
      try {
        const res = await api.post<CreateIssueResponse>(`/results/${jobId}/${createPath}`, {
          test_name: testName,
          title,
          body,
          child_job_name: childJobName ?? '',
          child_build_number: childBuildNumber ?? 0,
          ...getTrackerChoices(),
          ...(encodedAttachments.length > 0 ? { attachments: encodedAttachments } : {}),
        })
        markCreated(res.url, res.attachments ?? null)
      } catch (err) {
        const outcomeUnknown = createOutcomeUnknown(err)
        // A lost response or an intermediary error is not proof that nothing was
        // filed: the server writes the tracked-in link in the same request. Adopt
        // a link that appeared meanwhile instead of resubmitting into a duplicate.
        // Never adopt on a definitive refusal (!outcomeUnknown) or without a snapshot.
        const filedUrl = outcomeUnknown && linksBefore ? await newTrackerLinkUrl(linksBefore) : null
        if (filedUrl) {
          markCreated(filedUrl, null)
          return
        }
        setCreateError(createIssueFailureMessage(err))
        // What the server said decides: its own "was not filed" refusal is not
        // an unknown outcome, so the dialog must not contradict it.
        setCreateMaybeFiled(outcomeUnknown)
        setPhase('preview')
      }
    })
  }

  function markCreated(url: string, summary: IssueAttachmentSummary | null) {
    setCreatedUrl(url)
    setAttachmentSummary(summary)
    setAttachments([])
    setPhase('success')
    onIssueCreated?.(url)

    // After creation, refresh comments to get the server-added comment
    api.get<CommentsAndReviews>(`/results/${jobId}/comments`)
      .then((commentsRes) => dispatch({ type: 'SET_COMMENTS_AND_REVIEWS', payload: commentsRes }))
      .catch(() => {})

    // Also refresh enrichments for the link badges
    refreshEnrichments(jobId)
  }

  /** Ids of this failure's tracked-in links, or null when they cannot be read. */
  async function trackerLinkIds(): Promise<Set<number> | null> {
    try {
      return new Set((await failureLinks()).map((link) => link.id))
    } catch {
      return null
    }
  }

  /** The link a create added while it was reporting a failure, if there is one. */
  async function newTrackerLinkUrl(before: Set<number>): Promise<string | null> {
    try {
      const targetRepoUrl = isGitTarget ? selectedRepoOption?.url : undefined
      return (await failureLinks()).find((link) =>
        !before.has(link.id) &&
        (!targetRepoUrl || issueUrlMatchesRepoUrl(link.tracked_in_url, targetRepoUrl)),
      )?.tracked_in_url ?? null
    } catch {
      // Cannot tell — the retry stays available rather than claiming success.
      return null
    }
  }

  /** This failure's links this user filed: another test's link — or another
   *  user's issue for this failure — appearing while our POST failed is not
   *  ours to report as a success. An empty username matches nothing, so the
   *  retry stays available. */
  async function failureLinks(): Promise<TrackedInEntry[]> {
    const res = await api.get<{ tracked_in: Record<string, TrackedInEntry[]> }>(`/results/${jobId}/tracked-in`)
    const scoped = res.tracked_in?.[reviewKey(testName, childJobName, childBuildNumber)] ?? []
    return scoped.filter((link) => link.tracked_in_type === target && link.tracked_in_by === username)
  }

  const isBusy = promptPhase === 'prompt' || promptPhase === 'preview' || promptPhase === 'creating'

  function resetState() {
    setPhase('idle')
    setPromptState(null)
    setTitle('')
    setBody('')
    setSimilar([])
    setDuplicatesUnchecked(false)
    setCreatedUrl('')
    setAttachments([])
    setAttachmentSummary(null)
    setErrorMsg('')
    setCreateError('')
    setCreateMaybeFiled(false)
    setSelectedRepoKey('')
    setJiraProjectKey(defaultProjectKey || '')
    setConfirmedProjectKey(defaultProjectKey || '')
    setProjectSearch(null)
    setJiraSecurityLevel('')
    setSecurityLevelResult(null)
    setShowProjectDropdown(false)
    setShowSecurityDropdown(false)
    setJiraIssueType('Bug')
    setCustomIssueType('')
    resetAiPair()
  }

  function handleCancel() {
    abortPreview()
    onOpenChange(false)
    resetState()
  }

  function handleClose(nextOpen: boolean) {
    if (nextOpen || isBusy) return
    handleCancel()
  }

  const selectedRepoValue = selectedRepoOption?.value ?? (defaultRepoMatched ? '' : DEFAULT_REPO_SENTINEL)

  function handleRepoChange(value: string) {
    if (createMaybeFiled || value === selectedRepoValue) return
    setSelectedRepoKey(value === DEFAULT_REPO_SENTINEL ? '' : value)
    if (promptPhase === 'preview') {
      setSimilar([])
      setDuplicatesUnchecked(true)
      setCreateError('')
    }
  }

  const repoPicker = isGitTarget && (defaultRepoMatched ? repoOptions.length > 1 : repoOptions.length > 0) ? (
    <div className="space-y-2">
      <label htmlFor="bug-repo" className="text-xs font-display uppercase tracking-widest text-text-tertiary">Repository</label>
      <Select value={selectedRepoValue} onValueChange={handleRepoChange} disabled={createMaybeFiled}>
        <SelectTrigger id="bug-repo">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {!defaultRepoMatched && (
            <SelectItem value={DEFAULT_REPO_SENTINEL}>Default (server / job)</SelectItem>
          )}
          {repoOptions.map((r) => (
            <SelectItem key={r.value} value={r.value}>{r.label}</SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  ) : null

  return (
    <Dialog open={open} onOpenChange={handleClose}>
      <DialogContent hideCloseButton={isBusy} className="max-w-4xl max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{promptPhase === 'success' ? `${label} Created` : `Create ${label}`}</DialogTitle>
          {promptPhase === 'preview' && <DialogDescription>Review and edit before creating.</DialogDescription>}
        </DialogHeader>

        {/* Loading prompt */}
        {promptPhase === 'loading-prompt' && (
          <div className="flex flex-col items-center gap-4 py-8">
            <LoadingSpinner size="lg" />
            <p className="text-sm text-text-secondary">Loading issue prompt...</p>
          </div>
        )}

        {/* Prompt */}
        {promptPhase === 'prompt' && (
          <div className="space-y-4">
            <DefaultAiPicker selection={selection} />
            {repoPicker}
            <div className="space-y-2">
              <label htmlFor="bug-issue-prompt" className="text-xs font-display uppercase tracking-widest text-text-tertiary">Issue Prompt</label>
              <p className="text-xs text-text-tertiary">Customize the prompt used to generate the issue title and body. Edit or leave as-is, then continue.</p>
              <Textarea
                id="bug-issue-prompt"
                value={issuePrompt}
                onChange={(e) => setPromptState({ key: promptKey, prompt: e.target.value })}
                rows={20}
                placeholder="Enter a prompt to guide issue generation..."
                className="font-mono text-xs"
              />
            </div>
          </div>
        )}

        {/* Loading */}
        {promptPhase === 'loading' && (
          <div className="flex flex-col items-center gap-4 py-8">
            <LoadingSpinner size="lg" />
            <p className="text-sm text-text-secondary">Generating preview...</p>
          </div>
        )}

        {/* Preview */}
        {promptPhase === 'preview' && (
          <div className="space-y-4">
            {createError && <IssueCreateError message={createError} />}
            {createError && createMaybeFiled && (
              <p role="status" className="text-xs text-signal-amber">
                The server could not confirm this attempt, so the issue may already
                have been filed. Check {label} before you retry — never resubmit blindly,
                as submitting it again could create a duplicate.
                {attachments.length > 0 && ' Selected files remain listed below for inspection.'}
              </p>
            )}
            {repoPicker}
            {target === 'jira' && (
              <div className="space-y-2">
                <label htmlFor="bug-jira-project" className="text-xs font-display uppercase tracking-widest text-text-tertiary">Jira Project</label>
                {/* Shared popover: it flips and caps to the space left on screen,
                    which the hand-rolled absolute menu could not. */}
                <JiraPickerPopover
                  inputId="bug-jira-project"
                  listId="bug-jira-project-options"
                  listLabel="Jira projects"
                  placeholder="Type to search projects..."
                  value={jiraProjectKey}
                  open={showProjectDropdown && jiraProjects.length > 0}
                  onOpenChange={setShowProjectDropdown}
                  onFieldFocus={() => setShowProjectDropdown(true)}
                  onValueChange={(val) => {
                    setJiraProjectKey(val)
                    setShowProjectDropdown(true)
                    if (val !== confirmedProjectKey) {
                      setConfirmedProjectKey('')
                      setJiraSecurityLevel('')
                      setSecurityLevelResult(null)
                    }
                  }}
                >
                  {jiraProjects.map((p) => (
                    <li key={p.key}>
                      <button
                        type="button"
                        onMouseDown={(e) => e.preventDefault()}
                        onClick={() => {
                          setJiraProjectKey(p.key)
                          setConfirmedProjectKey(p.key)
                          setShowProjectDropdown(false)
                        }}
                        className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-sm hover:bg-surface-hover"
                      >
                        <span className="font-mono text-text-primary">{p.key}</span>
                        <span className="text-text-tertiary">{p.name}</span>
                      </button>
                    </li>
                  ))}
                </JiraPickerPopover>
              </div>
            )}
            {target === 'jira' && (
              <div className="space-y-2">
                <label htmlFor="bug-jira-issue-type" className="text-xs font-display uppercase tracking-widest text-text-tertiary">Issue Type</label>
                <Select value={jiraIssueType} onValueChange={setJiraIssueType}>
                  <SelectTrigger id="bug-jira-issue-type" className="w-full">
                    <SelectValue placeholder="Select issue type" />
                  </SelectTrigger>
                  <SelectContent>
                    {JIRA_ISSUE_TYPES.map((t) => (
                      <SelectItem key={t} value={t}>{t}</SelectItem>
                    ))}
                    <SelectItem value="__custom__">Custom...</SelectItem>
                  </SelectContent>
                </Select>
                {jiraIssueType === '__custom__' && (
                  <Input
                    type="text"
                    value={customIssueType}
                    onChange={(e) => setCustomIssueType(e.target.value)}
                    placeholder="Enter custom issue type..."
                    autoComplete="off"
                    className="px-2 mt-1"
                  />
                )}
              </div>
            )}
            {target === 'jira' && (
              <div className="space-y-2">
                <label htmlFor="bug-security-level" className="text-xs font-display uppercase tracking-widest text-text-tertiary">Security Level</label>
                <JiraPickerPopover
                  inputId="bug-security-level"
                  listId="bug-security-level-options"
                  listLabel="Jira security levels"
                  placeholder="None (public)"
                  value={jiraSecurityLevel}
                  open={showSecurityDropdown && securityLevels.length > 0}
                  onOpenChange={setShowSecurityDropdown}
                  onFieldFocus={() => setShowSecurityDropdown(true)}
                  onValueChange={(val) => {
                    setJiraSecurityLevel(val)
                    setShowSecurityDropdown(true)
                  }}
                >
                  <li>
                    <button
                      type="button"
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={() => { setJiraSecurityLevel(''); setShowSecurityDropdown(false) }}
                      className="flex w-full items-center rounded-lg px-2 py-1.5 text-left text-sm hover:bg-surface-hover text-text-tertiary"
                    >
                      None (public)
                    </button>
                  </li>
                  {securityLevels
                    .filter((lv) => {
                      const q = jiraSecurityLevel.toLowerCase()
                      return !q || lv.name.toLowerCase().includes(q) || lv.description.toLowerCase().includes(q)
                    })
                    .map((lv) => (
                      <li key={lv.id}>
                        <button
                          type="button"
                          onMouseDown={(e) => e.preventDefault()}
                          onClick={() => { setJiraSecurityLevel(lv.name); setShowSecurityDropdown(false) }}
                          className="flex w-full flex-col rounded-lg px-2 py-1.5 text-left text-sm hover:bg-surface-hover"
                        >
                          <span className="text-text-primary">{lv.name}</span>
                          {lv.description && <span className="text-xs text-text-tertiary">{lv.description}</span>}
                        </button>
                      </li>
                    ))}
                </JiraPickerPopover>
              </div>
            )}
            {similar.length > 0 && (
              <div className="rounded-md border border-signal-orange/30 bg-glow-orange p-3">
                <div className="flex items-center gap-2 text-sm font-medium text-signal-orange">
                  <AlertTriangle className="h-4 w-4" />
                  {similar.length} similar {similar.length === 1 ? 'issue' : 'issues'} found
                </div>
                <IssueMatchList
                  testId="similar-issues"
                  items={similar.map((s) => ({
                    label: `${s.key || `#${s.number}`}: ${s.title}`,
                    url: s.url,
                    status: s.status,
                  }))}
                />              </div>
            )}
            {isGitTarget && duplicatesUnchecked && (
              <div
                data-testid="duplicates-unchecked-notice"
                className="flex items-start gap-2 rounded-md border border-signal-orange/30 bg-glow-orange p-3 text-xs text-text-secondary"
              >
                <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-signal-orange" />
                <span>
                  Similar-issue results are not shown after changing repositories. Cancel and re-run preview if you want a duplicate check before creating.
                </span>
              </div>
            )}
            <div className="space-y-2">
              <label htmlFor="bug-title" className="text-xs font-display uppercase tracking-widest text-text-tertiary">Title</label>
              <Input id="bug-title" value={title} onChange={(e) => setTitle(e.target.value)} />
            </div>
            <div className="space-y-2">
              <label htmlFor="bug-body" className="text-xs font-display uppercase tracking-widest text-text-tertiary">Body</label>
              <Textarea id="bug-body" value={body} onChange={(e) => setBody(e.target.value)} rows={20} className="font-mono text-xs" />
            </div>
            <div className="space-y-2">
              <span className="text-xs font-display uppercase tracking-widest text-text-tertiary">Attachments</span>
              <AttachmentPicker
                files={attachments}
                onChange={setAttachments}
                maxFiles={pickerProps.maxFiles}
                maxFileBytes={pickerProps.maxFileBytes}
                maxTotalBytes={pickerProps.maxTotalBytes}
                disabledReason={
                  uncertainAttachmentLock
                    ? 'Issue creation outcome is uncertain — check the tracker instead of resubmitting.'
                    : pickerProps.disabledReason
                }
                hint={uncertainAttachmentLock ? undefined : pickerProps.hint}
              />
            </div>
          </div>
        )}

        {/* Creating */}
        {promptPhase === 'creating' && (
          <div className="flex flex-col items-center gap-4 py-8">
            <LoadingSpinner size="lg" />
            <p className="text-sm text-text-secondary">Creating {label.toLowerCase()}...</p>
          </div>
        )}

        {/* Success */}
        {promptPhase === 'success' && (
          <div className="flex flex-col items-center gap-4 py-8 animate-scale-in">
            <div className="flex h-16 w-16 items-center justify-center rounded-full bg-signal-green/15">
              <CheckCircle2 className="h-8 w-8 text-signal-green" />
            </div>
            <p className="text-sm text-text-secondary">{label} created successfully.</p>
            {isSafeHref(createdUrl) && (
              <a
                href={createdUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="flex items-center gap-1 text-sm text-text-link hover:underline"
              >
                Open {label} <ExternalLink className="h-3.5 w-3.5" />
              </a>
            )}
            {attachmentSummary && <IssueAttachmentDeliverySummary summary={attachmentSummary} />}
          </div>
        )}

        {/* Error */}
        {promptPhase === 'error' && (
          <div className="flex flex-col items-center gap-4 py-8">
            <p className="text-sm text-signal-red">{errorMsg}</p>
            {errorMsg.toLowerCase().includes('token') && (
              <p className="text-xs text-text-tertiary">You can update your tokens in <a href="/settings" target="_blank" rel="noopener noreferrer" className="text-text-link hover:underline">Profile Settings</a>.</p>
            )}
          </div>
        )}

        {promptPhase === 'preview' && tokenMissing && (
          <TokenRequiredBanner
            provider={provider}
            unreadable={target === 'gitlab' && tokenPresence.gitlabUnreadable}
          />
        )}

        <DialogFooter className="flex-col items-stretch gap-2 sm:flex-row sm:items-center sm:justify-between">
          {(promptPhase === 'loading-prompt' || promptPhase === 'loading') && (
            <Button variant="outline" onClick={() => handleCancel()} className="sm:ml-auto">Cancel</Button>
          )}
          {promptPhase === 'preview' && (
            <div className="flex gap-2 sm:ml-auto">
              <Button variant="outline" onClick={() => handleCancel()}>Cancel</Button>
              <Button
                onClick={handleCreate}
                disabled={
                  !title.trim()
                  || tokenMissing
                  || uncertainAttachmentLock
                  || (target === 'jira' && jiraIssueType === '__custom__' && !customIssueType.trim())
                }
              >
                {createError ? 'Retry' : `Create ${label}`}
              </Button>
            </div>
          )}
          {promptPhase === 'prompt' && (
            <div className="flex gap-2 sm:ml-auto">
              <Button variant="outline" onClick={() => handleCancel()}>Cancel</Button>
              <Button onClick={handleContinueFromPrompt} disabled={aiUnavailable}>Continue</Button>
            </div>
          )}
          {(promptPhase === 'success' || promptPhase === 'error') && (
            <Button variant="outline" onClick={() => handleCancel()} className="sm:ml-auto">Close</Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

/**
 * A Jira picker: a free-text field whose matches open in the shared popover,
 * so the list flips and caps to the space left on screen. Both pickers in the
 * dialog render through it, so the ARIA wiring and the sizing live in one place.
 */
function JiraPickerPopover({
  inputId,
  listId,
  listLabel,
  placeholder,
  value,
  open,
  onOpenChange,
  onValueChange,
  onFieldFocus,
  children,
}: {
  inputId: string
  listId: string
  listLabel: string
  placeholder: string
  value: string
  open: boolean
  onOpenChange: (open: boolean) => void
  onValueChange: (value: string) => void
  onFieldFocus: () => void
  children: ReactNode
}) {
  const inputRef = useRef<HTMLInputElement>(null)
  const listRef = useRef<HTMLUListElement>(null)
  const [active, setActive] = useState(-1)
  const optionCount = Children.count(children)
  const activeId = active >= 0 && active < optionCount ? `${listId}-option-${active}` : undefined
  const move = (delta: number) => {
    if (optionCount === 0) return
    const next = Math.min(Math.max(active + delta, 0), optionCount - 1)
    setActive(next)
    ;(listRef.current?.children[next] as HTMLElement | undefined)?.scrollIntoView({ block: 'nearest' })
  }
  return (
    <Popover open={open} onOpenChange={(next) => { if (!next) setActive(-1); onOpenChange(next) }}>
      <PopoverAnchor asChild>
        <Input
          ref={inputRef}
          id={inputId}
          type="text"
          value={value}
          onChange={(e) => { setActive(-1); onValueChange(e.target.value) }}
          onFocus={onFieldFocus}
          onKeyDown={(event) => {
            if (!open) return
            if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
              event.preventDefault()
              move(event.key === 'ArrowDown' ? 1 : -1)
            } else if (event.key === 'Enter') {
              const option = listRef.current?.children[active] as HTMLElement | undefined
              if (!option) return
              event.preventDefault()
              option.querySelector<HTMLButtonElement>('button')?.click()
            }
          }}
          placeholder={placeholder}
          autoComplete="off"
          role="combobox"
          aria-expanded={open}
          aria-controls={listId}
          aria-autocomplete="list"
          aria-activedescendant={activeId}
          className="px-2"
        />
      </PopoverAnchor>
      <PopoverContent
        align="start"
        sideOffset={4}
        className="w-[var(--radix-popover-trigger-width)] p-1"
        onOpenAutoFocus={(event) => event.preventDefault()}
        // Radix exempts a PopoverTrigger from outside-dismissal, not an anchor:
        // without this a click on the field itself closes the list, and the
        // focus handler cannot reopen it because the field is already focused.
        onInteractOutside={(event) => {
          if (inputRef.current?.contains(event.target as Node)) event.preventDefault()
        }}
      >
        <ul
          ref={listRef}
          id={listId}
          role="listbox"
          aria-label={listLabel}
          className="max-h-[min(12rem,calc(var(--radix-popover-content-available-height)-1rem))] overflow-y-auto overscroll-contain"
        >
          {/* Keyboard users keep focus in the field and pick with the arrows; the
              options are portaled, so a Tab would leave the dialog instead. */}
          {Children.toArray(children).map((child, index) =>
            isValidElement(child)
              ? cloneElement(child as ReactElement<{ id?: string; role?: string; 'aria-selected'?: boolean }>, {
                  id: `${listId}-option-${index}`,
                  role: 'option',
                  'aria-selected': index === active,
                })
              : child,
          )}
        </ul>
      </PopoverContent>
    </Popover>
  )
}
