import { test } from 'node:test'
import assert from 'node:assert/strict'
import { fmtMsFine, timingOf, timingRows, barGeom, windowTimingRows, latencyTitle, TIMING_COLORS } from './traceTiming.js'

const STEPS = [
  { seq: 1, component: 'provider_policy', duration_ms: 0.5 },
  { seq: 2, component: 'ask_first', duration_ms: 0 },
  { seq: 3, component: 'log_collapse', duration_ms: 4 },
  { seq: 4, component: 'dedup', duration_ms: 1.5 },
  { seq: 5, component: 'forward', duration_ms: 200, detail: { timing: { cc_pre_ms: 12 } } },
  { seq: 6, component: 'response_scan', duration_ms: 0.2 },
]
const LABELS = { provider_policy: 'Provider policy', log_collapse: 'Log collapse', dedup: 'Dedup' }

test('fmtMsFine', () => {
  assert.equal(fmtMsFine(null), '-')
  assert.equal(fmtMsFine('x'), '-')
  assert.equal(fmtMsFine(0.421), '0.42ms')
  assert.equal(fmtMsFine(0.001), '0ms')
  assert.equal(fmtMsFine(12.4), '12ms')
  assert.equal(fmtMsFine(1234), '1.23s')
  assert.equal(fmtMsFine(12500), '12.5s')
  assert.equal(fmtMsFine(125000), '2m 05s')
})

test('timingOf prefers the top-level block, else a step detail', () => {
  assert.deepEqual(timingOf({ timing: { total_ms: 5 }, steps: STEPS }), { total_ms: 5 })
  assert.deepEqual(timingOf({ timing: null, steps: STEPS }), { cc_pre_ms: 12 })
  assert.equal(timingOf({ steps: [] }), null)
  assert.equal(timingOf(null), null)
})

test('timed request: phases on one axis, component bars inside AQ pre-processing', () => {
  const t = { cc_pre_ms: 12, upstream_ttfb_ms: 300, stream_ms: 88, total_ms: 401, streamed: true, lock_wait_ms: 2 }
  const r = timingRows(t, STEPS, LABELS)
  assert.equal(r.timed, true)
  const by = Object.fromEntries(r.rows.map((x) => [x.key, x]))
  assert.deepEqual([by.cc_pre.start, by.cc_pre.ms], [0, 12])
  assert.deepEqual([by.wait.start, by.wait.ms], [12, 300])
  assert.deepEqual([by.stream.start, by.stream.ms, by.stream.label], [312, 88, 'Streaming'])
  assert.deepEqual([by.total.start, by.total.ms], [0, 401])
  // components (no zero-duration, no forward/response): policy, lock wait, log collapse, dedup, end to end
  const subs = r.rows.filter((x) => x.sub)
  assert.deepEqual(subs.map((x) => x.key), ['pre:provider_policy', 'pre:lock_wait', 'pre:log_collapse', 'pre:dedup'])
  assert.deepEqual(subs.map((x) => x.start), [0, 0.5, 2.5, 6.5])
  assert.equal(r.scale, 401)
  assert.ok(r.notes[0].includes('outside the listed components'))
  assert.equal(by.wait.color, TIMING_COLORS.wait)
})

test('non-stream, interrupted and not-forwarded requests', () => {
  assert.equal(timingRows({ cc_pre_ms: 1, upstream_ttfb_ms: 2, stream_ms: 3, total_ms: 7, streamed: false }, [], {})
    .rows.find((x) => x.key === 'stream').label, 'Response body')
  const i = timingRows({ cc_pre_ms: 1, upstream_ttfb_ms: 2, stream_ms: 3, total_ms: 7, interrupted: true }, [], {})
  assert.ok(i.notes.some((n) => n.includes('interrupted')))
  const a = timingRows({ cc_pre_ms: 4, total_ms: 9 }, [], {})
  assert.deepEqual(a.rows.map((x) => x.key), ['cc_pre', 'total'])
  assert.ok(a.notes.some((n) => n.includes('Not forwarded')))
})

test('older request: only the recorded component durations, never zero phases', () => {
  const r = timingRows(null, STEPS, LABELS)
  assert.equal(r.timed, false)
  assert.equal(r.total, null)
  assert.deepEqual(r.rows.map((x) => x.key), ['provider_policy', 'log_collapse', 'dedup'])
  assert.equal(r.scale, 6)
  assert.ok(!r.rows.some((x) => ['wait', 'stream', 'total'].includes(x.key)))
  // a timing block with only t_received is still "not timed"
  assert.equal(timingRows({ t_received: '2026-10-11T00:00:00Z' }, STEPS, LABELS).timed, false)
})

test('barGeom', () => {
  assert.deepEqual(barGeom({ start: 0, ms: 50 }, 200), { left: 0, width: 25 })
  assert.deepEqual(barGeom({ start: 100, ms: 0.01 }, 200), { left: 50, width: 0.4 })
  assert.deepEqual(barGeom({ start: 199.9, ms: 5 }, 200).left + barGeom({ start: 199.9, ms: 5 }, 200).width, 100)
  assert.deepEqual(barGeom({ start: 0, ms: 5 }, 0), { left: 0, width: 0 })
})

test('windowTimingRows', () => {
  assert.deepEqual(windowTimingRows(null), [])
  assert.deepEqual(windowTimingRows({ requests: 0 }), [])
  const rows = windowTimingRows({ requests: 3, cc_pre_ms: { p50: 5, p95: 9 }, upstream_ttfb_ms: { p50: null, p95: null },
    total_ms: { p50: 400, p95: 900 } })
  assert.deepEqual(rows.map((r) => [r.key, r.p50, r.p95]), [['cc_pre_ms', 5, 9], ['total_ms', 400, 900]])
})

test('labels: first byte, total sent upstream, latency source', () => {
  const r = timingRows({ cc_pre_ms: 1, upstream_ttfb_ms: 2, total_ms: 3 }, [], {})
  assert.equal(r.rows.find((x) => x.key === 'wait').label, 'Wait for first byte')
  const w = windowTimingRows({ requests: 1, upstream_ttfb_ms: { p50: 1, p95: 2 }, total_ms: { p50: 3, p95: 4 } })
  assert.deepEqual(w.map((x) => x.label), ['Wait for first byte', 'Total (sent upstream)'])
  assert.ok(latencyTitle('usage').includes('≈ response finished'))
  assert.ok(!latencyTitle('trace').includes('≈'))
})

test('tool_filter is pre-request work; tool_withhold (on the reply) is not', () => {
  const steps = [
    { seq: 1, component: 'tool_filter', duration_ms: 0.3 },
    { seq: 2, component: 'forward', duration_ms: 200 },
    { seq: 3, component: 'tool_withhold', duration_ms: 0.4 },
  ]
  const r = timingRows({ cc_pre_ms: 1, upstream_ttfb_ms: 100, total_ms: 101 }, steps, { tool_filter: 'Tool filter' })
  const keys = r.rows.map((x) => x.label)
  assert.ok(keys.includes('Tool filter'), keys.join(','))
  assert.ok(!r.rows.some((x) => x.label === 'tool_withhold' || x.label === 'Tool withhold'), keys.join(','))
})
