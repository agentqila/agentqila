'use strict'
/**
 * Strands Agents for TypeScript (`@strands-agents/sdk`) under the embedded runtime (C3 R5b, T5; FM2-FM12, FM22). Thin glue
 * over `embedded-frameworks`; the Python counterpart is context_compiler.embedded_strands and the behaviour is the same.
 * It decides nothing: verdicts come from the Rust core through `rt.toolCall`, model calls are the runtime's governed
 * `@anthropic-ai/sdk` / `openai` clients inside the Strands model providers.
 *
 *   const cc = require('context-compiler/embedded/strands')
 *   const { Agent } = require('@strands-agents/sdk')                          // (ESM only: import it as usual)
 *   const { AnthropicModel } = require('@strands-agents/sdk/models/anthropic')
 *   const rt = Runtime.fromEnv()                       // null in local mode: every helper hands its object back
 *   const agent = await cc.governAgent(rt, new Agent({ model: new AnthropicModel({ modelId: 'claude-haiku-4-5' }), tools: [...] }),
 *                                      { userToken, project: null, conversation: null })
 *   const result = await agent.invoke('hello')         // or agent.stream('hello')
 *
 * The Strands SDK is ESM only, so it is loaded with `import()` on first use (never at `require` time) and the helpers
 * are async: `await governAgent(...)`. In local mode they resolve the very object they were given.
 *
 * - `governAgent(rt, agent, { userToken, project, conversation, onToolRefused, mcpServers })`: refuses every model class
 *   but `AnthropicModel` and `OpenAIModel` (exact types; `BedrockModel`, the default, `GoogleModel`, `VercelModel`, a
 *   model router, ... are `unsupported_client`, naming the governed alternatives), wraps the model's client in place with
 *   `rt.wrap` (`requireActing` when a person is bound), replaces `agent.model` (and a separate `auxModel`, and a
 *   summarizing conversation manager's own `model`) with a `Proxy` that delegates every attribute and enters the binding
 *   around each provider call, and adds the hooks (FM7, FM9, FM22). Agents reachable as tools (`agent.asTool()`) are
 *   governed with it, once. Idempotent; a refused graph is never half-governed. Graph and Swarm are not governed (they are
 *   refused `unsupported_client`; govern their node agents instead).
 * - `governModel(rt, model, { userToken, project, conversation })`: the same model governance on its own, for a model that
 *   is not `agent.model` / `agent.auxModel` (a conversation manager's, a plugin's or an intervention's own model).
 * - Hooks: `BeforeInvocationEvent` mints the run id (one per invocation, keyed by `invocationState`, which a sub-agent
 *   shares with its caller) and rejects an agent whose model was swapped for an ungoverned one; `BeforeToolCallEvent`
 *   (last in order) asks the core whether the tool may run now and answers a refusal in Strands' own mechanism:
 *   `event.cancel = REFUSAL_TEXT`, so the model gets an error tool result and the run continues (`onToolRefused: 'raise'`
 *   throws instead). A tool that cannot be checked never runs (FM8). Strands' direct calls (`agent.tool.name.invoke()`)
 *   fire no hook; they are checked through `toolRegistry.resolve`, which is wrapped for it.
 * - Identity: `userToken`, `project`, `conversation` static, or per invocation as `invocationState.cc` (an object with any
 *   of `userToken`, `project`, `conversation`, `thread`; it wins). The conversation is the explicit one, else the core's
 *   digest of the session manager's session id when one is attached, else none.
 *
 * What it relies on in the SDK is asserted at attach (`REQUIRES`, FM27) and refused `unsupported_framework_version`
 * otherwise. Tested with @strands-agents/sdk 1.23.0.
 */
const fw = require('./embedded-frameworks')
const { RefusedError, governedBy } = require('./embedded')

const FRAMEWORK = 'strands' // the framework name in the conversation digest (FM10), the same as the Python integration
const NAME = 'strands-ts' // the SUPPORTED / REQUIRES integration name
const PKG = '@strands-agents/sdk'
const ALTERNATIVES = `${PKG}/models/anthropic AnthropicModel or ${PKG}/models/openai OpenAIModel`
const HOOK_LAST = 1000 // after every other tool hook (interventions, user hooks): they may change the tool or the call
const HOOK_FIRST = -1000

