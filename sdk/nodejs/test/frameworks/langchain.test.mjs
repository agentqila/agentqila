// LangChain.js v1 + LangGraph.js under the embedded runtime (C3 R5, Task 5): the real packages (installed here, at the
// planning versions in package.json), the fake provider and control plane of fw-harness, no mocks of the framework.
//   cd sdk/nodejs/test/frameworks && npm install && node --test langchain.test.mjs
// (the glue is CommonJS under sdk/nodejs; it finds the frameworks through NODE_PATH here, through the application's
// node_modules in real use)
import Module, { createRequire } from 'node:module'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import test from 'node:test'
import assert from 'node:assert/strict'

const here = path.dirname(fileURLToPath(import.meta.url))
process.env.NODE_PATH = path.join(here, 'node_modules')
Module._initPaths()
const require = createRequire(import.meta.url)
const cc = require('../../embedded-langchain.js')
const fw = require('../../embedded-frameworks.js')
const { RefusedError } = require('../../embedded.js')
const H = require('../fw-harness.js')

const { createAgent, tool, createMiddleware, humanInTheLoopMiddleware } = await import('langchain')
const { ChatAnthropic } = await import('@langchain/anthropic')
const { ChatOpenAI } = await import('@langchain/openai')
const { MemorySaver, StateGraph, MessagesAnnotation, START, END, Command } = await import('@langchain/langgraph')
const { ToolNode } = await import('@langchain/langgraph/prebuilt')
const { AIMessage, HumanMessage } = await import('@langchain/core/messages')
const { FakeListChatModel } = await import('@langchain/core/utils/testing')
const AnthropicSDK = await import('@anthropic-ai/sdk')
const OpenAISDK = await import('openai')

const FAMILIES = ['anthropic', 'openai']
const MODES = ['invoke', 'stream']
const SDK_ERROR = { anthropic: AnthropicSDK.APIError, openai: OpenAISDK.APIError }
const SCENARIOS = Object.values(H.SCENARIOS).filter((s) => s.name !== 'direct_invocation')
const NAME = 'langchain-js'

// ---- builders ----

function chatModel(w, family, extra = {}) {
  return family === 'anthropic'
    ? new ChatAnthropic({ model: H.ANTH_MODEL, apiKey: 'sk-ant-fw', clientOptions: { fetch: w.fetch, baseURL: H.ANTH_URL }, ...extra })
    : new ChatOpenAI({ model: H.OPENAI_MODEL, apiKey: 'sk-fw', configuration: { fetch: w.fetch, baseURL: H.OPENAI_URL }, ...extra })
}

function lcTools(w, keys, sc = null) {
  return keys.map((key) => tool(async (args) => w.runTool(key, args, sc), { name: key, description: H.TOOLS[key].description, schema: H.TOOLS[key].parameters }))
}

async function digestOf(w, thread) {
  try { return await w.rt.actingAs({ userToken: w.person }, () => w.rt.conversationId(NAME, thread)) } catch { return null }
}

/** Every `actingAs` scope entered while `fn` runs. */
function spyScopes(w) {
  const scopes = []
  const orig = w.rt.actingAs.bind(w.rt)
  w.rt.actingAs = (acting, fn) => { scopes.push(acting); return orig(acting, fn) }
  return scopes
}

async function drive(agent, input, config, mode) {
  try {
    if (mode === 'stream') {
      const chunks = []
      for await (const c of await agent.stream(input, { ...config, streamMode: 'messages' })) chunks.push(c)
      return { error: null, chunks }
    }
    return { error: null, result: await agent.invoke(input, config) }
  } catch (error) {
    return { error }
  }
}

/** The refusal with its real status: the runtime answers a retrying caller a status nobody retries (408, 429 and 5xx
 * become 403, FM21) and keeps the real one in `x-cc-refused-status`. */
