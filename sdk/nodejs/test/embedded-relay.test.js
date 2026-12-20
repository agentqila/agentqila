'use strict'
// The Node loopback relay (embedded-relay.js; C3 R5 Task 8, FM16 / FM17): a real HTTP client (the Anthropic SDK, node:http)
// -> the relay -> a real HTTP fake upstream on an ephemeral loopback port that replays the scripted provider (fw-harness)
// or the proxy goldens. Mirrors python/tests/test_embedded_relay.py. Pinned:
//   - decisions, replies and SSE frames through the relay are the wrapped-SDK path's, frame by frame (a stream is not buffered);
//   - security: wrong / missing capability, foreign Host (rebinding), non-governed paths, smuggled X-CC-* headers, body cap,
//     concurrency cap, no chunked / encoded request bodies, loopback-only bind, no secret in any log line;
//   - a refused call reaches the upstream 0 times and is counted; governedTokens counts the core's usage answers;
//   - close() under load (in-flight requests finish, then the port is gone), idempotent.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const http = require('node:http')
const net = require('node:net')
const os = require('node:os')
const fs = require('node:fs')
const path = require('node:path')
const Anthropic = require('@anthropic-ai/sdk')
const { FakeControlPlane, GOLDENS } = require('./fake-control-plane')
const { FakeProvider, golden, parseSse } = require('./fake-provider')
const { Runtime } = require('../embedded')
const { Relay, BIND_HOST, MAX_BODY, MAX_IN_FLIGHT, CLOSE_WAIT_MS } = require('../embedded-relay')
const h = require('./fw-harness')
const { World, SCENARIOS } = h

const WORLD = JSON.parse(fs.readFileSync(path.join(GOLDENS, 'world.json'), 'utf8'))
const ENV = { CC_VAULT_KEY: WORLD.config.vault_key, CC_MODERATION_LEXICON: path.join(GOLDENS, WORLD.config.lexicon) }
const KEY = 'sk-ant-api03-RELAY-SECRET-KEY'

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))
const gate = () => { let open; const promise = new Promise((r) => { open = r }); return { promise, open } }
async function until(fn, ms = 20000) {
  const t = Date.now()
  while (!fn()) { if (Date.now() - t > ms) throw new Error('timeout'); await sleep(10) }
}
async function rejects(p) {
  try { await p } catch (e) { return e }
  assert.fail('did not reject')
}

// ---- worlds ----

/** A runtime over the goldens' world (no harness): for the golden replays. */
function gworld() {
  const cp = new FakeControlPlane()
  cp.bundleBody = { workspace_name: 'Finance', proxy_urls: ['https://cc-proxy.example.test'] }
  const rt = new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, background: false, environ: ENV })
  return { cp, rt }
}
const decisions = (rt) => rt._telemetry.filter(([, r]) => r.kind === 'decision').map(([, r]) => r.summary)

/** A real HTTP server on 127.0.0.1:<ephemeral> answering with `handler(url, init) -> Response` (a fetch). SSE replies
 * are written chunk by chunk. `hold`: a promise every request waits for; `afterFirst`: one an SSE reply waits for after
 * its first chunk. */
