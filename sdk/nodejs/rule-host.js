'use strict'
/**
 * RuleHost: the Node.js action runner for the guard rule engine (the native addon, or the WASM build through
 * RuleEngine.fromRaw). The engine decides everything (edits, tool results read from the body, wait lengths, slot
 * polling, notification text); this file only sleeps, fetches, calls the app back and runs a timer.
 *
 * - Blocks throw GuardBlocked before anything is sent; it is the only error ever thrown at the app.
 * - Throttles: the engine's `throttle.wait_ms` is slept; a request queued for a subagent slot keeps calling
 *   `slotWait` (sleeping the `wait_ms` it answers) and finally sends the slot answer's `outcome.request` (or the
 *   original body). With `throttle: 'advisory'` nothing waits: the throttle is reported to onRecord.
 * - notify actions are delivered in the background (webhooks: 5 s timeout, at most 2 retries, redirects refused);
 *   statusline notices are kept in `notices`; firings and tag / advisor_note / audit / stop_session go to onRecord.
 * - Fail open: when the engine is missing or fails, requests pass unchanged and onError hears about it. An invalid
 *   `rules` option is not a request failure: the constructor throws RulesError (the app learns at startup). A
 *   `WebAssembly.RuntimeError` (a trap poisons a WASM instance) re-creates the engine with every setter replayed.
 */
const WEBHOOK_TIMEOUT_MS = 5000
const WEBHOOK_BACKOFF_MS = [1000, 3000]
const RECORD_ACTIONS = new Set(['tag', 'advisor_note', 'audit', 'stop_session'])
const NOTICES_MAX = 5
/* A loop guard only: the engine ends every slot wait within 60 s of the check (polls sleep >= 1 ms). */
const MAX_SLOT_POLLS = 100000
const BLOCKED = 'Context Compiler guard: request blocked'

class GuardBlocked extends Error {
  constructor(message, outcome = null) {
    super(message)
    this.name = 'GuardBlocked'
    this.outcome = outcome
  }
}

const realSleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
/* Background waits (webhook backoff) must not keep a short-lived script alive. */
const unrefSleep = (ms) => new Promise((resolve) => {
  const t = setTimeout(resolve, ms)
  if (t.unref) t.unref()
})
const errName = (e) => (e && e.name ? e.name : 'Error')
const isTrap = (e) => typeof WebAssembly !== 'undefined' && e instanceof WebAssembly.RuntimeError

class RuleHost {
  constructor(opts = {}) {
    const { RuleEngine, RulesError } = require('./rules')
    this.channels = opts.channels || {}
    this.runUrl = opts.runUrl || null
    this.client = opts.client || 'node'
    this.onWarn = opts.onWarn || null
    this.onRecord = opts.onRecord || null
    this.onError = opts.onError || null
    this.sleep = opts.sleep || realSleep
    this._bgSleep = opts.sleep || unrefSleep
    this.now = opts.now || (() => Date.now() / 1000)
    this.fetch = opts.fetch || globalThis.fetch
    this.backoff = opts.webhookBackoffMs || WEBHOOK_BACKOFF_MS
    this.throttle = opts.throttle === 'advisory' ? 'advisory' : 'wait'
    this.notices = []
    this._sending = new Set()
    this._names = null
    this._tick = null
    this.engine = opts.engine || null
    if (!this.engine) {
      // No engine (addon missing or failing to start): fail open, every request passes and onError hears why.
      try { this.engine = new RuleEngine(undefined, { loadNative: opts.loadNative }) } catch (e) { this._error(e) }
    }
    if (this.engine && opts.rules !== undefined && opts.rules !== null) {
      // An invalid rule set is a configuration error, not a request error: RulesError reaches the caller here (as
      // Python's ValueError does) instead of silently disabling every rule. Anything else fails open.
      try { this.engine.loadRules(opts.rules) } catch (e) {
        if (e instanceof RulesError) throw e
        this._fail(e)
      }
    }
  }

  _safe(fn, arg) {
    if (!fn) return
    try { fn(arg) } catch { /* an app callback must never break a request */ }
  }

  _error(e) { this._safe(this.onError, e) }

  _record(r) { this._safe(this.onRecord, r) }

