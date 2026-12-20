import React from 'react'
import useLoad from './useLoad'
import Collapsible from './Collapsible'
import InfoTip from './InfoTip'
import LoadNotes from './LoadNotes'
import NoData from './NoData'
import StatTile from './StatTile'
import TrustBadge from './TrustBadge'
import { fetchJson, fmtUsd, num } from '../../runsShared'
import { splitRows, coverageFigure, LEGACY_LABEL } from '../../ds/sources'

/* Overview: requests, cost and savings by the path a run came in by (proxy, embedded SDK, gateway, hybrid). Runs written
   before the path was recorded are their own row, Not recorded: nothing is guessed into the others. */
function PathSplitBody({ since, refreshKey }) {
  const [load] = useLoad(() => fetchJson(`/api/path-split?since=${encodeURIComponent(since)}`), [since, refreshKey], { soft: null, live: true })
  const data = load.data
  const rows = splitRows(data)
  return (
    <Collapsible title="By path" testid="path-split" defaultOpen={false} remember
      count={data && data.available ? rows.length : undefined}
      status={load.error && !data ? { text: `Could not load: ${load.error}`, tone: 'error' } : load.loading && !data ? { text: 'Loading…', tone: 'loading' } : null}
      summary={data && data.available ? `${rows.length} path${rows.length === 1 ? '' : 's'} in this window` : ''}>
      <div className="text-[11px] text-gray-500 font-mono">
        How requests came in.
        <InfoTip label="About the path split">Path is how a run reached this install: through the proxy, through the embedded SDK (a host that uploads its records), through an MCP or A2A gateway, or more than one of them (hybrid). Cost is priced from the usage rows as on the rest of this page. Savings are the compression estimate stored on each run. Runs written before the path was recorded are counted under Not recorded.</InfoTip>
      </div>
      <LoadNotes loads={[['path split', load]]} />
      {data && data.available === false ? <NoData id="overview.path-split" /> : null}
      {data && data.available && !rows.length ? <div className="text-xs text-gray-500 font-mono">No requests in this window.</div> : null}
      {rows.length ? (
        <div className="overflow-x-auto">
        <table className="w-full min-w-[28rem] text-xs font-mono" data-testid="path-split-table">
          <thead><tr className="text-left text-gray-500 text-[10px] uppercase">
            <th className="pb-1 pr-3 font-normal">Path</th><th className="pb-1 pr-3 font-normal text-right">Requests</th>
            <th className="pb-1 pr-3 font-normal text-right">Cost</th><th className="pb-1 font-normal text-right">Savings</th></tr></thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.path} className={`border-b border-white/5 ${r.path === 'unrecorded' ? 'text-gray-500' : 'text-gray-300'}`} data-testid={`path-row-${r.path}`}>
                <td className="py-1.5 pr-3">{r.label}</td>
                <td className="pr-3 text-right tabular-nums">{num(r.requests).toLocaleString('en-US')} <span className="text-gray-500">({r.requestShare}%)</span></td>
                <td className="pr-3 text-right tabular-nums">{fmtUsd(r.cost_usd)} <span className="text-gray-500">({r.costShare}%)</span><TrustBadge trust={r.trust && r.trust.cost} compact /></td>
                <td className="text-right tabular-nums">{fmtUsd(r.savings_usd)} <span className="text-gray-500">({r.savingsShare}%)</span><TrustBadge trust={r.trust && r.trust.savings} compact /></td>
              </tr>
            ))}
          </tbody>
        </table>
        </div>
      ) : null}
    </Collapsible>
  )
}

/* The origin coverage tile: the share of classifiable runs whose origin (who started the run) could be decided, with the
   undecided count under it. Runs recorded before classification existed are left out of the figure (they are named under it).
   No answer from the server shows No data in the value place, with the reason visible, and the tile keeps its structure. */
export function CoverageTile({ coverage }) {
  const fig = coverageFigure(coverage)
  return (
    <StatTile label="Origin coverage" testid="origin-coverage" value={fig ? fig.value : <NoData id="overview.origin-coverage" compact />}
      sub={fig ? fig.sub : 'not available: the coverage read failed or the server is older than this figure'} tone={fig ? fig.tone : 'text-white'}
      view={{ to: '/runs', label: 'View runs' }}>
      {fig && fig.reasons.length ? <div className="text-[10px] text-gray-500 mt-1 font-mono break-words" data-testid="origin-reasons">{fig.reasons.join(' · ')}</div> : null}
      <div className="mt-1 text-[10px] text-gray-500 font-mono">
        What this means <InfoTip label="About origin coverage">Origin says who started a run: a person, another agent, a subagent or a script. Coverage is the share of classifiable runs whose origin could be decided. Some cannot be: a resumed session, a hook prompt, a notification, a nudge, or no prompt at all; those are the unknown ones counted under the figure. Runs that started before classification existed ({LEGACY_LABEL}) are not counted, in this figure or in any percentage.</InfoTip>
      </div>
    </StatTile>
  )
}

import CapabilityGate from './CapabilityGate'
export default function PathSplit(props) {
  return <CapabilityGate id="feature:path-label" what="Path split"><PathSplitBody {...props} /></CapabilityGate>
}
