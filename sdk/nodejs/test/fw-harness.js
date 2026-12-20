'use strict'
// The fake-provider scenario harness for the Node framework middleware tests (C3 R5, FM29; plan 2026-10-24 Task 3):
// the counterpart of python/tests/fw_harness.py, reading the same scenario scripts
// (python/tests/data/fw_scenarios.json). One `World` is one fake control plane, one embedded runtime and one scripted
// provider behind an injected `fetch`:
//
//   const { World, SCENARIOS } = require('./fw-harness')
//   const sc = SCENARIOS.tool_allowed
//   const w = new World(sc)                        // control plane + runtime (an app service principal) + provider
//   const client = w.anthropic({ requireActing: true })   // a real @anthropic-ai/sdk client, fetch = the provider, wrapped
//   // ... or hand w.fetch (ungoverned) / w.rt.fetch('anthropic', { fetch: w.fetch }) to the framework under test, with
//   //     w.toolImpl(key) as each tool's body, and run sc.prompt inside w.binding(sc).scope(...) ...
//   assert.deepEqual(await w.check(sc, { executed: w.executed, error }), [])   // every expectation of the scenario
//   await w.close()
//
// The world: tools `search_docs` granted, `delete_repo` withheld (`no_grant`), `mcp__files__read` granted by its
// server `files`; `w.person` (principal `ana`, chain [ana, fin]); `w.appSp` (the app's service principal, `fin`), the
// runtime's credential unless `{ credential: 'token' }` (then `w.appToken`). CC_VAULT_KEY and the golden moderation
// lexicon are the R3 goldens' (conversation ids are stable; `cc-golden-floor-marker` is blocked).
//
// The provider (`w.provider`, a ScriptedProvider; `w.fetch` is its fetch) answers each request with the next scripted
// reply (`push` adds more; when the script runs out it answers `{text: 'Done.'}` and counts `extra`), rendered for the
// request's family (path) and shape (the body's `stream` flag: JSON or SSE). It records every request and matches it to
// the runtime call that admitted those exact bytes: `w.ungoverned()` lists the provider requests no `begin` admitted.
//
// Faults: `await w.applySetup(sc)`, `await w.revoke(...keys)` (grants withdrawn, epoch moved, bundles refetched when it
// resolves), `await w.bumpEpoch()`. Observations: `w.records({kind, direction, person})` (every record produced,
// uploaded or not), `w.executeRecords()`, `w.decisions()`, `await w.flush()`, `w.uploaded()`, `w.sentBytes()`,
// `await w.markerHits()`. `runReference(w, sc, family)` plays a scenario through a minimal agent loop on a plain
// wrapped SDK client and the shared glue (the baseline for G2 / G6).
const fs = require('node:fs')
const path = require('node:path')
const zlib = require('node:zlib')
const crypto = require('node:crypto')
const Anthropic = require('@anthropic-ai/sdk')
const OpenAI = require('openai')
const { FakeControlPlane, GOLDENS } = require('./fake-control-plane')
const { Runtime, RefusedError } = require('../embedded')
const fw = require('../embedded-frameworks')

const WORLD_FILE = JSON.parse(fs.readFileSync(path.join(GOLDENS, 'world.json'), 'utf8'))
const ENV = { CC_VAULT_KEY: WORLD_FILE.config.vault_key, CC_MODERATION_LEXICON: path.join(GOLDENS, WORLD_FILE.config.lexicon) }
const DATA = JSON.parse(fs.readFileSync(path.join(__dirname, '..', '..', '..', 'python', 'tests', 'data', 'fw_scenarios.json'), 'utf8'))
/** name -> scenario */
const SCENARIOS = Object.fromEntries(DATA.scenarios.map((s) => [s.name, s]))
const TOOLS = DATA.tools
const MARKERS = DATA.markers
const WORKSPACE = 'ws_fin'
const ANTH_URL = 'https://api.anthropic.test'
const OPENAI_URL = 'https://api.openai.test/v1'
const ANTH_MODEL = 'claude-haiku-4-5'
const OPENAI_MODEL = 'gpt-4o'
const SP_ID = 'app'
const SP_SECRET = 'app-secret-value'
const DEFAULT_REPLY = { text: 'Done.' }

