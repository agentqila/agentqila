import { test } from 'node:test'
import assert from 'node:assert/strict'
import { fallbackRunTitle, runTitle, originBadge, promptMark, activeInfo, filterRuns, activeFirst, loadOrder, saveOrder, cleanOrder, orderTurns, overviewRowsOrdered, overviewRows, turnsNewestFirst, newestFirst, agentsNewestFirst, serverSortFor, serverRanks, fmtUsd, fmtTokens, fmtSaved, fmtCompressed, fmtCompressedApprox, fmtPct, fmtDuration, sortRuns, groupRequests, runTabUrl, legacyTarget, notesFor, isUuid, RUN_TABS, RUN_TAB_GROUPS, RUN_TAB_VIEWS, RUN_TAB_ALIASES, resolveRunTab, viewKey, loadTabView, saveTabView, fetchJson, cleanTurn, cleanUuid, timelineKind, fmtRel, barPct, withHandoffs, initialOpenTurns, spanRedirectUrl, classicUrl, childKind, childLabel, childCounts, fmtMs, pctOf, toolLatencyRows, fmtErrorRate, failureNotice, FAILURE_NOT_RECORDED, FAILURE_PARTIAL, fmtReasons, agentStatusStyle, turnHealthBars, fmtToolErrors, turnLabel, turnTick, wrongTurnsNote, AGENT_DOTS, agentDotStyle, agentMapTree, AGENT_MAP_PAGE, AGENT_SORTS, AGENT_FILTERS, severityStyle, fmtSaving, advisorEvidenceUrl, fmtPerOccurrence, advisorSummary, postJson, advisorActionBody, fmtApplied, fmtBeforeAfter, fmtFixLine, fmtAppliedBeforeAfter, sendJson, fmtGuardValue, fmtGuardTile, fmtRestart, fmtCheckpoint, guardLimitRows, guardToast, toastsFor, guardToastLimiter, staleNote, guardStripActions, guardTileState, guardActionConfirm, SUBAGENT_BLOCK_NOTE, fmtCost, scopeLabel, fmtModelsUsed, showingOf } from './runsShared.js'

const U = '7d1e2f3a-4b5c-4d6e-8f70-819a2b3c4d5e'
const C = '0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d'

test('formatting', () => {
  assert.equal(fmtUsd(0), '$0.00')
  assert.equal(fmtUsd(0.004), '<$0.01')
  assert.equal(fmtUsd(12.3), '$12.30')
  assert.equal(fmtUsd('x'), '$0.00')
  assert.equal(fmtTokens(950), '950')
  assert.equal(fmtTokens(12345), '12.3k')
  assert.equal(fmtTokens(2500000), '2.50M')
  assert.equal(fmtDuration(42), '42s')
  assert.equal(fmtDuration(125), '2m 5s')
  assert.equal(fmtDuration(3725), '1h 2m')
  assert.equal(fmtDuration(-3), '0s')
  assert.equal(fmtDuration(59.6), '1m 0s')
  assert.equal(fmtDuration(3599.7), '1h 0m')
})

test('sortRuns sorts by key and keeps ties stable', () => {
  const runs = [
    { run_id: 'a', total_cost_usd: 1, started_at: '2026-10-10T10:00:00Z' },
    { run_id: 'b', total_cost_usd: 3, started_at: '2026-10-09T10:00:00Z' },
    { run_id: 'c', total_cost_usd: 1, started_at: '2026-10-11T10:00:00Z' },
  ]
  assert.deepEqual(sortRuns(runs, 'cost', 'desc').map((r) => r.run_id), ['b', 'a', 'c'])
  assert.deepEqual(sortRuns(runs, 'started_at', 'asc').map((r) => r.run_id), ['b', 'a', 'c'])
  assert.deepEqual(sortRuns(runs, 'nonsense').map((r) => r.run_id), ['c', 'a', 'b'])
  assert.deepEqual(sortRuns(null, 'cost'), [])
})

test('groupRequests groups by turn then agent, root first', () => {
  const reqs = [
    { request_id: '1', run_id: U, turn_seq: 1 }, { request_id: '2', run_id: C, turn_seq: 1 },
    { request_id: '3', run_id: U, turn_seq: 1 }, { request_id: '4', run_id: U, turn_seq: 2 },
    { request_id: '5', run_id: 'ffffffff-0000-4000-8000-000000000000', turn_seq: 0 },
  ]
  const g = groupRequests(reqs, [{ run_id: U, label: 'main' }, { run_id: C, label: 'worker' }])
  assert.deepEqual(g.map((t) => t.turn), [2, 1, 0])  // latest turn first
  assert.deepEqual(g[1].agents.map((a) => [a.label, a.requests.length]), [['main', 2], ['worker', 1]])
  assert.equal(g[2].agents[0].label, 'ffffffff')
})

test('runTabUrl, isUuid and tabs', () => {
  assert.equal(runTabUrl(U, 'trace', { request: 'r', agent: '', turn: 2 }), `/runs/${U}?tab=trace&request=r&turn=2`)
  assert.equal(runTabUrl(U), `/runs/${U}?tab=overview`)
  assert.ok(isUuid(U) && !isUuid('x') && !isUuid(`{${U}}`))
  assert.deepEqual(RUN_TABS.map((t) => t.id), ['overview', 'turns', 'quality', 'incidents', 'warnings', 'cost', 'trace', 'agents', 'lineage', 'context', 'heatmap', 'health', 'advisor'])
  assert.deepEqual(RUN_TAB_GROUPS.map((g) => g.label), ['Run', 'Lenses', 'How it ran', 'What it carried', 'Next'])
  assert.deepEqual(RUN_TABS.filter((t) => t.group === 'lenses').map((t) => t.label), ['Quality', 'Incidents', 'Safety', 'Cost and savings'])
  assert.equal(RUN_TABS.find((t) => t.id === 'warnings').label, 'Safety', 'the old ?tab=warnings value is the Safety tab')
})

