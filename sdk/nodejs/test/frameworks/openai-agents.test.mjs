// The OpenAI Agents SDK (JS) under the embedded runtime (C3 R5, Task 7): the real `@openai/agents` (installed here at the
// planning version in package.json), the fake provider and control plane of fw-harness, no mocks of the framework.
//   cd sdk/nodejs/test/frameworks && npm install && node --test openai-agents.test.mjs
// (the glue is CommonJS under sdk/nodejs; it finds the frameworks through NODE_PATH here, through the application's
// node_modules in real use; the tests load the CommonJS copy of the SDK so the glue and the tests share one set of classes)
import Module, { createRequire } from 'node:module'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import test from 'node:test'
import assert from 'node:assert/strict'

const here = path.dirname(fileURLToPath(import.meta.url))
process.env.NODE_PATH = path.join(here, 'node_modules')
Module._initPaths()
const require = createRequire(import.meta.url)
const cc = require('../../embedded-openai-agents.js')
const fw = require('../../embedded-frameworks.js')
const { RefusedError, governedBy } = require('../../embedded.js')
const H = require('../fw-harness.js')

const A = require('@openai/agents')
const OpenAISDK = require(require.resolve('openai', { paths: [path.join(here, '..', '..')] })) // the harness's clients' copy
const { Agent, Runner, tool, handoff, OpenAIChatCompletionsModel, OpenAIResponsesModel, Usage, webSearchTool, fileSearchTool, ToolInputGuardrailTripwireTriggered } = A
A.setTracingDisabled(true)

const MODES = ['run', 'runStreamed']
const SCENARIOS = Object.values(H.SCENARIOS).filter((s) => !['direct_invocation', 'swap_to_ungoverned_model', 'lost_identity_thread', 'resume_after_revoke'].includes(s.name))
const NAME = 'openai-agents-js'
const REFUSED_TEXT = (code) => `AgentQila refused this tool call (${code}).`

// ---- builders ----

const provider = (w, opts = {}) => cc.governedModelProvider(w.rt, { client: w.openai(opts) })

function fnTool(w, key, sc = null, extra = {}) {
  return tool({
    name: key, description: H.TOOLS[key].description, parameters: H.TOOLS[key].parameters, strict: false,
    execute: async (args) => w.runTool(key, args, sc), ...extra,
  })
}

const toolsOf = (w, sc, extra = {}) => sc.tools.map((k) => fnTool(w, k, sc, extra))
const makeAgent = (w, sc, extra = {}) => new Agent({ name: 'a', instructions: 'be brief', model: H.OPENAI_MODEL, tools: toolsOf(w, sc), ...extra })
const runConfig = (prov, extra = {}) => ({ modelProvider: prov, tracingDisabled: true, ...extra })

async function consume(result) {
  for await (const e of result) void e
  await result.completed
  return result
}

/** One run in `mode` through ccRunner; resolves the result (a stream is consumed from outside the scope). */
async function drive(w, agent, input, mode, { userToken = 'auto', sc = null, prov = null, ...kw } = {}) {
  const tok = userToken === 'auto' ? (sc && sc.person ? w.person : null) : userToken
  const opts = { userToken: tok, runConfig: runConfig(prov || provider(w)), ...kw }
  if (mode === 'runStreamed') return consume(await cc.ccRunner.runStreamed(w.rt, agent, input, opts))
  return cc.ccRunner.run(w.rt, agent, input, opts)
}

async function attempt(w, sc, mode, { agent = null, ...kw } = {}) {
  await w.applySetup(sc)
  const a = agent || cc.governAgent(w.rt, makeAgent(w, sc))
  try { return { error: null, result: await drive(w, a, sc.prompt, mode, { sc, ...kw }) } } catch (error) { return { error } }
}

const outputsOf = (result) => result.newItems.filter((i) => i.type === 'tool_call_output_item').map((i) => i.output)

// ---- crafted models: tool calls with no provider request ----

function craftedModel(w, steps, Base = null) {
  const Governed = Base || cc.internals.chatModelClass()
  const script = [...steps]
  class Crafted extends Governed {
    async getResponse() {
      const step = script.shift()
      const output = typeof step === 'string'
        ? [{ type: 'message', role: 'assistant', status: 'completed', content: [{ type: 'output_text', text: step }] }]
        : step.map(([name, args], i) => ({ type: 'function_call', callId: `call_${i}_${name}`, name, arguments: JSON.stringify(args), status: 'completed' }))
      return { usage: new Usage({ requests: 1 }), output, responseId: null }
    }
  }
  return new Crafted(provider(w).client, H.OPENAI_MODEL, w.rt)
}

