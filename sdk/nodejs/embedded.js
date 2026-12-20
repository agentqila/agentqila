'use strict'
/**
 * The embedded runtime for Node.js (C3 R3, EM1-EM30): `require('context-compiler/embedded')`.
 *
 *   const { Runtime } = require('context-compiler/embedded')
 *   const rt = await Runtime.fromEnv()                 // null in local mode
 *   const client = rt.wrap(new Anthropic())            // or new OpenAI(); the same object comes back, governed
 *   await rt.actingAs({ userToken, project }, () => client.messages.create({ ... }))
 *   await rt.close()
 *
 * The proxy's request-path decisions run in this process through the Rust core (`embedded-core.js` -> cc-embed): this
 * file fetches, verifies (in Rust), caches and refreshes signed policy bundles and budget leases, sequences one call
 * (`pre` -> compression -> `admit`: Anthropic messages and OpenAI chat bodies go through the Rust body compressor at the
 * bundle's level, C3 R3 CT21; the step is recorded `compression: compressed`, `unchanged` or `not_available`), queues the
 * content-free records the core produces and uploads them. It decides nothing, and it never calls a provider
 * ungoverned: anything it cannot do (no bundle, an expired one, a binding error, the control plane refusing) is a
 * `RefusedError`, raised before any byte reaches the provider. The Python counterpart is context_compiler.embedded /
 * embedded_control / embedded_clients; the behaviour is the same.
 *
 * - Expiry on the monotonic clock (`process.hrtime`): a bundle lives `fetched_at + min(ttl_s, ttlCap)` where `ttl_s`
 *   is what Rust verified against the server's `now`; a lease likewise. The wall clock never extends either.
 * - Invalidation: one epoch poll per credential per process (every 15 s, jittered); a moved epoch or policy version
 *   refetches every held bundle; a refused refetch drops the bundle at once; a bundle older than the last poll (or than
 *   the one it replaces) is refused.
 * - Leases (budgeted workspaces): granted, verified in Rust, bound to the bundle's workspace, refreshed at 50% of the
 *   TTL or 50% used, settled when replaced and on close. No valid lease -> the core refuses `budget_unavailable`.
 * - Records: usage (never dropped; at 50,000 waiting, new calls are refused `records_backpressure`) and telemetry
 *   (10,000, drop-oldest, counted). Uploaded every 2 s or 200 records, gzip, an idempotency key per batch kept across
 *   retries; flushed on `close()` and `beforeExit` (best effort, 5 s). Timers are `unref()`'d.
 * - Control-plane I/O: `https://` only (loopback `http://` with CC_RUNTIME_ALLOW_LOOPBACK_HTTP=1), `fetch` with
 *   `redirect: 'manual'` (a 3xx is an error), 5 s + 10 s timeouts, answers capped at 4 MiB. A token is never logged,
 *   parsed beyond `tokenParse` (its id), written to disk or put into an error message.
 * - Clients (`wrap`): the SDK's own `fetch` is replaced on the instance; the SDK still builds, retries and parses.
 *   Refusals come back to the SDK as the proxy's client-shaped body with `x-should-retry: false`, so the SDK raises its
 *   own status error, which is also `instanceof RefusedError`. Every admitted call is closed exactly once (whole reply,
 *   end of stream, a stream cancelled / aborted / garbage-collected, a provider failure).
 * - Local mode (no URL and no credential): `Runtime.fromEnv()` answers null and nothing else changes.
 */
const { AsyncLocalStorage } = require('node:async_hooks')
const crypto = require('node:crypto')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const zlib = require('node:zlib')
const { execFileSync } = require('node:child_process')
const core = require('./embedded-core')

const VERSION = require('./package.json').version

const EPOCH_POLL_S = 15
const EPOCH_JITTER = 0.2
const UPLOAD_EVERY_S = 2
const UPLOAD_BATCH_ROWS = 200
const UPLOAD_BATCH_BYTES = 1024 * 1024
const TELEMETRY_MAX = 10_000
const USAGE_MAX = 50_000
const CACHE_MAX = 1_000
const TTL_CAP_MAX = 300
const CLOSE_FLUSH_S = 5 // close(): the drain's bound (calls in flight, uploads, settlements); a request already sent
//                          when it passes may still take its transport timeout (5 s connect + 10 s read)
const LEASE_WAIT_S = 3 // a call waits this long for a grant already in flight for its bundle (single flight)
const GRANT_RETRY_S = 5 // the least time between two grants of one held bundle
const TICK_MS = 500
const DISK_SLACK_S = 120
const CONNECT_TIMEOUT_MS = 5_000
const READ_TIMEOUT_MS = 10_000
const MAX_ANSWER_BYTES = 4 * 1024 * 1024
const SP_REFRESH_SHARE = 2 / 3
const LEASE_FIELDS = ['workspace', 'period', 'micros', 'spent_snapshot_micros', 'limit_micros', 'warn_pct', 'enforce', 'exhausted']
const SERVER_CODES = ['embedded_not_permitted', 'workspace_not_permitted', 'runtime_shared_only', 'bundle_too_large']
const MESSAGES_PATH = '/v1/messages'
const CHAT_PATH = '/v1/chat/completions'
const RESPONSES_PATH = '/v1/responses'
const COHERE_CHAT_PATH = '/v2/chat'

/** The body family compression handles at `path` (C3 R3 CT21: Anthropic messages and OpenAI chat), or null. */
function compressFamily(path) {
  if (typeof path !== 'string') return null
  const p = path.split('?')[0].replace(/\/+$/, '')
  if (p === MESSAGES_PATH) return 'anthropic'
  if (p.endsWith(CHAT_PATH)) return 'openai_chat'
  if (p.endsWith(RESPONSES_PATH)) return 'openai_responses' // C3 R4 RA39: the create route only
  if (p === COHERE_CHAT_PATH) return 'cohere_chat' // P3: Cohere v2 chat
  return null
}

/** Compress `raw` (a Buffer) at `level` through the Rust walker (the one Python embedded binds too, so both forward the
 * same bytes). Fail closed on the guard's side: any failure returns `{body: raw, state: 'not_available'}`, the guarded
 * body uncompressed, never unscanned (the guard ran in `pre` and still reads what is sent). */
function compressBody(raw, family, level, workspace, budgets) {
  if (family === null || !Number.isInteger(level) || level <= 0) return { body: raw, state: 'not_available' }
  try {
    const bytes = toBytes(raw)
    if (bytes === null) return { body: raw, state: 'not_available' }
    const native = require('./catalog').loadNative()
    if (!native || typeof native.compressBody !== 'function') return { body: raw, state: 'not_available' }
    const o = { level: `O${Math.min(level, 3)}`, workspace: workspace || '' }
    if (budgets && typeof budgets === 'object') o.budgets = budgets // the bundle's context budgets (CT25)
    const opts = JSON.stringify(o)
    const out = JSON.parse(native.compressBody(family, bytes.toString('utf8'), opts))
    if (out && out.error) return { body: raw, state: 'not_available' }
    if (out && typeof out.body === 'string') return { body: Buffer.from(out.body, 'utf8'), state: 'compressed', stats: out }
    return { body: raw, state: 'unchanged', stats: out }
  } catch {
    return { body: raw, state: 'not_available' }
  }
}
const LOOPBACK_ENV = 'CC_RUNTIME_ALLOW_LOOPBACK_HTTP'
const TOKEN_HEADER = 'X-CC-Token'
const USER_TOKEN_HEADER = 'X-CC-User-Token'
/** Headers never handed to the core (the provider key and cookies stay between the SDK and the provider). */
const SECRET_HEADERS = new Set(['authorization', 'x-api-key', 'x-goog-api-key', 'api-key', 'cookie', 'proxy-authorization'])
/** Response headers that no longer describe the bytes handed back. */
const BODY_HEADERS = new Set(['content-length', 'content-encoding', 'transfer-encoding'])

const REFUSED = Symbol.for('context-compiler.embedded.refused')
const GOVERNED = Symbol.for('context-compiler.embedded.governed')
const ERRORS = Symbol.for('context-compiler.embedded.errors')

const monotonic = () => Number(process.hrtime.bigint()) / 1e9
const wallNow = () => Date.now() / 1000
const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)
const isInt = (v) => typeof v === 'number' && Number.isInteger(v)
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

// ---- refusals ----

/**
 * A governed call the runtime will not let through. `code` is the proxy's (or an embedded-only one:
 * `policy_unavailable`, `embedded_not_permitted`, `records_backpressure`, `runtime_shared_only`, `invalid_bundle`,
 * `embedded_behind_proxy`); `status` the HTTP status the proxy would answer; `body` the client-shaped body; `headers`
 * extra headers as [name, value] pairs. An SDK error raised for a refusal is also `instanceof RefusedError`.
 */
class RefusedError extends Error {
  constructor(code, status = 503, body = null, headers = null, component = 'embedded') {
    super(code)
    this.name = 'RefusedError'
    this.code = code
    this.status = status
    this.component = component
    this.definite = true // false: an outage (a held bundle that has not expired stays in use)
    this.headers = Array.isArray(headers) ? headers.map(([k, v]) => [String(k), String(v)]) : []
    this.defaultBody = body == null // not a core answer: the client adapters shape it per client family
    this.body = body != null ? body : {
      type: 'error',
      error: { type: status >= 500 ? 'api_error' : 'invalid_request_error', message: `AgentQila refused this call (${code}).` },
    }
    this[REFUSED] = true
  }

  static [Symbol.hasInstance](v) {
    return v !== null && (typeof v === 'object' || typeof v === 'function') && v[REFUSED] === true
  }
}

/** `url` (a client's base URL or a request URL) is at one of the install's proxy URLs (same scheme, host and port;
 * the proxy's path a prefix of it): such a client is already governed by the proxy (EM27). */
function behindProxy(url, proxyUrls) {
  const parts = (u) => {
    let s
    try { s = new URL(String(u).trim()) } catch { return null }
    const scheme = s.protocol.replace(/:$/, '').toLowerCase()
    if (!scheme || !s.hostname) return null
    const port = s.port ? Number(s.port) : ({ http: 80, https: 443 })[scheme]
    return [scheme, s.hostname.toLowerCase(), port, s.pathname.replace(/\/+$/, '')]
  }
  const t = parts(url)
  if (!t) return false
  for (const p of proxyUrls || []) {
    const q = parts(p)
    if (q && q[0] === t[0] && q[1] === t[1] && q[2] === t[2] && (t[3] === q[3] || t[3].startsWith(q[3] + '/'))) return true
  }
  return false
}

// ---- control plane I/O ----

/** A control-plane request that did not succeed. `code` is the server's fixed `error` code (never echoed input), or
 * `unreachable` / `redirect_refused` / `invalid_answer` / `http_<status>`; `status` is 0 when no answer came. */
class ControlError extends Error {
  constructor(code, status = 0, retryAfter = null) {
    super(code)
    this.name = 'ControlError'
    this.code = code
    this.status = status
    this.retryAfter = retryAfter
  }

  /** The server refused the credential or the request (a definite no, not an outage): 4xx except 408 / 429. */
  get refused() { return this.status >= 400 && this.status < 500 && this.status !== 408 && this.status !== 429 }
}

const loopback = (host) => {
  if (!host) return false
  const h = host.replace(/^\[|\]$/g, '').toLowerCase()
  return h === 'localhost' || h === '::1' || /^127\.\d+\.\d+\.\d+$/.test(h)
}

/** The control plane's base URL without a trailing slash, or Error(`runtime_url_invalid`): `https://` with a host, or
 * `http://` to a loopback host when CC_RUNTIME_ALLOW_LOOPBACK_HTTP=1. No user info, query or fragment. */
function checkUrl(url, environ = process.env) {
  let u
  try { u = new URL(String(url).trim()) } catch { throw new Error('runtime_url_invalid') }
  if (typeof url !== 'string' || !u.hostname || u.username || u.password || u.search || u.hash) throw new Error('runtime_url_invalid')
  const ok = u.protocol === 'https:' ||
    (u.protocol === 'http:' && loopback(u.hostname) && String(environ[LOOPBACK_ENV] || '').trim() === '1')
  if (!ok) throw new Error('runtime_url_invalid')
  return `${u.protocol}//${u.host}${u.pathname.replace(/\/+$/, '')}`
}

/** The default transport: global `fetch`, `redirect: 'manual'`, connect + headers within 15 s, the body within 10 s,
 * answers capped at 4 MiB. `(method, url, headers, body) -> {status, headers, body: Buffer}`. */
/** The default transport with other timeouts (tests): `headersMs` until the answer's headers, `readMs` for its body. */
function fetchTransportWith({ headersMs = CONNECT_TIMEOUT_MS + READ_TIMEOUT_MS, readMs = READ_TIMEOUT_MS } = {}) {
  return (method, url, headers, body) => fetchTransport(method, url, headers, body, headersMs, readMs)
}

async function fetchTransport(method, url, headers, body, headersMs = CONNECT_TIMEOUT_MS + READ_TIMEOUT_MS, readMs = READ_TIMEOUT_MS) {
  const ctrl = new AbortController()
  let timer = setTimeout(() => ctrl.abort(), headersMs)
  try {
    const res = await fetch(url, { method, headers, body: body == null ? undefined : body, redirect: 'manual', signal: ctrl.signal })
    clearTimeout(timer)
    timer = setTimeout(() => ctrl.abort(), readMs)
    const chunks = []
    let size = 0
    if (res.body) {
      const reader = res.body.getReader()
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        size += value.byteLength
        chunks.push(Buffer.from(value))
        if (size > MAX_ANSWER_BYTES) { await reader.cancel().catch(() => {}); break }
      }
    }
    const h = {}
    res.headers.forEach((v, k) => { h[k.toLowerCase()] = v })
    return { status: res.status, headers: h, body: Buffer.concat(chunks) }
  } finally {
    clearTimeout(timer)
  }
}

const retryAfterOf = (headers) => {
  const raw = headers && headers['retry-after']
  const n = raw == null ? NaN : Number(raw)
  return Number.isFinite(n) ? Math.max(0, n) : null
}

/** The control plane's routes. Each method answers the parsed JSON object or throws ControlError. */
class ControlClient {
  constructor(base, transport = null, sdk = `node/${VERSION}`, coreBuild = '') {
    this.base = base
    this.transport = transport || fetchTransport
    this.sdk = sdk
    this.coreBuild = coreBuild
  }

