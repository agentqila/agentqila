// Connect > Routing (docs/handoff/routing-page): the read-only view of the client profiles and the upstream routing, from
// GET /api/connect/routing. Pure display models: the server copies the effective fields (Rust core) and the proxy status;
// nothing here decides policy. An unknown value is a dash, never a guess.

const DASH = '—'
const v = (x) => (x === null || x === undefined || x === '' ? DASH : String(x))
const flag = (b) => (b === true ? 'allowed' : b === false ? 'off' : DASH)
const SOURCE = { built_in: 'Built-in', file: 'CC_CLIENTS_FILE', built_in_and_file: 'Built-in + CC_CLIENTS_FILE' }

export const HOW_TO = {
  files: [
    { name: 'clients.json', what: 'client profiles, the managed file this page edits (~/.context-compiler/clients.json; used when CC_CLIENTS_FILE is unset)' },
    { name: 'CC_CLIENTS_FILE', what: 'client profiles (JSON or YAML); when set it wins and this page edits nothing' },
    { name: 'upstreams.json', what: 'routed mode: the managed upstream allow-list this page edits (~/.context-compiler/upstreams.json; used when CC_UPSTREAMS_FILE is unset; read at proxy start)' },
    { name: 'CC_UPSTREAMS_FILE', what: 'routed mode: the upstream allow-list; when set it wins and this page edits nothing' },
    { name: 'CC_UPSTREAM', what: 'the one global upstream when routed mode is off' },
  ],
  commands: ['aq config check clients.yaml', 'aq config show --client codex', 'aq config show --client claude_code'],
  reload: 'The clients file is hot-reloaded: the proxy checks it at most once a second; a refused file keeps the previous table. CC_UPSTREAMS_FILE and CC_UPSTREAM are read when the proxy starts.',
  docs: ['docs/client-profiles.md', 'docs/providers.md', 'docs/codex.md'],
}

function ago(ts, now) {
  if (typeof ts !== 'number') return DASH
  const s = Math.max(0, Math.round(now - ts))
  if (s < 60) return `${s}s ago`
  if (s < 3600) return `${Math.round(s / 60)}m ago`
  return `${Math.round(s / 3600)}h ago`
}

/** Absolute local time of the last request, or a dash. */
function stamp(ts) {
  if (typeof ts !== 'number') return DASH
  const d = new Date(ts * 1000)
  const z = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${z(d.getMonth() + 1)}-${z(d.getDate())} ${z(d.getHours())}:${z(d.getMinutes())}:${z(d.getSeconds())}`
}

/** Status inferred from recency only (Active within 5 minutes, otherwise Idle; Never used without a request): the proxy keeps no connection per client, so "connected" is never claimed. */
export function clientStatus(activity, now = Date.now() / 1000) {
  if (!activity) return DASH
  if (typeof activity.last_seen !== 'number') return 'Never used'
  const s = now - activity.last_seen
  return s <= 300 ? 'Active' : 'Idle'
}

function matchText(c) {
  if (c.id === 'default') {
    return c.applies ? 'unmatched requests (operator default_client in force)' : 'not in force: unmatched requests keep the global behaviour'
  }
  const m = c.match || {}
  const parts = []
  if ((m.routes || []).length) parts.push('route ' + m.routes.join(', '))
  if ((m.user_agent || []).length) parts.push('user agent ' + m.user_agent.join(', '))
  return parts.length ? parts.join('; ') : 'never matched (no routes)'
}

/** One display row per profile. */
export function clientRows(d, now = Date.now() / 1000) {
  if (!d || !d.available) return []
  const down = !!(d.proxy && d.proxy.reachable === false)
  return (d.clients || []).map((c) => {
    // The proxy's ring covers only its last few requests, so a quiet client (Codex beside a busy Claude Code) can be absent
    // from it: fall back to the newest recorded run for that profile.
    const live = c.activity && typeof c.activity.last_seen === 'number' ? c.activity.last_seen : null
    const ts = live != null ? live : (typeof c.last_recorded === 'number' ? c.last_recorded : null)
    const act = c.activity || (ts != null ? { recent: 0, last_seen: ts } : null)
    return {
      id: c.id || DASH, source: SOURCE[c.source] || DASH, level: v(c.level),
      storage: flag(c.content_storage), debug: flag(c.debug_logs), scoring: v(c.prompt_scoring),
      tools: v((c.tools || {}).mode), mcp: v((c.mcp || {}).mode), agents: v((c.agents || {}).reach), peers: v((c.agents || {}).peers),
      upstream: v(c.upstream), auth: v(c.auth), matchText: matchText(c),
      recent: c.activity ? String(c.activity.recent) : DASH, lastSeen: ts != null ? ago(ts, now) : DASH,
      lastSeenAt: stamp(ts),
      status: down ? 'Proxy not reachable' : clientStatus(act && ts != null ? { last_seen: ts } : act, now),
    }
  })
}

const CODEX_NOTE = 'Not routed: routed mode is off. Configure an OpenAI API row or a ChatGPT account row in Upstreams, then restart the proxy. Codex can use the shared port 8760 once the table is applied. See docs/codex.md and docs/providers.md.'

/** What the per-profile request counts cover: the ring length the proxy sent, else "recent". */
export function windowLabel(d) {
  const n = d && d.activity_window && d.activity_window.requests
  return typeof n === 'number' ? `the proxy's last ${n} requests` : "the proxy's recent requests"
}