if (!fw.SUPPORTED[NAME]) fw.SUPPORTED[NAME] = { [PKG]: { min: '1.23.0', latest: '1.23.0' } }

/** FM27: what the integration relies on (looked up in the loaded SDK). The model clients themselves (`_client`) are
 * instance attributes: they are asserted per model at attach. */
const REQUIRES = [
  `${PKG}:Agent`, `${PKG}:BeforeInvocationEvent`, `${PKG}:AfterInvocationEvent`, `${PKG}:BeforeToolCallEvent`,
  `${PKG}:InvokeModelStage`, `${PKG}:ToolResultBlock`, `${PKG}:TextBlock`,
  ['Agent.addHook(type, callback, { order })', () => load.sdk.Agent.prototype.addHook.length >= 2],
  ['Agent.addMiddleware', () => typeof load.sdk.Agent.prototype.addMiddleware === 'function'],
  ['BeforeToolCallEvent.cancel / selectedTool / invocationState', () => {
    const e = new load.sdk.BeforeToolCallEvent({ agent: {}, toolUse: { name: 'x', toolUseId: 'x', input: {} }, tool: undefined, invocationState: {} })
    return 'cancel' in e && 'selectedTool' in e && 'invocationState' in e
  }],
  ['BeforeInvocationEvent.invocationState', () => 'invocationState' in new load.sdk.BeforeInvocationEvent({ agent: {}, invocationState: {} })],
]

const load = { sdk: null, anthropic: null, openai: null, done: false }

/** The SDK, loaded on first use (FM26); refuses `unsupported_framework_version` when a structural assumption is missing. */
async function sdk() {
  if (!load.done) {
    let core
    try { core = await import(PKG) } catch (e) {
      throw fw.refuse(null, 'unsupported_framework_version', 400, `${PKG} is not installed or cannot be loaded (${e && e.code})`, { missing: PKG, integration: NAME })
    }
    const sub = async (p) => { try { return await import(`${PKG}/${p}`) } catch { return null } }
    load.sdk = core
    load.anthropic = await sub('models/anthropic')
    load.openai = await sub('models/openai')
    load.done = true
  }
  fw.checkRequires(NAME, REQUIRES, { [PKG]: load.sdk })
  return {
    ...load.sdk,
    AnthropicModel: load.anthropic && load.anthropic.AnthropicModel,
    OpenAIModel: load.openai && load.openai.OpenAIModel,
  }
}

// ---- state ----

const ctls = new WeakMap() // agent -> Ctl
const models = new WeakMap() // governed proxy -> { rt, ctl, family, target }
const runs = new WeakMap() // invocationState -> { run, depth }: one run per invocation, shared by the agents of one call tree

const isObject = (x) => x != null && typeof x === 'object'

function contextBinding(ctx) {
  const got = isObject(ctx) ? ctx.cc : null
  if (got != null && (typeof got !== 'object' || Array.isArray(got))) throw new TypeError('invocationState.cc must be an object (userToken, project, conversation, thread)')
  return got
}

/** What one governed agent (or a model governed on its own) needs at its model calls and tool checks: the runtime, the
 * binding (static, with `invocationState.cc` laid over it for the invocation in flight) and the invocation in flight. */
class Ctl {
  constructor(rt, base, onToolRefused, mcpServers) {
    this.rt = rt
    this.base = base
    this.onToolRefused = onToolRefused
    this.mcp = mcpServers
    this.entries = new WeakMap() // invocationState -> { binding, run }
    this.agent = null // the agent this record governs (null for a model governed on its own)
    this.active = null // the entry of the invocation in flight (an agent runs one at a time)
    this.models = [] // the governed proxies this control record made
  }

  /** The entry for `state`, else the invocation in flight, else the static binding with no run. A stream abandoned right
   * after its first event never fires `AfterInvocationEvent`: the invocation counts as in flight only while the agent is. */
  entryFor(state) {
    const live = this.active && (this.agent == null || this.agent.isInvoking) ? this.active : null
    return (isObject(state) && this.entries.get(state)) || live || { binding: this.base, run: null }
  }

  /** Run `fn` in the binding of `entry` (person, project, run, conversation). */
  enter(entry, fn) { return entry.binding.scope(this.rt, FRAMEWORK, entry.run, fn) }