  async _send(method, p, headers, body = null) {
    let res
    try {
      res = await this.transport(method, this.base + p, headers, body)
    } catch (e) {
      if (e instanceof ControlError) throw e
      throw new ControlError('unreachable') // an outage, never a reason to forward ungoverned
    }
    const status = res && Number.isInteger(res.status) ? res.status : 0
    const rh = {}
    for (const [k, v] of Object.entries((res && res.headers) || {})) rh[String(k).toLowerCase()] = v
    if (status >= 300 && status < 400) throw new ControlError('redirect_refused', status)
    const data = res && res.body != null ? Buffer.from(res.body) : Buffer.alloc(0)
    if (data.length > MAX_ANSWER_BYTES) throw new ControlError('invalid_answer', status)
    let out = null
    try { out = data.length ? JSON.parse(data.toString('utf8')) : {} } catch { out = null }
    if (!(status >= 200 && status < 300)) {
      let code = isObj(out) && typeof out.error === 'string' ? out.error : null
      if (code === null || !/^[A-Za-z0-9_]{1,64}$/.test(code)) code = `http_${status}`
      throw new ControlError(code, status, retryAfterOf(rh))
    }
    if (!isObj(out)) throw new ControlError('invalid_answer', status)
    return out
  }

  hostHeaders(hostId, bundleVersion = 0) {
    return { 'X-CC-Host': hostId, 'X-CC-SDK': this.sdk, 'X-CC-Core-Build': this.coreBuild, 'X-CC-Bundle-Version': String(Math.trunc(bundleVersion) || 0) }
  }

  static auth(token, userToken) {
    const h = { [TOKEN_HEADER]: token, Accept: 'application/json' }
    if (userToken) h[USER_TOKEN_HEADER] = userToken
    return h
  }

  /** `{iss, keys: [{kid, public}]}` (no credential). */
  keys() { return this._send('GET', '/api/runtime/keys', { Accept: 'application/json' }) }
  /** `{bundle, now}`. `host`: this process's host headers for the workspace, when known (the control plane limits
   * policy fetches per credential and host). */
  policy(token, userToken = null, workspace = null, host = null) {
    const q = workspace ? `?workspace=${encodeURIComponent(workspace)}` : ''
    // the capabilities this SDK supports (the control plane withholds what an SDK cannot honour)
    return this._send('GET', '/api/runtime/policy' + q, { ...ControlClient.auth(token, userToken), ...(host || {}), 'X-CC-SDK-Caps': 'use_list' })
  }
  /** The skills the application's use list delivers (`GET /api/runtime/skills`; the gate is Rust's, server-side). */
  skills(token, agent = null) {
    const query = agent === null ? '' : '?agent=' + encodeURIComponent(agent)
    return this._send('GET', '/api/runtime/skills' + query, ControlClient.auth(token, null))
  }
  application(token, agent = null) {
    const query = agent === null ? '' : '?agent=' + encodeURIComponent(agent)
    return this._send('GET', '/api/runtime/application' + query, ControlClient.auth(token, null))
  }
  agentHeartbeat(token, body) {
    const client = this.transport === fetchTransport ? new ControlClient(this.base, fetchTransportWith({ headersMs: 2000, readMs: 2000 }), this.sdk, this.coreBuild) : this
    return client._send('POST', '/api/runtime/agents/heartbeat', { ...ControlClient.auth(token, null), 'Content-Type': 'application/json' }, Buffer.from(JSON.stringify(body)))
  }
  evaluateApplication(token, body) {
    const client = this.transport === fetchTransport ? new ControlClient(this.base, fetchTransportWith({ headersMs: 150_000 }), this.sdk, this.coreBuild) : this
    return client._send('POST', '/api/runtime/application/evaluate', { ...ControlClient.auth(token, null), 'Content-Type': 'application/json' }, Buffer.from(JSON.stringify(body)))
  }
  workloadCredentials(fields) {
    return this._send('POST', '/oauth/token', { 'Content-Type': 'application/x-www-form-urlencoded', Accept: 'application/json' }, Buffer.from(new URLSearchParams(fields).toString()))
  }
  /** `{auth_epoch, policy_version, now}`. `hostId`: this process's poll id (the control plane limits epoch polls per
   * credential and host). */
  epoch(token, hostId = null) {
    return this._send('GET', '/api/runtime/epoch', { ...ControlClient.auth(token, null), ...(hostId ? { 'X-CC-Host': hostId } : {}) })
  }
  /** grant: `{lease (token | null), reason, now}`; settle: `{lease_id, state, now}`. */
  lease(token, userToken, host, op, leaseId = null) {
    const body = leaseId == null ? { op } : { op, lease_id: leaseId }
    return this._send('POST', '/api/runtime/lease', { ...ControlClient.auth(token, userToken), ...host, 'Content-Type': 'application/json' }, Buffer.from(JSON.stringify(body)))
  }
  /** `{accepted, refused, refusals: [{index, code}], replayed?}` for one gzip batch. */
  records(token, userToken, host, key, gz) {
    return this._send('POST', '/api/runtime/records', {
      ...ControlClient.auth(token, userToken), ...host, 'Idempotency-Key': key, 'Content-Type': 'application/json', 'Content-Encoding': 'gzip',
    }, gz)
  }
  /** `{access_token, expires_in}` for a service principal (RFC 6749 client credentials). */
  clientCredentials(clientId, clientSecret, workspace) {
    const form = new URLSearchParams({ grant_type: 'client_credentials', client_id: clientId, client_secret: clientSecret, workspace }).toString()
    return this._send('POST', '/oauth/token', { 'Content-Type': 'application/x-www-form-urlencoded', Accept: 'application/json' }, Buffer.from(form))
  }
}

// ---- credentials (EM5) ----

let catalog = null
/** The id of a well-formed `ccwt_` token (Rust `tokenParse`), else null. Never echoes the token. */
function tokenId(token) {
  if (typeof token !== 'string') return null
  if (catalog === null) catalog = require('./catalog').loadCatalog()
  return catalog.tokenParse(token)
}

/** A `ccwt_` user or service principal token given as is. */
class TokenCredential {
  constructor(token) {
    const id = tokenId(token)
    if (id === null) throw new Error('runtime_credential_invalid')
    Object.defineProperty(this, '_token', { value: token, enumerable: false })
    this.key = `tok:${id}`
  }

  async current() { return this._token }
  refreshDue() { return false }
  toJSON() { return { kind: 'token', key: this.key } }
  [Symbol.for('nodejs.util.inspect.custom')]() { return `TokenCredential(${this.key})` }
}

/** Client credentials: a 15-minute token from `/oauth/token`, refreshed at 2/3 of its life (in the background tick;
 * on the call path only when it has expired). The secret stays in memory only. */
class ServicePrincipalCredential {
  constructor(clientId, clientSecret, workspace) {
    if (![clientId, clientSecret, workspace].every((v) => typeof v === 'string' && v)) throw new Error('runtime_credential_invalid')
    Object.defineProperty(this, '_secret', { value: clientSecret, enumerable: false })
    Object.defineProperty(this, '_token', { value: null, enumerable: false, writable: true })
    this.clientId = clientId
    this.workspace = workspace
    this.key = `sp:${clientId}:${workspace}`
    this._refreshAt = 0
    this._expires = 0
    this._pending = null
  }

  refreshDue(now) { return this._token === null || now >= this._refreshAt }

  async current(client, now) {
    if (this._token !== null && now < this._refreshAt) return this._token
    if (!this._pending) {
      this._pending = (async () => {
        let out
        try {
          out = await this.exchange(client)
        } catch (e) {
          if (e instanceof ControlError && this._token !== null && now < this._expires) return this._token // still valid
          throw e
        }
        const tok = out.access_token
        const life = out.expires_in
        if (tokenId(tok) === null || typeof life !== 'number' || !(life > 0)) throw new ControlError('invalid_answer', 200)
        this._token = tok
        this._expires = now + life
        this._refreshAt = now + life * SP_REFRESH_SHARE
        return tok
      })().finally(() => { this._pending = null })
    }
    return this._pending
  }

  exchange(client) { return client.clientCredentials(this.clientId, this._secret, this.workspace) }

  toJSON() { return { kind: 'service_principal', key: this.key } }
  [Symbol.for('nodejs.util.inspect.custom')]() { return `ServicePrincipalCredential(${this.key})` }
}

/** Refreshable cloud identity proof. Supply an OIDC token or signed AWS request fields. */
class WorkloadCredential extends ServicePrincipalCredential {
  constructor(workspace, proof, { provider = 'oidc' } = {}) {
    super('workload', 'unused', workspace)
    if (typeof proof !== 'function' || !['oidc', 'aws_iam'].includes(provider)) throw new Error('runtime_workload_invalid')
    Object.defineProperty(this, '_proof', { value: proof, enumerable: false })
    this.provider = provider
    this.key = 'workload:' + crypto.randomUUID()
  }
  async exchange(client) {
    let proof
    try { proof = await this._proof() } catch { throw new ControlError('workload_proof_unavailable', 503) }
    let fields
    if (this.provider === 'oidc') {
      if (typeof proof !== 'string' || !proof) throw new ControlError('workload_proof_invalid', 400)
      fields = { grant_type: 'urn:cc:params:oauth:grant-type:workload-oidc', subject_token: proof }
    } else {
      const allowed = new Set(['iam_http_request_method', 'iam_request_url', 'iam_request_body', 'iam_request_headers'])
      if (!isObj(proof) || Object.keys(proof).some(key => !allowed.has(key))) throw new ControlError('workload_proof_invalid', 400)
      fields = { ...proof, grant_type: 'urn:cc:params:oauth:grant-type:aws-iam' }
    }
    return client.workloadCredentials({ ...fields, workspace: this.workspace })
  }
}

const expand = (p) => (p.startsWith('~') ? path.join(os.homedir(), p.slice(1)) : p)
const DEFAULT_SETTINGS = '~/.claude/settings.json'
const DEFAULT_CONFIG = '~/.cc.config.json'

function readJson(file) {
  try {
    const text = fs.readFileSync(expand(file), 'utf8')
    const v = text.trim() ? JSON.parse(text) : {}
    return isObj(v) ? v : null
  } catch { return null }
}

/** The `X-CC-Token` `context-compiler login` wrote into Claude Code's settings (`env.ANTHROPIC_CUSTOM_HEADERS`). */
function loginToken(settings = null) {
  const data = readJson(settings || DEFAULT_SETTINGS) || {}
  const headers = String(((isObj(data.env) && data.env.ANTHROPIC_CUSTOM_HEADERS) || ''))
  for (const line of headers.split(/\r?\n/)) {
    const i = line.indexOf(':')
    if (i < 0) continue
    const value = line.slice(i + 1).trim()
    if (line.slice(0, i).trim().toLowerCase() === TOKEN_HEADER.toLowerCase() && tokenId(value)) return value
  }
  return null
}

/** cc.config.json's `runtime` object (`url`, `iss`, `key_pins`, `disk_cache`), or {}. */
function runtimeConfig(config = null) {
  const rt = (readJson(config || DEFAULT_CONFIG) || {}).runtime
  return isObj(rt) ? rt : {}
}

/** EM5's order after the argument: CC_TOKEN, then CC_CLIENT_ID + CC_CLIENT_SECRET + CC_WORKSPACE, then the login
 * settings file. null when there is none; a malformed one throws Error(`runtime_credential_invalid`). */
function credentialFromEnv(environ = process.env, settings = null) {
  const tok = String(environ.CC_TOKEN || '').trim()
  if (tok) return new TokenCredential(tok)
  const [cid, secret, ws] = ['CC_CLIENT_ID', 'CC_CLIENT_SECRET', 'CC_WORKSPACE'].map((k) => String(environ[k] || '').trim())
  if (cid || secret) return new ServicePrincipalCredential(cid, secret, ws)
  const tokenFile = String(environ.CC_WORKLOAD_TOKEN_FILE || '').trim()
  if (tokenFile) return new WorkloadCredential(ws, () => {
    if (fs.statSync(tokenFile).size > 65536) throw new Error('workload_token_too_large')
    return fs.readFileSync(tokenFile, 'utf8').trim()
  })
  const found = loginToken(settings)
  return found ? new TokenCredential(found) : null
}

/** A credential from the argument: one already, a token string, or `{clientId, clientSecret, workspace}`. */
function asCredential(credential) {
  if (credential instanceof TokenCredential || credential instanceof ServicePrincipalCredential) return credential
  if (credential && typeof credential.current === 'function' && typeof credential.key === 'string') return credential
  if (typeof credential === 'string') return new TokenCredential(credential)
  if (isObj(credential)) {
    return new ServicePrincipalCredential(credential.clientId ?? credential.client_id, credential.clientSecret ?? credential.client_secret, credential.workspace)
  }
  throw new Error('runtime_credential_invalid')
}

// ---- per-call principal (EM7) ----

const NOBODY = Object.freeze({ userToken: null, userTokenId: null, project: null, run: null, conversation: null })
const ACTING = new AsyncLocalStorage()
const acting = () => ACTING.getStore() || NOBODY

const ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/
const CONVERSATION_RE = /^[A-Za-z0-9_.:-]{1,64}$/
/** A run / request id as the core takes it (`ingest::is_id`: 1..=128 bytes of `[A-Za-z0-9_.:-]`). An early check for a
 * clear error; the core re-checks every id it is given and refuses the call (`invalid_request`) on a bad one. */
const okId = (v) => typeof v === 'string' && ID_RE.test(v)
/** A conversation id as the core takes `X-CC-Conversation` (`shape::conversation_valid`: 1..=64 bytes of
 * `[A-Za-z0-9_.:-]`). The core re-checks the header on every call (`invalid_conversation`). */
const conversationValid = (v) => typeof v === 'string' && CONVERSATION_RE.test(v)

// ---- shared epoch polls (one per credential per process) ----

class EpochPoll {
  constructor() {
    this.nextAt = 0; this.value = null; this.denied = 0; this.busy = false
    this.hostId = crypto.randomBytes(18).toString('base64url') // this process's poll (the control plane limits per host)
  }

  /** Ask when due (one caller at a time; the others read the shared answer). */
  async poll(now, ask) {
    if (now < this.nextAt || this.busy) return
    this.busy = true
    try {
      // jitter only ever shortens the interval: EM11's bound (15 s + one fetch) holds for every draw
      let delay = EPOCH_POLL_S * (1 - EPOCH_JITTER * Math.random())
      try {
        const out = await ask()
        const a = out.auth_epoch
        const p = out.policy_version
        if (isInt(a) && isInt(p) && (this.value === null || a !== this.value[0] || p !== this.value[1])) {
          this.value = this.value ? [Math.max(a, this.value[0]), Math.max(p, this.value[1])] : [a, p]
        }
      } catch (e) {
        if (!(e instanceof ControlError)) throw e
        if (e.refused) this.denied += 1 // a revoked credential: every held bundle is refetched (and dropped)
        if (e.retryAfter) delay = Math.max(delay, e.retryAfter)
      }
      this.nextAt = now + delay
    } finally {
      this.busy = false
    }
  }
}