async function upstream(handler, { hold = null, afterFirst = null } = {}) {
  const up = { requests: [], arrived: 0 }
  const server = http.createServer(async (req, res) => {
    const chunks = []
    for await (const c of req) chunks.push(c)
    const raw = Buffer.concat(chunks)
    up.requests.push({ url: req.url, headers: req.headers, raw })
    up.arrived += 1
    if (hold) await hold
    const r = await handler(`http://127.0.0.1:${up.port}${req.url}`, { method: 'POST', headers: req.headers, body: raw })
    const headers = []
    r.headers.forEach((v, k) => { if (!['content-length', 'content-encoding', 'transfer-encoding'].includes(k)) headers.push([k, v]) })
    const sse = /text\/event-stream/.test(r.headers.get('content-type') || '')
    if (!sse) {
      const body = Buffer.from(await r.arrayBuffer())
      res.writeHead(r.status, [...headers, ['content-length', String(body.length)], ['connection', 'close']].flat())
      return res.end(body)
    }
    res.writeHead(r.status, [...headers, ['connection', 'close']].flat())
    let first = true
    for await (const c of r.body) {
      res.write(c)
      if (first) { first = false; up.firstSent = true; if (afterFirst) await afterFirst }
    }
    res.end()
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  up.port = server.address().port
  up.url = `http://127.0.0.1:${up.port}`
  up.close = async () => { server.closeAllConnections(); await new Promise((r) => server.close(r)) }
  return up
}

function goldenFetch(g) {
  const prov = new FakeProvider()
  prov.reply = g.provider_reply
  return prov.fetch
}

/** One raw request to the relay. `rest` is appended to `/<capability>` unless `abs` is a full path. */
function req(relay, { rest = '/v1/messages', abs = null, method = 'POST', headers = {}, body = Buffer.from('{}'), host = undefined, port = null } = {}) {
  const cap = relay.url.split('/').pop()
  return new Promise((resolve, reject) => {
    const hdrs = { 'content-type': 'application/json', 'x-api-key': KEY, 'anthropic-version': '2023-06-01', ...headers }
    if (body != null && !('content-length' in hdrs) && !('transfer-encoding' in hdrs)) hdrs['content-length'] = String(body.length)
    if (host !== undefined) hdrs.host = host
    const r = http.request({ host: '127.0.0.1', port: port || relay.port, path: abs !== null ? abs : `/${cap}${rest}`, method, headers: hdrs, agent: false }, (res) => {
      const chunks = []
      res.on('data', (c) => chunks.push(c))
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks), text: Buffer.concat(chunks).toString('utf8') }))
      res.on('error', reject)
    })
    r.on('error', reject)
    if (body != null) r.write(body)
    r.end()
  })
}

const goldenHeaders = (g) => Object.fromEntries((g.headers || []).map(([k, v]) => [k.toLowerCase(), v]))
const goldenBody = (g) => Buffer.from(JSON.stringify(g.request))

async function withRelay(fn, { rt, binding = null, handler = null, up = null, options = {}, upOptions = {} } = {}) {
  let cp
  if (!rt) { const w = gworld(); rt = w.rt; cp = w }
  const u = up || await upstream(handler || (async () => new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })), upOptions)
  const relay = await Relay.start(rt, binding, u.url, options)
  try { return await fn(relay, u, rt) } finally {
    await relay.close()
    await u.close()
    if (cp) await rt.close()
  }
}

// ---- the goldens through the relay: replies, frames, decisions ----

for (const gid of ['c01', 'c03', 'c04', 'c11', 'c17', 'c19', 'e01', 'e03', 'e06']) {
  test(`golden ${gid}: reply, forwarded body and decision are the proxy's`, () => {
    const g = golden(gid)
    return withRelay(async (relay, up, rt) => {
      const r = await req(relay, { headers: goldenHeaders(g), body: goldenBody(g) })
      assert.equal(r.status, g.expect.client_reply.status)
      assert.deepEqual(JSON.parse(r.text), g.expect.client_reply.body)
      assert.deepEqual(JSON.parse(up.requests.at(-1).raw), g.expect.forwarded_body)
      assert.deepEqual(decisions(rt).at(-1), JSON.parse(g.expect.decision_summary))
    }, { handler: goldenFetch(g) })
  })
}

test('a project header from the client is ignored (only the binding names a project)', () => {
  const g = golden('e05')
  return withRelay(async (relay, up, rt) => {
    const r = await req(relay, { headers: goldenHeaders(g), body: goldenBody(g) })
    assert.equal(r.status, 200)
    assert.equal(up.requests.at(-1).headers['x-cc-project'], undefined)
    const got = decisions(rt).at(-1).identify.project
    assert.equal(got, 'prj_personal_fin')
    assert.notEqual(got, JSON.parse(g.expect.decision_summary).identify.project)
  }, { handler: goldenFetch(g) })
})

