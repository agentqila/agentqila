'use strict'
const { test } = require('node:test')
const assert = require('node:assert/strict')
const http = require('node:http')
const path = require('node:path')
const { RuleEngine, RuleHost, GuardBlocked, RulesError, RulesUnavailable, guardFetch, wrapAnthropic } = require('../rules')

const T0 = 1791779400
const PANIC_TOKEN = 'cc-rules: panic on the next engine call (tests only)'
const BODY = { model: 'claude-opus-5-5', max_tokens: 1024, messages: [{ role: 'user', content: 'hello' }] }
const rule = (id, then, extra = {}) => ({ id, on: 'before_request', scope: 'session', when: { all: [{ metric: 'request.model', op: 'starts_with', value: 'claude' }] }, then, ...extra })
const WASM_PATH = path.join(__dirname, '..', '..', '..', 'crates', 'cc-wasm', 'pkg-node', 'cc_wasm.js')

function listen(handler) {
  return new Promise((resolve) => {
    const s = http.createServer(handler)
    s.listen(0, '127.0.0.1', () => resolve({ s, url: `http://127.0.0.1:${s.address().port}` }))
  })
}

async function upstream() {
  const seen = []
  const srv = await listen((req, res) => {
    let b = ''
    req.on('data', (c) => { b += c })
    req.on('end', () => {
      seen.push(b)
      res.setHeader('content-type', 'application/json')
      res.end(JSON.stringify({ id: 'msg', model: JSON.parse(b).model, content: [{ type: 'text', text: 'ok' }], usage: { input_tokens: 1000000, output_tokens: 10 } }))
    })
  })
  return { ...srv, seen }
}

test('warn: the exact bytes go upstream and the app hears the warning', async () => {
  const up = await upstream()
  const warns = []
  const host = new RuleHost({ rules: [rule('w', [{ action: 'warn' }])], onWarn: (m) => warns.push(m) })
  const text = JSON.stringify(BODY)
  const res = await guardFetch(host, { runId: 'run-1' })(`${up.url}/v1/messages`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: text })
  assert.equal(res.status, 200)
  assert.equal((await res.json()).id, 'msg')
  assert.equal(up.seen[0], text)
  assert.equal(warns.length, 1)
  assert.match(warns[0], /^Context Compiler guard: /)
  up.s.close()
})

test('block: GuardBlocked and nothing is sent', async () => {
  const up = await upstream()
  const host = new RuleHost({ rules: [rule('b', [{ action: 'block', message: 'no' }])] })
  const f = guardFetch(host, { runId: 'run-2' })
  await assert.rejects(f(`${up.url}/v1/messages`, { method: 'POST', body: JSON.stringify(BODY) }), (e) => e instanceof GuardBlocked && /^Context Compiler guard: /.test(e.message) && e.outcome.block.rule_id === 'b')
  assert.equal(up.seen.length, 0)
  up.s.close()
})

test('switch_model: only the model changes', async () => {
  const up = await upstream()
  const host = new RuleHost({ rules: [rule('s', [{ action: 'switch_model', to: 'claude-sonnet-5-5' }])] })
  await guardFetch(host, { runId: 'run-3' })(`${up.url}/v1/messages`, { method: 'POST', body: JSON.stringify(BODY) })
  assert.deepEqual(JSON.parse(up.seen[0]), { ...BODY, model: 'claude-sonnet-5-5' })
  up.s.close()
})

test('usage reported by after() feeds later spend rules', async () => {
  const records = []
  const host = new RuleHost({ rules: [{ ...rule('spend', [{ action: 'warn' }]), when: { all: [{ metric: 'session.cost_usd', op: '>', value: 1 }] } }], onRecord: (r) => records.push(r) })
  const g1 = await host.before({ run_id: 'run-4', now: T0 }, BODY)
  assert.deepEqual(g1.warnings, [])
  host.after({ run_id: 'run-4', request_id: g1.requestId, usage: { input_tokens: 1000000, output_tokens: 0 }, now: T0 + 1 })
  const g2 = await host.before({ run_id: 'run-4', now: T0 + 60 }, { ...BODY, messages: [...BODY.messages, { role: 'assistant', content: 'hi' }, { role: 'user', content: 'more' }] })
  assert.equal(g2.warnings.length, 1)
  assert.ok(records.some((r) => r.type === 'firing' && r.firing.rule_id === 'spend'))
})

