import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { DbBackupPanel } from '../DbBackupPanel'
import { api, ApiError } from '@/lib/api'
import { triggerBlobDownload } from '@/lib/download'
import type { DbBackupFilesResponse, DbBackupStatus } from '@/types'

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>()
  return {
    ...actual,
    api: {
      ...actual.api,
      get: vi.fn(),
      post: vi.fn(),
      delete: vi.fn(),
      getBlob: vi.fn(),
    },
  }
})

vi.mock('@/lib/download', () => ({
  triggerBlobDownload: vi.fn(),
}))

const BASE_STATUS: DbBackupStatus = {
  enabled: true,
  destination: 'local',
  destination_display_name: 'Local directory',
  destination_configured: true,
  destination_config_error: null,
  schedule_mode: 'daily',
  interval_minutes: 30,
  interval_hours: 6,
  interval_days: 1,
  schedule_weekday: 'sun',
  schedule_time: '02:00',
  retention_count: 7,
  io_timeout_seconds: 60,
  next_run_at: '2026-04-18T02:00:00+00:00',
  in_progress: false,
  last_run_at: '2026-04-17T02:00:00+00:00',
  last_scheduled_run_at: '2026-04-17T02:00:00+00:00',
  last_success_at: '2026-04-17T02:00:00+00:00',
  last_status: 'success',
  last_trigger: 'scheduled',
  last_destination: 'local',
  last_filename: 'rootcoz-results-20260417T020000Z.db.gz',
  last_size_bytes: 2048,
  last_duration_seconds: 0.4,
  last_error: null,
  last_error_reason: null,
  consecutive_failures: 0,
  total_failures: 0,
  stored_count: 1,
  stored_bytes: 2048,
  alert_firing: false,
}

const BASE_FILES: DbBackupFilesResponse = {
  destination: 'local',
  configured: true,
  config_error: null,
  backups: [
    {
      filename: 'rootcoz-results-20260417T020000Z.db.gz',
      size_bytes: 2048,
      created_at: '2026-04-17T02:00:00+00:00',
      destination: 'local',
    },
  ],
  total_count: 1,
  total_bytes: 2048,
}

describe('DbBackupPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.get).mockImplementation(async (url: string) => {
      if (url === '/api/admin/db-backup/status') return BASE_STATUS
      if (url === '/api/admin/db-backup/files') return BASE_FILES
      throw new Error(`Unexpected GET ${url}`)
    })
  })

  it('renders schedule status, next-run preview, and stored backup list', async () => {
    render(<DbBackupPanel />)

    await waitFor(() => {
      expect(screen.getByText('2026-04-18 02:00 UTC')).toBeInTheDocument()
    })
    expect(screen.getByText('Active')).toBeInTheDocument()
    expect(screen.getByText('rootcoz-results-20260417T020000Z.db.gz')).toBeInTheDocument()
  })

  it('renders failure banner when last backup failed', async () => {
    vi.mocked(api.get).mockImplementation(async (url: string) => {
      if (url === '/api/admin/db-backup/status') {
        return {
          ...BASE_STATUS,
          last_status: 'failure',
          last_error: 'Destination I/O timed out after 60s',
          consecutive_failures: 2,
        }
      }
      return BASE_FILES
    })

    render(<DbBackupPanel />)

    await waitFor(() => {
      expect(screen.getByText('Failing')).toBeInTheDocument()
    })
    expect(screen.getByRole('alert')).toHaveTextContent('Destination I/O timed out after 60s')
  })

  it('tests destination and runs backup now with inline feedback', async () => {
    vi.mocked(api.post).mockImplementation(async (url: string) => {
      if (url === '/api/admin/db-backup/test-destination') {
        return { ok: true, destination: 'local', detail: 'Directory is reachable and writable.' }
      }
      if (url === '/api/admin/db-backup/run') {
        return {
          status: 'success',
          trigger: 'manual',
          destination: 'local',
          filename: 'rootcoz-results-20260417T120000Z.db.gz',
          size_bytes: 4096,
          pruned_count: 1,
        }
      }
      throw new Error(`Unexpected POST ${url}`)
    })

    render(<DbBackupPanel />)
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Test destination/i })).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: /Test destination/i }))
    await waitFor(() => {
      expect(screen.getByText('Directory is reachable and writable.')).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: /Run backup now/i }))
    await waitFor(() => {
      expect(screen.getByText(/rootcoz-results-20260417T120000Z\.db\.gz/)).toBeInTheDocument()
    })
  })

  it('shows inline error when Run backup now fails', async () => {
    vi.mocked(api.post).mockRejectedValueOnce(
      new ApiError(504, 'Gateway Timeout', { detail: 'Backup destination I/O timed out' }),
    )

    render(<DbBackupPanel />)
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Run backup now/i })).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: /Run backup now/i }))
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Backup destination I/O timed out')
    })
  })

  it('downloads and deletes a stored backup with confirmation', async () => {
    const blob = new Blob(['gzip-data'], { type: 'application/gzip' })
    vi.mocked(api.getBlob).mockResolvedValueOnce({
      blob,
      filename: 'rootcoz-results-20260417T020000Z.db.gz',
    })
    vi.mocked(api.delete).mockResolvedValueOnce({ deleted: true })

    render(<DbBackupPanel />)
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /^Download$/i })).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: /^Download$/i }))
    await waitFor(() => {
      expect(triggerBlobDownload).toHaveBeenCalledWith(
        blob,
        'rootcoz-results-20260417T020000Z.db.gz',
      )
    })

    fireEvent.click(
      screen.getByRole('button', { name: 'Delete rootcoz-results-20260417T020000Z.db.gz' }),
    )
    await waitFor(() => {
      expect(screen.getByRole('alertdialog')).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: /^Delete$/i }))
    await waitFor(() => {
      expect(api.delete).toHaveBeenCalledWith(
        '/api/admin/db-backup/files/rootcoz-results-20260417T020000Z.db.gz',
      )
    })
  })
})
