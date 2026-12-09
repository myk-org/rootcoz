import { describe, it, expect } from 'vitest'
import {
  composeGreenwaveCommentPreview,
  dedupeStrings,
  findLiteralPlaceholders,
  findUnresolvedTemplatePlaceholders,
  placeholdersNeedBuildTag,
  renderGreenwaveTemplate,
  renderGreenwaveTemplateDraft,
  resolveGreenwaveDefaults,
  resolveGreenwaveUnresolvedTemplates,
} from '../greenwaveDefaults'
import { reviewKey } from '../reviewKey'
import type { AnalysisResult, Capabilities, FailureAnalysis, JobMetadata, ReviewState } from '@/types'

function makeFailure(testName: string): FailureAnalysis {
  return {
    id: `f-${testName}`,
    test_name: testName,
    error: 'boom',
    analysis: {
      classification: 'PRODUCT BUG',
      pattern: 'p',
      affected_tests: [testName],
      details: 'd',
      artifacts_evidence: '',
    },
    error_signature: `sig-${testName}`,
  }
}

function makeResult(overrides: Partial<AnalysisResult> = {}): AnalysisResult {
  return {
    job_id: 'job-123',
    job_name: 'cnv-e2e-tier2',
    build_number: 42,
    jenkins_url: null,
    status: 'completed',
    summary: '',
    ai_provider: 'claude',
    ai_model: 'sonnet',
    failures: [makeFailure('test_alpha'), makeFailure('test_beta')],
    child_job_analyses: [],
    ...overrides,
  }
}

function makeCapabilities(overrides: Partial<Capabilities> = {}): Capabilities {
  return {
    github_issues_enabled: false,
    jira_issues_enabled: false,
    issue_attachments: {} as Capabilities['issue_attachments'],
    ...overrides,
  }
}

describe('renderGreenwaveTemplate', () => {
  it('substitutes trimmed values for known variables', () => {
    expect(
      renderGreenwaveTemplate('{team}.{tier}.{job_name}-{build_number} ({version})', {
        job_name: '  e2e  ',
        build_number: ' 99 ',
        team: ' cnv ',
        tier: ' tier-2 ',
        version: ' 4.18 ',
      }),
    ).toBe('cnv.tier-2.e2e-99 (4.18)')
  })

  it('fails closed (returns empty string) when any lowercase placeholder is missing from vars or blank', () => {
    expect(
      renderGreenwaveTemplate('{job_name}-{build_number}', {
        job_name: 'e2e',
        build_number: '   ',
      }),
    ).toBe('')
    expect(renderGreenwaveTemplate('rhel-{version}', { job_name: 'e2e' })).toBe('')
    expect(renderGreenwaveTemplate('{job_name}-{release}', { job_name: 'e2e' })).toBe('')
    expect(renderGreenwaveTemplate('{job_name}-{constructor}', { job_name: 'e2e' })).toBe('')
  })

  it('substitutes arbitrary lowercase alphanumeric tag placeholders like {tag}, {release}, {v2_tag}', () => {
    expect(
      renderGreenwaveTemplate('hco-bundle-registry-container-{tag}', {
        tag: ' v4.23.0.rhel9-146 ',
      }),
    ).toBe('hco-bundle-registry-container-v4.23.0.rhel9-146')
    expect(
      renderGreenwaveTemplate('cnv-{release}-{v2_tag}', {
        release: '4.23',
        v2_tag: 'rc1',
      }),
    ).toBe('cnv-4.23-rc1')
  })

  it('leaves non-placeholder braces like uppercase {OTHER} literal', () => {
    expect(
      renderGreenwaveTemplate('{job_name}-{OTHER}', { job_name: 'e2e' }),
    ).toBe('e2e-{OTHER}')
  })

  it('returns empty string for empty or undefined templates and preserves static strings', () => {
    expect(renderGreenwaveTemplate(undefined, {})).toBe('')
    expect(renderGreenwaveTemplate('   ', {})).toBe('')
    expect(renderGreenwaveTemplate('  static-product-1.0  ', {})).toBe('static-product-1.0')
  })
})

describe('findUnresolvedTemplatePlaceholders', () => {
  it('returns deduplicated missing or blank placeholders in order of appearance', () => {
    expect(
      findUnresolvedTemplatePlaceholders('{team}.{tier}.{job_name}-{team}-{release}', {
        job_name: 'e2e',
        tier: '   ',
      }),
    ).toEqual(['team', 'tier', 'release'])
  })

  it('returns empty array when template is empty, static, or all placeholders resolve', () => {
    expect(findUnresolvedTemplatePlaceholders(undefined, {})).toEqual([])
    expect(findUnresolvedTemplatePlaceholders(null, {})).toEqual([])
    expect(findUnresolvedTemplatePlaceholders('   ', {})).toEqual([])
    expect(findUnresolvedTemplatePlaceholders('static-value-{OTHER}', {})).toEqual([])
    expect(
      findUnresolvedTemplatePlaceholders('foo-v{ver}-{tag}', { ver: '4.19', tag: 'v4.19.0' }),
    ).toEqual([])
  })

  it('ignores prototype property names like constructor and treats them as missing', () => {
    expect(findUnresolvedTemplatePlaceholders('{job_name}-{constructor}', { job_name: 'e2e' })).toEqual([
      'constructor',
    ])
  })
})

describe('findLiteralPlaceholders', () => {
  it('returns deduplicated placeholder names in order of appearance, including uppercase tokens like {TAG} and {VER}', () => {
    expect(findLiteralPlaceholders('hco-bundle-registry-container-{tag}')).toEqual(['tag'])
    expect(findLiteralPlaceholders('hco-bundle-registry-container-{TAG}-{VER}-{TAG}')).toEqual([
      'TAG',
      'VER',
    ])
    expect(findLiteralPlaceholders('{team}.{tier}.{team}-{v2_tag}-{OTHER}')).toEqual([
      'team',
      'tier',
      'v2_tag',
      'OTHER',
    ])
  })

  it('returns empty array for null, undefined, blank, or static values', () => {
    expect(findLiteralPlaceholders(undefined)).toEqual([])
    expect(findLiteralPlaceholders(null)).toEqual([])
    expect(findLiteralPlaceholders('   ')).toEqual([])
    expect(findLiteralPlaceholders('hco-bundle-registry-container-v4.19.48.rhel9-3')).toEqual([])
  })
})

