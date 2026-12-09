import { StrictMode } from 'react'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, RouterProvider, createMemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError } from '@/lib/api'
import { SETTINGS_CHANGED_EVENT } from '@/lib/supportChat'
import { ServerSettingsPage } from '../ServerSettingsPage'

vi.mock('@/lib/api', () => ({
  api: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn(), testIntegration: vi.fn(), persistSetting: vi.fn() },
  extractApiDetail: (err: unknown) => {
    const detail = (err as { body?: { detail?: unknown } })?.body?.detail
    return typeof detail === 'string' ? detail : null
  },
  ApiError: class extends Error {
    status = 0
    statusText = ''
    body = null
  },
}))
vi.mock('@/lib/useSSE', () => ({ useSSE: vi.fn() }))
vi.mock('@/lib/auth', () => ({
  useAuth: () => ({
    isAdmin: true,
    username: 'admin',
    canUseServerProviders: false,
    canUseFreeProviders: false,
  }),
}))
/** Mutable catalog, so a test can serve (or not serve) the stored default. */
let catalog: {
  providers: Record<string, unknown[]>
  providerStatus: Record<string, unknown>
  providerKeys: string[]
  originalIds?: Record<string, string>
  /** Succeeds with an answer — left absent for "no answer yet". */
  loaded?: boolean
} = {
  providers: {}, providerStatus: {}, providerKeys: [],
}
vi.mock('@/lib/providerCatalog', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/providerCatalog')>()
  return {
    ...actual,
    useProviderCatalog: () => catalog,
    useProviderOptions: (currentValues?: string | string[]) => {
      const current = Array.isArray(currentValues)
        ? currentValues
        : currentValues
          ? [currentValues]
          : []
      return actual.buildProviderOptions(catalog.providerKeys, current, catalog.originalIds)
    },
  }
})
vi.mock('@/components/shared/ServerProvidersCard', () => ({
  ServerProvidersCard: () => <div data-testid="server-providers-card" />,
}))

// Radix Select invokes pointer-capture APIs absent in jsdom.
HTMLElement.prototype.hasPointerCapture = () => false

interface TestSetting {
  key: string
  label: string
  env_var: string
  value: string
  default: string
  description: string
  type: 'string' | 'boolean' | 'integer'
  min?: number
  max?: number
  category: string
  sensitive: boolean
  is_set?: boolean
  // Sent by the server for SSO rows: which provider owns the setting.
  section?: string
  section_label?: string
  section_collapsible?: boolean
  restart_required: boolean
  source: 'default' | 'env' | 'db'
  updated_by: string
  updated_at: string
  options?: string[] | null
  options_source?: 'exporters' | 'providers' | 'users' | null
  multiple?: boolean
  allow_custom?: boolean
  jira_verified_method?: string
  server_only?: boolean
  persistable?: boolean
  derived?: boolean
  category_order?: number
  group?: string
  hint?: string
  value_traps?: Record<string, string>
  visible_when?: { key: string; in: string[] }
}

const FIXTURE_CATEGORY_ORDER = [
  'Server', 'Dashboard', 'CI Sources', 'Analysis', 'Jira', 'GitHub issues',
  'Report Portal', 'Datadog', 'Auth & Security', 'Notifications',
  'Data & retention', 'Repos & workspace', 'Logging', 'Advanced',
]

const FIXTURE_TRANSCRIPT_KEYS = new Set([
  'pi_sidecar_transcripts_dir',
  'pi_sidecar_transcripts_max_age_days',
  'pi_sidecar_transcripts_max_size_mb',
])

const FIXTURE_SERVER_ONLY_KEYS = new Set(['admin_key', 'db_path', 'debug'])

function mk(key: string, category: string, value = '', extra: Partial<TestSetting> = {}): TestSetting {
  const categoryOrder = FIXTURE_CATEGORY_ORDER.indexOf(category)
  const isServerOnly = FIXTURE_SERVER_ONLY_KEYS.has(key)
  return {
    key,
    label: key.replace(/_/g, ' '),
    env_var: key.toUpperCase(),
    value,
    default: '',
    description: `Description for ${key}`,
    type: 'string',
    category,
    ...(categoryOrder !== -1 ? { category_order: categoryOrder } : {}),
    ...(FIXTURE_TRANSCRIPT_KEYS.has(key) ? { group: 'transcripts' } : {}),
    ...(key === 'login_lockout_threshold'
      ? { hint: 'Failed logins before the account locks. 0 disables lockout.' }
      : {}),
    ...(key === 'max_wait_minutes'
      ? { value_traps: { '0': '0 means wait forever — the build is polled until it finishes.' } }
      : {}),
    sensitive: false,
    restart_required: false,
    server_only: isServerOnly,
    persistable: !isServerOnly,
    source: 'default',
    updated_by: '',
    updated_at: '',
    ...extra,
  }
}

// Which jira_auth_mode values show each conditional Jira field — the API
// ships this per setting as `visible_when`, so the test fixture mirrors it
// instead of the page keeping a mode→field map of its own (#585).
const JIRA_MODES: Record<string, string[]> = {
  jira_oauth_client_secret: ['oauth'],
  atlassian_oauth_client_id: ['oauth'],
  atlassian_oauth_cloud_id: ['oauth', 'atst'],
  jira_oauth_ssl_verify: ['oauth', 'atst'],
  jira_email: ['basic'],
  jira_api_token: ['basic'],
  jira_cloud_url: ['basic'],
  jira_cloud_ssl_verify: ['basic'],
  jira_pat: ['pat'],
  jira_server_url: ['pat'],
  jira_server_ssl_verify: ['pat'],
  jira_atst_token: ['atst'],
}

const baseSettings = (): TestSetting[] => [
  mk('public_base_url', 'Server', 'https://rootcoz.example.com'),
  mk('wait_for_completion', 'Server', 'true', { type: 'boolean' }),
  mk('metadata_rules_file', 'Dashboard', '', { restart_required: true }),
  mk('ai_provider', 'Analysis', 'gemini'),
  mk('ai_model', 'Analysis', 'gemini-2.5-pro'),
  mk('active_server_providers', 'Analysis', '', { options: ['gemini', 'openai', 'vertex-claude'] }),
  mk('jenkins_url', 'CI Sources', 'https://jenkins.example.com', { section: 'jenkins', section_label: 'Jenkins', section_collapsible: true }),
  mk('jenkins_user', 'CI Sources', 'bot', { section: 'jenkins', section_label: 'Jenkins', section_collapsible: true }),
  mk('jenkins_password', 'CI Sources', 'secret', { sensitive: true, section: 'jenkins', section_label: 'Jenkins', section_collapsible: true }),
  // Jira — jira_auth_mode (managed by the auth method selector), the five
  // shared settings, and each method's own credential/URL/SSL fields.
  mk('jira_auth_mode', 'Jira', ''),
  mk('jira_project_key', 'Jira', 'RC'),
  mk('jira_max_results', 'Jira', '5', { type: 'integer' }),
  mk('jira_site_url', 'Jira', 'https://rootcoz.atlassian.net'),
  mk('enable_jira', 'Jira', 'false', { type: 'boolean' }),
  mk('enable_jira_issues', 'Jira', 'false', { type: 'boolean' }),
  mk('jira_oauth_client_secret', 'Jira', '', { sensitive: true }),
  mk('atlassian_oauth_client_id', 'Jira', ''),
  mk('atlassian_oauth_cloud_id', 'Jira', ''),
  mk('jira_oauth_ssl_verify', 'Jira', 'true', { type: 'boolean' }),
  mk('jira_email', 'Jira', 'admin@example.com'),
  mk('jira_api_token', 'Jira', 'tok', { sensitive: true }),
  mk('jira_cloud_url', 'Jira', 'https://rootcoz.atlassian.net'),
  mk('jira_cloud_ssl_verify', 'Jira', 'true', { type: 'boolean' }),
  mk('jira_pat', 'Jira', '', { sensitive: true }),
  mk('jira_atst_token', 'Jira', '', { sensitive: true }),
  mk('jira_server_url', 'Jira', 'https://jira.example.com'),
  mk('jira_server_ssl_verify', 'Jira', 'true', { type: 'boolean' }),
  mk('github_token', 'GitHub issues', 'gh_tok', { sensitive: true }),
  mk('reportportal_url', 'Report Portal', 'https://rp.example.com'),
  mk('datadog_api_key', 'Datadog', '', { sensitive: true }),
  mk('enable_datadog', 'Datadog', 'false', { type: 'boolean' }),
  mk('prow_url', 'CI Sources', 'https://prow.example.com', { section: 'prow', section_label: 'Prow', section_collapsible: true }),
  mk('admin_key', 'Auth & Security', 'key', { sensitive: true }),
  mk('vapid_public_key', 'Notifications', 'vk'),
].map(s => JIRA_MODES[s.key]
  ? { ...s, visible_when: { key: 'jira_auth_mode', in: JIRA_MODES[s.key] } }
  : s)

const get = vi.mocked(api.get)
const put = vi.mocked(api.put)
const post = vi.mocked(api.post)
const del = vi.mocked(api.delete)
const testIntegration = vi.mocked(api.testIntegration)
const persistSetting = vi.mocked(api.persistSetting)

function renderPage(entry = '/admin/settings') {
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <ServerSettingsPage />
    </MemoryRouter>,
  )
}

/** A router the test can navigate, like following an audit row's link. */
function renderRouted(entry = '/admin/settings') {
  const router = createMemoryRouter([{ path: '/admin/settings', element: <ServerSettingsPage /> }], {
    initialEntries: [entry],
  })
  return { router, ...render(<RouterProvider router={router} />) }
}

/**
 * A row is found by its key: the env var lives in the label tooltip, never in
 * row text (E2E-F27), so `screen.getByText('JIRA_PAT')` is no longer the way.
 */
const row = (key: string) => document.querySelector(`[data-setting-key="${key}"]`) as HTMLElement | null
const section = (id: string) => document.querySelector(`[data-setting-section="${id}"]`) as HTMLElement | null
const shown = (key: string) => row(key) !== null
const waitForRow = (key: string) => waitFor(() => expect(shown(key)).toBe(true))
const waitForSection = (id: string) => waitFor(() => expect(section(id)).not.toBeNull())
async function expandSection(id: string, label: string) {
  await waitForSection(id)
  const btn = within(section(id)!).getByRole('button', { name: new RegExp(`^${label}\\b`, 'i') })
  if (btn.getAttribute('aria-expanded') !== 'true') fireEvent.click(btn)
  return btn
}

// jsdom has no layout, so scrolling a row into view is a no-op that must still
// be callable — and observable, to prove the link actually lands on the row.
const scrollIntoView = vi.fn()
HTMLElement.prototype.scrollIntoView = scrollIntoView

// Every enumerated setting (single or multi) is the same searchable picker, so
// it opens and picks the same way — no radix Select is left on this page.
const singlePicker = (name: string) => screen.getByRole('combobox', { name: `Select ${name}` })

function pickSingle(name: string, optionName: string) {
  fireEvent.click(singlePicker(name))
  // mouseDown is what the menu listens for (it keeps focus in the search field).
  fireEvent.mouseDown(screen.getByRole('option', { name: optionName }))
}

const jiraAuthSelect = () => singlePicker('Jira auth method')
const chooseJiraMethod = (label: string) => pickSingle('Jira auth method', label)

/** Open a searchable multi-select (it opens on click, like a real click). */
function openPicker(envVar: string) {
  fireEvent.click(screen.getByRole('combobox', { name: `Add ${envVar}` }))
}

const searchBox = (envVar: string) =>
  screen.getByRole('combobox', { name: `Search ${envVar}` })

const optionNames = () =>
  screen.getAllByRole('option').map((option) => option.textContent)

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  scrollIntoView.mockClear()
  // No catalog by default: the peer editor renders its empty pickers.
  catalog = { providers: {}, providerStatus: {}, providerKeys: [] }
  get.mockResolvedValue(baseSettings() as never)
  put.mockResolvedValue({} as never)
  testIntegration.mockResolvedValue({ ok: true, message: 'ok' } as never)
  persistSetting.mockResolvedValue({ key: '', source: 'db' } as never)
})

