// View model of the telemetry schema editor (docs/superpowers/specs/2026-11-14-telemetry-schema-rules-design.md).
// Pure: no React, no fetch. Every rule is Rust. This file only RENDERS the option lists Rust returns
// (GET /api/telemetry/schema/options), builds the profile JSON the server validates again (PUT, POST .../preview), and
// shows the `{field, code}` errors Rust answers with. The only checks here are cheap pre-checks (slug shape, key
// length, counts) so a typo is caught before the round trip; the server decides.

export const GDPR_NOTE = 'Pseudonymised data is still personal data (GDPR Art. 4(5)). A pseudonym can be linked back to a person by whoever holds the key or the lookup, so the rules of data protection still apply to it.'
export const KEY_NOTE = 'Enter the PUBLIC recipient key only. A private key must never be pasted here: it would be stored in this workspace. A public key is 43 base64url characters (letters, digits, - and _), the encoded X25519 key.'
export const SYNTHETIC_NOTE = 'The preview uses a made-up record. No real data is read or sent.'
export const PSEUDONYMS_CHANGED = 'Saved. This changed pseudonyms once: values already exported under the old rule no longer match the new pseudonyms.'
export const PSEUDONYMS_ONCE = 'Saving this will change pseudonyms once: values already exported under the old rule will no longer match the new pseudonyms.'
export const EXTRA_NOTE = 'Extra attributes are fixed labels added to every export of this workspace (for example team or cost-centre). Use lowercase letters, digits, dot, dash and underscore.'

const SIGNAL_LABELS = { resource: 'Resource (who and where)', span: 'Spans (one per request)', event: 'Span events', log_attr: 'Log attributes', metric_attr: 'Metric attributes' }
const CLASS_LABELS = { public: 'Public', pseudonymized: 'Identifiers', restricted: 'Restricted (person or host)', local_only: 'Never exported' }
const CLASS_ORDER = ['public', 'pseudonymized', 'restricted', 'local_only']
const CLASS_REASON = {
  local_only: 'Never leaves this install: content or a local-only value. Only "Left out" is possible.',
  restricted: 'This field cannot be exported under the current rules; only "Leave out" is allowed.',
  pseudonymized: 'This field cannot be exported under the current rules; only "Leave out" is allowed.',
}
const ACTION_LABELS = {
  pass: 'Send as is', redact: 'Leave out', mask: 'Mask (keep some characters)', pseudonymize: 'Pseudonymise (one-way hash)',
  generalize: 'Generalise (bucket)', encrypt: 'Encrypt to a recipient key',
}
const EPOCH_LABELS = { none: 'Never rotate', daily: 'Daily', weekly: 'Weekly', monthly: 'Monthly', quarterly: 'Quarterly' }
const MODE_LABELS = { standard: 'Standard', record_nothing: 'Record nothing', aggregate_only: 'Aggregate only', pseudonymised_controlled: 'Pseudonymised with custody' }
const NUMBER_BUCKETS = [1, 5, 10, 50, 100, 1000]
const TIME_LABELS = { minute: 'Minute', hour: 'Hour', day: 'Day' }
const SLUG = /^[a-z0-9][a-z0-9._-]{0,63}$/
const KEY_RE = /^[A-Za-z0-9_-]{43}$/

export const actionLabel = (a) => ACTION_LABELS[a] || a
// The modes a person can pick: the Rust list, minus `record_nothing`, which the installation profile sets (shown as a line).
export const modeOptions = (options) => (options?.modes || []).filter(m => m !== 'record_nothing').map(m => ({ value: m, label: MODE_LABELS[m] || m }))
export const presetOptions = (options) => (options?.presets || []).map(p => ({ value: p.id, label: p.label }))
const obj = (v) => (v && typeof v === 'object' && !Array.isArray(v) ? v : {})
const clone = (v) => JSON.parse(JSON.stringify(v))

