import test from 'node:test'
import assert from 'node:assert/strict'
import { buildTurnRows, sortTurnRows } from './runTurns.js'
import { callsOfTurn, callTabLinks, cleanTurnView, filterBannerText, heldByTurn, latencyPcts, heldText, nextStep, shownOfText, sortSentence, turnActions, turnViewFlags } from './runTurnsView.js'
import { REGISTER, registerProblems } from './capture/registry.js'

const ROOT = '11111111-1111-1111-1111-111111111111'
const SUB = '22222222-2222-2222-2222-222222222222'
const urlOf = (id, tab, extra = {}) => `/runs/${id}?tab=${tab}&${new URLSearchParams(extra)}`
let n = 0
const req = (o) => ({ request_id: 'q' + (n++), run_id: ROOT, turn_seq: 1, created_at: '2026-11-02T10:00:00Z', model: 'claude-sonnet-5-5',
  input_tokens: 1, output_tokens: 1, cost_usd: 0.5, latency_ms: 100, ...o })

test('view flags: Secured hides titles, Debug shows ids, unknown falls back to Normal', () => {
  assert.deepEqual([turnViewFlags('secured').showTitle, turnViewFlags('secured').showIds], [false, false])
  assert.deepEqual([turnViewFlags('normal').showTitle, turnViewFlags('normal').showIds], [true, false])
  assert.deepEqual([turnViewFlags('debug').showTitle, turnViewFlags('debug').showIds], [true, true])
  assert.equal(cleanTurnView('weird'), 'normal'); assert.match(turnViewFlags('secured').desc, /metadata only/)
})

test('shown of: N shown of M, or all shown', () => {
  assert.equal(shownOfText(12, 111), '12 shown of 111'); assert.equal(shownOfText(100, 40), '40 shown'); assert.equal(shownOfText(0, 0), '0 shown')
})

test('sort sentence names the column and direction', () => {
  assert.match(sortSentence('cost', 'desc'), /Cost \(descending\)\. Click a column title to sort/); assert.match(sortSentence('agent', 'asc'), /Agent \(ascending\)/)
})

test('sorting by agent is alphabetical and keeps rows without a value last for numbers', () => {
  const rows = buildTurnRows({ requests: [req({ turn_seq: 1 }), req({ turn_seq: 2, run_id: SUB }), req({ turn_seq: 3, run_id: SUB }), req({ turn_seq: 3, run_id: ROOT })], turns: [], rootRunId: ROOT })
  const asc = sortTurnRows(rows, 'agent', 'asc').map((r) => r.seq)
  assert.deepEqual(asc.slice().sort(), [1, 2, 3])
  assert.equal(rows.find((r) => r.seq === 2).events.length, 0)
  const q = sortTurnRows(rows, 'quality', 'desc'); assert.equal(q.length, 3)
})

test('calls of a turn: LLM calls with status words and tool calls from the timeline, in time order, no invented quality', () => {
  const rows = buildTurnRows({
    requests: [req({ created_at: '2026-11-02T10:00:00Z' }), req({ blocked: true, created_at: '2026-11-02T10:00:09Z', latency_ms: undefined }), req({ miss: true, warned: true, created_at: '2026-11-02T10:00:02Z' })],
    turns: [{ turn_seq: 1, events: [{ kind: 'tool', name: 'Bash', status: 'error', duration_ms: 400, time: '2026-11-02T10:00:01Z', span_id: 's1' },
      { kind: 'agent', name: 'Explore', status: 'ok', duration_ms: 90, time: '2026-11-02T10:00:03Z' }, { kind: 'request', name: 'x' }] }],
    rootRunId: ROOT })
  const calls = callsOfTurn(rows[0])
  assert.equal(calls.length, 5)
  assert.deepEqual(calls.map((c) => c.kind), ['llm', 'tool', 'llm', 'agent', 'llm'])
  assert.equal(calls[1].status, 'ERROR'); assert.equal(calls[1].tone, 'bad'); assert.equal(calls[1].cost, null)
  assert.equal(calls[2].status, 'WARN'); assert.match(calls[2].what, /cache miss/)
  assert.equal(calls[4].status, 'BLOCKED'); assert.equal(calls[4].ms, null)
  assert.ok(calls.every((c) => !('q' in c)))
})

