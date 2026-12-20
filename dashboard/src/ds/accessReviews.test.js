// Access reviews and history (access plan, phase E): the pure helpers. The server decides every rule; these label,
// group and count what it sent.
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  applyButtonLabel, canApply, canClose, createBody, decisionControl, draftProblem, dueView, emptyDraft, historyQuery, historyRows,
  itemRows, outcomeText, planView, progressView, refusalText, removalNote, resultRows, reviewRows, scopeOptions, sourceText, splitScope,
} from './accessReviews.js'

test('scope options list the org, departments and workspaces; the value round-trips', () => {
  const o = scopeOptions({ departments: [{ id: 'dep_a', name: 'Eng' }], workspaces: [{ id: 'ws_1', name: 'One' }] })
  assert.deepEqual(o.map(x => x.value), ['org:org_default', 'department:dep_a', 'workspace:ws_1'])
  assert.deepEqual(splitScope('workspace:ws_1'), { scope_kind: 'workspace', scope_id: 'ws_1' })
  assert.deepEqual(splitScope(''), { scope_kind: '', scope_id: '' })
})

test('the draft needs a name and a scope; the body is the server shape', () => {
  assert.equal(draftProblem(emptyDraft()), 'Name the review')
  assert.equal(draftProblem({ name: 'Q4', scope: '', due: '' }), 'Choose what it covers')
  assert.equal(draftProblem({ name: 'Q4', scope: 'org:o', due: 'soonish' }), 'The due date is not a date')
  assert.equal(draftProblem({ name: 'Q4', scope: 'org:o', due: '2026-12-31' }), '')
  assert.deepEqual(createBody({ name: ' Q4 ', scope: 'department:dep_a', due: '2026-12-31' }),
    { name: 'Q4', scope_kind: 'department', scope_id: 'dep_a', due_at: '2026-12-31' })
  assert.deepEqual(createBody({ name: 'Q4', scope: 'org:o', due: '' }), { name: 'Q4', scope_kind: 'org', scope_id: 'o' })
})

test('progress and due views', () => {
  assert.deepEqual(progressView({ total: 8, decided: 2, pending: 6, remove: 1 }),
    { total: 8, decided: 2, pending: 6, remove: 1, pct: 25, label: '2 of 8 decided' })
  assert.equal(progressView({ total: 0, decided: 0 }).label, 'Nothing to review')
  const now = Date.parse('2026-12-01T00:00:00Z')
  assert.deepEqual(dueView({ status: 'open', due_at: '2026-11-20T00:00:00Z' }, now), { text: 'Overdue since 2026-11-20', overdue: true })
  assert.deepEqual(dueView({ status: 'closed', due_at: '2026-11-20T00:00:00Z' }, now), { text: 'Due 2026-11-20', overdue: false })
  assert.equal(dueView({ status: 'open' }, now).text, 'No due date')
  assert.equal(reviewRows([{ id: 'r', scope_kind: 'workspace', scope_id: 'ws_1', status: 'open', progress: { total: 2, decided: 1 } }])[0].scopeLabel, 'Workspace: ws_1')
})

test('sources are worded, and group or org-admin ones say the identity provider owns the change', () => {
  assert.equal(sourceText('manual'), 'assigned by hand')
  assert.ok(sourceText('group:eng').includes('group eng') && sourceText('group:eng').includes('identity provider'))
  assert.equal(sourceText('custom:Security reviewer'), 'custom role Security reviewer')
  assert.equal(removalNote({ source: 'group:eng' }), 'Needs an identity provider change: group eng')
  assert.equal(removalNote({ source: 'org-admin' }), 'Needs an identity provider change')
  assert.equal(removalNote({ source: 'manual' }), '')
})

test('item rows filter by decision and text', () => {
  const items = [{ id: 'a', principal_id: 'ann', node_id: 'ws_1', role: 'admin', source: 'manual', decision: 'keep' },
    { id: 'b', principal_id: 'bo', node_id: 'ws_2', role: 'viewer', source: 'group:eng', decision: 'pending', outcome: 'needs_idp_change:eng' }]
  assert.equal(itemRows(items).length, 2)
  assert.deepEqual(itemRows(items, { decision: 'pending' }).map(i => i.id), ['b'])
  assert.deepEqual(itemRows(items, { q: 'ANN' }).map(i => i.id), ['a'])
  assert.equal(itemRows(items)[1].outcomeText, 'Needs an identity provider change (group eng)')
})

