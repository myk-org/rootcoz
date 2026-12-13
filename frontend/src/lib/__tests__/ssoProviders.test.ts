import { describe, expect, it } from 'vitest'
import {
  browserSignIn,
  canManageSignInMethods,
  isIdentityUnlinkable,
  resolveProviderDisplayName,
} from '@/lib/ssoProviders'

describe('ssoProviders helpers', () => {
  it.each([
    { label: 'reviewer user', role: 'reviewer', username: 'alice', authenticated: true, expected: true },
    { label: 'operator user', role: 'operator', username: 'alice', authenticated: true, expected: true },
    { label: 'delegated admin user', role: 'admin', username: 'boss', authenticated: true, expected: true },
    { label: 'reviewer with omitted username', role: 'reviewer', username: undefined, authenticated: true, expected: true },
    { label: 'viewer role refused', role: 'viewer', username: 'vicky', authenticated: true, expected: false },
    { label: 'bootstrap admin refused', role: 'admin', username: 'admin', authenticated: true, expected: false },
    { label: 'uppercase bootstrap admin refused', role: 'admin', username: 'ADMIN', authenticated: true, expected: false },
    { label: 'whitespace-padded bootstrap admin refused', role: 'reviewer', username: ' admin ', authenticated: true, expected: false },
    { label: 'unauthenticated caller refused', role: 'reviewer', username: 'alice', authenticated: false, expected: false },
    { label: 'missing role fails closed', role: undefined, username: 'alice', authenticated: true, expected: false },
    { label: 'unknown role fails closed', role: 'guest', username: 'alice', authenticated: true, expected: false },
    { label: 'blank username fails closed', role: 'reviewer', username: '   ', authenticated: true, expected: false },
  ])('canManageSignInMethods: $label', ({ role, username, authenticated, expected }) => {
    expect(canManageSignInMethods(role, username, authenticated)).toBe(expected)
  })

  it.each([
    { label: '0 identities without key', identities: [], hasApiKey: false, expected: false },
    { label: '0 identities with key', identities: [], hasApiKey: true, expected: false },
    { label: '1 identity keyless (lockout guard)', identities: ['redhat'], hasApiKey: false, expected: false },
    { label: '1 identity with unknown key status (fail closed)', identities: ['redhat'], hasApiKey: undefined, expected: false },
    { label: '1 identity with local API key', identities: ['redhat'], hasApiKey: true, expected: true },
    { label: '2 identities keyless', identities: ['redhat', 'github'], hasApiKey: false, expected: true },
    { label: '2 identities with unknown key status', identities: ['redhat', 'github'], hasApiKey: undefined, expected: true },
    { label: '2 identities with local API key', identities: ['redhat', 'github'], hasApiKey: true, expected: true },
  ])('isIdentityUnlinkable: $label', ({ identities, hasApiKey, expected }) => {
    expect(isIdentityUnlinkable(identities, hasApiKey)).toBe(expected)
  })

  it.each([
    { label: 'identity display_name takes precedence', provider: 'redhat', catalog: [{ name: 'redhat', display_name: 'Red Hat SSO' }], identityLabel: 'Custom Label', expected: 'Custom Label' },
    { label: 'whitespace-only identity display_name falls back to catalog', provider: 'redhat', catalog: [{ name: 'redhat', display_name: 'Red Hat SSO' }], identityLabel: '   ', expected: 'Red Hat SSO' },
    { label: 'catalog display_name used when identity label omitted', provider: 'redhat', catalog: [{ name: 'redhat', display_name: 'Red Hat SSO' }], identityLabel: undefined, expected: 'Red Hat SSO' },
    { label: 'blank catalog display_name falls back to raw provider', provider: 'redhat', catalog: [{ name: 'redhat', display_name: '   ' }], identityLabel: undefined, expected: 'redhat' },
    { label: 'unknown provider falls back to raw provider name', provider: 'unknown-idp', catalog: [{ name: 'redhat', display_name: 'Red Hat SSO' }], identityLabel: undefined, expected: 'unknown-idp' },
  ])('resolveProviderDisplayName: $label', ({ provider, catalog, identityLabel, expected }) => {
    expect(resolveProviderDisplayName(provider, catalog, identityLabel)).toBe(expected)
  })

  it.each([
    { label: 'null response', data: null, expected: { providers: [], cliOnly: false } },
    { label: 'browser_login=false with configured providers yields cliOnly', data: { providers: [{ name: 'redhat', display_name: 'Red Hat SSO' }], browser_login: false }, expected: { providers: [], cliOnly: true } },
    { label: 'browser_login=false with no providers is not cliOnly', data: { providers: [], browser_login: false }, expected: { providers: [], cliOnly: false } },
    { label: 'browser_login=true returns configured providers', data: { providers: [{ name: 'redhat', display_name: 'Red Hat SSO' }], browser_login: true }, expected: { providers: [{ name: 'redhat', display_name: 'Red Hat SSO' }], cliOnly: false } },
  ])('browserSignIn: $label', ({ data, expected }) => {
    expect(browserSignIn(data)).toEqual(expected)
  })
})
