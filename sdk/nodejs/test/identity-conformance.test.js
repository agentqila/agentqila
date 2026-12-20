'use strict'
// cc-identity conformance on the Node binding: every case (crates/cc-identity/tests/conformance/*.json) through the
// shared runner, and the contract 5 delegation cases (crates/cc-identity/tests/conformance/delegation/*.json,
// `{name, op, in, out, also?}` sent as `{v: 5, op, ...in}`, exact match) on the raw addon and through the wrapper.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { loadNative } = require('../catalog')
const { loadIdentity, IDENTITY_CONTRACT, MIRROR_CONTRACT, DELEGATION_CONTRACT, DELEGATION_OPS, UNSUPPORTED_CORE } = require('../identity')

const CONFORMANCE = path.join(__dirname, '..', '..', '..', 'crates', 'cc-identity', 'tests', 'conformance')
const onDisk = (dir) => fs.readdirSync(dir).filter((f) => f.endsWith('.json')).length
const runner = () => import(pathToFileURL(path.join(CONFORMANCE, 'run.mjs')).href)

test('every identity conformance case on the Node binding', async (t) => {
  const { loadCases, runCase, MIN_CASES, IDENTITY_OPS } = await runner()
  const n = loadNative()
  assert.deepEqual(n.identityContracts(), [1, 2, 3, 4, 5, 6])
  assert.ok(IDENTITY_OPS[1].includes('jwt_validate'))
  assert.deepEqual(IDENTITY_OPS[2], ['uc_translate_grants', 'mirror_diff'])
  assert.deepEqual(IDENTITY_OPS[4], ['runtime_keygen', 'runtime_sign', 'runtime_verify'])
  const cases = loadCases()
  assert.ok(cases.length >= MIN_CASES && MIN_CASES >= 30, `${cases.length} cases`)
  assert.equal(cases.length, onDisk(CONFORMANCE))
  let run = 0
  for (const c of cases) await t.test(c.file, async () => { run += 1; assert.deepEqual(await runCase(n, c), []) })
  assert.equal(run, onDisk(CONFORMANCE))
})

const DELEGATION = path.join(CONFORMANCE, 'delegation')

test('every contract 5 delegation case on the Node binding, exact match', async () => {
  const { IDENTITY_OPS } = await runner()
  assert.deepEqual(IDENTITY_OPS[5], DELEGATION_OPS)
  const n = loadNative()
  const id = loadIdentity()
  const cases = fs.readdirSync(DELEGATION).filter((f) => f.endsWith('.json')).sort()
  assert.ok(cases.length >= 30, `${cases.length} cases`)
  let pairs = 0
  for (const file of cases) {
    const c = JSON.parse(fs.readFileSync(path.join(DELEGATION, file), 'utf8'))
    for (const p of [{ op: c.op, in: c.in, out: c.out }, ...(c.also ?? []).map((a) => ({ op: a.op ?? c.op, in: a.in, out: a.out }))]) {
      assert.ok(IDENTITY_OPS[5].includes(p.op), `${file}: ${p.op}`)
      const got = JSON.parse(n.identityHandle(JSON.stringify({ v: 5, op: p.op, ...p.in })))
      assert.deepEqual(got, p.out, `${file}: ${c.name}`)
      // The wrapper answers the core's answer whenever the core answers ok or refuses (only errors are rewritten).
      if (!('error' in p.out)) assert.deepEqual(id.handleDelegation(p.op, p.in), p.out, `${file}: wrapper`)
      pairs += 1
    }
  }
  assert.ok(pairs >= 200, `${pairs} pairs`)
})

test('the delegation wrappers answer through the core and fail closed', () => {
  const id = loadIdentity()
  assert.equal(DELEGATION_CONTRACT, 5)
  assert.ok(id.supportedDelegation)
  const seed = Buffer.from(Array.from({ length: 32 }, (_, i) => i)).toString('base64')
  const pwk = Buffer.from(Array.from({ length: 32 }, (_, i) => 64 + i)).toString('base64')
  const key = { kid: 'rk_56475aa75463474c', public: 'A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg=' }
  const t = id.ticketNew()
  assert.equal(t.ok, true)
  assert.match(t.ticket, /^cca2a_[A-Za-z0-9_-]{43}$/)
  assert.notEqual(id.ticketNew().ticket, t.ticket)
  assert.equal(id.ticketHash(t.ticket), t.hash)
  assert.equal(id.ticketHash('cca2a_x'), null)
  const row = { ticket_hash: t.hash, task_id: 'a2at_x', workspace_id: 'ws', chain: ['usr_a', 'asset_b'], depth: 1, audience: 'asset_b', expires_at: 200, ended_at: null, epoch: 3 }
  assert.deepEqual(id.ticketAdmit({ presented: t.ticket, credential: { principal: 'asset_b', workspace: 'ws' }, row, epoch: 3, now: 100 }),
    { ok: true, chain: ['usr_a', 'asset_b'], depth: 1, task: 'a2at_x', workspace: 'ws' })
  assert.deepEqual(id.ticketAdmit({ presented: t.ticket, credential: { principal: 'asset_b', workspace: 'ws' }, row, epoch: 4, now: 100 }),
    { ok: false, reason: 'ticket_revoked', status: 401 })
  const pw = id.pairwise(pwk, 'a2a_1', 'usr_alice')
  assert.match(pw, /^ccp_[a-z2-7]{26}$/)
  assert.notEqual(pw, id.pairwise(pwk, 'a2a_2', 'usr_alice'))
  const a = id.assertion({ seed, pairwise_key: pwk, iss: 'https://cc.example.com/a2a', agent: 'a2a_b', task: 'a2at_t', chain: ['usr_alice', 'asset_a'], subject: 'pairwise', iat: 1000, ttl_s: 60 })
  assert.equal(a.ok, true)
  const v = id.verifyAssertion(a.assertion, [key], { iss: 'https://cc.example.com/a2a', aud: 'a2a_b', now: 1010 })
  assert.deepEqual(v.chain, [id.pairwise(pwk, 'a2a_b', 'usr_alice'), id.pairwise(pwk, 'a2a_b', 'asset_a')])
  assert.equal(v.ttl_s, 50)
  const card = id.cardSign(seed, key.kid, { name: 'B', skills: [] })
  assert.deepEqual(id.cardVerify(card, [key]), { ok: true, kid: key.kid })
  assert.deepEqual(id.cardVerify({ ...card, name: 'C' }, [key]), { ok: false, refuse: 'invalid_signature' })
  assert.equal(id.a2aJwk(seed).kty, 'OKP')
  // Fail closed: an unknown op, bad input, a core error.
  assert.equal(id.handleDelegation('jwt_validate').refuse, 'unknown_op')
  assert.equal(id.cardSign(seed, 'rk_0000000000000000', { name: 'B' }), null)
  assert.equal(id.pairwise('x', 'a', 'p'), null)
  assert.equal(id.a2aJwk('x'), null)
  const e = id.ticketAdmit({ presented: 'x' })
  assert.equal(e.ok, false)
  assert.equal(e.reason, 'invalid_request')
})