const POLLS = new Map()
const pollFor = (base, key) => {
  const k = `${base}\n${key}`
  if (!POLLS.has(k)) POLLS.set(k, new EpochPoll())
  return POLLS.get(k)
}

const LIVE = new Set()
let exitHook = false
function hookExit() {
  if (exitHook) return
  exitHook = true
  process.on('beforeExit', () => {
    for (const rt of [...LIVE]) rt._beforeExit()
  })
}

// ---- helpers ----

const older = (epoch, than) => than != null && (epoch[0] < than[0] || epoch[1] < than[1])

function vaultKey(environ) {
  const raw = String(environ.CC_VAULT_KEY || '').trim().toLowerCase()
  return /^[0-9a-f]{64}$/.test(raw) ? raw : crypto.randomBytes(32).toString('hex') // tokens live for one call
}

function lexicon(environ) {
  const p = String(environ.CC_MODERATION_LEXICON || '').trim()
  if (!p) return null
  try { return fs.readFileSync(p, 'utf8') } catch { return null } // the built-in lexicon (as the proxy does)
}

const toBytes = (b) => {
  if (b == null) return Buffer.alloc(0)
  if (Buffer.isBuffer(b)) return b
  if (typeof b === 'string') return Buffer.from(b, 'utf8')
  if (b instanceof ArrayBuffer) return Buffer.from(b)
  if (ArrayBuffer.isView(b)) return Buffer.from(b.buffer, b.byteOffset, b.byteLength)
  return null
}

const pairs = (headers) => {
  if (headers == null) return []
  if (Array.isArray(headers)) return headers.map(([k, v]) => [String(k), String(v)])
  if (typeof headers.forEach === 'function' && typeof headers.get === 'function') {
    const out = []
    headers.forEach((v, k) => out.push([k, v]))
    return out
  }
  return Object.entries(headers).map(([k, v]) => [k, String(v)])
}

// ---- one call ----

/** One admitted call. Send `body` (after `waitMs`, a guard throttle, when set). Then `reply` (a whole reply) or
 * `event` per SSE frame and `finish`, and always `close` (records are queued there; idempotent). */
// ---- the disk cache's permissions (EM12) ----

let SID // this process's user SID (Windows), read once
/** A Windows system tool by absolute path (never a PATH lookup: another `whoami` or `icacls` may come first). */
const sys32 = (exe) => path.join(process.env.SystemRoot || 'C:\\Windows', 'System32', exe)
function userSid() {
  if (SID === undefined) {
    try {
      const out = execFileSync(sys32('whoami.exe'), ['/user', '/fo', 'csv', '/nh'], { encoding: 'utf8', timeout: 10000, windowsHide: true })
      const last = out.trim().split(',').pop().trim().replace(/^"|"$/g, '')
      SID = /^S-1-[0-9-]+$/.test(last) ? last : null
    } catch { SID = null }
  }
  return SID
}

/** Make `file` this user's only (POSIX: 0700 / 0600; Windows: a protected ACL with one entry, this user's SID, full
 * control, nothing inherited, through `icacls`). False when that cannot be done or another explicit entry remains:
 * the caller then does not cache (fail closed). */
function restrict(file, isDir) {
  if (process.platform !== 'win32') {
    try { fs.chmodSync(file, isDir ? 0o700 : 0o600); return true } catch { return false }
  }
  const sid = userSid()
  if (!sid) return false
  try {
    execFileSync(sys32('icacls.exe'), [file, '/inheritance:r', '/grant:r', `*${sid}:${isDir ? '(OI)(CI)F' : 'F'}`], { stdio: 'pipe', timeout: 10000, windowsHide: true })
    const shown = execFileSync(sys32('icacls.exe'), [file], { encoding: 'utf8', timeout: 10000, windowsHide: true })
    return shown.split(/\r?\n/).filter((l) => l.includes(':(')).length === 1
  } catch { return false }
}

/** Swappable for tests (`internals.restrict`). */
const internals = { restrict }

class GovernedCall {
  constructor(rt, held, call, body, waitMs, group, leaseId, requestId, path) {
    this._rt = rt
    this._held = held
    this._call = call
    this._group = group
    this._leaseId = leaseId
    this._path = path
    this.body = body
    this.waitMs = Number(waitMs) || 0
    this.requestId = requestId
    this._closed = null
  }

  /** `{ok, body (bytes for the client when changed, else null), refuse}`: with `refuse` set, send that instead. */
  reply(status, body) { return this._call.reply(status, body) }
  /** The frames to give the application for one provider frame (none while held, none on a failure). */
  event(data, event = null) { return this._call.event(data, event).frames }
  finish() { return this._call.finish().frames }
  /** The stream was ended with the guard's marker (C3 R3 CT13): stop reading upstream. */
  get ended() { return Boolean(this._call.ended) }
  usage(usage) { return this._call.usage(usage, this._rt._wall()) }

  /** Queue the call's records (once). `partial`: the reply was not read to its end (an abandoned stream), so its usage
   * record is marked partial. */
  close(outcome = 'forwarded', { partial = false } = {}) {
    if (this._closed === null) {
      this._closed = this._call.close()
      let records = this._closed.records || []
      if (partial) records = records.map((r) => (isObj(r) && r.kind === 'usage' ? { ...r, partial: true } : r))
      const decision = records.find((r) => isObj(r) && r.kind === 'decision')
      if (decision && this._path.split('?')[0] === MESSAGES_PATH) {
        // the compression step (decision_summary does not include it): what the compressor did for this call
        const step = { kind: 'step', request_id: decision.request_id, ts: decision.ts, component: 'compression', action: this.compression || 'not_available' }
        if (decision.run_id) step.run_id = decision.run_id
        if (decision.chain) step.chain = decision.chain
        records = [...records, step]
      }
      this._rt._versions.set(this._group, this._held.epoch[1])
      this._rt._finished(this._group, records, this._leaseId, outcome)
      this._rt._release(this._leaseId)
    }
    return this._closed
  }
}

// ---- the runtime ----

/**
 * The embedded runtime for one control plane, one credential and (optionally) one workspace.
 *
 * Options: `url` (https; loopback http with CC_RUNTIME_ALLOW_LOOPBACK_HTTP=1), `credential` (a `ccwt_` token,
 * `{clientId, clientSecret, workspace}`, or a credential object), `workspace` (the runtime's own principal's), `diskCache`
 * (share verified bundles between worker processes through `~/.context-compiler/runtime/`, re-verified on every load),
 * `ttlCap` (≤ 300 s), `keys` + `iss` (pinned runtime keys `[{kid, public}]` and issuer; else fetched). For tests and
 * embedding: `transport`, `clock` (monotonic seconds), `wall` (seconds), `background`, `diskCacheDir`, `environ`,
 * `embedded` (the core).
 */
class Runtime {
  constructor({ url, credential, workspace = null, diskCache = false, ttlCap = TTL_CAP_MAX, keys = null, iss = null,
    transport = null, clock = null, wall = null, background = true, diskCacheDir = null, environ = process.env, embedded = null, client = null } = {}) {
    this._core = embedded || core.loadEmbedded()
    if (!this._core.supported) throw new Error(core.UNSUPPORTED_CORE)
    this._base = checkUrl(url, environ)
    this._cred = asCredential(credential)
    this.workspace = typeof workspace === 'string' && workspace ? workspace : null
    // the runs' client label: wins over a wrapping adapter's id; validated in the core (invalid -> empty)
    this._runClient = typeof client === 'string' ? client : null
    this._ttlCap = Math.max(1, Math.min(Math.trunc(Number(ttlCap)) || TTL_CAP_MAX, TTL_CAP_MAX))
    this._clock = clock || monotonic
    this._wall = wall || wallNow
    this._background = background
    this._client = new ControlClient(this._base, transport, `node/${VERSION.replace(/[^A-Za-z0-9_.+-]/g, '').slice(0, 32)}`, `cc-node-${VERSION}`.replace(/[^A-Za-z0-9_.+-]/g, '').slice(0, 64))
    this._disk = diskCacheDir ? expand(diskCacheDir) : (diskCache ? path.join(os.homedir(), '.context-compiler', 'runtime') : null)
    // one turn book per runtime object: a run's turn count survives bundle refreshes and person switches (Rust keeps it)
    this._config = { vault_key: vaultKey(environ) }
    // this runtime owns one turn book, given to every bundle it opens: a run's turn count survives bundle refreshes and
    // person switches, and goes when this runtime does (Rust keeps the counts)
    this._turns = this._core.newTurns()
    const lex = lexicon(environ)
    if (lex !== null) this._config.lexicon = lex
    this._keys = Array.isArray(keys) && keys.length ? keys.map((k) => ({ kid: k.kid, public: k.public })) : null
    this._iss = typeof iss === 'string' ? iss : null
    this._pinned = this._keys !== null
    // held bundles are keyed by a keyed hash of the whole user token (its secret part too): a token that only shares
    // a held token's public id never finds that person's bundle
    this._keySalt = crypto.randomBytes(32)
    this._held = new Map() // key -> held (insertion order = LRU)
    this._fetching = new Map()
    this._hosts = new Map()
    this._presenceInstance = crypto.randomBytes(18).toString('base64url')
    this._presence = new Map()
    this._groups = new Map()
    this._versions = new Map() // record group -> the policy version of the bundle its records came from
    this._usage = []
    this._telemetry = []
    this._retry = []
    this._toSettle = []
    this._outcomes = new Map()
    this._counts = { records_dropped: 0, records_refused: 0, records_uploaded: 0, batches_dropped: 0 }
    this._openCalls = new Map() // lease id -> calls admitted on it and not yet closed
    this._uploading = new Map() // lease id -> usage records of it in an upload in flight
    this._unsettleable = new Set() // leases whose usage the control plane refused: left to expire (full charge)
    this._settleAfter = 0
    this._settleFailures = 0
    this._errors = {}
    this._lastUpload = this._clock()
    this._uploadAfter = 0
    this._uploadFailures = 0
    this._seenDenied = 0
    this._timer = null
    this._ticking = null
    this._exitPending = -1
    this._closed = false
    this._poll = pollFor(this._base, this._cred.key)
    LIVE.add(this)
    hookExit()
  }

  /** A runtime with its keys fetched: Error(`runtime_shared_only`) against a local-mode dashboard. */
  static async open(options) {
    const rt = new Runtime(options)
    try {
      await rt.ready()
    } catch (e) {
      await rt.close()
      throw e
    }
    return rt
  }

  /** A runtime from CC_URL (or cc.config.json `runtime.url`) and the first credential EM5 finds; null in local mode
   * (neither a URL nor a credential). Only one of the two: Error(`runtime_credential_required` /
   * `runtime_url_required`), never a silent local fallback. */
  static async fromEnv({ environ = process.env, settings = null, config = null, ...options } = {}) {
    const rc = runtimeConfig(config)
    const url = String(environ.CC_URL || '').trim() || (typeof rc.url === 'string' ? rc.url : '')
    const cred = credentialFromEnv(environ, settings)
    if (!url && cred === null) return null
    if (cred === null) throw new Error('runtime_credential_required')
    if (!url) throw new Error('runtime_url_required')
    const pins = Array.isArray(rc.key_pins) ? rc.key_pins : null
    const iss = String(environ.CC_RUNTIME_ISSUER || '').trim() || (typeof rc.iss === 'string' ? rc.iss : null)
    const workspace = String(environ.CC_WORKSPACE || '').trim() || null
    const opts = { diskCache: rc.disk_cache === true, ...options, url, credential: cred, workspace, environ }
    if (pins && iss) { opts.keys = opts.keys || pins; opts.iss = opts.iss || iss }
    return Runtime.open(opts)
  }

  /** Fetch the runtime keys unless pinned. Error(`runtime_shared_only`) against a local-mode dashboard; another
   * failure is counted and calls refuse until the keys can be fetched. */
  async ready() {
    if (this._keys !== null && this._iss !== null) return
    try {
      await this._fetchKeys()
    } catch (e) {
      if (!(e instanceof ControlError)) throw e
      if (e.code === 'runtime_shared_only') throw new Error('runtime_shared_only')
      this._error(e.code)
    }
  }

  // -- public API --

  /** Run `fn` with its calls attributed to the person whose `userToken` this is (chain [person, runtime principal]),
   * to `project`, to the run `run` (one run id for every call in scope: the guard's turn counting spans them) and / or
   * to the conversation `conversation` (sent as `X-CC-Conversation`). AsyncLocalStorage: follows `await`. Answers what
   * `fn` answers.
   *
   * Scopes nest and the inner one wins field by field. `userToken` and its id always travel together: an inner token
   * replaces the outer pair, an inner scope without one keeps the outer pair, and the two are never mixed. A bad value
   * is a `TypeError` here, before any call. */
  actingAs({ userToken = null, project = null, run = null, conversation = null } = {}, fn) {
    let tid = null
    if (userToken != null) {
      tid = tokenId(userToken)
      if (tid === null) throw new TypeError('userToken is not an AgentQila token')
    }
    if (project != null && typeof project !== 'string') throw new TypeError('project must be a string id')
    if (run != null && !okId(run)) throw new TypeError('run must be an id: 1 to 128 characters of [A-Za-z0-9_.:-]')
    if (conversation != null && !conversationValid(conversation)) {
      throw new TypeError('conversation must be an id: 1 to 64 characters of [A-Za-z0-9_.:-]')
    }
    const cur = acting()
    const next = Object.freeze({
      userToken: userToken != null ? userToken : cur.userToken,
      userTokenId: userToken != null ? tid : cur.userTokenId,
      project: project != null ? project : cur.project,
      run: run != null ? run : cur.run,
      conversation: conversation != null ? conversation : cur.conversation,
    })
    return ACTING.run(next, fn)
  }

  /** `fn` wrapped to run inside `actingAs({userToken, project})`. */
  governed(fn, { project = null, userToken = null } = {}) {
    if (typeof fn !== 'function') throw new TypeError('governed(fn, options): fn must be a function')
    const rt = this
    return function governed(...args) { return rt.actingAs({ userToken, project }, () => fn.apply(this, args)) }
  }

