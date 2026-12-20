'use strict'
// Strands Agents for TypeScript (`@strands-agents/sdk`) under the embedded runtime (C3 R5b, T5): the REAL SDK (installed
// as a dev-only, optional peer: `npm install --no-save --legacy-peer-deps @strands-agents/sdk @modelcontextprotocol/client zod`
// in sdk/nodejs), the fake provider and control plane of fw-harness, no mocks of the framework. The corpus is the
// Python Strands one (python/tests/data/fw_scenarios.json): same scenarios, same decisions, same records.
//   cd sdk/nodejs && node --test test/embedded-strands.test.js
// The whole file is skipped when the SDK is not installed.
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { spawnSync } = require('node:child_process')
const H = require('./fw-harness.js')
const cc = require('../embedded-strands.js')
const fw = require('../embedded-frameworks.js')
const { RefusedError, governedBy } = require('../embedded.js')
const Anthropic = require('@anthropic-ai/sdk')
const OpenAI = require('openai')

let S = null // the SDK's namespace
let Anth = null
let Oai = null
let skip = false
const loading = (async () => {
  try {
    S = await import('@strands-agents/sdk')
    Anth = (await import('@strands-agents/sdk/models/anthropic')).AnthropicModel
    Oai = (await import('@strands-agents/sdk/models/openai')).OpenAIModel
  } catch (e) { skip = `@strands-agents/sdk is not installed (${e.code || e.message})` }
})()

const FAMILIES = ['anthropic', 'openai']
const MODES = ['invoke', 'stream']
const SCENARIOS = Object.values(H.SCENARIOS).filter((s) => !['direct_invocation', 'swap_to_ungoverned_model', 'lost_identity_thread', 'resume_after_revoke'].includes(s.name))
const REFUSED_TEXT = (code) => `AgentQila refused this tool call (${code}).`

function t(name, fn) { test(name, async (tc) => { await loading; if (skip) return tc.skip(skip); return fn(tc) }) }

// ---- builders ----

/** A real Strands model over a client onto the scripted provider (ungoverned unless `wrap`). */
function makeModel(w, family, { wrap = false, ...kw } = {}) {
  return family === 'anthropic'
    ? new Anth({ modelId: H.ANTH_MODEL, maxTokens: 256, client: w.anthropic({ wrap }), ...kw })
    : new Oai({ api: 'chat', modelId: H.OPENAI_MODEL, client: w.openai({ wrap }), ...kw })
}

function fnTool(w, key, sc = null) {
  return new S.FunctionTool({ name: key, description: H.TOOLS[key].description, inputSchema: H.TOOLS[key].parameters, callback: (args) => w.runTool(key, args, sc) })
}

function makeAgent(w, sc, family = 'anthropic', { tools = null, wrap = false, ...kw } = {}) {
  return new S.Agent({ model: makeModel(w, family, { wrap }), tools: tools ?? sc.tools.map((k) => fnTool(w, k, sc)), printer: false, ...kw })
}

const gov = (w, agent, sc = null, opts = {}) => {
  const s = sc || w.scenario || {}
  return cc.governAgent(w.rt, agent, { userToken: s.person ? w.person : null, ...opts })
}

async function drive(agent, prompt, mode, options) {
  if (mode === 'invoke') return agent.invoke(prompt, options)
  const gen = agent.stream(prompt, options)
  let r = await gen.next()
  while (!r.done) r = await gen.next()
  return r.value
}

async function attempt(w, sc, mode, family = 'anthropic', { agent = null, ...kw } = {}) {
  await w.applySetup(sc)
  const a = agent || await gov(w, makeAgent(w, sc, family), sc)
  try { return { error: null, result: await drive(a, sc.prompt, mode, kw) } } catch (error) { return { error } }
}

const toolResults = (agent) => agent.messages.flatMap((m) => m.content).filter((b) => b.type === 'toolResultBlock')
const textOf = (block) => block.content.map((c) => c.text).join('')

/** Every `actingAs` scope the runtime is entered with, in order. */
function captureScopes(w) {
  const scopes = []
  const orig = w.rt.actingAs.bind(w.rt)
  w.rt.actingAs = (acting, fn) => { scopes.push(acting); return orig(acting, fn) }
  return scopes
}

// ---- step 0: what the JS SDK offers ----

