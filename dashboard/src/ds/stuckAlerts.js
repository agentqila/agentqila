/* Stuck agents, tool calls and model calls (pure, no React): the words and links for GET /api/alerts/stuck and the settings
   form of GET/PUT /api/alerts/stuck/settings. Detection is server side (Rust cc_analytics::stuck); this only phrases it.
   Honest wording: "no activity for N min", never a verdict about the process. The proxy sees requests, not process exits,
   so it cannot tell a finished run from a crashed or waiting one. */

export const STUCK_URL = '/api/alerts/stuck'
export const SETTINGS_URL = '/api/alerts/stuck/settings'
export const NOT_A_VERDICT = 'The proxy cannot tell a finished run from a crashed one.'
export const DETECTOR_LABEL = { agent: 'Agent quiet', tool: 'Tool call open', model: 'No model reply' }
export const REASON_LABEL = {
  activity: 'activity resumed', ended: 'the run or tool call ended', reaped: 'reaped while quiet (closed by the dashboard after 30 min idle)',
  disabled: 'detection switched off', gone: 'the run is no longer recorded',
}
import { runTabUrl } from '../runsShared.js'
import { itemId } from './attention.js'

const NAME_OK = /^[A-Za-z0-9_.:-]{1,64}$/
const isNum = v => typeof v === 'number' && Number.isFinite(v)
const arr = x => (Array.isArray(x) ? x : [])
const name = v => (typeof v === 'string' && NAME_OK.test(v) ? v : '')
const short = id => String(id || '').slice(0, 8)

/** The list read: state 'open' | 'resolved', days 1..30, client ('' = all). */
export function stuckUrl(state = 'open', days = 7, client = '') {
  const s = state === 'resolved' ? 'resolved' : 'open'
  const d = Math.min(30, Math.max(1, Math.floor(Number(days)) || 7))
  return `${STUCK_URL}?state=${s}&days=${d}${client ? `&clients=${encodeURIComponent(client)}` : ''}`
}

/** 840 -> '14 min'; 30 -> 'under a minute'; 3900 -> '1 h 5 min'; unknown -> '—'. */
export function minutesText(seconds) {
  if (!isNum(seconds) || seconds < 0) return '—'
  const m = Math.floor(seconds / 60)
  if (m < 1) return 'under a minute'
  if (m < 60) return `${m} min`
  return `${Math.floor(m / 60)} h ${m % 60} min`
}

/** Links of one alert (paths before the workspace prefix; `to` adds it): run, sub-agent (when not the root), tool call. */
export function stuckLinks(a, to = x => x) {
  const root = String(a.root_run_id || '')
  const run = String(a.run_id || root)
  const links = [{ id: 'run', label: `Open the run ${short(root)}`, to: to(`/runs/${root}`) }]
  if (run && run !== root) links.push({ id: 'subagent', label: `Open the sub-agent ${short(run)}`, to: to(`/runs/${run}`) })
  if (a.span_id) links.push({ id: 'tool', label: 'Open the tool call', to: to(runTabUrl(run, 'timeline', { span: a.span_id })) })
  return links
}

/** The story of one alert: 'Run 1234abcd (agent type Explore) has had no activity for 14 min; last tool: build'. */
export function stuckStory(a) {
  const who = `Run ${short(a.root_run_id)}${name(a.agent_type) ? ` (agent type ${name(a.agent_type)})` : ''}`
  const age = minutesText(a.age_s)
  const tool = name(a.tool)
  if (a.detector === 'tool') return `${who} has a tool call${tool ? ` (${tool})` : ''} open with no result for ${age}`
  if (a.detector === 'model') return `${who} has had no model reply for ${age}${tool ? ` after the last tool result (${tool})` : ''}`
  return `${who} has had no activity for ${age}${tool ? `; last tool: ${tool}` : ''}`
}

/** What to do: a short next step per detector, always with the limit. */
export function stuckAdvice(a) {
  const step = a.detector === 'tool' ? 'check the tool or command the client is running'
    : a.detector === 'model' ? 'check the client and the provider status; the request may still be waiting'
      : 'check the client: it may be waiting for a person'
  return `What to do: ${step}. ${NOT_A_VERDICT}`
}

