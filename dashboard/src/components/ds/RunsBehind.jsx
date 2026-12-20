import React, { useMemo } from 'react'
import { Link } from 'react-router-dom'
import useLoad from './useLoad'
import { fetchJson, fmtWhen } from '../../runsShared'
import { shortId } from '../../ds/scopeSearch'
import { scopeQs, behindRows, behindNote, silentRuns, scopeMiss, BEHIND } from '../../ds/scopeBehind'

const th = 'text-left font-normal py-1 pr-3'
const td = 'py-1 pr-3'

/* "Runs behind these figures" for a run / runs / session scope: every root run of the scope (its subagent runs counted
   with it) and the records of `metric` it holds, from GET /api/scope/runs-behind. Props: scope, metric (evaluation,
   reliability, telemetry, usage), testid, title (override), children (an extra sentence). The list is capped at 50 with
   a count note; a run that recorded nothing is listed with a zero, never dropped. */
export default function RunsBehind({ scope, metric, testid = 'runs-behind', title, children }) {
  const qs = scopeQs(scope).slice(1)
  const [r] = useLoad(() => fetchJson(`/api/scope/runs-behind?metric=${encodeURIComponent(metric)}&${qs}`), [metric, qs])
  const spec = BEHIND[metric]
  const rows = useMemo(() => behindRows(r.data, metric), [r.data, metric])
  const silent = silentRuns(r.data, metric)
  const total = r.data && typeof r.data.runs_total === 'number' ? r.data.runs_total : rows.length
  return (
    <div className="glass-card p-4 space-y-2" data-testid={testid}>
      <h3 className="text-sm font-bold text-white">{title || spec.title}</h3>
      {r.error ? <div className="text-xs text-red-400 font-mono">{scopeMiss(scope.kind, r.error, 'runs')}</div> : null}
      {r.loading && !r.data && !r.error ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading runs…</div> : null}
      {r.data && !rows.length ? <div className="text-xs text-gray-500 font-mono">No runs.</div> : null}
      {rows.length ? (
        <div className="overflow-x-auto"><table className="w-full text-xs font-mono">
          <thead className="text-gray-500"><tr><th className={th}>Run</th><th className={th}>Agent</th><th className={th}>Started</th><th className={th}>Subagents</th>{spec.cols.map(([k, label]) => <th key={k} className={th}>{label}</th>)}</tr></thead>
          <tbody>{rows.map(x => (
            <tr key={x.id} className="border-t border-white/5 text-gray-300">
              <td className={td}><Link to={x.to} className="text-cyan-300 hover:underline" title={x.id}>{x.title || shortId(x.id)}</Link> <span className="text-gray-600">{shortId(x.id)}</span></td>
              <td className={td}>{x.client || '—'}</td><td className={td}>{fmtWhen(x.started)}</td><td className={td}>{x.subagents}</td>
              {x.cells.map(c => <td key={c.key} className={td}>{c.text}</td>)}
            </tr>))}</tbody>
        </table></div>
      ) : null}
      {r.data ? <div className="text-[11px] font-mono text-gray-500" data-testid={`${testid}-note`}>{behindNote(rows.length, total)}</div> : null}
      {silent ? <div className="text-[11px] font-mono text-gray-500">{silent} of these runs recorded no {spec.noun}s, so they add nothing to the figures.</div> : null}
      {children}
    </div>
  )
}
