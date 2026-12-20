// Automatic identity page shaping (pure): the preview headline, the cap line, the last-sync chip, sections, rows.
import test from 'node:test'
import assert from 'node:assert/strict'
import { capStatus, configChanges, headline, levelRoles, mappingRow, planSections, reasonText, roleLabel, runRows, statusChip } from './automaticIdentity.js'

const SCHEMA = {
  levels: [{ id: 'org', label: 'Organization', roles: ['viewer', 'operator', 'admin'] }, { id: 'department', label: 'Department', roles: ['viewer', 'admin'] },
    { id: 'workspace', label: 'Workspace', roles: ['viewer', 'operator', 'admin'] }],
  role_labels: { department: { viewer: 'Auditor', admin: 'Department admin' } },
}

test('the headline says add, change, deactivate in people-first words', () => {
  assert.equal(headline({ create: 12, update: 1, grant_add: 2, deactivate: 2 }), 'Would add 12, change 3, deactivate 2')
  assert.equal(headline({ create: 0 }), 'Nothing would change')
  assert.equal(headline(null), 'Nothing would change')
})

test('the cap line distinguishes within, over (needs confirmation) and blocked (no override)', () => {
  const base = { removed_users: 1, managed_users: 10, limit_pct: 20, limit_count: 25, exceeded: false }
  assert.deepEqual([capStatus(base).tone, capStatus(base).needsConfirm], ['ok', false])
  const over = capStatus({ ...base, removed_users: 5, exceeded: true })
  assert.deepEqual([over.tone, over.needsConfirm], ['warn', true])
  assert.match(over.text, /5 of 10/)
  const blocked = capStatus({ ...base, blocked: 'empty_directory' })
  assert.deepEqual([blocked.tone, blocked.needsConfirm], ['blocked', false])
})

test('the chip follows the last run', () => {
  assert.equal(statusChip({}, { configured: false }).text, 'Not set up')
  assert.equal(statusChip({ last_run_at: null }, { configured: true }).text, 'Never synced')
  assert.deepEqual(statusChip({ last_run_at: '2026-11-23T10:00:00+00:00', last_outcome: 'ok' }, { configured: true }), { tone: 'ok', text: 'Synced 2026-11-23 10:00' })
  assert.equal(statusChip({ last_run_at: '2026-11-23T10:00:00', last_outcome: 'refused' }, { configured: true }).tone, 'warn')
  assert.equal(statusChip({ last_run_at: '2026-11-23T10:00:00', last_outcome: 'error' }, { configured: true }).tone, 'bad')
})

test('sections list only what the plan holds, with reasons in words', () => {
  const plan = {
    identities: { create: [{ external_id: 'a', user_name: 'a@x', kind: 'user' }], deactivate: [{ external_id: 'b', user_name: 'b@x', reason: 'left_mapped_groups' }] },
    groups: { create: [{ external_id: 'g', display_name: 'Analysts' }] }, grants: { add: [{ external_id: 'a', level: 'workspace', target: 'w1', role: 'operator' }] },
    skipped: [{ id: 'c', reason: 'not_sync_managed' }], notes: [{ id: 'g2', reason: 'clamped_admin_to_operator' }],
  }
  const s = planSections(plan)
  assert.deepEqual(s.map(x => x.key), ['create', 'deactivate', 'groups', 'grants', 'skipped', 'notes'])
  assert.equal(s[1].rows[0], 'b@x: no longer in a mapped group')
  assert.equal(s[3].rows[0], 'add a workspace w1: operator')
  assert.match(reasonText('clamped_admin_to_operator'), /admin clamped to operator/)
  assert.deepEqual(planSections(null), [])
})

test('roles per level come from the server schema', () => {
  assert.deepEqual(levelRoles(SCHEMA, 'department'), ['viewer', 'admin'])
  assert.equal(roleLabel(SCHEMA, 'department', 'viewer'), 'Auditor')
  assert.equal(roleLabel(SCHEMA, 'workspace', 'operator'), 'operator')
  const row = mappingRow({ mapping_id: 'm1', group_id: 'g', group_name: 'Analysts', level: 'workspace', target_id: 'ws1', role: 'viewer' }, SCHEMA, { workspace: { ws1: 'Finance' } })
  assert.deepEqual(row, { id: 'm1', group: 'Analysts', level: 'Workspace', target: 'Finance', role: 'viewer' })
  assert.equal(mappingRow({ mapping_id: 'm2', group_id: 'g', level: 'org', target_id: '', role: 'admin' }, SCHEMA, {}).target, 'Whole organization')
})

test('only changed settings are sent', () => {
  const cfg = { tenant_id: 'a', client_id: 'b', ceiling: 'operator', allow_org_admin: false }
  assert.deepEqual(configChanges({ tenant_id: ' a ', client_id: 'c', ceiling: 'operator', allow_org_admin: true }, cfg), { client_id: 'c', allow_org_admin: true })
  assert.deepEqual(configChanges({ tenant_id: 'a' }, cfg), {})
})

test('history rows summarise counts and carry the error in words', () => {
  const rows = runRows([{ run_id: 3, started_at: '2026-11-23T10:00:00+00:00', mode: 'apply', trigger: 'schedule', outcome: 'ok', counts: { create: 2, deactivate: 1 } },
    { run_id: 2, started_at: '2026-11-23T09:00:00+00:00', mode: 'preview', trigger: 'manual', outcome: 'error', counts: {}, error_code: 'throttled', message: 'Microsoft is throttling' }])
  assert.equal(rows[0].summary, '2 added, 1 deactivated')
  assert.deepEqual([rows[0].mode, rows[1].mode, rows[1].error], ['Applied', 'Preview', 'Microsoft is throttling'])
})
