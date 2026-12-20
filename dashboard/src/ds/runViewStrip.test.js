import test from 'node:test'
import assert from 'node:assert/strict'
import { RUN_VIEWS, EXPLORE_CARDS, runViewHref, runViewList, activeViewId, classicLinks, exploreCardList, exploreAction, latestRunState, carried, otherViewsTarget, CLASSIC_PAGES } from './runViews.js'
import { excludedMap } from './capability.js'
import { HUB_TABS } from './hubTabs.js'
import { RUN_TABS } from '../runsShared.js'

const RUN = '11111111-1111-4111-8111-111111111111'
const excl = (...ids) => excludedMap({ excluded: ids.map((id) => ({ id, level: 'org' })) })

test('every view opens an existing tab of the run page; the overview is the bare run URL', () => {
  for (const v of RUN_VIEWS) assert.ok(RUN_TABS.some((t) => t.id === v.tab), `${v.id} -> tab ${v.tab}`)
  assert.equal(runViewHref(RUN, 'overview'), `/runs/${RUN}`)
  assert.equal(runViewHref(RUN, 'trace'), `/runs/${RUN}?tab=trace`)
  assert.equal(runViewHref(RUN, 'context', (p) => `/w/ws1${p}`), `/w/ws1/runs/${RUN}?tab=context`)
  assert.deepEqual(RUN_VIEWS.map((v) => v.id), ['overview', 'agents', 'trace', 'context', 'topology', 'lineage'])
})

test('the topology view is the Graph view of the Agents tab, and the hover questions name the merged tabs', () => {
  assert.equal(runViewHref(RUN, 'topology'), `/runs/${RUN}?tab=agents&view=graph`)
  assert.equal(runViewList({ runId: RUN, tab: 'agents', view: 'graph' }).find((v) => v.current).id, 'topology')
  assert.equal(runViewList({ runId: RUN, tab: 'agents' }).find((v) => v.current).id, 'agents')
  assert.match(RUN_VIEWS.find((v) => v.id === 'agents').question, /agents.*tools and models/i)
  assert.match(RUN_VIEWS.find((v) => v.id === 'trace').question, /spans/i)
})

test('the strip marks the open view, labels each view with its question and gives nothing for a bad run id', () => {
  const l = runViewList({ runId: RUN, tab: 'trace' })
  assert.deepEqual(l.filter((v) => v.current).map((v) => v.id), ['trace'])
  assert.ok(l.every((v) => v.question.endsWith('?')))
  assert.equal(runViewList({ runId: RUN, tab: 'timeline' }).some((v) => v.current), false) // a tab outside the strip marks none
  assert.equal(runViewList({ runId: RUN }).find((v) => v.current).id, 'overview')
  assert.deepEqual(runViewList({ runId: 'nope' }), [])
  assert.equal(activeViewId('agents'), 'agents'); assert.equal(activeViewId('agents', 'list'), 'agents'); assert.equal(activeViewId('agents', 'graph'), 'topology'); assert.equal(activeViewId('health'), '')
})

test('availability follows the capability ids: Topology and Lineage have their own, the rest follow ui:runs', () => {
  const ids = (e) => runViewList({ runId: RUN, excluded: e }).map((v) => v.id)
  assert.deepEqual(ids(excl('ui:topology')), ['overview', 'agents', 'trace', 'context', 'lineage'])
  assert.deepEqual(ids(excl('ui:lineage')), ['overview', 'agents', 'trace', 'context', 'topology'])
  assert.deepEqual(ids(excl('ui:runs')), ['topology', 'lineage'])
  assert.deepEqual(ids({}), RUN_VIEWS.map((v) => v.id))
})

test('classic links: each classic page is linked from its view, and one that cannot take this run says so', () => {
  assert.deepEqual(classicLinks('overview', { runId: RUN }), [])
  assert.deepEqual(classicLinks('topology', { runId: RUN }), [])
  assert.equal(classicLinks('context', { runId: RUN })[0].to, `/classic/context-analytics?run=${RUN}`)
  assert.equal(classicLinks('context', { runId: RUN })[0].note, '')
  const t = classicLinks('trace', { runId: RUN })[0]
  assert.equal(t.to, '/classic/trace'); assert.match(t.note, /not this run/)
  assert.equal(classicLinks('trace', { runId: RUN, requestId: RUN })[0].to, `/classic/trace?request=${RUN}`)
  const [a, h] = classicLinks('agents', { runId: RUN, classicSpanId: RUN })
  assert.equal(a.to, `/classic/agent-run?span=${RUN}`); assert.equal(a.note, '')
  assert.equal(h.to, '/classic/handoffs'); assert.match(h.note, /not this run/)
  assert.match(classicLinks('agents', { runId: RUN })[0].note, /no legacy run span/)
  // the four classic pages of the old list are all reachable from a view
  const all = ['agents', 'trace', 'context'].flatMap((v) => classicLinks(v, { runId: RUN })).map((c) => c.to.split('?')[0]).sort()
  assert.deepEqual(all, ['/classic/agent-run', '/classic/context-analytics', '/classic/handoffs', '/classic/trace'])
})

