'use strict'
/**
 * Shared glue for the framework middleware (C3 R5, FM1-FM32): what every per-framework module
 * (`embedded-langchain`, `embedded-openai-agents`, `embedded-claude-agent`, `embedded-ai-sdk`) needs from the embedded
 * runtime, in one place. The Python counterpart is context_compiler.embedded_frameworks; the behaviour is the same. It
 * decides nothing: tool verdicts and conversation ids come from the Rust core through `rt.toolCall` /
 * `rt.conversationId`; this module only carries them to where a framework honours them.
 *
 *   const fw = require('context-compiler/embedded-frameworks')
 *   if (rt == null) return fw.localPassthrough(agent, 'governAgent')   // local mode (FM25): unchanged
 *   fw.checkRequires('ai-sdk', REQUIRES, { ai })                       // FM27: refuse, never half-govern
 *   const binding = new fw.Binding({ userToken, thread: sessionId })
 *   await binding.scope(rt, 'ai-sdk', fw.newRunId(), async () => {
 *     fw.ensureGoverned(rt, provider.fetch)                            // FM3: governed by *this* runtime
 *     const check = await fw.checkTool(rt, fw.toolKey(name, server), { requireActing: binding.requiresPerson })
 *     if (!check.allowed) throw new RefusedError(check.code, 403)     // or check.text, per framework (FM7)
 *   })
 *
 * - `Binding`: who a framework run acts for (FM11); `scope(rt, framework, run, fn)` runs `fn` inside `rt.actingAs`
 *   with the conversation (an explicit one, else the core's digest of the thread id, FM10). `requiresPerson` (a person
 *   or a per-run context source was bound) is what the helpers pass as `requireActing` (FM12).
 * - `toolKey` maps a framework tool (and MCP server) to the key the model sees (FM6); `checkTool` asks the core and
 *   turns every non-allow (withheld, or no verdict at all: FM8) into a refusal text naming the code only (FM7).
 * - `ensureGoverned` (FM3) and `wrapClient`; `checkRequires` and `SUPPORTED` (FM27, FM28).
 * - Test-only switches (G11): with `CC_FW_TEST_SWITCHES=1`, `CC_FW_TOOL_HOOKS=0` turns the tool checks off and
 *   `CC_FW_WRAP_MODELS=0` the model wrapping and the per-call model check. Otherwise both are always on.
 */
const crypto = require('node:crypto')
const util = require('node:util')
const { RefusedError, governedBy, tokenId, conversationValid } = require('./embedded')

const debug = util.debuglog('context-compiler')
const GOVERNED = Symbol.for('context-compiler.embedded.governed')
const REFUSED = Symbol.for('context-compiler.embedded.refused')

/** The text a refused tool call gets in the framework's own refusal mechanism (FM7): content-free, the code only. */
const REFUSAL_TEXT = 'AgentQila refused this tool call ({code}).'
const CODE_RE = /^[a-z0-9_]{1,64}$/

/** Supported framework versions (FM28): per integration, per package, the latest release at planning and the oldest
 * release that passes the integration's suite (`min`, recorded by Task 13's `scripts/fw_compat.py --bisect`). Outside the window an
 * attach emits a warning; the `REQUIRES` checks still decide. */
const SUPPORTED = {
  'langchain-js': {
    langchain: { min: '1.4.5', latest: '1.5.19' }, '@langchain/core': { min: '1.1.49', latest: '1.3.0' },
    '@langchain/langgraph': { min: '1.4.2', latest: '1.5.2' }, '@langchain/anthropic': { min: '1.4.1', latest: '1.6.0' },
    '@langchain/openai': { min: '1.4.7', latest: '1.7.0' },
  },
  'openai-agents-js': { '@openai/agents': { min: '0.17.1', latest: '0.21.0' } },
  'claude-agent-ts': { '@anthropic-ai/claude-agent-sdk': { min: '0.3.293', latest: '0.3.310' } },
  'ai-sdk': { ai: { min: '7.0.0', latest: '7.0.152' }, '@ai-sdk/anthropic': { min: '4.0.0', latest: '4.0.87' }, '@ai-sdk/openai': { min: '4.0.0', latest: '4.0.101' } },
}

const said = new Set()
function once(key, fn) {
  if (said.has(key)) return
  said.add(key)
  fn()
}

// ---- local mode, test switches ----

/** Local mode (FM25: no runtime, `Runtime.fromEnv()` answered null): `obj` comes back unchanged (noted once per
 * `what` under NODE_DEBUG=context-compiler). */