/** Error text per Rust error code (the server sends `{field, code}` only). */
const ERROR_TEXT = {
  loosens: 'This would let out more than the rule above it allows. An override can only be stricter.',
  local_only: 'This field never leaves, so it cannot be sent in any form.',
  restricted: 'A restricted field cannot be sent as is: pseudonymise, mask, encrypt or leave it out.',
  class: 'An identifier can only be pseudonymised, encrypted or left out.',
  metric_attr: 'A metric attribute cannot be pseudonymised or encrypted.',
  kind: 'This action does not apply to this kind of value.',
  params: 'The settings of this action are incomplete or not allowed.',
  unknown_field: 'This is not a field the export knows.',
  unknown_recipient: 'Choose a recipient key that is listed under recipients.',
  unknown_client: 'This is not a known client.',
  principal: 'This is not a valid person id.',
  recipient: 'A recipient needs a unique short name and a 43-character public key.',
  extra_attribute_key: 'The attribute name must be a lowercase slug of at most 64 characters.',
  extra_attribute_value: 'The attribute value must be a lowercase slug of at most 64 characters.',
  extra_attribute_shadows_field: 'This name is already an exported field and cannot be a fixed attribute.',
  too_many_extra_attributes: 'Too many extra attributes.',
  catalog_version: 'The profile was written for another field list. Reload the preset.',
  invalid_profile: 'The profile could not be read.',
}
export const errorText = (code) => ERROR_TEXT[code] || `Refused by the server (${code}).`

/** Errors `[{field, code}]` grouped by field (`''` for none), each with its text. */
export function errorsByField(errors) {
  const out = {}
  for (const e of Array.isArray(errors) ? errors : []) {
    const k = e && e.field != null ? String(e.field) : ''
    ;(out[k] = out[k] || []).push({ code: e.code, text: errorText(e.code) })
  }
  return out
}

const defaultEpoch = (options) => ((options?.storage_epochs || []).includes('monthly') ? 'monthly' : (options?.storage_epochs || [])[0] || 'monthly')

/** A new empty profile for these options. */
export function newProfile(options) {
  return { version: options?.profile_version ?? 1, catalog_version: String(options?.catalog_version ?? ''), mode: 'standard', min_group_size: 10, storage_epoch: defaultEpoch(options), retention_days: options?.retention_days?.default ?? 90, fields: {}, clients: {}, users: {}, extra_attributes: {}, recipients: [] }
}

/** The draft to edit from a stored profile (or none). Missing maps are filled in. */
export function draftFrom(stored, options) {
  const base = newProfile(options)
  if (!stored || typeof stored !== 'object') return base
  return { ...base, ...clone(stored), fields: obj(stored.fields) && clone(obj(stored.fields)), clients: clone(obj(stored.clients)), users: clone(obj(stored.users)), extra_attributes: clone(obj(stored.extra_attributes)), recipients: clone(Array.isArray(stored.recipients) ? stored.recipients : []) }
}

const fieldMap = (options) => Object.fromEntries((options?.fields || []).map(f => [f.key, f]))
const onlyRedact = (f) => !(f.allowed || []).some(a => a !== 'redact')

/** Why a field cannot be switched on (the reason comes from its class in the Rust options), or null. */
export function forbiddenReason(f) {
  return onlyRedact(f) ? (CLASS_REASON[f.class] || 'The export rules never allow this field to leave.') : null
}

/** Fields grouped by signal, then class: [{signal, label, classes: [{cls, label, fields}]}]. */
export function groupFields(options) {
  const signals = []
  for (const f of options?.fields || []) {
    let s = signals.find(x => x.signal === f.signal)
    if (!s) { s = { signal: f.signal, label: SIGNAL_LABELS[f.signal] || f.signal, classes: [] }; signals.push(s) }
    let c = s.classes.find(x => x.cls === f.class)
    if (!c) { c = { cls: f.class, label: CLASS_LABELS[f.class] || f.class, fields: [] }; s.classes.push(c) }
    c.fields.push(f)
  }
  for (const s of signals) s.classes.sort((a, b) => CLASS_ORDER.indexOf(a.cls) - CLASS_ORDER.indexOf(b.cls))
  return signals
}

/** The rule map of a scope: the workspace's, a client's or a user's. */
function ruleMap(profile, scope) {
  if (scope && scope.client) return obj(obj(profile.clients)[scope.client])
  if (scope && scope.user) return obj(obj(profile.users)[scope.user])
  return obj(profile.fields)
}

