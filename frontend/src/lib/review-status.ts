export const REVIEW_STATUS_OPTIONS = ['all', 'reviewed', 'not_reviewed'] as const
export type ReviewStatusFilter = typeof REVIEW_STATUS_OPTIONS[number]
export const REVIEW_STATUS_LABELS: Record<ReviewStatusFilter, string> = {
  all: 'All',
  reviewed: 'Reviewed',
  not_reviewed: 'Not reviewed',
}

export const REVIEW_STATUS_DESCRIPTIONS: Record<ReviewStatusFilter, string> = {
  all: 'All runs regardless of review status',
  reviewed: 'Runs with at least 1 saved review record',
  not_reviewed: 'Runs with failures and no reviews yet (excludes 0-failure runs)',
}

/** Parse a URL search param into a ReviewStatusFilter value. */
export function parseReviewStatus(raw: string | null): ReviewStatusFilter {
  return raw === 'reviewed' || raw === 'not_reviewed' ? raw : 'all'
}
