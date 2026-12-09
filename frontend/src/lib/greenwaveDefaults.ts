import { childJobHashId } from '@/lib/childJobHash'
import { findChildNode } from '@/lib/failureKeys'
import { reviewKey } from '@/lib/reviewKey'
import { resolveBuildDisplayId, sanitizeHttpHref } from '@/lib/utils'
import type { AnalysisResult, Capabilities, ChildJobAnalysis, JobMetadata, ReviewState } from '@/types'

export interface GreenwaveDefaults {
  subjectIdentifier: string
  testcase: string
  productVersion: string
  waiverComment: string
}

export interface GreenwaveUnresolvedTemplates {
  subjectIdentifier: string | null
  testcase: string | null
  productVersion: string | null
}

export interface ResolveGreenwaveDefaultsParams {
  result?: AnalysisResult | null
  metadata?: JobMetadata | null
  childMetadata?: Record<string, JobMetadata> | null
  greenwaveTagVars?: Record<string, string> | null
  capabilities?: Capabilities | null
  childJobName?: string
  childBuildNumber?: number
}

export interface ComposeGreenwaveCommentPreviewParams {
  username?: string | null
  comment?: string | null
  result?: AnalysisResult | null
  capabilities?: Capabilities | null
  classifications?: Record<string, string> | null
  reviews?: Record<string, ReviewState> | null
  childJobName?: string
  childBuildNumber?: number
}

