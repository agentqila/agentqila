import { useEffect, useState } from 'react'
import { fetchJson, errText } from '../../runsShared'

/* One-shot read of the run data provenance is built from (no live refresh: provenance does not change per event).
   `parts` picks the endpoints: 'detail' = /api/runs/{id}, 'guard' = /guard, 'warnings' = /warnings. A part that fails
   is reported in `errors` and never blocks the others. -> {id, detail, guard, warnings, errors, loading} keyed by run id. */
export default function useRunProvenance(runId, parts = ['detail']) {
  const key = `${runId}|${parts.join(',')}`
  const [st, setSt] = useState({ key: '', detail: null, guard: null, warnings: null, errors: [] })
  useEffect(() => {
    let dead = false
    const path = { detail: '', guard: '/guard', warnings: '/warnings' }
    Promise.all(parts.map((p) => fetchJson(`/api/runs/${runId}${path[p]}`).then((d) => [p, d, null]).catch((e) => [p, null, `${p}: ${errText(e)}`])))
      .then((rs) => {
        if (dead) return
        const next = { key, detail: null, guard: null, warnings: null, errors: [] }
        for (const [p, d, e] of rs) { next[p] = d; if (e) next.errors.push(e) }
        setSt(next)
      })
    return () => { dead = true }
  }, [key]) // eslint-disable-line react-hooks/exhaustive-deps -- parts is part of key
  const mine = st.key === key
  return { detail: mine ? st.detail : null, guard: mine ? st.guard : null, warnings: mine ? st.warnings : null, errors: mine ? st.errors : [], loading: !mine }
}
