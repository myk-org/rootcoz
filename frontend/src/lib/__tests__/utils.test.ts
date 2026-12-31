import { describe, it, expect } from 'vitest'
import {
  ciSourceLabel,
  formatDuration,
  formatTimestamp,
  hasWhitespaceOrControl,
  INVALID_DATE_FALLBACK,
  isAnalysisTimeout,
  parseApiTimestamp,
  repoNameFromUrl,
  resolveBuildDisplayId,
  resolveBuildUrl,
  resolveJobDisplayName,
  sanitizeHttpHref,
  toIntInRange,
} from '../utils'

describe('ciSourceLabel', () => {
  it.each([
    [{ analysis_type: 'prow' }, 'Prow'],
    [{ analysis_type: 'jenkins' }, 'Jenkins'],
    [{ analysis_type: 'file' }, 'CI Build'],
    [{ analysis_type: 'raw' }, 'CI Build'],
    [{ ai_provider: 'claude' }, 'Jenkins'],
    [undefined, 'Jenkins'],
    [{}, 'Jenkins'],
    [{ analysis_type: 'unknown_ci' }, 'Jenkins'],
  ])('ciSourceLabel(%j) -> %s', (requestParams, expected) => {
    expect(ciSourceLabel(requestParams)).toBe(expected)
  })
})

describe('hasWhitespaceOrControl', () => {
  it.each([
    ['', false],
    ['https://example.com/path?a=1&b=2#frag', false],
    ['hello-world_123', false],
    ['café日本語', false],
    [' ', true],
    ['\t', true],
    ['\n', true],
    ['\r', true],
    ['\u00a0', true],
    ['\x00', true],
    ['\x1f', true],
    ['\x7f', true],
    ['\u200b', true],
    ['\u202e', true],
    ['https://example.com/a b', true],
  ])('hasWhitespaceOrControl(%j) -> %s', (value, expected) => {
    expect(hasWhitespaceOrControl(value)).toBe(expected)
  })
})

describe('sanitizeHttpHref', () => {
  it.each([
    ['https://token@github.com/org/repo', 'https://github.com/org/repo'],
    ['https://user:pass@host.example/path', 'https://host.example/path'], // pragma: allowlist secret
    ['  https://example.com/path  ', 'https://example.com/path'],
    ['javascript:alert(1)', null],
    ['data:text/html,<script>alert(1)</script>', null],
    ['ftp://example.com/file', null],
    // Relative, protocol-relative, same-scheme shorthand, bare-scheme, and control-char URLs are rejected
    ['github.com/org/repo', null],
    ['/admin/delete', null],
    ['//evil.com/phish', null],
    ['https:admin/delete', null],
    ['https:/admin/delete', null],
    ['https:///admin/delete', null],
    ['https://\\admin/delete', null],
    ['http:admin/delete', null],
    ['http:/admin/delete', null],
    ['https://', null],
    ['http://', null],
    ['\thttps://example.com', null],
    ['https://example.com\n', null],
    ['\ufeffhttps://example.com', null],
    ['https://example.com/\nfoo', null],
    ['https://example.com/\u202efoo', null],
    ['', null],
    ['   ', null],
    [null, null],
    [undefined, null],
  ])('sanitizeHttpHref(%j) -> %s', (href, expected) => {
    expect(sanitizeHttpHref(href)).toBe(expected)
  })
})

describe('toIntInRange', () => {
  it.each([
    ['42', 1, 100, 10, 42],
    [' 42 ', 1, 100, 10, 42],
    ['42.9', 1, 100, 10, 42],
    ['0', 1, 100, 10, 1],
    ['-5', 1, 100, 10, 1],
    ['999', 1, 100, 10, 100],
    ['', 1, 100, 10, 10],
    ['   ', 1, 100, 10, 10],
    ['abc', 1, 100, 10, 10],
    ['Infinity', 1, 100, 10, 10],
    ['-Infinity', 1, 100, 10, 10],
    ['NaN', 1, 100, 10, 10],
  ])('toIntInRange(%j, %d, %d, %d) -> %d', (value, min, max, fallback, expected) => {
    expect(toIntInRange(value, min, max, fallback)).toBe(expected)
  })
})

