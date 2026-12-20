import { useMemo } from 'react'
import useLoad from '../../components/ds/useLoad'
import InfoTip from '../../components/ds/InfoTip'
import { NoData, NoCell, Section, DisabledAction, useIsAdmin, MANAGE_REASON } from '../../components/ds/Wf'
import { coverageModel, retentionRows, auditCsv } from '../../ds/complianceView'
import { decisionOf } from '../../ds/auditLog'
import { fetchJson } from '../../runsShared'
import { apiFetch } from '../../api'
import { Link } from 'react-router-dom'
import { readPendingApprovals, approvalsPanelModel } from '../../ds/approvalsView'
import LoadNotes from '../../components/ds/LoadNotes'
import { PurgeAction } from '../../components/ds/ContentActions'
import { trapRead } from '../../ds/loadNotes'

const Tile = ({ label, body, sub }) => (
  <div className="glass-card p-3 text-xs font-mono">
    <div className="text-[10px] uppercase tracking-wider text-gray-500">{label}</div>
    <div className="text-lg font-bold text-white mt-1">{body}</div>
    <div className="text-[10px] text-gray-500 mt-1">{sub}</div>
  </div>
)

// Coverage of namespaces: budget and grants from what the console can read; owner and tags are not recorded.
export function CoveragePanel() {
  const isAdmin = useIsAdmin()
  const [{ data }] = useLoad(async () => {
    const failed = []
    const tree = await fetchJson('/api/catalog/tree').catch(trapRead(failed, 'catalog tree'))
    const nodes = (tree && tree.nodes) || []
    const ns = nodes.filter(n => n.kind === 'namespace')
    const pairs = await Promise.all(ns.map(n => fetchJson(`/api/catalog/nodes/${encodeURIComponent(n.id)}`).then(d => [n.id, d && d.summary]).catch(e => { trapRead(failed, 'namespace summaries')(e); return [n.id, null] })))
    const grants = isAdmin ? await fetchJson('/api/admin/catalog/grants').then(d => d.grants || []).catch(trapRead(failed, 'grants')) : null
    return { nodes, sums: Object.fromEntries(pairs.filter(([, v]) => v)), grants, failed }
  }, [isAdmin])
  const m = useMemo(() => (data ? coverageModel({ nodes: data.nodes, summaries: data.sums, grants: data.grants }) : null), [data])
  return (
    <><LoadNotes notes={data && data.failed} />
    <Section title="Coverage" testid="compliance-coverage" hint={<>Gaps <InfoTip label="What coverage shows">Which namespaces lack a budget or grants</InfoTip></>}
      guide={{ answers: 'Which assets lack an owner, budget, grants or tags?', watch: 'coverage under 90%', healthy: !!m && !!m.budget && m.budget.n === m.budget.of, allowed: isAdmin, denyReason: MANAGE_REASON, action: { label: 'Assign a budget', to: '/admin/budgets' } }}>
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <Tile label="Namespaces with a budget" body={m && m.budget ? `${m.budget.n} of ${m.budget.of}` : 'No data'}
          sub={m && m.budget && m.budget.missing.length ? `Missing: ${m.budget.missing.slice(0, 4).join(', ')}` : m && m.budget ? 'All have one' : 'No namespaces read'} />
        <Tile label="Namespaces with grants" body={m && m.grants ? `${m.grants.n} of ${m.grants.of}` : 'No data'}
          sub={m && m.grants ? 'directly, on the catalog, or organization-wide' : 'Needs the admin role to read grants'} />
        <Tile label="Assets with an owner" body={<NoCell id="comp2.coverage" label="No data available" />} sub="owner is not recorded" />
        <Tile label="Assets with tags" body={<NoCell id="comp2.coverage" label="No data available" />} sub="tags are not recorded" />
      </div>
      <NoData id="comp2.coverage" compact />
    </Section>
    </>
  )
}

