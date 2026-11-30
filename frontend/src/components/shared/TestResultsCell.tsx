import { AlertTriangle, CheckCircle2, MinusCircle } from 'lucide-react'
import { TableCell } from '@/components/ui/table'
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip'

export interface TestResultsCellProps {
  failureCount: number
  passedCount: number
  skippedCount?: number
}

export function TestResultsCell({
  failureCount,
  passedCount,
  skippedCount = 0,
}: TestResultsCellProps) {
  return (
    <TableCell className="text-center">
      <div className="inline-flex items-center gap-2">
        {failureCount > 0 ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="inline-flex items-center gap-1 font-mono text-xs text-signal-red">
                <AlertTriangle className="h-3 w-3" />
                {failureCount}
              </span>
            </TooltipTrigger>
            <TooltipContent>{`${failureCount} test ${failureCount === 1 ? 'failure' : 'failures'}`}</TooltipContent>
          </Tooltip>
        ) : (
          !passedCount && !skippedCount && <span className="text-xs text-text-tertiary">—</span>
        )}
        {passedCount > 0 && (
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="inline-flex items-center gap-1 font-mono text-xs text-signal-green">
                <CheckCircle2 className="h-3 w-3" />
                {passedCount}
              </span>
            </TooltipTrigger>
            <TooltipContent>{`${passedCount} test${passedCount === 1 ? '' : 's'} passed`}</TooltipContent>
          </Tooltip>
        )}
        {skippedCount > 0 && (
          <Tooltip>
            <TooltipTrigger asChild>
              <span className="inline-flex items-center gap-1 font-mono text-xs text-signal-orange">
                <MinusCircle className="h-3 w-3" />
                {skippedCount}
              </span>
            </TooltipTrigger>
            <TooltipContent>{`${skippedCount} test${skippedCount === 1 ? '' : 's'} skipped`}</TooltipContent>
          </Tooltip>
        )}
      </div>
    </TableCell>
  )
}
