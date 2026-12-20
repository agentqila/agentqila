import test from 'node:test'
import assert from 'node:assert/strict'
import { adminHomeTo, ADMIN_FALLBACK } from './adminHome.js'
import { accountNav, accountNavFor } from '../shell.js'

test('the Admin tab opens the Organization home directly, not through /account', () => {
  assert.equal(adminHomeTo(accountNav), '/account/organization')
  assert.equal(adminHomeTo(accountNavFor({ mode: 'local', workspace_ui: true, role: 'admin' })), '/account/organization')
  assert.equal(adminHomeTo(accountNavFor({ mode: 'shared', role: 'admin' })), '/account/organization')
})

test('the landing is an admin page, never a workspace page', () => {
  const to = adminHomeTo(accountNav)
  assert.ok(to.startsWith('/account/'), to)
})

test('without the Organization group the first row of the first group left is the landing; Get started only when nothing else is', () => {
  const secs = [
    { id: 'start', section: '', items: [{ key: 'get-started', to: '/account/get-started' }] },
    { id: 'people', section: 'People and access', items: [{ key: 'users', to: '/account/users' }, { key: 'roles', to: '/account/roles' }] },
  ]
  assert.equal(adminHomeTo(secs), '/account/users')
  assert.equal(adminHomeTo(secs.slice(0, 1)), '/account/get-started')
  assert.equal(adminHomeTo([]), ADMIN_FALLBACK)
  assert.equal(adminHomeTo(null), ADMIN_FALLBACK)
})

test('a non-admin local viewer has no console nav (fallback); no console section lists a workspace page', () => {
  assert.equal(adminHomeTo(accountNavFor({ mode: 'local', workspace_ui: true, role: 'member' })), ADMIN_FALLBACK)
  const keys = accountNav.flatMap(s => s.items.map(i => i.key))
  for (const k of ['overview', 'runs', 'incidents', 'guard', 'compare']) assert.ok(!keys.includes(k), `${k} is a workspace page`)
})
