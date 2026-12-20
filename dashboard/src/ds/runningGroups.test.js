import test from 'node:test'
import assert from 'node:assert/strict'
import { safeText, safeTool, etaItem, etaItems, rootItems, filterClients, group, notes, summaryText, capText, visibleGroups, labelOf, rowModel, headerModel, CAP, REDACTED_TEXT, DASH } from './runningGroups.js'

const NOW = Date.parse('2026-11-08T12:00:00Z')
const unix = s => (NOW - s * 1000) / 1000
const ROOT = '7134db3d-0000-0000-0000-000000000001'
const KID = '3f2a91bc-0000-0000-0000-000000000002'
const KID2 = '9c1d00aa-0000-0000-0000-000000000003'
const row = (o) => ({ run_id: ROOT, parent_run_id: '', client: 'claude_code', agent_type: '', name: '', activity: 'computing', state: 'estimate', p50_s: 660, requests: 8, cost_usd: 0.5, last_activity: unix(5), started_at: unix(600), tool_in_flight: null, model: 'claude-opus-5-5', ...o })

test('safeText drops control characters, collapses spaces and clips; safeTool only passes validated names', () => {
  assert.equal(safeText('  a\u0007b \n c  '), 'a b c')
  assert.equal(safeText('x'.repeat(100), 10), 'xxxxxxxxx…')
  assert.equal(safeText(null), '')
  assert.equal(safeTool('Bash'), 'Bash')
  assert.equal(safeTool('mcp__x:y.z-1'), 'mcp__x:y.z-1')
  assert.equal(safeTool('rm -rf /'), null)
  assert.equal(safeTool('<script>'), null)
  assert.equal(safeTool(undefined), null)
})

test('an item from an ETA row: unknown tool is undefined (not "none"), no call means no cost', () => {
  assert.equal(etaItem(row({ tool_in_flight: undefined, ...{} })).tool, null)   // key present, value undefined -> validated away
  const noKey = row(); delete noKey.tool_in_flight
  assert.equal(etaItem(noKey).tool, undefined)
  assert.equal(etaItem(row({ requests: 0, cost_usd: 0 })).cost, null)
  assert.equal(etaItem(row({ requests: 0 })).calls, null)
  assert.equal(etaItem(row({ parent_visible: false, parent_run_id: 'p' })).parentVisible, false)
})

test('a top run is labelled "<client> · run <short id>", a sub-agent "sub-agent · <type> · <title>"', () => {
  assert.equal(labelOf(etaItem(row())), 'claude_code · run 7134db3d')
  assert.equal(labelOf(etaItem(row({ run_id: KID, parent_run_id: ROOT, agent_type: 'Explore', name: 'Graphs for Safety and Guard analytics' }))), 'sub-agent · Explore · Graphs for Safety and Guard analytics')
  assert.equal(labelOf(etaItem(row({ run_id: KID, parent_run_id: ROOT }))), 'sub-agent')
  assert.equal(labelOf(etaItem(row({ client: '' }))), `${DASH} · run 7134db3d`)
  assert.equal(labelOf(etaItem(row({ run_id: KID, parent_run_id: ROOT, name: 'x'.repeat(200) }))).length < 80, true)
})

test('sub-agents group under the root session; groups are newest activity first', () => {
  const live = { runs: [
    row({ run_id: KID, parent_run_id: ROOT, agent_type: 'Explore', name: 'A', last_activity: unix(3) }),
    row({ run_id: ROOT, last_activity: unix(60) }),
    row({ run_id: KID2, parent_run_id: ROOT, name: 'B', last_activity: unix(30) }),
    row({ run_id: 'aaaaaaaa-0000-0000-0000-000000000009', last_activity: unix(10) }),
  ] }
  const g = group(etaItems(live))
  assert.equal(g.length, 2)
  assert.equal(g[0].root.id, ROOT, 'the group with the newest activity (a child, 3 s) is first')
  assert.equal(g[0].root.item.id, ROOT)
  assert.deepEqual(g[0].children.map(c => c.id), [KID, KID2], 'children newest first, the root is not its own child')
  assert.equal(g[1].children.length, 0)
})

