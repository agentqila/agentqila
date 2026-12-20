import test from 'node:test'
import assert from 'node:assert/strict'
import { ancestryHops, buildTrail, TRAIL_CAP } from './runPath.js'

const id = (n) => `${String(n).repeat(8)}-1111-4111-8111-111111111111`
const ROOT = id(1), MID = id(2), LEAF = id(3)
const runs = {
  [ROOT]: { id: ROOT, parent_run_id: null, session_id: 'sess-1', workspace: 'ws1' },
  [MID]: { id: MID, parent_run_id: ROOT, session_id: 'sess-1', workspace: 'ws1' },
  [LEAF]: { id: LEAF, parent_run_id: MID, session_id: 'sess-1', workspace: 'ws1' },
}

test('a tool call on a 3-level tree: workspace > session > root run > sub-agents > tool call, root first', () => {
  const hops = ancestryHops({ kind: 'span', id: 'sp9', run_id: LEAF, tool: 'Read' }, runs)
  assert.deepEqual(hops.map((h) => h.kind), ['workspace', 'session', 'run', 'subagent', 'subagent', 'span'])
  assert.equal(hops[2].id, ROOT)
  assert.equal(hops.at(-1).label, 'Read')
  const t = buildTrail(hops, { currentWs: 'ws1' })
  // the root run is one click away from the span page (its trail link)
  assert.equal(t.items[2].href, `/w/ws1/runs/${ROOT}`)
  assert.equal(t.items.at(-1).current, true)
  assert.equal(t.hidden, 0)
})

test('a parent in another workspace is redacted (no id leaves), and so is the session it belongs to', () => {
  const r = { ...runs, [ROOT]: { ...runs[ROOT], workspace: 'ws2' } }
  const t = buildTrail(ancestryHops({ kind: 'run', id: LEAF }, r), { currentWs: 'ws1' })
  const root = t.items.find((x) => x.redacted)
  assert.ok(root, 'one hop redacted')
  assert.equal(root.label, 'redacted (other workspace)'); assert.equal(root.id, ''); assert.equal(root.href, '')
  assert.ok(!JSON.stringify(t).includes(ROOT), 'the other workspace id never reaches the trail')
})

test('a missing parent ends the walk honestly; a cycle does not loop', () => {
  const lost = { [LEAF]: { id: LEAF, parent_run_id: MID, session_id: '' } }
  const h = ancestryHops({ kind: 'run', id: LEAF }, lost)
  assert.equal(h[0].kind, 'subagent'); assert.equal(h[0].unknownParent, true)
  const cyc = { [ROOT]: { id: ROOT, parent_run_id: MID }, [MID]: { id: MID, parent_run_id: ROOT } }
  assert.ok(ancestryHops({ kind: 'run', id: MID }, cyc).length <= 3)
})

test('depth is capped: root kept, "n more" counted, the last hops shown', () => {
  const hops = Array.from({ length: 12 }, (_, i) => ({ kind: i ? 'subagent' : 'run', id: id((i % 9) + 1) }))
  const t = buildTrail(hops)
  assert.equal(TRAIL_CAP, 8)
  assert.equal(t.items.length, TRAIL_CAP)
  assert.equal(t.hidden, 12 - TRAIL_CAP)
  assert.equal(t.items[0].id, hops[0].id)
  assert.equal(t.items.at(-1).id, hops.at(-1).id)
})
