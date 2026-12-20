'use strict'
// The Node embedded client adapters (Runtime.wrap): the real `@anthropic-ai/sdk` and `openai` packages, wrapped, against
// a fake provider on the SDKs' own `fetch` option (test/fake-provider.js, no network) that replays the proxy goldens'
// provider replies (crates/cc-embed/tests/runtime). Each API surface gives the client the goldens' client reply and
// queues the goldens' decision summary; refusals throw before any provider request, as the SDK's own error class that is
// also a RefusedError; streams are async iterables and always close their call (ended, broken, aborted, dropped,
// failed). Mirrors python/tests/test_embedded_clients.py.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const Anthropic = require('@anthropic-ai/sdk')
const OpenAI = require('openai')
const { FakeControlPlane, GOLDENS } = require('./fake-control-plane')
const { FakeProvider, golden, parseSse } = require('./fake-provider')
const { Runtime, RefusedError, governedBy } = require('../embedded')

const WORLD = JSON.parse(fs.readFileSync(path.join(GOLDENS, 'world.json'), 'utf8'))
const ENV = { CC_VAULT_KEY: WORLD.config.vault_key, CC_MODERATION_LEXICON: path.join(GOLDENS, WORLD.config.lexicon) }
const ANTH_URL = 'https://api.anthropic.test'
const OPENAI_URL = 'https://api.openai.test/v1'
const PROXY_URL = 'https://cc-proxy.example.test'

function world(opts = {}) {
  const cp = new FakeControlPlane()
  cp.bundleBody = { workspace_name: 'Finance', proxy_urls: [PROXY_URL] }
  const rt = new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, background: false, environ: ENV, ...opts })
  return { cp, rt }
}

const anth = (rt, prov, { wrap = true, baseURL = ANTH_URL, ...kw } = {}) => {
  const c = new Anthropic({ apiKey: 'sk-ant-test', baseURL, fetch: prov.fetch, maxRetries: 0, ...kw })
  return wrap ? rt.wrap(c) : c
}
const oai = (rt, prov, { wrap = true, baseURL = OPENAI_URL, ...kw } = {}) => {
  const c = new OpenAI({ apiKey: 'sk-test', baseURL, fetch: prov.fetch, maxRetries: 0, ...kw })
  return wrap ? rt.wrap(c) : c
}

const params = (g) => ({ ...g.request })
const options = (g) => (g.headers && g.headers.length ? { headers: Object.fromEntries(g.headers) } : undefined)
const decisions = (rt) => rt._telemetry.filter(([, r]) => r.kind === 'decision').map(([, r]) => r.summary)
const usages = (rt) => rt._usage.map(([, r]) => r)
const expectSummary = (rt, g) => assert.deepEqual(decisions(rt).at(-1), JSON.parse(g.expect.decision_summary))
const dataFrames = (g) => g.expect.client_reply.body.filter((f) => f.data !== '[DONE]').map((f) => f.data)
const tick = () => new Promise((r) => setImmediate(r))

async function rejects(p) {
  try { await p } catch (e) { return e }
  assert.fail('did not reject')
}

// ---- whole replies ----

const ANTH_WHOLE = ['c01', 'c03', 'c04', 'c11', 'c17', 'c19', 'e01', 'e03', 'e05', 'e06']
const OPENAI_WHOLE = ['c07', 'c09', 'c12', 'c20']

for (const gid of ANTH_WHOLE) {
  test(`anthropic messages.create gives the golden ${gid}'s reply and summary`, async () => {
    const { rt } = world()
    const g = golden(gid)
    const prov = new FakeProvider()
    prov.reply = g.provider_reply
    const client = anth(rt, prov)
    const resp = await client.messages.create(params(g), options(g)).asResponse()
    assert.equal(resp.status, g.expect.client_reply.status)
    assert.deepEqual(await resp.json(), g.expect.client_reply.body)
    assert.deepEqual(prov.requests.at(-1).body, g.expect.forwarded_body)
    const sent = prov.requests.at(-1).headers
    assert.ok(!Object.keys(sent).some((k) => k.toLowerCase().startsWith('x-cc-')))
    // the application's own key goes to its provider (never to AQ's core or control plane)
    assert.ok(sent['x-api-key'] === 'sk-ant-test' || sent.authorization === 'Bearer sk-ant-test', JSON.stringify(Object.keys(sent)))
    expectSummary(rt, g)
    const parsed = await client.messages.create(params(g), options(g))
    assert.equal(parsed.id, g.expect.client_reply.body.id)
  })
}