describe('repoNameFromUrl', () => {
  it.each([
    ['https://github.com/org/my-repo', 'my-repo'],
    ['https://github.com/org/my-repo.git', 'my-repo'],
    ['https://github.com/org/my-repo.git///', 'my-repo'],
    // Uppercase .GIT is preserved to match backend repo_name_from_url() checkout dir names
    ['https://github.com/org/my-repo.GIT///', 'my-repo.GIT'],
    ['  https://github.com/org/my-repo.git?tab=readme#top  ', 'my-repo'],
    ['git@github.com:org/my-repo.git/', 'my-repo'],
    ['git@github.com:my-repo.git', 'my-repo'],
    ['https://github.com/org/.git', 'repo'],
    ['/', 'repo'],
    ['   ', 'repo'],
    ['', 'repo'],
  ])('repoNameFromUrl(%j) -> %j', (url, expected) => {
    expect(repoNameFromUrl(url)).toBe(expected)
  })
})

describe('formatDuration', () => {
  const base = new Date('2026-11-20T10:00:00Z')
  it.each([
    [base, new Date('2026-11-20T10:00:00Z'), '0s'],
    [base, new Date('2026-11-20T10:00:00.999Z'), '0s'],
    [base, new Date('2026-11-20T10:00:59.999Z'), '59s'],
    [base, new Date('2026-11-20T10:01:00Z'), '1m 0s'],
    [base, new Date('2026-11-20T10:02:05Z'), '2m 5s'],
    [base, new Date('2026-11-20T09:59:59Z'), INVALID_DATE_FALLBACK],
    [new Date(Number.NaN), base, INVALID_DATE_FALLBACK],
    [base, new Date(Number.NaN), INVALID_DATE_FALLBACK],
  ])('formatDuration(%s, %s) -> %j', (start, end, expected) => {
    expect(formatDuration(start, end)).toBe(expected)
  })
})

describe('isAnalysisTimeout', () => {
  it.each([
    ['completed', 'analysis timed out', null, false],
    ['running', 'ai_call_timeout', null, false],
    ['failed', 'Analysis timed out after 300s', null, true],
    ['failed', null, 'AI CLI timed out', true],
    ['failed', 'Exceeded AI_CALL_TIMEOUT limit', null, true],
    ['failed', 'TimeoutError:', null, true],
    ['failed', 'TimeoutError: AI provider hung', null, true],
    ['failed', 'TimeoutError: database locked', null, false],
    ['failed', 'Timed out waiting for Jenkins job foo', null, false],
    ['failed', null, undefined, false],
  ])('isAnalysisTimeout(%j, %j, %j) -> %s', (status, error, summary, expected) => {
    expect(isAnalysisTimeout(status, error, summary)).toBe(expected)
  })
})

describe('resolveBuildUrl', () => {
  it.each([
    [{ build_url: 'https://prow.example/build', jenkins_url: 'https://jenkins.example/job/1' }, 'https://prow.example/build'],
    [{ jenkins_url: 'https://jenkins.example/job/1' }, 'https://jenkins.example/job/1'],
    [{}, null],
    [null, null],
    [{ build_url: 'javascript:alert(1)', jenkins_url: 'https://jenkins.example/job/1' }, 'https://jenkins.example/job/1'],
    [{ build_url: 'https://user:pass@prow.example.com/job' }, 'https://prow.example.com/job'], // pragma: allowlist secret
    [{ build_url: 'javascript:alert(1)' }, null],
  ])('resolveBuildUrl(%j) -> %s', (job, expected) => {
    expect(resolveBuildUrl(job)).toBe(expected)
  })
})

