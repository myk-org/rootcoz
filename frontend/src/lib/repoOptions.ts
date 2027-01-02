import { hasWhitespaceOrControl, repoNameFromUrl } from '@/lib/utils'

export interface RepoEntry {
  name?: string
  url: string
  ref?: string
}

export interface RepoOption {
  /** Stable unique identifier built from normalized URL + ref (never display name). */
  value: string
  /** Display name as provided (or derived from URL). */
  name: string
  /** Original repository URL preserved verbatim for API submission. */
  url: string
  /** Original git ref, if provided. */
  ref?: string
  /** Human-readable label (disambiguated only when names or URLs collide). */
  label: string
}

const FULL_COMMIT_SHA_RE = /^[0-9a-f]{40,64}$/i
const SUPPORTED_GIT_SCHEMES = new Set(['http:', 'https:', 'git:'])
// Match backend url_utils.GITHUB_REPO_URL_SLUG_RE (rejects %, '.', '..', overlong slugs; allows leading-hyphen repo).
const GITHUB_REPO_URL_SLUG_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,38}\/(?!\.{1,2}$)[A-Za-z0-9._-]{1,100}$/
// Match dot segments (including percent-encoded %2e) before WHATWG URL collapses them.
const RAW_DOT_SEGMENT_RE = /(?:^|\/)(?:\.|%2e){1,2}(?:\/|$)/i
const PERCENT_HEX_RE = /%([0-9A-Fa-f]{2})/g
const RFC3986_UNRESERVED_RE = /^[A-Za-z0-9._~-]$/

