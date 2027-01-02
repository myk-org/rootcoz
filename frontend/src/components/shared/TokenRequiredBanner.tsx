import { AlertTriangle } from 'lucide-react'

interface TokenRequiredBannerProps {
  provider: 'GitHub' | 'GitLab' | 'Jira'
  action?: string
  unreadable?: boolean
}

export function TokenRequiredBanner({
  provider,
  action = 'create issues',
  unreadable = false,
}: TokenRequiredBannerProps) {
  return (
    <div className="rounded-lg border border-signal-orange/30 bg-signal-orange/10 p-4 flex items-start gap-3">
      <AlertTriangle className="h-5 w-5 text-signal-orange shrink-0 mt-0.5" />
      <div className="flex flex-col gap-1">
        <p className="text-sm font-medium text-text-primary">
          {unreadable ? `${provider} token could not be read` : `${provider} token required`}
        </p>
        <p className="text-xs text-text-secondary">
          {unreadable
            ? `Your saved ${provider} token could not be read (for example after an encryption key rotation). Save a new ${provider} token in Profile Settings to ${action}.`
            : `Set up your ${provider} token in Profile Settings to ${action}.`}
        </p>
        <a href="/settings" target="_blank" rel="noopener noreferrer"
           className="text-xs text-text-link hover:underline mt-1 inline-flex items-center gap-1">
          Open Profile Settings →
        </a>
      </div>
    </div>
  )
}
