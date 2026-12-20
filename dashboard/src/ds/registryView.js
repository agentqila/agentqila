// View model of "What my agents use" (Context catalog > Browse). Pure (node --test). The server decides every status, count and
// percentage (Rust: crates/cc-catalog usage_registry, answered by GET /api/catalog/registry); this file only words them, filters
// the rows by the tags Rust put on them, and says which existing write each button calls (or why it is disabled).

export const FILTER_LABELS = {
  all: 'All',
  shadow: 'Shadow (not registered)',
  unused: 'Unused 30 days',
  new: 'New this week',
  no_owner: 'No owner',
  unclassified: 'Unclassified',
  no_policy: 'No policy',
}
export const KIND_LABELS = { tool: 'Tool', mcp_server: 'MCP server', agent: 'Agent' }
export const KIND_OPTIONS = [{ value: '', label: 'All kinds' }, ...Object.entries(KIND_LABELS).map(([value, label]) => ({ value, label }))]

// Status chips: an icon and words, never colour alone.
const CHIPS = {
  registered: { id: 'registered', icon: '✓', text: 'Registered', tone: 'ok' },
  shadow: { id: 'shadow', icon: '▲', text: 'Shadow', tone: 'bad', title: 'Seen in traffic, not registered' },
  unused: { id: 'unused', icon: '○', text: 'Unused', tone: 'warn', title: 'Registered, not called in the last 30 days' },
}
export const statusChip = (row) => CHIPS[row && row.status] || { id: 'unknown', icon: '◌', text: 'Unknown', tone: 'muted' }

/** The "No owner" chip of a registered row without an owner, and of a shadow row (it has no registration, so nobody owns it); null otherwise. */
export const ownerChip = (row) => (row && (row.no_owner || row.status === 'shadow') ? { text: 'No owner', icon: '■', tone: 'bad' } : null)

/** The rows of one filter (`all` or a tag Rust put on the row). An unknown filter shows everything. */
export function filterRows(rows, filter) {
  const list = Array.isArray(rows) ? rows : []
  if (!filter || filter === 'all' || !(filter in FILTER_LABELS)) return list
  return list.filter((r) => Array.isArray(r.tags) && r.tags.includes(filter))
}

/** The dropdown of the filters with their counts (the counts are Rust's `filter_counts`). */
export function filterOptions(counts, filters) {
  const order = Array.isArray(filters) && filters.length ? filters : Object.keys(FILTER_LABELS)
  return order.filter((f) => f in FILTER_LABELS).map((f) => ({ value: f, label: counts && Number.isFinite(counts[f]) ? `${FILTER_LABELS[f]} (${counts[f]})` : FILTER_LABELS[f] }))
}

export const callsText = (n) => (Number.isFinite(n) ? n.toLocaleString('en-US') : '—')

/** Cost in the window: '—' when no part of it could be priced (unknown, not zero); a cent floor so real spend never shows $0.00. */
export function costText(c) {
  if (!Number.isFinite(c)) return '—'
  if (c <= 0) return '$0.00'
  return c < 0.01 ? '< $0.01' : `$${c.toFixed(2)}`
}

/** "today", "yesterday", "5d ago"; "never" when the name was not called in the window. */
export function lastSeenText(row) {
  const d = row && row.idle_days
  if (!Number.isFinite(d)) return 'never'
  return d <= 0 ? 'today' : d === 1 ? 'yesterday' : `${d}d ago`
}

export const WITHHOLD_REASON = 'Agents are not gated by name, so there is nothing to withhold. Register the agent and quarantine it from its asset page.'
export const RETIRE_AGENT_REASON = 'This agent is a workspace identity with no catalog registration, so there is nothing to retire here.'

/**
 * The per-row buttons. Register and Withhold on a shadow row, Retire on an unused one. Each carries the write it calls
 * ({method, path, body}) or `enabled: false` with the reason. The server decides again (Rust) before it writes.
 * Withhold registers the shadow name as quarantined (POST /api/admin/catalog/registry/withhold); Retire removes an unused agent's
 * registration (DELETE /api/admin/catalog/registry/agents/{id}) or, for a tool or MCP server, unregisters it.
 */
