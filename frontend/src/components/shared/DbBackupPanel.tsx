import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'
import { api, extractApiDetail, type TestIntegrationResult } from '@/lib/api'
import { triggerBlobDownload } from '@/lib/download'
import { formatBytes } from '@/lib/format'
import { formatTimestamp } from '@/lib/utils'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { TestResultBanner } from '@/components/shared/TestResultBanner'
import {
  AlertTriangle,
  CalendarClock,
  CheckCircle2,
  Download,
  Loader2,
  Play,
  PlugZap,
  RefreshCw,
  Trash2,
} from 'lucide-react'
import type {
  DbBackupEntry,
  DbBackupFilesResponse,
  DbBackupProbeResult,
  DbBackupRunResult,
  DbBackupStatus,
} from '@/types'

export interface BackupDownloadController {
  downloadingFile: string | null
  error: string | null
  download: (entry: DbBackupEntry) => Promise<void>
  clearError: () => void
}

type TokenScoped<T> = { token: number; value: T }

const MAX_IN_PROGRESS_POLL_ERRORS = 5

function readScoped<T>(entry: TokenScoped<T> | null, token: number): T | null {
  return entry && entry.token === token ? entry.value : null
}

// eslint-disable-next-line react-refresh/only-export-components -- co-located page-scoped download hook paired with DbBackupPanel
export function useBackupDownloadController(
  resetKey?: string,
  errorScope = 0,
): BackupDownloadController {
  const abortRef = useRef<AbortController | null>(null)
  const downloadingRef = useRef<string | null>(null)
  const latestScopeRef = useRef(errorScope)
  useLayoutEffect(() => {
    latestScopeRef.current = errorScope
  }, [errorScope])
  const [downloadingFile, setDownloadingFile] = useState<string | null>(null)
  const [errorState, setErrorState] = useState<TokenScoped<string> | null>(null)
  const error = readScoped(errorState, errorScope)

  useEffect(() => {
    return () => {
      abortRef.current?.abort()
      abortRef.current = null
      downloadingRef.current = null
      setDownloadingFile(null)
      setErrorState(null)
    }
  }, [resetKey])

  const download = useCallback(async (entry: DbBackupEntry) => {
    if (downloadingRef.current) return
    if (!abortRef.current || abortRef.current.signal.aborted) {
      abortRef.current = new AbortController()
    }
    const { signal } = abortRef.current
    const scope = latestScopeRef.current
    downloadingRef.current = entry.filename
    setDownloadingFile(entry.filename)
    setErrorState(null)
    try {
      const { blob, filename } = await api.getBlob(
        `/api/admin/db-backup/files/${encodeURIComponent(entry.filename)}`,
        signal,
      )
      if (signal.aborted) return
      triggerBlobDownload(blob, filename ?? entry.filename)
    } catch (err) {
      if (signal.aborted || scope !== latestScopeRef.current) {
        return
      }
      setErrorState({
        token: scope,
        value: extractApiDetail(err) ?? `Failed to download ${entry.filename}`,
      })
    } finally {
      if (!signal.aborted) {
        downloadingRef.current = null
        setDownloadingFile(null)
      }
    }
  }, [])

  const clearError = useCallback(() => {
    setErrorState(null)
  }, [])

  return useMemo(
    () => ({ downloadingFile, error, download, clearError }),
    [downloadingFile, error, download, clearError],
  )
}

interface DbBackupPanelProps {
  /** Bumped by the parent whenever any db_backup_* setting is saved or reset. */
  refreshToken?: number
  /** Page-scoped download controller: keeps progress/errors across sub-tab switches, aborts when leaving Settings. */
  downloadController?: BackupDownloadController
}

function formatUtcPreview(iso: string | null | undefined): string {
  if (!iso) return 'Not scheduled'
  const dt = new Date(iso)
  if (Number.isNaN(dt.getTime())) return iso
  return `${dt.toISOString().slice(0, 16).replace('T', ' ')} UTC`
}

