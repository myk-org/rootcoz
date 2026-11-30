import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
} from '@/components/ui/select'
import { cn } from '@/lib/utils'

interface SingleSelectFilterProps<T extends string> {
  value: T
  onChange: (value: T) => void
  ariaLabel: string
  prefix: string
  options: readonly T[]
  labels: Record<T, string>
  descriptions?: Partial<Record<T, string>>
  triggerClassName?: string
}

export function SingleSelectFilter<T extends string>({
  value,
  onChange,
  ariaLabel,
  prefix,
  options,
  labels,
  descriptions,
  triggerClassName,
}: SingleSelectFilterProps<T>) {
  return (
    <Select value={value} onValueChange={(v) => onChange(v as T)}>
      <SelectTrigger
        aria-label={ariaLabel}
        className={cn('w-full sm:w-auto', value !== 'all' && 'border-signal-blue', triggerClassName)}
      >
        <span className="text-sm">{prefix}: {labels[value]}</span>
      </SelectTrigger>
      <SelectContent>
        {options.map((opt) => (
          <SelectItem key={opt} value={opt} description={descriptions?.[opt]}>
            {labels[opt]}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
