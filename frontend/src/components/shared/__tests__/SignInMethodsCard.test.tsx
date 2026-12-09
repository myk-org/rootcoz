import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, expect, it, vi } from 'vitest'
import { SignInMethodsCard } from '@/components/shared/SignInMethodsCard'

const get = vi.fn()
const del = vi.fn()
const role = { value: 'reviewer' }
vi.mock('@/lib/auth', () => ({
  useAuth: () => ({ role: role.value }),
}))
vi.mock('@/lib/api', async (importActual) => ({
  ...(await importActual<typeof import('@/lib/api')>()),
  api: {
    get: (...args: unknown[]) => get(...args),
    delete: (...args: unknown[]) => del(...args),
  },
}))

function mockState(
  identities: unknown[],
  unlinkable: boolean,
  browserLogin = true,
) {
  get.mockImplementation((path: string) => {
    if (path === '/api/user/identities') {
      return Promise.resolve({ identities, unlinkable })
    }
    return Promise.resolve({
      browser_login: browserLogin,
      providers: [{ name: 'github', display_name: 'GitHub' }],
    })
  })
}

const ONLY_GOOGLE = [{ provider: 'google', email: null, created_at: '' }]

beforeEach(() => {
  role.value = 'reviewer'
  get.mockReset()
  del.mockReset()
  window.history.replaceState({}, '', '/settings')
})

it('lists connected providers with server-supplied display names, and says when none is connected', async () => {
  mockState([{ provider: 'corp-oidc', display_name: 'Corp SSO', email: 'a@corp.example', created_at: '' }], true)
  const first = render(<SignInMethodsCard />)

  expect(await screen.findByText('Corp SSO')).toBeTruthy()
  expect(screen.getByText('a@corp.example')).toBeTruthy()
  first.unmount()

  mockState([], true)
  render(<SignInMethodsCard />)
  expect(await screen.findByText(/no provider is connected yet/i)).toBeTruthy()
  expect(screen.queryByText(/loading/i)).toBeNull()
})

it('reports a failed load without also claiming to be loading', async () => {
  get.mockImplementation((path: string) =>
    path === '/api/user/identities'
      ? Promise.reject(new Error('network down'))
      : Promise.resolve({
          browser_login: true,
          providers: [{ name: 'github', display_name: 'GitHub' }],
        }),
  )
  render(<SignInMethodsCard />)

  expect(
    await screen.findByText(/could not load your sign-in methods/i),
  ).toBeTruthy()
  // "Loading…" promises something is still coming; after a failure nothing is.
  expect(screen.queryByText(/loading/i)).toBeNull()
  // Connect state is unknown until the list arrives.
  expect(screen.queryByRole('button', { name: /connect/i })).toBeNull()
  expect(screen.queryByText(/no provider is connected yet/i)).toBeNull()
})

it('offers to connect a provider that is not connected yet, through a same-origin POST form', async () => {
  mockState(ONLY_GOOGLE, true)
  render(<SignInMethodsCard />)

  // A real same-origin POST navigation, not a link: the security property is the
  // POST itself, which a cross-site navigation cannot trigger.
  const submit = await screen.findByRole('button', { name: /connect github/i })
  const form = submit.closest('form')
  expect(form?.method).toBe('post')
  expect(form?.getAttribute('action')).toBe(
    '/api/auth/sso/github/login?mode=link&next=%2Fsettings',
  )
  expect(submit.getAttribute('type')).toBe('submit')
  expect(screen.queryByRole('link', { name: /connect github/i })).toBeNull()
})

