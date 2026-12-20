'use strict'
// C3 R3 gateways on the Node binding, on the raw addon (JSON text in and out):
//  - crates/cc-identity/tests/conformance/gateway/*.json: contract 3 cases {name, op, in, out, also?}, exact match;
//  - crates/cc-rules/tests/reconcile/R*.json: steps {call, args, expect | expect_error, forbidden?};
//  - crates/cc-telemetry/tests/decision_summary/*.json: runs {steps | raw, out | error}; steps_*.json: cases
//    {identity, steps, out | error, summary} of the step normaliser.
// The same files run in Rust and in python/tests/test_gateway_core.py.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadNative } = require('../catalog')
const { loadIdentity, GATEWAY_OPS } = require('../identity')
const { gatewayReconcile } = require('../rules')
const { loadTelemetry } = require('../telemetry')

const CRATES = path.join(__dirname, '..', '..', '..', 'crates')
// Integers beyond 2^53 (a fixture sends i64::MAX) do not survive JSON.parse; they are carried as a marked string and
// written back as the digits when the request text is built.
const BIG = /(?<![\d."])(-?\d{16,})(?![\d.eE"])/g
const wire = (v) => JSON.stringify(v).replace(/"@@big:(-?\d+)@@"/g, '$1')
const files = (...parts) => {
  const dir = path.join(CRATES, ...parts)
  return fs.readdirSync(dir).filter((f) => f.endsWith('.json')).sort()
    .map((f) => ({ file: f, ...JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8').replace(BIG, '"@@big:$1@@"')) }))
}

test('every contract 3 gateway case on the Node binding, exact match', () => {
  const n = loadNative()
  assert.deepEqual(n.identityContracts(), [1, 2, 3, 4, 5, 6])
  const cases = files('cc-identity', 'tests', 'conformance', 'gateway')
  assert.ok(cases.length >= 30, `${cases.length} cases`)
  const ops = ['gateway_outbound', 'gateway_reply_headers', 'gateway_inbound', 'gateway_assert_sign', 'gateway_assert_verify', 'gateway_hop_sign', 'gateway_hop_verify']
  assert.deepEqual(GATEWAY_OPS, ops)
  for (const c of cases) {
    const pairs = [{ op: c.op, in: c.in, out: c.out }, ...(c.also ?? []).map((a) => ({ op: a.op ?? c.op, in: a.in, out: a.out }))]
    for (const p of pairs) {

      const got = JSON.parse(n.identityHandle(wire({ v: 3, op: p.op, ...p.in })))
      assert.deepEqual(got, p.out, `${c.file}: ${c.name}`)
    }
  }
})

test('every reconcile fixture on the Node binding', () => {
  const n = loadNative()
  const fixtures = files('cc-rules', 'tests', 'reconcile')
  assert.ok(fixtures.length >= 20, `${fixtures.length} fixtures`)
  const text = (v) => (typeof v === 'string' ? v : JSON.stringify(v))
  const call = (s) => {
    const a = s.args
    if (s.call === 'reply_facts') return n.rulesReconcileFacts(a.kind, JSON.stringify(a.headers))
    if (s.call === 'parse_logs') return 'cc_keys' in a ? n.rulesReconcileParseKeyed(a.kind, text(a.page), JSON.stringify(a.cc_keys)) : n.rulesReconcileParse(a.kind, text(a.page))
    if (s.call === 'reconcile') return n.rulesReconcileRun(JSON.stringify(a.cc_rows), JSON.stringify(a.gw_rows), JSON.stringify(a.prices), a.params === undefined ? '' : JSON.stringify(a.params))
    throw new Error(`unknown call ${s.call}`)
  }
  for (const f of fixtures) {
    f.steps.forEach((s, i) => {
      const at = `${f.file} step ${i + 1}`
      if (s.expect_error !== undefined) {
        assert.throws(() => call(s), (e) => e.message === s.expect_error, at)
        return
      }
      const raw = call(s)
      assert.deepEqual(JSON.parse(raw), s.expect, at)
      for (const bad of s.forbidden ?? []) assert.ok(!raw.includes(bad), `${at}: contains ${bad}`)
    })
  }
})

test('the decision summary fixtures on the Node binding', () => {
  const n = loadNative()
  const t = loadTelemetry()
  const cases = files('cc-telemetry', 'tests', 'decision_summary').filter((c) => !c.file.startsWith('steps_'))
  assert.ok(cases.length >= 4)
  let base = null
  for (const c of cases) {
    const outs = []
    for (const run of c.runs) {
      const raw = run.raw !== undefined ? run.raw : JSON.stringify(run.steps)
      if (run.error !== undefined) {
        assert.throws(() => n.telemetryDecisionSummary(raw), (e) => e.message === run.error, c.file)
        assert.equal(t.decisionSummary(raw), null)
        continue
      }
      const got = n.telemetryDecisionSummary(raw)
      assert.equal(got, run.out, c.file)
      assert.equal(t.decisionSummary(run.steps), got)
      outs.push(got)
    }
    if (c.same) assert.equal(new Set(outs).size, 1, c.file)
    if (c.base) base = outs[0]
    if (c.differs) assert.notEqual(outs[0], base, c.file)
  }
  assert.ok(base)
})

test('the decision steps fixtures on the Node binding', () => {
  const n = loadNative()
  const t = loadTelemetry()
  const cases = files('cc-telemetry', 'tests', 'decision_summary').filter((c) => c.file.startsWith('steps_'))
  assert.ok(cases.length >= 6)
  for (const f of cases) {
    assert.equal(f.op, 'decision_steps', f.file)
    for (const c of f.cases) {
      const at = `${f.file}: ${c.name}`
      if (c.error !== undefined) {
        assert.throws(() => n.telemetryDecisionSteps(JSON.stringify(c.identity), JSON.stringify(c.steps)), (e) => e.message === c.error, at)
        assert.equal(t.decisionSteps(c.identity, c.steps), null, at)
        continue
      }
      assert.deepEqual(JSON.parse(n.telemetryDecisionSteps(JSON.stringify(c.identity), JSON.stringify(c.steps))), c.out, at)
      const got = t.decisionSteps(c.identity, c.steps)
      assert.deepEqual(got, c.out, at)
      assert.equal(t.decisionSummary(got), c.summary, at)
    }
  }
})

test('the gateway wrappers refuse on an old core, an odd answer or a throwing binding', () => {
  const sent = []
  const old = loadIdentity({ loadNative: () => ({ identityContracts: () => [1, 2], identityHandle: (r) => { sent.push(r); return '{"ok":true}' } }) })
  assert.equal(old.supportedGateway, false)
  const refused = old.inbound({})
  assert.deepEqual([refused.ok, refused.refuse, refused.status], [false, 'unsupported_core', 503])
  assert.equal(sent.length, 0)
  const boom = loadIdentity({ loadNative: () => ({ identityContracts: () => [1, 2, 3], identityHandle: () => { throw new Error('x') } }) })
  assert.deepEqual([boom.outbound({}).ok, boom.outbound({}).refuse], [false, 'engine_error'])
  const odd = loadIdentity({ loadNative: () => ({ identityContracts: () => [1, 2, 3], identityHandle: () => '[1]' }) })
  assert.equal(odd.hopVerify({}).ok, false)
  assert.equal(odd.handleGateway('secret_check', {}).refuse, 'unknown_op')
  const spy = loadIdentity({ loadNative: () => ({ identityContracts: () => [1, 2, 3], identityHandle: (r) => { sent.push(JSON.parse(r)); return '{"ok":true}' } }) })
  spy.hopSign({ v: 1, op: 'x' })
  assert.deepEqual([sent[0].v, sent[0].op], [3, 'gateway_hop_sign'])
  const dead = { loadNative: () => ({ rulesReconcileRun: () => { throw new Error('x') }, rulesReconcileFacts: () => 'nope' }) }
  assert.equal(gatewayReconcile.reconcile([], [], {}, {}, dead).verdict, 'unknown')
  assert.equal(gatewayReconcile.replyFacts('litellm', [], dead).gateway_call_id, null)
  assert.equal(gatewayReconcile.parseLogs('litellm', {}, dead).rows.length, 0)
})