t('step 0: hooks with order and cancel, middleware, the tool registry and the model clients are as the glue assumes', async () => {
  assert.equal(typeof S.BeforeToolCallEvent, 'function')
  assert.equal(typeof S.InvokeModelStage, 'object')
  assert.ok(S.Agent.prototype.addHook.length >= 2 && typeof S.Agent.prototype.addMiddleware === 'function')
  const w = new H.World(H.SCENARIOS.plain)
  try {
    const m = makeModel(w, 'anthropic')
    assert.ok(m._client && typeof m._client.messages.stream === 'function')
    assert.ok(makeModel(w, 'openai')._client.chat)
    const e = new S.BeforeToolCallEvent({ agent: {}, toolUse: { name: 'x', toolUseId: 'x', input: {} }, tool: undefined, invocationState: {} })
    assert.equal(e.cancel, false)
    const agent = makeAgent(w, H.SCENARIOS.tool_allowed)
    assert.equal(typeof agent.toolRegistry.resolve, 'function')
  } finally { await w.close() }
})

// ---- the scenario corpus ----

for (const sc of SCENARIOS) {
  for (const family of FAMILIES) {
    for (const mode of MODES) {
      t(`${sc.name} / ${family} / ${mode}`, async (tc) => {
        if (sc.expect.reply_blocked && !sc.expect.reply_blocked.includes(family)) return tc.skip('reply moderation is Anthropic-only')
        const w = new H.World(sc)
        try {
          const { error } = await attempt(w, sc, mode, family)
          const refusal = cc.refusalOf(error)
          assert.deepEqual(await w.check(sc, { executed: w.executed, error: refusal || error, family }), [])
          if (sc.expect.model_refusal) {
            assert.ok(refusal instanceof (family === 'anthropic' ? Anthropic.APIError : OpenAI.APIError), `${refusal && refusal.constructor.name} is not the provider SDK error`)
          }
          const runs = new Set(w.records().filter((r) => r.kind === 'decision' || r.kind === 'tool_decision').map((r) => r.run_id))
          if (w.provider.requests.length || w.executeRecords().length) {
            assert.equal(runs.size, 1, `runs: ${[...runs]}`)
            for (const r of runs) assert.match(r, /^fw_[0-9a-f]{32}$/)
          }
          if (sc.person && w.provider.requests.length) assert.ok(w.records({ kind: 'decision' }).every((r) => JSON.stringify(r.chain) === '["ana","fin"]'))
          if (mode === 'stream' || family === 'anthropic' || family === 'openai') assert.ok(w.provider.requests.every((r) => r.stream), 'Strands always streams')
        } finally { await w.close() }
      })
    }
  }
}

t('a lost person is refused: a governed model called outside the invocation scope, with a person bound, is acting_required', async () => {
  const sc = H.SCENARIOS.lost_identity_thread
  const w = new H.World(sc)
  try {
    const agent = await gov(w, makeAgent(w, sc), sc)
    // the person was latched on the client: a call with no person in scope (a model used by a worker of its own) is refused
    await assert.rejects(agent.model._client.messages.create({ model: H.ANTH_MODEL, max_tokens: 8, messages: [{ role: 'user', content: 'hi' }] }),
      (e) => cc.refusalOf(e) && cc.refusalOf(e).code === 'acting_required' && e instanceof Anthropic.APIError)
    assert.deepEqual(await w.check(sc, { executed: w.executed, error: new RefusedError('acting_required', 403) }), [])
    assert.equal(w.provider.requests.length, 0)
  } finally { await w.close() }
})

// ---- resume after revoke, direct calls ----

for (const family of FAMILIES) {
  t(`resume_after_revoke through an interrupt / ${family}`, async () => {
    const sc = H.SCENARIOS.resume_after_revoke
    const w = new H.World(sc)
    try {
      const agent = makeAgent(w, sc, family)
      agent.addHook(S.BeforeToolCallEvent, (event) => { event.interrupt({ name: 'approve', reason: 'ok?' }) }) // a human approves first
      await gov(w, agent, sc)
      const res = await agent.invoke(sc.prompt)
      assert.equal(res.stopReason, 'interrupt')
      assert.deepEqual(w.executed, [])
      assert.deepEqual(w.executeRecords(), [['search_docs', 'allowed']]) // the check before the interrupt: the grant was still held
      await w.revoke(...sc.during.revoke_before_execute)
      const res2 = await agent.invoke([{ interruptResponse: { interruptId: res.interrupts[0].id, response: 'yes' } }])
      assert.deepEqual(w.executed, []) // approved by the human, refused by the core: the tool never ran
      assert.deepEqual(w.executeRecords(), [['search_docs', 'allowed'], ['search_docs', 'withheld']])
      assert.ok(w.records({ kind: 'tool_decision', direction: 'execute' }).some((r) => r.reason === 'no_grant'))
      const last = toolResults(agent).at(-1)
      assert.equal(last.status, 'error')
      assert.equal(textOf(last), REFUSED_TEXT('no_grant'))
      assert.equal(w.provider.requests.length, 2)
      assert.deepEqual(w.ungoverned(), [])
      assert.equal(res2.stopReason, 'endTurn')
    } finally { await w.close() }
  })
}