function BackupErrorAlert({ children }: { children: ReactNode }) {
  return (
    <div
      role="alert"
      className="flex items-start gap-2 rounded-md border border-signal-red/30 bg-signal-red/10 px-3 py-2 text-xs text-signal-red"
    >
      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
      <span>{children}</span>
    </div>
  )
}

export function DbBackupPanel({ refreshToken = 0, downloadController }: DbBackupPanelProps) {
  const [statusState, setStatusState] = useState<TokenScoped<DbBackupStatus> | null>(null)
  const [filesState, setFilesState] = useState<TokenScoped<DbBackupFilesResponse> | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadErrorState, setLoadErrorState] = useState<TokenScoped<string> | null>(null)
  const [filesErrorState, setFilesErrorState] = useState<TokenScoped<string> | null>(null)

  const status = readScoped(statusState, refreshToken)
  const loadError = readScoped(loadErrorState, refreshToken)
  const filesData = readScoped(filesState, refreshToken)
  const filesError = readScoped(filesErrorState, refreshToken)

  const [testing, setTesting] = useState(false)
  const [testBannerState, setTestBannerState] = useState<TokenScoped<TestIntegrationResult> | null>(
    null,
  )
  const testBanner = readScoped(testBannerState, refreshToken)

  const [running, setRunning] = useState(false)
  const [inProgressPollState, setInProgressPollState] = useState<
    TokenScoped<{ active: boolean; failedPolls: number }> | null
  >(null)
  const serverInProgress = Boolean(readScoped(inProgressPollState, refreshToken)?.active)
  const backupInProgress = running || serverInProgress
  const [runErrorState, setRunErrorState] = useState<TokenScoped<string> | null>(null)
  const [runNoticeState, setRunNoticeState] = useState<TokenScoped<string> | null>(null)
  const runError = readScoped(runErrorState, refreshToken)
  const runNotice = readScoped(runNoticeState, refreshToken)

  const localDownload = useBackupDownloadController(undefined, refreshToken)
  const activeDownload = downloadController ?? localDownload
  const downloadingFile = activeDownload.downloadingFile
  const { clearError: clearDownloadError } = activeDownload

  const [deletingFile, setDeletingFile] = useState<string | null>(null)
  const [confirmDelete, setConfirmDelete] = useState<DbBackupEntry | null>(null)
  const [fileActionErrorState, setFileActionErrorState] = useState<TokenScoped<string> | null>(null)
  const fileActionError = readScoped(fileActionErrorState, refreshToken)
  const activeFileActionError = fileActionError ?? activeDownload.error

  const [prevRefreshToken, setPrevRefreshToken] = useState(refreshToken)
  if (prevRefreshToken !== refreshToken) {
    setPrevRefreshToken(refreshToken)
    setLoading(false)
    setConfirmDelete(null)
  }

  const mountedRef = useRef(true)
  const refreshGenRef = useRef(0)
  const prevEffectTokenRef = useRef(refreshToken)
  const latestRefreshTokenRef = useRef(refreshToken)
  useLayoutEffect(() => {
    latestRefreshTokenRef.current = refreshToken
  }, [refreshToken])
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const refresh = useCallback(async (silent = false) => {
    const token = latestRefreshTokenRef.current
    const gen = ++refreshGenRef.current
    if (!silent) setLoading(true)
    try {
      const [statusResult, filesResult] = await Promise.allSettled([
        api.get<DbBackupStatus>('/api/admin/db-backup/status'),
        api.get<DbBackupFilesResponse>('/api/admin/db-backup/files'),
      ])
      if (!mountedRef.current || gen !== refreshGenRef.current || token !== latestRefreshTokenRef.current)
        return
      if (statusResult.status === 'fulfilled') {
        setLoadErrorState(null)
        setStatusState({ token, value: statusResult.value })
        setInProgressPollState({
          token,
          value: { active: statusResult.value.in_progress, failedPolls: 0 },
        })
      } else {
        setStatusState(null)
        setLoadErrorState({
          token,
          value: extractApiDetail(statusResult.reason) ?? 'Failed to load backup status',
        })
        setInProgressPollState((prev) =>
          prev?.token === token &&
          prev.value.active &&
          prev.value.failedPolls + 1 < MAX_IN_PROGRESS_POLL_ERRORS
            ? { token, value: { active: true, failedPolls: prev.value.failedPolls + 1 } }
            : null,
        )
      }
      if (filesResult.status === 'fulfilled') {
        setFilesErrorState(null)
        setFilesState({ token, value: filesResult.value })
        setConfirmDelete((prev) =>
          prev &&
          filesResult.value.configured &&
          filesResult.value.destination === prev.destination &&
          filesResult.value.backups.some(
            (entry) => entry.filename === prev.filename && entry.destination === prev.destination,
          )
            ? prev
            : null,
        )
      } else {
        setFilesState(null)
        setConfirmDelete(null)
        setFilesErrorState({
          token,
          value: extractApiDetail(filesResult.reason) ?? 'Failed to load stored backups',
        })
      }
    } finally {
      if (mountedRef.current && gen === refreshGenRef.current) setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (prevEffectTokenRef.current !== refreshToken) {
      prevEffectTokenRef.current = refreshToken
      clearDownloadError()
    }
    void refresh(refreshToken > 0)
  }, [refresh, refreshToken, clearDownloadError])

  useEffect(() => {
    if (!serverInProgress) return
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | null = null
    const schedule = () => {
      timer = setTimeout(() => {
        void refresh(true).finally(() => {
          if (!cancelled) schedule()
        })
      }, 2000)
    }
    schedule()
    return () => {
      cancelled = true
      if (timer !== null) clearTimeout(timer)
    }
  }, [serverInProgress, refresh])

  async function handleTestDestination() {
    if (testing || backupInProgress) return
    const token = latestRefreshTokenRef.current
    setTesting(true)
    setTestBannerState(null)
    try {
      const res = await api.post<DbBackupProbeResult>('/api/admin/db-backup/test-destination')
      if (!mountedRef.current) return
      if (token === latestRefreshTokenRef.current) {
        setTestBannerState({
          token,
          value: {
            ok: res.ok,
            message: res.detail,
          },
        })
      }
      await refresh(true)
    } catch (err) {
      if (!mountedRef.current) return
      if (token === latestRefreshTokenRef.current) {
        setTestBannerState({
          token,
          value: {
            ok: false,
            message: extractApiDetail(err) ?? 'Destination check failed',
          },
        })
      }
    } finally {
      if (mountedRef.current) setTesting(false)
    }
  }

  async function handleRunNow() {
    if (backupInProgress) return
    const token = latestRefreshTokenRef.current
    setRunning(true)
    setRunErrorState(null)
    setRunNoticeState(null)
    try {
      const res = await api.post<DbBackupRunResult>('/api/admin/db-backup/run')
      if (!mountedRef.current) return
      if (token === latestRefreshTokenRef.current) {
        const sizeText = res.size_bytes != null ? ` (${formatBytes(res.size_bytes)})` : ''
        const prunedText = res.pruned_count > 0 ? `, pruned ${res.pruned_count} old` : ''
        setRunNoticeState({
          token,
          value: `Backup stored: ${res.filename ?? 'archive'}${sizeText}${prunedText}`,
        })
      }
      await refresh(true)
    } catch (err) {
      if (!mountedRef.current) return
      if (token === latestRefreshTokenRef.current) {
        setRunErrorState({
          token,
          value: extractApiDetail(err) ?? 'Backup run failed',
        })
      }
      await refresh(true)
    } finally {
      if (mountedRef.current) setRunning(false)
    }
  }

  const filesActionable = filesData !== null && filesError === null
  const canConfirmDelete =
    filesActionable &&
    confirmDelete !== null &&
    filesData !== null &&
    confirmDelete.destination === filesData.destination

  async function handleDownloadStored(entry: DbBackupEntry) {
    if (!filesActionable) return
    setFileActionErrorState(null)
    await activeDownload.download(entry)
  }

  async function handleConfirmDelete() {
    if (!canConfirmDelete || !confirmDelete || deletingFile || downloadingFile) return
    const target = confirmDelete
    const token = latestRefreshTokenRef.current
    setDeletingFile(target.filename)
    clearDownloadError()
    setFileActionErrorState(null)
    try {
      await api.delete(`/api/admin/db-backup/files/${encodeURIComponent(target.filename)}`)
      if (!mountedRef.current) return
      if (token === latestRefreshTokenRef.current) {
        setConfirmDelete(null)
      }
      await refresh(true)
    } catch (err) {
      if (!mountedRef.current) return
      if (token === latestRefreshTokenRef.current) {
        setFileActionErrorState({
          token,
          value: extractApiDetail(err) ?? `Failed to delete ${target.filename}`,
        })
        setConfirmDelete(null)
      }
    } finally {
      if (mountedRef.current) setDeletingFile(null)
    }
  }

  if (loading && !status && !filesData && !loadError && !filesError) {
    return (
      <div className="mt-4 space-y-2 rounded-lg border border-border-default bg-surface-elevated/40 p-4">
        <Skeleton className="h-5 w-48" />
        <Skeleton className="h-10 w-full" />
      </div>
    )
  }

  const isFailing = status?.last_status === 'failure'
  const statusBadge = !status
    ? loadError
      ? { label: 'Unavailable', variant: 'destructive' as const }
      : { label: 'Loading…', variant: 'outline' as const }
    : status.in_progress
      ? { label: 'Running', variant: 'default' as const }
      : isFailing
        ? { label: 'Failing', variant: 'destructive' as const }
        : status.enabled
          ? { label: 'Active', variant: 'success' as const }
          : { label: 'Disabled', variant: 'outline' as const }

  const storedBackups = filesData?.backups ?? []

  return (
    <div
      className="mt-4 space-y-4 rounded-lg border border-border-default bg-surface-elevated/30 p-4"
      data-testid="db-backup-panel"
    >
      {/* Status & next-run summary */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium text-text-primary">Backup status</span>
            <Badge variant={statusBadge.variant}>{statusBadge.label}</Badge>
            {status && !status.destination_configured && (
              <Badge variant="warning">Destination unconfigured</Badge>
            )}
          </div>
          <p className="flex items-center gap-1.5 text-xs text-text-secondary">
            <CalendarClock className="h-3.5 w-3.5 shrink-0 text-text-tertiary" />
            <span>
              Next scheduled backup:{' '}
              <strong className="font-medium text-text-primary">
                {!status
                  ? loadError
                    ? 'Unavailable'
                    : 'Loading…'
                  : status.enabled
                    ? formatUtcPreview(status.next_run_at)
                    : 'Schedule disabled'}
              </strong>
            </span>
          </p>
          {status?.last_run_at && (
            <p className="text-xs text-text-tertiary">
              Last run ({status.last_trigger ?? 'manual'}):{' '}
              <span className={isFailing ? 'text-signal-red' : 'text-text-secondary'}>
                {status.last_status ?? 'unknown'}
              </span>{' '}
              at {formatTimestamp(status.last_run_at)}
              {status.last_filename && status.last_size_bytes != null
                ? ` · ${status.last_filename} (${formatBytes(status.last_size_bytes)})`
                : ''}
            </p>
          )}
        </div>

        {/* Actions */}
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            className="h-9"
            onClick={() => void handleTestDestination()}
            disabled={testing || backupInProgress}
          >
            {testing ? (
              <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
            ) : (
              <PlugZap className="mr-1.5 h-3.5 w-3.5" />
            )}
            Test destination
          </Button>
          <Button
            type="button"
            size="sm"
            className="h-9"
            onClick={() => void handleRunNow()}
            disabled={backupInProgress || testing}
          >
            {backupInProgress ? (
              <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
            ) : (
              <Play className="mr-1.5 h-3.5 w-3.5" />
            )}
            {backupInProgress ? 'Running backup…' : 'Run backup now'}
          </Button>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            className="h-9"
            onClick={() => void refresh(false)}
            disabled={loading}
            aria-label="Refresh backup status"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          </Button>
        </div>
      </div>

      {/* Inline banners */}
      {loadError && <BackupErrorAlert>{loadError}</BackupErrorAlert>}

      {status && !status.destination_configured && status.destination_config_error && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-md border border-signal-orange/30 bg-signal-orange/10 px-3 py-2 text-xs text-signal-orange"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>{status.destination_config_error}</span>
        </div>
      )}

      {isFailing && status?.last_error && (
        <BackupErrorAlert>
          Last backup failed
          {status.consecutive_failures > 1 ? ` (${status.consecutive_failures} consecutive)` : ''}:{' '}
          {status.last_error}
        </BackupErrorAlert>
      )}

      {testBanner && <TestResultBanner result={testBanner} className="mx-0" />}

      {runError && <BackupErrorAlert>{runError}</BackupErrorAlert>}

      {runNotice && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-md border border-signal-green/30 bg-signal-green/10 px-3 py-2 text-xs text-signal-green"
        >
          <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>{runNotice}</span>
        </div>
      )}

      {activeFileActionError && <BackupErrorAlert>{activeFileActionError}</BackupErrorAlert>}

      {/* Stored backups */}
      <div className="space-y-2 border-t border-border-default pt-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h5 className="text-xs font-semibold tracking-wide text-text-tertiary uppercase">
            Stored backups
          </h5>
          {filesData?.configured && (
            <span className="text-xs text-text-tertiary">
              {filesData.total_count} {filesData.total_count === 1 ? 'archive' : 'archives'} ·{' '}
              {formatBytes(filesData.total_bytes)}
            </span>
          )}
        </div>

        {filesError && <BackupErrorAlert>{filesError}</BackupErrorAlert>}

        {filesError ? null : !filesData ? (
          <p className="text-xs text-text-tertiary">Loading stored backups…</p>
        ) : !filesData.configured ? (
          <p className="text-xs text-text-tertiary">
            Configure a valid backup destination above to store and manage archives.
          </p>
        ) : storedBackups.length === 0 ? (
          <p className="text-xs text-text-tertiary">
            No stored backups yet. Click &ldquo;Run backup now&rdquo; or wait for the next scheduled run.
          </p>
        ) : (
          <div className="divide-y divide-border-default rounded-md border border-border-default bg-surface-card">
            {storedBackups.map((entry) => (
              <div
                key={entry.filename}
                className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs"
              >
                <div className="min-w-0 flex-1">
                  <p className="truncate font-mono text-text-primary">{entry.filename}</p>
                  <p className="text-text-tertiary">
                    {formatBytes(entry.size_bytes)} · {formatTimestamp(entry.created_at)}
                  </p>
                </div>
                <div className="flex items-center gap-1.5">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="h-8 px-2.5 text-xs"
                    onClick={() => void handleDownloadStored(entry)}
                    disabled={!filesActionable || downloadingFile !== null || deletingFile !== null}
                  >
                    {downloadingFile === entry.filename ? (
                      <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                    ) : (
                      <Download className="mr-1 h-3 w-3" />
                    )}
                    Download
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="h-8 px-2 text-xs text-text-tertiary hover:text-signal-red"
                    onClick={() => setConfirmDelete(entry)}
                    disabled={!filesActionable || downloadingFile !== null || deletingFile !== null}
                    aria-label={`Delete ${entry.filename}`}
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Delete confirmation dialog */}
      <AlertDialog
        open={confirmDelete !== null}
        onOpenChange={(open) => {
          if (!open && !deletingFile) setConfirmDelete(null)
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>Delete stored backup?</AlertDialogTitle>
            <AlertDialogDescription>
              This permanently removes{' '}
              <span className="font-mono text-text-primary">{confirmDelete?.filename}</span> from
              the backup destination.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deletingFile !== null}>Cancel</AlertDialogCancel>
            <AlertDialogAction
              onClick={(e) => {
                e.preventDefault()
                void handleConfirmDelete()
              }}
              disabled={!canConfirmDelete || deletingFile !== null}
              className="bg-signal-red text-white hover:bg-signal-red/90"
            >
              {deletingFile ? 'Deleting…' : 'Delete'}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  )
}
