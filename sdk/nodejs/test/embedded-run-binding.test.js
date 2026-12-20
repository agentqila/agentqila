'use strict'
// The Node embedded runtime's middleware primitives (C3 R5, Task 2): the run / conversation binding of `actingAs`,
// `Runtime.toolCall`, `requireActing` on wrapped clients and `Runtime.fetch(family)`. Mirrors
// python/tests/test_embedded_run_binding.py.
//
// Security properties pinned here (each refusal is also "0 provider requests"):
//  - the inner `actingAs` scope wins field by field, and a user token and its id never mix;
//  - a client that requires a person refuses `acting_required` (403) when no user token is in scope, in a callback
//    scheduled outside the scope too, before any bundle is fetched;
//  - `toolCall` is the core's verdict from the bundle held now, fails closed (RefusedError) when it cannot be had, and
//    its record is content-free;
//  - `rt.fetch(family)` decides exactly as a wrapped SDK client does, and a refusal THROWS (never a Response);
//  - the conversation id is keyed by a key derived from the vault key (never the vault key itself), and equals
//    Python's.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const crypto = require('node:crypto')
const fs = require('node:fs')
const path = require('node:path')
const Anthropic = require('@anthropic-ai/sdk')
const OpenAI = require('openai')
const { FakeControlPlane, GOLDENS } = require('./fake-control-plane')
const { FakeProvider, golden } = require('./fake-provider')
const { Runtime, RefusedError, okId, conversationValid } = require('../embedded')

const WORLD = JSON.parse(fs.readFileSync(path.join(GOLDENS, 'world.json'), 'utf8'))
const ENV = { CC_VAULT_KEY: WORLD.config.vault_key, CC_MODERATION_LEXICON: path.join(GOLDENS, WORLD.config.lexicon) }
const ANTH_URL = 'https://api.anthropic.test'
const OPENAI_URL = 'https://api.openai.test/v1'
const PROXY_URL = 'https://cc-proxy.example.test'
// Independent of the crate (computed with the Python `blake3` package; the same constant is asserted in
// python/tests/test_embedded_run_binding.py): fw + BLAKE3-keyed(derive_key("context-compiler conversation-id v1",
// vault key), "langgraph\0t-1")
const CONVERSATION_VECTOR = 'fwe1849dab70e65b260410c6df342ff8'
const PATH = '/v1/messages'
const HEADERS = { 'content-type': 'application/json' }
const BODY = JSON.stringify({ model: 'claude-sonnet-4-5', max_tokens: 10, messages: [{ role: 'user', content: 'hello there' }] })
const REPLY = {
  id: 'msg_1', type: 'message', role: 'assistant', model: 'claude-sonnet-4-5', content: [{ type: 'text', text: 'hi' }],
  stop_reason: 'end_turn', usage: { input_tokens: 50, output_tokens: 20 },
}

const toolDigest = (ws, name) => crypto.createHash('sha256').update(Buffer.concat([Buffer.from('cc-embed/tool/v1\0'), Buffer.from(ws), Buffer.from('\0'), Buffer.from(name)])).digest('hex').slice(0, 32)

/** Ana's bundle (chain [ana, fin]) withholds `search_docs`; the runtime's own bundle grants it. */
class PersonCP extends FakeControlPlane {
  policy(caller) {
    const base = this.bundleBody
    if (caller.person === 'ana') {
      this.bundleBody = {
        ...base,
        tools: { in_force: true, policy: 'allow', servers: {}, whole: {}, exact: { [toolDigest('ws_fin', 'search_docs')]: { reason: 'no_grant', chain_failed: 0 } } },
      }
    }
    try { return super.policy(caller) } finally { this.bundleBody = base }
  }
}

function world(opts = {}) {
  const cp = new PersonCP()
  cp.bundleBody = { workspace_name: 'Finance', proxy_urls: [PROXY_URL] }
  const rt = new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, background: false, environ: ENV, ...opts })
  return { cp, rt }
}