/** The rule in force for `key` in `scope`: the scope's own, else (client, user) the workspace's, else the class default. */
export function effectiveRule(profile, key, options, scope = null) {
  const f = fieldMap(options)[key]
  if (!f) return { action: 'redact', params: {} }
  const own = ruleMap(profile, scope)[key]
  if (own) return { action: own.action, params: own.params || {} }
  if (scope) { const w = obj(profile.fields)[key]; if (w) return { action: w.action, params: w.params || {} } }
  return { action: f.default, params: {} }
}

/** Actions to offer for a field: exactly the Rust-allowed ones (never anything else). */
export function allowedActions(f) {
  return (f?.allowed || []).map(a => ({ value: a, label: ACTION_LABELS[a] || a }))
}

const range = (n) => Array.from({ length: n + 1 }, (_, i) => i)

/** The parameter selects of a rule: [{name, label, value, options: [{value, label}], optional}]. */
export function paramShape(rule, f, profile, options) {
  const p = rule.params || {}
  if (rule.action === 'mask') {
    const max = options?.max_mask_keep ?? 32
    const withValue = (v) => { const base = range(max); if (Number.isFinite(v) && !base.includes(v)) base.push(v); return base.map(n => ({ value: n, label: String(n) })) }
    return [{ name: 'keep_first', label: 'Keep first', value: p.keep_first ?? 0, options: withValue(p.keep_first) }, { name: 'keep_last', label: 'Keep last', value: p.keep_last ?? 0, options: withValue(p.keep_last) }]
  }
  if (rule.action === 'pseudonymize') {
    return [{ name: 'epoch', label: 'Change pseudonyms', value: p.epoch ?? 'none', options: (options?.epochs || []).map(e => ({ value: e, label: EPOCH_LABELS[e] || e })) }]
  }
  if (rule.action === 'generalize') {
    if (f && (f.kind === 'int' || f.kind === 'float')) {
      const sizes = NUMBER_BUCKETS.includes(p.number_bucket) || p.number_bucket == null ? NUMBER_BUCKETS : [...NUMBER_BUCKETS, p.number_bucket]
      return [{ name: 'number_bucket', label: 'Bucket size', value: p.number_bucket ?? NUMBER_BUCKETS[0], options: sizes.map(n => ({ value: n, label: String(n) })) }]
    }
    return [{ name: 'time_bucket', label: 'Time bucket', value: p.time_bucket ?? (options?.time_buckets || [])[0], options: (options?.time_buckets || []).map(t => ({ value: t, label: TIME_LABELS[t] || t })) }]
  }
  if (rule.action === 'encrypt') {
    const ids = (profile.recipients || []).map(r => r.key_id).filter(Boolean)
    return [{ name: 'recipient', label: 'Recipient key', value: p.recipient ?? '', options: ids.map(i => ({ value: i, label: i })) }]
  }
  return []
}

/** Default parameters of an action on a field, or null when none can be chosen yet (encrypt without a recipient). */
export function defaultParams(action, f, profile, options) {
  const shape = paramShape({ action, params: {} }, f, profile, options)
  const params = {}
  for (const s of shape) {
    if (s.name === 'recipient') { if (!s.options.length) return null; params.recipient = s.options[0].value }
    else if (s.name === 'keep_first') params.keep_first = 0
    else if (s.name === 'keep_last') params.keep_last = 4
    else params[s.name] = s.value
  }
  return params
}

/** One table row: the switch, the action and its parameters, with the reason a forbidden field is locked. */
export function fieldRow(options, profile, key, scope = null) {
  const f = fieldMap(options)[key]
  const rule = effectiveRule(profile, key, options, scope)
  const reason = forbiddenReason(f)
  return {
    key, name: f.name, signal: f.signal, cls: f.class, kind: f.kind, level: f.level,
    action: rule.action, params: rule.params, actions: allowedActions(f),
    include: rule.action !== 'redact', canInclude: !reason, reason,
    shape: paramShape(rule, f, profile, options),
    explicit: Object.prototype.hasOwnProperty.call(ruleMap(profile, scope), key),
  }
}

