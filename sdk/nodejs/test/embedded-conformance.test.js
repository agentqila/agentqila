'use strict'
// The embedded SDK on the Node binding (`context-compiler/embedded`), on the raw addon (JSON text in and out):
//  - crates/cc-identity/tests/conformance/runtime/*.json: identity contract 4 (runtime signing) {name, op, in, out,
//    also?}, exact match; the shared runner (run.mjs) lists the ops;
//  - crates/cc-embed/tests/conformance/bundle/*.json, crates/cc-embed/tests/conformance/ingest/*.json,
//    crates/cc-embed/tests/conformance/lease/*.json, crates/cc-embed/tests/conformance/tool_execute/*.json and
//    crates/cc-embed/tests/conformance/conversation/*.json: cc-embed contract 1 {name, why, op, in, out, exact,
//    absent?}; the tool_execute cases also through Runtime.toolExecute;
//  - crates/cc-embed/tests/runtime/*.json: the proxy goldens through the runtime's per-call sequence
//    (EmbedRuntime / EmbedCall): pre, admit, reply or event + finish, close.
// The same files run in Rust and in python/tests/test_embedded_core.py.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { loadNative } = require('../catalog')
const { loadEmbedded, Call, UNSUPPORTED_CORE } = require('../embedded-core')

const CRATES = path.join(__dirname, '..', '..', '..', 'crates')
const EMBED = path.join(CRATES, 'cc-embed', 'tests')
const RUNTIME_DIR = path.join(EMBED, 'runtime')

test('presence decisions match the shared Rust and Python contract fixtures', () => {
  const core = loadEmbedded()
  const cases = ['presence', 'application'].flatMap(name => JSON.parse(fs.readFileSync(path.join(EMBED, 'conformance', name + '.json'), 'utf8')))
  for (const c of cases) {
    const { v, op, ...fields } = c.request
    assert.deepEqual(core.handle(op, fields), c.response)
  }
})

