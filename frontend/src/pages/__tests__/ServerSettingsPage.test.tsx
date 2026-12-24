import { StrictMode } from 'react'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, RouterProvider, createMemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError } from '@/lib/api'
import { SETTINGS_CHANGED_EVENT } from '@/lib/supportChat'
import { stubBlobDownloads } from '@/test/downloadStubs'
import { ServerSettingsPage } from '../ServerSettingsPage'

vi.mock('@/lib/api', () => ({
  api: {
    get: vi.fn(),
    getBlob: vi.fn(),
    put: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
    testIntegration: vi.fn(),
    persistSetting: vi.fn(),
  },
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
  multiline?: boolean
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
  'Server', 'Dashboard', 'CI Sources', 'AI & Workflows', 'Jira', 'Git providers',
  'Results exporters', 'Auth & Security', 'Notifications',
  'Data & retention', 'Repos & workspace', 'Logging', 'Advanced',
]

// Consolidated Git providers tab: one collapsible section per provider,
// matching CI Sources and Results exporters.
const GIT_PROVIDERS_CATEGORY = 'Git providers'
const GITHUB_SECTION = { section: 'git_github', section_label: 'GitHub', section_collapsible: true }
const GITLAB_SECTION = { section: 'git_gitlab', section_label: 'GitLab', section_collapsible: true }

// The consolidated Results exporters tab: one collapsible section per exporter,
// shipped alphabetically. The frontend never enumerates them — the server sends
// the `section` metadata the fixture mirrors here.
const EXPORTERS_CATEGORY = 'Results exporters'
const DATADOG_SECTION = { section: 'datadog', section_label: 'Datadog', section_collapsible: true }
const GREENWAVE_SECTION = { section: 'greenwave', section_label: 'Greenwave', section_collapsible: true }
const REPORT_PORTAL_SECTION = { section: 'reportportal', section_label: 'Report Portal', section_collapsible: true }

// Collapsible sub-sections inside AI & Workflows, matching the server's
// section metadata order: Analysis → Server providers → LLM-Assisted Fix.
const ANALYSIS_SECTION = { section: 'analysis', section_label: 'Analysis', section_collapsible: true }
const SERVER_PROVIDERS_SECTION = { section: 'server_providers', section_label: 'Server providers', section_collapsible: true }
const LLM_FIX_SECTION = { section: 'llm_assisted_fix', section_label: 'LLM-Assisted Fix', section_collapsible: true }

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

// Same mechanism for the Greenwave auth modes: which mode shows each
// credential field, as the API ships it in `visible_when`. None of the mode-
// independent fields (greenwave_url, greenwave_verify_ssl, greenwave_ca_bundle)
// are listed here: they are always visible.
const GREENWAVE_MODES: Record<string, string[]> = {
  greenwave_api_token: ['bearer'],
  greenwave_oidc_token_url: ['oidc'],
  greenwave_oidc_client_id: ['oidc'],
  greenwave_oidc_client_secret: ['oidc'],
  greenwave_keytab_path: ['kerberos'],
  greenwave_keytab_principal: ['kerberos'],
  greenwave_krb5_realm: ['kerberos'],
  greenwave_krb5_service: ['kerberos'],
  greenwave_client_cert: ['mtls'],
  greenwave_client_key: ['mtls'],
  greenwave_basic_user: ['basic'],
  greenwave_basic_password: ['basic'],
  greenwave_sso_audience: ['sso'],
}

const baseSettings = (): TestSetting[] => [
  mk('public_base_url', 'Server', 'https://rootcoz.example.com'),
  mk('wait_for_completion', 'Server', 'true', { type: 'boolean' }),
  mk('metadata_rules_file', 'Dashboard', '', { restart_required: true }),
  mk('ai_provider', 'AI & Workflows', 'gemini', ANALYSIS_SECTION),
  mk('ai_model', 'AI & Workflows', 'gemini-2.5-pro', ANALYSIS_SECTION),
  mk('active_server_providers', 'AI & Workflows', '', { options: ['gemini', 'openai', 'vertex-claude'], ...SERVER_PROVIDERS_SECTION }),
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
  mk('github_token', GIT_PROVIDERS_CATEGORY, 'gh_tok', { sensitive: true, ...GITHUB_SECTION }),
  mk('gitlab_url', GIT_PROVIDERS_CATEGORY, 'https://gitlab.example.com', GITLAB_SECTION),
  mk('gitlab_token', GIT_PROVIDERS_CATEGORY, 'gl_tok', { sensitive: true, ...GITLAB_SECTION }),
  mk('gitlab_ssl_verify', GIT_PROVIDERS_CATEGORY, 'true', { type: 'boolean', ...GITLAB_SECTION }),
  mk('enable_gitlab_issues', GIT_PROVIDERS_CATEGORY, 'false', { type: 'boolean', ...GITLAB_SECTION }),
  // Results exporters — Datadog first, alphabetically.
  mk('datadog_api_key', EXPORTERS_CATEGORY, '', { sensitive: true, ...DATADOG_SECTION }),
  mk('enable_datadog', EXPORTERS_CATEGORY, 'false', { type: 'boolean', ...DATADOG_SECTION }),
  // Greenwave — greenwave_auth_mode (managed by the auth mode selector), the
  // mode-independent settings, and each mode's own credential fields.
  mk('greenwave_auth_mode', EXPORTERS_CATEGORY, '', {
    options: ['bearer', 'oidc', 'kerberos', 'mtls', 'basic', 'none', 'sso'],
    ...GREENWAVE_SECTION,
  }),
  mk('greenwave_url', EXPORTERS_CATEGORY, 'https://greenwave.example.com', GREENWAVE_SECTION),
  mk('greenwave_api_token', EXPORTERS_CATEGORY, '', { sensitive: true, ...GREENWAVE_SECTION }),
  mk('greenwave_oidc_token_url', EXPORTERS_CATEGORY, '', GREENWAVE_SECTION),
  mk('greenwave_oidc_client_id', EXPORTERS_CATEGORY, '', GREENWAVE_SECTION),
  mk('greenwave_oidc_client_secret', EXPORTERS_CATEGORY, '', { sensitive: true, ...GREENWAVE_SECTION }),
  mk('greenwave_keytab_path', EXPORTERS_CATEGORY, '', GREENWAVE_SECTION),
  mk('greenwave_keytab_principal', EXPORTERS_CATEGORY, '', GREENWAVE_SECTION),
  mk('greenwave_krb5_realm', EXPORTERS_CATEGORY, '', GREENWAVE_SECTION),
  mk('greenwave_krb5_service', EXPORTERS_CATEGORY, '', GREENWAVE_SECTION),
  mk('greenwave_client_cert', EXPORTERS_CATEGORY, '', GREENWAVE_SECTION),
  mk('greenwave_client_key', EXPORTERS_CATEGORY, '', { sensitive: true, ...GREENWAVE_SECTION }),
  mk('greenwave_ca_bundle', EXPORTERS_CATEGORY, '', GREENWAVE_SECTION),
  mk('greenwave_basic_user', EXPORTERS_CATEGORY, '', GREENWAVE_SECTION),
  mk('greenwave_basic_password', EXPORTERS_CATEGORY, '', { sensitive: true, ...GREENWAVE_SECTION }),
  mk('greenwave_sso_audience', EXPORTERS_CATEGORY, '', GREENWAVE_SECTION),
  mk('greenwave_verify_ssl', EXPORTERS_CATEGORY, 'true', { type: 'boolean', ...GREENWAVE_SECTION }),
  // Unset is the real default (None ⇒ enablement follows the auth mode).
  // 'false' is an EXPLICIT disable, which must not be the baseline here.
  mk('enable_greenwave', EXPORTERS_CATEGORY, '', { type: 'boolean', ...GREENWAVE_SECTION }),
  mk('reportportal_url', EXPORTERS_CATEGORY, 'https://rp.example.com', REPORT_PORTAL_SECTION),
  mk('prow_url', 'CI Sources', 'https://prow.example.com', { section: 'prow', section_label: 'Prow', section_collapsible: true }),
  mk('admin_key', 'Auth & Security', 'key', { sensitive: true }),
  mk('vapid_public_key', 'Notifications', 'vk'),
].map(s =>
  JIRA_MODES[s.key]
    ? { ...s, visible_when: { key: 'jira_auth_mode', in: JIRA_MODES[s.key] } }
    : GREENWAVE_MODES[s.key]
      ? { ...s, visible_when: { key: 'greenwave_auth_mode', in: GREENWAVE_MODES[s.key] } }
      : s,
)

const get = vi.mocked(api.get)
const getBlob = vi.mocked(api.getBlob)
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

const greenwaveAuthSelect = () => singlePicker('Greenwave auth method')
const chooseGreenwaveMethod = (label: string) => pickSingle('Greenwave auth method', label)

/** Open a searchable multi-select (it opens on click, like a real click). */
function openPicker(envVar: string) {
  fireEvent.click(screen.getByRole('combobox', { name: `Add ${envVar}` }))
}

const searchBox = (envVar: string) =>
  screen.getByRole('combobox', { name: `Search ${envVar}` })

const optionNames = () =>
  screen.getAllByRole('option').map((option) => option.textContent)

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

/** Settings list mock that also answers reveal_key calls from the given map. */
function mockRevealGet(opts: { revealed?: Record<string, string>; base?: TestSetting[] } = {}) {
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

// ---------------------------------------------------------------------------
// Tabs, search & URL state
// ---------------------------------------------------------------------------

describe('ServerSettingsPage tabs, search & URL state', () => {
  it('renders categories as tabs, switches content and persists the active tab', async () => {
    // (The full 13-tab strip and its order is asserted against the backend
    // taxonomy in the shipped-tab test below.)
    renderPage()
    await waitForRow('public_base_url')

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

    const highlighted = await waitFor(() => {
      const found = row('admin_key')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    expect(highlighted.className).toContain('bg-signal-blue/10')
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
    const highlighted = await waitFor(() => {
      const found = row('admin_key')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    expect(highlighted.className).toContain('bg-signal-blue/10')
    expect(scrollIntoView).toHaveBeenCalled()
    expect(screen.queryByText('Search results')).toBeNull()
  })

  it('switches to a flat search results view and matches every whitespace-separated word of the query', async () => {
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
    await waitFor(() => {
      expect(screen.queryByRole('tab')).toBeNull() // flat search view replaces the tabs
      expect(screen.getByText('Search results')).toBeInTheDocument()
    })
    expect(shown('audit_retention_days')).toBe(true)
    expect(shown('jenkins_url')).toBe(false)

    // Tokens from the key and the description match together too.
    fireEvent.change(search, { target: { value: 'retention days' } })
    await waitFor(() => expect(shown('audit_retention_days')).toBe(true))

    // 'data' appears in no searchable field of this setting, so AND semantics
    // must keep it out — this is the documented behaviour, not a miss.
    fireEvent.change(search, { target: { value: 'data retention' } })
    expect(await screen.findByText('No settings match your search.')).toBeInTheDocument()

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

  it('preserves ?tab= and localStorage when ?highlight= jumps tabs, clears ?search=, and lets manual clicks leave the highlighted tab', async () => {
    localStorage.setItem('rootcoz_settings_tab', 'Jira')
    const { router } = renderRouted('/admin/settings?tab=Jira&search=jenkins_url&highlight=admin_key')

    const highlighted = await waitFor(() => {
      const found = row('admin_key')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    expect(highlighted.className).toContain('bg-signal-blue/10')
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
})

// ---------------------------------------------------------------------------
// Connection tests
// ---------------------------------------------------------------------------

describe('ServerSettingsPage test connection buttons', () => {
  it('renders test buttons for the category-level integrations and the CI Sources and Results exporters sections, and none on plain setting tabs', async () => {
    renderPage()
    await waitForRow('public_base_url')

    fireEvent.click(screen.getByRole('tab', { name: 'Jira' }))
    const jiraBtn = await screen.findByRole('button', { name: 'Test connection (Jira)' })
    expect(jiraBtn).toBeInTheDocument()
    expect(jiraBtn).toHaveTextContent('Test connection')
    // WCAG 2.5.3 Label in Name: accessible name must begin with the visible label verbatim
    expect(jiraBtn.getAttribute('aria-label')).toMatch(/^Test connection\b/)

    // Git providers renders collapsible sections with section-scoped test buttons
    fireEvent.click(screen.getByRole('tab', { name: GIT_PROVIDERS_CATEGORY }))
    await waitForSection('git_github')
    for (const [integration, secId, label] of [
      ['github', 'git_github', 'GitHub'],
      ['gitlab', 'git_gitlab', 'GitLab'],
    ] as const) {
      const btn = screen.getByRole('button', { name: `Test connection (${label})` })
      expect(btn).toHaveTextContent('Test connection')
      expect(btn.getAttribute('aria-label')).toMatch(/^Test connection\b/)
      expect(section(secId)!).toContainElement(btn)
      fireEvent.click(btn)
      await waitFor(() => expect(testIntegration).toHaveBeenLastCalledWith(integration))
      expect(await within(section(secId)!).findByRole('status')).toHaveTextContent('Connection successful')
    }

    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')
    // Uniquely addressable by accessible name without scoping to a section container
    const jenkinsBtn = screen.getByRole('button', { name: 'Test connection (Jenkins)' })
    const prowBtn = screen.getByRole('button', { name: 'Test connection (Prow)' })
    expect(jenkinsBtn.getAttribute('aria-label')).toMatch(/^Test connection\b/)
    expect(prowBtn.getAttribute('aria-label')).toMatch(/^Test connection\b/)
    expect(section('jenkins')!).toContainElement(jenkinsBtn)
    expect(section('prow')!).toContainElement(prowBtn)

    // The three exporters each own a test button inside their (collapsed)
    // section header, and each calls its own integration.
    fireEvent.click(screen.getByRole('tab', { name: 'Results exporters' }))
    await waitForSection('datadog')
    for (const [integration, secId, label] of [
      ['datadog', 'datadog', 'Datadog'],
      ['greenwave', 'greenwave', 'Greenwave'],
      ['reportportal', 'reportportal', 'Report Portal'],
    ] as const) {
      const btn = screen.getByRole('button', { name: `Test connection (${label})` })
      expect(btn.getAttribute('aria-label')).toMatch(/^Test connection\b/)
      expect(section(secId)!).toContainElement(btn)
      fireEvent.click(btn)
      await waitFor(() => expect(testIntegration).toHaveBeenLastCalledWith(integration))
      // The banner lands inside the section that was tested.
      await within(section(secId)!).findByRole('status')
    }

    for (const tab of ['Server', 'Dashboard', 'AI & Workflows', 'Auth & Security', 'Notifications']) {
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
    expect(jenkinsBtn).toHaveAccessibleName('Testing… (Jenkins)')
    expect(prowBtn).toBeDisabled()
    expect(prowBtn).toHaveAccessibleName('Testing… (Prow)')

    // Order 1: Prow resolves first → Prow banner renders, Jenkins keeps spinning
    await act(async () => {
      resolvers.prow.shift()!({ ok: false, message: 'Prow timeout' })
    })
    expect(within(section('prow')!).getByRole('status')).toHaveTextContent('Prow timeout')
    expect(prowBtn).toBeEnabled()
    expect(jenkinsBtn).toBeDisabled()

    // Jenkins resolves second → BOTH banners are visible simultaneously
    await act(async () => {
      resolvers.jenkins.shift()!({ ok: true, message: 'Jenkins healthy' })
    })
    expect(within(section('jenkins')!).getByRole('status')).toHaveTextContent('Jenkins healthy')
    expect(within(section('prow')!).getByRole('status')).toHaveTextContent('Prow timeout')
    expect(jenkinsBtn).toBeEnabled()

    // Order 2: Re-run both concurrently, Jenkins resolves first then Prow.
    // Retesting Jenkins clears only Jenkins's banner, leaving Prow's result intact.
    fireEvent.click(jenkinsBtn)
    expect(within(section('jenkins')!).queryByRole('status')).toBeNull()
    expect(within(section('prow')!).getByRole('status')).toHaveTextContent('Prow timeout')

    fireEvent.click(prowBtn)
    expect(jenkinsBtn).toBeDisabled()
    expect(prowBtn).toBeDisabled()

    await act(async () => {
      resolvers.jenkins.shift()!({ ok: true, message: 'Jenkins second pass' })
    })
    expect(within(section('jenkins')!).getByRole('status')).toHaveTextContent('Jenkins second pass')
    expect(jenkinsBtn).toBeEnabled()
    expect(prowBtn).toBeDisabled()

    await act(async () => {
      resolvers.prow.shift()!({ ok: true, message: 'Prow recovered' })
    })
    expect(within(section('jenkins')!).getByRole('status')).toHaveTextContent('Jenkins second pass')
    expect(within(section('prow')!).getByRole('status')).toHaveTextContent('Prow recovered')
    expect(prowBtn).toBeEnabled()
  })
})

// ---------------------------------------------------------------------------
// Jira auth — one unified describe: method selection, field visibility by
// mode, switching flows, auto-tests, verification and race safety
// ---------------------------------------------------------------------------

describe('ServerSettingsPage Jira auth', () => {
  // The six settings every mode shows; jira_auth_mode itself is the card's
  // selector, so it has no row of its own (E2E-F33).
  const ALWAYS_VISIBLE = ['enable_jira', 'enable_jira_issues', 'jira_project_key', 'jira_site_url', 'jira_max_results']
  const CONDITIONAL = Object.keys(JIRA_MODES)
  // The table from the issue, per mode — the page derives it from `visible_when`.
  const MODE_FIELDS: Record<string, string[]> = {
    basic: ['jira_email', 'jira_api_token', 'jira_cloud_url', 'jira_cloud_ssl_verify'],
    pat: ['jira_pat', 'jira_server_url', 'jira_server_ssl_verify'],
    oauth: ['jira_oauth_client_secret', 'atlassian_oauth_client_id', 'atlassian_oauth_cloud_id', 'jira_oauth_ssl_verify'],
    atst: ['jira_atst_token', 'atlassian_oauth_cloud_id', 'jira_oauth_ssl_verify'],
  }
  const MODE_LABELS: Record<string, string> = {
    basic: 'Email + API token',
    pat: 'PAT (Bearer)',
    oauth: 'Atlassian OAuth (client secret / cloud ID)',
    atst: 'Atlassian service account token (ATST, Bearer)',
  }

  async function openJiraTab() {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Jira' }))
    await waitForRow('jira_project_key')
  }

  it.each(Object.entries(MODE_FIELDS))(
    'shows only the %s fields plus the always-visible ones when it is the selected method',
    async (mode: string, fields: string[]) => {
      mockJiraModeSettings(mode)
      await openJiraTab()

      // The persisted mode drives the selector, and the `visible_when` the API
      // ships drives which conditional fields render.
      expect(jiraAuthSelect()).toHaveTextContent(MODE_LABELS[mode])
      for (const key of fields) expect(shown(key)).toBe(true)
      for (const key of CONDITIONAL.filter((k) => !fields.includes(k))) {
        expect(shown(key)).toBe(false)
      }
      for (const key of ALWAYS_VISIBLE) expect(shown(key)).toBe(true)
      expect(within(row('enable_jira')!).getByRole('switch')).toBeInTheDocument()
      expect(within(row('enable_jira_issues')!).getByRole('switch')).toBeInTheDocument()
      expect(row('jira_auth_mode')).toBeNull()
      expect(jiraAuthSelect()).toBeInTheDocument()

      // The two Atlassian gateway methods cross-hint their shared fields
      if (mode === 'oauth' || mode === 'atst') {
        const other = mode === 'oauth' ? MODE_LABELS.atst : MODE_LABELS.oauth
        expect(screen.getAllByText(
          `Shared with the ${other} method — both target the same Atlassian gateway tenant.`,
        )).toHaveLength(2)
      }
    },
  )

  it('shows no conditional field while no mode is selected; selecting one then applies without confirmation', async () => {
    mockJiraModeSettings('')
    await openJiraTab()

    // Nothing checks a box: no method credentials render, shared rows do, and
    // the selector shows the disabled hint.
    expect(jiraAuthSelect()).toHaveTextContent('None — Jira disabled')
    expect(jiraAuthSelect()).not.toHaveTextContent('Email + API token')
    for (const key of CONDITIONAL) expect(shown(key)).toBe(false)
    for (const key of ALWAYS_VISIBLE) expect(shown(key)).toBe(true)

    chooseJiraMethod('Atlassian OAuth (client secret / cloud ID)')
    expect(screen.queryByRole('alertdialog')).toBeNull()

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'oauth' } }),
    )
    await waitFor(() => expect(jiraAuthSelect()).toHaveTextContent('Atlassian OAuth (client secret / cloud ID)'))
    expect(shown('jira_oauth_client_secret')).toBe(true)
    expect(shown('atlassian_oauth_cloud_id')).toBe(true)
    expect(screen.getByRole('switch', { name: 'Toggle JIRA_OAUTH_SSL_VERIFY' })).toBeInTheDocument()
    expect(shown('jira_pat')).toBe(false)
    expect(shown('jira_email')).toBe(false)
    // Non-shared rows (e.g. the oauth client secret) do not carry the shared hint
    expect(row('jira_oauth_client_secret')).not.toHaveTextContent(/Shared with the/)
  })

  it('derives the read-only oauth API URL row from the cloud ID and hides it under other methods', async () => {
    const renderJira = async (mode: string, cloudId: string) => {
      get.mockImplementation(async () => {
        const settings = baseSettings()
        const modeRow = settings.find((s) => s.key === 'jira_auth_mode')!
        modeRow.value = mode
        modeRow.jira_verified_method = mode
        settings.find((s) => s.key === 'atlassian_oauth_cloud_id')!.value = cloudId
        return settings
      })
      const view = renderPage()
      fireEvent.click(await screen.findByRole('tab', { name: 'Jira' }))
      await waitForRow('jira_project_key')
      return view
    }

    const cloud = await renderJira('oauth', 'test-cloud-id-1234')
    expect(screen.getByText('JIRA_OAUTH_URL')).toBeInTheDocument()
    expect(screen.getByText('https://api.atlassian.com/ex/jira/test-cloud-id-1234')).toBeInTheDocument()
    cloud.unmount()

    const missing = await renderJira('oauth', '')
    expect(screen.getByText('JIRA_OAUTH_URL')).toBeInTheDocument()
    expect(screen.getByText(/ATLASSIAN_OAUTH_CLOUD_ID is not set/)).toBeInTheDocument()
    expect(screen.queryByText(/api\.atlassian\.com\/ex\/jira\//)).not.toBeInTheDocument()
    missing.unmount()

    const basic = await renderJira('basic', '')
    expect(screen.queryByText('JIRA_OAUTH_URL')).not.toBeInTheDocument()
    basic.unmount()
  })

  it('asks for confirmation when switching away from a verified method; cancel keeps the old one', async () => {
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

  it('confirming the switch saves the new mode, auto-runs its Jira test and shows the success state', async () => {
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
    await waitFor(() => expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)'))
    expect(shown('jira_pat')).toBe(true)
    expect(shown('jira_email')).toBe(false)
  })

  it('a failed auto-test surfaces the missing-fields error but keeps the selection', async () => {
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
    expect(banner).toHaveTextContent('requires jira_pat')
    expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)')
  })

  it('applies without confirmation when the current method was never verified — including switching to none, which runs no test', async () => {
    // basic is selected but its Test connection never passed (verified = '')
    mockJiraModeSettings('basic', '')
    await openJiraTab()

    // basic → pat: selected-but-unverified, so the switch applies silently
    chooseJiraMethod('PAT (Bearer)')
    expect(screen.queryByRole('alertdialog')).toBeNull()
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: 'pat' } }),
    )
    await waitFor(() => expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)'))

    // pat → none: also unverified, so Jira is disabled immediately with no
    // probe — disabling is not something to "test".
    const probesBefore = testIntegration.mock.calls.length
    chooseJiraMethod('None — Jira disabled')
    expect(screen.queryByRole('alertdialog')).toBeNull()
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: '' } }),
    )
    await waitFor(() => expect(jiraAuthSelect()).not.toHaveTextContent('PAT (Bearer)'))
    expect(jiraAuthSelect()).toHaveTextContent('None — Jira disabled')
    expect(shown('jira_pat')).toBe(false)
    expect(shown('jira_email')).toBe(false)
    // Method-independent rows stay visible
    expect(shown('jira_project_key')).toBe(true)
    expect(testIntegration.mock.calls.length).toBe(probesBefore)
  })

  it('asks for confirmation before disabling a verified method; cancel keeps it, confirm disables Jira', async () => {
    mockJiraModeSettings('basic') // basic selected and test-verified
    await openJiraTab()

    chooseJiraMethod('None — Jira disabled')
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog).toHaveTextContent(/disables Jira until another method is selected/)
    expect(put).not.toHaveBeenCalled()

    // Cancel keeps the method selected
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    expect(put).not.toHaveBeenCalled()
    expect(jiraAuthSelect()).toHaveTextContent('Email + API token')

    // Confirming disables Jira
    chooseJiraMethod('None — Jira disabled')
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Disable' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { jira_auth_mode: '' } }),
    )
    await waitFor(() =>
      expect(jiraAuthSelect()).not.toHaveTextContent('Email + API token'),
    )
    expect(jiraAuthSelect()).toHaveTextContent('None — Jira disabled')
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
      jira.setVerified('basic')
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
    expect(alerts.some((a) => a.textContent?.includes('requires jira_pat'))).toBe(true)
    // The failed switch is not applied
    expect(jiraAuthSelect()).toHaveTextContent('Email + API token')
    expect(jiraAuthSelect()).not.toHaveTextContent('PAT (Bearer)')
  })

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
    expect(del).not.toHaveBeenCalled()

    // Switching back proves the hidden value survived untouched (pat is not the
    // verified method here, so the switch applies without a confirmation).
    chooseJiraMethod('Email + API token')
    await waitFor(() => expect(shown('jira_email')).toBe(true))
    expect(screen.getByRole('button', { name: 'Edit JIRA_EMAIL' })).toHaveTextContent('admin@example.com')
    expect(put).toHaveBeenCalledTimes(2)
  })

  it('edits jira_auth_mode through the card selector only — label, env var, source, history and reset live in the card (E2E-F33)', async () => {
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
    expect(jiraAuthSelect()).toHaveTextContent('PAT (Bearer)')
    expect(row('jira_auth_mode')).toBeNull()
    expect(screen.queryByText(/Managed via/)).toBeNull()

    // Everything the row used to carry now lives in the card.
    expect(screen.getByText('Jira auth method')).toBeInTheDocument()
    expect(await envVarTooltip('Jira auth method')).toBe('JIRA_AUTH_MODE')
    expect(screen.getByText('db')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Show history' })).toBeInTheDocument()

    del.mockResolvedValue({} as never)
    fireEvent.click(screen.getByRole('button', { name: 'Reset Jira auth method' }))
    await waitFor(() => expect(del).toHaveBeenCalledWith('/api/admin/settings/jira_auth_mode'))
  })
})

describe('ServerSettingsPage Greenwave auth mode selection', () => {
  // Settings whose greenwave_auth_mode value updates on save, so the
  // refetched state reflects what the UI persisted.
  function mockGreenwaveModeSettings(mode: string) {
    let current = mode
    get.mockImplementation(async () => {
      const settings = baseSettings()
      settings.find((s) => s.key === 'greenwave_auth_mode')!.value = current
      return settings
    })
    put.mockImplementation(async (_url: string, body?: unknown) => {
      const settings = (body as { settings?: Record<string, string> })?.settings ?? {}
      if (settings.greenwave_auth_mode !== undefined) current = settings.greenwave_auth_mode
      return {}
    })
  }

  async function openGreenwaveTab() {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Results exporters' }))
    fireEvent.click(await screen.findByRole('button', { name: /^Greenwave/ }))
    await waitForRow('greenwave_url')
  }

  it('mode state reflects the persisted greenwave_auth_mode value and shows only that mode\'s fields', async () => {
    mockGreenwaveModeSettings('oidc')
    await openGreenwaveTab()

    expect(greenwaveAuthSelect()).toHaveTextContent('OIDC (client credentials)')

    // oidc's three fields render
    expect(shown('greenwave_oidc_token_url')).toBe(true)
    expect(shown('greenwave_oidc_client_id')).toBe(true)
    expect(shown('greenwave_oidc_client_secret')).toBe(true)

    // Other modes' fields are hidden
    expect(shown('greenwave_api_token')).toBe(false)
    expect(shown('greenwave_keytab_path')).toBe(false)
    expect(shown('greenwave_client_cert')).toBe(false)
    expect(shown('greenwave_basic_user')).toBe(false)

    // Mode-independent settings stay visible regardless of mode — including
    // the CA bundle, so a custom internal CA works in every auth mode.
    expect(shown('greenwave_url')).toBe(true)
    expect(shown('greenwave_ca_bundle')).toBe(true)
    expect(screen.getByRole('switch', { name: 'Toggle GREENWAVE_VERIFY_SSL' })).toBeInTheDocument()
    expect(screen.getByRole('switch', { name: 'Toggle ENABLE_GREENWAVE' })).toBeInTheDocument()
    expect(screen.queryByText('Import defaults from Greenwave')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Fetch defaults' })).toBeNull()
  })

  it('unset mode hides all credential fields and explains the exporter is disabled', async () => {
    mockGreenwaveModeSettings('')
    await openGreenwaveTab()

    expect(greenwaveAuthSelect()).toHaveTextContent('Not set — exporter disabled')
    expect(
      screen.getByText(
        'Unset disables the exporter. None is an active mode: it sends no credentials (and is the only mode that may use a loopback http:// URL).',
      ),
    ).toBeInTheDocument()

    // No mode's credential fields render
    expect(shown('greenwave_api_token')).toBe(false)
    expect(shown('greenwave_oidc_token_url')).toBe(false)
    expect(shown('greenwave_keytab_principal')).toBe(false)
    expect(shown('greenwave_client_cert')).toBe(false)
    expect(shown('greenwave_basic_password')).toBe(false)

    // Mode-independent rows stay visible
    expect(shown('greenwave_url')).toBe(true)
    expect(shown('greenwave_ca_bundle')).toBe(true)
  })

  it('switching modes saves greenwave_auth_mode and hides the previous mode\'s fields', async () => {
    mockGreenwaveModeSettings('basic')
    await openGreenwaveTab()
    expect(shown('greenwave_basic_user')).toBe(true)

    chooseGreenwaveMethod('Kerberos (keytab)')
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { greenwave_auth_mode: 'kerberos' } }),
    )
    await waitFor(() => expect(greenwaveAuthSelect()).toHaveTextContent('Kerberos (keytab)'))

    expect(shown('greenwave_keytab_path')).toBe(true)
    expect(shown('greenwave_keytab_principal')).toBe(true)
    expect(shown('greenwave_krb5_service')).toBe(true)
    // The previous mode's fields are hidden
    expect(shown('greenwave_basic_user')).toBe(false)
    expect(shown('greenwave_basic_password')).toBe(false)
  })

  it('kerberos owns greenwave_krb5_realm; other modes hide it', async () => {
    mockGreenwaveModeSettings('kerberos')
    await openGreenwaveTab()

    expect(shown('greenwave_krb5_realm')).toBe(true)

    chooseGreenwaveMethod('Bearer token')
    await waitFor(() => expect(greenwaveAuthSelect()).toHaveTextContent('Bearer token'))
    expect(shown('greenwave_krb5_realm')).toBe(false)
  })

  it('bearer owns greenwave_api_token; none and kerberos hide it', async () => {
    mockGreenwaveModeSettings('bearer')
    await openGreenwaveTab()

    expect(shown('greenwave_api_token')).toBe(true)

    chooseGreenwaveMethod('None (unauthenticated)')
    await waitFor(() => expect(greenwaveAuthSelect()).toHaveTextContent('None (unauthenticated)'))
    expect(shown('greenwave_api_token')).toBe(false)

    chooseGreenwaveMethod('Kerberos (keytab)')
    await waitFor(() => expect(greenwaveAuthSelect()).toHaveTextContent('Kerberos (keytab)'))
    expect(shown('greenwave_api_token')).toBe(false)
  })

  it('offers exactly the seven modes in the picker', async () => {
    mockGreenwaveModeSettings('')
    await openGreenwaveTab()

    fireEvent.click(greenwaveAuthSelect())
    expect(optionNames()).toEqual([
      'Bearer token',
      'OIDC (client credentials)',
      'Kerberos (keytab)',
      'mTLS (client certificate)',
      'Basic (user + password)',
      'None (unauthenticated)',
      'Red Hat SSO (user OIDC token)',
    ])
  })

  it('sso saves greenwave_auth_mode and swaps its audience field for the other modes\'', async () => {
    mockGreenwaveModeSettings('bearer')
    await openGreenwaveTab()
    expect(shown('greenwave_api_token')).toBe(true)

    chooseGreenwaveMethod('Red Hat SSO (user OIDC token)')
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { greenwave_auth_mode: 'sso' } }),
    )
    await waitFor(() => expect(greenwaveAuthSelect()).toHaveTextContent('Red Hat SSO (user OIDC token)'))

    expect(shown('greenwave_sso_audience')).toBe(true)
    // Every other mode's credential fields are hidden
    expect(shown('greenwave_api_token')).toBe(false)
    expect(shown('greenwave_oidc_client_secret')).toBe(false)
    expect(shown('greenwave_keytab_path')).toBe(false)
    expect(shown('greenwave_client_cert')).toBe(false)
    expect(shown('greenwave_basic_password')).toBe(false)
    // The CA bundle belongs to no mode, so it survives every switch
    expect(shown('greenwave_ca_bundle')).toBe(true)

    chooseGreenwaveMethod('Bearer token')
    await waitFor(() => expect(greenwaveAuthSelect()).toHaveTextContent('Bearer token'))
    expect(shown('greenwave_sso_audience')).toBe(false)
    expect(shown('greenwave_api_token')).toBe(true)
  })

  it('auto-runs the Greenwave test after switching to a real mode, never for none', async () => {
    mockGreenwaveModeSettings('')
    testIntegration.mockResolvedValue({ ok: true, message: 'Greenwave connection verified' } as never)
    await openGreenwaveTab()

    chooseGreenwaveMethod('None (unauthenticated)')
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { greenwave_auth_mode: 'none' } }),
    )
    await waitFor(() => expect(greenwaveAuthSelect()).toHaveTextContent('None (unauthenticated)'))
    expect(testIntegration).not.toHaveBeenCalled()

    chooseGreenwaveMethod('Bearer token')
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', { settings: { greenwave_auth_mode: 'bearer' } }),
    )
    await waitFor(() => expect(testIntegration).toHaveBeenCalledWith('greenwave'))
    const banner = await screen.findByRole('status')
    expect(banner).toHaveTextContent('Connection successful')
    expect(greenwaveAuthSelect()).toHaveTextContent('Bearer token')
    expect(shown('greenwave_api_token')).toBe(true)
  })

  it('does not auto-test a mode switch while the exporter is disabled', async () => {
    mockGreenwaveModeSettings('')
    // enable_greenwave is explicitly false: the server excludes the exporter
    // from every push, so a green connection test would be actively
    // misleading. The manual button still tests on demand.
    get.mockImplementation(async () => {
      const settings = baseSettings()
      settings.find((s) => s.key === 'greenwave_auth_mode')!.value = ''
      settings.find((s) => s.key === 'enable_greenwave')!.value = 'false'
      return settings
    })
    await openGreenwaveTab()

    chooseGreenwaveMethod('Bearer token')
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { greenwave_auth_mode: 'bearer' },
      }),
    )
    expect(testIntegration).not.toHaveBeenCalled()
  })

  it('renders Enable Greenwave above Greenwave auth method in DOM order', async () => {
    mockGreenwaveModeSettings('bearer')
    await openGreenwaveTab()

    const enableEl = screen.getByText(/enable greenwave/i)
    const authEl = greenwaveAuthSelect()
    const urlEl = row('greenwave_url')!

    expect(
      enableEl.compareDocumentPosition(authEl) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
    expect(
      authEl.compareDocumentPosition(urlEl) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
  })
})

