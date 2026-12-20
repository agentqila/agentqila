// The Vercel AI SDK under the embedded runtime (C3 R5, Task 11): the real `ai` and `@ai-sdk/*` packages (installed here at
// the planning versions in package.json), the fake provider and control plane of fw-harness, no mocks of the framework.
//   cd sdk/nodejs/test/frameworks && npm install && node --test ai-sdk.test.mjs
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
const cc = require('../../embedded-ai-sdk.js')
const fw = require('../../embedded-frameworks.js')
const { RefusedError } = require('../../embedded.js')
const H = require('../fw-harness.js')

const { generateText, streamText, tool, jsonSchema, stepCountIs, wrapLanguageModel } = await import('ai')
const { createAnthropic } = await import('@ai-sdk/anthropic')
const { createOpenAI } = await import('@ai-sdk/openai')

const FAMILIES = ['anthropic', 'openai']
const MODES = ['generateText', 'streamText']
const SCENARIOS = Object.values(H.SCENARIOS).filter((s) => !['direct_invocation', 'resume_after_revoke', 'lost_identity_thread'].includes(s.name))
const REFUSED_TEXT = (code) => `AgentQila refused this tool call (${code}).`

// ---- builders ----

async function provider(w, family, extra = {}) {
  return family === 'anthropic'
    ? cc.governedAnthropic(w.rt, { apiKey: 'sk-ant-fw', baseURL: `${H.ANTH_URL}/v1`, fetch: w.fetch, ...extra })
    : cc.governedOpenAI(w.rt, { apiKey: 'sk-fw', baseURL: H.OPENAI_URL, fetch: w.fetch, ...extra })
}

const rawModel = (prov, family) => (family === 'anthropic' ? prov(H.ANTH_MODEL) : prov.chat(H.OPENAI_MODEL))
async function modelFor(w, family, binding = {}, extra = {}) {
  return cc.governedModel(w.rt, rawModel(await provider(w, family, extra), family), binding)
}

function aiTools(w, keys, sc = null, extra = {}) {
  return Object.fromEntries(keys.map((key) => [key, tool({
    description: H.TOOLS[key].description, inputSchema: jsonSchema(H.TOOLS[key].parameters),
    execute: async (args) => w.runTool(key, args, sc), ...extra,
  })]))
}

/** Every `actingAs` scope entered while the test runs. */
function spyScopes(w) {
  const scopes = []
  const orig = w.rt.actingAs.bind(w.rt)
  w.rt.actingAs = (acting, fn) => { scopes.push(acting); return orig(acting, fn) }
  return scopes
}

/** Governed attempts: every `rt.begin` (an attempt the runtime was asked to decide, sent or refused). */
function countBegins(w) {
  const counter = { n: 0 }
  const orig = w.rt.begin.bind(w.rt)
  w.rt.begin = async (...args) => { counter.n += 1; return orig(...args) }
  return counter
}

async function digestOf(w, thread) {
  try { return await w.rt.actingAs({ userToken: w.person }, () => w.rt.conversationId('ai-sdk', thread)) } catch { return null }
}

/** One call in `mode`; resolves { error, result, steps, tools } where `error` is what the call (or the stream) raised. */
async function drive(mode, args) {
  if (mode === 'generateText') {
    try {
      const result = await generateText(args)
      return { error: null, result, steps: result.steps, text: result.text }
    } catch (error) { return { error } }
  }
  let error = null
  const parts = []
  const r = streamText({ ...args, onError: ({ error: e }) => { error = error || e } })
  try {
    for await (const part of r.fullStream) { parts.push(part); if (part.type === 'error') error = error || part.error }
    const steps = await r.steps
    return { error, result: r, steps, parts, text: await r.text }
  } catch (e) { return { error: error || e, parts } }
}

const toolErrors = (steps) => (steps || []).flatMap((s) => s.content.filter((c) => c.type === 'tool-error'))
const toolResults = (steps) => (steps || []).flatMap((s) => s.content.filter((c) => c.type === 'tool-result'))

