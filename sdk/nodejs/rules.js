'use strict'
/**
 * Guard rule engine for Node.js: `require('context-compiler/rules')`.
 *
 * The Rust engine (cc-rules) through a native addon; this file only converts between objects and the addon's JSON
 * text. Contexts, bodies and outcomes use the engine's snake_case JSON keys (run_id, request_id, ...), the same in
 * every host. The action runner (throttles, blocks, webhooks) is RuleHost in rule-host.js.
 */
const path = require('node:path')

class RulesError extends Error {
  constructor(message, errors) {
    super(message)
    this.name = 'RulesError'
    this.errors = errors || []
  }
}

class RulesUnavailable extends Error {
  constructor(cause) {
    super(`context-compiler rules: the native addon is not available (${cause && cause.message ? cause.message : cause}); build it with \`npm run build:native\``)
    this.name = 'RulesUnavailable'
    this.cause = cause
  }
}

let native = null
function loadNative(loader) {
  if (loader) return loader()
  if (!native) native = require(path.join(__dirname, 'native', `cc_rules.${process.platform}-${process.arch}.node`))
  return native
}

const nowS = () => Date.now() / 1000
const text = (v) => (typeof v === 'string' ? v : JSON.stringify(v))

function engineErrors(err) {
  try {
    const v = JSON.parse(err && err.message)
    return Array.isArray(v) ? v : null
  } catch {
    return null
  }
}

function asRulesError(err, what) {
  const errors = engineErrors(err)
  if (!errors) return err
  return new RulesError(`${what}: ${errors.map((e) => `${e.rule_id || '(set)'} ${e.field}: ${e.message}`).join('; ')}`, errors)
}

class RuleEngine {
  constructor(rules, { maxTracked = 10000, prices, loadNative: loader } = {}) {
    let n
    try { n = loadNative(loader) } catch (e) { throw new RulesUnavailable(e) }
    this._native = n
    this._n = new n.NativeRuleEngine(maxTracked)
    this._notify = null
    this._create = () => new n.NativeRuleEngine(maxTracked)
    this._setters = new Map()
    this._settersMax = Math.max(1, maxTracked)
    if (prices !== undefined && prices !== null) this.setPrices(prices)
    if (rules !== undefined && rules !== null) this.loadRules(rules)
  }

  /* Runs a setter on the raw engine and remembers it (by key) so that revive() can replay it. */
  _set(key, method, ...args) {
    const r = this._n[method](...args)
    this._setters.delete(key) // newest last
    this._setters.set(key, [method, args])
    if (this._setters.size > this._settersMax) {
      // bounded like the engine's tables: the oldest per-session / per-day base goes first
      for (const k of this._setters.keys()) {
        if (k.startsWith('setBase:') || k.startsWith('setDayBase:')) { this._setters.delete(k); break }
      }
    }
    return r
  }

  loadRules(rules) {
    try { return JSON.parse(this._set('loadRules', 'loadRules', text(rules))) } catch (e) { throw asRulesError(e, 'invalid rule set') }
  }
  rules() { return JSON.parse(this._n.rules()) }
  setPrices(prices) { this._set('setPrices', 'setPrices', text(prices)) }
  setStops(ids) { this._set('setStops', 'setStops', JSON.stringify(Array.from(ids, String))) }
  setBase(base) { this._set(`setBase:${base && base.root_run_id}`, 'setBase', JSON.stringify(base)) }
  setDayBase(dayKey, cost) { this._set(`setDayBase:${dayKey}`, 'setDayBase', String(dayKey), Number(cost)) }
  setDayOffset(seconds) { this._set('setDayOffset', 'setDayOffset', Math.trunc(seconds)) }

  /**
   * Replaces the raw engine with a fresh one and replays every setter applied so far (rules, prices, stops, bases,
   * day bases, day offset). For a WASM engine after a trap (a `WebAssembly.RuntimeError` poisons the instance); the
   * tracked runs and requests start empty. RuleHost calls it; the engine object stays the same.
   */
  revive() {
    if (!this._create) throw new Error('this engine cannot be re-created: pass { create } to RuleEngine.fromRaw')
    const raw = this._create()
    for (const [method, args] of this._setters.values()) raw[method](...args)
    this._n = raw
  }