test('the merged run tabs: names, views, and every old ?tab= value resolves to a valid tab and view', () => {
  assert.deepEqual(RUN_TAB_GROUPS.map((g) => g.tabs.map(([id]) => id)), [['overview', 'turns'], ['quality', 'incidents', 'warnings', 'cost'], ['trace', 'agents', 'lineage'], ['context', 'heatmap', 'health'], ['advisor']])
  assert.deepEqual(['turns', 'trace', 'agents'].map((t) => RUN_TABS.find((x) => x.id === t).label), ['Turns', 'Trace', 'Agents'])
  assert.deepEqual(RUN_TAB_VIEWS.turns.views.map((v) => v[1]), ['Events', 'Table'])
  assert.deepEqual(RUN_TAB_VIEWS.trace.views.map((v) => v[1]), ['Requests', 'Spans'])
  assert.deepEqual(RUN_TAB_VIEWS.agents.views.map((v) => v[1]), ['List', 'Graph'])
  const OLD = ['overview', 'timeline', 'turns', 'quality', 'incidents', 'warnings', 'cost', 'trace', 'spans', 'agents', 'topology', 'lineage', 'context', 'heatmap', 'health', 'advisor']
  for (const old of OLD) {
    const r = resolveRunTab(old, null)
    assert.ok(RUN_TABS.some((t) => t.id === r.tab), old + ' opens a tab that exists')
    if (RUN_TAB_VIEWS[r.tab]) assert.ok(RUN_TAB_VIEWS[r.tab].views.some(([v]) => v === r.view), old + ' opens a view that exists')
    else assert.equal(r.view, '')
  }
  const at = (t, v) => resolveRunTab(t, v)
  assert.deepEqual(at('timeline'), { tab: 'turns', view: 'events' })
  assert.deepEqual(at('turns'), { tab: 'turns', view: 'table' }, 'the old Turns link is the table')
  assert.deepEqual(at('turns', 'events'), { tab: 'turns', view: 'events' })
  assert.deepEqual(at('trace'), { tab: 'trace', view: 'requests' })
  assert.deepEqual(at('spans'), { tab: 'trace', view: 'spans' })
  assert.deepEqual(at('trace', 'spans'), { tab: 'trace', view: 'spans' })
  assert.deepEqual(at('trace', 'graph'), { tab: 'trace', view: 'requests' }, 'an older ?view=graph is the inner pane, not a view of the tab')
  assert.deepEqual(at('agents'), { tab: 'agents', view: 'list' })
  assert.deepEqual(at('topology'), { tab: 'agents', view: 'graph' })
  assert.deepEqual(at('agents', 'graph'), { tab: 'agents', view: 'graph' })
  assert.deepEqual(at('nope'), { tab: 'overview', view: '' })
  assert.deepEqual(at(null), { tab: 'overview', view: '' })
  assert.deepEqual(Object.keys(RUN_TAB_ALIASES).sort(), ['spans', 'timeline', 'topology'])
  assert.deepEqual(['timeline', 'turns', 'spans', 'trace', 'topology', 'agents'].map((t) => viewKey(resolveRunTab(t).tab, resolveRunTab(t).view)), ['timeline', 'turns', 'spans', 'trace', 'topology', 'agents'])
})

test('links to the old tabs are written as the merged tab plus a view; the old ids still resolve', () => {
  assert.equal(runTabUrl(U, 'timeline', { turn: 2 }), `/runs/${U}?tab=turns&turn=2&view=events`)
  assert.equal(runTabUrl(U, 'turns'), `/runs/${U}?tab=turns&view=table`)
  assert.equal(runTabUrl(U, 'spans'), `/runs/${U}?tab=trace&view=spans`)
  assert.equal(runTabUrl(U, 'topology'), `/runs/${U}?tab=agents&view=graph`)
  assert.equal(runTabUrl(U, 'agents'), `/runs/${U}?tab=agents`)
  assert.equal(runTabUrl(U, 'turns', { view: 'events' }), `/runs/${U}?tab=turns&view=events`)
  for (const t of ['timeline', 'turns', 'spans', 'trace', 'topology', 'agents', 'overview']) {
    const q = new URL(runTabUrl(U, t), 'http://x').searchParams
    const r = resolveRunTab(q.get('tab'), q.get('view'))
    assert.deepEqual(r, resolveRunTab(t), t + ' keeps its meaning through the link builder')
  }
})

test('the remembered view of a merged tab survives missing or blocked storage', () => {
  const mem = new Map()
  const st = { getItem: (k) => (mem.has(k) ? mem.get(k) : null), setItem: (k, v) => mem.set(k, v) }
  assert.equal(loadTabView('turns', st), 'events')
  saveTabView('turns', 'table', st)
  assert.equal(loadTabView('turns', st), 'table')
  assert.equal(loadTabView('trace', st), 'requests', 'each tab remembers its own view')
  mem.set('cc.runtab.view.trace', 'junk')
  assert.equal(loadTabView('trace', st), 'requests')
  const boom = { getItem: () => { throw new Error('blocked') }, setItem: () => { throw new Error('blocked') } }
  assert.equal(loadTabView('agents', boom), 'list')
  assert.doesNotThrow(() => saveTabView('agents', 'graph', boom))
  assert.equal(loadTabView('overview', st), '')
})

test('legacyTarget maps old pages', () => {
  assert.deepEqual(legacyTarget('/agent-run', `?span=${U}`), { kind: 'span', id: U, tab: 'timeline' })
  assert.deepEqual(legacyTarget('/agent-run', '?span=bad'), { kind: 'to', to: '/runs' })
  assert.deepEqual(legacyTarget('/trace', `?request=${U}`), { kind: 'request', id: U })
  assert.deepEqual(legacyTarget('/trace', ''), { kind: 'to', to: '/' })
  assert.deepEqual(legacyTarget('/handoffs', ''), { kind: 'to', to: '/runs' })
  assert.deepEqual(legacyTarget('/context-analytics', '?x=1'), { kind: 'to', to: '/runs' })
  assert.equal(legacyTarget('/settings', ''), null)
})

test('notesFor splits incoming and outgoing', () => {
  const notes = [{ reader_request_id: 'a', writer_request_id: 'b' }, { reader_request_id: 'b', writer_request_id: 'c' }]
  const n = notesFor('b', notes)
  assert.equal(n.incoming.length, 1)
  assert.equal(n.outgoing.length, 1)
  assert.deepEqual(notesFor('z', undefined), { incoming: [], outgoing: [] })
})

test('serverSortFor maps UI keys to API sorts', () => {
  assert.equal(serverSortFor('cost'), 'cost')
  assert.equal(serverSortFor('cache_misses'), 'misses')
  assert.equal(serverSortFor('duration'), 'duration')
  assert.equal(serverSortFor('started_at'), 'started')
  assert.equal(serverSortFor('activity'), 'recent')
  assert.equal(serverSortFor('turns'), 'recent')
  assert.ok(serverRanks('cost', 'desc') && !serverRanks('cost', 'asc') && !serverRanks('turns', 'desc'))
})

test('fetchJson returns JSON bodies and turns HTTP/JSON failures into fixed errors', async () => {
  const res = (status, body, bad = false) => async () => ({
    ok: status >= 200 && status < 300, status,
    json: async () => { if (bad) throw new SyntaxError('Unexpected token <'); return body },
  })
  assert.deepEqual(await fetchJson('/x', res(200, { a: 1 })), { a: 1 })
  await assert.rejects(fetchJson('/x', res(401, { error: 'unauthorized' })), /Not authorized/)
  await assert.rejects(fetchJson('/x', res(400, { error: 'invalid run id' })), /^Error: invalid run id$/)
  await assert.rejects(fetchJson('/x', res(404, { error: 'run not found' })), /run not found/)
  await assert.rejects(fetchJson('/x', res(503, { error: 'No database' })), /No database/)
  await assert.rejects(fetchJson('/x', res(502, null, true)), /The server had a problem \(HTTP 502\)/)
  await assert.rejects(fetchJson('/x', res(200, null, true)), /That did not work/)
  await assert.rejects(fetchJson('/x', res(422, { detail: [{ msg: 'bad' }] })), /not valid/)
  await assert.rejects(fetchJson('/x', res(503, { error: 'temporarily_unavailable' })), (e) => /could not answer just now/.test(e.message) && e.code === 'temporarily_unavailable' && e.status === 503)
  await assert.rejects(fetchJson('/x', res(200, { error: 'x' })), /^Error: x$/)
})

