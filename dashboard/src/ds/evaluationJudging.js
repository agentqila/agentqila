// Pure helpers for Settings > Evaluation (GET/PUT /api/settings/evaluation, POST /api/eval/judge/test) and for the agentic
// figures (GET /api/eval/agentic-summary). The server (Rust registry) is the authority on what is valid and allowed; nothing here
// decides a gate. The words are plain on purpose: what is stored, what leaves the machine, what it costs.

import { fmtTime } from './format.js'

export const MODES = ['off', 'metadata', 'content']
export const MODE_LABEL = { off: 'Off', metadata: 'Metadata only (default)', content: 'Content: judge a sample of real sessions' }
export const MODE_TEXT = {
  off: {
    what: 'No evaluation figures are computed.',
    stored: 'Nothing is added.', leaves: 'Nothing leaves this machine.', cost: 'No cost.',
  },
  metadata: {
    what: 'Counts what is already recorded: tool success, rework loops, cache reads, prompt clarity. No model scores your sessions.',
    stored: 'No session text is stored for this.', leaves: 'Nothing leaves this machine.', cost: 'No judge cost.',
  },
  content: {
    what: 'Also scores a small sample of real sessions with a judge model (plan adherence, task completion, answer relevancy).',
    stored: 'Needs content storage on for this workspace: the sampled sessions’ text is read from what is stored. The judge’s score and one-sentence reason are saved.',
    leaves: 'A copy of each sampled session, with secrets and personal data replaced first, is sent to the provider you choose. Sealed workspaces and clients that do not store content are never sampled.',
    cost: 'The provider’s price, capped per day.',
  },
}
export const PROVIDER_LABEL = { anthropic: 'Anthropic', openai_compatible: 'OpenAI-compatible service', local_ollama: 'Local Ollama (stays on this machine)' }
export const METRIC_LABEL = { plan_adherence: 'Plan adherence', task_completion: 'Task completion', answer_relevancy: 'Answer relevancy' }
export const BASE_URL = { anthropic: 'https://api.anthropic.com', local_ollama: 'http://localhost:11434' }

export const itemsByName = view => Object.fromEntries(((view && view.items) || []).map(i => [i.name, i]))
export const hostOf = u => { try { return new URL(u).host } catch (_) { return '' } }

/** The values shown in the form: the draft over the saved values. */
export const currentValues = (view, draft = {}) => {
  const out = {}
  for (const [n, i] of Object.entries(itemsByName(view))) out[n] = Object.prototype.hasOwnProperty.call(draft, n) ? draft[n] : i.value
  return out
}

/** {name: value} of the settings the draft changes (only those that differ from the saved value and are not locked). */
export function draftChanges(view, draft) {
  const items = itemsByName(view)
  const out = {}
  for (const [n, v] of Object.entries(draft || {})) {
    const it = items[n]
    if (it && !it.locked && String(v) !== String(it.value)) out[n] = v
  }
  return out
}

/** Which provider endpoint the judge talks to, in words. */
export function providerLine(values) {
  const p = values.judge_provider
  if (p === 'anthropic') return `Anthropic (${hostOf(values.judge_base_url || BASE_URL.anthropic)})`
  if (p === 'local_ollama') return `your local Ollama at ${hostOf(values.judge_base_url || BASE_URL.local_ollama)} (stays on this machine)`
  return `an OpenAI-compatible service at ${hostOf(values.judge_base_url) || 'the base URL you set'}`
}

const usd = v => (Number.isFinite(Number(v)) ? `$${Number(v).toFixed(2)}` : '—')

/** The lines of the confirmation before the switch moves to `content`: exactly what is stored, what is sent, to whom, and the cap. */
export function confirmLines(view, draft) {
  const v = currentValues(view, draft)
  const price = view && view.price && view.price.known ? `${view.price.in_per_mtok} in / ${view.price.out_per_mtok} out USD per million tokens` : 'price not known'
  const metrics = String(v.metrics || '').split(',').filter(Boolean).map(m => METRIC_LABEL[m] || m).join(', ')
  return [
    { k: 'Stored', t: `Nothing new is stored beyond what content storage already keeps for this workspace. The judge’s score and its one-sentence reason are saved with each judged session (metrics: ${metrics}).` },
    { k: 'Sent', t: `About ${v.sample_rate}% of sessions a day (at least one per client and agent, at most 200): the user message, the answer and any retrieved context, after secrets and personal data are replaced, to ${providerLine(v)}, model ${v.judge_model}.` },
    { k: 'Never sent', t: 'Anything from a Sealed workspace, from a client profile that does not store content, or text that is not stored readable.' },
    { k: 'Cost', t: `At most ${usd(v.daily_cap_usd)} a day (UTC); once reached, judging stops until the next day. Price: ${price}. The key is read from the environment variable ${v.judge_key_env} on the dashboard host; it is never stored or shown.` },
  ]
}