export function rowActions(row, { isAdmin = false, registerNamespace = null } = {}) {
  if (!row) return []
  if (row.status === 'shadow') {
    const register = { id: 'register', label: 'Register', enabled: false, reason: '', request: null }
    if (!isAdmin) register.reason = 'Registering needs an admin.'
    else if (!registerNamespace) register.reason = 'You manage no schema to register it in.'
    else {
      register.enabled = true
      register.request = { method: 'POST', path: '/api/admin/catalog/assets', body: { namespace_id: registerNamespace, kind: row.kind, name: row.name, description: 'Registered from traffic the proxy saw' } }
    }
    const withhold = { id: 'withhold', label: 'Withhold', enabled: false, reason: '', request: null }
    if (!isAdmin) withhold.reason = 'Withholding needs an admin.'
    else if (row.kind === 'agent') withhold.reason = WITHHOLD_REASON
    else if (!registerNamespace) withhold.reason = 'You manage no schema to hold the withheld name in.'
    else {
      withhold.enabled = true
      withhold.request = { method: 'POST', path: '/api/admin/catalog/registry/withhold', body: { kind: row.kind, name: row.name, namespace_id: registerNamespace, reason: 'Withheld from the registry: seen in traffic, not registered' } }
    }
    return [register, withhold]
  }
  if (row.status === 'unused') {
    const retire = { id: 'retire', label: 'Retire', enabled: false, reason: '', request: null }
    if (!isAdmin) retire.reason = 'Retiring needs an admin.'
    else if (!row.asset_id) retire.reason = row.kind === 'agent' ? RETIRE_AGENT_REASON : 'It has no registration to retire.'
    else {
      retire.enabled = true
      retire.request = row.kind === 'agent'
        ? { method: 'DELETE', path: `/api/admin/catalog/registry/agents/${encodeURIComponent(row.asset_id)}`, body: null }
        : { method: 'DELETE', path: `/api/account/tools/${encodeURIComponent(row.asset_id)}`, body: null }
    }
    return [retire]
  }
  return []
}

/** The health strip: one tile per measure, each a link to the filtered list (`filter`). Values are Rust's. */
export function healthTiles(health) {
  if (!health) return []
  const pct = (m) => (m && Number.isFinite(m.pct) ? `${m.pct}%` : '—')
  const sub = (m) => (m && m.den > 0 ? `${m.num} of ${m.den}` : 'not measured')
  const tile = (key, label, m, why) => ({ key, label, value: pct(m), sub: sub(m), filter: m.filter, warn: m.den > 0 && m.num < m.den, title: why })
  return [
    tile('owned', 'Owned', health.owned, 'Registered assets that name an owner'),
    tile('classified', 'Classified', health.classified, 'Registered assets with a risk class'),
    tile('under_policy', 'Under a policy', health.under_policy, 'Registered assets with a governance decision (approved or quarantined; pending and legacy-allowed are not)'),
    tile('used_30d', 'Used in 30 days', health.used_30d, 'Registered assets called in the last 30 days'),
    { key: 'shadow', label: 'Shadow tools', value: String(health.shadow_count ?? 0), sub: 'seen, not registered', filter: 'shadow', warn: (health.shadow_count || 0) > 0, title: 'Names called in the last 30 days that no registration covers' },
  ]
}

export const NOT_RECORDED = 'Not recorded'
const NOT_RECORDED_WHY = {
  owned: 'No registered assets yet, or their owners could not be read',
  classified: 'No registered assets with a readable classification',
  under_policy: 'No registered assets with a readable governance decision',
  used_30d: 'No traffic recorded for you in the last 30 days',
  shadow: 'No traffic recorded for you in the last 30 days',
}

/**
 * The Catalog health strip from GET /api/catalog/health (Rust `catalog_health`). One tile per measure; a tile Rust says is not
 * recorded shows the words "Not recorded", never 0 or a good tone. `warn` only when recorded and something fails. Each tile
 * links to the Browse list filtered to the rows that fail it (the tile's `failing` is that list's size).
 */
