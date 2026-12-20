// Trend helpers: direction label, period comparison, threshold band, percentile selection, data sufficiency.
export const RANGES = [{ id: '24h', label: '24h', hours: 24 }, { id: '7d', label: '7d', hours: 168 }, { id: '30d', label: '30d', hours: 720 }]
export const PERCENTILES = ['p50', 'p95', 'p99']
export const MIN_DAYS_FOR_TREND = 7

const fin = x => typeof x === 'number' && Number.isFinite(x)
const nums = a => (Array.isArray(a) ? a.filter(fin) : [])

/** 'improving' | 'worsening' | 'flat' | 'needs data'. higherIsBetter=false for cost/latency. Flat inside +-tol (relative). */
export function direction(values, { higherIsBetter = true, tol = 0.03 } = {}) {
  const v = nums(values)
  if (v.length < 4) return 'needs data'
  const h = Math.floor(v.length / 2)
  const mean = a => a.reduce((s, x) => s + x, 0) / a.length
  const a = mean(v.slice(0, h)), b = mean(v.slice(v.length - h))
  const rel = (b - a) / Math.max(Math.abs(a), 1e-9)
  if (Math.abs(rel) <= tol) return 'flat'
  return (rel > 0) === higherIsBetter ? 'improving' : 'worsening'
}

/** Words, never colour alone. */
export const directionText = d => ({ improving: 'Improving', worsening: 'Worsening', flat: 'Flat' }[d] || 'Needs data')
/** How the series MOVED, whatever is good: 'up' | 'down' | 'flat' | null (fewer than 4 numbers), the relative change of the
    second half's mean against the first half's. */
export function movement(values, { tol = 0.03 } = {}) {
  const v = nums(values)
  if (v.length < 4) return { moved: null, rel: null }
  const h = Math.floor(v.length / 2)
  const mean = a => a.reduce((s, x) => s + x, 0) / a.length
  const a = mean(v.slice(0, h)), b = mean(v.slice(v.length - h))
  const rel = (b - a) / Math.max(Math.abs(a), 1e-9)
  return { moved: Math.abs(rel) <= tol ? 'flat' : rel > 0 ? 'up' : 'down', rel }
}

/** The arrow shows the DIRECTION of change (up = ▲, down = ▼), never whether that is good. */
export const trendArrow = (values, opts) => ({ up: '▲', down: '▼', flat: '▬' }[movement(values, opts).moved] || '·')

/** The reading of a tile trend: the arrow is the direction of the numbers, `tone` the sentiment ('good' | 'warn' | 'flat' | 'none'),
    `text` the visible words ('Rising · up 12% vs first half'), `verdict` 'better' | 'worse' | '' and `sr` the whole sentence for a screen
    reader. Spend up is ▲ with a warning tone; spend down is ▼ with a positive tone. */
export function trendReading(values, { higherIsBetter = true, tol = 0.03 } = {}) {
  const { moved, rel } = movement(values, { tol })
  if (moved === null) return { dir: 'needs data', moved, arrow: '·', tone: 'none', text: 'Trend: needs data', verdict: '', sr: 'Trend: needs data' }
  if (moved === 'flat') return { dir: 'flat', moved, arrow: '▬', tone: 'flat', text: `Flat · within ${Math.round(tol * 100)}%`, verdict: '', sr: `Trend: flat, within ${Math.round(tol * 100)} percent between the first and second half of the window.` }
  const good = (moved === 'up') === higherIsBetter
  const pct = Math.abs(rel) * 100
  const n = pct > 999 ? '>999' : String(Math.round(pct))
  const word = moved === 'up' ? 'Rising' : 'Falling'
  const change = `${moved} ${n}% vs first half`
  const verdict = good ? 'better' : 'worse'
  return { dir: good ? 'improving' : 'worsening', moved, arrow: moved === 'up' ? '▲' : '▼', tone: good ? 'good' : 'warn', text: `${word} · ${change}`, verdict,
    sr: `Trend: ${word.toLowerCase()}, ${moved} ${n} percent compared with the first half of the window, which is ${verdict}.` }
}

/** Enough history? `spanHours` is the span the series covers. */
export function enoughData(spanHours, minDays = MIN_DAYS_FOR_TREND) { return fin(spanHours) && spanHours >= minDays * 24 }

