import { useEffect, useState, useSyncExternalStore } from 'react'
import { useStore } from '../store'
import { modeUndecided, readCachedDefault, resolveUiMode, subscribeUiMode, uiModeSnapshot, writeCachedDefault } from './uiMode.js'

const GIVE_UP_MS = 2500   // if the server default never arrives, fall back to Classic rather than wait forever

/** The interface mode for this render ('modern' | 'classic') and whether it is settled. The person's remembered choice wins; else CC_MODERN_UI
 *  (catalog context), else the value seen on the last visit. `pending` is true until one of those is known, so the frame is not drawn in the
 *  wrong mode first. */
export function useUiModeState() {
  const stored = useSyncExternalStore(subscribeUiMode, uiModeSnapshot, () => '')
  const fromServer = useStore(s => s.catalogContext)?.modern_ui
  const [cached] = useState(() => readCachedDefault())
  const [gaveUp, setGaveUp] = useState(false)
  useEffect(() => { if (typeof fromServer === 'boolean') writeCachedDefault(fromServer) }, [fromServer])
  const undecided = modeUndecided({ stored, serverDefault: fromServer, cachedDefault: cached })
  useEffect(() => {
    if (!undecided) return undefined
    const t = setTimeout(() => setGaveUp(true), GIVE_UP_MS)
    return () => clearTimeout(t)
  }, [undecided])
  const serverDefault = typeof fromServer === 'boolean' ? fromServer : cached
  return { mode: resolveUiMode({ stored, serverDefault }), pending: undecided && !gaveUp }
}

export function useUiMode() { return useUiModeState().mode }