  /**
   * Wraps a raw engine with the JSON-string methods (the WASM build's RuleEngine class) in this object API.
   * `notifyMessage`: the build's formatter (WASM `rules_notify_message`); `create`: makes a fresh raw engine, which
   * revive() uses after a trap; `maxTracked`: bound on the remembered per-session / per-day setters.
   */
  static fromRaw(raw, { notifyMessage = null, create = null, maxTracked = 10000 } = {}) {
    const e = Object.create(RuleEngine.prototype)
    e._n = raw
    e._native = null
    e._notify = notifyMessage
    e._create = create
    e._setters = new Map()
    e._settersMax = Math.max(1, maxTracked)
    return e
  }

  /** One notify action's text and webhook body, formatted by this engine's build. */
  notifyMessage(input) {
    const fn = this._notify || (this._native && this._native.rulesNotifyMessage)
    if (!fn) throw new Error('notifyMessage is not available for this engine')
    return JSON.parse(fn(JSON.stringify(input)))
  }
  beforeRequest(ctx, body) { return JSON.parse(this._n.beforeRequest(JSON.stringify({ now: nowS(), ...ctx }), text(body))) }
  afterResponse(ctx) { return JSON.parse(this._n.afterResponse(JSON.stringify({ now: nowS(), ...ctx }))) }
  toolCall(runId, toolUseId, name, input, now = nowS()) {
    return JSON.parse(this._n.toolCall(String(runId), String(toolUseId), String(name), JSON.stringify(input === undefined ? null : input), now))
  }
  toolResult(runId, toolUseId, isError, now = nowS()) { return JSON.parse(this._n.toolResult(String(runId), String(toolUseId), !!isError, now)) }
  tick(now = nowS()) { return JSON.parse(this._n.tick(now)) }
  /** The notification rate gate: true to send now; false means the outcome is "skipped: rate" (nothing sent). */
  notifyTake(ruleId, channel, scopeKey, now = nowS()) { return !!this._n.notifyTake(String(ruleId), String(channel), String(scopeKey || ''), now) }
  /** The send notifyTake allowed at `at` failed: its slot re-opens after the 10 s failure cooldown. */
  notifyFailed(ruleId, channel, scopeKey, at) { this._n.notifyFailed(String(ruleId), String(channel), String(scopeKey || ''), at) }
  noteIndirectInjection(runId, count) { this._n.noteIndirectInjection(String(runId), Math.max(0, count | 0)) }
  requestDone(runId, rootRunId, requestId) { this._n.requestDone(String(runId), String(rootRunId || runId), String(requestId)) }
  slotWait(runId, rootRunId, requestId, now = nowS()) { return JSON.parse(this._n.slotWait(String(runId), String(rootRunId || runId), String(requestId), now)) }
  status(session = null, now = nowS()) { return JSON.parse(this._n.status(session === null ? undefined : String(session), now)) }
  activeConversations(now = nowS()) { return JSON.parse(this._n.activeConversations(now)) }

  static validate(rules, opts = {}) { return JSON.parse(loadNative(opts.loadNative).rulesValidate(text(rules))) }
  static describe(rule, opts = {}) {
    try { return loadNative(opts.loadNative).rulesDescribe(JSON.stringify(rule)) } catch (e) { throw asRulesError(e, 'invalid rule') }
  }
  /** What a rule's `repeat` means at `value` of its watched metric: {repeat, applies, metric, limit, level, next_at}. */
  static repeatView(rule, value, opts = {}) {
    try { return JSON.parse(loadNative(opts.loadNative).rulesRepeatView(JSON.stringify(rule), Number(value))) } catch (e) { throw asRulesError(e, 'invalid rule') }
  }
  static catalogue(opts = {}) { return JSON.parse(loadNative(opts.loadNative).rulesCatalogue()) }
  static templates(opts = {}) { return JSON.parse(loadNative(opts.loadNative).rulesTemplates()) }
  /** One notify action's text and webhook body, formatted by the engine (the same text in every host). */
  static notifyMessage(input, opts = {}) { return JSON.parse(loadNative(opts.loadNative).rulesNotifyMessage(JSON.stringify(input))) }
}

const reconcileFailed = (e) => (e instanceof Error && /^[a-z_]+$/.test(e.message) ? e.message : 'engine_error')

/**
 * Gateway reconciliation (cc-rules `reconcile`). Each call answers an object, and a failure answers its closed form:
 * `replyFacts` all-null facts with `error`, `parseLogs` no rows with `error`, `reconcile` the `unknown` verdict with
 * `error` (nothing is ever reported matched or ok on a failure). Never throws.
 */
