import { childJobHashId } from '@/lib/childJobHash'
import { findChildNode } from '@/lib/failureKeys'
import { reviewKey } from '@/lib/reviewKey'
import { resolveBuildDisplayId, sanitizeHttpHref } from '@/lib/utils'
import type { AnalysisResult, Capabilities, ChildJobAnalysis, JobMetadata, TrackedInEntry } from '@/types'

export const GREENWAVE_TEMPLATE_VARS = new Set([
  'job_name',
  'build_number',
  'team',
  'tier',
  'version',
])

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
  trackedIn?: Record<string, TrackedInEntry[]> | null
  capabilities?: Capabilities | null
  childJobName?: string
  childBuildNumber?: number
}

function hasMetadataDimension(meta: JobMetadata | null | undefined): meta is JobMetadata {
  if (!meta) return false
  return Boolean(meta.team?.trim() || meta.tier?.trim() || meta.version?.trim())
}

/**
 * Render a Greenwave default template against known scope variables.
 * Any known placeholder (`GREENWAVE_TEMPLATE_VARS`) with an empty value
 * invalidates the template and returns `''` so callers fall through to the
 * next fallback instead of producing a broken partial string. Unknown
 * `{foo}` placeholders stay literal.
 */
export function renderGreenwaveTemplate(
  template: string | undefined,
  vars: Record<string, string>,
): string {
  const trimmed = (template ?? '').trim()
  if (!trimmed) return ''

  let missing = false
  const rendered = trimmed.replace(/\{([a-z_]+)\}/g, (match, name: string) => {
    if (!GREENWAVE_TEMPLATE_VARS.has(name)) return match
    const value = (vars[name] ?? '').trim()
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

  const vars = { job_name, build_number, team, tier, version }
  const templates = capabilities?.greenwave_defaults

  const subjectIdentifier =
    renderGreenwaveTemplate(templates?.subject_identifier, vars) ||
    (job_name && build_number ? `${job_name}-${build_number}` : job_name)

  const testcase = renderGreenwaveTemplate(templates?.testcase, vars) || job_name

  const productVersion = renderGreenwaveTemplate(templates?.product_version, vars) || version || job_name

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