test('a provider error is answered as the proxy does, and is not a refusal', () => {
  const g = golden('c18')
  return withRelay(async (relay, up, rt) => {
    const r = await req(relay, { headers: goldenHeaders(g), body: goldenBody(g) })
    assert.equal(r.status, g.expect.client_reply.status)
    assert.deepEqual(JSON.parse(r.text), g.expect.client_reply.body)
    assert.deepEqual(decisions(rt).at(-1), JSON.parse(g.expect.decision_summary))
    assert.equal(relay.refusals, 0)
  }, { handler: goldenFetch(g) })
})

for (const gid of ['c02', 'c05', 'c06']) {
  test(`golden ${gid}: stream frames are the proxy's`, () => {
    const g = golden(gid)
    return withRelay(async (relay, up, rt) => {
      const r = await req(relay, { headers: goldenHeaders(g), body: goldenBody(g) })
      assert.equal(r.status, 200)
      assert.match(r.headers['content-type'], /text\/event-stream/)
      assert.deepEqual(parseSse(r.text), g.expect.client_reply.body)
      assert.deepEqual(JSON.parse(up.requests.at(-1).raw), g.expect.forwarded_body)
      assert.deepEqual(decisions(rt).at(-1), JSON.parse(g.expect.decision_summary))
      assert.ok(relay.governedTokens > 0)
    }, { handler: goldenFetch(g) })
  })
}

test('a stream is not buffered: the first chunk arrives while the upstream withholds the rest', () => {
  const g = golden('c02')
  const g2 = gate()
  return withRelay(async (relay) => {
    const cap = relay.url.split('/').pop()
    const body = goldenBody(g)
    const chunks = []
    let firstAt = null
    await new Promise((resolve, reject) => {
      const r = http.request({ host: '127.0.0.1', port: relay.port, path: `/${cap}/v1/messages`, method: 'POST', agent: false,
        headers: { 'content-type': 'application/json', 'content-length': String(body.length), 'x-api-key': KEY, ...goldenHeaders(g) } }, (res) => {
        res.on('data', (c) => {
          chunks.push(c)
          if (firstAt === null) { firstAt = Date.now(); assert.equal(g2.open === null, false); setTimeout(() => g2.open(), 100) }
        })
        res.on('end', resolve)
        res.on('error', reject)
      })
      r.on('error', reject)
      r.end(body)
    })
    assert.ok(chunks.length > 0)
    assert.deepEqual(parseSse(Buffer.concat(chunks).toString('utf8')), g.expect.client_reply.body)
  }, { handler: goldenFetch(g), upOptions: { afterFirst: g2.promise } })
})

// ---- the harness scenarios: the relay and the wrapped SDK path decide the same ----

const relayClient = (relay) => new Anthropic({ apiKey: KEY, baseURL: relay.url, maxRetries: 0, logLevel: 'error' })
const call = (client, sc, extra = {}) => ({ model: h.ANTH_MODEL || 'claude-haiku-4-5', max_tokens: 256, messages: [{ role: 'user', content: sc.prompt }], ...extra, __client: client })
async function ask(client, sc, extra = {}) {
  const { __client, ...params } = call(client, sc, extra)
  return client.messages.create(params)
}
const dump = async (r) => {
  if (r && typeof r[Symbol.asyncIterator] === 'function') { const out = []; for await (const e of r) out.push(JSON.parse(JSON.stringify(e))); return out }
  return JSON.parse(JSON.stringify(r))
}

test('plain scenario decides like the SDK path; governedTokens is the scripted usage', async () => {
  const sc = SCENARIOS.plain
  const a = new World(sc)
  const b = new World(sc)
  const up = await upstream(b.fetch)
  const relay = await Relay.start(b.rt, null, up.url)
  try {
    const direct = await dump(await ask(a.anthropic(), sc))
    const via = await dump(await ask(relayClient(relay), sc))
    assert.deepEqual(via, direct)
    assert.deepEqual(b.decisions(), a.decisions())
    assert.equal(b.decisions().length, 1)
    assert.deepEqual(b.records({ kind: 'usage' }).map((r) => r.input_tokens), a.records({ kind: 'usage' }).map((r) => r.input_tokens))
    assert.equal(b.ungoverned().length, 0)
    assert.equal(relay.governedTokens, 52)
    assert.equal(relay.refusals, 0)
  } finally { await relay.close(); await up.close(); await a.close(); await b.close() }
})

