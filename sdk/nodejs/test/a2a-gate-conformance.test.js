'use strict'
// cc-a2a on the Node binding: every gate fixture (crates/cc-a2a/tests/conformance/gate/*.json, the matcher of
// crates/cc-a2a/tests/gate.rs) and every contract 1 case (crates/cc-a2a/tests/conformance/card, .../methods,
// .../ids, .../parts, .../push), plus the wrapper's fail-closed answers and the panic hook.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadA2a, A2A_CORE_CONTRACT } = require('../a2a')
const { loadNative } = require('../catalog')

const ROOT = path.join(__dirname, '..', '..', '..')
const GATE = path.join(ROOT, 'crates/cc-a2a/tests/conformance/gate')
const HANDLE_SUITES = [
  'crates/cc-a2a/tests/conformance/card',
  'crates/cc-a2a/tests/conformance/methods',
  'crates/cc-a2a/tests/conformance/ids',
  'crates/cc-a2a/tests/conformance/parts',
  'crates/cc-a2a/tests/conformance/push',
]
/** The contract 1 ops the handle suites send (each goes to `a2aHandle`). */
const HANDLE_OPS = ['contract', 'card_snapshot', 'card_diff', 'card_republish', 'method_check', 'id_mint', 'id_check',
  'chain_digest', 'parts_classify', 'strip_metadata', 'push_url', 'address_public',
  // an op the contract does not have (push P13 checks it answers unknown_op)
  'nope']
const PANIC_TOKEN = 'cc-a2a: panic on the next gate call (tests only)'
const IDS_TOKEN = 'cc-a2a: deterministic ids (tests only)'
const MIN_GATE = 60

const files = (dir) => fs.readdirSync(dir).filter((f) => f.endsWith('.json')).sort()
const read = (dir, f) => JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8'))
const str = (v) => (typeof v === 'string' ? v : JSON.stringify(v))
const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)

/** The gate fixture matcher (gate.rs `check`). */
function check(want, got, at, vars, errs) {
  if (isObj(want)) {
    if ('$absent' in want) {
      if (got !== null && got !== undefined) errs.push(`${at}: want absent, got ${JSON.stringify(got)}`)
      return
    }
    if (typeof want.$var === 'string') {
      const name = want.$var
      if (name in vars) {
        if (canon(vars[name]) !== canon(got)) errs.push(`${at}: $${name} is ${JSON.stringify(vars[name])}, got ${JSON.stringify(got)}`)
      } else if (got === null || got === undefined) errs.push(`${at}: $${name} cannot bind null`)
      else vars[name] = got
      return
    }
    if (!isObj(got)) { errs.push(`${at}: want an object, got ${JSON.stringify(got)}`); return }
    for (const [k, w] of Object.entries(want)) check(w, got[k] === undefined ? null : got[k], `${at}.${k}`, vars, errs)
    return
  }
  if (Array.isArray(want)) {
    if (!Array.isArray(got) || got.length !== want.length) { errs.push(`${at}: want ${JSON.stringify(want)}, got ${JSON.stringify(got)}`); return }
    want.forEach((w, i) => check(w, got[i], `${at}[${i}]`, vars, errs))
    return
  }
  if (want !== got) errs.push(`${at}: want ${JSON.stringify(want)}, got ${JSON.stringify(got)}`)
}

function substitute(v, vars) {
  if (isObj(v)) {
    const keys = Object.keys(v)
    if (keys.length === 1 && typeof v.$var === 'string') {
      if (!(v.$var in vars)) throw new Error(`unbound $${v.$var}`)
      return vars[v.$var]
    }
    return Object.fromEntries(keys.map((k) => [k, substitute(v[k], vars)]))
  }
  return Array.isArray(v) ? v.map((x) => substitute(x, vars)) : v
}

function decoded(raw) {
  const v = JSON.parse(raw)
  for (const k of ['message', 'answer', 'data']) if (typeof v[k] === 'string') v[k] = JSON.parse(v[k])
  for (const k of ['before', 'events']) if (Array.isArray(v[k])) v[k] = v[k].map((s) => JSON.parse(s))
  return v
}

/** Every gate call a fixture makes, on the raw native gate (JSON text in and out). */
const CALLS = {
  'prepare': (g, a) => g.prepare(a[0], a[1]),
  'decide': (g, a) => g.decide(a[0], a[1]),
  'apply_packages': (g, a) => g.applyPackages(a[0]),
  'list_tasks': (g, a) => g.listTasks(a[0]),
  'push_config': (g, a) => g.pushConfig(a[0]),
  'extended_card': (g, a) => g.extendedCard(a[0], a[1]),
  'server': (g, a) => g.server(a[0]),
  'event': (g, a) => g.event(a[0]),
  'finish': (g) => g.finish(),
}

