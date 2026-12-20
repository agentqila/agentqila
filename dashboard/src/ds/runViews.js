// The views of ONE run and where each is opened from (owner feedback on the Runs hub "Other views": the pages are good, the entry
// points must be contextual). Pure, no React. The run page (/runs/:runId) already mounts the existing page bodies as tabs
// (?tab=trace, agents, context, lineage; the topology is ?tab=agents&view=graph), so a view here is a named, question-first entry to a tab of THAT run, plus the
// classic version of the page it came from. Nothing is invented: a view that needs a capability the policy excludes is omitted
// (the same rule as ds/pageTabs.js), and a classic link says when the classic page cannot take this run.
//
// Rulings (what - why - cost if wrong):
// 1. The Views strip is a row of links (aria-current), not a second tablist - the run page's tab bar stays the page's one tablist, so
//    there is one tab order and one aria-controls target; cost if wrong: arrow-key navigation inside the strip is not offered (Tab works).
// 2. "Agents and handoffs" is ONE view: the run page has one tab for both, and there is no Plan view in the product, so none is invented;
//    cost: two names in the brief map to one entry.
// 3. Views open the run's own tabs (the run is already chosen) instead of the old routes: /trace, /agent-run, /handoffs and
//    /context-analytics only redirect (to the run's tab, or the Runs list when no run is named), so linking them would lose the run.
// 4. Runs > Traces is the Traces page mounted in place (self-contained, mounted only when open, no run parameter); Explore holds the
//    rest as question cards that open the newest run's view; "Other views" (/runs/other) redirects to Explore with query and hash.
// 5. Gates: traces = ui:runs + ui:traces, explore = ui:runs (the old tab's id); cost if wrong: excluding ui:traces hides only the tab and card.
import { isExcluded } from './capability.js'

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const isUuid = (v) => typeof v === 'string' && UUID.test(v)

/** The views, in order. `tab` is the run page tab that shows the view (overview is the bare run URL); `capability` the ui ids that own it. */
export const RUN_VIEWS = [
  { id: 'overview', label: 'Overview', tab: 'overview', capability: ['ui:runs'], question: 'How did this run go, on one page?' },
  { id: 'agents', label: 'Agents and handoffs', tab: 'agents', capability: ['ui:runs'], question: 'Which agents ran in this run, what did they pass to each other, and how are the agents, tools and models connected?' },
  { id: 'trace', label: 'Execution trace', tab: 'trace', capability: ['ui:runs'], question: 'In what order did the requests, calls and spans of this run execute, and what did each cost?' },
  { id: 'context', label: 'Context', tab: 'context', capability: ['ui:runs'], question: 'What fills the context window of this run?' },
  { id: 'topology', label: 'Topology', tab: 'agents', view: 'graph', capability: ['ui:topology'], question: 'How are the agents, tools and models of this run connected?' },
  { id: 'lineage', label: 'Lineage', tab: 'lineage', capability: ['ui:lineage'], question: 'Where did the data in this run come from, and what reached the model?' },
]

/** The address of a run's view (a bare run URL for the overview). `ws` maps a path into a workspace (identity in local mode). */
export function runViewHref(runId, view, ws = (p) => p, keep = {}) {
  const v = RUN_VIEWS.find((x) => x.id === view)
  const base = ws(`/runs/${encodeURIComponent(String(runId || ''))}`)
  const q = new URLSearchParams()
  if (v && v.tab !== 'overview') q.set('tab', v.tab)
  if (v && v.view) q.set('view', v.view) // the topology is the Graph view of the Agents tab
  for (const [k, val] of Object.entries(carried(keep))) q.set(k, val)
  const s = q.toString()
  return s ? `${base}?${s}` : base
}

/** The query parameters of a run page that name something INSIDE the run (`request`: the open request, `span`: a legacy run span), kept
 *  when moving between views or tabs; only a well-formed id is kept, anything else is dropped. `params` is a URLSearchParams or an object. */
export function carried(params) {
  const get = (k) => (params && typeof params.get === 'function' ? params.get(k) : params && params[k]) || ''
  const out = {}
  for (const k of ['request', 'span']) { const v = String(get(k)); if (isUuid(v)) out[k] = v.toLowerCase() }
  return out
}

/** The view a run page tab belongs to, or '' (Timeline, Turns, Health and the other tabs are not in the strip). */
export const activeViewId = (tab, view = '') => (RUN_VIEWS.find((v) => v.tab === tab && (v.view ? v.view === view : view !== 'graph' || tab !== 'agents')) || {}).id || ''

/**
 * The strip: [{id, label, question, href, current}] for a run. Views whose capability is excluded are left out; an invalid
 * run id gives none (there is no run to open a view of). `excluded` is capability.js's excludedMap.
 */
export function runViewList({ runId, tab = 'overview', view = '', excluded = {}, ws, keep = {} } = {}) {
  if (!isUuid(runId)) return []
  const active = activeViewId(tab, view)
  return RUN_VIEWS.filter((v) => !v.capability.some((id) => isExcluded(excluded, id)))
    .map((v) => ({ id: v.id, label: v.label, question: v.question, href: runViewHref(runId, v.id, ws, keep), current: v.id === active }))
}

