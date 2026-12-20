import test from 'node:test'
import assert from 'node:assert/strict'
import * as v from './telemetryMyRulesView.js'

// A slice of what GET /api/telemetry/schema/me returns (allowed = the stricter-or-equal prefix of the Rust list).
const F = (signal, name, kind, cls, allowed, def, wsRule, source = 'default') => ({
  key: `${signal}:${name}`, name, signal, kind, class: cls, level: 'info', default: def, allowed,
  workspace_rule: wsRule || { action: def, params: {} }, source,
})
const ME = {
  workspace: 'ws1', principal: 'alice', digest: 'x', overrides: {},
  params: { epochs: ['none', 'daily', 'weekly', 'monthly', 'quarterly'], time_buckets: ['minute', 'hour', 'day'], max_mask_keep: 32 },
  recipients: [{ key_id: 'works-council' }],
  fields: [
    F('span', 'cc.run.id', 'pseudonym', 'pseudonymized', ['redact', 'encrypt', 'pseudonymize'], 'pseudonymize', { action: 'pseudonymize', params: { epoch: 'monthly' } }, 'workspace'),
    F('span', 'gen_ai.provider.name', 'enum', 'public', ['redact', 'encrypt', 'pseudonymize', 'mask', 'pass'], 'pass'),
    F('span', 'gen_ai.operation.name', 'enum', 'public', ['redact'], 'pass', { action: 'redact', params: {} }, 'workspace'),
    F('span', 'enduser.id', 'slug', 'restricted', ['redact'], 'redact'),
    F('span', 'gen_ai.prompt', 'slug', 'local_only', ['redact'], 'redact'),
  ],
}
const row = (rows, key) => rows.flatMap(s => s.rows).find(r => r.key === key)

test('only stricter-or-equal actions are offered, exactly the server list', () => {
  const rows = v.myRows(ME, v.myDraft(ME))
  assert.deepEqual(row(rows, 'span:cc.run.id').actions.map(a => a.value), ['redact', 'encrypt', 'pseudonymize'])
  assert.deepEqual(row(rows, 'span:gen_ai.provider.name').actions.map(a => a.value), ['redact', 'encrypt', 'pseudonymize', 'mask', 'pass'])
  assert.equal(row(rows, 'span:cc.run.id').workspace, 'Pseudonymise (one-way hash) (epoch monthly)')
})

test('floor, content and already-redacted fields cannot be switched and say why', () => {
  const rows = v.myRows(ME, v.myDraft(ME))
  for (const k of ['span:enduser.id', 'span:gen_ai.prompt', 'span:gen_ai.operation.name']) {
    const r = row(rows, k)
    assert.equal(r.canSwitch, false, k)
    assert.ok(r.locked, k)
  }
  assert.match(row(rows, 'span:gen_ai.operation.name').locked, /workspace already leaves/)
  assert.equal(row(rows, 'span:cc.run.id').locked, null)
  // a locked field cannot be turned on or given an action it is not offered
  let d = v.setMyAction(v.myDraft(ME), 'span:gen_ai.prompt', 'pass', ME)
  d = v.setMyAction(d, 'span:enduser.id', 'pseudonymize', ME)
  d = v.setMyInclude(d, 'span:gen_ai.prompt', true, ME)
  assert.deepEqual(v.rulesBody(d, ME), { rules: {} })
})

test('an action outside the offered list is never written', () => {
  const d0 = v.myDraft(ME)
  assert.equal(v.setMyAction(d0, 'span:cc.run.id', 'pass', ME), d0)
  assert.equal(v.setMyAction(d0, 'span:cc.run.id', 'mask', ME), d0)
  assert.deepEqual(v.rulesBody(v.setMyAction(d0, 'span:cc.run.id', 'redact', ME), ME), { rules: { 'span:cc.run.id': { action: 'redact', params: {} } } })
})

