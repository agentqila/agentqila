import React, { useMemo } from 'react'
import { Link } from 'react-router-dom'
import useLoad from '../../components/ds/useLoad'
import StatTile from '../../components/ds/StatTile'
import PageFrame from '../../components/ds/PageFrame'
import ScopeBar from '../../components/ds/ScopeBar'
import { RunsBehind, OverallParts, ScopeWhat } from '../../components/ds/ScopePage'
import ScopedPipelineGraph from '../../components/PipelineGraphCard'
import { scopeParams, scopeUrl, sessionScope, topologyUrl } from '../../ds/scope'
import { shortId } from '../../ds/scopeSearch'
import { summaryView, missText, PAGE_SCOPE_VIEW } from '../../ds/scopePages'
import { fetchJson, fmtUsd, fmtCost, fmtTokens, fmtPct, fmtCompressedApprox } from '../../runsShared'

const num = (x) => (typeof x === 'number' && Number.isFinite(x) ? x : 0)

/* The Overview of one run, a few runs or one session, over their whole life. Every figure is summed by the server
   (GET /api/scope/summary) from rows that carry a run id: spend and cache from the usage rows through the same spend code
   as the overall tiles, safety from the runs' counters, guard events and tool decisions by run id. The runs behind the
   figures are listed; what has no per-run record stays an overall total and says why. */
