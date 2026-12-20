'use strict'
// C3 R3 Task 4 (CT11-CT14): OpenAI chat streams held back in embedded Node (the cc-embed runtime through the addon)
// and through the addon's standalone StreamGuard (the proxy's observer). Mirrors python/tests/test_openai_stream_guard.py
// and python/tests/_stream_leak.py: a secret of every type in the scanner's catalogue, split at every byte offset across
// 1, 2 and 7 chunks, with one and two choices, logprobs off and on, never reaches the client; the stream ends with each
// choice's finish_reason and [DONE]; the runtime and the guard send the same frames; a benign stream reassembles byte for
// byte; a binding fault mid-stream ends the stream with the marker.
const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { loadNative } = require('../catalog')
const { loadEmbedded } = require('../embedded-core')

const RUNTIME_DIR = path.join(__dirname, '..', '..', '..', 'crates', 'cc-embed', 'tests', 'runtime')
const MARKER = "[BLOCKED by guardrail 'secrets/detected']"
const BODY = 'Xq7Zt3Lm9Pw2Rk5Vn8Bc4Hd6Jf1Gs0Ya7Ue3Wq'
const AWS = 'AK' + 'IA' + BODY.toUpperCase().slice(0, 16)
const SECRETS = [
  ['aws_key', AWS, AWS],
  ['github_token', 'gh' + 'p_' + BODY.slice(0, 36), 'gh' + 'p_' + BODY.slice(0, 36)],
  ['anthropic_key', 'sk' + '-ant-api03-' + BODY.slice(0, 30), 'sk' + '-ant-api03-' + BODY.slice(0, 30)],
  ['openai_key', 'sk' + '-proj-' + BODY.slice(0, 32), 'sk' + '-proj-' + BODY.slice(0, 32)],
  ['generic_secret', 'pass' + 'word = "' + BODY.slice(0, 14) + '"', BODY.slice(0, 14)],
  ['url_credentials', 'postgres://admin:' + BODY.slice(0, 12) + '@db.internal/x', 'admin:' + BODY.slice(0, 12)],
  ['bearer_token', 'Bear' + 'er ' + BODY.slice(0, 28), BODY.slice(0, 28)],
]

const filler = (n) => 'lorem ipsum dolor sit amet, '.repeat(Math.floor(n / 28) + 1).slice(0, n)
function split(text, cuts) {
  const cs = [...new Set(cuts.filter((c) => c > 0 && c < text.length))].sort((a, b) => a - b)
  const out = []
  let at = 0
  for (const c of cs) { out.push(text.slice(at, c)); at = c }
  out.push(text.slice(at))
  return out
}
const chunk = (choices) => ({ id: 'chatcmpl-1', object: 'chat.completion.chunk', created: 7, model: 'gpt-4o', system_fingerprint: 'fp_1', choices })
function piece(index, text, lp) {
  const c = { index, delta: { content: text }, finish_reason: null }
  if (lp) c.logprobs = { content: [{ token: text, logprob: -0.5, bytes: [...Buffer.from(text)], top_logprobs: [] }], refusal: null }
  return c
}
function frames(choices, lp = false) {
  const out = choices.map((_, i) => JSON.stringify(chunk([{ index: i, delta: { role: 'assistant', content: '' }, finish_reason: null }])))
  const longest = Math.max(...choices.map((c) => c.length))
  for (let k = 0; k < longest; k++) choices.forEach((ps, i) => { if (k < ps.length) out.push(JSON.stringify(chunk([piece(i, ps[k], lp)]))) })
  choices.forEach((_, i) => {
    const c = { index: i, delta: {}, finish_reason: 'stop' }
    if (lp) c.logprobs = null
    out.push(JSON.stringify(chunk([c])))
  })
  out.push('[DONE]')
  return out
}
function reassemble(payloads, n) {
  const text = Array(n).fill('')
  const finished = Array(n).fill(false)
  for (const d of payloads) {
    if (d === '[DONE]') continue
    for (const c of JSON.parse(d).choices || []) {
      const t = (c.delta || {}).content
      if (typeof t === 'string') { assert.ok(!finished[c.index], 'content after the finish'); text[c.index] += t }
      if (c.finish_reason) finished[c.index] = true
    }
  }
  return { text, finished, done: payloads[payloads.length - 1] === '[DONE]' }
}
function assertClean(payloads, hidden, ctx) {
  const whole = payloads.join('')
  for (let i = 0; i + 6 <= hidden.length; i++) assert.ok(!whole.includes(hidden.slice(i, i + 6)), `${ctx}: ${hidden.slice(i, i + 6)} reached the client`)
}