describe('ServerSettingsPage tabs and search', () => {
  it('renders categories as tabs in the specified order and switches content', async () => {
    renderPage()
    await waitForRow('public_base_url')

    const tabs = screen.getAllByRole('tab')
    // The fixture's categories, in the shipped order (the full 14-tab strip is
    // asserted against the backend taxonomy in the #585 E2E block below).
    expect(tabs.map((t) => t.textContent)).toEqual([
      'Server', 'Dashboard', 'CI Sources', 'Analysis', 'Jira', 'GitHub issues',
      'Report Portal', 'Datadog', 'Auth & Security', 'Notifications',
    ])

    // Default (Server) tab shows only Server settings
    expect(shown('jenkins_url')).toBe(false)

    fireEvent.click(screen.getByRole('tab', { name: 'Jira' }))
    await waitForRow('jira_project_key')
    expect(shown('public_base_url')).toBe(false)

    // Active tab persists to localStorage
    expect(localStorage.getItem('rootcoz_settings_tab')).toBe('Jira')
  })

  it('opens, scrolls to and marks the setting named by ?highlight=', async () => {
    // The admin's remembered tab is Server; the linked setting lives elsewhere.
    localStorage.setItem('rootcoz_settings_tab', 'Server')
    renderPage('/admin/settings?highlight=admin_key')

    const row = await waitFor(() => {
      const found = document.querySelector('[data-setting-key="admin_key"]')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    expect(row.className).toContain('bg-signal-blue/10')
    expect(scrollIntoView).toHaveBeenCalled()
    // Following an audit link must not rewrite the admin's own tab preference.
    expect(localStorage.getItem('rootcoz_settings_tab')).toBe('Server')
  })

  it('clears a search that hides the linked row before marking it', async () => {
    // The admin is searching; the audit link names a row that search excludes.
    const { router } = renderRouted()
    await waitForRow('public_base_url')
    const search = screen.getByLabelText('Search settings')
    fireEvent.change(search, { target: { value: 'jenkins_url' } })
    await waitFor(() => expect(screen.getByText('Search results')).toBeInTheDocument())
    expect(shown('admin_key')).toBe(false)

    await act(async () => {
      await router.navigate('/admin/settings?highlight=admin_key')
    })

    // The search is gone, so the row exists again — and the mark lands on it.
    await waitFor(() => expect(search).toHaveValue(''))
    const row = await waitFor(() => {
      const found = document.querySelector('[data-setting-key="admin_key"]')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    expect(row.className).toContain('bg-signal-blue/10')
    expect(scrollIntoView).toHaveBeenCalled()
    expect(screen.queryByText('Search results')).toBeNull()
  })

  it('switches to a flat search results view when searching', async () => {
    renderPage()
    await waitForRow('public_base_url')

    fireEvent.change(screen.getByLabelText('Search settings'), { target: { value: 'jenkins_url' } })
    await waitFor(() => expect(screen.queryByRole('tab')).toBeNull())

    expect(screen.getByText('Search results')).toBeInTheDocument()
    expect(shown('jenkins_url')).toBe(true)
    expect(shown('jira_project_key')).toBe(false)
  })

  it('matches every whitespace-separated word of the query', async () => {
    get.mockResolvedValue([
      // Real shape: the words of the key are one token apart and the
      // description carries the rest.
      mk('audit_retention_days', 'Auth & Security', '90', {
        type: 'integer',
        description: 'How many days of audit events to keep on this server.',
      }),
      mk('jenkins_url', 'CI Sources', 'https://jenkins.example.com', {
        section: 'jenkins',
        section_label: 'Jenkins',
      }),
    ] as never)
    renderPage()
    await waitForRow('jenkins_url')
    const search = screen.getByLabelText('Search settings')

    // Two tokens of the key — the raw substring 'audit retention' is not present.
    fireEvent.change(search, { target: { value: '  audit   retention ' } })
    await waitFor(() => expect(screen.getByText('Search results')).toBeInTheDocument())
    expect(shown('audit_retention_days')).toBe(true)
    expect(shown('jenkins_url')).toBe(false)

    // Tokens from the key and the description match together too.
    fireEvent.change(search, { target: { value: 'retention days' } })
    await waitFor(() => expect(screen.getByText('Search results')).toBeInTheDocument())
    expect(shown('audit_retention_days')).toBe(true)

    // 'data' appears in no searchable field of this setting, so AND semantics
    // must keep it out — this is the documented behaviour, not a miss.
    fireEvent.change(search, { target: { value: 'data retention' } })
    expect(await screen.findByText('No settings match your search.')).toBeInTheDocument()

    // Single token is unchanged.
    fireEvent.change(search, { target: { value: 'audit' } })
    await waitFor(() => expect(shown('audit_retention_days')).toBe(true))

    // The category is searchable too — this setting lives under "Auth & Security".
    fireEvent.change(search, { target: { value: 'audit security' } })
    await waitFor(() => expect(shown('audit_retention_days')).toBe(true))
    expect(shown('jenkins_url')).toBe(false)

    // Whitespace-only is still no query at all.
    fireEvent.change(search, { target: { value: '   ' } })
    await waitFor(() => expect(shown('jenkins_url')).toBe(true))
    expect(shown('audit_retention_days')).toBe(true)
  })

  it('hydrates ?tab= and ?search= from URL, writes ?tab=Server explicitly for shared links, and falls back on invalid ?tab=', async () => {
    localStorage.setItem('rootcoz_settings_tab', 'Jira')
    const { router } = renderRouted('/admin/settings?tab=NoSuchTab')
    // Invalid ?tab= falls back to landing Server tab
    await waitForRow('public_base_url')

    // Navigate to valid ?tab=Jira
    await act(async () => {
      await router.navigate('/admin/settings?tab=Jira')
    })
    await waitForRow('jira_project_key')
    expect(shown('public_base_url')).toBe(false)

    // Manual tab switch updates both URL and localStorage
    fireEvent.click(screen.getByRole('tab', { name: 'Dashboard' }))
    await waitForRow('metadata_rules_file')
    expect(router.state.location.search).toBe('?tab=Dashboard')
    expect(localStorage.getItem('rootcoz_settings_tab')).toBe('Dashboard')

    // Switching explicitly to Server writes ?tab=Server so shared links beat recipient localStorage
    fireEvent.click(screen.getByRole('tab', { name: 'Server' }))
    await waitForRow('public_base_url')
    expect(router.state.location.search).toBe('?tab=Server')

    // Browser Back restores previous route cleanly
    await act(async () => {
      await router.navigate('/admin/settings?tab=Jira')
    })
    await waitForRow('jira_project_key')
    await act(async () => {
      await router.navigate(-1)
    })
    await waitForRow('public_base_url')

    // Typing search persists ?search= in URL after debounce
    fireEvent.change(screen.getByLabelText('Search settings'), { target: { value: 'jenkins_url' } })
    await waitFor(() => {
      const params = new URLSearchParams(router.state.location.search)
      expect(params.get('search')).toBe('jenkins_url')
      expect(shown('jenkins_url')).toBe(true)
    })
  })

  it('preserves ?tab= and localStorage when ?highlight= jumps tabs, clears ?search=, and lets manual clicks or URL changes leave the highlighted tab', async () => {
    localStorage.setItem('rootcoz_settings_tab', 'Jira')
    const { router } = renderRouted('/admin/settings?tab=Jira&search=jenkins_url&highlight=admin_key')

    const row = await waitFor(() => {
      const found = document.querySelector('[data-setting-key="admin_key"]')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    expect(row.className).toContain('bg-signal-blue/10')
    expect(localStorage.getItem('rootcoz_settings_tab')).toBe('Jira')
    const params = new URLSearchParams(router.state.location.search)
    expect(params.get('tab')).toBe('Jira')
    expect(params.get('highlight')).toBe('admin_key')
    expect(params.get('search')).toBeNull()

    // Clicking another tab before HIGHLIGHT_MS expires must NOT yank the admin back
    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await waitForSection('prow')
    expect(shown('admin_key')).toBe(false)
  })

  it('invalidates an in-flight connection test when navigating away via URL Back/Forward', async () => {
    let resolveTest!: (v: { ok: boolean; message: string }) => void
    testIntegration.mockImplementationOnce(
      () => new Promise((r) => { resolveTest = r }),
    )
    const { router } = renderRouted('/admin/settings?tab=CI+Sources')
    await waitForSection('jenkins')

    fireEvent.click(screen.getByRole('button', { name: 'Test connection (Jenkins)' }))

    // Navigate away and back via router history while test is still in flight
    await act(async () => {
      await router.navigate('/admin/settings?tab=Jira')
    })
    await waitForRow('jira_project_key')
    await act(async () => {
      await router.navigate(-1)
    })
    await waitForSection('jenkins')

    // Button must be immediately re-enabled so the returning admin can retry
    expect(screen.getByRole('button', { name: 'Test connection (Jenkins)' })).toBeEnabled()

    // Late test result from before navigation must be dropped
    await act(async () => {
      resolveTest({ ok: true, message: 'stale-result' })
    })
    expect(screen.queryByText('stale-result')).toBeNull()
  })
})

describe('ServerSettingsPage silent refetch on save', () => {
  it('keeps content mounted after a save (no loading skeleton re-appears)', async () => {
    renderPage()
    await waitForRow('public_base_url')
    expect(get).toHaveBeenCalledTimes(1)

    // Toggle a boolean on the Server tab → immediate save + silent refetch
    fireEvent.click(screen.getByRole('switch', { name: 'Toggle WAIT_FOR_COMPLETION' }))
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2))

    // Content stayed mounted: rows still present, no skeleton
    expect(shown('public_base_url')).toBe(true)
    expect(document.querySelector('.animate-pulse')).toBeNull()
    expect(screen.getByRole('tab', { name: 'Server' })).toBeInTheDocument()
  })
})

// Settings whose jira_auth_mode value updates on save, so the refetched
// state reflects what the UI persisted. `verified` is the jira_verified_method
// the server reports on the jira_auth_mode item (defaults to the mode: tested+passed).
function mockJiraModeSettings(mode: string, verified: string | null = mode) {
  let current = mode
  let verifiedMethod = verified ?? ''
  get.mockImplementation(async () => {
    const settings = baseSettings()
    settings.find((s) => s.key === 'jira_auth_mode')!.value = current
    settings.find((s) => s.key === 'jira_auth_mode')!.jira_verified_method = verifiedMethod
    return settings
  })
  put.mockImplementation(async (_url: string, body?: unknown) => {
    const settings = (body as { settings?: Record<string, string> })?.settings ?? {}
    if (settings.jira_auth_mode !== undefined) current = settings.jira_auth_mode
    return {}
  })
  return { setVerified: (v: string) => { verifiedMethod = v } }
}

describe('ServerSettingsPage Jira auth method selection', () => {
  async function openJiraTab() {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Jira' }))
    await waitForRow('jira_project_key')
  }

  it('shows the derived oauth API base under the oauth method (#352)', async () => {
    mockJiraModeSettings('oauth')
    get.mockImplementation(async () => {
      const settings = baseSettings()
      settings.find(s => s.key === 'jira_auth_mode')!.value = 'oauth'
      settings.find(s => s.key === 'jira_auth_mode')!.jira_verified_method = 'oauth'
      settings.find(s => s.key === 'atlassian_oauth_cloud_id')!.value = 'test-cloud-id-1234'
      return settings
    })
    await openJiraTab()

    // Read-only derived row: the scoped gateway built from the cloud ID
    expect(screen.getByText('JIRA_OAUTH_URL')).toBeInTheDocument()
    expect(
      screen.getByText('https://api.atlassian.com/ex/jira/test-cloud-id-1234')
    ).toBeInTheDocument()
  })

  it('warns when the oauth cloud ID is missing so the URL cannot be derived', async () => {
    mockJiraModeSettings('oauth')
    await openJiraTab()

    expect(screen.getByText('JIRA_OAUTH_URL')).toBeInTheDocument()
    expect(
      screen.getByText(/ATLASSIAN_OAUTH_CLOUD_ID is not set/)
    ).toBeInTheDocument()
    expect(
      screen.queryByText(/api\.atlassian\.com\/ex\/jira\//)
    ).not.toBeInTheDocument()
  })

  it('hides the derived oauth URL row under non-oauth methods', async () => {
    mockJiraModeSettings('basic')
    await openJiraTab()

    expect(screen.queryByText('JIRA_OAUTH_URL')).not.toBeInTheDocument()
  })

  it('checkbox state reflects the persisted jira_auth_mode value and shows only that method\'s fields', async () => {
    mockJiraModeSettings('basic')
    await openJiraTab()

    expect(jiraAuthSelect()).toHaveTextContent('Email + API token')
    expect(jiraAuthSelect()).not.toHaveTextContent('PAT (Bearer)')
    expect(jiraAuthSelect()).not.toHaveTextContent('Atlassian OAuth (client secret / cloud ID)')

    // Basic's four fields render (the SSL toggle renders as a switch)
    expect(shown('jira_email')).toBe(true)
    expect(shown('jira_api_token')).toBe(true)
    expect(shown('jira_cloud_url')).toBe(true)
    expect(screen.getByRole('switch', { name: 'Toggle JIRA_CLOUD_SSL_VERIFY' })).toBeInTheDocument()

    // Other methods' fields are hidden
    expect(shown('jira_pat')).toBe(false)
    expect(shown('jira_server_url')).toBe(false)
    expect(shown('jira_server_ssl_verify')).toBe(false)
    expect(shown('jira_oauth_client_secret')).toBe(false)
    expect(shown('atlassian_oauth_cloud_id')).toBe(false)
    expect(shown('atlassian_oauth_client_id')).toBe(false)
    expect(screen.queryByRole('switch', { name: 'Toggle JIRA_OAUTH_SSL_VERIFY' })).not.toBeInTheDocument()

    // The shared settings stay visible regardless of method
    expect(shown('jira_project_key')).toBe(true)
    expect(shown('jira_max_results')).toBe(true)
    expect(shown('jira_site_url')).toBe(true)
    expect(screen.getByRole('switch', { name: 'Toggle ENABLE_JIRA' })).toBeInTheDocument()
    expect(screen.getByRole('switch', { name: 'Toggle ENABLE_JIRA_ISSUES' })).toBeInTheDocument()

    // The removed legacy settings no longer exist anywhere
    expect(shown('jira_url')).toBe(false)
    expect(shown('jira_ssl_verify')).toBe(false)
  })

  it('asks for confirmation when switching away from an active method; cancel keeps the old one', async () => {
    mockJiraModeSettings('basic')
    await openJiraTab()

    chooseJiraMethod('PAT (Bearer)')
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog).toHaveTextContent('Switch from Email + API token to PAT (Bearer)?')
    expect(put).not.toHaveBeenCalled()

    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    expect(put).not.toHaveBeenCalled()
    expect(jiraAuthSelect()).toHaveTextContent('Email + API token')
    expect(jiraAuthSelect()).not.toHaveTextContent('PAT (Bearer)')
  })

  it('confirm applies the switch: saves jira_auth_mode and unchecks the other method', async () => {
    mockJiraModeSettings('basic')
    await openJiraTab()

    chooseJiraMethod('PAT (Bearer)')
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Switch' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'pat' } }),
    )
    await waitFor(() => expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)'))
    expect(jiraAuthSelect()).not.toHaveTextContent('Email + API token')
    expect(shown('jira_pat')).toBe(true)
    expect(shown('jira_email')).toBe(false)
  })

  it('selecting a method when none is active applies without confirmation', async () => {
    mockJiraModeSettings('')
    await openJiraTab()
    expect(screen.queryByRole('alertdialog')).toBeNull()

    // No method selected: no method credential fields render, but
    // method-independent rows do
    expect(shown('jira_pat')).toBe(false)
    expect(shown('jira_server_url')).toBe(false)
    expect(shown('jira_email')).toBe(false)
    expect(shown('jira_cloud_url')).toBe(false)
    expect(shown('jira_oauth_client_secret')).toBe(false)
    expect(shown('atlassian_oauth_cloud_id')).toBe(false)
    expect(shown('atlassian_oauth_client_id')).toBe(false)
    expect(screen.queryByRole('switch', { name: 'Toggle JIRA_OAUTH_SSL_VERIFY' })).not.toBeInTheDocument()
    expect(shown('jira_project_key')).toBe(true)
    expect(shown('jira_site_url')).toBe(true)

    chooseJiraMethod('Atlassian OAuth (client secret / cloud ID)')
    expect(screen.queryByRole('alertdialog')).toBeNull()

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'oauth' } }),
    )
    await waitFor(() =>
      expect(jiraAuthSelect()).toHaveTextContent('Atlassian OAuth (client secret / cloud ID)'),
    )
    expect(jiraAuthSelect()).not.toHaveTextContent('Email + API token')
    expect(shown('jira_oauth_client_secret')).toBe(true)
    expect(shown('atlassian_oauth_cloud_id')).toBe(true)
    expect(shown('atlassian_oauth_client_id')).toBe(true)
    expect(screen.getByRole('switch', { name: 'Toggle JIRA_OAUTH_SSL_VERIFY' })).toBeInTheDocument()
    expect(shown('jira_pat')).toBe(false)
    expect(shown('jira_email')).toBe(false)

    // Shared fields carry a hint that they are shared with the atst method
    expect(
      screen.getAllByText(
        'Shared with the Atlassian service account token (ATST, Bearer) method — both target the same Atlassian gateway tenant.',
      ),
    ).toHaveLength(2)
    // Non-shared rows (e.g. the oauth client secret) do not carry the hint
    expect(row('jira_oauth_client_secret')).not.toHaveTextContent(/Shared with the/)
  })

  it('selecting the atst method shows its fields and hides the other methods\' credentials', async () => {
    mockJiraModeSettings('')
    await openJiraTab()
    expect(screen.queryByRole('alertdialog')).toBeNull()

    chooseJiraMethod('Atlassian service account token (ATST, Bearer)')

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'atst' } }),
    )
    await waitFor(() =>
      expect(jiraAuthSelect()).toHaveTextContent('Atlassian service account token (ATST, Bearer)'),
    )
    expect(shown('jira_atst_token')).toBe(true)
    // Shared locator/TLS fields stay visible for atst (same gateway as oauth)
    expect(shown('atlassian_oauth_cloud_id')).toBe(true)
    expect(screen.getByRole('switch', { name: 'Toggle JIRA_OAUTH_SSL_VERIFY' })).toBeInTheDocument()
    // Shared fields carry a hint that they are shared with the oauth method
    expect(
      screen.getAllByText(
        'Shared with the Atlassian OAuth (client secret / cloud ID) method — both target the same Atlassian gateway tenant.',
      ),
    ).toHaveLength(2)
    // Non-shared rows (e.g. the ATST token) do not carry the hint
    expect(row('jira_atst_token')).not.toHaveTextContent(/Shared with the/)
    // Other methods' credentials are hidden
    expect(shown('jira_oauth_client_secret')).toBe(false)
    expect(shown('atlassian_oauth_client_id')).toBe(false)
    expect(shown('jira_pat')).toBe(false)
    expect(shown('jira_email')).toBe(false)
  })

  it('switching away from a selected-but-unverified method applies immediately without confirmation', async () => {
    // basic is selected but its Test connection never passed (verified = '')
    mockJiraModeSettings('basic', '')
    await openJiraTab()

    chooseJiraMethod('PAT (Bearer)')
    expect(screen.queryByRole('alertdialog')).toBeNull()

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'pat' } }),
    )
    await waitFor(() => expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)'))
  })

  // ---- Refinement 6: the switch auto-runs the Jira test for the new method ----

  it('auto-runs the Jira test after switching to a configured method and shows the success state', async () => {
    mockJiraModeSettings('basic')
    testIntegration.mockResolvedValue({ ok: true, message: 'Jira connection verified' } as never)
    await openJiraTab()

    chooseJiraMethod('PAT (Bearer)')
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Switch' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'pat' } }),
    )
    // The test POST fires automatically for the newly selected method
    await waitFor(() => expect(testIntegration).toHaveBeenCalledWith('jira'))
    const banner = await screen.findByRole('status')
    expect(banner).toHaveTextContent('Connection successful')
    expect(banner).toHaveTextContent('Jira connection verified')
    // The switch is never auto-reverted on the admin's behalf
    expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)')
  })

  it('auto-runs the Jira test after switching to an unconfigured method and surfaces the missing-fields error', async () => {
    mockJiraModeSettings('basic')
    testIntegration.mockResolvedValue({
      ok: false,
      message: "Jira auth method 'pat' requires jira_pat",
    } as never)
    await openJiraTab()

    chooseJiraMethod('PAT (Bearer)')
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Switch' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'pat' } }),
    )
    await waitFor(() => expect(testIntegration).toHaveBeenCalledWith('jira'))
    const banner = await screen.findByRole('status')
    expect(banner).toHaveTextContent('Connection failed')
    expect(banner).toHaveTextContent("requires jira_pat")
    // The failed auto-test surfaces the error but keeps the selection
    expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)')
  })

  it('does not run any test when switching to none (disabling Jira)', async () => {
    mockJiraModeSettings('basic')
    await openJiraTab()

    chooseJiraMethod('None — Jira disabled')
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Disable' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: '' } }),
    )
    await waitFor(() =>
      expect(jiraAuthSelect()).not.toHaveTextContent('Email + API token'),
    )
    expect(testIntegration).not.toHaveBeenCalled()
  })

  it('still auto-runs the test for the target method after confirming a switch away from a verified method', async () => {
    // basic is verified, so switching to pat goes through the confirmation dialog
    mockJiraModeSettings('basic')
    testIntegration.mockResolvedValue({ ok: true, message: 'ok' } as never)
    await openJiraTab()

    chooseJiraMethod('PAT (Bearer)')
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Switch' }))

    await waitFor(() => expect(testIntegration).toHaveBeenCalledTimes(1))
    expect(testIntegration).toHaveBeenCalledWith('jira')
    await screen.findByRole('status') // success banner from the auto-test
  })

  it('a successful Jira test refreshes the verified method so the next switch asks for confirmation', async () => {
    const jira = mockJiraModeSettings('basic', '')
    testIntegration.mockImplementation(async () => {
      jira.setVerified('basic') // backend records the method whose test succeeded
      return { ok: true, message: 'ok' } as never
    })
    await openJiraTab()
    expect(get).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole('button', { name: 'Test connection (Jira)' }))
    await screen.findByRole('status') // success banner
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2)) // silent metadata refetch

    // Now that basic is verified, switching away is confirmed, not silent
    chooseJiraMethod('PAT (Bearer)')
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog).toHaveTextContent('Switch from Email + API token to PAT (Bearer)?')
    expect(put).not.toHaveBeenCalled()
  })

  it('a stale settings fetch resolving after a method switch does not overwrite the switch result', async () => {
    // basic selected, unverified → the Jira test verifies it server-side.
    const jira = mockJiraModeSettings('basic', '')
    // The manual test verifies basic; the post-switch AUTO-test (#346) is made
    // to fail here so it adds no success refetch that would muddy get counts.
    testIntegration.mockImplementationOnce(async () => {
      jira.setVerified('basic') // backend records the method whose test succeeded
      return { ok: true, message: 'ok' } as never
    })
    testIntegration.mockImplementation(
      async () => ({ ok: false, message: 'auto-test failed' } as never),
    )
    await openJiraTab()
    expect(get).toHaveBeenCalledTimes(1)

    // The test-triggered metadata refetch stays pending (captures OLD state)
    let resolveStale!: (value: TestSetting[]) => void
    get.mockImplementationOnce(
      () => new Promise<TestSetting[]>((r) => { resolveStale = r }),
    )

    fireEvent.click(screen.getByRole('button', { name: 'Test connection (Jira)' }))
    await screen.findByRole('status') // success banner
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2)) // stale fetch in flight

    // Switch basic → pat while the stale fetch is pending (unverified in UI
    // state, so no confirmation dialog). The switch's own refetch resolves first.
    chooseJiraMethod('PAT (Bearer)')
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'pat' } }),
    )
    await waitFor(() => expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)'))
    expect(shown('jira_pat')).toBe(true)
    expect(shown('jira_email')).toBe(false)

    // The stale response (old method basic, now verified) arrives LAST —
    // it must be dropped: final state still reflects the pat switch.
    const stale = baseSettings()
    stale.find((s) => s.key === 'jira_auth_mode')!.value = 'basic'
    stale.find((s) => s.key === 'jira_auth_mode')!.jira_verified_method = 'basic'
    resolveStale(stale)
    await waitFor(() => expect(get).toHaveBeenCalledTimes(3))

    expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)')
    expect(jiraAuthSelect()).not.toHaveTextContent('Email + API token')
    expect(shown('jira_pat')).toBe(true)
    expect(shown('jira_email')).toBe(false)
  })

  it('choosing none disables Jira immediately when the method was never verified (no method fields render while unset)', async () => {
    mockJiraModeSettings('basic', '')
    await openJiraTab()

    chooseJiraMethod('None — Jira disabled')
    expect(screen.queryByRole('alertdialog')).toBeNull()
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: '' } }),
    )
    await waitFor(() =>
      expect(jiraAuthSelect()).not.toHaveTextContent('Email + API token'),
    )
    expect(jiraAuthSelect()).toHaveTextContent('None — Jira disabled')
    expect(shown('jira_pat')).toBe(false)
    expect(shown('jira_email')).toBe(false)
    expect(shown('jira_oauth_client_secret')).toBe(false)
    // Method-independent rows stay visible
    expect(shown('jira_project_key')).toBe(true)
  })

  it('choosing none for a verified method asks for confirmation and disables Jira on confirm', async () => {
    mockJiraModeSettings('basic') // basic selected and test-verified
    await openJiraTab()

    chooseJiraMethod('None — Jira disabled')
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog).toHaveTextContent(/disables Jira until another method is selected/)
    expect(put).not.toHaveBeenCalled()

    fireEvent.click(within(dialog).getByRole('button', { name: 'Disable' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: '' } }),
    )
    await waitFor(() =>
      expect(jiraAuthSelect()).not.toHaveTextContent('Email + API token'),
    )
    expect(jiraAuthSelect()).toHaveTextContent('None — Jira disabled')
  })

  it('cancelling the disable confirmation keeps the method selected', async () => {
    mockJiraModeSettings('basic')
    await openJiraTab()

    chooseJiraMethod('None — Jira disabled')
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Cancel' }))

    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    expect(put).not.toHaveBeenCalled()
    expect(jiraAuthSelect()).toHaveTextContent('Email + API token')
  })

  it('surfaces a backend save-validation error in the Jira section and keeps the selection', async () => {
    mockJiraModeSettings('basic')
    const err = new ApiError(400, 'Bad Request', null)
    err.status = 400
    err.body = { detail: "Jira auth method 'pat' requires jira_pat" }
    put.mockRejectedValueOnce(err as never)

    await openJiraTab()
    chooseJiraMethod('PAT (Bearer)')
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Switch' }))

    const alerts = await screen.findAllByRole('alert')
    expect(alerts.some((a) => a.textContent?.includes("requires jira_pat"))).toBe(true)
    // The failed switch is not applied
    expect(jiraAuthSelect()).toHaveTextContent('Email + API token')
    expect(jiraAuthSelect()).not.toHaveTextContent('PAT (Bearer)')
  })

  it('shows the disabled hint when no method is selected', async () => {
    mockJiraModeSettings('')
    await openJiraTab()
    expect(jiraAuthSelect()).toHaveTextContent('None — Jira disabled')
    // The hint never checks a box — only the persisted setting does
    expect(jiraAuthSelect()).not.toHaveTextContent('Email + API token')
  })

  it('hides the disabled hint when a method is explicitly selected', async () => {
    mockJiraModeSettings('pat')
    await openJiraTab()
    expect(jiraAuthSelect()).not.toHaveTextContent('None — Jira disabled')
    expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)')
  })

  it('surfaces the backend error when testing with no method selected', async () => {
    mockJiraModeSettings('')
    testIntegration.mockResolvedValue({
      ok: false,
      message: 'No Jira auth method selected — choose one in Server Settings',
    } as never)
    await openJiraTab()

    fireEvent.click(screen.getByRole('button', { name: 'Test connection (Jira)' }))
    const banner = await screen.findByRole('status')
    expect(banner).toHaveTextContent('Connection failed')
    expect(banner).toHaveTextContent('No Jira auth method selected — choose one in Server Settings')
  })

  it('supersedes an in-flight Jira test when switching auth methods so the new method is always tested', async () => {
    mockJiraModeSettings('basic', '')
    const resolvers: Array<(v: { ok: boolean; message: string }) => void> = []
    testIntegration.mockImplementation(
      () => new Promise((r) => { resolvers.push(r) }) as never,
    )
    await openJiraTab()

    // Start a manual Jira probe for the old method (basic) and leave it in flight
    const jiraBtn = screen.getByRole('button', { name: 'Test connection (Jira)' })
    fireEvent.click(jiraBtn)
    expect(testIntegration).toHaveBeenCalledTimes(1)
    expect(jiraBtn).toBeDisabled()
    expect(jiraBtn).toHaveAccessibleName('Testing… (Jira)')

    // Switch to PAT while the first probe is still in flight — must force a fresh probe
    chooseJiraMethod('PAT (Bearer)')
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'pat' } }),
    )
    await waitFor(() => expect(testIntegration).toHaveBeenCalledTimes(2))
    expect(testIntegration).toHaveBeenLastCalledWith('jira')

    // Case 1: New probe (PAT) resolves first, stale probe (basic) resolves later and is ignored
    const getCallsAfterSwitch = get.mock.calls.length
    await act(async () => {
      resolvers[1]({ ok: false, message: 'PAT token missing' })
    })
    expect(screen.getByRole('status')).toHaveTextContent('PAT token missing')
    expect(jiraBtn).toBeEnabled()
    expect(jiraBtn).toHaveAccessibleName('Test connection (Jira)')

    await act(async () => {
      resolvers[0]({ ok: true, message: 'Stale basic verified' })
    })
    expect(screen.getByRole('status')).toHaveTextContent('PAT token missing')
    expect(screen.queryByText('Stale basic verified')).toBeNull()
    // Any successful Jira probe still refreshes authoritative server settings
    // so jira_verified_method never stays stale, even while the stale banner is ignored.
    await waitFor(() => expect(get).toHaveBeenCalledTimes(getCallsAfterSwitch + 1))

    // Case 2: Stale probe resolves BEFORE the forced new probe — spinner stays active until new probe finishes
    fireEvent.click(jiraBtn)
    expect(testIntegration).toHaveBeenCalledTimes(3)
    chooseJiraMethod('Atlassian service account token (ATST, Bearer)')
    await waitFor(() => expect(testIntegration).toHaveBeenCalledTimes(4))

    await act(async () => {
      resolvers[2]({ ok: false, message: 'Stale PAT error' })
    })
    expect(screen.queryByRole('status')).toBeNull()
    expect(jiraBtn).toBeDisabled()

    await act(async () => {
      resolvers[3]({ ok: true, message: 'ATST verified' })
    })
    expect(screen.getByRole('status')).toHaveTextContent('ATST verified')
    expect(jiraBtn).toBeEnabled()
  })

  it('refreshes jira_verified_method even after switching tabs or retrying a Jira probe, while ignoring stale banners', async () => {
    const jira = mockJiraModeSettings('basic', '')
    const resolvers: Array<(v: { ok: boolean; message: string }) => void> = []
    testIntegration.mockImplementation(
      () => new Promise((r) => { resolvers.push(r) }) as never,
    )
    await openJiraTab()
    expect(get).toHaveBeenCalledTimes(1)

    // Start Jira probe, then switch to CI Sources while it is still in flight
    fireEvent.click(screen.getByRole('button', { name: 'Test connection (Jira)' }))
    expect(testIntegration).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')

    // Backend persists jira_verified_method and the in-flight probe resolves ok
    jira.setVerified('basic')
    await act(async () => {
      resolvers[0]({ ok: true, message: 'Jira verified while away' })
    })
    // Banner stays discarded on CI Sources, but metadata still refetched
    expect(screen.queryByRole('status')).toBeNull()
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2))

    // Returning to Jira shows no stale banner, and switching away asks for confirmation
    fireEvent.click(screen.getByRole('tab', { name: 'Jira' }))
    await waitForRow('jira_project_key')
    expect(screen.queryByRole('status')).toBeNull()

    chooseJiraMethod('PAT (Bearer)')
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog).toHaveTextContent('Switch from Email + API token to PAT (Bearer)?')
    expect(put).not.toHaveBeenCalled()

    // Confirm switching to PAT (unverified while jira_verified_method is still 'basic');
    // this auto-starts a Jira probe (resolvers[1]).
    fireEvent.click(within(dialog).getByRole('button', { name: 'Switch' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'pat' } }),
    )
    await waitFor(() => expect(get).toHaveBeenCalledTimes(3))
    await waitFor(() => expect(testIntegration).toHaveBeenCalledTimes(2))

    // Tab round-trip + retry starts a newer probe (resolvers[2]) that supersedes resolvers[1]
    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')
    fireEvent.click(screen.getByRole('tab', { name: 'Jira' }))
    await waitForRow('jira_project_key')

    fireEvent.click(screen.getByRole('button', { name: 'Test connection (Jira)' }))
    expect(testIntegration).toHaveBeenCalledTimes(3)

    // Superseded probe succeeds on the server (persisting jira_verified_method='pat'):
    // its stale banner stays ignored, but settings still refresh so verification isn't missed.
    jira.setVerified('pat')
    await act(async () => {
      resolvers[1]({ ok: true, message: 'Superseded Jira ok' })
    })
    expect(screen.queryByRole('status')).toBeNull()
    await waitFor(() => expect(get).toHaveBeenCalledTimes(4))

    // Newer retry probe fails: banner shows the latest failure without clearing verification
    await act(async () => {
      resolvers[2]({ ok: false, message: 'Latest Jira failed' })
    })
    expect(screen.getByRole('status')).toHaveTextContent('Latest Jira failed')
    expect(get).toHaveBeenCalledTimes(4)

    // Disabling Jira must now open the confirmation dialog because PAT was verified server-side
    const putCallsBeforeDisable = put.mock.calls.length
    chooseJiraMethod('None — Jira disabled')
    const disableDialog = await screen.findByRole('alertdialog')
    expect(disableDialog).toHaveTextContent('PAT (Bearer)')
    expect(put).toHaveBeenCalledTimes(putCallsBeforeDisable)
  })
})

