import { isGitLabRepoUrl } from '@/lib/repoOptions'

/** Detect tracker type from URL string patterns (no HTTP requests). */
export function detectTrackerType(url: string, gitlabUrl?: string): string {
  const trimmed = url.trim()
  const lower = trimmed.toLowerCase()
  let hostLower = ''
  try {
    const parsed = new URL(trimmed)
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      hostLower = parsed.hostname.toLowerCase()
    }
  } catch {
    // Non-URL strings fall back to substring matching below.
  }

  if (
    hostLower
      ? hostLower === 'github.com' || hostLower.endsWith('.github.com')
      : lower.includes('github.com')
  ) {
    return 'github'
  }

  if (lower.includes('/-/issues/')) return 'gitlab'
  if (gitlabUrl) {
    const repoPrefix = trimmed.split('/-/')[0]
    if (isGitLabRepoUrl(repoPrefix, gitlabUrl)) return 'gitlab'
  }

  if (
    hostLower === 'atlassian.net' ||
    hostLower.endsWith('.atlassian.net') ||
    hostLower === 'atlassian.com' ||
    hostLower.endsWith('.atlassian.com') ||
    hostLower.includes('jira')
  ) {
    return 'jira'
  }

  if (hostLower.includes('gitlab')) return 'gitlab'
  if (lower.includes('jira') || lower.includes('atlassian')) return 'jira'
  if (lower.includes('gitlab')) return 'gitlab'
  return ''
}
