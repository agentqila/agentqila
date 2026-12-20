'use strict'
/**
 * The embedded runtime's AWS Bedrock Converse adapter for Node (C3 provider adapters P2): an
 * `@aws-sdk/client-bedrock-runtime` client (`BedrockRuntimeClient` or `BedrockRuntime`) governed in place by
 * `Runtime.wrap(client)`. The Node twin of python/context_compiler/embedded_bedrock.py.
 *
 * Why the SDK method level: Bedrock requests are SigV4 signed, so the request bytes cannot be changed on the wire and the
 * model id lives in the URL. The adapter sits on the client's `send()`, before the SDK serialises, signs or retries
 * anything:
 *
 *   command.input -> the Converse JSON body -> rt.begin (pre -> compression -> admit; RefusedError before any request) ->
 *   the original send with a command of the admitted input (signed as usual) ->
 *   whole reply: call.reply | stream: call.event per event, call.finish at the end -> call.close (records queued)
 *
 * - `ConverseCommand` and `ConverseStreamCommand` are governed. Every other command (`InvokeModelCommand`,
 *   `InvokeModelWithResponseStreamCommand`, `ApplyGuardrailCommand`, ...) is refused `unsupported_path` (400) before any
 *   request: the proxy refuses the same routes.
 * - A refusal never reaches Bedrock: `send` rejects with the SDK's own exception class (`ValidationException` for a 400,
 *   `AccessDeniedException` for a 403, `ThrottlingException` for a 429, `InternalServerException` for a 5xx) which is
 *   also `instanceof RefusedError`. It rejects above the SDK's retry middleware, so it is never retried.
 * - A streamed reply's `output.stream` is an async iterable of the SDK's event objects (`{contentBlockDelta: {...}}`);
 *   every admitted call is closed exactly once: at the end of the stream, when the consumer stops early (`return()`; the
 *   usage is then the partial usage), when the stream throws, or when the provider call fails. A stream nobody iterates
 *   or closes keeps its call open until the runtime closes (iterate it, or call `stream[Symbol.asyncIterator]().return()`).
 * - Blob members (`image.source.bytes`, `redactedContent`) cross the core as base64, as on the wire, and come back as
 *   `Uint8Array`.
 * - A call whose endpoint is one of the install's proxy URLs is refused `embedded_behind_proxy` per call (the endpoint is
 *   resolved asynchronously by the SDK, so `wrap` itself cannot check it).
 * - `requireActing`: a call with no user token in scope is refused `acting_required` (403).
 * - Nothing here decides: the decisions are the core's.
 */
const SERVICE_CLIENTS = new Set(['BedrockRuntimeClient', 'BedrockRuntime'])
const GOVERNED_COMMANDS = { ConverseCommand: 'converse', ConverseStreamCommand: 'converse-stream' }
const BLOB_KEYS = new Set(['bytes', 'redactedContent'])
const GOVERNED = Symbol.for('context-compiler.embedded.governed')
const AWS_CODE = (status) => (status === 403 ? 'AccessDeniedException' : status === 429 ? 'ThrottlingException' : status >= 500 ? 'InternalServerException' : 'ValidationException')

function isBedrockClient(client) {
  if (!client || typeof client !== 'object' || typeof client.send !== 'function' || !client.config) return false
  for (let p = Object.getPrototypeOf(client); p && p !== Object.prototype; p = Object.getPrototypeOf(p)) {
    if (p.constructor && SERVICE_CLIENTS.has(p.constructor.name)) return true
  }
  return false
}

// ---- JSON <-> command input (blobs as base64, as the SDK writes them) ----

function dumps(o) {
  return JSON.stringify(o, function (k, v) {
    const raw = this[k]
    return raw instanceof Uint8Array ? Buffer.from(raw).toString('base64') : v
  })
}

function unblob(o) {
  if (Array.isArray(o)) return o.map(unblob)
  if (o && typeof o === 'object') {
    const out = {}
    for (const [k, v] of Object.entries(o)) out[k] = BLOB_KEYS.has(k) && typeof v === 'string' ? new Uint8Array(Buffer.from(v, 'base64')) : unblob(v)
    return out
  }
  return o
}

function messageOf(r) {
  const e = r.body && r.body.error
  return String((e && e.message) || `AgentQila refused this call (${r.code}).`)
}

/** Install the adapter on `client.send` (once). `deps`: the runtime's own pieces (`RefusedError`, `shape`, `combine`,
 * `acting`), so this file never loads embedded.js. */