/** The routing block: mode, the single host or the rows, refusals, the Codex note. */
export function upstreamView(d) {
  const r = (d && d.routing) || { mode: 'unknown' }
  const out = { mode: r.mode, note: '', rows: [], refused: '', issues: (r.issues || []).join(', '), codex: '' }
  if (r.mode === 'single') {
    out.note = `Routed mode is off: one global upstream (CC_UPSTREAM): ${v(r.single && r.single.host)} (from the dashboard's environment: the proxy may run with a different value).`
    out.codex = CODEX_NOTE
  } else if (r.mode === 'unknown') {
    out.note = `The proxy did not answer, so whether routed mode is on is not known. The dashboard's CC_UPSTREAM: ${v(r.single && r.single.host)}.`
  } else {
    out.note = 'Routed mode is on (CC_UPSTREAMS_FILE): each request goes to the row its client profile names.'
    out.rows = (r.upstreams || []).map((u) => ({
      id: v(u.id), family: v(u.family), host: v(u.host), enabled: u.enabled === true ? 'yes' : u.enabled === false ? 'no' : DASH,
      circuit: v(u.circuit), error: v(u.last_error_class), refusal: v(u.refusal),
    }))
    const rf = r.refused || { count: 0, reasons: {} }
    const why = Object.entries(rf.reasons || {}).map(([k, n]) => `${k} (${n})`).join(', ')
    out.refused = rf.count ? `${rf.count} refused: ${why}` : 'none refused'
  }
  return out
}

const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`

/** The page's one status line, from facts only: "2 clients · 3 providers · all healthy", or the real problem in words.
    Never names files or environment variables (where the profiles are saved is said under the Clients table). */
export function routingStatus(d) {
  if (!d || !d.available) return null
  const clients = (d.clients || []).filter((c) => c.id !== 'default').length
  const r = d.routing || {}
  const rows = r.mode === 'routed' ? (r.upstreams || []) : []
  const providers = r.mode === 'routed' ? rows.length : 1
  const head = `${plural(clients, 'client')} · ${plural(providers, 'provider')}`
  if (d.proxy && d.proxy.reachable === false) return { text: `${head} · proxy not reachable`, tone: 'warn' }
  if (r.mode === 'unknown') return { text: `${head} · proxy status not known`, tone: 'plain' }
  if (r.mode === 'single') return { text: `${head} · Codex is not routed (one provider for every request)`, tone: 'warn' }
  const problems = []
  for (const u of rows) {
    if (u.refusal) problems.push(`${u.id} provider is refused`)
    else if (u.enabled === false) problems.push(`${u.id} provider is off`)
    else if (u.circuit === 'open') problems.push(`${u.id} provider is failing`)
  }
  const refused = (r.refused || {}).count || 0
  if (refused && !problems.length) problems.push(`${plural(refused, 'provider')} refused`)
  if (!problems.length) return { text: `${head} · all healthy`, tone: 'ok' }
  const bad = rows.some((u) => u.circuit === 'open' || u.refusal) || refused
  return { text: `${head} · ${problems.join(', ')}`, tone: bad ? 'bad' : 'warn' }
}

/** Relative time only ("5m ago"), with the absolute local time for the title tooltip. */
export function lastRequest(row) {
  return { text: row && row.lastSeen ? row.lastSeen : DASH, title: row && row.lastSeenAt && row.lastSeenAt !== DASH ? row.lastSeenAt : '' }
}

const CLIENT_NAME = { codex: 'Codex', claude_code: 'Claude Code', embedded_sdk: 'Embedded SDK' }
const clientName = (id) => CLIENT_NAME[id] || id || 'an unknown client'

/** Decision W20: one line per new Responses item type the proxy met (newest first), then one per client version seen
    for the first time. From `unknown_items` of GET /api/connect/routing (the proxy's status, ids and tokens only). */
export function unknownItemNotices(d, max = 5) {
  const u = d && d.unknown_items
  if (!u) return []
  const items = (u.items || []).filter((r) => r && r.type && (r.action === 'forwarded' || r.action === 'refused' || r.action === 'withheld'))
    .sort((a, b) => (b.last_seen || 0) - (a.last_seen || 0))
  const seen = new Set()
  const out = []
  for (const r of items) {
    const key = `${r.client}|${r.client_version}|${r.type}`
    if (seen.has(key)) continue
    seen.add(key)
    const who = `${clientName(r.client)}${r.client_version ? ` ${r.client_version}` : ''}`
    const text = r.action === 'forwarded'
      ? `New item type from ${who}: ${r.type} - forwarded after scanning`
      : `New item type from ${who}: ${r.type} - ${r.action}; set Unknown items to scan_and_forward in the ${clientName(r.client)} profile`
    out.push({ key: `t-${key}`, text, tone: r.action === 'forwarded' ? 'plain' : 'warn' })
  }
  const versions = (u.versions || []).filter((v) => v && v.client && v.client_version)
    .sort((a, b) => (b.first_seen || 0) - (a.first_seen || 0))
  for (const v of versions) {
    out.push({ key: `v-${v.client}|${v.client_version}`, text: `${clientName(v.client)} ${v.client_version} seen for the first time`, tone: 'plain' })
  }
  return out.slice(0, max)
}
