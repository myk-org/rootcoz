import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { ThinkingLevelPicker, NON_REASONING_HINT, type ThinkingLevelPickerProps } from '../ThinkingLevelPicker'
import { PeerConfigList, type PeerConfigWithId } from '../PeerConfigList'
import { parsePeerConfigString, serializePeerConfigs, toPeerApiPayload } from '@/lib/peerConfigs'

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
    const expected = [
      { ai_provider: 'openrouter', ai_model: 'deepseek/deepseek-r1:free', thinking_level: 'high' },
      { ai_provider: 'openai', ai_model: 'gpt-5.4[context=272k,reasoning=medium]', thinking_level: 'low' },
      { ai_provider: 'google', ai_model: 'gemini-2.5-pro' },
      { ai_provider: 'anthropic', ai_model: 'claude-sonnet', thinking_level: 'off' },
    ]
    expect(
      parsed.map(({ ai_provider, ai_model, thinking_level }) => ({
        ai_provider,
        ai_model,
        ...(thinking_level ? { thinking_level } : {}),
      })),
    ).toEqual(expected)
    expect(serializePeerConfigs(parsed)).toBe(raw)
    expect(toPeerApiPayload(parsed)).toEqual(expected)
  })
})

describe('ThinkingLevelPicker', () => {
  const renderPicker = (props: Partial<ThinkingLevelPickerProps> = {}) => {
    const onChange = vi.fn()
    render(
      <ThinkingLevelPicker
        value="off"
        onChange={onChange}
        provider="openai"
        model="o3"
        label="AI thinking level"
        {...props}
      />,
    )
    return onChange
  }

  it.each([
    {
      name: 'allows selecting a thinking level when reasoning is true',
      props: {} as Partial<ThinkingLevelPickerProps>,
      select: 'high',
      expected: 'high',
    },
    {
      name: 'supports allowInherit option returning empty string when selected',
      props: { value: 'high', allowInherit: true, inheritLabel: 'Inherit primary (medium)', label: 'Peer 1 thinking level' } as Partial<ThinkingLevelPickerProps>,
      select: 'Inherit primary (medium)',
      expected: '',
    },
  ])('$name', ({ props, select, expected }) => {
    const onChange = renderPicker(props)
    expect(screen.queryByTestId('non-reasoning-hint')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('combobox', { name: `Select ${props.label ?? 'AI thinking level'}` }))
    fireEvent.mouseDown(screen.getByRole('option', { name: select }))
    expect(onChange).toHaveBeenCalledWith(expected)
  })

  it('disables the control at effective off and shows visible hint when reasoning is false', () => {
    const onChange = renderPicker({ value: 'high', model: 'gpt-4o' })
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