const gatewayReconcile = {
  replyFacts(kind, headers, opts = {}) {
    try { return JSON.parse(loadNative(opts.loadNative).rulesReconcileFacts(String(kind), JSON.stringify(headers))) } catch (e) {
      return { gateway_call_id: null, provisional_cost_micros: null, gateway_cache_hit: false, cache_status: null, error: reconcileFailed(e) }
    }
  },
  parseLogs(kind, page, opts = {}) {
    const text = typeof page === 'string' ? page : JSON.stringify(page)
    try {
      const n = loadNative(opts.loadNative)
      return JSON.parse(Array.isArray(opts.ccKeys) ? n.rulesReconcileParseKeyed(String(kind), text, JSON.stringify(opts.ccKeys)) : n.rulesReconcileParse(String(kind), text))
    } catch (e) {
      return { rows: [], rejected: {}, page: null, total_pages: null, error: reconcileFailed(e) }
    }
  },
  reconcile(ccRows, gwRows, prices, params = {}, opts = {}) {
    try {
      return JSON.parse(loadNative(opts.loadNative).rulesReconcileRun(JSON.stringify(ccRows), JSON.stringify(gwRows), JSON.stringify(prices), JSON.stringify(params)))
    } catch (e) { return { verdict: 'unknown', error: reconcileFailed(e) } }
  },
}

module.exports = { gatewayReconcile, RuleEngine, RulesError, RulesUnavailable, loadNative }

// ---- Workspace budgets (C3 R2 slice 4) ------------------------------------------------------------------------------
//
// A thin wrapper over the budget book in Rust (crates/cc-rules/src/budget.rs, bound as the addon's BudgetBook); the
// Node twin of python/context_compiler/budgets.py. It decides nothing: it sends JSON text, reads the answers, and turns
// every failure into a fixed answer that is never an exception.
//
// - BudgetBook#check always returns a well-formed verdict. When the binding fails (an engine error, a poisoned book or
//   an answer that does not read), the verdict is spec 5.2 step 4 with the last loaded fail mode (`open` before any
//   load): allow / budget_unknown or unavailable / budget_unavailable. Steps 1 and 3 still hold: a workspace the last
//   load gave no budget answers allow / no_budget, and a (workspace, period) this book already answered
//   block / budget_exhausted stays blocked (known exhaustion never fails open). What a book that never loaded a set
//   answers, and what a time that is not a finite number means, budget.rs decides (the fail mode, keeping a known
//   exhaustion; charge and setShared refuse such a time); this wrapper only passes a non-number time as NaN.
// - Mutators answer {ok: true, ...} or {ok: false, error: <fixed code>}; `broken` says the binding answered
//   engine_error (the book is poisoned: the host builds a new one, and carryReported(old) keeps `first` once per
//   (workspace, period, reason) across the rebuild).

const BUDGET_ENGINE_ERROR = 'engine_error'
const BUDGET_FAIL_MODES = ['open', 'closed']
/** The (action, reason) pairs a verdict can carry (budget.rs, spec 5.2). */
const BUDGET_PAIRS = new Set([
  'allow/no_budget', 'allow/within', 'allow/budget_unknown',
  'warn/budget_warning', 'warn/budget_exceeded',
  'block/budget_exhausted',
  'unavailable/budget_unavailable',
])
const BUDGET_REASONS = new Set([...BUDGET_PAIRS].map((p) => p.split('/')[1]))
/** Reasons the host reports once per (workspace, period) (`first`). */
const BUDGET_REPORTED_ONCE = ['budget_warning', 'budget_exceeded', 'budget_exhausted', 'budget_unknown', 'budget_unavailable']
/** The most `first` keys a book remembers before it starts over (budgets.MAX_REPORTED). */
const BUDGET_MAX_REPORTED = 100_000
const STATUS_INTS = ['forecast_micros', 'unpriced_requests', 'unflushed_micros']

const isInt = (v) => typeof v === 'number' && Number.isInteger(v)
const isNum = (v) => typeof v === 'number' && Number.isFinite(v)
const isPlain = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)
/** An amount the binding can take as an integer: a finite number, else null (structural only; budgets.py `_finite`). */
const finite = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : null)
/** `now` as the number the binding takes: a number as is, anything else (null, '', a bool — which napi or Number()
 *  would turn into 0) as NaN. budget.rs decides what a time that is not a finite number means (budgets.py `_time`). */
