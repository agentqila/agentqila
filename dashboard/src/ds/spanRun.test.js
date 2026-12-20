import test from 'node:test'
import assert from 'node:assert/strict'
import { runChip, showRowRun } from './spanRun.js'

const RUN = '11111111-2222-4333-8444-555555555555'

test('runChip: short id with the full id as title, No run when absent or invalid', () => {
  assert.deepEqual(runChip(RUN), { runId: RUN, text: 'Run 11111111', title: RUN, muted: false })
  for (const v of [null, undefined, '', 'not-a-run']) {
    const c = runChip(v)
    assert.equal(c.text, 'No run')
    assert.equal(c.muted, true)
    assert.equal(c.runId, '')
  }
})

test('showRowRun: always outside a run view, else only a different run (a null run differs)', () => {
  assert.equal(showRowRun(RUN, ''), true)
  assert.equal(showRowRun(RUN, RUN), false)
  assert.equal(showRowRun(RUN.toUpperCase(), RUN), false)
  assert.equal(showRowRun(null, RUN), true)
})