test('cleanTurn keeps only non-negative integers', () => {
  assert.equal(cleanTurn('3'), '3')
  assert.equal(cleanTurn('007'), '7')
  assert.equal(cleanTurn('0'), '0')
  assert.equal(cleanTurn(''), '')
  assert.equal(cleanTurn('-1'), '')
  assert.equal(cleanTurn('1.5'), '')
  assert.equal(cleanTurn('abc'), '')
  assert.equal(cleanTurn('99999999'), '')
  assert.equal(cleanTurn('1000000'), '1000000')
  assert.equal(cleanTurn('1000001'), '')
  assert.equal(cleanTurn('9999999'), '')
  assert.equal(cleanTurn(null), '')
})

test('cleanUuid lower-cases uuids and rejects anything else', () => {
  assert.equal(cleanUuid(U.toUpperCase()), U)
  assert.equal(cleanUuid(U), U)
  assert.equal(cleanUuid('not-a-uuid'), '')
  assert.equal(cleanUuid(''), '')
  assert.equal(cleanUuid(null), '')
})

test('timelineKind maps events to their visual kind', () => {
  assert.equal(timelineKind({ kind: 'tool', status: 'ok' }), 'tool_ok')
  assert.equal(timelineKind({ kind: 'tool', status: 'error' }), 'tool_error')
  assert.equal(timelineKind({ kind: 'tool', status: 'open' }), 'tool_open')
  assert.equal(timelineKind({ kind: 'agent', status: 'ok' }), 'agent')
  assert.equal(timelineKind({ kind: 'agent', status: 'error' }), 'tool_error')
  assert.equal(timelineKind({ kind: 'subagent' }), 'agent')
  assert.equal(timelineKind({ kind: 'request' }), 'request')
  assert.equal(timelineKind({ kind: 'handoff' }), 'handoff')
  assert.equal(timelineKind({ kind: 'tool', status: 'unknown' }), 'tool_unknown')
  assert.equal(timelineKind({ kind: 'tool' }), 'tool_unknown')
  assert.equal(timelineKind(null), 'tool_unknown')
})

test('fmtRel and barPct', () => {
  assert.equal(fmtRel(0), '+0.0s')
  assert.equal(fmtRel(12345), '+12.3s')
  assert.equal(fmtRel(125000), '+2m 05s')
  assert.equal(fmtRel(-5), '+0.0s')
  assert.equal(fmtRel('x'), '')
  assert.equal(barPct(50, 100), 50)
  assert.equal(barPct(0.1, 1000), 2)
  assert.equal(barPct(null, 100), 0)
  assert.equal(barPct(500, 0), 0)
  assert.equal(barPct(200, 100), 100)
})

test('withHandoffs puts each handoff note right after the request that read it', () => {
  const ev = [{ kind: 'request', request_id: 'a', time: 't1' }, { kind: 'tool', span_id: 's' }, { kind: 'request', request_id: 'b', time: 't2' }]
  const notes = [{ reader_request_id: 'b', writer_request_id: 'w', file: 'f.md', text: 'read f.md' }, { reader_request_id: 'zz' }]
  const out = withHandoffs(ev, notes)
  assert.deepEqual(out.map((e) => e.kind), ['request', 'tool', 'request', 'handoff'])
  assert.equal(out[3].note.text, 'read f.md')
  assert.equal(out[3].time, 't2')
  assert.deepEqual(withHandoffs(undefined, notes), [])
  assert.equal(withHandoffs(ev, null).length, 3)
})

test('initialOpenTurns: deep-linked turn, all when small, else the last', () => {
  const turns = [{ turn_seq: 1, events: [1, 2] }, { turn_seq: 2, events: [3] }]
  assert.deepEqual([...initialOpenTurns(turns, '2')], [2])
  assert.deepEqual([...initialOpenTurns(turns, '')].sort(), [1, 2])
  const big = [{ turn_seq: 1, events: new Array(400) }, { turn_seq: 3, events: [1] }]
  assert.deepEqual([...initialOpenTurns(big, '')], [3])
  assert.deepEqual([...initialOpenTurns([], '')], [])
  assert.deepEqual([...initialOpenTurns(turns, '9')].sort(), [1, 2])
})

test('spanRedirectUrl adds the span turn when known; classicUrl', () => {
  assert.equal(spanRedirectUrl({ run_id: U, turn_seq: 4 }), `/runs/${U}?tab=turns&turn=4&view=events`)
  assert.equal(spanRedirectUrl({ run_id: U, turn_seq: null }), `/runs/${U}?tab=turns&view=events`)
  assert.equal(spanRedirectUrl({ run_id: U, turn_seq: 0 }), `/runs/${U}?tab=turns&turn=0&view=events`)
  assert.equal(spanRedirectUrl({ run_id: U, turn_seq: 'x' }), `/runs/${U}?tab=turns&view=events`)
  assert.equal(spanRedirectUrl({ run_id: 'bad' }), '/runs')
  assert.equal(spanRedirectUrl(null), '/runs')
  assert.equal(classicUrl(U.toUpperCase()), `/classic/agent-run?span=${U}`)
  assert.equal(classicUrl(null), '/classic/agent-run')
  assert.equal(classicUrl('x"><script>'), '/classic/agent-run')
})

test('compression formatting: request rows, tiles and percent', () => {
  assert.equal(fmtSaved(1234), '−1.2k tok')
  assert.equal(fmtSaved(42), '−42 tok')
  assert.equal(fmtSaved(0), '')
  assert.equal(fmtSaved(-5), '')
  assert.equal(fmtSaved(undefined), '')
  assert.equal(fmtCompressed(0), '0')
  assert.equal(fmtCompressed(null), '0')
  assert.equal(fmtCompressed(2500000), '2.50M')
  assert.equal(fmtCompressed(-3), '0')
  assert.equal(fmtPct(12.345), '12.3%')
  assert.equal(fmtPct(0), '0%')
  assert.equal(fmtPct('x'), '0%')
})

test('compression sorts by run family tokens saved, ranked server-side', () => {
  const runs = [{ run_id: 'a', total_compression_tokens_saved: 5 }, { run_id: 'b', total_compression_tokens_saved: 50 }, { run_id: 'c' }]
  assert.deepEqual(sortRuns(runs, 'compression').map((r) => r.run_id), ['b', 'a', 'c'])
  assert.equal(serverSortFor('compression'), 'compression')
  assert.ok(serverRanks('compression', 'desc') && !serverRanks('compression', 'asc'))
})

test('approximate compression totals are marked', () => {
  assert.equal(fmtCompressedApprox(12345, 3), '≈ 12.3k')
  assert.equal(fmtCompressedApprox(12345, 0), '12.3k')
  assert.equal(fmtCompressedApprox(0, undefined), '0')
})

test('child runs: subagents (tool_use_id) vs side calls', () => {
  assert.equal(childKind({ tool_use_id: 'toolu_A' }), 'subagent')
  assert.equal(childKind({ tool_use_id: '' }), 'side call')
  assert.equal(childKind({}), 'side call')
  assert.equal(childLabel({ title: 'Investigate', tool_use_id: 'toolu_A', run_id: C }), 'Investigate')
  assert.equal(childLabel({ agent_name: 'Review report', title: 'You are a reviewer...', tool_use_id: 'toolu_A', run_id: C }), 'Review report')
  assert.equal(childLabel({ title: '', tool_use_id: 'toolu_A', run_id: C }), 'toolu_A')
  assert.equal(childLabel({ title: 'Summarise', tool_use_id: '', run_id: C }), 'side call · Summarise')
  assert.equal(childLabel({ title: '', tool_use_id: '', run_id: C }), 'side call · 0a1b2c3d')
  assert.equal(childCounts({ subagents: 2, side_calls: 1 }), '2 subagent(s) · 1 side call(s)')
  assert.equal(childCounts({ subagents: 1 }), '1 subagent(s)')
})

