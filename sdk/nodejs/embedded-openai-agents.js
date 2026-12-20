'use strict'
/**
 * The OpenAI Agents SDK (`@openai/agents`) under the embedded runtime (C3 R5, Task 7; FM2-FM12, FM19). Thin glue over
 * `embedded-frameworks`; the Python counterpart is context_compiler.embedded_openai_agents. It decides nothing: verdicts
 * come from the Rust core through `rt.toolCall`, model calls are the runtime's governed `openai` client.
 *
 *   const cc = require('context-compiler/embedded/openai-agents')
 *   const rt = Runtime.fromEnv()                       // null in local mode: every helper hands its object back
 *   const agent = cc.governAgent(rt, new Agent({ name: 'a', model: 'gpt-4o', tools: [...], handoffs: [...] }))
 *   const result = await cc.ccRunner.run(rt, agent, 'hello', { userToken, conversationId: 'thread-1' })
 *   const stream = await cc.ccRunner.runStreamed(rt, agent, 'hello', { userToken })   // then iterate the stream
 *
 * - `governedModelProvider(rt, { client })`: a `ModelProvider` whose models are `OpenAIChatCompletionsModel`s over an
 *   `rt.wrap`ped `openai` client (the given one, else one built from the environment on first use), FM2. It never builds
 *   a Responses model and refuses model names routed to other libraries (`litellm/`, `any-llm/`, `aisdk/`).
 * - `governAgent(rt, agent, { onToolRefused })`: walks the agent graph once (handoffs, `agentAsTool` agents; cycle-safe),
 *   refuses what the runtime cannot govern (`unsupported_client`: Responses models, hosted / non-function tools, an
 *   `asTool` agent made without `agentAsTool`; `model_ungoverned`: a model that is not this runtime's provider's), and
 *   only then appends a tool input guardrail to every function tool and every MCP server (FM5, FM7). Idempotent.
 * - `ccRunner.run / runStreamed(rt, agent, input, { userToken, project, conversation, runConfig, ...runOptions })`: thin
 *   over `Runner`. Each call governs the agent again, mints a run id, enters the run binding (person, project, run, the
 *   conversation: an explicit one, else the digest of `session.getSessionId()` / `conversationId`, FM10, FM11), forces
 *   `runConfig.modelProvider` to this runtime's provider and sets `toolExecution.preApprovalInputGuardrails`, so a call
 *   awaiting approval is checked before and after the approval. A per-run mapping may be handed in as `context.cc`.
 * - `agentAsTool(agent, options)`: `agent.asTool(options)`, remembered so `governAgent` can reach the agent (the SDK
 *   keeps no public link from the tool to its agent).
 * - `refusalOf(err)`: the refusal behind an error, through `cause`.
 *
 * The tool guardrail refuses a call (FM7) with `rejectContent(REFUSAL_TEXT)` (the model gets the text, the run
 * continues) or, with `onToolRefused: 'raise'`, `throwException` (`ToolInputGuardrailTripwireTriggered`). It also refuses
 * when the call is not inside a `ccRunner` run of this runtime: a run that did not go through it cannot have its model
 * calls governed, so its tools do not run either. Handoffs have no execute hook (FM24).
 */
const { AsyncLocalStorage } = require('node:async_hooks')
const fw = require('./embedded-frameworks')
const { RefusedError, governedBy } = require('./embedded')

const NAME = 'openai-agents-js' // the SUPPORTED / REQUIRES name and the framework in the conversation digest (FM10)
const MARK = Symbol.for('context-compiler.embedded.openai-agents.guardrail')
const FOREIGN_PREFIXES = ['litellm/', 'any-llm/', 'anyllm/', 'aisdk/']
const PKG = '@openai/agents'

const sdk = () => require(PKG)

