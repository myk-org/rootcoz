import { describe, expect, it } from 'vitest'
import {
  formatBytes,
  formatCompactNumber,
  formatCost,
  formatSummedDuration,
  formatUptime,
  unescapeCodeContent,
} from '../format'

describe('formatCompactNumber', () => {
  it.each([
    [0, '0'],
    [-0, '0'],
    [999, '999'],
    [-999, '-999'],
    [1_000, '1K'],
    [-1_000, '-1K'],
    [1_500, '1.5K'],
    [-1_500, '-1.5K'],
    [15_000, '15K'],
    [999_949, '999.9K'],
    [999_950, '1.0M'],
    [999_999, '1.0M'],
    [-999_950, '-1.0M'],
    [1_000_000, '1M'],
    [-1_000_000, '-1M'],
    [1_500_000, '1.5M'],
    [-1_500_000, '-1.5M'],
    [10_000_000, '10M'],
    [Number.NaN, '0'],
    [Number.POSITIVE_INFINITY, '0'],
    [Number.NEGATIVE_INFINITY, '0'],
  ])('formatCompactNumber(%d) -> %s', (value, expected) => {
    expect(formatCompactNumber(value)).toBe(expected)
  })
})

describe('formatBytes', () => {
  it.each([
    [0, '0 B'],
    [512, '512 B'],
    [1023, '1023 B'],
    [1024, '1.0 KiB'],
    [1536, '1.5 KiB'],
    [1024 * 1024 - 50, '1.0 MiB'],
    [1024 ** 4 * 2, '2.0 TiB'],
    [-1024, '0 B'],
    [Number.NaN, '0 B'],
    [Number.POSITIVE_INFINITY, '0 B'],
    [Number.NEGATIVE_INFINITY, '0 B'],
  ])('formatBytes(%d) -> %s', (value, expected) => {
    expect(formatBytes(value)).toBe(expected)
  })
})

describe('formatUptime', () => {
  it.each([
    [0, '0s'],
    [59.9, '59s'],
    [60, '1m 0s'],
    [3661, '1h 1m'],
    [93784, '1d 2h'],
    [-10, '0s'],
    [Number.NaN, '0s'],
    [Number.POSITIVE_INFINITY, '0s'],
    [Number.NEGATIVE_INFINITY, '0s'],
  ])('formatUptime(%d) -> %s', (value, expected) => {
    expect(formatUptime(value)).toBe(expected)
  })
})

describe('formatSummedDuration', () => {
  it.each([
    [null, null],
    [undefined, null],
    [0, null],
    [-100, null],
    [Number.NaN, null],
    [Number.POSITIVE_INFINITY, null],
    [Number.NEGATIVE_INFINITY, null],
    [1500, '1.5s'],
  ])('formatSummedDuration(%s) -> %s', (value, expected) => {
    expect(formatSummedDuration(value)).toBe(expected)
  })
})

describe('unescapeCodeContent', () => {
  it.each([
    ['line1\\nline2\\nline3', 'line1\nline2\nline3'],
    ['col1\\tcol2', 'col1\tcol2'],
    ['if x:\\n\\treturn y', 'if x:\n\treturn y'],
    ['normal text with\nreal newlines', 'normal text with\nreal newlines'],
    ['', ''],
    ['\\\\n', '\\n'],
    ['\\\\t', '\\t'],
    ['line1\\nline2\\\\nstill-line2', 'line1\nline2\\nstill-line2'],
  ])('unescapeCodeContent(%j) -> %j', (raw, expected) => {
    expect(unescapeCodeContent(raw)).toBe(expected)
  })
})

describe('formatCost', () => {
  it.each([
    [null, '$0.00'],
    [undefined, '$0.00'],
    [0, '$0.00'],
    [-0, '$0.00'],
    [0.005, '$0.0050'],
    [-0.005, '-$0.0050'],
    [-0.00001, '$0.0000'],
    [0.0012, '$0.0012'],
    [0.01, '$0.01'],
    [-0.01, '-$0.01'],
    [1.5, '$1.50'],
    [-1.5, '-$1.50'],
    [123.456, '$123.46'],
    [Number.NaN, '$0.00'],
    [Number.POSITIVE_INFINITY, '$0.00'],
    [Number.NEGATIVE_INFINITY, '$0.00'],
  ])('formatCost(%s) -> %s', (value, expected) => {
    expect(formatCost(value as number | null | undefined)).toBe(expected)
  })
})
