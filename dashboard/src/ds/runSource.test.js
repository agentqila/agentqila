import test from 'node:test'
import assert from 'node:assert/strict'
import { notCarriedFor, sourceLine, noticeFor, structureOf, structureLine } from './runSource.js'

const src = {
  path: 'embedded',
  not_carried: [
    { surface: 'Context', what: 'The context pieces', why: 'not uploaded', reason: 'not_uploaded' },
    { surface: 'Heat', what: 'Compression stages', why: 'none', reason: 'not_uploaded' },
    { surface: 'Turns', what: 'Prompt and reply text', why: 'content setting', reason: 'by_design_privacy' },
    { surface: 'Trace', what: 'Prompt and reply text', why: 'content setting', reason: 'by_design_privacy' },
  ],
}

test('a tab sees only the entries of its own surfaces, overview sees all', () => {
  assert.deepEqual(notCarriedFor(src, 'context').map((e) => e.surface), ['Context'])
  assert.deepEqual(notCarriedFor(src, 'heatmap').map((e) => e.surface), ['Heat'])
  assert.equal(notCarriedFor(src, 'overview').length, 4)
  assert.deepEqual(notCarriedFor(src, 'advisor'), [])
  assert.deepEqual(notCarriedFor(null, 'context'), [])
})

test('the notice names the cause and is shown for embedded runs even with nothing missing', () => {
  const n = noticeFor(src, 'turns')
  assert.equal(n.show, true)
  assert.equal(n.items[0].reasonLabel, 'by design (privacy)')
  assert.equal(n.emptyBecause, true)
  const full = noticeFor({ path: 'embedded', not_carried: [] }, 'context')
  assert.equal(full.show, true)
  assert.match(full.title, /every fact/)
  assert.equal(noticeFor({ path: 'proxy', not_carried: [] }, 'context').show, false)
  assert.equal(noticeFor({ path: null, not_carried: [] }, 'context').show, false)
  assert.equal(noticeFor(undefined, 'context').show, false)
})

test('the source line says where the run came in and counts what is missing', () => {
  assert.match(sourceLine(src), /embedded SDK: 4 surfaces/)
  assert.equal(sourceLine({ path: 'proxy', not_carried: [] }), 'Recorded by the proxy.')
  assert.equal(sourceLine({}), '')
})

test('structure is shown only for a run that has an execution tree, nothing invented', () => {
  assert.equal(structureOf({ available: true, nodes: 0 }), null)
  assert.equal(structureOf({ available: false }), null)
  assert.equal(structureLine(undefined), '')
  const s = { available: true, nodes: 7, failed: 1, recovered_failures: 1, approvals_pending: 0, coverage_ratio: 1 }
  assert.equal(structureLine(s), '7 nodes, 1 failed, 1 recovered, 0 approvals pending, 100% covered')
  assert.equal(structureLine({ ...s, coverage_ratio: null }).includes('% covered'), false)
})