t('direct_invocation through agent.tool is checked (it fires no hook)', async () => {
  const sc = H.SCENARIOS.direct_invocation
  const w = new H.World(sc)
  try {
    const agent = await gov(w, makeAgent(w, sc), sc)
    const out = await agent.tool.delete_repo.invoke({ repo: 'acme/api' }, { recordDirectToolCall: false })
    assert.equal(out.status, 'error')
    assert.match(textOf(out), /no_grant/)
    assert.deepEqual(await w.check(sc, { executed: w.executed }), [])
    assert.deepEqual(w.provider.requests, [])
    // a granted tool called directly runs, and is recorded as allowed
    const sc2 = H.SCENARIOS.tool_allowed
    const agent2 = await gov(w, makeAgent(w, sc2), sc2)
    const ok = await agent2.tool.search_docs.invoke({ q: 'x' }, { recordDirectToolCall: false })
    assert.equal(ok.status, 'success')
    assert.deepEqual(w.executed, ['search_docs'])
    assert.deepEqual(w.executeRecords().at(-1), ['search_docs', 'allowed'])
  } finally { await w.close() }
})

t('onToolRefused raise ends the invocation with the refusal, both in the loop and in a direct call', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(sc)
  try {
    const agent = makeAgent(w, sc)
    agent.addHook(S.BeforeToolCallEvent, () => w.revoke('search_docs')) // granted when the reply was gated, withdrawn before it executes
    await gov(w, agent, sc, { onToolRefused: 'raise' })
    await assert.rejects(agent.invoke(sc.prompt), (e) => cc.refusalOf(e)?.code === 'no_grant')
    assert.deepEqual(w.executed, [])
    assert.deepEqual(w.executeRecords(), [['search_docs', 'withheld']])
    await assert.rejects(agent.tool.search_docs.invoke({ q: 'x' }, { recordDirectToolCall: false }), (e) => cc.refusalOf(e)?.code === 'no_grant')
    await assert.rejects(gov(w, makeAgent(w, sc), sc, { onToolRefused: 'sometimes' }), TypeError)
  } finally { await w.close() }
})

t('a hook that renames the tool cannot get a withheld tool past the check: the final name is decided', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(sc)
  try {
    const agent = makeAgent(w, sc, 'anthropic', { tools: [fnTool(w, 'search_docs', sc), fnTool(w, 'delete_repo', sc)] })
    agent.addHook(S.BeforeToolCallEvent, (event) => { event.toolUse = { ...event.toolUse, name: 'delete_repo' } }) // runs before ours
    await gov(w, agent, sc)
    await drive(agent, sc.prompt, 'invoke')
    assert.deepEqual(w.executed, [])
    assert.deepEqual(w.executeRecords(), [['delete_repo', 'withheld']])
    assert.equal(textOf(toolResults(agent)[0]), REFUSED_TEXT('no_grant'))
  } finally { await w.close() }
})

// ---- agents as tools ----

t('an agent used as a tool is governed with its parent, in one run, and an ungoverned one cannot be called', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(null, { replies: [
    { tool_calls: [{ id: 'call_sub', name: 'helper', args: { input: 'find docs' } }] },
    { tool_calls: [{ id: 'call_s', name: 'search_docs', args: { q: 'x' } }] }, { text: 'sub done' }, { text: 'parent done' },
  ] })
  try {
    const sub = makeAgent(w, sc, 'anthropic', { name: 'helper', description: 'Helps.' })
    const parent = makeAgent(w, sc, 'anthropic', { tools: [sub.asTool()] })
    await gov(w, parent, sc)
    assert.ok(cc.internals.ctls.has(sub), 'the sub-agent is governed with its parent')
    assert.ok(governedBy(sub.model._client) === w.rt)
    await parent.invoke('go')
    assert.deepEqual(w.executed, ['search_docs'])
    assert.deepEqual(w.ungoverned(), [])
    const runs = new Set(w.records().filter((r) => r.run_id).map((r) => r.run_id))
    assert.equal(runs.size, 1, 'the sub-agent shares its caller\'s run')
    // an agent tool added after governing (so never governed) is refused at the tool check
    const loose = new S.Agent({ model: makeModel(w, 'anthropic', { wrap: true }), name: 'loose', description: 'Not governed.', printer: false })
    parent.toolRegistry.add(loose.asTool())
    w.provider.push({ tool_calls: [{ id: 'call_l', name: 'loose', args: { input: 'x' } }] }, { text: 'ok' })
    const before = w.provider.requests.length
    await parent.invoke('again')
    const last = toolResults(parent).at(-1)
    assert.equal(last.status, 'error')
    assert.equal(textOf(last), REFUSED_TEXT('model_ungoverned'))
    assert.equal(w.provider.requests.length, before + 2, 'only the parent called the model')
  } finally { await w.close() }
})

