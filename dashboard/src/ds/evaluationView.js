// View models of the Evaluation page. Runtime: /api/evaluation (+ /api/quality-alerts). Experiment: the existing A/B
// Tests (/api/ab-tests) and Datasets (/api/datasets/:id/compare) data; nothing new is invented, and the verdict is a
// plain threshold rule on the means that the page labels as such (it is not a significance test).
const fin = (x) => typeof x === 'number' && Number.isFinite(x)
const arr = (x) => (Array.isArray(x) ? x : [])

export const MIN_SAMPLES = 10        // per variant, below this the verdict is 'not enough data'
export const NO_DIFFERENCE_BELOW = 0.02  // |difference of mean scores| under this reads 'no difference'

/** Words for one bucket of the distribution, so the bars never rely on colour. */
const BUCKET_WORD = ['very low', 'low', 'middle', 'good', 'high']

export function distributionRows(dist) {
  const rows = arr(dist)
  const total = rows.reduce((s, r) => s + (fin(r.count) ? r.count : 0), 0)
  return rows.map((r, i) => ({ label: r.label, count: r.count || 0, share: total ? Math.round(((r.count || 0) / total) * 100) : 0, word: BUCKET_WORD[i] || '' }))
}

/** Per-agent rows with the gap to the overall mean; an agent below the mean by more than 0.05 is flagged in words. */
export function agentRows(byAgent, avg) {
  return arr(byAgent).map((a) => {
    const gap = fin(a.avg_score) && fin(avg) ? a.avg_score - avg : null
    return { agent: a.agent_id || '(no agent id)', scored: a.scored || 0, score: a.avg_score, basis: 'rules (CBE)', gap,
      flag: gap !== null && gap < -0.05 ? 'below average' : gap !== null && gap > 0.05 ? 'above average' : 'near average' }
  })
}

/** The tiles and guide texts of Runtime mode. */
export function runtimeModel(ev, alerts) {
  if (!ev || typeof ev !== 'object') return null
  const scored = ev.scored || 0
  const calls = ev.calls || 0
  const drift = Array.isArray(alerts) ? alerts : Array.isArray(ev.drift_alerts) ? ev.drift_alerts : null
  const agents = new Set(arr(drift).map((a) => a.agent_id))
  const k = ev.kinds || { deterministic: scored, judge: 0 }
  return {
    avg: fin(ev.avg_score) && scored ? ev.avg_score : null,
    coverage: calls ? `scored ${scored.toLocaleString('en-US')} of ${calls.toLocaleString('en-US')} calls (${Math.round(ev.coverage_pct || 0)}%)` : 'no LLM calls in this range',
    unscored: Math.max(calls - scored, 0),
    driftAgents: drift === null ? null : agents.size,
    drift: drift === null ? [] : drift,
    kindsText: `Deterministic (CBE rules): ${(k.deterministic || 0).toLocaleString('en-US')}. LLM judge: ${k.judge ? k.judge.toLocaleString('en-US') : 'none recorded'}. All scores are estimates.`,
    distribution: distributionRows(ev.distribution),
    agents: agentRows(ev.by_agent, ev.avg_score),
    empty: scored === 0,
  }
}

const mean = (a) => (a.length ? a.reduce((s, x) => s + x, 0) / a.length : null)
const pickNums = (rows, key) => arr(rows).map((r) => r[key]).filter(fin)

/** 'B better' | 'A better' | 'no difference' | 'not enough data' for two variants given as {mean, n}. `higher`
 * = which side is named when its mean is higher (variants are labelled by the caller). */
export function verdict(a, b, { minN = MIN_SAMPLES, tol = NO_DIFFERENCE_BELOW } = {}) {
  if (!a || !b || !fin(a.mean) || !fin(b.mean) || (a.n || 0) < minN || (b.n || 0) < minN) return 'not enough data'
  const d = b.mean - a.mean
  if (Math.abs(d) < tol) return 'no difference'
  return d > 0 ? 'B better' : 'A better'
}

/** Variants of the A/B Tests list (A = AgentQila on, B = passthrough): mean score, sample, delta vs control B,
 * mean tokens and latency. Rows from /api/ab-tests (a_overall, b_overall, a_time_ms, b_time_ms, a_input_tokens, b_total_tokens). */
