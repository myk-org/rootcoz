import type { AiModelsResponse, DefaultServerSettings } from '@/types'

export const aiDefaults = { ai_provider: 'claude', ai_model: 'sonnet' } satisfies Pick<DefaultServerSettings, 'ai_provider' | 'ai_model'>

export const personalCatalog: AiModelsResponse = {
  providers: { claude: [{ id: 'sonnet', name: 'Sonnet', provider: 'claude', credential_sources: ['user'], verified: true }] },
  provider_status: {},
}