export function stripTiles(data) {
  const tiles = data && Array.isArray(data.tiles) ? data.tiles : []
  return tiles.map((t) => {
    const recorded = t.recorded === true
    const value = !recorded ? NOT_RECORDED : t.key === 'shadow' ? String(t.num) : Number.isFinite(t.pct) ? `${t.pct}%` : NOT_RECORDED
    const sub = !recorded ? (data.attributed_only && t.key === 'shadow' ? 'Unregistered names belong to no catalog: see the organization' : (NOT_RECORDED_WHY[t.key] || '')) : t.key === 'shadow' ? 'seen, not registered' : `${t.num} of ${t.den}`
    return { key: t.key, label: t.label, recorded, value, sub, filter: t.filter, warn: recorded && (t.failing || 0) > 0,
      title: recorded && t.failing ? `${t.failing} to review: open the list` : 'Open the list' }
  })
}

/** The mark of a tile (colour is never the only carrier): a dash with no data, a cross for a tile that fails (zero or at risk), a tick otherwise. */
export const tileMark = (t) => (!t || !t.recorded ? '–' : t.warn ? '✕' : '✓')

/** The one-line summary of the strip ("Owned 88% · Classified 35% · Shadow tools 3"), for a page header or a screen reader. */
export const stripSummary = (tiles) => (tiles || []).filter((t) => ['owned', 'classified', 'shadow'].includes(t.key)).map((t) => `${t.label} ${t.value}`).join(' · ')

/** The list URL a health tile or a finding opens: the same page with the filter in the query. */
export const filterHref = (base, filter, node = '') => (!filter || filter === 'all' ? `${base}${node ? `?node=${encodeURIComponent(node)}` : ''}`
  : `${base}?tab=agents-use&filter=${encodeURIComponent(filter)}${node ? `&node=${encodeURIComponent(node)}` : ''}`)

/** The open filter of a query string: a known one, else `all`. */
export function filterFromSearch(search) {
  const v = new URLSearchParams(search || '').get('filter')
  return v && v in FILTER_LABELS ? v : 'all'
}

/** Sort keys of the table columns (cost unknown sorts last). */
export const SORT = {
  name: (r) => String(r.name || '').toLowerCase(),
  kind: (r) => r.kind || '',
  calls: (r) => (Number.isFinite(r.calls) ? r.calls : -1),
  last_seen: (r) => (Number.isFinite(r.last_seen_s) ? r.last_seen_s : -1),
  cost: (r) => (Number.isFinite(r.cost_usd) ? r.cost_usd : -1),
  status: (r) => r.status || '',
}

/** The note under the table when traffic was not shown to this viewer (the server's `traffic` field). */
export function trafficNote(d) {
  if (d && d.traffic === 'scoped_out') return 'Calls seen in traffic are shown to an organization-wide reader or at a department or organization view level. Only registrations are listed here.'
  return ''
}

// ---- Effective policy (read only): the settings an asset has today, from Rust's `effective_policy` ----

const ymd = (s) => (Number.isFinite(s) ? new Date(s * 1000).toISOString().slice(0, 10) : '')

/** The set-by chip: where the value comes from. `unavailable` says so (the governance migration has not run), never a guess. */
export function setByChip(sb) {
  const k = sb && sb.kind
  if (k === 'asset') return { icon: '✎', text: `This asset${sb.actor ? ` · ${sb.actor}` : ''}${ymd(sb.at_s) ? ` · ${ymd(sb.at_s)}` : ''}`, tone: 'ok' }
  if (k === 'default') return { icon: '○', text: 'Default, never changed', tone: 'muted' }
  if (k === 'grant') return { icon: '◆', text: `Grant${sb.node ? ` at ${sb.node}` : ''}${sb.capped ? ' · capped by the binding' : ''}`, tone: 'ok' }
  return { icon: '◌', text: 'Not available on this install', tone: 'muted' }
}