const anth = (prov, kw = {}) => new Anthropic({ apiKey: 'sk-ant-test', baseURL: ANTH_URL, fetch: prov.fetch, maxRetries: 0, ...kw })
const send = (client) => client.messages.create({ model: 'claude-sonnet-4-5', max_tokens: 5, messages: [{ role: 'user', content: 'hi' }] })
const policyCalls = (cp) => cp.calls.get('/api/runtime/policy') || 0
const decisions = (rt) => rt._telemetry.filter(([, r]) => r.kind === 'decision').map(([, r]) => r.summary)
const toolRecords = (rt) => rt._telemetry.filter(([, r]) => r.kind === 'tool_decision')

async function oneCall(rt, body = BODY) {
  const call = await rt.begin(PATH, HEADERS, body)
  const out = call.reply(200, JSON.stringify(REPLY))
  assert.ok(out.ok && out.refuse == null, JSON.stringify(out))
  call.close()
}

async function rejects(p) {
  try { await p } catch (e) { return e }
  assert.fail('did not reject')
}

// ---- actingAs: nesting and validation ----

test('the inner scope wins field by field; a token and its id are never mixed', async () => {
  const { cp, rt } = world()
  const ana = cp.token('ana')
  const bo = cp.token('bo')
  await rt.actingAs({ userToken: ana, project: 'prj_a', run: 'run_1', conversation: 'conv_1' }, async () => {
    await rt.toolCall('search_docs')
    await rt.actingAs({ run: 'run_2' }, () => rt.toolCall('delete_repo')) // keeps ana, replaces the run
    await rt.actingAs({ userToken: bo, conversation: 'conv_2' }, () => rt.toolCall('read', { server: 'files' })) // bo and bo's id, ana's run
  })
  const recs = toolRecords(rt)
  assert.deepEqual(recs.map(([g, r]) => [g.userToken, r.key, r.run_id]), [
    [ana, 'search_docs', 'run_1'], [ana, 'delete_repo', 'run_2'], [bo, 'mcp__files__read', 'run_1'],
  ])
  // each person's own bundle was fetched: ana's tokens id (not bo's) was never sent with bo's token
  const users = cp.log.filter((l) => l.path === '/api/runtime/policy' && l.headers['x-cc-user-token']).map((l) => l.headers['x-cc-user-token'])
  assert.deepEqual([...new Set(users)].sort(), [ana, bo].sort())
  await rt.close()
})

test('bad run and conversation ids are TypeErrors; the edges are accepted', async () => {
  const { rt } = world()
  for (const kw of [{ run: '' }, { run: 'a b' }, { run: 'x'.repeat(129) }, { run: 7 }, { run: 'a/b' }, { run: 'é' },
    { conversation: '' }, { conversation: 'c'.repeat(65) }, { conversation: 'a b' }, { conversation: 7 }, { conversation: 'a\n' }]) {
    assert.throws(() => rt.actingAs(kw, () => 1), TypeError, JSON.stringify(kw))
  }
  assert.equal(rt.actingAs({ run: 'r'.repeat(128), conversation: 'c'.repeat(64) }, () => 'ok'), 'ok')
  assert.ok(okId('A-z_0.9:x') && !okId('a b') && !okId('') && okId('x'.repeat(128)) && !okId('x'.repeat(129)))
  assert.ok(conversationValid('x'.repeat(64)) && !conversationValid('x'.repeat(65)) && !conversationValid('a\n'))
  await rt.close()
})

test('the glue id checks agree with the core', async () => {
  const { rt } = world()
  await oneCall(rt)
  const held = await rt._bundle({ userToken: null })
  const edge = ['', 'a', 'A-z_0.9:x', 'a b', 'a/b', 'é', 'a\n', 'x'.repeat(63), 'x'.repeat(64), 'x'.repeat(65), 'x'.repeat(128), 'x'.repeat(129), 'ünï', 'a\u0000b', 'a@b', '-', '..', '::']
  for (const s of edge) {
    const c = held.runtime.call('req_1', 1.0, s)
    const out0 = c.pre(PATH, [], BODY)
    assert.equal(Boolean(out0.ok && out0.action === 'forward'), okId(s), JSON.stringify(s))
    const n = held.runtime.call('req_2', 1.0)
    const out = n.pre(PATH, s ? [['X-CC-Conversation', s]] : [], BODY)
    const coreOk = Boolean(out.ok && out.action === 'forward')
    // (the core trims header values as HTTP does, so a trailing newline is invisible to it; the glue is stricter there)
    assert.equal(coreOk, conversationValid(s.trim()) || s.trim() === '', JSON.stringify(s))
    if (conversationValid(s)) assert.ok(coreOk, JSON.stringify(s))
    n.close()
  }
  await rt.close()
})

