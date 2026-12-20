'use strict'
/**
 * Governed context handoffs between agents for Node.js: `require('context-compiler/handoff')`.
 *
 * Every decision is made in Rust (crates/cc-handoff-gov, in the same native addon as the rule engine): sealing, the
 * integrity check, the built-in checks, the policy controls and their precedence, redaction, restriction inheritance
 * and the decision record. This file keeps the host chores only (the project key file, the clock, configuration and
 * handing each decision record to an audit sink), like the Python context_compiler.handoff_governance.
 *
 * Fail closed: an import of a bad package is blocked and recorded, never thrown; an engine error inside an import is
 * a block decision with reason `engine_error` and poisons the governor (every later import is blocked the same way,
 * every other call throws HandoffError('engine_error')). Nothing is ever released on a failure. A missing addon
 * throws HandoffUnavailable from `loadHandoff()`.
 */
const crypto = require('node:crypto')
const os = require('node:os')
const path = require('node:path')
const { loadNative } = require('./catalog')
const { loadOrCreateKey } = require('./telemetry')

const KEY_ENV = 'CC_HANDOFF_KEY_PATH'
const MODE_ENV = 'CC_HANDOFF_MODE'
const RECORDS_KEPT = 10000

class HandoffUnavailable extends Error {
  constructor(cause) {
    super(`context-compiler handoff: the native addon is not available (${cause && cause.message ? cause.message : cause}); build it with \`npm run build:native\``)
    this.name = 'HandoffUnavailable'
    this.cause = cause
  }
}

/** A call the core refused or could not answer. `code` is the Rust code (`unknown_level`, `engine_error`, ...). */
class HandoffError extends Error {
  constructor(message) {
    super(message)
    this.name = 'HandoffError'
    this.code = String(message).split(':', 1)[0]
  }
}

/** A package could not be sealed. `code` is the Rust refusal code (`export_not_permitted`, ...). */
class HandoffRefused extends HandoffError {
  constructor(message) {
    super(message)
    this.name = 'HandoffRefused'
  }
}

function defaultKeyPath() {
  const env = (process.env[KEY_ENV] || '').trim()
  return env || path.join(os.homedir(), '.context-compiler', 'handoff.key')
}

/**
 * `local` (the default: one person on loopback) or `shared`. CC_HANDOFF_MODE wins; unset, the install mode
 * (CC_INSTALL_MODE) applies. Any other value means shared: the stricter reading wins.
 */
function deploymentFromEnv() {
  const value = ((process.env[MODE_ENV] || '').trim() || (process.env.CC_INSTALL_MODE || '')).trim().toLowerCase()
  return value === '' || value === 'local' ? 'local' : 'shared'
}

function packageJson(pkg) {
  if (typeof pkg === 'string') return pkg
  if (Buffer.isBuffer(pkg) || pkg instanceof Uint8Array) return Buffer.from(pkg).toString('utf8')
  if (pkg && typeof pkg.toJSONText === 'function') return pkg.toJSONText()
  try { return JSON.stringify(pkg) ?? '{' } catch { return '{' } // not serializable: the Rust parser blocks it
}

/** The error a native call threw, as a HandoffError (the message is the Rust code first, never a key). */
function asError(e, Kind = HandoffError) {
  const msg = e && typeof e.message === 'string' && e.message ? e.message : 'engine_error'
  return new Kind(msg)
}

function call(f, Kind) {
  try { return f() } catch (e) { throw asError(e, Kind) }
}

function readJson(raw) {
  try { return JSON.parse(raw) } catch { throw new HandoffError('engine_error: unreadable answer') }
}

const emitQuietly = (emit, sink, record, onError) => {
  try {
    const r = emit.call(sink, record)
    if (r && typeof r.catch === 'function') r.catch(onError)
  } catch (e) { onError(e) }
}