/** Change of the latest value versus a comparison value: {abs, pct|null} or null. */
export function compare(current, previous) {
  if (!fin(current) || !fin(previous)) return null
  return { abs: current - previous, pct: previous === 0 ? null : (current - previous) / Math.abs(previous) * 100 }
}
export function compareText(c, unit = '') {
  if (!c) return 'no comparison'
  const sign = c.abs > 0 ? '+' : c.abs < 0 ? '−' : ''
  const abs = Math.abs(c.abs).toLocaleString('en-US', { maximumFractionDigits: 2 })
  return `${sign}${abs}${unit}${c.pct === null ? '' : ` (${sign}${Math.abs(c.pct).toFixed(1)}%)`}`
}

/** Split a series into previous / current halves for the comparison overlay. */
export function splitPeriods(points) {
  const p = Array.isArray(points) ? points : []
  const h = Math.floor(p.length / 2)
  return { previous: p.slice(0, h), current: p.slice(h) }
}

/** Index where each marker ({t, label}) falls in `points` ([{t}]); markers outside the series are dropped. */
export function markerIndexes(points, markers) {
  const p = Array.isArray(points) ? points : []
  if (!p.length) return []
  return (Array.isArray(markers) ? markers : []).map(m => {
    if (!m || m.t < p[0].t || m.t > p[p.length - 1].t) return null
    return { ...m, index: p.findIndex(x => x.t >= m.t) }
  }).filter(Boolean)
}

/** Threshold band state of a value: 'below' | 'inside' | 'above' | null. band = {low?, high?}. */
export function bandState(value, band) {
  if (!fin(value) || !band) return null
  if (fin(band.high) && value > band.high) return 'above'
  if (fin(band.low) && value < band.low) return 'below'
  return 'inside'
}

/** The chosen percentile keys, always in p50, p95, p99 order. */
export const selectPercentiles = chosen => PERCENTILES.filter(p => (chosen || []).includes(p))

/** Hourly cache-hit-rate series (0..1) from /api/llm-usage `hourly` rows; hours with no input are dropped. */
export function cacheHitSeries(hourly) {
  return (Array.isArray(hourly) ? hourly : []).map(h => {
    const read = Number(h.cache_read) || 0, w = Number(h.cache_write) || 0, u = Number(h.uncached_input) || 0
    const tot = read + w + u
    return tot > 0 ? read / tot : null
  }).filter(x => x !== null)
}

/** Whole days of history the points cover (0 when unknown). */
export const daysSoFar = spanHours => (fin(spanHours) ? Math.floor(spanHours / 24) : 0)

/** 'Needs 7 days of data for a trend. 3 days so far.' plus the share of the way there (0..100). */
export function needDaysNote(spanHours, minDays = MIN_DAYS_FOR_TREND) {
  const d = daysSoFar(spanHours)
  return { text: `Needs ${minDays} days of data for a trend. ${d} ${d === 1 ? 'day' : 'days'} so far.`, pct: Math.min(100, Math.round(d / minDays * 100)) }
}

/** The sentence under a full chart: latest value, window average against the one before it, and the direction word.
    values: numbers oldest first (the primary series); fmt formats one number; rangeLabel e.g. '7 days'. null without 4 numbers. */
export function trendReadout(values, { fmt = String, higherIsBetter = true, rangeLabel = 'the window' } = {}) {
  const v = nums(values)
  if (v.length < 4) return null
  const h = Math.floor(v.length / 2)
  const mean = a => a.reduce((s, x) => s + x, 0) / a.length
  const cur = mean(v.slice(v.length - h)), prev = mean(v.slice(0, h))
  const dir = direction(v, { higherIsBetter })
  return `Now ${fmt(v[v.length - 1])}. Average over ${rangeLabel}: ${fmt(cur)} against ${fmt(prev)} in the period before (${directionText(dir).toLowerCase()}).`
}

/** Short pill text for a trend: 'Worsening, 12.3% higher' / 'Flat, within 2%' / 'Needs data'. */
export function trendPill(values, { higherIsBetter = true } = {}) {
  const v = nums(values)
  const dir = direction(v, { higherIsBetter, tol: 0.02 })
  if (dir === 'needs data') return { dir, text: 'Needs data' }
  if (dir === 'flat') return { dir, text: 'Flat, within 2%' }
  const h = Math.floor(v.length / 2)
  const mean = a => a.reduce((s, x) => s + x, 0) / a.length
  const a = mean(v.slice(0, h)), b = mean(v.slice(v.length - h))
  const pct = Math.abs((b - a) / Math.max(Math.abs(a), 1e-9) * 100)
  return { dir, text: `${directionText(dir)}, ${pct.toFixed(1)}% ${b > a ? 'higher' : 'lower'}` }
}