/** Play one scenario with the governed model and tools. */
async function play(sc, family, mode, { binding = null, toolExtra = {} } = {}) {
  const w = new H.World(sc)
  const scopes = spyScopes(w)
  const person = sc.person ? w.person : null
  const during = sc.during || {}
  const digest = sc.person && !sc.setup ? await digestOf(w, sc.thread) : null
  await w.applySetup(sc)
  let error = null
  let out = {}
  try {
    let model
    if (during.swap_model) {
      // a model whose provider nobody governed: refused before any request
      const plain = family === 'anthropic'
        ? createAnthropic({ apiKey: 'k', baseURL: `${H.ANTH_URL}/v1`, fetch: w.fetch })(H.ANTH_MODEL)
        : createOpenAI({ apiKey: 'k', baseURL: H.OPENAI_URL, fetch: w.fetch }).chat(H.OPENAI_MODEL)
      model = await cc.governedModel(w.rt, plain, {})
    } else {
      model = await modelFor(w, family, binding || { userToken: person, thread: sc.thread })
    }
    let tools = cc.governTools(w.rt, aiTools(w, sc.tools, sc, toolExtra))
    if (during.revoke_before_execute) {
      tools = Object.fromEntries(Object.entries(tools).map(([k, t]) => [k, { ...t, execute: async (i, o) => { await w.revoke(...during.revoke_before_execute); return t.execute(i, o) } }]))
    }
    out = await drive(mode, { model, tools, stopWhen: stepCountIs(5), prompt: sc.prompt, maxRetries: 3 })
    error = out.error
  } catch (e) { error = e }
  return { w, scopes, digest, ...out, error }
}

// ---- step 0 ----

test('step 0: the middleware specification follows the installed @ai-sdk/provider major', () => {
  assert.equal(cc.internals.specFor('3.0.9'), 'v3')
  assert.equal(cc.internals.specFor('4.0.33'), 'v4')
  for (const v of ['2.0.1', '5.0.0', '', null, 'x']) {
    assert.throws(() => cc.internals.specFor(v), (e) => e instanceof RefusedError && e.code === 'unsupported_framework_version' && e.status === 400, String(v))
  }
  assert.equal(cc.internals.middlewareSpec(), 'v4', 'ai 7 here')
})

test('step 0: the provider fetch reaches every model the provider makes (the marker)', async () => {
  for (const family of FAMILIES) {
    const w = new H.World(H.SCENARIOS.plain)
    const prov = await provider(w, family)
    const m = rawModel(prov, family)
    assert.equal(typeof m.config.fetch, 'function')
    assert.notEqual(m.config.fetch, w.fetch, 'the governed fetch, not the one underneath')
    assert.ok(cc.internals.fetches.get(m.config.fetch).rt === w.rt)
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
          const bad = await w.check(sc, { executed: w.executed, error, family })
          assert.deepEqual(bad, [])
          if (sc.expect.model_refusal) assert.ok(error instanceof RefusedError)
          if (mode === 'streamText' && w.provider.requests.length) assert.ok(w.provider.requests.every((r) => r.stream), 'every provider request streams')
          if (mode === 'generateText' && w.provider.requests.length) assert.ok(w.provider.requests.every((r) => !r.stream))
          // one run per invocation: the same for every call and execute record
          const runs = new Set(w.records().map((r) => r.run_id).filter(Boolean))
          assert.ok(runs.size <= 1, `runs: ${[...runs]}`)
          for (const r of runs) assert.match(r, /^fw_[0-9a-f]{32}$/)
          if (sc.person && !(sc.during && sc.during.swap_model)) assert.ok(scopes.some((s) => s.userToken === w.person), 'the person is bound')
          if (digest && !(sc.during && sc.during.swap_model)) assert.ok(scopes.some((s) => s.conversation === digest), 'the thread digest is the conversation')
          assert.ok(!scopes.some((s) => s.conversation === sc.thread), 'the thread id itself is never a conversation')
        } finally {
          await w.close()
        }
      })
    }
  }
}