function runtime(mode = 'block') {
  const w = JSON.parse(fs.readFileSync(path.join(RUNTIME_DIR, 'world.json'), 'utf8'))
  w.bundle.body.provider.on_secrets = mode
  const { runtime: rt, answer } = loadEmbedded().runtimeFromPayload(JSON.stringify(w.bundle), { vault_key: w.config.vault_key })
  assert.ok(rt, JSON.stringify(answer))
  return { rt, now: w.config.now }
}
const BLOCK = runtime('block')

function call({ rt, now }) {
  const c = rt.call('req-stream', now)
  const body = Buffer.from(JSON.stringify({ model: 'gpt-4o', stream: true, messages: [{ role: 'user', content: 'hi' }] }))
  const pre = c.pre('/v1/chat/completions', {}, body)
  assert.equal(pre.action, 'forward', JSON.stringify(pre))
  assert.equal(c.admit(pre.body || body).action, 'forward')
  return c
}
function embedded(payloads, r = BLOCK) {
  const c = call(r)
  const out = []
  for (const p of payloads) for (const f of c.event(p).frames) out.push(f.data)
  for (const f of c.finish().frames) out.push(f.data)
  const steps = c.close().steps.map((s) => (Array.isArray(s) ? s : [s.component, s.action]))
  return { out, action: (steps.find(([k]) => k === 'response_scan') || [])[1] }
}
function guarded(payloads, onSecrets) {
  const g = new (loadNative().StreamGuard)('openai_chat', onSecrets)
  const out = []
  for (const p of payloads) out.push(...g.feed(p))
  out.push(...g.finish())
  return { out, stats: JSON.parse(g.stats()) }
}

test('M1: no secret byte reaches the client at any split, and the runtime and the guard agree', () => {
  let n = 0
  for (const [kind, secret, hidden] of SECRETS) {
    const text = `${filler(300)} then ${secret} and ${filler(300)}`
    const start = text.indexOf(secret)
    for (let k = Math.max(0, start - 2); k < start + secret.length + 2; k++) {
      for (const cuts of [[], [k], [k - 40, k - 3, k, k + 1, k + 7, k + 50]]) {
        for (const two of [false, true]) {
          for (const lp of [false, true]) {
            const choices = [split(text, cuts)]
            if (two) choices.push(split(filler(700), [100, 350, 351, 600]))
            const ctx = `${kind} k=${k} pieces=${choices[0].length} n=${choices.length} lp=${lp}`
            const payloads = frames(choices, lp)
            const { out, action } = embedded(payloads)
            assertClean(out, hidden, ctx)
            const r = reassemble(out, choices.length)
            assert.ok(r.text[0].endsWith(MARKER), `${ctx}: no marker`)
            const before = r.text[0].slice(0, -MARKER.length)
            assert.ok(before.length <= start && text.startsWith(before), `${ctx}: the text before the secret changed`)
            assert.ok(r.finished.every(Boolean) && r.done, `${ctx}: the stream did not end normally`)
            if (two) assert.equal(r.text[1], filler(700), ctx)
            assert.equal(action, 'blocked', ctx)
            assert.deepEqual(guarded(payloads).out, out, `${ctx}: the guard and the runtime differ`)
            n++
          }
        }
      }
    }
  }
  assert.ok(n > 1000, String(n))
})

test('a benign stream reassembles byte for byte with its logprobs', () => {
  const text = Array.from({ length: 4000 }, (_, i) => ['alpha ', 'beta, ', 'gamma\n', 'déjà vu ', '42 '][i % 5]).join('')
  const cuts = []
  for (let at = 0, step = 1; at < text.length;) { at += step; step = (step % 37) + 3; cuts.push(at) }
  const pieces = split(text, cuts)
  const payloads = frames([pieces], true)
  const { out, action } = embedded(payloads)
  const r = reassemble(out, 1)
  assert.equal(r.text[0], text)
  assert.ok(r.finished[0] && r.done)
  assert.equal(action, 'passed')
  const tokens = out.filter((d) => d !== '[DONE]').flatMap((d) => JSON.parse(d).choices.flatMap((c) => ((c.logprobs || {}).content || []).map((e) => e.token)))
  assert.deepEqual(tokens, pieces)
  assert.deepEqual(guarded(payloads).out, out)
})