describe('ServerSettingsPage test connection buttons', () => {
  it('renders test buttons for the four category-level integrations and the Jenkins/Prow sections under CI Sources', async () => {
    renderPage()
    await waitForRow('public_base_url')

    for (const tab of ['Jira', 'GitHub issues', 'Report Portal', 'Datadog']) {
      fireEvent.click(screen.getByRole('tab', { name: tab }))
      const btn = await screen.findByRole('button', { name: `Test connection (${tab})` })
      expect(btn).toBeInTheDocument()
      expect(btn).toHaveTextContent('Test connection')
      // WCAG 2.5.3 Label in Name: accessible name must begin with the visible label verbatim
      expect(btn.getAttribute('aria-label')).toMatch(/^Test connection\b/)
    }
    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')
    // Uniquely addressable by accessible name without scoping to a section container
    const jenkinsBtn = screen.getByRole('button', { name: 'Test connection (Jenkins)' })
    const prowBtn = screen.getByRole('button', { name: 'Test connection (Prow)' })
    expect(jenkinsBtn).toHaveTextContent('Test connection')
    expect(prowBtn).toHaveTextContent('Test connection')
    expect(jenkinsBtn.getAttribute('aria-label')).toMatch(/^Test connection\b/)
    expect(prowBtn.getAttribute('aria-label')).toMatch(/^Test connection\b/)
    expect(section('jenkins')!).toContainElement(jenkinsBtn)
    expect(section('prow')!).toContainElement(prowBtn)

    for (const tab of ['Server', 'Dashboard', 'Analysis', 'Auth & Security', 'Notifications']) {
      fireEvent.click(screen.getByRole('tab', { name: tab }))
      await waitFor(() =>
        expect(screen.queryByRole('button', { name: /^Test connection \(.+\)$/ })).toBeNull(),
      )
    }
  })

  it('shows a success banner with message and details, dismissed on tab change', async () => {
    testIntegration.mockResolvedValue({
      ok: true,
      message: 'Jenkins reachable',
      details: { url: 'https://jenkins.example.com' },
    } as never)

    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')
    fireEvent.click(screen.getByRole('button', { name: 'Test connection (Jenkins)' }))

    const banner = await within(section('jenkins')!).findByRole('status')
    expect(banner).toHaveTextContent('Connection successful')
    expect(banner).toHaveTextContent('Jenkins reachable')
    expect(banner).toHaveTextContent('jenkins.example.com')
    expect(testIntegration).toHaveBeenCalledWith('jenkins')

    // Banner dismisses on tab change
    fireEvent.click(screen.getByRole('tab', { name: 'Jira' }))
    await waitFor(() => expect(screen.queryByRole('status')).toBeNull())
  })

  it('shows a failure banner from the mocked response', async () => {
    testIntegration.mockResolvedValue({ ok: false, message: 'Connection refused' } as never)

    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Jira' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Test connection (Jira)' }))

    const banner = await screen.findByRole('status')
    expect(banner).toHaveTextContent('Connection failed')
    expect(banner).toHaveTextContent('Connection refused')
    expect(testIntegration).toHaveBeenCalledWith('jira')
  })

  it('does not re-show a test banner that resolves after a tab change', async () => {
    let resolveJenkins!: (value: { ok: boolean; message: string }) => void
    let resolveProw!: (value: { ok: boolean; message: string }) => void
    testIntegration.mockImplementation((integration) => {
      if (integration === 'jenkins') {
        return new Promise((r) => { resolveJenkins = r }) as never
      }
      return new Promise((r) => { resolveProw = r }) as never
    })

    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')
    fireEvent.click(screen.getByRole('button', { name: 'Test connection (Jenkins)' }))
    fireEvent.click(screen.getByRole('button', { name: 'Test connection (Prow)' }))

    // Switch tabs while both tests are still in flight
    fireEvent.click(screen.getByRole('tab', { name: 'Jira' }))
    await act(async () => {
      resolveJenkins({ ok: true, message: 'late jenkins success' })
      resolveProw({ ok: false, message: 'late prow failure' })
    })
    await waitFor(() => expect(screen.queryByRole('status')).toBeNull())

    // Returning to the tab must not show either stale result and both buttons are re-enabled
    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')
    expect(screen.getByRole('button', { name: 'Test connection (Jenkins)' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Test connection (Prow)' })).toBeEnabled()
    expect(screen.queryByRole('status')).toBeNull()
  })

  it('runs concurrent Jenkins and Prow tests independently, blocks duplicate probes, and renders both banners in either resolution order', async () => {
    const resolvers: Record<string, Array<(value: { ok: boolean; message: string }) => void>> = {
      jenkins: [],
      prow: [],
    }
    testIntegration.mockImplementation((integration) =>
      new Promise((r) => {
        resolvers[integration].push(r)
      }) as never,
    )

    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')

    const jenkinsBtn = screen.getByRole('button', { name: 'Test connection (Jenkins)' })
    const prowBtn = screen.getByRole('button', { name: 'Test connection (Prow)' })

    // Synchronous double-click on Jenkins must only fire one probe
    fireEvent.click(jenkinsBtn)
    fireEvent.click(jenkinsBtn)
    expect(testIntegration).toHaveBeenCalledTimes(1)
    expect(testIntegration).toHaveBeenCalledWith('jenkins')

    // Starting Prow while Jenkins is still in-flight keeps BOTH spinners active
    fireEvent.click(prowBtn)
    expect(testIntegration).toHaveBeenCalledTimes(2)
    expect(testIntegration).toHaveBeenLastCalledWith('prow')
    expect(jenkinsBtn).toBeDisabled()
    expect(jenkinsBtn).toHaveTextContent('Testing…')
    expect(jenkinsBtn).toHaveAccessibleName('Testing… (Jenkins)')
    expect(prowBtn).toBeDisabled()
    expect(prowBtn).toHaveTextContent('Testing…')
    expect(prowBtn).toHaveAccessibleName('Testing… (Prow)')

    // Order 1: Prow resolves first → Prow banner renders, Jenkins keeps spinning
    await act(async () => {
      resolvers.prow.shift()!({ ok: false, message: 'Prow timeout' })
    })
    expect(within(section('prow')!).getByRole('status')).toHaveTextContent('Prow timeout')
    expect(prowBtn).toBeEnabled()
    expect(prowBtn).toHaveTextContent('Test connection')
    expect(prowBtn).toHaveAccessibleName('Test connection (Prow)')
    expect(jenkinsBtn).toBeDisabled()
    expect(jenkinsBtn).toHaveTextContent('Testing…')

    // Jenkins resolves second → BOTH banners are visible simultaneously
    await act(async () => {
      resolvers.jenkins.shift()!({ ok: true, message: 'Jenkins healthy' })
    })
    expect(within(section('jenkins')!).getByRole('status')).toHaveTextContent('Jenkins healthy')
    expect(within(section('prow')!).getByRole('status')).toHaveTextContent('Prow timeout')
    expect(jenkinsBtn).toBeEnabled()

    // Order 2: Re-run both concurrently, Jenkins resolves first then Prow
    fireEvent.click(jenkinsBtn)
    // Retesting Jenkins clears only Jenkins's banner, leaving Prow's result intact
    expect(within(section('jenkins')!).queryByRole('status')).toBeNull()
    expect(within(section('prow')!).getByRole('status')).toHaveTextContent('Prow timeout')

    fireEvent.click(prowBtn)
    expect(jenkinsBtn).toHaveTextContent('Testing…')
    expect(prowBtn).toHaveTextContent('Testing…')

    await act(async () => {
      resolvers.jenkins.shift()!({ ok: true, message: 'Jenkins second pass' })
    })
    expect(within(section('jenkins')!).getByRole('status')).toHaveTextContent('Jenkins second pass')
    expect(jenkinsBtn).toBeEnabled()
    expect(prowBtn).toBeDisabled()
    expect(prowBtn).toHaveTextContent('Testing…')

    await act(async () => {
      resolvers.prow.shift()!({ ok: true, message: 'Prow recovered' })
    })
    expect(within(section('jenkins')!).getByRole('status')).toHaveTextContent('Jenkins second pass')
    expect(within(section('prow')!).getByRole('status')).toHaveTextContent('Prow recovered')
    expect(prowBtn).toBeEnabled()
  })

  it('disables only the edited section test button while a field in that section is being edited', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'CI Sources' }))
    await expandSection('jenkins', 'Jenkins')
    await waitForRow('jenkins_url')

    const jenkinsButton = screen.getByRole('button', { name: 'Test connection (Jenkins)' })
    const prowButton = screen.getByRole('button', { name: 'Test connection (Prow)' })
    expect(jenkinsButton).toBeEnabled()
    expect(prowButton).toBeEnabled()

    fireEvent.click(screen.getByRole('button', { name: 'Edit JENKINS_USER' }))
    expect(screen.getByRole('button', { name: 'Test connection (Jenkins)' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Test connection (Prow)' })).toBeEnabled()

    // Cancel editing → re-enabled
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Test connection (Jenkins)' })).toBeEnabled(),
    )
  })
})

describe('ServerSettingsPage active server providers', () => {
  async function openAnalysisTab() {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Analysis' }))
    await waitForRow('active_server_providers')
  }

  function restricted(value: string, extra: Partial<TestSetting> = {}): TestSetting[] {
    const settings = baseSettings()
    Object.assign(settings.find((s) => s.key === 'active_server_providers')!, { value, ...extra })
    return settings
  }

  function providerBoxes(): HTMLElement[] {
    return ['gemini', 'openai', 'vertex-claude'].map(
      (p) => screen.getByRole('checkbox', { name: p }) as HTMLElement,
    )
  }

  it('renders the provider checkboxes immediately, all checked for an empty value', async () => {
    await openAnalysisTab()

    for (const box of providerBoxes()) expect(box).toBeChecked()
    expect(screen.queryByRole('button', { name: 'Configure providers' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument()
  })

  it('renders the ambient auth provider multiselect, which admins now own (#379)', async () => {
    get.mockImplementation(async (url: unknown) => {
      const settings = [
        ...baseSettings(),
        mk('ambient_auth_providers', 'Analysis', 'vertex-claude', {
          options: null,
          options_source: 'providers',
          multiple: true,
        }),
      ]
      if (String(url) === '/api/ai-models') return { providers: { 'vertex-claude': [] } } as never
      return settings as never
    })

    await openAnalysisTab()
    expect(shown('ambient_auth_providers')).toBe(true)
    expect(screen.getByRole('button', { name: 'Remove vertex-claude' })).toBeInTheDocument()
  })

  it('renders the stored restriction as the checked subset', async () => {
    get.mockResolvedValue(restricted('gemini,vertex-claude') as never)

    await openAnalysisTab()
    const [gemini, openai, claude] = providerBoxes()
    expect(gemini).toBeChecked()
    expect(openai).not.toBeChecked()
    expect(claude).toBeChecked()
  })

  it('toggling changes only the draft — no save fires before Save', async () => {
    await openAnalysisTab()

    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    expect(screen.getByRole('checkbox', { name: 'openai' })).not.toBeChecked()
    expect(screen.getByRole('button', { name: 'Save' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeInTheDocument()
    expect(put).not.toHaveBeenCalled()
  })

  it('Save persists the checked ids when some providers are unchecked', async () => {
    await openAnalysisTab()

    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { active_server_providers: 'gemini,vertex-claude' },
      }),
    )
  })

  it('checking every visible provider saves all-active even when discovery omits a stored id (#380)', async () => {
    // vertex-claude is stored but no longer discovered: it has no checkbox, and
    // all visible providers checked means "all active" (empty value).
    get.mockResolvedValue(
      restricted('gemini,vertex-claude', { options: ['gemini', 'openai'] }) as never,
    )

    await openAnalysisTab()
    expect(screen.queryByRole('checkbox', { name: 'vertex-claude' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { active_server_providers: '' },
      }),
    )
  })

  it('Save persists an empty value when everything ends up checked (all active)', async () => {
    get.mockResolvedValue(restricted('gemini') as never)

    await openAnalysisTab()
    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    fireEvent.click(screen.getByRole('checkbox', { name: 'vertex-claude' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { active_server_providers: '' },
      }),
    )
    // The draft is consumed by the save: no Save left for the same selection
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument())
  })

  it('unchecking every visible provider saves the empty value even with an undiscovered stored id (#380)', async () => {
    // Saved value must stay "all active": appending the undiscovered id first
    // would turn it into a one-provider allowlist disabling the visible ones.
    get.mockResolvedValue(
      restricted('gemini,vertex-claude', { options: ['gemini', 'openai'] }) as never,
    )

    await openAnalysisTab()
    fireEvent.click(screen.getByRole('checkbox', { name: 'gemini' }))

    expect(
      screen.getByText(/No providers selected — saving this activates ALL server providers/),
    ).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { active_server_providers: '' },
      }),
    )
  })

  it('saves the visible subset plus undiscovered stored ids (#380)', async () => {
    // A real subset is the only case where undiscovered stored ids ride along:
    // dropping them would silently narrow the restriction.
    get.mockResolvedValue(
      restricted('gemini,vertex-claude', { options: ['gemini', 'openai'] }) as never,
    )

    await openAnalysisTab()
    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    fireEvent.click(screen.getByRole('checkbox', { name: 'gemini' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { active_server_providers: 'openai,vertex-claude' },
      }),
    )
  })

  it('unchecking everything saves the empty value (empty = all, never "none")', async () => {
    await openAnalysisTab()

    for (const provider of ['gemini', 'openai', 'vertex-claude']) {
      fireEvent.click(screen.getByRole('checkbox', { name: provider }))
    }
    expect(
      screen.getByText(/No providers selected — saving this activates ALL server providers/),
    ).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { active_server_providers: '' },
      }),
    )
  })

  it('Cancel restores the stored value and fires no save', async () => {
    get.mockResolvedValue(restricted('gemini') as never)

    await openAnalysisTab()
    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    expect(screen.getByRole('checkbox', { name: 'openai' })).toBeChecked()

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.getByRole('checkbox', { name: 'gemini' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'openai' })).not.toBeChecked()
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument()
    expect(put).not.toHaveBeenCalled()
  })

  it('hides Save and Cancel once the draft matches the stored value again', async () => {
    get.mockResolvedValue(restricted('gemini') as never)

    await openAnalysisTab()
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    expect(screen.getByRole('button', { name: 'Save' })).toBeInTheDocument()

    // Toggling back to the stored selection clears the dirty state
    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument()
  })

  it('matches saved provider IDs case-insensitively and saves canonical spelling', async () => {
    get.mockResolvedValue(restricted('Gemini,OpenAI') as never)

    await openAnalysisTab()
    expect(screen.getByRole('checkbox', { name: 'gemini' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'openai' })).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'vertex-claude' })).not.toBeChecked()

    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { active_server_providers: 'gemini' },
      }),
    )
  })

  it('drops the unsaved draft when the stored value is reset, so Save cannot restore it', async () => {
    const settings = restricted('gemini', { source: 'db' })
    let reset = false
    get.mockImplementation(async () => (reset ? baseSettings() : settings))
    const del = vi.mocked(api.delete)
    del.mockImplementation(async () => {
      reset = true
      return {}
    })

    await openAnalysisTab()
    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    expect(screen.getByRole('button', { name: 'Save' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Reset' }))
    await waitFor(() =>
      expect(del).toHaveBeenCalledWith('/api/admin/settings/active_server_providers'),
    )
    // Draft dropped: the row renders the refetched (unrestricted) value, not the
    // pre-reset selection, and there is no stale Save left to click
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument())
    for (const box of providerBoxes()) expect(box).toBeChecked()
  })

  it('shows updated_by and the history toggle for a db-sourced value', async () => {
    get.mockResolvedValue(restricted('gemini', { source: 'db', updated_by: 'admin' }) as never)

    await openAnalysisTab()
    expect(screen.getByText('Modified by admin')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Show history' })).toBeInTheDocument()
  })

  it('names the next step when no server provider is configured at all (#586)', async () => {
    // Empty options + empty value means nothing is configured — not a
    // failed discovery, so the "unavailable" warning must stay away.
    get.mockResolvedValue(restricted('', { options: [] }) as never)

    await openAnalysisTab()
    expect(screen.getByText(/No server providers configured/)).toBeInTheDocument()
    expect(screen.getByText(/add a key under Server providers/)).toBeInTheDocument()
    expect(screen.queryByText(/Provider discovery is currently unavailable/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Restricted to:/)).not.toBeInTheDocument()
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
  })

  it('renders the description served by the settings API in the label tooltip', async () => {
    await openAnalysisTab()
    // No hardcoded copy in the page: the backend description is the single
    // source, and since #585 it lives in the label tooltip, not on the row.
    const tooltip = await labelTooltip('active server providers')
    expect(tooltip.querySelector('[data-setting-description]')?.textContent).toBe(
      'Description for active_server_providers',
    )
  })

  it('keeps the stored restriction read-only with a reset when no listed provider holds a credential', async () => {
    // An empty options list now means no provider holds a credential, not that
    // discovery failed: the stored restriction still wins and must never fall
    // through to the "nothing configured" copy (#586).
    get.mockResolvedValue(
      restricted('gemini', { options: [], source: 'db', updated_by: 'admin' }) as never,
    )

    await openAnalysisTab()
    expect(screen.getByText('Restricted to:')).toBeInTheDocument()
    expect(screen.getByText(/none of the listed providers currently holds a credential/)).toBeInTheDocument()
    expect(screen.queryByText(/No server providers configured/)).not.toBeInTheDocument()
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()

    const del = vi.mocked(api.delete)
    del.mockResolvedValue({} as never)
    fireEvent.click(screen.getByRole('button', { name: 'Reset' }))
    await waitFor(() =>
      expect(del).toHaveBeenCalledWith('/api/admin/settings/active_server_providers'),
    )
    // Silent refetch after reset
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2))
  })
})

describe('ServerSettingsPage AI model field width (#372)', () => {
  it('lets the AI model combobox grow instead of capping it at max-w-md', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Analysis' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Configure model' }))

    const combobox = await screen.findByTestId('model-combobox')
    expect(combobox).toHaveClass('flex-1', 'min-w-0', 'max-w-3xl')
    expect(combobox).not.toHaveClass('max-w-md')
  })
})

describe('ServerSettingsPage save refetch gating', () => {
  it('keeps controls disabled until the post-save refetch resolves', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'CI Sources' }))
    await expandSection('jenkins', 'Jenkins')
    fireEvent.click(screen.getByRole('button', { name: 'Edit JENKINS_USER' }))

    // The post-save silent refetch stays pending until we resolve it
    let resolveRefetch!: (value: TestSetting[]) => void
    const refetch = new Promise<TestSetting[]>((r) => {
      resolveRefetch = r
    })
    get.mockReturnValueOnce(refetch as never)

    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1))

    // Save succeeded but the refetch is in flight: the editor stays disabled
    const savingButton = await screen.findByRole('button', { name: /saving/i })
    expect(savingButton).toBeDisabled()

    resolveRefetch(baseSettings())
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: /saving/i })).toBeNull(),
    )
    expect(shown('jenkins_user')).toBe(true)
  })
})

describe('ServerSettingsPage revealed value cache (#343)', () => {
  // get mock serving the settings list, and decrypted values for reveal_key calls.
  // The returned `revealed` map is mutable so a test can change what the next
  // reveal returns (e.g. after a save changed the stored value).
  function mockGet(opts: { revealed?: Record<string, string>; base?: TestSetting[] } = {}) {
    const base = opts.base ?? baseSettings()
    const revealed = opts.revealed ?? {}
    get.mockImplementation(async (url: unknown) => {
      const key = typeof url === 'string' ? url.match(/reveal_key=([^&]+)/)?.[1] : undefined
      if (key) {
        const settings = baseSettings()
        const item = settings.find((s) => s.key === decodeURIComponent(key))
        if (item) item.value = revealed[key] ?? ''
        return settings
      }
      return base
    })
    return revealed
  }

  // The marker is the key of a row that only that tab renders (the env var is
  // a tooltip now, E2E-F27).
  async function openTab(name: string, markerKey: string, sectionToExpand?: [string, string]) {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name }))
    if (sectionToExpand) await expandSection(sectionToExpand[0], sectionToExpand[1])
    await waitForRow(markerKey)
  }

  it('clears the cached reveal on save — row shows the fresh value without a remount, and a new reveal shows the new value', async () => {
    const revealed = mockGet({ revealed: { jenkins_password: 'decrypted-old' } })
    await openTab('CI Sources', 'jenkins_password', ['jenkins', 'Jenkins'])

    // Reveal → row shows the decrypted value
    fireEvent.click(screen.getByRole('button', { name: 'Reveal value' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }).textContent).toBe('decrypted-old'),
    )

    // Save a new value
    fireEvent.click(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }))
    fireEvent.change(screen.getByLabelText('Edit JENKINS_PASSWORD'), {
      target: { value: 'new-pass' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { jenkins_password: 'new-pass' }, // pragma: allowlist secret
      }),
    )

    // Silent refetch + cleared reveal: the row falls back to the fresh masked value
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }).textContent).toBe('••••••••'),
    )
    expect(screen.queryByText('decrypted-old')).not.toBeInTheDocument()
    // Row stayed mounted (no skeleton) and is masked again
    expect(document.querySelector('.animate-pulse')).toBeNull()
    expect(screen.getByRole('button', { name: 'Reveal value' })).toBeInTheDocument()

    // Revealing again fetches the NEW decrypted value
    revealed.jenkins_password = 'decrypted-new' // pragma: allowlist secret
    fireEvent.click(screen.getByRole('button', { name: 'Reveal value' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }).textContent).toBe('decrypted-new'),
    )
  })

  it('drops a reveal response that arrives after a save cleared the cache', async () => {
    // The reveal GET stays pending until the test resolves it — after the save
    // has already refetched and cleared the cached reveal.
    let resolveReveal!: (value: TestSetting[]) => void
    get.mockImplementation(async (url: unknown) => {
      const key = typeof url === 'string' ? url.match(/reveal_key=([^&]+)/)?.[1] : undefined
      if (key) return new Promise<TestSetting[]>((r) => { resolveReveal = r })
      return baseSettings()
    })
    await openTab('CI Sources', 'jenkins_password', ['jenkins', 'Jenkins'])

    // Start the reveal — its response is deferred
    fireEvent.click(screen.getByRole('button', { name: 'Reveal value' }))

    // Save a new value while the reveal is still in flight
    fireEvent.click(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }))
    fireEvent.change(screen.getByLabelText('Edit JENKINS_PASSWORD'), {
      target: { value: 'new-pass' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1))

    // Save completed: the row shows the fresh masked value
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }).textContent).toBe('••••••••'),
    )

    // The stale reveal response finally arrives with the OLD secret
    const stale = baseSettings()
    stale.find((s) => s.key === 'jenkins_password')!.value = 'decrypted-old' // pragma: allowlist secret
    resolveReveal(stale)

    // The late response must not resurrect the old secret — the row stays masked
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }).textContent).toBe('••••••••'),
    )
    expect(screen.queryByText('decrypted-old')).not.toBeInTheDocument()
  })

  it('clears the cached reveal on reset', async () => {
    const settings = baseSettings()
    const pw = settings.find((s) => s.key === 'jenkins_password')!
    pw.source = 'db'
    mockGet({ revealed: { jenkins_password: 'decrypted-old' }, base: settings }) // pragma: allowlist secret
    await openTab('CI Sources', 'jenkins_password', ['jenkins', 'Jenkins'])

    fireEvent.click(screen.getByRole('button', { name: 'Reveal value' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }).textContent).toBe('decrypted-old'),
    )

    // Reset via the editor (the reset affordance lives in edit mode)
    fireEvent.click(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }))
    const del = vi.mocked(api.delete)
    del.mockResolvedValue({} as never)
    fireEvent.click(screen.getByRole('button', { name: 'Reset to default' }))
    await waitFor(() => expect(del).toHaveBeenCalledWith('/api/admin/settings/jenkins_password'))

    // The generic row stays in edit mode after a reset — close it to see the display value
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

    // Fresh refetched value wins over the stale cached reveal
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }).textContent).toBe('••••••••'),
    )
    expect(screen.queryByText('decrypted-old')).not.toBeInTheDocument()
  })

  it('keeps reveals of other keys when saving an unrelated setting', async () => {
    // Explicit basic mode so only one sensitive Jira field (jira_api_token) renders
    const base = baseSettings()
    base.find((s) => s.key === 'jira_auth_mode')!.value = 'basic'
    mockGet({ revealed: { jira_api_token: 'decrypted-jira' }, base })
    await openTab('Jira', 'jira_api_token')

    fireEvent.click(screen.getByRole('button', { name: 'Reveal value' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Edit JIRA_API_TOKEN' }).textContent).toBe('decrypted-jira'),
    )

    // Save jenkins_password — an unrelated key — on another tab
    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await expandSection('jenkins', 'Jenkins')
    fireEvent.click(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }))
    fireEvent.change(screen.getByLabelText('Edit JENKINS_PASSWORD'), {
      target: { value: 'new-pass' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1))

    // The jira_api_token reveal survives: only the saved key was cleared
    fireEvent.click(screen.getByRole('tab', { name: 'Jira' }))
    expect(screen.getByRole('button', { name: 'Edit JIRA_API_TOKEN' }).textContent).toBe('decrypted-jira')
    expect(screen.getByRole('button', { name: 'Hide value' })).toBeInTheDocument()
  })
})

