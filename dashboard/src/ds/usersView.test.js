import test from 'node:test'
import assert from 'node:assert/strict'
import { reachCell, accessLine, accessRows, ago, historyLines, instanceKeyLines, newUserError, optionsOf, personOf, reachText, stripChips, userRows } from './usersView.js'

const NOW = Date.parse('2026-11-18T12:00:00Z')
const list = [
  { id: 'admin', name: 'admin', kind: 'person', role: 'admin', source: 'local', managed: false, active: true, last_sign_in: '2026-11-18T08:00:00Z', mfa: true, credentials: 1, reaches: 3, local: true },
  { id: 'old', name: 'old', kind: 'person', role: 'viewer', source: 'local', managed: false, active: false, last_sign_in: null, mfa: false, credentials: 0, reaches: 0, local: true },
  { id: 'sam', name: 'Sam', kind: 'person', role: 'operator', source: 'group-mapped', managed: true, active: true, last_sign_in: null, mfa: null, credentials: 0, reaches: null, local: false },
  { id: 'ci', name: 'CI', kind: 'service', role: '', source: 'local', managed: false, active: true, last_sign_in: null, mfa: null, credentials: 2, reaches: null, local: false },
]

test('ago says when, and Never for no time', () => {
  assert.equal(ago('2026-11-18T01:00:00Z', NOW), 'Today')
  assert.equal(ago('2026-11-17T01:00:00Z', NOW), 'Yesterday')
  assert.equal(ago('2026-11-08T01:00:00Z', NOW), '10 days ago')
  assert.equal(ago('2026-08-01T01:00:00Z', NOW), '3 months ago')
  assert.equal(ago(null, NOW), 'Never')
})

test('rows carry the text and the keys the table filters and sorts on', () => {
  const rows = userRows(list, NOW)
  assert.deepEqual(rows.map(r => [r.status, r.kindLabel, r.mfaText, r.lastText]), [
    ['active', 'Person', 'On', 'Today'], ['disabled', 'Person', 'Off', 'Never'],
    ['active', 'Person', '—', 'Never'], ['active', 'Service', '—', '—']])
  assert.equal(rows[2].sourceLabel, 'Group-mapped')
  assert.equal(rows[0].sourceLabel, 'Local')
  assert.deepEqual(optionsOf(rows, 'source', v => v).map(o => o.value), ['group-mapped', 'local'])
})

test('controls take only local people as editable; a managed person stays read-only', () => {
  const rows = userRows(list, NOW)
  assert.equal(personOf(rows[0]).local, true)
  assert.equal(personOf(rows[2]).local, false)
  assert.equal(personOf(rows[2]).managed, true)
  assert.equal(personOf(rows[3]).local, false)
})

test('the strip says every number the owner asks for, and says when the list was cut', () => {
  const s = { total: 4, people: 3, service: 1, active: 2, disabled: 1, admins: 1, without_mfa: 1, never_signed_in: 1, local_managed: 2, idp_managed: 1 }
  const t = stripChips(s).map(c => c.text)
  assert.deepEqual(t, ['3 people + 1 service', '2 active', '1 disabled', '1 admin', '1 without MFA', '1 never signed in', '2 locally managed · 1 by the IdP'])
  assert.equal(stripChips(s, true).at(-1).text, 'First 500 shown')
  assert.deepEqual(stripChips(null), [])
})

test('reach text: a number, a pending mark while the lazy answer loads, a dash for a service account', () => {
  const rows = userRows(list, NOW)
  assert.equal(reachText(rows[0]), '3 namespaces')
  assert.equal(reachText(rows[1]), '0 namespaces')
  assert.equal(reachText(rows[2]), '…')
  assert.equal(reachText(rows[2], { sam: 1 }), '1 namespace')
  assert.equal(reachText(rows[2], { sam: null }), '—')
  assert.equal(reachText(rows[3]), '—')
})

test('the table cell is a bare number', () => {
  const rows = userRows(list, NOW)
  assert.deepEqual([reachCell(rows[0]), reachCell(rows[2]), reachCell(rows[2], { sam: 1 }), reachCell(rows[3])], ['3', '…', '1', '—'])
})

test('a new username is checked the way the server checks it', () => {
  const roles = ['admin', 'operator', 'viewer']
  assert.equal(newUserError('', 'viewer', roles), 'Enter a username')
  assert.match(newUserError('a b', 'viewer', roles), /letters, digits/)
  assert.match(newUserError('grp_x', 'viewer', roles), /may not start with/)
  assert.equal(newUserError('ann', 'pusher', roles), 'Pick a role')
  assert.equal(newUserError('ann.b@x-1', 'viewer', roles), '')
})

test('history reads as sentences, about the account or by it', () => {
  const lines = historyLines([
    { id: 3, when: '2026-11-17T09:30:00+00:00', actor: 'root', action: 'user_password_reset', stage: 'requested', direction: 'about', subject: 'ann', detail: {} },
    { id: 2, when: '2026-11-16T09:30:00+00:00', actor: 'root', action: 'user_update', stage: 'done', direction: 'about', subject: 'ann', detail: { role: 'operator', active: 'false' } },
    { id: 1, when: '2026-11-15T09:30:00+00:00', actor: 'ann', action: 'user_update', stage: 'done', direction: 'by', subject: 'bob', detail: { active: 'true' } },
    { id: 0, when: '2026-11-01T09:30:00+00:00', actor: 'root', action: 'user_create', stage: 'done', direction: 'about', subject: 'ann', detail: { role: 'viewer' } }])
  assert.deepEqual(lines.map(l => l.text), ['Password reset (requested)', 'Account role set to operator, deactivated', 'Reactivated bob', 'Account created as viewer'])
  assert.equal(lines[0].when, '2026-11-17 09:30')
})

test('access: reached nodes first by level, the rest counted', () => {
  const a = accessRows([
    { id: 'org', kind: 'org', name: 'Org', level: 'read' }, { id: 'ns_b', kind: 'namespace', name: 'B', level: 'manage' },
    { id: 'ns_a', kind: 'namespace', name: 'A', level: 'manage' }, { id: 'ns_c', kind: 'namespace', name: 'C', level: 'none' }])
  assert.deepEqual(a.reached.map(n => n.id), ['ns_a', 'ns_b', 'org'])
  assert.equal(a.unreached, 1)
  assert.equal(accessLine(a), 'Reaches 2 namespaces; 1 node is out of reach.')
  assert.equal(accessLine(accessRows([{ id: 'ns', kind: 'namespace', name: 'N', level: 'none' }])), 'Reaches nothing (1 node checked).')
})

test('instance keys are named by presence only', () => {
  assert.deepEqual(instanceKeyLines({ api_key: true, push_token: false }), ['A dashboard API key is set for this install (admin role, not tied to a person)'])
  assert.deepEqual(instanceKeyLines({}), [])
})