// Integers beyond 2^53 and numbers written as floats (`120.0`, `1e2`) do not survive JSON.parse / stringify; outside
// strings they are carried as a marked string and written back verbatim when the request text is built.
const NUM = /"[^"\\]*(?:\\.[^"\\]*)*"|(?<![\w.+-])(-?(?:\d{16,}|\d+(?:\.\d+(?:[eE][+-]?\d+)?|[eE][+-]?\d+)))(?![\w.])/g
const marked = (text) => text.replace(NUM, (m, n) => (n === undefined ? m : `"@@num:${n}@@"`))
const wire = (v) => JSON.stringify(v).replace(/"@@num:([^"@]+)@@"/g, '$1')
const readJson = (file) => JSON.parse(marked(fs.readFileSync(file, 'utf8')))
const files = (dir) => fs.readdirSync(dir).filter((f) => f.endsWith('.json') && f !== 'world.json').sort()
  .map((f) => ({ file: f, ...readJson(path.join(dir, f)) }))

const contains = (got, want) => {
  if (want !== null && typeof want === 'object' && !Array.isArray(want)) {
    return got !== null && typeof got === 'object' && !Array.isArray(got) && Object.entries(want).every(([k, v]) => k in got && contains(got[k], v))
  }
  try { assert.deepEqual(got, want); return true } catch { return false }
}

test('the addon answers the embedded contracts', () => {
  const n = loadNative()
  assert.deepEqual(n.identityContracts(), [1, 2, 3, 4, 5, 6])
  assert.deepEqual(n.embedContracts(), [1])
  assert.equal(loadEmbedded().supported, true)
})

test('every contract 4 runtime signing case, exact match', async () => {
  const { IDENTITY_OPS } = await import(pathToFileURL(path.join(CRATES, 'cc-identity', 'tests', 'conformance', 'run.mjs')).href)
  assert.deepEqual(IDENTITY_OPS[4], ['runtime_keygen', 'runtime_sign', 'runtime_verify'])
  const n = loadNative()
  const cases = files(path.join(CRATES, 'cc-identity', 'tests', 'conformance', 'runtime'))
  assert.ok(cases.length >= 25, `${cases.length} cases`)
  for (const c of cases) {
    const pairs = [{ op: c.op, in: c.in, out: c.out }, ...(c.also ?? []).map((a) => ({ op: a.op ?? c.op, in: a.in, out: a.out }))]
    for (const p of pairs) {
      const got = JSON.parse(marked(n.identityHandle(wire({ v: 4, op: p.op, ...p.in }))))
      assert.deepEqual(got, p.out, `${c.file}: ${c.name}`)
    }
  }
})

const EMBED_OPS = ['bundle_compile', 'bundle_parse', 'bundle_open', 'bundle_tools', 'ingest_check', 'lease_size', 'lease_admit',
  'tool_execute', 'conversation_id']

for (const [sub, min] of [['bundle', 40], ['ingest', 20], ['lease', 20], ['tool_execute', 30], ['conversation', 10]]) {
  test(`every cc-embed ${sub} case on the Node binding`, () => {
    const n = loadNative()
    const e = loadEmbedded()
    const cases = files(path.join(EMBED, 'conformance', sub))
    assert.ok(cases.length >= min, `${cases.length} cases`)
    for (const c of cases) {
      assert.ok(EMBED_OPS.includes(c.op), `${c.file}: ${c.op}`)
      const text = n.embedHandle(wire({ v: 1, op: c.op, ...c.in }))
      const got = JSON.parse(marked(text))
      assert.ok(c.exact === true ? deepEq(got, c.out) : contains(got, c.out), `${c.file}: ${c.name}\n  want ${JSON.stringify(c.out)}\n  got  ${text.slice(0, 600)}`)
      const lower = text.toLowerCase()
      assert.deepEqual((c.absent ?? []).filter((s) => lower.includes(s.toLowerCase())), [], `${c.file}: leaked`)
      assert.deepEqual(e.handle(c.op, JSON.parse(wire(c.in))), JSON.parse(wire(got)), `${c.file}: wrapper`)
    }
  })
}

function deepEq(a, b) { try { assert.deepEqual(a, b); return true } catch { return false } }

test('every tool_execute case through Runtime.toolExecute; conversationId is the op under the vault key', () => {
  const e = loadEmbedded()
  const num = (v) => (typeof v === 'string' && v.startsWith('@@num:') ? Number(v.slice(6, -2)) : v)
  const cases = files(path.join(EMBED, 'conformance', 'tool_execute'))
  for (const c of cases) {
    const f = { ...c.in, now: num(c.in.now) }
    const { runtime } = e.runtimeFromPayload(f.payload, { vault_key: '7'.repeat(64) }, null)
    if (!runtime) { assert.deepEqual(c.out, { ok: false, error: 'invalid_bundle' }, c.file); continue }
    const typed = typeof f.request_id === 'string' && typeof f.now === 'number' && typeof f.key === 'string' &&
      f.run_id !== null && f.server !== null &&
      Object.keys(f).every((k) => ['payload', 'request_id', 'now', 'key', 'run_id', 'server'].includes(k))
    if (!typed) continue
    const got = runtime.toolExecute(f.request_id, f.now, f.key, f.run_id ?? null, f.server ?? null)
    if (c.out.ok) assert.deepEqual(JSON.parse(wire(got)), JSON.parse(wire(c.out)), c.file)
    else assert.deepEqual([got.ok, got.outcome, got.records], [false, 'withheld', []], c.file)
  }
  const { runtime } = e.runtimeFromPayload(cases[0].in.payload, { vault_key: '7'.repeat(64) }, null)
  const want = e.handle('conversation_id', { key: '7'.repeat(64), framework: 'langgraph', thread: 't-1' }).conversation
  assert.equal(runtime.conversationId('langgraph', 't-1'), want)
  assert.equal(runtime.conversationId('langgraph', ''), null)
  const boom = new (Object.getPrototypeOf(runtime).constructor)({ toolExecute () { throw new Error('x') } })
  assert.deepEqual([boom.toolExecute('r1', 1, 'search').ok, boom.toolExecute('r1', 1, 'search').outcome], [false, 'withheld'])
})

// ---- the runtime, held to the proxy goldens ----

const RUNTIME_CALLS = ['pre', 'admit', 'reply', 'event', 'finish', 'close']
test('the wrapper and the addon have every runtime call', () => {
  for (const m of RUNTIME_CALLS) assert.equal(typeof Call.prototype[m], 'function', m)
  const native = loadNative()
  for (const m of [...RUNTIME_CALLS, 'usage']) assert.equal(typeof native.EmbedCall.prototype[m], 'function', m)
})

const world = () => JSON.parse(fs.readFileSync(path.join(RUNTIME_DIR, 'world.json'), 'utf8'))

function start(w, setup) {
  const bundle = JSON.parse(JSON.stringify(w.bundle))
  if (setup.guard_rules !== undefined) bundle.body.guard.rules = setup.guard_rules
  if (setup.budget !== undefined) bundle.body.budget = setup.budget
  if (setup.responses !== undefined) bundle.body.responses = setup.responses // r15 / r16 (C3 R4 Task 13)
  const c = w.config
  const cfg = { vault_key: c.vault_key, workspace_name: c.workspace_name, lexicon: fs.readFileSync(path.join(RUNTIME_DIR, c.lexicon), 'utf8') }
  const { runtime, answer } = loadEmbedded().runtimeFromPayload(JSON.stringify(bundle), cfg, setup.lease ?? null)
  assert.ok(runtime, JSON.stringify(answer))
  return runtime
}

/** An earlier turn of the case's conversation (e24) through `rt`, its answers unchecked: the runtime keeps what a call
 * leaves behind between a client's turns. */
function drive(rt, w, c, turn, k) {
  const call = rt.call(`req-${c.id}-t${k}`, w.config.now)
  const body = Buffer.from(JSON.stringify(turn.request), 'utf8')
  const pre = call.pre(c.route, c.headers, body)
  if (pre.action === 'forward' && !call.admit(pre.body ?? body).refuse) {
    call.reply(turn.provider_reply.status, Buffer.from(JSON.stringify(turn.provider_reply.body), 'utf8'))
  }
  call.close()
}

function replay(w, c) {
  const exp = c.expect
  const bad = []
  const rt = start(w, c.setup ?? {})
  ;(c.earlier ?? []).forEach((turn, k) => drive(rt, w, c, turn, k))
  const call = rt.call(`req-${c.id}`, w.config.now)
  // a retrieve (r21) has no request body
  const body = c.request === null ? Buffer.alloc(0) : Buffer.from(JSON.stringify(c.request), 'utf8')
  const text = JSON.stringify(exp.client_reply).replace('<period_end>', w.period.end).replace('<period>', w.period.key)
  const expectedClient = JSON.parse(text)
  const pre = call.pre(c.route, c.headers, body)
  let forwarded = pre.body ?? body
  let refused = pre.refuse
  if (pre.action === 'forward') {
    const admit = call.admit(forwarded)
    forwarded = admit.body ?? forwarded
    refused = admit.refuse
  }
  let client
  if (refused) {
    if (exp.forwarded_body !== null) bad.push('refused, the proxy forwarded')
    client = { status: refused.status, body: refused.body }
    const got = { status: refused.status, component: refused.component, code: refused.code }
    if (!deepEq(got, exp.refused)) bad.push(`refused ${JSON.stringify(got)} != ${JSON.stringify(exp.refused)}`)
  } else {
    const fwd = forwarded.length ? JSON.parse(forwarded.toString('utf8')) : ''
    if (!deepEq(fwd, exp.forwarded_body)) bad.push('forwarded body differs')
    if (exp.refused !== null) bad.push('forwarded, the proxy refused')
    const p = c.provider_reply
    if (p.status === 200 && Array.isArray(p.body)) {
      const frames = []
      for (const f of p.body) {
        const out = call.event(typeof f.data === 'string' ? f.data : JSON.stringify(f.data), f.event ?? null)
        assert.ok(out.ok, JSON.stringify(out))
        frames.push(...out.frames)
      }
      const fin = call.finish()
      assert.ok(fin.ok, JSON.stringify(fin))
      frames.push(...fin.frames)
      const one = (fr) => { let d; try { d = JSON.parse(fr.data) } catch { d = fr.data } return { event: fr.event, data: d } }
      client = { status: 200, body: frames.map(one) }
    } else {
      const raw = Buffer.from(JSON.stringify(p.body), 'utf8')
      const r = call.reply(p.status, raw)
      assert.ok(r.ok && r.refuse === null, `${c.id}: ${JSON.stringify(r)}`)
      client = { status: p.status, body: JSON.parse((r.body ?? raw).toString('utf8')) }
    }
  }
  if (!deepEq(client, expectedClient)) bad.push(`client reply ${JSON.stringify(client)} != ${JSON.stringify(expectedClient)}`)
  const closed = call.close()
  assert.ok(closed.ok, JSON.stringify(closed))
  const steps = closed.steps.map((s) => [s.component, s.action])
  if (!deepEq(steps, exp.steps)) bad.push(`steps ${JSON.stringify(steps)} != ${JSON.stringify(exp.steps)}`)
  if ((closed.decision_summary ?? null) !== exp.decision_summary) bad.push('decision summary differs')
  return bad.map((b) => `${c.id}: ${b}`)
}

test('every proxy golden through the runtime on the Node binding', () => {
  const w = world()
  const cases = files(RUNTIME_DIR)
  // one fixture per proxy golden (67: the corpus, e01-e25, r01-r22; scripts/goldens_to_fixtures.py)
  const goldens = JSON.parse(fs.readFileSync(path.join(__dirname, '..', '..', '..', 'python', 'tests', 'data', 'embedded_golden', 'proxy.json'), 'utf8'))
  assert.deepEqual(cases.map((c) => c.id).sort(), goldens.entries.map((g) => g.id).sort())
  const bad = cases.flatMap((c) => replay(w, c))
  assert.deepEqual(bad, [])
})

// ---- the signed path and the runtime's own misuse ----

const CONFIG = { vault_key: '7'.repeat(64) }
const signed = () => readJson(path.join(EMBED, 'conformance', 'bundle', '39-open-valid.json'))

test('a signed bundle opens a runtime; one that does not verify starts nothing', () => {
  const e = loadEmbedded()
  const c = signed()
  const f = c.in
  const open = (over = {}, cfg = CONFIG, lease = null) => e.openRuntime({ token: f.token, keys: f.keys, iss: f.iss, aud: f.aud, nowServer: f.now_server, config: cfg, lease, ...over })
  const ok = open()
  assert.deepEqual(ok.answer, { ok: true, ttl_s: c.out.ttl_s })
  assert.equal(ok.runtime.ttlS, c.out.ttl_s)
  assert.equal(ok.runtime.facts().workspace, c.out.facts.workspace)
  assert.deepEqual(ok.runtime.leaseStatus(f.now_server), { ok: true, verdict: null })
  const refuse = (r) => { assert.equal(r.runtime, null); assert.equal(r.answer.ok, false); return r.answer }
  assert.equal(refuse(open({ aud: ['tok_someone_else'] })).refuse, 'wrong_audience')
  assert.equal(refuse(open({ token: `${f.token.slice(0, -4)}AAAA` })).refuse, 'invalid_bundle')
  assert.equal(refuse(open({ nowServer: f.now_server + 10000 })).refuse, 'bundle_expired')
  assert.equal(refuse(open({ keys: [] })).ok, false)
  assert.equal(refuse(open({}, { vault_key: 'zz' })).error, 'invalid_key')
  assert.equal(refuse(open({}, CONFIG, { workspace: 'ws_other' })).error, 'invalid_lease')
})

test('a payload that does not parse starts nothing', () => {
  const e = loadEmbedded()
  for (const payload of ['{}', 'not json', JSON.stringify({ v: 9 })]) {
    const r = e.runtimeFromPayload(payload, CONFIG)
    assert.equal(r.runtime, null)
    assert.equal(r.answer.ok, false, payload)
  }
  assert.equal(e.runtimeFromPayload(JSON.stringify({ v: 9 }), CONFIG).answer.error, 'unsupported_contract')
})

test('a bad request id refuses every method; odd inputs never forward', () => {
  const rt = start(world(), {})
  const call = rt.call('not an id!', 1793000000)
  const out = call.pre('/v1/messages', [], Buffer.from('{}'))
  assert.deepEqual([out.ok, out.action, out.code], [false, 'refuse', 'invalid_request'])
  assert.equal(call.admit(Buffer.from('{}')).action, 'refuse')
  const r = call.reply(200, Buffer.from('{}'))
  assert.ok(!r.ok && r.refuse.status >= 400)
  assert.deepEqual(call.event('{}'), { ok: false, error: 'invalid_request', frames: [] })
  assert.deepEqual(call.close().records, [])
  const late = rt.call('req-1', 1793000000)
  assert.equal(late.admit(Buffer.from('{}')).action, 'refuse') // admit before pre
  const odd = rt.call('req-2', 1793000000)
  assert.equal(odd.pre('/v1/messages', { x: 'y' }, 5).action, 'refuse') // a body that is not bytes
  assert.equal(odd.pre(5, {}, Buffer.from('{}')).action, 'refuse')
  assert.equal(odd.usage({ a: 1n }, 1).ok, false)
  assert.equal(odd.reply('200', Buffer.from('{}')).ok, false)
})

test('the runtime signing ops through the wrapper', () => {
  const e = loadEmbedded()
  assert.deepEqual(e.runtimeKeygen('AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8='), { ok: true, kid: 'rk_56475aa75463474c', public_b64: 'A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg=' })
  assert.equal(e.runtimeHandle('jwt_validate').refuse, 'unknown_op')
  assert.equal(e.handle('gateway_inbound').refuse, 'unknown_op')
  assert.equal(e.runtimeKeygen('not base64').ok, false)
})

// ---- the wrappers fail closed ----

test('an old core, an odd answer or a throwing binding refuses', () => {
  const sent = []
  const old = loadEmbedded({ loadNative: () => ({ identityContracts: () => [1, 2, 3], embedContracts: () => [1], identityHandle: (r) => { sent.push(r); return '{"ok":true}' } }) })
  assert.equal(old.supported, false)
  assert.equal(old.runtimeVerify({}).refuse, UNSUPPORTED_CORE)
  assert.equal(old.handle('lease_size', {}).refuse, UNSUPPORTED_CORE)
  assert.deepEqual([old.openRuntime({ token: 't', keys: [], iss: 'i', aud: [], config: CONFIG }).runtime, old.runtimeFromPayload('{}', CONFIG).runtime], [null, null])
  assert.equal(sent.length, 0)
  const noClass = loadEmbedded({ loadNative: () => ({ identityContracts: () => [1, 2, 3, 4], embedContracts: () => [1], embedHandle: () => '{}', identityHandle: () => '{}' }) })
  assert.equal(noClass.supported, false)
  const base = { identityContracts: () => [1, 2, 3, 4], embedContracts: () => [1], EmbedRuntime: function EmbedRuntime() {}, EmbedTurns: function EmbedTurns() {} }
  const boom = loadEmbedded({ loadNative: () => ({ ...base, embedHandle: () => { throw new Error('x') }, identityHandle: () => '[1]' }) })
  assert.deepEqual([boom.handle('lease_size').ok, boom.handle('lease_size').refuse], [false, 'engine_error'])
  assert.equal(boom.runtimeKeygen('x').refuse, 'unreadable_answer')
  const seen = []
  const spy = loadEmbedded({ loadNative: () => ({ ...base, embedHandle: (r) => { seen.push(JSON.parse(r)); return '{"ok":true}' }, identityHandle: (r) => { seen.push(JSON.parse(r)); return '{"ok":true}' } }) })
  spy.handle('lease_size', { v: 99, op: 'x' })
  spy.runtimeVerify({ v: 99, op: 'x' })
  assert.deepEqual(seen.map((s) => [s.v, s.op]), [[1, 'lease_size'], [4, 'runtime_verify']])
  const dead = loadEmbedded({ loadNative: () => ({ ...base, embedHandle: () => '{}', identityHandle: () => '{}', EmbedRuntime: function EmbedRuntime() { throw new Error('boom') } }) })
  assert.deepEqual(dead.runtimeFromPayload('{}', CONFIG).answer.refuse, 'engine_error')
})

const native = (answers) => {
  const calls = []
  const m = (name) => (..._a) => { calls.push(name); const a = answers[name]; if (a instanceof Error) throw a; return a }
  return { calls, pre: m('pre'), admit: m('admit'), reply: m('reply'), event: m('event'), finish: m('finish'), usage: m('usage'), close: m('close') }
}

test('a throwing call is a refusal and poisoned', () => {
  const n = native({ pre: new Error('x'), admit: { meta: '{"ok":true,"action":"forward","refuse":null}' }, close: '{}' })
  const call = new Call(n)
  const out = call.pre('/v1/messages', [], Buffer.from('{}'))
  assert.deepEqual([out.action, out.code, out.ok], ['refuse', 'engine_error', false])
  assert.equal(call.admit(Buffer.from('{}')).action, 'refuse') // poisoned: not even asked
  assert.deepEqual(n.calls, ['pre'])
  assert.deepEqual(call.event('x'), { ok: false, error: 'engine_error', frames: [] })
  assert.deepEqual(call.close().records, [])
})

test('an unreadable answer never forwards', () => {
  for (const meta of ['not json', '[1]', '{"ok":true}', '{"action":"forward"}', 'null']) {
    const call = new Call(native({ pre: { meta }, reply: { meta }, event: meta }))
    assert.equal(call.pre('/v1/messages', [], Buffer.from('{}')).action, 'refuse', meta)
    const r = call.reply(200, Buffer.from('{}'))
    assert.ok(r.ok === false && r.refuse && r.body === null, meta)
    assert.deepEqual(call.event('x').frames, [], meta)
  }
})

test('a refusal the core gives passes through', () => {
  const refuse = JSON.stringify({ ok: true, action: 'refuse', refuse: { status: 403, code: 'tool_not_permitted', component: 'tool_filter', body: {}, headers: [] }, wait_ms: 0, steps: [] })
  const out = new Call(native({ pre: { meta: refuse } })).pre('/v1/messages', {}, Buffer.from('{}'))
  assert.deepEqual([out.ok, out.action, out.refuse.code, out.body], [true, 'refuse', 'tool_not_permitted', null])
  const fwd = JSON.stringify({ ok: true, action: 'forward', refuse: null, wait_ms: 0, steps: [] })
  const f = new Call(native({ pre: { meta: fwd, body: Buffer.from('{}') } })).pre('/v1/messages', {}, Buffer.from('{}'))
  assert.deepEqual([f.action, f.body.toString()], ['forward', '{}'])
})