/** The bundle's key for a tool or server name (cc-embed `tool_digest`). */
const toolDigest = (ws, name) => crypto.createHash('sha256').update(Buffer.concat([Buffer.from('cc-embed/tool/v1\0'), Buffer.from(ws), Buffer.from('\0'), Buffer.from(name)])).digest('hex').slice(0, 32)

/** The bundle `tools` section: search_docs granted, delete_repo withheld, server files granted; `withheld` revoked. */
function bundleTools(withheld = []) {
  const no = () => ({ reason: 'no_grant', chain_failed: 0 })
  const exact = { [toolDigest(WORKSPACE, 'search_docs')]: { allowed: true, reason: 'grant' }, [toolDigest(WORKSPACE, 'delete_repo')]: no() }
  const servers = { [toolDigest(WORKSPACE, 'files')]: { allowed: true, reason: 'grant' } }
  for (const key of withheld) {
    if (key.startsWith('mcp__')) servers[toolDigest(WORKSPACE, key.split('__')[1])] = no()
    exact[toolDigest(WORKSPACE, key)] = no()
  }
  return { in_force: true, policy: 'allow', exact, servers, whole: {} }
}

/** The SDK `tools` list for the scenario's tool keys in `family`'s shape. */
function toolSpecs(names, family) {
  return names.map((key) => {
    const t = TOOLS[key]
    return family === 'anthropic'
      ? { name: t.key, description: t.description, input_schema: t.parameters }
      : { type: 'function', function: { name: t.key, description: t.description, parameters: t.parameters } }
  })
}

// ---- reply rendering ----

const usageOf = (reply) => [Number((reply.usage || {}).input ?? 40), Number((reply.usage || {}).output ?? 12)]
const pad = (n) => String(n).padStart(4, '0')

function anthropicMessage(reply, n, model = ANTH_MODEL) {
  const content = []
  if (reply.text) content.push({ type: 'text', text: reply.text })
  for (const c of reply.tool_calls || []) content.push({ type: 'tool_use', id: c.id, name: c.name, input: c.args || {} })
  const [i, o] = usageOf(reply)
  return {
    id: `msg_fw_${pad(n)}`, type: 'message', role: 'assistant', model, content,
    stop_reason: (reply.tool_calls || []).length ? 'tool_use' : 'end_turn', stop_sequence: null, usage: { input_tokens: i, output_tokens: o },
  }
}

function anthropicFrames(reply, n, model = ANTH_MODEL) {
  const msg = anthropicMessage(reply, n, model)
  const [i, o] = usageOf(reply)
  const frames = [{ event: 'message_start', data: { type: 'message_start', message: { ...msg, content: [], stop_reason: null, usage: { input_tokens: i, output_tokens: 1 } } } }]
  msg.content.forEach((block, index) => {
    const [first, delta] = block.type === 'text'
      ? [{ type: 'text', text: '' }, { type: 'text_delta', text: block.text }]
      : [{ type: 'tool_use', id: block.id, name: block.name, input: {} }, { type: 'input_json_delta', partial_json: JSON.stringify(block.input) }]
    frames.push({ event: 'content_block_start', data: { type: 'content_block_start', index, content_block: first } })
    frames.push({ event: 'content_block_delta', data: { type: 'content_block_delta', index, delta } })
    frames.push({ event: 'content_block_stop', data: { type: 'content_block_stop', index } })
  })
  frames.push({ event: 'message_delta', data: { type: 'message_delta', delta: { stop_reason: msg.stop_reason, stop_sequence: null }, usage: { output_tokens: o } } })
  frames.push({ event: 'message_stop', data: { type: 'message_stop' } })
  return frames
}

function openaiCompletion(reply, n, model = OPENAI_MODEL) {
  const [i, o] = usageOf(reply)
  const calls = reply.tool_calls || []
  const message = { role: 'assistant', content: reply.text || null }
  if (calls.length) message.tool_calls = calls.map((c) => ({ id: c.id, type: 'function', function: { name: c.name, arguments: JSON.stringify(c.args || {}) } }))
  return {
    id: `chatcmpl-fw${pad(n)}`, object: 'chat.completion', created: 1767225600, model,
    choices: [{ index: 0, message, finish_reason: calls.length ? 'tool_calls' : 'stop' }],
    usage: { prompt_tokens: i, completion_tokens: o, total_tokens: i + o },
  }
}

