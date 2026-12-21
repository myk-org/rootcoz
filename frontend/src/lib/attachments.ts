import { useEffect, useState } from 'react'
import { api } from '@/lib/api'
import type {
  Capabilities,
  IssueAttachmentFileSummary,
  IssueAttachmentUpload,
} from '@/types'

export const DEFAULT_MAX_ATTACHMENT_FILES = 3
export const DEFAULT_MAX_ATTACHMENT_FILE_BYTES = 5 * 1024 * 1024
export const DEFAULT_MAX_ATTACHMENT_TOTAL_BYTES = 10 * 1024 * 1024

export interface AttachmentLimits {
  maxFiles?: number
  maxFileBytes?: number
  maxTotalBytes?: number
}

function isValidNonNegativeLimit(value: number): boolean {
  return Number.isFinite(value) && value >= 0
}

function isValidPositiveLimit(value: number): boolean {
  return Number.isFinite(value) && Math.floor(value) >= 1
}

export function validateAttachmentSelection(
  files: File[],
  limits: AttachmentLimits = {},
): string | null {
  if (files.length === 0) return null
  const {
    maxFiles = DEFAULT_MAX_ATTACHMENT_FILES,
    maxFileBytes = DEFAULT_MAX_ATTACHMENT_FILE_BYTES,
    maxTotalBytes = DEFAULT_MAX_ATTACHMENT_TOTAL_BYTES,
  } = limits
  if (
    !isValidNonNegativeLimit(maxFiles) ||
    !isValidNonNegativeLimit(maxFileBytes) ||
    !isValidNonNegativeLimit(maxTotalBytes)
  ) {
    return 'Attachment limits are unavailable.'
  }
  const normalizedMaxFiles = Math.floor(maxFiles)
  const normalizedMaxFileBytes = Math.floor(maxFileBytes)
  const normalizedMaxTotalBytes = Math.floor(maxTotalBytes)
  if (files.length > normalizedMaxFiles) {
    return `Cannot attach more than ${normalizedMaxFiles} ${normalizedMaxFiles === 1 ? 'file' : 'files'} (${files.length} selected).`
  }
  const invalidSize = files.filter((file) => !isValidNonNegativeLimit(file.size))
  if (invalidSize.length > 0) {
    const names = invalidSize.map((file) => file.name).join(', ')
    return `${names} ${invalidSize.length === 1 ? 'has' : 'have'} an invalid file size.`
  }
  const emptyFiles = files.filter((file) => file.size === 0)
  if (emptyFiles.length > 0) {
    const names = emptyFiles.map((file) => file.name).join(', ')
    return `${names} ${emptyFiles.length === 1 ? 'is' : 'are'} empty and cannot be attached.`
  }
  const oversized = files.filter((file) => file.size > normalizedMaxFileBytes)
  if (oversized.length > 0) {
    const names = oversized.map((file) => `${file.name} (${formatAttachmentBytes(file.size)})`).join(', ')
    return `${names} ${oversized.length === 1 ? 'exceeds' : 'exceed'} the ${formatAttachmentBytes(normalizedMaxFileBytes)} per-file limit.`
  }
  const totalBytes = files.reduce((sum, file) => sum + file.size, 0)
  if (totalBytes > normalizedMaxTotalBytes) {
    return `Selected files total ${formatAttachmentBytes(totalBytes)}, exceeding the ${formatAttachmentBytes(normalizedMaxTotalBytes)} total limit.`
  }
  return null
}

function readFileAsAttachmentUpload(file: File): Promise<IssueAttachmentUpload> {
  return new Promise<IssueAttachmentUpload>((resolve, reject) => {
    const reader = new FileReader()
    const fail = () => reject(new Error(`Could not read ${file.name}. Select the file again before creating the issue.`))
    reader.onerror = fail
    reader.onabort = fail
    reader.onload = () => {
      if (typeof reader.result !== 'string' || !reader.result.includes(',')) {
        fail()
        return
      }
      resolve({ filename: file.name, data_b64: reader.result.substring(reader.result.indexOf(',') + 1) })
    }
    try {
      reader.readAsDataURL(file)
    } catch {
      fail()
    }
  })
}

/** Read only at create time; never persist bytes or include them in AI previews. */
export async function filesToAttachmentPayload(
  files: File[],
  limits: AttachmentLimits = {},
): Promise<IssueAttachmentUpload[]> {
  if (files.length === 0) return []
  const rejection = validateAttachmentSelection(files, limits)
  if (rejection) {
    throw new Error(rejection)
  }
  const encoded: IssueAttachmentUpload[] = []
  for (const file of files) {
    encoded.push(await readFileAsAttachmentUpload(file))
  }
  return encoded
}