function withRule(profile, key, rule, scope) {
  const next = clone(profile)
  const bucket = scope && scope.client ? 'clients' : scope && scope.user ? 'users' : null
  let map
  if (bucket) {
    const who = scope.client || scope.user
    next[bucket] = obj(next[bucket]); next[bucket][who] = obj(next[bucket][who]); map = next[bucket][who]
  } else { next.fields = obj(next.fields); map = next.fields }
  if (rule) map[key] = rule; else delete map[key]
  if (bucket && Object.keys(map).length === 0) delete next[bucket][scope.client || scope.user]
  return next
}

/** Sets an action (with default parameters). Returns the profile unchanged for an action Rust does not allow. */
export function setAction(profile, key, action, options, scope = null) {
  const f = fieldMap(options)[key]
  if (!f || !(f.allowed || []).includes(action)) return profile
  const params = defaultParams(action, f, profile, options)
  if (params === null) return profile
  return withRule(profile, key, { action, params }, scope)
}

/** The simple switch: off = redact. On picks the field's default action, else the strictest allowed one that can be set up.
    A field that only allows redact stays off. */
export function setInclude(profile, key, on, options, scope = null) {
  const f = fieldMap(options)[key]
  if (!f) return profile
  if (!on) return withRule(profile, key, { action: 'redact', params: {} }, scope)
  if (forbiddenReason(f)) return profile
  const order = (scope ? (f.allowed || []) : [f.default, ...(f.allowed || [])]).filter(a => a && a !== 'redact')
  for (const a of order) {
    if (!(f.allowed || []).includes(a)) continue
    const next = setAction(profile, key, a, options, scope)
    if (next !== profile) return next
  }
  return profile
}

/** Sets one parameter of a rule (value taken from a select). */
export function setParam(profile, key, name, value, options, scope = null) {
  const rule = effectiveRule(profile, key, options, scope)
  const v = name === 'epoch' || name === 'time_bucket' || name === 'recipient' ? String(value) : Number(value)
  return withRule(profile, key, { action: rule.action, params: { ...rule.params, [name]: v } }, scope)
}

/** Drops a scope's own rule for a field (it falls back to the level above). */
export const clearRule = (profile, key, scope = null) => withRule(profile, key, null, scope)

/** Sets the mode, the preset label or any top-level value. */
export const setMode = (profile, mode) => ({ ...profile, mode })

/** Loads a preset profile from Rust; the stored recipients and extra attributes stay. */
export function applyPreset(profile, preset) {
  if (!preset || typeof preset !== 'object') return profile
  return { ...clone(preset), extra_attributes: { ...obj(profile.extra_attributes) }, recipients: clone(profile.recipients || []), clients: clone(obj(preset.clients)), users: clone(obj(preset.users)) }
}

// ---- extra attributes -------------------------------------------------------------------------------------------------

/** A cheap pre-check of one extra attribute: the problem text, or null. The server re-validates every rule. */
export function extraProblem(key, value, profile, options) {
  const k = String(key || '').trim(), v = String(value || '').trim()
  if (!SLUG.test(k)) return 'The name must be a lowercase slug of at most 64 characters (letters, digits, dot, dash, underscore).'
  if (!SLUG.test(v)) return 'The value must be a lowercase slug of at most 64 characters.'
  if ((options?.fields || []).some(f => f.name === k)) return errorText('extra_attribute_shadows_field')
  const have = obj(profile.extra_attributes)
  if (!(k in have) && Object.keys(have).length >= (options?.max_extra_attributes ?? 16)) return `At most ${options?.max_extra_attributes ?? 16} extra attributes.`
  return null
}
export function addExtra(profile, key, value, options) {
  if (extraProblem(key, value, profile, options)) return profile
  return { ...profile, extra_attributes: { ...obj(profile.extra_attributes), [String(key).trim()]: String(value).trim() } }
}
export function removeExtra(profile, key) {
  const next = { ...obj(profile.extra_attributes) }; delete next[key]
  return { ...profile, extra_attributes: next }
}
export const extraList = (profile) => Object.entries(obj(profile.extra_attributes)).map(([key, value]) => ({ key, value }))

