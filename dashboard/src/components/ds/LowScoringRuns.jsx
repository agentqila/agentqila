import React, { useState } from 'react'
import { Link } from 'react-router-dom'
import { fetchJson, errText } from '../../runsShared'
import { traceUrl, metricLabel } from '../../ds/traceView'
import { useWsTo } from './useHubBase'

// From an online evaluation alert to the runs behind it: the lowest-scoring runs of the alert's metric (and agent), each opening
// the run's Trace tab with that score selected. Ids and numbers only; nothing is read until the person asks. `initial` is for tests.
export default function LowScoringRuns({ metric, agent = '', initial }) {
  const to = useWsTo()
  const [s, setS] = useState(initial ? { open: true, data: initial, error: '' } : { open: false, data: null, error: '' })
  if (!metric) return null
  const load = () => {
    setS({ open: true, data: null, error: '' })
    fetchJson(`/api/eval/low-scoring-runs?metric=${encodeURIComponent(metric)}&agent=${encodeURIComponent(agent)}&limit=5`)
      .then((d) => setS({ open: true, data: d, error: '' })).catch((e) => setS({ open: true, data: null, error: errText(e) }))
  }
  if (!s.open) return <button type="button" onClick={load} className="text-cyan-300 hover:underline">Lowest-scoring runs</button>
  if (s.error) return <span className="text-red-400" role="alert">{s.error}</span>
  if (!s.data) return <span className="text-gray-500">Loading…</span>
  const runs = s.data.runs || []
  if (!runs.length) return <span className="text-gray-500">No scored run found for {metricLabel(metric)}.</span>
  return (
    <ul className="space-y-0.5" data-testid="low-scoring-runs">
      {runs.map((r) => (
        <li key={r.run_id}><Link className="text-cyan-300 hover:underline" to={to(traceUrl(r.run_id, metric))}>{r.run_id.slice(0, 8)} · {r.score}</Link></li>
      ))}
    </ul>
  )
}
