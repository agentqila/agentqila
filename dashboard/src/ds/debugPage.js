// Global Debug page helpers (route /debug): held requests grouped by run, breakpoints grouped by scope, the page state
// from the two proxy answers, and its Needs-attention items. Pure. The proxy decides everything; nothing here guesses.
import { heldRow } from './debug.js'

const isNum = x => typeof x === 'number' && Number.isFinite(x)
const short = id => String(id || '').slice(0, 8)
export const NO_RUN = '(no run)'

/** Page state from the HTTP status of the held-requests read and whether it has answered yet:
    'loading' | 'off' (404: debug mode not enabled) | 'denied' (401/403: not allowed for this user) | 'unavailable' | 'ok'.
    401 is a local answer here and never a sign-out. */
export function debugPageState(status, loaded) {
  if (!loaded) return 'loading'
  if (status === 404) return 'off'
  if (status === 401 || status === 403) return 'denied'
  if (typeof status === 'number' && status >= 200 && status < 300) return 'ok'
  return 'unavailable'
}

export const STATE_TEXT = {
  off: 'Debug mode is off. The proxy only holds requests while an organisation admin has switched debug mode on (Debug setup) or CC_PROXY_DEBUG=1 is set.',
  denied: 'You are not allowed to use Debug. Holding and resuming requests needs manage on the run\'s schema; breakpoints that cover every run need manage on the organization. Ask an org admin.',
  unavailable: 'Debug is unavailable right now: the proxy did not answer.',
}

/** Held requests grouped by run, the run held longest first: [{run_id, label, count, oldest_s, est_cost_usd, items:[heldRow + raw]}]. */
export function groupHeld(paused) {
  const by = new Map()
  for (const h of Array.isArray(paused) ? paused : []) {
    if (!h || typeof h !== 'object') continue
    const key = h.run_id ? String(h.run_id) : ''
    if (!by.has(key)) by.set(key, [])
    by.get(key).push(h)
  }
  const groups = [...by.entries()].map(([run_id, raw]) => {
    const items = raw.map(h => ({ ...heldRow(h), raw: h, turn: isNum(h.turn) ? h.turn : null, agent: h.agent ? String(h.agent) : '' }))
    const ages = raw.map(h => h.held_for_s).filter(isNum)
    const costs = raw.map(h => h.est_cost_usd).filter(isNum)
    return { run_id, label: run_id ? short(run_id) : NO_RUN, count: items.length, oldest_s: ages.length ? Math.max(...ages) : null,
      est_cost_usd: costs.length ? costs.reduce((a, b) => a + b, 0) : null, items }
  })
  return groups.sort((a, b) => (b.oldest_s ?? -1) - (a.oldest_s ?? -1))
}

/** Words for a breakpoint scope: 'all' | {run} | {agent} | {session}. */
export function scopeInfo(scope) {
  if (scope === 'all' || scope === undefined || scope === null) return { kind: 'all', label: 'Every run', needs: 'organization' }
  if (scope && typeof scope === 'object') {
    if (scope.run) return { kind: 'run', label: `Run ${short(scope.run)}`, id: String(scope.run), needs: 'the run\'s schema' }
    if (scope.session) return { kind: 'session', label: `Session ${short(scope.session)}`, id: String(scope.session), needs: 'the run\'s schema' }
    if (scope.agent) return { kind: 'agent', label: `Agent ${scope.agent}`, needs: 'organization' }
  }
  return { kind: 'other', label: 'Unknown scope', needs: '' }
}

const SCOPE_ORDER = ['all', 'agent', 'session', 'run', 'other']

/** Breakpoints grouped by scope, widest first: [{key, kind, label, needs, items:[breakpoint]}]. */
export function groupBreakpoints(list) {
  const map = new Map()
  for (const b of Array.isArray(list) ? list : []) {
    if (!b || typeof b !== 'object') continue
    const info = scopeInfo(b.scope)
    const key = `${info.kind}:${info.id || info.label}`
    if (!map.has(key)) map.set(key, { key, kind: info.kind, label: info.label, needs: info.needs, items: [] })
    map.get(key).items.push(b)
  }
  return [...map.values()].sort((a, b) => SCOPE_ORDER.indexOf(a.kind) - SCOPE_ORDER.indexOf(b.kind) || a.label.localeCompare(b.label))
}

export const EXPIRING_S = 30

/** Needs-attention items: held requests that are about to time out, guard-flagged holds, and the total held. */
export function debugAttention(groups, runTo = id => `/runs/${id}`) {
  const items = []
  for (const g of Array.isArray(groups) ? groups : []) {
    const to = g.run_id ? runTo(g.run_id) : '/debug'
    for (const i of g.items) {
      const left = i.raw && isNum(i.raw.timeout_in_s) ? i.raw.timeout_in_s : null
      if (left !== null && left <= EXPIRING_S) items.push({ id: `exp-${i.id}`, severity: 'high', title: `A request in ${g.label} times out in ${Math.floor(left)}s`, detail: i.reason, owner: 'Debug session', action: { label: g.run_id ? 'Open run' : 'Resolve here', to } })
      else if (i.verdict !== 'ok') items.push({ id: `guard-${i.id}`, severity: 'medium', title: `A held request in ${g.label} has guard verdict ${i.verdict}`, detail: i.rules.join(', ') || undefined, owner: 'Guard rules', action: { label: g.run_id ? 'Open run' : 'Resolve here', to } })
    }
  }
  const total = (Array.isArray(groups) ? groups : []).reduce((a, g) => a + g.count, 0)
  if (total > 0) items.push({ id: 'held-total', severity: 'low', title: `${total} request${total === 1 ? ' is' : 's are'} held across ${groups.length} run${groups.length === 1 ? '' : 's'}`, owner: 'Debug session', action: { label: 'Resolve below', to: '/debug' } })
  return items
}