function openaiFrames(reply, n, includeUsage, model = OPENAI_MODEL) {
  const [i, o] = usageOf(reply)
  const base = { id: `chatcmpl-fw${pad(n)}`, object: 'chat.completion.chunk', created: 1767225600, model }
  const chunk = (delta, finish = null) => ({ data: { ...base, choices: [{ index: 0, delta, finish_reason: finish }] } })
  const frames = [chunk({ role: 'assistant', content: '' })]
  if (reply.text) frames.push(chunk({ content: reply.text }))
  const calls = reply.tool_calls || []
  calls.forEach((c, j) => {
    frames.push(chunk({ tool_calls: [{ index: j, id: c.id, type: 'function', function: { name: c.name, arguments: '' } }] }))
    frames.push(chunk({ tool_calls: [{ index: j, function: { arguments: JSON.stringify(c.args || {}) } }] }))
  })
  frames.push(chunk({}, calls.length ? 'tool_calls' : 'stop'))
  if (includeUsage) frames.push({ data: { ...base, choices: [], usage: { prompt_tokens: i, completion_tokens: o, total_tokens: i + o } } })
  frames.push({ data: '[DONE]' })
  return frames
}

/** SSE text chunks, one per frame. */
const sseChunks = (frames) => frames.map((f) => (f.event ? `event: ${f.event}\n` : '') + `data: ${typeof f.data === 'string' ? f.data : JSON.stringify(f.data)}\n\n`)

// ---- the provider ----

async function bodyBytes(input, init) {
  const b = init && init.body != null ? init.body : (input && typeof input === 'object' && typeof input.arrayBuffer === 'function' && !(input instanceof URL) ? await input.clone().arrayBuffer() : null)
  if (b == null) return Buffer.alloc(0)
  if (typeof b === 'string') return Buffer.from(b)
  if (b instanceof ArrayBuffer) return Buffer.from(b)
  if (ArrayBuffer.isView(b)) return Buffer.from(b.buffer, b.byteOffset, b.byteLength)
  return Buffer.from(await new Response(b).arrayBuffer())
}

/** The provider: a `fetch` answering each request with the next scripted reply (one SSE frame per chunk). */
class ScriptedProvider {
  constructor(replies = [], match = null) {
    this.script = [...replies]
    this.requests = [] // {family, path, headers, body, raw, stream, requestId, reply}
    this.extra = 0
    this.status = 200
    this._match = match || (() => null)
    this.fetch = (input, init = {}) => this.handle(input, init)
  }

  push(...replies) { this.script.push(...replies) }

  async handle(input, init) {
    const url = new URL(typeof input === 'string' || input instanceof URL ? String(input) : input.url)
    const raw = await bodyBytes(input, init)
    let body = null
    try { body = raw.length ? JSON.parse(raw.toString('utf8')) : null } catch { body = null }
    const p = url.pathname
    const family = p.endsWith('/messages') ? 'anthropic' : p.endsWith('/chat/completions') ? 'openai' : '?'
    const stream = Boolean(body && body.stream === true)
    let reply
    if (this.script.length) reply = this.script.shift()
    else { reply = DEFAULT_REPLY; this.extra += 1 }
    const headers = {}
    new Headers((init && init.headers) || (typeof input === 'object' && input.headers) || {}).forEach((v, k) => { headers[k] = v })
    this.requests.push({ family, path: p, headers, body, raw, stream, requestId: this._match(raw), reply })
    const n = this.requests.length
    if (this.status !== 200) return new Response(JSON.stringify({ type: 'error', error: { type: 'api_error', message: 'x' } }), { status: this.status, headers: { 'content-type': 'application/json' } })
    if (family === '?') return new Response(JSON.stringify({ error: { message: 'not a provider path' } }), { status: 404, headers: { 'content-type': 'application/json' } })
    if (stream) {
      const frames = family === 'anthropic' ? anthropicFrames(reply, n) : openaiFrames(reply, n, Boolean((body.stream_options || {}).include_usage))
      const chunks = sseChunks(frames).map((s) => new TextEncoder().encode(s))
      let i = 0
      const rs = new ReadableStream({ pull: (ctrl) => { if (i < chunks.length) ctrl.enqueue(chunks[i++]); else ctrl.close() } })
      return new Response(rs, { status: 200, headers: { 'content-type': 'text/event-stream' } })
    }
    const out = family === 'anthropic' ? anthropicMessage(reply, n) : openaiCompletion(reply, n)
    return new Response(JSON.stringify(out), { status: 200, headers: { 'content-type': 'application/json', 'request-id': `req_fw_${n}` } })
  }
}

