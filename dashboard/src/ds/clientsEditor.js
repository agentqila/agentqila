// Connect > Clients & routing, the editor (docs/handoff/clients-editor, Phase A). Pure models between the managed clients
// file (GET /api/connect/clients/config) and the edit form. The Rust validator (POST /api/connect/clients/validate) is the
// judge of every value: nothing here decides whether a table is allowed; it only shapes the form, the diff, the issue
// sentences and why Save is off. An unknown value is a dash.

import { levelLabel } from './levels.js'
import { choiceRows, multiRows } from './enumOptions.js'
import { stableJson } from './stableJson.js'

export const DASH = '—'
export const DOC = 'docs/client-profiles.md'
export const NARROW = 'A profile can only narrow what the install allows: the install setting and this one are both applied.'
export const NO_CONFIG = 'The managed clients file could not be read on this install'
export const NO_MATCH = 'Enter a route and a User-Agent to see which profile the proxy would pick'
export const EXAMPLES = [
  { label: 'A Claude Code request', route: '/v1/messages', user_agent: 'claude-cli/2.1.0 (external, cli)' },
  { label: 'A Codex request', route: '/v1/responses', user_agent: 'codex_cli_rs/0.40.0' },
  { label: 'An unknown client', route: '/v1/messages', user_agent: 'curl/8.7.1' },
]
// Every field the form shows: key, label, kind, the help sentence. The closed lists are NOT here: `opt` names the list in
// the API's `options` (GET /api/connect/clients/config, from the Rust validator's clients::field_options). Kinds:
// select (a closed list), toggle, multi (closed list plus custom values: routes), tokens (open, with suggestions),
// upstream (the ids of the upstreams table), auth (fixed modes plus a named reference).
export const FIELDS = [
  { key: 'routes', label: 'Match: routes', kind: 'multi', opt: 'routes', match: true, help: 'Request paths this profile answers, each starting with /, for example /v1/messages. A profile with no route is never picked. The proxy applies profiles on the listed routes only; a custom route is accepted but not applied.' },
  { key: 'user_agent', label: 'Match: User-Agent tokens', kind: 'tokens', suggest: 'user_agent', match: true, help: 'Lowercase pieces of the User-Agent header, for example claude-cli. Among the profiles on the route, the longest matching token wins; with none, a profile on the route with no tokens wins; otherwise the default profile.' },
  { key: 'level', label: 'Compression level', kind: 'select', opt: 'level', enforced: true, help: 'None (O0) sends requests unchanged; Light (O1) to Aggressive (O3) compress more. The proxy never goes above its own ceiling.' },
  { key: 'content_storage', label: 'Store content', kind: 'toggle', enforced: true, help: 'On: prompts and responses may be stored, if the install also stores them. Off: never for this client. ' + NARROW },
  { key: 'debug_logs', label: 'Debug logs', kind: 'toggle', enforced: true, help: 'On: debug logs may be written for this client, if the install writes them. Off: never. ' + NARROW },
  { key: 'prompt_scoring', label: 'Prompt scoring', kind: 'select', opt: 'prompt_scoring', enforced: true, help: 'off: prompts are not scored; workspace: as the workspace decides; on: scored when the install allows. ' + NARROW },
  { key: 'tools_mode', label: 'Tools', kind: 'select', opt: 'tools_mode', enforced: true, help: 'gate: tool calls go through the tool gate; deny_all: every tool call is refused.' },
  { key: 'tools_additional', label: 'Additional tools (Responses)', kind: 'select', opt: 'tools_additional', enforced: true, help: 'How the Responses API additional_tools field is treated: gate or deny_all.' },
  { key: 'tools_allow', label: 'Tool names (allow list)', kind: 'tokens', help: 'Validated, not enforced yet. Letters, digits, - _ and . only.' },
  { key: 'mcp_mode', label: 'MCP', kind: 'select', opt: 'mcp_mode', help: 'deny or allow_listed (the servers below). Validated, not enforced yet.' },
  { key: 'mcp_servers', label: 'MCP servers', kind: 'tokens', help: 'Server names for allow_listed. Validated, not enforced yet.' },
  { key: 'agents_reach', label: 'Agents: reach', kind: 'select', opt: 'agents_reach', help: 'none, listed (may_call below) or all. Validated, not enforced yet.' },
  { key: 'may_call', label: 'Agents: may call', kind: 'tokens', suggest: 'ids', help: 'Client ids this client may call. Validated, not enforced yet.' },
  { key: 'may_be_called_by', label: 'Agents: may be called by', kind: 'tokens', suggest: 'ids', help: 'Client ids that may call this client. Validated, not enforced yet.' },
  { key: 'max_depth', label: 'Agents: max chain depth', kind: 'select', opt: 'max_depth', numeric: true, help: 'How many agent hops this client may start; above the cap is refused. Validated, not enforced yet.' },
  { key: 'peers_reach', label: 'Peers: reach', kind: 'select', opt: 'peers_reach', help: 'none, listed (the peers below) or all. Validated, not enforced yet.' },
  { key: 'peers_allow', label: 'Peers: allow', kind: 'tokens', help: 'Peer ids for listed. Validated, not enforced yet.' },
  { key: 'upstream', label: 'Upstream', kind: 'upstream', help: "A row of the upstreams table, or Inherit for the path family's default. Used only with an upstreams table (edit it under Upstreams)." },
  { key: 'unknown_items', label: 'Unknown items (Responses)', kind: 'select', opt: 'unknown_items', inherit: 'Built-in default', help: 'refuse: a Responses item of a type the proxy does not know is refused; scan_and_forward: it is scanned and sent on unchanged, but not governed (tool-like items are always refused). Built-in default: scan_and_forward for codex, refuse otherwise. CC_UNKNOWN_ITEMS=refuse on the install forces refuse.' },
  { key: 'auth', label: 'Auth', kind: 'auth', help: "passthrough (the client's own credential), proxy_key, or a named reference ref:<name>; Inherit means passthrough. Never a key: a value that looks like a credential is refused (secret_in_profile)." },
]

