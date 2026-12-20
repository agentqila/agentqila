import test from 'node:test'
import assert from 'node:assert/strict'
import { catalogScopeFor, scopeLine, emptyWords, bindTo } from './catalogScope.js'

const base = { path: '/api/catalog/tree', pathname: '/w/ws_cc/context-catalog/cat_1' }

test('only catalog reads from a Context catalog page carry a scope', () => {
  assert.equal(catalogScopeFor({ ...base, path: '/api/runs' }), '')
  assert.equal(catalogScopeFor({ ...base, pathname: '/account/catalogs' }), '', 'admin pages are not narrowed')
  assert.equal(catalogScopeFor({ ...base, path: '/api/catalog/grants' }), '')
  for (const p of ['/api/catalog/tree', '/api/catalog/nodes/cat_1', '/api/catalog/assets/asset_1']) assert.notEqual(catalogScopeFor({ ...base, path: p }), '', p)
})

test('level order: widened, then a department folder, then the workspace of the URL, else the organization', () => {
  assert.equal(catalogScopeFor({ ...base, widened: true }), 'org')
  assert.equal(catalogScopeFor({ ...base, level: 'department', department: 'dep_gen' }), 'department:dep_gen')
  assert.equal(catalogScopeFor(base), 'workspace:ws_cc')
  assert.equal(catalogScopeFor({ ...base, level: 'org' }), 'org', 'the organization folder chosen in the tree')
  assert.equal(catalogScopeFor({ ...base, pathname: '/context-catalog' }), 'org')
  assert.equal(catalogScopeFor({ ...base, pathname: '/context-catalog', workspace: 'ws_x' }), 'workspace:ws_x')
  assert.equal(catalogScopeFor({ ...base, level: 'department', department: 'bad id!' }), 'workspace:ws_cc')
})

test('the scope line and the empty state say which level and why', () => {
  assert.equal(scopeLine({ level: 'workspace', id: 'ws_cc', name: 'Claude Code', department: { id: 'd', name: 'General' } }), 'Showing: Workspace Claude Code · Department General')
  assert.equal(scopeLine({ level: 'department', id: 'dep_gen', name: 'General' }), 'Showing: Department General')
  assert.equal(scopeLine({ level: 'org' }), 'Showing: Organization')
  assert.equal(scopeLine(null), '')
  assert.match(emptyWords({ level: 'workspace', counts: { catalogs: 0 } }), /No catalogs are bound to this workspace yet/)
  assert.match(emptyWords({ level: 'department', counts: { catalogs: 0 } }), /department/)
  assert.equal(emptyWords({ level: 'workspace', counts: { catalogs: 2 } }), '')
  assert.equal(bindTo({ level: 'workspace', id: 'ws_cc' }), '/w/ws_cc/settings/catalogs')
})
