import { describe, expect, it } from 'vitest'
import { parsePageSize } from '../pageParams'

describe('parsePageSize', () => {
  const options = [10, 20, 50] as const

  it('returns matching option when raw value is in the allowlist', () => {
    expect(parsePageSize('10', options, 20)).toBe(10)
    expect(parsePageSize('20', options, 20)).toBe(20)
    expect(parsePageSize('50', options, 20)).toBe(50)
  })

  it('falls back when raw value is missing, invalid, or outside the allowlist', () => {
    expect(parsePageSize(null, options, 20)).toBe(20)
    expect(parsePageSize('', options, 20)).toBe(20)
    expect(parsePageSize('100', options, 20)).toBe(20)
    expect(parsePageSize('0', options, 20)).toBe(20)
    expect(parsePageSize('-10', options, 20)).toBe(20)
    expect(parsePageSize('abc', options, 20)).toBe(20)
  })
})
