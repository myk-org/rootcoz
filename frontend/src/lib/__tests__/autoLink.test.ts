import { describe, it, expect } from 'vitest'
import {
  trimTrailingPunctuation,
  deduplicateMatches,
  autoLinkAnalysis,
  buildFileUrl,
  matchRepo,
  type LinkMatch,
  type RepoUrl,
} from '../autoLink'

describe('trimTrailingPunctuation', () => {
  it.each([
    ['https://example.com.', 'https://example.com'],
    ['https://example.com,', 'https://example.com'],
    ['https://example.com;', 'https://example.com'],
    ['https://example.com>', 'https://example.com'],
    ['https://example.com/path)', 'https://example.com/path'],
    // Period is stripped first, then the unbalanced paren
    ['https://example.com/path).', 'https://example.com/path'],
    // Balanced parens are kept
    ['https://en.wikipedia.org/wiki/Foo_(bar)', 'https://en.wikipedia.org/wiki/Foo_(bar)'],
  ])('trimTrailingPunctuation(%j) -> %j', (raw, expected) => {
    expect(trimTrailingPunctuation(raw)).toBe(expected)
  })
})

describe('deduplicateMatches', () => {
  it.each([
    {
      name: 'removes overlapping matches keeping the earlier one',
      matches: [
        { start: 0, end: 30, text: 'first', href: 'https://a.com' },
        { start: 10, end: 40, text: 'overlap', href: 'https://b.com' },
        { start: 50, end: 70, text: 'no-overlap', href: 'https://c.com' },
      ] as LinkMatch[],
      expectedTexts: ['first', 'no-overlap'],
    },
    {
      name: 'keeps all non-overlapping matches',
      matches: [
        { start: 0, end: 5, text: 'a', href: 'x' },
        { start: 5, end: 10, text: 'b', href: 'y' },
        { start: 10, end: 15, text: 'c', href: 'z' },
      ] as LinkMatch[],
      expectedTexts: ['a', 'b', 'c'],
    },
    { name: 'returns empty for empty input', matches: [] as LinkMatch[], expectedTexts: [] },
  ])('$name', ({ matches, expectedTexts }) => {
    expect(deduplicateMatches(matches).map((m) => m.text)).toEqual(expectedTexts)
  })
})

describe('buildFileUrl', () => {
  it.each([
    ['https://github.com/org/repo', 'src/main.py', undefined, 'HEAD', 'https://github.com/org/repo/blob/HEAD/src/main.py'],
    ['https://github.com/org/repo', 'src/main.py', 42, 'HEAD', 'https://github.com/org/repo/blob/HEAD/src/main.py#L42'],
    ['https://github.com/org/repo', 'src/main.py', '99', 'HEAD', 'https://github.com/org/repo/blob/HEAD/src/main.py#L99'],
    ['https://github.com/org/repo', 'file.py', 0, 'HEAD', 'https://github.com/org/repo/blob/HEAD/file.py#L0'],
    ['https://github.com/org/repo/', 'conftest.py', undefined, 'HEAD', 'https://github.com/org/repo/blob/HEAD/conftest.py'],
    ['https://github.com/org/repo', 'file.ts', undefined, 'HEAD', 'https://github.com/org/repo/blob/HEAD/file.ts'],
    ['https://github.com/org/repo', 'src/main.py', undefined, 'develop', 'https://github.com/org/repo/blob/develop/src/main.py'],
  ])('buildFileUrl(%j, %j, %s, %j)', (baseUrl, filePath, line, ref, expected) => {
    expect(buildFileUrl(baseUrl, filePath, line, ref)).toBe(expected)
  })
})