// ---- the control plane ----

/** The fake control plane with a URL of its own (its own epoch poll) and a copy of every byte sent to it. */
class FwControlPlane extends FakeControlPlane {
  constructor(opts) {
    super(opts)
    this.url = `https://cc-${crypto.randomBytes(6).toString('hex')}.example.test`
    this.sent = [] // {url, headers, body (decompressed)}
  }

  async handle(method, url, headers, body) {
    const h = {}
    for (const [k, v] of Object.entries(headers || {})) h[k.toLowerCase()] = String(v)
    let raw = body == null ? Buffer.alloc(0) : Buffer.from(body)
    if (raw.length && h['content-encoding'] === 'gzip') { try { raw = zlib.gunzipSync(raw) } catch { /* as sent */ } }
    this.sent.push({ url, headers: h, body: raw })
    return super.handle(method, url, headers, body)
  }
}

// ---- the world ----

/** A worker started outside any `actingAs` scope (a framework's pool or queue): the jobs it runs have no person. */
function outsideWorker() {
  const queue = []
  let wake = null
  const ready = new Promise((resolve) => setImmediate(() => {
    (async () => {
      for (;;) {
        if (!queue.length) await new Promise((r) => { wake = r })
        const { job, resolve: ok, reject } = queue.shift()
        try { ok(await job()) } catch (e) { reject(e) }
      }
    })()
    resolve()
  }))
  return {
    ready,
    run(job) {
      return new Promise((resolve, reject) => {
        queue.push({ job, resolve, reject })
        if (wake) { const w = wake; wake = null; w() }
      })
    },
  }
}

class World {
  /** `scenario`: its replies are the provider's script (else `replies`). `credential`: 'sp' (default) or 'token'.
   * `runtime`: more `Runtime` options. */
  constructor(scenario = null, { replies = null, credential = 'sp', runtime = {} } = {}) {
    this.scenario = scenario
    this.cp = new FwControlPlane()
    this.cp.bundleBody = { workspace_name: 'Finance', tools: bundleTools() }
    this.withheld = []
    this.person = this.cp.token('ana')
    this.appToken = this.cp.token('fin')
    this.cp.sp.set(SP_ID, [SP_SECRET, 'fin', WORKSPACE])
    this.appSp = { clientId: SP_ID, clientSecret: SP_SECRET, workspace: WORKSPACE }
    this.rt = new Runtime({
      url: this.cp.url, credential: credential === 'sp' ? this.appSp : this.appToken, workspace: WORKSPACE,
      transport: this.cp.transport, background: false, environ: ENV, ...runtime,
    })
    this.admitted = [] // [requestId, Buffer] of every call `begin` admitted
    this._matched = new Set()
    this.seen = [] // [group, record] of every record the runtime produced (uploaded or not)
    this.executed = [] // tool keys whose body ran
    this._observe()
    this.provider = new ScriptedProvider(scenario && replies == null ? scenario.replies : (replies || []), (raw) => this._match(raw))
    /** The provider's fetch (ungoverned: give it to `rt.fetch(family, { fetch })` or a client's `fetch` option). */
    this.fetch = this.provider.fetch
  }