// ---- the run binding ----

const guardTwoTurns = (cp) => {
  const rule = { id: 'second_turn', on: 'before_request', scope: 'session', when: { all: [{ metric: 'session.turns', op: '>=', value: 2 }] }, then: [{ action: 'block' }] }
  cp.bundleBody.guard = { rules: JSON.stringify([rule]), fail: 'open' }
}
const attempt = async (rt, scope) => {
  try { await rt.actingAs(scope, () => oneCall(rt)) } catch (e) { return e }
  return null
}

test('one run spans calls and two runs do not', async () => {
  const { cp, rt } = world()
  guardTwoTurns(cp)
  assert.equal(await attempt(rt, { run: 'run_a' }), null)
  const blocked = await attempt(rt, { run: 'run_a' }) // the second call of one run is that run's turn 2
  assert.ok(blocked instanceof RefusedError && blocked.status === 400 && blocked.component === 'runaway_guard', String(blocked))
  assert.equal(await attempt(rt, { run: 'run_b' }), null)
  assert.equal(await attempt(rt, { run: 'run_c' }), null)
  assert.equal(await attempt(rt, {}), null) // no run bound: each call is its own run, as before
  assert.equal(await attempt(rt, {}), null)
  const runs = new Set(rt._telemetry.filter(([, r]) => r.kind === 'decision').map(([, r]) => r.run_id))
  for (const r of ['run_a', 'run_b', 'run_c']) assert.ok(runs.has(r), r)
  await rt.close()
})

test('a runs turn count survives bundle refreshes and is shared by principals', async () => {
  const { cp, rt } = world()
  guardTwoTurns(cp)
  assert.equal(await attempt(rt, { run: 'run_r' }), null)
  rt._held.clear() // every bundle (and its core runtime) is replaced
  cp.policyVersion += 1
  const blocked = await attempt(rt, { run: 'run_r' })
  assert.ok(blocked instanceof RefusedError && blocked.component === 'runaway_guard', String(blocked))
  assert.equal(await attempt(rt, { run: 'run_s' }), null)
  const ana = cp.token('ana')
  const bo = cp.token('bo')
  assert.equal(await attempt(rt, { run: 'run_p', userToken: ana }), null)
  const second = await attempt(rt, { run: 'run_p', userToken: bo })
  assert.ok(second instanceof RefusedError && second.component === 'runaway_guard', String(second))
  assert.ok(await attempt(rt, { run: 'run_p' }))
  assert.equal(await attempt(rt, { run: 'run_q', userToken: bo }), null)
  await rt.close()
})

test('unbound calls never fill the turn book; an older runtime keeps counting among hundreds', async () => {
  const { cp, rt } = world()
  guardTwoTurns(cp)
  rt._turns = rt._core.newTurns(4)
  for (let i = 0; i < 25; i++) assert.equal(await attempt(rt, {}), null)
  assert.equal(await attempt(rt, { run: 'run_a' }), null)
  const blocked = await attempt(rt, { run: 'run_a' })
  assert.ok(blocked instanceof RefusedError && blocked.component === 'runaway_guard', String(blocked))
  for (let i = 0; i < 3; i++) assert.equal(await attempt(rt, { run: `run_f${i}` }), null)
  const full = await attempt(rt, { run: 'run_new' })
  assert.ok(full instanceof RefusedError && full.component === 'runaway_guard', String(full))
  assert.equal(await attempt(rt, {}), null)
  await rt.close()

  const a = world()
  guardTwoTurns(a.cp)
  assert.equal(await attempt(a.rt, { run: 'run_old' }), null)
  const others = []
  for (let i = 0; i < 300; i++) {
    const o = new Runtime({ url: a.cp.url, credential: a.cp.token(), workspace: 'ws_fin', transport: a.cp.transport, background: false, environ: ENV })
    await o.toolCall('search_docs')
    others.push(o)
  }
  a.rt._held.clear()
  const again = await attempt(a.rt, { run: 'run_old' })
  assert.ok(again instanceof RefusedError && again.component === 'runaway_guard', String(again))
  await Promise.all(others.map((o) => o.close()))
  await a.rt.close()
})

