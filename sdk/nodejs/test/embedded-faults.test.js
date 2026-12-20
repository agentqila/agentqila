'use strict'
// C3 R3 Task 11: fault and tamper tests for the Node embedded runtime against the fake control plane
// (test/fake-control-plane.js; bundles and leases signed and verified by the real Rust core). Mirrors
// python/tests/test_embedded_faults.py.
//
// Faults: control plane down from the start, down mid-run (pass until expiry, then refuse), slow (timeouts; the
// request path never waits on a refresh), 5xx / redirect / http off loopback, the lease route down on a budgeted
// workspace (budget_unavailable) and an unbudgeted one (pass), a full usage queue (records_backpressure), a missing
// binding or an old contract (refuse), placement switched to proxy_only mid-run (refused within 15 s).
// Tamper: a flipped byte, another install (iss), another credential (aud), a bundle re-used under another person's
// actingAs, expired / future iat, an unknown or removed kid, a replayed lease, an edited disk cache file, records naming
// another workspace / principal, revoked service principal and user tokens (EM11's bound). Plus: settlement after the
// usage is accepted, the bundle version on uploads, the owner-only disk cache, provider token endpoints.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const net = require('node:net')
const zlib = require('node:zlib')
const { execFileSync } = require('node:child_process')
const { FakeControlPlane, ISS } = require('./fake-control-plane')
const emb = require('../embedded')

const { Runtime, RefusedError, ControlClient } = emb

const PATH = '/v1/messages'
const HEADERS = { 'content-type': 'application/json' }
const BODY = JSON.stringify({ model: 'claude-sonnet-4-5', max_tokens: 10, messages: [{ role: 'user', content: 'hello there' }] })
const REPLY = JSON.stringify({
  id: 'msg_1', type: 'message', role: 'assistant', model: 'claude-sonnet-4-5', content: [{ type: 'text', text: 'hi' }],
  stop_reason: 'end_turn', usage: { input_tokens: 50, output_tokens: 20 },
})
const OTHER_SEED = 'ICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj8='

class Clock {
  constructor() { this.mono = 10_000; this.wall = Date.now() / 1000; this.m = () => this.mono; this.w = () => this.wall }
}

function make(cp, clock, opts = {}) {
  return new Runtime({ url: cp.url, credential: opts.token || cp.token(), workspace: 'ws_fin', transport: cp.transport, clock: clock.m, wall: clock.w, background: false, environ: {}, ...opts })
}

async function oneCall(rt, body = BODY, reply = REPLY) {
  const call = await rt.begin(PATH, HEADERS, body)
  const out = call.reply(200, reply)
  assert.ok(out.ok && out.refuse == null, JSON.stringify(out))
  call.close()
  return call
}

async function refused(rt, code) {
  try { await rt.begin(PATH, HEADERS, BODY) } catch (e) {
    assert.ok(e instanceof RefusedError, String(e && e.stack))
    if (code) assert.equal(e.code, code, JSON.stringify(rt.status().errors))
    return e
  }
  assert.fail('not refused')
}

const budgeted = (cp, limit = 10_000_000, enforce = 'block') => { cp.budget = { limit_micros: limit, warn_pct: 80, enforce } }

/** Every jittered delay at its longest (the bound must hold for the worst draw). */
function worstJitter(t) {
  const real = Math.random
  Math.random = () => 0 // the longest poll interval
  t.after(() => { Math.random = real })
}

function flip(token, at = 0.5) {
  let i = Math.floor(token.length * at)
  while (token[i] === '.') i += 1
  return token.slice(0, i) + (token[i] !== 'A' ? 'A' : 'B') + token.slice(i + 1)
}

// ---- faults ----

test('control plane down from the start refuses policy_unavailable', async () => {
  const cp = new FakeControlPlane()
  cp.down = true
  const rt = make(cp, new Clock())
  await rt.ready()
  const r = await refused(rt, 'policy_unavailable')
  assert.equal(r.status, 503)
  assert.deepEqual(rt.status().bundles, [])
})

test('down mid-run passes until expiry, then refuses', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  cp.down = true
  for (const step of [30, 30, 30, 29]) {
    clock.mono += step
    await rt.tick()
    await oneCall(rt)
  }
  clock.mono += 2
  await refused(rt, 'policy_unavailable')
  assert.ok(rt.status().errors.unreachable >= 1)
})

