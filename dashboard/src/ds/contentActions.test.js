import test from 'node:test'
import assert from 'node:assert/strict'
import { purgeDays, purgeOld, purgeSentence, restoreContent, restoreOffer } from './contentActions.js'

const res = (status, body) => ({ ok: status >= 200 && status < 300, status, json: async () => body })

test('restore is offered only for tokenized text, enabled only when restorable and permitted', () => {
  assert.equal(restoreOffer({ protection: 'redacted' }, true).show, false)
  assert.equal(restoreOffer(null, true).show, false)
  assert.deepEqual(restoreOffer({ protection: 'tokenized', restorable: true }, true), { show: true, enabled: true, reason: '' })
  const noPerm = restoreOffer({ protection: 'tokenized', restorable: true }, false)
  assert.equal(noPerm.show, true); assert.equal(noPerm.enabled, false); assert.match(noPerm.reason, /admin/)
  assert.match(restoreOffer({ protection: 'tokenized', restorable: false }, true).reason, /secret/)
})

test('restore needs a reason, sends it, and reports a refusal in words', async () => {
  assert.match((await restoreContent(async () => res(200, {}), 'p', '  ')).message, /reason/)
  assert.match((await restoreContent(async () => res(200, {}), 'p', 'x'.repeat(401))).message, /too long/)
  let sent
  const ok = await restoreContent(async (u, o) => { sent = { u, o }; return res(200, { restored: true, original: 'secret text', complete: false, unresolved: 2 }) }, 'abc/1', 'audit case 7')
  assert.equal(sent.u, '/api/content/abc%2F1/restore')
  assert.deepEqual(JSON.parse(sent.o.body), { reason: 'audit case 7' })
  assert.deepEqual(ok, { ok: true, original: 'secret text', complete: false, unresolved: 2 })
  const no = await restoreContent(async () => res(409, { restored: false, reason: 'stored sealed: nothing was kept' }), 'p', 'why')
  assert.equal(no.ok, false); assert.match(no.message, /stored sealed/)
  assert.match((await restoreContent(async () => { throw new Error('offline') }, 'p', 'why')).message, /offline/)
})

test('purge days must be a whole number of at least 1', () => {
  assert.deepEqual(purgeDays('30'), { days: 30 })
  for (const bad of ['0', '-3', '1.5', 'abc', '']) assert.ok(purgeDays(bad).error, bad)
})

test('purge reports what it deleted and which tables it could not clean', async () => {
  const r = await purgeOld(async (u, o) => { assert.equal(u, '/api/admin/purge?retention_days=30'); assert.equal(o.method, 'POST'); return res(200, { purged: { cc_content: 5, cc_runs: -1 }, retention_days: 30 }) }, 30)
  assert.deepEqual(r.failed, ['cc_runs']); assert.equal(r.total, 5)
  assert.match(purgeSentence(r, 30), /Deleted 5 rows older than 30 days.*cc_runs/)
  const bad = await purgeOld(async () => res(400, { error: 'retention_days must be at least 1' }), 0)
  assert.equal(bad.ok, false); assert.match(purgeSentence(bad, 0), /Nothing was deleted/)
  assert.match(purgeSentence({ ok: true, total: 1, failed: [] }, 1), /1 row\b|1 rows older than 1 day\./)
})