// ---------------------------------------------------------------------------
// Secrets & reveal cache — security invariants, never pruned:
// cache cleared on save/reset/import, late reveals dropped, unrevealed
// configured secrets never seeded with the mask
// ---------------------------------------------------------------------------

describe('ServerSettingsPage secrets & reveal cache', () => {
  // The marker is the key of a row that only that tab renders (the env var is
  // a tooltip now, E2E-F27).
  async function openTab(name: string, markerKey: string, sectionToExpand?: [string, string]) {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name }))
    if (sectionToExpand) await expandSection(sectionToExpand[0], sectionToExpand[1])
    await waitForRow(markerKey)
  }

  it('clears the cached reveal on save — row shows the fresh value without a remount, and a new reveal shows the new value', async () => {
    const revealed = mockRevealGet({ revealed: { jenkins_password: 'decrypted-old' } }) // pragma: allowlist secret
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
    mockRevealGet({ revealed: { jenkins_password: 'decrypted-old' }, base: settings }) // pragma: allowlist secret
    await openTab('CI Sources', 'jenkins_password', ['jenkins', 'Jenkins'])

    fireEvent.click(screen.getByRole('button', { name: 'Reveal value' }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }).textContent).toBe('decrypted-old'),
    )

    // Reset via the editor (the reset affordance lives in edit mode)
    fireEvent.click(screen.getByRole('button', { name: 'Edit JENKINS_PASSWORD' }))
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
    mockRevealGet({ revealed: { jira_api_token: 'decrypted-jira' }, base }) // pragma: allowlist secret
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

  // E2E-F31 — an empty secret must not pretend to hold a value.
  describe('empty secret (#379)', () => {
    const SECRET = 'https://hooks.example.com/services/secret' // pragma: allowlist secret
    const editSlack = () => screen.getByRole('button', { name: 'Edit SLACK_WEBHOOK_URL' })

    async function slackRow() {
      fireEvent.click(await screen.findByRole('tab', { name: 'Notifications' }))
      return waitFor(() => {
        const element = row('slack_webhook_url')
        expect(element).not.toBeNull()
        return element as HTMLElement
      })
    }

    it('renders nothing stored as empty (no dots, no reveal) and a stored value masked with a working reveal', async () => {
      get.mockResolvedValue([
        mk('slack_webhook_url', 'Notifications', '', { sensitive: true, is_set: false }),
      ] as never)
      const first = renderPage()

      const slack = await slackRow()
      expect(editSlack()).toHaveTextContent('(empty)')
      expect(within(slack).queryByRole('button', { name: 'Reveal value' })).toBeNull()
      expect(slack).not.toHaveTextContent('••••••••')
      first.unmount()

      // A stored secret shows dots plus a reveal that fetches the plaintext
      const stored = [mk('slack_webhook_url', 'Notifications', '••••••••', { sensitive: true, is_set: true })]
      get.mockImplementation(async (url: unknown) => {
        if (typeof url === 'string' && url.includes('reveal_key=')) {
          return [mk('slack_webhook_url', 'Notifications', SECRET, { sensitive: true, is_set: true })] as never
        }
        return stored as never
      })
      renderPage()

      const masked = await slackRow()
      expect(editSlack().textContent).toBe('••••••••')
      fireEvent.click(within(masked).getByRole('button', { name: 'Reveal value' }))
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
      del.mockImplementation(async () => {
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
      await waitFor(() => expect(del).toHaveBeenCalledWith('/api/admin/settings/slack_webhook_url'))
      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
      await waitFor(() => expect(editSlack().textContent).toBe('(empty)'))
      expect(screen.queryByRole('button', { name: 'Reveal value' })).toBeNull()
    })
  })

  // #585 Qodo finding 15 — the editor of an unrevealed configured secret must
  // start empty: submitting the mask verbatim would overwrite the real secret.
  describe('editing a configured unrevealed SSO client secret', () => {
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
      fireEvent.click(await screen.findByRole('button', { name: /Google/ }))
      await waitForRow('sso_google_client_secret')
    }

    it('starts with an empty input (not the mask), blocks Save/Enter without a replacement, then submits the new value once typed', async () => {
      await openSsoTab()

      fireEvent.click(within(row('sso_google_client_secret')!).getByRole('button', { name: 'Edit SSO_GOOGLE_CLIENT_SECRET' }))

      // The editor input must be empty — never the server's masked value
      const input = screen.getByLabelText('Edit SSO_GOOGLE_CLIENT_SECRET') as HTMLInputElement
      expect(input.value).toBe('')
      expect(input.placeholder).toBe('Enter new value to replace')

      // Save stays disabled while empty, and Enter fires no PUT
      expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
      fireEvent.keyDown(input, { key: 'Enter' })
      expect(put).not.toHaveBeenCalled()

      // Once a replacement is typed the save is enabled and submits it
      fireEvent.change(input, { target: { value: 'new-secret-value' } })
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
      fireEvent.click(await screen.findByRole('button', { name: /Google/ }))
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
      expect(screen.getByRole('button', { name: 'Save' })).not.toBeDisabled()
    })
  })
})

