import test from 'node:test'
import assert from 'node:assert/strict'
import { NAV_GROUPS, NAV_PAGES, groupOfPath, groupOfKey, keyOfPath, CARVED, WORKSPACE_SETUP_KEYS } from './navLayout.js'
import { NAV, accountNav, accountNavFor, navFor, searchPages, workspaceNavFor, PAGE_NAMES } from '../shell.js'
import { buildModernNav, paletteRows } from '../shell-modern/modernNav.js'

const shared = { mode: 'shared', role: 'admin', org_wide: true, workspace_ui: true }
const localWs = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: true }
const localPlain = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: false }
const MAX_VISIBLE = 7
const MIN_VISIBLE = 4

// every nav shape the app draws, as [name, classic sections, modern nav]
const shapes = () => [
  ['shared workspace', workspaceNavFor('ws_a', shared), buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav })],
  ['local with workspaces', workspaceNavFor('ws_default', localWs), buildModernNav({ wsNav: workspaceNavFor('ws_default', localWs), acctNav: accountNavFor(localWs) })],
  ['local plain', navFor('dashboard', localPlain), buildModernNav({ wsNav: navFor('dashboard', localPlain), catalogTo: '/context-catalog', adminNav: navFor('admin', localPlain) })],
]

test('every page key sits in exactly one group, and every page has a canonical label and a path list', () => {
  const placed = NAV_GROUPS.flatMap(g => g.pages)
  assert.equal(new Set(placed).size, placed.length, 'a page is listed under two groups')
  // the workspace configuration pages (Connect, Applications, Agents, Projects) have no group: they are tabs of the Admin console's Workspaces row
  assert.deepEqual([...placed, ...WORKSPACE_SETUP_KEYS].sort(), Object.keys(NAV_PAGES).sort(), 'a page has no group, or a group names an unknown page')
  assert.ok(!NAV_GROUPS.some(g => g.label === 'Build' || g.id === 'connect'), 'the Build group is dissolved')
  assert.deepEqual(NAV_GROUPS.map(g => g.label), ['Observe', 'Evaluate', 'Govern', 'Context catalog', 'Admin'])
  assert.deepEqual(NAV_GROUPS.find(g => g.id === 'observe').pages, ['overview', 'connect', 'runs', 'compare', 'incidents'], 'Observe is Overview, Connect an agent, Runs, Compare, Incidents (Connect added 2026-12 for every role)')
  assert.deepEqual(NAV_GROUPS.find(g => g.id === 'govern').pages.slice(-1), ['debug'], 'Debug is a Govern row')
  assert.ok(NAV_GROUPS.find(g => g.id === 'context-catalog').pages.includes('control-tower'), 'the Control tower is a Context catalog row')
  for (const k of placed) assert.ok(NAV_PAGES[k].label && Array.isArray(NAV_PAGES[k].paths), k)
  const labels = Object.values(NAV_PAGES).map(p => p.label)
  assert.equal(new Set(labels).size, labels.length, 'two pages share a label')
  // no page label repeats a group label a console never repeats its group (Admin inside Admin)
  assert.deepEqual(labels.filter(l => NAV_GROUPS.some(g => g.label === l)), [])
})

test('each page appears in exactly one group in the Classic sidebars and in the modern shell', () => {
  for (const [name, classic, modern] of shapes()) {
    const cPaths = classic.flatMap(s => s.items.map(i => i.to))
    assert.equal(new Set(cPaths).size, cPaths.length, `${name}: classic lists a page twice`)
    const mKeys = modern.groups.flatMap(g => g.items.map(i => i.key))
    assert.equal(new Set(mKeys).size, mKeys.length, `${name}: modern lists a page twice`)
    const mTos = modern.groups.flatMap(g => g.items.map(i => i.to))
    assert.equal(new Set(mTos).size, mTos.length, `${name}: modern lists a destination twice`)
    for (const s of classic) for (const i of s.items) assert.equal(groupOfKey(i.key).label, s.section, `${name}: ${i.label} is in the wrong classic group`)
    for (const g of modern.groups) for (const i of g.items) assert.equal(groupOfKey(i.key).label, g.label, `${name}: ${i.label} is in the wrong modern group`)
  }
})

