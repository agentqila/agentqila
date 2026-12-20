// Release 7 wiring: Needs attention reads the findings-state server (useFindingState) and falls back to browser state on a
// 503; stuck alerts are an attention source with ids stuck:<detector>:<subject>.
import test from 'node:test'
import assert from 'node:assert/strict'
import { partition, applyAction, SNOOZE_MS } from './attention.js'
import { mergedStateMap, onServer, serverActionFor, authoritativeElsewhere, DONE_REASON } from './attentionServer.js'
import { readStates, sendAction, validKey } from './findingState.js'
import { stuckAttention } from './stuckAlerts.js'
import { attentionSources } from './overviewAttention.js'
import { mayClaimAllClear } from './status.js'

const NOW = Date.parse('2026-11-08T12:00:00Z')
const A = { id: 'guard-blocks:ws_a', evidence: '8', severity: 'high', title: 'a' }
const B = { id: 'cache-misses:ws_a', evidence: '16', severity: 'low', title: 'b' }
const C = { id: 'pending-approvals:r1', evidence: 'pending:1', severity: 'medium', title: 'c' }
const ids = (p, t) => p[t].map(i => i.id)
const res = (status, body) => ({ status, json: async () => body })

test('server state wins for the keys it holds; the browser map keeps the rest', () => {
  const local = applyAction({}, B, 'done', NOW)
  const server = { [A.id]: { status: 'fixed', version: 2 }, [C.id]: { status: 'acknowledged', version: 1 } }
  const p = partition([A, B, C], mergedStateMap([A, B, C], local, server, 'server'), NOW)
  assert.deepEqual(ids(p, 'done').sort(), [A.id, B.id].sort())
  assert.deepEqual(ids(p, 'open'), [C.id], 'acknowledged reads as open')
  const snoozed = mergedStateMap([A], {}, { [A.id]: { status: 'snoozed', until: NOW + 1000 } }, 'server')
  assert.deepEqual(ids(partition([A], snoozed, NOW), 'snoozed'), [A.id])
  // a server "open" overrides an old local Done (another viewer reopened it)
  const reopened = mergedStateMap([B], local, { [B.id]: { status: 'open' } }, 'server')
  assert.deepEqual(ids(partition([B], reopened, NOW), 'open'), [B.id])
})

test('a 503 or a loading server leaves the browser state alone; a skipped key stays local', async () => {
  const local = applyAction({}, A, 'dismissed', NOW)
  for (const source of ['local', 'loading']) assert.deepEqual(mergedStateMap([A], local, { [A.id]: { status: 'open' } }, source), local)
  assert.equal(onServer(A.id, 'server', [A.id]), false)
  assert.deepEqual(mergedStateMap([A], local, { [A.id]: { status: 'open' } }, 'server', [A.id]), local)
  const r = await readStates(async () => res(503, { available: false }), [A])
  assert.equal(r.source, 'local')
  const s = await sendAction(async () => res(503, { available: false, error: 'unavailable' }), A.id, 'fix', { reason: DONE_REASON })
  assert.equal(s.local, true, 'the caller keeps its local write')
})

test('client buttons map to server actions; Dismiss needs a reason; approvals and incidents take only ack', () => {
  assert.deepEqual(serverActionFor('done'), { action: 'fix', opts: { reason: DONE_REASON } })
  assert.deepEqual(serverActionFor('snoozed', { now: NOW }), { action: 'snooze', opts: { until: NOW + SNOOZE_MS } })
  assert.equal(serverActionFor('dismissed'), null)
  assert.deepEqual(serverActionFor('dismissed', { reason: ' noise ' }), { action: 'dismiss', opts: { reason: 'noise' } })
  assert.deepEqual(serverActionFor('reopen'), { action: 'reopen', opts: {} })
  assert.equal(authoritativeElsewhere(C.id), true)
  assert.equal(authoritativeElsewhere('open-incidents:x'), true)
  assert.equal(authoritativeElsewhere(A.id), false)
})

test('stuck alerts: ids fit the findings key contract and are a source of the empty-state rule', () => {
  const items = stuckAttention({ alerts: [
    { detector: 'agent', root_run_id: '0b7f3a2e-1111-4222-8333-444455556666', quiet_since: '2026-11-08T10:00:00+00:00', age_s: 900 },
    { detector: 'tool', root_run_id: 'r', span_id: 'span id/with bad chars', quiet_since: 't', age_s: 60 },
  ] })
  assert.equal(items[0].id, 'stuck:agent:0b7f3a2e-1111-4222-8333-444455556666')
  assert.ok(items[1].id.startsWith('stuck:tool:'))
  for (const i of items) assert.ok(validKey(i.id), i.id)
  const base = { data: {}, approvals: { requests: [] }, guardSummary: {}, alerts: [], held: [] }
  const st = (stuck, failed) => attentionSources({ ...base, stuck, failed }).find(s => s.name === 'stuck alerts').state
  assert.equal(st(undefined), 'loading')
  assert.equal(st({ alerts: [] }), 'Measured')
  assert.equal(st({ available: false }), 'Unavailable')
  assert.equal(st(null, { stuck: true }), 'Unavailable')
  assert.equal(mayClaimAllClear(attentionSources({ ...base, stuck: null, failed: { stuck: true } })), false, 'a failed stuck read is never all clear')
  assert.equal(mayClaimAllClear(attentionSources({ ...base, stuck: { alerts: [] } })), true)
})