/**
 * One project's handoff governor. Share one instance between every agent of the project: the replay and blocked sets
 * live in it.
 *
 * `key`: the 32-byte project key; when absent it is read from (or created at) `keyPath`, default
 * `~/.context-compiler/handoff.key` or CC_HANDOFF_KEY_PATH. No key, no governor: HandoffError('no_key').
 * `roles`: agent id -> roles. `policyJson`: null for the shipped policy. `vaultKey`: 32 bytes to tokenize PII instead
 * of one-way redaction. `sink`: anything with `emitHandoffDecision(record)` (and, to restore after a restart, a
 * synchronous `handoffRecords(project, {now})` returning `[recordsJson, totalCount]`). `clock`: seconds since the
 * epoch. `logger`: `{warn, error}` (default console).
 */
class HandoffGovernance {
  constructor(native, project = 'local', { deployment, key, keyPath, roles, policyJson = null, client = 'sdk', provider = 'generic', vaultKey, sink = null, clock = () => Date.now() / 1000, logger = console } = {}) {
    if (key == null) {
      const p = keyPath || defaultKeyPath()
      key = loadOrCreateKey(p)
      if (key == null) throw new HandoffError(`no_key: governed handoffs need a readable 32-byte key file (fix ${p} or set ${KEY_ENV})`)
    }
    this.project = project
    this.deployment = deployment || deploymentFromEnv()
    const roleMap = {}
    for (const [agent, r] of Object.entries(roles || {})) roleMap[agent] = [...new Set(r)].sort()
    const config = { project, deployment: this.deployment, client, provider, roles: roleMap }
    this._gov = call(() => new native.HandoffGovernor(JSON.stringify(config), Buffer.from(key), policyJson,
      vaultKey == null ? undefined : Buffer.from(vaultKey), crypto.randomBytes(16)))
    this._sink = sink
    this._clock = clock
    this._log = logger
    this.records = []
    this._warnedEngineError = false
    this._restoreFromSink()
  }

  _restoreFromSink() {
    const sink = this._sink
    if (!sink || typeof sink.handoffRecords !== 'function') {
      if (sink && typeof sink.emitHandoffDecision === 'function') {
        this._log.warn('handoff sink stores decisions but cannot restore them: replay protection and the blocked set start empty after a restart')
      }
      return
    }
    try {
      const now = this._now()
      const [recordsJson, total] = sink.handoffRecords(this.project, { now })
      this._gov.restoreFromRecords(typeof recordsJson === 'string' ? recordsJson : JSON.stringify(recordsJson), now, Math.trunc(Number(total)))
    } catch (e) {
      this._log.error(`handoff state could not be restored (${e && e.name}): refusing to start`)
      throw new HandoffError('handoff state unreadable')
    }
  }

  _now() { return Math.max(0, Math.trunc(this._clock())) }

  /** {id, version, digest} of the policy in force. */
  get policy() { return readJson(call(() => this._gov.policyRef())) }

  /**
   * Seal `items` (item objects) from `sender` for `recipients`. Returns the package JSON to hand over. Throws
   * HandoffRefused when Rust refuses (an item that may not be passed on, an original that may not leave, a bad id).
   */
  seal(sender, recipients, items, { ttlS = 3600, packageId } = {}) {
    const draft = { package_id: packageId || crypto.randomBytes(16).toString('hex'), sender, recipients: Array.from(recipients), ttl_s: Math.trunc(ttlS), items: Array.from(items) }
    return call(() => this._gov.seal(JSON.stringify(draft), this._now()), HandoffRefused)
  }

