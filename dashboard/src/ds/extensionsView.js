// Pure view logic of Admin > Extensions (node --test). The Rust core decides everything (cc-ext); these helpers only turn its answers
// (`GET /api/extensions`, the lifecycle decision codes) into labels, chips and the buttons a row offers. No rule is duplicated here:
// a button that the server would refuse is still sent and the server's words are shown.

export const KIND_LABELS = { pack: 'Declarative pack', connector: 'Connector', judge: 'Judge', enrichment: 'Enrichment' }
export const STATUS_LABELS = { installed: 'Installed, not reviewed', reviewed: 'Reviewed', enabled: 'Enabled', disabled: 'Disabled', killed: 'Stopped (kill switch)', removed: 'Removed' }
export const SCOPE_LABELS = { instance: 'This install', org: 'An organization', department: 'A department', workspace: 'A workspace' }

/** {tone, text} for the status chip: tone is ok | warn | info | off. */
export function statusChip(ext) {
  const s = ext && ext.status
  const text = STATUS_LABELS[s] || 'Unknown'
  if (s === 'enabled') return { tone: 'ok', text }
  if (s === 'killed') return { tone: 'warn', text }
  if (s === 'installed') return { tone: 'info', text }
  return { tone: 'off', text }
}

/** The integrity badge: signed and trusted is ok; unsigned is a labelled warning; anything else is plain. */
export function integrityChip(ext) {
  const sig = ext && ext.integrity ? ext.integrity.signature : ext && ext.signature
  if (sig === 'trusted') return { tone: 'ok', text: 'Signed, trusted publisher' }
  if (sig === 'untrusted_key') return { tone: 'warn', text: 'Signed by an unknown key' }
  if (sig === 'invalid') return { tone: 'warn', text: 'Signature invalid' }
  return { tone: 'warn', text: 'Unsigned' }
}

/** Which buttons a row offers, by status. `canKill` is true while it is not already stopped or removed. */
export function actionsFor(ext) {
  const s = ext && ext.status
  return {
    review: s === 'installed' || s === 'reviewed' || s === 'disabled',
    enable: s === 'reviewed' || s === 'disabled' || s === 'enabled',
    disable: s === 'enabled',
    remove: s !== 'removed',
    kill: s !== 'killed' && s !== 'removed',
    unkill: s === 'killed',
  }
}

/** The scopes an Enable may use: only the install on a local one. */
export function scopeChoices(shared) {
  return shared ? ['instance', 'org', 'department', 'workspace'] : ['instance']
}

/** The summary line of the permission review: how many, how many risky. */
export function riskLine(ext) {
  const items = (ext && ext.permissions) || []
  const risky = items.filter(i => i.risky).length
  if (!items.length) return 'Asks for no permissions.'
  return risky ? `Asks for ${items.length} permission${items.length === 1 ? '' : 's'}, ${risky} risky: a second administrator must approve enabling it on a shared install.` : `Asks for ${items.length} permission${items.length === 1 ? '' : 's'}, none risky.`
}

/** A waiting or decided request as one sentence. */
export function requestLine(r) {
  const where = r.scope_kind === 'system' ? 'this install' : `${r.scope_kind} ${r.scope_id}`
  if (r.state === 'pending') return `${r.requested_by} asked to enable ${r.extension_id} for ${where}; waiting for a second administrator.`
  if (r.state === 'enabled') return `${r.extension_id} was enabled for ${where}${r.decided_by ? ` (${r.decided_by})` : ''}.`
  if (r.state === 'rejected') return `${r.decided_by || 'An administrator'} rejected enabling ${r.extension_id} for ${where}.`
  return `${r.extension_id}: ${r.state} for ${where}.`
}

/** Parse pasted manifest text: {manifest} or {error}. JSON only here; the server validates strictly. */
export function parseManifestText(text) {
  const t = String(text || '').trim()
  if (!t) return { error: 'Paste the contents of cc-extension.json.' }
  if (t.length > 512 * 1024) return { error: 'The manifest is larger than 512 KiB.' }
  try {
    const m = JSON.parse(t)
    if (m === null || typeof m !== 'object' || Array.isArray(m)) return { error: 'The manifest must be a JSON object.' }
    return { manifest: m }
  } catch {
    return { error: 'That is not valid JSON. (A packed zip is installed with the command line: agentqila ext install.)' }
  }
}

/** What the server's refusal means, in plain words (the server's own message wins when it has one). */
export function refusalLine(data) {
  if (!data) return 'The request failed.'
  if (data.message) return data.message
  const map = {
    feature_off: 'Extensions are switched off. Turn on the Extensions feature first.',
    remote_feature_off: 'Out-of-process extensions are switched off. Turn on that feature first.',
    integrity_failed: 'The files or signature do not match the manifest, so nothing was installed.',
    unsigned_refused_shared: 'Unsigned extensions are refused on a shared install.',
    self_approval: 'You cannot approve your own request.',
    already_pending: 'A request for this is already waiting.',
    confirmation_required: 'Confirm to continue.',
    invalid_manifest: 'The manifest is not valid.',
  }
  return map[data.error] || (data.error ? `Refused (${data.error}).` : 'The request failed.')
}
