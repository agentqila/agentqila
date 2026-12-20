'use strict'
// Task 13: the run client (the wrap adapter's id or a `client` option, resolved in Rust) and usage-only backpressure.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const { FakeControlPlane } = require('./fake-control-plane')
const { Runtime } = require('../embedded')

const PATH = '/v1/messages'
const HEADERS = { 'content-type': 'application/json' }
const BODY = JSON.stringify({ model: 'claude-sonnet-4-5', max_tokens: 10, messages: [{ role: 'user', content: 'hi' }] })
const REPLY = JSON.stringify({ id: 'msg_1', type: 'message', role: 'assistant', model: 'claude-sonnet-4-5',
  content: [{ type: 'text', text: 'hi' }], stop_reason: 'end_turn', usage: { input_tokens: 5, output_tokens: 2 } })

const make = (cp, client) => new Runtime({ url: cp.url, credential: cp.token(), workspace: 'ws_fin', transport: cp.transport,
  background: false, environ: {}, client })

async function clientOf(rt, adapter) {
  const call = await rt.begin(PATH, HEADERS, BODY, { adapter })
  assert.ok(call.reply(200, REPLY).ok)
  call.close()
  const kinds = rt._usage.map(([, r]) => r.kind)
  const begins = rt._usage.filter(([, r]) => r.kind === 'run_begin').map(([, r]) => r.client)
  if (begins.length) assert.ok(kinds.indexOf('run_begin') < kinds.indexOf('usage'), JSON.stringify(kinds))
  return begins
}

test('setClient precedence: a valid explicit client wins; otherwise the run is embedded_sdk (never the adapter id)', async () => {
  for (const [client, adapter, expect] of [[null, 'anthropic', ['embedded_sdk']], ['My_Bot', 'anthropic', ['my_bot']],
    ['bad\u0001label', 'openai', ['embedded_sdk']], ['x'.repeat(33), null, ['embedded_sdk']], [null, null, ['embedded_sdk']]]) {
    const rt = make(new FakeControlPlane(), client)
    assert.deepEqual(await clientOf(rt, adapter), expect, JSON.stringify([client, adapter]))
    await rt.close()
  }
})

test('run_begin rows do not count toward usage backpressure', async () => {
  const rt = make(new FakeControlPlane(), 'my_bot')
  await clientOf(rt, 'anthropic')
  const g = rt._usage[0][0]
  rt._usage.length = 0
  rt._telemetry.length = 0 // the agent row registered by clientOf also counts toward backpressure (since a6618511)
  for (let i = 0; i < 49_999; i++) { rt._usage.push([g, { kind: 'run_begin' }]); rt._usage.push([g, { kind: 'usage' }]) }
  const call = await rt.begin(PATH, HEADERS, BODY) // 49,999 usage rows (and as many run_begin): admitted
  call.reply(200, REPLY); call.close()
  await assert.rejects(rt.begin(PATH, HEADERS, BODY), (e) => e.code === 'records_backpressure')
  rt._usage.length = 0
  await rt.close()
})
