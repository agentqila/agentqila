import test from 'node:test'
import assert from 'node:assert/strict'
import { activityOf, quietItems, quietText, timeOf, QUIET_MIN, QUIET_MS, IDLE_TIP } from './runActivity.js'
import { DEFAULT_MINUTES, summaryText as staleSummary } from './staleAgents.js'

const NOW = Date.parse('2026-11-08T12:00:00Z')
const it = (o = {}) => ({ id: 'r', lastMs: NOW - 10000, startedMs: NOW - 3600000, tool: null, activity: 'computing', eta: { state: 'estimate', activity: 'computing' }, ...o })
const silent = (min, o = {}) => it({ lastMs: NOW - min * 60000, activity: 'waiting', eta: { state: 'waiting', activity: 'waiting', elapsed_active_s: 400 }, ...o })

test('runActivity: the quiet threshold is the Quiet runs default (one threshold for the list and the strip)', () => {
  assert.equal(QUIET_MIN, DEFAULT_MINUTES)
  assert.equal(QUIET_MS, QUIET_MIN * 60000)
})

test('runActivity: a silent run with no tool in flight and no observed wait is idle, not waiting', () => {
  const a = activityOf(silent(22), NOW)
  assert.equal(a.key, 'idle')
  assert.equal(a.tone, 'muted')
  assert.match(a.since, /^idle since \d\d:\d\d$/)
  assert.equal(a.tip, IDLE_TIP)
  assert.match(IDLE_TIP, /finished its turn/)
  assert.equal(a.quiet, true)
})

test('runActivity: when the data cannot tell whether a tool is in flight it says "no activity since"', () => {
  const a = activityOf(silent(30, { tool: undefined }), NOW)
  assert.equal(a.key, 'no activity')
  assert.match(a.since, /^no activity since \d\d:\d\d$/)
  assert.equal(a.quiet, true)
})

test('runActivity: an open tool span is activity in flight, never idle or quiet', () => {
  const a = activityOf(silent(30, { tool: 'Bash' }), NOW)
  assert.equal(a.key, 'in a tool')
  assert.equal(a.quiet, false)
})

test('runActivity: waiting is kept only for an observed wait (a sub-agent still working), with the cause', () => {
  const a = activityOf(silent(30, { eta: { state: 'waiting_on_subagent', activity: 'waiting' } }), NOW)
  assert.equal(a.key, 'waiting')
  assert.match(a.cause, /sub-agent/)
  assert.equal(a.quiet, false)
})

test('runActivity: recent runs keep the estimator words', () => {
  assert.equal(activityOf(it(), NOW).key, 'computing')
  assert.equal(activityOf(it({ lastMs: NOW - 200000, eta: { state: 'maybe_waiting' } }), NOW).key, 'maybe waiting')
  assert.equal(activityOf(it({ lastMs: null, eta: null, activity: '' }), NOW).quiet, false)
})

test('runActivity: the quiet runs are exactly the idle / no-activity runs of the list', () => {
  const items = [it({ id: 'a' }), silent(22, { id: 'b' }), silent(52, { id: 'c', tool: undefined }), silent(40, { id: 'd', tool: 'Bash' }), silent(4, { id: 'e' })]
  assert.deepEqual(quietItems(items, NOW).map(i => i.id), ['b', 'c'])
})

test('runActivity: one wording for the strip, about activity, never about stuck', () => {
  assert.equal(quietText(0, 5), 'No run is quiet (no activity for 5+ min)')
  assert.equal(quietText(6, 5), '6 runs with no activity for 5+ min')
  assert.equal(quietText(1, 5), '1 run with no activity for 5+ min')
  assert.doesNotMatch(quietText(6, 5), /stuck/)
  assert.equal(staleSummary({ count: 2, minutes: 5 }), '2 open runs with no activity for 5+ min')
  assert.equal(staleSummary({ count: 0, minutes: 5 }), 'No open run is quiet (no activity for 5+ min)')
})

test('runActivity: elapsed is labelled since start; active time comes from the estimator fold of request times', () => {
  const t = timeOf(silent(22, { startedMs: NOW - (18 * 60 + 7) * 60000, eta: { state: 'waiting', elapsed_active_s: 2 * 3600 + 3 * 60 } }), NOW)
  assert.equal(t.since, '18 h 7 min')
  assert.equal(t.active, '2 h 3 min')
  const u = timeOf(it({ eta: null }), NOW)
  assert.equal(u.since, '1 h')
  assert.equal(u.active, null)
})
