export const MAX_FILE_JOB_NAME_LENGTH = 500
// Above this size, avoid building a full multi-MB DOM on the browser main thread;
// scan opening <testsuite>/<testsuites> start tags in the leading prefix instead.
export const FAST_XML_PREFIX_BYTES = 65_536

// Mirrors backend FILE_JOB_NAME_PATTERN in src/rootcoz/models.py.
export const FILE_JOB_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9 ._:()+-]*$/

function hasControlChars(value: string): boolean {
  for (let i = 0; i < value.length; i++) {
    const code = value.charCodeAt(i)
    if (code < 0x20 || (code >= 0x7f && code <= 0x9f)) return true
  }
  return false
}

/**
 * Validate a file-analysis job name against the backend contract.
 * Returns a user-facing error message when invalid, or null when valid
 * (including blank/whitespace-only, since job_name is optional and omitted when blank).
 */
export function validateFileJobName(value: string): string | null {
  const name = value.trim()
  if (!name) return null
  if (name.length > MAX_FILE_JOB_NAME_LENGTH) {
    return `Job name must be at most ${MAX_FILE_JOB_NAME_LENGTH} characters.`
  }
  if (hasControlChars(name)) {
    return 'Job name must not contain control characters.'
  }
  if (name.includes('/') || name.includes('\\')) {
    return "Job name must not contain path separators ('/' or '\\')."
  }
  if (name.includes('..')) {
    return "Job name must not contain '..'."
  }
  if (name.startsWith('.')) {
    return "Job name must not start with '.'."
  }
  if (!FILE_JOB_NAME_RE.test(name)) {
    return 'Job name must start with a letter or digit and use only letters, digits, spaces, and . _ - : ( ) +'
  }
  return null
}

function validSuiteName(el: Element): string | null {
  const raw = (el.getAttribute('name') ?? '').trim()
  if (!raw) return null
  return validateFileJobName(raw) === null ? raw : null
}

const PREDEFINED_XML_ENTITIES = new Set(['amp', 'lt', 'gt', 'quot', 'apos'])

function isXmlWhitespace(code: number): boolean {
  return code === 0x20 || code === 0x09 || code === 0x0a || code === 0x0d
}

function isXmlNameStartChar(code: number): boolean {
  return (
    (code >= 0x41 && code <= 0x5a) || // A-Z
    (code >= 0x61 && code <= 0x7a) || // a-z
    code === 0x5f || // _
    code === 0x3a || // :
    (code >= 0xc0 && code !== 0xd7 && code !== 0xf7)
  )
}

function isXmlNameChar(code: number): boolean {
  return (
    isXmlNameStartChar(code) ||
    (code >= 0x30 && code <= 0x39) || // 0-9
    code === 0x2d || // -
    code === 0x2e || // .
    code === 0xb7
  )
}

function isValidQName(name: string): boolean {
  if (!name || !isXmlNameStartChar(name.charCodeAt(0))) return false
  let colonCount = 0
  for (let i = 0; i < name.length; i++) {
    const code = name.charCodeAt(i)
    if (i > 0 && !isXmlNameChar(code)) return false
    if (code === 0x3a) {
      if (i === 0 || i === name.length - 1) return false
      colonCount++
      if (colonCount > 1) return false
    }
  }
  return true
}

function isValidXmlCodePoint(cp: number): boolean {
  return (
    cp === 0x09 ||
    cp === 0x0a ||
    cp === 0x0d ||
    (cp >= 0x20 && cp <= 0xd7ff) ||
    (cp >= 0xe000 && cp <= 0xfffd) ||
    (cp >= 0x10000 && cp <= 0x10ffff)
  )
}