function craftedAgent(w, calls, { tools, name = 'a', onToolRefused = 'result', ...kw }) {
  return cc.governAgent(w.rt, new Agent({ name, model: craftedModel(w, [calls, 'done']), tools, ...kw }), { onToolRefused })
}

// ---- step 0: what the JS SDK offers ----

test('step 0: tool input guardrails, setDefaultOpenAIClient, preApprovalInputGuardrails and the model constructor exist', () => {
  assert.equal(typeof A.defineToolInputGuardrail, 'function')
  assert.equal(typeof A.ToolGuardrailFunctionOutputFactory.rejectContent, 'function')
  assert.equal(typeof A.ToolGuardrailFunctionOutputFactory.throwException, 'function')
  assert.equal(typeof A.setDefaultOpenAIClient, 'function')
  assert.equal(OpenAIChatCompletionsModel.length, 2, '(client, model)')
  assert.equal(new Runner({ toolExecution: { preApprovalInputGuardrails: true } }).config.toolExecution.preApprovalInputGuardrails, true)
  const t = fnTool(new H.World(H.SCENARIOS.plain), 'search_docs')
  assert.ok(Array.isArray(t.inputGuardrails), 'FunctionTool.inputGuardrails')
  assert.equal(typeof new Agent({ name: 'x' }).asTool, 'function')
})

// ---- the scenario corpus ----

for (const sc of SCENARIOS) {
  for (const mode of MODES) {
    test(`${sc.name} / ${mode}`, async () => {
      const w = new H.World(sc)
      try {
        const { error } = await attempt(w, sc, mode)
        const refusal = cc.refusalOf(error)
        assert.deepEqual(await w.check(sc, { executed: w.executed, error: refusal || error, family: 'openai' }), [])
        if (sc.expect.model_refusal) assert.ok(refusal instanceof OpenAISDK.APIError, `${refusal && refusal.constructor.name} is not the openai error`)
        const runs = new Set(w.records().map((r) => r.run_id).filter(Boolean))
        assert.ok(runs.size <= 1, `runs: ${[...runs]}`)
        for (const r of runs) assert.match(r, /^fw_[0-9a-f]{32}$/)
        if (sc.person && w.provider.requests.length) assert.ok(w.records({ kind: 'decision' }).every((r) => JSON.stringify(r.chain) === '["ana","fin"]'))
        // `run` never streams; the scenario's `stream` is runStreamed (and a streamed run always streams)
        if (mode === 'runStreamed') assert.ok(w.provider.requests.every((r) => r.stream))
        else assert.ok(!w.provider.requests.some((r) => r.stream))
      } finally {
        await w.close()
      }
    })
  }
}

test('each call is its own run and the session is the conversation (the thread id never leaves)', async () => {
  const sc = H.SCENARIOS.plain
  const w = new H.World(null, { replies: [{ text: 'a' }, { text: 'b' }] })
  try {
    const agent = cc.governAgent(w.rt, makeAgent(w, sc))
    const session = new A.MemorySession({ sessionId: 'thread-xyz' })
    const prov = provider(w)
    for (let i = 0; i < 2; i++) await cc.ccRunner.run(w.rt, agent, 'hi', { session, userToken: w.person, runConfig: runConfig(prov) })
    const runs = w.records({ kind: 'decision' }).map((r) => r.run_id)
    assert.equal(runs.length, 2)
    assert.notEqual(runs[0], runs[1])
    const conv = await w.rt.actingAs({ userToken: w.person }, () => fw.conversationFor(w.rt, NAME, 'thread-xyz'))
    assert.match(conv, /^fw/)
    assert.ok(!JSON.stringify(w.provider.requests[0].body).includes('thread-xyz'))
    // conversationId is a thread source too
    const scopes = []
    const orig = w.rt.actingAs.bind(w.rt)
    w.rt.actingAs = (acting, fn) => { scopes.push(acting); return orig(acting, fn) }
    w.provider.push({ text: 'c' })
    await cc.ccRunner.run(w.rt, agent, 'hi', { conversationId: 'thread-xyz', userToken: w.person, runConfig: runConfig(prov) })
    assert.ok(scopes.some((s) => s.conversation === conv), 'the digest of the thread is the conversation')
    assert.ok(!scopes.some((s) => s.conversation === 'thread-xyz'))
  } finally {
    await w.close()
  }
})

