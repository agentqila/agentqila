// The rules API of the nodejs WASM build (wasm-pack ... --target nodejs --out-dir pkg-node -- --no-default-features --features rules).
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { statSync } from 'node:fs'

const require = createRequire(import.meta.url)
const w = require('../pkg-node/cc_wasm.js')
const RULE = { id: 'spend', on: 'before_request', scope: 'session', when: { all: [{ metric: 'session.cost_usd', op: '>', value: 5 }] }, then: [{ action: 'warn' }] }

test('validate: ok, and errors naming rule and field', () => {
  assert.deepEqual(JSON.parse(w.rules_validate(JSON.stringify([RULE]))), { ok: true, errors: [], count: 1 })
  const bad = { ...RULE, when: { all: [{ metric: 'nope', op: '>', value: 1 }] } }
  const v = JSON.parse(w.rules_validate(JSON.stringify(bad)))
  assert.equal(v.ok, false)
  assert.equal(v.errors[0].rule_id, 'spend')
  assert.equal(v.errors[0].field, 'when.all[0].metric')
})

test('describe: words, or an Error carrying the errors', () => {
  assert.equal(w.rules_describe(JSON.stringify(RULE)), 'Before each request, if the session has cost more than $5, warn.')
  assert.throws(() => w.rules_describe(JSON.stringify({ ...RULE, then: [] })), (e) => JSON.parse(e.message)[0].field === 'then')
})

test('catalogue lists every spec metric family and action', () => {
  const cat = JSON.parse(w.rules_catalogue())
  const names = cat.metrics.map((m) => m.name)
  for (const m of ['request.model', 'request.cache_loss_usd', 'session.cost_usd', 'day.requests_per_min', 'global.idle_s', 'tool.loop_repeats', 'tool.duration_s']) assert.ok(names.includes(m), m)
  assert.equal(cat.actions.length, 17)
})

test('templates: 8, each valid', () => {
  const t = JSON.parse(w.rules_templates())
  assert.equal(t.length, 8)
  for (const item of t) assert.equal(JSON.parse(w.rules_validate(JSON.stringify(item.rule))).ok, true, item.id)
})

test('notify message: text and webhook body from the engine', () => {
  const out = JSON.parse(w.rules_notify_message(JSON.stringify({ rule_id: 'r1', rule_name: 'Rule one', matched: { 'session.cost_usd': 5.5 }, run_id: 'root', message: 'over budget', format: 'teams' })))
  assert.equal(out.text, 'AgentQila: Rule one — over budget (session root, $5.50)')
  assert.equal(out.payload['@type'], 'MessageCard')
  assert.throws(() => w.rules_notify_message('[]'))
})

test('the rules-only build stays small enough to load on the Guard page', () => {
  const size = statSync(new URL('../pkg-node/cc_wasm_bg.wasm', import.meta.url)).size
  assert.ok(size < 2_500_000, `cc_wasm_bg.wasm is ${size} bytes`)
})
