'use strict'
/**
 * LangChain.js v1 + LangGraph.js under the embedded runtime (C3 R5, Task 5; FM2-FM12). Thin glue over
 * `embedded-frameworks`; the Python counterpart is context_compiler.embedded_langchain. It decides nothing: verdicts come
 * from the Rust core through `rt.toolCall`, model calls are the runtime's governed provider clients.
 *
 *   const cc = require('context-compiler/embedded/langchain')
 *   const model = cc.governChatModel(rt, new ChatAnthropic({ model: 'claude-haiku-4-5' }))
 *   const agent = createAgent({
 *     model, tools,
 *     middleware: [...yours, cc.governedMiddleware(rt, { userToken })],   // LAST (see "Order")
 *   })
 *   // a hand-built graph: cc.governTools(rt, tools, { userToken }) gives ToolNode tools that check before they run
 *
 * - `governChatModel(rt, model, { requireActing })`: `ChatAnthropic` / `ChatOpenAI` only (anything else, and the OpenAI
 *   Responses API, is refused `unsupported_client`). The model's SDK clients are `rt.wrap`ped in place, so a refused call
 *   raises the provider SDK's own status error, also `instanceof RefusedError`. The same object comes back.
 * - `governedMiddleware(rt, opts)`: `beforeAgent` mints the run (state `cc_run_id`; a new invocation is a new run, a
 *   resumed one keeps its run), `wrapModelCall` checks the model is governed by this runtime (FM3) and enters the
 *   binding (`rt.actingAs`: person, project, run, the digest of `configurable.thread_id`) around the call, `wrapToolCall`
 *   asks the core before the tool runs and answers a refusal as `ToolMessage({ status: 'error' })`.
 * - `governTools(rt, tools, opts)`: for a graph without the middleware (a raw `StateGraph` + `ToolNode`): each tool's
 *   `invoke` asks the core first.
 * - `refusalOf(err)`: the refusal behind an error, through `cause` (`createAgent` wraps what a middleware throws in a
 *   `MiddlewareError`).
 *
 * Order: LangChain makes the FIRST middleware the outermost, so only the innermost sees the model and tool a request
 * finally uses (`request.override`-style swaps by a middleware after yours). Put `governedMiddleware` last.
 */
const fw = require('./embedded-frameworks')
const { RefusedError, governedBy } = require('./embedded')

const NAME = 'langchain-js'
const MARK = Symbol.for('context-compiler.embedded.langchain.governed')
const STATE_KEY = 'cc_run_id'

/** FM27: what the integration touches. Provider-specific items are checked per model, only for the provider in use. */
const MIDDLEWARE_REQUIRES = [
  'langchain:createMiddleware',
  '@langchain/core/messages:ToolMessage',
  'zod:object',
]
const ANTHROPIC_REQUIRES = (m) => [
  ['ChatAnthropic.createClient', () => typeof m.createClient === 'function'],
  ['ChatAnthropic.streamingClient / batchClient', () => 'streamingClient' in m && 'batchClient' in m],
  ['ChatAnthropic.withConfig', () => typeof m.withConfig === 'function'],
]
const OPENAI_REQUIRES = (m) => [
  ['ChatOpenAI.completions / responses', () => m.completions && m.responses && typeof m.completions._getClientOptions === 'function' && typeof m.responses._getClientOptions === 'function'],
  ['ChatOpenAI._getClientOptions', () => typeof m._getClientOptions === 'function'],
  ['ChatOpenAI.withConfig', () => typeof m.withConfig === 'function'],
]
const REQUIRES = [...MIDDLEWARE_REQUIRES, 'ChatAnthropic:createClient (per model)', 'ChatOpenAI:completions (per model)']

const models = new WeakMap() // model -> { rt, family, requireActing }

// ---- the model's family and clients ----

function className(model) {
  const c = model && model.constructor
  if (!c) return null
  try { if (typeof c.lc_name === 'function') return String(c.lc_name()) } catch { /* fall through */ }
  return c.name || null
}

/** 'anthropic' | 'openai' for the two chat classes the runtime can govern, else null. */
function familyOf(model) {
  const n = className(model)
  if (n === 'ChatAnthropic' && model && typeof model.createClient === 'function') return 'anthropic'
  if (n === 'ChatOpenAI' && model && model.completions && model.responses) return 'openai'
  return null
}

/** The SDK clients a model holds now (built ones only for Anthropic: they are created on first use). */
function clientsOf(model, family) {
  if (family === 'anthropic') return [model.streamingClient, model.batchClient].filter(Boolean)
  return [model, model.completions, model.responses].map((t) => t.client).filter(Boolean)
}