/** The select rows of a closed-list field from the API's options; a saved value outside the list is kept, flagged. */
export function fieldRows(f, options, value) {
  const rows = choiceRows((options || {})[f.opt], value, f.inherit ? [{ value: '', label: f.inherit }] : [])
  return f.key === 'level' ? rows.map((r) => (/^O[0-3]$/.test(r.value) ? { ...r, label: levelLabel(r.value) } : r)) : rows   // None (O0), Light (O1)... the value stays O0..O3
}

/** The checkbox rows of the routes field: the routes the proxy applies profiles on, then custom ones. */
export function routeRows(options, routes) {
  return multiRows((options || {}).routes, routes, { custom: true })
}

/** Suggestions for an open token field: User-Agent tokens the profiles use, or the profile ids. */
export function suggestions(f, cfg, selfId) {
  const eff = (cfg && cfg.effective && cfg.effective.clients) || {}
  if (f.suggest === 'ids') return Object.keys(eff).filter((id) => id !== selfId).sort()
  if (f.suggest === 'user_agent') return [...new Set(Object.values(eff).flatMap((p) => ((p && p.match) || {}).user_agent || []))].sort()
  return []
}

/** The upstream select: Inherit, then each row of the upstreams table (a disabled row is shown, not selectable); a
    saved id that is not in the table stays selected and flagged. */
export function upstreamRows(rows, value) {
  const opts = (Array.isArray(rows) ? rows : []).map((r) => ({ value: r.id, label: `${r.id}${r.family ? ` (${r.family})` : ''}`,
    disabled: r.enabled === false && r.id !== value, reason: r.enabled === false ? 'disabled' : '' }))
  return choiceRows(opts, value || '', [{ value: '', label: 'Inherit (the path family default)' }])
}

/** The auth mode of a value: '' (inherit), a fixed mode, 'ref' (ref:<name>) or the value itself when unknown. */
export function authMode(v) {
  const s = String(v || '')
  return s.startsWith('ref:') ? 'ref' : s
}

/** The auth select: Inherit, the fixed modes from the API, a named reference; an unknown value stays, flagged. */
export function authRows(options, value) {
  const o = options || {}
  const fixed = Array.isArray(o.auth) ? o.auth : []
  const ref = o.auth_ref_prefix ? [{ value: 'ref', label: `named reference (${o.auth_ref_prefix}<name>)` }] : []
  return choiceRows([...fixed, ...ref], authMode(value), [{ value: '', label: 'Inherit (passthrough)' }])
}

