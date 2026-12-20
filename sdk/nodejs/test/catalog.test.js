'use strict'
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { loadCatalog, loadNative, CatalogUnavailable, CatalogError, UNSUPPORTED_CORE } = require('../catalog')

const NODES = [{ id: 'org_default', name: 'Acme' }, { id: 'cat_fin', parent: 'org_default', name: 'Finance' }, { id: 'ns_pay', parent: 'cat_fin', name: 'Payroll' }]
const facts = (hash, over = {}) => ({
  hash, workspace: 'ws_fin', expires_at: 2000, revoked: false, principal_status: 'active', workspace_status: 'active',
  memberships: [{ workspace: 'ws_fin', ws_role: 'user', via: null }], ...over,
})

test('exports_every_contract_3_op', () => {
  const n = loadNative()
  for (const f of ['catalogContracts', 'catalogHandle', 'tokenMint', 'tokenParse', 'tokenHash', 'tokenCheck']) assert.equal(typeof n[f], 'function', f)
  assert.equal(typeof n.CatalogSnapshot.build, 'function')
  for (const m of ['handle', 'version', 'mode']) assert.equal(typeof n.CatalogSnapshot.prototype[m], 'function', m)
  for (const m of ['blocked', 'fail']) assert.equal(typeof n.FailureLimiter.prototype[m], 'function', m)
  assert.equal(typeof n.ToolGate.fromVerdicts, 'function')
  for (const m of ['filterRequest', 'reply', 'event', 'finish']) assert.equal(typeof n.ToolGate.prototype[m], 'function', m)
  assert.ok(n.catalogContracts().includes(3))
  assert.deepEqual(Array.from(n.catalogContracts()), [1, 2, 3, 4, 5, 6, 7])
  // the rule engine is still in the same addon
  assert.equal(typeof n.NativeRuleEngine, 'function')
  const c = loadCatalog()
  assert.equal(c.supported, true)
  const r = c.handle({ v: 3, op: 'tool_filter', mode: 'shared', nodes: NODES, chain: [], workspace: 'ws_fin', tools: ['x'] })
  assert.equal(r.ok, true)
  assert.deepEqual(r.unregistered, ['x'])
})

test('snapshot_build_is_a_promise', async () => {
  const n = loadNative()
  const p = n.CatalogSnapshot.build('shared', JSON.stringify(NODES), 7)
  assert.ok(p instanceof Promise)
  const s = await p
  assert.equal(s.version(), 7)
  assert.equal(s.mode(), 'shared')
  await assert.rejects(n.CatalogSnapshot.build('shared', '[{"id": "x", "parent": "nope"}]', 1))
  await assert.rejects(n.CatalogSnapshot.build('shared', JSON.stringify(NODES), 1, '{}', '{"registry": [{"asset_id": "bad"}]}'))
  const c = loadCatalog()
  const snap = await c.snapshot('shared', NODES, 3, { workspaces: [], bindings: [], registry: [], unregistered: 'withhold' })
  assert.equal(snap.version, 3)
  assert.deepEqual(c.toolFilter(snap, [], 'ws_fin', ['x']).withheld.map((w) => w.reason), ['unregistered'])
  await assert.rejects(c.snapshot('shared', NODES, 1, { registry: [{ asset_id: 'bad' }] }), (e) => e instanceof CatalogError && e.code === 'invalid_registry')
  // the gate over a snapshot decides like tool_filter
  const g = c.toolGate(snap, [], 'ws_fin', 'anthropic_messages')
  assert.equal(g.filterRequest({ tools: [{ name: 'x' }] }).remove[0], 'tools')
  assert.equal(c.toolGate(snap, [{ nope: 1 }], 'ws_fin', 'anthropic_messages').error, 'invalid_chain')
  assert.equal(c.toolGate(snap, [], 'ws_fin', 'nope').filterRequest({}).refuse, 'gate_error')
})

