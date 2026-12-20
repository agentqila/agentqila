'use strict'
const { test } = require('node:test')
const assert = require('node:assert/strict')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { loadNative } = require('../rules')

test('conformance cases on the Node binding', async (t) => {
  const runner = pathToFileURL(path.join(__dirname, '..', '..', '..', 'crates', 'cc-rules', 'tests', 'conformance', 'run.mjs')).href
  const { loadCases, runCase } = await import(runner)
  const n = loadNative()
  const cases = loadCases()
  assert.ok(cases.length >= 9)
  for (const c of cases) await t.test(c.file, () => assert.deepEqual(runCase(() => new n.NativeRuleEngine(10000), c), []))
})
