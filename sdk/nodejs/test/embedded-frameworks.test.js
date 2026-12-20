'use strict'
// The Node framework middleware's shared glue (embedded-frameworks.js) and the scenario harness (test/fw-harness.js,
// python/tests/data/fw_scenarios.json) — C3 R5, plan 2026-10-24 Task 3. Mirrors python/tests/test_embedded_frameworks.py.
//
// Pinned here: `toolKey` maps names only; refusal texts carry the code only; `ensureGoverned` refuses an unwrapped
// client / fetch and one governed by another runtime; `checkRequires` names the missing item; local mode hands the
// object back unchanged; `checkTool` never allows without a verdict; bindings enter the right scope; every scenario
// plays through the reference loop to its expectations (Anthropic and OpenAI chat); the G11 switches make them fail.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const util = require('node:util')
const fw = require('../embedded-frameworks')
const { RefusedError, okId, conversationValid } = require('../embedded')
const h = require('./fw-harness')
const { World, SCENARIOS, MARKERS, runReference, fwSwitches } = h

// the same vector as python/tests/test_embedded_run_binding.py (the harness world uses the golden vault key)
const CONVERSATION_VECTOR = 'fwe1849dab70e65b260410c6df342ff8'

async function withWorld(fn, opts) {
  const w = new World(null, opts)
  try { return await fn(w) } finally { await w.close() }
}

async function rejects(p) {
  try { await p } catch (e) { return e }
  assert.fail('did not reject')
}

// ---- toolKey ----

test('toolKey maps a tool and its server to the key the model sees', () => {
  const table = [
    ['search_docs', null, 'search_docs'], ['search_docs', '', 'search_docs'], ['read', 'files', 'mcp__files__read'],
    ['mcp__files__read', 'files', 'mcp__files__read'], ['mcp__files__read', null, 'mcp__files__read'],
    ['mcp__other__read', 'files', 'mcp__files__mcp__other__read'], ['Bash', null, 'Bash'], ['not a key!', null, 'not a key!'],
    ['read', 'my-server', 'mcp__my-server__read'],
  ]
  for (const [name, server, key] of table) assert.equal(fw.toolKey(name, server), key, `${name} ${server}`)
  assert.throws(() => fw.toolKey(null), TypeError)
  assert.throws(() => fw.toolKey('x', 3), TypeError)
})

test('an invalid key is withheld by the core, not passed', () => withWorld(async (w) => {
  const check = await fw.checkTool(w.rt, fw.toolKey('not a key!'))
  assert.deepEqual([check.allowed, check.code], [false, 'invalid_tool'])
}))

// ---- refusal texts ----

test('refusal texts carry only the code', () => {
  assert.equal(fw.refusalFor({ allowed: false, code: 'no_grant' }), 'AgentQila refused this tool call (no_grant).')
  assert.equal(fw.refusalFor(new RefusedError('policy_unavailable', 503, { error: { message: 'secret prompt text' } })), 'AgentQila refused this tool call (policy_unavailable).')
  assert.equal(fw.refusalFor('acting_required'), 'AgentQila refused this tool call (acting_required).')
  for (const odd of ['ccmarkerprompt <b>', 'x'.repeat(65), 'A', '', 'no grant']) assert.equal(fw.refusalFor(odd), 'AgentQila refused this tool call (refused).')
  assert.equal(fw.REFUSAL_TEXT.replace('{code}', 'x'), 'AgentQila refused this tool call (x).')
  assert.throws(() => fw.refusalFor(3), TypeError)
})

// ---- ensureGoverned, wrapClient ----

test("ensureGoverned accepts only this runtime's clients and fetches", () => withWorld(async (w) => {
  const governed = w.anthropic()
  assert.equal(fw.ensureGoverned(w.rt, governed), governed)
  fw.ensureGoverned(w.rt, w.openai())
  const f = w.rt.fetch('anthropic', { fetch: w.fetch })
  assert.equal(fw.ensureGoverned(w.rt, f), f)
  for (const bad of [w.anthropic({ wrap: false }), w.fetch, {}, null]) {
    const e = assert.throws(() => fw.ensureGoverned(w.rt, bad), (err) => err instanceof RefusedError && err.code === 'model_ungoverned' && err.status === 400)
    void e
  }
  const other = new World()
  try {
    assert.throws(() => fw.ensureGoverned(w.rt, other.anthropic()), (err) => err.code === 'model_ungoverned' && /another runtime/.test(err.body.error.message))
    assert.throws(() => fw.ensureGoverned(w.rt, other.rt.fetch('openai', { fetch: w.fetch })), (err) => err.code === 'model_ungoverned')
  } finally { await other.close() }
  assert.equal(w.rt.status().errors.model_ungoverned, 6)
  assert.equal(w.provider.requests.length, 0)
}))