  /** Govern an `@anthropic-ai/sdk` or `openai` client in place (EM22); answers the same client. A client whose base URL
   * is one of the install's proxy URLs is refused (`embedded_behind_proxy`, EM27): at wrap time when a bundle is
   * held, and on every call.
   *
   * `requireActing`: a call with no person (`actingAs({ userToken })`) in scope is refused `acting_required` (403)
   * before anything else happens. Without the person a call would fall back to the runtime's own principal, which can
   * hold wider rights than the person, so it is refused instead (a callback scheduled outside the scope has no
   * person, and is refused). Once a client requires a person it always does. */
  wrap(client, { requireActing = false, nonRetryable = false } = {}) { return wrap(this, client, { requireActing, nonRetryable }) }

  /** A governed `fetch` for `family` (`'anthropic'` or `'openai'`): the adapter `wrap` installs, as a function a
   * provider takes as its `fetch` option (the AI SDK's `createAnthropic({ fetch })`, a LangChain client's
   * `clientOptions.fetch`). A refusal comes back as the provider-shaped refusal `Response` (FM21): the proxy's body, a
   * status no client retries (408, 429 and 5xx become 403, the real one in `x-cc-refused-status`) and `x-should-retry:
   * false`, so the SDK raises its own status error (carrying the body and code) after exactly one attempt. `fetch`: the function underneath (default the
   * global `fetch`). `requireActing`: as for `wrap`. */
  fetch(family, { fetch: underlying = null, requireActing = false } = {}) {
    if (family !== 'anthropic' && family !== 'openai') throw new TypeError("family must be 'anthropic' or 'openai'")
    const original = underlying || ((...args) => globalThis.fetch(...args))
    if (typeof original !== 'function') throw new TypeError('fetch must be a function')
    return governedFetch(this, family, original, { nonRetryable: true, requireActing })
  }

  /** May the tool `name` run now? The core's verdict from the bundle held now (grants, the person-and-application
   * chain, asset rules, the unregistered-tool policy: the same decision the request and reply gates make), with one
   * content-free `tool_decision` record queued for upload under the current run. `server`: the MCP server of a plain
   * tool name (the key decided is then `mcp__<server>__<name>`). There is no argument: what a tool is given is never
   * seen here. Answers `{ allowed, code, outcome, requestId }`. Under `actingAs({ userToken })` the person's own
   * bundle decides. Throws `RefusedError` (`policy_unavailable`, `invalid_bundle`, `embedded_not_permitted`, ...) when
   * no verdict can be had: a tool whose verdict cannot be computed must not run, so there is no default answer here.
   * `TypeError` for a name that is not text. `requireActing`: with no person (`actingAs({ userToken })`) in scope the
   * check is refused `acting_required` (403) before any bundle is fetched, as `wrap(client, { requireActing })`
   * refuses a model call: the runtime's own principal can hold wider rights than the person, so its verdict must not
   * stand in for the person's. */
  async toolCall(name, { server = null, requireActing = false, agent = null } = {}) {
    if (typeof name !== 'string' || (server != null && typeof server !== 'string') || (agent != null && typeof agent !== 'string')) {
      throw new TypeError('name, server and agent must be strings')
    }
    if (this._closed) throw this._refuse(new RefusedError('policy_unavailable'))
    const who = acting()
    if (requireActing && !who.userToken) throw this._refuse(new RefusedError('acting_required', 403))
    this._ensureTimer()
    const held = await this._bundle(who)
    const requestId = crypto.randomUUID().replace(/-/g, '')
    // `agent`: the registered agent (as given to `connect(agent)`); default: the one named agent connected, if one
    const out = held.runtime.toolExecute(requestId, this._wall(), name, who.run, server, agent ?? this._defaultAgent())
    if (!out || out.ok !== true || (out.outcome !== 'allowed' && out.outcome !== 'withheld')) {
      const code = String((out && out.error) || 'engine_error')
      throw this._refuse(new RefusedError(code, code === 'invalid_request' ? 400 : 500))
    }
    const group = this._group(who.userToken, held.workspace)
    this._versions.set(group, held.epoch[1])
    this._finished(group, out.records || [], null, null)
    return { allowed: out.outcome === 'allowed', code: String(out.reason || ''), outcome: out.outcome, requestId }
  }

  /** The conversation id of a framework's thread id (FM10): `fw` + 30 hex, a digest keyed by a key derived from this
   * runtime's vault key (Rust, `conversation_id`), so the thread id itself never leaves the process. The same on every
   * process of an install that shares `CC_VAULT_KEY`; without one, per runtime. Uses the bundle held for the current
   * scope (fetched when none is held: `RefusedError` when it cannot be had). `RangeError` for a thread the core will not
   * digest (empty, over 1 KiB) or a bad framework name; `TypeError` for non-text. */
  async conversationId(framework, thread) {
    if (typeof framework !== 'string' || typeof thread !== 'string') throw new TypeError('framework and thread must be strings')
    if (this._closed) throw this._refuse(new RefusedError('policy_unavailable'))
    const held = await this._bundle(acting())
    const conv = held.runtime.conversationId(framework, thread)
    if (conv === null) throw new RangeError('this thread id cannot be made a conversation id (empty, over 1 KiB, or a bad framework)')
    return conv
  }

  /** The install's proxy URLs from the bundle the current principal holds (fetched when needed); null when no bundle
   * can be had now (the per-call check still applies). */
  async proxyUrls() {
    try {
      const held = await this._bundle(acting())
      return [...(held.facts.proxy_urls || [])]
    } catch (e) {
      if (e instanceof RefusedError) return null
      throw e
    }
  }

  _heldProxyUrls() {
    const held = this._held.get(this._key(acting()))
    return held && this._clock() < held.expires ? [...(held.facts.proxy_urls || [])] : null
  }

  /** Admit one provider call: `pre` then `admit`. Answers the call (send `call.body`) or throws RefusedError before any
   * byte reaches the provider. `target`: the URL the call goes to; one of the install's proxy URLs is refused
   * `embedded_behind_proxy` (EM27). */
  async begin(path, headers, body, { target = null, adapter = null } = {}) {
    if (this._closed) throw this._refuse(new RefusedError('policy_unavailable'))
    const who = acting()
    // usage, agent and prompt_score rows count (a run_begin row rides 1:1 with its usage and is never dropped either);
    // agent and prompt_score ride the telemetry queue, so that and the retry batches are counted too
    const counted = (r) => isObj(r) && (r.kind === 'usage' || r.kind === 'agent' || r.kind === 'prompt_score')
    const waiting = this._usage.filter(([, r]) => counted(r)).length + this._telemetry.filter(([, r]) => counted(r)).length +
      this._retry.reduce((n, b) => n + b.records.filter(counted).length, 0)
    if (waiting >= USAGE_MAX) {
      throw this._refuse(new RefusedError('records_backpressure', 503))
    }
    this._ensureTimer()
    const held = await this._bundle(who)
    if (target != null && behindProxy(target, held.facts.proxy_urls)) throw this._refuse(new RefusedError('embedded_behind_proxy', 400))
    if (target != null) {
      // the host must be a listed provider (profile registry, decided in Rust) or one that cannot leave the machine;
      // otherwise nothing is sent, as the proxy refuses an unsupported upstream. Fails closed without the addon.
      let refusal
      try { refusal = require('./rules').loadNative().providersCheck(String(target)) } catch { refusal = 'unsupported_provider' }
      if (refusal) throw this._refuse(new RefusedError(refusal, 400))
    }
    const now = this._clock()
    await this._ensureLease(held, now)
    const group = this._group(who.userToken, held.workspace)
    const hdrs = pairs(headers)
    if (who.project && !hdrs.some(([k]) => k.toLowerCase() === 'x-cc-project')) hdrs.push(['X-CC-Project', who.project])
    // added next to an application header that differs: the core sees two conversations and refuses
    // `invalid_conversation` (the scope never overrides what the application sent, and never hides it)
    if (who.conversation && !hdrs.some(([k, v]) => k.toLowerCase() === 'x-cc-conversation' && v === who.conversation)) {
      hdrs.push(['X-CC-Conversation', who.conversation])
    }
    const requestId = crypto.randomUUID().replace(/-/g, '')
    const raw = toBytes(body)
    if (raw === null || typeof path !== 'string') throw this._refuse(new RefusedError('invalid_request', 400))
    // close() may have begun while this call awaited its bundle or lease: it may already have settled the lease
    if (this._closed) throw this._refuse(new RefusedError('policy_unavailable'))
    const native = held.runtime.call(requestId, this._wall(), who.run) // one run id: turns are counted across calls
    if (typeof native.setClient === 'function') native.setClient(this._runClient, adapter)
    const leaseId = held.lease ? held.lease.leaseId : null
    if (leaseId !== null) this._openCalls.set(leaseId, (this._openCalls.get(leaseId) || 0) + 1) // not settled while open (I3)
    try {
      const pre = native.pre(path, hdrs, raw)
      this._versions.set(group, held.epoch[1])
      this._admittedOrThrow(pre, native, group, leaseId)
      const guarded = pre.body || raw
      const squeezed = compressBody(guarded, compressFamily(path), held.facts.compression_level, held.workspace, held.facts.context_budgets)
      const sent = squeezed.body
      // the compressor's stage facts become the call's trace steps (numbers and fixed words; never fails the call)
      if (squeezed.stats && typeof native.noteCompression === 'function') {
        try { native.noteCompression(JSON.stringify(squeezed.stats)) } catch { /* trace facts are not a decision */ }
      }
      const admit = native.admit(sent)
      this._admittedOrThrow(admit, native, group, leaseId)
      const call = new GovernedCall(this, held, native, admit.body || sent, admit.wait_ms || 0, group, leaseId, requestId, path)
      call.compression = squeezed.state
      return call
    } catch (e) {
      this._release(leaseId)
      throw e
    }
  }

  /** One round of background work: credential refresh, the epoch poll, bundle and lease refreshes, settlements and the
   * upload. The background timer runs it every 0.5 s; tests call it directly. */
  async tick() {
    if (this._ticking) return this._ticking
    this._ticking = this._tick().finally(() => { this._ticking = null })
    return this._ticking
  }

  async _tick() {
    const now = this._clock()
    try {
      if (this._cred.refreshDue(now)) await this._cred.current(this._client, now)
    } catch (e) { this._controlError(e) }
    try {
      await this._poll.poll(now, async () => this._client.epoch(await this._token(now), this._poll.hostId))
    } catch (e) { this._controlError(e) }
    await this._refreshBundles(now)
    await this._refreshLeases(now)
    await this._settlePending()
    await this._upload(now)
    await this._heartbeatAgents(now)
  }

  /** Connect a named registered agent (or the application runtime). Versions mean retrieved, not enforced by customer code. */
  async connect(agent = null) {
    if (this._closed) throw new Error('runtime_closed')
    const policy = this._core.handle('agent_presence', { action: 'policy', input: {} })
    if (policy.ok !== true) throw new Error('presence_core_unavailable')
    this._presencePolicy = policy
    const config = await this.applicationConfig(agent)
    const previous = this._presence.get(agent)
    this._presence.set(agent, { config_version: config.version, workspace_config_version: config.workspace_config_version,
      sequence: previous?.sequence || 0, next: 0 })
    await this._heartbeatAgents(this._clock(), agent, true)
    this._ensureTimer()
    return config
  }

  _defaultAgent() {
    const named = [...this._presence.keys()].filter((a) => a !== null)
    return named.length === 1 ? named[0] : null
  }

  /** The skills this application's use list delivers: `{mode, versions, skills: [{name, verdict, reason, explanation,
   * delivered, asset_id, description}], withheld, would_deny}`. `enforce` returns only allowed skills; `observe`
   * returns all and flags `would_deny`. `agent` (default: as `toolCall`) narrows. */
  async skills(agent = null) {
    return this._client.skills(await this._token(this._clock()), agent ?? this._defaultAgent())
  }

  /** A fresh bundle carries the application's configuration generation: presence reports it (drift clears). */
  _noteConfig(facts) {
    const v = facts && facts.use_list && facts.use_list.config_version
    if (!Number.isInteger(v) || v <= 0) return
    for (const state of this._presence.values()) {
      if (v > (state.config_version || 0)) { state.config_version = v; state.next = 0 }
    }
  }

  async _heartbeatAgents(now, only = null, explicit = false) {
    if (this._closed) return
    let sent = 0
    for (const [agent, state] of this._presence) {
      if ((explicit && agent !== only) || now < state.next) continue
      if (!explicit && sent >= this._presencePolicy.max_heartbeats_per_tick) break
      sent++
      state.sequence++; state.next = now + this._presencePolicy.heartbeat_interval_s
      const body = { agent, instance_id: this._presenceInstance, sdk_version: this._client.sdk,
        config_version: state.config_version, workspace_config_version: state.workspace_config_version,
        sequence: state.sequence, health: { open_calls: [...this._openCalls.values()].reduce((a, b) => a + b, 0),
          queued_records: this._usage.length + this._telemetry.length, retry_batches: this._retry.length,
          records_dropped: this._counts.records_dropped, records_uploaded: this._counts.records_uploaded } }
      try { await this._client.agentHeartbeat(await this._token(now), body) }
      catch (e) {
        this._error('agent_heartbeat_failed')
        if (explicit) throw e
        if (!e.status || [408, 429].includes(e.status) || e.status >= 500) break
      }
    }
  }

  /** Bundle ages, lease states, queue depths, record counts and the last errors by code. No token, no key. */
  async applicationConfig(agent = null) {
    return this._client.application(await this._token(this._clock()), agent)
  }

  async evaluate(runId, items, outputs, agent = null) {
    return this._client.evaluateApplication(await this._token(this._clock()), { run_id: runId, items, outputs, ...(agent === null ? {} : { agent }) })
  }

  status() {
    const now = this._clock()
    const bundles = [...this._held.values()].map((h) => ({
      workspace: h.workspace, acting_as: h.userToken != null, age_s: round(now - h.fetched),
      ttl_left_s: round(Math.max(0, h.expires - now)), auth_epoch: h.epoch[0], policy_version: h.epoch[1], budgeted: h.budgeted,
      lease: h.lease ? {
        micros: h.lease.body.micros, exhausted: h.lease.exhausted, ttl_left_s: round(Math.max(0, h.lease.expires - now)),
        state: now < h.lease.expires ? 'active' : 'expired',
      } : null,
    }))
    return {
      pid: process.pid, closed: this._closed, bundles,
      queues: { usage: this._usage.length, telemetry: this._telemetry.length, retry_batches: this._retry.length },
      ...this._counts, errors: { ...this._errors }, epoch: this._poll.value ? [...this._poll.value] : null,
    }
  }

