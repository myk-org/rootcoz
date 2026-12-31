import { type ClassValue, clsx } from "clsx"
import { twMerge } from "tailwind-merge"

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

/** Clamp a string to an integer within [min, max], returning fallback on invalid input. */
export function toIntInRange(value: string, min: number, max: number, fallback: number): number {
  const trimmed = value.trim()
  if (!trimmed) return fallback
  const n = Number(trimmed)
  if (!Number.isFinite(n)) return fallback
  return Math.max(min, Math.min(max, Math.floor(n)))
}

/** Fallback value for invalid or missing dates. */
export const INVALID_DATE_FALLBACK = '\u2014'

/** Check if a failed analysis was due to AI/analysis timeout. */
export function isAnalysisTimeout(status: string, error?: string | null, summary?: string | null): boolean {
  if (status !== 'failed') return false
  const AI_TIMEOUT_PATTERNS = [
    'analysis timed out',
    'ai timed out',
    'ai cli timed out',
    'cli timed out',
    'ai_call_timeout',
  ]
  const JENKINS_TIMEOUT_PATTERN = 'timed out waiting for jenkins job'
  const check = (s?: string | null) => {
    if (!s) return false
    const lower = s.toLowerCase()
    if (lower.includes(JENKINS_TIMEOUT_PATTERN)) return false
    return (
      AI_TIMEOUT_PATTERNS.some((p) => lower.includes(p)) ||
      /^timeouterror:\s*(?:$|.*\b(ai|analysis|cli)\b)/i.test(s)
    )
  }
  return check(error) || check(summary)
}

/** Format the duration between two dates as a compact string. */
export function formatDuration(start: Date, end: Date): string {
  if (isNaN(start.getTime()) || isNaN(end.getTime())) return INVALID_DATE_FALLBACK
  const diffMs = end.getTime() - start.getTime()
  if (diffMs < 0) return INVALID_DATE_FALLBACK
  const totalSeconds = Math.floor(diffMs / 1000)
  const mins = Math.floor(totalSeconds / 60)
  const secs = totalSeconds % 60
  if (mins === 0) return `${secs}s`
  return `${mins}m ${secs}s`
}

/** Parse a UTC timestamp from the API (SQLite format) into a Date. */
export function parseApiTimestamp(ts: string): Date {
  if (typeof ts !== 'string') return new Date(Number.NaN)
  const trimmed = ts.trim()
  if (!trimmed) return new Date(Number.NaN)
  // Normalize: replace SQLite space separator between date and time with T,
  // expand bare +HH/-HH offsets to +HH:00/-HH:00 (V8 rejects 2-digit offsets),
  // and append Z when a time component has no timezone offset.
  let normalized = trimmed.replace(/^(\d{4}-\d{2}-\d{2}) /, '$1T')
  if (/[Tt].*[+-]\d{2}$/.test(normalized)) {
    normalized += ':00'
  } else if (/[Tt]/.test(normalized) && !/(?:[Zz]|[+-]\d{2}:?\d{2})$/.test(normalized)) {
    normalized += 'Z'
  }
  return new Date(normalized)
}

