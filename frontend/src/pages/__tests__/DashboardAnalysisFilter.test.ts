import { describe, it, expect } from 'vitest'
import {
  parseReviewStatus,
  REVIEW_STATUS_DESCRIPTIONS,
  REVIEW_STATUS_OPTIONS,
} from '@/lib/review-status'

describe('DashboardReviewStatusFilter', () => {
  describe('REVIEW_STATUS_DESCRIPTIONS', () => {
    it('defines a non-empty description for every review status option', () => {
      for (const opt of REVIEW_STATUS_OPTIONS) {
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
      expect(parseReviewStatus('completed')).toBe('all')
      expect(parseReviewStatus('analyzed')).toBe('all')
      expect(parseReviewStatus('not_analyzed')).toBe('all')
    })

    it('returns "reviewed" for "reviewed"', () => {
      expect(parseReviewStatus('reviewed')).toBe('reviewed')
    })

    it('returns "not_reviewed" for "not_reviewed"', () => {
      expect(parseReviewStatus('not_reviewed')).toBe('not_reviewed')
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
