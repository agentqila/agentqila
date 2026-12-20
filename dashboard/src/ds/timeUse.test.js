import test from 'node:test'
import assert from 'node:assert/strict'
import {
  shares, IDLE_COPY, gapText, statusText, untimedText, headline, dailyHeadline, dailyUrl, runTimeUseUrl, viewState,
  truncatedText, topSlowest, shareAlt, unpricedText, bucketRows, dailyRows, TIME_COLORS, dailyRequest, shouldPoll,
} from './timeUse.js'

test('shares round so the three segments sum to exactly 100 (largest remainder)', () => {
  for (const [m, t, i] of [[1, 1, 1], [333, 333, 334], [2, 3, 5], [1, 0, 0], [10, 20, 70], [1, 1, 98], [7, 7, 7]]) {
    const s = shares(m, t, i)
    assert.equal(s.model + s.tools + s.idle, 100, `${m},${t},${i}`)
  }
  assert.deepEqual(shares(1, 1, 1), { model: 34, tools: 33, idle: 33 })
  assert.deepEqual(shares(0, 0, 0), { model: 0, tools: 0, idle: 0 })
  assert.deepEqual(shares(-5, null, 'x'), { model: 0, tools: 0, idle: 0 })
})

test('idle copy says the proxy cannot tell who was waiting', () => {
  assert.match(IDLE_COPY, /the proxy cannot tell whether a person or the client was waiting/)
})

test('gap text: priced recache, expired at $0, warm', () => {
  assert.equal(gapText({ cache_expired: true, recache_usd: 0.42 }), 'cache expired, re-cache ≈ $0.42 estimated')
  assert.equal(gapText({ cache_expired: true, recache_usd: 0 }), 'cache expired, re-cache $0')
  assert.equal(gapText({ cache_expired: false, recache_usd: 0 }), 'cache still warm')
})

test('running and untimed', () => {
  assert.equal(statusText({ running: true }), 'running')
  assert.equal(statusText({ running: false }), 'finished')
  assert.equal(untimedText(3), '3 calls not timed')
  assert.equal(untimedText(1), '1 call not timed')
  assert.equal(untimedText(0), '')
})

test('headline sentence (D38 action line)', () => {
  const t = { model_ms: 400, tool_ms: 220, idle_ms: 380, recache_usd: 0.84,
    gaps: [{ cache_expired: true, recache_usd: 0.42 }, { cache_expired: true, recache_usd: 0.42 }, { cache_expired: false }] }
  assert.equal(headline(t), '38% of this run was idle; 2 pauses expired the cache (≈$0.84 estimated)')
  assert.equal(headline({ ...t, gaps: [{ cache_expired: true }], recache_usd: 0 }), '38% of this run was idle; 1 pause expired the cache ($0)')
  assert.equal(headline({ ...t, gaps: [] }), '38% of this run was idle; no pause expired the cache')
  assert.equal(headline({ ...t, running: true, gaps: [] }), '38% of this run so far was idle; no pause expired the cache')
  assert.equal(headline({ model_ms: 0, tool_ms: 0, idle_ms: 0 }), 'No timed activity in this run yet')
  assert.equal(dailyHeadline([{ model_ms: 50, tool_ms: 0, idle_ms: 50, recache_usd: 0.5 }, { model_ms: 100, tool_ms: 0, idle_ms: 0, recache_usd: 0.25 }], 7),
    '25% of the last 7 days was idle; idle pauses cost ≈$0.75 in re-cache (estimated)')
  assert.equal(dailyHeadline([], 7), 'No runs with timed activity in the last 7 days')
})

test('daily URL carries clients only when a subset is selected', () => {
  assert.equal(dailyUrl(7, ['codex'], ['claude_code', 'codex']), '/api/time-use/daily?days=7&clients=codex')
  assert.equal(dailyUrl(7, [], ['claude_code', 'codex']), '/api/time-use/daily?days=7')
  assert.equal(dailyUrl(7, ['claude_code', 'codex'], ['claude_code', 'codex']), '/api/time-use/daily?days=7')
  assert.equal(dailyUrl(30, [''], ['codex', '']), '/api/time-use/daily?days=30&clients=(unknown)')
  assert.equal(runTimeUseUrl('a b'), '/api/runs/a%20b/time-use')
})

