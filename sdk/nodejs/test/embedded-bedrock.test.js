'use strict'
// AWS Bedrock Converse through the embedded runtime (provider adapters P2), the Node side: the real
// `@aws-sdk/client-bedrock-runtime` client wrapped by `Runtime.wrap`, against a local fake Bedrock (test/bedrock-fake.js,
// no network). Mirrors python/tests/test_embedded_bedrock.py:
// - the 20-request corpus (python/tests/fixtures/bedrock_corpus.json, shared with crates/cc-embed/tests/runtime_bedrock.rs
//   and the Python suite): each request decides as the same content in the OpenAI Chat shape does (refusal code / status /
//   component, decision summary, the texts forwarded, the usage read); a refused request never reaches the endpoint;
// - the honesty gate: with the wrapper switched off the same corpus fails;
// - streams, every other command refused `unsupported_path`, the refusal as the SDK's exception that is also a
//   RefusedError, requireActing, wrap idempotence.
// Needs @aws-sdk/client-bedrock-runtime (an optional peer dependency): without it the suite is skipped.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { FakeControlPlane, GOLDENS } = require('./fake-control-plane')
const { FakeBedrock } = require('./bedrock-fake')
const { Runtime, RefusedError, governedBy } = require('../embedded')
const { BudgetBook } = require('../rules')

let sdk = null
let HttpHandler = null
try { sdk = require('@aws-sdk/client-bedrock-runtime'); HttpHandler = require('@smithy/node-http-handler').NodeHttpHandler } catch { /* skipped below */ }
const opts = { skip: sdk ? false : '@aws-sdk/client-bedrock-runtime is not installed' }

const WORLD = JSON.parse(fs.readFileSync(path.join(GOLDENS, 'world.json'), 'utf8'))
const ENV = { CC_VAULT_KEY: WORLD.config.vault_key, CC_MODERATION_LEXICON: path.join(GOLDENS, WORLD.config.lexicon) }
const CORPUS = JSON.parse(fs.readFileSync(path.join(__dirname, '..', '..', '..', 'python', 'tests', 'fixtures', 'bedrock_corpus.json'), 'utf8')).cases
const PROXY_URL = 'https://cc-proxy.example.test'
const OPENAI_TARGET = 'https://api.openai.com/v1/chat/completions'
const USER = [{ role: 'user', content: [{ text: 'hi' }] }]

function runtime(setup = {}) {
  const cp = new FakeControlPlane()
  cp.bundleBody = { workspace_name: 'Finance', proxy_urls: [PROXY_URL] }
  if (setup.lease) {
    cp.budget = { limit_micros: setup.lease.limit_micros, warn_pct: setup.lease.warn_pct, enforce: setup.lease.enforce }
    cp.spentMicros = setup.lease.spent_snapshot_micros
  }
  if (setup.guard_rules) cp.bundleBody.guard = { rules: setup.guard_rules, fail: 'open' }
  return new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, background: false, environ: ENV })
}

function client(rt, fake, { wrap = true, endpoint = null, ...kw } = {}) {
  const c = new sdk.BedrockRuntimeClient({
    region: 'us-east-1', endpoint: endpoint || fake.url, maxAttempts: 1,
    requestHandler: new HttpHandler(), // the SDK's default is HTTP/2 for this service; the fake speaks HTTP/1.1
    credentials: { accessKeyId: 'AKIDEXAMPLEFAKEKEY', secretAccessKey: 'fakesecretfakesecretfakesecret0000' },
  })
  return wrap ? rt.wrap(c, kw) : c
}

const modelOf = (route) => decodeURIComponent(route.split('/')[2])
const decisions = (rt) => rt._telemetry.filter(([, r]) => r.kind === 'decision').map(([, r]) => r.summary)
// The durable queue also carries agent metadata. Compare actual usage records, not that metadata as null tokens.
const usages = (rt) => rt._usage.filter(([, r]) => r.kind === 'usage').map(([, r]) => r)
const tokens = (rows) => rows.map((r) => [r.input_tokens, r.cache_read_tokens, r.cache_write_tokens, r.output_tokens])
const sorted = (a) => [...a].sort()
const canon = (o) => JSON.stringify(o, (k, v) => (v && typeof v === 'object' && !Array.isArray(v) ? Object.fromEntries(Object.entries(v).sort()) : v))