describe('resolveBuildDisplayId', () => {
  it.each([
    [{ build_number: 42, request_params: { build_id: '2072664659076321280' } }, '2072664659076321280'],
    [{ build_id: '999' }, '999'],
    [{ build_number: 42 }, '42'],
    [{}, null],
    // Zero is not a build
    [{ build_number: 0 }, null],
  ])('resolveBuildDisplayId(%j) -> %s', (job, expected) => {
    expect(resolveBuildDisplayId(job)).toBe(expected)
  })
})

describe('resolveJobDisplayName', () => {
  it.each([
    [{ display_name: 'suite-8.3.3-ga-direct', job_name: 'suite', job_id: 'job-1' }, undefined, 'suite-8.3.3-ga-direct'],
    [{ job_name: 'suite', job_id: 'job-1' }, undefined, 'suite'],
    [{ job_id: 'job-1' }, undefined, 'job-1'],
    [{}, 'fallback', 'fallback'],
    [null, 'fallback', 'fallback'],
  ])('resolveJobDisplayName(%j, %j) -> %s', (job, fallback, expected) => {
    expect(resolveJobDisplayName(job, fallback)).toBe(expected)
  })
})

describe('parseApiTimestamp', () => {
  const EXPECTED_UTC_MS = Date.UTC(2026, 10, 20, 14, 27, 56)

  it.each([
    // Naive SQLite UTC strings are read as UTC, never local
    ['2026-11-20 14:27:56', EXPECTED_UTC_MS],
    [' 2026-11-20 14:27:56 ', EXPECTED_UTC_MS],
    ['2026-11-20T14:27:56', EXPECTED_UTC_MS],
    // No double-shift when Z or an explicit offset is present
    ['2026-11-20T14:27:56Z', EXPECTED_UTC_MS],
    ['2026-11-20T14:27:56z', EXPECTED_UTC_MS],
    ['2026-11-20T16:27:56+02:00', EXPECTED_UTC_MS],
    ['2026-11-20T09:27:56-05:00', EXPECTED_UTC_MS],
    ['2026-11-20 16:27:56+0200', EXPECTED_UTC_MS],
    ['2026-11-20T16:27:56+02', EXPECTED_UTC_MS],
    ['2026-11-20 09:27:56-05', EXPECTED_UTC_MS],
    ['2026-11-20 14:27:56.500', EXPECTED_UTC_MS + 500],
    ['2026-11-20', Date.UTC(2026, 10, 20, 0, 0, 0)],
    ['not-a-date', NaN],
    [null, NaN],
    ['', NaN],
    ['   ', NaN],
  ])('parseApiTimestamp(%j)', (raw, expected) => {
    const parsed = parseApiTimestamp(raw as string)
    if (Number.isNaN(expected)) {
      expect(Number.isNaN(parsed.getTime())).toBe(true)
    } else {
      expect(parsed.getTime()).toBe(expected)
    }
  })
})

describe('formatTimestamp', () => {
  const EXPECTED_LOCAL = new Date(Date.UTC(2026, 10, 20, 14, 27, 56)).toLocaleString()

  it.each([
    ['2026-11-20 14:27:56', EXPECTED_LOCAL],
    ['2026-11-20T14:27:56Z', EXPECTED_LOCAL],
    ['2026-11-20T16:27:56+02:00', EXPECTED_LOCAL],
    ['2026-11-20T09:27:56-05:00', EXPECTED_LOCAL],
    [null, INVALID_DATE_FALLBACK],
    [undefined, INVALID_DATE_FALLBACK],
    ['', INVALID_DATE_FALLBACK],
    ['not-a-date', INVALID_DATE_FALLBACK],
  ])('formatTimestamp(%j) -> %j', (raw, expected) => {
    expect(formatTimestamp(raw as string | null | undefined)).toBe(expected)
  })
})
