import React, { useState } from 'react'
import ConfirmDialog from './ConfirmDialog'
import { fmtWhen } from '../../ds/applicationsView'
import { pendingAgentProposals, STAGE_LABEL, APPROVE_AGENT_EXPLAIN, DISMISS_AGENT_EXPLAIN } from '../../ds/agentProposals'

// Pending agents: agent IDs a process reported that its application does not list yet. Shown only when something is pending.
// Admins approve or dismiss; nobody else sees buttons.
export default function AgentProposalsBanner({ proposals, canAct, busy, onApprove, onDismiss }) {
  const pending = pendingAgentProposals(proposals)
  const [confirm, setConfirm] = useState(null)
  if (!pending.length) return null
  const idOf = p => `${p.application_id}/${p.agent}`
  return <section className="rounded border border-amber-400/40 bg-amber-400/5 p-3 space-y-2" data-testid="agent-proposals" aria-label="Pending agents">
    <h3 className="text-sm font-bold text-amber-200">Pending agents ({pending.length})</h3>
    <p className="text-xs text-gray-300">These agents started and asked to connect, but their ID is not on the application. Stage: {STAGE_LABEL}. Nothing connects until a workspace administrator approves it. {APPROVE_AGENT_EXPLAIN}</p>
    <ul className="space-y-1">{pending.map(p => <li key={idOf(p)} className="flex flex-wrap items-center gap-2 text-sm" data-testid={`agent-proposal-${p.agent}`}>
      <span className="font-mono text-gray-100">{p.agent}</span>
      <span className="text-xs text-gray-400">{p.application_name ? `${p.application_name} · ` : ''}{p.framework ? `framework ${p.framework}` : 'framework unknown'}{p.sdk_version ? ` (SDK ${p.sdk_version})` : ''} · seen {p.seen_count} {p.seen_count === 1 ? 'time' : 'times'} · last {fmtWhen(p.last_seen)}</span>
      {canAct ? <>
        <button type="button" className="rounded border border-cyan-400/40 px-2 py-0.5 text-xs text-cyan-300 disabled:opacity-40" disabled={busy} onClick={() => setConfirm({ kind: 'approve', p })}>Approve</button>
        <button type="button" className="rounded border border-white/30 px-2 py-0.5 text-xs text-gray-200 disabled:opacity-40" disabled={busy} onClick={() => setConfirm({ kind: 'dismiss', p })}>Dismiss</button></> : null}
    </li>)}</ul>
    {canAct ? null : <p className="text-xs text-gray-400">A workspace administrator approves or dismisses pending agents.</p>}
    {confirm ? <ConfirmDialog title={`${confirm.kind === 'approve' ? 'Approve' : 'Dismiss'} ${confirm.p.agent}?`}
      body={confirm.kind === 'approve' ? APPROVE_AGENT_EXPLAIN : DISMISS_AGENT_EXPLAIN} confirmLabel={confirm.kind === 'approve' ? 'Approve' : 'Dismiss'}
      onConfirm={() => (confirm.kind === 'approve' ? onApprove : onDismiss)(confirm.p)} onClose={() => setConfirm(null)} /> : null}
  </section>
}