function textsOpenai(body) {
  const out = []
  for (const m of body.messages || []) {
    if (typeof m.content === 'string') out.push(m.content)
    else if (Array.isArray(m.content)) for (const p of m.content) out.push(p.text || '')
    for (const t of m.tool_calls || []) out.push(canon(JSON.parse(t.function.arguments)))
  }
  return sorted(out)
}

function textsBedrock(body) {
  const out = (body.system || []).filter((b) => 'text' in b).map((b) => b.text)
  for (const m of body.messages || []) {
    for (const b of m.content || []) {
      if ('text' in b) out.push(b.text)
      else if (b.toolUse) out.push(canon(b.toolUse.input))
      else if (b.toolResult) for (const p of b.toolResult.content || []) if ('text' in p) out.push(p.text)
    }
  }
  return sorted(out)
}

async function runOpenai(c) {
  const rt = runtime(c.setup)
  try {
    let call
    try {
      call = await rt.begin('/v1/chat/completions', [], JSON.stringify(c.openai.request), { target: OPENAI_TARGET })
    } catch (e) {
      assert.ok(e instanceof RefusedError)
      return { refused: [e.code, e.status, e.component], decisions: decisions(rt), usage: usages(rt), sent: null }
    }
    const sent = JSON.parse(Buffer.from(call.body).toString('utf8'))
    const out = call.reply(200, JSON.stringify(c.openai.reply))
    call.close()
    return { refused: out.refuse ? [out.refuse.code, out.refuse.status, out.refuse.component] : null, decisions: decisions(rt), usage: usages(rt), sent }
  } finally { await rt.close() }
}

async function runBedrock(c, fake, { wrap = true } = {}) {
  const rt = runtime(c.setup)
  fake.requests.length = 0
  fake.reply = c.bedrock.reply
  const cl = client(rt, fake, { wrap })
  try {
    let refused = null
    try {
      await cl.send(new sdk.ConverseCommand({ modelId: modelOf(c.bedrock.route), ...c.bedrock.request }))
    } catch (e) {
      if (!(e instanceof RefusedError)) throw e
      refused = [e.code, e.status, e.component]
      assert.ok(e instanceof sdk.BedrockRuntimeServiceException, 'a refusal is also the SDK exception')
    }
    const sent = fake.requests.length ? JSON.parse(fake.requests.at(-1)[1]) : null
    return { refused, decisions: decisions(rt), usage: usages(rt), sent, arrived: fake.arrived }
  } finally { await rt.close() }
}

async function violations(c, fake, opt = {}) {
  const oa = await runOpenai(c)
  const br = await runBedrock(c, fake, opt)
  const out = []
  if (canon(oa.refused) !== canon(br.refused)) out.push(`refusal ${canon(oa.refused)} != ${canon(br.refused)}`)
  if (oa.refused && br.arrived) out.push('a refused request reached the endpoint')
  if (canon(oa.decisions) !== canon(br.decisions)) out.push('decision summaries differ')
  if (oa.sent && br.sent && canon(textsOpenai(oa.sent)) !== canon(textsBedrock(br.sent))) out.push('forwarded texts differ')
  if (canon(tokens(oa.usage)) !== canon(tokens(br.usage))) out.push(`usage differs: ${canon(tokens(oa.usage))} != ${canon(tokens(br.usage))}`)
  return out
}

async function withFake(fn) {
  const fake = await new FakeBedrock().start()
  try { return await fn(fake) } finally { await fake.close() }
}

for (const c of CORPUS) {
  test(`bedrock corpus ${c.id} (${c.why}) decides as the same content in the OpenAI shape`, opts, () => withFake(async (fake) => {
    assert.deepEqual(await violations(c, fake), [])
  }))
}

