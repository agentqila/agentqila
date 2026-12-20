import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { loadCases, runCase } from '../../cc-rules/tests/conformance/run.mjs'

const { RuleEngine } = createRequire(import.meta.url)('../pkg-node/cc_wasm.js')

for (const c of loadCases()) {
  test(`wasm conformance: ${c.file}`, () => assert.deepEqual(runCase(() => new RuleEngine(10000), c), []))
}

test('wasm: bad input throws instead of trapping, and the engine keeps working', () => {
  const e = new RuleEngine(100)
  assert.throws(() => e.beforeRequest('{', '{}'), /invalid request context/)
  assert.throws(() => e.loadRules('[{"id": 1}]'), (err) => Array.isArray(JSON.parse(err.message)))
  const out = JSON.parse(e.beforeRequest(JSON.stringify({ run_id: 'r', now: 1 }), JSON.stringify({ model: 'm', messages: [{ role: 'user', content: 'x' }] })))
  assert.equal(out.block, null)
})

const SLOT_RULES = [
  { id: 'one-sub', on: 'before_request', scope: 'session', when: { all: [{ metric: 'request.is_subagent', op: '==', value: true }] }, then: [{ action: 'max_concurrent_subagents', n: 1, max_wait_s: 5, over: 'block' }] },
  { id: 'sub-sonnet', on: 'before_request', scope: 'session', when: { all: [{ metric: 'request.model', op: 'starts_with', value: 'claude-opus' }] }, then: [{ action: 'switch_model', to: 'claude-sonnet-5-5' }] },
]
const T0 = 1791779400
const sub = (e, i, now) => JSON.parse(e.beforeRequest(JSON.stringify({ run_id: `sub-${i}`, root_run_id: 'root', request_id: `s${i}`, now }), JSON.stringify({ model: 'claude-opus-5-5', max_tokens: 10, messages: [{ role: 'user', content: 'task' }] })))

test('wasm: a queued subagent request returns request null; slotWait finishes with the outcome to send', () => {
  const e = new RuleEngine(100)
  e.loadRules(JSON.stringify(SLOT_RULES))
  assert.equal(sub(e, 0, T0).throttle.slot_wait, false)
  const queued = sub(e, 1, T0 + 1)
  assert.equal(queued.throttle.slot_wait, true)
  assert.equal(queued.request, null)
  assert.ok(queued.edits.every((x) => x.outcome === 'done'))
  const wait = JSON.parse(e.slotWait('sub-1', 'root', 's1', T0 + 2))
  assert.equal(wait.state, 'wait')
  assert.ok(wait.wait_ms >= 1 && wait.wait_ms <= 1000)
  e.requestDone('sub-0', 'root', 's0')
  const go = JSON.parse(e.slotWait('sub-1', 'root', 's1', T0 + 3))
  assert.equal(go.state, 'go')
  assert.equal(go.outcome.request.model, 'claude-sonnet-5-5')
})