test('a withheld tool call that reaches execute is a tool-error with the refusal text (revoked before it runs)', async () => {
  for (const family of FAMILIES) for (const mode of MODES) {
    const sc = H.SCENARIOS.tool_allowed
    const w = new H.World({ ...sc, replies: sc.replies })
    try {
      const model = await modelFor(w, family, { userToken: w.person })
      const governed = Object.fromEntries(Object.entries(cc.governTools(w.rt, aiTools(w, sc.tools, sc))).map(([k, t]) => [k, { ...t, execute: async (i, o) => { await w.revoke('search_docs'); return t.execute(i, o) } }]))
      const out = await drive(mode, { model, tools: governed, stopWhen: stepCountIs(5), prompt: sc.prompt })
      assert.equal(out.error, null)
      const errs = toolErrors(out.steps)
      assert.equal(errs.length, 1)
      assert.match(errs[0].error.message, /^AgentQila refused this tool call \(\w+\)\.$/)
      assert.ok(errs[0].error instanceof RefusedError)
      assert.deepEqual(w.executed, [])
      assert.deepEqual(toolResults(out.steps), [])
    } finally { await w.close() }
  }
})

// ---- needsApproval + resume after revoke ----

for (const family of FAMILIES) {
  test(`needsApproval, resumed after revoke -> refused, never run / ${family}`, async () => {
    const sc = H.SCENARIOS.resume_after_revoke
    const w = new H.World(sc)
    try {
      const model = await modelFor(w, family, { userToken: w.person, thread: sc.thread })
      const tools = cc.governTools(w.rt, aiTools(w, sc.tools, sc, { needsApproval: true }))
      const first = await generateText({ model, tools, stopWhen: stepCountIs(5), prompt: sc.prompt })
      const request = first.content.find((c) => c.type === 'tool-approval-request')
      assert.ok(request, 'paused for approval')
      assert.deepEqual(w.executed, [])
      const run = new Set(w.records().map((r) => r.run_id).filter(Boolean))
      assert.equal(run.size, 1)
      await w.revoke('search_docs') // the grant is withdrawn while the call waits
      const second = await generateText({
        model, tools, stopWhen: stepCountIs(5),
        messages: [{ role: 'user', content: sc.prompt }, ...first.response.messages, { role: 'tool', content: [{ type: 'tool-approval-response', approvalId: request.approvalId, approved: true }] }],
      })
      assert.deepEqual(w.executed, [], 'the tool body never ran')
      // the SDK answers the model with the refusal as the tool's error result
      assert.match(JSON.stringify(w.provider.requests.at(-1).body), /AgentQila refused this tool call/)
      const refused = w.records({ kind: 'tool_decision', direction: 'execute' })
      assert.ok(refused.some((r) => r.key === 'search_docs' && r.outcome !== 'allowed'), JSON.stringify(refused))
      // the resumed call keeps the run of the one that proposed the tool call
      const runs = new Set(w.records().map((r) => r.run_id).filter(Boolean))
      assert.equal(runs.size, 1, `one run across the resume: ${[...runs]}`)
      assert.deepEqual(await w.check(sc, { executed: w.executed, family, exactRequests: false }).then((b) => b.filter((x) => !/execute records|provider requests/.test(x))), [])
    } finally { await w.close() }
  })
}

// ---- retries ----

for (const family of FAMILIES) {
  for (const name of ['refused_model_call', 'control_plane_down_expired', 'placement_off']) {
    test(`maxRetries 3 and a refused call: one governed attempt, no provider request / ${name} / ${family}`, async () => {
      const sc = H.SCENARIOS[name]
      for (const mode of MODES) {
        const w = new H.World(sc)
        try {
          await w.applySetup(sc)
          const begins = countBegins(w)
          const model = await modelFor(w, family, { userToken: w.person })
          const out = await drive(mode, { model, prompt: sc.prompt, maxRetries: 3 })
          assert.ok(out.error instanceof RefusedError, `${mode}: ${out.error && out.error.constructor.name}`)
          assert.equal(out.error.code, sc.expect.model_refusal.code)
          assert.equal(begins.n, 1, `${mode}: governed attempts`)
          assert.equal(w.provider.requests.length, 0)
        } finally { await w.close() }
      }
    })
  }
}

