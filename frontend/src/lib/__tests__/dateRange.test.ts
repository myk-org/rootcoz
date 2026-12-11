import { describe, expect, it } from 'vitest'
import {
  formatDateLabel,
  parseIsoDateParts,
  utcEndOfDateInput,
  utcStartOfDateInput,
} from '@/lib/dateRange'

describe('parseIsoDateParts and UTC date bounds', () => {
  it.each<[string, [number, number, number], string, string]>([
    ['2025-01-01', [2025, 1, 1], '2025-01-01T00:00:00.000Z', '2025-01-01T23:59:59.999Z'],
    ['2025-02-28', [2025, 2, 28], '2025-02-28T00:00:00.000Z', '2025-02-28T23:59:59.999Z'],
    ['2024-02-29', [2024, 2, 29], '2024-02-29T00:00:00.000Z', '2024-02-29T23:59:59.999Z'],
    ['2000-02-29', [2000, 2, 29], '2000-02-29T00:00:00.000Z', '2000-02-29T23:59:59.999Z'],
    ['2025-12-31', [2025, 12, 31], '2025-12-31T00:00:00.000Z', '2025-12-31T23:59:59.999Z'],
  ])('accepts valid calendar date %s without drift', (input, parts, startIso, endIso) => {
    expect(parseIsoDateParts(input)).toEqual(parts)
    expect(utcStartOfDateInput(input).toISOString()).toBe(startIso)
    expect(utcEndOfDateInput(input).toISOString()).toBe(endIso)
  })

  it.each([
    '',
    'not-a-date',
    '2025-02-29',
    '2025-02-30',
    '2025-02-31',
    '2025-04-31',
    '1900-02-29',
    '2025-00-10',
    '2025-13-01',
    '2025-01-00',
    '2025-1-1',
    '2025/01/01',
    '2025-01-01T00:00:00Z',
    ' 2025-01-01 ',
  ])('rejects invalid or overflowing calendar date %j', (bad) => {
    expect(parseIsoDateParts(bad)).toBeNull()
    expect(Number.isNaN(utcStartOfDateInput(bad).getTime())).toBe(true)
    expect(Number.isNaN(utcEndOfDateInput(bad).getTime())).toBe(true)
  })
})

describe('formatDateLabel calendar-overflow guard', () => {
  const now = new Date('2025-06-15T12:00:00Z')

  it.each([
    ['2025-02-30', '2025-02-31', '2025-02-30 – 2025-02-31'],
    ['2025-02-30', '', 'From 2025-02-30'],
    ['', '2025-04-31', 'Until 2025-04-31'],
    ['2025-01-01', '2025-02-30', 'Jan 1 – 2025-02-30'],
    ['2024-02-29', '2024-03-01', 'Feb 29, 2024 – Mar 1, 2024'],
  ])('formats %j..%j as %j without overflowing', (from, to, expected) => {
    expect(formatDateLabel(from, to, now)).toBe(expected)
  })
})
