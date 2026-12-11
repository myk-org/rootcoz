import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { ChatMarkdown } from '../ChatMarkdown'

describe('ChatMarkdown', () => {
  it('renders regular links with target _blank', () => {
    render(<ChatMarkdown content="See [docs](https://example.com) for details" />)
    const link = screen.getByRole('link')
    expect(link.getAttribute('href')).toBe('https://example.com')
    expect(link.getAttribute('target')).toBe('_blank')
    expect(link.getAttribute('rel')).toContain('noopener')
  })

  it('renders artifact URLs as download buttons', () => {
    render(
      <ChatMarkdown content="Here is your report: [Download Report](/api/admin-chat/artifacts/abc-123)" />
    )
    const link = screen.getByRole('link')
    expect(link.getAttribute('href')).toBe('/api/admin-chat/artifacts/abc-123')
    expect(link.hasAttribute('download')).toBe(true)
    expect(link.textContent).toContain('Download Report')
  })

  it('does not render download button for non-artifact URLs', () => {
    render(<ChatMarkdown content="[Link](https://example.com)" />)
    const link = screen.getByRole('link')
    expect(link.hasAttribute('download')).toBe(false)
  })

  it('does not render download button when artifact pattern is not at start', () => {
    render(<ChatMarkdown content="[Evil](https://evil.com/api/admin-chat/artifacts/abc)" />)
    const link = screen.getByRole('link')
    expect(link.hasAttribute('download')).toBe(false)
  })

  it('renders markdown tables', () => {
    const table = '| Name | Count |\n|------|-------|\n| test | 5 |'
    render(<ChatMarkdown content={table} />)
    expect(screen.getByRole('table')).toBeDefined()
  })

  it.each([
    'javascript:alert(1)',
    '/admin/delete',
    '//evil.com/phish',
    'https:admin/delete',
    'https:/admin/delete',
    'https:///admin/delete',
    'https://user:secret@example.com/leak', // pragma: allowlist secret
    'https://token@example.com/x',
    'https://:pass@example.com/x', // pragma: allowlist secret
    '/api/admin-chat/artifacts/../secret',
    '/api/admin-chat/artifacts/abc?foo=1',
    '/api/admin-chat/artifacts/abc#frag',
    '/api/admin-chat/artifacts/',
  ])('strips unsafe or malformed href %j to plain text', (href) => {
    render(<ChatMarkdown content={`[bad](${href})`} />)
    const span = screen.getByText('bad')
    expect(span.tagName).toBe('SPAN')
    expect(screen.queryByRole('link')).toBeNull()
  })

  it('strips relative artifact links when allowArtifactLinks is false', () => {
    render(
      <ChatMarkdown
        content="See [Download Report](/api/admin-chat/artifacts/abc-123)"
        allowArtifactLinks={false}
      />,
    )
    const span = screen.getByText('Download Report')
    expect(span.tagName).toBe('SPAN')
    expect(screen.queryByRole('link')).toBeNull()
  })

  it('does not execute or render raw embedded HTML elements', () => {
    const { container } = render(
      <ChatMarkdown content={'Safe text <script>alert(1)</script><img src="x" onerror="alert(1)" />'} />,
    )
    expect(container.querySelector('script')).toBeNull()
    expect(container.querySelector('img')).toBeNull()
    expect(screen.getByText(/Safe text/)).toBeDefined()
  })

  it('turns Markdown images into safe external links when allowImages is false', () => {
    const { container } = render(
      <ChatMarkdown
        content="![Release banner](https://example.com/pixel.png) and ![Bad](javascript:alert(1))"
        allowImages={false}
      />,
    )
    expect(container.querySelector('img')).toBeNull()
    const link = screen.getByRole('link', { name: 'Release banner' })
    expect(link.getAttribute('href')).toBe('https://example.com/pixel.png')
    expect(link.getAttribute('target')).toBe('_blank')
    expect(link.getAttribute('rel')).toBe('noopener noreferrer')
    expect(screen.getByText('Bad').tagName).toBe('SPAN')
  })

  it.each([
    'https://user:secret@example.com/pixel.png', // pragma: allowlist secret
    'https://token@example.com/pixel.png',
    'https://:pass@example.com/pixel.png', // pragma: allowlist secret
  ])('degrades credentialed Markdown image %j to plain text', (src) => {
    const { container } = render(<ChatMarkdown content={`![Leak](${src})`} />)
    expect(container.querySelector('img')).toBeNull()
    expect(screen.queryByRole('link')).toBeNull()
    expect(screen.getByText('Leak').tagName).toBe('SPAN')
  })
})
