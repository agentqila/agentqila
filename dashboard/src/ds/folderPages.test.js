import test from 'node:test'
import assert from 'node:assert/strict'
import { sampleGroups } from './scopeTree.fixtures.js'
import { adminGroups, adminLevelsOf, currentPageKey, hasAdminTab, pagesForFolder, workspaceGroups } from './folderPages.js'
import { ADMIN_GROUPS, ADMIN_PAGES } from './adminLayout.js'

test('the Workspace tab offers Control tower and Debug only for a workspace', () => {
  const keys = (level) => workspaceGroups(sampleGroups(), level).flatMap(g => g.items.map(i => i.key))
  assert.ok(keys('w').includes('debug'))
  assert.ok(!keys('d').includes('debug') && !keys('o').includes('control-tower'))
  assert.equal(workspaceGroups(sampleGroups(), 'o').some(g => g.id === 'admin'), false)
  assert.equal(workspaceGroups(sampleGroups(), 'o')[0].items[0].sum, true)
  assert.equal(workspaceGroups(sampleGroups(), 'w')[0].items[0].sum, false)
})

test('the Admin tab: workspace settings only for a workspace; console groups by level', () => {
  const g = (level) => adminGroups(sampleGroups(), level, level === 'o' ? 'org' : level === 'd' ? 'department' : 'workspace')
  assert.deepEqual(g('w').map(x => x.label), ['Settings'])
  assert.deepEqual(g('o').map(x => x.label), ['Organization', 'People and access', 'Platform settings'])
  // a department: only console pages that exist at department level (departments, workspaces ...), never the instance ones
  assert.deepEqual(g('d').flatMap(x => x.items.map(i => i.label)), ['Departments'])
  assert.equal(g('o')[0].items.find(i => i.to === '/account/settings').label, 'Setup')
})

test('every console page of the layout has a level', () => {
  for (const p of Object.values(ADMIN_PAGES)) for (const m of ['shared', 'local', 'plain']) if (p[m]) assert.ok(adminLevelsOf(p[m]).length >= 1)
  assert.equal(adminLevelsOf('/account/users'), 'o')
  assert.equal(adminLevelsOf('/account/departments'), 'od')
  assert.equal(adminLevelsOf('/nowhere'), 'o')
})

test('the Admin groups of the layout stay between 3 and 7 (the console is unchanged)', () => {
  const groups = ADMIN_GROUPS.filter(g => g.id !== 'start')
  assert.ok(groups.length >= 3 && groups.length <= 7)
})

test('hasAdminTab: only a person who holds something to administer', () => {
  assert.equal(hasAdminTab(sampleGroups()), true)
  assert.equal(hasAdminTab(sampleGroups().filter(g => g.id !== 'admin')), false)
  assert.equal(hasAdminTab([{ id: 'admin', label: 'Admin', items: [] }]), false)
})

test('currentPageKey: exact match, then the longest prefix; the workspace Overview matches only itself', () => {
  const gs = pagesForFolder(sampleGroups(), 'ws', 'workspace')
  assert.equal(currentPageKey(gs, '/w/eng-prod'), 'overview')
  assert.equal(currentPageKey(gs, '/w/eng-prod/runs'), 'runs')
  assert.equal(currentPageKey(gs, '/w/eng-prod/runs/abc'), 'runs')
  assert.equal(currentPageKey(gs, '/w/eng-prod/settings/audit'), 'audit')
  assert.equal(currentPageKey(gs, '/w/eng-prod/nothing'), '')
})
