'use strict'
// The provider for the Node embedded client tests: a `fetch` function (handed to the SDKs' `fetch` option, no
// network) that replays the proxy goldens' provider replies (crates/cc-embed/tests/runtime). The counterpart of the
// Provider in python/tests/test_embedded_clients.py.
//
//   const prov = new FakeProvider()
//   prov.reply = golden('c01').provider_reply      // {status, body}; a list body is an SSE stream, one frame per chunk
//   new Anthropic({ apiKey: 'k', baseURL, fetch: prov.fetch })
const fs = require('node:fs')
const path = require('node:path')
const { GOLDENS } = require('./fake-control-plane')

const golden = (id) => JSON.parse(fs.readFileSync(path.join(GOLDENS, `${id}.json`), 'utf8'))

/** SSE bytes of golden frames ({event, data}; a string data is sent as is). */
function sseFrames(frames) {
  return frames.map((f) => {
    const data = typeof f.data === 'string' ? f.data : JSON.stringify(f.data)
    return (f.event ? `event: ${f.event}\n` : '') + `data: ${data}\n\n`
  })
}

/** Golden-shaped frames of SSE text: [{event, data}] with JSON data parsed (`[DONE]` kept). */
function parseSse(text) {
  const frames = []
  for (const block of text.replace(/\r\n/g, '\n').split('\n\n')) {
    if (!block.trim()) continue
    let event = null
    const data = []
    for (const line of block.split('\n')) {
      if (line.startsWith('event:')) event = line.slice(6).trim()
      else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''))
    }
    const d = data.join('\n')
    frames.push({ event, data: d === '[DONE]' ? d : JSON.parse(d) })
  }
  return frames
}

/** OpenAI Responses usage of normalised counts ({input, cache_read, output, reasoning}): `input_tokens` includes the
 * cached part, `output_tokens` the reasoning tokens (the twin of fake_gateways.responses_usage). */
function responsesUsage(u) {
  const cached = u.cache_read || 0
  const input = (u.input || 0) + cached
  const output = u.output || 0
  return {
    input_tokens: input, input_tokens_details: { cached_tokens: cached }, output_tokens: output,
    output_tokens_details: { reasoning_tokens: Math.min(u.reasoning || 0, output) }, total_tokens: input + output,
  }
}

const TERMINAL = ['response.completed', 'response.incomplete', 'response.failed']
let seq = 0
const rid = (p) => `${p}_${(++seq).toString(16).padStart(12, '0')}`

/** A completed Response object (one output_text message) with `usage`. */
function responseObject({ model = 'gpt-4o', usage, text = 'ok, done' } = {}) {
  return {
    id: rid('resp'), object: 'response', created_at: 1_791_779_400, status: 'completed', model, error: null,
    incomplete_details: null, previous_response_id: null, store: true, metadata: {},
    output: [{ type: 'message', id: rid('msg'), status: 'completed', role: 'assistant',
      content: [{ type: 'output_text', text, annotations: [], logprobs: [] }] }],
    usage,
  }
}

/** The SSE frames ({event, data}) of a Response stream with the real event names, `sequence_number` on every event,
 * `obfuscation` on the deltas and the usage on the terminal event(s) (`terminal`: the names sent, in order; `[]`
 * ends the stream without one; `terminalUsage: false` sends `usage: null`). */
