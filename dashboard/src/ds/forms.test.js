import test from 'node:test'
import assert from 'node:assert/strict'
import { validateFields } from './forms.js'

test('required fields must be filled: blank text, empty selection and an unchecked box all count as empty', () => {
  const fields = [
    { name: 'name', label: 'Name', type: 'text', required: true },
    { name: 'catalogs', label: 'Catalogs', type: 'multiselect', required: true },
    { name: 'agree', label: 'Agree', type: 'checkbox', required: true },
    { name: 'description', label: 'Description', type: 'textarea' },
  ]
  assert.deepEqual(validateFields(fields, { name: '   ', catalogs: [], agree: false }), {
    name: 'Name is required', catalogs: 'Catalogs is required', agree: 'Agree is required' })
  assert.deepEqual(validateFields(fields, {}), {
    name: 'Name is required', catalogs: 'Catalogs is required', agree: 'Agree is required' })
  assert.deepEqual(validateFields(fields, { name: 'Finance', catalogs: ['cat_f'], agree: true }), {})
})

test('numbers must be numbers within their range', () => {
  const fields = [{ name: 'days', label: 'Lifetime (days)', type: 'number', min: 1, max: 365 }]
  assert.deepEqual(validateFields(fields, { days: '90' }), {})
  assert.deepEqual(validateFields(fields, { days: 365 }), {})
  assert.deepEqual(validateFields(fields, { days: 'abc' }), { days: 'Lifetime (days) must be a number' })
  assert.deepEqual(validateFields(fields, { days: 0 }), { days: 'Lifetime (days) must be at least 1' })
  assert.deepEqual(validateFields(fields, { days: '366' }), { days: 'Lifetime (days) must be at most 365' })
  assert.deepEqual(validateFields(fields, { days: '' }), {}, 'optional and empty: no error')
})

test('a custom validate runs after the built-in checks and sees every value', () => {
  const fields = [
    { name: 'name', label: 'Name', required: true,
      validate: (v, all) => (all.taken.includes(v) ? 'A name must be unique in the organization.' : null) },
  ]
  assert.deepEqual(validateFields(fields, { name: 'Finance', taken: ['Finance'] }),
    { name: 'A name must be unique in the organization.' })
  assert.deepEqual(validateFields(fields, { name: 'Ops', taken: ['Finance'] }), {})
  assert.deepEqual(validateFields(fields, { name: '', taken: [] }), { name: 'Name is required' }, 'required wins')
  const throwing = [{ name: 'x', label: 'X', validate: () => { throw new Error('boom') } }]
  assert.deepEqual(validateFields(throwing, { x: 'y' }), { x: 'X is not valid' })
  assert.deepEqual(validateFields(null, {}), {})
})

test('a field with visible() false is not checked', () => {
  const fields = [{ name: 'a', label: 'A', required: true, visible: v => v.on === true }]
  assert.deepEqual(validateFields(fields, { on: false }), {})
  assert.deepEqual(validateFields(fields, { on: true }), { a: 'A is required' })
})