test('the corpus refuses, edits and passes', opts, () => withFake(async (fake) => {
  const kinds = new Set()
  for (const c of CORPUS) {
    const br = await runBedrock(c, fake)
    kinds.add(br.refused ? br.refused[0] : 'served')
    if (br.refused) assert.equal(br.arrived, 0, c.id)
  }
  for (const k of ['served', 'tool_not_permitted', 'budget_exhausted']) assert.ok(kinds.has(k), `${k} in ${[...kinds]}`)
  assert.ok(kinds.size >= 4)
}))

test('honesty gate: the corpus fails with the wrapper switched off', opts, () => withFake(async (fake) => {
  const refusing = []
  for (const c of CORPUS) if ((await runOpenai(c)).refused) refusing.push(c)
  assert.ok(refusing.length >= 4)
  for (const c of refusing) {
    const found = await violations(c, fake, { wrap: false })
    assert.ok(found.length, `${c.id}: the corpus passes with the wrapper switched off`)
    assert.ok(found.some((v) => v.includes('reached the endpoint')), `${c.id}: ${found}`)
  }
  let served
  for (const c of CORPUS) if (!(await runOpenai(c)).refused) { served = c; break }
  assert.ok((await violations(served, fake, { wrap: false })).length, 'usage and decisions are not recorded without the wrapper')
}))

test('usage and cost reconcile with the OpenAI reading within one percent', opts, () => withFake(async (fake) => {
  const c = CORPUS[0]
  const oa = await runOpenai(c)
  const br = await runBedrock(c, fake)
  assert.deepEqual(tokens(oa.usage), tokens(br.usage))
  assert.equal(br.usage.length, 1)
  assert.equal(br.usage[0].family, 'bedrock')
  assert.equal(br.usage[0].model, 'anthropic.claude-3-5-sonnet-20240620-v1:0')
  // the one price table (Rust): the same usage, read in each shape, priced for a Claude model id on Bedrock
  const model = 'us.anthropic.claude-sonnet-4-5-20250929-v1:0'
  const T = 1_791_779_400
  const book = new BudgetBook()
  const a = book.charge('ws_a', model, c.openai.reply.usage, T, 'openai_chat')
  const b = book.charge('ws_a', model, c.bedrock.reply.usage, T, 'bedrock_converse')
  assert.ok(a.ok && b.ok, JSON.stringify([a, b]))
  assert.ok(a.micros > 0 && Math.abs(a.micros - b.micros) / a.micros < 0.01, `${a.micros} vs ${b.micros}`)
}))

// ---- streams ----

function streamEvents(parts, { usage, tool } = {}) {
  const ev = [['messageStart', { role: 'assistant' }]]
  if (tool) {
    ev.push(['contentBlockStart', { contentBlockIndex: 0, start: { toolUse: { toolUseId: 't1', name: tool.name } } }],
      ['contentBlockDelta', { contentBlockIndex: 0, delta: { toolUse: { input: JSON.stringify(tool.input) } } }],
      ['contentBlockStop', { contentBlockIndex: 0 }], ['messageStop', { stopReason: 'tool_use' }])
  } else {
    for (const t of parts) ev.push(['contentBlockDelta', { contentBlockIndex: 0, delta: { text: t } }])
    ev.push(['contentBlockStop', { contentBlockIndex: 0 }], ['messageStop', { stopReason: 'end_turn' }])
  }
  ev.push(['metadata', { usage: usage || { inputTokens: 60, outputTokens: 20, totalTokens: 80 }, metrics: { latencyMs: 5 } }])
  return ev
}

async function collect(stream) {
  const out = []
  for await (const e of stream) out.push(e)
  return out
}

const textOf = (events) => events.map((e) => (e.contentBlockDelta && e.contentBlockDelta.delta.text) || '').join('')
const toolBody = () => ({
  messages: USER,
  toolConfig: { tools: [
    { toolSpec: { name: 'search_docs', description: 'd', inputSchema: { json: { type: 'object' } } } },
    { toolSpec: { name: 'delete_repo', description: 'd', inputSchema: { json: { type: 'object' } } } }] },
})

