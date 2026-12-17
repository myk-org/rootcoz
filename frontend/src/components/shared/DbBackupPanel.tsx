import { useCallback, useEffect, useRef, useState } from 'react'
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

interface DbBackupPanelProps {
  /** Bumped by the parent whenever any db_backup_* setting is saved or reset. */
  refreshToken?: number
}

function formatUtcPreview(iso: string | null | undefined): string {
  if (!iso) return 'Not scheduled'
  const dt = new Date(iso)
  if (Number.isNaN(dt.getTime())) return iso
  return `${dt.toISOString().slice(0, 16).replace('T', ' ')} UTC`
}

export function DbBackupPanel({ refreshToken = 0 }: DbBackupPanelProps) {
  const [status, setStatus] = useState<DbBackupStatus | null>(null)
  const [filesData, setFilesData] = useState<DbBackupFilesResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)

  const [testing, setTesting] = useState(false)
  const [testBanner, setTestBanner] = useState<TestIntegrationResult | null>(null)

  const [running, setRunning] = useState(false)
  const [runError, setRunError] = useState<string | null>(null)
  const [runNotice, setRunNotice] = useState<string | null>(null)

  const [downloadingFile, setDownloadingFile] = useState<string | null>(null)
  const [deletingFile, setDeletingFile] = useState<string | null>(null)
  const [confirmDelete, setConfirmDelete] = useState<DbBackupEntry | null>(null)
  const [fileActionError, setFileActionError] = useState<string | null>(null)

  const mountedRef = useRef(true)
  const refreshGenRef = useRef(0)
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const refresh = useCallback(async (silent = false) => {
    const gen = ++refreshGenRef.current
    if (!silent) setLoading(true)
    setLoadError(null)
    try {
      const [nextStatus, nextFiles] = await Promise.all([
        api.get<DbBackupStatus>('/api/admin/db-backup/status'),
        api.get<DbBackupFilesResponse>('/api/admin/db-backup/files'),
      ])
      if (!mountedRef.current || gen !== refreshGenRef.current) return
      setStatus(nextStatus)
      setFilesData(nextFiles)
    } catch (err) {
      if (!mountedRef.current || gen !== refreshGenRef.current) return
      setLoadError(extractApiDetail(err) ?? 'Failed to load backup status')
    } finally {
      if (mountedRef.current && gen === refreshGenRef.current && !silent) setLoading(false)
    }
  }, [])

  useEffect(() => {
    void refresh(refreshToken > 0)
  }, [refresh, refreshToken])

  async function handleTestDestination() {
    if (testing) return
    setTesting(true)
    setTestBanner(null)
    try {
      const res = await api.post<DbBackupProbeResult>('/api/admin/db-backup/test-destination')
      if (!mountedRef.current) return
      setTestBanner({
        ok: res.ok,
        message: res.detail,
      })
      void refresh(true)
    } catch (err) {
      if (!mountedRef.current) return
      setTestBanner({
        ok: false,
        message: extractApiDetail(err) ?? 'Destination check failed',
      })
    } finally {
      if (mountedRef.current) setTesting(false)
    }
  }

  async function handleRunNow() {
    if (running) return
    setRunning(true)
    setRunError(null)
    setRunNotice(null)
    try {
      const res = await api.post<DbBackupRunResult>('/api/admin/db-backup/run')
      if (!mountedRef.current) return
      const sizeText = res.size_bytes != null ? ` (${formatBytes(res.size_bytes)})` : ''
      const prunedText = res.pruned_count > 0 ? `, pruned ${res.pruned_count} old` : ''
      setRunNotice(`Backup stored: ${res.filename ?? 'archive'}${sizeText}${prunedText}`)
      await refresh(true)
    } catch (err) {
      if (!mountedRef.current) return
      setRunError(extractApiDetail(err) ?? 'Backup run failed')
      await refresh(true)
    } finally {
      if (mountedRef.current) setRunning(false)
    }
  }

  async function handleDownloadStored(entry: DbBackupEntry) {
    if (downloadingFile) return
    setDownloadingFile(entry.filename)
    setFileActionError(null)
    try {
      const { blob, filename } = await api.getBlob(
        `/api/admin/db-backup/files/${encodeURIComponent(entry.filename)}`,
      )
      if (!mountedRef.current) return
      triggerBlobDownload(blob, filename ?? entry.filename)
    } catch (err) {
      if (!mountedRef.current) return
      setFileActionError(extractApiDetail(err) ?? `Failed to download ${entry.filename}`)
    } finally {
      if (mountedRef.current) setDownloadingFile(null)
    }
  }

  async function handleConfirmDelete() {
    if (!confirmDelete || deletingFile) return
    const target = confirmDelete
    setDeletingFile(target.filename)
    setFileActionError(null)
    try {
      await api.delete(`/api/admin/db-backup/files/${encodeURIComponent(target.filename)}`)
      if (!mountedRef.current) return
      setConfirmDelete(null)
      await refresh(true)
    } catch (err) {
      if (!mountedRef.current) return
      setFileActionError(extractApiDetail(err) ?? `Failed to delete ${target.filename}`)
      setConfirmDelete(null)
    } finally {
      if (mountedRef.current) setDeletingFile(null)
    }
  }

  if (loading && !status) {
    return (
      <div className="mt-4 space-y-2 rounded-lg border border-border-default bg-surface-elevated/40 p-4">
        <Skeleton className="h-5 w-48" />
        <Skeleton className="h-10 w-full" />
      </div>
    )
  }

  const isFailing = status?.last_status === 'failure'
  const statusBadge = status?.in_progress
    ? { label: 'Running', variant: 'default' as const }
    : isFailing
      ? { label: 'Failing', variant: 'destructive' as const }
      : status?.enabled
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
                {status?.enabled ? formatUtcPreview(status.next_run_at) : 'Schedule disabled'}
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
            disabled={testing || running}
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
            disabled={running || testing}
          >
            {running ? (
              <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
            ) : (
              <Play className="mr-1.5 h-3.5 w-3.5" />
            )}
            {running ? 'Running backup…' : 'Run backup now'}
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
      {loadError && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-md border border-signal-red/30 bg-signal-red/10 px-3 py-2 text-xs text-signal-red"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>{loadError}</span>
        </div>
      )}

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
        <div
          role="alert"
          className="flex items-start gap-2 rounded-md border border-signal-red/30 bg-signal-red/10 px-3 py-2 text-xs text-signal-red"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>
            Last backup failed
            {status.consecutive_failures > 1 ? ` (${status.consecutive_failures} consecutive)` : ''}:{' '}
            {status.last_error}
          </span>
        </div>
      )}

      {testBanner && <TestResultBanner result={testBanner} className="mx-0" />}

      {runError && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-md border border-signal-red/30 bg-signal-red/10 px-3 py-2 text-xs text-signal-red"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>{runError}</span>
        </div>
      )}

      {runNotice && (
        <div
          role="status"
          className="flex items-start gap-2 rounded-md border border-signal-green/30 bg-signal-green/10 px-3 py-2 text-xs text-signal-green"
        >
          <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>{runNotice}</span>
        </div>
      )}

      {fileActionError && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-md border border-signal-red/30 bg-signal-red/10 px-3 py-2 text-xs text-signal-red"
        >
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span>{fileActionError}</span>
        </div>
      )}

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

        {!filesData?.configured ? (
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
                    disabled={downloadingFile !== null || deletingFile !== null}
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
                    disabled={downloadingFile !== null || deletingFile !== null}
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
              disabled={deletingFile !== null}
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