test('a slow control plane times out and refuses', async () => {
  const cp = new FakeControlPlane()
  const sockets = []
  const srv = net.createServer((s) => sockets.push(s)) // accepts, never answers
  await new Promise((r) => srv.listen(0, '127.0.0.1', r))
  try {
    const rt = new Runtime({ url: `http://127.0.0.1:${srv.address().port}`, credential: cp.token(), workspace: 'ws_fin', keys: cp.keys, iss: ISS, background: false, transport: emb.fetchTransportWith({ headersMs: 400, readMs: 400 }), environ: { CC_RUNTIME_ALLOW_LOOPBACK_HTTP: '1' } })
    const t0 = Date.now()
    await refused(rt, 'policy_unavailable')
    assert.ok(Date.now() - t0 < 3000)
    await rt.close()
  } finally {
    for (const s of sockets) s.destroy()
    await new Promise((r) => srv.close(r))
  }
})

test('a slow refresh never holds up the request path', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  rt._poll.nextAt = Infinity
  clock.mono += 61
  cp.delay['/api/runtime/policy'] = 1500
  const bg = rt.tick()
  await new Promise((r) => setTimeout(r, 100))
  const t0 = Date.now()
  for (let i = 0; i < 5; i++) await oneCall(rt)
  assert.ok(Date.now() - t0 < 500)
  await bg
  assert.equal(cp.requests('/api/runtime/policy'), 2)
})

for (const [status, error] of [[500, 'upstream_error'], [503, 'upstream_error'], [302, 'redirect_refused'], [307, 'redirect_refused']]) {
  test(`a ${status} on the policy route refuses policy_unavailable`, async () => {
    const cp = new FakeControlPlane()
    const rt = make(cp, new Clock())
    cp.broken['/api/runtime/policy'] = status
    const r = await refused(rt, 'policy_unavailable')
    assert.equal(r.status, 503)
    assert.equal(rt.status().errors[error], 1)
    delete cp.broken['/api/runtime/policy']
    await oneCall(rt)
  })
}

test('http off loopback is refused', () => {
  const cp = new FakeControlPlane()
  for (const url of ['http://cc.example.test', 'http://10.0.0.5:8080', 'http://[::2]:80']) {
    assert.throws(() => new Runtime({ url, credential: cp.token(), transport: cp.transport, background: false, environ: { CC_RUNTIME_ALLOW_LOOPBACK_HTTP: '1' } }), /runtime_url_invalid/)
  }
})

test('the lease route down refuses a budgeted workspace and passes an unbudgeted one', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  cp.broken['/api/runtime/lease'] = 'down'
  await oneCall(make(cp, clock))
  assert.equal(cp.requests('/api/runtime/lease'), 0)
  budgeted(cp)
  const rt = make(cp, clock)
  assert.equal((await refused(rt, 'budget_unavailable')).status, 503)
  cp.broken['/api/runtime/lease'] = 503
  clock.mono += 6
  await refused(rt, 'budget_unavailable')
  delete cp.broken['/api/runtime/lease']
  clock.mono += 6
  await oneCall(rt)
})

test('a full usage queue refuses new calls', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  cp.broken['/api/runtime/records'] = 503
  for (let i = 0; i < 3; i++) await oneCall(rt)
  clock.mono += 3
  await rt.tick() // the upload fails: usage waits in a retry batch and still counts
  assert.equal(rt.status().queues.retry_batches, 1)
  for (let i = 0; i < 50_000 - 3; i++) rt._usage.push([rt._group(null, 'ws_fin'), { kind: 'usage' }])
  assert.equal((await refused(rt, 'records_backpressure')).status, 503)
})

test('a missing binding or an old contract refuses', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const core = emb.loadEmbedded()
  assert.throws(() => make(cp, clock, { embedded: Object.assign(Object.create(core), { supported: false }) }), /unsupported_core/)
  // a core answering only older identity contracts does not speak the runtime's
  const old = new emb.Embedded({ ...core.native, identityContracts: () => [1, 2, 3] })
  assert.equal(old.supported, false)
  // the binding goes away under a running runtime
  const rt = make(cp, clock)
  const real = rt._core
  rt._core = Object.assign(Object.create(real), { supported: false, openRuntime: (...a) => emb.Embedded.prototype.openRuntime.apply(Object.assign(Object.create(real), { supported: false }), a) })
  await refused(rt, 'invalid_bundle')
  assert.equal(rt.status().errors.unsupported_core, 1)
  // a bundle of an unknown format version is not opened
  cp.bundleFields = { v: 2 }
  await refused(make(cp, clock), 'invalid_bundle')
})

