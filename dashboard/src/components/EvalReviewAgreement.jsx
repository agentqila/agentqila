import { Fragment, useState } from 'react'
import * as v from '../ds/evalView'
import * as r from '../ds/evalReview'
import InfoTip from './ds/InfoTip'
import { Pill } from './ds/Wf'
import { Note, Td, Th, downloadLabels, useEvalGet } from './evalUi'

// Judge agreement: per metric and judge, how many labels people gave and how often the judge agreed (raw agreement and
// Cohen's kappa), with the confusion table, the status Rust gave (below 30 labels: not yet calibrated), the agreement
// between people when two labelled the same output, the items they disagreed on most, and a CSV of every label.
function Confusion({ grid }) {
  return (
    <table className="cc-text-label font-mono" aria-label="Judge label against human label" data-testid="review-confusion">
      <thead><tr><th className="px-2 text-gray-500 text-left">judge \ human</th>{grid.labels.map(l => <th key={l} className="px-2 text-gray-500">{l}</th>)}</tr></thead>
      <tbody>{grid.rows.map(row => (
        <tr key={row.judge}><th className="px-2 text-gray-500 text-left">{row.judge}</th>
          {row.cells.map(c => <td key={c.human} className={`px-2 text-center ${c.n && c.human !== row.judge ? 'text-amber-300' : 'text-gray-200'}`}>{c.n}</td>)}</tr>
      ))}</tbody>
    </table>
  )
}

// `calData` / `worstData` (optional) stand in for the two reads: tests and previews pass them instead of a fetch.
export default function EvalReviewAgreement({ onReview, calData, worstData }) {
  const calRead = useEvalGet(calData ? null : '/api/eval/review/calibration')
  const disRead = useEvalGet(worstData ? null : '/api/eval/review/queue?mode=disagreements&limit=5')
  const cal = calData ? { data: calData, loading: false, error: '' } : calRead
  const dis = worstData ? { data: worstData } : disRead
  const [open, setOpen] = useState('')
  const [msg, setMsg] = useState('')
  const bars = { min_labels: cal.data && cal.data.min_labels, kappa_bar: cal.data && cal.data.kappa_bar }
  const rows = r.calibrationRows(cal.data)
  const inter = (cal.data && cal.data.inter_annotator) || []
  const worst = (dis.data && dis.data.items) || []
  return (
    <div className="space-y-4" data-testid="review-agreement">
      {cal.error ? <Note>{cal.error}</Note> : null}
      {!cal.loading && !cal.error && rows.length === 0 ? <Note testid="review-agreement-empty">{v.uncalibrated(bars.min_labels)} No human labels yet. Label outputs on the Label outputs queue.</Note> : null}
      {rows.length > 0 ? (
        <table className="w-full" data-testid="review-agreement-table">
          <thead><tr><Th>Metric</Th><Th>Judge</Th><Th>Rubric</Th><Th>Labels</Th><Th>Agreement</Th><Th>Kappa</Th><Th>Status</Th><Th> </Th></tr></thead>
          <tbody>{rows.map(g => (
            <Fragment key={g.key}>
              <tr className="border-t border-cc-border">
                <Td>{g.metric}</Td><Td>{g.judge}</Td><Td>v{g.version}</Td><Td>{g.n}</Td><Td>{v.percent(g.agreement)}</Td>
                <Td>{typeof g.kappa === 'number' ? g.kappa.toFixed(2) : '—'}</Td>
                <Td tone={v.calibrationTone(g.status)}>{v.calibrationText({ n: g.n, status: g.status, kappa: g.kappa, raw_agreement: g.agreement }, bars)}</Td>
                <Td><button type="button" className="text-cyan-300 hover:underline cc-text-label font-mono" aria-expanded={open === g.key} onClick={() => setOpen(open === g.key ? '' : g.key)}>{open === g.key ? 'Hide table' : 'Confusion'}</button></Td>
              </tr>
              {open === g.key ? <tr key={`${g.key}-c`}><td colSpan={8} className="px-3 pb-3"><Confusion grid={g.grid} /></td></tr> : null}
            </Fragment>
          ))}</tbody>
        </table>
      ) : null}
      {inter.length > 0 ? (
        <div className="space-y-1" data-testid="review-inter">
          <h4 className="text-xs font-bold text-white">Between people <InfoTip label="About double labelling">Where two people labelled the same output, this is how often they agreed. A judge cannot be trusted more than people agree with each other.</InfoTip></h4>
          <table className="w-full"><thead><tr><Th>Metric</Th><Th>Outputs labelled twice</Th><Th>Agreement</Th><Th>Kappa</Th></tr></thead>
            <tbody>{inter.map(i => <tr key={i.metric} className="border-t border-cc-border"><Td>{i.metric}</Td><Td>{i.n}</Td><Td>{v.percent(i.raw_agreement)}</Td><Td>{typeof i.kappa === 'number' ? i.kappa.toFixed(2) : '—'}</Td></tr>)}</tbody></table>
        </div>
      ) : null}
      <div className="space-y-1" data-testid="review-worst">
        <h4 className="text-xs font-bold text-white">Where people and the judge differ most</h4>
        {worst.length === 0 ? <Note>No human label differs from the judge yet.</Note> : (
          <ul className="space-y-1 list-none p-0 m-0">{worst.map(w => (
            <li key={`${w.run_id}|${w.item_id}|${w.metric}|${w.labeller}`} className="text-xs text-gray-300 flex items-center gap-2 flex-wrap">
              <Pill tone="warn">gap {w.gap}</Pill><span className="font-mono">{w.metric}</span><span className="text-gray-500">{w.item_id} · {w.labeller} said {r.labelText(w.kind, w.human_label)}, judge said {r.labelText(w.kind, w.judge_label)}</span>
              <button type="button" className="text-cyan-300 hover:underline cc-text-label font-mono" onClick={() => onReview(w.run_id)}>Open in the review queue →</button>
            </li>))}</ul>
        )}
      </div>
      <div className="flex items-center gap-3">
        <button type="button" className="px-3 py-1.5 rounded border border-white/15 text-xs font-mono text-gray-300 hover:text-white" data-testid="review-export"
          onClick={async () => setMsg((await downloadLabels()) ? 'Saved eval-labels.csv (ids, labels and reasons; no question or answer text).' : 'The export was refused.')}>Export labels (CSV)</button>
        <span role="status" className="cc-text-label font-mono text-gray-400">{msg}</span>
      </div>
    </div>
  )
}
