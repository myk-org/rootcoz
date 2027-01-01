import { describe, expect, it } from 'vitest'
import { buildRepoOptions, formatRepoRef, isGitHubRepoUrl, isGitLabRepoUrl, issueUrlMatchesRepoUrl, normalizeRepoUrl } from '../repoOptions'

describe('isGitHubRepoUrl', () => {
  it.each([
    ['https standard repo', 'https://github.com/kubevirt/cdi', true],
    ['http with .git suffix', 'http://github.com/kubevirt/cdi.git', true],
    ['git scheme mixed case and trailing slash', 'git://GitHub.com/KubeVirt/CDI.GIT/', true],
    ['embedded credentials stripped', 'https://user:pass@github.com/kubevirt/cdi.git', true], // pragma: allowlist secret
    ['leading-hyphen repo accepted', 'https://github.com/org/-repo', true],
    ['percent-escaped repo rejected', 'https://github.com/team/my%2Drepo', false],
    ['dot-only repo with .git suffix rejected', 'https://github.com/org/..git', false],
    ['nested path segments rejected', 'https://github.com/org/team/repo', false],
    ['deeper tree path rejected', 'https://github.com/org/repo/tree/main', false],
    ['custom port rejected', 'https://github.com:8443/org/repo', false],
    ['empty explicit port rejected', 'https://github.com:/org/repo', false],
    ['explicit default https port accepted', 'https://github.com:443/org/repo', true],
    ['host mismatch gitlab.com', 'https://gitlab.com/kubevirt/cdi', false],
    ['host suffix spoof rejected', 'https://evil-github.com/kubevirt/cdi', false],
    ['missing repo segment', 'https://github.com/kubevirt', false],
    ['traversal segment rejected', 'https://github.com/kubevirt/..', false],
    ['raw parent dot-segment collapsed by URL rejected', 'https://github.com/org/../other/repo', false],
    ['raw current dot-segment collapsed by URL rejected', 'https://github.com/org/./repo', false],
    ['trailing current dot-segment rejected', 'https://github.com/org/repo/.', false],
    ['nested trailing parent dot-segment rejected', 'https://github.com/org/sub/repo/..', false],
    ['percent-encoded parent dot-segment rejected', 'https://github.com/org/%2e%2e/other/repo', false],
    ['percent-encoded current dot-segment rejected', 'https://github.com/org/%2E/repo', false],
    ['backslash path traversal rejected', 'https://github.com/org\\..\\other/repo', false],
    ['dot-segment in query string still accepted', 'https://github.com/kubevirt/cdi?ref=../main', true],
    ['unsupported scheme rejected', 'ssh://github.com/kubevirt/cdi', false],
    ['empty string rejected', '', false],
    ['whitespace in url rejected', 'https://github.com/kubevirt/c di', false],
    ['trailing slash before .git rejected', 'https://github.com/group/proj/.git', false],
    ['double trailing slash accepted', 'https://github.com/group/proj//', true],
    ['C1 control char rejected', 'https://github.com/group/proj\u0085', false],
    ['zero-width format char rejected', 'https://github.com/group/\u200bproj', false],
  ])('%s (%j) -> %s', (_label, url, expected) => {
    expect(isGitHubRepoUrl(url)).toBe(expected)
  })
})

