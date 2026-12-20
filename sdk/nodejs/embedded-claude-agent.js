'use strict'
/**
 * The Claude Agent SDK (`@anthropic-ai/claude-agent-sdk`, TypeScript) under the embedded runtime (C3 R5, Task 10; FM16-FM18).
 * Thin glue over `embedded-frameworks` and `embedded-relay`; the Python counterpart is
 * context_compiler.embedded_claude_agent and the behaviour is the same. It decides nothing: verdicts come from the Rust
 * core through `rt.toolCall` and the relay's runtime.
 *
 *   const cc = require('context-compiler/embedded/claude-agent')
 *   const rt = Runtime.fromEnv()                      // null in local mode: every helper hands its object back
 *   for await (const msg of cc.governedQuery(rt, { prompt: '...', options: { cwd, allowedTools: ['Read'] }, userToken })) { ... }
 *   const go = await cc.governOptions(rt, options, { userToken })     // the lower level: `go.options` for the SDK's `query`
 *   ...                                                               // `await go.close()` when done
 *
 * The agent loop runs in the Claude Code CLI subprocess, so there is no in-process client to wrap. What is done instead:
 *
 * - model calls: `governOptions` starts an `embedded-relay` Relay on 127.0.0.1 (capability URL, FM16) in front of the
 *   application's own Anthropic base URL (`ANTHROPIC_BASE_URL` of the process, else the public API) and gives the CLI the
 *   relay's URL as its `ANTHROPIC_BASE_URL`. Every CLI model request then goes through the same runtime as any wrapped
 *   client, with the application's own key. Options whose `env` names another `ANTHROPIC_BASE_URL` than the process's (or
 *   whose inline `settings` do, or an `apiKeyHelper`) are refused `model_ungoverned`; a custom `spawnClaudeCodeProcess`
 *   (it could run the CLI anywhere, with any environment) is refused `unsupported_client`; the Bedrock / Vertex / Foundry /
 *   Mantle / AWS / Google Cloud / gateway switches and `ANTHROPIC_UNIX_SOCKET` are emptied; a base URL that is one of the
 *   install's proxy URLs is refused `embedded_behind_proxy`. The CLI is asked not to make its non-essential direct
 *   connections (telemetry, update and policy checks: `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, unless the application
 *   set that variable itself): they are not model calls and would leave the process ungoverned and unobserved.
 * - the SDK's `options.env` REPLACES the CLI's environment (it is not merged with `process.env`): the governed copy is the
 *   application's `env` (else a copy of `process.env`) plus the switches above, so nothing is lost by governing.
 * - tool calls: a `PreToolUse` hook with no matcher appended after the application's own hooks (FM18). It asks
 *   `rt.toolCall(name)` under the options' binding and the turn's run id and answers either `{}` (no decision: it never
 *   widens what the application's own hooks and permission rules decide) or `permissionDecision: 'deny'` with
 *   `REFUSAL_TEXT`. A verdict that cannot be had (no bundle, placement off, ...) denies and also stops the run
 *   (`continue: false`, FM8). With `onToolRefused: 'raise'` a refusal also ends the turn with the RefusedError.
 * - runs and conversations: one run per `governedQuery` call; the CLI session id is the conversation (digest, FM10), known
 *   before the first model call because `options.sessionId` is set when the application neither resumes nor continues one.
 * - detection (FM17): on every result message the turn's `usage` (input + output tokens) is compared with the tokens the
 *   relay governed during the turn; an excess means a call went around the relay (settings files, a key helper) and
 *   `ungoverned_calls_detected` is thrown instead of the result; calls the runtime refused during the turn throw the
 *   refusal. This is detection after the turn, not prevention.
 *
 * Errors are `RefusedError` (the SDK has no error base class to join). Not governed (docs 3b): what an allowed tool does;
 * a CLI redirected around the relay is only detected, after the turn.
 */
const crypto = require('node:crypto')
const { pathToFileURL } = require('node:url')
const util = require('node:util')
const fw = require('./embedded-frameworks')
const { RefusedError, behindProxy } = require('./embedded')

const debug = util.debuglog('context-compiler')