test('token_mint_then_check_allows', () => {
  const c = loadCatalog()
  const m = c.tokenMint()
  assert.deepEqual(Object.keys(m).sort(), ['hash', 'prefix', 'token', 'token_id'])
  assert.equal(c.tokenHash(m.token), m.hash)
  assert.equal(c.tokenParse(m.token), m.token_id)
  assert.deepEqual(c.tokenCheck(m.token, facts(m.hash), 1000), { allowed: true, reason: 'allowed', token_id: m.token_id })
  assert.equal(c.tokenCheck(m.token, facts(m.hash, { revoked: true }), 1000).reason, 'token_revoked')
  assert.equal(c.tokenCheck(m.token, null, 1000).reason, 'invalid_credential')
  assert.equal(c.tokenCheck(m.token, { nope: 1 }, 1000).reason, 'invalid_request')
})

test('token_parse_never_echoes', () => {
  const n = loadNative()
  const c = loadCatalog()
  const secret = 'ccwt_not-a-token-SECRET'
  assert.equal(c.tokenParse(secret), null)
  assert.equal(n.tokenParse(secret), null)
  const out = n.tokenCheck(secret, null, 1)
  assert.ok(!out.includes('SECRET'), out)
  assert.equal(JSON.parse(out).reason, 'invalid_credential')
})

test('limiter_blocks_the_21st_failure', () => {
  const l = loadCatalog().failureLimiter()
  for (let i = 0; i < 20; i++) { assert.equal(l.blocked('1.2.3.4', 100), false, `failure ${i}`); l.fail('1.2.3.4', 100) }
  assert.equal(l.blocked('1.2.3.4', 100), false)
  l.fail('1.2.3.4', 100)
  assert.equal(l.blocked('1.2.3.4', 100), true)
  assert.equal(l.blocked('5.6.7.8', 100), false)
  assert.equal(l.blocked('1.2.3.4', 161), false)
})

test('a_core_without_contract_3_denies', async () => {
  const real = loadNative()
  const fake = { ...real, catalogContracts: () => [1, 2] }
  const c = loadCatalog({ loadNative: () => fake })
  assert.equal(c.supported, false)
  assert.equal(c.handle({ v: 3, op: 'tool_filter' }).error, UNSUPPORTED_CORE)
  assert.equal(c.tokenCheck('x', null, 1).reason, UNSUPPORTED_CORE)
  assert.throws(() => c.tokenMint(), (e) => e.code === UNSUPPORTED_CORE)
  assert.equal(c.failureLimiter().blocked('a', 1), true)
  await assert.rejects(c.snapshot('shared', NODES, 1, { registry: [] }), (e) => e.code === UNSUPPORTED_CORE)
  const snap = await loadCatalog().snapshot('shared', NODES, 1)
  assert.equal(c.toolFilter(snap, [], 'ws', ['a']).withheld[0].reason, UNSUPPORTED_CORE)
  const g = c.toolGate(snap, [], 'ws', 'openai_chat')
  assert.equal(g.filterRequest({ tools: [] }).refuse, 'gate_error')
  assert.equal(g.reply('{}').body, null)
  assert.equal(g.event('{}').action, 'drop')
  assert.throws(() => loadCatalog({ loadNative: () => { throw new Error('missing') } }), CatalogUnavailable)
})

test('a_panic_is_a_denial', () => {
  const n = loadNative()
  const g = n.ToolGate.fromVerdicts('anthropic_messages', JSON.stringify({ verdicts: { ok: { allowed: true } } }))
  assert.throws(() => g.armTestPanic('wrong'))
  g.armTestPanic('cc-catalog: panic on the next gate call (tests only)')
  assert.deepEqual(JSON.parse(g.filterRequest('{"tools": [{"name": "ok"}]}')), { ok: false, error: 'engine_error' })
  // poisoned: every later call is a denial too, never a pass
  assert.deepEqual(JSON.parse(g.reply('{"content": []}')), { ok: false, error: 'engine_error' })
  const c = loadCatalog()
  const w = c.toolGateFromVerdicts('anthropic_messages', { verdicts: { ok: { allowed: true } } })
  w._inner.armTestPanic('cc-catalog: panic on the next gate call (tests only)')
  const r = w.filterRequest({ tools: [{ name: 'ok' }] })
  assert.equal(r.refuse, 'gate_error')
  assert.equal(r.error, 'engine_error')
  assert.equal(w.event('{}').action, 'drop')
  assert.deepEqual(w.finish().withheld, [])
})