for (const mode of MODES) {
  test(`resume_after_revoke through needsApproval / ${mode}`, async () => {
    const sc = H.SCENARIOS.resume_after_revoke
    const w = new H.World(sc)
    try {
      const agent = cc.governAgent(w.rt, new Agent({ name: 'a', model: H.OPENAI_MODEL, tools: toolsOf(w, sc, { needsApproval: true }) }))
      const prov = provider(w)
      const res = await drive(w, agent, sc.prompt, mode, { sc, prov })
      assert.deepEqual(res.interruptions.map((i) => i.name), ['search_docs'])
      assert.deepEqual(w.executed, [])
      await w.revoke(...sc.during.revoke_before_execute)
      res.state.approve(res.interruptions[0])
      const res2 = await drive(w, agent, res.state, mode, { sc, prov })
      assert.deepEqual(w.executed, [], 'approved by the human, refused by the core: the tool never ran')
      assert.deepEqual(outputsOf(res2), [REFUSED_TEXT('no_grant')])
      // the pre-approval check allowed it (the grant was still held), the check after the approval refused it (R3)
      assert.deepEqual(w.executeRecords(), [['search_docs', 'allowed'], ['search_docs', 'withheld']])
      assert.ok(w.records({ kind: 'tool_decision', direction: 'execute' }).some((r) => r.reason === 'no_grant'))
      assert.equal(w.provider.requests.length, 2)
      assert.deepEqual(w.ungoverned(), [])
    } finally {
      await w.close()
    }
  })
}

test('onToolRefused raise: the refusal is a ToolInputGuardrailTripwireTriggered, the tool does not run', async () => {
  const sc = H.SCENARIOS.tool_withheld_by_reply_gate
  const w = new H.World()
  try {
    // the reply gate would replace the call; a model that proposes it directly reaches the guardrail
    const agent = craftedAgent(w, [['delete_repo', { repo: 'x' }]], { tools: [fnTool(w, 'delete_repo', sc)], onToolRefused: 'raise' })
    // the SDK wraps what a tool guardrail throws in a ToolCallError (R: the bare tripwire is its `.error`)
    await assert.rejects(cc.ccRunner.run(w.rt, agent, 'go', { userToken: w.person }), (e) => e instanceof A.ToolCallError && e.error instanceof ToolInputGuardrailTripwireTriggered)
    assert.deepEqual(w.executed, [])
    assert.deepEqual(w.executeRecords(), [['delete_repo', 'withheld']])
  } finally {
    await w.close()
  }
})

// ---- direct invocation, handoffs, agent tools, MCP ----

test('direct_invocation through an agent tool: the nested run is the one ccRunner run, the withheld tool is refused', async () => {
  const sc = H.SCENARIOS.direct_invocation
  const w = new H.World(sc)
  try {
    const inner = new Agent({ name: 'inner', model: craftedModel(w, [[['delete_repo', { repo: 'acme/api' }]], 'inner done']), tools: [fnTool(w, 'delete_repo', sc), fnTool(w, 'search_docs', sc)] })
    const outer = new Agent({
      name: 'outer', model: craftedModel(w, [[['search_docs', { q: 'x' }], ['inner', { input: 'go' }]], 'outer done']),
      tools: [cc.agentAsTool(inner, { toolName: 'inner', toolDescription: 'runs inner' }), fnTool(w, 'search_docs', sc)],
    })
    cc.governAgent(w.rt, outer)
    const res = await cc.ccRunner.run(w.rt, outer, 'go', { userToken: w.person })
    assert.equal(res.finalOutput, 'outer done')
    assert.ok(!w.executed.includes('delete_repo'))
    assert.deepEqual(w.provider.requests, [])
    const recs = new Set(w.records({ kind: 'tool_decision', direction: 'execute' }).map((r) => `${r.key}:${r.outcome}`))
    assert.ok(recs.has('delete_repo:withheld') && recs.has('search_docs:allowed'), [...recs].join())
    assert.ok(w.records({ kind: 'tool_decision' }).every((r) => JSON.stringify(r.chain) === '["ana","fin"]'))
    assert.equal(new Set(w.records({ kind: 'tool_decision' }).map((r) => r.run_id)).size, 1)
  } finally {
    await w.close()
  }
})