test('a stream is held back and a secret split across deltas never reaches the client', opts, () => withFake(async (fake) => {
  const secret = 'AKIAIOSFODNN7EXAMPLE'
  const text = `${'lorem ipsum dolor sit amet '.repeat(12)}key ${secret} and ${'more words here '.repeat(12)}`
  const at = text.indexOf(secret) + 7
  fake.events = streamEvents([text.slice(0, at), text.slice(at)])
  const rt = runtime()
  try {
    const out = await client(rt, fake).send(new sdk.ConverseStreamCommand({ modelId: 'anthropic.claude-3-5-sonnet-20240620-v1:0', messages: USER }))
    const got = textOf(await collect(out.stream))
    assert.ok(!got.includes(secret) && got.length > 100)
    const rows = usages(rt)
    assert.equal(rows.length, 1)
    assert.deepEqual([rows[0].input_tokens, rows[0].output_tokens], [60, 20])
  } finally { await rt.close() }
}))

test('a stream that calls a withheld tool gets the notice and a normal stop', opts, () => withFake(async (fake) => {
  fake.events = streamEvents([], { tool: { name: 'delete_repo', input: { repo: 'x' } } })
  const rt = runtime()
  try {
    const out = await client(rt, fake).send(new sdk.ConverseStreamCommand({ modelId: 'm', ...toolBody() }))
    const events = await collect(out.stream)
    assert.ok(events.some((e) => e.messageStop))
    assert.ok(!events.some((e) => e.contentBlockStart && JSON.stringify(e).includes('delete_repo')))
    assert.ok(textOf(events).toLowerCase().includes('withheld'))
    const sent = JSON.parse(fake.requests.at(-1)[1])
    assert.deepEqual(sent.toolConfig.tools.map((t) => t.toolSpec.name), ['search_docs'])
  } finally { await rt.close() }
}))

test('a whole reply that calls a withheld tool gets the notice and a normal stop', opts, () => withFake(async (fake) => {
  const c = CORPUS.find((x) => x.id === 'b11')
  fake.reply = c.bedrock.reply
  const rt = runtime(c.setup)
  try {
    const out = await client(rt, fake).send(new sdk.ConverseCommand({ modelId: modelOf(c.bedrock.route), ...c.bedrock.request }))
    const content = out.output.message.content
    assert.ok(!content.some((b) => b.toolUse), JSON.stringify(content))
    assert.ok(JSON.stringify(content).includes('delete_repo'))
    assert.notEqual(out.stopReason, 'tool_use')
    assert.equal(out.$metadata.httpStatusCode, 200)
  } finally { await rt.close() }
}))

test('a stream the consumer stops early closes its call with partial usage, once', opts, () => withFake(async (fake) => {
  fake.events = streamEvents(['one ', 'two ', 'three'])
  const rt = runtime()
  try {
    const out = await client(rt, fake).send(new sdk.ConverseStreamCommand({ modelId: 'm', messages: USER }))
    for await (const e of out.stream) { void e; break }
    await out.stream.return()
    assert.equal(decisions(rt).length, 1)
    assert.ok(usages(rt).length <= 1)
  } finally { await rt.close() }
}))

// ---- the rest of the surface ----

for (const [name, input] of [
  ['InvokeModelCommand', { modelId: 'anthropic.claude-3-5-sonnet-20240620-v1:0', body: new Uint8Array([123, 125]) }],
  ['InvokeModelWithResponseStreamCommand', { modelId: 'm', body: new Uint8Array([123, 125]) }],
  ['ApplyGuardrailCommand', { guardrailIdentifier: 'g', guardrailVersion: '1', source: 'INPUT', content: [{ text: { text: 'hi' } }] }],
  ['ListAsyncInvokesCommand', {}],
]) {
  test(`${name} is refused unsupported_path before any request`, opts, () => withFake(async (fake) => {
    const rt = runtime()
    try {
      const Command = sdk[name]
      assert.ok(Command, `${name} exists in the SDK`)
      await assert.rejects(client(rt, fake).send(new Command(input)), (e) => {
        assert.ok(e instanceof RefusedError)
        assert.equal(e.code, 'unsupported_path')
        assert.equal(e.status, 400)
        assert.equal(e.name, 'ValidationException')
        return true
      })
      assert.equal(fake.arrived, 0)
    } finally { await rt.close() }
  }))
}

