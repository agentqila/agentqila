import React from 'react'
import { Link } from 'react-router-dom'
import useRunJson from './useRunJson'
import { arr, fmtWhen } from '../../runsShared'
import { entityRoute } from '../../ds/entityLinks'

const SEV = { critical: 'text-red-400', high: 'text-red-400', medium: 'text-amber-300', warning: 'text-amber-300', low: 'text-gray-300', info: 'text-gray-300' }

/* The Incidents lens of this run: the incidents linked to the run or its subagents (the same links the incident signal counts). */
export default function RunIncidentsTab({ runId }) {
  const { data, error } = useRunJson(runId, `/api/runs/${encodeURIComponent(runId)}/incidents`)
  if (error && !data) return <div className="text-xs text-red-400 font-mono">{error}</div>
  if (!data) return <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</div>
  const list = arr(data.incidents)
  return (
    <div className="glass-card p-4 overflow-x-auto" data-testid="run-incidents-tab">
      <h3 className="text-sm font-bold text-white mb-3">Incidents linked to this run</h3>
      {!list.length ? <div className="text-xs text-gray-500 font-mono" data-testid="run-incidents-none">No incident is linked to this run or its subagents.</div> : (
        <table className="w-full text-xs font-mono">
          <thead><tr className="text-gray-500 text-left border-b border-white/5"><th className="py-1 pr-3">Incident</th><th className="pr-3">Title</th><th className="pr-3">Severity</th><th className="pr-3">Status</th><th className="pr-3">First seen</th><th>Last seen</th></tr></thead>
          <tbody>
            {list.map((i) => (
              <tr key={i.id} className="border-b border-white/5 text-gray-300" data-testid="run-incident-row">
                <td className="py-1.5 pr-3 whitespace-nowrap"><Link to={entityRoute('incident', i.id)} className="text-cyan-300 hover:underline">{i.number}</Link></td>
                <td className="pr-3">{i.title}</td>
                <td className={`pr-3 ${SEV[String(i.severity).toLowerCase()] || 'text-gray-300'}`}>{i.severity || '-'}</td>
                <td className="pr-3">{i.status || '-'}</td>
                <td className="pr-3 whitespace-nowrap">{i.first_seen ? fmtWhen(new Date(i.first_seen * 1000).toISOString()) : '-'}</td>
                <td className="whitespace-nowrap">{i.last_seen ? fmtWhen(new Date(i.last_seen * 1000).toISOString()) : '-'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {data.truncated ? <div className="cc-text-meta text-amber-300 font-mono mt-2">Showing the newest incidents only.</div> : null}
      <div className="mt-3 text-xs font-mono"><Link to="/incidents" className="text-cyan-300 hover:underline">All incidents →</Link></div>
    </div>
  )
}
