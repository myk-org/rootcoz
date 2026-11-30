export const TEST_RESULT_OPTIONS = ['all', 'has_failures', 'passed', 'no_failures'] as const
export type TestResultFilter = (typeof TEST_RESULT_OPTIONS)[number]
export const TEST_RESULT_LABELS: Record<TestResultFilter, string> = {
  all: 'All',
  has_failures: 'Has failures',
  passed: 'Passed',
  no_failures: 'No failures',
}

/** Parse a URL search param into a TestResultFilter value. */
export function parseTestResult(raw: string | null): TestResultFilter {
  return raw === 'has_failures' || raw === 'passed' || raw === 'no_failures' ? raw : 'all'
}
