'use strict'
/**
 * The Vercel AI SDK (`ai`) under the embedded runtime (C3 R5, Task 11; FM21). Thin glue over `embedded-frameworks`; it
 * decides nothing: model calls go through the runtime's governed `fetch`, tool verdicts come from the Rust core through
 * `rt.toolCall`.
 *
 *   const cc = require('context-compiler/embedded/ai-sdk')
 *   const anthropic = await cc.governedAnthropic(rt, { apiKey })           // createAnthropic with a governed fetch
 *   const model = await cc.governedModel(rt, anthropic('claude-haiku-4-5'), { userToken, thread })
 *   const tools = cc.governTools(rt, { search_docs: tool({ ... }) })
 *   await generateText({ model, tools, stopWhen: stepCountIs(5), prompt })
 *
 * - `governedAnthropic(rt, settings)` / `governedOpenAI(rt, settings)`: `createAnthropic` / `createOpenAI` with
 *   `fetch: governed fetch` (a settings.fetch you give is the function underneath). A refusal THROWS a `RefusedError` from
 *   `fetch` (not a 4xx/5xx Response), which the SDK's retry loop (it retries only retryable APICallErrors) does not retry:
 *   one governed attempt, no provider request. `governedOpenAI` exposes `.chat(...)` only (the Responses API cannot be
 *   governed). The packages are ESM-only, so these (and `governedModel`) are async.
 * - `governedModel(rt, model, binding)`: `wrapLanguageModel` with a middleware (spec `v3` for ai 6, `v4` for ai 7,
 *   from the installed `@ai-sdk/provider`; any other major is refused `unsupported_framework_version`) that enters
 *   `rt.actingAs` (person, project, run, conversation) around `doGenerate` / `doStream` and every read of the stream. A
 *   model whose provider was not built by `governed*` (a marker on the provider's fetch), a string model id and an
 *   `openai.responses(...)` model are refused. Apply it to the model the provider made, before any other wrapping.
 * - `governTools(rt, tools)`: each tool's `execute` asks the core first; a refusal throws RefusedError whose message is the
 *   refusal text (the SDK records a `tool-error`, the model sees the text). Tools without `execute` (client-side tools,
 *   provider-defined tools) pass untouched: they run in the client, outside this process.
 *
 * Run: one run per `generateText` / `streamText`. The SDK has no call id, so a step whose prompt ends in a user message
 * starts a run and a step that continues a prompt this middleware saw (it ends in tool results) keeps its run (an
 * approval resumed in a later call too); the comparison is by local hashes, never uploaded. `binding.run` overrides.
 * A tool's person, project, conversation and run are those of the model call that proposed it (by `toolCallId`).
 */
const crypto = require('node:crypto')
const path = require('node:path')
const fs = require('node:fs')
const { pathToFileURL } = require('node:url')
const fw = require('./embedded-frameworks')
const { refusalOfResponse } = require('./embedded')

const NAME = 'ai-sdk'
const MARK = Symbol.for('context-compiler.embedded.ai-sdk.governed')
const CALLS_MAX = 4096
const CHAIN_MAX = 4096
const CHAIN_LOOKBACK = 6

/** FM27: what the integration touches. */
const REQUIRES = ['ai:wrapLanguageModel']
const PROVIDER_REQUIRES = { anthropic: '@ai-sdk/anthropic:createAnthropic', openai: '@ai-sdk/openai:createOpenAI' }

// ---- loading the ESM-only packages ----

const loaded = new Map()
/** `import()` of the package found the way `require` finds it (so NODE_PATH and the application's node_modules count). */
async function esm(pkg) {
  if (!loaded.has(pkg)) {
    let file
    try { file = require.resolve(pkg) } catch {
      throw fw.refuse(null, 'unsupported_framework_version', 400, `${NAME}: ${pkg} is not installed`, { missing: pkg, integration: NAME })
    }
    loaded.set(pkg, import(pathToFileURL(file).href))
  }
  return loaded.get(pkg)
}

function packageVersion(pkg) {
  try {
    let dir = path.dirname(require.resolve(pkg))
    for (let k = 0; k < 6; k++) {
      const f = path.join(dir, 'package.json')
      if (fs.existsSync(f)) {
        const j = JSON.parse(fs.readFileSync(f, 'utf8'))
        if (j.name === pkg) return j.version
      }
      dir = path.dirname(dir)
    }
  } catch { /* not installed */ }
  return null
}

/** Step 0: the language-model middleware specification of the installed `@ai-sdk/provider` major (3 = ai 6 = `v3`,
 * 4 = ai 7 = `v4`); anything else refuses `unsupported_framework_version`. */
