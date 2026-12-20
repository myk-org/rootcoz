/** Centralized fetch wrapper for the RootCoz API. */

// -- Failed API call tracking ------------------------------------

interface FailedApiCall {
  status: number
  endpoint: string
  error: string
  timestamp: number
}

const MAX_FAILED_CALLS = 10
const recentFailedCalls: FailedApiCall[] = []

function trackFailedCall(entry: FailedApiCall) {
  if (recentFailedCalls.length >= MAX_FAILED_CALLS) {
    recentFailedCalls.shift()
  }
  recentFailedCalls.push(entry)
}

/** Return a snapshot of the recent failed API calls (status >= 400). */
export function getRecentFailedCalls(): FailedApiCall[] {
  return [...recentFailedCalls]
}

// ----------------------------------------------------------------

class ApiError extends Error {
  status: number
  statusText: string
  body: unknown

  constructor(status: number, statusText: string, body: unknown) {
    super(`API error ${status}: ${statusText}`)
    this.name = 'ApiError'
    this.status = status
    this.statusText = statusText
    this.body = body
  }
}

function mergeHeaders(headers?: HeadersInit): Record<string, string> {
  const entries =
    headers instanceof Headers
      ? Array.from(headers.entries())
      : Array.isArray(headers)
        ? headers
        : Object.entries(headers ?? {})
  const merged: Record<string, string> = {}
  if (!entries.some(([key]) => key.toLowerCase() === 'content-type')) {
    merged['Content-Type'] = 'application/json'
  }
  for (const [key, value] of entries) {
    merged[key] = value
  }
  return merged
}

/** Headers every API call sends, merged with any call-specific ones. */
function requestInit(options?: RequestInit): RequestInit {
  return {
    ...options,
    headers: mergeHeaders(options?.headers),
  }
}

async function throwApiError(res: Response, path: string): Promise<never> {
  let body: unknown
  try {
    const text = await res.text()
    try {
      body = JSON.parse(text)
    } catch {
      body = text
    }
  } catch {
    body = null
  }
  trackFailedCall({
    status: res.status,
    endpoint: path,
    error: typeof body === 'string' ? body : body != null ? JSON.stringify(body) : '',
    timestamp: Date.now(),
  })
  throw new ApiError(res.status, res.statusText, body)
}

function sanitizeDispositionFilename(raw: string): string | null {
  // eslint-disable-next-line no-control-regex
  const cleaned = raw.replace(/[\u0000-\u001f\u007f]/g, '')
  const base = cleaned.split(/[/\\]/).pop()?.trim() ?? ''
  if (!base || base === '.' || base === '..') return null
  return base
}

