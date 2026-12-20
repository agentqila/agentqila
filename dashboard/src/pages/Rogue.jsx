import React, { useMemo } from 'react'
import PageFrame from '../components/ds/PageFrame'
import { Link, useSearchParams } from 'react-router-dom'
import ScopeBar from '../components/ds/ScopeBar'
import InfoTip from '../components/ds/InfoTip'
import { withScope } from '../ds/scope'
import { pageScope, scopeQuery, scopedMissText, runLinks, SCOPE_VIEWS } from '../ds/pageScope'
import useLoad from '../components/ds/useLoad'
import { NoData, NoCell, Pill, Section, DisabledAction, useIsAdmin, MANAGE_REASON } from '../components/ds/Wf'
import { fetchJson } from '../runsShared'
import { AGENT_STATES, LADDER_STEPS } from '../ds/anomaliesView'

// Border styles tell the three states apart without colour: dashed, solid, double.
const STATE_BORDER = { watching: 'border-2 border-dashed border-amber-700/60', suspected: 'border-2 border-solid border-orange-600/60', confirmed: 'border-[3px] border-double border-red-600/60' }
const NO_ENDPOINT = 'Response steps are not available'
const AGENT_RUNS_READ = 10 // a few runs or a session: the agents of this many runs are read (one request each), the rest are named

function agentList(d) {
  const list = Array.isArray(d) ? d : d && Array.isArray(d.agents) ? d.agents : []
  return list.map((a, i) => ({ key: a.run_id || i, name: a.label || a.name || a.agent_id || a.run_id || `agent ${i + 1}`, main: !!a.main }))
}

