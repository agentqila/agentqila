import React from 'react'
import { Link } from 'react-router-dom'
import NoData from '../ds/NoData'
import useRunProvenance from './useRunProvenance'
import { headerItems, runProvenance } from '../../ds/provenanceView'

/* 'Provenance: agent X vX · policy bundle · rules revision · signature  Open →' on the Run page header.
   Items the database does not record (agent version, policy bundle, rules revision, signature) say 'No data available';
   the agent name comes from the run record. Reads /api/runs/{id} only (one request, no live refresh). */
export default function ProvenanceLine({ runId }) {
  const p = useRunProvenance(runId, ['detail'])
  const items = headerItems(runProvenance(p.detail, null, null))
  return (
    <div className="text-[11px] font-mono text-gray-400 flex flex-wrap items-center gap-x-2 gap-y-1" data-testid="provenance-line">
      <span className="text-gray-500">Provenance:</span>
      {items.map((it, i) => (
        <React.Fragment key={it.key}>
          {i > 0 ? <span aria-hidden="true" className="text-gray-700">·</span> : null}
          <span data-testid={`prov-${it.key}`}>
            <span className="text-gray-500">{it.label.toLowerCase()} </span>
            {it.value ? <span className="text-gray-200">{it.value}</span> : p.loading ? <span className="text-gray-600">…</span> : <NoData id={it.id} compact />}
          </span>
        </React.Fragment>
      ))}
      <Link to={`/runs/${runId}/provenance`} className="text-cyan-300 hover:underline" data-testid="provenance-open">Open →</Link>
    </div>
  )
}
