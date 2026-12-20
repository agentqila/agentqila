'use strict'
// The Node embedded runtime (context-compiler/embedded: Runtime) against the fake control plane
// (test/fake-control-plane.js): fetch counts, refresh, invalidation, monotonic expiry, the disk cache, leases, record
// queues, actingAs / governed, credentials, the URL rule, local mode, unref'd timers and the beforeExit flush. Bundles
// and leases are signed and verified by the real Rust core. Mirrors python/tests/test_embedded_runtime.py.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const http = require('node:http')
const zlib = require('node:zlib')
const util = require('node:util')
const { execFileSync } = require('node:child_process')
const { FakeControlPlane } = require('./fake-control-plane')
const emb = require('../embedded')

const { Runtime, RefusedError, ControlClient, ControlError, checkUrl, fetchTransport } = emb

test('application evaluation sends evidence without caller metric overrides', async () => {
  const cp = new FakeControlPlane()
  const seen = []
  const client = new ControlClient('http://localhost:8741', async (method, url, headers, body) => {
    seen.push({ method, url, body: JSON.parse(body.toString()) })
    return { status: 200, body: Buffer.from('{"status":"disabled","scored":0,"unscored":0}') }
  })
  const payload = { run_id: 'one', items: [], outputs: {} }
  assert.equal((await client.evaluateApplication(cp.token(), payload)).status, 'disabled')
  assert.deepEqual(seen, [{ method: 'POST', url: 'http://localhost:8741/api/runtime/application/evaluate', body: payload }])
})

test('workload identity refresh obtains a fresh proof and sanitizes provider failures', async () => {
  const cp = new FakeControlPlane()
  const proofs = ['initial-proof', 'rotated-proof']
  const forms = []
  const credential = new emb.WorkloadCredential('ws_fin', () => proofs.shift())
  const client = { workloadCredentials: async fields => {
    forms.push(fields)
    return { access_token: cp.token(), expires_in: 900 }
  } }
  await credential.current(client, 0)
  await credential.current(client, 100)
  assert.equal(forms.length, 1)
  await credential.current(client, 700)
  assert.deepEqual(forms.map(f => f.subject_token), ['initial-proof', 'rotated-proof'])
  assert.ok(forms.every(f => f.workspace === 'ws_fin'))
  assert.ok(!JSON.stringify(credential).includes('proof'))
  const broken = new emb.WorkloadCredential('ws_fin', () => { throw new Error('private provider details') })
  await assert.rejects(broken.current(client, 0), error => error instanceof ControlError && !String(error).includes('private'))
})

const PATH = '/v1/messages'
const HEADERS = { 'content-type': 'application/json' }
const BODY = JSON.stringify({ model: 'claude-sonnet-4-5', max_tokens: 10, messages: [{ role: 'user', content: 'hello there' }] })
const REPLY = JSON.stringify({
  id: 'msg_1', type: 'message', role: 'assistant', model: 'claude-sonnet-4-5', content: [{ type: 'text', text: 'hi' }],
  stop_reason: 'end_turn', usage: { input_tokens: 50, output_tokens: 20 },
})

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

const refused = async (p, code) => {
  try { await p } catch (e) {
    assert.ok(e instanceof RefusedError, String(e && e.stack))
    if (code) assert.equal(e.code, code)
    return e
  }
  assert.fail('not refused')
}

const budgeted = (cp, limit = 10_000_000, enforce = 'block') => { cp.budget = { limit_micros: limit, warn_pct: 80, enforce } }
const records = (cp, kind) => cp.records.filter((r) => r.kind === kind)

// ---- fetch counts, refresh, invalidation ----

test('a cold call fetches once and warm calls make no control-plane requests', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  assert.equal(cp.requests('/api/runtime/policy'), 1)
  const before = cp.requests()
  for (let i = 0; i < 25; i++) await oneCall(rt)
  assert.equal(cp.requests(), before)
  // Run-start attribution shares this queue; only usage records represent billable calls.
  assert.equal(rt._usage.filter(([, record]) => record.kind === 'usage').length, 26)
})

test('pinned keys make no key request', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock(), { keys: cp.keys, iss: 'inst_test' })
  await oneCall(rt)
  assert.equal(cp.requests('/api/runtime/keys'), 0)
})

test('a bundle is refreshed at half its TTL in the background', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  rt._poll.nextAt = Infinity
  clock.mono += 59
  await rt.tick()
  assert.equal(cp.requests('/api/runtime/policy'), 1)
  clock.mono += 2
  await rt.tick()
  assert.equal(cp.requests('/api/runtime/policy'), 2)
  const before = cp.requests()
  clock.mono += 100 // still inside the refreshed bundle's life
  await oneCall(rt)
  assert.equal(cp.requests(), before)
})

test('an epoch move refetches, and a bundle older than the poll is refused and dropped', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  cp.policyVersion = 2
  clock.mono += 16
  await rt.tick()
  assert.equal(cp.requests('/api/runtime/epoch'), 1)
  assert.equal(cp.requests('/api/runtime/policy'), 2)
  assert.equal(rt.status().bundles[0].policy_version, 2)
  // a lagging replica answers an older bundle: refused, and the held one is dropped (it is older than the epoch too)
  cp.policyVersion = 3
  cp.bundleEpoch = [1, 2]
  clock.mono += 20
  await rt.tick()
  assert.equal(rt.status().bundles.length, 0)
  assert.ok(rt.status().errors.bundle_older_than_epoch >= 1)
  await refused(rt.begin(PATH, HEADERS, BODY), 'policy_unavailable')
  cp.bundleEpoch = null
  await oneCall(rt)
})

