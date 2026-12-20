import { test } from 'node:test'
import assert from 'node:assert/strict'
import { SIGNED_OUT, allVerified, CONTENT_FORBIDDEN, CONTENT_NONE, contentNote, contentState, readContent, storageBanner } from './contentState.js'

test('a refused read says the role cannot see stored text', () => {
  assert.deepEqual(contentState(403, { error: "forbidden: role 'viewer' lacks 'content'" }),
    { kind: 'forbidden', message: CONTENT_FORBIDDEN })
  assert.equal(contentState(403, null).kind, 'forbidden')
})

test('text that was not kept says storage is off by default', () => {
  const s = contentState(200, { stored: false, error: 'No stored text for this call. Content storage is off by default; ...' })
  assert.equal(s.kind, 'not_stored')
  assert.match(s.message, /No stored text/)
  assert.equal(contentState(200, { stored: false }).message, CONTENT_NONE)
})

test('stored text names its protection', () => {
  assert.deepEqual(contentState(200, { stored: true, protection: 'redacted', original: 'x' }),
    { kind: 'ok', message: 'Stored redacted: PII and secrets replaced.' })
  assert.match(contentState(200, { stored: true, protection: 'legacy' }).message, /before redaction/)
  assert.match(contentState(200, { stored: true, protection: 'tokenized' }).message, /vault tokens/)
})

test('server failures are shown as errors', () => {
  assert.deepEqual(contentState(500, { error: 'boom' }), { kind: 'error', message: 'boom' })
  assert.equal(contentState(502, null).message, 'HTTP 502')
})

test('readContent marks every non-ok state as an error the panels already check', async () => {
  const forbidden = await readContent({ status: 403, json: async () => ({ error: 'forbidden' }) })
  assert.equal(forbidden.error, CONTENT_FORBIDDEN)
  const ok = await readContent({ status: 200, json: async () => ({ stored: true, protection: 'redacted', original: 'a' }) })
  assert.equal(ok.error, undefined)
  assert.equal(ok.original, 'a')
  const broken = await readContent({ status: 200, json: async () => { throw new Error('not json') } })
  assert.equal(broken.error, CONTENT_NONE)
})

test('contentNote falls back to the not-stored sentence', () => {
  assert.equal(contentNote(undefined), CONTENT_NONE)
  assert.equal(contentNote({ _state: { kind: 'forbidden', message: CONTENT_FORBIDDEN } }), CONTENT_FORBIDDEN)
})

test('the storage banner is the server sentence', () => {
  assert.equal(storageBanner({ message: 'Content storage is off. x' }), 'Content storage is off. x')
  assert.equal(storageBanner(null), '')
})

test('a 401 is signed out, not a role problem', () => {
  assert.deepEqual(contentState(401, null), { kind: 'signed_out', message: SIGNED_OUT })
  assert.match(SIGNED_OUT, /sign in again/)
})

test('compliance is green only when a verify finished with nothing failed or incomplete', () => {
  assert.equal(allVerified({ verified: 5, failed: 0, incomplete: 0 }, 0, 0), true)
  assert.equal(allVerified({ verified: 5, failed: 0, incomplete: 2 }, 5, 5), false)
  assert.equal(allVerified({ verified: 5, failed: 1, incomplete: 0 }, 5, 5), false)
  assert.equal(allVerified({ verified: 0, failed: 0, incomplete: 0 }, 5, 5), false)
  assert.equal(allVerified(null, 3, 3), true)
  assert.equal(allVerified(null, 0, 0), false)
})

import { contentState as _cs, contentNote as _cn, MASK as _MASK } from './contentState.js'
import _test from 'node:test'
import _assert from 'node:assert/strict'
_test('withheld (encrypted or sealed) content shows a marked placeholder, not the "storage is off" text', () => {
  const data = { original: '', compressed: '', protection: 'sealed', withheld: true }
  assert_ok(_cs(200, data).kind === 'withheld')
  const note = _cn({ ...data, _state: _cs(200, data) })
  _assert.ok(note.startsWith(_MASK) && /Sealed/.test(note) && !/off by default/.test(note))
})
function assert_ok(v) { _assert.ok(v) }
