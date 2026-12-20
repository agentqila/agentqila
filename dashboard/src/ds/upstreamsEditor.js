// Connect > Clients & routing, the upstreams editor (docs/handoff/upstreams-editor, Phase B). Pure models between the
// managed upstreams file (GET /api/connect/upstreams/config) and the row form. The Rust validator (POST
// /api/connect/upstreams/validate) judges every value; nothing here decides whether a table is allowed. An unknown
// value is a dash.

import { choiceRows, multiRows } from './enumOptions.js'
import { stableJson } from './stableJson.js'

export const DASH = '—'
export const DOC = 'docs/providers.md'
export const NO_CONFIG = 'The managed upstreams file could not be read on this install'
export const NEEDS_CONFIG = 'Editing and testing upstreams needs the config privilege (admin role): the table holds credential references.'
export const CODEX_NOTE = 'For Codex ChatGPT sign-in, add an openai_responses row at https://chatgpt.com/backend-api/codex. Codex uses that enabled account row with its own sign-in; no install key or named reference is allowed. Other clients keep their family defaults. Restart the proxy after saving. See docs/codex.md.'
export const RESTART_NOTE = 'Saved; the proxy applies this at its next restart. It reads the upstreams table only when it starts (no hot reload). The proxy checks this file again at start with its own environment; if it refuses the file, the proxy refuses all forwarded traffic until the file is fixed or removed (it never falls back to CC_UPSTREAM).'
export const FIRST_SAVE_NOTE = 'While no upstreams table exists the proxy sends every request to its single CC_UPSTREAM. Once this file exists, the next proxy restart turns routed mode on: each request goes to the row for its path family, and a family with no default row is refused (unsupported_provider).'
export const NO_CREDENTIALS = 'Reachable does not mean the credentials work: no credentials are sent.'

// Every field of a row the form shows: key, label, kind, help. The closed lists come from the API's `options` (GET
// /api/connect/upstreams/config, from the Rust validator's upstreams::field_options), never from a copy here.
export const ROW_FIELDS = [
  { key: 'family', label: 'Family', kind: 'select', opt: 'family', help: 'The requests this row speaks: anthropic (/v1/messages), openai_responses (/v1/responses), openai_chat (/v1/chat/completions and the other OpenAI paths).' },
  { key: 'base', label: 'Base URL', kind: 'text', suggest: 'bases', help: 'https://host[:port][/path]. No user info, query or fragment; a private, loopback or cloud-metadata host is refused (http:// only for 127.0.0.1/localhost with CC_SANDBOX=1). The host must be a known provider (docs/providers.md). A path replaces the client\'s /v1 prefix.' },
  { key: 'default_for', label: 'Default for families', kind: 'multi', opt: 'default_for', help: 'Path families this row serves when the client profile names no upstream. At most one row per family; the same wire API as Family only.' },
  { key: 'paths', label: 'Allowed paths (ChatGPT account)', kind: 'multi', opt: 'paths', accountOnly: true, help: 'The Codex endpoints this account row may forward. None ticked keeps the built-in list (all of them). Anything else is refused unsupported_path; the list of choices comes from the validator.' },
  { key: 'enabled', label: 'Enabled', kind: 'toggle', help: 'Off: the row stays listed but every request routed to it is refused (provider_disabled).' },
  { key: 'key_env', label: 'Install key (environment variable name)', kind: 'text', suggest: 'key_env', help: 'The NAME of an environment variable of the proxy holding this upstream\'s key, for example OPENAI_API_KEY. Never the key itself (refused secret_in_config). Empty: ANTHROPIC_API_KEY / OPENAI_API_KEY by family. File references are not editable here.' },
  { key: 'refs', label: 'Named references', kind: 'tokens', help: 'name=ENV_NAME pairs a client profile\'s auth "ref:name" may use, for this upstream only.' },
  { key: 'prompt', label: 'Registry prompt (name@label or name:vN)', kind: 'text', help: 'Optional. Every request routed to this row gets this registry prompt as its system-text prefix, exactly as if the client sent X-AQ-Prompt (docs/prompt-registry.md). A request that also sends a different X-AQ-Prompt is refused prompt_conflict. Messages, Chat Completions and Responses calls only. Empty: no prompt.' },
  { key: 'timeouts', label: 'Timeouts (seconds)', kind: 'timeouts', help: 'connect, header, idle, overall; empty uses the proxy\'s CC_UPSTREAM_* settings.' },
]

