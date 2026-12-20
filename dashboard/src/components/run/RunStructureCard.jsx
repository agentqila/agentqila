import React from 'react'
import { Link } from 'react-router-dom'
import { structureOf } from '../../ds/runSource'

/* Execution structure of an embedded run (workflow, agents, tools, approvals): the part an embedded run carries and a
   proxy run does not. Figures are execution_summary's; a run with no execution events shows nothing. */
export default function RunStructureCard({ summary, to }) {
  const s = structureOf(summary)
  if (!s) return null
  const cells = [['Nodes', s.nodes], ['Failed', s.failed], ['Recovered failures', s.recovered], ['Approvals pending', s.approvalsPending],
    ['Coverage', s.coverage === null ? 'not measured' : `${s.coverage}%`]]
  return (
    <section className="glass-card p-3 space-y-2" data-testid="run-structure-card">
      <h2 className="text-sm font-bold text-white">Execution structure</h2>
      <div className="grid grid-cols-2 md:grid-cols-5 gap-3 text-xs font-mono">
        {cells.map(([k, v]) => <div key={k}><div className="text-gray-500">{k}</div><div className="text-gray-100 text-sm">{v}</div></div>)}
      </div>
      <Link to={to} className="cc-text-label font-mono text-cyan-300 hover:underline" data-testid="structure-link">Open the execution tree →</Link>
    </section>
  )
}