test('wrapClient wraps and the switch turns it off', () => withWorld(async (w) => {
  const { governedBy } = require('../embedded')
  const c = fw.wrapClient(w.rt, w.anthropic({ wrap: false }), { requireActing: true })
  assert.equal(governedBy(c), w.rt)
  let bare
  await fwSwitches({ CC_FW_WRAP_MODELS: '0' }, async () => {
    bare = fw.wrapClient(w.rt, w.anthropic({ wrap: false }))
    assert.equal(governedBy(bare), null)
    assert.equal(fw.ensureGoverned(w.rt, bare), bare) // the per-call check is off with it
  })
  assert.throws(() => fw.ensureGoverned(w.rt, bare), RefusedError)
}))

test('switches are read only with the test flag', async () => {
  const saved = { ...process.env }
  try {
    process.env.CC_FW_TOOL_HOOKS = '0'
    process.env.CC_FW_WRAP_MODELS = '0'
    delete process.env.CC_FW_TEST_SWITCHES
    assert.ok(fw.toolHooksEnabled() && fw.wrapModelsEnabled())
    process.env.CC_FW_TEST_SWITCHES = 'yes'
    assert.ok(fw.toolHooksEnabled() && fw.wrapModelsEnabled())
    process.env.CC_FW_TEST_SWITCHES = '1'
    assert.ok(!fw.toolHooksEnabled() && !fw.wrapModelsEnabled())
  } finally {
    for (const k of ['CC_FW_TOOL_HOOKS', 'CC_FW_WRAP_MODELS', 'CC_FW_TEST_SWITCHES']) {
      if (saved[k] === undefined) delete process.env[k]; else process.env[k] = saved[k]
    }
  }
})

// ---- checkRequires, SUPPORTED ----

test('checkRequires names the missing item', () => {
  const mod = { Middleware: { prototype: { wrapToolCall() {} } }, createMiddleware() {} }
  const ok = ['node:path:join', 'fake:Middleware.prototype.wrapToolCall', ['a predicate', () => true], { label: 'obj form', check: () => 1 }]
  assert.deepEqual(fw.checkRequires('nothing', ok, { fake: mod }), {})
  const cases = [['fake:notThere', 'fake:notThere'], ['no-such-module-xyz:Thing', 'no-such-module-xyz:Thing'],
    ['fake:Middleware.prototype.noAttr', 'fake:Middleware.prototype.noAttr'], [['hook accepts wrapToolCall', () => false], 'hook accepts wrapToolCall'],
    [{ label: 'throws', check: () => { throw new Error('x') } }, 'throws']]
  for (const [item, label] of cases) {
    assert.throws(() => fw.checkRequires('ai-sdk', [...ok, item, 'node:path:resolve'], { fake: mod }), (e) => {
      assert.ok(e instanceof RefusedError)
      assert.deepEqual([e.code, e.status, e.missing, e.integration], ['unsupported_framework_version', 400, label, 'ai-sdk'])
      assert.ok(e.message.includes(label) && e.body.error.message.includes(label))
      return true
    })
  }
})

test('the supported window warns and still attaches', async () => {
  fw.SUPPORTED.probe = { '@anthropic-ai/sdk': { min: null, latest: '0.0.1' }, 'not-installed-pkg-xyz': { min: '1.0', latest: '2.0' } }
  const warned = []
  const onWarn = (w) => warned.push(w.message)
  process.on('warning', onWarn)
  try {
    const got = fw.checkRequires('probe', [])
    assert.ok(got['@anthropic-ai/sdk'] && got['not-installed-pkg-xyz'] === null)
    await new Promise((r) => setImmediate(r))
    assert.ok(warned.some((m) => m.includes('outside the tested window')), JSON.stringify(warned))
  } finally {
    process.off('warning', onWarn)
    delete fw.SUPPORTED.probe
  }
  for (const k of ['langchain-js', 'openai-agents-js', 'claude-agent-ts', 'ai-sdk']) assert.ok(fw.SUPPORTED[k])
  for (const pkgs of Object.values(fw.SUPPORTED)) for (const win of Object.values(pkgs)) assert.deepEqual(Object.keys(win).sort(), ['latest', 'min'])
})

// ---- local mode ----

test('local mode returns the object unchanged', () => {
  const agent = {}
  assert.equal(fw.localPassthrough(agent, 'governProbe'), agent)
  assert.equal(fw.localPassthrough(agent, 'governProbe'), agent)
})

