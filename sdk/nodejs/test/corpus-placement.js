'use strict'
// The Node placement of the corpus parity run (C3 R3 Task 12): one golden entry (crates/cc-embed/tests/runtime) through
// the real `@anthropic-ai/sdk` / `openai` clients wrapped by `Runtime`, against a provider replaying the golden's reply
// (test/fake-provider.js). Used by test/embedded-corpus.test.js (fake control plane) and, as a script, by
// python/tests/test_embedded_corpus.py against the real dashboard routes over loopback HTTP:
//
//   node test/corpus-placement.js < job.json > out.json
//   job: {url, token, workspace, ids: [...], real: {placeholder: id}, environ: {...}}
//   out: {entries: {id: {out, closes: [{decision_summary, records}]}}, uploads: [batch JSON text], status}
const fs = require('node:fs')
const zlib = require('node:zlib')
const Anthropic = require('@anthropic-ai/sdk')
const OpenAI = require('openai')
const { FakeProvider, golden, parseSse } = require('./fake-provider')
const core = require('../embedded-core')

/** `value` with each placeholder of `real` ({placeholder: id}) replaced by its id. */
function realIds(value, real) {
  let text = JSON.stringify(value)
  for (const [name, id] of Object.entries(real || {})) text = text.split(name).join(id)
  return JSON.parse(text)
}

/** Every call's `close` answer, in order (the decision summary text and the records). */
function spyCloses() {
  const seen = []
  const orig = core.Call.prototype.close
  core.Call.prototype.close = function close() {
    const out = orig.call(this)
    seen.push(out)
    return out
  }
  return { seen, restore: () => { core.Call.prototype.close = orig } }
}

/** Send golden `gid` through a client wrapped by `rt` (a stream when the entry streams). `{status, body (JSON or SSE
 * frames), refused?, provider: [bodies]}`. */
async function runEntry(rt, gid, { real = {} } = {}) {
  const g = golden(gid)
  const prov = new FakeProvider()
  const anth = g.family === 'anthropic'
  const opts = { apiKey: anth ? 'sk-ant-test' : 'sk-test', baseURL: anth ? 'https://api.anthropic.test' : 'https://api.openai.test/v1', fetch: prov.fetch, maxRetries: 0 }
  const client = rt.wrap(anth ? new Anthropic(opts) : new OpenAI(opts))
  const responses = g.family === 'openai_responses'
  const api = anth ? client.messages : responses ? client.responses : client.chat.completions
  // the SDK method of the entry's route (Responses, C3 R4 Task 13: create, the `compact` subpath, a retrieve)
  const retrieve = responses && g.request === null
  const send = (body, h) => retrieve ? api.retrieve(g.route.split('/').pop(), {}, h)
    : responses && g.route.endsWith('/compact') ? api.compact(body, h) : api.create(body, h)
  // the bytes the SDK received (a refusal never reaches the provider: the runtime answers it)
  const received = []
  const governed = client.fetch
  client.fetch = async (...args) => {
    const r = await governed.apply(client, args)
    if (r.status >= 400) received.push(r.clone()) // errors only: a stream is never teed
    return r
  }
  const headers = g.headers.length ? { headers: Object.fromEntries(realIds(g.headers, real)) } : undefined
  // the turns of the same conversation sent first (e24), on the same runtime; only the entry's own request is answered
  const earlier = g.earlier ?? []
  for (const turn of earlier) {
    prov.reply = turn.provider_reply
    await (await api.create(turn.request, headers).asResponse()).text()
  }
  if (g.provider_reply) prov.reply = g.provider_reply
  let out
  try {
    const resp = await send(g.request, headers).asResponse()
    const text = await resp.text()
    out = { status: resp.status, body: g.request?.stream ? parseSse(text) : JSON.parse(text) }
  } catch (e) {
    if (typeof e.status !== 'number') throw e
    const last = received.at(-1)
    out = { status: e.status, body: last ? JSON.parse(await last.text()) : null }
    if (e.code !== undefined && e.component !== undefined) out.refused = { status: e.status, component: e.component, code: e.code }
  }
  // a retrieve (r21) sends no body: the goldens record its forwarded body as ""
  out.provider = prov.requests.slice(earlier.length).map((r) => r.body ?? '')
  return out
}

/** The decision summaries the proxy stored for a proxy-golden entry `p`, in order: its earlier turns', then its own. */
function wantSummaries(p) {
  // a stored-response call (r21, a retrieve) writes no summary, as the proxy
  return [...(p.earlier ?? []).map((t) => t.decision_summary), ...(p.decision_summary ? [p.decision_summary] : [])]
}

/** How many usage records the proxy's budget book took for `p` (its earlier turns' included). */
function wantCharges(p) {
  return (p.earlier ?? []).filter((t) => t.charged).length + (p.charged ? 1 : 0)
}

/** The default fetch transport, keeping each records upload's JSON text. */
function recordingTransport(uploads) {
  const { fetchTransport } = require('../embedded')
  return async (method, url, headers, body) => {
    if (String(url).includes('/api/runtime/records') && body) {
      const gz = Object.entries(headers || {}).some(([k, v]) => k.toLowerCase() === 'content-encoding' && v === 'gzip')
      uploads.push((gz ? zlib.gunzipSync(Buffer.from(body)) : Buffer.from(body)).toString('utf8'))
    }
    return fetchTransport(method, url, headers, body)
  }
}

async function main() {
  const job = JSON.parse(fs.readFileSync(0, 'utf8'))
  const { Runtime } = require('../embedded')
  const uploads = []
  const rt = new Runtime({ url: job.url, credential: job.token, workspace: job.workspace, background: false,
    environ: job.environ, transport: recordingTransport(uploads) })
  await rt.ready()
  const entries = {}
  for (const gid of job.ids) {
    const spy = spyCloses()
    try {
      const out = await runEntry(rt, gid, { real: job.real })
      entries[gid] = { out, closes: spy.seen.map((c) => ({ decision_summary: c.decision_summary, records: c.records })) }
    } finally { spy.restore() }
  }
  await rt.close()
  process.stdout.write(JSON.stringify({ entries, uploads, status: rt.status() }))
}

if (require.main === module) {
  main().catch((e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1) })
}

module.exports = { runEntry, spyCloses, realIds, wantSummaries, wantCharges }