const time = (v) => (typeof v === 'number' ? v : NaN)

/** A verdict as budget.rs writes it: a known (action, reason) pair, ids as text, numbers as numbers. */
function wellFormed(v) {
  return isPlain(v) && BUDGET_PAIRS.has(`${v.action}/${v.reason}`)
    && typeof v.workspace === 'string' && typeof v.period === 'string'
    && isInt(v.spent_micros) && isInt(v.limit_micros) && isNum(v.pct)
    && isNum(v.resets_at_s) && (v.stale_s === null || isNum(v.stale_s))
    && typeof v.first === 'boolean'
}

function wellFormedStatus(v) {
  // forecast_micros is null when budget.rs has no time to extrapolate from
  return wellFormed(v) && STATUS_INTS.every((k) => isInt(v[k]) || (k === 'forecast_micros' && v[k] === null))
    && [null, 'warn', 'block'].includes(v.enforce) && (v.warn_pct === null || isInt(v.warn_pct))
}

/** JSON text for a binding argument: a string as is, anything else stringified; null when it cannot be. */
function jsonText(value) {
  if (typeof value === 'string') return value
  try {
    const t = JSON.stringify(value === undefined ? null : value)
    return typeof t === 'string' ? t : null
  } catch {
    return null
  }
}

function decode(raw) {
  try { return JSON.parse(raw) } catch { return null }
}

const errorCode = (err) => (err && err.message === BUDGET_ENGINE_ERROR ? BUDGET_ENGINE_ERROR : 'invalid')

/** The addon, or null when it does not load (the free functions then answer their fallbacks). */
function budgetNative(loader) {
  try { return loadNative(loader) } catch { return null }
}

/** periodOf without the binding (used only when the binding fails): the UTC calendar month of `now`. */
function periodFallback(now) {
  let t = finite(now)
  if (t === null || t < 0 || t > 8.64e12) t = 0
  const d = new Date(t * 1000)
  const y = d.getUTCFullYear()
  const m = d.getUTCMonth()
  return { key: `${String(y).padStart(4, '0')}-${String(m + 1).padStart(2, '0')}`, start_s: Date.UTC(y, m, 1) / 1000, end_s: Date.UTC(y, m + 1, 1) / 1000 }
}

/** The budget period containing `now`: {key: "YYYY-MM", start_s, end_s} (UTC calendar month). Never throws. */
function budgetPeriodOf(now, opts = {}) {
  let p = null
  try { p = decode(budgetNative(opts.loadNative).budgetPeriodOf(finite(now) ?? NaN)) } catch { p = null }
  if (isPlain(p) && typeof p.key === 'string' && isNum(p.start_s) && isNum(p.end_s)) return p
  return periodFallback(now)
}

/** The linear run-rate to the end of `now`'s period (micro-dollars); null when the binding fails. */
function budgetForecastOf(spentMicros, now, opts = {}) {
  const spent = finite(spentMicros)
  if (spent === null) return null
  try {
    const out = budgetNative(opts.loadNative).budgetForecastOf(Math.trunc(spent), time(now))
    return isInt(out) ? out : null
  } catch {
    return null
  }
}

/** A decimal dollar amount as text ("500.00", at most 2 decimals, 0 < amount <= $10,000,000) as micro-dollars; null
 *  for anything else (budget.rs decides). */
function budgetUsdToMicros(value, opts = {}) {
  if (typeof value !== 'string') return null
  try {
    const out = budgetNative(opts.loadNative).budgetUsdToMicros(value)
    return isInt(out) && out > 0 ? out : null
  } catch {
    return null
  }
}

/** The client-facing message for a verdict (built in Rust from ids and numbers and the sanitized name); a fixed message
 *  naming the reason when the binding fails. */
function budgetRefusalMessage(verdict, workspaceName, opts = {}) {
  let reason = isPlain(verdict) ? verdict.reason : null
  let out = null
  try {
    const t = jsonText(verdict)
    out = t === null ? null : budgetNative(opts.loadNative).budgetRefusalMessage(t, String(workspaceName))
  } catch {
    out = null
  }
  if (typeof out === 'string' && out) return out
  if (!BUDGET_REASONS.has(reason)) reason = 'budget_unknown'
  return `AgentQila: ${reason}.`
}

