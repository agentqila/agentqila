import { useState } from 'react'
import InfoTip from './ds/InfoTip'
import * as v from '../ds/evalView'
import Collapsible from './ds/Collapsible'
import { Note, Td, Th, postJson, useEvalGet } from './evalUi'

function Queue({ runId }) {
  const q = useEvalGet(runId ? `/api/eval/labels?run_id=${encodeURIComponent(runId)}` : null)
  const [done, setDone] = useState({})
  const [msg, setMsg] = useState('')
  const entries = (q.data && q.data.queue) || []
  const label = async (e, value) => {
    const r = await postJson('/api/eval/labels', { run_id: runId, item_id: e.item_id, metric: e.metric, label: value })
    if (r.ok) { setDone(d => ({ ...d, [e.pair_id]: value })); setMsg('') } else setMsg(r.data.error || 'The label was not saved.')
  }
  if (q.status === 403) return <Note>Labelling shows stored content, so it needs the content permission.</Note>
  if (q.data && q.data.reason === 'sealed') return <Note testid="eval-queue-sealed">This workspace is Sealed: no content is kept, so there is nothing to label.</Note>
  if (q.data && q.data.reason === 'no_stored_content') return <Note>The answers of this run were not stored, so there is nothing to label.</Note>
  return (
    <div className="space-y-2" data-testid="eval-queue">
      <Note>Judge score hidden <InfoTip label="About labelling">The judge's score is hidden while you label, so it cannot bias you.</InfoTip></Note>
      {entries.filter(e => !(e.pair_id in done)).slice(0, 5).map(e => (
        <div key={e.pair_id} className="glass-card p-3 text-xs text-gray-300 space-y-1">
          <div className="text-gray-500 font-mono">{e.metric} (rubric {e.rubric_id} v{e.rubric_version})</div>
          <div><strong>Question:</strong> {e.input}</div>
          {e.expected_output ? <div><strong>Reference:</strong> {e.expected_output}</div> : null}
          <div><strong>Answer:</strong> {e.output}</div>
          <div className="flex gap-2">
            <button type="button" className="px-2 py-1 rounded border border-green-500 text-green-300" onClick={() => label(e, 1)}>Good</button>
            <button type="button" className="px-2 py-1 rounded border border-red-500 text-red-300" onClick={() => label(e, 0)}>Not good</button>
          </div>
        </div>
      ))}
      {msg && <Note>{msg}</Note>}
    </div>
  )
}

// Judge calibration: raw agreement AND kappa with the label count, per judge model and rubric version; below 30 labels the
// judge is "not yet calibrated". Below the table: the blind labelling queue that feeds it.
// Mount: Quality > Checks, below the existing Quality page (docs/eval.md "Dashboard mount points").
export default function EvalCalibration() {
  const cal = useEvalGet('/api/eval/calibration')
  const runs = useEvalGet('/api/eval/runs')
  const [runId, setRunId] = useState('')
  const groups = (cal.data && cal.data.groups) || []
  const bars = { min_labels: cal.data && cal.data.min_labels, kappa_bar: cal.data && cal.data.kappa_bar }
  const list = (runs.data && runs.data.runs) || []

  return (
    <Collapsible title="Can you trust the judge?" summary="agreement with human labels, per judge and rubric version" testid="eval-calibration" anchor="eval-calibration" defaultOpen={false}>
      {cal.error && <Note>{cal.error}</Note>}
      {!cal.loading && !cal.error && groups.length === 0 && <Note testid="eval-calibration-empty">{v.uncalibrated(bars.min_labels)} No human labels yet.</Note>}
      {groups.length > 0 && (
        <table className="w-full" data-testid="eval-calibration-table">
          <thead><tr><Th>Metric</Th><Th>Judge</Th><Th>Rubric</Th><Th>Status</Th></tr></thead>
          <tbody>{groups.map(g => (
            <tr key={`${g.metric}|${g.rubric_version}|${g.judge_model}`} className="border-t border-cc-border">
              <Td>{g.metric}</Td><Td>{g.judge_model}</Td><Td>v{g.rubric_version}</Td><Td tone={v.calibrationTone(g.status)}>{v.calibrationText(g, bars)}</Td>
            </tr>
          ))}</tbody>
        </table>
      )}
      {list.length > 0 && (
        <label className="flex items-center gap-2 text-xs text-gray-300">Label answers from
          <select aria-label="Run to label" value={runId} onChange={e => setRunId(e.target.value)} className="px-2 py-1 rounded bg-black/30 border border-cc-border">
            <option value="">choose a run</option>
            {list.filter(r => r.judge_model).map(r => <option key={r.run_id} value={r.run_id}>{`${r.dataset_name} ${r.dataset_version} | ${r.judge_model}`}</option>)}
          </select>
        </label>
      )}
      {runId && <Queue runId={runId} />}
    </Collapsible>
  )
}