test('a withheld tool is replaced by the reply gate like the SDK path (whole and streamed)', async () => {
  const sc = SCENARIOS.tool_withheld_by_reply_gate
  for (const stream of [false, true]) {
    const a = new World(sc)
    const b = new World(sc)
    const up = await upstream(b.fetch)
    const relay = await Relay.start(b.rt, b.binding(sc), up.url)
    try {
      const tools = h.toolSpecs(sc.tools, 'anthropic')
      const direct = await a.rt.actingAs({ userToken: a.person }, async () => dump(await ask(a.anthropic(), sc, { tools, stream })))
      const via = await dump(await ask(relayClient(relay), sc, { tools, stream }))
      assert.deepEqual(via, direct)
      assert.deepEqual(b.decisions(), a.decisions())
      const sent = JSON.parse(up.requests.at(-1).raw)
      assert.deepEqual(sent.tools.map((t) => t.name), sc.expect.forwarded_tools)
      assert.equal(b.ungoverned().length, 0)
    } finally { await relay.close(); await up.close(); await a.close(); await b.close() }
  }
})

test('a refused call reaches the upstream zero times and is counted', async () => {
  const sc = SCENARIOS.refused_model_call
  const a = new World(sc)
  const b = new World(sc)
  await a.applySetup(sc)
  await b.applySetup(sc)
  const up = await upstream(b.fetch)
  const relay = await Relay.start(b.rt, b.binding(sc), up.url)
  try {
    const e = await a.rt.actingAs({ userToken: a.person }, async () => rejects(ask(a.anthropic(), sc)))
    const r = await req(relay, { body: Buffer.from(JSON.stringify({ model: 'claude-haiku-4-5', max_tokens: 256, messages: [{ role: 'user', content: sc.prompt }] })) })
    assert.equal(r.status, e.status)
    assert.deepEqual(JSON.parse(r.text), e.body || e.error)
    assert.equal(r.headers['x-should-retry'], 'false')
    assert.equal(r.headers['x-cc-refused-status'], undefined)
    assert.equal(up.requests.length, 0)
    assert.equal(b.provider.requests.length, 0)
    assert.equal(relay.refusals, 1)
    assert.equal(relay.lastRefusal, 'budget_exhausted')
    assert.equal(relay.governedTokens, 0)
  } finally { await relay.close(); await up.close(); await a.close(); await b.close() }
})

test('a refusal keeps its real status (503 policy_unavailable), not the client-retry-safe one', async () => {
  const w = new World(SCENARIOS.plain)
  w.cp.down = true // no bundle can be had
  const up = await upstream(w.fetch)
  const relay = await Relay.start(w.rt, null, up.url)
  try {
    const r = await req(relay, { body: Buffer.from('{"model":"m","max_tokens":1,"messages":[]}') })
    assert.equal(r.status, 503)
    assert.equal(r.headers['x-should-retry'], 'false')
    assert.equal(r.headers['x-cc-refused-status'], undefined)
    assert.equal(up.requests.length, 0)
    assert.equal(relay.refusals, 1)
  } finally { await relay.close(); await up.close(); await w.close() }
})

test('the binding decides who the call is for, and the run id', async () => {
  const sc = SCENARIOS.plain
  const w = new World(sc)
  const up = await upstream(w.fetch)
  const relay = await Relay.start(w.rt, w.binding(sc, { userToken: w.person }), up.url)
  try {
    relay.bind({ run: 'fw_relay_run_1' })
    const r = await req(relay, { body: Buffer.from(JSON.stringify({ model: 'claude-haiku-4-5', max_tokens: 9, messages: [{ role: 'user', content: sc.prompt }] })) })
    assert.equal(r.status, 200)
    const recs = w.records({ kind: 'decision' })
    assert.equal(recs.length, 1)
    assert.equal(recs[0].run_id, 'fw_relay_run_1')
    assert.deepEqual(w.records({ kind: 'decision', person: true }), recs)
    assert.equal(w.records({ kind: 'decision', person: false }).length, 0)
  } finally { await relay.close(); await up.close(); await w.close() }
})

