import React, { useEffect, useState } from 'react'
import { fetchJson, errText } from '../../runsShared'
import * as c from '../../ds/evaluationCoverage'
import { Link } from 'react-router-dom'
import { traceUrl } from '../../ds/traceView'
import { useWsTo } from '../ds/useHubBase'

const TONE = { scored: 'text-emerald-300', queued: 'text-cyan-300', skipped: 'text-gray-400', failed: 'text-amber-300', none: 'text-gray-500' }
const LABELS = { faithfulness: 'Faithfulness', groundedness: 'Groundedness', answer_relevancy: 'Answer relevancy', completeness: 'Completeness',
  context_relevance: 'Context relevance', hallucination_judged: 'Hallucination (judged)', plan_adherence: 'Plan adherence' }

// The quality tab of one run: per selected metric whether it is queued, scored (with the score) or skipped (with the reason).
// Scores arrive as the pipeline judges them, so the tab refreshes every few seconds while anything is still queued.
export default function RunEvaluationJobs({ runId, poll = 5000, initial }) { // `initial` is a jobs body, for tests
  const [state, setState] = useState({ runId: null, data: null, error: null })
  useEffect(() => {
    let dead = false
    let timer = null
    const load = () => fetchJson(`/api/eval/jobs?run_id=${encodeURIComponent(runId)}`)
      .then(x => {
        if (dead) return
        setState({ runId, data: x, error: null })
        if (poll && c.runRows(x, LABELS).some(r => r.status === 'queued')) timer = setTimeout(load, poll)
      })
      .catch(e => { if (!dead) setState({ runId, data: null, error: errText(e) }) })
    load()
    return () => { dead = true; if (timer) clearTimeout(timer) }
  }, [runId, poll])
  const to = useWsTo()
  const cur = initial ? { data: initial, error: null } : state.runId === runId ? state : { data: null, error: null }
  if (cur.error) return null // the evaluation pipeline is optional: a run page without it shows nothing here
  const rows = c.runRows(cur.data, LABELS)
  if (!cur.data) return null
  return (
    <div className="glass-card p-4 overflow-x-auto" data-testid="run-evaluation-jobs">
      <h3 className="text-sm font-bold text-white mb-1">Evaluation of this run</h3>
      <p className="cc-text-label text-gray-500 mb-2">Judged after the run ended, under the workspace coverage ({cur.data.coverage_mode}). Nothing is judged when privacy or missing evidence rules it out.</p>
      {!rows.length ? <div className="text-xs text-gray-500 font-mono">No metrics are selected for evaluation.</div> : (
        <table className="w-full text-xs font-mono">
          <thead><tr className="text-gray-500 text-left border-b border-white/5"><th className="py-1 pr-3">Metric</th><th className="pr-3">Status</th><th className="pr-3 text-right">Score</th><th>Trace</th></tr></thead>
          <tbody>
            {rows.map(r => (
              <tr key={r.id} className="border-b border-white/5 text-gray-300 align-top" data-status={r.status}>
                <td className="py-1.5 pr-3 whitespace-nowrap">{r.label}</td>
                <td className={`pr-3 ${TONE[r.status]}`}>{r.text}</td>
                <td className="pr-3 text-right">{r.score == null ? "-" : Number(r.score).toFixed(2)}</td>
                <td>{r.status === "scored" ? <Link className="text-cyan-300 hover:underline" to={to(traceUrl(runId, r.metric))} aria-label={`See the spans behind ${r.label}`}>Spans</Link> : null}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}
