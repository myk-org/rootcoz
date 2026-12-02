import { childJobHashId } from '@/lib/childJobHash'
import { findChildNode } from '@/lib/failureKeys'
import { reviewKey } from '@/lib/reviewKey'
import { resolveBuildDisplayId, sanitizeHttpHref } from '@/lib/utils'
import type { AnalysisResult, Capabilities, ChildJobAnalysis, JobMetadata, ReviewState, TrackedInEntry } from '@/types'

export interface GreenwaveDefaults {
  subjectIdentifier: string
  testcase: string
  productVersion: string
  waiverComment: string
}

export interface ResolveGreenwaveDefaultsParams {
  result?: AnalysisResult | null
  metadata?: JobMetadata | null
  childMetadata?: Record<string, JobMetadata> | null
  greenwaveTagVars?: Record<string, string> | null
  trackedIn?: Record<string, TrackedInEntry[]> | null
  capabilities?: Capabilities | null
  childJobName?: string
  childBuildNumber?: number
}

export interface ComposeGreenwaveCommentPreviewParams {
  username?: string | null
  comment?: string | null
  result?: AnalysisResult | null
  classifications?: Record<string, string> | null
  reviews?: Record<string, ReviewState> | null
  childJobName?: string
  childBuildNumber?: number
}

function hasMetadataDimension(meta: JobMetadata | null | undefined): meta is JobMetadata {
  if (!meta) return false
  return Boolean(meta.team?.trim() || meta.tier?.trim() || meta.version?.trim())
}

/**
 * Render a Greenwave default template against scope + tag variables.
 * Fails closed: if ANY `{name}` placeholder (`[a-z][a-z0-9_]*`) is missing from
 * `vars` or resolves to an empty string, returns `''` so callers never emit
 * literal `{release}` placeholders or half-rendered identifiers.
 */
export function renderGreenwaveTemplate(
  template: string | undefined,
  vars: Record<string, string>,
): string {
  const trimmed = (template ?? '').trim()
  if (!trimmed) return ''

  let missing = false
  const rendered = trimmed.replace(/\{([a-z][a-z0-9_]*)\}/g, (_match, name: string) => {
    const value = Object.hasOwn(vars, name) ? (vars[name] ?? '').trim() : ''
    if (!value) {
      missing = true
      return ''
    }
    return value
  })

  return missing ? '' : rendered.trim()
}

function collectScopedTrackedInUrls(
  result: AnalysisResult | null | undefined,
  trackedIn: Record<string, TrackedInEntry[]> | null | undefined,
  childJobName?: string,
  childBuildNumber?: number,
): string[] {
  if (!result || !trackedIn) return []

  const failures = childJobName
    ? (findChildNode(result.child_job_analyses ?? [], childJobName, childBuildNumber)?.failures ?? [])
    : (result.failures ?? [])

  const urls: string[] = []
  const seen = new Set<string>()
  const addEntries = (entries: TrackedInEntry[] | undefined) => {
    for (const entry of entries ?? []) {
      const url = sanitizeHttpHref(entry.tracked_in_url?.trim())
      if (url && !seen.has(url)) {
        seen.add(url)
        urls.push(url)
      }
    }
  }

  for (const failure of failures) {
    if (childJobName) {
      addEntries(trackedIn[reviewKey(failure.test_name, childJobName, childBuildNumber)])
      if (childBuildNumber != null && childBuildNumber !== 0) {
        addEntries(trackedIn[reviewKey(failure.test_name, childJobName, 0)])
      }
    } else {
      addEntries(trackedIn[reviewKey(failure.test_name)])
    }
  }

  return urls
}

function childReportAnchor(
  children: ChildJobAnalysis[] | undefined,
  childJobName: string,
  childBuildNumber?: number,
): string {
  const targetBuild = childBuildNumber ?? 0
  const walk = (nodes: ChildJobAnalysis[] | undefined, parentHashId?: string): string | null => {
    for (const node of nodes ?? []) {
      const hasValidIdentity = Boolean(node.job_name) && node.build_number != null
      const hashId = hasValidIdentity
        ? childJobHashId(node.job_name, node.build_number, parentHashId)
        : undefined
      if (node.job_name === childJobName && (targetBuild === 0 || node.build_number === targetBuild)) {
        return hashId ?? childJobHashId(childJobName, targetBuild)
      }
      const nested = walk(node.failed_children, hashId)
      if (nested) {
        return hasValidIdentity ? nested : childJobHashId(childJobName, targetBuild)
      }
    }
    return null
  }
  return walk(children) ?? childJobHashId(childJobName, targetBuild)
}

/**
 * Resolve editable defaults for the 4 mandatory Greenwave WaiverDB fields,
 * mirroring the backend's `resolve_greenwave_defaults` precedence 1:1.
 */