test('conversation header rules', async () => {
  const { rt } = world()
  await rt.actingAs({ conversation: 'conv-1' }, async () => {
    await oneCall(rt)
    // an application header equal to the scope's is kept
    const call = await rt.begin(PATH, { 'x-cc-conversation': 'conv-1', ...HEADERS }, BODY)
    call.close()
    // a different application header is never overridden: the core refuses invalid_conversation
    const e = await rejects(rt.begin(PATH, { 'x-cc-conversation': 'other', ...HEADERS }, BODY))
    assert.ok(e instanceof RefusedError && e.code === 'invalid_conversation' && e.status === 400, String(e))
  })
  await oneCall(rt)
  const call = await rt.begin(PATH, { 'x-cc-conversation': 'app-conv', ...HEADERS }, BODY)
  call.close()
  await rt.close()
})

// ---- toolCall ----

test('toolCall on the warm path makes no requests; the record is content-free', async () => {
  const { cp, rt } = world()
  await oneCall(rt)
  const before = cp.requests()
  const ok = await rt.toolCall('search_docs')
  const no = await rt.toolCall('delete_repo')
  const mcp = await rt.toolCall('read', { server: 'files' })
  assert.equal(cp.requests(), before)
  assert.deepEqual([ok.allowed, ok.code, ok.outcome], [true, 'grant', 'allowed'])
  assert.deepEqual([no.allowed, no.code, no.outcome], [false, 'no_grant', 'withheld'])
  assert.deepEqual([mcp.allowed, mcp.code], [true, 'unregistered'])
  const recs = toolRecords(rt).map(([, r]) => r)
  assert.deepEqual(recs.map((r) => [r.key, r.outcome, r.direction]), [['search_docs', 'allowed', 'execute'], ['delete_repo', 'withheld', 'execute'], ['mcp__files__read', 'allowed', 'execute']])
  const allowedKeys = new Set(['kind', 'request_id', 'key', 'outcome', 'reason', 'direction', 'policy_version', 'run_id', 'ts', 'chain', 'asset_id', 'chain_failed'])
  for (const k of Object.keys(recs[0])) assert.ok(allowedKeys.has(k), k)
  assert.deepEqual(recs.map((r) => r.request_id), [ok.requestId, no.requestId, mcp.requestId])
  await rt.close()
})

test('a cold toolCall fetches the bundle once; invalid keys are withheld; non-strings are TypeErrors', async () => {
  const { cp, rt } = world()
  assert.equal(policyCalls(cp), 0)
  assert.equal((await rt.toolCall('search_docs')).allowed, true)
  assert.equal((await rt.toolCall('search_docs')).allowed, true)
  assert.equal(policyCalls(cp), 1)
  const bad = await rt.toolCall('not a valid key!')
  assert.deepEqual([bad.allowed, bad.code], [false, 'invalid_tool'])
  await assert.rejects(rt.toolCall(null), TypeError)
  await assert.rejects(rt.toolCall('x', { server: 3 }), TypeError)
  await rt.close()
})

test('toolCall under actingAs uses that persons bundle', async () => {
  const { cp, rt } = world()
  const ana = cp.token('ana')
  const bob = cp.token('bob')
  assert.equal((await rt.toolCall('search_docs')).allowed, true) // the runtime's own principal
  const v = await rt.actingAs({ userToken: ana }, () => rt.toolCall('search_docs'))
  assert.deepEqual([v.allowed, v.code], [false, 'no_grant'])
  assert.equal((await rt.actingAs({ userToken: bob }, () => rt.toolCall('search_docs'))).allowed, true)
  assert.deepEqual(new Set(toolRecords(rt).map(([g]) => g.userToken)), new Set([null, ana, bob]))
  assert.equal(policyCalls(cp), 3)
  await rt.close()
})

