import React, { useState } from 'react'
import { Link } from 'react-router-dom'
import { useEvalGet } from './evalUi'
import { useWsTo } from './ds/useHubBase'

export default function RecordedEvaluations({ evaluations }) {
  const list = useEvalGet(evaluations === undefined ? '/api/eval/runs' : null)
  const [selected, setSelected] = useState(null)
  const detail = useEvalGet(selected ? '/api/eval/runs/' + encodeURIComponent(selected) : null)
  const to = useWsTo()
  const rows = evaluations === undefined
    ? (list.data?.runs || []).filter(row => row.recorded_evaluation).map(row => ({ evaluation_id: row.run_id, ...row.recorded_evaluation }))
    : evaluations
  return <section className="glass-card p-4 space-y-3 overflow-x-auto" data-testid="recorded-evaluations">
    <h3 className="text-sm font-bold text-white">Recorded contract evaluations</h3>
    <p className="text-xs text-gray-400">Deterministic checks reported by the application. These are not model-judged answer quality, groundedness or hallucination scores. Missing checks remain unscored.</p>
    <p className="text-xs text-gray-500">Recorded checks among the latest 200 evaluation runs in the selected catalog/workspace scope, across all dates. Run detail shows up to 100 linked results.</p>
    {list.loading ? <p className="text-xs text-gray-400">Loading evaluations…</p> : null}
    {list.error ? <p role="alert" className="text-xs text-red-400">Evaluation results unavailable: {list.error}</p> : null}
    {!list.loading && !list.error && !rows.length ? <p className="text-xs text-gray-400">No recorded contract evaluations in this scope.</p> : null}
    {rows.length ? <table className="w-full text-xs font-mono" data-testid="recorded-evaluations-table">
      <thead><tr><th className="text-left">Evaluator</th><th>Provenance</th><th>Passed</th><th>Failed</th><th>Unscored</th><th>Run / checks</th></tr></thead>
      <tbody>{rows.map(row => <tr key={row.evaluation_id} className="border-t border-white/5">
        <td className="py-2">{row.evaluator} v{row.version}</td>
        <td className="text-center">{row.synthetic ? 'Scripted / synthetic' : 'Application-reported'}; deterministic</td>
        <td className="text-center">{row.passed}</td><td className="text-center">{row.failed}</td><td className="text-center">{row.unscored}</td>
        <td className="text-center"><Link className="text-cyan-300" to={to('/runs/' + row.source_run_id)}>Source run</Link>{' · '}
          <button className="text-cyan-300" onClick={() => setSelected(row.evaluation_id)}>View checks</button></td>
      </tr>)}</tbody>
    </table> : null}
    {selected ? <div data-testid="recorded-evaluation-detail">
      <button className="text-xs text-cyan-300" onClick={() => setSelected(null)}>Close checks</button>
      {detail.loading ? <p className="text-xs">Loading checks…</p> : null}
      {detail.error ? <p role="alert" className="text-xs text-red-400">Checks unavailable: {detail.error}</p> : null}
      {detail.data?.cells ? <ul className="text-xs font-mono space-y-1">{detail.data.cells.map(cell => <li key={cell.item_id + cell.metric}>
        {cell.item_id}: {cell.pass === true ? 'Passed' : cell.pass === false ? 'Failed' : 'Unscored'}
      </li>)}</ul> : null}
    </div> : null}
  </section>
}
