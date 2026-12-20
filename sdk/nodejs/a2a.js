'use strict'
/**
 * The A2A gateway decisions for Node.js: `require('context-compiler/a2a')`.
 *
 * The Rust crate cc-a2a (contract 1: agent card snapshots, diffs and republishing, the method check, gateway ids,
 * parts, the push URL rule; and `A2aGate`, the gate of one gateway request) through the same native addon as the
 * rule engine. Thin: this file only turns JSON text into objects. It decides nothing. No Node host serves A2A; the
 * binding exists for conformance (the same fixtures run on Rust, Python and Node).
 *
 * Fail closed: an engine error, a panic or an unreadable answer gives `{ok: false, error}`, which a host treats as a
 * refusal (nothing forwarded, nothing relayed). A missing addon throws from `loadA2a()`.
 */
const { loadNative } = require('./catalog')

/** The contract version `handle` speaks. */
const A2A_CORE_CONTRACT = 1

const text = (v) => (Buffer.isBuffer(v) || v instanceof Uint8Array ? Buffer.from(v).toString('utf8') : typeof v === 'string' ? v : JSON.stringify(v))
const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)

function parse(raw) {
  try {
    const v = JSON.parse(raw)
    return isObj(v) ? v : { ok: false, error: 'unreadable_answer' }
  } catch {
    return { ok: false, error: 'unreadable_answer' }
  }
}

/**
 * The gate of one gateway request. Every method takes objects or JSON text and answers an object; `message`,
 * `answer`, `data` and the members of `before` / `events` stay JSON text (send them as they are).
 */
class A2aGate {
  constructor(inner, error = null) {
    this._inner = inner
    this.error = inner ? error : error || 'engine_error'
  }
  _call(method, ...args) {
    if (this.error) return { ok: false, error: this.error }
    try { return parse(this._inner[method](...args)) } catch { return { ok: false, error: 'engine_error' } }
  }
  /** The caller's request (JSON text) and its headers (object of name -> value). */
  prepare(message, headers) { return this._call('prepare', text(message), text(headers || {})) }
  /** A forwarded method with the host's lookups and the task's counters (null for a new task). */
  decide(lookups, counters) { return this._call('decide', text(lookups || {}), counters == null ? 'null' : text(counters)) }
  /** The import results of the packages `decide` reported. */
  applyPackages(results) { return this._call('applyPackages', text(results)) }
  /** `ListTasks` from the caller's task rows. */
  listTasks(rows) { return this._call('listTasks', text(rows)) }
  /** The push-config methods with the host's lookups. */
  pushConfig(lookups) { return this._call('pushConfig', text(lookups)) }
  /** `GetExtendedAgentCard` from the approved canonical snapshot, republished at `gatewayUrl`. */
  extendedCard(snapshot, gatewayUrl) { return this._call('extendedCard', text(snapshot), String(gatewayUrl)) }
  /** The upstream's JSON answer. */
  server(message) { return this._call('server', text(message)) }
  /** One SSE event's data. */
  event(data) { return this._call('event', text(data)) }
  /** The end of the stream: held artifact text as last chunks. */
  finish() { return this._call('finish') }
}

class A2a {
  constructor(raw) {
    this.native = raw
    let contracts = []
    try { contracts = raw.a2aContracts() } catch { contracts = [] }
    /** Whether the loaded core answers cc-a2a contract 1. */
    this.supported = Array.isArray(contracts) && contracts.includes(A2A_CORE_CONTRACT)
  }
  /** One contract 1 request object -> its answer object (`{ok: false, error}` on any failure). */
  handle(request) {
    if (!this.supported) return { ok: false, error: 'unsupported_core' }
    try { return parse(this.native.a2aHandle(text(request))) } catch { return { ok: false, error: 'engine_error' } }
  }
  /** A gate over `state` (object or JSON text); a refused state gives a gate whose every call answers its error. */
  gate(state) { return this._gate(() => new this.native.A2aGate(text(state))) }
  _gate(make) {
    if (!this.supported) return new A2aGate(null, 'unsupported_core')
    try {
      return new A2aGate(make())
    } catch (e) {
      const code = e && typeof e.message === 'string' ? e.message : ''
      return new A2aGate(null, code === 'invalid_state' ? code : 'engine_error')
    }
  }
}

/** The A2A decisions over the native addon (`loader` for tests). Throws when the addon cannot be loaded. */
function loadA2a(loader) {
  return new A2a(loadNative(loader))
}

module.exports = { loadA2a, A2a, A2aGate, A2A_CORE_CONTRACT }
