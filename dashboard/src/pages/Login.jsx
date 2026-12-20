import { useEffect, useState } from 'react'
import { apiFetch, setAuthToken } from '../api'
import { BUNDLE_VERSION } from '../versionInfo'
import { ssoButton } from '../ssoSignIn'
import PreAuth from '../components/ds/PreAuth'

export default function Login({ onLogin }) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [sso, setSso] = useState(null)

  // Shared mode with SSO on: GET /api/auth/sso (public). Anything else (404 in local mode, a failure) shows no button.
  useEffect(() => {
    let live = true
    fetch('/api/auth/sso').then(r => (r.ok ? r.json() : null)).then(d => { if (live) setSso(ssoButton(d)) }).catch(() => {})
    return () => { live = false }
  }, [])

  const handleSubmit = async (e) => {
    e.preventDefault()
    setError('')
    setLoading(true)
    try {
      const res = await fetch('/api/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password }),
      })
      const data = await res.json()
      if (data.error) {
        setError(data.error)
      } else if (data.token) {
        setAuthToken(data.token)
        onLogin({ username: data.username, role: data.role })
      }
    } catch (err) {
      setError('Connection failed')
    }
    setLoading(false)
  }

  return (
    <PreAuth testid="login-page">
      <div className="cc-pre-col">
        <div className="cc-pre-brand">
          <div className="cc-pre-logo">AQ</div>
          <h1>AgentQila</h1>
          <p>AI control plane</p>
        </div>

        <form onSubmit={handleSubmit} className="cc-pre-card">
          <div>
            <label htmlFor="cc-username" className="cc-pre-label">Username</label>
            <input type="text" id="cc-username" value={username} onChange={e => setUsername(e.target.value)}
              autoFocus autoComplete="username" className="cc-pre-input" placeholder="admin" />
          </div>
          <div>
            <label htmlFor="cc-password" className="cc-pre-label">Password</label>
            <input type="password" id="cc-password" value={password} onChange={e => setPassword(e.target.value)}
              autoComplete="current-password" className="cc-pre-input" placeholder="••••••••" />
          </div>

          {error && <div className="cc-pre-err" role="alert">{error}</div>}

          <button type="submit" disabled={loading || !username || !password} className="cc-pre-btn">
            {loading ? 'Signing in...' : 'Sign In'}
          </button>

          {sso && <a href={sso.href} data-testid="sso-signin" className="cc-pre-btn ghost">{sso.label}</a>}

          <p className="cc-pre-note">
            First start: the admin password is printed in the dashboard's console. Lost it? Run cc-dashboard --reset-admin-password
          </p>
        </form>

        <p className="cc-pre-ver">AgentQila v{BUNDLE_VERSION}</p>
      </div>
    </PreAuth>
  )
}