  /** Stop the background timer and drain, within CLOSE_FLUSH_S (5 s) on the real monotonic clock, plus the transport
   * timeout of a request already sent when it passes: wait for calls still open and uploads in flight, upload the
   * queues (a failed upload is retried within the bound), then settle each released lease whose calls are closed and
   * whose usage was accepted. A lease that is not (or a settlement that fails) is left to expire and is charged in
   * full: over-counted, never under. */
  async close() {
    if (this._closed) return
    this._closed = true
    if (this._timer) { clearInterval(this._timer); this._timer = null }
    const deadline = monotonic() + CLOSE_FLUSH_S
    if (this._ticking) await this._ticking.catch(() => {})
    const busy = () => [...this._openCalls.values()].some((n) => n > 0) || this._uploading.size > 0 ||
      [...this._held.values()].some((h) => h.granting)
    while (busy() && monotonic() < deadline) await sleep(20) // open calls add their usage when they close
    this._emitOutcomes(true)
    for (const h of this._held.values()) {
      if (h.lease) {
        this._toSettle.push([h.lease.leaseId, h.userToken, h.workspace, h.epoch[1]])
        h.lease = null
        h.runtime.setLease(null) // nothing more is admitted against a lease being settled
      }
    }
    for (;;) {
      if (this._usage.length || this._telemetry.length || this._retry.length) await this._upload(this._clock(), true)
      this._settleAfter = 0
      await this._settlePending()
      const left = this._usage.length || this._telemetry.length || this._retry.length || this._toSettle.length
      if (!left || monotonic() >= deadline) break
      await sleep(Math.min(200, Math.max(0, (deadline - monotonic()) * 1000)))
    }
    LIVE.delete(this)
  }

  /** No token, key or queued record in logs: `console.log(rt)` shows what this does. */
  [Symbol.for('nodejs.util.inspect.custom')]() {
    return `Runtime { url: '${this._base}', workspace: ${this.workspace ? `'${this.workspace}'` : null}, credential: '${this._cred.key}', closed: ${this._closed} }`
  }

  toJSON() { return { url: this._base, workspace: this.workspace, credential: this._cred.key, closed: this._closed } }

  _beforeExit() {
    if (this._closed) return
    const pending = this._usage.length + this._telemetry.length + this._retry.length + this._held.size
    if (pending === this._exitPending) return // the last flush made no progress: let the process end
    this._exitPending = pending
    this.close().catch(() => {})
  }

  // -- bundles --

  async _bundle(who) {
    const key = this._key(who)
    const held = this._held.get(key)
    if (held && this._clock() < held.expires) {
      this._held.delete(key)
      this._held.set(key, held)
      return held
    }
    let p = this._fetching.get(key)
    if (!p) {
      p = (async () => {
        const again = this._held.get(key)
        if (again && this._clock() < again.expires) return again
        if (again) this._drop(key)
        if (!who.userToken && this._disk) {
          const loaded = await this._loadDisk(key)
          if (loaded) { this._install(loaded); return loaded }
        }
        const fresh = await this._fetch(key, who.userToken, who.userTokenId)
        this._install(fresh)
        return fresh
      })().finally(() => this._fetching.delete(key))
      this._fetching.set(key, p)
    }
    try {
      return await p
    } catch (e) {
      if (e instanceof RefusedError) throw this._refuse(e)
      throw this._refuse(new RefusedError('policy_unavailable', 503))
    }
  }

  /** The held-bundle key of `who`: '' for the runtime's own principal, else an HMAC of the full user token under this
   * runtime's random salt (never the token's public id alone, never the token itself). */
  _key(who) {
    return who.userToken ? 'u:' + crypto.createHmac('sha256', this._keySalt).update(String(who.userToken)).digest('hex') : ''
  }

  _stale(held) { return older(held.epoch, this._poll.value) || this._poll.denied > this._seenDenied }

  _open(token, aud, nowServer) {
    return this._core.openRuntime({ token, keys: this._keys || [], iss: this._iss || '', aud, config: this._config, nowServer, turns: this._turns })
  }

  async _fetch(key, userToken, userTokenId) {
    const t0 = this._clock()
    let token
    let out
    try {
      token = await this._token(t0)
      if (this._keys === null) await this._fetchKeys()
      const own = userToken ? null : this.workspace
      // the runtime's own workspace is known before the fetch: its host headers (per-host rate limit)
      const prev = own ? this._held.get(key) : null
      const host = own ? this._client.hostHeaders(this._hostId(own), prev ? prev.epoch[1] : 0) : null
      try {
        out = await this._client.policy(token, userToken, own, host)
      } catch (e) {
        if (!(e instanceof ControlError) || e.code !== 'host_conflict' || !own) throw e
        this._hosts.delete(own) // another process used the host id: a new one, and one retry
        out = await this._client.policy(token, userToken, own, this._client.hostHeaders(this._hostId(own), prev ? prev.epoch[1] : 0))
      }
    } catch (e) {
      if (!(e instanceof ControlError)) throw e
      this._error(e.code)
      const r = SERVER_CODES.includes(e.code) ? new RefusedError(e.code, e.status || 503) : new RefusedError('policy_unavailable', 503)
      r.definite = e.refused
      throw r
    }
    const bundle = out.bundle
    const nowServer = out.now
    if (typeof bundle !== 'string' || !isInt(nowServer)) {
      this._error('invalid_answer')
      const r = new RefusedError('policy_unavailable', 503)
      r.definite = false
      throw r
    }
    const aud = [tokenId(token), ...(userTokenId ? [userTokenId] : [])]
    let { runtime, answer } = this._open(bundle, aud, nowServer)
    if (!runtime && answer.refuse === 'unknown_key' && !this._pinned) {
      try { // a rotated key: fetch the live keys once and verify again
        await this._fetchKeys()
        ;({ runtime, answer } = this._open(bundle, aud, nowServer))
      } catch (e) {
        if (!(e instanceof ControlError)) throw e
        this._error(e.code)
      }
    }
    if (!runtime || !answer.ok) {
      this._error(String(answer.refuse || answer.error || 'invalid_bundle'))
      throw new RefusedError('invalid_bundle', 503)
    }
    const facts = runtime.facts() || {}
    if (!Object.keys(facts).length || (!userToken && this.workspace && facts.workspace !== this.workspace)) {
      this._error('invalid_bundle')
      throw new RefusedError('invalid_bundle', 503)
    }
    const ttl = Math.min(Math.trunc(Number(answer.ttl_s) || 0), this._ttlCap)
    const held = new Held(key, bundle, runtime, facts, t0, t0 + ttl, t0 + ttl / 2, userToken)
    const prev = this._held.get(key)
    if (older(held.epoch, this._poll.value) || (prev && older(held.epoch, prev.epoch))) {
      this._error('bundle_older_than_epoch')
      throw new RefusedError('policy_unavailable', 503)
    }
    if (!userToken && this._disk) this._storeDisk(key, bundle, nowServer, t0, ttl)
    return held
  }

  _install(held) {
    const prev = this._held.get(held.key)
    if (prev && prev.lease) {
      // the same lease: its book (debits so far, and calls of the old bundle still in flight) carries over
      if (prev.workspace === held.workspace && this._clock() < prev.lease.expires && held.runtime.adoptLease(prev.runtime).ok) {
        held.lease = prev.lease
      }
      if (!held.lease) this._toSettle.push([prev.lease.leaseId, prev.userToken, prev.workspace, prev.epoch[1]])
    }
    if (prev && prev.granting && !held.lease && prev.workspace === held.workspace) {
      // the single-flight grant follows the bundle: calls on the new one wait for it (no second grant)
      held.granting = prev.granting
      held.nextGrantAt = prev.nextGrantAt
    }
    this._held.delete(held.key)
    this._held.set(held.key, held)
    if (!held.userToken) this._noteConfig(held.facts)
    this._seenDenied = this._poll.denied
    while (this._held.size > CACHE_MAX) {
      const [k, old] = this._held.entries().next().value
      this._held.delete(k)
      if (old.lease) this._toSettle.push([old.lease.leaseId, old.userToken, old.workspace, old.epoch[1]])
    }
  }

  _drop(key) {
    const old = this._held.get(key)
    if (!old) return
    this._held.delete(key)
    if (old.lease) this._toSettle.push([old.lease.leaseId, old.userToken, old.workspace, old.epoch[1]])
  }

  async _refreshBundles(now) {
    const denied = this._poll.denied > this._seenDenied
    for (const h of [...this._held.values()]) {
      if (now >= h.expires) { this._drop(h.key); continue }
      if (!(denied || now >= h.refreshAt || older(h.epoch, this._poll.value))) continue
      let fresh
      try {
        fresh = await this._fetch(h.key, h.userToken, h.userToken ? tokenId(h.userToken) : null)
      } catch (e) {
        if (!(e instanceof RefusedError)) throw e
        // refused (revoked token, removed member, placement off, a bundle that does not verify or is older than the
        // epoch): dropped at once; an outage: kept until it expires
        if (e.definite && this._held.get(h.key) === h) this._drop(h.key)
        continue
      }
      this._install(fresh)
    }
  }

  // -- leases --

  /** `wait`: how long a call waits for a grant already in flight (the tick passes 0 and does not await). */
  async _ensureLease(held, now, wait = LEASE_WAIT_S) {
    if (!held.budgeted) return
    const lease = held.lease
    if (lease && now >= lease.expires) {
      held.runtime.setLease(null)
      held.lease = null
      // an expired lease is charged in full; a settlement within 24 h corrects it
      this._toSettle.push([lease.leaseId, held.userToken, held.workspace, held.epoch[1]])
    }
    if (!held.lease) await this._grantOnce(held, now, wait)
  }

  /** One grant in flight per held bundle (I4): the first caller grants (when `nextGrantAt` allows); a caller that finds
   * a grant in flight waits up to `wait` seconds for it instead of refusing (the tick never waits). No two grants for
   * one bundle at once. */
  async _grantOnce(held, now, wait) {
    if (held.granting) {
      if (wait > 0) {
        let timer
        await Promise.race([held.granting, new Promise((r) => { timer = setTimeout(r, wait * 1000); timer.unref() })])
        clearTimeout(timer)
      }
      return
    }
    if (now < held.nextGrantAt) return
    const p = this._grant(held, now).finally(() => {
      // (also on a newer bundle the grant was carried to)
      for (const h of [held, ...this._held.values()]) if (h.granting === p) h.granting = null
    })
    held.granting = p
    await p
  }

  async _grant(held, now) {
    held.nextGrantAt = now + GRANT_RETRY_S
    let token
    let out
    try {
      token = await this._token(now)
      out = await this._client.lease(token, held.userToken, this._hostOf(held), 'grant')
    } catch (e) {
      if (!(e instanceof ControlError)) throw e
      this._error(e.code)
      if (e.code === 'host_conflict') this._hosts.delete(held.workspace)
      else held.nextGrantAt = now + Math.max(GRANT_RETRY_S, e.retryAfter || 0) // never before the Retry-After
      return
    }
    const raw = out.lease
    const nowServer = out.now
    if (raw == null) { this._error(String(out.reason || 'no_lease')); return }
    const aud = [tokenId(token), ...(held.userToken ? [tokenId(held.userToken)] : [])]
    const expect = { kind: 'lease', iss: this._iss || '', aud }
    if (isInt(nowServer)) expect.now_server = nowServer
    const v = this._core.runtimeVerify({ token: raw, keys: this._keys || [], expect })
    let payload = v.ok ? v.payload : null
    if (typeof payload === 'string') { try { payload = JSON.parse(payload) } catch { payload = null } }
    if (!isObj(payload) || payload.workspace !== held.workspace || typeof payload.lease_id !== 'string' || !LEASE_FIELDS.every((k) => k in payload)) {
      this._error(v.ok ? 'invalid_lease' : String(v.refuse || v.error || 'invalid_lease'))
      return
    }
    const body = Object.fromEntries(LEASE_FIELDS.map((k) => [k, payload[k]]))
    if (this._closed) { // granted while close() ran: never installed, settled with the rest
      this._toSettle.push([payload.lease_id, held.userToken, held.workspace, held.epoch[1]])
      return
    }
    if (!held.runtime.setLease(body).ok) { this._error('invalid_lease'); return }
    const ttl = Math.trunc(Number(v.ttl_s) || 0)
    const old = held.lease
    held.lease = { leaseId: payload.lease_id, body, expires: now + ttl, refreshAt: now + ttl / 2, exhausted: Boolean(body.exhausted) }
    if (old && old.leaseId !== held.lease.leaseId) this._toSettle.push([old.leaseId, held.userToken, held.workspace, held.epoch[1]])
    // a newer bundle replaced this one while the grant was in flight: it takes the lease over
    const cur = this._held.get(held.key)
    if (cur && cur !== held && !cur.lease && cur.workspace === held.workspace && cur.runtime.adoptLease(held.runtime).ok) cur.lease = held.lease
  }

  async _refreshLeases(now) {
    for (const h of [...this._held.values()]) {
      if (!h.budgeted) continue
      const lease = h.lease
      let due = !lease || now >= lease.refreshAt
      if (lease && !due && !lease.exhausted) {
        const st = h.runtime.leaseStatus(this._wall())
        due = Boolean(st && isObj(st.verdict) && st.verdict.refresh)
      }
      if (!due || now < h.nextGrantAt) continue
      // the tick starts the grant and goes on: it never waits on a grant (its own or a call's)
      if (!lease || now >= lease.expires) this._ensureLease(h, now, 0).catch(() => this._error('internal_error'))
      else await this._grantOnce(h, now, 0)
    }
  }

  /** Lease ids named by usage not yet accepted by the control plane (queued or waiting in a retry batch). */
  _unsentLeases() {
    const ids = new Set(this._uploading.keys())
    for (const [, r] of this._usage) if (r.lease_id != null) ids.add(r.lease_id)
    for (const b of this._retry) if (b.usage) for (const r of b.records) if (isObj(r) && r.kind === 'usage' && r.lease_id != null) ids.add(r.lease_id)
    return ids
  }

