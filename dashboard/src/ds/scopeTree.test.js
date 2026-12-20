import test from 'node:test'
import assert from 'node:assert/strict'
import { bigNodes, sampleGroups, sampleNodes } from './scopeTree.fixtures.js'
import { buildRows, buildTree, canHideNode, chipNodes, collapseOthers, completeOrder, countLine, defaultCtx, focusKids, hiddenVia, isTrivial, mergeTree, nodeMatches, selectNode, sortKids, visibleKids } from './scopeTree.js'
import { groupRowsOf, pagesForFolder } from './folderPages.js'

const rowsOf = (tree, ctx) => buildRows(tree, ctx, { pagesFor: (n) => pagesForFolder(sampleGroups(), ctx.tab, n.kind), groupRowsOf })
const start = (tree, id = 'org') => selectNode(tree, { ...defaultCtx(), page: 'overview', open: new Set(['org']) }, id)
const findRow = (row, id) => { if (!row) return null; if (row.id === id) return row; for (const c of row.children || []) { const r = findRow(c, id); if (r) return r } return null }
const names = (row) => (row.children.find(c => c.type === 'kids') || { children: [] }).children.filter(c => c.type === 'node').map(c => c.id)

test('buildTree keeps org, departments and workspaces, links parents and children, rolls badges up', () => {
  const t = buildTree([...sampleNodes(), { id: 'grp:x', kind: 'group', name: 'Agents', parent_id: 'eng-prod' }])
  assert.equal(t.rootId, 'org')
  assert.equal(t.byId['grp:x'], undefined)
  assert.deepEqual(t.byId.org.kids.sort(), ['default', 'eng', 'fin', 'sup'])
  assert.equal(t.byId.eng.issues, 1)
  assert.equal(t.byId['eng-prod'].wsCount, 1)
  assert.equal(t.byId.org.wsCount, 5)
})

test('a crumb (an ancestor the person may not open) is a container, not openable', () => {
  const nodes = sampleNodes().map(n => (n.id === 'org' ? { ...n, breadcrumb: true, selectable: false } : n))
  assert.equal(buildTree(nodes).byId.org.canOpen, false)
})

test('sorting: name, spend, issues and custom (saved order first, the rest by name)', () => {
  const t = buildTree(sampleNodes())
  const kids = t.byId.org.kids
  assert.deepEqual(sortKids(t, 'org', kids, { ...defaultCtx() }), ['default', 'sup', 'eng', 'fin'].sort((a, b) => t.byId[a].name.localeCompare(t.byId[b].name)))
  assert.equal(sortKids(t, 'org', kids, { ...defaultCtx(), sortBy: 'spend' })[0], 'eng')
  assert.equal(sortKids(t, 'org', kids, { ...defaultCtx(), sortBy: 'issues' })[0], 'eng')
  assert.deepEqual(sortKids(t, 'org', kids, { ...defaultCtx(), sortBy: 'custom', order: { org: ['fin', 'default'] } }).slice(0, 2), ['fin', 'default'])
})

test('hide inheritance: hiding a folder hides everything inside it; unhiding the parent leaves a separately hidden child hidden', () => {
  const t = buildTree(sampleNodes())
  const hidden = new Set(['n:eng'])
  assert.equal(hiddenVia(t, hidden, 'eng-prod').id, 'eng')
  assert.equal(hiddenVia(t, hidden, 'fin'), null)
  const ctx = { ...defaultCtx(), hidden }
  assert.equal(nodeMatches(t, 'eng-prod', ctx), false)
  assert.equal(nodeMatches(t, 'eng-prod', { ...ctx, showHidden: true }), true)
  const both = new Set(['n:eng', 'n:eng-dev'])
  both.delete('n:eng')
  assert.equal(hiddenVia(t, both, 'eng-dev').id, 'eng-dev')
  assert.equal(hiddenVia(t, both, 'eng-prod'), null)
})

test('the organization and the folder you are in (or under) cannot be hidden', () => {
  const t = buildTree(sampleNodes())
  assert.equal(canHideNode(t, 'org', 'eng-prod'), false)
  assert.equal(canHideNode(t, 'eng', 'eng-prod'), false)
  assert.equal(canHideNode(t, 'eng-prod', 'eng-prod'), false)
  assert.equal(canHideNode(t, 'fin', 'eng-prod'), true)
})