// Protection (plan 2026-11-10): a profile is the last level after install floor > organization > workspace, strictest
// wins, so it can only tighten. The form offers Inherit and stricter values only ("standard" / "on" would change
// nothing); the Rust validator and the resolver are the judges, and no value here can loosen what is above.
export const PROTECTION_FIELDS = [
  { key: 'privacy_mode', form: 'prot_privacy_mode', label: 'Privacy mode', loosest: 'standard',
    help: 'Inherit follows the workspace. Encrypted or Sealed: what is stored for this client (run titles, plan and command text, prompt scores, readiness questions) is encrypted or kept as a length and hash only, whatever the workspace allows. Requests already stored are not changed.' },
  { key: 'content_storage', form: 'prot_content_storage', label: 'Content storage', loosest: 'on',
    help: 'Inherit follows the workspace. Off: prompts and responses of this client are never stored, whatever the workspace allows.' },
  { key: 'debug_logs', form: 'prot_debug_logs', label: 'Debug logs', loosest: 'on',
    help: 'Inherit follows the workspace. Off: no debug log lines for this client, whatever the workspace allows.' },
]
/** The select rows of a protection field: Inherit and the API's values except the loosest one (it changes nothing, so
    it is not offered); a saved loosest or unknown value stays selected (flagged when unknown). */
export function protectionRows(p, options, value) {
  const all = (((options || {}).protection || {})[p.key]) || []
  const offered = all.filter((v) => v !== p.loosest || v === value)
    .map((v) => (v === p.loosest ? { value: v, label: `${v} (no tightening: same as inherit)` } : v))
  return choiceRows(offered, value || '', [{ value: '', label: 'Inherit' }])
}

/** The workflow capture rows from the API's list; content is disabled with the reason when the profile is Sealed. */
export function captureRows(options, value, sealed) {
  const all = (((options || {}).protection || {}).workflow_capture) || []
  return choiceRows(all.map((v) => (v === 'content' && sealed ? { value: v, label: v, disabled: value !== v, reason: 'not available under Sealed' } : v)), value || 'off')
}

export const PROTECTION_NOTE ='Settings apply install floor, then organization, then workspace, then this client profile; the strictest wins. A client profile can only tighten, never loosen.'
const PROTECTION_LABEL = { install_floor: 'the install floor', organization: 'the organization', this_workspace: 'this workspace', client_profile: 'this client profile' }

/** The protection object a form holds ('' = inherit), only the fields set. */
export function protectionFromForm(f) {
  const out = {}
  for (const p of PROTECTION_FIELDS) if (f[p.form]) out[p.key] = f[p.form]
  // Workflow capture (auto workflow capture): absent means off, so off is left out; the Rust loader refuses content
  // together with this profile's Sealed (capture_content_sealed).
  // A value outside the list is kept as written (the validator then says why it is refused).
  if (f.prot_workflow_capture && f.prot_workflow_capture !== 'off') out.workflow_capture = f.prot_workflow_capture
  return out
}

/** Why a save of `next` for `id` changes what is recorded for that client (newly tightened protection), '' if not.
    Asks for a confirmation because the effect is on data, not on the profile: Sealed and Encrypted change what the
    dashboard can show, Off stops recording. */
export function protectionImpact(table, next, id) {
  const pick = (t) => (id === 'default' ? (t || {}).default_client : ((t || {}).clients || {})[id]) || {}
  const a = pick(table).protection || {}, b = pick(next).protection || {}
  const parts = []
  if (b.privacy_mode && b.privacy_mode !== a.privacy_mode && b.privacy_mode !== 'standard') parts.push(`privacy mode ${b.privacy_mode}: what is stored for this client is ${b.privacy_mode === 'sealed' ? 'kept as a length and hash only, so the dashboard can no longer show it' : 'encrypted, so the dashboard needs the key to show it'}`)
  if (b.content_storage === 'off' && a.content_storage !== 'off') parts.push('content storage off: prompts and responses of this client stop being recorded')
  if (b.debug_logs === 'off' && a.debug_logs !== 'off') parts.push('debug logs off: this client no longer writes debug log lines')
  return parts.length ? `This tightens protection for ${id}: ${parts.join('; ')}. Requests already stored are not changed.` : ''
}