for (const gid of OPENAI_WHOLE) {
  test(`openai chat.completions.create gives the golden ${gid}'s reply and summary`, async () => {
    const { rt } = world()
    const g = golden(gid)
    const prov = new FakeProvider()
    prov.reply = g.provider_reply
    const client = oai(rt, prov)
    const resp = await client.chat.completions.create(params(g), options(g)).asResponse()
    assert.deepEqual(await resp.json(), g.expect.client_reply.body)
    assert.deepEqual(prov.requests.at(-1).body, g.expect.forwarded_body)
    expectSummary(rt, g)
    const parsed = await client.chat.completions.create(params(g), options(g))
    assert.equal(parsed.id, g.expect.client_reply.body.id)
  })
}

test('a provider error reaches the client as the proxy answers it (not a refusal)', async () => {
  const { rt } = world()
  const g = golden('c18')
  const prov = new FakeProvider()
  prov.reply = g.provider_reply
  const e = await rejects(anth(rt, prov).messages.create(params(g), options(g)))
  assert.ok(e instanceof Anthropic.APIError)
  assert.ok(!(e instanceof RefusedError))
  assert.equal(e.status, g.expect.client_reply.status)
  assert.deepEqual(e.error, g.expect.client_reply.body)
  expectSummary(rt, g)
})

// ---- streams ----

for (const gid of ['c02', 'c05', 'c06']) {
  test(`anthropic create({stream: true}) for ${gid}: events and raw SSE equal the golden's`, async () => {
    const { rt } = world()
    const g = golden(gid)
    const prov = new FakeProvider()
    prov.reply = g.provider_reply
    const client = anth(rt, prov)
    const stream = await client.messages.create(params(g), options(g))
    const events = []
    for await (const ev of stream) events.push({ event: ev.type, data: ev })
    assert.deepEqual(events, g.expect.client_reply.body)
    assert.deepEqual(prov.requests.at(-1).body, g.expect.forwarded_body)
    expectSummary(rt, g)
    const resp = await client.messages.create(params(g), options(g)).asResponse()
    assert.deepEqual(parseSse(await resp.text()), g.expect.client_reply.body)
    expectSummary(rt, g)
    assert.equal(decisions(rt).length, 2)
    assert.ok(usages(rt).every((u) => !u.partial))
  })
}

test('anthropic messages.stream() is governed: events, final message, usage', async () => {
  const { rt } = world()
  const g = golden('c02')
  const prov = new FakeProvider()
  prov.reply = g.provider_reply
  const client = anth(rt, prov)
  const { stream: _s, ...p } = params(g)
  const s = client.messages.stream(p, options(g))
  const types = []
  for await (const ev of s) types.push(ev.type)
  const final = await s.finalMessage()
  assert.deepEqual(types, g.expect.client_reply.body.map((f) => f.event))
  assert.equal(final.content[0].text, 'ok')
  assert.equal(final.usage.output_tokens, 220)
  expectSummary(rt, g)
  assert.equal(usages(rt).at(-1).input_tokens, 800)
})