/** FM27: what the integration relies on (looked up in the loaded `@openai/agents`). */
const REQUIRES = [
  `${PKG}:Agent`, `${PKG}:Runner`, `${PKG}:OpenAIChatCompletionsModel`, `${PKG}:getDefaultModel`,
  `${PKG}:defineToolInputGuardrail`, `${PKG}:ToolGuardrailFunctionOutputFactory.allow`,
  `${PKG}:ToolGuardrailFunctionOutputFactory.rejectContent`, `${PKG}:ToolGuardrailFunctionOutputFactory.throwException`,
  ['OpenAIChatCompletionsModel(client, model)', () => sdk().OpenAIChatCompletionsModel.length >= 2],
  ['Runner config toolExecution.preApprovalInputGuardrails', () => {
    const { Runner } = sdk()
    const r = new Runner({ toolExecution: { preApprovalInputGuardrails: true } })
    return r.config && r.config.toolExecution && r.config.toolExecution.preApprovalInputGuardrails === true
  }],
]

const providers = new WeakMap() // rt -> the default provider cc_runner forces
const agentTools = new WeakMap() // tool -> { agent, runConfig } of agentAsTool
const bound = new AsyncLocalStorage() // { rt, requiresPerson } of the enclosing ccRunner call

function check() {
  return fw.checkRequires(NAME, REQUIRES, { [PKG]: sdk() })
}

/** A client only to build the openai SDK's status error from (no request is ever made with it). */
let shaper
function errorClient() {
  if (shaper === undefined) {
    try { const m = require('openai'); const OpenAI = m.default || m; shaper = new OpenAI({ apiKey: 'cc-refusal', maxRetries: 0 }) } catch { shaper = null }
  }
  return shaper
}

function refuseSdk(rt, code, message, client = null, attrs = {}) {
  const r = fw.refuse(rt, code, 400, message, { integration: NAME, ...attrs })
  return fw.asSdkError(r, 'openai', client || errorClient())
}

// ---- the models ----

const isOpenAIClient = (c) => c != null && typeof c === 'object' && c.chat && c.chat.completions && typeof c.chat.completions.create === 'function' && typeof c.makeStatusError === 'function'

let chatClass = null
/** `GovernedChatModel`: an `OpenAIChatCompletionsModel` made by a provider (built on first use: the SDK is loaded only then). */
function chatModelClass() {
  if (chatClass) return chatClass
  const { OpenAIChatCompletionsModel } = sdk()
  chatClass = class GovernedChatModel extends OpenAIChatCompletionsModel {
    constructor(client, model, rt) {
      super(client, model)
      Object.defineProperty(this, 'ccClient', { value: client })
      Object.defineProperty(this, 'ccRt', { value: rt })
    }
  }
  return chatClass
}

/** The model name the provider sends: undefined is the Agents default, `openai/x` is `x`; names routed to other libraries
 * are refused `unsupported_client` (shaped as the OpenAI SDK's error when a client is at hand). */
function checkModelName(rt, name, client = null) {
  if (name == null) return sdk().getDefaultModel()
  if (typeof name !== 'string' || !name) throw new TypeError('model name must be a non-empty string')
  const lower = name.toLowerCase()
  if (FOREIGN_PREFIXES.some((p) => lower.startsWith(p))) {
    throw refuseSdk(rt, 'unsupported_client', 'the model name is routed to a library the embedded runtime does not govern; use an OpenAI chat-completions model name', client)
  }
  return name.startsWith('openai/') ? name.slice('openai/'.length) : name
}

/** Models for the Agents SDK that send through `rt` (FM2, FM19): `OpenAIChatCompletionsModel` over an `rt.wrap`ped
 * `openai` client (`client`, else one made from the environment when first needed). `rt` null (local mode): the same
 * models over the ungoverned client. */
class GovernedModelProvider {
  constructor(rt, { client = null } = {}) {
    Object.defineProperty(this, 'rt', { value: rt, enumerable: true })
    this._client = null
    this._require = false
    if (client != null) this._client = this._adopt(client)
  }

  _adopt(client) {
    const rt = this.rt
    if (!isOpenAIClient(client)) {
      throw fw.refuse(rt, 'unsupported_client', 400, `${client && client.constructor ? client.constructor.name : typeof client} is not an openai client; the Agents chat-completions model needs one`, { integration: NAME })
    }
    if (rt == null) return client
    const owner = governedBy(client)
    if (owner == null) fw.wrapClient(rt, client, { requireActing: this._require, nonRetryable: true })
    else if (owner !== rt) throw fw.refuse(rt, 'model_ungoverned', 400, 'the client is governed by another runtime', { integration: NAME })
    else if (this._require) fw.wrapClient(rt, client, { requireActing: true })
    return client
  }