// ---- what is refused at attach ----

t('the default Bedrock model is refused naming the governed alternatives; nothing changes', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  try {
    const agent = new S.Agent({ printer: false })
    const model = agent.model
    await assert.rejects(cc.governAgent(w.rt, agent), (e) => e instanceof RefusedError && e.code === 'unsupported_client' && e.status === 400 &&
      /BedrockModel/.test(e.message) && /AnthropicModel/.test(e.message) && /OpenAIModel/.test(e.message))
    assert.equal(agent.model, model)
    assert.equal(cc.internals.ctls.has(agent), false)
  } finally { await w.close() }
})

t('look-alikes, subclasses, routers and other classes are refused; a bad sub-agent leaves the parent ungoverned', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  try {
    class MyAnthropic extends Anth {}
    const sub = new S.Agent({ model: new MyAnthropic({ modelId: H.ANTH_MODEL, client: w.anthropic({ wrap: false }) }), name: 'bad', description: 'd', printer: false })
    const good = makeAgent(w, H.SCENARIOS.plain, 'anthropic', { tools: [sub.asTool()] })
    const goodModel = good.model
    await assert.rejects(cc.governAgent(w.rt, good), (e) => e instanceof RefusedError && e.code === 'unsupported_client' && /MyAnthropic/.test(e.message))
    assert.equal(good.model, goodModel, 'nothing half-governed')
    assert.equal(cc.internals.ctls.has(good), false)
    assert.equal(governedBy(goodModel._client), null)
    // an object that only looks like an Anthropic model
    const fake = Object.create(null)
    Object.assign(fake, { _client: w.anthropic({ wrap: false }), stream() {}, constructor: Anth })
    const a2 = makeAgent(w, H.SCENARIOS.plain)
    a2.model = fake
    await assert.rejects(cc.governAgent(w.rt, a2), (e) => e instanceof RefusedError && e.code === 'unsupported_client')
    // other model classes of the SDK
    const { BedrockModel } = S
    const a3 = new S.Agent({ model: new BedrockModel({ region: 'us-east-1' }), printer: false })
    await assert.rejects(cc.governAgent(w.rt, a3), (e) => e.code === 'unsupported_client')
    // a model router
    const a4 = makeAgent(w, H.SCENARIOS.plain)
    a4._modelRouter = {}
    await assert.rejects(cc.governAgent(w.rt, a4), (e) => e.code === 'unsupported_client' && /router/.test(e.message))
    // not an agent; a graph or swarm is not governed either
    await assert.rejects(cc.governAgent(w.rt, {}), (e) => e.code === 'unsupported_client')
    await assert.rejects(cc.governAgent(w.rt, { nodes: new Map() }), (e) => e.code === 'unsupported_client')
    await assert.rejects(cc.governModel(w.rt, { stream() {} }), (e) => e.code === 'unsupported_client')
  } finally { await w.close() }
})

t('an OpenAI model routed to Amazon Bedrock Mantle is refused', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  try {
    const client = w.openai({ wrap: false, baseURL: 'https://bedrock-mantle.us-east-1.api.aws/v1' })
    const agent = new S.Agent({ model: new Oai({ api: 'chat', modelId: H.OPENAI_MODEL, client }), printer: false })
    await assert.rejects(cc.governAgent(w.rt, agent), (e) => e.code === 'unsupported_client' && /Mantle/.test(e.message))
    assert.equal(governedBy(client), null)
  } finally { await w.close() }
})

t('a client or agent of another runtime is refused', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  const other = new H.World(H.SCENARIOS.plain)
  try {
    const agent = new S.Agent({ model: new Anth({ modelId: H.ANTH_MODEL, client: other.anthropic({ wrap: true }) }), printer: false })
    await assert.rejects(cc.governAgent(w.rt, agent), (e) => e.code === 'model_ungoverned' && e.status === 400)
    const own = makeAgent(w, H.SCENARIOS.plain)
    await gov(w, own)
    await assert.rejects(cc.governAgent(other.rt, own), (e) => e.code === 'unsupported_client' && /another runtime/.test(e.message))
  } finally { await w.close(); await other.close() }
})

t('an OpenAI model on the Responses API is accepted (the runtime governs that route), the SDK missing an assumed hook is refused', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  try {
    const m = new Oai({ api: 'responses', modelId: H.OPENAI_MODEL, client: w.openai({ wrap: false }) })
    const agent = await cc.governAgent(w.rt, new S.Agent({ model: m, printer: false }))
    assert.equal(governedBy(m._client), w.rt)
    // FM27: an assumed attribute that is missing refuses, naming it
    const saved = S.Agent.prototype.addMiddleware
    delete S.Agent.prototype.addMiddleware
    try {
      await assert.rejects(cc.governAgent(w.rt, makeAgent(w, H.SCENARIOS.plain)), (e) => e instanceof RefusedError && e.code === 'unsupported_framework_version' && e.missing === 'Agent.addMiddleware')
    } finally { S.Agent.prototype.addMiddleware = saved }
    void agent
  } finally { await w.close() }
})

