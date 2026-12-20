'use strict'
/**
 * The embedded SDK's decisions for Node.js: `require('context-compiler/embedded-core')` (also re-exported by
 * `context-compiler/embedded`, whose `Runtime` is the governed runtime built on this one).
 *
 * The Rust decisions (cc-identity contract 4, cc-embed) through the same native addon as the rule engine; this file
 * builds the request and turns JSON text into objects. It decides nothing. The Python counterpart is
 * context_compiler.embedded_core.
 *
 * - Runtime signing (identity contract 4): `runtimeKeygen`, `runtimeSign`, `runtimeVerify`.
 * - cc-embed contract 1: the stateless ops through `handle`, and the host's per-call sequence through `Runtime` and
 *   `Call` (`pre -> admit -> reply | event.. finish -> usage -> close`).
 *
 * Fail closed: a missing or old core, a binding error or an unreadable answer never allows. A `Call` method that cannot
 * be answered gives a refusal (`{ok: false, action: 'refuse', code: 'engine_error', ...}`, never `forward`), a reply
 * that cannot be answered is withheld (`refuse` set, no body), an event answers no frames. A runtime that cannot start
 * is `null` with the closed answer (`invalid_bundle`, `bundle_expired`, `unsupported_core`, ...). Only
 * `loadEmbedded()` throws, EmbeddedUnavailable, when the addon is missing.
 */
const { loadNative } = require('./catalog')

const RUNTIME_CONTRACT = 4
const EMBED_CONTRACT = 1
const UNSUPPORTED_CORE = 'unsupported_core'
const RUNTIME_OPS = ['runtime_keygen', 'runtime_sign', 'runtime_verify']
const EMBED_OPS = ['bundle_compile', 'bundle_parse', 'bundle_open', 'bundle_tools', 'ingest_check', 'lease_size', 'lease_admit',
  'tool_execute', 'conversation_id', 'agent_presence', 'application_config']

const closed = (error, status = 503) => ({ ok: false, error, refuse: error, status })
const refusal = (code, status = 503) => ({
  ok: false, action: 'refuse', code, error: code, status, body: null, wait_ms: 0, steps: [],
  refuse: { status, code, component: 'embedded', body: null, headers: [] },
})

class EmbeddedUnavailable extends Error {
  constructor(cause) {
    super(`context-compiler embedded: the native addon is not available (${cause && cause.message ? cause.message : cause}); build it with \`npm run build:native\``)
    this.name = 'EmbeddedUnavailable'
    this.cause = cause
  }
}

const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)

/** The answer object of a JSON text, or null when it is not an object with a boolean `ok`. */
function load(raw) {
  try {
    const v = JSON.parse(raw)
    return isObj(v) && typeof v.ok === 'boolean' ? v : null
  } catch { return null }
}

const toJson = (v) => { try { const s = JSON.stringify(v); return typeof s === 'string' ? s : null } catch { return null } }

const toBytes = (b) => {
  if (Buffer.isBuffer(b)) return b
  if (b instanceof Uint8Array) return Buffer.from(b.buffer, b.byteOffset, b.byteLength)
  if (typeof b === 'string') return Buffer.from(b, 'utf8')
  return null
}

const toHeaders = (h) => {
  if (h == null) return '[]'
  try {
    const pairs = Array.isArray(h) ? h : h instanceof Map ? [...h.entries()] : Object.entries(h)
    return JSON.stringify(pairs.map(([k, v]) => [String(k), String(v)]))
  } catch { return null }
}

const errorOf = (out, fallback) => (out && out.error) || fallback

/** A call. Every method answers an object with `ok`; `ok` false is a refusal or an empty answer, never a forward. */
class Call {
  constructor(native, code) {
    this._native = native
    this._code = code || (native ? null : 'engine_error')
    this._ender = native // kept after a failure: it still answers `abort` (C3 R3 CT13)
    this.ended = false // an OpenAI chat stream was ended with the guard's marker: stop reading upstream
  }

  _poison() { this._native = null; this._code = 'engine_error' }

  /** The run's client: an explicit `client` wins over the wrapping adapter's id (validated in Rust; invalid is
   * empty). Never throws. */
  setClient(client = null, adapter = null) {
    if (!this._native || typeof this._native.setClient !== 'function') return
    try {
      this._native.setClient(typeof client === 'string' ? client : null, typeof adapter === 'string' ? adapter : null)
    } catch (_) { /* a bad label never refuses the call */ }
  }

