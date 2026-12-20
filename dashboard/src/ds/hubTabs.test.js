import test from 'node:test'
import assert from 'node:assert/strict'
import { HUB_TABS, HUB_OLD_SEGMENTS, hubPathRule, tabCapability } from './hubTabs.js'
import { pathExcludedId, navItemAllowed, excludedMap } from './capability.js'
import { visibleTabs } from './pageTabs.js'
import { WIRED_ALIASES, resolveAlias } from './routeAliases.js'

const excl = (...ids) => excludedMap({ excluded: ids.map((id) => ({ id, level: 'org' })) })
const tabsOf = (hub) => Object.keys(HUB_TABS[hub]).map((id) => ({ id, label: id, capability: tabCapability(hub, id) }))

test('excluding the old ui id of a page hides exactly its tab (and nothing else) on the merged page', () => {
  const old = { feed: 'ui:anomalies', agent: 'ui:rogue', open: 'ui:incidents', held: 'ui:debug', setup: 'ui:debug-setup', step: 'ui:debugger',
    overview: 'ui:evaluation', results: 'ui:evaluation', checks: 'ui:quality', reliability: 'ui:reliability', setups: 'ui:ab-tests', runs: 'ui:ab-compare', datasets: 'ui:datasets',
    suggestions: 'ui:insights', savings: 'ui:compression', limits: 'ui:budget', agents: 'ui:analytics', models: 'ui:analytics', combined: 'ui:finsecops',
    connect: 'ui:connect', sources: 'ui:sources', playground: 'ui:playground', dictionary: 'ui:dictionary',
    list: 'ui:runs', heatmap: 'ui:runs', topology: 'ui:topology', lineage: 'ui:lineage', traces: 'ui:traces', explore: 'ui:runs',
    changes: 'ui:changes', compliance: 'ui:compliance', guard: 'ui:guard', security: 'ui:security', alerts: 'ui:alerts', tools: 'ui:tool-decisions', attachments: 'ui:attachments' }
  for (const [hub, tabs] of Object.entries(HUB_TABS)) {
    for (const tab of Object.keys(tabs)) {
      if (!old[tab]) continue // Admin audit has no capability id (admin role only)
      const shown = visibleTabs(tabsOf(hub), { excluded: excl(old[tab]) }).map((t) => t.id)
      // tabs that share the id (Runs: List, Heatmap and Explore sit on ui:runs, Traces on ui:runs and ui:traces) hide together
      assert.deepEqual(shown, Object.keys(tabs).filter((t) => !tabs[t].includes(old[tab])), `${hub}/${tab} with ${old[tab]}`)
    }
  }
  // the anomaly detector feature hides both tabs it owns
  assert.deepEqual(visibleTabs(tabsOf('incidents'), { excluded: excl('feature:anomaly-detector') }).map((t) => t.id), ['open'])
})

test('excluding only ui:analytics refuses both By agent and By model (UI paths; the APIs are not capability-gated)', () => {
  for (const p of ['/cost/agents', '/cost/models', '/w/ws/cost/models']) assert.equal(pathExcludedId(p, excl('ui:analytics')), 'ui:analytics', p)
  assert.equal(pathExcludedId('/cost/savings', excl('ui:analytics')), '')
  assert.equal(pathExcludedId('/cost', excl('ui:analytics')), '')
  assert.deepEqual(tabCapability('cost', 'models'), tabCapability('cost', 'agents'))
})

