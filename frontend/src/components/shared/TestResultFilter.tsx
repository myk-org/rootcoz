import { SingleSelectFilter } from '@/components/shared/SingleSelectFilter'
import {
  TEST_RESULT_DESCRIPTIONS,
  TEST_RESULT_LABELS,
  TEST_RESULT_OPTIONS,
  type TestResultFilter as TestResultValue,
} from '@/lib/test-result'

interface TestResultFilterProps {
  value: TestResultValue
  onChange: (value: TestResultValue) => void
}

export function TestResultFilter({ value, onChange }: TestResultFilterProps) {
  return (
    <SingleSelectFilter
      value={value}
      onChange={onChange}
      ariaLabel="Test result filter"
      prefix="Results"
      options={TEST_RESULT_OPTIONS}
      labels={TEST_RESULT_LABELS}
      descriptions={TEST_RESULT_DESCRIPTIONS}
      triggerClassName="sm:min-w-[11.5rem]"
    />
  )
}