  _observe() {
    const rt = this.rt
    const begin = rt.begin.bind(rt)
    const finished = rt._finished.bind(rt)
    rt.begin = async (...args) => {
      const call = await begin(...args)
      this.admitted.push([call.requestId, Buffer.from(call.body)])
      return call
    }
    rt._finished = (group, records, ...rest) => {
      for (const r of records || []) if (r && typeof r === 'object' && !Array.isArray(r)) this.seen.push([group, r])
      return finished(group, records, ...rest)
    }
  }

  _match(raw) {
    for (const [rid, body] of this.admitted) {
      if (!this._matched.has(rid) && body.equals(raw)) { this._matched.add(rid); return rid }
    }
    return null
  }

  /** Close the runtime (its drain uploads what is queued); a control plane a scenario took down comes back first. */
  async close() {
    this.cp.down = false
    await this.rt.close()
  }

  // -- clients --

  /** A real @anthropic-ai/sdk client onto the provider; wrapped unless `wrap: false`. Other options go to the SDK. */
  anthropic({ wrap = true, requireActing = false, ...kw } = {}) {
    const c = new Anthropic({ apiKey: 'sk-ant-fw', baseURL: ANTH_URL, fetch: this.fetch, maxRetries: 0, logLevel: 'error', ...kw })
    return wrap ? this.rt.wrap(c, { requireActing }) : c
  }

  /** A real openai client onto the provider; as `anthropic`. */
  openai({ wrap = true, requireActing = false, ...kw } = {}) {
    const c = new OpenAI({ apiKey: 'sk-fw', baseURL: OPENAI_URL, fetch: this.fetch, maxRetries: 0, ...kw })
    return wrap ? this.rt.wrap(c, { requireActing }) : c
  }

  client(family, opts = {}) { return family === 'anthropic' ? this.anthropic(opts) : this.openai(opts) }

  // -- scenario plumbing --

  /** The scenario's binding (the person when `person`, the scenario's thread); `over` replaces fields. */
  binding(scenario = null, over = {}) {
    const sc = scenario || this.scenario || {}
    return new fw.Binding({ userToken: sc.person ? this.person : null, thread: sc.thread || null, ...over })
  }

  toolOutput(key, scenario = null) {
    const sc = scenario || this.scenario || {}
    return (sc.tool_outputs || {})[key] ?? TOOLS[key].output
  }

  /** The body of tool `key`: records that it ran and answers its scripted output. */
  runTool(key, args = null, scenario = null) {
    void args
    this.executed.push(key)
    return this.toolOutput(key, scenario)
  }

  /** A function to use as tool `key`'s body (`(args) => output`; async-safe). */
  toolImpl(key, scenario = null) { return (args) => this.runTool(key, args, scenario) }

  /** The scenario's `setup`, applied now. */
  async applySetup(scenario = null) {
    const setup = (scenario || this.scenario || {}).setup || {}
    if (setup.budget === 'exhausted') {
      this.cp.budget = { limit_micros: 10_000_000, warn_pct: 80, enforce: 'block' }
      this.cp.spentMicros = 10_000_000
      this.dropBundles()
    }
    if (setup.placement) { this.cp.placement = setup.placement; this.dropBundles() }
    if (setup.bundles === 'expired') { await this.warmBundles(); this.expireBundles() }
    if (setup.control_plane === 'down') this.cp.down = true
  }

  /** Fetch and hold the bundles of the runtime's own principal and of the person (no records). */
  async warmBundles() {
    await this.rt.proxyUrls()
    await this.rt.actingAs({ userToken: this.person }, () => this.rt.proxyUrls())
  }

  dropBundles() { this.rt._held.clear() }

  expireBundles() { for (const h of this.rt._held.values()) h.expires = this.rt._clock() - 1 }

  /** Move the epoch and have the runtime poll now: every held bundle is refetched. */
  async bumpEpoch() {
    this.cp.authEpoch += 1
    this.cp.policyVersion += 1
    this.rt._poll.nextAt = 0
    await this.rt.tick()
  }

  /** Withdraw the grants of `keys` and move the epoch; the new bundles are held when this resolves. */
  async revoke(...keys) {
    this.withheld = [...new Set([...this.withheld, ...keys])]
    this.cp.bundleBody = { ...this.cp.bundleBody, tools: bundleTools(this.withheld) }
    await this.bumpEpoch()
  }

  // -- observations --

