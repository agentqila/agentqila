import test from 'node:test'
import assert from 'node:assert/strict'
import { buildTurnRows, compareTurns, filterRequests, guardText, agentText, previousTurn, qualityMark, sortTurnRows, turnFilter, turnKind, turnsGuide, hasFilter } from './runTurns.js'
import { buildHeat, timeBuckets, agentRowLabel, cellTurnsQuery, heatGuide } from './runHeat.js'
import { ACTIVE_WINDOW_MS, debugControl, runActivity } from './runDebug.js'

const ROOT = '11111111-1111-1111-1111-111111111111'
const SUB = '22222222-2222-2222-2222-222222222222'
let n = 0
const req = (o) => ({ request_id: 'r' + (n++), run_id: ROOT, turn_seq: 1, created_at: '2026-11-02T10:00:00Z', model: 'claude-sonnet-5-5',
  input_tokens: 10, cache_read_tokens: 5, cache_write_tokens: 0, output_tokens: 3, cost_usd: 0.5, latency_ms: 100, ...o })

test('turn kind: human, machine kinds are agent, empty is not classified, turn 0 is setup', () => {
  assert.equal(turnKind('human', 1), 'human'); assert.equal(turnKind('agent_message', 2), 'agent')
  assert.equal(turnKind('', 3), 'unclassified'); assert.equal(turnKind('human', 0), 'setup')
})

test('quality mark: LOW-Q under 0.5, arrow under 0.8, otherwise plain; missing is not scored', () => {
  assert.match(qualityMark(0.4).text, /LOW-Q/); assert.equal(qualityMark(0.4).flag, 'LOW-Q')
  assert.match(qualityMark(0.7).text, /^↓/); assert.equal(qualityMark(0.9).text, 'Q:0.90')
  assert.equal(qualityMark(null).text, 'not scored'); assert.equal(qualityMark(undefined).tone, 'none')
})

test('rows: tokens include cache, subagents counted, guard flags, latency is the slowest, missing latency is null', () => {
  const requests = [req({}), req({ run_id: SUB, latency_ms: 900, warned: true, created_at: '2026-11-02T10:00:05Z' }),
    req({ turn_seq: 2, latency_ms: undefined, blocked: true, error: true, created_at: '2026-11-02T10:01:00Z' })]
  const turns = [{ turn_seq: 1, title: 'Fix it', prompt_kind: 'human', requests: 9, cost_usd: 4.2 }, { turn_seq: 2, prompt_kind: 'hook' }]
  const rows = buildTurnRows({ requests, turns, rootRunId: ROOT })
  assert.deepEqual(rows.map((r) => r.seq), [2, 1])
  const t1 = rows[1]
  assert.equal(t1.kind, 'human'); assert.equal(t1.tokensIn, 30); assert.equal(t1.tokensOut, 6); assert.equal(t1.latencyMs, 900)
  assert.equal(t1.subagents, 1); assert.equal(t1.cost, 4.2); assert.equal(t1.requests, 9); assert.equal(agentText(t1), 'main + 1 subagent')
  assert.equal(guardText(t1), 'warned 1')
  assert.equal(rows[0].latencyMs, null); assert.equal(rows[0].kind, 'agent'); assert.equal(guardText(rows[0]), 'blocked 1'); assert.equal(rows[0].errors, 1)
  assert.equal(rows[0].quality, null)
  assert.equal(guardText({ warned: 0, blocked: 0 }), 'clear')
})

test('rows: filtered view uses the listed requests only; held flag only when the payload says so', () => {
  const rows = buildTurnRows({ requests: [req({ held_by_debug: true })], turns: [{ turn_seq: 1, cost_usd: 9, requests: 9 }], rootRunId: ROOT, filtered: true })
  assert.equal(rows[0].cost, 0.5); assert.equal(rows[0].requests, 1); assert.equal(rows[0].held, true)
  assert.equal(buildTurnRows({ requests: [req({})], turns: [], rootRunId: ROOT })[0].held, false)
})

test('rows: a quality score on requests gives the lowest', () => {
  const r = buildTurnRows({ requests: [req({ quality_score: 0.9 }), req({ quality_score: 0.3 })], turns: [], rootRunId: ROOT })[0]
  assert.equal(r.quality, 0.3)
})

test('sort: rows without the value go last either way; ties keep newest turn first', () => {
  const rows = [{ seq: 1, latencyMs: 5, cost: 1 }, { seq: 2, latencyMs: null, cost: 3 }, { seq: 3, latencyMs: 9, cost: 3 }]
  assert.deepEqual(sortTurnRows(rows, 'latency', 'desc').map((r) => r.seq), [3, 1, 2])
  assert.deepEqual(sortTurnRows(rows, 'latency', 'asc').map((r) => r.seq), [1, 3, 2])
  assert.deepEqual(sortTurnRows(rows, 'cost', 'desc').map((r) => r.seq), [3, 2, 1])
})