describe('renderGreenwaveTemplateDraft', () => {
  it('substitutes resolved placeholders while keeping unresolved placeholders verbatim', () => {
    expect(
      renderGreenwaveTemplateDraft('hco-bundle-registry-container-{tag}', {}),
    ).toBe('hco-bundle-registry-container-{tag}')
    expect(
      renderGreenwaveTemplateDraft('{team}-{tag}', { team: ' net ' }),
    ).toBe('net-{tag}')
    expect(
      renderGreenwaveTemplateDraft('{team}.{tier}.{job_name}', {
        job_name: 'cnv-e2e-tier2',
        tier: '   ',
      }),
    ).toBe('{team}.{tier}.cnv-e2e-tier2')
    expect(
      renderGreenwaveTemplateDraft('{job_name}-{constructor}', { job_name: 'e2e' }),
    ).toBe('e2e-{constructor}')
  })

  it('returns empty string for null, undefined, or blank templates', () => {
    expect(renderGreenwaveTemplateDraft(undefined, {})).toBe('')
    expect(renderGreenwaveTemplateDraft(null, {})).toBe('')
    expect(renderGreenwaveTemplateDraft('   ', {})).toBe('')
  })
})

describe('placeholdersNeedBuildTag', () => {
  it('returns false for metadata-only or uppercase placeholders and true for lowercase build-tag placeholders including ver', () => {
    expect(placeholdersNeedBuildTag(['job_name', 'build_number', 'team', 'tier', 'version'])).toBe(false)
    expect(placeholdersNeedBuildTag(['ver'])).toBe(true)
    expect(placeholdersNeedBuildTag(['tag'])).toBe(true)
    expect(placeholdersNeedBuildTag(['TAG'])).toBe(false)
    expect(placeholdersNeedBuildTag(['buildTag'])).toBe(false)
    expect(placeholdersNeedBuildTag(['team', 'ver'])).toBe(true)
    expect(placeholdersNeedBuildTag([])).toBe(false)
  })
})

