import React, { useState } from 'react'
import { Link } from 'react-router-dom'
import { findingsStripModel } from '../../ds/pageStory'
import { stateItems, withState, STRIP_ACTIONS } from '../../ds/findingsStripState'
import { useStore } from '../../store'
import EntityLink from './EntityLink'
import useFindingState from './useFindingState'
import { useWsTo } from './useHubBase'

const SEV = { high: 'text-red-300', medium: 'text-amber-300', low: 'text-gray-400' }

/* Is anything wrong in this page's domain: the top open findings (default 3), each with its evidence as entity links, its
   action, and its workflow state from the server (findings-state: acknowledged / snoozed / fixed / dismissed, via
   useFindingState). Handled findings leave the strip and are counted. Props: domain, findings ([{key, severity, title,
   occurrences, evidence: [{kind, id}], action: {label, to}}]), coverage ({state: ok|insufficient_data|off, reason,
   detectors}), loading, limit, fetcher (for useFindingState), stateView (a state the caller already holds; skips the
   read's result). The findings list comes from the caller (detectors/API: plan slice S3 backend, other track); an empty
   strip always says why. Acknowledge and Snooze need write; fix, dismiss and assign stay on the full list. */
export default function FindingsStrip({ domain = '', findings = null, coverage = null, loading = false, limit = 3, fetcher, stateView }) {
  const ws = useWsTo()
  const role = useStore((s) => s.user && s.user.role)
  const canWrite = role !== 'viewer'
  const live = useFindingState(stateItems(findings), fetcher)
  const view = stateView || live
  const [pending, setPending] = useState(() => new Set())
  const st = withState(findings, view, Date.now(), pending)
  const m = findingsStripModel({ findings: findings ? st.findings : null, coverage, loading, limit })
  const [err, setErr] = useState('')
  const act = async (f, a) => {
    if (!live.act || pending.has(f.key)) return
    setPending((p) => new Set(p).add(f.key))
    try {
      const r = await live.act(f.key, a.action, a.opts(Date.now()))
      setErr(r && !r.ok && !r.local ? `Could not ${a.label.toLowerCase()}: ${r.error}` : '')
    } finally {
      setPending((p) => { const n = new Set(p); n.delete(f.key); return n })
    }
  }
  return (
    <section className="rounded border border-white/10 px-3 py-2 space-y-1" data-testid="findings-strip" data-domain={domain} data-state={m.state} data-source={view.source} aria-label="Findings">
      {m.items.map((f) => (
        <div key={f.key} className="flex flex-wrap items-baseline gap-x-3 text-xs" data-testid="finding">
          <span className={`font-mono uppercase cc-text-label ${SEV[f.severity] || SEV.low}`}>{f.severity || 'low'}</span>
          <span className="text-gray-200">{f.title}</span>
          {(f.evidence || []).slice(0, 4).map((x, i) => <EntityLink key={i} kind={x.kind} id={x.id} ws={x.ws} className="cc-text-meta" />)}
          {f.action && f.action.label && f.action.to ? <Link to={ws(f.action.to)} className="font-mono text-cyan-300 hover:underline">{f.action.label} →</Link> : null}
          {f.annotation ? <span className="cc-text-meta font-mono text-gray-500" data-testid="finding-state">{f.annotation}</span> : null}
          {st.actions && f.stateful ? STRIP_ACTIONS.map((a) => (
            <button key={a.action} type="button" data-testid={`finding-action-${a.action}`} disabled={!canWrite || f.pending} aria-disabled={!canWrite || f.pending} aria-busy={f.pending || undefined}
              title={canWrite ? undefined : 'Needs write privilege'} onClick={() => act(f, a)}
              className={`cc-text-meta font-mono ${canWrite ? 'text-cyan-300 hover:underline' : 'text-gray-600 cursor-not-allowed'}`}>{a.label}</button>
          )) : null}
          {st.actions && f.stateful && !canWrite ? <span className="cc-text-meta font-mono text-gray-500">Needs write privilege</span> : null}
        </div>
      ))}
      {m.more ? <div className="cc-text-meta font-mono text-gray-500">{m.more} more</div> : null}
      {st.handled ? <div className="cc-text-meta font-mono text-gray-500" data-testid="findings-handled">{`${st.handled} handled (acknowledged, snoozed, fixed or dismissed)`}</div> : null}
      {m.coverage ? <div className="cc-text-meta font-mono text-gray-500" data-testid="findings-coverage">{m.coverage}</div> : null}
      {st.note ? <div className="cc-text-meta font-mono text-gray-500" data-testid="findings-state-note">{st.note}</div> : null}
      {err ? <div className="cc-text-meta font-mono text-red-400" role="status">{err}</div> : null}
    </section>
  )
}
