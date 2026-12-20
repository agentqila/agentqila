// Split a workspace by client: pure helpers for the wizard card and the Client routing panel. The plan, its counts and every refusal come
// from the server (Rust, cc_policy::split_workspaces); nothing here decides what moves.

/** The clients the routing panel lists: the server's profiles first, then `embedded` (it follows its credential, never a rule). */
export const EMBEDDED = 'embedded'
export const EMBEDDED_NOTE = 'Embedded agents follow the workspace of their credential. To land them in a workspace, issue the embedded credential there.'

const LABELS = { claude_code: 'Claude Code', codex: 'Codex', [EMBEDDED]: 'Embedded SDK' }
export const clientLabel = id => LABELS[id] || id

/** One row per known client. `state` is the `/api/w/{ws}/attribution` answer: `{client_profiles, mappings, workspaces}`.
    A client with no mapping lands in the Default workspace (`workspace_id: ''`). */
export function routeRows(state) {
  const maps = new Map(((state && state.mappings) || []).map(m => [m.client_profile, m]))
  const seen = new Set()
  const ids = [...((state && state.client_profiles) || [])].filter(c => c !== EMBEDDED && c !== 'embedded_sdk')
  const rows = ids.filter(c => !seen.has(c) && seen.add(c)).map(c => {
    const m = maps.get(c)
    return { client: c, label: clientLabel(c), workspace_id: m ? m.workspace_id : '', updated_at: m ? m.updated_at : null, updated_by: m ? m.updated_by : null, fixed: false }
  })
  // a mapping for a profile the list no longer names is kept visible, never silently dropped
  for (const [c, m] of maps) if (!seen.has(c)) rows.push({ client: c, label: clientLabel(c), workspace_id: m.workspace_id, updated_at: m.updated_at, updated_by: m.updated_by, fixed: false })
  rows.push({ client: EMBEDDED, label: clientLabel(EMBEDDED), workspace_id: '', updated_at: null, updated_by: null, fixed: true })
  return rows
}

/** Options of the workspace select: the server's active workspaces, plus "Default (no rule)" for no mapping. */
export function routeOptions(state, defaultName = 'Default workspace') {
  const list = ((state && state.workspaces) || []).map(w => ({ value: w.id, label: w.name || w.id }))
  return [{ value: '', label: `${defaultName} (no rule)` }, ...list.filter(w => w.value !== 'ws_default')]
}

/** "Rule in effect since 23 Nov 2026 14:05 (set by x)"; the rule applies to the next request (the proxy re-reads every few seconds). */
export function sinceWords(row) {
  if (row.fixed) return EMBEDDED_NOTE
  if (!row.workspace_id) return 'No rule: runs from this client land in the Default workspace.'
  if (!row.updated_at) return 'Rule in effect.'
  const d = new Date(row.updated_at)
  if (Number.isNaN(d.getTime())) return 'Rule in effect.'
  const when = d.toLocaleString(undefined, { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' })
  return `Rule in effect since ${when}${row.updated_by ? ` (set by ${row.updated_by})` : ''}. It applies to new runs only.`
}

/** The wizard card's state from the GET answer: loading, error, refused (with the server's reason), nothing to do, or a plan. */
export function cardState(s) {
  if (!s || s.loading) return { kind: 'loading' }
  if (s.error) return { kind: 'error', words: s.error }
  const p = s.plan
  if (!p) return { kind: 'loading' }
  if (!p.ok) {
    const code = p.refused && p.refused.code
    // A pseudonymised source cannot have its runs moved; the other mode (new traffic only) is offered instead of a dead end.
    if (code === 'privacy_mode' && p.move_history !== false) return { kind: 'refused', words: HISTORY_STAYS_WORDS, detail: p.refused.reason, code, canRouteOnly: true }
    return { kind: 'refused', words: (p.refused && p.refused.reason) || 'The split is not possible here.', code }
  }
  if (p.noop) return { kind: 'noop', routeOnly: p.move_history === false }
  return { kind: 'plan', plan: p, routeOnly: p.move_history === false }
}

export const HISTORY_STAYS_WORDS = 'History stays in Default because its privacy mode ties identifiers to the workspace.'
export const ROUTE_ONLY_LABEL = 'Create the workspaces and route new traffic only'

/** Combine the manifests of the passes of a route-only apply (workspaces first, routes a little later) into the one undo manifest. */
export function mergeManifest(old, next) {
  if (!old || old.move_history !== false || old.source !== next.source) return next
  const seen = new Set((old.created || []).map(c => c.workspace_id))
  const has = r => (old.routes || []).some(o => o.client_profile === r.client_profile && o.workspace_id === r.workspace_id)
  return { ...old, created: [...(old.created || []), ...(next.created || []).filter(c => !seen.has(c.workspace_id))],
    routes: [...(old.routes || []), ...(next.routes || []).filter(r => !has(r))] }
}

/** Plan lines of the route-only mode, in words. */
function routeOnlyLines(p) {
  const out = []
  const inh = p.privacy_inherit || {}
  for (const c of p.create || []) out.push(`Create the workspace ${c.name}, with the same members and privacy as ${p.source_name || 'the source'}.`)
  if (inh.telemetry_mode) out.push(`Privacy copied from ${p.source_name || 'the source'}: ${inh.telemetry_mode} mode, content ${inh.content_mode}. Each workspace gets its own pseudonym key.`)
  const hs = p.history_stays || {}
  out.push(`History stays in ${hs.source_name || 'the source'}: ${(hs.runs || 0).toLocaleString()} run${hs.runs === 1 ? '' : 's'} are not moved or changed.`)
  for (const r of p.routes || []) {
    if (r.action === 'keep') out.push(`New ${r.client_profile} runs keep their existing rule.`)
    else out.push(`New ${r.client_profile} runs will land in ${r.target_name}${r.action === 'write_later' ? `, switched on about ${r.wait_s} seconds after the workspace exists` : ''}.`)
  }
  return out
}

/** Plan lines in words: created workspaces, moves with counts, what stays. */
export function planLines(p) {
  if (!p || !p.ok) return []
  if (p.move_history === false) return routeOnlyLines(p)
  const out = []
  for (const c of p.create || []) out.push(`Create the workspace ${c.name}.`)
  for (const m of p.moves || []) out.push(`Move ${m.runs.toLocaleString()} run${m.runs === 1 ? '' : 's'} to ${m.name}, with their costs, traces, guard events and agents.`)
  for (const l of p.left_in_source || []) out.push(`${l.runs.toLocaleString()} run${l.runs === 1 ? '' : 's'} from ${l.client || 'unknown clients'} stay where they are.`)
  for (const r of p.routes || []) out.push(`New ${r.client_profile} runs will land in ${r.target_name} (unless a rule already exists).`)
  return out
}

/** The table rows of the plan: per table, how many rows are re-pointed. */
export function tableRows(p) {
  const t = (p && p.totals && p.totals.tables) || {}
  return Object.keys(t).sort().map(k => ({ table: k, rows: t[k] }))
}

const KEY = 'cc-split-by-client-manifest'
/** The last apply's manifest, kept in this browser so Undo survives a reload. Never throws (storage can be blocked). */
export function saveManifest(m) { try { window.localStorage.setItem(KEY, JSON.stringify(m)) } catch { /* private window */ } }
export function loadManifest() { try { const v = window.localStorage.getItem(KEY); return v ? JSON.parse(v) : null } catch { return null } }
export function clearManifest() { try { window.localStorage.removeItem(KEY) } catch { /* nothing to clear */ } }
