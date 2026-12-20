import { useState } from 'react'
import { ExternalLink, Zap } from 'lucide-react'
import {
  api,
  type CustomAction,
  type CustomActionExecuteResponse,
  type CustomActionLink,
} from '@/lib/api'
import { isSafeHref } from '@/lib/autoLink'
import { reviewKey } from '@/lib/reviewKey'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { CustomActionDialog } from '@/components/shared/CustomActionDialog'
import { useReportDispatch } from '@/pages/report/reportState'

export interface CustomActionButtonsProps {
  jobId: string
  actions: CustomAction[]
  /** Failure-scope targeting (omitted for job-scoped actions). */
  testName?: string
  childJobName?: string
  childBuildNumber?: number
  /** Visual button style matching surrounding controls (default: outline). */
  variant?: 'outline' | 'ghost'
  className?: string
}

/**
 * Shared custom action triggers + modal dialog reused by BOTH `ReportPage` (job
 * scope) and `FailureCard` (failure scope).
 */
export function CustomActionButtons({
  jobId,
  actions,
  testName,
  childJobName,
  childBuildNumber,
  variant = 'outline',
  className,
}: CustomActionButtonsProps) {
  const dispatch = useReportDispatch()
  const [activeAction, setActiveAction] = useState<CustomAction | null>(null)

  if (!actions || actions.length === 0) return null

  function handleExecuted(res: CustomActionExecuteResponse) {
    if (!activeAction) return
    if (res.links.length > 0) {
      dispatch({
        type: 'MERGE_CUSTOM_ACTION_LINKS',
        payload: {
          scope: activeAction.scope,
          key:
            activeAction.scope === 'failure' && testName
              ? reviewKey(testName, childJobName, childBuildNumber)
              : undefined,
          links: res.links,
        },
      })
    }
    // Refetch authoritative actions/links from server so attached links stay
    // synchronized with persisted DB rows across reloads.
    void Promise.resolve()
      .then(() => api.getJobCustomActions(jobId))
      .then((data) => dispatch({ type: 'SET_CUSTOM_ACTIONS', payload: data }))
      .catch(() => {})
  }

  return (
    <>
      {actions.map((action) => {
        const button = (
          <Button
            key={action.id}
            variant={variant}
            size="sm"
            className={className}
            onClick={() => setActiveAction(action)}
          >
            <Zap className="h-3.5 w-3.5 mr-1 shrink-0" />
            {action.label}
          </Button>
        )
        if (!action.description) return button
        return (
          <Tooltip key={action.id}>
            <TooltipTrigger asChild>{button}</TooltipTrigger>
            <TooltipContent className="max-w-xs">{action.description}</TooltipContent>
          </Tooltip>
        )
      })}

      <CustomActionDialog
        open={activeAction !== null}
        onOpenChange={(open) => {
          if (!open) setActiveAction(null)
        }}
        jobId={jobId}
        action={activeAction}
        testName={testName}
        childJobName={childJobName}
        childBuildNumber={childBuildNumber}
        onExecuted={handleExecuted}
      />
    </>
  )
}

export interface CustomActionLinksProps {
  links: CustomActionLink[]
  className?: string
  /** Optional prefix label rendered before the link chips. */
  label?: string
}

/**
 * Shared attached custom-action links renderer for both job header and failure
 * cards. Sanitizes every href with `isSafeHref` before rendering an anchor.
 */
export function CustomActionLinks({ links, className = '', label }: CustomActionLinksProps) {
  if (!links || links.length === 0) return null

  return (
    <div
      data-testid="custom-action-links"
      className={`flex flex-wrap items-center gap-2 ${className}`.trim()}
    >
      {label && (
        <span className="text-[10px] font-bold uppercase tracking-wider text-text-tertiary">
          {label}
        </span>
      )}
      {links.map((link, idx) => {
        const safe = isSafeHref(link.url)
        const text = link.label || link.url
        const contextParts = [
          link.action_label,
          link.created_by ? `by ${link.created_by}` : '',
        ].filter(Boolean)
        const contextText = contextParts.join(' · ')
        const chipBase =
          'inline-flex items-center gap-1.5 rounded-md border border-border-default bg-surface-elevated px-2 py-0.5 text-xs transition-colors'

        const chip = safe ? (
          <a
            href={link.url}
            target="_blank"
            rel="noopener noreferrer"
            className={`${chipBase} text-text-link hover:bg-surface-hover hover:underline`}
          >
            <ExternalLink className="h-3 w-3 shrink-0" />
            <span>{text}</span>
            {link.action_label && link.action_label !== text && (
              <span className="text-[10px] text-text-tertiary">({link.action_label})</span>
            )}
            {link.created_by && (
              <span className="text-[10px] text-text-tertiary">by {link.created_by}</span>
            )}
          </a>
        ) : (
          <span className={`${chipBase} text-text-tertiary`}>
            <span>{text}</span>
            {link.action_label && link.action_label !== text && (
              <span className="text-[10px] text-text-tertiary">({link.action_label})</span>
            )}
            {link.created_by && (
              <span className="text-[10px] text-text-tertiary">by {link.created_by}</span>
            )}
          </span>
        )

        return (
          <Tooltip key={link.id ?? `${link.action_id}-${link.url}-${idx}`}>
            <TooltipTrigger asChild>{chip}</TooltipTrigger>
            <TooltipContent className="max-w-sm break-all">
              {contextText && <p className="font-medium">{contextText}</p>}
              <p className="text-text-tertiary">{link.url}</p>
            </TooltipContent>
          </Tooltip>
        )
      })}
    </div>
  )
}