test('a_malformed_answer_is_the_fail_closed_answer', () => {
  const { ToolGate } = require('../catalog')
  const gate = (answers) => new ToolGate({
    filterRequest: () => JSON.stringify(answers.filterRequest),
    reply: () => JSON.stringify(answers.reply),
    event: () => JSON.stringify(answers.event),
    finish: () => JSON.stringify(answers.finish),
  })
  const g = gate({
    filterRequest: { ok: true, changed: true },
    reply: { ok: true, changed: true, body: null, withheld: [] },
    event: { ok: true, action: 'forward', events: [], withheld: [] },
    finish: { withheld: [] },
  })
  const f = g.filterRequest({})
  assert.equal(f.ok, false); assert.equal(f.refuse, 'gate_error'); assert.equal(f.error, 'unreadable_answer')
  const r = g.reply('{}')
  assert.deepEqual([r.ok, r.changed, r.body], [false, true, null])
  assert.equal(g.event('{}').action, 'drop')
  assert.equal(g.finish().ok, false)
  // a failed core reply also says changed: true, never "unchanged, forward yours"
  const e = gate({ reply: { ok: false, error: 'gate_error', changed: false, body: null, withheld: [] } }).reply('{}')
  assert.deepEqual([e.ok, e.changed, e.body, e.error], [false, true, null, 'gate_error'])
  // a well-formed answer passes through
  const ok = gate({ reply: { ok: true, changed: false, body: null, withheld: [] } }).reply('{}')
  assert.deepEqual([ok.ok, ok.changed], [true, false])
  // toolFilter never throws on a bad snapshot or keys
  const c = loadCatalog()
  assert.equal(c.toolFilter(null, [], 'ws', ['a']).withheld[0].reason, 'engine_error')
  assert.deepEqual(c.toolFilter(null, [], 'ws', null).withheld, [])
})

test('server_filter_decides_whole_servers_and_skipped_is_rusts', async () => {
  const c = loadCatalog()
  const registry = [
    { asset_id: 'asset_01', kind: 'mcp_server', name: 'github', namespace: 'ns_pay' },
    { asset_id: 'asset_02', kind: 'mcp_server', name: 'My Server', namespace: 'ns_pay' },
  ]
  const snap = await c.snapshot('shared', NODES, 3, { workspaces: [], bindings: [], registry, unregistered: 'allow' })
  assert.deepEqual(c.skipped(snap), ['asset_02'])
  const f = c.serverFilter(snap, [], 'ws_fin', ['github'])
  assert.deepEqual([f.allowed, f.withheld.map((w) => w.key)], [[], ['github']])
  assert.equal(c.serverFilter(null, [], 'ws', ['github']).withheld[0].reason, 'engine_error')
  assert.throws(() => c.skipped(null), (e) => e instanceof CatalogError && e.code === 'engine_error')
  assert.equal(typeof loadNative().CatalogSnapshot.prototype.skipped, 'function')
})

test('projects_enter_decide_and_list', async () => {
  const c = loadCatalog()
  const alice = { sub: 'alice', role: 'operator', kind: 'user', groups: [], grants: [{ scope: 'org_default', privilege: 'content' }], memberships: [{ workspace: 'ws_fin', ws_role: 'user', via: null }] }
  const parts = {
    workspaces: [{ id: 'ws_fin', name: 'Finance', status: 'active' }],
    bindings: [{ workspace: 'ws_fin', catalog: 'cat_fin', access: 'read_write' }],
    projects: [{ id: 'prj_close', workspace: 'ws_fin', name: 'Month close', kind: 'team', members: ['alice'], catalogs: ['cat_fin'] }],
  }
  const snap = await c.snapshot('shared', NODES, 1, parts)
  assert.equal(c.prjEnter(snap, [alice], 'prj_close').reason, 'project_member')
  assert.equal(c.prjDecide(snap, [alice], 'prj_close', 'ns_pay', 'read').allowed, true)
  assert.deepEqual(c.projectsOf(snap, alice).map((p) => p.id), ['prj_close'])
  assert.equal(c.prjEnter(snap, [alice], 'prj_nope').allowed, false)
  await assert.rejects(c.snapshot('shared', NODES, 1, { ...parts, projects: [{ id: 'prj_x', workspace: 'ws_none', name: 'x', kind: 'team' }] }), (e) => e.code === 'invalid_projects')
  const bare = await c.snapshot('shared', NODES, 1, { workspaces: parts.workspaces, bindings: parts.bindings })
  assert.equal(c.prjEnter(bare, [alice], 'prj_close').reason, 'unknown_project')
})