/** One line per protection setting for a profile: the value it sets and, from GET /api/settings/protection (`clients`),
    what the request runs under and which level binds. `view` may be null (no database): then only the value is shown. */
export function protectionSources(view, id, protection) {
  const set = protection || {}
  const eff = view && view.clients && view.clients[id] ? view.clients[id] : null
  return PROTECTION_FIELDS.map((p) => {
    const mine = set[p.key] || null
    const r = eff ? eff[p.key] : null
    let text
    if (!r) text = mine ? `This profile asks for ${mine}.` : 'This profile sets nothing: it inherits.'
    else if (r.source === 'client_profile') text = `Runs under ${r.effective}: set by this client profile.`
    else if (r.client_profile && r.raised) text = `Runs under ${r.effective}: ${PROTECTION_LABEL[r.source] || r.source} is stricter than this profile's ${r.client_profile}, so that one binds.`
    else text = `Runs under ${r.effective}: from ${PROTECTION_LABEL[r.source] || r.source}${mine ? '' : '; this profile sets nothing'}.`
    return { key: p.key, label: p.label, text }
  })
}

/** The Protection summary of a list row, such as `store off · sealed`; a dash when the profile sets nothing. */
export function protectionSummary(profile) {
  const x = (profile && profile.protection) || {}
  const parts = []
  if (x.content_storage === 'off') parts.push('store off')
  if (x.debug_logs === 'off') parts.push('debug off')
  if (x.privacy_mode && x.privacy_mode !== 'standard') parts.push(x.privacy_mode)
  if (x.workflow_capture && x.workflow_capture !== 'off') parts.push(`capture ${x.workflow_capture}`)
  return parts.length ? parts.join(' · ') : DASH
}

const ISSUES = {
  bad_protection: 'has a protection value that is not allowed (privacy mode: standard, encrypted or sealed; content storage and debug logs: on or off; workflow capture: off, metadata or content)',
  capture_content_sealed: 'asks for workflow capture content while its privacy mode is Sealed: Sealed keeps no content, so choose metadata or off',
  unknown_field: 'has a field the schema does not know',
  secret_in_profile: 'holds something that looks like a credential: only references (passthrough, proxy_key, ref:<name>) are allowed',
  control_disable_attempt: 'tries to switch off a protection, which no profile may do',
  bad_level: 'has a level other than O0, O1, O2 or O3',
  bad_type: 'has a value of the wrong type',
  bad_value: 'has a value that is not allowed',
  bad_match: 'has a route or User-Agent token that is not allowed (routes start with /; tokens are lowercase)',
  bad_scoring: 'has a prompt scoring other than off, workspace or on',
  bad_enum: 'has a tools mode other than gate or deny_all',
  bad_mcp_mode: 'has an MCP mode other than deny or allow_listed',
  bad_reach: 'has a reach other than none, listed or all',
  depth_over_cap: 'has a chain depth above 3',
  bad_upstream: 'has an upstream that is not an id (lowercase letters, digits, _)',
  bad_auth: 'has an auth that is not passthrough, proxy_key or ref:<name>',
  reserved_id: 'uses the reserved id "default" (edit the default profile instead)',
  invalid_id: 'has an id that is not lowercase letters, digits and _ (starting with a letter, at most 40)',
  match_conflict: 'shares a route and a User-Agent token with another profile, so a request could match both',
  too_many_clients: 'has more profiles than allowed',
  bad_schema: 'names a schema this version does not read',
  bad_shape: 'is not shaped as {clients, default_client}',
  unparseable: 'could not be read as JSON or YAML',
  file_too_large: 'is larger than allowed',
}

/** One issue {code, client, field} as a sentence; an unknown code is named, not explained. */
export function issueSentence(i) {
  const who = i && i.client ? `Profile ${i.client}` : 'The table'
  const what = ISSUES[i && i.code] || `was refused (${(i && i.code) || 'no code'})`
  return `${who} ${what}${i && i.field ? ` (field ${i.field})` : ''}.`
}

