'use strict'
// cc-scale conformance cases on the Node binding (raw addon, JSON text in and out): the same outcomes as the Rust
// runner (crates/cc-scale/tests/conformance.rs) and the Python one (python/tests/test_scale_conformance.py).
// Each case is {name, op, in, out}; the answer must contain every key of out. Times JSON cannot carry are "nan",
// "inf", "-inf"; a step's `raw` field is sent as that exact text.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadNative } = require('../rules')

const ROOT = path.join(__dirname, '..', '..', '..')
const GROUPS = [
  'crates/cc-scale/tests/conformance/window',
  'crates/cc-scale/tests/conformance/gauge',
  'crates/cc-scale/tests/conformance/freshness',
  'crates/cc-scale/tests/conformance/single_use',
  'crates/cc-scale/tests/conformance/quota',
]

const num = (v) => (v === 'nan' ? NaN : v === 'inf' ? Infinity : v === '-inf' ? -Infinity : v)

function contains (got, want) {
  if (want !== null && typeof want === 'object' && !Array.isArray(want)) {
    return got !== null && typeof got === 'object' && !Array.isArray(got) &&
      Object.entries(want).every(([k, v]) => k in got && contains(got[k], v))
  }
  if (Array.isArray(want)) {
    return Array.isArray(got) && got.length === want.length && want.every((w, i) => contains(got[i], w))
  }
  return got === want
}

function err (f) {
  try { return f() } catch (e) { return { error: e.message } }
}
const ok = (f) => err(() => { f(); return 'ok' })
const doc = (st, field) => ('raw' in st ? st.raw : JSON.stringify(st[field]))
const hitValue = (r) => (r === null || r === undefined ? 'admit' : { retry_after: r })

function repeat (st, f) {
  if (!('times' in st)) return hitValue(f())
  let admitted = 0
  for (let i = 0; i < st.times; i++) if (f() == null) admitted += 1
  return { admitted, refused: st.times - admitted }
}

function runWindow (n, input) {
  const b = new n.ScaleWindowBook()
  return {
    results: input.steps.map((st) => {
      switch (st.op) {
        case 'hit': return repeat(st, () => b.hit(st.scope, st.key, st.limit, num(st.now)))
        case 'hit_in': return repeat(st, () => b.hitIn(st.scope, st.group, st.member, st.limit, num(st.now)))
        case 'view': return err(() => JSON.parse(b.view(st.scope, st.key, st.limit, num(st.now))))
        case 'take': return JSON.parse(b.takeDeltas())
        case 'restore': return ok(() => b.restoreDeltas(doc(st, 'deltas')))
        case 'set_shared': return ok(() => b.setShared(doc(st, 'shared'), num(st.read_at)))
        case 'status': return JSON.parse(b.status(num(st.now)))
        default: throw new Error(`unknown window step ${st.op}`)
      }
    }),
  }
}

function runGauge (n, input) {
  const b = new n.ScaleGaugeBook()
  return {
    results: input.steps.map((st) => {
      switch (st.op) {
        case 'enter': return repeat(st, () => b.enter(st.scope, st.key, st.limit, num(st.now)))
        case 'leave': return b.leave(st.scope, st.key)
        case 'current': return JSON.parse(b.current())
        case 'view': return err(() => JSON.parse(b.view(st.scope, st.key, st.limit, num(st.now))))
        case 'set_shared': return ok(() => b.setShared(doc(st, 'shared'), num(st.read_at)))
        case 'status': return JSON.parse(b.status(num(st.now)))
        default: throw new Error(`unknown gauge step ${st.op}`)
      }
    }),
  }
}

function run (n, op, i) {
  switch (op) {
    case 'window': return runWindow(n, i)
    case 'gauge': return runGauge(n, i)
    case 'freshness': return err(() => JSON.parse(n.scaleFreshness(JSON.stringify(i))))
    case 'single_use': return err(() => ({ outcome: n.scaleSingleUseDecide(i.local_hit, i.shared) }))
    case 'single_use_digest': return err(() => ({ digest: n.scaleSingleUseDigest(i.key, i.kind, i.value) }))
    case 'single_use_derive_key': return err(() => ({ key: n.scaleSingleUseDeriveKey(i.key) }))
    case 'single_use_fingerprint': return err(() => ({ fp: n.scaleSingleUseFingerprint(i.key) }))
    case 'conversation_digest': return err(() => ({
      digest: n.scaleConversationDigest(i.key, i.workspace, i.conversation)
    }))
    case 'quota_facts': return JSON.parse(n.scaleQuotaFacts(i.window_total, i.gauge_total))
    case 'quota_check': return err(() => JSON.parse(n.scaleQuotaCheck(
      JSON.stringify(i.facts), JSON.stringify(i.limits), i.streaming, num(i.now))))
    default: throw new Error(`unknown op ${op}`)
  }
}

test('every cc-scale conformance case on the Node binding', async (t) => {
  const n = loadNative()
  let total = 0
  for (const g of GROUPS) {
    const dir = path.join(ROOT, ...g.split('/'))
    const files = fs.readdirSync(dir).filter((f) => f.endsWith('.json')).sort()
    assert.ok(files.length > 0, `no cases in ${g}`)
    for (const f of files) {
      const c = JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8'))
      await t.test(`${path.basename(g)}/${f}`, () => {
        const got = run(n, c.op, c.in)
        assert.ok(contains(got, c.out), `${c.name}\n want ${JSON.stringify(c.out)}\n got  ${JSON.stringify(got)}`)
      })
      total += 1
    }
  }
  assert.ok(total >= 60, `only ${total} cases`)
})