function specFor(version) {
  const m = /^(\d+)\./.exec(String(version || ''))
  const spec = m ? { 3: 'v3', 4: 'v4' }[Number(m[1])] : undefined
  if (!spec) {
    throw fw.refuse(null, 'unsupported_framework_version', 400, `${NAME}: @ai-sdk/provider ${version || '(not installed)'} has no middleware specification this integration supports (v3: ai 6, v4: ai 7)`, { missing: '@ai-sdk/provider middleware spec', integration: NAME })
  }
  return spec
}
const middlewareSpec = () => specFor(packageVersion('@ai-sdk/provider'))

// ---- governed providers ----

/** governed fetch -> { rt, family, state: { requireActing }, chat }  (the marker of a provider built here) */
const fetches = new WeakMap()
/** toolCallId -> { binding, run }: who the model call that proposed a tool call acted for */
const calls = new Map()
/** local prefix hashes of prompts seen -> run */
const chain = new Map()

function capped(map, max, key, value) {
  map.delete(key)
  map.set(key, value)
  while (map.size > max) map.delete(map.keys().next().value)
}

function governFetch(rt, family, underlying, chat) {
  const state = { requireActing: false }
  let plain = null
  let strict = null
  const governed = async (input, init) => {
    const one = state.requireActing
      ? (strict = strict || rt.fetch(family, { fetch: underlying, requireActing: true }))
      : (plain = plain || rt.fetch(family, { fetch: underlying }))
    const res = await one(input, init)
    const refused = refusalOfResponse(res)
    if (refused) {
      try { if (res.body) res.body.cancel().catch(() => {}) } catch { /* nothing to release */ }
      throw withRealStatus(refused)
    }
    return res
  }
  fetches.set(governed, { rt, family, state, chat })
  return governed
}

/** The refusal with its real status: the governed fetch answers a status nobody retries (408, 429, 5xx become 403) and
 * keeps the real one in `x-cc-refused-status`. */
function withRealStatus(refusal) {
  const h = [...(refusal.headers || refusal.refusalHeaders || [])].find(([k]) => String(k).toLowerCase() === 'x-cc-refused-status')
  const status = h ? Number(h[1]) : NaN
  return Number.isInteger(status) && status !== refusal.status ? Object.assign(Object.create(refusal), { status }) : refusal
}

function checkSettings(settings, what) {
  if (settings == null) return {}
  if (typeof settings !== 'object' || Array.isArray(settings)) throw new TypeError(`${what}: settings must be an object`)
  if (settings.fetch != null && typeof settings.fetch !== 'function') throw new TypeError(`${what}: settings.fetch must be a function`)
  return settings
}

/** `createAnthropic(settings)` with a governed `fetch` (your `settings.fetch` is the function underneath). Local mode
 * (`rt` null): the plain provider. */
async function governedAnthropic(rt, settings = {}) {
  const s = checkSettings(settings, 'governedAnthropic')
  const mod = await esm('@ai-sdk/anthropic')
  fw.checkRequires(NAME, [PROVIDER_REQUIRES.anthropic], { '@ai-sdk/anthropic': mod })
  if (rt == null) return fw.localPassthrough(mod.createAnthropic(s), 'governedAnthropic')
  return mod.createAnthropic({ ...s, fetch: governFetch(rt, 'anthropic', s.fetch || undefined, null) })
}

/** `createOpenAI(settings)` with a governed `fetch`, exposing `.chat(modelId)` only: the default `openai(...)` model and
 * `.responses(...)` use the Responses API, which the runtime cannot govern. Local mode (`rt` null): the plain provider. */
async function governedOpenAI(rt, settings = {}) {
  const s = checkSettings(settings, 'governedOpenAI')
  const mod = await esm('@ai-sdk/openai')
  fw.checkRequires(NAME, [PROVIDER_REQUIRES.openai], { '@ai-sdk/openai': mod })
  if (rt == null) return fw.localPassthrough(mod.createOpenAI(s), 'governedOpenAI')
  const chat = `${s.name || 'openai'}.chat`
  const full = mod.createOpenAI({ ...s, fetch: governFetch(rt, 'openai', s.fetch || undefined, chat) })
  return Object.freeze({
    specificationVersion: full.specificationVersion,
    chat: (id) => full.chat(id),
    languageModel: (id) => full.chat(id),
  })
}

// ---- the model ----

/** The provider's marker for `model`, else a refusal (FM3 / FM4). */
function checkModel(rt, model) {
  const fetchOf = model && typeof model === 'object' && model.config ? model.config.fetch : null
  const rec = typeof fetchOf === 'function' ? fetches.get(fetchOf) : null
  if (!rec) throw fw.refuse(rt, 'model_ungoverned', 400, 'the model was not built by governedAnthropic / governedOpenAI')
  if (rec.rt !== rt) throw fw.refuse(rt, 'model_ungoverned', 400, 'the model is governed by another runtime')
  if (rec.family === 'openai' && model.provider !== rec.chat) {
    throw fw.refuse(rt, 'unsupported_client', 400, 'only OpenAI chat completions can be governed: use governedOpenAI(rt).chat(modelId) (the Responses API and other endpoints are not governed)')
  }
  return rec
}