function runGate(n, c, file) {
  let g
  try {
    g = n.A2aGate._seeded(str(c.state), c.seed ?? 1, IDS_TOKEN)
  } catch (e) {
    if (c.new_error) return e.message === c.new_error ? [] : [`${file}: new: want ${c.new_error}, got ${e.message}`]
    return [`${file}: new refused the state: ${e.message}`]
  }
  if (c.new_error) return [`${file}: new: want ${c.new_error}, got a gate`]
  const errs = []
  const vars = {}
  c.steps.forEach((step, i) => {
    const call = CALLS[step.call]
    if (!call) throw new Error(`unknown call ${step.call}`)
    const args = (step.args || []).map((x) => str(substitute(x, vars)))
    const raw = call(g, args)
    const at = `${file} step ${i} (${step.call})`
    for (const l of step.lacks || []) if (raw.includes(l)) errs.push(`${at}: answer contains ${JSON.stringify(l)}`)
    check(step.expect, decoded(raw), at, vars, errs)
  })
  return errs
}

/** JSON text with object keys sorted (equality that ignores member order, as serde_json's and Python's). */
const canon = (v) => (Array.isArray(v) ? `[${v.map(canon).join(',')}]`
  : isObj(v) ? `{${Object.keys(v).sort().map((k) => `${JSON.stringify(k)}:${canon(v[k])}`).join(',')}}` : JSON.stringify(v))

function contains(got, want) {
  if (isObj(got) && isObj(want)) return Object.entries(want).every(([k, v]) => k in got && contains(got[k], v))
  return canon(got) === canon(want)
}

function runHandle(n, c, file) {
  const req = 'request_text' in c ? c.request_text : JSON.stringify(c.request)
  const op = 'request' in c ? c.request.op : JSON.parse(c.request_text).op
  assert.ok(HANDLE_OPS.includes(op), `${file}: op ${op}`)
  const raw = n.a2aHandle(req)
  const got = JSON.parse(raw)
  assert.ok(contains(got, c.expect), `${file}: got ${raw}, want ${JSON.stringify(c.expect)}`)
  if (c.answer_json) assert.ok(contains(JSON.parse(got.answer), c.answer_json), `${file}: answer`)
  for (const s of c.not_contains || []) assert.ok(!raw.includes(s), `${file}: echoes ${s}`)
  if (c.id_kind) assert.match(got.id, c.id_kind === 'task' ? /^a2at_[A-Za-z0-9_-]{22}$/ : /^a2ac_[A-Za-z0-9_-]{22}$/)
  if (c.compare) {
    const other = JSON.parse(n.a2aHandle(JSON.stringify(c.compare.request)))
    assert.equal(typeof got.digest, 'string')
    if (c.compare.digest === 'same') assert.equal(got.digest, other.digest, file)
    else assert.notEqual(got.digest, other.digest, file)
  }
}

test('every gate fixture on the Node binding', () => {
  const n = loadNative()
  const list = files(GATE)
  assert.ok(list.length >= MIN_GATE, `${list.length} fixtures`)
  const errs = list.flatMap((f) => runGate(n, read(GATE, f), f))
  assert.deepEqual(errs, [])
})

test('every contract 1 case on the Node binding', () => {
  const n = loadNative()
  let total = 0
  for (const suite of HANDLE_SUITES) {
    const dir = path.join(ROOT, suite)
    for (const f of files(dir)) {
      const c = read(dir, f)
      runHandle(n, c, `${suite}/${f}`)
      for (const [i, extra] of (c.also || []).entries()) runHandle(n, extra, `${suite}/${f} also[${i}]`)
      total += 1
    }
  }
  assert.ok(total >= 50, `${total} cases`)
})

test('the wrapper answers contract 1 and objects', () => {
  const a = loadA2a()
  assert.equal(A2A_CORE_CONTRACT, 1)
  assert.equal(a.supported, true)
  assert.equal(a.handle({ v: 1, op: 'contract' }).contract, 1)
  const g = a.gate({})
  assert.equal(g.error, 'invalid_state')
  assert.deepEqual(g.prepare('{}', {}), { ok: false, error: 'invalid_state' })
})

test('deterministic ids need the test token and are not on the wrapper', () => {
  const n = loadNative()
  assert.throws(() => n.A2aGate._seeded('{}', 1, 'guess'), /not_a_test/)
  assert.equal(typeof loadA2a().seededGate, 'undefined')
})

test('a core without contract 1 answers unsupported_core', () => {
  const a = loadA2a(() => ({ a2aContracts: () => [], a2aHandle: () => '{"ok":true}' }))
  assert.equal(a.supported, false)
  assert.deepEqual(a.handle({ v: 1, op: 'contract' }), { ok: false, error: 'unsupported_core' })
  assert.equal(a.gate({}).error, 'unsupported_core')
})

test('a panic inside the gate answers engine_error and poisons the gate', () => {
  const n = loadNative()
  const fixture = read(GATE, files(GATE)[0])
  const g = n.A2aGate._seeded(str(fixture.state), 1, IDS_TOKEN)
  assert.throws(() => g.armTestPanic('wrong'))
  g.armTestPanic(PANIC_TOKEN)
  const req = JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'ListTasks', params: {} })
  assert.deepEqual(JSON.parse(g.prepare(req, '{"A2A-Version":"1.0"}')), { ok: false, error: 'engine_error' })
  assert.deepEqual(JSON.parse(g.listTasks('[]')), { ok: false, error: 'engine_error' })
})