/** The lock column, from Rust's `lock` (state none, set or not_applicable): the words and an icon, never colour alone. `title` is Rust's sentence. */
export function lockChip(lock) {
  const where = lock && lock.node_name ? ` by ${lock.node_name}` : ''
  if (lock && lock.state === 'set' && lock.mandatory === true) return { icon: '■', text: `Mandatory${where}`, tone: 'bad', title: lock.text || '' }
  if (lock && lock.state === 'set' && lock.overridable_to) return { icon: '↧', text: `Overridable to ${lock.overridable_to}${where}`, tone: 'warn', title: lock.text || '' }
  if (lock && lock.state === 'not_applicable') return { icon: '–', text: 'Not lockable', tone: 'muted', title: lock.text || '' }
  return { icon: '○', text: 'No lock', tone: 'muted', title: (lock && lock.text) || '' }
}

/** Whether the Request exception button applies: a setting that a lock covers (the server checks again). */
export const canRequestException = (s) => !!(s && s.lock && s.lock.state === 'set')

/** The days field of the exception form to the `expires_s` the endpoint takes (epoch seconds), or null for a bad count. */
export function expiresFromDays(days, nowMs = Date.now()) {
  const n = Number(days)
  return Number.isInteger(n) && n >= 1 && n <= 365 ? Math.floor(nowMs / 1000) + n * 86400 : null
}

/** The request body of POST /api/policy/exceptions. */
export const exceptionBody = (assetId, key, reason, days, nowMs) => ({ asset_id: assetId, key, reason: String(reason || '').trim(), expires_s: expiresFromDays(days, nowMs) })

/** The request of PATCH /api/admin/catalog/assets/{id}/governance for one changed setting (an empty owner or environment clears it). */
export function editRequest(assetId, key, value, reason) {
  const field = key === 'governance_status' ? 'status' : key
  const v = value === '' && (key === 'owner' || key === 'environment') ? null : value
  return { method: 'PATCH', path: `/api/admin/catalog/assets/${encodeURIComponent(assetId)}/governance`, body: { [field]: v, reason: String(reason || '').trim() } }
}

/** Chip of an exception's state (pending, approved, denied, revoked, expired). */
export const EXCEPTION_STATES = {
  pending: { icon: '◔', text: 'Pending', tone: 'warn' }, approved: { icon: '✓', text: 'Approved', tone: 'ok' },
  denied: { icon: '✕', text: 'Denied', tone: 'bad' }, revoked: { icon: '✕', text: 'Revoked', tone: 'muted' }, expired: { icon: '○', text: 'Expired', tone: 'muted' },
}
export const exceptionChip = (e) => EXCEPTION_STATES[e && e.state] || { icon: '◌', text: 'Unknown', tone: 'muted' }

/** The buttons an admin has on an exception: approve and deny while pending, revoke while approved. */
export const exceptionActions = (e, isAdmin) => (!isAdmin || !e ? [] : e.state === 'pending' ? ['approve', 'deny'] : e.state === 'approved' ? ['revoke'] : [])

export const policyValueText = (v) => (v === null || v === undefined || v === '' ? 'Not set' : String(v))

// ---- Browse (Context catalog): its two tabs ----

/** The tabs of the Context catalog page, in the wireframe's order: the actions list, the registry the proxy fills from traffic, the policy, and the catalog explorer. */
export const browseTabs = () => [{ id: 'actions', label: 'Actions' }, { id: 'agents-use', label: 'What my agents use' }, { id: 'policy', label: 'Policy' }, { id: 'explorer', label: 'Catalog explorer' }]

/** The tab the page opens on: Actions (the wireframe's first tab), on a local and on a shared install alike. */
export const browseDefaultTab = () => 'actions'

export const REGISTRY_NOTE = 'Built from what the proxy saw, not typed in. A shadow row is a tool or MCP server that agents called but nobody registered.'

/** The filter pills, in the wireframe's order (All, Shadow, Unused, New) followed by the ones the health tiles link to; the counts are Rust's. */
export const filterPills = (counts, filters) => filterOptions(counts, filters)