test('tool-call arguments are held whole and a secret withholds them', () => {
  const args = JSON.stringify({ cmd: `export K=${AWS}`, n: 2 })
  for (let i = 1; i < args.length; i += 3) {
    const payloads = [
      JSON.stringify(chunk([{ index: 0, delta: { role: 'assistant', content: null, tool_calls: [{ index: 0, id: 'call_1', type: 'function', function: { name: 'sh', arguments: '' } }] }, finish_reason: null }])),
      JSON.stringify(chunk([{ index: 0, delta: { tool_calls: [{ index: 0, function: { arguments: args.slice(0, i) } }] }, finish_reason: null }])),
      JSON.stringify(chunk([{ index: 0, delta: { tool_calls: [{ index: 0, function: { arguments: args.slice(i) } }] }, finish_reason: null }])),
      JSON.stringify(chunk([{ index: 0, delta: {}, finish_reason: 'tool_calls' }])),
      '[DONE]',
    ]
    const { out, action } = embedded(payloads)
    assert.ok(!out.join('').includes(AWS), `split ${i}`)
    const calls = out.filter((d) => d !== '[DONE]').flatMap((d) => JSON.parse(d).choices.flatMap((c) => (c.delta || {}).tool_calls || []))
    assert.deepEqual(calls.filter((c) => c.function.arguments).map((c) => c.function.arguments), ['{"withheld_by_content_moderation":"secret"}'])
    assert.equal(action, 'blocked')
    assert.deepEqual(guarded(payloads).out, out)
  }
})

test('warn mode forwards the secret and records warned', () => {
  const text = `${filler(300)} key ${AWS} ${filler(300)}`
  const payloads = frames([split(text, [310])])
  const { out, action } = embedded(payloads, runtime('warn'))
  assert.equal(reassemble(out, 1).text[0], text)
  assert.equal(action, 'warned')
  const g = guarded(payloads, 'warn')
  assert.deepEqual(g.out, out)
  assert.equal(g.stats.blocked, 0)
})

test('a binding fault mid-stream ends the stream with the marker', () => {
  const c = call(BLOCK)
  const real = c._native
  let n = 0
  c._native = new Proxy(real, { get: (t, k) => (k === 'event' ? (...a) => { if (++n === 4) throw new Error('binding fault'); return t.event(...a) } : (typeof t[k] === 'function' ? t[k].bind(t) : t[k])) })
  c._ender = c._native
  const text = `${filler(300)} then ${AWS} ${filler(300)}`
  const payloads = frames([split(text, [100, 330]), split(filler(500), [250])])
  const out = []
  for (const p of payloads) for (const f of c.event(p).frames) out.push(f.data)
  assert.ok(c.ended)
  for (const f of c.finish().frames) out.push(f.data)
  const r = reassemble(out, 2)
  assert.ok(!out.join('').includes(AWS))
  assert.ok(r.text.every((t) => t.endsWith(MARKER)) && r.finished.every(Boolean) && r.done, JSON.stringify(r))
  // the standalone guard: abort ends the stream the same way
  const g = new (loadNative().StreamGuard)('openai_chat')
  const gout = []
  for (const p of payloads.slice(0, 4)) gout.push(...g.feed(p))
  gout.push(...g.abort())
  assert.deepEqual(g.feed(payloads[4]), [])
  const rg = reassemble(gout, 2)
  assert.ok(rg.text.every((t) => t.endsWith(MARKER)) && rg.finished.every(Boolean) && rg.done)
  assert.equal(JSON.parse(g.stats()).error, true)
})

