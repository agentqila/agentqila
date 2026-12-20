import test from 'node:test'
import assert from 'node:assert/strict'
import { heldBadgeText, heldForRun, latencySummary, stripActionsFor } from './runGuard.js'
import { REGISTER } from './capture/registry.js'

const NOW = Date.parse('2026-11-02T12:00:00Z')

test('held for this run: run id or root session in the family; others are not counted', () => {
  const paused = [{ run_id: 'a' }, { run_id: 'sub', session: 'a' }, { run_id: 'x', session: 'y' }, null]
  assert.equal(heldForRun(paused, new Set(['a'])), 2); assert.equal(heldForRun(paused, ['x']), 1); assert.equal(heldForRun(undefined, ['a']), 0)
})

test('held badge text only when the live list can be read', () => {
  assert.equal(heldBadgeText('ok', 2), '2 in debug'); assert.equal(heldBadgeText('ok', 0), '0 in debug')
  for (const s of ['off', 'denied', 'unavailable', null]) assert.equal(heldBadgeText(s, 3), '')
})

test('strip actions: Stop on a finished run becomes a disabled Run ended with a reason; Resume and active runs unchanged', () => {
  const stop = { label: 'Stop run and subagents', target: 'r', stop: true }, resume = { label: 'Resume', target: 'r', stop: false }
  const old = { ended_at: '2026-10-31T04:12:00Z' }, live = { ended_at: '2026-11-02T11:58:00Z' }
  const a = stripActionsFor([stop], old, 0, NOW)
  assert.equal(a[0].label, 'Run ended'); assert.equal(a[0].disabled, true); assert.match(a[0].reason, /nothing left to stop/); assert.equal(a[0].stop, true)
  assert.deepEqual(stripActionsFor([stop], live, 0, NOW), [stop])
  assert.equal(stripActionsFor([stop], old, 1, NOW)[0].label, 'Stop run and subagents')  // a held request keeps the run active
  assert.deepEqual(stripActionsFor([resume], old, 0, NOW), [resume]); assert.deepEqual(stripActionsFor(null, old), [])
})

test('latency summary: P50, P95, max, slowest request and where the figures come from; null when none recorded', () => {
  const rows = [100, 200, 300, 400, 5000].map((l, i) => ({ request_id: 'r' + i, turn_seq: i + 1, latency_ms: l, latency_source: i < 3 ? 'trace' : 'usage' }))
  const s = latencySummary([...rows, { request_id: 'none', latency_ms: null }, null])
  assert.deepEqual([s.n, s.p50, s.p95, s.max], [5, 300, 5000, 5000]); assert.deepEqual(s.slowest, { requestId: 'r4', turn: 5, ms: 5000 })
  assert.deepEqual(s.bySource, { trace: 3, usage: 2 })
  assert.equal(latencySummary([{ latency_ms: null }]), null); assert.equal(latencySummary(undefined), null)
})

test('register has the Guard items', () => {
  for (const id of ['guard-run-latency-split', 'guard-run-data-handled']) assert.ok(REGISTER.some((e) => e.id === id && e.board === 'Guard'), id)
})
