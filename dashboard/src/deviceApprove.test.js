import test from 'node:test'
import assert from 'node:assert/strict'
import { approveBody, codeFromSearch, normalizeUserCode } from './deviceApprove.js'

test('a typed code is normalized; what cannot be a code is empty', () => {
  assert.equal(normalizeUserCode('bcdf-ghjk'), 'BCDF-GHJK')
  assert.equal(normalizeUserCode(' bcdf ghjk '), 'BCDF-GHJK')
  assert.equal(normalizeUserCode('BCDFGHJK'), 'BCDF-GHJK')
  assert.equal(normalizeUserCode('AEIO-UUUU'), '', 'vowels are not in the alphabet')
  assert.equal(normalizeUserCode('BCDF'), '')
  assert.equal(normalizeUserCode(null), '')
})

test('the verification_uri_complete link carries the code', () => {
  assert.equal(codeFromSearch('?user_code=bcdf-ghjk'), 'BCDF-GHJK')
  assert.equal(codeFromSearch('?other=1'), '')
  assert.equal(codeFromSearch(''), '')
})

test('the approve body needs a code, and a workspace to approve', () => {
  assert.deepEqual(approveBody('bcdfghjk', 'ws_a', true), { user_code: 'BCDF-GHJK', workspace_id: 'ws_a', approve: true })
  assert.deepEqual(approveBody('BCDF-GHJK', 'ws_a', false), { user_code: 'BCDF-GHJK', approve: false })
  assert.equal(approveBody('BCDF-GHJK', '', true), null)
  assert.equal(approveBody('nope', 'ws_a', true), null)
})

import { grantText, memberWorkspaces } from './deviceApprove.js'

test('only member workspaces are offered, and the grant is stated', () => {
  const all = [{ id: 'a', name: 'A', ws_role: 'user' }, { id: 'b', name: 'B', ws_role: null }, { id: 'c', name: 'C' }]
  assert.deepEqual(memberWorkspaces(all).map(w => w.id), ['a'])
  assert.equal(grantText(all, 'a'), 'a Claude Code workspace token for A')
  assert.equal(grantText(all, 'zz'), '')
})