export function RetentionPanel({ storage, privacy }) {
  const rows = retentionRows(storage, privacy)
  return (
    <Section title="Retention and content privacy" testid="compliance-retention"
      guide={{ answers: 'How long is data kept and in what mode?', watch: 'retention longer than policy, or Standard mode on regulated data', action: { label: 'Open Content privacy', to: '/settings/privacy' } }}>
      {rows.map(r => (
        <div key={r.k} className="flex justify-between gap-3 border-t border-white/5 py-1 text-xs font-mono text-gray-300">
          <span className="text-gray-400">{r.k}</span><span>{r.v}{r.tag ? <span className="ml-2 text-gray-500">{r.tag}</span> : null}</span>
        </div>))}
      <div className="flex justify-between gap-3 border-t border-white/5 py-1 text-xs font-mono text-gray-300">
        <span className="text-gray-400">Retention period</span><NoCell id="comp2.retention" label="No data available: no retention setting" />
      </div>
      <NoData id="comp2.retention" compact />
      <PurgeAction />
    </Section>
  )
}

export function ApprovalsPanel() {
  // Same endpoint as the Approvals page; deciding stays there (this panel counts and links, it does not duplicate the decision UI).
  const [load] = useLoad(() => readPendingApprovals(apiFetch), [])
  const m = approvalsPanelModel(load)
  return (
    <Section title="Approvals pending" testid="compliance-approvals"
      guide={{ answers: 'What is waiting for a decision?', watch: 'requests older than 3 days', action: { label: m.link.label, to: m.link.to } }}>
      {m.state === 'ok' ? (
        <div className="grid grid-cols-2 gap-3" data-testid="compliance-approvals-counts">
          <Tile label="Pending for you" body={m.count} sub="open requests you may approve" />
          <Tile label="Oldest" body={m.oldest || '-'} sub={m.stale ? 'older than 3 days' : 'within 3 days'} />
        </div>)
        : <p className={`text-xs font-mono ${m.state === 'error' ? 'text-red-300' : 'text-gray-400'}`} data-testid={`compliance-approvals-${m.state}`}>{m.text}</p>}
      {m.state === 'no-backend' ? <NoData id="approvals.backend" /> : null}
      <div className="flex gap-2 flex-wrap"><Link to={m.link.to} className="text-xs font-mono text-cyan-300 hover:underline" data-testid="compliance-approvals-open">{m.link.label} →</Link></div>
    </Section>
  )
}

export function EvidencePack({ auditRows, auditError }) {
  const isAdmin = useIsAdmin()
  const can = !auditError && Array.isArray(auditRows) && auditRows.length > 0
  const download = () => {
    const blob = new Blob([auditCsv(auditRows, decisionOf)], { type: 'text/csv' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url; a.download = `audit-trail-${new Date().toISOString().slice(0, 10)}.csv`; a.click()
    URL.revokeObjectURL(url)
  }
  return (
    <Section title="Evidence pack" testid="compliance-evidence"
      guide={{ answers: 'Can we prove our controls to an auditor?', watch: 'a pack older than 30 days', allowed: isAdmin, denyReason: MANAGE_REASON, action: { label: 'Export the audit trail (CSV)', to: '#audit-search' } }}>
      <div className="text-xs text-gray-400 font-mono">What a pack holds <InfoTip label="What a full evidence pack includes">A full pack would include the audit trail for the period, policy coverage, grants, retention settings, approvals and the packet table. Metadata only; no prompt content.</InfoTip></div>
      <div className="flex gap-3 items-center flex-wrap">
        <button type="button" disabled={!can || !isAdmin} onClick={download} title={!isAdmin ? MANAGE_REASON : can ? '' : 'No audit rows to export'}
          className="px-3 py-1.5 rounded border border-cyan-500/30 text-cyan-200 text-xs font-mono disabled:opacity-50 disabled:cursor-not-allowed">Export the audit trail (CSV)</button>
        <DisabledAction label="Export evidence (PDF and CSV)" reason="The joined evidence pack is not available" planned />
      </div>
      <NoData id="comp2.evidence" compact />
    </Section>
  )
}