  /** The governed `openai` client (made on first use). */
  get client() {
    if (this._client == null) {
      let OpenAI
      try { const m = require('openai'); OpenAI = m.default || m } catch {
        throw fw.refuse(this.rt, 'unsupported_framework_version', 400, 'the openai package is not installed', { missing: 'openai', integration: NAME })
      }
      this._client = this._adopt(new OpenAI())
    }
    return this._client
  }

  /** The person-requirement may be gained, never lost: latch it onto the client now and the one made later. */
  requirePerson() {
    this._require = true
    if (this._client != null && this.rt != null) fw.wrapClient(this.rt, this._client, { requireActing: true })
  }

  async getModel(modelName) {
    const name = checkModelName(this.rt, modelName, this._client)
    return new (chatModelClass())(this.client, name, this.rt)
  }

  async close() { /* the openai client holds no resources of its own */ }
}

/** A `ModelProvider` for `rt` (see `GovernedModelProvider`). */
function governedModelProvider(rt, options = {}) {
  return new GovernedModelProvider(rt, options)
}

function defaultProvider(rt) {
  let p = providers.get(rt)
  if (!p) { p = new GovernedModelProvider(rt); providers.set(rt, p) }
  return p
}

const isOurs = (provider, rt) => provider instanceof GovernedModelProvider && provider.rt === rt

const protoNames = (o) => {
  const out = []
  for (let p = Object.getPrototypeOf(o); p && p !== Object.prototype; p = Object.getPrototypeOf(p)) out.push(p.constructor && p.constructor.name)
  return out
}

/** A model (string or object) the runtime can govern, else throws. */
function checkModel(rt, model) {
  if (model == null || typeof model === 'string') { checkModelName(rt, model ?? undefined, null); return }
  if (typeof model !== 'object') throw new TypeError('model must be a string or a Model')
  if (protoNames(model).some((n) => /Responses/.test(n || ''))) {
    throw refuseSdk(rt, 'unsupported_client', 'an OpenAI Responses model is not governed by the embedded runtime; use the governed model provider (chat completions)')
  }
  if (!fw.wrapModelsEnabled()) return
  if (!(model instanceof chatModelClass()) || model.ccRt !== rt) {
    throw refuseSdk(rt, 'model_ungoverned', `the model (${model.constructor && model.constructor.name}) is not from this runtime's governed model provider`, model.ccClient || null)
  }
  try { fw.ensureGoverned(rt, model.ccClient) } catch (e) {
    if (e instanceof RefusedError) throw fw.asSdkError(e, 'openai', model.ccClient)
    throw e
  }
}

// ---- tools ----

/** The tool input guardrail of `rt` (for MCP server `server`, else for function tools): asks the core whether the tool
 * may run now (FM5) and answers the refusal in the SDK's own mechanism (FM7). */
function toolGuardrail(rt, server, onToolRefused) {
  const { defineToolInputGuardrail, ToolGuardrailFunctionOutputFactory: Out } = sdk()
  const g = defineToolInputGuardrail({
    name: 'context_compiler',
    run: async ({ toolCall }) => {
      const key = fw.toolKey(toolCall.name, server)
      const store = bound.getStore()
      let code
      let text
      if (fw.wrapModelsEnabled() && !(store && store.rt === rt)) {
        // not inside a ccRunner run of this runtime: its model calls are not governed, so its tools do not run (FM3)
        code = 'model_ungoverned'
        text = fw.refusalFor(code)
      } else {
        const c = await fw.checkTool(rt, key, { requireActing: Boolean(store && store.requiresPerson) })
        if (c.allowed) return Out.allow({ code: c.code })
        code = c.code
        text = c.text
      }
      return onToolRefused === 'raise' ? Out.throwException({ code }) : Out.rejectContent(text, { code })
    },
  })
  g[MARK] = { rt, server }
  return g
}

const ours = (guardrails) => (guardrails || []).filter((g) => g && g[MARK])

const isHandoff = (h) => h != null && typeof h === 'object' && typeof h.onInvokeHandoff === 'function' && h.agent != null
const isAgent = (a) => a != null && typeof a === 'object' && Array.isArray(a.tools) && Array.isArray(a.handoffs)

