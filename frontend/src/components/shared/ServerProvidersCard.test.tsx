import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { api, ApiError } from '@/lib/api'
import { resetProviderCatalogCache } from '@/lib/providerCatalog'
import { ServerProvidersCard } from './ServerProvidersCard'

Element.prototype.scrollIntoView = vi.fn()

vi.mock('@/lib/api', () => ({
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  extractApiDetail: (err: unknown) => {
    const detail = (err as { body?: { detail?: unknown } } | null)?.body?.detail
    return typeof detail === 'string' ? detail : null
  },
  ApiError: class ApiError extends Error {
    status: number
    statusText: string
    body: unknown
    constructor(status: number, statusText: string, body: unknown) {
      super(`API error ${status}: ${statusText}`)
      this.name = 'ApiError'
      this.status = status
      this.statusText = statusText
      this.body = body
    }
  },
}))
vi.mock('@/lib/providerCatalog', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/providerCatalog')>()
  return {
    ...actual,
    resetProviderCatalogCache: vi.fn(),
    useProviderCatalog: () => ({
      providers: {
        gemini: [
          { id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro' },
          { id: 'gemini-2.5-flash', name: 'Flash' },
        ],
        openai: [{ id: 'gpt-4o', name: 'GPT-4o' }],
        // Mixed-case catalog ID, exposed folded with its exact-case original.
        enmaas: [{ id: 'enmaas-f1', name: 'F1' }],
      },
      originalIds: { enmaas: 'EnMaaS' },
      providerStatus: {},
    }),
  }
})

const get = vi.mocked(api.get)
const post = vi.mocked(api.post)
const put = vi.mocked(api.put)
const del = vi.mocked(api.delete)

type Model = { id: string; name?: string; included: boolean; free: boolean }
type Provider = { provider: string; has_key: boolean; verified: boolean; supports_key: boolean; can_refresh_models?: boolean; has_deployment_credential?: boolean; holds_credential?: boolean; key_scoped?: boolean; key_scoped_status?: string | null; key_scoped_source?: 'deployment' | 'stored' | null; models: Model[] }

function providersState(): Provider[] {
  return [
    {
      provider: 'gemini',
      has_key: true,
      verified: true,
      supports_key: true,
      models: [
        { id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro', included: true, free: false },
        { id: 'gemini-2.5-flash', name: 'Flash', included: false, free: false },
        { id: 'gemini-2.0', name: '', included: false, free: false },
      ],
    },
  ]
}

/** Un-keyed catalog entry — the server-providers list returns one per catalog provider. */
function catalogEntry(provider: string, supports_key: boolean, can_refresh_models?: boolean): Provider {
  return { provider, has_key: false, verified: false, supports_key, can_refresh_models, models: [] }
}

/** Registry-only entry: no key, no deployment listing, no models — addable, never a row. */
function registryEntry(provider: string): Provider {
  return { ...catalogEntry(provider, true), key_scoped_source: null }
}

/** Keyless provider running on the deployment's credential — a row with Store API key. */
function deploymentEntry(provider: string, supports_key = true, can_refresh_models?: boolean, models: Model[] = []): Provider {
  return { ...catalogEntry(provider, supports_key, can_refresh_models), has_deployment_credential: true, key_scoped_source: 'deployment', models }
}

/** Every catalog provider, all accepting session keys — the default addable state. */
function keyableState(): Provider[] {
  return [catalogEntry('gemini', true), catalogEntry('openai', true), catalogEntry('enmaas', true)]
}

/** Keyed gemini row + keyless openai on deployment credentials — what the Store/Edit key dialogs act on. */
function keyDialogState(): Provider[] {
  return [providersState()[0], deploymentEntry('openai')]
}

async function openStoreDialog(user: ReturnType<typeof userEvent.setup>, provider = 'openai') {
  await user.click(await screen.findByRole('button', { name: `Store ${provider} API key` }))
  return screen.findByRole('dialog')
}

async function openEditDialog(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole('button', { name: 'Edit gemini key' }))
  return screen.findByRole('dialog')
}

/** GET response shape: {providers: [...]} — the real backend envelope. */
function listResult(providers: Provider[]) {
  return { providers } as never
}

beforeEach(() => {
  vi.clearAllMocks()
  get.mockResolvedValue(listResult(providersState()))
  // Real add/rotate response: HTTP 200 with ok true/false, not a throw.
  post.mockResolvedValue({ ok: true, outcome: 'accepted' } as never)
  put.mockResolvedValue({} as never)
  del.mockResolvedValue({ ok: true } as never)
})

async function openModels(user: ReturnType<typeof userEvent.setup>) {
  render(<ServerProvidersCard />)
  await screen.findByRole('list', { name: 'Configured server providers' })
  await user.click(screen.getByRole('button', { name: 'gemini models' }))
  await screen.findByRole('checkbox', { name: 'Select all' })
}