test('a path is excluded per tab; a hub root only when every tab is; the nav follows', () => {
  assert.equal(pathExcludedId('/incidents/feed', excl('ui:anomalies')), 'ui:anomalies')
  assert.equal(pathExcludedId('/w/ws/incidents/agent', excl('ui:rogue')), 'ui:rogue')
  assert.equal(pathExcludedId('/incidents/agent', excl('ui:anomalies')), '')
  assert.equal(pathExcludedId('/incidents', excl('ui:incidents')), '') // Feed and Flagged agent still open
  assert.equal(pathExcludedId('/incidents', excl('ui:incidents', 'feature:anomaly-detector')), 'ui:incidents')
  assert.equal(pathExcludedId('/incidents/inc_9', excl('ui:incidents')), 'ui:incidents') // a detail route belongs to Open
  assert.equal(pathExcludedId('/debug/setup', excl('ui:debug')), '') // setup is its own id now
  assert.equal(pathExcludedId('/quality', excl('ui:quality')), '')
  assert.equal(pathExcludedId('/quality/checks', excl('ui:quality')), 'ui:quality')
  assert.equal(pathExcludedId('/runs', excl('ui:quality')), '')
  assert.equal(navItemAllowed({ to: '/anomalies' }, excl('ui:anomalies')), false)
  assert.equal(navItemAllowed({ to: '/incidents' }, excl('ui:incidents')), true)
  assert.equal(navItemAllowed({ to: '/approvals' }, excl('ui:approvals')), false) // other pages as before
  // Connect is merged: excluding ui:connect leaves Sources and Playground, so the entry stays; only all three hide it
  assert.equal(navItemAllowed({ to: '/connect' }, excl('ui:connect')), true)
  assert.equal(navItemAllowed({ to: '/connect' }, excl('ui:connect', 'ui:sources', 'ui:playground')), false)
  assert.equal(pathExcludedId('/connect/sources', excl('ui:connect')), '') // ui:sources and ui:connect are independent
  assert.equal(pathExcludedId('/connect/sources', excl('ui:sources')), 'ui:sources')
})

