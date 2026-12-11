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

function isXmlWhitespace(code: number): boolean {
  return code === 0x20 || code === 0x09 || code === 0x0a || code === 0x0d
}

function isXmlNCNameStartChar(cp: number): boolean {
  return (
    (cp >= 0x41 && cp <= 0x5a) || // A-Z
    cp === 0x5f || // _
    (cp >= 0x61 && cp <= 0x7a) || // a-z
    (cp >= 0xc0 && cp <= 0xd6) ||
    (cp >= 0xd8 && cp <= 0xf6) ||
    (cp >= 0xf8 && cp <= 0x2ff) ||
    (cp >= 0x370 && cp <= 0x37d) ||
    (cp >= 0x37f && cp <= 0x1fff) ||
    (cp >= 0x200c && cp <= 0x200d) ||
    (cp >= 0x2070 && cp <= 0x218f) ||
    (cp >= 0x2c00 && cp <= 0x2fef) ||
    (cp >= 0x3001 && cp <= 0xd7ff) ||
    (cp >= 0xf900 && cp <= 0xfdcf) ||
    (cp >= 0xfdf0 && cp <= 0xfffd) ||
    (cp >= 0x10000 && cp <= 0xeffff)
  )
}

function isXmlNCNameChar(cp: number): boolean {
  return (
    isXmlNCNameStartChar(cp) ||
    cp === 0x2d || // -
    cp === 0x2e || // .
    (cp >= 0x30 && cp <= 0x39) || // 0-9
    cp === 0xb7 ||
    (cp >= 0x0300 && cp <= 0x036f) ||
    (cp >= 0x203f && cp <= 0x2040)
  )
}

function isValidNCName(name: string): boolean {
  if (!name) return false
  let i = 0
  while (i < name.length) {
    const cp = name.codePointAt(i)
    if (cp === undefined) return false
    if (i === 0 ? !isXmlNCNameStartChar(cp) : !isXmlNCNameChar(cp)) return false
    i += cp > 0xffff ? 2 : 1
  }
  return true
}

function isValidQName(name: string): boolean {
  const colon = name.indexOf(':')
  if (colon === -1) return isValidNCName(name)
  if (name.indexOf(':', colon + 1) !== -1) return false
  return isValidNCName(name.slice(0, colon)) && isValidNCName(name.slice(colon + 1))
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
    const elements = doc.getElementsByTagName('*')
    for (let i = 0; i < elements.length; i++) {
      const el = elements[i]
      if (!isValidQName(el.tagName)) return null
      for (let j = 0; j < el.attributes.length; j++) {
        if (!isValidQName(el.attributes[j].name)) return null
      }
    }
    return root
  } catch {
    return null
  }
}