function localPassthrough(obj, what) {
  once(`local:${what}`, () => debug('no embedded runtime (local mode); %s returns the framework object unchanged', what))
  return obj
}

function switchOn(name) {
  if (process.env.CC_FW_TEST_SWITCHES !== '1') return true
  const on = String(process.env[name] ?? '1').trim() !== '0'
  if (!on) once(`switch:${name}`, () => process.emitWarning(`${name}=0 with CC_FW_TEST_SWITCHES=1: governance is OFF (test only)`, 'ContextCompilerWarning'))
  return on
}

/** False only when `CC_FW_TEST_SWITCHES=1` and `CC_FW_TOOL_HOOKS=0` (test only, G11). */
const toolHooksEnabled = () => switchOn('CC_FW_TOOL_HOOKS')
/** False only when `CC_FW_TEST_SWITCHES=1` and `CC_FW_WRAP_MODELS=0` (test only, G11). */
const wrapModelsEnabled = () => switchOn('CC_FW_WRAP_MODELS')

// ---- runs, conversations, bindings ----

/** A run id for one top-level framework invocation (FM9): `fw_` + 32 hex. */
const newRunId = () => 'fw_' + crypto.randomUUID().replace(/-/g, '')

/** The conversation id of `framework`'s thread id (FM10; the core's keyed digest, `fw` + 30 hex): a thread id never
 * leaves the process. Rejects RangeError for an empty or over-1-KiB thread, RefusedError when no bundle can be had. */
const conversationFor = (rt, framework, thread) => rt.conversationId(framework, thread)

async function conversationOrNull(rt, framework, thread) {
  // no bundle now: the scope runs without a conversation and the calls inside refuse on their own (with the error
  // type of the client they go through), not a bare RefusedError from the scope
  try { return await conversationFor(rt, framework, thread) } catch (e) {
    if (e instanceof RefusedError) return null
    throw e
  }
}

const FIELDS = ['userToken', 'project', 'conversation', 'thread']

/** Who one framework run acts for (FM11): `userToken` (the person's `ccwt_` token), `project`, `conversation` (an
 * explicit id, wins over `thread`), `thread` (the framework's thread / session id, digested by the core) and
 * `contextSource` (given the framework's per-run context, answers an object with any of those four, or null; per-run
 * values win over static ones; never uploaded). Immutable. */
class Binding {
  constructor({ userToken = null, project = null, conversation = null, thread = null, contextSource = null } = {}) {
    const vals = { userToken, project, conversation, thread }
    for (const k of FIELDS) if (vals[k] != null && typeof vals[k] !== 'string') throw new TypeError(`${k} must be a string`)
    if (userToken != null && tokenId(userToken) === null) throw new TypeError('userToken is not an AgentQila token')
    if (conversation != null && !conversationValid(conversation)) throw new TypeError('conversation must be an id: 1 to 64 characters of [A-Za-z0-9_.:-]')
    if (contextSource != null && typeof contextSource !== 'function') throw new TypeError('contextSource must be a function')
    Object.defineProperty(this, 'userToken', { value: userToken, enumerable: false }) // never printed
    this.project = project
    this.conversation = conversation
    Object.defineProperty(this, 'thread', { value: thread, enumerable: false })
    this.contextSource = contextSource
    Object.freeze(this)
  }

  /** A person was bound (statically or per run): the helpers require one in scope at every call (`requireActing`). */
  get requiresPerson() { return this.userToken != null || this.contextSource != null }

  /** This binding with the per-run values `contextSource(context)` answers laid over it (a per-run `thread` without a
   * `conversation` drops a static `conversation`). */
  resolve(context = null) {
    if (this.contextSource == null || context == null) return this
    const got = this.contextSource(context)
    if (got == null) return this
    if (typeof got !== 'object' || Array.isArray(got)) throw new TypeError('contextSource must answer an object or null')
    const over = {}
    for (const k of FIELDS) if (got[k] != null) over[k] = got[k]
    if (!Object.keys(over).length) return this
    if ('thread' in over && !('conversation' in over)) over.conversation = null
    return new Binding({ userToken: this.userToken, project: this.project, conversation: this.conversation, thread: this.thread, contextSource: this.contextSource, ...over })
  }