function withRealStatus(refusal) {
  if (!refusal) return refusal
  const h = (refusal.refusalHeaders || []).find(([k]) => String(k).toLowerCase() === 'x-cc-refused-status')
  return h ? Object.assign(Object.create(refusal), { status: Number(h[1]) }) : refusal
}

const asked = (sc) => ({ messages: [{ role: 'user', content: sc.prompt }] })
const threadConfig = (sc) => ({ configurable: { thread_id: sc.thread } })

/** Play one scenario through `createAgent` with the governed model and middleware. */
async function play(sc, family, mode, { govOpts = {}, before = [], after = [], modelExtra = {} } = {}) {
  const w = new H.World(sc)
  const scopes = spyScopes(w)
  const worker = sc.during && sc.during.model_call_in ? H.outsideWorker() : null
  if (worker) await worker.ready
  const model = cc.governChatModel(w.rt, chatModel(w, family, modelExtra))
  const during = sc.during || {}
  const mw = [...before]
  if (during.revoke_before_execute) {
    mw.push(createMiddleware({ name: 'Revoker', wrapToolCall: async (req, h) => { await w.revoke(...during.revoke_before_execute); return h(req) } }))
  }
  if (during.swap_model) {
    const other = chatModel(w, family) // a chat model nobody governed
    mw.push(createMiddleware({ name: 'Swapper', wrapModelCall: (req, h) => h({ ...req, model: other }) }))
  }
  mw.push(cc.governedMiddleware(w.rt, { userToken: sc.person ? w.person : null, ...govOpts }))
  if (worker) mw.push(createMiddleware({ name: 'BareThread', wrapModelCall: (req, h) => worker.run(() => h(req)) }))
  mw.push(...after)
  const digest = sc.person && !sc.setup ? await digestOf(w, sc.thread) : null
  await w.applySetup(sc)
  const agent = createAgent({ model, tools: lcTools(w, sc.tools, sc), middleware: mw })
  const out = await drive(agent, asked(sc), threadConfig(sc), mode)
  return { w, scopes, digest, ...out }
}

// ---- step 0: where the governed client comes from ----

test('step 0: clientOptions.fetch / configuration.fetch reach the provider SDK client; governance wraps that client', async () => {
  for (const family of FAMILIES) {
    const w = new H.World(H.SCENARIOS.plain)
    const model = chatModel(w, family)
    if (family === 'anthropic') {
      await model.invoke('hello') // builds the SDK client from clientOptions
      assert.equal(model.batchClient.fetch, w.fetch, 'ChatAnthropic hands clientOptions.fetch to the SDK')
    } else {
      model.completions._getClientOptions()
      assert.equal(model.completions.client.fetch, w.fetch, 'ChatOpenAI hands configuration.fetch to the SDK')
    }
    await w.close()
  }
})

test('governChatModel wraps the clients in place (and the ones built later, and withConfig copies)', async () => {
  for (const family of FAMILIES) {
    const w = new H.World(H.SCENARIOS.plain)
    const model = chatModel(w, family)
    assert.equal(cc.governChatModel(w.rt, model), model)
    if (family === 'anthropic') {
      assert.equal(model.streamingClient, undefined, 'built on first use')
      assert.equal(model.createClient[Symbol.for('context-compiler.embedded.langchain.governed')], w.rt)
      await model.invoke('hello')
      assert.equal(require('../../embedded.js').governedBy(model.batchClient), w.rt)
    } else {
      for (const t of [model, model.completions, model.responses]) assert.equal(require('../../embedded.js').governedBy(t.client), w.rt)
      const copy = model.withConfig({ tools: [] })
      assert.equal(require('../../embedded.js').governedBy(copy.completions.client), w.rt, 'bindTools / withConfig copies are governed')
    }
    await w.close()
  }
})

// ---- the scenario set ----