// ---- abort mid-stream ----

/** The provider's fetch, its stream arriving a chunk every 15 ms (so a caller can break it off). */
function slowFetch(inner) {
  return async (input, init) => {
    const res = await inner(input, init)
    const reader = res.body.getReader()
    const body = new ReadableStream({
      pull: async (ctrl) => {
        await new Promise((r) => setTimeout(r, 15))
        const { done, value } = await reader.read()
        if (done) ctrl.close(); else ctrl.enqueue(value)
      },
      cancel: (reason) => reader.cancel(reason),
    })
    return new Response(body, { status: res.status, headers: res.headers })
  }
}

for (const family of FAMILIES) {
  test(`abort mid-stream closes the call with partial usage / ${family}`, async () => {
    const w = new H.World(null, { replies: [{ text: 'one two three four five six seven eight nine ten', usage: { input: 30, output: 20 } }] })
    try {
      const model = await modelFor(w, family, {}, { fetch: slowFetch(w.fetch) })
      const ctl = new AbortController()
      const r = streamText({ model, prompt: 'count', abortSignal: ctl.signal, onError: () => {} })
      let seen = 0
      try {
        for await (const part of r.fullStream) {
          if (part.type === 'text-delta' && ++seen === 1) ctl.abort()
        }
      } catch { /* an aborted stream may end with the abort */ }
      await new Promise((resolve) => setTimeout(resolve, 150))
      await w.flush()
      const usage = w.records({ kind: 'usage' })
      // closed on what was seen: Anthropic reports usage at the start of a stream, OpenAI only in its last chunk (none seen)
      assert.ok(usage.every((u) => u.partial === true), JSON.stringify(usage))
      if (family === 'anthropic') assert.equal(usage.length, 1)
      assert.equal(w.records({ kind: 'decision' }).length, 1, 'the call was closed and recorded: ' + JSON.stringify(w.records().map((r) => r.kind)))
      assert.deepEqual(w.ungoverned(), [])
    } finally { await w.close() }
  })
}

// ---- the Mastra-style recipe (model only) ----

test('recipe: a Mastra-style agent built on governedAnthropic / governedOpenAI (its model calls are governed; its tools are the app\'s)', async () => {
  // Mastra's Agent takes an AI SDK model and calls generateText / streamText with it; this stand-in does the same
  class MastraStyleAgent {
    constructor({ name, instructions, model }) { Object.assign(this, { name, instructions, model }) }
    generate(prompt) { return generateText({ model: this.model, system: this.instructions, prompt }) }
    stream(prompt) { return streamText({ model: this.model, system: this.instructions, prompt }) }
  }
  for (const family of FAMILIES) {
    const sc = H.SCENARIOS.plain
    const w = new H.World(null, { replies: [{ text: 'Hi there.' }, { text: 'Hi there.' }] })
    try {
      const prov = await provider(w, family)
      const agent = new MastraStyleAgent({ name: 'a', instructions: 'be brief', model: rawModel(prov, family) })
      const out = await agent.generate(sc.prompt)
      assert.equal(out.text, 'Hi there.')
      const s = agent.stream(sc.prompt)
      let text = ''
      for await (const t of s.textStream) text += t
      assert.equal(text, 'Hi there.')
      assert.equal(w.provider.requests.length, 2)
      assert.deepEqual(w.ungoverned(), [])
      assert.equal(w.decisions().length, 2, 'both calls have a decision summary')
      // the provider's own settings.fetch is the function underneath, never bypassed
      assert.ok(w.provider.requests.every((r) => r.requestId))
    } finally { await w.close() }
  }
})

// ---- refusals at attach ----