test('a handoff chain checks both agents\' tools in one run', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(sc)
  try {
    const second = new Agent({ name: 'second', model: craftedModel(w, [[['delete_repo', { repo: 'r' }]], 'second done']), tools: [fnTool(w, 'delete_repo', sc)] })
    const first = new Agent({ name: 'first', model: craftedModel(w, [[['search_docs', { q: 'x' }]], [['transfer_to_second', {}]]]), tools: [fnTool(w, 'search_docs', sc)], handoffs: [second] })
    cc.governAgent(w.rt, first)
    const res = await cc.ccRunner.run(w.rt, first, 'go', { userToken: w.person })
    assert.equal(res.finalOutput, 'second done')
    assert.deepEqual(w.executed, ['search_docs'])
    assert.deepEqual(w.records({ kind: 'tool_decision', direction: 'execute' }).map((r) => [r.key, r.outcome]), [['search_docs', 'allowed'], ['delete_repo', 'withheld']])
    assert.equal(new Set(w.records({ kind: 'tool_decision' }).map((r) => r.run_id)).size, 1)
    // a Handoff object (handoff(agent)) is reached through `.agent`
    const third = new Agent({ name: 'third', model: H.OPENAI_MODEL, tools: [fnTool(w, 'search_docs', sc)] })
    const lead = new Agent({ name: 'lead', model: H.OPENAI_MODEL, handoffs: [handoff(third)] })
    cc.governAgent(w.rt, lead)
    assert.equal(third.tools[0].inputGuardrails.length, 1)
  } finally {
    await w.close()
  }
})

function fakeMcpServer(w, name) {
  return {
    cacheToolsList: false,
    get name() { return name },
    async connect() {},
    async close() {},
    async invalidateToolsCache() {},
    async listTools() { return [{ name: 'read', description: 'Read a file.', inputSchema: { ...H.TOOLS.mcp__files__read.parameters, additionalProperties: false } }] },
    async callTool() { w.runTool('mcp__files__read'); return [{ type: 'text', text: '# README' }] },
  }
}

test('MCP server tools are keyed mcp__server__tool (and the guardrail is added once)', async () => {
  const sc = H.SCENARIOS.mcp_tool
  const w = new H.World() // (the SDK shows MCP tools to the model under their bare names: `read`)
  try {
    const server = fakeMcpServer(w, 'files')
    const agent = cc.governAgent(w.rt, new Agent({ name: 'a', model: H.OPENAI_MODEL, mcpServers: [server] }))
    assert.equal(cc.governAgent(w.rt, agent), agent)
    assert.equal(server.toolInputGuardrails.length, 1)
    w.provider.push({ tool_calls: [{ id: 'call_mc_1', name: 'read', args: { path: 'README.md' } }] }, { text: 'The README is a title.' })
    const res = await cc.ccRunner.run(w.rt, agent, sc.prompt, { userToken: w.person, runConfig: runConfig(provider(w)) })
    assert.ok(res.finalOutput)
    assert.deepEqual(w.executed, ['mcp__files__read'])
    assert.deepEqual(w.executeRecords(), [['mcp__files__read', 'allowed']])
    // revoked server: the tool is refused with the server's key
    await w.revoke('mcp__files__read')
    w.provider.push({ tool_calls: [{ id: 'call_mc_2', name: 'read', args: { path: 'README.md' } }] }, { text: 'No.' })
    const res2 = await cc.ccRunner.run(w.rt, agent, sc.prompt, { userToken: w.person, runConfig: runConfig(provider(w)) })
    assert.deepEqual(outputsOf(res2), [REFUSED_TEXT('no_grant')])
    assert.deepEqual(w.executed, ['mcp__files__read'], 'not run again')
  } finally {
    await w.close()
  }
})

// ---- refusals at governAgent ----

function refused(w, agent, code) {
  let err = null
  try { cc.governAgent(w.rt, agent) } catch (e) { err = e }
  assert.ok(err instanceof RefusedError, String(err))
  assert.equal(err.code, code)
  assert.equal(err.status, 400)
  assert.deepEqual(w.provider.requests, [])
  return err
}

