import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { WhatsNewDialog } from '../WhatsNewDialog'

const LS_SEEN_KEY = 'rootcoz_last_seen_changelog_version'
const LS_UPDATE_KEY = 'rootcoz_last_dismissed_update'
const LS_BASELINE_KEY = 'rootcoz_last_server_version'

const mockBody = '### Bug Fixes\n- **SQLite concurrent access** — Enable WAL mode (#12)\n- **Dark theme scrollbars** — Add global scrollbar CSS (#13)'

/** Release payload for a server running the latest version */
const upToDateRelease = {
  version: '4.0.1',
  name: 'v4.0.1',
  body: mockBody,
  published_at: '2026-05-04T19:57:51Z',
  html_url: 'https://github.com/myk-org/rootcoz/releases/tag/v4.0.1',
  server_version: '4.0.1',
  update_available: false,
  running_latest: true,
}

/** Release payload for a server running an older version */
const updateAvailableRelease = {
  ...upToDateRelease,
  server_version: '3.9.0',
  update_available: true,
  running_latest: false,
}

vi.mock('@/lib/api', () => ({
  api: {
    get: vi.fn(),
  },
}))

import { api } from '@/lib/api'

const mockApiGet = api.get as unknown as ReturnType<typeof vi.fn>

describe('WhatsNewDialog', () => {
  beforeEach(() => {
    localStorage.clear()
    vi.clearAllMocks()
    mockApiGet.mockResolvedValue(upToDateRelease)
  })

  it('opens with the release entry list and the full-notes link when nothing was seen yet', async () => {
    render(<WhatsNewDialog />)
    await waitFor(() => {
      expect(screen.getByText("What's New")).toBeInTheDocument()
    })
    expect(screen.queryByText('Update available')).not.toBeInTheDocument()
    // Parsed entries from the release body
    expect(screen.getByText('SQLite concurrent access')).toBeInTheDocument()
    expect(screen.getByText('Dark theme scrollbars')).toBeInTheDocument()
    // Link to the full release notes opens safely in a new tab
    const fullNotesLink = screen.getByText('View full release notes →')
    expect(fullNotesLink).toHaveAttribute('href', upToDateRelease.html_url)
    expect(fullNotesLink).toHaveAttribute('target', '_blank')
    expect(fullNotesLink.getAttribute('rel')).toContain('noopener')
  })

  it.each([
    {
      name: "an unseen running version",
      payload: () => upToDateRelease,
      shows: true,
      text: "What's New",
    },
    {
      name: "a version that was already seen",
      payload: () => upToDateRelease,
      seen: '4.0.1',
      shows: false,
    },
    {
      name: "a new version even if a previous version was dismissed",
      payload: () => upToDateRelease,
      seen: '3.2.0',
      shows: true,
      text: "What's New",
    },
    {
      // The backend decides equivalence via running_latest — the dialog
      // must not string-compare versions
      name: "equivalent version spellings (4.0.1 release, 4.0.1.0 server)",
      payload: () => ({ ...upToDateRelease, server_version: '4.0.1.0' }),
      shows: true,
      text: "What's New",
    },
    {
      name: "a dev build newer than the latest release (server newer)",
      payload: () => ({ ...upToDateRelease, server_version: '4.1.0-dev', running_latest: false }),
      shows: false,
    },
    {
      name: "a nag after it was dismissed",
      payload: () => updateAvailableRelease,
      dismissedUpdate: '4.0.1',
      shows: false,
    },
    {
      name: "a nag whose release notes have no bullet entries",
      payload: () => ({ ...updateAvailableRelease, body: 'Prose-only release notes with no bullets.' }),
      shows: true,
      text: 'Update available',
    },
    {
      name: "a dismissed nag for the latest version, even with releases",
      payload: () => nagAggregated,
      dismissedUpdate: '4.7.2',
      shows: false,
    },
    {
      name: "What's New for a version already seen, with releases present",
      payload: () => whatsNewAggregated,
      seen: '4.7.2',
      shows: false,
    },
    {
      name: "What's New with empty release bodies across all groups",
      payload: () => ({
        ...whatsNewAggregated,
        body: '   ',
        releases: [
          { ...whatsNewAggregated.releases[0], body: '   ' },
          { ...whatsNewAggregated.releases[1], body: '' },
        ],
      }),
      shows: false,
    },
  ])('$name: shown=$shows', async ({ payload, seen, dismissedUpdate, shows, text }) => {
    if (seen) localStorage.setItem(LS_SEEN_KEY, seen)
    if (dismissedUpdate) localStorage.setItem(LS_UPDATE_KEY, dismissedUpdate)
    mockApiGet.mockResolvedValue(payload())

    render(<WhatsNewDialog />)
    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalled()
    })

    if (shows) {
      await waitFor(() => {
        expect(screen.getByText(text!)).toBeInTheDocument()
      })
    } else {
      // Give the effect a moment — nothing must render
      await new Promise((r) => setTimeout(r, 50))
      expect(screen.queryByText("What's New")).not.toBeInTheDocument()
      expect(screen.queryByText('Update available')).not.toBeInTheDocument()
    }
  })

  it('shows the update nag mentioning the running version', async () => {
    mockApiGet.mockResolvedValue(updateAvailableRelease)
    render(<WhatsNewDialog />)
    await waitFor(() => {
      expect(screen.getByText('Update available')).toBeInTheDocument()
    })
    expect(screen.getByText(/your server runs 3\.9\.0/i)).toBeInTheDocument()
    expect(screen.queryByText("What's New")).not.toBeInTheDocument()
  })

  it.each([
    {
      name: 'checkbox in What\'s New mode writes the changelog key only',
      payload: () => upToDateRelease,
      checkbox: true,
      expect: { [LS_SEEN_KEY]: '4.0.1', [LS_UPDATE_KEY]: null },
    },
    {
      name: 'plain dismissal in What\'s New mode writes nothing',
      payload: () => upToDateRelease,
      expect: { [LS_SEEN_KEY]: null, [LS_UPDATE_KEY]: null },
    },
    {
      name: 'checkbox in update-nag mode writes the update key only',
      payload: () => updateAvailableRelease,
      checkbox: true,
      expect: { [LS_UPDATE_KEY]: '4.0.1', [LS_SEEN_KEY]: null },
    },
    {
      name: 'checkbox in the aggregated nag writes the update key and the baseline',
      payload: () => nagAggregated,
      checkbox: true,
      expect: { [LS_UPDATE_KEY]: '4.7.2', [LS_BASELINE_KEY]: '4.7.0', [LS_SEEN_KEY]: null },
    },
    {
      // Baseline keeps the since value used for the fetch — not server_version
      name: 'plain dismissal of the aggregated nag does not advance the baseline',
      payload: () => nagAggregated,
      pre: { [LS_BASELINE_KEY]: '4.6.0' },
      expect: { [LS_BASELINE_KEY]: '4.6.0', [LS_UPDATE_KEY]: null, [LS_SEEN_KEY]: null },
    },
    {
      name: 'checkbox in aggregated What\'s New advances the baseline and writes the seen key',
      payload: () => whatsNewAggregated,
      pre: { [LS_BASELINE_KEY]: '4.7.0' },
      checkbox: true,
      expect: { [LS_BASELINE_KEY]: '4.7.2', [LS_SEEN_KEY]: '4.7.2' },
    },
  ])('$name', async ({ payload, pre = {}, checkbox, expect: expected }) => {
    for (const [key, value] of Object.entries(pre)) localStorage.setItem(key, value as string)
    mockApiGet.mockResolvedValue(payload())

    const user = userEvent.setup()
    render(<WhatsNewDialog />)
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /got it/i })).toBeInTheDocument()
    })
    if (checkbox) await user.click(screen.getByRole('checkbox'))
    await user.click(screen.getByRole('button', { name: /got it/i }))

    for (const [key, value] of Object.entries(expected)) {
      expect(localStorage.getItem(key)).toBe(value)
    }
  })

  it("a dismissed update nag does not suppress the What's New popup after the server is updated", async () => {
    // User dismissed the 4.0.1 update nag while running 3.9.0...
    localStorage.setItem(LS_UPDATE_KEY, '4.0.1')
    // ...then the admin updated the server: 4.0.1 is now running
    mockApiGet.mockResolvedValue(upToDateRelease)
    render(<WhatsNewDialog />)
    await waitFor(() => {
      expect(screen.getByText("What's New")).toBeInTheDocument()
    })
  })

  describe('aggregated release notes (#341)', () => {
    it('aggregates entries from every release since the server version, newest-first, in both modes', async () => {
      // Nag: server on 4.7.0, latest 4.7.2
      mockApiGet.mockResolvedValue(nagAggregated)
      const nag = render(<WhatsNewDialog />)
      await waitFor(() => {
        expect(screen.getByText('Update available')).toBeInTheDocument()
      })
      // Both versions' entries, under their own version headings
      expect(screen.getByText('v4.7.1')).toBeInTheDocument()
      expect(screen.getByText('SQLite concurrent access')).toBeInTheDocument()
      expect(screen.getByText('v4.7.2')).toBeInTheDocument()
      expect(screen.getByText('Dark theme scrollbars')).toBeInTheDocument()
      // Newest group first
      const nagGroups = screen.getAllByText(/^v4\.7\.[12]$/)
      expect(nagGroups[0]).toHaveTextContent('v4.7.2')
      expect(nagGroups[1]).toHaveTextContent('v4.7.1')
      // Full-notes link points at the newest release
      expect(screen.getByText('View full release notes →')).toHaveAttribute(
        'href',
        nagAggregated.releases[0].html_url,
      )
      // Nag subtitle still names the latest + running version
      expect(screen.getByText(/version 4\.7\.2 — your server runs 4\.7\.0/i)).toBeInTheDocument()
      nag.unmount()

      // What's New after an upgrade aggregates from the last seen server version
      localStorage.setItem(LS_BASELINE_KEY, '4.7.0')
      mockApiGet.mockResolvedValue(whatsNewAggregated)
      render(<WhatsNewDialog />)
      await waitFor(() => {
        expect(screen.getByText("What's New")).toBeInTheDocument()
      })
      expect(screen.getByText('SQLite concurrent access')).toBeInTheDocument()
      expect(screen.getByText('Dark theme scrollbars')).toBeInTheDocument()
      const whatsNewGroups = screen.getAllByText(/^v4\.7\.[12]$/)
      expect(whatsNewGroups[0]).toHaveTextContent('v4.7.2')
      expect(whatsNewGroups[1]).toHaveTextContent('v4.7.1')
      expect(screen.getByText('View full release notes →')).toHaveAttribute(
        'href',
        nagAggregated.releases[0].html_url,
      )
    })

    it('persists the baseline on payload processing: keeps the since value used, writes server_version when fresh', async () => {
      // Suppressed popup (seen) still persisted the baseline-used value — a
      // reload must not lose it (finding 1)
      localStorage.setItem(LS_BASELINE_KEY, '4.6.0')
      localStorage.setItem(LS_SEEN_KEY, '4.7.2')
      mockApiGet.mockResolvedValue(whatsNewAggregated)
      const first = render(<WhatsNewDialog />)
      await waitFor(() => {
        expect(mockApiGet).toHaveBeenCalledWith('/api/releases/latest?since=4.6.0')
      })
      expect(localStorage.getItem(LS_BASELINE_KEY)).toBe('4.6.0')
      first.unmount()
      localStorage.removeItem(LS_SEEN_KEY)

      // Fresh mount with no baseline fetches without ?since and writes
      // server_version after processing
      localStorage.removeItem(LS_BASELINE_KEY)
      mockApiGet.mockClear()
      render(<WhatsNewDialog />)
      await waitFor(() => {
        expect(mockApiGet).toHaveBeenCalledWith('/api/releases/latest')
      })
      await waitFor(() => {
        expect(screen.getByText("What's New")).toBeInTheDocument()
      })
      expect(localStorage.getItem(LS_BASELINE_KEY)).toBe('4.7.2')
    })

    it("post-upgrade: plain dismiss keeps the baseline, re-show fetches the same since with identical groups", async () => {
      localStorage.setItem(LS_BASELINE_KEY, '4.7.0')
      mockApiGet.mockResolvedValue(whatsNewAggregated)
      const user = userEvent.setup()
      const { unmount } = render(<WhatsNewDialog />)
      await waitFor(() => {
        expect(screen.getByText('SQLite concurrent access')).toBeInTheDocument()
        expect(screen.getByText('Dark theme scrollbars')).toBeInTheDocument()
      })
      await user.click(screen.getByRole('button', { name: /got it/i }))
      // Plain dismissal keeps the old since (finding 4)
      expect(localStorage.getItem(LS_BASELINE_KEY)).toBe('4.7.0')
      unmount()

      mockApiGet.mockClear()
      render(<WhatsNewDialog />)
      await waitFor(() => {
        expect(mockApiGet).toHaveBeenCalledWith('/api/releases/latest?since=4.7.0')
      })
      // Re-shown dialog shows the SAME aggregated groups
      await waitFor(() => {
        expect(screen.getByText('v4.7.1')).toBeInTheDocument()
        expect(screen.getByText('SQLite concurrent access')).toBeInTheDocument()
        expect(screen.getByText('v4.7.2')).toBeInTheDocument()
        expect(screen.getByText('Dark theme scrollbars')).toBeInTheDocument()
      })
    })

    it('a null release body does not crash — other groups still render', async () => {
      mockApiGet.mockResolvedValue({
        ...whatsNewAggregated,
        releases: [
          whatsNewAggregated.releases[0],
          { ...whatsNewAggregated.releases[1], body: null as unknown as string },
        ],
      })
      render(<WhatsNewDialog />)
      await waitFor(() => {
        expect(screen.getByText("What's New")).toBeInTheDocument()
      })
      expect(screen.getByText('v4.7.1')).toBeInTheDocument()
      expect(screen.getByText('Dark theme scrollbars')).toBeInTheDocument()
    })

    it('empty releases array falls back to the single top-level release body', async () => {
      mockApiGet.mockResolvedValue({ ...nagAggregated, releases: [] })
      render(<WhatsNewDialog />)
      await waitFor(() => {
        expect(screen.getByText('Update available')).toBeInTheDocument()
      })
      // Single-release rendering: no version group headings, only the top-level body's entries
      expect(screen.getByText('Dark theme scrollbars')).toBeInTheDocument()
      expect(screen.queryByText('SQLite concurrent access')).not.toBeInTheDocument()
      expect(screen.queryByText('v4.7.1')).not.toBeInTheDocument()
      expect(screen.getByText('View full release notes →')).toHaveAttribute('href', nagAggregated.html_url)
    })
  })

  describe('markdown rendering (#642)', () => {
    const richBody = [
      '### Features',
      '',
      '- **Shared dashboard and report filters.** Both pages share one filter bar.',
      '- **Visible analysis queue.** `max_concurrent_analyses` defaults to 10 in `pending` state. See [the docs](https://example.com/release-notes).',
      '- External image: ![Screenshot](https://tracker.example/pixel.png)',
      '- Unsafe link: [click me](javascript:alert(1))',
      '- Raw HTML: <img src="x" onerror="alert(1)" /><script>window.__xss = true</script>',
    ].join('\n')

    it('renders headings, bold text, inline code, lists, and safely neutralized links and raw HTML', async () => {
      mockApiGet.mockResolvedValue({
        ...upToDateRelease,
        version: '4.15.0',
        server_version: '4.15.0',
        body: richBody,
      })

      render(<WhatsNewDialog />)

      await waitFor(() => {
        expect(screen.getByText("What's New")).toBeInTheDocument()
      })

      const dialog = screen.getByRole('dialog')

      // Heading renders as semantic h3
      const heading = screen.getByRole('heading', { level: 3, name: 'Features' })
      expect(heading).toBeInTheDocument()

      // Bold text renders inside <strong>, never literal **
      const boldEl = screen.getByText('Shared dashboard and report filters.')
      expect(boldEl.tagName).toBe('STRONG')
      expect(dialog.textContent).not.toContain('**')

      // Inline code renders inside <code>, never literal backticks
      const codeEl = screen.getByText('max_concurrent_analyses')
      expect(codeEl.tagName).toBe('CODE')
      expect(screen.getByText('pending').tagName).toBe('CODE')
      expect(dialog.textContent).not.toContain('`')

      // Bullet list renders semantic <ul> / <li> elements
      expect(dialog.querySelectorAll('ul li').length).toBeGreaterThanOrEqual(2)

      // External link opens in a new tab with rel="noopener noreferrer"
      const docsLink = screen.getByRole('link', { name: 'the docs' })
      expect(docsLink).toHaveAttribute('href', 'https://example.com/release-notes')
      expect(docsLink).toHaveAttribute('target', '_blank')
      expect(docsLink).toHaveAttribute('rel', 'noopener noreferrer')

      // Unsafe javascript: href is neutralized into a plain span
      const unsafeLink = screen.getByText('click me')
      expect(unsafeLink.tagName).toBe('SPAN')
      expect(dialog.querySelector('a[href^="javascript:"]')).toBeNull()

      // Markdown images do not silently fetch third-party URLs; they render as safe links
      const imageLink = screen.getByRole('link', { name: 'Screenshot' })
      expect(imageLink).toHaveAttribute('href', 'https://tracker.example/pixel.png')
      expect(imageLink).toHaveAttribute('target', '_blank')
      expect(imageLink).toHaveAttribute('rel', 'noopener noreferrer')

      // Raw embedded HTML and Markdown images never produce <img> or <script> DOM nodes
      expect(dialog.querySelector('img')).toBeNull()
      expect(dialog.querySelector('script')).toBeNull()
      expect((window as unknown as Record<string, unknown>).__xss).toBeUndefined()

      // Scrollable container and "View full release notes" link remain intact
      const scrollContainer = dialog.querySelector('.overflow-y-auto')
      expect(scrollContainer).not.toBeNull()
      const fullNotesLink = screen.getByRole('link', { name: 'View full release notes →' })
      expect(fullNotesLink).toHaveAttribute('href', upToDateRelease.html_url)
      expect(fullNotesLink).toHaveAttribute('target', '_blank')
      expect(fullNotesLink).toHaveAttribute('rel', 'noopener noreferrer')
    })
  })
})

