'use strict'
// The Node embedded Gemini adapter (Runtime.wrap on an `@google/genai` GoogleGenAI, P1; mirrors
// python/tests/test_embedded_gemini.py): the real SDK against a fake provider on its `httpOptions.fetch` (no network).
// The corpus is the proxy's OpenAI-chat goldens translated to Gemini requests and replies, sent through
// `models.generateContent` and `models.generateContentStream`. Held: the decision summary is the OpenAI golden's, byte
// for byte; a refused entry never reaches the provider (and the SDK's error is also a RefusedError); the provider
// receives the golden's forwarded body translated; the client's text is the golden's; usage is recorded once with the
// provider's tokens. The honesty gate: the same corpus with the wrapping off must FAIL (a refused request reaches the
// provider). The SDK is optional (peer dependency): the file is skipped without it.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
let GoogleGenAI = null
try { ({ GoogleGenAI } = require('@google/genai')) } catch { /* not installed */ }
const { FakeControlPlane, GOLDENS } = require('./fake-control-plane')
const { FakeProvider, golden } = require('./fake-provider')
const core = require('../embedded-core')

/** Every call's `close` answer, in order (corpus-placement.js's, without its SDK imports). */
function spyCloses() {
  const seen = []
  const orig = core.Call.prototype.close
  core.Call.prototype.close = function close() {
    const out = orig.call(this)
    seen.push(out)
    return out
  }
  return { seen, restore: () => { core.Call.prototype.close = orig } }
}
const wantSummaries = (p) => [...(p.earlier ?? []).map((t) => t.decision_summary), ...(p.decision_summary ? [p.decision_summary] : [])]
const wantCharges = (p) => (p.earlier ?? []).filter((t) => t.charged).length + (p.charged ? 1 : 0)
const { Runtime, RefusedError, governedBy } = require('../embedded')

const skip = GoogleGenAI ? false : '@google/genai is not installed'
const ROOT = path.join(__dirname, '..', '..', '..')
const PROXY = JSON.parse(fs.readFileSync(path.join(ROOT, 'python', 'tests', 'data', 'embedded_golden', 'proxy.json'), 'utf8'))
const BY_ID = Object.fromEntries(PROXY.entries.map((g) => [g.id, g]))
const WORLD = JSON.parse(fs.readFileSync(path.join(GOLDENS, 'world.json'), 'utf8'))
const ENV = { CC_VAULT_KEY: WORLD.config.vault_key, CC_MODERATION_LEXICON: path.join(GOLDENS, WORLD.config.lexicon) }
const MODEL = 'gemini-2.5-flash'
const PROXY_URL = 'https://cc-proxy.example.test'

function world(gid) {
  const cp = new FakeControlPlane()
  cp.bundleBody = { workspace_name: 'Finance', proxy_urls: [PROXY_URL] }
  const setup = gid ? golden(gid).setup : {}
  if (setup.lease) {
    cp.budget = { limit_micros: setup.lease.limit_micros, warn_pct: setup.lease.warn_pct, enforce: setup.lease.enforce }
    cp.spentMicros = setup.lease.spent_snapshot_micros
  }
  if (setup.guard_rules) cp.bundleBody.guard = { rules: setup.guard_rules, fail: 'open' }
  const rt = new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, background: false, environ: ENV })
  return { cp, rt }
}

// ---- OpenAI chat -> Gemini ----

const SKIP = Symbol('not translatable')

function text(content) {
  if (content == null) return ''
  if (typeof content === 'string') return content
  if (content.every((p) => p && p.type === 'text')) return content.map((p) => p.text).join('')
  throw SKIP
}

