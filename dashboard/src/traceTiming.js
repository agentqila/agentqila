/* Request timing (trace.TraceRecorder.timing): the waterfall rows under the Execution Trace flow graph,
   window percentiles, and the ms formatting both use. Pure, so it is unit-tested (traceTiming.test.js). */

/* Phase colours: dataviz reference palette, categorical slots 1-3 (dark steps), validated all-pairs against
   the app surface #090d14 (CVD ΔE 9.4, normal-vision ΔE 20.9, all >= 3:1). Every bar also carries a text
   label, so identity is never colour alone. Total is neutral ink. */
export const TIMING_COLORS = { cc: '#3987e5', wait: '#d95926', stream: '#199e70', total: '#898781' }

/* Steps that are not AQ pre-processing work (they run around/after the upstream call). */
const NOT_PRE = new Set(['forward', 'tool_withhold', 'response_scan', 'reply_moderation', 'vault_restore', 'usage_record'])

const fin = (v) => v !== null && v !== undefined && v !== '' && Number.isFinite(Number(v))

/* ms -> '0.42ms' / '12ms' / '1.2s' / '2m 05s'; '-' when unknown (never a made-up 0). */
export function fmtMsFine(ms) {
  if (!fin(ms)) return '-'
  const n = Math.max(0, Number(ms))
  if (n < 10) return `${n < 0.005 ? '0' : n.toFixed(2)}ms`
  if (n < 1000) return `${Math.round(n)}ms`
  if (n < 60000) return `${(n / 1000).toFixed(n < 10000 ? 2 : 1)}s`
  return `${Math.floor(n / 60000)}m ${String(Math.floor((n % 60000) / 1000)).padStart(2, '0')}s`
}

/* The request's timing block: the API's top-level `timing`, else the one riding on a step's detail. */
export function timingOf(trace) {
  if (!trace || typeof trace !== 'object') return null
  if (trace.timing && typeof trace.timing === 'object') return trace.timing
  for (const s of Array.isArray(trace.steps) ? trace.steps : []) {
    const t = s && s.detail && s.detail.timing
    if (t && typeof t === 'object') return t
  }
  return null
}

/* Per-component AQ work of one request, in pipeline order (one entry per component, summed). */
function componentWork(steps, labels) {
  const by = new Map()
  for (const s of Array.isArray(steps) ? steps : []) {
    if (!s || !s.component || NOT_PRE.has(s.component)) continue
    const ms = Number(s.duration_ms)
    if (!Number.isFinite(ms) || ms <= 0) continue
    const cur = by.get(s.component) || { ms: 0, seq: Number(s.seq) || 0 }
    cur.ms += ms
    by.set(s.component, cur)
  }
  return [...by.entries()]
    .sort((a, b) => a[1].seq - b[1].seq)
    .map(([id, v]) => ({ id, label: (labels && labels[id]) || id, ms: v.ms }))
}

/**
 * Waterfall rows for one request. Each row: {key, label, start, ms, color, indent, sub}; start/ms in ms from
 * arrival at the proxy. `scale` is the axis length. `timed` false: an older request without timing, so only
 * the components' own durations are drawn (laid end to end), never zero-length phases.
 */
export function timingRows(timing, steps, labels) {
  const t = timing && typeof timing === 'object' ? timing : {}
  const work = componentWork(steps, labels)
  const timed = fin(t.cc_pre_ms) || fin(t.total_ms)
  const rows = []
  const notes = []
  if (!timed) {
    let x = 0
    for (const w of work) {
      rows.push({ key: w.id, label: w.label, start: x, ms: w.ms, color: TIMING_COLORS.cc, indent: 1 })
      x += w.ms
    }
    return { timed: false, rows, scale: x, notes, total: null }
  }
  const pre = fin(t.cc_pre_ms) ? Number(t.cc_pre_ms) : null
  const ttfb = fin(t.upstream_ttfb_ms) ? Number(t.upstream_ttfb_ms) : null
  const stream = fin(t.stream_ms) ? Number(t.stream_ms) : null
  const total = fin(t.total_ms) ? Number(t.total_ms) : null
  if (pre !== null) {
    rows.push({ key: 'cc_pre', label: 'AQ pre-processing', start: 0, ms: pre, color: TIMING_COLORS.cc, indent: 0 })
    // The components' own durations, end to end in pipeline order (lock wait after the policy step).
    const parts = [...work]
    if (fin(t.lock_wait_ms) && Number(t.lock_wait_ms) > 0) {
      const at = parts.findIndex(p => p.id === 'provider_policy') + 1  // after the policy step (0 when none)
      parts.splice(at, 0, { id: 'lock_wait', label: 'waiting for other requests', ms: Number(t.lock_wait_ms) })
    }
    let x = 0
    for (const p of parts) {
      rows.push({ key: 'pre:' + p.id, label: p.label, start: x, ms: p.ms, color: TIMING_COLORS.cc, indent: 1, sub: true })
      x += p.ms
    }
    const other = pre - x
    if (parts.length && other > 0.05) notes.push(`${fmtMsFine(other)} of AQ pre-processing is outside the listed components (reading the request, re-encoding it).`)
  }
  if (ttfb !== null) {
    rows.push({ key: 'wait', label: 'Wait for first byte', start: pre || 0, ms: ttfb, color: TIMING_COLORS.wait, indent: 0 })
  }
  if (stream !== null) {
    rows.push({ key: 'stream', label: t.streamed ? 'Streaming' : 'Response body', start: (pre || 0) + (ttfb || 0),
      ms: stream, color: TIMING_COLORS.stream, indent: 0 })
  }
  if (total !== null) rows.push({ key: 'total', label: 'Total', start: 0, ms: total, color: TIMING_COLORS.total, indent: 0 })
  if (t.interrupted) notes.push('The stream was interrupted: times up to the break.')
  if (pre !== null && ttfb === null && total !== null) notes.push('Not forwarded upstream (answered or failed in the proxy).')
  const scale = Math.max(0, ...rows.map((r) => r.start + r.ms))
  return { timed: true, rows, scale, notes, total }
}

/* Bar geometry in percent of the axis; a non-zero bar is at least `minPct` wide so it stays visible. */
export function barGeom(row, scale, minPct = 0.4) {
  if (!(scale > 0)) return { left: 0, width: 0 }
  const left = Math.min(100, Math.max(0, (row.start / scale) * 100))
  let width = Math.max(0, (row.ms / scale) * 100)
  if (row.ms > 0) width = Math.max(minPct, width)
  return { left, width: Math.min(width, 100 - left) }
}

/* Request latency tooltip by its source: trace timing (exact) or the usage row (~ response finished). */
export function latencyTitle(source) {
  return source === 'usage' ? 'request latency: arrival at the proxy -> reply usage received (≈ response finished)'
    : 'request latency: arrival at the proxy -> response finished'
}

/* Window percentiles (/api/trace/graph `timing`) as label/p50/p95 rows; [] when none were recorded. */
export function windowTimingRows(timing) {
  if (!timing || typeof timing !== 'object' || !(Number(timing.requests) > 0)) return []
  return [['cc_pre_ms', 'AQ pre-processing', TIMING_COLORS.cc], ['upstream_ttfb_ms', 'Wait for first byte', TIMING_COLORS.wait],
    ['total_ms', 'Total (sent upstream)', TIMING_COLORS.total]]
    .map(([k, label, color]) => ({ key: k, label, color, p50: timing[k] && timing[k].p50, p95: timing[k] && timing[k].p95 }))
    .filter((r) => fin(r.p50) || fin(r.p95))
}
