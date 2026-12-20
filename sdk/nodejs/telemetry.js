'use strict'
/**
 * Governed telemetry for Node.js: `require('context-compiler/telemetry')`.
 *
 * The Rust decisions (cc-telemetry: the export guard over the field catalog, pseudonyms, the tool-decision classifier,
 * the per-conversation tracker and the allow-rule policy) through the same native addon as the rule engine; this
 * file keeps the host chores (the installation's HMAC key file) and turns JSON text into objects. It decides nothing.
 * The Python counterparts are context_compiler.telemetry_guard, telemetry_catalog, tool_decisions and
 * advisor_tool_decisions.
 *
 * Every failure exports nothing: `filter` answers `{}`, `buildFirings` empty records, `takeDropped` `[]`,
 * `classify` the empty classification, `allowEntry` null, `modelName` / `boundedTool` / `commandClass` `'other'`;
 * never an exception on the export path. Constructors and catalog renderers, which have no safe default, throw
 * TelemetryError. A missing addon throws TelemetryUnavailable from `loadTelemetry()`.
 */
const crypto = require('node:crypto')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { loadNative } = require('./catalog')

const KEY_ENV = 'CC_TELEMETRY_KEY_PATH'
const KEY_RE = /^[0-9a-f]{64}$/
const HEX_RE = /^[0-9a-f]*$/
/** The host facts the catalog is built from when none are given: no component or action value leaves. */
const EMPTY_FACTS = Object.freeze({ components: [], actions: [] })
const EMPTY_RECORDS = () => ({ spans: [], metrics: [], logs: [] })
const EMPTY_CLASSIFICATION = () => ({ decisions: [], unclassified_errors: 0, interrupted: false, unclassified: [] })

class TelemetryUnavailable extends Error {
  constructor(cause) {
    super(`context-compiler telemetry: the native addon is not available (${cause && cause.message ? cause.message : cause}); build it with \`npm run build:native\``)
    this.name = 'TelemetryUnavailable'
    this.cause = cause
  }
}

class TelemetryError extends Error {
  constructor(code) {
    super(code)
    this.name = 'TelemetryError'
    this.code = code
  }
}

const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)

function parseOr(raw, fallback, ok) {
  try {
    const v = JSON.parse(raw)
    return ok(v) ? v : fallback()
  } catch {
    return fallback()
  }
}

function json(v) {
  try { return JSON.stringify(v) ?? 'null' } catch { return 'null' }
}

function defaultKeyPath() {
  const env = (process.env[KEY_ENV] || '').trim()
  return env || path.join(os.homedir(), '.context-compiler', 'telemetry.key')
}

const sleep = (ms) => Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms)

/**
 * This installation's 32-byte HMAC key (a Buffer), created on first use with user-only permissions (mode 0600).
 * null when it cannot be read or written: pseudonymized fields are then dropped, never sent in clear. A file with
 * other content is left alone (delete it to rotate the key). The key is never logged or returned by an API.
 */
function loadOrCreateKey(file) {
  const p = file || defaultKeyPath()
  let last = null
  for (let i = 0; i < 50; i += 1) {
    let text = null
    try {
      text = fs.readFileSync(p, 'ascii').trim()
    } catch (e) {
      if (!e || e.code !== 'ENOENT') return null
    }
    if (text !== null) {
      if (KEY_RE.test(text)) return Buffer.from(text, 'hex')
      // Empty, or a hex prefix that is still growing: another process created it and is writing it.
      if (text.length < 64 && HEX_RE.test(text) && (text === '' || text !== last)) {
        last = text
        sleep(20)
        continue
      }
      return null
    }
    try { fs.mkdirSync(path.dirname(p), { recursive: true }) } catch { return null }
    let fd
    try {
      fd = fs.openSync(p, 'wx', 0o600)
    } catch (e) {
      if (e && e.code === 'EEXIST') continue // lost the race: read the winner's key
      return null
    }
    const key = crypto.randomBytes(32)
    try {
      fs.writeSync(fd, key.toString('hex'))
      fs.closeSync(fd)
      if (process.platform !== 'win32') fs.chmodSync(p, 0o600)
    } catch {
      try { fs.closeSync(fd) } catch { /* already closed */ }
      try { fs.unlinkSync(p) } catch { /* never leave a half-written key behind */ }
      return null
    }
    return key
  }
  return null
}

const keyBuffer = (key) => (key == null ? undefined : Buffer.from(key))

