import { useId, useMemo, useState, type ReactNode } from 'react'
import { Loader2, Upload } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { Checkbox } from '@/components/ui/checkbox'
import { useAuth } from '@/lib/auth'
import { composeGreenwaveCommentPreview, resolveGreenwaveDefaults, type GreenwaveDefaults } from '@/lib/greenwaveDefaults'
import { useReportState } from './reportState'
import { useExporterPush } from './useExporterPush'
import { GreenwavePushResultView } from './GreenwavePushResultView'
import type { ExporterPushResult } from '@/types'

interface GreenwavePushFormProps {
  jobId: string
  childJobName?: string
  childBuildNumber?: number
  /** Called after a push roundtrip; receives the result (null when the request failed). */
  onPushed?: (result: ExporterPushResult | null) => void
  /** Secondary actions rendered beside the Push button in the pinned footer (e.g. Cancel). */
  footerActions?: ReactNode
  /** When true, splits into a scrollable body and a pinned bottom footer (for dialogs). */
  scrollable?: boolean
}

function formatMissingFields(fields: string[]): string {
  if (fields.length <= 1) return fields[0] ?? ''
  if (fields.length === 2) return `${fields[0]} and ${fields[1]}`
  return `${fields.slice(0, -1).join(', ')}, and ${fields[fields.length - 1]}`
}

/**
 * The one Greenwave WaiverDB submit surface — rendered by both GreenwaveButton's
 * dialog and the all-reviewed prompt. Fields are pre-filled with editable defaults
 * from `resolveGreenwaveDefaults`: the three gating identifiers
 * (`subjectIdentifier`, `testcase`, `productVersion`) are required while
 * `waiverComment` is an optional note appended to the composed WaiverDB comment,
 * and the push is gated behind explicit approval of the waiver details above.
 */