function extractSuiteNameFromDom(xml: string): string | null {
  const root = parseXmlDocument(xml)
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

function isValidCommentBody(body: string): boolean {
  return !body.includes('--') && !body.endsWith('-')
}

function trimTrailingHighSurrogate(text: string, end: number): number {
  if (end > 0) {
    const code = text.charCodeAt(end - 1)
    if (code >= 0xd800 && code <= 0xdbff) return end - 1
  }
  return end
}

function trimTruncatedEntityTail(text: string, start: number, end: number): number {
  const tail = text.slice(start, end)
  const match = /&(?:#[xX]?[0-9a-fA-F]*|[A-Za-z_:][A-Za-z0-9._:-]*)?$/.exec(tail)
  const trimmed = match ? start + match.index : end
  return trimTrailingHighSurrogate(text, trimmed)
}

function isTruncatedDeclarationOpener(head: string, lt: number): boolean {
  const rem = head.slice(lt)
  return (
    '<!--'.startsWith(rem) ||
    '<![CDATA['.startsWith(rem) ||
    '<!DOCTYPE'.startsWith(rem)
  )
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
    if (bracketDepth > 0 && text.startsWith('<?', i)) {
      const piEnd = text.indexOf('?>', i + 2)
      if (piEnd === -1) return -1
      i = piEnd + 1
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
  return isValidNCName(target) ? target : null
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
  const closePrefix = `</${rootFullTag}`
  let searchFrom = rawXml.length
  for (let attempts = 0; attempts < 16 && searchFrom > 0; attempts++) {
    const idx = rawXml.lastIndexOf(closePrefix, searchFrom - 1)
    if (idx === -1) return false
    let p = idx + closePrefix.length
    while (p < rawXml.length && isXmlWhitespace(rawXml.charCodeAt(p))) p++
    if (p < rawXml.length && rawXml.charCodeAt(p) === 0x3e) {
      if (validateTrailingMisc(rawXml, p + 1)) {
        return true
      }
    }
    searchFrom = idx
  }
  return false
}

function extractSuiteNameFromLargeXmlPrefix(rawXml: string): string | null {
  const head = rawXml.slice(0, FAST_XML_PREFIX_BYTES)
  const len = head.length
  let i = head.charCodeAt(0) === 0xfeff ? 1 : 0
  let sawRoot = false
  let rootFullTag = ''
  let rootClosed = false
  let rootCloseEnd = 0
  let safeEnd = len
  let closeCdataAtSafeEnd = false
  const stack: string[] = []

  while (i < len) {
    const lt = head.indexOf('<', i)
    if (lt === -1) {
      safeEnd = trimTruncatedEntityTail(head, i, len)
      break
    }
    if (lt + 1 >= len) {
      safeEnd = lt
      break
    }

    const next = head.charCodeAt(lt + 1)
    // Comment: <!-- ... -->
    if (head.startsWith('<!--', lt)) {
      const end = head.indexOf('-->', lt + 4)
      if (end === -1) {
        const visible = head.slice(lt + 4)
        const withoutTrailingDash = visible.endsWith('-') ? visible.slice(0, -1) : visible
        if (withoutTrailingDash.includes('--')) return null
        safeEnd = lt
        break
      }
      i = end + 3
      continue
    }
    // CDATA: <![CDATA[ ... ]]>
    if (head.startsWith('<![CDATA[', lt)) {
      if (stack.length === 0) return null
      const end = head.indexOf(']]>', lt + 9)
      if (end === -1) {
        let cdataEnd = len
        while (cdataEnd > lt + 9 && head.charCodeAt(cdataEnd - 1) === 0x5d) cdataEnd--
        safeEnd = trimTrailingHighSurrogate(head, cdataEnd)
        closeCdataAtSafeEnd = true
        break
      }
      i = end + 3
      continue
    }
    // Processing instruction or XML declaration: <? ... ?>
    if (next === 0x3f) {
      const end = head.indexOf('?>', lt + 2)
      if (end === -1) {
        safeEnd = lt
        break
      }
      i = end + 2
      continue
    }
    // Declaration: <!DOCTYPE ...> or split <!-- / <![CDATA[ / <!DOCTYPE opener at prefix end
    if (next === 0x21) {
      if (isTruncatedDeclarationOpener(head, lt)) {
        safeEnd = lt
        break
      }
      if (
        sawRoot ||
        !head.startsWith('<!DOCTYPE', lt) ||
        (lt + 9 < len && !isXmlWhitespace(head.charCodeAt(lt + 9)))
      ) {
        return null
      }
      const end = findDoctypeClose(head, lt + 9)
      if (end === -2) return null
      if (end === -1) {
        safeEnd = lt
        break
      }
      i = end + 1
      continue
    }
    // Closing tag: </tagName>
    if (next === 0x2f) {
      const closeEnd = head.indexOf('>', lt + 2)
      if (closeEnd === -1) {
        safeEnd = lt
        break
      }
      const closeTag = head.slice(lt + 2, closeEnd).replace(/[ \t\r\n]+$/, '')
      const top = stack.pop()
      if (!top || top !== closeTag) return null
      i = closeEnd + 1
      if (stack.length === 0) {
        rootClosed = true
        rootCloseEnd = closeEnd + 1
        break
      }
      continue
    }

    // Opening or self-closing tag: <tagName ...>
    let nameEnd = lt + 1
    while (nameEnd < len) {
      const code = head.charCodeAt(nameEnd)
      if (isXmlWhitespace(code) || code === 0x3e || code === 0x2f || code === 0x3c) break
      nameEnd++
    }
    if (nameEnd === lt + 1) return null
    if (nameEnd >= len) {
      safeEnd = lt
      break
    }

    const tagClose = findTagClose(head, nameEnd)
    if (tagClose === -2) return null
    if (tagClose === -1) {
      safeEnd = lt
      break
    }

    const fullTag = head.slice(lt + 1, nameEnd)
    const selfClosing = head.charCodeAt(tagClose - 1) === 0x2f
    if (!sawRoot) {
      sawRoot = true
      rootFullTag = fullTag
    }
    if (selfClosing) {
      if (stack.length === 0) {
        rootClosed = true
        rootCloseEnd = tagClose + 1
        break
      }
    } else {
      stack.push(fullTag)
    }
    i = tagClose + 1
  }

  if (!sawRoot) return null
  if (rootClosed) {
    if (!validateTrailingMisc(rawXml, rootCloseEnd)) return null
    return extractSuiteNameFromDom(head.slice(0, rootCloseEnd))
  }
  if (!validateRootTailClosed(rawXml, rootFullTag)) return null
  const cdataClose = closeCdataAtSafeEnd ? ']]>' : ''
  const closingTags = stack
    .slice()
    .reverse()
    .map((tag) => `</${tag}>`)
    .join('')
  return extractSuiteNameFromDom(`${head.slice(0, safeEnd)}${cdataClose}${closingTags}`)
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

  return extractSuiteNameFromDom(rawXml)
}