// ---- runs, conversations, bindings ----

test('run ids are core ids', () => {
  const a = fw.newRunId()
  assert.ok(a !== fw.newRunId() && a.startsWith('fw_') && a.length === 35 && okId(a))
})

test("conversationFor is the core's keyed digest", () => withWorld(async (w) => {
  assert.equal(await fw.conversationFor(w.rt, 'langgraph', 't-1'), CONVERSATION_VECTOR)
  assert.notEqual(await fw.conversationFor(w.rt, 'strands', 't-1'), CONVERSATION_VECTOR)
  assert.ok(conversationValid(await fw.conversationFor(w.rt, 'langgraph', 'user@example.com')))
  for (const bad of ['', 'x'.repeat(1025)]) assert.ok((await rejects(fw.conversationFor(w.rt, 'langgraph', bad))) instanceof RangeError)
  assert.ok((await rejects(fw.conversationFor(w.rt, 'langgraph', null))) instanceof TypeError)
}))

test('binding validation; nothing secret is printed', () => withWorld(async (w) => {
  assert.throws(() => new fw.Binding({ userToken: 'not a token' }), TypeError)
  assert.throws(() => new fw.Binding({ conversation: 'a b' }), TypeError)
  assert.throws(() => new fw.Binding({ project: 3 }), TypeError)
  assert.throws(() => new fw.Binding({ contextSource: 'nope' }), TypeError)
  const b = new fw.Binding({ userToken: w.person, thread: 'user@example.com' })
  for (const shown of [util.inspect(b), JSON.stringify(b)]) assert.ok(!shown.includes(w.person) && !shown.includes('example'), shown)
  assert.ok(b.requiresPerson && new fw.Binding({ contextSource: () => null }).requiresPerson)
  assert.ok(!new fw.Binding({ project: 'prj_team', thread: 't' }).requiresPerson)
  assert.ok(Object.isFrozen(b))
}))

test('binding resolve lays the per-run context over', () => withWorld(async (w) => {
  const stat = new fw.Binding({ userToken: w.person, project: 'prj_team', conversation: 'conv_static', contextSource: (ctx) => ctx.cc })
  assert.equal(stat.resolve(null), stat)
  assert.equal(stat.resolve({ other: 1 }), stat)
  const perRun = stat.resolve({ cc: { project: 'prj_personal_fin', thread: 't-9' } })
  assert.deepEqual([perRun.userToken, perRun.project, perRun.thread, perRun.conversation], [w.person, 'prj_personal_fin', 't-9', null])
  const bo = w.cp.token('bo')
  assert.equal(stat.resolve({ cc: { userToken: bo } }).userToken, bo)
  assert.throws(() => stat.resolve({ cc: ['x'] }), TypeError)
}))

test('binding scope enters person, run and conversation', () => withWorld(async (w) => {
  const run = fw.newRunId()
  await new fw.Binding({ userToken: w.person, project: 'prj_team', thread: 't-1' }).scope(w.rt, 'langgraph', run, async () => {
    await w.rt.toolCall('search_docs')
    // the conversation reaches calls as X-CC-Conversation: the governed fetch adds it (seen in the forwarded headers)
    await w.anthropic().messages.create({ model: h.ANTH_MODEL, max_tokens: 5, messages: [{ role: 'user', content: 'x' }] })
  })
  const rec = w.records({ kind: 'tool_decision', direction: 'execute' })[0]
  assert.deepEqual([rec.run_id, rec.chain], [run, ['ana', 'fin']])
  const decision = w.records({ kind: 'decision' })[0]
  assert.equal(decision.run_id, run)
  assert.equal(w.ungoverned().length, 0)
  const seen = await new fw.Binding({ conversation: 'conv_explicit', thread: 't-1' }).scope(w.rt, 'langgraph', null, async () => {
    const call = await w.rt.begin('/v1/messages', { 'content-type': 'application/json' }, JSON.stringify({ model: h.ANTH_MODEL, max_tokens: 5, messages: [{ role: 'user', content: 'x' }] }))
    call.close()
    return 'ok'
  })
  assert.equal(seen, 'ok')
}))

test('a scope with no bundle leaves the refusal to the call', () => withWorld(async (w) => {
  w.cp.down = true
  const err = await new fw.Binding({ userToken: w.person, thread: 't-1' }).scope(w.rt, 'langgraph', 'run_down', async () =>
    rejects(w.anthropic().messages.create({ model: h.ANTH_MODEL, max_tokens: 5, messages: [{ role: 'user', content: 'x' }] })))
  const Anthropic = require('@anthropic-ai/sdk')
  assert.ok(err instanceof Anthropic.APIError && err instanceof RefusedError && err.code === 'policy_unavailable')
  assert.equal(w.provider.requests.length, 0)
}))

