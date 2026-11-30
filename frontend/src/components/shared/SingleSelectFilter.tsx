import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
} from '@/components/ui/select'

interface SingleSelectFilterProps<T extends string> {
  value: T
  onChange: (value: T) => void
  ariaLabel: string
  prefix: string
  options: readonly T[]
  labels: Record<T, string>
}

export function SingleSelectFilter<T extends string>({
  value,
  onChange,
  ariaLabel,
  prefix,
  options,
  labels,
}: SingleSelectFilterProps<T>) {
  return (
    <Select value={value} onValueChange={(v) => onChange(v as T)}>
      <SelectTrigger
        aria-label={ariaLabel}
        className={`w-full sm:w-auto ${value !== 'all' ? 'border-signal-blue' : ''}`}
      >
        <span className="text-sm">{prefix}: {labels[value]}</span>
      </SelectTrigger>
      <SelectContent>
        {options.map((opt) => (
          <SelectItem key={opt} value={opt}>{labels[opt]}</SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