describe('resolveGreenwaveDefaults', () => {
  it('returns empty strings when called with no context', () => {
    expect(resolveGreenwaveDefaults({})).toEqual({
      subjectIdentifier: '',
      testcase: '',
      productVersion: '',
      waiverComment: '',
    })
  })

  it('applies server templates over fallbacks when all placeholders resolve', () => {
    const metadata: JobMetadata = {
      job_name: 'cnv-e2e-tier2',
      team: 'cnv-qe',
      tier: 'tier-2',
      version: '4.18',
      labels: [],
    }
    const capabilities = makeCapabilities({
      public_base_url: 'https://rootcoz.example.com',
      greenwave_defaults: {
        subject_identifier: 'hco-{version}-{build_number}',
        testcase: '{team}.{tier}.{job_name}',
        product_version: 'ocp-{version}',
        waiver_comment: 'Waived {job_name} #{build_number} for {team}',
      },
    })

    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
        capabilities,
      }),
    ).toEqual({
      subjectIdentifier: 'hco-4.18-42',
      testcase: 'cnv-qe.tier-2.cnv-e2e-tier2',
      productVersion: 'ocp-4.18',
      waiverComment: 'Waived cnv-e2e-tier2 #42 for cnv-qe',
    })
  })

  it('fails closed to empty string when configured templates have unresolved placeholders, and uses generic fallbacks only when templates are unset or blank', () => {
    const metadata: JobMetadata = {
      job_name: 'cnv-e2e-tier2',
      team: null,
      tier: null,
      version: '4.18',
      labels: [],
    }
    const configuredCaps = makeCapabilities({
      public_base_url: 'https://rootcoz.example.com///',
      greenwave_defaults: {
        subject_identifier: '{team}-{build_number}',
        testcase: '{tier}.{job_name}',
        product_version: '{team}-{version}',
        waiver_comment: '{team} waiver',
      },
    })

    // Explicitly configured templates fail closed ('') — never falling back to job_name-build_number, job_name, metadata.version, or tag
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
        greenwaveTagVars: { tag: 'v4.23.0.rhel9-146' },
        capabilities: configuredCaps,
      }),
    ).toEqual({
      subjectIdentifier: '',
      testcase: '',
      productVersion: '',
      waiverComment: '',
    })

    // Explicitly configured CNV tag/release templates fail closed when tag/release are absent (even with metadata.version set)
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata: { ...metadata, version: '4.23' },
        greenwaveTagVars: null,
        capabilities: makeCapabilities({
          greenwave_defaults: {
            subject_identifier: 'hco-bundle-registry-container-{tag}',
            testcase: 'cnv-qe.{tier}.{job_name}',
            product_version: 'cnv-{release}',
            waiver_comment: '',
          },
        }),
      }),
    ).toEqual({
      subjectIdentifier: '',
      testcase: '',
      productVersion: '',
      waiverComment: '',
    })

    // Omitted greenwave_defaults uses generic fallbacks with empty waiverComment
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
      }),
    ).toEqual({
      subjectIdentifier: 'cnv-e2e-tier2-42',
      testcase: 'cnv-e2e-tier2',
      productVersion: '4.18',
      waiverComment: '',
    })

    // Blank/whitespace templates also use generic fallbacks
    const blankCaps = makeCapabilities({
      greenwave_defaults: {
        subject_identifier: '   ',
        testcase: '',
        product_version: '  ',
        waiver_comment: '',
      },
    })
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
        capabilities: blankCaps,
      }),
    ).toEqual({
      subjectIdentifier: 'cnv-e2e-tier2-42',
      testcase: 'cnv-e2e-tier2',
      productVersion: '4.18',
      waiverComment: '',
    })

    // Invisible/ANSI-only templates are treated as unset and fall back to generic fallbacks,
    // while sanitized non-empty templates with unresolved placeholders still fail closed
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
        capabilities: makeCapabilities({
          greenwave_defaults: {
            subject_identifier: '\x1b[31m\x1b[0m\u200b',
            testcase: '\u202e\x07',
            product_version: '\x1b[32m{team}-{version}\x1b[0m',
            waiver_comment: '',
          },
        }),
      }),
    ).toEqual({
      subjectIdentifier: 'cnv-e2e-tier2-42',
      testcase: 'cnv-e2e-tier2',
      productVersion: '',
      waiverComment: '',
    })

    // Matched greenwaveTagVars.tag takes priority over ${job_name}-${build_number} when subject template is unset/blank
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
        greenwaveTagVars: { tag: ' v4.23.0.rhel9-146 ' },
        capabilities: blankCaps,
      }),
    ).toEqual({
      subjectIdentifier: 'v4.23.0.rhel9-146',
      testcase: 'cnv-e2e-tier2',
      productVersion: '4.18',
      waiverComment: '',
    })

    // Whitespace-only tag falls through to ${job_name}-${build_number} when subject template is unset
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
        greenwaveTagVars: { tag: '   ' },
      }).subjectIdentifier,
    ).toBe('cnv-e2e-tier2-42')
  })

  it('substitutes greenwaveTagVars (CNV bundle tag & release) and lets built-in keys take precedence', () => {
    const capabilities = makeCapabilities({
      greenwave_defaults: {
        subject_identifier: 'hco-bundle-registry-container-{tag}',
        testcase: 'cnv-qe.product-build.{tier}.{job_name}',
        product_version: 'cnv-{release}',
        waiver_comment: 'Waived {job_name} #{build_number} ({tag})',
      },
    })
    const metadata: JobMetadata = {
      job_name: 'cnv-e2e-tier2',
      team: 'cnv-qe',
      tier: 'tier-2',
      version: '4.23',
      labels: [],
    }

    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
        greenwaveTagVars: {
          tag: 'v4.23.0.rhel9-146',
          release: '4.23',
          // Built-in keys must override any conflicting tag var
          job_name: 'spoofed-job',
          tier: 'spoofed-tier',
        },
        capabilities,
      }),
    ).toEqual({
      subjectIdentifier: 'hco-bundle-registry-container-v4.23.0.rhel9-146',
      testcase: 'cnv-qe.product-build.tier-2.cnv-e2e-tier2',
      productVersion: 'cnv-4.23',
      waiverComment: 'Waived cnv-e2e-tier2 #42 (v4.23.0.rhel9-146)',
    })

    // Missing {release} in configured cnv-{release} fails closed to '' (never falls back to metadata.version='4.23')
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
        greenwaveTagVars: { tag: 'v4.23.0.rhel9-146' },
        capabilities,
      }).productVersion,
    ).toBe('')

    // Missing {tag} in configured hco-bundle-registry-container-{tag} fails closed to '' (never falls back to job_name-build_number)
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
        greenwaveTagVars: { release: '4.23' },
        capabilities,
      }).subjectIdentifier,
    ).toBe('')

    // Without metadata.version, unresolved {release} also stays ''
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata: null,
        greenwaveTagVars: { tag: 'v4.23.0.rhel9-146' },
        capabilities,
      }).productVersion,
    ).toBe('')
  })

  it('prefers Prow build_id over build_number: 0 and falls back to job_name without build number for file/raw jobs', () => {
    const prowSnowflake = resolveGreenwaveDefaults({
      result: makeResult({ build_number: 0, build_id: '2072664659076321280' }),
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'pkg-{job_name}-{build_number}',
          testcase: 'ci.{job_name}',
          product_version: 'rhel-9',
          waiver_comment: '',
        },
      }),
    })
    expect(prowSnowflake).toEqual({
      subjectIdentifier: 'pkg-cnv-e2e-tier2-2072664659076321280',
      testcase: 'ci.cnv-e2e-tier2',
      productVersion: 'rhel-9',
      waiverComment: '',
    })

    // Without templates, Prow build_id is used in the ${job_name}-${build_number} fallback
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ build_number: 0, build_id: '2072664659076321280' }),
      }),
    ).toEqual({
      subjectIdentifier: 'cnv-e2e-tier2-2072664659076321280',
      testcase: 'cnv-e2e-tier2',
      productVersion: '',
      waiverComment: '',
    })

    // File/raw job (build_number: 0, no build_id): configured {build_number} template fails closed to ''
    const fileOrRawConfigured = resolveGreenwaveDefaults({
      result: makeResult({ build_number: 0, build_id: undefined }),
      capabilities: makeCapabilities({
        greenwave_defaults: {
          subject_identifier: 'pkg-{job_name}-{build_number}',
          testcase: '',
          product_version: '',
          waiver_comment: 'Waived #{build_number}',
        },
      }),
    })
    expect(fileOrRawConfigured).toEqual({
      subjectIdentifier: '',
      testcase: 'cnv-e2e-tier2',
      productVersion: '',
      waiverComment: '',
    })

    // File/raw job with unset subject template falls back to job_name without '-0'
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ build_number: 0, build_id: undefined }),
      }),
    ).toEqual({
      subjectIdentifier: 'cnv-e2e-tier2',
      testcase: 'cnv-e2e-tier2',
      productVersion: '',
      waiverComment: '',
    })
  })

  it('falls back productVersion to version (child-first, then parent) and returns empty when unset', () => {
    const incompleteTemplateCaps = makeCapabilities({
      greenwave_defaults: {
        subject_identifier: '',
        testcase: '',
        product_version: 'ocp-{version}',
        waiver_comment: '',
      },
    })

    // Root scope: no metadata row and incomplete {version} template -> ''
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ job_name: 'prow-cnv-e2e' }),
        metadata: null,
        capabilities: incompleteTemplateCaps,
      }).productVersion,
    ).toBe('')

    // Child scope: no metadata version and incomplete {version} template -> ''
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ job_name: 'parent-pipeline' }),
        metadata: { job_name: 'parent-pipeline', team: 'core', tier: 'tier-1', version: null, labels: [] },
        childJobName: 'child-storage-e2e',
        childBuildNumber: 9,
        capabilities: incompleteTemplateCaps,
      }).productVersion,
    ).toBe('')

    // Child scope with child version and unset template -> child version wins over parent version
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ job_name: 'parent-pipeline' }),
        metadata: { job_name: 'parent-pipeline', team: 'core', tier: 'tier-1', version: '4.20', labels: [] },
        childMetadata: {
          'child-storage-e2e': {
            job_name: 'child-storage-e2e',
            team: null,
            tier: null,
            version: '4.21',
            labels: [],
          },
        },
        childJobName: 'child-storage-e2e',
        childBuildNumber: 9,
      }).productVersion,
    ).toBe('4.21')

    // Child scope without child metadata -> falls back to parent metadata.version
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ job_name: 'parent-pipeline' }),
        metadata: { job_name: 'parent-pipeline', team: 'core', tier: 'tier-1', version: '4.20', labels: [] },
        childJobName: 'child-storage-e2e',
        childBuildNumber: 9,
      }).productVersion,
    ).toBe('4.20')
  })

  it('never inherits parent build_number when childJobName is set and childBuildNumber is omitted or 0', () => {
    const result = makeResult({ build_number: 42, build_id: '99999' })

    for (const childBuildNumber of [undefined, 0]) {
      // Configured template referencing {build_number} fails closed to '' (never inherits parent 42 / 99999)
      expect(
        resolveGreenwaveDefaults({
          result,
          childJobName: 'child-storage',
          childBuildNumber,
          capabilities: makeCapabilities({
            greenwave_defaults: {
              subject_identifier: '{job_name}-{build_number}',
              testcase: '',
              product_version: '',
              waiver_comment: '',
            },
          }),
        }),
      ).toEqual({
        subjectIdentifier: '',
        testcase: 'child-storage',
        productVersion: '',
        waiverComment: '',
      })

      // Unset template falls back to bare child job_name (never appends parent build_number)
      expect(
        resolveGreenwaveDefaults({
          result,
          childJobName: 'child-storage',
          childBuildNumber,
        }),
      ).toEqual({
        subjectIdentifier: 'child-storage',
        testcase: 'child-storage',
        productVersion: '',
        waiverComment: '',
      })
    }
  })

  it('prefers child metadata dimensions over parent metadata on child scope', () => {
    const parentMetadata: JobMetadata = {
      job_name: 'parent-pipeline',
      version: '4.20',
      team: 'core',
      tier: 'tier-1',
      labels: [],
    }
    const childMetadata: Record<string, JobMetadata> = {
      'child-storage': {
        job_name: 'child-storage',
        version: '4.21',
        team: 'storage',
        tier: 'tier-2',
        labels: [],
      },
    }
    const capabilities = makeCapabilities({
      greenwave_defaults: {
        subject_identifier: '{team}-{version}-{build_number}',
        testcase: '{team}.{tier}.{job_name}',
        product_version: 'ocp-{version}',
        waiver_comment: 'Waived {team} {tier} {version}',
      },
    })

    // Child scope uses child metadata
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ job_name: 'parent-pipeline', build_number: 10 }),
        metadata: parentMetadata,
        childMetadata,
        capabilities,
        childJobName: 'child-storage',
        childBuildNumber: 7,
      }),
    ).toEqual({
      subjectIdentifier: 'storage-4.21-7',
      testcase: 'storage.tier-2.child-storage',
      productVersion: 'ocp-4.21',
      waiverComment: 'Waived storage tier-2 4.21',
    })

    // Root scope still uses parent metadata
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ job_name: 'parent-pipeline', build_number: 10 }),
        metadata: parentMetadata,
        childMetadata,
        capabilities,
      }),
    ).toEqual({
      subjectIdentifier: 'core-4.20-10',
      testcase: 'core.tier-1.parent-pipeline',
      productVersion: 'ocp-4.20',
      waiverComment: 'Waived core tier-1 4.20',
    })
  })

  it('falls back to parent metadata when childMetadata row is absent or has only labels', () => {
    const parentMetadata: JobMetadata = {
      job_name: 'parent-pipeline',
      version: '4.20',
      team: 'core',
      tier: 'tier-1',
      labels: [],
    }
    const childMetadata: Record<string, JobMetadata> = {
      'child-labels-only': {
        job_name: 'child-labels-only',
        version: null,
        team: null,
        tier: null,
        labels: ['smoke', 'nightly'],
      },
    }
    const capabilities = makeCapabilities({
      greenwave_defaults: {
        subject_identifier: '{team}-{version}-{build_number}',
        testcase: '{team}.{tier}.{job_name}',
        product_version: 'ocp-{version}',
        waiver_comment: '',
      },
    })

    for (const childJobName of ['child-labels-only', 'child-absent']) {
      expect(
        resolveGreenwaveDefaults({
          result: makeResult({ job_name: 'parent-pipeline' }),
          metadata: parentMetadata,
          childMetadata,
          capabilities,
          childJobName,
          childBuildNumber: 3,
        }),
      ).toEqual({
        subjectIdentifier: 'core-4.20-3',
        testcase: 'core.tier-1.' + childJobName,
        productVersion: 'ocp-4.20',
        waiverComment: '',
      })
    }
  })

  it('replaces parent metadata wholesale when child declares even one dimension (no half-and-half merge)', () => {
    const parentMetadata: JobMetadata = {
      job_name: 'parent-pipeline',
      version: '4.20',
      team: 'core',
      tier: 'tier-1',
      labels: [],
    }
    const childMetadata: Record<string, JobMetadata> = {
      'child-version-only': {
        job_name: 'child-version-only',
        version: '4.21',
        team: null,
        tier: null,
        labels: [],
      },
      'child-team-only': {
        job_name: 'child-team-only',
        version: null,
        team: 'storage',
        tier: null,
        labels: [],
      },
    }
    const capabilities = makeCapabilities({
      greenwave_defaults: {
        subject_identifier: '{team}-{version}-{build_number}',
        testcase: '{team}.{job_name}',
        product_version: 'ocp-{version}',
        waiver_comment: '',
      },
    })

    // Child declares version=4.21 (team=null) -> child row wins, so {team} is empty
    // (does NOT inherit parent team='core'), causing {team}-dependent templates to fail closed ('').
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ job_name: 'parent-pipeline' }),
        metadata: parentMetadata,
        childMetadata,
        capabilities,
        childJobName: 'child-version-only',
        childBuildNumber: 8,
      }),
    ).toEqual({
      subjectIdentifier: '',
      testcase: '',
      productVersion: 'ocp-4.21',
      waiverComment: '',
    })

    // Child declares team='storage' (version=null) -> does NOT inherit parent version='4.20'
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ job_name: 'parent-pipeline' }),
        metadata: parentMetadata,
        childMetadata,
        capabilities,
        childJobName: 'child-team-only',
        childBuildNumber: 8,
      }),
    ).toEqual({
      subjectIdentifier: '',
      testcase: 'storage.child-team-only',
      productVersion: '',
      waiverComment: '',
    })
  })

  it('ignores prototype property names like constructor when looking up childMetadata', () => {
    const parentMetadata: JobMetadata = {
      job_name: 'parent-pipeline',
      version: '4.20',
      team: 'core',
      tier: 'tier-1',
      labels: [],
    }
    const capabilities = makeCapabilities({
      greenwave_defaults: {
        subject_identifier: '{team}-{version}-{build_number}',
        testcase: '{team}.{tier}.{job_name}',
        product_version: 'ocp-{version}',
        waiver_comment: '',
      },
    })

    // With parent metadata present, falls back cleanly to parent metadata
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ job_name: 'parent-pipeline' }),
        metadata: parentMetadata,
        childMetadata: {},
        capabilities,
        childJobName: 'constructor',
        childBuildNumber: 4,
      }),
    ).toEqual({
      subjectIdentifier: 'core-4.20-4',
      testcase: 'core.tier-1.constructor',
      productVersion: 'ocp-4.20',
      waiverComment: '',
    })

    // With empty parent metadata, configured templates requiring team/tier/version fail closed to ''
    expect(
      resolveGreenwaveDefaults({
        result: makeResult({ job_name: 'parent-pipeline' }),
        metadata: null,
        childMetadata: {},
        capabilities,
        childJobName: 'constructor',
        childBuildNumber: 4,
      }),
    ).toEqual({
      subjectIdentifier: '',
      testcase: '',
      productVersion: '',
      waiverComment: '',
    })
  })

  it('sanitizes ANSI CSI/OSC sequences, newlines, control/bidi chars, and URL userinfo in defaults while preserving prose emails', () => {
    const result = makeResult({
      job_name: '\x1b[31mcnv-e2e\x1b[0m\n\x00\u202e-tier2\x1b]0;title\x07',
      build_number: 42,
    })
    const metadata: JobMetadata = {
      job_name: 'cnv-e2e-tier2',
      team: 'cnv\x1b[32m-qe\x1b[0m\u202e',
      tier: 'tier\x07-2\r\n',
      version: '4.23\x1b]0;ver\x1b\\\x7f',
      labels: [],
    }
    const capabilities = makeCapabilities({
      greenwave_defaults: {
        subject_identifier: 'https://user:secret@registry.example.com/{tag}', // pragma: allowlist secret
        testcase: '{team}.{tier}.{job_name}',
        product_version: 'cnv-{version}',
        waiver_comment:
          'See \x1b[31mhttps://user:secret@host/path\x1b[0m and git://u:p@host/repo or email me@example.com\n\x00\u202e\x1b]0;title\x07', // pragma: allowlist secret
      },
    })

    const defaults = resolveGreenwaveDefaults({
      result,
      metadata,
      greenwaveTagVars: {
        tag: '\x1b[33mv4.23.0\x1b[0m\r\n\u202e-146',
      },
      capabilities,
    })

    expect(defaults).toEqual({
      subjectIdentifier: 'https://registry.example.com/v4.23.0-146',
      testcase: 'cnv-qe.tier-2.cnv-e2e-tier2',
      productVersion: 'cnv-4.23',
      waiverComment: 'See https://host/path and git://host/repo or email me@example.com',
    })

    for (const val of Object.values(defaults)) {
      for (const forbidden of ['[31m', ']0;title', 'secret', '\u202e', '\r', '\n', '\x00', '\x07', '\x1b', '\x7f']) {
        expect(val).not.toContain(forbidden)
      }
    }
  })

  it('pre-sanitizes waiver_comment template before rendering placeholders', () => {
    const result = makeResult({ job_name: 'cnv-e2e-tier2' })

    expect(
      resolveGreenwaveDefaults({
        result,
        capabilities: makeCapabilities({
          greenwave_defaults: {
            subject_identifier: '',
            testcase: '',
            product_version: '',
            waiver_comment: 'Waived {job_\u200bname}',
          },
        }),
      }).waiverComment,
    ).toBe('Waived cnv-e2e-tier2')

    expect(
      resolveGreenwaveDefaults({
        result,
        capabilities: makeCapabilities({
          greenwave_defaults: {
            subject_identifier: '',
            testcase: '',
            product_version: '',
            waiver_comment: 'See https://{user}:pass@host/{job_name}', // pragma: allowlist secret
          },
        }),
      }).waiverComment,
    ).toBe('See https://host/cnv-e2e-tier2')
  })

  it('populates {ver} from metadata.version (stripping leading v/V) when greenwaveTagVars has no ver, while tag ver wins when present', () => {
    const capabilities = makeCapabilities({
      greenwave_defaults: {
        subject_identifier: 'hco-bundle-registry-container-{tag}',
        testcase: 'cnv-qe.test',
        product_version: 'foo-v{ver}',
        waiver_comment: '',
      },
    })

    // No build tag: metadata.version populates {ver}
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata: { job_name: 'cnv-e2e-tier2', team: null, tier: null, version: '4.19', labels: [] },
        greenwaveTagVars: null,
        capabilities,
      }),
    ).toEqual({
      subjectIdentifier: '',
      testcase: 'cnv-qe.test',
      productVersion: 'foo-v4.19',
      waiverComment: '',
    })

    // Leading v/V stripped from metadata.version so foo-v{ver} never doubles the v
    for (const rawVersion of ['v4.19', 'V4.19', 'vv4.19']) {
      expect(
        resolveGreenwaveDefaults({
          result: makeResult(),
          metadata: {
            job_name: 'cnv-e2e-tier2',
            team: null,
            tier: null,
            version: rawVersion,
            labels: [],
          },
          greenwaveTagVars: { tag: 'v4.19.0.rhel9-12' },
          capabilities,
        }).productVersion,
      ).toBe('foo-v4.19')
    }

    // Version consisting solely of leading v/V fails closed
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata: { job_name: 'cnv-e2e-tier2', team: null, tier: null, version: 'v', labels: [] },
        greenwaveTagVars: null,
        capabilities,
      }).productVersion,
    ).toBe('')

    // Tag-captured ver takes precedence over metadata.version
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata: { job_name: 'cnv-e2e-tier2', team: null, tier: null, version: '4.19', labels: [] },
        greenwaveTagVars: { tag: 'v4.23.0.rhel9-146', ver: '4.23' },
        capabilities,
      }),
    ).toEqual({
      subjectIdentifier: 'hco-bundle-registry-container-v4.23.0.rhel9-146',
      testcase: 'cnv-qe.test',
      productVersion: 'foo-v4.23',
      waiverComment: '',
    })
  })
})

