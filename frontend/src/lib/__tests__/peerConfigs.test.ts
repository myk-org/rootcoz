import { describe, expect, it } from 'vitest'
import {
  parsePeerConfigString,
  serializePeerConfigs,
  THINKING_LEVELS,
  toPeerApiPayload,
} from '@/lib/peerConfigs'
import type { AiConfig } from '@/types'

const stripIds = (rows: Array<AiConfig & { id: string }>): AiConfig[] =>
  rows.map(({ ai_provider, ai_model, thinking_level }) => ({
    ai_provider,
    ai_model,
    ...(thinking_level ? { thinking_level } : {}),
  }))

describe('peerConfigs', () => {
  it.each([
    {
      name: 'empty and whitespace-only inputs yield no rows',
      raw: '   ',
      expected: [],
    },
    {
      name: 'skips entries missing colon, provider, or model',
      raw: 'nocolon,:model,openai:,openai::thinking=high,google:gemini-2.5-flash',
      expected: [{ ai_provider: 'google', ai_model: 'gemini-2.5-flash' }],
    },
    {
      name: 'unmatched closing bracket clamps depth at 0 instead of swallowing later entries',
      raw: 'openai:model],google:gemini-2.5-flash',
      expected: [
        { ai_provider: 'openai', ai_model: 'model]' },
        { ai_provider: 'google', ai_model: 'gemini-2.5-flash' },
      ],
    },
    {
      name: 'multiple unmatched closing brackets followed by bracketed and plain entries split cleanly',
      raw: 'openai:bad]]],anthropic:claude[a,b]:thinking=LOW,google:gemini-2.5-pro',
      expected: [
        { ai_provider: 'openai', ai_model: 'bad]]]' },
        { ai_provider: 'anthropic', ai_model: 'claude[a,b]', thinking_level: 'low' },
        { ai_provider: 'google', ai_model: 'gemini-2.5-pro' },
      ],
    },
    {
      name: 'nested brackets protect inner commas and inner :thinking= text',
      raw: 'openai:gpt-5.4[opt=[a,b],tag=:thinking=high]:thinking=MEDIUM,google:gemini-2.5-pro',
      expected: [
        { ai_provider: 'openai', ai_model: 'gpt-5.4[opt=[a,b],tag=:thinking=high]', thinking_level: 'medium' },
        { ai_provider: 'google', ai_model: 'gemini-2.5-pro' },
      ],
    },
    {
      name: 'drops invalid :thinking= suffix while keeping provider and model',
      raw: '  openai : gpt-5.4 :thinking=bogus , openrouter:deepseek/r1:free:thinking=MAX ',
      expected: [
        { ai_provider: 'openai', ai_model: 'gpt-5.4' },
        { ai_provider: 'openrouter', ai_model: 'deepseek/r1:free', thinking_level: 'max' },
      ],
    },
  ])('parsePeerConfigString: $name', ({ raw, expected }) => {
    expect(stripIds(parsePeerConfigString(raw))).toEqual(expected)
  })

  it.each([
    {
      name: 'omits whitespace-only provider or model entries',
      configs: [
        { ai_provider: '   ', ai_model: '   ', thinking_level: 'high' },
        { ai_provider: 'openai', ai_model: '  ' },
        { ai_provider: '  ', ai_model: 'gpt-5' },
      ],
      expectedSerialized: '',
      expectedPayload: [],
    },
    {
      name: 'trims provider/model, normalizes valid thinking_level, and strips invalid thinking_level',
      configs: [
        { ai_provider: '  openai  ', ai_model: '  gpt-5.4  ', thinking_level: '  HIGH ' },
        { ai_provider: 'google', ai_model: 'gemini-2.5-flash', thinking_level: 'bogus' },
        { ai_provider: 'anthropic', ai_model: 'claude-sonnet', thinking_level: '   ' },
      ],
      expectedSerialized: 'openai:gpt-5.4:thinking=high,google:gemini-2.5-flash,anthropic:claude-sonnet',
      expectedPayload: [
        { ai_provider: 'openai', ai_model: 'gpt-5.4', thinking_level: 'high' },
        { ai_provider: 'google', ai_model: 'gemini-2.5-flash' },
        { ai_provider: 'anthropic', ai_model: 'claude-sonnet' },
      ],
    },
    {
      name: 'preserves colons and bracketed commas across serialize, payload, and parse round-trip',
      configs: THINKING_LEVELS.map((level, idx) => ({
        ai_provider: `p${idx}`,
        ai_model: `ns/m${idx}:tag[k=1,v=${idx}]`,
        thinking_level: level.toUpperCase(),
      })),
      expectedSerialized: THINKING_LEVELS.map((level, idx) => `p${idx}:ns/m${idx}:tag[k=1,v=${idx}]:thinking=${level}`).join(','),
      expectedPayload: THINKING_LEVELS.map((level, idx) => ({
        ai_provider: `p${idx}`,
        ai_model: `ns/m${idx}:tag[k=1,v=${idx}]`,
        thinking_level: level,
      })),
    },
  ])('serializePeerConfigs & toPeerApiPayload: $name', ({ configs, expectedSerialized, expectedPayload }) => {
    const serialized = serializePeerConfigs(configs)
    const payload = toPeerApiPayload(configs)
    expect(serialized).toBe(expectedSerialized)
    expect(payload).toEqual(expectedPayload)
    expect(stripIds(parsePeerConfigString(serialized))).toEqual(payload)
  })
})
