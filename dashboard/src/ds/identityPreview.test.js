// The draft, the Save rule, the preview and drift shaping of the Identity page (access plan, phase D). Pure.
import test from 'node:test'
import assert from 'node:assert/strict'
import {
  draftKey, driftKindOptions, driftRows, driftSummary, draftLines, emptyDraft, impactRows, isEmpty, previewBody, previewNotes,
  previewSummary, refusalText, saveCalls, saveState, stageRoleRemove, stageRoleSet, stageWsRemove, stageWsSet,
} from './identityPreview.js'

const WS = [{ group: 'g1', workspace: 'w1', ws_role: 'operator' }]
const ROLES = [{ group: 'g1', role: 'viewer' }]

test('staging what is already stored leaves the draft empty; a new edit is staged once', () => {
  let d = stageWsSet(emptyDraft(), WS, { group: 'g1', workspace: 'w1', ws_role: 'operator' })
  assert.ok(isEmpty(d))
  d = stageWsSet(d, WS, { group: 'g1', workspace: 'w1', ws_role: 'admin' })
  d = stageWsSet(d, WS, { group: 'g1', workspace: 'w1', ws_role: 'viewer' })
  assert.deepEqual(d.ws_set, [{ group: 'g1', workspace: 'w1', ws_role: 'viewer' }])
  // changing it back to the stored value cancels the edit
  assert.ok(isEmpty(stageWsSet(d, WS, { group: 'g1', workspace: 'w1', ws_role: 'operator' })))
  const r = stageRoleSet(emptyDraft(), ROLES, { group: 'g2', role: 'admin' })
  assert.deepEqual(r.role_set, [{ group: 'g2', role: 'admin' }])
  assert.ok(isEmpty(stageRoleSet(emptyDraft(), ROLES, { group: 'g1', role: 'viewer' })))
})

test('a removal toggles, cancels a staged set, and only stored mappings can be removed', () => {
  let d = stageWsRemove(emptyDraft(), WS, WS[0])
  assert.deepEqual(d.ws_remove, [{ group: 'g1', workspace: 'w1' }])
  assert.ok(isEmpty(stageWsRemove(d, WS, WS[0])))
  assert.ok(isEmpty(stageWsRemove(emptyDraft(), WS, { group: 'x', workspace: 'y' })))
  d = stageWsSet(emptyDraft(), WS, { group: 'g1', workspace: 'w1', ws_role: 'admin' })
  assert.deepEqual(stageWsRemove(d, WS, WS[0]).ws_set, [])
  d = stageRoleRemove(emptyDraft(), ROLES, ROLES[0])
  assert.deepEqual(d.role_remove, [{ group: 'g1' }])
  assert.ok(isEmpty(stageRoleRemove(d, ROLES, ROLES[0])))
})

test('Save needs a non-empty draft that was previewed exactly as it is now', () => {
  const empty = emptyDraft()
  assert.equal(saveState(empty, '').ok, false)
  assert.match(saveState(empty, '').reason, /No changes/)
  const d = stageRoleSet(empty, ROLES, { group: 'g2', role: 'admin' })
  assert.match(saveState(d, '').reason, /Preview/)
  assert.equal(saveState(d, draftKey(d)).ok, true)
  // any further edit invalidates the preview; the staging order does not
  const d2 = stageWsSet(d, WS, { group: 'g1', workspace: 'w1', ws_role: 'admin' })
  assert.equal(saveState(d2, draftKey(d)).ok, false)
  const d3 = stageRoleSet(stageWsSet(empty, WS, { group: 'g1', workspace: 'w1', ws_role: 'admin' }), ROLES, { group: 'g2', role: 'admin' })
  assert.equal(draftKey(d2), draftKey(d3))
})

test('the preview body and the save calls come from the draft', () => {
  let d = stageWsSet(emptyDraft(), WS, { group: 'g1', workspace: 'w2', ws_role: 'admin' })
  d = stageRoleSet(d, ROLES, { group: 'g2', role: 'operator' })
  d = stageWsRemove(d, WS, WS[0])
  d = stageRoleRemove(d, ROLES, ROLES[0])
  assert.deepEqual(Object.keys(previewBody(d)).sort(), ['role_remove', 'role_set', 'ws_remove', 'ws_set'])
  assert.deepEqual(saveCalls(d), [
    ['identityPutGroupMapping', 'g1', 'w2', 'admin'], ['identityPutRoleMapping', 'g2', 'operator'],
    ['identityDeleteGroupMapping', 'g1', 'w1'], ['identityDeleteRoleMapping', 'g1'],
  ])
  const lines = draftLines(d, g => 'G:' + g, w => 'W:' + w).map(l => l.text)
  assert.ok(lines.includes('G:g1 gets admin in W:w2') && lines.includes('G:g1 no longer maps to W:w1'))
})

test('the preview summary, notes and rows say who, where, before and after', () => {
  const res = { counts: { people_affected: 3, people_gain: 1, people_lose: 1, people_change: 2 }, truncated: true, limit: 200, partial: true, people_limit: 8000,
    rows: [{ person: 'ann', name: 'Ann', node_kind: 'workspace', node_id: 'w1', node_name: 'One', kind: 'gain', before: { role: null }, after: { role: 'viewer', capped: true, stored_role: 'admin' }, why: 'capped' },
      { person: 'bob', node_kind: 'org', node_id: 'org', kind: 'change', direction: 'down', before: { role: 'admin' }, after: { role: 'viewer' } }] }
  assert.equal(previewSummary(res), '1 person gains access, 1 person loses access, 2 people change role (3 people affected)')
  assert.equal(previewSummary({ counts: { people_affected: 0 } }), 'No one gains, loses or changes access.')
  assert.equal(previewNotes(res).length, 2)
  const rows = impactRows(res.rows)
  assert.equal(rows[0].before, 'none')
  assert.equal(rows[0].capped, true)
  assert.match(rows[0].cappedNote, /mapped admin, capped to viewer/)
  assert.equal(rows[0].label, 'Gains access')
  assert.equal(rows[1].node, 'Organization')
  assert.equal(rows[1].direction, 'down')
  assert.equal(rows[1].name, 'bob')
})

test('refusals read as sentences; unknown codes pass through', () => {
  assert.match(refusalText('unknown_group'), /not a known/)
  assert.equal(refusalText('weird'), 'weird')
})

test('drift rows keep reason and action, filter by kind, and only offer kinds that occur', () => {
  const rows = [
    { kind: 'org_role_override', subject: 'cy', subject_name: 'Cy', subject_kind: 'person', node_id: 'org', expected: 'operator', actual: 'viewer', reason: 'why1', action: 'do1' },
    { kind: 'empty_group', subject: 'g_empty', subject_name: 'g_empty', subject_kind: 'group', node_id: null, expected: null, actual: 0, reason: 'why2', action: 'do2' },
  ]
  const all = driftRows(rows)
  assert.equal(all.length, 2)
  assert.equal(all[0].subject, 'Cy (cy)')
  assert.equal(all[0].reason, 'why1')
  assert.equal(all[1].expected, '')
  assert.equal(all[1].actual, '0')
  assert.equal(driftRows(rows, 'empty_group').length, 1)
  assert.deepEqual(driftKindOptions({ by_kind: { empty_group: 1 } }), [{ value: 'empty_group', label: 'Mapped group without members (1)' }])
  assert.equal(driftSummary({ counts: { total: 0 } }), 'Everyone matches the current mappings.')
  assert.equal(driftSummary({ counts: { total: 300 }, truncated: true, limit: 200 }), '300 findings; showing the first 200')
})
