import test from 'node:test'
import assert from 'node:assert/strict'
import { sampleNodes } from './scopeTree.fixtures.js'
import { buildTree } from './scopeTree.js'
import { folderTarget, loadTreeScope, pageHref, saveTreeScope, scopeOfNode, startFolder, TREE_SCOPE_KEY } from './treeScope.js'
import { loadLevel, reconcile, saveLevel, setTreeLevel, TREE_PAGE } from './viewLevel.js'

const mem = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), m } }
const t = buildTree(sampleNodes())

test('a node stands for the scope the server says (links.view); a fallback is derived from its kind', () => {
  assert.deepEqual(scopeOfNode(t.byId.org), { level: 'org', department: '', workspace: '' })
  assert.deepEqual(scopeOfNode(t.byId.fin), { level: 'department', department: 'fin', workspace: '' })
  assert.deepEqual(scopeOfNode(t.byId['eng-prod']), { level: 'workspace', department: 'eng', workspace: 'eng-prod' })
  assert.deepEqual(scopeOfNode({ kind: 'workspace', id: 'w', parentId: 'fin' }, t), { level: 'workspace', department: 'fin', workspace: 'w' })
})

test('choosing a workspace moves to the same page of that workspace; org and department folders move nothing', () => {
  const ws = scopeOfNode(t.byId['finance-reports'])
  assert.equal(folderTarget('/w/eng-prod/runs', ws), '/w/finance-reports/runs')
  assert.equal(folderTarget('/w/eng-prod', ws), '/w/finance-reports')
  assert.equal(folderTarget('/w/eng-prod/runs/abc-123', ws), '/w/finance-reports/runs')
  assert.equal(folderTarget('/account/users', ws), '/w/finance-reports')
  assert.equal(folderTarget('/w/finance-reports/cost', ws), null)
  assert.equal(folderTarget('/w/eng-prod/runs', scopeOfNode(t.byId.fin)), null)
  assert.equal(folderTarget('/runs', ws, { sharedPaths: false }), null)   // a local install: no /w/ paths
})

test('pageHref rebases a workspace page onto the workspace folder and leaves everything else alone', () => {
  const ws = scopeOfNode(t.byId['finance-reports'])
  assert.equal(pageHref('/w/eng-prod/cost', ws), '/w/finance-reports/cost')
  assert.equal(pageHref('/account/users', ws), '/account/users')
  assert.equal(pageHref('/w/eng-prod/cost', scopeOfNode(t.byId.fin)), '/w/eng-prod/cost')
})

test('the remembered folder round-trips and survives broken storage', () => {
  const s = mem()
  assert.equal(loadTreeScope(s), null)
  saveTreeScope('fin', s)
  assert.equal(loadTreeScope(s), 'fin')
  s.setItem(TREE_SCOPE_KEY, 'nope')
  assert.equal(loadTreeScope(s), null)
  assert.equal(loadTreeScope({ getItem() { throw new Error('x') } }), null)
})

test('startFolder: the URL workspace, then the remembered folder, then the organization, else the first one the person may open', () => {
  assert.equal(startFolder(t, '/w/eng-dev/runs', 'fin'), 'eng-dev')
  assert.equal(startFolder(t, '/account', 'fin'), 'fin')
  assert.equal(startFolder(t, '/account', 'gone'), 'org')
  const locked = buildTree(sampleNodes().map(n => (n.id === 'org' ? { ...n, breadcrumb: true } : n.id === 'eng' ? { ...n, breadcrumb: true } : n)))
  assert.equal(startFolder(locked, '/', null), 'sup')
})

test('the tree is the default level every per-page switcher starts from; a page choice still wins and no note is shown for the default', () => {
  const s = mem()
  setTreeLevel('department', 'fin', s)
  assert.deepEqual(loadLevel('runs', s), { level: 'department', department: 'fin', tree: true })
  saveLevel('runs', 'workspace', '', s)
  assert.deepEqual(loadLevel('runs', s), { level: 'workspace', department: '' })
  assert.equal(JSON.parse(s.m.get('cc_view_level'))[TREE_PAGE].level, 'department')
  setTreeLevel('org', '', s)
  assert.equal(loadLevel('runs', s).level, 'org')   // choosing a folder replaces the per-page choices
  // a page that does not offer the tree's level falls back WITHOUT the "you cannot view" note
  const opts = { ok: true, served: true, default_level: 'workspace', departments: [], workspaces: [{ id: 'w' }] }
  const r = reconcile({ ...opts, levels: ['org', 'workspace'] }, { level: 'department', department: 'fin', tree: true }, 'w')
  assert.equal(r.note, '')
  assert.equal(r.level, 'workspace')
})
