import { useCallback, useEffect, useRef, useState } from 'react'
import {
  useLocation,
  useNavigate,
  useNavigationType,
  type SetURLSearchParams,
} from 'react-router-dom'

const POSITIVE_INT_RE = /^[1-9]\d*$/
const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/

export const DEFAULT_MAX_POSITIVE_INT = 100_000
export const DEFAULT_MAX_STRING_LENGTH = 500

export type SearchParamPatch = Record<string, string | null | undefined>

function boundString(raw: string, maxLength: number): string {
  if (raw.length <= maxLength) return raw
  // Slice by Unicode code points so surrogate pairs (e.g. emoji) are never
  // split into lone surrogates that URLSearchParams turns into U+FFFD.
  const codePoints = Array.from(raw)
  return codePoints.length <= maxLength ? raw : codePoints.slice(0, maxLength).join('')
}

/**
 * Read a string enum value from URL search params, falling back when absent or
 * outside the explicit allowlist.
 */
export function readEnumParam<T extends string>(
  params: URLSearchParams,
  key: string,
  allowed: readonly T[],
  fallback: T,
): T {
  const raw = params.get(key)
  return raw !== null && allowed.includes(raw as T) ? (raw as T) : fallback
}

/**
 * Read a positive integer from URL search params with strict decimal syntax,
 * safe-integer check, and upper bound so tampered values (e.g. `1e+24`,
 * `999999999999999999999999`, `0`, `-1`) fall back cleanly to `fallback`.
 */
export function readPositiveIntParam(
  params: URLSearchParams,
  key: string,
  fallback: number,
  max = DEFAULT_MAX_POSITIVE_INT,
): number {
  const raw = params.get(key)
  if (raw === null || !POSITIVE_INT_RE.test(raw)) return fallback
  const n = Number(raw)
  return Number.isSafeInteger(n) && n >= 1 && n <= max ? n : fallback
}

/**
 * Read a YYYY-MM-DD calendar date from URL search params, verifying both format
 * and real calendar round-trip (rejecting `2025-99-99`, `2025-02-30`, etc.).
 */
export function readDateParam(params: URLSearchParams, key: string): string {
  const raw = params.get(key)
  if (raw === null || !ISO_DATE_RE.test(raw)) return ''
  const [year, month, day] = raw.split('-').map(Number)
  const dt = new Date(Date.UTC(year, month - 1, day))
  if (
    dt.getUTCFullYear() !== year ||
    dt.getUTCMonth() !== month - 1 ||
    dt.getUTCDate() !== day
  ) {
    return ''
  }
  return raw
}

/**
 * Read a boolean from URL search params (`1`/`true` → true, `0`/`false` → false),
 * falling back for absent or unrecognized values.
 */
export function readBoolParam(
  params: URLSearchParams,
  key: string,
  fallback: boolean,
): boolean {
  const raw = params.get(key)
  if (raw === '1' || raw === 'true') return true
  if (raw === '0' || raw === 'false') return false
  return fallback
}

/**
 * Read a bounded string value from URL search params (never throws).
 */
export function readStringParam(
  params: URLSearchParams,
  key: string,
  maxLength = DEFAULT_MAX_STRING_LENGTH,
): string {
  return boundString(params.get(key) ?? '', maxLength)
}

/**
 * Apply a partial key patch to `URLSearchParams`, deleting keys mapped to
 * `null`, `undefined`, or `''` while preserving all unrelated keys.
 * Returns `prev` unchanged when the serialized query is identical.
 */
export function applySearchParamPatch(
  prev: URLSearchParams,
  patch: SearchParamPatch,
): URLSearchParams {
  const next = new URLSearchParams(prev)
  for (const [key, value] of Object.entries(patch)) {
    if (value === null || value === undefined || value === '') {
      next.delete(key)
    } else {
      next.set(key, value)
    }
  }
  return next.toString() === prev.toString() ? prev : next
}

/**
 * Atomically update a subset of URL search params (`replace: true` by default),
 * deleting keys patched to `null`, `undefined`, or `''`, while preserving all
 * unrelated params (`?session=`, `?highlight=`, etc.).
 */
export function patchSearchParams(
  setSearchParams: SetURLSearchParams,
  patch: SearchParamPatch,
  options?: { replace?: boolean },
): void {
  setSearchParams(
    (prev) => applySearchParamPatch(prev, patch),
    { replace: options?.replace ?? true },
  )
}

