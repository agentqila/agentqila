// The reported bug: Done / Snooze / Dismiss were stored per CATEGORY id ('pending-approvals') in one browser-wide key, so
// marking one approval done hid every later approval, another workspace's and another user's. Identity is now
// {detector, entity, occurrence} and the state is namespaced by user and workspace.
import test from 'node:test'
import assert from 'node:assert/strict'
import { applyAction, partition, stateOf, storageKey, loadState, saveState, SNOOZE_MS, LEGACY_KEY, STORAGE_PREFIX } from './attention.js'
import { overviewAttention, attentionSources, isoWeekKey, MAX_APPROVAL_ITEMS } from './overviewAttention.js'

const NOW = Date.parse('2026-11-08T12:00:00Z')
const mem = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, v), m } }
const appr = (...ids) => ({ requests: ids.map(id => ({ id, name: `reg-${id}`, status: 'pending_review', events: [{ action: 'submitted', at: (NOW - 864e5) / 1000 }] })) })
const items = (a, extra = {}) => overviewAttention({ approvals: a, now: NOW, scope: 'ws1', ...extra })
const openIds = (list, state, now = NOW) => partition(list, state, now).open.map(i => i.id)

// A helper that mimics the component: load this viewer's state, apply, save.
function viewer(storage, user, ws) {
  const key = storageKey(user, ws)
  return {
    key,
    act: (item, status, now = NOW) => saveState(storage, key, applyAction(loadState(storage, key), item, status, now)),
    open: (list, now = NOW) => openIds(list, loadState(storage, key), now),
  }
}

test('the reported bug: approval r1 done must not hide a later approval r2', () => {
  const st = mem(), me = viewer(st, 'ana', 'ws1')
  const [r1] = items(appr('r1'))
  me.act(r1, 'done')
  assert.deepEqual(me.open(items(appr('r1'))), [])             // r1 itself stays done
  assert.deepEqual(me.open(items(appr('r2'))), ['pending-approvals:r2'])   // a later, different approval is open
  assert.deepEqual(me.open(items(appr('r1', 'r2'))), ['pending-approvals:r2'])
})

test('a different workspace namespace sees r1 open; a different user sees r1 open', () => {
  const st = mem()
  const [r1] = items(appr('r1'))
  viewer(st, 'ana', 'ws1').act(r1, 'dismissed')
  assert.deepEqual(viewer(st, 'ana', 'ws1').open([r1]), [])
  assert.deepEqual(viewer(st, 'ana', 'ws2').open([r1]), ['pending-approvals:r1'])
  assert.deepEqual(viewer(st, 'bob', 'ws1').open([r1]), ['pending-approvals:r1'])
  assert.deepEqual(viewer(st, null, null).open([r1]), ['pending-approvals:r1'])
})

test('the storage key carries user and workspace, with local / default fallbacks and no ambiguity', () => {
  assert.equal(storageKey('ana', 'ws1'), 'cc.attention.v2:ana:ws1')
  assert.equal(storageKey('', ''), 'cc.attention.v2:local:default')
  assert.equal(storageKey(undefined, undefined), 'cc.attention.v2:local:default')
  assert.notEqual(storageKey('a:b', 'c'), storageKey('a', 'b:c'))
  assert.ok(storageKey('x', 'y').startsWith(STORAGE_PREFIX + ':'))
})

test('the old v1 key is ignored, never migrated', () => {
  const st = mem()
  st.setItem(LEGACY_KEY, JSON.stringify({ 'pending-approvals': { status: 'done' }, 'guard-blocks': { status: 'dismissed' } }))
  const key = storageKey('ana', 'ws1')
  assert.deepEqual(loadState(st, key), {})
  const list = [...items(appr('r1')), ...items(null, { guardSummary: { blocks: 2 } })]
  assert.equal(openIds(list, loadState(st, key)).length, list.length)
  saveState(st, key, {})
  assert.equal(st.getItem(LEGACY_KEY) !== null, true, 'the v1 entry is left untouched, just not read')
})

test('new evidence for the same entity reopens a Done item; the same evidence keeps it done', () => {
  const st = mem(), me = viewer(st, 'ana', 'ws1')
  const blocks = n => items(null, { guardSummary: { blocks: n } })[0]
  assert.equal(blocks(2).id, blocks(5).id, 'same entity, same week')
  me.act(blocks(2), 'done')
  assert.deepEqual(me.open([blocks(2)]), [])
  assert.deepEqual(me.open([blocks(5)]), [blocks(5).id])     // the count grew materially (2 -> 5 crosses a power-of-two bucket)
  const dismissed = viewer(st, 'ana', 'ws9'); dismissed.act(blocks(2), 'dismissed')
  assert.deepEqual(dismissed.open([blocks(3)]), [])   // drift inside a bucket keeps it dismissed
  assert.deepEqual(dismissed.open([blocks(9)]), [blocks(9).id])
  // an approval whose status changed (changes requested -> resubmitted) reopens as well
  const a1 = { ...appr('r1').requests[0] }
  const [before] = items({ requests: [a1] })
  me.act(before, 'done')
  const [after] = items({ requests: [{ ...a1, events: [...a1.events, { action: 'resubmitted', at: 1 }] }] })
  assert.equal(before.id, after.id); assert.notEqual(before.evidence, after.evidence)
  assert.deepEqual(me.open([after]), [after.id])
})