  /** [answer | null, body | null] of a method that answers {meta, body}. */
  _withBody(method, ...args) {
    if (!this._native) return [null, null]
    try {
      const r = this._native[method](...args)
      return [load(r && r.meta), r && r.body ? Buffer.from(r.body) : null]
    } catch { this._poison(); return [null, null] }
  }

  _text(method, ...args) {
    if (!this._native) return null
    try { return load(this._native[method](...args)) } catch { this._poison(); return null }
  }

  _admission([out, body]) {
    if (!out) return refusal(this._code || 'engine_error', 500)
    if (!out.ok || !('action' in out)) { const code = String(errorOf(out, 'engine_error')); return refusal(code, code === 'engine_error' ? 500 : 400) }
    out.body = body
    return out
  }

  /** Attribution, provider policy, tool filter, budget, moderation, vault. `{ok, action: 'forward' | 'refuse', body
   * (the bytes to send on when changed, else null), refuse, wait_ms, steps}`. */
  pre(path, headers, body) {
    const h = toHeaders(headers)
    const b = toBytes(body)
    if (h === null || b === null || typeof path !== 'string') return refusal('invalid_request', 400)
    return this._admission(this._withBody('pre', path, h, b))
  }

  /** The guard, on the body the host will send (after its compression). Same answer as `pre`. */
  admit(body) {
    const b = toBytes(body)
    if (b === null) return refusal('invalid_request', 400)
    return this._admission(this._withBody('admit', b))
  }

  /** A whole provider reply: `{ok, body (the bytes for the client when changed, else null), refuse}`. `refuse` set:
   * send it instead of the reply. */
  reply(status, body) {
    const b = toBytes(body)
    const valid = b !== null && Number.isInteger(status) && status >= 0 && status <= 65535
    const [out, nb] = valid ? this._withBody('reply', status, b) : [null, null]
    if (!out || !out.ok || !('refuse' in out)) {
      return { ok: false, error: errorOf(out, this._code || 'invalid_request'), body: null,
        refuse: { status: 502, code: 'tool_gate_error', component: 'embedded', body: null, headers: [] } }
    }
    out.body = nb
    return out
  }

  /** One provider SSE frame: `{ok, frames: [{event, data}]}` to send to the client. On a failure the frames are those
   * that end an OpenAI chat stream (the guard's marker, finish "stop", `[DONE]`; none for Anthropic) and `ended` is
   * set: the host stops reading upstream (C3 R3 CT13). */
  event(data, event = null) {
    if (this.ended) return { ok: true, frames: [] }
    const out = typeof data === 'string' ? this._text('event', event, data) : null
    if (!out || !out.ok || !Array.isArray(out.frames)) return { ok: false, error: errorOf(out, this._code || 'engine_error'), frames: this._abort() }
    return out
  }

  /** CT13: the core's frames that end the stream (once); [] when it has none to give. */
  _abort() {
    const native = this._ender
    this._ender = null
    if (!native) return []
    let out = null
    try { out = load(native.abort()) } catch { out = null }
    const frames = out && out.ok && Array.isArray(out.frames) ? out.frames : []
    this.ended = frames.length > 0 // an Anthropic stream has none: it goes on as before (every later frame dropped)
    return frames
  }

  /** The end of a stream: `{ok, frames}` still held (none on a failure). */
  finish() {
    if (this.ended) { this._text('finish'); return { ok: true, frames: [] } }
    const out = this._text('finish')
    if (!out || !out.ok || !Array.isArray(out.frames)) return { ok: false, error: errorOf(out, this._code || 'engine_error'), frames: [] }
    return out
  }

  /** The host's usage report: `{ok, debit_micros, verdict, recorded}` (the provider's own figure wins). */
  usage(usage, now) {
    const raw = toJson(usage)
    const out = raw !== null && typeof now === 'number' ? this._text('usage', raw, now) : null
    if (!out || !out.ok || !('debit_micros' in out)) {
      return { ok: false, error: errorOf(out, this._code || 'engine_error'), debit_micros: 0, verdict: null, recorded: false }
    }
    return out
  }

  /** `{ok, decision_summary, records, steps}`; no records on a failure. */
  close() {
    const out = this._text('close')
    if (!out || !out.ok || !Array.isArray(out.records)) {
      return { ok: false, error: errorOf(out, this._code || 'engine_error'), decision_summary: null, records: [], steps: [] }
    }
    return out
  }
}