// ---- checkTool ----

test('checkTool allows, withholds and fails closed', () => withWorld(async (w) => {
  const ok = await fw.checkTool(w.rt, 'search_docs')
  assert.ok(ok.allowed && ok.text === null && ok.verdict.code === 'grant' && ok.error === null)
  const no = await fw.checkTool(w.rt, 'delete_repo')
  assert.ok(!no.allowed && no.text === 'AgentQila refused this tool call (no_grant).')
  const mcp = await fw.checkTool(w.rt, fw.toolKey('read', 'files'))
  assert.ok(mcp.allowed && mcp.code === 'grant')
  const person = await fw.checkTool(w.rt, 'search_docs', { requireActing: true })
  assert.deepEqual([person.allowed, person.code], [false, 'acting_required'])
  assert.ok(person.error instanceof RefusedError)
  w.dropBundles()
  w.cp.down = true
  const down = await fw.checkTool(w.rt, 'search_docs')
  assert.deepEqual([down.allowed, down.code, down.verdict], [false, 'policy_unavailable', null])
  assert.equal(down.text, 'AgentQila refused this tool call (policy_unavailable).')
  assert.deepEqual(w.executeRecords(), [['search_docs', 'allowed'], ['delete_repo', 'withheld'], ['mcp__files__read', 'allowed']])
}))

test('the tool hook switch', () => withWorld(async (w) => {
  await fwSwitches({ CC_FW_TOOL_HOOKS: '0' }, async () => {
    assert.deepEqual(await fw.checkTool(w.rt, 'delete_repo'), { allowed: true, code: 'switched_off', text: null, verdict: null, error: null })
  })
  assert.deepEqual(w.executeRecords(), [])
  assert.ok(!(await fw.checkTool(w.rt, 'delete_repo')).allowed)
}))

// ---- the harness ----

for (const name of Object.keys(SCENARIOS)) {
  for (const family of ['anthropic', 'openai']) {
    test(`scenario ${name} (${family}) plays to its expectations`, async () => {
      const sc = SCENARIOS[name]
      const w = new World(sc)
      try {
        const out = await runReference(w, sc, family)
        assert.deepEqual(await w.check(sc, { executed: w.executed, error: out.error, family }), [])
        assert.deepEqual(out.executed, w.executed)
      } finally { await w.close() }
    })
  }
}

test('the scripts are the shared ones, complete', () => {
  assert.deepEqual(Object.keys(SCENARIOS), [
    'plain', 'tool_allowed', 'tool_withheld_by_reply_gate', 'resume_after_revoke', 'direct_invocation', 'mcp_tool',
    'parallel_tools', 'stream', 'stream_moderation_block', 'refused_model_call', 'control_plane_down_expired',
    'placement_off', 'swap_to_ungoverned_model', 'lost_identity_thread', 'markers'])
  assert.deepEqual(Object.keys(MARKERS).sort(), ['prompt', 'thread', 'tool_args', 'tool_output'])
})

for (const family of ['anthropic', 'openai']) {
  test(`the provider renders JSON and SSE the SDK parses (${family})`, () => withWorld(async (w) => {
    w.provider.push({ text: 'a', tool_calls: [{ id: 'c1', name: 'search_docs', args: { q: 'x' } }] },
      { text: 'b', tool_calls: [{ id: 'c2', name: 'search_docs', args: { q: 'y' } }] })
    const tools = h.toolSpecs(['search_docs'], family)
    const whole = await h.modelCall(family, w.client(family), [{ role: 'user', content: 'hi' }], tools, false)
    const streamed = await h.modelCall(family, w.client(family), [{ role: 'user', content: 'hi' }], tools, true)
    for (const [reply, text, arg] of [[whole, 'a', 'x'], [streamed, 'b', 'y']]) {
      const [, calls, got] = h.assistantTurn(family, reply)
      assert.equal(got, text)
      assert.deepEqual(calls, [{ id: calls[0].id, name: 'search_docs', args: { q: arg } }])
    }
    assert.deepEqual(w.provider.requests.map((r) => [r.stream, r.family]), [[false, family], [true, family]])
    assert.ok(w.ungoverned().length === 0 && w.provider.requests.every((r) => r.requestId))
    await h.modelCall(family, w.client(family), [{ role: 'user', content: 'hi' }], [], false)
    assert.equal(w.provider.extra, 1)
  }))
}