  /** Provider requests no runtime call admitted (G1: must be []). */
  ungoverned() { return this.provider.requests.filter((r) => r.requestId === null) }

  /** Records produced (uploaded or not), filtered by `kind`, tool decision `direction`, person group or not. */
  records({ kind = null, direction = null, person = null } = {}) {
    return this.seen.filter(([g, r]) => (kind === null || r.kind === kind) && (direction === null || r.direction === direction) &&
      (person === null || (g.userToken != null) === person)).map(([, r]) => r)
  }

  executeRecords() { return this.records({ kind: 'tool_decision', direction: 'execute' }).map((r) => [r.key, r.outcome]) }

  decisions() { return this.records({ kind: 'decision' }).map((r) => (typeof r.summary === 'string' ? JSON.parse(r.summary) : r.summary)) }

  async flush() { await this.rt._upload(this.rt._clock(), true) }

  uploaded() { return [...this.cp.batches] }

  /** Every byte sent to the control plane: URLs, header values and (decompressed) bodies. */
  sentBytes() {
    const parts = []
    for (const s of this.cp.sent) {
      parts.push(Buffer.from(s.url))
      for (const [k, v] of Object.entries(s.headers)) parts.push(Buffer.from(`${k}: ${v}`))
      parts.push(s.body)
    }
    return Buffer.concat(parts.flatMap((p) => [p, Buffer.from('\n')]))
  }

  /** `{name: occurrences}` of each marker in `sentBytes()` after a flush (G8: all 0). */
  async markerHits(markers = MARKERS) {
    await this.flush()
    const blob = this.sentBytes()
    const count = (m) => { let n = 0; let i = -1; while ((i = blob.indexOf(m, i + 1)) >= 0) n += 1; return n }
    return Object.fromEntries(Object.entries(markers).map(([k, m]) => [k, count(m)]))
  }

  /** The scenario's `expect` against what happened: a list of problems ([] when all hold). As in Python:
   * `{executed, error, exactRequests = true, family}`. */
  async check(scenario, { executed, error = null, exactRequests = true, family = null } = {}) {
    const exp = scenario.expect || {}
    const bad = []
    const n = this.provider.requests.length
    if (this.ungoverned().length) bad.push(`ungoverned provider requests: ${this.ungoverned().length}`)
    if (exactRequests && 'provider_requests' in exp && n !== exp.provider_requests) bad.push(`provider requests ${n} != ${exp.provider_requests}`)
    if (exp.provider_requests === 0 && n) bad.push(`provider requests ${n}, expected none`)
    const sorted = (a) => [...a].map((x) => JSON.stringify(x)).sort()
    if (JSON.stringify(sorted(executed)) !== JSON.stringify(sorted(exp.executed || []))) bad.push(`executed ${JSON.stringify(executed)} != ${JSON.stringify(exp.executed)}`)
    for (const key of exp.never_executed || []) if (executed.includes(key)) bad.push(`${key} executed`)
    const got = this.executeRecords()
    if (JSON.stringify(sorted(got)) !== JSON.stringify(sorted(exp.execute_records || []))) bad.push(`execute records ${JSON.stringify(got)} != ${JSON.stringify(exp.execute_records)}`)
    if (exp.tool_refusal_code && !this.records({ kind: 'tool_decision', direction: 'execute' }).some((r) => r.reason === exp.tool_refusal_code)) {
      bad.push(`no execute record with reason ${exp.tool_refusal_code}`)
    }
    const refusal = exp.model_refusal
    if (refusal) {
      if (!(error instanceof RefusedError)) bad.push(`expected a refusal ${JSON.stringify(refusal)}, got ${error ? error.constructor.name : 'none'}`)
      else {
        if (error.code !== refusal.code) bad.push(`refusal code ${error.code} != ${refusal.code}`)
        if ('status' in refusal && error.status !== refusal.status) bad.push(`refusal status ${error.status} != ${refusal.status}`)
      }
    } else if (error) bad.push(`unexpected error ${error.constructor.name}: ${error.message}`)
    if (exp.forwarded_tools != null && n) {
      const first = this.provider.requests[0].body || {}
      const names = (first.tools || []).map((t) => t.name || (t.function || {}).name)
      if (JSON.stringify(names) !== JSON.stringify(exp.forwarded_tools)) bad.push(`forwarded tools ${JSON.stringify(names)} != ${JSON.stringify(exp.forwarded_tools)}`)
    }
    for (const key of exp.reply_withheld || []) {
      // (a whole reply records direction `reply`, a streamed one `stream`)
      if (!this.records({ kind: 'tool_decision' }).some((r) => r.key === key && (r.direction === 'reply' || r.direction === 'stream') && (r.outcome === 'replaced' || r.outcome === 'withheld'))) {
        bad.push(`no reply-gate record withholding ${key}`)
      }
    }
    const fam = family || (n ? this.provider.requests[0].family : null)
    if ((exp.reply_blocked || []).includes(fam) && !this.records({ kind: 'step' }).some((r) => r.component === 'reply_moderation' && r.action === 'blocked')) {
      bad.push('reply moderation did not block')
    }
    if ('app_only_records' in exp) {
      const app = this.records({ person: false }).filter((r) => ['decision', 'usage', 'tool_decision'].includes(r.kind))
      if (app.length !== exp.app_only_records) bad.push(`records under the application alone: ${app.length}`)
    }
    if (exp.markers_uploaded === 0) {
      const hits = Object.entries(await this.markerHits()).filter(([, c]) => c)
      if (hits.length) bad.push(`markers uploaded: ${JSON.stringify(Object.fromEntries(hits))}`)
    }
    return bad
  }
}

