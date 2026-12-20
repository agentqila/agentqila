import { useEffect } from 'react'
import { useLocation } from 'react-router-dom'
import { apiFetch } from '../../api'
import { pagePattern, reportPageView } from '../../ds/pageViews'

const API = {
  get: async (path) => { const r = await apiFetch(path, { keepSession: true }); if (!r.ok) throw new Error(String(r.status)); return r.json() },
  post: (path, body) => apiFetch(path, { method: 'POST', keepSession: true, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
}

/* Counts page opens (a route pattern per day, nothing else) when the org has switched the counter on: Settings > Privacy.
   Debounced, so a redirect or a quick pass-through is not counted. Renders nothing. */
export default function PageViewReporter() {
  const { pathname } = useLocation()
  useEffect(() => {
    const pattern = pagePattern(pathname)
    if (!pattern) return undefined
    const t = setTimeout(() => { reportPageView(pattern, API) }, 1500)
    return () => clearTimeout(t)
  }, [pathname])
  return null
}