/** Why the Save button of a draft is held back before asking the server ('' when it can go). */
export function draftProblem(view, draft) {
  const v = currentValues(view, draft)
  const items = itemsByName(view)
  const num = (n, lo, hi) => { const x = Number(v[n]); return Number.isFinite(x) && String(v[n]).trim() !== '' && x >= lo && x <= hi }
  if (items.sample_rate && !num('sample_rate', items.sample_rate.min, items.sample_rate.max)) return `Sample rate must be between ${items.sample_rate.min} and ${items.sample_rate.max} percent`
  if (items.daily_cap_usd && !num('daily_cap_usd', items.daily_cap_usd.min, items.daily_cap_usd.max)) return `Daily cap must be between ${items.daily_cap_usd.min} and ${items.daily_cap_usd.max} dollars`
  if (!String(v.metrics || '').split(',').filter(Boolean).length) return 'Choose at least one metric'
  if (!/^[A-Za-z_][A-Za-z0-9_]{0,63}$/.test(String(v.judge_key_env || ''))) return 'Enter the NAME of the environment variable, never the key'
  if (v.evaluation_judging === 'content' && !String(v.judge_model || '').trim()) return 'Choose the judge model'
  return ''
}

/** Reasons content judging cannot be turned on for the saved settings (from the server; the draft is checked by the server on save). */
export const blockers = view => (view && Array.isArray(view.content_blockers) ? view.content_blockers : [])

/** The Quality-score style status line of the running mode. */
export function runningLine(view) {
  if (!view) return ''
  if (view.effective === view.wanted) return `Running in ${view.effective} mode.`
  return `Set to ${view.wanted} but running in ${view.effective} mode, because:`
}

export function lastRunLine(run) {
  if (!run || !run.at) return 'No judging pass has run yet.'
  const when = fmtTime(run.at, { year: true })
  if (run.status === 'skipped') return `Last pass ${when}: skipped. ${run.reason || ''}`.trim()
  if (run.status === 'error') return `Last pass ${when}: failed (${run.reason || 'error'}).`
  const n = Number(run.judged || 0)
  return `Last pass ${when}: ${run.status || 'done'}, ${n} ${n === 1 ? 'session' : 'sessions'} judged of ${run.selected ?? 0} picked, $${Number(run.spend_usd || 0).toFixed(4)} spent.`
}

export function testLine(r) {
  if (!r) return ''
  if (!r.ok) return `Test failed: ${r.error || 'no answer'}`
  return `OK: ${r.latency_ms} ms, ${r.tokens_in} tokens in, ${r.tokens_out} out, $${Number(r.cost_usd || 0).toFixed(6)}`
}

/** "clarity judge paused until 14:30 (timeouts)" from /api/platform/status.clarity_judge, or a plain state sentence. */
export function clarityLine(c, fmtTime = ts => new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })) {
  if (!c || c.state === 'unavailable') return 'Clarity judge: unknown (the proxy did not report it).'
  if (!c.configured) return 'Clarity judge: not running (prompt scoring is off).'
  if (c.paused && c.paused_until) return `Clarity judge paused until ${fmtTime(c.paused_until)} (${c.reason || 'unavailable'}).`
  return `Clarity judge: running${c.failures ? ` (${c.failures} earlier ${c.failures === 1 ? 'failure' : 'failures'})` : ''}.`
}

// ---- agentic figures ----------------------------------------------------------------------------------------------------
export const BASIS_LABEL = { mechanical: 'mechanical', heuristic: 'heuristic', judged: 'judged' }
export const BASIS_NOTE = {
  mechanical: 'Counted from recorded data; no model involved.',
  heuristic: 'A recorded signal that approximates the thing; not a direct measure.',
  judged: 'Scored by a model.',
}
// The page that holds the evidence of each figure.
export const EVIDENCE = {
  plan_adherence: '/quality/results#eval-production', task_completion: '/quality/results#eval-production', answer_relevancy: '/quality/results#eval-production',
  tool_call_correctness: '/quality/results#eval-production', step_efficiency: '/quality/results#eval-production', trajectory_match: '/quality/results#eval-production',
  prompt_clarity: '/quality/results', tool_success: '/runs', tool_call_validity: '/runs', no_rework: '/runs', cache_read_share: '/runs',
}
export const CARD_METRICS = ['cache_read_share', 'tool_success', 'no_rework', 'prompt_clarity', 'plan_adherence', 'task_completion', 'answer_relevancy']
export const percent = v => `${Math.round(v * 100)}%`

