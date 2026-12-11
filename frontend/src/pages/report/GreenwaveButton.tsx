import { useState } from 'react'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import { Upload } from 'lucide-react'
import { ExporterPushButton } from '@/components/shared/ExporterPushButton'
import { hasValidWaiverConfig } from '@/lib/greenwaveDefaults'
import { exporterEnabled, useReportState } from '@/pages/report/reportState'
import { unreviewedPushTooltip } from '@/lib/pushGate'
import { useUnreviewedPushGate } from './pushGate'
import { GreenwavePushForm } from './GreenwavePushForm'
import { GREENWAVE_ROOT_ONLY_SCOPE_NOTE } from './greenwavePushState'
import type { FailureAnalysis } from '@/types'

interface GreenwaveButtonProps {
  jobId: string
  childJobName?: string
  childBuildNumber?: number
  failures: FailureAnalysis[]
}

export function GreenwaveButton({ jobId, childJobName, childBuildNumber, failures }: GreenwaveButtonProps) {
  const { exporters, result, waiver } = useReportState()
  const { unreviewedCount } = useUnreviewedPushGate(
    'greenwave',
    childJobName ? { childJobName, childBuildNumber } : undefined,
  )
  const [confirmOpen, setConfirmOpen] = useState(false)

  const serverEnabled = exporterEnabled(exporters, 'greenwave')
  const hasWaiver = hasValidWaiverConfig(waiver)

  if (!serverEnabled) return null

  const hasFailures = failures.length > 0
  // Greenwave has no escape hatch, so any unreviewed failure blocks the push.
  const gateBlocked = hasWaiver && hasFailures && unreviewedCount > 0
  const disabled = !hasWaiver || !hasFailures || gateBlocked
  const disabledHint = !hasWaiver
    ? 'No waiver metadata attached to this job'
    : !hasFailures
      ? 'No failures to push'
      : gateBlocked
        ? unreviewedPushTooltip(unreviewedCount, 'greenwave')
        : undefined
  const isMixedPipelineRoot = !childJobName && (result?.child_job_analyses ?? []).length > 0

  return (
    <>
      <ExporterPushButton
        label="Push to Greenwave"
        pushingLabel="Pushing..."
        disabled={disabled}
        disabledHint={disabledHint}
        tooltipTestId={gateBlocked ? 'greenwave-push-gate-hint' : undefined}
        onClick={() => setConfirmOpen(true)}
      />

      <Dialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <DialogContent className="sm:max-w-[560px] flex flex-col max-h-[calc(100vh-2rem)] overflow-hidden bg-surface-card border-border-default">
          <DialogHeader className="shrink-0">
            <DialogTitle className="flex items-center gap-2">
              <Upload className="h-5 w-5 text-text-secondary" />
              Push to Greenwave
            </DialogTitle>
            <DialogDescription className="text-xs text-text-tertiary">
              Submit a waiver to WaiverDB for the reviewed failures.
            </DialogDescription>
            {isMixedPipelineRoot && (
              <p className="text-xs text-text-tertiary">
                {GREENWAVE_ROOT_ONLY_SCOPE_NOTE}
              </p>
            )}
          </DialogHeader>
          <GreenwavePushForm
            jobId={jobId}
            childJobName={childJobName}
            childBuildNumber={childBuildNumber}
            scrollable
            onDone={() => setConfirmOpen(false)}
            footerActions={
              <Button variant="outline" onClick={() => setConfirmOpen(false)}>
                Cancel
              </Button>
            }
          />
        </DialogContent>
      </Dialog>
    </>
  )
}
