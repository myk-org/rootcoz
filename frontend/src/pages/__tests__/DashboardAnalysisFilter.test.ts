import { describe, it, expect } from 'vitest'
import {
  parseReviewStatus,
  REVIEW_STATUS_DESCRIPTIONS,
  REVIEW_STATUS_LABELS,
  REVIEW_STATUS_OPTIONS,
} from '@/lib/review-status'

describe('DashboardReviewStatusFilter', () => {
  describe('REVIEW_STATUS_OPTIONS / LABELS / DESCRIPTIONS', () => {
    it('defines all 6 options in triage-first order with labels and descriptions', () => {
      expect(REVIEW_STATUS_OPTIONS).toEqual([
        'all',
        'has_unreviewed',
        'not_reviewed',
        'partially_reviewed',
        'fully_reviewed',
        'reviewed',
      ])
      for (const opt of REVIEW_STATUS_OPTIONS) {
        expect(REVIEW_STATUS_LABELS[opt]).toBeTruthy()
        expect(REVIEW_STATUS_DESCRIPTIONS[opt]).toBeTruthy()
      }
      expect(REVIEW_STATUS_DESCRIPTIONS.not_reviewed).toMatch(/0-failure/i)
    })
  })

  describe('parseReviewStatus', () => {
    it('returns "all" for null (no param)', () => {
      expect(parseReviewStatus(null)).toBe('all')
    })

    it('returns "all" for empty string', () => {
      expect(parseReviewStatus('')).toBe('all')
    })

    it('returns "all" for unknown values', () => {
      expect(parseReviewStatus('bogus')).toBe('all')
      expect(parseReviewStatus('REVIEWED')).toBe('all')
      expect(parseReviewStatus('unreviewed')).toBe('all')
      expect(parseReviewStatus('completed')).toBe('all')
      expect(parseReviewStatus('analyzed')).toBe('all')
      expect(parseReviewStatus('not_analyzed')).toBe('all')
    })

    it.each(REVIEW_STATUS_OPTIONS)('returns %j for %j', (opt) => {
      expect(parseReviewStatus(opt)).toBe(opt)
    })
  })
})

describe('parseAnalysisState', () => {
  it('parses submitted and analyzed', async () => {
    const { parseAnalysisState } = await import('@/lib/analysis-state')
    expect(parseAnalysisState(null)).toBe('all')
    expect(parseAnalysisState('submitted')).toBe('submitted')
    expect(parseAnalysisState('analyzed')).toBe('analyzed')
    expect(parseAnalysisState('bogus')).toBe('all')
  })
})
