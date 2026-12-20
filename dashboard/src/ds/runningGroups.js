/* Running now, grouped (pure, no React). One list of the runs active now, tagged and grouped under their ROOT run (the session):
   the rows of GET /api/eta/live (every run with a call in the last hour, each with its estimate) or, when estimates are switched
   off or excluded, the root runs of GET /api/runs/running. A sub-agent shows its agent type and task title under the session it
   belongs to; a main session is labelled "session". Unknown values are the dash; a parent outside the viewer's workspace is
   redacted and never linked. Nothing about an estimate is computed here: the chip comes from ds/eta.js. */

import { agoFrom, costText, callsText, DASH } from './runningNow.js'
import { etaModel } from './eta.js'
import { activityOf } from './runActivity.js'

export { DASH }
export const CAP = 5                 // root sessions shown before "show all"
export const MAX_CHAIN = 64          // the server's delegation depth limit; a longer or looping chain stops there
export const TITLE_MAX = 60
export const REDACTED_TEXT = 'sub-agent of a run outside this workspace'
export const COST_NOTE = 'Cost is an estimate from the price table; the dash means not recorded.'

const isNum = v => typeof v === 'number' && Number.isFinite(v)
const arr = x => (Array.isArray(x) ? x : [])
// eslint-disable-next-line no-control-regex
const CTRL = /[\u0000-\u001f\u007f�]/g

/** Text from the server shown as a label: control characters dropped, spaces collapsed, clipped; '' when nothing is left. */
export function safeText(s, max = TITLE_MAX) {
  if (typeof s !== 'string') return ''
  const t = s.replace(CTRL, ' ').replace(/\s+/g, ' ').trim()
  const chars = [...t]
  return chars.length > max ? chars.slice(0, max - 1).join('') + '…' : t
}

/** A tool name as the server validated it (letters, digits and . _ : -); anything else is not shown. */
export const safeTool = s => (typeof s === 'string' && /^[A-Za-z0-9_.:-]{1,64}$/.test(s) ? s : null)

export const shortId = id => String(id == null ? '' : id).slice(0, 8)

const unixMs = s => (isNum(s) && s > 0 ? s * 1000 : null)

/** An item (one run) from a row of GET /api/eta/live. `tool` is undefined when the server did not say (unknown), null when it
 *  said no tool is in flight. */
export function etaItem(e) {
  const x = e || {}
  const calls = isNum(x.requests) && x.requests > 0 ? x.requests : null
  return {
    id: String(x.run_id), parent: x.parent_run_id ? String(x.parent_run_id) : '',
    parentVisible: x.parent_visible === true ? true : x.parent_visible === false ? false : undefined,
    root: x.root_run_id ? String(x.root_run_id) : '', hiddenKey: x.hidden_root ? String(x.hidden_root) : '',
    hidden: !!x.hidden_root || x.parent_visible === false, depth: 0,
    client: safeText(x.client, 32), agentType: safeText(x.agent_type, 48), title: safeText(x.name),
    model: safeText(x.model, 80), tool: 'tool_in_flight' in x ? safeTool(x.tool_in_flight) : undefined,
    lastMs: unixMs(x.last_activity), startedMs: unixMs(x.started_at), calls, cost: calls && isNum(x.cost_usd) ? x.cost_usd : null,
    activity: typeof x.activity === 'string' ? x.activity : '', eta: x,
  }
}

/** An item from a row of GET /api/runs/running (roots only, no estimate). */
export function rootItem(r) {
  const x = r || {}
  const last = typeof x.last_activity_at === 'string' ? Date.parse(x.last_activity_at) : NaN
  const started = typeof x.started_at === 'string' ? Date.parse(x.started_at) : NaN
  return {
    id: String(x.run_id), parent: '', parentVisible: undefined, root: '', hiddenKey: '', hidden: false, depth: 0, client: safeText(x.client, 32), agentType: '', title: '',
    model: safeText(x.model, 80), tool: safeTool(x.tool_in_flight), lastMs: Number.isFinite(last) ? last : null,
    startedMs: Number.isFinite(started) ? started : null, calls: isNum(x.calls) && x.calls > 0 ? x.calls : null,
    cost: isNum(x.cost_usd) ? x.cost_usd : null, activity: '', eta: null,
  }
}