test('throttles wait through the injected sleep, capped at 60 s', async () => {
  const slept = []
  let clock = T0
  const host = new RuleHost({ rules: [rule('rl', [{ action: 'rate_limit', per_min: 1, max_wait_s: 60, over: 'warn' }])], sleep: async (ms) => { slept.push(ms) }, now: () => clock })
  await host.before({ run_id: 'run-5' }, BODY)
  clock += 1
  await host.before({ run_id: 'run-5' }, BODY)
  assert.equal(slept.length, 1)
  assert.ok(slept[0] > 0 && slept[0] <= 60000, String(slept[0]))
})

const SLOT_RULES = [
  { id: 'one-sub', on: 'before_request', scope: 'session', when: { all: [{ metric: 'request.is_subagent', op: '==', value: true }] }, then: [{ action: 'max_concurrent_subagents', n: 1, max_wait_s: 5, over: 'block' }] },
  { id: 'sub-sonnet', on: 'before_request', scope: 'session', when: { all: [{ metric: 'request.model', op: 'starts_with', value: 'claude-opus' }] }, then: [{ action: 'switch_model', to: 'claude-sonnet-5-5' }] },
]

test('a request queued for a subagent slot sleeps what slotWait says, then sends its final body', async () => {
  let clock = T0
  const slept = []
  const records = []
  let host = null
  let first = null
  host = new RuleHost({
    rules: SLOT_RULES, now: () => clock, onRecord: (r) => records.push(r),
    sleep: async (ms) => { slept.push(ms); clock += ms / 1000; if (slept.length === 2) host.done(first) },
  })
  const g0 = await host.before({ run_id: 'sub-0', root_run_id: 'root' }, BODY)
  first = { run_id: 'sub-0', root_run_id: 'root', request_id: g0.requestId }
  const g1 = await host.before({ run_id: 'sub-1', root_run_id: 'root' }, BODY)
  assert.equal(slept.length, 2)
  assert.ok(slept.every((ms) => ms >= 1 && ms <= 1000), String(slept))
  assert.equal(g1.body.model, 'claude-sonnet-5-5')
  assert.equal(g1.outcome.request.model, 'claude-sonnet-5-5')
  const f = records.find((r) => r.type === 'firing' && r.request_id === g1.requestId && r.firing.rule_id === 'sub-sonnet')
  assert.equal(f.firing.outcome, 'done')
  assert.equal(records.filter((r) => r.type === 'firing' && r.request_id === g1.requestId && r.firing.rule_id === 'one-sub').length, 1, 'the queued request is recorded once, with its final outcome')
})

test('a slot wait that runs out blocks with the engine message, edits overridden', async () => {
  let clock = T0
  const records = []
  const host = new RuleHost({ rules: SLOT_RULES, now: () => clock, sleep: async (ms) => { clock += ms / 1000 }, onRecord: (r) => records.push(r) })
  await host.before({ run_id: 'sub-0', root_run_id: 'root' }, BODY)
  let message = null
  await assert.rejects(host.before({ run_id: 'sub-1', root_run_id: 'root' }, BODY), (e) => {
    assert.ok(e instanceof GuardBlocked)
    assert.ok(e.message.length > 0)
    assert.ok(e.outcome.edits.every((x) => x.outcome === 'overridden'))
    message = e.message
    return true
  })
  const ev = records.find((r) => r.type === 'guard_event' && r.run_id === 'sub-1')
  assert.equal(ev.event.action, 'block')
  assert.equal(ev.event.message, message)
  assert.ok(clock - T0 <= 6, 'gave up at the rule budget')
})

