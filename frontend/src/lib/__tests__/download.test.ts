import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { stubBlobDownloads } from '@/test/downloadStubs'
import { triggerBlobDownload, triggerUrlDownload } from '../download'

describe('download helpers', () => {
  let downloads: ReturnType<typeof stubBlobDownloads>

  beforeEach(() => {
    vi.useFakeTimers()
    downloads = stubBlobDownloads()
  })

  afterEach(() => {
    downloads.restore()
    vi.useRealTimers()
  })

  it.each([
    ['default empty download attribute', '/api/admin/db-backup', undefined, ''],
    ['explicit filename', '/api/admin/audit/export?format=csv', 'audit-export.csv', 'audit-export.csv'],
  ])('triggerUrlDownload handles %s', (_label, url, filename, expectedDownload) => {
    triggerUrlDownload(url, filename)

    expect(downloads.clickedDownloads).toHaveLength(1)
    expect(downloads.clickedDownloads[0].attachedDuringClick).toBe(true)
    expect(downloads.clickedDownloads[0].href.endsWith(url)).toBe(true)
    expect(downloads.clickedDownloads[0].download).toBe(expectedDownload)
    expect(document.body.querySelectorAll('a')).toHaveLength(0)
    expect(downloads.createObjectURL).not.toHaveBeenCalled()
  })

  it('triggerBlobDownload attaches anchor, clicks, and defers URL revocation for 1000ms', () => {
    const blob = new Blob(['gz-bytes'], { type: 'application/gzip' })
    triggerBlobDownload(blob, 'rootcoz-results.db.gz')

    expect(downloads.createObjectURL).toHaveBeenCalledWith(blob)
    expect(downloads.clickedDownloads).toEqual([
      { href: 'blob:mock-url', download: 'rootcoz-results.db.gz', attachedDuringClick: true },
    ])
    expect(document.body.querySelectorAll('a')).toHaveLength(0)

    expect(downloads.revokeObjectURL).not.toHaveBeenCalled()
    vi.advanceTimersByTime(999)
    expect(downloads.revokeObjectURL).not.toHaveBeenCalled()
    vi.advanceTimersByTime(1)
    expect(downloads.revokeObjectURL).toHaveBeenCalledTimes(1)
    expect(downloads.revokeObjectURL).toHaveBeenCalledWith('blob:mock-url')
  })

  it('triggerBlobDownload revokes object URL synchronously without duplicate revocation when click throws', () => {
    downloads.clickSpy.mockImplementationOnce(() => {
      throw new Error('click blocked')
    })

    expect(() => triggerBlobDownload(new Blob(['gz-bytes']), 'rootcoz-results.db.gz')).toThrow('click blocked')

    expect(downloads.clickSpy).toHaveBeenCalledTimes(1)
    expect(document.body.querySelectorAll('a')).toHaveLength(0)
    expect(downloads.revokeObjectURL).toHaveBeenCalledTimes(1)
    expect(downloads.revokeObjectURL).toHaveBeenCalledWith('blob:mock-url')

    vi.advanceTimersByTime(2000)
    expect(downloads.revokeObjectURL).toHaveBeenCalledTimes(1)
  })
})