test('asset_wrappers_decide_and_fail_closed', async () => {
  const c = loadCatalog()
  assert.equal(c.assetsSupported, true)
  const a1 = 'asset_00000000000000a1'
  const a2 = 'asset_00000000000000a2'
  const who = { sub: 'ana', kind: 'user', role: 'operator', groups: [], grants: [{ scope: a1, privilege: 'read', via: null }], memberships: [{ workspace: 'ws_fin', ws_role: 'user', via: null }] }
  const snap = await c.snapshot('shared', NODES, 1, {
    workspaces: [{ id: 'ws_fin', name: 'Finance', status: 'active' }], bindings: [{ workspace: 'ws_fin', catalog: 'cat_fin', access: 'read_write' }],
    assets: [{ id: a1, namespace: 'ns_pay' }, { id: a2, namespace: 'ns_pay' }],
  })
  const ok = c.assetDecide(snap, who, 'ws_fin', a1, 'read')
  assert.equal(ok.allowed, true)
  assert.equal(ok.reason, 'grant')
  assert.equal(c.assetDecide(snap, who, 'ws_fin', a2, 'read').allowed, false)
  assert.deepEqual(c.assetsVisible(snap, who, 'ws_fin', 'ns_pay', 'read'), { all: false, assets: [a1] })
  assert.equal(c.assetDecide(null, who, 'ws_fin', a1, 'read').allowed, false)
  assert.equal(c.assetsVisible(null, who, 'ws_fin', 'ns_pay', 'read').error, 'engine_error')
  await assert.rejects(c.snapshot('shared', NODES, 1, { assets: [{ id: 'asset_A1', namespace: 'ns_pay' }] }), (e) => e.code === 'invalid_assets')
  const old = loadCatalog({ loadNative: () => ({ ...loadNative(), catalogContracts: () => [1, 2, 3, 4] }) })
  assert.equal(old.assetsSupported, false)
  assert.equal(old.assetDecide(snap, who, 'ws_fin', a1, 'read').reason, UNSUPPORTED_CORE)
  await assert.rejects(old.snapshot('shared', NODES, 1, { assets: [] }), (e) => e.code === UNSUPPORTED_CORE)
})

test('tool_filter_and_gate_agree_on_an_asset_grant', async () => {
  const c = loadCatalog()
  const a1 = 'asset_00000000000000b1'
  const a2 = 'asset_00000000000000b2'
  const who = { sub: 'ana', kind: 'user', role: 'operator', groups: [], grants: [{ scope: a1, privilege: 'read', via: null }], memberships: [{ workspace: 'ws_fin', ws_role: 'user', via: null }] }
  const parts = {
    workspaces: [{ id: 'ws_fin', name: 'Finance', status: 'active' }], bindings: [{ workspace: 'ws_fin', catalog: 'cat_fin', access: 'read_write' }],
    registry: [{ asset_id: a1, kind: 'tool', name: 'lookup', namespace: 'ns_pay' }, { asset_id: a2, kind: 'tool', name: 'wire', namespace: 'ns_pay' }],
    unregistered: 'withhold', assets: [{ id: a1, namespace: 'ns_pay' }, { id: a2, namespace: 'ns_pay' }],
  }
  const snap = await c.snapshot('shared', NODES, 1, parts)
  const f = c.toolFilter(snap, [who], 'ws_fin', ['lookup', 'wire'])
  assert.deepEqual(f.allowed, ['lookup'])
  assert.deepEqual(f.withheld.map((w) => w.key), ['wire'])
  const g = c.toolGate(snap, [who], 'ws_fin', 'anthropic_messages')
  assert.deepEqual(g.filterRequest({ tools: [{ name: 'lookup' }, { name: 'wire' }] }).report.withheld.map((w) => w.key), ['wire'])
  // a core without contract 5 withholds everything (no stale contract 3 verdict)
  const old = loadCatalog({ loadNative: () => ({ ...loadNative(), catalogContracts: () => [1, 2, 3, 4] }) })
  const o = old.toolFilter(snap, [who], 'ws_fin', ['lookup'])
  assert.deepEqual(o.allowed, [])
  assert.equal(o.withheld[0].reason, UNSUPPORTED_CORE)
})
