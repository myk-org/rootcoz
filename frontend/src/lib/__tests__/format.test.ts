import { describe, expect, it } from 'vitest'
import { formatCompactNumber, formatCost, unescapeCodeContent } from '../format'

describe('formatCompactNumber', () => {
  it.each([
    [0, '0'],
    [999, '999'],
    [1_000, '1K'],
    [1_500, '1.5K'],
    [15_000, '15K'],
    [1_000_000, '1M'],
    [1_500_000, '1.5M'],
    [10_000_000, '10M'],
  ])('formatCompactNumber(%d) -> %s', (value, expected) => {
    expect(formatCompactNumber(value)).toBe(expected)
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
    [0.005, '$0.0050'],
    [0.0012, '$0.0012'],
    [0.01, '$0.01'],
    [1.5, '$1.50'],
    [123.456, '$123.46'],
  ])('formatCost(%s) -> %s', (value, expected) => {
    expect(formatCost(value as number | null | undefined)).toBe(expected)
  })
})