it('gates the connect button on the server browser-login flag', async () => {
  // `browser_login: false` means no public origin, so the link start answers 400
  // after the click. The provider is still configured — it is just CLI-only.
  mockState([], true, false)
  const noBrowser = render(<SignInMethodsCard />)

  expect(await screen.findByText(/browser sign-in is turned off/i)).toBeTruthy()
  expect(screen.getByText('rootcoz auth sso')).toBeTruthy()
  // CLI-only providers render neither a Connect button nor any connect link.
  expect(screen.queryByRole('button', { name: /connect/i })).toBeNull()
  expect(screen.queryByRole('link', { name: /connect/i })).not.toBeInTheDocument()
  noBrowser.unmount()

  mockState([], true, true)
  render(<SignInMethodsCard />)
  expect(await screen.findByRole('button', { name: /connect github/i })).toBeTruthy()
  expect(screen.queryByText(/browser sign-in is turned off/i)).toBeNull()
})

it.each([
  {
    name: 'the only sign-in method cannot be disconnected',
    unlinkable: false,
    reason: /only sign-in method/i,
    also: /ask an admin to issue an API key/i,
  },
  {
    name: 'a viewer is not offered the actions the server refuses',
    role: 'viewer',
    unlinkable: true,
    reason: /reviewer account is required/i,
    noConnect: true,
  },
])('shows $name as a disabled disconnect with its reason', async ({ role: asRole, unlinkable, reason, also, noConnect }) => {
  role.value = asRole ?? 'reviewer'
  mockState(ONLY_GOOGLE, unlinkable)
  render(<SignInMethodsCard />)

  await waitFor(() =>
    expect(
      (screen.getByRole('button', { name: /disconnect/i }) as HTMLButtonElement)
        .disabled,
    ).toBe(true),
  )
  expect(screen.getByText(reason)).toBeTruthy()
  if (also) expect(screen.getByText(also)).toBeTruthy()
  if (noConnect) expect(screen.queryByRole('link', { name: /connect/i })).toBeNull()
})

it('reports why a connect attempt came back refused', async () => {
  mockState([], true)
  window.history.replaceState({}, '', '/settings?sso_error=identity_conflict')
  render(<SignInMethodsCard />)

  expect(
    await screen.findByText(/already connected to a different user/i),
  ).toBeTruthy()
})

it('confirms before disconnecting the last SSO provider: cancel keeps it, confirm deletes it', async () => {
  mockState([{ provider: 'google', display_name: 'Google', email: 'a@example.com', created_at: '' }], true)
  render(<SignInMethodsCard />)

  await userEvent.click(await screen.findByRole('button', { name: /disconnect/i }))

  // Dialog appears with the last-SSO warning; nothing is deleted before a
  // confirmation.
  const dialog = screen.getByRole('dialog')
  expect(screen.getByText(/Disconnect Google\?/)).toBeTruthy()
  expect(screen.getByText(/only connected SSO provider/i)).toBeTruthy()
  // Real Unicode punctuation renders — never literal JSX \uXXXX escapes
  expect(dialog.textContent).toContain('API key — make sure')
  expect(dialog.textContent).toContain('don’t get locked out')
  expect(dialog.textContent).not.toContain('\\u')
  expect(del).not.toHaveBeenCalled()

  await userEvent.click(within(dialog).getByRole('button', { name: /cancel/i }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(del).not.toHaveBeenCalled()

  await userEvent.click(await screen.findByRole('button', { name: /disconnect/i }))
  del.mockResolvedValue({ ok: true })
  const second = screen.getByRole('dialog')
  await userEvent.click(within(second).getByRole('button', { name: /^disconnect$/i }))

  await waitFor(() => expect(del).toHaveBeenCalledWith('/api/user/identities/google'))
})

it('disconnects directly — with no dialog — when the user has 2+ SSO providers', async () => {
  mockState(
    [
      { provider: 'google', email: null, created_at: '' },
      { provider: 'github', email: null, created_at: '' },
    ],
    true,
  )
  del.mockResolvedValue({ ok: true })
  render(<SignInMethodsCard />)

  const [first] = await screen.findAllByRole('button', { name: /disconnect/i })
  await userEvent.click(first)

  // No dialog — api.delete called immediately
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(del).toHaveBeenCalledWith('/api/user/identities/google')
})
