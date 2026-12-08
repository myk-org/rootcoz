export const REVIEW_STATUS_OPTIONS = [
  'all',
  'has_unreviewed',
  'not_reviewed',
  'partially_reviewed',
  'fully_reviewed',
  'reviewed',
] as const
export type ReviewStatusFilter = typeof REVIEW_STATUS_OPTIONS[number]
export const REVIEW_STATUS_LABELS: Record<ReviewStatusFilter, string> = {
  all: 'All',
  has_unreviewed: 'Has unreviewed',
  not_reviewed: 'Not reviewed',
  partially_reviewed: 'Partially reviewed',
  fully_reviewed: 'Fully reviewed',
  reviewed: 'Reviewed',
}

export const REVIEW_STATUS_DESCRIPTIONS: Record<ReviewStatusFilter, string> = {
  all: 'All runs regardless of review status',
  has_unreviewed: 'Runs with at least 1 unreviewed failure (0-reviewed or partially reviewed)',
  not_reviewed: 'Runs with failures and no reviews yet (excludes 0-failure runs)',
  partially_reviewed: 'Runs with some failures reviewed and others still unreviewed',
  fully_reviewed: 'Failing runs where every failure has been reviewed',
  reviewed: 'Runs with at least 1 saved review record',
}

/** Parse a URL search param into a ReviewStatusFilter value. */
export function parseReviewStatus(raw: string | null): ReviewStatusFilter {
  if (raw !== null && (REVIEW_STATUS_OPTIONS as readonly string[]).includes(raw)) {
    return raw as ReviewStatusFilter
  }
  return 'all'
}