describe('issueUrlMatchesRepoUrl', () => {
  it.each([
    ['GitHub issue matches repo with .git and mixed case', 'https://github.com/Org/Repo/issues/42', 'https://GitHub.com/org/repo.git/', true],
    ['GitLab issue matches nested group repo with custom port', 'https://gitlab.example.com:8443/group/sub/proj/-/issues/7', 'https://gitlab.example.com:8443/group/sub/proj.git', true],
    ['GitLab issue matches repo with percent-encoded .git suffix', 'https://gitlab.example.com/group/sub/repo/-/issues/42', 'https://gitlab.example.com/group/sub/repo%2Egit', true],
    ['git:// repo matches HTTPS issue URL', 'https://github.com/org/repo/issues/1', 'git://github.com/org/repo.git', true],
    ['HTTP GitHub issue rejected against git:// GitHub repo', 'http://github.com/org/repo/issues/1', 'git://github.com/org/repo.git', false],
    ['HTTPS GitHub issue accepted against HTTP GitHub repo', 'https://github.com/org/repo/issues/1', 'http://github.com/org/repo.git', true],
    ['HTTP GitHub issue rejected against HTTPS GitHub repo', 'http://github.com/org/repo/issues/1', 'https://github.com/org/repo', false],
    ['HTTP GitLab issue rejected against HTTPS GitLab repo', 'http://gitlab.example.com/group/proj/-/issues/7', 'https://gitlab.example.com/group/proj', false],
    ['HTTPS GitLab issue rejected against HTTP GitLab repo', 'https://gitlab.example.com/group/proj/-/issues/7', 'http://gitlab.example.com/group/proj', false],
    ['git:// repo with explicit custom port rejected against port-less HTTPS issue', 'https://gitlab.example.com/group/proj/-/issues/7', 'git://gitlab.example.com:8443/group/proj', false],
    ['git:// repo with implicit port matches default-port HTTPS issue', 'https://gitlab.example.com/group/proj/-/issues/7', 'git://gitlab.example.com/group/proj', true],
    ['git:// repo with explicit :9418 matches default-port HTTPS issue', 'https://gitlab.example.com/group/proj/-/issues/7', 'git://gitlab.example.com:9418/group/proj', true],
    ['git:// repo with implicit port rejected against :8443 HTTPS issue', 'https://gitlab.example.com:8443/group/proj/-/issues/7', 'git://gitlab.example.com/group/proj', false],
    ['git:// repo with explicit :9418 rejected against :8443 HTTPS issue', 'https://gitlab.example.com:8443/group/proj/-/issues/7', 'git://gitlab.example.com:9418/group/proj', false],
    ['git:// repo with non-default :2222 rejected against default-port HTTPS issue', 'https://gitlab.example.com/group/proj/-/issues/7', 'git://gitlab.example.com:2222/group/proj', false],
    ['different repo rejected', 'https://gitlab.example.com/group/other/-/issues/7', 'https://gitlab.example.com/group/proj', false],
    ['repo path prefix collision rejected', 'https://github.com/org/repo-2/issues/1', 'https://github.com/org/repo', false],
    ['different host rejected', 'https://gitlab-other.example.com/group/proj/-/issues/7', 'https://gitlab.example.com/group/proj', false],
    ['different port rejected for HTTP(S) repo', 'https://gitlab.example.com/group/proj/-/issues/7', 'https://gitlab.example.com:8443/group/proj', false],
    ['non-HTTP(S) issue URL rejected', 'git://github.com/org/repo/issues/1', 'https://github.com/org/repo', false],
    ['path traversal in issue URL rejected', 'https://github.com/org/repo/../other/issues/1', 'https://github.com/org/repo', false],
    ['git:// IDN repo matches punycode HTTPS issue URL', 'https://xn--strae-oqa.example/group/proj/-/issues/1', 'git://straße.example/group/proj.git', true],
    ['git:// IDN repo matches Unicode HTTPS issue URL', 'https://straße.example/group/proj/-/issues/1', 'git://straße.example/group/proj.git', true],
    ['git:// IDN repo does not match ASCII fallback host', 'https://strasse.example/group/proj/-/issues/1', 'git://straße.example/group/proj.git', false],
    ['git:// literal percent-encoded host rejected', 'https://xn--strae-oqa.example/group/proj/-/issues/1', 'git://stra%C3%9Fe.example/group/proj.git', false],
    ['git:// IPv6 repo matches HTTPS IPv6 issue URL', 'https://[::1]/group/proj/-/issues/1', 'git://[::1]/group/proj.git', true],
  ])('%s -> %s', (_label, issueUrl, repoUrl, expected) => {
    expect(issueUrlMatchesRepoUrl(issueUrl, repoUrl)).toBe(expected)
  })
})