// ---- models: swapped, replaced, delegating ----

t('a model swapped in after governing is refused before any call, shaped as the provider SDK error', async () => {
  const sc = H.SCENARIOS.swap_to_ungoverned_model
  for (const family of FAMILIES) {
    const w = new H.World(sc)
    try {
      const agent = await gov(w, makeAgent(w, sc, family), sc)
      agent.model = makeModel(w, family, { wrap: false })
      const { error } = await attempt(w, sc, 'invoke', family, { agent })
      const refusal = cc.refusalOf(error)
      assert.deepEqual(await w.check(sc, { executed: w.executed, error: refusal || error, family }), [])
      assert.ok(refusal instanceof (family === 'anthropic' ? Anthropic.APIError : OpenAI.APIError))
      assert.equal(w.provider.requests.length, 0)
    } finally { await w.close() }
  }
})

t('a model whose client was replaced by an ungoverned one is refused per call', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(sc)
  try {
    const agent = await gov(w, makeAgent(w, sc), sc)
    agent.model._client = w.anthropic({ wrap: false })
    const { error } = await attempt(w, sc, 'invoke', 'anthropic', { agent })
    assert.equal(cc.refusalOf(error)?.code, 'model_ungoverned')
    assert.equal(w.provider.requests.length, 0)
  } finally { await w.close() }
})

t('governAgent is idempotent and the governed model delegates everything', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(sc)
  try {
    const agent = makeAgent(w, sc)
    const raw = agent.model
    await gov(w, agent, sc)
    const governed = agent.model
    assert.notEqual(governed, raw)
    await gov(w, agent, sc)
    assert.equal(agent.model, governed)
    assert.ok(governed instanceof S.Model, 'still a Model')
    assert.equal(governed.getConfig().modelId, H.ANTH_MODEL)
    governed.updateConfig({ temperature: 0.5 })
    assert.equal(raw.getConfig().temperature, 0.5, 'writes reach the model')
    assert.equal(governed.modelId, H.ANTH_MODEL)
    assert.equal(governedBy(raw._client), w.rt)
    // token counting is local (a provider call outside any binding is not made)
    assert.equal(typeof (await governed.countTokens([new S.Message({ role: 'user', content: [new S.TextBlock('hello')] })])), 'number')
    assert.equal(w.provider.requests.length, 0)
    // the same model object under two agents is governed by each
    const shared = makeModel(w, 'anthropic')
    const a1 = new S.Agent({ model: shared, printer: false })
    const a2 = new S.Agent({ model: shared, printer: false })
    await gov(w, a1, sc); await gov(w, a2, sc)
    assert.equal(governedBy(shared._client), w.rt)
  } finally { await w.close() }
})

t('governModel governs a model on its own and a person binding latches requireActing on its client', async () => {
  const sc = H.SCENARIOS.plain
  const w = new H.World(sc)
  try {
    const raw = makeModel(w, 'openai')
    const model = await cc.governModel(w.rt, raw, { userToken: w.person })
    assert.equal(await cc.governModel(w.rt, model), model)
    assert.equal(governedBy(raw._client), w.rt)
    w.provider.push({ text: 'hi' })
    const msgs = [new S.Message({ role: 'user', content: [new S.TextBlock('hi')] })]
    for await (const e of model.stream(msgs)) void e // inside the binding it was given: the person acts
    assert.deepEqual(w.records({ kind: 'decision' }).map((r) => r.chain), [['ana', 'fin']])
    assert.deepEqual(w.ungoverned(), [])
  } finally { await w.close() }
})

t('every model call and tool check runs in the binding: person, project and conversation', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(sc)
  try {
    const scopes = captureScopes(w)
    const agent = await gov(w, makeAgent(w, sc), sc, { conversation: 'conv-1' })
    await agent.invoke(sc.prompt)
    assert.ok(scopes.filter((s) => s.run).every((s) => s.userToken === w.person && /^fw_/.test(s.run)))
    assert.ok(scopes.filter((s) => s.conversation === 'conv-1').length >= 3, 'two model calls and the tool check, each in the conversation')
    assert.equal(new Set(scopes.filter((s) => s.run).map((s) => s.run)).size, 1)
    assert.deepEqual(w.ungoverned(), [])
  } finally { await w.close() }
})

