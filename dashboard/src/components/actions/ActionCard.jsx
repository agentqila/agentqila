import React, { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { postJson, errText } from '../../runsShared'
import {
  severityLabel, severityClass, SEVERITY_GLYPH, kindLabel, impactLine, affectsLabel, checkLine,
  phaseLabel, confidenceTitle, stepsOf, resultRow, buttonsFor, stateBody, stateUrl, arr, DISMISS_REASONS, previewable, applyBlock,
  rankLabel, pilotLine, factsOf,
} from '../../ds/actionCard'
import PreviewPanel from './PreviewPanel'

/* One action (decision record 2026-11-29-action-center): severity + kind + title + impact, the evidence ("Why") with a link
   each, the owner and where it was detected, the leaves that share the cause, ONE primary button, snooze / dismiss (a
   reason from a fixed list) / escalate, and what will be checked afterwards. The server decides all of it; this renders
   it and sends the button as a state change. */

const PILL = 'inline-flex items-center gap-1 px-1.5 py-0.5 rounded border cc-text-label font-mono'
const BTN = 'inline-flex items-center justify-center min-h-[32px] px-3 rounded border cc-text-meta font-mono'

export default function ActionCard({ action: a, days = {}, runId = '', compact = false, onChanged }) {
  const [busy, setBusy] = useState('')
  const [err, setErr] = useState('')
  const [asking, setAsking] = useState(false)
  const [reason, setReason] = useState('')
  const [previewing, setPreviewing] = useState(false)
  const [preview, setPreview] = useState(null)
  const nav = useNavigate()
  const why = arr(a.why)
  const instances = arr(a.instances)
  const buttons = buttonsFor(a, days.snooze)
  const check = checkLine(a, days.verify)
  const canPreview = previewable(a) && a.phase === 'open'
  const steps = stepsOf(a, days.verify)
  const result = resultRow(a)
  const facts = factsOf(a, compact)
  const blocked = canPreview ? applyBlock(a, preview) : ''

  const send = async (id, extra) => {
    setBusy(id)
    setErr('')
    try {
      await postJson(stateUrl(a.id), stateBody(id, a, { runId, ...extra }))
      if (onChanged) onChanged()
    } catch (e) {
      setErr(errText(e))
    } finally {
      setBusy('')
    }
  }
  // The fix button records "accepted" (best effort: the link is the point) and then goes where the fix is applied.
  const fix = async (b) => {
    if (a.phase === 'open') await send('fix')
    if (/^https?:/.test(b.href)) window.open(b.href, '_blank', 'noopener')
    else nav(b.href)
  }

  return (
    <article className="glass-card p-3" data-testid={`action-${a.id}`} aria-label={a.title}>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        {rankLabel(a) ? <span className={`${PILL} border-white/20 text-gray-200`} data-testid="action-rank" title="Position by impact among the open actions">{rankLabel(a)}</span> : null}
        <span className={`${PILL} ${severityClass(a.severity)}`}><span aria-hidden="true">{SEVERITY_GLYPH[a.severity] || '○'}</span>{severityLabel(a.severity)}</span>
        <span className={`${PILL} border-white/20 text-gray-300`}>{kindLabel(a.kind)}</span>
        {a.escalated_in ? <span className={`${PILL} border-cyan-400/40 text-cyan-300`}>Escalated to you</span> : null}
        <span className="ml-auto cc-text-meta font-mono text-gray-200 whitespace-nowrap" data-testid="action-impact" title={confidenceTitle(a) || undefined}>{impactLine(a)}</span>
      </div>
      <h3 className="mt-2 text-sm font-semibold leading-snug text-white break-words" style={{ display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }} title={a.title}>{a.title}</h3>
      {a.phase && a.phase !== 'open' ? <div className="cc-text-meta font-mono text-cyan-300 mt-1" data-testid="action-phase">{phaseLabel(a, days.verify)}</div> : null}
      <dl className="grid grid-cols-1 min-[420px]:grid-cols-2 gap-x-4 gap-y-2 mt-3 p-2 rounded bg-black/20 border border-white/10" data-testid="action-facts">
        {facts.map((f) => (
          <div key={f.id} className="min-w-0" data-testid={f.id === 'expected' ? 'action-target' : `action-${f.id}`}>
            <dt className="cc-text-label uppercase tracking-wider text-gray-500 font-mono">{f.label}</dt>
            <dd className="cc-text-meta font-mono text-gray-200 truncate" title={f.full}>{f.value}</dd>
          </div>
        ))}
      </dl>
      {!compact && steps ? (
        <ol className="flex flex-wrap items-center gap-1 mt-2 cc-text-label font-mono" data-testid="action-steps" aria-label="Where this action is in its life">
          {steps.map((st, i) => (
            <li key={st.id} aria-current={st.state === 'current' ? 'step' : undefined} className="flex items-center gap-1">
              {i ? <span aria-hidden="true" className="text-gray-500">→</span> : null}
              <span className={`px-1.5 py-0.5 rounded border ${st.state === 'current' ? 'border-cyan-400/60 text-cyan-200' : st.state === 'done' ? 'border-white/20 text-gray-200' : 'border-white/10 text-gray-400'}`}>
                {st.state === 'done' ? <span aria-hidden="true">✓ </span> : null}{st.label}<span className="sr-only"> ({st.state === 'done' ? 'done' : st.state === 'current' ? 'now' : 'later'})</span>
              </span>
            </li>
          ))}
        </ol>
      ) : null}
      {!compact && pilotLine(a) ? <div className="cc-text-meta font-mono text-cyan-300 mt-1" data-testid="action-pilot">{pilotLine(a)}</div> : null}
      {!compact && result ? (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 mt-2 p-2 rounded bg-black/30 cc-text-meta font-mono text-gray-200" data-testid="action-result">
          <span className="cc-text-label uppercase tracking-wider text-gray-500">Result</span>
          <span className="px-2 py-0.5 rounded-full border border-white/20 bg-black/30" data-testid="result-expected">Expected {result.expected}</span>
          <span className="px-2 py-0.5 rounded-full border border-white/20 bg-black/30" data-testid="result-measured">Measured {result.measured}</span>
          {result.pct ? <span className="px-2 py-0.5 rounded-full border border-emerald-400/40 text-emerald-200" data-testid="result-pct">{result.pct}</span> : null}
        </div>
      ) : null}
      {!compact && why.length ? (
        <div className="mt-2 p-2 rounded bg-black/30" data-testid="action-why">
          <div className="cc-text-label font-mono uppercase tracking-wider text-gray-500">Why</div>
          <ul className="mt-1 space-y-0.5">
            {why.map((w, i) => (
              <li key={i}><Link to={w.link} className="cc-text-meta font-mono text-cyan-300 hover:underline">{w.label}</Link></li>
            ))}
          </ul>
        </div>
      ) : null}
      {!compact && instances.length ? (
        <details className="mt-2">
          <summary className="cc-text-meta font-mono text-gray-300 cursor-pointer">{affectsLabel(a)}</summary>
          <ul className="mt-1 space-y-0.5">
            {instances.map((x, i) => (
              <li key={i}><Link to={x.link} className="cc-text-meta font-mono text-cyan-300 hover:underline">{x.label}</Link></li>
            ))}
          </ul>
        </details>
      ) : null}
      {buttons.length ? (
        <div className="flex flex-wrap items-center gap-2 mt-3 pt-3 border-t border-white/10" data-testid="action-buttons">
          {buttons.map((b) => b.id === 'fix' && b.kind === 'primary' ? (
            <React.Fragment key={b.id}>
              <button type="button" disabled={!!busy || !!blocked} aria-describedby={blocked ? `block-${a.id}` : undefined} onClick={() => fix(b)}
                className={`${BTN} border-cyan-400/60 text-cyan-200 hover:bg-cyan-400/10 disabled:opacity-40`}>{b.label}</button>
              {a.phase === 'open' && !compact && /^\//.test(b.href) ? (
                <Link to={b.href} className={`${BTN} border-white/20 text-gray-300 hover:text-white`}>Open fix</Link>
              ) : null}
              {canPreview ? (
                <button type="button" aria-expanded={previewing} onClick={() => setPreviewing(!previewing)}
                  className={`${BTN} border-cyan-400/40 text-cyan-200 hover:bg-cyan-400/10`}>Preview effect</button>
              ) : null}
            </React.Fragment>
          ) : b.id === 'fix' ? (
            <Link key={b.id} to={b.href} className={`${BTN} border-white/20 text-gray-300 hover:text-white`}>{b.label}</Link>
          ) : b.reason ? (
            <button key={b.id} type="button" disabled={!!busy} onClick={() => setAsking(!asking)} aria-expanded={asking}
              className={`${BTN} border-white/20 text-gray-300 hover:text-white`}>{b.label}</button>
          ) : (
            <button key={b.id} type="button" disabled={!!busy} onClick={() => send(b.id)}
              className={`${BTN} ${b.kind === 'primary' ? 'border-cyan-400/60 text-cyan-200 hover:bg-cyan-400/10' : 'border-white/20 text-gray-300 hover:text-white'}`}>{b.label}</button>
          ))}
        </div>
      ) : null}
      {blocked ? <div id={`block-${a.id}`} className="cc-text-label font-mono text-gray-400 mt-1" data-testid="apply-blocked">{blocked}</div> : null}
      {canPreview && previewing ? <PreviewPanel action={a} onResult={setPreview} onClose={() => setPreviewing(false)} onChanged={onChanged} /> : null}
      {asking ? (
        <div className="flex flex-wrap items-center gap-2 mt-2">
          <label className="cc-text-meta font-mono text-gray-300" htmlFor={`why-${a.id}`}>Reason</label>
          <select id={`why-${a.id}`} value={reason} onChange={(e) => setReason(e.target.value)}
            className="cc-text-meta font-mono bg-black/40 border border-white/20 rounded px-1 py-1 text-gray-100">
            <option value="">Choose a reason</option>
            {DISMISS_REASONS.map((r) => <option key={r} value={r}>{r}</option>)}
          </select>
          <button type="button" disabled={!reason || !!busy} onClick={() => { send('dismiss', { reason }); setAsking(false); setReason('') }}
            className={`${BTN} border-white/20 text-gray-200 disabled:opacity-40`}>Dismiss</button>
        </div>
      ) : null}
      {err ? <div className="cc-text-meta font-mono text-red-400 mt-2" role="alert">{err}</div> : null}
      {!compact && check ? <div className="cc-text-label font-mono text-gray-400 mt-2" data-testid="action-check">{check}</div> : null}
    </article>
  )
}
