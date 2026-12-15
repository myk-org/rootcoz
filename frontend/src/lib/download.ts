/** Shared browser file-download helpers. */

/** Trigger a browser download for a direct URL via a synthetic anchor click. */
export function triggerUrlDownload(url: string, filename = ''): void {
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.style.display = 'none'
  document.body.appendChild(link)
  try {
    link.click()
  } finally {
    link.remove()
  }
}

/** Trigger a browser download for an in-memory Blob, revoking its object URL safely. */
export function triggerBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const revoke = URL.revokeObjectURL.bind(URL)
  try {
    triggerUrlDownload(url, filename)
  } catch (err) {
    revoke(url)
    throw err
  }
  window.setTimeout(() => revoke(url), 1000)
}