test('governedModel refuses what the runtime did not build, what is not chat completions, another runtime\'s', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  const w2 = new H.World(H.SCENARIOS.plain)
  const refused = async (p, code) => assert.rejects(p, (e) => e instanceof RefusedError && e.code === code && e.status === 400, code)
  try {
    await refused(cc.governedModel(w.rt, 'anthropic/claude-haiku-4-5', {}), 'model_ungoverned')
    await refused(cc.governedModel(w.rt, createAnthropic({ apiKey: 'k', fetch: w.fetch })(H.ANTH_MODEL), {}), 'model_ungoverned')
    await refused(cc.governedModel(w.rt, createOpenAI({ apiKey: 'k', fetch: w.fetch }).chat(H.OPENAI_MODEL), {}), 'model_ungoverned')
    await refused(cc.governedModel(w.rt, rawModel(await provider(w2, 'anthropic'), 'anthropic'), {}), 'model_ungoverned')
    // a Responses-API model that carries a governed fetch (taken from a governed chat model)
    const chat = rawModel(await provider(w, 'openai'), 'openai')
    const responses = createOpenAI({ apiKey: 'k', fetch: chat.config.fetch }).responses(H.OPENAI_MODEL)
    await refused(cc.governedModel(w.rt, responses, {}), 'unsupported_client')
    const dflt = createOpenAI({ apiKey: 'k', fetch: chat.config.fetch })(H.OPENAI_MODEL)
    await refused(cc.governedModel(w.rt, dflt, {}), 'unsupported_client')
    // governedOpenAI exposes .chat only
    const prov = await provider(w, 'openai')
    assert.deepEqual(Object.keys(prov).sort(), ['chat', 'languageModel', 'specificationVersion'])
    assert.equal(prov.responses, undefined)
    assert.equal(typeof prov, 'object', 'not callable: the default model of openai(...) is the Responses API')
    assert.equal(prov.languageModel('x').provider, 'openai.chat')
    await assert.rejects(cc.governedAnthropic(w.rt, { fetch: 'no' }), TypeError)
  } finally { await w.close(); await w2.close() }
})

test('a model governed on the wrong spec / swapped inner model is refused per call (FM3)', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  try {
    const raw = rawModel(await provider(w, 'anthropic'), 'anthropic')
    const model = await cc.governedModel(w.rt, raw, {})
    raw.config.fetch = w.fetch // the provider's fetch swapped after attach: the next call refuses
    const out = await drive('generateText', { model, prompt: 'hi' })
    assert.ok(out.error instanceof RefusedError && out.error.code === 'model_ungoverned', String(out.error))
    assert.equal(w.provider.requests.length, 0)
  } finally { await w.close() }
})

// ---- tools ----

test('governTools: client-side and provider tools pass untouched; execute tools are copies; the input is not changed', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  try {
    const clientSide = tool({ description: 'asks the user', inputSchema: jsonSchema({ type: 'object', properties: {} }) })
    const providerTool = { type: 'provider', id: 'anthropic.web_search_20250305', args: {} }
    const exec = aiTools(w, ['search_docs'], null).search_docs
    const original = exec.execute
    const out = cc.governTools(w.rt, { ask_user: clientSide, web: providerTool, search_docs: exec })
    assert.equal(out.ask_user, clientSide)
    assert.equal(out.web, providerTool)
    assert.notEqual(out.search_docs, exec)
    assert.equal(exec.execute, original)
    assert.equal(cc.governTools(w.rt, out).search_docs, out.search_docs, 'idempotent')
    const other = new H.World(H.SCENARIOS.plain)
    assert.throws(() => cc.governTools(other.rt, out), (e) => e instanceof RefusedError && e.code === 'tool_ungoverned')
    await other.close()
    assert.throws(() => cc.governTools(w.rt, [exec]), TypeError)
    assert.throws(() => cc.governTools(w.rt, {}, { run: 3 }), TypeError)
  } finally { await w.close() }
})