test('a grandchild groups under the root; a loop in the parents stops', () => {
  const items = etaItems({ runs: [row({ run_id: ROOT }), row({ run_id: KID, parent_run_id: ROOT }), row({ run_id: KID2, parent_run_id: KID })] })
  const g = group(items)
  assert.equal(g.length, 1)
  assert.deepEqual(g[0].children.map(c => c.id).sort(), [KID, KID2].sort())
  const loop = etaItems({ runs: [row({ run_id: ROOT, parent_run_id: KID }), row({ run_id: KID, parent_run_id: ROOT })] })
  assert.doesNotThrow(() => group(loop))
})

test('a child whose session is not listed: a linked reference header when visible, a redacted header (no link) when outside the workspace', () => {
  const P = 'bbbbbbbb-0000-0000-0000-00000000000b'
  const items = etaItems({ runs: [row({ run_id: KID, parent_run_id: P, parent_visible: true }), row({ run_id: KID2, parent_run_id: 'cccccccc-0000-0000-0000-00000000000c', parent_visible: false })] })
  const g = group(items)
  const to = p => '/w/ws1' + p
  const ref = headerModel(g.find(x => x.root.id === P), NOW, to)
  assert.equal(ref.kind, 'reference')
  assert.equal(ref.href, `/w/ws1/runs/${P}`)
  assert.equal(ref.label, 'claude_code · run bbbbbbbb')
  assert.equal(ref.lineage, `/w/ws1/runs/${P}?tab=agents`)
  const red = headerModel(g.find(x => x.key.startsWith('hidden:')), NOW, to)
  assert.equal(red.kind, 'redacted')
  assert.equal(red.label, REDACTED_TEXT)
  assert.equal(red.href, null)
  assert.equal(red.lineage, null)
  assert.ok(!JSON.stringify(red).includes('cccccccc'), 'the hidden parent id is not in the model')
})

test('two orphans of the same hidden parent share one redacted group', () => {
  const H = 'dddddddd-0000-0000-0000-00000000000d'
  const g = group(etaItems({ runs: [row({ run_id: KID, parent_run_id: H, parent_visible: false }), row({ run_id: KID2, parent_run_id: H, parent_visible: false })] }))
  assert.equal(g.length, 1)
  assert.equal(g[0].children.length, 2)
})

test('row model: links (workspace-prefixed), link name names the run, tool, last activity, calls, est. cost, chip estimate passthrough', () => {
  const e = row({ run_id: KID, parent_run_id: ROOT, agent_type: 'Explore', name: 'Review guard-graphs branch', tool_in_flight: 'Bash', activity: 'maybe_waiting', state: 'maybe_waiting', last_activity: unix(42) })
  const m = rowModel(etaItem(e), NOW, p => '/w/ws1' + p)
  assert.equal(m.href, `/w/ws1/runs/${KID}`)
  assert.equal(m.short, '3f2a91bc')
  assert.equal(m.kind, 'sub-agent')
  assert.equal(m.linkName, 'Open sub-agent run 3f2a91bc: Review guard-graphs branch')
  assert.equal(m.tool, 'Bash')
  assert.equal(m.last, '42 s ago')
  assert.equal(m.calls, '8 calls')
  assert.equal(m.cost, '$0.50 est.')
  assert.equal(m.activity, 'maybe waiting')
  assert.strictEqual(m.est, e, 'the estimate is handed to the chip untouched')
  assert.match(m.text, /sub-agent · Explore · Review guard-graphs branch · 3f2a91bc · maybe waiting · last activity 42 s ago · Bash in flight · 8 calls · \$0\.50 est\./)
})

test('unknown values are the dash, an unknown tool is not said to be none', () => {
  const noKey = row({ model: undefined, last_activity: undefined, requests: 0 }); delete noKey.tool_in_flight
  const m = rowModel(etaItem(noKey), NOW)
  assert.deepEqual([m.model, m.last, m.calls, m.cost, m.tool], [DASH, DASH, DASH, DASH, undefined])
  assert.match(m.text, /tool not known/)
  assert.doesNotMatch(m.text, /undefined|NaN|null/)
  assert.equal(rowModel(etaItem(row()), NOW).tool, null)
  assert.match(rowModel(etaItem(row()), NOW).text, /no tool in flight/)
})