/**
 * Build a search-param patch for `date_from` / `date_to` (omitting empty values),
 * optionally merged with companion updates (e.g. `{ page: null }`).
 */
export function dateRangePatch(
  from: string,
  to: string,
  extra?: SearchParamPatch,
): SearchParamPatch {
  return {
    ...extra,
    date_from: from || null,
    date_to: to || null,
  }
}

/**
 * Shared 1-indexed URL `?page=` reader + writer that omits the default page 1.
 */
export function usePageParam(
  searchParams: URLSearchParams,
  setSearchParams: SetURLSearchParams,
): [number, (nextPage: number) => void] {
  const page = readPositiveIntParam(searchParams, 'page', 1)
  const setPage = useCallback(
    (nextPage: number) => {
      patchSearchParams(setSearchParams, {
        page: nextPage <= 1 ? null : String(nextPage),
      })
    },
    [setSearchParams],
  )
  return [page, setPage]
}

export interface UseClampPageOptions {
  page: number
  totalPages: number
  loading: boolean
  error: string | null
  /** Key uniquely identifying the current request's filters, page size, and page. */
  currentPageKey: string
  /** Key of the last completed fetch (cleared when a new fetch starts). */
  fetchedPageKey: string
  setPage: (nextPage: number) => void
}

/**
 * Shared stale-page reconciliation hook for URL-paginated pages.
 * Only clamps once a fresh response for `currentPageKey` has completed with no
 * error, preventing initial-load or Back/Forward races from wiping valid links.
 */
export function useClampPage({
  page,
  totalPages,
  loading,
  error,
  currentPageKey,
  fetchedPageKey,
  setPage,
}: UseClampPageOptions): void {
  useEffect(() => {
    if (!loading && !error && fetchedPageKey === currentPageKey && page > totalPages) {
      setPage(totalPages)
    }
  }, [loading, error, fetchedPageKey, currentPageKey, page, totalPages, setPage])
}

/**
 * Search-param patcher that preserves `location.hash` (needed on pages such as
 * LogsPage where client-only filter text lives in the URL fragment so it never
 * reaches server HTTP access logs).
 */
export function usePatchSearchParams(): (
  patch: SearchParamPatch,
  options?: { replace?: boolean },
) => void {
  const location = useLocation()
  const navigate = useNavigate()
  return useCallback(
    (patch: SearchParamPatch, options?: { replace?: boolean }) => {
      const prev = new URLSearchParams(location.search)
      const next = applySearchParamPatch(prev, patch)
      if (next === prev) return
      const nextSearch = next.toString()
      navigate(
        {
          pathname: location.pathname,
          search: nextSearch ? `?${nextSearch}` : '',
          hash: location.hash,
        },
        { replace: options?.replace ?? true },
      )
    },
    [location.pathname, location.search, location.hash, navigate],
  )
}

export interface UseUrlTextParamOptions {
  /** Debounce delay in milliseconds before committing typed input to the URL. */
  delay?: number
  /** Maximum accepted length when reading and writing the URL param. */
  maxLength?: number
  /** Additional keys patched atomically when debounced text commits (e.g. `{ page: null }`). */
  onCommitPatch?: SearchParamPatch
  /** Optional external counter that forces re-syncing local input from URL (e.g. preset apply). */
  syncTrigger?: number
  /**
   * Where to store the text parameter:
   * - `'search'` (default): URL query string (`?key=...`)
   * - `'hash'`: URL fragment (`#key=...`), never transmitted to the server or HTTP access logs
   */
  target?: 'search' | 'hash'
}

export interface UseUrlTextParamResult {
  /** Live input value (updates immediately on every keystroke, bounded to `maxLength`). */
  inputValue: string
  /** Committed value directly from the URL (always atomic with companion URL params). */
  value: string
  /** Update live input value and schedule debounced URL commit. */
  setInputValue: (next: string) => void
  /** Cancel any pending debounce timer without mutating the URL. */
  cancelPending: () => void
  /** Immediately commit `next` (plus optional extra keys) to the URL. */
  commitNow: (next: string, extraPatch?: SearchParamPatch) => void
}