test('health formatting', () => {
  assert.equal(fmtMs(null), '-')
  assert.equal(fmtMs('x'), '-')
  assert.equal(fmtMs(850.4), '850ms')
  assert.equal(fmtMs(1250), '1.3s')
  assert.equal(fmtMs(125000), '2m 05s')
  assert.equal(pctOf(0, 10), 0)
  assert.equal(pctOf(5, 0), 0)
  assert.equal(pctOf(5, 10), 50)
  assert.equal(pctOf(0.001, 10), 1)
  assert.equal(pctOf(20, 10), 100)
})

test('toolLatencyRows sorts by p95 and scales to the slowest', () => {
  const rows = toolLatencyRows([
    { name: 'Read', p50_ms: 10, p95_ms: 20 }, { name: 'Bash', p50_ms: 100, p95_ms: 400 },
    { name: 'Grep', p50_ms: null, p95_ms: null }, null, { name: '' },
  ])
  assert.deepEqual(rows.map((r) => r.name), ['Bash', 'Read', 'Grep'])
  assert.equal(rows[0].p95Pct, 100)
  assert.equal(rows[0].p50Pct, 25)
  assert.equal(rows[1].p95Pct, 5)
  assert.equal(rows[2].p50Pct, 0)
  assert.deepEqual(toolLatencyRows(null), [])
})

test('error rate, failure notice, reasons and status', () => {
  assert.equal(fmtErrorRate({ error_tracked: true, error_rate: 0.125 }), '12.5%')
  assert.equal(fmtErrorRate({ error_tracked: true, error_rate: 0 }), '0.0%')
  assert.equal(fmtErrorRate({ error_tracked: false, error_rate: null }), 'not recorded')
  assert.equal(fmtErrorRate({ error_tracked: true, error_rate: 0.0001 }), '<0.1%')
  assert.equal(failureNotice('tracked'), '')
  assert.equal(failureNotice('partial'), FAILURE_PARTIAL)
  assert.equal(failureNotice('not_recorded'), FAILURE_NOT_RECORDED)
  assert.equal(failureNotice(undefined), FAILURE_NOT_RECORDED)
  assert.equal(fmtReasons(['tool_error', 'cache_miss', 'odd']), 'tool error, cache miss, odd')
  assert.equal(fmtReasons(null), '')
  assert.equal(agentStatusStyle('ok').icon, '✓')
  assert.equal(agentStatusStyle('failed').label, 'failed')
  assert.equal(agentStatusStyle('weird').label, 'unknown')
})

test('turnHealthBars scales to the longest turn', () => {
  const bars = turnHealthBars([{ turn_seq: 1, duration_s: 30, wrong: true }, { turn_seq: 2, duration_s: 60 }])
  assert.deepEqual(bars.map((b) => [b.heightPct, b.wrong]), [[50, true], [100, false]])
  assert.deepEqual(turnHealthBars(undefined), [])
})

test('tool errors are never a bare 0 when not recorded', () => {
  assert.equal(fmtToolErrors(0, 0, 0), '–')
  assert.equal(fmtToolErrors(0, 0, 5), 'not recorded')
  assert.equal(fmtToolErrors(1, 2, 5), '1 (2/5 tracked)')
  assert.equal(fmtToolErrors(0, 5, 5), '0')
  assert.equal(turnLabel(0), 'before first turn')
  assert.equal(turnLabel(3), 'Turn 3')
  assert.equal(turnTick(0), 'pre')
  assert.equal(turnTick(12), '12')
  assert.equal(wrongTurnsNote('tracked'), '')
  assert.equal(wrongTurnsNote('partial'), 'tool errors partly recorded')
  assert.equal(wrongTurnsNote('not_recorded'), 'tool errors not recorded')
})


/* ── Agent map ── */
const ag = (id, o = {}) => ({ run_id: id, name: id, kind: 'subagent', parent_id: 'root', depth: 1, children: [],
  started_at: '2026-10-11T10:00:00+00:00', duration_s: 10, cost_usd: 0.1, tool_errors: 0, blocked: 0, dot: 'done',
  status: 'ok', running: false, ...o })

function mapFixture() {
  return [
    ag('root', { kind: 'main', parent_id: null, depth: 0, children: ['a', 'b', 's'], name: 'main' }),
    ag('a', { name: 'Review report', cost_usd: 0.5, started_at: '2026-10-11T10:00:05+00:00', dot: 'warn' }),
    ag('b', { name: 'audit', cost_usd: 0.2, duration_s: 99, started_at: '2026-10-11T10:00:01+00:00', children: ['c'] }),
    ag('c', { name: 'Nested fix', parent_id: 'b', depth: 2, dot: 'failed', status: 'failed', tool_errors: 3 }),
    ag('s', { name: 'quota', kind: 'side', started_at: '2026-10-11T10:00:00+00:00', dot: 'running', running: true }),
  ]
}

test('agentDotStyle pairs every dot with an icon and a label', () => {
  for (const k of AGENT_DOTS) {
    const st = agentDotStyle(k)
    assert.ok(st.color && st.icon && st.label, k)
  }
  assert.equal(agentDotStyle('running').label, 'running')
  assert.equal(agentDotStyle('failed').label, 'failed')
  assert.equal(agentDotStyle('nope').label, agentDotStyle('done').label)
})

test('agentMapTree nests children and sorts siblings', () => {
  const t = agentMapTree(mapFixture(), { sort: 'started_at' })
  assert.equal(t.root.run_id, 'root')
  assert.deepEqual(t.branches.map((n) => n.agent.run_id), ['a', 'b', 's'])  // newest start first
  assert.deepEqual(t.branches[1].children.map((n) => n.agent.run_id), ['c'])
  assert.equal(t.total, 4)
  assert.equal(t.shown, 4)
  assert.deepEqual(agentMapTree(mapFixture(), { sort: 'cost' }).branches.map((n) => n.agent.run_id), ['a', 'b', 's'])
  assert.deepEqual(agentMapTree(mapFixture(), { sort: 'duration' }).branches[0].agent.run_id, 'b')
  assert.deepEqual(agentMapTree(mapFixture(), { sort: 'name' }).branches.map((n) => n.agent.run_id), ['b', 's', 'a'])
  // failures: failed first (a subtree counts its descendants), then by tool errors
  assert.equal(agentMapTree(mapFixture(), { sort: 'failures' }).branches[0].agent.run_id, 'b')
  for (const k of AGENT_SORTS.map((s) => s.id)) assert.ok(agentMapTree(mapFixture(), { sort: k }).root)
})