test('per-call tabs: seven, linked where a page exists, Compliance and content tabs disabled with a reason', () => {
  const t = callTabLinks(ROOT, 3, 'abc', urlOf)
  assert.deepEqual(t.map((x) => x.label), ['Input / Output', 'AQ Pipeline', 'Context', 'Security', 'Quality', 'Compliance', 'Meta'])
  assert.match(t[0].to, /tab=trace/); assert.match(t[0].to, /request=abc/); assert.match(t[3].to, /tab=warnings/)
  assert.equal(t[5].to, null); assert.match(t[5].reason, /compliance/i)
  const tool = callTabLinks(ROOT, 3, null, urlOf); assert.equal(tool[0].to, null); assert.match(tool[0].reason, /LLM call/)
  const sec = callTabLinks(ROOT, 3, 'abc', urlOf, { secured: true }); assert.equal(sec[0].to, null); assert.match(sec[0].reason, /Secured/); assert.ok(sec[1].to)
})

test('next step follows the wireframe rule and falls back to Open turn when an action is not available', () => {
  assert.equal(nextStep({ quality: 0.3 }, { canTestFix: true }), 'fix')
  assert.equal(nextStep({ quality: 0.3 }, {}), 'open')
  assert.equal(nextStep({ quality: null, blocked: 1, warned: 2 }, { canMarkExpected: true }), 'open')
  assert.equal(nextStep({ quality: null, warned: 2 }, { canMarkExpected: true }), 'expected')
  assert.equal(nextStep({ quality: null, warned: 2 }, {}), 'open')
  assert.equal(nextStep({ quality: null }, { hasPrev: true }), 'compare')
  assert.equal(nextStep({ quality: null }, {}), 'open')
})

test('actions: five, replay links to the turn, test a fix and mark expected disabled with a reason (no endpoint)', () => {
  const row = { seq: 4, firstRequestId: 'r9', quality: null, warned: 1, blocked: 0, errors: 0 }
  const a = turnActions(row, { runId: ROOT, hasPrev: true, urlOf })
  assert.deepEqual(a.map((x) => x.label), ['Open turn', 'Compare with previous turn', 'Test a fix', 'Replay with another model', 'Mark expected'])
  assert.equal(a[3].to, `/runs/${ROOT}/replay?turn=4`); assert.equal(a[3].kind, 'link')
  for (const id of ['fix', 'expected']) { const x = a.find((y) => y.id === id); assert.equal(x.kind, 'disabled'); assert.ok(x.reason.length > 10) }
  assert.equal(a.filter((x) => x.primary).length, 1); assert.equal(a.find((x) => x.primary).id, 'open')
  const first = turnActions({ ...row, firstRequestId: null }, { runId: ROOT, hasPrev: false, urlOf })
  assert.equal(first[0].kind, 'disabled'); assert.equal(first[1].kind, 'disabled')
  const on = turnActions(row, { runId: ROOT, hasPrev: true, urlOf, caps: { markExpected: true } })
  assert.equal(on.find((x) => x.id === 'expected').kind, 'toggle'); assert.equal(on.find((x) => x.primary).id, 'expected')
})

test('held per turn: only the live holds of this run family; text says held now or earlier', () => {
  const paused = [{ run_id: ROOT, turn: 2 }, { run_id: SUB, turn: 2 }, { run_id: 'other', turn: 2 }, { run_id: ROOT }]
  const m = heldByTurn(paused, new Set([ROOT, SUB]))
  assert.equal(m.get(2), 2); assert.equal(m.get(0), 1); assert.equal(m.has(5), false)
  assert.equal(heldText({}, 2), 'H held x2'); assert.equal(heldText({ held: true }, 0), 'H held earlier'); assert.equal(heldText({}, 0), '')
})

test('filter banner text names the agent and the window', () => {
  const a = Date.parse('2026-10-29T08:00:00'), b = Date.parse('2026-10-29T12:00:00')
  assert.match(filterBannerText('Main agent', a, b), /^Main agent, Oct 29, 08:00 to 12:00$/)
  assert.match(filterBannerText('', null, null), /^All agents$/); assert.match(filterBannerText('X', a, null), /to now$/)
})

test('capture register stays valid and holds the Turns items', () => {
  assert.deepEqual(registerProblems(), [])
  for (const id of ['rt-quality', 'rt-evaluation', 'rt-data-classes', 'rt-held-history', 'rt-debug-history']) assert.ok(REGISTER.some((e) => e.id === id), id)
})

test('latency percentiles of a turn: nearest rank, null when no latency was recorded', () => {
  const rows = buildTurnRows({ requests: [100, 200, 300, 400, 1000].map((l) => req({ latency_ms: l })), turns: [], rootRunId: ROOT })
  assert.deepEqual(latencyPcts(rows[0]), { p50: 300, p95: 1000, n: 5 })
  assert.equal(latencyPcts({ reqs: [{}] }), null); assert.equal(latencyPcts(null), null)
})