export function abExperiment(tests) {
  const rows = arr(tests)
  const mk = (name, what, pre) => {
    const scores = pickNums(rows, `${pre}_overall`)
    const times = pickNums(rows, `${pre}_time_ms`).filter((x) => x > 0)
    const tokens = pickNums(rows, pre === 'a' ? 'a_input_tokens' : 'b_total_tokens')
    return { id: pre.toUpperCase(), name, what, n: scores.length, mean: mean(scores), latencyMs: mean(times), tokens: mean(tokens) }
  }
  const control = mk('B', 'Passthrough (control)', 'b')
  const variant = mk('A', 'AgentQila on', 'a')
  const v = verdict(control, variant)  // 'B better' here would mean the variant; relabel below
  const text = v === 'B better' ? 'AgentQila on scores higher' : v === 'A better' ? 'Passthrough scores higher' : v
  return {
    n: rows.length, control, variant,
    delta: fin(control.mean) && fin(variant.mean) ? variant.mean - control.mean : null,
    verdict: text,
    note: 'Rule: needs at least ' + MIN_SAMPLES + ' tests per variant; a score difference under ' + NO_DIFFERENCE_BELOW + ' reads as no difference. Not a significance test.',
  }
}

/** Dataset runs (one per level) as variants; sample = the dataset's rows. Quality is avg_quality (CBE). */
export function datasetVariants(runs, rowCount) {
  const rs = arr(runs)
  const control = rs.find((r) => r.level === 'O0') || null
  const ctrlMean = control && control.aggregate ? control.aggregate.avg_quality : null
  return rs.map((r) => {
    const q = r.aggregate ? r.aggregate.avg_quality : null
    return {
      id: r.id, level: r.level, mean: fin(q) ? q : null, n: rowCount || 0, ratio: r.aggregate ? r.aggregate.avg_ratio : null,
      inputTokens: r.aggregate ? r.aggregate.total_input : null,
      delta: control && r.id !== control.id && fin(q) && fin(ctrlMean) ? q - ctrlMean : null,
      verdict: control && r.id !== control.id ? verdict({ mean: ctrlMean, n: rowCount || 0 }, { mean: q, n: rowCount || 0 }) : 'control',
    }
  })
}

/** Promote / Stop: the dashboard has no endpoint that promotes or stops an experiment, so both are disabled. */
export const EXPERIMENT_ACTIONS = [
  { id: 'promote', label: 'Promote winner', allowed: false, reason: 'no promote endpoint exists yet' },
  { id: 'stop', label: 'Stop experiment', allowed: false, reason: 'no stop endpoint exists yet (A/B tests run from the proxy and datasets run once)' },
]

// ── Wireframe completeness additions (2026-11-02) ─────────────────────────────────────────────────────────────

/** Mean and the half-width of a 95% interval (normal approximation, 1.96 * sd / sqrt(n)); ci is null below 2 values. */
export function meanCi(values) {
  const v = arr(values).filter(fin)
  if (!v.length) return { n: 0, mean: null, ci: null }
  const m = v.reduce((s, x) => s + x, 0) / v.length
  if (v.length < 2) return { n: v.length, mean: m, ci: null }
  const sd = Math.sqrt(v.reduce((s, x) => s + (x - m) ** 2, 0) / (v.length - 1))
  return { n: v.length, mean: m, ci: 1.96 * sd / Math.sqrt(v.length) }
}

/** Nearest-rank percentiles of a list of numbers; null when empty. */
export function percentiles(values) {
  const v = arr(values).filter(fin).sort((a, b) => a - b)
  if (!v.length) return null
  const at = (p) => v[Math.min(v.length - 1, Math.max(0, Math.ceil((p / 100) * v.length) - 1))]
  return { p50: at(50), p95: at(95), p99: at(99) }
}

/** Detail of the proxy A/B tests as two variants: control B (passthrough) and A (AgentQila on), each with a score
 * mean, sample, 95% interval, delta vs control, mean input tokens (dollars are not recorded) and latency percentiles
 * (ms), plus a verdict sentence that says whether the intervals overlap. */