test('a guard-blocks occurrence is scoped to workspace and ISO week', () => {
  const a = overviewAttention({ guardSummary: { blocks: 1 }, scope: 'ws1', now: NOW })[0]
  const b = overviewAttention({ guardSummary: { blocks: 1 }, scope: 'ws2', now: NOW })[0]
  const later = overviewAttention({ guardSummary: { blocks: 1 }, scope: 'ws1', now: NOW + 14 * 864e5 })[0]
  assert.equal(a.id, `guard-blocks:ws1:${isoWeekKey(NOW)}`)
  assert.notEqual(a.id, b.id); assert.notEqual(a.id, later.id)
  assert.equal(isoWeekKey(Date.parse('2026-01-01T00:00:00Z')), '2026-W01')
  assert.equal(isoWeekKey(Date.parse('2027-01-01T00:00:00Z')), '2026-W53')
})

test('a snooze lasts 7 days and then the item is open again', () => {
  const st = mem(), me = viewer(st, 'ana', 'ws1')
  const [r1] = items(appr('r1'))
  me.act(r1, 'snoozed', NOW)
  assert.deepEqual(me.open([r1], NOW + SNOOZE_MS - 1), [])
  assert.deepEqual(me.open([r1], NOW + SNOOZE_MS), [r1.id])
  const entry = loadState(st, me.key)[r1.id]
  assert.deepEqual(Object.keys(entry).sort(), ['at', 'evidence', 'status', 'until'])   // the fields a server store would hold
  assert.equal(entry.until, NOW + SNOOZE_MS); assert.equal(entry.at, NOW)
  assert.equal(stateOf(r1, entry, NOW), 'snoozed')
  me.act(r1, 'reopen')
  assert.deepEqual(me.open([r1]), [r1.id])
})

test('one item per pending approval, capped, with an "and N more" item that carries the rest', () => {
  const ids = Array.from({ length: MAX_APPROVAL_ITEMS + 3 }, (_, i) => `r${i}`)
  const list = items(appr(...ids)).filter(i => i.detector === 'pending-approvals')
  assert.equal(list.length, MAX_APPROVAL_ITEMS + 1)
  const more = list[list.length - 1]
  assert.equal(more.id, 'pending-approvals:more:ws1')
  assert.match(more.title, /^and 3 more approvals pending/)
  const e1 = more.evidence
  // dismissing the overflow item reopens when the overflow set changes
  const st = mem(), me = viewer(st, 'ana', 'ws1')
  me.act(more, 'dismissed')
  const grown = items(appr(...ids, 'extra')).find(i => i.id === more.id)
  assert.notEqual(grown.evidence, e1)
  assert.deepEqual(me.open([grown]), [grown.id])
  assert.deepEqual(me.open([more]), [])
  // every item has detector, category and entity; ids are unique
  assert.equal(new Set(list.map(i => i.id)).size, list.length)
  assert.ok(list.every(i => i.detector === 'pending-approvals' && i.category === 'Approvals' && i.entity))
})

test('noisy aggregates use coarse evidence: a live refresh does not reopen cache misses', () => {
  const m = n => overviewAttention({ data: { cache: { misses: n, miss_cost_usd: 0 } }, scope: 'w', now: NOW })[0]
  assert.equal(m(8).evidence, m(9).evidence)
  assert.notEqual(m(8).evidence, m(16).evidence)
})

test('attention sources: states for the empty-state rule', () => {
  const ok = attentionSources({ data: {}, approvals: { requests: [] }, guardSummary: { blocks: 0 }, alerts: [], held: [], stuck: { alerts: [] } })
  assert.ok(ok.every(s => s.state === 'Measured'))
  const bad = attentionSources({ data: {}, approvals: { error: 'HTTP 500' }, guardSummary: null, guardError: 'timeout', alerts: [], held: null, failed: { held: true, stuck: true } })
  assert.deepEqual(Object.fromEntries(bad.map(s => [s.name, s.state])), { overview: 'Measured', approvals: 'Unavailable', guard: 'Unavailable', 'quality alerts': 'Measured', 'held requests': 'Unavailable', 'stuck alerts': 'Unavailable' })
  assert.equal(attentionSources({ data: {}, approvals: { denied: true }, guardSummary: {}, alerts: [], held: [] }).find(s => s.name === 'approvals').state, 'Not permitted')
  assert.equal(attentionSources({ data: {}, approvals: null, guardSummary: {}, alerts: [], held: [] }).find(s => s.name === 'approvals').state, 'loading')
  assert.equal(attentionSources({ data: {}, approvals: {}, guardSummary: { blocks: 1 }, guardError: 'x', alerts: [], held: [] }).find(s => s.name === 'guard').state, 'Stale')
})