  /** Settle released leases, each only once the usage naming it has been accepted: settling drops the lease's unused
   * reservation, so usage still queued would be counted nowhere (another host or a proxy replica could spend it
   * again). The usage is sent first; a lease whose usage cannot be sent stays unsettled (it expires and is charged in
   * full, then a later settlement within 24 h corrects it: over-count, never under). */
  async _settlePending() {
    // a lease whose usage the control plane refused is never settled: it expires and is charged in full
    let todo = this._toSettle.filter((t) => !this._unsettleable.has(t[0]))
    this._toSettle = []
    if (!todo.length) return
    let unsent = this._unsentLeases()
    if (todo.some((t) => unsent.has(t[0]))) {
      const now = this._clock()
      if (now >= this._uploadAfter) await this._upload(now, true)
      unsent = this._unsentLeases()
    }
    // and never while a call admitted on it is still open (its usage is still to come)
    for (const [k, n] of this._openCalls) if (n > 0) unsent.add(k)
    todo = todo.filter((t) => !this._unsettleable.has(t[0])) // (the upload above may have refused usage)
    let later = todo.filter((t) => unsent.has(t[0]))
    todo = todo.filter((t) => !unsent.has(t[0]))
    const now = this._clock()
    if (todo.length && now < this._settleAfter) { later = [...later, ...todo]; todo = [] }
    if (later.length) this._toSettle = [...later, ...this._toSettle]
    if (!todo.length) return
    let token
    try { token = await this._token(now) } catch (e) { this._controlError(e); this._toSettle = [...todo, ...this._toSettle]; return }
    for (let i = 0; i < todo.length; i++) {
      const [leaseId, userToken, workspace, version] = todo[i]
      try {
        await this._client.lease(token, userToken, this._client.hostHeaders(this._hostId(workspace), version), 'settle', leaseId)
      } catch (e) {
        this._controlError(e)
        if (e instanceof ControlError && !e.refused) { // an outage: retried later (backed off); a refusal stands
          this._toSettle = [...todo.slice(i), ...this._toSettle]
          this._settleFailures += 1
          const backoff = Math.min(30, 2 ** this._settleFailures) * (0.8 + Math.random() * 0.4)
          this._settleAfter = now + Math.max(backoff, e.retryAfter || 0)
          return
        }
        continue
      }
      this._settleFailures = 0
    }
  }

  /** A call admitted on `leaseId` closed (or never got past admission). */
  _release(leaseId) {
    if (leaseId == null) return
    const n = (this._openCalls.get(leaseId) || 0) - 1
    if (n > 0) this._openCalls.set(leaseId, n)
    else this._openCalls.delete(leaseId)
  }

  /** A batch the control plane will never take: counted and dropped. The leases its usage names are never settled
   * (settling would release spend that was never recorded): they expire and are charged in full. */
  _poisoned(records) {
    this._counts.records_refused += records.length
    this._counts.batches_dropped += 1
    for (const r of records) if (isObj(r) && r.kind === 'usage' && r.lease_id != null) this._unsettleable.add(r.lease_id)
  }

  // -- records --

  _group(userToken, workspace) {
    const k = `${this._key({ userToken })}\n${workspace}`
    let g = this._groups.get(k)
    if (!g) {
      g = { workspace }
      Object.defineProperty(g, 'userToken', { value: userToken || null, enumerable: false })
      this._groups.set(k, Object.freeze(g))
    }
    return g
  }

  _finished(group, records, leaseId, outcome) {
    for (let r of records) {
      if (!isObj(r)) continue
      if (r.kind === 'usage' || r.kind === 'run_begin') { // a run's client rides ahead of its usage, never dropped
        if (r.kind === 'usage' && leaseId != null && !('lease_id' in r)) r = { ...r, lease_id: leaseId }
        this._usage.push([group, r])
      } else {
        this._pushTelemetry(group, r)
      }
    }
    if (outcome != null) this._countOutcome(group, outcome) // (a tool decision is not a call: not counted)
    if (this._usage.length + this._telemetry.length >= UPLOAD_BATCH_ROWS) this._kick()
  }

  _pushTelemetry(group, r) {
    if (this._telemetry.length >= TELEMETRY_MAX) { this._telemetry.shift(); this._counts.records_dropped += 1 }
    this._telemetry.push([group, r])
  }

  _countOutcome(group, outcome) {
    const label = String(outcome).toLowerCase().replace(/[^a-z_]/g, '').slice(0, 27) || 'other'
    const minute = Math.floor(this._wall() / 60)
    let per = this._outcomes.get(group)
    if (!per) { per = new Map(); this._outcomes.set(group, per) }
    const counts = per.get(minute) || {}
    counts[label] = (counts[label] || 0) + 1
    per.set(minute, counts)
  }

  _emitOutcomes(final = false) {
    const nowMin = Math.floor(this._wall() / 60)
    for (const [group, minutes] of [...this._outcomes]) {
      for (const minute of [...minutes.keys()].sort((a, b) => a - b)) {
        if (final || minute < nowMin) {
          this._pushTelemetry(group, { kind: 'outcomes', minute, counts: minutes.get(minute) })
          minutes.delete(minute)
        }
      }
      if (!minutes.size) this._outcomes.delete(group)
    }
  }

  async _upload(now, force = false) {
    const pending = this._usage.length + this._telemetry.length
    const due = force || (pending > 0 && (pending >= UPLOAD_BATCH_ROWS || now - this._lastUpload >= UPLOAD_EVERY_S))
    if (!(due || this._retry.length) || (!force && now < this._uploadAfter)) return
    this._emitOutcomes()
    const batches = this._retry
    this._retry = []
    const items = [...this._usage, ...this._telemetry]
    this._usage = []
    this._telemetry = []
    this._lastUpload = now
    const grouped = new Map()
    for (const [group, rec] of items) {
      if (!grouped.has(group)) grouped.set(group, [])
      grouped.get(group).push(rec)
    }
    for (const [group, recs] of grouped) {
      const version = this._bundleVersion(group, true)
      let batch = []
      let size = 2
      for (const rec of recs) {
        const n = JSON.stringify(rec).length + 1
        if (batch.length && (batch.length >= UPLOAD_BATCH_ROWS || size + n > UPLOAD_BATCH_BYTES)) {
          batches.push(this._batch(group, batch, version))
          batch = []
          size = 2
        }
        batch.push(rec)
        size += n
      }
      if (batch.length) batches.push(this._batch(group, batch, version))
    }
    // usage on its way is not yet accepted: its leases are not settled meanwhile
    const inflight = []
    for (const b of batches) for (const r of b.records) if (isObj(r) && r.kind === 'usage' && r.lease_id != null) inflight.push(r.lease_id)
    for (const id of inflight) this._uploading.set(id, (this._uploading.get(id) || 0) + 1)
    let failed = []
    try {
      let token = null
      try { token = await this._token(now) } catch (e) { this._controlError(e); failed = batches }
      if (token !== null) {
        for (let i = 0; i < batches.length; i++) {
          const b = batches[i]
          let out
          try {
            const gz = zlib.gzipSync(Buffer.from(JSON.stringify(b.records), 'utf8'))
            out = await this._client.records(token, b.group.userToken, this._client.hostHeaders(this._hostId(b.group.workspace), b.version), b.key, gz)
          } catch (e) {
            if (!(e instanceof ControlError)) { failed = batches.slice(i); throw e }
            this._error(e.code)
            if (e.code === 'host_conflict') {
              this._hosts.delete(b.group.workspace)
            } else if (e.refused && !(e.status === 401 && !b.group.userToken)) {
              // the runtime's own credential refused 401 is an outage instead (a rotation, a brief lapse): kept and
              // retried with backoff, bounded by the usage queue's backpressure
              // a definite no for this batch (a revoked person's token, a malformed batch, ...): dropped and counted,
              // never retried, and it never holds up the other batches (I1)
              this._poisoned(b.records)
              continue
            }
            failed = batches.slice(i) // an outage (no answer, 5xx, 408, 429): this batch and the rest wait
            this._uploadFailures += 1
            const backoff = Math.min(60, 2 ** this._uploadFailures) * (0.8 + Math.random() * 0.4)
            this._uploadAfter = now + Math.max(backoff, e.retryAfter || 0)
            break
          }
          this._uploadFailures = 0
          for (const r of out.refusals || []) {
            this._error(String((r && r.code) || 'refused'))
            // usage refused record by record: never release a reservation for unrecorded spend
            const rec = r && Number.isInteger(r.index) ? b.records[r.index] : null
            if (isObj(rec) && rec.kind === 'usage' && rec.lease_id != null) this._unsettleable.add(rec.lease_id)
          }
          this._counts.records_refused += Number(out.refused) || 0
          this._counts.records_uploaded += Number(out.accepted) || 0
        }
      }
    } finally {
      this._retry = [...failed, ...this._retry]
      for (const id of inflight) {
        const n = (this._uploading.get(id) || 0) - 1
        if (n > 0) this._uploading.set(id, n)
        else this._uploading.delete(id)
      }
    }
  }

  _batch(group, records, version = 0) {
    return { group, key: crypto.randomUUID().replace(/-/g, ''), records, usage: records.some((r) => r.kind === 'usage'), version }
  }

  /** The policy version of the bundle a record group's records came from (`X-CC-Bundle-Version`); for a group with no
   * admitted call (refusal counts only), the newest held bundle of its workspace; else 0. `take`: forget the entry
   * (its records are being batched; the batch keeps the version across retries). */
  _bundleVersion(group, take = false) {
    let v = this._versions.get(group)
    if (take) this._versions.delete(group)
    if (v === undefined) {
      v = 0
      for (const h of this._held.values()) if (h.workspace === group.workspace) v = Math.max(v, h.epoch[1])
    }
    return v
  }

  // -- helpers --

  _token(now) { return this._cred.current(this._client, now) }

  async _fetchKeys() {
    const out = await this._client.keys()
    const keys = out.keys
    const iss = out.iss
    if (!Array.isArray(keys) || !keys.length || typeof iss !== 'string') throw new ControlError('invalid_answer', 200)
    this._keys = keys.filter(isObj).map((k) => ({ kid: k.kid, public: k.public }))
    if (this._iss === null) this._iss = iss
  }

  _hostId(workspace) {
    let hid = this._hosts.get(workspace)
    if (!hid) { hid = crypto.randomBytes(18).toString('base64url'); this._hosts.set(workspace, hid) } // 24 chars [A-Za-z0-9_-]
    return hid
  }

  _hostOf(held) { return this._client.hostHeaders(this._hostId(held.workspace), held.epoch[1]) }

  _admittedOrThrow(ans, native, group, leaseId) {
    if (ans.ok && ans.action === 'forward' && ans.refuse == null) return
    const ref = isObj(ans.refuse) ? ans.refuse : {}
    const code = String(ref.code || ans.code || ans.error || 'engine_error')
    const status = isInt(ref.status) ? ref.status : 500
    const closed = native.close() // the refusal's own decision record (as the proxy records it)
    this._finished(group, closed.records || [], leaseId, code)
    throw this._refuse(new RefusedError(code, status, ref.body == null ? null : ref.body, ref.headers, String(ref.component || 'embedded')), true)
  }

  _refuse(r, counted = false) {
    this._error(r.code)
    if (!counted) this._countOutcome(this._group(null, this.workspace || ''), r.code)
    return r
  }

  _error(code) { this._errors[code] = (this._errors[code] || 0) + 1 }

  _controlError(e) {
    if (e instanceof ControlError) this._error(e.code)
    else this._error('internal_error')
  }

  _ensureTimer() {
    if (!this._background || this._closed || this._timer) return
    const ref = new WeakRef(this)
    const timer = setInterval(() => {
      const rt = ref.deref()
      if (!rt || rt._closed) { clearInterval(timer); return }
      rt.tick().catch(() => rt._error('internal_error')) // the timer never dies on one bad round
    }, TICK_MS)
    timer.unref()
    this._timer = timer
  }

  _kick() {
    if (!this._background || this._closed) return
    const im = setImmediate(() => { this.tick().catch(() => this._error('internal_error')) })
    im.unref()
  }

  // -- disk cache (EM12) --

  _diskPath(key) {
    if (!this._disk) return null
    const name = crypto.createHash('sha256').update(`${this._base}\n${this._cred.key}\n${this.workspace || ''}\n${key}`).digest('hex').slice(0, 40)
    return path.join(this._disk, `node-bundle-${name}.json`)
  }

  _storeDisk(key, bundle, nowServer, fetched, ttl) {
    const file = this._diskPath(key)
    if (!file) return
    try {
      fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
      if (!internals.restrict(path.dirname(file), true)) { this._error('disk_cache_acl'); return } // owner-only or not at all
      const data = JSON.stringify({ v: 1, bundle, now_server: nowServer, fetched_mono: fetched, fetched_wall: this._wall() - (this._clock() - fetched), ttl_s: ttl })
      const tmp = `${file}.${process.pid}.${crypto.randomBytes(4).toString('hex')}.tmp`
      fs.writeFileSync(tmp, data, { flag: 'wx', mode: 0o600 })
      if (!internals.restrict(tmp, false)) { try { fs.unlinkSync(tmp) } catch { /* gone */ } this._error('disk_cache_acl'); return }
      fs.renameSync(tmp, file)
    } catch {
      this._error('disk_cache_unwritable')
    }
  }

  /** A cached bundle, re-verified (signature, issuer, audience, the iat window at fetch) and still within its
   * fetch-time bound on this boot's monotonic clock; else null (the file is ignored). */
  async _loadDisk(key) {
    const file = this._diskPath(key)
    if (!file) return null
    let data
    try { data = JSON.parse(fs.readFileSync(file, 'utf8')) } catch { return null }
    if (!isObj(data) || data.v !== 1) return null
    const { bundle, now_server: nowServer, fetched_mono: fetched, fetched_wall: fetchedWall, ttl_s: ttlStored } = data
    if (typeof bundle !== 'string' || !isInt(nowServer) || ![fetched, fetchedWall, ttlStored].every((x) => typeof x === 'number' && Number.isFinite(x))) return null
    const now = this._clock()
    const wall = this._wall()
    // same boot and a consistent wall clock (a check that can only refuse, never extend)
    if (now < fetched || Math.abs((wall - fetchedWall) - (now - fetched)) > DISK_SLACK_S) return null
    let token
    try { token = await this._token(now) } catch (e) { this._controlError(e); return null }
    if (this._keys === null) return null
    const { runtime, answer } = this._open(bundle, [tokenId(token)], nowServer)
    if (!runtime || !answer.ok) return null
    const ttl = Math.min(Math.trunc(Number(answer.ttl_s) || 0), Math.trunc(ttlStored), this._ttlCap)
    if (now >= fetched + ttl) return null
    const facts = runtime.facts() || {}
    if (!Object.keys(facts).length || (this.workspace && facts.workspace !== this.workspace)) return null
    const held = new Held(key, bundle, runtime, facts, fetched, fetched + ttl, fetched + ttl / 2, null)
    return this._stale(held) ? null : held
  }
}