test('controls: decisions are off after close; close and apply availability', () => {
  assert.equal(decisionControl({ status: 'open' }, { decision: 'keep' }).disabled, false)
  assert.deepEqual(decisionControl({ status: 'closed' }, {}), { disabled: true, reason: 'The review is closed', value: 'pending' })
  assert.equal(canClose({ status: 'open' }), true)
  assert.equal(canClose({ status: 'closed' }), false)
  assert.equal(canApply({ status: 'open' }, [{ decision: 'remove' }]), false)
  assert.equal(canApply({ status: 'closed' }, [{ decision: 'keep' }]), false)
  assert.equal(canApply({ status: 'closed' }, [{ decision: 'remove', applied: true }]), false)
  assert.equal(canApply({ status: 'closed' }, [{ decision: 'remove', applied: false }]), true)
})

test('the apply plan lists exactly what is revoked and what needs the IdP', () => {
  const v = planView({
    revocations: [{ item_id: 'a', principal: 'ann', role: 'admin', node_kind: 'workspace', node_id: 'ws_1', via: 'ws_member' }],
    needs_idp_change: [{ item_id: 'b', principal: 'bo', role: 'viewer', node_kind: 'workspace', node_id: 'ws_2', group: 'eng' },
      { item_id: 'd', principal: 'cy', role: 'admin', node_kind: 'workspace', node_id: 'ws_3', group: '' }],
    not_removable: [{ item_id: 'c', principal: 'ann', role: 'operator', node_kind: 'org', node_id: 'org_default', reason: 'org_role_is_an_account_role' }],
  })
  assert.equal(v.revoke.length, 1)
  assert.ok(v.revoke[0].text.includes('ann') && v.revoke[0].text.includes('workspace membership') && v.revoke[0].text.includes('will be revoked'))
  assert.ok(v.idp[0].text.includes('group eng') && v.idp[1].text.includes('the identity provider'))
  assert.ok(v.rest[0].text.includes('org role is an account role'))
  assert.equal(v.empty, false)
  assert.equal(planView({}).empty, true)
  assert.equal(applyButtonLabel({ revocations: [1, 2] }), 'Revoke 2 assignments')
  assert.equal(applyButtonLabel({ revocations: [1] }), 'Revoke 1 assignment')
  assert.equal(applyButtonLabel({ revocations: [] }), 'Record the outcome')
  assert.equal(resultRows([{ item_id: 'a', status: 'failed', reason: 'last_workspace_admin' }])[0].detail, 'last workspace admin')
})

test('outcomes and refusals are sentences', () => {
  assert.equal(outcomeText('revoked'), 'Removed')
  assert.equal(outcomeText('failed:last_workspace_admin'), 'Failed: last workspace admin')
  assert.equal(outcomeText(''), '')
  assert.ok(refusalText('own_access').includes('own access'))
  assert.equal(refusalText('something_new'), 'something_new')
})

test('history rows are labelled, show before and after when carried, and the query is plain', () => {
  const rows = historyRows([
    { id: 1, when: '2026-11-18T09:00:00+00:00', actor: 'root', action: 'ws_member_set', stage: 'done', subject: 'ann', node: 'ws_1',
      before: 'viewer', after: 'admin', detail: { principal: 'ann', ws_role: 'admin' } },
    { id: 2, action: 'user_password_reset', actor: 'root', stage: 'requested', subject: 'ann', node: 'org', detail: {} }])
  assert.equal(rows[0].label, 'Workspace role set')
  assert.equal(rows[0].change, 'viewer → admin')
  assert.equal(rows[0].summary, 'principal=ann ws_role=admin')
  assert.equal(rows[1].label, 'Password reset')
  assert.equal(rows[1].change, '')
  assert.equal(historyQuery('ann', 50), '?principal=ann&limit=50')
  assert.equal(historyQuery('', 10), '?limit=10')
})
