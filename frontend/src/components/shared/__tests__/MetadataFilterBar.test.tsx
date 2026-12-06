import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import type { ComponentProps } from 'react'
import { MetadataDropdowns } from '../MetadataFilterBar'

function renderDropdowns(overrides: Partial<ComponentProps<typeof MetadataDropdowns>> = {}) {
  const props: ComponentProps<typeof MetadataDropdowns> = {
    options: {
      teams: ['mtv', 'cnv'],
      tiers: ['tier1', 'tier2'],
      versions: ['4.18', '4.19'],
      allLabels: [],
    },
    teams: new Set<string>(),
    tiers: new Set<string>(),
    versions: new Set<string>(),
    onTeamToggle: vi.fn(),
    onTierToggle: vi.fn(),
    onVersionToggle: vi.fn(),
    onTeamClear: vi.fn(),
    onTierClear: vi.fn(),
    onVersionClear: vi.fn(),
    ...overrides,
  }
  return render(<MetadataDropdowns {...props} />)
}

describe('MetadataDropdowns', () => {
  it('renders All teams, All tiers, and All versions with widened responsive width bounds', () => {
    renderDropdowns()

    for (const label of ['All teams', 'All tiers', 'All versions']) {
      const trigger = screen.getByRole('button', { name: label })
      expect(trigger).toBeDefined()
      expect(trigger.textContent).toContain(label)
      expect(trigger.className).toContain('w-full')
      expect(trigger.className).toContain('sm:w-auto')
      expect(trigger.className).toContain('sm:min-w-36')
      expect(trigger.className).toContain('sm:max-w-52')
      expect(trigger.className).not.toContain('sm:w-32')

      const chevron = trigger.querySelector('svg')
      expect(chevron).not.toBeNull()
      expect(chevron?.getAttribute('class') ?? '').toContain('shrink-0')
    }
  })

  it('hides option groups that have neither options nor selected values', () => {
    renderDropdowns({
      options: { teams: ['mtv'], tiers: [], versions: [], allLabels: [] },
    })

    expect(screen.getByRole('button', { name: 'All teams' })).toBeDefined()
    expect(screen.queryByRole('button', { name: 'All tiers' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'All versions' })).toBeNull()
  })

  it('keeps a filter visible when a value is selected even if its options list is empty', () => {
    renderDropdowns({
      options: { teams: [], tiers: [], versions: [], allLabels: [] },
      versions: new Set(['4.19']),
    })

    const versionTrigger = screen.getByRole('button', { name: 'All versions' })
    expect(versionTrigger.textContent).toContain('4.19')
    expect(screen.queryByRole('button', { name: 'All teams' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'All tiers' })).toBeNull()
  })

  it('renders nothing when all option groups are empty and nothing is selected', () => {
    const { container } = renderDropdowns({
      options: { teams: [], tiers: [], versions: [], allLabels: [] },
    })
    expect(container.firstChild).toBeNull()
  })
})
