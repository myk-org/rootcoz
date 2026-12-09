import { useEffect, useRef, useState } from 'react'
import { AlertTriangle, ArrowRight, Check, Loader2, RotateCcw, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { api, ApiError, extractApiDetail } from '@/lib/api'
import { emitSettingsChanged } from '@/lib/supportChat'
import type { SupportChatProposal, SupportChatProposalStatus } from '@/types'

export interface SupportProposalCardProps {
  proposal: SupportChatProposal
  onProposalUpdated: (updated: SupportChatProposal) => void
}

const STATUS_BADGE: Record<SupportChatProposalStatus, { label: string; className: string }> = {
  pending: {
    label: 'Pending',
    className: 'border-signal-amber/30 bg-signal-amber/15 text-signal-amber',
  },
  applied: {
    label: 'Applied',
    className: 'border-signal-green/30 bg-signal-green/15 text-signal-green',
  },
  cancelled: {
    label: 'Cancelled',
    className: 'border-border-muted bg-surface-elevated text-text-tertiary',
  },
  expired: {
    label: 'Expired',
    className: 'border-border-muted bg-surface-elevated text-text-tertiary',
  },
}

function formatProposalError(err: unknown, action: 'apply' | 'cancel'): string {
  const detail = extractApiDetail(err)
  if (detail) return detail
  if (err instanceof ApiError) {
    if (err.status === 409) {
      return 'Setting changed since this proposal was created. Ask Support Chat to propose again.'
    }
    if (err.status === 403) {
      return 'Write access is disabled or this setting cannot be modified from Support Chat.'
    }
    return `Failed to ${action} proposal (HTTP ${err.status}).`
  }
  return err instanceof Error ? err.message : `Failed to ${action} proposal.`
}

export function SupportProposalCard({ proposal, onProposalUpdated }: SupportProposalCardProps) {
  const [submitting, setSubmitting] = useState<'apply' | 'cancel' | null>(null)
  const [error, setError] = useState('')
  const inFlightRef = useRef(false)
  const mountedRef = useRef(true)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const statusMeta = STATUS_BADGE[proposal.status] ?? STATUS_BADGE.pending
  const hasLabel = Boolean(proposal.setting_label && proposal.setting_label !== proposal.setting_key)
  const currentDisplay =
    proposal.current_value !== null && proposal.current_value !== ''
      ? proposal.current_value
      : '(not set)'

  async function handleApply() {
    if (inFlightRef.current || proposal.status !== 'pending') return
    inFlightRef.current = true
    setSubmitting('apply')
    setError('')
    try {
      const res = await api.post<{ proposal: SupportChatProposal; applied: boolean }>(
        `/api/admin/support-chat/proposals/${encodeURIComponent(proposal.id)}/apply`,
        {},
      )
      if (!mountedRef.current) return
      onProposalUpdated(res.proposal)
      emitSettingsChanged()
    } catch (err) {
      if (!mountedRef.current) return
      setError(formatProposalError(err, 'apply'))
    } finally {
      inFlightRef.current = false
      if (mountedRef.current) setSubmitting(null)
    }
  }

  async function handleCancel() {
    if (inFlightRef.current || proposal.status !== 'pending') return
    inFlightRef.current = true
    setSubmitting('cancel')
    setError('')
    try {
      const res = await api.post<{ proposal: SupportChatProposal }>(
        `/api/admin/support-chat/proposals/${encodeURIComponent(proposal.id)}/cancel`,
        {},
      )
      if (!mountedRef.current) return
      onProposalUpdated(res.proposal)
    } catch (err) {
      if (!mountedRef.current) return
      setError(formatProposalError(err, 'cancel'))
    } finally {
      inFlightRef.current = false
      if (mountedRef.current) setSubmitting(null)
    }
  }

  return (
    <div
      data-testid={`support-proposal-card-${proposal.id}`}
      className="rounded-lg border border-border-default bg-surface-card p-3 text-xs space-y-2"
    >
      {/* Header: setting label + key + status badge */}
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="font-semibold text-text-primary break-words">
            {proposal.setting_label || proposal.setting_key}
          </div>
          {hasLabel && (
            <div className="font-mono text-[11px] text-text-tertiary break-all">
              {proposal.setting_key}
            </div>
          )}
        </div>
        <span
          data-testid={`proposal-status-${proposal.id}`}
          className={`inline-flex shrink-0 items-center rounded-full border px-2 py-0.5 text-[11px] font-medium ${statusMeta.className}`}
        >
          {statusMeta.label}
        </span>
      </div>

      {/* Diff */}
      <div className="rounded-md border border-border-muted bg-surface-elevated px-2.5 py-2 font-mono text-[11px] space-y-1">
        <div className="flex flex-wrap items-center gap-1.5 break-all">
          <span className="text-text-tertiary">
            {currentDisplay}
            {proposal.current_source ? ` (${proposal.current_source})` : ''}
          </span>
          <ArrowRight className="h-3 w-3 shrink-0 text-text-tertiary" aria-hidden="true" />
          {proposal.action === 'reset' ? (
            <span className="inline-flex items-center gap-1 font-medium text-signal-blue">
              <RotateCcw className="h-3 w-3 shrink-0" aria-hidden="true" />
              Reset to default / env
            </span>
          ) : (
            <span className="font-medium text-text-primary">
              {proposal.proposed_value ?? ''}
            </span>
          )}
        </div>
      </div>

      {/* Warnings: restart required & value_trap */}
      {proposal.restart_required && (
        <div className="inline-flex items-center gap-1 rounded-md border border-signal-amber/30 bg-signal-amber/10 px-2 py-0.5 text-[11px] font-medium text-signal-amber">
          <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
          Restart required
        </div>
      )}
      {proposal.value_trap && (
        <p className="flex items-start gap-1.5 text-xs text-signal-amber">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          <span>{proposal.value_trap}</span>
        </p>
      )}

      {/* Reason */}
      {proposal.reason && (
        <p className="text-xs text-text-secondary break-words">{proposal.reason}</p>
      )}

      {/* Inline error */}
      {error && (
        <p role="alert" className="text-xs text-signal-red">
          {error}
        </p>
      )}

      {/* Actions (pending only) */}
      {proposal.status === 'pending' && (
        <div className="flex items-center gap-2 pt-1">
          <Button
            size="sm"
            onClick={handleApply}
            disabled={submitting !== null}
            className="h-7 px-2.5 text-xs"
          >
            {submitting === 'apply' ? (
              <>
                <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                Applying…
              </>
            ) : (
              <>
                <Check className="mr-1 h-3 w-3" />
                Apply
              </>
            )}
          </Button>
          <Button
            size="sm"
            variant="outline"
            onClick={handleCancel}
            disabled={submitting !== null}
            className="h-7 px-2.5 text-xs"
          >
            {submitting === 'cancel' ? (
              <>
                <Loader2 className="mr-1 h-3 w-3 animate-spin" />
                Cancelling…
              </>
            ) : (
              <>
                <X className="mr-1 h-3 w-3" />
                Cancel
              </>
            )}
          </Button>
        </div>
      )}
    </div>
  )
}