/**
 * The classic versions of a view: [{label, to, note}]. A classic page that cannot take this run says so in `note` (never a
 * silent link to a page showing something else). `classicSpanId` is the run's first legacy run span (the run detail's
 * classic_span_id), `requestId` the request open in the trace.
 */
export function classicLinks(view, { runId, classicSpanId = '', requestId = '' } = {}) {
  if (view === 'agents') {
    return [
      { label: 'Classic Agent runs', to: isUuid(classicSpanId) ? `/classic/agent-run?span=${classicSpanId.toLowerCase()}` : '/classic/agent-run',
        note: isUuid(classicSpanId) ? '' : 'This run has no legacy run span, so the classic page opens on its own list.' },
      { label: 'Classic Handoffs', to: '/classic/handoffs', note: 'Lists sessions, not this run.' },
    ]
  }
  if (view === 'trace') {
    return [{ label: 'Classic Execution Trace', to: isUuid(requestId) ? `/classic/trace?request=${requestId.toLowerCase()}` : '/classic/trace',
      note: isUuid(requestId) ? '' : 'Shows the recent window, not this run; open a request in the trace to carry it over.' }]
  }
  if (view === 'context' && isUuid(runId)) {
    return [{ label: 'Classic Context analytics', to: `/classic/context-analytics?run=${String(runId).toLowerCase()}`, note: '' }]
  }
  return []
}

/** The cards of Runs > Explore: a question each, and the view of a run (or the page) that answers it. */
export const EXPLORE_CARDS = [
  { id: 'traces', label: 'Traces', question: 'Which single call was slow or failing, and what was said in it?',
    detail: 'Call waterfall, call detail and conversation replay, for the recent calls of all runs.', tab: 'traces', capability: ['ui:runs', 'ui:traces'] },
  { id: 'trace', label: 'Execution trace', question: 'In what order did one run execute?',
    detail: 'The requests, agents and tools of a run as a trace.', view: 'trace', capability: ['ui:runs'] },
  { id: 'agents', label: 'Agents and handoffs', question: 'Which agents ran, and what did they pass to each other?',
    detail: 'The agents of a run, what each did, and the handoffs between them.', view: 'agents', capability: ['ui:runs'] },
  { id: 'context', label: 'Context', question: 'What fills the context window?',
    detail: 'Context per request, compactions, duplicates and cache for a run.', view: 'context', capability: ['ui:runs'] },
]

/** The cards a policy leaves (a card whose capability id is excluded is omitted, like a tab). */
export const exploreCardList = (excluded = {}) => EXPLORE_CARDS.filter((c) => !c.capability.some((id) => isExcluded(excluded, id)))

/**
 * What a card does: {href, label, reason}. `latest` is {state: 'loading'|'ok'|'empty'|'error', runId}. A card that needs a run
 * is disabled with the reason when there is none; Traces needs none. `ws` maps a path into a workspace.
 */
export function exploreAction(card, latest, ws = (p) => p) {
  if (card.tab) return { href: ws(`/runs/${card.tab}`), label: `Open ${card.label}`, reason: '' }
  const s = (latest && latest.state) || 'loading'
  if (s === 'ok' && isUuid(latest.runId)) return { href: runViewHref(latest.runId, card.view, ws), label: 'Open for the latest run', reason: '' }
  const reason = s === 'loading' ? 'Reading the latest run.'
    : s === 'empty' ? 'No run was recorded in the last 24 hours, so there is nothing to open.'
      : 'The latest run could not be read.'
  return { href: '', label: 'Open for the latest run', reason }
}

/** The newest ROOT run (no parent) of a runs list (newest first) as {state, runId}: loading, ok, empty (a readable list with no root run) or error. */
export function latestRunState(d, loading = false, failed = false) {
  if (failed) return { state: 'error', runId: '' }
  if (loading && !d) return { state: 'loading', runId: '' }
  if (!d || typeof d !== 'object' || !Array.isArray(d.runs)) return { state: 'error', runId: '' }
  const r = d.runs.find((x) => x && isUuid(x.run_id) && !x.parent_run_id)
  return r ? { state: 'ok', runId: r.run_id } : { state: 'empty', runId: '' }
}

/** Where the earlier "Other views" tab address goes: `base` is the Runs hub URL (workspace prefix included). '' when the path is not it.
 *  Query and hash are kept. */
export function otherViewsTarget(pathname, search = '', hash = '', base = '/runs') {
  const b = String(base).replace(/\/+$/, '')
  if (String(pathname || '').replace(/\/+$/, '') !== `${b}/other`) return ''
  return `${b}/explore${search && search !== '?' ? search : ''}${hash && hash !== '#' ? hash : ''}`
}

/** The classic pages, linked from Explore so they stay discoverable from the hub. */
export const CLASSIC_PAGES = [
  { to: '/classic/agent-run', label: 'Agent runs' },
  { to: '/classic/handoffs', label: 'Handoffs' },
  { to: '/classic/trace', label: 'Execution Trace' },
  { to: '/classic/context-analytics', label: 'Context analytics' },
]
