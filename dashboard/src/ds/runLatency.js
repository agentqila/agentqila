// Provider latency of one run from GET /api/runs/{id}/requests rows ({created_at, latency_ms, latency_source}): a few
// time buckets with P50/P95/P99. Rows without a recorded latency are skipped (never 0); rows whose latency is the trace
// timing (latency_source 'trace') are skipped too, since that includes more than the provider.
const fin = x => typeof x === 'number' && Number.isFinite(x)

export function percentile(sorted, q) {
  if (!sorted.length) return null
  const i = (sorted.length - 1) * q
  const lo = Math.floor(i), hi = Math.ceil(i)
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (i - lo)
}

/** -> {points: [{t, n, p50, p95, p99}] oldest first, spanHours, total}. buckets: how many equal time slices (default 12). */
export function runLatencyPoints(rows, buckets = 12) {
  const usable = (Array.isArray(rows) ? rows : [])
    .map(r => ({ t: Date.parse(r && r.created_at), ms: r ? r.latency_ms : null, src: r ? r.latency_source : null }))
    .filter(r => Number.isFinite(r.t) && fin(r.ms) && r.ms > 0 && r.src !== 'trace')
    .sort((a, b) => a.t - b.t)
  if (!usable.length) return { points: [], spanHours: 0, total: 0 }
  const t0 = usable[0].t, t1 = usable[usable.length - 1].t
  const n = Math.max(1, Math.min(buckets, usable.length))
  const width = Math.max(1, (t1 - t0) / n)
  const groups = Array.from({ length: n }, () => [])
  usable.forEach(r => { groups[Math.min(n - 1, Math.floor((r.t - t0) / width))].push(r.ms) })
  const points = groups.map((g, i) => {
    if (!g.length) return null
    const s = g.slice().sort((a, b) => a - b)
    return { t: Math.round(t0 + width * (i + 0.5)), n: s.length, p50: percentile(s, 0.5), p95: percentile(s, 0.95), p99: percentile(s, 0.99) }
  }).filter(Boolean)
  return { points, spanHours: (t1 - t0) / 3600e3, total: usable.length }
}