test('hidden folders vanish from rows, search hits and chips; the eye shows them flagged hidden', () => {
  const t = buildTree(sampleNodes())
  let ctx = { ...start(t), open: new Set(['org', 'org|kids']), hidden: new Set(['n:fin']) }
  assert.ok(!names(rowsOf(t, ctx)).includes('fin'))
  assert.deepEqual(chipNodes(t, ['finance-reports', 'eng-dev'], ctx).map(n => n.id), ['eng-dev'])
  assert.equal(nodeMatches(t, 'finance-reports', { ...ctx, q: 'finance' }), false)
  ctx = { ...ctx, showHidden: true }
  const fin = rowsOf(t, ctx).children.find(c => c.type === 'kids').children.find(c => c.id === 'fin')
  assert.equal(fin.hidden, true)
})

test('focus the branch: below the organization only the path to the current folder stays, with "Show N others"', () => {
  const t = buildTree(sampleNodes())
  const ctx = selectNode(t, start(t), 'eng-prod')
  const row = rowsOf(t, ctx)
  const kids = row.children.find(c => c.type === 'kids')
  assert.deepEqual(kids.children.filter(c => c.type === 'node').map(c => c.id), ['eng'])
  const others = kids.children.find(c => c.type === 'others')
  assert.equal(others.label, 'Show 3 others in Acme Corp')
  // opening them all
  const all = rowsOf(t, { ...ctx, open: new Set([...ctx.open, 'org|all']) }).children.find(c => c.type === 'kids')
  assert.equal(all.children.filter(c => c.type === 'node').length, 4)
  assert.equal(all.children.find(c => c.type === 'others').label, 'Show only the current branch')
})

test('selecting the organization collapses everything below it', () => {
  const t = buildTree(sampleNodes())
  let ctx = selectNode(t, start(t), 'eng-prod')
  ctx = selectNode(t, ctx, 'org')
  assert.equal(ctx.open.has('eng'), false)
  assert.equal(ctx.open.has('eng|kids'), false)
  assert.equal(ctx.open.has('org'), true)
})

test('search and filters always show every match and open the parents', () => {
  const t = buildTree(sampleNodes())
  const ctx = { ...selectNode(t, start(t), 'eng-prod'), q: 'finance' }
  const kids = rowsOf(t, ctx).children.find(c => c.type === 'kids')
  assert.deepEqual(kids.children.map(c => c.id), ['fin'])
  assert.deepEqual(kids.children[0].children.find(c => c.type === 'kids').children.map(c => c.id), ['finance-forecast', 'finance-reports'])
  assert.equal(countLine(t, ctx), 'Showing 2 of 6 workspaces')
  assert.equal(countLine(t, defaultCtx()), '6 workspaces')
})

test('filters: needs attention, starred, spend threshold, in department', () => {
  const t = buildTree(sampleNodes())
  const ws = (c) => Object.values(t.byId).filter(n => n.kind === 'workspace' && nodeMatches(t, n.id, c)).map(n => n.id)
  assert.deepEqual(ws({ ...defaultCtx(), showF: 'issues' }), ['eng-prod'])
  assert.deepEqual(ws({ ...defaultCtx(), showF: 'starred', stars: new Set(['default']) }), ['default'])
  assert.deepEqual(ws({ ...defaultCtx(), showF: 'spend', spendMin: 4 }).sort(), ['eng-prod', 'support-bot'])
  assert.deepEqual(ws({ ...defaultCtx(), deptF: 'fin' }).sort(), ['finance-forecast', 'finance-reports'])
})

