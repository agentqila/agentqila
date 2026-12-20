import test from 'node:test'
import assert from 'node:assert/strict'
import { walkAncestry, ancestryCache } from './runPath.js'

const id = (n) => `${String(n).repeat(8)}-1111-4111-8111-111111111111`

test('walkAncestry reads parents until the root, caches each run, and stops at the cap', async () => {
  ancestryCache.clear()
  const db = { [id(1)]: { run_id: id(1) }, [id(2)]: { run_id: id(2), parent_run_id: id(1) } }
  const calls = []
  const fetchRun = async (rid) => { calls.push(rid); return { run: db[rid] } }
  const leaf = { run_id: id(3), parent_run_id: id(2), session_id: 's1' }
  const runs = await walkAncestry(leaf, fetchRun)
  assert.deepEqual(Object.keys(runs).sort(), [id(1), id(2), id(3)])
  assert.equal(runs[id(3)].id, id(3))
  assert.deepEqual(calls, [id(2), id(1)])
  await walkAncestry(leaf, fetchRun)
  assert.equal(calls.length, 2, 'second walk is served from the cache')
})

test('a failed or refused parent read ends the walk (the trail then says parent unknown)', async () => {
  ancestryCache.clear()
  const runs = await walkAncestry({ run_id: id(5), parent_run_id: id(4) }, async () => { throw new Error('HTTP 403') })
  assert.deepEqual(Object.keys(runs), [id(5)])
})

test('a deep chain is capped (no unbounded fetches)', async () => {
  ancestryCache.clear()
  let n = 0
  const fetchRun = async (rid) => { n++; return { run: { run_id: rid, parent_run_id: rid + 'x' } } }
  await walkAncestry({ run_id: 'r', parent_run_id: 'rx' }, fetchRun)
  assert.ok(n <= 8, `fetched ${n}`)
})