export interface CapabilityReadState {
  loaded: boolean
  capabilities: Capabilities | null
}

/**
 * Read `/api/capabilities` when `enabled` flips true unless an already-loaded
 * capability snapshot (such as `ResultResponse.capabilities` on ReportPage) is
 * supplied. Resets on close so reopening reflects current server settings.
 */
export function useCapabilities(
  enabled: boolean,
  preloaded?: CapabilityReadState,
): CapabilityReadState {
  const [state, setState] = useState<CapabilityReadState>({
    loaded: false,
    capabilities: null,
  })
  const skipFetch = !!preloaded?.loaded
  useEffect(() => {
    if (!enabled || skipFetch) return
    let ignore = false
    api
      .get<Capabilities>('/api/capabilities')
      .then((caps) => {
        if (ignore) return
        setState({ loaded: true, capabilities: caps ?? null })
      })
      .catch(() => {
        if (ignore) return
        setState({ loaded: true, capabilities: null })
      })
    return () => {
      ignore = true
      setState((prev) => (prev.loaded ? { loaded: false, capabilities: null } : prev))
    }
  }, [enabled, skipFetch])
  return preloaded?.loaded ? preloaded : state
}

export function formatAttachmentBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) {
    return '0 bytes'
  }
  const wholeBytes = Math.floor(bytes)
  const mib = 1024 * 1024
  return wholeBytes >= mib && wholeBytes % mib === 0
    ? `${wholeBytes / mib} MiB`
    : `${wholeBytes.toLocaleString()} bytes`
}

export type IssueAttachmentDialogSurface = 'report_github' | 'report_gitlab' | 'report_jira' | 'feedback'

export function attachmentPickerPropsFromCapability(
  capabilities: Capabilities | null | undefined,
  loaded: boolean,
  surface: IssueAttachmentDialogSurface,
): {
  disabledReason?: string
  hint?: string
  maxFiles?: number
  maxFileBytes?: number
  maxTotalBytes?: number
} {
  if (!loaded) {
    return { disabledReason: 'Checking attachment capabilities...' }
  }
  const ia = capabilities?.issue_attachments
  const entry = ia?.[surface]
  if (!ia || !entry) {
    return { disabledReason: 'Attachment capabilities are unavailable right now.' }
  }
  if (!entry.available) {
    switch (entry.reason) {
      case 'public_base_url_required':
        return { disabledReason: 'Attachments require PUBLIC_BASE_URL to be configured on this server.' }
      case 'tracker_disabled':
        return { disabledReason: 'Attachments are unavailable because this issue tracker is disabled on this server.' }
      case 'browser_chat_unsupported':
        return { disabledReason: 'Browser chat cannot attach files. Use the report or feedback dialog, or the terminal with --attach.' }
      default:
        return { disabledReason: 'Attachments are unavailable on this server.' }
    }
  }
  if (
    !isValidPositiveLimit(ia.max_files) ||
    !isValidPositiveLimit(ia.max_file_bytes) ||
    !isValidPositiveLimit(ia.max_total_bytes)
  ) {
    return { disabledReason: 'Attachment capabilities are unavailable right now.' }
  }
  const maxFiles = Math.floor(ia.max_files)
  const maxFileBytes = Math.floor(ia.max_file_bytes)
  const maxTotalBytes = Math.floor(ia.max_total_bytes)
  return {
    hint: `Up to ${maxFiles} ${maxFiles === 1 ? 'file' : 'files'} (${formatAttachmentBytes(maxFileBytes)} each, ${formatAttachmentBytes(maxTotalBytes)} total).`,
    maxFiles,
    maxFileBytes,
    maxTotalBytes,
  }
}

export function describeAttachmentDelivery(file: IssueAttachmentFileSummary): string {
  switch (file.delivery) {
    case 'hosted':
      return 'Hosted link in issue body'
    case 'native_and_hosted':
      return 'Attached in Jira + hosted link'
    case 'fallback_only':
      if (file.reason === 'native_refused') {
        return 'Hosted fallback link only (Jira refused native upload)'
      }
      if (file.reason === 'native_unreachable') {
        return 'Hosted fallback link only (Jira native upload unreachable)'
      }
      if (file.reason === 'invalid_issue_key') {
        return 'Hosted fallback link only (Jira key unavailable for native upload)'
      }
      return 'Hosted fallback link only'
    case 'native_outcome_unknown':
      return 'Jira native outcome unknown; hosted link in issue body'
  }
}
