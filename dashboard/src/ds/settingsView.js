// Pure models for the read-only Settings pages (configuration overview, telemetry export, content privacy).
// Only what the backend reports is shown; a missing answer is 'unknown' / 'needs data', never a guess.

export const EDIT_DISABLED = 'Not editable here: set by file or environment'
export const LEVELS = ['Instance', 'Account', 'Org', 'Namespace']

/** Group GET /api/config/overview items by level, in LEVELS order; empty levels are left out. */
export function groupByLevel(items) {
  const list = Array.isArray(items) ? items : []
  return LEVELS.map(level => ({ level, items: list.filter(i => i.level === level) })).filter(g => g.items.length)
}

/** Count of settings that are changed from their default (source other than 'default'). */
export function setCount(items) {
  return (Array.isArray(items) ? items : []).filter(i => i.source && i.source !== 'default').length
}

/** The telemetry export card: status words, never colour alone. otel = GET /api/config/otel. */
export function otelModel(otel) {
  if (!otel || typeof otel !== 'object') return { state: 'unknown', status: 'Unknown (config not readable)', exportOff: false }
  const proxy = otel.proxy || {}
  const po = proxy.otel && typeof proxy.otel === 'object' ? proxy.otel : null
  let status
  if (!otel.enabled) status = 'Off (default): nothing leaves this install'
  else if (!otel.available) status = `On in config, but unavailable: ${otel.reason || 'SDK missing'}`
  else if (!proxy.reachable) status = 'On in config; proxy not reachable, export status unknown'
  else status = 'On'
  const signals = ['traces', 'metrics', 'logs'].map(name => {
    const s = po && po[name]
    return { name, exported: s && Number.isFinite(s.exported) ? s.exported : null, failed: s && Number.isFinite(s.failed) ? s.failed : null,
      dropped: s && Number.isFinite(s.dropped) ? s.dropped : null }
  })
  return {
    state: !otel.enabled ? 'off' : otel.available && proxy.reachable ? 'on' : 'degraded',
    status, exportOff: !otel.enabled, level: otel.level || '', endpoint: otel.endpoint || '', protocol: otel.protocol || '',
    headersSet: !!otel.headers_set, signals, droppedFields: po && Number.isFinite(po.dropped_fields) ? po.dropped_fields : null,
    recordFailed: po && Number.isFinite(po.record_failed) ? po.record_failed : null, warnings: otel.warnings || [],
  }
}

export const CLASS_LABELS = {
  public: 'Public: may leave as is',
  pseudonymized: 'Pseudonymized: leaves only as a one-way hash',
  local_only: 'Local only: never leaves',
}

/** Catalogue groups as [{key, label, fields}] in a fixed order (public, pseudonymized, local_only, then any other). */
export function catalogueGroups(cat) {
  const groups = (cat && cat.groups) || {}
  const order = ['public', 'pseudonymized', 'local_only', ...Object.keys(groups).filter(k => !(k in CLASS_LABELS))]
  return order.filter(k => groups[k] && groups[k].length).map(k => ({ key: k, label: CLASS_LABELS[k] || k, fields: groups[k] }))
}

export const PRIVACY_MODES = [
  { id: 'standard', label: 'Standard', blurb: 'Text is redacted before it is stored; the proxy sees plaintext in memory while it compresses and guards.' },
  { id: 'encrypted', label: 'Encrypted', blurb: 'Stored text is encrypted with a customer-held key.' },
  { id: 'sealed', label: 'Sealed', blurb: 'Nothing is stored but a length and a keyed hash. Restore is impossible.' },
]

/** Strictness order of the modes (the API and the Rust core decide; this only greys out choices the API would refuse). */
export const MODE_RANK = { standard: 0, encrypted: 1, sealed: 2 }

/** The modes a scope may pick: the floor ('org') any; a workspace only as strict as the floor or stricter. */
export function allowedModes(scope, floor) {
  return Object.keys(MODE_RANK).filter(m => scope === 'org' || MODE_RANK[m] >= (MODE_RANK[floor] ?? 0))
}

/** 'same' | 'tighten' | 'weaken' for moving `current` to `requested` (a weakening is audit-logged). */
export function changeKind(current, requested) {
  const a = MODE_RANK[current] ?? 0, b = MODE_RANK[requested] ?? 0
  return a === b ? 'same' : b > a ? 'tighten' : 'weaken'
}