describe('ServerProvidersCard add flow gate', () => {
  it('keeps Add disabled until the provider test passes, invalidates the test on key change, then finishes the add', async () => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult(keyableState()))
    render(<ServerProvidersCard />)

    await user.click(await screen.findByRole('combobox', { name: 'Provider' }))
    await user.click(await screen.findByRole('option', { name: 'openai' }))
    await user.click(screen.getByRole('combobox', { name: 'Verification model' }))
    await user.click(await screen.findByRole('option', { name: /gpt-4o/ }))
    await user.type(screen.getByLabelText('API key'), 'sk-test')

    const addButton = screen.getByRole('button', { name: '+ Add provider' })
    expect(addButton).toBeDisabled()
    expect(post).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: 'Test provider' }))
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith('/api/admin/server-providers', {
        provider: 'openai',
        api_key: 'sk-test', // pragma: allowlist secret
        verification_model: 'gpt-4o',
      }),
    )
    expect(await screen.findByRole('status')).toHaveTextContent('Provider verified')
    expect(addButton).toBeEnabled()

    // A passed test is only valid for the exact key that passed it
    await user.type(screen.getByLabelText('API key'), '2')
    expect(addButton).toBeDisabled()
    await user.click(screen.getByRole('button', { name: 'Test provider' }))
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Provider verified'))
    expect(addButton).toBeEnabled()

    await user.click(addButton)
    expect(await screen.findByRole('status')).toHaveTextContent('Server provider added.')
    // Form reset: the provider picker starts empty again
    expect(screen.getByRole('combobox', { name: 'Provider' })).toHaveValue('')
  })

  it.each([
    {
      name: 'a failed verification keeps Add disabled and clears the key',
      noModels: false,
      fail: () => post.mockRejectedValueOnce(new Error('verification failed') as never),
      expectAlert: 'Provider verification failed',
      keyCleared: true,
    },
    {
      name: "an ok:false rejected key reports the server message without verifying",
      noModels: false,
      fail: () => post.mockResolvedValueOnce({
        ok: false,
        outcome: 'rejected',
        message: 'Check the key and selected model; existing credential unchanged.',
      } as never),
      expectAlert: 'Check the key and selected model',
      noStatus: true,
    },
    {
      name: 'an ok:false without a message falls back to the outcome',
      noModels: false,
      fail: () => post.mockResolvedValueOnce({ ok: false, outcome: 'inconclusive' } as never),
      expectAlert: 'Key inconclusive',
    },
    {
      name: 'a failed zero-model test keeps Add disabled',
      noModels: true,
      fail: () => post.mockRejectedValueOnce(new Error('verification failed') as never),
      expectAlert: 'Provider verification failed',
    },
  ])('$name', async ({ noModels, fail, expectAlert, keyCleared, noStatus }) => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult(
      noModels ? [...keyableState(), registryEntry('vertex-claude')] : keyableState(),
    ))
    fail()
    render(<ServerProvidersCard />)

    await user.click(await screen.findByRole('combobox', { name: 'Provider' }))
    await user.click(await screen.findByRole('option', { name: noModels ? 'vertex-claude' : 'openai' }))
    // With catalog models, the test only runs once a model names one
    if (!noModels) await user.type(screen.getByRole('combobox', { name: 'Verification model' }), 'manual-model')
    await user.type(screen.getByLabelText('API key'), 'sk-bad')
    await user.click(screen.getByRole('button', { name: 'Test provider' }))

    expect(await screen.findByRole('alert')).toHaveTextContent(expectAlert)
    expect(screen.getByRole('button', { name: '+ Add provider' })).toBeDisabled()
    if (keyCleared) expect(screen.getByLabelText('API key')).toHaveValue('')
    if (noStatus) expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it('submits a mixed-case catalog provider ID verbatim', async () => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult(keyableState()))
    render(<ServerProvidersCard />)

    // The picker offers the catalog's exact-case ID, not the folded key
    await user.click(await screen.findByRole('combobox', { name: 'Provider' }))
    await user.click(await screen.findByRole('option', { name: 'EnMaaS' }))
    await user.type(screen.getByRole('combobox', { name: 'Verification model' }), 'enmaas-f1')
    await user.type(screen.getByLabelText('API key'), 'sk-test')

    await user.click(screen.getByRole('button', { name: 'Test provider' }))
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith('/api/admin/server-providers', {
        provider: 'EnMaaS',
        api_key: 'sk-test', // pragma: allowlist secret
        verification_model: 'enmaas-f1',
      }),
    )
    expect(await screen.findByRole('status')).toHaveTextContent('Provider verified')
  })

  it.each([
    {
      name: 'with no models to choose from, the server discovers one and the model does not gate the test',
      noModels: true,
    },
    {
      name: 'with models to choose from, the model gates the test',
      noModels: false,
    },
  ])('$name', async ({ noModels }) => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult(
      noModels ? [...keyableState(), registryEntry('vertex-claude')] : keyableState(),
    ))
    render(<ServerProvidersCard />)

    await user.click(await screen.findByRole('combobox', { name: 'Provider' }))
    await user.click(await screen.findByRole('option', { name: noModels ? 'vertex-claude' : 'openai' }))

    const testButton = screen.getByRole('button', { name: 'Test provider' })
    if (noModels) {
      // Nothing to pick: the discovery hint replaces the manual-ID hint and the
      // model no longer gates the test — the key still does.
      expect(screen.getByText(/a model will be discovered from the credential/)).toBeInTheDocument()
      expect(screen.queryByText(/enter its ID manually/)).not.toBeInTheDocument()
      expect(testButton).toBeDisabled()

      await user.type(screen.getByLabelText('API key'), 'sk-test')
      expect(testButton).toBeEnabled()
      await user.click(testButton)

      // verification_model is omitted entirely — never sent empty
      await waitFor(() =>
        expect(post).toHaveBeenCalledWith('/api/admin/server-providers', {
          provider: 'vertex-claude',
          api_key: 'sk-test', // pragma: allowlist secret
        }),
      )
      expect(await screen.findByRole('status')).toHaveTextContent('Provider verified')
      expect(screen.getByRole('button', { name: '+ Add provider' })).toBeEnabled()
    } else {
      expect(screen.getByText(/enter its ID manually/)).toBeInTheDocument()
      expect(screen.queryByText(/a model will be discovered from the credential/)).not.toBeInTheDocument()

      await user.type(screen.getByLabelText('API key'), 'sk-test')
      expect(testButton).toBeDisabled()
    }
  })
})