test('governedTokens per session', async () => {
  const w = new World()
  w.provider.push({ text: 'a', usage: { input: 100, output: 7 } }, { text: 'b', usage: { input: 5, output: 1 } })
  const up = await upstream(w.fetch)
  const relay = await Relay.start(w.rt, null, up.url)
  try {
    const b1 = Buffer.from(JSON.stringify({ model: 'claude-haiku-4-5', max_tokens: 9, messages: [{ role: 'user', content: 'q1' }] }))
    const b2 = Buffer.from(JSON.stringify({ model: 'claude-haiku-4-5', max_tokens: 9, messages: [{ role: 'user', content: 'q2' }] }))
    await req(relay, { body: b1, headers: { 'x-claude-code-session-id': 'sess-A' } })
    await req(relay, { body: b2, headers: { 'x-claude-code-session-id': 'sess-B' } })
    assert.equal(relay.tokensFor('sess-A'), 107)
    assert.equal(relay.tokensFor('sess-B'), 6)
    assert.equal(relay.governedTokens, 113)
    assert.equal(relay.tokensFor('other'), 0)
  } finally { await relay.close(); await up.close(); await w.close() }
})

// ---- security ----

test('the bind address is a constant loopback; nothing else can reach the port', () => withRelay(async (relay) => {
  assert.equal(BIND_HOST, '127.0.0.1')
  assert.equal(relay._server.address().address, '127.0.0.1')
  assert.ok(relay.url.startsWith(`http://127.0.0.1:${relay.port}/`))
  assert.equal(Relay.length, 3) // (rt, binding, upstream, options): no host parameter
  for (const [name, addrs] of Object.entries(os.networkInterfaces())) {
    for (const a of addrs) {
      if (a.internal || a.family !== 'IPv4') continue
      const e = await rejects(new Promise((resolve, reject) => {
        const s = net.connect({ host: a.address, port: relay.port }, () => { s.destroy(); resolve() })
        s.on('error', reject)
        s.setTimeout(2000, () => { s.destroy(); reject(new Error('timeout')) })
      }))
      assert.ok(e, `${name} ${a.address}`)
    }
  }
  const v6 = await rejects(new Promise((resolve, reject) => {
    const s = net.connect({ host: '::1', port: relay.port }, () => { s.destroy(); resolve() })
    s.on('error', reject)
    s.setTimeout(2000, () => { s.destroy(); reject(new Error('timeout')) })
  }))
  assert.ok(v6)
}))

test('the capability is 32 random bytes, unique per relay, and never printed', async () => {
  await withRelay(async (a) => {
    await withRelay(async (b) => {
      const ca = a.url.split('/').pop()
      const cb = b.url.split('/').pop()
      assert.notEqual(ca, cb)
      assert.equal(Buffer.from(ca, 'base64url').length, 32)
      for (const s of [String(a), JSON.stringify(a), require('node:util').inspect(a), `${a}`]) assert.ok(!s.includes(ca))
    })
  })
})

test('the capability is compared with timingSafeEqual', async () => {
  const crypto = require('node:crypto')
  const real = crypto.timingSafeEqual
  const seen = []
  crypto.timingSafeEqual = (x, y) => { seen.push([Buffer.from(x), Buffer.from(y)]); return real(x, y) }
  try {
    await withRelay(async (relay) => {
      await req(relay, { abs: `/${'A'.repeat(43)}/v1/messages` })
      assert.ok(seen.length >= 1)
      assert.equal(seen.at(-1)[1].toString(), relay.url.split('/').pop())
    })
  } finally { crypto.timingSafeEqual = real }
})

test('wrong or missing capability is 404 empty and nothing is forwarded', () => withRelay(async (relay, up) => {
  const cap = relay.url.split('/').pop()
  const variants = {
    wrong: `/${'A'.repeat(cap.length)}`, missing: '', prefix: `/${cap.slice(0, -1)}`, suffix: `/${cap}x`, empty: '/', other_case: `/${cap.split('').map((c) => (c === c.toLowerCase() ? c.toUpperCase() : c.toLowerCase())).join('')}`,
  }
  for (const [name, base] of Object.entries(variants)) {
    for (const p of ['/v1/messages', '/', '/anything']) {
      const r = await req(relay, { abs: base + p })
      assert.equal(r.status, 404, `${name} ${p}`)
      assert.equal(r.body.length, 0)
    }
  }
  assert.equal(up.requests.length, 0)
}))