// ---- recipients -------------------------------------------------------------------------------------------------------

/** Cheap pre-check of a recipient (public key shape only; whether it is private cannot be told by format). */
export function recipientProblem(keyId, publicKey, profile) {
  if (!SLUG.test(String(keyId || '').trim())) return 'The key name must be a lowercase slug.'
  if ((profile.recipients || []).some(r => r.key_id === String(keyId).trim())) return 'A key with this name exists.'
  if (!KEY_RE.test(String(publicKey || '').trim())) return 'A public key is exactly 43 base64url characters.'
  return null
}
export function addRecipient(profile, keyId, publicKey) {
  if (recipientProblem(keyId, publicKey, profile)) return profile
  return { ...profile, recipients: [...(profile.recipients || []), { key_id: String(keyId).trim(), public_key: String(publicKey).trim() }] }
}
export const removeRecipient = (profile, keyId) => ({ ...profile, recipients: (profile.recipients || []).filter(r => r.key_id !== keyId) })

// ---- overrides --------------------------------------------------------------------------------------------------------

/** Client values for the override tabs (from the Rust options). */
export const clientTabs = (options) => (options?.clients || []).map(c => ({ value: c, label: c }))

/** The override rows of one client or user: [{key, ...fieldRow}] for the fields that carry an own rule there. */
export function overrideRows(options, profile, scope) {
  return Object.keys(ruleMap(profile, scope)).filter(k => fieldMap(options)[k]).map(k => fieldRow(options, profile, k, scope))
}

/** Fields an override row can still be added for (all catalogued fields that have no own rule in this scope). */
export function overrideChoices(options, profile, scope) {
  const have = ruleMap(profile, scope)
  return (options?.fields || []).filter(f => !(f.key in have) && !onlyRedact(f)).map(f => ({ value: f.key, label: f.key }))
}

/** Adds an override for a field: starts from the strictest allowed action, so a new row never loosens by itself. */
export function addOverride(profile, key, options, scope) {
  const f = fieldMap(options)[key]
  if (!f) return profile
  if (scope.user && !String(scope.user).trim()) return profile
  const a = (f.allowed || [])[0]
  return a ? setAction(profile, key, a, options, scope) : profile
}

export const userNames = (profile) => Object.keys(obj(profile.users))

// ---- diff, warnings ---------------------------------------------------------------------------------------------------

/** Plain text of a rule. */
export function describeRule(rule) {
  if (!rule) return 'default'
  const p = rule.params || {}
  const bits = Object.entries(p).map(([k, v]) => `${k.replace(/_/g, ' ')} ${v}`)
  return actionLabel(rule.action) + (bits.length ? ` (${bits.join(', ')})` : '')
}

/** What changed between the saved profile and the draft: [{scope, key, from, to}]. */
export function diffProfiles(saved, draft) {
  const out = []
  const s = saved || {}, d = draft || {}
  const cmp = (scope, a, b) => {
    for (const k of new Set([...Object.keys(obj(a)), ...Object.keys(obj(b))])) {
      const x = obj(a)[k], y = obj(b)[k]
      if (JSON.stringify(x ?? null) !== JSON.stringify(y ?? null)) out.push({ scope, key: k, from: describeRule(x), to: describeRule(y) })
    }
  }
  if ((s.mode || 'standard') !== (d.mode || 'standard')) out.push({ scope: 'workspace', key: 'mode', from: MODE_LABELS[s.mode || 'standard'] || s.mode, to: MODE_LABELS[d.mode || 'standard'] || d.mode })
  for (const [k, label] of [['min_group_size', 'minimum group size'], ['storage_epoch', 'storage epoch'], ['retention_days', 'retention days']]) {
    if (s[k] != null && d[k] != null && s[k] !== d[k]) out.push({ scope: 'workspace', key: k, from: `${label} ${s[k]}`, to: `${label} ${d[k]}` })
  }
  cmp('workspace', s.fields, d.fields)
  for (const c of new Set([...Object.keys(obj(s.clients)), ...Object.keys(obj(d.clients))])) cmp(`client ${c}`, obj(s.clients)[c], obj(d.clients)[c])
  for (const u of new Set([...Object.keys(obj(s.users)), ...Object.keys(obj(d.users))])) cmp(`user ${u}`, obj(s.users)[u], obj(d.users)[u])
  const ea = obj(s.extra_attributes), eb = obj(d.extra_attributes)
  for (const k of new Set([...Object.keys(ea), ...Object.keys(eb)])) if (ea[k] !== eb[k]) out.push({ scope: 'extra attribute', key: k, from: ea[k] ?? 'not set', to: eb[k] ?? 'removed' })
  const ra = (s.recipients || []).map(r => r.key_id), rb = (d.recipients || []).map(r => r.key_id)
  for (const k of new Set([...ra, ...rb])) if (ra.includes(k) !== rb.includes(k)) out.push({ scope: 'recipient', key: k, from: ra.includes(k) ? 'listed' : 'not listed', to: rb.includes(k) ? 'listed' : 'removed' })
  return out
}

