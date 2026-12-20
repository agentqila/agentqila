import test from 'node:test'
import assert from 'node:assert/strict'
import {
  departmentBudgetBody, departmentBudgetLine, filterChannels, filterChoices, kindChoices, scopeBody, scopeChip,
  scopeDraft, scopeName, scopeProblem, targetChoices,
} from './scopeLadders.js'

const OPTIONS = {
  kinds: ['org', 'department', 'workspace'], org: { id: 'org_default', name: 'Acme' },
  departments: [{ id: 'd1', name: 'Finance' }], workspaces: [{ id: 'w1', name: 'Fin One', department_id: 'd1' }],
}

test('the scope kinds offered are exactly the server\'s', () => {
  assert.deepEqual(kindChoices(OPTIONS).map((k) => k.value), ['org', 'department', 'workspace'])
  assert.deepEqual(kindChoices({ kinds: ['workspace', 'system'] }).map((k) => k.value), ['workspace'])
  assert.deepEqual(kindChoices(null), [])
  assert.deepEqual(targetChoices(OPTIONS, 'department'), [{ value: 'd1', label: 'Finance' }])
  assert.deepEqual(targetChoices(OPTIONS, 'org'), [])
  assert.deepEqual(targetChoices(null, 'workspace'), [])
})

test('a chip names the scope in words, never colour alone', () => {
  assert.equal(scopeChip({ scope_kind: 'workspace', scope_id: 'w1' }, OPTIONS).text, 'Workspace: Fin One')
  assert.equal(scopeChip({ scope_kind: 'department', scope_id: 'd1' }, OPTIONS).text, 'Department: Finance')
  assert.equal(scopeChip({}, OPTIONS).text, 'Organization')
  assert.equal(scopeChip({ scope_kind: 'org', fallback_only: true }, OPTIONS).text, 'Organization (fallback only)')
  assert.equal(scopeChip({ scope_kind: 'workspace', scope_id: 'w9' }, OPTIONS).text, 'Workspace: w9', 'unknown id stays visible')
  assert.equal(scopeName(null, 'org', ''), 'Organization')
})

test('the filter offers only the kinds present and filters by kind', () => {
  const chans = [{ id: 'a' }, { id: 'b', scope_kind: 'workspace' }, { id: 'c', scope_kind: 'org' }]
  assert.deepEqual(filterChoices(chans).map((c) => c.value), ['', 'org', 'workspace'])
  assert.deepEqual(filterChannels(chans, 'org').map((c) => c.id), ['a', 'c'])
  assert.equal(filterChannels(chans, '').length, 3)
  assert.deepEqual(filterChoices([]).map((c) => c.value), [''])
})

test('a new draft starts at the first scope the viewer may use', () => {
  assert.deepEqual(scopeDraft(null, OPTIONS), { scope_kind: 'org', scope_id: '', fallback_only: false, route: '' })
  const dept = { kinds: ['department'], departments: [{ id: 'd1', name: 'F' }] }
  assert.equal(scopeDraft(null, dept).scope_id, 'd1')
  assert.equal(scopeDraft({ scope_kind: 'workspace', scope_id: 'w1', route: 'ops' }, OPTIONS).route, 'ops')
})

test('problems are named before sending and the body is what the server takes', () => {
  assert.equal(scopeProblem({ scope_kind: 'department', scope_id: '' }), 'Choose the department.')
  assert.equal(scopeProblem({ scope_kind: 'workspace', scope_id: 'w1', fallback_only: true }), 'Only an organization channel can be fallback only.')
  assert.equal(scopeProblem({ scope_kind: 'org' }), '')
  assert.deepEqual(scopeBody({ scope_kind: 'workspace', scope_id: 'w1', fallback_only: true, route: ' ops ' }), { scope_kind: 'workspace', scope_id: 'w1', fallback_only: false, route: 'ops' })
  assert.deepEqual(scopeBody({ scope_kind: 'org', scope_id: 'x', fallback_only: true }), { scope_kind: 'org', scope_id: '', fallback_only: true, route: '' })
})

test('a department budget form is checked and formatted', () => {
  assert.equal(departmentBudgetBody({ limit: '0', warn: 80, enforce: 'warn' }).problem, 'Enter a limit above zero.')
  assert.equal(departmentBudgetBody({ limit: '10', warn: 101, enforce: 'warn' }).problem, 'Warn at a whole percent from 1 to 100.')
  assert.deepEqual(departmentBudgetBody({ limit: '250', warn: '75', enforce: 'block' }).body, { limit_usd: '250.00', warn_pct: 75, enforce: 'block' })
  assert.equal(departmentBudgetBody({ limit: '5', enforce: '' }).body.enforce, 'warn')
})

test('the budget line says what is left and what can still be given out', () => {
  assert.match(departmentBudgetLine({ has_budget: false }), /No department budget/)
  const ok = departmentBudgetLine({ has_budget: true, limit_usd: 200, spent_usd: 150, headroom_usd: 50, allocatable_usd: 50, over_allocated: false })
  assert.equal(ok, '$200.00 a month, $150.00 spent, $50.00 left. $50.00 can still be given to workspaces.')
  const over = departmentBudgetLine({ has_budget: true, limit_usd: 100, spent_usd: 120, headroom_usd: -20, allocatable_usd: 0, over_allocated: true })
  assert.match(over, /\$20\.00 over/)
  assert.match(over, /add up to more than this budget/)
})
