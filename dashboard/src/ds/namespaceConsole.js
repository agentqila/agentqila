// Pure helpers for the Namespaces console (Admin > Namespaces). They only reshape what the catalog answers returned
// (tree, node, grants, role assignments); every access decision (effective privilege, can_manage, access) is Rust's.
import { describeEffective, runsLabel } from './adminView.js'
import { CATALOG_LABEL_PLURAL, catalogWord } from './terms.js'

export const MANAGE_NEEDED = 'Needs the manage privilege (admin role)'
export const SYSTEM_NODES = ['ns_default', 'ns_unassigned', 'cat_default', 'cat_legacy']
export const LOCAL_ROLES_NOTE = 'Custom-role assignments exist only in shared mode; in local mode a person\u2019s organization role decides what they reach, and a grant is recorded but does not change it.'
export const SPEND_NOTE = 'Spend is month to date; the catalog does not give a 30-day figure.'

const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`
const assetTotal = s => (s && s.assets ? Object.values(s.assets).reduce((a, b) => a + (Number(b) || 0), 0) : 0)

/** Organization > catalogs > namespaces from the tree answer. `grants` is a {scopeId: count} map (may be empty). */
export function buildTree(nodes, info = {}, grants = {}) {
  const list = Array.isArray(nodes) ? nodes : []
  const decorate = n => ({ ...n, badges: nodeBadges(n, info[n.id], grants[n.id] || 0, list) })
  const catalogs = list.filter(n => n.kind === 'catalog').map(c => ({
    ...decorate(c), children: list.filter(n => n.kind === 'namespace' && n.parent === c.id).map(decorate),
  }))
  const org = list.find(n => n.kind === 'org')
  return { org: org || null, catalogs }
}

/** Badges for one node: [{id, text, tone}]. `info` = {summary, mirror, child_summaries} of the node answer, if loaded. */
export function nodeBadges(node, info, grantCount = 0, nodes = []) {
  const out = []
  if (info && info.mirror) out.push({ id: 'mirror', text: 'Mirror', tone: 'info' })
  else if (node.id === 'cat_default' || node.id === 'ns_default') out.push({ id: 'default', text: 'Default', tone: 'info' })
  if (!info) return out
  const children = nodes.filter(n => n.parent === node.id).length
  const s = info.summary
  if (node.kind === 'namespace' && s) {
    const assets = assetTotal(s)
    if (s.runs) out.push({ id: 'runs', text: runsLabel(s.runs) })
    if (assets) out.push({ id: 'assets', text: plural(assets, 'asset', 'assets') })
    if (grantCount) out.push({ id: 'grants', text: plural(grantCount, 'grant', 'grants') })
    if (!s.runs && !assets && !grantCount) out.push({ id: 'empty', text: 'empty', tone: 'muted' })
  } else if (node.kind === 'catalog') {
    if (s && s.runs) out.push({ id: 'runs', text: runsLabel(s.runs) })
    if (children) out.push({ id: 'namespaces', text: plural(children, 'namespace', 'namespaces') })
    if (grantCount) out.push({ id: 'grants', text: plural(grantCount, 'grant', 'grants') })
    if (!children && !grantCount) out.push({ id: 'empty', text: 'empty', tone: 'muted' })
  }
  return out
}

/** The tree narrowed by a search box: a catalog stays when its name or id matches (with all its namespaces) or when a
 * namespace under it matches (with only the matching ones). Blank query: everything. */
export function filterTree(tree, query) {
  const q = String(query || '').trim().toLowerCase()
  if (!q) return tree
  const hit = n => n.name.toLowerCase().includes(q) || n.id.toLowerCase().includes(q)
  const catalogs = []
  for (const c of tree.catalogs) {
    if (hit(c)) { catalogs.push(c); continue }
    const kids = c.children.filter(hit)
    if (kids.length) catalogs.push({ ...c, children: kids })
  }
  return { ...tree, catalogs }
}

/** "3 catalogs · 7 namespaces" under the search box, or what the search found. */
export function treeCaption(tree, query) {
  const ns = tree.catalogs.reduce((n, c) => n + c.children.length, 0)
  const base = `${plural(tree.catalogs.length, catalogWord(1), catalogWord(2))} · ${plural(ns, 'namespace', 'namespaces')}`
  return String(query || '').trim() ? (tree.catalogs.length ? `Showing ${base}` : 'Nothing matches') : base
}

/** What the delete would meet, from the answers already on the page. `held` = {runs, assets, grants, namespaces}. */
export function heldCounts(node, detail, grantCount, childNodes = 0) {
  const s = detail && detail.summary
  return {
    runs: node.kind === 'namespace' && s ? Number(s.runs) || 0 : 0,
    assets: node.kind === 'namespace' ? assetTotal(s) : 0,
    grants: grantCount || 0,
    namespaces: node.kind === 'catalog' ? childNodes : 0,
  }
}

export function heldLine(held) {
  const parts = []
  if (held.namespaces) parts.push(plural(held.namespaces, 'namespace', 'namespaces'))
  if (held.runs) parts.push(plural(held.runs, 'run', 'runs'))
  if (held.assets) parts.push(plural(held.assets, 'asset', 'assets'))
  if (held.grants) parts.push(plural(held.grants, 'grant', 'grants'))
  return parts.join(', ')
}

/** Why a delete is not offered now, or '' when it is. First reason wins; the server checks all of it again. */
export function deleteBlock(node, { canManage, held, mirror }) {
  if (!canManage) return MANAGE_NEEDED
  if (SYSTEM_NODES.includes(node.id)) return 'This is a built-in node; every run needs a home, so it cannot be deleted'
  if (mirror) return 'A connector owns this node; delete the connector instead'
  const line = heldLine(held)
  return line ? `Not empty: it holds ${line}. Move or remove them first` : ''
}

/** The typed name must equal the node's name exactly (the server compares the same way). */
export const confirmMatches = (node, typed) => typeof typed === 'string' && typed === node.name

/** One line for a failed delete from the server's answer `{error, counts}` (HTTP status as `status`). */
export function deleteFailure(status, body) {
  const e = (body && body.error) || ''
  if (e === 'not_empty') {
    const c = (body && body.counts) || {}
    const line = heldLine({ runs: c.runs || 0, assets: c.assets || 0, grants: c.grants || 0, namespaces: c.child_namespaces || 0 })
    const bind = c.bindings ? `${line ? ', ' : ''}${plural(c.bindings, 'binding', 'bindings')}` : ''
    return `Not deleted: it still holds ${line}${bind}`
  }
  if (e === 'system_node') return 'Not deleted: built-in nodes cannot be deleted'
  if (e === 'confirm_mismatch') return 'Not deleted: the name typed does not match'
  if (e === 'connector_owned') return 'Not deleted: a connector owns this node'
  if (status === 403) return `Not deleted: ${MANAGE_NEEDED.toLowerCase()}`
  if (status === 404) return 'Not deleted: it no longer exists'
  return `Not deleted: ${e || `HTTP ${status}`}`
}

/** Create-form checks: the name (1-128 printable chars, as the server) and, for a namespace, a parent catalog. */
export function createError(kind, name, catalogId) {
  const n = String(name || '').trim()
  if (!n) return 'Give it a name'
  if (n.length > 128) return 'A name is at most 128 characters'
  if (kind === 'namespace' && !catalogId) return `Choose the ${catalogWord(1)} it goes in`
  return ''
}

/** Rename needs a different, non-empty name. */
export const renameError = (node, name) => {
  const n = String(name || '').trim()
  if (!n) return 'Give it a name'
  return n === node.name ? 'That is already its name' : ''
}

const LEVEL_ORDER = ['manage', 'content', 'read', 'browse']
const LEVEL_TEXT = { browse: 'Browse', read: 'Read', content: 'Read content', manage: 'Manage' }
export const levelLabel = p => LEVEL_TEXT[p] || String(p || '')

/** Who has access, one row per grant on the node or an ancestor, then per custom-role assignment on one of them.
 * `grants` = GET /api/catalog/nodes/{id}/grants rows; `assignments` = role-assignments rows or null (not available). */
export function accessRows(grants, assignments, pathIds = []) {
  const rows = (grants || []).map(g => ({
    key: `g:${g.principal}|${g.scope}`, who: g.principal, kind: g.principal_kind || 'user', level: levelLabel(g.privilege),
    rank: LEVEL_ORDER.indexOf(g.privilege), source: g.inherited ? `Inherited from ${g.scope_name || g.scope}` : 'Set here',
    inherited: !!g.inherited, via: 'grant', by: g.granted_by || '',
    principal: g.principal, scope: g.scope, scope_name: g.scope_name || g.scope, privilege: g.privilege, revocable: !g.inherited,
  }))
  const inPath = new Set(pathIds)
  for (const a of assignments || []) {
    if (!inPath.has(a.node_id)) continue
    rows.push({
      key: `r:${a.id}`, who: a.principal_name || a.principal_id, kind: a.principal_kind || 'user', level: a.role_name,
      rank: 9, source: a.node_id === pathIds[pathIds.length - 1] ? 'Set here' : `Inherited from ${a.node_name || a.node_id}`,
      inherited: a.node_id !== pathIds[pathIds.length - 1], via: 'custom role', by: a.assigned_by || '', revocable: false,
    })
  }
  return rows.sort((x, y) => Number(x.inherited) - Number(y.inherited) || x.rank - y.rank || x.who.localeCompare(y.who))
}

/** What the signed-in person can do here, in words: Rust's `effective` and `access` answers of the node response. */
export function myAccessLine(detail, nameOf = id => id) {
  if (!detail) return ''
  const text = describeEffective(detail.effective, nameOf)
  const a = detail.access
  return a && a.reason && !a.allowed ? `${text} (${a.reason})` : text
}

/** The access tab is told why the grant list is not shown, or '' when it is. */
export function accessGate(canManage, grantsError) {
  if (!canManage) return `Grants are listed for people who can manage this node. ${MANAGE_NEEDED}`
  return grantsError ? `Grants not loaded: ${grantsError}` : ''
}

const when = iso => (iso ? String(iso).slice(0, 10) : '')

/** Overview facts as label/value pairs. */
export function overviewFacts(node, detail, grantCount) {
  const path = (detail && detail.path ? detail.path : []).map(p => p.name).join(' / ')
  const s = detail && detail.summary
  const facts = [['Path', path || node.name], ['ID', node.id], ['Kind', node.kind]]
  const created = detail && detail.created
  facts.push(['Created', created ? `${created.by} on ${when(created.at)}` : 'Not recorded'])
  if (node.kind === 'namespace' && s) {
    facts.push(['Runs', String(s.runs ?? 0)], ['Assets', String(assetTotal(s))])
    facts.push(['Spend this month', Number.isFinite(s.month_usd) ? `$${s.month_usd.toFixed(2)}` : 'Not available'])
    if (Number.isFinite(s.budget_usd)) facts.push(['Monthly budget', `$${s.budget_usd.toFixed(2)}`])
  } else if (node.kind === 'catalog' && s) {
    facts.push(['Namespaces', String(s.namespaces ?? 0)], ['Runs', String(s.runs ?? 0)],
      ['Spend this month', Number.isFinite(s.month_usd) ? `$${s.month_usd.toFixed(2)}` : 'Not available'])
  }
  facts.push(['Grants on this node', String(grantCount || 0)])
  return facts
}

/** The can-manage line of the Overview: Rust's answer, and when it is no, what the person can do instead. */
export function manageLine(detail, nameOf = id => id) {
  if (!detail) return ''
  return detail.can_manage ? 'You can manage this node.' : `You cannot manage this node (${MANAGE_NEEDED}). ${myAccessLine(detail, nameOf)}`
}

/** Assets table rows: type, name, owner (who registered it), description. */
export function assetRows(assets) {
  return (assets || []).map(a => ({ id: a.id, type: a.kind, name: a.name, owner: a.owner || a.created_by || '', description: a.description || '' }))
}

// ---- the redesigned page: initial pick, tree rows, kind filter, the "How this fits" counts ---------------------------

export const FIT_LOCAL_NOTE = 'Local mode: one organization and one workspace (ws_default); departments appear in shared mode.'
export const KIND_FILTERS = [['', 'All kinds'], ['catalog', CATALOG_LABEL_PLURAL], ['namespace', 'Namespaces'], ['empty', 'Empty only']]

/** The node to open first: the namespace with the most runs; with no runs anywhere the first catalog (then namespace). */
export function pickInitialNode(nodes, info = {}) {
  const list = Array.isArray(nodes) ? nodes : []
  const runs = n => Number(info && info[n.id] && info[n.id].summary && info[n.id].summary.runs) || 0
  let best = null
  for (const n of list.filter(x => x.kind === 'namespace')) if (runs(n) > 0 && (!best || runs(n) > runs(best))) best = n
  if (best) return best.id
  const first = list.find(n => n.kind === 'catalog') || list.find(n => n.kind === 'namespace')
  return first ? first.id : ''
}

const isEmpty = n => n.badges.some(b => b.id === 'empty')

/** The tree narrowed by the kinds select: '' all, 'catalog' (no namespace rows), 'namespace', 'empty' (empty nodes only). */
export function filterByKind(tree, kind) {
  if (!kind) return tree
  if (kind === 'catalog') return { ...tree, catalogs: tree.catalogs.map(c => ({ ...c, children: [] })) }
  if (kind === 'namespace') return { ...tree, catalogs: tree.catalogs.filter(c => c.children.length) }
  const catalogs = []
  for (const c of tree.catalogs) {
    const kids = c.children.filter(isEmpty)
    if (isEmpty(c) || kids.length) catalogs.push({ ...c, children: kids })
  }
  return { ...tree, catalogs }
}

/** Flat rows for the shared TreeView: {id, name, kind, depth, hasChildren, expanded, badges}. A query shows every row open. */
export function treeRows(tree, { expanded = new Set(), query = '' } = {}) {
  const q = String(query || '').trim()
  const rows = []
  for (const c of tree.catalogs) {
    const open = q ? c.children.length > 0 : expanded.has(c.id)
    rows.push({ id: c.id, name: c.name, kind: 'catalog', depth: 0, hasChildren: c.children.length > 0, expanded: open, badges: c.badges })
    if (open) for (const n of c.children) rows.push({ id: n.id, name: n.name, kind: 'namespace', depth: 1, hasChildren: false, expanded: false, badges: n.badges })
  }
  return rows
}

/** This install's counts for the "How this fits" diagram; assets is null until the node answers are in. */
export function fitCounts(nodes, info = {}) {
  const list = Array.isArray(nodes) ? nodes : []
  const ns = list.filter(n => n.kind === 'namespace')
  const known = ns.filter(n => info && info[n.id] && info[n.id].summary)
  return {
    catalogs: list.filter(n => n.kind === 'catalog').length, namespaces: ns.length,
    assets: ns.length && known.length === ns.length ? known.reduce((a, n) => a + assetTotal(info[n.id].summary), 0) : (ns.length ? null : 0),
  }
}

// ---- the Runs tab: the schema's root runs (GET /api/runs?namespace=) ------------------------------------------------

export const RUNS_PAGE = 25
/** The list call for one schema. `since` is the epoch: the tree's count has no time window, so the table has none. */
export const runsPath = (nodeId, offset = 0) =>
  `/api/runs?namespace=${encodeURIComponent(nodeId)}&paginate=true&limit=${RUNS_PAGE}&offset=${offset}&sort=recent&since=${encodeURIComponent('1970-01-01T00:00:00Z')}`

const tokenText = n => {
  const v = Number(n) || 0
  if (v >= 1e6) return `${(v / 1e6).toFixed(1)}M`
  if (v >= 1e3) return `${(v / 1e3).toFixed(1).replace(/\.0$/, '')}k`
  return String(v)
}

/** Table rows of /api/runs rows: started, run id, status, agent and model, cost (the family's lifetime cost), tokens. */
export function runRows(runs) {
  return (Array.isArray(runs) ? runs : []).map(r => {
    const cost = Number.isFinite(r.total_cost_usd) ? r.total_cost_usd : r.cost_usd
    const tokens = (Number(r.input_tokens) || 0) + (Number(r.cache_read_tokens) || 0) + (Number(r.cache_write_tokens) || 0) + (Number(r.output_tokens) || 0)
    const errs = Number(r.errors) || 0
    const status = r.active ? 'Active' : `Ended${errs ? `, ${plural(errs, 'error', 'errors')}` : ''}`
    return {
      id: r.run_id, short: String(r.run_id || '').slice(0, 8), started: r.started_at || '', title: r.title || '',
      who: [r.agent_name, r.model].filter(Boolean).join(' \u00b7 '), status,
      cost: Number.isFinite(cost) ? `$${cost.toFixed(2)}` : '\u2014', tokens: tokenText(tokens),
      tokenTitle: `in ${tokenText(r.input_tokens)} \u00b7 cache read ${tokenText(r.cache_read_tokens)} \u00b7 cache write ${tokenText(r.cache_write_tokens)} \u00b7 out ${tokenText(r.output_tokens)}`,
    }
  })
}

/** Append a page of the answer to the rows so far (a run is never listed twice). -> {runs, hasMore, next}. */
export function mergeRuns(prev, answer) {
  const seen = new Set((prev || []).map(r => r.run_id))
  const fresh = ((answer && answer.runs) || []).filter(r => !seen.has(r.run_id))
  const pg = (answer && answer.pagination) || {}
  return { runs: [...(prev || []), ...fresh], hasMore: !!pg.has_more, next: Number.isFinite(pg.next_offset) ? pg.next_offset : null }
}

/** The empty table's line: honest about a count that is higher than the list (runs still open are not listed yet). */
export function runsEmptyLine(count, name) {
  return count > 0
    ? `${plural(count, 'run is', 'runs are')} counted for ${name} but not in the list yet (a run that is still open may not be listed yet).`
    : `No runs are assigned to ${name} yet. Move runs here below, or assign them when they start.`
}

// ---- People with access (GET /api/catalog/nodes/{id}/people) and the Details card ----------------------------------

export const PEOPLE_LEVELS = [['', 'Any level'], ['manage', 'Manage'], ['content', 'Read content'], ['read', 'Read'], ['browse', 'Browse'], ['none', 'No access']]
const PEOPLE_LEVEL_TEXT = { ...LEVEL_TEXT, none: 'No access', custom: 'Custom role' }
const ROW_KINDS = { user: 'person', person: 'person', group: 'group', application: 'application', app: 'application', service_principal: 'application', agent: 'application' }
const grantText = g => `${g.inherited ? g.source : 'Granted here'}: ${g.level}`

/** One table of everyone who reaches the node. `people` = the people answer's rows (null when it did not load); `grants` and
 * `assignments` are the explicit rows (accessRows). A person gets the level and source Rust answered, the grants set here
 * attached (revocable) and any custom roles; a grantee the answer does not list still gets a row. Without `people` the rows
 * are the explicit grants and role assignments, grouped by who. */
export function peopleRows(people, grants, assignments, pathIds = []) {
  const explicit = accessRows(grants, assignments, pathIds)
  const byWho = new Map()
  for (const r of explicit) byWho.set(r.who, [...(byWho.get(r.who) || []), r])
  const listed = new Set()
  const rows = (people || []).map(p => {
    listed.add(p.principal)
    listed.add(p.name)
    const mine = (byWho.get(p.principal) || []).filter(r => r.via === 'grant')
    return {
      key: `p:${p.principal}`, principal: p.principal, who: p.name || p.principal, kind: ROW_KINDS[p.kind] || p.kind, role: p.role || '',
      levelKey: p.level, level: PEOPLE_LEVEL_TEXT[p.level] || String(p.level || ''), source: p.source || '', capped: !!p.capped,
      also: [...(p.also || []), ...mine.filter(r => !r.inherited).map(grantText)],
      active: p.active !== false, status: p.active === false ? 'Disabled' : 'Active', revocable: mine.filter(r => r.revocable),
    }
  })
  for (const [who, list] of byWho) {
    if (listed.has(who)) continue
    const [best, ...rest] = list
    const role = best.via !== 'grant'
    rows.push({
      key: `x:${who}`, principal: who, who, kind: ROW_KINDS[best.kind] || best.kind, role: '', levelKey: role ? 'custom' : best.privilege,
      level: role ? 'Custom role' : best.level,
      source: role ? `Custom role ${best.level}${best.inherited ? ` (${best.source})` : ''}` : (best.inherited ? best.source : 'Granted here'),
      capped: false, also: rest.map(r => (r.via === 'grant' ? grantText(r) : `Custom role ${r.level}`)), active: true, status: 'Active',
      revocable: list.filter(r => r.via === 'grant' && r.revocable),
    })
  }
  return rows
}

/** The search box and the level select over the people rows. */
export function filterPeople(rows, { query = '', level = '' } = {}) {
  const q = String(query || '').trim().toLowerCase()
  return (rows || []).filter(r => (!level || r.levelKey === level)
    && (!q || [r.who, r.principal, r.role, r.kind, r.source, r.level, ...r.also].some(v => String(v || '').toLowerCase().includes(q))))
}

/** The sentence above the table when nothing was granted explicitly, or '' when there are grants. */
export function peopleEmptyLine(grantCount, peopleCount) {
  if (grantCount) return ''
  return peopleCount ? 'No explicit grants yet. People below reach this namespace through their organization role.' : 'Nobody can reach this node yet.'
}

/** "5 people, groups and applications", "Showing 2 of 5", or the cap notice. */
export function peopleCaption(shown, total, truncated) {
  if (truncated) return `The first ${total} are listed; narrow the search to find others`
  return shown === total ? `${total} people, groups and applications` : `Showing ${shown} of ${total}`
}

const pad = n => String(n).padStart(2, '0')
/** '2026-10-01 14:02 UTC' from an ISO time; '' when there is none. */
export function whenAbs(iso) {
  const t = Date.parse(iso)
  if (!iso || Number.isNaN(t)) return ''
  const d = new Date(t)
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`
}