test('the body carries only the person rules, and the same action as the workspace is no override', () => {
  let d = v.setMyAction(v.myDraft(ME), 'span:gen_ai.provider.name', 'pseudonymize', ME)
  assert.deepEqual(Object.keys(v.rulesBody(d, ME)), ['rules'])
  assert.equal(v.rulesBody(d, ME).rules['span:gen_ai.provider.name'].action, 'pseudonymize')
  d = v.setMyAction(d, 'span:gen_ai.provider.name', 'pass', ME)  // back to the workspace's own action
  assert.deepEqual(v.rulesBody(d, ME), { rules: {} })
  assert.ok(!JSON.stringify(v.rulesBody(d, ME)).includes('fields'))
})

test('the switch goes off to redact and back to the workspace rule, never looser', () => {
  let d = v.setMyInclude(v.myDraft(ME), 'span:cc.run.id', false, ME)
  assert.deepEqual(v.rulesBody(d, ME).rules['span:cc.run.id'], { action: 'redact', params: {} })
  assert.equal(v.myRows(ME, d).flatMap(s => s.rows).find(r => r.key === 'span:cc.run.id').include, false)
  d = v.setMyInclude(d, 'span:cc.run.id', true, ME)
  assert.deepEqual(v.rulesBody(d, ME), { rules: {} })
})

test('parameters: the principal comes from the server answer and the params start from the workspace rule', () => {
  assert.deepEqual(v.myScope(ME), { user: 'alice' })
  let d = v.setMyParam(v.myDraft(ME), 'span:cc.run.id', 'epoch', 'daily', ME)
  assert.deepEqual(v.rulesBody(d, ME).rules['span:cc.run.id'], { action: 'pseudonymize', params: { epoch: 'daily' } })
  const shape = v.myRows(ME, d).flatMap(s => s.rows).find(r => r.key === 'span:cc.run.id').shape
  assert.equal(shape[0].name, 'epoch')
  assert.deepEqual(shape[0].options.map(o => o.value), ME.params.epochs)
})

test('existing overrides load into the draft; the diff shows only the person changes', () => {
  const me2 = { ...ME, overrides: { 'span:cc.run.id': { action: 'redact', params: {} } } }
  const d = v.myDraft(me2)
  assert.deepEqual(v.rulesBody(d, me2).rules, me2.overrides)
  assert.deepEqual(v.myDiff(me2, d), [])
  const d2 = v.clearMine(d, 'span:cc.run.id', me2)
  const diff = v.myDiff(me2, d2)
  assert.equal(diff.length, 1)
  assert.equal(diff[0].key, 'span:cc.run.id')
})

test('the product text says what the setting is and is not', () => {
  assert.match(v.MY_NOTE, /only lets you make your own data stricter/)
  assert.match(v.MY_NOTE, /cannot show more than your workspace allows/)
  assert.match(v.BASIS_NOTE, /not the legal basis/)
  assert.match(v.PSEUDONYM_NOTE, /Art\. 4\(5\)/)
  for (const t of [v.MY_NOTE, v.BASIS_NOTE, v.PSEUDONYM_NOTE, v.SAVED_NOTE]) assert.doesNotMatch(t, /anonymi[sz]/i)
})

test('a 409 not_attributable shows the reason and offers no editable rows', () => {
  const s = v.meState({ ok: false, status: 409, body: { code: 'not_attributable', reason: v.NOT_ATTRIBUTABLE } })
  assert.equal(s.blocked, true)
  assert.equal(s.reason, v.NOT_ATTRIBUTABLE)
  assert.deepEqual(v.myRows(s.me, v.myDraft(s.me)), [])
  assert.match(v.NOT_ATTRIBUTABLE, /your own proxy token/)
  const ok = v.meState({ ok: true, status: 200, body: ME })
  assert.equal(ok.blocked, false)
  assert.equal(ok.me, ME)
})

test('an attributable user is told which principal the setting applies to', () => {
  assert.equal(v.attributionLine(ME), 'Applies to requests made with your own proxy token (principal alice).')
})