for (const sc of SCENARIOS) {
  for (const family of FAMILIES) {
    for (const mode of MODES) {
      test(`${sc.name} / ${family} / ${mode}`, async () => {
        const { w, error, scopes, digest } = await play(sc, family, mode)
        try {
          const refusal = cc.refusalOf(error)
          const bad = await w.check(sc, { executed: w.executed, error: withRealStatus(refusal) || error, family })
          assert.deepEqual(bad, [])
          if (sc.expect.model_refusal) {
            // the provider SDK's own status error, also a RefusedError (the agent wraps it in a MiddlewareError)
            assert.ok(refusal instanceof SDK_ERROR[family], `${refusal && refusal.constructor.name} is not the ${family} SDK error`)
            assert.ok(error.cause === refusal || error === refusal || cc.refusalOf(error) === refusal)
          }
          if (mode === 'stream' && w.provider.requests.length) assert.ok(w.provider.requests.every((r) => r.stream), 'every provider request streams')
          // one run per invocation, the same for every call and execute record
          const runs = new Set(w.records().map((r) => r.run_id).filter(Boolean))
          assert.ok(runs.size <= 1, `runs: ${[...runs]}`)
          for (const r of runs) assert.match(r, /^fw_[0-9a-f]{32}$/)
          const scoped = new Set(scopes.map((s) => s.run).filter(Boolean))
          assert.ok(scoped.size <= 1)
          // the person and the conversation digest of the thread are entered around each call
          if (sc.person) assert.ok(scopes.some((s) => s.userToken === w.person), 'the person is bound')
          if (digest && !(sc.during && sc.during.swap_model)) assert.ok(scopes.some((s) => s.conversation === digest), 'the thread digest is the conversation')
          assert.ok(!scopes.some((s) => s.conversation === sc.thread), 'the thread id itself is never a conversation')
        } finally {
          await w.close()
        }
      })
    }
  }
}

// ---- interrupt + checkpointer, resumed after a revoke ----

for (const family of FAMILIES) {
  test(`resume after revoke (interrupt + MemorySaver) / ${family}`, async () => {
    const sc = H.SCENARIOS.resume_after_revoke
    const w = new H.World(sc)
    try {
      const model = cc.governChatModel(w.rt, chatModel(w, family))
      const agent = createAgent({
        model, tools: lcTools(w, sc.tools, sc), checkpointer: new MemorySaver(),
        middleware: [humanInTheLoopMiddleware({ interruptOn: { search_docs: true } }), cc.governedMiddleware(w.rt, { userToken: w.person })],
      })
      const config = threadConfig(sc)
      const first = await agent.invoke(asked(sc), config)
      assert.ok(first.__interrupt__ && first.__interrupt__.length, 'paused for approval')
      assert.deepEqual(w.executed, [])
      const run = first.cc_run_id
      assert.match(run, /^fw_[0-9a-f]{32}$/)
      await w.revoke('search_docs') // the grant is withdrawn while the run waits
      const done = await agent.invoke(new Command({ resume: { decisions: [{ type: 'approve' }] } }), config)
      assert.deepEqual(w.executed, [], 'the approved tool is still refused: the bundle held now decides')
      assert.equal(done.cc_run_id, run, 'a resume keeps its run')
      assert.deepEqual(w.executeRecords(), [['search_docs', 'withheld']])
      assert.ok(w.records({ kind: 'tool_decision', direction: 'execute' }).every((r) => r.reason === 'no_grant' && r.run_id === run))
      const toolMsg = done.messages.find((m) => m.type === 'tool')
      assert.equal(toolMsg.status, 'error')
      assert.equal(toolMsg.content, 'AgentQila refused this tool call (no_grant).')
      assert.deepEqual(await w.check(sc, { executed: w.executed, family, exactRequests: false }), [])
      // a new invocation on the same thread is a new run
      const again = await agent.invoke(asked(sc), config)
      assert.ok(again.cc_run_id && again.cc_run_id !== run, 'a new invocation is a new run')
    } finally {
      await w.close()
    }
  })
}

