'use strict'
/**
 * Debug mode for Node.js: `require('context-compiler/debug')`.
 *
 * The Rust core (cc-debug) through the same native addon as the rule engine and the catalog: breakpoints, the pause /
 * step / continue state machine and the authorisation of who may drive it (a cc-catalog decision). This file only
 * builds the JSON and reads the answers; it decides nothing.
 *
 * Fail closed: an engine error is `{ ok: false }` (an `admit` answers `reject`), an unreadable authorisation answer is a
 * denial. The step unit is one model request held before it leaves; the proxy hosts the hold (spec section 3). An
 * embedded SDK call has no resume channel yet, so this binding is the building block, not a hold (follow-up F2).
 */
const { loadNative } = require('./catalog')

const parse = (t) => {
  try {
    const v = JSON.parse(t)
    return v && typeof v === 'object' ? v : { ok: false, error: 'engine_error' }
  } catch {
    return { ok: false, error: 'engine_error' }
  }
}

class Debugger {
  /** @param {object} [native] the loaded addon (default: the one next to this file). */
  constructor(native, clock = () => Date.now() / 1000) {
    this.native = native || loadNative()
    this.engine = new this.native.NativeDebugger()
    this.clock = clock
  }

  configure(cfg, actor = 'system', reason = 'config') {
    return parse(this.engine.configure(JSON.stringify(cfg), actor, reason, this.clock()))
  }

  planBreakpoints(breakpoints, clearStop = []) {
    return parse(this.engine.planBreakpoints(JSON.stringify(breakpoints), JSON.stringify(clearStop)))
  }

  setBreakpoints(breakpoints, actor, reason, clearStop = []) {
    return parse(this.engine.setBreakpoints(JSON.stringify(breakpoints), JSON.stringify(clearStop), actor, reason, this.clock()))
  }

  breakpoints() {
    return parse(this.engine.breakpoints()).breakpoints || []
  }

  /** `{ decision: 'pass' }`, `{ decision: 'hold', id, reason }` or `{ decision: 'reject', code, message }` (an engine error rejects). */
  admit(facts, ctx = {}) {
    const out = parse(this.engine.admit(JSON.stringify(facts), JSON.stringify(ctx), this.clock()))
    if (out.ok !== true) return { decision: 'reject', code: 'debug_engine_error', message: 'debug mode could not decide on this request' }
    return out
  }

  poll(id) {
    return parse(this.engine.poll(id, this.clock()))
  }

  targetOf(id) {
    return parse(this.engine.targetOf(id))
  }

  list(includeContent = false, onlyIds) {
    const out = parse(this.engine.list(this.clock(), includeContent, onlyIds ? JSON.stringify(onlyIds) : undefined))
    return out.paused || []
  }

  /** `authz` is the answer of `authorize` (`{ allowed, reason }`). */
  resolve(id, action, actor, authz) {
    return parse(this.engine.resolve(id, action, actor, JSON.stringify({ allowed: authz.allowed === true, reason: String(authz.reason) }), this.clock()))
  }

  session(key) {
    return parse(this.engine.session(key))
  }

  /** The handoff checkpoint a stop asked for, once: `{ ok, draft, session, run_id }` (draft = a handoff package draft). */
  takeCheckpoint(id) {
    return parse(this.engine.takeCheckpoint(id))
  }

  /** How the checkpoint went: `code` empty = sealed as `packageId`, else why not. */
  recordCheckpoint(heldId, session, runId, actor, packageId, code = '') {
    this.engine.recordCheckpoint(heldId, session, runId, actor, packageId, code, this.clock())
  }

  /** The audit events since the last call. */
  drainEvents() {
    try {
      return JSON.parse(this.engine.drainEvents())
    } catch {
      return []
    }
  }
}

/**
 * May this chain do this? `req` is `{ action: 'read_paused' | 'read_content' | 'change', workspace, namespace?, owner?, chain: [principal2] }`,
 * `snapshot` a catalog snapshot's native object (`snapshot.native`, or one from `native.CatalogSnapshot.build`).
 * Any failure is `{ allowed: false }`.
 */
function authorize(snapshot, req, native) {
  try {
    const n = native || loadNative()
    const out = parse(n.debugAuthorize(snapshot.native || snapshot, JSON.stringify(req)))
    return { allowed: out.allowed === true, reason: String(out.reason || 'engine_error'), needs: out.needs, chainFailed: out.chain_failed ?? null }
  } catch {
    return { allowed: false, reason: 'authorisation_unavailable', needs: null, chainFailed: null }
  }
}

module.exports = { Debugger, authorize }
