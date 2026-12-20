// Client helpers for /api/series (server: dashboard/series.py): the URL, the values a Sparkline or TrendChart takes, and
// the figure words. A missing bucket is a gap, never a zero; no points -> 'needs data'.
import { fmtMoney as money } from './format.js'

export const SERIES_METRICS = ['spend', 'cache_hit', 'latency', 'errors', 'tokens_saved', 'evaluation', 'overhead', 'anomalies', 'held']
const fin = (x) => typeof x === 'number' && Number.isFinite(x)
const arr = (x) => (Array.isArray(x) ? x : [])

export function seriesUrl(metric, range = '24h') {
  if (!SERIES_METRICS.includes(metric)) throw new Error(`unknown metric ${metric}`)
  return `/api/series?metric=${encodeURIComponent(metric)}&range=${encodeURIComponent(range)}`
}

/** Numbers of a series' points for <Sparkline values>; points without the key are skipped. */
export function sparkValues(series, key = 'value') {
  return arr(series && series.points).map((p) => (p ? p[key] : undefined)).filter(fin)
}

/** Points for <TrendChart points>: {t, value} or {t, p50, p95, p99}; ascending in time. */
export function chartPoints(series) {
  return arr(series && series.points).filter((p) => p && fin(p.t)).sort((a, b) => a.t - b.t)
}

/** How much history the chart covers, for TrendChart spanHours (null = unknown). */
export const spanHours = (series) => (series && fin(series.span_hours) ? series.span_hours : undefined)

/** Last point's value of a key, or null. */
export function latest(series, key = 'value') {
  const v = sparkValues(series, key)
  return v.length ? v[v.length - 1] : null
}

/** Mean of a key over the points weighted by their `n`/`requests` when present (else plain), or null. */
export function weightedMean(series, key = 'value', wKey = 'n') {
  let s = 0
  let w = 0
  for (const p of arr(series && series.points)) {
    if (!p || !fin(p[key])) continue
    const k = fin(p[wKey]) && p[wKey] > 0 ? p[wKey] : 1
    s += p[key] * k
    w += k
  }
  return w ? s / w : null
}

/** The three recorded-fact trend tiles (what the proxy added, anomalies per day, held requests per day) from their series.
 *  No points -> `values` is empty and the tile says "Not recorded yet" (a missing series is never a zero or a green).
 *  `healthy` is false only on evidence: overhead P95 above the 40 ms the tile's guide names. */
export const OVERHEAD_LIMIT_MS = 40
export function recordedTile(kind, series) {
  if (kind === 'overhead') {
    const values = sparkValues(series, 'p95').filter((v) => v > 0)
    const last = values.length ? values[values.length - 1] : null
    return { values, value: last === null ? '' : fmtMs(last), healthy: last === null ? true : last <= OVERHEAD_LIMIT_MS }
  }
  const values = sparkValues(series, 'value')
  const last = values.length ? values[values.length - 1] : null
  return { values, value: last === null ? '' : String(Math.round(last)), healthy: true }
}

export const fmtMs = (x) => (!fin(x) ? '—' : x >= 1000 ? `${(x / 1000).toFixed(x >= 10000 ? 0 : 1)} s` : `${Math.round(x)} ms`)
export const fmtScore = (x) => (fin(x) ? x.toFixed(2) : 'needs data')
export const fmtTokens = (x) => (!fin(x) ? '—' : x >= 1e6 ? `${(x / 1e6).toFixed(1)}M` : x >= 1e3 ? `${(x / 1e3).toFixed(1)}k` : String(Math.round(x)))
export const fmtMoney = (x) => (!fin(x) ? '—' : money(x))
