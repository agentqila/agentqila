'use strict'
/**
 * The loopback relay (C3 R5, FM16 / FM17): a small HTTP server inside the application's process that the Claude Code
 * CLI subprocess (Claude Agent SDK) is pointed at, so the CLI's model calls go through the same embedded runtime as any
 * other governed client, with the application's own key. The Python counterpart is context_compiler.embedded_relay;
 * the behaviour is the same.
 *
 *   const { Relay } = require('context-compiler/embedded-relay')
 *   const relay = await Relay.start(rt, binding, 'https://api.anthropic.com')
 *   env.ANTHROPIC_BASE_URL = relay.url            // http://127.0.0.1:<port>/<capability>
 *   ...
 *   relay.governedTokens                          // input + output tokens the runtime governed (FM17)
 *   await relay.close()
 *
 * It decides nothing: each request is handed to `rt.fetch('anthropic')` (the adapter `wrap` installs) inside the
 * binding's scope, and the reply, a refusal or an SSE stream, is written back as the runtime produced it.
 *
 * Security (reviewed code; FM32):
 *  - it listens on 127.0.0.1 only (`BIND_HOST`, a constant: no option changes it), on an ephemeral port;
 *  - the capability is 32 random bytes (base64url), the first path segment, compared with `crypto.timingSafeEqual`; a
 *    wrong or missing capability, or a `Host` that is not `127.0.0.1:<port>` / `localhost:<port>` (DNS rebinding), is a
 *    404 with an empty body, whatever else the request holds;
 *  - only `POST /v1/messages` and `POST /v1/messages/count_tokens` are forwarded (query kept); every other path is
 *    `unsupported_path` in the Anthropic error shape with `x-should-retry: false`;
 *  - hop-by-hop headers and every `X-CC-*` header are dropped (only the runtime sets those); the CLI's own auth headers,
 *    `anthropic-version` and `anthropic-beta` are forwarded to the upstream and never handed to the core or logged;
 *  - bounds: bodies over 32 MiB are answered 413 before any is read; more than 64 requests in flight are answered 503
 *    `relay_busy`; chunked (411) and content-encoded (415) request bodies are refused;
 *  - it fails closed: any error before the reply starts is an error response, never a forward that skipped the runtime;
 *  - nothing secret is logged: not the capability, headers or bodies. A log line carries the method, the governed path,
 *    the status and the duration.
 */
const http = require('node:http')
const crypto = require('node:crypto')
const util = require('node:util')
const { AsyncLocalStorage } = require('node:async_hooks')
const { refusalOfResponse } = require('./embedded')

const debug = util.debuglog('context-compiler')
const GOVERNED = Symbol.for('context-compiler.embedded.governed')

/** The only address the relay ever listens on. */
const BIND_HOST = '127.0.0.1'
const MAX_BODY = 32 * 1024 * 1024
const MAX_IN_FLIGHT = 64
const CLOSE_WAIT_MS = 5000
const TOOL_HOOK_PATH = '/__cc/pretooluse'
const TOOL_HOOK_MAX = 1024 * 1024
const GOVERNED_PATHS =new Set(['/v1/messages', '/v1/messages/count_tokens'])
const DROP = new Set(['connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'proxy-connection', 'te', 'trailer',
  'transfer-encoding', 'upgrade', 'host', 'content-length', 'cookie', 'expect', 'accept-encoding'])
const DROP_BACK = new Set(['connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailer',
  'transfer-encoding', 'upgrade', 'content-length', 'content-encoding', 'set-cookie', 'x-cc-refused-status'])
const SESSION_HEADER = 'x-claude-code-session-id'
const SESSION_RE = /^[A-Za-z0-9_.:-]{1,128}$/
const SESSIONS_MAX = 1024
const LINGER_MAX = 1024 * 1024

const SESSION = new AsyncLocalStorage()
const LIVE = new Set()
let exitHooked = false

