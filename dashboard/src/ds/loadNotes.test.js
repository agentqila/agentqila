import test from 'node:test'
import assert from 'node:assert/strict'
import { describeFailures, failureText, readFailures, softFailure, withNote } from './loadNotes.js'

test('a soft failure keeps the empty value and carries the error', () => {
  assert.deepEqual(softFailure(new Error('HTTP 500'), []), { loading: false, data: [], error: 'HTTP 500' })
  assert.deepEqual(softFailure(new Error('x'), null).data, null)
})

test('a scope change shows nothing', () => {
  const abort = Object.assign(new Error('aborted'), { name: 'AbortError' })
  assert.equal(softFailure(abort, null), null)
  assert.deepEqual(withNote([], 'a', abort), [])
})

test('failures are collected from loads and notes and described once', () => {
  const list = readFailures([['quality alerts', { error: 'HTTP 503' }], ['models', { error: '' }]],
    [{ label: 'moderation', error: 'offline' }])
  assert.deepEqual(list.map(f => f.label), ['quality alerts', 'moderation'])
  const text = describeFailures(list)
  assert.match(text, /quality alerts \(HTTP 503\); moderation \(offline\)/)
  assert.match(text, /not an absence of data/)
  assert.doesNotMatch(text, /something went wrong/i)
  assert.equal(describeFailures([]), '')
})

test('withNote replaces an earlier note of the same label; failureText has a default', () => {
  const a = withNote([], 'x', new Error('The first read failed'))
  const b = withNote(a, 'x', new Error('The second read failed'))
  assert.deepEqual(b, [{ label: 'x', error: 'The second read failed' }])
  assert.match(failureText(undefined), /did not answer/)
})

test('trapRead records the failure and resolves to the soft value', async () => {
  const { trapRead } = await import('./loadNotes.js')
  const failed = []
  const v = await Promise.reject(new Error('HTTP 502')).catch(trapRead(failed, 'tree', []))
  assert.deepEqual(v, [])
  assert.deepEqual(failed, [{ label: 'tree', error: 'HTTP 502' }])
  const abort = Object.assign(new Error('a'), { name: 'AbortError' })
  assert.equal(await Promise.reject(abort).catch(trapRead(failed, 'x')), null)
  assert.equal(failed.length, 1)
})

test('the same label is listed once', () => {
  assert.equal(readFailures([], [{ label: 'a', error: 'x' }, { label: 'a', error: 'y' }]).length, 1)
})

test('readOk returns the body of an ok answer and throws on an error status', async () => {
  const { readOk } = await import('./loadNotes.js')
  assert.deepEqual(await readOk(async () => ({ ok: true, json: async () => ({ a: 1 }) }), '/x'), { a: 1 })
  await assert.rejects(readOk(async () => ({ ok: false, status: 503 }), '/x'), /HTTP 503/)
})

test('failureText words a server code and never shows raw JavaScript text', () => {
  assert.match(failureText(new Error('temporarily_unavailable')), /could not answer just now/)
  assert.doesNotMatch(failureText(new TypeError("Cannot read properties of undefined (reading 'x')")), /undefined|reading/)
})
