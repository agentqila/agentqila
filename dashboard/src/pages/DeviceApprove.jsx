import { useEffect, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { useStore } from '../store'
import { deviceApi } from '../workspaceApi'
import { approveBody, codeFromSearch, grantText, memberWorkspaces, normalizeUserCode } from '../deviceApprove'
import PreAuth from '../components/ds/PreAuth'
import Alert from '../components/ds/Alert'

// /device (aq login, RFC 8628): the signed-in person confirms the code shown by `agentqila login` and picks the
// workspace the new token is for. The server checks membership and rate limits wrong codes.
export default function DeviceApprove() {
  const location = useLocation()
  const workspaces = memberWorkspaces(useStore(s => s.workspaces))
  const [raw, setRaw] = useState(() => codeFromSearch(location.search))
  const [ws, setWs] = useState(workspaces[0]?.id || '')
  // The workspace list may arrive after the first render: select the first member workspace when nothing is selected.
  useEffect(() => { if (!ws && workspaces[0]) setWs(workspaces[0].id) }, [ws, workspaces])
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState(null)
  const [error, setError] = useState('')
  const code = normalizeUserCode(raw)

  async function answer(approve) {
    const body = approveBody(raw, ws, approve)
    if (!body) { setError(approve ? 'Enter the code and choose a workspace.' : 'Enter the code.'); return }
    setBusy(true); setError('')
    try {
      await deviceApi.answer(body)
      setResult(approve ? 'approved' : 'denied')
    } catch (e) {
      setError(e.message || 'Could not answer the code.')
    } finally { setBusy(false) }
  }

  if (result) {
    return (
      <PreAuth testid="device-done">
        <div className="cc-pre-card center">
          <div className="cc-pre-title">{result === 'approved' ? 'Signed in' : 'Login denied'}</div>
          <div className="cc-pre-note">
            {result === 'approved' ? 'Return to your terminal; agentqila login finishes there.' : 'Nothing was issued.'}
          </div>
        </div>
      </PreAuth>
    )
  }
  return (
    <PreAuth testid="device-approve">
      <div className="cc-pre-card">
        <h1 className="cc-pre-title">Sign in a device</h1>
        <p className="cc-pre-note">Approve only a code you just saw in your own terminal.</p>
        <label className="cc-pre-label">Code
          <input value={raw} onChange={e => setRaw(e.target.value)} placeholder="BCDF-GHJK" data-testid="device-code"
            className="cc-pre-input mono" />
        </label>
        <label className="cc-pre-label">Workspace
          <select value={ws} onChange={e => setWs(e.target.value)} data-testid="device-workspace"
            className="cc-pre-input">
            {workspaces.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
          </select>
        </label>
        {ws && <p className="cc-pre-note" data-testid="device-grant">Approving gives the terminal {grantText(workspaces, ws)}.</p>}
        {error && <Alert>{error}</Alert>}
        <div className="cc-pre-actions">
          <button type="button" disabled={busy || !code || !ws} onClick={() => answer(true)} data-testid="device-approve-btn" className="cc-pre-btn">Approve</button>
          <button type="button" disabled={busy || !code} onClick={() => answer(false)} data-testid="device-deny-btn" className="cc-pre-btn ghost">Deny</button>
        </div>
      </div>
    </PreAuth>
  )
}