test('tool results in the body and tool calls in the response are noted by the engine', async () => {
  const records = []
  const host = new RuleHost({
    rules: [
      { id: 'tool-err', on: 'tool_result', scope: 'session', when: { all: [{ metric: 'tool.consecutive_errors', op: '>=', value: 1 }] }, then: [{ action: 'tag', label: 'err' }] },
      { id: 'reads', on: 'tool_call', scope: 'session', when: { all: [{ metric: 'tool.name', op: '==', value: 'Read' }] }, then: [{ action: 'tag', label: 'read' }] },
    ],
    onRecord: (r) => records.push(r),
  })
  const g = await host.before({ run_id: 'run-t', now: T0 }, BODY)
  host.after({ run_id: 'run-t', request_id: g.requestId, usage: { input_tokens: 1, output_tokens: 1 }, content: [{ type: 'tool_use', id: 'tu1', name: 'Read', input: { p: 1 } }], now: T0 + 1 })
  assert.ok(records.some((r) => r.type === 'tag' && r.params.label === 'read'))
  const body = { ...BODY, messages: [...BODY.messages, { role: 'assistant', content: [{ type: 'tool_use', id: 'tu1', name: 'Read', input: { p: 1 } }] }, { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'tu1', is_error: true, content: 'boom' }] }] }
  await host.before({ run_id: 'run-t', now: T0 + 2 }, body)
  assert.ok(records.some((r) => r.type === 'tag' && r.params.label === 'err' && r.request_id === null))
})

test('notify: webhooks go out in the background, formatted by the engine', async () => {
  const got = []
  const hook = await listen((req, res) => { let b = ''; req.on('data', (c) => { b += c }); req.on('end', () => setTimeout(() => { got.push(JSON.parse(b)); res.end('ok') }, 300)) })
  const records = []
  const host = new RuleHost({ rules: [rule('ping', [{ action: 'notify', channel: 'ops' }], { name: 'Ops ping' })], channels: { ops: { kind: 'webhook', url: `${hook.url}/hook`, format: 'slack' } }, onRecord: (r) => records.push(r) })
  const t0 = Date.now()
  await host.before({ run_id: 'run-6' }, BODY)
  assert.ok(Date.now() - t0 < 250, 'the request did not wait for the webhook')
  await host.flush()
  assert.match(got[0].text, /^AgentQila: Ops ping — rule fired \(session run-6, \$0\.00\)$/)
  assert.ok(records.some((r) => r.type === 'notify' && r.channel === 'ops' && r.outcome === 'done'))
  hook.s.close()
})

test('webhook failures retry twice, then report failed: <status>', async () => {
  let hits = 0
  const hook = await listen((req, res) => { hits += 1; res.statusCode = 503; res.end() })
  const records = []
  const host = new RuleHost({ rules: [rule('ping', [{ action: 'notify', channel: 'ops' }])], channels: { ops: { kind: 'webhook', url: hook.url, format: 'json' } }, sleep: async () => {}, onRecord: (r) => records.push(r) })
  await host.before({ run_id: 'run-7' }, BODY)
  await host.flush()
  assert.equal(hits, 3)
  assert.ok(records.some((r) => r.type === 'notify' && r.outcome === 'failed: HTTP 503'))
  assert.ok(!JSON.stringify(records).includes(hook.url), 'the webhook URL is never in a record')
  hook.s.close()
})

test('record actions and status-line notices reach the app', async () => {
  const records = []
  const host = new RuleHost({ rules: [rule('t', [{ action: 'tag', label: 'pricey' }, { action: 'notify', channel: 'sl' }])], channels: { sl: { kind: 'statusline' } }, onRecord: (r) => records.push(r) })
  await host.before({ run_id: 'run-8' }, BODY)
  assert.ok(records.some((r) => r.type === 'tag' && r.params.label === 'pricey' && r.run_id === 'run-8'))
  assert.match(host.notices[0].message, /^AgentQila: t/)
})

test('missing addon passes requests through', async () => {
  const errors = []
  const host = new RuleHost({ rules: [rule('b', [{ action: 'block' }])], loadNative: () => { throw new Error('no addon') }, onError: (e) => errors.push(e) })
  const g = await host.before({ run_id: 'run-9' }, BODY)
  assert.equal(g.body, BODY)
  assert.equal(errors.length, 1)
  assert.ok(errors[0] instanceof RulesUnavailable)
  await host.before({ run_id: 'run-9' }, BODY)
  assert.equal(errors.length, 1, 'reported once, at construction')
})

test('engine panic fails open', async () => {
  const errors = []
  const host = new RuleHost({ rules: [rule('b', [{ action: 'block' }])], onError: (e) => errors.push(e) })
  host.engine._n.armTestPanic(PANIC_TOKEN)
  const g = await host.before({ run_id: 'run-10' }, BODY)
  assert.equal(g.body, BODY)
  assert.match(errors[0].message, /cc-rules engine panic/)
  await assert.rejects(host.before({ run_id: 'run-10' }, BODY), GuardBlocked)
})