  begin(agent, state) {
    let base = this.base
    if (base.thread == null && base.conversation == null && agent && agent.sessionManager != null) {
      const sid = agent.sessionManager.sessionId // a random per-instance id is no thread
      if (typeof sid === 'string' && sid) base = new fw.Binding({ userToken: base.userToken, project: base.project, thread: sid, contextSource: contextBinding })
    }
    const binding = base.resolve(state) // may throw TypeError: nothing is changed yet
    if (binding.userToken != null) for (const m of this.models) latch(this.rt, m)
    let r = runs.get(state)
    if (!r) { r = { run: fw.newRunId(), depth: 0 }; runs.set(state, r) }
    r.depth += 1
    const entry = { binding, run: r.run, state }
    this.entries.set(state, entry)
    this.active = entry
  }

  end(state) {
    const r = runs.get(state)
    if (r && --r.depth <= 0) runs.delete(state)
    this.entries.delete(state)
    if (this.active && this.active.state === state) this.active = null
  }
}

// ---- models ----

const clientOf = (target) => target._client

/** The requirement of a person is gained, never lost: latched onto a client this runtime governs. A client that was put in
 * since (and is not governed) is left alone: the per-call check refuses it (FM3), it is never wrapped here. */
function latch(rt, rec) {
  const client = clientOf(rec.target)
  if (governedBy(client) === rt) fw.wrapClient(rt, client, { requireActing: true })
}

/** The refusal behind `err` (a RefusedError, which an SDK status error of a refused call also is), through `cause`. */
function refusalOf(err) {
  let e = err
  for (let i = 0; i < 8 && e != null && typeof e === 'object'; i++) {
    if (e instanceof RefusedError) return e
    e = e.cause
  }
  return null
}

/** Strands turns a 429 into its retryable `ModelThrottledError` (the provider error as `cause`): a refusal is not a
 * throttle and the retry strategy must not sleep on it (FM23), so the refusal comes out in its place. */
function unthrottle(err) {
  const r = refusalOf(err)
  if (r == null || err === r) return err
  return err && err.cause instanceof RefusedError ? err.cause : r
}

function checkClient(rec) {
  if (!fw.wrapModelsEnabled()) return
  const client = clientOf(rec.target)
  try { fw.ensureGoverned(rec.rt, client) } catch (e) {
    if (e instanceof RefusedError) throw fw.asSdkError(e, rec.family, client)
    throw e
  }
}

async function* driven(ctl, it) {
  try {
    for (;;) {
      let r
      try { r = await ctl.enter(ctl.entryFor(null), () => it.next()) } catch (e) { throw unthrottle(e) }
      if (r.done) return r.value
      yield r.value
    }
  } finally {
    try { await ctl.enter(ctl.entryFor(null), () => it.return(undefined)) } catch { /* the stream is abandoned */ }
  }
}

/** A Strands model as the governed `Proxy` of `target`: every attribute is the target's, `stream` runs in the binding of
 * the invocation in flight after checking that the client about to be used is governed by this runtime (FM3). Not a
 * subclass on purpose: nothing a class defines can shadow the model it stands for. */
function proxyModel(rt, target, ctl, family, S) {
  const rec = { rt, ctl, family, target }
  const original = target.stream
  const stream = async function* stream(messages, options) {
    checkClient(rec)
    yield* driven(ctl, original.call(target, messages, options))
  }
  // native token counting is a provider call made outside any binding: governed models estimate locally instead
  const cls = family === 'anthropic' ? S.AnthropicModel : S.OpenAIModel
  const base = Object.getPrototypeOf(cls.prototype).countTokens
  const proxy = new Proxy(target, {
    get(t, p) {
      if (p === 'stream') return stream
      if (p === 'countTokens' && typeof base === 'function') return (messages, options) => base.call(proxy, messages, options)
      return Reflect.get(t, p, t)
    },
    set(t, p, v) { return Reflect.set(t, p, v, t) },
  })
  models.set(proxy, rec)
  ctl.models.push(rec)
  return proxy
}

/** The family (`'anthropic'` / `'openai'`) of a model this runtime can govern, else throws (FM2): only the exact Anthropic
 * and OpenAI classes, because a subclass may route elsewhere. */