function checkBinding(opts, fnName) {
  if (opts == null || typeof opts !== 'object' || Array.isArray(opts)) throw new TypeError(`${fnName}: binding must be an object`)
  if (opts.run != null && typeof opts.run !== 'string') throw new TypeError(`${fnName}: binding.run must be a string`)
}

/** A Binding from the options; the per-call context is `providerOptions[contextKey]` of the call (default `cc`; never
 * sent to the provider: the SDK hands a provider only its own key). */
function makeBinding(opts, contextOf) {
  const { userToken = null, project = null, conversation = null, thread = null, contextKey = 'cc' } = opts
  return new fw.Binding({ userToken, project, conversation, thread, contextSource: contextKey ? contextOf(contextKey) : null })
}

const digest = (v) => crypto.createHash('sha256').update(JSON.stringify(v, (k, x) => (ArrayBuffer.isView(x) ? `bytes:${crypto.createHash('sha256').update(x).digest('hex')}` : x)) || '').digest('hex')
const prefixKey = (hashes, n) => crypto.createHash('sha256').update(hashes.slice(0, n).join(',')).digest('hex')

/** The run of one step: a prompt ending in a user message starts one; a prompt continuing one seen before (tool results,
 * an approval answer) keeps its run. */
function runOf(params, explicit) {
  const prompt = Array.isArray(params && params.prompt) ? params.prompt : []
  const hashes = prompt.map(digest)
  let run = explicit || null
  const last = prompt[prompt.length - 1]
  if (!run && last && last.role !== 'user' && last.role !== 'system') {
    for (let n = prompt.length - 1; n >= 1 && n >= prompt.length - CHAIN_LOOKBACK && !run; n--) run = chain.get(prefixKey(hashes, n)) || null
  }
  run = run || fw.newRunId()
  if (prompt.length) capped(chain, CHAIN_MAX, prefixKey(hashes, prompt.length), run)
  return run
}

/** The binding with its conversation resolved once (the thread's digest), so a stream's many reads do not each ask the core. */
async function pinned(rt, binding, run) {
  if (binding.conversation != null || binding.thread == null) return binding
  let conversation = null
  try { conversation = await binding.scope(rt, NAME, run, () => fw.conversationFor(rt, NAME, binding.thread)) } catch { conversation = null }
  return new fw.Binding({ userToken: binding.userToken, project: binding.project, conversation })
}

function noteToolCalls(parts, who) {
  for (const p of parts || []) {
    if (p && p.type === 'tool-call' && typeof p.toolCallId === 'string') capped(calls, CALLS_MAX, p.toolCallId, who)
  }
}

/** `stream` whose every read and cancel runs inside the binding's scope. */
function scopedStream(rt, who, stream) {
  const reader = stream.getReader()
  return new ReadableStream({
    pull: (ctrl) => who.binding.scope(rt, NAME, who.run, async () => {
      const { done, value } = await reader.read()
      if (done) { ctrl.close(); return }
      noteToolCalls([value], who)
      ctrl.enqueue(value)
    }),
    cancel: (reason) => who.binding.scope(rt, NAME, who.run, () => reader.cancel(reason)),
  })
}

/** Govern an AI SDK language model: `wrapLanguageModel` with a middleware that checks the model's provider is one built by
 * `governed*`, enters the binding (person, project, run, conversation) around the call and the stream's reads, and notes
 * which run proposed each tool call. `binding`: `userToken`, `project`, `conversation`, `thread` (static), `run`,
 * `contextKey` (default `'cc'`: `providerOptions.cc` of a call may hold `userToken`, `project`, `conversation`,
 * `thread`; `null` turns it off). Apply it first, to the model the provider made. Local mode (`rt` null): the model. */
