// The navigation and vocabulary rules (ECO plan section 4, master plan section 9), as tests over the data every shell reads:
//   nav_labels_unique            one label per page; scope pairs named by scope; hub tab labels never equal another page's label
//   nav_single_sidebar_row       a page is ONE sidebar row in every shell and mode; in-page tabs are never rows
//   vocabulary_no_bare_registry  no user-facing string says bare "Registry" (the CapMesh registry is "CapMesh registry")
// Pure (node --test); the Rust mirror of the label rule is `role_caps::tests::nav_labels_unique`.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { NAV_PAGES, NAV_GROUPS, MENUS, ADMIN_PAGES, SCOPE_PAIRS, WORKSPACE_SETUP_KEYS } from './navLayout.js'
import { PAGE_NAMES, workspaceNav, workspaceNavFor, navFor, accountNav, accountNavFor, parseWsPath } from '../shell.js'
import { buildModernNav, STRUCTURE } from '../shell-modern/modernNav.js'
import { ROUTE_ALIASES, POST_PLAN_ALIASES, VOCAB_ALIASES } from './routeAliases.js'

const here = (rel) => fileURLToPath(new URL(rel, import.meta.url))
const shared = { mode: 'shared', role: 'admin', org_wide: true, workspace_ui: true }
const localWs = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: true }
const localPlain = { mode: 'local', role: 'admin', org_wide: true, workspace_ui: false }
const lc = (s) => String(s).trim().toLowerCase()

test('nav_labels_unique: no two pages share a label (nav pages and Admin console pages, case-insensitive)', () => {
  const all = [
    ...Object.entries(NAV_PAGES).map(([k, p]) => [`nav:${k}`, p.label]),
    ...Object.entries(ADMIN_PAGES).filter(([, p]) => !p.navKey).map(([k, p]) => [`admin:${k}`, p.label]),   // a navKey entry is a tab that stands for a dashboard page (its page label is the NAV_PAGES one)
  ]
  const seen = new Map()
  for (const [id, label] of all) {
    assert.ok(!seen.has(lc(label)), `"${label}" is the label of both ${seen.get(lc(label))} and ${id}`)
    seen.set(lc(label), id)
  }
})

test('nav_labels_unique: a page and its counterpart at another scope are named by scope', () => {
  for (const pair of SCOPE_PAIRS) {
    const a = NAV_PAGES[pair.workspace].label
    const b = ADMIN_PAGES[pair.organization].label
    assert.notEqual(lc(a), lc(b), `${pair.workspace}: the workspace and the organization page need different labels`)
    if (pair.named) { assert.ok(pair.reason, `${pair.workspace}: a pair named by its own words must say why`); continue }
    assert.match(a, /\(workspace\)$/, `${pair.workspace}: "${a}" lacks its scope`)
    assert.match(b, /\(organization\)$/, `${pair.organization}: "${b}" lacks its scope`)
  }
  // a scope suffix is only for a declared pair
  const paired = new Set(SCOPE_PAIRS.map(p => p.organization))
  for (const [k, p] of Object.entries(ADMIN_PAGES)) if (/\((organization|workspace)\)$/.test(p.label)) assert.ok(paired.has(k), `${k} carries a scope suffix but is in no SCOPE_PAIRS entry`)
})

test('nav_labels_unique: the page names (breadcrumbs, search, hub tabs) give two routes the same label only when one is an alias of the other', () => {
  const alias = new Map([...ROUTE_ALIASES, ...POST_PLAN_ALIASES, ...VOCAB_ALIASES].map(([f, t]) => [f, t]))
  // pages whose old label is kept on purpose, with the reason; every other duplicate fails
  const SAME_LABEL_ON_PURPOSE = {
    '/offline-eval/overview|/evaluation': 'the Evaluation tab of Quality and the old /evaluation URL (which opens the Results tab): the tab keeps the name its old page had',
    '/runs/traces|/traces': 'the Traces tab of Runs and the standalone /traces page are the same list of traces (the page stays, unchanged routes)',
    '/runs/lineage|/lineage': 'alias pair',
    '/connect|/connect/applications': '',
  }
  const byLabel = new Map()
  for (const [path, name] of Object.entries(PAGE_NAMES)) byLabel.set(lc(name), [...(byLabel.get(lc(name)) || []), path])
  const bad = []
  for (const [label, paths] of byLabel) {
    if (paths.length < 2) continue
    for (let i = 0; i < paths.length; i++) for (let j = i + 1; j < paths.length; j++) {
      const [x, y] = [paths[i], paths[j]]
      const related = alias.get(x) === y || alias.get(y) === x || alias.get(x) === alias.get(y) || `${x}|${y}` in SAME_LABEL_ON_PURPOSE || `${y}|${x}` in SAME_LABEL_ON_PURPOSE
      if (!related) bad.push(`"${label}": ${x} and ${y}`)
    }
  }
  assert.deepEqual(bad, [])
})

