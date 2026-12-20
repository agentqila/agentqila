'use strict'
// cc-telemetry conformance on the Node binding: every case (crates/cc-telemetry/tests/conformance/*.json) through the
// raw addon (TelemetryGuard and the telemetry* functions, JSON text in and out), with the same outcomes as the Rust
// runner (crates/cc-telemetry/tests/conformance.rs) and the Python runner (python/tests/test_telemetry_conformance.py).
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadNative } = require('../telemetry')

const DIR = path.join(__dirname, '..', '..', '..', 'crates', 'cc-telemetry', 'tests', 'conformance')
const CASES = fs.readdirSync(DIR).filter((f) => f.endsWith('.json')).sort()
const load = (file) => JSON.parse(fs.readFileSync(path.join(DIR, file), 'utf8'))

function run(n, c) {
  if ('filter' in c) {
    const key = c.key_hex ? Buffer.from(c.key_hex, 'hex') : undefined
    const g = new n.TelemetryGuard(JSON.stringify(c.facts), c.level, key)
    c.filter.forEach((st, i) => {
      assert.deepEqual(JSON.parse(g.filter(st.signal, JSON.stringify(st.in))), st.out, `filter[${i}]`)
      assert.deepEqual(JSON.parse(g.takeDropped()), st.dropped, `filter[${i}] dropped`)
    })
  }
  for (const [a, b] of c['model_name'] ?? []) assert.equal(n.telemetryModelName(a), b, a)
  for (const [a, b] of c['bounded_tool'] ?? []) assert.equal(n.telemetryBoundedTool(a), b, a)
  for (const [a, b] of c['command_class'] ?? []) assert.equal(n.telemetryCommandClass(a), b, a)
  for (const [tool, cls, want] of c['allow_entry'] ?? []) assert.equal(n.telemetryAllowEntry(tool, cls) ?? null, want, `${tool} ${cls}`)
  ;(c['classify'] ?? []).forEach((k, i) => {
    const got = JSON.parse(n.telemetryClassify(JSON.stringify(k.body), k.client, k.version, false))
    assert.deepEqual({ unclassified_errors: got.unclassified_errors, interrupted: got.interrupted, decisions: got.decisions }, k.want, `classify[${i}]`)
  })
}

test('every telemetry conformance case on the Node binding', async (t) => {
  const n = loadNative()
  let ran = 0
  for (const file of CASES) await t.test(file, () => { run(n, load(file)); ran += 1 })
  assert.equal(ran, CASES.length)
})

test('every Rust case is replayed', () => {
  for (const f of ['01_export_guard.json', '02_no_key.json', '03_short_key.json', '04_adversarial_values.json', '05_classifier.json']) {
    assert.ok(CASES.includes(f), f)
  }
  // Guard cases carry "filter"; classifier cases "classify".
  for (const f of CASES) { const c = load(f); assert.ok('filter' in c || 'classify' in c, f) }
})