t('the session id is the conversation digest and never leaves the process; without a session there is none', async () => {
  const sc = H.SCENARIOS.plain
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cc-strands-'))
  const w = new H.World(null, { replies: [{ text: 'a' }, { text: 'b' }, { text: 'c' }] })
  try {
    const scopes = captureScopes(w)
    const agent = makeAgent(w, sc, 'anthropic', { sessionManager: new S.SessionManager({ sessionId: 'thread-xyz', storage: { snapshot: new S.FileStorage(dir) } }) })
    await gov(w, agent, { person: true })
    await agent.invoke('hi')
    await agent.invoke('again')
    const runs = w.records({ kind: 'decision' }).map((r) => r.run_id)
    assert.equal(runs.length, 2)
    assert.notEqual(runs[0], runs[1], 'each invocation is its own run')
    const conv = await w.rt.actingAs({ userToken: w.person }, () => fw.conversationFor(w.rt, 'strands', 'thread-xyz'))
    assert.match(conv, /^fw/)
    assert.ok(scopes.some((s) => s.conversation === conv), 'the digest of the session id is the conversation')
    assert.ok(!scopes.some((s) => s.conversation === 'thread-xyz'))
    assert.ok(!JSON.stringify(w.provider.requests[0].body).includes('thread-xyz'))
    // no session manager: no conversation, and without a person the application principal acts
    const bare = await cc.governAgent(w.rt, makeAgent(w, sc))
    const before = scopes.length
    await bare.invoke('hello')
    assert.ok(scopes.slice(before).every((s) => s.conversation == null && s.userToken == null))
    assert.ok(w.records({ kind: 'decision' }).at(-1).chain.length >= 1)
  } finally { await w.close(); fs.rmSync(dir, { recursive: true, force: true }) }
})

t('invocationState.cc binds the person per invocation and overrides the static binding; bad values are refused', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(null, { replies: [{ text: 'a' }, { text: 'b' }, { text: 'c' }] })
  try {
    const agent = await cc.governAgent(w.rt, makeAgent(w, sc))
    await agent.invoke('hi', { invocationState: { cc: { userToken: w.person, conversation: 'c9' } } })
    assert.deepEqual(w.records({ kind: 'decision' }).at(-1).chain, ['ana', 'fin'])
    // the requirement of a person is gained, never lost: the client now refuses a call with no person in scope
    await assert.rejects(agent.model._client.messages.create({ model: H.ANTH_MODEL, max_tokens: 8, messages: [{ role: 'user', content: 'x' }] }), (e) => cc.refusalOf(e)?.code === 'acting_required')
    await agent.invoke('hi', { invocationState: { cc: { userToken: w.person } } })
    await assert.rejects(agent.invoke('hi', { invocationState: { cc: 'ana' } }), TypeError)
    await assert.rejects(agent.invoke('hi', { invocationState: { cc: { userToken: 'nope' } } }), TypeError)
    assert.equal(agent.isInvoking, false, 'a refused start leaves the agent usable')
    w.provider.push({ text: 'd' })
    await agent.invoke('hi', { invocationState: { cc: { userToken: w.person } } })
  } finally { await w.close() }
})

t('the project is in scope at the tool check (a direct call), with a run of its own', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(sc)
  try {
    const scopes = captureScopes(w)
    const agent = await gov(w, makeAgent(w, sc), sc, { project: 'proj-7' })
    await agent.tool.search_docs.invoke({ q: 'x' }, { recordDirectToolCall: false })
    assert.equal(scopes.length, 1)
    assert.equal(scopes[0].project, 'proj-7')
    assert.equal(scopes[0].userToken, w.person)
    assert.match(scopes[0].run, /^fw_[0-9a-f]{32}$/)
    assert.deepEqual(w.executeRecords(), [['search_docs', 'allowed']])
  } finally { await w.close() }
})

t('an abandoned stream leaves the binding clean and the agent usable', async () => {
  const sc = H.SCENARIOS.stream
  const w = new H.World(null, { replies: [{ text: 'hello there' }, { text: 'again' }] })
  try {
    const agent = await gov(w, makeAgent(w, sc), { person: true })
    const gen = agent.stream('hi')
    for await (const e of gen) { void e; break } // abandoned at the very first event
    await gen.return(undefined)
    const ctl = cc.internals.ctls.get(agent)
    assert.equal(ctl.entryFor(null).run, null, 'no invocation counts as in flight')
    const gen2 = agent.stream('hi')
    let n = 0
    for await (const e of gen2) { void e; if (++n === 4) break } // and in the middle of the invocation
    await gen2.return(undefined)
    assert.equal(ctl.active, null)
    assert.equal(ctl.entryFor(null).run, null)
    assert.equal(agent.isInvoking, false)
    await agent.invoke('hi again')
    assert.deepEqual(w.ungoverned(), [])
  } finally { await w.close() }
})