const FRAMEWORK = 'claude-agent' // the framework name in the conversation digest (FM10)
const NAME = 'claude-agent-ts' // the SUPPORTED / REQUIRES integration name
const PKG = '@anthropic-ai/claude-agent-sdk'
const DEFAULT_UPSTREAM = 'https://api.anthropic.com'
const QUIET = 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'
/** Environment switches that send the CLI to another provider / transport; emptied in the CLI's environment. */
const PROVIDER_SWITCHES = ['CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY', 'CLAUDE_CODE_USE_MANTLE',
  'CLAUDE_CODE_USE_ANTHROPIC_AWS', 'CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD', 'CLAUDE_CODE_USE_GATEWAY', 'ANTHROPIC_UNIX_SOCKET']
/** How long a finished turn waits for the relay to have counted the last call's usage (the relay counts when the call's
 * stream closes, which can be a moment after the CLI has read its last byte). Mutable for tests. */
const settings = { settleMs: 2000 }

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

// ---- the SDK (ESM only: loaded on first use) ----

let sdkPromise = null

/** The loaded SDK namespace. `import()` from here (the application's node_modules); else the CommonJS resolver (NODE_PATH
 * included) finds the file and it is imported by URL. */
function loadSdk() {
  if (!sdkPromise) {
    sdkPromise = import(PKG).catch(async (first) => {
      let file
      try { file = require.resolve(PKG) } catch { throw first }
      return import(pathToFileURL(file).href)
    })
    sdkPromise.catch(() => { sdkPromise = null })
  }
  return sdkPromise
}

/** FM27: what the integration relies on (looked up in the loaded SDK). */
const REQUIRES = [`${PKG}:query`, `${PKG}:tool`, `${PKG}:createSdkMcpServer`]

async function requireSdk(rt) {
  let ns
  try { ns = await loadSdk() } catch (e) {
    throw fw.refuse(rt, 'unsupported_framework_version', 400, `${NAME}: ${PKG} is not installed (${e && e.code ? e.code : 'import failed'})`, { missing: PKG, integration: NAME })
  }
  fw.checkRequires(NAME, REQUIRES, { [PKG]: ns })
  return ns
}

const refusal = (rt, code, status, message, attrs = {}) => fw.refuse(rt, code, status, message, { integration: NAME, ...attrs })

// ---- the options ----

const upstreamOf = () => String(process.env.ANTHROPIC_BASE_URL || '').trim() || DEFAULT_UPSTREAM

/** Inline `settings` (a JSON string or an object) that points the CLI elsewhere (a base URL / provider switch in its
 * `env`, an `apiKeyHelper`), else null. A path or an unparsable string is not read (a settings file is only detected
 * after the turn, FM17). */
function settingsRedirect(value) {
  let data = value
  if (typeof value === 'string') {
    if (!value.trimStart().startsWith('{')) return null
    try { data = JSON.parse(value) } catch { return null }
  }
  if (!data || typeof data !== 'object' || Array.isArray(data)) return null
  const env = data.env
  if (env && typeof env === 'object') {
    for (const k of Object.keys(env)) {
      const u = k.toUpperCase()
      if (u === 'ANTHROPIC_BASE_URL' || PROVIDER_SWITCHES.includes(u)) return `settings env ${k}`
    }
  }
  if (data.apiKeyHelper) return 'settings apiKeyHelper'
  return null
}

const TOOL_HOOK_PATH = '/__cc/pretooluse' // the relay's route for the CLI's http hook (embedded-relay.js)

/** The application's inline `settings` (undefined, an object or a JSON string) plus the http `PreToolUse` hook; null when
 * they cannot be merged (a settings file path). */
function withToolHook(value, url) {
  let data = value
  if (typeof value === 'string') {
    if (!value.trimStart().startsWith('{')) return null
    try { data = JSON.parse(value) } catch { return null }
  }
  if (data == null) data = {}
  if (typeof data !== 'object' || Array.isArray(data)) return null
  const hooks = { ...(data.hooks && typeof data.hooks === 'object' ? data.hooks : {}) }
  hooks.PreToolUse = [...(Array.isArray(hooks.PreToolUse) ? hooks.PreToolUse : []), { hooks: [{ type: 'http', url, timeout: 30 }] }]
  return { ...data, hooks }
}