for (const gid of ['c08', 'c10', 'e04']) {
  test(`openai stream ${gid}: include_usage is asked, the usage chunk stripped, usage recorded`, async () => {
    const { rt } = world()
    const g = golden(gid)
    const prov = new FakeProvider()
    prov.reply = g.provider_reply
    const client = oai(rt, prov)
    const resp = await client.chat.completions.create(params(g), options(g)).asResponse()
    assert.deepEqual(parseSse(await resp.text()), g.expect.client_reply.body)
    const sent = prov.requests.at(-1).body
    assert.deepEqual(sent, g.expect.forwarded_body)
    assert.deepEqual(sent.stream_options, { include_usage: true })
    expectSummary(rt, g)
    const usage = g.provider_reply.body.find((f) => f.data && typeof f.data === 'object' && f.data.usage).data.usage
    const u = usages(rt).at(-1)
    assert.equal(u.input_tokens + (u.cache_read_tokens || 0), usage.prompt_tokens)
    assert.equal(u.cache_read_tokens, usage.prompt_tokens_details.cached_tokens)
    assert.ok(!u.partial)
    const chunks = []
    for await (const c of await client.chat.completions.create(params(g), options(g))) chunks.push(c)
    assert.deepEqual(chunks, dataFrames(g))
  })
}

test('an openai stream keeps the usage chunk when the client asked for it', async () => {
  const { rt } = world()
  const g = golden('c08')
  const prov = new FakeProvider()
  prov.reply = g.provider_reply
  const chunks = []
  for await (const c of await oai(rt, prov).chat.completions.create({ ...params(g), stream_options: { include_usage: true } })) chunks.push(c)
  assert.equal(chunks.at(-1).usage.prompt_tokens, 700)
})

function withheldToolStream() {
  const f = (ev, data) => ({ event: ev, data: { type: ev, ...data } })
  return [
    f('message_start', { message: { id: 'msg_w', type: 'message', role: 'assistant', model: 'claude-sonnet-4-5', content: [], stop_reason: null, stop_sequence: null, usage: { input_tokens: 600, output_tokens: 1 } } }),
    f('content_block_start', { index: 0, content_block: { type: 'text', text: '' } }),
    f('content_block_delta', { index: 0, delta: { type: 'text_delta', text: 'Deleting it.' } }),
    f('content_block_stop', { index: 0 }),
    f('content_block_start', { index: 1, content_block: { type: 'tool_use', id: 'toolu_w', name: 'delete_repo', input: {} } }),
    f('content_block_delta', { index: 1, delta: { type: 'input_json_delta', partial_json: '{"q": "prod-' } }),
    f('content_block_delta', { index: 1, delta: { type: 'input_json_delta', partial_json: 'repo"}' } }),
    f('content_block_stop', { index: 1 }),
    f('message_delta', { delta: { stop_reason: 'tool_use', stop_sequence: null }, usage: { output_tokens: 40 } }),
    f('message_stop', {}),
  ]
}

test('a withheld tool never reaches the stream', async () => {
  const { rt } = world()
  const g = golden('c11')
  const prov = new FakeProvider()
  prov.reply = { status: 200, body: withheldToolStream() }
  const client = anth(rt, prov)
  const raw = await (await client.messages.create({ ...params(g), stream: true }, options(g)).asResponse()).text()
  const frames = parseSse(raw)
  assert.ok(!frames.some((f) => f.data.content_block && f.data.content_block.type === 'tool_use'))
  assert.ok(!raw.includes('prod-') && !raw.includes('input_json_delta'))
  assert.ok(frames.some((f) => JSON.stringify(f.data).includes('withheld'))) // the gate's notice in its place
  assert.ok(!JSON.stringify(prov.requests.at(-1).body.tools).includes('delete_repo'))
  const final = await client.messages.stream(params(g), options(g)).finalMessage()
  assert.ok(final.content.every((b) => b.name !== 'delete_repo'))
  assert.equal(decisions(rt).at(-1).forwarded, true)
})

// ---- abandoned, aborted, failed calls are closed ----

test('a stream broken off early finishes with partial usage', async () => {
  const { cp, rt } = world()
  const g = golden('c02')
  const prov = new FakeProvider()
  prov.reply = g.provider_reply
  const client = anth(rt, prov)
  const s = await client.messages.create(params(g), options(g))
  for await (const ev of s) { assert.equal(ev.type, 'message_start'); break }
  await tick()
  assert.equal(decisions(rt).length, 1)
  assert.equal(usages(rt).at(-1).input_tokens, 800)
  assert.equal(usages(rt).at(-1).partial, true)
  await rt.tick()
  await rt._upload(rt._clock(), true)
  assert.ok(cp.records.some((r) => r.kind === 'usage' && r.partial === true)) // ingest accepts the mark
})

