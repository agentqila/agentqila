import React, { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { fetchJson, errText, fmtTokens, runTabUrl } from '../../runsShared'
import * as v from '../../ds/traceView'
import SpanRunChip from '../ds/SpanRunChip'
import { showRowRun } from '../../ds/spanRun'

const FIELD = 'bg-transparent border border-white/20 rounded px-2 py-1 text-xs text-gray-100'
const BAR = { model: 'bg-cyan-400/70', tool: 'bg-emerald-400/70', retrieval: 'bg-violet-400/70', plan: 'bg-amber-400/70', agent: 'bg-sky-400/70' }

// One tool call's captured command: asked for only when the server said text is visible; the server still gates it by role.
function Command({ runId, spanId }) {
  const [s, setS] = useState({ open: false, data: null, error: '' })
  const load = () => {
    setS({ open: true, data: null, error: '' })
    fetchJson(`/api/runs/${runId}/tool-calls/${spanId}`).then((d) => setS({ open: true, data: d, error: '' })).catch((e) => setS({ open: true, data: null, error: errText(e) }))
  }
  if (!s.open) return <button type="button" onClick={load} className="text-cyan-300 hover:underline">Show command</button>
  if (s.error) return <span className="text-red-400">{s.error}</span>
  if (!s.data) return <span className="text-gray-500">Loading…</span>
  return <code className="text-gray-300 break-all">{s.data.command || s.data.command_head || `no command (${s.data.command_state})`}</code>
}

// The Trace tab of a run: its spans on a timeline with size, latency, tokens and cost, and the evaluation scores attached to them.
// `initial` and `initialScore` are for tests.
export default function RunSpansTab({ runId, score = '', initial }) {
  const [state, setState] = useState({ runId: null, data: null, error: null })
  const [category, setCategory] = useState('all')
  const [metric, setMetric] = useState(score)
  useEffect(() => {
    if (initial) return undefined
    let dead = false
    fetchJson(`/api/runs/${runId}/trace-view`)
      .then((x) => { if (!dead) setState({ runId, data: x, error: null }) })
      .catch((e) => { if (!dead) setState({ runId, data: null, error: errText(e) }) })
    return () => { dead = true }
  }, [runId, initial])
  useEffect(() => { setMetric(score) }, [score])
  const cur = initial ? { data: initial, error: null } : state.runId === runId ? state : { data: null, error: null }
  if (cur.error) return <div className="text-xs text-red-400 font-mono" role="alert">{cur.error}</div>
  const d = cur.data
  if (!d) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  const rows = v.traceRows(d, { category, metric })
  const detail = metric ? v.scoreDetail(d, metric) : null
  const note = v.visibilityNote(d)
  const canText = !!(d.visibility && d.visibility.text)
  return (
    <div className="space-y-4" data-testid="run-spans">
      <div className="glass-card p-4 space-y-3">
        <div className="flex flex-wrap items-end gap-3">
          <label className="text-xs text-gray-400 flex flex-col gap-1">Show
            <select aria-label="Span kind" className={FIELD} value={category} onChange={(e) => setCategory(e.target.value)}>
              {v.CATEGORIES.map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}
            </select>
          </label>
          <label className="text-xs text-gray-400 flex flex-col gap-1">Evaluation score
            <select aria-label="Evaluation score" className={FIELD} value={metric} onChange={(e) => setMetric(e.target.value)}>
              {v.scoreOptions(d).map((o) => <option key={o.id} value={o.id}>{o.label}</option>)}
            </select>
          </label>
          <span className="text-xs text-gray-500">{rows.length} of {d.spans.length} span(s){d.truncated ? ' (the newest are shown; the run has more)' : ''}</span>
        </div>
        {note ? <p className="text-xs text-amber-300" data-testid="trace-withheld">{note} Structure and metrics are shown.</p> : null}
        {!d.spans.length ? <p className="text-xs text-gray-500 font-mono">No spans were recorded for this run.</p> : (
          <div className="overflow-x-auto">
            <table className="w-full text-xs font-mono">
              <thead><tr className="text-gray-500 text-left border-b border-white/5">
                <th className="py-1 pr-3">Span</th><th className="pr-3">Kind</th><th className="pr-3 w-64">Timeline</th><th className="pr-3 text-right">Latency</th>
                <th className="pr-3 text-right">In</th><th className="pr-3 text-right">Out</th><th className="pr-3 text-right">Cost</th><th>Scores</th>
              </tr></thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.id} data-evidence={r.evidence ? 'yes' : 'no'} className={`border-b border-white/5 text-gray-300 align-top ${r.evidence ? 'bg-cyan-400/10' : ''}`}>
                    <td className="py-1.5 pr-3">
                      <div className="text-white">{r.name}{r.status === 'error' ? <span className="text-red-400"> · error</span> : null}</div>
                      <div className="text-gray-500">turn {r.turn_seq ?? '-'}{r.agent && r.agent !== 'main' ? ` · ${r.agent}` : ''}</div>
                      {showRowRun(r.run_id, runId) ? <div className="mt-0.5"><SpanRunChip runId={r.run_id} /></div> : null}
                      {canText && r.kind === 'tool' ? <div className="mt-0.5"><Command runId={runId} spanId={r.id} /></div> : null}
                      {r.child_run_id ? <Link className="text-cyan-300 hover:underline" to={runTabUrl(r.child_run_id, 'spans')}>Open sub-agent run</Link> : null}
                    </td>
                    <td className="pr-3">{r.category}</td>
                    <td className="pr-3"><div className="relative h-2 bg-white/5 rounded" aria-hidden="true"><div className={`absolute h-2 rounded ${BAR[r.category] || 'bg-gray-400/70'}`} style={{ left: `${r.left}%`, width: `${r.width}%` }} /></div></td>
                    <td className="pr-3 text-right whitespace-nowrap">{v.fmtMs(r.duration_ms)}</td>
                    <td className="pr-3 text-right">{fmtTokens(r.input_tokens)}</td><td className="pr-3 text-right">{fmtTokens(r.output_tokens)}</td>
                    <td className="pr-3 text-right">{v.fmtCost(r.cost_usd)}</td>
                    <td>
                      <div className="flex flex-wrap gap-1">
                        {(r.scores || []).map((m) => (
                          <button key={m} type="button" aria-pressed={metric === m} onClick={() => setMetric(metric === m ? '' : m)}
                            className={`px-1.5 py-0.5 rounded border text-xs ${metric === m ? 'border-cyan-400 text-cyan-300' : 'border-white/20 text-gray-300 hover:text-white'}`}>{v.metricLabel(m)}</button>
                        ))}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
      <div className="glass-card p-4 space-y-2" data-testid="trace-score-detail">
        <h3 className="text-sm font-bold text-white">Evaluation scores of this run</h3>
        {!d.scores.length ? <p className="text-xs text-gray-500 font-mono">No evaluation score is recorded for this run yet. Scores appear here as the evaluation pipeline judges it.</p> : (
          <div className="flex flex-wrap gap-2">
            {d.scores.map((s) => (
              <button key={s.metric} type="button" aria-pressed={metric === s.metric} onClick={() => setMetric(metric === s.metric ? '' : s.metric)}
                className={`px-2 py-1 rounded border text-xs font-mono ${metric === s.metric ? 'border-cyan-400 text-cyan-300' : 'border-white/20 text-gray-300 hover:text-white'}`}>
                {v.metricLabel(s.metric)}: {s.unscored ? 'not measured' : String(s.score ?? '-')}
              </button>
            ))}
          </div>
        )}
        {detail ? (
          <div className="text-xs font-mono text-gray-300 space-y-1 pt-2 border-t border-white/5">
            <div><span className="text-white">{detail.label}</span> · {detail.value}{detail.judge ? ` · judge ${detail.judge}` : ''}{detail.rubric ? ` · rubric ${detail.rubric}` : ''}</div>
            <div>{detail.reason}</div>
            <ul className="space-y-0.5">
              {detail.kinds.map((k) => (
                <li key={k.key}>Used {k.label}: {k.found ? k.spans.map((s) => s.name).join(', ') : 'no matching span recorded in this trace'}</li>
              ))}
            </ul>
            <div className="text-gray-500">Highlighted rows above are the spans this score used.</div>
          </div>
        ) : null}
      </div>
    </div>
  )
}