test('placement switched to proxy_only is refused within 15 s', async (t) => {
  worstJitter(t)
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  await rt.tick() // a poll at t0
  cp.placement = 'proxy_only'
  cp.authEpoch = 2
  clock.mono += 14.9
  await rt.tick()
  await oneCall(rt)
  clock.mono += 0.1
  await rt.tick()
  assert.equal((await refused(rt, 'embedded_not_permitted')).status, 403)
})

// ---- tamper: bundles ----

for (const at of [0.1, 0.5, 0.97]) {
  test(`a flipped byte (at ${at}) is refused`, async () => {
    const cp = new FakeControlPlane()
    cp.tamper = (t) => flip(t, at)
    const rt = make(cp, new Clock())
    await refused(rt, 'invalid_bundle')
    assert.deepEqual(rt.status().bundles, [])
  })
}

for (const [name, why] of [['iss', 'wrong_issuer'], ['aud', 'wrong_audience'], ['past', 'bundle_expired'], ['future', 'bundle_expired']]) {
  test(`a bundle with the wrong ${name} is refused (${why})`, async () => {
    const cp = new FakeControlPlane()
    const now = Math.trunc(cp.now())
    cp.bundleFields = { iss: { iss: 'inst_other' }, aud: { aud: ['tok_someone_else'] }, past: { iat: now - 400 }, future: { iat: now + 400 } }[name]
    const rt = make(cp, new Clock())
    await refused(rt, 'invalid_bundle')
    assert.equal(rt.status().errors[why], 1, JSON.stringify(rt.status().errors))
  })
}

test('audience is an exact set', async () => {
  const cp = new FakeControlPlane()
  const tok = cp.token()
  cp.bundleFields = { aud: [cp.tokenId(tok), 'tok_extra'] }
  await refused(make(cp, new Clock(), { token: tok }), 'invalid_bundle')
})

test("a bundle reused for another person under actingAs is refused", async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  const bob = cp.token('bob', 'ws_fin')
  const ann = cp.token('ann', 'ws_fin')
  await rt.actingAs({ userToken: bob }, () => oneCall(rt))
  const bobs = cp.served.at(-1)
  cp.tamper = () => bobs
  await rt.actingAs({ userToken: ann }, () => refused(rt, 'invalid_bundle'))
  assert.equal(rt.status().errors.wrong_audience, 1)
  cp.tamper = null
  await oneCall(rt)
  const own = cp.served.at(-1)
  cp.tamper = () => own
  await rt.actingAs({ userToken: ann }, () => refused(rt, 'invalid_bundle'))
})

test('an unknown kid is refused after one key refetch; pinned keys are never refetched', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  cp.signSeed = OTHER_SEED
  const rt = make(cp, clock)
  await refused(rt, 'invalid_bundle')
  assert.equal(cp.requests('/api/runtime/keys'), 2)
  assert.ok(rt.status().errors.unknown_key >= 1)
  const pinned = make(cp, clock, { keys: cp.keys, iss: ISS })
  await refused(pinned, 'invalid_bundle')
  assert.equal(cp.requests('/api/runtime/keys'), 2)
})

test('a removed kid is refused after a rotation', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  const next = cp.keyOf(OTHER_SEED)
  cp.published = [next]
  cp.signSeed = OTHER_SEED
  cp.authEpoch = 2
  clock.mono += 61
  await rt.tick()
  await oneCall(rt)
  assert.deepEqual(rt._keys, [next])
  cp.signSeed = null
  cp.authEpoch = 3
  clock.mono += 61
  await rt.tick()
  assert.deepEqual(rt.status().bundles, [])
  await refused(rt, 'invalid_bundle')
  await refused(make(cp, clock), 'invalid_bundle')
})

test('an older-epoch bundle is refused', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  cp.authEpoch = 3
  await rt.tick()
  cp.bundleEpoch = [2, 1]
  clock.mono += 121
  await refused(rt, 'policy_unavailable')
  assert.equal(rt.status().errors.bundle_older_than_epoch, 1)
})

// ---- tamper: leases ----

test('a replayed lease cannot outlive its signed life', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  budgeted(cp)
  const tok = cp.token()
  await oneCall(make(cp, clock, { token: tok }))
  const aLease = cp.servedLeases.at(-1)
  cp.leaseTamper = () => aLease
  const t0 = Date.now() / 1000
  cp.now = () => t0 + 40
  const b = make(cp, clock, { token: tok })
  await oneCall(b)
  assert.ok(b.status().bundles[0].lease.ttl_left_s <= 20.5)
  cp.now = () => t0 + 61
  const c = make(cp, clock, { token: tok })
  await refused(c, 'budget_unavailable')
  assert.equal(c.status().errors.bundle_expired, 1)
})