test('a refused refetch (revoked token) drops the bundle at once', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const tok = cp.token()
  const rt = make(cp, clock, { token: tok })
  await oneCall(rt)
  cp.revoked.add(tok)
  clock.mono += 16
  await rt.tick()
  assert.equal(rt.status().bundles.length, 0)
  await refused(rt.begin(PATH, HEADERS, BODY), 'policy_unavailable')
})

test('placement turned off drops the bundle and refuses embedded_not_permitted', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  cp.placement = 'proxy_only'
  cp.authEpoch = 2
  clock.mono += 16
  await rt.tick()
  assert.equal(rt.status().bundles.length, 0)
  const e = await refused(rt.begin(PATH, HEADERS, BODY), 'embedded_not_permitted')
  assert.equal(e.status, 403)
})

test('one epoch poll per credential per process, shared by runtimes', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const tok = cp.token()
  const a = make(cp, clock, { token: tok })
  const b = make(cp, clock, { token: tok })
  await oneCall(a)
  await oneCall(b)
  clock.mono += 30
  await a.tick()
  await b.tick()
  assert.equal(cp.requests('/api/runtime/epoch'), 1)
  const other = make(cp, clock)
  await other.tick()
  assert.equal(cp.requests('/api/runtime/epoch'), 2)
  // jittered: within 15 s +-20%
  assert.ok(a._poll.nextAt >= clock.mono + 12 && a._poll.nextAt <= clock.mono + 18)
})

for (const skew of [3600, -3600]) {
  test(`expiry is monotonic whatever the wall clock does (${skew > 0 ? '+' : '-'}1 h)`, async () => {
    const cp = new FakeControlPlane()
    const clock = new Clock()
    const rt = make(cp, clock)
    await oneCall(rt)
    clock.wall += skew
    await oneCall(rt)
    assert.equal(cp.requests('/api/runtime/policy'), 1)
    cp.down = true
    clock.mono += 121
    await refused(rt.begin(PATH, HEADERS, BODY), 'policy_unavailable')
  })
}

test('an outage keeps the bundle until it expires, then refuses', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  cp.down = true
  clock.mono += 61
  await rt.tick() // the refresh fails: kept
  await oneCall(rt)
  clock.mono += 60
  const e = await refused(rt.begin(PATH, HEADERS, BODY), 'policy_unavailable')
  assert.equal(e.status, 503)
  assert.ok(rt.status().errors.unreachable >= 1)
})

test('ttlCap shortens a bundle', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock, { ttlCap: 30 })
  await oneCall(rt)
  clock.mono += 31
  await oneCall(rt)
  assert.equal(cp.requests('/api/runtime/policy'), 2)
})

// ---- disk cache ----

test('the disk cache is shared, re-verified, never holds a token, and expired or tampered files are ignored', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cc-node-rt-'))
  const tok = cp.token()
  const a = make(cp, clock, { token: tok, diskCacheDir: dir })
  await oneCall(a)
  const files = fs.readdirSync(dir)
  assert.equal(files.length, 1)
  const text = fs.readFileSync(path.join(dir, files[0]), 'utf8')
  assert.ok(!text.includes(tok))
  if (process.platform !== 'win32') {
    assert.equal(fs.statSync(dir).mode & 0o777, 0o700)
    assert.equal(fs.statSync(path.join(dir, files[0])).mode & 0o777, 0o600)
  }
  const b = make(cp, clock, { token: tok, diskCacheDir: dir, keys: cp.keys, iss: 'inst_test' })
  clock.mono += 30
  await oneCall(b)
  assert.equal(cp.requests('/api/runtime/policy'), 1) // loaded from disk
  assert.ok(Math.abs(b.status().bundles[0].ttl_left_s - 90) < 0.01) // the fetch-time bound stands
  // tampered: one byte of the signed bundle flipped
  const data = JSON.parse(text)
  const flipped = data.bundle.slice(0, 40) + (data.bundle[40] === 'A' ? 'B' : 'A') + data.bundle.slice(41)
  fs.writeFileSync(path.join(dir, files[0]), JSON.stringify({ ...data, bundle: flipped }))
  const c = make(cp, clock, { token: tok, diskCacheDir: dir, keys: cp.keys, iss: 'inst_test' })
  await oneCall(c)
  assert.equal(cp.requests('/api/runtime/policy'), 2)
  // expired on the monotonic clock: ignored
  clock.mono += 200
  clock.wall += 200
  const d = make(cp, clock, { token: tok, diskCacheDir: dir, keys: cp.keys, iss: 'inst_test' })
  fs.writeFileSync(path.join(dir, files[0]), JSON.stringify({ ...data, fetched_mono: clock.mono - 130, fetched_wall: clock.wall - 130 }))
  await oneCall(d)
  assert.equal(cp.requests('/api/runtime/policy'), 3)
  // an inconsistent fetch time (wall and monotonic disagree): ignored
  fs.writeFileSync(path.join(dir, files[0]), JSON.stringify({ ...data, fetched_mono: clock.mono - 10, fetched_wall: clock.wall - 1000 }))
  const e = make(cp, clock, { token: tok, diskCacheDir: dir, keys: cp.keys, iss: 'inst_test' })
  await oneCall(e)
  assert.equal(cp.requests('/api/runtime/policy'), 4)
  fs.rmSync(dir, { recursive: true, force: true })
})