test('wrapAnthropic guards messages.create and reports usage and tool calls', async () => {
  const sent = []
  const client = { messages: { create: async (p) => { sent.push(p); return { model: p.model, content: [{ type: 'tool_use', id: 'tu1', name: 'Read', input: { a: 1 } }], usage: { input_tokens: 10, output_tokens: 1 } } } } }
  const records = []
  const host = new RuleHost({ rules: [rule('s', [{ action: 'switch_model', to: 'claude-sonnet-5-5' }]), { id: 'reads', on: 'tool_call', scope: 'session', when: { all: [{ metric: 'tool.name', op: '==', value: 'Read' }] }, then: [{ action: 'tag', label: 'read' }] }], onRecord: (r) => records.push(r) })
  wrapAnthropic(client, host, { runId: 'run-11' })
  const res = await client.messages.create(BODY)
  assert.equal(sent[0].model, 'claude-sonnet-5-5')
  assert.equal(res.content[0].id, 'tu1')
  assert.ok(records.some((r) => r.type === 'tag' && r.rule_id === 'reads' && r.run_id === 'run-11'))
  const blocked = new RuleHost({ rules: [rule('b', [{ action: 'block' }])] })
  const client2 = { messages: { create: async (p) => { sent.push(p); return {} } } }
  wrapAnthropic(client2, blocked, { runId: 'run-12' })
  await assert.rejects(client2.messages.create(BODY), GuardBlocked)
  assert.equal(sent.length, 1)
})

test('the WASM build runs under the same RuleHost, with advisory throttles', async () => {
  const wasm = require(WASM_PATH)
  const engine = RuleEngine.fromRaw(new wasm.RuleEngine(1000), { notifyMessage: (j) => wasm.rules_notify_message(j) })
  engine.loadRules([rule('rl', [{ action: 'rate_limit', per_min: 1, max_wait_s: 60, over: 'warn' }]), rule('sl', [{ action: 'notify', channel: 'sl' }])])
  const slept = []
  const records = []
  let clock = T0
  const host = new RuleHost({ engine, throttle: 'advisory', channels: { sl: { kind: 'statusline' } }, sleep: async (ms) => { slept.push(ms) }, now: () => clock, onRecord: (r) => records.push(r) })
  await host.before({ run_id: 'run-13' }, BODY)
  clock += 1
  await host.before({ run_id: 'run-13' }, BODY)
  assert.deepEqual(slept, [])
  assert.ok(records.some((r) => r.type === 'throttle' && r.wait_ms > 0))
  assert.equal(host.notices.length, 2)
})

test('a WASM trap: the engine is re-created with every setter replayed, and the trapped call fails open', async () => {
  const wasm = require(WASM_PATH)
  let made = 0
  let trapNext = false
  // a raw engine whose next call traps like a poisoned instance (WebAssembly.RuntimeError)
  const create = () => {
    made += 1
    const raw = new wasm.RuleEngine(1000)
    return new Proxy(raw, {
      get(target, prop) {
        const v = target[prop]
        if (typeof v !== 'function') return v
        return (...args) => {
          if (trapNext) { trapNext = false; throw new WebAssembly.RuntimeError('unreachable') }
          return v.apply(target, args)
        }
      },
    })
  }
  const engine = RuleEngine.fromRaw(create(), { notifyMessage: (j) => wasm.rules_notify_message(j), create })
  engine.loadRules([{ id: 'stopper', on: 'before_request', scope: 'session', when: { all: [{ metric: 'request.model', op: 'starts_with', value: 'claude' }] }, then: [{ action: 'switch_model', to: 'claude-sonnet-5-5' }] }])
  engine.setStops(['run-stopped'])
  engine.setDayOffset(3600)
  engine.setDayBase('2026-10-14', 1.5)
  engine.setBase({ root_run_id: 'run-x', family_cost: 2, turns: 1 })
  const errors = []
  const host = new RuleHost({ engine, onError: (e) => errors.push(e), now: () => T0 })
  trapNext = true
  const g = await host.before({ run_id: 'run-14' }, BODY)
  assert.equal(g.body, BODY, 'the trapped call fails open')
  assert.ok(errors[0] instanceof WebAssembly.RuntimeError)
  assert.equal(made, 2, 'a fresh engine was made')
  assert.equal(host.engine, engine, 'the app keeps the same engine object')
  assert.ok(engine.rules().some((r) => r.id === 'stopper'), 'rules replayed')
  assert.equal((await host.before({ run_id: 'run-14' }, BODY)).body.model, 'claude-sonnet-5-5')
  await assert.rejects(host.before({ run_id: 'run-stopped' }, BODY), GuardBlocked, 'stops replayed')
  assert.deepEqual([...engine._setters.values()].map((c) => c[0]).sort(), ['loadRules', 'setBase', 'setDayBase', 'setDayOffset', 'setStops'])
})

