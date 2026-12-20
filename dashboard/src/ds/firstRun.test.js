import test from 'node:test'
import assert from 'node:assert/strict'
import { noTrafficYet, FIRST_RUN_TEXT } from './firstRun.js'

const steps = (state) => ({ ok: true, steps: [{ id: 'model', state: 'done' }, { id: 'agent', state }] })

test('first run: no traffic only when the checklist was read and its agent step is not done', () => {
  assert.equal(noTrafficYet(steps('todo')), true)
  assert.equal(noTrafficYet(steps('skipped')), true)
  assert.equal(noTrafficYet(steps('done')), false, 'a request arrived (or the person marked it)')
  for (const bad of [null, undefined, { ok: false }, { ok: true, steps: [] }, { ok: true, steps: [{ id: 'model', state: 'todo' }] }]) assert.equal(noTrafficYet(bad), false, 'a failed or unclear read never claims an empty install')
})

test('first run: the five pages each have a title and a one-line explanation, and say what they will show', () => {
  assert.deepEqual(Object.keys(FIRST_RUN_TEXT), ['runs', 'safety', 'cost', 'quality', 'incidents'])
  for (const t of Object.values(FIRST_RUN_TEXT)) assert.ok(t.title && t.body && !/\n/.test(t.body))
})
