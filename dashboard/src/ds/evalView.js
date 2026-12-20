// View helpers for outcome evaluation (plan 2026-11-07, Task 18). Every number is computed by the server (Rust); nothing here
// computes a statistic. Copy rules: a comparison inside the noise says "within noise", never "no change"; a judged score
// says who judged it and under which rubric; a CBE number says "estimate"; a missing value is a dash or "not measurable",
// never 0.

export const NOT_MEASURABLE = 'not measurable'
export const MIN_LABELS_DEFAULT = 30
export const KAPPA_BAR_DEFAULT = 0.6

export const VERDICT_TEXT = {
  better: 'Better',
  worse: 'Worse',
  within_noise: 'Within noise',
  too_few: 'Too few pairs to say',
}
export const VERDICT_TONE = { better: 'ok', worse: 'bad', within_noise: 'muted', too_few: 'muted' }
export const verdictText = v => VERDICT_TEXT[v] || 'Unknown'
export const verdictTone = v => VERDICT_TONE[v] || 'muted'

const finite = v => typeof v === 'number' && Number.isFinite(v)

// 0..1 scores are shown to three places; null / NaN / strings are "not measurable", never 0.
export const score = v => (finite(v) ? v.toFixed(3) : NOT_MEASURABLE)
export const percent = v => (finite(v) ? `${Math.round(v * 100)}%` : '—')
export const signed = v => (finite(v) ? `${v > 0 ? '+' : ''}${v.toFixed(3)}` : '—')
export const interval = (lo, hi) => (finite(lo) && finite(hi) ? `${lo.toFixed(3)} to ${hi.toFixed(3)}` : '—')
export const usd = v => (finite(v) ? `$${v.toFixed(v >= 1 ? 2 : 4)}` : '—')

// "judged by <model>, rubric <id> v<n>" for a judged score; reference checks and id-based metrics say what they are.
export function judgedLabel({ judge_model, rubric_id, rubric_version } = {}) {
  if (!judge_model) return 'reference checks only; no judge was used'
  if (judge_model === 'reference_check') return 'reference check (a mechanical comparison)'
  if (judge_model === 'tool_match') return 'tool calls compared with the expected ones'
  if (judge_model === 'retrieval_ids') return 'computed from retrieved chunk ids'
  return `judged by ${judge_model}, rubric ${rubric_id || '?'} v${rubric_version ?? '?'}`
}

// One line for a run: what judged it, and at what version.
export function runLabel(run) {
  if (!run) return ''
  return run.judge_model ? `judged by ${run.judge_model} (${run.judge_provider || 'provider unknown'})` : 'reference checks only; no judge was used'
}

export function aggregateRow(a) {
  return {
    metric: a.metric,
    mean: score(a.mean),
    ci: interval(a.ci_low, a.ci_high),
    scored: a.n,
    unscored: a.unscored,
    passRate: percent(a.pass_rate),
    note: a.n === 0 ? 'Nothing was scored, so there is no mean.' : (a.unscored ? `${a.unscored} could not be scored and are not in the mean.` : ''),
  }
}

export function comparisonRow(c) {
  const unpaired = (c.only_base || 0) + (c.only_cand || 0)
  return {
    metric: c.metric,
    verdict: verdictText(c.verdict),
    tone: verdictTone(c.verdict),
    delta: signed(c.mean_delta),
    ci: interval(c.ci_low, c.ci_high),
    pairs: c.paired_n,
    note: [unpaired ? `${unpaired} item(s) were in only one run and are not compared` : '', c.unscored_pairs ? `${c.unscored_pairs} pair(s) could not be scored` : '',
      c.verdict === 'within_noise' ? 'The difference is small enough to be chance.' : ''].filter(Boolean).join('. '),
  }
}

export function gateText(gate) {
  if (!gate) return ''
  const blocking = (gate.reasons || []).filter(r => r.blocking)
  if (gate.pass) return 'Gate passed'
  return `Gate failed: ${blocking.map(r => r.message).join('; ') || 'see the reasons'}`
}

// The cost line names the budget that was charged (E10); an unpriced judge is labelled unmetered, not free.
export function costLine(cost) {
  if (!cost) return ''
  const parts = [`Spent ${usd(cost.spend_usd)} of a ${usd(cost.cap_usd)} cap`, `charged to: ${cost.charged_to || 'unknown'}`]
  if (cost.unmetered_calls) parts.push(`${cost.unmetered_calls} judge call(s) had no price, so their cost is unknown (unmetered)`)
  return parts.join('; ')
}

export const STATUS_TEXT = { complete: 'Complete', capped: 'Stopped at its spend cap: partial results', running: 'Running', failed: 'Failed' }
export const statusText = s => STATUS_TEXT[s] || s || 'Unknown'