describe('ServerProvidersCard provider list', () => {
  it('lists keyless providers with a deployment-credentials hint and no key controls; not offered in Find a provider', async () => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult([
      deploymentEntry('gemini'),
      { provider: 'openai', has_key: true, verified: true, supports_key: true, models: [] },
      registryEntry('anthropic'),
    ]))
    render(<ServerProvidersCard />)

    // gemini has no stored key: still listed (deployment credentials), but
    // without rotate/remove buttons or a verified state
    expect(await screen.findByText('gemini')).toBeInTheDocument()
    expect(screen.getByText('Deployment credentials')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Edit gemini key' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Remove gemini' })).not.toBeInTheDocument()
    expect(screen.queryByText('Unverified')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Edit openai key' })).toBeInTheDocument()

    // Both rows already own their key action — only the unconfigured registry
    // provider is left to add.
    await user.click(screen.getByRole('combobox', { name: 'Provider' }))
    expect(await screen.findByRole('option', { name: 'anthropic' })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'gemini' })).not.toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'openai' })).not.toBeInTheDocument()
  })

  it.each([
    {
      name: 'the deployment listing source is hinted without implying a stored key',
      state: (): Provider[] => [
        { provider: 'EnMaaS', has_key: false, verified: false, supports_key: false, has_deployment_credential: true, key_scoped_source: 'deployment', models: [] },
      ],
      expect: async (user: ReturnType<typeof userEvent.setup>) => {
        const hint = await screen.findByText('Listing from deployment credential')
        // has_key is false for deployment credentials — no verified/stored-key state
        expect(screen.getByText('Deployment credentials')).toBeInTheDocument()
        expect(screen.queryByText('Verified')).not.toBeInTheDocument()
        expect(screen.queryByRole('button', { name: 'Edit EnMaaS key' })).not.toBeInTheDocument()

        await user.hover(hint)
        expect(await screen.findByRole('tooltip')).toHaveTextContent(
          'Model list is verified live against the deployment-provided key — no key is stored here.',
        )
      },
    },
    {
      name: 'stored and null listing sources show no deployment hint',
      state: (): Provider[] => [
        { ...providersState()[0], key_scoped_source: 'stored' },
        { provider: 'openai', has_key: true, verified: true, supports_key: true, key_scoped_source: null, models: [] },
      ],
      expect: async () => {
        await screen.findByText('gemini')
        expect(screen.queryByText('Listing from deployment credential')).not.toBeInTheDocument()
      },
    },
    {
      name: 'an unavailable key-scoped listing keeps the stale-capture warning beside the badge (#350 r3)',
      state: (): Provider[] => [
        { ...providersState()[0], key_scoped: true, key_scoped_status: 'unavailable', key_scoped_source: 'stored' },
      ],
      expect: async () => {
        await screen.findByText('gemini')
        expect(screen.getByText('Key-scoped')).toBeInTheDocument()
        expect(screen.getByText('listing failed — showing last capture')).toBeInTheDocument()
        expect(screen.queryByText('Listing from deployment credential')).not.toBeInTheDocument()
        expect(screen.getByTitle('Model listing failed — showing the last captured list; try Refresh models')).toBeInTheDocument()
      },
    },
    {
      name: 'a key-scoped provider is badged while a keyed provider without a listing falls back to the static catalog (#350)',
      state: () => [
        { ...providersState()[0], key_scoped: true },
        { provider: 'openai', has_key: true, verified: true, supports_key: true, key_scoped: false, models: [] },
      ],
      expect: async () => {
        await screen.findByText('gemini')
        // One badge for the key-scoped provider, one hint for the keyed
        // provider without a captured listing — nothing else renders either.
        expect(screen.getAllByText('Key-scoped')).toHaveLength(1)
        expect(screen.getAllByText('static catalog')).toHaveLength(1)
      },
    },
    {
      name: 'a failed listing is hinted differently from a missing listing endpoint (#350 r2)',
      state: () => [
        { ...providersState()[0], key_scoped: false, key_scoped_status: 'unavailable' },
        { provider: 'openai', has_key: true, verified: true, supports_key: true, key_scoped: false, key_scoped_status: 'unsupported', models: [] },
      ],
      expect: async () => {
        await screen.findByText('gemini')
        expect(screen.getAllByText('listing failed')).toHaveLength(1)
        expect(screen.getAllByText('static catalog')).toHaveLength(1)
        // The failed-listing hint points at Refresh models as the remedy.
        expect(screen.getByTitle('Model listing failed — try Refresh models; until then selection uses the static catalog')).toBeInTheDocument()
      },
    },
  ])('$name', async ({ state, expect }) => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult(state()))
    render(<ServerProvidersCard />)
    await expect(user)
  })

  it.each([
    {
      name: 'success with the stored key reports the refreshed count and refetches (#350)',
      refreshResponse: () => post.mockResolvedValue({ ok: true, status: 'supported', model_count: 2 } as never),
      expectStatus: 'Refreshed key-scoped models for gemini: 2 model(s).',
      refetches: true,
    },
    {
      name: 'an unavailable refreshed listing reports the catalog fallback (#350)',
      refreshResponse: () => post.mockResolvedValue({ ok: true, status: 'unavailable', model_count: 0 } as never),
      expectStatus: 'Key-scoped listing unavailable for gemini; selection uses the static catalog.',
    },
    {
      name: 'a refresh that fails over an existing snapshot reports the kept listing (#350 r3)',
      snapshot: true,
      refreshResponse: () => post.mockResolvedValue({ ok: true, status: 'unavailable', model_count: 0 } as never),
      expectStatus: 'Key-scoped listing unavailable for gemini; the previous captured listing is still in use.',
    },
    {
      name: 'a failed refresh request shows an alert (#350)',
      refreshResponse: () => post.mockRejectedValueOnce(new Error('boom')),
      expectAlert: 'Could not refresh models',
    },
  ])('model-list refresh: $name', async ({ snapshot, refreshResponse, expectStatus, expectAlert, refetches }) => {
    const user = userEvent.setup()
    if (snapshot) {
      get.mockResolvedValueOnce(listResult([providersState()[0]]))
        .mockResolvedValueOnce(listResult([
          { ...providersState()[0], key_scoped: true, key_scoped_status: 'unavailable' },
        ]))
    } else {
      get.mockResolvedValue(listResult([providersState()[0]]))
    }
    refreshResponse()
    render(<ServerProvidersCard />)

    await user.click(await screen.findByRole('button', { name: 'Refresh gemini models' }))
    expect(post).toHaveBeenCalledWith('/api/admin/server-providers/gemini/refresh-models')

    if (expectAlert) {
      expect(await screen.findByRole('alert')).toHaveTextContent(expectAlert)
    } else {
      expect(await screen.findByRole('status')).toHaveTextContent(expectStatus!)
      // The list is refetched and the notice reports on the fresh state.
      if (refetches) expect(get).toHaveBeenCalledTimes(2)
    }
  })

  it('renders every model of a full deployment listing (#372: 23 for EnMaaS)', async () => {
    const user = userEvent.setup()
    const models = Array.from({ length: 23 }, (_, i) => ({
      id: `enmaas-model-${i + 1}`,
      name: `EnMaaS Model ${i + 1}`,
      included: true,
      free: false,
    }))
    get.mockResolvedValue(listResult([
      { provider: 'EnMaaS', has_key: false, verified: false, supports_key: false, has_deployment_credential: true, key_scoped_source: 'deployment', models },
    ]))
    render(<ServerProvidersCard />)

    expect(await screen.findByRole('button', { name: 'EnMaaS models' })).toHaveTextContent('Models (23 of 23)')
    await user.click(screen.getByRole('button', { name: 'EnMaaS models' }))
    await screen.findByRole('checkbox', { name: 'Select all' })

    // Select all + one checkbox per model — no slicing anywhere
    expect(screen.getAllByRole('checkbox')).toHaveLength(24)
    expect(screen.getByRole('checkbox', { name: 'enmaas-model-1' })).toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: 'enmaas-model-23' })).toBeInTheDocument()
  })

  it('gives keyless providers model selection and free management without key buttons', async () => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult([
      deploymentEntry('vertex-claude', false, undefined, [
        { id: 'claude-x', name: 'Claude X', included: true, free: true },
        { id: 'claude-y', name: 'Claude Y', included: false, free: false },
      ]),
    ]))
    render(<ServerProvidersCard />)

    expect(await screen.findByText('vertex-claude')).toBeInTheDocument()
    expect(screen.getByText('Deployment credentials')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Edit vertex-claude key' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Remove vertex-claude' })).not.toBeInTheDocument()

    // Model scoping works
    await user.click(screen.getByRole('button', { name: 'vertex-claude models' }))
    await screen.findByRole('checkbox', { name: 'Select all' })
    expect(screen.getByRole('checkbox', { name: 'claude-x' })).toBeChecked()
    await user.click(screen.getByRole('checkbox', { name: 'claude-y' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/server-providers/vertex-claude/models', {
        models: [
          { id: 'claude-x', name: 'Claude X', included: true, free: true },
          { id: 'claude-y', name: 'Claude Y', included: true, free: false },
        ],
      }),
    )

    // Free pairs stay visible and removable
    const pill = screen.getByRole('button', { name: 'Toggle claude-x free' })
    expect(pill).toHaveAttribute('aria-pressed', 'true')
    await user.click(pill)
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/server-providers/vertex-claude/models', {
        models: [
          { id: 'claude-x', name: 'Claude X', included: true, free: false },
          { id: 'claude-y', name: 'Claude Y', included: true, free: false },
        ],
      }),
    )
    expect(screen.getByRole('button', { name: 'Toggle claude-x free' })).toHaveAttribute('aria-pressed', 'false')
  })

  it.each([
    {
      name: 'never offers catalog providers that cannot take session keys',
      state: () => [catalogEntry('gemini', false), catalogEntry('openai', true)],
      offered: ['openai'],
      notOffered: ['gemini'],
    },
    {
      name: 'offers a registry-only key-capable provider with free-text model entry',
      state: () => [registryEntry('anthropic')],
      offered: ['anthropic'],
      freeTextModel: 'anthropic',
    },
    {
      name: 'does not offer a registry-only provider that cannot take session keys',
      state: () => [catalogEntry('anthropic', false), registryEntry('openai')],
      offered: ['openai'],
      notOffered: ['anthropic'],
    },
    {
      name: 'does not offer a provider that already has a stored key (Edit instead)',
      state: () => [
        { provider: 'anthropic', has_key: true, verified: true, supports_key: true, models: [] },
        catalogEntry('openai', true),
      ],
      editKeyRow: 'anthropic',
      offered: ['openai'],
      notOffered: ['anthropic'],
    },
    {
      name: 'lists a provider present in both the catalog and the listing exactly once',
      state: () => [registryEntry('openai'), registryEntry('anthropic')],
      singleOptions: ['openai', 'anthropic'],
    },
    {
      name: 'renders no row for a registry-only provider but still offers it in Find a provider',
      state: () => [registryEntry('anthropic')],
      emptyState: true,
      offered: ['anthropic'],
    },
    {
      name: 'keeps a keyless catalog provider with models addable instead of making it a row (#380)',
      state: () => [{
        ...catalogEntry('openai', true, true),
        models: [{ id: 'gpt-4o', name: 'GPT-4o', included: true, free: false }],
      }],
      emptyState: true,
      offered: ['openai'],
    },
    {
      name: 'offers Store API key for a deployment credential without a captured listing (#380)',
      state: () => [
        { ...catalogEntry('openai', true), has_deployment_credential: true, key_scoped_source: null },
        registryEntry('anthropic'),
      ],
      storeKeyRow: 'openai',
      noListingHint: true,
      offered: ['anthropic'],
      notOffered: ['openai'],
    },
    {
      name: 'shows a sidecar-declared credential as a row without key controls (#586)',
      state: () => [
        { ...catalogEntry('sidecaronly', false), holds_credential: true },
        { ...catalogEntry('catalagonly', true), holds_credential: false },
      ],
      sidecarRow: 'sidecaronly',
      offered: ['catalagonly'],
      notOffered: ['sidecaronly'],
    },
    {
      name: 'keeps a key-capable sidecar-keyed provider addable for a RootCoz key (#586)',
      state: () => [{ ...catalogEntry('sidecaronly', true), holds_credential: true }],
      offered: ['sidecaronly'],
    },
    {
      name: 'does not offer a deployment-credential row; its row actions stay (de-duplication)',
      state: () => [deploymentEntry('openai', true, true), registryEntry('anthropic')],
      storeKeyRow: 'openai',
      refreshRow: 'openai',
      offered: ['anthropic'],
      notOffered: ['openai'],
    },
    {
      name: 'still offers a catalog provider whose only models are unbacked by a credential (#380)',
      state: () => [
        { ...catalogEntry('openai', true, true), models: [{ id: 'gpt-4o', name: 'GPT-4o', included: true, free: false }] },
        registryEntry('anthropic'),
      ],
      emptyState: true,
      offered: ['anthropic', 'openai'],
    },
  ])('Find a provider: $name', async ({ state, offered = [], notOffered = [], singleOptions, freeTextModel, editKeyRow, emptyState, storeKeyRow, refreshRow, sidecarRow, noListingHint }) => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult(state()))
    render(<ServerProvidersCard />)

    if (editKeyRow) {
      expect(await screen.findByRole('button', { name: `Edit ${editKeyRow} key` })).toBeInTheDocument()
    }
    if (storeKeyRow) {
      expect(await screen.findByRole('button', { name: `Store ${storeKeyRow} API key` })).toBeInTheDocument()
    }
    if (refreshRow) {
      expect(screen.getByRole('button', { name: `Refresh ${refreshRow} models` })).toBeInTheDocument()
    }
    if (sidecarRow) {
      // The sidecar's models.json apiKey holds the credential: a row with its
      // own badge, but no stored key to edit, refresh or promote here.
      const list = await screen.findByRole('list', { name: 'Configured server providers' })
      expect(within(list).getByText(sidecarRow)).toBeInTheDocument()
      expect(screen.getByText('Sidecar credentials')).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /Store .* API key/ })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /Edit .* key/ })).not.toBeInTheDocument()
      expect(screen.queryByText('Deployment credentials')).not.toBeInTheDocument()
    }
    if (emptyState) {
      // Nothing in play: no row, no misleading Deployment credentials badge or
      // Store API key button that would 404 — just the empty state.
      expect(await screen.findByText('No server providers configured.')).toBeInTheDocument()
      expect(screen.queryByRole('list', { name: 'Configured server providers' })).not.toBeInTheDocument()
      expect(screen.queryByText('Deployment credentials')).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /Store .* API key/ })).not.toBeInTheDocument()
    }
    if (noListingHint) {
      expect(await screen.findByRole('list', { name: 'Configured server providers' })).toBeInTheDocument()
      expect(screen.queryByText('Listing from deployment credential')).not.toBeInTheDocument()
    }

    await user.click(await screen.findByRole('combobox', { name: 'Provider' }))
    for (const name of offered) {
      expect(await screen.findByRole('option', { name })).toBeInTheDocument()
    }
    for (const name of notOffered) {
      expect(screen.queryByRole('option', { name })).not.toBeInTheDocument()
    }
    for (const name of singleOptions ?? []) {
      expect(screen.getAllByRole('option', { name })).toHaveLength(1)
    }
    if (freeTextModel) {
      // No catalog models for it, so the verification picker has no options —
      // free-text entry still works.
      await user.click(screen.getByRole('option', { name: freeTextModel }))
      const modelField = screen.getByRole('combobox', { name: 'Verification model' })
      expect(modelField).toBeEnabled()
      await user.type(modelField, 'claude-x')
      expect(modelField).toHaveValue('claude-x')
    }
  })

  it('renders only the in-play rows of a registry-heavy listing', async () => {
    get.mockResolvedValue(listResult([
      ...['amazon-bedrock', 'ant-ling', 'anthropic', 'azure', 'baseten', 'cerebras', 'cloudflare-ai-gateway'].map(registryEntry),
      providersState()[0],
      deploymentEntry('openai', true, true, [{ id: 'gpt-4o', name: 'GPT-4o', included: true, free: false }]),
    ]))
    render(<ServerProvidersCard />)

    const list = await screen.findByRole('list', { name: 'Configured server providers' })
    expect(within(list).getAllByRole('listitem')).toHaveLength(2)
    expect(within(list).getByText('gemini')).toBeInTheDocument()
    expect(within(list).getByText('openai')).toBeInTheDocument()
    for (const junk of ['amazon-bedrock', 'ant-ling', 'anthropic', 'azure', 'baseten', 'cerebras', 'cloudflare-ai-gateway']) {
      expect(within(list).queryByText(junk)).not.toBeInTheDocument()
    }
    // No wall of "Models (0 of 0)" rows
    expect(screen.queryByText('Models (0 of 0)')).not.toBeInTheDocument()
  })

  it('offers only the providers that have no row', async () => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult([
      providersState()[0], // gemini, stored key
      deploymentEntry('openai', true, true), // openai on deployment credentials
      { ...catalogEntry('cerebras', true), models: [{ id: 'llama-x', included: false, free: false }] },
      registryEntry('google'),
      registryEntry('openrouter'),
      registryEntry('amazon-bedrock'),
      registryEntry('ant-ling'),
    ]))
    render(<ServerProvidersCard />)

    await user.click(await screen.findByRole('combobox', { name: 'Provider' }))
    await screen.findByRole('option', { name: 'google' })
    for (const unconfigured of ['google', 'openrouter', 'amazon-bedrock', 'ant-ling']) {
      expect(screen.getByRole('option', { name: unconfigured })).toBeInTheDocument()
    }
    // Credentialed rows are not offered; a models-only provider still is.
    for (const row of ['gemini', 'openai']) {
      expect(screen.queryByRole('option', { name: row })).not.toBeInTheDocument()
    }
    expect(screen.getByRole('option', { name: 'cerebras' })).toBeInTheDocument()
    expect(screen.getAllByRole('option')).toHaveLength(5)
  })

  it('shows the empty state when no provider is in play', async () => {
    get.mockResolvedValue(listResult([]))
    render(<ServerProvidersCard />)

    expect(await screen.findByText('No server providers configured.')).toBeInTheDocument()
    expect(screen.queryByRole('list', { name: 'Configured server providers' })).not.toBeInTheDocument()
  })
})

