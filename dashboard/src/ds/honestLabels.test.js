import test from 'node:test'
import assert from 'node:assert/strict'
import { safetyNote, SAFETY_LIFETIME, scopeNote, firstDataNote, reachCount, showingTop, everNonZero, rangesForData, OK_PCT_NOTE, PRICE_NOTE, HEATMAP_COST_NOTE } from './honestLabels.js'

test('Safety says what it counts, by the scope the server reports', () => {
  assert.equal(safetyNote('lifetime of runs active in this window'), 'pipeline warnings, lifetime of active runs, not Guard firings')
  assert.equal(safetyNote(undefined), SAFETY_LIFETIME)
  assert.match(safetyNote('window'), /requests in this window, not Guard firings/)
  assert.equal(scopeNote('window'), '')
  assert.equal(scopeNote('lifetime of runs active in this window'), 'lifetime of runs active in this window')
})

test('the fixed labels carry the audit wording', () => {
  assert.equal(OK_PCT_NOTE, 'pipeline stages, not provider success')
  assert.equal(PRICE_NOTE, "priced with today's price table")
  assert.equal(HEATMAP_COST_NOTE, 'lifetime cost placed in the start bucket')
})

test('data starts and reach read as plain text', () => {
  assert.equal(firstDataNote('2026-11-04T11:16:38.2+00:00'), 'data starts 2026-11-04')
  assert.equal(firstDataNote(null), '')
  assert.equal(reachCount(2533, 45592), '2,533 of 45,592 requests')
})

test('showing top N only when a cap cut the list', () => {
  assert.equal(showingTop(10, 25, 10), 'showing top 10 of 25')
  assert.equal(showingTop(10, null, 10), 'showing top 10')
  assert.equal(showingTop(7, 7, 10), '')
  assert.equal(showingTop(7, null, 10), '')
})

test('a counter that was never non-zero is hidden', () => {
  assert.equal(everNonZero([0, 0, 0]), false)
  assert.equal(everNonZero([0, 3]), true)
  assert.equal(everNonZero(null), false)
})

test('ranges stop at the first one that reaches the first row', () => {
  const now = Date.parse('2026-11-06T00:00:00Z')
  assert.deepEqual(rangesForData('2026-11-04T11:16:00Z', now), ['24h', '7d'])
  assert.deepEqual(rangesForData('2026-11-05T20:00:00Z', now), ['24h'])
  assert.deepEqual(rangesForData('2026-09-01T00:00:00Z', now), ['24h', '7d', '30d'])
  assert.deepEqual(rangesForData(null, now), ['24h', '7d', '30d'])
})