/** Rows for the Alerts tab (open or history). `workspaceLabel` shows the workspace on org-wide views. */
export function stuckRows(data, to = x => x, { workspaceLabel = false } = {}) {
  return arr(data && data.alerts).map(a => ({
    key: String(a.key || `${a.detector}:${a.root_run_id}:${a.span_id || ''}`),
    detector: DETECTOR_LABEL[a.detector] || 'Stuck',
    severity: a.severity === 'critical' ? 'critical' : 'warn',
    story: stuckStory(a),
    advice: stuckAdvice(a),
    links: stuckLinks(a, to),
    client: a.client_label || a.client || 'Unknown',
    workspace: workspaceLabel && a.workspace_id ? String(a.workspace_id) : '',
    threshold: isNum(a.threshold_min) ? `limit ${a.threshold_min} min` : '',
    resolved: a.resolved_at ? `${REASON_LABEL[a.resolve_reason] || 'resolved'}; quiet for ${minutesText(a.quiet_s)}` : '',
    notified: a.notified === 'sent' ? 'notification sent' : a.notified === 'failed' ? 'notification failed' : '',
  }))
}

/** The subject of an alert: the tool span for a tool call, else the root run. */
const subjectOf = a => String(a.detector === 'tool' && a.span_id ? a.span_id : a.root_run_id || '')

/** Needs attention items (Overview), in the attention item format: id `stuck:<detector>:<subject>`, evidence = the
    quiet start (a new episode of the same subject reopens a Done item). Impact is low until critical (3x the limit). */
export function stuckAttention(data, to = x => x) {
  return arr(data && data.alerts).slice(0, 20).map(a => {
    const links = stuckLinks(a, to)
    const link = links.find(l => l.id === 'tool') || links.find(l => l.id === 'subagent') || links[0]
    return {
      id: itemId('stuck', a.detector, subjectOf(a)),   // stuck:<detector>:<subject>, made safe (docs/status.md key contract)
      detector: `stuck:${a.detector}`,
      category: 'stuck',
      evidence: String(a.quiet_since || ''),
      severity: a.severity === 'critical' ? 'high' : 'low',
      title: stuckStory(a),
      detail: stuckAdvice(a),
      owner: 'Run owner',
      action: { label: link.label, to: link.to },
    }
  })
}

/** A warning line when the periodic check is failing or the core is missing ('' when it runs). Never silence. */
export function checkWarning(data) {
  if (!data) return ''
  if (data.available === false && !data.timed_out) return 'Stuck detection is not available: the dashboard core is too old (rebuild it). No stuck alert can fire.'
  const c = data.check || {}
  if (c.last_error === 'no_core') return 'Stuck detection is not available: the dashboard core is too old (rebuild it). No stuck alert can fire.'
  if (isNum(c.fail_count) && c.fail_count > 0) {
    const why = { budget: 'it ran over its 8 s budget', timeout: 'a query timed out (are the run indexes built?)', error: 'an error' }[c.last_error] || 'an error'
    return `The stuck check is failing (${c.fail_count} in a row: ${why}); the list may be out of date.${c.last_ok_at ? ` Last good check: ${c.last_ok_at}.` : ''}`
  }
  return ''
}

/** Org-wide note: workspaces whose override suppresses alerts (counts only). */
export function suppressedNote(data) {
  const l = arr(data && data.suppressed)
  if (!l.length) return ''
  return l.map(x => `${x.workspace_id}: suppressed by workspace override${x.disabled ? ' (detection off)' : ''}: ${isNum(x.ignore_entries) ? x.ignore_entries : 0} ignore entries`).join('; ')
}

/** The empty / failed / disabled sentence of the list ('' when there are rows). */
export function stuckEmptyText(data, error, state = 'open') {
  if (error) return `Stuck alerts not available (${error}); they will be tried again.`
  if (data && data.available === false) return `Stuck alerts not available (${data.reason || 'unknown reason'}).`
  if (data && data.enabled === false) return 'Stuck detection is switched off for this workspace.'
  if (!data) return 'Loading stuck alerts…'
  if (!arr(data.alerts).length) return state === 'open' ? 'No agent, tool call or model call is stuck right now.' : 'No stuck episodes resolved in this window.'
  return ''
}

