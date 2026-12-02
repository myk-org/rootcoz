import { describe, it, expect } from 'vitest'
import {
  composeGreenwaveCommentPreview,
  renderGreenwaveTemplate,
  resolveGreenwaveDefaults,
} from '../greenwaveDefaults'
import { reviewKey } from '../reviewKey'
import type { AnalysisResult, Capabilities, FailureAnalysis, JobMetadata, ReviewState, TrackedInEntry } from '@/types'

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

function makeTracked(url: string, id = 1): TrackedInEntry {
  return {
    id,
    tracked_in_url: url,
    tracked_in_type: 'jira',
    tracked_in_by: 'alice',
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
        trackedIn: { test_alpha: [makeTracked('https://issues.redhat.com/browse/CNV-1')] },
        capabilities,
      }),
    ).toEqual({
      subjectIdentifier: 'hco-4.18-42',
      testcase: 'cnv-qe.tier-2.cnv-e2e-tier2',
      productVersion: 'ocp-4.18',
      waiverComment: 'Waived cnv-e2e-tier2 #42 for cnv-qe',
    })
  })

  it('fails closed to empty gating identifiers when templates are unset or incomplete while keeping waiverComment fallback', () => {
    const metadata: JobMetadata = {
      job_name: 'cnv-e2e-tier2',
      team: null,
      tier: null,
      version: '4.18',
      labels: [],
    }
    const capabilities = makeCapabilities({
      public_base_url: 'https://rootcoz.example.com///',
      greenwave_defaults: {
        subject_identifier: '{team}-{build_number}',
        testcase: '{tier}.{job_name}',
        product_version: '{team}-{version}',
        waiver_comment: '{team} waiver',
      },
    })

    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
        capabilities,
      }),
    ).toEqual({
      subjectIdentifier: '',
      testcase: '',
      productVersion: '',
      waiverComment: 'Reviewed in RootCoz: https://rootcoz.example.com/results/job-123',
    })

    // Also fail closed when greenwave_defaults is omitted entirely
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
      }),
    ).toEqual({
      subjectIdentifier: '',
      testcase: '',
      productVersion: '',
      waiverComment: 'Reviewed in RootCoz (cnv-e2e-tier2 #42)',
    })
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

    // Missing tag var fails closed rather than emitting literal {release}
    expect(
      resolveGreenwaveDefaults({
        result: makeResult(),
        metadata,
        greenwaveTagVars: { tag: 'v4.23.0.rhel9-146' },
        capabilities,
      }).productVersion,
    ).toBe('')
  })

  it('prefers Prow build_id over build_number: 0 and omits build number for file/raw jobs (build_number: 0, no build_id)', () => {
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
      waiverComment: 'Reviewed in RootCoz (cnv-e2e-tier2 #2072664659076321280)',
    })

    const fileOrRawJob = resolveGreenwaveDefaults({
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
    expect(fileOrRawJob).toEqual({
      subjectIdentifier: '',
      testcase: '',
      productVersion: '',
      waiverComment: 'Reviewed in RootCoz (cnv-e2e-tier2)',
    })
  })

  it('fails closed on productVersion when template and metadata.version are empty or incomplete', () => {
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
  })

  it('never inherits parent build_number when childJobName is set and childBuildNumber is omitted or 0', () => {
    const result = makeResult({ build_number: 42, build_id: '99999' })

    for (const childBuildNumber of [undefined, 0]) {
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
        testcase: '',
        productVersion: '',
        waiverComment: 'Reviewed in RootCoz (child-storage)',
      })
    }
  })

  it('appends ancestry-qualified child anchor fragment to public_base_url fallback for direct and nested children', () => {
    const result = makeResult({
      job_id: 'job-123',
      child_job_analyses: [
        {
          id: 'child-1',
          job_name: 'child-parent',
          build_number: 5,
          jenkins_url: null,
          summary: null,
          failures: [],
          failed_children: [
            {
              id: 'child-2',
              job_name: 'child/nested job',
              build_number: 11,
              jenkins_url: null,
              summary: null,
              failures: [],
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

    const directChild = resolveGreenwaveDefaults({
      result,
      capabilities,
      childJobName: 'child-parent',
      childBuildNumber: 5,
    })
    expect(directChild.waiverComment).toBe(
      'Reviewed in RootCoz: https://rootcoz.example.com/results/job-123#child-child-parent-5',
    )

    const nestedChild = resolveGreenwaveDefaults({
      result,
      capabilities,
      childJobName: 'child/nested job',
      childBuildNumber: 11,
    })
    expect(nestedChild.waiverComment).toBe(
      'Reviewed in RootCoz: https://rootcoz.example.com/results/job-123#child-child-parent-5--child-child%2Fnested%20job-11',
    )
  })

  it('sanitizes tracked-in URLs by stripping userinfo and rejecting non-http(s) schemes', () => {
    const result = makeResult({ failures: [makeFailure('test_alpha')] })
    const trackedIn: Record<string, TrackedInEntry[]> = {
      [reviewKey('test_alpha')]: [
        makeTracked('https://user:pass@tracker.example/1', 1), // pragma: allowlist secret
        makeTracked('javascript:alert(1)', 2),
        makeTracked('ftp://files.example/2', 3),
        makeTracked('https://tracker.example/1', 4), // duplicate after stripping userinfo
      ],
    }

    const defaults = resolveGreenwaveDefaults({ result, trackedIn })
    expect(defaults.waiverComment).toBe('Tracked in https://tracker.example/1')
  })

  it('collects deduplicated tracked-in URLs for root scope only, ignoring child links', () => {
    const result = makeResult({
      failures: [makeFailure('test_alpha'), makeFailure('test_beta')],
      child_job_analyses: [
        {
          id: 'child-1',
          job_name: 'child-storage',
          build_number: 7,
          jenkins_url: null,
          summary: null,
          failures: [makeFailure('test_child')],
          failed_children: [],
          note: null,
        },
      ],
    })
    const trackedIn: Record<string, TrackedInEntry[]> = {
      [reviewKey('test_alpha')]: [
        makeTracked('https://issues.redhat.com/browse/CNV-10', 1),
        makeTracked('https://issues.redhat.com/browse/CNV-20', 2),
      ],
      [reviewKey('test_beta')]: [
        makeTracked('https://issues.redhat.com/browse/CNV-10', 3), // duplicate
      ],
      [reviewKey('test_child', 'child-storage', 7)]: [
        makeTracked('https://issues.redhat.com/browse/CNV-99', 4),
      ],
    }

    const defaults = resolveGreenwaveDefaults({
      result,
      trackedIn,
      capabilities: makeCapabilities({ public_base_url: 'https://rootcoz.example.com' }),
    })

    expect(defaults.waiverComment).toBe(
      'Tracked in https://issues.redhat.com/browse/CNV-10, https://issues.redhat.com/browse/CNV-20',
    )
  })

  it('scopes job_name, build_number, and tracked-in links to the selected child job (including nested children and wildcard build 0)', () => {
    const result = makeResult({
      failures: [makeFailure('test_root')],
      child_job_analyses: [
        {
          id: 'child-1',
          job_name: 'child-parent',
          build_number: 5,
          jenkins_url: null,
          summary: null,
          failures: [makeFailure('test_sibling')],
          failed_children: [
            {
              id: 'child-2',
              job_name: 'child-nested',
              build_number: 11,
              jenkins_url: null,
              summary: null,
              failures: [makeFailure('test_nested_a'), makeFailure('test_nested_b')],
              failed_children: [],
              note: null,
            },
          ],
          note: null,
        },
      ],
    })
    const trackedIn: Record<string, TrackedInEntry[]> = {
      [reviewKey('test_root')]: [makeTracked('https://issues.redhat.com/browse/ROOT-1', 1)],
      [reviewKey('test_sibling', 'child-parent', 5)]: [
        makeTracked('https://issues.redhat.com/browse/SIB-1', 2),
      ],
      [reviewKey('test_nested_a', 'child-nested', 11)]: [
        makeTracked('https://issues.redhat.com/browse/NEST-1', 3),
      ],
      [reviewKey('test_nested_b', 'child-nested', 0)]: [
        makeTracked('https://issues.redhat.com/browse/NEST-2', 4),
      ],
    }

    const defaults = resolveGreenwaveDefaults({
      result,
      trackedIn,
      childJobName: 'child-nested',
      childBuildNumber: 11,
    })

    expect(defaults).toEqual({
      subjectIdentifier: '',
      testcase: '',
      productVersion: '',
      waiverComment:
        'Tracked in https://issues.redhat.com/browse/NEST-1, https://issues.redhat.com/browse/NEST-2',
    })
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
        waiverComment: `Reviewed in RootCoz (${childJobName} #3)`,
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
    // (does NOT inherit parent team='core'), causing {team}-dependent templates to fail closed.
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
      waiverComment: 'Reviewed in RootCoz (child-version-only #8)',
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
      waiverComment: 'Reviewed in RootCoz (constructor #4)',
    })

    // With empty parent metadata, templates requiring team/tier/version fail closed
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
      waiverComment: 'Reviewed in RootCoz (constructor #4)',
    })
  })
})

