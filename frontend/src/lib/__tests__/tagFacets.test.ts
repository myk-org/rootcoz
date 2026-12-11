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
    ['Café', 'caf'],
    ['A'.repeat(40), 'a'.repeat(32)],
    [`${'a'.repeat(31)}-b`, 'a'.repeat(31)],
  ])('maps %j to %j', (input, expected) => {
    expect(slugifyFacetId(input)).toBe(expected)
  })

  it.each(['日本語', '中文', '한국어', '!!!', '???', '---', '🚀', '\u3f21', '!?'])(
    'produces a deterministic valid FACET_ID_RE slug for non-ASCII/symbol name %j',
    (name) => {
      const slug = slugifyFacetId(name)
      expect(slug).not.toBe('')
      expect(FACET_ID_RE.test(slug)).toBe(true)
      expect(slugifyFacetId(name)).toBe(slug)
      expect(slugifyFacetId(`  ${name}  `)).toBe(slug)
    },
  )

  it('avoids collisions across distinct non-ASCII, symbol-only, and UTF-8 boundary names', () => {
    const names = ['日本語', '中文', '한국어', '!!!', '???', '---', '🚀', '\u3f21', '!?']
    const slugs = names.map(slugifyFacetId)
    expect(new Set(slugs).size).toBe(names.length)
    expect(slugifyFacetId('Café')).not.toBe(slugifyFacetId('Cafe'))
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
