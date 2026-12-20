// Pure helpers of the run's Trace tab (evaluation v2 E7): span rows with bars, the fixed-set filters, the span-to-score links
// and the sentences for a score. Which spans a score used, and whether text may be shown, are decided by the server's Rust core;
// this file only lays the answer out. It never decides privacy.

export const CATEGORIES = [
  { id: 'all', label: 'All spans' },
  { id: 'model', label: 'Model calls' },
  { id: 'tool', label: 'Tool calls' },
  { id: 'retrieval', label: 'Retrievals' },
  { id: 'plan', label: 'Plan steps' },
  { id: 'agent', label: 'Sub-agents' },
]

export const EVIDENCE_LABELS = { input: 'the question', response: 'the answer', retrieval_context: 'retrieved context', plan: 'the plan', tool_calls: 'tool calls' }

/** The Trace tab of a run, optionally with one score selected. */
export const traceUrl = (runId, metric = '') => `/runs/${encodeURIComponent(runId)}?tab=trace&view=spans${metric ? `&score=${encodeURIComponent(metric)}` : ''}`

export const metricLabel = (m) => String(m || '').replaceAll('_', ' ').replace(/^./, (c) => c.toUpperCase())

export function fmtMs(ms) {
  if (ms === null || ms === undefined) return '-'
  const n = Number(ms)
  if (!Number.isFinite(n)) return '-'
  return n >= 1000 ? `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)} s` : `${Math.round(n)} ms`
}

export const fmtCost = (v) => (v === null || v === undefined ? '-' : `$${Number(v).toFixed(Number(v) < 0.01 ? 4 : 3)}`)

const ts = (s) => (s && Number.isFinite(Date.parse(s)) ? Date.parse(s) : null)

/** Rows to show: the category filter, and the spans of the selected score marked as evidence. A bar is the span's start offset and
 *  duration as a share of the whole trace. */
export function traceRows(data, { category = 'all', metric = '' } = {}) {
  const spans = (data && data.spans) || []
  const starts = spans.map((s) => ts(s.time)).filter((t) => t !== null)
  const t0 = starts.length ? Math.min(...starts) : 0
  const end = Math.max(1, ...spans.map((s) => (ts(s.time) === null ? 0 : ts(s.time) - t0 + (Number(s.duration_ms) || 0))))
  const sc = (data && data.scores || []).find((s) => s.metric === metric)
  const used = new Set((sc && sc.span_ids) || [])
  return spans.filter((s) => category === 'all' || s.category === category).map((s) => {
    const off = ts(s.time) === null ? 0 : ts(s.time) - t0
    const dur = Number(s.duration_ms) || 0
    return { ...s, evidence: used.has(s.id), left: Math.min(99, (off / end) * 100), width: Math.max(0.8, Math.min(100, (dur / end) * 100)) }
  })
}

/** The detail of one score: its value, the evidence kinds with the spans found for each, and the reason or why it is withheld. */
export function scoreDetail(data, metric) {
  const s = ((data && data.scores) || []).find((x) => x.metric === metric)
  if (!s) return null
  const names = Object.fromEntries(((data && data.spans) || []).map((x) => [x.id, x.name]))
  const vis = (data && data.visibility) || {}
  let value = s.unscored ? `not measured: ${s.unscored_code || 'no reason recorded'}` : (s.score === null || s.score === undefined ? 'no score' : String(s.score))
  let reason = ''
  if (s.reason) reason = s.reason
  else if (s.has_reason && !vis.text) reason = `The judge's reason is withheld. ${vis.message || ''}`.trim()
  else if (!s.unscored) reason = 'The judge gave no reason.'
  return {
    metric, label: metricLabel(metric), value, unscored: !!s.unscored, reason, judge: s.judge_model || '', rubric: s.rubric_id ? `${s.rubric_id} v${s.rubric_version}` : '',
    cost_usd: s.cost_usd,
    kinds: (s.evidence || []).map((k) => ({ key: k.key, label: EVIDENCE_LABELS[k.key] || k.key, found: !!k.found,
      spans: (k.span_ids || []).map((id) => ({ id, name: names[id] || id })) })),
  }
}

/** Metrics that have a score on this run, for the score dropdown. */
export const scoreOptions = (data) => [{ id: '', label: 'No score selected' }, ...((data && data.scores) || []).map((s) => ({ id: s.metric, label: metricLabel(s.metric) }))]

/** Sentence under the tab when text is withheld, '' when it is shown. */
export const visibilityNote = (data) => (data && data.visibility && !data.visibility.text ? data.visibility.message || '' : '')
