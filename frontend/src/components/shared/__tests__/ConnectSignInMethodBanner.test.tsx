import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, expect, it, vi } from 'vitest'
import { ConnectSignInMethodBanner } from '@/components/shared/ConnectSignInMethodBanner'

const get = vi.fn()
vi.mock('@/lib/api', async (importActual) => ({
  ...(await importActual<typeof import('@/lib/api')>()),
  api: { get: (...args: unknown[]) => get(...args) },
}))

const auth = { authenticated: true, role: 'reviewer', username: 'reviewer1' }
vi.mock('@/lib/auth', () => ({ useAuth: () => auth }))

function mockApi(identities: unknown[], providers: unknown[], browserLogin = true) {
  get.mockImplementation((path: string) =>
    Promise.resolve(
      path === '/api/user/identities'
        ? { identities }
        : { providers, browser_login: browserLogin },
    ),
  )
}

const PROVIDERS = [{ name: 'google', display_name: 'Google' }]

function renderBanner() {
  return render(
    <MemoryRouter>
      <ConnectSignInMethodBanner />
    </MemoryRouter>,
  )
}

beforeEach(() => {
  auth.authenticated = true
  auth.role = 'reviewer'
  auth.username = 'reviewer1'
  get.mockReset()
  window.sessionStorage.clear()
})

it('suggests connecting a provider when none is linked', async () => {
  mockApi([], PROVIDERS)
  renderBanner()

  expect(await screen.findByText(/Connect Google in/i)).toBeTruthy()
})

it.each([
  { name: 'a provider is already linked', identities: [{ provider: 'github' }] },
  { name: 'the deployment has no SSO', providers: [] },
  // Not just "shows nothing": the viewer's browser never asks the server.
  { name: 'the user is a viewer, who cannot connect one', role: 'viewer', notFetched: true },
  { name: 'the visitor is unauthenticated', authenticated: false, notFetched: true },
  {
    // The providers are configured, but the deployment has no public origin:
    // the link from here would reach a login start that refuses. The Settings
    // card is where that state is explained, so the dashboard prompts nothing.
    name: 'the server has no browser sign-in',
    browserLogin: false,
  },
  // No username means no key to attribute a dismissal to, so nothing is
  // fetched and nothing is stored.
  { name: 'the signed-in username is not known', username: '', notFetched: true, expectNoStorage: true },
])('says nothing when $name', async ({ identities, providers, browserLogin, role, authenticated, username, notFetched, expectNoStorage }) => {
  const oldRole = auth.role
  if (role) auth.role = role
  if (authenticated === false) auth.authenticated = false
  if (username !== undefined) auth.username = username
  mockApi(identities ?? [], providers ?? PROVIDERS, browserLogin ?? true)
  renderBanner()

  if (notFetched) await waitFor(() => expect(get).not.toHaveBeenCalled())
  else await waitFor(() => expect(get).toHaveBeenCalled())
  expect(screen.queryByText(/Connect Google in/i)).toBeNull()
  if (expectNoStorage) expect(window.sessionStorage.length).toBe(0)
  auth.role = oldRole
  auth.authenticated = true
})

it('stops prompting when the role drops to viewer while mounted', async () => {
  // The effect skips a viewer, but state set by an earlier render must not keep
  // the prompt on screen for someone whose connect would now be refused.
  mockApi([], PROVIDERS)
  const view = renderBanner()
  await screen.findByText(/Connect Google in/i)

  auth.role = 'viewer'
  view.rerender(
    <MemoryRouter>
      <ConnectSignInMethodBanner />
    </MemoryRouter>,
  )

  await waitFor(() =>
    expect(screen.queryByText(/Connect Google in/i)).toBeNull(),
  )
})

it.each([
  { name: 'the same user' },
  { name: 'a different user', otherUser: 'bob', promptedAgain: true },
])('stays dismissed for the session — for $name', async ({ otherUser, promptedAgain }) => {
  auth.username = 'alice'
  mockApi([], PROVIDERS)
  const first = renderBanner()
  await screen.findByText(/Connect Google in/i)

  await userEvent.click(screen.getByRole('button', { name: /dismiss/i }))
  expect(screen.queryByText(/Connect Google in/i)).toBeNull()
  first.unmount()
  // Dismissals live under a key scoped per user, never an unscoped one.
  expect(window.sessionStorage.getItem('rootcoz-connect-banner-dismissed')).toBeNull()
  expect(window.sessionStorage.getItem('rootcoz-connect-banner-dismissed:alice')).toBe('true')

  // A fresh mount in the same session stays quiet — and it *did* fetch, so
  // this asserts the stored dismissal rather than a request that never settled.
  get.mockClear()
  if (otherUser) auth.username = otherUser
  renderBanner()
  await waitFor(() => expect(get).toHaveBeenCalled())
  if (promptedAgain) expect(await screen.findByText(/Connect Google in/i)).toBeTruthy()
  else expect(screen.queryByText(/Connect Google in/i)).toBeNull()
})