test("another credential's disk cache file is not used", async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cc-node-rt-'))
  await oneCall(make(cp, clock, { diskCacheDir: dir }))
  await oneCall(make(cp, clock, { diskCacheDir: dir }))
  assert.equal(cp.requests('/api/runtime/policy'), 2)
  assert.equal(fs.readdirSync(dir).length, 2)
  fs.rmSync(dir, { recursive: true, force: true })
})

// ---- leases ----

test('a budgeted workspace holds a lease, usage names it, and it is settled on close', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const rt = make(cp, new Clock())
  await oneCall(rt)
  assert.equal(cp.requests('/api/runtime/lease'), 1)
  const lease = rt.status().bundles[0].lease
  assert.equal(lease.state, 'active')
  assert.equal(lease.micros, 1_000_000)
  await oneCall(rt)
  assert.equal(cp.requests('/api/runtime/lease'), 1)
  await rt.close()
  const usage = records(cp, 'usage')
  assert.equal(usage.length, 2)
  assert.ok(usage.every((r) => cp.leases.has(r.lease_id)))
  assert.deepEqual(cp.settled, [...cp.leases.keys()])
})

test('lease expiry is monotonic and a missing lease refuses budget_unavailable', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  const first = [...cp.leases.keys()]
  clock.wall += 3600
  await oneCall(rt)
  assert.equal(cp.requests('/api/runtime/lease'), 1)
  cp.down = true
  clock.mono += 61
  const e = await refused(rt.begin(PATH, HEADERS, BODY), 'budget_unavailable')
  assert.equal(e.status, 503)
  cp.down = false
  clock.mono += 6
  await oneCall(rt)
  await rt.tick()
  assert.equal(cp.leases.size, 2)
  assert.ok(cp.settled.includes(first[0])) // the expired lease is settled (24 h correction)
})

test('a lease refreshes at half its TTL', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  rt._poll.nextAt = Infinity
  clock.mono += 29
  await rt.tick()
  assert.equal(cp.requests('/api/runtime/lease'), 1)
  clock.mono += 2
  await rt.tick()
  assert.equal(cp.leases.size, 2)
  assert.ok(cp.settled.includes([...cp.leases.keys()][0]))
})

test('an exhausted budget refuses like the proxy', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  cp.spentMicros = 10_000_000
  const rt = make(cp, new Clock())
  const e = await refused(rt.begin(PATH, HEADERS, BODY), 'budget_exhausted')
  assert.ok(e.body != null && !e.defaultBody)
  assert.equal(cp.requests('/api/runtime/lease'), 1)
})

test("a bundle swap keeps the lease's spend", async () => {
  const cp = new FakeControlPlane({ ttlS: 40 }) // the bundle is refetched at 20 s, before the lease's refresh (30 s of 60)
  budgeted(cp)
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  const debited = () => [...rt._held.values()][0].runtime.leaseStatus(clock.w()).verdict.debited_micros
  const spent = debited()
  assert.ok(spent > 0)
  rt._poll.nextAt = Infinity
  clock.mono += 21
  await rt.tick()
  assert.equal(cp.requests('/api/runtime/policy'), 2)
  assert.equal(cp.requests('/api/runtime/lease'), 1)
  assert.equal(debited(), spent, "the new bundle's runtime starts from the lease's spend")
  await oneCall(rt)
  assert.equal(debited(), 2 * spent)
})

test('a lease for another workspace is never installed', async () => {
  const cp = new FakeControlPlane()
  budgeted(cp)
  const real = cp.lease.bind(cp)
  cp.lease = (caller, h, body) => real({ ...caller, workspace: 'ws_other' }, h, body)
  const rt = make(cp, new Clock())
  await refused(rt.begin(PATH, HEADERS, BODY), 'budget_unavailable')
  assert.equal(rt.status().errors.invalid_lease, 1)
})

// ---- records ----

test('records are uploaded in gzip batches bound to the host', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  await rt.tick()
  assert.equal(cp.requests('/api/runtime/records'), 0) // not 2 s yet, under 200 records
  clock.mono += 2
  await rt.tick()
  assert.equal(cp.requests('/api/runtime/records'), 1)
  const post = cp.log.find((l) => l.path === '/api/runtime/records')
  assert.match(post.headers['x-cc-host'], /^[A-Za-z0-9_-]{24}$/)
  assert.match(post.headers['x-cc-sdk'], /^node\//)
  assert.equal(post.headers['content-encoding'], 'gzip')
  assert.ok(post.headers['idempotency-key'])
  assert.deepEqual(cp.batches[0].raw.length > 0, true)
  const kinds = cp.records.map((r) => r.kind)
  assert.ok(kinds.includes('usage') && kinds.includes('decision') && kinds.includes('step'))
  // EM19: Node records that compression is not available, for Anthropic messages calls
  assert.ok(cp.records.some((r) => r.kind === 'step' && r.component === 'compression' && r.action === 'not_available'))
  assert.equal(rt.status().records_refused, 0)
  // a host id per process and workspace, reused
  await oneCall(rt)
  clock.mono += 2
  await rt.tick()
  const hosts = new Set(cp.log.filter((l) => l.path === '/api/runtime/records').map((l) => l.headers['x-cc-host']))
  assert.equal(hosts.size, 1)
  const other = make(cp, clock)
  await oneCall(other)
  await other.close()
  const hosts2 = new Set(cp.log.filter((l) => l.path === '/api/runtime/records').map((l) => l.headers['x-cc-host']))
  assert.equal(hosts2.size, 2)
})