export function GreenwavePushForm({
  jobId,
  childJobName,
  childBuildNumber,
  onPushed,
  footerActions,
  scrollable = false,
}: GreenwavePushFormProps) {
  const { username } = useAuth()
  const {
    result: reportResult,
    metadata,
    childMetadata,
    greenwaveTagVars,
    capabilities,
    classifications,
    reviews,
  } = useReportState()
  const resolvedDefaults = useMemo(
    () =>
      resolveGreenwaveDefaults({
        result: reportResult,
        metadata,
        childMetadata,
        greenwaveTagVars,
        capabilities,
        childJobName,
        childBuildNumber,
      }),
    [reportResult, metadata, childMetadata, greenwaveTagVars, capabilities, childJobName, childBuildNumber],
  )

  const { push, pushing, result, error } = useExporterPush({ jobId, plugin: 'greenwave', childJobName, childBuildNumber })
  // Only store user-edited fields (including intentionally cleared ''); untouched
  // fields read directly from resolvedDefaults so late-arriving context updates
  // populate them without ever overwriting user input.
  const [edits, setEdits] = useState<Partial<GreenwaveDefaults>>({})
  const subjectIdentifier = edits.subjectIdentifier ?? resolvedDefaults.subjectIdentifier
  const testcase = edits.testcase ?? resolvedDefaults.testcase
  const productVersion = edits.productVersion ?? resolvedDefaults.productVersion
  const comment = edits.waiverComment ?? resolvedDefaults.waiverComment

  const composedCommentPreview = useMemo(
    () =>
      composeGreenwaveCommentPreview({
        username,
        comment,
        result: reportResult,
        capabilities,
        classifications,
        reviews,
        childJobName,
        childBuildNumber,
      }),
    [username, comment, reportResult, capabilities, classifications, reviews, childJobName, childBuildNumber],
  )

  // Approval binds to the exact target scope and payload snapshot (including live comment preview); any edit or context change voids it.
  const payloadKey = JSON.stringify([
    jobId,
    childJobName ?? '',
    childBuildNumber ?? '',
    subjectIdentifier,
    testcase,
    productVersion,
    comment,
    composedCommentPreview,
  ])
  const [approvedKey, setApprovedKey] = useState<string | null>(null)
  const approved = approvedKey !== null && approvedKey === payloadKey
  const uid = useId()

  const setField = (field: keyof GreenwaveDefaults, value: string) => {
    setEdits((prev) => ({ ...prev, [field]: value }))
    setApprovedKey(null)
  }

  const trimmedSubject = subjectIdentifier.trim()
  const trimmedTestcase = testcase.trim()
  const trimmedProductVersion = productVersion.trim()

  const missingFields = [
    !trimmedSubject && 'subject identifier',
    !trimmedTestcase && 'testcase',
    !trimmedProductVersion && 'product version',
  ].filter(Boolean) as string[]

  const allFieldsFilled = missingFields.length === 0
  const canPush = allFieldsFilled && approved
  const disabledReason = !allFieldsFilled
    ? `Fill in ${formatMissingFields(missingFields)} to push.`
    : !approved
      ? 'Approve the waiver details above to push.'
      : null

  const handlePush = async () => {
    if (!canPush || pushing) return
    const res = await push({
      subject_identifier: subjectIdentifier,
      testcase,
      product_version: productVersion,
      waiver_comment: comment,
    })
    // Whatever the outcome, the approval is spent so a second click cannot
    // submit a duplicate waiver.
    setApprovedKey(null)
    onPushed?.(res)
  }

  return (
    <div className={scrollable ? 'flex flex-col min-h-0 flex-1 gap-3' : 'space-y-4'}>
      <div className={scrollable ? 'min-h-0 flex-1 overflow-y-auto space-y-3 pr-1' : 'space-y-3'}>
        <div className="space-y-1.5">
          <label htmlFor={`${uid}-subject`} className="text-xs font-display uppercase tracking-widest text-text-tertiary">
            Subject identifier (required)
          </label>
          <Input
            id={`${uid}-subject`}
            value={subjectIdentifier}
            onChange={(e) => setField('subjectIdentifier', e.target.value)}
            placeholder="e.g. my-package-1.2.3-1.el9"
          />
        </div>

        <div className="grid gap-3 sm:grid-cols-2">
          <div className="space-y-1.5">
            <label htmlFor={`${uid}-testcase`} className="text-xs font-display uppercase tracking-widest text-text-tertiary">
              Testcase (required)
            </label>
            <Input
              id={`${uid}-testcase`}
              value={testcase}
              onChange={(e) => setField('testcase', e.target.value)}
              placeholder="e.g. ci.gating.e2e"
            />
          </div>
          <div className="space-y-1.5">
            <label htmlFor={`${uid}-product-version`} className="text-xs font-display uppercase tracking-widest text-text-tertiary">
              Product version (required)
            </label>
            <Input
              id={`${uid}-product-version`}
              value={productVersion}
              onChange={(e) => setField('productVersion', e.target.value)}
              placeholder="e.g. product-1.0"
            />
          </div>
        </div>

        <div className="space-y-1.5">
          <label htmlFor={`${uid}-comment`} className="text-xs font-display uppercase tracking-widest text-text-tertiary">
            Waiver comment (optional)
          </label>
          <Textarea
            id={`${uid}-comment`}
            rows={3}
            className="max-h-32 overflow-y-auto"
            value={comment}
            onChange={(e) => setField('waiverComment', e.target.value)}
            placeholder="Add an optional note to append to the preview below..."
            aria-describedby={`${uid}-comment-hint`}
          />
          <p id={`${uid}-comment-hint`} className="text-xs text-text-tertiary">
            Optional — see the WaiverDB comment preview below; any text you enter is appended to it.
          </p>
        </div>

        <div className="rounded-md border border-border-default bg-surface-elevated p-2.5">
          <div className="text-[10px] font-display uppercase tracking-widest text-text-tertiary">
            WaiverDB comment preview
          </div>
          <p
            data-testid="greenwave-comment-preview"
            className="mt-1 font-mono text-xs text-text-secondary whitespace-pre-wrap break-words"
          >
            {composedCommentPreview}
          </p>
        </div>
      </div>

      <div className={scrollable ? 'shrink-0 space-y-2.5 border-t border-border-default pt-3' : 'space-y-2.5'}>
        <label htmlFor={`${uid}-approve`} className="flex items-start gap-2 text-xs text-text-secondary">
          <Checkbox
            id={`${uid}-approve`}
            checked={approved}
            onCheckedChange={(v) => setApprovedKey(v === true ? payloadKey : null)}
            className="mt-0.5"
          />
          <span>I approve the waiver details above.</span>
        </label>

        <div className="space-y-1.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Button onClick={handlePush} disabled={!canPush || pushing}>
              {pushing ? <Loader2 className="h-4 w-4 animate-spin" /> : <Upload className="h-4 w-4" />}
              {pushing ? 'Pushing...' : 'Push to Greenwave'}
            </Button>
            {footerActions}
          </div>
          {disabledReason && <p className="text-xs text-text-tertiary">{disabledReason}</p>}
        </div>

        {(result || error) && (
          <div className="max-h-28 overflow-y-auto">
            <GreenwavePushResultView result={result} error={error} />
          </div>
        )}
      </div>
    </div>
  )
}
