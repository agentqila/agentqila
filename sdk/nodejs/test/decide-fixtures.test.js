'use strict'
// The shared four-argument `decide` fixtures (fixtures/decide/*.json) on the Node binding: the same files the Rust
// runner (crates/cc-catalog/tests/decide_fixtures.rs) and the Python runner replay. The wrapper carries JSON; the
// core decides. Skipped (not failed) when the native addon is not built here, as the other catalog tests behave.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadCatalog } = require('../catalog')

const DIR = path.join(__dirname, '..', '..', '..', 'fixtures', 'decide')

const contains = (got, want) => {
  if (want !== null && typeof want === 'object' && !Array.isArray(want)) {
    return got !== null && typeof got === 'object' && Object.entries(want).every(([k, v]) => k in got && contains(got[k], v))
  }
  try { assert.deepStrictEqual(got, want); return true } catch { return false }
}

test('every decide fixture on the Node binding', (t) => {
  let catalog
  try { catalog = loadCatalog() } catch (e) { t.skip(String(e.message)); return }
  if (typeof catalog.native.catalogDecide !== 'function') { t.skip('addon predates catalogDecide: rebuild it'); return }
  let n = 0
  for (const f of fs.readdirSync(DIR).filter((x) => x.endsWith('.json')).sort()) {
    for (const c of JSON.parse(fs.readFileSync(path.join(DIR, f), 'utf8')).cases) {
      const got = catalog.decide(c.request)
      assert.ok(contains(got, c.expect), `${f}: ${c.name} got ${JSON.stringify(got)}`)
      n += 1
    }
  }
  assert.ok(n >= 90, `${n} cases`)
})