// E2E-F31 — an empty secret must not pretend to hold a value.
describe('ServerSettingsPage empty secret (#379)', () => {
  const SECRET = 'https://hooks.example.com/services/secret' // pragma: allowlist secret
  const editSlack = () => screen.getByRole('button', { name: 'Edit SLACK_WEBHOOK_URL' })

  async function slackRow() {
    fireEvent.click(await screen.findByRole('tab', { name: 'Notifications' }))
    const found = await waitFor(() => {
      const element = row('slack_webhook_url')
      expect(element).not.toBeNull()
      return element as HTMLElement
    })
    return found
  }

  it('renders nothing stored as empty — no dots, no reveal control', async () => {
    get.mockResolvedValue([
      mk('slack_webhook_url', 'Notifications', '', { sensitive: true, is_set: false }),
    ] as never)
    renderPage()

    const slack = await slackRow()
    expect(within(slack).getByRole('button', { name: 'Edit SLACK_WEBHOOK_URL' })).toHaveTextContent(
      '(empty)',
    )
    expect(within(slack).queryByRole('button', { name: 'Reveal value' })).toBeNull()
    expect(slack).not.toHaveTextContent('••••••••')
  })

  it('shows dots and a working reveal when a value is stored', async () => {
    const settings = [
      mk('slack_webhook_url', 'Notifications', '••••••••', { sensitive: true, is_set: true }),
    ]
    get.mockImplementation(async (url: unknown) => {
      if (typeof url === 'string' && url.includes('reveal_key=')) {
        return [mk('slack_webhook_url', 'Notifications', SECRET, { sensitive: true, is_set: true })] as never
      }
      return settings as never
    })
    renderPage()

    const slack = await slackRow()
    expect(editSlack().textContent).toBe('••••••••')
    fireEvent.click(within(slack).getByRole('button', { name: 'Reveal value' }))
    await waitFor(() => expect(editSlack().textContent).toBe(SECRET))
  })

  it('switches to dots and an eye after saving, and back to empty on reset', async () => {
    const settings = [
      mk('slack_webhook_url', 'Notifications', '', { sensitive: true, is_set: false, source: 'db' }),
    ]
    // A stored secret is masked on the next read, like the real API.
    get.mockImplementation(async (url: unknown) => {
      if (typeof url === 'string' && url.includes('reveal_key=')) {
        return settings.map(s => ({ ...s, value: s.is_set ? SECRET : '' })) as never
      }
      return settings as never
    })
    put.mockImplementation(async (_url: string, body?: unknown) => {
      const updates = (body as { settings?: Record<string, string> }).settings ?? {}
      for (const [key, value] of Object.entries(updates)) {
        Object.assign(settings.find(s => s.key === key)!, {
          value: value ? '••••••••' : '',
          is_set: Boolean(value),
          source: 'db',
        })
      }
      return {} as never
    })
    vi.mocked(api.delete).mockImplementation(async () => {
      Object.assign(settings[0], { value: '', is_set: false, source: 'db' })
      return {} as never
    })
    renderPage()

    await slackRow()
    expect(editSlack()).toHaveTextContent('(empty)')
    expect(screen.queryByRole('button', { name: 'Reveal value' })).toBeNull()

    fireEvent.click(editSlack())
    fireEvent.change(screen.getByLabelText('Edit SLACK_WEBHOOK_URL'), { target: { value: SECRET } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(editSlack().textContent).toBe('••••••••'))
    expect(screen.getByRole('button', { name: 'Reveal value' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Reveal value' }))
    await waitFor(() => expect(editSlack().textContent).toBe(SECRET))

    // Reset → nothing stored again, so the empty treatment comes back.
    fireEvent.click(editSlack())
    fireEvent.click(screen.getByRole('button', { name: 'Reset to default' }))
    await waitFor(() => expect(api.delete).toHaveBeenCalledWith('/api/admin/settings/slack_webhook_url'))
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(editSlack().textContent).toBe('(empty)'))
    expect(screen.queryByRole('button', { name: 'Reveal value' })).toBeNull()
  })
})

describe('ServerSettingsPage Jira field visibility', () => {
  it('finds auth-method-hidden Jira fields in search results', async () => {
    mockJiraModeSettings('basic')
    renderPage()
    await waitForRow('public_base_url')

    // jira_pat is hidden while Email+token is the selected method
    fireEvent.click(screen.getByRole('tab', { name: 'Jira' }))
    await waitForRow('jira_project_key')
    expect(shown('jira_pat')).toBe(false)

    // Search shows every matching Jira field regardless of method hiding
    fireEvent.change(screen.getByLabelText('Search settings'), { target: { value: 'jira_pat' } })
    await waitForRow('jira_pat')
    // Header count matches the visible rows
    expect(screen.getByText('(1 setting)')).toBeInTheDocument()
  })

  it('cancels an open edit on a field hidden by the newly selected method', async () => {
    mockJiraModeSettings('basic')
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Jira' }))
    await waitForRow('jira_project_key')

    // Open an edit on a basic-method field
    fireEvent.click(screen.getByRole('button', { name: 'Edit JIRA_EMAIL' }))
    const testButton = screen.getByRole('button', { name: 'Test connection (Jira)' })
    expect(testButton).toBeDisabled()

    // Switching to PAT hides JIRA_EMAIL — the edit is canceled, not stranded
    chooseJiraMethod('PAT (Bearer)')
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Switch' }))
    await waitFor(() => expect(testButton).toBeEnabled())
    expect(screen.queryByLabelText('Edit JIRA_EMAIL')).not.toBeInTheDocument()
    expect(shown('jira_email')).toBe(false)
    expect(shown('jira_pat')).toBe(true)
  })

  it('keeps an open editor and its draft when switching to a method that still shows the field', async () => {
    mockJiraModeSettings('basic')
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Jira' }))
    await waitForRow('jira_email')

    // Draft an edit on a method-independent field (visible under every method)
    fireEvent.click(screen.getByRole('button', { name: 'Edit JIRA_SITE_URL' }))
    fireEvent.change(screen.getByLabelText('Edit JIRA_SITE_URL'), {
      target: { value: 'https://draft.example.com' },
    })

    // Switch basic → PAT (verified method: confirmation dialog, then save)
    chooseJiraMethod('PAT (Bearer)')
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Switch' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'pat' } }),
    )
    await waitFor(() => expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)'))

    // jira_site_url stays visible under PAT: the editor survives the switch with its draft
    expect(screen.getByLabelText('Edit JIRA_SITE_URL')).toHaveValue('https://draft.example.com')
    expect(shown('jira_pat')).toBe(true)
    expect(shown('jira_email')).toBe(false)
  })
})

describe('ServerSettingsPage env parity (#347)', () => {
  function paritySettings(): TestSetting[] {
    return [
      ...baseSettings(),
      // Restart-tagged settings promoted from _SERVER_ONLY_SETTINGS
      mk('default_user_role', 'Auth & Security', 'user', { restart_required: true }),
      mk('session_ttl_hours', 'Auth & Security', '24', { type: 'integer' }),
      // Sidecar settings (restart-required) on the Advanced tab, except the log
      // level, which ships on Logging beside the other log settings.
      mk('sidecar_host', 'Advanced', '127.0.0.1', { restart_required: true }),
      mk('sidecar_port', 'Advanced', '8087', { type: 'integer', restart_required: true }),
      mk('sidecar_url', 'Advanced', '', { restart_required: true }),
      mk('pi_sidecar_log_level', 'Logging', 'info', { restart_required: true }),
      mk('node_binary', 'Advanced', '', { restart_required: true }),
      mk('pi_sidecar_transcripts_dir', 'Advanced', '', { restart_required: true }),
      // Promoted Notifications settings
      mk('smtp_host', 'Notifications', 'smtp.example.com'),
      mk('smtp_port', 'Notifications', '587', { type: 'integer' }),
      mk('smtp_user', 'Notifications', 'bot'),
      mk('smtp_password', 'Notifications', 'secret', { sensitive: true }),
      mk('smtp_from', 'Notifications', 'rootcoz@example.com'),
      mk('slack_webhook_url', 'Notifications', 'https://hooks', { sensitive: true }),
      mk('alert_email_to', 'Notifications', ''),
    ]
  }

  it('renders the Advanced, Logging and Notifications categories as tabs with their rows', async () => {
    get.mockResolvedValue(paritySettings() as never)
    renderPage()
    await waitForRow('public_base_url')

    const tabs = screen.getAllByRole('tab').map((t) => t.textContent)
    expect(tabs).toContain('Advanced')
    expect(tabs).toContain('Logging')
    expect(tabs).toContain('Notifications')

    fireEvent.click(screen.getByRole('tab', { name: 'Advanced' }))
    await waitForRow('sidecar_host')
    expect(shown('sidecar_port')).toBe(true)

    // pi_sidecar_log_level ships on Logging, beside the other log settings.
    fireEvent.click(screen.getByRole('tab', { name: 'Logging' }))
    await waitForRow('pi_sidecar_log_level')

    fireEvent.click(screen.getByRole('tab', { name: 'Notifications' }))
    await waitForRow('smtp_host')
    expect(shown('alert_email_to')).toBe(true)
  })

  it('shows restart badges on every restart-tagged setting row', async () => {
    get.mockResolvedValue(paritySettings() as never)
    renderPage()
    await waitForRow('public_base_url')

    // Advanced: the 5 sidecar settings it keeps are all restart-tagged
    fireEvent.click(screen.getByRole('tab', { name: 'Advanced' }))
    await waitForRow('sidecar_host')
    expect(screen.getAllByLabelText('Restart required')).toHaveLength(5)

    // Logging: pi_sidecar_log_level is restart-tagged too
    fireEvent.click(screen.getByRole('tab', { name: 'Logging' }))
    await waitForRow('pi_sidecar_log_level')
    expect(screen.getAllByLabelText('Restart required')).toHaveLength(1)

    // Auth & Security: default_user_role carries the badge too
    fireEvent.click(screen.getByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('default_user_role')
    expect(screen.getAllByLabelText('Restart required')).toHaveLength(1)
  })

  it('renders sensitive Notification rows masked with a reveal affordance', async () => {
    get.mockResolvedValue(paritySettings() as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Notifications' }))
    await waitForRow('smtp_host')

    expect(screen.getAllByText('••••••••').length).toBeGreaterThanOrEqual(2)
    expect(screen.getAllByRole('button', { name: 'Reveal value' }).length).toBeGreaterThanOrEqual(2)
  })

  it('saves a promoted setting row (session TTL) through the normal flow', async () => {
    get.mockResolvedValue(paritySettings() as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Edit SESSION_TTL_HOURS' }))

    fireEvent.change(screen.getByLabelText('Edit SESSION_TTL_HOURS'), { target: { value: '48' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { session_ttl_hours: '48' },
      }),
    )
  })

  it('saves the lockout threshold as typed, with the 0-disables hint', async () => {
    get.mockResolvedValue([
      mk('login_lockout_threshold', 'Auth & Security', '5', {
        type: 'integer',
        description: 'Consecutive failed logins that lock an account on this server.',
      }),
    ] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('login_lockout_threshold')
    expect(
      screen.getByText('Failed logins before the account locks. 0 disables lockout.'),
    ).toBeInTheDocument()

    // 0 means "lockout off" — a real value, saved exactly as typed (no clamping)
    fireEvent.click(screen.getByRole('button', { name: 'Edit LOGIN_LOCKOUT_THRESHOLD' }))
    fireEvent.change(screen.getByLabelText('Edit LOGIN_LOCKOUT_THRESHOLD'), { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { login_lockout_threshold: '0' },
      }),
    )

    fireEvent.click(await screen.findByRole('button', { name: 'Edit LOGIN_LOCKOUT_THRESHOLD' }))
    fireEvent.change(screen.getByLabelText('Edit LOGIN_LOCKOUT_THRESHOLD'), { target: { value: '7' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { login_lockout_threshold: '7' },
      }),
    )
  })

  it('shows the trust warning from the save response for a non-loopback sidecar host', async () => {
    get.mockResolvedValue(paritySettings() as never)
    put.mockResolvedValueOnce({
      updated: ['sidecar_host'],
      warnings: ['sidecar_host is not a loopback address — only bind a host you fully trust.'],
    } as never)

    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Advanced' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Edit SIDECAR_HOST' }))

    fireEvent.change(screen.getByLabelText('Edit SIDECAR_HOST'), { target: { value: '0.0.0.0' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    expect(await screen.findByRole('status')).toHaveTextContent(/only bind a host you fully trust/)

    // The warning clears on the next save
    fireEvent.click(screen.getByRole('button', { name: 'Edit SIDECAR_HOST' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(screen.queryByRole('status')).toBeNull())
  })

  it('no longer renders the standalone Free AI models card in the Analysis tab', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Analysis' }))
    await waitForRow('active_server_providers')
    expect(screen.queryByText(/Free AI models/)).not.toBeInTheDocument()
  })
})

// #591 — the stored AI default is judged against the catalog this server actually has.
describe('ServerSettingsPage AI default catalog check (#591)', () => {
  /** One catalog model entry: user-credentialed and verified unless told otherwise. */
  const modelEntry = (provider: string, entry: Record<string, unknown> | string) => ({
    id: typeof entry === 'string' ? entry : String(entry.id),
    name: typeof entry === 'string' ? entry : String(entry.id),
    provider,
    credential_sources: ['user'],
    verified: true,
    ...(typeof entry === 'string' ? {} : entry),
  })
  /** provider → its models, so a stored pair can be served or missed exactly. */
  const catalogServing = (models: Record<string, Array<Record<string, unknown>> | string>) => ({
    providers: Object.fromEntries(Object.entries(models).map(([provider, entries]) => [
      provider,
      (typeof entries === 'string' ? [entries] : entries).map((entry) => modelEntry(provider, entry)),
    ])),
    providerStatus: {},
    providerKeys: Object.keys(models),
    loaded: true,
  })

  function storedDefault(provider: string, model: string) {
    const settings = baseSettings()
    Object.assign(settings.find((s) => s.key === 'ai_provider')!, { value: provider, source: 'db' })
    Object.assign(settings.find((s) => s.key === 'ai_model')!, { value: model, source: 'db' })
    get.mockResolvedValue(settings as never)
  }

  async function openAiRow() {
    renderPage()
    // #589 filed the AI settings under the Analysis tab.
    fireEvent.click(await screen.findByRole('tab', { name: 'Analysis' }))
    await waitForRow('ai_provider')
    return row('ai_provider')!
  }

  it('reports a stored default the catalog does not serve, without asking for its models', async () => {
    catalog = catalogServing({ enmaas: 'enmaas-model' })
    storedDefault('removed-provider', 'removed-model')
    const providerRow = await openAiRow()

    expect(within(providerRow).getByRole('status')).toHaveTextContent(/the provider catalog does not offer removed-provider/)
    expect(within(providerRow).getAllByText(/removed-provider/).length).toBeGreaterThan(0)
    // No per-provider model listing request for a provider the catalog does not offer.
    expect(get).not.toHaveBeenCalledWith('/api/ai-models?provider=removed-provider')
    // The stored default is displayed, never cleared or rewritten by rendering.
    expect(put).not.toHaveBeenCalled()
    expect(persistSetting).not.toHaveBeenCalled()
    expect(vi.mocked(api.delete)).not.toHaveBeenCalled()
  })

  it('says the model is the part the catalog misses when the provider is there', async () => {
    catalog = catalogServing({ gemini: 'gemini-2.5-pro' })
    storedDefault('gemini', 'gemini-2.0-flash')
    const providerRow = await openAiRow()

    expect(within(providerRow).getByRole('status')).toHaveTextContent(
      /gemini is listed, but the provider catalog does not offer the model gemini-2\.0-flash/,
    )
  })

  it('does not call a listed model missing when only a session is refused', async () => {
    // That model is in the picker right below: "the catalog does not offer it" would contradict the screen.
    catalog = catalogServing({ gemini: [{ id: 'gemini-2.5-pro', session_supported: false }] })
    storedDefault('gemini', 'gemini-2.5-pro')
    const providerRow = await openAiRow()

    const status = within(providerRow).getByRole('status')
    expect(status).toHaveTextContent(/gemini \/ gemini-2\.5-pro is listed, but the sidecar cannot open a session/i)
    expect(status).not.toHaveTextContent(/does not offer/i)
  })

  it('stays quiet for a stored default the catalog serves', async () => {
    catalog = catalogServing({ gemini: 'gemini-2.5-pro' })
    storedDefault('gemini', 'gemini-2.5-pro')
    const providerRow = await openAiRow()

    expect(within(providerRow).queryByRole('status')).toBeNull()
    fireEvent.click(within(row('ai_model')!).getByRole('button', { name: 'Configure model' }))
    fireEvent.focus(within(row('ai_model')!).getByRole('combobox'))
    expect(screen.getByRole('option', { name: /gemini-2\.5-pro/ })).toBeInTheDocument()
  })

  it('blames the provider for a status-only provider entry absent from catalog', async () => {
    // A provider present only in providerStatus and absent from providers is not
    // offered by the picker, so a stale default is a provider problem (#591).
    catalog = {
      ...catalogServing({ openai: 'gpt-5' }),
      providerStatus: { 'removed-provider': { has_api_key: true, modelListingSupported: true, model_count: 0 } },
    }
    storedDefault('removed-provider', 'removed-model')
    const providerRow = await openAiRow()

    const status = within(providerRow).getByRole('status')
    expect(status).toHaveTextContent(/the provider catalog does not offer removed-provider/)
    expect(status).not.toHaveTextContent(/does not offer the model/)
  })

  it('reports a stored default an empty catalog cannot serve', async () => {
    // An empty provider list is a real answer: a model request would be rejected.
    catalog = { providers: {}, providerStatus: {}, providerKeys: [], loaded: true }
    storedDefault('gemini', 'gemini-2.5-pro')
    const providerRow = await openAiRow()

    expect(within(providerRow).getByRole('status')).toHaveTextContent(/the provider catalog does not offer gemini/)
  })

  it('stays quiet when the catalog request failed', async () => {
    // A failed request says nothing about the stored default.
    catalog = { providers: {}, providerStatus: {}, providerKeys: [], loaded: false }
    storedDefault('gemini', 'gemini-2.5-pro')
    const providerRow = await openAiRow()

    expect(within(providerRow).queryByRole('status')).toBeNull()
  })
})

// E2E-F34 — lockout is a switch plus a number, not a magic threshold of 0.
describe('ServerSettingsPage login lockout toggle (#379 E2E-F34)', () => {
  function lockoutSettings(enabled = 'true') {
    const settings = [
      mk('login_lockout_enabled', 'Auth & Security', enabled, {
        type: 'boolean',
        label: 'Enable login lockout',
      }),
      mk('login_lockout_threshold', 'Auth & Security', '5', {
        type: 'integer',
        label: 'Failed logins before lockout',
      }),
    ]
    get.mockImplementation(async () => settings as never)
    put.mockImplementation(async (_url: string, body?: unknown) => {
      const updates = (body as { settings?: Record<string, string> }).settings ?? {}
      for (const [key, value] of Object.entries(updates)) {
        const setting = settings.find((s) => s.key === key)
        if (setting) Object.assign(setting, { value, source: 'db' })
      }
      return {} as never
    })
    return settings
  }

  const lockoutToggle = () => screen.getByRole('switch', { name: 'Toggle LOGIN_LOCKOUT_ENABLED' })
  const thresholdEdit = () => screen.getByRole('button', { name: 'Edit LOGIN_LOCKOUT_THRESHOLD' })

  async function openLockout() {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('login_lockout_threshold')
  }

  it('renders the switch with the stored value and keeps the threshold editable while it is on', async () => {
    lockoutSettings('true')
    await openLockout()

    // Booleans are switches on this page — this one included.
    expect(lockoutToggle()).toBeChecked()
    expect(thresholdEdit()).toBeEnabled()
    expect(screen.queryByText(/Lockout is disabled/)).toBeNull()
  })

  it('turning lockout off disables the threshold input with the reason, and turning it on re-enables it without losing the number', async () => {
    lockoutSettings('true')
    await openLockout()

    // Draft a number first: the toggle must disable the input, not drop the draft.
    fireEvent.click(thresholdEdit())
    const input = screen.getByLabelText('Edit LOGIN_LOCKOUT_THRESHOLD')
    fireEvent.change(input, { target: { value: '7' } })

    fireEvent.click(lockoutToggle())
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { login_lockout_enabled: 'false' },
      }),
    )
    await waitFor(() => expect(input).toBeDisabled())
    expect(input).toHaveValue(7)
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
    expect(screen.getByText(/Lockout is disabled/)).toBeInTheDocument()

    fireEvent.click(lockoutToggle())
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { login_lockout_enabled: 'true' },
      }),
    )
    await waitFor(() => expect(input).toBeEnabled())
    // The number the admin typed is still there — nothing was reset to 0.
    expect(input).toHaveValue(7)
    expect(screen.queryByText(/Lockout is disabled/)).toBeNull()
  })

  it('keeps the stored threshold visible and uneditable while lockout is off', async () => {
    lockoutSettings('false')
    await openLockout()

    expect(lockoutToggle()).not.toBeChecked()
    expect(thresholdEdit()).toBeDisabled()
    expect(thresholdEdit()).toHaveTextContent('5')
    expect(screen.getByText(/Lockout is disabled/)).toBeInTheDocument()
  })

  it('never seeds the threshold row from itself: an absent switch leaves it editable', async () => {
    // Older servers omit login_lockout_enabled — no switch, no lock-out gate.
    get.mockResolvedValue([
      mk('login_lockout_threshold', 'Auth & Security', '5', { type: 'integer' }),
    ] as never)
    await openLockout()

    expect(screen.queryByRole('switch')).toBeNull()
    expect(thresholdEdit()).toBeEnabled()
  })
})

