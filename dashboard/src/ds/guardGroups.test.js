import test from 'node:test'
import assert from 'node:assert/strict'
import { groupGuardEvents, kindTitle, limitScale, recachedTokens, stripPrefix, timelineBins } from './guardGroups.js'

const P = 'AgentQila guard: '
const ev = (t, usd, tok, kind = 'cache_loss_usd', action = 'warn') => ({
  kind, action, usd, created_at: t,
  message: `${P}an earlier message changed; this request re-caches ≈${tok} tokens (≈$${usd}) - do x`,
})

test('recachedTokens and stripPrefix read the message the event already carries', () => {
  assert.equal(recachedTokens(ev('x', 1.7, '439,924').message), 439924)
  assert.equal(recachedTokens('no tokens here'), null)
  assert.equal(stripPrefix(`${P}abc`), 'abc')
  assert.equal(stripPrefix(null), '')
})

test('groups by kind and action: count, sum, average, newest first, nothing dropped', () => {
  const events = [
    ev('2026-10-31T10:00:00Z', 1, '100'), ev('2026-10-31T12:00:00Z', 3, '300'), ev('2026-10-31T11:00:00Z', 2, '200'),
    { kind: 'loop', action: 'block', usd: 0, created_at: '2026-10-31T09:00:00Z', message: `${P}loop` },
  ]
  const g = groupGuardEvents(events, 2)
  assert.equal(g.length, 2)
  assert.equal(g[0].kind, 'cache_loss_usd')
  assert.equal(g[0].count, 3)
  assert.equal(g[0].totalUsd, 6)
  assert.equal(g[0].avgUsd, 2)
  assert.equal(g[0].last, '2026-10-31T12:00:00Z')
  assert.deepEqual(g[0].latest.map((r) => r.tokens), [300, 200])
  assert.equal(g[0].all.length, 3)
  assert.equal(g[1].action, 'block')
  assert.equal(g[1].title, 'Repeated tool calls (loop)')
})

test('empty and malformed input is safe', () => {
  assert.deepEqual(groupGuardEvents(undefined), [])
  assert.deepEqual(groupGuardEvents([null, 5]), [])
  const g = groupGuardEvents([{ message: 'x' }])
  assert.equal(g[0].count, 1)
  assert.equal(g[0].avgUsd, 0)
})

test('kindTitle: plain words, falls back to the kind', () => {
  assert.equal(kindTitle('cache_loss_usd', `${P}an earlier message changed; x`), 'Conversation history changed')
  assert.equal(kindTitle('cache_loss_usd', `${P}model changed from a to b; x`), 'Model changed, prompt cache re-written')
  assert.equal(kindTitle('weird_kind', ''), 'weird kind')
})

test('timelineBins spreads occurrences oldest first', () => {
  assert.deepEqual(timelineBins([]), [])
  const b = timelineBins([1000, 2000, 3000, 4000], 4)
  assert.equal(b.reduce((s, x) => s + x, 0), 4)
  assert.equal(b[0], 1)
  assert.deepEqual(timelineBins([5, 5], 3), [0, 0, 2])
})

test('limitScale: marker at the warn level, ratio text, only once over warn', () => {
  const base = { enabled: true, unit: 'usd', warn: 20, block: null, next_warn_at: 320 }
  const s = limitScale({ ...base, used: 223.46 })
  assert.equal(s.ratioText, '11x the warn limit')
  assert.equal(s.markerPct, 6.25)
  assert.ok(Math.abs(s.fillPct - 69.83) < 0.1)
  assert.equal(limitScale({ ...base, used: 30 }).ratio, 1.5)
  assert.equal(limitScale({ ...base, used: 10 }), null)
  assert.equal(limitScale({ ...base, unit: 'turns', used: 300 }), null)
  assert.equal(limitScale({ ...base, enabled: false, used: 300 }), null)
  assert.equal(limitScale({ ...base, warn: null, used: 300 }), null)
  assert.equal(limitScale(null), null)
})

test('cache-loss groups are marked predicted; spend groups are not', () => {
  const g = groupGuardEvents([ev('2026-10-31T10:00:00Z', 1, '100'), { kind: 'session_usd', action: 'warn', usd: 25, created_at: '2026-10-31T09:00:00Z', message: 'x' }])
  assert.equal(g.find((x) => x.kind === 'cache_loss_usd').predicted, true)
  assert.equal(g.find((x) => x.kind === 'session_usd').predicted, false)
})