test('hosted and other non-function tools are refused, nothing is half-governed', async () => {
  const w = new H.World()
  try {
    for (const hosted of [webSearchTool(), fileSearchTool(['v'])]) {
      const ft = fnTool(w, 'search_docs')
      refused(w, new Agent({ name: 'a', model: H.OPENAI_MODEL, tools: [ft, hosted] }), 'unsupported_client')
      assert.equal(ft.inputGuardrails.length, 0)
    }
    refused(w, new Agent({ name: 'a', model: H.OPENAI_MODEL, handoffs: [new Agent({ name: 'second', model: H.OPENAI_MODEL, tools: [webSearchTool()] })] }), 'unsupported_client')
    // an agent tool made without agentAsTool cannot be reached
    refused(w, new Agent({ name: 'a', model: H.OPENAI_MODEL, tools: [new Agent({ name: 'x' }).asTool({ toolName: 'x', toolDescription: 'd' })] }), 'unsupported_client')
  } finally {
    await w.close()
  }
})

test('Responses models, ungoverned models, other runtimes\' models and foreign model names are refused', async () => {
  const w = new H.World()
  const other = new H.World()
  try {
    const client = provider(w).client
    const err = refused(w, new Agent({ name: 'a', model: new OpenAIResponsesModel(client, H.OPENAI_MODEL) }), 'unsupported_client')
    assert.ok(err instanceof OpenAISDK.BadRequestError, 'the SDK error, also a RefusedError')
    refused(w, new Agent({ name: 'a', model: new OpenAIChatCompletionsModel(w.openai({ wrap: false }), H.OPENAI_MODEL) }), 'model_ungoverned')
    const theirs = await provider(other).getModel('gpt-4o')
    refused(w, new Agent({ name: 'a', model: theirs }), 'model_ungoverned')
    refused(w, new Agent({ name: 'a', model: 'litellm/anthropic/claude' }), 'unsupported_client')
    const mine = await provider(w).getModel('gpt-4o')
    assert.ok(cc.governAgent(w.rt, new Agent({ name: 'a', model: mine })))
  } finally {
    await w.close()
    await other.close()
  }
})

test('a swapped model is refused before the run and nothing is sent', async () => {
  const sc = H.SCENARIOS.swap_to_ungoverned_model
  const w = new H.World(sc)
  try {
    const agent = cc.governAgent(w.rt, makeAgent(w, sc))
    agent.model = new OpenAIChatCompletionsModel(w.openai({ wrap: false }), H.OPENAI_MODEL)
    for (const mode of MODES) {
      const { error } = await attempt(w, sc, mode, { agent })
      assert.deepEqual(await w.check(sc, { executed: w.executed, error, family: 'openai' }), [])
      assert.ok(error instanceof OpenAISDK.BadRequestError)
    }
  } finally {
    await w.close()
  }
})

test('a runConfig model and provider are checked and forced', async () => {
  const sc = H.SCENARIOS.plain
  const w = new H.World(sc)
  const other = new H.World()
  try {
    const agent = cc.governAgent(w.rt, makeAgent(w, sc))
    const bad = new OpenAIChatCompletionsModel(w.openai({ wrap: false }), H.OPENAI_MODEL)
    await assert.rejects(cc.ccRunner.run(w.rt, agent, 'hi', { runConfig: runConfig(provider(w), { model: bad }) }), (e) => cc.refusalOf(e).code === 'model_ungoverned')
    assert.deepEqual(w.provider.requests, [])
    // a provider of another runtime (or none) is replaced by this runtime's: the call goes through `w`
    cc.internals.providers.set(w.rt, provider(w)) // the default provider ccRunner forces (its client reaches the fake)
    await cc.ccRunner.run(w.rt, agent, 'hi', { runConfig: runConfig(provider(other)) })
    await cc.ccRunner.run(w.rt, agent, 'hi', { runConfig: { tracingDisabled: true } })
    assert.equal(w.provider.requests.length, 2)
    assert.equal(other.provider.requests.length, 0)
    assert.deepEqual(w.ungoverned(), [])
  } finally {
    await w.close()
    await other.close()
  }
})

