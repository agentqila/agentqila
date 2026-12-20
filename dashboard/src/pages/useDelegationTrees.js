import { useEffect, useMemo, useState } from 'react'
import { arr, fetchJson } from '../runsShared'
import { runsWithDelegation } from '../ds/runsHeat'

/* Lazily reads /api/runs/{id}/agents for the runs that delegated (4 at a time, capped), so the list stays light.
   -> {targets, done, trees:[{run, agents}], error, reading} */
export default function useDelegationTrees(runs, cap = 30) {
  const targets = useMemo(() => runsWithDelegation(runs, cap), [runs, cap])
  const [state, setState] = useState({ done: 0, trees: [], error: null })
  useEffect(() => {
    let dead = false
    setState({ done: 0, trees: [], error: null })
    const queue = [...targets]
    const trees = []
    let failed = 0
    const worker = async () => {
      while (queue.length && !dead) {
        const run = queue.shift()
        try {
          const d = await fetchJson(`/api/runs/${run.run_id}/agents`)
          trees.push({ run, agents: arr(d && d.agents) })
        } catch (e) { failed += 1 }
        if (!dead) setState({ done: trees.length + failed, trees: [...trees], error: failed ? `${failed} run(s) could not be read` : null })
      }
    }
    Promise.all([worker(), worker(), worker(), worker()])
    return () => { dead = true }
  }, [targets])
  return { targets, ...state, reading: state.done < targets.length }
}