async function governedModel(rt, model, binding = {}) {
  checkBinding(binding, 'governedModel')
  if (rt == null) return fw.localPassthrough(model, 'governedModel')
  const rec = checkModel(rt, model)
  const ai = await esm('ai')
  fw.checkRequires(NAME, REQUIRES, { ai })
  const spec = middlewareSpec()
  const base = makeBinding(binding, (key) => (providerOptions) => (providerOptions && typeof providerOptions === 'object' ? providerOptions[key] : null))
  if (base.userToken != null) rec.state.requireActing = true

  const prepare = (params) => {
    const resolved = base.resolve(params && params.providerOptions)
    if (resolved.userToken != null) rec.state.requireActing = true // the requirement of a person is gained, never lost
    return resolved
  }
  const enter = async (inner, params) => {
    checkModel(rt, inner)
    const run = runOf(params, binding.run)
    const resolved = prepare(params)
    return { binding: await pinned(rt, resolved, run), run }
  }
  const middleware = {
    specificationVersion: spec,
    wrapGenerate: async ({ doGenerate, params, model: inner }) => {
      const who = await enter(inner, params)
      const result = await who.binding.scope(rt, NAME, who.run, () => doGenerate())
      noteToolCalls(result && result.content, who)
      return result
    },
    wrapStream: async ({ doStream, params, model: inner }) => {
      const who = await enter(inner, params)
      const result = await who.binding.scope(rt, NAME, who.run, () => doStream())
      return { ...result, stream: scopedStream(rt, who, result.stream) }
    },
  }
  return ai.wrapLanguageModel({ model, middleware })
}

// ---- tools ----

const isAsyncGeneratorFunction = (f) => Object.prototype.toString.call(f) === '[object AsyncGeneratorFunction]'
const isAsyncIterable = (x) => x != null && typeof x[Symbol.asyncIterator] === 'function'

/** Wrap each tool's `execute` so the core is asked first (a tool with no verdict never runs). A refusal throws a
 * RefusedError whose message is the refusal text; the SDK turns it into a `tool-error`. Answers a new object with the same
 * keys (the tools you pass are not changed); tools without `execute` (client-side and provider-defined tools) are passed
 * on as they are. `opts`: as `governedModel` (a binding of its own; else the person, project and conversation of the
 * model call that proposed the tool call, by `toolCallId`; `providerOptions` is not seen here, `experimental_context[contextKey]` is). */
function governTools(rt, tools, opts = {}) {
  checkBinding(opts, 'governTools')
  if (tools == null || typeof tools !== 'object' || Array.isArray(tools)) throw new TypeError('governTools: tools must be an object of tools by name')
  if (rt == null) return fw.localPassthrough(tools, 'governTools')
  const base = makeBinding(opts, (key) => (ctx) => (ctx && typeof ctx === 'object' ? ctx[key] : null))
  const out = {}
  for (const [name, tool] of Object.entries(tools)) {
    if (!tool || typeof tool !== 'object' || typeof tool.execute !== 'function') { out[name] = tool; continue }
    if (tool.execute[MARK] === rt) { out[name] = tool; continue }
    if (tool.execute[MARK]) throw fw.refuse(rt, 'tool_ungoverned', 400, 'the tool is already governed by another runtime')
    const inner = tool.execute
    const allow = async (options) => {
      const proposed = options && typeof options.toolCallId === 'string' ? calls.get(options.toolCallId) : null
      const own = base.resolve(options && options.experimental_context)
      const was = proposed ? proposed.binding : null
      const binding = new fw.Binding({
        userToken: own.userToken ?? (was && was.userToken), project: own.project ?? (was && was.project),
        conversation: own.conversation ?? (was && was.conversation), thread: own.conversation == null ? own.thread : null,
      })
      const person = binding.userToken != null
      const run = (proposed && proposed.run) || opts.run || null
      const check = await binding.scope(rt, NAME, run, () => fw.checkTool(rt, fw.toolKey(name), { requireActing: person }))
      if (check.allowed) return { binding, run }
      const err = fw.refuse(rt, check.code, 403, 'tool call refused', { tool: name })
      err.message = check.text
      throw err
    }
    let execute
    if (isAsyncGeneratorFunction(inner)) {
      execute = async function* (input, options) {
        const where = await allow(options)
        const scoped = (fn) => where.binding.scope(rt, NAME, where.run, fn)
        const it = (await scoped(() => inner.call(tool, input, options)))[Symbol.asyncIterator]()
        try {
          for (;;) {
            const step = await scoped(() => it.next())
            if (step.done) return step.value
            yield step.value
          }
        } finally {
          if (typeof it.return === 'function') await scoped(() => it.return()).catch(() => {})
        }
      }
    } else {
      execute = async function (input, options) {
        const where = await allow(options)
        const result = await where.binding.scope(rt, NAME, where.run, () => inner.call(tool, input, options))
        if (!isAsyncIterable(result)) return result
        let last
        for await (const part of result) last = part // a streamed result's final value is the output
        return last
      }
    }
    execute[MARK] = rt
    out[name] = Object.assign(Object.create(Object.getPrototypeOf(tool)), tool, { execute })
  }
  return out
}

module.exports = {
  REQUIRES, governedAnthropic, governedOpenAI, governedModel, governTools,
  internals: { specFor, middlewareSpec, runOf, chain, calls, fetches },
}
