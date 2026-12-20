import test from 'node:test'
import assert from 'node:assert/strict'
import { LOCAL_NOTE, MAX_KEYS, actionBody, actionUrl, effectiveState, hidden, readStates, rowAnnotation, sendAction, stateUrl, validKey } from './findingState.js'

const res = (status, body) => ({ status, json: async () => body })

test('keys: detector:entity only', () => {
  assert.ok(validKey('pending-approvals:r1'))
  assert.ok(validKey('cost-spike:ws_a.run:9'))
  for (const bad of ['', 'nocolon', 'd d:x', 'a:b/c', 'a:b c', 'x:' + 'y'.repeat(300), null]) assert.ok(!validKey(bad), String(bad))
})

test('state URL keeps valid keys, aligns evidence, caps the count', () => {
  assert.equal(stateUrl([]), null)
  assert.equal(stateUrl([{ id: 'bad' }]), null)
  assert.equal(stateUrl([{ id: 'a:1', evidence: 'n=2' }, { id: 'bad' }, { id: 'b:2' }]),
    '/api/findings/state?keys=a%3A1,b%3A2&ev=n%3D2&ev=')
  const many = Array.from({ length: 250 }, (_, i) => ({ id: `a:${i}` }))
  assert.equal(stateUrl(many).split('&ev=').length - 1, MAX_KEYS)
  assert.equal(actionUrl('a:1'), '/api/findings/a%3A1/action')
})

test('action body sends only what the server reads', () => {
  assert.deepEqual(actionBody('ack', { evidence: 'e', reason: 'ignored' }), { action: 'ack', evidence: 'e' })
  assert.deepEqual(actionBody('dismiss', { reason: 'known', evidence: 'e', version: 2 }),
    { action: 'dismiss', evidence: 'e', reason: 'known', expected_version: 2 })
  assert.deepEqual(actionBody('snooze', { until: 12.7 }), { action: 'snooze', evidence: '', until: 12 })
  assert.deepEqual(actionBody('assign', { owner: 'ana' }), { action: 'assign', evidence: '', owner: 'ana' })
})

test('reads fall back to local on 503, unavailable, errors', async () => {
  const items = [{ id: 'a:1', evidence: 'e' }]
  assert.deepEqual(await readStates(async () => res(200, { available: true, states: { 'a:1': { status: 'fixed' } } }), items),
    { source: 'server', states: { 'a:1': { status: 'fixed' } }, badKeys: [] })
  assert.equal((await readStates(async () => res(503, { available: false }), items)).source, 'local')
  assert.equal((await readStates(async () => res(200, { available: false }), items)).source, 'local')
  assert.equal((await readStates(async () => { throw new Error('net') }, items)).source, 'local')
})

test('actions: ok, local fallback, refusal', async () => {
  let seen
  const ok = await sendAction(async (u, o) => { seen = { u, o }; return res(200, { status: 'acknowledged', version: 1 }) }, 'a:1', 'ack', { evidence: 'e' })
  assert.equal(ok.ok, true)
  assert.equal(seen.o.method, 'POST')
  assert.deepEqual(JSON.parse(seen.o.body), { action: 'ack', evidence: 'e' })
  assert.deepEqual(await sendAction(async () => res(503, { error: 'audit_unavailable' }), 'a:1', 'ack'),
    { ok: false, local: true, error: 'audit_unavailable' })
  assert.deepEqual(await sendAction(async () => res(409, { error: 'authoritative_elsewhere' }), 'pending-approvals:r1', 'dismiss', { reason: 'x' }),
    { ok: false, error: 'authoritative_elsewhere' })
  assert.deepEqual(await sendAction(async () => res(200, {}), 'bad', 'ack'), { ok: false, error: 'bad_key' })
})