/** A ChatOpenAI that would use the Responses API (set, preferred by the model, or asked for by a bound tool). */
function usesResponses(model, tools) {
  if (model.useResponsesApi === true) return true
  if (typeof model._useResponsesApi !== 'function') return false
  for (const opts of [undefined, { tools: tools || [] }]) {
    try { if (model._useResponsesApi(opts)) return true } catch { /* not decidable here: the core refuses the path */ }
  }
  return false
}

/** The refusal as the provider SDK's own status error, also `instanceof RefusedError` (FM4 / 3a), built with the SDK
 * version the model's package uses; a plain RefusedError when no client of that SDK can be had. */
function sdkRefusal(rt, model, family, r) {
  let client = null
  try {
    if (family === 'anthropic') client = model.streamingClient || model.batchClient || model.createClient({ apiKey: 'cc-refusal', maxRetries: 0, dangerouslyAllowBrowser: true })
    else if (family === 'openai') { model._getClientOptions(); client = model.client }
  } catch { client = null }
  return fw.asSdkError(r, family, client)
}

function refuseModel(rt, model, code, status, message) {
  const r = fw.refuse(rt, code, status, message)
  return sdkRefusal(rt, model, familyOf(model), r)
}

/** FM3: the model about to be called is governed by this very runtime, else refuses `model_ungoverned` (400) (or
 * `unsupported_client` for the Responses API) before any request. */
function checkModel(rt, model, tools = null) {
  if (!fw.wrapModelsEnabled()) return
  const family = familyOf(model)
  const rec = family ? models.get(model) : null
  if (!rec || rec.rt !== rt) {
    throw refuseModel(rt, model, 'model_ungoverned', 400, rec ? 'the chat model is governed by another runtime' : 'the chat model is not governed by this runtime (use governChatModel)')
  }
  if (family === 'anthropic' ? model.createClient[MARK] !== rt : false) {
    throw refuseModel(rt, model, 'model_ungoverned', 400, 'the chat model builds clients this runtime does not govern')
  }
  if (family === 'openai' && usesResponses(model, tools)) {
    throw refuseModel(rt, model, 'unsupported_client', 400, 'ChatOpenAI would use the Responses API, which the runtime cannot govern; use useResponsesApi: false (chat completions)')
  }
  const held = clientsOf(model, family)
  if (family === 'openai' && held.length !== 3) {
    throw refuseModel(rt, model, 'model_ungoverned', 400, 'the chat model has a client this runtime does not govern')
  }
  for (const c of held) {
    if (governedBy(c) !== rt) throw refuseModel(rt, model, 'model_ungoverned', 400, 'the chat model has a client this runtime does not govern')
  }
}

function wrapClients(rt, model, family, requireActing) {
  if (family === 'anthropic') {
    for (const c of clientsOf(model, family)) fw.wrapClient(rt, c, { requireActing, nonRetryable: true })
    return
  }
  for (const t of [model, model.completions, model.responses]) {
    t._getClientOptions() // builds `t.client` (an openai client) from the configuration the model was given
    fw.wrapClient(rt, t.client, { requireActing, nonRetryable: true })
  }
}

/** The person-requirement may be gained, never lost (FM12): latch it onto the clients the model holds now and the ones
 * it builds later. */
function latch(rt, model) {
  const rec = models.get(model)
  if (!rec || rec.rt !== rt || rec.requireActing) return
  rec.requireActing = true
  try { wrapClients(rt, model, rec.family, true) } catch { /* checkModel refuses a client that is not governed */ }
}

/** Govern a LangChain chat model with the runtime (FM2). `ChatAnthropic` and `ChatOpenAI` (chat completions); another
 * class, or the OpenAI Responses API, throws RefusedError `unsupported_client`. The model's SDK clients are
 * `rt.wrap`ped in place (and the ones it builds later, and the copies `bindTools` / `withConfig` make); the same model
 * comes back. `requireActing`: a call with no person in scope is refused `acting_required`. Local mode (`rt` null):
 * the model unchanged. */