function hookExit() {
  if (exitHooked) return
  exitHooked = true
  process.on('exit', () => {
    for (const r of LIVE) {
      try { r._server.close(); r._server.closeAllConnections() } catch { /* exit hook */ }
    }
  })
}

const errorBody = (type, message) => Buffer.from(JSON.stringify({ type: 'error', error: { type, message } }))

class Relay {
  /** Use `Relay.start`. Listens on construction; `ready` resolves when it does. */
  constructor(rt, binding, upstream, { family = 'anthropic', logger = null } = {}) {
    if (family !== 'anthropic') throw new TypeError('the relay forwards the Anthropic messages API only')
    let u
    try { u = new URL(String(upstream || '')) } catch { throw new TypeError('upstream must be an http(s) base URL') }
    if ((u.protocol !== 'http:' && u.protocol !== 'https:') || !u.hostname || u.search || u.hash || u.username || u.password) {
      throw new TypeError('upstream must be an http(s) base URL without credentials, query or fragment')
    }
    this._upstream = u.origin + u.pathname.replace(/\/+$/, '')
    this._rt = rt
    this._cap = crypto.randomBytes(32).toString('base64url')
    this._capBuf = Buffer.from(this._cap, 'ascii')
    this._state = { binding, run: null, framework: 'claude-agent' }
    this._inflight = 0
    this._closing = false
    this._refusals = 0
    this._lastRefusal = null
    this._lastRefusalStatus = null
    this._tokens = 0
    this._bySession = new Map()
    this._waiters = []
    this._controllers = new Set()
    this._sockets = new Set()
    this._log = typeof logger === 'function' ? logger : (line) => debug('relay %s', line)
    this._fetch = rt.fetch('anthropic', {
      requireActing: Boolean(binding && binding.requiresPerson),
      fetch: (url, init) => globalThis.fetch(url, { ...init, redirect: 'manual' }),
    })
    this._fetch[GOVERNED].observe = (records) => this._observe(records)
    this._server = http.createServer((req, res) => { this._onRequest(req, res, false) })
    this._server.on('checkContinue', (req, res) => { this._onRequest(req, res, true) })
    this._server.on('connection', (s) => { this._sockets.add(s); s.on('close', () => this._sockets.delete(s)); s.setNoDelay(true) })
    this._server.on('clientError', (_e, socket) => { try { socket.destroy() } catch { /* gone */ } })
    this._server.requestTimeout = 120000
    this._server.headersTimeout = 30000
    this._server.keepAliveTimeout = 1
    this._port = 0
    this.ready = new Promise((resolve, reject) => {
      this._server.once('error', reject)
      this._server.listen(0, BIND_HOST, () => {
        this._port = this._server.address().port
        this._hosts = new Set([`127.0.0.1:${this._port}`, `localhost:${this._port}`])
        this._server.unref() // an application that forgot `close()` can still exit
        resolve(this)
      })
    })
    LIVE.add(this)
    hookExit()
  }

  /** Create the relay and wait until it listens. */
  static async start(rt, binding, upstream, options = {}) {
    const relay = new Relay(rt, binding, upstream, options)
    await relay.ready
    return relay
  }

  /** `http://127.0.0.1:<port>/<capability>`: the CLI's `ANTHROPIC_BASE_URL`. A secret. */
  get url() { return `http://${BIND_HOST}:${this._port}/${this._cap}` }
  get port() { return this._port }
  /** Input + output tokens of every call the runtime governed through this relay (the core's usage answers). */
  get governedTokens() { return this._tokens }
  /** `governedTokens` of the calls that carried the CLI's session id (`x-claude-code-session-id`). */
  tokensFor(session) { return this._bySession.get(session) || 0 }
  /** Calls the runtime refused (answered to the CLI as the runtime's refusal). */
  get refusals() { return this._refusals }
  get lastRefusal() { return this._lastRefusal }
  /** The status of the last runtime refusal (the runtime's own, e.g. 429; not the client-retry-safe one on the wire). */
  get lastRefusalStatus() { return this._lastRefusalStatus }