describe('resolveGreenwaveUnresolvedTemplates', () => {
  it('returns editable draft strings for configured templates with missing placeholders and null when resolved or unset', () => {
    const capabilities = makeCapabilities({
      greenwave_defaults: {
        subject_identifier: 'hco-bundle-registry-container-{tag}',
        testcase: '{team}.{tier}.{job_name}',
        product_version: 'foo-v{ver}',
        waiver_comment: '',
      },
    })

    // metadata.version resolves {ver}, while {tag}, {team}, {tier} remain missing
    expect(
      resolveGreenwaveUnresolvedTemplates({
        result: makeResult(),
        metadata: { job_name: 'cnv-e2e-tier2', team: null, tier: null, version: '4.19', labels: [] },
        greenwaveTagVars: null,
        capabilities,
      }),
    ).toEqual({
      subjectIdentifier: 'hco-bundle-registry-container-{tag}',
      testcase: '{team}.{tier}.cnv-e2e-tier2',
      productVersion: null,
    })

    // When metadata.version and tag ver are both absent, {ver} returns the unresolved draft
    expect(
      resolveGreenwaveUnresolvedTemplates({
        result: makeResult(),
        metadata: null,
        greenwaveTagVars: null,
        capabilities,
      }).productVersion,
    ).toBe('foo-v{ver}')

    // Blank / unset / invisible-only templates report null
    expect(
      resolveGreenwaveUnresolvedTemplates({
        result: makeResult(),
        capabilities: makeCapabilities({
          greenwave_defaults: {
            subject_identifier: '   ',
            testcase: '',
            product_version: '\x1b[31m\x1b[0m',
            waiver_comment: '',
          },
        }),
      }),
    ).toEqual({
      subjectIdentifier: null,
      testcase: null,
      productVersion: null,
    })
  })
})

