import { useEffect, useRef, useState } from 'react'
import { arr, fetchJson, errText } from '../runsShared'

/* Reads /api/runs/{id}/requests for the given run ids (the few runs ticked in Compare runs), one at a time per id, and keeps
   what it has read: unticking a run keeps its data for when it is ticked again. The payload can be large, so nothing is read
   for a run that is not ticked. -> {byId: {id: {requests, truncated} }, errors: {id: text}, loading: [ids]} */
export default function useRunsRequests(ids) {
  const [byId, setById] = useState({})
  const [errors, setErrors] = useState({})
  const asked = useRef(new Set())
  const alive = useRef(true)
  useEffect(() => { alive.current = true; return () => { alive.current = false } }, [])
  const key = ids.join(',')
  useEffect(() => {
    for (const id of ids) {
      if (asked.current.has(id)) continue
      asked.current.add(id)
      fetchJson(`/api/runs/${id}/requests`)
        .then((d) => { if (alive.current) setById((m) => ({ ...m, [id]: { requests: arr(d && d.requests), truncated: !!(d && d.truncated) } })) })
        .catch((e) => { asked.current.delete(id); if (alive.current) setErrors((m) => ({ ...m, [id]: errText(e) })) })
    }
  }, [key]) // eslint-disable-line react-hooks/exhaustive-deps
  return { byId, errors, loading: ids.filter((id) => !byId[id] && !errors[id]) }
}