  /** Change who later requests act for (a field left out keeps its value). Running requests keep what they started with. */
  bind({ binding = null, run = null, framework = null } = {}) {
    const cur = this._state
    this._state = { binding: binding != null ? binding : cur.binding, run: run != null ? run : cur.run, framework: framework != null ? framework : cur.framework }
  }

  toString() { return `Relay(port=${this._port}, closed=${this._closing})` } // never the capability
  [util.inspect.custom]() { return this.toString() }
  toJSON() { return { port: this._port } }

  /** Stop accepting, let in-flight requests finish (5 s), then close the socket and what is left. Idempotent. */
  close() {
    if (this._closePromise) return this._closePromise
    this._closing = true
    this._closePromise = (async () => {
      try { await this.ready } catch { /* never listened */ }
      const closed = new Promise((resolve) => { try { this._server.close(() => resolve()) } catch { resolve() } })
      try { this._server.closeIdleConnections() } catch { /* old node */ }
      if (this._inflight > 0) {
        await new Promise((resolve) => {
          const t = setTimeout(resolve, CLOSE_WAIT_MS)
          this._waiters.push(() => { clearTimeout(t); resolve() })
        })
      }
      for (const c of this._controllers) c.abort() // what is still running loses its upstream
      for (const s of this._sockets) s.destroy()
      await Promise.race([closed, new Promise((resolve) => setTimeout(resolve, 1000).unref())])
      LIVE.delete(this)
    })()
    return this._closePromise
  }

  // -- usage count (FM17) --

  _observe(records) {
    let n = 0
    for (const r of records) if (r && typeof r === 'object' && r.kind === 'usage') n += (Number(r.input_tokens) || 0) + (Number(r.output_tokens) || 0)
    if (!n) return
    this._tokens += n
    const session = SESSION.getStore()
    if (session && (this._bySession.has(session) || this._bySession.size < SESSIONS_MAX)) {
      this._bySession.set(session, (this._bySession.get(session) || 0) + n)
    }
  }

  _release() {
    this._inflight -= 1
    if (this._inflight === 0) {
      const w = this._waiters
      this._waiters = []
      for (const f of w) f()
    }
  }

  // -- one request --

  _reply(res, out, status, body = null, { refused = false, headers = [], json = true } = {}) {
    out.status = status
    const h = {}
    if (body && body.length && json) h['content-type'] = 'application/json'
    if (refused) h['x-should-retry'] = 'false'
    h['content-length'] = String(body ? body.length : 0)
    h.connection = 'close'
    res.writeHead(status, [...Object.entries(h), ...headers].flat())
    res.end(body && body.length ? body : undefined)
  }

  /** The request was answered without reading its body: swallow what the peer still sends (bounded), so it sees the
   * answer instead of a connection reset. */
  _linger(req) {
    let seen = 0
    req.on('data', (c) => { seen += c.length; if (seen > LINGER_MAX) req.destroy() })
    req.on('error', () => {})
    req.resume()
  }

  async _onRequest(req, res, expectContinue) {
    const t0 = process.hrtime.bigint()
    const out = { status: 0, path: '-', read: false }
    res.on('error', () => {})
    try {
      await this._handle(req, res, out, expectContinue)
    } catch (e) {
      if (!out.status && !res.headersSent) this._reply(res, out, 500, errorBody('api_error', 'relay_error'), { refused: true })
      else try { res.destroy() } catch { /* gone */ }
      this._log(`error ${e && e.name ? e.name : 'Error'}`)
    } finally {
      if (!out.read) this._linger(req)
      this._log(`${req.method} ${out.path} -> ${out.status || '-'} in ${Number((process.hrtime.bigint() - t0) / 1000000n)} ms`)
    }
  }