test('compare and previous turn', () => {
  const fmt = { usd: (v) => '$' + v.toFixed(2), tok: String, ms: (v) => v + 'ms' }
  const a = { seq: 2, cost: 2, tokensIn: 10, tokensOut: 1, latencyMs: null, requests: 3 }
  const b = { seq: 1, cost: 1, tokensIn: 40, tokensOut: 1, latencyMs: 5, requests: 3 }
  const c = compareTurns(a, b, fmt)
  assert.equal(c[0].delta, '+$1.00'); assert.equal(c[1].delta, '-30'); assert.equal(c[3].delta, 'needs data'); assert.equal(c[4].delta, '0')
  assert.equal(previousTurn([a, b, { seq: 0 }], 2).seq, 1); assert.equal(previousTurn([a], 2), null)
  assert.deepEqual(compareTurns(a, null, fmt), [])
})

test('guide, filter parsing and request filter', () => {
  assert.equal(turnsGuide([{ blocked: 0, errors: 0, quality: null }]).healthy, true)
  const g = turnsGuide([{ blocked: 2, errors: 1, quality: 0.2 }])
  assert.equal(g.healthy, false); assert.match(g.summary, /2 blocked.*1 errored.*1 low-quality/)
  const f = turnFilter((k) => ({ agent: SUB.toUpperCase(), from: '1793613600000', to: 'x' }[k]))
  assert.deepEqual(f, { agent: SUB, from: 1793613600000, to: null }); assert.equal(hasFilter(f), true)
  assert.equal(hasFilter(turnFilter(() => null)), false); assert.equal(turnFilter(() => 'bad').agent, '')
  const rs = [req({}), req({ run_id: SUB, created_at: '2026-11-02T10:05:00Z' })]
  assert.equal(filterRequests(rs, { agent: SUB }).length, 1)
  assert.equal(filterRequests(rs, { from: Date.parse('2026-11-02T10:01:00Z') }).length, 1)
  assert.equal(filterRequests(rs, { to: Date.parse('2026-11-02T10:01:00Z') }).length, 1)
})

test('heat: buckets span the requests, cells count per agent, max per metric, unattributed counted', () => {
  const requests = [req({ created_at: '2026-11-02T10:00:00Z' }), req({ created_at: '2026-11-02T10:00:00Z', warned: true, cost_usd: 1 }),
    req({ run_id: SUB, created_at: '2026-11-02T10:10:00Z', error: true }), req({ run_id: 'zzz' }), req({ run_id: null })]
  const agents = [{ run_id: ROOT, kind: 'main', running: true }, { run_id: SUB, kind: 'subagent', name: 'explorer' }]
  const h = buildHeat(requests, agents)
  assert.ok(h.buckets.length > 1 && h.buckets.length <= 12)
  assert.deepEqual(h.rows.map((r) => r.label), ['main (live)', 'explorer'])
  assert.equal(h.rows[0].cells[0].activity, 2)
  assert.equal(h.rows[0].cells[0].cost, 1.5); assert.equal(h.rows[0].cells[0].warnings, 1)
  assert.equal(h.rows[1].cells.at(-1).errors, 1); assert.equal(h.max.activity, 2); assert.equal(h.max.errors, 1)
  assert.equal(h.unattributed, 2)
  assert.deepEqual(cellTurnsQuery(h.rows[1], h.rows[1].cells[0]), { agent: SUB, from: String(h.buckets[0].start), to: String(h.buckets[0].end) })
})

test('heat: no requests, one instant, label without live flag, guide', () => {
  assert.deepEqual(timeBuckets([]), []); assert.equal(timeBuckets([req({})]).length, 1)
  assert.equal(agentRowLabel({ kind: 'subagent', run_id: SUB }), SUB.slice(0, 8))
  const empty = buildHeat([], [{ run_id: ROOT, kind: 'main' }])
  assert.match(heatGuide('activity', empty).answers, /No requests/)
  const hot = buildHeat([req({ error: true })], [{ run_id: ROOT, kind: 'main' }])
  assert.equal(heatGuide('errors', hot).healthy, false); assert.equal(heatGuide('warnings', hot).healthy, true)
})

test('run activity: held or a request within 5 minutes is active, otherwise finished', () => {
  const now = Date.parse('2026-11-02T10:10:00Z')
  assert.equal(runActivity({ lastActivity: '2026-11-02T10:08:00Z', now }).state, 'active')
  assert.equal(runActivity({ lastActivity: new Date(now - ACTIVE_WINDOW_MS - 1000).toISOString(), now }).label, 'Finished')
  assert.equal(runActivity({ lastActivity: '2020-01-01T00:00:00Z', held: 1, now }).state, 'active')
  assert.equal(runActivity({ now }).state, 'finished')
})

test('debug control: hidden when off or unavailable, Not allowed when denied, history button when finished', () => {
  const act = { state: 'active' }, fin = { state: 'finished' }
  assert.equal(debugControl('off', act).show, 'none'); assert.equal(debugControl(null, act).show, 'none')
  assert.equal(debugControl('denied', act).show, 'denied')
  assert.equal(debugControl('ok', act).button, 'Debug'); assert.equal(debugControl('ok', fin).button, 'Debug history')
})
