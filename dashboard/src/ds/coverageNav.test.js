// Enforcement coverage in the navigation (nav rules, master plan section 9): ONE row in the Govern group, in both shells and every mode,
// named once; its application detail is a page below the row, never a second row; a switched-off feature lists no row.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { NAV_PAGES, NAV_GROUPS, groupOfPath, keyOfPath, ADMIN_PAGES } from './navLayout.js'
import { PAGE_NAMES, workspaceNavFor, navFor, workspaceNav } from '../shell.js'
import { buildModernNav, currentOf } from '../shell-modern/modernNav.js'
import { pageWhy } from './pageWhy.js'
import { featurePage } from './featuresControl.js'

const shared = { mode: 'shared', role: 'admin', org_wide: true, workspace_ui: true }
const localWs = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: true }
const localPlain = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: false }
const keysOf = sections => sections.flatMap(s => s.items.map(i => i.key))

test('coverage is one Govern row with one label and one path', () => {
  assert.deepEqual(NAV_GROUPS.find(g => g.id === 'govern').pages, ['guard', 'cost', 'audit', 'coverage', 'debug'])
  assert.equal(NAV_PAGES.coverage.label, 'Enforcement coverage')
  assert.deepEqual(NAV_PAGES.coverage.paths, ['/governance/coverage'])
  assert.equal(Object.values(ADMIN_PAGES).some(p => p.label.toLowerCase() === 'enforcement coverage'), false)
  assert.equal(keyOfPath('/governance/coverage'), 'coverage')
  assert.equal(groupOfPath('/governance/coverage/app_1').label, 'Govern')   // the detail page lights the one row
  assert.equal(PAGE_NAMES['/governance/coverage'], 'Enforcement coverage')
})

test('Classic and Modern list the row exactly once in every shape', () => {
  for (const [name, nav] of [['classic shared workspace', workspaceNav('ws_a')], ['classic local plain', navFor('dashboard', localPlain)]]) {
    assert.equal(keysOf(nav).filter(k => k === 'coverage').length, 1, name)
    const govern = nav.find(s => s.id === 'govern')
    assert.deepEqual(govern.items.map(i => i.key), ['guard', 'cost', 'audit', 'coverage', 'debug'], name)
  }
  for (const [name, inputs] of [
    ['modern shared', { wsNav: workspaceNavFor('ws_a', shared) }],
    ['modern local workspaces', { wsNav: workspaceNavFor('ws_default', localWs) }],
    ['modern local plain', { wsNav: navFor('dashboard', localPlain) }],
  ]) {
    const { groups, unmapped } = buildModernNav(inputs)
    const govern = groups.find(g => g.id === 'govern')
    assert.deepEqual(govern.items.map(i => i.key), ['guard', 'cost', 'audit', 'coverage', 'debug'], name)
    assert.deepEqual(govern.items.find(i => i.key === 'coverage').kids, [], `${name}: no sub-rows`)
    assert.deepEqual(unmapped, [], name)
  }
})

test('the application detail page keeps the one row current in Modern', () => {
  const { groups } = buildModernNav({ wsNav: workspaceNavFor('ws_a', shared) })
  assert.equal(currentOf(groups, '/w/ws_a/governance/coverage/app_1').item, 'coverage')
})

test('a switched-off feature lists no row (Classic and Modern); an older context without the flag still lists it', () => {
  for (const ctx of [{ ...shared, enforcement_coverage: false }, { ...localWs, enforcement_coverage: false }]) {
    assert.ok(!keysOf(workspaceNavFor('ws_a', ctx)).includes('coverage'))
    assert.ok(!buildModernNav({ wsNav: workspaceNavFor('ws_a', ctx) }).groups.flatMap(g => g.items).some(i => i.key === 'coverage'))
  }
  assert.ok(!keysOf(navFor('dashboard', { ...localPlain, enforcement_coverage: false })).includes('coverage'))
  assert.ok(keysOf(workspaceNavFor('ws_a', { ...shared, enforcement_coverage: true })).includes('coverage'))
  assert.ok(keysOf(workspaceNavFor('ws_a', shared)).includes('coverage'))
})

test('the page has a why sentence, also for the detail path', () => {
  assert.ok(pageWhy('/governance/coverage'))
  assert.ok(pageWhy('/w/ws_a/governance/coverage/app_1'))
})

test('Admin > Features links a switched-on feature to the page it owns, from the Rust map nav keys', () => {
  assert.deepEqual(featurePage({ nav: ['coverage'] }), { to: '/governance/coverage', label: 'Enforcement coverage' })
  assert.equal(featurePage({ nav: [] }), null)
  assert.equal(featurePage({}), null)
  assert.equal(featurePage({ nav: ['nope'] }), null)
})

test('App.jsx serves the list and the detail route', () => {
  const app = readFileSync(new URL('../App.jsx', import.meta.url), 'utf8')
  assert.ok(app.includes("['governance/coverage', <Coverage />]") && app.includes("['governance/coverage/:application', <Coverage />]"))
})
