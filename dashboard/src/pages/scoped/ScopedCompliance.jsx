import React, { useMemo } from 'react'
import useLoad from '../../components/ds/useLoad'
import StatTile from '../../components/ds/StatTile'
import PageFrame from '../../components/ds/PageFrame'
import InfoTip from '../../components/ds/InfoTip'
import ScopeBar from '../../components/ds/ScopeBar'
import LoadingSkeleton from '../../components/LoadingSkeleton'
import { RunsBehind, OverallParts, ScopeWhat } from '../../components/ds/ScopePage'
import { scopeParams, sessionScope } from '../../ds/scope'
import { shortId } from '../../ds/scopeSearch'
import { complianceView, missText, PAGE_SCOPE_VIEW } from '../../ds/scopePages'
import { fetchJson } from '../../runsShared'
import { Link } from 'react-router-dom'

/* Compliance for one run, a few runs or one session: the stored rows of the runs' packets (how each is protected, whether
   the original can come back), the restores and refused restores recorded for those packets, and what the pattern rules
   found in them. Stored rows reach a run through the telemetry row of the same packet; the audit trail, retention,
   coverage, approvals and the evidence pack are organization-wide and stay on the overall page. */
export default function ScopedCompliance({ scope, setScope }) {
  const qs = scopeParams(scope).toString()
  const [sc] = useLoad(() => fetchJson(`/api/compliance-scope?${qs}`), [qs])
  const d = sc.data
  const v = useMemo(() => complianceView(d), [d])
  const sessionName = scope.kind === 'session' ? shortId(scope.sessionId) : undefined
  const th = 'text-left font-normal py-1 pr-3'
  const td = 'py-1 pr-3'
  const fam = { runCount: v.runCount, family: d ? Number(d.family_count) || 0 : 0 }
  return (
    <PageFrame heading={<h1 className="text-lg font-bold text-white">Compliance</h1>} testid="compliance-scoped"
      about={<>Stored and restored <InfoTip label="What this view shows">What was stored, how it is protected and what was restored for {scope.kind === 'session' ? 'one Session ID' : scope.kind === 'run' ? 'one run' : 'a few runs'}.</InfoTip></>}>
      <ScopeBar scope={scope} setScope={setScope} view={PAGE_SCOPE_VIEW} sessionName={sessionName} />
      {sc.error ? <div className="text-xs text-red-400 font-mono" data-testid="scope-error">{missText(scope.kind, sc.error, 'compliance')}</div> : null}
      {sc.loading && !d && !sc.error ? <LoadingSkeleton rows={4} /> : null}
      {d ? (
        <>
          <ScopeWhat scope={scope} v={fam} sessions={[]} sessionLink={(id) => `?${scopeParams(sessionScope(id))}`} />
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
            <StatTile label="Stored rows" testid="cmp-stored" value={v.stored} sub={`${v.protection.redacted} redacted · ${v.protection.tokenized} tokenized · ${v.protection.legacy} legacy`}
              guide={{ answers: 'How much content of these runs is stored, and how?', watch: 'legacy rows', healthy: !v.protection.legacy, action: { label: 'Open Runs', to: '/runs' } }} />
            <StatTile label="Restorable" testid="cmp-restorable" value={`${v.restorable} of ${v.stored}`} tone={v.stored && v.restorable === v.stored ? 'text-green-400' : 'text-white'}
              sub={v.vaultKey ? 'through the vault' : 'CC_ENCRYPTION_KEY is not set on the dashboard: restore is refused'}
              guide={{ answers: 'Can the originals of these runs come back?', watch: 'rows that cannot be restored', healthy: v.restorable === v.stored, action: { label: 'Open Settings', to: '/settings' } }} />
            <StatTile label="Restores" testid="cmp-restores" value={v.restores} sub={`${v.refused} refused · audit rows about these runs' stored packets`}
              guide={{ answers: 'Was any original restored for these runs?', watch: 'unexpected restores', healthy: true, action: { label: 'Open Compliance', to: '/settings/audit/compliance' } }} />
            <StatTile label="Findings" testid="cmp-findings" value={v.findings.pii + v.findings.secrets} tone={v.findings.pii + v.findings.secrets ? 'text-amber-300' : 'text-white'}
              sub={v.findings.packets ? `${v.findings.pii} personal data · ${v.findings.secrets} secrets · ${v.findings.blocked} blocked, in ${v.findings.packets} packets` : 'no packets recorded with a run id'}
              guide={{ answers: 'What did the pattern rules find in these runs?', watch: 'any secret', healthy: !v.findings.secrets, action: { label: 'Open Security', to: '/guard/security' } }} />
          </div>
          <div className="bg-cc-surface rounded-xl border border-cc-border overflow-hidden" data-testid="cmp-proofs">
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead><tr className="border-b border-cc-border text-gray-500 text-xs">
                  <th className="text-left px-4 py-3 font-medium">Packet ID</th><th className="text-left px-4 py-3 font-medium">Run</th><th className="text-left px-4 py-3 font-medium">Source</th>
                  <th className="text-right px-4 py-3 font-medium">Original tokens</th><th className="text-right px-4 py-3 font-medium">Compressed tokens</th>
                  <th className="text-left px-4 py-3 font-medium">Protection</th><th className="text-center px-4 py-3 font-medium">Restorable</th><th className="text-left px-4 py-3 font-medium">Timestamp</th>
                </tr></thead>
                <tbody>
                  {!v.proofs.length ? <tr><td colSpan={8} className="px-4 py-8 text-center text-gray-600">No stored content for these runs (content storage may be off, or the packets carry no run id).</td></tr> : v.proofs.map((p) => (
                    <tr key={p.packet_id} className="border-b border-cc-border last:border-0 hover:bg-white/[0.02]">
                      <td className="px-4 py-3 text-gray-400 font-mono text-xs" title={p.packet_id}>{p.packet_id.slice(0, 8)}...</td>
                      <td className="px-4 py-3 text-xs font-mono"><Link to={`/runs/${p.run_id}`} className="text-cyan-300 hover:underline">{shortId(p.run_id)}</Link></td>
                      <td className="px-4 py-3 text-gray-300 text-xs">{p.source}</td>
                      <td className="px-4 py-3 text-right text-gray-400">{p.original_tokens.toLocaleString()}</td><td className="px-4 py-3 text-right text-gray-400">{p.compressed_tokens.toLocaleString()}</td>
                      <td className="px-4 py-3 text-xs text-gray-400">{p.protection}</td>
                      <td className="px-4 py-3 text-center" title={p.restore_note}>{p.restorable ? <span className="text-green-400 text-sm">{'✓'}</span> : <span className="text-red-400 text-sm">{'✗'}</span>}</td>
                      <td className="px-4 py-3 text-xs text-gray-500">{p.timestamp ? new Date(p.timestamp).toLocaleString() : ''}</td>
                    </tr>))}
                </tbody>
              </table>
            </div>
            <div className="px-4 py-2 text-[11px] font-mono text-gray-500" data-testid="cmp-proofs-note">
              {v.proofs.length < v.stored ? `Showing the newest ${v.proofs.length} of ${v.stored} stored rows of these runs.` : `All ${v.stored} stored row${v.stored === 1 ? '' : 's'} of these runs.`}
            </div>
          </div>
          <RunsBehind rows={v.runs} total={v.total} order="the most stored rows first" testid="cmp-runs-behind" answers="Which runs hold the stored content and the findings?"
            columns={[
              { label: 'Stored', cell: (r) => r.stored },
              { label: 'Restorable', cell: (r) => r.restorable },
              { label: 'Restores / refused', cell: (r) => `${r.restores} / ${r.refused}` },
              { label: 'PII / secrets', cell: (r) => `${r.pii} / ${r.secrets}` },
              { label: 'Blocked packets', cell: (r) => r.blocked },
            ]} />
          <OverallParts page="compliance" />
        </>
      ) : null}
    </PageFrame>
  )
}