test('the engine rate gate: one webhook per rule, channel and scope a minute; a failure re-opens in 10 s', async () => {
  const statuses = [503, 503, 503, 200, 200]
  let hits = 0
  const hook = await listen((req, res) => { req.resume(); res.statusCode = statuses[Math.min(hits, statuses.length - 1)]; hits += 1; res.end() })
  let clock = T0
  const records = []
  const host = new RuleHost({ rules: [rule('ping', [{ action: 'notify', channel: 'ops' }])], channels: { ops: { kind: 'webhook', url: hook.url } }, sleep: async () => {}, now: () => clock, onRecord: (r) => records.push(r) })
  const outcomes = async () => { await host.flush(); return records.filter((r) => r.type === 'notify').map((r) => r.outcome) }
  await host.before({ run_id: 'run-r' }, BODY)
  assert.deepEqual(await outcomes(), ['failed: HTTP 503'])
  clock += 1
  await host.before({ run_id: 'run-r' }, BODY)
  assert.deepEqual(await outcomes(), ['failed: HTTP 503', 'skipped: rate'], 'a dead webhook is not retried on every firing')
  for (const step of [10, 1, 30]) {
    clock += step
    await host.before({ run_id: 'run-r' }, BODY)
    await host.flush()
  }
  assert.deepEqual(await outcomes(), ['failed: HTTP 503', 'skipped: rate', 'done', 'skipped: rate', 'skipped: rate'])
  assert.equal(hits, 4, '3 attempts for the failure, then one send')
  clock += 60
  await host.before({ run_id: 'run-r' }, BODY)
  assert.equal((await outcomes()).at(-1), 'done')
  hook.s.close()
})

test('an edited body drops the caller content-length (any header shape)', async () => {
  const up = await upstream()
  const host = new RuleHost({ rules: [rule('s', [{ action: 'switch_model', to: 'claude-sonnet-5-5' }])] })
  const text = JSON.stringify(BODY)
  const len = String(Buffer.byteLength(text))
  const f = guardFetch(host, { runId: 'run-cl' })
  for (const headers of [{ 'Content-Length': len, 'content-type': 'application/json' }, [['content-length', len]], new Headers({ 'content-length': len })]) {
    const res = await f(`${up.url}/v1/messages`, { method: 'POST', headers, body: text })
    assert.equal(res.status, 200)
  }
  assert.equal(up.seen.length, 3)
  for (const b of up.seen) assert.equal(JSON.parse(b).model, 'claude-sonnet-5-5')
  up.s.close()
})

/* A streaming upstream: each request gets its headers and a first event; the test ends or breaks it. */
async function streamingUpstream() {
  const open = []
  const seen = []
  const srv = await listen((req, res) => {
    let b = ''
    req.on('data', (c) => { b += c })
    req.on('end', () => {
      seen.push(JSON.parse(b))
      res.writeHead(200, { 'content-type': 'text/event-stream' })
      res.write('event: message_start\ndata: {}\n\n')
      open.push(res)
    })
  })
  return { ...srv, open, seen }
}

function countDone(host) {
  const calls = []
  const orig = host.done.bind(host)
  host.done = (c) => { calls.push(c.request_id); orig(c) }
  return calls
}

