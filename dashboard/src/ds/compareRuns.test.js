import test from 'node:test'
import assert from 'node:assert/strict'
import { pairOf, compareUrl, togglePick, fmtValue, deltaText, betterBadge, stageNodes, stageTotal, summaryLine, pickerOptions, optionLabel, errorSentence, spanLine, diffWords, cleanId } from './compareRuns.js'

const A = '11111111-1111-4111-8111-111111111111'
const B = '22222222-2222-4222-8222-222222222222'

test('the address holds both runs, a bad id reads as not chosen', () => {
  assert.deepEqual(pairOf(`a=${A}&b=${B}`), { a: A, b: B })
  assert.deepEqual(pairOf(new URLSearchParams(`a=${A.toUpperCase()}&b=nope`)), { a: A, b: '' })
  assert.equal(compareUrl('/runs', A, B), `/runs/compare?a=${A}&b=${B}`)
  assert.equal(compareUrl('/w/ws1/runs', A, ''), `/w/ws1/runs/compare?a=${A}`)
  assert.equal(compareUrl('/runs', '', ''), '/runs/compare')
  assert.equal(cleanId(' ' + A + ' '), A)
})

test('the list keeps at most two picks and drops the oldest', () => {
  assert.deepEqual(togglePick([], A), [A])
  assert.deepEqual(togglePick([A], B), [A, B])
  assert.deepEqual(togglePick([A, B], 'c'), [B, 'c'])
  assert.deepEqual(togglePick([A, B], A), [B])
})

test('values read by unit, and a missing figure is not zero', () => {
  assert.equal(fmtValue({ kind: 'number', unit: 'usd' }, 1.5), '$1.50')
  assert.equal(fmtValue({ kind: 'number', unit: 'usd', approximate: true }, 0.001), '≈<$0.01')
  assert.equal(fmtValue({ kind: 'number', unit: 's' }, 125), '2m 5s')
  assert.equal(fmtValue({ kind: 'number', unit: 'tokens' }, 12345), '12.3k')
  assert.equal(fmtValue({ kind: 'number', unit: 'score' }, null), 'not recorded')
  assert.equal(fmtValue({ kind: 'list' }, ['claude-sonnet-4', 'gpt-5']), 'sonnet-4, gpt-5')
  assert.equal(fmtValue({ kind: 'text' }, ''), 'not recorded')
})

test('delta words and the better badge come from the server verdict', () => {
  const cost = { kind: 'number', unit: 'usd', a: 2, b: 1, abs: -1, pct: -50, same: false, better: 'b' }
  assert.equal(deltaText(cost), '-50% (-$1.00)')
  assert.deepEqual(betterBadge(cost), { text: 'B better', tone: 'good' })
  assert.equal(deltaText({ kind: 'number', unit: 'tokens', abs: 90, pct: 900, same: false, better: 'none' }), '+900% (+90)')
  assert.equal(betterBadge({ kind: 'number', better: 'none' }), null)
  assert.equal(deltaText({ kind: 'number', same: false, abs: null, pct: null }), 'n/a')
  assert.equal(deltaText({ kind: 'number', same: true }), 'same')
  assert.equal(deltaText({ kind: 'text', same: false }), 'differs')
})

test('stage nodes feed the pipeline graph for one side', () => {
  const stages = [
    { component: 'dedup', a: { requests: 5, ran: 5, acted: 3, errors: 0, tokens_saved: 40 }, b: null },
    { component: 'guard', a: null, b: { requests: 4, ran: 0, acted: 0, errors: 0, tokens_saved: 0 } },
  ]
  const a = stageNodes(stages, 'a')
  assert.deepEqual(a.map((n) => [n.id, n.ran, n.acted, n.tokens_saved, n.state]), [['dedup', 5, 3, 40, 'ran']])
  assert.equal(stageNodes(stages, 'b')[0].state, 'off')
  assert.equal(stageTotal(stages, 'a'), 5)
})

test('summary, span and error sentences', () => {
  assert.equal(summaryLine({ identical_runs: true }), 'The same run on both sides: nothing differs.')
  assert.match(summaryLine({ facts: [1, 2, 3], summary: { differing_facts: 2, changed_stages: 1, differing_spans: 4 } }), /2 of 3 facts differ · 1 pipeline stage changed · 4 spans differ/)
  assert.equal(spanLine({ category: 'retrieval', name: 'kb', duration_ms: 1500, status: 'error' }), 'retrieval · kb · 1.5 s · error')
  assert.equal(diffWords(['duration', 'tokens']), 'duration, tokens')
  assert.match(errorSentence('run not found'), /not available to you, or it does not exist/)
  assert.ok(!/ /.test('') && !errorSentence('run not found').includes(A))
})

test('the picker lists the results and keeps a chosen run that is not among them', () => {
  const runs = [{ run_id: A, title: 'fix the bug', client: 'claude_code', started_at: '2026-11-20T10:00:00Z', total_cost_usd: 0.5 }]
  assert.equal(pickerOptions(runs, A).length, 1)
  const withChosen = pickerOptions(runs, B)
  assert.equal(withChosen.length, 2)
  assert.match(withChosen[0].label, /22222222/)
  assert.match(optionLabel(runs[0]), /fix the bug · 11111111 · claude_code 2026-11-20 10:00 · \$0\.50/)
  assert.deepEqual(pickerOptions(null, ''), [])
})
