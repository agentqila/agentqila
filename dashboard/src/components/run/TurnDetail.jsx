import React, { useState } from 'react'
import { Link } from 'react-router-dom'
import NoData from '../ds/NoData'
import { fmtUsd, fmtTokens, runTabUrl } from '../../runsShared'
import { fmtMsFine } from '../../traceTiming'
import { compareTurns } from '../../ds/runTurns'
import { callsOfTurn, callTabLinks } from '../../ds/runTurnsView'

const TONE = { ok: 'text-emerald-300', warn: 'text-yellow-300', bad: 'text-red-300', none: 'text-gray-400' }
const FMT = { usd: fmtUsd, tok: fmtTokens, ms: fmtMsFine }
const CALL_CAP = 30
const act = 'px-2 py-0.5 rounded border text-[11px]'

/* Expanded part of a Turns row: comparison with the previous turn (when toggled), 'Calls in this turn' from the requests and
   timeline already fetched, the seven per-call tabs (links to the pages that show them) and the row actions. Secured hides
   content links; Debug adds the raw ids. Test a fix / Mark expected are shown disabled with their reason (no endpoint yet). */
export default function TurnDetail({ runId, row, prev, flags, actions, compareOpen, onToggleCompare, colSpan }) {
  const calls = callsOfTurn(row)
  const [sel, setSel] = useState(null)
  const [shown, setShown] = useState(CALL_CAP)
  const llm = calls.filter((c) => c.requestId)
  const selId = sel || (llm.length ? llm[0].requestId : null)
  const tabs = callTabLinks(runId, row.seq, selId, runTabUrl, { secured: !flags.showTitle })
  const fmtCall = (c) => `${c.cost === null ? 'cost n/a' : fmtUsd(c.cost)} · ${c.ms === null ? 'needs data' : fmtMsFine(c.ms)}`
  return (
    <tr className="border-b border-white/5 bg-white/[0.02]" data-testid="turn-detail">
      <td colSpan={colSpan} className="py-2 px-3 space-y-3">
        {compareOpen && prev ? (
          <div data-testid="turn-compare">
            <div className="text-[10px] text-gray-500 mb-1">Turn {row.seq} compared with turn {prev.seq}</div>
            <div className="flex flex-wrap gap-x-6 gap-y-1">
              {compareTurns(row, prev, FMT).map((c) => (
                <span key={c.label}><span className="text-gray-500">{c.label}:</span> {c.current} <span className="text-gray-500">vs {c.previous}</span> <strong className="text-white">({c.delta})</strong></span>
              ))}
            </div>
            <div className="text-[10px] text-gray-500 mt-1">Quality compared: <NoData id="rt-quality" compact /></div>
          </div>
        ) : null}
        <div>
          <div className="text-[11px] font-bold text-white mb-1">Calls in this turn <span className="font-normal text-gray-500">· quality per call: <NoData id="rt-quality" compact /></span></div>
          {!calls.length ? <div className="text-[11px] text-gray-500">No calls recorded for this turn.</div> : (
            <ul className="space-y-0.5" data-testid="turn-calls">
              {calls.slice(0, shown).map((c) => (
                <li key={c.key} className={`flex flex-wrap items-center gap-x-3 text-[11px] ${c.requestId && c.requestId === selId ? 'bg-white/5 rounded' : ''}`}>
                  <span className={`w-16 font-bold ${TONE[c.tone]}`}>{c.status}</span>
                  {c.requestId ? (
                    <button type="button" onClick={() => setSel(c.requestId)} aria-pressed={c.requestId === selId} className="text-left text-gray-200 hover:text-cyan-300">{c.what}</button>
                  ) : <span className="text-gray-200">{c.what}</span>}
                  <span className="text-gray-500">{fmtCall(c)}</span>
                  {flags.showIds && c.requestId ? <span className="text-gray-600 font-mono" data-testid="raw-id">{c.requestId}</span> : null}
                </li>
              ))}
            </ul>
          )}
          {calls.length > shown ? <button type="button" onClick={() => setShown((s) => s + CALL_CAP)} className="mt-1 text-[11px] text-cyan-300 hover:underline">Show more ({calls.length - shown} more calls)</button> : null}
        </div>
        <div>
          <div className="text-[10px] text-gray-500 mb-1">Per-call detail for {selId ? 'the selected LLM call' : 'this turn'}: each tab opens the page that already shows it.</div>
          <div role="group" aria-label="Per-call detail" className="flex flex-wrap gap-1.5" data-testid="call-tabs">
            {tabs.map((t) => (t.to
              ? <Link key={t.label} to={t.to} title={t.note} className={`${act} border-white/10 text-gray-200 hover:text-cyan-300`}>{t.label}</Link>
              : <span key={t.label} aria-disabled="true" title={t.reason} className={`${act} border-white/5 text-gray-600 cursor-not-allowed`}>{t.label} <span className="text-[10px]">({t.reason})</span></span>))}
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2" data-testid="turn-actions">
          {actions.map((a) => {
            const cls = a.primary ? 'border-cyan-700 bg-cyan-900/30 text-cyan-100' : 'border-white/10 text-gray-300'
            if (a.kind === 'link') return <Link key={a.id} to={a.to} className={`${act} ${cls} hover:text-white`}>{a.label}{a.primary ? ' (suggested)' : ''}</Link>
            if (a.kind === 'toggle') return <button key={a.id} type="button" aria-expanded={a.id === 'compare' ? compareOpen : undefined} onClick={a.id === 'compare' ? onToggleCompare : undefined} className={`${act} ${cls} hover:text-white`}>{a.label}{a.primary ? ' (suggested)' : ''}</button>
            return <span key={a.id} className="inline-flex items-center gap-1"><button type="button" disabled aria-disabled="true" title={a.reason} className={`${act} border-white/5 text-gray-600 cursor-not-allowed`}>{a.label}</button><span className="text-[10px] text-gray-500">({a.reason})</span></span>
          })}
        </div>
        {flags.showIds ? (
          <div className="text-[10px] font-mono text-gray-500 break-all" data-testid="debug-ids">
            Debug view · turn {row.seq} · first request {row.firstRequestId || 'none'} · {row.listed} request{row.listed === 1 ? '' : 's'} listed of {row.requests}
          </div>
        ) : null}
      </td>
    </tr>
  )
}