function validateEntityRef(
  text: string,
  ampIndex: number,
  hasDoctype: boolean,
  allowTruncatedAtEnd: boolean,
): { ok: boolean; nextIndex: number; truncated: boolean } {
  const len = text.length
  let p = ampIndex + 1
  if (p >= len) {
    return { ok: allowTruncatedAtEnd, nextIndex: len, truncated: allowTruncatedAtEnd }
  }
  if (text.charCodeAt(p) === 0x23) {
    // Character reference: &#123; or &#x1F;
    p++
    if (p >= len) {
      return { ok: allowTruncatedAtEnd, nextIndex: len, truncated: allowTruncatedAtEnd }
    }
    const isHex = text.charCodeAt(p) === 0x78 // 'x'
    if (isHex) p++
    const digitsStart = p
    while (p < len) {
      const c = text.charCodeAt(p)
      if (c === 0x3b) break // ';'
      const validDigit =
        (c >= 0x30 && c <= 0x39) ||
        (isHex && ((c >= 0x41 && c <= 0x46) || (c >= 0x61 && c <= 0x66)))
      if (!validDigit) return { ok: false, nextIndex: p, truncated: false }
      p++
    }
    if (p >= len) {
      return { ok: allowTruncatedAtEnd, nextIndex: len, truncated: allowTruncatedAtEnd }
    }
    if (p === digitsStart) return { ok: false, nextIndex: p, truncated: false }
    const cp = Number.parseInt(text.slice(digitsStart, p), isHex ? 16 : 10)
    if (!isValidXmlCodePoint(cp)) return { ok: false, nextIndex: p, truncated: false }
    return { ok: true, nextIndex: p + 1, truncated: false }
  }

  // Named entity reference: &name;
  if (!isXmlNameStartChar(text.charCodeAt(p))) {
    return { ok: false, nextIndex: p, truncated: false }
  }
  const nameStart = p
  p++
  while (p < len && text.charCodeAt(p) !== 0x3b) {
    if (!isXmlNameChar(text.charCodeAt(p))) {
      return { ok: false, nextIndex: p, truncated: false }
    }
    p++
  }
  if (p >= len) {
    return { ok: allowTruncatedAtEnd, nextIndex: len, truncated: allowTruncatedAtEnd }
  }
  const entityName = text.slice(nameStart, p)
  if (!hasDoctype && !PREDEFINED_XML_ENTITIES.has(entityName)) {
    return { ok: false, nextIndex: p, truncated: false }
  }
  return { ok: true, nextIndex: p + 1, truncated: false }
}

function validateTextSegment(
  text: string,
  inElement: boolean,
  hasDoctype: boolean,
  allowTruncatedAtEnd: boolean,
): boolean {
  if (!inElement) {
    for (let i = 0; i < text.length; i++) {
      if (!isXmlWhitespace(text.charCodeAt(i))) return false
    }
    return true
  }
  if (text.includes(']]>')) return false
  let i = 0
  while (i < text.length) {
    const amp = text.indexOf('&', i)
    if (amp === -1) break
    const res = validateEntityRef(text, amp, hasDoctype, allowTruncatedAtEnd)
    if (!res.ok) return false
    i = res.nextIndex
  }
  return true
}

function escapeXmlAttr(value: string): string {
  return value
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
}

function parseXmlDocument(xml: string): Element | null {
  try {
    const doc = new DOMParser().parseFromString(xml, 'text/xml')
    const root = doc.documentElement
    if (
      !root ||
      root.localName === 'parsererror' ||
      doc.getElementsByTagName('parsererror').length > 0
    ) {
      return null
    }
    return root
  } catch {
    return null
  }
}

function isValidCommentBody(body: string): boolean {
  return !body.includes('--') && !body.endsWith('-')
}

function parseStartTagName(
  fullTag: string,
  attrsBody: string,
  nsStack: readonly [string, string][],
): { ok: boolean; suiteName: string | null } {
  const inherited = new Map<string, string>()
  for (const [prefix, uri] of nsStack) {
    inherited.set(prefix, uri)
  }
  let wrapperAttrs = ''
  for (const [prefix, uri] of inherited) {
    const attr = prefix ? `xmlns:${prefix}` : 'xmlns'
    wrapperAttrs += ` ${attr}="${escapeXmlAttr(uri)}"`
  }
  const root = parseXmlDocument(`<__root${wrapperAttrs}><${fullTag}${attrsBody}/></__root>`)
  const target = root?.firstElementChild ?? null
  if (!target) return { ok: false, suiteName: null }
  return { ok: true, suiteName: validSuiteName(target) }
}