test('toolCall can require a person', async () => {
  const { cp, rt } = world()
  let e = await rejects(rt.toolCall('search_docs', { requireActing: true }))
  assert.ok(e instanceof RefusedError && e.code === 'acting_required' && e.status === 403, String(e))
  assert.equal(policyCalls(cp), 0)
  assert.equal(rt._telemetry.length, 0)
  e = await rejects(rt.actingAs({ run: 'run_1' }, () => rt.toolCall('search_docs', { requireActing: true }))) // a run is not a person
  assert.equal(e.code, 'acting_required')
  const outside = await new Promise((resolve) => setImmediate(() => rt.toolCall('search_docs', { requireActing: true }).then(() => resolve('allowed'), (err) => resolve(err.code))))
  assert.equal(outside, 'acting_required')
  const v = await rt.actingAs({ userToken: cp.token('bob') }, () => rt.toolCall('search_docs', { requireActing: true }))
  assert.equal(v.allowed, true)
  await rt.close()
})

test('toolCall fails closed when no verdict can be had', async () => {
  const { cp, rt } = world()
  cp.down = true
  let e = await rejects(rt.toolCall('search_docs'))
  assert.ok(e instanceof RefusedError && e.code === 'policy_unavailable', String(e))
  cp.down = false
  cp.placement = 'proxy_only'
  e = await rejects(rt.toolCall('search_docs'))
  assert.ok(e instanceof RefusedError && e.code === 'embedded_not_permitted', String(e))
  cp.placement = 'proxy_or_embedded'
  cp.signSeed = 'AQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyA=' // signed by a key nobody published
  e = await rejects(rt.toolCall('search_docs'))
  assert.ok(e instanceof RefusedError && e.code === 'invalid_bundle', String(e))
  assert.equal(toolRecords(rt).length, 0)
  cp.signSeed = null
  assert.equal((await rt.toolCall('search_docs')).allowed, true) // and it recovers
  await rt.close()
  e = await rejects(rt.toolCall('search_docs'))
  assert.ok(e instanceof RefusedError && e.code === 'policy_unavailable', String(e))
})

test('tool records upload through the existing uploader', async () => {
  const { cp, rt } = world()
  await rt.actingAs({ run: 'run_up' }, async () => {
    await rt.toolCall('search_docs')
    await rt.toolCall('delete_repo')
  })
  await rt.close()
  const got = cp.records.filter((r) => r.kind === 'tool_decision')
  assert.deepEqual(got.map((r) => [r.key, r.outcome]).sort(), [['delete_repo', 'withheld'], ['search_docs', 'allowed']])
  const sent = cp.batches.flatMap((b) => b.records).filter((r) => r.kind === 'tool_decision')
  assert.equal(sent.length, 2)
  assert.ok(sent.every((r) => r.direction === 'execute' && r.run_id === 'run_up'))
})

// ---- requireActing ----

test('a client requiring a person refuses without one before anything else', async () => {
  const { cp, rt } = world()
  const prov = new FakeProvider()
  const client = rt.wrap(anth(prov), { requireActing: true })
  const fetched = policyCalls(cp)
  for (let i = 0; i < 2; i++) {
    const e = await rejects(send(client))
    assert.ok(e instanceof RefusedError && e instanceof Anthropic.PermissionDeniedError, String(e))
    assert.deepEqual([e.code, e.status], ['acting_required', 403])
    assert.equal(e.body.error.type, 'permission_error')
  }
  assert.equal(prov.requests.length, 0)
  assert.equal(policyCalls(cp), fetched)
  assert.equal(rt.status().errors.acting_required, 2)
  await rt.close()
})

test('a person in scope is let through; a project or run alone is not a person', async () => {
  const { cp, rt } = world()
  const prov = new FakeProvider()
  prov.reply = { status: 200, body: REPLY }
  const client = rt.wrap(anth(prov), { requireActing: true })
  await rt.actingAs({ userToken: cp.token('ana') }, async () => {
    assert.equal((await send(client)).id, 'msg_1')
    await rt.actingAs({ project: null }, async () => { assert.equal((await send(client)).id, 'msg_1') })
  })
  assert.equal(prov.requests.length, 2)
  const e = await rejects(rt.actingAs({ project: 'prj_team', run: 'run_1' }, () => send(client)))
  assert.equal(e.code, 'acting_required')
  assert.equal(prov.requests.length, 2)
  await rt.close()
})