/** Server on 4.7.0, latest 4.7.2, with 4.7.1 + 4.7.2 aggregated (#341) */
const nagAggregated = {
  version: '4.7.2',
  name: 'v4.7.2',
  body: '- **Dark theme scrollbars** — Add global scrollbar CSS (#13)',
  published_at: '2026-06-01T00:00:00Z',
  html_url: 'https://github.com/myk-org/rootcoz/releases/tag/v4.7.2',
  server_version: '4.7.0',
  update_available: true,
  running_latest: false,
  releases: [
    {
      version: '4.7.2',
      name: 'v4.7.2',
      body: '- **Dark theme scrollbars** — Add global scrollbar CSS (#13)',
      published_at: '2026-06-01T00:00:00Z',
      html_url: 'https://github.com/myk-org/rootcoz/releases/tag/v4.7.2',
    },
    {
      version: '4.7.1',
      name: 'v4.7.1',
      body: '- **SQLite concurrent access** — Enable WAL mode (#12)',
      published_at: '2026-05-28T00:00:00Z',
      html_url: 'https://github.com/myk-org/rootcoz/releases/tag/v4.7.1',
    },
  ],
}

/** Post-upgrade: browser saw 4.7.0, server now runs the latest 4.7.2 */
const whatsNewAggregated = {
  ...nagAggregated,
  server_version: '4.7.2',
  update_available: false,
  running_latest: true,
}