export default function ScopedOverview({ scope, setScope }) {
  const qs = scopeParams(scope).toString()
  const [sc] = useLoad(() => fetchJson(`/api/scope/summary?${qs}`), [qs])
  const d = sc.data
  const v = useMemo(() => summaryView(d), [d])
  const sessionName = scope.kind === 'session' ? shortId(scope.sessionId) : undefined
  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Overview</h1>} testid="overview-scoped"
      about={<>Spend, cache health, safety and what AgentQila did for {scope.kind === 'session' ? 'one Session ID' : scope.kind === 'run' ? 'one run' : 'a few runs'}, over {scope.kind === 'run' ? 'its' : 'their'} whole life.</>}>
      <ScopeBar scope={scope} setScope={setScope} view={PAGE_SCOPE_VIEW} sessionName={sessionName} />
      {sc.error ? <div className="text-xs text-red-400 font-mono" data-testid="scope-error">{missText(scope.kind, sc.error, 'the overview')}</div> : null}
      {sc.loading && !d && !sc.error ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading overview…</div> : null}
      {d ? (
        <>
          <ScopeWhat scope={scope} v={v} sessions={v.sessions} sessionLink={(id) => `?${scopeParams(sessionScope(id))}`} />
          <div className="grid grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-3">
            <StatTile label="Spend · lifetime" testid="ov-spend" value={fmtCost(v.spend.cost, v.spend.approx)}
              sub={`${num(v.spend.requests).toLocaleString('en-US')} LLM calls · ${fmtUsd(v.spend.saved)} saved by caching${v.spend.unpriced ? ` · ${v.spend.unpriced} unpriced` : ''}${v.spend.approx ? ' · ≈ includes calls before 2026-10-11 (1-hour writes priced as 5-minute)' : ''}`}
              guide={{ answers: 'What did the LLM calls of these runs cost?', watch: 'a run far above the others', action: { label: 'Open costliest runs', to: '/runs?sort=cost' } }} />
            <StatTile label="Cache hit rate" testid="ov-cache" value={`${Math.round(v.cache.rate * 100)}%`} sub={`${v.cache.misses} misses · ${fmtUsd(v.cache.missCost)}`} tone={v.cache.misses ? 'text-amber-300' : 'text-white'}
              guide={{ answers: 'How much input came from the prompt cache?', watch: 'misses: each one re-pays the prefix', healthy: !v.cache.misses, action: { label: 'See runs with misses', to: '/runs?sort=cost' } }} />
            <StatTile label="Compression" testid="ov-compression" value={`${fmtCompressedApprox(v.compression.tokens, v.compression.approx ? 1 : 0)} tok`}
              sub={`est. ${fmtUsd(v.compression.usd)} saved · ${fmtPct(v.compression.pct)} of input${v.compression.added ? ` · +${fmtTokens(v.compression.added)} grew` : ''}`} tone={v.compression.tokens ? 'text-emerald-300' : 'text-white'}
              guide={{ answers: 'Tokens removed before the model saw them (estimate)', watch: v.compression.added ? 'tokens added instead of saved' : undefined, healthy: !v.compression.added, action: { label: 'Open Compression', to: scopeUrl('/cost/savings', scope) } }} />
            <StatTile label="Runs" testid="ov-runs" value={v.runCount} sub={`${Math.max(v.family - v.runCount, 0)} subagent runs · ${num(v.spend.requests)} LLM calls`}
              guide={{ answers: 'How many agent runs are in this scope?', watch: 'an unexpected count', action: { label: 'Open Runs', to: '/runs' } }} />
            <StatTile label="Safety" testid="ov-safety" value={v.safety.warned + v.safety.blocked} tone={v.safety.errors ? 'text-red-300' : 'text-white'}
              sub={`${v.safety.warned} warned · ${v.safety.blocked} blocked · ${v.safety.errors} errors`}
              guide={{ answers: 'Did guardrails warn or block anything in these runs?', watch: 'pipeline errors (a block is the rules working)', healthy: !v.safety.errors, action: { label: 'Review in Safety', to: '/guard' } }} />
            <StatTile label="Guard events" testid="ov-guard" value={v.guard.total} sub={v.guard.kinds.length ? v.guard.kinds.map((k) => `${k.events} ${k.label}`).join(' · ') : 'none recorded for these runs'}
              tone={v.guard.kinds.some((k) => /warn/.test(k.label) && k.events > 0) ? 'text-amber-300' : 'text-white'}
              guide={{ answers: 'What did the runaway guard record for these runs?', watch: 'a block or stop is the rules working; warnings are shown in amber', healthy: !v.guard.kinds.some((k) => /warn/.test(k.label) && k.events > 0), action: { label: 'Open Safety', to: '/guard' } }} />
            <StatTile label="Tool decisions" testid="ov-decisions" value={v.decisions.total} sub={v.decisions.outcomes.length ? v.decisions.outcomes.map((o) => `${o.count} ${o.label}`).join(' · ') : 'none recorded for these runs'}
              guide={{ answers: 'How did tool calls end in these runs?', watch: 'a rise in denied or failed', healthy: true, action: { label: 'Open Runs', to: '/runs' } }} />
            <StatTile label="Findings in packets" testid="ov-findings" value={v.findings.pii + v.findings.secrets} tone={v.findings.pii + v.findings.secrets ? 'text-amber-300' : 'text-white'}
              sub={v.findings.packets ? `${v.findings.pii} personal data · ${v.findings.secrets} secrets · ${v.findings.blocked} blocked, in ${v.findings.packets} packets` : 'no packets recorded with a run id'}
              guide={{ answers: 'What did the pattern rules find in these runs?', watch: 'any secret', healthy: !v.findings.secrets, action: { label: 'Open Security', to: '/guard/security' } }} />
          </div>
          <div className="text-[11px] font-mono text-gray-500">
            Deeper views of this scope:{' '}
            <Link to={scopeUrl('/cost/savings', scope)} className="text-cyan-300 hover:underline mr-3">Compression →</Link>
            <Link to={topologyUrl(scope)} className="text-cyan-300 hover:underline">Topology →</Link>
          </div>
          <RunsBehind rows={v.runs} total={v.total} testid="ov-runs-behind" answers="Which runs were expensive or noisy?"
            columns={[
              { label: 'Subagents', cell: (r) => r.subagents },
              { label: 'Cost (lifetime)', cell: (r) => fmtCost(r.cost, r.approx) },
              { label: 'LLM calls', cell: (r) => r.requests },
              { label: 'Misses', cell: (r) => <span className={r.misses ? 'text-amber-300' : ''}>{r.misses}</span> },
              { label: 'Warned / blocked', cell: (r) => `${r.warned} / ${r.blocked}` },
              { label: 'Guard', cell: (r) => r.guard },
              { label: 'Tokens saved', cell: (r) => fmtTokens(r.saved) },
            ]} />
          <ScopedPipelineGraph key={qs} kind={scope.kind === 'session' ? 'session' : scope.kind === 'run' ? 'run' : 'runs'} spec={{ base: '/api/scope/pipeline', params: Object.fromEntries(scopeParams(scope)) }} />
          <OverallParts page="overview" />
        </>
      ) : null}
    </PageFrame>
  )
}