export function abDetail(tests) {
  const rows = arr(tests)
  const mk = (id, name, pre, tokKey, control) => {
    const s = meanCi(pickNums(rows, `${pre}_overall`))
    return { id, name, control, ...s, tokens: mean(pickNums(rows, tokKey)), lat: percentiles(pickNums(rows, `${pre}_time_ms`).filter((x) => x > 0)) }
  }
  const ctl = mk('B', 'Passthrough (control)', 'b', 'b_total_tokens', true)
  const var1 = mk('A', 'AgentQila on', 'a', 'a_input_tokens', false)
  var1.delta = fin(var1.mean) && fin(ctl.mean) ? var1.mean - ctl.mean : null
  const v = abExperiment(rows)
  let why = 'Needs at least ' + MIN_SAMPLES + ' tests per variant.'
  if (v.verdict !== 'not enough data') {
    const overlap = fin(var1.ci) && fin(ctl.ci) ? Math.abs(var1.delta) <= var1.ci + ctl.ci : null
    why = `Score difference ${signedNum(var1.delta)}. ${overlap === null ? '' : overlap ? 'The 95% ranges overlap, so this may be chance.' : 'The 95% ranges do not overlap.'}`.trim()
  }
  return { variants: [ctl, var1], verdict: v.verdict, why, n: rows.length }
}
const signedNum = (d) => (fin(d) ? `${d > 0 ? '+' : d < 0 ? '-' : ''}${Math.abs(d).toFixed(3)}` : 'unknown')

/** The experiment list: the proxy A/B tests as one experiment, and one per dataset. Status is 'Recorded' (results exist);
 * pending / running / completed need an experiments record that does not exist yet. */
export function experimentList(tests, datasets) {
  const t = arr(tests)
  const rows = []
  if (t.length) {
    const d = abDetail(t)
    rows.push({ id: 'ab', name: 'AgentQila on vs passthrough', source: 'Proxy A/B tests', status: 'Recorded', calls: t.length,
      quality: fin(d.variants[1].mean) && fin(d.variants[0].mean) ? `${d.variants[1].mean.toFixed(2)} / ${d.variants[0].mean.toFixed(2)}` : null, winner: d.verdict })
  }
  for (const ds of arr(datasets)) rows.push({ id: `ds:${ds.id}`, dsId: ds.id, name: ds.name, source: 'Dataset', status: 'Recorded', calls: ds.row_count || 0, quality: null, winner: null, description: ds.description || '' })
  return rows
}

/** The four steps of 'From a runtime problem to a rule', with states that follow what really exists. */
export function runtimeFlow({ drifting, hasExperiments }) {
  return [
    { n: 1, title: 'Runtime drift', text: 'Quality fell for an agent against its own baseline.', state: drifting ? 'Detected' : 'No drift now' },
    { n: 2, title: 'Test a fix', text: 'Replay the affected traffic as an experiment.', state: hasExperiments ? 'Experiments exist' : 'No experiment yet' },
    { n: 3, title: 'Compare', text: 'Read the verdict and the 95% ranges in Experiment mode.', state: hasExperiments ? 'Results recorded' : 'Waiting for an experiment' },
    { n: 4, title: 'Promote', text: 'The winning variant becomes a runtime eval rule.', state: 'Not available yet', capture: 'eval.flow_rule' },
  ]
}

/** The share of checked (exact) and judge (estimate) scores, in whole percent; null when nothing was scored. */
export function basisShares(kinds) {
  const d = (kinds && kinds.deterministic) || 0
  const j = (kinds && kinds.judge) || 0
  const t = d + j
  return t ? { checked: Math.round((d / t) * 100), judge: Math.round((j / t) * 100) } : null
}

/** One sentence per drift alert for the banner: 'Average quality of <agent> fell from 0.91 to 0.82'. */
export function driftBanner(drift) {
  const a = arr(drift).filter((x) => fin(x.recent_avg) && fin(x.baseline_avg))
  if (!a.length) return null
  const worst = [...a].sort((x, y) => (x.recent_avg - x.baseline_avg) - (y.recent_avg - y.baseline_avg))[0]
  return { agent: worst.agent_id || 'an agent', from: worst.baseline_avg, to: worst.recent_avg, more: a.length - 1 }
}

export const SHADOW_SHARES = [1, 5, 10]
