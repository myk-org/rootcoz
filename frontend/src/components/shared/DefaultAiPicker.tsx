import type { useDefaultAiSelection } from '@/lib/providerCatalog'
import { AnalysisModelNotice, AnalysisModelSelect, AnalysisProviderSelect } from './AnalysisAiPicker'

export function DefaultAiPicker({ selection, purpose }: {
  selection: ReturnType<typeof useDefaultAiSelection>
  purpose?: 'feedback' | 'comment intent'
}) {
  const { aiProvider, aiModel, setAiPair, defaultStatus, aiUnavailable } = selection
  const suffix = purpose ? ` for ${purpose}` : ''
  const comment = purpose === 'comment intent'
  return (
    <div className="space-y-2">
      <span className="text-xs font-display uppercase tracking-widest text-text-tertiary">
        AI for {comment ? 'comment intent' : 'issue generation'}
      </span>
      <div className="grid grid-cols-2 gap-2">
        <AnalysisProviderSelect
          value={aiProvider}
          onChange={provider => setAiPair(provider, '')}
          forceServer={false}
          label={`AI Provider${suffix}`}
          defaultStatus={defaultStatus}
        />
        <AnalysisModelSelect
          provider={aiProvider}
          value={aiModel}
          onChange={model => setAiPair(aiProvider, model, { commit: false })}
          onCommit={model => setAiPair(aiProvider, model)}
          forceServer={false}
          label={`AI Model${suffix}`}
          hideNotice
        />
      </div>
      <AnalysisModelNotice provider={aiProvider} forceServer={false} />
      {aiUnavailable && (!aiProvider && defaultStatus === 'pending' ? (
        <p role="status" className="text-xs text-text-tertiary">Checking server default…</p>
      ) : (
        <p role="alert" className="text-xs text-signal-amber">
          {aiProvider ? 'Choose an available model.' : 'Server default is unavailable.'}{' '}
          Select a free model, add your own API key in Profile Settings, or ask an admin for server access.
          {comment && ' You can still post without AI review.'}
        </p>
      ))}
    </div>
  )
}