describe('ServerProvidersCard deployment-credential controls', () => {
  it.each([
    {
      name: 'refreshes models on a keyless provider when the backend allows it',
      entry: () => deploymentEntry('gemini', true, true),
      refresh: true,
    },
    {
      name: 'hides Refresh models on a keyless provider the backend marks non-refreshable',
      entry: () => deploymentEntry('gemini', true, false),
    },
    {
      name: 'shows neither Store nor key controls on a provider without key support',
      entry: () => deploymentEntry('vertex-claude', false),
      inertRow: 'vertex-claude',
    },
  ])('$name', async ({ entry, refresh, inertRow }) => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult([entry()]))
    if (refresh) post.mockResolvedValue({ ok: true, status: 'supported', model_count: 2 } as never)
    render(<ServerProvidersCard />)

    // No stored key — the row runs on deployment credentials
    expect(await screen.findByText('Deployment credentials')).toBeInTheDocument()
    if (refresh) {
      await user.click(screen.getByRole('button', { name: 'Refresh gemini models' }))
      expect(post).toHaveBeenCalledWith('/api/admin/server-providers/gemini/refresh-models')
      expect(await screen.findByRole('status')).toHaveTextContent(
        'Refreshed key-scoped models for gemini: 2 model(s).',
      )
    } else {
      expect(screen.queryByRole('button', { name: /Refresh .* models/ })).not.toBeInTheDocument()
    }
    if (inertRow) {
      expect(screen.queryByRole('button', { name: `Store ${inertRow} API key` })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: `Edit ${inertRow} key` })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: `Remove ${inertRow}` })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: `Refresh ${inertRow} models` })).not.toBeInTheDocument()
    }
  })

  it('opens the store dialog with an empty model field and a closed picker (#378)', async () => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult(keyDialogState()))
    render(<ServerProvidersCard />)

    const dialog = await openStoreDialog(user)
    const modelField = within(dialog).getByRole('combobox', { name: 'Verification model' })
    // No default model and nothing autofocused the combobox, so the
    // focus-triggered dropdown is not already open.
    expect(modelField).toHaveValue('')
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()
    expect(screen.queryByRole('option')).not.toBeInTheDocument()

    const store = within(dialog).getByRole('button', { name: 'Store key' })
    expect(store).toBeDisabled()
    await user.type(modelField, 'gpt-4o')
    expect(store).toBeEnabled()

    await user.click(store)
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        '/api/admin/server-providers/openai/store-deployment-key',
        { verification_model: 'gpt-4o' },
      ),
    )
    // Nothing pasted: the body carries the model only
    expect(Object.keys(post.mock.calls[0][1] as object)).toEqual(['verification_model'])
    // Success closes the dialog, refreshes the list and reports the notice
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(await screen.findByRole('status')).toHaveTextContent('openai deployment credential stored.')
    expect(resetProviderCatalogCache).toHaveBeenCalled()
    expect(get).toHaveBeenCalledTimes(2)
  })

  it.each([
    {
      name: 'an ok:false answer keeps the dialog open with the server message (#378)',
      provider: 'openai',
      typeModel: 'wrong-model',
      respond: () => post.mockResolvedValueOnce({
        ok: false,
        outcome: 'rejected',
        message: 'Check the selected model; nothing was stored.',
      } as never),
      expectAlert: 'nothing was stored',
      noRefetch: true,
    },
    {
      name: 'a 409 keeps the dialog open with the server detail (#378)',
      provider: 'openai',
      typeModel: 'gpt-4o',
      respond: () => post.mockRejectedValueOnce(new ApiError(409, 'Conflict', {
        detail: "Provider 'openai' already has a stored key; use rotate-key",
      }) as never),
      expectAlert: 'already has a stored key',
    },
    {
      name: 'an undiscoverable model keeps the dialog open with the 400 detail (#378)',
      provider: 'vertex-claude',
      respond: () => post.mockRejectedValueOnce(new ApiError(400, 'Bad Request', {
        detail: "Could not discover a model with this credential for 'vertex-claude'; enter a model id to verify against.",
      }) as never),
      expectAlert: 'enter a model id to verify against',
      noRefetch: true,
    },
  ])('store dialog: $name', async ({ provider, typeModel, respond, expectAlert, noRefetch }) => {
    const user = userEvent.setup()
    get.mockResolvedValue(listResult(
      provider === 'openai' ? keyDialogState() : [deploymentEntry('vertex-claude', true, true)],
    ))
    respond()
    render(<ServerProvidersCard />)

    const dialog = await openStoreDialog(user, provider)
    if (typeModel) await user.type(within(dialog).getByRole('combobox', { name: 'Verification model' }), typeModel)
    await user.click(within(dialog).getByRole('button', { name: 'Store key' }))

    expect(await within(dialog).findByRole('alert')).toHaveTextContent(expectAlert)
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    if (noRefetch) expect(get).toHaveBeenCalledTimes(1)
  })

  it.each([
    {
      name: 'stores a key for a provider with no models listed, letting the server discover one (#378)',
      kind: 'store' as const,
      noModels: true,
    },
    {
      name: 'stores the deployment credential of a provider outside the live catalog without a provider picker (#378)',
      kind: 'store' as const,
      offCatalog: true,
    },
    {
      name: 'saves a rotated key without a verification model (#378)',
      kind: 'rotate' as const,
      noModels: true,
    },
    {
      name: 'still requires a model when the provider lists models to choose from (#378)',
      kind: 'store' as const,
      withModels: true,
    },
  ])('$name', async ({ kind, noModels, offCatalog, withModels }) => {
    const user = userEvent.setup()
    if (kind === 'store') {
      get.mockResolvedValue(listResult(
        offCatalog
          ? [{ provider: 'vertex-claude', has_key: false, verified: false, supports_key: true, can_refresh_models: true, has_deployment_credential: true, key_scoped_source: 'deployment', models: [] }]
          : noModels ? [deploymentEntry('vertex-claude', true, true)] : keyDialogState(),
      ))
    } else {
      get.mockResolvedValue(listResult([{ ...providersState()[0], provider: 'vertex-claude', models: [] }]))
    }
    render(<ServerProvidersCard />)

    if (kind === 'store') {
      const provider = withModels ? 'openai' : 'vertex-claude'
      const dialog = await openStoreDialog(user, provider)
      const modelField = within(dialog).getByRole('combobox', { name: 'Verification model' })
      if (offCatalog) {
        // The dialog is bound to the row's provider — no provider picker needed
        expect(within(dialog).queryByRole('combobox', { name: 'Provider' })).not.toBeInTheDocument()
        await user.type(modelField, 'claude-x')
      } else if (noModels) {
        // Nothing to choose from — the field stays empty and submit is not blocked
        expect(modelField).toHaveValue('')
        expect(within(dialog).getByText(/a model will be discovered from the credential/)).toBeInTheDocument()
        expect(within(dialog).getByRole('button', { name: 'Store key' })).toBeEnabled()
      } else {
        expect(within(dialog).queryByText(/a model will be discovered from the credential/)).not.toBeInTheDocument()
        expect(within(dialog).getByText(/enter its ID manually/)).toBeInTheDocument()
        expect(within(dialog).getByRole('button', { name: 'Store key' })).toBeDisabled()
        return
      }
      await user.click(within(dialog).getByRole('button', { name: 'Store key' }))
      await waitFor(() =>
        expect(post).toHaveBeenCalledWith(
          '/api/admin/server-providers/vertex-claude/store-deployment-key',
          noModels ? {} : { verification_model: 'claude-x' },
        ),
      )
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
      expect(await screen.findByRole('status')).toHaveTextContent('vertex-claude deployment credential stored.')
      expect(get).toHaveBeenCalledTimes(2)
    } else {
      await user.click(await screen.findByRole('button', { name: 'Edit vertex-claude key' }))
      const dialog = await screen.findByRole('dialog')
      const save = within(dialog).getByRole('button', { name: 'Save key' })
      // The key still gates submit; the missing model does not
      expect(save).toBeDisabled()
      await user.type(within(dialog).getByLabelText('New API key'), 'new-secret')
      expect(save).toBeEnabled()

      await user.click(save)
      await waitFor(() =>
        expect(post).toHaveBeenCalledWith(
          '/api/admin/server-providers/vertex-claude/rotate-key',
          { provider: 'vertex-claude', api_key: 'new-secret' }, // pragma: allowlist secret
        ),
      )
      expect(Object.keys(post.mock.calls[0][1] as object)).not.toContain('verification_model')
    }
  })

  it('keeps each keyed-row control exactly once and offers no Store API key', async () => {
    get.mockResolvedValue(listResult([{ ...providersState()[0], can_refresh_models: true }]))
    render(<ServerProvidersCard />)

    expect(await screen.findByText('Verified')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Store .* API key/ })).not.toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: 'Refresh gemini models' })).toHaveLength(1)
    expect(screen.getAllByRole('button', { name: 'Edit gemini key' })).toHaveLength(1)
    expect(screen.getAllByRole('button', { name: 'Remove gemini' })).toHaveLength(1)
  })
})