  /** Run `fn` inside `rt.actingAs` for this binding and `run`, with the conversation: `conversation`, else the digest of
   * `thread` computed inside the person's scope, else none. Answers what `fn` answers (a promise). */
  async scope(rt, framework, run, fn) {
    if (typeof fn !== 'function') throw new TypeError('scope(rt, framework, run, fn): fn must be a function')
    return rt.actingAs({ userToken: this.userToken, project: this.project, run: run ?? null }, async () => {
      let conv = this.conversation
      if (conv == null && this.thread != null) conv = await conversationOrNull(rt, framework, this.thread)
      return conv != null ? rt.actingAs({ conversation: conv }, fn) : fn()
    })
  }

  [Symbol.for('nodejs.util.inspect.custom')]() {
    return `Binding(person=${this.userToken != null}, project=${JSON.stringify(this.project)}, conversation=${this.conversation != null}, thread=${this.thread != null}, contextSource=${this.contextSource != null})`
  }

  toJSON() { return { person: this.userToken != null, project: this.project, conversation: this.conversation != null, thread: this.thread != null } }
}

// ---- tools ----

/** The tool key the model sees and the core decides (FM6): `name`, or `mcp__<server>__<name>` for a tool of MCP server
 * `server` (a name already carrying that prefix is kept). The core decides validity (`invalid_tool`). */
function toolKey(name, server = null) {
  if (typeof name !== 'string' || (server != null && typeof server !== 'string')) throw new TypeError('name and server must be strings')
  if (!server) return name
  const prefix = `mcp__${server}__`
  return name.startsWith(prefix) ? name : prefix + name
}

/** The refusal text for a verdict that is not allowed (`{code}`), a `RefusedError` or a bare code: the code only. */
function refusalFor(what) {
  let code
  if (typeof what === 'string') code = what
  else if (what && typeof what === 'object' && typeof what.code === 'string') code = what.code
  else throw new TypeError('refusalFor takes a tool verdict, a RefusedError or a code')
  return REFUSAL_TEXT.replace('{code}', CODE_RE.test(code) ? code : 'refused')
}

/** May the tool `key` run now? `rt.toolCall` under the current scope. Withheld, or no verdict at all (a RefusedError:
 * no bundle, placement off, no person with `requireActing`) -> `{allowed: false, code, text, verdict, error}`: a tool
 * whose verdict cannot be computed never runs (FM8). Rejects only on a TypeError. */
async function checkTool(rt, key, { requireActing = false } = {}) {
  if (!toolHooksEnabled()) return { allowed: true, code: 'switched_off', text: null, verdict: null, error: null }
  try {
    const verdict = await rt.toolCall(key, { requireActing })
    return verdict.allowed
      ? { allowed: true, code: verdict.code, text: null, verdict, error: null }
      : { allowed: false, code: verdict.code, text: refusalFor(verdict), verdict, error: null }
  } catch (e) {
    if (!(e instanceof RefusedError)) throw e
    return { allowed: false, code: e.code, text: refusalFor(e), verdict: null, error: e }
  }
}

// ---- models ----

/** A RefusedError for the middleware's own codes (`model_ungoverned`, `unsupported_client`,
 * `unsupported_framework_version`, ...), counted in `rt.status()` when a runtime is given. `message` (class and
 * attribute names only, never content) goes into the body; `attrs` become properties of the error. */
function refuse(rt, code, status = 400, message = null, attrs = {}) {
  const body = message ? { type: 'error', error: { type: 'invalid_request_error', message: `AgentQila refused this call (${code}): ${message}` } } : null
  const r = new RefusedError(code, status, body, null, 'middleware')
  if (message) r.message = `${code}: ${message}`
  Object.assign(r, attrs)
  return rt ? rt._refuse(r) : r
}

/** The refusal `r` as the status error of `client`'s SDK (an `openai` or `@anthropic-ai/sdk` client, FM4 / 3a), also
 * `instanceof RefusedError`; `r` itself when the client cannot build one. `component` is `middleware`. */
function asSdkError(r, family, client) {
  if (!client || typeof client.makeStatusError !== 'function') return r
  const message = `AgentQila refused this call (${r.code}): ${String(r.message).replace(/^[a-z0-9_]+: /, '')}`
  const body = family === 'openai'
    ? { error: { message, type: 'invalid_request_error', code: r.code } }
    : { type: 'error', error: { type: r.status === 403 ? 'permission_error' : 'invalid_request_error', message } }
  let err
  try { err = client.makeStatusError(r.status, body, message, new Headers()) } catch { return r }
  if (!err || typeof err !== 'object') return r
  err[REFUSED] = true
  err.code = r.code
  err.body = body
  err.component = 'middleware'
  err.definite = true
  err.refusalHeaders = []
  return err
}