  /* An engine call failed: report it; a WASM trap poisoned the instance, so re-create it (setters replayed). */
  _fail(e) {
    this._error(e)
    if (isTrap(e) && this.engine && typeof this.engine.revive === 'function') {
      try { this.engine.revive() } catch (r) { this._error(r) }
      this._names = null
    }
  }

  loadRules(rules) {
    if (!this.engine) return null
    const s = this.engine.loadRules(rules)
    this._names = null
    return s
  }

  _ruleName(id) {
    if (!this._names) {
      try { this._names = new Map(this.engine.rules().map((r) => [r.id, r.name || r.id])) } catch { this._names = new Map() }
    }
    return this._names.get(id) || id
  }

  async before(ctx, body) {
    const seen = { base: null } // the request once the engine registered it: released if anything fails after
    try {
      return await this._before(ctx, body, seen)
    } catch (e) {
      if (e instanceof GuardBlocked) throw e
      this._fail(e)
      if (seen.base) this.done(seen.base)
      return { body, outcome: null, requestId: seen.base ? seen.base.request_id : (ctx && ctx.request_id) || null, warnings: [] }
    }
  }

  async _before(ctx, body, seen = {}) {
    const pass = () => ({ body, outcome: null, requestId: ctx.request_id || null, warnings: [] })
    if (!this.engine) return pass()
    const runId = ctx.run_id
    const root = ctx.root_run_id || runId
    let out
    try {
      out = this.engine.beforeRequest({ client: this.client, ...ctx, now: ctx.now ?? this.now(), advisory: this.throttle === 'advisory' }, body)
    } catch (e) {
      this._fail(e)
      return pass()
    }
    const requestId = out.request_id
    const base = { run_id: runId, root_run_id: root, request_id: requestId }
    seen.base = base
    for (const o of out.tool_results || []) this._report(o, { ...base, request_id: null })
    let final = out
    let poll = null
    if (!out.block) {
      try {
        ({ final, poll } = await this._throttle(out, base))
      } catch (e) {
        this._fail(e) // forwarded as the engine last answered (a queued request: unchanged)
      }
    }
    this._report(final, base)
    // new guard event rows (warnings and blocks, deduplicated by the engine), the slot answer's included
    for (const ev of [...((final.guard && final.guard.events) || []), ...((poll && poll.events) || [])]) this._record({ type: 'guard_event', ...base, event: ev })
    const slotBlock = poll && typeof poll.block === 'string' ? poll.block : null
    if (final.block || slotBlock !== null) {
      this.done(base)
      const msg = slotBlock !== null ? slotBlock : (final.guard && final.guard.block && final.guard.block.message)
      throw new GuardBlocked(msg || BLOCKED, final)
    }
    const findings = (final.guard && final.guard.findings) || []
    const warnings = findings.filter((f) => f.action === 'warn').map((f) => f.message)
    if (poll && poll.over === 'warn' && poll.message) warnings.push(poll.message)
    for (const w of warnings) this._safe(this.onWarn, w)
    return { body: final.request || body, outcome: final, requestId, warnings }
  }

  /* Runs the engine's throttle: returns the outcome to record and send, and the slot answer (if any). */
  async _throttle(out, base) {
    const t = out.throttle
    if (!t || (!t.wait_ms && !t.slot_wait)) return { final: out, poll: null }
    if (this.throttle === 'advisory') {
      this._record({ type: 'throttle', run_id: base.run_id, root_run_id: base.root_run_id, request_id: base.request_id, wait_ms: t.wait_ms, slot_wait: t.slot_wait, notes: t.notes })
      return { final: out, poll: null }
    }
    if (t.wait_ms) await this.sleep(t.wait_ms)
    if (!t.slot_wait) return { final: out, poll: null }
    for (let i = 0; i < MAX_SLOT_POLLS; i++) {
      const p = this.engine.slotWait(base.run_id, base.root_run_id, base.request_id, this.now())
      if (p.state === 'wait') {
        await this.sleep(p.wait_ms)
        continue
      }
      return { final: p.outcome || out, poll: p }
    }
    throw new Error('cc-rules: the subagent slot wait did not end (is the clock moving?); the request goes out unchanged')
  }

