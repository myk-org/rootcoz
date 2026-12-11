import type { AiConfig } from '@/types'

export const THINKING_LEVELS = [
  'off',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
] as const

export type ThinkingLevel = (typeof THINKING_LEVELS)[number]

const THINKING_LEVEL_SET: ReadonlySet<string> = new Set(THINKING_LEVELS)

export type PeerConfigRow = AiConfig & { id: string }

function normalizeThinkingLevel(level?: string): ThinkingLevel | undefined {
  const normalized = level?.trim().toLowerCase()
  return normalized && THINKING_LEVEL_SET.has(normalized)
    ? (normalized as ThinkingLevel)
    : undefined
}

function splitOutsideBrackets(raw: string): string[] {
  const parts: string[] = []
  let current = ''
  let depth = 0
  for (const ch of raw) {
    if (ch === '[') { depth++; current += ch }
    else if (ch === ']') { depth = Math.max(0, depth - 1); current += ch }
    else if (ch === ',' && depth === 0) { parts.push(current); current = '' }
    else { current += ch }
  }
  if (current) parts.push(current)
  return parts
}

function splitThinkingSuffix(rest: string): { model: string; thinkingLevel?: ThinkingLevel } {
  const marker = ':thinking='
  const lastClose = rest.lastIndexOf(']')
  const searchStart = lastClose >= 0 ? lastClose + 1 : 0
  const idx = rest.indexOf(marker, searchStart)
  if (idx < 0) {
    return { model: rest.trim() }
  }
  const model = rest.slice(0, idx).trim()
  const thinkingLevel = normalizeThinkingLevel(rest.slice(idx + marker.length))
  return thinkingLevel ? { model, thinkingLevel } : { model }
}

export function parsePeerConfigString(raw: string): PeerConfigRow[] {
  if (!raw || !raw.trim()) return []
  const result: PeerConfigRow[] = []
  for (const entry of splitOutsideBrackets(raw)) {
    const trimmed = entry.trim()
    if (!trimmed.includes(':')) continue
    const colonIdx = trimmed.indexOf(':')
    const ai_provider = trimmed.slice(0, colonIdx).trim()
    const { model: ai_model, thinkingLevel } = splitThinkingSuffix(trimmed.slice(colonIdx + 1))
    if (!ai_provider || !ai_model) continue
    result.push({
      id: crypto.randomUUID(),
      ai_provider,
      ai_model,
      ...(thinkingLevel ? { thinking_level: thinkingLevel } : {}),
    })
  }
  return result
}

export function serializePeerConfigs(configs: Array<Pick<AiConfig, 'ai_provider' | 'ai_model' | 'thinking_level'>>): string {
  return toPeerApiPayload(configs)
    .map(({ ai_provider, ai_model, thinking_level }) => {
      const base = `${ai_provider}:${ai_model}`
      return thinking_level ? `${base}:thinking=${thinking_level}` : base
    })
    .join(',')
}

export function toPeerApiPayload(
  configs: Array<Pick<AiConfig, 'ai_provider' | 'ai_model' | 'thinking_level'>>,
): AiConfig[] {
  return configs.flatMap(({ ai_provider, ai_model, thinking_level }) => {
    const provider = ai_provider.trim()
    const model = ai_model.trim()
    if (!provider || !model) return []
    const level = normalizeThinkingLevel(thinking_level)
    return [{
      ai_provider: provider,
      ai_model: model,
      ...(level ? { thinking_level: level } : {}),
    }]
  })
}
