import { Pill } from './ds/Wf'
import DisabledAction from './run/DisabledAction'
import { Note } from './evalUi'
import * as g from '../ds/evalGate'
import { Link } from 'react-router-dom'

// The regression gate result of the compare page (evaluation v2, E6): a verdict banner, the per-metric table with delta,
// interval and a verdict badge (shape + word, never colour alone), the regressed items with a link to the run, the reasons
// and the method. Plain props, so it renders on its own. Numbers and verdicts are the server's (Rust).

const TONES = {
  ok: 'border-green-500/40 bg-green-500/10 text-green-200',
  bad: 'border-red-500/40 bg-red-500/10 text-red-200',
  warn: 'border-yellow-500/40 bg-yellow-500/10 text-yellow-100',
  muted: 'border-white/10 bg-white/[0.04] text-gray-200',
}
const TEXT_TONE = { ok: 'text-green-300', bad: 'text-red-300', warn: 'text-yellow-200', muted: 'text-gray-300' }

export function VerdictBadge({ verdict }) {
  const b = g.verdictBadge(verdict)
  return (
    <span className={`inline-flex items-center gap-1.5 rounded border px-1.5 py-0.5 cc-text-label font-mono whitespace-nowrap ${TONES[b.tone]}`} data-testid={`verdict-${verdict}`}>
      <span aria-hidden="true">{b.shape}</span>{b.label}
    </span>
  )
}

export function GateBanner({ res }) {
  const o = g.overallBadge(res.verdict)
  return (
    <div role="status" className={`rounded border px-3 py-2 ${TONES[o.tone]}`} data-testid="gate-banner" data-verdict={res.verdict}>
      <p className="text-sm font-mono"><span aria-hidden="true" className="mr-2">{o.shape}</span><strong>{o.label}</strong><span className="text-xs opacity-80 ml-2">exit code {res.exit_code}</span></p>
      <p className="text-xs opacity-80 mt-0.5">{o.hint}</p>
    </div>
  )
}

export function GateMetrics({ res }) {
  const rows = (res.metrics || []).map(g.metricRow)
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[40rem]" data-testid="gate-metrics">
        <thead>
          <tr>{['Metric', 'Verdict', 'Baseline', 'Candidate', 'Change', '95% interval', 'Pairs'].map(h => <th key={h} scope="col" className="px-3 py-2 text-left cc-text-label font-mono uppercase text-gray-500">{h}</th>)}</tr>
        </thead>
        <tbody>
          {rows.map(r => (
            <tr key={r.metric} className="border-t border-white/10 align-top" data-testid={`gate-row-${r.metric}`}>
              <td className="px-3 py-2 text-xs text-gray-200 font-mono">{r.metric}{r.required ? <span className="ml-1 cc-text-label text-gray-500">required</span> : null}</td>
              <td className="px-3 py-2 text-xs"><VerdictBadge verdict={r.verdict} />
                <div className="mt-1 cc-text-label text-gray-500 max-w-[16rem]">{r.why}{r.floor ? `; ${r.floor}` : ''}</div></td>
              <td className="px-3 py-2 text-xs text-gray-300 font-mono">{r.base}</td>
              <td className="px-3 py-2 text-xs text-gray-300 font-mono">{r.cand}</td>
              <td className={`px-3 py-2 text-xs font-mono ${TEXT_TONE[r.badge.tone]}`}>{r.delta}</td>
              <td className="px-3 py-2 text-xs text-gray-300 font-mono">{r.ci}</td>
              <td className="px-3 py-2 text-xs text-gray-300 font-mono">{r.pairs}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export function RegressedItems({ res, runId, runHref, currentItem = '' }) {
  const groups = g.regressedGroups(res)
  if (!groups.length) return <Note testid="gate-no-items">No item got worse by more than the effect size.</Note>
  return (
    <div className="space-y-3" data-testid="gate-items">
      {groups.map(grp => (
        <section key={grp.metric} className="rounded border border-white/10 bg-white/[0.03] p-3" data-testid={`gate-items-${grp.metric}`}>
          <h4 className="text-xs font-mono text-gray-300 mb-2">Regressed items for {grp.metric} <Pill tone="plain">{grp.total}</Pill></h4>
          <ul className="grid gap-1 sm:grid-cols-2">
            {grp.items.map(i => (
              <li key={i.id} className="text-xs text-gray-300 flex flex-wrap gap-x-2">
                {runHref ? <Link className={`font-mono text-cyan-300 hover:underline ${i.id === currentItem ? 'underline decoration-2' : ''}`} to={runHref(res, runId, i.id)} aria-current={i.id === currentItem ? 'true' : undefined} data-testid={`gate-item-${i.id}`}>{i.id}</Link> : <span className="font-mono text-cyan-300">{i.id}</span>}
                <span className="text-gray-500">{i.why}, {i.delta}</span>
              </li>
            ))}
          </ul>
          {grp.more ? <p className="cc-text-label font-mono text-gray-500 mt-2">and {grp.more} more (download the report for the full list)</p> : null}
        </section>
      ))}
    </div>
  )
}

export function GateReasons({ res }) {
  const rs = g.blockingReasons(res)
  if (!rs.length) return null
  return (
    <ul className="space-y-1" data-testid="gate-reasons">
      {rs.map((r, i) => <li key={`${r.metric}-${r.code}-${i}`} className="text-xs text-gray-300"><span className="font-mono text-gray-500">{r.code}</span> {r.text}</li>)}
    </ul>
  )
}

/** Actions under the result: pin the candidate run as the baseline, download the markdown or JUnit report. */
export function GateActions({ pinReason, onPin, onDownload, busy, message }) {
  return (
    <div className="flex flex-wrap items-center gap-3" data-testid="gate-actions">
      <DisabledAction label="Pin candidate as baseline" reason={pinReason} onClick={onPin} tone="primary" testid="gate-pin" />
      {g.DOWNLOADS.map(([fmt, label]) => (
        <button key={fmt} type="button" disabled={busy} onClick={() => onDownload(fmt)} data-testid={`gate-download-${fmt}`}
          className="px-3 py-1.5 rounded border border-white/10 bg-white/5 text-gray-200 text-xs font-mono hover:bg-white/10 disabled:opacity-40">{label}</button>
      ))}
      {message ? <span role="status" className="cc-text-label font-mono text-gray-400" data-testid="gate-message">{message}</span> : null}
    </div>
  )
}

export default function GateResult({ res, runHref, currentItem = '' }) {
  return (
    <div className="space-y-3" data-testid="gate-result">
      <GateBanner res={res} />
      <GateReasons res={res} />
      <GateMetrics res={res} />
      <RegressedItems res={res} runId={res.candidate && res.candidate.run_id} runHref={runHref} currentItem={currentItem} />
      <Note testid="gate-method">{g.methodLine(res)}</Note>
      <Note testid="gate-policy">{g.policyLine(res)}</Note>
    </div>
  )
}