  _report(out, base, findings = (out && out.guard && out.guard.findings) || []) {
    if (!out) return
    // an `applied` firing is a deferred block recorded (done) when it fired: recording it again would count it twice
    for (const f of out.firings || []) if (f.outcome !== 'applied') this._record({ type: 'firing', ...base, firing: f })
    for (const a of out.actions || []) {
      if (a.action === 'notify') this._notify(a, out, base, findings)
      else if (RECORD_ACTIONS.has(a.action)) this._record({ type: a.action, ...base, rule_id: a.rule_id, params: a.params })
    }
  }

  _notify(a, out, base, findings) {
    const channel = String((a.params && a.params.channel) || '')
    const report = (outcome) => this._record({ type: 'notify', ...base, rule_id: a.rule_id, channel, outcome })
    const ch = this.channels[channel]
    if (!ch) return report('skipped: unknown channel')
    const cfg = ch.config || ch
    const firing = (out.firings || []).find((f) => f.rule_id === a.rule_id) || {}
    let msg
    try {
      const finding = findings.find((f) => f.kind === a.rule_id)
      msg = this.engine.notifyMessage({
        rule_id: a.rule_id, rule_name: this._ruleName(a.rule_id), matched: firing.matched || {}, run_id: base.run_id || null,
        root_run_id: base.root_run_id || null, message: finding ? finding.message : 'rule fired',
        template: (a.params && a.params.template) || null, format: ch.kind === 'webhook' ? cfg.format || 'json' : 'json',
        run_url: this.runUrl, at: this.now(),
      })
    } catch (e) {
      this._fail(e)
      return report(`failed: ${errName(e)}`)
    }
    if (ch.kind === 'statusline') {
      this.notices.unshift({ rule: this._ruleName(a.rule_id), message: msg.text, at: this.now() })
      this.notices.length = Math.min(this.notices.length, NOTICES_MAX)
      return report('done')
    }
    if (ch.kind !== 'webhook') return report(`skipped: ${ch.kind} channels are not supported in Node`)
    // the engine's rate gate: one send per (rule, channel, scope instance) per 60 s; a failed send re-opens in 10 s
    const scope = String(firing.scope_key || '')
    const at = this.now()
    let open = true
    try { open = this.engine.notifyTake(a.rule_id, channel, scope, at) } catch (e) { this._fail(e) }
    if (!open) return report('skipped: rate')
    const failed = (outcome) => {
      if (outcome.startsWith('failed')) {
        try { this.engine.notifyFailed(a.rule_id, channel, scope, at) } catch (e) { this._fail(e) }
      }
      report(outcome)
    }
    const p = this._sendWebhook(cfg, msg.payload).then(failed, (e) => failed(`failed: ${errName(e)}`))
    this._sending.add(p)
    p.then(() => this._sending.delete(p))
    return undefined
  }

  async _sendWebhook(cfg, payload) {
    let result = 'failed: error'
    for (let attempt = 0; attempt <= this.backoff.length; attempt++) {
      let retry = true
      try {
        const r = await this.fetch(cfg.url, {
          method: 'POST', headers: { 'Content-Type': 'application/json', ...(cfg.headers || {}) }, body: JSON.stringify(payload),
          redirect: 'manual', signal: AbortSignal.timeout(WEBHOOK_TIMEOUT_MS),
        })
        if (r.status >= 200 && r.status < 300) return 'done'
        result = `failed: HTTP ${r.status}`
        retry = r.status >= 500 || r.status === 429
      } catch (e) {
        result = `failed: ${errName(e)}` // the message may carry the URL: only the type is kept
      }
      if (!retry || attempt >= this.backoff.length) break
      await this._bgSleep(this.backoff[attempt])
    }
    return result
  }

  after(ctx) {
    if (!this.engine) return null
    const base = { run_id: ctx.run_id, root_run_id: ctx.root_run_id || ctx.run_id, request_id: ctx.request_id || null }
    try {
      const out = this.engine.afterResponse({
        client: this.client, ...base, now: ctx.now ?? this.now(), model: ctx.model || null, usage: ctx.usage || {},
        content: Array.isArray(ctx.content) ? ctx.content : null,
      })
      this._report(out, base)
      for (const o of out.tool_calls || []) this._report(o, base)
      return out
    } catch (e) {
      this._fail(e)
      return null
    } finally {
      this.done(base)
    }
  }