// ---------------------------------------------------------------------------
// Active server providers & AI defaults
// ---------------------------------------------------------------------------

describe('ServerSettingsPage active server providers & AI defaults', () => {
  async function openAnalysisTab() {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'AI & Workflows' }))
    await expandSection('server_providers', 'Server providers')
    await waitForRow('active_server_providers')
  }

  function restricted(value: string, extra: Partial<TestSetting> = {}): TestSetting[] {
    const settings = baseSettings()
    Object.assign(settings.find((s) => s.key === 'active_server_providers')!, { value, ...extra })
    return settings
  }

  const renderCases: Array<{ name: string; value: string; checked: string[]; options?: string[] }> = [
    { name: 'renders every provider checkbox checked for an empty value (all active)', value: '', checked: ['gemini', 'openai', 'vertex-claude'] },
    { name: 'renders the stored restriction as the checked subset', value: 'gemini,vertex-claude', checked: ['gemini', 'vertex-claude'] },
    { name: 'matches saved provider IDs case-insensitively', value: 'Gemini,OpenAI', checked: ['gemini', 'openai'] },
    { name: 'renders no checkbox for an undiscovered stored id', value: 'gemini,vertex-claude', checked: ['gemini'], options: ['gemini', 'openai'] },
    { name: 'names the next step when no server provider is configured at all', value: '', checked: [], options: [] },
  ]

  it.each(renderCases)('$name', async ({ value, checked, options }) => {
    get.mockResolvedValue(restricted(value, options ? { options } : {}) as never)
    await openAnalysisTab()

    for (const provider of ['gemini', 'openai', 'vertex-claude']) {
      const box = screen.queryByRole('checkbox', { name: provider })
      if (checked.includes(provider)) expect(box).toBeChecked()
      else if (box) expect(box).not.toBeChecked()
    }
    // A restricted options list means no checkbox exists for undiscovered ids
    if (options) {
      for (const provider of ['gemini', 'openai', 'vertex-claude']) {
        const box = screen.queryByRole('checkbox', { name: provider })
        if (options.includes(provider)) expect(box).not.toBeNull()
        else expect(box).toBeNull()
      }
    }

    if (options && options.length === 0) {
      // Empty options + empty value means nothing is configured — not a failed
      // discovery, so the "unavailable" warning must stay away.
      expect(screen.getByText(/No server providers configured/)).toBeInTheDocument()
      expect(screen.getByText(/add a key under Server providers/)).toBeInTheDocument()
      expect(screen.queryByText(/Provider discovery is currently unavailable/)).not.toBeInTheDocument()
      expect(screen.queryByText(/Restricted to:/)).not.toBeInTheDocument()
      expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
    } else {
      expect(screen.queryByRole('button', { name: 'Configure providers' })).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument()
    }
  })

  const saveCases: Array<{
    name: string
    value: string
    options?: string[]
    toggle: string[]
    payload: string
    warn?: boolean
  }> = [
    { name: 'Save persists the checked ids when some providers are unchecked', value: '', toggle: ['openai'], payload: 'gemini,vertex-claude' },
    { name: 'checking every visible provider saves all-active even when discovery omits a stored id (#380)', value: 'gemini,vertex-claude', options: ['gemini', 'openai'], toggle: ['openai'], payload: '' },
    { name: 'Save persists an empty value when everything ends up checked (all active)', value: 'gemini', toggle: ['openai', 'vertex-claude'], payload: '' },
    // Saved value must stay "all active": appending the undiscovered id first
    // would turn it into a one-provider allowlist disabling the visible ones.
    { name: 'unchecking every visible provider saves the empty value even with an undiscovered stored id (#380)', value: 'gemini,vertex-claude', options: ['gemini', 'openai'], toggle: ['gemini'], payload: '', warn: true },
    // A real subset is the only case where undiscovered stored ids ride along:
    // dropping them would silently narrow the restriction.
    { name: 'saves the visible subset plus undiscovered stored ids (#380)', value: 'gemini,vertex-claude', options: ['gemini', 'openai'], toggle: ['openai', 'gemini'], payload: 'openai,vertex-claude' },
    { name: 'unchecking everything saves the empty value (empty = all, never "none")', value: '', toggle: ['gemini', 'openai', 'vertex-claude'], payload: '', warn: true },
  ]

  it.each(saveCases)('$name', async ({ value, options, toggle, payload, warn }) => {
    get.mockResolvedValue(restricted(value, options ? { options } : {}) as never)
    await openAnalysisTab()

    for (const provider of toggle) fireEvent.click(screen.getByRole('checkbox', { name: provider }))
    if (warn) {
      expect(screen.getByText(/No providers selected — saving this activates ALL server providers/)).toBeInTheDocument()
    }
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { active_server_providers: payload },
      }),
    )
    // The draft is consumed by the save: no Save left for the same selection
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument())
  })

  it('toggling changes only the draft: no save fires before Save, Cancel restores, toggle-back clears the dirty state, and case-insensitive stored ids save canonically', async () => {
    get.mockResolvedValue(restricted('Gemini,OpenAI') as never)
    const first = renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'AI & Workflows' }))
    await expandSection('server_providers', 'Server providers')
    await waitForRow('active_server_providers')
    expect(screen.getByRole('checkbox', { name: 'vertex-claude' })).not.toBeChecked()

    // Toggle to a draft: Save/Cancel appear, nothing is persisted yet
    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    expect(screen.getByRole('checkbox', { name: 'openai' })).not.toBeChecked()
    expect(screen.getByRole('button', { name: 'Save' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeInTheDocument()
    expect(put).not.toHaveBeenCalled()

    // Toggling back to the stored selection clears the dirty state
    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument()

    // Save persists canonical spellings for case-insensitively matched ids
    fireEvent.click(screen.getByRole('checkbox', { name: 'openai' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { active_server_providers: 'gemini' },
      }),
    )

    // Cancel on a fresh draft restores the stored value and fires no save
    first.unmount()
    const second = renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'AI & Workflows' }))
    await expandSection('server_providers', 'Server providers')
    await waitForRow('active_server_providers')
    fireEvent.click(screen.getByRole('checkbox', { name: 'gemini' }))
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.getByRole('checkbox', { name: 'gemini' })).toBeChecked()
    expect(screen.queryByRole('button', { name: 'Save' })).not.toBeInTheDocument()
    expect(put).toHaveBeenCalledTimes(1)
    second.unmount()
  })

  it('drops the unsaved draft when the stored value is reset, so Save cannot restore it', async () => {
    const settings = restricted('gemini', { source: 'db' })
    let reset = false
    get.mockImplementation(async () => (reset ? baseSettings() : settings))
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
    for (const provider of ['gemini', 'openai', 'vertex-claude']) {
      expect(screen.getByRole('checkbox', { name: provider })).toBeChecked()
    }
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
    expect(screen.getByText('Modified by admin')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Show history' })).toBeInTheDocument()

    del.mockResolvedValue({} as never)
    fireEvent.click(screen.getByRole('button', { name: 'Reset' }))
    await waitFor(() =>
      expect(del).toHaveBeenCalledWith('/api/admin/settings/active_server_providers'),
    )
    // Silent refetch after reset
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2))
  })

  it('renders the server providers card only when the Server providers sub-section is expanded, and nowhere else', async () => {
    get.mockResolvedValue(baseSettings() as never)
    renderPage()
    await waitForRow('public_base_url')
    expect(screen.queryByTestId('server-providers-card')).toBeNull()

    fireEvent.click(screen.getByRole('tab', { name: 'AI & Workflows' }))
    await waitForSection('server_providers')
    // Collapsed by default: ServerProvidersCard is hidden until Server providers is expanded.
    expect(screen.queryByTestId('server-providers-card')).toBeNull()

    // Expanding another sub-section in AI & Workflows must not show the card.
    await expandSection('analysis', 'Analysis')
    await waitForRow('ai_provider')
    expect(screen.queryByTestId('server-providers-card')).toBeNull()

    // Expanding Server providers renders the card inside that sub-section.
    await expandSection('server_providers', 'Server providers')
    expect(within(section('server_providers')!).getByTestId('server-providers-card')).toBeInTheDocument()

    // Switching to another tab hides the card.
    fireEvent.click(screen.getByRole('tab', { name: 'CI Sources' }))
    await waitForSection('jenkins')
    expect(screen.queryByTestId('server-providers-card')).toBeNull()
  })

  it('renders Analysis, Server providers, and LLM-Assisted Fix collapsible sections in order with ServerProvidersCard inside Server providers', async () => {
    get.mockResolvedValue([
      mk('public_base_url', 'Server', 'https://rootcoz.example.com'),
      mk('ai_provider', 'AI & Workflows', 'gemini', ANALYSIS_SECTION),
      mk('ai_model', 'AI & Workflows', 'gemini-2.5-pro', ANALYSIS_SECTION),
      mk('ambient_auth_providers', 'AI & Workflows', '', {
        options: null,
        options_source: 'providers',
        multiple: true,
        ...SERVER_PROVIDERS_SECTION,
      }),
      mk('active_server_providers', 'AI & Workflows', '', {
        options: ['gemini', 'openai'],
        ...SERVER_PROVIDERS_SECTION,
      }),
      mk('enable_llm_assisted_fix', 'AI & Workflows', 'false', { type: 'boolean', label: 'Enable LLM-Assisted Fix', ...LLM_FIX_SECTION }),
      mk('fix_target_repos', 'AI & Workflows', '', { label: 'Fix target repositories', ...LLM_FIX_SECTION }),
    ] as never)
    renderPage()
    await waitForRow('public_base_url')

    fireEvent.click(screen.getByRole('tab', { name: 'AI & Workflows' }))
    await waitForSection('analysis')
    await waitForSection('server_providers')
    await waitForSection('llm_assisted_fix')

    // All three collapsible sub-sections render in server declaration order.
    const sectionIds = Array.from(document.querySelectorAll('[data-setting-section]'))
      .map((el) => el.getAttribute('data-setting-section'))
    expect(sectionIds).toEqual(['analysis', 'server_providers', 'llm_assisted_fix'])

    expect(within(section('analysis')!).getByRole('button', { name: /^Analysis\b/i })).toBeInTheDocument()
    expect(within(section('server_providers')!).getByRole('button', { name: /^Server providers\b/i })).toBeInTheDocument()
    expect(within(section('llm_assisted_fix')!).getByRole('button', { name: /^LLM-Assisted Fix\b/i })).toBeInTheDocument()

    // ServerProvidersCard stays hidden while Server providers is collapsed.
    expect(screen.queryByTestId('server-providers-card')).toBeNull()

    await expandSection('analysis', 'Analysis')
    expect(shown('ai_provider')).toBe(true)
    expect(screen.queryByTestId('server-providers-card')).toBeNull()

    await expandSection('server_providers', 'Server providers')
    expect(shown('ambient_auth_providers')).toBe(true)
    expect(shown('active_server_providers')).toBe(true)
    expect(within(section('server_providers')!).getByTestId('server-providers-card')).toBeInTheDocument()

    await expandSection('llm_assisted_fix', 'LLM-Assisted Fix')
    expect(shown('enable_llm_assisted_fix')).toBe(true)
    expect(shown('fix_target_repos')).toBe(true)
  })

  it.each([
    { label: '?tab=Analysis', entry: '/admin/settings?tab=Analysis', stored: null },
    { label: 'localStorage=Analysis', entry: '/admin/settings', stored: 'Analysis' },
  ])('resolves legacy $label to AI & Workflows, auto-expands only Analysis, and stays manually collapsible', async ({ entry, stored }) => {
    get.mockResolvedValue([
      mk('public_base_url', 'Server', 'https://rootcoz.example.com'),
      mk('ai_provider', 'AI & Workflows', 'gemini', ANALYSIS_SECTION),
      mk('active_server_providers', 'AI & Workflows', '', { options: ['gemini'], ...SERVER_PROVIDERS_SECTION }),
      mk('enable_llm_assisted_fix', 'AI & Workflows', 'false', { type: 'boolean', label: 'Enable LLM-Assisted Fix', ...LLM_FIX_SECTION }),
    ] as never)
    if (stored) localStorage.setItem('rootcoz_settings_tab', stored)
    renderRouted(entry)
    await waitForRow('ai_provider')

    expect(screen.getByRole('tab', { name: 'AI & Workflows' })).toHaveAttribute('data-state', 'active')
    const analysisToggle = within(section('analysis')!).getByRole('button', { name: /^Analysis\b/i })
    const serverProvidersToggle = within(section('server_providers')!).getByRole('button', { name: /^Server providers\b/i })
    const llmFixToggle = within(section('llm_assisted_fix')!).getByRole('button', { name: /^LLM-Assisted Fix\b/i })
    expect(analysisToggle).toHaveAttribute('aria-expanded', 'true')
    expect(serverProvidersToggle).toHaveAttribute('aria-expanded', 'false')
    expect(llmFixToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('ai_provider')).toBe(true)
    expect(shown('active_server_providers')).toBe(false)
    expect(screen.queryByTestId('server-providers-card')).toBeNull()
    expect(shown('enable_llm_assisted_fix')).toBe(false)

    fireEvent.click(analysisToggle)
    expect(analysisToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('ai_provider')).toBe(false)
  })

  // #591 — the stored AI default is judged against the catalog this server actually has.
  describe('stored AI default vs provider catalog (#591)', () => {
    const modelEntry = (provider: string, entry: Record<string, unknown> | string) => ({
      id: typeof entry === 'string' ? entry : String(entry.id),
      name: typeof entry === 'string' ? entry : String(entry.id),
      provider,
      credential_sources: ['user'],
      verified: true,
      ...(typeof entry === 'string' ? {} : entry),
    })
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

    const cases: Array<{
      name: string
      setup: () => void
      provider: string
      model: string
      status?: RegExp
      noStatus?: boolean
      notStatus?: RegExp
      listedOption?: RegExp
      notListed?: string
      noWrites?: boolean
    }> = [
      {
        name: 'reports a stored default the catalog does not serve, without asking for its models',
        setup: () => { catalog = catalogServing({ enmaas: 'enmaas-model' }) },
        provider: 'removed-provider', model: 'removed-model',
        status: /the provider catalog does not offer removed-provider/,
        notListed: 'removed-provider',
        noWrites: true,
      },
      {
        name: 'says the model is the part the catalog misses when the provider is there',
        setup: () => { catalog = catalogServing({ gemini: 'gemini-2.5-pro' }) },
        provider: 'gemini', model: 'gemini-2.0-flash',
        status: /gemini is listed, but the provider catalog does not offer the model gemini-2\.0-flash/,
      },
      {
        name: 'does not call a listed model missing when only a session is refused',
        setup: () => { catalog = catalogServing({ gemini: [{ id: 'gemini-2.5-pro', session_supported: false }] }) },
        provider: 'gemini', model: 'gemini-2.5-pro',
        status: /gemini \/ gemini-2\.5-pro is listed, but the sidecar cannot open a session/i,
        notStatus: /does not offer/,
      },
      {
        name: 'stays quiet for a stored default the catalog serves',
        setup: () => { catalog = catalogServing({ gemini: 'gemini-2.5-pro' }) },
        provider: 'gemini', model: 'gemini-2.5-pro',
        noStatus: true,
        listedOption: /gemini-2\.5-pro/,
      },
      {
        name: 'blames the provider for a status-only provider entry absent from catalog',
        setup: () => {
          catalog = {
            ...catalogServing({ openai: 'gpt-5' }),
            providerStatus: { 'removed-provider': { has_api_key: true, modelListingSupported: true, model_count: 0 } },
          }
        },
        provider: 'removed-provider', model: 'removed-model',
        status: /the provider catalog does not offer removed-provider/,
        notStatus: /does not offer the model/,
      },
      {
        name: 'reports a stored default an empty catalog cannot serve',
        setup: () => { catalog = { providers: {}, providerStatus: {}, providerKeys: [], loaded: true } },
        provider: 'gemini', model: 'gemini-2.5-pro',
        status: /the provider catalog does not offer gemini/,
      },
      {
        name: 'stays quiet when the catalog request failed',
        setup: () => { catalog = { providers: {}, providerStatus: {}, providerKeys: [], loaded: false } },
        provider: 'gemini', model: 'gemini-2.5-pro',
        noStatus: true,
      },
    ]

    it.each(cases)('$name', async ({ setup, provider, model, status, noStatus, notStatus, listedOption, notListed, noWrites }) => {
      setup()
      storedDefault(provider, model)
      renderPage()
      fireEvent.click(await screen.findByRole('tab', { name: 'AI & Workflows' }))
      await expandSection('analysis', 'Analysis')
      await waitForRow('ai_provider')
      const providerRow = row('ai_provider')!

      if (noStatus) expect(within(providerRow).queryByRole('status')).toBeNull()
      if (status) expect(within(providerRow).getByRole('status')).toHaveTextContent(status)
      if (notStatus) expect(within(providerRow).getByRole('status')).not.toHaveTextContent(notStatus)
      // No per-provider model listing request for a provider the catalog does not offer.
      if (notListed) expect(get).not.toHaveBeenCalledWith(`/api/ai-models?provider=${notListed}`)
      if (listedOption) {
        fireEvent.click(within(row('ai_model')!).getByRole('button', { name: 'Configure model' }))
        fireEvent.focus(within(row('ai_model')!).getByRole('combobox'))
        expect(screen.getByRole('option', { name: listedOption })).toBeInTheDocument()
      }
      // The stored default is displayed, never cleared or rewritten by rendering.
      if (noWrites) {
        expect(put).not.toHaveBeenCalled()
        expect(persistSetting).not.toHaveBeenCalled()
        expect(del).not.toHaveBeenCalled()
      }
    })
  })
})