/** The Gemini wire body of an OpenAI chat request (camelCase). */
function geminiRequest(req) {
  const contents = []
  const system = []
  const names = {}
  for (const m of req.messages) {
    if (m.role === 'system' || m.role === 'developer') system.push(text(m.content))
    else if (m.role === 'user') contents.push({ role: 'user', parts: [{ text: text(m.content) }] })
    else if (m.role === 'assistant') {
      const parts = m.content ? [{ text: text(m.content) }] : []
      for (const c of m.tool_calls || []) {
        names[c.id] = c.function.name
        parts.push({ functionCall: { id: c.id, name: c.function.name, args: JSON.parse(c.function.arguments) } })
      }
      contents.push({ role: 'model', parts })
    } else if (m.role === 'tool') {
      contents.push({ role: 'user', parts: [{ functionResponse: { id: m.tool_call_id, name: names[m.tool_call_id], response: { output: text(m.content) } } }] })
    } else throw SKIP
  }
  const body = { contents }
  if (system.length) body.systemInstruction = { parts: [{ text: system.join('\n') }] }
  if (req.tools && req.tools.length) {
    body.tools = [{ functionDeclarations: req.tools.map((t) => ({ name: t.function.name, description: t.function.description, parametersJsonSchema: t.function.parameters })) }]
  }
  const tc = req.tool_choice
  if (tc && typeof tc === 'object' && tc.type === 'function') {
    body.toolConfig = { functionCallingConfig: { mode: 'ANY', allowedFunctionNames: [tc.function.name] } }
  }
  return body
}

/** The SDK's `generateContent` parameters that write `geminiRequest(req)`. */
function sdkParams(req) {
  const wire = geminiRequest(req)
  const config = {}
  if (wire.systemInstruction) config.systemInstruction = wire.systemInstruction.parts[0].text
  if (wire.tools) {
    config.tools = wire.tools
    config.automaticFunctionCalling = { disable: true }
  }
  if (wire.toolConfig) config.toolConfig = wire.toolConfig
  return { model: MODEL, contents: wire.contents, config }
}

/** The SDK's wire body with its own additions undone (a role on `systemInstruction`, an empty `generationConfig`). */
function norm(b) {
  if (Array.isArray(b)) return b.map(norm)
  if (b && typeof b === 'object') {
    const o = {}
    for (const [k, v] of Object.entries(b)) {
      if (k === 'generationConfig' && v && Object.keys(v).length === 0) continue
      o[k] = norm(v)
    }
    if (o.parts && o.role === 'user' && !('contents' in o) && b.__sys) delete o.role
    return o
  }
  return b
}

const usageMeta = (u) => {
  const cached = (u.prompt_tokens_details && u.prompt_tokens_details.cached_tokens) || 0
  const out = { promptTokenCount: u.prompt_tokens, candidatesTokenCount: u.completion_tokens, totalTokenCount: u.total_tokens }
  if (cached) out.cachedContentTokenCount = cached
  return out
}

function parts(m) {
  const out = m.content ? [{ text: m.content }] : []
  for (const c of m.tool_calls || []) out.push({ functionCall: { id: c.id, name: c.function.name, args: JSON.parse(c.function.arguments) } })
  return out
}

function geminiReply(reply) {
  const body = reply.body
  if (!Array.isArray(body)) {
    if (reply.status !== 200) throw SKIP
    const ch = body.choices[0]
    return { status: 200, body: { candidates: [{ content: { role: 'model', parts: parts(ch.message) }, finishReason: 'STOP', index: 0 }], usageMetadata: usageMeta(body.usage), modelVersion: MODEL } }
  }
  const frames = []
  let usage = null
  for (const f of body) {
    const d = f.data
    if (d === '[DONE]') continue
    if (d.usage) usage = d.usage
    for (const ch of d.choices || []) {
      if (ch.delta.tool_calls) throw SKIP
      if (ch.delta.content) frames.push({ candidates: [{ content: { role: 'model', parts: [{ text: ch.delta.content }] }, index: 0 }] })
    }
  }
  if (usage) {
    if (!frames.length) frames.push({ candidates: [{ content: { role: 'model', parts: [] }, index: 0 }] })
    const last = frames[frames.length - 1]
    last.candidates[0].finishReason = 'STOP'
    last.usageMetadata = usageMeta(usage)
  }
  return { status: 200, body: frames.map((data) => ({ event: null, data })) }
}

const replyText = (body) => (Array.isArray(body)
  ? body.filter((f) => typeof f.data === 'object').flatMap((f) => f.data.choices || []).map((c) => c.delta.content || '').join('')
  : (body.choices || []).map((c) => c.message.content || '').join(''))

// ---- running a golden ----

const client = (rt, prov, { wrap = true, vertex = false } = {}) => {
  const httpOptions = { fetch: prov.fetch }
  const c = vertex ? new GoogleGenAI({ vertexai: true, apiKey: 'k', httpOptions }) : new GoogleGenAI({ apiKey: 'AIza-test', httpOptions })
  return wrap ? rt.wrap(c) : c
}