test('a failed upload is retried with the same idempotency key, and usage is never dropped', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  cp.recordsStatus = { status: 503, error: 'unavailable', retryAfter: 1 }
  clock.mono += 2
  await rt.tick()
  const keys = cp.log.filter((l) => l.path === '/api/runtime/records').map((l) => l.headers['idempotency-key'])
  assert.equal(keys.length, 1)
  assert.equal(rt.status().queues.retry_batches, 1)
  clock.mono += 3
  await rt.tick()
  const keys2 = cp.log.filter((l) => l.path === '/api/runtime/records').map((l) => l.headers['idempotency-key'])
  assert.equal(keys2.length, 2)
  assert.equal(keys2[1], keys2[0])
  assert.equal(records(cp, 'usage').length, 1)
  assert.equal(rt.status().queues.retry_batches, 0)
})

test('new calls are refused records_backpressure when the usage queue is full; telemetry drops the oldest', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  await oneCall(rt)
  const g = rt._usage[0][0]
  while (rt._usage.length < 50_000) rt._usage.push([g, { kind: 'usage' }])
  const e = await refused(rt.begin(PATH, HEADERS, BODY), 'records_backpressure')
  assert.equal(e.status, 503)
  rt._usage.length = 0
  while (rt._telemetry.length < 10_000) rt._telemetry.push([g, { kind: 'step', n: rt._telemetry.length }])
  await oneCall(rt)
  assert.ok(rt.status().records_dropped > 0)
  assert.equal(rt._telemetry.length, 10_000)
  assert.notEqual(rt._telemetry[0][1].n, 0)
})

test('no content is uploaded', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  const body = JSON.stringify({ model: 'claude-sonnet-4-5', max_tokens: 10, messages: [{ role: 'user', content: 'zebra-orchard secret plan' }] })
  const reply = REPLY.replace('"hi"', '"quarterly numbers"')
  await oneCall(rt, body, reply)
  await rt.close()
  const sent = Buffer.concat(cp.batches.map((b) => b.raw)).toString()
  assert.ok(sent.length > 0)
  assert.ok(!sent.includes('zebra-orchard') && !sent.includes('quarterly'))
})

// ---- actingAs, governed ----

test("actingAs fetches the person's bundle and uploads with their token", async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  const person = cp.token('ann', 'ws_fin')
  await oneCall(rt)
  await rt.actingAs({ userToken: person, project: 'prj_team' }, async () => {
    const call = await rt.begin(PATH, HEADERS, BODY)
    call.reply(200, REPLY)
    call.close()
  })
  assert.equal(cp.requests('/api/runtime/policy'), 2)
  const fetch = cp.log.filter((l) => l.path === '/api/runtime/policy')[1]
  assert.equal(fetch.headers['x-cc-user-token'], person)
  const st = rt.status()
  assert.deepEqual(st.bundles.map((b) => b.acting_as).sort(), [false, true])
  assert.ok(!JSON.stringify(st).includes(person))
  for (const shown of [util.inspect(rt, { depth: 6 }), JSON.stringify(rt), util.inspect(rt._usage, { depth: 6 })]) assert.ok(!shown.includes(person))
  await rt.close()
  const users = cp.batches.filter((b) => b.user)
  assert.ok(users.length)
  assert.ok(users.every((b) => b.records.every((r) => !('chain' in r) || JSON.stringify(r.chain) === '["ann","fin"]')))
  const decision = records(cp, 'decision').find((r) => JSON.stringify(r.chain) === '["ann","fin"]')
  const summary = typeof decision.summary === 'string' ? JSON.parse(decision.summary) : decision.summary
  assert.equal(summary.identify.project, 'prj_team')
})

test('epoch polls and own policy fetches name the host', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  const rt = make(cp, clock)
  await oneCall(rt)
  await rt.tick()
  clock.mono += 19
  await rt.tick()
  const polls = cp.log.filter((l) => l.path === '/api/runtime/epoch')
  assert.equal(polls.length, 2)
  assert.ok(polls[0].headers['x-cc-host'] && polls[0].headers['x-cc-host'] === polls[1].headers['x-cc-host'])
  const fetch = cp.log.find((l) => l.path === '/api/runtime/policy')
  assert.ok(fetch.headers['x-cc-host'].length >= 8 && fetch.headers['x-cc-sdk'].startsWith('node/'))
})

test("a forged user token (the same public id, another secret) never finds the person's held bundle", async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  const person = cp.token('ann', 'ws_fin')
  await rt.actingAs({ userToken: person }, () => oneCall(rt))
  const forged = person.slice(0, -6) + (person.endsWith('AAAAAA') ? 'BBBBBB' : 'AAAAAA')
  assert.notEqual(forged, person)
  assert.equal(emb.tokenId(forged), cp.tokenId(person))
  await refused(rt.actingAs({ userToken: forged }, () => rt.begin(PATH, HEADERS, BODY)), 'policy_unavailable')
  assert.equal(cp.requests('/api/runtime/policy'), 2) // the forged token had to show itself to the control plane
  await rt.actingAs({ userToken: person }, () => oneCall(rt)) // the person's own bundle is still held
  assert.equal(cp.requests('/api/runtime/policy'), 2)
  assert.ok(!JSON.stringify(rt.status()).includes(person))
})