function hasNamespaceBinding(
  prefix: string,
  localXmlns: readonly [string, string][],
  nsStack: readonly [string, string][],
): boolean {
  if (prefix === '' || prefix === 'xml') return true
  for (let i = localXmlns.length - 1; i >= 0; i--) {
    if (localXmlns[i][0] === prefix) return localXmlns[i][1].length > 0
  }
  for (let i = nsStack.length - 1; i >= 0; i--) {
    if (nsStack[i][0] === prefix) return nsStack[i][1].length > 0
  }
  return false
}

function parseAndValidateAttributes(
  attrsBody: string,
  elementPrefix: string,
  nsStack: readonly [string, string][],
  hasDoctype: boolean,
): { ok: boolean; hasNameAttr: boolean; localXmlns: [string, string][] } {
  const len = attrsBody.length
  const localXmlns: [string, string][] = []
  const prefixedAttrs: string[] = []
  const seenAttrs = new Set<string>()
  let hasNameAttr = false
  let pos = 0

  while (pos < len) {
    const wsStart = pos
    while (pos < len && isXmlWhitespace(attrsBody.charCodeAt(pos))) pos++
    if (pos >= len) break
    // XML requires whitespace before every attribute (including the first after tag name).
    if (pos === wsStart) return { ok: false, hasNameAttr: false, localXmlns: [] }

    const nameStart = pos
    if (!isXmlNameStartChar(attrsBody.charCodeAt(pos))) {
      return { ok: false, hasNameAttr: false, localXmlns: [] }
    }
    pos++
    while (pos < len && isXmlNameChar(attrsBody.charCodeAt(pos))) pos++
    const attrName = attrsBody.slice(nameStart, pos)
    if (!isValidQName(attrName) || seenAttrs.has(attrName)) {
      return { ok: false, hasNameAttr: false, localXmlns: [] }
    }
    seenAttrs.add(attrName)
    if (attrName === 'name') hasNameAttr = true

    while (pos < len && isXmlWhitespace(attrsBody.charCodeAt(pos))) pos++
    if (pos >= len || attrsBody.charCodeAt(pos) !== 0x3d) {
      return { ok: false, hasNameAttr: false, localXmlns: [] }
    }
    pos++
    while (pos < len && isXmlWhitespace(attrsBody.charCodeAt(pos))) pos++
    if (pos >= len) return { ok: false, hasNameAttr: false, localXmlns: [] }

    const quote = attrsBody.charCodeAt(pos)
    if (quote !== 0x22 && quote !== 0x27) {
      return { ok: false, hasNameAttr: false, localXmlns: [] }
    }
    pos++
    const valStart = pos
    while (pos < len && attrsBody.charCodeAt(pos) !== quote) {
      const c = attrsBody.charCodeAt(pos)
      if (c === 0x3c) return { ok: false, hasNameAttr: false, localXmlns: [] }
      if (c === 0x26) {
        const res = validateEntityRef(attrsBody, pos, hasDoctype, false)
        if (!res.ok) return { ok: false, hasNameAttr: false, localXmlns: [] }
        pos = res.nextIndex
        continue
      }
      pos++
    }
    if (pos >= len) return { ok: false, hasNameAttr: false, localXmlns: [] }
    const attrVal = attrsBody.slice(valStart, pos)
    pos++

    if (attrName === 'xmlns') {
      localXmlns.push(['', attrVal])
    } else if (attrName.startsWith('xmlns:')) {
      const nsPrefix = attrName.slice(6)
      if (!nsPrefix || nsPrefix === 'xmlns' || attrVal === '') {
        return { ok: false, hasNameAttr: false, localXmlns: [] }
      }
      localXmlns.push([nsPrefix, attrVal])
    } else {
      const colon = attrName.indexOf(':')
      if (colon > 0) {
        prefixedAttrs.push(attrName.slice(0, colon))
      }
    }
  }

  if (!hasNamespaceBinding(elementPrefix, localXmlns, nsStack)) {
    return { ok: false, hasNameAttr: false, localXmlns: [] }
  }
  for (const prefix of prefixedAttrs) {
    if (!hasNamespaceBinding(prefix, localXmlns, nsStack)) {
      return { ok: false, hasNameAttr: false, localXmlns: [] }
    }
  }
  return { ok: true, hasNameAttr, localXmlns }
}

