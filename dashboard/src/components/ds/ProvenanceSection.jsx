import React, { useState } from 'react'
import NoData from './NoData'
import InfoTip from './InfoTip'
import useLoad from './useLoad'
import DisabledAction from '../run/DisabledAction'
import useRunProvenance from '../run/useRunProvenance'
import { fetchJson } from '../../runsShared'
import { assetActions, assetFacts, inForceRows, runOptions, runProvenance } from '../../ds/provenanceView'

const H = 'text-xs font-bold text-gray-200 font-mono uppercase tracking-wider'

/* Provenance section of a catalog asset (agent, skill, tool or MCP server): where it came from and what rules governed it.
   `data` = GET /api/catalog/assets/{id}; `role` = the signed-in role. Created by and Origin come from the asset record
   (Origin is Mirrored when the record has a mirror, else Managed). Signature, Approval, versions, pins and 'used by' are not
   recorded: 'No data available'. Actions need endpoints that do not exist and are disabled with the reason. */
export default function ProvenanceSection({ data, role }) {
  const a = (data && data.asset) || {}
  const facts = assetFacts(data)
  const actions = assetActions({ role })
  const [runs] = useLoad(() => fetchJson('/api/runs?limit=20'), [])
  const opts = runOptions(runs.data && runs.data.runs, 20)
  const [pick, setPick] = useState('')
  const runId = pick || ''
  const prov = useRunProvenance(runId || '00000000-0000-0000-0000-000000000000', ['detail'])
  const rows = runId ? inForceRows(runProvenance(prov.detail, null, null)) : []
  return (
    <div className="space-y-4" data-testid="provenance-section">
      <p className="text-[11px] font-mono text-gray-500">Provenance <InfoTip label="What provenance is">Provenance says where {a.name || 'this asset'} came from and what rules governed it. The same section works for an agent, a skill, a tool or an MCP server.</InfoTip></p>

      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3" data-testid="prov-facts">
        {facts.map((f) => (
          <div key={f.key} className="glass-card p-3" data-testid={`prov-fact-${f.key}`}>
            <div className="text-[10px] uppercase tracking-wider text-gray-500 font-mono">{f.label}</div>
            <div className="text-sm font-bold font-mono text-white mt-1">{f.value || <NoData id={f.id} compact />}</div>
            {f.value ? <div className="text-[10px] font-mono text-gray-500 mt-1">{f.sub}</div> : <div className="mt-1"><NoData id={f.id} /></div>}
          </div>
        ))}
      </div>

      <section data-testid="prov-versions">
        <h3 className={H}>Version history</h3>
        <div className="mt-1"><NoData id="prov-asset-versions" /></div>
        <div className="mt-2"><DisabledAction label="Pin" testid="prov-pin-row" reason="there are no versions to pin" /></div>
      </section>

      <section data-testid="prov-in-force">
        <h3 className={H}>Rules in force for a run</h3>
        <div className="mt-1 flex flex-wrap items-center gap-2">
          <label htmlFor="prov-asset-run" className="text-[11px] font-mono text-gray-500">Run</label>
          <select id="prov-asset-run" value={runId} onChange={(e) => setPick(e.target.value)} data-testid="prov-asset-run-picker"
            className="bg-white/5 border border-white/10 rounded px-2 py-1 text-xs font-mono text-gray-200 max-w-full">
            <option value="">{runs.loading ? 'loading runs…' : opts.length ? 'choose a run' : 'no runs in the last 7 days'}</option>
            {opts.map((o) => <option key={o.id} value={o.id}>{o.label}</option>)}
          </select>
        </div>
        {runId ? (
          <dl className="mt-2 grid grid-cols-[14rem_1fr] gap-x-4 gap-y-1 text-xs font-mono" data-testid="prov-in-force-rows">
            <dt className="text-gray-500">{a.name || 'asset'} version used</dt><dd><NoData id="prov-asset-version-used" compact /></dd>
            {rows.map((it) => (
              <React.Fragment key={it.key}><dt className="text-gray-500">{it.label}</dt>
                <dd>{it.value ? <span className="text-gray-200">{it.value}</span> : prov.loading ? <span className="text-gray-600">loading…</span> : <NoData id={it.id} compact />}</dd></React.Fragment>
            ))}
          </dl>
        ) : <div className="text-[11px] font-mono text-gray-500 mt-2">Choose a run to see the agent and the rules recorded for it.</div>}
      </section>

      <section data-testid="prov-used-by">
        <h3 className={H}>Used by</h3>
        <div className="mt-1"><NoData id="prov-asset-used-by" /></div>
        <div className="text-[10px] font-mono text-gray-600 mt-1">Tool decisions <InfoTip label="Where tool decisions are">Tool decisions per tool key over 7 days are on the Usage tab (they do not say which agent made them).</InfoTip></div>
      </section>

      <section data-testid="prov-actions">
        <h3 className={H}>Actions</h3>
        <ul className="mt-2 space-y-2">
          {actions.map((x) => (
            <li key={x.id}>
              <DisabledAction label={x.id === 'revoke' ? `Revoke ${a.name || 'asset'}` : x.label} tone={x.tone} reason={x.reason} testid={`prov-act-${x.id}`} />
              {x.confirm ? <div className="text-[10px] font-mono text-gray-600 mt-0.5">Asks you to confirm first: &ldquo;Revoke {a.name || 'this asset'} for the agents using it? Their calls to it will be refused.&rdquo;</div> : null}
            </li>
          ))}
        </ul>
        <p className="text-[11px] font-mono text-gray-500 mt-2">Why actions are disabled <InfoTip label="Why Pin, Revoke and Request approval are disabled">Pin, Revoke and Request approval need the manage privilege on the namespace; without it they are disabled with that reason.</InfoTip></p>
        <div className="mt-1.5 text-[10px] font-mono text-gray-500">How to read this section <InfoTip label="What this section answers and what to watch for">
          <div className="space-y-0.5" data-testid="prov-guide">
            <div><span className="text-gray-400">Answers:</span> who made this asset, where it came from, whether it is signed and approved, and which rules governed the runs that used it.</div>
            <div><span className="text-gray-400">Watch for:</span> origin External or Mirrored with no approval, or a version in use that was never approved.</div>
          </div>
        </InfoTip></div>
      </section>
    </div>
  )
}
