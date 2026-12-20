import test from 'node:test'
import assert from 'node:assert/strict'
import { parseRunIds, runIdsLine, runsLabel, describeEffective, budgetRow, usd, isUuid, budgetCaption, nodeBadge } from './adminView.js'

test('run ids split on lines, commas and spaces and drop repeats', () => {
  assert.deepEqual(parseRunIds('a\nb, c  a').ids, ['a', 'b', 'c'])
  assert.equal(parseRunIds('a b a').duplicates, 1)
  assert.equal(runIdsLine(''), '')
  const u1 = '123e4567-e89b-12d3-a456-426614174000'
  assert.equal(runIdsLine(u1), '1 ID found')
  assert.equal(runIdsLine(`${u1} ${u1} nope`), '2 IDs found · 1 valid format · 1 not a UUID · 1 repeated')
  assert.equal(isUuid(u1), true)
  assert.equal(isUuid('abc'), false)
})

test('runs label', () => {
  assert.equal(runsLabel(1), '1 run')
  assert.equal(runsLabel(12), '12 runs')
  assert.equal(runsLabel(undefined), '')
})

test('effective permission in one sentence', () => {
  const name = id => (id === 'ns_1' ? 'Support' : id)
  assert.equal(describeEffective({ privilege: 'read', source: { kind: 'grant', on: 'ns_1', granted: 'read' } }, name), 'Can read from the read grant on Support.')
  assert.equal(describeEffective({ privilege: 'read', source: { kind: 'grant', on: 'ns_1', granted: 'manage' }, capped: true }, name), 'Can read from the manage grant on Support. The role caps it below the grant.')
  assert.match(describeEffective({ privilege: 'manage', source: { kind: 'role_admin' } }), /admin role/)
  assert.match(describeEffective({ privilege: 'manage', source: { kind: 'local_mode' } }), /local mode/)
  assert.match(describeEffective({ privilege: 'none' }), /^No access/)
  assert.match(describeEffective(null), /^No access/)
})

test('budget row: source, usage and over-budget', () => {
  assert.deepEqual(budgetRow(undefined), { budget: null, spend: null, pct: null, over: false, source: 'Not set' })
  assert.deepEqual(budgetRow({ month_usd: 5, budget_usd: null }), { budget: null, spend: 5, pct: null, over: false, source: 'Not set' })
  assert.deepEqual(budgetRow({ month_usd: 5, budget_usd: 20 }), { budget: 20, spend: 5, pct: 25, over: false, source: 'Set here' })
  const o = budgetRow({ month_usd: 30, budget_usd: 20 })
  assert.equal(o.pct, 100)
  assert.equal(o.over, true)
  assert.equal(usd(1.5), '$1.50')
  assert.equal(usd(null), '—')
})

test('budget caption, node badge', () => {
  assert.equal(budgetCaption(budgetRow(undefined)), 'No budget set')
  assert.equal(budgetCaption(budgetRow({ budget_usd: 5000, month_usd: 3000 })), '60% of $5000.00')
  assert.equal(nodeBadge({ id: 'cat_default' }, null), 'Default')
  assert.equal(nodeBadge({ id: 'cat_x' }, { owner: 'x' }), 'Mirror')
  assert.equal(nodeBadge({ id: 'cat_x' }, null), '')
})

import { foundLine } from './adminView.js'
test('pasted runs: found and not found come from lookups, pending while checking', () => {
  const a = '9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d', b = '1b9d6bcd-bbfd-4b2d-9b5d-ab8dfc0c9f31'
  assert.equal(foundLine([], {}), '')
  assert.equal(foundLine([a, b], { [a]: true }), '1 found · 0 not found · 1 checking')
  assert.equal(foundLine([a, b], { [a]: true, [b]: false }), '1 found · 1 not found')
  assert.equal(foundLine(['nope'], {}), '')
})