// ---- calibration -------------------------------------------------------------------------------------------------
export function calibrationText(g, bars = {}) {
  if (!g) return ''
  const min = bars.min_labels ?? MIN_LABELS_DEFAULT
  const bar = bars.kappa_bar ?? KAPPA_BAR_DEFAULT
  const agree = `raw agreement ${percent(g.raw_agreement)}, kappa ${finite(g.kappa) ? g.kappa.toFixed(2) : '—'}`
  if (g.status === 'judge_ok') return `Calibrated: ${agree} (${g.n} labels)`
  if (g.status === 'too_few_labels') return `Not yet calibrated: ${g.n} of ${min} labels needed (${agree})`
  if (g.status === 'needs_human_review') {
    const why = g.kappa_reason === 'no_variation' ? 'everyone gave the same label, so kappa is undefined' : `kappa is below ${bar}`
    return `Needs human review: ${why} (${agree}, ${g.n} labels)`
  }
  return 'Unknown'
}
export const calibrationTone = status => ({ judge_ok: 'ok', needs_human_review: 'warn', too_few_labels: 'muted' }[status] || 'muted')

// A judge with no labels at all has no group row: show the same "not yet calibrated" text.
export const uncalibrated = (min = MIN_LABELS_DEFAULT) => `Not yet calibrated: 0 of ${min} labels needed`

// ---- production scores and the client filter -----------------------------------------------------------------------
export function productionRows(data) {
  return ((data && data.groups) || []).map(g => ({
    key: `${g.client}|${g.agent}|${g.metric}`,
    client: g.client === '' ? '(unknown)' : g.client,
    agent: g.agent || '(none)',
    metric: g.metric,
    mean: score(g.mean),
    ci: interval(g.ci_low, g.ci_high),
    n: g.n,
    label: 'judged',
  }))
}
export function cbeRows(data) {
  return ((data && data.cbe_estimate) || []).map(c => ({ agent: c.agent, mean: score(c.mean), n: c.n, label: 'estimate' }))
}
// The per-client counts add up to the total shown for all clients; say so (E8).
export function partitionNote(data) {
  const per = (data && data.rows_per_client) || {}
  const entries = Object.entries(per)
  if (!entries.length) return 'No judged production scores in this window.'
  const total = entries.reduce((s, [, n]) => s + n, 0)
  return `${total} judged score(s): ${entries.map(([c, n]) => `${c === '' ? '(unknown)' : c} ${n}`).join(', ')}`
}

export const UNKNOWN_CLIENT_TOKEN = '(unknown)'
// `?clients=a,b` <-> ['a','b']; the empty client is written (unknown). Order kept, duplicates dropped.
export function clientsFromSearch(search) {
  const raw = new URLSearchParams(search || '').get('clients')
  if (!raw) return []
  const out = []
  for (const t of raw.split(',').map(x => x.trim()).filter(Boolean)) if (!out.includes(t)) out.push(t)
  return out
}
export function clientsToSearch(search, selected) {
  const p = new URLSearchParams(search || '')
  if (selected && selected.length) p.set('clients', selected.join(','))
  else p.delete('clients')
  const s = p.toString()
  return s ? `?${s}` : ''
}
export const productionUrl = ({ clients = [], agent = '', hours = 24 } = {}) => {
  const p = new URLSearchParams()
  if (clients.length) p.set('clients', clients.join(','))
  if (agent) p.set('agent', agent)
  p.set('hours', String(hours))
  return `/api/eval/production?${p.toString()}`
}
// A 503 with this code means the running build has no client filter: say so instead of showing an empty page.
export const CLIENT_FILTER_UNAVAILABLE = 'client_filter_unavailable'
export const clientFilterNote = body => (body && JSON.stringify(body).includes(CLIENT_FILTER_UNAVAILABLE)
  ? 'This build cannot filter by client yet; showing nothing rather than a wrong total.' : '')

// ---- urls ----------------------------------------------------------------------------------------------------------
export const compareUrl = (base, cand) => `/api/eval/compare?base=${encodeURIComponent(base)}&cand=${encodeURIComponent(cand)}`
export const runUrl = id => `/api/eval/runs/${encodeURIComponent(id)}`

// ---- datasets ------------------------------------------------------------------------------------------------------
export function datasetGroups(list) {
  const by = new Map()
  for (const d of list || []) {
    if (!by.has(d.name)) by.set(d.name, [])
    by.get(d.name).push(d)
  }
  return [...by.entries()].map(([name, versions]) => ({ name, versions, latest: versions[versions.length - 1] }))
}
export const shortHash = h => (typeof h === 'string' && h ? h.slice(0, 12) : '—')
export function importBody(name, text, format) {
  const t = (text || '').trim()
  if (!t) return { error: 'Paste rows or a JSONL file first.' }
  let rows
  try {
    rows = t.startsWith('[') ? JSON.parse(t) : (t.startsWith('{') && !t.includes('\n') ? [JSON.parse(t)] : null)
  } catch { return { error: 'That is not valid JSON.' } }
  const body = { name: (name || '').trim(), format: format || 'auto' }
  if (!body.name) return { error: 'Give the dataset a name.' }
  if (rows) body.rows = rows
  else body.jsonl = t
  return { body }
}

// The CBE estimate beside the judged figures is read under a time limit; when it ran out that one figure says so.
export function cbeNote(data) {
  return data && data.cbe_status === 'unavailable' ? 'The CBE estimate is unavailable right now (its read took too long); the judged figures above are complete.' : ''
}
