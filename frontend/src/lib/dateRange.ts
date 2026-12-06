/**
 * Returns a Date set to the start of the given date string in UTC (00:00:00.000Z).
 */
export function utcStartOfDateInput(value: string): Date {
  return new Date(`${value}T00:00:00.000Z`)
}

/**
 * Returns a Date set to the end of the given date string in UTC (23:59:59.999Z).
 */
export function utcEndOfDateInput(value: string): Date {
  return new Date(`${value}T23:59:59.999Z`)
}

function parseUtcDate(value: string): Date | null {
  if (!value) return null
  const d = utcStartOfDateInput(value)
  return Number.isNaN(d.getTime()) ? null : d
}

/**
 * Format custom date range for button label: "May 1 – May 28" (UTC calendar day).
 * Includes the year whenever either bound is outside the current UTC year or bounds span different years.
 */
export function formatDateLabel(from: string, to: string, now: Date = new Date()): string {
  const fromDate = parseUtcDate(from)
  const toDate = parseUtcDate(to)
  const currentYear = now.getUTCFullYear()
  const fromYear = fromDate ? fromDate.getUTCFullYear() : null
  const toYear = toDate ? toDate.getUTCFullYear() : null
  const includeYear = Boolean(
    (fromYear !== null && fromYear !== currentYear) ||
    (toYear !== null && toYear !== currentYear) ||
    (fromYear !== null && toYear !== null && fromYear !== toYear),
  )

  const options: Intl.DateTimeFormatOptions = {
    month: 'short',
    day: 'numeric',
    ...(includeYear ? { year: 'numeric' } : {}),
    timeZone: 'UTC',
  }
  const fmt = (raw: string, d: Date | null) => (d ? d.toLocaleDateString('en-US', options) : raw)

  if (from && to) return `${fmt(from, fromDate)} – ${fmt(to, toDate)}`
  if (from) return `From ${fmt(from, fromDate)}`
  if (to) return `Until ${fmt(to, toDate)}`
  return 'All time'
}