async function runGemini(rt, gid, { wrap = true, vertex = false } = {}) {
  const fx = golden(gid)
  const params = sdkParams(fx.request) // throws SKIP for an untranslatable golden
  const prov = new FakeProvider()
  if (fx.provider_reply) prov.reply = geminiReply(fx.provider_reply)
  const c = client(rt, prov, { wrap, vertex })
  const out = {}
  try {
    if (fx.request.stream) {
      let t = ''
      for await (const chunk of await c.models.generateContentStream(params)) t += chunk.text || ''
      out.text = t
    } else {
      out.text = (await c.models.generateContent(params)).text || ''
    }
  } catch (e) {
    if (e === SKIP) throw e
    out.error = e
  }
  out.provider = prov.requests.map((r) => norm(r.body))
  return out
}

const OPENAI_IDS = fs.readdirSync(GOLDENS).filter((f) => f.endsWith('.json') && f !== 'world.json').map((f) => f.slice(0, -5))
  .filter((id) => golden(id).family === 'openai' && !(golden(id).earlier || []).length)

function check(gid, out, closes, where) {
  const p = BY_ID[gid]
  const g = golden(gid)
  const at = `${where} ${gid}`
  const summaries = closes.filter((c) => c.decision_summary).map((c) => c.decision_summary)
  assert.deepEqual(summaries, wantSummaries(p), `${at} summaries ${String(out.error && out.error.message).slice(0, 200)}`)
  const usage = closes.flatMap((c) => c.records).filter((r) => r.kind === 'usage')
  if (p.refused) {
    assert.deepEqual(out.provider, [], `${at}: a refused entry reached the provider`)
    assert.ok(out.error instanceof RefusedError, at)
    assert.equal(out.error.status, p.refused.status === 403 ? 403 : out.error.status)
    assert.equal(out.error.component, p.refused.component, at)
    if (p.refused.code) assert.equal(out.error.code, p.refused.code, at)
    assert.equal(out.error.body.error.code, p.refused.status, at)
    assert.deepEqual(usage, [], at)
    return
  }
  assert.ok(!out.error, `${at} ${out.error && out.error.message}`)
  assert.deepEqual(out.provider, [norm(geminiRequest(g.expect.forwarded_body))], at)
  assert.equal(out.text, replyText(p.client_reply.body), at)
  assert.equal(usage.length, wantCharges(p), at)
  if (usage.length) {
    assert.equal(usage.at(-1).family, 'gemini')
    const body = g.provider_reply.body
    const u = Array.isArray(body) ? body.map((f) => f.data).filter((d) => d && d.usage).at(-1).usage : body.usage
    const cached = (u.prompt_tokens_details && u.prompt_tokens_details.cached_tokens) || 0
    assert.equal(usage.at(-1).input_tokens, u.prompt_tokens - cached, at)
    assert.equal(usage.at(-1).cache_read_tokens, cached, at)
    assert.equal(usage.at(-1).output_tokens, u.completion_tokens, at)
  }
}

for (const gid of OPENAI_IDS) {
  test(`the OpenAI golden ${gid} decides the same through Gemini`, { skip }, async (t) => {
    const { rt } = world(gid)
    const spy = spyCloses()
    let out
    try {
      out = await runGemini(rt, gid)
    } catch (e) {
      if (e === SKIP) return t.skip('not translatable')
      throw e
    } finally {
      spy.restore()
    }
    check(gid, out, spy.seen, 'node')
  })
}

test('the Vertex client decides the same', { skip }, async () => {
  for (const gid of ['c07', 'c14', 'e14']) {
    const { rt } = world(gid)
    const spy = spyCloses()
    try {
      check(gid, await runGemini(rt, gid, { vertex: true }), spy.seen, 'vertex')
    } finally {
      spy.restore()
    }
  }
})

async function corpus(wrap) {
  const bad = []
  for (const gid of OPENAI_IDS) {
    const { rt } = world(gid)
    const spy = spyCloses()
    let out
    try {
      out = await runGemini(rt, gid, { wrap })
    } catch (e) {
      if (e === SKIP) continue
      throw e
    } finally {
      spy.restore()
    }
    if (BY_ID[gid].refused && out.provider.length) bad.push([gid, 'a refused request reached the provider'])
    if (JSON.stringify(spy.seen.filter((c) => c.decision_summary).map((c) => c.decision_summary)) !== JSON.stringify(wantSummaries(BY_ID[gid]))) bad.push([gid, 'no decision'])
  }
  return bad
}