test('openai clients refuse in the openai shape; streams refuse too', async () => {
  const { cp, rt } = world()
  const prov = new FakeProvider()
  const oai = rt.wrap(new OpenAI({ apiKey: 'sk-test', baseURL: OPENAI_URL, fetch: prov.fetch, maxRetries: 0 }), { requireActing: true })
  let e = await rejects(oai.chat.completions.create({ model: 'gpt-4o-mini', messages: [{ role: 'user', content: 'hi' }] }))
  assert.ok(e instanceof RefusedError && e instanceof OpenAI.PermissionDeniedError && e.code === 'acting_required', String(e))
  assert.equal(e.body.error.code, 'acting_required')
  const g = golden('c02')
  const sprov = new FakeProvider()
  sprov.reply = g.provider_reply
  const client = rt.wrap(anth(sprov), { requireActing: true })
  e = await rejects(client.messages.create({ model: 'claude-sonnet-4-5', max_tokens: 5, stream: true, messages: [{ role: 'user', content: 'hi' }] }))
  assert.ok(e instanceof RefusedError && e.code === 'acting_required', String(e))
  const frames = []
  await rt.actingAs({ userToken: cp.token('ana') }, async () => {
    const stream = await client.messages.create({ model: 'claude-sonnet-4-5', max_tokens: 5, stream: true, messages: [{ role: 'user', content: 'hi' }] })
    for await (const ev of stream) frames.push(ev.type)
  })
  assert.ok(frames.length > 0)
  assert.equal(prov.requests.length + sprov.requests.length, 1)
  await rt.close()
})

test('a callback scheduled outside the scope has no person', async () => {
  const { cp, rt } = world()
  const prov = new FakeProvider()
  prov.reply = { status: 200, body: REPLY }
  const client = rt.wrap(anth(prov), { requireActing: true })
  const attemptSend = () => send(client).then(() => 'sent', (e) => e.code)
  // scheduled outside the scope (the application's own timer / emitter / queue), run while a scope is active elsewhere
  const outside = []
  const scheduled = new Promise((resolve) => setImmediate(() => { attemptSend().then((r) => { outside.push(r); resolve() }) }))
  const inside = await rt.actingAs({ userToken: cp.token('ana') }, async () => {
    const own = await attemptSend() // control: this task has the person
    const child = await new Promise((resolve) => setImmediate(() => attemptSend().then(resolve))) // scheduled inside: inherits it
    return [own, child]
  })
  await scheduled
  assert.deepEqual(inside, ['sent', 'sent'])
  assert.deepEqual(outside, ['acting_required'])
  // an AsyncLocalStorage-free resource (a Worker thread cannot share the runtime at all): a nextTick scheduled outside too
  const tickResult = await new Promise((resolve) => process.nextTick(() => attemptSend().then(resolve)))
  assert.equal(tickResult, 'acting_required')
  assert.equal(prov.requests.length, 2) // exactly the sends that had the person
  await rt.close()
})

test('requireActing is kept by derived clients and cannot be cleared', async () => {
  const { rt } = world()
  const prov = new FakeProvider()
  const client = rt.wrap(anth(prov), { requireActing: true })
  const derived = client.withOptions({ maxRetries: 0 })
  assert.equal((await rejects(send(derived))).code, 'acting_required')
  rt.wrap(client)
  rt.wrap(client, { requireActing: false })
  assert.equal((await rejects(send(client))).code, 'acting_required')
  assert.equal(prov.requests.length, 0)
  const plain = rt.wrap(anth(prov))
  prov.reply = { status: 200, body: REPLY }
  assert.equal((await send(plain)).id, 'msg_1')
  rt.wrap(plain, { requireActing: true }) // may be gained
  assert.equal((await rejects(send(plain))).code, 'acting_required')
  assert.equal(prov.requests.length, 1)
  await rt.close()
})

