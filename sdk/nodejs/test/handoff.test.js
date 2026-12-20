'use strict'
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { loadHandoff, loadNative, HandoffError, HandoffRefused, HandoffUnavailable, deploymentFromEnv } = require('../handoff')

const EMAIL = 'alice.smith@acme-corp.example'
const NOTE = 'Customer escalation summary for the weekly review. The customer reported that exports time out after ' +
  `ten minutes on large workspaces. Reach the account owner at ${EMAIL} before Thursday's call. ` +
  'Engineering has a candidate fix behind a flag and wants a volunteer workspace to try it.'
const item = (id, content, labels = []) => ({ id, source_type: 'tool', source_name: 'crm', content, restrictions: { labels } })
const quiet = { warn() {}, error() {} }
const gov = (opts = {}) => loadHandoff().ephemeral('local', { deployment: 'local', logger: quiet, clock: () => 1000, ...opts })

test('exports every governor method of the Python binding', () => {
  const n = loadNative()
  for (const m of ['seal', 'importPackage', 'compressItem', 'policyRef', 'blocked', 'restoreBlocked', 'clearBlocked', 'replayed',
    'restoreReplayed', 'restoreFromRecords', 'armTestPanic']) assert.equal(typeof n.HandoffGovernor.prototype[m], 'function', m)
})

test('seal and import round trip through Rust; the record reaches the sink', () => {
  const rows = []
  const g = gov({ sink: { emitHandoffDecision: (r) => rows.push(r) } })
  const d = g.importPackage(g.seal('agent-a', ['agent-b'], [item('i1', NOTE)]), 'agent-b')
  assert.equal(d.verdict, 'redact')
  assert.ok(!d.items[0].content.includes(EMAIL) && d.items[0].content.includes('[EMAIL_1]'))
  assert.deepEqual(rows, [d.record])
  assert.deepEqual(g.records, [d.record])
  assert.ok(!JSON.stringify(d.record).includes(EMAIL))
  assert.equal(g.policy.id, 'default')
  assert.equal(g.policy.digest.length, 32)
  // a replay of the same package is blocked
  const pkg = g.seal('agent-a', ['agent-b'], [item('i2', NOTE)], { packageId: 'p1' })
  assert.equal(g.importPackage(pkg, 'agent-b').verdict, 'redact')
  assert.equal(g.importPackage(pkg, 'agent-b').verdict, 'block')
  assert.ok(g.replayed().some((r) => r.package_id === 'p1'))
})

test('a bad package is blocked and recorded, never thrown', () => {
  const g = gov()
  for (const bad of ['{', Buffer.from('not json'), { nope: 1 }, 42]) {
    const d = g.importPackage(bad, 'agent-b')
    assert.equal(d.verdict, 'block')
    assert.deepEqual(d.items, [])
  }
  assert.equal(g.records.length, 4)
})

test('refusals carry the Rust code', () => {
  const g = gov()
  assert.throws(() => g.seal('agent-a', ['agent-b'], [item('i1', NOTE)], { ttlS: 0 }), (e) => e instanceof HandoffRefused && e.code === 'bad_ttl')
  assert.throws(() => g.seal('agent-a', [], [item('i1', NOTE)]), (e) => e instanceof HandoffRefused && e.code === 'no_recipients')
  assert.throws(() => g.compressItem(item('i1', NOTE), 'O9'), (e) => e instanceof HandoffError && e.code === 'unknown_level')
  const c = g.compressItem(item('i1', NOTE, ['finance']), 'O2')
  assert.deepEqual(c.restrictions.labels, ['finance'])
  assert.throws(() => loadHandoff().governance('local', { key: Buffer.alloc(3), logger: quiet }), (e) => e instanceof HandoffError && /32 bytes/.test(e.message))
  assert.throws(() => g.restoreBlocked([{ nope: 1 }]), HandoffError)
})

test('an engine panic in an import blocks with engine_error and poisons the governor', () => {
  const n = loadNative()
  const raw = new n.HandoffGovernor(JSON.stringify({ project: 'p', deployment: 'local' }), Buffer.alloc(32, 1), null)
  assert.throws(() => raw.armTestPanic(n.handoffTestPanicToken())) // hooks are off without the env
  process.env.CC_HANDOFF_TEST_HOOKS = '1'
  try {
    assert.throws(() => raw.armTestPanic('wrong'))
    const pkg = raw.seal(JSON.stringify({ package_id: 'p1', sender: 'a', recipients: ['b'], ttl_s: 60, items: [item('i1', 'hello there')] }), 10)
    raw.armTestPanic(n.handoffTestPanicToken())
    const d = JSON.parse(raw.importPackage(pkg, 'b', 11))
    assert.equal(d.verdict, 'block')
    assert.deepEqual(d.record.reasons.map((r) => r.code), ['engine_error'])
    assert.deepEqual(d.items, [])
    // poisoned: every later import is the same block, every other call throws engine_error
    assert.deepEqual(JSON.parse(raw.importPackage(pkg, 'b', 12)).record.reasons.map((r) => r.code), ['engine_error'])
    assert.throws(() => raw.blocked(), /engine_error/)
    assert.throws(() => raw.seal('{}', 1), /invalid|engine_error/)
  } finally {
    delete process.env.CC_HANDOFF_TEST_HOOKS
  }
})

