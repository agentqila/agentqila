import { useEffect, useState } from 'react'
import { delegationApi } from '../../workspaceApi'

// The caller's delegated scopes (GET /api/account/me/scopes), loaded once per page load and shared. Null until known,
// and null for good outside shared mode or on any error (no delegated navigation is shown then).
let cached = null
let pending = null
export default function useMyScopes(enabled = true) {
  const [scopes, setScopes] = useState(cached)
  useEffect(() => {
    if (!enabled || cached) return undefined
    let live = true
    pending = pending || delegationApi.myScopes().then(s => { cached = s; return s }, () => null)
    pending.then(s => { if (live) setScopes(s) })
    return () => { live = false }
  }, [enabled])
  return scopes
}
