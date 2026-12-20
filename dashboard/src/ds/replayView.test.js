import test from 'node:test'
import assert from 'node:assert/strict'
import { contentGate, parseTurns, scopeTurns, scopeText, recordedMeasures, recordedPerTurn, percentile, measureRows, modelsSeen, replayBlockedReason, confirmText, REPLAY_NOT_BUILT, turnsOf } from './replayView.js'

const on = { recording: { store_content: true, content_protection: 'redacted' }, rows: 12, vault_key: true }

test('contentGate: loading, unknown, none, forbidden, stored', () => {
  assert.equal(contentGate(null, 'admin').state, 'loading')
  assert.equal(contentGate({}, 'admin').state, 'unknown')
  assert.equal(contentGate(on, 'admin', 'boom').state, 'unknown')
  assert.equal(contentGate({ recording: { store_content: false }, rows: 0 }, 'admin').state, 'none')
  assert.equal(contentGate({ recording: { store_content: true }, rows: 0 }, 'admin').state, 'none')
  assert.equal(contentGate(on, 'viewer').state, 'forbidden')
  const g = contentGate(on, 'operator')
  assert.equal(g.state, 'stored'); assert.ok(g.ok); assert.match(g.note, /redacted/)
  assert.match(contentGate({ ...on, recording: { store_content: true, content_protection: 'tokenized' }, vault_key: false }, 'admin').note, /vault key is not set/)
  assert.ok(!contentGate({ recording: { store_content: false } }, 'admin').ok)
})

test('parseTurns: lists and ranges, only existing turns', () => {
  assert.deepEqual(parseTurns('3, 5 7', [1, 3, 5, 7]), [3, 5, 7])
  assert.deepEqual(parseTurns('2-4,9', [1, 2, 3, 4]), [2, 3, 4])
  assert.deepEqual(parseTurns('x,-1,99', [1]), [])
  assert.deepEqual(parseTurns('', [1]), [])
})

test('scopeTurns and scopeText', () => {
  const all = [1, 2, 3]
  assert.deepEqual(scopeTurns('turn', { turn: '2', all }), [2])
  assert.deepEqual(scopeTurns('turn', { turn: '9', all }), [3])
  assert.deepEqual(scopeTurns('turn', { all: [] }), [])
  assert.deepEqual(scopeTurns('run', { all }), all)
  assert.deepEqual(scopeTurns('sel', { selectedText: '1,3', all }), [1, 3])
  assert.equal(scopeText('run', all, 3), 'the whole run (3 turns)')
  assert.equal(scopeText('sel', [1, 3], 3), '2 selected turns (1, 3)')
  assert.equal(scopeText('turn', [2], 3), 'turn 2')
  assert.equal(scopeText('sel', [], 3), 'no turns selected')
})

const reqs = [
  { turn_seq: 1, cost_usd: 0.5, input_tokens: 10, cache_read_tokens: 90, cache_write_tokens: 0, output_tokens: 5, latency_ms: 1000, warned: true, has_usage: true, priced: true },
  { turn_seq: 1, cost_usd: 0.25, input_tokens: 10, cache_read_tokens: 0, cache_write_tokens: 0, output_tokens: 5, latency_ms: 3000, blocked: true, has_usage: true, priced: false },
  { turn_seq: 2, cost_usd: 1, input_tokens: 1, output_tokens: 1, latency_ms: null, model: 'm1' },
]

test('recordedMeasures and per turn', () => {
  const m = recordedMeasures(reqs, [1])
  assert.equal(m.requests, 2); assert.equal(m.costUsd, 0.75); assert.equal(m.inTokens, 110); assert.equal(m.outTokens, 10)
  assert.equal(m.warned, 1); assert.equal(m.blocked, 1); assert.equal(m.unpriced, 1)
  assert.equal(m.latency.p50, 2000); assert.equal(m.latency.known, 2)
  assert.equal(recordedMeasures(reqs, [2]).latency, null)
  assert.deepEqual(recordedPerTurn(reqs, [1, 2]).map((r) => r.turn), [1, 2])
  assert.equal(recordedMeasures([], [1]).requests, 0)
})

test('percentile, turnsOf, modelsSeen', () => {
  assert.equal(percentile([], 0.5), null)
  assert.equal(percentile([1, 2, 3, 4], 0.5), 2.5)
  assert.deepEqual(turnsOf([{ turn_seq: 3 }, { turn_seq: 0 }, { turn_seq: 1 }, { turn_seq: 3 }]), [1, 3])
  assert.deepEqual(modelsSeen([{ model: 'a' }, { model: 'b' }, { model: 'a' }, {}]), [{ model: 'a', calls: 2 }, { model: 'b', calls: 1 }])
})

test('measureRows never fills B; A is null when not recorded', () => {
  const rows = measureRows(recordedMeasures(reqs, [1]))
  assert.equal(rows.length, 6)
  assert.ok(rows.every((r) => r.bId === 'replay-b-measures'))
  assert.equal(rows.find((r) => r.key === 'cost').a, '$0.75 (some calls unpriced)')
  assert.equal(rows.find((r) => r.key === 'tok').a, '110 / 10')
  assert.equal(rows.find((r) => r.key === 'det').a, null)
  assert.equal(measureRows(recordedMeasures([], [1])).find((r) => r.key === 'cost').a, null)
})

test('replayBlockedReason order and confirmText', () => {
  const ok = { ok: true }
  assert.equal(replayBlockedReason({ ok: false, state: 'none', reason: 'why' }, [1]), 'why')
  assert.equal(replayBlockedReason({ ok: false, state: 'loading' }, [1]), 'Checking stored content')
  assert.match(replayBlockedReason(ok, []), /Pick at least one turn/)
  assert.equal(replayBlockedReason(ok, [1]), REPLAY_NOT_BUILT)
  assert.match(confirmText(null, 'opus'), /price per model/)
  assert.equal(confirmText(1.5, 'opus'), 'This will spend about $1.50 on opus. Tools are not run.')
})

test('replay gate: a count still running (rows 0, computing) is not read as "nothing stored"', () => {
  assert.notEqual(contentGate({ ...on, rows: 0, counts_state: 'computing' }, 'admin').state, 'none')
  assert.equal(contentGate({ ...on, rows: 0, counts_state: 'fresh' }, 'admin').state, 'none')
})
