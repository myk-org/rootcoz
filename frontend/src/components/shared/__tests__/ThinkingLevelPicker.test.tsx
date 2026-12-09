import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { ThinkingLevelPicker, NON_REASONING_HINT } from '../ThinkingLevelPicker'
import { PeerConfigList, type PeerConfigWithId } from '../PeerConfigList'
import {
  THINKING_LEVELS,
  parsePeerConfigString,
  serializePeerConfigs,
  toPeerApiPayload,
} from '@/lib/peerConfigs'
import { isModelReasoningSupported } from '@/lib/providerCatalog'
import type { AiModel } from '@/types'

const mockCatalog = {
  providers: {
    openai: [
      { id: 'o3', name: 'o3', provider: 'openai', reasoning: true, credential_sources: ['server'] as const },
      { id: 'gpt-4o', name: 'GPT-4o', provider: 'openai', reasoning: false, credential_sources: ['server'] as const },
    ],
  },
  providerStatus: {},
}

vi.mock('@/lib/providerCatalog', async () => {
  const actual = await vi.importActual<typeof import('@/lib/providerCatalog')>('@/lib/providerCatalog')
  return {
    ...actual,
    useProviderCatalog: () => ({
      providers: mockCatalog.providers,
      providerStatus: mockCatalog.providerStatus,
      providerKeys: ['openai'],
      originalIds: { openai: 'openai' },
      loaded: true,
      loading: false,
      refresh: vi.fn(),
    }),
  }
})

vi.mock('@/lib/auth', () => ({
  useAuth: () => ({
    canUseServerProviders: true,
    canUseFreeProviders: true,
  }),
}))

