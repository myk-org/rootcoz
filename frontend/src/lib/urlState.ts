import { useCallback, useEffect, useRef, useState } from 'react'
import type { SetURLSearchParams } from 'react-router-dom'

const POSITIVE_INT_RE = /^[1-9]\d*$/
const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/

export const DEFAULT_MAX_POSITIVE_INT = 100_000
export const DEFAULT_MAX_STRING_LENGTH = 500

export type SearchParamPatch = Record<string, string | null | undefined>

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
  const raw = params.get(key) ?? ''
  return raw.length > maxLength ? raw.slice(0, maxLength) : raw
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
    (prev) => {
      const next = new URLSearchParams(prev)
      for (const [key, value] of Object.entries(patch)) {
        if (value === null || value === undefined || value === '') {
          next.delete(key)
        } else {
          next.set(key, value)
        }
      }
      return next.toString() === prev.toString() ? prev : next
    },
    { replace: options?.replace ?? true },
  )
}

export interface UseUrlTextParamOptions {
  /** Debounce delay in milliseconds before committing typed input to the URL. */
  delay?: number
  /** Maximum accepted length when reading from URL search params. */
  maxLength?: number
  /** Additional keys patched atomically when debounced text commits (e.g. `{ page: null }`). */
  onCommitPatch?: SearchParamPatch
  /** Optional external counter that forces re-syncing local input from URL (e.g. preset apply). */
  syncTrigger?: number
}

export interface UseUrlTextParamResult {
  /** Live input value (updates immediately on every keystroke). */
  inputValue: string
  /** Committed/debounced value (hydrated immediately from URL on mount and Back/Forward). */
  value: string
  /** Update live input value and schedule debounced URL commit. */
  setInputValue: (next: string) => void
  /** Cancel any pending debounce timer without mutating the URL. */
  cancelPending: () => void
  /** Immediately commit `next` (plus optional extra keys) to local state and URL. */
  commitNow: (next: string, extraPatch?: SearchParamPatch) => void
}

/**
 * Synchronize a text search/filter input with a URL query parameter:
 * - Hydrates immediately from `searchParams` on mount
 * - Syncs during render on external URL changes (Back/Forward, presets, links)
 * - Debounces keystroke writes into `patchSearchParams` (`replace: true`)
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
  const onCommitPatchRef = useRef<SearchParamPatch | undefined>(options?.onCommitPatch)
  useEffect(() => {
    onCommitPatchRef.current = options?.onCommitPatch
  }, [options?.onCommitPatch])

  const urlValue = readStringParam(searchParams, key, maxLength)
  const [inputValue, setInputValue] = useState(urlValue)
  const [value, setValue] = useState(urlValue)
  const [prevUrlValue, setPrevUrlValue] = useState(urlValue)
  const [prevSyncTrigger, setPrevSyncTrigger] = useState(syncTrigger)
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  const cancelPending = useCallback(() => {
    if (debounceRef.current !== null) {
      clearTimeout(debounceRef.current)
      debounceRef.current = null
    }
  }, [])

  // Sync external URL changes (Back/Forward, sidebar links, presets) during render
  // so downstream fetch effects never fire once with the previous query.
  if (urlValue !== prevUrlValue || syncTrigger !== prevSyncTrigger) {
    setPrevUrlValue(urlValue)
    setPrevSyncTrigger(syncTrigger)
    setInputValue(urlValue)
    setValue(urlValue)
  }

  // Debounce keystroke changes and commit both local committed value and URL together
  useEffect(() => {
    cancelPending()
    if (inputValue === value) return
    debounceRef.current = setTimeout(() => {
      debounceRef.current = null
      setValue(inputValue)
      patchSearchParams(setSearchParams, {
        ...onCommitPatchRef.current,
        [key]: inputValue || null,
      })
    }, delay)
    return cancelPending
  }, [inputValue, value, delay, key, setSearchParams, cancelPending])

  const commitNow = useCallback(
    (next: string, extraPatch?: SearchParamPatch) => {
      cancelPending()
      setInputValue(next)
      setValue(next)
      patchSearchParams(setSearchParams, {
        ...onCommitPatchRef.current,
        ...extraPatch,
        [key]: next || null,
      })
    },
    [cancelPending, key, setSearchParams],
  )

  return { inputValue, value, setInputValue, cancelPending, commitNow }
}