const list = (x) => (Array.isArray(x) ? x.map(String) : [])
const str = (x) => (typeof x === 'string' ? x : '')

/** The edit form of one effective profile (the core's serialisation). */
export function formFromProfile(p) {
  const x = p || {}, m = x.match || {}, t = x.tools || {}, mc = x.mcp || {}, a = x.agents || {}, pe = a.peers || {}, pr = x.protection || {}
  return {
    routes: list(m.routes), user_agent: list(m.user_agent), level: x.level || 'O1',
    content_storage: x.content_storage === true, debug_logs: x.debug_logs === true,
    prompt_scoring: x.prompt_scoring === true ? 'on' : x.prompt_scoring === false ? 'off' : (x.prompt_scoring || 'off'),
    tools_mode: t.mode || 'deny_all', tools_additional: t.additional_tools || 'gate', tools_allow: list(t.allow),
    mcp_mode: mc.mode || 'deny', mcp_servers: list(mc.servers),
    agents_reach: a.reach || 'none', may_call: list(a.may_call), may_be_called_by: list(a.may_be_called_by),
    max_depth: Number.isInteger(a.max_depth) ? a.max_depth : 0, peers_reach: pe.reach || 'none', peers_allow: list(pe.allow),
    upstream: x.upstream || '', auth: x.auth || '',
    // Saved values are kept as written, also a loosest or an unknown one: the form never rewrites them.
    prot_privacy_mode: str(pr.privacy_mode), prot_content_storage: str(pr.content_storage), prot_debug_logs: str(pr.debug_logs),
    prot_workflow_capture: str(pr.workflow_capture) || 'off',
    unknown_items: str(x.unknown_items),  // '' = the built-in default for the id
  }
}

/** The file object of a form (what the managed file stores for this id). `isDefault`: no `match`. */
export function profileFromForm(f, isDefault = false) {
  const out = {}
  if (!isDefault) out.match = { routes: [...f.routes], user_agent: [...f.user_agent] }
  Object.assign(out, {
    level: f.level, content_storage: !!f.content_storage, debug_logs: !!f.debug_logs, prompt_scoring: f.prompt_scoring,
    tools: { mode: f.tools_mode, additional_tools: f.tools_additional, allow: [...f.tools_allow] },
    mcp: { mode: f.mcp_mode, servers: [...f.mcp_servers] },
    agents: { reach: f.agents_reach, may_call: [...f.may_call], may_be_called_by: [...f.may_be_called_by],
      max_depth: Number(f.max_depth), peers: { reach: f.peers_reach, allow: [...f.peers_allow] } },
    upstream: String(f.upstream || '').trim() || null, auth: String(f.auth || '').trim() || null,
  })
  const prot = protectionFromForm(f)  // left out when nothing is set: the profile then inherits
  if (Object.keys(prot).length) out.protection = prot
  if (f.unknown_items) out.unknown_items = f.unknown_items  // left out: the built-in default for the id applies
  return out
}

/** A copy of the table with `id` set to `obj` ('default' -> default_client). */
export function withProfile(table, id, obj) {
  const t = JSON.parse(JSON.stringify(table || {}))
  if (id === 'default') t.default_client = obj
  else t.clients = { ...(t.clients || {}), [id]: obj }
  return t
}

/** A copy of the table without `id` (delete a file profile, or reset a built-in / the default to built-in). */
export function withoutProfile(table, id) {
  const t = JSON.parse(JSON.stringify(table || {}))
  if (id === 'default') delete t.default_client
  else if (t.clients) {
    delete t.clients[id]
    if (!Object.keys(t.clients).length) delete t.clients
  }
  return t
}

