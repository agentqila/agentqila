// Display maths for the Guard rules statistics (GET /api/rules/activity). The server buckets and counts (Rust, cc-rules activity);
// this file only slices the 30-day daily series into the views the page draws and words them. Pure, node --test.

export const RANGES = [['24h', '24 h'], ['7d', '7 d'], ['30d', '30 d']]
export const RANGE_WORDS = { '24h': 'last 24 hours', '7d': 'last 7 days', '30d': 'last 30 days' }
export const CHUNK = 24   // the endpoint answers for at most 24 rules per call

const sum = (a) => (a || []).reduce((s, v) => s + (Number(v) || 0), 0)
const tail = (a, n) => (a || []).slice(-n)

/** The ids in calls of at most CHUNK. */
export function chunkIds(ids, size = CHUNK) {
  const out = []
  for (let i = 0; i < ids.length; i += size) out.push(ids.slice(i, i + size))
  return out
}

/** One rule's series for a range, from the 30-day daily answer (7d is its last seven days) or a 24-hour answer. */
export function rangeSeries(rule, range) {
  if (!rule) return { fired: [], would_fire: [], blocked: [] }
  const n = range === '7d' ? 7 : range === '24h' ? 24 : 30
  return { fired: tail(rule.fired, n), would_fire: tail(rule.would_fire, n), blocked: tail(rule.blocked, n) }
}

/** The bars: per bucket the fired count split into blocked and other (a warning or any other action), and the would-fire count. */
export function bars(series) {
  return (series.fired || []).map((f, i) => {
    const blocked = Math.min(Number(series.blocked && series.blocked[i]) || 0, f)
    return { fired: f, blocked, other: f - blocked, would: Number(series.would_fire && series.would_fire[i]) || 0 }
  })
}

/** Heights in px for a chart `h` tall: every bar scaled to the tallest of fired and would-fire (shared scale), a non-zero count is at least 2px. */
export function scaleBars(list, h) {
  const peak = Math.max(1, ...list.map((b) => Math.max(b.fired, b.would)))
  const px = (n) => (n > 0 ? Math.max(2, Math.round((n / peak) * h)) : 0)
  return list.map((b) => ({ ...b, hOther: px(b.other), hBlocked: px(b.blocked), hWould: px(b.would), hFired: px(b.fired) }))
}

export function totals(series) {
  return { fired: sum(series.fired), would: sum(series.would_fire), blocked: sum(series.blocked) }
}

/** Peak bucket index and its fired count; null when nothing fired. */
export function peak(series) {
  let best = -1
  ;(series.fired || []).forEach((v, i) => { if (v > 0 && (best < 0 || v > series.fired[best])) best = i })
  return best < 0 ? null : { index: best, fired: series.fired[best] }
}

export const blockRate = (t) => (t.fired > 0 ? t.blocked / t.fired : null)

/** The label of bucket `i` of `starts` (epoch seconds), by unit. */
export function bucketLabel(start, unit) {
  const d = new Date(Number(start) * 1000)
  if (!Number.isFinite(d.getTime())) return ''
  const day = d.toISOString().slice(0, 10)
  return unit === 'hour' ? `${day} ${d.toISOString().slice(11, 13)}:00 UTC` : day
}

/** The words a screen reader gets in place of the chart. */
export function altText(name, range, series, unit = 'day') {
  const t = totals(series)
  const p = peak(series)
  if (!t.fired && !t.would) return `${name}: no firings in the ${RANGE_WORDS[range] || range}.`
  const per = unit === 'hour' ? 'hour' : 'day'
  return `${name}: ${t.fired} fired (${t.blocked} blocked) and ${t.would} would fire in the ${RANGE_WORDS[range] || range}${p ? `; busiest ${per} ${p.fired}` : ''}.`
}

/** Page-level figures from every rule's 30-day answer: the last 7 days against the 7 before. */
export function summary(rules, names = {}) {
  const rows = Object.entries(rules || {}).map(([id, r]) => {
    const cur = rangeSeries(r, '7d')
    const prev = { fired: (r.fired || []).slice(-14, -7), blocked: (r.blocked || []).slice(-14, -7) }
    const t = totals(cur)
    const pf = sum(prev.fired)
    return { id, name: names[id] || id, fired: t.fired, blocked: t.blocked, would: t.would, prevFired: pf, prevBlocked: sum(prev.blocked), ever: sum(r.fired) + sum(r.would_fire) }
  })
  const fired = sum(rows.map((r) => r.fired))
  const blocked = sum(rows.map((r) => r.blocked))
  const prevFired = sum(rows.map((r) => r.prevFired))
  const prevBlocked = sum(rows.map((r) => r.prevBlocked))
  const rate = fired ? blocked / fired : null
  const prevRate = prevFired ? prevBlocked / prevFired : null
  return {
    fired, blocked, rate, prevRate,
    rateDelta: rate != null && prevRate != null ? rate - prevRate : null,
    never: rows.filter((r) => r.ever === 0).length,
    noisy: rows.filter((r) => r.fired >= 5 && r.fired >= 2 * Math.max(1, r.prevFired)).map((r) => r.id),
    top: rows.filter((r) => r.fired > 0).sort((a, b) => b.fired - a.fired || a.name.localeCompare(b.name)).slice(0, 5),
    rules: rows.length,
  }
}

export const pct = (x) => (x == null ? 'n/a' : `${Math.round(x * 100)}%`)
export function deltaWords(d) {
  if (d == null) return ''
  const p = Math.round(d * 100)
  return p === 0 ? 'no change on the 7 days before' : `${p > 0 ? 'up' : 'down'} ${Math.abs(p)} points on the 7 days before`
}

/** Several rules' series added together (a limit is the warn rule and the block rule of one setting); null when none of the ids has one. */
export function mergeRules(rules, ids) {
  const list = ids.map((i) => (rules || {})[i]).filter(Boolean)
  if (!list.length) return null
  const add = (key) => list.reduce((acc, r) => (r[key] || []).map((v, i) => (Number(acc[i]) || 0) + (Number(v) || 0)), [])
  return { fired: add('fired'), would_fire: add('would_fire'), blocked: add('blocked') }
}