/** The Rust export guard over this host's catalog. Its export methods never throw. */
class ExportGuard {
  constructor(inner) { this._inner = inner }
  get level() { try { return this._inner.level } catch { return 'info' } }
  get pseudonymsEnabled() { try { return this._inner.pseudonymsEnabled === true } catch { return false } }
  get droppedTotal() { try { return Number(this._inner.droppedTotal) } catch { return 0 } }
  allowsLevel(level) { try { return this._inner.allowsLevel(String(level)) === true } catch { return false } }
  /** The attributes of `attrs` that may leave on `signal`, as a new object (`{}` on any failure). */
  filter(signal, attrs) {
    try { return parseOr(this._inner.filter(String(signal), json(attrs)), () => ({}), isObj) } catch { return {} }
  }
  /** The 16-hex pseudonym a pseudonymized field of `value` is exported as; null without a 32-byte key. */
  pseudonym(value) { try { return this._inner.pseudonym(String(value)) ?? null } catch { return null } }
  /** `[[signal, field, reason, count]]` dropped since the last call. */
  takeDropped() { try { return parseOr(this._inner.takeDropped(), () => [], Array.isArray) } catch { return [] } }
  /** True when `value` is something the guard could have exported for the field. */
  conforms(signal, name, value) { try { return this._inner.conforms(String(signal), String(name), json(value)) === true } catch { return false } }
  /** Records `{spans, metrics, logs}` of one finished request (`facts`: RequestFacts). Throws for unreadable facts. */
  buildRequest(facts) {
    let raw
    try { raw = this._inner.buildRequest(json(facts)) } catch (e) {
      if (e && e.message === 'invalid request facts') throw new TelemetryError('invalid_request_facts')
      return EMPTY_RECORDS()
    }
    return parseOr(raw, EMPTY_RECORDS, isObj)
  }
  /** Records of a batch of guard firings (engine Outcome / Decision `firings`); empty records on any failure. */
  buildFirings(firings, at, ids) {
    try {
      return parseOr(this._inner.buildFirings(json(firings), Number(at), ids == null ? null : json(ids)), EMPTY_RECORDS, isObj)
    } catch { return EMPTY_RECORDS() }
  }
  /** Tests only. */
  armTestPanic(token) { this._inner.armTestPanic(token) }
}

/** Per-conversation gap and dedupe state (bounded LRU, in Rust). Never throws. */
class DecisionTracker {
  constructor(inner) { this._inner = inner }
  /** A tool-using response of `conv` ended at `at` (epoch s); `requestId` proposed the calls answered next. */
  responseDone(conv, requestId, at) { try { this._inner?.responseDone(String(conv), String(requestId), Number(at)) } catch { /* never raised */ } }
  /** `[gap ms | null, previous request id | null]`. */
  lookup(conv, arrival) {
    try { return parseOr(this._inner.lookup(String(conv), Number(arrival)), () => [null, null], (v) => Array.isArray(v) && v.length === 2) } catch { return [null, null] }
  }
  /** True when `toolUseId` was already classified in `conv`; otherwise remembers it and returns false. */
  seen(conv, toolUseId) { try { return this._inner.seen(String(conv), String(toolUseId)) === true } catch { return false } }
}

class Telemetry {
  constructor(raw, facts) {
    this.native = raw
    this.factsJson = JSON.stringify(facts || EMPTY_FACTS)
  }

  /** The Rust export guard at `level` (unknown reads as info) with the 32-byte HMAC `key` (none: ids dropped). */
  exportGuard(level = 'info', key = null) {
    try { return new ExportGuard(new this.native.TelemetryGuard(this.factsJson, String(level), keyBuffer(key))) } catch (e) {
      throw new TelemetryError(e && e.message === 'invalid telemetry facts' ? 'invalid_facts' : 'engine_error')
    }
  }

  /** HMAC-SHA256(key, String(value)) as 16 hex characters, computed by the Rust guard. Throws unless a 32-byte key. */
  pseudonym(key, value) {
    const p = this.exportGuard('info', key).pseudonym(String(value))
    if (p === null) throw new TelemetryError('telemetry pseudonym needs a 32-byte key')
    return p
  }

  /** The field catalog (an object). Throws TelemetryError. */
  catalog() {
    try { return JSON.parse(this.native.telemetryCatalogJson(this.factsJson)) } catch { throw new TelemetryError('engine_error') }
  }

  /** The data sheet, `md` or `json` (text). Throws TelemetryError. */
  datasheet(fmt = 'md') {
    try { return this.native.telemetryDatasheet(this.factsJson, String(fmt)) } catch { throw new TelemetryError('engine_error') }
  }