test('a not_enough_history estimate becomes one group note per client, not a row', () => {
  const items = etaItems({ runs: [
    row({ run_id: ROOT, state: 'not_enough_history', n: 8, min_n: 30, activity: 'computing' }),
    row({ run_id: KID, parent_run_id: ROOT, state: 'not_enough_history', n: 8, min_n: 30 }),
    row({ run_id: KID2, parent_run_id: ROOT, state: 'not_enough_history', reason: 'past_history', n: 40 }),
  ] })
  assert.deepEqual(notes(items), ['claude_code estimates: not enough history yet (8 of 30 finished runs)'])
  assert.deepEqual(notes(etaItems({ runs: [row()] })), [])
})

test('every estimate state still makes a row with its chip estimate; inactive runs are not listed', () => {
  const states = ['estimate', 'maybe_waiting', 'waiting', 'waiting_on_subagent', 'not_enough_history', 'unavailable']
  const live = { runs: states.map((s, i) => row({ run_id: `0000000${i}-0000-0000-0000-000000000000`, state: s, activity: s === 'estimate' ? 'computing' : s, idle_s: 600, last_activity: unix(600), reason: s === 'unavailable' ? 'error' : undefined })) }
  live.runs.push(row({ run_id: 'ffffffff-0000-0000-0000-000000000000', state: 'inactive', activity: 'inactive' }))
  const items = etaItems(live)
  assert.equal(items.length, 6)
  assert.deepEqual(items.map(i => i.eta.state), states)
})

test('summary sentence keeps the Overview wording; cap text counts top runs and runs', () => {
  const live = { runs: [row({ run_id: 'a0000000-0000-0000-0000-000000000000' }), row({ run_id: 'a0000001-0000-0000-0000-000000000000', activity: 'maybe_waiting', state: 'maybe_waiting' }), row({ run_id: 'a0000002-0000-0000-0000-000000000000', activity: 'waiting', state: 'waiting' }), row({ run_id: KID, parent_run_id: 'a0000000-0000-0000-0000-000000000000' })] }
  const items = etaItems(live)
  assert.equal(summaryText(items), '4 runs active: 2 computing, 1 maybe waiting, 1 waiting')
  assert.equal(summaryText(items.slice(0, 1)), '1 run active: 1 computing')
  assert.equal(summaryText([]), '')
  const g = group(items)
  assert.equal(capText(g, items), '3 top runs, 4 runs active')
  assert.equal(capText([g[0]], items.slice(0, 1)), '1 top run, 1 run active')
})

test('only CAP top runs show until "show all"', () => {
  const runs = Array.from({ length: 8 }, (_, i) => row({ run_id: `b000000${i}-0000-0000-0000-000000000000`, last_activity: unix(i + 1) }))
  const g = group(etaItems({ runs }))
  assert.equal(CAP, 5)
  assert.equal(visibleGroups(g, false).length, 5)
  assert.equal(visibleGroups(g, true).length, 8)
})

test('client filter keeps matching runs; the unknown client is the empty token', () => {
  const items = etaItems({ runs: [row(), row({ run_id: KID, client: 'codex' }), row({ run_id: KID2, client: '' })] })
  assert.equal(filterClients(items, []).length, 3)
  assert.deepEqual(filterClients(items, ['codex']).map(i => i.id), [KID])
  assert.deepEqual(filterClients(items, ['']).map(i => i.id), [KID2])
})

test('roots from GET /api/runs/running (no capability): sessions without a chip', () => {
  const items = rootItems({ runs: [{ run_id: ROOT, client: 'claude-code', model: 'm', last_activity_at: new Date(NOW - 20000).toISOString(), tool_in_flight: 'Bash', calls: 12, cost_usd: 1.5 }, { run_id: KID, client: '', calls: 0, cost_usd: null, last_activity_at: null, tool_in_flight: null }] })
  const m = rowModel(items[0], NOW)
  assert.deepEqual([m.label, m.est, m.tool, m.last, m.calls, m.cost, m.activity], ['claude-code · run 7134db3d', null, 'Bash', '20 s ago', '12 calls', '$1.50 est.', ''])
  assert.equal(rowModel(items[1], NOW).cost, DASH)
  assert.equal(rootItems(null).length, 0)
})