test('a tampered lease is never installed', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  cp.leaseTamper = (t) => flip(t)
  await refused(make(cp, new Clock()), 'budget_unavailable')
})

// ---- tamper: the disk cache ----

test('an edited disk cache file can neither widen nor extend', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const tok = cp.token()
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cc-emb-faults-'))
  const d = path.join(dir, 'runtime')
  try {
    await oneCall(make(cp, clock, { token: tok, diskCacheDir: d, keys: cp.keys, iss: ISS }))
    const [name] = fs.readdirSync(d).filter((f) => f.startsWith('node-bundle-'))
    const f = path.join(d, name)
    const good = JSON.parse(fs.readFileSync(f, 'utf8'))
    fs.writeFileSync(f, JSON.stringify({ ...good, ttl_s: 100_000 }))
    clock.mono += 100
    const b = make(cp, clock, { token: tok, diskCacheDir: d, keys: cp.keys, iss: ISS })
    await oneCall(b)
    assert.equal(cp.requests('/api/runtime/policy'), 1)
    assert.equal(b.status().bundles[0].ttl_left_s, 20)
    clock.mono += 21
    await oneCall(make(cp, clock, { token: tok, diskCacheDir: d, keys: cp.keys, iss: ISS }))
    assert.equal(cp.requests('/api/runtime/policy'), 2)
    const again = JSON.parse(fs.readFileSync(f, 'utf8'))
    fs.writeFileSync(f, JSON.stringify({ ...again, bundle: flip(again.bundle) }))
    await oneCall(make(cp, clock, { token: tok, diskCacheDir: d, keys: cp.keys, iss: ISS }))
    assert.equal(cp.requests('/api/runtime/policy'), 3)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

// ---- tamper: records ----

test('records naming another workspace, principal or chain are refused', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const tok = cp.token()
  const rt = make(cp, clock, { token: tok })
  await oneCall(rt)
  await rt.close()
  const usage = cp.records.find((r) => r.kind === 'usage')
  const accepted = cp.records.length
  const client = new ControlClient(cp.url, cp.transport, 'node/0', 'test')
  const send = (recs) => client.records(tok, null, client.hostHeaders('host_' + Date.now().toString(36) + 'abcd'), String(Math.random()).slice(2), zlib.gzipSync(Buffer.from(JSON.stringify(recs))))
  const out = await send([{ ...usage, request_id: 'r1', workspace: 'ws_other' }, { ...usage, request_id: 'r2', principal: 'bob' },
    { ...usage, request_id: 'r3', chain: ['bob'] }, { ...usage, request_id: 'r4', org: 'org_other' }])
  assert.equal(out.accepted, 0)
  assert.equal(out.refused, 4)
  assert.deepEqual([...new Set(out.refusals.map((r) => r.code))], ['record_scope_mismatch'])
  assert.equal(cp.records.length, accepted)
  assert.equal((await send([{ ...usage, request_id: 'r5', chain: ['ann', 'fin'] }])).refused, 1)
})

test('no content reaches an upload, on refusals and under actingAs', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  const ann = cp.token('ann', 'ws_fin')
  const marker = 'zebra-orchard-7731'
  const body = JSON.stringify({ model: 'claude-sonnet-4-5', max_tokens: 10, messages: [{ role: 'user', content: `${marker} numbers` }] })
  await rt.actingAs({ userToken: ann }, () => oneCall(rt, body, REPLY.replace('"hi"', `"${marker} reply"`)))
  await rt.actingAs({ project: 'prj_not_mine' }, async () => {
    await assert.rejects(rt.begin(PATH, HEADERS, body), RefusedError)
  })
  await rt.close()
  const sent = cp.batches.map((b) => b.raw.toString('utf8')).join('')
  assert.ok(cp.batches.length && !sent.includes(marker) && !sent.includes(ann))
})

// ---- revocation (EM11's bound) ----

test('a revoked user token stops within 15 s', async (t) => {
  worstJitter(t)
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  const ann = cp.token('ann', 'ws_fin')
  await rt.actingAs({ userToken: ann }, () => oneCall(rt))
  await rt.tick()
  cp.revoked.add(ann)
  cp.authEpoch += 1
  clock.mono += 15
  await rt.tick()
  await rt.actingAs({ userToken: ann }, () => refused(rt, 'policy_unavailable'))
  await oneCall(rt)
})