// ---------------------------------------------------------------------------
// Enumerated setting pickers (#379): every enumerated setting is a searchable
// picker; runtime-choice fetches must neither block the page nor drop a value
// the list does not contain
// ---------------------------------------------------------------------------

describe('ServerSettingsPage enumerated setting pickers', () => {
  const EXPORTERS = [
    { name: 'reportportal', display_name: 'Report Portal', enabled: true },
    { name: 'elastic', display_name: 'Elastic', enabled: true },
    { name: 'slack', display_name: 'Slack', enabled: false },
  ]
  const PICKER_CATALOG = { providers: { claude: [], gemini: [], 'vertex-claude': [] } }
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
      mk('ambient_auth_providers', 'AI & Workflows', '', {
        options: null,
        options_source: 'providers',
        multiple: true,
        ...SERVER_PROVIDERS_SECTION,
      }),
      mk('allowed_users', 'Auth & Security', '', {
        options: null,
        options_source: 'users',
        multiple: true,
        allow_custom: true,
      }),
      mk('datadog_site', EXPORTERS_CATEGORY, 'datadoghq.com', {
        options: ['datadoghq.com', 'datadoghq.eu'],
        allow_custom: true,
        ...DATADOG_SECTION,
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
        return PICKER_CATALOG as never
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

  it('renders static settings as searchable pickers pre-selected with the stored value, and saves the choice', async () => {
    mockEnumSettings()
    renderPage()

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
  })

  it('offers a custom entry only when the server allows it, and Escape cancels a pick without saving', async () => {
    mockEnumSettings()
    renderPage()
    // datadog_site is a published list with allow_custom: a newly released
    // region must be typable, not only pickable from the list.
    fireEvent.click(await screen.findByRole('tab', { name: 'Results exporters' }))
    fireEvent.click(await screen.findByRole('button', { name: /^Datadog/ }))
    fireEvent.click(await screen.findByRole('combobox', { name: 'Select DATADOG_SITE' }))
    fireEvent.change(searchBox('DATADOG_SITE'), { target: { value: 'us5.datadoghq.com' } })
    fireEvent.mouseDown(screen.getByRole('option', { name: 'Add "us5.datadoghq.com"' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { datadog_site: 'us5.datadoghq.com' },
      }),
    )

    // log_level: allow_custom is the server's decision — a closed set stays closed.
    fireEvent.click(screen.getByRole('tab', { name: 'Server' }))
    fireEvent.click(await screen.findByRole('combobox', { name: 'Select LOG_LEVEL' }))
    fireEvent.change(searchBox('LOG_LEVEL'), { target: { value: 'LOUD' } })
    expect(screen.queryAllByRole('option')).toEqual([])

    // Escape cancels a single pick without saving
    fireEvent.change(searchBox('LOG_LEVEL'), { target: { value: 'error' } })
    expect(optionNames()).toEqual(['ERROR'])
    fireEvent.keyDown(searchBox('LOG_LEVEL'), { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull())
    expect(screen.getByRole('combobox', { name: 'Select LOG_LEVEL' })).toHaveTextContent('INFO')
    expect(put).not.toHaveBeenCalledWith('/api/admin/settings', { settings: { log_level: 'ERROR' } })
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

  it('shows an unconfigured exporter disabled with its hint, unpickable, and closes on Escape', async () => {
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

  it('saves provider and user-list multiselect picks, with free entry for users the server does not list', async () => {
    mockEnumSettings()
    renderPage()

    // The ambient auth multiselect is admin-owned on the AI & Workflows tab (#379)
    fireEvent.click(await screen.findByRole('tab', { name: 'AI & Workflows' }))
    await expandSection('server_providers', 'Server providers')
    await waitForRow('ambient_auth_providers')
    openPicker('AMBIENT_AUTH_PROVIDERS')
    fireEvent.change(searchBox('AMBIENT_AUTH_PROVIDERS'), { target: { value: 'cla' } })
    fireEvent.keyDown(searchBox('AMBIENT_AUTH_PROVIDERS'), { key: 'Enter' })
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { ambient_auth_providers: 'claude' },
      }),
    )
    expect(screen.getByRole('button', { name: 'Remove claude' })).toBeInTheDocument()

    // The allow-list suggests existing users; an SSO user provisioned later
    // is not in the table yet, so free entry must work.
    fireEvent.click(screen.getByRole('tab', { name: 'Auth & Security' }))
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

    fireEvent.change(search(), { target: { value: 'carol' } })
    fireEvent.mouseDown(screen.getByRole('option', { name: 'Add "carol"' }))
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { allowed_users: 'alice,carol' },
      }),
    )
    expect(screen.getByRole('button', { name: 'Remove carol' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Remove alice' })).toBeInTheDocument()
  })

  it('says the choices are loading while in flight, and falls back to a plain input when the list fails, still saving', async () => {
    // Loading: the exporters request never resolves
    const pending = enumSettings()
    get.mockImplementation(async (url: unknown) => {
      if (String(url) === '/api/exporters') return new Promise(() => {}) as never
      return pending as never
    })
    const first = renderPage()
    await waitForRow('auto_push_exporters')
    openPicker('AUTO_PUSH_EXPORTERS')
    expect(within(screen.getByRole('listbox')).getByText('Loading choices…')).toBeInTheDocument()
    first.unmount()

    // Failed: a plain input with a note, and the typed value still saves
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

  it('shows a stored value the list does not offer and lets the admin remove it', async () => {
    mockEnumSettings({
      log_level: { value: 'TRACE' },
      auto_push_exporters: { value: 'legacyplugin', source: 'db' },
    })
    renderPage()

    // Not offered by the server, but never silently dropped from the control.
    expect(await screen.findByRole('combobox', { name: 'Select LOG_LEVEL' })).toHaveTextContent('TRACE')
    const remove = await screen.findByRole('button', { name: 'Remove legacyplugin' })
    fireEvent.click(remove)
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { auto_push_exporters: '' },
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
// Labels, tooltips & visible traps (E2E-F27, #585)
// ---------------------------------------------------------------------------

describe('ServerSettingsPage labels, tooltips & visible traps', () => {
  it('titles rows with human labels and hides the env var in the label tooltip, not in row text', async () => {
    get.mockResolvedValue([
      mk('wait_for_completion', 'Server', 'true', { type: 'boolean', label: 'Wait for completion' }),
      // A server that ships a setting without an env var (no deployment default).
      mk('session_ttl_hours', 'Server', '24', { type: 'integer', env_var: '', label: 'Session lifetime' }),
    ] as never)
    renderPage()

    const settingsRow = await waitFor(() => {
      const found = row('wait_for_completion')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    // The title is the human name — the machine key is never the title, and no
    // row reserves a placeholder line whether or not it has an env var.
    expect(settingsRow.querySelector('[data-setting-title]')?.textContent).toBe('Wait for completion')
    expectNoEnvVarLine()
    expect(settingsRow.textContent).not.toContain('WAIT_FOR_COMPLETION')
    const without = row('session_ttl_hours')!
    expect(without.textContent).not.toContain('SESSION_TTL_HOURS')

    // Discoverable in the label's tooltip, monospaced and selectable (copyable).
    await userEvent.setup().hover(screen.getByText('Wait for completion'))
    const tooltip = await screen.findByRole('tooltip')
    const envVar = tooltip.querySelector('[data-setting-env-var]')
    expect(envVar?.textContent).toBe('WAIT_FOR_COMPLETION')
    expect(envVar?.className).toContain('font-mono')
    expect(envVar?.className).toContain('select-text')

    // An env-var-less row gets a description-only tooltip — no empty env-var slot.
    const descriptionOnly = await labelTooltip('Session lifetime')
    expect(descriptionOnly.querySelector('[data-setting-description]')?.textContent).toBe(
      'Description for session_ttl_hours',
    )
    expect(descriptionOnly.querySelector('[data-setting-env-var]')).toBeNull()
  })

  it('finds a row by its env var as well as by its label', async () => {
    get.mockResolvedValue([
      mk('ai_call_timeout', 'AI & Workflows', '600', { type: 'integer', label: 'AI call timeout' }),
      mk('jenkins_url', 'CI Sources', 'https://jenkins.example.com', {
        label: 'Jenkins URL',
        section: 'jenkins',
        section_label: 'Jenkins',
      }),
    ] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'AI & Workflows' }))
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

  it('serves the description from the label tooltip on hover and on keyboard focus', async () => {
    const DESCRIPTION = 'Timeout for a single Jenkins API request, in seconds. Default 30. Jenkins only.'
    get.mockResolvedValue([
      mk('jenkins_timeout', 'CI Sources', '30', {
        type: 'integer',
        label: 'Jenkins timeout',
        description: DESCRIPTION,
        section: 'jenkins',
        section_label: 'Jenkins',
      }),
    ] as never)
    renderPage()

    const settingsRow = await waitFor(() => {
      const found = row('jenkins_timeout')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    // The row collapses to title + control: no inline description paragraph.
    expect(settingsRow.textContent).not.toContain(DESCRIPTION)
    expect(settingsRow.querySelector('[data-setting-description]')).toBeNull()

    const tooltip = await labelTooltip('Jenkins timeout')
    expect(tooltip.querySelector('[data-setting-description]')?.textContent).toBe(DESCRIPTION)
    expect(tooltip.querySelector('[data-setting-env-var]')?.textContent).toBe('JENKINS_TIMEOUT')

    // Keyboard entry — no hover anywhere in this half.
    const trigger = settingsRow.querySelector('[data-setting-title]') as HTMLElement
    expect(trigger).toHaveAttribute('tabindex', '0')
    act(() => trigger.focus())
    expect(trigger).toHaveFocus()
    const focusedTooltip = await screen.findByRole('tooltip')
    expect(focusedTooltip.querySelector('[data-setting-description]')?.textContent).toBe(DESCRIPTION)
  })

  it('renders the "0 waits forever" trap beside the control, following the draft without saving', async () => {
    const TRAP = '0 means wait forever'
    const DESCRIPTION = 'Stop waiting after this many minutes and analyse what exists. 0 waits indefinitely. Jenkins only.'
    const waitSettings = (value: string): TestSetting[] => [
      mk('max_wait_minutes', 'CI Sources', value, {
        type: 'integer',
        label: 'Max wait (minutes)',
        description: DESCRIPTION,
        section: 'jenkins',
        section_label: 'Jenkins',
      }),
    ]
    const openCiSourcesTab = async () => {
      const view = renderPage()
      fireEvent.click(await screen.findByRole('tab', { name: 'CI Sources' }))
      await waitForRow('max_wait_minutes')
      return view
    }

    // A real limit shows no trap; typing a 0 into the draft shows it following the value.
    get.mockResolvedValue(waitSettings('30') as never)
    const view = await openCiSourcesTab()
    expect(row('max_wait_minutes')!.querySelector('[data-setting-trap]')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Edit MAX_WAIT_MINUTES' }))
    const input = screen.getByLabelText('Edit MAX_WAIT_MINUTES')
    fireEvent.change(input, { target: { value: '0' } })
    expect(row('max_wait_minutes')!.querySelector('[data-setting-trap]')?.textContent).toContain(TRAP)

    fireEvent.change(input, { target: { value: '5' } })
    expect(row('max_wait_minutes')!.querySelector('[data-setting-trap]')).toBeNull()
    // Nothing was written: the trap follows the draft, it does not save it.
    expect(put).not.toHaveBeenCalled()
    view.unmount()

    // A stored 0 shows the trap visibly, without hovering anything.
    get.mockResolvedValue(waitSettings('0') as never)
    await openCiSourcesTab()
    expect(row('max_wait_minutes')!.querySelector('[data-setting-trap]')?.textContent).toContain(TRAP)
    // ... and the description (which also warns) is available on the label.
    expect(
      (await labelTooltip('Max wait (minutes)')).querySelector('[data-setting-description]')?.textContent,
    ).toBe(DESCRIPTION)
  })
})

// ---------------------------------------------------------------------------
// Inline editors (E2E-F28..F30) — the two structured Analysis settings
// ---------------------------------------------------------------------------

describe('ServerSettingsPage inline editors (E2E-F28..F30)', () => {
  const structuredSettings = (
    extra: Partial<Record<'analysis_repos' | 'fix_target_repos' | 'fix_target_include_analysis_repos' | 'peer_ai_configs', string>> = {},
  ) => [
    mk('analysis_repos', 'AI & Workflows', extra.analysis_repos ?? '', { label: 'Analysis repositories' }),
    mk('fix_target_include_analysis_repos', 'AI & Workflows', extra.fix_target_include_analysis_repos ?? 'false', {
      type: 'boolean',
      label: 'Include analysis repos as fix target repos',
    }),
    mk('fix_target_repos', 'AI & Workflows', extra.fix_target_repos ?? '', { label: 'Fix target repositories' }),
    mk('peer_ai_configs', 'AI & Workflows', extra.peer_ai_configs ?? '', { label: 'Peer AI configurations' }),
    mk('peer_analysis_max_rounds', 'AI & Workflows', '3', { type: 'integer', label: 'Peer analysis max rounds' }),
  ]

  async function openAnalysisTab() {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'AI & Workflows' }))
  }

  it.each(['analysis_repos', 'fix_target_repos'] as const)(
    'shows %s editor inline: first add reveals Save/Cancel, Cancel restores, Save round-trips the payload unchanged',
    async (settingKey) => {
      get.mockResolvedValue(
        structuredSettings({ [settingKey]: 'grafana:https://github.com/acme/grafana:main' }) as never,
      )
      await openAnalysisTab()

      const repos = (await waitFor(() => row(settingKey))) as HTMLElement
      // A stored value is a clean state: inline editor, nothing to save.
      expect(within(repos).queryByRole('button', { name: /Configure repositories/i })).toBeNull()
      expect(within(repos).getByRole('button', { name: /Add Repository/i })).toBeInTheDocument()
      expect(within(repos).queryByRole('button', { name: 'Save' })).toBeNull()
      expect(within(repos).queryByRole('button', { name: 'Cancel' })).toBeNull()
      // The stored repo row renders its own Name field.
      const nameInputs = () => within(repos).queryAllByPlaceholderText('Name')
      expect(nameInputs()).toHaveLength(1)

      // First add reveals the editor controls
      fireEvent.click(within(repos).getByRole('button', { name: /Add Repository/i }))
      expect(nameInputs()).toHaveLength(2)
      expect(within(repos).getByRole('button', { name: 'Save' })).toBeInTheDocument()
      expect(within(repos).getByRole('button', { name: 'Cancel' })).toBeInTheDocument()

      // Cancel returns to the clean stored state
      fireEvent.click(within(repos).getByRole('button', { name: 'Cancel' }))
      expect(nameInputs()).toHaveLength(1)
      expect(within(repos).queryByRole('button', { name: 'Save' })).toBeNull()
      expect(within(repos).getByRole('button', { name: /Add Repository/i })).toBeInTheDocument()

      // Save posts the unchanged payload: the parser/serialiser round trip must
      // not change a byte of what the server already holds.
      fireEvent.click(within(repos).getByRole('button', { name: /Add Repository/i }))
      fireEvent.click(within(repos).getByRole('button', { name: 'Save' }))
      await waitFor(() =>
        expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
          settings: { [settingKey]: 'grafana:https://github.com/acme/grafana:main' },
        }),
      )
      await waitFor(() => expect(within(repos).queryByRole('button', { name: 'Save' })).toBeNull())
    },
  )

  it.each(['analysis_repos', 'fix_target_repos'] as const)(
    'parses JSON-array %s values into clean repo rows and round-trips cleanly on save',
    async (settingKey) => {
      get.mockResolvedValue(
        structuredSettings({
          [settingKey]: JSON.stringify([
            { name: 'grafana', url: 'https://github.com/acme/grafana', ref: 'main' },
            { name: 'backend', url: 'https://github.com/acme/backend' },
          ]),
        }) as never,
      )
      await openAnalysisTab()

      const repos = (await waitFor(() => row(settingKey))) as HTMLElement
      expect(within(repos).queryByRole('button', { name: 'Save' })).toBeNull()
      expect(within(repos).getAllByPlaceholderText('Name').map((el) => (el as HTMLInputElement).value)).toEqual([
        'grafana',
        'backend',
      ])
      expect(within(repos).getAllByPlaceholderText('URL').map((el) => (el as HTMLInputElement).value)).toEqual([
        'https://github.com/acme/grafana',
        'https://github.com/acme/backend',
      ])
      expect(within(repos).getAllByPlaceholderText('Ref').map((el) => (el as HTMLInputElement).value)).toEqual([
        'main',
        '',
      ])

      fireEvent.click(within(repos).getByRole('button', { name: /Add Repository/i }))
      fireEvent.click(within(repos).getByRole('button', { name: 'Save' }))
      await waitFor(() =>
        expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
          settings: {
            [settingKey]: 'grafana:https://github.com/acme/grafana:main,backend:https://github.com/acme/backend',
          },
        }),
      )
      await waitFor(() => expect(within(repos).queryByRole('button', { name: 'Save' })).toBeNull())
    },
  )

  it('renders fix_target_include_analysis_repos as a boolean switch right before fix_target_repos and saves toggled value', async () => {
    get.mockResolvedValue(structuredSettings({ fix_target_include_analysis_repos: 'false' }) as never)
    await openAnalysisTab()

    const toggleRow = (await waitFor(() => row('fix_target_include_analysis_repos'))) as HTMLElement
    const fixTargetReposRow = row('fix_target_repos') as HTMLElement
    expect(
      within(toggleRow).getByText('Include analysis repos as fix target repos'),
    ).toBeInTheDocument()
    expect(
      toggleRow.compareDocumentPosition(fixTargetReposRow) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy()
    const switchEl = within(toggleRow).getByRole('switch')
    expect(switchEl).toHaveAttribute('aria-checked', 'false')

    fireEvent.click(switchEl)
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { fix_target_include_analysis_repos: 'true' },
      }),
    )
  })

  it('shows the peer editor inline, Cancel restores the stored peers, and Save posts the peer configs alone (E2E-F33)', async () => {
    get.mockResolvedValue(
      structuredSettings({ peer_ai_configs: 'gemini:gemini-2.5-pro,claude:claude-4-sonnet' }) as never,
    )
    await openAnalysisTab()

    const peers = (await waitFor(() => row('peer_ai_configs'))) as HTMLElement
    expect(within(peers).queryByRole('button', { name: /Configure peers/i })).toBeNull()
    expect(within(peers).getByText('Peer 2')).toBeInTheDocument()
    expect(within(peers).queryByRole('button', { name: 'Save' })).toBeNull()

    fireEvent.click(within(peers).getByRole('button', { name: /Add peer configuration/i }))
    expect(within(peers).getByText('Peer 3')).toBeInTheDocument()
    expect(within(peers).getByRole('button', { name: 'Save' })).toBeInTheDocument()

    // Cancel drops the draft peer and restores the stored ones
    fireEvent.click(within(peers).getByRole('button', { name: 'Cancel' }))
    expect(within(peers).queryByText('Peer 3')).toBeNull()
    expect(within(peers).getByText('Peer 2')).toBeInTheDocument()
    expect(within(peers).queryByRole('button', { name: 'Save' })).toBeNull()

    // Save posts the same comma-separated shape as before the change: the
    // still-empty added peer is dropped, and the card carries only its own setting.
    fireEvent.click(within(peers).getByRole('button', { name: /Add peer configuration/i }))
    fireEvent.click(within(peers).getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenLastCalledWith('/api/admin/settings', {
        settings: { peer_ai_configs: 'gemini:gemini-2.5-pro,claude:claude-4-sonnet' },
      }),
    )
    await waitFor(() => expect(within(peers).queryByRole('button', { name: 'Save' })).toBeNull())
  })

  it('edits max rounds on its own row — one control per setting (E2E-F33)', async () => {
    get.mockResolvedValue(
      structuredSettings({ peer_ai_configs: 'gemini:gemini-2.5-pro' }) as never,
    )
    await openAnalysisTab()

    // The rounds input moved out of the peers card: the row itself is the
    // editor, like every other numeric setting.
    const rounds = (await waitFor(() => row('peer_analysis_max_rounds'))) as HTMLElement
    expect(within(rounds).getByRole('button', { name: 'Edit PEER_ANALYSIS_MAX_ROUNDS' })).toHaveTextContent('3')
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
// Transcript retention (#570) — sidecar budgets and live directory usage
// ---------------------------------------------------------------------------

describe('ServerSettingsPage transcript retention (#570)', () => {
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

  it('renders both budgets as restart rows with the 0-disables description in the tooltip', async () => {
    get.mockResolvedValue(retentionSettings() as never)
    await openRetentionTab()

    for (const [key, envVar, label] of [
      [AGE_KEY, AGE_ENV, AGE_LABEL],
      [SIZE_KEY, SIZE_ENV, SIZE_LABEL],
    ] as const) {
      const settingRow = row(key)!
      expect(within(settingRow).getByLabelText('Restart required')).toBeInTheDocument()
      // The description and env var are tooltips now, not permanent row text.
      expect(settingRow.textContent).not.toContain('0 disables')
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
    del.mockResolvedValue({} as never)
    fireEvent.click(screen.getByRole('button', { name: 'Reset to default' }))
    await waitFor(() =>
      expect(del).toHaveBeenCalledWith(`/api/admin/settings/${AGE_KEY}`),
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

  it('re-probes when the tab is reopened while an earlier probe is pending, and drops the abandoned answer', async () => {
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

  it.each([
    ['an empty transcripts directory', { available: true, transcripts_bytes: 0, transcripts_files: 0, transcripts_oldest_age_seconds: null }, '0 B · 0 files · oldest: none'],
    ['a directory the container cannot see', { available: true, transcripts_bytes: null, transcripts_files: null, transcripts_oldest_age_seconds: null }, 'not visible in this container'],
    ['a failed status probe', 'fail', 'not visible in this container'],
  ] as const)('summarizes %s without fabricating numbers', async (_name, disk, expected) => {
    mockWithDisk(disk as never)
    await openRetentionTab()
    expect(await screen.findByText(expected)).toBeInTheDocument()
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
})

// ---------------------------------------------------------------------------
// Save flows, reset gating, lockout & env-sourced persistence
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// #183 — Results exporters: one collapsible section per exporter
// ---------------------------------------------------------------------------

describe('ServerSettingsPage Results exporters sections', () => {
  const sectionButtons = () =>
    screen.getAllByRole('button', { name: /^(Datadog|Greenwave|Report Portal)/ })

  async function openExportersTab() {
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Results exporters' }))
    await waitFor(() => expect(sectionButtons()).toHaveLength(3))
  }

  it('renders the three exporters alphabetically, all collapsed by default', async () => {
    await openExportersTab()

    const labels = sectionButtons().map((b) =>
      b.textContent?.replace(/\s*\(\d+ settings?\)/, '').trim(),
    )
    expect(labels).toEqual(['Datadog', 'Greenwave', 'Report Portal'])
    for (const btn of sectionButtons()) {
      expect(btn).toHaveAttribute('aria-expanded', 'false')
      expect(within(btn).queryByText(/Configured|Partial|Not configured/)).toBeNull()
    }

    // Nothing of an exporter is rendered until its section is opened — not
    // even the Greenwave auth method card, which owns its own setting.
    for (const key of ['datadog_api_key', 'greenwave_url', 'reportportal_url']) {
      expect(shown(key)).toBe(false)
    }
    expect(screen.queryByRole('combobox', { name: /Greenwave auth method/ })).toBeNull()
  })

  it('expanding one section reveals only that exporter', async () => {
    await openExportersTab()

    fireEvent.click(sectionButtons()[0])
    expect(sectionButtons()[0]).toHaveAttribute('aria-expanded', 'true')
    expect(shown('datadog_api_key')).toBe(true)
    expect(shown('greenwave_url')).toBe(false)
    expect(shown('reportportal_url')).toBe(false)

    fireEvent.click(sectionButtons()[1])
    expect(sectionButtons()[1]).toHaveAttribute('aria-expanded', 'true')
    expect(shown('greenwave_url')).toBe(true)
    expect(greenwaveAuthSelect()).toBeInTheDocument()
    const authCard = row('greenwave_auth_mode')!
    expect(authCard.className).toContain('bg-surface-elevated')
    expect(authCard.className).not.toContain('bg-signal-blue/10')
    expect(authCard.closest('.divide-y')).toBeNull()
    expect(shown('reportportal_url')).toBe(false)
  })

  it('finds the auth mode by search even though it owns no row of its own', async () => {
    renderPage()
    await waitForRow('public_base_url')
    fireEvent.change(screen.getByLabelText('Search settings'), {
      target: { value: 'greenwave_auth_mode' },
    })

    // The mode has no row of its own, so it must open its section and render
    // its card instead of leaving an empty exporter card behind.
    const greenwave = await screen.findByRole('button', { name: /^Greenwave/ })
    expect(greenwave).toHaveAttribute('aria-expanded', 'true')
    expect(greenwaveAuthSelect()).toBeInTheDocument()
    expect(shown('greenwave_url')).toBe(false)
    expect(greenwave).toHaveTextContent('(1 setting)')
  })

  it('counts only the settings in view on the section header', async () => {
    renderPage()
    await waitForRow('public_base_url')
    fireEvent.change(screen.getByLabelText('Search settings'), {
      target: { value: 'greenwave_url' },
    })

    // The auth mode owns a card, not a row: when the search does not match it,
    // the section header must count the one row the search produced.
    const section = await screen.findByRole('button', { name: /^Greenwave/ })
    expect(shown('greenwave_url')).toBe(true)
    expect(screen.queryByRole('combobox', { name: /Greenwave auth method/ })).toBeNull()
    expect(section).toHaveTextContent('(1 setting)')
    expect(section).not.toHaveTextContent('(2 settings)')
  })

  it('keeps the section order when the search matches the auth mode plus another exporter', async () => {
    get.mockResolvedValue([
      // Only these two match 'exporter': the Greenwave auth mode (which owns no
      // row) and a Report Portal row. Greenwave is declared first, so it must
      // still render first.
      mk('greenwave_auth_mode', EXPORTERS_CATEGORY, '', {
        description: 'Exporter auth mode',
        ...GREENWAVE_SECTION,
      }),
      mk('greenwave_url', EXPORTERS_CATEGORY, 'https://greenwave.example.com', GREENWAVE_SECTION),
      mk('reportportal_url', EXPORTERS_CATEGORY, 'https://rp.example.com', {
        description: 'Exporter Report Portal URL',
        ...REPORT_PORTAL_SECTION,
      }),
    ] as never)
    renderPage()
    await screen.findByLabelText('Search settings')
    fireEvent.change(screen.getByLabelText('Search settings'), {
      target: { value: 'exporter' },
    })

    await waitFor(() => expect(sectionButtons()).toHaveLength(2))
    const labels = sectionButtons().map((b) =>
      b.textContent?.replace(/\s*\(\d+ settings?\)/, '').trim(),
    )
    expect(labels).toEqual(['Greenwave', 'Report Portal'])
  })

  it('opens, highlights, and scrolls to greenwave_auth_mode from ?highlight=', async () => {
    localStorage.setItem('rootcoz_settings_tab', 'Server')
    renderPage('/admin/settings?highlight=greenwave_auth_mode')

    const target = await waitFor(() => {
      const found = row('greenwave_auth_mode')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    expect(screen.getByRole('tab', { name: 'Results exporters' })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('button', { name: /^Greenwave/ })).toHaveAttribute('aria-expanded', 'true')
    expect(within(target).getByRole('combobox', { name: /Greenwave auth method/ })).toBeInTheDocument()
    expect(target.className).toContain('bg-signal-blue/10')
    expect(target.className).not.toContain('bg-surface-elevated')
    expect(target.closest('.divide-y')).toBeNull()
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalledWith({ block: 'center' }))
    expect(scrollIntoView.mock.contexts.at(-1)).toBe(target)
    expect(localStorage.getItem('rootcoz_settings_tab')).toBe('Server')
  })
})

describe('ServerSettingsPage save flows, reset gating & env persistence', () => {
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

  it('surfaces a warning from the save response and clears it on the next save', async () => {
    get.mockResolvedValue([
      ...baseSettings(),
      mk('sidecar_host', 'Advanced', '127.0.0.1', { restart_required: true }),
    ] as never)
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

  // E2E-F34 — lockout is a switch plus a number, not a magic threshold of 0.
  it('renders the lockout switch with the stored value; turning it off disables the threshold with the reason, keeping the draft', async () => {
    const settings = [
      mk('login_lockout_enabled', 'Auth & Security', 'true', {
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

    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('login_lockout_threshold')
    const lockoutToggle = () => screen.getByRole('switch', { name: 'Toggle LOGIN_LOCKOUT_ENABLED' })
    const thresholdEdit = () => screen.getByRole('button', { name: 'Edit LOGIN_LOCKOUT_THRESHOLD' })

    expect(lockoutToggle()).toBeChecked()
    expect(thresholdEdit()).toBeEnabled()
    expect(screen.queryByText(/Lockout is disabled/)).toBeNull()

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

  it('keeps a stored-off threshold read-only with the reason, and an absent switch leaves it editable', async () => {
    get.mockImplementation(async () => [
      mk('login_lockout_enabled', 'Auth & Security', 'false', { type: 'boolean', label: 'Enable login lockout' }),
      mk('login_lockout_threshold', 'Auth & Security', '5', { type: 'integer', label: 'Failed logins before lockout' }),
    ] as never)
    const first = renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('login_lockout_threshold')

    expect(screen.getByRole('switch', { name: 'Toggle LOGIN_LOCKOUT_ENABLED' })).not.toBeChecked()
    const thresholdEdit = screen.getByRole('button', { name: 'Edit LOGIN_LOCKOUT_THRESHOLD' })
    expect(thresholdEdit).toBeDisabled()
    expect(thresholdEdit).toHaveTextContent('5')
    expect(screen.getByText(/Lockout is disabled/)).toBeInTheDocument()
    first.unmount()

    // Older servers omit login_lockout_enabled — no switch, no lock-out gate.
    get.mockResolvedValue([
      mk('login_lockout_threshold', 'Auth & Security', '5', { type: 'integer' }),
    ] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('login_lockout_threshold')
    expect(screen.queryByRole('switch')).toBeNull()
    expect(screen.getByRole('button', { name: 'Edit LOGIN_LOCKOUT_THRESHOLD' })).toBeEnabled()
  })

  it('saves the lockout threshold as typed — 0 disables lockout, it is a real value (no clamping)', async () => {
    get.mockResolvedValue([
      mk('login_lockout_threshold', 'Auth & Security', '5', {
        type: 'integer',
        description: 'Consecutive failed logins that lock an account on this server.',
      }),
    ] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('login_lockout_threshold')
    expect(screen.getByText('Failed logins before the account locks. 0 disables lockout.')).toBeInTheDocument()

    for (const [typed, saved] of [['0', '0'], ['7', '7']] as const) {
      fireEvent.click(screen.getByRole('button', { name: 'Edit LOGIN_LOCKOUT_THRESHOLD' }))
      fireEvent.change(screen.getByLabelText('Edit LOGIN_LOCKOUT_THRESHOLD'), { target: { value: typed } })
      fireEvent.click(screen.getByRole('button', { name: 'Save' }))
      await waitFor(() =>
        expect(put).toHaveBeenCalledWith('/api/admin/settings', {
          settings: { login_lockout_threshold: saved },
        }),
      )
    }
  })

  it('renders Save to DB only on env-sourced persistable rows — never for server-only or derived settings', async () => {
    const settings = baseSettings()
    // jenkins_url from env, jenkins_user from db — only the env row gets the button
    settings.find((s) => s.key === 'jenkins_url')!.source = 'env'
    settings.find((s) => s.key === 'jenkins_user')!.source = 'db'
    settings.find((s) => s.key === 'admin_key')!.source = 'env'
    settings.push(
      mk('db_path', 'Server', '/var/lib/rootcoz/db.sqlite', { source: 'env' }),
      mk('debug', 'Server', 'true', { type: 'boolean', source: 'env' }),
      mk('sidecar_url', 'Advanced', 'http://127.0.0.1:9100', { source: 'env', persistable: false }),
      // A backend-flagged server_only setting (#663), even with persistable negotiated on
      mk('custom_bootstrap_secret', 'Server', 'val', { source: 'env', server_only: true, persistable: true }),
    )
    get.mockResolvedValue(settings as never)
    renderPage()

    fireEvent.click(await screen.findByRole('tab', { name: 'CI Sources' }))
    await expandSection('jenkins', 'Jenkins')
    await waitForRow('jenkins_url')
    expect(screen.getAllByRole('button', { name: 'Save to DB' })).toHaveLength(1)

    for (const [tab, marker] of [['Server', 'debug'], ['Advanced', 'sidecar_url'], ['Auth & Security', 'admin_key']] as const) {
      fireEvent.click(screen.getByRole('tab', { name: tab }))
      await waitForRow(marker)
      expect(screen.queryByRole('button', { name: 'Save to DB' })).not.toBeInTheDocument()
    }
  })

  it('persists the env value and refetches with the db source', async () => {
    const envSettings = () => {
      const settings = baseSettings()
      // jenkins_url from env, jenkins_user from db — only the env row gets the button
      settings.find((s) => s.key === 'jenkins_url')!.source = 'env'
      settings.find((s) => s.key === 'jenkins_user')!.source = 'db'
      return settings
    }
    get.mockResolvedValueOnce(envSettings() as never)
    const after = envSettings()
    after.find((s) => s.key === 'jenkins_url')!.source = 'db'
    get.mockResolvedValueOnce(after as never)

    renderPage()
    fireEvent.change(await screen.findByLabelText('Search settings'), { target: { value: 'jenkins_' } })
    await waitForRow('jenkins_user')

    fireEvent.click(screen.getByRole('button', { name: 'Save to DB' }))
    await waitFor(() => expect(persistSetting).toHaveBeenCalledWith('jenkins_url'))
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2))

    // Silent refetch rendered the db-sourced row: button gone, both badges now db
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Save to DB' })).toBeNull())
    expect(screen.getAllByText('db')).toHaveLength(2)
    expect(screen.queryByText('env')).toBeNull()
  })

  it('surfaces the error banner when persist fails with 400 and keeps the env source', async () => {
    const settings = baseSettings()
    settings.find((s) => s.key === 'jenkins_url')!.source = 'env'
    get.mockResolvedValue(settings as never)
    const err = new ApiError(0, '', null)
    err.status = 400
    err.body = { detail: 'jenkins_url has no environment value to persist' }
    persistSetting.mockRejectedValueOnce(err as never)

    renderPage()
    fireEvent.change(await screen.findByLabelText('Search settings'), { target: { value: 'jenkins_' } })
    await waitForRow('jenkins_user')

    fireEvent.click(screen.getByRole('button', { name: 'Save to DB' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('jenkins_url has no environment value to persist')
    // Row still shows the env source — no silent state flip
    expect(screen.getByRole('button', { name: 'Save to DB' })).toBeInTheDocument()
  })
})

// ---------------------------------------------------------------------------
// Numeric bounds validation (#723)
// ---------------------------------------------------------------------------

describe('ServerSettingsPage numeric bounds validation (#723)', () => {
  const boundRows: Array<{
    name: string
    setting: TestSetting
    attrs: Record<string, string | null>
    cases: Array<[string, string | null]>
    checkReset?: boolean
  }> = [
    {
      name: 'min-only bounds with whole-number validation and an active Reset',
      setting: mk('analysis_clone_depth', 'Repos & workspace', '3', {
        type: 'integer', min: 1, source: 'db',
      }),
      attrs: { min: '1', max: null, step: '1' },
      cases: [
        ['0', 'Must be at least 1'],
        ['-5', 'Must be at least 1'],
        ['', 'Enter a whole number'],
        ['1e3', 'Enter a whole number'],
        ['1.0', 'Enter a whole number'],
        ['1.5', 'Enter a whole number'],
        ['5', null],
      ],
      checkReset: true,
    },
    {
      name: 'combined min and max bounds',
      setting: mk('max_workspace_graph_mb', 'Repos & workspace', '1024', {
        type: 'integer', min: 16, max: 1048576,
      }),
      attrs: { min: '16', max: '1048576', step: '1' },
      cases: [
        ['15', 'Must be between 16 and 1048576'],
        ['1048577', 'Must be between 16 and 1048576'],
        ['16', null],
      ],
    },
    {
      name: 'max-only bounds without a min',
      setting: mk('upper_only_limit', 'Server', '5', { type: 'integer', max: 10 }),
      attrs: { min: null, max: '10' },
      cases: [['11', 'Must be at most 10'], ['10', null]],
    },
    {
      name: 'drops an unsafe 64-bit max while enforcing min=0',
      setting: mk('results_max_rows', 'Data & retention', '0', {
        type: 'integer', min: 0,
        // Simulates JSON.parse(9223372036854775807) rounding above MAX_SAFE_INTEGER
        max: 9223372036854776000,
      }),
      attrs: { min: '0', max: null },
      cases: [['-1', 'Must be at least 0'], ['9223372036854775807', null]],
    },
  ]

  it.each(boundRows)('$name', async ({ setting, attrs, cases, checkReset }) => {
    del.mockResolvedValue({} as never)
    get.mockResolvedValue([setting] as never)
    renderPage()
    await waitForRow(setting.key)

    fireEvent.click(
      within(row(setting.key)!).getByRole('button', { name: `Edit ${setting.env_var}` }),
    )
    const input = screen.getByLabelText(`Edit ${setting.env_var}`) as HTMLInputElement
    expect(input).toHaveAttribute('type', 'number')
    for (const [attr, expected] of Object.entries(attrs)) {
      if (expected === null) expect(input).not.toHaveAttribute(attr)
      else expect(input).toHaveAttribute(attr, expected)
    }

    const putCallsStart = put.mock.calls.length
    for (const [typed, error] of cases) {
      fireEvent.change(input, { target: { value: typed } })
      if (error) {
        expect(within(row(setting.key)!).getByRole('alert')).toHaveTextContent(error)
        expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
        // Enter must not fire a PUT while the value is invalid
        fireEvent.keyDown(input, { key: 'Enter' })
        expect(put.mock.calls.length).toBe(putCallsStart)
      } else {
        expect(within(row(setting.key)!).queryByRole('alert')).not.toBeInTheDocument()
        expect(screen.getByRole('button', { name: 'Save' })).not.toBeDisabled()
      }
    }

    if (checkReset) {
      // Reset to default stays enabled even while a numeric error blocks Save
      fireEvent.change(input, { target: { value: '0' } })
      const resetBtn = screen.getByRole('button', { name: 'Reset to default' })
      expect(resetBtn).not.toBeDisabled()
      fireEvent.click(resetBtn)
      await waitFor(() => expect(del).toHaveBeenCalledWith(`/api/admin/settings/${setting.key}`))
    }
  })

  it('enables Save and submits when a valid in-range integer is entered', async () => {
    get.mockResolvedValue([
      mk('analysis_clone_depth', 'Repos & workspace', '1', { type: 'integer', min: 1 }),
    ] as never)
    renderPage()
    await waitForRow('analysis_clone_depth')

    fireEvent.click(
      within(row('analysis_clone_depth')!).getByRole('button', { name: 'Edit ANALYSIS_CLONE_DEPTH' }),
    )
    const input = screen.getByLabelText('Edit ANALYSIS_CLONE_DEPTH')

    fireEvent.change(input, { target: { value: '0' } })
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()

    fireEvent.change(input, { target: { value: '5' } })
    expect(within(row('analysis_clone_depth')!).queryByRole('alert')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { analysis_clone_depth: '5' },
      }),
    )
  })
})

// ---------------------------------------------------------------------------
// Export & import
// ---------------------------------------------------------------------------

describe('ServerSettingsPage export and import settings', () => {
  const exportDoc = {
    version: 1,
    exported_at: '2025-01-01T00:00:00+00:00',
    settings: { jenkins_url: 'https://jenkins.example.com' },
  }

  // jsdom has no Blob URL support — stub the object-URL lifecycle.
  let downloads: ReturnType<typeof stubBlobDownloads>
  beforeEach(() => {
    downloads = stubBlobDownloads()
  })
  afterEach(() => {
    downloads.restore()
  })

  const importFile = () => {
    const input = document.querySelector('input[type="file"]')!
    fireEvent.change(input, {
      target: { files: [new File([JSON.stringify(exportDoc)], 'settings.json', { type: 'application/json' })] },
    })
    return screen.findByRole('alertdialog')
  }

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
    await waitFor(() => expect(downloads.createObjectURL).toHaveBeenCalledTimes(1))
    expect(get).toHaveBeenLastCalledWith('/api/admin/settings/export')
    expect(downloads.clickedDownloads).toEqual([
      {
        href: 'blob:mock-url',
        download: expect.stringMatching(/^rootcoz-settings-\d{4}-\d{2}-\d{2}\.json$/),
        attachedDuringClick: true,
      },
    ])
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
    await waitFor(() => expect(downloads.createObjectURL).toHaveBeenCalledTimes(1))
    expect(get).toHaveBeenLastCalledWith('/api/admin/settings/export?include_sensitive=true')
  })

  it('imports a file after confirmation and shows the diff summary', async () => {
    post.mockResolvedValue({
      applied: { jenkins_url: { from: null, to: 'https://jenkins.example.com' } },
      unchanged: [],
      restart_required: ['log_level'],
    } as never)
    renderPage()
    await waitForRow('public_base_url')

    const dialog = await importFile()
    expect(dialog).toHaveTextContent('settings.json')

    fireEvent.click(within(dialog).getByRole('button', { name: 'Import' }))
    expect(await screen.findByRole('status')).toHaveTextContent('Imported 1 setting, 0 unchanged')
    expect(post).toHaveBeenCalledWith('/api/admin/settings/import', exportDoc)
    expect(screen.getByText(/Restart required for: log_level/)).toBeInTheDocument()
    // The refetch after import re-renders settings (get called again)
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2))
  })

  it('surfaces a validation error, keeps the dialog open, and retries the same file without reselection', async () => {
    const err = new ApiError(0, '', null)
    err.status = 422
    err.body = { detail: 'Invalid settings: jenkins_timeout: must be an integer' }
    post.mockRejectedValueOnce(err as never)
    post.mockResolvedValueOnce({ applied: {}, unchanged: [], restart_required: [] } as never)
    renderPage()
    await waitForRow('public_base_url')

    const dialog = await importFile()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Import' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('jenkins_timeout: must be an integer')
    // The dialog stayed open — the parsed document is still available
    expect(screen.getByRole('alertdialog')).toHaveTextContent('settings.json')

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

  it.each<{
    label: string
    serverFilename: string | null
    expectedFilename: string
  }>([
    {
      label: 'uses Content-Disposition filename from server',
      serverFilename: 'rootcoz-results-20261215T120000Z.db.gz',
      expectedFilename: 'rootcoz-results-20261215T120000Z.db.gz',
    },
    {
      label: 'falls back to default filename when server sends none',
      serverFilename: null,
      expectedFilename: 'rootcoz-results.db.gz',
    },
  ])(
    'downloads DB backup via api.getBlob, prevents duplicate clicks while pending, and $label',
    async ({ serverFilename, expectedFilename }) => {
      let resolveBlob!: (value: { blob: Blob; filename: string | null }) => void
      getBlob.mockReturnValueOnce(
        new Promise((resolve) => {
          resolveBlob = resolve
        }),
      )

      renderPage()
      await waitForRow('public_base_url')

      const downloadBtn = screen.getByRole('button', { name: /Download DB/ })
      fireEvent.click(downloadBtn)

      expect(getBlob).toHaveBeenCalledTimes(1)
      expect(getBlob).toHaveBeenCalledWith('/api/admin/db-backup', expect.any(AbortSignal))
      expect(downloadBtn).toBeDisabled()

      // Clicking again while in flight must not trigger a second request
      fireEvent.click(downloadBtn)
      expect(getBlob).toHaveBeenCalledTimes(1)

      const blob = new Blob(['gz-bytes'], { type: 'application/gzip' })
      await act(async () => {
        resolveBlob({ blob, filename: serverFilename })
      })

      await waitFor(() => expect(downloadBtn).toBeEnabled())
      expect(downloads.createObjectURL).toHaveBeenCalledTimes(1)
      expect(downloads.createObjectURL).toHaveBeenCalledWith(blob)
      expect(downloads.clickedDownloads).toEqual([
        { href: 'blob:mock-url', download: expectedFilename, attachedDuringClick: true },
      ])
    },
  )

  it.each<{
    label: string
    makeError: () => unknown
    expectedAlert: RegExp | string
  }>([
    {
      label: '409 Conflict JSON detail',
      makeError: () => {
        const err = new ApiError(0, '', null)
        err.status = 409
        err.body = { detail: 'A database backup is already in progress' }
        return err
      },
      expectedAlert: 'A database backup is already in progress',
    },
    {
      label: '507 Insufficient Storage without JSON detail',
      makeError: () => {
        const err = new ApiError(0, '', null)
        err.status = 507
        err.body = 'Insufficient storage'
        return err
      },
      expectedAlert: /507/,
    },
    {
      label: 'generic network error',
      makeError: () => new Error('Network failure'),
      expectedAlert: /database backup/i,
    },
  ])(
    'surfaces DB backup failure inline, skips download, and allows retry ($label)',
    async ({ makeError, expectedAlert }) => {
      getBlob.mockRejectedValueOnce(makeError())
      const retryBlob = new Blob(['retry-bytes'], { type: 'application/gzip' })
      getBlob.mockResolvedValueOnce({ blob: retryBlob, filename: 'retry-backup.db.gz' })

      renderPage()
      await waitForRow('public_base_url')

      const downloadBtn = screen.getByRole('button', { name: /Download DB/ })
      fireEvent.click(downloadBtn)

      expect(await screen.findByRole('alert')).toHaveTextContent(expectedAlert)
      expect(downloads.createObjectURL).not.toHaveBeenCalled()
      expect(downloads.clickedDownloads).toHaveLength(0)
      expect(downloadBtn).toBeEnabled()

      // Admin can immediately retry and succeed, clearing the previous error
      fireEvent.click(downloadBtn)
      await waitFor(() => expect(downloads.clickedDownloads).toHaveLength(1))
      expect(getBlob).toHaveBeenCalledTimes(2)
      expect(screen.queryByRole('alert')).toBeNull()
      expect(downloads.clickedDownloads[0].download).toBe('retry-backup.db.gz')
    },
  )

  it.each(['resolve', 'reject'] as const)(
    'aborts in-flight DB backup on unmount and ignores late %s',
    async (outcome) => {
      let capturedSignal: AbortSignal | undefined
      let resolveBlob!: (value: { blob: Blob; filename: string | null }) => void
      let rejectBlob!: (err: unknown) => void
      getBlob.mockImplementationOnce((_path, signal) => {
        capturedSignal = signal
        return new Promise((resolve, reject) => {
          resolveBlob = resolve
          rejectBlob = reject
        })
      })

      const { unmount } = renderPage()
      await waitForRow('public_base_url')

      fireEvent.click(screen.getByRole('button', { name: /Download DB/ }))

      expect(getBlob).toHaveBeenCalledWith('/api/admin/db-backup', expect.any(AbortSignal))
      expect(capturedSignal?.aborted).toBe(false)

      unmount()
      expect(capturedSignal?.aborted).toBe(true)

      await act(async () => {
        if (outcome === 'resolve') {
          resolveBlob({ blob: new Blob(['late'], { type: 'application/gzip' }), filename: 'late.db.gz' })
        } else {
          rejectBlob(new Error('late network error'))
        }
      })

      expect(downloads.createObjectURL).not.toHaveBeenCalled()
      expect(downloads.clickedDownloads).toHaveLength(0)
    },
  )
})

// ---------------------------------------------------------------------------
// SSO sections under Auth & Security
// ---------------------------------------------------------------------------

describe('ServerSettingsPage SSO sections under Auth & Security', () => {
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

  async function openAuthTab(extra: TestSetting[] = []) {
    get.mockResolvedValue([...baseSettings(), ...ssoSettings(), ...extra] as never)
    renderPage()
    fireEvent.click(await screen.findByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('admin_key')
  }

  it('groups SSO under Auth & Security: no SSO tab, generic rows above and outside the provider sections', async () => {
    await openAuthTab()

    expect(screen.queryByRole('tab', { name: 'SSO' })).not.toBeInTheDocument()

    // admin_key is an ungrouped Auth & Security row — the SSO heading follows it.
    const generalRow = row('admin_key')!
    const ssoHeading = screen.getByRole('heading', { name: 'SSO' })
    expect(generalRow.compareDocumentPosition(ssoHeading) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()

    // SSO generic row is above the first provider section and inside no provider block.
    const ssoRow = row('sso_allowed_domains')!
    const googleProvider = document.querySelector('[data-sso-provider="google"]')!
    expect(ssoRow.compareDocumentPosition(googleProvider) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    for (const key of ['sso_state_ttl_seconds', 'sso_device_code_ttl_seconds', 'sso_device_poll_interval_seconds']) {
      expect(row(key)!.closest('[data-sso-provider]')).toBeNull()
    }
  })

  it('keeps provider sections collapsed by default with status badges, expanding reveals only their own fields', async () => {
    await openAuthTab()

    // All provider sections have aria-expanded="false" and show a status badge.
    for (const name of ['Google', 'GitHub', 'OpenShift', 'Red Hat SSO']) {
      const btn = screen.getByRole('button', { name: new RegExp(name) })
      expect(btn).toHaveAttribute('aria-expanded', 'false')
      expect(within(btn).getByText(/Configured|Partial|Not configured/)).toBeInTheDocument()
    }
    // Provider fields are not in the DOM while collapsed.
    expect(row('sso_google_client_id')).toBeNull()
    expect(row('sso_github_client_id')).toBeNull()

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
    await openAuthTab()

    // Type a search term that matches a Google SSO setting.
    fireEvent.change(screen.getByLabelText('Search settings'), { target: { value: 'sso_google_client_id' } })
    await waitForRow('sso_google_client_id')
    // The Google row is visible (auto-expanded by search).
    expect(row('sso_google_client_id')).not.toBeNull()
  })

  it('gives an unknown provider its own collapsible section with zero frontend provider list', async () => {
    await openAuthTab([
      mk('sso_keycloak_client_id', 'Auth & Security', 'kid', {
        section: 'keycloak',
        section_label: 'Keycloak',
        section_collapsible: true,
      }),
    ])

    const keycloakBtn = screen.getByRole('button', { name: /Keycloak/ })
    expect(keycloakBtn).toHaveAttribute('aria-expanded', 'false')

    // Expand it.
    fireEvent.click(keycloakBtn)
    expect(keycloakBtn).toHaveAttribute('aria-expanded', 'true')
    const keycloak = document.querySelector('[data-sso-provider="keycloak"]')
    expect(keycloak).not.toBeNull()
    expect(keycloak!.contains(row('sso_keycloak_client_id'))).toBe(true)
  })

  it('shows the Not configured badge for a provider with no values set', async () => {
    await openAuthTab([
      mk('sso_empty_client_id', 'Auth & Security', '', providerSection('empty', 'Empty Provider')),
    ])

    const emptyBtn = screen.getByRole('button', { name: /Empty Provider/ })
    expect(within(emptyBtn).getByText('Not configured')).toBeInTheDocument()
  })
})

// ---------------------------------------------------------------------------
// Tab taxonomy & backend-driven metadata
// ---------------------------------------------------------------------------

describe('ServerSettingsPage tab taxonomy & backend-driven metadata', () => {
  // Exactly the tabs _SETTINGS_CATEGORIES declares, in its order
  // (src/rootcoz/main.py) — the backend is authoritative, the page mirrors it.
  const SHIPPED_CATEGORIES = [
    'Server', 'Dashboard', 'CI Sources', 'AI & Workflows', 'Jira', 'Git providers',
    'Results exporters', 'Auth & Security', 'Notifications',
    'Data & retention', 'Repos & workspace', 'Logging', 'Advanced',
  ]

  it('renders all 13 shipped tabs, in the backend order', async () => {
    get.mockResolvedValue(
      SHIPPED_CATEGORIES.map((cat) => mk(`${cat.toLowerCase().replace(/[^a-z0-9]+/g, '_')}_setting`, cat)) as never,
    )
    renderPage()
    // The Server tab is still the one an admin lands on.
    await waitForRow('server_setting')

    expect(screen.getAllByRole('tab').map((t) => t.textContent)).toEqual(SHIPPED_CATEGORIES)
  })

  it('orders tabs strictly by backend category_order instead of a hardcoded list (#663)', async () => {
    get.mockResolvedValue([
      mk('zeta_setting', 'Zeta', '1', { category_order: 0 }),
      mk('alpha_setting', 'Alpha', '2', { category_order: 1 }),
      mk('beta_setting', 'Beta', '3', { category_order: 2 }),
    ] as never)

    renderPage()
    await waitForRow('zeta_setting')

    expect(screen.getAllByRole('tab').map((t) => t.textContent)).toEqual(['Zeta', 'Alpha', 'Beta'])
  })

  it('renders backend-supplied hint and value_traps for any setting key (#663)', async () => {
    get.mockResolvedValue([
      mk('custom_budget', 'Server', '0', {
        type: 'integer',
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
})

// ---------------------------------------------------------------------------
// Dashboard & CI Sources sections (#749)
// ---------------------------------------------------------------------------

describe('ServerSettingsPage Dashboard and CI Sources tabs (#749)', () => {
  it('shows metadata_rules_file with a restart badge on the Dashboard tab and updates ?tab=Dashboard', async () => {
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
})

// ---------------------------------------------------------------------------
// Support chat — kept intact so PR #763 merges cleanly
// ---------------------------------------------------------------------------

describe('ServerSettingsPage Support chat', () => {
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
      mk('ai_provider', 'AI & Workflows', 'openai', ANALYSIS_SECTION),
      mk('ai_model', 'AI & Workflows', 'gpt-4o', ANALYSIS_SECTION),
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
      expect(await screen.findByRole('tooltip')).toHaveTextContent(unsupportedReason)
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

describe('ServerSettingsPage multiline string settings', () => {
  it('renders greenwave_default_waiver_comment, edits in a textarea, does not submit on Enter, and preserves newlines on save', async () => {
    const initial = 'Reviewed by: {reviewed_by}.\nWaived by: {waived_by}.\nGenerated by RootCoz (AI).'
    const updated = 'Reviewed by: {reviewed_by}.\nWaived by: {waived_by}.\nReport: {report_url}'
    let current = initial
    get.mockImplementation(async () => [
      mk('greenwave_default_waiver_comment', EXPORTERS_CATEGORY, current, {
        multiline: true,
        ...GREENWAVE_SECTION,
      }),
    ] as never)
    put.mockImplementation(async (_url: string, body?: unknown) => {
      const settings = (body as { settings?: Record<string, string> })?.settings ?? {}
      if (settings.greenwave_default_waiver_comment !== undefined) {
        current = settings.greenwave_default_waiver_comment
      }
      return {}
    })

    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: /^Greenwave/ }))
    await waitForRow('greenwave_default_waiver_comment')
    const settingRow = row('greenwave_default_waiver_comment')!

    const displayBtn = within(settingRow).getByRole('button', {
      name: 'Edit GREENWAVE_DEFAULT_WAIVER_COMMENT',
    })
    expect(displayBtn.textContent).toBe(initial)

    fireEvent.click(displayBtn)

    const editor = within(settingRow).getByLabelText('Edit GREENWAVE_DEFAULT_WAIVER_COMMENT')
    expect(editor.tagName).toBe('TEXTAREA')
    expect(editor).toHaveAttribute('rows', '3')
    expect(editor).toHaveValue(initial)

    // Enter must insert a newline rather than submitting the setting
    fireEvent.keyDown(editor, { key: 'Enter' })
    expect(put).not.toHaveBeenCalled()

    fireEvent.change(editor, { target: { value: updated } })
    fireEvent.click(within(settingRow).getByRole('button', { name: 'Save' }))

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith('/api/admin/settings', {
        settings: { greenwave_default_waiver_comment: updated },
      }),
    )
    await waitFor(() => {
      const refreshedBtn = within(row('greenwave_default_waiver_comment')!).getByRole('button', {
        name: 'Edit GREENWAVE_DEFAULT_WAIVER_COMMENT',
      })
      expect(refreshedBtn.textContent).toBe(updated)
    })
  })
})

// ---------------------------------------------------------------------------
// Consolidated Git providers collapsible sections (#824)
// ---------------------------------------------------------------------------

describe('ServerSettingsPage Git providers collapsible sections (#824)', () => {
  const withGitHubSso = () => [
    ...baseSettings(),
    mk('sso_github_client_id', 'Auth & Security', 'hid', {
      section: 'github',
      section_label: 'GitHub',
      section_collapsible: true,
    }),
  ]

  it('renders GitHub and GitLab collapsed by default, toggles them independently, and tests each provider', async () => {
    renderRouted('/admin/settings?tab=Git+providers')
    await waitForSection('git_github')

    expect(screen.getByRole('tab', { name: GIT_PROVIDERS_CATEGORY })).toHaveAttribute('data-state', 'active')
    expect(screen.queryByRole('tablist', { name: GIT_PROVIDERS_CATEGORY })).toBeNull()

    const githubToggle = within(section('git_github')!).getByRole('button', { name: /^GitHub\b/i })
    const gitlabToggle = within(section('git_gitlab')!).getByRole('button', { name: /^GitLab\b/i })
    expect(githubToggle).toHaveAttribute('aria-expanded', 'false')
    expect(gitlabToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('github_token')).toBe(false)
    expect(shown('gitlab_url')).toBe(false)
    expect(shown('gitlab_token')).toBe(false)
    expect(shown('gitlab_ssl_verify')).toBe(false)
    expect(shown('enable_gitlab_issues')).toBe(false)

    // Expanding GitHub shows only GitHub settings
    fireEvent.click(githubToggle)
    expect(githubToggle).toHaveAttribute('aria-expanded', 'true')
    expect(shown('github_token')).toBe(true)
    expect(shown('gitlab_url')).toBe(false)
    expect(shown('enable_gitlab_issues')).toBe(false)

    fireEvent.click(screen.getByRole('button', { name: 'Test connection (GitHub)' }))
    await waitFor(() => expect(testIntegration).toHaveBeenLastCalledWith('github'))
    expect(await within(section('git_github')!).findByRole('status')).toHaveTextContent('Connection successful')

    // Collapsing GitHub and expanding GitLab shows all 4 GitLab settings
    fireEvent.click(githubToggle)
    expect(githubToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('github_token')).toBe(false)

    fireEvent.click(gitlabToggle)
    expect(gitlabToggle).toHaveAttribute('aria-expanded', 'true')
    expect(shown('gitlab_url')).toBe(true)
    expect(shown('gitlab_token')).toBe(true)
    expect(shown('gitlab_ssl_verify')).toBe(true)
    expect(shown('enable_gitlab_issues')).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: 'Test connection (GitLab)' }))
    await waitFor(() => expect(testIntegration).toHaveBeenLastCalledWith('gitlab'))
    expect(await within(section('git_gitlab')!).findByRole('status')).toHaveTextContent('Connection successful')

    fireEvent.click(gitlabToggle)
    expect(gitlabToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('gitlab_url')).toBe(false)
    expect(shown('enable_gitlab_issues')).toBe(false)
  })

  it.each([
    { label: '?tab=GitHub+issues', entry: '/admin/settings?tab=GitHub+issues', stored: null },
    { label: 'localStorage=GitHub issues', entry: '/admin/settings', stored: 'GitHub issues' },
  ])('resolves legacy $label to Git providers, auto-expands only GitHub, and stays manually collapsible', async ({ entry, stored }) => {
    if (stored) localStorage.setItem('rootcoz_settings_tab', stored)
    renderRouted(entry)
    await waitForRow('github_token')

    expect(screen.getByRole('tab', { name: GIT_PROVIDERS_CATEGORY })).toHaveAttribute('data-state', 'active')
    const githubToggle = within(section('git_github')!).getByRole('button', { name: /^GitHub\b/i })
    const gitlabToggle = within(section('git_gitlab')!).getByRole('button', { name: /^GitLab\b/i })
    expect(githubToggle).toHaveAttribute('aria-expanded', 'true')
    expect(gitlabToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('github_token')).toBe(true)
    expect(shown('gitlab_url')).toBe(false)

    fireEvent.click(githubToggle)
    expect(githubToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('github_token')).toBe(false)
  })

  it('?highlight=gitlab_url activates Git providers, auto-expands only GitLab, and allows collapsing during the highlight window', async () => {
    renderRouted('/admin/settings?highlight=gitlab_url')
    await waitForRow('gitlab_url')

    expect(screen.getByRole('tab', { name: GIT_PROVIDERS_CATEGORY })).toHaveAttribute('data-state', 'active')
    expect(shown('gitlab_url')).toBe(true)
    expect(shown('gitlab_token')).toBe(true)
    expect(shown('gitlab_ssl_verify')).toBe(true)
    expect(shown('enable_gitlab_issues')).toBe(true)
    expect(shown('github_token')).toBe(false)

    const gitlabToggle = within(section('git_gitlab')!).getByRole('button', { name: /^GitLab\b/i })
    fireEvent.click(gitlabToggle)
    expect(gitlabToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('gitlab_url')).toBe(false)
  })

  it('surfaces matching settings across both GitHub and GitLab when searching', async () => {
    renderRouted('/admin/settings?tab=Git+providers')
    await waitForSection('git_github')

    fireEvent.change(screen.getByLabelText('Search settings'), { target: { value: 'git' } })
    await waitFor(() => expect(screen.getByText('Search results')).toBeInTheDocument())

    expect(shown('github_token')).toBe(true)
    expect(shown('gitlab_url')).toBe(true)
    expect(shown('gitlab_token')).toBe(true)
    expect(shown('gitlab_ssl_verify')).toBe(true)
    expect(shown('enable_gitlab_issues')).toBe(true)
  })

  it('does not render a Test connection button for Auth & Security -> GitHub SSO', async () => {
    get.mockResolvedValue(withGitHubSso() as never)
    renderRouted('/admin/settings?tab=Auth+%26+Security')
    await waitForRow('admin_key')

    const githubSso = document.querySelector('[data-sso-provider="github"]') as HTMLElement
    expect(githubSso).toBeInTheDocument()
    expect(within(githubSso).queryByRole('button', { name: /Test connection/i })).toBeNull()

    fireEvent.click(within(githubSso).getByRole('button', { name: /^GitHub/i }))
    await waitForRow('sso_github_client_id')
    expect(within(githubSso).queryByRole('button', { name: /Test connection/i })).toBeNull()
  })

  it('keeps Git providers GitHub (git_github) and Auth & Security GitHub SSO (github) expansion independent', async () => {
    get.mockResolvedValue(withGitHubSso() as never)
    renderRouted('/admin/settings?tab=Git+providers')
    await waitForSection('git_github')

    // Expanding GitHub under Git providers must not expand GitHub SSO under Auth & Security.
    const gitHubToggle = within(section('git_github')!).getByRole('button', { name: /^GitHub\b/i })
    fireEvent.click(gitHubToggle)
    expect(gitHubToggle).toHaveAttribute('aria-expanded', 'true')
    expect(shown('github_token')).toBe(true)

    fireEvent.click(screen.getByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('admin_key')
    const ssoGitHubToggle = within(section('github')!).getByRole('button', { name: /^GitHub/i })
    expect(ssoGitHubToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('sso_github_client_id')).toBe(false)

    // Collapse git_github, then expand GitHub SSO and verify git_github stays collapsed.
    fireEvent.click(screen.getByRole('tab', { name: GIT_PROVIDERS_CATEGORY }))
    await waitForSection('git_github')
    fireEvent.click(within(section('git_github')!).getByRole('button', { name: /^GitHub\b/i }))
    expect(shown('github_token')).toBe(false)

    fireEvent.click(screen.getByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('admin_key')
    fireEvent.click(within(section('github')!).getByRole('button', { name: /^GitHub/i }))
    expect(within(section('github')!).getByRole('button', { name: /^GitHub/i })).toHaveAttribute('aria-expanded', 'true')
    expect(shown('sso_github_client_id')).toBe(true)

    fireEvent.click(screen.getByRole('tab', { name: GIT_PROVIDERS_CATEGORY }))
    await waitForSection('git_github')
    expect(within(section('git_github')!).getByRole('button', { name: /^GitHub\b/i })).toHaveAttribute('aria-expanded', 'false')
    expect(shown('github_token')).toBe(false)
  })

  it('legacy ?tab=GitHub+issues expands git_github without expanding Auth & Security GitHub SSO', async () => {
    get.mockResolvedValue(withGitHubSso() as never)
    renderRouted('/admin/settings?tab=GitHub+issues')
    await waitForRow('github_token')

    expect(screen.getByRole('tab', { name: GIT_PROVIDERS_CATEGORY })).toHaveAttribute('data-state', 'active')
    expect(within(section('git_github')!).getByRole('button', { name: /^GitHub\b/i })).toHaveAttribute('aria-expanded', 'true')

    fireEvent.click(screen.getByRole('tab', { name: 'Auth & Security' }))
    await waitForRow('admin_key')
    expect(within(section('github')!).getByRole('button', { name: /^GitHub/i })).toHaveAttribute('aria-expanded', 'false')
    expect(shown('sso_github_client_id')).toBe(false)
  })

  it('in search mode, collapsing Git providers GitHub (git_github) and Auth & Security GitHub SSO (github) are independent', async () => {
    get.mockResolvedValue(withGitHubSso() as never)
    renderRouted('/admin/settings?tab=Git+providers')
    await waitForSection('git_github')

    fireEvent.change(screen.getByLabelText('Search settings'), { target: { value: 'github' } })
    await waitFor(() => expect(screen.getByText('Search results')).toBeInTheDocument())

    const gitHubToggle = within(section('git_github')!).getByRole('button', { name: /^GitHub\b/i })
    const ssoGitHubToggle = within(section('github')!).getByRole('button', { name: /^GitHub/i })
    expect(gitHubToggle).toHaveAttribute('aria-expanded', 'true')
    expect(ssoGitHubToggle).toHaveAttribute('aria-expanded', 'true')
    expect(shown('github_token')).toBe(true)
    expect(shown('sso_github_client_id')).toBe(true)

    // Collapsing Git providers GitHub leaves Auth & Security GitHub SSO expanded.
    fireEvent.click(gitHubToggle)
    expect(gitHubToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('github_token')).toBe(false)
    expect(ssoGitHubToggle).toHaveAttribute('aria-expanded', 'true')
    expect(shown('sso_github_client_id')).toBe(true)

    // Re-expand Git providers GitHub and collapse Auth & Security GitHub SSO.
    fireEvent.click(gitHubToggle)
    fireEvent.click(ssoGitHubToggle)
    expect(ssoGitHubToggle).toHaveAttribute('aria-expanded', 'false')
    expect(shown('sso_github_client_id')).toBe(false)
    expect(gitHubToggle).toHaveAttribute('aria-expanded', 'true')
    expect(shown('github_token')).toBe(true)
  })
})