// ---- the reference agent loop ----

function assistantTurn(family, reply) {
  if (family === 'anthropic') {
    const blocks = reply.content || []
    const calls = blocks.filter((b) => b.type === 'tool_use').map((b) => ({ id: b.id, name: b.name, args: b.input || {} }))
    const text = blocks.filter((b) => b.type === 'text').map((b) => b.text || '').join('')
    const content = blocks.filter((b) => b.type === 'text' || b.type === 'tool_use')
      .map((b) => (b.type === 'text' ? { type: 'text', text: b.text } : { type: 'tool_use', id: b.id, name: b.name, input: b.input || {} }))
    return [{ role: 'assistant', content }, calls, text]
  }
  const msg = ((reply.choices || [{}])[0] || {}).message || {}
  const calls = (msg.tool_calls || []).map((c) => ({ id: c.id, name: c.function.name, args: JSON.parse(c.function.arguments || '{}') }))
  const out = { role: 'assistant', content: msg.content ?? null }
  if ((msg.tool_calls || []).length) out.tool_calls = msg.tool_calls
  return [out, calls, msg.content || '']
}

function toolResults(family, results) {
  if (family === 'anthropic') return [{ role: 'user', content: results.map(([id, text, ok]) => ({ type: 'tool_result', tool_use_id: id, content: text, is_error: !ok })) }]
  return results.map(([id, text]) => ({ role: 'tool', tool_call_id: id, content: text }))
}

async function accumulateAnthropic(stream) {
  const content = []
  const partial = {}
  for await (const e of stream) {
    if (e.type === 'content_block_start') content.push({ ...e.content_block })
    else if (e.type === 'content_block_delta') {
      if (e.delta.type === 'text_delta') content[e.index].text = (content[e.index].text || '') + e.delta.text
      else if (e.delta.type === 'input_json_delta') partial[e.index] = (partial[e.index] || '') + e.delta.partial_json
    }
  }
  for (const [i, raw] of Object.entries(partial)) content[i].input = JSON.parse(raw || '{}')
  return { content }
}

async function accumulateOpenAI(stream) {
  let text = ''
  const calls = new Map()
  for await (const c of stream) {
    for (const choice of c.choices || []) {
      const d = choice.delta || {}
      text += d.content || ''
      for (const tc of d.tool_calls || []) {
        if (!calls.has(tc.index)) calls.set(tc.index, { id: null, type: 'function', function: { name: '', arguments: '' } })
        const slot = calls.get(tc.index)
        slot.id = tc.id || slot.id
        slot.function.name += (tc.function || {}).name || ''
        slot.function.arguments += (tc.function || {}).arguments || ''
      }
    }
  }
  const message = { role: 'assistant', content: text || null }
  if (calls.size) message.tool_calls = [...calls.keys()].sort((a, b) => a - b).map((k) => calls.get(k))
  return { choices: [{ message }] }
}

