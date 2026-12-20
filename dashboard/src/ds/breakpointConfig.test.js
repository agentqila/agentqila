import test from 'node:test'
import assert from 'node:assert/strict'
import { loadBreakpointEvents, saveBreakpointConditions } from './breakpointConfig.js'

const res = (status, body) => ({ ok: status >= 200 && status < 300, status, json: async () => body })

test('events are read from the response body, never the Response itself', async () => {
  assert.deepEqual(await loadBreakpointEvents(async () => res(200, [{ a: 1 }])), [{ a: 1 }])
  assert.deepEqual(await loadBreakpointEvents(async () => res(500, { detail: 'x' })), [])
  assert.deepEqual(await loadBreakpointEvents(async () => res(200, { not: 'a list' })), [])
  assert.deepEqual(await loadBreakpointEvents(async () => { throw new Error('down') }), [])
})

test('a save is ok only when the server accepted it', async () => {
  let sent
  const ok = await saveBreakpointConditions(async (u, o) => { sent = { u, o }; return res(200, {}) }, [{ name: 'a' }])
  assert.equal(ok.ok, true)
  assert.equal(sent.u, '/api/breakpoints/configure')
  assert.deepEqual(JSON.parse(sent.o.body), { conditions: [{ name: 'a' }] })
  const refused = await saveBreakpointConditions(async () => res(403, {}), [])
  assert.equal(refused.ok, false)
  assert.match(refused.message, /may not change/)
  const failed = await saveBreakpointConditions(async () => { throw new Error('offline') }, [])
  assert.equal(failed.ok, false)
  assert.match(failed.message, /offline/)
  assert.doesNotMatch(refused.message + failed.message, /something went wrong/i)
})