test('view state: failed filtered load never keeps the previous figures', () => {
  const prev = { available: true, days: [{ day: '2026-11-06' }] }
  const f = viewState({ clientsQ: 'codex', ok: false, data: null, prev })
  assert.equal(f.kind, 'error'); assert.equal(f.data, null); assert.match(f.note, /selected clients/)
  const u = viewState({ clientsQ: '', ok: false, data: null, prev })
  assert.equal(u.kind, 'ready'); assert.equal(u.data, prev)
  assert.equal(viewState({ clientsQ: '', ok: false, data: null, prev: null }).kind, 'error')
  const old = viewState({ clientsQ: '', ok: true, data: { available: false, days: [] }, prev })
  assert.equal(old.kind, 'unavailable'); assert.match(old.note, /time-use needs a newer core/)
  assert.equal(viewState({ clientsQ: '', ok: true, data: { available: true, days: [] }, prev: null }).kind, 'empty')
  const tr = viewState({ clientsQ: '', ok: true, data: { available: true, truncated: true, days: [{ day: 'd' }] }, prev: null })
  assert.equal(tr.kind, 'ready'); assert.equal(tr.truncated, 'showing a partial set of runs')
  assert.equal(truncatedText({ truncated: true, run_cap: 500 }, 'daily'), 'showing the first 500 runs')
  const run = viewState({ clientsQ: '', ok: true, data: { available: true, running: true, wall_ms: 5 }, prev: null })
  assert.equal(run.kind, 'ready'); assert.equal(run.status, 'running')
})

test('truncated, unpriced, slowest, alt text, rows, palette', () => {
  assert.equal(truncatedText({ truncated: false }, 'daily'), '')
  assert.equal(truncatedText({ truncated: true }, 'run'), 'showing the first rows only; totals are partial')
  assert.equal(unpricedText({ recache_unpriced: true, unpriced_calls: 2 }), '2 calls on an unpriced model count as $0 (not priced)')
  assert.equal(unpricedText({ recache_unpriced: false }), '')
  const sl = topSlowest([1, 2, 3, 4, 5, 6, 7].map(i => ({ label: 't' + i, ms: i, spans: 1 })))
  assert.deepEqual(sl.map(s => s.label), ['t7', 't6', 't5', 't4', 't3'])
  assert.equal(shareAlt({ model_ms: 1, tool_ms: 1, idle_ms: 1, wall_ms: 3000 }), 'Model 34%, tools 33%, idle 33% of 3.0s')
  assert.deepEqual(bucketRows([{ bucket: '<30s', gaps: 2, ms: 1500 }]), [{ bucket: '<30s', gaps: 2, time: '1.5s' }])
  assert.deepEqual(dailyRows([{ day: '2026-11-06', model_ms: 60000, tool_ms: 120000, idle_ms: 0 }]),
    [{ day: '2026-11-06', Model: 1, Tools: 2, Idle: 0 }])
  assert.equal(new Set(Object.values(TIME_COLORS)).size, 3)
})

test('palette pinned to request-timing slots 1-2-3 in order', async () => {
  const { TIMING_COLORS } = await import('../traceTiming.js')
  assert.deepEqual(TIME_COLORS, { model: TIMING_COLORS.cc, tools: TIMING_COLORS.wait, idle: TIMING_COLORS.stream })
  assert.deepEqual(TIME_COLORS, { model: '#3987e5', tools: '#d95926', idle: '#199e70' })
})

test('dailyRequest: the one production request path', () => {
  const list = [{ client: 'claude_code', calls: 3 }, { client: 'codex', calls: 2 }]
  const codex = dailyRequest(7, ['codex'], list)
  assert.deepEqual(codex, { base: '/api/time-use/daily?days=7', clientsQ: 'codex', filtered: true, url: '/api/time-use/daily?days=7&clients=codex' })
  for (const sel of [[], ['claude_code', 'codex']]) {
    const r = dailyRequest(7, sel, list)
    assert.equal(r.clientsQ, ''); assert.equal(r.filtered, false); assert.equal(r.url, '/api/time-use/daily?days=7')
  }
  assert.equal(dailyRequest(7, ['codex'], []).url, '/api/time-use/daily?days=7&clients=codex')  // list down: selection kept
})

test('poll the run panel only while running', () => {
  assert.equal(shouldPoll({ kind: 'ready', status: 'running' }), true)
  assert.equal(shouldPoll({ kind: 'ready', status: 'finished' }), false)
  assert.equal(shouldPoll({ kind: 'empty', data: { running: true } }), true)
  assert.equal(shouldPoll(null), false)
  assert.equal(shouldPoll({ kind: 'error' }), false)
})
