import type { MouseEvent as ReactMouseEvent } from 'react'
import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import {
  Activity,
  AtSign,
  BarChart3,
  Clock,
  Coins,
  FileText,
  LayoutDashboard,
  MessageSquare,
  ScrollText,
  Settings,
  ShieldCheck,
  Users,
  type LucideIcon,
} from 'lucide-react'
import { NavBadge } from '@/components/shared/NavBadge'
import { SavedFiltersSection } from '@/components/layout/SavedFiltersSection'
import { Separator } from '@/components/ui/separator'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import { api } from '@/lib/api'
import { useAuth } from '@/lib/auth'
import { useSidebarSavedFilters } from '@/lib/useSidebarSavedFilters'
import { cn } from '@/lib/utils'

// ─── Constants ──────────────────────────────────────────────────────

const LS_WIDTH_KEY = 'rootcoz_sidebar_width'
const LS_COLLAPSED_KEY = 'rootcoz_sidebar_collapsed'
const DEFAULT_WIDTH = 200
const MIN_WIDTH = 48
const MAX_WIDTH = 320
/** Below this width the sidebar auto-collapses to icon-only mode. */
const COLLAPSE_THRESHOLD = 100

interface NavItem {
  to: string
  label: string
  icon: LucideIcon
  /** Distinct accessible name and collapsed tooltip when two nav items share a short visible label. */
  ariaLabel?: string
}

const USER_NAV_ITEMS: NavItem[] = [
  { to: '/', label: 'Dashboard', icon: LayoutDashboard },
  { to: '/history', label: 'History', icon: Clock },
  { to: '/usage', label: 'Usage', icon: Coins, ariaLabel: 'My Usage' },
]

const MENTIONS_ITEM: NavItem = { to: '/mentions', label: 'Mentions', icon: AtSign }

const REPORTS_ITEM: NavItem = { to: '/reports', label: 'Reports', icon: BarChart3 }

const ADMIN_NAV_ITEMS: NavItem[] = [
  { to: '/admin/users', label: 'Users', icon: Users },
  { to: '/admin/audit', label: 'Audit', icon: ShieldCheck },
  { to: '/admin/token-usage', label: 'Usage', icon: Coins, ariaLabel: 'Admin Usage' },
  { to: '/admin/chat', label: 'Chat', icon: MessageSquare },
  { to: '/admin/logs', label: 'Logs', icon: ScrollText },
  { to: '/admin/transcripts', label: 'Transcripts', icon: FileText },
  { to: '/admin/server-status', label: 'Server Status', icon: Activity },
  { to: '/admin/settings', label: 'Settings', icon: Settings },
]

// ─── Badges ─────────────────────────────────────────────────────────

interface SidebarBadges {
  activeCount: number
  unreadCount: number
  pendingCount: number
}

// ─── Component ──────────────────────────────────────────────────────

interface SidebarProps {
  badges: SidebarBadges
  /** Whether the mobile overlay sidebar is open. */
  mobileOpen: boolean
  /** Callback to close the mobile sidebar. */
  onMobileClose: () => void
}