  /**
   * Decide one import. `pkg`: package JSON (string / Buffer) or an object. Returns
   * {verdict: 'allow' | 'redact' | 'block', record, items, vault_entries}. A bad package is blocked and recorded,
   * never thrown; HandoffError('engine_error') only when the core could not decide at all (nothing released).
   */
  importPackage(pkg, recipient) {
    const decision = readJson(call(() => this._gov.importPackage(packageJson(pkg), String(recipient), this._now())))
    const record = decision.record
    this.records.push(record)
    if (this.records.length > RECORDS_KEPT) this.records.shift()
    const sink = this._sink
    if (sink && typeof sink.emitHandoffDecision === 'function') {
      emitQuietly(sink.emitHandoffDecision, sink, record, (e) => this._log.warn(`handoff decision ${record.decision_id} not stored (${e && e.name})`))
    }
    if (record.reasons.some((r) => r.code === 'engine_error') && !this._warnedEngineError) {
      this._warnedEngineError = true
      this._log.warn('handoff import failed closed (engine_error): handoff imports are blocked until the governor is rebuilt; this is logged once per governor')
    }
    if (decision.verdict === 'block') {
      this._log.warn(`handoff to ${record.recipient} blocked: ${record.reasons.map((r) => r.code).join(', ')}`)
    } else if (record.reasons.some((r) => r.effect === 'warn')) {
      this._log.warn(`unverified (legacy) package imported by ${record.recipient}: allowed on a local install only`)
    }
    return decision
  }

  /** A compressed copy of `item` that inherits every restriction (Rust). Throws HandoffError(code). */
  compressItem(item, level = 'O2') { return readJson(call(() => this._gov.compressItem(JSON.stringify(item), String(level)))) }

  /** The blocked set (ids and keyed digests only), for persisting. */
  blocked() { return readJson(call(() => this._gov.blocked())) }

  restoreBlocked(entries) { call(() => this._gov.restoreBlocked(JSON.stringify(entries))) }

  /** The replay set ([{package_id, recipient, expires_at}]), for persisting. */
  replayed() { return readJson(call(() => this._gov.replayed())) }

  restoreReplayed(entries) { call(() => this._gov.restoreReplayed(JSON.stringify(entries), this._now())) }

  /**
   * Operator action: empty the blocked set. It removes the guarantee that blocked content never comes back, so it
   * needs a named `actor` and a `reason` (both non-empty) and is audited: the record goes to
   * `sink.emitHandoffOperatorEvent(record)` when the sink has it (if that throws, nothing is cleared); otherwise a
   * warning is logged.
   */
  clearBlocked(actor, reason) {
    if (typeof actor !== 'string' || !actor.trim() || typeof reason !== 'string' || !reason.trim()) {
      throw new HandoffError('invalid: clearBlocked needs a non-empty actor and reason')
    }
    const entries = this.blocked().length
    const record = { schema: 'cc.handoff.operator/1', action: 'clear_blocked', project: this.project, at: this._now(), actor: actor.trim(), reason: reason.trim(), cleared_entries: entries }
    const sink = this._sink
    if (sink && typeof sink.emitHandoffOperatorEvent === 'function') sink.emitHandoffOperatorEvent(record)
    else this._log.warn(`handoff blocked set cleared by ${record.actor} (${entries} entries): ${record.reason}`)
    call(() => this._gov.clearBlocked())
  }
}

class Handoff {
  constructor(raw) { this.native = raw }
  /** A governor for `project` (see HandoffGovernance). */
  governance(project = 'local', opts = {}) { return new HandoffGovernance(this.native, project, opts) }
  /** A governor with a random in-memory key (never written): packages it seals verify only in this process. */
  ephemeral(project = 'local', opts = {}) { return new HandoffGovernance(this.native, project, { ...opts, key: crypto.randomBytes(32) }) }
}

/** Handoffs over the native addon (`{loadNative}` replaces the loader, for tests). Throws HandoffUnavailable. */
function loadHandoff({ loadNative: loader } = {}) {
  let n
  try { n = loadNative(loader) } catch (e) { throw new HandoffUnavailable(e) }
  if (typeof n.HandoffGovernor !== 'function') throw new HandoffUnavailable(new Error('the addon has no HandoffGovernor'))
  return new Handoff(n)
}

module.exports = {
  loadHandoff, loadNative, Handoff, HandoffGovernance, HandoffError, HandoffRefused, HandoffUnavailable,
  deploymentFromEnv, defaultKeyPath, KEY_ENV, MODE_ENV, RECORDS_KEPT,
}
