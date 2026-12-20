// View helpers for the regression gate on the compare page (evaluation v2, E6). Every verdict, delta and interval is computed
// by the server (Rust); nothing here computes a statistic. Copy rules: a verdict is shown as a shape AND a word (never colour
// alone); "unchanged" says no significant change was found, never "equal"; a metric that cannot be compared says why; item
// ids and metric names only, no content.
import { interval, signed, score } from './evalView.js'

export const DEFAULT_TARGET = 'default'
export const PINNED = 'pinned'

export const VERDICT = {
  improved: { label: 'Improved', shape: '▲', tone: 'ok' },
  unchanged: { label: 'Unchanged', shape: '●', tone: 'muted' },
  regressed: { label: 'Regressed', shape: '▼', tone: 'bad' },
  not_enough_data: { label: 'Not enough data', shape: '◌', tone: 'warn' },
  not_comparable: { label: 'Not comparable', shape: '◇', tone: 'warn' },
}
export const verdictBadge = v => VERDICT[v] || { label: 'Unknown', shape: '?', tone: 'muted' }

export const OVERALL = {
  pass: { label: 'Gate passed', shape: '✔', tone: 'ok', hint: 'No metric got significantly worse.' },
  regressed: { label: 'Gate failed: regressed', shape: '✖', tone: 'bad', hint: 'A metric got significantly worse, or fell under its floor.' },
  not_comparable: { label: 'Gate failed: not comparable', shape: '◇', tone: 'warn', hint: 'The two runs cannot be compared like for like.' },
  not_enough_data: { label: 'Gate failed: not enough data', shape: '◌', tone: 'warn', hint: 'A required metric has too few items to say.' },
  capped: { label: 'Not decided: a run was capped', shape: '◌', tone: 'warn', hint: 'A run stopped at its spend cap, so it has partial results only.' },
}
export const overallBadge = v => OVERALL[v] || { label: 'Unknown', shape: '?', tone: 'muted', hint: '' }

export const REASON_TEXT = {
  significant_drop: 'a drop that is larger than chance and larger than the allowed regression',
  significant_gain: 'a gain that is larger than chance and larger than the effect size',
  change_below_effect_size: 'a real change, but smaller than the size that matters',
  within_noise: 'the change is small enough to be chance',
  not_confirmed: 'the interval leaves out zero, but the sign test (corrected for the metrics compared) does not confirm a change',
  no_difference: 'no item scored differently',
  too_few_items: 'too few items scored in both runs',
  judge_changed: 'the judge model or rubric version differs between the runs',
  dataset_mismatch: 'the runs used different dataset content',
  metric_missing_in_baseline: 'the baseline run has no scores for this metric',
  metric_missing_in_candidate: 'the candidate run has no scores for this metric',
  required_metric_missing: 'required by the policy but not scored',
  below_floor: 'the candidate mean is under the floor set in the policy',
  run_capped: 'a run stopped at its budget before it finished',
}
export const reasonText = code => REASON_TEXT[code] || code || ''

export const ITEM_REASON = { pass_to_fail: 'was passing, now failing', score_drop: 'score dropped', unscored_in_candidate: 'no longer scored in the candidate' }
export const itemReason = code => ITEM_REASON[code] || code

export function metricRow(m) {
  const b = verdictBadge(m.verdict)
  return {
    metric: m.metric,
    verdict: m.verdict,
    badge: b,
    base: score(m.base_mean),
    cand: score(m.cand_mean),
    delta: signed(m.delta),
    ci: interval(m.ci_low, m.ci_high),
    pairs: m.paired_n ?? 0,
    why: reasonText(m.reason),
    detail: m.detail || '',
    floor: m.floor_ok === false ? `under the floor ${m.floor}` : '',
    required: !!m.required,
    judge: m.judge_base && m.judge_base === m.judge_cand ? m.judge_base : '',
  }
}

