// Pure view logic of Admin > Extensions > Community (node --test). The Rust core decides everything (cc-ext community): the tier, the
// risk, the state of each card. These helpers only turn that answer (`GET /api/community/catalog`) into labels, chips and the one button a
// card offers. Nothing here ranks, scores or trusts anything.

export const TIER_LABELS = { official: 'Official', verified: 'Verified', community: 'Community' }
export const TIER_ABOUT = {
  official: 'Published by the AgentQila project.',
  verified: 'The publisher is verified by the registry and the manifest signature checks out.',
  community: 'Published by anyone. Untrusted until you review what it asks for.',
}
export const STATE_LABELS = { available: 'Not installed', installed: 'Installed', update_available: 'Update available', incompatible: 'Needs another version', revoked: 'Revoked' }

/** {tone, text, about} for the tier badge. */
export function tierChip(item) {
  const t = item && item.tier
  return { tone: t === 'official' ? 'ok' : t === 'verified' ? 'info' : 'off', text: TIER_LABELS[t] || 'Community', about: TIER_ABOUT[t] || TIER_ABOUT.community }
}

/** {tone, text} for the state chip, or null when there is nothing to say (not installed). */
export function stateChip(item) {
  const s = item && item.state
  if (!s || s === 'available') return null
  return { tone: s === 'installed' ? 'ok' : s === 'update_available' ? 'info' : 'warn', text: STATE_LABELS[s] || s }
}

/** The tag for a permission summary on the card. */
export function riskTag(item) {
  const n = ((item && item.permissions) || []).length
  if (!n) return { tone: 'ok', text: 'Asks for nothing' }
  return item.risky ? { tone: 'warn', text: `${n} permission${n === 1 ? '' : 's'}, risky` } : { tone: 'off', text: `${n} permission${n === 1 ? '' : 's'}, none risky` }
}

/** The card's one button: {label, disabled, why}. `flags` is `{extensions, extensions_remote}` from the catalog answer. */
export function installAction(item, flags) {
  const f = flags || {}
  if (!item) return { label: 'Review and install', disabled: true, why: '' }
  if (item.state === 'revoked') return { label: 'Revoked', disabled: true, why: item.revoked && item.revoked.reason ? `Revoked: ${item.revoked.reason}` : 'The registry revoked this item.' }
  if (item.state === 'incompatible') return { label: 'Not compatible', disabled: true, why: 'This item needs a different AgentQila version.' }
  if (item.state === 'installed') return { label: 'Installed', disabled: true, why: 'It is on the Installed tab.' }
  const label = item.state === 'update_available' ? 'Review and update' : 'Review and install'
  if (!f.extensions) return { label, disabled: true, why: 'Extensions are switched off for this install (Features). Browsing is allowed; installing is not.' }
  return { label, disabled: false, why: item.kind === 'extension' && !f.extensions_remote ? 'It runs as a server of its own: it also needs the remote extensions switch before it can be enabled.' : '' }
}

/** What an install of this card does and does not apply, in words. */
export function appliesLine(item) {
  const a = item && item.applies
  if (!a) return item && item.kind === 'extension' ? 'A server you run; AgentQila calls it with signed requests once enabled.' : ''
  const applied = Object.entries(a.applied || {}).map(([k, n]) => `${n} ${k.replace('_', ' ')}`)
  const stored = Object.entries(a.not_applied || {}).map(([k, n]) => `${n} ${k.replace('_', ' ')}`)
  const parts = []
  if (applied.length) parts.push(`Provides ${applied.join(', ')}.`)
  if (stored.length) parts.push(`Stored but not applied yet: ${stored.join(', ')}.`)
  return parts.join(' ')
}

/** The URL query string for the catalog from the filter state. Empty values are left out. */
export function catalogQuery(f) {
  const p = new URLSearchParams()
  for (const k of ['kind', 'tier', 'q']) if (f && f[k] && String(f[k]).trim()) p.set(k, String(f[k]).trim())
  const s = p.toString()
  return s ? `?${s}` : ''
}

/** The sentence under the gallery header: where the list came from. */
export function sourceLine(data) {
  if (!data) return ''
  if (data.offline) return data.note || 'Showing the bundled catalog.'
  return `Showing the public community index${data.generated_at ? ` (generated ${String(data.generated_at).slice(0, 10)})` : ''}${data.index_trusted ? ', signed by a registry key you trust' : ', not signed by a key you trust: every item is shown as Community'}.`
}

/** The empty-state words: nothing matches the filters, or nothing is listed at all. */
export function emptyLine(data, filters) {
  if (data && data.total === 0) return 'The catalog is empty.'
  const f = filters || {}
  return f.kind || f.tier || (f.q && f.q.trim()) ? 'Nothing matches those filters.' : 'The catalog is empty.'
}