  done(ctx) {
    if (!this.engine || !ctx || !ctx.request_id) return
    try { this.engine.requestDone(ctx.run_id, ctx.root_run_id || ctx.run_id, ctx.request_id) } catch (e) { this._fail(e) }
  }

  startTick(intervalMs = 30000) {
    if (this._tick || !this.engine) return
    this._tick = setInterval(() => {
      try { this._report(this.engine.tick(this.now()), { run_id: null, root_run_id: null, request_id: null }) } catch (e) { this._fail(e) }
    }, intervalMs)
    if (this._tick.unref) this._tick.unref()
  }

  stop() {
    if (this._tick) clearInterval(this._tick)
    this._tick = null
  }

  async flush() {
    while (this._sending.size) await Promise.allSettled([...this._sending])
  }
}

/* `fn` once, whatever calls it first. */
function once(fn) {
  let called = false
  return () => {
    if (called) return
    called = true
    fn()
  }
}

/* The caller's headers without content-length (any case): a changed body has another length. Plain object, array
   of pairs or Headers. */
function dropContentLength(headers) {
  if (!headers) return headers
  if (typeof Headers !== 'undefined' && headers instanceof Headers) {
    const h = new Headers(headers)
    h.delete('content-length')
    return h
  }
  if (Array.isArray(headers)) return headers.filter((kv) => String(kv[0]).toLowerCase() !== 'content-length')
  const out = {}
  for (const [k, v] of Object.entries(headers)) if (k.toLowerCase() !== 'content-length') out[k] = v
  return out
}

/* Streams the app never reads to the end: when one is garbage-collected its request is released (the subagent slot
   freed). The held value is the release itself (it must not reference the stream); a stream that ends normally
   unregisters first, so each request is released exactly once either way. */
const unconsumed = typeof FinalizationRegistry === 'function'
  ? new FinalizationRegistry((release) => { try { release() } catch { /* never throw from a finalizer */ } })
  : null

/* Ties `release` to `target`'s lifetime. Returns the function the stream calls when it ends normally. */
function releaseWhenCollected(release) {
  const token = {}
  let tracked = false
  return {
    end() {
      if (tracked) unconsumed.unregister(token)
      release()
    },
    track(t) {
      if (unconsumed) {
        unconsumed.register(t, release, token)
        tracked = true
      }
      return t
    },
  }
}

/* A body stream that calls `end` once when it finishes, fails, is cancelled or aborted. Nothing is read upstream
   until the app reads (highWaterMark 0), so an unread stream holds no pending read and can be collected. */
function streamWithEnd(body, end) {
  const reader = body.getReader()
  return new ReadableStream({
    async pull(ctrl) {
      let r
      try { r = await reader.read() } catch (e) { end(); ctrl.error(e); return }
      if (r.done) { end(); ctrl.close() } else ctrl.enqueue(r.value)
    },
    cancel(reason) {
      end()
      return reader.cancel(reason)
    },
  }, { highWaterMark: 0 })
}

/* Response headers for a body that undici already decoded. */
function decodedHeaders(res) {
  const headers = new Headers(res.headers)
  headers.delete('content-encoding')
  headers.delete('content-length')
  return headers
}

/* A fetch that runs the guard on JSON POSTs carrying `messages` (Anthropic Messages API style; a string body in
   `init`). Unchanged bodies go out byte for byte (a changed one without the caller's content-length); non-streamed
   JSON responses report their usage and tool calls. A streamed response gets the check only (its usage is not
   counted: no SSE parsing here), and its subagent slot is released when the stream ends, fails or is cancelled, or
   when the app drops it unread and it is garbage-collected. */