  /** A model name as exported (`other` on any failure). */
  modelName(name) { try { return this.native.telemetryModelName(String(name)) } catch { return 'other' } }
  /** A tool name as exported (`other` on any failure). */
  boundedTool(name) { try { return this.native.telemetryBoundedTool(String(name ?? '')) } catch { return 'other' } }
  /** A Bash command's class (`other` for a non-string or on any failure). */
  commandClass(command) {
    if (typeof command !== 'string') return 'other'
    try { return this.native.telemetryCommandClass(command) } catch { return 'other' }
  }
  /** The client's version from its User-Agent header (`[[name, value]]`, a Headers or a plain object), or ''. */
  clientVersion(headers) {
    let pairs = []
    try {
      if (headers == null) pairs = []
      else if (Array.isArray(headers)) pairs = headers
      else if (typeof headers.entries === 'function') pairs = Array.from(headers.entries())
      else pairs = Object.entries(headers)
    } catch { pairs = [] }
    for (const [k, v] of pairs) {
      if (String(k).toLowerCase() === 'user-agent') {
        try { return this.native.telemetryClientVersion(String(v)) } catch { return '' }
      }
    }
    return ''
  }
  /**
   * `{decisions: [{tool_use_id, tool, command_class, outcome, interrupted}], unclassified_errors, interrupted,
   * unclassified}` for the newest user turn of `body` (an object or its JSON text). Never throws.
   */
  classify(body, client = 'claude_code', version = '', keepUnclassified = false) {
    try {
      const raw = this.native.telemetryClassify(typeof body === 'string' ? body : json(body), String(client), String(version), keepUnclassified === true)
      return parseOr(raw, EMPTY_CLASSIFICATION, isObj)
    } catch { return EMPTY_CLASSIFICATION() }
  }
  /**
   * The canonical, content-free decision JSON (text) of a request's trace steps (`[{component, action, detail?}]`, an
   * array or its JSON text), or null when the input is malformed or the core cannot answer (the caller writes nothing).
   */
  decisionSummary(steps) {
    try { return this.native.telemetryDecisionSummary(typeof steps === 'string' ? steps : json(steps)) } catch { return null }
  }
  /**
   * The decision-summary input (`[{component, action, detail?}]`) of one request from its identity (ids; null for
   * none) and its trace steps (`[[component, action, decision, tokensBefore, tokensAfter, durationMs, detail?]]`),
   * built by the core (the one normaliser every placement uses), or null on malformed input or any failure.
   */
  decisionSteps(identity, steps) {
    try {
      const out = JSON.parse(this.native.telemetryDecisionSteps(JSON.stringify(identity ?? null), JSON.stringify(steps ?? null)))
      return Array.isArray(out) ? out : null
    } catch { return null }
  }
  /** The permissions.allow entry for (tool, class), or null when it must never be suggested (also on any failure). */
  allowEntry(tool, cls) { try { return this.native.telemetryAllowEntry(String(tool ?? ''), String(cls ?? '')) ?? null } catch { return null } }
  /** The policy lists, for display only (`allowEntry` is the only gate). Throws TelemetryError. */
  safetyLists() {
    try { return JSON.parse(this.native.telemetrySafetyLists()) } catch { throw new TelemetryError('engine_error') }
  }
  /** Panics caught so far in the classifier, tracker and policy entry points. */
  bindingPanics() { try { return Number(this.native.telemetryBindingPanics()) } catch { return 0 } }
  /** A tracker (maxConversations = 4096, maxIds = 256); one that cannot be built answers [null, null] / false. */
  decisionTracker({ maxConversations = 4096, maxIds = 256 } = {}) {
    try { return new DecisionTracker(new this.native.DecisionTracker(maxConversations, maxIds)) } catch { return new DecisionTracker(null) }
  }
}

/**
 * Telemetry over the native addon. `facts`: the host's `{components, actions}` (the cc.component / cc.action
 * enums; none: those values never leave). `loadNative` replaces the loader, for tests. Throws TelemetryUnavailable.
 */
function loadTelemetry({ loadNative: loader, facts } = {}) {
  let n
  try { n = loadNative(loader) } catch (e) { throw new TelemetryUnavailable(e) }
  if (typeof n.TelemetryGuard !== 'function') throw new TelemetryUnavailable(new Error('the addon has no TelemetryGuard'))
  return new Telemetry(n, facts)
}

module.exports = {
  loadTelemetry, loadNative, loadOrCreateKey, defaultKeyPath, Telemetry, ExportGuard, DecisionTracker,
  TelemetryError, TelemetryUnavailable, KEY_ENV, EMPTY_FACTS,
}