const ISSUES = {
  key_not_allowed: 'is an account backend: remove the install key and named references; sign in in Codex',
  account_base_path: 'must use the account backend base path https://chatgpt.com/backend-api/codex',
  bad_provider: 'names an unknown or invalid provider',
  provider_mismatch: 'names a provider that does not match its host',
  unparseable: 'could not be read as JSON or YAML',
  file_too_large: 'is larger than 64 KiB',
  file_unreadable: 'could not be read',
  unknown_field: 'has a field the schema does not know',
  secret_in_config: 'holds something that looks like a credential: only references ({"env": NAME}) are allowed',
  no_upstreams: 'has no rows (use Remove the table to go back to the single upstream)',
  too_many_upstreams: 'has more than 32 rows',
  bad_row: 'is not an object',
  bad_id: 'has an id that is not lowercase letters, digits and _ (starting with a letter, at most 40)',
  reserved_id: 'uses the reserved id "default"',
  bad_family: 'has a family other than anthropic, openai_responses or openai_chat',
  bad_base: 'has a base URL that is not https://host[:port][/path] (no user info, query, fragment or odd character)',
  insecure_base: 'uses http://, allowed only for a loopback host with CC_SANDBOX=1',
  private_host: 'points at a private, loopback, link-local or cloud-metadata host',
  bad_paths: 'has an allowed path outside the list, repeated, or an empty list',
  paths_not_allowed: 'has allowed paths, which only a ChatGPT account row takes',
  bad_default_for: 'has a default family that is unknown, repeated or of another wire API',
  bad_enabled: 'has an enabled value that is not true or false',
  bad_key: 'has a key reference that is not {"env": NAME} (NAME in capitals, digits and _)',
  bad_ref: 'has a named reference with a bad name or shape',
  bad_prompt: 'has a registry prompt that is not name@label or name:vN (lowercase letters, digits, _ and -; a version from 1)',
  bad_timeouts: 'has a timeout that is not connect, header, idle or overall, or not a number of seconds (up to 86400)',
  duplicate_id: 'repeats an id another row has',
  duplicate_default: 'is the default for a family another row is already the default for',
  env_ref_not_allowed: 'names an environment variable that could expose an internal secret: use a provider key variable such as OPENAI_API_KEY (names ending _API_KEY, _KEY, _TOKEN, _SECRET_ACCESS_KEY, _ACCESS_KEY_ID or _SESSION_TOKEN; never CC_*, DATABASE_URL, PG*, *_DSN, *_PASSWORD)',
  reserved_host: 'uses a reserved test host (.test, .example, .invalid, localhost), allowed only with CC_SANDBOX=1',
  file_ref_not_editable: 'uses a {"file": PATH} reference, which this page does not write (use an environment variable name, or CC_UPSTREAMS_FILE)',
}

/** One issue {code, index} as a sentence; `rows` (the candidate's) name the row. */
export function issueSentence(i, rows) {
  const r = i && Number.isInteger(i.index) ? (rows || [])[i.index] : null
  const who = i && Number.isInteger(i.index) ? `Row ${(r && r.id) || i.index + 1}` : 'The table'
  return `${who} ${ISSUES[i && i.code] || `was refused (${(i && i.code) || 'no code'})`}.`
}

const REFUSAL = {
  unsupported_provider: 'the host is not a known provider for this family (docs/providers.md): the proxy refuses requests to it',
  provider_disabled: 'the row is turned off',
  provider_excluded: 'the install switched this provider off',
}
export const refusalText = (code) => (code ? REFUSAL[code] || `refused (${code})` : '')

const list = (x) => (Array.isArray(x) ? x.map(String) : [])

/** The timeout keys from the API's options (an older native core: none, so no timeout boxes). */
export const timeoutKeys = (options) => (options && Array.isArray(options.timeouts) ? options.timeouts : [])

/** The family select rows; a saved family outside the list stays selected and flagged. */
export function familyRows(options, value) {
  return choiceRows((options || {}).family, value)
}

/** The default_for checkbox rows: a family of another wire API than the row's family is disabled with the reason; a
    saved value outside the list stays checked and flagged. */