test('a streamed request holds its subagent slot until the stream ends', async () => {
  const up = await streamingUpstream()
  const host = new RuleHost({ rules: [SLOT_RULES[0]] })
  const init = { method: 'POST', body: JSON.stringify({ ...BODY, stream: true }) }
  const res1 = await guardFetch(host, { runId: 'sub-a', rootRunId: 'root-s' })(`${up.url}/v1/messages`, init)
  const second = guardFetch(host, { runId: 'sub-b', rootRunId: 'root-s' })(`${up.url}/v1/messages`, init)
  await new Promise((r) => setTimeout(r, 400))
  assert.equal(up.seen.length, 1, 'the second subagent request waits while the first stream is open')
  const text = res1.text()
  up.open[0].end('event: message_stop\ndata: {}\n\n')
  assert.match(await text, /message_stop/)
  const res2 = await second
  assert.equal(res2.status, 200)
  assert.equal(up.seen.length, 2)
  await res2.body.cancel()
  for (const r of up.open) r.destroy()
  up.s.close()
})

test('a streamed response releases its request once on error, cancel or abort', async () => {
  const up = await streamingUpstream()
  const host = new RuleHost({ rules: [] })
  const calls = countDone(host)
  const init = { method: 'POST', body: JSON.stringify({ ...BODY, stream: true }) }
  const f = guardFetch(host, { runId: 'run-se' })
  const r1 = await f(`${up.url}/v1/messages`, init)
  const read1 = r1.text()
  up.open[0].destroy() // the upstream breaks mid-stream
  await assert.rejects(read1)
  assert.equal(calls.length, 1)
  const r2 = await f(`${up.url}/v1/messages`, init)
  await r2.body.cancel() // the app cancels the body
  assert.equal(calls.length, 2)
  const ac = new AbortController()
  const r3 = await f(`${up.url}/v1/messages`, { ...init, signal: ac.signal })
  const read3 = r3.text()
  ac.abort() // the app aborts the request
  await assert.rejects(read3)
  assert.equal(calls.length, 3)
  assert.equal(new Set(calls).size, 3, 'each request released exactly once')
  for (const r of up.open) r.destroy()
  up.s.close()
})

test('wrapAnthropic streams release their request when iteration ends, fails, stops or aborts', async () => {
  const events = (n, fail = false) => {
    const controller = new AbortController()
    return {
      controller,
      async *[Symbol.asyncIterator]() {
        for (let i = 0; i < n; i++) yield { type: 'event', i }
        if (fail) throw new Error('stream broke')
      },
    }
  }
  let next = null
  const client = { messages: { create: async () => next } }
  const host = new RuleHost({ rules: [] })
  const calls = countDone(host)
  wrapAnthropic(client, host, { runId: 'run-ws' })
  next = events(3)
  const s1 = await client.messages.create({ ...BODY, stream: true })
  assert.equal(calls.length, 0, 'not released while the stream is open')
  let n = 0
  for await (const ev of s1) { void ev; n += 1 }
  assert.equal(n, 3)
  assert.equal(calls.length, 1)
  next = events(3, true)
  const s2 = await client.messages.create({ ...BODY, stream: true })
  await assert.rejects((async () => { for await (const ev of s2) void ev })(), /stream broke/)
  assert.equal(calls.length, 2)
  next = events(3)
  const s3 = await client.messages.create({ ...BODY, stream: true })
  for await (const ev of s3) { void ev; break }
  assert.equal(calls.length, 3, 'leaving the loop early releases it')
  next = events(3)
  const s4 = await client.messages.create({ ...BODY, stream: true })
  s4.controller.abort()
  assert.equal(calls.length, 4, 'an abort releases it')
  for await (const ev of s4) void ev
  assert.equal(calls.length, 4, 'and only once')
  assert.equal(new Set(calls).size, 4)
})

test('a failure after the engine registered the request still releases it', async () => {
  const errors = []
  const host = new RuleHost({ rules: [rule('w', [{ action: 'warn' }])], onError: (e) => errors.push(e) })
  const calls = countDone(host)
  host._report = () => { throw new Error('boom') }
  const g = await host.before({ run_id: 'run-rel' }, BODY)
  assert.equal(g.body, BODY)
  assert.equal(errors[0].message, 'boom')
  assert.deepEqual(calls, [g.requestId])
})