function governChatModel(rt, model, { requireActing = false } = {}) {
  if (rt == null) return fw.localPassthrough(model, 'governChatModel')
  const family = familyOf(model)
  if (!family) {
    throw fw.refuse(rt, 'unsupported_client', 400, `${className(model) || typeof model} cannot be governed: only ChatAnthropic and ChatOpenAI (chat completions) route through a client the runtime governs`)
  }
  fw.checkRequires(NAME, family === 'anthropic' ? ANTHROPIC_REQUIRES(model) : OPENAI_REQUIRES(model))
  if (family === 'openai' && usesResponses(model, null)) {
    throw fw.refuse(rt, 'unsupported_client', 400, 'ChatOpenAI would use the Responses API, which the runtime cannot govern; use useResponsesApi: false (chat completions)')
  }
  const existing = models.get(model)
  if (existing && existing.rt !== rt) throw fw.refuse(rt, 'model_ungoverned', 400, 'the chat model is already governed by another runtime')
  const rec = existing || { rt, family, requireActing: false }
  rec.requireActing = rec.requireActing || Boolean(requireActing)
  models.set(model, rec)
  if (family === 'anthropic') {
    if (model.createClient[MARK] !== rt) {
      const build = model.createClient
      const governed = (options) => {
        const client = build(options)
        try { return fw.wrapClient(rt, client, { requireActing: rec.requireActing, nonRetryable: true }) } catch (e) {
          if (e instanceof TypeError) throw fw.refuse(rt, 'unsupported_client', 400, 'the chat model builds a client that is not an @anthropic-ai/sdk client')
          throw e
        }
      }
      governed[MARK] = rt
      model.createClient = governed
    }
  } else if (!model.withConfig[MARK]) {
    const copy = model.withConfig.bind(model)
    const withConfig = (config) => governChatModel(rt, copy(config), { requireActing: rec.requireActing })
    withConfig[MARK] = rt
    model.withConfig = withConfig
  }
  wrapClients(rt, model, family, rec.requireActing)
  return model
}

// ---- refusals ----

/** The refusal behind `err` (a RefusedError, which a provider SDK error of a refused call also is), looking through
 * `cause` (`createAgent` wraps what a middleware throws), else null. */
function refusalOf(err) {
  let e = err
  for (let i = 0; i < 8 && e != null && typeof e === 'object'; i++) {
    if (e instanceof RefusedError) return e
    e = e.cause
  }
  return null
}

// ---- the middleware ----

function frameworkModules() {
  fw.checkRequires(NAME, MIDDLEWARE_REQUIRES)
  return { createMiddleware: require('langchain').createMiddleware, ToolMessage: require('@langchain/core/messages').ToolMessage, z: require('zod') }
}

/** A Binding from the options, the per-run context (`runtime.context[contextKey]`) and the thread id. */
function makeBinding(opts) {
  const { userToken = null, project = null, conversation = null, thread = null, contextKey = 'cc' } = opts
  return new fw.Binding({
    userToken, project, conversation, thread,
    contextSource: contextKey ? (context) => (context && typeof context === 'object' ? context[contextKey] : null) : null,
  })
}

/** The binding for one hook call: per-run context values over the static ones, then the thread id as the conversation's
 * source when nothing else names one. */
function bindingFor(base, context, threadId) {
  const b = base.resolve(context)
  if (b.conversation == null && b.thread == null && typeof threadId === 'string' && threadId) {
    return new fw.Binding({ userToken: b.userToken, project: b.project, thread: threadId })
  }
  return b
}

function checkOpts(opts, fnName) {
  if (opts == null || typeof opts !== 'object') throw new TypeError(`${fnName}: options must be an object`)
  if (opts.onToolRefused != null && opts.onToolRefused !== 'result' && opts.onToolRefused !== 'raise') {
    throw new TypeError("onToolRefused must be 'result' or 'raise'")
  }
}

function refusedToolMessage(ToolMessage, toolCall, text) {
  return new ToolMessage({ content: text, tool_call_id: toolCall.id, name: toolCall.name, status: 'error' })
}

/** May the tool of `toolCall` run? Throws (raise mode) or answers the refusal text. Runs in the binding's scope. */
async function toolVerdict(rt, toolCall, tool, person, onRefused) {
  const meta = (tool && tool.metadata) || {}
  const server = typeof meta.server_name === 'string' ? meta.server_name : (typeof meta.serverName === 'string' ? meta.serverName : null)
  const check = await fw.checkTool(rt, fw.toolKey(toolCall.name, server), { requireActing: person })
  if (check.allowed) return null
  if (onRefused === 'raise') {
    throw fw.refuse(rt, check.code, 403, 'tool call refused', { tool: toolCall.name })
  }
  return check.text
}