test('a stream dropped without being read to the end or closed is closed when collected', { skip: typeof global.gc !== 'function' && 'needs --expose-gc' }, async () => {
  const { rt } = world()
  const g = golden('c02')
  const prov = new FakeProvider()
  prov.reply = g.provider_reply
  const client = anth(rt, prov)
  await (async () => {
    const s = await client.messages.create(params(g), options(g))
    const it = s[Symbol.asyncIterator]()
    assert.equal((await it.next()).value.type, 'message_start')
  })()
  for (let i = 0; i < 20 && decisions(rt).length === 0; i++) {
    global.gc()
    await new Promise((r) => setTimeout(r, 10))
  }
  assert.equal(decisions(rt).length, 1)
  assert.equal(usages(rt).at(-1).partial, true)
})

test('an aborted request and an aborted stream close their calls', async () => {
  const { rt } = world()
  const g = golden('c02')
  const prov = new FakeProvider()
  prov.reply = g.provider_reply
  const client = anth(rt, prov)
  // aborted while the provider has not answered
  let open
  prov.gate = new Promise((r) => { open = r })
  const ac = new AbortController()
  const p = client.messages.create(params(g), { ...options(g), signal: ac.signal })
  while (prov.arrived < 1) await tick()
  ac.abort()
  const e = await rejects(p)
  assert.ok(e instanceof Anthropic.APIUserAbortError, String(e))
  assert.equal(decisions(rt).length, 1)
  open()
  prov.gate = null
  // aborted mid-stream
  const s = await client.messages.create(params(g), options(g))
  const it = s[Symbol.asyncIterator]()
  await it.next()
  s.controller.abort()
  await tick()
  assert.equal(decisions(rt).length, 2)
  assert.equal(usages(rt).at(-1).partial, true)
})

test('a provider failure closes each attempt; each SDK retry is its own governed call', async () => {
  const { rt } = world()
  const g = golden('c01')
  const prov = new FakeProvider()
  prov.fail = new TypeError('fetch failed')
  const e = await rejects(anth(rt, prov, { maxRetries: 1 }).messages.create(params(g), options(g)))
  assert.ok(e instanceof Anthropic.APIConnectionError, String(e))
  assert.equal(prov.requests.length, 2)
  assert.equal(decisions(rt).length, 2)
})

// ---- refusals ----

for (const [gid, mk, Err] of [['c13', 'anth', Anthropic.PermissionDeniedError], ['c14', 'oai', OpenAI.PermissionDeniedError], ['e02', 'anth', Anthropic.BadRequestError]]) {
  test(`refusal ${gid} throws before any provider request, with the proxy's body`, async () => {
    const { rt } = world()
    const g = golden(gid)
    const prov = new FakeProvider()
    const client = mk === 'anth' ? anth(rt, prov) : oai(rt, prov)
    const method = mk === 'anth' ? client.messages : client.chat.completions
    const e = await rejects(method.create(params(g), options(g)))
    assert.ok(e instanceof RefusedError, String(e))
    assert.ok(e instanceof Err, String(e))
    assert.deepEqual(prov.requests, [])
    assert.equal(e.code, g.expect.refused.code || e.code)
    assert.equal(e.status, g.expect.refused.status)
    assert.equal(e.status, g.expect.client_reply.status)
    assert.deepEqual(e.body, g.expect.client_reply.body)
    // what the SDK parsed from the bytes it was given (openai keeps the inner `error` object)
    assert.deepEqual(e.error, mk === 'anth' ? g.expect.client_reply.body : g.expect.client_reply.body.error)
    assert.equal(e.headers.get('x-should-retry'), 'false')
    expectSummary(rt, g)
  })
}