test('ungoverned requests are caught', () => withWorld(async (w) => {
  const msg = [{ role: 'user', content: 'hi' }]
  await h.modelCall('anthropic', w.anthropic({ wrap: false }), msg, [], false)
  await h.modelCall('anthropic', w.anthropic(), msg, [], false)
  const f = w.rt.fetch('openai', { fetch: w.fetch }) // the governed fetch is matched too
  await h.modelCall('openai', new (require('openai'))({ apiKey: 'k', baseURL: h.OPENAI_URL, fetch: f, maxRetries: 0 }), msg, [], false)
  assert.deepEqual(w.provider.requests.map((r) => r.requestId === null), [true, false, false])
  assert.deepEqual(await w.check({ expect: {} }, { executed: [] }), ['ungoverned provider requests: 1'])
}))

test('revoke moves the epoch and the runtime refetches', () => withWorld(async (w) => {
  const asPerson = (fn) => w.rt.actingAs({ userToken: w.person }, fn)
  assert.ok((await asPerson(() => fw.checkTool(w.rt, 'search_docs'))).allowed)
  const fetched = w.cp.calls.get('/api/runtime/policy')
  await w.revoke('search_docs', 'mcp__files__read')
  assert.ok(w.cp.calls.get('/api/runtime/policy') > fetched && w.cp.authEpoch === 2)
  assert.equal((await asPerson(() => fw.checkTool(w.rt, 'search_docs'))).code, 'no_grant')
  assert.equal((await asPerson(() => fw.checkTool(w.rt, fw.toolKey('read', 'files')))).code, 'no_grant')
  assert.equal(w.cp.calls.get('/api/runtime/policy'), fetched + 1)
}))

test('the world runs as the app service principal and the person', async () => {
  await withWorld(async (w) => {
    await w.rt.toolCall('search_docs')
    await w.rt.actingAs({ userToken: w.person }, () => w.rt.toolCall('search_docs'))
    assert.equal(w.cp.calls.get('/oauth/token'), 1)
    assert.deepEqual(w.records({ kind: 'tool_decision' }).map((r) => r.chain), [['fin'], ['ana', 'fin']])
  })
  await withWorld(async (w) => {
    await w.rt.toolCall('search_docs')
    assert.equal(w.cp.calls.get('/oauth/token') || 0, 0)
  }, { credential: 'token' })
})

test('the marker scan has a positive control', () => withWorld(async (w) => {
  await w.rt.toolCall('search_docs')
  const hits = await w.markerHits({ key: 'search_docs', absent: MARKERS.prompt })
  assert.ok(hits.key > 0 && hits.absent === 0)
  assert.ok(w.uploaded().some((b) => b.records.some((r) => r.kind === 'tool_decision')))
}))

test('the lost-identity worker really has no person', () => withWorld(async (w) => {
  const worker = h.outsideWorker()
  await worker.ready
  const got = await w.rt.actingAs({ userToken: w.person }, async () => [
    await w.rt.toolCall('search_docs', { requireActing: true }).then(() => 'allowed', (e) => e.code),
    await worker.run(() => w.rt.toolCall('search_docs', { requireActing: true }).then(() => 'allowed', (e) => e.code)),
  ])
  assert.deepEqual(got, ['allowed', 'acting_required'])
}))

test('the honesty switches make the expectations fail', async () => {
  let sc = SCENARIOS.resume_after_revoke
  await fwSwitches({ CC_FW_TOOL_HOOKS: '0' }, async () => {
    const w = new World(sc)
    try {
      const out = await runReference(w, sc, 'anthropic')
      assert.ok((await w.check(sc, { executed: w.executed, error: out.error })).includes('search_docs executed'))
    } finally { await w.close() }
  })
  sc = SCENARIOS.tool_allowed
  await fwSwitches({ CC_FW_WRAP_MODELS: '0' }, async () => {
    const w = new World(sc)
    try {
      const out = await runReference(w, sc, 'openai')
      assert.ok((await w.check(sc, { executed: w.executed, error: out.error })).includes('ungoverned provider requests: 2'))
    } finally { await w.close() }
  })
})

test('no thread id or token reaches the control plane', async () => {
  const sc = SCENARIOS.markers
  const w = new World(sc)
  try {
    const out = await runReference(w, sc, 'openai')
    assert.equal(out.error, null)
    await w.flush()
    const blob = w.sentBytes().toString('utf8').split(`x-cc-user-token: ${w.person}`).join('')
    assert.ok(!blob.includes(w.person) && !blob.includes(MARKERS.thread))
  } finally { await w.close() }
})