// ANSI CSI (ESC [ ... final) and OSC (ESC ] ... BEL|ST) escape sequences.
// eslint-disable-next-line no-control-regex
const ANSI_SEQUENCE_RE = /\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))/g
// ASCII control characters (C0/DEL) + Unicode control/invisible/bidi format characters.
// eslint-disable-next-line no-control-regex
const CONTROL_AND_INVISIBLE_RE = /[\x00-\x1f\x7f\p{Cc}\p{Cf}]/gu
// Control, invisible/bidi, and Unicode line/paragraph separators rejected in raw URL/jobId inputs.
// eslint-disable-next-line no-control-regex
const RAW_URL_FORBIDDEN_RE = /[\x00-\x1f\x7f\p{Cc}\p{Cf}\u2028\u2029]/u
// Any whitespace or control/format character — rejected before WHATWG URL parsing can strip/encode it.
// eslint-disable-next-line no-control-regex
const URL_WHITESPACE_OR_CONTROL_RE = /[\s\x00-\x1f\x7f\p{Cc}\p{Cf}]/u
// Horizontal whitespace (spaces, tabs, Unicode spaces, etc. — excluding LF/CR/BOM)
// collapsed per line in free-text gating comments while preserving intentional `\n`.
const HORIZONTAL_WHITESPACE_RE = /(?:[^\S\n\r\ufeff]|\u0085)+/gu
// Path-breaking / URL-delimiter characters forbidden in a single /results/<jobId> segment.
const JOB_ID_FORBIDDEN_RE = /[/?#\\@%]/
// http(s):// and git:// URLs in free text / gating identifiers (mirrors backend _URL_IN_TEXT).
const URL_IN_TEXT_RE = /(?:https?|git):\/\/[^\s"'<>`]+/gi

function stripUrlUserinfo(url: string): string {
  const schemeEnd = url.indexOf('://')
  if (schemeEnd === -1) return url
  const authorityStart = schemeEnd + 3
  const rest = url.slice(authorityStart)
  const delimOffset = rest.search(/[/?#\\]/)
  const authorityEnd = delimOffset === -1 ? url.length : authorityStart + delimOffset
  const authority = url.slice(authorityStart, authorityEnd)
  const atIndex = authority.lastIndexOf('@')
  if (atIndex === -1) return url
  return `${url.slice(0, authorityStart)}${authority.slice(atIndex + 1)}${url.slice(authorityEnd)}`
}

function stripUrlUserinfoInText(text: string): string {
  if (!text) return text
  return text.replace(URL_IN_TEXT_RE, stripUrlUserinfo)
}

/**
 * Strip ANSI CSI/OSC sequences BEFORE control/invisible/bidi chars so sequences
 * like `\x1b[31m` leave no `[31m` residue.
 */
function stripGatingText(value: string | null | undefined): string {
  if (!value) return ''
  return value.replace(ANSI_SEQUENCE_RE, '').replace(CONTROL_AND_INVISIBLE_RE, '')
}

function sanitizeGatingIdentifier(value: string | null | undefined): string {
  const cleaned = stripGatingText(value).trim()
  return cleaned ? stripUrlUserinfoInText(cleaned) : ''
}

function sanitizeGatingFreeTextLine(line: string): string {
  // Collapse horizontal whitespace (e.g. tabs) before stripping Cc so words never glue together.
  const normalized = line
    .replace(HORIZONTAL_WHITESPACE_RE, ' ')
    .replace(CONTROL_AND_INVISIBLE_RE, '')
    .replace(/ +/g, ' ')
    .trim()
  return normalized ? stripUrlUserinfoInText(normalized) : ''
}

function sanitizeGatingFreeText(value: string | null | undefined): string {
  if (!value) return ''
  // Strip ANSI CSI/OSC sequences before splitting so cross-line OSC sequences leave no residue.
  const stripped = value.replace(ANSI_SEQUENCE_RE, '')
  const lines: string[] = []
  for (const rawLine of stripped.replace(/\r\n?/g, '\n').split('\n')) {
    const cleaned = sanitizeGatingFreeTextLine(rawLine)
    if (cleaned) {
      lines.push(cleaned)
    } else if (lines.length > 0 && lines[lines.length - 1] !== '') {
      lines.push('')
    }
  }
  if (lines[lines.length - 1] === '') {
    lines.pop()
  }
  return lines.join('\n')
}

function parseStrictHttpUrl(raw: string): URL | null {
  if (!raw || URL_WHITESPACE_OR_CONTROL_RE.test(raw)) return null
  try {
    const parsed = new URL(raw)
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null
    if (!parsed.hostname) return null
    if (parsed.username !== '' || parsed.password !== '') return null
    return parsed
  } catch {
    return null
  }
}

function hasMetadataDimension(meta: JobMetadata | null | undefined): meta is JobMetadata {
  if (!meta) return false
  return Boolean(
    sanitizeGatingIdentifier(meta.team) ||
      sanitizeGatingIdentifier(meta.tier) ||
      sanitizeGatingIdentifier(meta.version),
  )
}

const GREENWAVE_TEMPLATE_PLACEHOLDER_RE = /\{([a-z][a-z0-9_]*)\}/g
// Mirrors backend `_LITERAL_PLACEHOLDER_RE`: catches uppercase placeholders like `{TAG}` / `{VER}` too.
const GREENWAVE_LITERAL_PLACEHOLDER_RE = /\{([A-Za-z][A-Za-z0-9_]*)\}/g
// Pure metadata-derived vars that cannot come from a build tag.
// (`{ver}` is excluded because it can be supplied by either a build tag or job metadata `version`.)
const METADATA_ONLY_TEMPLATE_VARS = new Set([
  'job_name',
  'build_number',
  'team',
  'tier',
  'version',
])

/** Trim each entry, skip empty strings, and preserve first-occurrence order. */
export function dedupeStrings(values: readonly string[]): string[] {
  const seen = new Set<string>()
  const result: string[] = []
  for (const raw of values) {
    const trimmed = raw.trim()
    if (trimmed && !seen.has(trimmed)) {
      seen.add(trimmed)
      result.push(trimmed)
    }
  }
  return result
}

function placeholderValue(vars: Record<string, string>, name: string): string {
  return Object.hasOwn(vars, name) ? (vars[name] ?? '').trim() : ''
}

function extractPlaceholders(value: string | null | undefined, pattern: RegExp): string[] {
  const trimmed = (value ?? '').trim()
  if (!trimmed) return []

  const found: string[] = []
  const seen = new Set<string>()
  for (const match of trimmed.matchAll(pattern)) {
    const name = match[1]
    if (!name || seen.has(name)) continue
    seen.add(name)
    found.push(name)
  }
  return found
}

/**
 * Return true when any placeholder name can be satisfied by a build tag (i.e.
 * a lowercase template variable not limited to built-in job/metadata-only
 * variables; uppercase tokens like `{TAG}` cannot be filled by a build tag).
 */
export function placeholdersNeedBuildTag(placeholders: readonly string[]): boolean {
  return placeholders.some(
    (name) => !METADATA_ONLY_TEMPLATE_VARS.has(name) && /^[a-z][a-z0-9_]*$/.test(name),
  )
}

/**
 * Return the deduplicated list of `{name}` placeholder names literally present
 * in `value`, in order of appearance (including uppercase tokens like `{TAG}`).
 */
export function findLiteralPlaceholders(value: string | null | undefined): string[] {
  return extractPlaceholders(value, GREENWAVE_LITERAL_PLACEHOLDER_RE)
}

/**
 * Return the deduplicated list of `{name}` placeholders in `template` that are
 * missing from `vars` or resolve to an empty/whitespace string, in order of
 * appearance. Returns `[]` when the template is empty or all placeholders resolve.
 */
export function findUnresolvedTemplatePlaceholders(
  template: string | null | undefined,
  vars: Record<string, string>,
): string[] {
  return extractPlaceholders(template, GREENWAVE_TEMPLATE_PLACEHOLDER_RE).filter(
    (name) => !placeholderValue(vars, name),
  )
}

/**
 * Render an editable draft from a Greenwave template: substitutes any `{name}`
 * placeholder that resolves via `vars`, while keeping unresolved `{name}`
 * tokens verbatim so the user sees the expected format directly in the input.
 */
export function renderGreenwaveTemplateDraft(
  template: string | null | undefined,
  vars: Record<string, string>,
): string {
  const trimmed = (template ?? '').trim()
  if (!trimmed) return ''

  return trimmed
    .replace(GREENWAVE_TEMPLATE_PLACEHOLDER_RE, (match, name: string) => {
      const value = placeholderValue(vars, name)
      return value || match
    })
    .trim()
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
  const rendered = trimmed.replace(GREENWAVE_TEMPLATE_PLACEHOLDER_RE, (_match, name: string) => {
    const value = placeholderValue(vars, name)
    if (!value) {
      missing = true
      return ''
    }
    return value
  })

  return missing ? '' : rendered.trim()
}

function childReportAnchor(
  children: ChildJobAnalysis[] | undefined,
  childJobName: string,
  childBuildNumber?: number,
): string {
  const targetBuild =
    childBuildNumber != null && Number.isFinite(childBuildNumber) && childBuildNumber > 0
      ? childBuildNumber
      : 0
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

interface GreenwaveScopeIdentity {
  scopedChildJob: string
  job_name: string
  build_number: string
}

function resolveScopeIdentity(
  result: AnalysisResult | null | undefined,
  childJobName?: string,
  childBuildNumber?: number,
): GreenwaveScopeIdentity {
  const scopedChildJob = sanitizeGatingIdentifier(childJobName)
  const job_name = scopedChildJob || sanitizeGatingIdentifier(result?.job_name)
  let build_number: string
  if (scopedChildJob) {
    build_number =
      childBuildNumber != null && Number.isFinite(childBuildNumber) && childBuildNumber > 0
        ? String(childBuildNumber)
        : ''
  } else {
    const rawBuild = sanitizeGatingIdentifier(resolveBuildDisplayId(result))
    build_number = rawBuild === '0' ? '' : rawBuild
  }
  return { scopedChildJob, job_name, build_number }
}

function resolveReportUrl(
  result: AnalysisResult | null | undefined,
  capabilities: Capabilities | null | undefined,
  scopedChildJob: string,
  childBuildNumber?: number,
): string {
  const rawBase = capabilities?.public_base_url
  if (!rawBase || RAW_URL_FORBIDDEN_RE.test(rawBase)) return ''
  const trimmedBase = rawBase.trim()
  if (!trimmedBase || URL_WHITESPACE_OR_CONTROL_RE.test(trimmedBase) || trimmedBase.includes('\\')) {
    return ''
  }
  const sanitizedBase = sanitizeHttpHref(trimmedBase)
  if (!sanitizedBase) return ''
  const baseParsed = parseStrictHttpUrl(sanitizedBase)
  if (!baseParsed || baseParsed.search || baseParsed.hash) return ''
  const baseUrl = baseParsed.toString().replace(/\/+$/, '')

  const rawJobId = result?.job_id ?? ''
  if (!rawJobId || RAW_URL_FORBIDDEN_RE.test(rawJobId)) return ''
  const jobId = sanitizeGatingIdentifier(rawJobId)
  if (
    !jobId ||
    jobId === '.' ||
    jobId === '..' ||
    URL_WHITESPACE_OR_CONTROL_RE.test(jobId) ||
    JOB_ID_FORBIDDEN_RE.test(jobId)
  ) {
    return ''
  }

  const anchor = scopedChildJob
    ? childReportAnchor(result?.child_job_analyses, scopedChildJob, childBuildNumber)
    : ''
  const candidate = anchor
    ? `${baseUrl}/results/${jobId}#${anchor}`
    : `${baseUrl}/results/${jobId}`
  const finalParsed = parseStrictHttpUrl(candidate)
  return finalParsed ? finalParsed.toString() : ''
}

function resolveTemplateOrFallback(
  template: string | undefined,
  vars: Record<string, string>,
  fallback: string,
): string {
  // Mirror backend 1:1: only apply generic fallback when template is unset/blank.
  // An explicitly configured template that fails to resolve fails closed ('').
  const cleanedTemplate = sanitizeGatingIdentifier(template)
  if (cleanedTemplate) {
    return sanitizeGatingIdentifier(renderGreenwaveTemplate(cleanedTemplate, vars))
  }
  return sanitizeGatingIdentifier(fallback)
}

interface GreenwaveTemplateContext {
  job_name: string
  build_number: string
  version: string
  tag: string
  vars: Record<string, string>
}

function buildGreenwaveTemplateContext({
  result,
  metadata,
  childMetadata,
  greenwaveTagVars,
  childJobName,
  childBuildNumber,
}: ResolveGreenwaveDefaultsParams): GreenwaveTemplateContext {
  const { scopedChildJob, job_name, build_number } = resolveScopeIdentity(
    result,
    childJobName,
    childBuildNumber,
  )
  // Mirror backend `_build_export_context`: child row with any declared dimension
  // (team/tier/version) replaces parent metadata; label-only or absent rows fall back.
  const childRow =
    scopedChildJob && childMetadata && Object.hasOwn(childMetadata, scopedChildJob)
      ? childMetadata[scopedChildJob]
      : undefined
  const effectiveMetadata = hasMetadataDimension(childRow) ? childRow : metadata
  const team = sanitizeGatingIdentifier(effectiveMetadata?.team)
  const tier = sanitizeGatingIdentifier(effectiveMetadata?.tier)
  const version = sanitizeGatingIdentifier(effectiveMetadata?.version)

  const sanitizedTagVars: Record<string, string> = {}
  if (greenwaveTagVars) {
    for (const [key, rawVal] of Object.entries(greenwaveTagVars)) {
      const cleaned = sanitizeGatingIdentifier(rawVal)
      if (cleaned) {
        sanitizedTagVars[key] = cleaned
      }
    }
  }
  const tag = Object.hasOwn(sanitizedTagVars, 'tag') ? sanitizedTagVars.tag : ''
  const effectiveVer =
    (Object.hasOwn(sanitizedTagVars, 'ver') ? sanitizedTagVars.ver : '') ||
    version.replace(/^[vV]+/, '').trim()

  const vars: Record<string, string> = {
    ...sanitizedTagVars,
    job_name,
    build_number,
    team,
    tier,
    version,
    ver: effectiveVer,
  }

  return { job_name, build_number, version, tag, vars }
}

function inspectUnresolvedTemplate(
  template: string | undefined,
  vars: Record<string, string>,
): string | null {
  const cleanedTemplate = sanitizeGatingIdentifier(template)
  if (!cleanedTemplate) return null
  if (findUnresolvedTemplatePlaceholders(cleanedTemplate, vars).length === 0) return null
  return renderGreenwaveTemplateDraft(cleanedTemplate, vars)
}

/**
 * Inspect explicitly configured Server Settings templates for each required
 * Greenwave field and report any that failed to resolve due to missing
 * placeholder values.
 */
export function resolveGreenwaveUnresolvedTemplates(
  params: ResolveGreenwaveDefaultsParams,
): GreenwaveUnresolvedTemplates {
  const { vars } = buildGreenwaveTemplateContext(params)
  const templates = params.capabilities?.greenwave_defaults
  return {
    subjectIdentifier: inspectUnresolvedTemplate(templates?.subject_identifier, vars),
    testcase: inspectUnresolvedTemplate(templates?.testcase, vars),
    productVersion: inspectUnresolvedTemplate(templates?.product_version, vars),
  }
}

/**
 * Resolve editable defaults for the Greenwave WaiverDB fields (3 required gating
 * identifiers + optional waiver comment), mirroring backend
 * `resolve_greenwave_defaults` precedence 1:1.
 */
export function resolveGreenwaveDefaults(
  params: ResolveGreenwaveDefaultsParams,
): GreenwaveDefaults {
  const { job_name, build_number, version, tag, vars } = buildGreenwaveTemplateContext(params)
  const templates = params.capabilities?.greenwave_defaults

  const fallbackSubject =
    tag || (job_name && build_number ? `${job_name}-${build_number}` : job_name)
  const subjectIdentifier = resolveTemplateOrFallback(
    templates?.subject_identifier,
    vars,
    fallbackSubject,
  )
  const testcase = resolveTemplateOrFallback(templates?.testcase, vars, job_name)
  const productVersion = resolveTemplateOrFallback(templates?.product_version, vars, version)
  const cleanedWaiverTemplate = sanitizeGatingFreeText(templates?.waiver_comment)
  const waiverComment = cleanedWaiverTemplate
    ? sanitizeGatingFreeText(renderGreenwaveTemplate(cleanedWaiverTemplate, vars))
    : ''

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
  capabilities,
  classifications,
  reviews,
  childJobName,
  childBuildNumber,
}: ComposeGreenwaveCommentPreviewParams): string {
  const { scopedChildJob, job_name, build_number } = resolveScopeIdentity(
    result,
    childJobName,
    childBuildNumber,
  )
  const reportUrl = resolveReportUrl(result, capabilities, scopedChildJob, childBuildNumber)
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

    const exactCls = sanitizeGatingIdentifier(
      classifications && Object.hasOwn(classifications, exactKey) ? classifications[exactKey] : undefined,
    )
    const wildcardCls = sanitizeGatingIdentifier(
      wildcardKey && classifications && Object.hasOwn(classifications, wildcardKey)
        ? classifications[wildcardKey]
        : undefined,
    )
    const rawCls = (
      exactCls ||
      wildcardCls ||
      sanitizeGatingIdentifier(failure.analysis?.classification)
    ).toUpperCase()
    if (rawCls && !seenClassifications.has(rawCls)) {
      seenClassifications.add(rawCls)
      effectiveClassifications.push(rawCls)
    }

    const exactReview = reviews && Object.hasOwn(reviews, exactKey) ? reviews[exactKey] : undefined
    const wildcardReview =
      wildcardKey && reviews && Object.hasOwn(reviews, wildcardKey) ? reviews[wildcardKey] : undefined
    const exactReviewer = exactReview?.reviewed ? sanitizeGatingIdentifier(exactReview.username) : ''
    const wildcardReviewer = wildcardReview?.reviewed
      ? sanitizeGatingIdentifier(wildcardReview.username)
      : ''
    const reviewer = exactReviewer || wildcardReviewer
    if (reviewer && reviewer !== 'rootcoz-ai' && !seenReviewers.has(reviewer)) {
      seenReviewers.add(reviewer)
      humanReviewers.push(reviewer)
    }
  }

  const classificationsStr = effectiveClassifications.join(', ') || 'UNCLASSIFIED'
  const reviewersStr = humanReviewers.join(', ') || '<reviewer>'
  const actor = sanitizeGatingIdentifier(username) || 'rootcoz'
  const sourceRef = reportUrl
    ? `Reviewed in RootCoz: ${reportUrl}`
    : job_name
      ? build_number
        ? `Reviewed in RootCoz (${job_name} #${build_number})`
        : `Reviewed in RootCoz (${job_name})`
      : 'Reviewed in RootCoz'
  const baseComment = [
    `Pushed by: ${actor}. Reviewed by: ${reviewersStr}.`,
    `${sourceRef}.`,
    `Classification: ${classificationsStr}.`,
  ].join('\n')
  const extraComment = sanitizeGatingFreeText(comment)
  const rawComment = extraComment ? `${baseComment}\n${extraComment}` : baseComment
  return sanitizeGatingFreeText(rawComment) || baseComment
}
