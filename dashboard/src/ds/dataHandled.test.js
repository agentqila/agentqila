import test from 'node:test'
import assert from 'node:assert/strict'
import { dataHandledModel, dataHandledGuide, NOTE } from './dataHandled.js'

const D = { days: 7, requests: 40, personal_data: { requests: 6, detections: 9, redacted: 3, blocked: 1, passed: 2 },
  secret: { requests: 4, detections: 5, blocked: 1 }, stored: { redacted: 7, tokenized: 3, restorable: 2 }, vault_tokens: 11, restored: 2, vault_key: true }

test('data handled: only personal data and secrets are tracked; the rest say so', () => {
  const m = dataHandledModel(D)
  assert.equal(m.note, NOTE); assert.equal(m.window, 'last 7 days')
  const by = Object.fromEntries(m.classes.map(c => [c.id, c]))
  for (const id of ['public', 'internal', 'regulated']) { assert.equal(by[id].tracked, false); assert.equal(by[id].text, 'not tracked'); assert.equal(by[id].detections, null) }
  assert.equal(by.personal.detections, 9)
  assert.deepEqual(by.personal.handling.map(h => [h.label, h.count]), [['passed', 2], ['redacted', 3], ['blocked', 1]])
  assert.equal(by.personal.text, '6 requests: 2 passed, 3 redacted, 1 blocked')
  assert.equal(by.secret.handling[1].count, 3)
  assert.deepEqual(m.tokenization, { tokenized: 3, restored: 2, vault: 'on', vault_tokens: 11, stored_redacted: 7 })
})

test('data handled: no answer means nothing is invented', () => {
  for (const bad of [null, undefined, {}, { personal_data: {} }]) {
    const m = dataHandledModel(bad)
    assert.ok(m.classes.every(c => !c.tracked)); assert.equal(m.tokenization, null); assert.equal(m.window, '')
  }
  const none = dataHandledModel({ ...D, personal_data: { requests: 0, detections: 0, redacted: 0, blocked: 0, passed: 0 } })
  assert.equal(none.classes.find(c => c.id === 'personal').text, 'none seen')
  assert.equal(dataHandledModel({ ...D, vault_key: false }).tokenization.vault, 'off')
})

test('data handled guide: personal data that passed asks for a rule review, otherwise nothing to do', () => {
  assert.equal(dataHandledGuide(dataHandledModel(D), '/guard').action.to, '/guard')
  const clean = dataHandledModel({ ...D, personal_data: { requests: 1, detections: 1, redacted: 1, blocked: 0, passed: 0 } })
  assert.equal(dataHandledGuide(clean, '/guard').healthy, true)
})

test('dataHandled: the Trend cell carries the server counts of both windows, never a verdict, and is null without them', async () => {
  const { dataHandledModel, dataHandledRows } = await import('./dataHandled.js')
  const base = { days: 7, personal_data: { requests: 5, detections: 6, redacted: 1, blocked: 0, passed: 4 }, secret: { requests: 0, detections: 0, blocked: 0 }, stored: {}, vault_tokens: 0, restored: 0 }
  const rows = dataHandledRows(dataHandledModel({ ...base, trend: { personal_data: { now: 5, previous: 2 }, secret: { now: 0, previous: 0 } } }))
  assert.equal(rows.find(r => r.id === 'personal').trend.text, '5 now, 2 in the window before')
  assert.equal(rows.find(r => r.id === 'public').trend, undefined)
  assert.equal(dataHandledRows(dataHandledModel(base)).find(r => r.id === 'personal').trend, null)
})
