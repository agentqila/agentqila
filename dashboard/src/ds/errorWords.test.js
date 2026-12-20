import test from 'node:test'
import assert from 'node:assert/strict'
import { errorWords, codeWords, statusWords, ERROR_WORDS, GENERIC_ERROR, UNEXPECTED_ERROR, NETWORK_ERROR } from './errorWords.js'
import { errText } from '../runsShared.js'

test('a listed code becomes a sentence of what happened and what to do, with the code kept in brackets', () => {
  const w = errorWords('temporarily_unavailable')
  assert.match(w, /could not answer just now/); assert.match(w, /\(temporarily_unavailable\)$/)
  assert.match(errorWords('dashboards_unavailable'), /Dashboards could not be read/)
  assert.match(errorWords('forbidden'), /Ask an admin/)
})

test('an unknown code falls back to a generic sentence plus the code', () => {
  assert.equal(errorWords('quantum_flux_failed'), `${GENERIC_ERROR} (quantum_flux_failed)`)
  assert.equal(codeWords('zzz_new_code'), `${GENERIC_ERROR} (zzz_new_code)`)
})

test('raw JavaScript error text and stacks never reach a person', () => {
  for (const raw of ["Cannot read properties of undefined (reading 'map')", 'TypeError: x is not a function', 'foo is not defined', 'Unexpected token < in JSON at position 0', 'Error: boom\n    at render (http://localhost/assets/index-abc.js:1:2)', new TypeError('nope')]) {
    const w = errorWords(raw)
    assert.equal(w, UNEXPECTED_ERROR, String(raw))
    assert.doesNotMatch(w, /undefined|TypeError|reading|index-abc|position/)
  }
  assert.equal(errorWords(new TypeError('Failed to fetch')), NETWORK_ERROR)
  assert.equal(errorWords('Failed to fetch'), NETWORK_ERROR)
})

test('a sentence the server wrote for people is kept; a bare status gets a sentence; nothing is a blank', () => {
  assert.equal(errorWords('invalid run id'), 'invalid run id')
  assert.equal(errorWords('request failed (HTTP 502)'), statusWords(502))
  assert.match(statusWords(500), /\(HTTP 500\)/); assert.match(statusWords(429), /Wait a minute/); assert.match(statusWords(401), /Sign in/)
  assert.equal(errorWords(null), GENERIC_ERROR); assert.equal(errorWords(''), GENERIC_ERROR)
  assert.match(errorWords({ status: 403 }), /Ask an admin/)
  assert.match(errorWords({ code: 'rate_limited' }), /Too many requests/)
})

test('errText (the old call sites) uses the same words, and every listed sentence says what to do or what happened', () => {
  assert.match(errText(new Error('temporarily_unavailable')), /could not answer just now/)
  for (const [code, text] of Object.entries(ERROR_WORDS)) assert.ok(text.length > 20 && /[.!]$/.test(text), code)
})

test('an ordinary sentence containing "at" is not mistaken for a stack', () => {
  assert.equal(errorWords('Needs at least (one) member'), 'Needs at least (one) member')
})