/**
 * Synchronize a text search/filter input with a URL parameter:
 * - Hydrates immediately from URL on mount
 * - Uses the URL value directly as the committed `value` so companion params
 *   (e.g. `page: null`, `classification`) commit in the exact same router render
 * - Discards pending drafts on Back/Forward (`POP`) or link (`PUSH`) navigations
 * - Bounds both input and written URL values to `maxLength`
 */
export function useUrlTextParam(
  searchParams: URLSearchParams,
  setSearchParams: SetURLSearchParams,
  key: string,
  options?: UseUrlTextParamOptions,
): UseUrlTextParamResult {
  const delay = options?.delay ?? 300
  const maxLength = options?.maxLength ?? DEFAULT_MAX_STRING_LENGTH
  const syncTrigger = options?.syncTrigger ?? 0
  const target = options?.target ?? 'search'
  const location = useLocation()
  const navigate = useNavigate()
  const navigationType = useNavigationType()

  const onCommitPatchRef = useRef<SearchParamPatch | undefined>(options?.onCommitPatch)
  useEffect(() => {
    onCommitPatchRef.current = options?.onCommitPatch
  }, [options?.onCommitPatch])

  const hashParams = target === 'hash'
    ? new URLSearchParams(location.hash.startsWith('#') ? location.hash.slice(1) : location.hash)
    : null
  const urlValue = target === 'hash'
    ? readStringParam(hashParams!, key, maxLength)
    : readStringParam(searchParams, key, maxLength)

  const [inputValue, setRawInputValue] = useState(urlValue)
  const [prevUrlValue, setPrevUrlValue] = useState(urlValue)
  const [prevSyncTrigger, setPrevSyncTrigger] = useState(syncTrigger)
  const [prevLocationKey, setPrevLocationKey] = useState(location.key)
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  const cancelPending = useCallback(() => {
    if (debounceRef.current !== null) {
      clearTimeout(debounceRef.current)
      debounceRef.current = null
    }
  }, [])

  // Sync draft from URL on external value change, explicit syncTrigger, or any
  // POP/PUSH history navigation (discarding abandoned drafts on Back/Forward even
  // when the restored history entry has the same text value).
  if (
    urlValue !== prevUrlValue ||
    syncTrigger !== prevSyncTrigger ||
    (location.key !== prevLocationKey && navigationType !== 'REPLACE')
  ) {
    setPrevUrlValue(urlValue)
    setPrevSyncTrigger(syncTrigger)
    setPrevLocationKey(location.key)
    setRawInputValue(urlValue)
  } else if (location.key !== prevLocationKey) {
    setPrevLocationKey(location.key)
  }

  const writeUrlValue = useCallback(
    (bounded: string, extraPatch?: SearchParamPatch) => {
      if (target === 'hash') {
        const prevHash = new URLSearchParams(
          location.hash.startsWith('#') ? location.hash.slice(1) : location.hash,
        )
        const nextHash = applySearchParamPatch(prevHash, {
          ...onCommitPatchRef.current,
          ...extraPatch,
          [key]: bounded || null,
        })
        if (nextHash === prevHash) return
        const hashStr = nextHash.toString()
        navigate(
          {
            pathname: location.pathname,
            search: location.search,
            hash: hashStr ? `#${hashStr}` : '',
          },
          { replace: true },
        )
        return
      }
      patchSearchParams(setSearchParams, {
        ...onCommitPatchRef.current,
        ...extraPatch,
        [key]: bounded || null,
      })
    },
    [target, location.pathname, location.search, location.hash, navigate, setSearchParams, key],
  )

  const setInputValue = useCallback(
    (next: string) => {
      setRawInputValue(boundString(next, maxLength))
    },
    [maxLength],
  )

  // Debounce keystroke changes and write bounded value to the URL
  useEffect(() => {
    cancelPending()
    const bounded = boundString(inputValue, maxLength)
    if (bounded === urlValue) return
    debounceRef.current = setTimeout(() => {
      debounceRef.current = null
      writeUrlValue(bounded)
    }, delay)
    return cancelPending
  }, [inputValue, urlValue, maxLength, delay, cancelPending, writeUrlValue])

  const commitNow = useCallback(
    (next: string, extraPatch?: SearchParamPatch) => {
      cancelPending()
      const bounded = boundString(next, maxLength)
      setRawInputValue(bounded)
      writeUrlValue(bounded, extraPatch)
    },
    [cancelPending, maxLength, writeUrlValue],
  )

  return { inputValue, value: urlValue, setInputValue, cancelPending, commitNow }
}
