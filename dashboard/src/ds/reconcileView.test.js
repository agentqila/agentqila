import test from 'node:test'
import assert from 'node:assert/strict'
import { badgeOf, fmtDiff, fmtPct, summaryLine, visibleRows, sourceLine } from './reconcileView.js'

test('statuses map to existing badge tones and an unknown status is neutral', () => {
  assert.deepEqual(badgeOf('ok'), { status: 'ok', label: 'OK' })
  assert.equal(badgeOf('review').status, 'warning')
  assert.equal(badgeOf('mismatch').status, 'blocked')
  assert.equal(badgeOf('weird').status, 'unknown')
})

test('figures', () => {
  assert.equal(fmtDiff(1500), '+1,500')
  assert.equal(fmtDiff(-3), '-3')
  assert.equal(fmtPct(0.4712), '0.47%')
})

test('the summary and the rows that need a look', () => {
  const rep = { counts: { ok: 3, review: 1, mismatch: 2 }, thresholds: { ok_pct: 1, review_pct: 5 },
    rows: [{ status: 'mismatch' }, { status: 'review' }, { status: 'ok' }] }
  assert.equal(summaryLine(rep), '2 mismatch, 1 to review, 3 ok (ok up to 1%, review up to 5%).')
  assert.equal(visibleRows(rep, false).length, 2)
  assert.equal(visibleRows(rep, true).length, 3)
  assert.equal(summaryLine(null), '')
})

test('a comparison says how it got its figures', () => {
  assert.equal(sourceLine({ source: 'pulled', provider: 'anthropic' }), 'Pulled automatically from Anthropic')
  assert.equal(sourceLine({ source: 'imported', provider: 'openai' }), 'Imported')
  assert.equal(sourceLine({ provider: 'openai' }), 'Imported')
})