test('agentMapTree filters keep the ancestors of a match', () => {
  const failed = agentMapTree(mapFixture(), { filter: 'failed' })
  assert.deepEqual(failed.branches.map((n) => n.agent.run_id), ['b'])
  assert.equal(failed.branches[0].match, false)
  assert.equal(failed.branches[0].children[0].match, true)
  assert.equal(failed.shown, 2)
  assert.deepEqual(agentMapTree(mapFixture(), { filter: 'running' }).branches.map((n) => n.agent.run_id), ['s'])
  assert.deepEqual(agentMapTree(mapFixture(), { filter: 'subagents', sort: 'name' }).branches.map((n) => n.agent.run_id), ['b', 'a'])
  assert.deepEqual(agentMapTree(mapFixture(), { query: 'REVIEW' }).branches.map((n) => n.agent.run_id), ['a'])
  assert.equal(agentMapTree(mapFixture(), { query: 'zzz' }).branches.length, 0)
  for (const f of AGENT_FILTERS.map((x) => x.id)) assert.ok(agentMapTree(mapFixture(), { filter: f }))
})

test('agentMapTree pages the top-level branches', () => {
  const many = [ag('root', { kind: 'main', parent_id: null, depth: 0, name: 'main' })]
  for (let i = 0; i < 150; i++) many.push(ag(`k${String(i).padStart(3, '0')}`))
  const t = agentMapTree(many, { sort: 'name' })
  assert.equal(t.branches.length, AGENT_MAP_PAGE)
  assert.equal(t.hidden, 150 - AGENT_MAP_PAGE)
  const all = agentMapTree(many, { sort: 'name', limit: 1000 })
  assert.equal(all.branches.length, 150)
  assert.equal(all.hidden, 0)
  assert.equal(agentMapTree([], {}).root, null)
  assert.equal(agentMapTree(null, {}).branches.length, 0)
})

test('agentMapTree survives children the payload lists without agents and orphan agents', () => {
  const list = [ag('root', { kind: 'main', parent_id: null, depth: 0, children: ['a', 'ghost'] }), ag('a'),
    ag('orphan', { parent_id: 'missing' })]
  const t = agentMapTree(list, { sort: 'name' })
  assert.deepEqual(t.branches.map((n) => n.agent.run_id).sort(), ['a', 'orphan'])
})

test('advisor: saving text, severity and evidence links', () => {
  assert.equal(fmtSaving({ usd_saved_est: 12.3, if_estimate: false }), '≈$12.30')
  assert.equal(fmtSaving({ usd_saved_est: 0.5, if_estimate: true }), 'if ≈$0.50')
  assert.equal(fmtSaving({ usd_saved_est: null, time_lost_s: 125 }), '2m 5s lost')
  assert.equal(fmtSaving({}), '')
  assert.equal(severityStyle('high').label, 'High')
  assert.equal(severityStyle('nope').label, 'Low')
  assert.equal(advisorEvidenceUrl({ kind: 'request', request_id: C, turn_seq: 2 }, U), `/runs/${U}?tab=trace&request=${C}`)
  assert.equal(advisorEvidenceUrl({ kind: 'turn', turn_seq: 3 }, U.toUpperCase()), `/runs/${U}?tab=turns&turn=3&view=events`)
  assert.equal(advisorEvidenceUrl({ kind: 'span', turn_seq: null, span_id: C }, U), `/runs/${U}?tab=turns&view=events`)
  assert.equal(advisorEvidenceUrl({ kind: 'run', run_id: C.toUpperCase() }, U), `/runs/${C}?tab=overview`)
  assert.equal(advisorEvidenceUrl({ kind: 'request', request_id: 'x' }, U), null)
  assert.equal(advisorEvidenceUrl({ kind: 'turn', turn_seq: 1 }, 'bad'), null)
  assert.equal(advisorEvidenceUrl({ kind: 'other' }, U), null)
})

test('advisor: turn evidence opens its own run, per-occurrence and summary text', () => {
  assert.equal(advisorEvidenceUrl({ kind: 'turn', run_id: C.toUpperCase(), turn_seq: 4 }, U), `/runs/${C}?tab=turns&turn=4&view=events`)
  assert.equal(advisorEvidenceUrl({ kind: 'span', run_id: 'bad', turn_seq: 4 }, U), `/runs/${U}?tab=turns&turn=4&view=events`)
  assert.equal(fmtPerOccurrence({ usd_per_occurrence: 0.12 }), '≈$0.12 each')
  assert.equal(fmtPerOccurrence({ usd_per_occurrence: 0.12, if_estimate: true }), '≈$0.12 each if')
  assert.equal(fmtPerOccurrence({ usd_per_occurrence: null }), '')
  assert.equal(advisorSummary([], { usd_saved_est: 0, time_lost_s: 0 }), '0 findings')
  const fs = [{ usd_saved_est: 0.7 }, { usd_saved_est: 0.5, if_estimate: true }, { usd_saved_est: null, time_lost_s: 180 }]
  assert.equal(advisorSummary(fs, { usd_saved_est: 1.2, time_lost_s: 180 }),
    '3 findings · ≈$1.20 estimated savings (of which ≈$0.50 if cheaper models suffice) · 3m 0s lost')
  assert.equal(advisorSummary([fs[0]], { usd_saved_est: 0.7, time_lost_s: 0 }), '1 finding · ≈$0.70 estimated savings')
  assert.equal(advisorSummary([fs[2]], { usd_saved_est: 0, time_lost_s: 180 }), '1 finding · 3m 0s lost')
})

test('advisor actions: request body, POST helper, applied label', async () => {
  assert.deepEqual(JSON.parse(advisorActionBody({ key: 'cache_loss:cache expired' }, U, true)),
    { finding_key: 'cache_loss:cache expired', applied: true, run_id: U })
  assert.deepEqual(JSON.parse(advisorActionBody({ key: 'k:x' }, 'bad', false)), { finding_key: 'k:x', applied: false })
  let seen = null
  const ok = async (path, opts) => { seen = { path, opts }; return { ok: true, status: 200, json: async () => ({ ok: true }) } }
  assert.deepEqual(await postJson('/api/advisor/actions', { a: 1 }, ok), { ok: true })
  assert.equal(seen.opts.method, 'POST')
  assert.equal(seen.opts.headers['Content-Type'], 'application/json')
  assert.equal(seen.opts.body, '{"a":1}')
  const ro = async () => ({ ok: false, status: 403, json: async () => ({ error: 'dashboard is read-only' }) })
  await assert.rejects(postJson('/api/advisor/actions', {}, ro), /dashboard is read-only/)
  assert.ok(fmtApplied({ applied_at: '2026-10-12T10:00:00+00:00' }).startsWith('Applied '))
  assert.equal(fmtApplied(null), '')
})