test('group sizes: 4-7 visible rows, or fewer only where the group is marked to grow (a console group or a planned one)', () => {
  const [a, b] = shapes()
  for (const [name, classic, modern] of [a, b]) {
    const kinds = [['classic', classic.map(s => ({ label: s.section, n: s.items.length }))], ['modern', modern.groups.map(g => ({ label: g.label, n: g.items.reduce((t, i) => t + (Math.max(1, i.kids.filter(k => k.key && k.key !== i.key).length)), 0) }))]]
    for (const [kind, groups] of kinds) {
      for (const g of groups) {
        const def = NAV_GROUPS.find(x => x.label === g.label)
        assert.ok(g.n <= MAX_VISIBLE, `${name} ${kind}: ${g.label} has ${g.n} rows`)
        assert.ok(g.n >= MIN_VISIBLE || (def.grows && def.grows.length), `${name} ${kind}: ${g.label} has only ${g.n} rows and is not marked to grow`)
      }
    }
  }
  // the local plain sidebar has no workspace pages, so its groups are thinner, but never above the maximum
  for (const s of navFor('dashboard', localPlain)) assert.ok(s.items.length <= MAX_VISIBLE, s.section)
  // the Account console: 3-7 rows per group, each page once
  for (const s of accountNav.filter(x => x.section)) assert.ok(s.items.length >= (s.section === 'Organization' ? 2 : 3) && s.items.length <= MAX_VISIBLE, `${s.section}: ${s.items.length}`)  // Organization: its heading opens the tree
  for (const s of accountNavFor(localWs).filter(x => x.section)) assert.ok(s.items.length >= (s.section === 'Organization' ? 2 : 3) && s.items.length <= MAX_VISIBLE, `local ${s.section}: ${s.items.length}`)
})

test('Classic and modern agree: for every page both list, the same group and the same label, in layout order', () => {
  for (const [name, classic, modern] of shapes()) {
    const c = classic.flatMap(s => s.items.map(i => [s.section, i.key, i.label]))
    const m = modern.groups.flatMap(g => g.items.flatMap(i => [[g.label, i.key, i.label], ...i.kids.filter(k => k.key && k.key !== i.key).map(k => [g.label, k.key, k.label])]))
    for (const row of c) {
      const twin = m.find(r => r[1] === row[1])
      assert.ok(twin, `${name}: ${row[2]} is in Classic but not in modern`)
      assert.deepEqual(twin, row, `${name}: ${row[2]} differs between Classic and modern`)
    }
    assert.deepEqual(modern.unmapped, [], `${name}: a classic row the modern shell leaves out`)
    for (const g of modern.groups) {
      const order = NAV_GROUPS.find(x => x.id === g.id).pages
      const idx = g.items.map(i => order.indexOf(i.key))
      assert.deepEqual(idx, [...idx].sort((p, q) => p - q), `${name}: ${g.label} is out of order`)
    }
  }
})

test('one canonical label per page: the nav names match the page names the breadcrumbs and the search use', () => {
  assert.equal(PAGE_NAMES['/guard'], NAV_PAGES.guard.label)
  assert.equal(PAGE_NAMES['/cost'], NAV_PAGES.cost.label)
  assert.equal(PAGE_NAMES['/quality'], NAV_PAGES.quality.label)
  assert.equal(PAGE_NAMES['/runs/compare'], NAV_PAGES.compare.label)
  assert.equal(PAGE_NAMES['/control-tower'], NAV_PAGES['control-tower'].label)
  assert.equal(PAGE_NAMES['/settings/audit'], NAV_PAGES.audit.label)
  // the Runs sub-pages are short (no "Traces in Runs", "Explore views of a run", "Runs heatmap")
  for (const p of ['/runs/heatmap', '/runs/topology', '/runs/lineage', '/runs/traces', '/runs/explore']) assert.ok(PAGE_NAMES[p].split(' ').length <= 2, p)
  // the same page is never "Cost" in one shell and "Cost and savings" in the other
  const modernLabels = shapes().flatMap(([, , m]) => m.groups.flatMap(g => g.items.map(i => i.label)))
  for (const bad of ['Cost', 'Monitor', 'Catalog explorer', 'Admin']) assert.ok(!modernLabels.includes(bad), bad)
})