test('the honesty gate: wrapping off fails the corpus', { skip }, async () => {
  assert.deepEqual(await corpus(true), [])
  const off = await corpus(false)
  const refused = OPENAI_IDS.filter((g) => BY_ID[g].refused)
  assert.ok(refused.length > 0)
  for (const g of refused) assert.ok(off.some(([id]) => id === g), `${g} must fail without the wrapping: ${JSON.stringify(off)}`)
})

// ---- the SDK surface ----

test('a secret in a split stream never reaches the client; the usage is the last chunk', { skip }, async () => {
  const { rt } = world()
  const prov = new FakeProvider()
  const secret = ['AKIA', 'IOSFODNN7', 'EXAMPLE'].join('')
  const t = `${'a'.repeat(60)} token=${secret} ${'z'.repeat(60)}`
  const chunks = []
  for (let i = 0; i < t.length; i += 17) chunks.push(t.slice(i, i + 17))
  prov.reply = { status: 200, body: chunks.map((c, i) => ({ event: null, data: { candidates: [{ content: { role: 'model', parts: [{ text: c }] }, index: 0 }], usageMetadata: { promptTokenCount: 5, candidatesTokenCount: i + 1 } } })) }
  const c = client(rt, prov)
  let got = ''
  for await (const chunk of await c.models.generateContentStream({ model: MODEL, contents: 'hi' })) got += chunk.text || ''
  assert.ok(!got.includes(secret) && got.includes('[BLOCKED by guardrail'), got)
  assert.equal(rt._usage.at(-1)[1].output_tokens, chunks.length)
})

test('other operations are refused unsupported_path and never reach the provider', { skip }, async () => {
  const { rt } = world()
  const prov = new FakeProvider()
  const c = client(rt, prov)
  const calls = [
    () => c.models.embedContent({ model: 'text-embedding-004', contents: 'x' }),
    () => c.caches.create({ model: MODEL, config: { contents: [{ role: 'user', parts: [{ text: 'x' }] }] } }),
    () => c.models.get({ model: MODEL }),
  ]
  for (const call of calls) {
    let err
    try { await call() } catch (e) { err = e }
    assert.ok(err instanceof RefusedError && err.code === 'unsupported_path', String(err && err.message))
  }
  assert.deepEqual(prov.requests, [])
  assert.throws(() => c.live.connect({ model: MODEL, callbacks: {} }), (e) => e instanceof RefusedError && e.code === 'unsupported_path')
})

test('countTokens is governed', { skip }, async () => {
  const { rt } = world()
  const prov = new FakeProvider()
  prov.reply = { status: 200, body: { totalTokens: 3 } }
  const c = client(rt, prov)
  assert.equal((await c.models.countTokens({ model: MODEL, contents: 'hello' })).totalTokens, 3)
  assert.ok(prov.requests.at(-1).path.endsWith(':countTokens'))
})

test('a client behind the install\'s proxy is refused; wrap is idempotent and governedBy answers', { skip }, async () => {
  const { rt } = world()
  const provBehind = new FakeProvider()
  const behind = new GoogleGenAI({ apiKey: 'k', httpOptions: { baseUrl: PROXY_URL, fetch: provBehind.fetch } })
  let err // refused at wrap when a bundle is held, else on the first call (EM27)
  try { await rt.wrap(behind).models.generateContent({ model: MODEL, contents: 'hi' }) } catch (e) { err = e }
  assert.ok(err instanceof RefusedError && err.code === 'embedded_behind_proxy', String(err && err.message))
  assert.deepEqual(provBehind.requests, [])
  const prov = new FakeProvider()
  const c = client(rt, prov)
  assert.equal(rt.wrap(c), c)
  assert.equal(governedBy(c), rt)
})

test('a provider failure is not a refusal', { skip }, async () => {
  const { rt } = world()
  const prov = new FakeProvider()
  prov.reply = { status: 429, body: { error: { code: 429, message: 'slow down', status: 'RESOURCE_EXHAUSTED' } } }
  const c = client(rt, prov)
  let err
  try { await c.models.generateContent({ model: MODEL, contents: 'hi' }) } catch (e) { err = e }
  assert.ok(err && !(err instanceof RefusedError) && err.status === 429)
  assert.equal(rt._usage.length, 0)
})