export function agenticUrl({ window = '7d', namespace = '', agent = '', offset = '' } = {}) {
  const p = new URLSearchParams({ window })
  if (namespace) p.set('namespace', namespace)
  if (agent) p.set('agent', agent)
  if (offset) p.set('offset', offset)
  return `/api/eval/agentic-summary?${p.toString()}`
}

/** One figure ready to draw. `value` is text; a figure with no observations is "No data" and carries its reason, never a number. */
export function agenticRow(m) {
  const has = m && m.value !== null && m.value !== undefined && m.n > 0
  return {
    key: m.metric, label: m.label || m.metric, has,
    value: has ? percent(m.value) : 'No data', n: has ? m.n : 0, nText: has ? `n=${m.n}` : 'n=0',
    basis: m.basis, badge: BASIS_LABEL[m.basis] || m.basis, note: BASIS_NOTE[m.basis] || '', reason: has ? '' : (m.reason || 'not measured'),
    source: m.source || '', to: m.drill_to || EVIDENCE[m.metric] || '/quality/results', bar: has ? Math.max(0, Math.min(100, Math.round(m.value * 100))) : 0,
    // decided by the server (Rust agentic_quality): group, tone, definition, what produces it, where to check the numbers
    group: m.group || (has ? 'measured' : 'not_recorded'), tone: has ? (m.tone || null) : null,
    definition: m.definition || '', producedBy: m.produced_by || '', drillNote: m.drill_note || '',
  }
}

export function cardRows(body, ids = CARD_METRICS) {
  const by = Object.fromEntries(((body && body.metrics) || []).map(m => [m.metric, m]))
  return ids.filter(id => by[id]).map(id => agenticRow(by[id]))
}

/** The word for a change between periods: points of the 0-1 value (2 points of tolerance), with n on both sides. */
export function periodChange(now, before) {
  if (!now || !before || !(now.n > 0) || !(before.n > 0) || now.value == null || before.value == null) return { word: 'no comparison', text: 'No comparison: one of the two periods has no data' }
  const d = Math.round((now.value - before.value) * 100)
  const word = d >= 2 ? 'Improving' : d <= -2 ? 'Worsening' : 'Steady'
  return { word, text: `${word} (7 days before: ${percent(before.value)}, n=${before.n})` }
}

/** The single figure of the namespace Quality score tile: the first of these with data, else a No data reason. */
export function headline(body) {
  const rows = cardRows(body, ['task_completion', 'plan_adherence', 'tool_success', 'no_rework', 'cache_read_share'])
  const first = rows.find(r => r.has)
  if (first) return { has: true, ...first }
  return { has: false, value: 'No data', reason: (rows[0] && rows[0].reason) || 'not measured', label: 'Quality score' }
}

const TONE_DOT = { green: 'bg-emerald-400', amber: 'bg-amber-400', red: 'bg-rose-400' }
export const toneClass = tone => TONE_DOT[tone] || 'bg-gray-600'

/** The hover of a row: what it measures, the basis, what produces it, and where its numbers can be checked. */
export function rowHover(r) {
  return [r.definition, r.basis ? `Basis: ${r.basis}. ${r.note}` : '', r.producedBy && !r.has ? `Produced by: ${r.producedBy}` : '', r.drillNote].filter(Boolean).join('\n')
}

/** The three groups of the Agentic quality panel, as the server assigned them (`group` on each figure). The banner and the
 *  empty line come from the server too. */
export function panelGroups(body, ids) {
  const rows = cardRows(body, ids)
  const by = g => rows.filter(r => r.group === g)
  const panel = (body && body.panel) || {}
  return {
    measured: by('measured'), needsContent: by('needs_content'), notRecorded: by('not_recorded'),
    banner: panel.banner || null,
    empty: rows.length > 0 && !rows.some(r => r.group === 'measured'),
    emptyLine: panel.empty_line || 'Nothing is measured in this window yet.',
  }
}
