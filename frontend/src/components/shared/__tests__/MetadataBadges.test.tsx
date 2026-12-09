import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import {
  MetadataBadges,
  JobTagBadges,
  JobMetadataAndTags,
} from '@/components/shared/MetadataBadges'

describe('MetadataBadges', () => {
  it.each([
    { name: 'null metadata', ui: <MetadataBadges metadata={null} /> },
    { name: 'undefined metadata', ui: <MetadataBadges metadata={undefined} /> },
    {
      name: 'empty metadata fields',
      ui: <MetadataBadges metadata={{ job_name: 'j', team: null, tier: null, version: null, labels: [] }} />,
    },
    { name: 'empty tags', ui: <JobTagBadges tags={undefined} /> },
    { name: 'blank tags', ui: <JobTagBadges tags={['']} /> },
    {
      name: 'neither metadata badges nor tags',
      ui: (
        <JobMetadataAndTags
          metadata={{ job_name: 'j', team: null, tier: null, version: null, labels: [] }}
          tags={[]}
          testId="job-metadata-tags"
        />
      ),
    },
  ])('renders nothing for $name', ({ ui }) => {
    const { container } = render(ui)
    expect(container).toBeEmptyDOMElement()
  })

  it('renders team, tier, version, and labels', () => {
    render(
      <MetadataBadges
        metadata={{ job_name: 'mtv-2.12-gate', team: 'mtv', tier: 'critical', version: '2.12', labels: ['gating', 'vsphere8'] }}
      />,
    )
    expect(screen.getByText('mtv')).toBeInTheDocument()
    expect(screen.getByText('critical')).toBeInTheDocument()
    expect(screen.getByText('2.12')).toBeInTheDocument()
    expect(screen.getByText('gating')).toBeInTheDocument()
    expect(screen.getByText('vsphere8')).toBeInTheDocument()
  })

  it('renders re-analyze and deduplicates duplicate tags', () => {
    render(<JobTagBadges tags={['re-analyze', 'myakove', 'regression', 'myakove']} />)
    expect(screen.getByText('re-analyze')).toBeInTheDocument()
    expect(screen.getAllByText('myakove')).toHaveLength(1)
    expect(screen.getByText('regression')).toBeInTheDocument()
  })

  it('renders combined metadata badges and tag pills when either is present', () => {
    render(
      <JobMetadataAndTags
        metadata={{ job_name: 'j', team: 'mtv', tier: null, version: '2.12', labels: ['gating'] }}
        tags={['re-analyze']}
        testId="job-metadata-tags"
      />,
    )
    expect(screen.getByTestId('job-metadata-tags')).toBeInTheDocument()
    expect(screen.getByText('mtv')).toBeInTheDocument()
    expect(screen.getByText('2.12')).toBeInTheDocument()
    expect(screen.getByText('gating')).toBeInTheDocument()
    expect(screen.getByText('re-analyze')).toBeInTheDocument()
  })
})