/** 'today', 'yesterday', '8 days ago', '1 month ago', '1 year ago' (UTC calendar days); '' for no or a future time. */
export function whenRel(iso, now = Date.now()) {
  const t = Date.parse(iso)
  if (!iso || Number.isNaN(t)) return ''
  const days = Math.floor(now / 864e5) - Math.floor(t / 864e5)
  if (days < 0) return ''
  if (days === 0) return 'today'
  if (days === 1) return 'yesterday'
  if (days < 30) return `${days} days ago`
  if (days < 365) return `${plural(Math.floor(days / 30), 'month', 'months')} ago`
  return `${plural(Math.floor(days / 365), 'year', 'years')} ago`
}

const SYSTEM_CREATORS = ['system', 'setup']
/** {who, at, line} of a node's `created` answer; the system's rows read 'Created by the system at setup'. */
export function createdBy(created) {
  if (!created) return { who: '', at: '', line: 'Creation not recorded' }
  const system = SYSTEM_CREATORS.includes(created.by)
  return { who: system ? 'the system at setup' : created.by, at: created.at || '', line: system ? 'Created by the system at setup' : `Created by ${created.by}`, system }
}

const money = v => `$${v.toFixed(2)}`
const cap = s => s.replace(/^./, c => c.toUpperCase())

