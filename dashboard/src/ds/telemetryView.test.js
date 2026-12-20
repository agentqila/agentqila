import test from 'node:test'
import assert from 'node:assert/strict'
import { fieldRows, levelRows, treatment, signalRows } from './telemetryView.js'

const cat = { levels: ['error', 'warn', 'info', 'debug'], groups: {
  local_only: [{ name: 'prompt', signal: 'traces', level: 'info' }],
  public: [{ name: 'model', signal: 'traces', level: 'info' }, { name: 'a_err', signal: 'logs', level: 'error' }],
  pseudonymized: [{ name: 'user', signal: 'traces', level: 'info' }] } }

test('telemetry: fields are ordered by class and local-only fields can never be sent', () => {
  const rows = fieldRows(cat)
  assert.deepEqual(rows.map((r) => r.name), ['a_err', 'model', 'user', 'prompt'])
  assert.equal(rows.at(-1).canSend, false)
  assert.equal(treatment('pseudonymized'), 'Replaced by a one-way hash')
  assert.deepEqual(fieldRows(null), [])
})

test('telemetry: level rows count only sendable fields', () => {
  const l = levelRows(cat, 'info')
  assert.deepEqual(l.map((r) => [r.name, r.fields, r.current]), [['error', 1, false], ['warn', 0, false], ['info', 2, true], ['debug', 0, false]])
  assert.equal(levelRows(null, '').length, 4)
  assert.deepEqual(signalRows({ signals: [{ name: 'traces', exported: null, failed: null }] }), [{ name: 'traces', exported: null, failed: null }])
})
