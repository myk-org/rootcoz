/**
 * Shared event & setting-key helpers for Support Chat (#752).
 *
 * Keeps Layout, SupportChatDrawer, SupportProposalCard, and ServerSettingsPage
 * synchronized in real time when settings are applied from Support Chat or
 * saved/reset/imported in Server Settings.
 */

export const SETTINGS_CHANGED_EVENT = 'rootcoz:settings-changed'

const SUPPORT_CHAT_SETTING_KEYS = new Set([
  'enable_support_chat',
  'support_chat_provider',
  'support_chat_model',
  'support_chat_thinking_level',
  'support_chat_allow_writes',
])

export function isSupportChatSettingKey(key: string): boolean {
  return SUPPORT_CHAT_SETTING_KEYS.has(key)
}

export function emitSettingsChanged(): void {
  window.dispatchEvent(new CustomEvent(SETTINGS_CHANGED_EVENT))
}

export function onSettingsChanged(listener: () => void): () => void {
  window.addEventListener(SETTINGS_CHANGED_EVENT, listener)
  return () => window.removeEventListener(SETTINGS_CHANGED_EVENT, listener)
}