/** The embedded runtime of one bundle. Build it with `Embedded.openRuntime` or `Embedded.runtimeFromPayload`. */
class Runtime {
  constructor(native, ttlS) {
    this._native = native
    this.ttlS = ttlS == null ? null : Number(ttlS)
  }

  _wrap(f) { try { return load(f()) } catch { return null } }

  /** A summary of the bundle's facts (workspace, chain, budget, ...), or null. */
  facts() {
    const out = this._wrap(() => this._native.facts())
    return out && out.ok ? out.facts : null
  }

  /** Replace the lease (null: none). `{ok}`, or `{ok: false, error: 'invalid_lease'}` (the old lease stays). */
  setLease(lease) {
    const raw = lease == null ? null : toJson(lease)
    if (lease != null && raw === null) return { ok: false, error: 'invalid_lease' }
    return this._wrap(() => this._native.setLease(raw)) || { ok: false, error: 'engine_error' }
  }

  /** `{ok, verdict}`: the lease's verdict at `now` without spending (null without a lease). */
  /** Take over `other`'s lease (a newer bundle replacing `other`: one lease book, its debits carried over).
   * `{ok}` or `{ok: false, error: 'invalid_lease'}` (another workspace). */
  adoptLease(other) {
    return this._wrap(() => this._native.adoptLease(other._native)) || { ok: false, error: 'engine_error' }
  }

  leaseStatus(now) {
    return this._wrap(() => this._native.leaseStatus(Number(now))) || { ok: false, error: 'engine_error' }
  }

  /** The verdict for running one tool now, from this bundle: `{ok, outcome: 'allowed' | 'withheld', reason, records}`
   * (one content-free `tool_decision` record, direction `execute`). Fail closed: an answer that is not a well-formed
   * verdict is `{ok: false, outcome: 'withheld', error}` with no records, never an allow. */
  toolExecute(requestId, now, key, runId = null, server = null, agent = null) {
    // `agent`: the registered agent's use-list narrowing in the bundle applies (decided in Rust)
    const out = this._wrap(() => this._native.toolExecute(requestId, Number(now), key, runId ?? null, server ?? null, agent ?? null))
    if (out && out.ok === true && (out.outcome === 'allowed' || out.outcome === 'withheld') &&
        typeof out.reason === 'string' && Array.isArray(out.records)) return out
    const code = out && out.ok === false && typeof out.error === 'string' ? out.error : 'engine_error'
    return { ok: false, outcome: 'withheld', reason: code, error: code, records: [] }
  }

  /** The conversation id of a framework's thread id (keyed by this runtime's vault key; `fw` + 30 hex), or null when
   * it cannot be computed (an empty or over-1-KiB thread, a bad framework name). */
  conversationId(framework, thread) {
    const out = this._wrap(() => this._native.conversationId(framework, thread))
    return out && out.ok === true && typeof out.conversation === 'string' ? out.conversation : null
  }

  /** A new call. A call that cannot start refuses every method with the code (`invalid_request` for a bad id). */
  call(requestId, now, runId = null) {
    try {
      return new Call(this._native.call(requestId, Number(now), runId))
    } catch (e) {
      const out = load(e && e.message)
      return new Call(null, String(errorOf(out, 'engine_error')))
    }
  }
}

class Embedded {
  constructor(native) {
    this.native = native
    let identity = []
    let embed = []
    try { identity = Array.from(native.identityContracts(), Number) } catch { identity = [] }
    try { embed = Array.from(native.embedContracts(), Number) } catch { embed = [] }
    this.supported = identity.includes(RUNTIME_CONTRACT) && embed.includes(EMBED_CONTRACT) &&
      typeof native.EmbedRuntime === 'function' && typeof native.EmbedTurns === 'function' && typeof native.embedHandle === 'function'
  }

  _stateless(fn, v, op, fields) {
    if (!this.supported) return closed(UNSUPPORTED_CORE)
    let raw
    try {
      raw = this.native[fn](JSON.stringify({ ...(isObj(fields) ? fields : {}), v, op }))
    } catch (e) {
      return closed(e instanceof TypeError || e instanceof RangeError ? 'invalid_request' : 'engine_error', 500)
    }
    try {
      const out = JSON.parse(raw)
      return isObj(out) ? out : closed('unreadable_answer', 500)
    } catch { return closed('unreadable_answer', 500) }
  }