describe('composeGreenwaveCommentPreview', () => {
  const mkReview = (username: string, reviewed = true): ReviewState => ({
    reviewed,
    username,
    updated_at: '2025-01-01T00:00:00Z',
  })

  it('composes base attribution with public_base_url, actor, deduplicated human reviewers, and uppercase classifications', () => {
    const result = makeResult({
      failures: [
        makeFailure('test_alpha'),
        makeFailure('test_beta'),
        {
          ...makeFailure('test_gamma'),
          analysis: { ...makeFailure('test_gamma').analysis, classification: 'code issue' },
        },
      ],
    })
    const reviews: Record<string, ReviewState> = {
      test_alpha: mkReview('alice'),
      test_beta: mkReview('bob'),
      test_gamma: mkReview('alice'), // duplicate reviewer
    }
    const capabilities = makeCapabilities({
      public_base_url: 'https://rootcoz.example.com///',
    })

    // Base 3-line attribution without extra comment (no Tracked-in clause, no <comment> placeholder)
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        result,
        capabilities,
        reviews,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: alice, bob.',
        'Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.',
        'Classification: PRODUCT BUG, CODE ISSUE.',
      ].join('\n'),
    )

    // Optional extra comment appended on a new line, preserving intentional line breaks while trimming per line
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        comment: '  Known flake\n\ttracked in CNV-42  ',
        result,
        capabilities,
        reviews,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: alice, bob.',
        'Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.',
        'Classification: PRODUCT BUG, CODE ISSUE.',
        'Known flake',
        'tracked in CNV-42',
      ].join('\n'),
    )
  })

  it('normalizes multi-line user comments while preserving intentional line and paragraph breaks', () => {
    const result = makeResult({ failures: [makeFailure('test_alpha')] })
    const capabilities = makeCapabilities({ public_base_url: 'https://rootcoz.example.com' })
    const reviews = { test_alpha: mkReview('alice') }
    const base = [
      'Pushed by: rnetser. Reviewed by: alice.',
      'Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.',
      'Classification: PRODUCT BUG.',
    ].join('\n')

    // Preserves single \n and \n\n paragraph breaks, normalizes \r\n and \r, trims leading/trailing blank lines,
    // collapses 3+ newlines (including whitespace-only lines) to 2, and collapses horizontal whitespace per line.
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        comment:
          '\r\n  \n  Line   one\twith\u00a0spaces\r\nLine two\r\r\r   \n\n\nParagraph   two\n\n  \r\n',
        result,
        capabilities,
        reviews,
      }),
    ).toBe(`${base}\nLine one with spaces\nLine two\n\nParagraph two`)

    // Strips ANSI CSI/OSC sequences, bidi/control chars, and URL userinfo per line while keeping paragraph breaks
    const sanitized = composeGreenwaveCommentPreview({
      username: 'rnetser',
      comment:
        '\x1b[31mSee https://user:secret@host/a\x1b[0m\u202e\r\n\x00\x07\n\x1b]0;title\x07git://u:p@host/repo\x7f\ncontact me@example.com', // pragma: allowlist secret
      result,
      capabilities,
      reviews,
    })
    expect(sanitized).toBe(
      `${base}\nSee https://host/a\n\ngit://host/repo\ncontact me@example.com`,
    )
    for (const forbidden of ['[31m', ']0;title', 'user:secret', 'u:p@', '\u202e', '\r', '\x00', '\x07', '\x1b', '\x7f']) {
      expect(sanitized).not.toContain(forbidden)
    }
  })

  it('omits trailing note cleanly when comment is blank, whitespace-only, control-only, or undefined', () => {
    const result = makeResult({ failures: [makeFailure('test_alpha')] })
    const capabilities = makeCapabilities({ public_base_url: 'https://rootcoz.example.com' })
    const reviews = { test_alpha: mkReview('alice') }
    const expected = [
      'Pushed by: rnetser. Reviewed by: alice.',
      'Reviewed in RootCoz: https://rootcoz.example.com/results/job-123.',
      'Classification: PRODUCT BUG.',
    ].join('\n')

    for (const comment of [undefined, null, '', '   \n\t  ', '\r\n\n   \r\n', '\x1b[31m\x1b[0m\n\u202e']) {
      const preview = composeGreenwaveCommentPreview({
        username: 'rnetser',
        comment,
        result,
        capabilities,
        reviews,
      })
      expect(preview).toBe(expected)
      expect(preview).not.toContain('<comment>')
    }
  })

  it('falls back source reference when public_base_url is absent, invalid, or job_name/build_number are missing', () => {
    const reviews = { test_alpha: mkReview('alice') }

    // Job + build_number without public_base_url
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        result: makeResult({ failures: [makeFailure('test_alpha')] }),
        reviews,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: alice.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
        'Classification: PRODUCT BUG.',
      ].join('\n'),
    )

    // Prow build_id preferred over build_number: 0
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        result: makeResult({
          build_number: 0,
          build_id: '2072664659076321280',
          failures: [makeFailure('test_alpha')],
        }),
        reviews,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: alice.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #2072664659076321280).',
        'Classification: PRODUCT BUG.',
      ].join('\n'),
    )

    // Job without build_number (build_number: 0, no build_id)
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        result: makeResult({
          build_number: 0,
          build_id: undefined,
          failures: [makeFailure('test_alpha')],
        }),
        reviews,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: alice.',
        'Reviewed in RootCoz (cnv-e2e-tier2).',
        'Classification: PRODUCT BUG.',
      ].join('\n'),
    )

    // Non-http(s) public_base_url is rejected and falls back cleanly
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        result: makeResult({ failures: [makeFailure('test_alpha')] }),
        capabilities: makeCapabilities({ public_base_url: 'javascript:alert(1)' }),
        reviews,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: alice.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
        'Classification: PRODUCT BUG.',
      ].join('\n'),
    )

    // No result/job_name -> bare "Reviewed in RootCoz"
    expect(composeGreenwaveCommentPreview({})).toBe(
      [
        'Pushed by: rootcoz. Reviewed by: <reviewer>.',
        'Reviewed in RootCoz.',
        'Classification: UNCLASSIFIED.',
      ].join('\n'),
    )
  })

  it('uses child job name, child build number, and ancestry-qualified anchor hash on child scope', () => {
    const result = makeResult({
      job_id: 'job-123',
      child_job_analyses: [
        {
          id: 'child-1',
          job_name: 'child-parent',
          build_number: 5,
          jenkins_url: null,
          summary: null,
          failures: [makeFailure('test_direct')],
          failed_children: [
            {
              id: 'child-2',
              job_name: 'child/nested job',
              build_number: 11,
              jenkins_url: null,
              summary: null,
              failures: [makeFailure('test_nested')],
              failed_children: [],
              note: null,
            },
          ],
          note: null,
        },
      ],
    })
    const capabilities = makeCapabilities({
      public_base_url: 'https://rootcoz.example.com///',
    })
    const reviews: Record<string, ReviewState> = {
      [reviewKey('test_direct', 'child-parent', 5)]: mkReview('dana'),
      [reviewKey('test_nested', 'child/nested job', 11)]: mkReview('erin'),
    }

    // Direct child with public_base_url -> direct child anchor hash
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        result,
        capabilities,
        reviews,
        childJobName: 'child-parent',
        childBuildNumber: 5,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: dana.',
        'Reviewed in RootCoz: https://rootcoz.example.com/results/job-123#child-child-parent-5.',
        'Classification: PRODUCT BUG.',
      ].join('\n'),
    )

    // Nested child with public_base_url -> ancestry-qualified child anchor hash
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        comment: 'Nested note',
        result,
        capabilities,
        reviews,
        childJobName: 'child/nested job',
        childBuildNumber: 11,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: erin.',
        'Reviewed in RootCoz: https://rootcoz.example.com/results/job-123#child-child-parent-5--child-child%2Fnested%20job-11.',
        'Classification: PRODUCT BUG.',
        'Nested note',
      ].join('\n'),
    )

    // Child without public_base_url uses child job name + child build number
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        result,
        reviews,
        childJobName: 'child-parent',
        childBuildNumber: 5,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: dana.',
        'Reviewed in RootCoz (child-parent #5).',
        'Classification: PRODUCT BUG.',
      ].join('\n'),
    )

    // Child with omitted/0 childBuildNumber never inherits parent build_number
    for (const childBuildNumber of [undefined, 0]) {
      expect(
        composeGreenwaveCommentPreview({
          username: 'rnetser',
          result,
          childJobName: 'child-parent',
          childBuildNumber,
        }),
      ).toBe(
        [
          'Pushed by: rnetser. Reviewed by: <reviewer>.',
          'Reviewed in RootCoz (child-parent).',
          'Classification: UNCLASSIFIED.',
        ].join('\n'),
      )
    }
  })

  it('prefers classification overrides over stored analysis and excludes rootcoz-ai & unreviewed entries', () => {
    const result = makeResult({
      failures: [makeFailure('test_alpha'), makeFailure('test_beta')],
    })

    expect(
      composeGreenwaveCommentPreview({
        username: '  ',
        comment: '   ',
        result,
        classifications: {
          test_alpha: 'infrastructure',
        },
        reviews: {
          test_alpha: mkReview('rootcoz-ai', true),
          test_beta: mkReview('charlie', false),
        },
      }),
    ).toBe(
      [
        'Pushed by: rootcoz. Reviewed by: <reviewer>.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
        'Classification: INFRASTRUCTURE, PRODUCT BUG.',
      ].join('\n'),
    )
  })

  it('falls back to UNCLASSIFIED when failures have no classification or result is absent', () => {
    const unclassifiedFailure: FailureAnalysis = {
      ...makeFailure('test_unclassified'),
      analysis: {
        classification: '',
        pattern: '',
        affected_tests: ['test_unclassified'],
        details: '',
        artifacts_evidence: '',
      },
    }

    expect(
      composeGreenwaveCommentPreview({
        username: 'alice',
        comment: 'Manual override',
        result: makeResult({ failures: [unclassifiedFailure] }),
      }),
    ).toBe(
      [
        'Pushed by: alice. Reviewed by: <reviewer>.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
        'Classification: UNCLASSIFIED.',
        'Manual override',
      ].join('\n'),
    )

    expect(composeGreenwaveCommentPreview({})).toBe(
      [
        'Pushed by: rootcoz. Reviewed by: <reviewer>.',
        'Reviewed in RootCoz.',
        'Classification: UNCLASSIFIED.',
      ].join('\n'),
    )
  })

  it('scopes classifications and reviewers to child failures (including wildcard build 0)', () => {
    const result = makeResult({
      failures: [makeFailure('test_root')],
      child_job_analyses: [
        {
          id: 'child-1',
          job_name: 'child-storage',
          build_number: 7,
          jenkins_url: null,
          summary: null,
          failures: [
            makeFailure('test_child_a'),
            {
              ...makeFailure('test_child_b'),
              analysis: { ...makeFailure('test_child_b').analysis, classification: 'CODE ISSUE' },
            },
          ],
          failed_children: [],
          note: null,
        },
      ],
    })

    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        comment: 'Child flake',
        result,
        classifications: {
          test_root: 'INFRASTRUCTURE',
          [reviewKey('test_child_a', 'child-storage', 7)]: 'CODE ISSUE',
        },
        reviews: {
          test_root: mkReview('root-reviewer'),
          [reviewKey('test_child_a', 'child-storage', 7)]: mkReview('dana'),
          [reviewKey('test_child_b', 'child-storage', 0)]: mkReview('erin'),
        },
        childJobName: 'child-storage',
        childBuildNumber: 7,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: dana, erin.',
        'Reviewed in RootCoz (child-storage #7).',
        'Classification: CODE ISSUE.',
        'Child flake',
      ].join('\n'),
    )
  })

  it('falls through empty or whitespace exact overrides to wildcard override or stored classification', () => {
    const result = makeResult({
      failures: [makeFailure('test_root')],
      child_job_analyses: [
        {
          id: 'child-1',
          job_name: 'child-storage',
          build_number: 7,
          jenkins_url: null,
          summary: null,
          failures: [
            makeFailure('test_child_wildcard'),
            {
              ...makeFailure('test_child_stored'),
              analysis: { ...makeFailure('test_child_stored').analysis, classification: 'CODE ISSUE' },
            },
          ],
          failed_children: [],
          note: null,
        },
      ],
    })

    // Root scope: whitespace-only exact override falls back to stored failure.analysis.classification
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        comment: 'Root flake',
        result,
        classifications: {
          test_root: '   ',
        },
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: <reviewer>.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
        'Classification: PRODUCT BUG.',
        'Root flake',
      ].join('\n'),
    )

    // Child scope: empty exact override falls through to wildcard; whitespace exact + empty wildcard falls through to stored
    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        comment: 'Child flake',
        result,
        classifications: {
          [reviewKey('test_child_wildcard', 'child-storage', 7)]: '',
          [reviewKey('test_child_wildcard', 'child-storage', 0)]: '  infrastructure  ',
          [reviewKey('test_child_stored', 'child-storage', 7)]: '   ',
          [reviewKey('test_child_stored', 'child-storage', 0)]: ' ',
        },
        childJobName: 'child-storage',
        childBuildNumber: 7,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: <reviewer>.',
        'Reviewed in RootCoz (child-storage #7).',
        'Classification: INFRASTRUCTURE, CODE ISSUE.',
        'Child flake',
      ].join('\n'),
    )
  })

  it('falls through exact child review with blank username to wildcard build 0 human review', () => {
    const result = makeResult({
      failures: [],
      child_job_analyses: [
        {
          id: 'child-1',
          job_name: 'child-storage',
          build_number: 7,
          jenkins_url: null,
          summary: null,
          failures: [makeFailure('test_child_a')],
          failed_children: [],
          note: null,
        },
      ],
    })

    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        comment: 'Child flake',
        result,
        reviews: {
          [reviewKey('test_child_a', 'child-storage', 7)]: mkReview('   ', true),
          [reviewKey('test_child_a', 'child-storage', 0)]: mkReview('erin', true),
        },
        childJobName: 'child-storage',
        childBuildNumber: 7,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: erin.',
        'Reviewed in RootCoz (child-storage #7).',
        'Classification: PRODUCT BUG.',
        'Child flake',
      ].join('\n'),
    )
  })

  it('strips ANSI CSI/OSC sequences, control/bidi chars, and URL userinfo across actor, reviewers, job_name, and extraComment while preserving extraComment line breaks and prose emails', () => {
    const result = makeResult({
      job_name: '\x1b[31mcnv-e2e\x1b[0m\n\r\x00\u202e-tier2\x1b]0;title\x07',
      build_number: 42,
      failures: [makeFailure('test_alpha')],
    })
    const reviews: Record<string, ReviewState> = {
      test_alpha: mkReview('\x1b[31mdana\x1b[0m\x1b]0;title\x07\n\u202e'),
    }

    const preview = composeGreenwaveCommentPreview({
      username: '\x1b[31mrnetser\x1b[0m\x1b]0;title\x07\x00\u202e',
      comment:
        'Check \x1b[31mhttps://user:secret@host/path\x1b[0m & git://u:p@host/repo\n\x00\u202e\x1b]0;title\x07 contact me@example.com', // pragma: allowlist secret
      result,
      reviews,
    })

    expect(preview).toBe(
      [
        'Pushed by: rnetser. Reviewed by: dana.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
        'Classification: PRODUCT BUG.',
        'Check https://host/path & git://host/repo',
        'contact me@example.com',
      ].join('\n'),
    )
    for (const forbidden of ['[31m', ']0;title', 'user:secret', 'u:p@', '\u202e', '\r', '\x00', '\x07', '\x1b', '\x7f']) {
      expect(preview).not.toContain(forbidden)
    }
  })

  it('falls back cleanly when public_base_url has control/whitespace/query/fragment/backslash chars or job_id is invalid/path-breaking, and strips userinfo from public_base_url', () => {
    const reviews = { test_alpha: mkReview('alice') }
    const expectedFallback = [
      'Pushed by: rnetser. Reviewed by: alice.',
      'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
      'Classification: PRODUCT BUG.',
    ].join('\n')

    const invalidBaseUrls = [
      'https://example.com\n/evil',
      'https://example.com\t/evil',
      'https://example.com /evil',
      'https://example.com\u202e',
      'https://example.com?q=1',
      'https://example.com#frag',
      'https://example.com\\evil',
    ]
    for (const public_base_url of invalidBaseUrls) {
      expect(
        composeGreenwaveCommentPreview({
          username: 'rnetser',
          result: makeResult({ failures: [makeFailure('test_alpha')] }),
          capabilities: makeCapabilities({ public_base_url }),
          reviews,
        }),
      ).toBe(expectedFallback)
    }

    // Credentials embedded in public_base_url are stripped and never leaked in reportUrl
    const credPreview = composeGreenwaveCommentPreview({
      username: 'rnetser',
      result: makeResult({ failures: [makeFailure('test_alpha')] }),
      capabilities: makeCapabilities({ public_base_url: 'https://user:secret@example.com' }), // pragma: allowlist secret
      reviews,
    })
    expect(credPreview).toBe(
      [
        'Pushed by: rnetser. Reviewed by: alice.',
        'Reviewed in RootCoz: https://example.com/results/job-123.',
        'Classification: PRODUCT BUG.',
      ].join('\n'),
    )
    expect(credPreview).not.toContain('user:secret')

    const invalidJobIds = [
      '../evil',
      '..',
      '.',
      'id\nfoo',
      'id foo',
      'id/evil',
      'id?x=1',
      'id#frag',
      'id\\evil',
      'id@host',
      'id%2Fevil',
      'id\u202efoo',
    ]
    for (const job_id of invalidJobIds) {
      expect(
        composeGreenwaveCommentPreview({
          username: 'rnetser',
          result: makeResult({ job_id, failures: [makeFailure('test_alpha')] }),
          capabilities: makeCapabilities({ public_base_url: 'https://rootcoz.example.com' }),
          reviews,
        }),
      ).toBe(expectedFallback)
    }
  })

  it('strips cross-line ANSI OSC sequences without leaving residue', () => {
    const result = makeResult({ failures: [makeFailure('test_alpha')] })
    const reviews = { test_alpha: mkReview('alice') }

    const preview = composeGreenwaveCommentPreview({
      username: 'rnetser',
      comment: 'before\x1b]0;title\nspanning-line\x07after\nnext',
      result,
      reviews,
    })

    expect(preview).toBe(
      [
        'Pushed by: rnetser. Reviewed by: alice.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
        'Classification: PRODUCT BUG.',
        'beforeafter',
        'next',
      ].join('\n'),
    )
    expect(preview).not.toContain(']0;title')
    expect(preview).not.toContain('spanning-line')
  })

  it('collapses control whitespace (\\x0b, \\x0c, \\u0085) to single spaces without gluing words', () => {
    const result = makeResult({ failures: [makeFailure('test_alpha')] })
    const reviews = { test_alpha: mkReview('alice') }

    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        comment: 'foo\x0bbar\x0cbaz\u0085qux',
        result,
        reviews,
      }),
    ).toBe(
      [
        'Pushed by: rnetser. Reviewed by: alice.',
        'Reviewed in RootCoz (cnv-e2e-tier2 #42).',
        'Classification: PRODUCT BUG.',
        'foo bar baz qux',
      ].join('\n'),
    )
  })

  it('collapses repeated ASCII and Unicode spaces across actor, reviewer, job_name, and classification while preserving 3-line structure', () => {
    const result = makeResult({
      job_name: 'cnv   \u00a0  e2e',
      build_number: 42,
      failures: [
        {
          ...makeFailure('test_alpha'),
          analysis: {
            ...makeFailure('test_alpha').analysis,
            classification: 'product   \u00a0  bug',
          },
        },
      ],
    })
    const reviews = { test_alpha: mkReview('bob  \u00a0\u00a0  jones') }

    const preview = composeGreenwaveCommentPreview({
      username: 'alice   \u00a0  smith',
      result,
      reviews,
    })

    expect(preview.split('\n')).toEqual([
      'Pushed by: alice smith. Reviewed by: bob jones.',
      'Reviewed in RootCoz (cnv e2e #42).',
      'Classification: PRODUCT BUG.',
    ])
  })
})

describe('dedupeStrings', () => {
  it('trims entries, skips blanks, and preserves first-occurrence order', () => {
    expect(dedupeStrings([' tc.a ', '', '   ', 'tc.b', 'tc.a', ' tc.b ', 'tc.c'])).toEqual([
      'tc.a',
      'tc.b',
      'tc.c',
    ])
    expect(dedupeStrings([])).toEqual([])
  })
})
