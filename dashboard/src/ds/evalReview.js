// View helpers for datasets and human review (evaluation v2, E3). Every figure arrives from the server (Rust decides the
// gates, the statuses and kappa); nothing here computes a statistic or a policy. This file only words things, validates a
// form before it is sent, and maps keys to actions.

export const MODES = [
  ['golden', 'Approve goldens'],
  ['label', 'Label outputs'],
  ['disagreements', 'Disagreements'],
  ['agreement', 'Judge agreement'],
]

export const MAX_TRACES = 200
export const MAX_CASES_PER_CALL = 50
export const MAX_CASES_PER_DATASET = 200

const finite = v => typeof v === 'number' && Number.isFinite(v)
export const usd = v => (finite(v) ? `$${v < 0.01 && v > 0 ? v.toFixed(5) : v.toFixed(v >= 1 ? 2 : 4)}` : '—')

// ---- create a dataset from traces ---------------------------------------------------------------------------------------

export const TIER_TITLES = { metadata: 'Metadata tier', content: 'Content tier' }
export const TIER_BODIES = {
  metadata: 'Built from what was recorded about each run: the tool calls in order, the outcome, error classes, the plan counts when a plan was recorded, a size class of the input. No prompt or answer text is copied. Always available.',
  content: 'Also copies the user request from the stored text, with secrets and personal data replaced first. A person writes the expected answer. Only allowed when this workspace judges content (Settings > Evaluation); a run whose client keeps no content, or whose text is not stored readable, is skipped.',
}

// What the dialog offers per tier from GET /api/eval/review/options: `allowed` and, when not, the exact reasons the gate gave.
export function tierChoices(options) {
  const t = (options && options.tiers) || {}
  const content = t.content || {}
  return [
    { id: 'metadata', title: TIER_TITLES.metadata, body: TIER_BODIES.metadata, allowed: true, reasons: [] },
    { id: 'content', title: TIER_TITLES.content, body: TIER_BODIES.content, allowed: !!content.allowed,
      reasons: content.allowed ? [] : (content.reasons && content.reasons.length ? content.reasons : [`The judging switch is ${content.mode || 'off'}; content is only copied when it is content.`]) },
  ]
}

export function defaultDatasetName(now = new Date()) {
  const p = n => String(n).padStart(2, '0')
  return `traces-${now.getUTCFullYear()}${p(now.getUTCMonth() + 1)}${p(now.getUTCDate())}-${p(now.getUTCHours())}${p(now.getUTCMinutes())}`
}

export function fromTracesBody(f) {
  const name = String(f.name || '').trim()
  if (!name) return { error: 'Name the dataset.' }
  if (name.length > 120) return { error: 'The name is at most 120 characters.' }
  const n = Number(f.n)
  if (!Number.isInteger(n) || n < 1 || n > MAX_TRACES) return { error: `Runs to sample: a whole number from 1 to ${MAX_TRACES}.` }
  const hours = Number(f.hours)
  if (!Number.isInteger(hours) || hours < 1 || hours > 24 * 90) return { error: 'Time window: 1 hour to 90 days.' }
  if (!['metadata', 'content'].includes(f.tier)) return { error: 'Choose a tier.' }
  return { body: { name, tier: f.tier, n, hours, clients: f.client ? [f.client] : [], agent: f.agent || '', failed_only: !!f.failed_only } }
}

export function fromTracesResult(r) {
  if (!r) return ''
  const sk = Object.entries(r.skipped || {}).filter(([, n]) => n > 0).map(([k, n]) => `${n} ${k.replace(/_/g, ' ')}`)
  const head = r.added === 0 ? 'Nothing new was added' : `Added ${r.added} draft item${r.added === 1 ? '' : 's'} to ${r.name}`
  return `${head} (${r.candidates} recent run${r.candidates === 1 ? '' : 's'} had recorded structure, ${r.sampled} sampled)${sk.length ? `; skipped: ${sk.join(', ')}` : ''}. Drafts need approval before a run can use them.`
}

// ---- generate cases ------------------------------------------------------------------------------------------------------