/** The runtime governing `x`: a wrapped SDK client, or a governed `fetch` (`rt.fetch(family)`); null otherwise. */
function ownerOf(x) {
  if (typeof x === 'function') return x[GOVERNED] ? x[GOVERNED].rt : null
  return x && typeof x === 'object' ? governedBy(x) : null
}

/** FM3: `client` (a wrapped SDK client or a governed fetch) is governed by this very runtime; else throws
 * RefusedError `model_ungoverned` (400) before any request. Answers `client`. */
function ensureGoverned(rt, client) {
  if (!wrapModelsEnabled()) return client
  const owner = ownerOf(client)
  if (owner !== rt) {
    throw refuse(rt, 'model_ungoverned', 400, owner === null ? 'the model client is not governed by this runtime' : 'the model client is governed by another runtime')
  }
  return client
}

/** `rt.wrap(client, {requireActing, nonRetryable})`, honouring the test-only `CC_FW_WRAP_MODELS` switch. */
function wrapClient(rt, client, { requireActing = false, nonRetryable = false } = {}) {
  return wrapModelsEnabled() ? rt.wrap(client, { requireActing, nonRetryable }) : client
}

// ---- structural assumptions, versions ----

const versionTuple = (v) => {
  const out = []
  for (const part of String(v).split(/[.+-]/)) {
    const m = /^\d+/.exec(part)
    if (!m) break
    out.push(Number(m[0]))
  }
  return out
}
const cmp = (a, b) => {
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const d = (a[i] || 0) - (b[i] || 0)
    if (d) return d
  }
  return 0
}

function resolveSpec(spec, modules) {
  const i = spec.lastIndexOf(':') // (a builtin is 'node:path:join')
  const pkg = i < 0 ? spec : spec.slice(0, i)
  let obj = Object.prototype.hasOwnProperty.call(modules, pkg) ? modules[pkg] : undefined
  if (obj === undefined) {
    try { obj = require(pkg) } catch { return false }
  }
  if (obj == null) return false
  for (const a of (i < 0 ? '' : spec.slice(i + 1)).split('.').filter(Boolean)) {
    if (obj == null || !(a in Object(obj))) return false
    obj = obj[a]
  }
  return true
}

function installedVersion(pkg) {
  try { return require(`${pkg}/package.json`).version } catch { /* exports may hide it */ }
  try {
    const fs = require('node:fs')
    const path = require('node:path')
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

/** FM27: every structural assumption of integration `name` holds, else throws RefusedError
 * `unsupported_framework_version` (400) naming the first missing one (`.missing`). An item is `'pkg:Export.attr'`
 * (looked up in `modules[pkg]`, the framework's loaded module namespace, else `require(pkg)`), `[label, predicate]` or
 * `{label, check}` (truthy answer; a throw is a miss). Then FM28: each package of `SUPPORTED[name]` installed outside
 * its window emits a warning (attach still proceeds). Answers the installed versions `{package: version | null}`. */
function checkRequires(name, requires, modules = {}) {
  for (const item of requires) {
    let label
    let ok
    if (typeof item === 'string') {
      label = item
      ok = resolveSpec(item, modules)
    } else {
      const [l, pred] = Array.isArray(item) ? item : [item.label, item.check]
      label = l
      try { ok = Boolean(pred()) } catch { ok = false }
    }
    if (!ok) throw refuse(null, 'unsupported_framework_version', 400, `${name}: ${label} is missing in the installed framework`, { missing: label, integration: name })
  }
  const found = {}
  for (const [pkg, win] of Object.entries(SUPPORTED[name] || {})) {
    const v = installedVersion(pkg)
    found[pkg] = v
    if (v === null) continue
    const t = versionTuple(v)
    if ((win.min && cmp(t, versionTuple(win.min)) < 0) || (win.latest && cmp(t, versionTuple(win.latest)) > 0)) {
      once(`window:${pkg}:${v}`, () => process.emitWarning(`${pkg} ${v} is outside the tested window (${win.min || '?'} to ${win.latest || '?'}); governance still checks its structure`, 'ContextCompilerWarning'))
    }
  }
  return found
}

module.exports = {
  REFUSAL_TEXT, SUPPORTED, Binding, newRunId, conversationFor, toolKey, refusalFor, checkTool, refuse, asSdkError, ensureGoverned,
  wrapClient, checkRequires, localPassthrough, toolHooksEnabled, wrapModelsEnabled,
}
