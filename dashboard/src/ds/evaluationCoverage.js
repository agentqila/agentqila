// Pure helpers for Settings > Evaluation > Coverage and the pipeline status card (GET/PUT /api/settings/evaluation/coverage,
// GET /api/eval/pipeline/status, GET /api/eval/jobs). The server (Rust) validates and decides every gate and every figure;
// nothing here decides an allowance. The words are plain on purpose: what runs, what it costs, why something did not run.

export const MODES = ['off', 'sample', 'budget', 'all']
export const MODE_LABEL = { off: 'Off', sample: 'Sample', budget: 'Budget', all: 'Everything' }
export const MODE_TEXT = {
  off: 'No run is evaluated by a judge. Mechanical and heuristic figures are still shown.',
  sample: 'A fraction of finished runs, picked by a fixed hash so a metric at 10% is a subset of itself at 20%. Failed runs and a minimum per agent can be added.',
  budget: 'Every finished run is queued; evaluation continues until the money for the day or month is used. What is left is recorded as skipped for budget.',
  all: 'Every eligible finished run. Needs a spend ceiling, or your explicit confirmation to run without one after reading the estimate.',
}
export const PRIORITY_LABEL = { newest_first: 'Newest runs first', failures_first: 'Failed runs first', stratified: 'Spread across agents' }
export const OVERRIDE_LABEL = { inherit: 'Same as workspace', off: 'Off', sample: 'Sample', budget: 'Budget', all: 'Everything' }
export const EVIDENCE_LABEL = { input: 'the question', response: 'the answer', retrieval_context: 'retrieved context', plan: 'a stored plan', tool_calls: 'tool calls' }
export const SETTING_NAMES = ['coverage_mode', 'coverage_sample_rate', 'min_per_agent', 'always_include_failed', 'budget_daily_usd', 'budget_monthly_usd',
  'budget_priority', 'no_ceiling_confirmed', 'no_ceiling_ack_usd', 'coverage_metrics', 'metric_overrides', 'worker_concurrency', 'rate_limit_per_min', 'queue_max_age_s']

export const itemsByName = view => Object.fromEntries(((view && view.items) || []).map(i => [i.name, i]))
const saved = view => (view && view.values) || {}

/** Values as shown: the draft over what the server resolved (`view.values` already includes a preview, if one was asked for). */
export function current(view, draft) {
  return { ...saved(view), ...(draft || {}) }
}

/** Only the settings the user changed, as the PUT body wants them (strings). */
export function draftChanges(view, draft) {
  const base = (view && view.items ? Object.fromEntries(view.items.map(i => [i.name, i.value])) : {})
  const out = {}
  for (const [k, val] of Object.entries(draft || {})) {
    if (String(val) !== String(base[k] ?? '')) out[k] = String(val)
  }
  return out
}

export function parseOverrides(raw) {
  try { const o = JSON.parse(raw || '{}'); return o && typeof o === 'object' ? o : {} } catch (_) { return {} }
}

/** Rewrite the overrides JSON with one metric's override set (an `inherit` row without a rate is dropped). */
export function withOverride(raw, metric, patch) {
  const all = parseOverrides(raw)
  const next = { ...(all[metric] || {}), ...patch }
  if ((next.coverage || 'inherit') === 'inherit' && (next.sample_rate == null || next.sample_rate === '')) delete all[metric]
  else {
    all[metric] = { coverage: next.coverage || 'inherit' }
    if (next.sample_rate !== '' && next.sample_rate != null && next.coverage === 'sample') all[metric].sample_rate = Number(next.sample_rate)
  }
  return JSON.stringify(all)
}

export const selectedMetrics = cur => String(cur.coverage_metrics || '').split(',').filter(Boolean)

/** The override choices a metric may take under the workspace mode: narrower or equal only (the server refuses the rest). */
export function overrideChoices(view, mode) {
  const order = (view && view.override_modes) || ['inherit', 'off', 'sample', 'budget', 'all']
  const rank = { off: 0, sample: 1, budget: 2, all: 3 }
  return order.filter(m => m === 'inherit' || m === 'off' || (rank[m] ?? 9) <= (rank[mode] ?? -1))
}

export const hasCeiling = cur => Number(cur.budget_daily_usd || 0) > 0 || Number(cur.budget_monthly_usd || 0) > 0
export const usd = n => (n == null || Number.isNaN(Number(n)) ? 'not known' : `$${Number(n).toFixed(Number(n) !== 0 && Math.abs(Number(n)) < 1 ? 3 : 2)}`)

/** Whether saving needs the confirmation dialog: switching to Everything, or Everything with no spend ceiling. */
export function needsConfirm(view, draft) {
  const ch = draftChanges(view, draft)
  const cur = current(view, draft)
  return cur.coverage_mode === 'all' && ('coverage_mode' in ch || 'budget_daily_usd' in ch || 'budget_monthly_usd' in ch)
}

/** The lines of the confirmation: what will run, what it costs, whether a ceiling holds it. */
export function confirmLines(view, draft) {
  const cur = current(view, draft)
  const est = (view && view.estimate) || {}
  const lines = [
    { k: 'What runs', t: 'Every eligible finished run is judged for the selected metrics. Privacy gates still decide eligibility: Sealed and Encrypted content, clients that store no content and runs without the needed evidence are skipped and cost nothing.' },
    { k: 'Estimate', t: est.error ? est.error : (est.headline || 'No estimate yet.') },
  ]
  if (hasCeiling(cur)) lines.push({ k: 'Spend ceiling', t: `${Number(cur.budget_daily_usd) > 0 ? `${usd(cur.budget_daily_usd)} a day` : ''}${Number(cur.budget_daily_usd) > 0 && Number(cur.budget_monthly_usd) > 0 ? ' and ' : ''}${Number(cur.budget_monthly_usd) > 0 ? `${usd(cur.budget_monthly_usd)} a month` : ''}. Jobs past it are recorded as skipped for budget.` })
  else lines.push({ k: 'No spend ceiling', t: `You are turning evaluation on for every run without a ceiling. ${est.headline || 'There is no estimate yet.'} It grows with traffic and nothing will stop it.` })
  return lines
}