/** The whole graph from `root`, validated; throws before any change is made, so a refused graph is never half-governed. */
function walk(rt, root) {
  const seen = new Set()
  const tools = []
  const servers = []
  const stack = [root]
  while (stack.length) {
    const a = stack.pop()
    if (seen.has(a)) continue
    seen.add(a)
    if (!isAgent(a)) throw fw.refuse(rt, 'unsupported_client', 400, 'not an Agent', { integration: NAME })
    checkModel(rt, a.model)
    for (const t of a.tools) {
      if (!t || typeof t !== 'object' || t.type !== 'function') {
        throw fw.refuse(rt, 'unsupported_client', 400, `${t && t.type ? t.type : typeof t} is a hosted or non-function tool; the embedded runtime governs function tools and MCP servers only`, { integration: NAME })
      }
      tools.push(t)
      if (typeof t.on === 'function') { // an agent used as a tool (`Agent.asTool`)
        const rec = agentTools.get(t)
        if (!rec) {
          throw fw.refuse(rt, 'unsupported_client', 400, 'an agent used as a tool is not reachable: make it with agentAsTool(agent, options) of this module', { integration: NAME })
        }
        const rc = rec.runConfig || {}
        if (rc.modelProvider !== undefined && !isOurs(rc.modelProvider, rt)) {
          throw fw.refuse(rt, 'model_ungoverned', 400, 'an agent tool runs with a model provider that is not this runtime\'s', { integration: NAME })
        }
        if (rc.model !== undefined) checkModel(rt, rc.model)
        stack.push(rec.agent)
      }
    }
    for (const s of a.mcpServers || []) {
      if (!s || (!('toolInputGuardrails' in s) && !Object.isExtensible(s))) {
        throw fw.refuse(rt, 'unsupported_framework_version', 400, `${s && s.constructor && s.constructor.name} has no toolInputGuardrails`, { missing: 'MCPServer.toolInputGuardrails', integration: NAME })
      }
      servers.push(s)
    }
    for (const h of a.handoffs) {
      if (isHandoff(h)) stack.push(h.agent)
      else if (isAgent(h)) stack.push(h)
      else throw fw.refuse(rt, 'unsupported_client', 400, 'a handoff that is neither an Agent nor a Handoff cannot be governed', { integration: NAME })
    }
  }
  for (const obj of [...tools, ...servers]) {
    for (const g of ours(obj.inputGuardrails || obj.toolInputGuardrails)) {
      if (g[MARK].rt !== rt) throw fw.refuse(rt, 'unsupported_client', 400, 'the agent is already governed by another runtime', { integration: NAME })
    }
  }
  return { tools, servers }
}

const serverName = (s) => (typeof s.name === 'string' && s.name ? s.name : null)

/** Govern `agent` and everything reachable from it (handoffs, `agentAsTool` agents; each once): every function tool and
 * MCP server gets the tool guardrail (idempotent: a second call adds nothing). Answers `agent`. Refused (RefusedError,
 * 400, nothing changed): Responses models, models not from this runtime's governed provider, hosted or other non-function
 * tools, `asTool` agents made without `agentAsTool`, unreachable handoff targets (`unsupported_client` /
 * `model_ungoverned`). `onToolRefused`: `'result'` (the model gets the refusal text, the run continues) or `'raise'`
 * (`ToolInputGuardrailTripwireTriggered`). `rt` null (local mode): `agent` unchanged. */
function governAgent(rt, agent, { onToolRefused = 'result' } = {}) {
  if (rt == null) return fw.localPassthrough(agent, 'governAgent')
  if (onToolRefused !== 'result' && onToolRefused !== 'raise') throw new TypeError("onToolRefused must be 'result' or 'raise'")
  check()
  const { tools, servers } = walk(rt, agent)
  const done = new Set()
  for (const t of tools) {
    if (done.has(t)) continue
    done.add(t)
    if (!ours(t.inputGuardrails).length) t.inputGuardrails = [...(t.inputGuardrails || []), toolGuardrail(rt, null, onToolRefused)]
  }
  for (const s of servers) {
    if (done.has(s)) continue
    done.add(s)
    if (!ours(s.toolInputGuardrails).length) s.toolInputGuardrails = [...(s.toolInputGuardrails || []), toolGuardrail(rt, serverName(s), onToolRefused)]
  }
  return agent
}

