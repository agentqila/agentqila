// Debug (global page and the Run page drawer), wireframe wording and structure. Pure helpers on top of ds/debug.js and
// ds/debugPage.js. What the proxy cannot do is listed as a disabled choice with its reason, never hidden:
// breakpoint scopes are all / run / agent / session; triggers are every request, tool call, or a condition on
// request/session/guard facts (docs/superpowers/specs/2026-10-31-debug-mode-design.md section 4.1-4.2).
import { BREAK_METRICS, BREAK_OPS, buildBreakpoint } from './debug.js'
import { scopeInfo } from './debugPage.js'

const isNum = (v) => typeof v === 'number' && Number.isFinite(v)
const short = (id) => String(id || '').slice(0, 8)

export const SCOPE_CHOICES = [
  { id: 'all', label: 'Any run in the org', needsValue: false },
  { id: 'namespace', label: 'Namespace', disabled: true, reason: 'The proxy cannot scope a breakpoint to a namespace yet', capture: 'dbg-namespace-scope' },
  { id: 'agent', label: 'Agent', needsValue: true, placeholder: 'agent type or name' },
  { id: 'session', label: 'Session (root run id)', needsValue: true, placeholder: 'root run id' },
  { id: 'run', label: 'This run', needsValue: false, runOnly: true },
]
export const TRIGGER_CHOICES = [
  { id: 'tool_call', label: 'Before a tool call', needsValue: false },
  { id: 'cost', label: 'Before a request over a cost', needsValue: true, placeholder: 'USD, e.g. 5' },
  { id: 'anomaly', label: 'When an anomaly is raised', disabled: true, reason: 'The proxy has no anomaly facts to break on yet', capture: 'dbg-anomaly-trigger' },
  { id: 'guard_warn', label: 'On a guard warning', needsValue: false },
  { id: 'every_request', label: 'On every request', needsValue: false },
  { id: 'when', label: 'Custom condition…', needsValue: false, custom: true },
]

/** Scope choices for a place: the Run page drawer offers 'This run', the global page does not. */
export const scopeChoices = (inRun) => SCOPE_CHOICES.filter((s) => !s.runOnly || inRun)

/** Form -> breakpoint ({id, scope, on, when?}) or {error}. form: {scope, scopeValue, trigger, value, metric, op, customValue}; runId for 'This run'. */
export function buildBreakpointV2(form, existingIds = [], runId = '') {
  const f = form || {}
  const sc = SCOPE_CHOICES.find((s) => s.id === f.scope)
  if (!sc) return { error: 'Pick a scope' }
  if (sc.disabled) return { error: sc.reason }
  const tr = TRIGGER_CHOICES.find((t) => t.id === f.trigger)
  if (!tr) return { error: 'Pick when to hold' }
  if (tr.disabled) return { error: tr.reason }
  let scope = 'all'
  if (f.scope === 'agent' || f.scope === 'session') {
    const v = String(f.scopeValue || '').trim()
    if (!v) return { error: `Enter the ${f.scope === 'agent' ? 'agent type or name' : 'root run id'}` }
    scope = f.scope === 'agent' ? { agent: v } : { session: v }
  } else if (f.scope === 'run') {
    if (!runId) return { error: 'No run to scope to' }
    scope = { run: runId }
  }
  let base
  if (f.trigger === 'tool_call' || f.trigger === 'every_request') base = buildBreakpoint({ kind: f.trigger }, existingIds)
  else if (f.trigger === 'guard_warn') base = buildBreakpoint({ kind: 'when', metric: 'debug.guard_verdict', op: '==', value: 'warn' }, existingIds)
  else if (f.trigger === 'cost') {
    const raw = String(f.value === undefined || f.value === null ? '' : f.value).trim()
    if (!raw || !Number.isFinite(Number(raw)) || Number(raw) < 0) return { error: 'Enter the cost in USD as a number' }
    base = buildBreakpoint({ kind: 'when', metric: 'request.est_cost_usd', op: '>', value: raw }, existingIds)
  } else base = buildBreakpoint({ kind: 'when', metric: f.metric, op: f.op, value: f.customValue }, existingIds)
  if (base.error) return base
  return { ...base, scope }
}

/** {scope, when} words for a breakpoint row, in the wireframe's terms. */
export function breakpointWords(b) {
  const si = scopeInfo(b && b.scope)
  const scope = si.kind === 'all' ? 'Any run in the org' : si.label
  let when = ''
  const w = b && b.when
  if (b && b.on === 'every_request') when = 'On every request'
  else if (b && b.on === 'tool_call') when = 'Before a tool call'
  else if (w && w.metric === 'request.est_cost_usd' && w.op === '>' && isNum(w.value)) when = `Before a request estimated above $${w.value}`
  else if (w && w.metric === 'debug.guard_verdict' && w.op === '==' && w.value === 'warn') when = 'On a guard warning'
  else if (w && w.metric) when = `When ${w.metric} ${w.op} ${JSON.stringify(w.value)}`
  else when = String((b && (b.on || b.id)) || '')
  return { scope, when }
}

/** Active / Disabled state of a breakpoint (the proxy keeps an `enabled` flag; hit counts are not kept). */
export const breakpointState = (b) => (b && b.enabled === false ? { label: 'Disabled', tone: 'off' } : { label: 'Active', tone: 'on' })