function splitRawUrl(rawUrl: string): { authority: string; path: string } {
  const headEnd = rawUrl.search(/[?#]/)
  const head = headEnd === -1 ? rawUrl : rawUrl.slice(0, headEnd)
  const schemeEnd = head.indexOf('://')
  if (schemeEnd === -1) return { authority: '', path: '' }
  const rest = head.slice(schemeEnd + 3)
  const pathOffset = rest.search(/[/\\]/)
  return pathOffset === -1
    ? { authority: rest, path: '' }
    : { authority: rest.slice(0, pathOffset), path: rest.slice(pathOffset) }
}

function hasUnsafeRawUrl(rawUrl: string): boolean {
  if (!/^[^/?#]+:\/\//.test(rawUrl)) return true
  const { authority, path } = splitRawUrl(rawUrl)
  const hostPort = authority.slice(authority.lastIndexOf('@') + 1)
  return (
    authority.endsWith(':') ||
    hostPort.includes('%') ||
    path.includes('\\') ||
    RAW_DOT_SEGMENT_RE.test(path)
  )
}

function parseGitRepoUrl(url: string): URL | null {
  const trimmed = url.trim()
  if (!trimmed || hasWhitespaceOrControl(trimmed) || hasUnsafeRawUrl(trimmed)) return null
  try {
    const parsed = new URL(trimmed)
    if (!SUPPORTED_GIT_SCHEMES.has(parsed.protocol) || !parsed.hostname) return null
    parsed.username = ''
    parsed.password = ''
    return parsed
  } catch {
    return null
  }
}

function isSafeRepoSegment(seg: string): boolean {
  return (
    seg.length > 0 &&
    seg !== '.' &&
    seg !== '..' &&
    !seg.includes('..') &&
    !seg.includes('%') &&
    !seg.includes('/') &&
    !seg.includes('\\') &&
    !seg.includes('@') &&
    !hasWhitespaceOrControl(seg)
  )
}

function effectiveGitPort(parsed: URL): string {
  return parsed.protocol === 'git:' && parsed.port === '9418' ? '' : parsed.port
}

function canonicalGitHost(parsed: URL): string | null {
  if (!parsed.hostname) return null
  if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
    return parsed.hostname.toLowerCase()
  }
  if (parsed.protocol !== 'git:') return null
  try {
    const rawHost = parsed.hostname.startsWith('[')
      ? parsed.hostname
      : decodeURIComponent(parsed.hostname)
    const normalized = new URL(`https://${rawHost}`)
    if (
      !normalized.hostname ||
      normalized.username ||
      normalized.password ||
      normalized.port ||
      normalized.pathname !== '/' ||
      normalized.search ||
      normalized.hash
    ) {
      return null
    }
    return normalized.hostname.toLowerCase()
  } catch {
    return null
  }
}

function isGitHubHostname(parsed: URL): boolean {
  return canonicalGitHost(parsed) === 'github.com'
}

function isGitHubHost(parsed: URL): boolean {
  return isGitHubHostname(parsed) && parsed.port === ''
}

/** Return true when `url` points to a repository hosted on github.com (`owner/repo`). */
export function isGitHubRepoUrl(url: string): boolean {
  const parsed = parseGitRepoUrl(url)
  if (!parsed || !isGitHubHost(parsed) || !parsed.pathname.startsWith('/')) return false
  const segments = parsed.pathname.slice(1).replace(/\/+$/, '').split('/')
  if (segments.length !== 2) return false
  const [owner, rawRepo] = segments
  if (!owner || !rawRepo) return false
  const repo = rawRepo.replace(/\.git$/i, '')
  return GITHUB_REPO_URL_SLUG_RE.test(`${owner}/${repo}`)
}

/**
 * Return true when `issueUrl` is an HTTP(S) URL targeting the same host, port
 * (normalizing `git://` default port `:9418` to empty), repository path prefix,
 * and compatible scheme as `repoUrl` (`https:` for `github.com` repos; exact
 * scheme for other HTTP(S) repos; `http:` or `https:` for non-GitHub `git://`
 * repos).
 */
export function issueUrlMatchesRepoUrl(issueUrl: string, repoUrl: string): boolean {
  const issue = parseGitRepoUrl(issueUrl)
  const repo = parseGitRepoUrl(repoUrl)
  if (!issue || !repo || (issue.protocol !== 'http:' && issue.protocol !== 'https:')) return false
  const issueHost = canonicalGitHost(issue)
  const repoHost = canonicalGitHost(repo)
  if (!issueHost || !repoHost || issueHost !== repoHost) return false
  if (repoHost === 'github.com') {
    if (issue.protocol !== 'https:') return false
  } else if (repo.protocol !== 'git:' && issue.protocol !== repo.protocol) {
    return false
  }
  if (issue.port !== effectiveGitPort(repo)) return false
  const normalizedRepoPath = decodeUnreservedPercent(repo.pathname)
    .replace(/\/+$/, '')
    .replace(/\.git$/i, '')
    .replace(/\/+$/, '')
    .toLowerCase()
  if (!normalizedRepoPath) return false
  return decodeUnreservedPercent(issue.pathname).toLowerCase().startsWith(`${normalizedRepoPath}/`)
}

function decodeUnreservedPercent(segment: string): string {
  return segment.replace(PERCENT_HEX_RE, (match, hex: string) => {
    const ch = String.fromCharCode(parseInt(hex, 16))
    return RFC3986_UNRESERVED_RE.test(ch) ? ch : match
  })
}

function hasValidGitLabRepoSegments(relPath: string): boolean {
  if (!relPath.startsWith('/')) return false
  const rawSegments = relPath.slice(1).replace(/\/+$/, '').split('/')
  if (rawSegments.length < 2) return false
  const normalizedSegments = rawSegments.map(decodeUnreservedPercent)
  if (!normalizedSegments.every((seg) => isSafeRepoSegment(seg))) return false
  const lastSeg = normalizedSegments[normalizedSegments.length - 1].replace(/\.git$/i, '')
  return isSafeRepoSegment(lastSeg)
}

/**
 * Return true when `url` points to a repository on the configured GitLab instance
 * (matching HTTP(S) scheme, host, port, and optional base subpath prefix — parity
 * with backend `parse_gitlab_repo_url`), or on `gitlab.com` when `gitlabUrl` is empty.
 */
export function isGitLabRepoUrl(url: string, gitlabUrl?: string): boolean {
  const parsed = parseGitRepoUrl(url)
  const repoHost = parsed ? canonicalGitHost(parsed) : null
  if (!parsed || !repoHost) return false

  const rawPath = splitRawUrl(url.trim()).path
  const rawBase = (gitlabUrl ?? '').trim()
  let relPath: string
  if (rawBase) {
    if (hasWhitespaceOrControl(rawBase) || hasUnsafeRawUrl(rawBase)) return false
    let base: URL
    try {
      base = new URL(rawBase)
    } catch {
      return false
    }
    const baseHost = canonicalGitHost(base)
    if (
      (base.protocol !== 'http:' && base.protocol !== 'https:') ||
      !baseHost ||
      base.username ||
      base.password ||
      base.search ||
      base.hash
    ) {
      return false
    }
    if (
      ((parsed.protocol === 'http:' || parsed.protocol === 'https:') &&
        parsed.protocol !== base.protocol) ||
      repoHost !== baseHost ||
      effectiveGitPort(parsed) !== base.port
    ) {
      return false
    }
    const rawBasePath = splitRawUrl(rawBase).path.replace(/\/+$/, '')
    if (rawBasePath) {
      if (!rawPath.startsWith(`${rawBasePath}/`)) return false
      relPath = rawPath.slice(rawBasePath.length)
    } else {
      relPath = rawPath
    }
  } else {
    if (repoHost !== 'gitlab.com' || effectiveGitPort(parsed) !== '') return false
    relPath = rawPath
  }

  return hasValidGitLabRepoSegments(relPath)
}

/** Normalize a repository URL for identity comparison while preserving case of repo path. */
export function normalizeRepoUrl(url: string): string {
  const trimmed = url.trim().replace(/\/+$/, '').replace(/\.git$/i, '').replace(/\/+$/, '')
  try {
    const parsed = new URL(trimmed)
    parsed.username = ''
    parsed.password = ''
    parsed.pathname = parsed.pathname.replace(/\/+$/, '').replace(/\.git$/i, '').replace(/\/+$/, '')
    return parsed.toString().replace(/\/+$/, '')
  } catch {
    return trimmed
  }
}

/** Shorten full 40–64 char hex commit SHAs to 7 chars while keeping branch/tag names readable. */
export function formatRepoRef(ref: string): string {
  const trimmed = ref.trim()
  return FULL_COMMIT_SHA_RE.test(trimmed) ? trimmed.slice(0, 7) : trimmed
}

function repoPathQualifier(normalizedUrl: string): string {
  try {
    const parsed = new URL(normalizedUrl)
    return parsed.pathname.replace(/^\/+/, '') || parsed.host
  } catch {
    return normalizedUrl
  }
}

function repoHostPathQualifier(normalizedUrl: string): string {
  try {
    const parsed = new URL(normalizedUrl)
    const path = parsed.pathname.replace(/^\/+/, '')
    return path ? `${parsed.host}/${path}` : parsed.host
  } catch {
    return normalizedUrl
  }
}

function countLabels(items: Array<{ label: string }>): Map<string, number> {
  const counts = new Map<string, number>()
  for (const item of items) {
    counts.set(item.label, (counts.get(item.label) ?? 0) + 1)
  }
  return counts
}

/**
 * Build deduplicated, stably-keyed repository picker options.
 *
 * - Collapses entries sharing the same normalized URL and ref into one option
 *   (keeping the first entry's original URL/ref for submission).
 * - Preserves entries with the same name or URL but different refs as distinct
 *   options with disambiguated labels (`name @ shortRef`).
 * - Leaves unique display names unchanged.
 */
export function buildRepoOptions(repos?: RepoEntry[]): RepoOption[] {
  if (!repos || repos.length === 0) return []

  const seen = new Set<string>()
  const unique: Array<{
    value: string
    normalizedUrl: string
    normalizedRef: string
    name: string
    url: string
    ref?: string
  }> = []

  for (const repo of repos) {
    const rawUrl = (repo.url ?? '').trim()
    if (!rawUrl) continue
    const normalizedUrl = normalizeRepoUrl(rawUrl)
    const normalizedRef = (repo.ref ?? '').trim()
    const value = `${normalizedUrl}::${normalizedRef}`
    if (seen.has(value)) continue
    seen.add(value)
    unique.push({
      value,
      normalizedUrl,
      normalizedRef,
      name: (repo.name ?? '').trim() || repoNameFromUrl(rawUrl),
      url: repo.url,
      ref: repo.ref,
    })
  }

  const nameCounts = new Map<string, number>()
  const urlCounts = new Map<string, number>()
  for (const entry of unique) {
    nameCounts.set(entry.name, (nameCounts.get(entry.name) ?? 0) + 1)
    urlCounts.set(entry.normalizedUrl, (urlCounts.get(entry.normalizedUrl) ?? 0) + 1)
  }

  let labeled = unique.map((entry) => {
    const collides =
      (nameCounts.get(entry.name) ?? 0) > 1 ||
      (urlCounts.get(entry.normalizedUrl) ?? 0) > 1
    const label = collides && entry.normalizedRef
      ? `${entry.name} @ ${formatRepoRef(entry.normalizedRef)}`
      : entry.name
    return { entry, baseLabel: label, label }
  })

  // If shortened commit SHAs collapse distinct refs onto the same label, expand them to full refs.
  const refsByLabel = new Map<string, Set<string>>()
  for (const item of labeled) {
    const refs = refsByLabel.get(item.label) ?? new Set<string>()
    refs.add(item.entry.normalizedRef)
    refsByLabel.set(item.label, refs)
  }
  labeled = labeled.map((item) => {
    if ((refsByLabel.get(item.label)?.size ?? 0) > 1 && item.entry.normalizedRef) {
      const expanded = `${item.entry.name} @ ${item.entry.normalizedRef}`
      return { ...item, baseLabel: expanded, label: expanded }
    }
    return item
  })

  // Fallback disambiguators when distinct URLs still share a label (forks, mirrors on different hosts/schemes).
  const qualifiers = [repoPathQualifier, repoHostPathQualifier, (url: string) => url]
  for (const qualify of qualifiers) {
    const labelCounts = countLabels(labeled)
    if (!labeled.some((item) => (labelCounts.get(item.label) ?? 0) > 1)) break
    labeled = labeled.map((item) =>
      (labelCounts.get(item.label) ?? 0) > 1
        ? { ...item, label: `${item.baseLabel} (${qualify(item.entry.normalizedUrl)})` }
        : item,
    )
  }

  return labeled.map(({ entry, label }) => ({
    value: entry.value,
    name: entry.name,
    url: entry.url,
    ref: entry.ref,
    label,
  }))
}
