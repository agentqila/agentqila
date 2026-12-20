'use strict'
// A pure in-process fake of the control plane's runtime routes (`/api/runtime/*`, `/oauth/token`), answering as
// runtime_api.py does, for the Node embedded runtime's tests (the counterpart of python/tests/fake_control_plane.py).
// Bundles and leases are signed with the real Rust core (identity contract 4) from the golden world's bundle
// (crates/cc-embed/tests/runtime/world.json), so the runtime verifies them exactly as it verifies real ones. Every
// request is counted per route.
//
//   const cp = new FakeControlPlane()
//   const rt = new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, background: false })
const fs = require('node:fs')
const path = require('node:path')
const zlib = require('node:zlib')
const crypto = require('node:crypto')
const { loadCatalog } = require('../catalog')
const { loadEmbedded } = require('../embedded-core')

const GOLDENS = path.join(__dirname, '..', '..', '..', 'crates', 'cc-embed', 'tests', 'runtime')
const WORLD = path.join(GOLDENS, 'world.json')
const SEED = 'AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8='
const ISS = 'inst_test'

const worldBundle = () => JSON.parse(fs.readFileSync(WORLD, 'utf8')).bundle
const clone = (v) => JSON.parse(JSON.stringify(v))

class FakeControlPlane {
  constructor({ now = () => Date.now() / 1000, ttlS = 120 } = {}) {
    this.url = 'https://cc.example.test'
    this.now = now
    this.ttlS = ttlS
    this.e = loadEmbedded()
    this.cat = loadCatalog()
    const key = this.e.runtimeKeygen(SEED)
    this.kid = key.kid
    this.public = key.public_b64
    this.authEpoch = 1
    this.policyVersion = 1
    this.bundleEpoch = null // served instead of the current epoch (a lagging replica)
    this.tokens = new Map() // token -> {id, principal, workspace}
    this.revoked = new Set()
    this.placement = 'proxy_or_embedded'
    this.budget = null // {limit_micros, warn_pct, enforce}
    this.spentMicros = 0
    this.leases = new Map()
    this.leaseTtlS = 60
    this.records = []
    this.batches = []
    this.idempotency = new Set()
    this.settled = []
    this.hosts = new Map()
    this.calls = new Map()
    this.log = []
    this.down = false
    this.mode = 'shared'
    this.sp = new Map() // client_id -> [secret, principal, workspace]
    this.spLife = 900
    this.bundleBody = {} // merged into the signed bundle's body (proxy_urls, guard, workspace_name, ...)
    this.delay = {} // path -> ms before answering
    this.recordsStatus = null // {status, error} answered to the next records upload
    // fault and tamper hooks (embedded-faults.test.js)
    this.broken = {} // path -> an HTTP status to answer, or 'down' (a connection error)
    this.bundleFields = {} // merged into the signed bundle's top level (iss, aud, iat, v, ...)
    this.signSeed = null // sign bundles and leases with another key (an unknown kid)
    this.tamper = null // applied to the signed bundle token
    this.leaseTamper = null // applied to the signed lease token
    this.published = null // the keys /api/runtime/keys publishes (default: the signing key)
    this.served = [] // every signed bundle token served
    this.servedLeases = [] // every signed lease token served
    this.transport = (method, url, headers, body) => this.handle(method, url, headers, body)
  }

  token(principal = 'fin', workspace = 'ws_fin') {
    const t = this.cat.tokenMint()
    this.tokens.set(t.token, { id: t.token_id, principal, workspace })
    return t.token
  }

  tokenId(token) { return this.tokens.get(token).id }
  get keys() { return this.published ? this.published.map((k) => ({ ...k })) : [{ kid: this.kid, public: this.public }] }
  keyOf(seed) { const k = this.e.runtimeKeygen(seed); return { kid: k.kid, public: k.public_b64 } }
  signer() { return this.signSeed === null ? { seed: SEED, kid: this.kid } : { seed: this.signSeed, kid: this.keyOf(this.signSeed).kid } }
  requests(...paths) {
    let n = 0
    for (const [p, c] of this.calls) if (!paths.length || paths.includes(p)) n += c
    return n
  }

