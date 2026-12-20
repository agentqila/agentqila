'use strict'
const { test } = require('node:test')
const assert = require('node:assert/strict')
const crypto = require('node:crypto')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { loadTelemetry, loadNative, loadOrCreateKey, TelemetryError, TelemetryUnavailable } = require('../telemetry')

const KEY = Buffer.from(Array.from({ length: 32 }, (_, i) => i))
const RID = '7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e'
const REJECT = "The user doesn't want to proceed with this tool use. The tool use was rejected (eg. if it was a file edit, " +
  'the new_string was NOT written to the file). STOP what you are doing and wait for the user to tell you how to proceed.'
const GUARD_PANIC = 'cc-telemetry: panic on the next guard call (tests only)'
const CLASSIFY_PANIC = 'cc-telemetry: panic on the next classify call (tests only)'
const body = (uses, results) => ({
  model: 'claude-opus-5-5', tools: [{ name: 'Bash' }],
  messages: [{ role: 'user', content: 'fix the tests' }, { role: 'assistant', content: uses }, { role: 'user', content: results }],
})
const use = (id, command = 'git status') => ({ type: 'tool_use', id, name: 'Bash', input: { command } })
const result = (id, content = 'ok', isError) => ({ type: 'tool_result', tool_use_id: id, content, ...(isError === undefined ? {} : { is_error: isError }) })

test('exports every guard and tracker method of the Python binding', () => {
  const n = loadNative()
  const g = new n.TelemetryGuard('{"components": [], "actions": []}', 'info')
  for (const m of ['armTestPanic', 'allowsLevel', 'filter', 'pseudonym', 'takeDropped', 'conforms', 'buildRequest', 'buildFirings']) {
    assert.equal(typeof g[m], 'function', m)
  }
  assert.equal(g.level, 'info')
  assert.equal(g.pseudonymsEnabled, false)
  assert.equal(g.droppedTotal, 0)
  for (const m of ['responseDone', 'lookup', 'seen']) assert.equal(typeof n.DecisionTracker.prototype[m], 'function', m)
})

test('filter drops uncatalogued and local-only fields and counts them', () => {
  const g = loadTelemetry().exportGuard('debug', KEY)
  const out = g.filter('span', { 'gen_ai.request.model': 'acme-secret-finetune', 'user.mail': 'alice@example.com', 'cc.agent.id': 'alice-agent' })
  assert.deepEqual(out, { 'gen_ai.request.model': 'other' })
  assert.deepEqual(g.takeDropped(), [['span', 'cc.agent.id', 'local_only', 1], ['span', 'uncatalogued', 'uncatalogued', 1]])
  assert.equal(g.droppedTotal, 2)
  assert.deepEqual(g.takeDropped(), [])
  assert.deepEqual(g.filter('span', 'not an object'), {})
})

test('the pseudonym is HMAC-SHA256 truncated, and needs a 32-byte key', () => {
  const t = loadTelemetry()
  const want = crypto.createHmac('sha256', KEY).update(RID).digest('hex').slice(0, 16)
  assert.equal(t.pseudonym(KEY, RID), want)
  assert.deepEqual(t.exportGuard('info', KEY).filter('log_attr', { 'cc.run.id': RID }), { 'cc.run.id': want })
  assert.throws(() => t.pseudonym(Buffer.alloc(31), RID), TelemetryError)
  const g = t.exportGuard('debug')
  assert.deepEqual(g.filter('span', { 'cc.run.id': RID, 'cc.client': 'claude_code' }), { 'cc.client': 'claude_code' })
  assert.deepEqual(g.takeDropped(), [['span', 'cc.run.id', 'no_key', 1]])
  const out = t.exportGuard('debug', KEY).filter('log_attr', { 'cc.run.id': 'abc', 'cc.tool': 'Bash' })
  assert.ok(Object.entries(out).every(([k, v]) => t.exportGuard('debug', KEY).conforms('log_attr', k, v)))
})

