import { createElement } from 'react'
import { describe, expect, it } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import {
  DEFAULT_MAX_POSITIVE_INT,
  patchSearchParams,
  readBoolParam,
  readDateParam,
  readEnumParam,
  readPositiveIntParam,
  readStringParam,
  useUrlTextParam,
} from '../urlState'

describe('urlState parsers', () => {
  it('readEnumParam returns allowlisted values and falls back on missing or invalid values', () => {
    const allowed = ['server', 'user', 'all'] as const
    expect(readEnumParam(new URLSearchParams('scope=user'), 'scope', allowed, 'server')).toBe('user')
    expect(readEnumParam(new URLSearchParams('scope=all'), 'scope', allowed, 'server')).toBe('all')
    expect(readEnumParam(new URLSearchParams('scope=bogus'), 'scope', allowed, 'server')).toBe('server')
    expect(readEnumParam(new URLSearchParams(''), 'scope', allowed, 'server')).toBe('server')
  })

  it('readPositiveIntParam validates strict positive safe integers up to max', () => {
    expect(readPositiveIntParam(new URLSearchParams('page=1'), 'page', 1)).toBe(1)
    expect(readPositiveIntParam(new URLSearchParams('page=42'), 'page', 1)).toBe(42)
    expect(readPositiveIntParam(new URLSearchParams(`page=${DEFAULT_MAX_POSITIVE_INT}`), 'page', 1)).toBe(
      DEFAULT_MAX_POSITIVE_INT,
    )

    // Invalid syntax, zero, negative, floats, leading zeros, scientific notation, overflow
    for (const bad of [
      '0',
      '-1',
      '01',
      '1.5',
      '1e5',
      'abc',
      'Infinity',
      String(DEFAULT_MAX_POSITIVE_INT + 1),
      '999999999999999999999999',
    ]) {
      expect(readPositiveIntParam(new URLSearchParams(`page=${bad}`), 'page', 1)).toBe(1)
    }

    // Custom max bound
    expect(readPositiveIntParam(new URLSearchParams('page=50'), 'page', 1, 20)).toBe(1)
    expect(readPositiveIntParam(new URLSearchParams('page=20'), 'page', 1, 20)).toBe(20)
  })

  it('readDateParam validates YYYY-MM-DD syntax and real calendar round-trips', () => {
    expect(readDateParam(new URLSearchParams('d=2025-02-28'), 'd')).toBe('2025-02-28')
    expect(readDateParam(new URLSearchParams('d=2024-02-29'), 'd')).toBe('2024-02-29')
    expect(readDateParam(new URLSearchParams('d=2025-01-01'), 'd')).toBe('2025-01-01')

    for (const bad of [
      '',
      '2025-99-99',
      '2025-02-30',
      '2025-02-29', // 2025 is not a leap year
      '2025-04-31',
      '2025-00-10',
      '2025-1-1',
      '2025/01/01',
      'not-a-date',
    ]) {
      expect(readDateParam(new URLSearchParams(`d=${bad}`), 'd')).toBe('')
    }
    expect(readDateParam(new URLSearchParams(''), 'd')).toBe('')
  })

  it('readBoolParam parses 1/true and 0/false and falls back otherwise', () => {
    expect(readBoolParam(new URLSearchParams('flag=1'), 'flag', false)).toBe(true)
    expect(readBoolParam(new URLSearchParams('flag=true'), 'flag', false)).toBe(true)
    expect(readBoolParam(new URLSearchParams('flag=0'), 'flag', true)).toBe(false)
    expect(readBoolParam(new URLSearchParams('flag=false'), 'flag', true)).toBe(false)
    expect(readBoolParam(new URLSearchParams('flag=yes'), 'flag', true)).toBe(true)
    expect(readBoolParam(new URLSearchParams(''), 'flag', false)).toBe(false)
  })

  it('readStringParam bounds length and defaults to empty string', () => {
    expect(readStringParam(new URLSearchParams('q=hello'), 'q')).toBe('hello')
    expect(readStringParam(new URLSearchParams(''), 'q')).toBe('')
    expect(readStringParam(new URLSearchParams('q=abcdefghij'), 'q', 5)).toBe('abcde')
  })
})