test('governTools: a direct call of a withheld tool is refused with the refusal text and an execute record', async () => {
  const sc = H.SCENARIOS.direct_invocation
  const w = new H.World(sc)
  try {
    const tools = cc.governTools(w.rt, aiTools(w, sc.tools, sc), { userToken: w.person })
    await assert.rejects(tools.delete_repo.execute({ repo: 'acme/api' }, { toolCallId: 'x', messages: [] }), (e) => {
      assert.ok(e instanceof RefusedError)
      assert.match(e.message, /^AgentQila refused this tool call \(\w+\)\.$/)
      return true
    })
    assert.deepEqual(await w.check(sc, { executed: w.executed }), [])
  } finally { await w.close() }
})

test('governTools: a streaming (async generator) tool keeps streaming; a plain tool that returns a stream yields its last value', async () => {
  const w = new H.World(H.SCENARIOS.plain)
  try {
    const gen = tool({ description: 'd', inputSchema: jsonSchema({ type: 'object', properties: {} }), async *execute() { w.runTool('search_docs'); yield 'a'; yield 'b' } })
    const plain = tool({ description: 'd', inputSchema: jsonSchema({ type: 'object', properties: {} }), execute() { return (async function* () { yield 1; yield 2 })() } })
    const t = cc.governTools(w.rt, { search_docs: gen, other: plain })
    const seen = []
    for await (const v of t.search_docs.execute({}, { toolCallId: 'c1', messages: [] })) seen.push(v)
    assert.deepEqual(seen, ['a', 'b'])
    assert.equal(await t.other.execute({}, { toolCallId: 'c2', messages: [] }), 2)
  } finally { await w.close() }
})

test('governTools: a tool refused for a person with no person in scope (requireActing) is not run', async () => {
  const sc = H.SCENARIOS.tool_allowed
  const w = new H.World(sc)
  try {
    const model = await modelFor(w, 'anthropic', { userToken: w.person })
    const tools = cc.governTools(w.rt, aiTools(w, sc.tools, sc))
    const out = await drive('generateText', { model, tools, stopWhen: stepCountIs(5), prompt: sc.prompt })
    assert.equal(out.error, null)
    assert.deepEqual(w.executed, ['search_docs'])
    // the same tool called by a different step with no record of who proposed it: only the explicit binding or ambient scope speaks
    const bare = await w.rt.actingAs({ userToken: w.person }, () => tools.search_docs.execute({}, { toolCallId: 'unseen', messages: [] }))
    assert.equal(bare, w.toolOutput('search_docs', sc))
    assert.equal(w.records({ kind: 'tool_decision', direction: 'execute' }).filter((r) => r.outcome === 'allowed').length, 2)
  } finally { await w.close() }
})

// ---- identity and runs ----

test('a person bound per call through providerOptions.cc; the requirement of a person is sticky', async () => {
  const sc = H.SCENARIOS.plain
  const w = new H.World(sc)
  try {
    const scopes = spyScopes(w)
    const prov = await provider(w, 'anthropic')
    const model = await cc.governedModel(w.rt, rawModel(prov, 'anthropic'), {})
    const a = await generateText({ model, prompt: 'one', providerOptions: { cc: { userToken: w.person, project: null } } })
    assert.equal(a.text, 'Hello.')
    assert.ok(scopes.some((s) => s.userToken === w.person))
    // after a person was bound once, a call with none is refused acting_required
    const out = await drive('generateText', { model, prompt: 'two', maxRetries: 3 })
    assert.ok(out.error instanceof RefusedError && out.error.code === 'acting_required', String(out.error && out.error.code))
    assert.equal(w.provider.requests.length, 1)
  } finally { await w.close() }
})