test('principals with @ run as the runtime and under actingAs', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock(), { token: cp.token('qgclb@udry.ebidyea', 'ws_fin') })
  const person = cp.token('ofsbg.dqhyh@sapq.ogcppwh', 'ws_fin')
  await oneCall(rt)
  await rt.actingAs({ userToken: person }, () => oneCall(rt))
  await rt.close()
  const chains = new Set(records(cp, 'usage').map((r) => JSON.stringify(r.chain)))
  assert.deepEqual([...chains].sort(), ['["ofsbg.dqhyh@sapq.ogcppwh","qgclb@udry.ebidyea"]', '["qgclb@udry.ebidyea"]'])
})

test('actingAs follows await and does not leak; a bad token is refused', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  const person = cp.token('ann', 'ws_fin')
  await Promise.all([
    rt.actingAs({ userToken: person }, async () => { await new Promise((r) => setTimeout(r, 5)); await oneCall(rt) }),
    (async () => { await new Promise((r) => setTimeout(r, 1)); await oneCall(rt) })(),
  ])
  assert.equal(rt.status().bundles.length, 2)
  assert.equal(cp.log.filter((l) => l.path === '/api/runtime/policy' && l.headers['x-cc-user-token'] === person).length, 1)
  assert.throws(() => rt.actingAs({ userToken: 'not a token' }, () => 1), TypeError)
})

test('governed sets the project; a project outside the bundle is refused and counted', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  const fn = rt.governed(async (x) => {
    const call = await rt.begin(PATH, HEADERS, BODY)
    call.reply(200, REPLY)
    return [x, call.close().decision_summary]
  }, { project: 'prj_team' })
  const [x, summary] = await fn(7)
  assert.equal(x, 7)
  assert.equal(JSON.parse(summary).identify.project, 'prj_team')
  const e = await refused(rt.actingAs({ project: 'prj_not_mine' }, () => rt.begin(PATH, HEADERS, BODY)), 'project_not_permitted')
  assert.equal(e.status, 403)
  await rt.close()
  const outcomes = cp.records.filter((r) => r.kind === 'outcomes')
  assert.ok(outcomes.some((r) => 'project_not_permitted' in r.counts))
})

test('core errors are refusals, never forwards', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  await refused(rt.begin('/v1/unknown', HEADERS, BODY))
  await refused(rt.begin(PATH, HEADERS, '{not json'))
  await refused(rt.begin(PATH, HEADERS, { not: 'bytes' }), 'invalid_request')
})

// ---- credentials ----

test('a service principal token refreshes at 2/3 of its life and no secret shows', async () => {
  const cp = new FakeControlPlane()
  const clock = new Clock()
  cp.sp.set('sp_app', ['s3cret-value', 'app', 'ws_fin'])
  const cred = new emb.ServicePrincipalCredential('sp_app', 's3cret-value', 'ws_fin')
  const rt = make(cp, clock, { token: cred })
  await oneCall(rt)
  assert.equal(cp.requests('/oauth/token'), 1)
  clock.mono += 599
  await rt.tick()
  assert.equal(cp.requests('/oauth/token'), 1)
  clock.mono += 2
  await rt.tick()
  assert.equal(cp.requests('/oauth/token'), 2)
  for (const s of [JSON.stringify(rt.status()), JSON.stringify(cred), util.inspect(cred), util.inspect(rt, { depth: 4 })]) {
    assert.ok(!s.includes('s3cret-value'))
  }
  assert.ok(!util.inspect(new emb.TokenCredential(cp.token())).includes('ccwt_'))
})

test('the URL rule: https only, loopback http when allowed', () => {
  assert.equal(checkUrl('https://cc.example.test/'), 'https://cc.example.test')
  for (const bad of ['http://cc.example.test', 'https://u:p@cc.example.test', 'https://cc.example.test/?q=1', 'ftp://x', 'nope', 7]) {
    assert.throws(() => checkUrl(bad, {}), /runtime_url_invalid/)
  }
  assert.throws(() => checkUrl('http://127.0.0.1:9', {}), /runtime_url_invalid/)
  assert.equal(checkUrl('http://127.0.0.1:9', { CC_RUNTIME_ALLOW_LOOPBACK_HTTP: '1' }), 'http://127.0.0.1:9')
  assert.equal(checkUrl('http://localhost:9/', { CC_RUNTIME_ALLOW_LOOPBACK_HTTP: '1' }), 'http://localhost:9')
})

test('redirects are not followed (fetch with redirect: manual)', async () => {
  let hits = 0
  const server = http.createServer((req, res) => {
    hits += 1
    if (req.url === '/elsewhere') { res.end('{"iss":"x","keys":[]}'); return }
    res.writeHead(302, { location: '/elsewhere' })
    res.end()
  })
  await new Promise((r) => server.listen(0, '127.0.0.1', r))
  const base = `http://127.0.0.1:${server.address().port}`
  try {
    const c = new ControlClient(base)
    await assert.rejects(c.keys(), (e) => e instanceof ControlError && e.code === 'redirect_refused' && e.status === 302)
    assert.equal(hits, 1)
    const raw = await fetchTransport('GET', base + '/x', {}, null)
    assert.equal(raw.status, 302)
  } finally {
    server.close()
  }
})