test('a foreign Host is 404 empty (DNS rebinding); the loopback names pass', () => withRelay(async (relay, up) => {
  const bad = ['evil.example', `evil.example:${relay.port}`, '127.0.0.1', 'localhost', '127.0.0.1:1', `127.0.0.1.evil.example:${relay.port}`]
  for (const host of bad) {
    const r = await req(relay, { host })
    assert.equal(r.status, 404, host)
    assert.equal(r.body.length, 0)
  }
  assert.equal(up.requests.length, 0)
  for (const host of [`127.0.0.1:${relay.port}`, `localhost:${relay.port}`, `LOCALHOST:${relay.port}`]) assert.equal((await req(relay, { host })).status, 200, host)
}))

test('only governed paths and POST are forwarded', () => withRelay(async (relay, up) => {
  for (const rest of ['/v1/models', '/v1/messages/batches', '/v1/messages/', '/v1/messages/count_tokens/x', '/api/event_logging/batch', '/v1/oauth/token', '/v1/messages/../models', '//v1/messages', '/v1/Messages', '/v1/complete']) {
    const r = await req(relay, { rest })
    assert.equal(r.status, 404, rest)
    assert.equal(r.headers['x-should-retry'], 'false')
    const err = JSON.parse(r.text)
    assert.equal(err.type, 'error')
    assert.match(err.error.message, /unsupported_path/)
  }
  for (const method of ['GET', 'PUT', 'DELETE', 'PATCH']) {
    const r = await req(relay, { method, body: null })
    assert.equal(r.status, 404, method)
    assert.match(r.text, /unsupported_path/)
  }
  assert.equal(up.requests.length, 0)
}))

test('governed paths keep their query; count_tokens is forwarded', () => withRelay(async (relay, up) => {
  const r = await req(relay, { rest: '/v1/messages/count_tokens?beta=true', body: Buffer.from('{"model":"claude-sonnet-4-5","messages":[{"role":"user","content":"hi"}]}') })
  assert.equal(r.status, 200)
  assert.equal(up.requests.at(-1).url, '/v1/messages/count_tokens?beta=true')
}))

test('X-CC-* and hop-by-hop headers are not forwarded; the CLI auth headers are', async () => {
  const sc = SCENARIOS.plain
  const w = new World(sc)
  const up = await upstream(w.fetch)
  const relay = await Relay.start(w.rt, w.binding(sc, { userToken: w.person }), up.url)
  try {
    const r = await req(relay, {
      body: Buffer.from(JSON.stringify({ model: 'claude-haiku-4-5', max_tokens: 9, messages: [{ role: 'user', content: sc.prompt }] })),
      headers: { 'X-CC-Token': 'ccwt_smuggled', 'x-cc-conversation': 'fwsmuggled', 'X-CC-Run': 'fw_smuggled', Cookie: 'a=b', 'Proxy-Authorization': 'x',
        authorization: 'Bearer cli-oauth-token', 'anthropic-beta': 'b1,b2', Connection: 'keep-alive, X-Custom-Hop', 'X-Custom-Hop': '1', TE: 'trailers' },
    })
    assert.equal(r.status, 200)
    const sent = up.requests.at(-1).headers
    assert.deepEqual(Object.keys(sent).filter((k) => k.startsWith('x-cc-')), [])
    assert.equal(sent['x-api-key'], KEY)
    assert.equal(sent.authorization, 'Bearer cli-oauth-token')
    assert.equal(sent['anthropic-version'], '2023-06-01')
    assert.equal(sent['anthropic-beta'], 'b1,b2')
    for (const dropped of ['cookie', 'proxy-authorization', 'x-custom-hop', 'te']) assert.equal(sent[dropped], undefined, dropped)
    assert.notEqual(w.records({ kind: 'decision' }).at(-1).run_id, 'fw_smuggled')
    const bytes = w.sentBytes()
    assert.ok(!bytes.includes('ccwt_smuggled') && !bytes.includes('fwsmuggled'))
  } finally { await relay.close(); await up.close(); await w.close() }
})