describe('autoLinkAnalysis URL examples', () => {
  it.each([
    {
      name: 'GitHub PR URL becomes a named link',
      text: 'see https://github.com/org/repo/pull/42 for details',
      expected: [
        { type: 'text', text: 'see ' },
        { type: 'link', text: 'org/repo#42', href: 'https://github.com/org/repo/pull/42' },
        { type: 'text', text: ' for details' },
      ],
    },
    {
      name: 'GitHub issue URL becomes a named link',
      text: 'fix https://github.com/org/repo/issues/99',
      expected: [
        { type: 'text', text: 'fix ' },
        { type: 'link', text: 'org/repo#99', href: 'https://github.com/org/repo/issues/99' },
      ],
    },
    {
      name: 'Jira URL becomes the ticket key',
      text: 'tracked in https://jira.example.com/browse/PROJ-123 already',
      expected: [
        { type: 'text', text: 'tracked in ' },
        { type: 'link', text: 'PROJ-123', href: 'https://jira.example.com/browse/PROJ-123' },
        { type: 'text', text: ' already' },
      ],
    },
    {
      name: 'generic URL becomes a clickable link',
      text: 'visit https://docs.example.com/guide please',
      expected: [
        { type: 'text', text: 'visit ' },
        { type: 'link', text: 'https://docs.example.com/guide', href: 'https://docs.example.com/guide' },
        { type: 'text', text: ' please' },
      ],
    },
    { name: 'no URLs at all stays plain text', text: 'plain text without links', expected: [{ type: 'text', text: 'plain text without links' }] },
  ])('$name', ({ text, expected }) => {
    expect(autoLinkAnalysis(text, [])).toEqual(expected)
  })
})