// E2E-F33 — no setting appears twice: one control, carrying its own affordances.
describe('ServerSettingsPage one control per setting (#379 E2E-F33)', () => {
  it('edits jira_auth_mode through the card selector only, with its label, source, reset and history in the card', async () => {
    const settings = baseSettings()
    Object.assign(settings.find((s) => s.key === 'jira_auth_mode')!, {
      value: 'pat',
      label: 'Jira auth method',
      is_set: true,
      source: 'db',
      updated_by: 'admin',
      updated_at: '2025-01-01 00:00:00',
    })
    get.mockResolvedValue(settings as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Jira' }))
    await waitForRow('jira_project_key')

    // The selector is the single editor: no row, no "Managed via …" echo.
    expect(screen.getByRole('combobox', { name: 'Select Jira auth method' })).toHaveTextContent(
      'PAT (Bearer)',
    )
    expect(row('jira_auth_mode')).toBeNull()
    expect(screen.queryByText(/Managed via/)).toBeNull()

    // Everything the row used to carry now lives in the card.
    expect(screen.getByText('Jira auth method')).toBeInTheDocument()
    // ... including the env var, as a tooltip on the card header's label.
    expect(await envVarTooltip('Jira auth method')).toBe('JIRA_AUTH_MODE')
    expect(screen.getByText('db')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Show history' })).toBeInTheDocument()

    const del = vi.mocked(api.delete)
    del.mockResolvedValue({} as never)
    fireEvent.click(screen.getByRole('button', { name: 'Reset Jira auth method' }))
    await waitFor(() => expect(del).toHaveBeenCalledWith('/api/admin/settings/jira_auth_mode'))
  })
})

describe('ServerSettingsPage save env setting to DB', () => {
  function envSettings() {
    const settings = baseSettings()
    // jenkins_url from env, jenkins_user from db — only the env row gets the button
    const url = settings.find(s => s.key === 'jenkins_url')!
    url.source = 'env'
    settings.find(s => s.key === 'jenkins_user')!.source = 'db'
    return settings
  }

  async function renderJenkinsRows() {
    renderPage()
    fireEvent.change(await screen.findByLabelText('Search settings'), { target: { value: 'jenkins_' } })
    await waitForRow('jenkins_user')
  }

  it('renders Save to DB only on env-sourced rows', async () => {
    get.mockResolvedValue(envSettings() as never)
    await renderJenkinsRows()

    expect(shown('jenkins_url')).toBe(true)
    expect(screen.getAllByRole('button', { name: 'Save to DB' })).toHaveLength(1)
  })

  it('never offers Save to DB for server-only settings, even when env-sourced', async () => {
    const settings = baseSettings()
    const adminKey = settings.find(s => s.key === 'admin_key')!
    adminKey.source = 'env'
    settings.push(
      mk('db_path', 'Server', '/var/lib/rootcoz/db.sqlite', { source: 'env' }),
      mk('debug', 'Server', 'true', { type: 'boolean', source: 'env' }),
    )
    get.mockResolvedValue(settings as never)
    renderPage()

    // Server tab: db_path and debug are env-sourced but server-only
    fireEvent.click(await screen.findByRole('tab', { name: 'Server' }))
    await waitForRow('db_path')
    expect(shown('debug')).toBe(true)
    expect(screen.queryByRole('button', { name: 'Save to DB' })).not.toBeInTheDocument()

    // Auth & Security tab: admin_key likewise
    fireEvent.click(screen.getByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('admin_key')
    expect(screen.queryByRole('button', { name: 'Save to DB' })).not.toBeInTheDocument()
  })

  it('never offers Save to DB for derived settings (persistable: false), even when env-sourced', async () => {
    const settings = baseSettings()
    settings.push(
      mk('sidecar_url', 'Advanced', 'http://127.0.0.1:9100', {
        source: 'env',
        persistable: false,
      }),
    )
    get.mockResolvedValue(settings as never)
    renderPage()

    fireEvent.click(await screen.findByRole('tab', { name: 'Advanced' }))
    await waitForRow('sidecar_url')
    expect(screen.queryByRole('button', { name: 'Save to DB' })).not.toBeInTheDocument()
  })

  it('persists the env value and refetches with source db', async () => {
    get.mockResolvedValueOnce(envSettings() as never)
    const after = envSettings()
    after.find(s => s.key === 'jenkins_url')!.source = 'db'
    get.mockResolvedValueOnce(after as never)
    await renderJenkinsRows()

    fireEvent.click(screen.getByRole('button', { name: 'Save to DB' }))
    await waitFor(() => expect(persistSetting).toHaveBeenCalledWith('jenkins_url'))
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2))

    // Silent refetch rendered the db-sourced row: button gone, both badges now db
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Save to DB' })).toBeNull())
    expect(screen.getAllByText('db')).toHaveLength(2)
    expect(screen.queryByText('env')).toBeNull()
  })

  it('surfaces the error banner when persist fails with 400', async () => {
    get.mockResolvedValue(envSettings() as never)
    const err = new ApiError(0, '', null)
    err.status = 400
    err.body = { detail: 'jenkins_url has no environment value to persist' }
    persistSetting.mockRejectedValueOnce(err as never)
    await renderJenkinsRows()

    fireEvent.click(screen.getByRole('button', { name: 'Save to DB' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('jenkins_url has no environment value to persist')
    // Row still shows the env source — no silent state flip
    expect(screen.getByRole('button', { name: 'Save to DB' })).toBeInTheDocument()
  })
})

describe('ServerSettingsPage export and import settings', () => {
  const exportDoc = {
    version: 1,
    exported_at: '2025-01-01T00:00:00+00:00',
    settings: { jenkins_url: 'https://jenkins.example.com' },
  }

  // jsdom has no Blob URL support — stub the object-URL lifecycle.
  let createObjectURL: ReturnType<typeof vi.fn>
  let revokeObjectURL: ReturnType<typeof vi.fn>
  beforeEach(() => {
    createObjectURL = vi.fn(() => 'blob:settings')
    revokeObjectURL = vi.fn()
    Object.defineProperty(URL, 'createObjectURL', { value: createObjectURL, configurable: true })
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeObjectURL, configurable: true })
  })

  it('exports DB settings as a JSON download without secrets by default', async () => {
    renderPage()
    await waitForRow('public_base_url')
    get.mockResolvedValueOnce(exportDoc as never)

    // Export opens the dialog; the secrets choice lives inside it.
    fireEvent.click(screen.getByRole('button', { name: /Export settings/ }))
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog).toHaveTextContent('Export settings')
    expect(within(dialog).getByRole('checkbox', { name: 'Include secrets in export' })).not.toBeChecked()

    fireEvent.click(within(dialog).getByRole('button', { name: 'Export' }))
    await waitFor(() => expect(createObjectURL).toHaveBeenCalledTimes(1))
    expect(get).toHaveBeenLastCalledWith('/api/admin/settings/export')
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:settings')
  })

  it('warns about plaintext when secrets are included in the export dialog', async () => {
    renderPage()
    await waitForRow('public_base_url')
    get.mockResolvedValueOnce(exportDoc as never)

    fireEvent.click(screen.getByRole('button', { name: /Export settings/ }))
    const dialog = await screen.findByRole('alertdialog')

    // Checking secrets inside the dialog surfaces the plaintext warning.
    fireEvent.click(within(dialog).getByRole('checkbox', { name: 'Include secrets in export' }))
    expect(dialog).toHaveTextContent('plaintext')

    fireEvent.click(within(dialog).getByRole('button', { name: 'Export' }))
    await waitFor(() => expect(createObjectURL).toHaveBeenCalledTimes(1))
    expect(get).toHaveBeenLastCalledWith('/api/admin/settings/export?include_sensitive=true')
  })

  it('keeps the toolbar free of orphaned controls: no global expand/collapse, no secrets checkbox', async () => {
    renderPage()
    await waitForRow('public_base_url')

    expect(screen.queryByRole('button', { name: 'Expand all categories' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Collapse all categories' })).not.toBeInTheDocument()
    expect(screen.queryByRole('checkbox', { name: 'Include secrets in export' })).not.toBeInTheDocument()
  })

  it('imports a file after confirmation and shows the diff summary', async () => {
    post.mockResolvedValue({
      applied: { jenkins_url: { from: null, to: 'https://jenkins.example.com' } },
      unchanged: [],
      restart_required: ['log_level'],
    } as never)
    renderPage()
    await waitForRow('public_base_url')

    const input = document.querySelector('input[type="file"]')!
    fireEvent.change(input, {
      target: { files: [new File([JSON.stringify(exportDoc)], 'settings.json', { type: 'application/json' })] },
    })
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog).toHaveTextContent('settings.json')

    fireEvent.click(within(dialog).getByRole('button', { name: 'Import' }))
    expect(await screen.findByRole('status')).toHaveTextContent('Imported 1 setting, 0 unchanged')
    expect(post).toHaveBeenCalledWith('/api/admin/settings/import', exportDoc)
    expect(screen.getByText(/Restart required for: log_level/)).toBeInTheDocument()
    // The refetch after import re-renders settings (get called again)
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2))
  })

  it('surfaces a validation error and keeps the dialog open for retry', async () => {
    const err = new ApiError(0, '', null)
    err.status = 422
    err.body = { detail: 'Invalid settings: jenkins_timeout: must be an integer' }
    post.mockRejectedValueOnce(err as never)
    renderPage()
    await waitForRow('public_base_url')

    const input = document.querySelector('input[type="file"]')!
    fireEvent.change(input, {
      target: { files: [new File([JSON.stringify(exportDoc)], 'settings.json', { type: 'application/json' })] },
    })
    const dialog = await screen.findByRole('alertdialog')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Import' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('jenkins_timeout: must be an integer')
    // The dialog stayed open — the parsed document is still available
    expect(screen.getByRole('alertdialog')).toHaveTextContent('settings.json')
  })

  it('retries the same file without reselection after a failed import', async () => {
    const err = new ApiError(0, '', null)
    err.status = 422
    err.body = { detail: 'Invalid settings: jenkins_timeout: must be an integer' }
    post.mockRejectedValueOnce(err as never)
    post.mockResolvedValueOnce({ applied: {}, unchanged: [], restart_required: [] } as never)
    renderPage()
    await waitForRow('public_base_url')

    const input = document.querySelector('input[type="file"]')!
    fireEvent.change(input, {
      target: { files: [new File([JSON.stringify(exportDoc)], 'settings.json', { type: 'application/json' })] },
    })
    await screen.findByRole('alertdialog')
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Import' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('jenkins_timeout: must be an integer')

    // Retry the confirm without reselecting the file — now it succeeds
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Import' }))
    expect(await screen.findByRole('status')).toHaveTextContent('Imported 0 settings, 0 unchanged')
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
    // The retry cleared the previous attempt's error — no stale alert beside
    // the success summary (#361 Qodo r2)
    expect(screen.queryByText(/must be an integer/)).not.toBeInTheDocument()
  })

  it('cancels an open editor and clears revealed values after a successful import', async () => {
    get.mockImplementation(async (url: unknown) => {
      const key = typeof url === 'string' ? url.match(/reveal_key=([^&]+)/)?.[1] : undefined
      const settings = baseSettings()
      if (key) {
        const item = settings.find((s) => s.key === decodeURIComponent(key))
        if (item) item.value = 'decrypted-old' // pragma: allowlist secret
      }
      return settings
    })
    post.mockResolvedValue({ applied: {}, unchanged: [], restart_required: [] } as never)
    renderPage()

    // Reveal a sensitive value, then open its editor with a stale draft
    fireEvent.click(await screen.findByRole('tab', { name: 'CI Sources' }))
    await expandSection('jenkins', 'Jenkins')
    await waitForRow('jenkins_password')
    fireEvent.click(screen.getByRole('button', { name: 'Reveal value' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }).textContent).toBe('decrypted-old'),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }))
    expect(screen.getByLabelText('Edit JENKINS_PASSWORD')).toBeInTheDocument()

    // Import a document that touches the revealed key
    const importDoc = { version: 1, settings: { jenkins_password: 'imported' } } // pragma: allowlist secret
    const input = document.querySelector('input[type="file"]')!
    fireEvent.change(input, {
      target: { files: [new File([JSON.stringify(importDoc)], 'settings.json', { type: 'application/json' })] },
    })
    await screen.findByRole('alertdialog')
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Import' }))
    expect(await screen.findByRole('status')).toHaveTextContent('Imported 0 settings, 0 unchanged')

    // The open editor was cancelled — no stale draft can overwrite the import
    expect(screen.queryByRole('textbox', { name: 'Edit JENKINS_PASSWORD' })).not.toBeInTheDocument()
    // The cached reveal was cleared — the row falls back to the masked value
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }).textContent).toBe('••••••••'),
    )
    expect(screen.queryByText('decrypted-old')).not.toBeInTheDocument()
  })

  it('keeps an open editor and its draft when the import does not touch that setting', async () => {
    post.mockResolvedValue({ applied: {}, unchanged: [], restart_required: [] } as never)
    renderPage()

    // Open an editor on a setting the import document will not contain
    fireEvent.click(await screen.findByRole('tab', { name: 'CI Sources' }))
    await expandSection('jenkins', 'Jenkins')
    await waitForRow('jenkins_user')
    fireEvent.click(screen.getByRole('button', { name: 'Edit JENKINS_USER' }))
    fireEvent.change(screen.getByLabelText('Edit JENKINS_USER'), {
      target: { value: 'unsaved-draft' },
    })

    const importDoc = { version: 1, settings: { jenkins_password: 'imported' } } // pragma: allowlist secret
    const input = document.querySelector('input[type="file"]')!
    fireEvent.change(input, {
      target: { files: [new File([JSON.stringify(importDoc)], 'settings.json', { type: 'application/json' })] },
    })
    await screen.findByRole('alertdialog')
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Import' }))
    expect(await screen.findByRole('status')).toHaveTextContent('Imported 0 settings, 0 unchanged')

    // The untouched editor keeps its draft — only imported keys cancel (#361 Qodo r2)
    expect(screen.getByLabelText('Edit JENKINS_USER')).toHaveValue('unsaved-draft')
  })

  it('rejects a non-JSON file before any request', async () => {
    renderPage()
    await waitForRow('public_base_url')

    const input = document.querySelector('input[type="file"]')!
    fireEvent.change(input, {
      target: { files: [new File(['not json'], 'settings.txt', { type: 'text/plain' })] },
    })
    expect(await screen.findByRole('alert')).toHaveTextContent('not a valid JSON file')
    expect(post).not.toHaveBeenCalled()
  })
})

// #379: every enumerated setting is a picker, so an admin never has to guess a
// value the server already knows — and the choices it fetches at runtime must
// neither block the page nor drop a value it does not list.
describe('ServerSettingsPage enumerated setting pickers', () => {
  const EXPORTERS = [
    { name: 'reportportal', display_name: 'Report Portal', enabled: true },
    { name: 'elastic', display_name: 'Elastic', enabled: true },
    { name: 'slack', display_name: 'Slack', enabled: false },
  ]
  const CATALOG = { providers: { claude: [], gemini: [], 'vertex-claude': [] } }
  const USERS = { users: [{ username: 'alice' }, { username: 'bob' }] }

  function enumSettings(overrides: Record<string, Partial<TestSetting>> = {}): TestSetting[] {
    const settings = baseSettings()
    settings.push(
      mk('default_user_role', 'Auth & Security', 'reviewer', {
        options: ['viewer', 'reviewer', 'operator'],
      }),
      mk('log_level', 'Server', 'INFO', {
        options: ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'],
        restart_required: true,
      }),
      mk('auto_push_exporters', 'Server', '', {
        options: null,
        options_source: 'exporters',
        multiple: true,
      }),
      mk('ambient_auth_providers', 'Analysis', '', {
        options: null,
        options_source: 'providers',
        multiple: true,
      }),
      mk('allowed_users', 'Auth & Security', '', {
        options: null,
        options_source: 'users',
        multiple: true,
        allow_custom: true,
      }),
      mk('datadog_site', 'Datadog', 'datadoghq.com', {
        options: ['datadoghq.com', 'datadoghq.eu'],
        allow_custom: true,
      }),
    )
    for (const [key, props] of Object.entries(overrides)) {
      Object.assign(settings.find((s) => s.key === key)!, props)
    }
    return settings
  }

  /** Serve the settings plus the endpoints the dynamic lists come from. */
  function mockEnumSettings(
    overrides: Record<string, Partial<TestSetting>> = {},
    failed: string[] = [],
  ) {
    const settings = enumSettings(overrides)
    get.mockImplementation(async (url: unknown) => {
      const path = String(url)
      if (path === '/api/exporters') {
        if (failed.includes('exporters')) throw new Error('exporters unavailable')
        return EXPORTERS as never
      }
      if (path === '/api/ai-models') {
        if (failed.includes('providers')) throw new Error('catalog unavailable')
        return CATALOG as never
      }
      if (path === '/api/admin/users') {
        if (failed.includes('users')) throw new Error('users unavailable')
        return USERS as never
      }
      return settings as never
    })
    // Persist what the page saves, so a refetch shows the saved value.
    put.mockImplementation(async (_url: string, body?: unknown) => {
      const updates = (body as { settings?: Record<string, string> }).settings ?? {}
      for (const [key, value] of Object.entries(updates)) {
        const setting = settings.find((s) => s.key === key)
        if (setting) Object.assign(setting, { value, source: 'db' })
      }
      return {} as never
    })
  }

  it('renders the static settings as searchable pickers pre-selected with the stored value and saves the choice', async () => {
    mockEnumSettings()
    renderPage()

    // One control for every enumerated setting (E2E-F23): the same picker the
    // dynamic lists use, searchable even with three choices.
    const logLevel = await screen.findByRole('combobox', { name: 'Select LOG_LEVEL' })
    expect(logLevel).toHaveTextContent('INFO')
    fireEvent.click(logLevel)
    fireEvent.change(searchBox('LOG_LEVEL'), { target: { value: 'deb' } })
    expect(optionNames()).toEqual(['DEBUG'])
    fireEvent.keyDown(searchBox('LOG_LEVEL'), { key: 'Enter' })
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { log_level: 'DEBUG' } }),
    )
    await waitFor(() =>
      expect(screen.getByRole('combobox', { name: 'Select LOG_LEVEL' })).toHaveTextContent('DEBUG'),
    )

    fireEvent.click(screen.getByRole('tab', { name: 'Auth & Security' }))
    const role = await screen.findByRole('combobox', { name: 'Select DEFAULT_USER_ROLE' })
    expect(role).toHaveTextContent('reviewer')
    pickSingle('DEFAULT_USER_ROLE', 'operator')
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { default_user_role: 'operator' },
      }),
    )
    await waitFor(() =>
      expect(screen.getByRole('combobox', { name: 'Select DEFAULT_USER_ROLE' })).toHaveTextContent(
        'operator',
      ),
    )
  })

  it('lets a single-value picker type a custom value when the server allows it', async () => {
    // datadog_site is a published list with allow_custom: a newly released
    // region must be typable, not only pickable from the list.
    mockEnumSettings()
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Datadog' }))

    fireEvent.click(await screen.findByRole('combobox', { name: 'Select DATADOG_SITE' }))
    fireEvent.change(searchBox('DATADOG_SITE'), {
      target: { value: 'us5.datadoghq.com' },
    })
    // The typed value is offered as a custom row and saves what was typed.
    const custom = screen.getByRole('option', { name: 'Add "us5.datadoghq.com"' })
    fireEvent.mouseDown(custom)

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { datadog_site: 'us5.datadoghq.com' },
      }),
    )
  })

  it('does not offer a custom entry when the server forbids it', async () => {
    // allow_custom is the server's decision: a closed set must stay closed.
    mockEnumSettings()
    renderPage()

    fireEvent.click(await screen.findByRole('combobox', { name: 'Select LOG_LEVEL' }))
    fireEvent.change(searchBox('LOG_LEVEL'), { target: { value: 'LOUD' } })
    // Nothing matches and no custom row is offered: a closed set stays closed.
    expect(screen.queryAllByRole('option')).toEqual([])
  })

  it('cancels a single pick with Escape without saving', async () => {
    mockEnumSettings()
    renderPage()

    fireEvent.click(await screen.findByRole('combobox', { name: 'Select LOG_LEVEL' }))
    fireEvent.change(searchBox('LOG_LEVEL'), { target: { value: 'error' } })
    expect(optionNames()).toEqual(['ERROR'])
    fireEvent.keyDown(searchBox('LOG_LEVEL'), { key: 'Escape' })

    await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull())
    expect(put).not.toHaveBeenCalled()
    expect(screen.getByRole('combobox', { name: 'Select LOG_LEVEL' })).toHaveTextContent('INFO')
  })

  it('searches exporters by subsequence, ranks prefix matches first, and saves the picks in order', async () => {
    mockEnumSettings()
    renderPage()
    await waitForRow('auto_push_exporters')

    openPicker('AUTO_PUSH_EXPORTERS')
    const search = searchBox('AUTO_PUSH_EXPORTERS')
    // Case-insensitive subsequence: r-p-t finds reportportal.
    fireEvent.change(search, { target: { value: 'RPT' } })
    expect(optionNames()).toEqual(['reportportal'])
    // Prefix matches come first, then matches that start later in the word.
    fireEvent.change(search, { target: { value: 'e' } })
    expect(optionNames()).toEqual(['elastic', 'reportportal'])

    fireEvent.change(search, { target: { value: 'report' } })
    fireEvent.keyDown(search, { key: 'Enter' })
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { auto_push_exporters: 'reportportal' },
      }),
    )
    // multiple: the menu stays open with a cleared query so the next pick starts fresh.
    expect(searchBox('AUTO_PUSH_EXPORTERS')).toHaveValue('')
    expect(screen.getByRole('listbox')).toBeInTheDocument()

    fireEvent.change(searchBox('AUTO_PUSH_EXPORTERS'), { target: { value: 'elas' } })
    fireEvent.keyDown(searchBox('AUTO_PUSH_EXPORTERS'), { key: 'Enter' })
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { auto_push_exporters: 'reportportal,elastic' },
      }),
    )
    expect(screen.getByRole('button', { name: 'Remove reportportal' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove elastic' })).toBeInTheDocument()
  })

  it('shows an unconfigured exporter disabled with its hint and closes on Escape', async () => {
    mockEnumSettings()
    renderPage()
    await waitForRow('auto_push_exporters')

    openPicker('AUTO_PUSH_EXPORTERS')
    const slack = screen.getByRole('option', { name: /slack/ })
    expect(slack).toHaveAttribute('aria-disabled', 'true')
    expect(within(slack).getByText('not configured')).toBeInTheDocument()
    // An exporter that would never run cannot be picked
    fireEvent.mouseDown(slack)
    expect(put).not.toHaveBeenCalled()

    fireEvent.keyDown(searchBox('AUTO_PUSH_EXPORTERS'), { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull())
  })

  it('lists the provider catalog for the ambient auth multiselect and saves the selection', async () => {
    mockEnumSettings()
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Analysis' }))
    await waitForRow('ambient_auth_providers')

    openPicker('AMBIENT_AUTH_PROVIDERS')
    fireEvent.change(searchBox('AMBIENT_AUTH_PROVIDERS'), { target: { value: 'cla' } })
    fireEvent.keyDown(searchBox('AMBIENT_AUTH_PROVIDERS'), { key: 'Enter' })
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { ambient_auth_providers: 'claude' },
      }),
    )

    // Down/Up move the highlight; Enter takes it.
    fireEvent.change(searchBox('AMBIENT_AUTH_PROVIDERS'), { target: { value: 'gem' } })
    fireEvent.keyDown(searchBox('AMBIENT_AUTH_PROVIDERS'), { key: 'Enter' })
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { ambient_auth_providers: 'claude,gemini' },
      }),
    )
    expect(screen.getByRole('button', { name: 'Remove claude' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove gemini' })).toBeInTheDocument()
  })

  it('suggests existing users for the allow-list and adds an unknown name the server does not list', async () => {
    mockEnumSettings()
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('allowed_users')

    openPicker('ALLOWED_USERS')
    const search = () => searchBox('ALLOWED_USERS')
    fireEvent.change(search(), { target: { value: 'ali' } })
    fireEvent.keyDown(search(), { key: 'Enter' })
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { allowed_users: 'alice' },
      }),
    )

    // An SSO user provisioned later is not in the table yet: free entry.
    fireEvent.change(search(), { target: { value: 'carol' } })
    const custom = screen.getByRole('option', { name: 'Add "carol"' })
    fireEvent.mouseDown(custom)
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { allowed_users: 'alice,carol' },
      }),
    )
    expect(screen.getByRole('button', { name: 'Remove carol' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove alice' })).toBeInTheDocument()
  })

  it('says the choices are loading while the list is still in flight', async () => {
    const settings = enumSettings()
    get.mockImplementation(async (url: unknown) => {
      if (String(url) === '/api/exporters') return new Promise(() => {}) as never
      return settings as never
    })
    renderPage()
    await waitForRow('auto_push_exporters')

    openPicker('AUTO_PUSH_EXPORTERS')
    expect(
      within(screen.getByRole('listbox')).getByText('Loading choices…'),
    ).toBeInTheDocument()
  })

  it('shows a stored value the list does not offer and lets the admin remove it', async () => {
    mockEnumSettings({
      log_level: { value: 'TRACE' },
      auto_push_exporters: { value: 'legacyplugin', source: 'db' },
    })
    renderPage()

    // Not offered by the server, but never silently dropped from the control.
    expect(await screen.findByRole('combobox', { name: 'Select LOG_LEVEL' })).toHaveTextContent(
      'TRACE',
    )
    const remove = await screen.findByRole('button', { name: 'Remove legacyplugin' })
    fireEvent.click(remove)
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { auto_push_exporters: '' },
      }),
    )
  })

  it('falls back to a plain input with a note when the list cannot be fetched, and still saves', async () => {
    mockEnumSettings({}, ['exporters'])
    renderPage()

    const input = await screen.findByRole('textbox', { name: 'Edit AUTO_PUSH_EXPORTERS' })
    expect(screen.getByText(/Could not load the choices from the server/)).toBeInTheDocument()
    expect(screen.queryByRole('combobox', { name: 'Add AUTO_PUSH_EXPORTERS' })).toBeNull()

    fireEvent.change(input, { target: { value: 'reportportal' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { auto_push_exporters: 'reportportal' },
      }),
    )
  })

  it('resolves dynamic choices under StrictMode double-mount (live-only regression)', async () => {
    // React StrictMode mounts, unmounts and remounts in development. The
    // options hook used to keep its "alive" flag false after that remount, so
    // every resolved fetch was discarded and the control stayed on
    // "Loading choices…" forever — a bug jsdom without StrictMode never saw.
    mockEnumSettings()
    render(
      <StrictMode>
        <MemoryRouter initialEntries={['/admin/settings']}>
          <ServerSettingsPage />
        </MemoryRouter>
      </StrictMode>,
    )

    await screen.findByRole('combobox', { name: 'Add AUTO_PUSH_EXPORTERS' })
    await waitFor(() =>
      expect(screen.getByRole('combobox', { name: 'Add AUTO_PUSH_EXPORTERS' })).not.toHaveTextContent(
        /Loading choices/i,
      ),
    )
  })
})

// ---------------------------------------------------------------------------
// E2E-F27 — rows are named for humans; E2E-F28..F30 — inline editors
// ---------------------------------------------------------------------------

/**
 * The label tooltip of a row (hover): the one affordance carrying both the
 * description and the env var (#585).
 */
async function labelTooltip(label: string): Promise<HTMLElement> {
  await userEvent.setup().hover(screen.getByText(label))
  return screen.findByRole('tooltip')
}

/** The env var of a row, revealed by hovering its label (the only affordance). */
async function envVarTooltip(label: string): Promise<string> {
  return (await labelTooltip(label)).querySelector('[data-setting-env-var]')?.textContent ?? ''
}

/** No row prints its env var: the line slot and its reserved height are gone. */
const expectNoEnvVarLine = () => {
  expect(document.querySelector('[data-setting-env-var-line]')).toBeNull()
  expect(document.querySelector('[data-setting-env-var]')).toBeNull()
}

/** The two structured editors live in the Analysis category. */
function structuredSettings(extra: Partial<Record<'additional_repos' | 'peer_ai_configs', string>> = {}) {
  return [
    mk('additional_repos', 'Analysis', extra.additional_repos ?? '', { label: 'Additional repositories' }),
    mk('peer_ai_configs', 'Analysis', extra.peer_ai_configs ?? '', { label: 'Peer AI configurations' }),
    mk('peer_analysis_max_rounds', 'Analysis', '3', { type: 'integer', label: 'Peer analysis max rounds' }),
  ]
}

async function openAnalysisTab() {
  renderPage()
  fireEvent.click(await screen.findByRole('tab', { name: 'Analysis' }))
}

