import { useEffect, useState } from 'react'
import { arr, fetchJson, errText } from '../runsShared'
import { rangeHours, isRunScoped } from '../ds/scope'

/* The runs of a scope, read lazily: one run or a selection = each run's own detail (4 at a time); overall or an agent =
   one list call for the time range (newest RUN_LIST_LIMIT, optionally one client). -> {runs, error} (runs null while loading) */
export const RUN_LIST_LIMIT = 500
/** The sub-agent runs of one /api/runs/{id} detail, each with its parent's name (the heatmap's Sub-agents view). */
export function subsOfDetail(d) {
  const root = (d && d.run) || {}
  const kids = Array.isArray(d && d.children) ? d.children : []
  return kids.map(k => ({ ...k, side_call: !k.tool_use_id, parent_agent: root.agent_name || root.client || '', parent_client: root.client || '', parent_title: root.title || '',
    total_cost_usd: k.total_cost_usd !== undefined ? k.total_cost_usd : k.cost_usd, total_warnings: (k.warned || 0) + (k.blocked || 0), family_ended_at: k.ended_at }))
}
export const scopeKey = sc => `${sc.kind}|${sc.runIds.join(',')}|${sc.range}|${sc.agent}`
export default function useScopedRuns(scope, enabled = true, kind = 'agents') {
  const [state, setState] = useState({ key: '', runs: null, error: null })
  const sub = kind === 'subagents'
  const key = scopeKey(scope) + (enabled ? '' : '|off') + (sub ? '|sub' : '')
  useEffect(() => {
    let dead = false
    setState({ key, runs: null, error: null })
    if (!enabled) return undefined  // the run search state of the Topology page reads no runs
    if (isRunScoped(scope)) {
      const queue = [...scope.runIds]; const got = []; let failed = 0
      const worker = async () => {
        while (queue.length && !dead) {
          const id = queue.shift()
          try { const d = await fetchJson(`/api/runs/${id}`); if (d && d.run) { if (sub) got.push(...subsOfDetail(d)); else got.push(d.run) } else failed += 1 } catch (e) { failed += 1 }
        }
      }
      Promise.all([worker(), worker(), worker(), worker()]).then(() => {
        if (dead) return
        if (!got.length && !(sub && !failed)) setState({ key, runs: null, error: failed ? 'Could not read the selected run(s): they may not exist or you may not have access.' : 'No run found.' })
        else setState({ key, runs: got, error: failed ? `${failed} selected run(s) could not be read.` : null })
      })
      return () => { dead = true }
    }
    const q = new URLSearchParams({ since: new Date(Date.now() - rangeHours(scope.range) * 3600e3).toISOString(), limit: String(RUN_LIST_LIMIT), sort: 'recent' })
    if (scope.kind === 'agent') q.set('client', scope.agent)
    if (sub) q.set('kind', 'subagents')
    fetchJson(`${sub ? '/api/runs/heatmap' : '/api/runs'}?${q}`).then(d => { if (!dead) setState({ key, runs: arr(d && d.runs), error: null }) }).catch(e => { if (!dead) setState({ key, runs: null, error: errText(e) }) })
    return () => { dead = true }
  }, [key]) // eslint-disable-line react-hooks/exhaustive-deps
  const cur = state.key === key
  return { runs: cur ? state.runs : null, error: cur ? state.error : null }
}