test('the page search (Classic palette) and the modern palette name a page by the same group', () => {
  for (const [q, group] of [['Safety', 'Govern'], ['Cost and savings', 'Govern'], ['Quality', 'Evaluate'], ['Compare runs', 'Observe'], ['Heatmap', 'Observe'], ['Applications', 'Admin'], ['Debug', 'Govern'], ['Actions', 'Context catalog'], ['Workspace settings', 'Admin']]) {
    const hit = searchPages(q, { isAdmin: true, limit: 50 }).find(r => r.label === q)
    assert.ok(hit, q)
    assert.equal(hit.sub, group, q)
  }
  const rows = paletteRows(shapes()[0][2].groups)
  assert.ok(rows.some(r => r.label === 'Govern / Cost and savings'))
  assert.ok(rows.some(r => r.label === 'Observe / Runs / Compare runs'))
  assert.ok(rows.some(r => r.label === 'Observe / Runs / Heatmap'))
})

test('groupOfPath and carve-outs: the longest owning page wins; Compare runs is a Runs tab (nothing carved out of Runs), Audit is carved out of Settings', () => {
  assert.equal(groupOfPath('/runs').label, 'Observe')
  assert.equal(groupOfPath('/runs/abc123').label, 'Observe')
  assert.equal(groupOfPath('/runs/compare').label, 'Observe')
  assert.equal(groupOfPath('/settings/audit/changes').label, 'Govern')
  assert.equal(groupOfPath('/settings/privacy').label, 'Admin')
  assert.equal(groupOfPath('/connect/applications').label, 'Admin', 'workspace configuration is Admin (a tab of Workspaces)')
  assert.equal(groupOfPath('/tools').label, 'Context catalog')
  assert.equal(groupOfPath('/').key, 'overview')
  assert.equal(groupOfPath('/nowhere'), null)
  assert.equal(keyOfPath('/monitor'), 'control-tower')
  assert.equal(CARVED['/runs'], undefined, 'Compare runs is an in-page tab of Runs: no row, so nothing is carved out of Runs')
  assert.equal(groupOfPath('/debug/setup').label, 'Govern', 'Debug is a Govern row; its Setup page is also an Admin console row')
  assert.equal(groupOfPath('/control-tower').label, 'Context catalog')
})

test('role views: a viewer who is not org-wide keeps every row (org-wide ones disabled with the reason); the consoles are offered to admins only', () => {
  const limited = { mode: 'shared', role: 'viewer', org_wide: false, workspace_ui: true }
  const labelsOf = (sections) => sections.flatMap(s => s.items.map(i => i.label))
  assert.deepEqual(labelsOf(navFor('dashboard', limited)), labelsOf(navFor('dashboard', { ...limited, role: 'admin', org_wide: true })), 'same rows, different enabled state')
  const noAdmin = buildModernNav({ wsNav: workspaceNavFor('ws_a', limited), acctNav: null })
  assert.ok(!noAdmin.groups.flatMap(g => g.items).some(i => i.key === 'account'))
  assert.equal(NAV.dashboard.length, 5)
})

test('Offline evaluation is its own page in the Evaluate group, next to Quality; Quality keeps only what is observed', () => {
  assert.deepEqual(NAV_GROUPS.find(g => g.id === 'evaluate').pages, ['quality', 'offline-eval'])
  assert.equal(NAV_PAGES['offline-eval'].label, 'Offline evaluation')
  assert.deepEqual(NAV_PAGES['offline-eval'].paths, ['/offline-eval'])
  assert.equal(groupOfKey('offline-eval').label, 'Evaluate')
  for (const p of ['/offline-eval', '/offline-eval/setups']) assert.equal(groupOfPath(p).key, 'offline-eval', p)
  assert.equal(groupOfPath('/quality/checks').key, 'quality')
})