const round = (x) => Math.round(x * 1000) / 1000

class Held {
  constructor(key, token, runtime, facts, fetched, expires, refreshAt, userToken) {
    this.key = key
    this.token = token // the signed bundle (not a credential)
    this.runtime = runtime
    this.facts = facts
    this.fetched = fetched
    this.expires = expires
    this.refreshAt = refreshAt
    Object.defineProperty(this, 'userToken', { value: userToken || null, enumerable: false })
    this.lease = null
    this.nextGrantAt = 0
    this.granting = null // the grant in flight (single flight)
  }

  get epoch() { return [Number(this.facts.auth_epoch) || 0, Number(this.facts.policy_version) || 0] }
  get workspace() { return String(this.facts.workspace || '') }
  get budgeted() { return Boolean(isObj(this.facts.budget) && this.facts.budget.has_budget) }
}

// ---- client adapters (EM22 / EM23 / EM27) ----

/** Refusal responses handed to the SDK, by their Headers object (the SDK passes `response.headers` to
 * `makeStatusError`); a provider can never forge one. */
const REFUSALS = new WeakMap()
/** Abandoned streams (never read to the end, never cancelled) are closed when collected. */
const ABANDONED = new FinalizationRegistry((state) => { try { state.close() } catch { /* best effort */ } })