test('the remembered setters are bounded, the oldest base going first', () => {
  const wasm = require(WASM_PATH)
  const engine = RuleEngine.fromRaw(new wasm.RuleEngine(10), { maxTracked: 3 })
  engine.loadRules([])
  for (let i = 0; i < 5; i++) engine.setBase({ root_run_id: `root-${i}`, family_cost: i })
  assert.deepEqual([...engine._setters.keys()], ['loadRules', 'setBase:root-3', 'setBase:root-4'])
})

test('an invalid rule set throws RulesError from the constructor (native), instead of disabling every rule', () => {
  const errors = []
  assert.throws(() => new RuleHost({ rules: [{ id: 'bad', on: 'before_request', scope: 'nowhere', then: [] }], onError: (e) => errors.push(e) }),
    (e) => e instanceof RulesError && e.errors.length > 0)
  assert.equal(errors.length, 0, 'a config error is thrown, not reported as a request failure')
})

test('an invalid rule set throws RulesError from the constructor (WASM engine)', () => {
  const wasm = require(WASM_PATH)
  const engine = RuleEngine.fromRaw(new wasm.RuleEngine(1000), { notifyMessage: (j) => wasm.rules_notify_message(j) })
  assert.throws(() => new RuleHost({ engine, rules: [{ id: 'bad', on: 'before_request', scope: 'nowhere', then: [] }] }),
    (e) => e instanceof RulesError && e.errors.length > 0)
})

test('without rules the built-in rules still run', async () => {
  const host = new RuleHost({})
  assert.ok(host.engine.rules().some((r) => r.id === 'builtin.session_usd'))
})

/* Runs full GCs until `done()` or a bound: FinalizationRegistry callbacks run after a collection, on a later task. */
async function collectUntil(done) {
  for (let i = 0; i < 100 && !done(); i++) {
    globalThis.gc()
    await new Promise((r) => setTimeout(r, 10))
  }
}
const needsGc = { skip: typeof globalThis.gc !== 'function' && 'run node with --expose-gc' }

test('an unread guardFetch stream releases its request once when garbage-collected', needsGc, async () => {
  const host = new RuleHost({ rules: [] })
  const calls = countDone(host)
  const fakeFetch = async () => new Response(new ReadableStream({ start(c) { c.enqueue(new TextEncoder().encode('event: ping\n\n')) } }), { status: 200 })
  const f = guardFetch(host, { runId: 'run-gc', fetch: fakeFetch })
  const init = { method: 'POST', body: JSON.stringify({ ...BODY, stream: true }) }
  await (async () => { await f('http://x/v1/messages', init) })() // dropped unread
  assert.equal(calls.length, 0, 'held while the stream may still be read')
  await collectUntil(() => calls.length > 0)
  assert.equal(calls.length, 1)
  const read = await f('http://x/v1/messages', init) // read, then cancelled by the app: released by the cancel only
  const reader = read.body.getReader()
  const first = await reader.read()
  assert.equal(first.done, false)
  await reader.cancel()
  assert.equal(calls.length, 2)
  await collectUntil(() => false)
  assert.equal(calls.length, 2, 'a stream that ended is not released again by the finalizer')
})

test('a wrapAnthropic stream never iterated releases its request once when garbage-collected', needsGc, async () => {
  const client = { messages: { create: async () => ({ controller: new AbortController(), async *[Symbol.asyncIterator]() { yield { type: 'event' } } }) } }
  const host = new RuleHost({ rules: [] })
  const calls = countDone(host)
  wrapAnthropic(client, host, { runId: 'run-gc2' })
  await (async () => { await client.messages.create({ ...BODY, stream: true }) })()
  assert.equal(calls.length, 0)
  await collectUntil(() => calls.length > 0)
  assert.equal(calls.length, 1)
  const s = await client.messages.create({ ...BODY, stream: true })
  for await (const ev of s) void ev
  assert.equal(calls.length, 2)
  await collectUntil(() => false)
  assert.equal(calls.length, 2)
})

test('releaseWhenCollected: end releases once and leaves nothing for the finalizer', () => {
  const { _releaseWhenCollected } = require('../rule-host')
  let n = 0
  const r = _releaseWhenCollected(() => { n += 1 })
  const target = {}
  assert.equal(r.track(target), target)
  r.end()
  assert.equal(n, 1)
  assert.equal(require('../rules')._releaseWhenCollected, undefined, 'not part of the public API')
})