test('top fixes: line and before/after text', () => {
  assert.equal(fmtFixLine({ title: 'Explore on Opus', occurrences: 23, runs_total: 4, usd_saved_est: 41, if_estimate: true }),
    'Explore on Opus — 23 in 4 sessions — if ≈$41.00')
  assert.equal(fmtFixLine({ title: 'X', occurrences: 1, runs_total: 1, usd_saved_est: 2 }), 'X — 1 in 1 session — ≈$2.00')
  assert.equal(fmtBeforeAfter({ unit: 'usd', before_per_week: 7, after_per_week: 2.33 }),
    'before ≈$7.00/wk → after ≈$2.33/wk (before/after, not controlled)')
  assert.equal(fmtBeforeAfter({ unit: 'usd', before_per_week: null, after_per_week: 2.33 }),
    'after ≈$2.33/wk (no data before it was applied; before/after, not controlled)')
  assert.equal(fmtBeforeAfter({ unit: 'seconds', before_per_week: 720, after_per_week: 60 }),
    'before 12m 0s/wk → after 1m 0s/wk (before/after, not controlled)')
  assert.equal(fmtBeforeAfter(null), '')
  assert.equal(fmtBeforeAfter({ unit: 'usd', before_per_week: 7, after_per_week: null }),
    'before ≈$7.00/wk → after: less than a day since it was applied (before/after, not controlled)')
  assert.equal(fmtBeforeAfter({ unit: 'seconds', before_per_week: null, after_per_week: null }),
    'no data to compare yet (before/after, not controlled)')
})

test('top fixes: before/after is not applicable for per-session rules', () => {
  const ba = { unit: 'usd', before_per_week: null, after_per_week: null }
  assert.equal(fmtAppliedBeforeAfter({ finding_key: 'repeated_reads:/repo/x.md', before_after: ba }), 'before/after not applicable')
  assert.equal(fmtAppliedBeforeAfter({ finding_key: 'redone_agents:fix it', before_after: ba }), 'before/after not applicable')
  assert.equal(fmtAppliedBeforeAfter({ finding_key: 'cache_loss:cache expired', before_after: ba }),
    'no data to compare yet (before/after, not controlled)')
})

test('guard helpers', async () => {
  assert.equal(fmtGuardValue('usd', 20), '$20.00')
  assert.equal(fmtGuardValue('turns', 199.6), '200')
  assert.equal(fmtGuardValue('usd', null), 'off')
  assert.deepEqual(fmtGuardTile({ warnings: 3, blocks: 0 }), { value: 3, sub: '3 warnings · 0 blocks this week', tone: 'text-amber-300' })
  assert.notEqual(fmtGuardTile({ warnings: 0, blocks: 1 }).tone, 'text-red-300')  // a block is the rules working, not unhealthy
  assert.equal(fmtGuardTile(null).sub, '0 warnings · 0 blocks this week')
  assert.equal(fmtRestart({ reachable: false }), 'proxy not reachable')
  assert.equal(fmtRestart({ reachable: true, safe_to_restart: true }), 'safe to restart now')
  assert.equal(fmtRestart({ reachable: true, safe_to_restart: false, active_sessions: 2, recache_usd: 4.2 }),
    '2 active sessions — restarting now re-caches ≈$4.20')
  const rows = guardLimitRows([
    { scope: 'session_usd', unit: 'usd', used: 15, warn: 20, block: null, enabled: true },
    { scope: 'session_turns', unit: 'turns', used: 250, warn: 200, block: 300, enabled: true },
    { scope: 'subagent_usd', unit: 'usd', used: 9, warn: 5, block: 8, enabled: true },
    { scope: 'x', unit: 'usd', used: 9, warn: 5, block: null, enabled: false },
  ])
  assert.deepEqual(rows.map((r) => [r.pct, r.tone]), [[75, 'ok'], [83, 'warn'], [100, 'critical'], [100, 'muted']])
  assert.equal(rows[0].text, '$15.00 of $20.00')
  // repeat crossing: once over the warn level the next warning stays visible (none below it, when off or blocking)
  const nx = guardLimitRows([
    { scope: 'session_usd', unit: 'usd', used: 45, warn: 20, block: null, enabled: true, next_warn_at: 80 },
    { scope: 'subagent_usd', unit: 'usd', used: 3, warn: 5, block: null, enabled: true, next_warn_at: 5 },
    { scope: 'x', unit: 'usd', used: 45, warn: 20, block: 30, enabled: true, next_warn_at: 80 },
    { scope: 'y', unit: 'usd', used: 45, warn: 20, block: null, enabled: true },
  ])
  assert.deepEqual(nx.map((r) => r.next), ['next warning at $80.00', '', '', ''])
  assert.deepEqual(guardToast({ type: 'guard_event', action: 'block', message: 'AgentQila guard: stopped — resume' }),
    { type: 'error', message: 'Guard: stopped — resume', duration: 10000 })
  assert.equal(guardToast({ type: 'guard_event', action: 'warn', message: 'x' }).type, 'warning')
  assert.equal(guardToast({ type: 'span' }), null)
  const many = Array.from({ length: 5 }, (_, i) => ({ type: 'guard_event', action: 'warn', message: `m${i}` }))
  assert.equal(toastsFor([{ type: 'x' }, ...many]).length, 3)
  const calls = []
  const fake = async (p, init) => { calls.push([p, init.method, init.body]); return { ok: true, status: 200, json: async () => ({ ok: true }) } }
  assert.deepEqual(await sendJson('/api/guard/settings/loop', 'PUT', { warn: 3 }, fake), { ok: true })
  await sendJson('/api/guard/stops/abc', 'DELETE', undefined, fake)
  assert.deepEqual(calls, [['/api/guard/settings/loop', 'PUT', '{"warn":3}'], ['/api/guard/stops/abc', 'DELETE', undefined]])
  assert.deepEqual(sortRuns([{ guard_warnings: 1, guard_blocks: 0 }, { guard_warnings: 2, guard_blocks: 3 }], 'guard').map((r) => r.guard_blocks), [3, 0])
})

test('guard strip actions: a stopped subagent still offers Stop run and subagents', () => {
  const base = { run_id: 'c', root_run_id: 'r', is_subagent: true }
  const labels = (d) => guardStripActions(d).map((a) => [a.label, a.target, a.stop])
  assert.deepEqual(labels({ ...base, stopped: true, stopped_run_id: 'c' }), [['Resume', 'c', false], ['Stop run and subagents', 'r', true]])
  assert.deepEqual(labels({ ...base, stopped: true, stopped_run_id: 'r' }), [['Resume', 'r', false]])
  assert.deepEqual(labels({ ...base, stopped: false }), [['Stop subagent', 'c', true], ['Stop run and subagents', 'r', true]])
  assert.deepEqual(labels({ run_id: 'r', root_run_id: 'r', is_subagent: false, stopped: false }), [['Stop run and subagents', 'r', true]])
  assert.deepEqual(guardStripActions(null), [])
})

test('overview guard tile shows load errors and stale data', () => {
  const ok = guardTileState({ warnings: 2, blocks: 0 }, '', { reachable: true, safe_to_restart: true }, '')
  assert.deepEqual(ok, { value: 2, sub: '2 warnings · 0 blocks this week · safe to restart now', tone: 'text-amber-300' })
  const never = guardTileState(null, 'HTTP 503', null, 'HTTP 503')
  assert.equal(never.value, '—')
  assert.equal(never.sub, "couldn't load guard events: HTTP 503 · proxy status unavailable")
  const stale = guardTileState({ warnings: 1, blocks: 0 }, 'network error', { reachable: true, safe_to_restart: true }, 'timeout')
  assert.equal(stale.value, 1)
  assert.equal(stale.sub, '1 warning · 0 blocks this week (stale — refresh failed) · safe to restart now (stale)')
  assert.deepEqual(guardTileState(null, '', null, ''), { value: '…', sub: 'loading · checking proxy…', tone: 'text-gray-500' })
})