test('an old URL and the tab it redirects to are excluded together, for every single id', () => {
  const ids = [...new Set(Object.values(HUB_TABS).flatMap((t) => Object.values(t).flat()))]
  for (const old of WIRED_ALIASES) {
    const target = resolveAlias(old, '', '', WIRED_ALIASES).split(/[?#]/)[0]
    for (const id of ids) {
      // /insights lands on `/#suggestions`: the server cannot see a hash, so the old URL itself answers as the Suggestions tab
      // while the in-app target (the Overview) opens and its Suggestions tab shows the excluded notice
      if (old === '/insights') continue
      assert.equal(pathExcludedId(old, excl(id)), pathExcludedId(target, excl(id)), `${old} vs ${target} with ${id}`)
    }
  }
  for (const [seg, [hub, tab]] of Object.entries(HUB_OLD_SEGMENTS)) assert.ok(HUB_TABS[hub][tab], seg)
  assert.deepEqual(Object.keys(HUB_OLD_SEGMENTS).map((s) => `/${s}`).sort(), [...WIRED_ALIASES].filter((p) => HUB_OLD_SEGMENTS[p.slice(1)]).sort())
})

test('Quality: the observed Dashboard is the first tab; it and the Evaluation front door share the capability id of Results, and the old landing stays at /quality/results', () => {
  assert.equal(Object.keys(HUB_TABS.quality)[0], 'dashboard')
  assert.deepEqual(tabCapability('quality', 'dashboard'), tabCapability('quality', 'dashboard'))
  assert.deepEqual(tabCapability('offline-eval', 'overview'), tabCapability('quality', 'dashboard'))
  assert.deepEqual(tabCapability('offline-eval', 'overview'), ['ui:evaluation'])
  // excluding ui:evaluation hides both; the hub root stays while any other tab remains
  assert.deepEqual(visibleTabs(tabsOf('quality'), { excluded: excl('ui:evaluation') }).map((t) => t.id), ['checks', 'reliability'])
  assert.deepEqual(visibleTabs(tabsOf('offline-eval'), { excluded: excl('ui:evaluation') }).map((t) => t.id), ['datasets', 'review', 'setups', 'runs'])
  assert.equal(pathExcludedId('/quality', excl('ui:evaluation')), '')
  assert.equal(pathExcludedId('/quality/overview', excl('ui:evaluation')), 'ui:evaluation')
  assert.equal(pathExcludedId('/offline-eval/overview', excl('ui:evaluation')), 'ui:evaluation')
  assert.equal(pathExcludedId('/w/ws1/quality/results', excl('ui:evaluation')), 'ui:evaluation')
  // a sub-path that names no tab belongs to the first tab, which has the same id as Results
  assert.deepEqual(hubPathRule('/quality/nope'), { anyOf: ['ui:evaluation'] })
  // every old alias still lands on its old tab
  for (const [old, hub, tab] of [['/evaluation', 'quality', 'results'], ['/reliability', 'quality', 'reliability'], ['/ab-tests', 'offline-eval', 'setups'], ['/ab-compare', 'offline-eval', 'runs'], ['/datasets', 'offline-eval', 'datasets']]) {
    assert.equal(resolveAlias(old, '', '', WIRED_ALIASES), `/${hub}/${tab}`, old)
  }
  // the old Quality URLs of the offline tabs redirect to the Offline evaluation page, keeping the query
  for (const tab of ['overview', 'probes', 'datasets', 'review', 'setups', 'runs']) {
    assert.equal(resolveAlias(`/quality/${tab}`, '?x=1', '', WIRED_ALIASES), `/offline-eval/${tab}?x=1`, tab)
    assert.equal(resolveAlias(`/w/ws1/quality/${tab}`, '', '', WIRED_ALIASES), `/w/ws1/offline-eval/${tab}`, tab)
  }
})

test('hubPathRule is null for pages that are not merged', () => {
  assert.equal(hubPathRule('/traces'), null)
  assert.ok(hubPathRule('/runs').allTabs) // Runs is merged now: a root is decided by all its tabs
  assert.equal(hubPathRule('/'), null)
})

test('Audit: Admin audit is an admin-only tab (omitted for others, not disabled) and has no capability id', async () => {
  const { readFileSync } = await import('node:fs')
  const src = readFileSync(new URL('../pages/hubs/AuditHub.jsx', import.meta.url), 'utf8')
  assert.match(src, /id: 'admin'[^\n]*adminOnly: true/)
  const tabs = [{ id: 'changes' }, { id: 'admin', adminOnly: true }]
  assert.deepEqual(visibleTabs(tabs, { ctx: { role: 'viewer', mode: 'local' } }).map((t) => t.id), ['changes'])
  assert.deepEqual(visibleTabs(tabs, { ctx: { role: 'admin', mode: 'local' } }).map((t) => t.id), ['changes', 'admin'])
  assert.deepEqual(tabCapability('settings/audit', 'admin'), [])
})

test('audit headline: window wording, no invented counts', async () => {
  const { auditHeadline } = await import('./hubHeadlines.js')
  const { changeRows } = await import('./auditLog.js')
  assert.match(auditHeadline({ state: 'denied' }, changeRows).text, /admin role/)
  assert.match(auditHeadline({ state: 'error' }, changeRows).text, /could not be read/)
  const now = Date.parse('2026-11-08T00:00:00Z')
  const rows = [{ action: 'PUT /api/rules/r1', actor: 'ann', timestamp: '2026-11-07T10:00:00Z' }, { action: 'PUT /api/rules/r2', actor: 'ann', timestamp: '2026-11-06T10:00:00Z' },
    { action: 'PUT /api/rules/r3', actor: 'bob', timestamp: '2026-10-01T10:00:00Z' }, { action: 'GET /api/audit', actor: 'ann', timestamp: '2026-11-07T10:00:00Z' }]
  const h = auditHeadline({ rows, now }, changeRows)
  assert.match(h.text, /^2 setting changes in the last 7 days \(within the last 500 audit rows\), most by ann \(2\)/)
  assert.match(auditHeadline({ rows: [], now }, changeRows).text, /No setting change/)
})

test('Offline evaluation: with ui:evaluation excluded the default tab (overview) is hidden and the first visible tab opens', async () => {
  const { activeTab } = await import('./pageTabs.js')
  const tabs = tabsOf('offline-eval')
  const e = excl('ui:evaluation')
  assert.deepEqual(activeTab(tabs, '', { excluded: e, defaultId: 'overview' }), { id: 'datasets', status: 'ok' })
  assert.deepEqual(activeTab(tabs, 'nope', { excluded: e, defaultId: 'overview' }), { id: 'datasets', status: 'unknown' })
  assert.deepEqual(activeTab(tabs, 'overview', { excluded: e, defaultId: 'overview' }), { id: '', status: 'excluded' })
  assert.deepEqual(activeTab(tabs, '', { defaultId: 'overview' }), { id: 'overview', status: 'ok' })
})