test('a revoked service principal token stops within 15 s', async (t) => {
  worstJitter(t)
  const cp = new FakeControlPlane()
  const clock = new Clock()
  cp.sp.set('app', ['s3cret-value', 'fin', 'ws_fin'])
  const rt = new Runtime({ url: cp.url, credential: { clientId: 'app', clientSecret: 's3cret-value', workspace: 'ws_fin' }, workspace: 'ws_fin', transport: cp.transport, clock: clock.m, wall: clock.w, background: false, environ: {} })
  await oneCall(rt)
  await rt.tick()
  for (const tok of cp.tokens.keys()) cp.revoked.add(tok)
  cp.sp.clear()
  clock.mono += 15
  await rt.tick()
  assert.deepEqual(rt.status().bundles, [])
  await refused(rt, 'policy_unavailable')
})

test('revocation while unreachable is bound by the bundle TTL', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const tok = cp.token()
  const rt = make(cp, clock, { token: tok })
  await oneCall(rt)
  cp.revoked.add(tok)
  cp.down = true
  clock.mono += 119
  await rt.tick()
  await oneCall(rt)
  clock.mono += 1
  await refused(rt, 'policy_unavailable')
  cp.down = false
  clock.mono += 10
  await refused(rt, 'policy_unavailable')
})

// ---- settlement order, bundle version, disk cache permissions ----

test('a lease is settled only after the usage naming it is uploaded', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const order = []
  const realLease = cp.lease.bind(cp)
  const realRecords = cp.recordsRoute.bind(cp)
  cp.lease = (caller, h, body) => { order.push(body.op === 'settle' ? `settle:${body.lease_id}` : 'grant'); return realLease(caller, h, body) }
  cp.recordsRoute = (caller, h, body) => {
    const out = realRecords(caller, h, body)
    if (out.status === 200) {
      const ids = [...new Set(JSON.parse(zlib.gunzipSync(body)).filter((r) => r.kind === 'usage').map((r) => r.lease_id))].sort()
      order.push(`records:${ids.join(',')}`)
    }
    return out
  }
  budgeted(cp)
  const rt = make(cp, clock)
  rt._poll.nextAt = Infinity
  await oneCall(rt)
  const first = [...cp.leases.keys()][0]
  clock.mono += 31
  rt._lastUpload = clock.mono
  await rt.tick()
  assert.ok(order.includes(`settle:${first}`), order.join(' '))
  assert.ok(order.indexOf(`records:${first}`) >= 0 && order.indexOf(`records:${first}`) < order.indexOf(`settle:${first}`), order.join(' '))
  await oneCall(rt)
  const second = rt._held.get('').lease.leaseId
  cp.broken['/api/runtime/records'] = 503
  clock.mono += 31
  rt._lastUpload = clock.mono
  await rt.tick()
  assert.ok(!cp.settled.includes(second))
  await rt.close()
  assert.ok(!cp.settled.includes(second))
})

test('record uploads carry the bundle version', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  cp.policyVersion = 7
  const rt = make(cp, clock)
  const ann = cp.token('ann', 'ws_fin')
  await oneCall(rt)
  cp.policyVersion = 9
  await rt.actingAs({ userToken: ann }, () => oneCall(rt))
  await rt.close()
  const sent = {}
  for (const x of cp.log) if (x.path === '/api/runtime/records') sent[x.headers['x-cc-user-token'] !== undefined] = x.headers['x-cc-bundle-version']
  assert.deepEqual(sent, { false: '7', true: '9' })
})