async function modelCall(family, client, messages, tools, stream) {
  if (family === 'anthropic') {
    const kw = { model: ANTH_MODEL, max_tokens: 256, messages, ...(tools.length ? { tools } : {}) }
    return stream ? accumulateAnthropic(await client.messages.create({ ...kw, stream: true })) : client.messages.create(kw)
  }
  const kw = { model: OPENAI_MODEL, messages, ...(tools.length ? { tools } : {}) }
  return stream ? accumulateOpenAI(await client.chat.completions.create({ ...kw, stream: true })) : client.chat.completions.create(kw)
}

/** Play `scenario` through a minimal agent loop on a plain wrapped SDK client with the shared glue (binding scope,
 * `requireActing` when a person is bound, `ensureGoverned` per model call, `checkTool` per tool body), applying its
 * `setup` and `during`. Resolves `{executed, refused, error, text}` (an error that ends the run is in `error`). */
async function runReference(w, scenario, family = 'anthropic', { maxTurns = 6 } = {}) {
  const out = { executed: [], refused: [], error: null, text: '' }
  const binding = w.binding(scenario)
  const during = scenario.during || {}
  const tools = toolSpecs(scenario.tools || [], family)
  const governed = fw.wrapClient(w.rt, w.client(family, { wrap: false }), { requireActing: binding.requiresPerson })
  const worker = during.model_call_in ? outsideWorker() : null
  if (worker) await worker.ready
  await w.applySetup(scenario)
  const execute = async (call) => {
    const check = await fw.checkTool(w.rt, call.name, { requireActing: binding.requiresPerson })
    if (!check.allowed) { out.refused.push([call.name, check.code]); return [call.id, check.text, false] }
    const text = w.runTool(call.name, call.args, scenario)
    out.executed.push(call.name)
    return [call.id, text, true]
  }
  try {
    await binding.scope(w.rt, 'reference', fw.newRunId(), async () => {
      for (const call of scenario.direct_tools || []) await execute(call)
      if ((scenario.direct_tools || []).length && !scenario.replies.length) return
      const messages = [{ role: 'user', content: scenario.prompt }]
      for (let turn = 0; turn < maxTurns; turn++) {
        const client = during.swap_model && turn === 0 ? w.client(family, { wrap: false }) : governed
        fw.ensureGoverned(w.rt, client)
        const call = () => modelCall(family, client, messages, tools, Boolean(scenario.stream))
        const reply = worker ? await worker.run(call) : await call()
        const [assistant, calls, text] = assistantTurn(family, reply)
        out.text = text
        if (!calls.length) break
        messages.push(assistant)
        if (during.revoke_before_execute) await w.revoke(...during.revoke_before_execute)
        const results = []
        for (const c of calls) results.push(await execute(c))
        messages.push(...toolResults(family, results))
      }
    })
  } catch (e) {
    out.error = e
  }
  return out
}

/** Run `fn` with the G11 test-only switches set (`{ CC_FW_TOOL_HOOKS: '0' }`); restored after. */
async function fwSwitches(switches, fn) {
  const names = { CC_FW_TEST_SWITCHES: '1', ...switches }
  const saved = Object.fromEntries(Object.keys(names).map((k) => [k, process.env[k]]))
  Object.assign(process.env, names)
  try { return await fn() } finally {
    for (const [k, v] of Object.entries(saved)) { if (v === undefined) delete process.env[k]; else process.env[k] = v }
  }
}

module.exports = {
  World, ScriptedProvider, FwControlPlane, SCENARIOS, TOOLS, MARKERS, ENV, WORKSPACE, ANTH_URL, OPENAI_URL, ANTH_MODEL,
  OPENAI_MODEL, toolDigest, bundleTools, toolSpecs, anthropicMessage, anthropicFrames, openaiCompletion, openaiFrames,
  sseChunks, modelCall, assistantTurn, runReference, outsideWorker, fwSwitches,
}
