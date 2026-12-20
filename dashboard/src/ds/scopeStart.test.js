import test from 'node:test'
import assert from 'node:assert/strict'
import { buildTree, defaultCtx } from './scopeTree.js'
import { sampleGroups, sampleNodes } from './scopeTree.fixtures.js'
import { sidebarTab, sidebarTabs, startCtx } from './scopeStart.js'

const tree = buildTree(sampleNodes())
const groups = sampleGroups('eng-prod')

test('startCtx: the folder the URL names, else the remembered one, else the organization', () => {
  assert.equal(startCtx(tree, defaultCtx(), '/w/eng-prod/runs', groups, null).cur, 'eng-prod')
  assert.equal(startCtx(tree, defaultCtx(), '/runs', groups, 'fin').cur, 'fin')
  assert.equal(startCtx(tree, defaultCtx(), '/runs', groups, 'gone').cur, 'org')
  // a remembered folder the URL's workspace is not inside gives way to the URL
  assert.equal(startCtx(tree, defaultCtx(), '/w/eng-prod/runs', groups, 'fin').cur, 'eng-prod')
})

test('startCtx: an Admin console page opens the Admin tab, a workspace page the Workspace tab; the path to the folder is open', () => {
  assert.equal(startCtx(tree, defaultCtx(), '/account/users', groups, null).tab, 'admin')
  const c = startCtx(tree, defaultCtx(), '/w/eng-prod/runs', groups, null)
  assert.equal(c.tab, 'ws')
  assert.ok(c.open.has('org') && c.open.has('eng') && c.open.has('eng-prod'))
})

test('startCtx: in the Admin area the tree opens on Admin even on a page with no Admin row (the organization tree)', () => {
  assert.equal(startCtx(tree, defaultCtx(), '/account/off-nav', groups, null).tab, 'ws', 'without the area the page decides (a console page with no row)')
  assert.equal(startCtx(tree, defaultCtx(), '/account/off-nav', groups, null, 'account').tab, 'admin')
  assert.equal(startCtx(tree, defaultCtx(), '/w/eng-prod/runs', groups, null, 'workspace').tab, 'ws')
  const member = groups.filter(g => g.id !== 'admin')
  assert.equal(startCtx(tree, defaultCtx(), '/account/off-nav', member, null, 'account').tab, 'ws', 'nothing to administer: no Admin tab to open')
})

test('sidebarTab / sidebarTabs: one tab per area (Config in the Admin area, Workspace elsewhere)', () => {
  assert.equal(sidebarTab('account', true), 'admin')
  assert.equal(sidebarTab('workspace', true), 'ws')
  assert.equal(sidebarTab('account', false), 'ws')
  assert.deepEqual(sidebarTabs('account', true), [['admin', 'Admin console']])
  assert.deepEqual(sidebarTabs('workspace', true), [['ws', 'Workspace']])
  assert.deepEqual(sidebarTabs('workspace', false), [['ws', 'Workspace']])
})
