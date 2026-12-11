import { describe, expect, it } from 'vitest'
import { buildRepoOptions, formatRepoRef, normalizeRepoUrl } from '../repoOptions'

describe('normalizeRepoUrl', () => {
  it.each([
    ['https://github.com/kubevirt/containerized-data-importer.git', 'https://github.com/kubevirt/containerized-data-importer'],
    ['https://github.com/kubevirt/containerized-data-importer/', 'https://github.com/kubevirt/containerized-data-importer'],
    ['https://GitHub.com/KubeVirt/containerized-data-importer.git/', 'https://github.com/KubeVirt/containerized-data-importer'],
    ['https://user:pass@github.com/kubevirt/cdi.GIT///', 'https://github.com/kubevirt/cdi'], // pragma: allowlist secret
    ['git@github.com:kubevirt/cdi.git/', 'git@github.com:kubevirt/cdi'],
  ])('normalizes %j -> %j', (raw, expected) => {
    expect(normalizeRepoUrl(raw)).toBe(expected)
  })
})

describe('formatRepoRef', () => {
  it('shortens 40-char commit SHAs to 7 chars and keeps branch names intact', () => {
    expect(formatRepoRef('87b98b49e2c5802816cbb787dadac9475c0cab32')).toBe('87b98b4') // pragma: allowlist secret
    expect(formatRepoRef('main')).toBe('main')
    expect(formatRepoRef('release-v1.60')).toBe('release-v1.60')
  })
})

describe('buildRepoOptions', () => {
  it('keeps a single repo with its clean display name unchanged', () => {
    const options = buildRepoOptions([
      {
        name: 'containerized-data-importer',
        url: 'https://github.com/kubevirt/containerized-data-importer',
        ref: 'main',
      },
    ])

    expect(options).toHaveLength(1)
    expect(options[0].label).toBe('containerized-data-importer')
    expect(options[0].url).toBe('https://github.com/kubevirt/containerized-data-importer')
  })

  it('keeps distinct repo display names clean without ref suffixes', () => {
    const options = buildRepoOptions([
      { name: 'tests-repo', url: 'https://github.com/org/tests-repo', ref: 'main' },
      { name: 'product-repo', url: 'https://github.com/org/product-repo', ref: 'release-1.0' },
    ])

    expect(options.map((o) => o.label)).toEqual(['tests-repo', 'product-repo'])
    expect(new Set(options.map((o) => o.value)).size).toBe(2)
  })

  it('collapses duplicate entries with the same normalized URL and same ref into one entry', () => {
    const options = buildRepoOptions([
      {
        name: 'containerized-data-importer',
        url: 'https://github.com/kubevirt/containerized-data-importer.git',
        ref: 'main',
      },
      {
        name: 'containerized-data-importer',
        url: 'https://github.com/kubevirt/containerized-data-importer/',
        ref: 'main',
      },
    ])

    expect(options).toHaveLength(1)
    expect(options[0].label).toBe('containerized-data-importer')
    // Preserves the first entry's original URL for submission.
    expect(options[0].url).toBe('https://github.com/kubevirt/containerized-data-importer.git')
  })

  it('preserves same-name repos at different refs with distinct values and shortened SHA labels', () => {
    const sha = '87b98b49e2c5802816cbb787dadac9475c0cab32' // pragma: allowlist secret
    const options = buildRepoOptions([
      {
        name: 'containerized-data-importer',
        url: 'https://github.com/kubevirt/containerized-data-importer',
        ref: sha,
      },
      {
        name: 'containerized-data-importer',
        url: 'https://github.com/kubevirt/containerized-data-importer.git',
        ref: 'main',
      },
    ])

    expect(options).toHaveLength(2)
    expect(options[0].label).toBe('containerized-data-importer @ 87b98b4')
    expect(options[1].label).toBe('containerized-data-importer @ main')
    expect(options[0].value).not.toBe(options[1].value)
    // Original URLs preserved verbatim for submission.
    expect(options[0].url).toBe('https://github.com/kubevirt/containerized-data-importer')
    expect(options[1].url).toBe('https://github.com/kubevirt/containerized-data-importer.git')
  })

  it('qualifies forks that share both display name and ref', () => {
    const options = buildRepoOptions([
      { name: 'cdi', url: 'https://github.com/kubevirt/cdi', ref: 'main' },
      { name: 'cdi', url: 'https://github.com/myfork/cdi', ref: 'main' },
    ])

    expect(options).toHaveLength(2)
    expect(options[0].label).toBe('cdi @ main (kubevirt/cdi)')
    expect(options[1].label).toBe('cdi @ main (myfork/cdi)')
    expect(options[0].value).not.toBe(options[1].value)
  })

  it('expands colliding 7-char SHA prefixes to full refs within the same repo', () => {
    const shaA = '87b98b49e2c5802816cbb787dadac9475c0cab32' // pragma: allowlist secret
    const shaB = '87b98b4000000000000000000000000000000001' // pragma: allowlist secret
    const options = buildRepoOptions([
      { name: 'cdi', url: 'https://github.com/kubevirt/cdi', ref: shaA },
      { name: 'cdi', url: 'https://github.com/kubevirt/cdi', ref: shaB },
    ])

    expect(options).toHaveLength(2)
    expect(options[0].label).toBe(`cdi @ ${shaA}`)
    expect(options[1].label).toBe(`cdi @ ${shaB}`)
    expect(options[0].label).not.toBe(options[1].label)
  })

  it('qualifies mirrors on different hosts that share path, name, and ref', () => {
    const options = buildRepoOptions([
      { name: 'cdi', url: 'https://github.com/kubevirt/cdi', ref: 'main' },
      { name: 'cdi', url: 'https://gitlab.example.com/kubevirt/cdi', ref: 'main' },
    ])

    expect(options).toHaveLength(2)
    expect(options[0].label).toBe('cdi @ main (github.com/kubevirt/cdi)')
    expect(options[1].label).toBe('cdi @ main (gitlab.example.com/kubevirt/cdi)')
    expect(options[0].label).not.toBe(options[1].label)
  })

  it.each([
    [undefined, 'https://github.com/kubevirt/cdi.git', 'cdi'],
    ['', 'https://github.com/kubevirt/cdi/', 'cdi'],
    ['   ', 'https://github.com/kubevirt/cdi.git///', 'cdi'],
  ])('falls back to repoNameFromUrl when repo.name is %j', (name, url, expectedName) => {
    const options = buildRepoOptions([{ name, url, ref: 'main' }])
    expect(options).toHaveLength(1)
    expect(options[0].name).toBe(expectedName)
    expect(options[0].label).toBe(expectedName)
  })

  it('skips entries with blank URLs and guarantees distinct values and labels across colliding repos', () => {
    expect(buildRepoOptions(undefined)).toEqual([])
    expect(buildRepoOptions([])).toEqual([])

    const options = buildRepoOptions([
      { name: 'ignored', url: '   ', ref: 'main' },
      { url: 'https://github.com/org-a/shared.git', ref: 'main' },
      { url: 'https://github.com/org-b/shared', ref: 'main' },
      { name: 'shared', url: 'http://github.com/org-a/shared', ref: 'main' },
    ])

    expect(options).toHaveLength(3)
    expect(new Set(options.map((o) => o.value)).size).toBe(3)
    expect(new Set(options.map((o) => o.label)).size).toBe(3)
  })
})