function wrap(rt, client, { requireActing = false } = {}, deps) {
  const { RefusedError, shape, combine, acting } = deps
  const current = client.send[GOVERNED]
  if (current) {
    if (current.rt !== rt) throw new Error('this client is already governed by another embedded runtime')
    current.requireActing = current.requireActing || Boolean(requireActing) // may be gained, never lost
    return client
  }
  const original = client.send.bind(client)
  const state = { rt, requireActing: Boolean(requireActing) }

  /** The error the SDK would raise for an AWS error, also a RefusedError carrying the runtime's code / status / body. */
  const failure = (r) => {
    shape(r, 'openai')
    const name = AWS_CODE(r.status)
    let err
    try {
      const sdk = require('@aws-sdk/client-bedrock-runtime')
      err = new sdk[name]({ message: messageOf(r), $metadata: { httpStatusCode: r.status, attempts: 1, totalRetryDelay: 0 } })
    } catch {
      err = new Error(messageOf(r))
      err.name = name
      err.$fault = r.status >= 500 ? 'server' : 'client'
      err.$metadata = { httpStatusCode: r.status, attempts: 1, totalRetryDelay: 0 }
    }
    err.status = r.status
    err.headers = r.headers
    return combine(err, r)
  }

  const endpoint = async () => {
    try {
      const e = typeof client.config.endpoint === 'function' ? await client.config.endpoint() : null
      if (e && e.hostname) return `${e.protocol || 'https:'}//${e.hostname}${e.port ? `:${e.port}` : ''}${(e.path || '').replace(/\/$/, '')}`
    } catch { /* fall back to the region */ }
    const region = typeof client.config.region === 'function' ? await client.config.region() : client.config.region
    return `https://bedrock-runtime.${region}.amazonaws.com`
  }

  const routeOf = (name, input) => {
    const id = encodeURIComponent(String(input.modelId == null ? '' : input.modelId))
    if (GOVERNED_COMMANDS[name]) return `/model/${id}/${GOVERNED_COMMANDS[name]}`
    if (name === 'InvokeModelCommand') return `/model/${id}/invoke`
    if (name === 'InvokeModelWithResponseStreamCommand') return `/model/${id}/invoke-with-response-stream`
    if (name === 'ApplyGuardrailCommand') return `/guardrail/${encodeURIComponent(String(input.guardrailIdentifier || ''))}/version/${encodeURIComponent(String(input.guardrailVersion || ''))}/apply`
    return `/${name.replace(/Command$/, '').replace(/(?<!^)([A-Z])/g, '-$1').toLowerCase()}`
  }

  const begin = async (name, input) => {
    try {
      if (state.requireActing && !acting().userToken) throw rt._refuse(new RefusedError('acting_required', 403))
      const path = routeOf(name, input)
      const body = GOVERNED_COMMANDS[name] ? dumps(Object.fromEntries(Object.entries(input).filter(([k]) => k !== 'modelId'))) : '{}'
      return await rt.begin(path, [['content-type', 'application/json']], body, { target: (await endpoint()) + path, adapter: 'bedrock' })
    } catch (e) {
      throw failure(e instanceof RefusedError ? e : new RefusedError('engine_error', 500))
    }
  }

  const governedSend = async function send(command, options) {
    const name = command && command.constructor && command.constructor.name
    const input = (command && command.input) || {}
    if (!GOVERNED_COMMANDS[name]) {
      await begin(String(name || 'Unknown'), input) // the core's own refusal for the route (`unsupported_path`)
      throw failure(new RefusedError('unsupported_path', 400))
    }
    const call = await begin(name, input)
    let closed = false
    const close = (outcome = 'forwarded', opts = {}) => { if (!closed) { closed = true; call.close(outcome, opts) } }
    let result
    try {
      if (call.waitMs) await new Promise((r) => setTimeout(r, call.waitMs))
      const admitted = unblob(JSON.parse(Buffer.from(call.body).toString('utf8')))
      result = await original(new command.constructor({ modelId: input.modelId, ...admitted }), options)
    } catch (e) {
      close('provider_error')
      throw e
    }
    if (name === 'ConverseStreamCommand') {
      if (!result || !result.stream) { close('provider_error'); return result }
      return { ...result, stream: new GovernedEvents(call, result.stream, close) }
    }
    try {
      const { $metadata, ...payload } = result
      const out = call.reply(200, dumps(payload))
      if (out.refuse) {
        const ref = out.refuse
        const r = shape(new RefusedError(String(ref.code || 'tool_gate_error'), Number(ref.status) || 502, ref.body, ref.headers, String(ref.component || 'embedded')), 'openai')
        close(r.code)
        throw failure(r)
      }
      close()
      if (out.body == null) return result
      return { ...unblob(JSON.parse(Buffer.from(out.body).toString('utf8'))), $metadata }
    } catch (e) {
      close('provider_error')
      throw e
    }
  }
  governedSend[GOVERNED] = state
  client.send = governedSend
  return client
}

/** The reply stream of `ConverseStreamCommand`: the SDK's event objects, the core's frames in between. */
class GovernedEvents {
  constructor(call, upstream, close) {
    this.call = call
    this.up = upstream[Symbol.asyncIterator]()
    this.close = close
    this.pending = []
    this.finished = false
    this.done = false
  }

  [Symbol.asyncIterator]() { return this }

  frames(list) {
    for (const f of list) {
      try { this.pending.push(unblob(JSON.parse(f.data))) } catch { /* a frame that is not JSON is dropped */ }
    }
  }

  async next() {
    for (;;) {
      if (this.pending.length) return { value: this.pending.shift(), done: false }
      if (this.done) return { value: undefined, done: true }
      if (this.finished) { this.end(false); return { value: undefined, done: true } }
      let step
      try {
        step = this.call.ended ? { done: true } : await this.up.next()
      } catch (e) {
        this.end(true, 'provider_error')
        throw e
      }
      if (step.done) {
        this.finished = true
        this.frames(this.call.finish())
        continue
      }
      const ev = step.value
      const keys = ev && typeof ev === 'object' ? Object.keys(ev).filter((k) => k !== '$unknown') : []
      if (keys.length !== 1) { this.pending.push(ev); continue }
      this.frames(this.call.event(dumps({ [keys[0]]: ev[keys[0]] }), keys[0]))
    }
  }

  end(partial, outcome = 'forwarded') {
    if (this.done) return
    this.done = true
    try {
      if (partial && !this.finished) { this.finished = true; this.call.finish() }
    } finally {
      this.close(outcome, { partial })
      if (typeof this.up.return === 'function') Promise.resolve(this.up.return()).catch(() => {})
    }
  }

  async return() { this.end(!this.finished); return { value: undefined, done: true } }

  async throw(e) { this.end(!this.finished, 'provider_error'); throw e }
}

module.exports = { wrap, isBedrockClient, GovernedEvents, dumps, unblob }