test('paging: 15 children, then Show 15 more; a search shows up to 40 and asks to refine', () => {
  const t = buildTree(bigNodes())
  let ctx = selectNode(t, start(t), 'd0')
  ctx = { ...ctx, open: new Set([...ctx.open, 'd0|kids']) }
  const dept = findRow(rowsOf(t, ctx), 'd0')
  assert.ok(dept)
  const kids = dept.children.find(c => c.type === 'kids')
  assert.equal(kids.children.filter(c => c.type === 'node').length, 12)
  // org level: 8 departments fit in one page; push the page size down by choosing a department with more kids
  ctx = { ...defaultCtx(), open: new Set(['org', 'org|kids']), cur: 'org', page: 'overview', q: 'ws' }
  const hits = rowsOf(t, ctx).children.find(c => c.type === 'kids').children
  assert.equal(hits.length, 8)
  const big = buildTree(Array.from({ length: 40 }, (_, i) => ({ id: `x${i}`, kind: 'workspace', name: `x-${String(i).padStart(2, '0')}`, parent_id: 'org', selectable: true })).concat([{ id: 'org', kind: 'org', name: 'O', parent_id: null, selectable: true }]))
  const bctx = { ...defaultCtx(), cur: 'org', page: 'overview', open: new Set(['org', 'org|kids']) }
  const k = rowsOf(big, bctx).children.find(c => c.type === 'kids')
  assert.equal(k.children.filter(c => c.type === 'node').length, 15)
  assert.equal(k.children.at(-1).label, 'Show 15 more (25 hidden)')
  const k2 = rowsOf(big, { ...bctx, shown: { org: 30 } }).children.find(c => c.type === 'kids')
  assert.equal(k2.children.at(-1).label, 'Show 10 more (10 hidden)')
})

test('red dot: issues roll up to every ancestor', () => {
  const t = buildTree(bigNodes())
  assert.equal(t.byId.w3_05, undefined)
  assert.equal(t.byId['w3-05'].issues, 1)
})

test('only the selected folder shows pages; compact: the current group and in it the current page, "Show N more groups"', () => {
  const t = buildTree(sampleNodes())
  const ctx = selectNode(t, start(t), 'eng-prod')
  const row = findRow(rowsOf(t, ctx), 'eng-prod')
  const g = row.children.filter(c => c.type === 'group')
  assert.equal(g.length, 1)
  assert.equal(g[0].label, 'Observe')
  assert.deepEqual(g[0].items.map(i => i.pageId), ['overview'])
  assert.equal(row.children.find(c => c.type === 'more-groups').label, 'Show 3 more groups')
  // other folders are plain rows: no pages
  const eng = rowsOf(t, { ...ctx, open: new Set([...ctx.open, 'org|kids', 'eng', 'eng|kids']) }).children.find(c => c.type === 'kids').children.find(c => c.id === 'eng')
  assert.equal(eng.children.some(c => c.type === 'group'), false)
})

test('clicking a group header opens all its pages; "Show N more groups" reveals the rest', () => {
  const t = buildTree(sampleNodes())
  let ctx = selectNode(t, start(t), 'eng-prod')
  const g = findRow(rowsOf(t, { ...ctx, open: new Set([...ctx.open, 'eng-prod|observe']) }), 'eng-prod').children.find(c => c.type === 'group')
  assert.deepEqual(g.items.map(i => i.pageId), ['overview', 'runs', 'incidents', 'control-tower', 'debug'])
  const all = findRow(rowsOf(t, { ...ctx, open: new Set([...ctx.open, 'eng-prod|groups']) }), 'eng-prod')
  assert.equal(all.children.filter(c => c.type === 'group').length, 4)
  assert.equal(all.children.find(c => c.type === 'more-groups').label, 'Show fewer groups')
})

test('which page shows at which level: Control tower and Debug are workspace-only; sums are marked above a workspace', () => {
  const t = buildTree(sampleNodes())
  const open = (id) => { const c = selectNode(t, start(t), id); return rowsOf(t, { ...c, open: new Set([...c.open, `${id}|observe`]) }) }
  const dept = (() => { const c = selectNode(t, start(t), 'eng'); const r = rowsOf(t, { ...c, open: new Set([...c.open, 'org|kids', 'eng|observe']) }); return r.children.find(x => x.type === 'kids').children.find(x => x.id === 'eng').children.find(x => x.type === 'group') })()
  assert.deepEqual(dept.items.map(i => i.pageId), ['overview', 'runs', 'incidents'])
  assert.equal(dept.items[0].sum, true)
  const org = open('org').children.find(c => c.type === 'group')
  assert.equal(org.items.some(i => i.pageId === 'debug'), false)
  const ws = (() => { const c = selectNode(t, start(t), 'eng-prod'); return rowsOf(t, { ...c, open: new Set([...c.open, 'org|kids', 'eng|kids', 'eng', 'eng-prod|observe']) }) })()
  const wsG = ws.children.find(x => x.type === 'kids').children.find(x => x.id === 'eng').children.find(x => x.type === 'kids').children.find(x => x.id === 'eng-prod').children.find(x => x.type === 'group')
  assert.deepEqual(wsG.items.map(i => i.pageId), ['overview', 'runs', 'incidents', 'control-tower', 'debug'])
  assert.equal(wsG.items[0].sum, false)
})

