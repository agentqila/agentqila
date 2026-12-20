import { useCallback, useEffect, useRef, useState } from 'react'
import { isScopeChange, scope as scopeCtl } from '../../api'
import { failureText, softFailure } from '../../ds/loadNotes'
import { errorWords } from '../../ds/errorWords'
import { swrKey, swrStore } from '../../ds/swr'
import { beginRun } from '../../ds/keepWhileRefreshing'

// {loading, data, error} of an async read, re-run when `deps` change or reload() is called. A read ended by a
// workspace or scope change keeps nothing and shows no error.
// options.soft: the value `data` keeps when the read fails (null, []): the layout stays, but `error` is set so the page
// can say the read failed (<LoadNotes/>) instead of presenting it as "No data". Without it a failure empties `data`.
// options.swr: opt-in stale-while-revalidate for a heavy read. The value is the read's key: its URL with every
// parameter that changes the answer (scope parameters included) but not a moving `since`; the workspace and scope are
// added here. The last good answer is shown at once while the read runs again (`updatedAt`, `revalidating`), replaced
// when it succeeds, and kept with `refreshError` when it fails (never as fresh: <UpdatedAgo/> shows the marker).
// Identical reads in flight share one request.
// Without swr, a re-run of the SAME read (reload(), or any re-run when options.live is set: deps that only say "newer data")
// keeps `data` on screen and does not set `loading` while data exists (`revalidating` is true instead), so a page that shows
// a spinner on `loading` does not flash on a background refresh. A changed read (other id, window) still signals loading.
// Identical reads in flight share one request. The store is cleared on a workspace or scope change, sign-out, 401/403.
export default function useLoad(fn, deps = [], options = {}) {
  const swrBase = options.swr || ''
  const [state, setState] = useState({ loading: true, data: null, error: '' })
  const [n, setN] = useState(0)
  const prevDeps = useRef(null)
  const hasSoft = Object.prototype.hasOwnProperty.call(options, 'soft')
  const key = swrBase ? swrKey(swrBase, { workspace: scopeCtl.workspace, scope: scopeCtl.scope }) : ''
  useEffect(() => {
    let live = true
    const fail = e => {
      if (!live || isScopeChange(e)) return
      if (swrBase) {
        const last = swrStore.get(key)
        // An earlier answer for this very read stays on screen, marked: the refresh failed.
        setState(s => {
          const has = s.key === key && s.data != null
          if (has || last) {
            return { loading: false, data: has ? s.data : last.data, error: '', key, updatedAt: has ? s.updatedAt : last.at,
              revalidating: false, refreshError: failureText(e) }
          }
          if (hasSoft) return softFailure(e, options.soft) ? { ...softFailure(e, options.soft), key } : s
          return { loading: false, data: null, error: errorWords(e), key }
        })
        return
      }
      if (hasSoft) { const f = softFailure(e, options.soft); if (f) setState(f) } else setState({ loading: false, data: null, error: errorWords(e) })
    }
    if (!swrBase) {
      const same = !!options.live || (prevDeps.current !== null && prevDeps.current.length === deps.length && deps.every((d, i) => Object.is(d, prevDeps.current[i])))
      prevDeps.current = deps
      setState(s => beginRun(s, same))
      Promise.resolve().then(fn).then(data => { if (live) setState(s => (s.data === data && !s.loading && !s.revalidating && !s.error ? s : { loading: false, data, error: '' })) }, fail)
      return () => { live = false }
    }
    const hit = swrStore.get(key)
    setState(s => {
      if (hit) return { loading: false, data: hit.data, error: '', key, updatedAt: hit.at, revalidating: true, refreshError: '' }
      if (s.key === key && s.data != null) return { ...s, loading: true, error: '', revalidating: true, refreshError: '' }
      return { loading: true, data: null, error: '', key }
    })
    const gen = swrStore.generation
    swrStore.dedupe(key, () => Promise.resolve().then(fn).then(data => ({ data, entry: swrStore.set(key, data, gen) }))).then(
      ({ data, entry }) => { if (live) setState({ loading: false, data, error: '', key, updatedAt: entry ? entry.at : Date.now(), revalidating: false, refreshError: '' }) },
      fail)
    return () => { live = false }
  }, [...deps, n, key]) // eslint-disable-line react-hooks/exhaustive-deps -- the caller names what the read depends on
  const reload = useCallback(() => setN(x => x + 1), [])
  let view = state
  if (swrBase && state.key !== key) {
    // The read changed (window, scope) and its effect has not run yet: never show the other read's answer as this one's.
    const hit = swrStore.get(key)
    view = hit ? { loading: false, data: hit.data, error: '', key, updatedAt: hit.at, revalidating: true, refreshError: '' } : { loading: true, data: null, error: '', key }
  }
  return [view, reload]
}
