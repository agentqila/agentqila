import test from 'node:test'
import assert from 'node:assert/strict'
import { fmtMoney, fmtTime, utcTitle, DASH } from './format.js'

test('money: one rule for every page', () => {
  assert.equal(fmtMoney(0), '$0.00')
  assert.equal(fmtMoney(0.004), '<$0.01')
  assert.equal(fmtMoney(0.004, { fine: 4 }), '$0.0040')
  assert.equal(fmtMoney(12.3456), '$12.35')
  assert.equal(fmtMoney(1234567.891), '$1,234,567.89')
  assert.equal(fmtMoney(-1.2), '-$1.20')
  assert.equal(fmtMoney(0.5, { digits: 3 }), '$0.500')
  assert.equal(fmtMoney('3'), '$3.00')
})

test('money: an unknown value is a dash, never $0', () => {
  for (const v of [null, undefined, '', NaN, 'abc']) assert.equal(fmtMoney(v), DASH)
  assert.equal(fmtMoney(null, { empty: 'n/a' }), 'n/a')
})

test('time: always carries its zone, in the viewer\'s zone unless one is given', () => {
  assert.equal(fmtTime('2026-11-14T17:41:00Z', { timeZone: 'UTC' }), 'Nov 14, 5:41 PM UTC')
  assert.equal(fmtTime('2026-11-14T17:41:00Z', { timeZone: 'UTC', year: true }), 'Nov 14, 2026, 5:41 PM UTC')
  assert.match(fmtTime('2026-11-14T17:41:00Z'), /(AM|PM) \S+$/, 'a zone abbreviation ends it')
  assert.equal(fmtTime(1794764460, { timeZone: 'UTC' }), fmtTime(1794764460000, { timeZone: 'UTC' }), 'seconds and milliseconds both work')
  assert.equal(fmtTime(null), DASH); assert.equal(fmtTime('nope', { empty: 'never' }), 'never')
})

test('time: the hover is the same instant in UTC', () => {
  assert.equal(utcTitle('2026-11-14T17:41:30Z'), '2026-11-14 17:41 UTC')
  assert.equal(utcTitle(''), '')
})