export const HISTORY_NONE = 'No changes recorded since auditing began'
export const HISTORY_SHOWN = 5
export const HISTORY_FETCH = 50

/** Recent changes from GET /api/catalog/nodes/{id}/history (newest first): {rows: [{key, who, what, abs, rel}], hidden, empty}.
 * `shown` rows are listed; `hidden` more wait behind Show more; `empty` is the honest line when nothing is recorded. */
export function historyRows(history, { now = Date.now(), shown = HISTORY_SHOWN } = {}) {
  const all = Array.isArray(history) ? history : []
  if (!all.length) return { rows: [], hidden: 0, empty: HISTORY_NONE }
  const rows = all.slice(0, shown).map((h, i) => ({ key: String(i), who: h.actor || 'unknown', what: h.summary || h.action || '', abs: whenAbs(h.at), rel: whenRel(h.at, now) }))
  return { rows, hidden: all.length - rows.length, empty: '' }
}

/** The Details card, as [{key, label, value, copy?, link?}]. `counts` = {grants, people, children, now}. The Last changed row
 * reads the audit-backed `last_change` (absent from an older server: no row; null: none recorded). */
export function detailsFacts(node, detail, { grants = 0, people = null, children = 0, now = Date.now() } = {}) {
  const d = detail || {}
  const s = d.summary
  const isNs = node.kind === 'namespace'
  const f = [{ key: 'name', label: 'Name', value: node.name }, { key: 'id', label: 'ID', value: node.id, copy: node.id },
    { key: 'kind', label: 'Kind', value: cap(node.kind === 'catalog' ? catalogWord(1) : node.kind) }]
  if (isNs) {
    const home = (d.path || []).find(p => p.id === node.parent)
    f.push({ key: 'collection', label: cap(catalogWord(1)), value: home ? home.name : node.parent, link: { id: node.parent, name: home ? home.name : node.parent } })
  }
  f.push({ key: 'path', label: 'Path', value: (d.path || []).map(p => p.name).join(' / ') || node.name })
  if (d.created) {
    const c = createdBy(d.created)
    const rel = whenRel(c.at, now)
    f.push({ key: 'created', label: 'Created by', value: `${c.who} · ${whenAbs(c.at)}${rel ? ` (${rel})` : ''}` })
  } else f.push({ key: 'created', label: 'Created by', value: 'Not recorded' })
  if (d.last_change !== undefined) {
    const lc = d.last_change
    const rel = lc ? whenRel(lc.at, now) : ''
    f.push({ key: 'changed', label: 'Last changed', value: lc ? `${lc.actor} · ${whenAbs(lc.at)}${rel ? ` (${rel})` : ''}` : HISTORY_NONE })
  }
  const m = d.mirror
  if (m) f.push({ key: 'mirror', label: 'Connector', value: [m.owner && `Owner ${m.owner}`, m.source_full_name || (m.status && `Connector ${m.status}`)].filter(Boolean).join(' · ') || 'Mirrored from a connector' })
  if (node.id === 'cat_default' || node.id === 'ns_default') f.push({ key: 'default', label: 'Default', value: 'Yes, the built-in default' })
  if (isNs && s) {
    f.push({ key: 'runs', label: 'Runs', value: String(s.runs ?? 0) }, { key: 'assets', label: 'Assets', value: String(assetTotal(s)) })
  } else if (node.kind === 'catalog') {
    f.push({ key: 'namespaces', label: 'Namespaces', value: String((s && s.namespaces) ?? children) })
    if (s) f.push({ key: 'runs', label: 'Runs', value: String(s.runs ?? 0) })
  }
  if (people !== null && people !== undefined) f.push({ key: 'people', label: 'People with access', value: String(people) })
  f.push({ key: 'grants', label: 'Explicit grants', value: String(grants || 0) })
  if (s && Number.isFinite(s.month_usd)) {
    f.push({ key: 'spend', label: 'Spend this month', value: Number.isFinite(s.budget_usd) ? `${money(s.month_usd)} of a ${money(s.budget_usd)} budget` : money(s.month_usd) })
  }
  return f
}

