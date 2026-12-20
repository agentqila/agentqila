// The Admin console sidebar follows the app's setup order (crates/cc-policy/src/admin_flow.rs STEPS/PAGES). The flow is read from
// adminFlow.fixture.json, a copy of cc_policy::admin_flow::guide_json() that a Rust test (the_dashboard_fixture_matches_guide_json) keeps equal
// to the table: Rust and the fixture cannot drift, and this test fails when the sidebar drifts from the fixture.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { ADMIN_GROUPS, ADMIN_PAGES, ADMIN_TAB_SETS, ADMIN_OFF_NAV, adminSections } from './adminLayout.js'
import { adminHomeTo } from './adminHome.js'
import { accountNav, accountNavFor } from '../shell.js'

const FLOW = JSON.parse(readFileSync(new URL('./adminFlow.fixture.json', import.meta.url), 'utf8'))
const hostOf = new Map(ADMIN_TAB_SETS.flatMap(s => s.members.filter(m => m !== s.host).map(m => [m, s.host])))

// The sidebar order: groups in order, pages in order; a tab-set member stands at its host's row; off-nav pages have no row.
const ROWS = ADMIN_GROUPS.flatMap(g => g.pages).filter(k => !hostOf.has(k) && !ADMIN_OFF_NAV.includes(k))
const pos = (k) => ROWS.indexOf(hostOf.get(k) || k)

// Exceptions the owner's grouping forces (spec 2026-12-13 section 2), each [earlier-step page, later-step page placed before it]:
// Content privacy and Telemetry export (step 8, Data out) are tabs of the Instance settings row (Configuration) in Platform settings, which the
// spec puts before Features and Extensions (step 7). Splitting the tab set would break one page with a tab strip, so the tabs ride with their host.
const EXCEPTIONS = [
  ['features', 'privacy'], ['features', 'telemetry'], ['extensions', 'privacy'], ['extensions', 'telemetry'],
]

test('every_admin_page_listed_once_or_off_nav_or_tab_member', () => {
  const placed = ADMIN_GROUPS.flatMap(g => g.pages)
  assert.equal(new Set(placed).size, placed.length, 'a page is under two groups')
  assert.deepEqual([...placed].sort(), Object.keys(ADMIN_PAGES).sort(), 'every page is in a group')
  const rows = new Set(ROWS)
  for (const k of Object.keys(ADMIN_PAGES)) {
    const kinds = [rows.has(k), hostOf.has(k), ADMIN_OFF_NAV.includes(k)].filter(Boolean).length
    assert.equal(kinds, 1, `${k}: a sidebar row, a tab-set member, or off-nav: exactly one`)
  }
})

test('group_order_is_people_organization_connections_directories_platform_security', () => {
  assert.deepEqual(ADMIN_GROUPS.map(g => g.id), ['start', 'people', 'organization', 'connections', 'directories', 'platform', 'security'])
  assert.deepEqual(ADMIN_GROUPS.map(g => g.label), ['', 'People and access', 'Organization', 'Connections', 'Directories and policy', 'Platform settings', 'Security, data and compliance'])
  const rowsOf = (id) => ADMIN_GROUPS.find(g => g.id === id).pages.filter(k => !hostOf.has(k) && !ADMIN_OFF_NAV.includes(k))
  assert.deepEqual(rowsOf('start'), ['get-started'])
  assert.deepEqual(rowsOf('people'), ['identity', 'users', 'groups', 'roles', 'grants', 'tokens', 'access-reviews'])
  assert.deepEqual(ADMIN_GROUPS.find(g => g.id === 'organization').home, 'organization-tree')
  assert.deepEqual(rowsOf('organization'), ['org-settings', 'departments', 'workspaces', 'collections'])
  assert.deepEqual(rowsOf('connections'), ['model-connections', 'connectors', 'integrations', 'gateways'])
  assert.deepEqual(rowsOf('directories'), ['agents', 'tools', 'capabilities', 'namespaces', 'budgets'])
  assert.deepEqual(rowsOf('platform'), ['setup', 'incident-detector', 'configuration', 'features', 'extensions', 'debug-setup'])
  assert.deepEqual(rowsOf('security'), ['agentic-posture', 'compliance-frameworks', 'org-audit', 'admin-audit', 'data-plane', 'reconciliation', 'dictionary'])
  assert.ok(ADMIN_GROUPS.find(g => g.id === 'connections').about, 'the new group says what it holds')
})

test('identity_is_in_people_and_access', () => {
  assert.deepEqual(ADMIN_GROUPS.filter(g => g.pages.includes('identity')).map(g => g.id), ['people'])
})

test('model_connections_in_connections', () => {
  assert.deepEqual(ADMIN_GROUPS.filter(g => g.pages.includes('model-connections')).map(g => g.id), ['connections'])
  assert.deepEqual(accountNav.find(s => s.id === 'connections').items.map(i => i.key), ['model-connections', 'connectors', 'integrations', 'gateways'])
})

test('console_still_opens_on_organization_tree', () => {
  assert.equal(adminHomeTo(accountNav), '/account/organization')
  assert.equal(adminHomeTo(accountNavFor({ mode: 'local', workspace_ui: true, role: 'admin' })), '/account/organization')
  assert.equal(adminSections('shared').find(s => s.id === 'organization').to, '/account/organization')
})

test('sidebar_order_matches_flow', () => {
  assert.ok(FLOW.ok && FLOW.steps.length >= 8 && FLOW.pages.length > 0, 'the fixture carries the flow')
  const stepN = new Map(FLOW.steps.map(s => [s.id, s.n]))
  const named = FLOW.pages.map(p => ({ page: p.page, n: stepN.get(p.step) }))
  for (const p of named) assert.ok(pos(p.page) >= 0, `${p.page} (named by the flow) has no place in the sidebar`)
  const conflicts = []
  for (const a of named) for (const b of named) if (a.n < b.n && pos(a.page) > pos(b.page)) conflicts.push([a.page, b.page])
  const key = (x) => x.map(([a, b]) => `${a} after ${b}`).sort()
  assert.deepEqual(key(conflicts), key(EXCEPTIONS), 'a page of an earlier setup step sits after a page of a later step (or a written-down exception no longer applies)')
})

test('a remembered open/closed state from before the regroup (keyed by group label) breaks nothing: the new Connections group starts folded unless it holds the page', async () => {
  const { readGroupState, initialGroupOpen } = await import('./navGroup.js')
  const store = { 'cc.nav-groups': JSON.stringify({ 'Integrations and identity': true, Organization: false }) }
  const prev = globalThis.localStorage
  globalThis.localStorage = { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v } }
  try {
    const saved = readGroupState()
    assert.equal(initialGroupOpen({ isIn: false, saved: saved.Connections }), false)
    assert.equal(initialGroupOpen({ isIn: true, saved: saved.Connections }), true)
    assert.equal(initialGroupOpen({ isIn: false, saved: saved.Organization }), false)
  } finally { globalThis.localStorage = prev }
})
