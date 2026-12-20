import React, { useMemo } from 'react'
import { Link } from 'react-router-dom'
import useLoad from '../../components/ds/useLoad'
import StatTile from '../../components/ds/StatTile'
import PageFrame from '../../components/ds/PageFrame'
import ScopeBar from '../../components/ds/ScopeBar'
import { RunsBehind, OverallParts, ScopeWhat } from '../../components/ds/ScopePage'
import { scopeParams, scopeUrl, sessionScope } from '../../ds/scope'
import { shortId } from '../../ds/scopeSearch'
import { summaryView, missText, PAGE_SCOPE_VIEW } from '../../ds/scopePages'
import { stageRows, agentRows } from '../../ds/compressionView'
import { fetchJson, fmtUsd, fmtCost, fmtTokens } from '../../runsShared'
import { fmtMoney } from '../../ds/series'

/* FinSecOps for one run, a few runs or one session: the financial, security and operations pillars, each figure
   summed by the server from rows with a run id (GET /api/scope/summary; compression through the same per-run rows as
   the Compression page). The composite health score and the overall breakdowns are not computed for a scope. */
export default function ScopedFinSecOps({ scope, setScope }) {
  const qs = scopeParams(scope).toString()
  const [sc] = useLoad(() => fetchJson(`/api/scope/summary?${qs}`), [qs])
  const d = sc.data
  const v = useMemo(() => summaryView(d), [d])
  const stages = useMemo(() => stageRows(d && d.graph && d.graph.nodes).filter((r) => r.acted || r.ran), [d])
  const agents = useMemo(() => agentRows(d && d.by_agent), [d])
  const sessionName = scope.kind === 'session' ? shortId(scope.sessionId) : undefined
  const th = 'text-left font-normal py-1 pr-3'
  const td = 'py-1 pr-3'
  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">FinSecOps</h1>} testid="finsecops-scoped">
      <ScopeBar scope={scope} setScope={setScope} view={PAGE_SCOPE_VIEW} sessionName={sessionName} />
      {sc.error ? <div className="text-xs text-red-400 font-mono" data-testid="scope-error">{missText(scope.kind, sc.error, 'FinSecOps')}</div> : null}
      {sc.loading && !d && !sc.error ? <div className="text-xs text-cyan-400 font-mono animate-pulse">Loading FinSecOps…</div> : null}
      {d ? (
        <>
          <ScopeWhat scope={scope} v={v} sessions={v.sessions} sessionLink={(id) => `?${scopeParams(sessionScope(id))}`} />
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
            <section className="space-y-3" aria-label="Financial" data-testid="fso-fin">
              <div className="text-xs font-bold text-green-400 uppercase tracking-widest">Financial</div>
              <StatTile label="LLM cost · lifetime" testid="fso-cost" value={fmtCost(v.spend.cost, v.spend.approx)}
                sub={`${v.spend.requests.toLocaleString('en-US')} calls · ${fmtUsd(v.spend.saved)} saved by caching${v.spend.approx ? ' · ≈ includes calls before 2026-10-11' : ''}`}
                guide={{ answers: 'What did these runs cost?', watch: 'one run far above the others', action: { label: 'Open costliest runs', to: '/runs?sort=cost' } }} />
              <StatTile label="AQ compression" testid="fso-comp" value={`${v.compression.pct.toFixed(1)}%`} tone={v.compression.tokens ? 'text-green-400' : 'text-white'}
                sub={`${fmtTokens(v.compression.tokens)} tokens removed · est. ${fmtMoney(v.compression.usd)} saved${v.compression.added ? ` · +${fmtTokens(v.compression.added)} grew` : ''}`}
                guide={{ answers: 'How much smaller did AgentQila make the input?', watch: 'a falling share', healthy: true, action: { label: 'Open Compression', to: scopeUrl('/cost/savings', scope) } }} />
            </section>
            <section className="space-y-3" aria-label="Security" data-testid="fso-sec">
              <div className="text-xs font-bold text-red-400 uppercase tracking-widest">Security</div>
              <StatTile label="PII found" testid="fso-pii" value={v.findings.pii} tone={v.findings.pii ? 'text-red-300' : 'text-green-400'}
                sub={v.findings.packets ? `${v.findings.secrets} secrets · ${v.findings.blocked} packets blocked, of ${v.findings.packets} packets` : 'no packets recorded with a run id'}
                guide={{ answers: 'Did personal data pass through these runs?', watch: 'any detection', healthy: !v.findings.pii, action: { label: 'Open Security', to: '/guard/security' } }} />
              <StatTile label="Guardrails" testid="fso-guard" value={v.safety.warned + v.safety.blocked} tone={v.safety.blocked ? 'text-red-300' : 'text-white'}
                sub={`${v.safety.warned} warned · ${v.safety.blocked} blocked · ${v.safety.errors} errors · ${v.guard.total} guard events`}
                guide={{ answers: 'Did the guard warn or block anything in these runs?', watch: 'any block', healthy: !v.safety.blocked, action: { label: 'Open Safety', to: '/guard' } }} />
            </section>
            <section className="space-y-3" aria-label="Operations" data-testid="fso-ops">
              <div className="text-xs font-bold text-cyan-400 uppercase tracking-widest">Operations</div>
              <StatTile label="Agent runs" testid="fso-runs" value={v.runCount} sub={`${Math.max(v.family - v.runCount, 0)} subagent runs · ${v.decisions.total} tool decisions`}
                guide={{ answers: 'How many runs are in this scope?', watch: 'an unexpected count', action: { label: 'Open Runs', to: '/runs' } }} />
              <StatTile label="Avg quality" testid="fso-quality" value={v.findings.quality === null ? 'needs data' : v.findings.quality.toFixed(3)} tone="text-purple-400"
                sub={v.findings.quality === null ? 'no scored packets with a run id' : `mean of ${v.findings.packets} packet scores`}
                guide={{ answers: 'Did compression keep the meaning?', watch: 'a falling score', healthy: true, action: { label: 'Open Quality', to: '/quality' } }} />
            </section>
          </div>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <div className="glass-card p-4 space-y-2" data-testid="fso-stages">
              <h3 className="text-sm font-bold text-white">What saved the tokens</h3>
              {!stages.length ? <div className="text-xs text-gray-500 font-mono">needs data: no pipeline steps recorded for these runs</div> : (
                <table className="w-full text-xs font-mono"><thead className="text-gray-500"><tr><th className={th}>Stage</th><th className={th}>Ran</th><th className={th}>Acted</th><th className={th}>Tokens saved</th><th className={th}>Share</th></tr></thead>
                  <tbody>{stages.map((r) => (<tr key={r.id} className="border-t border-white/5 text-gray-300"><td className={td}>{r.label}</td><td className={td}>{r.ran}</td><td className={td}>{r.acted}</td><td className={td}>{fmtTokens(r.tokens)}</td><td className={td}>{r.share}%</td></tr>))}</tbody></table>
              )}
              {agents.length ? <div className="text-[11px] font-mono text-gray-400">By agent: {agents.map((a) => `${a.agent} ${fmtTokens(a.tokens)}`).join(' · ')}</div> : null}
            </div>
            <div className="glass-card p-4 space-y-2" data-testid="fso-incidents">
              <h3 className="text-sm font-bold text-red-400 uppercase tracking-widest">Security incidents</h3>
              {!v.safety.blocked && !v.findings.pii && !v.findings.secrets && !v.guard.total ? (
                <div className="text-xs text-gray-400 font-mono">No incidents recorded for these runs.</div>
              ) : (
                <ul className="text-xs font-mono text-gray-300 space-y-1">
                  {v.safety.blocked ? <li>{v.safety.blocked} request(s) blocked by the guard</li> : null}
                  {v.findings.pii ? <li>{v.findings.pii} personal-data entities detected in {v.findings.packets} packets</li> : null}
                  {v.findings.secrets ? <li>{v.findings.secrets} secrets detected</li> : null}
                  {v.guard.kinds.map((k) => <li key={k.label}>{k.events} guard event(s): {k.label}{k.usd > 0 ? <span className="text-gray-500" title="Never spend: no total is made across kinds"> · {k.usdLabel} ${k.usd.toFixed(2)}, not spend</span> : null}</li>)}
                </ul>
              )}
              <div className="text-[11px] text-gray-500 font-mono">Open a run below to see where each one happened. <Link to="/guard" className="text-cyan-300 hover:underline">Guard →</Link></div>
            </div>
          </div>
          <RunsBehind rows={v.runs} total={v.total} testid="fso-runs-behind" answers="Which runs account for the cost, the findings and the incidents?"
            columns={[
              { label: 'Cost (lifetime)', cell: (r) => fmtCost(r.cost, r.approx) },
              { label: 'Tokens saved', cell: (r) => fmtTokens(r.saved) },
              { label: 'PII / secrets', cell: (r) => `${r.pii} / ${r.secrets}` },
              { label: 'Warned / blocked', cell: (r) => `${r.warned} / ${r.blocked}` },
              { label: 'Guard events', cell: (r) => r.guard },
            ]} />
          <OverallParts page="finsecops" />
        </>
      ) : null}
    </PageFrame>
  )
}
