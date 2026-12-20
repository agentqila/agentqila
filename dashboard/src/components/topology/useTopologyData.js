import { useEffect, useMemo, useState } from 'react'
import { arr, fetchJson } from '../../runsShared'
import useScopedRuns, { scopeKey } from '../../pages/useScopedRuns'
import { isRunScoped, MAX_SELECTED_RUNS } from '../../ds/scope'
import useDelegationTrees from '../../pages/useDelegationTrees'
import { toolTargets } from '../../ds/topologyModel'

/* Topology data, read lazily and in small pieces: the run list (one call), the agent trees of the runs that delegated
   (4 at a time, capped, more on request) and, only when tools or MCP servers are shown, the tool rows of the costliest
   runs. -> {runs, error, trees, reading, done, targets, toolRows, toolsReading, toolsDone, toolTargetN, toolsFailed} */
const NONE = []  // a stable empty list: a fresh [] each render would re-run the tree reader forever
export default function useTopologyData(scope, readCap, wantTools, toolCap = 16, enabled = true) {
  const key = scopeKey(scope)
  const { runs, error } = useScopedRuns(scope, enabled)
  const tree = useDelegationTrees(runs || NONE, readCap)

  const targets = useMemo(() => toolTargets(runs || NONE, isRunScoped(scope) ? MAX_SELECTED_RUNS : toolCap), [runs, toolCap, key]) // eslint-disable-line react-hooks/exhaustive-deps
  const [tools, setTools] = useState({ rows: [], done: 0, failed: 0 })
  useEffect(() => {
    if (!wantTools || !targets.length || tree.reading) { if (!wantTools) setTools({ rows: [], done: 0, failed: 0 }); return undefined }
    let dead = false
    const queue = [...targets]; const rows = []; let failed = 0
    setTools({ rows: [], done: 0, failed: 0 })
    const worker = async () => {
      while (queue.length && !dead) {
        const r = queue.shift()
        try { const d = await fetchJson(`/api/runs/${r.run_id}/tool-graph`); rows.push({ run_id: r.run_id, rows: arr(d && d.rows), truncated: !!(d && d.truncated) }) } catch (e) { failed += 1 }
        if (!dead) setTools({ rows: [...rows], done: rows.length + failed, failed })
      }
    }
    Promise.all([worker(), worker(), worker(), worker()])
    return () => { dead = true }
  }, [wantTools, targets, tree.reading])
  return { ...tree, treeError: tree.error, runs, error, toolRows: tools.rows, toolsReading: wantTools && tools.done < targets.length, toolsDone: tools.done, toolTargetN: targets.length, toolsFailed: tools.failed }
}
