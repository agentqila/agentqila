import test from 'node:test'
import assert from 'node:assert/strict'
import { compactUsd, exactUsd } from './spendFormat.js'

test('compact spend by magnitude', () => {
  assert.equal(compactUsd(1.234), '$1.23')
  assert.equal(compactUsd(0), '$0.00')
  assert.equal(compactUsd(9.994), '$9.99')
  assert.equal(compactUsd(12.34), '$12.3')
  assert.equal(compactUsd(99.94), '$99.9')
  assert.equal(compactUsd(123.4), '$123')
  assert.equal(compactUsd(999.4), '$999')
  assert.equal(compactUsd(2504.31), '$2.5k')
  assert.equal(compactUsd(2000), '$2k')
  assert.equal(compactUsd(1_234_567), '$1.2M')
})

test('rounding never makes a bucket overflow its own width', () => {
  assert.equal(compactUsd(9.999), '$10.0')
  assert.equal(compactUsd(99.99), '$100')
  assert.equal(compactUsd(999.6), '$1k')
  assert.equal(compactUsd(999_960), '$1M')
  for (const v of [9.999, 99.99, 999.6, 999_960, 123456789]) assert.ok(compactUsd(v).length <= 6, compactUsd(v))
})

test('junk reads as zero; the exact figure keeps cents and thousands separators', () => {
  for (const v of [NaN, undefined, null, -5, 'x']) assert.equal(compactUsd(v), '$0.00')
  assert.equal(exactUsd(2504.31), '$2,504.31')
  assert.equal(exactUsd(0), '$0.00')
  assert.equal(exactUsd(undefined), '$0.00')
})
