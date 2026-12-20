import test from 'node:test'
import assert from 'node:assert/strict'
import { shadowRows, shadowState, evidenceText, fmtUsd, fmtCount, TECHNIQUE_LABEL, KIND_LABEL, bucketText } from './shadowView.js'

const row = (o = {}) => ({
  sub_kind: 'json_records', technique: 'json_toon', blocks: 40, blocks_saved: 40, bytes_in: 80000, bytes_save: 40000, save_pct: 50,
  tokens_save: 10000, usd_cold: 0.0045, usd_warm: -0.0008, rewrite_prefix_tokens: 9000, enough: true,
  recall: { n: 0, mean: null, lt80: 0, lt80_pct: null, buckets: new Array(10).fill(0) },
  evidence: { verdict: 'safe', default: 'always_on', tasks: 40, tokens_saved_pct: 49.91, delta_points: 5 }, ...o,
})

test('rows are ordered by sub-kind name then technique order and carry display strings', () => {
  const d = { rows: [row({ sub_kind: 'text', technique: 'bm25_select' }), row({ technique: 'bm25_select' }), row()] }
  const r = shadowRows(d)
  assert.deepEqual(r.map(x => x.key), ['json_records/json_toon', 'json_records/bm25_select', 'text/bm25_select'])
  assert.equal(r[0].kind, 'JSON records')
  assert.equal(r[0].technique, 'JSON to TOON')
  assert.equal(r[0].savePct, 50)
  assert.deepEqual(shadowRows(null), [])
  assert.ok(Object.keys(TECHNIQUE_LABEL).length === 6 && Object.keys(KIND_LABEL).includes('filler_prose'))
})

test('the recall columns appear only for rows that have a recall', () => {
  const r = shadowRows({ rows: [row({ technique: 'bm25_select', recall: { n: 40, mean: 0.85, lt80: 12, lt80_pct: 30, buckets: [0, 0, 0, 0, 12, 0, 0, 0, 0, 28] } }), row()] })
  const bm = r.find(x => x.key.endsWith('bm25_select'))
  assert.equal(bm.hasRecall, true)
  assert.equal(bm.lt80Pct, 30)
  assert.equal(bucketText(bm.buckets), '0 0 0 0 12 0 0 0 0 28')
  assert.equal(r.find(x => x.key.endsWith('json_toon')).hasRecall, false)
})

test('evidence names the matrix verdict and default, or says there is none', () => {
  const e = evidenceText({ verdict: 'loss', default: 'never', tasks: 40, tokens_saved_pct: 97.11, delta_points: -70 })
  assert.match(e.text, /lost answers; default never/)
  assert.match(e.detail, /40 tasks, 97.11% fewer tokens, quality -70 points/)
  assert.equal(e.tone, 'bad')
  assert.equal(evidenceText({ verdict: 'safe', default: 'always_on', tasks: 40, tokens_saved_pct: 50, delta_points: 5 }).tone, 'ok')
  assert.equal(evidenceText(null).known, false)
  assert.match(evidenceText(null).text, /no matrix cell/)
})

test('states: off and collecting carry the server message; ready summarises what was analysed and skipped', () => {
  assert.equal(shadowState(null).kind, 'loading')
  assert.deepEqual(shadowState({ state: 'off', message: 'Nothing has been recorded.' }), { kind: 'off', text: 'Nothing has been recorded.' })
  assert.equal(shadowState({ state: 'collecting', message: 'Collecting: 4 blocks' }).kind, 'collecting')
  const s = shadowState({ state: 'ready', requests: 1200, blocks_seen: 15000, skipped: { skipped_budget: 12, skipped_large: 0 }, errors: { panic: 1 } })
  assert.equal(s.kind, 'ready')
  assert.match(s.text, /1,200 requests and 15k blocks analysed/)
  assert.match(s.text, /not analysed: skipped budget 12/)
  assert.match(s.text, /errors: panic 1/)
  assert.ok(!/something went wrong/i.test(JSON.stringify(s)))
})

test('money keeps its sign and the counts are short', () => {
  assert.equal(fmtUsd(-0.0008), '-$0.0008')
  assert.equal(fmtUsd(1.5), '$1.50')
  assert.equal(fmtUsd(0.0123), '$0.012')
  assert.equal(fmtCount(1500000), '1.5M')
  assert.equal(fmtCount(12345), '12k')
  assert.equal(fmtCount(7), '7')
})
