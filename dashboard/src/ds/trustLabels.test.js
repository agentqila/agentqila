import test from 'node:test'
import assert from 'node:assert/strict'
import { trustView, LABEL_STYLE } from './trustLabels.js'

test('a payload without a trust object shows no badge', () => {
  assert.equal(trustView(null), null)
  assert.equal(trustView({}), null)
  assert.equal(trustView({ label: 5 }), null)
})

test('every label the server can send has a style, and an unknown one reads as estimated (the weakest)', () => {
  for (const id of ['proxy_observed', 'shadow_measured', 'client_reported', 'client_reported_unsigned', 'estimated']) assert.ok(LABEL_STYLE[id], id)
  assert.equal(trustView({ label: 'something_new' }).mark, 'est')
})

test('the tooltip carries the server reason and the words of every flag', () => {
  const v = trustView({ label: 'estimated', short: 'Estimated', reason: 'Not measured.', flags: ['unpriced', 'x_unknown'] })
  assert.match(v.tip, /^Estimated\. Not measured\./)
  assert.match(v.tip, /no price in the table/)
  assert.match(v.tip, /x_unknown/)
})
