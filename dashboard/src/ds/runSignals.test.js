import test from 'node:test'
import assert from 'node:assert/strict'
import { needsAttention, LENSES, SIGNALS, chipHref, chipText, chipView, cleanLens, indexNodes, lensColor, nodeIdOf, TONE_COLOR, TONE_GLYPH } from './runSignals.js'

const sig = (o) => ({ value: 1, unit: 'count', tone: 'good', has_data: true, detail: 'd', parts: {}, ...o })

test('no data reads n/a, never 0; zero is a real number', () => {
  assert.equal(chipText(sig({ has_data: false, value: null })), 'n/a')
  assert.equal(chipText(undefined), 'n/a')
  assert.equal(chipText(sig({ value: 0 })), '0')
  assert.equal(chipText(sig({ unit: 'score', value: 0.875 })), '0.88')
  assert.equal(chipText(sig({ unit: 'layers', value: 2 })), '2/3')
  assert.equal(chipText(sig({ unit: 'usd', value: 0.1234 })), '$0.123')
  assert.equal(chipText(sig({ unit: 'usd', value: 12.5 })), '$12.50')
})

test('a chip carries a shape and a label as well as the colour, and the hover is the server definition then the detail', () => {
  const v = chipView('safety', sig({ value: 3, tone: 'bad', detail: '3 request(s)' }), { safety: 'Safety: one line.' })
  assert.equal(v.glyph, TONE_GLYPH.bad)
  assert.equal(v.title, 'Safety: one line.\n3 request(s)')
  assert.match(v.aria, /^Safety: 3, bad$/)
  const shapes = new Set(['good', 'watch', 'bad', 'none'].map((t) => TONE_GLYPH[t]))
  assert.equal(shapes.size, 4)
  const nd = chipView('quality', sig({ has_data: false, value: null, tone: 'good' }), {})
  assert.equal(nd.tone, 'none'); assert.equal(nd.noData, true); assert.match(nd.aria, /no data/)
  assert.equal(chipView('cost', undefined, {}).text, 'n/a')
})

test('node ids match the server: agent, turn:<n>, run:<id>', () => {
  assert.equal(nodeIdOf({ tag: 'agent' }), 'agent')
  assert.equal(nodeIdOf({ tag: 'turn', turn: 0 }), 'turn:0')
  assert.equal(nodeIdOf({ tag: 'turn' }), '')
  assert.equal(nodeIdOf({ tag: 'subagent', runId: 'r1' }), 'run:r1')
  assert.equal(nodeIdOf({ tag: 'side call', runId: 'r2' }), 'run:r2')
  assert.equal(nodeIdOf({ tag: 'tools' }), '')
  assert.equal(nodeIdOf({ tag: 'ha' }), '')
})

test('a failed or malformed answer gives no nodes (the chips are absent)', () => {
  for (const bad of [null, undefined, {}, { nodes: 'x' }, { nodes: [null, { id: 3 }] }]) assert.equal(indexNodes(bad).size, 0)
  assert.equal(indexNodes({ nodes: [{ id: 'agent' }, { id: 'turn:1' }] }).size, 2)
})

test('the lens colours a bar by the signal tone; no data is grey; no lens keeps the bar colour', () => {
  const node = { signals: { cost: sig({ tone: 'bad' }), quality: sig({ has_data: false, value: null, tone: 'good' }) } }
  assert.equal(lensColor(node, 'cost'), TONE_COLOR.bad)
  assert.equal(lensColor(node, 'quality'), TONE_COLOR.none)
  assert.equal(lensColor(node, 'safety'), TONE_COLOR.none)
  assert.equal(lensColor(node, 'none'), null)
  assert.equal(lensColor(null, 'cost'), TONE_COLOR.none)
  assert.equal(cleanLens('cost'), 'cost'); assert.equal(cleanLens('nope'), 'none'); assert.equal(cleanLens(null), 'none')
  assert.deepEqual(LENSES.map((l) => l[0]), ['none', 'cost', 'quality', 'safety', 'enforcement'])
})

test('chips open the existing pages filtered to the node', () => {
  const r = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
  assert.equal(chipHref('safety', r, 'turn', 3), `/runs/${r}?tab=warnings&turn=3`)
  assert.equal(chipHref('enforcement', r, 'agent'), `/runs/${r}?tab=warnings`)
  assert.equal(chipHref('quality', r, 'turn', 0), `/runs/${r}?tab=quality&turn=0`)
  assert.equal(chipHref('cost', r, 'run'), `/runs/${r}?tab=cost`)
  assert.equal(chipHref('incident', r, 'agent'), `/runs/${r}?tab=incidents`)
  assert.equal(chipHref('coverage', r, 'agent'), '/governance/coverage')
  assert.equal(SIGNALS.length, 6)
})

test('needsAttention: only a watch or bad judgement under the lens counts', () => {
  const n = (tone, has = true) => ({ signals: { safety: { tone, has_data: has }, cost: { tone: 'bad', has_data: true } } })
  assert.equal(needsAttention(n('bad'), 'safety'), true)
  assert.equal(needsAttention(n('watch'), 'safety'), true)
  assert.equal(needsAttention(n('good'), 'safety'), false)
  assert.equal(needsAttention(n('bad', false), 'safety'), false)
  assert.equal(needsAttention(n('bad'), 'none'), false)
  assert.equal(needsAttention(null, 'safety'), false)
})