const hasKey =(obj, name) => Object.keys(obj).some((k) => k.toUpperCase() === name)
function setEnv(env, name, value) {
  for (const k of Object.keys(env)) if (k.toUpperCase() === name) delete env[k]
  env[name] = value
}

/** Options governed by a runtime: `.options` (a copy of the application's options: the relay's URL in `env`, the provider
 * switches emptied, the tool hook appended), `.relay`, the turn state the hook and the detection use, and `close()`
 * (the relay). Pass `.options` to the SDK's `query` yourself, or hand this object to `governedQuery` as `options`; either
 * way one turn at a time per object (a run id is per turn). */
class GovernedOptions {
  constructor(rt, relay, base, onToolRefused) {
    this.rt = rt
    this.relay = relay
    this.options = null
    this._base = base
    this._binding = base
    this._onRefused = onToolRefused
    this._run = fw.newRunId()
    this._tokens0 = 0
    this._refusals0 = 0
    this._toolRefusal = null
    this._seenSession = null
    this._twoHooks = false // the CLI also checks over its http hook (a resumed session)
    this._decided = new Map() // tool_use_id -> the verdict, while both hooks are installed
    this._closed = false
    this.preToolUse = this.preToolUse.bind(this)
  }

  /** The run id of the turn in progress. */
  get run() { return this._run }

  /** The CLI session id (the conversation, FM10): later calls and tool checks use it. Only the first one counts (a resumed
   * session gets a new id from the CLI but continues the conversation of the one it resumes). */
  setSession(session) {
    if (typeof session !== 'string' || !session || session.length > 1024 || this._seenSession !== null) return
    this._seenSession = session
    const b = this._base
    this._binding = new fw.Binding({ userToken: b.userToken, project: b.project, conversation: b.conversation, thread: session })
    this.relay.bind({ binding: this._binding })
  }

  /** A new run for the turn about to start; the baselines the detection compares against. */
  beginTurn() {
    this._run = fw.newRunId()
    this._toolRefusal = null
    this._tokens0 = this.relay.governedTokens
    this._refusals0 = this.relay.refusals
    this.relay.bind({ binding: this._binding, run: this._run })
    return this._run
  }

  /** At a result message: throw what the turn must not be reported without (see the module doc). */
  async finishTurn(result) {
    const used = usageTokens(result && result.usage)
    const refusalsBefore = this._refusals0
    if (used > this.relay.governedTokens - this._tokens0) {
      const deadline = Date.now() + settings.settleMs
      while (used > this.relay.governedTokens - this._tokens0 && Date.now() < deadline) await sleep(20)
    }
    const governed = this.relay.governedTokens - this._tokens0
    this._tokens0 = this.relay.governedTokens // a next result is a new segment
    this._refusals0 = this.relay.refusals
    const refusedNow = this.relay.refusals - refusalsBefore
    if (used > governed) {
      throw refusal(this.rt, 'ungoverned_calls_detected', 400, `the session reported ${used} input + output tokens, the relay governed ${governed}: a model call went around the relay`, { used, governed, result })
    }
    if (refusedNow > 0) {
      const status = this.relay.lastRefusalStatus
      throw refusal(this.rt, this.relay.lastRefusal || 'refused', Number.isInteger(status) ? status : 400, 'the runtime refused a model call of this turn', { result })
    }
    const tool = this._toolRefusal
    if (tool) {
      tool.result = result
      this._toolRefusal = null
      throw tool
    }
  }

  /** The no-matcher `PreToolUse` hook (FM18). Never throws: any failure is a denial that stops the run. */
  async preToolUse(input) {
    try {
      // the same call reaches both the control-channel hook and the CLI's http hook (see governOptions): one check, one record
      const id = this._twoHooks && input && typeof input === 'object' ? input.tool_use_id : null
      if (typeof id !== 'string' || !id) return await this._decide(input)
      let p = this._decided.get(id)
      if (!p) {
        p = this._decide(input)
        this._decided.set(id, p)
        if (this._decided.size > 1000) this._decided.delete(this._decided.keys().next().value)
      }
      return await p
    } catch (e) { // a tool that cannot be checked does not run
      debug('claude-agent tool check failed: %s', e && e.name ? e.name : 'Error')
      return deny(fw.refusalFor('refused'), true)
    }
  }