function familyOf(rt, model, where, S) {
  const known = isObject(model) ? models.get(model) : null
  if (known) {
    if (known.rt !== rt) throw fw.refuse(rt, 'model_ungoverned', 400, `${where} is governed by another runtime`, { integration: NAME })
    return known.family
  }
  const proto = isObject(model) ? Object.getPrototypeOf(model) : null
  let family = null
  if (S.AnthropicModel && proto === S.AnthropicModel.prototype) family = 'anthropic'
  else if (S.OpenAIModel && proto === S.OpenAIModel.prototype) family = 'openai'
  if (family === null) {
    const name = (proto && proto.constructor && proto.constructor.name) || typeof model
    throw fw.refuse(rt, 'unsupported_client', 400, `${where}: ${name} is not governed by the embedded runtime (it governs the Anthropic and OpenAI chat APIs only); use ${ALTERNATIVES}`, { integration: NAME })
  }
  const client = model._client
  if (!isObject(client) || typeof client.makeStatusError !== 'function' || typeof client.fetch !== 'function' || typeof model.stream !== 'function') {
    throw fw.refuse(rt, 'unsupported_framework_version', 400, `${family === 'anthropic' ? 'AnthropicModel' : 'OpenAIModel'}._client is not an SDK client`, { missing: `${proto.constructor.name}._client`, integration: NAME })
  }
  if (family === 'openai' && /bedrock-mantle/i.test(String(client.baseURL))) {
    throw fw.refuse(rt, 'unsupported_client', 400, `${where}: an OpenAIModel routed to Amazon Bedrock Mantle is not governed by the embedded runtime`, { integration: NAME })
  }
  const owner = governedBy(client)
  if (owner != null && owner !== rt) throw fw.refuse(rt, 'model_ungoverned', 400, `${where}: the model client is governed by another runtime`, { integration: NAME })
  return family
}

function adopt(rt, model, require) {
  const client = clientOf(model)
  try { fw.wrapClient(rt, client, { requireActing: require }) } catch (e) {
    if (e instanceof TypeError) throw fw.refuse(rt, 'unsupported_client', 400, `${client && client.constructor && client.constructor.name} is not an @anthropic-ai/sdk or openai client`, { integration: NAME })
    throw e
  }
}

// ---- tools ----

const subAgentOf = (S, tool) => (isObject(tool) && isObject(tool.agent) && tool.agent instanceof S.Agent ? tool.agent : null)

/** The key the model sees and the core decides (FM6): the tool name; `mcp__<server>__<tool>` for an MCP tool whose server the
 * application named (`mcpServers`), with the server's own tool name. */
function toolKey(ctl, name, tool) {
  const n = typeof name === 'string' ? name : ''
  const client = isObject(tool) ? tool.mcpClient : null
  if (client != null && ctl.mcp.has(client)) return fw.toolKey(tool.name || n, ctl.mcp.get(client))
  return n
}

/** May `tool` (called `name`) run now? `{ allowed, code, text, error }`; the sub-agent behind an agent tool must be governed. */
async function decide(ctl, S, tool, name, entry) {
  const sub = subAgentOf(S, tool)
  if (sub != null && fw.wrapModelsEnabled() && !(ctls.get(sub) && ctls.get(sub).rt === ctl.rt)) {
    return { allowed: false, code: 'model_ungoverned', text: fw.refusalFor('model_ungoverned'), error: null }
  }
  return ctl.enter(entry, () => fw.checkTool(ctl.rt, toolKey(ctl, name, tool), { requireActing: entry.binding.userToken != null }))
}

function refusalError(ctl, d) {
  return d.error != null ? d.error : fw.refuse(ctl.rt, d.code, 403, `tool call refused (${d.code})`, { integration: NAME })
}

/** The tool as `agent.tool.name.invoke()` runs it: `stream` checks first (a direct call fires no hook). */
function directTool(ctl, S, tool) {
  return new Proxy(tool, {
    get(t, p) {
      if (p !== 'stream') return Reflect.get(t, p, t)
      return async function* stream(toolContext) {
        const entry = { binding: ctl.base.resolve(toolContext && toolContext.invocationState), run: fw.newRunId() }
        const d = await decide(ctl, S, t, t.name, entry)
        if (!d.allowed) {
          if (ctl.onToolRefused === 'raise') throw refusalError(ctl, d)
          return new S.ToolResultBlock({ toolUseId: toolContext.toolUse.toolUseId, status: 'error', content: [new S.TextBlock(d.text)] })
        }
        return yield* t.stream(toolContext)
      }
    },
  })
}

