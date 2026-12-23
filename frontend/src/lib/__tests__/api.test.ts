import { describe, it, expect, vi, beforeEach } from 'vitest'
import { api, ApiError, getRecentFailedCalls, parseContentDispositionFilename } from '../api'

describe('api', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
  })

  it('returns parsed JSON on success', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ status: 'ok' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )
    const result = await api.get<{ status: string }>('/test')
    expect(result.status).toBe('ok')
  })

  it('throws ApiError on non-ok response', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ detail: 'not found' }), {
        status: 404,
        statusText: 'Not Found',
        headers: { 'Content-Type': 'application/json' },
      }),
    )
    await expect(api.get('/missing')).rejects.toThrow(ApiError)
  })

  it('returns undefined for 204 No Content', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(null, { status: 204 }),
    )
    const result = await api.delete('/item')
    expect(result).toBeUndefined()
  })

  it('delete forwards If-Match without a JSON body', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ deleted: 1 }), { status: 200 }),
    )
    await api.delete('/api/chat/job', undefined, { headers: { 'If-Match': 'opaque-version' } })
    const [, options] = fetchSpy.mock.calls[0]
    expect(options?.method).toBe('DELETE')
    expect(options?.body).toBeUndefined()
    expect(options?.headers).toEqual({ 'Content-Type': 'application/json', 'If-Match': 'opaque-version' })
  })

  it('post sends JSON body and forwards the abort signal to fetch', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ id: 1 }), {
        status: 201,
        headers: { 'Content-Type': 'application/json' },
      }),
    )
    const controller = new AbortController()
    await api.post('/create', { name: 'test' }, { signal: controller.signal })
    const [, options] = fetchSpy.mock.calls[0]
    expect(options?.method).toBe('POST')
    expect(options?.body).toBe(JSON.stringify({ name: 'test' }))
    expect(options?.signal).toBe(controller.signal)
  })

  it.each<{
    label: string
    headers: HeadersInit
    expected: Record<string, string>
  }>([
    {
      label: 'Headers instance with default Content-Type',
      headers: new Headers({ 'X-Request-Id': 'req-1' }),
      expected: { 'Content-Type': 'application/json', 'x-request-id': 'req-1' },
    },
    {
      label: 'Headers instance overriding Content-Type',
      headers: new Headers({ 'X-Request-Id': 'req-2', 'Content-Type': 'text/plain' }),
      expected: { 'content-type': 'text/plain', 'x-request-id': 'req-2' },
    },
    {
      label: 'tuple array with default Content-Type',
      headers: [['X-Request-Id', 'req-3']],
      expected: { 'Content-Type': 'application/json', 'X-Request-Id': 'req-3' },
    },
    {
      label: 'tuple array with lowercase content-type override',
      headers: [
        ['X-Request-Id', 'req-4'],
        ['content-type', 'text/plain'],
      ],
      expected: { 'X-Request-Id': 'req-4', 'content-type': 'text/plain' },
    },
    {
      label: 'plain object with default Content-Type',
      headers: { 'X-Request-Id': 'req-5' },
      expected: { 'Content-Type': 'application/json', 'X-Request-Id': 'req-5' },
    },
    {
      label: 'plain object with lowercase content-type override',
      headers: { 'X-Request-Id': 'req-6', 'content-type': 'text/plain' },
      expected: { 'X-Request-Id': 'req-6', 'content-type': 'text/plain' },
    },
  ])('post preserves custom headers from $label', async ({ headers, expected }) => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ ok: true }), { status: 200 }),
    )
    await api.post('/submit', { name: 'test' }, { headers })
    const [, options] = fetchSpy.mock.calls[0]
    expect(options?.headers).toEqual(expected)
  })

  it('tracks failed API calls (status >= 400)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ detail: 'bad request' }), {
        status: 400,
        statusText: 'Bad Request',
        headers: { 'Content-Type': 'application/json' },
      }),
    )
    const beforeCount = getRecentFailedCalls().length
    await expect(api.get('/bad-endpoint')).rejects.toThrow(ApiError)
    const after = getRecentFailedCalls()
    expect(after.length).toBe(beforeCount + 1)
    const last = after[after.length - 1]
    expect(last.status).toBe(400)
    expect(last.endpoint).toBe('/bad-endpoint')
    expect(last.timestamp).toBeGreaterThan(0)
  })

  it('getRecentFailedCalls returns a copy', () => {
    const a = getRecentFailedCalls()
    const b = getRecentFailedCalls()
    expect(a).not.toBe(b)
    expect(a).toEqual(b)
  })

  it.each<{
    label: string
    header: string | null
    expected: string | null
  }>([
    {
      label: 'quoted filename',
      header: 'attachment; filename="rootcoz-results-20261215T000000Z.db.gz"',
      expected: 'rootcoz-results-20261215T000000Z.db.gz',
    },
    {
      label: 'unquoted filename',
      header: 'attachment; filename=backup.db.gz',
      expected: 'backup.db.gz',
    },
    {
      label: 'RFC 5987 filename*',
      header: "attachment; filename*=UTF-8''backup%20file.db.gz",
      expected: 'backup file.db.gz',
    },
    {
      label: 'malformed percent-encoding falls back to plain filename',
      header: 'attachment; filename*=UTF-8\'\'%E0%A4%A; filename="fallback.db.gz"',
      expected: 'fallback.db.gz',
    },
    {
      label: 'malformed percent-encoding without fallback returns null',
      header: "attachment; filename*=UTF-8''%E0%A4%A",
      expected: null,
    },
    {
      label: 'strips POSIX path-traversal segments',
      header: 'attachment; filename="../../evil/name.db.gz"',
      expected: 'name.db.gz',
    },
    {
      label: 'strips Windows backslash path segments',
      header: 'attachment; filename="C:\\\\evil\\\\name.db.gz"',
      expected: 'name.db.gz',
    },
    {
      label: 'strips ASCII control characters',
      header: "attachment; filename*=UTF-8''bad%00name%0d%0a.db.gz",
      expected: 'badname.db.gz',
    },
    {
      label: 'all-control-character filename returns null',
      header: "attachment; filename*=UTF-8''%00%0d%0a%1f%7f",
      expected: null,
    },
    { label: 'null header', header: null, expected: null },
    { label: 'empty header', header: '', expected: null },
    { label: 'missing filename parameter', header: 'attachment', expected: null },
    { label: 'empty filename value', header: 'attachment; filename=""', expected: null },
    { label: 'single dot filename', header: 'attachment; filename="."', expected: null },
    { label: 'parent directory filename', header: 'attachment; filename=".."', expected: null },
  ])('parseContentDispositionFilename: $label', ({ header, expected }) => {
    expect(parseContentDispositionFilename(header)).toBe(expected)
  })

  it.each<{
    label: string
    headers: Record<string, string>
    withSignal: boolean
    expectedFilename: string | null
    expectedType: string
  }>([
    {
      label: 'parses Content-Disposition filename, preserves Content-Type, and forwards AbortSignal',
      headers: {
        'Content-Type': 'application/gzip',
        'Content-Disposition': 'attachment; filename="rootcoz-results-20261215T000000Z.db.gz"',
      },
      withSignal: true,
      expectedFilename: 'rootcoz-results-20261215T000000Z.db.gz',
      expectedType: 'application/gzip',
    },
    {
      label: 'trims whitespace-padded Content-Type and returns null filename when Content-Disposition is absent',
      headers: { 'Content-Type': '  application/gzip  ' },
      withSignal: false,
      expectedFilename: null,
      expectedType: 'application/gzip',
    },
    {
      label: 'falls back to application/octet-stream when Content-Type header is absent',
      headers: {},
      withSignal: false,
      expectedFilename: null,
      expectedType: 'application/octet-stream',
    },
    {
      label: 'falls back to application/octet-stream when Content-Type header is empty',
      headers: { 'Content-Type': '' },
      withSignal: false,
      expectedFilename: null,
      expectedType: 'application/octet-stream',
    },
    {
      label: 'falls back to application/octet-stream when Content-Type header is whitespace-only',
      headers: { 'Content-Type': '   ' },
      withSignal: false,
      expectedFilename: null,
      expectedType: 'application/octet-stream',
    },
  ])('getBlob $label', async ({ headers, withSignal, expectedFilename, expectedType }) => {
    const gzipBytes = new Uint8Array([0x1f, 0x8b, 0x08, 0x00, 0xde, 0xad, 0xbe, 0xef])
    const res = new Response(gzipBytes, { status: 200, headers })
    const blobSpy = vi.spyOn(res, 'blob')
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(res)
    const controller = withSignal ? new AbortController() : undefined

    const result = await api.getBlob('/api/admin/db-backup', controller?.signal)

    expect(fetchSpy).toHaveBeenCalledWith('/api/admin/db-backup', {
      credentials: 'include',
      signal: controller?.signal,
    })
    expect(blobSpy).not.toHaveBeenCalled()
    expect(result.filename).toBe(expectedFilename)
    expect(result.blob.type).toBe(expectedType)
    expect(result.blob.size).toBe(gzipBytes.byteLength)
    expect(new Uint8Array(await result.blob.arrayBuffer())).toEqual(gzipBytes)
  })

  it('getBlob propagates AbortError when aborted while reading response body', async () => {
    const controller = new AbortController()
    const abortErr = new DOMException('The operation was aborted.', 'AbortError')
    const res = new Response(new Uint8Array([0x1f, 0x8b]), {
      status: 200,
      headers: { 'Content-Type': 'application/gzip' },
    })
    const blobSpy = vi.spyOn(res, 'blob')
    vi.spyOn(res, 'arrayBuffer').mockImplementation(() => {
      controller.abort()
      return Promise.reject(abortErr)
    })
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(res)

    await expect(api.getBlob('/api/admin/db-backup', controller.signal)).rejects.toThrow(abortErr)
    expect(fetchSpy).toHaveBeenCalledWith('/api/admin/db-backup', {
      credentials: 'include',
      signal: controller.signal,
    })
    expect(blobSpy).not.toHaveBeenCalled()
  })

  it.each<{
    label: string
    status: number
    statusText: string
    body: string
    headers: Record<string, string>
    expectedBody: unknown
  }>([
    {
      label: '409 Conflict with JSON detail',
      status: 409,
      statusText: 'Conflict',
      body: JSON.stringify({ detail: 'Backup already in progress' }),
      headers: { 'Content-Type': 'application/json' },
      expectedBody: { detail: 'Backup already in progress' },
    },
    {
      label: '507 Insufficient Storage with plain text',
      status: 507,
      statusText: 'Insufficient Storage',
      body: 'No space left on device',
      headers: { 'Content-Type': 'text/plain' },
      expectedBody: 'No space left on device',
    },
  ])('getBlob throws ApiError on $label', async ({ status, statusText, body, headers, expectedBody }) => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(body, { status, statusText, headers }),
    )

    let caught: unknown
    try {
      await api.getBlob('/api/admin/db-backup')
    } catch (err) {
      caught = err
    }

    expect(caught).toBeInstanceOf(ApiError)
    const apiErr = caught as ApiError
    expect(apiErr.status).toBe(status)
    expect(apiErr.body).toEqual(expectedBody)
  })

  it.each([
    { label: 'admin github test', invoke: () => api.testIntegration('github'), expectedUrl: '/api/admin/settings/test/github' },
    { label: 'admin gitlab test', invoke: () => api.testIntegration('gitlab'), expectedUrl: '/api/admin/settings/test/gitlab' },
    { label: 'user gitlab token test', invoke: () => api.testUserTokens('gitlab'), expectedUrl: '/api/user/tokens/test/gitlab' },
  ])('POSTs $expectedUrl for $label without a JSON body', async ({ invoke, expectedUrl }) => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ ok: true, message: 'ok' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )

    const result = await invoke()

    expect(result).toEqual({ ok: true, message: 'ok' })
    const [url, options] = fetchSpy.mock.calls[0]
    expect(url).toBe(expectedUrl)
    expect(options?.method).toBe('POST')
    expect(options?.body).toBeUndefined()
  })
})