  answer(status, body, headers = {}) {
    return { status, headers, body: Buffer.from(JSON.stringify(body)) }
  }

  async handle(method, url, headers, body) {
    const u = new URL(url)
    const p = u.pathname
    this.calls.set(p, (this.calls.get(p) || 0) + 1)
    const h = {}
    for (const [k, v] of Object.entries(headers || {})) h[k.toLowerCase()] = v
    this.log.push({ method, path: p, headers: h })
    if (this.delay[p]) await new Promise((r) => setTimeout(r, this.delay[p]))
    if (this.down) throw new TypeError('fetch failed')
    const fault = this.broken[p]
    if (fault === 'down') throw new TypeError('fetch failed')
    if (typeof fault === 'number') {
      return this.answer(fault, { error: fault >= 500 ? 'upstream_error' : 'refused' }, fault >= 300 && fault < 400 ? { location: 'https://elsewhere.test/' } : {})
    }
    if (this.mode !== 'shared') return this.answer(404, { error: 'runtime_shared_only' })
    if (p === '/oauth/token') return this.oauth(body)
    if (p === '/api/runtime/keys') return this.answer(200, { iss: ISS, keys: this.keys })
    const caller = this.caller(h)
    if (caller.status) return caller
    const ws = u.searchParams.get('workspace')
    if (ws !== null && ws !== caller.workspace) return this.answer(403, { error: 'workspace_not_permitted' })
    if (p === '/api/runtime/policy') return this.policy(caller)
    if (p === '/api/runtime/epoch') {
      return this.answer(200, { auth_epoch: this.authEpoch, policy_version: this.policyVersion, now: Math.trunc(this.now()) })
    }
    if (p === '/api/runtime/lease') return this.lease(caller, h, JSON.parse(Buffer.from(body || 'null').toString()))
    if (p === '/api/runtime/records') return this.recordsRoute(caller, h, body)
    return this.answer(404, { error: 'not_found' })
  }

  caller(h) {
    const tok = h['x-cc-token']
    const ent = this.tokens.get(tok)
    if (!ent || this.revoked.has(tok)) return this.answer(401, { error: 'invalid_credential' })
    const caller = { principal: ent.principal, workspace: ent.workspace, aud: [ent.id], chain: [ent.principal], person: null }
    const ut = h['x-cc-user-token']
    if (ut !== undefined) {
      const p = this.tokens.get(ut)
      if (!p || this.revoked.has(ut)) return this.answer(401, { error: 'invalid_credential' })
      Object.assign(caller, { workspace: p.workspace, aud: [ent.id, p.id], chain: [p.principal, ent.principal], person: p.principal })
    }
    return caller
  }

  policy(caller) {
    if (this.placement !== 'proxy_or_embedded') return this.answer(403, { error: 'embedded_not_permitted' })
    const now = Math.trunc(this.now())
    const b = clone(worldBundle())
    const epoch = this.bundleEpoch || [this.authEpoch, this.policyVersion]
    Object.assign(b, {
      iss: ISS, aud: caller.aud, sub: caller.chain[0], chain: caller.chain, workspace: caller.workspace,
      credential_id: caller.aud[0], iat: now, ttl_s: this.ttlS, auth_epoch: epoch[0], policy_version: epoch[1],
    })
    b.body.compression_level = 0
    Object.assign(b.body, clone(this.bundleBody))
    if (this.budget) b.body.budget = { has_budget: true, enforce: this.budget.enforce, warn_pct: this.budget.warn_pct }
    Object.assign(b, clone(this.bundleFields))
    const out = this.e.runtimeSign({ kind: 'bundle', ...this.signer(), payload: b })
    if (!out.ok) throw new Error(`sign: ${JSON.stringify(out)}`)
    const token = this.tamper ? this.tamper(out.token) : out.token
    this.served.push(token)
    return this.answer(200, { bundle: token, now })
  }

  host(h, caller) {
    const hid = h['x-cc-host']
    if (!hid || !String(h['x-cc-sdk'] || '').startsWith('node/')) return this.answer(400, { error: 'host_required' })
    if (!this.hosts.has(hid)) this.hosts.set(hid, [caller.workspace, caller.principal])
    const [ws, pr] = this.hosts.get(hid)
    if (ws !== caller.workspace || (pr !== caller.chain[caller.chain.length - 1] && pr !== caller.principal)) {
      return this.answer(409, { error: 'host_conflict' })
    }
    return null
  }