function PatchAndTextHarness() {
  const [searchParams, setSearchParams] = useSearchParams()
  const location = useLocation()
  const navigate = useNavigate()
  const { inputValue, value, setInputValue, commitNow } = useUrlTextParam(
    searchParams,
    setSearchParams,
    'q',
    { delay: 50, onCommitPatch: { page: null } },
  )
  return createElement(
    'div',
    null,
    createElement('input', {
      'aria-label': 'Query',
      value: inputValue,
      onChange: (e: React.ChangeEvent<HTMLInputElement>) => setInputValue(e.target.value),
    }),
    createElement('div', { 'data-testid': 'committed' }, value),
    createElement('div', { 'data-testid': 'location' }, location.search),
    createElement(
      'button',
      {
        type: 'button',
        onClick: () => patchSearchParams(setSearchParams, { tab: 'jira', drop: null, empty: '' }),
      },
      'Patch',
    ),
    createElement(
      'button',
      { type: 'button', onClick: () => commitNow('instant', { extra: 'yes' }) },
      'CommitNow',
    ),
    createElement(
      'button',
      { type: 'button', onClick: () => navigate('/?q=from-nav&session=keep') },
      'NavExternal',
    ),
    createElement('button', { type: 'button', onClick: () => navigate(-1) }, 'Back'),
  )
}

function renderHarness(initialEntry: string) {
  return render(
    createElement(
      MemoryRouter,
      { initialEntries: [initialEntry] },
      createElement(
        Routes,
        null,
        createElement(Route, { path: '/', element: createElement(PatchAndTextHarness) }),
      ),
    ),
  )
}

describe('patchSearchParams and useUrlTextParam', () => {
  it('patchSearchParams preserves unrelated keys and deletes null/empty keys', () => {
    renderHarness('/?session=abc&drop=1&empty=x')

    fireEvent.click(screen.getByRole('button', { name: 'Patch' }))
    expect(screen.getByTestId('location').textContent).toBe('?session=abc&tab=jira')
  })

  it('useUrlTextParam hydrates, debounces commits with onCommitPatch, and syncs on external navigation/Back', async () => {
    renderHarness('/?q=initial&page=3&session=keep')

    const input = screen.getByLabelText('Query') as HTMLInputElement
    expect(input.value).toBe('initial')
    expect(screen.getByTestId('committed').textContent).toBe('initial')

    fireEvent.change(input, { target: { value: 'typed' } })
    expect(input.value).toBe('typed')
    // Not committed yet before debounce
    expect(screen.getByTestId('committed').textContent).toBe('initial')

    await act(async () => {
      await new Promise((r) => setTimeout(r, 80))
    })

    expect(screen.getByTestId('committed').textContent).toBe('typed')
    // page=3 cleared by onCommitPatch, session=keep preserved
    expect(screen.getByTestId('location').textContent).toBe('?q=typed&session=keep')

    // External navigation updates both input and committed value immediately
    fireEvent.click(screen.getByRole('button', { name: 'NavExternal' }))
    expect(input.value).toBe('from-nav')
    expect(screen.getByTestId('committed').textContent).toBe('from-nav')

    // Browser Back restores previous URL value
    fireEvent.click(screen.getByRole('button', { name: 'Back' }))
    expect(input.value).toBe('typed')
    expect(screen.getByTestId('committed').textContent).toBe('typed')

    // commitNow writes immediately without waiting for debounce
    fireEvent.click(screen.getByRole('button', { name: 'CommitNow' }))
    expect(input.value).toBe('instant')
    expect(screen.getByTestId('committed').textContent).toBe('instant')
    expect(screen.getByTestId('location').textContent).toBe('?q=instant&session=keep&extra=yes')
  })
})