export function defaultForRows(options, family, chosen) {
  const wire = (options && options.wire) || {}
  return multiRows((options || {}).default_for, chosen, {
    disabled: (f) => (wire[family] && wire[f] && wire[f] !== wire[family] ? `another wire API than ${family}` : '') })
}

/** The allowed-paths checkbox rows (closed list from the validator; a saved value outside it stays checked and flagged). */
export function pathsRows(options, chosen) {
  return multiRows((options || {}).paths, chosen)
}

/** Suggestions for the open fields: built-in provider bases of the row's family, or the family's default key name. */
export function rowSuggestions(f, options, family) {
  const o = options || {}
  if (f.suggest === 'bases') return (o.bases || []).filter((b) => !family || b.family === family).map((b) => b.base)
  if (f.suggest === 'key_env') return o.key_env && o.key_env[family] ? [o.key_env[family]] : []
  return []
}

/** The form of one file row. */
export function formFromRow(row, options) {
  const r = row || {}
  const key = r.key && typeof r.key === 'object' ? r.key : null
  const refs = r.refs && typeof r.refs === 'object' ? Object.entries(r.refs).map(([n, v]) => `${n}=${v && v.env ? v.env : (v && v.file ? '(file)' : '')}`) : []
  const t = r.timeouts && typeof r.timeouts === 'object' ? r.timeouts : {}
  return {
    // A saved family is kept as written (an unknown one is shown flagged, never rewritten); a new row starts on the first.
    id: String(r.id || ''), provider: r.provider, family: typeof r.family === 'string' && r.family ? r.family : String(((options || {}).family || ['anthropic'])[0]), base: String(r.base || 'https://'),
    default_for: list(r.default_for), prompt: typeof r.prompt === 'string' ? r.prompt : '', paths: list(r.paths), enabled: r.enabled !== false, key_env: key && key.env ? String(key.env) : '',
    key_file: !!(key && key.file), orig_key: key, orig_refs: r.refs && typeof r.refs === 'object' ? r.refs : {}, refs, timeouts: Object.fromEntries(Object.keys(t).map((k) => [k, String(t[k])])),
  }
}

/** The file row of a form (only the fields that are set, so a row stays as small as it was written). */
export function rowFromForm(f) {
  const out = { id: f.id, base: String(f.base || '').trim(), family: f.family }
  if (f.provider) out.provider = f.provider
  if (f.default_for.length) out.default_for = [...f.default_for]
  if ((f.paths || []).length) out.paths = [...f.paths]
  if (!f.enabled) out.enabled = false
  if (String(f.prompt || '').trim()) out.prompt = String(f.prompt).trim()
  if (String(f.key_env || '').trim()) out.key = { env: String(f.key_env).trim() }
  else if (f.key_file && f.orig_key) out.key = f.orig_key  // kept as written: the validator then says it is not editable here
  if (f.refs.length) {
    out.refs = {}
    for (const p of f.refs) {
      const [n, ...rest] = String(p).split('=')
      const v = rest.join('=').trim()
      out.refs[n.trim()] = v === '(file)' && (f.orig_refs || {})[n.trim()] ? f.orig_refs[n.trim()] : { env: v }
    }
  }
  const t = {}
  for (const [k, raw] of Object.entries(f.timeouts || {})) {  // every key kept, also one the list does not know
    const v = String(raw || '').trim()
    if (v) t[k] = Number.isFinite(Number(v)) ? Number(v) : v
  }
  if (Object.keys(t).length) out.timeouts = t
  return out
}

const rowsOf = (table) => (table && Array.isArray(table.upstreams) ? table.upstreams : [])

/** A copy of the table with row `id` replaced (or appended when new). */
export function withRow(table, id, row) {
  const rows = rowsOf(table).map((r) => JSON.parse(JSON.stringify(r)))
  const i = rows.findIndex((r) => r && r.id === id)
  if (i >= 0) rows[i] = row
  else rows.push(row)
  return { ...(table || {}), upstreams: rows }
}

/** A copy of the table without row `id`; null when it was the last row (Remove the table). */
export function withoutRow(table, id) {
  const rows = rowsOf(table).filter((r) => !(r && r.id === id))
  return rows.length ? { ...(table || {}), upstreams: rows } : null
}