test('server state wins; local only when the server is not the source', () => {
  const server = { 'a:1': { status: 'dismissed', owner: 'ana', reason: 'known', until: null, version: 3 } }
  const local = { 'a:1': { status: 'done' }, 'a:2': { status: 'snoozed', until: 5 } }
  assert.equal(effectiveState('a:1', server, local, 'server').status, 'dismissed')
  assert.equal(effectiveState('a:2', server, local, 'server').status, 'snoozed')  // the server did not answer for it: local
  assert.equal(effectiveState('a:1', server, local, 'local').status, 'fixed')
  assert.equal(effectiveState('a:2', server, local, 'local').until, 5)
  assert.equal(LOCAL_NOTE, 'Saved on this browser only')
})

test('hidden and the row annotation', () => {
  assert.ok(hidden({ status: 'dismissed' }))
  assert.ok(hidden({ status: 'snoozed', until: 100 }, 50))
  assert.ok(!hidden({ status: 'snoozed', until: 100 }, 100))
  assert.ok(!hidden({ status: 'acknowledged' }))
  assert.equal(rowAnnotation({ status: 'open', owner: '', reason: '' }), '')
  assert.equal(rowAnnotation({ status: 'acknowledged', owner: 'ana', reason: '' }), 'Acknowledged · Owner ana')
  assert.equal(rowAnnotation({ status: 'fixed', owner: '', reason: 'patched' }), 'Fixed · patched')
  assert.equal(rowAnnotation({ status: 'open', owner: '', reason: 'new evidence' }), 'Reopened: new evidence')
})

import { readFileSync } from 'node:fs'
const ATT_IDS = JSON.parse(readFileSync(new URL('../../../fixtures/attention_item_ids.json', import.meta.url), 'utf8'))

test('contract: every attention-p0 itemId output is a valid key (uppercase, _, . in detectors; hashed level ids)', () => {
  assert.ok(ATT_IDS.length > 20)
  for (const id of ATT_IDS) assert.ok(validKey(id), id)
  assert.ok(validKey('over-Budget_1:cat_Main'))
  assert.ok(!validKey('a/b:x'))
  assert.ok(!validKey('d'.repeat(65) + ':x'))
})

test('a key the server skipped falls back to local state, never open over a local Done', async () => {
  const items = [{ id: 'a:1' }, { id: 'b:2' }]
  const r = await readStates(async () => res(200, { available: true, states: { 'a:1': { status: 'open', version: 0 } }, bad_keys: ['b:2'] }), items)
  assert.deepEqual(r.badKeys, ['b:2'])
  const local = { 'b:2': { status: 'done' } }
  assert.equal(effectiveState('b:2', r.states, local, r.source).status, 'fixed')
  assert.equal(effectiveState('b:2', r.states, local, r.source).local, true)
  assert.equal(effectiveState('a:1', r.states, local, r.source).status, 'open')
})

import { scopeKey, viewFor, isCurrent } from './findingState.js'

test('race: only the latest request for the current scope may land', () => {
  assert.ok(isCurrent(3, 3))
  assert.ok(!isCurrent(2, 3))  // a slow answer for the old workspace or user
})

test('flash: a scope switch reads as loading, a list change keeps the shown states', () => {
  const k = scopeKey('ws_a', 'tok1')
  assert.equal(k, 'ws_a|tok1')
  const res = { key: k, source: 'server', states: { 'a:1': { status: 'fixed' } } }
  assert.deepEqual(viewFor(res, scopeKey('ws_a', 'tok1')).states, res.states)  // same scope: no reset
  const other = viewFor(res, scopeKey('ws_b', 'tok1'))
  assert.equal(other.source, 'loading'); assert.deepEqual(other.states, {})  // never the old workspace's states
  assert.equal(viewFor(res, scopeKey('ws_a', 'tok2')).source, 'loading')
})

test('the hook uses the helpers (no DOM library: source check)', () => {
  const src = readFileSync(new URL('../components/ds/useFindingState.js', import.meta.url), 'utf8')
  assert.match(src, /isCurrent\(/)
  assert.match(src, /viewFor\(/)
  assert.doesNotMatch(src, /setRes\(\{ source: 'loading'/)
})