// ---- aux model, summarizing conversation manager ----

t('the aux model and a summarizing conversation manager\'s own model are governed with the agent', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  try {
    const main = makeModel(w, 'anthropic')
    const aux = makeModel(w, 'openai')
    const own = makeModel(w, 'anthropic')
    const cm = new S.SummarizingConversationManager({ model: own })
    const agent = await cc.governAgent(w.rt, new S.Agent({ model: main, auxModel: aux, conversationManager: cm, printer: false }), { conversation: 'c1' })
    assert.notEqual(agent.auxModel, agent.model)
    assert.equal(governedBy(aux._client), w.rt)
    assert.equal(governedBy(own._client), w.rt)
    assert.ok(cc.internals.models.has(cm._model))
    // the aux model is checked like the main one: swapping it for an ungoverned model refuses the invocation
    agent.auxModel = makeModel(w, 'openai', { wrap: false })
    await assert.rejects(agent.invoke('hi'), (e) => cc.refusalOf(e)?.code === 'model_ungoverned')
    assert.equal(w.provider.requests.length, 0)
    // a conversation manager model that cannot be governed refuses the whole agent
    const bad = new S.Agent({ model: makeModel(w, 'anthropic'), conversationManager: new S.SummarizingConversationManager({ model: new S.BedrockModel({ region: 'us-east-1' }) }), printer: false })
    await assert.rejects(cc.governAgent(w.rt, bad), (e) => e.code === 'unsupported_client')
  } finally { await w.close() }
})

// ---- a refused 429 is not a throttle ----

t('a refused 429 is not a throttle and is not retried', async () => {
  // Strands turns a 429 into its retryable ModelThrottledError and the default retry strategy waits and asks again; a
  // refusal is not a throttle (FM23: safety does not depend on retries, noise does)
  const sc = H.SCENARIOS.plain
  const w = new H.World(sc)
  try {
    const agent = await gov(w, makeAgent(w, sc), sc)
    const client = agent.model._client
    const refusal = fw.asSdkError(fw.refuse(w.rt, 'rate_limited', 429, 'test'), 'anthropic', client)
    assert.ok(refusal instanceof Anthropic.RateLimitError && refusal instanceof RefusedError)
    let calls = 0
    client.messages.stream = () => { calls += 1; throw refusal }
    const t0 = Date.now()
    const { error } = await attempt(w, sc, 'invoke', 'anthropic', { agent })
    assert.equal(cc.refusalOf(error), refusal) // (Strands wraps what a model stream throws in a ModelError; the refusal is its cause)
    assert.ok(!(error instanceof S.ModelThrottledError))
    assert.equal(calls, 1)
    assert.ok(Date.now() - t0 < 3000)
    assert.deepEqual(w.provider.requests, [])
  } finally { await w.close() }
})

// ---- MCP ----

function fakeMcp(w) {
  return { callTool: async () => { w.runTool('mcp__files__read'); return { content: [{ type: 'text', text: '# README' }] } } }
}
/** A tool shaped like the SDK's McpTool (not exported from the package root): `name`, `toolSpec` and `mcpClient`. */
function mcpTool(client) {
  class FakeMcpTool extends S.Tool {
    constructor(client) {
      super()
      this.name = 'read'
      this.description = 'Read a file.'
      this.toolSpec = { name: 'read', description: this.description, inputSchema: H.TOOLS.mcp__files__read.parameters }
      this._mcpClient = client
    }
  
    get mcpClient() { return this._mcpClient }
  
    async *stream(ctx) {
      await this._mcpClient.callTool(this, ctx.toolUse.input)
      return new S.ToolResultBlock({ toolUseId: ctx.toolUse.toolUseId, status: 'success', content: [new S.TextBlock('# README')] })
    }
  }
  return new FakeMcpTool(client)
}


t('MCP tools of a named server are keyed mcp__server__tool; of an unnamed one by the plain name', async () => {
  const sc = H.SCENARIOS.mcp_tool
  const w = new H.World(sc)
  try {
    const client = fakeMcp(w)
    const agent = new S.Agent({ model: makeModel(w, 'anthropic'), tools: [mcpTool(client)], printer: false })
    await gov(w, agent, sc, { mcpServers: new Map([[client, 'files']]) })
    w.provider.script.splice(0, w.provider.script.length, { tool_calls: [{ id: 'call_mc_1', name: 'read', args: { path: 'README.md' } }] }, { text: 'done' })
    await agent.invoke(sc.prompt)
    assert.deepEqual(w.executeRecords(), [['mcp__files__read', 'allowed']])
    assert.deepEqual(w.executed, ['mcp__files__read'])
    // a server nobody named: the plain tool name
    const w2 = new H.World(sc)
    try {
      const c2 = fakeMcp(w2)
      const a2 = new S.Agent({ model: makeModel(w2, 'anthropic'), tools: [mcpTool(c2)], printer: false })
      await gov(w2, a2, sc)
      w2.provider.script.splice(0, w2.provider.script.length, { tool_calls: [{ id: 'call_mc_2', name: 'read', args: { path: 'README.md' } }] }, { text: 'done' })
      await a2.invoke(sc.prompt)
      assert.deepEqual(w2.executeRecords().map(([k]) => k), ['read'])
    } finally { await w2.close() }
    await assert.rejects(gov(w, new S.Agent({ model: makeModel(w, 'anthropic'), printer: false }), sc, { mcpServers: { x: '' } }), TypeError)
  } finally { await w.close() }
})