test('nav_labels_unique: a hub tab label never equals the label of a different page of the sidebar', () => {
  const navLabels = new Map([
    ...Object.values(NAV_PAGES).map(p => [lc(p.label), p.paths]),
    ...Object.values(ADMIN_PAGES).map(p => [lc(p.label), [p.shared, p.local, p.plain].filter(Boolean)]),
  ])
  const prefixes = ['/runs/', '/incidents/', '/debug/', '/quality/', '/offline-eval/', '/guard/', '/cost/', '/settings/audit/', '/connect/']
  for (const [path, name] of Object.entries(PAGE_NAMES)) {
    if (!prefixes.some(p => path.startsWith(p))) continue
    const own = navLabels.get(lc(name))
    if (own) assert.ok(own.includes(path), `the tab ${path} is called "${name}", the label of the page ${own.join(' or ')}`)
  }
})

// every sidebar shape the shells draw: the Modern groups (shared admin, local with workspaces, plain local) and the Classic sidebars
const modernShapes = () => [
  ['modern shared', buildModernNav({ wsNav: workspaceNavFor('ws_a', shared), acctNav: accountNav })],
  ['modern local workspaces', buildModernNav({ wsNav: workspaceNavFor('ws_default', localWs), acctNav: accountNavFor(localWs) })],
  ['modern local plain', buildModernNav({ wsNav: navFor('dashboard', localPlain), adminNav: navFor('admin', localPlain) })],
]
const classicShapes = () => [
  ['classic shared workspace', workspaceNav('ws_a')],
  ['classic local plain', navFor('dashboard', localPlain)],
  ['classic local plain admin', navFor('admin', localPlain)],
  ['classic account', accountNav],
]

test('nav_single_sidebar_row: Modern draws one row per page and no in-page tab as a row', () => {
  for (const [name, nav] of modernShapes()) {
    const rows = nav.groups.flatMap(g => g.items.flatMap(i => [{ to: i.to, label: i.label, key: i.key, top: true }, ...i.kids.map(k => ({ to: k.to, label: k.label, key: k.key }))]))
    const labels = rows.map(r => lc(r.label))
    assert.equal(new Set(labels).size, labels.length, `${name}: two sidebar rows share a label: ${labels.filter((l, i) => labels.indexOf(l) !== i)}`)
    const tos = rows.map(r => r.to)
    assert.equal(new Set(tos).size, tos.length, `${name}: two sidebar rows open the same page: ${tos.filter((t, i) => tos.indexOf(t) !== i)}`)
    const keys = rows.map(r => r.key).filter(Boolean)
    assert.equal(new Set(keys).size, keys.length, `${name}: a page key has two rows`)
    // an in-page tab (item.tabs) is never also a row
    const rowTos = new Set(tos)
    for (const g of nav.groups) for (const i of g.items) for (const t of i.tabs) assert.ok(!rowTos.has(t.to), `${name}: tab ${t.to} of ${i.key} is also a sidebar row`)
    // a hub page (one with tabs) has no sidebar kids of its own, except a menu that lists other pages (Runs > Compare runs)
    for (const g of nav.groups) for (const i of g.items) if (i.tabs.length) {
      const own = i.kids.filter(k => !MENUS[i.key] || !MENUS[i.key].includes(k.key))
      assert.equal(own.length, 0, `${name}: ${i.key} repeats its tabs as sidebar rows`)
    }
  }
})

test('nav_single_sidebar_row: Classic sidebars list each page once', () => {
  for (const [name, sections] of classicShapes()) {
    const items = sections.flatMap(s => s.items).filter(i => !i.hidden)
    const tos = items.map(i => i.to)
    assert.equal(new Set(tos).size, tos.length, `${name}: two rows open the same page`)
    const labels = items.map(i => lc(i.label))
    assert.equal(new Set(labels).size, labels.length, `${name}: two rows share a label: ${labels.filter((l, i) => labels.indexOf(l) !== i)}`)
  }
})

test('nav_single_sidebar_row: the Classic top strip lists areas only; Catalog is a row of the Dashboard sidebar (Explore), not a second path', async () => {
  const { areasFor, AREAS } = await import('../shell.js')
  assert.deepEqual(areasFor({ role: 'admin' }).map(a => a.id), ['dashboard', 'admin'])
  assert.ok(AREAS.find(a => a.id === 'catalog').strip === false)
  const explore = navFor('dashboard', localPlain).flatMap(s => s.items).find(i => i.key === 'explore')
  assert.ok(explore && explore.to === '/context-catalog' && explore.label === NAV_PAGES.explore.label)
})

