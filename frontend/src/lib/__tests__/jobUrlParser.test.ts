import { describe, expect, it } from 'vitest'
import { parseJobUrl } from '../jobUrlParser'

describe('parseJobUrl', () => {
  describe('Jenkins URLs', () => {
    it('parses a standard Jenkins build URL', () => {
      expect(parseJobUrl('https://jenkins.example.com/job/my-job/123/')).toEqual({
        type: 'jenkins',
        jenkinsUrl: 'https://jenkins.example.com',
        jobName: 'my-job',
        buildNumber: 123,
      })
    })

    it('parses a nested Jenkins folder URL with build sub-page', () => {
      expect(
        parseJobUrl('https://jenkins.example.com/job/org/job/team/job/my-job/456/consoleFull'),
      ).toEqual({
        type: 'jenkins',
        jenkinsUrl: 'https://jenkins.example.com',
        jobName: 'org/team/my-job',
        buildNumber: 456,
      })
    })

    it('parses Jenkins URLs with various build sub-pages', () => {
      for (const suffix of [
        '/console',
        '/testReport/junit/suite/case',
        '/artifact/logs/out.txt',
        '/parameters',
        '/pipeline-overview',
        '/display/redirect',
      ]) {
        expect(parseJobUrl(`https://jenkins.example.com/job/my-job/42${suffix}`)).toEqual({
          type: 'jenkins',
          jenkinsUrl: 'https://jenkins.example.com',
          jobName: 'my-job',
          buildNumber: 42,
        })
      }
    })

    it('strips top-level Jenkins view prefix', () => {
      expect(
        parseJobUrl('https://jenkins.example.com/view/MTV/job/mtv-e2e/42/testReport/'),
      ).toEqual({
        type: 'jenkins',
        jenkinsUrl: 'https://jenkins.example.com',
        jobName: 'mtv-e2e',
        buildNumber: 42,
      })
    })

    it('strips top-level view while preserving Jenkins subpath deployment', () => {
      expect(
        parseJobUrl('https://ci.example.com/jenkins/view/MTV/job/mtv-e2e/42/'),
      ).toEqual({
        type: 'jenkins',
        jenkinsUrl: 'https://ci.example.com/jenkins',
        jobName: 'mtv-e2e',
        buildNumber: 42,
      })
    })

    it('strips interleaved folder-view segments inside a folder chain', () => {
      expect(
        parseJobUrl('https://jenkins.example.com/job/org/view/nightly/job/my-job/42/console'),
      ).toEqual({
        type: 'jenkins',
        jenkinsUrl: 'https://jenkins.example.com',
        jobName: 'org/my-job',
        buildNumber: 42,
      })
    })

    it('supports Jenkins subpath deployment and re-encodes safe context segments', () => {
      expect(parseJobUrl('https://ci.example.com/jenkins/job/my-job/7')).toEqual({
        type: 'jenkins',
        jenkinsUrl: 'https://ci.example.com/jenkins',
        jobName: 'my-job',
        buildNumber: 7,
      })

      expect(parseJobUrl('https://ci.example.com/ci%2Bteam/job/my-job/7')).toEqual({
        type: 'jenkins',
        jenkinsUrl: 'https://ci.example.com/ci%2Bteam',
        jobName: 'my-job',
        buildNumber: 7,
      })
    })

    it('rejects Jenkins context-path segments with decoded whitespace, ?, or #', () => {
      expect(parseJobUrl('https://ci.example.com/my%20jenkins/job/my-job/7')).toBeNull()
      expect(parseJobUrl('https://ci.example.com/jenkins%3ftoken=evil/job/my-job/7')).toBeNull()
      expect(parseJobUrl('https://ci.example.com/jenkins%23frag/job/my-job/7')).toBeNull()
    })

    it('permits decoded spaces in Jenkins job-name segments', () => {
      expect(parseJobUrl('https://jenkins.example.com/job/My%20Job/12/console')).toEqual({
        type: 'jenkins',
        jenkinsUrl: 'https://jenkins.example.com',
        jobName: 'My Job',
        buildNumber: 12,
      })
    })

    it('accepts HTTP Jenkins URLs with non-default ports', () => {
      expect(parseJobUrl('http://jenkins.internal:8080/job/my-job/9')).toEqual({
        type: 'jenkins',
        jenkinsUrl: 'http://jenkins.internal:8080',
        jobName: 'my-job',
        buildNumber: 9,
      })
    })

    it('strips userinfo, query string, and hash fragment from Jenkins URLs', () => {
      const urlWithUserinfo = [
        'https://',
        'alice',
        ':',
        'demo-pw',
        '@jenkins.example.com/job/my-job/5/?token=demo-tok#log',
      ].join('')
      expect(parseJobUrl(urlWithUserinfo)).toEqual({
        type: 'jenkins',
        jenkinsUrl: 'https://jenkins.example.com',
        jobName: 'my-job',
        buildNumber: 5,
      })
    })

    it('trims surrounding whitespace on clipboard text', () => {
      expect(parseJobUrl('  https://jenkins.example.com/job/my-job/11/  \n')).toEqual({
        type: 'jenkins',
        jenkinsUrl: 'https://jenkins.example.com',
        jobName: 'my-job',
        buildNumber: 11,
      })
    })

    it('rejects build number 0, non-numeric build segments, and Blue Ocean URLs', () => {
      expect(parseJobUrl('https://jenkins.example.com/job/my-job/0/')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/job/my-job/lastBuild/')).toBeNull()
      expect(
        parseJobUrl('https://jenkins.example.com/job/my-job/999999999999999999999/'),
      ).toBeNull()
      expect(
        parseJobUrl('https://jenkins.example.com/blue/organizations/jenkins/my-job/detail/main/5'),
      ).toBeNull()
    })
  })

  describe('Prow and GCS URLs', () => {
    it('parses Prow Deck periodic URL and preserves >53-bit buildId string', () => {
      expect(
        parseJobUrl(
          'https://prow.ci.kubevirt.io/view/gs/kubevirt-prow/logs/periodic-e2e/2072664659076321280',
        ),
      ).toEqual({
        type: 'prow',
        prowUrl: 'https://prow.ci.kubevirt.io',
        gcsBucket: 'kubevirt-prow',
        gcsPrefix: 'logs/periodic-e2e/2072664659076321280',
        prowJobName: 'periodic-e2e',
        buildId: '2072664659076321280',
      })
    })

    it('parses Prow Deck org/repo PR presubmit URL', () => {
      expect(
        parseJobUrl(
          'https://prow.ci.openshift.org/view/gs/test-platform-results/pr-logs/pull/org_repo/123/pull-e2e/2072664659076321280',
        ),
      ).toEqual({
        type: 'prow',
        prowUrl: 'https://prow.ci.openshift.org',
        gcsBucket: 'test-platform-results',
        gcsPrefix: 'pr-logs/pull/org_repo/123/pull-e2e/2072664659076321280',
        prowJobName: 'pull-e2e',
        buildId: '2072664659076321280',
      })
    })

    it('parses legacy /view/gcs/, single-repo PR, batch PR, and truncates trailing artifact subpaths', () => {
      expect(
        parseJobUrl(
          'https://prow.example.com/view/gcs/my-bucket/pr-logs/pull/123/pull-k8s/98765/artifacts/junit.xml',
        ),
      ).toEqual({
        type: 'prow',
        prowUrl: 'https://prow.example.com',
        gcsBucket: 'my-bucket',
        gcsPrefix: 'pr-logs/pull/123/pull-k8s/98765',
        prowJobName: 'pull-k8s',
        buildId: '98765',
      })

      expect(
        parseJobUrl(
          'https://prow.example.com/view/gs/my-bucket/pr-logs/pull/batch/pull-batch-e2e/54321/build-log.txt',
        ),
      ).toEqual({
        type: 'prow',
        prowUrl: 'https://prow.example.com',
        gcsBucket: 'my-bucket',
        gcsPrefix: 'pr-logs/pull/batch/pull-batch-e2e/54321',
        prowJobName: 'pull-batch-e2e',
        buildId: '54321',
      })
    })

    it.each([
      [
        'https://prow.example.com/view/gs/my-bucket/custom-root/sub/my-prow-job/123456',
        'custom-root/sub/my-prow-job/123456',
      ],
      [
        'https://prow.example.com/view/gs/my-bucket/custom-root/sub/my-prow-job/123456/artifacts/junit.xml',
        'custom-root/sub/my-prow-job/123456',
      ],
      [
        'https://prow.example.com/view/gs/my-bucket/custom-root/sub/my-prow-job/123456/artifacts/step/999/junit.xml',
        'custom-root/sub/my-prow-job/123456',
      ],
      [
        'https://prow.example.com/view/gs/my-bucket/custom-root/sub/my-prow-job/123456/artifacts/',
        'custom-root/sub/my-prow-job/123456',
      ],
      [
        'https://prow.example.com/view/gs/my-bucket/custom-root/sub/my-prow-job/123456/build-log.txt',
        'custom-root/sub/my-prow-job/123456',
      ],
      [
        'https://prow.example.com/view/gs/my-bucket/artifacts/my-prow-job/123456',
        'artifacts/my-prow-job/123456',
      ],
      [
        'https://prow.example.com/view/gs/my-bucket/custom-root/sub/999/artifacts/my-prow-job/123456',
        'custom-root/sub/999/artifacts/my-prow-job/123456',
      ],
    ])('parses custom-root Deck /view/gs/ URL %s', (input, expectedPrefix) => {
      expect(parseJobUrl(input)).toEqual({
        type: 'prow',
        prowUrl: 'https://prow.example.com',
        gcsBucket: 'my-bucket',
        gcsPrefix: expectedPrefix,
        prowJobName: 'my-prow-job',
        buildId: '123456',
      })
    })

    it('rejects custom-root Deck /view/gs/ URLs with unknown trailing subpaths', () => {
      expect(
        parseJobUrl(
          'https://prow.example.com/view/gs/my-bucket/custom-root/sub/my-prow-job/123456/unknown-subpath',
        ),
      ).toBeNull()
    })

    it.each([
      'https://storage.googleapis.com/kubevirt-prow/logs/my-job/12345/build-log.txt',
      'https://storage.googleapis.com:443/kubevirt-prow/logs/my-job/12345/build-log.txt',
    ])('parses direct storage.googleapis.com URL on default HTTPS port: %s', (input) => {
      expect(parseJobUrl(input)).toEqual({
        type: 'prow',
        prowUrl: '',
        gcsBucket: 'kubevirt-prow',
        gcsPrefix: 'logs/my-job/12345',
        prowJobName: 'my-job',
        buildId: '12345',
      })
    })

    it('parses gcsweb URLs with empty prowUrl', () => {
      expect(
        parseJobUrl(
          'https://gcsweb.example.com/gcs/my-bucket/pr-logs/pull/org_repo/9/my-job/12345/',
        ),
      ).toEqual({
        type: 'prow',
        prowUrl: '',
        gcsBucket: 'my-bucket',
        gcsPrefix: 'pr-logs/pull/org_repo/9/my-job/12345',
        prowJobName: 'my-job',
        buildId: '12345',
      })
    })

    it.each([
      'https://storage.googleapis.com:8443/kubevirt-prow/logs/my-job/12345',
      'https://storage.googleapis.com:8443/kubevirt-prow/logs/job/my-job/12345',
      'https://storage.googleapis.com:80/kubevirt-prow/logs/my-job/12345',
    ])('rejects direct storage.googleapis.com URLs on non-default ports without Jenkins fallback: %s', (input) => {
      expect(parseJobUrl(input)).toBeNull()
    })

    it('strips userinfo, query string, and hash fragment from Prow URLs', () => {
      const urlWithUserinfo = [
        'https://',
        'alice',
        ':',
        'demo-pw',
        '@prow.example.com/view/gs/my-bucket/logs/my-job/12345?token=demo-tok#log',
      ].join('')
      expect(parseJobUrl(urlWithUserinfo)).toEqual({
        type: 'prow',
        prowUrl: 'https://prow.example.com',
        gcsBucket: 'my-bucket',
        gcsPrefix: 'logs/my-job/12345',
        prowJobName: 'my-job',
        buildId: '12345',
      })
    })

    it('never falls through invalid Prow-shaped URLs to the Jenkins parser', () => {
      expect(
        parseJobUrl('http://prow.example.com/view/gs/bucket/logs/job/my-job/123'),
      ).toBeNull()
      expect(
        parseJobUrl('https://storage.googleapis.com/bucket/other/job/my-job/123'),
      ).toBeNull()
      expect(
        parseJobUrl('https://gcsweb.example.com/gcs/bucket/other/job/my-job/123'),
      ).toBeNull()
    })

    it('rejects non-Prow storage.googleapis.com URLs and invalid GCS buckets', () => {
      expect(parseJobUrl('https://storage.googleapis.com/bucket/docs/123')).toBeNull()
      expect(
        parseJobUrl('https://prow.example.com/view/gs/InvalidBucket/logs/my-job/123'),
      ).toBeNull()
    })
  })

  describe('Security and malformed input rejections', () => {
    it('rejects non-http(s) schemes and plaintext http Prow URLs', () => {
      expect(parseJobUrl('javascript:alert(1)')).toBeNull()
      expect(parseJobUrl('file:///job/my-job/123')).toBeNull()
      expect(parseJobUrl('ftp://jenkins.example.com/job/my-job/123')).toBeNull()
      expect(
        parseJobUrl('http://prow.example.com/view/gs/my-bucket/logs/my-job/123'),
      ).toBeNull()
      expect(
        parseJobUrl('http://storage.googleapis.com/my-bucket/logs/my-job/123'),
      ).toBeNull()
    })

    it('rejects embedded whitespace, newlines, and Unicode control/BiDi characters', () => {
      expect(parseJobUrl('https://jenkins.example.com/job/my job/123')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/job/my-job/123\nextra')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/job/my-\u202ejob/123')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/job/my-%e2%80%aejob/123')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/job/my-%00job/123')).toBeNull()
    })

    it('rejects raw and percent-encoded path traversal and backslashes before URL normalization', () => {
      expect(parseJobUrl('https://jenkins.example.com/a/../job/my-job/123')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/./job/my-job/123')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/%2e%2e/job/my-job/123')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/%2e/job/my-job/123')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com\\job\\my-job\\123')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/job/my-job\\123')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/job/a%2fb/123')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/job/a%5cb/123')).toBeNull()
      expect(
        parseJobUrl('https://prow.example.com/view/gs/my-bucket/logs/../logs/my-job/123'),
      ).toBeNull()
    })

    it('rejects empty strings, plain text, and malformed percent encodings', () => {
      expect(parseJobUrl('')).toBeNull()
      expect(parseJobUrl('   ')).toBeNull()
      expect(parseJobUrl('just some plain text')).toBeNull()
      expect(parseJobUrl('https://jenkins.example.com/job/%ZZ/123')).toBeNull()
    })
  })
})
