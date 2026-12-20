import test from 'node:test'
import assert from 'node:assert/strict'
import { normalizeToast, pushToast, MAX_TOASTS, AUTO_CLOSE_MS } from './toasts.js'

test('an error toast is sticky, announced as an alert, and worded (never a raw code or JavaScript text)', () => {
  const t = normalizeToast({ type: 'error', message: 'temporarily_unavailable' })
  assert.equal(t.sticky, true); assert.equal(t.duration, null); assert.equal(t.role, 'alert')
  assert.match(t.message, /could not answer just now/)
  assert.doesNotMatch(normalizeToast({ type: 'error', message: "Cannot read properties of undefined (reading 'x')" }).message, /undefined|reading/)
  assert.equal(normalizeToast({ type: 'error', message: 'Saved nothing: the name is empty' }).message, 'Saved nothing: the name is empty')
})

test('other toasts close by themselves and are announced politely', () => {
  for (const type of ['success', 'info', 'warning']) { const t = normalizeToast({ type, message: 'ok', duration: 6000 }); assert.equal(t.sticky, false); assert.equal(t.role, 'status'); assert.equal(t.duration, 6000) }
  assert.equal(normalizeToast({ message: 'hello' }).duration, AUTO_CLOSE_MS)
  assert.equal(normalizeToast({ message: 'hello' }).type, 'info')
})

test('the list keeps at most five and pushes out a self-closing toast before a sticky error', () => {
  let list = []
  list = pushToast(list, normalizeToast({ type: 'error', message: 'forbidden' }), 1)
  for (let i = 2; i <= MAX_TOASTS + 2; i++) list = pushToast(list, normalizeToast({ type: 'info', message: `n${i}` }), i)
  assert.equal(list.length, MAX_TOASTS)
  assert.equal(list[0].id, 1, 'the error is still there')
  list = [1, 2, 3, 4, 5].reduce((l, i) => pushToast(l, normalizeToast({ type: 'error', message: 'forbidden' }), i), [])
  list = pushToast(list, normalizeToast({ type: 'error', message: 'busy' }), 6)
  assert.deepEqual(list.map(t => t.id), [2, 3, 4, 5, 6], 'only errors: the oldest goes')
})
