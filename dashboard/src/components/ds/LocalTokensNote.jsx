import { useEffect, useState } from 'react'
import { useStore } from '../../store'
import { localWorkspacesOn, tokensNoteFor } from '../../ds/workspaceMode'
import { wsApi } from '../../workspaceApi'

// On a local install with workspaces the proxy attributes every request (token, else mapped client profile, else the
// Default workspace); the note states the install's token enforcement once the server has answered.
export default function LocalTokensNote() {
  const local = localWorkspacesOn(useStore(s => s.catalogContext))
  const [enforcement, setEnforcement] = useState(null)
  useEffect(() => {
    if (!local) return undefined
    let live = true
    wsApi.attribution('ws_default').then(d => { if (live && d) setEnforcement(d.enforcement) }).catch(() => {})
    return () => { live = false }
  }, [local])
  if (!local) return null
  return <p className="text-xs text-amber-200 rounded border border-amber-500/30 bg-amber-500/[0.07] px-3 py-2" data-testid="local-tokens-note" role="note">{tokensNoteFor(enforcement)}</p>
}