test('FM8: the control plane goes down while a run waits for approval: the tool does not run, the next model call is refused', async () => {
  const sc = H.SCENARIOS.resume_after_revoke
  const w = new H.World(sc)
  try {
    const model = cc.governChatModel(w.rt, chatModel(w, 'anthropic'))
    const agent = createAgent({
      model, tools: lcTools(w, sc.tools, sc), checkpointer: new MemorySaver(),
      middleware: [humanInTheLoopMiddleware({ interruptOn: { search_docs: true } }), cc.governedMiddleware(w.rt, { userToken: w.person })],
    })
    const config = threadConfig(sc)
    const first = await agent.invoke(asked(sc), config)
    assert.ok(first.__interrupt__)
    await w.warmBundles()
    w.expireBundles()
    w.cp.down = true
    let error = null
    try { await agent.invoke(new Command({ resume: { decisions: [{ type: 'approve' }] } }), config) } catch (e) { error = e }
    assert.deepEqual(w.executed, [])
    const refusal = cc.refusalOf(error)
    assert.ok(refusal instanceof AnthropicSDK.APIError && refusal.code === 'policy_unavailable', String(error))
    assert.deepEqual(w.executeRecords().filter(([, o]) => o === 'allowed'), [])
  } finally {
    await w.close()
  }
})

// ---- a raw StateGraph with governTools ----

function rawGraph(tools) {
  return new StateGraph(MessagesAnnotation).addNode('tools', new ToolNode(tools)).addEdge(START, 'tools').addEdge('tools', END).compile()
}

test('direct_invocation: a hand-built graph + governTools refuses a crafted tool call, runs a granted one', async () => {
  const sc = H.SCENARIOS.direct_invocation
  const w = new H.World(sc)
  try {
    const tools = cc.governTools(w.rt, lcTools(w, ['delete_repo', 'search_docs'], sc), { userToken: w.person })
    const graph = rawGraph(tools)
    const crafted = new AIMessage({ content: '', tool_calls: sc.direct_tools.map((c) => ({ id: c.id, name: c.name, args: c.args, type: 'tool_call' })) })
    const out = await graph.invoke({ messages: [new HumanMessage(sc.prompt), crafted] }, threadConfig(sc))
    const last = out.messages.at(-1)
    assert.equal(last.status, 'error')
    assert.equal(last.tool_call_id, 'call_di_1')
    assert.equal(last.content, 'AgentQila refused this tool call (no_grant).')
    assert.deepEqual(await w.check(sc, { executed: w.executed }), [])
    // a granted tool runs; its record is allowed
    const ok = new AIMessage({ content: '', tool_calls: [{ id: 'call_di_2', name: 'search_docs', args: { q: 'x' }, type: 'tool_call' }] })
    const out2 = await graph.invoke({ messages: [new HumanMessage('hi'), ok] }, threadConfig(sc))
    assert.equal(out2.messages.at(-1).content, H.TOOLS.search_docs.output)
    assert.deepEqual(w.executed, ['search_docs'])
    assert.deepEqual(w.executeRecords().sort(), [['delete_repo', 'withheld'], ['search_docs', 'allowed']])
    assert.equal(governedTwice(w, tools), true)
  } finally {
    await w.close()
  }
})

function governedTwice(w, tools) {
  const before = tools.map((t) => t.invoke)
  cc.governTools(w.rt, tools)
  return tools.every((t, i) => t.invoke === before[i])
}

