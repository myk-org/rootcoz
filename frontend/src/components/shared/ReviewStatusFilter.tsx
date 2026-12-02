import { SingleSelectFilter } from '@/components/shared/SingleSelectFilter'
import {
  REVIEW_STATUS_DESCRIPTIONS,
  REVIEW_STATUS_LABELS,
  REVIEW_STATUS_OPTIONS,
  type ReviewStatusFilter as ReviewStatusValue,
} from '@/lib/review-status'

interface ReviewStatusFilterProps {
  value: ReviewStatusValue
  onChange: (value: ReviewStatusValue) => void
}

export function ReviewStatusFilter({ value, onChange }: ReviewStatusFilterProps) {
  return (
    <SingleSelectFilter
      value={value}
      onChange={onChange}
      ariaLabel="Review status filter"
      prefix="Review"
      options={REVIEW_STATUS_OPTIONS}
      labels={REVIEW_STATUS_LABELS}
      descriptions={REVIEW_STATUS_DESCRIPTIONS}
    />
  )
}
