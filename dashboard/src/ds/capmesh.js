// Account > Capabilities (CapMesh) in words and rows. Pure, so node --test covers what the page shows. Nothing here
// decides: the states, their effect on the use list, the intervals and staleness limits come from the server, which
// asks Rust (cc_catalog::capmesh_host options; the verdict itself is cc_catalog::use_list). CapMesh never authorizes a
// call; AgentQila does.

export const TOKEN_REF_HELP = 'A reference only: env:NAME (an environment variable of the dashboard) or file:/path. ' +
  'The token itself is never sent, stored or shown.'

// A token field must hold a reference, never a value (the server refuses a value too).
export function tokenRefProblem(v) {
  const s = String(v || '').trim()
  if (!s) return 'A token reference is required'
  if (/^env:[A-Z0-9_]{1,128}$/.test(s)) return ''
  if (/^file:.{1,512}$/.test(s)) return ''
  return 'Use env:NAME (upper case) or file:/path; a token value is never accepted'
}

export function urlProblem(v) {
  const s = String(v || '').trim()
  if (!s) return 'The CapMesh registry URL is required'
  if (!/^https?:\/\/[^\s/@?#]+(\/[^\s?#]*)?$/.test(s)) return 'Use http(s)://host[:port], no user, query or fragment'
  return ''
}

const SHAPE_ICON = { circle: '●', triangle: '▲', hourglass: '⧗', octagon: '⯃', square: '■', cross: '✕', question: '?' }
const TONE_CLASS = { ok: 'text-emerald-300', warn: 'text-amber-300', info: 'text-cyan-300', bad: 'text-red-300' }

// A state as shape + colour + text (never colour alone), from the server's fixed list.
export function stateDisplay(options, state) {
  const rows = options && Array.isArray(options.states) ? options.states : []
  const hit = rows.find(r => r && r.state === state) || rows.find(r => r && r.state === 'unknown')
    || { state, shape: 'question', tone: 'bad', text: 'Unknown to CapMesh (denied)', effect: 'hard_deny' }
  return { state: hit.state, icon: SHAPE_ICON[hit.shape] || '?', cls: TONE_CLASS[hit.tone] || 'text-gray-400',
    text: hit.text, hard: hit.effect === 'hard_deny', effect: hit.effect }
}

// The interval / staleness dropdowns: only the server's fixed sets.
export function secondsOptions(list) {
  return (Array.isArray(list) ? list : []).filter(n => Number.isInteger(n) && n > 0).map(n => ({
    value: n, label: n < 60 ? `${n} s` : n < 3600 ? `${n / 60} min` : `${n / 3600} h` }))
}

const FRESH = {
  fresh: { icon: '●', cls: 'text-emerald-300', text: 'Fresh' },
  stale: { icon: '▲', cls: 'text-amber-300', text: 'Stale: past the staleness limit (enforce fails closed)' },
  unavailable: { icon: '■', cls: 'text-red-300', text: 'Unavailable: retries paused (breaker open); last good state in force' },
  never: { icon: '○', cls: 'text-gray-400', text: 'Never synchronised' },
}

export function freshnessBadge(status) {
  return FRESH[(status && status.freshness) || 'never'] || FRESH.never
}

// The settings form's body from its fields (strings from inputs); numbers only from the dropdowns.
export function configBody(v, version) {
  const body = { url: String(v.url || '').trim(), token_ref: String(v.token_ref || '').trim(),
    capmesh_org: String(v.capmesh_org || '').trim(), interval_s: Number(v.interval_s), max_stale_s: Number(v.max_stale_s),
    enabled: !!v.enabled, allow_degraded: !!v.allow_degraded,
    mappings: (v.mappings || []).filter(m => m && m.capmesh_namespace && m.namespace_id).map(m => ({
      capmesh_namespace: String(m.capmesh_namespace).trim(), namespace_id: m.namespace_id,
      department_id: m.department_id || null })) }
  if (Number.isInteger(version)) body.expected_version = version
  return body
}

export function usedByText(n) {
  if (!Number.isInteger(n) || n <= 0) return 'not on any use list'
  return n === 1 ? 'used by 1 application' : `used by ${n} applications`
}

function evalText(ev) {
  if (!ev || typeof ev !== 'object') return 'no evaluation yet'
  const score = typeof ev.score === 'number' ? ev.score.toFixed(2) : '—'
  const when = Number.isInteger(ev.last_run_at) ? new Date(ev.last_run_at * 1000).toISOString().slice(0, 16).replace('T', ' ') : '—'
  return `${ev.outcome || '—'} · score ${score} · ${when}`
}

const KIND_LABEL = { skill: 'Skill', mcp_server: 'MCP server', tool: 'Tool' }

// The capability table's rows (server order).
export function capabilityRows(view) {
  const rows = view && Array.isArray(view.capabilities) ? view.capabilities : []
  const options = view && view.options
  return rows.filter(r => r && r.asset_id).map(r => ({
    key: r.asset_id, asset_id: r.asset_id, name: String(r.name || ''), kind: KIND_LABEL[r.kind] || r.kind,
    version: r.version || '', state: stateDisplay(options, r.state), evaluation: evalText(r.evaluation),
    source: r.capmesh_name || '', scope: r.scope || null, used_by: Number.isInteger(r.used_by) ? r.used_by : 0, used_text: usedByText(r.used_by),
  }))
}

// The status panel's lines.
export function statusLines(status) {
  if (!status) return [{ label: 'CapMesh registry', value: 'not configured' }]
  const c = status.counts || {}
  const by = c.by_state || {}
  return [
    { label: 'Generation', value: String(status.generation ?? 0) },
    { label: 'Last sync', value: status.last_sync_at || 'never' },
    { label: 'Breaker', value: status.breaker === 'open' ? 'open (retries paused)' : 'closed' },
    { label: 'Capabilities', value: `${c.assets || 0} (${Object.entries(by).map(([k, n]) => `${k} ${n}`).join(', ') || 'none'})` },
    { label: 'Skipped', value: String(c.skipped || 0) },
    { label: 'Last error', value: status.last_error || 'none' },
  ]
}

// The CapMesh badge of a use-list row (provenance + a clear suspended state); null for a resource CapMesh does not
// manage.
export function provenanceBadge(capmesh) {
  if (!capmesh || typeof capmesh !== 'object') return null
  const s = capmesh.state
  const hard = s === 'suspended' || s === 'withdrawn' || s === 'rejected' || s === 'unknown'
  const text = s === 'suspended' ? 'Suspended in CapMesh: denied in observe and enforce'
    : hard ? `${s} in CapMesh: denied`
    : s === 'degraded' || s === 'pending_approval' ? `${s.replace('_', ' ')} in CapMesh: follows the use-list mode`
    : s === 'deprecated' ? 'Deprecated in CapMesh: allowed, flagged' : 'Active in CapMesh'
  return { label: `CapMesh ${capmesh.version || ''}`.trim(), text: capmesh.stale ? `${text} (CapMesh registry stale)` : text,
    cls: hard ? 'text-red-300 border-red-400/40' : s === 'active' ? 'text-emerald-300 border-emerald-400/30' : 'text-amber-300 border-amber-400/40',
    suspended: s === 'suspended', hard, title: `${capmesh.capmesh_name || ''} ${capmesh.digest ? capmesh.digest.slice(0, 19) : ''}`.trim() }
}