test('hidden pages and groups leave the list; the eye shows them dimmed with their key', () => {
  const t = buildTree(sampleNodes())
  const base = selectNode(t, start(t), 'eng-prod')
  const ctx = { ...base, open: new Set([...base.open, 'eng-prod|observe']), hidden: new Set(['p:ws|runs', 'g:ws|govern']) }
  const g = findRow(rowsOf(t, ctx), 'eng-prod').children.filter(c => c.type === 'group')
  assert.deepEqual(g[0].items.map(i => i.pageId), ['overview', 'incidents', 'control-tower', 'debug'])
  assert.equal(findRow(rowsOf(t, ctx), 'eng-prod').children.find(c => c.type === 'more-groups').label, 'Show 2 more groups')
  const shown = findRow(rowsOf(t, { ...ctx, showHidden: true, open: new Set([...ctx.open, 'eng-prod|groups']) }), 'eng-prod').children.filter(c => c.type === 'group')
  assert.equal(shown.find(x => x.groupId === 'govern').hidden, true)
  assert.equal(shown[0].items.find(i => i.pageId === 'runs').hidden, true)
  assert.equal(shown[0].items.find(i => i.pageId === 'runs').hiddenKey, 'p:ws|runs')
})

test('custom page order applies inside an opened group', () => {
  const t = buildTree(sampleNodes())
  const base = selectNode(t, start(t), 'eng-prod')
  const ctx = { ...base, open: new Set([...base.open, 'eng-prod|observe']), pageOrder: { 'g:ws|observe': ['debug', 'runs'] } }
  assert.deepEqual(findRow(rowsOf(t, ctx), 'eng-prod').children.find(c => c.type === 'group').items.map(i => i.pageId).slice(0, 3), ['debug', 'runs', 'overview'])
})

test('reorder: the visible siblings are moved and the hidden ones keep their place at the end', () => {
  const t = buildTree(sampleNodes())
  const ctx = { ...defaultCtx(), hidden: new Set(['n:sup']), sortBy: 'name' }
  const vis = visibleKids(t, 'org', ctx)
  assert.ok(!vis.includes('sup'))
  const next = completeOrder(t, 'org', ctx, [vis[2], vis[0], vis[1]])
  assert.deepEqual(next, [vis[2], vis[0], vis[1], 'sup'])
})

test('collapse everything else keeps only the path to the folder', () => {
  const t = buildTree(sampleNodes())
  const ctx = collapseOthers(t, { ...defaultCtx(), open: new Set(['org', 'fin', 'fin|kids', 'eng']) }, 'eng-prod')
  assert.deepEqual([...ctx.open].sort(), ['eng', 'eng-prod', 'eng|kids', 'org', 'org|kids'])
})

test('mergeTree adds loaded children and replaces the same ids; isTrivial spots the plain install', () => {
  const t = buildTree(sampleNodes().filter(n => n.kind !== 'workspace'))
  assert.equal(t.byId.eng.kids.length, 0)
  const m = mergeTree(t, sampleNodes().filter(n => n.parent_id === 'eng'))
  assert.deepEqual(m.byId.eng.kids.sort(), ['eng-dev', 'eng-prod'])
  assert.equal(isTrivial(buildTree([{ id: 'org', kind: 'org', name: 'O', parent_id: null }, { id: 'ws_default', kind: 'workspace', name: 'Default', parent_id: 'org' }])), true)
  assert.equal(isTrivial(buildTree(sampleNodes())), false)
})

test('focusKids needs a current folder under the node', () => {
  const t = buildTree(sampleNodes())
  const n = t.byId.org
  assert.deepEqual(focusKids(t, n, n.kids, { ...defaultCtx(), cur: 'org' }), { list: n.kids, others: 0, on: false })
})