  async _decide(input) {
    const name = input && typeof input === 'object' ? input.tool_name : null
    let allowed
    let text
    let error = null
    if (typeof name !== 'string') {
      allowed = false
      text = fw.refusalFor('invalid_tool')
    } else {
      const binding = this._binding
      const check = await binding.scope(this.rt, FRAMEWORK, this._run, () => fw.checkTool(this.rt, fw.toolKey(name), { requireActing: binding.requiresPerson }))
      allowed = check.allowed
      text = check.text
      error = check.error
    }
    if (allowed) return {}
    if (this._onRefused === 'raise' && !this._toolRefusal) {
      this._toolRefusal = error instanceof RefusedError ? error : refusal(this.rt, 'tool_refused', 403, 'a tool call was refused')
    }
    return deny(text || fw.refusalFor('refused'), error !== null || this._onRefused === 'raise')
  }

  /** Stop the relay. Idempotent. */
  async close() {
    if (this._closed) return
    this._closed = true
    await this.relay.close()
  }

  toString() { return `GovernedOptions(relay=${this.relay}, closed=${this._closed})` } // never the relay URL (the capability)
  [util.inspect.custom]() { return this.toString() }
}

function deny(text, stop = false) {
  const out = { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: text } }
  if (stop) {
    out.continue = false
    out.stopReason = text
  }
  return out
}

/** Input + output tokens of a result's `usage` (cache tokens are not part of either: the relay counts the provider's
 * `input_tokens` and `output_tokens` too, so the two sides agree; pinned by the real-CLI tests). */
function usageTokens(usage) {
  if (!usage || typeof usage !== 'object') return 0
  let n = 0
  for (const key of ['input_tokens', 'output_tokens']) {
    const v = usage[key]
    if (typeof v === 'number' && Number.isFinite(v)) n += Math.trunc(v)
  }
  return n
}

/** `options` (the SDK's `Options`, undefined: the SDK's defaults) governed by `rt`: a `GovernedOptions`. `rt` null (local
 * mode, FM25): `options` unchanged. The application's `options` object is never modified. Starts the relay;
 * `await go.close()` it (or use `governedQuery`, which does when it made the options).
 * `{ userToken, project, conversation, onToolRefused: 'deny' | 'raise' }`. */
