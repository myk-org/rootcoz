import { useAuth } from '@/lib/auth'
import { Button } from '@/components/ui/button'
import type { useDefaultAiSelection } from '@/lib/providerCatalog'
import { AnalysisModelNotice, AnalysisModelSelect, AnalysisProviderSelect } from './AnalysisAiPicker'

export function DefaultAiPicker({ selection, purpose }: {
  selection: ReturnType<typeof useDefaultAiSelection>
  purpose?: 'feedback' | 'comment intent'
}) {
  const { aiProvider, aiModel, setAiPair, defaultStatus, aiUnavailable } = selection
  const { isAdmin } = useAuth()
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
          {aiProvider ? 'Choose an available model.' : selection.lookupFailed ? (
            <>
              Could not load the server default.{' '}
              <Button type="button" variant="outline" size="sm" onClick={selection.retryDefault}>Retry lookup</Button>
            </>
          ) : (
            <>
              {selection.unconfigured ? 'No server default is configured.' : 'Server default is unavailable.'}{' '}
              {isAdmin ? <a href="/admin/settings" className="text-text-link hover:underline">Check Server Settings → AI.</a>
                : selection.unconfigured ? 'Ask an admin to configure AI.' : 'Ask an admin for server access.'}
            </>
          )}{' '}
          Select a free model or add your own API key in Profile Settings.
          {comment && ' You can still post without AI review.'}
        </p>
      ))}
    </div>
  )
}