/** The compact strip under the header and at the top of the Overview: [{key, text, title}]. `people` = access row count or null. */
export function headerStrip(node, detail, { people = null, now = Date.now() } = {}) {
  const d = detail || {}
  const s = d.summary
  const chips = []
  const c = createdBy(d.created)
  const rel = d.created && !c.system ? whenRel(c.at, now) : ''
  chips.push({ key: 'created', text: c.line + (rel ? `, ${rel}` : ''), title: d.created ? whenAbs(c.at) : '' })
  if (node.kind === 'namespace') {
    const home = (d.path || []).find(p => p.id === node.parent)
    if (home) chips.push({ key: 'collection', text: `In ${home.name}`, title: '' })
  }
  if (people !== null && people !== undefined) chips.push({ key: 'people', text: plural(people, 'person with access', 'people with access'), title: '' })
  if (s) {
    if (node.kind === 'namespace') chips.push({ key: 'runs', text: runsLabel(s.runs || 0), title: '' }, { key: 'assets', text: plural(assetTotal(s), 'asset', 'assets'), title: '' })
    else chips.push({ key: 'namespaces', text: plural(s.namespaces || 0, 'namespace', 'namespaces'), title: '' }, { key: 'runs', text: runsLabel(s.runs || 0), title: '' })
    if (Number.isFinite(s.month_usd)) chips.push({ key: 'spend', text: `${money(s.month_usd)} this month`, title: '' })
  }
  return chips
}
