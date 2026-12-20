// S9 (plan 2026-11-08-every-page-tells-a-story): every account and workspace route has a Why; its sub-pages (an item or
// a tab) use the Why of the list they belong to.
import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { pageWhy } from './pageWhy.js'
import { auditTabAction } from './auditStory.js'

const ACCOUNT = ['home', 'organization', 'departments', 'roles', 'access-reviews', 'workspaces', 'workspaces/ws1', 'workspaces/ws1/members', 'users', 'groups', 'groups/g1', 'catalogs', 'catalogs/c1', 'catalogs/c1/grants',
  'get-started', 'tokens', 'identity', 'integrations', 'connectors', 'gateways', 'data-plane', 'reconciliation', 'tools', 'tools/registry', 'capabilities', 'extensions', 'compliance-frameworks', 'agentic-posture', 'features', 'setup', 'models', 'agents', 'agents/registry', 'cost', 'cost/models', 'cost/w/ws1', 'cost/w/ws1/models', 'settings', 'audit', 'configuration', 'evaluation', 'incident-detector', 'telemetry', 'telemetry/schema', 'telemetry/me', 'privacy', 'privacy/custody']
const WORKSPACE = ['context-catalog', 'context-catalog/n1', 'context-catalog/n1/assets', 'settings', 'settings/general', 'settings/members', 'settings/catalogs', 'settings/tokens', 'tools', 'agents', 'projects']

test('every account route has a Why', () => {
  for (const p of ACCOUNT) assert.ok(pageWhy(`/account/${p}`), `/account/${p}`)
})

test('every workspace route has a Why (inside /w/<ws>)', () => {
  for (const p of WORKSPACE) assert.ok(pageWhy(`/w/ws1/${p}`), `/w/ws1/${p}`)
})

test('a sub-page takes its list\'s Why only under /account and /context-catalog, never for an unknown top-level path', () => {
  assert.equal(pageWhy('/account/users/u1'), pageWhy('/account/users'))
  assert.equal(pageWhy('/nope/x'), null)
  assert.equal(pageWhy('/account/nope'), null)
  // /settings sub-pages need their own key or a known list two levels down; an unknown /settings/zzz has no Why
  assert.equal(pageWhy('/settings/zzz'), null)
  assert.ok(pageWhy('/settings/audit/changes/x'))
  assert.ok(pageWhy('/incidents/open'))
  assert.notEqual(pageWhy('/incidents/open'), pageWhy('/incidents/INC-1'), 'the Open tab is not an incident detail')
})

test('the account routes the app declares are all in the sample above', () => {
  const app = readFileSync(new URL('../App.jsx', import.meta.url), 'utf8')
  const a = app.indexOf('path="workspaces"'), b = app.indexOf('path="audit"', a)
  // a route that only redirects (a product-word alias) has no page of its own, so no Why
  const declared = [...app.slice(a, b + 20).matchAll(/path="([^"*]+)" element=\{([^\n]*)/g)].filter((m) => !/^<Navigate [^>]*\/>\}/.test(m[2])).map((m) => m[1].split('/')[0])
  for (const d of new Set(declared)) assert.ok(ACCOUNT.some((x) => x.split('/')[0] === d), d)
})

test('one action per Audit tab; export and admin need admin', () => {
  assert.equal(auditTabAction('changes', {}).action.to, '/settings/audit/compliance')
  // GET /api/audit needs the audit (admin) permission, so the Changes next step is gated like the other two
  assert.equal(auditTabAction('changes', { role: 'viewer' }).allowed, false)
  assert.equal(auditTabAction('changes', { role: 'viewer' }).perm, 'admin')
  assert.equal(auditTabAction('compliance', { role: 'viewer' }).allowed, false)
  assert.equal(auditTabAction('compliance', { role: 'viewer' }).perm, 'admin')
  assert.ok(auditTabAction('admin', { role: 'admin' }).allowed)
  assert.equal(auditTabAction('nope', {}), null)
})