  async _handle(req, res, out, expectContinue) {
    // 1. who may ask: Host (rebinding) and the capability, both always evaluated, then one answer
    const host = req.headers.host
    const hostOk = typeof host === 'string' && this._hosts.has(host.trim().toLowerCase())
    const raw = req.url || ''
    const qi = raw.indexOf('?')
    const path = qi >= 0 ? raw.slice(0, qi) : raw
    const query = qi >= 0 ? raw.slice(qi + 1) : ''
    let seg = ''
    let rest = ''
    if (path.startsWith('/')) {
      const si = path.indexOf('/', 1)
      seg = si >= 0 ? path.slice(1, si) : path.slice(1)
      rest = si >= 0 ? path.slice(si) : ''
    }
    const segBuf = Buffer.from(seg, 'utf8')
    const capOk = segBuf.length === this._capBuf.length ? crypto.timingSafeEqual(segBuf, this._capBuf) : (crypto.timingSafeEqual(this._capBuf, this._capBuf) && false)
    if (!(hostOk && capOk)) return this._reply(res, out, 404)
    // 1b. the CLI's own `PreToolUse` hook (an http hook in its settings: in force from the CLI's start, unlike the SDK's
    // control-channel hooks, which a resumed session's first tool can outrun)
    if (rest === TOOL_HOOK_PATH && req.method === 'POST' && this._toolHook) return this._answerToolHook(req, res, out)
    // 2. what may be asked: governed paths only
    if (!GOVERNED_PATHS.has(rest) || req.method !== 'POST') {
      out.path = '(unsupported)'
      return this._reply(res, out, 404, errorBody('not_found_error', 'unsupported_path'), { refused: true })
    }
    out.path = rest
    // 3. bounds, before anything is read
    if (req.headers['transfer-encoding'] !== undefined) return this._reply(res, out, 411, errorBody('invalid_request_error', 'length_required'), { refused: true })
    const enc = String(req.headers['content-encoding'] || 'identity').trim().toLowerCase()
    if (enc !== 'identity') return this._reply(res, out, 415, errorBody('invalid_request_error', 'unsupported_encoding'), { refused: true })
    const lenRaw = req.headers['content-length']
    let length = 0
    if (lenRaw !== undefined) {
      if (!/^\d+$/.test(String(lenRaw).trim())) return this._reply(res, out, 400, errorBody('invalid_request_error', 'bad_length'), { refused: true })
      length = Number(String(lenRaw).trim())
    }
    if (length > MAX_BODY) return this._reply(res, out, 413, errorBody('request_too_large', 'request_too_large'), { refused: true })
    if (this._closing) return this._reply(res, out, 503, errorBody('api_error', 'relay_closed'), { refused: true })
    if (this._inflight >= MAX_IN_FLIGHT) return this._reply(res, out, 503, errorBody('overloaded_error', 'relay_busy'))
    this._inflight += 1
    const ac = new AbortController()
    this._controllers.add(ac)
    try {
      await this._forward(req, res, out, rest, query, length, expectContinue, ac)
    } finally {
      this._controllers.delete(ac)
      this._release()
    }
  }

  /** Where the CLI's http hook posts (after the capability): the hook input in, the hook output (JSON) out. */
  setToolHook(fn) { this._toolHook = typeof fn === 'function' ? fn : null }