export const etaItems = live => arr(live && live.runs).filter(e => e && e.run_id && etaModel(e)).map(etaItem)
export const rootItems = d => arr(d && d.runs).filter(r => r && r.run_id).map(rootItem)

/** The selected clients (clientFilter tokens, '' = unknown) applied to items; none selected keeps everything. */
export const filterClients = (items, selected) => {
  const sel = arr(selected)
  return sel.length ? items.filter(i => sel.includes(i.client)) : items
}

/** The root of an item. A row the server redacted, or whose unlisted parent the server did not say is visible, is HIDDEN (never
 *  linked, no id): shared mode treats an absent `parent_visible` as not visible. Otherwise the root the server resolved
 *  (`root_run_id`), else the chain of listed parents. {id, inList, visible, depth}: a root outside the list is a reference to a run
 *  that is not itself listed. */
function rootOf(item, byId) {
  if (item.hidden) return { id: item.hiddenKey || 'unknown', inList: false, visible: false, depth: 1 }
  let cur = item, depth = 0
  for (let i = 0; i < MAX_CHAIN && cur.parent && byId.has(cur.parent); i++) { cur = byId.get(cur.parent); depth += 1 }
  if (cur.parent && !byId.has(cur.parent)) {          // the chain leaves the list
    if (item.root && item.root !== item.id) return { id: item.root, inList: byId.has(item.root), visible: true, depth: depth + (cur.parent === item.root ? 1 : 2) }
    if (cur.parentVisible !== true) return { id: cur.hiddenKey || 'unknown', inList: false, visible: false, depth: depth + 1 }
    return { id: cur.parent, inList: false, visible: true, depth: depth + 1 }
  }
  return { id: cur.id, inList: true, visible: true, depth }
}

const byLast = (a, b) => (b.lastMs ?? -1) - (a.lastMs ?? -1)

/**
 * Groups under root sessions, newest activity first. Each group: { key, root: { id, inList, visible, item, client }, children,
 * lastMs }. A root that is in the list is itself a row (item); one that is not is a reference header (linked when visible, a
 * redacted header when not). A listed run that is a root has no parent; a child of a root in the list sits under it.
 */
export function group(items) {
  const byId = new Map(items.map(i => [i.id, i]))
  const groups = new Map()
  for (const it of items) {
    const r = rootOf(it, byId)
    const key = r.inList || r.visible ? r.id : 'hidden:' + r.id
    it.depth = r.depth
    let g = groups.get(key)
    if (!g) {
      g = { key, root: { id: r.id, inList: r.inList, visible: r.visible, item: r.inList ? byId.get(r.id) : null, client: '' }, children: [], lastMs: null }
      groups.set(key, g)
    }
    if (!(r.inList && it.id === r.id)) g.children.push(it)
    if (!g.root.client && it.client) g.root.client = it.client
    if (it.lastMs != null && (g.lastMs == null || it.lastMs > g.lastMs)) g.lastMs = it.lastMs
  }
  const out = [...groups.values()]
  for (const g of out) {
    g.children.sort(byLast)
    if (g.root.item && g.root.item.client) g.root.client = g.root.item.client
  }
  return out.sort((a, b) => (b.lastMs ?? -1) - (a.lastMs ?? -1))
}

/** Group notes: an estimate that cannot be given because too few runs of its kind finished, said once per client, not as a row. */
export function notes(items) {
  const seen = new Map()
  for (const i of items) {
    const e = i.eta
    if (!e || e.state !== 'not_enough_history' || e.reason === 'past_history') continue
    const n = isNum(e.n) ? e.n : 0, min = isNum(e.min_n) && e.min_n > 0 ? e.min_n : 30
    const key = `${i.client}|${n}|${min}`
    if (!seen.has(key)) seen.set(key, `${i.client || DASH} estimates: not enough history yet (${n} of ${min} finished runs)`)
  }
  return [...seen.values()]
}

const ACTIVITY = { computing: 'computing', maybe_waiting: 'maybe waiting', waiting: 'waiting' }
const ORDER = ['computing', 'in a tool', 'maybe waiting', 'waiting', 'idle', 'no activity']

