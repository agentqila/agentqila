import test from 'node:test'
import assert from 'node:assert/strict'
import { exchangeResult, releaseSsoCode, ssoButton, ssoCodeFromHash, takeSsoCode } from './ssoSignIn.js'

test('the exchange code is read only from #/sso?code=', () => {
  assert.equal(ssoCodeFromHash('#/sso?code=abcDEF123_-xyz'), 'abcDEF123_-xyz')
  assert.equal(ssoCodeFromHash('#/sso?code='), '')
  assert.equal(ssoCodeFromHash('#/sso'), '')
  assert.equal(ssoCodeFromHash('#/other?code=abcdefgh12'), '')
  assert.equal(ssoCodeFromHash('#/sso?code=<script>'), '')
  assert.equal(ssoCodeFromHash(null), '')
})

test('taking the code removes it from the URL before anything else, once', () => {
  releaseSsoCode()
  const calls = []
  const loc = { hash: '#/sso?code=abcDEF123_-xyz', pathname: '/', search: '' }
  const hist = { replaceState: (...a) => calls.push(a) }
  assert.equal(takeSsoCode(loc, hist), 'abcDEF123_-xyz')
  assert.deepEqual(calls, [[null, '', '/']])
  assert.equal(takeSsoCode({ hash: '', pathname: '/', search: '' }, hist), 'abcDEF123_-xyz', 'held until released')
  releaseSsoCode()
  assert.equal(takeSsoCode({ hash: '', pathname: '/', search: '' }, hist), '')
  assert.equal(calls.length, 1, 'a page without the hash is left alone')
  // a malformed #/sso is cleared and yields no code
  assert.equal(takeSsoCode({ hash: '#/sso?code=!!', pathname: '/x', search: '?a=1' }, hist), '')
  assert.deepEqual(calls[1], [null, '', '/x?a=1'])
  releaseSsoCode()
})

test('the sign-in button appears only when SSO is on', () => {
  assert.equal(ssoButton(null), null)
  assert.equal(ssoButton({ enabled: false, provider_name: 'entra' }), null)
  assert.equal(ssoButton({ enabled: 'true' }), null)
  assert.deepEqual(ssoButton({ enabled: true, provider_name: 'Okta' }), { label: 'Sign in with Okta', href: '/auth/oidc/start' })
  assert.equal(ssoButton({ enabled: true, provider_name: ' ' }).label, 'Sign in with SSO')
})

test('an exchange answer is a session or an error', () => {
  assert.deepEqual(exchangeResult(200, { token: 't', username: 'bob', role: 'viewer' }), { token: 't', user: { username: 'bob', role: 'viewer' } })
  assert.equal(exchangeResult(400, { error: 'invalid or expired code' }).error, 'invalid or expired code')
  assert.ok(exchangeResult(200, {}).error)
  assert.ok(exchangeResult(500, null).error)
})
