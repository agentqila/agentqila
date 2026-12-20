// Key contract with the findings store (detector:entity, entity charset [A-Za-z0-9._:@-], key <= 256 bytes, evidence
// <= 256 bytes), Done that sticks on live counters, the client <-> server status mapping, and the other-tab storage event.
import test from 'node:test'
import assert from 'node:assert/strict'
import { safeEntity, itemId, capEvidence, qualifyItems, storageEventMatches, storageKey, applyAction, partition, KEY_MAX } from './attention.js'
import { overviewAttention } from './overviewAttention.js'
import { toServerAction, fromServerStatus, SERVER_STATUS } from './attentionServer.js'

const NOW = Date.parse('2026-11-08T12:00:00Z')
const KEYRE = /^[A-Za-z0-9._:@-]+$/
const openIds = (list, st) => partition(list, st, NOW).open.map(i => i.id)

test('safeEntity: safe values pass unchanged; others get a readable prefix + hash, stable and distinct', () => {
  assert.equal(safeEntity('ws_1.a-b:c@d'), 'ws_1.a-b:c@d')
  const a = safeEntity('org/cat/ns 1'), b = safeEntity('org/cat/ns 2')
  assert.match(a, KEYRE); assert.notEqual(a, b); assert.equal(a, safeEntity('org/cat/ns 1'))
  assert.match(a, /^org-cat-ns-1\.[0-9a-f]{8}$/)
  assert.match(safeEntity('x'.repeat(500)), KEYRE); assert.ok(safeEntity('x'.repeat(500)).length <= 64)
  assert.match(safeEntity(''), KEYRE)
})

test('every id fits the contract: charset and <= 256 bytes, even for hostile workspace / request ids', () => {
  const ugly = 'ws/1 é\n' + 'z'.repeat(400)
  const items = overviewAttention({ scope: ugly, now: NOW, approvals: { requests: [{ id: 'a/b c', status: 'pending_review' }, { id: ugly, status: 'pending_review' }] },
    guardSummary: { blocks: 3 }, data: { safety: { errors: 2 }, cache: { misses: 5 } }, held: [{}], alerts: [{}] })
  assert.ok(items.length >= 6)
  for (const i of items) { assert.match(i.id, KEYRE, i.id); assert.ok(i.id.length <= KEY_MAX, i.id); assert.ok(i.evidence.length <= 256) }
  assert.match(itemId('x', 'a/b', 'c d'), KEYRE)
  assert.equal(capEvidence('e'.repeat(300)).length < 40, true)
  assert.equal(capEvidence('short'), 'short')
})

test('LevelHome ids: a node id with "/" is made safe and one key per node', () => {
  const q = qualifyItems([{ id: 'no-budget', title: '2 schemas with spend and no budget' }], 'org/cat/ns')
  assert.match(q[0].id, KEYRE); assert.equal(q[0].detector, 'no-budget'); assert.ok(q[0].evidence)
  assert.notEqual(q[0].id, qualifyItems([{ id: 'no-budget', title: 'x' }], 'org/cat/other')[0].id)
})

test('an approval without an id gets a stable key (not its list position) from name and submitted time', () => {
  const row = (name, at) => ({ name, status: 'pending_review', events: [{ action: 'submitted', at }] })
  const a = overviewAttention({ approvals: { requests: [row('reg-a', 100), row('reg-b', 200)] }, now: NOW })
  const b = overviewAttention({ approvals: { requests: [row('reg-b', 200), row('reg-a', 100)] }, now: NOW })
  assert.deepEqual(a.map(i => i.id).sort(), b.map(i => i.id).sort())
  assert.ok(a.every(i => KEYRE.test(i.id) && !/row\d$/.test(i.id)))
})

test('approvals-unknown evidence is an error CLASS, never the raw text', () => {
  const ev = (error) => overviewAttention({ approvals: { error }, now: NOW })[0].evidence
  assert.equal(ev('HTTP 503 from db.internal:5432 password=hunter2'), 'error:http-5xx')
  assert.equal(ev('request failed (HTTP 403)'), 'error:http-4xx')
  assert.equal(ev('network error'), 'error:network'); assert.equal(ev('timed out after 10 s'), 'error:timeout')
  assert.equal(ev('weird'), 'error:other')
  assert.doesNotMatch(ev('secret host'), /secret/)
})

test('Done sticks on live window counters: drift keeps Done, a material change (bucket) reopens it', () => {
  const cases = [
    ['guard-blocks', n => overviewAttention({ guardSummary: { blocks: n }, scope: 'ws1', now: NOW })[0]],
    ['guard-warns', n => overviewAttention({ guardSummary: { warnings: n }, scope: 'ws1', now: NOW })[0]],
    ['pipeline-errors', n => overviewAttention({ data: { safety: { errors: n } }, scope: 'ws1', now: NOW })[0]],
  ]
  for (const [name, mk] of cases) {
    const done = applyAction({}, mk(100), 'done', NOW)
    assert.deepEqual(openIds([mk(103)], done), [], `${name}: small drift stays done`)
    assert.deepEqual(openIds([mk(127)], done), [], `${name}: same bucket`)
    assert.deepEqual(openIds([mk(200)], done), [mk(200).id], `${name}: doubling reopens`)
    assert.equal(mk(100).id, mk(103).id)
  }
})

test("the 'and N more' item reopens when N changes materially (its set changes)", () => {
  const rows = (n) => ({ requests: Array.from({ length: n }, (_, i) => ({ id: `r${i}`, status: 'pending_review' })) })
  const more = (n) => overviewAttention({ approvals: rows(n), now: NOW, scope: 'w' }).find(i => i.id.includes(':more:'))
  const st = applyAction({}, more(8), 'done', NOW)
  assert.deepEqual(openIds([more(8)], st), [])
  assert.deepEqual(openIds([more(9)], st), [more(9).id])
})

test('client <-> server status mapping', () => {
  assert.deepEqual(toServerAction('done'), { status: 'fixed', reason: 'marked done in the UI' })
  assert.deepEqual(toServerAction('snoozed'), { status: 'snoozed' })
  assert.deepEqual(toServerAction('dismissed'), { status: 'dismissed' })
  assert.deepEqual(toServerAction('reopen'), { status: 'open' }); assert.deepEqual(toServerAction('open'), { status: 'open' })
  assert.equal(toServerAction('bogus'), null)
  for (const s of ['done', 'snoozed', 'dismissed', 'open']) assert.ok(SERVER_STATUS.includes(toServerAction(s).status))
  assert.equal(fromServerStatus('fixed'), 'done'); assert.equal(fromServerStatus('acknowledged'), 'open'); assert.equal(fromServerStatus('x'), 'open')
})

test('a storage event for this viewer key (or a full clear) reloads; another key does not', () => {
  const k = storageKey('ana', 'ws1')
  assert.equal(storageEventMatches({ key: k }, k), true)
  assert.equal(storageEventMatches({ key: null }, k), true)
  assert.equal(storageEventMatches({ key: storageKey('bob', 'ws1') }, k), false)
  assert.equal(storageEventMatches(null, k), false)
})
