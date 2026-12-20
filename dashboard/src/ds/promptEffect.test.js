import test from 'node:test'
import assert from 'node:assert/strict'
import {
  HONESTY, honesty, columns, headline, relationText, wasteText, worstRows, bucketRows, promptUrl, viewKind, emptyText,
} from './promptEffect.js'

const rel = (rho, band, verdict, n, buckets) => ({ n, rho, band, verdict, buckets })
const D = {
  available: true, segments: 70, copy: { honesty: HONESTY },
  per_client: {
    'claude-code': {
      segments: 40, median_cost: 0.5, median_calls: 4, tool_error_rate: 0.12, rework_rate: 0.25, asked_first_rate: 0.1,
      delegation_rate: 0.3, waste_index_median: 41.6, waste_available: true, client_label: 'Claude Code',
      relation: rel(-0.4, 'moderate', 'low score → higher waste', 30, [['<40', 8, 2.8, 0.5], ['40-69', 12, 1.5, 0.3], ['>=70', 10, 1.0, 0.1]]),
    },
    codex: {
      segments: 25, median_cost: 0.2, median_calls: 2, tool_error_rate: 0, rework_rate: 0, asked_first_rate: 0,
      delegation_rate: 0, waste_index_median: 50, waste_available: true, client_label: 'Codex',
      relation: rel(0.05, 'weak', 'no clear relation', 22, [['<40', 5, 0.2, 0], ['40-69', 9, 0.2, 0], ['>=70', 8, 0.2, 0]]),
    },
    '(unknown)': {
      segments: 5, median_cost: 0.1, median_calls: 1, tool_error_rate: 0, rework_rate: 0, asked_first_rate: 0,
      delegation_rate: 0, waste_index_median: null, waste_available: false,
      relation: rel(null, null, 'not enough scored prompts', 0, [['<40', 0, 0, 0], ['40-69', 0, 0, 0], ['>=70', 0, 0, 0]]),
    },
  },
  worst: [{ run_id: 'abc-1', turn_seq: 3, client_label: 'Codex', cost_usd: 1.234, model_calls: 7, tool_errors: 2, rework_suspected: true, score: 31, waste_index: 88.4 }],
}

test('the M6 sentence is the one the server sends, else the fixed one', () => {
  assert.equal(honesty(D), 'The proxy cannot see whether you were satisfied; these are cost and rework signals only.')
  assert.equal(honesty({}), HONESTY)
})

test('one column per client with its label; the composite is last, after every component, never alone', () => {
  const cols = columns(D)
  assert.deepEqual(cols.map(c => c.label), ['Claude Code', 'Codex', '(unknown)'])
  for (const c of cols) {
    assert.equal(c.rows[c.rows.length - 1][0], 'Waste index')
    assert.ok(c.rows.length >= 8)
    assert.ok(c.rows.some(r => r[0].startsWith('Median cost') && r[0].endsWith('(est.)')) && c.rows.some(r => r[0].startsWith('Tool errors')))
  }
  assert.equal(cols[0].rows.at(-1)[1], '42 of 100 (median, lower is better)')
})

test('too few prompts: no index, a reason, never 0', () => {
  assert.equal(wasteText(D.per_client['(unknown)']), 'not enough prompts for an index (5 of 20)')
  assert.doesNotMatch(wasteText({ segments: 3, waste_available: false }), /^0/)
})

test('the legacy client carries its hint', () => {
  const c = columns({ per_client: { legacy: { segments: 1, relation: null } } })[0]
  assert.equal(c.hint, 'runs recorded before client detection')
})

test('relation: weak / moderate / strong, or not enough scored prompts', () => {
  assert.match(relationText(D.per_client['claude-code'].relation), /^moderate: low score → higher waste \(rho −0\.40, 30 scored prompts\)$/)
  assert.match(relationText(D.per_client.codex.relation), /^weak: no clear relation/)
  assert.match(relationText(rel(0.8, 'strong', 'high score → higher waste', 40, [])), /^strong:/)
  assert.match(relationText(D.per_client['(unknown)'].relation), /^not enough scored prompts \(0 scored\)$/)
})

test('headline compares the low-score bucket with the high-score one per client', () => {
  assert.equal(headline(D),
    'Prompts scored under 40 cost 2.8× more than those scored 70 and over in Claude Code; no clear link between prompt score and waste in Codex; not enough scored prompts in (unknown)')
  assert.equal(headline({ per_client: {} }), '')
})

test('worst rows link to the run page turn', () => {
  const r = worstRows(D)[0]
  assert.equal(r.href, '/runs/abc-1?turn=3')
  assert.equal(r.run_id, 'abc-1')
  assert.deepEqual([r.cost, r.calls, r.errors, r.rework, r.score, r.waste], ['$1.23', '7', '2', 'suspected', '31', '88'])
})

test('buckets keep the server order and wording', () => {
  assert.deepEqual(bucketRows(D.per_client['claude-code'].relation).map(b => b.label),
    ['clarity under 40', 'clarity 40-69', 'clarity 70 and over'])
})

test('request url and view kinds', () => {
  assert.equal(promptUrl(7, ''), '/api/prompt-effectiveness?days=7&limit=50')
  assert.equal(promptUrl(30, 'codex,(unknown)', 20), '/api/prompt-effectiveness?days=30&limit=20&clients=codex,(unknown)')
  assert.equal(viewKind(null), 'loading')
  assert.equal(viewKind({ available: false }), 'unavailable')
  assert.equal(viewKind({ available: true, segments: 0 }), 'empty')
  assert.equal(viewKind(D), 'ready')
  assert.equal(emptyText({ note: 'no human prompts in this window' }), 'no human prompts in this window')
})
