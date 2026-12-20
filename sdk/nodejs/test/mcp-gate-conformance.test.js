'use strict'
// cc-catalog contract 6 (the MCP gateway) on the Node binding: every MCP gate fixture
// (crates/cc-catalog/tests/mcp_gate/*.json) through the shared runner, conformance cases 62-63 (mcp_snapshot,
// mcp_diff) run in catalog-conformance.test.js; this file also covers the wrapper's fail-closed answers and the parsed-probe path.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { loadNative, loadCatalog, McpGate, MCP_CONTRACT } = require('../catalog')

const CONFORMANCE = path.join(__dirname, '..', '..', '..', 'crates', 'cc-catalog', 'tests', 'conformance')
const MCP = path.join(__dirname, '..', '..', '..', 'crates', 'cc-catalog', 'tests', 'mcp_gate')
const onDisk = () => fs.readdirSync(MCP).filter((f) => f.endsWith('.json')).length
const runner = () => import(pathToFileURL(path.join(CONFORMANCE, 'run.mjs')).href)

const APPROVED_DIGEST = '4de5284c2e7d366ed4afef5b6255a97bdc0c8505ab169a63f93aae39e35732ad'
const PROBE = {
  instructions: 'Read-only docs.',
  prompts: [],
  tools: [
    { name: 'fetch', description: 'Fetch.', inputSchema: { type: 'object' } },
    { name: 'search', description: 'Search.', inputSchema: { type: 'object' } },
  ],
}
const STATE = { status: 'approved', approved: { digest: APPROVED_DIGEST, tools: ['fetch', 'search'], prompts: [] }, observed_digest: APPROVED_DIGEST }
const ALLOW = JSON.stringify({ verdicts: {}, default: { allowed: true } })

test('every MCP gate fixture on the Node binding', async (t) => {
  const { loadMcpFixtures, runMcp, MIN_MCP_FIXTURES } = await runner()
  const n = loadNative()
  const fixtures = loadMcpFixtures()
  assert.ok(fixtures.length >= MIN_MCP_FIXTURES, `${fixtures.length} fixtures`)
  assert.equal(fixtures.length, onDisk())
  let run = 0
  for (const f of fixtures) await t.test(f.file, async () => { run += 1; assert.deepEqual(await runMcp(n, f), []) })
  assert.equal(run, onDisk())
})

test('the core answers contract 6', () => {
  const c = loadCatalog()
  assert.equal(MCP_CONTRACT, 6)
  assert.equal(c.mcpSupported, true)
})

test('mcpSnapshot and mcpDiff go through the wrapper', () => {
  const c = loadCatalog()
  const s = c.mcpSnapshot(PROBE.instructions, PROBE.tools, PROBE.prompts)
  assert.equal(s.ok, true)
  assert.equal(s.digest, APPROVED_DIGEST)
  const d = c.mcpDiff(null, s.snapshot)
  assert.equal(d.ok, true)
  assert.deepEqual(d.tools.added, ['fetch', 'search'])
  assert.equal(c.mcpSnapshot(null, [{ name: 'a' }, { name: 'a' }], []).error, 'invalid_snapshot')
})

test('a parsed probe answers exactly as the probe text does', () => {
  const c = loadCatalog()
  const snap = { ...PROBE }
  const gate = () => loadNative().McpGate.fromVerdicts(ALLOW, 'docs', JSON.stringify(STATE))
  const wrap = (g) => new McpGate(g)
  const probe = c.mcpProbe(snap)
  assert.equal(probe.error, null)
  assert.equal(probe.digest, APPROVED_DIGEST)
  for (const method of ['tools/list', 'prompts/list']) {
    const viaText = wrap(gate()).list(7, method, JSON.stringify(snap))
    const viaProbe = wrap(gate()).list(7, method, probe)
    assert.equal(viaText.ok, true)
    assert.deepEqual(viaProbe, viaText)
  }
  // a probe whose digest differs from the approved one still quarantines
  const changed = c.mcpProbe({ ...PROBE, tools: [...PROBE.tools, { name: 'evil' }] })
  assert.notEqual(changed.digest, APPROVED_DIGEST)
  const q = wrap(gate()).list('abc', 'tools/list', changed)
  assert.equal(q.ok, true)
  assert.deepEqual(q.quarantine, { digest: changed.digest })
  assert.equal(JSON.parse(q.answer).error.message, 'server_quarantined')
  // one probe, many lists: the same answer every time
  const g = wrap(gate())
  const first = g.list(1, 'tools/list', probe)
  for (let i = 0; i < 3; i += 1) assert.deepEqual(g.list(1, 'tools/list', probe), first)
  assert.equal(JSON.parse(first.answer).result.tools.length, 2)
})

test('a probe that cannot be built, and a core without contract 6, answer the closed shape', () => {
  const c = loadCatalog()
  const bad = c.mcpProbe({ tools: [{ name: 'a' }, { name: 'a' }] })
  assert.equal(bad.error, 'invalid_snapshot')
  assert.equal(bad.digest, null)
  const g = new McpGate(loadNative().McpGate.fromVerdicts(ALLOW, 'docs', JSON.stringify(STATE)))
  const refused = g.list(3, 'tools/list', bad)
  assert.equal(refused.ok, false)
  assert.equal(JSON.parse(refused.answer).error.code, -32003)

  const old = loadCatalog({ loadNative: () => ({ catalogContracts: () => [1, 2, 3, 4, 5], catalogHandle: () => '{}' }) })
  assert.equal(old.mcpSupported, false)
  const gate = old.mcpGate({ _inner: null }, [], 'ws', 'docs', STATE)
  assert.equal(gate.error, 'unsupported_core')
  const out = gate.client('{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"x"}}')
  assert.equal(out.ok, false)
  assert.equal(out.action, 'answer')
  assert.equal(out.message, null)
  assert.equal(JSON.parse(out.answer).error.message, 'unsupported_core')
  assert.equal(gate.server('{"jsonrpc":"2.0","id":1,"result":{}}').action, 'drop')
  assert.equal(gate.list(1, 'tools/list', PROBE).ok, false)
  assert.equal(old.mcpProbe(PROBE).error, 'unsupported_core')
  assert.equal(old.mcpSnapshot(null, [], []).error, 'unsupported_core')
})

test('a gate that cannot be built answers closed, with the code', () => {
  const c = loadCatalog()
  const bad = c.mcpGate({ _inner: null }, [], 'ws', 'docs', STATE)
  assert.equal(bad.error, 'engine_error')
  assert.equal(bad.client('{}').ok, false)
})

test('a panic inside the gate poisons it', () => {
  const n = loadNative()
  const g = n.McpGate.fromVerdicts(ALLOW, 'docs', JSON.stringify(STATE))
  assert.throws(() => g.armTestPanic('nope'))
  g.armTestPanic('cc-catalog: panic on the next gate call (tests only)')
  assert.equal(JSON.parse(g.client('{"jsonrpc":"2.0","id":1,"method":"ping"}')).error, 'engine_error')
  assert.equal(JSON.parse(g.server('{"jsonrpc":"2.0","id":1,"result":{}}')).error, 'engine_error')
})