// fix round 1, I-4: Anthropic text held with cc_safety::stream_hold (a secret longer than the 256-character tail)
function anthEvents(pieces) {
  const ev = [['message_start', { type: 'message_start', message: { id: 'm', usage: { input_tokens: 3 } } }],
    ['content_block_start', { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } }],
    ...pieces.map((p) => ['content_block_delta', { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text: p } }]),
    ['content_block_stop', { type: 'content_block_stop', index: 0 }],
    ['message_delta', { type: 'message_delta', delta: { stop_reason: 'end_turn' }, usage: { output_tokens: 5 } }],
    ['message_stop', { type: 'message_stop' }]]
  return ev.map(([e, d]) => [e, JSON.stringify(d)])
}
function anthEmbedded(events) {
  const { rt, now } = BLOCK
  const c = rt.call('req-anth', now)
  const body = Buffer.from(JSON.stringify({ model: 'claude-sonnet-4-5', max_tokens: 64, stream: true, messages: [{ role: 'user', content: 'hi' }] }))
  const pre = c.pre('/v1/messages', {}, body)
  assert.equal(c.admit(pre.body || body).action, 'forward')
  const out = []
  for (const [e, d] of events) for (const f of c.event(d, e).frames) out.push(f)
  for (const f of c.finish().frames) out.push(f)
  const steps = c.close().steps.map((s) => (Array.isArray(s) ? s : [s.component, s.action]))
  const text = out.map((f) => { try { return (JSON.parse(f.data).delta || {}).text || '' } catch { return '' } }).join('')
  return { text, action: (steps.find(([k]) => k === 'response_scan') || [])[1] }
}

test('Anthropic: a long secret split at every offset is never released', () => {
  const long = Array.from({ length: 300 }, (_, i) => String.fromCharCode(65 + ((i * 7) % 26))).join('') + '7'
  for (const [kind, secret] of [['generic', 'tok' + 'en = "' + long + '"'], ['sk', 'sk' + '-' + long], ['url', 'postgres://admin:' + long + '@db.internal/x'], ['bearer', 'Bear' + 'er ' + long]]) {
    const text = `${filler(280)} ${secret} done ${filler(280)}`
    const start = text.indexOf(secret)
    for (let k = start; k <= start + secret.length; k++) {
      for (const cuts of [[k], [k, k + 3, k + 9]]) {
        const { text: sent, action } = anthEmbedded(anthEvents(split(text, cuts)))
        for (let i = 0; i + 6 <= long.length; i++) assert.ok(!sent.includes(long.slice(i, i + 6)), `${kind} k=${k}`)
        assert.ok(sent.includes(MARKER), `${kind} k=${k}`)
        assert.equal(action, 'blocked')
      }
    }
  }
  const tail = anthEmbedded(anthEvents(split(`${filler(200)} tok` + 'en = "abcdEFGH1234', [150])))
  assert.ok(tail.text.endsWith(MARKER) && !tail.text.includes('abcdEFGH'))
})