test('the disk cache is owner-only on every platform', async () => {
  const cp = new FakeControlPlane()
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cc-emb-acl-'))
  const d = path.join(dir, 'runtime')
  try {
    await oneCall(make(cp, new Clock(), { diskCacheDir: d }))
    const [name] = fs.readdirSync(d).filter((f) => f.startsWith('node-bundle-'))
    const f = path.join(d, name)
    if (process.platform !== 'win32') {
      assert.equal(fs.statSync(d).mode & 0o777, 0o700)
      assert.equal(fs.statSync(f).mode & 0o777, 0o600)
      return
    }
    for (const target of [d, f]) {
      const aces = execFileSync('icacls', [target], { encoding: 'utf8' }).split(/\r?\n/).filter((l) => l.includes(':(')).map((l) => (l.startsWith(target) ? l.slice(target.length) : l).trim())
      assert.equal(aces.length, 1, aces.join('\n'))
      assert.ok(!aces[0].includes('(I)') && aces[0].includes('(F)'), aces[0])
      assert.ok(!/Everyone|Users|Authenticated|SYSTEM|Administrators/.test(aces[0]), aces[0])
    }
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('the disk cache is not written when its permissions cannot be set', async (t) => {
  const cp = new FakeControlPlane()
  const real = emb.internals.restrict
  emb.internals.restrict = () => false
  t.after(() => { emb.internals.restrict = real })
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cc-emb-acl-'))
  try {
    const rt = make(cp, new Clock(), { diskCacheDir: path.join(dir, 'runtime') })
    await oneCall(rt)
    assert.deepEqual(fs.readdirSync(path.join(dir, 'runtime')), [])
    assert.equal(rt.status().errors.disk_cache_acl, 1)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

// ---- provider token endpoints ----

test('provider token endpoints pass ungoverned; every other non-model path still refuses', async () => {
  const Anthropic = require('@anthropic-ai/sdk')
  const OpenAI = require('openai')
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  const seen = []
  const prov = async (url, init = {}) => {
    seen.push([String(init.method || 'GET'), String(url)])
    return new Response(JSON.stringify({ access_token: 'at', token_type: 'Bearer', expires_in: 3600 }), { status: 200, headers: { 'content-type': 'application/json' } })
  }
  const a = rt.wrap(new Anthropic({ apiKey: 'k', baseURL: 'https://api.anthropic.test', fetch: prov, maxRetries: 0 }))
  const policy = cp.requests('/api/runtime/policy')
  // token fetches pass only over https to the provider's own hosts
  const ok = await a.fetch('https://api.anthropic.com/v1/oauth/token', { method: 'POST', body: '{"grant_type":"refresh_token"}', headers: { 'content-type': 'application/json' } })
  assert.equal(ok.status, 200)
  assert.deepEqual(seen, [['POST', 'https://api.anthropic.com/v1/oauth/token']])
  assert.equal(cp.requests('/api/runtime/policy'), policy)
  for (const [method, url] of [['GET', 'https://api.anthropic.com/v1/oauth/token'], ['POST', 'https://api.anthropic.com/v1/oauth/token/extra'],
    ['POST', 'https://api.anthropic.com/v1/oauth/tokens'], ['POST', 'https://api.anthropic.com/v1/oauth/token?x=1'],
    ['GET', 'https://api.anthropic.test/v1/models'], ['POST', 'https://auth.openai.com/oauth/token'],
    ['POST', 'https://api.anthropic.test/v1/oauth/token'], ['POST', 'http://api.anthropic.com/v1/oauth/token'],
    ['POST', 'https://anthropic.com.evil.test/v1/oauth/token'], ['POST', 'https://notanthropic.com/v1/oauth/token']]) {
    const r = await a.fetch(url, { method, body: method === 'GET' ? undefined : '{}' })
    assert.ok(r.status >= 400, `${method} ${url}`)
  }
  assert.equal(seen.length, 1)
  const o = rt.wrap(new OpenAI({ apiKey: 'k', baseURL: 'https://api.openai.test/v1', fetch: prov, maxRetries: 0 }))
  assert.equal((await o.fetch('https://auth.openai.com/oauth/token', { method: 'POST', body: 'grant_type=x' })).status, 200)
  assert.equal(seen.length, 2)
  for (const url of ['https://api.openai.test/v1/oauth/token', 'http://auth.openai.com/oauth/token',
    'https://auth.openai.com.evil.test/oauth/token', 'https://auth.openai.com/v1/oauth/token']) {
    assert.ok((await o.fetch(url, { method: 'POST', body: '{}' })).status >= 400, url)
  }
  assert.equal(seen.length, 2)
})

// ---- final review: poison batches, open calls, single-flight grants, retries ----

const usageLeases = (cp) => new Set(cp.batches.flatMap((b) => b.records.filter((r) => r.kind === 'usage').map((r) => r.lease_id)))

test("a refused batch of one person never blocks another person's", async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const clock = new Clock()
  const rt = make(cp, clock)
  rt._poll.nextAt = Infinity
  const ann = cp.token('ann', 'ws_fin')
  const bob = cp.token('bob', 'ws_fin')
  for (const who of [ann, bob]) await rt.actingAs({ userToken: who }, () => oneCall(rt))
  const leaseOf = (who) => rt._held.get(rt._key({ userToken: who })).lease.leaseId
  const annLease = leaseOf(ann)
  const bobLease = leaseOf(bob)
  cp.revoked.add(ann) // ann's batch is refused 401 from now on: a definite no
  clock.mono += 2.5
  await rt.tick()
  const st = rt.status()
  assert.equal(st.queues.retry_batches, 0)
  assert.equal(st.batches_dropped, 1)
  assert.ok(st.records_refused > 0)
  assert.ok(usageLeases(cp).has(bobLease) && !usageLeases(cp).has(annLease))
  const before = cp.requests('/api/runtime/records')
  clock.mono += 100
  await rt.tick()
  assert.equal(cp.requests('/api/runtime/records'), before) // never retried
  await rt.close()
  assert.ok(cp.settled.includes(bobLease))
  assert.ok(!cp.settled.includes(annLease)) // its usage was never recorded: left to expire, charged in full
})

test('a lease is not settled while a call admitted on it is open', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const clock = new Clock()
  const rt = make(cp, clock)
  rt._poll.nextAt = Infinity
  const call = await rt.begin(PATH, HEADERS, BODY)
  const first = rt._held.get('').lease.leaseId
  clock.mono += 31 // the lease is replaced at half its life
  await rt.tick()
  assert.equal(cp.leases.size, 2)
  assert.ok(!cp.settled.includes(first)) // the open call's usage is still to come
  assert.ok(call.reply(200, REPLY).ok)
  call.close()
  clock.mono += 2.5
  await rt.tick()
  assert.ok(usageLeases(cp).has(first) && cp.settled.includes(first))
})

test('close waits for a call still open and drains it', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const rt = make(cp, new Clock())
  const call = await rt.begin(PATH, HEADERS, BODY)
  const lease = rt._held.get('').lease.leaseId
  setTimeout(() => { call.reply(200, REPLY); call.close() }, 150)
  await rt.close()
  assert.ok(usageLeases(cp).has(lease) && cp.settled.includes(lease))
})

test('a failed upload during close is retried within the bound', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  await oneCall(rt)
  cp.recordsStatus = { status: 503, error: 'upstream_error' }
  await rt.close()
  assert.equal(cp.records.filter((r) => r.kind === 'usage').length, 1)
})

test('concurrent first calls share one grant', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const rt = make(cp, new Clock())
  await rt._bundle({ userToken: null, userTokenId: null, project: null }) // the bundle first: the calls race on the lease only
  cp.delay['/api/runtime/lease'] = 200
  const out = await Promise.allSettled([1, 2, 3, 4].map(() => oneCall(rt)))
  assert.deepEqual(out.map((o) => o.status), ['fulfilled', 'fulfilled', 'fulfilled', 'fulfilled'], JSON.stringify(out.map((o) => o.reason && o.reason.code)))
  assert.equal(cp.requests('/api/runtime/lease'), 1)
  assert.equal(cp.leases.size, 1)
})

test('a grant honours Retry-After', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const real = cp.lease.bind(cp)
  cp.lease = () => cp.answer(429, { error: 'rate_limited' }, { 'retry-after': '30' })
  const clock = new Clock()
  const rt = make(cp, clock)
  rt._poll.nextAt = Infinity
  await refused(rt, 'budget_unavailable')
  assert.equal(cp.requests('/api/runtime/lease'), 1)
  cp.lease = real
  clock.mono += 6
  await refused(rt, 'budget_unavailable')
  await rt.tick()
  assert.equal(cp.requests('/api/runtime/lease'), 1) // neither a call nor the tick asks before Retry-After
  clock.mono += 25
  await oneCall(rt)
  assert.equal(cp.requests('/api/runtime/lease'), 2)
})

