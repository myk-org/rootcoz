import { describe, expect, it } from 'vitest'
import {
  extractSuiteNameFromXml,
  FAST_XML_PREFIX_BYTES,
  MAX_FILE_JOB_NAME_LENGTH,
  validateFileJobName,
} from '@/lib/junitXml'

describe('validateFileJobName', () => {
  it('allows empty and whitespace-only values (omitted on submit)', () => {
    expect(validateFileJobName('')).toBeNull()
    expect(validateFileJobName('   \t  ')).toBeNull()
  })

  it('accepts valid names with allowed characters up to max length', () => {
    expect(validateFileJobName('qe-ui-check-submit')).toBeNull()
    expect(validateFileJobName('Suite 1: tier_2 (v4.18) + extra.run')).toBeNull()
    expect(validateFileJobName('a'.repeat(MAX_FILE_JOB_NAME_LENGTH))).toBeNull()
  })

  it.each([
    '../etc/passwd',
    'a/b',
    'a\\b',
    'foo..bar',
    '.hidden',
    '-leading-dash',
    'suite<script>',
    'suite\u0000nul',
    'suite\u0007bell',
    'suite\u007fdel',
    'suite\u0085nel',
    'suite\u00a0nbsp',
    'a'.repeat(MAX_FILE_JOB_NAME_LENGTH + 1),
  ])('rejects invalid backend-contract job name %j', (input) => {
    expect(validateFileJobName(input)).toEqual(expect.any(String))
  })
})