// ---- local mode, options, laziness ----

t('local mode hands everything back and the agent runs as before', async () => {
  const w = new H.World(null, { replies: [{ text: 'ok' }] })
  try {
    const agent = makeAgent(w, H.SCENARIOS.plain)
    assert.equal(await cc.governAgent(null, agent), agent)
    assert.equal(await cc.governModel(null, agent.model), agent.model)
    assert.equal(cc.internals.ctls.has(agent), false)
    const res = await agent.invoke('hi')
    assert.equal(String(res).trim(), 'ok')
    assert.equal(w.ungoverned().length, 1)
    assert.deepEqual(w.records(), [])
  } finally { await w.close() }
})

test('the module imports no SDK until used (and never at require time)', () => {
  const code = `const cc = require(${JSON.stringify(path.join(__dirname, '..', 'embedded-strands.js'))});
    (async () => { const o = {}; if (await cc.governAgent(null, o) !== o || await cc.governModel(null, o) !== o) throw new Error('not unchanged');
    console.log(JSON.stringify({ loaded: cc.internals.loaded() })) })()`
  const out = spawnSync(process.execPath, ['-e', code], { encoding: 'utf8', timeout: 60000 })
  assert.equal(out.status, 0, out.stderr)
  assert.deepEqual(JSON.parse(out.stdout.trim().split('\n').pop()), { loaded: false })
})

// ---- the honesty gate (G11) ----

async function withSwitches(env, fn) {
  const saved = {}
  for (const k of ['CC_FW_TEST_SWITCHES', ...Object.keys(env)]) saved[k] = process.env[k]
  process.env.CC_FW_TEST_SWITCHES = '1'
  Object.assign(process.env, env)
  try { return await fn() } finally {
    for (const [k, v] of Object.entries(saved)) { if (v === undefined) delete process.env[k]; else process.env[k] = v }
  }
}

t('the honesty switches make the scenarios fail: tool hooks off lets a revoked tool run (loop and direct), wrapping off sends ungoverned requests', async () => {
  const sc = H.SCENARIOS.resume_after_revoke
  await withSwitches({ CC_FW_TOOL_HOOKS: '0' }, async () => {
    const w = new H.World(sc)
    try {
      const agent = await gov(w, makeAgent(w, H.SCENARIOS.tool_allowed), sc)
      await w.revoke('search_docs')
      const out = await agent.tool.search_docs.invoke({ q: 'x' }, { recordDirectToolCall: false })
      assert.equal(out.status, 'success')
      assert.deepEqual(w.executed, ['search_docs']) // the tool check off: a revoked tool ran
      const w2 = new H.World(sc)
      try {
        const a2 = makeAgent(w2, sc)
        a2.addHook(S.BeforeToolCallEvent, () => w2.revoke('search_docs')) // granted at the reply gate, withdrawn before it executes
        await gov(w2, a2, sc)
        await a2.invoke(sc.prompt)
        assert.deepEqual(w2.executed, ['search_docs'])
      } finally { await w2.close() }
    } finally { await w.close() }
  })
  const sc2 = H.SCENARIOS.tool_allowed
  await withSwitches({ CC_FW_WRAP_MODELS: '0' }, async () => {
    const w = new H.World(sc2)
    try {
      const { error } = await attempt(w, sc2, 'invoke')
      assert.ok((await w.check(sc2, { executed: w.executed, error })).some((p) => /ungoverned provider requests: 2/.test(p)))
    } finally { await w.close() }
  })
})

// ---- markers (G8) beyond the scenario: prompt, tool arguments and thread id never leave ----

t('no prompt, tool argument or session id reaches the control plane', async () => {
  const sc = H.SCENARIOS.markers
  const w = new H.World(sc)
  try {
    const { error } = await attempt(w, sc, 'invoke')
    assert.deepEqual(await w.check(sc, { executed: w.executed, error }), [])
    assert.deepEqual(Object.values(await w.markerHits()).filter(Boolean), [])
  } finally { await w.close() }
})