test('governTools: plain-argument invoke of a withheld tool throws; raise mode throws for a tool call; no person with requireActing refuses', async () => {
  const sc = H.SCENARIOS.direct_invocation
  const w = new H.World(sc)
  try {
    const [del] = cc.governTools(w.rt, lcTools(w, ['delete_repo'], sc), { userToken: w.person })
    await assert.rejects(del.invoke({ repo: 'a/b' }), (e) => e instanceof RefusedError && e.code === 'no_grant' && e.component === 'middleware')
    const [del2] = cc.governTools(w.rt, lcTools(w, ['delete_repo'], sc), { userToken: w.person, onToolRefused: 'raise' })
    await assert.rejects(del2.invoke({ id: 'c1', name: 'delete_repo', args: { repo: 'a/b' }, type: 'tool_call' }), (e) => e instanceof RefusedError && e.code === 'no_grant')
    assert.deepEqual(w.executed, [])
    assert.throws(() => cc.governTools(w.rt, lcTools(w, ['delete_repo']), { onToolRefused: 'sometimes' }), TypeError)
    // the binding comes from the config context
    const [search] = cc.governTools(w.rt, lcTools(w, ['search_docs'], sc), { contextKey: 'cc' })
    const out = await search.invoke({ id: 'c2', name: 'search_docs', args: { q: 'x' }, type: 'tool_call' }, { context: { cc: { userToken: w.person } }, configurable: { cc_run_id: 'fw_cafe' } })
    assert.equal(out.content, H.TOOLS.search_docs.output)
    const rec = w.records({ kind: 'tool_decision', direction: 'execute' }).at(-1)
    assert.equal(rec.run_id, 'fw_cafe')
    assert.ok(w.records({ kind: 'tool_decision', person: true }).length >= 3, 'the person decided these')
  } finally {
    await w.close()
  }
})

test('governTools: with no person in the context the application principal decides; a person in the options decides otherwise', async () => {
  const w = new H.World(H.SCENARIOS.direct_invocation)
  try {
    const [search] = cc.governTools(w.rt, lcTools(w, ['search_docs']), { contextKey: 'cc' })
    // a context source is configured but this call carries no person
    const out = await search.invoke({ id: 'c3', name: 'search_docs', args: { q: 'x' }, type: 'tool_call' }, { context: { cc: {} } })
    assert.equal(out.content, H.TOOLS.search_docs.output, 'no person bound: the application principal decides')
    const [bound] = cc.governTools(w.rt, lcTools(w, ['search_docs']), { userToken: w.person })
    // the person is bound in the options: it is entered around the check, so it is never lost here
    const ok = await bound.invoke({ id: 'c4', name: 'search_docs', args: { q: 'x' }, type: 'tool_call' })
    assert.equal(ok.content, H.TOOLS.search_docs.output)
    assert.equal(w.records({ kind: 'tool_decision', person: false }).length, 1)
  } finally {
    await w.close()
  }
})

// ---- lost identity ----

test('lost identity: a model call handed from a tool body to a worker started outside the scope is refused acting_required', async () => {
  const w = new H.World(H.SCENARIOS.direct_invocation)
  const worker = H.outsideWorker()
  await worker.ready
  try {
    const model = cc.governChatModel(w.rt, chatModel(w, 'anthropic'), { requireActing: true })
    let inScope = null
    const askModel = tool(async () => {
      // setImmediate scheduled inside the scope keeps the person (AsyncLocalStorage follows it) ...
      inScope = await new Promise((resolve) => setImmediate(() => resolve(model.invoke('hi').then(() => 'sent', (e) => e))))
      // ... a worker the application started before the scope does not
      return worker.run(() => model.invoke('hi')).then(() => 'sent', (e) => `${e.constructor.name}:${cc.refusalOf(e) && cc.refusalOf(e).code}`)
    }, { name: 'ask_model', description: 'asks a model', schema: { type: 'object', properties: {}, additionalProperties: false } })
    w.provider.push({ text: 'Hello.' })
    const graph = rawGraph(cc.governTools(w.rt, [askModel], { userToken: w.person, thread: 't-lost' }))
    const crafted = new AIMessage({ content: '', tool_calls: [{ id: 'c1', name: 'ask_model', args: {}, type: 'tool_call' }] })
    const out = await graph.invoke({ messages: [new HumanMessage('go'), crafted] })
    assert.equal(inScope, 'sent', 'the person survived setImmediate inside the scope')
    assert.match(out.messages.at(-1).content, /PermissionDeniedError:acting_required/)
    assert.equal(w.provider.requests.length, 1, 'only the call that kept the person was sent')
    assert.equal(w.records({ person: false }).filter((r) => ['decision', 'usage', 'tool_decision'].includes(r.kind)).length, 0, 'nothing attributed to the application alone')
    assert.equal(w.ungoverned().length, 0)
  } finally {
    await w.close()
  }
})