/** The counts marker on GET /api/content-storage and GET /api/account/key-management (counted in the background, never
 * on the request): {state: 'computing'|'fresh'|'stale'|'unavailable'|'', ready, note}. `ready` = the numbers are
 * real counts (fresh or stale, or an older server without the marker). `note`: 'counting…', 'as of <time>' or ''. */
export function countsMarker(st) {
  const state = st && typeof st.counts_state === 'string' ? st.counts_state : ''
  const at = st && st.counts_at ? new Date(st.counts_at) : null
  const time = at && !Number.isNaN(at.getTime()) ? at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : ''
  if (state === 'computing') return { state, ready: false, note: 'counting…' }
  if (state === 'unavailable') return { state, ready: false, note: 'count unavailable, retried later' }
  return { state, ready: true, note: (state === 'fresh' || state === 'stale') && time ? `as of ${time}` : '' }
}

/** Content privacy status from GET /api/content-storage (st) and GET /api/compliance (comp). Every field may be 'unknown'. */
export function privacyModel(st, comp, pm) {
  const rec = st && st.recording && typeof st.recording === 'object' ? st.recording : null
  const stored = rec ? (rec.store_content ? 'on' : 'off') : 'unknown'
  const keySet = st && typeof st.vault_key === 'boolean' ? st.vault_key : comp && typeof comp.vault_key === 'boolean' ? comp.vault_key : null
  const by = (st && st.by_protection) || {}
  const tokenized = Number(by.tokenized || 0)
  const floor = pm && MODE_RANK[pm.floor] !== undefined ? pm.floor : 'standard'
  const ws = pm && pm.workspaces && pm.workspaces.ws_default ? pm.workspaces.ws_default : {}
  const mode = MODE_RANK[ws.effective] !== undefined ? ws.effective : floor
  return {
    mode, floor, wsOverride: MODE_RANK[ws.mode] !== undefined ? ws.mode : null, wsId: 'ws_default',
    storage: stored,
    protection: rec && rec.store_content ? (rec.content_protection || 'redacted') : '',
    keySet: pm && typeof pm.key_set === 'boolean' ? pm.key_set : keySet,
    vault: tokenized > 0 ? 'in use' : stored === 'on' ? 'not used by stored rows' : stored === 'off' ? 'nothing stored' : 'unknown',
    rows: st && Number.isFinite(st.rows) && (countsMarker(st).ready || st.approximate === true) ? st.rows : null,
    rowsApprox: !!(st && st.approximate === true && !countsMarker(st).ready),
    rowsNote: countsMarker(st).note,
    modes: PRIVACY_MODES.map(m => ({ ...m, active: m.id === mode, note: m.id === mode ? 'Current' : 'Available' })),
  }
}

// ── Content privacy modes (wireframe 'Settings - Content privacy mode') ───────────────────────────────────────

/** Texts of the three modes: pill, what is stored, what the dashboard shows, and who can read content. Descriptions
 * of the design, not data. */
export const MODE_DETAILS = {
  standard: {
    title: 'Standard', pill: 'Redacted at most', text: 'Content is not stored. Redacted text is kept only if you turn that on.',
    sub: 'Dashboard shows redacted text and all metadata.', sealed: false,
    readers: [['Dashboard users with read privilege', 'Redacted text only, if enabled'], ['Admins', 'Redacted text only'], ['Raw content', 'Nobody: not stored']],
  },
  encrypted: {
    title: 'Encrypted', pill: 'Stored encrypted', text: 'Content is stored only encrypted, with a key the customer holds. Only the application holding the key can read or restore it.',
    sub: 'Dashboard shows metadata only.', sealed: true, sealedWhy: 'Text exists only encrypted with the customer key. The dashboard never holds that key, so it cannot show the text.',
    readers: [['Anyone in the dashboard', 'Nobody'], ['Admins', 'Nobody'], ['The application holding the key', 'Key holder only']],
  },
  sealed: {
    title: 'Sealed', pill: 'Nothing stored', text: 'No text is stored, not even encrypted: only a length and a keyed hash. The proxy still sees plaintext in memory while it forwards a request.',
    sub: 'Dashboard shows metadata only. Restores are not possible.', sealed: true, sealedWhy: 'Nothing was stored, so there is no text to show. Sizes, counts, verdicts, costs, classes and hashes are still recorded.',
    readers: [['Anyone in the dashboard', 'Nobody'], ['The application', 'Nobody: nothing stored'], ['Metadata', 'Everyone with read privilege']],
  },
}