/** `agent.asTool(options)`, remembered so `governAgent` can reach `agent` and check `options.runConfig` (the SDK keeps no
 * public link from the tool to its agent). */
function agentAsTool(agent, options = {}) {
  if (!isAgent(agent) || typeof agent.asTool !== 'function') throw new TypeError('agentAsTool: not an Agent')
  const t = agent.asTool(options)
  agentTools.set(t, { agent, runConfig: options.runConfig || null })
  return t
}

// ---- the runner ----

function contextBinding(ctx) {
  const got = ctx != null && typeof ctx === 'object' ? ctx.cc : null
  if (got != null && (typeof got !== 'object' || Array.isArray(got))) throw new TypeError('context.cc must be an object (userToken, project, conversation, thread)')
  return got
}

async function threadOf(runOptions) {
  const s = runOptions.session
  if (s != null && typeof s.getSessionId === 'function') {
    const id = await s.getSessionId()
    if (typeof id === 'string' && id) return id
  }
  const c = runOptions.conversationId
  return typeof c === 'string' && c ? c : null
}

async function prepare(rt, agent, opts) {
  const { userToken = null, project = null, conversation = null, runConfig = null, ...runOptions } = opts
  governAgent(rt, agent) // idempotent; catches a tool or a model added since
  const binding = new fw.Binding({ userToken, project, conversation, thread: await threadOf(runOptions), contextSource: contextBinding }).resolve(runOptions.context)
  if (runConfig != null && (typeof runConfig !== 'object' || Array.isArray(runConfig))) throw new TypeError('runConfig must be an object')
  const rc = { ...(runConfig || {}) }
  checkModel(rt, rc.model)
  let provider = rc.modelProvider
  if (!isOurs(provider, rt)) provider = defaultProvider(rt) // forced (FM19)
  if (binding.userToken != null) provider.requirePerson()
  rc.modelProvider = provider
  rc.toolExecution = { ...(rc.toolExecution || {}), preApprovalInputGuardrails: true }
  return { binding, rc, runOptions, store: { rt, requiresPerson: binding.userToken != null } }
}

async function runIn(rt, agent, input, opts, stream) {
  const { Runner } = sdk()
  if (rt == null) {
    const { userToken, project, conversation, runConfig, ...runOptions } = opts
    void userToken; void project; void conversation
    return new Runner(runConfig || {}).run(agent, input, stream ? { ...runOptions, stream: true } : runOptions)
  }
  const { binding, rc, runOptions, store } = await prepare(rt, agent, opts)
  const runner = new Runner(rc)
  // the run's async work starts inside this scope and keeps it for the whole stream, whoever iterates it and from where
  return binding.scope(rt, NAME, fw.newRunId(), () => bound.run(store, () => runner.run(agent, input, stream ? { ...runOptions, stream: true } : runOptions)))
}

/** `Runner` under the embedded runtime (FM19): `run` and `runStreamed`, each
 * `(rt, agent, input, { userToken, project, conversation, runConfig, ...runOptions })`. Each call is its own run (a resume
 * from a `RunState` is a new run in the same conversation). `rt` null (local mode): the plain `Runner` call. */
const ccRunner = {
  /** Resolves the `RunResult`. */
  run(rt, agent, input, opts = {}) { return runIn(rt, agent, input, opts, false) },
  /** Resolves the `StreamedRunResult` (iterate it, or `await result.completed`). */
  runStreamed(rt, agent, input, opts = {}) { return runIn(rt, agent, input, opts, true) },
}

/** The refusal behind `err` (a RefusedError, which an `openai` error of a refused call also is), through `cause`. */
function refusalOf(err) {
  let e = err
  for (let i = 0; i < 8 && e != null && typeof e === 'object'; i++) {
    if (e instanceof RefusedError) return e
    e = e.cause
  }
  return null
}

module.exports = {
  REQUIRES, GovernedModelProvider, governedModelProvider, governAgent, agentAsTool, ccRunner, refusalOf, checkModelName,
  internals: { chatModelClass, providers },
}