/** A hint that saving changes pseudonyms already exported (a pseudonymize rule added, or its epoch changed). The server
    computes the authoritative flag (`pseudonyms_change` in the PUT answer); this is the same cheap comparison, to warn first. */
export function pseudonymsChangeHint(saved, draft) {
  const pick = (p) => {
    const out = {}
    const q = p || {}
    const scopes = [['', q.fields]].concat(Object.entries(obj(q.clients)).map(([c, r]) => [`c:${c}:`, r])).concat(Object.entries(obj(q.users)).map(([u, r]) => [`u:${u}:`, r]))
    for (const [scope, rules] of scopes) for (const [k, r] of Object.entries(obj(rules))) if (r && r.action === 'pseudonymize') out[scope + k] = (r.params && r.params.epoch) || 'none'
    return out
  }
  const a = pick(saved), b = pick(draft)
  return Object.entries(b).some(([k, v]) => a[k] !== v)
}

// ---- load status ------------------------------------------------------------------------------------------------------

/** The load-status banner from `/api/config/otel` (`proxy.otel`): is this workspace locked to the Strict preset? */
export function loadStatus(otel, workspace) {
  const po = otel && otel.proxy && typeof otel.proxy.otel === 'object' && otel.proxy.otel ? otel.proxy.otel : null
  if (!po) return { known: false, locked: false, text: 'The proxy did not report its export status, so whether this profile is live is unknown.' }
  const failures = Number.isFinite(po.profile_failures) ? po.profile_failures : 0
  const digest = po.profiles && typeof po.profiles === 'object' ? po.profiles[workspace] : undefined
  const fallback = digest === 'strict-fallback' || failures > 0
  if (fallback) return { known: true, locked: true, failures, digest, text: 'This workspace is locked to the Strict preset until the stored profile is fixed. The stored profile could not be installed, so every identifier is left out of the export. Save a valid profile to lift the lock.' }
  return { known: true, locked: false, failures: 0, digest, loaded: Number.isFinite(po.profiles_loaded) ? po.profiles_loaded : null, text: digest ? `Live: the proxy runs profile ${String(digest).slice(0, 12)}.` : 'No stored profile is live for this workspace: today\'s defaults apply.' }
}

// ---- preview ----------------------------------------------------------------------------------------------------------

const SYNTH = { pseudonym: '00000000-0000-4000-8000-000000000001', slug: 'sample-value', int: 42, float: 1.5, bool: true, version: '1.2.3', model_name: 'sample-model', identifier: 'sample-id' }

/** A synthetic record for one signal: every field that has a plain sample value (enumerated fields are left out). Never real data. */
export function syntheticSample(options, signal) {
  const attrs = {}
  for (const f of options?.fields || []) {
    if (f.signal !== signal || !(f.kind in SYNTH)) continue
    attrs[f.name] = f.name === 'cc.client' ? 'claude_code' : SYNTH[f.kind]
  }
  return { signal, attrs }
}
export const previewSignals = (options) => [...new Set((options?.fields || []).map(f => f.signal))].map(s => ({ value: s, label: SIGNAL_LABELS[s] || s }))

