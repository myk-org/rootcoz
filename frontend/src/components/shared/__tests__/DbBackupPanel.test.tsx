import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, render, screen, waitFor, fireEvent } from '@testing-library/react'
import { DbBackupPanel, useBackupDownloadController } from '../DbBackupPanel'
import { api, ApiError } from '@/lib/api'
import { triggerBlobDownload } from '@/lib/download'
import { BASE_DB_BACKUP_FILES, BASE_DB_BACKUP_STATUS } from '@/test/dbBackupFixtures'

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

describe('DbBackupPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(api.get).mockImplementation(async (url: string) => {
      if (url === '/api/admin/db-backup/status') return BASE_DB_BACKUP_STATUS
      if (url === '/api/admin/db-backup/files') return BASE_DB_BACKUP_FILES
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
          ...BASE_DB_BACKUP_STATUS,
          last_status: 'failure',
          last_error: 'Destination I/O timed out after 60s',
          consecutive_failures: 2,
        }
      }
      return BASE_DB_BACKUP_FILES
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

  it.each<{
    name: string
    hidePanelOnly: boolean
    abortMode: 'none' | 'unmount-controller' | 'reset-key'
    outcome: 'resolve' | 'reject-abort'
    expectDownload: boolean
  }>([
    {
      name: 'panel unmounts while controller stays live and getBlob resolves',
      hidePanelOnly: true,
      abortMode: 'none',
      outcome: 'resolve',
      expectDownload: true,
    },
    {
      name: 'controller unmounts and aborts before getBlob resolves',
      hidePanelOnly: false,
      abortMode: 'unmount-controller',
      outcome: 'resolve',
      expectDownload: false,
    },
    {
      name: 'controller resetKey changes and getBlob rejects with AbortError while mounted',
      hidePanelOnly: false,
      abortMode: 'reset-key',
      outcome: 'reject-abort',
      expectDownload: false,
    },
  ])(
    'handles stored-backup download lifecycle when $name',
    async ({ hidePanelOnly, abortMode, outcome, expectDownload }) => {
      let resolveBlob!: (value: { blob: Blob; filename: string }) => void
      let rejectBlob!: (err: unknown) => void
      let capturedSignal: AbortSignal | undefined
      vi.mocked(api.getBlob).mockImplementationOnce((_url, signal) => {
        capturedSignal = signal
        return new Promise((resolve, reject) => {
          resolveBlob = resolve
          rejectBlob = reject
        })
      })

      function Host({ showPanel, resetKey }: { showPanel: boolean; resetKey: string }) {
        const downloadController = useBackupDownloadController(resetKey)
        return showPanel ? <DbBackupPanel downloadController={downloadController} /> : null
      }

      const { rerender, unmount } = render(<Host showPanel resetKey="admin" />)
      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^Download$/i })).toBeInTheDocument()
      })

      fireEvent.click(screen.getByRole('button', { name: /^Download$/i }))
      expect(api.getBlob).toHaveBeenCalledWith(
        '/api/admin/db-backup/files/rootcoz-results-20260417T020000Z.db.gz',
        expect.any(AbortSignal),
      )
      expect(capturedSignal?.aborted).toBe(false)

      if (hidePanelOnly) {
        rerender(<Host showPanel={false} resetKey="admin" />)
        expect(capturedSignal?.aborted).toBe(false)
      }
      if (abortMode === 'unmount-controller') {
        unmount()
        expect(capturedSignal?.aborted).toBe(true)
      }
      if (abortMode === 'reset-key') {
        rerender(<Host showPanel resetKey="other-admin" />)
        expect(capturedSignal?.aborted).toBe(true)
      }

      const blob = new Blob(['gzip-data'], { type: 'application/gzip' })
      await act(async () => {
        if (outcome === 'resolve') {
          resolveBlob({ blob, filename: 'rootcoz-results-20260417T020000Z.db.gz' })
        } else {
          rejectBlob(new DOMException('Aborted', 'AbortError'))
        }
        await Promise.resolve()
      })

      if (expectDownload) {
        expect(triggerBlobDownload).toHaveBeenCalledWith(
          blob,
          'rootcoz-results-20260417T020000Z.db.gz',
        )
      } else {
        expect(triggerBlobDownload).not.toHaveBeenCalled()
        if (abortMode === 'reset-key') {
          expect(screen.queryByRole('alert')).not.toBeInTheDocument()
        }
      }
    },
  )

  it.each<{
    name: string
    finishOnCall: number
    filesFails: boolean
  }>([
    {
      name: 'until backup finishes when /files succeeds',
      finishOnCall: 3,
      filesFails: false,
    },
    {
      name: 'and stops when /status finishes while /files fails',
      finishOnCall: 2,
      filesFails: true,
    },
  ])(
    'polls status while in_progress is true $name',
    async ({ finishOnCall, filesFails }) => {
      vi.useFakeTimers()
      try {
        let statusCalls = 0
        vi.mocked(api.get).mockImplementation(async (url: string) => {
          if (url === '/api/admin/db-backup/status') {
            statusCalls += 1
            return statusCalls < finishOnCall
              ? { ...BASE_DB_BACKUP_STATUS, in_progress: true }
              : {
                  ...BASE_DB_BACKUP_STATUS,
                  in_progress: false,
                  last_filename: 'rootcoz-results-20260417T130000Z.db.gz',
                }
          }
          if (url === '/api/admin/db-backup/files') {
            if (filesFails) {
              throw new ApiError(502, 'Bad Gateway', { detail: 'Archive listing failed' })
            }
            return BASE_DB_BACKUP_FILES
          }
          throw new Error(`Unexpected GET ${url}`)
        })

        render(<DbBackupPanel />)
        await act(async () => {
          await Promise.resolve()
        })
        expect(screen.getByText('Running')).toBeInTheDocument()
        expect(statusCalls).toBe(1)
        const runningBtn = screen.getByRole('button', { name: /Running backup…|Run backup now/i })
        expect(runningBtn).toBeDisabled()
        fireEvent.click(runningBtn)
        const testDestBtn = screen.getByRole('button', { name: /Test destination/i })
        expect(testDestBtn).toBeDisabled()
        fireEvent.click(testDestBtn)
        expect(api.post).not.toHaveBeenCalled()
        if (filesFails) {
          expect(screen.getByRole('alert')).toHaveTextContent('Archive listing failed')
          expect(
            screen.queryByText(/Configure a valid backup destination above/i),
          ).not.toBeInTheDocument()
        }

        for (let call = 2; call < finishOnCall; call += 1) {
          await act(async () => {
            await vi.advanceTimersByTimeAsync(2000)
          })
          expect(statusCalls).toBe(call)
          expect(screen.getByText('Running')).toBeInTheDocument()
          expect(
            screen.getByRole('button', { name: /Running backup…|Run backup now/i }),
          ).toBeDisabled()
          expect(screen.getByRole('button', { name: /Test destination/i })).toBeDisabled()
        }

        await act(async () => {
          await vi.advanceTimersByTimeAsync(2000)
        })
        expect(statusCalls).toBe(finishOnCall)
        expect(screen.queryByText('Running')).not.toBeInTheDocument()
        expect(screen.getByText('Active')).toBeInTheDocument()
        if (filesFails) {
          expect(screen.getByRole('alert')).toHaveTextContent('Archive listing failed')
          expect(
            screen.queryByText(/Configure a valid backup destination above/i),
          ).not.toBeInTheDocument()
        } else {
          expect(screen.getByText(/rootcoz-results-20260417T130000Z\.db\.gz/)).toBeInTheDocument()
        }

        // Polling stops once in_progress becomes false
        await act(async () => {
          await vi.advanceTimersByTimeAsync(6000)
        })
        expect(statusCalls).toBe(finishOnCall)

        // Run backup and Test destination buttons re-enable once finished
        expect(screen.getByRole('button', { name: /Test destination/i })).toBeEnabled()
        vi.mocked(api.post).mockResolvedValueOnce({
          status: 'success',
          trigger: 'manual',
          destination: 'local',
          filename: 'rootcoz-results-20260417T130500Z.db.gz',
          size_bytes: 2048,
          pruned_count: 0,
        })
        const readyBtn = screen.getByRole('button', { name: /Run backup now/i })
        expect(readyBtn).toBeEnabled()
        await act(async () => {
          fireEvent.click(readyBtn)
          await Promise.resolve()
        })
        expect(api.post).toHaveBeenCalledWith('/api/admin/db-backup/run')
      } finally {
        vi.useRealTimers()
      }
    },
  )

  it.each<{
    label: string
    consecutiveFailures: number
    recovers: boolean
    detail: string
  }>([
    {
      label: 'recovers after a transient /status failure',
      consecutiveFailures: 1,
      recovers: true,
      detail: 'Transient backup status error',
    },
    {
      label: 'stops polling and unlocks controls after 5 consecutive /status failures',
      consecutiveFailures: 5,
      recovers: false,
      detail: 'Status outage',
    },
  ])(
    '$label during an in-progress backup poll',
    async ({ consecutiveFailures, recovers, detail }) => {
      vi.useFakeTimers({ shouldAdvanceTime: true })
      try {
        let statusCalls = 0
        vi.mocked(api.get).mockImplementation(async (url: string) => {
          if (url === '/api/admin/db-backup/status') {
            statusCalls += 1
            if (statusCalls === 1) {
              return {
                ...BASE_DB_BACKUP_STATUS,
                in_progress: true,
                next_run_at: '2026-04-18T02:00:00Z',
              }
            }
            if (statusCalls <= 1 + consecutiveFailures) {
              throw new ApiError(503, 'Service Unavailable', { detail })
            }
            if (recovers && statusCalls === 2 + consecutiveFailures) {
              return {
                ...BASE_DB_BACKUP_STATUS,
                in_progress: false,
                next_run_at: '2026-04-19T02:00:00Z',
              }
            }
            throw new Error(`Unexpected /status call #${statusCalls}`)
          }
          if (url === '/api/admin/db-backup/files') return BASE_DB_BACKUP_FILES
          throw new Error(`Unexpected GET ${url}`)
        })

        render(<DbBackupPanel />)
        await act(async () => {
          await Promise.resolve()
        })
        expect(statusCalls).toBe(1)
        expect(screen.getByText('Running')).toBeInTheDocument()
        expect(screen.getByText('2026-04-18 02:00 UTC')).toBeInTheDocument()
        expect(screen.getByRole('button', { name: /Running backup…/i })).toBeDisabled()
        expect(screen.getByRole('button', { name: /Test destination/i })).toBeDisabled()

        for (let failure = 1; failure <= consecutiveFailures; failure += 1) {
          await act(async () => {
            await vi.advanceTimersByTimeAsync(2000)
          })
          expect(statusCalls).toBe(1 + failure)
          expect(screen.getByRole('alert')).toHaveTextContent(detail)
          expect(screen.queryByText('Running')).not.toBeInTheDocument()
          expect(screen.queryByText('2026-04-18 02:00 UTC')).not.toBeInTheDocument()
          expect(screen.getAllByText('Unavailable').length).toBeGreaterThanOrEqual(1)
          if (recovers || failure < consecutiveFailures) {
            expect(screen.getByRole('button', { name: /Running backup…/i })).toBeDisabled()
            expect(screen.getByRole('button', { name: /Test destination/i })).toBeDisabled()
          }
        }

        if (recovers) {
          await act(async () => {
            await vi.advanceTimersByTimeAsync(2000)
          })
          expect(statusCalls).toBe(2 + consecutiveFailures)
          expect(screen.queryByRole('alert')).not.toBeInTheDocument()
          expect(screen.getByText('Active')).toBeInTheDocument()
          expect(screen.getByText('2026-04-19 02:00 UTC')).toBeInTheDocument()
          expect(screen.getByRole('button', { name: /Run backup now/i })).toBeEnabled()
          expect(screen.getByRole('button', { name: /Test destination/i })).toBeEnabled()
        } else {
          expect(screen.getByRole('alert')).toHaveTextContent(detail)
          expect(screen.getByRole('button', { name: /Run backup now/i })).toBeEnabled()
          expect(screen.getByRole('button', { name: /Test destination/i })).toBeEnabled()
        }

        const expectedFinalCalls = statusCalls
        await act(async () => {
          await vi.advanceTimersByTimeAsync(4000)
        })
        expect(statusCalls).toBe(expectedFinalCalls)
      } finally {
        vi.useRealTimers()
      }
    },
  )

  it.each<{ outcome: 'success' | 'failure' }>([
    { outcome: 'success' },
    { outcome: 'failure' },
  ])(
    'clears loading state on silent mount (refreshToken > 0) when initial fetch ends in $outcome',
    async ({ outcome }) => {
      if (outcome === 'failure') {
        vi.mocked(api.get).mockRejectedValueOnce(
          new ApiError(503, 'Service Unavailable', { detail: 'Backup status unavailable' }),
        )
      }

      render(<DbBackupPanel refreshToken={1} />)

      const refreshBtn = await screen.findByRole('button', { name: 'Refresh backup status' })
      await waitFor(() => expect(refreshBtn).not.toBeDisabled())

      if (outcome === 'success') {
        expect(screen.getByText('Active')).toBeInTheDocument()
        expect(screen.getByText('2026-04-18 02:00 UTC')).toBeInTheDocument()
      } else {
        expect(screen.getByRole('alert')).toHaveTextContent('Backup status unavailable')
        const callsBeforeRetry = vi.mocked(api.get).mock.calls.length
        fireEvent.click(refreshBtn)
        await waitFor(() => {
          expect(vi.mocked(api.get).mock.calls.length).toBeGreaterThan(callsBeforeRetry)
          expect(screen.getByText('Active')).toBeInTheDocument()
        })
      }
    },
  )

  const makeSharedBackupFiles = (
    destination: 'local' | 's3',
    filename = 'backup-shared.tar.gz',
  ) => ({
    ...BASE_DB_BACKUP_FILES,
    destination,
    backups: [
      {
        filename,
        size_bytes: destination === 'local' ? 2048 : 4096,
        created_at:
          destination === 'local' ? '2026-04-17T02:00:00+00:00' : '2026-04-18T02:00:00+00:00',
        destination,
      },
    ],
  })

  it('clears stale stored backups and pending delete dialog on destination switch with failed /files refresh', async () => {
    const destAFiles = makeSharedBackupFiles('local')
    const destBFiles = makeSharedBackupFiles('s3')

    let phase: 'dest-a' | 'dest-b-fail' | 'dest-c-pending' | 'dest-b-ok' = 'dest-a'
    let resolvePendingFiles!: (value: typeof destBFiles) => void
    vi.mocked(api.get).mockImplementation(async (url: string) => {
      if (url === '/api/admin/db-backup/status') {
        return phase === 'dest-a'
          ? BASE_DB_BACKUP_STATUS
          : { ...BASE_DB_BACKUP_STATUS, destination: 's3' }
      }
      if (url === '/api/admin/db-backup/files') {
        if (phase === 'dest-a') return destAFiles
        if (phase === 'dest-b-fail') {
          throw new ApiError(502, 'Bad Gateway', { detail: 'Destination B listing failed' })
        }
        if (phase === 'dest-c-pending') {
          return new Promise((resolve) => {
            resolvePendingFiles = resolve
          })
        }
        return destBFiles
      }
      throw new Error(`Unexpected GET ${url}`)
    })
    vi.mocked(api.delete).mockResolvedValueOnce({ deleted: true })

    const { rerender } = render(<DbBackupPanel refreshToken={0} />)
    await waitFor(() => {
      expect(screen.getByText('backup-shared.tar.gz')).toBeInTheDocument()
    })

    // Open delete confirmation dialog for Destination A's archive
    fireEvent.click(screen.getByRole('button', { name: 'Delete backup-shared.tar.gz' }))
    await waitFor(() => {
      expect(screen.getByRole('alertdialog')).toBeInTheDocument()
    })

    // Switch destination (refreshToken 0 -> 1) while Destination B /files rejects
    phase = 'dest-b-fail'
    rerender(<DbBackupPanel refreshToken={1} />)

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Destination B listing failed')
    })
    expect(screen.queryByText('backup-shared.tar.gz')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Download$/i })).not.toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: 'Delete backup-shared.tar.gz' }),
    ).not.toBeInTheDocument()
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
    expect(api.delete).not.toHaveBeenCalled()
    expect(
      screen.queryByText(/Configure a valid backup destination above/i),
    ).not.toBeInTheDocument()

    // Switch destination again (refreshToken 1 -> 2): previous listing error clears while new /files loads
    phase = 'dest-c-pending'
    rerender(<DbBackupPanel refreshToken={2} />)

    await waitFor(() => {
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(screen.getByText('Loading stored backups…')).toBeInTheDocument()
    })

    // Resolve the new destination's /files request
    phase = 'dest-b-ok'
    await act(async () => {
      resolvePendingFiles(destBFiles)
      await Promise.resolve()
    })

    await waitFor(() => {
      expect(screen.getByText('backup-shared.tar.gz')).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('button', { name: 'Delete backup-shared.tar.gz' }))
    await waitFor(() => {
      expect(screen.getByRole('alertdialog')).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('button', { name: /^Delete$/i }))
    await waitFor(() => {
      expect(api.delete).toHaveBeenCalledWith(
        '/api/admin/db-backup/files/backup-shared.tar.gz',
      )
    })
  })

  it('closes pending delete dialog when refresh fulfills with a different destination containing the same filename', async () => {
    let destination: 'local' | 's3' = 'local'
    vi.mocked(api.get).mockImplementation(async (url: string) => {
      if (url === '/api/admin/db-backup/status') {
        return { ...BASE_DB_BACKUP_STATUS, destination }
      }
      if (url === '/api/admin/db-backup/files') {
        return makeSharedBackupFiles(destination)
      }
      throw new Error(`Unexpected GET ${url}`)
    })

    render(<DbBackupPanel refreshToken={0} />)
    await waitFor(() => {
      expect(screen.getByText('backup-shared.tar.gz')).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: 'Delete backup-shared.tar.gz' }))
    await waitFor(() => {
      expect(screen.getByRole('alertdialog')).toBeInTheDocument()
    })

    destination = 's3'
    fireEvent.click(
      screen.getByRole('button', { name: 'Refresh backup status', hidden: true }),
    )

    await waitFor(() => {
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
    })
    expect(screen.getByText('backup-shared.tar.gz')).toBeInTheDocument()
    expect(api.delete).not.toHaveBeenCalled()
  })

  it.each<{ outcome: 'fulfilled' | 'rejected' }>([
    { outcome: 'fulfilled' },
    { outcome: 'rejected' },
  ])(
    'ignores in-flight token-0 /files $outcome settling after refreshToken changes and issues one fetch per token',
    async ({ outcome }) => {
      let resolveToken0Files!: (value: typeof BASE_DB_BACKUP_FILES) => void
      let rejectToken0Files!: (err: unknown) => void
      let resolveToken1Files!: (value: typeof BASE_DB_BACKUP_FILES) => void
      let filesCalls = 0
      let statusCalls = 0
      vi.mocked(api.get).mockImplementation(async (url: string) => {
        if (url === '/api/admin/db-backup/status') {
          statusCalls += 1
          return BASE_DB_BACKUP_STATUS
        }
        if (url === '/api/admin/db-backup/files') {
          filesCalls += 1
          if (filesCalls === 1) return makeSharedBackupFiles('local')
          if (filesCalls === 2) {
            return new Promise((resolve, reject) => {
              resolveToken0Files = resolve
              rejectToken0Files = reject
            })
          }
          return new Promise((resolve) => {
            resolveToken1Files = resolve
          })
        }
        throw new Error(`Unexpected GET ${url}`)
      })

      const { rerender } = render(<DbBackupPanel refreshToken={0} />)
      await waitFor(() => {
        expect(screen.getByText('backup-shared.tar.gz')).toBeInTheDocument()
      })
      expect(statusCalls).toBe(1)
      expect(filesCalls).toBe(1)

      // Start an in-flight refresh under token 0
      fireEvent.click(screen.getByRole('button', { name: 'Refresh backup status' }))
      expect(statusCalls).toBe(2)
      expect(filesCalls).toBe(2)

      rerender(<DbBackupPanel refreshToken={1} />)

      await act(async () => {
        if (outcome === 'fulfilled') {
          resolveToken0Files(makeSharedBackupFiles('local'))
        } else {
          rejectToken0Files(new ApiError(502, 'Bad Gateway', { detail: 'Stale token-0 error' }))
        }
        await Promise.resolve()
      })

      expect(statusCalls).toBe(3)
      expect(filesCalls).toBe(3)
      expect(screen.getByText('Loading stored backups…')).toBeInTheDocument()
      expect(screen.queryByText('backup-shared.tar.gz')).not.toBeInTheDocument()
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()

      await act(async () => {
        resolveToken1Files(makeSharedBackupFiles('s3'))
        await Promise.resolve()
      })
      expect(screen.getByText('backup-shared.tar.gz')).toBeInTheDocument()
    },
  )

  const mockDestinationAwareGets = (
    getDestination: () => 'local' | 's3',
    onFilesCall?: () => void,
  ) => {
    vi.mocked(api.get).mockImplementation(async (url: string) => {
      const destination = getDestination()
      if (url === '/api/admin/db-backup/status') {
        return { ...BASE_DB_BACKUP_STATUS, destination }
      }
      if (url === '/api/admin/db-backup/files') {
        onFilesCall?.()
        return makeSharedBackupFiles(
          destination,
          destination === 'local' ? 'local-archive.db.gz' : 's3-archive.db.gz',
        )
      }
      throw new Error(`Unexpected GET ${url}`)
    })
  }

  it('keeps the new destination listing visible when an earlier Test destination finishes after refreshToken bumps', async () => {
    let destination: 'local' | 's3' = 'local'
    let filesCalls = 0
    let resolveProbe!: (value: { ok: boolean; destination: string; detail: string }) => void

    mockDestinationAwareGets(
      () => destination,
      () => {
        filesCalls += 1
      },
    )
    vi.mocked(api.post).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveProbe = resolve
        }),
    )

    const { rerender } = render(<DbBackupPanel refreshToken={0} />)
    await waitFor(() => {
      expect(screen.getByText('local-archive.db.gz')).toBeInTheDocument()
    })

    // Start Test destination under refreshToken 0
    fireEvent.click(screen.getByRole('button', { name: /Test destination/i }))
    expect(api.post).toHaveBeenCalledWith('/api/admin/db-backup/test-destination')

    // Switch destination (refreshToken 0 -> 1) and load the new destination listing
    destination = 's3'
    rerender(<DbBackupPanel refreshToken={1} />)
    await waitFor(() => {
      expect(screen.getByText('s3-archive.db.gz')).toBeInTheDocument()
    })
    const callsBeforeResolve = filesCalls

    // Resolve the earlier Test destination POST; its follow-up refresh must tag token 1, not token 0
    await act(async () => {
      resolveProbe({ ok: true, destination: 'local', detail: 'Local destination writable' })
      await Promise.resolve()
    })

    await waitFor(() => {
      expect(filesCalls).toBe(callsBeforeResolve + 1)
    })
    expect(screen.getByText('s3-archive.db.gz')).toBeInTheDocument()
    expect(screen.queryByText('Loading stored backups…')).not.toBeInTheDocument()
    expect(screen.queryByText('Local destination writable')).not.toBeInTheDocument()
  })

  it.each<{ label: string; unmountDuringSwitch: boolean }>([
    { label: 'while mounted', unmountDuringSwitch: false },
    { label: 'while unmounted before remounting', unmountDuringSwitch: true },
  ])(
    'suppresses stale download rejection after errorScope bumps $label and unlocks download cleanly',
    async ({ unmountDuringSwitch }) => {
      let destination: 'local' | 's3' = 'local'
      let rejectBlob!: (err: unknown) => void

      mockDestinationAwareGets(() => destination)
      vi.mocked(api.getBlob).mockImplementationOnce(
        () =>
          new Promise((_resolve, reject) => {
            rejectBlob = reject
          }),
      )

      function Host({ refreshToken, showPanel }: { refreshToken: number; showPanel: boolean }) {
        const downloadController = useBackupDownloadController('admin', refreshToken)
        return showPanel ? (
          <DbBackupPanel refreshToken={refreshToken} downloadController={downloadController} />
        ) : null
      }

      const { rerender } = render(<Host refreshToken={0} showPanel={true} />)
      await waitFor(() => {
        expect(screen.getByText('local-archive.db.gz')).toBeInTheDocument()
      })

      // Start downloading under errorScope 0
      fireEvent.click(screen.getByRole('button', { name: /^Download$/i }))
      expect(api.getBlob).toHaveBeenCalledWith(
        '/api/admin/db-backup/files/local-archive.db.gz',
        expect.any(AbortSignal),
      )

      destination = 's3'
      if (unmountDuringSwitch) {
        rerender(<Host refreshToken={0} showPanel={false} />)
        rerender(<Host refreshToken={1} showPanel={false} />)
      } else {
        rerender(<Host refreshToken={1} showPanel={true} />)
        await waitFor(() => {
          expect(screen.getByText('s3-archive.db.gz')).toBeInTheDocument()
        })
        expect(screen.getByRole('button', { name: /^Download$/i })).toBeDisabled()
      }

      // Reject the in-flight download from errorScope 0
      await act(async () => {
        rejectBlob(new ApiError(500, 'Internal Server Error', { detail: 'Stale download failed' }))
        await Promise.resolve()
      })

      if (unmountDuringSwitch) {
        rerender(<Host refreshToken={1} showPanel={true} />)
        await waitFor(() => {
          expect(screen.getByText('s3-archive.db.gz')).toBeInTheDocument()
        })
      }

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^Download$/i })).not.toBeDisabled()
      })
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(screen.getByText('s3-archive.db.gz')).toBeInTheDocument()
    },
  )

  it('clears stale status, schedule, last run, and run notice when /status fails but /files succeeds after refreshToken switch', async () => {
    let phase: 'local' | 's3-status-down' = 'local'
    vi.mocked(api.get).mockImplementation(async (url: string) => {
      if (url === '/api/admin/db-backup/status') {
        if (phase === 's3-status-down') {
          throw new ApiError(503, 'Service Unavailable', { detail: 'Status service down' })
        }
        return {
          ...BASE_DB_BACKUP_STATUS,
          destination: 'local',
          next_run_at: '2026-04-18T02:00:00Z',
          last_filename: 'old-local.db.gz',
        }
      }
      if (url === '/api/admin/db-backup/files') {
        return makeSharedBackupFiles(
          phase === 'local' ? 'local' : 's3',
          phase === 'local' ? 'local-archive.db.gz' : 's3-archive.db.gz',
        )
      }
      throw new Error(`Unexpected GET ${url}`)
    })
    vi.mocked(api.post).mockResolvedValueOnce({
      status: 'success',
      trigger: 'manual',
      destination: 'local',
      filename: 'manual-local.db.gz',
      size_bytes: 1024,
      pruned_count: 0,
    })

    const { rerender } = render(<DbBackupPanel refreshToken={0} />)
    await waitFor(() => {
      expect(screen.getByText('Active')).toBeInTheDocument()
      expect(screen.getByText('2026-04-18 02:00 UTC')).toBeInTheDocument()
      expect(screen.getByText(/old-local\.db\.gz/)).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: /Run backup now/i }))
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent('Backup stored: manual-local.db.gz')
      expect(screen.getByRole('button', { name: /Run backup now/i })).toBeEnabled()
    })

    phase = 's3-status-down'
    rerender(<DbBackupPanel refreshToken={1} />)

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Status service down')
      expect(screen.getByText('s3-archive.db.gz')).toBeInTheDocument()
    })

    expect(screen.queryByText('Active')).not.toBeInTheDocument()
    expect(screen.queryByText('2026-04-18 02:00 UTC')).not.toBeInTheDocument()
    expect(screen.queryByText(/old-local\.db\.gz/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Backup stored:/)).not.toBeInTheDocument()
    expect(screen.queryByRole('status')).not.toBeInTheDocument()

    expect(screen.getAllByText('Unavailable').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText(/Next scheduled backup:/i)).toHaveTextContent(
      'Next scheduled backup: Unavailable',
    )
    expect(screen.queryByText('Disabled')).not.toBeInTheDocument()
    expect(screen.queryByText('Schedule disabled')).not.toBeInTheDocument()

    expect(screen.getByRole('button', { name: /^Download$/i })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'Delete s3-archive.db.gz' })).toBeEnabled()
  })

  it.each<{ outcome: 'resolves' | 'rejects' }>([
    { outcome: 'resolves' },
    { outcome: 'rejects' },
  ])(
    'suppresses stale Run backup now feedback when token-0 run $outcome after refreshToken switches',
    async ({ outcome }) => {
      let destination: 'local' | 's3' = 'local'
      let resolveRun!: (value: {
        filename: string
        size_bytes: number
        pruned_count: number
      }) => void
      let rejectRun!: (err: unknown) => void

      mockDestinationAwareGets(() => destination)
      vi.mocked(api.post).mockImplementationOnce(
        () =>
          new Promise((resolve, reject) => {
            resolveRun = resolve
            rejectRun = reject
          }),
      )

      const { rerender } = render(<DbBackupPanel refreshToken={0} />)
      await waitFor(() => {
        expect(screen.getByText('local-archive.db.gz')).toBeInTheDocument()
      })

      fireEvent.click(screen.getByRole('button', { name: /Run backup now/i }))
      expect(api.post).toHaveBeenCalledWith('/api/admin/db-backup/run')
      expect(screen.getByRole('button', { name: /Running backup…/i })).toBeDisabled()

      destination = 's3'
      rerender(<DbBackupPanel refreshToken={1} />)
      await waitFor(() => {
        expect(screen.getByText('s3-archive.db.gz')).toBeInTheDocument()
        expect(screen.getByText('Active')).toBeInTheDocument()
      })

      await act(async () => {
        if (outcome === 'resolves') {
          resolveRun({ filename: 'stale-local.db.gz', size_bytes: 1024, pruned_count: 0 })
        } else {
          rejectRun(new ApiError(500, 'Internal Server Error', { detail: 'Old local disk full' }))
        }
        await Promise.resolve()
      })

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /Run backup now/i })).toBeEnabled()
      })
      expect(screen.queryByText(/Backup stored: stale-local\.db\.gz/)).not.toBeInTheDocument()
      expect(screen.queryByRole('status')).not.toBeInTheDocument()
      expect(screen.queryByText(/Old local disk full/)).not.toBeInTheDocument()
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(screen.getByText('s3-archive.db.gz')).toBeInTheDocument()
      expect(screen.getByText('Active')).toBeInTheDocument()
    },
  )

  it('suppresses stale delete rejection after refreshToken switch and re-enables new destination actions', async () => {
    let destination: 'local' | 's3' = 'local'
    let rejectDelete!: (err: unknown) => void

    mockDestinationAwareGets(() => destination)
    vi.mocked(api.delete).mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectDelete = reject
        }),
    )

    const { rerender } = render(<DbBackupPanel refreshToken={0} />)
    await waitFor(() => {
      expect(screen.getByText('local-archive.db.gz')).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: 'Delete local-archive.db.gz' }))
    await waitFor(() => {
      expect(screen.getByRole('alertdialog')).toBeInTheDocument()
    })
    fireEvent.click(screen.getByRole('button', { name: /^Delete$/i }))
    expect(api.delete).toHaveBeenCalledWith('/api/admin/db-backup/files/local-archive.db.gz')

    destination = 's3'
    rerender(<DbBackupPanel refreshToken={1} />)
    await waitFor(() => {
      expect(screen.getByText('s3-archive.db.gz')).toBeInTheDocument()
    })
    expect(screen.getByRole('button', { name: /^Download$/i })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Delete s3-archive.db.gz' })).toBeDisabled()

    await act(async () => {
      rejectDelete(new ApiError(500, 'Internal Server Error', { detail: 'Old directory gone' }))
      await Promise.resolve()
    })

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /^Download$/i })).toBeEnabled()
      expect(screen.getByRole('button', { name: 'Delete s3-archive.db.gz' })).toBeEnabled()
    })
    expect(screen.queryByText(/Old directory gone/)).not.toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByText('s3-archive.db.gz')).toBeInTheDocument()
  })
})