function responsesFrames(resp, { terminal = ['response.completed'], terminalUsage = true } = {}) {
  let n = 0
  const frames = []
  const add = (event, data) => frames.push({ event, data: { type: event, sequence_number: n++, ...data } })
  const pending = { ...resp, status: 'in_progress', output: [], usage: null }
  const item = resp.output[0]
  const part = item.content[0]
  add('response.created', { response: pending })
  add('response.in_progress', { response: pending })
  add('response.output_item.added', { output_index: 0, item: { ...item, status: 'in_progress', content: [] } })
  add('response.content_part.added', { item_id: item.id, output_index: 0, content_index: 0, part: { ...part, text: '' } })
  const cut = Math.ceil(part.text.length / 2)
  for (const delta of [part.text.slice(0, cut), part.text.slice(cut)]) {
    add('response.output_text.delta', { item_id: item.id, output_index: 0, content_index: 0, delta, logprobs: [], obfuscation: 'a1b2' })
  }
  add('response.output_text.done', { item_id: item.id, output_index: 0, content_index: 0, text: part.text, logprobs: [] })
  add('response.content_part.done', { item_id: item.id, output_index: 0, content_index: 0, part })
  add('response.output_item.done', { output_index: 0, item })
  for (const name of terminal) {
    if (!TERMINAL.includes(name)) throw new Error(`not a terminal event: ${name}`)
    const status = name.split('.')[1]
    const r = { ...resp, status, usage: terminalUsage ? resp.usage : null }
    if (status === 'incomplete') r.incomplete_details = { reason: 'max_output_tokens' }
    if (status === 'failed') r.error = { code: 'server_error', message: 'The model failed to generate a response.' }
    add(name, { response: r })
  }
  return frames
}

class FakeProvider {
  constructor() {
    this.reply = { status: 200, body: {} }
    // The Responses API (C3 R4): when set ({usage, model?, terminal?, terminalUsage?}), POST /v1/responses answers a
    // Response with that usage (SSE when the request streams) and GET /v1/responses/{id} the stored one.
    this.responses = null
    this.stored = new Map()
    this.requests = []
    this.fail = null // an error thrown by fetch (a connection failure)
    this.gate = null // a promise awaited before answering
    this.arrived = 0
    this.pulled = 0 // SSE chunks the client side has pulled
    this.fetch = (url, init = {}) => this.handle(url, init)
  }

  async handle(url, init) {
    this.arrived += 1
    const u = new URL(String(url))
    const headers = {}
    new Headers(init.headers || {}).forEach((v, k) => { headers[k] = v })
    const raw = init.body == null ? '' : Buffer.from(init.body).toString('utf8')
    this.requests.push({ path: u.pathname, headers, body: raw ? JSON.parse(raw) : null })
    if (this.gate) {
      const signal = init.signal
      await Promise.race([this.gate, new Promise((resolve, reject) => {
        if (signal) signal.addEventListener('abort', () => reject(signal.reason || new Error('aborted')), { once: true })
      })])
    }
    if (this.fail) throw this.fail
    const answer = this.responsesReply(String(init.method || 'GET').toUpperCase(), u.pathname, raw)
    const { status, body } = answer || this.reply
    if (Array.isArray(body)) {
      const chunks = sseFrames(body).map((s) => new TextEncoder().encode(s))
      let i = 0
      const stream = new ReadableStream({
        pull: (ctrl) => {
          this.pulled += 1
          if (i < chunks.length) ctrl.enqueue(chunks[i++])
          else ctrl.close()
        },
      })
      return new Response(stream, { status, headers: { 'content-type': 'text/event-stream' } })
    }
    return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json', 'request-id': 'req_fake' } })
  }
}

FakeProvider.prototype.responsesReply = function responsesReply(method, pathname, raw) {
  if (!this.responses) return null
  const get = /\/v1\/responses\/([^/]+)$/.exec(pathname)
  if (method === 'GET' && get) {
    const r = this.stored.get(get[1])
    return r ? { status: 200, body: r } : { status: 404, body: { error: { message: 'No response found', type: 'invalid_request_error' } } }
  }
  if (method !== 'POST' || !/\/v1\/responses$/.test(pathname)) return null
  const req = raw ? JSON.parse(raw) : {}
  const opts = this.responses
  const resp = responseObject({ model: req.model || opts.model, usage: responsesUsage(opts.usage || {}) })
  this.stored.set(resp.id, resp)
  return { status: 200, body: req.stream ? responsesFrames(resp, opts) : resp }
}

module.exports = { FakeProvider, golden, parseSse, sseFrames, responsesUsage, responseObject, responsesFrames }
