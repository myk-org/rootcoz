import { useState, useCallback, useMemo, useRef, useEffect } from 'react'
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { api, ApiError, apiDetailMessages, extractApiDetail } from '@/lib/api'
import {
  dedupeStrings,
  MAX_GREENWAVE_TESTCASES,
  MAX_WAIVER_PRODUCT_VERSION_LEN,
  MAX_WAIVER_SUBJECT_IDENTIFIER_LEN,
  MAX_WAIVER_SUBJECT_TYPE_LEN,
  MAX_WAIVER_TESTCASE_LEN,
} from '@/lib/greenwaveDefaults'
import { patchSearchParams, readEnumParam } from '@/lib/urlState'
import { toIntInRange, PROW_JOB_NAME_RE, PROW_BUILD_ID_RE } from '@/lib/utils'
import { extractSuiteNameFromXml, validateFileJobName } from '@/lib/junitXml'
import { parseJobUrl, type ParsedJobUrl } from '@/lib/jobUrlParser'
import type { PastedJobNavigationState } from '@/lib/useJobUrlPaste'
import { Section } from '@/components/shared/Section'
import { Toggle } from '@/components/shared/Toggle'
import { FieldLabel } from '@/components/shared/FieldLabel'
import { AnalysisProviderSelect, AnalysisModelSelect } from '@/components/shared/AnalysisAiPicker'
import { isAnalysisFormAiUnavailable, isModelReasoningSupported, normalizeProvider, useAiSelection, useProviderCatalog } from '@/lib/providerCatalog'
import { CredentialAccessNotice } from '@/components/shared/CredentialAccessNotice'
import { PeerConfigList } from '@/components/shared/PeerConfigList'
import type { PeerConfigWithId } from '@/components/shared/PeerConfigList'
import { ThinkingLevelPicker } from '@/components/shared/ThinkingLevelPicker'
import { toPeerApiPayload } from '@/lib/peerConfigs'
import { AdditionalReposList, FixTargetReposField } from '@/components/shared/AdditionalReposList'
import type { RepoWithId } from '@/components/shared/AdditionalReposList'
import { serializeRepoListPayload, toReposWithId } from '@/lib/repoOptions'
import { Send, Upload, Loader2, Link2, X } from 'lucide-react'
import type { DefaultServerSettings, WaiverConfig } from '@/types'
import { useAuth } from '@/lib/auth'

const DUPLICATE_PREFIX_RE = /^Duplicate (?:additional|analysis|PR) repo names: /i
const QUICK_FILL_INVALID_ERROR =
  'Unrecognized job URL. Paste a Jenkins build URL or an HTTPS Prow Deck / GCS build URL.'
const SOURCE_MODES = ['jenkins', 'prow', 'paste', 'upload'] as const
type SourceMode = (typeof SOURCE_MODES)[number]

/** True when both values are valid HTTP(S) URLs sharing the exact same origin. */
function isSameHttpOrigin(a: string, b: string): boolean {
  const trimmedA = a.trim()
  const trimmedB = b.trim()
  if (!trimmedA || !trimmedB) return false
  try {
    const urlA = new URL(trimmedA)
    const urlB = new URL(trimmedB)
    return (
      (urlA.protocol === 'http:' || urlA.protocol === 'https:') &&
      urlA.origin === urlB.origin
    )
  } catch {
    return false
  }
}

/**
 * The names that clash, read from one detail entry so a name may contain `;` and a second
 * validator message joined into the same detail cannot leak into the copy.
 */
function duplicateNames(err: unknown): string | null {
  for (const m of apiDetailMessages(err)) {
    const match = DUPLICATE_PREFIX_RE.exec(m)
    if (match) return m.slice(match[0].length)
  }
  return null
}

/** Submit-failure copy the user can act on; `null` when the API named nothing useful. */
function submitErrorMessage(err: unknown): string | null {
  // A 5xx detail is server internals, never something the user can fix.
  if (!(err instanceof ApiError) || err.status >= 500) return null
  const duplicates = duplicateNames(err)
  return duplicates
    ? `Each additional repo needs a unique name — duplicated: \`${duplicates}\`.`
    : extractApiDetail(err)
}