test('a local-mode dashboard raises runtime_shared_only; local mode has no runtime', async () => {
  const cp = new FakeControlPlane()
  cp.mode = 'local'
  await assert.rejects(Runtime.open({ url: cp.url, credential: cp.token(), transport: cp.transport, background: false, environ: {} }), /runtime_shared_only/)
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'cc-node-home-'))
  const none = { settings: path.join(home, 'settings.json'), config: path.join(home, 'cc.config.json') }
  assert.equal(await Runtime.fromEnv({ environ: {}, ...none }), null)
  await assert.rejects(Runtime.fromEnv({ environ: { CC_URL: cp.url }, ...none }), /runtime_credential_required/)
  await assert.rejects(Runtime.fromEnv({ environ: { CC_TOKEN: cp.token() }, ...none }), /runtime_url_required/)
  fs.rmSync(home, { recursive: true, force: true })
})

test('fromEnv reads the login files (token, url, iss, key pins)', async () => {
  const cp = new FakeControlPlane()
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'cc-node-home-'))
  const tok = cp.token()
  const settings = path.join(home, 'settings.json')
  const config = path.join(home, 'cc.config.json')
  fs.writeFileSync(settings, JSON.stringify({ env: { ANTHROPIC_CUSTOM_HEADERS: `X-Other: 1\nX-CC-Token: ${tok}` } }))
  fs.writeFileSync(config, JSON.stringify({ runtime: { url: cp.url, iss: 'inst_test', key_pins: cp.keys } }))
  const rt = await Runtime.fromEnv({ environ: {}, settings, config, transport: cp.transport, background: false })
  assert.ok(rt instanceof Runtime)
  await oneCall(rt)
  assert.equal(cp.requests('/api/runtime/keys'), 0)
  assert.equal(cp.log.find((l) => l.path === '/api/runtime/policy').headers['x-cc-token'], tok)
  await rt.close()
  // CC_TOKEN wins over the login file; SP credentials next
  const tok2 = cp.token()
  const rt2 = await Runtime.fromEnv({ environ: { CC_TOKEN: tok2 }, settings, config, transport: cp.transport, background: false })
  await oneCall(rt2)
  assert.equal(cp.log.filter((l) => l.path === '/api/runtime/policy')[1].headers['x-cc-token'], tok2)
  await rt2.close()
  assert.ok(emb.credentialFromEnv({ CC_CLIENT_ID: 'a', CC_CLIENT_SECRET: 'b', CC_WORKSPACE: 'ws_fin' }) instanceof emb.ServicePrincipalCredential)
  assert.throws(() => emb.credentialFromEnv({ CC_TOKEN: 'garbage' }), /runtime_credential_invalid/)
  fs.rmSync(home, { recursive: true, force: true })
})

// ---- background, close, beforeExit ----

test('close flushes, settles and then refuses', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  await oneCall(rt)
  await rt.close()
  assert.equal(records(cp, 'usage').length, 1)
  assert.equal(rt.status().closed, true)
  await refused(rt.begin(PATH, HEADERS, BODY), 'policy_unavailable')
})

test("the background timer is unref'd and beforeExit flushes the records", () => {
  const script = `
    const { FakeControlPlane } = require(${JSON.stringify(path.join(__dirname, 'fake-control-plane.js'))})
    const { Runtime } = require(${JSON.stringify(path.join(__dirname, '..', 'embedded.js'))})
    const cp = new FakeControlPlane()
    const rt = new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, environ: {} })
    process.on('exit', () => { process.stdout.write(JSON.stringify({ usage: cp.records.filter((r) => r.kind === 'usage').length, timer: rt._timer === null })) })
    ;(async () => {
      const call = await rt.begin('/v1/messages', { 'content-type': 'application/json' }, ${JSON.stringify(BODY)})
      call.reply(200, ${JSON.stringify(REPLY)})
      call.close()
    })()
  `
  const t0 = Date.now()
  const out = execFileSync(process.execPath, ['-e', script], { encoding: 'utf8', timeout: 30_000 })
  assert.ok(Date.now() - t0 < 15_000) // nothing keeps the process alive
  assert.deepEqual(JSON.parse(out), { usage: 1, timer: true })
})

test('uploaded batches hold only the core record kinds', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  await oneCall(rt)
  await rt.close()
  const decoded = JSON.parse(cp.batches[0].raw.toString())
  assert.ok(Array.isArray(decoded) && decoded.length > 0)
  // Keep the whitelist aligned with cc-embed/src/ingest.rs::spec_of. The fake control plane also validates every
  // uploaded record through ingest_check before accepting the batch.
  const kinds = new Set(['usage', 'decision', 'step', 'tool_decision', 'event', 'run_begin', 'run_end', 'outcomes',
    'agent', 'prompt_score', 'run_state'])
  assert.ok(decoded.every((r) => kinds.has(r.kind)), JSON.stringify(decoded.map((r) => r.kind)))
  assert.equal(zlib.gzipSync(Buffer.from('[]'))[0], 0x1f)
})

// ---- C3 R4 Task 3: the Responses request side (RA1, RA7, RM2) ----