/** One row per profile: built-ins first, then file profiles, then default. kind: built_in | override | file | default. */
export function profileList(cfg) {
  if (!cfg || !cfg.effective) return []
  const file = (cfg.content && cfg.content.clients) || {}
  const builtIn = cfg.built_in || []
  const ids = Object.keys(cfg.effective.clients || {})
  const order = [...builtIn.filter((id) => ids.includes(id)), ...ids.filter((id) => !builtIn.includes(id)).sort()]
  const rows = order.map((id) => {
    const b = builtIn.includes(id), inFile = Object.prototype.hasOwnProperty.call(file, id)
    return { id, kind: b ? (inFile ? 'override' : 'built_in') : 'file', inFile, builtIn: b,
      canDelete: !b && inFile, canReset: b && inFile, profile: cfg.effective.clients[id] }
  })
  const dIn = !!(cfg.content && cfg.content.default_client)
  rows.push({ id: 'default', kind: 'default', inFile: dIn, builtIn: true, canDelete: false, canReset: dIn,
    profile: cfg.effective.default_client || {} })
  return rows
}
/** The display name of a profile id: a built-in's label from the core (`options.builtin_labels`), '' otherwise. */
export function profileLabel(cfg, id) {
  const l = cfg && cfg.options && cfg.options.builtin_labels
  return (l && typeof l[id] === 'string' && l[id] !== id) ? l[id] : ''
}
export const KIND_LABEL = { built_in: 'Built-in', override: 'Built-in, changed in the file', file: 'Added in the file', default: 'Default (unmatched requests)' }

/** Old and new JSON of the changed profile (null when it does not exist on that side) and whether anything changed. */
export function diffView(table, next, id) {
  const pick = (t) => (id === 'default' ? (t || {}).default_client : ((t || {}).clients || {})[id])
  const a = pick(table), b = pick(next)
  const s = (x) => (x === undefined ? '(none)' : stableJson(x))
  return { old: s(a), new: s(b), changed: s(a) !== s(b) }
}

/** Why Save is off, or '' when it is on. */
export function saveBlock({ canConfig, envFileInUse, validation, saving, changed }) {
  if (!canConfig) return 'Needs the config privilege (admin role)'
  if (envFileInUse) return 'CC_CLIENTS_FILE is set, so that file is in force: edit it there'
  if (saving) return 'Saving…'
  if (!changed) return 'Nothing changed'
  if (!validation) return 'Checking…'
  if (!validation.ok) return 'The table is not valid (see the checks)'
  return ''
}

/** A new profile id: lowercase letters, digits and _, starting with a letter; not taken. '' when fine, else why. */
export function idProblem(id, taken) {
  if (!/^[a-z][a-z0-9_]{0,39}$/.test(id || '')) return 'Use lowercase letters, digits and _, starting with a letter (at most 40)'
  if (id === 'default') return 'default is reserved'
  if ((taken || []).includes(id)) return 'That id is already used'
  return ''
}

/** Token list editing: add a trimmed non-empty value once. */
export function addToken(list0, raw) {
  const v = String(raw || '').trim()
  return !v || list0.includes(v) ? list0 : [...list0, v]
}

const BY = { user_agent: 'the route and a User-Agent token matched', route: 'the route matched and it is the only profile on that route with no User-Agent token', explicit: 'the caller named it', default: 'no profile matched, so the default profile applies' }

/** The test panel's result model. */
export function matchView(r) {
  if (!r) return null
  if (!r.applies) return { id: DASH, why: `The proxy applies client profiles on ${(r.routes || ['/v1/messages', '/v1/responses']).join(' and ')} only; ${r.route} keeps the global behaviour.`, rows: [] }
  const p = r.profile || {}
  const v = (x) => (x === null || x === undefined || x === '' ? DASH : String(x))
  const flag = (b) => (b === true ? 'allowed' : b === false ? 'off' : DASH)
  const why = (BY[r.matched_by] || DASH) + (r.matched_by === 'default' ? (r.default_applied ? ' (an operator default_client is in force).' : ' (built-in: unmatched requests keep the global behaviour).') : '.')
  return { id: v(r.client), why, rows: [['Level', v(p.level)], ['Store content', flag(p.content_storage)], ['Debug logs', flag(p.debug_logs)],
    ['Prompt scoring', v(p.prompt_scoring)], ['Tools', v((p.tools || {}).mode)], ['Additional tools', v((p.tools || {}).additional_tools)],
    ['Protection', protectionSummary(p)], ['MCP', v((p.mcp || {}).mode)], ['Agents', v((p.agents || {}).reach)], ['Upstream', v(p.upstream)], ['Auth (reference)', v(p.auth)]] }
}

