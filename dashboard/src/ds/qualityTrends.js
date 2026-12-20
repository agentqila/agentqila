// Online quality (evaluation v2 E5): the helpers behind Settings > Evaluation > Quality thresholds and the per-agent trend charts.
// Every decision (breach, degraded, ok, not_enough_data, not_measured) and its sentence comes from the server's Rust core; this
// file only turns the answer into labels, a draft into a request body and points into SVG paths. It never re-decides.

export const METRIC_ORDER = ['task_completion', 'plan_adherence', 'answer_relevancy', 'tool_success', 'tool_call_validity',
  'tool_call_correctness', 'step_efficiency', 'trajectory_match', 'no_rework', 'cache_read_share']

export const trendUrl = ({ metric, agent = '', window = '28d', bucket = '1d' }) => {
  const q = new URLSearchParams({ metric, window, bucket })
  if (agent) q.set('agent', agent)
  return `/api/eval/trends?${q.toString()}`
}

const num = x => (x === '' || x == null ? null : Number(x))
/** A share 0..1 shown as whole per cent in the inputs (80 means 0.80). */
export const shareToPct = s => (s == null || s === '' ? '' : String(Math.round(Number(s) * 1000) / 10))
export const pctToShare = p => (p === '' || p == null ? null : Math.round(Number(p) * 10) / 1000)
export const pct = s => (s == null ? 'n/a' : `${Math.round(s * 1000) / 10} %`)

/** The metrics of a view in display order: `{metric, label, kind}`. */
export function metricList(view) {
  const by = Object.fromEntries(((view && view.metrics) || []).map(m => [m.metric, m]))
  const known = METRIC_ORDER.filter(k => by[k]).map(k => by[k])
  return known.concat(Object.values(by).filter(m => !METRIC_ORDER.includes(m.metric)))
}

/** The scope being edited: '' is the workspace default, otherwise one agent's override. */
export function scopeRows(view, scope, draft = {}) {
  const eff = scope ? ((view.effective_by_agent || {})[scope] || view.effective) : view.effective
  const ws = Object.fromEntries((view.effective || []).map(e => [e.metric, e]))
  const own = scope ? ((view.agents || {})[scope] || {}) : (view.defaults || {})
  const d = (draft[scope] || {})
  return metricList(view).map(m => {
    const e = (eff || []).find(x => x.metric === m.metric) || {}
    const stored = own[m.metric] || {}
    const edit = d[m.metric] || {}
    const has = k => Object.prototype.hasOwnProperty.call(edit, k)
    const val = k => (has(k) ? edit[k] : stored[k])
    return {
      ...m, source: e.source || 'default', inherited: !!scope && stored.floor === undefined,
      enabled: has('enabled') ? !!edit.enabled : !!e.enabled,
      floor: has('floor') ? edit.floor : (val('floor') == null ? '' : shareToPct(val('floor'))),
      margin: has('margin') ? edit.margin : (val('margin') == null ? '' : shareToPct(val('margin'))),
      min_n: has('min_n') ? edit.min_n : (val('min_n') == null ? '' : String(val('min_n'))),
      workspace: ws[m.metric] || {}, dirty: Object.keys(edit).length > 0,
    }
  })
}

/** What blocks saving, in words (the server's Rust is the authority; this only spares a round trip). */
export function draftProblem(view, draft) {
  for (const scope of Object.keys(draft)) {
    for (const [metric, e] of Object.entries(draft[scope])) {
      const who = `${metric.replaceAll('_', ' ')}${scope ? ` for ${scope}` : ''}`
      if ('floor' in e && e.floor !== '' && !(Number(e.floor) >= 0 && Number(e.floor) <= 100)) return `The floor of ${who} must be between 0 and 100 %.`
      if ('margin' in e && e.margin !== '' && !(Number(e.margin) >= 1 && Number(e.margin) <= 50)) return `The drop margin of ${who} must be between 1 and 50 points.`
      if ('min_n' in e && e.min_n !== '' && !(Number.isInteger(Number(e.min_n)) && Number(e.min_n) >= 5 && Number(e.min_n) <= 10000)) return `The minimum sample of ${who} must be a whole number from 5 to 10000.`
    }
  }
  return ''
}

/** The PUT body: what is stored, with the draft laid over it (an empty field removes that field). */
export function draftBody(view, draft, window) {
  const body = { defaults: JSON.parse(JSON.stringify(view.defaults || {})), agents: JSON.parse(JSON.stringify(view.agents || {})), window: window || view.window }
  for (const scope of Object.keys(draft)) {
    for (const [metric, e] of Object.entries(draft[scope])) {
      const holder = scope ? ((body.agents[scope] = body.agents[scope] || {})) : body.defaults
      const cur = { ...(holder[metric] || {}) }
      for (const [k, raw] of Object.entries(e)) {
        let val = raw
        if (k === 'floor' || k === 'margin') val = raw === '' ? null : pctToShare(raw)
        else if (k === 'min_n') val = raw === '' ? null : Number(raw)
        if (val === null) delete cur[k]
        else cur[k] = val
      }
      if (Object.keys(cur).length) holder[metric] = cur
      else delete holder[metric]
      if (scope && !Object.keys(body.agents[scope]).length) delete body.agents[scope]
    }
  }
  return body
}