test('shared mode: a parent that is not listed is visible ONLY when the server said so; undefined is not visible (no link, no id)', () => {
  const P = 'bbbbbbbb-0000-0000-0000-00000000000b'
  const g = group(etaItems({ runs: [row({ run_id: KID, parent_run_id: P })] }))   // parent_visible absent
  const h = headerModel(g[0], NOW, p => p)
  assert.equal(h.kind, 'redacted')
  assert.equal(h.href, null)
  assert.ok(!JSON.stringify(h).includes('bbbbbbbb'))
  const g2 = group(etaItems({ runs: [row({ run_id: KID, parent_run_id: P, parent_visible: false })] }))
  assert.equal(headerModel(g2[0], NOW, p => p).kind, 'redacted')
})

test('a redacted row (server sent no parent id, only an opaque token) groups by the token and is redacted', () => {
  const live = { runs: [row({ run_id: KID, parent_run_id: '', parent_visible: false, hidden_root: 'h1' }), row({ run_id: KID2, parent_run_id: '', parent_visible: false, hidden_root: 'h1' }), row({ run_id: ROOT, parent_run_id: '', parent_visible: false, hidden_root: 'h2' })] }
  const items = etaItems(live)
  assert.equal(items.every(i => i.parent === '' || i.hidden), true)
  const g = group(items)
  assert.equal(g.length, 2)
  assert.deepEqual(g.map(x => x.children.length).sort(), [1, 2])
  assert.ok(g.every(x => headerModel(x, NOW).kind === 'redacted'))
  assert.equal(labelOf(items[0]), 'sub-agent', 'a redacted row is still a sub-agent, not a session')
})

test('grandchildren group under the server-resolved root, with depth for the indent; a missing middle parent still groups by the root', () => {
  const MID = '5555aaaa-0000-0000-0000-000000000005'
  const items = etaItems({ runs: [
    row({ run_id: ROOT }),
    row({ run_id: KID, parent_run_id: ROOT, root_run_id: ROOT, parent_visible: true }),
    row({ run_id: KID2, parent_run_id: KID, root_run_id: ROOT, parent_visible: true }),
    row({ run_id: 'cccccccc-0000-0000-0000-00000000000c', parent_run_id: MID, root_run_id: ROOT, parent_visible: true }),   // middle parent not listed
  ] })
  const g = group(items)
  assert.equal(g.length, 1)
  assert.equal(g[0].children.length, 3)
  const d = Object.fromEntries(g[0].children.map(c => [c.id.slice(0, 4), c.depth]))
  assert.deepEqual(d, { '3f2a': 1, '9c1d': 2, cccc: 2 })
})

test('a root not listed but known: a linked reference header', () => {
  const g = group(etaItems({ runs: [row({ run_id: KID2, parent_run_id: KID, root_run_id: ROOT, parent_visible: true })] }))
  assert.equal(g[0].root.id, ROOT)
  assert.equal(headerModel(g[0], NOW, p => p).kind, 'reference')
})

test('the filtered count is what a client filter leaves', () => {
  const items = etaItems({ runs: [row(), row({ run_id: KID, client: 'codex' })] })
  assert.equal(filterClients(items, ['codex']).length, 1)
})

test('running-now-v3: the row and the subtitle say idle for a finished-turn run, not waiting', async () => {
  const { summaryText, rowModel, etaItem } = await import('./runningGroups.js')
  const NOWV = Date.parse('2026-11-08T12:00:00Z'), s = NOWV / 1000
  const idle = etaItem({ run_id: 'b0000000-0000-0000-0000-000000000000', parent_run_id: 'a0000000-0000-0000-0000-000000000000', state: 'waiting', activity: 'waiting', tool_in_flight: null, last_activity: s - 22 * 60, started_at: s - 3600 })
  const busy = etaItem({ run_id: 'c0000000-0000-0000-0000-000000000000', state: 'estimate', activity: 'computing', tool_in_flight: null, last_activity: s - 5, started_at: s - 60 })
  const m = rowModel(idle, NOWV)
  assert.equal(m.activity, 'idle')
  assert.match(m.text, / · idle · /)
  assert.equal(summaryText([idle, busy], NOWV), '2 runs active: 1 computing, 1 idle')
})