/** Extract and sanitize the filename from a Content-Disposition header (RFC 6266 / 5987). */
export function parseContentDispositionFilename(header: string | null): string | null {
  if (!header) return null

  const extMatch = /(?:^|;)\s*filename\*\s*=\s*(?:"([^"]*)"|([^;]*))/i.exec(header)
  if (extMatch) {
    const rawExt = (extMatch[1] ?? extMatch[2] ?? '').trim()
    const valueMatch = /^[^']*'[^']*'(.*)$/.exec(rawExt)
    if (valueMatch) {
      try {
        const sanitized = sanitizeDispositionFilename(decodeURIComponent(valueMatch[1]))
        if (sanitized) return sanitized
      } catch {
        // Malformed percent-encoding — fall through to plain filename= parameter.
      }
    }
  }

  const plainMatch = /(?:^|;)\s*filename\s*=\s*(?:"((?:\\.|[^"\\])*)"|([^;]*))/i.exec(header)
  if (!plainMatch) return null
  const rawPlain =
    plainMatch[1] !== undefined
      ? plainMatch[1].replace(/\\(["\\])/g, '$1')
      : (plainMatch[2] ?? '')
  return sanitizeDispositionFilename(rawPlain)
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const res = await fetch(path, requestInit(options))

  if (!res.ok) await throwApiError(res, path)

  // 204 No Content — intentional cast; callers (e.g. api.delete) do not use the return value.
  if (res.status === 204) return undefined as T

  return res.json()
}

const requestWithJsonBody = <T>(
  method: 'POST' | 'PUT' | 'DELETE',
  path: string,
  body?: unknown,
  options?: RequestInit,
) =>
  request<T>(path, {
    ...options,
    method,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  })

/** Result of POST /api/admin/settings/test/{integration} — always HTTP 200. */
export interface TestIntegrationResult {
  ok: boolean
  message: string
  details?: Record<string, unknown>
}

export type CustomActionTokenType = 'jira' | 'github' | 'gitlab'

export interface CustomActionInputField {
  name: string
  label: string
  type: 'text' | 'select' | 'checkbox' | 'password'
  required: boolean
  default: string | boolean | null
  placeholder: string
  description: string
  options: string[]
}

export interface CustomAction {
  id: string
  label: string
  description: string
  scope: 'job' | 'failure'
  min_role: 'reviewer' | 'operator' | 'admin'
  confirm: string
  inputs: CustomActionInputField[]
  url: string
  timeout: number
  forward_caller_tokens: CustomActionTokenType[]
}

export interface CustomActionLink {
  id: number
  action_id: string
  action_label: string
  label: string
  url: string
  created_by: string
  created_at: string
}

export interface JobCustomActionsResponse {
  job_id: string
  job_actions: CustomAction[]
  failure_actions: Record<string, CustomAction[]>
  links: {
    job: CustomActionLink[]
    failures: Record<string, CustomActionLink[]>
  }
}

export interface CustomActionExecuteRequest {
  inputs?: Record<string, string | boolean>
  test_name?: string
  child_job_name?: string
  child_build_number?: number
}

export interface CustomActionExecuteResponse {
  ok: boolean
  action_id: string
  message: string
  links: CustomActionLink[]
}

export const api = {
  get: <T>(path: string, options?: RequestInit) => request<T>(path, options),

  /**
   * Status-only GET through the same fetch path. It reports the HTTP status
   * instead of throwing on it, so a session probe can tell a 401 from a 200.
   * A network failure still rejects — that is not proof of anything.
   */
  status: async (path: string): Promise<number> => {
    const res = await fetch(path, requestInit({ credentials: 'include' }))
    return res.status
  },

  /** GET returning raw text (e.g. JSONL transcript downloads). */
  getText: async (path: string): Promise<string> => {
    const res = await fetch(path)
    if (!res.ok) await throwApiError(res, path)
    return res.text()
  },

  /** GET returning a binary Blob plus any sanitized Content-Disposition filename. */
  getBlob: async (
    path: string,
    signal?: AbortSignal,
  ): Promise<{ blob: Blob; filename: string | null }> => {
    const res = await fetch(path, { credentials: 'include', signal })
    if (!res.ok) await throwApiError(res, path)
    const blob = await res.blob()
    const filename = parseContentDispositionFilename(res.headers.get('content-disposition'))
    return { blob, filename }
  },

  post: <T>(path: string, body?: unknown, options?: RequestInit) =>
    requestWithJsonBody<T>('POST', path, body, options),

  put: <T>(path: string, body?: unknown) =>
    requestWithJsonBody<T>('PUT', path, body),

  /** Promote a setting's current env value into the DB (POST /api/admin/settings/{key}/persist). */
  persistSetting: (key: string) =>
    requestWithJsonBody<{ key: string; source: string }>(
      'POST',
      `/api/admin/settings/${encodeURIComponent(key)}/persist`,
    ),

  /** Test an integration connection with the currently saved settings. */
  testIntegration: (integration: string) =>
    requestWithJsonBody<TestIntegrationResult>(
      'POST',
      `/api/admin/settings/test/${encodeURIComponent(integration)}`,
    ),

  /** Test the caller's own SAVED tracker tokens — the server reads its row, never a body. */
  testUserTokens: (integration: string) =>
    requestWithJsonBody<TestIntegrationResult>(
      'POST',
      `/api/user/tokens/test/${encodeURIComponent(integration)}`,
    ),

  /** List matching custom HTTP actions and attached links for a job. */
  getJobCustomActions: (jobId: string) =>
    request<JobCustomActionsResponse>(`/api/results/${encodeURIComponent(jobId)}/actions`),

  /** Execute an admin-defined custom HTTP action against a job or failure. */
  executeJobCustomAction: (
    jobId: string,
    actionId: string,
    body: CustomActionExecuteRequest = {},
  ) =>
    requestWithJsonBody<CustomActionExecuteResponse>(
      'POST',
      `/api/results/${encodeURIComponent(jobId)}/actions/${encodeURIComponent(actionId)}`,
      body,
    ),

  delete: <T>(path: string, body?: unknown, options?: RequestInit) =>
    requestWithJsonBody<T>('DELETE', path, body, options),
}


/** 404: user not yet in DB; 401: cookie not set yet — both expected during first registration */
export function isExpectedTokenSyncError(err: unknown): boolean {
  return err instanceof ApiError && (err.status === 404 || err.status === 401)
}

/** The individual `detail` messages of an ApiError's body, `Value error, ` stripped.
 *
 *  FastAPI answers a string, or for a request-validation failure a list of
 *  `{loc, msg, type}` objects — whose `msg` carries Pydantic's `Value error, `
 *  prefix when the field validator raised. Kept per entry, so a caller can match
 *  one message and a `;` inside it survives. */
export function apiDetailMessages(err: unknown): string[] {
  if (!(err instanceof ApiError)) return []
  const detail = (err.body as { detail?: unknown } | null)?.detail
  const raw =
    typeof detail === 'string'
      ? [detail]
      : Array.isArray(detail)
        ? detail.map((entry) => (typeof entry?.msg === 'string' ? entry.msg : ''))
        : []
  return raw.map((message) => message.replace(/^Value error, /, '')).filter(Boolean)
}

/** Extract the human-readable `detail` from an ApiError's body, if present. Messages are joined for the user. */
export function extractApiDetail(err: unknown): string | null {
  const messages = apiDetailMessages(err)
  return messages.length > 0 ? messages.join('; ') : null
}

export { ApiError }