test('a run that did not go through ccRunner cannot run tools', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(sc)
  try {
    const agent = cc.governAgent(w.rt, makeAgent(w, sc))
    // a plain Runner with a provider that hands out the governed models: the tool guardrail refuses (FM3)
    const prov = provider(w)
    const mine = { getModel: (n) => prov.getModel(n) }
    const res = await new Runner({ modelProvider: mine, tracingDisabled: true }).run(agent, sc.prompt)
    assert.deepEqual(outputsOf(res), [REFUSED_TEXT('model_ungoverned')])
    assert.deepEqual(w.executed, [])
  } finally {
    await w.close()
  }
})

test('governAgent is idempotent and cycle-safe; foreign guardrails are kept; another runtime\'s is refused', async () => {
  const w = new H.World()
  const other = new H.World()
  try {
    const a = new Agent({ name: 'a', model: H.OPENAI_MODEL, tools: [fnTool(w, 'search_docs')] })
    const b = new Agent({ name: 'b', model: H.OPENAI_MODEL, tools: [fnTool(w, 'delete_repo')], handoffs: [a] })
    a.handoffs.push(b)
    a.tools.push(cc.agentAsTool(b, { toolName: 'b_tool', toolDescription: 'b' }))
    cc.governAgent(w.rt, a)
    cc.governAgent(w.rt, b)
    cc.governAgent(w.rt, a)
    for (const t of [...a.tools, ...b.tools]) assert.equal(t.inputGuardrails.length, 1)
    const mine = A.defineToolInputGuardrail({ name: 'mine', run: async () => A.ToolGuardrailFunctionOutputFactory.allow() })
    const custom = fnTool(w, 'search_docs', null, { inputGuardrails: [mine] })
    cc.governAgent(w.rt, new Agent({ name: 'c', model: H.OPENAI_MODEL, tools: [custom] }))
    assert.equal(custom.inputGuardrails.length, 2)
    assert.equal(custom.inputGuardrails[0].name, 'mine')
    const c = new Agent({ name: 'c', model: H.OPENAI_MODEL, tools: [fnTool(w, 'search_docs')] })
    cc.governAgent(other.rt, c)
    refused(w, c, 'unsupported_client')
    assert.throws(() => cc.governAgent(w.rt, a, { onToolRefused: 'sometimes' }), TypeError)
  } finally {
    await w.close()
    await other.close()
  }
})

// ---- model calls ----

for (const [scenario, status] of [['placement_off', 403], ['control_plane_down_expired', 503]]) {
  for (const mode of MODES) {
    test(`a refused model call comes out of the runner once, not retried: ${scenario} / ${mode}`, async () => {
      const sc = H.SCENARIOS[scenario]
      const w = new H.World(sc)
      try {
        const client = w.openai({ wrap: false, maxRetries: 2 }) // the provider wraps it, non-retryable
        let begins = 0
        const begin = w.rt.begin.bind(w.rt)
        w.rt.begin = (...a) => { begins += 1; return begin(...a) }
        const agent = cc.governAgent(w.rt, makeAgent(w, sc))
        const { error } = await attempt(w, sc, mode, { agent, prov: cc.governedModelProvider(w.rt, { client }) })
        const refusal = cc.refusalOf(error)
        assert.ok(refusal instanceof OpenAISDK.APIError, String(error))
        assert.equal(refusal.code, sc.expect.model_refusal.code)
        const real = (refusal.refusalHeaders || []).find(([k]) => String(k).toLowerCase() === 'x-cc-refused-status')
        assert.equal(real ? Number(real[1]) : refusal.status, status)
        if (status === 403) assert.ok(refusal instanceof OpenAISDK.PermissionDeniedError)
        assert.equal(begins, 1)
        assert.deepEqual(w.provider.requests, [])
      } finally {
        await w.close()
      }
    })
  }
}

