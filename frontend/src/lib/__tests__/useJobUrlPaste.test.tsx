import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation, useNavigationType } from 'react-router-dom'
import { useJobUrlPaste, type PastedJobNavigationState } from '../useJobUrlPaste'

const mockAuth = {
  username: 'alice',
  isAdmin: false,
  isOperator: true,
  canViewReports: true,
  canUseServerProviders: false,
  canUseFreeProviders: false,
  role: 'operator',
  loading: false,
  authenticated: true,
  login: vi.fn(),
  logout: vi.fn(),
  refreshAuth: vi.fn(),
}

vi.mock('@/lib/auth', () => ({
  useAuth: () => mockAuth,
}))

function PasteHost({ children }: { children?: React.ReactNode }) {
  useJobUrlPaste()
  const location = useLocation()
  const navType = useNavigationType()
  const state = location.state as PastedJobNavigationState | null
  return (
    <div>
      <div data-testid="pathname">{location.pathname}</div>
      <div data-testid="nav-type">{navType}</div>
      <div data-testid="paste-id">{state?.pasteId ?? ''}</div>
      <div data-testid="pasted-job">{state?.pastedJob ? JSON.stringify(state.pastedJob) : ''}</div>
      {children}
    </div>
  )
}

function dispatchPaste(target: EventTarget, text: string) {
  const event = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent
  Object.defineProperty(event, 'clipboardData', {
    value: {
      getData: (type: string) => (type === 'text/plain' ? text : ''),
    },
  })
  act(() => {
    target.dispatchEvent(event)
  })
  return event
}

function renderHost(initialPath = '/', children?: React.ReactNode) {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <Routes>
        <Route path="*" element={<PasteHost>{children}</PasteHost>} />
      </Routes>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  mockAuth.authenticated = true
  mockAuth.loading = false
  mockAuth.isOperator = true
  mockAuth.isAdmin = false
  mockAuth.role = 'operator'
})

