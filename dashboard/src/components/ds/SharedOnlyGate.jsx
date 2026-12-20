import { useEffect, useState } from 'react'
import { apiFetch, isScopeChange } from '../../api'
import { localWorkspacesOn, probeUrl, sharedOnlyFrom } from '../../ds/workspaceMode'
import { useStore } from '../../store'
import SharedOnlyNotice from './SharedOnlyNotice'

// A page whose backend may refuse on a local install: reads the page's first request once (LOCAL_PROBES) and, when the
// server answers a shared-only 404, shows the notice for the server's own `code` and `reason`; any other answer lets the page
// render and deal with it. Outside a local install with workspaces it renders the page at once, with no extra request.
export default function SharedOnlyGate({ probe, ws, children }) {
  const ctx = useStore(s => s.catalogContext)
  const active = localWorkspacesOn(ctx)
  const url = probeUrl(probe, ws)
  const [state, setState] = useState({ url: null, refused: null })
  useEffect(() => {
    if (!active || !url) return undefined
    let live = true
    apiFetch(url).then(async r => {
      const body = r.status === 404 ? await r.json().catch(() => null) : null
      if (live) setState({ url, refused: sharedOnlyFrom(r.status, body) })
    }).catch(e => { if (live && !isScopeChange(e)) setState({ url, refused: null }) })
    return () => { live = false }
  }, [active, url])
  if (!active || !url) return children
  if (state.url !== url) return <div className="text-xs text-cyan-400 font-mono animate-pulse" data-testid="shared-only-checking">Checking what this install offers…</div>
  return state.refused ? <SharedOnlyNotice code={state.refused.code} reason={state.refused.reason} /> : children
}
