import { useEffect } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { fetchJson, legacyTarget, runTabUrl, spanRedirectUrl } from '../runsShared'

/* Old page URLs land on the matching run tab (or the Runs list / Overview when there is no match). */
export default function LegacyRedirect() {
  const location = useLocation()
  const navigate = useNavigate()
  useEffect(() => {
    let dead = false
    const go = (to) => { if (!dead) navigate(to, { replace: true }) }
    const t = legacyTarget(location.pathname, location.search)
    if (!t) go('/runs')
    else if (t.kind === 'to') go(t.to)
    else if (t.kind === 'span') {
      fetchJson(`/api/runs/by-span/${t.id}`)
        .then((d) => go(spanRedirectUrl(d, t.tab)))
        .catch(() => go('/runs'))
    } else {
      fetchJson(`/api/trace/request/${t.id}`)
        .then((d) => go(d.root_run_id ? runTabUrl(d.root_run_id, 'trace', { request: t.id }) : '/'))
        .catch(() => go('/'))
    }
    return () => { dead = true }
  }, [location.pathname, location.search]) // eslint-disable-line react-hooks/exhaustive-deps -- navigate identity is irrelevant
  return <div className="text-xs text-cyan-400 font-mono animate-pulse">Opening the run…</div>
}
