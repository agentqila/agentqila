'use strict'
// Node embedded compression (C3 R3 Task 8, CT21): the Rust body compressor (`compressBody`, the walker Python embedded
// binds too) between `pre` and `admit`, at the bundle's level, for Anthropic messages and OpenAI chat. Every served
// corpus entry, run through the real SDK clients on the fake control plane at O2, reaches the provider with the
// proxy's compressed bytes (python/tests/data/embedded_golden/proxy.json), which are the bytes Python embedded
// forwards (python/tests/test_embedded_corpus.py asserts the same golden). Fail closed: a compressor that fails
// forwards the guarded body uncompressed.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { FakeControlPlane, GOLDENS } = require('./fake-control-plane')
const { golden } = require('./fake-provider')
const { runEntry, spyCloses, wantSummaries } = require('./corpus-placement')
const { Runtime } = require('../embedded')
const { loadNative } = require('../catalog')

const ROOT = path.join(__dirname, '..', '..', '..')
const PROXY = JSON.parse(fs.readFileSync(path.join(ROOT, 'python', 'tests', 'data', 'embedded_golden', 'proxy.json'), 'utf8'))
const WORLD = JSON.parse(fs.readFileSync(path.join(GOLDENS, 'world.json'), 'utf8'))
const ENV = { CC_VAULT_KEY: WORLD.config.vault_key, CC_MODERATION_LEXICON: path.join(GOLDENS, WORLD.config.lexicon) }
const SERVED = PROXY.entries.filter((p) => p.forwarded_body !== null)

function world(gid, level) {
  const cp = new FakeControlPlane()
  cp.bundleBody = { workspace_name: 'Finance', compression_level: level }
  const setup = golden(gid).setup
  if (setup.lease) {
    cp.budget = { limit_micros: setup.lease.limit_micros, warn_pct: setup.lease.warn_pct, enforce: setup.lease.enforce }
    cp.spentMicros = setup.lease.spent_snapshot_micros
  }
  if (setup.guard_rules) cp.bundleBody.guard = { rules: setup.guard_rules, fail: 'open' }
  if (setup.responses) cp.bundleBody.responses = setup.responses // r15 / r16 (C3 R4 Task 13)
  const rt = new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, background: false, environ: ENV })
  return { cp, rt }
}

test('the served corpus is non-empty and has both families', () => {
  assert.ok(SERVED.length >= 20)
  assert.ok(SERVED.some((p) => golden(p.id).family === 'anthropic') && SERVED.some((p) => golden(p.id).family !== 'anthropic'))
})

for (const p of SERVED) {
  test(`at O2 ${p.id} (${p.name}) forwards the proxy's compressed bytes`, async () => {
    const { rt } = world(p.id, 2)
    const spy = spyCloses()
    let out
    try { out = await runEntry(rt, p.id) } finally { spy.restore() }
    assert.deepEqual(out.provider, [p.forwarded_body])
    assert.deepEqual(spy.seen.map((c) => c.decision_summary).filter((s) => s), wantSummaries(p), 'the summary is still the proxy\'s')
    await rt.close()
  })
}

test('compression off (level 0) forwards the guarded body as before', async () => {
  const p = SERVED.find((x) => golden(x.id).family !== 'anthropic' && x.forwarded_body !== golden(x.id).expect.forwarded_body)
  assert.ok(p, 'an OpenAI entry whose compressed body differs')
  const { rt } = world(p.id, 0)
  const out = await runEntry(rt, p.id)
  assert.deepEqual(out.provider, [golden(p.id).expect.forwarded_body])
  await rt.close()
})

test('the binding answers JSON with a body only when something changed, and throws a code on a bad family', () => {
  const n = loadNative()
  assert.equal(typeof n.compressBody, 'function')
  const same = JSON.parse(n.compressBody('openai_chat', JSON.stringify({ model: 'm', messages: [{ role: 'user', content: 'hi' }] }), JSON.stringify({ level: 'O0' })))
  assert.equal(same.body, null)
  assert.throws(() => n.compressBody('nope', '{}', ''), /bad_family/)
})

test('fail closed: a compressor that throws forwards the guarded body uncompressed', async () => {
  const p = SERVED.find((x) => golden(x.id).family !== 'anthropic' && x.forwarded_body !== golden(x.id).expect.forwarded_body)
  const n = loadNative()
  const orig = n.compressBody
  n.compressBody = () => { throw new Error('boom') }
  try {
    const { rt } = world(p.id, 2)
    const out = await runEntry(rt, p.id)
    assert.deepEqual(out.provider, [golden(p.id).expect.forwarded_body])
    await rt.close()
  } finally { n.compressBody = orig }
})

// C3 R4 Task 11 (RA39): the Responses create route compresses like chat; input_tokens and stored-response routes do not.
const rows = JSON.stringify(Array.from({ length: 40 }, (_, i) => ({ id: i, name: `item-${i}`, ok: i % 2 === 0, owner: `team-${i % 4}` })), null, 2)
const RESPONSES_BODY = { model: 'gpt-4o', instructions: 'Answer from the tool output only.', input: [
  { role: 'user', content: [{ type: 'input_text', text: 'Review the data.' }] },
  { type: 'function_call', call_id: 'c1', name: 'Bash', arguments: '{"command": "cat x"}' },
  { type: 'function_call_output', call_id: 'c1', output: rows },
  { role: 'user', content: 'What failed?' }] }

test('a Responses create is compressed with the bytes the Rust compressor writes; a continuation is not changed', async () => {
  const n = loadNative()
  const raw = Buffer.from(JSON.stringify(RESPONSES_BODY))
  const want = JSON.parse(n.compressBody('openai_responses', raw.toString('utf8'), JSON.stringify({ level: 'O2', workspace: 'ws_fin' })))
  assert.equal(typeof want.body, 'string', 'the JSON function_call_output is rewritten')
  const cp = new FakeControlPlane()
  cp.bundleBody = { workspace_name: 'Finance', compression_level: 2 }
  const rt = new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport, background: false, environ: {} })
  const hdrs = [['content-type', 'application/json']]
  const call = await rt.begin('/v1/responses', hdrs, raw)
  assert.equal(Buffer.from(call.body).toString('utf8'), want.body)
  assert.equal(call.compression, 'compressed')
  assert.ok(JSON.parse(want.body).input[2].output.includes('[40]{'))
  call.close()
  const next = Buffer.from(JSON.stringify({ model: 'gpt-4o', previous_response_id: 'resp_1', input: 'And the logs?' }))
  const cont = await rt.begin('/v1/responses', hdrs, next)
  const wantNext = JSON.parse(n.compressBody('openai_responses', next.toString('utf8'), JSON.stringify({ level: 'O2', workspace: 'ws_fin' })))
  assert.equal(Buffer.from(cont.body).toString('utf8'), wantNext.body ?? next.toString('utf8'), 'only the new input is a slot: no history')
  cont.close()
  const count = await rt.begin('/v1/responses/input_tokens', hdrs, raw)
  assert.equal(Buffer.from(count.body).toString('utf8'), raw.toString('utf8'), 'a count request is not compressed')
  count.close()
  await rt.close()
})