test('without requireActing nothing changes', async () => {
  const { cp, rt } = world()
  const prov = new FakeProvider()
  prov.reply = { status: 200, body: REPLY }
  const client = rt.wrap(anth(prov))
  assert.equal((await send(client)).id, 'msg_1')
  assert.equal((await rt.actingAs({ userToken: cp.token('ana') }, () => send(client))).id, 'msg_1')
  await rt.close()
})

// ---- rt.fetch(family) ----

const rawAnthropic = (g) => ['https://api.anthropic.test/v1/messages', {
  method: 'POST', body: JSON.stringify(g.request),
  headers: { 'content-type': 'application/json', 'x-api-key': 'sk-ant-test', 'anthropic-version': '2023-06-01', ...Object.fromEntries(g.headers || []) },
}]
const rawOpenai = (g) => [`${OPENAI_URL}/chat/completions`, {
  method: 'POST', body: JSON.stringify(g.request),
  headers: { 'content-type': 'application/json', authorization: 'Bearer sk-test', ...Object.fromEntries(g.headers || []) },
}]

for (const [gid, family] of [['c01', 'anthropic'], ['c03', 'anthropic'], ['c13', 'anthropic'], ['e02', 'anthropic'], ['c07', 'openai'], ['c14', 'openai']]) {
  test(`rt.fetch decides exactly as a wrapped SDK client (golden ${gid}); a refusal is a Response`, async () => {
    const a = world()
    const b = world()
    const g = golden(gid)
    const sdkProv = new FakeProvider()
    const fetchProv = new FakeProvider()
    sdkProv.reply = g.provider_reply
    fetchProv.reply = g.provider_reply
    const isAnth = family === 'anthropic'
    const client = isAnth ? a.rt.wrap(anth(sdkProv)) : a.rt.wrap(new OpenAI({ apiKey: 'sk-test', baseURL: OPENAI_URL, fetch: sdkProv.fetch, maxRetries: 0 }))
    const opts = g.headers && g.headers.length ? { headers: Object.fromEntries(g.headers) } : undefined
    let sdkErr = null
    try {
      await (isAnth ? client.messages.create({ ...g.request }, opts) : client.chat.completions.create({ ...g.request }, opts))
    } catch (e) { sdkErr = e }
    const fetchGoverned = b.rt.fetch(family, { fetch: fetchProv.fetch })
    const [url, init] = isAnth ? rawAnthropic(g) : rawOpenai(g)
    const resp = await fetchGoverned(url, init) // a refusal is a Response, never a throw (FM21)
    assert.deepEqual(decisions(a.rt), decisions(b.rt))
    assert.ok(decisions(b.rt).length > 0)
    assert.deepEqual(sdkProv.requests.map((r) => r.body), fetchProv.requests.map((r) => r.body))
    if (sdkErr) {
      assert.equal(fetchProv.requests.length, 0)
      assert.equal(resp.headers.get('x-should-retry'), 'false')
      assert.equal(resp.status, sdkErr.status) // (these refusals are 4xx: kept)
      assert.deepEqual(await resp.json(), sdkErr.body)
      assert.deepEqual(sdkErr.body, g.expect.client_reply.body)
    } else {
      assert.equal(resp.status, g.expect.client_reply.status)
      assert.deepEqual(await resp.json(), g.expect.client_reply.body)
    }
    await a.rt.close()
    await b.rt.close()
  })
}

test('rt.fetch streams, refuses a proxy target, an unknown path and an outage with a non-retryable Response, and checks its arguments', async () => {
  const { cp, rt } = world()
  const g = golden('c02')
  const prov = new FakeProvider()
  prov.reply = g.provider_reply
  const f = rt.fetch('anthropic', { fetch: prov.fetch })
  const [url, init] = rawAnthropic(g)
  const resp = await f(url, init)
  const text = await resp.text()
  assert.ok(text.includes('message_start'))
  let r = await f(`${PROXY_URL}/v1/messages`, { method: 'POST', body: BODY, headers: HEADERS })
  assert.equal(r.status, 400)
  assert.match((await r.json()).error.message, /embedded_behind_proxy/)
  r = await f(`${ANTH_URL}/v1/unknown`, { method: 'POST', body: BODY, headers: HEADERS })
  assert.ok(r.status >= 400 && r.headers.get('x-should-retry') === 'false')
  cp.down = true
  rt._held.clear()
  r = await f(`${ANTH_URL}/v1/messages`, { method: 'POST', body: BODY, headers: HEADERS })
  // 503 would be retried by clients: it is answered 403 with the real status named
  assert.deepEqual([r.status, r.headers.get('x-cc-refused-status'), r.headers.get('x-should-retry')], [403, '503', 'false'])
  assert.equal(prov.requests.length, 1)
  assert.throws(() => rt.fetch('bedrock'), TypeError)
  await rt.close()
})