/** The extra values a no-ceiling confirmation saves: the confirmation and the estimate that was read (rounded up to the cent). */
export function noCeilingValues(view) {
  const e = view && view.estimate && view.estimate.usd_per_day
  return { no_ceiling_confirmed: 'on', no_ceiling_ack_usd: String(Math.ceil((Number(e) || 0) * 100) / 100) }
}

/** Why saving is not offered yet (the form's own checks; the server's refusals are in `view.errors`). */
export function draftProblem(view, draft) {
  const cur = current(view, draft)
  if (cur.coverage_mode === 'sample' && !(Number(cur.coverage_sample_rate) > 0)) return 'A sample rate of 0 evaluates nothing: pick Off, or a rate above 0.'
  if (cur.coverage_mode === 'budget' && !hasCeiling(cur)) return 'Budget coverage needs an amount per day or per month.'
  if (cur.coverage_mode !== 'off' && !selectedMetrics(cur).length) return 'Choose at least one metric.'
  return ''
}

// ---- pipeline status -------------------------------------------------------------------------------------------------

export function ageText(s) {
  if (s == null) return '-'
  const n = Math.round(Number(s))
  if (n < 90) return `${n} s`
  if (n < 5400) return `${Math.round(n / 60)} min`
  return `${(n / 3600).toFixed(1)} h`
}

export const STATE_LABEL = {
  skipped_coverage_off: 'Coverage off', skipped_metadata: 'Judging not on content', skipped_sealed: 'Sealed content', skipped_encrypted: 'Encrypted content',
  skipped_no_content: 'No readable content', skipped_not_measurable: 'Evidence missing', skipped_too_large: 'Too large', skipped_budget: 'Budget used',
  skipped_backpressure: 'Backlog', failed: 'Failed', dead: 'Gave up',
}

/** A healthy / waiting / paused verdict for the card's headline, in one sentence. */
export function pipelineHeadline(st) {
  if (!st) return ''
  if (st.not_running_because) return `Not running: ${st.not_running_because}`
  if (st.pause_reason) return `Paused: ${st.pause_reason}`
  const q = st.queue || {}
  if (q.oldest_age_s != null && q.max_age_s && q.oldest_age_s > q.max_age_s) return `Backlog: the oldest job has waited ${ageText(q.oldest_age_s)}; older low-priority jobs are being skipped to catch up.`
  const p50 = st.time_to_score_s && st.time_to_score_s.p50
  if (p50 != null) return `Healthy: half of the runs are scored within ${ageText(p50)} of finishing.`
  return q.depth ? `Working through ${q.depth} queued job${q.depth === 1 ? '' : 's'}.` : 'Waiting for runs to finish.'
}

export function pipelineTone(st) {
  if (!st) return 'neutral'
  if (st.not_running_because) return 'neutral'
  if (st.pause_reason) return 'warn'
  const q = st.queue || {}
  return q.oldest_age_s != null && q.max_age_s && q.oldest_age_s > q.max_age_s ? 'warn' : 'ok'
}

// ---- one run's quality tab ---------------------------------------------------------------------------------------------

const SCORE_METRICS = { faithfulness: ['faithfulness'], completeness: ['task_completion', 'conversation_completeness'] }

/** One row per selected metric: `{id, label, status: queued|scored|skipped|failed|none, text, score}`. */
export function runRows(d, labels) {
  if (!d) return []
  const jobs = Object.fromEntries((d.jobs || []).map(j => [j.metric, j]))
  return (d.selected || []).map(id => {
    const unit = (d.units || {})[id] || id
    const j = jobs[unit]
    const label = (labels && labels[id]) || id
    if (!j) return { id, label, status: 'none', text: d.coverage_mode === 'off' ? 'Not evaluated: coverage is off.' : 'Not picked by the coverage setting for this run.', score: null }
    if (j.state === 'queued' || j.state === 'claimed') {
      return { id, label, status: 'queued', text: j.attempts > 0 && j.reason ? `Queued, retrying (${j.reason})` : 'Queued', score: null }
    }
    if (j.state === 'done') {
      const names = SCORE_METRICS[unit] || [unit]
      const sc = (d.scores || []).filter(s => names.includes(s.metric) && s.score != null)
      const unscored = (d.scores || []).find(s => names.includes(s.metric) && s.score == null)
      if (sc.length) return { id, label, status: 'scored', text: 'Scored', metric: sc[0].metric, score: sc.length === 1 ? sc[0].score : sc.reduce((a, s) => a + s.score, 0) / sc.length }
      return { id, label, status: 'skipped', text: `Not scored: ${unscored ? (unscored.unscored_code || 'no score') : 'no score'}`, score: null }
    }
    if (j.state === 'failed' || j.state === 'dead') return { id, label, status: 'failed', text: `Failed: ${j.reason || j.state}`, score: null }
    return { id, label, status: 'skipped', text: `Skipped: ${j.reason || STATE_LABEL[j.state] || j.state}`, score: null }
  })
}
