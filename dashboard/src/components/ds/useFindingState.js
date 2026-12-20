import { useCallback, useEffect, useRef, useState } from 'react'
import { apiFetch, currentWorkspace, getAuthToken } from '../../api'
import { LOCAL_NOTE, isCurrent, readStates, scopeKey, sendAction, stateUrl, viewFor } from '../../ds/findingState'

/* Server workflow state of Needs-attention items (docs/findings-state.md). items: [{id: `${detector}:${entityKey}`,
   evidence}]. Returns {source: 'server'|'local'|'loading', states, badKeys, note, act(id, action, opts)}. When the
   server cannot answer (or skips a key: bad_keys), the caller keeps its own namespaced storage for it.
   The result is keyed on workspace|viewer: a switch reads as loading (never the old workspace's states); a change of
   the item list refetches silently. Only the latest request may land. */
export default function useFindingState(items, fetcher = apiFetch, { workspace, user } = {}) {
  const ws = workspace ?? currentWorkspace()
  const who = user ?? getAuthToken()
  const key = scopeKey(ws, who)
  const [stored, setStored] = useState(() => viewFor(null, key))
  const res = viewFor(stored, key)
  const url = stateUrl(items)
  const itemsRef = useRef(items)
  itemsRef.current = items
  const reqRef = useRef(0)
  const load = useCallback(async () => {
    const id = ++reqRef.current
    const r = await readStates(fetcher, itemsRef.current)
    if (isCurrent(id, reqRef.current)) setStored({ ...r, key })
  }, [fetcher, key])
  useEffect(() => { load() }, [url, load])
  const act = useCallback(async (id, action, opts = {}) => {
    const item = (itemsRef.current || []).find(i => i && i.id === id)
    const version = res.states?.[id]?.version
    const r = await sendAction(fetcher, id, action, { evidence: item?.evidence, version, ...opts })
    setStored(prev => {
      if (!prev || prev.key !== key) return prev  // the scope changed meanwhile: drop it
      if (r.ok) return { ...prev, source: 'server', states: { ...prev.states, [id]: { ...r.state, reopened: false } } }
      if (r.local) return { ...prev, source: 'local' }
      return prev
    })
    if (!r.ok && r.error === 'stale') load()
    return r
  }, [fetcher, res.states, load, key])
  return { ...res, note: res.source === 'local' ? LOCAL_NOTE : '', act, reload: load }
}
