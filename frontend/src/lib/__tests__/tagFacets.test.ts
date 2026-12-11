import { describe, expect, it } from 'vitest'
import {
  FACET_ID_RE,
  parseTagFacetsJson,
  serializeTagFacets,
  slugifyFacetId,
} from '@/lib/tagFacets'

describe('slugifyFacetId', () => {
  it.each<[string, string]>([
    ['', ''],
    ['   ', ''],
    ['Storage class', 'storage-class'],
    ['  Platform 2.0  ', 'platform-2-0'],
    ['Cafe', 'cafe'],
    ['Caf', 'caf'],
    ['a'.repeat(32), 'a'.repeat(32)],
  ])('maps ASCII name %j to %j', (input, expected) => {
    expect(slugifyFacetId(input)).toBe(expected)
  })

  it.each([
    '日本語',
    '中文',
    '한국어',
    '!!!',
    '???',
    '---',
    '🚀',
    '\u3f21',
    '!?',
    'Café',
    'Cafè',
    `${'a'.repeat(31)}-b`,
    `${'a'.repeat(31)}-c`,
    'A'.repeat(40),
  ])(
    'produces a deterministic valid FACET_ID_RE slug for non-ASCII, symbol, or over-long name %j',
    (name) => {
      const slug = slugifyFacetId(name)
      expect(slug).not.toBe('')
      expect(FACET_ID_RE.test(slug)).toBe(true)
      expect(slugifyFacetId(name)).toBe(slug)
      expect(slugifyFacetId(`  ${name}  `)).toBe(slug)
    },
  )

  it('avoids collisions across non-ASCII, diacritic, symbol-only, UTF-8 boundary, and truncated names', () => {
    const names = [
      '日本語',
      '中文',
      '한국어',
      '!!!',
      '???',
      '---',
      '🚀',
      '\u3f21',
      '!?',
      'Cafe',
      'Caf',
      'Café',
      'Cafè',
      `${'a'.repeat(31)}-b`,
      `${'a'.repeat(31)}-c`,
    ]
    const slugs = names.map((name) => slugifyFacetId(name))
    expect(new Set(slugs).size).toBe(names.length)
  })

  it.each<[string, string[], string]>([
    ['Platform', ['platform'], 'platform-2'],
    ['Platform', ['platform', 'platform-2'], 'platform-3'],
    ['a'.repeat(32), ['a'.repeat(32)], `${'a'.repeat(30)}-2`],
    [`${'a'.repeat(29)}-b`, [`${'a'.repeat(29)}-b`], `${'a'.repeat(29)}-2`],
  ])('disambiguates %j against sibling IDs %j -> %j', (name, siblings, expected) => {
    const slug = slugifyFacetId(name, siblings)
    expect(slug).toBe(expected)
    expect(FACET_ID_RE.test(slug)).toBe(true)
    expect(siblings).not.toContain(slug)
  })
})

describe('parseTagFacetsJson and serializeTagFacets', () => {
  it.each(['', '   ', 'not-json', '{}', 'null', '42'])('returns [] for invalid input %j', (raw) => {
    expect(parseTagFacetsJson(raw)).toEqual([])
  })

  it('round-trips facets while trimming whitespace and deduplicating tags', () => {
    const serialized = serializeTagFacets([
      {
        id: ' platform ',
        name: ' Platform ',
        options: [{ label: ' AWS ', tags: ['aws', ' aws ', '', 'gcp'] }],
      },
    ])
    expect(parseTagFacetsJson(serialized)).toEqual([
      {
        id: 'platform',
        name: 'Platform',
        options: [{ label: 'AWS', tags: ['aws', 'gcp'] }],
      },
    ])
  })
})