describe('peerConfigs helpers', () => {
  it('round-trips colons, brackets, and optional :thinking= suffixes', () => {
    const raw =
      'openrouter:deepseek/deepseek-r1:free:thinking=high,' +
      'openai:gpt-5.4[context=272k,reasoning=medium]:thinking=low,' +
      'google:gemini-2.5-pro,' +
      'anthropic:claude-sonnet:thinking=off'
    const parsed = parsePeerConfigString(raw)
    expect(parsed.map(({ ai_provider, ai_model, thinking_level }) => ({
      ai_provider,
      ai_model,
      ...(thinking_level ? { thinking_level } : {}),
    }))).toEqual([
      { ai_provider: 'openrouter', ai_model: 'deepseek/deepseek-r1:free', thinking_level: 'high' },
      { ai_provider: 'openai', ai_model: 'gpt-5.4[context=272k,reasoning=medium]', thinking_level: 'low' },
      { ai_provider: 'google', ai_model: 'gemini-2.5-pro' },
      { ai_provider: 'anthropic', ai_model: 'claude-sonnet', thinking_level: 'off' },
    ])
    expect(serializePeerConfigs(parsed)).toBe(raw)
    expect(toPeerApiPayload(parsed)).toEqual([
      { ai_provider: 'openrouter', ai_model: 'deepseek/deepseek-r1:free', thinking_level: 'high' },
      { ai_provider: 'openai', ai_model: 'gpt-5.4[context=272k,reasoning=medium]', thinking_level: 'low' },
      { ai_provider: 'google', ai_model: 'gemini-2.5-pro' },
      { ai_provider: 'anthropic', ai_model: 'claude-sonnet', thinking_level: 'off' },
    ])
  })

  it('exports the canonical 7 thinking levels', () => {
    expect(THINKING_LEVELS).toEqual(['off', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'])
  })
})

describe('isModelReasoningSupported', () => {
  it('returns true, false, or undefined based on catalog reasoning metadata', () => {
    const providers: Record<string, AiModel[]> = {
      openai: [
        { id: 'o3', name: 'o3', provider: 'openai', reasoning: true },
        { id: 'gpt-4o', name: 'GPT-4o', provider: 'openai', reasoning: false },
        { id: 'unknown', name: 'Unknown', provider: 'openai' },
      ],
    }
    expect(isModelReasoningSupported(providers, 'OpenAI', 'o3')).toBe(true)
    expect(isModelReasoningSupported(providers, 'openai', 'gpt-4o')).toBe(false)
    expect(isModelReasoningSupported(providers, 'openai', 'unknown')).toBeUndefined()
    expect(isModelReasoningSupported(providers, 'missing', 'o3')).toBeUndefined()
  })
})

describe('ThinkingLevelPicker', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('allows selecting a thinking level when reasoning is true', () => {
    const onChange = vi.fn()
    render(
      <ThinkingLevelPicker
        value="off"
        onChange={onChange}
        provider="openai"
        model="o3"
        label="AI thinking level"
      />,
    )
    expect(screen.queryByTestId('non-reasoning-hint')).not.toBeInTheDocument()
    const trigger = screen.getByRole('combobox', { name: 'Select AI thinking level' })
    expect(trigger).not.toHaveAttribute('aria-disabled', 'true')
    fireEvent.click(trigger)
    fireEvent.mouseDown(screen.getByRole('option', { name: 'high' }))
    expect(onChange).toHaveBeenCalledWith('high')
  })

  it('disables the control at effective off and shows visible hint when reasoning is false', () => {
    const onChange = vi.fn()
    render(
      <ThinkingLevelPicker
        value="high"
        onChange={onChange}
        provider="openai"
        model="gpt-4o"
        label="AI thinking level"
      />,
    )
    const trigger = screen.getByRole('combobox', { name: 'Select AI thinking level' })
    expect(trigger).toHaveAttribute('aria-disabled', 'true')
    expect(trigger).toHaveTextContent('off')
    expect(screen.getByTestId('non-reasoning-hint')).toHaveTextContent(NON_REASONING_HINT)
    // Never dirties parent form state on initial mount or Cancel restore
    expect(onChange).not.toHaveBeenCalled()
  })

  it('resets parent state to off when switching from a reasoning model to a non-reasoning model', () => {
    const onChange = vi.fn()
    const { rerender } = render(
      <ThinkingLevelPicker
        value="high"
        onChange={onChange}
        provider="openai"
        model="o3"
        label="AI thinking level"
      />,
    )
    expect(onChange).not.toHaveBeenCalled()
    rerender(
      <ThinkingLevelPicker
        value="high"
        onChange={onChange}
        provider="openai"
        model="gpt-4o"
        label="AI thinking level"
      />,
    )
    expect(onChange).toHaveBeenCalledWith('off')
  })

  it('supports allowInherit option returning empty string when selected', () => {
    const onChange = vi.fn()
    render(
      <ThinkingLevelPicker
        value="high"
        onChange={onChange}
        provider="openai"
        model="o3"
        allowInherit
        inheritLabel="Inherit primary (medium)"
        label="Peer 1 thinking level"
      />,
    )
    fireEvent.click(screen.getByRole('combobox', { name: 'Select Peer 1 thinking level' }))
    fireEvent.mouseDown(screen.getByRole('option', { name: 'Inherit primary (medium)' }))
    expect(onChange).toHaveBeenCalledWith('')
  })
})

describe('PeerConfigList thinking level control', () => {
  it('renders a Thinking Level picker per peer and disables it for non-reasoning peers', () => {
    const peers: PeerConfigWithId[] = [
      { id: 'p1', ai_provider: 'openai', ai_model: 'o3', thinking_level: 'medium' },
      { id: 'p2', ai_provider: 'openai', ai_model: 'gpt-4o' },
    ]
    const setPeerConfigs = vi.fn()
    render(
      <PeerConfigList
        peerConfigs={peers}
        setPeerConfigs={setPeerConfigs}
        primaryThinkingLevel="high"
      />,
    )
    expect(screen.getByRole('combobox', { name: 'Select Peer 1 thinking level' })).not.toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByRole('combobox', { name: 'Select Peer 2 thinking level' })).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByTestId('non-reasoning-hint')).toHaveTextContent(NON_REASONING_HINT)
  })
})