/** One line per row: the file row and the core's reading of it (scheme, host, refusal). */
export function rowList(cfg) {
  if (!cfg || !cfg.content) return []
  const core = Object.fromEntries((cfg.rows || []).map((r) => [r.id, r]))
  return rowsOf(cfg.content).filter((r) => r && typeof r === 'object').map((r) => {
    const c = core[r.id] || {}
    return { id: String(r.id || DASH), family: r.family || DASH, host: c.host || DASH, enabled: r.enabled !== false,
      defaults: list(r.default_for).join(', ') || DASH, key: c.account_backend ? 'Client sign-in' : r.key && r.key.env ? `env ${r.key.env}` : r.key ? '(file)' : 'by family',
      refusal: c.refusal || null, row: r }
  })
}

/** Old and new JSON of the changed row and whether anything changed. */
export function diffView(table, next, id) {
  const pick = (t) => rowsOf(t).find((r) => r && r.id === id)
  const s = (x) => (x === undefined ? '(none)' : stableJson(x))
  const a = pick(table), b = pick(next)
  return { old: s(a), new: s(b), changed: s(a) !== s(b) }
}

/** Why Save is off, or ''. */
export function saveBlock({ canConfig, envFileInUse, validation, saving, changed }) {
  if (!canConfig) return 'Needs the config privilege (admin role)'
  if (envFileInUse) return 'CC_UPSTREAMS_FILE is set, so that file is in force: edit it there'
  if (saving) return 'Saving…'
  if (!changed) return 'Nothing changed'
  if (!validation) return 'Checking…'
  if (!validation.ok) return 'The table is not valid (see the checks)'
  return ''
}

/** A new row id: '' when fine, else why. */
export function idProblem(id, taken) {
  if (!/^[a-z][a-z0-9_]{0,39}$/.test(id || '')) return 'Use lowercase letters, digits and _, starting with a letter (at most 40)'
  if (id === 'default') return 'default is reserved'
  if ((taken || []).includes(id)) return 'That id is already used'
  return ''
}

/** The proxy line and whether a restart is required, from the config answer's `proxy` and the saved file. */
export function proxyState(cfg) {
  const p = (cfg && cfg.proxy) || {}
  const exists = !!(cfg && cfg.exists)
  if (cfg && cfg.env_file_in_use) {
    return { restart: false, mode: p.mode || 'unknown', text: 'CC_UPSTREAMS_FILE is set: the proxy uses that file; this page edits nothing.' }
  }
  if (p.mode === 'unknown' || !p.mode) {
    return { restart: false, mode: 'unknown', text: 'The proxy did not answer, so whether it runs this table is not known.' }
  }
  if (p.mode === 'single') {
    return exists
      ? { restart: true, mode: 'single', text: 'Routed mode is OFF in the proxy (single CC_UPSTREAM), but a saved table exists: restart the proxy to apply it.' }
      : { restart: false, mode: 'single', text: 'Routed mode is OFF: the proxy sends every request to its single CC_UPSTREAM. No upstreams table is saved.' }
  }
  if (!exists) {
    return { restart: true, mode: 'routed', text: 'Routed mode is ON in the proxy, but the table was removed here: restart the proxy to go back to the single upstream.' }
  }
  if (p.applied === true) return { restart: false, mode: 'routed', text: 'Routed mode is ON and the proxy runs the saved table.' }
  return { restart: true, mode: 'routed', text: 'Routed mode is ON, but the proxy runs a different table than the one saved here: restart the proxy to apply the saved one.' }
}

const ERROR_TEXT = {
  dns_failed: 'the host name did not resolve',
  refused_address: 'the host resolves to a private, loopback, link-local or metadata address: not contacted',
  refused_by_outbound_policy: 'the install\'s outbound policy (shared mode) does not allow this host: not contacted',
  connect_failed: 'no TCP connection could be made',
  tls_failed: 'the TLS handshake or certificate check failed',
  timeout: 'no answer within the time limit (connect 3 s, total 5 s)',
  protocol_error: 'the server did not answer HTTP',
  row_refused: 'the row is refused',
  reserved_host: 'a reserved test host (.test, .example, .invalid, localhost): not contacted',
  port_not_allowed: 'only port 443 (or 8443) is tested: not contacted',
}
const STATUS_TEXT = { '2xx': 'the server answered success', '3xx': 'the server answered a redirect (never followed)', '4xx': 'the server answered (4xx is normal without credentials)', '5xx': 'the server answered with a server error' }

