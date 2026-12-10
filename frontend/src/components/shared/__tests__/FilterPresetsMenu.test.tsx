import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { FilterPresetsMenu } from '../FilterPresetsMenu'
import {
  notifyPresetApplied,
  PRESET_APPLIED_EVENT,
  resetLastAppliedPresetForTests,
} from '@/lib/filterPresets'

// ─── Mocks ──────────────────────────────────────────────────────────

const mockAuth = {
  isOperator: false,
}

vi.mock('@/lib/auth', () => ({
  useAuth: () => mockAuth,
}))

const apiGet = vi.fn()
const apiPost = vi.fn()
const apiPut = vi.fn()
const apiDelete = vi.fn()

vi.mock('@/lib/api', () => ({
  api: {
    get: (...args: unknown[]) => apiGet(...args),
    post: (...args: unknown[]) => apiPost(...args),
    put: (...args: unknown[]) => apiPut(...args),
    delete: (...args: unknown[]) => apiDelete(...args),
  },
  extractApiDetail: (err: unknown) =>
    err instanceof Error ? err.message : 'request failed',
}))

// ─── Fixtures ───────────────────────────────────────────────────────

const PERSONAL_PRESET = {
  id: 1,
  name: 'Storage unreviewed',
  page: 'dashboard',
  scope: 'user' as const,
  filters: { team: ['storage'], review_status: 'unreviewed' },
  created_at: '2026-01-01T00:00:00',
  updated_at: '2026-01-01T00:00:00',
}

const SERVER_PRESET = {
  id: 2,
  name: 'Team view',
  page: 'dashboard',
  scope: 'server' as const,
  filters: { tier: ['2'] },
  created_at: '2026-01-02T00:00:00',
  updated_at: '2026-01-02T00:00:00',
}

function params(entries: Record<string, string | string[]>): URLSearchParams {
  const p = new URLSearchParams()
  for (const [key, value] of Object.entries(entries)) {
    for (const v of Array.isArray(value) ? value : [value]) p.append(key, v)
  }
  return p
}

function renderMenu(searchParams: URLSearchParams = new URLSearchParams()) {
  const onApply = vi.fn()
  const utils = render(
    <FilterPresetsMenu page="dashboard" searchParams={searchParams} onApply={onApply} />,
  )
  return { ...utils, onApply }
}

const user = userEvent.setup()

async function openMenu() {
  await user.click(screen.getByTestId('filter-presets-trigger'))
}

/** Render with searchParams, wait for the fetch, open the menu. */
async function renderOpened(searchParams: URLSearchParams) {
  const utils = renderMenu(searchParams)
  await waitFor(() => expect(apiGet).toHaveBeenCalled())
  await openMenu()
  return utils
}