export function NewAnalysisPage() {
  const navigate = useNavigate()
  const location = useLocation()
  const { canUseServerProviders, canUseFreeProviders } = useAuth()

  // Quick-fill from pasted job URL
  const defaultJenkinsUrlRef = useRef('')
  const defaultProwUrlRef = useRef('')
  const lastAppliedPasteIdRef = useRef<string | null>(null)
  const [quickFillUrl, setQuickFillUrl] = useState('')
  const [quickFillError, setQuickFillError] = useState('')
  const [autoFilledNotice, setAutoFilledNotice] = useState('')

  // Input mode (persisted in ?source=; never stores credentials or raw XML in URL)
  const [searchParams, setSearchParams] = useSearchParams()
  const inputMode: SourceMode = readEnumParam(searchParams, 'source', SOURCE_MODES, 'jenkins')
  const setInputMode = useCallback(
    (mode: SourceMode) => {
      patchSearchParams(setSearchParams, { source: mode === 'jenkins' ? null : mode })
    },
    [setSearchParams],
  )

  // Raw XML (paste / upload)
  const [rawXml, setRawXml] = useState('')
  const [xmlJobName, setXmlJobName] = useState('')
  const xmlJobNameEditedRef = useRef(false)
  const [uploadFileName, setUploadFileName] = useState('')

  // Prow fields
  const [prowJobName, setProwJobName] = useState('')
  const [prowBuildId, setProwBuildId] = useState('')
  const [prowUrl, setProwUrl] = useState('')
  const [gcsBucket, setGcsBucket] = useState('')
  const [gcsPrefix, setGcsPrefix] = useState('')

  // Jenkins fields
  const [jobName, setJobName] = useState('')
  const [buildNumber, setBuildNumber] = useState<number | ''>('')
  const [jenkinsUrl, setJenkinsUrl] = useState('')
  const [jenkinsUser, setJenkinsUser] = useState('')
  const [jenkinsPassword, setJenkinsPassword] = useState('')
  const [waitForCompletion, setWaitForCompletion] = useState(true)
  const [pollInterval, setPollInterval] = useState(2)
  const [maxWait, setMaxWait] = useState(0)

  // AI configuration — the pair itself comes from the one selection hook below, so an
  // unserved stored default is no selection here exactly as on the other surfaces (#591).
  const [storedAi, setStoredAi] = useState({ provider: '', model: '' })
  const [defaultThinkingLevel, setDefaultThinkingLevel] = useState('off')
  const [aiThinkingLevel, setAiThinkingLevel] = useState('')
  const [aiCallTimeout, setAiCallTimeout] = useState<number | undefined>(undefined)
  const [rawPrompt, setRawPrompt] = useState('')

  // Peer analysis
  const [enablePeers, setEnablePeers] = useState(false)
  const [peerConfigs, setPeerConfigs] = useState<PeerConfigWithId[]>([])
  const [maxRounds, setMaxRounds] = useState(3)
  // Source repositories
  const [testsRepoUrl, setTestsRepoUrl] = useState('')
  const [testsRepoRef, setTestsRepoRef] = useState('')
  const [analysisRepos, setAnalysisRepos] = useState<RepoWithId[]>([])
  const [fixTargetRepos, setFixTargetRepos] = useState<RepoWithId[]>([])
  const [fixTargetIncludeAnalysisRepos, setFixTargetIncludeAnalysisRepos] = useState(false)

  // Jira integration
  const [enableJira, setEnableJira] = useState<boolean | null>(null)
  const [jiraUserToggled, setJiraUserToggled] = useState(false)
  const [jiraUrl, setJiraUrl] = useState('')
  const [jiraProjectKey, setJiraProjectKey] = useState('')

  // Tags
  const [tags, setTags] = useState<string[]>([])
  const [tagInput, setTagInput] = useState('')

  // Greenwave / Waiver (optional)
  const [waiverSubjectType, setWaiverSubjectType] = useState('')
  const [waiverSubjectIdentifier, setWaiverSubjectIdentifier] = useState('')
  const [waiverProductVersion, setWaiverProductVersion] = useState('')
  const [waiverTestcasesText, setWaiverTestcasesText] = useState('')

  // Advanced
  const [getArtifacts, setGetArtifacts] = useState(true)
  const [maxArtifactsSize, setMaxArtifactsSize] = useState<number | undefined>(undefined)
  const [defaultsLoading, setDefaultsLoading] = useState(true)
  const [defaultsError, setDefaultsError] = useState(false)

  // Fetch server defaults on mount and pre-populate form fields
  useEffect(() => {
    let cancelled = false
    let resolved = false
    // Abort after 5s to prevent infinite spinner on slow/hung server
    const timeoutId = setTimeout(() => {
      if (!resolved && !cancelled) {
        resolved = true
        console.warn('Defaults fetch timed out after 5s')
        setDefaultsError(true)
        setDefaultsLoading(false)
      }
    }, 5000)
    api.get<DefaultServerSettings>('/api/default-server-settings').then((defaults) => {
      if (cancelled || resolved) return
      // Read only: the hook judges it against the catalog and never writes it back.
      setStoredAi({ provider: normalizeProvider(defaults.ai_provider ?? ''), model: defaults.ai_model ?? '' })
      setDefaultThinkingLevel(defaults.ai_thinking_level || 'off')
      setAiCallTimeout(defaults.ai_call_timeout)
      setTestsRepoUrl(defaults.tests_repo_url)
      if (defaults.tests_repo_ref) setTestsRepoRef(defaults.tests_repo_ref)
      const defaultAnalysisRepos = defaults.analysis_repos ?? defaults.additional_repos ?? []
      if (defaultAnalysisRepos.length > 0) {
        setAnalysisRepos(toReposWithId(defaultAnalysisRepos))
      }
      if ((defaults.fix_target_repos ?? []).length > 0) {
        setFixTargetRepos(toReposWithId(defaults.fix_target_repos))
      }
      setFixTargetIncludeAnalysisRepos(defaults.fix_target_include_analysis_repos ?? false)
      if (defaults.peer_ai_configs.length > 0) {
        setEnablePeers(true)
        setPeerConfigs(
          defaults.peer_ai_configs.map((p) => ({
            id: crypto.randomUUID(),
            ai_provider: normalizeProvider(p.ai_provider),
            ai_model: p.ai_model,
            ...(p.thinking_level ? { thinking_level: p.thinking_level } : {}),
          }))
        )
      }
      setMaxRounds(defaults.peer_analysis_max_rounds)
      setEnableJira(defaults.jira_enabled)
      setJiraUrl(defaults.jira_url)
      setJiraProjectKey(defaults.jira_project_key)
      setGetArtifacts(defaults.get_job_artifacts)
      setMaxArtifactsSize(defaults.jenkins_artifacts_max_size_mb)
      setWaitForCompletion(defaults.wait_for_completion)
      setPollInterval(defaults.poll_interval_minutes)
      setMaxWait(defaults.max_wait_minutes)
      if (defaults.jenkins_url) {
        defaultJenkinsUrlRef.current = defaults.jenkins_url
        setJenkinsUrl((prev) => prev || defaults.jenkins_url!)
      }
      if (defaults.prow_url) {
        defaultProwUrlRef.current = defaults.prow_url
        setProwUrl((prev) => prev || defaults.prow_url!)
      }
      if (defaults.gcs_bucket) setGcsBucket((prev) => prev || defaults.gcs_bucket!)
    }).catch((err) => {
      if (resolved) return
      console.warn('Failed to load analysis defaults:', err)
      if (!cancelled) setDefaultsError(true)
    }).finally(() => {
      resolved = true
      clearTimeout(timeoutId)
      if (!cancelled) setDefaultsLoading(false)
    })
    return () => { cancelled = true; clearTimeout(timeoutId) }
  }, [])

  const fileInputRef = useRef<HTMLInputElement>(null)

  const { providers, providerStatus } = useProviderCatalog()
  // Always start from the server-configured default; overrides stay scoped to this form (#770).
  const { aiProvider, aiModel, setAiPair } = useAiSelection(storedAi.provider, storedAi.model)

  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')

  const applyParsedJobUrl = useCallback(
    (parsed: ParsedJobUrl, options?: { syncUrl?: boolean }) => {
      setQuickFillError('')
      setError('')
      if (parsed.type === 'jenkins') {
        const currentNormalized = jenkinsUrl.trim().replace(/\/+$/, '')
        const nextNormalized = parsed.jenkinsUrl.replace(/\/+$/, '')
        if (currentNormalized !== nextNormalized) {
          setJenkinsUser('')
          setJenkinsPassword('')
        }
        if (options?.syncUrl !== false) setInputMode('jenkins')
        setJobName(parsed.jobName)
        setBuildNumber(parsed.buildNumber)
        setJenkinsUrl(parsed.jenkinsUrl)
        setAutoFilledNotice(
          `Auto-filled Jenkins job ${parsed.jobName} #${parsed.buildNumber} from pasted URL — review details before submitting.`,
        )
      } else {
        if (options?.syncUrl !== false) setInputMode('prow')
        setProwJobName(parsed.prowJobName)
        setProwBuildId(parsed.buildId)
        setGcsBucket(parsed.gcsBucket)
        setGcsPrefix(parsed.gcsPrefix)
        setProwUrl(parsed.prowUrl || defaultProwUrlRef.current)
        setAutoFilledNotice(
          `Auto-filled Prow job ${parsed.prowJobName} #${parsed.buildId} from pasted URL — review details before submitting.`,
        )
      }
    },
    [jenkinsUrl, setInputMode],
  )

  useEffect(() => {
    const state = location.state as PastedJobNavigationState | null
    if (!state?.pastedJob || !state.pasteId) return
    if (lastAppliedPasteIdRef.current === state.pasteId) return
    lastAppliedPasteIdRef.current = state.pasteId
    applyParsedJobUrl(state.pastedJob, { syncUrl: false })
    const nextParams = new URLSearchParams(location.search)
    if (state.pastedJob.type === 'prow') nextParams.set('source', 'prow')
    else nextParams.delete('source')
    const nextSearch = nextParams.toString()
    navigate(
      { pathname: location.pathname, search: nextSearch ? `?${nextSearch}` : '' },
      { replace: true, state: null },
    )
  }, [location.state, location.pathname, location.search, navigate, applyParsedJobUrl])

  const handleQuickFillPaste = useCallback(
    (e: React.ClipboardEvent<HTMLInputElement>) => {
      e.preventDefault()
      const text = e.clipboardData.getData('text/plain')
      const parsed = parseJobUrl(text)
      setQuickFillUrl('')
      if (parsed) {
        applyParsedJobUrl(parsed)
      } else {
        setQuickFillError(QUICK_FILL_INVALID_ERROR)
      }
    },
    [applyParsedJobUrl],
  )

  const handleQuickFillParse = useCallback(() => {
    if (!quickFillUrl.trim()) return
    const parsed = parseJobUrl(quickFillUrl)
    if (parsed) {
      applyParsedJobUrl(parsed)
      setQuickFillUrl('')
    } else {
      setQuickFillError(QUICK_FILL_INVALID_ERROR)
    }
  }, [quickFillUrl, applyParsedJobUrl])

  const xmlJobNameError = inputMode === 'paste' ? validateFileJobName(xmlJobName) : null

  const { waiverPayload, waiverValidationError } = useMemo(() => {
    const subjectType = waiverSubjectType.trim()
    const subjectIdentifier = waiverSubjectIdentifier.trim()
    const productVersion = waiverProductVersion.trim()
    const rawLines = waiverTestcasesText
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean)
    const anyFilled = Boolean(
      subjectType || subjectIdentifier || productVersion || rawLines.length > 0,
    )
    if (!anyFilled) {
      return { waiverPayload: undefined as WaiverConfig | undefined, waiverValidationError: null as string | null }
    }
    const allFilled = Boolean(
      subjectType && subjectIdentifier && productVersion && rawLines.length > 0,
    )
    if (!allFilled) {
      return {
        waiverPayload: undefined as WaiverConfig | undefined,
        waiverValidationError:
          'Fill in all four waiver fields (subject type, subject identifier, product version, and at least one testcase) or leave all blank.',
      }
    }
    if (subjectType.length > MAX_WAIVER_SUBJECT_TYPE_LEN) {
      return {
        waiverPayload: undefined as WaiverConfig | undefined,
        waiverValidationError: `Subject type must be at most ${MAX_WAIVER_SUBJECT_TYPE_LEN} characters.`,
      }
    }
    if (subjectIdentifier.length > MAX_WAIVER_SUBJECT_IDENTIFIER_LEN) {
      return {
        waiverPayload: undefined as WaiverConfig | undefined,
        waiverValidationError: `Subject identifier must be at most ${MAX_WAIVER_SUBJECT_IDENTIFIER_LEN} characters.`,
      }
    }
    if (productVersion.length > MAX_WAIVER_PRODUCT_VERSION_LEN) {
      return {
        waiverPayload: undefined as WaiverConfig | undefined,
        waiverValidationError: `Product version must be at most ${MAX_WAIVER_PRODUCT_VERSION_LEN} characters.`,
      }
    }
    if (rawLines.length > MAX_GREENWAVE_TESTCASES) {
      return {
        waiverPayload: undefined as WaiverConfig | undefined,
        waiverValidationError: `At most ${MAX_GREENWAVE_TESTCASES} testcases are allowed (currently ${rawLines.length}).`,
      }
    }
    if (rawLines.some((tc) => tc.length > MAX_WAIVER_TESTCASE_LEN)) {
      return {
        waiverPayload: undefined as WaiverConfig | undefined,
        waiverValidationError: `Each testcase must be at most ${MAX_WAIVER_TESTCASE_LEN} characters.`,
      }
    }
    const testcases = dedupeStrings(rawLines)
    return {
      waiverPayload: {
        subject_type: subjectType,
        subject_identifier: subjectIdentifier,
        product_version: productVersion,
        testcases,
      } satisfies WaiverConfig,
      waiverValidationError: null as string | null,
    }
  }, [waiverSubjectType, waiverSubjectIdentifier, waiverProductVersion, waiverTestcasesText])

  const canSubmit =
    !waiverValidationError &&
    (inputMode === 'jenkins'
      ? jobName.trim() !== '' && buildNumber !== '' && buildNumber > 0
      : inputMode === 'prow'
      ? PROW_JOB_NAME_RE.test(prowJobName.trim()) && PROW_BUILD_ID_RE.test(prowBuildId.trim())
      : inputMode === 'paste'
      ? rawXml.trim() !== '' && xmlJobNameError === null
      : rawXml.trim() !== '')

  const deferAiToTestsRepo = !!testsRepoUrl.trim() && !aiProvider && !aiModel
  const aiUnavailable = isAnalysisFormAiUnavailable(providers, providerStatus, { ai_provider: aiProvider, ai_model: aiModel }, peerConfigs, enablePeers, false, canUseServerProviders, canUseFreeProviders, deferAiToTestsRepo)

  useEffect(() => {
    if (inputMode !== 'paste' || xmlJobNameEditedRef.current) return
    if (!rawXml.trim()) {
      setXmlJobName('')
      return
    }
    const timer = window.setTimeout(() => {
      if (!xmlJobNameEditedRef.current) {
        setXmlJobName(extractSuiteNameFromXml(rawXml) ?? '')
      }
    }, 150)
    return () => window.clearTimeout(timer)
  }, [inputMode, rawXml])

  const handleXmlJobNameChange = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    const value = e.target.value
    setXmlJobName(value)
    xmlJobNameEditedRef.current = value.trim() !== ''
  }, [])

  const handleFileUpload = useCallback((file: File) => {
    setError('')
    setRawXml('')
    setUploadFileName('')
    const reader = new FileReader()
    reader.onload = (e) => {
      const content = e.target?.result
      if (typeof content === 'string') {
        setRawXml(content)
        setUploadFileName(file.name)
      }
      if (fileInputRef.current) fileInputRef.current.value = ''
    }
    reader.onerror = () => {
      setRawXml('')
      setUploadFileName('')
      setError(`Failed to read file: ${file.name}`)
      if (fileInputRef.current) fileInputRef.current.value = ''
    }
    reader.readAsText(file)
  }, [])

  const handleSubmit = useCallback(async () => {
    if (!canSubmit) return
    if (aiUnavailable) {
      setError('Select an available AI provider and model.')
      return
    }
    setSubmitting(true)
    setError('')
    try {
      const effectiveThinkingLevel =
        isModelReasoningSupported(providers, aiProvider, aiModel) === false
          ? (aiThinkingLevel ? 'off' : '')
          : aiThinkingLevel
      const commonFields: Record<string, unknown> = {
        // Always include user-entered fields. With no selection both keys are omitted on
        // purpose: the server then resolves its own stored default (`_resolve_ai_config_allow_defer`).
        ...(aiProvider && { ai_provider: aiProvider }),
        ...(aiModel && { ai_model: aiModel }),
        ...(effectiveThinkingLevel && { ai_thinking_level: effectiveThinkingLevel }),
        ...(aiCallTimeout !== undefined && { ai_call_timeout: aiCallTimeout }),
        ...(rawPrompt && { raw_prompt: rawPrompt }),
        ...(jiraUserToggled && { enable_jira: enableJira }),
        ...(jiraUrl && { jira_url: jiraUrl }),
        ...(jiraProjectKey && { jira_project_key: jiraProjectKey }),
        ...(testsRepoUrl && { tests_repo_url: testsRepoRef ? `${testsRepoUrl}:${testsRepoRef}` : testsRepoUrl }),
        // Peers: send configs when enabled, send [] to explicitly disable
        ...(enablePeers && peerConfigs.length > 0
          ? { peer_ai_configs: toPeerApiPayload(peerConfigs) }
          : !enablePeers ? { peer_ai_configs: [] } : {}
        ),
        // Analysis & fix target repos: send [] when empty to explicitly clear defaults
        analysis_repos: serializeRepoListPayload(analysisRepos),
        fix_target_repos: serializeRepoListPayload(fixTargetRepos),
        fix_target_include_analysis_repos: fixTargetIncludeAnalysisRepos,
        peer_analysis_max_rounds: maxRounds,
        ...(waiverPayload && { waiver: waiverPayload }),
      }

      if (inputMode === 'jenkins') {
        const trimmedJenkinsUrl = jenkinsUrl.trim()
        const isCrossOriginJenkins =
          Boolean(trimmedJenkinsUrl) &&
          !isSameHttpOrigin(trimmedJenkinsUrl, defaultJenkinsUrlRef.current)
        const body: Record<string, unknown> = {
          ...commonFields,
          type: 'jenkins',
          job_name: jobName.trim(),
          build_number: buildNumber,
          ...(tags.length > 0 && { tags }),
          ...(trimmedJenkinsUrl && { jenkins_url: trimmedJenkinsUrl }),
          ...(jenkinsUser
            ? { jenkins_user: jenkinsUser }
            : isCrossOriginJenkins
              ? { jenkins_user: '' }
              : {}),
          ...(jenkinsPassword
            ? { jenkins_password: jenkinsPassword }
            : isCrossOriginJenkins
              ? { jenkins_password: '' }
              : {}),
          wait_for_completion: waitForCompletion,
          poll_interval_minutes: pollInterval,
          max_wait_minutes: maxWait,
          get_job_artifacts: getArtifacts,
          ...(maxArtifactsSize !== undefined && { jenkins_artifacts_max_size_mb: maxArtifactsSize }),
        }
        const data = await api.post<{ job_id: string }>('/analyze', body)
        navigate(`/status/${data.job_id}`)
      } else if (inputMode === 'prow') {
        const body: Record<string, unknown> = {
          ...commonFields,
          type: 'prow',
          prow_job_name: prowJobName.trim(),
          build_id: prowBuildId.trim(),
          ...(prowUrl && { prow_url: prowUrl }),
          ...(gcsBucket && { gcs_bucket: gcsBucket }),
          ...(gcsPrefix && { gcs_prefix: gcsPrefix }),
          get_job_artifacts: getArtifacts,
          ...(tags.length > 0 && { tags }),
        }
        const data = await api.post<{ job_id: string }>('/analyze', body)
        navigate(`/status/${data.job_id}`)
      } else {
        const trimmedXmlJobName = inputMode === 'paste' ? xmlJobName.trim() : ''
        const body: Record<string, unknown> = {
          ...commonFields,
          type: 'file',
          raw_xml: rawXml,
          ...(trimmedXmlJobName && { job_name: trimmedXmlJobName }),
          ...(tags.length > 0 && { tags }),
        }
        const data = await api.post<{ job_id: string }>('/analyze', body)
        navigate(`/results/${data.job_id}`)
      }
    } catch (err) {
      console.error('Failed to submit analysis', err)
      setError(submitErrorMessage(err) ?? 'Failed to submit analysis. Please try again.')
    } finally {
      setSubmitting(false)
    }
  }, [
    canSubmit,
    inputMode,
    rawXml,
    xmlJobName,
    jobName,
    buildNumber,
    aiProvider,
    aiModel,
    aiUnavailable,
    tags,
    waitForCompletion,
    pollInterval,
    maxWait,
    aiCallTimeout,
    rawPrompt,
    jenkinsUrl,
    jenkinsUser,
    jenkinsPassword,
    prowJobName,
    prowBuildId,
    prowUrl,
    gcsBucket,
    gcsPrefix,
    enablePeers,
    peerConfigs,
    maxRounds,
    testsRepoUrl,
    testsRepoRef,
    analysisRepos,
    fixTargetRepos,
    fixTargetIncludeAnalysisRepos,
    enableJira,
    jiraUserToggled,
    jiraUrl,
    jiraProjectKey,
    getArtifacts,
    maxArtifactsSize,
    waiverPayload,
    navigate,
  ])

  return (
    <div className="mx-auto max-w-2xl space-y-6">
      {/* Header */}
      <div>
        <h1 className="font-display text-xl font-bold text-text-primary">New Analysis</h1>
        <p className="mt-0.5 text-sm text-text-tertiary">
          Submit a CI job for AI-powered failure analysis, or paste a Jenkins/Prow URL anywhere in the app to auto-fill.
        </p>
      </div>

      <div className="rounded-lg border border-border-default bg-surface-card">
        {defaultsLoading ? (
          <div className="flex items-center justify-center py-12">
            <Loader2 className="h-6 w-6 animate-spin text-text-tertiary" />
            <span className="ml-2 text-sm text-text-tertiary">Loading defaults...</span>
          </div>
        ) : (<>
        {defaultsError && (
          <div className="rounded-md border border-signal-amber/30 bg-signal-amber/10 p-3 m-6 mb-0">
            <p className="text-xs text-signal-amber">⚠️ Could not load server defaults. Form shows local fallback values.</p>
          </div>
        )}
        <div className="space-y-1 p-6">
          {/* Quick-fill from Job URL */}
          <div className="space-y-2 pb-3">
            <FieldLabel htmlFor="quick-fill-job-url">Quick-fill from Job URL</FieldLabel>
            <div className="flex gap-2">
              <Input
                id="quick-fill-job-url"
                aria-label="Paste a Jenkins or Prow job URL"
                placeholder="Paste a Jenkins or Prow job URL to auto-fill..."
                value={quickFillUrl}
                onChange={(e) => {
                  setQuickFillUrl(e.target.value)
                  if (quickFillError) setQuickFillError('')
                }}
                onPaste={handleQuickFillPaste}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    handleQuickFillParse()
                  }
                }}
                className={quickFillError ? 'border-signal-red' : undefined}
                aria-invalid={quickFillError ? true : undefined}
                aria-describedby={quickFillError ? 'quick-fill-job-url-error' : undefined}
              />
              <Button type="button" variant="outline" onClick={handleQuickFillParse}>
                Parse
              </Button>
            </div>
            {quickFillError && (
              <p id="quick-fill-job-url-error" role="alert" className="text-xs text-signal-red">
                {quickFillError}
              </p>
            )}
            {autoFilledNotice && (
              <div
                role="status"
                className="flex items-start justify-between gap-2 rounded-md border border-signal-blue/30 bg-glow-blue px-3 py-2 text-xs text-text-primary"
              >
                <div className="flex items-start gap-2">
                  <Link2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-signal-blue" aria-hidden="true" />
                  <span>{autoFilledNotice}</span>
                </div>
                <button
                  type="button"
                  onClick={() => setAutoFilledNotice('')}
                  aria-label="Dismiss auto-fill notice"
                  className="shrink-0 rounded p-0.5 text-text-tertiary hover:bg-surface-hover hover:text-text-primary transition-colors"
                >
                  <X className="h-3.5 w-3.5" aria-hidden="true" />
                </button>
              </div>
            )}
          </div>

          <hr className="border-border-muted" />

          {/* Input Mode Selector */}
          <div className="flex gap-2 pb-2">
            {SOURCE_MODES.map((mode) => (
              <button
                key={mode}
                type="button"
                onClick={() => setInputMode(mode)}
                className={`px-4 py-2 rounded-md text-sm font-medium transition-colors ${
                  inputMode === mode
                    ? 'bg-signal-blue text-white'
                    : 'bg-surface-elevated text-text-secondary hover:text-text-primary'
                }`}
              >
                {mode === 'jenkins' ? 'Jenkins Job' : mode === 'prow' ? 'Prow Job' : mode === 'paste' ? 'Paste XML' : 'Upload File'}
              </button>
            ))}
          </div>

          <hr className="border-border-muted" />

          {/* Jenkins Job */}
          {inputMode === 'jenkins' && (
          <Section title="Jenkins Job" dotColor="bg-signal-red" defaultOpen>
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <FieldLabel>Job Name *</FieldLabel>
                <Input
                  placeholder="folder/job-name"
                  value={jobName}
                  onChange={(e) => setJobName(e.target.value)}
                  required
                />
              </div>
              <div className="space-y-1.5">
                <FieldLabel>Build Number *</FieldLabel>
                <Input
                  type="number"
                  min={1}
                  placeholder="123"
                  value={buildNumber}
                  onChange={(e) => setBuildNumber(e.target.value ? toIntInRange(e.target.value, 1, Number.MAX_SAFE_INTEGER, 1) : '')}
                  required
                />
              </div>
            </div>
            <div className="space-y-1.5">
              <FieldLabel>Jenkins URL</FieldLabel>
              <Input
                placeholder="https://jenkins.example.com (overrides server default)"
                value={jenkinsUrl}
                onChange={(e) => setJenkinsUrl(e.target.value)}
              />
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <FieldLabel>Jenkins User</FieldLabel>
                <Input
                  placeholder="Username"
                  value={jenkinsUser}
                  onChange={(e) => setJenkinsUser(e.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <FieldLabel>Jenkins Password / Token</FieldLabel>
                <Input
                  type="password"
                  autoComplete="new-password"
                  placeholder="API token"
                  value={jenkinsPassword}
                  onChange={(e) => setJenkinsPassword(e.target.value)}
                />
              </div>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-sm text-text-secondary">Wait for build completion</span>
              <Toggle checked={waitForCompletion} onChange={setWaitForCompletion} label="Wait for build completion" />
            </div>
            {waitForCompletion && (
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1.5">
                  <FieldLabel>Poll Interval (min)</FieldLabel>
                  <Input
                    type="number"
                    min={1}
                    value={pollInterval}
                    onChange={(e) => setPollInterval(toIntInRange(e.target.value, 1, 1440, 1))}
                  />
                </div>
                <div className="space-y-1.5">
                  <FieldLabel>Max Wait (min, 0 = no limit)</FieldLabel>
                  <Input
                    type="number"
                    min={0}
                    value={maxWait}
                    onChange={(e) => setMaxWait(toIntInRange(e.target.value, 0, 1440, 0))}
                  />
                </div>
              </div>
            )}
          </Section>
          )}

          {/* Prow Job */}
          {inputMode === 'prow' && (
          <Section title="Prow Job" dotColor="bg-signal-red" defaultOpen>
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <FieldLabel>Job Name *</FieldLabel>
                <Input
                  placeholder="pull-kubevirt-e2e-k8s-1.36-sig-operator"
                  value={prowJobName}
                  onChange={(e) => setProwJobName(e.target.value)}
                  required
                />
              </div>
              <div className="space-y-1.5">
                <FieldLabel>Build ID *</FieldLabel>
                <Input
                  inputMode="numeric"
                  pattern="[0-9]*"
                  placeholder="2072664659076321280"
                  value={prowBuildId}
                  onChange={(e) => setProwBuildId(e.target.value.replace(/[^0-9]/g, ''))}
                  required
                />
              </div>
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <FieldLabel>Prow URL</FieldLabel>
                <Input
                  placeholder="https://prow.ci.kubevirt.io (overrides server default)"
                  value={prowUrl}
                  onChange={(e) => setProwUrl(e.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <FieldLabel>GCS Bucket</FieldLabel>
                <Input
                  placeholder="kubevirt-prow (overrides server default)"
                  value={gcsBucket}
                  onChange={(e) => setGcsBucket(e.target.value)}
                />
              </div>
            </div>
            <div className="space-y-1.5">
              <FieldLabel>GCS Prefix</FieldLabel>
              <Input
                placeholder="Auto-resolved (override: pr-logs/pull/org_repo/pr/job/build)"
                value={gcsPrefix}
                onChange={(e) => setGcsPrefix(e.target.value)}
              />
              <p className="text-[11px] text-text-tertiary">
                Leave empty for auto-detection. Periodic jobs use logs/job/build, PR jobs are resolved via directory pointer files.
              </p>
            </div>
          </Section>
          )}

          {/* Paste XML */}
          {inputMode === 'paste' && (
          <Section title="Paste XML" dotColor="bg-signal-red" defaultOpen>
            <div className="space-y-1.5">
              <FieldLabel htmlFor="paste-xml-job-name">Job Name</FieldLabel>
              <Input
                id="paste-xml-job-name"
                placeholder="Derived from <testsuite name> or file-analysis-<id>"
                value={xmlJobName}
                onChange={handleXmlJobNameChange}
                className={xmlJobNameError ? 'border-signal-red' : undefined}
                aria-invalid={xmlJobNameError !== null || undefined}
                aria-describedby={xmlJobNameError ? 'paste-xml-job-name-error' : 'paste-xml-job-name-hint'}
              />
              {xmlJobNameError ? (
                <p id="paste-xml-job-name-error" role="alert" className="text-[11px] text-signal-red">
                  {xmlJobNameError}
                </p>
              ) : (
                <p id="paste-xml-job-name-hint" className="text-[11px] text-text-tertiary">
                  Optional. Auto-filled from JUnit &lt;testsuite name&gt; when pasted; leave blank to auto-name.
                </p>
              )}
            </div>
            <div className="space-y-1.5">
              <FieldLabel htmlFor="paste-xml-content">JUnit XML Content *</FieldLabel>
              <textarea
                id="paste-xml-content"
                className="flex w-full rounded-md border border-border-default bg-surface-elevated px-3 py-2 text-sm text-text-primary placeholder:text-text-tertiary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-accent min-h-[200px] resize-y font-mono"
                placeholder="Paste JUnit XML content..."
                value={rawXml}
                onChange={(e) => setRawXml(e.target.value)}
              />
            </div>
          </Section>
          )}

          {/* Upload XML File */}
          {inputMode === 'upload' && (
          <Section title="Upload XML File" dotColor="bg-signal-red" defaultOpen>
            <div
              className="relative flex flex-col items-center justify-center rounded-lg border-2 border-dashed border-border-default bg-surface-elevated p-8 transition-colors hover:border-signal-blue hover:bg-surface-hover cursor-pointer"
              onDragOver={(e) => { e.preventDefault(); e.stopPropagation() }}
              onDrop={(e) => {
                e.preventDefault()
                e.stopPropagation()
                const file = e.dataTransfer.files[0]
                if (file && file.name.endsWith('.xml')) handleFileUpload(file)
              }}
              onClick={() => fileInputRef.current?.click()}
              tabIndex={0}
              role="button"
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault()
                  fileInputRef.current?.click()
                }
              }}
            >
              <Upload className="h-8 w-8 text-text-tertiary mb-2" />
              <p className="text-sm text-text-secondary">
                {uploadFileName
                  ? <><span className="font-medium text-text-primary">{uploadFileName}</span> loaded</>
                  : <>Drag & drop an XML file here, or <span className="text-text-link font-medium">browse</span></>
                }
              </p>
              {rawXml && (
                <p className="text-xs text-text-tertiary mt-1">
                  {rawXml.length.toLocaleString()} characters
                </p>
              )}
              <input
                ref={fileInputRef}
                type="file"
                accept=".xml"
                className="hidden"
                onChange={(e) => {
                  const file = e.target.files?.[0]
                  if (file) handleFileUpload(file)
                }}
              />
            </div>
          </Section>
          )}

          <hr className="border-border-muted" />

          {/* AI Configuration */}
          <Section title="AI Configuration" dotColor="bg-signal-blue">
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <FieldLabel>AI Provider</FieldLabel>
                <AnalysisProviderSelect value={aiProvider} onChange={(v) => setAiPair(v, '')} forceServer={false} />
              </div>
              <div className="space-y-1.5">
                <FieldLabel>AI Call Timeout</FieldLabel>
                <Input
                  type="number"
                  min={1}
                  value={aiCallTimeout ?? ''}
                  placeholder="10"
                  onChange={(e) => setAiCallTimeout(e.target.value ? toIntInRange(e.target.value, 1, 3600, 1) : undefined)}
                />
              </div>
            </div>
            <div className="space-y-1.5">
              <FieldLabel>AI Model</FieldLabel>
              <AnalysisModelSelect
                provider={aiProvider}
                value={aiModel}
                onChange={(model) => setAiPair(aiProvider, model, { commit: false })}
                onCommit={(model) => setAiPair(aiProvider, model)}
                forceServer={false}
              />
            </div>
            <div className="space-y-1.5">
              <FieldLabel>Thinking Level</FieldLabel>
              <ThinkingLevelPicker
                value={aiThinkingLevel}
                onChange={setAiThinkingLevel}
                provider={aiProvider}
                model={aiModel}
                allowInherit
                inheritLabel={`Default (${defaultThinkingLevel})`}
                label="AI thinking level"
              />
            </div>
            {!canUseServerProviders && !canUseFreeProviders && <CredentialAccessNotice className="mt-2" />}
            <div className="space-y-1.5">
              <FieldLabel>Raw Prompt</FieldLabel>
              <textarea
                className="flex w-full rounded-md border border-border-default bg-surface-elevated px-3 py-2 text-sm text-text-primary placeholder:text-text-tertiary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-accent min-h-[80px] resize-y"
                placeholder="Custom prompt to send to AI..."
                value={rawPrompt}
                onChange={(e) => setRawPrompt(e.target.value)}
              />
            </div>
          </Section>

          <hr className="border-border-muted" />

          {/* Peer Analysis */}
          <Section title="Peer Analysis" dotColor="bg-signal-purple">
            <div className="flex items-center justify-between">
              <span className="text-sm text-text-secondary">Enable peer review</span>
              <Toggle checked={enablePeers} onChange={(v) => {
                setEnablePeers(v)
                if (v && peerConfigs.length === 0) {
                  setPeerConfigs([{ id: crypto.randomUUID(), ai_provider: '', ai_model: '' }])
                }
              }} label="Enable peer review" />
            </div>
            {enablePeers && (
              <PeerConfigList
                peerConfigs={peerConfigs}
                setPeerConfigs={setPeerConfigs}
                maxRounds={maxRounds}
                setMaxRounds={setMaxRounds}
                forceServer={false}
                primaryThinkingLevel={aiThinkingLevel || defaultThinkingLevel}
              />
            )}
          </Section>

          <hr className="border-border-muted" />

          {/* Source Repositories */}
          <Section title="Source Repositories" dotColor="bg-signal-green">
            <div className="grid grid-cols-3 gap-3">
              <div className="col-span-2 space-y-1.5">
                <FieldLabel>Tests Repo URL</FieldLabel>
                <Input
                  placeholder="https://github.com/org/repo"
                  value={testsRepoUrl}
                  onChange={(e) => setTestsRepoUrl(e.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <FieldLabel>Ref / Branch</FieldLabel>
                <Input
                  placeholder="main"
                  value={testsRepoRef}
                  onChange={(e) => setTestsRepoRef(e.target.value)}
                />
              </div>
            </div>
            <div className="space-y-2" data-testid="analysis-repos-section">
              <FieldLabel>Analysis Repos</FieldLabel>
              <AdditionalReposList repos={analysisRepos} setRepos={setAnalysisRepos} />
            </div>
            <FixTargetReposField
              repos={fixTargetRepos}
              setRepos={setFixTargetRepos}
              includeAnalysisRepos={fixTargetIncludeAnalysisRepos}
              setIncludeAnalysisRepos={setFixTargetIncludeAnalysisRepos}
            />
          </Section>

          <hr className="border-border-muted" />

          {/* Jira Integration */}
          <Section title="Jira Integration" dotColor="bg-signal-orange">
            <div className="flex items-center justify-between">
              <span className="text-sm text-text-secondary">Enable Jira search</span>
              <Toggle checked={enableJira ?? false} onChange={(v) => { setEnableJira(v); setJiraUserToggled(true) }} label="Enable Jira search" />
            </div>
            {!enableJira ? null : (
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1.5">
                  <FieldLabel>Jira URL</FieldLabel>
                  <Input
                    placeholder="https://jira.example.com"
                    value={jiraUrl}
                    onChange={(e) => setJiraUrl(e.target.value)}
                  />
                </div>
                <div className="space-y-1.5">
                  <FieldLabel>Project Key</FieldLabel>
                  <Input
                    placeholder="PROJ"
                    value={jiraProjectKey}
                    onChange={(e) => setJiraProjectKey(e.target.value)}
                  />
                </div>
              </div>
            )}
          </Section>

          <hr className="border-border-muted" />

          {/* Tags */}
          <Section title="Tags" dotColor="bg-signal-blue">
            <div className="space-y-2">
              <label className="block font-display text-xs font-medium uppercase tracking-widest text-text-secondary">
                Tags <span className="text-text-tertiary font-normal normal-case tracking-normal">(optional)</span>
              </label>
              <div className="flex gap-2">
                <Input
                  value={tagInput}
                  onChange={(e) => setTagInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && tagInput.trim()) {
                      e.preventDefault()
                      const newTag = tagInput.trim().toLowerCase()
                      if (!tags.includes(newTag)) setTags([...tags, newTag])
                      setTagInput('')
                    }
                  }}
                  placeholder="Add tag and press Enter..."
                  className="h-10 font-mono flex-1"
                />
              </div>
              {tags.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {tags.map((tag) => (
                    <span key={tag} className="inline-flex items-center gap-1 rounded-full bg-signal-blue/10 px-2.5 py-0.5 text-xs font-medium text-signal-blue">
                      {tag}
                      <button
                        type="button"
                        onClick={() => setTags(tags.filter((t) => t !== tag))}
                        className="ml-0.5 hover:text-signal-red transition-colors"
                        aria-label={`Remove tag ${tag}`}
                      >
                        ×
                      </button>
                    </span>
                  ))}
                </div>
              )}
              <p className="text-xs text-text-tertiary">Categorize this analysis (e.g. regression, flaky, nightly).</p>
            </div>
          </Section>

          <hr className="border-border-muted" />

          {/* Greenwave / Waiver */}
          <Section title="Greenwave / Waiver" dotColor="bg-signal-green">
            <p className="text-xs text-text-tertiary">
              Optional WaiverDB metadata attached to this job so reviewed failures can be waived directly from the report.
            </p>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <div className="space-y-1.5">
                <FieldLabel htmlFor="waiver-subject-type">Subject type</FieldLabel>
                <Input
                  id="waiver-subject-type"
                  value={waiverSubjectType}
                  onChange={(e) => setWaiverSubjectType(e.target.value)}
                  placeholder="e.g. product-build"
                  className="font-mono"
                  aria-describedby={waiverValidationError ? 'waiver-validation-error' : undefined}
                />
              </div>
              <div className="space-y-1.5">
                <FieldLabel htmlFor="waiver-product-version">Product version</FieldLabel>
                <Input
                  id="waiver-product-version"
                  value={waiverProductVersion}
                  onChange={(e) => setWaiverProductVersion(e.target.value)}
                  placeholder="e.g. product-1.0"
                  className="font-mono"
                  aria-describedby={waiverValidationError ? 'waiver-validation-error' : undefined}
                />
              </div>
            </div>
            <div className="space-y-1.5">
              <FieldLabel htmlFor="waiver-subject-identifier">Subject identifier</FieldLabel>
              <Input
                id="waiver-subject-identifier"
                value={waiverSubjectIdentifier}
                onChange={(e) => setWaiverSubjectIdentifier(e.target.value)}
                placeholder="e.g. my-package-1.0.0-1"
                className="font-mono"
                aria-describedby={waiverValidationError ? 'waiver-validation-error' : undefined}
              />
            </div>
            <div className="space-y-1.5">
              <FieldLabel htmlFor="waiver-testcases">Testcases</FieldLabel>
              <Textarea
                id="waiver-testcases"
                rows={3}
                value={waiverTestcasesText}
                onChange={(e) => setWaiverTestcasesText(e.target.value)}
                placeholder="One testcase per line"
                className="rounded-md font-mono text-xs"
                aria-describedby={waiverValidationError ? 'waiver-validation-error' : 'waiver-testcases-hint'}
              />
              <p id="waiver-testcases-hint" className="text-xs text-text-tertiary">
                One testcase per line (duplicate lines are removed; max {MAX_GREENWAVE_TESTCASES}).
              </p>
            </div>
            {waiverValidationError && (
              <p id="waiver-validation-error" role="alert" className="text-xs text-signal-red">
                {waiverValidationError}
              </p>
            )}
          </Section>

          {inputMode === 'jenkins' && (
          <>
          <hr className="border-border-muted" />

          {/* Jenkins Artifacts */}
          <Section title="Jenkins Artifacts" dotColor="bg-signal-blue">
            <div className="flex items-center justify-between">
              <span className="text-sm text-text-secondary">Fetch build artifacts</span>
              <Toggle checked={getArtifacts} onChange={setGetArtifacts} label="Fetch build artifacts" />
            </div>
            {getArtifacts && (
              <div className="space-y-1.5">
                <FieldLabel>Max Size (MB)</FieldLabel>
                <Input
                  type="number"
                  min={1}
                  value={maxArtifactsSize ?? ''}
                  placeholder="50"
                  onChange={(e) => setMaxArtifactsSize(e.target.value ? toIntInRange(e.target.value, 1, 10000, 1) : undefined)}
                />
              </div>
            )}
          </Section>
          </>)}

          {inputMode === 'prow' && (
          <>
          <hr className="border-border-muted" />

          {/* Prow Artifacts */}
          <Section title="Build Artifacts" dotColor="bg-signal-blue">
            <div className="flex items-center justify-between">
              <span className="text-sm text-text-secondary">Fetch GCS build artifacts</span>
              <Toggle checked={getArtifacts} onChange={setGetArtifacts} label="Fetch GCS build artifacts" />
            </div>
          </Section>
          </>)}
        </div>

        {/* Footer */}
        <div className="flex items-center justify-between border-t border-border-default px-6 py-4">
          <div>
            {error && <p className="text-signal-red text-xs">{error}</p>}
            {aiUnavailable && canSubmit && <p role="alert" className="text-signal-amber text-xs">Select an available AI provider and model. Add your own key or ask an admin for server access.</p>}
          </div>
          <div className="flex items-center gap-3">
            <Button variant="outline" onClick={() => navigate('/')} disabled={submitting}>
              Cancel
            </Button>
            <Button onClick={handleSubmit} disabled={submitting || !canSubmit || !!aiUnavailable} className="gap-1.5">
              <Send className={`h-3.5 w-3.5 ${submitting ? 'animate-pulse' : ''}`} />
              {submitting ? 'Submitting…' : 'Submit Analysis'}
            </Button>
          </div>
        </div>
        </>)}
      </div>
    </div>
  )
}
