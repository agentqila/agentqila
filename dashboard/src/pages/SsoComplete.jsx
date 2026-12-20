import { useEffect, useRef, useState } from 'react'
import { setAuthToken } from '../api'
import { exchangeResult, releaseSsoCode } from '../ssoSignIn'
import Alert from '../components/ds/Alert'
import PreAuth from '../components/ds/PreAuth'

// `/#/sso?code=...` (the provider callback's redirect): redeem the one-time code for a session, like a password
// sign-in. The code was already taken out of the address bar (takeSsoCode); a failure names the problem and links back.
export default function SsoComplete({ code, onLogin, onDone }) {
  const [error, setError] = useState('')
  const started = useRef(false)

  useEffect(() => {
    if (started.current) return
    started.current = true
    ;(async () => {
      try {
        const res = await fetch('/api/auth/oidc/exchange', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code }),
          credentials: 'same-origin',
        })
        const body = await res.json().catch(() => null)
        const out = exchangeResult(res.status, body)
        releaseSsoCode()
        if (out.error) { setError(out.error); return }
        setAuthToken(out.token)
        onDone && onDone()
        onLogin(out.user)
      } catch (e) {
        releaseSsoCode()
        setError('Connection failed')
      }
    })()
  }, [])

  return (
    <PreAuth testid="sso-complete">
      <div className="cc-pre-card center">
        {error ? (
          <>
            <div className="cc-pre-bad">Single sign-on did not complete</div>
            <Alert>{error}</Alert>
            <button type="button" onClick={() => onDone && onDone()} className="cc-pre-btn ghost">Back to sign in</button>
          </>
        ) : <div className="cc-pre-wait">Signing in…</div>}
      </div>
    </PreAuth>
  )
}