/** The test result as rows [label, value, meaning]. */
export function testView(r) {
  if (!r) return null
  return [
    ['Reachable', r.reachable ? 'yes' : 'no', r.reachable ? 'a TCP connection to the row\'s own host was made' : (ERROR_TEXT[r.error_class] || 'not reached')],
    ['TLS', r.tls || DASH, r.tls === 'ok' ? 'the certificate is valid for the host' : r.tls === 'n/a' ? 'plain http (sandbox loopback row)' : 'not established'],
    ['HTTP status', r.http_status_class || DASH, STATUS_TEXT[r.http_status_class] || 'no HTTP answer'],
    ['Latency', Number.isInteger(r.latency_ms) ? `${r.latency_ms} ms` : DASH, 'from the name lookup to the answer\'s status line'],
    ...(r.error_class ? [['Error', r.error_class, ERROR_TEXT[r.error_class] || DASH]] : []),
  ]
}

/** A backup's time as UTC text. */
export function backupLabel(v) {
  return v && typeof v.at === 'number' ? new Date(v.at * 1000).toISOString().replace('T', ' ').slice(0, 19) + ' UTC' : DASH
}

/** Families with no default row in a table (requests of that family would be refused in routed mode). */
export function uncoveredFamilies(table, families) {
  const covered = new Set(rowsOf(table).flatMap((r) => (r && r.enabled !== false ? list(r.default_for) : [])))
  return (families || []).filter((f) => !covered.has(f))
}

/** A request error as text. */
export function sendError(status, body, rows) {
  if (status === 422 && body && body.error === 'row_refused') return `The row is refused: ${refusalText(body.refusal)}.`
  if (status === 422) return ((body && body.issues) || []).map((i) => issueSentence(i, rows)).join(' ') || 'The table is not valid.'
  if (status === 409 && body && body.error === 'stale') return 'The file changed since this page read it: reload the page and try again.'
  if (status === 409 && body && body.error === 'env_file_in_use') return 'CC_UPSTREAMS_FILE is set: this page edits nothing.'
  if (status === 429) return body && body.error === 'row_rate_limited' ? 'This row was tested less than 10 seconds ago.' : 'Too many requests: wait a minute.'
  if (status === 403) return 'Needs the config privilege (admin role).'
  return (body && body.error) || `request failed (HTTP ${status})`
}

/* The merged Providers table (plan 2026-11-12 clients-routing simplification): one row per provider, from the saved table
   (GET /api/connect/upstreams/config, config role) and what the running proxy reports (GET /api/connect/routing).
   The proxy reads the saved table only when it starts, so each row says which of the two it is. */
export const PROVIDER_STATE = { running: 'Running', pending: 'Saved, applies at next restart', not_running: 'Not running', off: 'Off, as saved', unknown: 'Not known: the proxy did not answer' }
export const PENDING_LINE = 'Some saved provider changes are not running yet: they apply when the proxy restarts.'
export const PROVIDER_RESTART = 'Providers apply at the next proxy restart.'
const HEALTH = { open: 'failing', half_open: 'recovering', closed: 'healthy' }

/** On/Off plus the circuit and the last error in words, from the proxy's row (else the saved row's switch). */
export function providerStatus(running, saved) {
  if (running) {
    if (running.enabled === false) return 'Off'
    const h = HEALTH[running.circuit] || 'healthy'
    return `On · ${h}${running.last_error_class ? ` (last error: ${running.last_error_class})` : ''}`
  }
  if (saved) return saved.enabled ? 'On' : 'Off'
  return DASH
}

/** {key, text}: Running (saved matches the proxy), Saved, applies at next restart (differs, new, or removed but still
    running), Not running (refused or absent although the proxy runs the saved table), Off (disabled and not running). */