test('a refusal is the SDK exception with the AWS shape and is not retried', opts, () => withFake(async (fake) => {
  const c = CORPUS.find((x) => x.id === 'b08')
  const rt = runtime(c.setup)
  try {
    await assert.rejects(client(rt, fake).send(new sdk.ConverseCommand({ modelId: modelOf(c.bedrock.route), ...c.bedrock.request })), (e) => {
      assert.ok(e instanceof RefusedError && e instanceof sdk.BedrockRuntimeServiceException)
      assert.ok(['ValidationException', 'AccessDeniedException'].includes(e.name))
      assert.equal(e.$metadata.httpStatusCode, e.status)
      return true
    })
    assert.equal(fake.arrived, 0)
  } finally { await rt.close() }
}))

test('requireActing refuses a call with no person', opts, () => withFake(async (fake) => {
  const rt = runtime()
  try {
    await assert.rejects(client(rt, fake, { requireActing: true }).send(new sdk.ConverseCommand({ modelId: 'm', messages: USER })), (e) => {
      assert.ok(e instanceof RefusedError)
      assert.equal(e.code, 'acting_required')
      assert.equal(e.status, 403)
      return true
    })
    assert.equal(fake.arrived, 0)
  } finally { await rt.close() }
}))

test('wrap is idempotent, governedBy sees it, and a call at a proxy URL is refused', opts, () => withFake(async (fake) => {
  const rt = runtime()
  try {
    const c = client(rt, fake)
    assert.equal(rt.wrap(c), c)
    assert.equal(governedBy(c), rt)
    const proxied = client(rt, fake, { endpoint: PROXY_URL })
    await assert.rejects(proxied.send(new sdk.ConverseCommand({ modelId: 'm', messages: USER })), (e) => {
      assert.ok(e instanceof RefusedError)
      assert.equal(e.code, 'embedded_behind_proxy')
      return true
    })
    assert.equal(fake.arrived, 0)
  } finally { await rt.close() }
}))

test('blobs cross the core as base64 and arrive as bytes', opts, () => withFake(async (fake) => {
  fake.reply = CORPUS[0].bedrock.reply
  const rt = runtime()
  try {
    const png = new Uint8Array(16).map((_, i) => i)
    await client(rt, fake).send(new sdk.ConverseCommand({ modelId: 'm', messages: [{ role: 'user', content: [{ text: 'look' }, { image: { format: 'png', source: { bytes: png } } }] }] }))
    const sent = JSON.parse(fake.requests.at(-1)[1])
    assert.deepEqual([...Buffer.from(sent.messages[0].content[1].image.source.bytes, 'base64')], [...png])
  } finally { await rt.close() }
}))

test('the aggregated BedrockRuntime client is governed through its methods', opts, () => withFake(async (fake) => {
  fake.reply = CORPUS[0].bedrock.reply
  const rt = runtime()
  try {
    const agg = new sdk.BedrockRuntime({ region: 'us-east-1', endpoint: fake.url, maxAttempts: 1, requestHandler: new HttpHandler(), credentials: { accessKeyId: 'a', secretAccessKey: 'b' } })
    rt.wrap(agg)
    await agg.converse({ modelId: 'm', messages: USER })
    assert.equal(decisions(rt).length, 1)
    await assert.rejects(agg.invokeModel({ modelId: 'm', body: new Uint8Array([123, 125]) }), (e) => e instanceof RefusedError && e.code === 'unsupported_path')
  } finally { await rt.close() }
}))