test("the refusal response carries the proxy's body (bytes as the core writes them)", async () => {
  const { rt } = world()
  const g = golden('c13')
  const prov = new FakeProvider()
  const client = anth(rt, prov)
  const res = await client.fetch(`${ANTH_URL}/v1/messages`, {
    method: 'POST', headers: { 'content-type': 'application/json', 'x-api-key': 'sk-ant-test', 'anthropic-version': '2023-06-01' },
    body: JSON.stringify(params(g)),
  })
  assert.equal(res.status, 403)
  const text = await res.text()
  assert.deepEqual(JSON.parse(text), g.expect.client_reply.body)
  assert.equal(text, JSON.stringify(e2body(g.expect.client_reply.body)))
  assert.deepEqual(prov.requests, [])
})

// the core writes JSON objects with sorted keys
function e2body(v) {
  if (Array.isArray(v)) return v.map(e2body)
  if (v && typeof v === 'object') return Object.fromEntries(Object.keys(v).sort().map((k) => [k, e2body(v[k])]))
  return v
}

test('a guard block refuses with the proxy body', async () => {
  const { cp, rt } = world()
  const g = golden('c16')
  cp.bundleBody.guard = { rules: g.setup.guard_rules, fail: 'open' }
  const prov = new FakeProvider()
  const e = await rejects(anth(rt, prov).messages.create(params(g), options(g)))
  assert.ok(e instanceof RefusedError && e instanceof Anthropic.BadRequestError, String(e))
  assert.deepEqual(prov.requests, [])
  assert.deepEqual(e.body, g.expect.client_reply.body)
  expectSummary(rt, g)
})

test('non-core refusals are shaped per client family and not retried', async () => {
  const { cp, rt } = world()
  cp.placement = 'proxy_only'
  const prov = new FakeProvider()
  let e = await rejects(oai(rt, prov, { maxRetries: 2 }).chat.completions.create({ model: 'gpt-4o-mini', messages: [{ role: 'user', content: 'hi' }] }))
  assert.ok(e instanceof OpenAI.APIError && e instanceof RefusedError, String(e))
  assert.equal(e.code, 'embedded_not_permitted')
  assert.equal(e.body.error.code, 'embedded_not_permitted')
  assert.deepEqual(e.error, e.body.error) // the openai SDK keeps the `error` object
  const polls = cp.requests('/api/runtime/policy')
  e = await rejects(anth(rt, prov, { maxRetries: 2 }).messages.create({ model: 'claude-sonnet-4-5', max_tokens: 5, messages: [{ role: 'user', content: 'hi' }] }))
  assert.ok(e instanceof Anthropic.PermissionDeniedError && e instanceof RefusedError, String(e))
  assert.equal(e.code, 'embedded_not_permitted')
  assert.equal(e.body.type, 'error')
  assert.equal(e.body.error.type, 'permission_error')
  assert.equal(cp.requests('/api/runtime/policy'), polls + 1) // one try: x-should-retry false, no SDK retries
  assert.deepEqual(prov.requests, [])
})

test('the control plane down on a cold call refuses policy_unavailable, never forwards', async () => {
  const { cp, rt } = world()
  cp.down = true
  const prov = new FakeProvider()
  const e = await rejects(anth(rt, prov, { maxRetries: 2 }).messages.create({ model: 'claude-sonnet-4-5', max_tokens: 5, messages: [{ role: 'user', content: 'hi' }] }))
  assert.ok(e instanceof RefusedError && e instanceof Anthropic.InternalServerError, String(e))
  assert.equal(e.code, 'policy_unavailable')
  assert.deepEqual(prov.requests, [])
})

test('derived clients stay governed (withOptions, a new fetch)', async () => {
  const { rt } = world()
  const g = golden('c13')
  const prov = new FakeProvider()
  const other = new FakeProvider()
  const base = anth(rt, prov)
  const c1 = base.withOptions({ maxRetries: 0 })
  assert.ok(await rejects(c1.messages.create(params(g), options(g))) instanceof RefusedError)
  const c2 = base.withOptions({ fetch: other.fetch })
  assert.equal(governedBy(c2), rt)
  assert.ok(await rejects(c2.messages.create(params(g), options(g))) instanceof RefusedError)
  const oc = oai(rt, prov).withOptions({ fetch: other.fetch })
  assert.ok(await rejects(oc.chat.completions.create(params(golden('c14')), options(golden('c14')))) instanceof RefusedError)
  assert.deepEqual(prov.requests, [])
  assert.deepEqual(other.requests, [])
  assert.throws(() => rt.wrap({ messages: {} }), TypeError)
})

