import React, { useEffect, useRef, useState } from 'react'
import { postJson, fetchJson, errText } from '../../runsShared'
import {
  PREVIEW_WINDOWS, previewUrl, previewBody, savesLine, savesMid, changedLine, replayedLine, rereadLine, qualityLine, confidenceText,
  stateHeadline, dayBars, arr, pilotLabel, applyAllLabel, pilotUrl, promoteUrl, applyUrl, pilotBody, promoteBody, applyBody, pilotGates,
  pilotLine, verdictLine, exampleUrl, exampleLines,
} from '../../ds/actionCard'

/* "Preview effect" panel of an action card (wireframe board 2, phase 1). The server (Rust, POST /api/actions/{key}/preview)
   replays the recorded request sizes with the fix and answers; this renders the answer: the window and scope dropdowns, the
   saving as a range, requests changed of replayed, the quality and re-read lines (each "Not measured" when it is), per-day
   bars, who gains most, how sure with the reason, and, for the edge states, the headline and the one-line next step.
   Opening the panel runs the preview; changing a dropdown runs it again. Nothing here changes anything: a preview is saved
   with the action and applies nothing. The Pilot, Promote and Apply buttons call the server's pilot routes (a Rust state machine,
   audit first); each is off with its reason until the preview ran and the server allows the step. "Look at a request" shows one
   recorded request before and after (sizes only when content capture is off). */

const LABEL = 'cc-text-label font-mono uppercase tracking-wider text-gray-500'
const SELECT = 'cc-text-meta font-mono bg-black/40 border border-white/20 rounded px-1 py-1 text-gray-100'

