import { describe, it, expect, beforeEach, vi } from 'vitest'
import { getUsername, setUsername, isLoggedIn, clearTokens, looksUrlEncoded, getIsAdmin, getRole } from '../cookies'

describe('cookies', () => {
  beforeEach(() => {
    // Clear all cookies
    document.cookie.split(';').forEach((c) => {
      const name = c.split('=')[0].trim()
      if (name) document.cookie = `${name}=; max-age=0; path=/`
    })
    // Clear localStorage
    localStorage.clear()
  })

  it.each([
    ['testuser', 'testuser'],
    ['  padded  ', 'padded'],
    ['user@example.com', 'user@example.com'],
    ['user+tag@example.com', 'user+tag@example.com'],
    ['John Doe', 'John Doe'],
  ])('username %j round-trips as %j without double-encoding, marking login state', (raw, expected) => {
    // No cookie at all reads as empty before anything is written.
    expect(getUsername()).toBe('')
    setUsername(raw)
    expect(getUsername()).toBe(expected)
    // Re-writing the read-back value must not mutate/double-encode it.
    setUsername(getUsername())
    expect(getUsername()).toBe(expected)
    expect(isLoggedIn()).toBe(true)
  })

  it.each([
    { raw: '%40', looks: true, rejected: true },
    { raw: 'user%40domain', looks: true, rejected: true },
    { raw: '%25', looks: true, rejected: true },
    { raw: '%2540', looks: true, rejected: true },
    { raw: 'user%40example.com', looks: true, rejected: true },
    { raw: 'user%2540example.com', looks: true, rejected: true },
    { raw: 'hello%25world', looks: true, rejected: true },
    { raw: 'hello', looks: false, rejected: false },
    { raw: 'user@domain.com', looks: false, rejected: false },
    { raw: '', looks: false, rejected: false },
  ])('percent-encoded detection: $raw', ({ raw, looks, rejected }) => {
    expect(looksUrlEncoded(raw)).toBe(looks)
    if (rejected) {
      expect(() => setUsername(raw)).toThrow(/looks URL-encoded/)
    }
  })

  it('isLoggedIn reflects cookie presence', () => {
    expect(isLoggedIn()).toBe(false)
    setUsername('user1')
    expect(isLoggedIn()).toBe(true)
  })

  // --- No tracker token survives in web storage ---

  const TRACKER_KEYS = [
    'rootcoz_github_token',
    'rootcoz_jira_token',
    'rootcoz_jira_email',
    'rootcoz_jira_sa_token',
    'jji_github_token',
    'jji_jira_token',
    'jji_jira_email',
  ]

  it('test_load_scrubs_every_stored_tracker_token', async () => {
    // A browser that upgraded still carries the copy, current and legacy keys.
    for (const key of TRACKER_KEYS) localStorage.setItem(key, 'secret')
    localStorage.setItem('jji_is_admin', 'true')
    localStorage.setItem('jji_role', 'admin')

    // Module load runs the migration + scrub.
    vi.resetModules()
    await import('../cookies')

    for (const key of TRACKER_KEYS) expect(localStorage.getItem(key)).toBeNull()
    // The display hints are still migrated
    expect(getIsAdmin()).toBe(true)
    expect(getRole()).toBe('admin')
  })

  it('clearTokens also removes stored tracker tokens', () => {
    // A sign-out on a browser that still holds a legacy key must drop it too.
    for (const key of TRACKER_KEYS) localStorage.setItem(key, 'secret')
    localStorage.setItem('rootcoz_is_admin', 'true')

    clearTokens()

    for (const key of TRACKER_KEYS) expect(localStorage.getItem(key)).toBeNull()
    expect(localStorage.getItem('rootcoz_is_admin')).toBeNull()
  })
})