// ---- refused model calls ----

for (const family of FAMILIES) {
  test(`a refused model call is the provider SDK's error (also RefusedError), invoke and stream, ${family}`, async () => {
    const sc = H.SCENARIOS.refused_model_call
    const w = new H.World(sc)
    try {
      await w.applySetup(sc)
      const model = cc.governChatModel(w.rt, chatModel(w, family))
      for (const run of [() => model.invoke('hi'), async () => { for await (const c of await model.stream('hi')) void c }]) {
        let error = null
        try { await run() } catch (e) { error = e }
        assert.ok(error instanceof SDK_ERROR[family], String(error))
        assert.ok(error instanceof RefusedError && error.code === 'budget_exhausted')
        assert.equal(cc.refusalOf(error), error)
        assert.ok(error.status >= 400 && error.status < 500 && ![408, 429].includes(error.status))
      }
      assert.equal(w.provider.requests.length, 0)
    } finally {
      await w.close()
    }
  })

  test(`no retry of a refusal under LangChain's default retries (503 policy_unavailable and 403), ${family}`, async () => {
    for (const setup of ['down', 'placement']) {
      const sc = setup === 'down' ? H.SCENARIOS.control_plane_down_expired : H.SCENARIOS.placement_off
      const w = new H.World(sc)
      try {
        await w.applySetup(sc)
        const model = cc.governChatModel(w.rt, chatModel(w, family)) // default maxRetries (6) on LangChain's caller
        let begins = 0
        const begin = w.rt.begin.bind(w.rt)
        w.rt.begin = (...a) => { begins += 1; return begin(...a) }
        const t0 = Date.now()
        let error = null
        try { await model.invoke('hi') } catch (e) { error = e }
        assert.equal(begins, 1, `${setup}: one attempt`)
        assert.ok(error instanceof SDK_ERROR[family] && error instanceof RefusedError)
        assert.equal(error.code, sc.expect.model_refusal.code)
        assert.ok(Date.now() - t0 < 3000, 'no backoff')
        assert.equal(w.provider.requests.length, 0)
      } finally {
        await w.close()
      }
    }
  })
}

// ---- what cannot be governed ----

test('the Responses API and other model classes are refused unsupported_client', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  try {
    const responses = chatModel(w, 'openai', { useResponsesApi: true })
    assert.throws(() => cc.governChatModel(w.rt, responses), (e) => e instanceof RefusedError && e.code === 'unsupported_client' && e.status === 400 && /Responses/.test(e.message))
    assert.throws(() => cc.governChatModel(w.rt, new FakeListChatModel({ responses: ['x'] })), (e) => e instanceof RefusedError && e.code === 'unsupported_client')
    // flipped after attach: refused on the next call (SDK error, also RefusedError)
    const model = cc.governChatModel(w.rt, chatModel(w, 'openai'))
    const agent = createAgent({ model, tools: [], middleware: [cc.governedMiddleware(w.rt, {})] })
    model.useResponsesApi = true
    const out = await drive(agent, { messages: [{ role: 'user', content: 'hi' }] }, {}, 'invoke')
    const refusal = cc.refusalOf(out.error)
    assert.ok(refusal instanceof OpenAISDK.APIError && refusal.code === 'unsupported_client', String(out.error))
    assert.equal(w.provider.requests.length, 0)
    assert.ok(w.rt.status().errors.unsupported_client >= 2)
  } finally {
    await w.close()
  }
})

test('a string model (initChatModel) and a foreign model inside the agent are refused model_ungoverned', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  try {
    const agent = createAgent({ model: new FakeListChatModel({ responses: ['x'] }), tools: [], middleware: [cc.governedMiddleware(w.rt, {})] })
    const out = await drive(agent, { messages: [{ role: 'user', content: 'hi' }] }, {}, 'invoke')
    const refusal = cc.refusalOf(out.error)
    assert.ok(refusal instanceof RefusedError && refusal.code === 'model_ungoverned' && refusal.status === 400, String(out.error))
  } finally {
    await w.close()
  }
})

