import { describe, it, expect } from 'vitest'
import {
  ciSourceLabel,
  formatTimestamp,
  INVALID_DATE_FALLBACK,
  parseApiTimestamp,
  resolveBuildDisplayId,
  resolveBuildUrl,
  resolveJobDisplayName,
  sanitizeHttpHref,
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

describe('sanitizeHttpHref', () => {
  it.each([
    ['https://token@github.com/org/repo', 'https://github.com/org/repo'],
    ['https://user:pass@host.example/path', 'https://host.example/path'], // pragma: allowlist secret
    ['javascript:alert(1)', null],
    // No scheme is not a navigable http(s) href
    ['github.com/org/repo', null],
    ['', null],
  ])('sanitizeHttpHref(%j) -> %s', (href, expected) => {
    expect(sanitizeHttpHref(href)).toBe(expected)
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
