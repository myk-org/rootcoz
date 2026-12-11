import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { TagFacetsEditor } from '../TagFacetsEditor'
import { api } from '@/lib/api'
import type { TagFacet } from '@/types'

vi.mock('@/lib/api', () => ({
  api: {
    get: vi.fn(),
  },
}))

const mockGet = vi.mocked(api.get)

describe('TagFacetsEditor (#658)', () => {
  beforeEach(() => {
    mockGet.mockReset()
    mockGet.mockResolvedValue([
      { job_name: 'job-1', team: null, tier: null, version: null, labels: ['aws', 'bare-metal', 'io2-csi'] },
    ] as never)
  })

  it('adds a facet, auto-slugifies ID, and picks tags strictly from live metadata labels', async () => {
    const onChange = vi.fn()
    const { rerender } = render(<TagFacetsEditor facets={[]} onChange={onChange} />)

    fireEvent.click(screen.getByRole('button', { name: /Add facet/i }))
    expect(onChange).toHaveBeenCalledWith([
      { id: '', name: '', options: [{ label: '', tags: [] }] },
    ])

    const added: TagFacet[] = [{ id: '', name: '', options: [{ label: '', tags: [] }] }]
    rerender(<TagFacetsEditor facets={added} onChange={onChange} />)

    fireEvent.change(screen.getByLabelText('Facet name'), { target: { value: 'Storage class' } })
    expect(onChange).toHaveBeenLastCalledWith([
      { id: 'storage-class', name: 'Storage class', options: [{ label: '', tags: [] }] },
    ])

    // Open tag picker — only live tags appear, no free-text custom add option
    const picker = screen.getByRole('combobox', { name: /Add tags for option 1/i })
    fireEvent.click(picker)
    await waitFor(() => {
      expect(screen.getByRole('option', { name: 'aws' })).toBeInTheDocument()
    })
    fireEvent.change(screen.getByRole('combobox', { name: /Search tags for option 1/i }), {
      target: { value: 'nonexistent-custom-tag' },
    })
    expect(screen.queryByRole('option', { name: /Add "nonexistent-custom-tag"/ })).toBeNull()
  })

  it('shows a missing-tag warning naming disappeared tags without rewriting the config', async () => {
    const facets: TagFacet[] = [
      {
        id: 'platform',
        name: 'Platform',
        options: [
          { label: 'AWS', tags: ['aws'] },
          { label: 'Legacy', tags: ['dropped-tag'] },
        ],
      },
    ]
    const onChange = vi.fn()
    render(<TagFacetsEditor facets={facets} onChange={onChange} />)

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Missing tag:\s*dropped-tag/i)
    })
    // Config was never silently mutated
    expect(onChange).not.toHaveBeenCalled()
  })

  it('supports reordering facets and options', async () => {
    const facets: TagFacet[] = [
      {
        id: 'platform',
        name: 'Platform',
        options: [
          { label: 'AWS', tags: ['aws'] },
          { label: 'Bare metal', tags: ['bare-metal'] },
        ],
      },
      {
        id: 'storage',
        name: 'Storage',
        options: [{ label: 'io2', tags: ['io2-csi'] }],
      },
    ]
    const onChange = vi.fn()
    render(<TagFacetsEditor facets={facets} onChange={onChange} />)

    fireEvent.click(screen.getByRole('button', { name: 'Move facet Platform down' }))
    expect(onChange).toHaveBeenLastCalledWith([facets[1], facets[0]])

    fireEvent.click(screen.getByRole('button', { name: 'Move option AWS down' }))
    expect(onChange).toHaveBeenLastCalledWith([
      {
        ...facets[0],
        options: [facets[0].options[1], facets[0].options[0]],
      },
      facets[1],
    ])
  })

  it('disambiguates auto-suggested facet IDs against existing sibling IDs and updates them while editing a new facet', () => {
    const initial: TagFacet[] = [
      { id: 'platform', name: 'Platform', options: [{ label: 'AWS', tags: ['aws'] }] },
      { id: '', name: '', options: [{ label: '', tags: [] }] },
    ]
    const onChange = vi.fn()
    const { rerender } = render(<TagFacetsEditor facets={initial} onChange={onChange} />)

    fireEvent.change(screen.getAllByLabelText('Facet name')[1], { target: { value: 'Platform!' } })
    const afterFirstEdit = onChange.mock.lastCall?.[0] as TagFacet[]
    expect(afterFirstEdit).toEqual([
      initial[0],
      { id: 'platform-2', name: 'Platform!', options: [{ label: '', tags: [] }] },
    ])

    rerender(<TagFacetsEditor facets={afterFirstEdit} onChange={onChange} />)
    fireEvent.change(screen.getAllByLabelText('Facet name')[1], { target: { value: 'Cloud' } })
    expect(onChange).toHaveBeenLastCalledWith([
      initial[0],
      { id: 'cloud', name: 'Cloud', options: [{ label: '', tags: [] }] },
    ])
  })

  it('preserves pre-existing saved facet IDs on rename even when they match a sibling-disambiguated slug', () => {
    const saved: TagFacet[] = [
      { id: 'platform', name: 'Platform', options: [{ label: 'AWS', tags: ['aws'] }] },
      { id: 'platform-2', name: 'Platform!', options: [{ label: 'Bare metal', tags: ['bare-metal'] }] },
    ]
    const onChange = vi.fn()
    render(<TagFacetsEditor facets={saved} onChange={onChange} />)

    fireEvent.change(screen.getAllByLabelText('Facet name')[1], { target: { value: 'Cloud' } })
    expect(onChange).toHaveBeenLastCalledWith([
      saved[0],
      { ...saved[1], name: 'Cloud', id: 'platform-2' },
    ])
  })

  it('preserves restored facet IDs after Cancel or Reset even when restored JSON matches the draft', () => {
    const saved: TagFacet[] = [
      { id: 'platform', name: 'Platform', options: [{ label: 'AWS', tags: ['aws'] }] },
      { id: 'platform-2', name: 'Platform!', options: [{ label: 'Bare metal', tags: ['bare-metal'] }] },
    ]
    const onChange = vi.fn()
    const { rerender } = render(<TagFacetsEditor facets={saved} onChange={onChange} />)

    // Delete last saved facet, add a draft in its slot, and name it identically
    fireEvent.click(screen.getByRole('button', { name: 'Delete facet Platform!' }))
    rerender(<TagFacetsEditor facets={onChange.mock.lastCall?.[0] as TagFacet[]} onChange={onChange} />)

    fireEvent.click(screen.getByRole('button', { name: /Add facet/i }))
    rerender(<TagFacetsEditor facets={onChange.mock.lastCall?.[0] as TagFacet[]} onChange={onChange} />)

    fireEvent.change(screen.getAllByLabelText('Facet name')[1], { target: { value: 'Platform!' } })
    const draftMatchingDefault = onChange.mock.lastCall?.[0] as TagFacet[]
    rerender(<TagFacetsEditor facets={draftMatchingDefault} onChange={onChange} />)

    // Simulate Reset/Cancel restoring freshly parsed facets with identical JSON (new object instances)
    const restoredIdentical = JSON.parse(JSON.stringify(draftMatchingDefault)) as TagFacet[]
    rerender(<TagFacetsEditor facets={restoredIdentical} onChange={onChange} />)

    // Renaming the restored facet must keep its saved ID `platform-2`
    fireEvent.change(screen.getAllByLabelText('Facet name')[1], { target: { value: 'Cloud' } })
    expect(onChange).toHaveBeenLastCalledWith([
      restoredIdentical[0],
      { ...restoredIdentical[1], name: 'Cloud', id: 'platform-2' },
    ])
  })
})