/** Spec 5.2 steps 1, 3 and 4 without the binding. */
function budgetFallback(workspace, now, fail, budgeted, exhausted, opts) {
  const p = budgetPeriodOf(now, opts)
  const v = { workspace, period: p.key, spent_micros: 0, limit_micros: 0, pct: 0, resets_at_s: p.end_s, stale_s: null, first: false }
  if (exhausted) Object.assign(v, exhausted, { action: 'block', reason: 'budget_exhausted' })
  else if (budgeted === false) Object.assign(v, { action: 'allow', reason: 'no_budget' })
  else if (fail === 'closed') Object.assign(v, { action: 'unavailable', reason: 'budget_unavailable' })
  else Object.assign(v, { action: 'allow', reason: 'budget_unknown' })
  // the action and reason first, as budget.rs writes them
  return { action: v.action, reason: v.reason, ...v }
}

const statusNulls = (v) => {
  for (const k of STATUS_INTS) v[k] = null
  v.enforce = null
  v.warn_pct = null
  return v
}

/** Status for pages from a database total (`budget` is {workspace, limit_usd, warn_pct, enforce} or null). Always a
 *  well-formed status: when the binding fails or refuses the budget, the fail-mode answer with null numbers. */
function budgetStatusOf(budget, spentMicros, now, fail = 'open', stale = false, opts = {}) {
  fail = BUDGET_FAIL_MODES.includes(fail) ? fail : 'open'
  const spent = finite(spentMicros)
  let out = null
  try {
    if (spent !== null) {
      out = decode(budgetNative(opts.loadNative).budgetStatusOf(jsonText(budget) || '', Math.trunc(spent), time(now), fail, !!stale))
    }
  } catch {
    out = null
  }
  if (wellFormedStatus(out)) return out
  const ws = isPlain(budget) && typeof budget.workspace === 'string' ? budget.workspace : ''
  return statusNulls(budgetFallback(ws, now, fail, null, null, opts))
}

/**
 * One replica's budget book. Never throws once built (see above for the answers on failure); the constructor throws
 * RulesUnavailable when the native addon does not load.
 */
class BudgetBook {
  constructor({ loadNative: loader } = {}) {
    let n
    try { n = loadNative(loader) } catch (e) { throw new RulesUnavailable(e) }
    this._opts = { loadNative: () => n }
    this._n = new n.BudgetBook()
    this._fail = 'open'
    this._budgeted = null // workspaces of the last successful load (null: never loaded)
    this._exhausted = new Map() // `${workspace}\u0000${period}` -> the block verdict's numbers
    this._reported = new Set() // `${workspace}\u0000${period}\u0000${reason}` already answered with `first` (core or fallback)
    this.broken = false
  }

  /** The fail mode of the last successful load (`open` before any). */
  get fail() { return this._fail }

  /** Take over what `old` (the book this one replaces) already reported, so `first` stays once per replica and
   *  (workspace, period, reason) across an engine error and a rebuild. */
  carryReported(old) {
    if (old && old._reported instanceof Set) for (const k of old._reported) this._reported.add(k)
  }

  /** `first` at most once per (workspace, period, reason) for this book and the ones it replaced, whether the core
   *  or the fallback answered it. */
  _first(v) {
    if (v.first && BUDGET_REPORTED_ONCE.includes(v.reason)) {
      const key = `${v.workspace}\u0000${v.period}\u0000${v.reason}`
      if (this._reported.has(key)) {
        v.first = false
      } else {
        if (this._reported.size >= BUDGET_MAX_REPORTED) this._reported.clear()
        this._reported.add(key)
      }
    }
    return v
  }

  _mutate(method, ...args) {
    try {
      return { ok: true, value: this._n[method](...args) }
    } catch (err) {
      const code = errorCode(err)
      if (code === BUDGET_ENGINE_ERROR) this.broken = true
      return { ok: false, error: code }
    }
  }

  /** Replace the budgets and fail mode: {ok: true, count}; on an invalid set the previous one stays
   *  ({ok: false, error: 'invalid' | 'engine_error'}). */
  load(book) {
    const t = jsonText(book)
    if (t === null) return { ok: false, error: 'invalid' }
    const r = this._mutate('load', t)
    if (!r.ok) return r
    const doc = decode(t)
    const d = isPlain(doc) ? doc : {}
    this._fail = BUDGET_FAIL_MODES.includes(d.fail) ? d.fail : 'open'
    this._budgeted = new Set((Array.isArray(d.budgets) ? d.budgets : []).filter(isPlain).map((b) => b.workspace))
    return { ok: true, count: r.value }
  }