// ---- the walk: validate everything first, change afterwards ----

function agentsBelow(rt, S, root, out, seen) {
  if (seen.has(root)) return
  seen.add(root)
  if (!(root instanceof S.Agent)) {
    const name = (isObject(root) && root.constructor && root.constructor.name) || typeof root
    throw fw.refuse(rt, 'unsupported_client', 400, `${name} is not a Strands Agent (graphs and swarms are not governed: govern their agents)`, { integration: NAME })
  }
  out.push(root)
  const reg = root.toolRegistry
  if (!isObject(reg) || typeof reg.list !== 'function' || typeof reg.get !== 'function' || typeof reg.resolve !== 'function') {
    throw fw.refuse(rt, 'unsupported_framework_version', 400, 'Agent.toolRegistry has no list / get / resolve', { missing: 'Agent.toolRegistry', integration: NAME })
  }
  for (const tool of reg.list()) {
    const sub = subAgentOf(S, tool)
    if (sub != null) agentsBelow(rt, S, sub, out, seen)
  }
}

function modelsOf(agent) {
  const out = [['agent.model', agent.model]]
  if (agent._auxModel != null) out.push(['agent.auxModel', agent._auxModel])
  const cm = agent._conversationManager
  if (isObject(cm) && cm._model != null) out.push(['conversationManager.model', cm._model])
  return out
}

function validate(rt, S, agents) {
  for (const a of agents) {
    const existing = ctls.get(a)
    if (existing != null && existing.rt !== rt) throw fw.refuse(rt, 'unsupported_client', 400, 'the agent is already governed by another runtime', { integration: NAME })
    if (a._modelRouter != null) throw fw.refuse(rt, 'unsupported_client', 400, 'agent.model is a model router, which the embedded runtime does not govern; use one AnthropicModel or OpenAIModel', { integration: NAME })
    if (typeof a.addHook !== 'function' || typeof a.addMiddleware !== 'function') {
      throw fw.refuse(rt, 'unsupported_framework_version', 400, 'Agent.addHook / addMiddleware are missing', { missing: 'Agent.addHook', integration: NAME })
    }
    for (const [where, m] of modelsOf(a)) familyOf(rt, m, where, S)
  }
}

function attach(rt, S, agent, base, onToolRefused, mcpServers) {
  if (ctls.has(agent)) return // idempotent: the first call's binding stands
  const ctl = new Ctl(rt, base, onToolRefused, mcpServers)
  ctl.agent = agent
  const require = base.userToken != null
  const made = new Map() // raw model -> its proxy (one per model object)
  const govern = (m) => {
    if (models.has(m)) return m
    if (!made.has(m)) {
      const family = familyOf(rt, m, 'model', S)
      adopt(rt, m, require)
      made.set(m, proxyModel(rt, m, ctl, family, S))
    }
    return made.get(m)
  }
  agent.model = govern(agent.model)
  if (agent._auxModel != null) agent.auxModel = govern(agent._auxModel)
  const cm = agent._conversationManager
  if (isObject(cm) && cm._model != null) cm._model = govern(cm._model)

  agent.addHook(S.BeforeInvocationEvent, (event) => {
    if (fw.wrapModelsEnabled()) {
      for (const [where, m] of modelsOf(event.agent)) {
        const rec = models.get(m)
        if (!rec || rec.ctl !== ctl) {
          const r = fw.refuse(rt, 'model_ungoverned', 400, `${where} is not this runtime's governed model (swapped in after governAgent?)`, { integration: NAME })
          const first = ctl.models[0]
          throw first ? fw.asSdkError(r, first.family, clientOf(first.target)) : r
        }
      }
    }
    ctl.begin(event.agent, event.invocationState)
  }, { order: HOOK_FIRST })
  agent.addHook(S.AfterInvocationEvent, (event) => { ctl.end(event.invocationState) }, { order: HOOK_LAST })
  agent.addHook(S.BeforeToolCallEvent, async (event) => {
    if (event.cancel) return // already cancelled by another hook
    const name = event.toolUse && event.toolUse.name
    const tool = event.selectedTool ?? (event.tool && event.tool.name === name ? event.tool : event.agent.toolRegistry.get(name))
    const d = await decide(ctl, S, tool, name, ctl.entryFor(event.invocationState))
    if (d.allowed) return
    if (onToolRefused === 'raise') throw refusalError(ctl, d)
    event.cancel = d.text
  }, { order: HOOK_LAST })
  agent.addMiddleware(S.InvokeModelStage, async function* (context, next) { // the model about to be called is ours (FM3)
    if (fw.wrapModelsEnabled()) {
      const rec = models.get(context.model)
      if (!rec || rec.rt !== rt) {
        const r = fw.refuse(rt, 'model_ungoverned', 400, 'the model about to be called is not this runtime\'s governed model', { integration: NAME })
        const first = ctl.models[0]
        throw first ? fw.asSdkError(r, first.family, clientOf(first.target)) : r
      }
    }
    return yield* next(context)
  })
  const registry = agent.toolRegistry
  const resolve = registry.resolve.bind(registry)
  registry.resolve = (name) => directTool(ctl, S, resolve(name))
  ctls.set(agent, ctl)
}

