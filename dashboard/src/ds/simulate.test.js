import test from 'node:test'
import assert from 'node:assert/strict'
import { simulateCommand, simClaim } from './simulate.js'

const schema = { metrics: ['knowledge_retention', 'role_adherence'], routes: ['main'] }

test('the command is built only from values the server offered', () => {
  assert.match(simulateCommand(schema, { route: 'main', metrics: ['role_adherence'], replay: true }), /^agentqila eval simulate .* --route main --metrics role_adherence .*--replay /)
  assert.match(simulateCommand(schema, { route: 'main', metrics: ['role_adherence'], replay: false }), /--max-cost-usd/)
  assert.equal(simulateCommand(schema, { route: 'http://x', metrics: ['role_adherence'] }), null)
  assert.equal(simulateCommand(schema, { route: 'main', metrics: ['nope'] }), null)
  assert.equal(simulateCommand(schema, { route: 'main', metrics: [] }), null)
  assert.equal(simulateCommand(null, { route: 'main', metrics: ['x'] }), null)
})

test('a conversation without receipts makes no claim', () => {
  assert.match(simClaim({ measured: false }), /^No claim/)
  assert.match(simClaim({ measured: true }), /^Measured/)
  assert.equal(simClaim(null), '')
})