test('clearBlocked needs an actor and a reason and is audited first', () => {
  const events = []
  const g = gov({ sink: { emitHandoffDecision() {}, emitHandoffOperatorEvent: (r) => events.push(r) } })
  assert.throws(() => g.clearBlocked('', 'x'), HandoffError)
  g.clearBlocked('ops', 'reviewed')
  assert.equal(events.length, 1)
  assert.equal(events[0].action, 'clear_blocked')
  const failing = gov({ sink: { emitHandoffOperatorEvent() { throw new Error('down') } } })
  assert.throws(() => failing.clearBlocked('ops', 'reviewed'), /down/)
})

test('restore from the sink, and refuse to start when it fails', () => {
  const key = Buffer.alloc(32, 9)
  const a = loadHandoff().governance('p', { key, deployment: 'local', logger: quiet, clock: () => 1000 })
  const stored = []
  const pkg = a.seal('agent-a', ['agent-b'], [item('i1', NOTE)])
  stored.push(a.importPackage(pkg, 'agent-b').record)
  const sink = { handoffRecords: () => [JSON.stringify(stored), stored.length], emitHandoffDecision() {} }
  const b = loadHandoff().governance('p', { key, deployment: 'local', logger: quiet, clock: () => 1001, sink })
  assert.equal(b.importPackage(pkg, 'agent-b').verdict, 'block') // the replay set came back
  assert.throws(() => loadHandoff().governance('p', { key, logger: quiet, sink: { handoffRecords: () => ['{', 1] } }), /handoff state unreadable/)
})

test('a sink that fails does not change the decision', async () => {
  const g = gov({ sink: { emitHandoffDecision: () => Promise.reject(new Error('down')) } })
  assert.equal(g.importPackage(g.seal('agent-a', ['agent-b'], [item('i1', NOTE)]), 'agent-b').verdict, 'redact')
  await new Promise((r) => setImmediate(r))
})

test('key file and deployment', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cc-handoff-'))
  const keyPath = path.join(dir, 'k', 'handoff.key')
  const a = loadHandoff().governance('p', { keyPath, deployment: 'local', logger: quiet })
  const b = loadHandoff().governance('p', { keyPath, deployment: 'local', logger: quiet })
  assert.equal(b.importPackage(a.seal('agent-a', ['agent-b'], [item('i1', NOTE)]), 'agent-b').verdict, 'redact')
  if (process.platform !== 'win32') assert.equal(fs.statSync(keyPath).mode & 0o777, 0o600)
  fs.writeFileSync(path.join(dir, 'bad.key'), 'zz')
  assert.throws(() => loadHandoff().governance('p', { keyPath: path.join(dir, 'bad.key'), logger: quiet }), (e) => e.code === 'no_key')
  const old = process.env.CC_HANDOFF_MODE
  try {
    delete process.env.CC_HANDOFF_MODE
    assert.equal(deploymentFromEnv(), process.env.CC_INSTALL_MODE === 'shared' ? 'shared' : 'local')
    process.env.CC_HANDOFF_MODE = 'shared'
    assert.equal(deploymentFromEnv(), 'shared')
    process.env.CC_HANDOFF_MODE = 'team'
    assert.equal(deploymentFromEnv(), 'shared')
  } finally {
    if (old === undefined) delete process.env.CC_HANDOFF_MODE
    else process.env.CC_HANDOFF_MODE = old
  }
})

test('a missing addon is HandoffUnavailable; a throwing addon fails closed', () => {
  assert.throws(() => loadHandoff({ loadNative: () => { throw new Error('nope') } }), HandoffUnavailable)
  assert.throws(() => loadHandoff({ loadNative: () => ({}) }), HandoffUnavailable)
  class Broken {
    importPackage() { throw new Error('engine_error') }
    seal() { return '{"package_id":"x"}' }
    policyRef() { return 'not json' }
  }
  const g = loadHandoff({ loadNative: () => ({ HandoffGovernor: Broken }) }).ephemeral('p', { logger: quiet })
  assert.throws(() => g.importPackage('{}', 'b'), (e) => e instanceof HandoffError && e.code === 'engine_error')
  assert.equal(g.records.length, 0)
  assert.throws(() => g.policy, (e) => e.code === 'engine_error')
})
