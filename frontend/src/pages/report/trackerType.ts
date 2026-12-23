import { isGitLabRepoUrl } from '@/lib/repoOptions'

/** Detect tracker type from URL string patterns (no HTTP requests). */
export function detectTrackerType(url: string, gitlabUrl?: string): string {
  const lower = url.toLowerCase()
  if (lower.includes('github.com')) return 'github'
  let hostLower = ''
  try {
    const parsed = new URL(url.trim())
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      hostLower = parsed.hostname.toLowerCase()
    }
  } catch {
    // Non-URL strings fall back to substring matching below.
  }
  if (hostLower.includes('gitlab') || lower.includes('/-/issues/')) return 'gitlab'
  if (gitlabUrl) {
    const repoPrefix = url.trim().split('/-/')[0]
    if (isGitLabRepoUrl(repoPrefix, gitlabUrl)) return 'gitlab'
  }
  if (lower.includes('jira') || lower.includes('atlassian')) return 'jira'
  if (lower.includes('gitlab')) return 'gitlab'
  return ''
}