describe('useJobUrlPaste', () => {
  it('navigates operator to /new-analysis with parsed Jenkins job and prevents default', () => {
    renderHost('/')
    const event = dispatchPaste(window, 'https://jenkins.example.com/job/my-job/42/console')

    expect(event.defaultPrevented).toBe(true)
    expect(screen.getByTestId('pathname').textContent).toBe('/new-analysis')
    expect(screen.getByTestId('nav-type').textContent).toBe('PUSH')
    expect(screen.getByTestId('paste-id').textContent).not.toBe('')
    expect(JSON.parse(screen.getByTestId('pasted-job').textContent || '{}')).toEqual({
      type: 'jenkins',
      jenkinsUrl: 'https://jenkins.example.com',
      jobName: 'my-job',
      buildNumber: 42,
    })
  })

  it('navigates admin to /new-analysis with parsed Prow job', () => {
    mockAuth.isAdmin = true
    mockAuth.isOperator = true
    mockAuth.role = 'admin'
    renderHost('/history')

    const event = dispatchPaste(
      window,
      'https://prow.ci.kubevirt.io/view/gs/kubevirt-prow/logs/periodic-e2e/2072664659076321280',
    )

    expect(event.defaultPrevented).toBe(true)
    expect(screen.getByTestId('pathname').textContent).toBe('/new-analysis')
    expect(JSON.parse(screen.getByTestId('pasted-job').textContent || '{}')).toEqual({
      type: 'prow',
      prowUrl: 'https://prow.ci.kubevirt.io',
      gcsBucket: 'kubevirt-prow',
      gcsPrefix: 'logs/periodic-e2e/2072664659076321280',
      prowJobName: 'periodic-e2e',
      buildId: '2072664659076321280',
    })
  })

  it.each([
    { label: 'viewer', patch: { isOperator: false, role: 'viewer' } },
    { label: 'reviewer', patch: { isOperator: false, role: 'reviewer' } },
    { label: 'unauthenticated', patch: { authenticated: false, isOperator: false } },
    { label: 'loading auth', patch: { loading: true, isOperator: true } },
  ])('does not navigate or prevent default for $label', ({ patch }) => {
    Object.assign(mockAuth, patch)
    renderHost('/')

    const event = dispatchPaste(window, 'https://jenkins.example.com/job/my-job/42/')

    expect(event.defaultPrevented).toBe(false)
    expect(screen.getByTestId('pathname').textContent).toBe('/')
  })

  it('ignores pastes inside input, textarea, select, contenteditable (and child nodes), and role=textbox', () => {
    renderHost(
      '/',
      <div>
        <input data-testid="input" />
        <textarea data-testid="textarea" />
        <select data-testid="select">
          <option value="a">A</option>
        </select>
        <div data-testid="ce" contentEditable suppressContentEditableWarning>
          <span data-testid="ce-child">hello</span>
        </div>
        <div data-testid="textbox" role="textbox" tabIndex={0} />
      </div>,
    )

    const url = 'https://jenkins.example.com/job/my-job/42/'
    for (const id of ['input', 'textarea', 'select', 'ce', 'ce-child', 'textbox']) {
      const target = screen.getByTestId(id)
      const event = dispatchPaste(target, url)
      expect(event.defaultPrevented).toBe(false)
      expect(screen.getByTestId('pathname').textContent).toBe('/')
    }

    // Also verify text node child of contenteditable
    const textNode = screen.getByTestId('ce-child').firstChild!
    const textEvent = dispatchPaste(textNode, url)
    expect(textEvent.defaultPrevented).toBe(false)
    expect(screen.getByTestId('pathname').textContent).toBe('/')

    // Also verify activeElement guard when event is dispatched on window while input is focused
    screen.getByTestId('input').focus()
    const focusedEvent = dispatchPaste(window, url)
    expect(focusedEvent.defaultPrevented).toBe(false)
    expect(screen.getByTestId('pathname').textContent).toBe('/')
  })

  it('ignores pastes when an open dialog is mounted', () => {
    renderHost(
      '/',
      <div role="dialog" data-state="open">
        Dialog body
      </div>,
    )

    const event = dispatchPaste(window, 'https://jenkins.example.com/job/my-job/42/')
    expect(event.defaultPrevented).toBe(false)
    expect(screen.getByTestId('pathname').textContent).toBe('/')
  })

  it('does not navigate or prevent default for arbitrary text or non-job URLs', () => {
    renderHost('/')

    const e1 = dispatchPaste(window, 'hello world')
    expect(e1.defaultPrevented).toBe(false)
    expect(screen.getByTestId('pathname').textContent).toBe('/')

    const e2 = dispatchPaste(window, 'https://example.com/docs/getting-started')
    expect(e2.defaultPrevented).toBe(false)
    expect(screen.getByTestId('pathname').textContent).toBe('/')
  })

  it('navigates with replace: true and a new pasteId when already on /new-analysis', () => {
    renderHost('/new-analysis')

    dispatchPaste(window, 'https://jenkins.example.com/job/first-job/1/')
    expect(screen.getByTestId('nav-type').textContent).toBe('REPLACE')
    const firstId = screen.getByTestId('paste-id').textContent
    expect(firstId).not.toBe('')

    dispatchPaste(window, 'https://jenkins.example.com/job/second-job/2/')
    expect(screen.getByTestId('nav-type').textContent).toBe('REPLACE')
    const secondId = screen.getByTestId('paste-id').textContent
    expect(secondId).not.toBe('')
    expect(secondId).not.toBe(firstId)
    expect(JSON.parse(screen.getByTestId('pasted-job').textContent || '{}')).toEqual({
      type: 'jenkins',
      jenkinsUrl: 'https://jenkins.example.com',
      jobName: 'second-job',
      buildNumber: 2,
    })
  })
})
