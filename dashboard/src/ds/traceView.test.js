import test from 'node:test'
import assert from 'node:assert/strict'
import * as t from './traceView.js'
import { traceBody, withheld } from './traceView.fixtures.js'

test('rows carry bars, and the selected score marks the spans it used', () => {
  const rows = t.traceRows(traceBody(), { metric: 'faithfulness' })
  assert.equal(rows.length, 4)
  assert.deepEqual(rows.filter((r) => r.evidence).map((r) => r.id), ['s1', 'r2'])
  assert.equal(rows[0].left, 0)
  assert.ok(rows.every((r) => r.width >= 0.8 && r.width <= 100 && r.left >= 0 && r.left < 100))
  assert.deepEqual(t.traceRows(traceBody(), { category: 'tool' }).map((r) => r.id), ['s2'])
  assert.deepEqual(t.traceRows(traceBody(), { category: 'retrieval' }).map((r) => r.id), ['s1'])
})

test('the category filter is a fixed set', () => {
  assert.deepEqual(t.CATEGORIES.map((c) => c.id), ['all', 'model', 'tool', 'retrieval', 'plan', 'agent'])
})

test('a score detail names its evidence and spans, and says when evidence is missing', () => {
  const d = t.scoreDetail(traceBody(), 'faithfulness')
  assert.equal(d.value, '2')
  assert.equal(d.reason, 'the answer claims a refund policy the context never states')
  assert.deepEqual(d.kinds.map((k) => [k.label, k.spans.map((s) => s.name)]), [['the answer', ['claude-sonnet']], ['retrieved context', ['kb_search']]])
  const p = t.scoreDetail(traceBody(), 'plan_adherence')
  assert.equal(p.value, 'not measured: not_measurable_no_plan')
  assert.equal(p.kinds[0].found, false)
  assert.equal(t.scoreDetail(traceBody(), 'nope'), null)
})

test('withheld text: the reason is replaced by the server sentence, never shown', () => {
  for (const v of Object.values(withheld)) {
    const b = traceBody(v)
    const d = t.scoreDetail(b, 'faithfulness')
    assert.ok(d.reason.includes(v.message) && !d.reason.includes('refund'))
    assert.equal(t.visibilityNote(b), v.message)
  }
  assert.equal(t.visibilityNote(traceBody()), '')
})

test('formatting and links', () => {
  assert.equal(t.fmtMs(900), '900 ms')
  assert.equal(t.fmtMs(1200), '1.2 s')
  assert.equal(t.fmtMs(null), '-')
  assert.equal(t.fmtCost(null), '-')
  assert.equal(t.traceUrl('abc', 'answer_relevancy'), '/runs/abc?tab=trace&view=spans&score=answer_relevancy')
  assert.equal(t.traceUrl('abc'), '/runs/abc?tab=trace&view=spans')
  assert.equal(t.scoreOptions(traceBody())[0].id, '')
})