/** Request body of POST /api/telemetry/schema/preview. */
export function previewBody(profile, options, { signal = 'span', client = '', user = '' } = {}) {
  const body = { profile, sample: syntheticSample(options, signal) }
  if (client) body.client = client
  if (user) body.user = user
  return body
}

/** Preview answer rows: what leaves, and what was dropped with its reason. */
export function previewRows(answer) {
  const a = obj(answer)
  return {
    errors: Array.isArray(a.errors) ? a.errors : [],
    exported: Object.entries(obj(a.exported)).map(([name, value]) => ({ name, value: String(value) })),
    dropped: (Array.isArray(a.dropped) ? a.dropped : []).map(d => ({ signal: d[0], field: d[1], reason: d[2], count: d[3] })),
  }
}

// ---- audit ------------------------------------------------------------------------------------------------------------

/** Schema changes from the dashboard audit log (`GET /api/audit`): newest first. */
export function auditRows(rows) {
  return (Array.isArray(rows) ? rows : []).filter(r => r && r.action === 'telemetry_schema_change')
    .map(r => ({ actor: r.actor || 'unknown', at: r.timestamp || r.created_at || '', digest: String(r.detail || '').slice(0, 12) }))
    .sort((a, b) => String(b.at).localeCompare(String(a.at)))
}

/** The text of a failed save: per field messages from the 400 body. */
export const saveErrors = (body) => errorsByField(body && body.errors)

// ---- server errors: never invisible -----------------------------------------------------------------------------------

/** Keys whose rule, attribute or recipient differs between two drafts (workspace, client or user scope alike). */
export function changedKeys(a, b) {
  const out = new Set()
  const cmp = (x, y) => { for (const k of new Set([...Object.keys(obj(x)), ...Object.keys(obj(y))])) if (JSON.stringify(obj(x)[k] ?? null) !== JSON.stringify(obj(y)[k] ?? null)) out.add(k) }
  const A = a || {}, B = b || {}
  cmp(A.fields, B.fields); cmp(A.extra_attributes, B.extra_attributes)
  for (const c of new Set([...Object.keys(obj(A.clients)), ...Object.keys(obj(B.clients))])) cmp(obj(A.clients)[c], obj(B.clients)[c])
  for (const u of new Set([...Object.keys(obj(A.users)), ...Object.keys(obj(B.users))])) cmp(obj(A.users)[u], obj(B.users)[u])
  const ra = (A.recipients || []).map(r => r.key_id), rb = (B.recipients || []).map(r => r.key_id)
  for (const k of new Set([...ra, ...rb])) if (ra.includes(k) !== rb.includes(k)) out.add(k)
  return out
}

/** The raw error list without the entries of the edited keys. */
export const dropErrors = (errors, keys) => (Array.isArray(errors) ? errors : []).filter(e => !(e && e.field != null && keys.has(String(e.field))))

/** Every server error as a line: [{field, where, text}]. `where` names the scopes of the draft that carry a rule for the field
    (workspace, client X, person Y); `body` is the generic error text, shown when the server sent no field list. */
export function errorSummary(errors, draft, body) {
  const list = Array.isArray(errors) ? errors : []
  const d = draft || {}
  const out = list.map(e => {
    const f = e.field != null ? String(e.field) : ''
    const where = []
    if (f in obj(d.fields)) where.push('workspace')
    for (const [c, r] of Object.entries(obj(d.clients))) if (f in obj(r)) where.push(`client ${c}`)
    for (const [u, r] of Object.entries(obj(d.users))) if (f in obj(r)) where.push(`person ${u}`)
    return { field: f || 'profile', where, text: errorText(e.code), whereText: where.length ? `rules for this field exist in: ${where.join(', ')} (inferred from the draft; the server does not say which one)` : '' }
  })
  if (!out.length && body) out.push({ field: 'profile', where: [], text: String(body) })
  return out
}

/** Signals (sections of the field table) that hold a field with an error. */
export const signalsWithErrors = (errors) => new Set((Array.isArray(errors) ? errors : []).map(e => String(e && e.field != null ? e.field : '').split(':')[0]).filter(Boolean))