/**
 * Scan from `start` to the closing `>` of a start tag.
 * Returns index of `>`, `-1` if truncated before `>`, or `-2` on malformed `<`.
 */
function findTagClose(text: string, start: number): number {
  let quote = 0
  for (let i = start; i < text.length; i++) {
    const code = text.charCodeAt(i)
    if (code === 0x3c) return -2
    if (quote !== 0) {
      if (code === quote) quote = 0
    } else if (code === 0x22 || code === 0x27) {
      quote = code
    } else if (code === 0x3e) {
      return i
    }
  }
  return -1
}

/**
 * Scan a `<!DOCTYPE ...>` declaration including optional `[...]` internal subset.
 * Returns index of closing `>`, `-1` if truncated, or `-2` if malformed.
 */
function findDoctypeClose(text: string, start: number): number {
  let quote = 0
  let bracketDepth = 0
  for (let i = start; i < text.length; i++) {
    const code = text.charCodeAt(i)
    if (quote !== 0) {
      if (code === quote) quote = 0
      continue
    }
    if (bracketDepth > 0 && text.startsWith('<!--', i)) {
      const commentEnd = text.indexOf('-->', i + 4)
      if (commentEnd === -1) return -1
      if (!isValidCommentBody(text.slice(i + 4, commentEnd))) return -2
      i = commentEnd + 2
      continue
    }
    if (code === 0x22 || code === 0x27) {
      quote = code
    } else if (code === 0x5b) {
      bracketDepth++
    } else if (code === 0x5d) {
      if (bracketDepth === 0) return -2
      bracketDepth--
    } else if (code === 0x3e && bracketDepth === 0) {
      return i
    }
  }
  return -1
}

function extractValidPiTarget(text: string, contentStart: number, contentEnd: number): string | null {
  let targetEnd = contentStart
  while (targetEnd < contentEnd && !isXmlWhitespace(text.charCodeAt(targetEnd))) targetEnd++
  const target = text.slice(contentStart, targetEnd)
  if (!target || !isXmlNameStartChar(target.charCodeAt(0))) return null
  for (let i = 0; i < target.length; i++) {
    const code = target.charCodeAt(i)
    if (code === 0x3a || (i > 0 && !isXmlNameChar(code))) return null
  }
  return target
}

function validateTrailingMisc(text: string, start: number): boolean {
  const len = text.length
  let i = start
  while (i < len) {
    const code = text.charCodeAt(i)
    if (isXmlWhitespace(code)) {
      i++
      continue
    }
    if (text.startsWith('<!--', i)) {
      const end = text.indexOf('-->', i + 4)
      if (end === -1 || !isValidCommentBody(text.slice(i + 4, end))) return false
      i = end + 3
      continue
    }
    if (text.startsWith('<?', i)) {
      const end = text.indexOf('?>', i + 2)
      if (end === -1) return false
      const target = extractValidPiTarget(text, i + 2, end)
      if (!target || target.toLowerCase() === 'xml') return false
      i = end + 2
      continue
    }
    return false
  }
  return true
}

function validateRootTailClosed(rawXml: string, rootFullTag: string): boolean {
  let end = rawXml.length
  while (end > 0) {
    while (end > 0 && isXmlWhitespace(rawXml.charCodeAt(end - 1))) end--
    if (end >= 7 && rawXml.slice(end - 3, end) === '-->') {
      const open = rawXml.lastIndexOf('<!--', end - 4)
      if (open === -1 || open + 4 > end - 3) return false
      if (!isValidCommentBody(rawXml.slice(open + 4, end - 3))) return false
      end = open
      continue
    }
    if (end >= 4 && rawXml.slice(end - 2, end) === '?>') {
      const open = rawXml.lastIndexOf('<?', end - 3)
      if (open === -1 || open + 2 >= end - 2) return false
      const target = extractValidPiTarget(rawXml, open + 2, end - 2)
      if (!target || target.toLowerCase() === 'xml') return false
      end = open
      continue
    }
    break
  }
  if (end === 0 || rawXml.charCodeAt(end - 1) !== 0x3e) return false
  let p = end - 1
  while (p > 0 && isXmlWhitespace(rawXml.charCodeAt(p - 1))) p--
  const tagStart = p - rootFullTag.length
  if (tagStart < 2) return false
  return (
    rawXml.slice(tagStart - 2, tagStart) === '</' &&
    rawXml.slice(tagStart, p) === rootFullTag
  )
}