describe('ServerSettingsPage human labels (E2E-F27)', () => {
  it('titles a row with its label and hides the env var in the label tooltip', async () => {
    get.mockResolvedValue([
      mk('wait_for_completion', 'Server', 'true', { type: 'boolean', label: 'Wait for completion' }),
    ] as never)
    renderPage()

    const settingsRow = await waitFor(() => {
      const found = row('wait_for_completion')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    // The title is the human name — the machine key is never the title.
    expect(settingsRow.querySelector('[data-setting-title]')?.textContent).toBe('Wait for completion')
    // No permanent second line: the env var is not body text on the row.
    expectNoEnvVarLine()
    expect(settingsRow.textContent).not.toContain('WAIT_FOR_COMPLETION')

    // Discoverable in the label's tooltip, monospaced and selectable (copyable).
    await userEvent.setup().hover(screen.getByText('Wait for completion'))
    const tooltip = await screen.findByRole('tooltip')
    const envVar = tooltip.querySelector('[data-setting-env-var]')
    expect(envVar?.textContent).toBe('WAIT_FOR_COMPLETION')
    expect(envVar?.className).toContain('font-mono')
    expect(envVar?.className).toContain('select-text')
  })

  it('renders no placeholder line for a row without an env var, so all rows stay one height', async () => {
    // A server that ships a setting without an env var (no deployment default).
    get.mockResolvedValue([
      mk('session_ttl_hours', 'Server', '24', { type: 'integer', env_var: '', label: 'Session lifetime' }),
      mk('wait_for_completion', 'Server', 'true', { type: 'boolean', label: 'Wait for completion' }),
    ] as never)
    renderPage()

    const without = await waitFor(() => {
      const found = row('session_ttl_hours')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    // Neither row reserves a line — no fixed-height slot, no placeholder.
    expectNoEnvVarLine()
    expect(without.textContent).not.toContain('SESSION_TTL_HOURS')
  })

  it('gives an env-var-less row a description tooltip and nothing else', async () => {
    // jira_auth_mode ships without an env var: the tooltip carries only the
    // description — no empty env-var slot (#585).
    get.mockResolvedValue([
      mk('jira_auth_mode', 'Jira', 'pat', { env_var: '', label: 'Jira auth method' }),
      mk('jira_project_key', 'Jira', 'RC', { env_var: '', label: 'Jira project key' }),
    ] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Jira' }))

    const tooltip = await labelTooltip('Jira project key')
    expect(tooltip.querySelector('[data-setting-description]')?.textContent).toBe(
      'Description for jira_project_key',
    )
    expect(tooltip.querySelector('[data-setting-env-var]')).toBeNull()
  })

  it('gives jira_auth_mode no row of its own: label and env var live in the Jira card', async () => {
    get.mockResolvedValue([
      mk('jira_auth_mode', 'Jira', 'pat', { label: 'Jira auth method' }),
    ] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Jira' }))

    // The selector is the only editor, and the row list is empty beneath it.
    expect(await screen.findByRole('combobox', { name: 'Select Jira auth method' })).toBeInTheDocument()
    expect(row('jira_auth_mode')).toBeNull()
    // The card header reuses the same tooltip affordance, not a second copy.
    expect(await envVarTooltip('Jira auth method')).toBe('JIRA_AUTH_MODE')
  })

  it('finds a row by its env var as well as by its label', async () => {
    get.mockResolvedValue([
      mk('ai_call_timeout', 'Analysis', '600', { type: 'integer', label: 'AI call timeout' }),
      mk('jenkins_url', 'CI Sources', 'https://jenkins.example.com', {
        label: 'Jenkins URL',
        section: 'jenkins',
        section_label: 'Jenkins',
      }),
    ] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Analysis' }))
    const search = await screen.findByLabelText('Search settings')

    // The env var is no longer visible, so search must find it (any case).
    fireEvent.change(search, { target: { value: 'ai_call_timeout' } })
    await waitFor(() => expect(shown('ai_call_timeout')).toBe(true))
    expect(shown('jenkins_url')).toBe(false)

    fireEvent.change(search, { target: { value: 'AI_CALL_TIMEOUT' } })
    await waitFor(() => expect(shown('ai_call_timeout')).toBe(true))

    // The label still matches.
    fireEvent.change(search, { target: { value: 'call timeout' } })
    await waitFor(() => expect(shown('ai_call_timeout')).toBe(true))
    fireEvent.change(search, { target: { value: 'jenkins' } })
    await waitFor(() => expect(shown('jenkins_url')).toBe(true))
    expect(shown('ai_call_timeout')).toBe(false)
  })
})

describe('ServerSettingsPage inline editors (E2E-F28..F30)', () => {
  it('shows the repositories editor inline, with nothing to save while it is empty', async () => {
    get.mockResolvedValue(structuredSettings() as never)
    await openAnalysisTab()

    const repos = await waitFor(() => {
      const found = row('additional_repos')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    // No link hides the editor any more.
    expect(within(repos).queryByRole('button', { name: /Configure repositories/i })).toBeNull()
    expect(within(repos).getByRole('button', { name: /Add Repository/i })).toBeInTheDocument()
    // Empty means there is nothing to save.
    expect(within(repos).queryByRole('button', { name: 'Save' })).toBeNull()
    expect(within(repos).queryByRole('button', { name: 'Cancel' })).toBeNull()
  })

  it('shows Save/Cancel after the first add and Cancel returns to the empty state', async () => {
    get.mockResolvedValue(structuredSettings() as never)
    await openAnalysisTab()

    const repos = (await waitFor(() => row('additional_repos'))) as HTMLElement
    fireEvent.click(within(repos).getByRole('button', { name: /Add Repository/i }))

    expect(within(repos).getByPlaceholderText('Name')).toBeInTheDocument()
    expect(within(repos).getByRole('button', { name: 'Save' })).toBeInTheDocument()
    expect(within(repos).getByRole('button', { name: 'Cancel' })).toBeInTheDocument()

    fireEvent.click(within(repos).getByRole('button', { name: 'Cancel' }))
    expect(within(repos).queryByPlaceholderText('Name')).toBeNull()
    expect(within(repos).queryByRole('button', { name: 'Save' })).toBeNull()
    expect(within(repos).queryByRole('button', { name: 'Cancel' })).toBeNull()
    expect(within(repos).getByRole('button', { name: /Add Repository/i })).toBeInTheDocument()
  })

  it('posts the unchanged additional_repos payload and hides Save/Cancel again', async () => {
    // A stored repo with a ref: the parser/serialiser round trip must not
    // change a byte of what the server already holds.
    get.mockResolvedValue(
      structuredSettings({ additional_repos: 'grafana:https://github.com/acme/grafana:main' }) as never,
    )
    await openAnalysisTab()

    const repos = (await waitFor(() => row('additional_repos'))) as HTMLElement
    // A stored value is a clean state too.
    expect(within(repos).queryByRole('button', { name: 'Save' })).toBeNull()

    fireEvent.click(within(repos).getByRole('button', { name: /Add Repository/i }))
    fireEvent.click(within(repos).getByRole('button', { name: 'Save' }))

    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { additional_repos: 'grafana:https://github.com/acme/grafana:main' },
      }),
    )
    await waitFor(() => expect(within(repos).queryByRole('button', { name: 'Save' })).toBeNull())
    expect(within(repos).queryByRole('button', { name: 'Cancel' })).toBeNull()
  })

  it('shows the peer editor inline, with nothing to save while it is empty', async () => {
    get.mockResolvedValue(structuredSettings() as never)
    await openAnalysisTab()

    const peers = await waitFor(() => {
      const found = row('peer_ai_configs')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    expect(within(peers).queryByRole('button', { name: /Configure peers/i })).toBeNull()
    expect(within(peers).getByRole('button', { name: /Add peer configuration/i })).toBeInTheDocument()
    expect(within(peers).queryByRole('button', { name: 'Save' })).toBeNull()
    expect(within(peers).queryByRole('button', { name: 'Cancel' })).toBeNull()
  })

  it('shows Save/Cancel after the first peer add and Cancel restores the stored peers', async () => {
    get.mockResolvedValue(
      structuredSettings({ peer_ai_configs: 'gemini:gemini-2.5-pro,claude:claude-4-sonnet' }) as never,
    )
    await openAnalysisTab()

    const peers = (await waitFor(() => row('peer_ai_configs'))) as HTMLElement
    expect(within(peers).getByText('Peer 2')).toBeInTheDocument()

    fireEvent.click(within(peers).getByRole('button', { name: /Add peer configuration/i }))
    expect(within(peers).getByText('Peer 3')).toBeInTheDocument()
    expect(within(peers).getByRole('button', { name: 'Save' })).toBeInTheDocument()
    expect(within(peers).getByRole('button', { name: 'Cancel' })).toBeInTheDocument()

    fireEvent.click(within(peers).getByRole('button', { name: 'Cancel' }))
    expect(within(peers).queryByText('Peer 3')).toBeNull()
    expect(within(peers).getByText('Peer 2')).toBeInTheDocument()
    expect(within(peers).queryByRole('button', { name: 'Save' })).toBeNull()
    expect(within(peers).queryByRole('button', { name: 'Cancel' })).toBeNull()
  })

  it('posts the peer configs alone — rounds save through their own row (E2E-F33)', async () => {
    get.mockResolvedValue(
      structuredSettings({ peer_ai_configs: 'gemini:gemini-2.5-pro,claude:claude-4-sonnet' }) as never,
    )
    await openAnalysisTab()

    const peers = (await waitFor(() => row('peer_ai_configs'))) as HTMLElement
    fireEvent.click(within(peers).getByRole('button', { name: /Add peer configuration/i }))
    fireEvent.click(within(peers).getByRole('button', { name: 'Save' }))

    // Same comma-separated shape as before the change: the still-empty added
    // peer is dropped, and the card no longer carries the rounds setting.
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { peer_ai_configs: 'gemini:gemini-2.5-pro,claude:claude-4-sonnet' },
      }),
    )
    await waitFor(() => expect(within(peers).queryByRole('button', { name: 'Save' })).toBeNull())
  })

  it('edits max rounds on its own row and no longer inside the peers card', async () => {
    get.mockResolvedValue(
      structuredSettings({ peer_ai_configs: 'gemini:gemini-2.5-pro' }) as never,
    )
    await openAnalysisTab()

    const peers = (await waitFor(() => row('peer_ai_configs'))) as HTMLElement
    // The rounds input moved out of the card: one control per setting.
    expect(within(peers).queryByText('Max Rounds')).toBeNull()
    expect(screen.queryByText(/Managed via Peer AI Configs/)).toBeNull()

    // The row itself is the editor, like every other numeric setting.
    const rounds = (await waitFor(() => row('peer_analysis_max_rounds'))) as HTMLElement
    expect(within(rounds).getByRole('button', { name: 'Edit PEER_ANALYSIS_MAX_ROUNDS' })).toHaveTextContent(
      '3',
    )
    fireEvent.click(within(rounds).getByRole('button', { name: 'Edit PEER_ANALYSIS_MAX_ROUNDS' }))
    fireEvent.change(within(rounds).getByLabelText('Edit PEER_ANALYSIS_MAX_ROUNDS'), {
      target: { value: '6' },
    })
    fireEvent.click(within(rounds).getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { peer_analysis_max_rounds: '6' },
      }),
    )
  })
})

// ---------------------------------------------------------------------------
// #570 — sidecar transcript retention budgets and live directory usage
// ---------------------------------------------------------------------------

const AGE_KEY = 'pi_sidecar_transcripts_max_age_days'
const SIZE_KEY = 'pi_sidecar_transcripts_max_size_mb'
const AGE_ENV = 'PI_SIDECAR_TRANSCRIPTS_MAX_AGE_DAYS'
const SIZE_ENV = 'PI_SIDECAR_TRANSCRIPTS_MAX_SIZE_MB'
const AGE_LABEL = 'Pi sidecar transcripts max age (days)'
const SIZE_LABEL = 'Pi sidecar transcripts max size (MB)'

function retentionSettings(): TestSetting[] {
  return [
    ...baseSettings(),
    mk('pi_sidecar_transcripts_dir', 'Advanced', '/data/pi-sidecar/transcripts', {
      restart_required: true,
    }),
    mk(AGE_KEY, 'Data & retention', '0', {
      type: 'integer',
      restart_required: true,
      label: AGE_LABEL,
      description:
        'Delete recorded pi-sidecar session transcripts older than this many days. ' +
        '0 disables age-based pruning. Active sessions are never deleted. Restart required.',
    }),
    mk(SIZE_KEY, 'Data & retention', '0', {
      type: 'integer',
      restart_required: true,
      label: SIZE_LABEL,
      description:
        'Maximum total size in MB for the pi-sidecar transcripts directory; oldest ' +
        'files are deleted first when exceeded. 0 disables size-based pruning. ' +
        'Active sessions are never deleted. Restart required.',
    }),
  ]
}

/** GET returns settings, except the server-status probe the usage card asks for. */
function mockWithDisk(disk: Record<string, unknown> | 'fail') {
  get.mockImplementation(async (url: unknown) => {
    if (String(url) === '/api/admin/server-status') {
      if (disk === 'fail') throw new Error('probe failed')
      return { disk } as never
    }
    return retentionSettings() as never
  })
}

const statusProbeCalls = () =>
  get.mock.calls.filter(([url]) => String(url) === '/api/admin/server-status').length

async function openRetentionTab() {
  renderPage()
  fireEvent.click(await screen.findByRole('tab', { name: 'Data & retention' }))
  await waitForRow(AGE_KEY)
}

describe('ServerSettingsPage transcript retention (#570)', () => {
  it('renders both budgets as restart rows with the 0-disables description in the tooltip', async () => {
    get.mockResolvedValue(retentionSettings() as never)
    await openRetentionTab()

    for (const [key, envVar, label] of [
      [AGE_KEY, AGE_ENV, AGE_LABEL],
      [SIZE_KEY, SIZE_ENV, SIZE_LABEL],
    ] as const) {
      const settingRow = row(key)!
      expect(within(settingRow).getByLabelText('Restart required')).toBeInTheDocument()
      // The description is a tooltip now, not a permanent line on the row.
      expect(settingRow.textContent).not.toContain('0 disables')
      // The env var lives in the label tooltip, never in permanent row text.
      expect(settingRow.textContent).not.toContain(envVar)
      const tooltip = await labelTooltip(label)
      expect(tooltip.querySelector('[data-setting-description]')?.textContent).toContain('0 disables')
      expect(tooltip.querySelector('[data-setting-env-var]')?.textContent).toBe(envVar)
    }
  })

  it('saves a budget, and resets the DB override it became', async () => {
    let stored: { value: string; source: 'default' | 'db' } = { value: '0', source: 'default' }
    get.mockImplementation(async (url: unknown) => {
      if (String(url) === '/api/admin/server-status') {
        return { disk: { available: true, transcripts_bytes: 0, transcripts_files: 0 } } as never
      }
      return retentionSettings().map((s) =>
        s.key === AGE_KEY ? { ...s, ...stored } : s,
      ) as never
    })
    put.mockImplementation(async () => {
      stored = { value: '14', source: 'db' }
      return {} as never
    })
    await openRetentionTab()

    fireEvent.click(screen.getByRole('button', { name: `Edit ${AGE_ENV}` }))
    fireEvent.change(screen.getByLabelText(`Edit ${AGE_ENV}`), { target: { value: '14' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { [AGE_KEY]: '14' } }),
    )
    // The refetched row is a DB override: shown as saved, with the db badge.
    await waitFor(() => expect(row(AGE_KEY)!.textContent).toContain('14'))
    expect(within(row(AGE_KEY)!).getByText('db')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: `Edit ${AGE_ENV}` }))
    fireEvent.click(screen.getByRole('button', { name: 'Reset to default' }))
    await waitFor(() =>
      expect(vi.mocked(api.delete)).toHaveBeenCalledWith(`/api/admin/settings/${AGE_KEY}`),
    )
  })

  it('shows the server refusal of a negative budget', async () => {
    get.mockResolvedValue(retentionSettings() as never)
    const err = new ApiError(0, '', null)
    err.status = 400
    err.body = { detail: `${AGE_KEY}: must be >= 0` }
    put.mockRejectedValueOnce(err as never)
    await openRetentionTab()

    fireEvent.click(screen.getByRole('button', { name: `Edit ${AGE_ENV}` }))
    fireEvent.change(screen.getByLabelText(`Edit ${AGE_ENV}`), { target: { value: '-1' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(await screen.findByRole('alert')).toHaveTextContent('must be >= 0')
    // The editor keeps the refused draft: nothing was saved over the row.
    expect(screen.getByLabelText(`Edit ${AGE_ENV}`)).toHaveValue(-1)
  })

  it('fetches the transcript usage only while the transcript rows are visible', async () => {
    mockWithDisk({
      available: true,
      transcripts_bytes: 2048,
      transcripts_files: 3,
      transcripts_oldest_age_seconds: 172800,
    })
    renderPage()
    await waitForRow('public_base_url')
    expect(statusProbeCalls()).toBe(0)

    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')
    expect(statusProbeCalls()).toBe(0)

    fireEvent.click(screen.getByRole('tab', { name: 'Data & retention' }))
    expect(await screen.findByText('2.0 KiB · 3 files · oldest: 2d 0h')).toBeInTheDocument()
    expect(statusProbeCalls()).toBe(1)

    // The manual Refresh button re-probes without leaving the tab.
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await waitFor(() => expect(statusProbeCalls()).toBe(2))
  })

  it('re-probes when the tab is reopened while an earlier probe is pending', async () => {
    let resolveFirst: (value: unknown) => void = () => {}
    const firstProbe = new Promise((resolve) => { resolveFirst = resolve })
    let probes = 0
    get.mockImplementation(async (url: unknown) => {
      if (String(url) === '/api/admin/server-status') {
        probes += 1
        if (probes === 1) return firstProbe as never
        return {
          disk: { available: true, transcripts_bytes: 1024, transcripts_files: 1, transcripts_oldest_age_seconds: 60 },
        } as never
      }
      return retentionSettings() as never
    })
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Data & retention' }))
    await waitForRow(AGE_KEY)
    await waitFor(() => expect(statusProbeCalls()).toBe(1))

    // Leave and come straight back before the first probe resolves: the card is
    // visible again, so it must ask again instead of waiting for a manual refresh.
    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    fireEvent.click(screen.getByRole('tab', { name: 'Data & retention' }))
    await waitFor(() => expect(statusProbeCalls()).toBe(2))
    expect(await screen.findByText('1.0 KiB · 1 file · oldest: 1m 0s')).toBeInTheDocument()

    // The abandoned request resolving late must not overwrite the fresh answer.
    await act(async () => {
      resolveFirst({ disk: { available: true, transcripts_bytes: 0, transcripts_files: 0 } })
    })
    expect(screen.getByText('1.0 KiB · 1 file · oldest: 1m 0s')).toBeInTheDocument()
  })

  it('shows an empty transcripts directory as 0 B, 0 files and no oldest age', async () => {
    mockWithDisk({
      available: true,
      transcripts_bytes: 0,
      transcripts_files: 0,
      transcripts_oldest_age_seconds: null,
    })
    await openRetentionTab()
    expect(await screen.findByText('0 B · 0 files · oldest: none')).toBeInTheDocument()
  })

  it('says the probe is not visible instead of fabricating 0 B', async () => {
    mockWithDisk({
      available: true,
      transcripts_bytes: null,
      transcripts_files: null,
      transcripts_oldest_age_seconds: null,
    })
    await openRetentionTab()
    expect(await screen.findByText('not visible in this container')).toBeInTheDocument()
  })

  it('says the probe is not visible when the status request fails', async () => {
    mockWithDisk('fail')
    await openRetentionTab()
    expect(await screen.findByText('not visible in this container')).toBeInTheDocument()
  })
})

// ---------------------------------------------------------------------------
// #585 — descriptions as tooltips, visible traps, Jira fields by auth mode
// ---------------------------------------------------------------------------

describe('ServerSettingsPage descriptions as tooltips (#585)', () => {
  const DESCRIPTION = 'Timeout for a single Jenkins API request, in seconds. Default 30. Jenkins only.'

  function jenkinsTimeout(): TestSetting[] {
    return [
      mk('jenkins_timeout', 'CI Sources', '30', {
        type: 'integer',
        label: 'Jenkins timeout',
        description: DESCRIPTION,
        section: 'jenkins',
        section_label: 'Jenkins',
      }),
    ]
  }

  it('keeps the description off the row and puts it in the label tooltip', async () => {
    get.mockResolvedValue(jenkinsTimeout() as never)
    renderPage()

    const settingRow = await waitFor(() => {
      const found = row('jenkins_timeout')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    // The row collapses to title + control: no inline description paragraph.
    expect(settingRow.textContent).not.toContain(DESCRIPTION)
    expect(settingRow.querySelector('[data-setting-description]')).toBeNull()
    // The label still paints as text, so the tooltip trigger is the label itself.
    expect(settingRow.textContent).toContain('Jenkins timeout')

    const tooltip = await labelTooltip('Jenkins timeout')
    expect(tooltip.querySelector('[data-setting-description]')?.textContent).toBe(DESCRIPTION)
    expect(tooltip.querySelector('[data-setting-env-var]')?.textContent).toBe('JENKINS_TIMEOUT')
  })

  it('opens the description tooltip on focus, so it is reachable without a pointer', async () => {
    get.mockResolvedValue(jenkinsTimeout() as never)
    renderPage()
    await waitForRow('jenkins_timeout')

    const trigger = row('jenkins_timeout')!.querySelector('[data-setting-title]') as HTMLElement
    expect(trigger).toHaveAttribute('tabindex', '0')

    // Keyboard entry — no hover anywhere in this test.
    act(() => trigger.focus())
    expect(trigger).toHaveFocus()
    const tooltip = await screen.findByRole('tooltip')
    expect(tooltip.querySelector('[data-setting-description]')?.textContent).toBe(DESCRIPTION)
  })
})

describe('ServerSettingsPage visible value traps (#585)', () => {
  const TRAP = '0 means wait forever'
  const DESCRIPTION = 'Stop waiting after this many minutes and analyse what exists. 0 waits indefinitely. Jenkins only.'

  function waitSettings(value: string): TestSetting[] {
    return [
      mk('max_wait_minutes', 'CI Sources', value, {
        type: 'integer',
        label: 'Max wait (minutes)',
        description: DESCRIPTION,
        section: 'jenkins',
        section_label: 'Jenkins',
      }),
    ]
  }

  async function openCiSourcesTab() {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'CI Sources' }))
    await waitForRow('max_wait_minutes')
  }

  it('renders the "0 waits forever" trap beside the control, not only in the tooltip', async () => {
    get.mockResolvedValue(waitSettings('0') as never)
    await openCiSourcesTab()

    // Visible without hovering anything.
    expect(row('max_wait_minutes')!.querySelector('[data-setting-trap]')?.textContent).toContain(TRAP)
    // ... and the description (which also warns) is available on the label.
    expect(
      (await labelTooltip('Max wait (minutes)')).querySelector('[data-setting-description]')?.textContent,
    ).toBe(DESCRIPTION)
  })

  it('shows no trap for a real limit, and follows the value while editing', async () => {
    get.mockResolvedValue(waitSettings('30') as never)
    await openCiSourcesTab()
    expect(row('max_wait_minutes')!.querySelector('[data-setting-trap]')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Edit MAX_WAIT_MINUTES' }))
    const input = screen.getByLabelText('Edit MAX_WAIT_MINUTES')
    fireEvent.change(input, { target: { value: '0' } })
    expect(row('max_wait_minutes')!.querySelector('[data-setting-trap]')?.textContent).toContain(TRAP)

    fireEvent.change(input, { target: { value: '5' } })
    expect(row('max_wait_minutes')!.querySelector('[data-setting-trap]')).toBeNull()
    // Nothing was written: the trap follows the draft, it does not save it.
    expect(put).not.toHaveBeenCalled()
  })
})

describe('ServerSettingsPage Jira fields by auth mode (#585)', () => {
  // The six settings every mode shows; jira_auth_mode itself is the card's
  // selector, so it has no row of its own (E2E-F33).
  const ALWAYS_VISIBLE = ['enable_jira', 'enable_jira_issues', 'jira_project_key', 'jira_site_url', 'jira_max_results']
  const CONDITIONAL = Object.keys(JIRA_MODES)

  async function openJiraTab() {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Jira' }))
    await waitForRow('jira_project_key')
  }

  // The table from the issue, per mode — the page derives it from `visible_when`.
  const MODE_FIELDS: Record<string, string[]> = {
    basic: ['jira_email', 'jira_api_token', 'jira_cloud_url', 'jira_cloud_ssl_verify'],
    pat: ['jira_pat', 'jira_server_url', 'jira_server_ssl_verify'],
    oauth: ['jira_oauth_client_secret', 'atlassian_oauth_client_id', 'atlassian_oauth_cloud_id', 'jira_oauth_ssl_verify'],
    atst: ['jira_atst_token', 'atlassian_oauth_cloud_id', 'jira_oauth_ssl_verify'],
  }

  for (const [mode, fields] of Object.entries(MODE_FIELDS)) {
    it(`shows only the ${mode} fields plus the always-visible ones`, async () => {
      mockJiraModeSettings(mode)
      await openJiraTab()

      // The mode's own fields, driven by the `visible_when` the API ships.
      for (const key of fields) expect(shown(key)).toBe(true)
      // Every other conditional field is hidden in this mode.
      for (const key of CONDITIONAL.filter((k) => !fields.includes(k))) {
        expect(shown(key)).toBe(false)
      }
      // The six always-visible settings, one of them as the mode selector.
      for (const key of ALWAYS_VISIBLE) expect(shown(key)).toBe(true)
      expect(row('jira_auth_mode')).toBeNull()
      expect(jiraAuthSelect()).toBeInTheDocument()
    })
  }

  it('shows no conditional field while no mode is selected', async () => {
    mockJiraModeSettings('')
    await openJiraTab()

    for (const key of CONDITIONAL) expect(shown(key)).toBe(false)
    for (const key of ALWAYS_VISIBLE) expect(shown(key)).toBe(true)
  })

  it('re-renders the new mode\'s fields without writing a value it hides', async () => {
    mockJiraModeSettings('basic')
    await openJiraTab()
    expect(shown('jira_email')).toBe(true)
    expect(shown('jira_pat')).toBe(false)

    chooseJiraMethod('PAT (Bearer)')
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Switch' }))
    await waitFor(() => expect(shown('jira_pat')).toBe(true))
    expect(shown('jira_email')).toBe(false)

    // Hiding is rendering only: the sole write is the mode itself, and no
    // hidden credential was cleared or deleted (#585 decision 6).
    const writes = put.mock.calls.map(
      ([, body]) => (body as { settings: Record<string, string> }).settings,
    )
    expect(writes).toEqual([{ jira_auth_mode: 'pat' }])
    expect(vi.mocked(api.delete)).not.toHaveBeenCalled()

    // Switching back proves the hidden value survived untouched (pat is not the
    // verified method here, so the switch applies without a confirmation).
    chooseJiraMethod('Email + API token')
    await waitFor(() => expect(shown('jira_email')).toBe(true))
    expect(screen.getByRole('button', { name: 'Edit JIRA_EMAIL' })).toHaveTextContent('admin@example.com')
    expect(put).toHaveBeenCalledTimes(2)
  })
})

// ---------------------------------------------------------------------------
// #585 E2E — the tab strip and the per-tab cards follow the shipped taxonomy
// ---------------------------------------------------------------------------

// Exactly the tabs _SETTINGS_CATEGORIES declares, in its order
// (src/rootcoz/main.py) — the backend is authoritative, the page mirrors it.
const SHIPPED_CATEGORIES = [
  'Server', 'Dashboard', 'CI Sources', 'Analysis', 'Jira', 'GitHub issues',
  'Report Portal', 'Datadog', 'Auth & Security', 'Notifications',
  'Data & retention', 'Repos & workspace', 'Logging', 'Advanced',
]

/** One setting per shipped category, so every tab exists. */
function shippedSettings(): TestSetting[] {
  return SHIPPED_CATEGORIES.map(cat => mk(`${cat.toLowerCase().replace(/[^a-z0-9]+/g, '_')}_setting`, cat))
}

describe('ServerSettingsPage shipped tab taxonomy (#585 E2E)', () => {
  it('renders all 14 shipped tabs, in the backend order', async () => {
    get.mockResolvedValue(shippedSettings() as never)
    renderPage()
    // The Server tab is still the one an admin lands on.
    await waitForRow('server_setting')

    expect(screen.getAllByRole('tab').map((t) => t.textContent)).toEqual(SHIPPED_CATEGORIES)
  })

  it('renders the server providers card on the Analysis tab, and nowhere else', async () => {
    get.mockResolvedValue(baseSettings() as never)
    renderPage()
    await waitForRow('public_base_url')
    expect(screen.queryByTestId('server-providers-card')).toBeNull()

    fireEvent.click(screen.getByRole('tab', { name: 'Analysis' }))
    await waitForRow('ai_provider')
    expect(screen.getByTestId('server-providers-card')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')
    expect(screen.queryByTestId('server-providers-card')).toBeNull()
  })

  it('renders the transcripts card wherever the transcript rows are', async () => {
    mockWithDisk({
      available: true,
      transcripts_bytes: 2048,
      transcripts_files: 3,
      transcripts_oldest_age_seconds: 172800,
    })
    renderPage()
    await waitForRow('public_base_url')

    // The budgets ship on Data & retention, the directory on Advanced: the card
    // follows the rows, so it shows on both and on no unrelated tab.
    fireEvent.click(screen.getByRole('tab', { name: 'Data & retention' }))
    await waitForRow(AGE_KEY)
    expect(await screen.findByText('2.0 KiB · 3 files · oldest: 2d 0h')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('tab', { name: 'Advanced' }))
    await waitForRow('pi_sidecar_transcripts_dir')
    expect(await screen.findByText('2.0 KiB · 3 files · oldest: 2d 0h')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')
    expect(screen.queryByText(/oldest:/)).toBeNull()
  })

  it('resolves the GitHub test connection on the GitHub issues tab', async () => {
    get.mockResolvedValue(baseSettings() as never)
    renderPage()
    await waitForRow('public_base_url')

    fireEvent.click(screen.getByRole('tab', { name: 'GitHub issues' }))
    await waitForRow('github_token')
    fireEvent.click(screen.getByRole('button', { name: 'Test connection (GitHub issues)' }))

    await waitFor(() => expect(testIntegration).toHaveBeenCalledWith('github'))
    expect(await screen.findByRole('status')).toHaveTextContent('Connection successful')
  })
})


describe('Auth & Security SSO section grouping', () => {
  /**
   * SSO settings are now under Auth & Security. Generic SSO rows have
   * `section: 'sso'`, provider rows have `section_collapsible: true`.
   */
  const ssoSection = { section: 'sso', section_label: 'SSO' }
  const providerSection = (key: string, label: string) => ({
    section: key,
    section_label: label,
    section_collapsible: true,
  })
  const ssoSettings = () => [
    mk('sso_allowed_domains', 'Auth & Security', 'redhat.com', ssoSection),
    mk('sso_state_ttl_seconds', 'Auth & Security', '600', ssoSection),
    mk('sso_device_code_ttl_seconds', 'Auth & Security', '600', ssoSection),
    mk('sso_device_poll_interval_seconds', 'Auth & Security', '5', ssoSection),
    mk('sso_google_client_id', 'Auth & Security', 'gid', providerSection('google', 'Google')),
    mk('sso_google_client_secret', 'Auth & Security', 'gsecret', { sensitive: true, ...providerSection('google', 'Google') }),
    mk('sso_github_client_id', 'Auth & Security', 'hid', providerSection('github', 'GitHub')),
    mk('sso_openshift_issuer', 'Auth & Security', 'https://oauth.example', providerSection('openshift', 'OpenShift')),
    mk('sso_openshift_api_url', 'Auth & Security', 'https://api.example:6443', providerSection('openshift', 'OpenShift')),
    mk('sso_redhat_issuer', 'Auth & Security', 'https://sso.example/auth/realms/x', providerSection('redhat', 'Red Hat SSO')),
    mk('sso_redhat_client_id', 'Auth & Security', 'rid', providerSection('redhat', 'Red Hat SSO')),
  ]

  async function openAuthTab() {
    get.mockResolvedValue([...baseSettings(), ...ssoSettings()] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('admin_key')
  }

  it('no SSO tab exists — SSO settings live under Auth & Security', async () => {
    get.mockResolvedValue([...baseSettings(), ...ssoSettings()] as never)
    renderPage()
    await screen.findByRole('tab', { name: 'Auth & Security' })
    expect(screen.queryByRole('tab', { name: 'SSO' })).not.toBeInTheDocument()
  })

  it('puts general Auth & Security rows above the SSO section which is above provider sections', async () => {
    await openAuthTab()

    // admin_key is an ungrouped Auth & Security row.
    const generalRow = row('admin_key')!
    // The SSO section heading.
    const ssoHeading = screen.getByRole('heading', { name: 'SSO' })
    expect(generalRow.compareDocumentPosition(ssoHeading) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()

    // SSO generic row is above the first provider section.
    const ssoRow = row('sso_allowed_domains')!
    const googleProvider = document.querySelector('[data-sso-provider="google"]')!
    expect(ssoRow.compareDocumentPosition(googleProvider) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    // SSO generic rows are not inside any provider block.
    for (const key of ['sso_state_ttl_seconds', 'sso_device_code_ttl_seconds', 'sso_device_poll_interval_seconds']) {
      expect(row(key)!.closest('[data-sso-provider]')).toBeNull()
    }
  })

  it('provider sections are collapsed by default with status badges', async () => {
    await openAuthTab()

    // All provider sections have aria-expanded="false" and show a status badge.
    for (const name of ['Google', 'GitHub', 'OpenShift', 'Red Hat SSO']) {
      const btn = screen.getByRole('button', { name: new RegExp(name) })
      expect(btn).toHaveAttribute('aria-expanded', 'false')
      // Each provider button contains a status badge.
      expect(within(btn).getByText(/Configured|Partial|Not configured/)).toBeInTheDocument()
    }
    // Provider fields not in the DOM while collapsed.
    expect(row('sso_google_client_id')).toBeNull()
    expect(row('sso_github_client_id')).toBeNull()
  })

  it('clicking a provider header expands it and reveals only its own fields', async () => {
    await openAuthTab()

    const googleBtn = screen.getByRole('button', { name: /Google/ })
    fireEvent.click(googleBtn)

    expect(googleBtn).toHaveAttribute('aria-expanded', 'true')
    expect(row('sso_google_client_id')).not.toBeNull()
    expect(row('sso_google_client_secret')).not.toBeNull()
    // Other providers stay collapsed.
    expect(row('sso_github_client_id')).toBeNull()

    // Click again to collapse.
    fireEvent.click(googleBtn)
    expect(googleBtn).toHaveAttribute('aria-expanded', 'false')
    expect(row('sso_google_client_id')).toBeNull()
  })

  it('search auto-expands matching provider sections', async () => {
    get.mockResolvedValue([...baseSettings(), ...ssoSettings()] as never)
    renderPage()

    // Type a search term that matches a Google SSO setting.
    const searchInput = screen.getByLabelText('Search settings')
    fireEvent.change(searchInput, { target: { value: 'sso_google_client_id' } })
    await waitForRow('sso_google_client_id')

    // The Google row is visible (auto-expanded by search).
    expect(row('sso_google_client_id')).not.toBeNull()
  })

  it('gives an unknown provider its own collapsible section with zero frontend provider list', async () => {
    get.mockResolvedValue([
      ...baseSettings(),
      ...ssoSettings(),
      mk('sso_keycloak_client_id', 'Auth & Security', 'kid', {
        section: 'keycloak',
        section_label: 'Keycloak',
        section_collapsible: true,
      }),
    ] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('admin_key')

    const keycloakBtn = screen.getByRole('button', { name: /Keycloak/ })
    expect(keycloakBtn).toHaveAttribute('aria-expanded', 'false')

    // Expand it.
    fireEvent.click(keycloakBtn)
    expect(keycloakBtn).toHaveAttribute('aria-expanded', 'true')
    const keycloak = document.querySelector('[data-sso-provider="keycloak"]')
    expect(keycloak).not.toBeNull()
    expect(keycloak!.contains(row('sso_keycloak_client_id'))).toBe(true)
  })

  it('shows Not configured badge for a provider with no values set', async () => {
    get.mockResolvedValue([
      ...baseSettings(),
      mk('sso_allowed_domains', 'Auth & Security', 'redhat.com', ssoSection),
      mk('sso_empty_client_id', 'Auth & Security', '', providerSection('empty', 'Empty Provider')),
    ] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('sso_allowed_domains')

    const emptyBtn = screen.getByRole('button', { name: /Empty Provider/ })
    expect(within(emptyBtn).getByText('Not configured')).toBeInTheDocument()
  })
})


describe('Editing a configured unrevealed SSO client secret (#585 Qodo finding 15)', () => {
  const providerSection = (key: string, label: string) => ({ section: key, section_label: label, section_collapsible: true })
  const ssoSettings = () => [
    mk('sso_allowed_domains', 'Auth & Security', 'redhat.com', { section: 'sso', section_label: 'SSO' }),
    mk('sso_google_client_id', 'Auth & Security', 'gid', providerSection('google', 'Google')),
    mk('sso_google_client_secret', 'Auth & Security', 'gsecret', { sensitive: true, is_set: true, source: 'db' as const, ...providerSection('google', 'Google') }),
  ]

  async function openSsoTab() {
    get.mockResolvedValue([...baseSettings(), ...ssoSettings()] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    // Expand the Google provider section to see its fields.
    const googleBtn = await screen.findByRole('button', { name: /Google/ })
    fireEvent.click(googleBtn)
    await waitForRow('sso_google_client_secret')
  }

  it('starts with an empty input (not the mask) and blocks Save / Enter without a replacement', async () => {
    await openSsoTab()

    // Click Edit on the unrevealed secret
    const editBtn = within(row('sso_google_client_secret')!).getByRole('button', { name: 'Edit SSO_GOOGLE_CLIENT_SECRET' })
    fireEvent.click(editBtn)

    // The editor input must be empty — never the server's masked value
    const input = screen.getByLabelText('Edit SSO_GOOGLE_CLIENT_SECRET') as HTMLInputElement
    expect(input.value).toBe('')
    expect(input.placeholder).toBe('Enter new value to replace')

    // Save button must be disabled when empty
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()

    // Pressing Enter must not fire a PUT
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(put).not.toHaveBeenCalled()
  })

  it('enables Save once a replacement is typed and submits the new value', async () => {
    await openSsoTab()
    put.mockResolvedValue(undefined as never)

    const editBtn = within(row('sso_google_client_secret')!).getByRole('button', { name: 'Edit SSO_GOOGLE_CLIENT_SECRET' })
    fireEvent.click(editBtn)

    const input = screen.getByLabelText('Edit SSO_GOOGLE_CLIENT_SECRET') as HTMLInputElement
    fireEvent.change(input, { target: { value: 'new-secret-value' } })

    // Save is now enabled
    const saveBtn = screen.getByRole('button', { name: 'Save' })
    expect(saveBtn).not.toBeDisabled()

    fireEvent.click(saveBtn)
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { sso_google_client_secret: 'new-secret-value' }, // pragma: allowlist secret
      }),
    )
  })

  it('still seeds the editor with the plaintext when the secret has been revealed first', async () => {
    // Reveal returns the real value
    get.mockImplementation(async (url: unknown) => {
      const key = typeof url === 'string' ? url.match(/reveal_key=([^&]+)/)?.[1] : undefined
      if (key === 'sso_google_client_secret') {
        const settings = [...baseSettings(), ...ssoSettings()]
        const item = settings.find((s) => s.key === 'sso_google_client_secret')!
        item.value = 'real-secret-plaintext' // pragma: allowlist secret
        return settings
      }
      return [...baseSettings(), ...ssoSettings()]
    })
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    // Expand the Google provider section.
    const googleBtn = await screen.findByRole('button', { name: /Google/ })
    fireEvent.click(googleBtn)
    await waitForRow('sso_google_client_secret')

    // Reveal the secret first
    fireEvent.click(within(row('sso_google_client_secret')!).getByRole('button', { name: 'Reveal value' }))
    await waitFor(() =>
      expect(within(row('sso_google_client_secret')!).getByRole('button', { name: 'Edit SSO_GOOGLE_CLIENT_SECRET' }).textContent).toBe('real-secret-plaintext'),
    )

    // Now edit — the editor starts with the revealed plaintext, not empty
    fireEvent.click(within(row('sso_google_client_secret')!).getByRole('button', { name: 'Edit SSO_GOOGLE_CLIENT_SECRET' }))
    const input = screen.getByLabelText('Edit SSO_GOOGLE_CLIENT_SECRET') as HTMLInputElement
    expect(input.value).toBe('real-secret-plaintext')

    // Save is enabled (it has a real value)
    expect(screen.getByRole('button', { name: 'Save' })).not.toBeDisabled()
  })
})

describe('ServerSettingsPage backend-driven registry metadata (#663)', () => {
  it('orders tabs strictly by backend category_order instead of a hardcoded list', async () => {
    get.mockResolvedValue([
      mk('zeta_setting', 'Zeta', '1', { category_order: 0 }),
      mk('alpha_setting', 'Alpha', '2', { category_order: 1 }),
      mk('beta_setting', 'Beta', '3', { category_order: 2 }),
    ] as never)

    renderPage()
    await waitForRow('zeta_setting')

    expect(screen.getAllByRole('tab').map((t) => t.textContent)).toEqual([
      'Zeta',
      'Alpha',
      'Beta',
    ])
  })

  it('renders backend-supplied hint and value_traps for any setting key', async () => {
    get.mockResolvedValue([
      mk('custom_budget', 'Server', '0', {
        type: 'integer',
        category_order: 0,
        hint: 'Custom backend hint text.',
        value_traps: { '0': '0 means unlimited custom budget.' },
      }),
    ] as never)

    renderPage()
    await waitForRow('custom_budget')

    expect(screen.getByText('Custom backend hint text.')).toBeInTheDocument()
    expect(row('custom_budget')!.querySelector('[data-setting-trap]')?.textContent).toContain(
      '0 means unlimited custom budget.',
    )
  })

  it('hides Save to DB for any env-sourced setting flagged server_only by the backend', async () => {
    get.mockResolvedValue([
      mk('custom_bootstrap_secret', 'Server', 'val', {
        source: 'env',
        server_only: true,
        persistable: true,
      }),
    ] as never)

    renderPage()
    await waitForRow('custom_bootstrap_secret')

    expect(screen.queryByRole('button', { name: 'Save to DB' })).not.toBeInTheDocument()
  })
})

describe('ServerSettingsPage numeric bounds validation (#723)', () => {
  it('wires min/step onto analysis_clone_depth, blocks invalid/out-of-range saves, and keeps Reset to default active', async () => {
    get.mockResolvedValue([
      mk('analysis_clone_depth', 'Repos & workspace', '3', {
        type: 'integer',
        min: 1,
        source: 'db',
        category_order: 0,
      }),
    ] as never)
    del.mockResolvedValue({} as never)

    renderPage()
    await waitForRow('analysis_clone_depth')

    fireEvent.click(
      within(row('analysis_clone_depth')!).getByRole('button', { name: 'Edit ANALYSIS_CLONE_DEPTH' }),
    )
    const input = screen.getByLabelText('Edit ANALYSIS_CLONE_DEPTH') as HTMLInputElement
    expect(input).toHaveAttribute('type', 'number')
    expect(input).toHaveAttribute('min', '1')
    expect(input).not.toHaveAttribute('max')
    expect(input).toHaveAttribute('step', '1')

    // Below min (0 and negative) -> alert shown, Save & Enter blocked
    for (const bad of ['0', '-5']) {
      fireEvent.change(input, { target: { value: bad } })
      expect(within(row('analysis_clone_depth')!).getByRole('alert')).toHaveTextContent(
        'Must be at least 1',
      )
      expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
      fireEvent.keyDown(input, { key: 'Enter' })
      expect(put).not.toHaveBeenCalled()
    }

    // Empty, scientific notation, and decimals -> alert shown, Save & Enter blocked
    for (const nonInt of ['', '1e3', '1.0', '1.5']) {
      fireEvent.change(input, { target: { value: nonInt } })
      expect(within(row('analysis_clone_depth')!).getByRole('alert')).toHaveTextContent(
        'Enter a whole number',
      )
      expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
      fireEvent.keyDown(input, { key: 'Enter' })
      expect(put).not.toHaveBeenCalled()
    }

    // Reset to default stays enabled even while numericError blocks Save
    const resetBtn = screen.getByRole('button', { name: 'Reset to default' })
    expect(resetBtn).not.toBeDisabled()
    fireEvent.click(resetBtn)
    await waitFor(() => expect(del).toHaveBeenCalledWith('/api/admin/settings/analysis_clone_depth'))
  })

  it('enables Save and submits when a valid in-range integer is entered', async () => {
    get.mockResolvedValue([
      mk('analysis_clone_depth', 'Repos & workspace', '1', {
        type: 'integer',
        min: 1,
        category_order: 0,
      }),
    ] as never)

    renderPage()
    await waitForRow('analysis_clone_depth')

    fireEvent.click(
      within(row('analysis_clone_depth')!).getByRole('button', { name: 'Edit ANALYSIS_CLONE_DEPTH' }),
    )
    const input = screen.getByLabelText('Edit ANALYSIS_CLONE_DEPTH') as HTMLInputElement

    fireEvent.change(input, { target: { value: '0' } })
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()

    fireEvent.change(input, { target: { value: '5' } })
    expect(within(row('analysis_clone_depth')!).queryByRole('alert')).not.toBeInTheDocument()
    const saveBtn = screen.getByRole('button', { name: 'Save' })
    expect(saveBtn).not.toBeDisabled()

    fireEvent.click(saveBtn)
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { analysis_clone_depth: '5' },
      }),
    )
  })

  it('enforces both min and max bounds and shows combined range error', async () => {
    get.mockResolvedValue([
      mk('max_workspace_graph_mb', 'Repos & workspace', '1024', {
        type: 'integer',
        min: 16,
        max: 1048576,
        category_order: 0,
      }),
    ] as never)

    renderPage()
    await waitForRow('max_workspace_graph_mb')

    fireEvent.click(
      within(row('max_workspace_graph_mb')!).getByRole('button', {
        name: 'Edit MAX_WORKSPACE_GRAPH_MB',
      }),
    )
    const input = screen.getByLabelText('Edit MAX_WORKSPACE_GRAPH_MB') as HTMLInputElement
    expect(input).toHaveAttribute('min', '16')
    expect(input).toHaveAttribute('max', '1048576')
    expect(input).toHaveAttribute('step', '1')

    for (const bad of ['15', '1048577']) {
      fireEvent.change(input, { target: { value: bad } })
      expect(within(row('max_workspace_graph_mb')!).getByRole('alert')).toHaveTextContent(
        'Must be between 16 and 1048576',
      )
      expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
    }

    fireEvent.change(input, { target: { value: '16' } })
    expect(within(row('max_workspace_graph_mb')!).queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Save' })).not.toBeDisabled()
  })

  it('enforces max-only bounds without setting min', async () => {
    get.mockResolvedValue([
      mk('upper_only_limit', 'Server', '5', {
        type: 'integer',
        max: 10,
        category_order: 0,
      }),
    ] as never)

    renderPage()
    await waitForRow('upper_only_limit')

    fireEvent.click(
      within(row('upper_only_limit')!).getByRole('button', { name: 'Edit UPPER_ONLY_LIMIT' }),
    )
    const input = screen.getByLabelText('Edit UPPER_ONLY_LIMIT') as HTMLInputElement
    expect(input).not.toHaveAttribute('min')
    expect(input).toHaveAttribute('max', '10')

    fireEvent.change(input, { target: { value: '11' } })
    expect(within(row('upper_only_limit')!).getByRole('alert')).toHaveTextContent(
      'Must be at most 10',
    )
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
  })

  it('drops unsafe 64-bit max on results_max_rows while enforcing min=0', async () => {
    get.mockResolvedValue([
      mk('results_max_rows', 'Data & retention', '0', {
        type: 'integer',
        min: 0,
        // Simulates JSON.parse(9223372036854775807) rounding above MAX_SAFE_INTEGER
        max: 9223372036854776000,
        category_order: 0,
      }),
    ] as never)

    renderPage()
    await waitForRow('results_max_rows')

    fireEvent.click(
      within(row('results_max_rows')!).getByRole('button', { name: 'Edit RESULTS_MAX_ROWS' }),
    )
    const input = screen.getByLabelText('Edit RESULTS_MAX_ROWS') as HTMLInputElement
    expect(input).toHaveAttribute('min', '0')
    expect(input).not.toHaveAttribute('max')

    fireEvent.change(input, { target: { value: '-1' } })
    expect(within(row('results_max_rows')!).getByRole('alert')).toHaveTextContent(
      'Must be at least 0',
    )
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()

    fireEvent.change(input, { target: { value: '9223372036854775807' } })
    expect(within(row('results_max_rows')!).queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Save' })).not.toBeDisabled()
  })
})

describe('ServerSettingsPage Dashboard and CI Sources tabs (#749)', () => {
  it('shows metadata_rules_file with restart badge on the Dashboard tab and updates ?tab=Dashboard', async () => {
    const { router } = renderRouted()
    await waitForRow('public_base_url')

    fireEvent.click(screen.getByRole('tab', { name: 'Dashboard' }))
    await waitForRow('metadata_rules_file')

    expect(router.state.location.search).toBe('?tab=Dashboard')
    expect(within(row('metadata_rules_file')!).getByLabelText('Restart required')).toBeInTheDocument()
  })

  it('renders Jenkins and Prow sections collapsed by default under CI Sources, toggles independently, and scopes test buttons/banners/edit-disable per section', async () => {
    renderPage()
    await waitForRow('public_base_url')

    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')

    const jenkinsSection = section('jenkins')!
    const prowSection = section('prow')!
    expect(jenkinsSection).not.toBeNull()
    expect(prowSection).not.toBeNull()

    // Non-SSO collapsible sections never carry SSO-only attributes or status badges
    expect(jenkinsSection.hasAttribute('data-sso-provider')).toBe(false)
    expect(prowSection.hasAttribute('data-sso-provider')).toBe(false)
    expect(within(jenkinsSection).queryByText(/Configured|Partial|Not configured/)).toBeNull()
    expect(within(prowSection).queryByText(/Configured|Partial|Not configured/)).toBeNull()

    // Both sections start collapsed with accessible buttons and setting counts
    const jenkinsToggle = within(jenkinsSection).getByRole('button', { name: /^Jenkins\b/i })
    const prowToggle = within(prowSection).getByRole('button', { name: /^Prow\b/i })
    expect(jenkinsToggle).toHaveAttribute('aria-expanded', 'false')
    expect(prowToggle).toHaveAttribute('aria-expanded', 'false')
    expect(jenkinsToggle).toHaveTextContent('(3 settings)')
    expect(prowToggle).toHaveTextContent('(1 setting)')
    expect(shown('jenkins_url')).toBe(false)
    expect(shown('prow_url')).toBe(false)

    // Independent Test connection calls and section-scoped banners work even while collapsed
    testIntegration.mockResolvedValueOnce({ ok: true, message: 'Jenkins OK' } as never)
    fireEvent.click(screen.getByRole('button', { name: 'Test connection (Jenkins)' }))
    const jenkinsBanner = await within(jenkinsSection).findByRole('status')
    expect(testIntegration).toHaveBeenCalledWith('jenkins')
    expect(jenkinsBanner).toHaveTextContent('Jenkins OK')
    expect(within(prowSection).queryByRole('status')).toBeNull()
    expect(jenkinsToggle).toHaveAttribute('aria-expanded', 'false')

    testIntegration.mockResolvedValueOnce({ ok: false, message: 'Prow unreachable' } as never)
    fireEvent.click(screen.getByRole('button', { name: 'Test connection (Prow)' }))
    const prowBanner = await within(prowSection).findByRole('status')
    expect(testIntegration).toHaveBeenCalledWith('prow')
    expect(prowBanner).toHaveTextContent('Prow unreachable')
    expect(within(jenkinsSection).getByRole('status')).toHaveTextContent('Jenkins OK')

    // Expanding Prow reveals only Prow rows (Jenkins stays collapsed), and toggling closes it again
    fireEvent.click(prowToggle)
    expect(prowToggle).toHaveAttribute('aria-expanded', 'true')
    expect(jenkinsToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('prow_url')).toBe(true)
    expect(shown('jenkins_url')).toBe(false)

    // Editing a Prow setting disables only Prow's Test connection button (Jenkins stays enabled)
    fireEvent.click(within(prowSection).getByRole('button', { name: 'Edit PROW_URL' }))
    expect(screen.getByRole('button', { name: 'Test connection (Prow)' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Test connection (Jenkins)' })).toBeEnabled()

    // Hovering disabled Prow test button surfaces the save-before-testing tooltip
    const user = userEvent.setup()
    await user.hover(screen.getByRole('button', { name: 'Test connection (Prow)' }).parentElement!)
    expect(await screen.findByRole('tooltip')).toHaveTextContent('Save changes before testing')

    // Collapsing Prow mid-edit cancels the hidden edit and immediately re-enables Prow's test button
    fireEvent.click(prowToggle)
    expect(prowToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('prow_url')).toBe(false)
    expect(screen.getByRole('button', { name: 'Test connection (Prow)' })).toBeEnabled()

    // Collapsing Jenkins while a save PUT is still in flight keeps Test connection disabled until save finishes
    const jenkinsToggle2 = within(section('jenkins')!).getByRole('button', { name: /^Jenkins\b/i })
    fireEvent.click(jenkinsToggle2)
    fireEvent.click(within(section('jenkins')!).getByRole('button', { name: 'Edit JENKINS_USER' }))
    let resolvePut!: () => void
    put.mockImplementationOnce(() => new Promise<void>((r) => { resolvePut = r }) as never)
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    fireEvent.click(jenkinsToggle2)
    expect(jenkinsToggle2).toHaveAttribute('aria-expanded', 'false')
    expect(screen.getByRole('button', { name: 'Test connection (Jenkins)' })).toBeDisabled()
    await act(async () => { resolvePut() })
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Test connection (Jenkins)' })).toBeEnabled(),
    )
  })

  it('auto-expands matching collapsible CI Sources sections when searching by section_label, allows collapsing during search without leaking post-search state, and cancels filtered-out edits on collapse', async () => {
    get.mockResolvedValue([
      mk('wait_for_completion', 'CI Sources', 'true', {
        type: 'boolean',
        label: 'Wait for completion',
        description: 'Wait until the build finishes.',
        section: 'jenkins',
        section_label: 'Jenkins',
        section_collapsible: true,
      }),
      mk('prow_url', 'CI Sources', 'https://prow.example.com', {
        label: 'Prow Deck URL',
        description: 'Deck endpoint.',
        section: 'prow',
        section_label: 'Prow',
        section_collapsible: true,
      }),
      mk('gcs_bucket', 'CI Sources', 'test-bucket', {
        label: 'GCS bucket',
        description: 'Bucket storing CI job logs.',
        section: 'prow',
        section_label: 'Prow',
        section_collapsible: true,
      }),
    ] as never)

    renderPage()
    await waitForSection('jenkins')
    expect(shown('wait_for_completion')).toBe(false)
    expect(shown('gcs_bucket')).toBe(false)
    const search = screen.getByLabelText('Search settings')

    fireEvent.change(search, { target: { value: 'jenkins' } })
    await waitFor(() => expect(screen.getByText('Search results')).toBeInTheDocument())
    expect(shown('wait_for_completion')).toBe(true)
    expect(shown('gcs_bucket')).toBe(false)

    // Clicking an auto-opened section during search collapses it without leaking into post-search state
    const jenkinsSearchToggle = within(section('jenkins')!).getByRole('button', { name: /^Jenkins\b/i })
    expect(jenkinsSearchToggle).toHaveAttribute('aria-expanded', 'true')
    fireEvent.click(jenkinsSearchToggle)
    expect(jenkinsSearchToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('wait_for_completion')).toBe(false)

    // Clearing search returns Jenkins to its collapsed default (never flipped open by search)
    fireEvent.change(search, { target: { value: '' } })
    await waitForSection('jenkins')
    expect(within(section('jenkins')!).getByRole('button', { name: /^Jenkins\b/i })).toHaveAttribute('aria-expanded', 'false')
    expect(shown('wait_for_completion')).toBe(false)

    // Editing a Prow field, filtering it out via search, and collapsing Prow still cancels it and re-enables Test connection
    await expandSection('prow', 'Prow')
    fireEvent.click(within(section('prow')!).getByRole('button', { name: 'Edit PROW_URL' }))
    expect(screen.getByRole('button', { name: 'Test connection (Prow)' })).toBeDisabled()

    fireEvent.change(search, { target: { value: 'gcs_bucket' } })
    await waitFor(() => expect(screen.getByText('Search results')).toBeInTheDocument())
    expect(shown('gcs_bucket')).toBe(true)
    expect(shown('prow_url')).toBe(false)

    fireEvent.click(within(section('prow')!).getByRole('button', { name: /^Prow\b/i }))
    expect(shown('gcs_bucket')).toBe(false)
    expect(screen.getByRole('button', { name: 'Test connection (Prow)' })).toBeEnabled()
  })

  it.each([
    { label: '?tab=Jenkins', entry: '/admin/settings?tab=Jenkins', stored: null, openSection: 'jenkins', openLabel: 'Jenkins', openKey: 'jenkins_url', closedSection: 'prow', closedKey: 'prow_url' },
    { label: '?tab=Prow', entry: '/admin/settings?tab=Prow', stored: null, openSection: 'prow', openLabel: 'Prow', openKey: 'prow_url', closedSection: 'jenkins', closedKey: 'jenkins_url' },
    { label: 'localStorage=Jenkins', entry: '/admin/settings', stored: 'Jenkins', openSection: 'jenkins', openLabel: 'Jenkins', openKey: 'jenkins_url', closedSection: 'prow', closedKey: 'prow_url' },
    { label: 'localStorage=Prow', entry: '/admin/settings', stored: 'Prow', openSection: 'prow', openLabel: 'Prow', openKey: 'prow_url', closedSection: 'jenkins', closedKey: 'jenkins_url' },
  ])('resolves legacy $label to CI Sources, auto-expands only $openSection, and stays manually collapsible', async ({ entry, stored, openSection, openLabel, openKey, closedSection, closedKey }) => {
    if (stored) localStorage.setItem('rootcoz_settings_tab', stored)
    renderRouted(entry)
    await waitForRow(openKey)

    expect(screen.getByRole('tab', { name: 'CI Sources' })).toHaveAttribute('data-state', 'active')
    const openBtn = within(section(openSection)!).getByRole('button', { name: new RegExp(`^${openLabel}\\b`, 'i') })
    expect(openBtn).toHaveAttribute('aria-expanded', 'true')
    expect(shown(closedKey)).toBe(false)
    expect(within(section(closedSection)!).getByRole('button', { name: /^(Jenkins|Prow)\b/i })).toHaveAttribute('aria-expanded', 'false')

    // User can still collapse the auto-expanded section manually
    fireEvent.click(openBtn)
    expect(openBtn).toHaveAttribute('aria-expanded', 'false')
    expect(shown(openKey)).toBe(false)
  })

  it.each([
    { key: 'jenkins_url', openSection: 'jenkins', openLabel: 'Jenkins', closedKey: 'prow_url' },
    { key: 'prow_url', openSection: 'prow', openLabel: 'Prow', closedKey: 'jenkins_url' },
  ])('?highlight=$key activates CI Sources, auto-expands only $openSection, and allows collapsing during the highlight window', async ({ key, openSection, openLabel, closedKey }) => {
    renderRouted(`/admin/settings?highlight=${key}`)
    await waitForRow(key)

    expect(screen.getByRole('tab', { name: 'CI Sources' })).toHaveAttribute('data-state', 'active')
    expect(shown(key)).toBe(true)
    expect(shown(closedKey)).toBe(false)

    // Clicking the header while the highlight is still active collapses it and stays collapsed
    const toggle = within(section(openSection)!).getByRole('button', { name: new RegExp(`^${openLabel}\\b`, 'i') })
    fireEvent.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown(key)).toBe(false)
  })

  it('gates Support Chat enable atomically until provider+model are picked, enforces paired saves, and syncs SETTINGS_CHANGED_EVENT (#771)', async () => {
    const user = userEvent.setup()
    catalog = {
      providers: {
        claude: [
          { id: 'sonnet', name: 'Sonnet', provider: 'claude', credential_sources: ['server'], verified: true },
          { id: 'user-only-opus', name: 'User Only Opus', provider: 'claude', credential_sources: ['user'], verified: true },
        ],
        openai: [{ id: 'gpt-4o', name: 'GPT-4o', provider: 'openai', credential_sources: ['server'], verified: true }],
        useronly: [{ id: 'u1', name: 'U1', provider: 'useronly', credential_sources: ['user'], verified: true }],
      },
      providerStatus: {},
      providerKeys: ['claude', 'openai', 'useronly'],
      originalIds: { claude: 'claude', openai: 'openai', useronly: 'useronly' },
      loaded: true,
    }

    const supportSettings = (enabled: boolean, provider = '', model = '') => [
      mk('ai_provider', 'Analysis', 'openai'),
      mk('ai_model', 'Analysis', 'gpt-4o'),
      mk('enable_support_chat', 'Server', enabled ? 'true' : 'false', {
        type: 'boolean',
        label: 'Enable Support Chat',
        section: 'support_chat',
        section_label: 'Support Chat',
        section_collapsible: false,
      }),
      mk('support_chat_provider', 'Server', provider, {
        label: 'Support Chat provider',
        options_source: 'providers',
        section: 'support_chat',
        section_label: 'Support Chat',
        section_collapsible: false,
        visible_when: { key: 'enable_support_chat', in: ['true'] },
      }),
      mk('support_chat_model', 'Server', model, {
        label: 'Support Chat model',
        section: 'support_chat',
        section_label: 'Support Chat',
        section_collapsible: false,
        visible_when: { key: 'enable_support_chat', in: ['true'] },
      }),
      mk('support_chat_allow_writes', 'Server', 'false', {
        type: 'boolean',
        label: 'Allow Support Chat writes',
        section: 'support_chat',
        section_label: 'Support Chat',
        section_collapsible: false,
        visible_when: { key: 'enable_support_chat', in: ['true'] },
      }),
    ]

    let currentSettings = supportSettings(false, '', '')
    get.mockImplementation(async (path: string) => {
      if (path === '/api/admin/settings') return currentSettings as never
      if (path === '/api/ai-models') return { providers: catalog.providers } as never
      return [] as never
    })
    put.mockImplementation(async (_path: string, body: unknown) => {
      const updates = (body as { settings: Record<string, string> }).settings
      const nextEnabled = 'enable_support_chat' in updates
        ? updates.enable_support_chat === 'true'
        : currentSettings.find(s => s.key === 'enable_support_chat')?.value === 'true'
      const nextProvider = updates.support_chat_provider
        ?? currentSettings.find(s => s.key === 'support_chat_provider')?.value ?? ''
      const nextModel = updates.support_chat_model
        ?? currentSettings.find(s => s.key === 'support_chat_model')?.value ?? ''
      currentSettings = supportSettings(nextEnabled, nextProvider, nextModel)
      return { warnings: [] } as never
    })

    const emittedEvents: Event[] = []
    const onSettingsEvent = (e: Event) => emittedEvents.push(e)
    window.addEventListener(SETTINGS_CHANGED_EVENT, onSettingsEvent)

    try {
      renderRouted('/admin/settings?tab=Server')
      await waitForRow('enable_support_chat')

      // Gated rows are hidden when enable_support_chat is false
      expect(shown('support_chat_provider')).toBe(false)
      expect(shown('support_chat_model')).toBe(false)
      expect(shown('support_chat_allow_writes')).toBe(false)

      // Bug A: Toggling enable_support_chat ON without provider/model enters local draft
      // — does NOT call PUT yet, reveals ProviderSelect + ModelCombobox immediately!
      const enableRow = document.querySelector('[data-setting-key="enable_support_chat"]') as HTMLElement
      await user.click(within(enableRow).getByRole('switch'))
      expect(put).not.toHaveBeenCalled()
      expect(emittedEvents).toHaveLength(0)
      expect(shown('support_chat_provider')).toBe(true)
      expect(shown('support_chat_model')).toBe(true)
      expect(within(enableRow).getByRole('status')).toHaveTextContent(/Select a provider and model/i)

      // Provider row refresh button is enabled even before any provider is chosen
      const providerRow = document.querySelector('[data-setting-key="support_chat_provider"]') as HTMLElement
      await user.click(within(providerRow).getByRole('button', { name: 'Refresh Support Chat providers' }))
      await waitFor(() => expect(post).toHaveBeenCalledWith('/api/admin/ai-models/refresh'))

      // Pick server provider ("Claude"); user-only provider ("useronly") is excluded
      await user.click(within(providerRow).getByRole('combobox', { name: 'Support Chat provider' }))
      expect(screen.queryByRole('option', { name: /useronly/i })).not.toBeInTheDocument()
      await user.click(screen.getByRole('option', { name: 'Claude' }))

      // Bug B: Clicking Save on provider without selecting a model is refused (still 0 PUTs!)
      await user.click(within(providerRow).getByRole('button', { name: 'Save' }))
      expect(put).not.toHaveBeenCalled()

      // Typing a user-only model manually is also rejected before any PUT
      const modelRow = document.querySelector('[data-setting-key="support_chat_model"]') as HTMLElement
      const comboInput = within(modelRow).getByRole('combobox')
      await user.type(comboInput, 'user-only-opus')
      await user.click(within(modelRow).getByRole('button', { name: 'Save' }))
      expect(put).not.toHaveBeenCalled()
      expect(screen.getByText(/not available with server credentials/i)).toBeInTheDocument()

      // Select valid server model in real ModelCombobox (user-only-opus excluded), then Save persists atomically
      await user.clear(comboInput)
      await user.click(comboInput)
      expect(screen.queryByRole('option', { name: /user-only-opus/ })).not.toBeInTheDocument()
      fireEvent.mouseDown(screen.getByRole('option', { name: /sonnet/ }))

      await user.click(within(modelRow).getByRole('button', { name: 'Save' }))
      await waitFor(() =>
        expect(put).toHaveBeenCalledWith('/api/admin/settings', {
          settings: {
            enable_support_chat: 'true',
            support_chat_provider: 'claude',
            support_chat_model: 'sonnet',
          },
        }),
      )
      expect(emittedEvents).toHaveLength(1)

      // Shared refresh button triggers POST /api/admin/ai-models/refresh
      post.mockClear()
      await user.click(within(modelRow).getByRole('button', { name: 'Configure model' }))
      await user.click(within(modelRow).getByRole('button', { name: 'Refresh Support Chat models' }))
      await waitFor(() => expect(post).toHaveBeenCalledWith('/api/admin/ai-models/refresh'))

      // Switching support_chat_provider clears model draft; canceling + reopening model editor
      // must NOT re-seed the old provider's saved model ("sonnet")
      await user.click(within(providerRow).getByRole('button', { name: 'Configure provider' }))
      await user.click(within(providerRow).getByRole('combobox', { name: 'Support Chat provider' }))
      await user.click(screen.getByRole('option', { name: 'OpenAI' }))
      await user.click(within(modelRow).getByRole('button', { name: 'Cancel' }))
      await user.click(within(modelRow).getByRole('button', { name: 'Configure model' }))
      expect(within(modelRow).getByRole('combobox')).toHaveValue('')
      const putsBefore = put.mock.calls.length
      await user.click(within(providerRow).getByRole('button', { name: 'Save' }))
      expect(put).toHaveBeenCalledTimes(putsBefore)

      // Toggling enable_support_chat OFF saves immediately
      await user.click(within(enableRow).getByRole('switch'))
      await waitFor(() =>
        expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
          settings: { enable_support_chat: 'false' },
        }),
      )

      // External SETTINGS_CHANGED_EVENT refreshes settings live
      const callsBefore = get.mock.calls.filter(([p]) => p === '/api/admin/settings').length
      currentSettings = supportSettings(true, 'claude', 'claude-opus-4')
      act(() => {
        window.dispatchEvent(new CustomEvent(SETTINGS_CHANGED_EVENT))
      })
      await waitFor(() => {
        const callsAfter = get.mock.calls.filter(([p]) => p === '/api/admin/settings').length
        expect(callsAfter).toBe(callsBefore + 1)
      })
    } finally {
      window.removeEventListener(SETTINGS_CHANGED_EVENT, onSettingsEvent)
    }
  })

  it.each([
    {
      label: 'mixed-case custom provider',
      storedProvider: 'customgw',
      catalogKey: 'CustomGW',
      expectedProviderLabel: 'CustomGW',
    },
    {
      label: 'hyphenated built-in provider',
      storedProvider: 'amazon-bedrock',
      catalogKey: 'amazon-bedrock',
      expectedProviderLabel: 'Amazon Bedrock',
    },
  ])(
    'displays canonical $label in support_chat_provider and renders disabled session-unsupported models with tooltip reason in real ModelCombobox (#771)',
    async ({ storedProvider, catalogKey, expectedProviderLabel }) => {
      const user = userEvent.setup()
      const unsupportedReason = 'Missing contextWindow/maxTokens in models.json'
      const providerModels = [
        {
          id: 'model-ready',
          name: 'Ready Model',
          provider: catalogKey,
          credential_sources: ['server'],
          verified: true,
          session_supported: true,
        },
        {
          id: 'model-undeclared',
          name: 'Undeclared Model',
          provider: catalogKey,
          credential_sources: ['server'],
          verified: true,
          session_supported: false,
          session_unsupported_reason: unsupportedReason,
        },
        {
          id: 'model-user-only',
          name: 'User Only Model',
          provider: catalogKey,
          credential_sources: ['user'],
          verified: true,
          session_supported: true,
        },
      ]
      catalog = {
        providers: { [storedProvider]: providerModels },
        providerStatus: {},
        providerKeys: [storedProvider],
        originalIds: { [storedProvider]: catalogKey },
        loaded: true,
      }

      const settings = [
        mk('enable_support_chat', 'Server', 'true', {
          type: 'boolean',
          label: 'Enable Support Chat',
          section: 'support_chat',
          section_label: 'Support Chat',
          section_collapsible: false,
        }),
        mk('support_chat_provider', 'Server', storedProvider, {
          label: 'Support Chat provider',
          options_source: 'providers',
          section: 'support_chat',
          section_label: 'Support Chat',
          section_collapsible: false,
          visible_when: { key: 'enable_support_chat', in: ['true'] },
        }),
        mk('support_chat_model', 'Server', 'model-ready', {
          label: 'Support Chat model',
          section: 'support_chat',
          section_label: 'Support Chat',
          section_collapsible: false,
          visible_when: { key: 'enable_support_chat', in: ['true'] },
        }),
      ]
      get.mockImplementation(async (path: string) => {
        if (path === '/api/admin/settings') return settings as never
        if (path === '/api/ai-models') return { providers: { [catalogKey]: providerModels } } as never
        return [] as never
      })

      renderRouted('/admin/settings?tab=Server')
      await waitForRow('support_chat_provider')

      // Collapsed provider badge and open ProviderSelect both display canonical label
      const providerRow = document.querySelector('[data-setting-key="support_chat_provider"]') as HTMLElement
      expect(within(providerRow).getByText(expectedProviderLabel)).toBeInTheDocument()
      await user.click(within(providerRow).getByRole('button', { name: 'Configure provider' }))
      expect(within(providerRow).getByRole('combobox', { name: 'Support Chat provider' })).toHaveTextContent(
        expectedProviderLabel,
      )

      // Real ModelCombobox shows supported model enabled, session-unsupported model disabled with
      // aria-disabled="true" + tooltip reason, and omits user-only models.
      const modelRow = document.querySelector('[data-setting-key="support_chat_model"]') as HTMLElement
      await user.click(within(modelRow).getByRole('button', { name: 'Configure model' }))
      const comboInput = within(modelRow).getByRole('combobox')
      await user.click(comboInput)

      const readyOption = screen.getByRole('option', { name: /model-ready/ })
      expect(readyOption).not.toHaveAttribute('aria-disabled', 'true')
      expect(screen.queryByRole('option', { name: /model-user-only/ })).not.toBeInTheDocument()

      const unsupportedOption = screen.getByRole('option', { name: /model-undeclared/ })
      expect(unsupportedOption).toHaveAttribute('aria-disabled', 'true')
      fireEvent.mouseDown(unsupportedOption)
      expect(comboInput).toHaveValue('model-ready')
      await user.hover(unsupportedOption)
      const tooltip = await screen.findByRole('tooltip')
      expect(tooltip).toHaveTextContent(unsupportedReason)
      // Tooltip must stack above the z-[200] body-portaled dropdown and wrap within viewport
      const dropdown = document.querySelector('ul[data-model-combobox-dropdown]') as HTMLElement
      const tooltipContent = tooltip.closest('[data-side]') as HTMLElement
      const parseZ = (el: HTMLElement) => {
        const m = el.className.match(/(?:^|\s)z-(?:\[(\d+)\]|(\d+))(?=\s|$)/)
        return m ? Number(m[1] ?? m[2]) : 0
      }
      expect(parseZ(tooltipContent)).toBeGreaterThan(parseZ(dropdown))
      expect(tooltipContent.className).toMatch(/\bmax-w-/)
      expect(tooltipContent.className).toContain('whitespace-normal')
    },
  )

  it('survives prototype-key providers before catalog load, blocks unloaded Support Chat saves, and keeps Save locked if a concurrent model refresh fails (#771)', async () => {
    const user = userEvent.setup()
    // Empty plain-object catalog + prototype-key provider ("constructor") must not crash,
    // and saving Support Chat while catalog is unloaded is refused before any PUT.
    catalog = { providers: {}, providerStatus: {}, providerKeys: [], loaded: false }
    const settings = [
      mk('enable_support_chat', 'Server', 'true', {
        type: 'boolean',
        label: 'Enable Support Chat',
        section: 'support_chat',
        section_label: 'Support Chat',
        section_collapsible: false,
      }),
      mk('support_chat_provider', 'Server', 'constructor', {
        label: 'Support Chat provider',
        options_source: 'providers',
        section: 'support_chat',
        section_label: 'Support Chat',
        section_collapsible: false,
        visible_when: { key: 'enable_support_chat', in: ['true'] },
      }),
      mk('support_chat_model', 'Server', 'm1', {
        label: 'Support Chat model',
        section: 'support_chat',
        section_label: 'Support Chat',
        section_collapsible: false,
        visible_when: { key: 'enable_support_chat', in: ['true'] },
      }),
    ]
    let rejectSave!: (err: Error) => void
    put.mockImplementationOnce(() => new Promise<void>((_, rej) => { rejectSave = rej }) as never)
    post.mockRejectedValueOnce(new Error('sidecar down'))
    get.mockImplementation(async (path: string) => {
      if (path === '/api/admin/settings') return settings as never
      if (path === '/api/ai-models') return { providers: {} } as never
      return [] as never
    })

    const { unmount } = renderRouted('/admin/settings?tab=Server')
    await waitForRow('support_chat_provider')
    const providerRow = document.querySelector('[data-setting-key="support_chat_provider"]') as HTMLElement
    expect(within(providerRow).getByText('constructor')).toBeInTheDocument()

    // Unloaded catalog blocks Support Chat Save without calling PUT
    const modelRowBefore = document.querySelector('[data-setting-key="support_chat_model"]') as HTMLElement
    await user.click(within(modelRowBefore).getByRole('button', { name: 'Configure model' }))
    await user.click(within(modelRowBefore).getByRole('button', { name: 'Save' }))
    expect(put).not.toHaveBeenCalled()
    expect(screen.getByText(/catalog has not loaded yet/i)).toBeInTheDocument()
    unmount()

    // Once catalog loads, start saving while triggering a failing refresh -> Save & Cancel stay locked,
    // switch is disabled, and the refresh failure renders independently without overwriting a save error!
    catalog = {
      providers: {
        constructor: [
          { id: 'm1', name: 'M1', provider: 'constructor', credential_sources: ['server'], verified: true },
        ],
      },
      providerStatus: {},
      providerKeys: ['constructor'],
      originalIds: { constructor: 'constructor' },
      loaded: true,
    }
    renderRouted('/admin/settings?tab=Server')
    await waitForRow('support_chat_model')
    const modelRow = document.querySelector('[data-setting-key="support_chat_model"]') as HTMLElement
    await user.click(within(modelRow).getByRole('button', { name: 'Configure model' }))
    const saveBtn = within(modelRow).getByRole('button', { name: 'Save' })
    const cancelBtn = within(modelRow).getByRole('button', { name: 'Cancel' })
    const enableRow = document.querySelector('[data-setting-key="enable_support_chat"]') as HTMLElement
    await user.click(saveBtn)
    expect(saveBtn).toBeDisabled()
    expect(cancelBtn).toBeDisabled()
    expect(within(enableRow).getByRole('switch')).toBeDisabled()

    await user.click(within(modelRow).getByRole('button', { name: 'Refresh Support Chat models' }))
    await waitFor(() => expect(screen.getByText('Failed to refresh AI models')).toBeInTheDocument())
    expect(saveBtn).toBeDisabled()

    await act(async () => {
      rejectSave(new Error('write rejected'))
    })
    await waitFor(() => expect(screen.getByText('Failed to save')).toBeInTheDocument())
    expect(screen.getByText('Failed to refresh AI models')).toBeInTheDocument()
  })
})