export function providerState(saved, running, { known = true, mode = 'unknown', applied = null } = {}) {
  const st = (key, why = '') => ({ key, text: why ? `${PROVIDER_STATE[key]}: ${why}` : PROVIDER_STATE[key] })
  if (mode === 'unknown') return st('unknown')
  if (!known) return running ? (running.refusal ? st('not_running', refusalText(running.refusal)) : st('running')) : st('unknown')
  if (saved && !running) {
    if (saved.refusal) return st('not_running', refusalText(saved.refusal))
    if (!saved.enabled) return st('off')
    if (mode === 'routed' && applied === true) return st('not_running', 'the proxy did not load it')
    return st('pending')
  }
  if (saved && running) {
    if (running.refusal) return st('not_running', refusalText(running.refusal))
    const differs = saved.enabled !== (running.enabled !== false)
      || (saved.host !== DASH && running.host && saved.host !== running.host)
      || (saved.family !== DASH && running.family && saved.family !== running.family)
    if (differs) return st('pending')
    return saved.enabled ? st('running') : st('off')
  }
  if (!saved && running) return st('pending', 'removed from the saved table, still running')
  return st('unknown')
}

/** Which clients send to a provider: the profiles naming it, plus the families it is the default for. */
export function usedBy(id, saved, clients) {
  const names = (clients || []).filter((c) => c && c.upstream === id).map((c) => c.id)
  const fams = saved && saved.defaults && saved.defaults !== DASH ? `default for ${saved.defaults}` : ''
  return [...names, fams].filter(Boolean).join(', ') || DASH
}

/** The merged rows: saved rows first (in file order), then rows only the proxy reports. */
export function providerRows({ cfg = null, routing = null, clients = [] } = {}) {
  const r = routing || { mode: 'unknown' }
  const saved = rowList(cfg)
  const running = r.mode === 'routed' ? (r.upstreams || []) : []
  const ctx = { known: !!cfg, mode: r.mode || 'unknown', applied: cfg && cfg.proxy ? cfg.proxy.applied : null }
  const ids = [...saved.map((s) => s.id), ...running.map((u) => u.id).filter((id) => !saved.some((s) => s.id === id))]
  return ids.map((id) => {
    const s = saved.find((x) => x.id === id) || null
    const u = running.find((x) => x.id === id) || null
    return { id, host: (s && s.host !== DASH ? s.host : null) || (u && u.host) || DASH, family: (s && s.family) || (u && u.family) || DASH,
      saved: s, running: u, status: providerStatus(u, s), state: providerState(s, u, ctx), usedBy: usedBy(id, s, clients) }
  })
}

/** The one calm line under the table when anything is pending a restart; '' when the saved table is what runs. */
export const pendingLine = (rows) => ((rows || []).some((p) => p.state.key === 'pending') ? PENDING_LINE : '')

/** A client's Sends to cell (plan 2026-11-12, revised): `{text, badge, title, tone}`, the provider id, host and health in
    one short line, e.g. `openai · api.openai.com · healthy`; badge `applies at restart` when the saved provider differs
    from the running one; refused / failing / not running in words; no provider set: `default (<family>: <id>, ...)`.
    `providers`: providerRows(). */
export function sendsTo(upstream, providers) {
  const list = providers || []
  if (!upstream || upstream === DASH) {
    const d = list.filter((p) => p.saved && p.saved.enabled && p.saved.defaults && p.saved.defaults !== DASH).map((p) => `${p.saved.defaults}: ${p.id}`)
    return { text: d.length ? `default (${d.join('; ')})` : 'default', badge: '', title: '', tone: 'plain' }
  }
  const p = list.find((x) => x.id === upstream)
  if (!p) return { text: list.length ? `${upstream} · not in the providers list` : upstream, badge: '', title: '', tone: list.length ? 'warn' : 'plain' }
  const u = p.running
  let health, tone = 'plain'
  if (p.state.key === 'not_running') { health = p.state.text.replace(/^Not running/, 'not running'); tone = 'bad' }
  else if (p.state.key === 'unknown') health = 'status not known'
  else if (u && u.enabled === false) { health = 'off'; tone = 'warn' }
  else if (u && u.circuit === 'open') { health = 'failing'; tone = 'bad' }
  else if (u && u.circuit === 'half_open') { health = 'recovering'; tone = 'warn' }
  else if (u) health = 'healthy'
  else if (p.saved && !p.saved.enabled) { health = 'off'; tone = 'warn' }
  else health = 'not running yet'
  return { text: `${p.id} · ${p.host} · ${health}`, badge: p.state.key === 'pending' ? 'applies at restart' : '', tone,
    title: u && u.last_error_class ? `Last error: ${u.last_error_class}` : '' }
}
