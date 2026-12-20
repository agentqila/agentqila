import { useEffect, useState } from 'react'
import { fetchJson } from '../../runsShared'
import { walkAncestry } from '../../ds/runPath'

/** {id: run} for `run` and its parents (GET /api/runs/{id}, cached 5 min per run id, LRU 500, depth capped). Until the
    parents are read it holds the run alone, so the trail starts at this run and grows; a refused read ends the walk. */
export default function useAncestry(run) {
  const id = run ? String(run.run_id || run.id || '') : ''
  const parent = run ? run.parent_run_id || '' : ''
  const [state, setState] = useState({ id: '', runs: {} })
  useEffect(() => {
    if (!id) return undefined
    let dead = false
    walkAncestry(run, (rid) => fetchJson(`/api/runs/${rid}`)).then((runs) => { if (!dead) setState({ id, runs }) })
    return () => { dead = true }
  }, [id, parent]) // eslint-disable-line react-hooks/exhaustive-deps
  if (state.id === id) return state.runs
  return id ? { [id]: { id, parent_run_id: parent || null, session_id: run.session_id || '', workspace: run.workspace_id || '' } } : {}
}
