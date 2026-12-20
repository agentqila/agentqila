import React, { useMemo } from 'react'
import InfoTip from '../ds/InfoTip'
import Guide from '../ds/Guide'
import NoData from '../ds/NoData'
import DataHandled from '../ds/DataHandled'
import { TrendCard } from '../ds/Trend'
import useLoad from '../ds/useLoad'
import { fetchJson, errText, arr } from '../../runsShared'
import { runLatencyPoints } from '../../ds/runLatency'
import { fmtMs } from '../../ds/series'

/* What the run page shows under the key figures besides the tabs: the provenance line, the reading guide for the figures,
   the Data handled strip for this run and the latency of this run (provider time, and time added by AgentQila,
   kept apart). Provider latency is built from the run's own request list (read lazily, only when this tab is open);
   what the run does not record says 'No data available' (ds/noData). */
export default function RunOverviewExtras({ runId }) {
  const [{ data, error }] = useLoad(() => fetchJson(`/api/runs/${runId}/requests`).catch(e => { throw new Error(errText(e)) }), [runId])
  const lat = useMemo(() => runLatencyPoints(arr(data && data.requests)), [data])
  return (
    <div className="space-y-4" data-testid="run-extras">
      <Guide answers="How big is this run, and who spent it?" watch="subagents above 80% of cost" healthy={false} action={{ label: 'Open Agents and Handoffs', to: `/runs/${runId}?tab=agents` }} />
      <DataHandled scope="This run" data={null} noDataId="guard-run-data-handled" guardTo="/guard" />
      <div>
        <h2 className="text-sm font-bold text-white">Latency in this run</h2>
        <div className="text-[11px] font-mono text-gray-500">Time split <InfoTip label="About the time split">Provider time and time added by AgentQila are kept apart.</InfoTip></div>
      </div>
      {error ? <div className="text-xs font-mono text-gray-500">Could not load the requests: {error}</div> : null}
      <TrendCard title="Provider latency" series="pct" points={lat.points} spanHours={undefined} fmt={fmtMs} rangeLabel="this run" height={160}
        noData={data && !lat.points.length ? 'run.latency-provider' : undefined}
        guide={{ answers: 'Is the provider getting slower?', watch: 'P95 worsening for 2 days', healthy: false, action: { label: 'Open the slowest requests', to: `/runs/${runId}?tab=turns&view=events` } }} />
      <TrendCard title="Added by AgentQila" noData="guard-run-latency-split"
        guide={{ answers: 'How much time does AgentQila add?', watch: 'P95 above 40 ms', healthy: true }} />
    </div>
  )
}