export function Sidebar({ badges, mobileOpen, onMobileClose }: SidebarProps) {
  const location = useLocation()
  const { isAdmin, canViewReports, role, username, loading, authenticated } = useAuth()
  const {
    groups: savedFilterGroups,
    expanded: savedFilterExpanded,
    toggle: toggleSavedFilter,
  } = useSidebarSavedFilters()

  // ─── Width / collapse state ─────────────────────────────────────
  const [collapsed, setCollapsed] = useState(() => {
    try {
      return localStorage.getItem(LS_COLLAPSED_KEY) === 'true'
    } catch {
      return false
    }
  })
  const [width, setWidth] = useState(() => {
    try {
      const saved = localStorage.getItem(LS_WIDTH_KEY)
      if (!saved) return DEFAULT_WIDTH
      const n = Number(saved)
      return Number.isFinite(n) ? Math.max(MIN_WIDTH, Math.min(MAX_WIDTH, n)) : DEFAULT_WIDTH
    } catch {
      return DEFAULT_WIDTH
    }
  })

  // Persist collapsed state
  useEffect(() => {
    try { localStorage.setItem(LS_COLLAPSED_KEY, String(collapsed)) } catch { /* storage unavailable */ }
  }, [collapsed])

  // ─── Server version ─────────────────────────────────────────────
  const [version, setVersion] = useState('')
  const [buildLabel, setBuildLabel] = useState('')
  // While auth is still resolving the version is meaningless; derive it instead
  // of clearing it from an effect so no stale value is ever rendered.
  const showVersion = !loading && authenticated
  const shownVersion = showVersion ? version : ''
  const shownLabel = showVersion ? buildLabel : ''

  useEffect(() => {
    if (!showVersion) return

    // One controller per request, the previous aborted: a deployment can swap the
    // build under an open page, and a slow answer for the old one must not win.
    let controller: AbortController | null = null

    async function fetchVersion() {
      controller?.abort()
      controller = new AbortController()
      const { signal } = controller
      try {
        const data = await api.get<{ version: string; build?: { label?: string } }>('/api/version', { signal })
        if (!data.version) return
        setVersion(data.version)
        setBuildLabel(data.build?.label ?? '')
      } catch (err) {
        if (err instanceof DOMException && err.name === 'AbortError') return
        console.debug('Failed to fetch server version:', err)
      }
    }

    fetchVersion()
    // #520: the build changes on every deploy while the version rarely does, so
    // re-read the identity when the tab regains focus instead of naming the build
    // the page loaded against.
    window.addEventListener('focus', fetchVersion)
    return () => {
      window.removeEventListener('focus', fetchVersion)
      controller?.abort()
    }
  }, [showVersion])

  // ─── Drag resize ────────────────────────────────────────────────
  const [isDragging, setIsDragging] = useState(false)
  const startX = useRef(0)
  const startW = useRef(width)
  const widthRef = useRef(width)

  // Keep widthRef in sync so mouseup can read the latest value without a dependency
  useEffect(() => { widthRef.current = width }, [width])

  const onMouseDown = useCallback((e: ReactMouseEvent) => {
    e.preventDefault()
    startX.current = e.clientX
    startW.current = collapsed ? MIN_WIDTH : widthRef.current
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'
    setIsDragging(true)
  }, [collapsed])

  // Attach listeners only while dragging — no churn, no idle listeners
  useEffect(() => {
    if (!isDragging) return

    function onMouseMove(e: MouseEvent) {
      const newWidth = Math.max(MIN_WIDTH, Math.min(MAX_WIDTH, startW.current + (e.clientX - startX.current)))
      if (newWidth <= COLLAPSE_THRESHOLD) {
        setCollapsed(true)
        // Don't overwrite width — keep the user's last expanded width
      } else {
        setCollapsed(false)
        setWidth(newWidth)
        widthRef.current = newWidth
      }
    }

    function onMouseUp() {
      document.body.style.cursor = ''
      document.body.style.userSelect = ''
      // Persist width only at end of drag (not on every mousemove)
      try { localStorage.setItem(LS_WIDTH_KEY, String(widthRef.current)) } catch { /* storage unavailable */ }
      setIsDragging(false)
    }

    document.addEventListener('mousemove', onMouseMove)
    document.addEventListener('mouseup', onMouseUp)
    return () => {
      document.removeEventListener('mousemove', onMouseMove)
      document.removeEventListener('mouseup', onMouseUp)
      // Always restore body styles on cleanup (handles mid-drag unmount)
      document.body.style.cursor = ''
      document.body.style.userSelect = ''
    }
  }, [isDragging])

  // ─── Build nav items ────────────────────────────────────────────
  const showMentions = !!username && !loading && role !== 'viewer'
  const userItems = showMentions ? [...USER_NAV_ITEMS, MENTIONS_ITEM] : USER_NAV_ITEMS

  const isActive = (to: string) =>
    to === '/' ? location.pathname === '/' : location.pathname.startsWith(to)

  const effectiveWidth = collapsed ? MIN_WIDTH : width

  const renderItem = (item: NavItem, presentationCollapsed: boolean) => {
    const active = isActive(item.to)
    const Icon = item.icon
    const badge = getBadge(item.to, badges)
    const accessibleLabel = item.ariaLabel ?? item.label

    const link = (
      <Link
        to={item.to}
        aria-label={item.ariaLabel ?? (presentationCollapsed ? item.label : undefined)}
        className={cn(
          'relative flex items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-border-accent',
          presentationCollapsed && 'justify-center px-0',
          active
            ? 'bg-surface-elevated text-text-primary'
            : 'text-text-secondary hover:bg-surface-hover hover:text-text-primary',
        )}
      >
        <Icon aria-hidden="true" className="h-4 w-4 shrink-0" />
        {!presentationCollapsed && <span className="truncate">{item.label}</span>}
        {badge}
      </Link>
    )

    if (presentationCollapsed) {
      return (
        <Tooltip key={item.to}>
          <TooltipTrigger asChild>{link}</TooltipTrigger>
          <TooltipContent side="right">{accessibleLabel}</TooltipContent>
        </Tooltip>
      )
    }

    return <div key={item.to}>{link}</div>
  }

  const renderContent = (presentationCollapsed: boolean) => (
    <nav className="flex flex-1 flex-col gap-1 overflow-y-auto px-2 py-3">
      {userItems.map((item) =>
        item.to === '/' ? (
          <SavedFiltersSection
            key={item.to}
            page="dashboard"
            navLink={renderItem(item, presentationCollapsed)}
            groups={savedFilterGroups.dashboard}
            expanded={savedFilterExpanded}
            onToggle={toggleSavedFilter}
            collapsed={presentationCollapsed}
            onNavigate={onMobileClose}
          />
        ) : (
          renderItem(item, presentationCollapsed)
        ),
      )}

      {!loading && (canViewReports || isAdmin) && (
        <>
          <Separator className="my-2" />
          <SavedFiltersSection
            page="reports"
            navLink={renderItem(REPORTS_ITEM, presentationCollapsed)}
            groups={savedFilterGroups.reports}
            expanded={savedFilterExpanded}
            onToggle={toggleSavedFilter}
            collapsed={presentationCollapsed}
            onNavigate={onMobileClose}
          />
          {isAdmin && (
            <div role="group" aria-label="Administration" className="flex flex-col gap-1">
              {!presentationCollapsed && (
                <span className="px-3 pt-2 pb-1 text-[11px] font-semibold uppercase tracking-wider text-text-tertiary">
                  Admin
                </span>
              )}
              {ADMIN_NAV_ITEMS.map((item) => renderItem(item, presentationCollapsed))}
            </div>
          )}
        </>
      )}
    </nav>
  )

  const isValidVersion = Boolean(shownVersion && shownVersion !== 'unknown')
  const releaseUrl = isValidVersion
    ? `https://github.com/myk-org/rootcoz/releases/tag/v${encodeURIComponent(shownVersion)}`
    : undefined

  // #520: the server composes the build suffix once ("latest@d6a1f3c"). It stays
  // outside the release anchor: the link is the release the version names, and the
  // build is not that release — a floating-tag build must not open the tag page.
  const suffix = shownLabel ? ` · ${shownLabel}` : ''

  const versionLink = (
    <a
      href={releaseUrl}
      target="_blank"
      rel="noopener noreferrer"
      className={cn(
        'flex items-center justify-center text-xs text-text-tertiary font-mono hover:text-text-link transition-colors',
        collapsed && 'gap-1',
      )}
    >
      {collapsed ? 'v' : <span className="font-semibold">RootCoz v{shownVersion}</span>}
    </a>
  )

  const versionFooter = isValidVersion ? (
    <div data-testid="sidebar-version" className="border-t border-border-default px-3 py-3">
      {collapsed ? (
        <Tooltip>
          <TooltipTrigger asChild>{versionLink}</TooltipTrigger>
          <TooltipContent side="right">rootcoz v{shownVersion}{suffix}</TooltipContent>
        </Tooltip>
      ) : (
        <span className="flex items-center justify-center font-mono text-xs text-text-tertiary">
          {versionLink}
          {shownLabel && (
            <span data-testid="sidebar-build">
              {suffix}
            </span>
          )}
        </span>
      )}
    </div>
  ) : null

  return (
    <TooltipProvider delayDuration={200}>
      {/* ─── Desktop sidebar ─────────────────────────────────────── */}
      <aside
        data-testid="app-sidebar"
        className="relative hidden shrink-0 flex-col border-r border-border-default bg-surface-card md:flex"
        style={{ width: effectiveWidth }}
      >
        {renderContent(collapsed)}
        {versionFooter}

        {/* Drag handle */}
        <div
          data-testid="sidebar-resize-handle"
          onMouseDown={onMouseDown}
          className="absolute right-0 top-0 h-full w-1 cursor-col-resize hover:bg-signal-blue/30 active:bg-signal-blue/50 transition-colors"
        />
      </aside>

      {/* ─── Mobile sidebar overlay ──────────────────────────────── */}
      {mobileOpen && (
        <>
          {/* Backdrop */}
          <div
            data-testid="mobile-sidebar-backdrop"
            className="fixed inset-0 z-40 bg-black/60 backdrop-blur-sm md:hidden"
            onClick={onMobileClose}
          />
          {/* Slide-in sidebar */}
          <aside
            data-testid="mobile-sidebar"
            className="fixed inset-y-0 left-0 z-50 flex w-64 flex-col border-r border-border-default bg-surface-card pt-16 md:hidden"
          >
            {renderContent(false)}
            {versionFooter}
          </aside>
        </>
      )}
    </TooltipProvider>
  )
}

// ─── Helpers ────────────────────────────────────────────────────────

function getBadge(to: string, badges: SidebarBadges) {
  if (to === '/' && badges.activeCount > 0) {
    return <NavBadge count={badges.activeCount} color="orange" tooltip={`${badges.activeCount} ${badges.activeCount === 1 ? 'analysis' : 'analyses'} running`} pulse />
  }
  if (to === '/mentions' && badges.unreadCount > 0) {
    return <NavBadge count={badges.unreadCount} color="blue" tooltip={`${badges.unreadCount} unread ${badges.unreadCount === 1 ? 'mention' : 'mentions'}`} />
  }
  if (to === '/admin/users' && badges.pendingCount > 0) {
    return <NavBadge count={badges.pendingCount} color="orange" tooltip={`${badges.pendingCount} pending ${badges.pendingCount === 1 ? 'approval' : 'approvals'}`} />
  }
  return null
}
