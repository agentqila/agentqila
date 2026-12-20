import test from 'node:test'
import assert from 'node:assert/strict'
import { buildToolGraph, filterGraph, suggestMinCalls, labelledEdges, handoffEdges, nodeTags, nodeText, metricOf, edgeKey, callouts, metricValue, fmtMetric, MAX_TOOL_NODES } from './toolGraph.js'

const MAIN = 'main-run'; const SUB = 'sub-run'; const DEEP = 'deep-run'
const agents = [{ run_id: MAIN, kind: 'main', depth: 0, running: true }, { run_id: SUB, kind: 'subagent', name: 'Plan', depth: 1, parent_id: MAIN },
  { run_id: DEEP, kind: 'subagent', name: 'Test', depth: 2, parent_id: SUB }]
const row = (run, name, calls, extra = {}) => ({ run_id: run, name, server: '', group: 'tool', calls, open: 0, errors: 0, tracked_calls: calls, p50_ms: 5, p95_ms: 9, p99_ms: 12, max_ms: 12, ...extra })
const rows = [row(MAIN, 'Bash', 50), row(MAIN, 'Read', 30), row(SUB, 'Read', 4), row(SUB, 'Edit', 2), row(DEEP, 'Grep', 1), row(DEEP, 'Glob', 1)]

test('build keeps the old cap by default and takes all tools when asked', () => {
  const many = Array.from({ length: 40 }, (_, i) => row(MAIN, 't' + i, 40 - i))
  assert.equal(buildToolGraph(many, agents).nodes.filter((n) => n.type === 'tool').length, MAX_TOOL_NODES)
  assert.equal(buildToolGraph(many, agents, { maxTools: Infinity }).nodes.filter((n) => n.type === 'tool').length, 40)
})

test('minimum calls drops weak edges and the nodes left without one, and counts them', () => {
  const g = buildToolGraph(rows, agents, { maxTools: Infinity })
  const f = filterGraph(g, { minCalls: 3 })
  assert.deepEqual(f.nodes.filter((n) => n.type === 'tool').map((n) => n.label).sort(), ['Bash', 'Read'])
  assert.equal(f.hidden.lowCalls, 3) // Edit, Grep, Glob
  assert.ok(f.edges.every((e) => e.type !== 'call' || e.calls >= 3))
  assert.equal(f.edges.filter((e) => e.type === 'delegate').length, 2)
  assert.equal(filterGraph(g, { minCalls: 1 }).hidden.lowCalls, 0)
})

test('depth hides deeper agents, their delegation edges and tools only they used', () => {
  const g = buildToolGraph(rows, agents, { maxTools: Infinity })
  const main = filterGraph(g, { depth: 0 })
  assert.deepEqual(main.nodes.filter((n) => n.type === 'agent').map((n) => n.id), [MAIN])
  assert.deepEqual(main.nodes.filter((n) => n.type === 'tool').map((n) => n.label).sort(), ['Bash', 'Read'])
  assert.equal(main.hidden.depth, 2); assert.equal(main.edges.filter((e) => e.type === 'delegate').length, 0)
  const one = filterGraph(g, { depth: 1 })
  assert.equal(one.nodes.filter((n) => n.type === 'agent').length, 2)
  assert.ok(one.nodes.some((n) => n.label === 'Edit')); assert.ok(!one.nodes.some((n) => n.label === 'Grep'))
  assert.equal(filterGraph(g, { depth: null }).nodes.filter((n) => n.type === 'agent').length, 3)
})

test('node cap keeps the most called and reports the rest; edges follow the kept nodes', () => {
  const g = buildToolGraph(rows, agents, { maxTools: Infinity })
  const f = filterGraph(g, { maxTools: 2 })
  assert.deepEqual(f.nodes.filter((n) => n.type === 'tool').map((n) => n.label), ['Bash', 'Read']) // most called first (Bash 50, Read 34)
  assert.equal(f.nodes.filter((n) => n.type === 'tool').length, 2); assert.equal(f.hidden.cap, 3)
  const ids = new Set(f.nodes.map((n) => n.id))
  assert.ok(f.edges.every((e) => ids.has(e.from) && ids.has(e.to)))
})

test('empty or missing graph is safe', () => {
  assert.deepEqual(filterGraph(null).nodes, []); assert.equal(suggestMinCalls(null), 1)
})

test('suggested minimum is 1 for a small graph and rises with a large one', () => {
  const small = buildToolGraph(rows, agents, { maxTools: Infinity })
  assert.equal(suggestMinCalls(small), 1)
  const edges = Array.from({ length: 178 }, (_, i) => ({ from: 'a', to: 't' + i, type: 'call', calls: i < 20 ? 60 : i < 60 ? 6 : 1 }))
  const big = { nodes: [], edges }
  const t = suggestMinCalls(big, 40)
  assert.ok(t >= 2); assert.ok(edges.filter((e) => e.calls >= t).length <= 40)
  assert.equal(suggestMinCalls({ nodes: [], edges: Array.from({ length: 100 }, () => ({ type: 'call', calls: 1 })) }, 40), 2)
})

test('edge labels: top N by calls plus the selected node, or all', () => {
  const edges = [{ type: 'call', from: 'a', to: 'x', calls: 9 }, { type: 'call', from: 'a', to: 'y', calls: 5 }, { type: 'call', from: 'b', to: 'z', calls: 1 }, { type: 'delegate', from: 'a', to: 'b', calls: 1 }]
  const top = labelledEdges(edges, { top: 1 })
  assert.deepEqual([...top], [edgeKey(edges[0])])
  assert.ok(labelledEdges(edges, { top: 1, selectedId: 'z' }).has(edgeKey(edges[2])))
  assert.equal(labelledEdges(edges, { showAll: true }).size, 3) // delegation edges carry no count label
  assert.equal(labelledEdges(null).size, 0)
})

test('handoff edges count writer to reader pairs among known agents', () => {
  const notes = [{ writer_run_id: 'a', reader_run_id: 'b' }, { writer_run_id: 'a', reader_run_id: 'b' }, { writer_run_id: 'a', reader_run_id: 'a' }, { writer_run_id: 'a', reader_run_id: 'zz' }, null]
  const h = handoffEdges(notes, ['a', 'b'])
  assert.equal(h.length, 1); assert.deepEqual([h[0].from, h[0].to, h[0].calls, h[0].type], ['a', 'b', 2, 'handoff'])
  assert.deepEqual(handoffEdges(undefined, undefined), [])
})

test('tags, node text and metric ids', () => {
  const g = buildToolGraph([row(MAIN, 'Bash', 5, { p95_ms: 900, errors: 2 }), row(MAIN, 'Read', 5, { p95_ms: 10 })], agents, { maxTools: Infinity })
  const co = callouts(g)
  assert.deepEqual(nodeTags(g.nodes.find((n) => n.id === MAIN), co), ['LIVE'])
  assert.deepEqual(nodeTags(co.slowest, co), co.errorProne.id === co.slowest.id ? ['Slowest', 'Most errors'] : ['Slowest'])
  assert.equal(nodeText(2, '1.2 s'), 'L2  1.2 s'); assert.equal(nodeText(null, 'not scored'), 'not scored')
  assert.equal(metricOf('latency', 'p99'), 'p99'); assert.equal(metricOf('errors'), 'errors'); assert.equal(metricOf('class'), 'class')
  assert.equal(metricValue({ p95_ms: 3 }, 'class'), null); assert.equal(fmtMetric(null, 'class'), 'class not captured')
})