  lease(caller, h, body) {
    const bad = this.host(h, caller)
    if (bad) return bad
    const now = Math.trunc(this.now())
    if (body.op === 'settle') {
      this.settled.push(body.lease_id)
      const l = this.leases.get(body.lease_id)
      if (l) l.state = 'settled'
      return this.answer(200, { lease_id: body.lease_id, state: 'settled', now })
    }
    if (this.placement !== 'proxy_or_embedded') return this.answer(403, { error: 'embedded_not_permitted' })
    if (!this.budget) return this.answer(200, { lease: null, reason: 'no_budget', now })
    const period = new Date(now * 1000).toISOString().slice(0, 7)
    let reserved = 0
    for (const v of this.leases.values()) if (v.state === 'active') reserved += v.micros
    const out = this.e.handle('lease_size', {
      workspace: caller.workspace, period, spent_micros: this.spentMicros, reserved_micros: reserved, ...this.budget,
    })
    if (!out.ok) throw new Error(`lease_size: ${JSON.stringify(out)}`)
    const leaseId = 'lse_' + crypto.randomBytes(10).toString('hex')
    this.leases.set(leaseId, { ...out.lease, state: 'active', host: h['x-cc-host'] })
    const payload = { ...out.lease, lease_id: leaseId, iat: now, ttl_s: this.leaseTtlS, iss: ISS, aud: caller.aud }
    const signed = this.e.runtimeSign({ kind: 'lease', ...this.signer(), payload })
    if (!signed.ok) throw new Error(`sign lease: ${JSON.stringify(signed)}`)
    const token = this.leaseTamper ? this.leaseTamper(signed.token) : signed.token
    this.servedLeases.push(token)
    return this.answer(200, { lease: token, reason: out.reason, now })
  }

  recordsRoute(caller, h, body) {
    const bad = this.host(h, caller)
    if (bad) return bad
    if (this.recordsStatus) {
      const { status, error, retryAfter } = this.recordsStatus
      this.recordsStatus = null
      return this.answer(status, { error }, retryAfter ? { 'retry-after': String(retryAfter) } : {})
    }
    const key = h['idempotency-key']
    if (!key) return this.answer(400, { error: 'idempotency_key_required' })
    if (this.idempotency.has(key)) return this.answer(200, { accepted: 0, refused: 0, refusals: [], replayed: true })
    const raw = h['content-encoding'] === 'gzip' ? zlib.gunzipSync(body) : Buffer.from(body)
    const batch = JSON.parse(raw.toString('utf8'))
    const facts = { org: 'org_default', workspace: caller.workspace, principal: caller.chain[caller.chain.length - 1], chain: [caller.chain[caller.chain.length - 1]] }
    if (caller.person) facts.user_chain = caller.chain
    const out = this.e.handle('ingest_check', { batch, facts })
    if (!out.ok) throw new Error(`ingest: ${JSON.stringify(out)}`)
    this.idempotency.add(key)
    this.batches.push({ key, host: h['x-cc-host'], user: h['x-cc-user-token'] !== undefined, raw, records: batch })
    this.records.push(...(out.accepted || []))
    const refusals = (out.refused || []).map((r) => ({ index: r.index, code: r.code }))
    return this.answer(200, { accepted: (out.accepted || []).length, refused: refusals.length, refusals })
  }

  oauth(body) {
    const form = new URLSearchParams(Buffer.from(body || '').toString())
    const ent = this.sp.get(form.get('client_id'))
    if (form.get('grant_type') !== 'client_credentials' || !ent || ent[0] !== form.get('client_secret') || ent[2] !== form.get('workspace')) {
      return this.answer(401, { error: 'invalid_client' })
    }
    return this.answer(200, { access_token: this.token(ent[1], ent[2]), token_type: 'Bearer', expires_in: this.spLife })
  }
}

module.exports = { FakeControlPlane, GOLDENS, SEED, ISS, worldBundle }
