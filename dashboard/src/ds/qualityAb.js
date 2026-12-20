// Plain-language view helpers for the compression-quality harness. Every number comes from the server (Rust maths);
// nothing here computes a statistic.
export const VERDICT_TEXT = {
  safe: 'No loss beyond tolerance shown',
  loss: 'Quality loss beyond tolerance',
  not_shown_safe: 'Quality not shown safe',
  too_few: 'Too few tasks to say',
}
export const VERDICT_TONE = { safe: 'ok', loss: 'bad', not_shown_safe: 'warn', too_few: 'muted' }
export const AGREEMENT_TEXT = {
  judge_ok: 'Judge agrees with people often enough to use',
  needs_human_review: 'Judge disagrees with people: needs human review',
  too_few_labels: 'Not enough human labels yet',
}
export const CORRELATION_TEXT = {
  tracks_quality: 'The cheap overlap score tracks measured quality',
  heuristic_only: 'The cheap overlap score is a heuristic only: it does not track measured quality',
}
export const TEST_RUN_NOTE = 'Offline test run on a stub model: it shows the harness works, not how good any real model is.'

export const verdictText = v => VERDICT_TEXT[v] || 'Unknown'
export const verdictTone = v => VERDICT_TONE[v] || 'muted'

// A missing value is a dash, never 0.
export function points(v) {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '—'
  return `${v > 0 ? '+' : ''}${v.toFixed(1)} points`
}
export function interval(l) {
  if (!l || typeof l.ci_low !== 'number') return '—'
  return `${l.ci_low.toFixed(1)} to ${l.ci_high.toFixed(1)}`
}
export function savedPerPoint(l) {
  const v = l && l.tokens_saved_per_point_lost
  return typeof v === 'number' ? `${Math.round(v).toLocaleString('en-US')} tokens saved per point lost` : 'no quality lost'
}
// Which runs to list: test runs only when asked.
export const runsUrl = includeTest => `/api/quality-ab/runs${includeTest ? '?include_test=true' : ''}`

// ---- "Run a quality check" form. The server decides everything that matters (caps, keys, validity); these helpers only
// shape the request and give early plain-language hints.
export const LEVEL_TEXT = {
  O1: 'Level O1 (lighter compression)',
  O2: 'Level O2 (stronger compression)',
}
export const STUB_FAMILY = { id: 'stub', label: 'Offline test (no model, no cost)', available: true, judge_available: true }
export const defaultForm = options => ({
  levels: ['O1', 'O2'],
  family: 'stub',
  k: 3,
  spendCap: Math.min(5, (options && options.limits && options.limits.run_cap_usd) || 5),
  judge: false,
})
export function familyChoices(options) {
  return [STUB_FAMILY, ...((options && options.families) || [])]
}
export function selectedFamily(form, options) {
  return familyChoices(options).find(f => f.id === form.family) || null
}
// '' when the form can be sent; otherwise the plain reason.
export function formProblem(form, options) {
  if (!form.levels.length) return 'Pick at least one compression level.'
  const fam = selectedFamily(form, options)
  if (!fam || !fam.available) return 'That model is not set up on the server yet.'
  const k = Number(form.k)
  const maxK = (options && options.max_samples) || 5
  if (!Number.isInteger(k) || k < 1 || k > maxK) return `Samples must be a whole number from 1 to ${maxK}.`
  const cap = Number(form.spendCap)
  if (form.family !== 'stub' && !(cap > 0)) return 'Set a spend cap above zero.'
  if (form.judge && !fam.judge_available) return 'The judge needs the harness key and the other Claude tier set up on the server.'
  return ''
}
export function runPayload(form) {
  return { levels: form.levels, family: form.family, k: Number(form.k), spend_cap_usd: Number(form.spendCap), judge: !!form.judge }
}
export function toggleLevel(levels, level) {
  const next = levels.includes(level) ? levels.filter(l => l !== level) : [...levels, level]
  return ['O1', 'O2'].filter(l => next.includes(l))
}
export function usd(v) {
  return typeof v === 'number' && Number.isFinite(v) ? `$${v.toFixed(2)}` : '-'
}
export function budgetText(b) {
  if (!b || typeof b.month_cap_usd !== 'number') return 'Budget not available.'
  const base = `${usd(b.month_spent_usd)} of ${usd(b.month_cap_usd)} used this month (${usd(b.month_left_usd)} left), at most ${usd(b.run_cap_usd)} per check.`
  return b.blocked ? `${base} The monthly budget is used up: new real checks are blocked.` : base
}

// ---- Blind review: the person sees two answers in an order they cannot map to a level, and picks A, B or a tie.
export const LABEL_CHOICES = [
  { value: 'A', text: 'A is better' },
  { value: 'B', text: 'B is better' },
  { value: 'same', text: 'Tie' },
]
export const labelPayload = (item, value) => ({ pair_id: item.id, label: value, labeller: 'owner' })
export const queueUrl = runId => `/api/quality-ab/review-queue?run_id=${encodeURIComponent(runId)}`
export const withoutItem = (queue, id) => queue.filter(i => i.id !== id)
