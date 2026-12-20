'use strict'
// cc-catalog conformance on the Node binding: every case (crates/cc-catalog/tests/conformance/*.json) statelessly and
// through a snapshot, every tool-gate fixture (crates/cc-catalog/tests/tool_gate/*.json), through the shared runner.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { loadNative } = require('../catalog')

const CONFORMANCE = path.join(__dirname, '..', '..', '..', 'crates', 'cc-catalog', 'tests', 'conformance')
const GATE = path.join(CONFORMANCE, '..', 'tool_gate')
const onDisk = (dir) => fs.readdirSync(dir).filter((f) => f.endsWith('.json')).length
const runner = () => import(pathToFileURL(path.join(CONFORMANCE, 'run.mjs')).href)

test('every conformance case on the Node binding', async (t) => {
  const { loadCases, runCase, MIN_CASES } = await runner()
  const n = loadNative()
  const cases = loadCases()
  assert.ok(cases.length >= MIN_CASES && MIN_CASES >= 30, `${cases.length} cases`)
  assert.equal(cases.length, onDisk(CONFORMANCE))
  let run = 0
  for (const c of cases) await t.test(c.file, async () => { run += 1; assert.deepEqual(await runCase(n, c), []) })
  assert.equal(run, onDisk(CONFORMANCE))
})

test('every tool-gate fixture on the Node binding', async (t) => {
  const { loadGateFixtures, runGate, MIN_FIXTURES } = await runner()
  const n = loadNative()
  const fixtures = loadGateFixtures()
  assert.ok(fixtures.length >= MIN_FIXTURES && MIN_FIXTURES >= 16, `${fixtures.length} fixtures`)
  assert.equal(fixtures.length, onDisk(GATE))
  let run = 0
  for (const f of fixtures) await t.test(f.file, () => { run += 1; assert.deepEqual(runGate(n, f), []) })
  assert.equal(run, onDisk(GATE))
})

// The JS counterpart of tests/tool_gate.rs a_snapshot_gate_agrees_with_tool_filter: the real ToolGate(snapshot, ...)
// withholds exactly what the snapshot's tool_filter withholds, for every contract 3 case.
test('a snapshot gate agrees with tool_filter', async () => {
  const { loadCases } = await runner()
  const n = loadNative()
  let seen = 0
  for (const c of loadCases()) {
    for (const req of [c.request, ...(c.also ?? []).map((a) => a.request)]) {
      if (req.op !== 'tool_filter' || req.v !== 3) continue
      const chain = req.chain ?? (req.principal ? [req.principal] : null)
      if (!chain) continue
      let snap
      try {
        snap = await n.CatalogSnapshot.build(req.mode ?? 'shared', JSON.stringify(req.nodes ?? []), 1,
          JSON.stringify({ workspaces: req.workspaces ?? [], bindings: req.bindings ?? [] }),
          JSON.stringify({ registry: req.registry ?? [], unregistered: req.unregistered ?? 'allow' }))
      } catch { continue }
      const want = JSON.parse(snap.handle(JSON.stringify({ v: 3, op: 'tool_filter', chain, workspace: req.workspace ?? '', tools: req.tools })))
      assert.equal(want.ok, true, c.file)
      const g = new n.ToolGate(snap, req.workspace ?? '', JSON.stringify(chain), 'anthropic_messages')
      const got = JSON.parse(g.filterRequest(JSON.stringify({ tools: req.tools.map((name) => ({ name })) })))
      assert.equal(got.refuse ?? null, null, c.file)
      assert.deepEqual(got.report.withheld.map((w) => [w.key, w.reason]), want.withheld.map((w) => [w.key, w.reason]), c.file)
      assert.deepEqual(got.report.unregistered, want.unregistered, c.file)
      seen += 1
    }
  }
  assert.ok(seen >= 10, `${seen} contract 3 requests`)
})