describe('ServerProvidersCard model multi-select', () => {
  it('shows per-model checkmarks, Select all with an indeterminate partial state, and saves', async () => {
    const user = userEvent.setup()
    await openModels(user)

    expect(screen.getByRole('checkbox', { name: 'gemini-2.5-pro' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'gemini-2.5-flash' })).not.toBeChecked()

    // Partial selection → Select all is indeterminate
    const selectAll = screen.getByRole('checkbox', { name: 'Select all' }) as HTMLInputElement
    expect(selectAll).not.toBeChecked()
    expect(selectAll.indeterminate).toBe(true)

    await user.click(selectAll)
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/server-providers/gemini/models', {
        models: [
          { id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro', included: true, free: false },
          { id: 'gemini-2.5-flash', name: 'Flash', included: true, free: false },
          { id: 'gemini-2.0', name: '', included: true, free: false },
        ],
      }),
    )
    expect(await screen.findByRole('status')).toHaveTextContent('Saved')
    expect(screen.getByRole('checkbox', { name: 'Select all' })).toBeChecked()

    // Unchecking one makes Select all indeterminate again
    await user.click(screen.getByRole('checkbox', { name: 'gemini-2.0' }))
    await waitFor(() => expect(put).toHaveBeenCalledTimes(2))
    expect((screen.getByRole('checkbox', { name: 'Select all' }) as HTMLInputElement).indeterminate).toBe(true)
  })

  it('keeps a queued successful edit visible when an earlier save fails', async () => {
    const user = userEvent.setup()
    let rejectFirst!: (reason?: unknown) => void
    put.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectFirst = reject }))
    put.mockResolvedValueOnce({} as never)
    await openModels(user)

    // Edit A is in flight (will fail); edit B is queued behind it and succeeds
    await user.click(screen.getByRole('checkbox', { name: 'gemini-2.5-flash' }))
    await user.click(screen.getByRole('checkbox', { name: 'gemini-2.0' }))

    rejectFirst(new Error('save failed'))
    expect(await screen.findByRole('status')).toHaveTextContent('Saved')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    // B's saved result stays visible — A's failure must not roll it back
    expect(screen.getByRole('checkbox', { name: 'gemini-2.5-flash' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'gemini-2.0' })).toBeChecked()
  })

  it('restores the refreshed baseline when a save fails after a refetch', async () => {
    const user = userEvent.setup()
    const before = providersState()
    const after = providersState()
    // Another admin included flash while we held the pre-refetch snapshot
    after[0].models[1] = { id: 'gemini-2.5-flash', name: 'Flash', included: true, free: false }
    let refetched = false
    get.mockImplementation(async () => listResult(refetched ? after : before))
    render(<ServerProvidersCard />)

    // A rotation refetches the provider list → the draft is replaced from
    // the refreshed models
    await user.click(await screen.findByRole('button', { name: 'Edit gemini key' }))
    const dialog = await screen.findByRole('dialog')
    await user.type(within(dialog).getByRole('combobox', { name: 'Verification model' }), 'manual-model')
    await user.type(within(dialog).getByLabelText('New API key'), 'new-secret')
    refetched = true
    await user.click(within(dialog).getByRole('button', { name: 'Save key' }))
    expect(await screen.findByRole('status')).toHaveTextContent('API key verified and rotated.')

    put.mockRejectedValueOnce(new Error('save failed') as never)
    await user.click(screen.getByRole('button', { name: 'gemini models' }))
    await screen.findByRole('checkbox', { name: 'Select all' })
    await user.click(screen.getByRole('checkbox', { name: 'gemini-2.0' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Could not save models')
    // Rolled back to the refreshed snapshot, not the pre-refetch selection
    expect(screen.getByRole('checkbox', { name: 'gemini-2.5-flash' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'gemini-2.0' })).not.toBeChecked()
  })

  it('filters the model list and marks Select all indeterminate over the filtered subset', async () => {
    const user = userEvent.setup()
    await openModels(user)

    // pro (included) and flash (not) are visible; gemini-2.0 is hidden
    await user.type(screen.getByRole('textbox', { name: 'Filter models' }), '2.5')
    expect(screen.getByRole('checkbox', { name: 'gemini-2.5-flash' })).toBeInTheDocument()
    expect(screen.queryByRole('checkbox', { name: 'gemini-2.0' })).not.toBeInTheDocument()
    const selectAll = screen.getByRole('checkbox', { name: 'Select all' }) as HTMLInputElement
    expect(selectAll).not.toBeChecked()
    expect(selectAll.indeterminate).toBe(true)

    // Selecting all visible models flips only those two
    await user.click(selectAll)
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/server-providers/gemini/models', {
        models: [
          { id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro', included: true, free: false },
          { id: 'gemini-2.5-flash', name: 'Flash', included: true, free: false },
          { id: 'gemini-2.0', name: '', included: false, free: false },
        ],
      }),
    )
    expect(screen.getByRole('checkbox', { name: 'Select all' })).toBeChecked()
  })

  it('scopes Select all to the filtered list, leaving hidden models untouched', async () => {
    const user = userEvent.setup()
    // Hidden pro is included AND free — both flags must survive Select all
    const state = providersState()
    state[0].models[0] = { id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro', included: true, free: true }
    get.mockResolvedValue(listResult(state))
    await openModels(user)

    await user.type(screen.getByRole('textbox', { name: 'Filter models' }), 'flash')

    // Only flash is visible and none of the visible models is included →
    // unchecked, not indeterminate, even though pro is included overall
    const selectAll = screen.getByRole('checkbox', { name: 'Select all' }) as HTMLInputElement
    expect(selectAll).not.toBeChecked()
    expect(selectAll.indeterminate).toBe(false)

    await user.click(selectAll)
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/server-providers/gemini/models', {
        models: [
          { id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro', included: true, free: true },
          { id: 'gemini-2.5-flash', name: 'Flash', included: true, free: false },
          { id: 'gemini-2.0', name: '', included: false, free: false },
        ],
      }),
    )
    expect(await screen.findByRole('status')).toHaveTextContent('Saved')
    // All visible models included → checked
    expect(screen.getByRole('checkbox', { name: 'Select all' })).toBeChecked()

    // Unchecking deselects only the visible model; hidden flags untouched
    await user.click(screen.getByRole('checkbox', { name: 'Select all' }))
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/server-providers/gemini/models', {
        models: [
          { id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro', included: true, free: true },
          { id: 'gemini-2.5-flash', name: 'Flash', included: false, free: false },
          { id: 'gemini-2.0', name: '', included: false, free: false },
        ],
      }),
    )
    expect((screen.getByRole('checkbox', { name: 'Select all' }) as HTMLInputElement).indeterminate).toBe(false)
  })
})

