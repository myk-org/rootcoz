export const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/

/**
 * Parse a strict `YYYY-MM-DD` calendar date into `[year, month, day]`,
 * verifying real calendar round-trip (rejecting `2025-02-30`, `2025-02-29`,
 * `2025-04-31`, `2025-99-99`, etc.). Returns `null` when invalid.
 */
export function parseIsoDateParts(value: string): [number, number, number] | null {
  if (!ISO_DATE_RE.test(value)) return null
  const [year, month, day] = value.split('-').map(Number)
  const dt = new Date(Date.UTC(year, month - 1, day))
  if (
    dt.getUTCFullYear() !== year ||
    dt.getUTCMonth() !== month - 1 ||
    dt.getUTCDate() !== day
  ) {
    return null
  }
  return [year, month, day]
}

/**
 * Returns a Date set to the start of the given YYYY-MM-DD calendar date in UTC (00:00:00.000Z),
 * or an Invalid Date when `value` is not a valid calendar date.
 */
export function utcStartOfDateInput(value: string): Date {
  const parts = parseIsoDateParts(value)
  if (!parts) return new Date(Number.NaN)
  const [year, month, day] = parts
  return new Date(Date.UTC(year, month - 1, day, 0, 0, 0, 0))
}

/**
 * Returns a Date set to the end of the given YYYY-MM-DD calendar date in UTC (23:59:59.999Z),
 * or an Invalid Date when `value` is not a valid calendar date.
 */
export function utcEndOfDateInput(value: string): Date {
  const parts = parseIsoDateParts(value)
  if (!parts) return new Date(Number.NaN)
  const [year, month, day] = parts
  return new Date(Date.UTC(year, month - 1, day, 23, 59, 59, 999))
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