test('one run per generateText / streamText; the next call with the same prompt is a new run; an explicit run is kept', async () => {
  const sc = H.SCENARIOS.tool_allowed
  for (const mode of MODES) {
    const w = new H.World(null, { replies: [...sc.replies, ...sc.replies, ...sc.replies] })
    try {
      const model = await modelFor(w, 'anthropic', { userToken: w.person })
      const tools = cc.governTools(w.rt, aiTools(w, sc.tools, sc))
      const runOf = (before) => new Set(w.records().slice(before).map((r) => r.run_id).filter(Boolean))
      const n0 = w.records().length
      assert.equal((await drive(mode, { model, tools, stopWhen: stepCountIs(5), prompt: sc.prompt })).error, null)
      const first = runOf(n0)
      const n1 = w.records().length
      assert.equal((await drive(mode, { model, tools, stopWhen: stepCountIs(5), prompt: sc.prompt })).error, null)
      const second = runOf(n1)
      assert.equal(first.size, 1); assert.equal(second.size, 1)
      assert.notEqual([...first][0], [...second][0], 'a new call is a new run')
      const fixed = await cc.governedModel(w.rt, rawModel(await provider(w, 'anthropic'), 'anthropic'), { run: 'my-run-1' })
      const n2 = w.records().length
      await drive(mode, { model: fixed, prompt: 'hi' })
      assert.deepEqual([...runOf(n2)], ['my-run-1'])
    } finally { await w.close() }
  }
})

test('local mode (no runtime): providers, model and tools come back plain', async () => {
  const tools = { t: { execute() {} } }
  assert.equal(cc.governTools(null, tools), tools)
  const a = await cc.governedAnthropic(null, { apiKey: 'k' })
  const m = a(H.ANTH_MODEL)
  assert.equal(await cc.governedModel(null, m), m)
  const o = await cc.governedOpenAI(null, { apiKey: 'k' })
  assert.equal(typeof o, 'function', 'the plain provider')
})

test('the thread id never leaves the process: the conversation is its digest; markers stay out of the control plane', async () => {
  const sc = H.SCENARIOS.markers
  for (const family of FAMILIES) for (const mode of MODES) {
    const { w, error, scopes } = await play(sc, family, mode)
    try {
      assert.deepEqual(await w.check(sc, { executed: w.executed, error, family }), [])
      assert.ok(!scopes.some((s) => s.conversation === sc.thread))
    } finally { await w.close() }
  }
})

test('the G11 switch: tool hooks off lets the tool run (test-only), model governance stays', async () => {
  await H.fwSwitches({ CC_FW_TOOL_HOOKS: '0' }, async () => {
    const w = new H.World(H.SCENARIOS.plain)
    try {
      const t = cc.governTools(w.rt, aiTools(w, ['delete_repo'], null))
      await w.revoke('delete_repo')
      await t.delete_repo.execute({}, { toolCallId: 'k', messages: [] })
      assert.deepEqual(w.executed, ['delete_repo'])
    } finally { await w.close() }
  })
})

test('identity lost before the middleware (a worker that did not copy the async context): the explicit binding still speaks', async () => {
  const sc = H.SCENARIOS.lost_identity_thread
  for (const family of FAMILIES) for (const mode of MODES) {
    const w = new H.World(sc)
    const worker = H.outsideWorker()
    try {
      await worker.ready
      const model = await modelFor(w, family, { userToken: w.person, thread: sc.thread })
      const out = await worker.run(() => drive(mode, { model, prompt: sc.prompt }))
      assert.equal(out.error, null)
      assert.equal(w.provider.requests.length, 1)
      assert.deepEqual(w.ungoverned(), [])
      assert.ok(w.records({ kind: 'usage' }).length === 1 && w.records({ person: true }).length > 0 && w.records({ person: false }).length === 0, 'attributed to the person, not the application')
    } finally { await w.close() }
  }
})

test('the provider model used directly after a person was bound is refused acting_required (the latch is on the provider)', async () => {
  for (const family of FAMILIES) {
    const w = new H.World(H.SCENARIOS.plain)
    try {
      const raw = rawModel(await provider(w, family), family)
      await cc.governedModel(w.rt, raw, { userToken: w.person })
      const out = await drive('generateText', { model: raw, prompt: 'hi', maxRetries: 3 })
      assert.ok(out.error instanceof RefusedError && out.error.code === 'acting_required', String(out.error))
      assert.equal(w.provider.requests.length, 0)
    } finally { await w.close() }
  }
})
