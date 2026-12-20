import test from 'node:test'
import assert from 'node:assert/strict'
import {
  KINDS, MAX_TOKENS, MIN_TOKENS, TOOL_DEFAULT, budgetsFromForm, defaultText, formFromBudgets, formProblem, isDirty,
  toolNameProblem, valueProblem,
} from './contextBudgets.js'

test("the bounds and defaults are the compiler's (CT25)", () => {
  assert.deepEqual([MIN_TOKENS, MAX_TOKENS, TOOL_DEFAULT], [200, 200000, 6000])
  assert.deepEqual(KINDS.map(k => [k.key, k.def]), [['code', 4000], ['document', 6000], ['table', 2000]])
  assert.equal(defaultText(6000), 'default 6,000')
})

test('a value is empty (default), off (null) or a whole number in range', () => {
  for (const ok of ['', ' ', 'off', 'OFF', '200', '200000', '6000']) assert.equal(valueProblem(ok), '', ok)
  for (const bad of ['199', '200001', '1.5', '-5', 'abc', '1e3', '12345678']) assert.notEqual(valueProblem(bad), '', bad)
})

test('a tool name is 1 to 128 characters, no control characters, listed once', () => {
  assert.equal(toolNameProblem('Bash'), '')
  assert.equal(toolNameProblem('x'.repeat(128)), '')
  assert.notEqual(toolNameProblem(''), '')
  assert.notEqual(toolNameProblem('x'.repeat(129)), '')
  assert.notEqual(toolNameProblem('a\nb'), '')
  assert.notEqual(toolNameProblem('Bash', ['*', 'Bash']), '')
})

test('the form round-trips the server answer, null as off and missing as empty', () => {
  const b = { tool: { '*': 3000, Bash: 500, Read: null }, code: 1200, table: null }
  const f = formFromBudgets(b)
  assert.deepEqual(f, { tool: '3000', tools: [{ name: 'Bash', value: '500' }, { name: 'Read', value: 'off' }],
    code: '1200', document: '', table: 'off' })
  assert.deepEqual(budgetsFromForm(f), b)
  assert.deepEqual(formFromBudgets(null), { tool: '', tools: [], code: '', document: '', table: '' })
  assert.deepEqual(budgetsFromForm(formFromBudgets({})), {})
})

test('empty means the default: nothing is sent for an empty field', () => {
  assert.deepEqual(budgetsFromForm({ tool: '', tools: [], code: ' ', document: '', table: '' }), {})
  assert.deepEqual(budgetsFromForm({ tool: '', tools: [{ name: ' Bash ', value: '2000' }], code: '', document: '', table: '' }),
    { tool: { Bash: 2000 } })
})

test('the form is checked before it is sent', () => {
  const base = { tool: '', tools: [], code: '', document: '', table: '' }
  assert.equal(formProblem(base), '')
  assert.match(formProblem({ ...base, code: '50' }), /Between 200 and 200000/)
  assert.match(formProblem({ ...base, tools: [{ name: '', value: '500' }] }), /tool name/)
  assert.match(formProblem({ ...base, tools: [{ name: 'Bash', value: '' }] }), /give it a budget/)
  assert.match(formProblem({ ...base, tools: [{ name: 'Bash', value: '500' }, { name: 'Bash', value: '600' }] }), /Already listed/)
  assert.match(formProblem({ ...base, tools: [{ name: '*', value: '500' }] }), /Already listed/)
  assert.equal(formProblem({ ...base, tools: [{ name: 'Bash', value: 'off' }] }), '')
})

test('dirty is a change of what would be sent, not of how it is typed', () => {
  const b = { tool: { Bash: 2000 }, code: 1000 }
  assert.equal(isDirty(b, formFromBudgets(b)), false)
  assert.equal(isDirty(b, { ...formFromBudgets(b), code: '1001' }), true)
  assert.equal(isDirty({}, formFromBudgets({})), false)
  assert.equal(isDirty(b, { tool: '', tools: [], code: '', document: '', table: '' }), true)
})