// ---- options ----

function checkBinding({ userToken = null, project = null, conversation = null } = {}) {
  return new fw.Binding({ userToken, project, conversation, contextSource: contextBinding })
}

function mcpMap(mcpServers) {
  if (mcpServers == null) return new Map()
  const m = new Map(mcpServers instanceof Map ? mcpServers : Array.isArray(mcpServers) ? mcpServers : Object.entries(mcpServers))
  for (const v of m.values()) if (typeof v !== 'string' || !v) throw new TypeError('mcpServers: each server name must be a non-empty string')
  return m
}

/** Govern `agent` and the agents reachable from it as tools (see the module comment). Resolves `agent`.
 * `userToken` / `project` / `conversation`: who the agent acts for, static (an invocation may override them with
 * `invocationState.cc`). `onToolRefused`: `'cancel'` (default: the model gets the refusal text as an error tool result,
 * the run continues) or `'raise'` (the refusal is thrown out of the invocation). `mcpServers`: `Map<McpClient, name>` so that
 * the tools of that client are keyed `mcp__<server>__<tool>` (FM6). Refused (RefusedError, 400, nothing changed): any model
 * class but AnthropicModel / OpenAIModel and routers (`unsupported_client`), a client or agent of another runtime
 * (`model_ungoverned` / `unsupported_client`), a Graph or Swarm. `rt` null (local mode): `agent` unchanged. */
async function governAgent(rt, agent, options = {}) {
  if (rt == null) return fw.localPassthrough(agent, 'governAgent')
  const { onToolRefused = 'cancel', mcpServers = null } = options
  if (onToolRefused !== 'cancel' && onToolRefused !== 'raise') throw new TypeError("onToolRefused must be 'cancel' or 'raise'")
  const base = checkBinding(options)
  const servers = mcpMap(mcpServers)
  const S = await sdk()
  const below = []
  agentsBelow(rt, S, agent, below, new Set())
  validate(rt, S, below)
  for (const a of below) attach(rt, S, a, base, onToolRefused, servers)
  return agent
}

/** Govern a Strands model on its own: its client is wrapped in place and the model comes back as a governed proxy that
 * enters the binding (`userToken`, `project`, `conversation`) around each provider call. For models that are not
 * `agent.model` / `agent.auxModel` (those are governed by `governAgent`). Idempotent. `rt` null (local mode): `model`. */
async function governModel(rt, model, options = {}) {
  if (rt == null) return fw.localPassthrough(model, 'governModel')
  const base = checkBinding(options)
  const S = await sdk()
  const family = familyOf(rt, model, 'model', S)
  if (models.has(model)) return model
  const ctl = new Ctl(rt, base, 'cancel', new Map())
  adopt(rt, model, base.userToken != null)
  return proxyModel(rt, model, ctl, family, S)
}

module.exports = { REQUIRES, governAgent, governModel, refusalOf, internals: { ctls, models, runs, loaded: () => load.done } }
