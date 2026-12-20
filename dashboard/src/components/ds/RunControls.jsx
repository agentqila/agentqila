import React, { useEffect, useState } from 'react'
import InfoTip from './InfoTip'
import { useStore } from '../../store'
import { apiFetch } from '../../api'
import { fetchJson, fmtWhen } from '../../runsShared'
import EntityLink from './EntityLink'
import ConfirmDialog from './ConfirmDialog'
import { controlsUrl, historyUrl, verdictText, outcomeText, validateMark, markFormState, postErrorText, mayUse, NEEDS_CONFIG, RATE_TEXT } from '../../ds/interventions'

const linkKind = (c) => (c.action === 'review_held' ? 'held' : 'budget')
// The held id travels in the link's query (/debug?held=<id>); the ops read does not report holds yet, so today only
// Change budget or policy appears (README: docs/handoff/ops-o0).
const linkId = (c) => (c.action === 'review_held' ? new URLSearchParams(String(c.href || '').split('?')[1] || '').get('held') || '' : 'workspace')

/* The actions a run offers (GET /api/runs/{id}/controls, decided by the Rust core): posts as buttons (disabled with
   the reason when the privilege is missing or the rate limit applies), links as EntityLinks. Nothing destructive. */
export function RunControlsView({ ctrl, role, permissions, onAct }) {
  const list = ctrl && Array.isArray(ctrl.controls) ? ctrl.controls : []
  if (!list.length) return <div className="text-xs font-mono text-gray-400" data-testid="run-controls">No action is offered for this run in its current state.</div>
  return (
    <div className="flex flex-wrap items-center gap-2 text-xs font-mono" data-testid="run-controls">
      {list.map((c) => {
        if (c.kind === 'link') return <EntityLink key={c.action} kind={linkKind(c)} id={linkId(c)} label={c.label} />
        const allowed = mayUse(c, role, permissions)
        const why = !allowed ? NEEDS_CONFIG : c.rate_limited ? RATE_TEXT : ''
        return (
          <span key={c.action} className="inline-flex flex-wrap items-baseline gap-1">
            <button type="button" disabled={!!why} aria-disabled={why ? 'true' : undefined} title={why || undefined}
              onClick={() => onAct(c)}
              className={`px-2 py-1 rounded border ${why ? 'border-white/10 text-gray-500 cursor-not-allowed' : 'border-cyan-400/40 text-cyan-200 hover:bg-white/5'}`}>
              {c.label}
            </button>
            {why ? <span className="text-gray-400">{why}</span> : null}
          </span>
        )
      })}
    </div>
  )
}

/* The run's interventions (GET /api/runs/{id}/interventions): who, when, outcome, verdict; the reason as the API
   returns it (only with the content permission; otherwise its length). */
export function InterventionHistory({ d }) {
  const rows = d && Array.isArray(d.interventions) ? d.interventions : []
  if (!rows.length) return <div className="text-xs font-mono text-gray-400" data-testid="intervention-history">No intervention on this run yet.</div>
  return (
    <ul className="space-y-1 text-xs font-mono" data-testid="intervention-history">
      {rows.map((x) => (
        <li key={x.id} className="flex flex-wrap items-baseline gap-2 text-gray-300">
          <span>{x.action === 'notify_owner' ? 'Notified owners' : 'Marked as expected'}</span>
          <span className="text-gray-400">by {x.actor || 'unknown'}{x.at ? ` · ${fmtWhen(new Date(x.at).toISOString())}` : ''}</span>
          {x.action === 'notify_owner' ? <span>{outcomeText(x.outcome)}</span> : null}
          <span>{verdictText(x.verdict, x.window_s)}</span>
          {x.action === 'mark_expected' ? <span className={x.expired ? 'text-amber-200' : 'text-gray-400'}>{x.expired ? 'Expired' : 'Active'}</span> : null}
          {x.reason === 'recorded' ? <span className="text-gray-400">reason recorded ({x.reason_chars} characters)</span>
            : x.reason ? <span className="text-gray-400">reason: {x.reason}</span> : null}
        </li>
      ))}
    </ul>
  )
}