export function parseTools(text) {
  // one tool per line: `name arg1 arg2`
  return String(text || '').split('\n').map(l => l.trim()).filter(Boolean).map(l => {
    const [name, ...args] = l.split(/[\s,]+/)
    return { name, args }
  })
}

export function generateBody(f, extra = {}) {
  const name = String(f.name || '').trim()
  if (!name) return { error: 'Name the dataset.' }
  const n = Number(f.n)
  if (!Number.isInteger(n) || n < 1 || n > MAX_CASES_PER_CALL) return { error: `Cases: a whole number from 1 to ${MAX_CASES_PER_CALL} per call.` }
  const tools = parseTools(f.tools)
  if (!['template', 'judge_llm'].includes(f.engine)) return { error: 'Choose an engine.' }
  if (f.engine === 'template' && tools.length === 0) return { error: 'The template engine needs at least one tool (one per line: name, then its arguments).' }
  if (tools.length === 0 && !String(f.description || '').trim()) return { error: 'Describe the agent or list its tools.' }
  const seed = f.seed === '' || f.seed == null ? 1 : Number(f.seed)
  if (!Number.isInteger(seed)) return { error: 'The seed is a whole number.' }
  const body = { name, engine: f.engine, n, seed, target: { description: String(f.description || ''), tools, source_text: String(f.source || '') }, ...extra }
  if (f.engine === 'judge_llm' && f.confirm) body.spend = { confirm: true, max_usd: Number(f.max_usd) }
  return { body }
}

// The price line of the model engine: what it would cost at most, the cap and what is left today. Honest about unknowns.
export function estimateLine(p) {
  if (!p) return ''
  if (p.engine === 'template') return 'No cost: the template engine uses no model.'
  const e = p.estimate || {}
  if (!(e.estimate_usd > 0)) return 'The cost cannot be shown until the judge price is known (Settings > Evaluation).'
  return `At most ${usd(e.estimate_usd)} for ${e.calls} call${e.calls === 1 ? '' : 's'} to ${p.model || 'the judge model'}; this call is capped at ${usd(p.cap_usd)} (${usd(p.left_today_usd)} left of today's cap).`
}

export function generateResult(r) {
  if (!r) return ''
  const cost = r.engine === 'judge_llm' ? ` Spent ${usd(r.spend_usd)} in ${r.calls} call${r.calls === 1 ? '' : 's'}${r.stopped ? ` (stopped: ${r.stopped.replace(/_/g, ' ')})` : ''}.` : ' No cost.'
  const short = r.exhausted ? ' The templates had no more distinct cases for this target.' : ''
  return `Added ${r.added} draft case${r.added === 1 ? '' : 's'} to ${r.name} (${r.items} item${r.items === 1 ? '' : 's'} in the dataset).${cost}${short} Drafts need approval before a run can use them.`
}

// ---- the review queue ---------------------------------------------------------------------------------------------------------

export function progress(p) {
  const done = (p && p.done) || 0
  const total = (p && p.total) || 0
  return { done, total, pct: total > 0 ? Math.round((done / total) * 100) : 0, text: total ? `${done} of ${total} reviewed` : 'Nothing to review' }
}

export const REFUSALS = {
  claimed_by_other: 'Someone else is working on this item. It frees up 15 minutes after they claimed it.',
  assigned_to_other: 'This item is reserved for another reviewer.',
  already_labelled: 'This output already has the label it needs.',
  already_labelled_by_you: 'You already labelled this output.',
  skipped_by_you: 'You set this item aside.',
  reason_required: 'Write a one-line reason for your label.',
  dataset_full: 'This dataset already holds the most generated items it may.',
}
export const refusalText = r => (r && (REFUSALS[r.error] || r.message || r.error)) || 'The request was refused.'

