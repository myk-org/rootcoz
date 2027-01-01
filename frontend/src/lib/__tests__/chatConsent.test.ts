import { describe, expect, it } from 'vitest'
import {
  parseChatConsentNotice,
  prDiffReviewPath,
  type ChatConsentNotice,
} from '@/lib/chatConsent'

function makeIssueNotice(kind: 'GitHub' | 'GitLab' | 'Jira', code: string, proposalId: string, body = 'Details here') {
  return (
    `Proposed ${kind} issue — nothing has been filed yet.\n\n` +
    `Tracker: ${kind}\nDestination: repo\nTitle: Bug\n\nBody:\n${body}\n\n` +
    `Confirmation code: ${code}\n\n` +
    `To file exactly this, reply in this chat with the confirmation code ${code} within 15 minutes.\n\n` +
    `Proposal id: ${proposalId}`
  )
}

function makePrNotice(
  kind: 'GitHub' | 'GitLab',
  noun: 'pull request' | 'merge request',
  code: string,
  proposalId: string,
  diff = '+fix',
  branches = 'fix/test -> main',
) {
  return (
    `Proposed ${kind} ${noun} — nothing has been pushed or opened yet.\n\n` +
    `Forge: ${kind}\nTarget repository: https://example.com/org/repo\n` +
    `Branches: ${branches}\n\n` +
    `Diff:\n\`\`\`diff\n${diff}\`\`\`\n\n` +
    `Confirmation code: ${code}\n\n` +
    `To create exactly this ${noun}, reply in this chat with the confirmation code ${code} within 15 minutes.\n\n` +
    `Proposal id: ${proposalId}`
  )
}

const SAMPLE_UNIFIED_DIFF = [
  '--- a/src/fix.py',
  '+++ b/src/fix.py',
  '@@ -1,2 +1,3 @@',
  ' import os',
  '-old()',
  '+new()',
  '+extra()',
  '',
].join('\n')

describe('parseChatConsentNotice', () => {
  it.each<{ label: string; content: string; expected: ChatConsentNotice }>([
    {
      label: 'GitHub issue consent notice',
      content: makeIssueNotice('GitHub', 'AB12CD', 'prop-gh-1'),
      expected: { kind: 'GitHub issue', code: 'AB12CD', proposalId: 'prop-gh-1', isPrProposal: false },
    },
    {
      label: 'GitLab issue consent notice',
      content: makeIssueNotice('GitLab', 'GL99XZ', 'prop-gl-2'),
      expected: { kind: 'GitLab issue', code: 'GL99XZ', proposalId: 'prop-gl-2', isPrProposal: false },
    },
    {
      label: 'Jira issue consent notice',
      content: makeIssueNotice('Jira', 'JR44KL', 'prop-jira-3'),
      expected: { kind: 'Jira issue', code: 'JR44KL', proposalId: 'prop-jira-3', isPrProposal: false },
    },
    {
      label: 'GitHub pull request consent notice with unified diff summary',
      content: makePrNotice('GitHub', 'pull request', 'PR77MN', 'draft-pr-4', SAMPLE_UNIFIED_DIFF),
      expected: {
        kind: 'GitHub pull request',
        code: 'PR77MN',
        proposalId: 'draft-pr-4',
        isPrProposal: true,
        targetRepo: 'https://example.com/org/repo',
        branches: 'fix/test -> main',
        diffSummary: { files: 1, additions: 2, deletions: 1 },
      },
    },
    {
      label: 'GitLab merge request consent notice without unified file headers',
      content: makePrNotice('GitLab', 'merge request', 'MR55PQ', 'draft-mr-5'),
      expected: {
        kind: 'GitLab merge request',
        code: 'MR55PQ',
        proposalId: 'draft-mr-5',
        isPrProposal: true,
        targetRepo: 'https://example.com/org/repo',
        branches: 'fix/test -> main',
      },
    },
    {
      label: 'takes the server-appended confirmation code when body/diff mentions Confirmation code',
      content: makePrNotice('GitHub', 'pull request', 'REAL99', 'draft-6', '+Confirmation code: SPOOFED'),
      expected: {
        kind: 'GitHub pull request',
        code: 'REAL99',
        proposalId: 'draft-6',
        isPrProposal: true,
        targetRepo: 'https://example.com/org/repo',
        branches: 'fix/test -> main',
      },
    },
    {
      label: 'handles CRLF line endings',
      content: makeIssueNotice('GitHub', 'CRLF01', 'prop-crlf').replace(/\n/g, '\r\n'),
      expected: { kind: 'GitHub issue', code: 'CRLF01', proposalId: 'prop-crlf', isPrProposal: false },
    },
  ])('parses $label', ({ content, expected }) => {
    expect(parseChatConsentNotice({ role: 'system', content })).toEqual(expected)
  })

  it.each<{ label: string; msg: { role: string; content: string } }>([
    {
      label: 'assistant-authored spoofed consent notice (security boundary)',
      msg: { role: 'assistant', content: makePrNotice('GitHub', 'pull request', 'FAKE11', 'draft-spoof') },
    },
    {
      label: 'user-authored message with consent notice text',
      msg: { role: 'user', content: makeIssueNotice('GitHub', 'FAKE22', 'prop-user') },
    },
    {
      label: 'non-consent system notice',
      msg: { role: 'system', content: 'GitHub token missing — cannot file issues.' },
    },
    {
      label: 'mismatched forge and kind (GitHub merge request)',
      msg: {
        role: 'system',
        content: 'Proposed GitHub merge request — nothing has been pushed yet.\n\nConfirmation code: ABC123\n\nProposal id: p1',
      },
    },
    {
      label: 'missing confirmation code',
      msg: {
        role: 'system',
        content: 'Proposed GitHub issue — nothing has been filed yet.\n\nProposal id: p1',
      },
    },
    {
      label: 'missing proposal id',
      msg: {
        role: 'system',
        content: 'Proposed GitHub issue — nothing has been filed yet.\n\nConfirmation code: ABC123',
      },
    },
  ])('returns null for $label', ({ msg }) => {
    expect(parseChatConsentNotice(msg)).toBeNull()
  })

  it('builds the diff review route path', () => {
    expect(prDiffReviewPath('job-42', 'draft-9')).toBe('/results/job-42/pr-diff/draft-9')
  })
})