describe('ServerProvidersCard free pill', () => {
  it('marks a model free by auto-including it, and clears the free flag when it is un-included', async () => {
    const user = userEvent.setup()
    await openModels(user)

    const pill = screen.getByRole('button', { name: 'Toggle gemini-2.5-flash free' })
    expect(pill).toHaveAttribute('aria-pressed', 'false')

    await user.click(pill)
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/server-providers/gemini/models', {
        models: [
          { id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro', included: true, free: false },
          { id: 'gemini-2.5-flash', name: 'Flash', included: true, free: true },
          { id: 'gemini-2.0', name: '', included: false, free: false },
        ],
      }),
    )
    expect(screen.getByRole('button', { name: 'Toggle gemini-2.5-flash free' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('checkbox', { name: 'gemini-2.5-flash' })).toBeChecked()
    expect(await screen.findByRole('status')).toHaveTextContent('Saved')

    // Un-including the model clears the free flag with it
    await user.click(screen.getByRole('checkbox', { name: 'gemini-2.5-flash' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/server-providers/gemini/models', {
        models: [
          { id: 'gemini-2.5-pro', name: 'Gemini 2.5 Pro', included: true, free: false },
          { id: 'gemini-2.5-flash', name: 'Flash', included: false, free: false },
          { id: 'gemini-2.0', name: '', included: false, free: false },
        ],
      }),
    )
    expect(screen.getByRole('button', { name: 'Toggle gemini-2.5-flash free' })).toHaveAttribute('aria-pressed', 'false')
  })
})