/* The mark-as-expected fields with their live check (a status line the inputs point at). */
export function MarkForm({ reason, days, setReason, setDays }) {
  const f = markFormState(reason, days)
  return (
    <div className="space-y-2 text-xs">
      <p>Records that this quiet run is expected. <InfoTip label="About marking a run expected">The run keeps showing its real state; the mark expires.</InfoTip></p>
      <label className="block">Reason (1-200 characters)
        <input value={reason} onChange={(e) => setReason(e.target.value)} maxLength={200} aria-label="Reason"
          aria-describedby="mark-reason-status" aria-invalid={f.valid ? undefined : 'true'}
          className="mt-1 w-full px-2 py-1 bg-white/5 border border-white/10 rounded text-gray-200" />
      </label>
      <label className="block">Expires after (days, 1-30)
        <input type="number" min={1} max={30} value={days} onChange={(e) => setDays(e.target.value)} aria-label="Expiry in days"
          aria-describedby="mark-reason-status" className="mt-1 w-24 px-2 py-1 bg-white/5 border border-white/10 rounded text-gray-200" />
      </label>
      <div id="mark-reason-status" role="status" aria-live="polite" className="text-gray-400">
        {f.counter}{f.message ? ` · ${f.message}` : ''}
      </div>
    </div>
  )
}

async function post(runId, body) {
  const r = await apiFetch(historyUrl(runId), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  let b = null
  try { b = await r.json() } catch { b = null }
  if (!r.ok) throw new Error(postErrorText(r.status, b))
  return b
}

/* One run's controls and history, loaded when shown; each action behind a confirmation. */
export default function RunControls({ runId }) {
  const role = useStore((s) => s.user && s.user.role)
  const permissions = useStore((s) => s.permissions)
  const [ctrl, setCtrl] = useState(null)
  const [hist, setHist] = useState(null)
  const [failed, setFailed] = useState(false)
  const [dialog, setDialog] = useState(null)
  const [reason, setReason] = useState('')
  const [days, setDays] = useState(7)
  const [done, setDone] = useState('')
  const [tick, setTick] = useState(0)
  useEffect(() => {
    let dead = false
    Promise.all([fetchJson(controlsUrl(runId)), fetchJson(historyUrl(runId))])
      .then(([c, h]) => { if (!dead) { setCtrl(c); setHist(h); setFailed(false) } })
      .catch(() => { if (!dead) setFailed(true) })
    return () => { dead = true }
  }, [runId, tick])
  if (failed && !ctrl) return <div className="text-xs font-mono text-gray-400" role="status">Actions could not be read for this run.</div>
  if (!ctrl) return <div className="text-xs font-mono text-gray-400" role="status">Loading actions…</div>
  const close = (out) => {
    setDialog(null)
    setReason('')
    setDays(7)
    if (out) { setDone(out.message || 'Recorded.'); setTick((n) => n + 1) }
  }
  const form = markFormState(reason, days)
  const confirmMark = async () => {
    const e = validateMark(reason, days)
    if (e.reason || e.days) throw new Error(e.reason || e.days)
    return post(runId, { action: 'mark_expected', reason: reason.trim(), expires_days: Number(days) })
  }
  return (
    <div className="space-y-2 pl-4 border-l border-white/10" data-testid="run-controls-panel">
      <RunControlsView ctrl={ctrl} role={role} permissions={permissions} onAct={(c) => { setDone(''); setDialog(c.action) }} />
      {done ? <div className="text-xs font-mono text-gray-300" role="status">{done}</div> : null}
      <InterventionHistory d={hist} />
      {dialog === 'notify_owner' ? (
        <ConfirmDialog title="Notify workspace owners" confirmLabel="Send notification" onClose={close}
          onConfirm={() => post(runId, { action: 'notify_owner' })}
          body="This sends one message OUTSIDE the system, to the workspace's configured channel: the run id prefix, its state and how long. No names, prompts or reasons are sent. It is recorded in the audit log with your name; one notification per run every 10 min." />
      ) : null}
      {dialog === 'mark_expected' ? (
        <ConfirmDialog title="Mark as expected" confirmLabel="Record" onClose={close} onConfirm={confirmMark}
          confirmDisabled={!form.valid}
          body={<MarkForm reason={reason} days={days} setReason={setReason} setDays={setDays} />} />
      ) : null}
    </div>
  )
}