  /** One identity contract 4 request. A `v` or `op` among the fields is overridden. */
  runtimeHandle(op, fields = {}) {
    if (!RUNTIME_OPS.includes(op)) return closed('unknown_op', 400)
    return this._stateless('identityHandle', RUNTIME_CONTRACT, op, fields)
  }

  /** `{ok, kid, public_b64}` for a 32-byte seed (standard base64). */
  runtimeKeygen(seed) { return this.runtimeHandle('runtime_keygen', { seed }) }
  /** `{ok, token}`; the fields are the sign request's (`kind`, `seed`, `kid`, `payload`). */
  runtimeSign(fields) { return this.runtimeHandle('runtime_sign', fields) }
  /** `{ok, payload, ttl_s}` or `{ok: false, refuse}`; the fields are the verify request's. */
  runtimeVerify(fields) { return this.runtimeHandle('runtime_verify', fields) }

  /** One cc-embed contract 1 request. A `v` or `op` among the fields is overridden. */
  handle(op, fields = {}) {
    if (!EMBED_OPS.includes(op)) return closed('unknown_op', 400)
    return this._stateless('embedHandle', EMBED_CONTRACT, op, fields)
  }

  _started(factory) {
    try {
      const native = factory()
      const ttl = native.ttlS()
      return { runtime: new Runtime(native, ttl), answer: { ok: true, ttl_s: ttl == null ? null : Number(ttl) } }
    } catch (e) {
      const out = load(e && e.message)
      const code = out && !out.ok ? (out.error || out.refuse) : null
      return { runtime: null, answer: code ? closed(String(code), 400) : closed('engine_error', 500) }
    }
  }

  /** Verify a bundle token (`keys`: [{kid, public}], standard base64 public keys) and start its runtime. `{runtime,
   * answer}`: the answer is `{ok: true, ttl_s}` or `{ok: false, error, refuse}` (`bundle_expired`, `wrong_audience`,
   * `invalid_bundle`, `invalid_lease`, `unsupported_core`, ...). `config`: `{vault_key (64 hex), workspace_name?,
   * lexicon?, max_tracked?}`. */
  openRuntime({ token, keys, iss, aud, config, lease = null, nowServer = null, turns = null }) {
    if (!this.supported) return { runtime: null, answer: closed(UNSUPPORTED_CORE) }
    const req = { token, keys, iss, aud, ...(nowServer == null ? {} : { now_server: nowServer }) }
    const reqJ = toJson(req)
    const cfgJ = toJson(config)
    const leaseJ = lease == null ? null : toJson(lease)
    if (reqJ === null || cfgJ === null || (lease != null && leaseJ === null)) return { runtime: null, answer: closed('invalid_request', 400) }
    return this._started(() => this.native.EmbedRuntime.open(reqJ, cfgJ, leaseJ, turns ?? undefined))
  }

  /** Start a runtime from a bundle payload the caller has already verified (canonical text). Same answer as
   * `openRuntime`. */
  /** A turn book for a host runtime: pass it as `turns` to every `openRuntime` of that host, so a run's turn count
   * survives bundle refreshes and person switches. Dropped with its last holder. */
  newTurns(cap = 10000) {
    return this.supported && typeof this.native.EmbedTurns === 'function' ? new this.native.EmbedTurns(cap) : null
  }

  runtimeFromPayload(payload, config, lease = null, turns = null) {
    if (!this.supported) return { runtime: null, answer: closed(UNSUPPORTED_CORE) }
    const cfgJ = toJson(config)
    const leaseJ = lease == null ? null : toJson(lease)
    if (typeof payload !== 'string' || cfgJ === null || (lease != null && leaseJ === null)) return { runtime: null, answer: closed('invalid_request', 400) }
    return this._started(() => new this.native.EmbedRuntime(payload, cfgJ, leaseJ, turns ?? undefined))
  }
}

/** The embedded SDK over the native addon (`{loadNative}` replaces the loader, for tests). Throws EmbeddedUnavailable. */
function loadEmbedded({ loadNative: loader } = {}) {
  let n
  try { n = loadNative(loader) } catch (e) { throw new EmbeddedUnavailable(e) }
  return new Embedded(n)
}

module.exports = {
  loadEmbedded, Embedded, Runtime, Call, EmbeddedUnavailable, RUNTIME_CONTRACT, EMBED_CONTRACT, UNSUPPORTED_CORE, RUNTIME_OPS, EMBED_OPS,
}
