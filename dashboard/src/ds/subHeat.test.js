import test from 'node:test'
import assert from 'node:assert/strict'
import { resolveKind, rememberKind, subName, parentName, parentsOf, filterParent, asHeatRuns, rowParents, parentCell, cellRuns, subHeadline, KIND_KEY, UNNAMED, NO_PARENT } from './subHeat.js'
import { heatGrid } from './runsHeat.js'

const R = (id, o = {}) => ({ run_id: id, started_at: '2026-10-10T10:00:00Z', ended_at: '2026-10-10T11:00:00Z', agent_type: 'Explore', parent_agent: 'planner', ...o })
const store = () => { const m = {}; return { getItem: k => (k in m ? m[k] : null), setItem: (k, v) => { m[k] = v }, m } }

test('resolveKind: url wins, then storage, then agents; broken storage is fine', () => {
  const s = store(); s.setItem(KIND_KEY, 'subagents')
  assert.equal(resolveKind('agents', s), 'agents')
  assert.equal(resolveKind('', s), 'subagents')
  assert.equal(resolveKind('junk', store()), 'agents')
  assert.equal(resolveKind('', { getItem() { throw new Error('blocked') } }), 'agents')
  assert.equal(resolveKind('', null), 'agents')
})
test('rememberKind writes only known kinds and never throws', () => {
  const s = store(); rememberKind('subagents', s); assert.equal(s.m[KIND_KEY], 'subagents')
  rememberKind('x', s); assert.equal(s.m[KIND_KEY], 'agents')
  assert.doesNotThrow(() => rememberKind('subagents', { setItem() { throw new Error('full') } }))
})
test('names: name before type before stand-in; parent falls back to client', () => {
  assert.equal(subName({ agent_name: 'scout', agent_type: 'Explore' }), 'scout')
  assert.equal(subName({ agent_type: 'Explore' }), 'Explore')
  assert.equal(subName({}), UNNAMED)
  assert.equal(parentName({ parent_client: 'claude_code' }), 'claude_code')
  assert.equal(parentName({}), NO_PARENT)
})
test('parentsOf counts and sorts; filterParent keeps one parent', () => {
  const runs = [R('a'), R('b'), R('c', { parent_agent: 'writer' })]
  assert.deepEqual(parentsOf(runs), [{ name: 'planner', count: 2 }, { name: 'writer', count: 1 }])
  assert.equal(filterParent(runs, 'writer').length, 1)
  assert.equal(filterParent(runs, '').length, 3)
  assert.deepEqual(parentsOf(null), [])
})
test('asHeatRuns feeds heatGrid: rows are sub-agent names or parents, cells list run ids', () => {
  const runs = [R('a'), R('b', { agent_name: 'scout' }), R('c', { parent_agent: 'writer' })]
  const since = Date.parse('2026-10-10T00:00:00Z'); const until = Date.parse('2026-10-10T23:00:00Z')
  const g = heatGrid(asHeatRuns(runs, 'sub'), { rowBy: 'client', metric: 'activity', bucket: 'hour', sinceMs: since, untilMs: until })
  assert.deepEqual(g.rows.map(r => r.label).sort(), ['Explore', 'scout'])
  assert.deepEqual(g.rows.find(r => r.label === 'Explore').allRunIds.sort(), ['a', 'c'])
  const gp = heatGrid(asHeatRuns(runs, 'parent'), { rowBy: 'client', metric: 'activity', bucket: 'hour', sinceMs: since, untilMs: until })
  assert.deepEqual(gp.rows.map(r => r.label).sort(), ['planner', 'writer'])
})
test('rowParents and parentCell', () => {
  const runs = [R('a'), R('c', { parent_agent: 'writer' }), R('d', { parent_agent: 'zed' }), R('e', { agent_type: 'Plan' })]
  assert.deepEqual(rowParents(runs, 'Explore', 'sub'), ['planner', 'writer', 'zed'])
  assert.deepEqual(rowParents(runs, 'writer', 'parent'), ['writer'])
  assert.equal(parentCell([]), NO_PARENT)
  assert.equal(parentCell(['a', 'b']), 'a, b')
  assert.equal(parentCell(['a', 'b', 'c', 'd']), 'a, b +2')
})
test('cellRuns orders by start and ignores unknown ids', () => {
  const runs = [R('b', { started_at: '2026-10-10T12:00:00Z' }), R('a')]
  assert.deepEqual(cellRuns(runs, ['b', 'a', 'zz']).map(r => r.run_id), ['a', 'b'])
  assert.deepEqual(cellRuns(runs, null), [])
})
test('subHeadline names the parents and counts side calls; empty gives nothing', () => {
  assert.equal(subHeadline([], '7 days'), '')
  const t = subHeadline([R('a'), R('b', { side_call: true })], '7 days')
  assert.match(t, /2 sub-agent runs/); assert.match(t, /most by planner, 2/); assert.match(t, /1 is a side call/)
  assert.match(subHeadline([R('a')], '24 hours'), /1 sub-agent run in/)
})