function extractSuiteNameFromLargeXmlPrefix(rawXml: string): string | null {
  const head = rawXml.slice(0, FAST_XML_PREFIX_BYTES)
  const len = head.length
  const docStart = head.charCodeAt(0) === 0xfeff ? 1 : 0
  let i = docStart
  let sawRoot = false
  let sawDoctype = false
  let rootFullTag = ''
  let rootClosed = false
  let rootCloseEnd = 0
  let suiteResolved = false
  let suiteName: string | null = null
  let fallbackName: string | null = null
  const stack: { fullTag: string; xmlnsAdded: number }[] = []
  const nsStack: [string, string][] = []

  while (i < len) {
    const lt = head.indexOf('<', i)
    if (lt === -1) {
      if (!validateTextSegment(head.slice(i), stack.length > 0, sawDoctype, true)) {
        return null
      }
      break
    }
    if (lt > i) {
      if (!validateTextSegment(head.slice(i, lt), stack.length > 0, sawDoctype, false)) {
        return null
      }
    }
    if (lt + 1 >= len) break

    const next = head.charCodeAt(lt + 1)
    // Comment: <!-- ... -->
    if (head.startsWith('<!--', lt)) {
      const end = head.indexOf('-->', lt + 4)
      if (end === -1) {
        const visible = head.slice(lt + 4)
        const trimmedTrailingDash = visible.endsWith('-') ? visible.slice(0, -1) : visible
        if (trimmedTrailingDash.includes('--')) return null
        break
      }
      if (!isValidCommentBody(head.slice(lt + 4, end))) return null
      i = end + 3
      continue
    }
    // CDATA: <![CDATA[ ... ]]>
    if (head.startsWith('<![CDATA[', lt)) {
      if (stack.length === 0) return null
      const end = head.indexOf(']]>', lt + 9)
      if (end === -1) break
      i = end + 3
      continue
    }
    // Processing instruction or XML declaration: <? ... ?>
    if (next === 0x3f) {
      const end = head.indexOf('?>', lt + 2)
      if (end === -1) break
      const target = extractValidPiTarget(head, lt + 2, end)
      if (!target) return null
      if (target.toLowerCase() === 'xml') {
        if (target !== 'xml' || lt !== docStart) return null
        if (!parseXmlDocument(`${head.slice(lt, end + 2)}<r/>`)) return null
      }
      i = end + 2
      continue
    }
    // Declaration: only <!DOCTYPE ...> before root is valid
    if (next === 0x21) {
      if (
        sawRoot ||
        sawDoctype ||
        !head.startsWith('<!DOCTYPE', lt) ||
        (lt + 9 < len && !isXmlWhitespace(head.charCodeAt(lt + 9)))
      ) {
        return null
      }
      const end = findDoctypeClose(head, lt + 9)
      if (end === -2) return null
      if (end === -1) break
      sawDoctype = true
      i = end + 1
      continue
    }
    // Closing tag: </tagName>
    if (next === 0x2f) {
      const closeEnd = head.indexOf('>', lt + 2)
      if (closeEnd === -1) break
      let nameEnd = lt + 2
      if (nameEnd >= closeEnd || !isXmlNameStartChar(head.charCodeAt(nameEnd))) return null
      nameEnd++
      while (nameEnd < closeEnd && isXmlNameChar(head.charCodeAt(nameEnd))) nameEnd++
      const closeTag = head.slice(lt + 2, nameEnd)
      if (!isValidQName(closeTag)) return null
      for (let ws = nameEnd; ws < closeEnd; ws++) {
        if (!isXmlWhitespace(head.charCodeAt(ws))) return null
      }
      const top = stack.pop()
      if (!top || top.fullTag !== closeTag) return null
      if (top.xmlnsAdded > 0) nsStack.length -= top.xmlnsAdded
      if (stack.length === 0) {
        rootClosed = true
        rootCloseEnd = closeEnd + 1
      }
      i = closeEnd + 1
      continue
    }

    // Opening or self-closing tag: <tagName ...>
    if (rootClosed) return null
    let nameEnd = lt + 1
    if (!isXmlNameStartChar(head.charCodeAt(nameEnd))) return null
    nameEnd++
    while (nameEnd < len && isXmlNameChar(head.charCodeAt(nameEnd))) nameEnd++
    if (nameEnd >= len) break

    const afterName = head.charCodeAt(nameEnd)
    if (afterName !== 0x3e && afterName !== 0x2f && !isXmlWhitespace(afterName)) {
      return null
    }

    const tagClose = findTagClose(head, nameEnd)
    if (tagClose === -2) return null
    if (tagClose === -1) break

    const fullTag = head.slice(lt + 1, nameEnd)
    if (!isValidQName(fullTag)) return null

    const colon = fullTag.indexOf(':')
    const elementPrefix = colon >= 0 ? fullTag.slice(0, colon) : ''
    const localName = colon >= 0 ? fullTag.slice(colon + 1) : fullTag
    const rawAttrs = head.slice(nameEnd, tagClose)
    const selfClosing = rawAttrs.endsWith('/')
    const attrsBody = selfClosing ? rawAttrs.slice(0, -1) : rawAttrs

    const parsedAttrs = parseAndValidateAttributes(attrsBody, elementPrefix, nsStack, sawDoctype)
    if (!parsedAttrs.ok) return null

    const isRoot = !sawRoot
    if (localName === 'testsuite') {
      if (parsedAttrs.hasNameAttr) {
        const parsed = parseStartTagName(fullTag, attrsBody, nsStack)
        if (!parsed.ok) return null
        if (!suiteResolved && parsed.suiteName) {
          suiteName = parsed.suiteName
          suiteResolved = true
        }
      }
      if (isRoot) suiteResolved = true
    } else if (isRoot && localName === 'testsuites' && parsedAttrs.hasNameAttr) {
      const parsed = parseStartTagName(fullTag, attrsBody, nsStack)
      if (!parsed.ok) return null
      fallbackName = parsed.suiteName
    }

    if (isRoot) {
      sawRoot = true
      rootFullTag = fullTag
    }
    if (selfClosing) {
      if (stack.length === 0) {
        rootClosed = true
        rootCloseEnd = tagClose + 1
      }
    } else {
      for (const binding of parsedAttrs.localXmlns) nsStack.push(binding)
      stack.push({ fullTag, xmlnsAdded: parsedAttrs.localXmlns.length })
    }
    i = tagClose + 1
  }

  if (!sawRoot) return null
  if (rootClosed) {
    if (!validateTrailingMisc(rawXml, rootCloseEnd)) return null
  } else if (!validateRootTailClosed(rawXml, rootFullTag)) {
    return null
  }
  return suiteName ?? fallbackName
}

/**
 * Extract and validate a JUnit suite name from raw XML in the browser.
 *
 * Matches backend extract_suite_name_from_xml precedence:
 *   1. Root <testsuite name="...">
 *   2. First valid <testsuite name="..."> inside <testsuites> (or wrapper)
 *   3. Root <testsuites name="..."> when no <testsuite> carries a valid name
 *
 * Returns null on malformed XML, missing names, or invalid/hostile suite names.
 */
export function extractSuiteNameFromXml(rawXml: string): string | null {
  if (!rawXml || !rawXml.trim()) return null

  if (rawXml.length > FAST_XML_PREFIX_BYTES) {
    return extractSuiteNameFromLargeXmlPrefix(rawXml)
  }

  const root = parseXmlDocument(rawXml)
  if (!root) return null

  if (root.localName === 'testsuite') {
    return validSuiteName(root)
  }

  const suites = root.ownerDocument.getElementsByTagNameNS('*', 'testsuite')
  for (let i = 0; i < suites.length; i++) {
    const name = validSuiteName(suites[i])
    if (name) return name
  }

  if (root.localName === 'testsuites') {
    return validSuiteName(root)
  }

  return null
}
