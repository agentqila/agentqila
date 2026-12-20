import test from 'node:test'
import assert from 'node:assert/strict'
import { sourceKind, kindLabel, nodeHandling, nodeClasses, savingsPct, filterNodes, kindsOf, flowModel, edgeText, kpiTiles, HANDLING_LIST } from './lineageView.js'

const N = (source, i, o, extra = {}) => ({ source, input_tokens: i, output_tokens: o, transformations: [], timestamp: '', ...extra })

test('source kind and label', () => {
  assert.equal(sourceKind('tool/Bash'), 'tool'); assert.equal(sourceKind(''), 'other'); assert.equal(kindLabel('tool'), 'Tool results'); assert.equal(kindLabel('zzz'), 'zzz')
})
test('handling: blocked beats redacted beats passed; tokenized is never produced', () => {
  assert.equal(nodeHandling(N('a/b', 1, 1, { transformations: ['compressed'] })), 'passed')
  assert.equal(nodeHandling(N('a/b', 1, 1, { transformations: ['redacted'] })), 'redacted')
  assert.equal(nodeHandling(N('a/b', 1, 1, { redacted: true })), 'redacted')
  assert.equal(nodeHandling(N('a/b', 1, 1, { transformations: ['redacted', 'blocked'] })), 'blocked')
  assert.equal(nodeHandling(N('a/b', 1, 1, { blocked_count: 2 })), 'blocked')
  assert.equal(nodeHandling(null), 'passed')
  assert.equal(HANDLING_LIST.find((h) => h.id === 'tokenized').captured, false)
})
test('classes only from evidence', () => {
  assert.deepEqual(nodeClasses(N('a/b', 1, 1)), [])
  assert.deepEqual(nodeClasses(N('a/b', 1, 1, { transformations: ['pii_detected'] })), ['personal-data'])
  assert.deepEqual(nodeClasses(N('a/b', 1, 1, { pii_count: 2, secrets_count: 1 })), ['personal-data', 'secret'])
})
test('savings percent and zero input', () => { assert.equal(savingsPct(N('a/b', 200, 150)), 25); assert.equal(savingsPct(N('a/b', 0, 0)), 0) })
test('filter and kinds', () => {
  const l = [N('tool/Read', 1, 1), N('mcp/x', 1, 1), N('tool/Bash', 1, 1)]
  assert.equal(filterNodes(l, 'tool').length, 2); assert.equal(filterNodes(l, '').length, 3); assert.deepEqual(kindsOf(l), ['tool', 'mcp']); assert.deepEqual(filterNodes(null, 'x'), [])
})
test('flow groups by kind, worst handling and class union, window = tokens out', () => {
  const f = flowModel([N('tool/Read', 1000, 600, { pii_count: 1 }), N('tool/Bash', 500, 400), N('mcp/pay', 300, 300, { blocked_count: 1, secrets_count: 1 }), N('user/prompt', 100, 100)])
  assert.deepEqual(f.sources.map((s) => s.kind), ['tool', 'mcp', 'user'])
  const tool = f.sources[0]
  assert.equal(tool.tokensIn, 1500); assert.equal(tool.tokensOut, 1000); assert.equal(tool.rows, 2); assert.deepEqual(tool.classes, ['personal-data'])
  assert.equal(f.sources[1].handling, 'blocked'); assert.equal(f.sources[1].blockedRows, 1)
  assert.equal(f.windowTokens, 1400); assert.equal(f.totalIn, 1900)
  assert.equal(edgeText(f.sources[2]), 'class not captured · passed'); assert.equal(edgeText(tool), 'personal-data · passed')
})
test('flow caps groups and joins the rest', () => {
  const l = Array.from({ length: 12 }, (_, i) => N(`k${i}/x`, 100 - i, 50, i === 11 ? { blocked_count: 1 } : {}))
  const f = flowModel(l, 5)
  assert.equal(f.sources.length, 5); assert.equal(f.hiddenKinds, 8); assert.equal(f.sources[4].label, 'Other sources'); assert.equal(f.sources[4].handling, 'blocked')
  assert.equal(f.totalIn, l.reduce((t, n) => t + n.input_tokens, 0))
  assert.deepEqual(flowModel(null).sources, [])
})
test('kpi tiles keep the four old figures', () => {
  const t = kpiTiles({ total_nodes: 1284, total_original_tokens: 100000, total_current_tokens: 69000, savings_pct: 31 }, [N('a/b', 1, 1), N('c/d', 1, 1)])
  assert.deepEqual(t.map((x) => x.label), ['Total nodes', 'Original tokens', 'Current tokens', 'Savings'])
  assert.equal(t[3].value, '31%'); assert.match(t[3].sub, /31,000 tokens saved/); assert.match(t[0].sub, /2 source kind/)
  assert.equal(kpiTiles(null, null)[0].value, '0')
})

import { isImportant, importantNodes } from './lineageView.js'
test('a source matters when something was blocked or redacted, or personal data or a secret was found', () => {
  assert.equal(isImportant({ source: 'a', blocked_count: 1 }), true)
  assert.equal(isImportant({ source: 'a', redacted: true }), true)
  assert.equal(isImportant({ source: 'a', secrets_count: 2 }), true)
  assert.equal(isImportant({ source: 'a', pii_count: 1 }), true)
  assert.equal(isImportant({ source: 'a', transformations: ['compressed'] }), false)
  assert.deepEqual(importantNodes([{ source: 'a' }, { source: 'b', blocked_count: 1 }]).map(n => n.source), ['b'])
  assert.deepEqual(importantNodes(null), [])
})

import { truncationNote, listSummary } from './lineageView.js'
test('a cut node list says showing N of M, an uncut one says nothing', () => {
  assert.equal(truncationNote(200, { truncated: true, total: 134124 }), 'showing 200 of 134,124 packets')
  assert.equal(truncationNote(200, { truncated: false, total: 200 }), '')
  assert.equal(truncationNote(0, null), '')
  assert.match(listSummary(3, 200, { truncated: true, total: 1000 }), /^3 of 200 row\(s\) · showing 200 of 1,000 packets/)
  assert.equal(listSummary(3, 3, {}), '3 of 3 row(s)')
})