export const hasChanges = (view, draft, window) => Object.values(draft).some(s => Object.keys(s).length) || (window && window !== view.window)

/** The badge of a trend's latest decision: {tone, label, text}. Tones: ok, warn, bad, muted. */
export function decisionBadge(trend) {
  const th = (trend && trend.threshold) || {}
  const d = trend && trend.decision
  if (!th.enabled) return { tone: 'muted', label: 'No threshold set', text: 'Turn this metric on in Settings > Evaluation to be told when it degrades.' }
  if (!d) return { tone: 'muted', label: 'Not evaluated', text: 'The decision could not be read.' }
  const text = d.explanation || ''
  switch (d.decision) {
    case 'breach': return d.alert ? { tone: 'bad', label: 'Below floor', text } : { tone: 'warn', label: 'Below floor, confirming', text }
    case 'degraded': return d.alert ? { tone: 'warn', label: 'Degraded', text } : { tone: 'warn', label: 'Degraded, confirming', text }
    case 'not_enough_data': return { tone: 'muted', label: 'Not enough data', text }
    case 'not_measured': return { tone: 'muted', label: 'Not measured', text }
    default: return { tone: 'ok', label: 'Within thresholds', text }
  }
}

const STATE_LABEL = { open: 'Alert open', acknowledged: 'Alert acknowledged', resolved: 'Alert resolved' }
export const alertLabel = a => (a && STATE_LABEL[a.state]) || ''

/** Geometry of one small chart. Points with value null are gaps: the line is broken there (never interpolated). Bars show n
 *  (faded, bottom band); a dot with a hollow centre has fewer than the minimum observations. */
export function chartModel(trend, { w = 300, h = 120, left = 34, right = 8, top = 8, bottom = 18 } = {}) {
  const pts = (trend && trend.points) || []
  const floor = trend && trend.threshold && trend.threshold.enabled ? trend.threshold.floor : null
  const vals = pts.filter(p => p.value != null).map(p => p.value)
  if (!pts.length) return { empty: true, segments: [], dots: [], bars: [], ticks: [], threshold: null, w, h, latest: null }
  let lo = Math.min(...vals, ...(floor != null ? [floor] : []))
  let hi = Math.max(...vals, ...(floor != null ? [floor] : []))
  if (!vals.length) { lo = 0; hi = 1 }
  lo = Math.max(0, lo - 0.05); hi = Math.min(1, hi + 0.05)
  if (hi - lo < 0.2) { const mid = (hi + lo) / 2; lo = Math.max(0, mid - 0.1); hi = Math.min(1, lo + 0.2); lo = Math.max(0, hi - 0.2) }
  const iw = w - left - right
  const ih = h - top - bottom
  const x = i => left + (pts.length === 1 ? iw / 2 : (i / (pts.length - 1)) * iw)
  const y = v => top + (1 - (v - lo) / (hi - lo)) * ih
  const maxN = Math.max(1, ...pts.map(p => p.n || 0))
  const bandH = ih * 0.22
  const segments = []
  let cur = []
  const dots = []
  pts.forEach((p, i) => {
    if (p.value == null) { if (cur.length > 1) segments.push(cur); cur = []; return }
    cur.push([x(i), y(p.value)])
    dots.push({ x: x(i), y: y(p.value), low: !!p.low_n, partial: !!p.partial, t: p.t, value: p.value, n: p.n, i })
  })
  if (cur.length > 1) segments.push(cur)
  const bw = Math.max(2, Math.min(18, (iw / pts.length) * 0.6))
  const bars = pts.map((p, i) => (p.n ? { x: x(i) - bw / 2, y: top + ih - (p.n / maxN) * bandH, w: bw, h: (p.n / maxN) * bandH, n: p.n } : null)).filter(Boolean)
  const ticks = [lo, (lo + hi) / 2, hi].map(v => ({ y: y(v), label: `${Math.round(v * 100)}` }))
  const last = [...pts].reverse().find(p => p.value != null) || null
  return {
    empty: !vals.length, w, h, left, right, top, bottom, innerBottom: top + ih,
    segments: segments.map(s => s.map(([px, py], k) => `${k ? 'L' : 'M'}${px.toFixed(1)},${py.toFixed(1)}`).join('')),
    dots, bars, ticks, threshold: floor == null ? null : { y: y(floor), floor }, latest: last, firstT: pts[0].t, lastT: pts[pts.length - 1].t,
  }
}

/** The one-line caption under a chart: the latest value with n and basis, or why there is none. */
export function chartCaption(trend) {
  const m = chartModel(trend)
  if (m.latest) return `${pct(m.latest.value)} on ${m.latest.t.slice(0, 10)} (n=${m.latest.n}, ${m.latest.basis})`
  return (trend && trend.reason) || 'No observation in this window.'
}

/** The small-multiples to draw: the metrics that have a threshold or any data, enabled ones first. */
export function multiples(view, trends) {
  const by = Object.fromEntries((trends || []).map(t => [t.metric, t]))
  return metricList(view).map(m => ({ ...m, trend: by[m.metric] || null }))
    .sort((a, b) => Number(!!(b.trend && b.trend.threshold && b.trend.threshold.enabled)) - Number(!!(a.trend && a.trend.threshold && a.trend.threshold.enabled)))
}

export const evidenceHref = (t, to = p => p) => to((t && t.links && t.links.trend) || '/quality/results')
export { num }
