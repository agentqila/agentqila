import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { actionsBadgeText, isActionsNav } from './actionsBadge.js'
import { buttonsFor, stateBody } from './actionCard.js'

test('the badge shows the open count and is hidden at zero or unknown', () => {
  assert.equal(actionsBadgeText(0), null)
  assert.equal(actionsBadgeText(null), null)
  assert.equal(actionsBadgeText(undefined), null)
  assert.equal(actionsBadgeText(3), '3')
  assert.equal(actionsBadgeText(250), '99+')
})

test('only the Actions item carries the badge', () => {
  assert.ok(isActionsNav('/control-tower'))
  assert.ok(isActionsNav('/monitor'))
  assert.ok(!isActionsNav('/incidents'))
  assert.ok(!isActionsNav('/account/monitor'))
})

test('an open action with no fix link still offers Accept; state bodies carry accept / done', () => {
  const a = { phase: 'open', kind: 'shadow_tool', fix: {}, state: { version: 0 } }
  assert.deepEqual(buttonsFor(a, 7).map((b) => b.id), ['accept', 'snooze', 'dismiss'])
  assert.equal(stateBody('accept', a).action, 'accept')
  assert.equal(stateBody('done', a).action, 'done')
})

test('the Actions page mounts the full list', () => {
  const src = readFileSync(new URL('../pages/LocalControlTower.jsx', import.meta.url), 'utf8')
  assert.match(src, /<ActionsListView/)
})