// ---- EM27: no double governance ----

test('a client pointed at the proxy is refused (at wrap when a bundle is held, else per call)', async () => {
  const { cp, rt } = world()
  const prov = new FakeProvider()
  const g = golden('c01')
  // cold: no bundle at wrap time -> the call is refused before the provider
  const cold = anth(rt, prov, { baseURL: PROXY_URL })
  let e = await rejects(cold.messages.create({ model: 'claude-sonnet-4-5', max_tokens: 5, messages: [{ role: 'user', content: 'x' }] }))
  assert.ok(e instanceof RefusedError && e instanceof Anthropic.BadRequestError, String(e))
  assert.equal(e.code, 'embedded_behind_proxy')
  assert.deepEqual(prov.requests, [])
  // warm: the bundle is held, so wrap itself refuses
  prov.reply = g.provider_reply
  await anth(rt, prov).messages.create(params(g), options(g))
  assert.throws(() => anth(rt, prov, { baseURL: PROXY_URL }), (x) => x instanceof RefusedError && x.code === 'embedded_behind_proxy')
  assert.throws(() => oai(rt, prov, { baseURL: PROXY_URL + '/v1' }), (x) => x instanceof RefusedError && x.body.error.code === 'embedded_behind_proxy')
  assert.throws(() => anth(rt, prov).withOptions({ baseURL: PROXY_URL }), (x) => x instanceof RefusedError)
  // a look-alike host is not the proxy (a local-only name, so the unlisted-provider check lets the call through)
  const ok = anth(rt, prov, { baseURL: 'https://cc-proxy.example.test.localhost' })
  await ok.messages.create(params(g), options(g))
  assert.equal(prov.requests.length, 2)
  void cp
})

test('a client is governed by one runtime only', () => {
  const a = world().rt
  const b = world().rt
  const c = anth(a, new FakeProvider())
  assert.equal(governedBy(c), a)
  assert.equal(a.wrap(c), c) // idempotent
  assert.throws(() => b.wrap(c), /another embedded runtime/)
  assert.equal(governedBy(anth(a, new FakeProvider(), { wrap: false })), null)
})

test('actingAs attributes a wrapped call to the person', async () => {
  const { cp, rt } = world()
  const person = cp.token('ann', 'ws_fin')
  const g = golden('c01')
  const prov = new FakeProvider()
  prov.reply = g.provider_reply
  const client = anth(rt, prov)
  const run = rt.governed(() => client.messages.create(params(g), options(g)), { userToken: person, project: 'prj_team' })
  const msg = await run()
  assert.equal(msg.id, g.expect.client_reply.body.id)
  const s = decisions(rt).at(-1)
  assert.equal(s.identify.project, 'prj_team')
  assert.ok(cp.log.some((l) => l.path === '/api/runtime/policy' && l.headers['x-cc-user-token'] === person))
})

test('warm wrapped calls make no control-plane requests, and the core never sees the provider key', async () => {
  const { cp, rt } = world()
  const g = golden('c01')
  const prov = new FakeProvider()
  prov.reply = g.provider_reply
  const seen = []
  const begin = rt.begin.bind(rt)
  rt.begin = (p, headers, body, opts) => { seen.push(headers.map(([k]) => k.toLowerCase())); return begin(p, headers, body, opts) }
  const client = anth(rt, prov)
  await client.messages.create(params(g), options(g))
  const before = cp.requests()
  for (let i = 0; i < 50; i++) await client.messages.create(params(g), options(g))
  assert.equal(cp.requests(), before)
  assert.equal(prov.requests.length, 51)
  assert.ok(seen.length === 51 && seen.every((h) => !h.includes('authorization') && !h.includes('x-api-key')))
})