/** The LangChain v1 middleware (`createMiddleware`): `beforeAgent`, `wrapModelCall`, `wrapToolCall`. Options:
 * `userToken`, `project`, `conversation`, `thread` (static binding); `contextKey` (default `'cc'`: the per-run
 * `runtime.context.cc` object may hold `userToken`, `project`, `conversation`, `thread`; `null` turns it off);
 * `onToolRefused` (`'result'` default: a refused tool answers a `ToolMessage` with `status: 'error'`; `'raise'`
 * throws RefusedError). Put it LAST in `middleware`. Local mode (`rt` null): a no-op middleware. */
function governedMiddleware(rt, opts = {}) {
  checkOpts(opts, 'governedMiddleware')
  const { createMiddleware, ToolMessage, z } = frameworkModules()
  const name = 'ContextCompilerGovernance'
  if (rt == null) return fw.localPassthrough(createMiddleware({ name }), 'governedMiddleware')
  const base = makeBinding(opts)
  const onRefused = opts.onToolRefused || 'result'
  const runOf = (state) => (state && typeof state[STATE_KEY] === 'string' && state[STATE_KEY]) || null
  const threadOf = (runtime) => {
    const t = runtime && runtime.configurable && runtime.configurable.thread_id
    return typeof t === 'string' ? t : null
  }
  return createMiddleware({
    name,
    stateSchema: z.object({ [STATE_KEY]: z.string().optional() }),
    // a new invocation is a new run; a resume does not run this hook, so it keeps the run in the checkpointed state
    beforeAgent: () => ({ [STATE_KEY]: fw.newRunId() }),
    wrapModelCall: async (request, handler) => {
      const binding = bindingFor(base, request.runtime && request.runtime.context, threadOf(request.runtime))
      const person = binding.userToken != null
      checkModel(rt, request.model, request.tools)
      if (person) latch(rt, request.model)
      return binding.scope(rt, NAME, runOf(request.state) || fw.newRunId(), () => handler(request))
    },
    wrapToolCall: async (request, handler) => {
      const binding = bindingFor(base, request.runtime && request.runtime.context, threadOf(request.runtime))
      const person = binding.userToken != null
      return binding.scope(rt, NAME, runOf(request.state) || fw.newRunId(), async () => {
        const text = await toolVerdict(rt, request.toolCall, request.tool, person, onRefused)
        return text == null ? handler(request) : refusedToolMessage(ToolMessage, request.toolCall, text)
      })
    },
  })
}

// ---- tools without the middleware ----

const isToolCall = (x) => x != null && typeof x === 'object' && x.type === 'tool_call'

/** Make each tool's `invoke` ask the core before it runs (for a raw `StateGraph` / `ToolNode`, or tools used outside
 * `createAgent`). A `ToolNode` calls `invoke` with the model's tool call: a refusal answers a `ToolMessage` with
 * `status: 'error'` (or throws RefusedError with `onToolRefused: 'raise'`); an `invoke` with plain arguments (no tool
 * call to answer) throws. The tools are changed in place and the same array comes back. Options as
 * `governedMiddleware`; the run is `config.configurable.cc_run_id`, else the enclosing `rt.actingAs` run. Tools without
 * an `invoke` (provider-side tools) are left as they are. Local mode (`rt` null): unchanged. */
function governTools(rt, tools, opts = {}) {
  checkOpts(opts, 'governTools')
  if (!Array.isArray(tools)) throw new TypeError('governTools: tools must be an array')
  if (rt == null) return fw.localPassthrough(tools, 'governTools')
  const { ToolMessage } = frameworkModules()
  const base = makeBinding(opts)
  const onRefused = opts.onToolRefused || 'result'
  for (const tool of tools) {
    if (!tool || typeof tool.invoke !== 'function' || tool.invoke[MARK] === rt) continue
    if (tool.invoke[MARK]) throw fw.refuse(rt, 'tool_ungoverned', 400, 'the tool is already governed by another runtime')
    const inner = tool.invoke
    const invoke = async function invoke(input, config) {
      const cfg = config && config.configurable
      const binding = bindingFor(base, config && config.context, cfg && typeof cfg.thread_id === 'string' ? cfg.thread_id : null)
      const person = binding.userToken != null
      const run = cfg && typeof cfg.cc_run_id === 'string' ? cfg.cc_run_id : null
      return binding.scope(rt, NAME, run, async () => {
        const call = isToolCall(input) ? input : null
        const text = await toolVerdict(rt, call || { name: tool.name, id: undefined }, tool, person, call ? onRefused : 'raise')
        if (text == null) return inner.call(tool, input, config)
        return refusedToolMessage(ToolMessage, call, text)
      })
    }
    invoke[MARK] = rt
    tool.invoke = invoke
  }
  return tools
}

module.exports = { REQUIRES, governChatModel, governedMiddleware, governTools, refusalOf }