test('a guard panic exports nothing and is counted; the guard keeps working', () => {
  const g = loadTelemetry().exportGuard('debug', KEY)
  g.armTestPanic(GUARD_PANIC)
  assert.deepEqual(g.filter('span', { 'cc.client': 'claude_code' }), {})
  assert.deepEqual(g.takeDropped(), [['span', 'records', 'panic', 1]])
  assert.deepEqual(g.filter('span', { 'cc.client': 'claude_code' }), { 'cc.client': 'claude_code' })
  g.armTestPanic(GUARD_PANIC)
  const r = g.buildFirings([{ rule_id: 'x' }], 1.0)
  assert.deepEqual([r.spans.length, r.logs.length], [0, 0])
  assert.throws(() => g.armTestPanic('wrong'))
  assert.throws(() => g.buildRequest({ client: 3 }), (e) => e instanceof TelemetryError && e.code === 'invalid_request_facts')
})

test('classify, command class, client version, allow entry and the tracker through the core', () => {
  const t = loadTelemetry()
  const res = t.classify(body([use('t1', 'rm -rf build')], [result('t1', REJECT, true)]))
  assert.deepEqual(res.decisions.map((d) => [d.tool, d.command_class, d.outcome]), [['Bash', 'rm', 'rejected_user']])
  for (const bad of [null, 'nope', '{', [], { messages: 3 }]) {
    assert.deepEqual(Object.keys(t.classify(bad)).sort(), ['decisions', 'interrupted', 'unclassified', 'unclassified_errors'])
  }
  const before = t.bindingPanics()
  loadNative().telemetryArmClassifyPanic(CLASSIFY_PANIC)
  assert.deepEqual(t.classify(body([use('t1')], [result('t1')])).decisions, [])
  assert.equal(t.bindingPanics(), before + 1)
  assert.equal(t.clientVersion([['User-Agent', 'claude-cli/2.1.291 (external, cli)']]), '2.1.291')
  assert.equal(t.clientVersion({ 'user-agent': 'curl/8' }), '')
  assert.equal(t.clientVersion(null), '')
  assert.equal(t.commandClass('git push origin main'), 'git push')
  assert.equal(t.commandClass(null), 'other')
  assert.equal(t.allowEntry('Write', 'other'), null)
  assert.equal(t.modelName('acme-secret-finetune'), 'other')
  assert.ok(Array.isArray(t.safetyLists().suggestible_classes))
  assert.ok(t.catalog().catalog_version >= 3)
  assert.ok(t.datasheet().length > 0)
  const tr = t.decisionTracker({ maxConversations: 2, maxIds: 2 })
  tr.responseDone('c1', 'r1', 100.0)
  assert.deepEqual(tr.lookup('c1', 104.25), [4250, 'r1'])
  assert.deepEqual(tr.lookup('c9', 1.0), [null, null])
  assert.equal(tr.seen('c1', 'a'), false)
  assert.equal(tr.seen('c1', 'a'), true)
})

test('a missing or broken addon: unavailable, or the export-nothing answers', () => {
  assert.throws(() => loadTelemetry({ loadNative: () => { throw new Error('nope') } }), TelemetryUnavailable)
  assert.throws(() => loadTelemetry({ loadNative: () => ({}) }), TelemetryUnavailable)
  const boom = () => { throw new Error('boom') }
  class Guard { filter() { return 'not json' } takeDropped() { return boom() } buildFirings() { return boom() } }
  const t = loadTelemetry({ loadNative: () => ({ TelemetryGuard: Guard, telemetryClassify: boom, telemetryAllowEntry: boom, telemetryModelName: boom, telemetryCatalogJson: boom }) })
  const g = t.exportGuard()
  assert.deepEqual(g.filter('span', { a: 1 }), {})
  assert.deepEqual(g.takeDropped(), [])
  assert.deepEqual(g.buildFirings([], 1), { spans: [], metrics: [], logs: [] })
  assert.deepEqual(t.classify({}).decisions, [])
  assert.equal(t.allowEntry('Bash', 'ls'), null)
  assert.equal(t.modelName('x'), 'other')
  assert.throws(() => t.catalog(), TelemetryError)
  assert.deepEqual(t.decisionTracker().lookup('c', 1), [null, null])
})

test('the key file is created once with user-only permissions', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cc-telemetry-'))
  const p = path.join(dir, 'sub', 'telemetry.key')
  const k = loadOrCreateKey(p)
  assert.equal(k.length, 32)
  assert.deepEqual(loadOrCreateKey(p), k)
  if (process.platform !== 'win32') assert.equal(fs.statSync(p).mode & 0o777, 0o600)
  fs.writeFileSync(path.join(dir, 'bad.key'), 'not a key')
  assert.equal(loadOrCreateKey(path.join(dir, 'bad.key')), null)
})