/** Counts line: "3 breakpoints active, 1 disabled." */
export function breakpointCounts(list) {
  const l = Array.isArray(list) ? list : []
  const off = l.filter((b) => b && b.enabled === false).length
  const on = l.length - off
  return `${on} breakpoint${on === 1 ? '' : 's'} active${off ? `, ${off} disabled` : ''}.`
}

/** A list with one breakpoint switched on or off (the whole list is what the proxy takes). */
export const setBreakpointEnabled = (list, id, enabled) => (Array.isArray(list) ? list : []).map((b) => (b && b.id === id ? { ...b, enabled } : b))

/** "POST /v1/messages model=sonnet-5-5 tokens_in=84,210 est_cost=$1.72 next_tool=Bash" from a held item's raw fields. */
export function heldWhat(raw) {
  const h = raw && typeof raw === 'object' ? raw : {}
  const p = ['POST /v1/messages']
  if (h.model) p.push(`model=${String(h.model).replace('claude-', '')}`)
  if (isNum(h.est_input_tokens)) p.push(`tokens_in=${h.est_input_tokens.toLocaleString('en-US')}`)
  if (isNum(h.est_cost_usd)) p.push(`est_cost=$${h.est_cost_usd < 0.01 ? h.est_cost_usd.toFixed(4) : h.est_cost_usd.toFixed(2)}`)
  if (h.tool_name) p.push(`tool=${h.tool_name}`)
  if (isNum(h.tool_results) && h.tool_results > 0) p.push(`tool_results=${h.tool_results}`)
  return p.join('  ')
}

/** What the viewer sees after an action. */
export const ACTION_RESULT = {
  continue: 'Continued. The request was released.',
  step: 'Stepped. Released, next request held.',
  reject: 'Rejected. The agent got an error.',
  stop: 'Run stopped, checkpoint saved.',
}
/** Button words: Continue / Step / Reject / Stop with checkpoint (the proxy's stop writes a checkpoint note into its audit event). */
export const ACTION_WORDS = { continue: 'Continue', step: 'Step', reject: 'Reject', stop: 'Stop with checkpoint' }
export const ACTION_HELP = 'Continue releases it. Step releases it and holds the next. Reject returns an error to the agent. Stop ends the run with a checkpoint.'

/** The honest timeout note. The wireframe says 10 minutes; the proxy's own setting is CC_PROXY_DEBUG_TIMEOUT_S (default 120 s)
    with CC_PROXY_DEBUG_ON_TIMEOUT reject (default) or release, and each held request shows its time left. */
export const TIMEOUT_NOTE = 'A held request is rejected when its timer ends (default 120 s, set by CC_PROXY_DEBUG_TIMEOUT_S; CC_PROXY_DEBUG_ON_TIMEOUT can release instead). The time left shows on each request.'

/** "2 requests held across 2 active runs. 3 breakpoints active, 1 disabled." */
export function pageSummary(groups, breakpoints) {
  const g = Array.isArray(groups) ? groups : []
  const held = g.reduce((a, x) => a + x.count, 0)
  const runs = g.filter((x) => x.run_id).length
  const runsText = runs ? `across ${runs} active run${runs === 1 ? '' : 's'}` : ''
  const bp = Array.isArray(breakpoints) ? ` ${breakpointCounts(breakpoints)}` : ''
  return `${held} request${held === 1 ? ' is' : 's are'} held${runsText ? ` ${runsText}` : ''}.${bp}`
}

/** Whether the viewer can change flow (continue / step / reject / stop, breakpoints). The proxy still decides; this only
    switches the buttons off, with the privilege named, for someone who is not an admin. */
export function canManageDebug(userRole, ctxRole, permissions) {
  if (Array.isArray(permissions)) return permissions.includes('run.debug.control') // the core's answer (GET /api/auth/permissions)
  return userRole === 'admin' || ctxRole === 'admin' // until it is loaded
}
/** Whether the viewer may list held requests (`run.debug.list`); true until the permissions are loaded (the proxy decides). */
export function canListDebug(permissions) {
  return !Array.isArray(permissions) || permissions.includes('run.debug.list')
}
export const MANAGE_REASON = 'needs the manage privilege (admin)'

export const DENIED_TITLE = 'Debug needs the manage privilege'
export function deniedText(role) {
  return `${role ? `You are signed in as ${role}. ` : ''}Held requests may contain prompts and tool arguments, so only people with the privilege can see or release them. Listing needs read on the run's namespace; continue, step, reject, stop and breakpoints need manage (an organization-wide or agent breakpoint needs manage on the organization).`
}
export const OFF_TITLE = 'Debug mode off'
export const OFF_TEXT = 'Nothing is held, and this page is hidden from the navigation. An organisation admin switches debug mode on from Debug setup (a typed confirmation, and it turns itself off after a time you choose); requests then pause at breakpoints. A request already held when it is switched off still ends by its own timer or your decision.'
export const TURN_ON_REASON = 'Debug mode is switched on from Debug setup (organisation admin, typed confirmation); it cannot be turned on from this page'

export const CUSTOM = { metrics: BREAK_METRICS, ops: BREAK_OPS }
export const runShort = short