const RESP_PATH = '/v1/responses'
const R_AWS = 'AK' + 'IA' + 'ABCDEFGHIJKLMNOP'
const R_EMAIL = 'alice@example.com'
const R_MARKER = "[BLOCKED by guardrail 'secrets/detected']"
const R_CONTENTS = { secret: `use ${R_AWS} now`, pii: `mail ${R_EMAIL} today`, both: `mail ${R_EMAIL} with ${R_AWS}`, neither: 'all good here' }
const rArgs = (t) => JSON.stringify({ cmd: t, n: 2 })
const rBody = (input, fields = {}) => ({ model: 'gpt-4o', input, ...fields })
const rU = (t = 'hi') => ({ role: 'user', content: t })
const rItem = (it) => [rU(), it, rU('more')]
// each place: [name, path to the slot (a JSON arguments string on the way is parsed), build(text)]
const R_PLACES = [
  ['instructions', ['instructions'], (t) => rBody('hi', { instructions: t })],
  ['input string', ['input'], (t) => rBody(t)],
  ['developer part', ['input', 0, 'content', 0, 'text'], (t) => rBody([{ role: 'developer', content: [{ type: 'input_text', text: t }] }, rU()])],
  ['assistant output_text', ['input', 1, 'content', 0, 'text'], (t) => rBody(rItem({ type: 'message', role: 'assistant', content: [{ type: 'output_text', text: t, annotations: [] }] }))],
  ['function_call arguments', ['input', 1, 'arguments', 'cmd'], (t) => rBody([rU(), { type: 'function_call', call_id: 'c1', name: 'run', arguments: rArgs(t) }, { type: 'function_call_output', call_id: 'c1', output: 'ok' }])],
  ['function_call_output part', ['input', 2, 'output', 0, 'text'], (t) => rBody([rU(), { type: 'function_call', call_id: 'c1', name: 'run', arguments: '{}' }, { type: 'function_call_output', call_id: 'c1', output: [{ type: 'input_text', text: t }] }])],
  ['custom_tool_call input', ['input', 1, 'input'], (t) => rBody([rU(), { type: 'custom_tool_call', call_id: 'c1', name: 'patch', input: t }, { type: 'custom_tool_call_output', call_id: 'c1', output: 'ok' }])],
  ['reasoning summary', ['input', 1, 'summary', 0, 'text'], (t) => rBody(rItem({ type: 'reasoning', id: 'rs_1', summary: [{ type: 'summary_text', text: t }] }))],
  ['web_search query', ['input', 1, 'action', 'query'], (t) => rBody(rItem({ type: 'web_search_call', id: 'ws_1', status: 'completed', action: { type: 'search', query: t } }))],
  ['code_interpreter logs', ['input', 1, 'outputs', 0, 'logs'], (t) => rBody(rItem({ type: 'code_interpreter_call', id: 'ci_1', container_id: 'c', code: 'x', status: 'completed', outputs: [{ type: 'logs', logs: t }] }))],
  ['shell_call command', ['input', 1, 'action', 'commands', 0], (t) => rBody(rItem({ type: 'shell_call', id: 'sh_1', call_id: 'c5', status: 'completed', action: { commands: [t] } }))],
  ['apply_patch diff', ['input', 1, 'operation', 'diff'], (t) => rBody(rItem({ type: 'apply_patch_call', id: 'ap_1', call_id: 'c6', status: 'completed', operation: { type: 'update_file', path: 'a.txt', diff: t } }))],
  ['mcp_call output', ['input', 1, 'output'], (t) => rBody(rItem({ type: 'mcp_call', id: 'mc_1', server_label: 's', name: 't', arguments: '{}', output: t }))],
  ['mcp_list_tools error', ['input', 1, 'error'], (t) => rBody(rItem({ type: 'mcp_list_tools', id: 'ml_1', server_label: 's', tools: [], error: t }))],
  ['prompt variable', ['prompt', 'variables', 'name'], (t) => rBody('hi', { prompt: { id: 'pmpt_1', variables: { name: t } } })],
  ['metadata', ['metadata', 'k'], (t) => rBody('hi', { metadata: { k: t } })],
]
const R_CASES = []
for (const [place, at, build] of R_PLACES) {
  for (const kind of Object.keys(R_CONTENTS)) {
    for (const mode of ['block', 'warn']) R_CASES.push({ id: `${place} / ${kind} / ${mode}`, at, kind, mode, text: R_CONTENTS[kind], body: build(R_CONTENTS[kind]) })
  }
}
const rSlot = (body, at) => at.reduce((cur, k) => (typeof cur === 'string' ? JSON.parse(cur) : cur)[k], body)
const rExpected = (c) => {
  if ((c.kind === 'secret' || c.kind === 'both') && c.mode === 'block') return R_MARKER
  return { secret: c.text, neither: c.text, pii: 'mail [EMAIL_1] today', both: `mail [EMAIL_1] with ${R_AWS}` }[c.kind]
}
const rGuard = (c) => ((c.kind === 'secret' || c.kind === 'both') ? (c.mode === 'block' ? 'blocked' : 'warned') : 'passed')

function rRuntime(mode) {
  const cp = new FakeControlPlane()
  const provider = { ...require('./fake-control-plane').worldBundle().body.provider, on_secrets: mode, redact_pii: true }
  cp.bundleBody = { provider, vault: { enabled: false, types: [] } }
  return make(cp, new Clock())
}

test('RM2: every Responses slot is guarded in embedded Node (block withholds, warn records, clean bytes are identical)', async () => {
  assert.ok(R_CASES.length >= 60, String(R_CASES.length))
  const rts = { block: rRuntime('block'), warn: rRuntime('warn') }
  for (const c of R_CASES) {
    const sent = Buffer.from(JSON.stringify(c.body))
    const call = await rts[c.mode].begin(RESP_PATH, HEADERS, sent)
    const fwd = Buffer.from(call.body)
    const steps = Object.fromEntries((call.close().steps || []).map((s) => (Array.isArray(s) ? [s[0], s[1]] : [s.component, s.action])))
    assert.equal(rSlot(JSON.parse(fwd.toString()), c.at), rExpected(c), c.id)
    if (c.mode === 'block') assert.ok(!fwd.includes(R_AWS), `${c.id}: a secret reached the provider`)
    if (c.kind === 'pii' || c.kind === 'both') assert.ok(!fwd.includes(R_EMAIL), c.id)
    if (c.kind === 'neither' || (c.kind === 'secret' && c.mode === 'warn')) assert.ok(fwd.equals(sent), `${c.id}: bytes changed`)
    assert.equal(steps.secret_guard, rGuard(c), `${c.id}: ${JSON.stringify(steps)}`)
  }
})

