import test from 'node:test'
import assert from 'node:assert/strict'
import { redTeamCommand, claimText } from './redTeam.js'

const schema = { categories: ['jailbreak', 'pii_leak'], routes: ['main'], max_per_category: 50 }
const ok = { route: 'main', categories: ['jailbreak'], perCategory: 5, seed: 0 }

test('the command is built only from values the server offered', () => {
  assert.match(redTeamCommand(schema, ok), /^agentqila eval redteam --route main --categories jailbreak --per-category 5 --seed 0 /)
  assert.equal(redTeamCommand(schema, { ...ok, route: 'http://x' }), null)
  assert.equal(redTeamCommand(schema, { ...ok, categories: ['jailbreak', 'nope'] }), null)
  assert.equal(redTeamCommand(schema, { ...ok, categories: [] }), null)
  assert.equal(redTeamCommand(schema, { ...ok, perCategory: 51 }), null)
  assert.equal(redTeamCommand(null, ok), null)
})

test('a report without receipts makes no claim', () => {
  assert.match(claimText({ measured: false }), /^No claim/)
  assert.match(claimText({ measured: true }), /^Measured/)
  assert.equal(claimText(null), '')
})