test('lost identity: a model call handed to a worker started outside the scope is refused acting_required', async () => {
  const sc = H.SCENARIOS.lost_identity_thread
  const w = new H.World(sc)
  const worker = H.outsideWorker()
  await worker.ready
  try {
    const Governed = cc.internals.chatModelClass()
    class Hop extends Governed {
      // the model call itself runs in a worker the application started before the scope (the SDK's own tracing would
      // lose its context there too, so the call is the bare client's)
      async getResponse() {
        const r = await worker.run(() => this.ccClient.chat.completions.create({ model: H.OPENAI_MODEL, messages: [{ role: 'user', content: 'hi' }] }))
        return { usage: new Usage({ requests: 1 }), output: [{ type: 'message', role: 'assistant', status: 'completed', content: [{ type: 'output_text', text: r.choices[0].message.content }] }], responseId: null }
      }
    }
    const prov = provider(w)
    const agent = cc.governAgent(w.rt, new Agent({ name: 'a', model: new Hop(prov.client, H.OPENAI_MODEL, w.rt) }))
    const { error } = await attempt(w, sc, 'run', { agent, prov })
    assert.deepEqual(await w.check(sc, { executed: w.executed, error: cc.refusalOf(error), family: 'openai' }), [])
    const refusal = cc.refusalOf(error)
    assert.ok(refusal instanceof OpenAISDK.PermissionDeniedError && refusal.code === 'acting_required', String(error))
  } finally {
    await w.close()
  }
})

test('a streamed run keeps its scope when it is iterated from outside (and after a hop to setImmediate)', async () => {
  const sc = H.SCENARIOS.stream
  const w = new H.World(sc)
  try {
    const agent = cc.governAgent(w.rt, makeAgent(w, sc))
    const result = await cc.ccRunner.runStreamed(w.rt, agent, sc.prompt, { userToken: w.person, runConfig: runConfig(provider(w)) })
    await new Promise((r) => setImmediate(r))
    await consume(result)
    assert.deepEqual(await w.check(sc, { executed: w.executed, family: 'openai' }), [])
    assert.ok(w.provider.requests.every((r) => r.stream))
  } finally {
    await w.close()
  }
})

test('per-run context binds the person and a bad one is a TypeError; the model requires a person afterwards (sticky)', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(sc)
  try {
    const agent = cc.governAgent(w.rt, makeAgent(w, sc))
    const prov = provider(w)
    await cc.ccRunner.run(w.rt, agent, sc.prompt, { context: { cc: { userToken: w.person } }, runConfig: runConfig(prov) })
    assert.deepEqual(await w.check(sc, { executed: w.executed }), [])
    assert.equal(new Set(w.records().filter((r) => r.chain).map((r) => JSON.stringify(r.chain))).size, 1)
    assert.deepEqual([...new Set(w.records().filter((r) => r.chain).map((r) => r.chain.join()))], ['ana,fin'])
    // the provider's client now requires a person: a run without one is refused, not widened to the application
    w.provider.push(...sc.replies)
    const err = await cc.ccRunner.run(w.rt, agent, sc.prompt, { runConfig: runConfig(prov) }).then(() => null, (e) => e)
    assert.equal(cc.refusalOf(err).code, 'acting_required')
    await assert.rejects(cc.ccRunner.run(w.rt, agent, 'x', { context: { cc: 'nope' }, runConfig: runConfig(prov) }), TypeError)
    await assert.rejects(cc.ccRunner.run(w.rt, agent, 'x', { userToken: 'nope', runConfig: runConfig(prov) }), TypeError)
  } finally {
    await w.close()
  }
})

test('without a person the application principal is used', async () => {
  const sc = H.SCENARIOS.plain
  const w = new H.World(sc)
  try {
    const { error } = await attempt(w, sc, 'run')
    assert.equal(error, null)
    assert.deepEqual(w.records({ kind: 'decision' }).map((r) => r.chain), [['fin']])
  } finally {
    await w.close()
  }
})

test('the provider governs its client and refuses what it cannot', async () => {
  const w = new H.World()
  const other = new H.World()
  try {
    const raw = w.openai({ wrap: false })
    const prov = cc.governedModelProvider(w.rt, { client: raw })
    assert.equal(governedBy(raw), w.rt)
    assert.equal(prov.client, raw)
    assert.equal(cc.governedModelProvider(w.rt, { client: raw }).client, raw, 'twice: no change')
    assert.throws(() => cc.governedModelProvider(w.rt, { client: w.anthropic() }), (e) => e.code === 'unsupported_client')
    assert.throws(() => cc.governedModelProvider(w.rt, { client: other.openai() }), (e) => e.code === 'model_ungoverned')
    const m = await prov.getModel('openai/gpt-4o')
    assert.ok(m instanceof OpenAIChatCompletionsModel)
    assert.equal(m.ccRt, w.rt)
    await assert.rejects(prov.getModel('litellm/x'), (e) => e instanceof OpenAISDK.BadRequestError && e instanceof RefusedError)
    assert.ok(await prov.getModel(undefined), 'the SDK default model')
  } finally {
    await w.close()
    await other.close()
  }
})