/** '10 runs active: 4 computing, 2 maybe waiting, 4 idle'; '' when none. With `nowMs` the words are ds/runActivity.js's (idle and
 *  no activity for silent runs, waiting only for an observed wait); without it the estimator's own. */
export function summaryText(items, nowMs) {
  if (!items.length) return ''
  const by = {}
  for (const i of items) {
    const k = nowMs == null ? ACTIVITY[i.activity] : activityOf(i, nowMs).key
    if (k && k !== 'active') by[k] = (by[k] || 0) + 1
  }
  const bits = ORDER.filter(k => by[k]).map(k => `${by[k]} ${k}`)
  return `${items.length} ${items.length === 1 ? 'run' : 'runs'} active${bits.length ? ': ' + bits.join(', ') : ''}`
}

/** 'N top runs, M runs active' */
export const capText = (groups, items) => `${groups.length} top ${groups.length === 1 ? 'run' : 'runs'}, ${items.length} ${items.length === 1 ? 'run' : 'runs'} active`

/** The visible groups: all when expanded, else the first CAP. */
export const visibleGroups = (groups, expanded) => (expanded ? groups : groups.slice(0, CAP))

const runHref = (to, id) => to(`/runs/${encodeURIComponent(id)}`)
const lineageHref = (to, id) => to(`/runs/${encodeURIComponent(id)}?tab=agents`)

/** The label of one run: "<client> · run <short>" for a top run, "sub-agent · <type> · <title>" for a sub-agent. */
export function labelOf(item) {
  if (!item.parent && !item.hidden) return `${item.client || DASH} · run ${shortId(item.id)}`
  return ['sub-agent', item.agentType, item.title].filter(Boolean).join(' · ')
}

/** One row as shown: every figure as text (the dash when unknown), the links and a one-line text for screen readers. */
export function rowModel(item, nowMs, to = p => p) {
  const sub = !!item.parent || item.hidden
  const m = {
    key: item.id, run_id: item.id, short: shortId(item.id), depth: Math.max(1, item.depth || 0), kind: sub ? 'sub-agent' : 'session', href: runHref(to, item.id),
    label: labelOf(item), act: activityOf(item, nowMs), est: item.eta,
    model: item.model || DASH, tool: item.tool,           // tool: a name, null = none in flight, undefined = unknown
    last: item.lastMs == null ? DASH : agoFrom(new Date(item.lastMs).toISOString(), nowMs),
    started: item.startedMs == null ? DASH : agoFrom(new Date(item.startedMs).toISOString(), nowMs),
    calls: callsText(item.calls), cost: costText(item.cost),
  }
  m.activity = m.act.key === 'active' ? (ACTIVITY[item.activity] || '') : m.act.key
  const toolText = m.tool ? `${m.tool} in flight` : m.tool === null ? 'no tool in flight' : 'tool not known'
  m.toolText = toolText
  m.linkName = `Open ${sub ? 'sub-agent' : 'session'} run ${m.short}${sub && item.title ? `: ${item.title}` : ''}`
  m.text = `${m.label} · ${m.short} · ${m.activity || 'active'} · last activity ${m.last} · ${toolText} · ${m.calls} · ${m.cost}`
  return m
}

/** A group header: a linked session (listed or only referenced) or a redacted one. */
export function headerModel(g, nowMs, to = p => p) {
  const n = g.children.length
  if (!g.root.inList && !g.root.visible) {   // nothing of the hidden parent is kept: no id, no link, an opaque key
    let h = 5381
    for (const ch of g.key) h = ((h * 33) ^ ch.charCodeAt(0)) >>> 0
    return { key: `redacted-${h.toString(36)}`, subCount: n, lineage: null, kind: 'redacted', label: REDACTED_TEXT, href: null, row: null, short: '' }
  }
  const base = { key: g.key, subCount: n, lineage: n ? lineageHref(to, g.root.id) : null }
  const label = `${g.root.client || DASH} · run ${shortId(g.root.id)}`
  if (g.root.item) return { ...base, kind: 'session', label, href: runHref(to, g.root.id), short: shortId(g.root.id), row: rowModel(g.root.item, nowMs, to) }
  return { ...base, kind: 'reference', label, href: runHref(to, g.root.id), short: shortId(g.root.id), row: null,
    linkName: `Open session run ${shortId(g.root.id)}` }
}
