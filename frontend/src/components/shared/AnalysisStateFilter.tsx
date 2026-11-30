import { SingleSelectFilter } from '@/components/shared/SingleSelectFilter'
import {
  ANALYSIS_STATE_OPTIONS,
  ANALYSIS_STATE_LABELS,
  type AnalysisStateFilter,
} from '@/lib/analysis-state'

interface AnalysisStateFilterProps {
  value: AnalysisStateFilter
  onChange: (value: AnalysisStateFilter) => void
}

export function AnalysisStateFilterControl({ value, onChange }: AnalysisStateFilterProps) {
  return (
    <SingleSelectFilter
      value={value}
      onChange={onChange}
      ariaLabel="Mode filter"
      prefix="Mode"
      options={ANALYSIS_STATE_OPTIONS}
      labels={ANALYSIS_STATE_LABELS}
    />
  )
}