test('REQUIRES hold; a missing item refuses unsupported_framework_version', async () => {
  const w = new H.World()
  try {
    const found = fw.checkRequires(NAME, cc.REQUIRES, { '@openai/agents': A })
    assert.ok(found['@openai/agents'])
    const factory = A.ToolGuardrailFunctionOutputFactory
    const saved = factory.rejectContent
    delete factory.rejectContent // seeded removal of a piece the glue relies on
    try {
      assert.throws(() => cc.governAgent(w.rt, new Agent({ name: 'a', model: H.OPENAI_MODEL })), (e) => e instanceof RefusedError && e.code === 'unsupported_framework_version' && /rejectContent/.test(e.missing) && e.integration === NAME)
    } finally { factory.rejectContent = saved }
  } finally {
    await w.close()
  }
})

// ---- local mode, switches, imports ----

test('local mode (rt null): everything comes back unchanged', async () => {
  const a = new Agent({ name: 'a', model: H.OPENAI_MODEL })
  assert.equal(cc.governAgent(null, a), a)
  const w = new H.World(null, { replies: [{ text: 'ok' }] })
  try {
    const model = new OpenAIChatCompletionsModel(w.openai({ wrap: false }), H.OPENAI_MODEL)
    const res = await cc.ccRunner.run(null, new Agent({ name: 'a', model }), 'hi', { runConfig: { tracingDisabled: true } })
    assert.equal(res.finalOutput, 'ok')
    assert.equal(w.ungoverned().length, 1)
    assert.deepEqual(w.records(), [])
    const local = cc.governedModelProvider(null, { client: w.openai({ wrap: false }) })
    assert.equal(governedBy(local.client), null)
  } finally {
    await w.close()
  }
})

test('G11: with the tool hooks off a withheld tool runs; with model wrapping off the provider is ungoverned', async () => {
  await H.fwSwitches({ CC_FW_TOOL_HOOKS: '0' }, async () => {
    const w = new H.World(H.SCENARIOS.tool_allowed)
    try {
      const agent = craftedAgent(w, [['delete_repo', { repo: 'r' }]], { tools: [fnTool(w, 'delete_repo', H.SCENARIOS.tool_withheld_by_reply_gate)] })
      await cc.ccRunner.run(w.rt, agent, 'go', { userToken: w.person })
      assert.deepEqual(w.executed, ['delete_repo'])
    } finally { await w.close() }
  })
  await H.fwSwitches({ CC_FW_WRAP_MODELS: '0' }, async () => {
    const sc = H.SCENARIOS.tool_allowed
    const w = new H.World(sc)
    try {
      const { error } = await attempt(w, sc, 'run', { prov: provider(w, { wrap: false }) })
      assert.ok((await w.check(sc, { executed: w.executed, error })).some((p) => /ungoverned provider requests: 2/.test(p)))
    } finally { await w.close() }
  })
})

test('the module imports no SDK until used', () => {
  const { execFileSync } = require('node:child_process')
  const out = execFileSync(process.execPath, ['-e', "const m = require('./embedded-openai-agents.js'); const o = {}; if (m.governAgent(null, o) !== o) throw new Error('x'); console.log(Object.keys(require.cache).some((k) => /node_modules[\\\\/]+@openai/.test(k)))"], { cwd: path.join(here, '..', '..'), env: { ...process.env, NODE_PATH: '' } })
  assert.equal(String(out).trim(), 'false')
})

test('markers: nothing of the prompt, tool arguments, tool output or thread id is uploaded', async () => {
  const sc = H.SCENARIOS.markers
  for (const mode of MODES) {
    const w = new H.World(sc)
    try {
      const { error } = await attempt(w, sc, mode, { conversationId: sc.thread })
      assert.equal(error, null)
      assert.deepEqual(await w.markerHits(), Object.fromEntries(Object.keys(H.MARKERS).map((k) => [k, 0])))
    } finally { await w.close() }
  }
})