describe('autoLinkAnalysis with repoUrls', () => {
  const repo: RepoUrl[] = [{ name: 'my-repo', url: 'https://github.com/org/my-repo', ref: 'main' }]

  it.each([
    {
      name: 'links repo files, line numbers, and deep paths',
      text: 'see conftest.py for setup',
      expected: [
        { type: 'text', text: 'see ' },
        { type: 'link', text: 'conftest.py', href: 'https://github.com/org/my-repo/blob/main/conftest.py' },
        { type: 'text', text: ' for setup' },
      ],
    },
    {
      name: 'links file path with line number',
      text: 'error at utilities/utils.py:361',
      expected: [
        { type: 'text', text: 'error at ' },
        { type: 'link', text: 'utilities/utils.py:361', href: 'https://github.com/org/my-repo/blob/main/utilities/utils.py#L361' },
      ],
    },
    {
      name: 'links deep nested file path',
      text: 'check path/to/deep/file.yaml',
      expected: [
        { type: 'text', text: 'check ' },
        { type: 'link', text: 'path/to/deep/file.yaml', href: 'https://github.com/org/my-repo/blob/main/path/to/deep/file.yaml' },
      ],
    },
    { name: 'no file paths stays plain text', text: 'no files here', expected: [{ type: 'text', text: 'no files here' }] },
    {
      name: 'a URL ending in .py is one link (URL takes priority over file-path matching)',
      text: 'see https://github.com/org/repo/blob/main/conftest.py for details',
      expected: [
        { type: 'text', text: 'see ' },
        { type: 'link', text: 'https://github.com/org/repo/blob/main/conftest.py', href: 'https://github.com/org/repo/blob/main/conftest.py' },
        { type: 'text', text: ' for details' },
      ],
    },
    {
      name: 'handles mixed text with both file paths and URLs',
      text: 'Fix conftest.py as shown in https://github.com/org/repo/pull/10 review',
      expected: [
        { type: 'text', text: 'Fix ' },
        { type: 'link', text: 'conftest.py', href: 'https://github.com/org/my-repo/blob/main/conftest.py' },
        { type: 'text', text: ' as shown in ' },
        { type: 'link', text: 'org/repo#10', href: 'https://github.com/org/repo/pull/10' },
        { type: 'text', text: ' review' },
      ],
    },
    {
      name: 'Jira URLs are detected alongside repo file links',
      text: 'see https://jira.example.com/browse/BUG-42 for context',
      expected: [
        { type: 'text', text: 'see ' },
        { type: 'link', text: 'BUG-42', href: 'https://jira.example.com/browse/BUG-42' },
        { type: 'text', text: ' for context' },
      ],
    },  ])('$name', ({ text, expected }) => {
    expect(autoLinkAnalysis(text, repo)).toEqual(expected)
  })

  it.each([
    {
      name: 'file-path matching is skipped when repoUrls is empty',
      text: 'see conftest.py for setup',
      repos: [] as RepoUrl[],
      expectedLinks: [],
    },
    {
      name: 'strips trailing slash from repo URL before building href',
      text: 'edit main.py now',
      repos: [{ name: 'repo', url: 'https://github.com/org/repo/', ref: 'main' }] as RepoUrl[],
      expectedLinks: [{ text: 'main.py', href: 'https://github.com/org/repo/blob/main/main.py' }],
    },
    {
      name: 'uses the repo ref in file links',
      text: 'see conftest.py for setup',
      repos: [{ name: 'my-repo', url: 'https://github.com/org/my-repo', ref: 'v2.0.0' }] as RepoUrl[],
      expectedLinks: [{ text: 'conftest.py', href: 'https://github.com/org/my-repo/blob/v2.0.0/conftest.py' }],
    },
    {
      name: 'matches file path to the correct repo by name prefix',
      text: 'check infra/config.yaml here',
      repos: [
        { name: 'tests', url: 'https://github.com/org/tests', ref: 'main' },
        { name: 'infra', url: 'https://github.com/org/infra', ref: 'develop' },
      ] as RepoUrl[],
      // Path href is config.yaml (stripped prefix) inside the infra repo; the label keeps the typed path
      expectedLinks: [{ text: 'infra/config.yaml', href: 'https://github.com/org/infra/blob/develop/config.yaml' }],
    },
    {
      name: 'unmatched file paths stay unlinked in multi-repo mode',
      text: 'see conftest.py for setup',
      repos: [
        { name: 'tests', url: 'https://github.com/org/tests', ref: 'main' },
        { name: 'infra', url: 'https://github.com/org/infra', ref: 'develop' },
      ] as RepoUrl[],
      expectedLinks: [],
    },
    {
      name: 'does not match version-string directory paths (dot/digit lookbehinds)',
      text: 'Python 3.11/path.py is broken',
      repos: repo,
      expectedLinks: [],
    },
    {
      name: 'still matches directory paths whose name ends with a digit',
      text: 'see test1/file.py for details',
      repos: repo,
      expectedLinks: [{ text: 'test1/file.py', href: 'https://github.com/org/my-repo/blob/main/test1/file.py' }],
    },
  ])('$name', ({ text, repos, expectedLinks }) => {
    const links = autoLinkAnalysis(text, repos)
      .filter((s) => s.type === 'link')
      .map(({ text: linkText, href }) => ({ text: linkText, href }))
    expect(links).toEqual(expectedLinks)
  })

  it('matches the common file extensions', () => {
    const extensions = ['yaml', 'yml', 'json', 'toml', 'sh', 'js', 'ts', 'go', 'java', 'groovy', 'rs']
    for (const ext of extensions) {
      const links = autoLinkAnalysis(`file config.${ext} here`, repo).filter((s) => s.type === 'link')
      expect(links).toEqual([
        { type: 'link', text: `config.${ext}`, href: `https://github.com/org/my-repo/blob/main/config.${ext}` },
      ])
    }
  })
})

describe('matchRepo', () => {
  it('throws on empty repos, resolves prefix matches, and only falls back in single-repo mode', () => {
    expect(() => matchRepo('some/file.py', [])).toThrow('matchRepo requires at least one repo')

    const multi: RepoUrl[] = [
      { name: 'tests', url: 'https://github.com/org/tests', ref: 'main' },
      { name: 'infra', url: 'https://github.com/org/infra', ref: 'develop' },
    ]
    expect(matchRepo('infra/config.yaml', multi)).toEqual({ repo: multi[1], prefixMatched: true })

    const single: RepoUrl[] = [{ name: 'my-repo', url: 'https://github.com/org/my-repo', ref: 'main' }]
    expect(matchRepo('conftest.py', single)).toEqual({ repo: single[0], prefixMatched: false })

    // conftest.py matches no multi-repo prefix, so no repo is picked at all
    const unmatched = matchRepo('conftest.py', multi)
    expect(unmatched).toEqual({ prefixMatched: false })
    expect(unmatched.repo).toBeUndefined()
  })
})
