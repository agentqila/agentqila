import test from 'node:test'
import assert from 'node:assert/strict'
import { runProvenance, headerItems, inForceRows, assetFacts, assetActions, runOptions } from './provenanceView.js'

const detail = { run: { agent_name: 'checkout-agent', client: 'claude-code', agent_type: 'main', origin: 'user_prompt', total_models_used: [{ model: 'claude-sonnet-5-5', requests: 3 }] } }
const guard = { limits: [{ scope: 'session_usd', label: 'Session spend', warn: 5, block: 10, enabled: true }] }
const warnings = { guard: [{ rule_id: 'builtin.session_usd', rule_version: 2, action: 'warn', count: 3 }] }

test('runProvenance: real items filled, unrecorded items null with a capture id', () => {
  const it = runProvenance(detail, guard, warnings)
  const by = (k) => it.find((i) => i.key === k)
  assert.equal(by('agent').value, 'checkout-agent')
  assert.match(by('agent').note, /claude-code/)
  assert.equal(by('models').value, 'sonnet-5-5')
  assert.equal(by('origin').value, 'Human prompt')
  assert.match(by('rules_fired').value, /builtin.session_usd v2 \(warn x3\)/)
  assert.match(by('limits').value, /warn 5, block 10/)
  for (const k of ['agent_version', 'policy_bundle', 'rules_revision', 'tool_access', 'signature']) { assert.equal(by(k).value, null); assert.ok(by(k).id) }
})

test('runProvenance: nothing loaded yet gives no invented value', () => {
  const it = runProvenance(null, null, null)
  assert.ok(it.every((i) => i.value === null))
  assert.equal(runProvenance(detail, guard, { guard: [] }).find((i) => i.key === 'rules_fired').value, 'none fired')
  assert.equal(runProvenance({ run: { client: 'c' } }, null, null).find((i) => i.key === 'agent').value, 'c')
})

test('headerItems and inForceRows keep the wireframe order', () => {
  const it = runProvenance(detail, guard, warnings)
  assert.deepEqual(headerItems(it).map((i) => i.key), ['agent', 'agent_version', 'policy_bundle', 'rules_revision', 'signature'])
  assert.deepEqual(inForceRows(it).map((i) => i.key), ['agent', 'agent_version', 'policy_bundle', 'rules_revision', 'tool_access'])
})

test('assetFacts: Created by and Origin from the record, Signature and Approval not recorded', () => {
  const f = assetFacts({ asset: { id: 'asset_1', created_by: 'priya', created_at: '2026-08-12T10:00:00Z' } })
  assert.deepEqual(f.map((x) => x.label), ['Created by', 'Origin', 'Signature', 'Approval'])
  assert.equal(f[0].value, 'priya'); assert.equal(f[0].sub, 'Registered 2026-08-12')
  assert.equal(f[1].value, 'Managed')
  assert.equal(f[2].value, null); assert.equal(f[3].value, null)
  assert.equal(assetFacts({ asset: { id: 'a' }, mirror: { source_full_name: 'cat.sch.t' } })[1].value, 'Mirrored')
  assert.equal(assetFacts(null)[1].value, null)
  assert.equal(assetFacts({ asset: {} })[0].value, null)
})

test('assetActions: all disabled with a reason; privilege named for non-admin', () => {
  const adm = assetActions({ role: 'admin' })
  assert.deepEqual(adm.map((a) => a.id), ['pin', 'review', 'approve', 'revoke'])
  assert.ok(adm.every((a) => a.reason))
  assert.ok(!adm[0].reason.includes('manage privilege'))
  assert.match(assetActions({ role: 'viewer' })[3].reason, /manage privilege/)
  assert.equal(adm.filter((a) => a.confirm).length, 1)
})

test('runOptions', () => {
  const o = runOptions([{ run_id: 'a', title: 'Fix', started_at: '2026-10-30T01:00:00Z' }, { title: 'no id' }])
  assert.deepEqual(o, [{ id: 'a', label: 'Fix (2026-10-30)' }])
  assert.deepEqual(runOptions(null), [])
})