export const IMPACT_NOTE = 'Claude Code and Codex requests switch to this profile within about a second. Changing the compression level can break the prompt cache for conversations in progress.'
export const DELETE_NOTE = 'Deleting the managed file by hand keeps the last loaded table in force until the proxy restarts (then built-ins apply): use Delete or Reset here instead.'

/** The impact warning when a save touches a built-in, the default profile or a level; '' otherwise. */
export function impactNote(table, next, id, builtIn = ['claude_code', 'codex']) {
  const pick = (t) => (id === 'default' ? (t || {}).default_client : ((t || {}).clients || {})[id]) || {}
  const levelChanged = pick(table).level !== pick(next).level
  return builtIn.includes(id) || id === 'default' || levelChanged ? IMPACT_NOTE : ''
}

export const RESTART_NOTE = 'The proxy has not read this file yet: it needs one restart to learn the default location, or set CC_CLIENTS_FILE.'

/** After a save: what the proxy's table is, from GET /api/connect/routing (`table.matches_proxy`). */
export function proxyAfterSave(routing) {
  const m = routing && routing.table ? routing.table.matches_proxy : null
  if (m === true) return 'Saved. The proxy reports the same table: the change is in force.'
  if (m === false) return `Saved; the proxy reloads within about a second, but it still reports a different table. ${RESTART_NOTE}`
  return 'Saved; the proxy reloads within about a second. Whether it did is not known (the proxy did not answer).'
}

/** A backup name's time as UTC text, else a dash. */
export function backupLabel(v) {
  return v && typeof v.at === 'number' ? new Date(v.at * 1000).toISOString().replace('T', ' ').slice(0, 19) + ' UTC' : DASH
}

/* The edit view's three groups (plan 2026-11-12 clients-routing simplification). Field keys of FIELDS. */
export const GROUPS = {
  basics: ['upstream', 'level', 'routes', 'user_agent'],
  privacy: ['content_storage', 'debug_logs'],  // plus the protection selects and workflow capture
  advanced: ['prompt_scoring', 'tools_mode', 'tools_additional', 'tools_allow', 'mcp_mode', 'mcp_servers', 'agents_reach', 'may_call',
    'may_be_called_by', 'max_depth', 'peers_reach', 'peers_allow', 'unknown_items', 'auth'],
}
export const groupFields = (g) => GROUPS[g].map((k) => FIELDS.find((f) => f.key === k)).filter(Boolean)

/** How many Advanced fields differ from the schema's defaults (a profile that sets nothing). */
export function advancedChanges(form) {
  const base = formFromProfile({})
  return GROUPS.advanced.filter((k) => JSON.stringify(form && form[k]) !== JSON.stringify(base[k])).length
}

/** One short Settings summary of a list row: level, then protection and capture, e.g. `O2 · store off · encrypted · capture metadata`. */
export function settingsSummary(profile, level) {
  const lv = level || (profile && profile.level) || DASH
  const prot = protectionSummary(profile)
  const base = prot === DASH ? lv : `${lv} · ${prot}`
  const unk = profile && (profile.unknown_items_effective || profile.unknown_items)
  return unk && unk !== 'refuse' ? `${base} · unknown items ${unk}` : base
}

/** Where the profiles are saved, in plain words. The environment variable is named only when it is really in use. */
export function fileLine(cfg) {
  if (!cfg) return ''
  if (cfg.env_file_in_use) return `Profiles come from ${cfg.file_name || 'a file'} (with CC_CLIENTS_FILE), so this page edits nothing: change that file, or unset the variable to use the managed file.`
  return `Saved in ${cfg.file_name || 'clients.json'}${cfg.exists ? '' : ' (not created yet: built-in profiles only)'}.`
}

/** The profile a new client starts from (Add client). */
export const NEW_PROFILE = { match: { routes: ['/v1/messages'], user_agent: [] }, tools: { mode: 'gate' } }

/** The client form after a provider save from its edit view: a newly added provider is preselected in Sends to;
    editing an existing one (or a delete, savedId null) leaves the choice alone. */
export function afterProviderSave(form, provider, savedId) {
  return savedId && provider && provider.isNew ? { ...form, upstream: savedId } : form
}