export default function PreviewPanel({ action, onResult, onClose, onChanged }) {
  const [windowDays, setWindowDays] = useState(7)
  const [scope, setScope] = useState('workspace')
  const [p, setP] = useState(null)
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(true)
  const [acting, setActing] = useState('')
  const [actErr, setActErr] = useState('')
  const [note, setNote] = useState('')
  const [example, setExample] = useState(null)
  const seq = useRef(0)

  useEffect(() => {
    const mine = ++seq.current
    setBusy(true)
    setErr('')
    postJson(previewUrl(action.id), previewBody(windowDays, scope))
      .then((d) => { if (mine === seq.current) { setP(d); if (onResult) onResult(d) } })
      .catch((e) => { if (mine === seq.current) setErr(errText(e)) })
      .finally(() => { if (mine === seq.current) setBusy(false) })
    return () => { seq.current += 1 }
  // onResult is the card's setter; the preview re-runs only when the question changes
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [action.id, windowDays, scope])

  // a pilot step: the server decides (Rust), writes the audit row, and answers the new pilot; the card then reloads
  const step = async (name) => {
    const [url, body] = name === 'pilot' ? [pilotUrl(action.id), pilotBody(action, scope)] : name === 'promote' ? [promoteUrl(action.id), promoteBody(action)] : [applyUrl(action.id), applyBody(action)]
    setActing(name)
    setActErr('')
    setNote('')
    try {
      const d = await postJson(url, body)
      setNote(pilotLine({ pilot: d.pilot, escalates_to: action.escalates_to }) || 'Done')
      if (onChanged) onChanged()
    } catch (e) {
      setActErr(errText(e))
    } finally {
      setActing('')
    }
  }
  // "Look at a request": one recorded request as sent and as it would be sent with the fix
  const look = async () => {
    if (example && !example.err) { setExample(null); return }
    setExample({ busy: true })
    try {
      setExample({ data: await fetchJson(exampleUrl(action.id, windowDays, scope)) })
    } catch (e) {
      setExample({ err: errText(e) })
    }
  }
  return <PreviewView action={action} p={p} busy={busy} err={err} windowDays={windowDays} scope={scope} onWindow={setWindowDays} onScope={setScope} onClose={onClose}
    onStep={step} acting={acting} actErr={actErr} note={note} example={example} onLook={look} />
}

/** The panel's markup for one server answer (no effects: the render test feeds it each state). */
export function PreviewView({ action, p, busy = false, err = '', windowDays = 7, scope = 'workspace', onWindow, onScope, onClose, onStep, acting = '', actErr = '', note = '', example = null, onLook }) {
  const conf = confidenceText(p)
  const bars = dayBars(p)
  const head = stateHeadline(p)
  const options = arr(p && p.scope_options)
  const gates = pilotGates(action, p)
  const verdict = verdictLine(action)
  const status = pilotLine(action)
  const why = gates.pilot || gates.apply || ''

  return (
    <section className="mt-3 p-3 rounded border border-white/20 bg-black/30" data-testid="preview-panel" aria-label="Preview effect" aria-busy={busy}>
      <h4 className="text-sm font-bold text-white">{(p && p.title) || 'What if: replace old tool results with a short stub'}</h4>
      <div className="flex flex-wrap items-center gap-3 mt-2">
        <label className="cc-text-meta font-mono text-gray-300" htmlFor={`pw-${action.id}`}>Window</label>
        <select id={`pw-${action.id}`} value={windowDays} onChange={(e) => onWindow && onWindow(Number(e.target.value))} className={SELECT}>
          {PREVIEW_WINDOWS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
        </select>
        <label className="cc-text-meta font-mono text-gray-300" htmlFor={`ps-${action.id}`}>Scope</label>
        <select id={`ps-${action.id}`} value={scope} onChange={(e) => onScope && onScope(e.target.value)} className={SELECT}>
          {(options.length ? options : [{ value: 'workspace', label: 'This workspace' }]).map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
        </select>
        {p ? <span className="px-2 py-0.5 rounded-full border border-white/20 bg-black/30 cc-text-meta font-mono text-gray-200" data-testid="preview-replayed">{replayedLine(p)}</span> : null}
      </div>
      {busy && !p ? <div className="cc-text-meta font-mono text-gray-300 mt-2" role="status">Replaying recorded requests...</div> : null}
      {err ? <div className="cc-text-meta font-mono text-red-400 mt-2" role="alert">Could not run the preview: {err}</div> : null}
      {p && head ? <div className="cc-text-meta font-mono text-amber-300 mt-2" data-testid="preview-state" role="status">{head}</div> : null}
      {p && p.next ? <div className="cc-text-meta font-mono text-gray-200 mt-1" data-testid="preview-next">{p.next}</div> : null}
      {p && p.saves ? (
        <div className="mt-3 space-y-2">
          <dl className="grid grid-cols-2 lg:grid-cols-4 gap-2">
            <div className="p-2 rounded bg-black/30">
              <dt className={LABEL}>Saves</dt>
              <dd>
                {savesMid(p) ? <div className="text-sm font-bold text-white" data-testid="preview-saves-mid">{savesMid(p)}</div> : null}
                <div className={savesMid(p) ? 'cc-text-meta font-mono text-gray-300' : 'text-sm font-bold text-white'} data-testid="preview-saves">{savesLine(p)}</div>
                {savesMid(p) ? <div className="cc-text-label font-mono text-gray-400">range</div> : null}
              </dd>
            </div>
            <div className="p-2 rounded bg-black/30"><dt className={LABEL}>Quality</dt><dd className="cc-text-meta font-mono text-gray-200" data-testid="preview-quality">{qualityLine(p)}</dd></div>
            <div className="p-2 rounded bg-black/30"><dt className={LABEL}>Requests changed</dt><dd className="cc-text-meta font-mono text-gray-200" data-testid="preview-changed">{changedLine(p)}</dd></div>
            <div className="p-2 rounded bg-black/30"><dt className={LABEL}>Re-read risk</dt><dd className="cc-text-meta font-mono text-gray-200" data-testid="preview-reread">{rereadLine(p)}</dd></div>
          </dl>
          {bars.length ? (
            <div className="p-2 rounded bg-black/30" data-testid="preview-days">
              <div className={LABEL}>Per day, before and after</div>
              <div className="flex items-end gap-1 h-16 mt-1">
                {bars.map((b) => (
                  <div key={b.day} role="img" aria-label={b.label} title={b.label} className="flex-1 min-w-0 flex items-end gap-px h-full">
                    <span className="flex-1 bg-gray-500/60 rounded-t" style={{ height: `${b.before}%` }} />
                    <span className="flex-1 bg-emerald-400/70 rounded-t" style={{ height: `${b.after}%` }} />
                  </div>
                ))}
              </div>
              <div className="cc-text-label font-mono text-gray-400 mt-1">grey: as it ran. green: with the change. Input-side dollars.</div>
            </div>
          ) : null}
          {arr(p.where_it_matters).length ? (
            <div className="p-2 rounded bg-black/30" data-testid="preview-agents">
              <div className={LABEL}>Where it matters most</div>
              <ul className="cc-text-meta font-mono text-gray-200 flex flex-wrap gap-2 mt-1">
                {p.where_it_matters.map((w) => <li key={w.agent} className="px-2 py-0.5 rounded-full border border-white/20">{w.agent} {savesLineShort(w.usd_week)}</li>)}
              </ul>
            </div>
          ) : null}
          {conf ? (
            <div className="p-2 rounded bg-black/30" data-testid="preview-confidence">
              <div className={LABEL}>How sure are we</div>
              <div className="flex items-center gap-2 mt-1">
                <meter min="0" max="100" value={conf.pct} aria-label={`Confidence ${conf.pct} percent, ${conf.level}`} className="w-40" />
                <span className="cc-text-meta font-mono text-gray-100">{conf.pct}% ({conf.level})</span>
              </div>
              <div className="cc-text-meta font-mono text-gray-300 mt-1">{conf.reason}</div>
            </div>
          ) : null}
        </div>
      ) : null}
      {verdict ? <div className="cc-text-meta font-mono text-gray-200 mt-3" data-testid="preview-verdict">{verdict.text}</div> : null}
      {status ? <div className="cc-text-meta font-mono text-cyan-300 mt-1" data-testid="preview-pilot-status">{status}</div> : null}
      <div className="flex flex-wrap items-center gap-2 mt-3">
        <button type="button" disabled={!!gates.pilot || !!acting} aria-describedby={`pilot-why-${action.id}`} data-testid="preview-pilot" onClick={() => onStep && onStep('pilot')}
          className="px-2 py-1 rounded border cc-text-meta font-mono border-white/20 text-gray-300 hover:text-white disabled:opacity-40">{pilotLabel(options, scope)}</button>
        {arr(action.pilot && action.pilot.allowed).includes('promote') ? (
          <button type="button" disabled={!!gates.promote || !!acting} data-testid="preview-promote" onClick={() => onStep && onStep('promote')}
            className="px-2 py-1 rounded border cc-text-meta font-mono border-cyan-400/40 text-cyan-200 hover:bg-cyan-400/10 disabled:opacity-40">{verdict && verdict.promote ? 'Promote the pilot' : 'Promote'}</button>
        ) : null}
        <button type="button" disabled={!!gates.apply || !!acting} aria-describedby={`pilot-why-${action.id}`} data-testid="preview-apply-all" onClick={() => onStep && onStep('apply')}
          className="px-2 py-1 rounded border cc-text-meta font-mono border-white/20 text-gray-300 hover:text-white disabled:opacity-40">{applyAllLabel(action)}</button>
        <button type="button" onClick={onLook} aria-expanded={!!example} data-testid="preview-look"
          className="px-2 py-1 rounded border cc-text-meta font-mono border-white/20 text-gray-300 hover:text-white">Look at a request</button>
        <button type="button" onClick={onClose} className="px-2 py-1 rounded border cc-text-meta font-mono border-white/20 text-gray-300 hover:text-white">Close</button>
      </div>
      <div id={`pilot-why-${action.id}`} className="cc-text-label font-mono text-gray-400 mt-1" data-testid="preview-pilot-why">{why}</div>
      {acting ? <div className="cc-text-meta font-mono text-gray-300 mt-1" role="status">Working...</div> : null}
      {note ? <div className="cc-text-meta font-mono text-emerald-300 mt-1" role="status" data-testid="preview-step-done">{note}</div> : null}
      {actErr ? <div className="cc-text-meta font-mono text-red-400 mt-1" role="alert">{actErr}</div> : null}
      {example ? <RequestExample example={example} /> : null}
    </section>
  )
}

const savesLineShort = (v) => `$${Number(v || 0).toFixed(Number(v) >= 100 ? 0 : 2)} per week`

/** One recorded request before and after the fix: sizes and the units that would be stubbed (ids are digests, never text). */
function RequestExample({ example }) {
  if (example.busy) return <div className="cc-text-meta font-mono text-gray-300 mt-2" role="status">Looking for a request...</div>
  if (example.err) return <div className="cc-text-meta font-mono text-red-400 mt-2" role="alert" data-testid="example-error">No example request: {example.err}</div>
  const ex = example.data && example.data.example
  const lines = exampleLines(ex)
  if (!lines.length) return null
  return (
    <div className="mt-2 p-2 rounded bg-black/30" data-testid="example-request">
      <div className={LABEL}>Example request {ex.request_id ? `(${String(ex.request_id).slice(0, 8)})` : ''}</div>
      <ul className="cc-text-meta font-mono text-gray-200 mt-1 space-y-0.5">{lines.map((l, i) => <li key={i}>{l}</li>)}</ul>
      {ex.content && ex.content.stub_text ? <div className="cc-text-meta font-mono text-gray-300 mt-1" data-testid="example-stub">Stub: {ex.content.stub_text}</div> : null}
      <table className="cc-text-meta font-mono text-gray-200 mt-1">
        <caption className="sr-only">Tool results of this request, tokens before and after</caption>
        <thead><tr><th scope="col" className="text-left pr-3">Tool result</th><th scope="col" className="text-right pr-3">Before</th><th scope="col" className="text-right">After</th></tr></thead>
        <tbody>
          {arr(ex.before && ex.before.units).slice(0, 8).map((u, i) => {
            const after = arr(ex.after && ex.after.units)[i]
            return <tr key={u.unit_id}><td className="pr-3">{String(u.unit_id).slice(0, 8)}</td><td className="text-right pr-3">{u.tokens}</td><td className="text-right">{after ? `${after.tokens}${after.stubbed ? ' (stub)' : ''}` : ''}</td></tr>
          })}
        </tbody>
      </table>
    </div>
  )
}