/** Extract a human-readable repository name from a Git URL. */
export function repoNameFromUrl(url: string): string {
  const stripped = url.trim().split(/[?#]/, 1)[0].replace(/\/+$/, '')
  if (!stripped) return 'repo'
  const tail = stripped.includes('://')
    ? stripped.split('/').pop()
    : stripped.split(/[/:]/).pop()
  // Match backend repo_name_from_url() (removesuffix(".git")) so workspace
  // checkout directory names stay aligned with autoLink repo prefixes.
  return tail?.replace(/\.git$/, '') || 'repo'
}

/** Safely format a timestamp string for display, returning a dash for invalid values. */
export function formatTimestamp(ts: string | null | undefined): string {
  if (!ts) return INVALID_DATE_FALLBACK
  const parsed = parseApiTimestamp(ts)
  return Number.isNaN(parsed.getTime()) ? INVALID_DATE_FALLBACK : parsed.toLocaleString()
}

export function formatRelativeTime(ts: string | null | undefined): string {
  if (!ts) return INVALID_DATE_FALLBACK
  const parsed = parseApiTimestamp(ts)
  if (Number.isNaN(parsed.getTime())) return INVALID_DATE_FALLBACK
  const now = Date.now()
  const diff = now - parsed.getTime()
  const seconds = Math.floor(diff / 1000)
  if (seconds < 0) return 'just now'
  if (seconds < 60) return 'just now'
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ago`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours}h ago`
  const days = Math.floor(hours / 24)
  if (days < 30) return `${days}d ago`
  const months = Math.floor(days / 30)
  if (months < 12) return `${months}mo ago`
  return `${Math.floor(months / 12)}y ago`
}

/** Return a human-readable CI source label based on analysis_type from request_params.
 *  Backend defaults missing analysis_type to 'jenkins', so the fallback matches. */
export function ciSourceLabel(requestParams?: { [key: string]: unknown }): string {
  const analysisType = requestParams?.analysis_type as string | undefined
  switch (analysisType) {
    case 'prow': return 'Prow'
    case 'file': return 'CI Build'
    case 'raw': return 'CI Build'
    case 'jenkins':
    default: return 'Jenkins'
  }
}

/** Prow job name and build ID validation (mirrors backend prow_validation.py). */
export const PROW_JOB_NAME_RE = /^[a-zA-Z0-9][a-zA-Z0-9._-]*$/
export const PROW_BUILD_ID_RE = /^[0-9]+$/

const WHITESPACE_OR_CONTROL_RE = /[\s\p{C}]/u

/** Return true when `value` contains whitespace or any Unicode control/format/other (`\p{C}`) character. */
export function hasWhitespaceOrControl(value: string): boolean {
  return WHITESPACE_OR_CONTROL_RE.test(value)
}

/** Sanitize an http(s) URL: strip userinfo, reject other schemes, shorthands, and control chars. */
export function sanitizeHttpHref(raw: string | null | undefined): string | null {
  if (!raw || /[\p{Cc}\p{Cf}]/u.test(raw)) return null
  const trimmed = raw.trim()
  if (!trimmed || !/^https?:\/\/[^/\\]/i.test(trimmed)) return null
  try {
    const url = new URL(trimmed)
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return null
    if (!url.hostname) return null
    url.username = ''
    url.password = ''
    return url.toString()
  } catch {
    return null
  }
}

/** Resolve CI build URL from API payload (prefers build_url, falls back to jenkins_url). */
export function resolveBuildUrl(data?: { build_url?: string | null; jenkins_url?: string | null } | null): string | null {
  if (!data) return null
  return (
    sanitizeHttpHref(data.build_url) ??
    sanitizeHttpHref(data.jenkins_url)
  )
}

type BuildIdSource = {
  build_id?: string
  build_number?: number | string
  request_params?: Record<string, unknown>
}

/** Canonical build identifier for display (Prow build_id string preferred over build_number). */
export function resolveBuildDisplayId(data?: BuildIdSource | null): string | null {
  if (!data) return null
  const fromParams = data.request_params?.build_id
  if (typeof fromParams === 'string' && fromParams) return fromParams
  if (data.build_id) return data.build_id
  const bn = data.build_number
  if (bn === undefined || bn === null || bn === '' || bn === 0 || bn === '0') return null
  return String(bn)
}

type JobDisplayNameSource = {
  display_name?: string | null
  job_name?: string | null
  job_id?: string | null
}

/** Human-readable job name for UI headings and tables (prefers display_name over stable job_name). */
export function resolveJobDisplayName(
  data?: JobDisplayNameSource | null,
  fallback = '',
): string {
  return data?.display_name || data?.job_name || data?.job_id || fallback
}
