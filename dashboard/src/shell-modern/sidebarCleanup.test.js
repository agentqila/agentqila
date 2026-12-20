// Cleanup of duplicates in the modern shell: palette actions that repeat buttons, the Admin tab with no rows, Get started at one level, LiveUpdates placement.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { hasAdminTab, adminGroups, pagesForFolder } from '../ds/folderPages.js'

const DASH = fileURLToPath(new URL('../..', import.meta.url))
const shell = readFileSync(join(DASH, 'src', 'shell-modern', 'ModernShell.jsx'), 'utf8')

test('the palette no longer repeats the interface switch, the theme and the collapse buttons', () => {
  assert.doesNotMatch(shell, /label: 'Switch to the Classic UI'/)
  assert.doesNotMatch(shell, /Collapse the sidebar'/)
  assert.match(shell, /const actions = \[\]/)
})

const admin = (kids, extra = []) => [{ id: 'admin', label: 'Admin', items: [{ key: 'account', label: 'Admin console', icon: 'x', to: '/account', kids, tabs: [] }, ...extra] }]
const kid = (to, label, group) => ({ to, label, group })

test('Admin tab: only the levels that have rows; Get started only at the organization level', () => {
  const g = admin([kid('/account/get-started', 'Get started'), kid('/account/workspaces', 'Workspaces', 'Organization')])
  assert.ok(pagesForFolder(g, 'admin', 'org').some(x => x.items.some(i => i.label === 'Get started')))
  assert.ok(!pagesForFolder(g, 'admin', 'department').some(x => x.items.some(i => i.label === 'Get started')))
  assert.ok(!pagesForFolder(g, 'admin', 'workspace').some(x => x.items.some(i => i.label === 'Get started')))
  // a delegated department admin holds only the bare console row: no Admin tab below the organization
  const bare = [{ id: 'admin', label: 'Admin', items: [{ key: 'account', label: 'Admin console', icon: 'x', to: '/account', kids: [], tabs: [] }] }]
  assert.equal(hasAdminTab(bare, 'org'), true)
  assert.equal(hasAdminTab(bare, 'department'), false)
  assert.equal(hasAdminTab(bare, 'workspace'), false)
  assert.equal(hasAdminTab(g, 'workspace'), true)
  assert.equal(hasAdminTab([], 'org'), false)
})

test('an org admin gets a Workspace settings row in the Admin tab at a workspace folder', () => {
  const g = admin([kid('/account/workspaces', 'Workspaces', 'Organization')])
  g[0].items[0].kids[0].tabs = [{ label: 'Workspace settings', to: '/w/eng-prod/settings' }]
  const rows = pagesForFolder(g, 'admin', 'workspace')
  const row = rows.flatMap(x => x.items).find(i => i.label === 'Workspace settings')
  assert.ok(row && row.to === '/w/eng-prod/settings')
  assert.ok(!pagesForFolder(g, 'admin', 'department').flatMap(x => x.items).some(i => i.label === 'Workspace settings'))
})

test('LiveUpdates sits in the sidebar footer, not the top bar', () => {
  const top = shell.slice(shell.indexOf('className="mx-topbar"'), shell.indexOf('<main id={MAIN_ID}'))
  assert.ok(!top.includes('<LiveUpdates'))
  const foot = shell.slice(shell.indexOf('className="mx-sbfoot"'), shell.indexOf('{fly && collapsed'))
  assert.ok(foot.includes('<LiveUpdates') && foot.indexOf('<LiveUpdates') < foot.indexOf('<VersionLine'))
})