test('nav_single_sidebar_row: every page key belongs to exactly one group and one structure row; menus list real pages once', () => {
  const inGroups = NAV_GROUPS.flatMap(g => g.pages)
  assert.equal(new Set(inGroups).size, inGroups.length)
  assert.deepEqual([...inGroups, ...WORKSPACE_SETUP_KEYS].sort(), Object.keys(NAV_PAGES).sort(), 'the workspace configuration pages are the only pages with no group')
  const rows = STRUCTURE.flatMap(g => g.items.map(i => i.key))
  assert.deepEqual([...rows].sort(), [...inGroups].sort())
  // every workspace configuration page is a tab of exactly one Admin row, in every mode that has the page
  for (const k of WORKSPACE_SETUP_KEYS) assert.equal(Object.values(ADMIN_PAGES).filter(p => p.navKey === k).length, 1, `${k}: one Admin tab`)
  const children = Object.values(MENUS).flat()
  assert.equal(new Set(children).size, children.length, 'a page is the child of one menu only')
})

// ---- vocabulary ----

// Strip comments, then read the string literals of a source file.
const literals = (file) => {
  const src = readFileSync(here(file), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '').replace(/(^|[^:'"`])\/\/.*$/gm, '$1')
  return [...src.matchAll(/'((?:[^'\\\n]|\\.)*)'|"((?:[^"\\\n]|\\.)*)"|`((?:[^`\\]|\\.)*)`/g)].map(m => m[1] ?? m[2] ?? m[3] ?? '')
}
const BARE_REGISTRY = /(?<![-\w/.])registry(?![-\w/.])/i

test('vocabulary_no_bare_registry: the label and text tables say CapMesh registry, Tool directory, Agent directory or Catalog, never bare Registry', () => {
  const files = ['./navLayout.js', './adminLayout.js', './pageWhy.js', './capmesh.js', './connectLabels.js', '../shell.js', '../pages/account/Capabilities.jsx', '../pages/account/Tools.jsx', '../pages/account/Agents.jsx']
  const bad = []
  for (const f of files) for (const text of literals(f)) {
    if (/^[a-z0-9_.:\/-]+$/.test(text)) continue   // an id, a route or a key (tab id 'registry'), not text a person reads
    for (const m of text.matchAll(new RegExp(BARE_REGISTRY, 'gi'))) {
      const before = text.slice(0, m.index)
      if (/capmesh\s+$/i.test(before)) continue
      bad.push(`${f}: "${text.slice(0, 90)}"`)
    }
  }
  assert.deepEqual(bad, [])
})

test('vocabulary_no_bare_registry: the renamed pages use the product words', () => {
  assert.equal(ADMIN_PAGES.capabilities.label, 'CapMesh registry')
  assert.equal(ADMIN_PAGES.collections.label, 'Catalog settings')
  assert.equal(ADMIN_PAGES.connectors.label, 'Data connectors')
  assert.equal(PAGE_NAMES['/admin'], 'Admin home')
  assert.equal(PAGE_NAMES['/offline-eval/runs'], 'Compare evaluated runs')
  assert.equal(PAGE_NAMES['/runs/compare'], 'Compare runs')
  // the page keeps its route; the words changed, the URL did not
  assert.equal(ADMIN_PAGES.capabilities.shared, '/account/capabilities')
  assert.equal(ADMIN_PAGES.collections.shared, '/account/catalogs')
  assert.equal(ADMIN_PAGES.connectors.shared, '/account/connectors')
  // role-view page keys are unchanged
  assert.deepEqual(Object.keys(NAV_PAGES), ['overview', 'control-tower', 'runs', 'incidents', 'debug', 'quality', 'offline-eval', 'compare', 'guard', 'cost', 'audit', 'coverage', 'connect', 'applications', 'explore', 'agents', 'tools', 'projects', 'settings', 'account'])   // 'coverage' added (track G-D): Govern, one row; the other keys are unchanged
  assert.ok(parseWsPath('/w/x/tools'))
})

// ---- the reach matrix: page x where it is reachable (sidebar row, in-page tab, palette) ----
// Rule 2 + 5: a sidebar row never repeats an in-page tab of ANOTHER row's page. The tabs are read from the hub sources (the tabs a page draws),
// so a tab added to a hub that a row already points at fails here.
const HUBS = [['Runs', 'runs', '/runs'], ['Incidents', 'incidents', '/incidents'], ['Debug', 'debug', '/debug'], ['Quality', 'quality', '/quality'], ['OfflineEval', 'offline-eval', '/offline-eval'], ['Safety', 'guard', '/guard'],
  ['Cost', 'cost', '/cost'], ['Audit', 'audit', '/settings/audit'], ['Connect', 'connect', '/connect']]
const DEFAULT_TAB = { runs: 'list', incidents: 'open', debug: 'held', quality: 'dashboard', 'offline-eval': 'overview', guard: 'guard', cost: 'overview', audit: 'changes', connect: 'connect' }
// tab paths that are also a sidebar row ON PURPOSE, with the owner's reason; every other overlap fails
const TAB_ROW_ON_PURPOSE = {}   // D7 (Applications as a Build sidebar child) ended when the Build group was dissolved: Applications is a tab of the Admin Workspaces row, never a sidebar row
export function hubTabPaths() {
  const out = new Map()   // path -> hub row key
  for (const [file, key, base] of HUBS) {
    const src = readFileSync(here(`../pages/hubs/${file === 'Safety' ? 'Safety' : file}Hub.jsx`), 'utf8')
    for (const m of src.matchAll(/(?:\{ id: |\btab\()'([a-z0-9-]+)'/g)) if (m[1] !== DEFAULT_TAB[key]) out.set(`${base}/${m[1]}`, key)
  }
  for (const i of STRUCTURE.flatMap(g => g.items)) for (const t of i.tabs) out.set(t.path, i.key)
  return out
}
const wsTail = (to) => { const w = parseWsPath(to); return w ? w.tail : to }

test('reach matrix: no sidebar row (Modern item or child, Classic row) is also an in-page tab of another row\'s page', () => {
  const tabs = hubTabPaths()
  assert.ok(tabs.get('/runs/compare') === 'runs' && tabs.get('/debug/setup') === 'debug' && tabs.size > 25, `parsed ${tabs.size} tabs`)
  const rowsOf = []
  for (const [name, nav] of modernShapes()) for (const g of nav.groups) for (const i of g.items) {
    rowsOf.push([name, i.key, i.to], ...i.kids.filter(k => k.key).map(k => [name, k.key, k.to]))
  }
  const ctxs = [shared, localWs, localPlain]
  for (const c of ctxs) for (const s of [...workspaceNavFor('ws_a', c), ...navFor('dashboard', c)]) for (const i of s.items) rowsOf.push([`classic ${c.mode}`, i.key, i.to])
  const bad = []
  for (const [name, key, to] of rowsOf) {
    const owner = tabs.get(wsTail(to))
    if (owner && owner !== key && !(wsTail(to) in TAB_ROW_ON_PURPOSE)) bad.push(`${name}: the row ${key} (${to}) is also a tab of ${owner}`)
  }
  assert.deepEqual([...new Set(bad)], [])
  for (const [path, why] of Object.entries(TAB_ROW_ON_PURPOSE)) assert.ok(tabs.has(path) && why.length > 20, `${path}: stale exception`)
})

test('reach matrix: Compare runs is a view of runs, not a row; Debug is a Govern row; Compare runs stays reachable by URL, tab and palette', () => {
  for (const [name, nav] of modernShapes().slice(0, 2)) {
    const rows = nav.groups.flatMap(g => g.items)
    assert.ok(!rows.some(i => i.key === 'compare'), `${name}: a top-level Compare runs row`)
    assert.ok(nav.groups.find(g => g.id === 'govern').items.some(i => i.key === 'debug'), `${name}: Debug is a Govern row`)
    assert.deepEqual(rows.find(i => i.key === 'runs').kids, [], `${name}: Runs holds no child rows`)
    assert.ok(rows.find(i => i.key === 'runs').tabs.some(t => /\/runs\/compare$/.test(t.to)), `${name}: the Compare tab of Runs`)
  }
  assert.equal(PAGE_NAMES['/runs/compare'], 'Compare runs')
  assert.equal(PAGE_NAMES['/offline-eval/runs'], 'Compare evaluated runs')
})

test('the organization-level rows say their level and point to the tree tabs; Catalogs says what a catalog is', () => {
  const tree = 'Department and workspace views are tabs of each node in the Organization tree'
  assert.equal(ADMIN_PAGES['org-monitor'].label, 'Control tower')
  assert.equal(ADMIN_PAGES.cost.label, 'Cost and budgets')
  for (const k of ['org-monitor', 'cost']) assert.ok(ADMIN_PAGES[k].about.includes(tree), k)
  assert.equal(ADMIN_PAGES['org-monitor'].shared, '/account/monitor')   // URLs unchanged
  assert.equal(ADMIN_PAGES.cost.shared, '/account/cost')
  assert.ok(ADMIN_PAGES.collections.about.startsWith('Who administers catalogs, which workspaces may use which assets, and default policies.'))
  assert.equal(ADMIN_PAGES.collections.aboutLink.to, '/context-catalog')   // browsing lives in Context catalog
})
