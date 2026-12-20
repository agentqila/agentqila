import React, { useMemo } from 'react'
import InfoTip from '../../components/ds/InfoTip'
import PageFrame from '../../components/ds/PageFrame'
import { Link, useNavigate, useParams } from 'react-router-dom'
import NoData from '../../components/ds/NoData'
import Guide from '../../components/ds/Guide'
import useLoad from '../../components/ds/useLoad'
import useRunProvenance from '../../components/run/useRunProvenance'
import { fetchJson, isUuid } from '../../runsShared'
import { inForceRows, runOptions, runProvenance } from '../../ds/provenanceView'

const CARD = 'glass-card p-4'
const H = 'text-xs font-bold text-gray-200 font-mono uppercase tracking-wider'

/* Provenance of one run (/runs/:runId/provenance): where the agent came from and which rules governed the run.
   Real: agent name, client, origin, models, guard rules that fired, guard limits on the session. The rest is not recorded
   and shows 'No data available' (see the data-capture register, ids prov-*). */
export default function ProvenancePage() {
  const { runId } = useParams()
  const nav = useNavigate()
  const valid = isUuid(runId)
  const p = useRunProvenance(valid ? runId : '00000000-0000-0000-0000-000000000000', ['detail', 'guard', 'warnings'])
  const [runs] = useLoad(() => fetchJson('/api/runs?limit=30'), [])
  const items = useMemo(() => runProvenance(p.detail, p.guard, p.warnings), [p.detail, p.guard, p.warnings])
  const opts = runOptions(runs.data && runs.data.runs, 30)
  if (!valid) return <div className="text-xs text-red-400 font-mono">invalid run id</div>
  const inForce = inForceRows(items)
  const val = (it) => (it.value ? <span className="text-gray-200">{it.value}</span> : p.loading ? <span className="text-gray-600">loading…</span> : <NoData id={it.id} compact />)
  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Run provenance</h1>} testid="provenance-page"
      about={<>Origin and rules <InfoTip label="What provenance is">Provenance says where the agent came from and what rules governed the run.</InfoTip> <Link to={`/runs/${runId}?tab=lineage`} className="text-cyan-300 hover:underline" data-testid="prov-lineage-link">Lineage of this run →</Link></>}>
      <div className="max-w-5xl space-y-4">
      <div className="text-[11px] font-mono text-gray-500">
        <Link to="/runs" className="hover:text-cyan-300">Runs</Link>{' · '}
        <Link to={`/runs/${runId}`} className="hover:text-cyan-300" title={runId}>run {runId.slice(0, 8)}</Link>{' · Provenance'}
      </div>
      {p.errors.length ? <div className="text-[11px] font-mono text-amber-300">Some run data could not be read: {p.errors.join('; ')}</div> : null}

      <section className={CARD}>
        <label className="text-xs font-mono text-gray-300" htmlFor="prov-run-pick">Run{' '}</label>
        <select id="prov-run-pick" value={opts.some((o) => o.id === runId) ? runId : ''} onChange={(e) => e.target.value && nav(`/runs/${e.target.value}/provenance`)}
          className="bg-white/5 border border-white/10 rounded px-2 py-1 text-xs font-mono text-gray-200 max-w-full" data-testid="prov-run-picker">
          {!opts.some((o) => o.id === runId) ? <option value="">run {runId.slice(0, 8)} (not in the 30 newest)</option> : null}
          {opts.map((o) => <option key={o.id} value={o.id}>{o.label}</option>)}
        </select>
        <span className="text-[10px] font-mono text-gray-500 ml-2">the 30 newest runs of the last 7 days</span>
      </section>

      <section className={CARD} data-testid="provenance-table">
        <h2 className={H}>Provenance of this run</h2>
        <div className="overflow-x-auto mt-2">
          <table className="text-xs font-mono w-full">
            <thead><tr className="text-gray-500 text-left"><th className="py-1 pr-4 font-normal">Item</th><th className="pr-4 font-normal">Value</th><th className="font-normal">Note</th></tr></thead>
            <tbody>
              {items.map((it) => (
                <tr key={it.key} className="border-t border-white/5 align-top" data-testid={`prov-row-${it.key}`}>
                  <td className="py-1 pr-4 text-gray-300 whitespace-nowrap">{it.label}</td>
                  <td className="pr-4 max-w-md break-words">{val(it)}</td>
                  <td className="text-gray-500">{it.note}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <Guide answers="Which agent, models and rules produced this run." watch="A rules revision or signature that is not recorded: you cannot prove which policy governed the run." action={{ label: 'Open the run', to: `/runs/${runId}` }} />
      </section>

      <section className={CARD} data-testid="provenance-in-force">
        <h2 className={H}>Rules in force for a run</h2>
        <dl className="mt-2 grid grid-cols-[14rem_1fr] gap-x-4 gap-y-1 text-xs font-mono">
          {inForce.map((it) => (
            <React.Fragment key={it.key}><dt className="text-gray-500">{it.label}</dt><dd>{val(it)}</dd></React.Fragment>
          ))}
        </dl>
        <div className="text-[10px] font-mono text-gray-600 mt-2">Rules in force: not recorded per run. <InfoTip label="About rules in force">The guard rules that did fire in this run are listed in the table above; which rules were in force (including the ones that stayed quiet) is not recorded per run.</InfoTip></div>
      </section>
      </div>
    </PageFrame>
  )
}