test('bodies over the cap are 413 before they are read', () => withRelay(async (relay, up) => {
  const cap = relay.url.split('/').pop()
  const r = await new Promise((resolve, reject) => {
    const q = http.request({ host: '127.0.0.1', port: relay.port, path: `/${cap}/v1/messages`, method: 'POST', agent: false,
      headers: { 'content-length': String(MAX_BODY + 1), 'content-type': 'application/json' } }, (res) => {
      const chunks = []
      res.on('data', (c) => chunks.push(c))
      res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, text: Buffer.concat(chunks).toString() }))
    })
    q.on('error', reject)
    q.flushHeaders() // not one body byte is sent: the answer must not wait for it
  })
  assert.equal(r.status, 413)
  assert.equal(r.headers['x-should-retry'], 'false')
  assert.match(r.text, /request_too_large/)
  assert.equal(up.requests.length, 0)
  assert.equal(MAX_BODY, 32 * 1024 * 1024)
}))

test('chunked and encoded request bodies are refused', () => withRelay(async (relay, up) => {
  const chunked = await req(relay, { body: null, headers: { 'transfer-encoding': 'chunked' } }).catch((e) => e)
  void chunked
  const cap = relay.url.split('/').pop()
  const r = await new Promise((resolve, reject) => {
    const q = http.request({ host: '127.0.0.1', port: relay.port, path: `/${cap}/v1/messages`, method: 'POST', agent: false, headers: { 'content-type': 'application/json' } }, (res) => {
      const chunks = []
      res.on('data', (c) => chunks.push(c))
      res.on('end', () => resolve({ status: res.statusCode }))
    })
    q.on('error', reject)
    q.write('{')
    q.end('}') // no content-length: Node sends it chunked
  })
  assert.equal(r.status, 411)
  assert.equal((await req(relay, { headers: { 'content-encoding': 'gzip' } })).status, 415)
  assert.equal(up.requests.length, 0)
}))

test('more than 64 in flight is 503 relay_busy; strangers do not take slots; slots come back', async () => {
  const g = golden('c01')
  const hold = gate()
  await withRelay(async (relay, up) => {
    const body = goldenBody(g)
    const pending = Array.from({ length: MAX_IN_FLIGHT }, () => req(relay, { headers: goldenHeaders(g), body }))
    await until(() => relay._inflight === MAX_IN_FLIGHT)
    const r = await req(relay, { headers: goldenHeaders(g), body })
    assert.equal(r.status, 503)
    assert.match(r.text, /relay_busy/)
    assert.equal((await req(relay, { abs: '/nope/v1/messages' })).status, 404)
    hold.open()
    const done = await Promise.all(pending)
    assert.deepEqual(done.map((x) => x.status), Array(MAX_IN_FLIGHT).fill(200))
    assert.equal((await req(relay, { headers: goldenHeaders(g), body })).status, 200)
  }, { handler: goldenFetch(g), upOptions: { hold: hold.promise } })
})

test('upstream failures are 502 and leak nothing', async () => {
  const dead = net.createServer()
  await new Promise((r) => dead.listen(0, '127.0.0.1', r))
  const port = dead.address().port
  await new Promise((r) => dead.close(r))
  const { rt } = gworld()
  const relay = await Relay.start(rt, null, `http://127.0.0.1:${port}`)
  try {
    const r = await req(relay, { body: goldenBody(golden('c01')) })
    assert.equal(r.status, 502)
    assert.match(r.text, /upstream_unreachable/)
    assert.ok(!r.text.includes(KEY))
  } finally { await relay.close(); await rt.close() }
})

test('a proxy-URL upstream is refused by the runtime', async () => {
  const { rt } = gworld()
  const relay = await Relay.start(rt, null, 'https://cc-proxy.example.test')
  try {
    const r = await req(relay, { body: goldenBody(golden('c01')) })
    assert.ok(r.status >= 400)
    assert.equal(relay.refusals, 1)
    assert.equal(relay.lastRefusal, 'embedded_behind_proxy')
  } finally { await relay.close(); await rt.close() }
})