test('a model governed by another runtime is refused model_ungoverned', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  const w2 = new H.World(H.SCENARIOS.plain)
  try {
    const foreign = cc.governChatModel(w2.rt, chatModel(w2, 'anthropic'))
    assert.throws(() => cc.governChatModel(w.rt, foreign), (e) => e.code === 'model_ungoverned')
    const agent = createAgent({ model: foreign, tools: [], middleware: [cc.governedMiddleware(w.rt, {})] })
    const out = await drive(agent, { messages: [{ role: 'user', content: 'hi' }] }, {}, 'invoke')
    assert.equal(cc.refusalOf(out.error).code, 'model_ungoverned')
    assert.equal(w2.provider.requests.length + w.provider.requests.length, 0)
  } finally {
    await w.close()
    await w2.close()
  }
})

test('order: governedMiddleware placed FIRST cannot see an inner model swap (it goes LAST, documented)', async () => {
  const sc = H.SCENARIOS.swap_to_ungoverned_model
  for (const family of FAMILIES) {
    const w = new H.World(sc)
    try {
      const model = cc.governChatModel(w.rt, chatModel(w, family))
      const other = chatModel(w, family)
      const swapper = createMiddleware({ name: 'Swapper', wrapModelCall: (req, h) => h({ ...req, model: other }) })
      const agent = createAgent({ model, tools: [], middleware: [cc.governedMiddleware(w.rt, {}), swapper] })
      const out = await drive(agent, asked(sc), {}, 'invoke')
      assert.equal(out.error, null)
      assert.equal(w.ungoverned().length, 1, 'the swapped model reached the provider ungoverned')
    } finally {
      await w.close()
    }
  }
})

// ---- identity from the per-run context, local mode, requirements ----

test('the per-run context binds the person; once a person was seen the model requires one (sticky); an app-only agent works', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(sc)
  try {
    const { z } = await import('zod')
    const build = () => createAgent({
      model: cc.governChatModel(w.rt, chatModel(w, 'anthropic')), tools: lcTools(w, sc.tools, sc),
      contextSchema: z.object({ cc: z.any().optional() }), middleware: [cc.governedMiddleware(w.rt, {})],
    })
    const withContext = (agent, context) => drive(agent, asked(sc), { ...threadConfig(sc), context }, 'invoke')
    const person = build()
    assert.equal((await withContext(person, { cc: { userToken: w.person } })).error, null)
    assert.ok(w.records({ kind: 'usage', person: true }).length >= 1)
    assert.equal(w.records({ kind: 'usage', person: false }).length, 0)
    // the model of an agent that has seen a person keeps requiring one: a later run without it is refused, not widened
    w.provider.push(...sc.replies)
    const lost = await withContext(person, undefined)
    assert.equal(cc.refusalOf(lost.error).code, 'acting_required')
    assert.equal(w.records({ kind: 'usage', person: false }).length, 0)
    // an agent never bound to a person is the application's own
    w.provider.push(...sc.replies)
    assert.equal((await withContext(build(), undefined)).error, null)
    assert.ok(w.records({ kind: 'usage', person: false }).length >= 1)
    // a token that is not AgentQila's is a TypeError, not a call
    const bad = await withContext(build(), { cc: { userToken: 'nope' } })
    assert.ok(cc.refusalOf(bad.error) === null && /token/i.test(String(bad.error)), String(bad.error))
  } finally {
    await w.close()
  }
})