describe('ServerProvidersCard remove and key dialogs', () => {
  it.each([
    {
      name: "lists the affected selected and free models from the loaded entry before a single DELETE",
      affected: true,
    },
    {
      name: 'confirms even when no models are affected',
      affected: false,
    },
  ])('confirm dialog $name', async ({ affected }) => {
    const user = userEvent.setup()
    let removed = false
    const state = providersState()
    if (affected) {
      state[0].models[1] = { id: 'gemini-2.5-flash', name: 'Flash', included: true, free: true }
    }
    get.mockImplementation(async () => listResult(removed ? [] : state))
    del.mockImplementation(async () => {
      removed = true
      return { ok: true } as never
    })
    render(<ServerProvidersCard />)

    await user.click(await screen.findByRole('button', { name: 'Remove gemini' }))

    // The dialog opens before any DELETE, listing the affected models
    const dialog = await screen.findByRole('dialog')
    if (affected) {
      expect(within(dialog).getByText(/gemini-2\.5-pro/)).toBeInTheDocument()
      expect(within(dialog).getByText(/gemini-2\.5-flash/)).toBeInTheDocument()
    } else {
      expect(within(dialog).getByText(/none/)).toBeInTheDocument()
    }
    expect(del).not.toHaveBeenCalled()

    await user.click(within(dialog).getByRole('button', { name: 'Remove provider' }))
    await waitFor(() =>
      expect(del).toHaveBeenLastCalledWith('/api/admin/server-providers/gemini'),
    )
    expect(del).toHaveBeenCalledTimes(1)
    await waitFor(() =>
      expect(screen.queryByRole('list', { name: 'Configured server providers' })).not.toBeInTheDocument(),
    )
    expect(await screen.findByRole('status')).toHaveTextContent('gemini removed.')
  })

  it.each([
    {
      name: 'treats a 404 on confirm as already removed',
      reject: () => del.mockRejectedValueOnce(new ApiError(404, 'Not Found', { detail: 'not configured' }) as never),
      removed: true,
    },
    {
      name: 'shows an error when removal fails for another reason and keeps the dialog open',
      reject: () => del.mockRejectedValueOnce(new ApiError(500, 'Server Error', null) as never),
      removed: false,
    },
  ])('$name', async ({ reject, removed }) => {
    const user = userEvent.setup()
    reject()
    render(<ServerProvidersCard />)

    await user.click(await screen.findByRole('button', { name: 'Remove gemini' }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: 'Remove provider' }))

    if (removed) {
      expect(await screen.findByRole('status')).toHaveTextContent('gemini removed.')
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    } else {
      expect(await screen.findByText('Could not remove provider')).toBeInTheDocument()
      // The dialog stays open so the admin can retry
      expect(screen.getByRole('dialog')).toBeInTheDocument()
    }
  })

  it('opens the edit dialog empty and posts the rotation body (#378)', async () => {
    const user = userEvent.setup()
    render(<ServerProvidersCard />)
    const dialog = await openEditDialog(user)

    const modelField = within(dialog).getByRole('combobox', { name: 'Verification model' })
    const keyField = within(dialog).getByLabelText('New API key')
    const save = within(dialog).getByRole('button', { name: 'Save key' })
    // No default model, no autofocused dropdown, no key carried over
    expect(modelField).toHaveValue('')
    expect(keyField).toHaveValue('')
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()
    expect(save).toBeDisabled()

    await user.type(modelField, 'gemini-2.5-pro')
    expect(save).toBeDisabled()
    await user.type(keyField, 'new-secret')
    expect(save).toBeEnabled()
    await user.click(save)

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith('/api/admin/server-providers/gemini/rotate-key', {
        provider: 'gemini',
        api_key: 'new-secret', // pragma: allowlist secret
        verification_model: 'gemini-2.5-pro',
      }),
    )
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(await screen.findByRole('status')).toHaveTextContent('API key verified and rotated.')
    expect(get).toHaveBeenCalledTimes(2)
  })

  it('reports an ok:false rotation without closing the dialog (#378)', async () => {
    const user = userEvent.setup()
    post.mockResolvedValueOnce({ ok: false, outcome: 'rejected' } as never)
    render(<ServerProvidersCard />)
    const dialog = await openEditDialog(user)

    await user.type(within(dialog).getByRole('combobox', { name: 'Verification model' }), 'manual-model')
    await user.type(within(dialog).getByLabelText('New API key'), 'bad-secret')
    await user.click(within(dialog).getByRole('button', { name: 'Save key' }))

    expect(await within(dialog).findByRole('alert')).toHaveTextContent('Key rejected')
    // Still editing: the dialog stays open on a rejected key
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })

  it('reopens the edit dialog with an empty key field (#378)', async () => {
    const user = userEvent.setup()
    render(<ServerProvidersCard />)
    const dialog = await openEditDialog(user)

    await user.type(within(dialog).getByRole('combobox', { name: 'Verification model' }), 'manual-model')
    await user.type(within(dialog).getByLabelText('New API key'), 'new-secret')
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    const reopened = await openEditDialog(user)
    expect(within(reopened).getByRole('combobox', { name: 'Verification model' })).toHaveValue('')
    expect(within(reopened).getByLabelText('New API key')).toHaveValue('')
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()
    expect(post).not.toHaveBeenCalled()
  })
})