test('a settlement is retried after an outage', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const clock = new Clock()
  const rt = make(cp, clock)
  rt._poll.nextAt = Infinity
  await oneCall(rt)
  const first = rt._held.get('').lease.leaseId
  const real = cp.lease.bind(cp)
  let fails = 1
  cp.lease = (caller, h, body) => {
    if (body.op === 'settle' && fails > 0) { fails -= 1; return cp.answer(503, { error: 'upstream_error' }) }
    return real(caller, h, body)
  }
  clock.mono += 31
  rt._lastUpload = clock.mono
  await rt.tick() // replaced: the usage goes up, the settlement meets the outage
  assert.ok(!cp.settled.includes(first))
  assert.equal(fails, 0)
  clock.mono += 5
  await rt.tick()
  assert.ok(cp.settled.includes(first))
})

// ---- round 2 ----

test('a call racing close is refused and close clears the native lease', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const clock = new Clock()
  const rt = make(cp, clock)
  await rt._bundle({ userToken: null, userTokenId: null, project: null })
  cp.delay['/api/runtime/lease'] = 100 // the call waits for its grant while close() begins
  const pending = rt.begin(PATH, HEADERS, BODY)
  const closing = rt.close()
  await assert.rejects(pending, (e) => e instanceof RefusedError && e.code === 'policy_unavailable')
  await closing
  assert.equal(rt._openCalls.size, 0)
  const held = rt._held.get('')
  assert.equal(held.runtime.leaseStatus(clock.w()).verdict, null) // the native lease is cleared too
})