export default function Rogue() {
  const isAdmin = useIsAdmin()
  const [sp, setSp] = useSearchParams()
  const scope = useMemo(() => pageScope(sp), [sp])
  const setScope = sc => setSp(withScope(sp, sc))
  const run = scope.kind === 'run' ? scope.runId : ''
  const qs = scopeQuery(scope)
  // a few runs or a session: the root runs of the scope come from GET /api/scope/runs (a single run needs no lookup)
  const many = scope.kind === 'runs' || scope.kind === 'session'
  const [roots] = useLoad(() => (many ? fetchJson(`/api/scope/runs?${qs}`).catch(e => ({ runs: null, error: e.message })) : Promise.resolve(null)), [qs])
  const rootList = many ? ((roots.data && roots.data.runs) || []) : []
  const rootIds = run ? [run] : rootList.slice(0, AGENT_RUNS_READ).map(r => r.run_id)
  const [ag] = useLoad(() => (rootIds.length
    ? Promise.all(rootIds.map(id => fetchJson(`/api/runs/${encodeURIComponent(id)}/agents`).then(d => ({ id, agents: agentList(d) })).catch(() => ({ id, agents: null }))))
    : Promise.resolve([])), [rootIds.join(',')])
  const groups = ag.data || []
  const behind = runLinks(rootList.map(r => r.run_id), many && roots.data ? roots.data.runs_total : 0)
  return (
    <div className="space-y-4" data-testid="rogue-page">
      <PageFrame title="Run with a flagged agent" heading={<h1 className="text-lg font-bold text-white">Run with a flagged agent</h1>}
        about="How a run looks when an agent is flagged: the state, the first-level response, how a stop is enforced, and the namespace kill switch."
        actions={run ? <Link to={`/runs/${run}`} className="text-xs font-mono text-cyan-300 hover:underline">Open run {run.slice(0, 8)} (classic view) →</Link> : <Link to="/runs" className="text-xs font-mono text-cyan-300 hover:underline">Choose a run →</Link>} />
      <ScopeBar scope={scope} setScope={setScope} view={SCOPE_VIEWS.rogue} sessionName={scope.kind === 'session' ? scope.sessionId.slice(0, 8) : undefined}
        note="Only the agent list follows the scope. Agent state, enforcement and the kill switch are not recorded yet (no detector, no ladder endpoint); they are the same for every scope." />

      <Section title="Agent state" testid="rogue-state" hint="Behaviour outside its normal range, and outside its grants">
        <div className="flex gap-2 flex-wrap" aria-label="The three states">
          {AGENT_STATES.map(s => (
            <div key={s.id} className={`rounded-lg p-2 text-xs font-mono text-gray-300 ${STATE_BORDER[s.id]}`}>
              <b className="text-white">{s.label}</b><div className="text-[10px] text-gray-500 max-w-[16rem]">{s.note}</div>
            </div>))}
        </div>
        <NoData id="rogue.state" />
        <div className="flex gap-2 flex-wrap items-center pt-1">
          <DisabledAction label="Pause (debug hold)" reason={NO_ENDPOINT} planned />
          <DisabledAction label="Stop with checkpoint" reason={NO_ENDPOINT} planned danger />
          <DisabledAction label="Mark expected" reason={NO_ENDPOINT} planned />
        </div>
        <div className="text-[11px] text-gray-500 font-mono">Ladder: {LADDER_STEPS.map(s => s.name.toLowerCase()).join(', then ')}. <Link to="/incidents/feed" className="text-cyan-300 hover:underline">Response ladder by criticality →</Link></div>
      </Section>

      <Section title="Stop requested by AgentQila: enforced at the proxy" testid="rogue-enforcement"
        guide={{ answers: 'Is the stop really enforced, not just requested?', watch: 'a step that is not Enforced, Saved or Sent', action: { label: 'Open Anomalies', to: '/incidents/feed' } }}>
        <div className="text-xs text-gray-300 font-mono">Enforced at the proxy <InfoTip label="How a stop is enforced">The proxy refuses every further request from a stopped agent. <b>The agent cannot ignore it.</b></InfoTip></div>
        <ol className="text-xs font-mono text-gray-400 space-y-1" aria-label="Enforcement steps">
          <li>1. Proxy refuses new requests from the agent <Pill>Not requested</Pill></li>
          <li>2. Checkpoint saved <Pill>Not requested</Pill></li>
          <li>3. Stop message returned to the agent <Pill>Not requested</Pill></li>
        </ol>
        <NoData id="rogue.enforcement" />
        <div className="text-[11px] text-gray-500 font-mono">Cooperative stop <InfoTip label="What the cooperative stop message does">The agent is also asked to stop cooperatively through a returned message, so it can finish cleanly. Enforcement never depends on it: if it ignores the message, every request is still refused.</InfoTip></div>
      </Section>

      <Section title="Agents in this run" testid="rogue-agents"
        guide={{ answers: 'Which agents are behaving normally?', watch: 'any chip other than Normal', action: { label: 'Open Anomalies', to: '/incidents/feed' } }}>
        {many && roots.data && roots.data.error ? <div className="text-xs text-red-400 font-mono" data-testid="rogue-scope-error">{scopedMissText(scope.kind, roots.data.error, 'agents')}</div> : null}
        {!run && !many ? <div className="text-xs text-gray-500 font-mono">No run selected. Pick a run or Session ID above, open this page from a run, or add ?run=&lt;run id&gt; to the address.</div>
          : ag.loading || (many && roots.loading) ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading agents…</div>
            : !groups.length ? <div className="text-xs text-gray-500 font-mono">{many ? 'No runs in this scope.' : 'No agents recorded for this run.'}</div>
              : groups.map(g => {
                const agents = g.agents || []
                return (
                  <div key={g.id} className="space-y-1" data-testid="rogue-run-agents">
                    {many ? <div className="text-[11px] font-mono text-gray-400"><Link to={`/runs/${g.id}`} className="text-cyan-300 hover:underline" title={g.id}>Run {g.id.slice(0, 8)}</Link></div> : null}
                    {g.agents === null ? <div className="text-xs text-gray-500 font-mono">Could not load the agents of this run.</div>
                      : !agents.length ? <div className="text-xs text-gray-500 font-mono">No agents recorded for this run.</div>
                        : <div className="flex gap-2 flex-wrap">{agents.map(a => (
                          <span key={a.key} className="rounded-lg border border-white/10 px-2 py-1 text-xs font-mono text-gray-300">{a.name}{a.main ? ' (main)' : ''} <NoCell id="rogue.agents_in_run" label="state not evaluated" /></span>))}</div>}
                  </div>)
              })}
        {many && rootList.length ? (
          <div className="text-[11px] font-mono text-gray-500" data-testid="rogue-runs-note">
            {rootList.length > AGENT_RUNS_READ ? `Agents are read for the first ${AGENT_RUNS_READ} of ${behind.total} runs. ` : ''}Runs in this scope:{' '}
            {behind.links.map(l => <Link key={l.id} to={l.to} className="text-cyan-300 hover:underline mr-2" title={l.id}>{l.short}</Link>)} {behind.note}
          </div>) : null}
        <NoData id="rogue.agents_in_run" />
        <div className="text-[10px] text-gray-600 font-mono">Activity per agent by hour <InfoTip label="How to read the heatmap">(levels 0 to 4, a white outline marks the windows an anomaly covers)</InfoTip> is on the run heatmap: <Link to={run ? `/runs/${run}?tab=heat` : '/runs/heatmap'} className="text-cyan-300 hover:underline">open it →</Link></div>
      </Section>

      <Section title="Namespace kill switch" testid="rogue-kill"
        guide={{ answers: 'Can I stop everything in this namespace at once?', watch: 'more than one agent flagged, or a Confirmed state', allowed: isAdmin, denyReason: MANAGE_REASON, action: { label: 'Open Anomalies', to: '/incidents/feed' } }}>
        <div className="flex items-center gap-2 flex-wrap">
          <button type="button" disabled aria-disabled="true" title={isAdmin ? NO_ENDPOINT : MANAGE_REASON}
            className="px-2.5 py-1 rounded border border-red-500/30 text-red-300 text-xs font-mono opacity-60 cursor-not-allowed">Stop all agents in this namespace</button>
          <span className="text-[10px] text-gray-600 font-mono">{isAdmin ? NO_ENDPOINT : MANAGE_REASON}</span>
        </div>
        <div className="text-[11px] text-gray-500 font-mono">What it would do <InfoTip label="What the kill switch would do and who may use it">Would stop every agent in the namespace and save a checkpoint for each; every new request from the namespace is refused until you lift it. You would be asked to confirm first. Needs the manage privilege on the namespace; members see this button disabled with that reason.</InfoTip></div>
        <NoData id="rogue.kill_switch" />
      </Section>
    </div>
  )
}