test('redirects are not followed', () => withRelay(async (relay) => {
  const r = await req(relay, { body: goldenBody(golden('c01')) })
  assert.equal(r.status, 307)
}, { handler: async () => new Response(null, { status: 307, headers: { location: 'http://127.0.0.1:9/x' } }) }))

test('bad upstreams and families are rejected at construction', () => {
  const { rt } = gworld()
  try {
    for (const bad of ['', 'ftp://x', 'https://u:p@api.anthropic.com', 'https://api.anthropic.com?x=1', 'api.anthropic.com']) {
      assert.throws(() => new Relay(rt, null, bad), TypeError, bad)
    }
    assert.throws(() => new Relay(rt, null, 'https://api.anthropic.com', { family: 'openai' }), TypeError)
  } finally { rt.close() }
})

test('nothing secret is logged', async () => {
  const lines = []
  const g = golden('c01')
  const cap = { v: '' }
  await withRelay(async (relay) => {
    cap.v = relay.url.split('/').pop()
    const body = { ...g.request, messages: [{ role: 'user', content: 'TOP-SECRET-BODY-MARKER' }] }
    await req(relay, { body: Buffer.from(JSON.stringify(body)), headers: { ...goldenHeaders(g), authorization: 'Bearer SECRET-BEARER' } })
    await req(relay, { abs: '/wrong-capability-guess/v1/messages' })
    await req(relay, { rest: '/v1/models' })
  }, { handler: goldenFetch(g), options: { logger: (l) => lines.push(l) } })
  const text = lines.join('\n')
  for (const secret of [cap.v, KEY, 'SECRET-BEARER', 'TOP-SECRET-BODY-MARKER', 'wrong-capability-guess']) assert.ok(!text.includes(secret), secret)
  assert.ok(lines.some((l) => /POST \/v1\/messages -> 200 in \d+ ms/.test(l)), text)
})

// ---- close ----

test('close is idempotent and frees the port', async () => {
  const { rt } = gworld()
  const up = await upstream(async () => new Response('{}', { status: 200 }))
  const relay = await Relay.start(rt, null, up.url)
  const port = relay.port
  const [c1, c2] = [relay.close(), relay.close()]
  assert.equal(c1, c2)
  await c1
  await relay.close()
  const e = await rejects(new Promise((resolve, reject) => { const s = net.connect({ host: '127.0.0.1', port }, () => { s.destroy(); resolve() }); s.on('error', reject) }))
  assert.ok(e)
  await up.close()
  await rt.close()
})

test('close under load lets in-flight requests finish, then stops', async () => {
  const g = golden('c01')
  const hold = gate()
  await withRelay(async (relay) => {
    const body = goldenBody(g)
    const pending = Array.from({ length: 8 }, () => req(relay, { headers: goldenHeaders(g), body }))
    await until(() => relay._inflight === 8)
    let closed = false
    const closing = relay.close().then(() => { closed = true })
    await sleep(400)
    assert.equal(closed, false) // waiting for the in-flight requests
    const e = await rejects(req(relay, { headers: goldenHeaders(g), body }))
    assert.ok(e) // and not accepting new ones
    hold.open()
    const done = await Promise.all(pending)
    await closing
    assert.deepEqual(done.map((x) => x.status), Array(8).fill(200))
  }, { handler: goldenFetch(g), upOptions: { hold: hold.promise } })
})

test('close gives in-flight requests five seconds, then cuts them', async () => {
  const g = golden('c01')
  const hold = gate()
  await withRelay(async (relay) => {
    const p = req(relay, { headers: goldenHeaders(g), body: goldenBody(g) }).then((r) => r.status, (e) => e.code || 'error')
    await until(() => relay._inflight === 1)
    const t0 = Date.now()
    await relay.close()
    const took = Date.now() - t0
    assert.ok(took >= CLOSE_WAIT_MS - 500 && took < CLOSE_WAIT_MS + 4000, `took ${took}`)
    const outcome = await p
    assert.notEqual(outcome, 200)
    hold.open()
  }, { handler: goldenFetch(g), upOptions: { hold: hold.promise } })
})