/** Sections opened because of an error stay open while the user fixes it: the set only grows (until `reset`). */
export function latchOpen(prev, errorSignals) {
  const next = new Set(prev || [])
  for (const s of errorSignals || []) next.add(s)
  return next
}

/** The "not saved" line, recomputed from the errors that are left (empty once edits cleared them all). */
export function failureLine(errors) {
  const n = Array.isArray(errors) ? errors.length : 0
  return n ? `Not saved: ${n} problem${n === 1 ? '' : 's'} left, listed below.` : ''
}

// ---- privacy mode controls (telemetry stage 2) ------------------------------------------------------------------------

export const RECORD_NOTHING_NOTE = 'This installation records nothing. That is set by the installation profile and cannot be chosen here.'
export const MODE_CHANGE_BANNER = 'Stored identifiers are pseudonymised from now on; existing rows stay raw until the migration job runs.'
export const MODE_CHANGE_OTHER = 'The new mode applies to data stored from now on. Rows already stored are not rewritten.'
export const WEAK_GROUP_NOTE = 'A group this small makes a person easy to pick out of a team figure. Use 5 or more.'
const WEAK_BELOW = 5

/** The mode shown in the select: `record_nothing` is not selectable, so the select shows nothing chosen. */
export const modeSelectValue = (mode) => (mode === 'record_nothing' ? '' : (mode || 'standard'))
/** The informational line for `record_nothing` (the installation profile set it), else null. */
export const recordNothingNote = (profile) => (profile?.mode === 'record_nothing' ? RECORD_NOTHING_NOTE : null)

/** The banner shown when the draft's mode differs from the saved one, else null. */
export function modeChangeBanner(saved, draft) {
  const a = saved?.mode || 'standard', b = draft?.mode || 'standard'
  if (a === b) return null
  return b === 'pseudonymised_controlled' ? MODE_CHANGE_BANNER : MODE_CHANGE_OTHER
}

/** The notice listing the blocked pages while the mode is aggregate-only, else null. The page names are the backend's
 *  (`options.aggregate_blocked_pages`, derived from scope.py _AGGREGATE_ONLY_ROUTES); there is no list here. */
export function aggregateNotice(profile, options) {
  if (profile?.mode !== 'aggregate_only') return null
  const pages = Array.isArray(options?.aggregate_blocked_pages) ? options.aggregate_blocked_pages : []
  return { text: 'In aggregate-only mode these pages and routes answer "aggregate only" to everyone except a custodian:', pages }
}

/** Minimum group sizes to pick from (the Rust options list only), 2 and 3 labelled weak; the current value is always offered. */
export function groupSizeOptions(options, current) {
  const base = Array.isArray(options?.min_group_sizes) ? options.min_group_sizes : []
  const sizes = [...new Set([...base, ...(Number.isFinite(current) ? [current] : [])])].sort((a, b) => a - b)
  return sizes.map(n => ({ value: n, label: n <= 3 ? `${n} (weak)` : String(n) }))
}
/** The warning for a group size below 5, else null. */
export const groupSizeWarning = (n) => (Number(n) < WEAK_BELOW ? WEAK_GROUP_NOTE : null)

/** Storage-epoch choices, from the Rust options. */
export const storageEpochOptions = (options) => (options?.storage_epochs || []).map(e => ({ value: e, label: EPOCH_LABELS[e] || e }))

/** Cheap pre-check of the retention days against the Rust bounds; the server decides. */
export function retentionProblem(days, options) {
  const lo = options?.retention_days?.min ?? 7, hi = options?.retention_days?.max ?? 3650
  const n = Number(days)
  return Number.isInteger(n) && n >= lo && n <= hi ? null : `Retention must be a whole number of days from ${lo} to ${hi}.`
}

export const setMinGroupSize = (profile, n) => ({ ...profile, min_group_size: Number(n) })
export const setStorageEpoch = (profile, e) => ({ ...profile, storage_epoch: String(e) })
export const setRetentionDays = (profile, d) => ({ ...profile, retention_days: Number(d) })