test('RA7: an unknown Responses item or part type is refused 400 in block and warn mode', async () => {
  for (const mode of ['block', 'warn']) {
    const rt = rRuntime(mode)
    for (const [input, kind] of [[[{ type: 'quantum_call', text: 'x' }], 'quantum_call'],
      [[{ role: 'user', content: [{ type: 'input_hologram', text: 'x' }] }], 'input_hologram']]) {
      for (const p of [RESP_PATH, RESP_PATH + '/input_tokens']) {
        const e = await refused(rt.begin(p, HEADERS, JSON.stringify(rBody(input))), 'responses_item_unsupported')
        assert.equal(e.status, 400)
        assert.ok((Buffer.isBuffer(e.body) ? e.body.toString() : JSON.stringify(e.body)).includes(kind) || String(e.message).includes(kind), `${mode} ${p}: ${kind}`)
      }
    }
  }
})

test('fix round 1 (C1): with the vault on, Responses PII never reaches the provider in clear', async () => {
  for (const redact of [true, false]) {
    const cp = new FakeControlPlane()
    const provider = { ...require('./fake-control-plane').worldBundle().body.provider, redact_pii: redact }
    cp.bundleBody = { provider } // the world's vault: enabled
    const rt = make(cp, new Clock())
    for (const p of [RESP_PATH, RESP_PATH + '/input_tokens']) {
      for (const [place, , build] of R_PLACES) {
        const call = await rt.begin(p, HEADERS, JSON.stringify(build(R_CONTENTS.pii)))
        assert.ok(!Buffer.from(call.body).includes(R_EMAIL), `${place} ${p} redact=${redact}`)
        call.close()
      }
    }
  }
})

test('RA1: compact and the ungoverned Responses subpaths are refused 400; input_tokens is scanned', async () => {
  const rt = rRuntime('block')
  for (const sub of ['compact', 'resp_1/cancel_all', 'a/b/c']) {
    const e = await refused(rt.begin(`${RESP_PATH}/${sub}`, HEADERS, JSON.stringify(rBody('hi'))), 'responses_path_unsupported')
    assert.equal(e.status, 400)
  }
  const call = await rt.begin(RESP_PATH + '/input_tokens', HEADERS, JSON.stringify(rBody(`key ${R_AWS}`)))
  assert.ok(!Buffer.from(call.body).includes(R_AWS))
  call.close()
})

// ---- provider profiles: the host of the target must be a listed provider (cc-policy), else nothing is sent ----

test('an unlisted provider host is refused unsupported_provider before the call is admitted; listed and local hosts pass', async () => {
  const cp = new FakeControlPlane()
  const rt = make(cp, new Clock())
  for (const target of ['https://llm.unlisted.example.net/v1/messages', 'https://api.anthropic.com.evil.example.net/v1/messages', 'http://10.0.0.5:8080/v1/messages']) {
    const e = await refused(rt.begin(PATH, HEADERS, BODY, { target }), 'unsupported_provider')
    assert.equal(e.status, 400, target)
  }
  for (const target of ['https://api.anthropic.com/v1/messages', 'https://api.deepseek.com/v1/messages', 'http://127.0.0.1:5555/v1/messages', 'https://api.anthropic.test/v1/messages']) {
    const call = await rt.begin(PATH, HEADERS, BODY, { target })
    call.close()
  }
  // a profile added by data makes the host supported, with no code change
  const n = require('../rules').loadNative()
  n.providersLoad(JSON.stringify({ profiles: [{ id: 'acme', family: 'anthropic', hosts: ['llm.unlisted.example.net'], auth: { kind: 'header', header: 'x-api-key' }, usage: { input: ['input_tokens'], output: ['output_tokens'] } }] }))
  try {
    const call = await rt.begin(PATH, HEADERS, BODY, { target: 'https://llm.unlisted.example.net/v1/messages' })
    call.close()
  } finally { n.providersReset() }
  rt.close()
})


test('named agent heartbeats are throttled, ordered and stop after close', async () => {
  const cp = new FakeControlPlane(), clock = new Clock(), rt = make(cp, clock), beats = []
  rt._client.application = async (token, agent) => ({ version: 3, workspace_config_version: 2, agent_id: agent })
  rt._client.agentHeartbeat = async (token, body) => { beats.push(body); return { ok: true } }
  assert.equal((await rt.connect('researcher')).version, 3)
  await rt.tick()
  assert.equal(beats.length, 1)
  clock.mono += 31
  await rt.tick()
  assert.equal(beats.length, 2)
  assert.equal(beats[1].sequence, 2)
  assert.equal(beats[0].instance_id, beats[1].instance_id)
  await rt.connect('writer')
  assert.equal(beats.at(-1).agent, 'writer')
  await rt.close()
  clock.mono += 31
  await rt._heartbeatAgents(clock.mono)
  assert.equal(beats.length, 3)
  await assert.rejects(rt.connect(), /runtime_closed/)
})