describe('FilterPresetsMenu', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mockAuth.isOperator = false
    resetLastAppliedPresetForTests()
    apiGet.mockResolvedValue([PERSONAL_PRESET, SERVER_PRESET])
  })

  it.each([
    {
      name: 'fetches presets for its page on mount and lists them in the dropdown',
      async run() {
        renderMenu()
        await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/api/user/filter-presets?page=dashboard'))
        await openMenu()
        expect(screen.getByText('Storage unreviewed')).toBeDefined()
        expect(screen.getByText('Team view')).toBeDefined()
      },
    },
    {
      name: 'shows the empty state when no presets exist',
      async run() {
        apiGet.mockResolvedValue([])
        renderMenu()
        await waitFor(() => expect(apiGet).toHaveBeenCalled())
        await openMenu()
        expect(screen.getByText(/No presets yet/)).toBeDefined()
      },
    },
    {
      name: 'applies a preset on click',
      async run() {
        const { onApply } = await renderOpened(new URLSearchParams())
        await user.click(screen.getByTestId('filter-preset-1'))
        expect(onApply).toHaveBeenCalledWith(PERSONAL_PRESET.filters)
      },
    },
  ])('$name', async ({ run }) => {
    await run()
  })

  it('shows the active preset with a modified dot when filters diverge, then unloads it', async () => {
    // Preset is active but the URL now carries an extra filter
    const { rerender, onApply } = await renderOpened(
      params({ team: ['storage'], review_status: 'unreviewed', tier: ['2'] }),
    )
    await user.click(screen.getByTestId('filter-preset-1'))
    // Trigger now shows the preset name, and the applied filters went out
    expect(onApply).toHaveBeenCalledWith(PERSONAL_PRESET.filters)
    expect(screen.getByTestId('filter-presets-trigger').textContent).toContain('Storage unreviewed')
    // Filters diverge (tier added) → modified dot + Update button + unload
    expect(screen.getByTestId('filter-preset-modified-dot')).toBeDefined()
    expect(screen.getByTestId('filter-preset-update')).toBeDefined()
    expect(screen.getByTestId('filter-preset-unload')).toBeDefined()

    // Unloading keeps the filters but drops the association from the trigger
    await user.click(screen.getByTestId('filter-preset-unload'))
    expect(screen.getByTestId('filter-presets-trigger').textContent).toContain('Presets')

    // User clicks the Dashboard nav link — same route, clean URL: any stale
    // selection is dropped, with no modified dot, Update, or unload buttons.
    await openMenu()
    await user.click(screen.getByTestId('filter-preset-1'))
    rerender(
      <FilterPresetsMenu page="dashboard" searchParams={new URLSearchParams()} onApply={onApply} />,
    )
    await waitFor(() =>
      expect(screen.getByTestId('filter-presets-trigger').textContent).toContain('Presets'),
    )
    expect(screen.queryByTestId('filter-preset-modified-dot')).toBeNull()
    expect(screen.queryByTestId('filter-preset-update')).toBeNull()
    expect(screen.queryByTestId('filter-preset-unload')).toBeNull()
  })

  it('updates the active preset with the current filters, and reports an update failure', async () => {
    apiPut.mockResolvedValueOnce(PERSONAL_PRESET)
    const filters = { team: 'storage', review_status: 'unreviewed', tier: '2' }
    await renderOpened(params(filters))
    await user.click(screen.getByTestId('filter-preset-1'))
    await user.click(screen.getByTestId('filter-preset-update'))
    await waitFor(() =>
      expect(apiPut).toHaveBeenCalledWith('/api/user/filter-presets/1', { filters }),
    )

    // A failed update surfaces the server reason in the action error box
    apiPut.mockRejectedValueOnce(new Error('Preset not found'))
    await user.click(screen.getByTestId('filter-preset-update'))
    expect(await screen.findByTestId('filter-preset-action-error')).toBeDefined()
    expect(screen.getByTestId('filter-preset-action-error').textContent).toContain('Preset not found')
  })

  it('saves the current filters as a user-scope preset by default, and reports name conflicts', async () => {
    apiPost.mockResolvedValueOnce(PERSONAL_PRESET)
    const filters = { team: 'storage' }
    await renderOpened(params(filters))
    await user.click(screen.getByTestId('filter-preset-save-as'))
    fireEvent.change(screen.getByTestId('filter-preset-save-name'), {
      target: { value: 'My preset' },
    })
    await user.click(screen.getByTestId('filter-preset-save-confirm'))
    await waitFor(() =>
      expect(apiPost).toHaveBeenCalledWith('/api/user/filter-presets', {
        name: 'My preset',
        page: 'dashboard',
        scope: 'user',
        filters,
      }),
    )

    // A conflicting name surfaces the save error on a fresh open
    apiPost.mockRejectedValueOnce(new Error('Preset name already exists for this page'))
    await openMenu()
    await user.click(screen.getByTestId('filter-preset-save-as'))
    fireEvent.change(screen.getByTestId('filter-preset-save-name'), {
      target: { value: 'Dup' },
    })
    await user.click(screen.getByTestId('filter-preset-save-confirm'))
    expect(
      await screen.findByTestId('filter-preset-save-error'),
    ).toHaveTextContent('Preset name already exists')
  })

  it.each([
    {
      name: 'hides the server scope toggle from non-operators',
      isOperator: false,
      async run() {
        await renderOpened(params({ team: ['storage'] }))
        await user.click(screen.getByTestId('filter-preset-save-as'))
        const serverButton = screen.getByRole('button', { name: 'Server filter' })
        expect(serverButton).toHaveProperty('disabled', true)
      },
    },
    {
      name: 'offers the server scope to operators',
      isOperator: true,
      async run() {
        apiPost.mockResolvedValueOnce(SERVER_PRESET)
        const filters = { tier: '2' }
        await renderOpened(params(filters))
        await user.click(screen.getByTestId('filter-preset-save-as'))
        await user.click(screen.getByRole('button', { name: 'Server filter' }))
        fireEvent.change(screen.getByTestId('filter-preset-save-name'), {
          target: { value: 'Team view' },
        })
        await user.click(screen.getByTestId('filter-preset-save-confirm'))
        await waitFor(() =>
          expect(apiPost).toHaveBeenCalledWith('/api/user/filter-presets', {
            name: 'Team view',
            page: 'dashboard',
            scope: 'server',
            filters,
          }),
        )
      },
    },
    {
      name: 'hides rename/delete/Update for a server preset from non-operators',
      isOperator: false,
      async run() {
        await renderOpened(params({ tier: ['3'] }))
        await user.click(screen.getByTestId('filter-preset-2'))
        // No rename/delete buttons rendered for the server row
        expect(screen.queryByLabelText('Rename Team view')).toBeNull()
        expect(screen.queryByLabelText('Delete Team view')).toBeNull()
        // The URL diverges (tier=3) → modified dot, but no Update button
        expect(screen.getByTestId('filter-preset-modified-dot')).toBeDefined()
        expect(screen.queryByTestId('filter-preset-update')).toBeNull()
      },
    },
    {
      name: 'offers Update for a modified server preset to operators',
      isOperator: true,
      async run() {
        await renderOpened(params({ tier: ['3'] }))
        await user.click(screen.getByTestId('filter-preset-2'))
        expect(screen.getByTestId('filter-preset-update')).toBeDefined()
      },
    },
  ])('$name', async ({ isOperator, run }) => {
    mockAuth.isOperator = isOperator
    await run()
  })

  it('renames a personal preset from the row action', async () => {
    apiPut.mockResolvedValueOnce({ ...PERSONAL_PRESET, name: 'Renamed' })
    await renderOpened(new URLSearchParams())
    await user.click(screen.getByLabelText('Rename Storage unreviewed'))
    fireEvent.change(screen.getByTestId('filter-preset-rename-name'), {
      target: { value: 'Renamed' },
    })
    await user.click(screen.getByRole('button', { name: 'Rename' }))
    await waitFor(() =>
      expect(apiPut).toHaveBeenCalledWith('/api/user/filter-presets/1', { name: 'Renamed' }),
    )
  })

  it('deletes a preset after confirmation, and reports a delete failure', async () => {
    apiDelete.mockRejectedValueOnce(new Error('Preset not found'))
    const first = await renderOpened(new URLSearchParams())
    await user.click(screen.getByLabelText('Delete Storage unreviewed'))
    await user.click(screen.getByRole('button', { name: 'Delete' }))
    expect(await screen.findByRole('alert')).toBeDefined()
    expect(screen.getByRole('alert').textContent).toContain('Preset not found')
    first.unmount()

    // A successful delete confirms first and calls the endpoint
    apiDelete.mockResolvedValueOnce(undefined)
    await renderOpened(new URLSearchParams())
    await user.click(screen.getByLabelText('Delete Storage unreviewed'))
    await user.click(screen.getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(apiDelete).toHaveBeenCalledWith('/api/user/filter-presets/1'))
  })

  it('follows a preset applied elsewhere (sidebar click) but only on its own page', async () => {
    const { onApply } = await renderOpened(params({ tier: ['2'] }))
    // PERSONAL_PRESET (id 1) becomes active via its own dropdown
    await user.click(screen.getByTestId('filter-preset-1'))
    expect(screen.getByTestId('filter-presets-trigger').textContent).toContain('Storage unreviewed')
    // A sidebar click applies SERVER_PRESET (id 2) — the menu must follow
    window.dispatchEvent(
      new CustomEvent(PRESET_APPLIED_EVENT, { detail: { id: 2, page: 'dashboard' } }),
    )
    await waitFor(() =>
      expect(screen.getByTestId('filter-presets-trigger').textContent).toContain('Team view'),
    )
    // Applied presets for another page are ignored
    window.dispatchEvent(
      new CustomEvent(PRESET_APPLIED_EVENT, { detail: { id: 3, page: 'reports' } }),
    )
    expect(screen.getByTestId('filter-presets-trigger').textContent).toContain('Team view')
    expect(onApply).toHaveBeenCalledWith(PERSONAL_PRESET.filters)
  })

  it('restores the last applied preset on mount only when the URL still matches it', async () => {
    // Simulate a preset applied earlier in the session (module state)
    notifyPresetApplied(1, 'dashboard')
    const clean = renderMenu(new URLSearchParams())
    await waitFor(() => expect(apiGet).toHaveBeenCalled())
    // Clean URL (fresh mount, nav-link return) → no stale restore, no false dot
    await waitFor(() => {
      expect(screen.getByTestId('filter-presets-trigger').textContent).toContain('Presets')
    })
    expect(screen.queryByTestId('filter-preset-modified-dot')).toBeNull()
    clean.unmount()

    // Same session, URL still carries the preset's filters → restored
    renderMenu(params({ team: ['storage'], review_status: 'unreviewed' }))
    await waitFor(() => expect(apiGet).toHaveBeenCalled())
    await waitFor(() =>
      expect(screen.getByTestId('filter-presets-trigger').textContent).toContain(
        'Storage unreviewed',
      ),
    )
  })

  it.each(['partially_reviewed', 'has_unreviewed', 'fully_reviewed'] as const)(
    'saves, applies, and matches presets with review_status=%s without false modification',
    async (reviewStatus) => {
      const preset = {
        id: 10,
        name: `Queue ${reviewStatus}`,
        page: 'dashboard',
        scope: 'user' as const,
        filters: { review_status: reviewStatus },
        created_at: '2026-01-03T00:00:00',
        updated_at: '2026-01-03T00:00:00',
      }
      apiGet.mockResolvedValue([preset])
      apiPost.mockResolvedValue(preset)

      const { rerender, onApply } = await renderOpened(params({ review_status: reviewStatus }))

      // Save current filters with the new review_status value
      await user.click(screen.getByTestId('filter-preset-save-as'))
      fireEvent.change(screen.getByTestId('filter-preset-save-name'), {
        target: { value: preset.name },
      })
      await user.click(screen.getByTestId('filter-preset-save-confirm'))
      await waitFor(() =>
        expect(apiPost).toHaveBeenCalledWith('/api/user/filter-presets', {
          name: preset.name,
          page: 'dashboard',
          scope: 'user',
          filters: { review_status: reviewStatus },
        }),
      )

      // Exact match -> no modified indicator
      expect(screen.queryByTestId('filter-preset-modified-dot')).toBeNull()

      // Applying the preset emits the exact stored filter value
      await openMenu()
      await user.click(screen.getByTestId('filter-preset-10'))
      expect(onApply).toHaveBeenCalledWith({ review_status: reviewStatus })

      // Diverging review_status triggers the modified indicator
      rerender(
        <FilterPresetsMenu
          page="dashboard"
          searchParams={params({ review_status: 'reviewed' })}
          onApply={onApply}
        />,
      )
      expect(screen.getByTestId('filter-preset-modified-dot')).toBeDefined()
    },
  )
})
