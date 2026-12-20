import React, { useMemo } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import NoData from './NoData'
import Guide from './Guide'
import InfoTip from './InfoTip'
import { parseScope, withScope, overallScope, supports } from '../../ds/scope'
import { shortId } from '../../ds/scopeSearch'
import { PAGE_SCOPE_VIEW, OVERALL_PARTS, runsNote } from '../../ds/scopePages'
import { fmtWhen } from '../../runsShared'

/* Shared pieces of the pages that take the run / runs / session scope (Overview, FinSecOps, Budget, Compliance). */

/** The page's scope from the URL, and how to change it. Overall (and a namespace/agent a page cannot honour) is the unchanged page. */
export function usePageScope(defaultRange) {
  const [params, setParams] = useSearchParams()
  const parsed = useMemo(() => parseScope(params, { defaultRange }), [params, defaultRange])
  const scope = supports(PAGE_SCOPE_VIEW, parsed.kind) ? parsed : overallScope(parsed.range)
  const setScope = (sc) => { const p = withScope(params, sc); p.delete('window'); setParams(p) }
  return { scope, setScope }
}

const th = 'text-left font-normal py-1 pr-3'
const td = 'py-1 pr-3'

/** "Runs behind these figures": a link to every run (capped by the server at 50) and the count note. `columns`: [{label, cell(row)}]. */
export function RunsBehind({ rows, total, columns, order, testid = 'runs-behind', answers = 'Which runs make up these figures?' }) {
  return (
    <div className="glass-card p-4 space-y-2 overflow-x-auto" data-testid={testid}>
      <h3 className="text-sm font-bold text-white">Runs behind these figures</h3>
      {!rows.length ? <div className="text-xs text-gray-500 font-mono">No runs.</div> : (
        <table className="w-full text-xs font-mono">
          <thead className="text-gray-500"><tr><th className={th}>Run</th><th className={th}>Agent</th><th className={th}>Started</th>
            {columns.map((c) => <th key={c.label} className={th}>{c.label}</th>)}</tr></thead>
          <tbody>{rows.map((r) => (
            <tr key={r.id} className="border-t border-white/5 text-gray-300">
              <td className={td}><Link to={r.to} className="text-cyan-300 hover:underline" title={r.id}>{r.title || shortId(r.id)}</Link> <span className="text-gray-600">{shortId(r.id)}</span></td>
              <td className={td}>{r.client || '—'}</td><td className={td}>{fmtWhen(r.started)}</td>
              {columns.map((c) => <td key={c.label} className={td}>{c.cell(r)}</td>)}
            </tr>))}</tbody>
        </table>
      )}
      <div className="text-[11px] font-mono text-gray-500" data-testid={`${testid}-note`}>{runsNote(rows.length, total, order)}</div>
      <Guide answers={answers} watch="one run holding most of the total" healthy action={{ label: 'Open Runs', to: '/runs' }} />
    </div>
  )
}

/** What stays an overall total on this page under a scope, each with its reason (never a made-up split). */
export function OverallParts({ page }) {
  const parts = OVERALL_PARTS[page] || []
  return (
    <div className="glass-card p-4 space-y-2" data-testid="overall-parts">
      <h3 className="text-sm font-bold text-white">Overall totals, not split by run</h3>
      <div className="text-[11px] font-mono text-gray-500">Overall only <InfoTip label="Why these are not split">These parts of the page are not recorded per run or Session ID, so they are not shown for this scope. Widen the scope to Overall to see them.</InfoTip></div>
      <ul className="space-y-1">
        {parts.map((p) => (
          <li key={p.id} className="text-xs font-mono text-gray-300" data-testid={`overall-${p.id}`}>
            <span className="text-gray-200">{p.label}</span> <span className="text-gray-500">· overall total</span> <NoData compact reason={p.reason} />
            <InfoTip label={`Why ${p.label} is not split`}>{p.reason}</InfoTip>
          </li>))}
      </ul>
    </div>
  )
}

/** The sentence on top of a scoped page: what it covers and where the session lives. */
export function ScopeWhat({ scope, v, sessions = [], sessionLink }) {
  const what = scope.kind === 'session' ? 'this Session ID' : scope.kind === 'run' ? 'this run' : 'these runs'
  const sub = v.family > v.runCount ? ` and ${v.family - v.runCount} subagent run${v.family - v.runCount === 1 ? '' : 's'}` : ''
  return (
    <div className="text-[11px] font-mono text-gray-400" data-testid="scope-what">
      {scope.kind === 'session' ? `Session ID ${scope.sessionId}: ` : ''}{v.runCount} run{v.runCount === 1 ? '' : 's'}{sub}<InfoTip className="ml-1" label="What this covers">Over {what === 'this run' ? 'its' : 'their'} whole life. A subagent run is counted with its parent.</InfoTip>
      {scope.kind !== 'session' ? (
        <span className="ml-2" data-testid="scope-session-note">
          {sessions.length ? sessions.map((id) => (sessionLink ? <Link key={id} to={sessionLink(id)} className="text-cyan-300 hover:underline mr-2">Session ID {shortId(id)} →</Link> : <span key={id} className="mr-2">Session ID {shortId(id)}</span>))
            : <NoData compact reason="No Session ID recorded for these runs: the agent did not send one. It is only a label, so the runs themselves are unaffected." />}
        </span>
      ) : null}
      {scope.kind === 'run' ? <Link to={`/runs/${scope.runId}`} className="ml-2 text-cyan-300 hover:underline">Open the run page →</Link> : null}
    </div>
  )
}