// Regressed items of the metrics, ids only, with the link target of each (the candidate run).
export function regressedGroups(res) {
  return ((res && res.metrics) || []).filter(m => (m.regressed_items || []).length).map(m => ({
    metric: m.metric,
    total: m.regressed_items_total || m.regressed_items.length,
    items: m.regressed_items.map(i => ({ id: i.item_id, why: itemReason(i.reason), delta: signed(i.delta) })),
    more: Math.max(0, (m.regressed_items_total || 0) - m.regressed_items.length),
  }))
}

export function blockingReasons(res) {
  return ((res && res.reasons) || []).filter(r => r.blocking).map(r => ({ metric: r.metric, code: r.code, text: r.message }))
}

export function methodLine(res) {
  const m = res && res.method
  if (!m) return ''
  return `${m.test}; ${m.interval}; ${m.correction}; seed ${m.seed}.`
}

export function policyLine(res) {
  const p = res && res.policy
  if (!p) return ''
  return `Policy: at least ${p.min_items} paired items, effect size ${p.effect_size}, alpha ${p.alpha}${p.required_metrics && p.required_metrics.length ? `, required: ${p.required_metrics.join(', ')}` : ''}.`
}

// ---- requests -------------------------------------------------------------------------------------------------------
export const baselineUrl = (dataset, target = DEFAULT_TARGET) => `/api/eval/baseline?dataset=${encodeURIComponent(dataset)}&target=${encodeURIComponent(target)}`
export const gateUrl = format => (format && format !== 'json' ? `/api/eval/gate?format=${encodeURIComponent(format)}` : '/api/eval/gate')
export const gateBody = ({ dataset, target = DEFAULT_TARGET, baseline = PINNED, candidate }) => ({ dataset, target, baseline, candidate })
// The link of a regressed item: this page again with the candidate run and the item marked (shareable).
export const itemHref = (res, runId, itemId) => `?dataset=${encodeURIComponent((res.candidate && res.candidate.dataset_name) || '')}&candidate=${encodeURIComponent(runId)}&item=${encodeURIComponent(itemId)}#eval-compare`
export const pinBody = ({ dataset, target = DEFAULT_TARGET, runId }) => ({ dataset, target, run_id: runId })
export const DOWNLOADS = [['markdown', 'Download markdown', 'eval-gate.md'], ['junit', 'Download JUnit XML', 'eval-gate.xml']]

// Datasets that have runs, and the runs of one dataset (complete or capped ones can be compared; a failed run has no scores to gate).
export const datasetNames = runs => [...new Set((runs || []).map(r => r.dataset_name))].sort()
export const runsOf = (runs, dataset) => (runs || []).filter(r => r.dataset_name === dataset && !String(r.run_id).startsWith('prod-'))
export const runLabelText = r => `${r.dataset_version} | ${r.target_label || String(r.run_id).slice(0, 8)} | ${r.status}`

export function pinLine(pin) {
  if (!pin) return 'No baseline is pinned for this dataset yet. Pin a run you trust, and CI will gate every change against it.'
  return `Pinned baseline: run ${String(pin.run_id).slice(0, 8)} (${pin.target_label || 'no label'}), dataset ${pin.dataset_version || '-'}${pin.pinned_at ? `, pinned ${String(pin.pinned_at).slice(0, 10)}` : ''}${pin.pinned_by ? ` by ${pin.pinned_by}` : ''}.`
}

// Why Pin as baseline is unavailable (shown as text next to the button), or '' when it can be used.
export function pinBlock({ candidate, runs, pin, dataset }) {
  if (!dataset) return 'choose a dataset first'
  if (!candidate) return 'choose the run to pin as the candidate'
  const run = (runs || []).find(r => r.run_id === candidate)
  if (!run) return 'that run is not in the list'
  if (run.status !== 'complete') return 'only a complete run can be a baseline'
  if (pin && pin.run_id === candidate) return 'this run is already the pinned baseline'
  return ''
}

export const PIN_ERRORS = { 403: 'Pinning needs workspace admin.', 404: 'That run was not found in this workspace.', 422: 'That run cannot be a baseline.', 503: 'The change could not be audit-logged, so it was not applied.' }
export const pinError = status => PIN_ERRORS[status] || 'The baseline could not be saved.'