test('the delegation wrappers refuse an old core or a throwing binding', () => {
  const old = loadIdentity({ loadNative: () => ({ identityContracts: () => [1, 2, 3, 4], identityHandle: () => '{"ok":true}' }) })
  assert.equal(old.supportedDelegation, false)
  assert.deepEqual(old.ticketNew(), { ok: false, error: UNSUPPORTED_CORE, reason: UNSUPPORTED_CORE, refuse: UNSUPPORTED_CORE, status: 503 })
  const boom = loadIdentity({ loadNative: () => ({ identityContracts: () => [5], identityHandle: () => { throw new Error('x') } }) })
  assert.equal(boom.ticketAdmit({}).reason, 'engine_error')
  assert.equal(boom.ticketHash('x'), null)
  const odd = loadIdentity({ loadNative: () => ({ identityContracts: () => [5], identityHandle: () => '[1]' }) })
  assert.equal(odd.verifyAssertion('x', [], {}).ok, false)
})

test('the mirror wrappers answer through the core and fail closed', () => {
  const id = loadIdentity()
  assert.equal(IDENTITY_CONTRACT, 1)
  assert.equal(MIRROR_CONTRACT, 2)
  assert.ok(id.supported && id.supportedMirror)
  const t = id.ucTranslateGrants(
    [{ full_name: 'main.s', type: 'schema', owner: 'nkk@q.ic', grants: [], tags: [{ key: 'PII' }] }], { 'nkk@q.ic': 'usr_a' })
  assert.deepEqual(t, {
    grants: [{ principal: 'usr_a', full_name: 'main.s', privilege: 'browse' }],
    labels: [{ full_name: 'main.s', label: 'pii' }], unmatched: [],
  })
  const empty = { nodes: [], grants: [], labels: [] }
  const gone = { nodes: [], grants: [{ principal: 'usr_a', full_name: 'main', privilege: 'read' }], labels: [] }
  const d = id.mirrorDiff(gone, empty)
  assert.equal(d.withdraw, true)
  assert.deepEqual(d.remove.grants, gone.grants)
  assert.deepEqual(id.mirrorDiff(empty, empty), { add: empty, change: empty, remove: empty, withdraw: false })
  // Fail closed: bad input, duplicate keys, contract 1 for a mirror op.
  assert.equal(id.ucTranslateGrants('bad', {}), null)
  assert.equal(id.ucTranslateGrants([], { a: 5 }), null)
  assert.equal(id.mirrorDiff({}, {}), null)
  assert.equal(id.handle('mirror_diff', { current: {}, desired: {} }).error, 'unknown_op')
  assert.equal(id.handle('secret_check', { secret: 's', hash: 'not-hex' }).matches, false)
})

test('the mirror wrappers refuse an old core, an odd answer or a throwing binding', () => {
  const sent = []
  const old = loadIdentity({ loadNative: () => ({ identityContracts: () => [1], identityHandle: (r) => { sent.push(r); return '{"ok":true}' } }) })
  assert.equal(old.supportedMirror, false)
  assert.equal(old.handleMirror('mirror_diff').error, UNSUPPORTED_CORE)
  assert.equal(old.mirrorDiff({}, {}), null)
  assert.equal(sent.length, 0)
  const odd = loadIdentity({ loadNative: () => ({ identityContracts: () => [1, 2], identityHandle: () => '{"ok":true,"grants":"all","labels":[],"unmatched":[]}' }) })
  assert.equal(odd.ucTranslateGrants([], {}), null)
  const boom = loadIdentity({ loadNative: () => ({ identityContracts: () => [1, 2], identityHandle: () => { throw new Error('x') } }) })
  assert.equal(boom.ucTranslateGrants([], {}), null)
  assert.equal(boom.handle('org_role', {}).error, 'engine_error')
  const spy = loadIdentity({ loadNative: () => ({ identityContracts: () => [1, 2], identityHandle: (r) => { sent.push(JSON.parse(r)); return '{"ok":true}' } }) })
  spy.handleMirror('mirror_diff', { v: 1, op: 'x' })
  assert.deepEqual([sent[0].v, sent[0].op], [2, 'mirror_diff'])
})