function familyOf(client) {
  if (!client || typeof client !== 'object') return null
  // cohere-ai (P3): CohereClient / CohereClientV2
  for (let p = Object.getPrototypeOf(client); p && p !== Object.prototype; p = Object.getPrototypeOf(p)) {
    const n = p.constructor && p.constructor.name
    if (n === 'CohereClientV2' || n === 'CohereClient') return 'cohere'
  }
  let ua = ''
  try { ua = typeof client.getUserAgent === 'function' ? String(client.getUserAgent()) : '' } catch { ua = '' }
  if (/^Anthropic\//i.test(ua)) return 'anthropic'
  if (/^(Azure)?OpenAI\//i.test(ua)) return 'openai'
  for (let p = Object.getPrototypeOf(client); p && p !== Object.prototype; p = Object.getPrototypeOf(p)) {
    const n = p.constructor && p.constructor.name
    if (n === 'BaseAnthropic' || n === 'Anthropic') return 'anthropic'
    if (n === 'OpenAI' || n === 'AzureOpenAI') return 'openai'
  }
  return null
}

/** The provider route the core knows (`/v1/messages`, `/v1/chat/completions`, `/v1/responses` and its subpaths)
 * behind any base-URL prefix. */
const GEMINI_VERSION = /\/v1(?:beta1?|alpha)?\//
function governedPath(p, family) {
  // Cohere: `/v2/chat` is the one governed route; any other path is refused `unsupported_path` by the core
  if (family === 'cohere') return p.replace(/\/+$/, '').endsWith(COHERE_CHAT_PATH) ? COHERE_CHAT_PATH : '/_unsupported_cohere' + p
  if (family === 'gemini') { // `/v1beta/models/m:generateContent`, Vertex `/v1/projects/...`: from the version segment
    const m = GEMINI_VERSION.exec(p)
    return m ? p.slice(m.index) : p
  }
  const i = p.lastIndexOf('/v1/')
  if (i >= 0) return p.slice(i)
  if (family === 'openai' && p.endsWith('/chat/completions')) return '/v1/chat/completions'
  if (family === 'openai') { // a base URL without /v1: the Responses API (C3 R4 RA1, RA39)
    const j = p.indexOf('/responses')
    if (j >= 0 && p.slice(j).replace(/\/+$/, '').split('/').length <= 4) return '/v1' + p.slice(j)
  }
  return p
}

/** The query of a stored-response call (`?stream=true`, `?starting_after=`), which the core reads (C3 R4 RA17); other
 * calls travel without one. */
function storedQuery(u, family) {
  if (family === 'gemini') return u.searchParams.get('alt') === 'sse' ? '?alt=sse' : '' // the one query the core reads
  return /\/responses\/[^/]+(\/input_items)?\/?$/.test(u.pathname) ? u.search : ''
}

/** A refusal the core did not shape gets this client family's error body. */
function shape(r, family) {
  if (r.defaultBody) {
    const message = `AgentQila refused this call (${r.code}).`
    if (family === 'cohere') {
      r.body = { message }
    } else if (family === 'gemini') {
      const kind = { 400: 'INVALID_ARGUMENT', 401: 'UNAUTHENTICATED', 403: 'PERMISSION_DENIED', 404: 'NOT_FOUND', 429: 'RESOURCE_EXHAUSTED', 500: 'INTERNAL' }[r.status] || 'UNAVAILABLE'
      r.body = { error: { code: r.status, message, status: kind, details: [{ '@type': 'type.googleapis.com/google.rpc.ErrorInfo', reason: r.code, domain: 'contextcompiler' }] } }
    } else if (family === 'openai') {
      r.body = { error: { message, type: r.status >= 500 ? 'server_error' : 'invalid_request_error', code: r.code } }
    } else {
      const kind = r.status >= 500 ? 'api_error' : r.status === 403 ? 'permission_error' : 'invalid_request_error'
      r.body = { type: 'error', error: { type: kind, message } }
    }
    r.defaultBody = false
  }
  return r
}

/** The refusal as a status no client retries (FM21): 408, 429 and every 5xx become 403 (the real status travels in
 * `x-cc-refused-status`); a 4xx the SDKs and LangChain's caller already treat as final is kept. With `x-should-retry:
 * false` (set by `refusalResponse`) the official SDKs make exactly one attempt. */
function retrySafe(r) {
  const s = r.status
  if (s === 408 || s === 429 || s >= 500) {
    r.headers = [...r.headers, ['x-cc-refused-status', String(s)]]
    r.status = 403
  }
  return r
}

function refusalResponse(r) {
  const headers = new Headers()
  for (const [k, v] of r.headers) if (!BODY_HEADERS.has(k.toLowerCase())) headers.append(k, v)
  if (!headers.has('x-should-retry')) headers.set('x-should-retry', 'false')
  headers.set('content-type', 'application/json')
  const res = new Response(JSON.stringify(r.body), { status: r.status, headers })
  REFUSALS.set(res.headers, r)
  return res
}

/** The SDK's own status error, also `instanceof RefusedError`, carrying the runtime's code / body / component. */
function combine(err, r) {
  if (!err || typeof err !== 'object') return err
  err[REFUSED] = true
  err.code = r.code
  err.body = r.body
  err.component = r.component
  err.definite = r.definite
  err.refusalHeaders = r.headers
  return err
}

// SSE: an incremental frame reader and the encoder of the core's frames.
class SSE {
  constructor() { this.buf = Buffer.alloc(0); this.event = null; this.data = [] }

  feed(chunk) {
    this.buf = this.buf.length ? Buffer.concat([this.buf, Buffer.from(chunk)]) : Buffer.from(chunk)
    const out = []
    for (;;) {
      const i = this.buf.indexOf(10)
      if (i < 0) return out
      let line = this.buf.subarray(0, i)
      this.buf = this.buf.subarray(i + 1)
      if (line.length && line[line.length - 1] === 13) line = line.subarray(0, line.length - 1)
      this._line(line.toString('utf8'), out)
    }
  }

  end() {
    const out = []
    if (this.buf.length) {
      let line = this.buf
      this.buf = Buffer.alloc(0)
      if (line[line.length - 1] === 13) line = line.subarray(0, line.length - 1)
      this._line(line.toString('utf8'), out)
    }
    this._line('', out)
    return out
  }

  _line(line, out) {
    if (!line) {
      if (this.data.length) out.push([this.event, this.data.join('\n')])
      this.event = null
      this.data = []
      return
    }
    if (line.startsWith(':')) return
    const i = line.indexOf(':')
    const name = i < 0 ? line : line.slice(0, i)
    let value = i < 0 ? '' : line.slice(i + 1)
    if (value.startsWith(' ')) value = value.slice(1)
    if (name === 'event') this.event = value
    else if (name === 'data') this.data.push(value)
  }
}

const encodeFrame = (f) => {
  const lines = f.event ? [`event: ${f.event}`] : []
  for (const d of String(f.data == null ? '' : f.data).split('\n')) lines.push(`data: ${d}`)
  return Buffer.from(lines.join('\n') + '\n\n', 'utf8')
}

/** A GovernedCall closed at most once (whichever path gets there first). */
class Closing {
  constructor(call, observe = null) { this.call = call; this.done = false; this.observe = observe }
  close(outcome = 'forwarded', opts = {}) {
    if (this.done) return
    this.done = true
    const closed = this.call.close(outcome, opts)
    if (this.observe) {
      // the loopback relay's usage count: it never changes what the call did
      try { this.observe((closed && closed.records) || []) } catch { /* ignored */ }
    }
  }
}

/** The governed half of a stream: the call's frames in, the client's frames out; closed exactly once. */
class StreamState {
  constructor(closing) { this.closing = closing; this.sse = new SSE(); this.finished = false; this.closed = false }

  frames(chunk) {
    if (this.closed) return Buffer.alloc(0) // nothing reaches the client after the call is closed
    const out = []
    for (const [event, data] of this.sse.feed(chunk)) {
      for (const f of this.closing.call.event(data, event)) out.push(encodeFrame(f))
      if (this.ended) break
    }
    return Buffer.concat(out)
  }

  /** C3 R3 CT13: the call ended the stream with the guard's marker; nothing more is read upstream. */
  get ended() { return Boolean(this.closing.call.ended) }

  finish() {
    if (this.closed) return Buffer.alloc(0)
    const out = []
    for (const [event, data] of this.sse.end()) for (const f of this.closing.call.event(data, event)) out.push(encodeFrame(f))
    this.finished = true
    for (const f of this.closing.call.finish()) out.push(encodeFrame(f))
    return Buffer.concat(out)
  }

  /** Finish an abandoned stream on what was seen (its usage is the partial usage) and close the call. */
  close() {
    if (this.closed) return
    this.closed = true
    const partial = !this.finished
    try {
      if (partial) { this.finished = true; this.closing.call.finish() }
    } finally {
      this.closing.close('forwarded', { partial })
    }
  }
}

const responseHeaders = (up) => {
  const h = new Headers()
  up.headers.forEach((v, k) => { if (!BODY_HEADERS.has(k.toLowerCase())) h.append(k, v) })
  return h
}
const NULL_BODY = new Set([101, 204, 205, 304])

function streamResponse(up, closing, signal) {
  const state = new StreamState(closing)
  const reader = up.body.getReader()
  const stream = new ReadableStream({
    async pull(ctrl) {
      try {
        for (;;) {
          const { done, value } = await reader.read()
          if (done) {
            const out = state.finish()
            if (out.length) ctrl.enqueue(new Uint8Array(out))
            state.close()
            ctrl.close()
            return
          }
          const out = state.frames(value)
          if (state.ended) { // CT13: the stream ends here; the upstream read is cancelled
            if (out.length) ctrl.enqueue(new Uint8Array(out))
            const tail = state.finish()
            if (tail.length) ctrl.enqueue(new Uint8Array(tail))
            state.close()
            ctrl.close()
            reader.cancel().catch(() => {})
            return
          }
          if (out.length) { ctrl.enqueue(new Uint8Array(out)); return }
        }
      } catch (e) {
        state.close()
        ctrl.error(e)
      }
    },
    cancel(reason) {
      state.close()
      return reader.cancel(reason).catch(() => {})
    },
  })
  if (signal && typeof signal.addEventListener === 'function') {
    if (signal.aborted) state.close()
    else signal.addEventListener('abort', () => state.close(), { once: true })
  }
  ABANDONED.register(stream, state)
  return new Response(stream, { status: up.status, statusText: up.statusText, headers: responseHeaders(up) })
}

function wholeResponse(up, content, closing, family, nonRetryable = false) {
  const out = closing.call.reply(up.status, content)
  const ref = out.refuse
  if (ref) {
    const r = shape(new RefusedError(String(ref.code || 'tool_gate_error'), Number(ref.status) || 502, ref.body == null ? null : ref.body, ref.headers, String(ref.component || 'embedded')), family)
    closing.close(r.code)
    return refusalResponse(nonRetryable ? retrySafe(r) : r)
  }
  closing.close()
  const body = NULL_BODY.has(up.status) ? null : (out.body != null ? out.body : content)
  return new Response(body, { status: up.status, statusText: up.statusText, headers: responseHeaders(up) })
}

/** The request the SDK hands to `fetch`, as `{url, method, headers, body, init}`; body null when it is not bytes. */
async function requestOf(input, init) {
  if (typeof input === 'string' || input instanceof URL) {
    const headers = new Headers(init.headers || {})
    const method = String(init.method || 'GET').toUpperCase()
    // a GET / DELETE carries no body: an empty one (a stored Responses call, C3 R4 RA16); other methods without one stay invalid
    const body = init.body == null && (method === 'GET' || method === 'DELETE') ? Buffer.alloc(0) : toBytes(init.body)
    return { url: String(input), method, headers, body, init }
  }
  if (input && typeof input.arrayBuffer === 'function' && typeof input.url === 'string') {
    const req = new Request(input, init)
    return { url: req.url, method: req.method, headers: new Headers(req.headers), body: Buffer.from(await req.arrayBuffer()), init: { ...init, signal: init.signal || req.signal } }
  }
  return { url: String(input), method: 'GET', headers: new Headers(init.headers || {}), body: null, init }
}

/** Known provider auth / token endpoints (credential-profile token fetches, not model calls): [family, method, host
 * domain, path, exact path]. Only over https, only to the provider's own domain (the host or a subdomain of it): the
 * Anthropic SDK builds `{base}/v1/oauth/token` (the path may follow a base path), OpenAI's workload identity posts to
 * `https://auth.openai.com/oauth/token` exactly. These pass through ungoverned; every other path still refuses. */
const AUTH_ENDPOINTS = [['anthropic', 'POST', 'anthropic.com', '/v1/oauth/token', false], ['openai', 'POST', 'auth.openai.com', '/oauth/token', true]]

function authEndpoint(family, method, url) {
  let u
  try { u = new URL(url) } catch { return false }
  if (u.search || u.protocol !== 'https:') return false
  const m = String(method || 'GET').toUpperCase()
  const h = u.hostname.toLowerCase().replace(/\.$/, '')
  return AUTH_ENDPOINTS.some(([f, am, domain, suffix, exact]) => f === family && am === m &&
    (h === domain || h.endsWith('.' + domain)) && (u.pathname === suffix || (!exact && u.pathname.endsWith(suffix))))
}

function governedFetch(rt, family, original, { nonRetryable = false, requireActing = false } = {}) {
  const state = { rt, family, original, requireActing: Boolean(requireActing), nonRetryable: Boolean(nonRetryable), observe: null }
  const fetchGoverned = async function governedFetch(input, init = {}) {
    const isReq = input && typeof input === 'object' && typeof input.url === 'string' && !(input instanceof URL)
    if (authEndpoint(family, (init && init.method) || (isReq ? input.method : 'GET'), isReq ? input.url : String(input))) {
      return original(input, init) // a provider token fetch: not a model call, sent as is
    }
    let req
    let call
    if (state.requireActing && !acting().userToken) {
      // no person in scope here (a callback scheduled outside the scope, or no `actingAs`): refused before the runtime
      // is asked anything; the fallback would be the runtime's own, possibly wider, principal
      const r = shape(rt._refuse(new RefusedError('acting_required', 403)), family)
      return refusalResponse(nonRetryable ? retrySafe(r) : r)
    }
    try {
      req = await requestOf(input, init || {})
      if (req.body === null) throw new RefusedError('invalid_request', 400)
      const u = new URL(req.url)
      const hdrs = []
      req.headers.forEach((v, k) => { if (!SECRET_HEADERS.has(k.toLowerCase())) hdrs.push([k, v]) })
      call = await rt.begin(governedPath(u.pathname, family) + storedQuery(u, family), hdrs, req.body, { target: u.href, adapter: family })
    } catch (e) {
      // never forward on a refusal or an adapter failure
      const r = shape(e instanceof RefusedError ? e : new RefusedError('engine_error', 500), family)
      return refusalResponse(nonRetryable ? retrySafe(r) : r)
    }
    const closing = new Closing(call, state.observe)
    const signal = req.init.signal
    let up
    try {
      if (call.waitMs) await sleep(call.waitMs)
      const headers = new Headers()
      req.headers.forEach((v, k) => { if (!BODY_HEADERS.has(k.toLowerCase()) && !k.toLowerCase().startsWith('x-cc-')) headers.append(k, v) })
      const { duplex, ...rest } = req.init
      void duplex
      up = await original(req.url, { ...rest, method: req.method, headers, body: call.body })
    } catch (e) {
      closing.close('provider_error')
      throw e
    }
    try {
      if (up.status === 200 && /text\/event-stream/i.test(up.headers.get('content-type') || '') && up.body) {
        return streamResponse(up, closing, signal)
      }
      const content = Buffer.from(await up.arrayBuffer())
      return wholeResponse(up, content, closing, family, nonRetryable)
    } catch (e) {
      closing.close('provider_error')
      throw e
    }
  }
  fetchGoverned[GOVERNED] = state
  return fetchGoverned
}

/** The refusal a governed `fetch` answered `response` with (a RefusedError), or undefined. */
function refusalOfResponse(response) {
  return response && response.headers ? REFUSALS.get(response.headers) : undefined
}

/** The runtime governing `client`, or null. */
function governedBy(client) {
  if (familyOf(client) === 'cohere') {
    const h = cohereOptionHolders(client).find((o) => typeof o.fetch === 'function' && o.fetch[GOVERNED])
    return h ? h.fetch[GOVERNED].rt : null
  }
  if (isGenai(client)) {
    const gf = client.apiClient && client.apiClient.clientOptions && client.apiClient.clientOptions.httpOptions
    return gf && typeof gf.fetch === 'function' && gf.fetch[GOVERNED] ? gf.fetch[GOVERNED].rt : null
  }
  if (require('./embedded-bedrock').isBedrockClient(client)) { // governed at `send`
    const gs = client.send && client.send[GOVERNED]
    return gs ? gs.rt : null
  }
  const g = client && typeof client.fetch === 'function' ? client.fetch[GOVERNED] : null
  return g ? g.rt : null
}

/** The SDK raises a RefusedError-and-SDK error for a refusal response; derived clients (`withOptions`) are wrapped. */
function installErrors(client, rt) {
  if (Object.prototype.hasOwnProperty.call(client, ERRORS)) return
  const make = client.makeStatusError
  Object.defineProperty(client, 'makeStatusError', {
    configurable: true, writable: true, enumerable: false,
    value: function makeStatusError(status, error, message, headers) {
      const err = make.call(this, status, error, message, headers)
      const r = headers && typeof headers === 'object' ? REFUSALS.get(headers) : undefined
      return r ? combine(err, r) : err
    },
  })
  if (typeof client.withOptions === 'function') {
    const withOptions = client.withOptions
    Object.defineProperty(client, 'withOptions', {
      configurable: true, writable: true, enumerable: false,
      value: function (...args) {
        const g = this.fetch && this.fetch[GOVERNED]
        return wrap(rt, withOptions.apply(this, args), { requireActing: Boolean(g && g.requireActing), nonRetryable: Boolean(g && g.nonRetryable) })
      },
    })
  }
  Object.defineProperty(client, ERRORS, { value: true })
}

/** The options objects a cohere-ai client sends through: the normalized copy each (sub-)client holds. A
 * `CohereClientV2` keeps the caller's own options object too, which is never touched. Sub-clients made later copy
 * their parent's options, so patching the parents covers them. */
function cohereOptionHolders(client) {
  const out = new Set()
  const seen = new Set()
  const visit = (o, depth) => {
    if (!o || typeof o !== 'object' || seen.has(o) || depth > 3) return
    seen.add(o)
    const wrapper = Object.prototype.hasOwnProperty.call(o, 'clientV2') // CohereClientV2: `_options` is the caller's
    if (!wrapper && o._options && typeof o._options === 'object') out.add(o._options)
    for (const k of Object.keys(o)) {
      const v = o[k]
      if (v && typeof v === 'object' && !Array.isArray(v) && /Client$/.test((v.constructor && v.constructor.name) || '')) visit(v, depth + 1)
    }
  }
  visit(client, 0)
  return [...out]
}

/** A cohere-ai call's promise with a refusal turned into the SDK's status error that is also a RefusedError. */
function cohereTyped(promise) {
  const fix = (e) => {
    const headers = e && e.rawResponse && e.rawResponse.headers
    const r = headers && typeof headers === 'object' ? REFUSALS.get(headers) : undefined
    throw r ? combine(e, r) : e
  }
  const q = promise.then(undefined, fix)
  if (typeof promise.withRawResponse === 'function') q.withRawResponse = () => promise.withRawResponse().then(undefined, fix)
  return q
}

/** Govern a cohere-ai `CohereClientV2` / `CohereClient` (P3): its `fetch` option is the governed fetch, on every
 * client it holds. `chat`, `chatStream` and every other method raise the SDK's status error, also a RefusedError, for
 * a call the runtime refused. Every Cohere path but `/v2/chat` is refused `unsupported_path`. */
function wrapCohere(rt, client, { requireActing, nonRetryable }) {
  const holders = cohereOptionHolders(client)
  if (!holders.length) throw new TypeError('the embedded runtime found no cohere-ai options to govern on this client')
  const urls = rt._heldProxyUrls()
  let base = ''
  try { base = String(client.options && client.options.baseUrl || holders[0].baseUrl || 'https://api.cohere.com') } catch { base = 'https://api.cohere.com' }
  if (urls && typeof base === 'string' && behindProxy(base, urls)) throw shape(new RefusedError('embedded_behind_proxy', 400), 'cohere')
  for (const h of holders) {
    const current = typeof h.fetch === 'function' ? h.fetch[GOVERNED] : null
    if (current && current.rt !== rt) throw new Error('this client is already governed by another embedded runtime')
    if (current) { current.requireActing = current.requireActing || Boolean(requireActing); continue }
    const original = typeof h.fetch === 'function' ? h.fetch : globalThis.fetch.bind(globalThis)
    h.fetch = governedFetch(rt, 'cohere', original, { requireActing, nonRetryable: nonRetryable !== false })
    // a custom `fetcher` replaces the SDK's whole transport: the governed fetch would never be asked
    if (typeof h.fetcher === 'function') throw new TypeError('a cohere-ai client with a custom fetcher cannot be governed')
  }
  if (!Object.prototype.hasOwnProperty.call(client, ERRORS)) {
    for (const k of Object.keys(client)) {
      const fn = client[k]
      if (typeof fn !== 'function' || k === 'fetch') continue
      Object.defineProperty(client, k, {
        configurable: true, writable: true, enumerable: true,
        value: function (...args) {
          const out = fn.apply(this, args)
          return out && typeof out.then === 'function' ? cohereTyped(out) : out
        },
      })
    }
    // the passthrough `fetch` of the client is governed through the options it sends with
    Object.defineProperty(client, ERRORS, { value: true })
  }
  return client
}

/** `client` is an `@google/genai` `GoogleGenAI`. */
function isGenai(client) {
  if (!client || typeof client !== 'object') return false
  for (let p = Object.getPrototypeOf(client); p && p !== Object.prototype; p = Object.getPrototypeOf(p)) {
    if (p.constructor && p.constructor.name === 'GoogleGenAI') return true
  }
  return false
}

const GENAI_REFUSAL = new AsyncLocalStorage()

/** Govern an `@google/genai` `GoogleGenAI` (Gemini API or Vertex AI; `models.generateContent`,
 * `models.generateContentStream`) with `rt` (P1): the SDK's own `httpOptions.fetch` is the governed one, so the SDK
 * still builds, retries and parses; a refusal is the Gemini-shaped refusal `Response` the SDK raises its `ApiError`
 * from, which is also a refusal (`code`, `body`). A websocket (`live.connect`) and file transfers do not go through
 * `fetch`: they are refused `unsupported_path`; every other operation is refused by the core. */
function wrapGenai(rt, client, { requireActing = false } = {}) {
  const api = client.apiClient
  const opts = api && api.clientOptions && api.clientOptions.httpOptions
  if (!api || !opts || typeof api.request !== 'function' || typeof api.requestStream !== 'function') {
    throw new TypeError('the embedded runtime cannot govern this @google/genai client')
  }
  const urls = rt._heldProxyUrls()
  if (urls && opts.baseUrl && behindProxy(String(opts.baseUrl), urls)) throw shape(new RefusedError('embedded_behind_proxy', 400), 'gemini')
  const current = opts.fetch && opts.fetch[GOVERNED]
  if (current && current.rt !== rt) throw new Error('this client is already governed by another embedded runtime')
  if (current) {
    current.requireActing = current.requireActing || Boolean(requireActing)
    return client
  }
  const inner = governedFetch(rt, 'gemini', opts.fetch || ((...args) => globalThis.fetch(...args)), { requireActing, nonRetryable: true })
  const tracked = async function governedGenaiFetch(input, init) {
    const res = await inner(input, init)
    const r = refusalOfResponse(res)
    const st = GENAI_REFUSAL.getStore()
    if (r && st) st.refusal = r
    return res
  }
  tracked[GOVERNED] = inner[GOVERNED]
  opts.fetch = tracked
  for (const name of ['request', 'requestStream']) {
    const orig = api[name]
    api[name] = function (...args) {
      const st = { refusal: null }
      return GENAI_REFUSAL.run(st, async () => {
        try {
          return await orig.apply(this, args)
        } catch (e) {
          if (st.refusal && e && typeof e === 'object') combine(e, st.refusal)
          throw e
        }
      })
    }
  }
  const refuse = () => { throw shape(rt._refuse(new RefusedError('unsupported_path', 400)), 'gemini') }
  for (const [obj, names] of [[client.live, ['connect']], [client.files, ['upload', 'download']]]) {
    for (const n of names) if (obj && typeof obj[n] === 'function') obj[n] = refuse
  }
  return client
}

/** Govern `client` (`@anthropic-ai/sdk` Anthropic, `openai` OpenAI, `cohere-ai` CohereClientV2, `@aws-sdk/client-bedrock-runtime`
 * BedrockRuntimeClient, `@google/genai` GoogleGenAI) with `rt`; the same object comes back. */
function wrap(rt, client, { requireActing = false, nonRetryable = false } = {}) {
  const bedrock = require('./embedded-bedrock')
  if (bedrock.isBedrockClient(client)) return bedrock.wrap(rt, client, { requireActing }, { RefusedError, shape, combine, acting })
  if (isGenai(client)) return wrapGenai(rt, client, { requireActing })
  const family = familyOf(client)
  if (family === 'cohere') return wrapCohere(rt, client, { requireActing, nonRetryable })
  if (!family || typeof client.fetch !== 'function' || typeof client.makeStatusError !== 'function') {
    throw new TypeError(`the embedded runtime governs @anthropic-ai/sdk, openai, cohere-ai, @aws-sdk/client-bedrock-runtime and @google/genai clients only, not ${client && client.constructor ? client.constructor.name : typeof client}`)
  }
  const urls = rt._heldProxyUrls()
  if (urls && behindProxy(String(client.baseURL), urls)) throw shape(new RefusedError('embedded_behind_proxy', 400), family)
  const current = client.fetch[GOVERNED]
  if (current && current.rt !== rt) throw new Error('this client is already governed by another embedded runtime')
  if (!current) client.fetch = governedFetch(rt, family, client.fetch, { requireActing, nonRetryable })
  else current.requireActing = current.requireActing || Boolean(requireActing) // may be gained, never lost
  installErrors(client, rt)
  return client
}

module.exports = {
  Runtime, RefusedError, GovernedCall, ControlClient, ControlError, TokenCredential, ServicePrincipalCredential, WorkloadCredential,
  wrap, governedBy, refusalOfResponse, behindProxy, okId, conversationValid, checkUrl, credentialFromEnv, asCredential, loginToken, runtimeConfig, tokenId,
  fetchTransport, fetchTransportWith, authEndpoint, AUTH_ENDPOINTS, internals,
  // the decisions (context-compiler/embedded-core): the bundle runtime is CoreRuntime here
  loadEmbedded: core.loadEmbedded, Embedded: core.Embedded, CoreRuntime: core.Runtime, Call: core.Call,
  EmbeddedUnavailable: core.EmbeddedUnavailable, RUNTIME_CONTRACT: core.RUNTIME_CONTRACT, EMBED_CONTRACT: core.EMBED_CONTRACT,
  UNSUPPORTED_CORE: core.UNSUPPORTED_CORE, RUNTIME_OPS: core.RUNTIME_OPS, EMBED_OPS: core.EMBED_OPS,
}