async function governOptions(rt, options, { userToken = null, project = null, conversation = null, onToolRefused = 'deny' } = {}) {
  if (onToolRefused !== 'deny' && onToolRefused !== 'raise') throw new TypeError("onToolRefused must be 'deny' or 'raise'")
  if (rt == null) return fw.localPassthrough(options, 'governOptions')
  await requireSdk(rt)
  const { Relay } = require('./embedded-relay')
  const opts = options == null ? {} : options
  if (typeof opts !== 'object' || Array.isArray(opts)) throw refusal(rt, 'unsupported_client', 400, `${typeof opts} is not a claude-agent-sdk Options object`)
  if (opts.spawnClaudeCodeProcess != null) {
    throw refusal(rt, 'unsupported_client', 400, 'a custom spawnClaudeCodeProcess cannot be pointed at the relay')
  }
  // the CLI's environment: the application's `env` (it replaces process.env), else a copy of process.env
  const env = { ...(opts.env != null ? opts.env : process.env) }
  for (const k of Object.keys(env)) if (env[k] === undefined) delete env[k]
  const inherited = String(process.env.ANTHROPIC_BASE_URL || '').trim()
  for (const k of Object.keys(env)) {
    if (k.toUpperCase() === 'ANTHROPIC_BASE_URL' && String(env[k]).trim() !== inherited) {
      throw refusal(rt, 'model_ungoverned', 400, 'options.env sets another ANTHROPIC_BASE_URL than the process: the CLI would not use the relay')
    }
  }
  const redirect = settingsRedirect(opts.settings) || (opts.extraArgs && typeof opts.extraArgs === 'object' ? settingsRedirect(opts.extraArgs.settings) : null)
  if (redirect) throw refusal(rt, 'model_ungoverned', 400, `options.settings sets ${redirect}: the CLI would leave the relay`)
  const base = new fw.Binding({ userToken, project, conversation })
  const upstream = upstreamOf()
  const urls = await rt.actingAs({ userToken }, () => rt.proxyUrls())
  if (behindProxy(upstream, urls)) {
    throw refusal(rt, 'embedded_behind_proxy', 400, "the Anthropic base URL is one of this install's proxy URLs: the proxy already governs it")
  }
  const relay = await Relay.start(rt, base, upstream)
  try {
    const quiet = hasKey(env, QUIET) || hasKey(process.env, QUIET)
    for (const key of PROVIDER_SWITCHES) setEnv(env, key, '')
    setEnv(env, 'ANTHROPIC_BASE_URL', relay.url)
    if (!quiet) env[QUIET] = '1'
    const go = new GovernedOptions(rt, relay, base, onToolRefused)
    const hooks = {}
    for (const [k, v] of Object.entries(opts.hooks || {})) hooks[k] = [...v]
    hooks.PreToolUse = [...(hooks.PreToolUse || []), { hooks: [go.preToolUse] }]
    const changes = { env, hooks }
    if (opts.resume || opts.continue) {
      // A resumed session may hold a deferred tool call that the CLI runs at once, before any model call and before the
      // SDK's control-channel hooks (above) are registered: nothing would check it against the grants as they are now.
      // So the check is also an http hook in the CLI's own settings, which are in force from its start.
      const settings = withToolHook(opts.settings, `${relay.url}${TOOL_HOOK_PATH}`)
      if (settings) { changes.settings = settings; relay.setToolHook(go.preToolUse); go._twoHooks = true }
    }
    let session = opts.sessionId
    if (session == null && !opts.resume && !opts.continue) {
      session = changes.sessionId = crypto.randomUUID() // known up front: the conversation of call one
    } else if (session == null && opts.resume && !opts.forkSession) {
      session = opts.resume
    }
    go.options = { ...opts, ...changes }
    if (session) go.setSession(session)
    go.beginTurn()
    return go
  } catch (e) {
    await relay.close()
    throw e
  }
}

// ---- query ----


/** `query` of the SDK governed by `rt`: the options governed (or a `GovernedOptions` of yours, which stays open for you to
 * close), one run, the detection at each result message. An async generator of the SDK's messages; the relay is closed
 * (and the CLI stopped) when the iterator ends, fails or is closed early. `rt` null (local mode): the plain `query`.
 * `{ prompt, options, userToken, project, conversation, onToolRefused }`. */
async function* governedQuery(rt, { prompt, options, userToken = null, project = null, conversation = null, onToolRefused = 'deny' } = {}) {
  if (rt == null) {
    fw.localPassthrough(null, 'governedQuery')
    const ns = await loadSdk()
    yield* ns.query({ prompt, options })
    return
  }
  const ns = await requireSdk(rt)
  const owned = !(options instanceof GovernedOptions)
  const go = owned ? await governOptions(rt, options, { userToken, project, conversation, onToolRefused }) : options
  try {
    if (go.rt !== rt) throw refusal(rt, 'model_ungoverned', 400, 'the options are governed by another runtime')
    go.beginTurn()
    const q = ns.query({ prompt, options: go.options })
    try {
      for await (const msg of q) {
        if (msg && msg.type === 'system' && msg.subtype === 'init') go.setSession(msg.session_id)
        else if (msg && msg.type === 'result') await go.finishTurn(msg)
        yield msg
      }
    } finally {
      try { q.close() } catch { /* already gone */ }
    }
  } finally {
    if (owned) await go.close()
  }
}

module.exports = { REQUIRES, NAME, GovernedOptions, governOptions, governedQuery, usageTokens, settings, internals: { loadSdk, settingsRedirect } }