const MIN_FIELDS = ['agent_min', 'tool_min', 'model_min']

/** Parse 'name=min, name=min' into an object; returns { value, error }. */
export function parseMap(text) {
  const out = {}
  for (const part of String(text || '').split(',').map(s => s.trim()).filter(Boolean)) {
    const [k, v] = part.split('=').map(s => (s || '').trim())
    const n = Number(v)
    if (!NAME_OK.test(k || '') || !Number.isInteger(n)) return { value: null, error: `"${part}" is not name=minutes` }
    out[k] = n
  }
  return { value: out, error: '' }
}

/** Parse 'a, b' into a list of valid names; returns { value, error }. */
export function parseList(text) {
  const l = String(text || '').split(',').map(s => s.trim()).filter(Boolean)
  const bad = l.find(n => !NAME_OK.test(n))
  return bad ? { value: null, error: `"${bad}" is not a valid name` } : { value: l, error: '' }
}

/** The form's draft from the settings answer (override values, else empty = use the install value). */
export function draftFrom(view) {
  const ov = (view && view.override) || {}
  const m = o => Object.entries(o || {}).map(([k, v]) => `${k}=${v}`).join(', ')
  return {
    enabled: ov.enabled !== false,
    notify: ov.notify === undefined ? '' : ov.notify ? 'on' : 'off',
    agent_min: ov.agent_min ?? '', tool_min: ov.tool_min ?? '', model_min: ov.model_min ?? '',
    tools: m(ov.tools), clients: m(ov.clients), agent_types: m(ov.agent_types),
    ignore_tools: (ov.ignore_tools || []).join(', '), ignore_clients: (ov.ignore_clients || []).join(', '),
    ignore_agent_types: (ov.ignore_agent_types || []).join(', '),
  }
}

/** Validate a draft against the install settings (only tighten) -> { body, errors: {field: text} }. The server checks again. */
export function validateDraft(draft, view) {
  const inst = (view && view.install) || {}
  const lim = (view && view.limits) || { min: 1, max: 25 }
  const errors = {}
  const body = {}
  if (draft.enabled === false) body.enabled = false
  if (draft.notify === 'on' || draft.notify === 'off') {
    if (draft.notify === 'on' && !inst.notify) errors.notify = 'The install has no notification channel for stuck alerts'
    else body.notify = draft.notify === 'on'
  }
  for (const f of MIN_FIELDS) {
    const raw = draft[f]
    if (raw === '' || raw === undefined || raw === null) continue
    const n = Number(raw)
    const cap = isNum(inst[f]) ? inst[f] : lim.max
    if (!Number.isInteger(n) || n < lim.min) errors[f] = `A whole number of minutes, at least ${lim.min}`
    else if (n > cap) errors[f] = `A workspace can only tighten: at most ${cap} min here`
    else body[f] = n
  }
  for (const [f, base] of [['tools', 'tool_min'], ['clients', 'agent_min'], ['agent_types', 'agent_min']]) {
    const { value, error } = parseMap(draft[f])
    if (error) { errors[f] = error; continue }
    const bad = Object.entries(value).find(([k, v]) => v < lim.min || v > ((inst[f] || {})[k] ?? inst[base] ?? lim.max))
    if (bad) errors[f] = `${bad[0]}: between ${lim.min} and ${(inst[f] || {})[bad[0]] ?? inst[base] ?? lim.max} min (only tighten)`
    else if (Object.keys(value).length) body[f] = value
  }
  for (const f of ['ignore_tools', 'ignore_clients', 'ignore_agent_types']) {
    const { value, error } = parseList(draft[f])
    if (error) errors[f] = error
    else if (value.length) body[f] = value
  }
  return { body, errors }
}

/** The effective-settings summary line. */
export function settingsSummary(view) {
  const e = view && view.effective
  if (!e) return ''
  if (!e.enabled) return 'Detection off for this workspace.'
  return `Agent quiet ${e.agent_min} min, tool call ${e.tool_min} min, model reply ${e.model_min} min; critical at 3x (at most 25 min). ` +
    `Notifications ${e.notify ? `on (at most ${e.notify_per_hour} an hour)` : 'off'}.`
}