test('local mode (rt null): everything comes back unchanged, the middleware is a no-op', async () => {
  const model = new ChatAnthropic({ model: H.ANTH_MODEL, apiKey: 'k' })
  assert.equal(cc.governChatModel(null, model), model)
  assert.equal(model.createClient[Symbol.for('context-compiler.embedded.langchain.governed')], undefined)
  const tools = lcTools(new H.World(H.SCENARIOS.plain), ['search_docs'])
  const invoke = tools[0].invoke
  assert.equal(cc.governTools(null, tools), tools)
  assert.equal(tools[0].invoke, invoke)
  const mw = cc.governedMiddleware(null, {})
  assert.equal(mw.wrapModelCall, undefined)
  assert.equal(mw.wrapToolCall, undefined)
  assert.equal(mw.beforeAgent, undefined)
})

test('REQUIRES: a missing structural piece refuses unsupported_framework_version and half-governs nothing', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  try {
    const model = chatModel(w, 'anthropic')
    delete model.batchClient // seeded removal of an attribute the glue relies on
    assert.throws(() => cc.governChatModel(w.rt, model), (e) => e instanceof RefusedError && e.code === 'unsupported_framework_version' && /batchClient/.test(e.missing) && e.integration === NAME)
    assert.equal(model.createClient[Symbol.for('context-compiler.embedded.langchain.governed')], undefined)
    assert.ok(cc.REQUIRES.length >= 3)
    const found = fw.checkRequires(NAME, [])
    for (const pkg of ['langchain', '@langchain/core', '@langchain/langgraph', '@langchain/anthropic', '@langchain/openai']) {
      assert.ok(found[pkg], `${pkg} is installed`)
      assert.ok(found[pkg], `${pkg}: installed`)
    }
  } finally {
    await w.close()
  }
})

test('the module imports no framework until used', () => {
  const { execFileSync } = require('node:child_process')
  const out = execFileSync(process.execPath, ['-e', "require('./embedded-langchain.js'); console.log(Object.keys(require.cache).some((k) => /node_modules[\\\\/]+(langchain|@langchain)/.test(k)))"], { cwd: path.join(here, '..', '..'), env: { ...process.env, NODE_PATH: '' } })
  assert.equal(String(out).trim(), 'false')
})

// ---- G11: the switches make the scenarios fail ----

test('G11: with the tool hooks off a revoked tool runs (the scenario fails); with model wrapping off a swapped model is ungoverned', async () => {
  await H.fwSwitches({ CC_FW_TOOL_HOOKS: '0' }, async () => {
    const sc = H.SCENARIOS.resume_after_revoke
    const { w, error } = await play(sc, 'anthropic', 'invoke')
    try {
      assert.deepEqual(w.executed, ['search_docs'])
      assert.notDeepEqual(await w.check(sc, { executed: w.executed, error }), [])
    } finally { await w.close() }
  })
  await H.fwSwitches({ CC_FW_WRAP_MODELS: '0' }, async () => {
    const sc = H.SCENARIOS.swap_to_ungoverned_model
    const { w } = await play(sc, 'anthropic', 'invoke')
    try { assert.ok(w.ungoverned().length >= 1) } finally { await w.close() }
  })
})

// ---- tool refusals ----

test('onToolRefused raise: the refusal ends the run (RefusedError behind the agent error), the tool does not run', async () => {
  const sc = H.SCENARIOS.resume_after_revoke
  const { w, error } = await play(sc, 'anthropic', 'invoke', { govOpts: { onToolRefused: 'raise' } })
  try {
    const refusal = cc.refusalOf(error)
    assert.ok(refusal instanceof RefusedError && refusal.code === 'no_grant' && refusal.component === 'middleware', String(error))
    assert.deepEqual(w.executed, [])
  } finally { await w.close() }
})

test('markers: nothing of the prompt, tool arguments, tool output or thread id is uploaded (also streamed)', async () => {
  const sc = H.SCENARIOS.markers
  for (const mode of MODES) {
    const { w, error } = await play(sc, 'openai', mode)
    try {
      assert.equal(error, null)
      assert.deepEqual(await w.markerHits(), Object.fromEntries(Object.keys(H.MARKERS).map((k) => [k, 0])))
    } finally { await w.close() }
  }
})