// ---- C3 R4 Task 7 (RA22-RA27, RM1): OpenAI Responses streams, mirrors python/tests/_stream_leak.py ----
// Tiers: 5 byte offsets spread across each secret by default; CC_RM1_FULL=1 runs every offset.
const PLACES = {
  output_text: ['response.output_text', 'content_index', 'output_text', 'text'],
  refusal: ['response.refusal', 'content_index', 'refusal', 'refusal'],
  reasoning_summary: ['response.reasoning_summary_text', 'summary_index', 'summary_text', 'text'],
  function_arguments: ['response.function_call_arguments', null, null, 'arguments'],
  custom_tool_input: ['response.custom_tool_call_input', null, null, 'input'],
  code_interpreter_code: ['response.code_interpreter_call_code', null, null, 'code'],
}
function rItem(place, oi, text, done) {
  const id = `it_${oi}`
  const t = done ? text : ''
  switch (place) {
    case 'output_text': return { id, type: 'message', role: 'assistant', status: 'completed', content: done ? [{ type: 'output_text', text: t, annotations: [] }] : [] }
    case 'refusal': return { id, type: 'message', role: 'assistant', content: done ? [{ type: 'refusal', refusal: t }] : [] }
    case 'reasoning_summary': return { id, type: 'reasoning', summary: done ? [{ type: 'summary_text', text: t }] : [] }
    case 'function_arguments': return { id, type: 'function_call', call_id: 'c1', name: 'f', arguments: t }
    case 'custom_tool_input': return { id, type: 'custom_tool_call', call_id: 'c2', name: 'g', input: t }
    default: return { id, type: 'code_interpreter_call', container_id: 'x', code: t, outputs: [] }
  }
}
function rEvents(items, lp = false) {
  const out = [{ type: 'response.created', sequence_number: 0, response: { id: 'resp_1', object: 'response', status: 'in_progress', model: 'gpt-4o', output: [] } }]
  const done = []
  items.forEach(([place, pieces], oi) => {
    const [stem, ik, ptype, field] = PLACES[place]
    const id = `it_${oi}`
    const whole = pieces.join('')
    const pev = place === 'reasoning_summary' ? 'response.reasoning_summary_part' : 'response.content_part'
    out.push({ type: 'response.output_item.added', output_index: oi, item: rItem(place, oi, '', false) })
    if (ik) out.push({ type: `${pev}.added`, item_id: id, output_index: oi, [ik]: 0, part: { type: ptype, [field]: '' } })
    for (const p of pieces) {
      const e = { type: `${stem}.delta`, item_id: id, output_index: oi, delta: p, obfuscation: 'zz' }
      if (ik) e[ik] = 0
      if (lp && place === 'output_text') e.logprobs = [{ token: p, logprob: -0.5, top_logprobs: [] }]
      out.push(e)
    }
    const d = { type: `${stem}.done`, item_id: id, output_index: oi, [field]: whole }
    if (ik) d[ik] = 0
    out.push(d)
    if (ik) out.push({ type: `${pev}.done`, item_id: id, output_index: oi, [ik]: 0, part: { type: ptype, [field]: whole } })
    const it = rItem(place, oi, whole, true)
    out.push({ type: 'response.output_item.done', output_index: oi, item: it })
    done.push(it)
  })
  out.push({ type: 'response.completed', response: { id: 'resp_1', object: 'response', status: 'completed', model: 'gpt-4o', output: done, usage: { input_tokens: 3, output_tokens: 5 } } })
  return out.map((e) => JSON.stringify(e))
}
function rCall({ rt, now }) {
  const c = rt.call('req-rstream', now)
  const body = Buffer.from(JSON.stringify({ model: 'gpt-4o', stream: true, input: 'hi' }))
  const pre = c.pre('/v1/responses', {}, body)
  assert.equal(pre.action, 'forward', JSON.stringify(pre))
  assert.equal(c.admit(pre.body || body).action, 'forward')
  return c
}
function rEmbedded(payloads, r = BLOCK) {
  const c = rCall(r)
  const out = []
  for (const p of payloads) for (const f of c.event(p, JSON.parse(p).type).frames) out.push(f.data)
  for (const f of c.finish().frames) out.push(f.data)
  const steps = c.close().steps.map((s) => (Array.isArray(s) ? s : [s.component, s.action]))
  return { out, action: (steps.find(([k]) => k === 'response_scan') || [])[1] }
}
function rGuarded(payloads) {
  const g = new (loadNative().StreamGuard)('openai_responses')
  const out = []
  for (const p of payloads) out.push(...g.feed(p))
  out.push(...g.finish())
  return { out, stats: JSON.parse(g.stats()) }
}
function rReassemble(out) {
  const deltas = {}
  let terminal = null
  const seqs = []
  for (const d of out) {
    const e = JSON.parse(d)
    seqs.push(e.sequence_number)
    const key = `${e.output_index} ${e.type}`
    if (e.type.endsWith('.delta') && typeof e.delta === 'string') deltas[key] = (deltas[key] || '') + e.delta
    if (['response.completed', 'response.incomplete', 'response.failed'].includes(e.type)) terminal = e
  }
  return { deltas, terminal, seqs }
}
test('RM1: no secret byte of a Responses stream reaches the client; runtime and guard agree', async () => {
  const full = process.env.CC_RM1_FULL === '1'
  let n = 0
  for (const [kind, secret, hidden] of SECRETS) {
    const text = `${filler(300)} then ${secret} and ${filler(300)}`
    const start = text.indexOf(secret)
    let ks = []
    for (let k = Math.max(0, start - 1); k < start + secret.length + 2; k++) ks.push(k)
    if (!full) ks = [...new Set([0, 1, 2, 3, 4].map((i) => ks[Math.round((i * (ks.length - 1)) / 4)]))]
    for (const k of ks) {
      for (const cuts of [[], [k], [k - 40, k - 3, k, k + 1, k + 7, k + 50]]) {
        for (const place of Object.keys(PLACES)) {
          for (const lp of place === 'output_text' ? [false, true] : [false]) {
            for (const two of [false, true]) {
              const items = [[place, split(text, cuts)]]
              if (two) items.push(['output_text', split(filler(700), [100, 350, 351, 600])])
              const ctx = `${kind} ${place} k=${k} pieces=${items[0][1].length} lp=${lp} two=${two}`
              const payloads = rEvents(items, lp)
              const { out, action } = rEmbedded(payloads)
              assertClean(out, hidden, ctx)
              const r = rReassemble(out)
              assert.deepEqual(r.seqs, r.seqs.map((_, i) => i), `${ctx}: renumbered`)
              assert.equal(r.terminal.type, 'response.completed', ctx)
              const sdk = await sdkAccumulate(out) // the real OpenAI Node SDK (fix round 1, I1)
              assert.equal(sdk.final, sdk.streamed, ctx)
              if (two) assert.equal(r.deltas['1 response.output_text.delta'], filler(700), ctx)
              assert.equal(action, 'blocked', ctx)
              assert.deepEqual(rGuarded(payloads).out, out, `${ctx}: the guard and the runtime differ`)
              n++
            }
          }
        }
      }
    }
  }
  assert.ok(n > 300, String(n))
})