/** Metadata shown in every mode (labels only; the values live on the pages that own them). */
export const MODE_METADATA = [
  ['Sizes', 'request and reply tokens, share removed by compression'], ['Counts', 'requests, turns, subagent turns'],
  ['Verdicts', 'warnings, blocks, cache misses'], ['Costs', 'total and per re-cache'],
  ['Classes', 'counts of personal-data, secret and regulated matches'], ['Hashes', 'prompt and tool-argument hashes, never the text'],
]

/** The key panel for a mode given whether the vault key is set (true/false/null unknown). Rotation is not reported. */
export function keyStatus(mode, keySet) {
  if (mode === 'sealed') return { label: 'No key: nothing is stored', text: 'Sealed mode keeps nothing, so there is nothing to decrypt or restore.', restore: 'refused (nothing stored)', tone: 'plain', act: null }
  if (mode === 'standard') return { label: 'No key needed', text: 'Standard mode stores no encrypted content.', restore: keySet ? 'allowed for tokenized values (vault key set)' : 'not applicable', tone: 'plain', act: null }
  if (keySet === null || keySet === undefined) return { label: 'Key status unknown', text: 'The dashboard could not read whether the key is set.', restore: 'unknown', tone: 'warn', act: null }
  if (keySet) return { label: 'Key present', text: 'The application holds the key. It can read and restore stored content. The dashboard cannot.', restore: 'allowed for the key holder', tone: 'ok', act: null }
  return { label: 'Key missing: restores refused', text: 'The proxy cannot find the key. Stored content stays encrypted and every restore is refused until the key is set.', restore: 'refused', tone: 'bad', act: 'Set the key' }
}

/** The key management panel (GET /api/account/key-management): provider, key id, version, a health pill and the plain
 * sentence under it. The key id is a reference (ARN, URL, resource name), never a secret. */
export const KEY_PROVIDERS = [['local', 'Installation key (default)'], ['aws', 'AWS KMS'], ['azure', 'Azure Key Vault'], ['gcp', 'Google Cloud KMS']]
/** What a person types to confirm disabling the key: the last part of its reference (an ARN, URL or resource name), so a
 * long reference is not retyped whole; the installation key has no reference, so it is `installation key`. */
export function keyConfirmName(keyId) {
  const parts = String(keyId || '').split(/[/:]/).map((p) => p.trim()).filter(Boolean)
  return parts.length ? parts[parts.length - 1] : 'installation key'
}
export function keyMgmtModel(st) {
  if (!st || typeof st !== 'object') return { label: 'Not reported', tone: 'warn', text: 'The dashboard could not read the key setup.', provider: 'unknown', keyId: '', version: null, envelope: false, canRotate: false, canDisable: false, canEnable: false, rows: null }
  const provider = KEY_PROVIDERS.some(([id]) => id === st.provider) ? st.provider : 'local'
  const health = String(st.health || '')
  const table = {
    ok: ['Key service key active', 'ok', 'Stored content is encrypted under your key. Disabling or destroying the key in your key service makes it unreadable.'],
    local: ['Installation key', 'plain', 'Encrypted content uses the installation key (CC_ENCRYPTION_KEY). Choose a key service key to hold the master key outside this installation.'],
    no_key: ['No key set', 'bad', 'Encrypted mode has no key: set CC_ENCRYPTION_KEY or choose a key service key.'],
    disabled: ['Disabled here', 'bad', 'The key is switched off in this console: encrypted content is unreadable and nothing new is written until it is enabled again.'],
    revoked: ['Revoked in the key service', 'bad', 'The key service reports the key disabled or destroyed: encrypted content is unreadable (crypto-shredded).'],
    unreachable: ['Key service unreachable', 'warn', 'The key service did not answer. Nothing is stored in the clear; reads and writes fail until it does.'],
  }
  const [label, tone, text] = table[health] || ['Not reported', 'warn', 'The key status is not known.']
  const envelope = provider !== 'local'
  return {
    label, tone, text, provider, keyId: st.key_ref || '', version: Number.isFinite(st.key_version) ? st.key_version : null, envelope,
    canRotate: envelope && st.status === 'active', canDisable: envelope && st.status === 'active', canEnable: envelope && st.status === 'disabled',
    rows: countsMarker(st).ready ? { envelope: Number(st.envelope_rows || 0), legacy: Number(st.legacy_rows || 0) } : null,
    rowsNote: countsMarker(st).note,
    rotatedAt: st.rotated_at || null, service: st.service || null,
  }
}

