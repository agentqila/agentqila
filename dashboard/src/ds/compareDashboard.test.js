import test from 'node:test'
import assert from 'node:assert/strict'
import { dashboardTiles, majorSentence } from './compareRuns.js'

const facts = [
  { key: 'cost', label: 'Cost', kind: 'number', unit: 'usd', a: 198.96, b: 4.27, abs: -194.69, pct: -97.85, better: 'b', same: false },
  { key: 'tokens_in', label: 'Tokens in', kind: 'number', unit: 'tokens', a: 1000, b: 1200, abs: 200, pct: 20, better: 'neutral', same: false },
  { key: 'dur', label: 'Duration', kind: 'number', unit: 's', a: 10, b: 20, abs: 10, pct: 100, better: 'a', same: false },
  { key: 'status', label: 'Status', kind: 'text', a: 'ok', b: 'ok', same: true },
  { key: 'quality_score', label: 'Quality', kind: 'number', unit: 'score', a: null, b: null, same: true },
]
test('dashboard: the biggest judged change is the one major tile', () => {
  const d = dashboardTiles(facts)
  assert.equal(d.major, 'dur')                      // +100% beats -97.85%
  assert.equal(d.tiles.filter((t) => t.major).length, 1)
  assert.equal(d.tiles.find((t) => t.key === 'cost').tone, 'win')
  assert.equal(d.tiles.find((t) => t.key === 'dur').tone, 'loss')
  assert.equal(d.tiles.find((t) => t.key === 'tokens_in').tone, 'neutral')
  assert.ok(!d.tiles.some((t) => t.key === 'status'))   // text facts are not tiles
})
test('dashboard: no judged change, no major tile and no sentence', () => {
  const d = dashboardTiles([{ key: 'tokens_in', label: 'Tokens in', kind: 'number', unit: 'tokens', a: 1, b: 2, abs: 1, pct: 100, better: 'neutral', same: false }])
  assert.equal(d.major, null)
  assert.equal(majorSentence([]), null)
})
test('dashboard: the sentence names the side that is better', () => {
  assert.match(majorSentence(facts.slice(0, 1)), /^Cost fell 98% from A to B .*run B is better\.$/)
})
