import { PROW_BUILD_ID_RE, PROW_JOB_NAME_RE } from '@/lib/utils'

export interface ParsedJenkinsJobUrl {
  type: 'jenkins'
  jenkinsUrl: string
  jobName: string
  buildNumber: number
}

export interface ParsedProwJobUrl {
  type: 'prow'
  prowUrl: string
  gcsBucket: string
  gcsPrefix: string
  prowJobName: string
  buildId: string
}

export type ParsedJobUrl = ParsedJenkinsJobUrl | ParsedProwJobUrl

const WHITESPACE_OR_CONTROL_RE = /\s|\p{Cc}|\p{Cf}/u
const CONTROL_OR_FORMAT_RE = /[\p{Cc}\p{Cf}]/u
const HTTP_SCHEME_PREFIX_RE = /^https?:\/\//i
const GCS_BUCKET_RE = /^[a-z0-9][a-z0-9._-]*$/
const GCS_PREFIX_RE = /^[a-zA-Z0-9][a-zA-Z0-9/_.-]*$/
const PR_NUM_RE = /^[0-9]+$/
const POSITIVE_INT_RE = /^[1-9][0-9]*$/
const JENKINS_CONTEXT_FORBIDDEN_RE = /\s|[?#]/
const PROW_BUILD_FILES = new Set([
  'build-log.txt',
  'started.json',
  'finished.json',
  'prowjob.json',
  'podinfo.json',
  'clone-records.json',
  'clone-log.txt',
])

function safeDecodeSegment(seg: string): string | null {
  if (!seg) return null
  let decoded: string
  try {
    decoded = decodeURIComponent(seg)
  } catch {
    return null
  }
  if (!decoded || decoded === '.' || decoded === '..') return null
  if (decoded.includes('/') || decoded.includes('\\')) return null
  if (CONTROL_OR_FORMAT_RE.test(decoded)) return null
  return decoded
}

function extractValidatedRawSegments(trimmed: string): string[] | null {
  const headEnd = trimmed.search(/[?#]/)
  const head = headEnd === -1 ? trimmed : trimmed.slice(0, headEnd)
  if (!HTTP_SCHEME_PREFIX_RE.test(head)) return null
  // Reject raw backslashes before WHATWG URL normalization can rewrite them to '/'.
  if (head.includes('\\')) return null

  const schemeEnd = head.indexOf('://') + 3
  const firstSlash = head.indexOf('/', schemeEnd)
  if (firstSlash === -1) return null

  const strippedPath = head.slice(firstSlash).replace(/^\/+|\/+$/g, '')
  if (!strippedPath) return null

  const segments: string[] = []
  for (const rawSeg of strippedPath.split('/')) {
    const decoded = safeDecodeSegment(rawSeg)
    if (decoded === null) return null
    segments.push(decoded)
  }
  return segments
}

function parseProwSegments(
  url: URL,
  segments: string[],
  shape: { isDirectGcs: boolean; isViewGs: boolean; isGcsWeb: boolean },
): ParsedProwJobUrl | null {
  if (url.protocol !== 'https:') return null

  let prowUrl = ''
  let bucket: string | undefined
  let prefixSegments: string[]
  let requireKnownRoot = true

  if (shape.isDirectGcs) {
    if (url.port !== '') return null
    bucket = segments[0]
    prefixSegments = segments.slice(1)
  } else if (shape.isViewGs) {
    prowUrl = url.origin
    bucket = segments[2]
    prefixSegments = segments.slice(3)
    requireKnownRoot = false
  } else if (shape.isGcsWeb) {
    bucket = segments[1]
    prefixSegments = segments.slice(2)
  } else {
    return null
  }

  if (!bucket || !GCS_BUCKET_RE.test(bucket)) return null

  let matchedSegments: string[] | null = null
  let prowJobName = ''
  let buildId = ''

  if (prefixSegments[0] === 'logs') {
    if (prefixSegments.length < 3) return null
    prowJobName = prefixSegments[1]
    buildId = prefixSegments[2]
    matchedSegments = prefixSegments.slice(0, 3)
  } else if (prefixSegments[0] === 'pr-logs') {
    if (prefixSegments[1] !== 'pull') return null
    if (prefixSegments[2] === 'batch' || (prefixSegments[2] && PR_NUM_RE.test(prefixSegments[2]))) {
      if (prefixSegments.length < 5) return null
      prowJobName = prefixSegments[3]
      buildId = prefixSegments[4]
      matchedSegments = prefixSegments.slice(0, 5)
    } else if (prefixSegments.length >= 6 && PR_NUM_RE.test(prefixSegments[3])) {
      prowJobName = prefixSegments[4]
      buildId = prefixSegments[5]
      matchedSegments = prefixSegments.slice(0, 6)
    } else {
      return null
    }
  } else {
    if (requireKnownRoot || prefixSegments.length < 3) return null
    let baseSegments = prefixSegments
    const endsWithJobAndBuild =
      PROW_JOB_NAME_RE.test(prefixSegments[prefixSegments.length - 2]) &&
      PROW_BUILD_ID_RE.test(prefixSegments[prefixSegments.length - 1])
    if (!endsWithJobAndBuild) {
      let searchFrom = 3
      while (searchFrom < prefixSegments.length) {
        const idx = prefixSegments.indexOf('artifacts', searchFrom)
        if (idx === -1) break
        if (PROW_BUILD_ID_RE.test(prefixSegments[idx - 1])) {
          baseSegments = prefixSegments.slice(0, idx)
          break
        }
        searchFrom = idx + 1
      }
      if (
        baseSegments === prefixSegments &&
        baseSegments.length >= 4 &&
        PROW_BUILD_FILES.has(baseSegments[baseSegments.length - 1]) &&
        PROW_BUILD_ID_RE.test(baseSegments[baseSegments.length - 2])
      ) {
        baseSegments = baseSegments.slice(0, -1)
      }
    }
    prowJobName = baseSegments[baseSegments.length - 2]
    buildId = baseSegments[baseSegments.length - 1]
    matchedSegments = baseSegments
  }

  if (!PROW_JOB_NAME_RE.test(prowJobName)) return null
  if (!PROW_BUILD_ID_RE.test(buildId)) return null

  const gcsPrefix = matchedSegments.join('/')
  if (!GCS_PREFIX_RE.test(gcsPrefix) || gcsPrefix.includes('..')) return null
  if (!gcsPrefix.endsWith(`/${prowJobName}/${buildId}`)) return null

  return {
    type: 'prow',
    prowUrl,
    gcsBucket: bucket,
    gcsPrefix,
    prowJobName,
    buildId,
  }
}

function parseJenkinsSegments(url: URL, segments: string[]): ParsedJenkinsJobUrl | null {
  const firstJobIdx = segments.indexOf('job')
  if (firstJobIdx === -1) return null

  const contextSegments = segments.slice(0, firstJobIdx)
  while (contextSegments.length >= 2 && contextSegments[contextSegments.length - 2] === 'view') {
    contextSegments.splice(contextSegments.length - 2, 2)
  }

  for (const seg of contextSegments) {
    if (JENKINS_CONTEXT_FORBIDDEN_RE.test(seg)) return null
  }
  const encodedContext = contextSegments.map((seg) => encodeURIComponent(seg)).join('/')
  const jenkinsUrl = encodedContext ? `${url.origin}/${encodedContext}` : url.origin

  const jobSegments: string[] = []
  let idx = firstJobIdx
  while (idx < segments.length) {
    if (segments[idx] === 'job') {
      if (idx + 1 >= segments.length) return null
      jobSegments.push(segments[idx + 1])
      idx += 2
    } else if (
      segments[idx] === 'view' &&
      jobSegments.length > 0 &&
      idx + 2 < segments.length &&
      (segments[idx + 2] === 'job' || segments[idx + 2] === 'view')
    ) {
      idx += 2
    } else {
      break
    }
  }

  if (jobSegments.length === 0 || idx >= segments.length) return null

  const buildSeg = segments[idx]
  if (!POSITIVE_INT_RE.test(buildSeg)) return null
  const buildNumber = Number(buildSeg)
  if (!Number.isSafeInteger(buildNumber) || buildNumber <= 0) return null

  return {
    type: 'jenkins',
    jenkinsUrl,
    jobName: jobSegments.join('/'),
    buildNumber,
  }
}

/**
 * Parse a pasted Jenkins or Prow/GCS build URL into structured analysis fields.
 * Never retains userinfo, query parameters, or URL fragments.
 */
export function parseJobUrl(raw: string): ParsedJobUrl | null {
  if (typeof raw !== 'string') return null
  const trimmed = raw.trim()
  if (!trimmed || WHITESPACE_OR_CONTROL_RE.test(trimmed)) return null

  const segments = extractValidatedRawSegments(trimmed)
  if (!segments) return null

  let url: URL
  try {
    url = new URL(trimmed)
  } catch {
    return null
  }
  if (!url.hostname || (url.protocol !== 'http:' && url.protocol !== 'https:')) return null

  const isDirectGcs = url.hostname.toLowerCase() === 'storage.googleapis.com'
  const isViewGs = segments.length >= 2 && segments[0] === 'view' && (segments[1] === 'gs' || segments[1] === 'gcs')
  const isGcsWeb = segments[0] === 'gcs'

  // Prow-shaped URLs are handled exclusively here and never fall through to Jenkins.
  if (isDirectGcs || isViewGs || isGcsWeb) {
    return parseProwSegments(url, segments, { isDirectGcs, isViewGs, isGcsWeb })
  }

  return parseJenkinsSegments(url, segments)
}