// Keyboard: j / k move, 1-5 label a 1-5 item, p / f pass and fail a pass/fail item, a / x approve / reject a golden, s skips.
export function keyAction(key, ctx = {}) {
  const k = String(key || '').toLowerCase()
  if (k === 'j' || k === 'arrowdown') return { type: 'next' }
  if (k === 'k' || k === 'arrowup') return { type: 'prev' }
  if (k === 's') return { type: 'skip' }
  if (ctx.mode === 'golden') {
    if (k === 'a') return { type: 'approve' }
    if (k === 'x') return { type: 'reject' }
    return null
  }
  if (ctx.mode === 'label') {
    if (ctx.kind === 'ordinal' && /^[1-5]$/.test(k)) return { type: 'label', value: Number(k) }
    if (ctx.kind !== 'ordinal' && k === 'p') return { type: 'label', value: 1 }
    if (ctx.kind !== 'ordinal' && k === 'f') return { type: 'label', value: 0 }
  }
  return null
}

export const SHORTCUTS = {
  golden: 'j / k next and previous, a approve, x reject, s skip',
  label: 'j / k next and previous, p pass, f fail (or 1-5 on a 1-5 scale), s skip; write the reason first',
  disagreements: 'j / k next and previous',
}

export function labelText(kind, value) {
  if (kind === 'ordinal') return `${value} of 5`
  return value === 1 ? 'pass' : 'fail'
}

// What a golden draft shows in the queue: its tier and the facts it was built from.
export function goldenFacts(it) {
  const m = it.metadata || {}
  const facts = []
  if (it.tier === 'metadata') {
    facts.push(`outcome: ${m.outcome || 'unknown'}`)
    facts.push(`tools in order: ${(it.expected_tools || []).length ? it.expected_tools.join(' → ') : 'none recorded'}`)
    if (m.errors && m.errors.failed_steps) facts.push(`${m.errors.failed_steps} failed step${m.errors.failed_steps === 1 ? '' : 's'} (${(m.errors.classes || []).join(', ') || 'class not recorded'})`)
    if (m.plan) facts.push(`plan: ${m.plan.completed ?? '?'} of ${m.plan.items ?? '?'} items done`)
    if (m.input_class) facts.push(`input size: ${m.input_class}`)
  } else if (it.tier === 'synthetic') {
    facts.push(`expected tools: ${(it.expected_tools || []).length ? it.expected_tools.join(' → ') : 'none (it should ask first)'}`)
    if (m.perturbation && m.perturbation !== 'none') facts.push(`trap: ${String(m.perturbation).replace(/_/g, ' ')}`)
  } else if (it.tier === 'content') {
    facts.push(`outcome: ${m.outcome || 'unknown'}`)
    facts.push(`tools in order: ${(it.expected_tools || []).length ? it.expected_tools.join(' → ') : 'none recorded'}`)
  }
  return facts
}

export function provenanceLine(it) {
  const p = it.provenance || {}
  if (p.generator) return `generated by ${p.generator}${p.model ? ` (${p.model})` : ''}${p.seed != null ? `, seed ${p.seed}` : ''}${p.version ? `, ${p.version}` : ''}, cost ${usd(p.cost_usd || 0)}`
  if (p.run_id) return `from run ${String(p.run_id).slice(0, 8)}${p.trace_id ? `, trace ${String(p.trace_id).slice(0, 8)}` : ''}, sampled ${(p.sampled_at || '').slice(0, 16).replace('T', ' ')} by ${p.sampled_by || 'unknown'}`
  return ''
}

// ---- calibration view ----------------------------------------------------------------------------------------------------

export function confusionGrid(confusion, kind) {
  const labels = kind === 'ordinal' ? [1, 2, 3, 4, 5] : [0, 1]
  const at = (j, h) => ((confusion || []).find(c => c.judge === j && c.human === h) || {}).count || 0
  return { labels, rows: labels.map(j => ({ judge: j, cells: labels.map(h => ({ human: h, n: at(j, h) })) })) }
}

export function calibrationRows(view) {
  return ((view && view.groups) || []).map(g => ({ key: `${g.metric}|${g.rubric_version}|${g.judge_model}`, metric: g.metric, judge: g.judge_model, version: g.rubric_version,
    n: g.n, kappa: g.kappa, agreement: g.raw_agreement, status: g.status, grid: confusionGrid(g.confusion, g.kind || (g.confusion || []).some(c => c.judge > 1 || c.human > 1) ? 'ordinal' : 'binary') }))
}
