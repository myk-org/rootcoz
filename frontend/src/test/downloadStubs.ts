import { vi } from 'vitest'

export interface ClickedDownload {
  download: string
  href: string
  attachedDuringClick: boolean
}

/**
 * Stub browser Blob download APIs (`URL.createObjectURL`, `URL.revokeObjectURL`,
 * and `HTMLAnchorElement.prototype.click`) for jsdom tests.
 */
export function stubBlobDownloads() {
  const origCreate = Object.getOwnPropertyDescriptor(URL, 'createObjectURL')
  const origRevoke = Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL')

  const createObjectURL = vi.fn<(obj: Blob | MediaSource) => string>(() => 'blob:mock-url')
  const revokeObjectURL = vi.fn<(url: string) => void>()
  const clickedDownloads: ClickedDownload[] = []

  Object.defineProperty(URL, 'createObjectURL', {
    value: createObjectURL,
    configurable: true,
    writable: true,
  })
  Object.defineProperty(URL, 'revokeObjectURL', {
    value: revokeObjectURL,
    configurable: true,
    writable: true,
  })

  const clickSpy = vi
    .spyOn(HTMLAnchorElement.prototype, 'click')
    .mockImplementation(function (this: HTMLAnchorElement) {
      clickedDownloads.push({
        download: this.download,
        href: this.href,
        attachedDuringClick: this.isConnected,
      })
    })

  let restored = false
  const restore = () => {
    if (restored) return
    restored = true
    clickSpy.mockRestore()
    if (origCreate) Object.defineProperty(URL, 'createObjectURL', origCreate)
    else delete (URL as unknown as Record<string, unknown>).createObjectURL
    if (origRevoke) Object.defineProperty(URL, 'revokeObjectURL', origRevoke)
    else delete (URL as unknown as Record<string, unknown>).revokeObjectURL
  }

  return { createObjectURL, revokeObjectURL, clickSpy, clickedDownloads, restore }
}
