'use strict'
// cc-catalog contract 7 (the A2A gateway's access decision) on the Node binding: every case of
// crates/cc-catalog/tests/conformance/agent_decide/*.json through the shared runner (ops 'agent_decide' and
// 'namespace_read_for', statelessly and through a snapshot), and the wrapper's answers, closed ones included.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { loadNative, loadCatalog, A2A_CONTRACT } = require('../catalog')

const CONFORMANCE = path.join(__dirname, '..', '..', '..', 'crates', 'cc-catalog', 'tests', 'conformance')
const AGENT = path.join(__dirname, '..', '..', '..', 'crates', 'cc-catalog', 'tests', 'conformance/agent_decide')
const onDisk = () => fs.readdirSync(AGENT).filter((f) => f.endsWith('.json')).length
const runner = () => import(pathToFileURL(path.join(CONFORMANCE, 'run.mjs')).href)

test('every agent_decide case on the Node binding', async (t) => {
  const { loadAgentCases, runAgentCase, MIN_AGENT_CASES } = await runner()
  const n = loadNative()
  const cases = loadAgentCases()
  assert.ok(cases.length >= MIN_AGENT_CASES && MIN_AGENT_CASES >= 30, `${cases.length} cases`)
  assert.equal(cases.length, onDisk())
  let run = 0
  for (const c of cases) await t.test(c.file, async () => { run += 1; assert.deepEqual(await runAgentCase(n, c), []) })
  assert.equal(run, onDisk())
})

const NODES = [
  { id: 'org_default', name: 'Acme' },
  { id: 'cat_ops', parent: 'org_default', name: 'Operations' },
  { id: 'ns_agents', parent: 'cat_ops', name: 'Agents' },
  { id: 'ns_runbooks', parent: 'cat_ops', name: 'Runbooks' },
]
const PARTS = {
  workspaces: [{ id: 'ws_ops', name: 'Operations' }],
  bindings: [{ workspace: 'ws_ops', catalog: 'cat_ops' }],
  assets: [{ id: 'asset_agent_a', namespace: 'ns_agents' }, { id: 'asset_agent_b', namespace: 'ns_agents' }],
}
const MEMBER = [{ workspace: 'ws_ops', ws_role: 'user', via: null }]
const ALICE = { sub: 'alice', kind: 'user', role: 'operator', groups: [], grants: [{ scope: 'asset_agent_b', privilege: 'read', via: null }], memberships: MEMBER }
const BOT_A = {
  sub: 'asset_agent_a', kind: 'agent', role: 'operator', groups: [],
  grants: [{ scope: 'asset_agent_b', privilege: 'read', via: null }, { scope: 'ns_runbooks', privilege: 'read', via: null }],
  memberships: MEMBER,
}
const STATE = { asset: 'asset_agent_b', status: 'approved', max_depth: 3 }
const CLOSED = { allowed: false, chain_failed: null, depth: 0, effective: null }

test('the core answers contract 7', () => {
  const cat = loadCatalog()
  assert.equal(A2A_CONTRACT, 7)
  assert.equal(cat.a2aSupported, true)
  assert.ok(cat.contracts.includes(7))
})

test('agentDecide through the wrapper', async () => {
  const cat = loadCatalog()
  const snap = await cat.snapshot('shared', NODES, 7, PARTS)
  const got = cat.agentDecide(snap, [ALICE, BOT_A], 'ws_ops', STATE)
  assert.equal(got.allowed, true)
  assert.equal(got.reason, 'grant')
  assert.equal(got.depth, 2)
  assert.equal(got.chain_failed, null)
  assert.deepEqual(Object.keys(got).sort(), ['allowed', 'chain_failed', 'depth', 'effective', 'reason'])
  assert.equal(cat.agentDecide(snap, ALICE, 'ws_ops', STATE).depth, 1)
  assert.equal(cat.agentDecide(snap, ALICE, 'ws_ops', { ...STATE, status: 'quarantined' }).reason, 'agent_quarantined')
  assert.equal(cat.agentDecide(snap, [ALICE, BOT_A], 'ws_ops', { ...STATE, asset: 'asset_agent_a' }).reason, 'delegation_cycle')
  const stranger = { ...ALICE, sub: 'bob', grants: [] }
  const no = cat.agentDecide(snap, [stranger, BOT_A], 'ws_ops', STATE)
  assert.deepEqual([no.allowed, no.reason, no.chain_failed], [false, 'no_grant', 0])
})

test('agentDecide fails closed and never throws', async () => {
  const cat = loadCatalog()
  const snap = await cat.snapshot('shared', NODES, 7, PARTS)
  for (const [state, code] of [
    [{ status: 'approved' }, 'missing_asset'],
    [{ asset: 'asset_agent_b', status: 'live' }, 'invalid_agent_state'],
    [{ asset: 'asset_agent_b', status: 'approved', max_depth: 9 }, 'invalid_agent_state'],
    ['approved', 'invalid_agent_state'],
    [null, 'invalid_agent_state'],
  ]) assert.deepEqual(cat.agentDecide(snap, ALICE, 'ws_ops', state), { ...CLOSED, reason: code })
  assert.deepEqual(cat.agentDecide({}, ALICE, 'ws_ops', STATE), { ...CLOSED, reason: 'engine_error' })
  assert.equal(cat.agentDecide(snap, [], 'ws_ops', STATE).reason, 'invalid_chain')
})

test('namespaceReadFor through the wrapper', async () => {
  const cat = loadCatalog()
  const snap = await cat.snapshot('shared', NODES, 7, PARTS)
  assert.equal(cat.namespaceReadFor(snap, BOT_A, 'ws_ops', 'ns_runbooks').allowed, true)
  assert.equal(cat.namespaceReadFor(snap, BOT_A, 'ws_ops', 'ns_agents').reason, 'no_grant')
  assert.equal(cat.namespaceReadFor(snap, ALICE, 'ws_ops', 'ns_runbooks').reason, 'not_an_agent')
  assert.deepEqual(cat.namespaceReadFor(snap, [ALICE, BOT_A], 'ws_ops', 'ns_runbooks'),
    { allowed: false, reason: 'chain_not_supported', effective: null, chain_failed: null })
})

test('a core without contract 7 answers closed', async () => {
  const old = loadCatalog({ loadNative: () => ({ ...loadNative(), catalogContracts: () => [1, 2, 3, 4, 5, 6] }) })
  assert.equal(old.a2aSupported, false)
  const snap = await old.snapshot('shared', NODES, 7, PARTS)
  assert.deepEqual(old.agentDecide(snap, ALICE, 'ws_ops', STATE), { ...CLOSED, reason: 'unsupported_core' })
  assert.equal(old.namespaceReadFor(snap, BOT_A, 'ws_ops', 'ns_runbooks').reason, 'unsupported_core')
})
