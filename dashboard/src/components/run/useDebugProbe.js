import { useCallback, useEffect, useRef, useState } from 'react'
import { usePolling } from '../ds/usePolling'
import { apiFetch } from '../../api'
import { DEBUG_PATHS, pollState } from '../../ds/debug'

/* Live answer of GET /v1/debug/paused (the requests the proxy holds right now), polled every `ms` while mounted and the tab
   is visible. -> {state: null|'ok'|'off'|'denied'|'unavailable', paused: [held items], refresh}. 'off' = debug mode is not on
   (404); 'denied' = this user may not read it (401/403, never a sign-out: keepSession). Held items are content-free. */
export default function useDebugProbe(ms = 10000) {
  const [st, setSt] = useState({ state: null, paused: [] })
  const alive = useRef(true)
  const check = useCallback(async (strict) => {
    try {
      const r = await apiFetch(DEBUG_PATHS.paused, { keepSession: true })
      const state = pollState(r.status)
      let paused = []
      if (state === 'ok') { try { const b = await r.json(); paused = Array.isArray(b && b.paused) ? b.paused : [] } catch { paused = [] } }
      if (alive.current) setSt({ state, paused })
    } catch { if (alive.current) setSt({ state: 'unavailable', paused: [] }); if (strict === true) throw new Error('debug probe unavailable') }
  }, [])
  useEffect(() => {
    alive.current = true
    return () => { alive.current = false }
  }, [])
  usePolling(() => check(true), ms, [check])  // no timer while hidden, a refresh on show, jitter, backoff on errors
  return { ...st, refresh: () => check() }
}