describe('isGitLabRepoUrl', () => {
  it.each([
    // Fallback to gitlab.com when gitlabUrl is empty/unset
    ['fallback https on gitlab.com', 'https://gitlab.com/group/project', undefined, true],
    ['fallback http nested groups with .git', 'http://gitlab.com/group/sub/project.git', '', true],
    ['fallback git scheme with whitespace gitlabUrl', 'git://gitlab.com/group/project/', '   ', true],
    ['fallback git scheme with explicit :9418', 'git://gitlab.com:9418/group/project', undefined, true],
    ['fallback git scheme rejects non-default :2222', 'git://gitlab.com:2222/group/project', undefined, false],
    ['fallback embedded credentials stripped', 'https://oauth2:secret@gitlab.com/group/project.git', undefined, true], // pragma: allowlist secret
    ['fallback rejects custom port on gitlab.com', 'https://gitlab.com:8443/group/project', undefined, false],
    ['fallback rejects empty explicit port on gitlab.com', 'https://gitlab.com:/group/project', undefined, false],
    ['fallback rejects non-gitlab host', 'https://github.com/org/repo', undefined, false],
    // Configured GitLab instance
    ['configured host https', 'https://gitlab.example.com/group/project', 'https://gitlab.example.com', true],
    ['configured host nested groups and .git', 'https://gitlab.example.com/group/sub/deep/project.git', 'https://gitlab.example.com/', true],
    ['configured host git scheme', 'git://gitlab.example.com/group/project', 'https://gitlab.example.com', true],
    ['configured host git scheme with explicit :9418', 'git://gitlab.example.com:9418/group/project', 'https://gitlab.example.com', true],
    ['configured host git scheme rejects non-default :2222', 'git://gitlab.example.com:2222/group/project', 'https://gitlab.example.com', false],
    ['configured host :8443 rejects implicit git scheme', 'git://gitlab.example.com/group/project', 'https://gitlab.example.com:8443', false],
    ['configured host :8443 rejects explicit :9418 git scheme', 'git://gitlab.example.com:9418/group/project', 'https://gitlab.example.com:8443', false],
    ['configured host embedded credentials stripped', 'https://user:token@gitlab.example.com/group/project', 'https://gitlab.example.com', true], // pragma: allowlist secret
    ['configured host custom port match', 'https://gitlab.example.com:8443/group/project', 'https://gitlab.example.com:8443', true],
    ['configured host custom port mismatch', 'https://gitlab.example.com/group/project', 'https://gitlab.example.com:8443', false],
    ['configured host empty explicit port rejected', 'https://gitlab.example.com:/group/project', 'https://gitlab.example.com', false],
    ['configured IPv6 host empty explicit port rejected', 'https://[::1]:/group/project', 'https://[::1]', false],
    ['configured IPv6 host explicit numeric port accepted', 'https://[::1]:8443/group/project', 'https://[::1]:8443', true],
    ['configured IPv6 host git scheme accepted', 'git://[::1]/group/proj.git', 'https://[::1]', true],
    ['configured IDN host git scheme matches punycode base', 'git://straße.example/group/proj.git', 'https://xn--strae-oqa.example', true],
    ['configured IDN host git scheme matches Unicode base', 'git://straße.example/group/proj.git', 'https://straße.example', true],
    ['configured IDN host git scheme rejects ASCII fallback base', 'git://straße.example/group/proj.git', 'https://strasse.example', false],
    ['configured IDN host rejects literal percent-encoded git host', 'git://stra%C3%9Fe.example/group/proj.git', 'https://xn--strae-oqa.example', false],
    ['fallback rejects literal percent-encoded git host', 'git://git%6cab.com/group/proj.git', undefined, false],
    ['invalid gitlabUrl with empty explicit port rejected', 'https://gitlab.example.com/group/project', 'https://gitlab.example.com:', false],
    ['configured host explicit https default port matches', 'https://gitlab.example:443/g/r', 'https://gitlab.example', true],
    ['configured host explicit http default port matches', 'http://gitlab.example:80/g/r', 'http://gitlab.example', true],
    ['configured host git scheme matches https base', 'git://gitlab.example/g/r', 'https://gitlab.example', true],
    ['configured host http rejected against https base', 'http://gitlab.example/g/r', 'https://gitlab.example', false],
    ['configured host https rejected against http base', 'https://gitlab.example/g/r', 'http://gitlab.example', false],
    ['raw Unicode repo path accepted', 'https://gitlab.example/demo-group/répo', 'https://gitlab.example', true],
    ['valid unreserved percent-escape accepted', 'https://gitlab.example/demo-group/demo%2Drepo', 'https://gitlab.example', true],
    ['percent-encoded slash rejected', 'https://gitlab.example/demo-group/sub%2Frepo', 'https://gitlab.example', false],
    ['percent-encoded space rejected', 'https://gitlab.example/demo-group/demo%20repo', 'https://gitlab.example', false],
    ['percent-encoded dotdot segment rejected', 'https://gitlab.example/demo-group/%2E%2E', 'https://gitlab.example', false],
    ['configured base subpath match', 'https://git.corp.internal/gitlab/group/sub/project.git', 'https://git.corp.internal/gitlab', true],
    ['configured base subpath prefix spoof rejected', 'https://git.corp.internal/gitlab-other/group/project', 'https://git.corp.internal/gitlab', false],
    ['configured base subpath missing prefix rejected', 'https://git.corp.internal/group/project', 'https://git.corp.internal/gitlab', false],
    ['configured base subpath single segment rejected', 'https://git.corp.internal/gitlab/only-group', 'https://git.corp.internal/gitlab', false],
    ['host mismatch against configured instance', 'https://gitlab.com/group/project', 'https://gitlab.example.com', false],
    ['invalid gitlabUrl scheme rejected', 'https://gitlab.example.com/group/project', 'git://gitlab.example.com', false],
    ['invalid gitlabUrl with credentials rejected', 'https://gitlab.example.com/group/project', 'https://user:pass@gitlab.example.com', false], // pragma: allowlist secret
    ['invalid gitlabUrl with query rejected', 'https://gitlab.example.com/group/project', 'https://gitlab.example.com?x=1', false],
    ['invalid repo traversal segment rejected', 'https://gitlab.example.com/group/..', 'https://gitlab.example.com', false],
    ['raw parent dot-segment collapsed by URL rejected', 'https://gitlab.example.com/group/../other/repo', 'https://gitlab.example.com', false],
    ['raw current dot-segment collapsed by URL rejected', 'https://gitlab.example.com/group/./repo', 'https://gitlab.example.com', false],
    ['nested trailing parent dot-segment rejected', 'https://gitlab.example.com/group/sub/repo/..', 'https://gitlab.example.com', false],
    ['percent-encoded parent dot-segment rejected', 'https://gitlab.example.com/group/%2e%2e/other/repo', 'https://gitlab.example.com', false],
    ['backslash path traversal rejected', 'https://gitlab.example.com/group\\..\\other/repo', 'https://gitlab.example.com', false],
    ['raw dot-segment in gitlabUrl base rejected', 'https://gitlab.example.com/other/group/proj', 'https://gitlab.example.com/gitlab/../other', false],
    ['trailing slash before .git rejected', 'https://gitlab.example.com/group/proj/.git', 'https://gitlab.example.com', false],
    ['double trailing slash accepted', 'https://gitlab.example.com/group/proj//', 'https://gitlab.example.com', true],
    ['uppercase .GIT suffix accepted', 'https://gitlab.example.com/group/proj.GIT', 'https://gitlab.example.com', true],
    ['C1 control char in url rejected', 'https://gitlab.example.com/group/proj\u009b', 'https://gitlab.example.com', false],
    ['zero-width format char in url rejected', 'https://gitlab.example.com/group/proj\u200b', 'https://gitlab.example.com', false],
    ['zero-width format char in gitlabUrl rejected', 'https://gitlab.example.com/group/proj', 'https://gitlab.example.com/\u200f', false],
  ])('%s (%j, base=%j) -> %s', (_label, url, gitlabUrl, expected) => {
    expect(isGitLabRepoUrl(url, gitlabUrl)).toBe(expected)
  })
})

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
