// The one map from an entity (run, session, sub-agent, span/tool call, tool, asset, model, rule, alert, incident, finding,
// client, workspace, namespace, agent) to its page. Plan docs/superpowers/plans/2026-11-08-every-page-tells-a-story.md s3.
// Pure: no React. <EntityLink> renders it. A link that cannot be followed (capability excluded, other workspace, redacted)
// comes back with href '' and the reason, so the UI shows plain text with a title, never a dead link.
import { pathExcludedId, excludedText } from './capability.js'
import { topologyUrl, sessionScope } from './scope.js'
import { shortId } from './scopeSearch.js'
// Old run tab ids that were merged into another tab (runsShared RUN_TAB_ALIASES): the link opens the merged tab on that view.
const RUN_TAB_ALIAS_QUERY = { timeline: '?tab=turns&view=events', spans: '?tab=trace&view=spans', topology: '?tab=agents&view=graph' }

export const REDACTED_LABEL = 'redacted (other workspace)'
export const OTHER_WS_REASON = 'In another workspace: open it from that workspace.'

const q = (path, key, id) => `${path}?${key}=${encodeURIComponent(id)}`
const e = encodeURIComponent
// kind -> (id, inWs) -> path without the /w/<ws> prefix. `account: true` paths are org pages and never get the prefix.
const ROUTES = {
  run: { to: (id) => `/runs/${e(id)}`, short: true },
  subagent: { to: (id) => `/runs/${e(id)}`, short: true },
  session: { to: (id) => topologyUrl(sessionScope(id)), short: true },
  span: { to: (id) => `/span/${e(id)}`, short: true },
  toolcall: { to: (id) => `/span/${e(id)}`, short: true },
  tool: { to: (id) => q('/guard/tools', 'tool', id) },
  asset: { to: (id) => `/context-catalog/${e(id)}` },
  namespace: { to: (id) => `/context-catalog/${e(id)}` },
  model: { to: (id) => q('/cost/models', 'model', id) },
  rule: { to: (id) => q('/guard', 'rule', id) },
  alert: { to: (id) => q('/guard/alerts', 'alert', id) },
  incident: { to: (id) => `/incidents/${e(id)}` },
  finding: { to: (id) => q('/', 'finding', id) },
  client: { to: (id) => q('/runs', 'client', id) },
  agent: { to: (id) => q('/cost/agents', 'agent', id) },
  workspace: { to: (id) => `/account/workspaces/${e(id)}`, account: true },
  held: { to: (id) => q('/debug', 'held', id) },  // a held (debug) request: the debugger's queue
  budget: { to: () => '/budget' },  // the workspace budget and policy settings
}
const RUN_SUBPAGES = ['replay', 'provenance']
const RUN_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
export const ENTITY_KINDS = Object.freeze(Object.keys(ROUTES))

/** The page of an entity, without a workspace prefix ('' for an unknown kind or an empty id). */
export function entityRoute(kind, id, { inWs = false } = {}) {
  const r = ROUTES[kind]
  if (!r || id === undefined || id === null || String(id) === '') return ''
  return r.to(String(id), inWs)
}

/**
 * {kind, id, label, href, reason, capability, redacted} for an entity. ctx: currentWs (the /w/<ws> being viewed, '' outside
 * one), excluded (the capability map of ds/capability.js). entity.ws: the entity's own workspace when known.
 */
export function entityLink(entity, { currentWs = '', excluded = null } = {}) {
  const { kind = '', id = '', ws = '', label = '', redacted = false, tab = '', sub = '', run = '' } = entity || {}
  const base = { kind, id: redacted ? '' : String(id || ''), label: '', href: '', reason: '', capability: '', redacted: !!redacted }
  if (redacted) return { ...base, label: REDACTED_LABEL, reason: 'This hop belongs to a workspace you cannot read.' }
  const r = ROUTES[kind]
  const sid = String(id || '')
  base.label = label || (sid ? (r && r.short ? shortId(sid) : sid) : '—')
  if (!r || !sid) return base
  let path = entityRoute(kind, sid, { inWs: !!currentWs })
  // a run (or sub-agent run) can open one of its tabs (?tab=) or one of its own pages (replay, provenance)
  // a span / tool call link can carry its run, so the span page can draw the run path (the span read has no run id)
  if ((kind === 'span' || kind === 'toolcall') && RUN_ID.test(String(run))) path += `?run=${String(run).toLowerCase()}`
  if (kind === 'run' || kind === 'subagent') {
    if (RUN_SUBPAGES.includes(sub)) path += `/${sub}`
    else if (tab && /^[a-z]+$/.test(tab)) path += RUN_TAB_ALIAS_QUERY[tab] || `?tab=${tab}`
  }
  if (!r.account && currentWs && ws && ws !== currentWs) return { ...base, reason: OTHER_WS_REASON }
  const cap = pathExcludedId(path.split('?')[0], excluded || {})
  if (cap) return { ...base, capability: cap, reason: excludedText(excluded, cap) }
  const href = !r.account && currentWs ? `/w/${currentWs}${path === '/' || path.startsWith('/?') ? path.slice(1) : path}` : path
  return { ...base, href }
}

// metric -> the rows page behind an aggregate; scope keys kept in this order.
const LISTS = {
  runs: ['/runs', ['client', 'window', 'origin', 'path', 'ids']],
  incidents: ['/incidents', []],
  anomalies: ['/incidents/feed', []],
  'tool-calls': ['/guard/tools', ['tool']],
  alerts: ['/guard/alerts', []],
  firings: ['/guard', ['rule']],
  approvals: ['/guard/approvals', []],
  changes: ['/settings/audit/changes', []],
}
/** The page listing the rows behind an aggregate tile ('' when there is none yet). */
export function listFor(metric, scope = {}) {
  const l = LISTS[metric]
  if (!l) return ''
  const p = new URLSearchParams()
  for (const k of l[1]) if (scope && scope[k]) p.set(k, String(scope[k]))
  const s = p.toString()
  return s ? `${l[0]}?${s}` : l[0]
}
