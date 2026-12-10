import {
  Select,
  SelectTrigger,
  SelectContent,
  SelectItem,
  SelectValue,
} from '@/components/ui/select'
import { cn } from '@/lib/utils'
import { allowsUnverified, credentialLabel, normalizeProvider, usableModels, useProviderCatalog, useProviderOptions } from '@/lib/providerCatalog'

interface ProviderSelectProps {
  value: string
  onChange: (value: string) => void
  className?: string
  compact?: boolean
  showCredentialSources?: boolean
  /** Restrict choices to providers with server-usable models (plus any current selection). */
  forceServer?: boolean
  ariaLabel?: string
}

export function ProviderSelect({
  value,
  onChange,
  className,
  compact,
  showCredentialSources = false,
  forceServer = false,
  ariaLabel,
}: ProviderSelectProps) {
  const normalized = normalizeProvider(value)
  const allOptions = useProviderOptions(normalized)
  const { providers, providerStatus } = useProviderCatalog()
  const options = forceServer
    ? allOptions.filter(
        (opt) =>
          opt.value === normalized ||
          usableModels(providers, opt.value, true, providerStatus).length > 0,
      )
    : allOptions

  return (
    <Select value={normalized || undefined} onValueChange={onChange}>
      <SelectTrigger aria-label={ariaLabel} className={cn(compact && 'w-[120px] h-8 text-xs', className)}>
        <SelectValue placeholder="Provider" />
      </SelectTrigger>
      <SelectContent>
        {options.map((opt) => {
          const models = showCredentialSources
            ? forceServer
              ? usableModels(providers, opt.value, true, providerStatus).map((model) => ({
                  ...model,
                  credential_sources: ['server' as const],
                }))
              : [
                  ...usableModels(providers, opt.value, false, providerStatus).filter(
                    (model) => model.verified !== false,
                  ),
                  ...usableModels(providers, opt.value, true, providerStatus).map((model) => ({
                    ...model,
                    credential_sources: ['server' as const],
                  })),
                ]
            : []
          const manualUser =
            showCredentialSources && !forceServer && allowsUnverified(providerStatus, opt.value, false)
          return (
            <SelectItem key={opt.value} value={opt.value}>
              {opt.label}
              {models.length || manualUser ? ` · ${credentialLabel(models, manualUser, forceServer)}` : ''}
            </SelectItem>
          )
        })}
      </SelectContent>
    </Select>
  )
}
