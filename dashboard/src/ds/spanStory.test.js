import test from 'node:test'
import assert from 'node:assert/strict'
import { paramRun, spanStory, spanHops, connectTabAction, debugTabAction, verifiedRun } from './spanStory.js'
import { buildTrail } from './runPath.js'

const RUN = '11111111-1111-4111-8111-111111111111'
const ROOT = '22222222-1111-4111-8111-111111111111'

test('?run= on the span page: a run id or nothing', () => {
  assert.equal(paramRun(`run=${RUN}`), RUN)
  assert.equal(paramRun('run=../x'), '')
  assert.equal(paramRun(''), '')
})

test('span story: the span\'s own name and duration in its run; no run known says so', () => {
  assert.equal(spanStory({ name: 'Read', duration_ms: 1500 }, RUN).text, 'Read took 1.5s in run 11111111.')
  assert.equal(spanStory({ name: 'Read' }, '').text, 'Read: its run is not known on this page (open it from a run to see where it came from).')
  assert.equal(spanStory(null, RUN), null)
})

test('the root run is one click from a span: the run path starts at the root and ends at the span', () => {
  const runs = { [ROOT]: { id: ROOT }, [RUN]: { id: RUN, parent_run_id: ROOT } }
  const hops = spanHops('sp9', RUN, 'Read', runs)
  const t = buildTrail(hops)
  assert.equal(t.items[0].href, `/runs/${ROOT}`)
  assert.equal(t.items.at(-1).current, true)
  assert.equal(t.items.at(-1).label, 'Read')
  assert.deepEqual(spanHops('sp9', '', 'Read', {}), [])
})

test('one action per Connect and Debug tab, pointing to the next step (never the page itself)', () => {
  for (const t of ['connect', 'sources', 'playground']) { const a = connectTabAction(t); assert.ok(a.action.to && !a.action.to.endsWith(`/${t}`), t) }
  for (const t of ['held', 'setup', 'step']) assert.ok(debugTabAction(t, {}).action.to, t)
  assert.equal(debugTabAction('setup', { role: 'viewer' }).allowed, false)
  assert.equal(debugTabAction('held', { role: 'viewer' }).allowed, true)
  assert.equal(connectTabAction('nope'), null)
})

test('review: an unverified ?run= (fetch failed, null, 404) counts as no run; the run is used only when its read answered', () => {
  assert.equal(verifiedRun(RUN, { run: { run_id: RUN } }), RUN)
  assert.equal(verifiedRun(RUN, null), '')
  assert.equal(verifiedRun(RUN, { run: null }), '')
  assert.equal(verifiedRun(RUN, { run: { run_id: ROOT } }), '', 'an answer for another run is not a verification')
  assert.equal(verifiedRun('', { run: { run_id: RUN } }), '')
})

test('review: stepping through a held request needs write, not admin (the server checks write)', () => {
  assert.equal(debugTabAction('setup', { role: 'editor' }).allowed, true)
  const v = debugTabAction('setup', { role: 'viewer' })
  assert.equal(v.allowed, false); assert.equal(v.perm, 'write')
})