function guardFetch(host, { runId, rootRunId, fetch: fetchImpl = globalThis.fetch } = {}) {
  if (!runId) throw new Error('guardFetch needs a runId (your session or conversation id)')
  return async function guardedFetch(url, init) {
    let body = null
    if (init && typeof init.body === 'string' && String(init.method || 'GET').toUpperCase() === 'POST') {
      try { body = JSON.parse(init.body) } catch { body = null }
    }
    if (!body || typeof body !== 'object' || !Array.isArray(body.messages)) return fetchImpl(url, init)
    const ctx = { run_id: runId, root_run_id: rootRunId || runId }
    const g = await host.before(ctx, body)
    const finish = once(() => host.done({ ...ctx, request_id: g.requestId }))
    const changed = g.body !== body
    const sendInit = changed ? { ...init, body: JSON.stringify(g.body), headers: dropContentLength(init.headers) } : init
    let res
    try { res = await fetchImpl(url, sendInit) } catch (e) { finish(); throw e }
    if (!res.ok || !res.body) { finish(); return res }
    if (body.stream) {
      const r = releaseWhenCollected(finish) // an unread stream releases its request when collected
      return new Response(r.track(streamWithEnd(res.body, r.end)), { status: res.status, statusText: res.statusText, headers: decodedHeaders(res) })
    }
    let text
    try { text = await res.text() } catch (e) { finish(); throw e }
    let json = null
    try { json = JSON.parse(text) } catch { json = null }
    if (json && json.usage) host.after({ ...ctx, request_id: g.requestId, model: json.model, usage: json.usage, content: json.content })
    else finish()
    return new Response(text, { status: res.status, statusText: res.statusText, headers: decodedHeaders(res) })
  }
}

/* Makes an async-iterable stream (the Anthropic SDK's Stream) call `end` once when iteration finishes, fails or is
   stopped, or when its controller aborts. The same object is returned. */
function iterableWithEnd(stream, end) {
  const signal = stream.controller && stream.controller.signal
  if (signal && typeof signal.addEventListener === 'function') {
    if (signal.aborted) end()
    else signal.addEventListener('abort', end, { once: true })
  }
  const iterate = stream[Symbol.asyncIterator].bind(stream)
  stream[Symbol.asyncIterator] = function guardedIterator() {
    let it
    try { it = iterate() } catch (e) { end(); throw e }
    return {
      async next(...args) {
        let r
        try { r = await it.next(...args) } catch (e) { end(); throw e }
        if (r.done) end()
        return r
      },
      async return(value) {
        end()
        return it.return ? it.return(value) : { done: true, value }
      },
      async throw(e) {
        end()
        if (it.throw) return it.throw(e)
        throw e
      },
      [Symbol.asyncIterator]() { return this },
    }
  }
  return stream
}

/* Guards `client.messages.create` of an Anthropic SDK client (or anything shaped like it). The wrapped call returns a
   plain Promise of the message (SDK helpers such as .withResponse() are not kept). A stream (`stream: true`) gets the
   check only (its usage is not counted); its subagent slot is released when its iteration ends, fails or stops, its
   controller aborts, or the stream is dropped and garbage-collected. */
function wrapAnthropic(client, host, { runId, rootRunId } = {}) {
  if (!runId) throw new Error('wrapAnthropic needs a runId (your session or conversation id)')
  const messages = client.messages
  const create = messages.create.bind(messages)
  messages.create = async function guardedCreate(params, options) {
    const ctx = { run_id: runId, root_run_id: rootRunId || runId }
    const g = await host.before(ctx, params)
    const finish = once(() => host.done({ ...ctx, request_id: g.requestId }))
    let res
    try { res = await create(g.body, options) } catch (e) { finish(); throw e }
    if (params && params.stream && res && typeof res[Symbol.asyncIterator] === 'function') {
      const r = releaseWhenCollected(finish) // a stream never iterated releases its request when collected
      return r.track(iterableWithEnd(res, r.end))
    }
    if (res && res.usage && !(params && params.stream)) host.after({ ...ctx, request_id: g.requestId, model: res.model, usage: res.usage, content: res.content })
    else finish()
    return res
  }
  return client
}

module.exports = { RuleHost, GuardBlocked, guardFetch, wrapAnthropic }
// for tests only (not enumerable: not re-exported by rules.js)
Object.defineProperty(module.exports, '_releaseWhenCollected', { value: releaseWhenCollected, enumerable: false })