test('Explore cards: a question each, Traces needs no run, the others open the newest run or say why they cannot', () => {
  assert.ok(EXPLORE_CARDS.every((c) => c.question.endsWith('?') && c.detail))
  assert.deepEqual(EXPLORE_CARDS.map((c) => c.id), ['traces', 'trace', 'agents', 'context'])
  const [traces, trace] = EXPLORE_CARDS
  assert.deepEqual(exploreAction(traces, { state: 'empty' }), { href: '/runs/traces', label: 'Open Traces', reason: '' })
  assert.equal(exploreAction(trace, { state: 'ok', runId: RUN }).href, `/runs/${RUN}?tab=trace`)
  assert.equal(exploreAction(trace, { state: 'ok', runId: RUN }, (p) => `/w/w1${p}`).href, `/w/w1/runs/${RUN}?tab=trace`)
  for (const [state, re] of [['loading', /Reading/], ['empty', /No run was recorded in the last 24 hours/], ['error', /could not be read/]]) {
    const a = exploreAction(trace, { state })
    assert.equal(a.href, ''); assert.match(a.reason, re)
  }
  assert.equal(exploreAction(trace, { state: 'ok', runId: 'bad' }).href, '')
})

test('Explore cards follow the capability ids (Traces also needs ui:traces)', () => {
  assert.deepEqual(exploreCardList({}).map((c) => c.id), ['traces', 'trace', 'agents', 'context'])
  assert.deepEqual(exploreCardList(excl('ui:traces')).map((c) => c.id), ['trace', 'agents', 'context'])
  assert.deepEqual(exploreCardList(excl('ui:runs')), [])
})

test('latest run: loading, error, empty and ok are told apart', () => {
  assert.equal(latestRunState(null, true).state, 'loading')
  assert.equal(latestRunState(null, false, true).state, 'error')
  assert.equal(latestRunState({}, false).state, 'error')
  assert.equal(latestRunState({ runs: [] }).state, 'empty')
  assert.deepEqual(latestRunState({ runs: [{ run_id: RUN }] }), { state: 'ok', runId: RUN })
  // a child run is skipped: the newest ROOT run is offered
  const CHILD = '22222222-2222-4222-8222-222222222222'
  assert.deepEqual(latestRunState({ runs: [{ run_id: CHILD, parent_run_id: RUN }, { run_id: RUN }] }), { state: 'ok', runId: RUN })
  assert.equal(latestRunState({ runs: [{ run_id: CHILD, parent_run_id: RUN }] }).state, 'empty')
})

test('the Runs hub tabs: Other views is gone, Traces and Explore keep the old gate ids', () => {
  assert.deepEqual(Object.keys(HUB_TABS.runs), ['list', 'heatmap', 'topology', 'lineage', 'traces', 'explore', 'compare'])
  assert.deepEqual(HUB_TABS.runs.explore, ['ui:runs'])
  assert.deepEqual(HUB_TABS.runs.traces, ['ui:runs', 'ui:traces'])
  assert.equal('other' in HUB_TABS.runs, false)
})

test('moving between views keeps the request and span the page understands, and drops anything else', () => {
  const REQ = '33333333-3333-4333-8333-333333333333'
  assert.deepEqual(carried(new URLSearchParams(`tab=trace&request=${REQ.toUpperCase()}&x=1`)), { request: REQ })
  assert.deepEqual(carried(new URLSearchParams(`span=${RUN}&request=nope`)), { span: RUN })
  assert.deepEqual(carried(null), {})
  assert.equal(runViewHref(RUN, 'context', undefined, { request: REQ }), `/runs/${RUN}?tab=context&request=${REQ}`)
  assert.equal(runViewHref(RUN, 'overview', undefined, { request: REQ }), `/runs/${RUN}?request=${REQ}`)
  assert.equal(runViewHref(RUN, 'overview', undefined, { request: 'bad' }), `/runs/${RUN}`)
  assert.ok(runViewList({ runId: RUN, keep: { request: REQ } }).every((v) => v.href.includes(`request=${REQ}`)))
  assert.equal(runViewList({ runId: RUN }).find((v) => v.id === 'trace').href, `/runs/${RUN}?tab=trace`)
})

test('the earlier Other views address goes to Explore, base-relative, with query and hash kept', () => {
  assert.equal(otherViewsTarget('/runs/other', '?a=1', '#h', '/runs'), '/runs/explore?a=1#h')
  assert.equal(otherViewsTarget('/runs/other/', '', '', '/runs'), '/runs/explore')
  assert.equal(otherViewsTarget('/w/ws1/runs/other', '?x=2', '', '/w/ws1/runs'), '/w/ws1/runs/explore?x=2')
  assert.equal(otherViewsTarget('/w/ws1/runs/other', '?', '#', '/w/ws1/runs'), '/w/ws1/runs/explore')
  assert.equal(otherViewsTarget('/runs/explore', '', '', '/runs'), '')
  assert.equal(otherViewsTarget('/w/ws1/runs/other', '', '', '/runs'), '') // another workspace's base does not match
})

test('Explore links all four classic pages', () => {
  assert.deepEqual(CLASSIC_PAGES.map((c) => c.to), ['/classic/agent-run', '/classic/handoffs', '/classic/trace', '/classic/context-analytics'])
})