  /** Replace the price table (the same table the dashboard prices usage with). */
  setPrices(prices) {
    const t = jsonText(prices)
    if (t === null) return { ok: false, error: 'invalid' }
    const r = this._mutate('setPrices', t)
    return r.ok ? { ok: true } : r
  }

  /** Price one reply's usage into the unflushed delta: {ok: true, micros}. */
  charge(workspace, model, usage, now, family) {
    const t = jsonText(usage)
    if (t === null) return { ok: false, error: 'invalid' }
    // family (C3 R4 RA32): 'anthropic' | 'openai_chat' | 'openai_responses' when known; '' detects the usage shape
    const r = this._mutate('charge', String(workspace), String(model || ''), t, time(now), String(family || ''))
    return r.ok ? { ok: true, micros: r.value } : r
  }

  /** The unflushed deltas for a flush [{workspace, period, micros, requests}]; [] when the book is broken. */
  takeDeltas() {
    let out = null
    try { out = decode(this._n.takeDeltas()) } catch { out = null }
    if (Array.isArray(out)) return out
    this.broken = true
    return []
  }

  /** Put deltas back after a failed flush. */
  restoreDeltas(deltas) {
    const t = jsonText(deltas)
    if (t === null) return { ok: false, error: 'invalid' }
    const r = this._mutate('restoreDeltas', t)
    return r.ok ? { ok: true } : r
  }

  /** Replace the shared totals with the read that follows a flush ({periods, totals}). */
  setShared(shared, now) {
    const t = jsonText(shared)
    if (t === null) return { ok: false, error: 'invalid' }
    const r = this._mutate('setShared', t, time(now))
    return r.ok ? { ok: true } : r
  }

  _fallback(workspace, now) {
    const budgeted = this._budgeted === null ? null : this._budgeted.has(workspace)
    let exhausted
    if (!Number.isFinite(time(now))) {
      // no period without a time: the latest period this book saw the workspace blocked in still blocks
      let latest = null
      for (const [key, nums] of this._exhausted) {
        const [ws, period] = key.split('\u0000')
        if (ws === workspace && (latest === null || period > latest.period)) latest = { period, nums }
      }
      exhausted = latest && latest.nums
    } else {
      exhausted = this._exhausted.get(`${workspace}\u0000${budgetPeriodOf(now, this._opts).key}`)
    }
    return budgetFallback(workspace, now, this._fail, budgeted, exhausted, this._opts)
  }

  /** The verdict for one request of `workspace` (always well-formed; see above). */
  check(workspace, now) {
    workspace = String(workspace)
    let v = null
    try { v = decode(this._n.check(workspace, time(now))) } catch { v = null }
    if (v === null || (isPlain(v) && v.error === BUDGET_ENGINE_ERROR)) this.broken = true
    if (wellFormed(v)) {
      // Remember only what the core answered last for this (workspace, period): a block it returned, dropped when it
      // answers anything else (a raised limit or a switch to warn unblocks in the core, so here too).
      const key = `${workspace}\u0000${v.period}`
      if (v.action === 'block') this._exhausted.set(key, { spent_micros: v.spent_micros, limit_micros: v.limit_micros, pct: v.pct })
      else this._exhausted.delete(key)
      return this._first(v)
    }
    v = this._fallback(workspace, now)
    v.first = BUDGET_REPORTED_ONCE.includes(v.reason)
    return this._first(v)
  }

  /** The status for pages (always well-formed; the fail-mode answer with null numbers on failure). */
  status(workspace, now) {
    workspace = String(workspace)
    let v = null
    try { v = decode(this._n.status(workspace, time(now))) } catch { v = null }
    if (wellFormedStatus(v)) return v
    return statusNulls(this._fallback(workspace, now))
  }
}

Object.assign(module.exports, {
  BudgetBook, budgetPeriodOf, budgetStatusOf, budgetForecastOf, budgetRefusalMessage, budgetUsdToMicros,
  BUDGET_PAIRS, BUDGET_REPORTED_ONCE,
})
// rule-host.js requires ./rules lazily (inside the RuleHost constructor): the two files do not load each other here
Object.assign(module.exports, require('./rule-host'))