describe('composeGreenwaveCommentPreview', () => {
  const mkReview = (username: string, reviewed = true): ReviewState => ({
    reviewed,
    username,
    updated_at: '2025-01-01T00:00:00Z',
  })

  it('composes attribution with real username, deduplicated uppercase classifications, and human reviewers', () => {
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

    expect(
      composeGreenwaveCommentPreview({
        username: 'rnetser',
        comment: '  Known flake\n\ttracked in CNV-42  ',
        result,
        reviews,
      }),
    ).toBe('rnetser: Known flake tracked in CNV-42 — rootcoz: PRODUCT BUG, CODE ISSUE, reviewed by alice, bob')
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
    ).toBe('rootcoz: <comment> — rootcoz: INFRASTRUCTURE, PRODUCT BUG, reviewed by <reviewer>')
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
    ).toBe('alice: Manual override — rootcoz: UNCLASSIFIED, reviewed by <reviewer>')

    expect(composeGreenwaveCommentPreview({})).toBe(
      'rootcoz: <comment> — rootcoz: UNCLASSIFIED, reviewed by <reviewer>',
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
    ).toBe('rnetser: Child flake — rootcoz: CODE ISSUE, reviewed by dana, erin')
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
    ).toBe('rnetser: Root flake — rootcoz: PRODUCT BUG, reviewed by <reviewer>')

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
    ).toBe('rnetser: Child flake — rootcoz: INFRASTRUCTURE, CODE ISSUE, reviewed by <reviewer>')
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
    ).toBe('rnetser: Child flake — rootcoz: PRODUCT BUG, reviewed by erin')
  })
})