test('rt.fetch with requireActing refuses acting_required (403 Response) without a person and fetches nothing', async () => {
  const { cp, rt } = world()
  const prov = new FakeProvider()
  prov.reply = { status: 200, body: REPLY }
  const f = rt.fetch('anthropic', { fetch: prov.fetch, requireActing: true })
  const refused = await f(`${ANTH_URL}/v1/messages`, { method: 'POST', body: BODY, headers: HEADERS })
  assert.deepEqual([refused.status, (await refused.json()).error.message.includes('acting_required')], [403, true])
  assert.equal(prov.requests.length, 0)
  assert.equal(policyCalls(cp), 0)
  const ok = await rt.actingAs({ userToken: cp.token('ana') }, () => f(`${ANTH_URL}/v1/messages`, { method: 'POST', body: BODY, headers: HEADERS }))
  assert.equal(ok.status, 200)
  const outside = await new Promise((resolve) => setImmediate(() => f(`${ANTH_URL}/v1/messages`, { method: 'POST', body: BODY, headers: HEADERS }).then((x) => resolve(x.status))))
  assert.equal(outside, 403)
  assert.equal(prov.requests.length, 1)
  await rt.close()
})

// ---- exactly one attempt per SDK (FM21) ----

test('official SDKs given rt.fetch make exactly one attempt for every kind of refusal, with default retries', async () => {
  for (const [name, mk] of [
    ['anthropic', (f) => new Anthropic({ apiKey: 'k', baseURL: ANTH_URL, fetch: f })], // default maxRetries (2)
    ['openai', (f) => new OpenAI({ apiKey: 'k', baseURL: OPENAI_URL, fetch: f })], // default maxRetries (2)
  ]) {
    const { cp, rt } = world()
    const prov = new FakeProvider()
    let attempts = 0
    const counted = (f) => (...a) => { attempts += 1; return f(...a) }
    const call = (client) => (name === 'anthropic'
      ? client.messages.create({ model: 'claude-sonnet-4-5', max_tokens: 5, messages: [{ role: 'user', content: 'hi' }] })
      : client.chat.completions.create({ model: 'gpt-4o-mini', messages: [{ role: 'user', content: 'hi' }] }))
    // 1) acting_required (403)  2) the outage (a 503 inside, answered 403)
    const client = mk(counted(rt.fetch(name, { fetch: prov.fetch, requireActing: true })))
    let e = await rejects(call(client))
    assert.equal(attempts, 1, `${name} acting_required attempts`)
    assert.equal(e.status, 403)
    assert.match(JSON.stringify(e.error || e.body || {}), /acting_required/)
    attempts = 0
    cp.down = true
    const person = cp.token('ana')
    e = await rejects(rt.actingAs({ userToken: person }, () => call(client)))
    assert.equal(attempts, 1, `${name} outage attempts`)
    assert.equal(e.status, 403)
    assert.equal(prov.requests.length, 0)
    await rt.close()
  }
})

// ---- the conversation id's key ----

test('the conversation id is keyed by a key derived from the vault key, equal to Python', async () => {
  const { rt } = world()
  await oneCall(rt)
  const held = await rt._bundle({ userToken: null })
  const got = held.runtime.conversationId('langgraph', 't-1')
  assert.equal(got, CONVERSATION_VECTOR)
  assert.match(got, /^fw[0-9a-f]{30}$/)
  assert.equal(held.runtime.conversationId('langgraph', ''), null)
  assert.equal(held.runtime.conversationId('Lang', 't'), null)
  await rt.close()
})
