import test from 'node:test'
import assert from 'node:assert/strict'
import { asOfText, isApproximate } from './asOf.js'

test('formats the as_of stamp in UTC', () => {
  assert.equal(asOfText({ as_of: '2026-11-05T09:05:07.250Z' }), 'as of 09:05:07 UTC')
})
test('says nothing without a usable stamp', () => {
  assert.equal(asOfText(null), '')
  assert.equal(asOfText({}), '')
  assert.equal(asOfText({ as_of: 'nonsense' }), '')
  assert.equal(asOfText({ as_of: 5 }), '')
})
test('marks approximate percentiles', () => {
  assert.equal(isApproximate({ approximate: true }), true)
  assert.equal(isApproximate({ approximate: false }), false)
  assert.equal(isApproximate(null), false)
})
