import test from 'node:test'
import assert from 'node:assert/strict'
import { errorWords, forbiddenWords } from './errorWords.js'
import { stepStates, saveFailWords } from './firstAgent.js'

const WORDS = 'This setting applies to the whole installation. Ask an installation administrator.'

test('403 install_admin_required is one sentence everywhere', () => {
  assert.equal(forbiddenWords('install_admin_required', 'page words'), WORDS)
  assert.equal(forbiddenWords('org_wide_view', 'page words'), 'page words')
  assert.equal(forbiddenWords(undefined, 'page words'), 'page words')
  assert.equal(errorWords('install_admin_required'), `${WORDS} (install_admin_required)`)
})

test('the first-agent page words an install-wide refusal the same way', () => {
  assert.ok(stepStates({ keys: { forbidden: true, code: 'install_admin_required' } }).every(s => s.why === WORDS))
  assert.equal(saveFailWords(403, { error: 'install_admin_required' }).text, WORDS)
})