test("the runtime's own 401 on upload is an outage, not a drop", async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const tok = cp.token()
  const rt = make(cp, clock, { token: tok })
  rt._poll.nextAt = Infinity
  await oneCall(rt)
  cp.revoked.add(tok) // the runtime's own credential refused: keep the usage
  clock.mono += 2.5
  await rt.tick()
  assert.equal(rt.status().queues.retry_batches, 1)
  assert.equal(rt.status().batches_dropped, 0)
  cp.revoked.delete(tok)
  clock.mono += 100
  await rt.tick()
  assert.equal(rt.status().queues.retry_batches, 0)
  assert.ok(cp.records.some((r) => r.kind === 'usage'))
})

test('a usage record refused inside an accepted batch leaves its lease unsettled', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const clock = new Clock()
  const rt = make(cp, clock)
  rt._poll.nextAt = Infinity
  await oneCall(rt)
  const first = rt._held.get('').lease.leaseId
  cp.recordsRoute = (caller, h, body) => {
    const batch = JSON.parse(zlib.gunzipSync(body).toString('utf8'))
    const refusals = batch.map((r, i) => [r, i]).filter(([r]) => r.kind === 'usage').map(([, i]) => ({ index: i, code: 'invalid_field' }))
    return cp.answer(200, { accepted: batch.length - refusals.length, refused: refusals.length, refusals })
  }
  clock.mono += 31 // replaced: its usage goes up and is refused record by record
  rt._lastUpload = clock.mono
  await rt.tick()
  await rt.close()
  assert.ok(!cp.settled.includes(first)) // spend never recorded is never released: charged in full at expiry
})

test('the tick never waits on a grant', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const clock = new Clock()
  const rt = make(cp, clock)
  const held = await rt._bundle({ userToken: null, userTokenId: null, project: null })
  held.granting = new Promise(() => {}) // a call's grant, in flight and never ending
  const t0 = Date.now()
  await rt.tick()
  assert.ok(Date.now() - t0 < 1000)
  held.granting = null
  cp.delay['/api/runtime/lease'] = 400 // the tick's own grant: started, not awaited
  const t1 = Date.now()
  await rt.tick()
  assert.ok(Date.now() - t1 < 300)
  await new Promise((r) => setTimeout(r, 600))
  assert.ok(held.lease)
})

test('the single-flight grant survives a bundle swap and the new bundle can grant again', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const clock = new Clock()
  const rt = make(cp, clock)
  await rt._bundle({ userToken: null, userTokenId: null, project: null })
  cp.delay['/api/runtime/lease'] = 300
  const a = oneCall(rt)
  await new Promise((r) => setTimeout(r, 50)) // the grant is in flight on the old bundle
  rt._install(await rt._fetch('', null, null)) // a newer bundle replaces it
  const b = oneCall(rt)
  await Promise.all([a, b])
  assert.equal(cp.requests('/api/runtime/lease'), 1)
  assert.ok(rt._held.get('').lease)
  assert.equal(rt._held.get('').granting, null)
  delete cp.delay['/api/runtime/lease']
  clock.mono += 61 // the lease expires: the new bundle grants again
  await oneCall(rt)
  assert.equal(cp.requests('/api/runtime/lease'), 2)
})

test("a host conflict on the runtime's own policy fetch takes a new host and retries", async () => {
  const cp = new FakeControlPlane()
  const real = cp.policy.bind(cp)
  let first = true
  cp.policy = (caller) => {
    if (first) { first = false; return cp.answer(409, { error: 'host_conflict' }) }
    return real(caller)
  }
  const rt = make(cp, new Clock())
  await oneCall(rt)
  const fetches = cp.log.filter((l) => l.path === '/api/runtime/policy')
  assert.equal(fetches.length, 2)
  assert.notEqual(fetches[0].headers['x-cc-host'], fetches[1].headers['x-cc-host'])
})