test('guard toasts are rate limited across messages', () => {
  let t = 0
  const limit = guardToastLimiter({ max: 3, windowMs: 10000, now: () => t })
  const ev = (action, i) => ({ type: 'guard_event', action, message: `m${i}` })
  assert.deepEqual(limit([{ type: 'span' }]), [])
  const first = limit([ev('warn', 1), ev('warn', 2), ev('block', 3), ev('warn', 4)])
  assert.deepEqual(first.map((x) => x.message), ['Guard: m3', 'Guard: m1', 'Guard: m2', 'Guard: 1 more event — see the Safety page'])
  t = 5000
  assert.deepEqual(limit([ev('warn', 5)]), []) // over budget and already summarized in this window
  t = 10000
  assert.deepEqual(limit([ev('warn', 6)]).map((x) => x.message), ['Guard: m6'])
  assert.equal(staleNote(''), '')
  assert.match(staleNote('HTTP 503'), /last loaded data — refresh failed: HTTP 503/)
})

test('subagent stop confirmation says a blocked subagent hands its error to the parent', () => {
  const base = { run_id: 'c', root_run_id: 'r', is_subagent: true }
  const [sub, session] = guardStripActions({ ...base, stopped: false })
  assert.ok(guardActionConfirm(sub).startsWith('Stop this subagent? '))
  assert.ok(guardActionConfirm(sub).endsWith(SUBAGENT_BLOCK_NOTE))
  assert.match(SUBAGENT_BLOCK_NOTE, /parent agent.*stop the whole run \(with its subagents\) to halt everything/)
  assert.ok(!guardActionConfirm(session).includes(SUBAGENT_BLOCK_NOTE))
  assert.equal(guardActionConfirm({ label: 'Resume', target: 'c', stop: false, what: 'this subagent' }), 'Resume this subagent? Its requests are forwarded again within ~5 s.')
  assert.equal(guardActionConfirm(null), '')
})

test('groupRequests lists requests newest first inside each agent and keeps subagents under their turn', () => {
  const reqs = [
    { request_id: 'a1', run_id: U, turn_seq: 1, created_at: '2026-10-11T10:00:00Z' },
    { request_id: 'a2', run_id: U, turn_seq: 1, created_at: '2026-10-11T10:00:20Z' },
    { request_id: 'c1', run_id: C, turn_seq: 1, created_at: '2026-10-11T10:00:10Z' },
    { request_id: 'b1', run_id: U, turn_seq: 2, created_at: '2026-10-11T10:05:00Z' },
  ]
  const g = groupRequests(reqs, [{ run_id: U, label: 'main' }, { run_id: C, label: 'worker' }])
  assert.deepEqual(g.map((t) => t.turn), [2, 1])
  assert.deepEqual(g[1].agents.map((a) => a.label), ['main', 'worker'])
  assert.deepEqual(g[1].agents[0].requests.map((r) => r.request_id), ['a2', 'a1'])
  assert.deepEqual(g[1].agents[1].requests.map((r) => r.request_id), ['c1'])
})

test('turnsNewestFirst orders turns latest to oldest and their events newest first', () => {
  const turns = [
    { turn_seq: 1, events: [{ kind: 'request', time: '2026-10-11T10:00:00Z' }, { kind: 'subagent', time: '2026-10-11T10:00:30Z' }] },
    { turn_seq: 3, events: [] },
    { turn_seq: 2, events: [{ kind: 'tool', time: '2026-10-11T10:02:00Z' }, { kind: 'tool', time: '2026-10-11T10:02:00Z', n: 2 }] },
  ]
  const out = turnsNewestFirst(turns)
  assert.deepEqual(out.map((t) => t.turn_seq), [3, 2, 1])
  assert.deepEqual(out[2].events.map((e) => e.kind), ['subagent', 'request'])  // the subagent stays inside turn 1
  assert.equal(out[1].events[1].n, 2)  // ties keep their order
  assert.deepEqual(turnsNewestFirst(out).map((t) => t.turn_seq), [3, 2, 1])  // idempotent
  assert.deepEqual(turnsNewestFirst(null), [])
})

test('agentsNewestFirst keeps the main agent first then the newest subagent', () => {
  const list = [
    { run_id: 'm', main: true, started_at: '2026-10-11T10:00:00Z' },
    { run_id: 'a', started_at: '2026-10-11T10:01:00Z' },
    { run_id: 'b', started_at: '2026-10-11T10:03:00Z' },
  ]
  assert.deepEqual(agentsNewestFirst(list).map((a) => a.run_id), ['m', 'b', 'a'])
  assert.deepEqual(newestFirst([{ t: 1 }, { t: 3 }, { t: 2 }], (x) => x.t).map((x) => x.t), [3, 2, 1])
})

test('initialOpenTurns opens the latest turn of a big run and sortRuns defaults to last activity', () => {
  const big = [{ turn_seq: 9, events: new Array(200) }, { turn_seq: 8, events: new Array(200) }]
  assert.deepEqual([...initialOpenTurns(big, '')], [9])
  const runs = [
    { run_id: 'old', started_at: '2026-10-01T00:00:00Z', family_ended_at: '2026-10-12T00:00:00Z' },
    { run_id: 'new', started_at: '2026-10-05T00:00:00Z', family_ended_at: '2026-10-06T00:00:00Z' },
  ]
  assert.deepEqual(sortRuns(runs, 'activity').map((r) => r.run_id), ['old', 'new'])
  assert.deepEqual(sortRuns(runs, 'started_at').map((r) => r.run_id), ['new', 'old'])
})

test('overviewRows puts each subagent directly under the turn that spawned it, newest first', () => {
  const turns = [{ turn_seq: 1 }, { turn_seq: 2 }, { turn_seq: 3 }]
  const kids = [
    { run_id: 'a', first_turn: 1, started_at: '2026-10-11T10:01:00Z' },
    { run_id: 'b', first_turn: 2, started_at: '2026-10-11T10:03:00Z' },
    { run_id: 'c', first_turn: 2, started_at: '2026-10-11T10:04:00Z' },
    { run_id: 'z', first_turn: null, started_at: '2026-10-11T10:09:00Z' },
  ]
  const rows = overviewRows(turns, kids).map((r) => (r.kind === 'turn' ? `T${r.turn.turn_seq}` : r.child.run_id))
  assert.deepEqual(rows, ['T3', 'T2', 'c', 'b', 'T1', 'a', 'z'])
  assert.deepEqual(overviewRows(null, null), [])
})

test('fallbackRunTitle and runTitle never say Untitled run', () => {
  const iso = new Date(2026, 9, 14, 10, 30).toISOString()
  assert.equal(fallbackRunTitle('claude_code', iso), 'Claude Code run · Oct 14 10:30')
  assert.ok(fallbackRunTitle('embedded_sdk', iso).startsWith('Embedded SDK run'))
  assert.equal(fallbackRunTitle('', iso), 'Run · Oct 14 10:30')
  assert.equal(fallbackRunTitle('open-code', iso), 'Open Code run · Oct 14 10:30')
  assert.equal(fallbackRunTitle('claude_code', 'bad'), 'Claude Code run')
  assert.equal(runTitle({ title: 'fix it', client: 'x' }), 'fix it')
  assert.equal(runTitle({ title: '  ', client: 'claude_code', started_at: iso }), 'Claude Code run · Oct 14 10:30')
  assert.ok(!runTitle(null).includes('Untitled'))
})