test('Responses: a benign 20 KB stream reassembles byte for byte; an abort ends with the marker and response.incomplete', () => {
  const text = Array.from({ length: 4000 }, (_, i) => ['alpha ', 'beta, ', 'gamma\n', 'déjà vu ', '42 '][i % 5]).join('')
  const cuts = []
  for (let at = 0, step = 1; at < text.length; step = (step % 37) + 3) { at += step; cuts.push(at) }
  const payloads = rEvents([['output_text', split(text, cuts)]], true)
  const { out, action } = rEmbedded(payloads)
  const r = rReassemble(out)
  assert.equal(r.deltas['0 response.output_text.delta'], text)
  assert.equal(r.terminal.type, 'response.completed')
  assert.equal(action, 'passed')
  const g = new (loadNative().StreamGuard)('openai_responses')
  const gout = []
  const sec = rEvents([['output_text', split(`${filler(400)} then ${AWS} ${filler(300)}`, [100, 350, 600])]])
  for (const p of sec.slice(0, 5)) gout.push(...g.feed(p))
  gout.push(...g.abort())
  assert.deepEqual(g.feed(sec[5]), [])
  assert.ok(!gout.join('').includes(AWS))
  const last = JSON.parse(gout[gout.length - 1])
  assert.equal(last.type, 'response.incomplete')
  assert.equal(last.response.incomplete_details.reason, 'content_filter')
  assert.equal(JSON.parse(g.stats()).error, true)
})

// fix round 1, I1: the real OpenAI Node SDK (`client.responses.stream`) accumulates the client frames: its final
// output_text equals the concatenated output_text deltas (benign 20 KB, and a secret-withheld stream), for the
// embedded runtime and the standalone guard.
async function sdkAccumulate(frames) {
  const OpenAI = require('openai')
  const sse = frames.map((f) => `event: ${JSON.parse(f).type}\ndata: ${f}\n\n`).join('')
  const fetch = async () => new Response(sse, { status: 200, headers: { 'content-type': 'text/event-stream' } })
  const client = new OpenAI({ apiKey: 'sk-test', baseURL: 'http://127.0.0.1:9/v1', fetch, maxRetries: 0 })
  const deltas = []
  const s = client.responses.stream({ model: 'gpt-4o', input: 'hi' })
  for await (const ev of s) if (ev.type === 'response.output_text.delta') deltas.push(ev.delta)
  const final = await s.finalResponse()
  return { streamed: deltas.join(''), final: final.output_text }
}

test('RM1: the real OpenAI Node SDK accumulates the streamed deltas (benign 20 KB, secret withheld)', async () => {
  const text = Array.from({ length: 4000 }, (_, i) => ['alpha ', 'beta, ', 'gamma\n', 'déjà vu ', '42 '][i % 5]).join('')
  const cuts = []
  for (let at = 0, step = 1; at < text.length; step = (step % 37) + 3) { at += step; cuts.push(at) }
  const benign = rEvents([['output_text', split(text, cuts)]], true)
  const secret = rEvents([['output_text', split(`${filler(300)} key ${AWS} ${filler(300)}`, [10, 305, 320])],
    ['output_text', split(filler(700), [100, 350])]])
  for (const [name, payloads] of [['benign', benign], ['secret', secret]]) {
    for (const [where, frames] of [['embedded', rEmbedded(payloads).out], ['guard', rGuarded(payloads).out]]) {
      const { streamed, final } = await sdkAccumulate(frames)
      assert.equal(final, streamed, `${name} ${where}: output_text differs from the deltas`)
      assert.ok(!final.includes(AWS), `${name} ${where}`)
      if (name === 'benign') assert.equal(final, text, where)
      else assert.ok(final.includes(MARKER), where)
    }
  }
})
