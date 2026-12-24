import { summarizeUnifiedDiff, type DiffSummary } from '@/lib/unifiedDiff'

export type ChatConsentKind =
  | 'GitHub issue'
  | 'GitLab issue'
  | 'Jira issue'
  | 'GitHub pull request'
  | 'GitLab merge request'

export interface ChatConsentNotice {
  kind: ChatConsentKind
  code: string
  proposalId: string
  isPrProposal: boolean
  diffSummary?: DiffSummary
  targetRepo?: string
  branches?: string
}

export const CHAT_CONSENT_REJECT_MESSAGE = 'Reject — do not proceed with this draft.'

/** Build the dedicated PR/MR diff review route path for a job and draft id. */
export function prDiffReviewPath(jobId: string, draftId: string): string {
  return `/results/${encodeURIComponent(jobId)}/pr-diff/${encodeURIComponent(draftId)}`
}

const HEADER_RE = /^Proposed (GitHub|GitLab|Jira) (issue|pull request|merge request) — nothing has been /
const CODE_RE = /(?:^|\n)Confirmation code:[ \t]+([A-Za-z0-9_-]+)[ \t]*(?=\n|$)/g
const PROPOSAL_ID_RE = /(?:^|\n)Proposal id:[ \t]+([A-Za-z0-9_-]+)[ \t]*$/
const TARGET_REPO_RE = /(?:^|\n)Target repository:[ \t]+([^\n]+)/
const BRANCHES_RE = /(?:^|\n)Branches:[ \t]+([^\n]+)/
const DIFF_BLOCK_RE = /(?:^|\n)Diff:\n```diff\n([\s\S]*?)```/g

const VALID_KINDS = new Set<string>([
  'GitHub issue',
  'GitLab issue',
  'Jira issue',
  'GitHub pull request',
  'GitLab merge request',
])

const PR_KINDS = new Set<string>(['GitHub pull request', 'GitLab merge request'])

/**
 * Parse a server-authored (`role === 'system'`) confirmation notice for a
 * proposed issue or PR/MR draft. Returns `null` for assistant/user rows (only
 * the server writes `system` rows) or non-consent notices.
 */
export function parseChatConsentNotice(msg: { role: string; content: string }): ChatConsentNotice | null {
  if (msg.role !== 'system' || !msg.content) return null
  const content = msg.content.replace(/\r\n/g, '\n')
  const header = HEADER_RE.exec(content)
  if (!header) return null

  const kind = `${header[1]} ${header[2]}`
  if (!VALID_KINDS.has(kind)) return null

  // Take the last Confirmation code line so issue bodies or diffs containing
  // literal "Confirmation code:" text cannot shadow the server-appended code.
  let code: string | null = null
  for (const match of content.matchAll(CODE_RE)) {
    code = match[1]
  }
  const proposalMatch = PROPOSAL_ID_RE.exec(content)
  if (!code || !proposalMatch) return null

  const isPrProposal = PR_KINDS.has(kind)
  const notice: ChatConsentNotice = {
    kind: kind as ChatConsentKind,
    code,
    proposalId: proposalMatch[1],
    isPrProposal,
  }

  if (isPrProposal) {
    const targetRepoMatch = TARGET_REPO_RE.exec(content)
    if (targetRepoMatch) {
      const repo = targetRepoMatch[1].trim()
      if (repo) notice.targetRepo = repo
    }
    const branchesMatch = BRANCHES_RE.exec(content)
    if (branchesMatch) {
      const branches = branchesMatch[1].trim()
      if (branches) notice.branches = branches
    }
    let lastDiffBlock: string | null = null
    for (const match of content.matchAll(DIFF_BLOCK_RE)) {
      lastDiffBlock = match[1]
    }
    if (lastDiffBlock) {
      const summary = summarizeUnifiedDiff(lastDiffBlock)
      if (summary.files > 0) {
        notice.diffSummary = summary
      }
    }
  }

  return notice
}
