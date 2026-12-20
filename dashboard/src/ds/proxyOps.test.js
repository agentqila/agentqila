import test from 'node:test'
import assert from 'node:assert/strict'
import { pct, num, ms, secs, DASH, opsQuery, rangeOf, opsModel, clientRows, clientSum, scopeLine } from './proxyOps.js'

const base = () => ({
  range: '24h', clients: null, totals: { calls: 11 },
  provider: { basis: 'HTTP status', requests: 13, ok: 11, failed: 2, unreachable: 0, rate_limited: 1, server_errors: 1, client_errors: 0,
    ok_pct: 84.62, rate_limited_pct: 7.69, server_error_pct: 7.69, upstream_ttfb_p50_ms: 50, upstream_ttfb_p95_ms: 80,
    reply_latency_p50_ms: 1000, reply_latency_p95_ms: null },
  stream: { basis: 'completion', streamed: 10, complete: 6, incomplete: 1, failed: 1, blocked: 1, client_gone: 1, success_rate_pct: 75, unknown: 1,
    by_termination: [{ completion: 'complete', termination: 'terminal_event', calls: 6 }] },
  policy: { basis: 'b', blocked_streams: 1, blocked_requests: 1 },
  delivery: { basis: 'streams only', client_gone: 1, client_gone_pct: 10 },
  usage: { basis: 'usage_basis', measured: 6, partial: 3, estimated: 1, missing: 0, unknown: 1, estimated_rows: 1, measured_pct: 60 },
  recording: null, replicas: null,
  by_client: [{ client: 'alpha', calls: 6 }, { client: 'beta', calls: 4 }, { client: '', calls: 1 }],
})
const card = (cards, id) => cards.find((c) => c.id === id)

test('unknown figures are em dashes, never 0 or 0 %', () => {
  assert.equal(pct(null), DASH); assert.equal(pct(undefined), DASH); assert.equal(pct(0), '0%')
  assert.equal(num(null), DASH); assert.equal(num(0), '0'); assert.equal(num(1234), '1,234')
  assert.equal(ms(null), DASH); assert.equal(ms(50), '50 ms'); assert.equal(secs(null), DASH); assert.equal(secs(30), '30 s'); assert.equal(secs(600), '10 min')
})

test('a response without the sections is not a view', () => {
  assert.equal(opsModel(null), null); assert.equal(opsModel({}), null); assert.equal(opsModel({ provider: {} }), null)
})

test('seven cards, one question each, none blends the others', () => {
  const cards = opsModel(base())
  assert.deepEqual(cards.map((c) => c.id), ['provider', 'stream', 'policy', 'delivery', 'usage', 'recording', 'replicas'])
  for (const c of cards) assert.ok(c.question && c.headline.label, c.id)
})

test('stream success excludes blocked and client gone, and says so', () => {
  const s = card(opsModel(base()), 'stream')
  assert.equal(s.headline.value, '75%')
  assert.match(s.note, /complete \/ \(complete \+ incomplete \+ failed\)/)
  assert.ok(s.rows.some((r) => r.label.startsWith('Not counted') && r.value === '1, 1'))
})

test('a block is policy working, never a failure', () => {
  const cards = opsModel(base())
  const pol = card(cards, 'policy')
  assert.equal(pol.tone, 'enforcement'); assert.equal(pol.headline.value, '1'); assert.match(pol.note, /not counted as a failure/)
  assert.equal(card(cards, 'provider').rows.find((r) => r.label === 'Could not be reached').value, '0')
})

test('recording and replicas are unknown (em dash with a reason) when the server sent null', () => {
  const cards = opsModel(base())
  for (const id of ['recording', 'replicas']) {
    const c = card(cards, id)
    assert.equal(c.headline.value, DASH); assert.equal(c.rows.length, 0); assert.match(c.note, /Not available/)
  }
})

test('recording and replicas show their numbers when present', () => {
  const d = base()
  d.recording = { outbox_backlog: 3, backlog_age_s: 42, optional_dropped: 5, mandatory_quarantined: 0, outbox: true, locked_by_other: false }
  d.replicas = { registered: 3, live: 2, not_ready: 1, key_mismatch: 0, oldest_heartbeat_age_s: 4 }
  const cards = opsModel(d)
  assert.equal(card(cards, 'recording').headline.value, '3')
  assert.equal(card(cards, 'recording').rows.find((r) => r.label === 'Oldest waiting').value, '42 s')
  assert.equal(card(cards, 'replicas').headline.value, '2 of 3')
})

test('estimated usage is labelled est.', () => {
  const u = card(opsModel(base()), 'usage')
  assert.equal(u.tone, 'estimate'); assert.equal(u.rows.find((r) => r.label === 'Estimated').est, true); assert.match(u.note, /^est\./)
  const none = base(); none.usage.estimated = 0
  assert.equal(card(opsModel(none), 'usage').note, '')
})

test('an empty window is dashes in every rate', () => {
  const d = base()
  d.provider.ok_pct = null; d.stream.success_rate_pct = null; d.usage.measured_pct = null
  const cards = opsModel(d)
  assert.equal(card(cards, 'provider').headline.value, DASH)
  assert.equal(card(cards, 'stream').headline.value, DASH)
  assert.equal(card(cards, 'usage').headline.value, DASH)
})

test('the query keeps the range and the clients, and refuses an unknown range', () => {
  assert.equal(opsQuery('7d', ''), '/api/proxy-ops?range=7d')
  assert.equal(opsQuery('7d', 'a,b'), '/api/proxy-ops?range=7d&clients=a,b')
  assert.equal(opsQuery('1y', ''), '/api/proxy-ops?range=24h')
  assert.equal(rangeOf('30d'), '30d')
})

test('the clients partition adds up to the total', () => {
  const d = base()
  assert.equal(clientSum(d), d.totals.calls)
  assert.deepEqual(clientRows(null), [])
  assert.match(scopeLine(d, 'alpha'), /11 recorded calls from the selected clients/)
  assert.equal(scopeLine(d, ''), '11 recorded calls in this range')
})