describe('extractSuiteNameFromXml', () => {
  it('extracts root <testsuite name> and trims whitespace', () => {
    expect(extractSuiteNameFromXml('<testsuite name="qe-ui-check-submit"/>')).toBe(
      'qe-ui-check-submit',
    )
    expect(extractSuiteNameFromXml('<testsuite name="  spaced-suite  "></testsuite>')).toBe(
      'spaced-suite',
    )
  })

  it('extracts first valid <testsuite name> inside <testsuites> before falling back to <testsuites name>', () => {
    expect(
      extractSuiteNameFromXml('<testsuites><testsuite name="nested-suite"/></testsuites>'),
    ).toBe('nested-suite')
    expect(
      extractSuiteNameFromXml(
        '<testsuites name="wrapper-suite"><testsuite name="nested-suite"/></testsuites>',
      ),
    ).toBe('nested-suite')
    expect(
      extractSuiteNameFromXml(
        '<testsuites name="wrapper-suite"><testsuite name="../bad"/><testsuite name="second-good"/></testsuites>',
      ),
    ).toBe('second-good')
    expect(
      extractSuiteNameFromXml('<testsuites name="wrapper-suite"><testsuite/></testsuites>'),
    ).toBe('wrapper-suite')
    expect(
      extractSuiteNameFromXml(
        '<testsuites name="wrapper-suite"><testsuite name="a/b"/></testsuites>',
      ),
    ).toBe('wrapper-suite')
  })

  it('handles XML namespaces', () => {
    expect(
      extractSuiteNameFromXml(
        '<ns:testsuite xmlns:ns="http://example.com/junit" name="ns-suite"/>',
      ),
    ).toBe('ns-suite')
    expect(
      extractSuiteNameFromXml(
        '<testsuites xmlns="http://example.com/junit"><testsuite name="default-ns-suite"/></testsuites>',
      ),
    ).toBe('default-ns-suite')
  })

  it('returns null when root <testsuite> has no valid name', () => {
    expect(extractSuiteNameFromXml('<testsuite/>')).toBeNull()
    expect(extractSuiteNameFromXml('<testsuite name="   "/>')).toBeNull()
    expect(
      extractSuiteNameFromXml('<testsuite name="../bad"><testsuite name="inner"/></testsuite>'),
    ).toBeNull()
  })

  it('returns null for hostile suite names', () => {
    expect(extractSuiteNameFromXml('<testsuite name="../etc/passwd"/>')).toBeNull()
    expect(extractSuiteNameFromXml('<testsuite name="a/b"/>')).toBeNull()
    expect(extractSuiteNameFromXml('<testsuite name="a\\b"/>')).toBeNull()
    expect(extractSuiteNameFromXml('<testsuite name=".hidden"/>')).toBeNull()
    expect(extractSuiteNameFromXml('<testsuites name="../etc/passwd"><testsuite/></testsuites>')).toBeNull()
  })

  it('returns null cleanly on empty or malformed XML without throwing', () => {
    expect(extractSuiteNameFromXml('')).toBeNull()
    expect(extractSuiteNameFromXml('   ')).toBeNull()
    expect(extractSuiteNameFromXml('<testsuite name="unclosed"')).toBeNull()
    expect(extractSuiteNameFromXml('not xml at all')).toBeNull()
  })

  it('extracts suite names from large XML via bounded prefix scan without building a full DOM', () => {
    const padding = 'x'.repeat(FAST_XML_PREFIX_BYTES + 1024)
    expect(
      extractSuiteNameFromXml(
        `<?xml version="1.0"?><!-- comment --><testsuite note="a > b" name="large-root-suite"><testcase name="t1">${padding}</testcase></testsuite>`,
      ),
    ).toBe('large-root-suite')
    expect(
      extractSuiteNameFromXml(
        `<testsuites name="outer-large"><testsuite name="inner-large"><testcase>${padding}</testcase></testsuite></testsuites>`,
      ),
    ).toBe('inner-large')
    expect(
      extractSuiteNameFromXml(
        `<testsuites name="outer-fallback"><testsuite><testcase>${padding}</testcase></testsuite></testsuites>`,
      ),
    ).toBe('outer-fallback')
    expect(
      extractSuiteNameFromXml(
        `<testsuite name="../etc/passwd"><testcase>${padding}</testcase></testsuite>`,
      ),
    ).toBeNull()
  })

  it('handles large XML with repeated tag-like text inside CDATA in linear time', () => {
    const hostileCdata = '<a '.repeat(25_000)
    const xmlWithCdataBeforeSuite =
      `<testsuites name="outer-cdata-suite"><system-out><![CDATA[${hostileCdata}]]></system-out>` +
      `<testsuite name="late-suite"/></testsuites>`
    expect(xmlWithCdataBeforeSuite.length).toBeGreaterThan(FAST_XML_PREFIX_BYTES)
    const start = performance.now()
    expect(extractSuiteNameFromXml(xmlWithCdataBeforeSuite)).toBe('outer-cdata-suite')
    expect(performance.now() - start).toBeLessThan(200)

    const xmlWithClosedCdata =
      `<testsuites><system-out><![CDATA[<testsuite name="fake-inside-cdata"/>${'<a '.repeat(100)}]]></system-out>` +
      `<testsuite name="real-after-cdata"><testcase>${'x'.repeat(FAST_XML_PREFIX_BYTES)}</testcase></testsuite></testsuites>`
    expect(extractSuiteNameFromXml(xmlWithClosedCdata)).toBe('real-after-cdata')
  })

  it.each<{
    label: string
    build: (pad: string) => string
    expected: string | null
  }>([
    {
      label: 'mismatched closing tag inside prefix',
      build: (pad) => `<testsuite name="my-suite"></wrong><!-- ${pad} -->`,
      expected: null,
    },
    {
      label: 'mismatched closing tag at tail after large body',
      build: (pad) => `<testsuite name="my-suite"><testcase>${pad}</testcase></wrong>`,
      expected: null,
    },
    {
      label: 'unclosed root element at EOF',
      build: (pad) => `<testsuite name="my-suite"><testcase>${pad}</testcase>`,
      expected: null,
    },
    {
      label: 'duplicate root elements',
      build: (pad) => `<testsuite name="a"/><testsuite name="b"><testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'non-whitespace text before root',
      build: (pad) => `garbage<testsuite name="my-suite"><testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'non-whitespace text after self-closed root',
      build: (pad) => `<testsuite name="my-suite"/><!-- ${pad} -->trailing`,
      expected: null,
    },
    {
      label: 'non-whitespace text after closed root',
      build: (pad) => `<testsuite name="my-suite"><testcase>${pad}</testcase></testsuite>trailing`,
      expected: null,
    },
    {
      label: 'unquoted attribute on start tag',
      build: (pad) => `<testsuite name=my-suite><testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'duplicate attribute on start tag',
      build: (pad) => `<testsuite name="a" name="b"><testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'double hyphen inside comment',
      build: (pad) => `<!-- bad -- comment --><testsuite name="my-suite"><testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'malformed short trailing comment <!-->',
      build: (pad) => `<testsuite name="my-suite"><testcase>${pad}</testcase></testsuite><!-->`,
      expected: null,
    },
    {
      label: 'CDATA outside root element',
      build: (pad) => `<![CDATA[x]]><testsuite name="my-suite"><testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'unescaped ]]> in element text',
      build: (pad) => `<testsuite name="my-suite">bad]]>text<testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'bare ampersand in element text',
      build: (pad) => `<testsuite name="my-suite">a & b<testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'unknown entity reference in element text',
      build: (pad) => `<testsuite name="my-suite">&bogus;<testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'leading whitespace before XML declaration',
      build: (pad) => ` <?xml version="1.0"?><testsuite name="my-suite"><testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'unbound namespace prefix on root',
      build: (pad) => `<ns:testsuite name="ns-suite"><testcase>${pad}</testcase></ns:testsuite>`,
      expected: null,
    },
    {
      label: 'unbound namespace prefix on nested element',
      build: (pad) => `<testsuites name="outer"><ns:testsuite/><testcase>${pad}</testcase></testsuites>`,
      expected: null,
    },
    {
      label: 'bound namespace prefix on root',
      build: (pad) =>
        `<ns:testsuite xmlns:ns="http://example.com/junit" name="ns-suite"><testcase>${pad}</testcase></ns:testsuite>`,
      expected: 'ns-suite',
    },
    {
      label: 'inherited namespace prefix on nested testsuite and attribute',
      build: (pad) =>
        `<ns:testsuites xmlns:ns="http://example.com/junit"><ns:testsuite ns:id="1" name="inherited-ns"><testcase>${pad}</testcase></ns:testsuite></ns:testsuites>`,
      expected: 'inherited-ns',
    },
    {
      label: 'numeric character references in suite name',
      build: (pad) => `<testsuite name="suite&#40;1&#41;"><testcase>${pad}</testcase></testsuite>`,
      expected: 'suite(1)',
    },
    {
      label: 'predefined entity in suite name producing disallowed char',
      build: (pad) => `<testsuite name="a&amp;b"><testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'valid predefined entities in element text and trailing comment',
      build: (pad) =>
        `<?xml version="1.0"?><?custom-pi ok?><testsuite name="entity-ok">a &amp; b &lt; c<testcase>${pad}</testcase></testsuite><!-- done -->`,
      expected: 'entity-ok',
    },
    {
      label: 'DOCTYPE with internal subset before testsuites',
      build: (pad) =>
        `<?xml version="1.0"?><!DOCTYPE testsuites [<!ELEMENT testsuites ANY>]><testsuites name="outer"><testsuite name="doctype-suite"><testcase>${pad}</testcase></testsuite></testsuites>`,
      expected: 'doctype-suite',
    },
    {
      label: 'DOCTYPE without entity declaration still rejects undeclared entity in body',
      build: (pad) =>
        `<!DOCTYPE testsuite><testsuite name="my-suite">&missing;<testcase>${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'DOCTYPE with processing instruction containing bracket inside internal subset',
      build: (pad) =>
        `<!DOCTYPE testsuite [<?note literal [?>]><testsuite name="pi-doctype"><testcase>${pad}</testcase></testsuite>`,
      expected: 'pi-doctype',
    },
    {
      label: 'trailing PI containing literal <?xml inside its data after root',
      build: (pad) =>
        `<testsuite name="pi-tail"><testcase>${pad}</testcase></testsuite><?note literal <?xml text?>`,
      expected: 'pi-tail',
    },
    {
      label: 'inherited reserved xml namespace with char ref in URI',
      build: (pad) =>
        `<testsuites xmlns:xml="http://www.w3.org/XML/1998/&#x6e;amespace"><testsuite name="xml-uri-ok"><testcase>${pad}</testcase></testsuite></testsuites>`,
      expected: 'xml-uri-ok',
    },
    {
      label: 'illegal XML control character U+0001 in testcase text',
      build: (pad) =>
        `<testsuite name="ctrl-char"><testcase>bad\u0001char${pad}</testcase></testsuite>`,
      expected: null,
    },
    {
      label: 'invalid namespaced tag name with digit after colon',
      build: (pad) =>
        `<testsuites xmlns:n="http://example.com"><n:1/><testsuite name="bad-qname"><testcase>${pad}</testcase></testsuite></testsuites>`,
      expected: null,
    },
    {
      label: 'invalid XML name character U+037E in tag name',
      build: (pad) =>
        `<testsuites><foo\u037e/><testsuite name="bad-unicode-name"><testcase>${pad}</testcase></testsuite></testsuites>`,
      expected: null,
    },
    {
      label: 'valid ordinary <parsererror> element inside suite',
      build: (pad) =>
        `<testsuite name="has-parsererror-child"><parsererror>details</parsererror><testcase>${pad}</testcase></testsuite>`,
      expected: 'has-parsererror-child',
    },
    {
      label: 'root closing tag reached while child element is still open',
      build: (pad) =>
        `<testsuite name="unclosed-child"><testcase>${pad}</testsuite>`,
      expected: null,
    },
    {
      label: 'root closing tag string inside unfinished CDATA',
      build: (pad) =>
        `<testsuite name="unclosed-cdata"><testcase><![CDATA[${pad}</testsuite>`,
      expected: null,
    },
    {
      label: 'many epilog comments mentioning root closing tag',
      build: (pad) =>
        `<testsuite name="many-epilog-comments"><testcase>${pad}</testcase></testsuite>${'<!-- </testsuite> -->'.repeat(20)}`,
      expected: 'many-epilog-comments',
    },
  ])('matches small DOMParser and >64KB prefix scanner on: $label', ({ build, expected }) => {
    const smallXml = build('x')
    const largeXml = build('x'.repeat(FAST_XML_PREFIX_BYTES + 128))
    expect(smallXml.length).toBeLessThanOrEqual(FAST_XML_PREFIX_BYTES)
    expect(largeXml.length).toBeGreaterThan(FAST_XML_PREFIX_BYTES)
    const smallResult = extractSuiteNameFromXml(smallXml)
    const largeResult = extractSuiteNameFromXml(largeXml)
    expect(smallResult).toBe(expected)
    expect(largeResult).toBe(smallResult)
  })

  it('handles split markers and rejects split malformed tokens across the 64KB prefix boundary', () => {
    const prefix = '<testsuite name="split-marker"></testsuite>'
    const wsLen = FAST_XML_PREFIX_BYTES - prefix.length - 2
    const splitTrailingComment = `${prefix}${' '.repeat(wsLen)}<!-- trailing comment -->`
    expect(splitTrailingComment.length).toBeGreaterThan(FAST_XML_PREFIX_BYTES)
    expect(extractSuiteNameFromXml(splitTrailingComment)).toBe('split-marker')

    const openPrefix = '<testsuite name="split-cdata"><testcase>'
    const bodyLen = FAST_XML_PREFIX_BYTES - openPrefix.length - 4
    const splitCdata = `${openPrefix}${'x'.repeat(bodyLen)}<![CDATA[data]]></testcase></testsuite>`
    expect(splitCdata.length).toBeGreaterThan(FAST_XML_PREFIX_BYTES)
    expect(extractSuiteNameFromXml(splitCdata)).toBe('split-cdata')

    const splitMismatchPad = 'x'.repeat(FAST_XML_PREFIX_BYTES - openPrefix.length - 5)
    const splitMismatchedClose = `${openPrefix}${splitMismatchPad}</wrong></testsuite>`
    expect(splitMismatchedClose.length).toBeGreaterThan(FAST_XML_PREFIX_BYTES)
    expect(extractSuiteNameFromXml(splitMismatchedClose)).toBeNull()

    const splitInvalidPiPad = 'x'.repeat(FAST_XML_PREFIX_BYTES - openPrefix.length - 4)
    const splitInvalidPi = `${openPrefix}${splitInvalidPiPad}<?123?></testcase></testsuite>`
    expect(splitInvalidPi.length).toBeGreaterThan(FAST_XML_PREFIX_BYTES)
    expect(extractSuiteNameFromXml(splitInvalidPi)).toBeNull()

    const splitValidClosePrefix = '<testsuite name="split-valid-close">'
    const splitValidClosePad = 'x'.repeat(FAST_XML_PREFIX_BYTES - splitValidClosePrefix.length - 5)
    const splitValidClose = `${splitValidClosePrefix}${splitValidClosePad}</testsuite>`
    expect(splitValidClose.length).toBeGreaterThan(FAST_XML_PREFIX_BYTES)
    expect(extractSuiteNameFromXml(splitValidClose)).toBe('split-valid-close')
  })
})