test('originBadge, promptMark and activeInfo', () => {
  assert.deepEqual(originBadge({ origin: 'agent_message', origin_sender: 'planner' }), { id: 'agent_message', label: 'Agent message', sender: 'planner' })
  assert.deepEqual(originBadge({ origin: 'human', origin_sender: 'x' }), { id: 'human', label: 'Human', sender: '' })
  assert.equal(originBadge({ origin: 'unknown' }), null)
  assert.equal(originBadge({}), null)
  assert.equal(promptMark('continued'), 'Continued-session summary')
  assert.equal(promptMark('human'), '')
  assert.equal(activeInfo({}), null)
  assert.deepEqual(activeInfo({ active: { expires_in_s: 300, recache_usd: 1.234 } }),
    { label: 'Active', warm: 'cache warm for 5m', restart: 'restart would re-cache ≈ $1.23' })
  assert.equal(activeInfo({ active: { expires_in_s: 30, recache_usd: 0 } }).warm, 'cache warm for 30s')
})

test('filterRuns and activeFirst', () => {
  const runs = [{ run_id: 'a', origin: 'human' }, { run_id: 'b', origin: 'script', active: { expires_in_s: 5 } },
    { run_id: 'c', origin: 'human', active: { expires_in_s: 9 } }]
  assert.deepEqual(filterRuns(runs, { activeOnly: true }).map((r) => r.run_id), ['b', 'c'])
  assert.deepEqual(filterRuns(runs, { origin: 'human' }).map((r) => r.run_id), ['a', 'c'])
  assert.deepEqual(filterRuns(runs, { activeOnly: true, origin: 'human' }).map((r) => r.run_id), ['c'])
  assert.deepEqual(filterRuns(runs).map((r) => r.run_id), ['a', 'b', 'c'])
  assert.deepEqual(activeFirst(runs).map((r) => r.run_id), ['b', 'c', 'a'])
})

test('timeline order preference survives missing storage', () => {
  assert.equal(cleanOrder('asc'), 'asc')
  assert.equal(cleanOrder('x'), 'desc')
  const mem = new Map()
  const store = { getItem: (k) => (mem.has(k) ? mem.get(k) : null), setItem: (k, v) => mem.set(k, v) }
  assert.equal(loadOrder(store), 'desc')
  saveOrder('asc', store)
  assert.equal(loadOrder(store), 'asc')
  const broken = { getItem() { throw new Error('denied') }, setItem() { throw new Error('denied') } }
  assert.equal(loadOrder(broken), 'desc')
  assert.doesNotThrow(() => saveOrder('asc', broken))
})

test('orderTurns and overviewRowsOrdered: both directions, nesting, ties by turn_seq, missing timestamps', () => {
  const turns = [
    { turn_seq: 2, events: [{ k: 'b', time: '2026-01-01T00:02:00Z' }, { k: 'a', time: '2026-01-01T00:01:00Z' }, { k: 'n', time: null }] },
    { turn_seq: 1, events: [] },
    { turn_seq: 2, events: [{ k: 'dup' }] },
  ]
  const asc = orderTurns(turns, 'asc')
  assert.deepEqual(asc.map((t) => t.turn_seq), [1, 2, 2])
  assert.deepEqual(asc[1].events.map((e) => e.k), ['a', 'b', 'n'])
  assert.deepEqual(asc[2].events.map((e) => e.k), ['dup'])  // tie: incoming order
  const desc = orderTurns(turns, 'desc')
  assert.deepEqual(desc.map((t) => t.turn_seq), [2, 2, 1])
  assert.deepEqual(desc[0].events.map((e) => e.k), ['b', 'a', 'n'])  // missing time last in either order
  const kids = [
    { run_id: 'k1', first_turn: 1, started_at: '2026-01-01T00:00:10Z' },
    { run_id: 'k2', first_turn: 1, started_at: '2026-01-01T00:00:20Z' },
    { run_id: 'k3', first_turn: 2, started_at: '2026-01-01T00:03:00Z' },
    { run_id: 'k4', first_turn: null, started_at: '2026-01-01T00:04:00Z' },
    { run_id: 'k5', first_turn: 1 },
  ]
  const label = (r) => (r.kind === 'turn' ? `T${r.turn.turn_seq}` : r.child.run_id)
  const t12 = [{ turn_seq: 1, events: [] }, { turn_seq: 2, events: [] }]
  assert.deepEqual(overviewRowsOrdered(t12, kids, 'asc').map(label), ['T1', 'k1', 'k2', 'k5', 'T2', 'k3', 'k4'])
  assert.deepEqual(overviewRowsOrdered(t12, kids, 'desc').map(label), ['T2', 'k3', 'T1', 'k2', 'k1', 'k5', 'k4'])
})

test('cost figures: the ≈ mark, scope labels, models used, showing N of M', () => {
  assert.equal(fmtCost(12.3, false), '$12.30')
  assert.equal(fmtCost(12.3, true), '≈$12.30')
  assert.equal(fmtCost(null), '$0.00')
  assert.equal(scopeLabel('lifetime'), 'lifetime')
  assert.equal(scopeLabel('window'), 'in window')
  assert.equal(scopeLabel(undefined), '')
  assert.equal(fmtModelsUsed([{ model: 'claude-opus-5-5', requests: 5877 }, { model: 'claude-sonnet-5-5', requests: 1818 }]),
    'opus-5-5 ×5,877 · sonnet-5-5 ×1,818')
  assert.equal(fmtModelsUsed([]), '')
  assert.equal(fmtModelsUsed(null), '')
  assert.equal(showingOf(5000, 7697), 'showing 5,000 of 7,697')
  assert.equal(showingOf(10, 10), '')
  assert.equal(showingOf(0, 0), '')
})

test('restart panel: the compile checkpoint line (C3 R3 CR17)', () => {
  const ck = (c) => ({ reachable: true, safe_to_restart: true, active_sessions: 2, recache_usd: 4.2, checkpoint: c })
  assert.equal(fmtRestart(ck({ enabled: true, state: 'recoverable', flushed_age_s: 0.4 })),
    'safe to restart now — 2 active sessions resume on the cached prefix')
  assert.equal(fmtCheckpoint(ck({ enabled: true, state: 'recoverable', flushed_age_s: 0.4 })), 'checkpoint: on, flushed 0.4 s ago')
  assert.equal(fmtCheckpoint(ck({ enabled: true, state: 'stale', flushed_age_s: null })), 'checkpoint: on, not flushed yet')
  assert.equal(fmtCheckpoint(ck({ enabled: true, state: 'unhealthy', flushed_age_s: 9 })),
    'checkpoint: on, unhealthy (flushed 9.0 s ago) — a restart re-caches warm sessions')
  assert.equal(fmtCheckpoint(ck({ enabled: false, state: 'off', off_reason: 'disabled' })),
    'checkpoint: off (disabled) — a restart re-caches warm sessions')
  assert.equal(fmtCheckpoint({ reachable: true, safe_to_restart: true }), '')
  assert.equal(fmtCheckpoint({ reachable: false, checkpoint: { enabled: true } }), '')
})
