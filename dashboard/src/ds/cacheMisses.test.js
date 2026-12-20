import test from 'node:test'
import assert from 'node:assert/strict'
import { cacheMissModel, causeLabel, fmtUsd, fmtTokens, parseLimit, CAUSE_INFO } from './cacheMisses.js'

const D = {
  range: '7d', block_at: 2,
  by_cause: [
    { cause: 'history_edited', count: 2, extra_usd: 6, tokens: 1800000, unpriced: 0, would_block: 2 },
    { cause: 'ours', count: 1, extra_usd: 3, tokens: 900000, unpriced: 0, would_block: 0 },
    { cause: 'model_changed', count: 1, extra_usd: 0, tokens: 5000, unpriced: 1, would_block: 0 },
    { cause: 'first_request', count: 9, extra_usd: 0, tokens: 0, unpriced: 0, would_block: 0 },
  ],
  top_conversations: [{ conversation_id: 'abcdef0123456789', count: 3, extra_usd: 9, tokens: 2700000, top_cause: 'history_edited', run_id: '00000000-0000-4000-8000-000000000001' }],
  by_action: { blocked: 2, reverted: 1, allowed: 9 },
}

test('cacheMisses: first requests are not misses and cost nothing', () => {
  const m = cacheMissModel(D)
  assert.equal(m.count, 4)
  assert.equal(m.extra, 9)
  assert.equal(m.rows.find((r) => r.cause === 'first_request').extraText, 'none')
  assert.equal(m.rows.find((r) => r.cause === 'first_request').share, '-')
})

test('cacheMisses: would-block comes from the server for the chosen limit', () => {
  const m = cacheMissModel(D)
  assert.equal(m.wouldBlock, 2)
  assert.equal(m.wouldBlockText, '2 of 4 misses would have been blocked at $2.00')
  assert.equal(cacheMissModel({ ...D, by_cause: [] }).wouldBlockText, 'No misses in this range.')
})

test('cacheMisses: shares, unpriced and own-step notes', () => {
  const m = cacheMissModel(D)
  assert.equal(m.rows[0].share, '67%')
  assert.match(m.unpricedNote, /never blocked/)
  assert.match(m.oursNote, /\$3\.00/)
  assert.equal(cacheMissModel({ ...D, by_cause: [D.by_cause[0]] }).unpricedNote, '')
})

test('cacheMisses: conversations link to their run and show a short id', () => {
  const c = cacheMissModel(D).convs[0]
  assert.equal(c.short, 'abcdef0123')
  assert.equal(c.runUrl, '/runs/00000000-0000-4000-8000-000000000001')
  assert.equal(c.cause, 'History edited')
  assert.equal(cacheMissModel({ ...D, top_conversations: [{ conversation_id: 'x', count: 1, extra_usd: 1, tokens: 1, top_cause: 'ttl_expired' }] }).convs[0].runUrl, '')
})

test('cacheMisses: every cause has a label and a hint; unknown codes degrade', () => {
  for (const k of ['ours', 'system_changed', 'tools_changed', 'model_changed', 'ttl_expired', 'history_edited', 'breakpoint_moved', 'first_request', 'unknown']) {
    assert.ok(CAUSE_INFO[k].label && CAUSE_INFO[k].hint, k)
  }
  assert.equal(causeLabel('weird'), 'weird')
  assert.equal(causeLabel(''), 'unknown')
})

test('cacheMisses: formatting and the limit box', () => {
  assert.equal(fmtUsd(0.004), '<$0.01')
  assert.equal(fmtUsd(0), '$0.00')
  assert.equal(fmtUsd('x'), '-')
  assert.equal(fmtTokens(1_250_000), '1.3M')
  assert.equal(fmtTokens(48_200), '48k')
  assert.equal(parseLimit('$2.5'), 2.5)
  assert.equal(parseLimit('abc'), 1)
  assert.equal(parseLimit('-3'), 1)
  assert.equal(cacheMissModel(null), null)
  assert.equal(cacheMissModel({}), null)
})

test('predicted and observed misses are kept apart, with the first-data date', () => {
  const m = cacheMissModel({ range: '7d', block_at: 1, first_row_at: '2026-11-04T11:16:00+00:00',
    by_cause: [{ cause: 'history_edited', count: 378, extra_usd: 100, tokens: 1, unpriced: 0, would_block: 0, observed: 4, observed_usd: 2.5, still_hit: 300 },
      { cause: 'first_request', count: 70, extra_usd: 0, observed: 0, observed_usd: 0, still_hit: 0 }], top_conversations: [] })
  assert.equal(m.count, 378)
  assert.equal(m.observed, 4)
  assert.equal(m.observedText, '$2.50')
  assert.equal(m.dataSince, 'data starts 2026-11-04')
  assert.match(m.predictedNote, /378 predicted.*4 observed.*300 predicted misses still read the cache/)
})
