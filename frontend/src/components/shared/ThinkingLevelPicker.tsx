import { useEffect, useRef } from 'react'
import { SearchableMultiSelect, type SearchableMultiSelectOption } from '@/components/ui/searchable-multi-select'
import { isModelReasoningSupported, useProviderCatalog } from '@/lib/providerCatalog'
import { THINKING_LEVELS } from '@/lib/peerConfigs'

const INHERIT_SENTINEL = '__inherit__'

export const NON_REASONING_HINT = 'Model does not support reasoning (effective: off)'

export interface ThinkingLevelPickerProps {
  /** Selected thinking level, or '' when inheriting default/primary. */
  value: string
  onChange: (value: string) => void
  /** Selected provider ID for checking model reasoning capability. */
  provider?: string
  /** Selected model ID for checking model reasoning capability. */
  model?: string
  /** Allow an unset/inherit choice (e.g. repo/server default or peer inheriting primary). */
  allowInherit?: boolean
  /** Display label for the inherit choice. */
  inheritLabel?: string
  /** Accessible label for the picker. */
  label?: string
  disabled?: boolean
  /** Compact layout for inline toolbars (e.g. ChatUI model bar). */
  compact?: boolean
  className?: string
}

export function ThinkingLevelPicker({
  value,
  onChange,
  provider = '',
  model = '',
  allowInherit = false,
  inheritLabel = 'Default (off)',
  label = 'Thinking level',
  disabled = false,
  compact = false,
  className,
}: ThinkingLevelPickerProps) {
  const { providers } = useProviderCatalog()
  const reasoningSupported = isModelReasoningSupported(providers, provider, model)
  const nonReasoning = reasoningSupported === false
  const effectiveDisabled = disabled || nonReasoning

  // Only reset parent form state when the user switches the selected
  // provider/model to a non-reasoning model — never on initial mount or when
  // Cancel restores a saved config, so read-only/unmodified forms stay clean.
  const pairKey = `${provider ?? ''}\0${model ?? ''}`
  const prevPairRef = useRef(pairKey)
  useEffect(() => {
    if (prevPairRef.current === pairKey) return
    prevPairRef.current = pairKey
    if (nonReasoning && value !== '' && value !== 'off') {
      onChange('off')
    }
  }, [pairKey, nonReasoning, value, onChange])

  const options: SearchableMultiSelectOption[] = [
    ...(allowInherit ? [{ value: INHERIT_SENTINEL, label: inheritLabel }] : []),
    ...THINKING_LEVELS.map((level) => ({ value: level, label: level })),
  ]

  const currentSelection = nonReasoning
    ? ['off']
    : value
      ? [value]
      : allowInherit
        ? [INHERIT_SENTINEL]
        : ['off']

  return (
    <div className={compact ? 'flex flex-col gap-0.5' : 'space-y-1'}>
      <SearchableMultiSelect
        label={label}
        multiple={false}
        values={currentSelection}
        options={options}
        disabled={effectiveDisabled}
        className={className}
        onChange={(next) => {
          const picked = next[0] ?? ''
          onChange(picked === INHERIT_SENTINEL ? '' : picked)
        }}
      />
      {nonReasoning && (
        <p className="text-[11px] text-text-tertiary" data-testid="non-reasoning-hint">
          {NON_REASONING_HINT}
        </p>
      )}
    </div>
  )
}
