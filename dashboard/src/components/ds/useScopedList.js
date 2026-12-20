import { useRef } from 'react'
import useLoad from './useLoad'
import { levelsQuery } from '../../ds/scopeFilter'

/** A list read narrowed by the server for the chosen workspace, department and owner (`load(query)`: the page's API call, the
 *  query being `?workspace=..&department=..&owner=..` or ''). The last answer stays on screen while a changed filter loads, so
 *  the dropdowns (their options come from that answer) never vanish mid-choice: `{data, options, loading, error, settling,
 *  reload}`; `settling` is true while the answer shown is for another filter. */
export default function useScopedList(load, filter, extraDeps = []) {
  const query = levelsQuery(filter)
  const last = useRef({ key: null, data: null })
  const key = JSON.stringify([query, ...extraDeps])
  const [{ data, loading, error }, reload] = useLoad(() => load(query), [key])
  if (data) last.current = { key, data }
  const settling = !error && !!last.current.data && last.current.key !== key
  const shown = last.current.data
  return { data: shown, options: (shown && shown.options) || null, loading: loading && !shown, error: error || '', settling, reload }
}
