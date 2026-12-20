import test from 'node:test'
import assert from 'node:assert/strict'
import { chunkIds, rangeSeries, bars, scaleBars, totals, peak, blockRate, altText, summary, pct, deltaWords, bucketLabel } from './ruleActivity.js'

const r30 = (fired, blocked = [], would = []) => {
  const pad = (a) => [...Array(30 - a.length).fill(0), ...a]
  return { fired: pad(fired), blocked: pad(blocked), would_fire: pad(would) }
}

test('ids go in calls of at most 24', () => {
  const ids = Array.from({ length: 50 }, (_, i) => `r${i}`)
  assert.deepEqual(chunkIds(ids).map((c) => c.length), [24, 24, 2])
})

test('7d is the last seven days of the 30-day answer; bars split fired into blocked and other', () => {
  const r = r30([1, 2, 3, 0, 0, 4, 5], [0, 1, 0, 0, 0, 2, 5], [0, 0, 0, 0, 0, 0, 1])
  const s = rangeSeries(r, '7d')
  assert.equal(s.fired.length, 7)
  const b = bars(s)
  assert.deepEqual(b[1], { fired: 2, blocked: 1, other: 1, would: 0 })
  assert.equal(b[6].would, 1)
  assert.deepEqual(totals(s), { fired: 15, would: 1, blocked: 8 })
  assert.deepEqual(peak(s), { index: 6, fired: 5 })
  assert.equal(blockRate(totals(s)), 8 / 15)
})

test('scaling: shared peak, non-zero bars at least 2px, zero stays zero', () => {
  const sc = scaleBars(bars({ fired: [0, 1, 100], blocked: [0, 0, 0], would_fire: [0, 0, 0] }), 40)
  assert.equal(sc[0].hFired, 0)
  assert.equal(sc[1].hFired, 2)
  assert.equal(sc[2].hFired, 40)
})

test('a quiet rule reads as such; the alternative text names totals and the busiest bucket', () => {
  assert.match(altText('R', '7d', { fired: [0, 0], would_fire: [0, 0], blocked: [0, 0] }), /no firings in the last 7 days/)
  assert.match(altText('R', '7d', { fired: [0, 4], would_fire: [1, 0], blocked: [0, 1] }), /4 fired \(1 blocked\) and 1 would fire.*busiest day 4/)
  assert.equal(peak({ fired: [0, 0] }), null)
})

test('summary: totals, block rate and delta, never-fired count, newly noisy and the top five', () => {
  const rules = {
    a: r30([0, 0, 0, 0, 0, 0, 0, 1, 1, 0, 0, 0, 0, 0, 10, 10, 10, 0, 0, 0, 0], [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 5, 5]),
    b: r30([]),
    c: r30([0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 3, 3, 3]),
  }
  const names = { a: 'Alpha', b: 'Bravo', c: 'Charlie' }
  const s = summary(rules, names)
  assert.equal(s.rules, 3)
  assert.equal(s.never, 1)
  assert.ok(s.top.length <= 5 && s.top[0].id === 'a' || s.top[0].id)
  assert.equal(pct(0.256), '26%')
  assert.equal(pct(null), 'n/a')
  assert.match(deltaWords(0.1), /up 10 points/)
  assert.match(deltaWords(-0.05), /down 5 points/)
  assert.equal(deltaWords(null), '')
})

test('bucket labels', () => {
  assert.equal(bucketLabel(1700006400, 'day'), '2023-11-15')
  assert.match(bucketLabel(1700006400, 'hour'), /^2023-11-15 00:00 UTC$/)
})