export function resolveGreenwaveDefaults({
  result,
  metadata,
  childMetadata,
  greenwaveTagVars,
  trackedIn,
  capabilities,
  childJobName,
  childBuildNumber,
}: ResolveGreenwaveDefaultsParams): GreenwaveDefaults {
  const scopedChildJob = (childJobName ?? '').trim()
  const job_name = (scopedChildJob || result?.job_name || '').trim()
  const build_number = scopedChildJob
    ? childBuildNumber != null && childBuildNumber > 0
      ? String(childBuildNumber)
      : ''
    : (resolveBuildDisplayId(result) ?? '').trim()
  // Mirror backend `_build_export_context`: child row with any declared dimension
  // (team/tier/version) replaces parent metadata; label-only or absent rows fall back.
  const childRow =
    scopedChildJob && childMetadata && Object.hasOwn(childMetadata, scopedChildJob)
      ? childMetadata[scopedChildJob]
      : undefined
  const effectiveMetadata = hasMetadataDimension(childRow) ? childRow : metadata
  const team = (effectiveMetadata?.team || '').trim()
  const tier = (effectiveMetadata?.tier || '').trim()
  const version = (effectiveMetadata?.version || '').trim()

  const vars: Record<string, string> = {
    ...(greenwaveTagVars ?? {}),
    job_name,
    build_number,
    team,
    tier,
    version,
  }
  const templates = capabilities?.greenwave_defaults

  // Fail closed for gating identifiers: never fabricate NVR/testcase/product_version
  // from job_name or metadata when server templates are unset or unresolved.
  const subjectIdentifier = renderGreenwaveTemplate(templates?.subject_identifier, vars)
  const testcase = renderGreenwaveTemplate(templates?.testcase, vars)
  const productVersion = renderGreenwaveTemplate(templates?.product_version, vars)

  const trackedUrls = collectScopedTrackedInUrls(
    result,
    trackedIn,
    scopedChildJob || undefined,
    childBuildNumber,
  )
  const baseUrl = (sanitizeHttpHref(capabilities?.public_base_url?.trim()) ?? '').replace(/\/+$/, '')
  const jobId = (result?.job_id ?? '').trim()
  const reportUrl =
    baseUrl && jobId
      ? `${baseUrl}/results/${jobId}${scopedChildJob ? `#${childReportAnchor(result?.child_job_analyses, scopedChildJob, childBuildNumber)}` : ''}`
      : ''

  const waiverComment =
    renderGreenwaveTemplate(templates?.waiver_comment, vars) ||
    (trackedUrls.length > 0 ? `Tracked in ${trackedUrls.join(', ')}` : '') ||
    (reportUrl ? `Reviewed in RootCoz: ${reportUrl}` : '') ||
    (job_name ? `Reviewed in RootCoz (${build_number ? `${job_name} #${build_number}` : job_name})` : '')

  return {
    subjectIdentifier,
    testcase,
    productVersion,
    waiverComment,
  }
}

/**
 * Compose the live WaiverDB comment string, mirroring backend
 * `GreenwaveExporter.push()` attribution format 1:1.
 */
export function composeGreenwaveCommentPreview({
  username,
  comment,
  result,
  classifications,
  reviews,
  childJobName,
  childBuildNumber,
}: ComposeGreenwaveCommentPreviewParams): string {
  const scopedChildJob = (childJobName ?? '').trim()
  const failures = scopedChildJob
    ? (findChildNode(result?.child_job_analyses ?? [], scopedChildJob, childBuildNumber)?.failures ?? [])
    : (result?.failures ?? [])

  const effectiveClassifications: string[] = []
  const seenClassifications = new Set<string>()
  const humanReviewers: string[] = []
  const seenReviewers = new Set<string>()

  for (const failure of failures) {
    const exactKey = scopedChildJob
      ? reviewKey(failure.test_name, scopedChildJob, childBuildNumber)
      : reviewKey(failure.test_name)
    const wildcardKey =
      scopedChildJob && childBuildNumber != null && childBuildNumber !== 0
        ? reviewKey(failure.test_name, scopedChildJob, 0)
        : undefined

    const exactCls = (
      classifications && Object.hasOwn(classifications, exactKey) ? classifications[exactKey] ?? '' : ''
    ).trim()
    const wildcardCls = (
      wildcardKey && classifications && Object.hasOwn(classifications, wildcardKey)
        ? classifications[wildcardKey] ?? ''
        : ''
    ).trim()
    const rawCls = (exactCls || wildcardCls || failure.analysis?.classification || '').trim().toUpperCase()
    if (rawCls && !seenClassifications.has(rawCls)) {
      seenClassifications.add(rawCls)
      effectiveClassifications.push(rawCls)
    }

    const exactReview = reviews && Object.hasOwn(reviews, exactKey) ? reviews[exactKey] : undefined
    const wildcardReview =
      wildcardKey && reviews && Object.hasOwn(reviews, wildcardKey) ? reviews[wildcardKey] : undefined
    const activeReview =
      exactReview?.reviewed && exactReview.username?.trim()
        ? exactReview
        : wildcardReview?.reviewed && wildcardReview.username?.trim()
          ? wildcardReview
          : undefined
    const reviewer = (activeReview?.username ?? '').trim()
    if (reviewer && reviewer !== 'rootcoz-ai' && !seenReviewers.has(reviewer)) {
      seenReviewers.add(reviewer)
      humanReviewers.push(reviewer)
    }
  }

  const classificationsStr = effectiveClassifications.join(', ') || 'UNCLASSIFIED'
  const reviewersStr = humanReviewers.join(', ') || '<reviewer>'
  const displayComment = (comment ?? '').replace(/\s+/g, ' ').trim() || '<comment>'
  const actor = (username ?? '').trim() || 'rootcoz'

  return `${actor}: ${displayComment} — rootcoz: ${classificationsStr}, reviewed by ${reviewersStr}`
}