  async _answerToolHook(req, res, out) {
    out.path = TOOL_HOOK_PATH
    out.read = true
    const chunks = []
    let got = 0
    for await (const c of req) {
      got += c.length
      if (got > TOOL_HOOK_MAX) return this._reply(res, out, 413)
      chunks.push(c)
    }
    let input
    try { input = JSON.parse(Buffer.concat(chunks, got).toString('utf8')) } catch { return this._reply(res, out, 400) }
    let answer
    try { answer = await this._toolHook(input) } catch { answer = null }
    if (!answer || typeof answer !== 'object') answer = { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny' }, continue: false } // unanswerable: not run
    return this._reply(res, out, 200, Buffer.from(JSON.stringify(answer)))
  }

  async _forward(req, res, out, path, query, length, expectContinue, ac) {
    if (expectContinue) res.writeContinue()
    const chunks = []
    let got = 0
    for await (const c of req) {
      got += c.length
      if (got > length) return this._reply(res, out, 400, errorBody('invalid_request_error', 'bad_length'), { refused: true })
      chunks.push(c)
    }
    if (got < length) return this._reply(res, out, 400, errorBody('invalid_request_error', 'short_body'), { refused: true })
    out.read = true
    const body = Buffer.concat(chunks, got)
    const named = new Set(String(req.headers.connection || '').split(',').map((t) => t.trim().toLowerCase()).filter(Boolean))
    const headers = new Headers()
    for (const [k, v] of Object.entries(req.headers)) {
      const lk = k.toLowerCase()
      if (DROP.has(lk) || named.has(lk) || lk.startsWith('x-cc-')) continue
      if (Array.isArray(v)) for (const x of v) headers.append(k, x)
      else headers.append(k, String(v))
    }
    const sessionRaw = String(req.headers[SESSION_HEADER] || '').trim()
    const session = SESSION_RE.test(sessionRaw) ? sessionRaw : ''
    const { binding, run, framework } = this._state
    const url = this._upstream + path + (query ? `?${query}` : '')
    res.on('close', () => { if (!res.writableEnded) ac.abort() }) // the CLI went away: stop the upstream (partial usage)
    const call = () => this._fetch(url, { method: 'POST', headers, body, signal: ac.signal })
    let resp
    try {
      resp = await SESSION.run(session, () => (binding ? binding.scope(this._rt, framework, run, call) : this._rt.actingAs({ run }, call)))
    } catch (e) {
      if (e && e.name === 'AbortError') throw e
      this._log(`upstream failure ${e && e.name ? e.name : 'Error'}`)
      return this._reply(res, out, 502, errorBody('api_error', 'upstream_unreachable'))
    }
    await SESSION.run(session, () => this._relayResponse(res, out, resp, ac))
  }

  async _relayResponse(res, out, resp, ac) {
    const refusal = refusalOfResponse(resp)
    let status = resp.status
    const headers = []
    resp.headers.forEach((v, k) => { if (!DROP_BACK.has(k.toLowerCase())) headers.push([k, v]) })
    if (refusal) {
      this._refusals += 1
      this._lastRefusal = String(refusal.code)
      const real = Number(resp.headers.get('x-cc-refused-status'))
      if (Number.isInteger(real) && real >= 400 && real < 600) status = real // the runtime's own status, not the client-retry-safe one
      this._lastRefusalStatus = status
      if (!headers.some(([k]) => k.toLowerCase() === 'x-should-retry')) headers.push(['x-should-retry', 'false'])
    }
    const streaming = !refusal && resp.status === 200 && /text\/event-stream/i.test(resp.headers.get('content-type') || '') && resp.body
    if (!streaming) {
      const content = Buffer.from(await resp.arrayBuffer())
      return this._reply(res, out, status, content, { headers, json: false })
    }
    out.status = status
    res.writeHead(status, [...headers, ['connection', 'close']].flat())
    const reader = resp.body.getReader()
    try {
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        if (value && value.length && !res.write(value)) await new Promise((resolve) => res.once('drain', resolve).once('close', resolve))
        if (res.destroyed) break
      }
      res.end()
    } catch (e) {
      try { await reader.cancel() } catch { /* gone */ }
      res.destroy()
      void e
    } finally {
      if (res.destroyed || !res.writableEnded) ac.abort()
    }
  }
}

module.exports = { Relay, BIND_HOST, MAX_BODY, MAX_IN_FLIGHT, CLOSE_WAIT_MS, GOVERNED_PATHS }
