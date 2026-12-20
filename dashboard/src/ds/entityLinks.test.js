import test from 'node:test'
import assert from 'node:assert/strict'
import { ENTITY_KINDS, entityRoute, entityLink, listFor, REDACTED_LABEL, OTHER_WS_REASON } from './entityLinks.js'

const RUN = '11111111-1111-4111-8111-111111111111'

test('every kind has a route; unknown kinds and empty ids have none', () => {
  const want = {
    run: `/runs/${RUN}`, subagent: `/runs/${RUN}`, session: '/runs/topology?session=sess-1', span: '/span/sp1', toolcall: '/span/sp1',
    tool: '/guard/tools?tool=Read', asset: '/context-catalog/a1', namespace: '/context-catalog/n1', model: '/cost/models?model=claude-opus',
    rule: '/guard?rule=r1', alert: '/guard/alerts?alert=al1', incident: '/incidents/9', finding: '/?finding=cost%3Ax%3Ay',
    client: '/runs?client=claude-code', agent: '/cost/agents?agent=planner', workspace: '/account/workspaces/ws2',
    held: '/debug?held=h7', budget: '/budget',
  }
  const ids = { run: RUN, subagent: RUN, session: 'sess-1', span: 'sp1', toolcall: 'sp1', tool: 'Read', asset: 'a1', namespace: 'n1', model: 'claude-opus', rule: 'r1', alert: 'al1', incident: '9', finding: 'cost:x:y', client: 'claude-code', agent: 'planner', workspace: 'ws2', held: 'h7', budget: 'workspace' }
  assert.deepEqual([...ENTITY_KINDS].sort(), Object.keys(want).sort())
  for (const k of ENTITY_KINDS) assert.equal(entityRoute(k, ids[k]), want[k], k)
  assert.equal(entityRoute('nope', 'x'), '')
  assert.equal(entityRoute('run', ''), '')
})

test('inside a workspace links get the /w/<ws> prefix; catalog items open the workspace explorer; account pages stay unprefixed', () => {
  assert.equal(entityLink({ kind: 'run', id: RUN }, { currentWs: 'ws1' }).href, `/w/ws1/runs/${RUN}`)
  assert.equal(entityLink({ kind: 'asset', id: 'a1' }, { currentWs: 'ws1' }).href, '/w/ws1/context-catalog/a1')
  assert.equal(entityLink({ kind: 'workspace', id: 'ws1' }, { currentWs: 'ws1' }).href, '/account/workspaces/ws1')
  assert.equal(entityLink({ kind: 'run', id: RUN }).href, `/runs/${RUN}`)
})

test('labels: short ids for runs, given label wins, missing id is a dash with no link', () => {
  assert.equal(entityLink({ kind: 'run', id: RUN }).label, '11111111')
  assert.equal(entityLink({ kind: 'tool', id: 'Read' }).label, 'Read')
  assert.equal(entityLink({ kind: 'run', id: RUN, label: 'fix bug' }).label, 'fix bug')
  const none = entityLink({ kind: 'run', id: '' })
  assert.equal(none.href, ''); assert.equal(none.label, '—')
})

test('a gated path (capability excluded) is plain text with the reason, never a dead link', () => {
  const l = entityLink({ kind: 'tool', id: 'Read' }, { excluded: { 'ui:tool-decisions': { level: 'org' } } })
  assert.equal(l.href, ''); assert.match(l.reason, /Excluded by policy \(org level\)/)
  assert.equal(l.capability, 'ui:tool-decisions')
  assert.ok(entityLink({ kind: 'tool', id: 'Read' }, { excluded: {} }).href)
})

test('an entity of another workspace is plain text with a reason; a redacted hop has no id at all', () => {
  const o = entityLink({ kind: 'run', id: RUN, ws: 'ws2' }, { currentWs: 'ws1' })
  assert.equal(o.href, ''); assert.equal(o.reason, OTHER_WS_REASON)
  assert.ok(entityLink({ kind: 'run', id: RUN, ws: 'ws1' }, { currentWs: 'ws1' }).href)
  const r = entityLink({ kind: 'run', redacted: true })
  assert.equal(r.href, ''); assert.equal(r.label, REDACTED_LABEL); assert.equal(r.id, '')
})

test('listFor gives the rows page behind an aggregate, scoped', () => {
  assert.equal(listFor('runs', { client: 'claude-code', window: '24h' }), '/runs?client=claude-code&window=24h')
  assert.equal(listFor('incidents'), '/incidents')
  assert.equal(listFor('tool-calls', { tool: 'Read' }), '/guard/tools?tool=Read')
  assert.equal(listFor('unknown'), '')
})

test('a run link can open one of its tabs or its replay/provenance page, still prefixed and gated', () => {
  assert.equal(entityLink({ kind: 'run', id: RUN, tab: 'heatmap' }).href, `/runs/${RUN}?tab=heatmap`)
  assert.equal(entityLink({ kind: 'run', id: RUN, sub: 'provenance' }, { currentWs: 'ws1' }).href, `/w/ws1/runs/${RUN}/provenance`)
  assert.equal(entityLink({ kind: 'run', id: RUN, sub: 'nope' }).href, `/runs/${RUN}`)
  assert.equal(entityLink({ kind: 'tool', id: 'Read', tab: 'x' }).href, '/guard/tools?tool=Read')
})

test('a span link can carry its run (?run=) so the span page can draw the run path; a bad run id is dropped', () => {
  assert.equal(entityLink({ kind: 'span', id: 'sp1', run: RUN }).href, `/span/sp1?run=${RUN}`)
  assert.equal(entityLink({ kind: 'toolcall', id: 'sp1', run: RUN }, { currentWs: 'ws1' }).href, `/w/ws1/span/sp1?run=${RUN}`)
  assert.equal(entityLink({ kind: 'span', id: 'sp1', run: 'nope' }).href, '/span/sp1')
})
