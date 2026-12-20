// Run page Debug card (proxy /v1/debug endpoints, docs/superpowers/specs/2026-10-31-debug-mode-design.md). Pure helpers:
// what to show for each response, the breakpoint form -> payload, the held-request row text. No content is read here
// beyond what the API returns.

export const DEBUG_POLL_MS = 2000
export const DEBUG_PATHS = { paused: '/v1/debug/paused', breakpoints: '/v1/debug/breakpoints' }

export const FIXED_BREAKS = [
  { value: 'every_request', label: 'every request' },
  { value: 'tool_call', label: 'every tool call' },
]
// The metrics a condition may read (spec 4.2); anything else is rejected by the API.
export const BREAK_METRICS = ['request.model', 'request.input_tokens_est', 'request.est_cost_usd', 'request.max_tokens',
  'request.tools_count', 'request.is_subagent', 'request.client', 'tool.name', 'session.cost_usd', 'session.requests',
  'session.turns', 'debug.guard_verdict', 'debug.tool_results']
export const BREAK_OPS = ['==', '!=', '>', '>=', '<', '<=']
const TEXT_METRICS = new Set(['request.model', 'request.client', 'tool.name', 'debug.guard_verdict'])
const BOOL_METRICS = new Set(['request.is_subagent'])

export const ACTION_LABEL = { continue: 'Continue', step: 'Step', reject: 'Reject', stop: 'Stop session' }
export const ACTION_CONFIRM = {
  reject: 'Reject this request? The client gets a refusal and nothing is sent to the provider.',
  stop: 'Stop this session? Every later request is refused until the stop is cleared.',
}
export const actionNeedsConfirm = (a) => Object.prototype.hasOwnProperty.call(ACTION_CONFIRM, a)

const isNum = (v) => typeof v === 'number' && Number.isFinite(v)

/** Outcome of a poll: 'off' (404, debug mode not enabled: hide the card), 'denied' (401/403: not allowed, handled
    here, never a sign-out), 'unavailable' (any other failure, incl. 503), 'ok'. */
export function pollState(status) {
  if (status === 404) return 'off'
  if (status === 403 || status === 401) return 'denied'
  if (status >= 200 && status < 300) return 'ok'
  return 'unavailable'
}

/** Short text for a failed call. */
export function errorText(status, body) {
  const b = body && typeof body === 'object' ? body : {}
  const reason = b.reason || (Array.isArray(b.errors) ? b.errors[0] : '') || b.message || b.error || ''
  if (status === 403 || status === 401) return `Not allowed${reason ? `: ${reason}` : ''}`
  if (status === 404) return 'Request is no longer held'
  if (status === 503) return 'Audit trail unavailable'
  return reason ? String(reason) : `Request failed (HTTP ${status})`
}

export function fmtAge(seconds) {
  if (!isNum(seconds) || seconds < 0) return '?'
  const s = Math.floor(seconds)
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`
}

export function fmtBytes(n) {
  if (!isNum(n) || n < 0) return '?'
  if (n < 1024) return `${n} B`
  return n < 1024 * 1024 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`
}

export function fmtEstCost(v) {
  if (!isNum(v)) return '?'
  return `≈$${v < 0.01 ? v.toFixed(4) : v.toFixed(2)}`
}

/** One held request as display fields. Content is carried only when the API returned it. */
export function heldRow(h) {
  const x = h && typeof h === 'object' ? h : {}
  const r = x.reason || {}
  const verdict = x.guard_verdict ? String(x.guard_verdict) : 'ok'
  return {
    id: String(x.id || ''),
    reason: r.kind === 'step' ? 'step' : r.breakpoint_id ? `${r.kind || 'break'}: ${r.breakpoint_id}` : String(r.kind || 'held'),
    detail: r.detail ? String(r.detail) : '',
    age: fmtAge(x.held_for_s),
    timeout: isNum(x.timeout_in_s) ? `times out in ${fmtAge(x.timeout_in_s)}` : '',
    size: fmtBytes(x.bytes_sent),
    cost: fmtEstCost(x.est_cost_usd),
    model: x.model ? String(x.model) : '',
    verdict,
    verdictTone: verdict === 'ok' ? 'ok' : 'warn',
    rules: Array.isArray(x.guard_rules) ? x.guard_rules.filter((s) => typeof s === 'string') : [],
    content: typeof x.content === 'string' && x.content ? x.content : null,
  }
}

export function breakLabel(b) {
  if (!b || typeof b !== 'object') return ''
  if (b.on === 'every_request') return 'every request'
  if (b.on === 'tool_call') return 'every tool call'
  const w = b.when
  if (w && typeof w === 'object' && w.metric) return `${w.metric} ${w.op} ${JSON.stringify(w.value)}`
  return String(b.on || b.id || '')
}

/** Form -> breakpoint object, or {error}. kind: 'every_request' | 'tool_call' | 'when'. */
export function buildBreakpoint(form, existingIds = []) {
  const kind = form && form.kind
  let id = ''
  for (let i = 1; !id; i++) {
    const c = `ui-${i}`
    if (!existingIds.includes(c)) id = c
  }
  if (kind === 'every_request' || kind === 'tool_call') return { id, scope: 'all', on: kind }
  if (kind !== 'when') return { error: 'Pick a breakpoint type' }
  if (!BREAK_METRICS.includes(form.metric)) return { error: 'Pick a metric' }
  if (!BREAK_OPS.includes(form.op)) return { error: 'Pick an operator' }
  const raw = String(form.value === undefined || form.value === null ? '' : form.value).trim()
  let value
  if (BOOL_METRICS.has(form.metric)) {
    if (raw !== 'true' && raw !== 'false') return { error: 'Value must be true or false' }
    value = raw === 'true'
  } else if (TEXT_METRICS.has(form.metric)) {
    if (!raw) return { error: 'Enter a value' }
    value = raw
  } else {
    if (!raw || !Number.isFinite(Number(raw))) return { error: 'Value must be a number' }
    value = Number(raw)
  }
  return { id, scope: 'all', on: 'when', when: { metric: form.metric, op: form.op, value } }
}

export const addBreakpoint = (list, bp) => [...(Array.isArray(list) ? list : []), bp]
export const removeBreakpoint = (list, id) => (Array.isArray(list) ? list : []).filter((b) => b && b.id !== id)

/** The render state of the card from the latest poll: 'hidden' | 'denied' | 'loading' | 'error' | 'empty' | 'list'. */
export function panelState({ state, loaded, paused }) {
  if (state === 'off') return 'hidden'
  if (state === 'denied') return 'denied'
  if (state === 'unavailable') return 'error'
  if (!loaded) return 'loading'
  return Array.isArray(paused) && paused.length ? 'list' : 'empty'
}