// ---- Level picker and "Rolled up from below" (GET /api/catalog/levels, /api/catalog/rollup; Rust level_view) ----

/** The node a page address names (`?node=`), or '' for the whole organization. A malformed id is ignored. */
export function nodeFromSearch(search) {
  const v = new URLSearchParams(search || '').get('node')
  return v && /^(org|cat|ns)_[a-z0-9_]{1,44}$/.test(v) ? v : ''
}

/** The picker as grouped options: one group per level, each option `label — subtitle` (the subtitle is Rust's: "12 assets in 3 namespaces"). */
export function levelGroups(data) {
  const levels = data && Array.isArray(data.levels) ? data.levels : []
  return levels.map((lv) => ({ level: lv.level, label: lv.label, options: (lv.nodes || []).map((n) => ({ value: n.id, label: `${n.name} — ${n.subtitle}`, name: n.name, subtitle: n.subtitle, readable: n.readable !== false })) }))
}

/** The node the picker shows as selected, with its subtitle line ("Finance: 7 assets in 2 namespaces"); null before the answer arrives. */
export function selectedLevel(data) {
  if (!data || !data.selected) return null
  for (const lv of data.levels || []) for (const n of lv.nodes || []) if (n.id === data.selected) return { id: n.id, level: lv.level, name: n.name, subtitle: n.subtitle, line: `${n.name}: ${n.subtitle}` }
  return null
}

/** The page address with the node set (the organization drops it) and the rest of the query kept. */
export function withNode(search, node, orgId = 'org_default') {
  const p = new URLSearchParams(search || '')
  if (!node || node === orgId) p.delete('node'); else p.set('node', node)
  const q = p.toString()
  return q ? `?${q}` : ''
}

export const SEVERITY = {
  high: { icon: '✕', text: 'High', tone: 'bad' }, medium: { icon: '▲', text: 'Medium', tone: 'warn' }, low: { icon: '▲', text: 'Low', tone: 'warn' },
  ok: { icon: '✓', text: 'Fine', tone: 'ok' }, unknown: { icon: '◌', text: 'Not recorded', tone: 'muted' }, none: { icon: '–', text: 'Nothing registered', tone: 'muted' },
}
export const severityChip = (s) => SEVERITY[s] || SEVERITY.none

const CHILD_LEVEL_WORDS = { catalog: 'Catalog', namespace: 'Namespace', asset: 'Asset' }

/** The roll-up table: the column title ("Catalog", "Namespace", "Asset"), a line per child with a tile text per measure ("50%", "Not recorded"), the severity chip and Rust's impact sentence. */
export function rollupView(data) {
  if (!data || !Array.isArray(data.rows)) return null
  const cell = (t) => (t && t.recorded && Number.isFinite(t.pct) ? `${t.pct}%` : NOT_RECORDED)
  return {
    childLabel: CHILD_LEVEL_WORDS[data.child_level] || 'Item', node: data.node || null,
    rows: data.rows.map((r) => ({ id: r.id, name: r.name, level: r.level, subtitle: r.subtitle, severity: severityChip(r.severity), impact: (r.impact && r.impact.summary) || '',
      tiles: (r.tiles || []).map((t) => ({ key: t.key, label: t.label, text: cell(t) })), failing: r.failing || [] })),
    note: data.unattributed && data.unattributed.shadow > 0 ? `${data.unattributed.shadow} unregistered name${data.unattributed.shadow === 1 ? '' : 's'} seen in traffic belong to no catalog and show at the organization only.` : '',
  }
}

/** The registered assets a policy can be read for (rows that carry an asset id), one entry per asset, by name. */
export function policyAssets(rows) {
  const seen = new Set()
  return (Array.isArray(rows) ? rows : []).filter((r) => r && r.asset_id && !seen.has(r.asset_id) && seen.add(r.asset_id))
    .map((r) => ({ id: r.asset_id, name: r.name, kind: r.kind })).sort((a, b) => String(a.name).localeCompare(String(b.name)))
}
