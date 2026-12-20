'use strict'
// cc-rules budget fixtures (crates/cc-rules/tests/budget/B*.json) on the Node binding, through the shared runner
// (crates/cc-rules/tests/conformance/run.mjs): one subtest per B-file, on the raw addon (JSON text in and out).
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { loadNative } = require('../rules')

const BUDGET = path.join(__dirname, '..', '..', '..', 'crates', 'cc-rules', 'tests', 'budget')
const RUNNER = path.join(BUDGET, '..', 'conformance', 'run.mjs')
const onDisk = () => fs.readdirSync(BUDGET).filter((f) => f.endsWith('.json')).length

test('every budget fixture on the Node binding', async (t) => {
  const { loadBudgetFixtures, runBudget } = await import(pathToFileURL(RUNNER).href)
  const n = loadNative()
  const fixtures = loadBudgetFixtures()
  assert.ok(fixtures.length >= 16, `${fixtures.length} fixtures`)
  assert.equal(fixtures.length, onDisk())
  let run = 0
  for (const f of fixtures) await t.test(f.file, () => { run += 1; assert.deepEqual(runBudget(n, f), []) })
  assert.equal(run, onDisk())
})
